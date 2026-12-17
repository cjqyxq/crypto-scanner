"""模拟盘盈利能力分析报告。

读取 paper_state.json，输出：账户盈亏、胜率、盈亏比、期望值、最大回撤、
按方向 / 按平仓原因统计、逐笔明细等。

用法：
    python report.py
可通过环境变量 PAPER_STATE_FILE 指定其它账本文件。
"""
import json
import os
from collections import defaultdict

STATE_FILE = os.getenv("PAPER_STATE_FILE", "paper_state.json")

REASON_LABEL = {
    "take_profit_1": "第一档止盈(部分)",
    "take_profit_2": "第二档止盈",
    "stop_loss": "止损",
}


def _load() -> dict:
    if not os.path.exists(STATE_FILE):
        raise FileNotFoundError(STATE_FILE)
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    try:
        d = _load()
    except FileNotFoundError:
        print(f"未找到账本文件 {STATE_FILE}，请先运行 scanner.py 产生模拟交易。")
        return

    initial = float(d.get("initial_balance", 500.0))
    balance = float(d.get("balance", initial))
    history = d.get("history", [])
    open_positions = [p for p in d.get("positions", []) if p.get("status") == "OPEN"]

    total_pnl = balance - initial
    total_pct = (total_pnl / initial * 100.0) if initial else 0.0

    print("=" * 60)
    print("            模拟盘盈利能力报告 (Paper Trading)")
    print("=" * 60)
    print(f"初始资金 : {initial:.2f} USDT")
    print(f"当前余额 : {balance:.2f} USDT")
    print(f"账户盈亏 : {total_pnl:+.2f} USDT  ({total_pct:+.2f}%)")
    print(f"当前持仓 : {len(open_positions)} 笔")
    print()

    if not history:
        print("暂无已平仓交易，暂时无法评估盈利能力。")
        return

    pnls = [float(h.get("pnl_usdt") or 0.0) for h in history]
    n = len(pnls)
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    flats = [x for x in pnls if x == 0]
    win_rate = len(wins) / n * 100.0
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")
    avg_win = (gross_profit / len(wins)) if wins else 0.0
    avg_loss = (gross_loss / len(losses)) if losses else 0.0
    expectancy = sum(pnls) / n
    best = max(pnls)
    worst = min(pnls)

    # 最大回撤（基于按平仓顺序的权益曲线）
    equity = initial
    peak = initial
    max_dd_pct = 0.0
    max_dd_usdt = 0.0
    for x in pnls:
        equity += x
        if equity > peak:
            peak = equity
        dd = peak - equity
        ddp = (dd / peak * 100.0) if peak > 0 else 0.0
        max_dd_pct = max(max_dd_pct, ddp)
        max_dd_usdt = max(max_dd_usdt, dd)

    print("—— 交易统计 ——")
    print(f"已平仓   : {n} 笔  (胜 {len(wins)} / 负 {len(losses)} / 平 {len(flats)})")
    print(f"胜率     : {win_rate:.1f}%")
    pf_str = f"{profit_factor:.2f}" if profit_factor != float("inf") else "∞"
    print(f"盈亏比   : {pf_str}  (总盈利 {gross_profit:.2f} / 总亏损 {gross_loss:.2f})")
    print(f"平均盈利 : {avg_win:+.2f}   平均亏损: {avg_loss:+.2f}   期望值/笔: {expectancy:+.2f}")
    print(f"单笔最大盈利: {best:+.2f}   单笔最大亏损: {worst:+.2f}")
    print(f"最大回撤 : {max_dd_pct:.2f}%  (约 -{max_dd_usdt:.2f} USDT)")

    # 滚仓统计
    rolled = [h for h in history if (h.get("add_count") or 0) > 0]
    rn = len(rolled)
    if rn > 0:
        rpnls = [float(h.get("pnl_usdt") or 0.0) for h in rolled]
        rwins = sum(1 for x in rpnls if x > 0)
        rwins_rate = rwins / rn * 100.0
        rgross = sum(x for x in rpnls if x > 0)
        rloss = -sum(x for x in rpnls if x < 0)
        rpf = (rgross / rloss) if rloss > 0 else float("inf")
        rpf_str = f"{rpf:.2f}" if rpf != float("inf") else "∞"
        print(f"滚仓笔数 : {rn} 笔 (胜 {rwins} / 负 {rn - rwins})")
        print(f"滚仓胜率 : {rwins_rate:.1f}%  盈亏比 {rpf_str}  (盈利 {rgross:+.2f} / 亏损 {rloss:+.2f})")
    else:
        print(f"滚仓笔数 : 0 笔")
    print()
    print("—— 按方向 ——")
    for direction in ("LONG", "SHORT"):
        sub = [h for h in history if h.get("direction") == direction]
        if not sub:
            continue
        sp = [float(h.get("pnl_usdt") or 0.0) for h in sub]
        sw = sum(1 for x in sp if x > 0)
        print(f"  {direction:5s}: {len(sub)} 笔, 胜率 {sw / len(sub) * 100:.0f}%, 盈亏 {sum(sp):+.2f} USDT")
    print()

    print("—— 按平仓原因 ——")
    grp = defaultdict(lambda: [0, 0.0])
    for h in history:
        r = h.get("close_reason") or "unknown"
        grp[r][0] += 1
        grp[r][1] += float(h.get("pnl_usdt") or 0.0)
    for r, (cnt, tot) in sorted(grp.items(), key=lambda kv: -kv[1][1]):
        print(f"  {REASON_LABEL.get(r, r):18s}: {cnt} 笔, 盈亏 {tot:+.2f}")
    print()

    print("—— 逐笔明细 (按时间顺序) ——")
    print(f"  {'平仓时间':21s}{'币种':16s}{'方向':6s}{'原因':11s}{'盈亏':>9s}{'盈亏%':>8s}{'滚仓':>6s}")
    for h in history:
        et = (h.get("exit_time") or "")[:19]
        sym = h.get("symbol", "")
        dirn = h.get("direction", "")
        reason = REASON_LABEL.get(h.get("close_reason", ""), h.get("close_reason", ""))
        pnl = float(h.get("pnl_usdt") or 0.0)
        pct = float(h.get("pnl_pct") or 0.0)
        ac = int(h.get("add_count") or 0)
        roll_tag = f"+{ac}仓" if ac > 0 else "-"
        print(f"  {et:21s}{sym:16s}{dirn:6s}{reason:11s}{pnl:+9.2f}{pct:+8.2f}{roll_tag:>6s}")
    print()

    hist_sum = sum(pnls)
    print("-" * 60)
    print(f"历史逐笔合计: {hist_sum:+.2f} USDT")
    print(f"账户实际盈亏: {total_pnl:+.2f} USDT (以余额为准)")
    if abs(hist_sum - total_pnl) > 0.5:
        print("注：两者差异来自旧版账本的分批止盈未累计（已修复）；此后新记录将一致。")
    print("-" * 60)


if __name__ == "__main__":
    main()
