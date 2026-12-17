"""500 USDT 模拟交易跟踪器（Paper Trading，增强版）。

增强功能：
- 修复盈亏计算：pnl = 数量 × 价差（天然带杠杆放大，与实盘一致）。
- 动态止盈：按信号强度（强 / 中性 / 弱）设置不同止盈幅度。
- 分批止盈：第一档达成后平掉一半仓位，止损移至成本价（保本）。
- 移动止损：浮盈达标后激活，随价格有利方向收紧止损，只收紧不放宽。
- 资金费率：持仓期间按当前资金费率估算收支并计入盈亏（仅供参考）。
- 同一时间全局仅允许一个未平仓持仓；其它币种机会仍会提醒，但不开新仓。
"""
import json
import os
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import Optional

import httpx

BINANCE_FAPI = "https://fapi.binance.com"

INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "500"))
POSITION_SIZE_PCT = float(os.getenv("POSITION_SIZE_PCT", "0.10"))  # 每笔使用余额的 10%（保留兼容）
FALLBACK_LEVERAGE = int(os.getenv("FALLBACK_LEVERAGE", "5"))      # 查询失败时的备用杠杆
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.5"))          # 每笔风险占账户比例(%)
MAX_SINGLE_NOTIONAL_MULT = float(os.getenv("MAX_SINGLE_NOTIONAL_MULT", "3.0"))  # 单笔名义≤余额×倍数
STATE_FILE = os.getenv("PAPER_STATE_FILE", "paper_state.json")

# ---- 止盈 / 止损参数（百分比，可通过环境变量覆盖） ----
# 强 / 中性 / 弱 信号的二档止盈（第一档，第二档）
TP_STRONG = (3.0, 7.0)
TP_NEUTRAL = (2.0, 4.0)
TP_WEAK = (1.5, 2.5)
# 分批止盈第一档平掉的仓位比例
TP1_QTY_PCT = float(os.getenv("TP1_QTY_PCT", "0.50"))
# 移动止损：激活浮盈阈值、回撤回吐阈值
TRAILING_ACTIVATE_PCT = float(os.getenv("TRAILING_ACTIVATE_PCT", "2.0"))
TRAILING_CALLBACK_PCT = float(os.getenv("TRAILING_CALLBACK_PCT", "1.0"))
# 固定止损（若未被移动止损覆盖，作为兜底）
DEFAULT_SL_PCT = float(os.getenv("DEFAULT_SL_PCT", "2.0"))


def _parse_bool_env(key: str, default: str = "true") -> bool:
    return os.getenv(key, default).strip().lower() in ("1", "true", "yes", "on")


ENABLE_TRAILING = _parse_bool_env("ENABLE_TRAILING", "true")
ENABLE_PARTIAL_TP = _parse_bool_env("ENABLE_PARTIAL_TP", "true")
ENABLE_FUNDING_PNL = _parse_bool_env("ENABLE_FUNDING_PNL", "true")

# ---- 趋势金字塔加仓 / 回调加仓 / 敞口上限 ----
ENABLE_PYRAMID = _parse_bool_env("ENABLE_PYRAMID", "true")        # 启用同向盈利加仓
ADD_PNL_PCT = float(os.getenv("ADD_PNL_PCT", "2.0"))             # 浮盈达到此值(%)才允许加仓
ADD_MAX_TIMES = int(os.getenv("ADD_MAX_TIMES", "2"))             # 单笔最多加仓次数
ADD_RATIO = float(os.getenv("ADD_RATIO", "0.5"))                 # 每次加仓量 = 首仓 × ADD_RATIO^(第几次)
MAX_TOTAL_NOTIONAL_MULT = float(os.getenv("MAX_TOTAL_NOTIONAL_MULT", "3.0"))  # 总名义 ≤ 余额×此倍数
ENABLE_PULLBACK_ADD = _parse_bool_env("ENABLE_PULLBACK_ADD", "true")  # 回调加仓（浮盈从峰值回撤到盈利带）
PULLBACK_ADD_MIN_FLOAT = float(os.getenv("PULLBACK_ADD_MIN_FLOAT", "0.3"))  # 回调后浮盈带下限(%)
PULLBACK_ADD_MAX_FLOAT = float(os.getenv("PULLBACK_ADD_MAX_FLOAT", "1.0"))  # 回调后浮盈带上限(%)
ADD_MIN_INTERVAL_SECONDS = int(os.getenv("ADD_MIN_INTERVAL_SECONDS", "600"))  # 两次加仓最小间隔

# ---- 趋势滚仓（用利润换仓位，锁利式加仓）----
ENABLE_ROLL = _parse_bool_env("ENABLE_ROLL", "true")               # 启用回踩滚仓
ROLL_TRIGGER_PROFIT_PCT = float(os.getenv("ROLL_TRIGGER_PROFIT_PCT", "2.0"))   # 整体浮盈≥此值才滚仓
ROLL_RISK_FROM_PROFIT_PCT = float(os.getenv("ROLL_RISK_FROM_PROFIT_PCT", "50")) # 加仓最大亏损≤浮盈×此比例(%)
ROLL_LOCK_PCT = float(os.getenv("ROLL_LOCK_PCT", "0.5"))           # 滚仓后止损锁到 均价×(1±此值%)
ROLL_LADDER = _parse_bool_env("ROLL_LADDER", "true")               # 阶梯锁利
ROLL_LADDER_HIGH_PCT = float(os.getenv("ROLL_LADDER_HIGH_PCT", "4.0"))  # 阶梯：浮盈≥此值用高档锁利
ROLL_LOCK_HIGH_PCT = float(os.getenv("ROLL_LOCK_HIGH_PCT", "2.0"))      # 阶梯：高档锁利幅度(%)
ROLL_MIN_GAP_PCT = float(os.getenv("ROLL_MIN_GAP_PCT", "0.8"))     # 止损距加仓价最小间距(%)

# 多币种分散与反向冷却
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
REVERSE_COOLDOWN_SECONDS = int(os.getenv("REVERSE_COOLDOWN_SECONDS", "1800"))  # 同币种反向开仓冷却
# 亏损冷却：单笔亏损平仓后，该币种冷却一段时间，避免连续方向性收割（如"做多止损后立刻反手做空又被打"）
ENABLE_LOSS_COOLDOWN = _parse_bool_env("ENABLE_LOSS_COOLDOWN", "true")
LOSS_COOLDOWN_SECONDS = int(os.getenv("LOSS_COOLDOWN_SECONDS", "3600"))  # 亏损后同币种冷却(秒)


@dataclass
class Position:
    symbol: str
    direction: str          # LONG | SHORT
    entry_price: float
    entry_time: str
    quantity: float
    notional: float         # 名义价值（含杠杆）
    leverage: int
    stop_loss: float
    take_profit: float      # 第二档止盈价（最终止盈）
    tp1_price: float        # 第一档止盈价
    group_name: str = ""
    status: str = "OPEN"
    exit_price: Optional[float] = None
    exit_time: Optional[str] = None
    pnl_usdt: Optional[float] = None
    pnl_pct: Optional[float] = None
    close_reason: Optional[str] = None

    # 分批止盈与移动止损状态
    remaining_qty: Optional[float] = None
    tp1_done: bool = False
    trailing_active: bool = False
    trailing_price: Optional[float] = None

    # 资金费率
    entry_funding_pct: Optional[float] = None

    # 已实现盈亏累计（含分批止盈的第一档部分平仓盈亏），用于完整记录单笔总盈亏
    realized_pnl: float = 0.0

    # 趋势加仓相关
    base_notional: Optional[float] = None   # 首仓名义价值（用于按比例计算后续加仓量）
    add_count: int = 0                       # 已加仓次数
    peak_float_pct: float = 0.0              # 浮盈百分比峰值（用于回调加仓判断）
    last_add_ts: int = 0                      # 上次加仓时间戳
    last_add_price: float = 0.0              # 上次加仓成交价

    def __post_init__(self):
        if self.remaining_qty is None:
            self.remaining_qty = self.quantity
        if self.base_notional is None:
            self.base_notional = self.notional


class PaperTrader:
    def __init__(self, state_file: str = STATE_FILE):
        self.state_file = state_file
        self.state = self._load()
        self.leverage_cache: dict[str, int] = {}

    def _load(self) -> dict:
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                data.setdefault("balance", INITIAL_BALANCE)
                data.setdefault("initial_balance", INITIAL_BALANCE)
                data.setdefault("positions", [])
                data.setdefault("history", [])
                data.setdefault("cooldowns", {})
                data.setdefault("loss_cooldowns", {})
                return data
            except Exception:
                pass
        return {
            "balance": INITIAL_BALANCE,
            "initial_balance": INITIAL_BALANCE,
            "positions": [],
            "history": [],
            "cooldowns": {},
            "loss_cooldowns": {},
        }

    def save(self) -> None:
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    @staticmethod
    def _holding_hours(entry_time: str) -> float:
        try:
            entry_dt = datetime.strptime(entry_time, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            return max((now - entry_dt).total_seconds() / 3600.0, 0.0)
        except Exception:
            return 0.0

    def was_recently_stopped(self, symbol: str, direction: str, window_seconds: int) -> bool:
        """判断该币种同方向是否在 window_seconds 内因止损被平仓（用于趋势未破再入）。"""
        if window_seconds <= 0:
            return False
        target = "LONG" if direction == "PUMP" else "SHORT"
        for h in reversed(self.state.get("history", [])):
            if h.get("symbol") != symbol or h.get("direction") != target:
                continue
            # 只看该币种同向最近一次平仓记录
            if h.get("close_reason") != "stop_loss":
                return False
            exit_time = h.get("exit_time")
            if not exit_time:
                return False
            try:
                exit_dt = datetime.strptime(exit_time, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            except Exception:
                return False
            elapsed = (datetime.now(timezone.utc) - exit_dt).total_seconds()
            return 0 <= elapsed <= window_seconds
        return False

    def fetch_max_leverage(self, client: httpx.Client, symbol: str) -> int:
        """从 Binance leverageBracket 接口获取该币种最大可用杠杆，失败则回退到 FALLBACK_LEVERAGE。"""
        if symbol in self.leverage_cache:
            return self.leverage_cache[symbol]
        try:
            resp = client.get(f"{BINANCE_FAPI}/fapi/v1/leverageBracket")
            resp.raise_for_status()
            data = resp.json()
            for item in data:
                if item.get("symbol") == symbol:
                    brackets = item.get("brackets", [])
                    if brackets:
                        max_lev = int(brackets[0].get("initialLeverage", FALLBACK_LEVERAGE))
                        self.leverage_cache[symbol] = max_lev
                        return max_lev
        except Exception:
            pass
        self.leverage_cache[symbol] = FALLBACK_LEVERAGE
        return FALLBACK_LEVERAGE

    @staticmethod
    def _signal_strength(regime: Optional[str], direction: str) -> str:
        """根据盘面判别文本推断信号强度。"""
        if not regime:
            return "neutral"
        text = regime.lower()
        has_oi_up = "oi明显上升" in text
        has_vol_surge = "放量" in text
        has_flat = "变化平缓" in text or "量能一般" in text and "量比" in text

        # 强信号：OI 明显变化 且 放量
        if has_oi_up and has_vol_surge:
            return "strong"
        # 弱信号：OI 变化平缓
        if has_flat and "明显" not in text:
            return "weak"
        return "neutral"

    @classmethod
    def _tp_levels(cls, strength: str) -> tuple[float, float]:
        if strength == "strong":
            return TP_STRONG
        if strength == "weak":
            return TP_WEAK
        return TP_NEUTRAL

    def count_open_positions(self) -> int:
        return len([p for p in self.state["positions"] if p["status"] == "OPEN"])

    def has_open_position(self, symbol: str) -> bool:
        return any(p["symbol"] == symbol and p["status"] == "OPEN" for p in self.state["positions"])

    def get_open_position(self, symbol: str) -> Optional[dict]:
        for p in self.state["positions"]:
            if p["symbol"] == symbol and p["status"] == "OPEN":
                return p
        return None

    def open_position(
        self,
        symbol: str,
        direction: str,  # PUMP | DUMP
        price: float,
        group_name: str = "",
        client: Optional[httpx.Client] = None,
        regime: Optional[str] = None,
        funding_pct: Optional[float] = None,
        sl_pct: Optional[float] = None,
    ) -> Optional[Position]:
        """记录一笔模拟开仓。

        - 多币种分散：最多同时持有 MAX_OPEN_POSITIONS 个持仓。
        - 同一币种同向可加仓（浮盈≥ADD_PNL_PCT 且未达 ADD_MAX_TIMES）；反向不加仓。
        - 反向冷却：同币种平仓后 REVERSE_COOLDOWN_SECONDS 内禁止反向开仓（避免反复被收割）。
        - 杠杆使用该币种在 Binance 上的最大可用杠杆（leverageBracket 查询）。
        - 止损可用 ATR 动态传入（sl_pct），否则用 DEFAULT_SL_PCT。
        """
        if price <= 0:
            return None

        trade_dir = "LONG" if direction == "PUMP" else "SHORT"

        existing = self.get_open_position(symbol)
        if existing is not None:
            # 同币种已持仓：同向则尝试加仓，反向拒绝（不做对冲）
            if existing["direction"] == trade_dir:
                res = self._try_add_position(existing, price, regime, sl_pct, is_signal_add=True)
                if res is not None:
                    self.save()
                return res
            return None

        # 新增持仓：检查并行持仓上限与反向冷却
        if self.count_open_positions() >= MAX_OPEN_POSITIONS:
            return None

        # 反向冷却：平仓后短时间内不允许反向开仓
        cd = self.state.get("cooldowns", {}).get(symbol)
        if cd:
            elapsed = int(time.time()) - int(cd.get("ts", 0))
            if elapsed < REVERSE_COOLDOWN_SECONDS and cd.get("direction") != trade_dir:
                return None

        # 亏损冷却：该币种近期亏损平仓 -> 冷却期内无论方向都不开新仓
        if ENABLE_LOSS_COOLDOWN:
            lts = int(self.state.get("loss_cooldowns", {}).get(symbol, 0))
            if lts and (int(time.time()) - lts) < LOSS_COOLDOWN_SECONDS:
                return None

        balance = self.state["balance"]

        strength = self._signal_strength(regime, trade_dir)
        tp1_pct, tp2_pct = self._tp_levels(strength)
        sl_use = sl_pct if (sl_pct is not None and sl_pct > 0) else DEFAULT_SL_PCT

        leverage = self.fetch_max_leverage(client, symbol) if client else FALLBACK_LEVERAGE

        # 风险预算仓位：每笔风险 = 余额 × RISK_PER_TRADE_PCT；名义 = 风险 / 止损距离
        risk_amount = balance * RISK_PER_TRADE_PCT / 100.0
        sl_frac = max(sl_use, 0.1) / 100.0
        notional = (risk_amount / sl_frac) if sl_frac > 0 else balance
        # 单笔名义上限 & 保证金不超过余额
        notional = min(notional, balance * MAX_SINGLE_NOTIONAL_MULT)
        notional = min(notional, balance * leverage)
        if notional <= 0:
            return None
        quantity = notional / price

        if trade_dir == "LONG":
            stop_loss = price * (1 - sl_use / 100.0)
            tp1_price = price * (1 + tp1_pct / 100.0)
            take_profit = price * (1 + tp2_pct / 100.0)
        else:
            stop_loss = price * (1 + sl_use / 100.0)
            tp1_price = price * (1 - tp1_pct / 100.0)
            take_profit = price * (1 - tp2_pct / 100.0)

        pos = Position(
            symbol=symbol,
            direction=trade_dir,
            entry_price=price,
            entry_time=self._utc_now(),
            quantity=quantity,
            notional=notional,
            leverage=leverage,
            stop_loss=stop_loss,
            take_profit=take_profit,
            tp1_price=tp1_price,
            group_name=group_name,
            status="OPEN",
            entry_funding_pct=funding_pct,
            base_notional=notional,
        )
        self.state["positions"].append(asdict(pos))
        self.save()
        return pos

    @staticmethod
    def _float_pct(pos: "Position", price: float) -> float:
        if pos.entry_price <= 0:
            return 0.0
        if pos.direction == "LONG":
            return (price - pos.entry_price) / pos.entry_price * 100.0
        return (pos.entry_price - price) / pos.entry_price * 100.0

    def _total_open_notional(self, exclude_symbol: Optional[str] = None) -> float:
        total = 0.0
        for p in self.state["positions"]:
            if p["status"] != "OPEN":
                continue
            if exclude_symbol is not None and p["symbol"] == exclude_symbol:
                continue
            total += float(p.get("notional", 0.0))
        return total

    def _replace_position_by_symbol(self, pos: "Position") -> None:
        for i, p in enumerate(self.state["positions"]):
            if p["symbol"] == pos.symbol and p["status"] == "OPEN":
                self.state["positions"][i] = asdict(pos)
                return

    def _try_add_position(
        self,
        existing_raw: dict,
        price: float,
        regime: Optional[str],
        sl_pct: Optional[float],
        is_signal_add: bool,
    ) -> Optional[Position]:
        """尝试对已有同向持仓加仓（金字塔）。

        条件：浮盈 ≥ ADD_PNL_PCT、加仓次数 < ADD_MAX_TIMES、加仓间隔达标、总敞口不超上限。
        来源：is_signal_add=True 新顺向强信号（模块A）；False 回调加仓（模块C，由 check_positions 调）。
        成功返回加仓后的 Position（带 _is_add 临时标记），否则 None。
        """
        if not ENABLE_PYRAMID:
            return None
        pos = Position(**existing_raw)
        if pos.remaining_qty <= 0:
            return None
        if pos.add_count >= ADD_MAX_TIMES:
            return None

        fp = self._float_pct(pos, price)
        if is_signal_add:
            # 信号加仓：要求当前浮盈达标
            if fp < ADD_PNL_PCT:
                return None
        else:
            # 回调加仓：依据峰值浮盈判断，当前仍须处于盈利（不追亏损摊平）
            if pos.peak_float_pct < ADD_PNL_PCT or fp <= 0:
                return None

        now_ts = int(time.time())
        if pos.last_add_ts > 0 and (now_ts - pos.last_add_ts) < ADD_MIN_INTERVAL_SECONDS:
            return None

        # 回调加仓额外约束：价格需低于(做多)/高于(做空)上次加仓价，确保是回踩而非追高
        if not is_signal_add and pos.last_add_price > 0:
            if pos.direction == "LONG" and price >= pos.last_add_price:
                return None
            if pos.direction == "SHORT" and price <= pos.last_add_price:
                return None

        base = pos.base_notional or pos.notional
        add_notional = base * (ADD_RATIO ** (pos.add_count + 1))
        if add_notional <= 0:
            return None

        # 总敞口上限
        balance = self.state["balance"]
        others = self._total_open_notional(exclude_symbol=pos.symbol)
        if others + pos.notional + add_notional > MAX_TOTAL_NOTIONAL_MULT * max(balance, 1e-9):
            return None

        add_qty = add_notional / price
        new_remaining = pos.remaining_qty + add_qty
        # 按剩余仓位加权平均成本
        pos.entry_price = (pos.entry_price * pos.remaining_qty + price * add_qty) / new_remaining
        pos.remaining_qty = new_remaining
        pos.quantity += add_qty
        pos.notional += add_notional
        pos.add_count += 1
        pos.last_add_ts = now_ts
        pos.last_add_price = price

        # 止损上移：基于新均价，且只收紧（不放大风险）
        sl_use = sl_pct if (sl_pct is not None and sl_pct > 0) else DEFAULT_SL_PCT
        if pos.direction == "LONG":
            pos.stop_loss = max(pos.stop_loss, pos.entry_price * (1 - sl_use / 100.0))
        else:
            pos.stop_loss = min(pos.stop_loss, pos.entry_price * (1 + sl_use / 100.0))

        # 止盈按新均价重算
        strength = self._signal_strength(regime, pos.direction)
        tp1_pct, tp2_pct = self._tp_levels(strength)
        if pos.direction == "LONG":
            pos.tp1_price = pos.entry_price * (1 + tp1_pct / 100.0)
            pos.take_profit = pos.entry_price * (1 + tp2_pct / 100.0)
        else:
            pos.tp1_price = pos.entry_price * (1 - tp1_pct / 100.0)
            pos.take_profit = pos.entry_price * (1 - tp2_pct / 100.0)

        # 已做过第一档止盈的，止损确保不低于新均价（保本）
        if pos.tp1_done:
            if pos.direction == "LONG":
                pos.stop_loss = max(pos.stop_loss, pos.entry_price)
            else:
                pos.stop_loss = min(pos.stop_loss, pos.entry_price)

        self._replace_position_by_symbol(pos)
        pos._is_add = True  # 临时标记，供调用方区分加仓消息（不持久化）
        return pos

    def _try_roll_position(self, existing_raw: dict, price: float,
                           regime: Optional[str] = None) -> Optional[Position]:
        """趋势滚仓：整体浮盈达标且处于回踩时锁利式加仓。

        规则（做多为例，做空对称）：
        - 触发：整体浮盈 ≥ ROLL_TRIGGER_PROFIT_PCT 且当前从峰值回踩（fp < peak）。
        - 结构保护止损：price×(1-ROLL_MIN_GAP%)（≈回踩低点下方缓冲），必须已锁住锁利目标。
        - 阶梯锁利：浮盈≥ROLL_LADDER_HIGH_PCT 用高档锁利，否则用 ROLL_LOCK_PCT。
        - 利润风险预算：新增部分最大亏损 ≤ 浮盈×ROLL_RISK_FROM_PROFIT_PCT（只亏利润不亏本）。
        - 止损只收紧不放宽；止损已在均价之上=保本/锁利，故整仓真实风险≤0（满足总风险封顶）。
        成功返回加仓后的 Position（带 _is_add 临时标记），否则 None。
        """
        if not (ENABLE_ROLL and ENABLE_PYRAMID):
            return None
        pos = Position(**existing_raw)
        if pos.remaining_qty <= 0 or pos.add_count >= ADD_MAX_TIMES:
            return None
        fp = self._float_pct(pos, price)
        if fp < ROLL_TRIGGER_PROFIT_PCT or fp >= pos.peak_float_pct:
            return None
        if self._stop_hit(pos, price):
            return None
        now_ts = int(time.time())
        if pos.last_add_ts > 0 and (now_ts - pos.last_add_ts) < ADD_MIN_INTERVAL_SECONDS:
            return None

        lock_need = ROLL_LOCK_HIGH_PCT if (ROLL_LADDER and fp >= ROLL_LADDER_HIGH_PCT) else ROLL_LOCK_PCT
        if pos.direction == "LONG":
            stop_candidate = price * (1 - ROLL_MIN_GAP_PCT / 100.0)
        else:
            stop_candidate = price * (1 + ROLL_MIN_GAP_PCT / 100.0)

        base = pos.base_notional or pos.notional
        add_notional = base * (ADD_RATIO ** (pos.add_count + 1))
        if add_notional <= 0:
            return None
        add_qty = add_notional / price

        # 先按初始加仓量估算加仓后均价，做锁利校验（回踩过深则放弃）
        new_remaining = pos.remaining_qty + add_qty
        new_avg = (pos.entry_price * pos.remaining_qty + price * add_qty) / new_remaining
        if pos.direction == "LONG":
            if stop_candidate < new_avg * (1 + lock_need / 100.0):
                return None
        else:
            if stop_candidate > new_avg * (1 - lock_need / 100.0):
                return None

        # 利润风险预算裁剪加仓量
        unreal_profit = self._pnl_usdt(pos, pos.remaining_qty, price)
        if unreal_profit <= 0:
            return None
        risk_budget = unreal_profit * ROLL_RISK_FROM_PROFIT_PCT / 100.0
        risk_per_unit = (price - stop_candidate) if pos.direction == "LONG" else (stop_candidate - price)
        if risk_per_unit <= 0:
            risk_per_unit = price * ROLL_MIN_GAP_PCT / 100.0
        add_qty_max = risk_budget / risk_per_unit if risk_per_unit > 0 else add_qty
        if add_qty > add_qty_max:
            add_qty = add_qty_max
            add_notional = add_qty * price
        if add_notional <= 0 or add_qty <= 0:
            return None

        balance = self.state["balance"]
        others = self._total_open_notional(exclude_symbol=pos.symbol)
        if others + pos.notional + add_notional > MAX_TOTAL_NOTIONAL_MULT * max(balance, 1e-9):
            return None

        # 执行加仓（含义上等价于把“结构保护止损”作为新的止损）
        new_remaining = pos.remaining_qty + add_qty
        new_avg = (pos.entry_price * pos.remaining_qty + price * add_qty) / new_remaining
        pos.entry_price = new_avg
        pos.remaining_qty = new_remaining
        pos.quantity += add_qty
        pos.notional += add_notional
        pos.add_count += 1
        pos.last_add_ts = now_ts
        pos.last_add_price = price

        if pos.direction == "LONG":
            pos.stop_loss = max(pos.stop_loss, stop_candidate)
            # 止损不得低于保本（锁利已在锁利校验中保证，双保险）
            pos.stop_loss = max(pos.stop_loss, pos.entry_price)
        else:
            pos.stop_loss = min(pos.stop_loss, stop_candidate)
            pos.stop_loss = min(pos.stop_loss, pos.entry_price)

        strength = self._signal_strength(regime, pos.direction)
        tp1_pct, tp2_pct = self._tp_levels(strength)
        if pos.direction == "LONG":
            pos.tp1_price = pos.entry_price * (1 + tp1_pct / 100.0)
            pos.take_profit = pos.entry_price * (1 + tp2_pct / 100.0)
        else:
            pos.tp1_price = pos.entry_price * (1 - tp1_pct / 100.0)
            pos.take_profit = pos.entry_price * (1 - tp2_pct / 100.0)

        self._replace_position_by_symbol(pos)
        pos._is_add = True
        return pos

    # ------------------------------------------------------------------ #
    # 平仓逻辑
    # ------------------------------------------------------------------ #
    def check_positions(
        self,
        price_map: dict[str, float],
        funding_map: Optional[dict[str, float]] = None,
    ) -> tuple[list[dict], list[dict]]:
        """检查所有持仓：移动止损、回调加仓、分批止盈、最终止损/止盈。

        返回 (closed, added)：
          closed —— 本次平仓记录（含部分平仓）
          added  —— 本次回调加仓记录（模块C）
        """
        if funding_map is None:
            funding_map = {}
        now_str = self._utc_now()

        closed: list[dict] = []
        added: list[dict] = []
        remaining: list[dict] = []

        for raw in self.state["positions"]:
            pos = Position(**raw)
            if pos.status != "OPEN":
                remaining.append(raw)
                continue

            price = price_map.get(pos.symbol)
            if price is None or price <= 0:
                remaining.append(raw)
                continue

            # 更新浮盈峰值（用于回调加仓判断）
            fp = self._float_pct(pos, price)
            if fp > pos.peak_float_pct:
                pos.peak_float_pct = fp

            # 1) 移动止损：更新 stop_loss / trailing_price
            self._apply_trailing(pos, price)

            # 1.4) 趋势滚仓（锁利式）：整体盈利达标且处于回踩，优先尝试
            rolled = False
            if (ENABLE_ROLL and ENABLE_PYRAMID
                    and pos.add_count < ADD_MAX_TIMES
                    and pos.peak_float_pct >= ROLL_TRIGGER_PROFIT_PCT
                    and fp >= ROLL_TRIGGER_PROFIT_PCT
                    and fp < pos.peak_float_pct
                    and not self._stop_hit(pos, price)):
                roll_pos = self._try_roll_position(asdict(pos), price, None)
                if roll_pos is not None:
                    added.append({
                        "symbol": roll_pos.symbol,
                        "direction": roll_pos.direction,
                        "price": round(price, 8),
                        "avg_price": round(roll_pos.entry_price, 8),
                        "add_index": roll_pos.add_count,
                        "notional": round(roll_pos.notional, 4),
                        "stop_loss": round(roll_pos.stop_loss, 8),
                        "group_name": roll_pos.group_name,
                        "reason": "roll",
                    })
                    pos = roll_pos
                    rolled = True

            # 1.5) 回调加仓（模块C）：曾盈利≥ADD_PNL_PCT，当前回撤到盈利带，且未破止损
            if (not rolled
                    and ENABLE_PULLBACK_ADD and ENABLE_PYRAMID
                    and pos.add_count < ADD_MAX_TIMES
                    and pos.peak_float_pct >= ADD_PNL_PCT
                    and 0 < fp <= PULLBACK_ADD_MAX_FLOAT
                    and fp >= PULLBACK_ADD_MIN_FLOAT
                    and not self._stop_hit(pos, price)):
                add_pos = self._try_add_position(asdict(pos), price, None, None, is_signal_add=False)
                if add_pos is not None:
                    added.append({
                        "symbol": add_pos.symbol,
                        "direction": add_pos.direction,
                        "price": round(price, 8),
                        "avg_price": round(add_pos.entry_price, 8),
                        "add_index": add_pos.add_count,
                        "notional": round(add_pos.notional, 4),
                        "stop_loss": round(add_pos.stop_loss, 8),
                        "group_name": add_pos.group_name,
                    })
                    pos = add_pos

            # 2) 分批止盈第一档
            if ENABLE_PARTIAL_TP and not pos.tp1_done and pos.remaining_qty > 0:
                tp1_hit = self._tp1_hit(pos, price)
                if tp1_hit:
                    closed_rec = self._close_partial(pos, price, now_str, reason="take_profit_1")
                    if closed_rec:
                        closed.append(closed_rec)
                    # 若全部平完，remaining_qty 为 0，跳过后续逻辑
                    if pos.remaining_qty <= 0:
                        remaining.append(asdict(pos))
                        continue

            # 3) 最终止损 / 最终止盈（针对剩余仓位）
            if pos.remaining_qty > 0:
                final_reason = self._final_exit_reason(pos, price)
                if final_reason:
                    closed_rec = self._close_full(pos, price, now_str, reason=final_reason,
                                                  funding_map=funding_map)
                    if closed_rec:
                        closed.append(closed_rec)
                    continue  # 已平仓，不入 remaining

            # 未触发平仓，保留（可能已更新 stop_loss / 加仓）
            remaining.append(asdict(pos))

        self.state["positions"] = remaining
        if closed or added:
            self.save()
        return closed, added

    def _apply_trailing(self, pos: Position, price: float) -> None:
        """根据当前价格更新移动止损（只收紧，不放宽）。"""
        if not ENABLE_TRAILING:
            return

        # 当前浮盈百分比（对已持仓方向）
        if pos.direction == "LONG":
            float_pct = ((price - pos.entry_price) / pos.entry_price) * 100.0
        else:
            float_pct = ((pos.entry_price - price) / pos.entry_price) * 100.0

        if float_pct >= TRAILING_ACTIVATE_PCT and not pos.trailing_active:
            pos.trailing_active = True
            if pos.direction == "LONG":
                pos.trailing_price = price * (1 - TRAILING_CALLBACK_PCT / 100.0)
            else:
                pos.trailing_price = price * (1 + TRAILING_CALLBACK_PCT / 100.0)
            # 激活移动止损时，若止损尚未移至成本价且未做过 tp1，可先不动；由 tp1 处理保本
            return

        if pos.trailing_active and pos.trailing_price is not None:
            if pos.direction == "LONG":
                candidate = price * (1 - TRAILING_CALLBACK_PCT / 100.0)
                # 只上移止损（更高），不放宽
                if candidate > pos.stop_loss:
                    pos.stop_loss = candidate
            else:
                candidate = price * (1 + TRAILING_CALLBACK_PCT / 100.0)
                if candidate < pos.stop_loss:
                    pos.stop_loss = candidate

    def _tp1_hit(self, pos: Position, price: float) -> bool:
        if pos.direction == "LONG":
            return price >= pos.tp1_price
        return price <= pos.tp1_price

    @staticmethod
    def _stop_hit(pos: Position, price: float) -> bool:
        if pos.direction == "LONG":
            return price <= pos.stop_loss
        return price >= pos.stop_loss

    def _final_exit_reason(self, pos: Position, price: float) -> Optional[str]:
        if pos.direction == "LONG":
            if price <= pos.stop_loss:
                return "stop_loss"
            if price >= pos.take_profit:
                return "take_profit_2"
        else:
            if price >= pos.stop_loss:
                return "stop_loss"
            if price <= pos.take_profit:
                return "take_profit_2"
        return None

    # ------------------------------------------------------------------ #
    # 执行平仓（部分 / 全部）
    # ------------------------------------------------------------------ #
    def _close_partial(self, pos: Position, price: float, now_str: str,
                       reason: str) -> Optional[dict]:
        """平掉一部分仓位（默认 50%），不结束整个持仓。"""
        close_qty = pos.remaining_qty * TP1_QTY_PCT
        if close_qty <= 0:
            return None

        pnl_usdt = self._pnl_usdt(pos, close_qty, price)
        pos.remaining_qty -= close_qty
        pos.tp1_done = True

        # 第一档止盈后，将止损移至成本价（保本），除非移动止损已更紧
        be_price = pos.entry_price
        if pos.direction == "LONG":
            if not pos.trailing_active or be_price > pos.stop_loss:
                pos.stop_loss = be_price
        else:
            if not pos.trailing_active or be_price < pos.stop_loss:
                pos.stop_loss = be_price

        # 累计该笔已实现盈亏（用于最终完整记录）与账户余额
        pos.realized_pnl += pnl_usdt
        self.state["balance"] = round(self.state["balance"] + pnl_usdt, 4)

        return {
            "symbol": pos.symbol,
            "direction": pos.direction,
            "exit_price": round(price, 8),
            "pnl_usdt": round(pnl_usdt, 4),
            "pnl_pct": round((pnl_usdt / (pos.entry_price * close_qty)) * 100, 4) if pos.entry_price > 0 else 0.0,
            "qty_closed": round(close_qty, 6),
            "remaining_qty": round(pos.remaining_qty, 6),
            "reason": reason,
            "entry_price": pos.entry_price,
            "group_name": pos.group_name,
        }

    def _close_full(self, pos: Position, price: float, now_str: str, reason: str,
                    funding_map: dict[str, float]) -> Optional[dict]:
        """全部平仓剩余仓位，计入资金费估算并记录历史。"""
        if pos.remaining_qty <= 0:
            return None

        pnl_usdt = self._pnl_usdt(pos, pos.remaining_qty, price)

        # 资金费率估算（仅做参考）
        if ENABLE_FUNDING_PNL and pos.entry_funding_pct is not None:
            funding_exit = funding_map.get(pos.symbol)
            if funding_exit is not None:
                hours = self._holding_hours(pos.entry_time)
                # 负费率下做空收费用（正收益），做多付费用；反之亦然
                # funding_exit 为百分数（如 -0.9187 表示 -0.9187%），需除以 100 换算成小数
                sign = -1.0 if pos.direction == "SHORT" else 1.0
                funding_pnl = pos.remaining_qty * pos.entry_price * sign * (funding_exit / 100.0) * (hours / 8.0)
                pnl_usdt += funding_pnl

        # 该笔总盈亏 = 已实现(分批止盈部分) + 剩余仓位盈亏(+资金费估算)
        total_pnl = pos.realized_pnl + pnl_usdt

        pos.status = "CLOSED"
        pos.exit_price = price
        pos.exit_time = now_str
        pos.pnl_usdt = round(total_pnl, 4)
        pos.pnl_pct = round((total_pnl / (pos.entry_price * pos.quantity)) * 100, 4) if pos.entry_price > 0 else 0.0
        pos.close_reason = reason

        # 余额只增剩余部分的盈亏（分批止盈部分已在 _close_partial 累加过）
        self.state["balance"] = round(self.state["balance"] + pnl_usdt, 4)
        self.state["history"].append(asdict(pos))

        # 完全平仓后，对该币种设置反向冷却（避免立刻反向再被收割）
        self.state.setdefault("cooldowns", {})[pos.symbol] = {
            "ts": int(time.time()),
            "direction": pos.direction,
        }
        # 亏损冷却：本笔总盈亏为负 -> 记录该币种亏损时间，冷却期内禁止再开仓
        if total_pnl < 0:
            self.state.setdefault("loss_cooldowns", {})[pos.symbol] = int(time.time())

        return {
            "symbol": pos.symbol,
            "direction": pos.direction,
            "entry_price": pos.entry_price,
            "exit_price": round(price, 8),
            "pnl_usdt": round(pnl_usdt, 4),
            "pnl_pct": pos.pnl_pct,
            "qty_closed": round(pos.remaining_qty, 6),
            "remaining_qty": 0,
            "reason": reason,
            "group_name": pos.group_name,
        }

    def _pnl_usdt(self, pos: Position, qty: float, price: float) -> float:
        """真实盈亏 = 平仓数量 × 价差（天然带杠杆，因为 quantity = notional / entry_price）。"""
        if pos.direction == "LONG":
            return qty * (price - pos.entry_price)
        return qty * (pos.entry_price - price)

    # ------------------------------------------------------------------ #
    # 统计
    # ------------------------------------------------------------------ #
    def get_stats(self) -> dict:
        history = self.state.get("history", [])
        open_count = len([p for p in self.state.get("positions", []) if p["status"] == "OPEN"])
        initial = self.state.get("initial_balance", INITIAL_BALANCE)

        if not history:
            return {
                "balance": self.state["balance"],
                "initial_balance": initial,
                "total_pnl": 0.0,
                "total_pct": round((self.state["balance"] - initial) / initial * 100, 2) if initial else 0.0,
                "total_trades": 0,
                "winning": 0,
                "losing": 0,
                "win_rate": 0.0,
                "max_drawdown": 0.0,
                "open_positions": open_count,
            }

        pnls = [h.get("pnl_usdt", 0.0) for h in history]
        # 总盈亏以账户余额差为准（余额已包含分批止盈的部分平仓盈亏）
        total_pnl = round(self.state["balance"] - initial, 4)
        winning = sum(1 for x in pnls if x > 0)
        losing = sum(1 for x in pnls if x < 0)
        win_rate = round(winning / len(pnls) * 100, 2)

        equity = initial
        peak = initial
        max_dd = 0.0
        for x in pnls:
            equity += x
            if equity > peak:
                peak = equity
            dd = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

        total_pct = round((self.state["balance"] - initial) / initial * 100, 2) if initial else 0.0
        return {
            "balance": self.state["balance"],
            "initial_balance": initial,
            "total_pnl": total_pnl,
            "total_pct": total_pct,
            "total_trades": len(pnls),
            "winning": winning,
            "losing": losing,
            "win_rate": win_rate,
            "max_drawdown": round(max_dd, 2),
            "open_positions": open_count,
        }

    def format_stats_report(self) -> str:
        s = self.get_stats()
        lines = [
            "=== 模拟交易统计 (Paper Trading) ===",
            f"当前余额：{s['balance']:.2f} USDT (初始 {s['initial_balance']:.2f} USDT)",
            f"总盈亏：{s['total_pnl']:+.2f} USDT ({s['total_pct']:+.2f}%)",
            f"已平仓交易：{s['total_trades']} 笔 | 胜 {s['winning']} / 负 {s['losing']} | 胜率 {s['win_rate']:.1f}%",
            f"最大回撤：{s['max_drawdown']:.2f}%",
            f"当前持仓：{s['open_positions']} 笔",
            "==================================",
        ]
        return "\n".join(lines)
