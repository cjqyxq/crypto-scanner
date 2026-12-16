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
POSITION_SIZE_PCT = float(os.getenv("POSITION_SIZE_PCT", "0.10"))  # 每笔使用余额的 10%
FALLBACK_LEVERAGE = int(os.getenv("FALLBACK_LEVERAGE", "5"))      # 查询失败时的备用杠杆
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

# 多币种分散与反向冷却
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
REVERSE_COOLDOWN_SECONDS = int(os.getenv("REVERSE_COOLDOWN_SECONDS", "1800"))  # 同币种反向开仓冷却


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

    def __post_init__(self):
        if self.remaining_qty is None:
            self.remaining_qty = self.quantity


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
                return data
            except Exception:
                pass
        return {
            "balance": INITIAL_BALANCE,
            "initial_balance": INITIAL_BALANCE,
            "positions": [],
            "history": [],
            "cooldowns": {},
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
        - 同一币种不重复开仓。
        - 反向冷却：同币种平仓后 REVERSE_COOLDOWN_SECONDS 内禁止反向开仓（避免反复被收割）。
        - 杠杆使用该币种在 Binance 上的最大可用杠杆（leverageBracket 查询）。
        - 止损可用 ATR 动态传入（sl_pct），否则用 DEFAULT_SL_PCT。
        """
        if price <= 0:
            return None
        if self.count_open_positions() >= MAX_OPEN_POSITIONS:
            return None
        if self.has_open_position(symbol):
            return None

        trade_dir = "LONG" if direction == "PUMP" else "SHORT"

        # 反向冷却：平仓后短时间内不允许反向开仓
        cd = self.state.get("cooldowns", {}).get(symbol)
        if cd:
            elapsed = int(time.time()) - int(cd.get("ts", 0))
            if elapsed < REVERSE_COOLDOWN_SECONDS and cd.get("direction") != trade_dir:
                return None

        balance = self.state["balance"]
        margin = balance * POSITION_SIZE_PCT
        if margin <= 0:
            margin = balance
        if margin > balance:
            margin = balance

        leverage = self.fetch_max_leverage(client, symbol) if client else FALLBACK_LEVERAGE
        notional = margin * leverage
        quantity = notional / price

        strength = self._signal_strength(regime, trade_dir)
        tp1_pct, tp2_pct = self._tp_levels(strength)
        sl_use = sl_pct if (sl_pct is not None and sl_pct > 0) else DEFAULT_SL_PCT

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
        )
        self.state["positions"].append(asdict(pos))
        self.save()
        return pos

    # ------------------------------------------------------------------ #
    # 平仓逻辑
    # ------------------------------------------------------------------ #
    def check_positions(
        self,
        price_map: dict[str, float],
        funding_map: Optional[dict[str, float]] = None,
    ) -> list[dict]:
        """检查所有持仓，处理移动止损、分批止盈、最终止损/止盈。

        返回本次平仓记录列表（含部分平仓）。
        """
        if funding_map is None:
            funding_map = {}
        now_str = self._utc_now()

        closed: list[dict] = []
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

            # 1) 移动止损：更新 stop_loss / trailing_price
            self._apply_trailing(pos, price)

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

            # 未触发平仓，保留（可能已更新 stop_loss）
            remaining.append(asdict(pos))

        self.state["positions"] = remaining
        if closed:
            self.save()
        return closed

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
