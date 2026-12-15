"""500 USDT 模拟交易跟踪器（Paper Trading）。

- 初始资金、每笔仓位比例、止盈止损均可通过环境变量配置。
- 杠杆按当前币种在 Binance U本位永续上的最大可用杠杆下单（通过 leverageBracket 接口动态获取并缓存）。
- 信号方向映射：PUMP -> 做多(LONG)，DUMP -> 做空(SHORT)。
- 持仓触及止盈/止损时自动平仓，并累计余额与历史交易。
- 所有状态持久化到本地 JSON 文件，支持跨运行跟踪。
"""
import json
import os
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Optional

import httpx

BINANCE_FAPI = "https://fapi.binance.com"

INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "500"))
POSITION_SIZE_PCT = float(os.getenv("POSITION_SIZE_PCT", "0.10"))  # 每笔使用余额的 10%
FALLBACK_LEVERAGE = int(os.getenv("FALLBACK_LEVERAGE", "5"))      # 查询失败时的备用杠杆
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "2.0"))          # 价格反向 2% 止损
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "4.0"))      # 价格顺向 4% 止盈
STATE_FILE = os.getenv("PAPER_STATE_FILE", "paper_state.json")


@dataclass
class Position:
    symbol: str
    direction: str          # LONG | SHORT
    entry_price: float
    entry_time: str
    quantity: float
    notional: float         # 名义价值（含杠杆）
    leverage: int           # 实际使用的杠杆（该币种最大可用杠杆）
    stop_loss: float
    take_profit: float
    group_name: str = ""
    status: str = "OPEN"
    exit_price: Optional[float] = None
    exit_time: Optional[str] = None
    pnl_usdt: Optional[float] = None
    pnl_pct: Optional[float] = None
    close_reason: Optional[str] = None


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
                return data
            except Exception:
                pass
        return {
            "balance": INITIAL_BALANCE,
            "initial_balance": INITIAL_BALANCE,
            "positions": [],
            "history": [],
        }

    def save(self) -> None:
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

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

    def has_open_position(self, symbol: str) -> bool:
        return any(
            p["symbol"] == symbol and p["status"] == "OPEN"
            for p in self.state["positions"]
        )

    def has_any_open_position(self) -> bool:
        """全局是否已有任一未平仓持仓（同一时间只允许一个持仓）。"""
        return any(p["status"] == "OPEN" for p in self.state["positions"])

    def open_position(
        self,
        symbol: str,
        direction: str,  # PUMP | DUMP
        price: float,
        group_name: str = "",
        client: Optional[httpx.Client] = None,
    ) -> Optional[Position]:
        """记录一笔模拟开仓。若已有任一未平仓持仓（同一时间只允许一个持仓）则跳过，返回 None。

        注意：提醒逻辑不受影响，其它币种机会仍会推送提醒，但在当前持仓平仓前不开新仓。
        杠杆使用该币种在 Binance 上的最大可用杠杆（通过 leverageBracket 查询）。
        """
        if price <= 0 or self.has_any_open_position():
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

        if direction == "PUMP":
            trade_dir = "LONG"
            stop_loss = price * (1 - STOP_LOSS_PCT / 100.0)
            take_profit = price * (1 + TAKE_PROFIT_PCT / 100.0)
        else:  # DUMP
            trade_dir = "SHORT"
            stop_loss = price * (1 + STOP_LOSS_PCT / 100.0)
            take_profit = price * (1 - TAKE_PROFIT_PCT / 100.0)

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
            group_name=group_name,
            status="OPEN",
        )
        self.state["positions"].append(asdict(pos))
        self.save()
        return pos

    def check_positions(self, price_map: dict[str, float]) -> list[dict]:
        """检查所有持仓，触及止盈/止损则平仓。返回本次平仓记录列表。"""
        closed: list[dict] = []
        remaining: list[dict] = []

        for pos in self.state["positions"]:
            if pos["status"] != "OPEN":
                remaining.append(pos)
                continue

            price = price_map.get(pos["symbol"])
            if price is None or price <= 0:
                remaining.append(pos)
                continue

            direction = pos["direction"]
            sl = pos["stop_loss"]
            tp = pos["take_profit"]
            exit_price: Optional[float] = None
            reason: Optional[str] = None

            if direction == "LONG":
                if price <= sl:
                    exit_price, reason = sl, "stop_loss"
                elif price >= tp:
                    exit_price, reason = tp, "take_profit"
            else:  # SHORT
                if price >= sl:
                    exit_price, reason = sl, "stop_loss"
                elif price <= tp:
                    exit_price, reason = tp, "take_profit"

            if exit_price is not None:
                self._close_position(pos, exit_price, reason)
                closed.append({
                    "symbol": pos["symbol"],
                    "direction": direction,
                    "entry_price": pos["entry_price"],
                    "exit_price": exit_price,
                    "pnl_usdt": pos["pnl_usdt"],
                    "pnl_pct": pos["pnl_pct"],
                    "reason": reason,
                })
            else:
                remaining.append(pos)

        self.state["positions"] = remaining
        if closed:
            self.save()
        return closed

    def _close_position(self, pos: dict, exit_price: float, reason: str) -> None:
        entry = pos["entry_price"]
        direction = pos["direction"]
        if direction == "LONG":
            pnl_pct = ((exit_price - entry) / entry) * 100.0
        else:
            pnl_pct = ((entry - exit_price) / entry) * 100.0

        margin = pos["notional"] / pos["leverage"]
        pnl_usdt = margin * (pnl_pct / 100.0)

        pos["status"] = "CLOSED"
        pos["exit_price"] = exit_price
        pos["exit_time"] = self._utc_now()
        pos["pnl_usdt"] = round(pnl_usdt, 4)
        pos["pnl_pct"] = round(pnl_pct, 4)
        pos["close_reason"] = reason

        self.state["balance"] = round(self.state["balance"] + pnl_usdt, 4)
        self.state["history"].append(pos)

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
        total_pnl = round(sum(pnls), 4)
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
