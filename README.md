# crypto-scanner

Binance USDT 永续合约双向急涨 / 急跌扫描器（带 500 USDT 模拟交易跟踪）。

## 功能特性

- **双向监控**：支持急涨（PUMP）和急跌（DUMP）双引擎，通过环境变量 `SCAN_MODE` 切换（`both` / `pump` / `dump`）
- **双分组差异化阈值**：`MAJOR`（主流币组）与 `HIGH_VOL`（高波动/山寨组）分别设置独立的涨跌幅、OI 变化、量比阈值和冷却时间
- **冷却去重与二次突破**：相同方向 + 分组 + 币种在冷却期内不重复提醒；价格再突破 `re_alert_pct` 后会再次告警
- **OI + 资金费率盘面判别**：基于持仓量（OI）变化方向和资金费率，自动识别逼空延续、多空增仓博弈、止损回补、轧空风险等结构
- **Telegram HTML 通知**：配置 `TG_BOT_TOKEN` / `TG_CHAT_ID` 后推送异动提醒、模拟开仓与平仓消息；未配置则直接打印到控制台
- **500 USDT 模拟交易跟踪**（Paper Trading）：自动记录开仓、止盈/止损平仓、余额盈亏、胜率与最大回撤，状态持久化到本地 JSON
- **全市场覆盖**：默认扫描 Binance 全部可交易 USDT 永续（500+ 个），自动纳入新上线币种，不再受固定白名单限制
- **多币种分散 + 信号过滤**：最多同时持有 `MAX_OPEN_POSITIONS` 个持仓；仅对强信号（OI 同向 + 放量）、不过热、顺趋势的机会开仓，弱信号只提醒不开仓
- **动态最大杠杆**：开仓时通过 Binance `leverageBracket` 接口查询该币种最大可用杠杆（查询失败回退到备用杠杆）
- **ATR 长窗口止损 + 风险预算**：止损按较长周期 ATR 放宽（高波动币给更大空间），并按风险预算自适应缩放仓位，单笔风险固定（默认 1.5% 账户）。
- **摆动结构(HH/HL/LH/LL)**：识别更高的高点/更高的低点或更低的高点/更低的低点，逆结构拦截（做多拒下跌结构、做空拒上涨结构）。
- **5m 多均线启动确认（三通道 + 多空对称）**：①已多头/空头排列；②压缩突破/跌破（均线粘合 + 放量突破/跌破 + 金叉/死叉 + MACD）；③暴力突破/跌破（无横盘，放量≥3x + 大实体 + 穿越均线群），可豁免逆势/回撤/结构拦截。

## 项目结构

```
crypto-scanner/
├── scanner.py            # 主扫描脚本（扫描、告警、集成模拟交易）
├── paper_trader.py       # 500 USDT 模拟交易跟踪器（开仓/平仓/统计）
├── load_env.py           # 轻量 .env 加载器（无需额外依赖）
├── requirements.txt      # Python 依赖（httpx）
├── .env.example          # 配置模板（复制为 .env 后填写真实值）
├── .gitignore            # 排除 .env、运行时状态文件等
└── README.md             # 本说明文件
```

运行时会在同目录下生成以下文件（已 `.gitignore` 排除，不会提交）：
- `.env` —— 你的 Telegram 凭证与运行配置（**勿提交到 GitHub**）
- `alert_state.json` —— 告警冷却状态
- `paper_state.json` —— 模拟交易账户状态

## 快速开始

### 1. 克隆仓库

```bash
git clone https://github.com/cjqyxq/crypto-scanner.git
cd crypto-scanner
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 配置环境变量

复制模板并填写你的真实值：

```bash
copy .env.example .env   # Windows PowerShell
# 或
cp .env.example .env     # Linux/macOS
```

编辑 `.env`，至少填写：

| 变量 | 说明 | 示例 |
|------|------|------|
| `TG_BOT_TOKEN` | Telegram Bot Token（可选，不填则仅打印控制台） | `123456:ABC-DEF...` |
| `TG_CHAT_ID` | Telegram Chat ID（可选） | `987654321` |
| `SCAN_MODE` | 扫描模式：`both` / `pump` / `dump` | `both` |
| `MAX_WORKERS` | 并发线程数 | `8` |
| `INITIAL_BALANCE` | 模拟初始资金（USDT） | `500` |
| `POSITION_SIZE_PCT` | 每笔使用余额比例 | `0.10` |
| `FALLBACK_LEVERAGE` | 查询失败时的备用杠杆 | `5` |
| `DEFAULT_SL_PCT` | 固定止损（价格反向百分比，兜底） | `2.0` |
| `TP1_QTY_PCT` | 第一档止盈平掉仓位比例 | `0.50` |
| `TRAILING_ACTIVATE_PCT` | 移动止损激活的浮盈阈值 | `2.0` |
| `TRAILING_CALLBACK_PCT` | 移动止损回撤幅度 | `1.0` |
| `ENABLE_TRAILING` | 启用移动止损 | `true` |
| `ENABLE_PARTIAL_TP` | 启用分批止盈 | `true` |
| `ENABLE_FUNDING_PNL` | 计入资金费率估算 | `true` |
| `STRONG_ONLY` | 仅对强信号开仓（OI 同向明显变化 + 放量） | `true` |
| `STRONG_VOL_RATIO` | 强信号的放量阈值（量比） | `1.5` |
| `OVERHEAT_PCT` | 短期波动超过此值不再追（过热过滤） | `12.0` |
| `TREND_FILTER` | 顺势过滤（结合 1h 趋势） | `true` |
| `TREND_EMA_PERIOD` | 趋势判断的 EMA 周期 | `20` |
| `ATR_SL_MULT` | ATR 动态止损倍数（宽档给高波动空间） | `3.0` |
| `SL_MIN_PCT` / `SL_MAX_PCT` | 止损百分比上下限 | `1.5` / `15.0` |
| `ATR_LONG_WINDOW` | 长窗口 ATR 根数(5m，48≈4h) | `48` |
| `RISK_PER_TRADE_PCT` | 每笔风险占账户比例(%)，仓位随止损自适应 | `1.5` |
| `MAX_SINGLE_NOTIONAL_MULT` | 单笔名义≤余额×倍数 | `3.0` |
| `ENABLE_STRUCTURE_FILTER` | 逆摆动结构(HH/HL、LH/LL)拦截 | `true` |
| `STRUCT_SWING_N` | 摆动点识别回看根数 | `3` |
| `ENABLE_MA_CONFIRM` | 5m 多均线排列启动确认 | `true` |
| `ENABLE_LAUNCH_DUAL` | PUMP 双通道（已多头排列 OR 压缩突破） | `true` |
| `MA_SQUEEZE_PCT` | 均线粘合度阈值(%) | `1.0` |
| `SQUEEZE_LOOKBACK` | 压缩窗口根数(5m) | `30` |
| `SQUEEZE_RANGE_PCT` | 压缩窗口振幅上限(%) | `3.0` |
| `BREAKOUT_VOL_RATIO` | 突破放量量比 | `2.5` |
| `ENABLE_MACD_CONFIRM` | MACD 动量确认 | `true` |
| `ENABLE_IMPULSE` | 暴力突破/跌破通道（无横盘直接放量+大实体穿越均线群） | `true` |
| `IMPULSE_VOL_RATIO` | 暴力启动放量倍数 | `3.0` |
| `IMPULSE_BODY_RATIO` | 暴力启动实体占比下限 | `0.6` |
| `ENABLE_IMPULSE_OVERRIDE` | 暴力启动豁免逆大周期/回撤/结构拦截 | `true` |
| `ENABLE_LAUNCH_OI_OVERRIDE` | 启动放量豁免 OI 门槛（爆发首波 OI 常滞后） | `true` |
| `ENABLE_STRUCT_STOP` | 结构止损（摆动低/高点 + 0.3×ATR 缓冲） | `true` |
| `STRUCT_STOP_BUFFER_ATR` / `STRUCT_STOP_LOOKBACK` / `STRUCT_STOP_MAX_MULT` | 结构止损缓冲(×ATR) / 回看根数 / 最大宽度(×ATR) | `0.3` / `24` / `4.0` |
| `ENABLE_TREND_VOL_RELAX` / `TREND_VOL_RATIO` | 趋势中继放宽量比（已均线排列可缩量至 0.8x） | `true` / `0.8` |
| `ENABLE_REENTRY` / `REENTRY_WINDOW_SECONDS` | 止损后趋势未破可再入（同向，窗口 2h） | `true` / `7200` |
| `ENABLE_PULLBACK_EMA_ENTRY` / `PULLBACK_EMA_TOL_PCT` | 回踩 EMA21 附近再入容差(%) | `true` / `1.5` |
| `ENABLE_ROLL` | 趋势滚仓（回踩锁利式加仓） | `true` |
| `ROLL_TRIGGER_PROFIT_PCT` | 整体浮盈≥此值才滚仓(%) | `2.0` |
| `ROLL_RISK_FROM_PROFIT_PCT` | 加仓最大亏损≤浮盈×此比例(%) | `50` |
| `ROLL_LOCK_PCT` | 滚仓后止损锁到 均价×(1±此值%) | `0.5` |
| `ROLL_LADDER` / `ROLL_LADDER_HIGH_PCT` / `ROLL_LOCK_HIGH_PCT` | 阶梯锁利（浮盈≥高档→更高锁利） | `true` / `4.0` / `2.0` |
| `ROLL_MIN_GAP_PCT` | 止损距加仓价最小间距(%) | `0.8` |
| `TREND_ALIGN_STRICT` | P0 顺势铁律：逆 1h 趋势一律不开仓（不被豁免） | `true` |
| `ENABLE_BIAS_FILTER` / `MAX_BIAS_PCT` | P1 乖离率防追高/追低（距 EMA21 超此值不开仓） | `true` / `2.5` |
| `ENABLE_LOSS_COOLDOWN` / `LOSS_COOLDOWN_SECONDS` | P1 亏损冷却：单笔亏损后同币种冷却(秒) | `true` / `3600` |
| `MAX_OPEN_POSITIONS` | 同时最多持仓数（多币种分散） | `3` |
| `REVERSE_COOLDOWN_SECONDS` | 同币种反向开仓冷却秒数 | `1800` |
| `SCAN_ALL` | 全市场扫描所有可交易 USDT 永续（覆盖新币） | `true` |
| `MIN_QUOTE_VOLUME` | 24h成交额下限(USDT)，0=不过滤 | `0` |
| `TREND_REQUIRE_ALIGN` | 要求 1h EMA20/EMA50 多空排列才开仓 | `true` |
| `BODY_RATIO_MIN` | 触发 K 线实体占比下限（过滤长影线诱多针） | `0.5` |
| `OI_MIN_INCREASE_PCT` | 强信号要求的最小 OI 增量(%) | `1.0` |
| `DRAWDOWN_LOOKBACK` | 中继回撤判断回看的 1h K 线数 | `48` |
| `DRAWDOWN_PCT` | 近期自高点跌幅超此值→屏蔽做多（死猫跳） | `6.0` |
| `RUNUP_PCT` | 近期自低点涨幅超此值→屏蔽做空 | `6.0` |
| `ENABLE_PYRAMID` | 启用同向盈利加仓（金字塔） | `true` |
| `ADD_PNL_PCT` | 浮盈达到此值(%)才加仓 | `2.0` |
| `ADD_MAX_TIMES` | 单笔最多加仓次数 | `2` |
| `ADD_RATIO` | 每次加仓量=首仓×ADD_RATIO^次数（递减） | `0.5` |
| `MAX_TOTAL_NOTIONAL_MULT` | 所有持仓总名义≤余额×此倍数 | `3.0` |
| `ENABLE_PULLBACK_ADD` | 回调加仓开关 | `true` |
| `PULLBACK_ADD_MIN_FLOAT` / `MAX_FLOAT` | 回调加仓的浮盈带(%) | `0.3` / `1.0` |
| `ADD_MIN_INTERVAL_SECONDS` | 两次加仓最小间隔(秒) | `600` |

### 4. 运行扫描

```bash
python scanner.py
```

示例用法：

```powershell
# 双向扫描（默认）
python scanner.py

# 仅扫描急涨
$env:SCAN_MODE="pump"; python scanner.py

# 仅扫描急跌
$env:SCAN_MODE="dump"; python scanner.py
```

建议配合计划任务（如每 5 分钟一次）定期运行，以实现持续监控与自动平仓检查。

## 模拟交易说明

扫描到触发阈值的信号后，先做**报警层噪音过滤**：逆大周期 / 中继回撤的急涨急跌**不再推送 Telegram 提醒**（仅在控制台打印 `[静默噪音]`，且不进入冷却状态）。通过报警层后，再经过以下**开仓前置过滤**才尝试建仓：

- **过热过滤**：短期已波动超过 `OVERHEAT_PCT`（如 12%）不再追，避免末端入场
- **实体占比过滤**：触发 K 线实体占比 < `BODY_RATIO_MIN` 视为长影线诱多/诱空针，跳过
- **强信号过滤**：仅当 OI 同向上升（≥ `OI_MIN_INCREASE_PCT`，过滤空头回补）且放量（量比 ≥ `STRONG_VOL_RATIO`）才开仓
- **趋势排列过滤**：要求 1h `EMA20/EMA50` 形成多头（做多）/空头（做空）排列，逆大周期不开仓
- **中继回撤惩罚**：近期自高点跌幅 ≥ `DRAWDOWN_PCT` 时屏蔽做多（防死猫跳）；近期自低点涨幅 ≥ `RUNUP_PCT` 时屏蔽做空
- **顺势铁律(P0)**：逆大周期一律不开仓——做多要求 1h 非空头排列、做空要求 1h 非多头排列，且**不被暴力启动/再入豁免**（`TREND_ALIGN_STRICT`）
- **回踩确认(P1)**：价格距 EMA21 乖离 > `MAX_BIAS_PCT` 视为追高/追低，不开仓、等回踩/反抽确认（`ENABLE_BIAS_FILTER`）
- **亏损冷却(P1)**：单笔亏损平仓后，该币种在 `LOSS_COOLDOWN_SECONDS` 内无论方向都不开新仓（`ENABLE_LOSS_COOLDOWN`），避免连续方向性收割

## 急跌中继 / 死猫跳噪音过滤

加密货币合约里，"急跌后的急涨"（死猫跳 / 空头回补 / 流动性猎杀）是假突破与扫损的最大噪音源。本项目从以下维度自动识别并过滤这类中继噪音（对应 `enable` 配置见上表）：

| 维度 | 判定依据 | 对应过滤 |
|------|----------|----------|
| **OI 与价格背离** | 急涨 + OI 下降 = 空头平仓回补的假反弹 | 强信号要求 OI 同向上升（`OI_MIN_INCREASE_PCT`） |
| **量能与影线** | 无量反抽、长上影线诱多针 | 量比门槛 + K 线实体占比（`BODY_RATIO_MIN`） |
| **大周期结构** | 4h/1h 空头排列下急涨多为中继回抽 | 1h EMA20/EMA50 多空排列（`TREND_REQUIRE_ALIGN`） |
| **前期跌幅惩罚** | 刚经历单边急跌后的反弹大概率是中继 | 自高点跌幅超 `DRAWDOWN_PCT` 屏蔽做多（`DRAWDOWN_LOOKBACK` 窗口） |

> 说明：完整的"回踩确认（Retest）"需要跨多轮跟踪观察列表，本项目以「实体占比 + 中继回撤惩罚」作为等效简化实现——放弃明显是影线/无量/逆势的中继脉冲，只在大周期顺向且未见显著反向急动时开仓。

## 趋势加仓（金字塔 + 回调加仓）

在强趋势中，对**已盈利**的同向持仓按纪律加仓以放大趋势收益，配合总敞口上限防止杠杆失控：

- **信号加仓（金字塔）**：收到新的顺向强信号、且该持仓当前浮盈 ≥ `ADD_PNL_PCT`（默认 2%）时加仓；加仓量 = 首仓 × `ADD_RATIO`（逐次递减），最多 `ADD_MAX_TIMES` 次。
- **回调加仓**：曾浮盈 ≥ `ADD_PNL_PCT` 后，价格回踩到浮盈 `PULLBACK_ADD_MIN_FLOAT ~ MAX_FLOAT` 带（如 +0.3%~+1.0%）且未破止损，视为"回踩企稳"补仓（要求价格低于/高于上次加仓价，确保是回踩而非追高）。
- **加仓后处理**：按加权平均成本重算持仓；止损**只上移不放宽**（已做第一档止盈的抬到保本均价以上）；止盈按新均价重算。
- **敞口红线**：所有持仓名义价值之和 ≤ 余额 × `MAX_TOTAL_NOTIONAL_MULT`（默认 3 倍），超限拒绝加仓。
- **加仓间隔**：两次加仓至少间隔 `ADD_MIN_INTERVAL_SECONDS`（默认 600 秒）。

> 设计原则：只在盈利上加仓、加仓量递减、止损随之上移、总敞口封顶——即"正金字塔"纪律，避免越涨越加（倒金字塔）导致回撤放大。

## 趋势滚仓（锁利式）

趋势良好时，价格回踩但整体仍盈利（≥`ROLL_TRIGGER_PROFIT_PCT`），可“滚仓”：在回踩支撑处加仓，并把止损上移到锁利线，把新增风险压缩到“浮盈的 ROLL_RISK_FROM_PROFIT_PCT%”以内。

- **触发**：整体浮盈 ≥ `ROLL_TRIGGER_PROFIT_PCT`（默认 2%）且从峰值回踩，加仓次数未达 `ADD_MAX_TIMES`。
- **锁利阶梯**：滚仓后止损上移到 `加仓后均价 × (1±ROLL_LOCK_PCT%)`；浮盈≥`ROLL_LADDER_HIGH_PCT`（4%）时升级为 `ROLL_LOCK_HIGH_PCT`（2%）。即“赚2%锁0.5%，赚4%锁2%”。
- **结构避让**：止损不得高于（做多）/不得低于（做空）“加仓价±ROLL_MIN_GAP_PCT%”，即下方留一点回踩空间；若回踩过深导致止损上不了锁利线，**宁可不滚仓**。
- **利润风险预算**：新增仓位的最大亏损 ≤ 浮盈 × `ROLL_RISK_FROM_PROFIT_PCT%`（默认50%），即使新加部分全被扫，整体仍净盈利。
- **加仓间隔**：两次滚仓至少间隔 `ADD_MIN_INTERVAL_SECONDS`；加仓量遵循 `ADD_RATIO` 递减，受总敞口 `MAX_TOTAL_NOTIONAL_MULT` 封顶。

> 核心：滚仓只在"整体仍盈利且止损能锁在保本之上"的前提下进行，保证新增风险被已有浮盈完全覆盖。

通过过滤后的建仓规则：

- **方向映射**：急涨 `PUMP → 做多 (LONG)`，急跌 `DUMP → 做空 (SHORT)`
- **保证金**：`当前余额 × POSITION_SIZE_PCT`
- **名义价值**：保证金 × 该币种最大可用杠杆
- **盈亏计算**：`平仓数量 × 价差`，天然包含杠杆放大效应，与实盘一致
- **ATR 动态止损**：止损 = `ATR × ATR_SL_MULT`，高波动币自动放宽，限制在 `SL_MIN_PCT ~ SL_MAX_PCT`
- **动态止盈**：按信号强度调整止盈幅度（强 `3%/7%`，中性 `2%/4%`，弱 `1.5%/2.5%`）
- **分批止盈**：第一档止盈达成后平掉 50% 仓位并将止损移至成本价（保本），剩余仓位继续持有
- **移动止损**：浮盈达到 `TRAILING_ACTIVATE_PCT` 后激活，随价格有利方向收紧止损（只收紧不放宽），锁住趋势利润
- **资金费率**：持仓期间按当前资金费率估算收支并计入盈亏（仅供参考）
- **多币种分散**：最多同时持有 `MAX_OPEN_POSITIONS` 个持仓，不再死卡单一币种
- **反向冷却**：同币种平仓后 `REVERSE_COOLDOWN_SECONDS` 内禁止反向开仓，避免反复被收割
- **统计**：每次运行结束打印余额、总盈亏、已平仓笔数、胜负、胜率、最大回撤、当前持仓数

模拟账户状态持久化到 `paper_state.json`，支持跨运行累计统计。

## 安全提醒

- `.env` 包含 Telegram Bot Token 等敏感信息，已列入 `.gitignore`，**绝不要提交到 GitHub 或公开分享**
- 若 Token 不慎泄露，请在 @BotFather 处 `/revoke` 撤销并重新生成

## 策略逻辑说明（三层过滤 + 风控）

本项目采用"启动识别 → 结构确认 → 风控执行"的三层架构：

### 1. 启动识别（5m 开仓）
- 放量 + 实体放大（`STRONG_VOL_RATIO`、`BODY_RATIO_MIN`）
- **多均线启动（三通道 + 多空对称）**：做多满足任一即可——①已多头排列 `EMA9>EMA21>EMA50` 且价站上；②**压缩突破**：均线粘合(≤`MA_SQUEEZE_PCT`) + 放量突破(量比≥`BREAKOUT_VOL_RATIO`) + MA9上穿MA20 + MACD柱翻多放大（`ENABLE_LAUNCH_DUAL`、`ENABLE_MACD_CONFIRM`），专抓"长期横盘均线粘合后突然放量拉升"的启动第一波；③**暴力突破**：放量≥`IMPULSE_VOL_RATIO` + 实体≥`IMPULSE_BODY_RATIO` + 一次性站上 EMA9/EMA21/EMA50 + 均线金叉 + MACD翻多，专抓"无横盘直接暴力拉升"（`ENABLE_IMPULSE`）。做空完全对称（`ma_bear` / `launch_breakout_short` / `impulse_short`）。
- **暴力启动豁免**：`ENABLE_IMPULSE_OVERRIDE=true` 时，触发暴力突破/跌破的强势启动可豁免逆大周期、中继回撤、逆结构三层拦截（否则这类信号在启动初期会被"1h 尚未转势/回撤过大/仍是旧结构"误杀）。
- **启动放量豁免 OI 门槛**（A）：`ENABLE_LAUNCH_OI_OVERRIDE` 下，暴力/压缩启动成立时不再要求 OI≥`OI_MIN_INCREASE_PCT`（爆发首波 OI 常滞后，否则只能等 OI 确认后追高）。
- **趋势中继放宽量比**（D）：已均线排列 + OI 同向增仓时，量比门槛降至 `TREND_VOL_RATIO`（默认 0.8），允许缩量回踩后再涨的趋势中继。
- **止损后再入 + 回踩 EMA 入场**（C+E）：同向持仓因止损出局后 `REENTRY_WINDOW_SECONDS`（默认 2h）内，若**趋势未破**（做多 `EMA21>EMA50 且价>EMA50`，做空对称，允许回踩到 EMA9 下方）且价格回踩至 EMA21 附近（±`PULLBACK_EMA_TOL_PCT`%），允许重新入场（豁免逆大周期/回撤/结构过滤）。
- 大周期趋势同向（`TREND_FILTER`，1h EMA20/EMA50）

### 2. 结构确认（摆动结构 HH/HL / LH/LL）
- 识别最近的摆动高点与低点，判断 `HH+HL`（上涨结构）或 `LH+LL`（下跌结构）
- **逆结构拦截**：做多时若出现 `LH+LL`，做空时若出现 `HH+HL`，跳过开仓（过滤死猫跳与中继反抽）

### 3. 风险控制（宽止损 + 结构止损 + 风险预算）
- **止损放宽**：`ATR_SL_MULT` 取 3.0，`SL_MAX_PCT` 放宽到 15.0%，并使用长窗口 ATR（48 根 5m≈4h），给高波动币足够回撤空间
- **结构止损**：在 ATR 止损基础上，把止损放到最近摆动低点下方（做多，-0.3×ATR）/ 摆动高点上方（做空，+0.3×ATR），取更宽者并用 `STRUCT_STOP_MAX_MULT`（默认 4×ATR）收敛上限
- **风险预算**：每笔固定承担 `RISK_PER_TRADE_PCT`（默认 1.5%）的账户风险；仓位 = 风险金额 ÷ 止损距离，因此止损越宽仓位越小，**单笔风险恒定**
- **单笔敞口上限**：`MAX_SINGLE_NOTIONAL_MULT`（默认 3 倍余额）

加仓与回调加仓：浮盈 ≥ `ADD_PNL_PCT` 才允许同向加仓（正金字塔，递减），加仓后止损上移、回撤加仓不追高。

## 免责声明

本项目仅供学习和模拟交易跟踪使用，不构成任何投资建议。加密货币交易风险极高，模拟结果不代表真实交易表现，使用者需自行承担所有风险。

## License

MIT License