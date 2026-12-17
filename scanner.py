import json
import os
import time

from load_env import load_dotenv
load_dotenv()  # 在读取任何环境变量/导入依赖模块之前加载 .env

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import httpx

from paper_trader import PaperTrader, TP1_QTY_PCT, TRAILING_ACTIVATE_PCT, TRAILING_CALLBACK_PCT

BINANCE_FAPI = "https://fapi.binance.com"

DEFAULT_TOP100_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT", "TRXUSDT", "HYPEUSDT", "ZECUSDT",
    "DOGEUSDT", "XMRUSDT", "LINKUSDT", "ADAUSDT", "XLMUSDT", "BCHUSDT", "NEARUSDT", "LTCUSDT",
    "CCUSDT", "XAUTUSDT", "AVAXUSDT", "UNIUSDT", "SUIUSDT", "GRAMUSDT", "HBARUSDT", "SHIBUSDT",
    "TAOUSDT", "CROUSDT", "PAXGUSDT", "PEPEUSDT", "PIEVERSEUSDT", "QNTUSDT", "ENAUSDT", "AAVEUSDT",
    "MUSDT", "JSTUSDT", "VVVUSDT", "PUMPUSDT", "ASTERUSDT", "ONDOUSDT", "SKYUSDT", "DOTUSDT",
    "MORPHOUSDT", "ALGOUSDT", "ICPUSDT", "WLDUSDT", "ETCUSDT", "MNTUSDT", "ARBUSDT", "KASUSDT",
    "JUPUSDT", "POLUSDT", "NIGHTUSDT", "RENDERUSDT", "XDCUSDT", "ATOMUSDT", "ZROUSDT", "MONUSDT",
    "VIRTUALUSDT", "PENGUUSDT", "CRVUSDT", "FILUSDT", "FETUSDT", "INJUSDT", "PENDLEUSDT", "ETHFIUSDT",
    "APTUSDT", "TIAUSDT", "LITUSDT", "PYTHUSDT", "TRUMPUSDT", "SPXUSDT", "DASHUSDT", "BONKUSDT",
    "STXUSDT", "SEIUSDT", "AEROUSDT", "RAYUSDT", "VETUSDT", "XTZUSDT", "CAKEUSDT", "BEAMXUSDT",
    "EDENUSDT", "ICNTUSDT",
]

DEFAULT_MAJOR_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "LINKUSDT", "AVAXUSDT", "SUIUSDT",
]

SCAN_MODE = os.getenv("SCAN_MODE", "both").strip().lower()  # both | pump | dump
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "8"))
STATE_FILE = os.getenv("STATE_FILE", "alert_state.json")

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")


def _env_bool(key: str, default: str = "true") -> bool:
    return os.getenv(key, default).strip().lower() in ("1", "true", "yes", "on")


# ---- 开仓过滤与止损增强 ----
STRONG_ONLY = _env_bool("STRONG_ONLY", "true")             # 仅对强信号开仓
STRONG_VOL_RATIO = float(os.getenv("STRONG_VOL_RATIO", "1.5"))  # 强信号放量阈值
OVERHEAT_PCT = float(os.getenv("OVERHEAT_PCT", "12.0"))    # 短期波动超过此值不再追
TREND_FILTER = _env_bool("TREND_FILTER", "true")           # 顺势过滤（结合 1h 趋势）
TREND_EMA_PERIOD = int(os.getenv("TREND_EMA_PERIOD", "20"))
ATR_SL_MULT = float(os.getenv("ATR_SL_MULT", "3.0"))       # 止损 = ATR × 倍数（放宽给高波动空间）
SL_MIN_PCT = float(os.getenv("SL_MIN_PCT", "1.5"))         # 止损百分比下限
SL_MAX_PCT = float(os.getenv("SL_MAX_PCT", "15.0"))        # 止损百分比上限（放宽）

# ---- 止损长窗口 + 风险预算仓控 ----
ATR_LONG_WINDOW = int(os.getenv("ATR_LONG_WINDOW", "48"))          # 长窗口 ATR 根数(5m，48≈4h)
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.5"))  # 每笔风险占账户比例(%)
MAX_SINGLE_NOTIONAL_MULT = float(os.getenv("MAX_SINGLE_NOTIONAL_MULT", "3.0"))  # 单笔名义≤余额×倍数

# ---- 摆动结构(HH/HL) & 多均线启动确认 ----
ENABLE_STRUCTURE_FILTER = _env_bool("ENABLE_STRUCTURE_FILTER", "true")  # 逆结构拦截
STRUCT_SWING_N = int(os.getenv("STRUCT_SWING_N", "3"))                  # swing 识别回看根数
ENABLE_MA_CONFIRM = _env_bool("ENABLE_MA_CONFIRM", "true")              # 5m 多均线启动确认

# ---- 快速上涨启动识别（压缩蓄势 + 放量突破 + MACD）----
ENABLE_LAUNCH_DUAL = _env_bool("ENABLE_LAUNCH_DUAL", "true")   # PUMP 双通道（已多头排列 OR 压缩突破）
MA_SQUEEZE_PCT = float(os.getenv("MA_SQUEEZE_PCT", "1.0"))     # 均线粘合度阈值(%)
SQUEEZE_LOOKBACK = int(os.getenv("SQUEEZE_LOOKBACK", "30"))    # 压缩窗口根数(5m)
SQUEEZE_RANGE_PCT = float(os.getenv("SQUEEZE_RANGE_PCT", "3.0"))  # 压缩窗口振幅上限(%)
BREAKOUT_VOL_RATIO = float(os.getenv("BREAKOUT_VOL_RATIO", "2.5"))  # 突破放量量比
ENABLE_MACD_CONFIRM = _env_bool("ENABLE_MACD_CONFIRM", "true")  # MACD 动量确认

# ---- 暴力突破/跌破（无横盘，直接放量+大实体+穿越均线群）----
ENABLE_IMPULSE = _env_bool("ENABLE_IMPULSE", "true")            # 启用暴力突破/跌破通道
IMPULSE_VOL_RATIO = float(os.getenv("IMPULSE_VOL_RATIO", "3.0"))   # 暴力启动放量倍数
IMPULSE_BODY_RATIO = float(os.getenv("IMPULSE_BODY_RATIO", "0.6")) # 暴力启动实体占比下限
ENABLE_IMPULSE_OVERRIDE = _env_bool("ENABLE_IMPULSE_OVERRIDE", "true")  # 暴力启动豁免逆势/回撤/结构拦截

# ---- 趋势捕捉增强（A 启动OI豁免 / B 结构止损 / C+E 止损后再入 / D 趋势中继放宽量比）----
ENABLE_LAUNCH_OI_OVERRIDE = _env_bool("ENABLE_LAUNCH_OI_OVERRIDE", "true")  # A: 启动放量豁免 OI 门槛
ENABLE_STRUCT_STOP = _env_bool("ENABLE_STRUCT_STOP", "true")               # B: 结构止损（摆动低/高点外缓冲）
STRUCT_STOP_BUFFER_ATR = float(os.getenv("STRUCT_STOP_BUFFER_ATR", "0.3"))  # B: 结构止损缓冲(×ATR)
STRUCT_STOP_LOOKBACK = int(os.getenv("STRUCT_STOP_LOOKBACK", "24"))         # B: 结构止损回看根数(5m)
STRUCT_STOP_MAX_MULT = float(os.getenv("STRUCT_STOP_MAX_MULT", "4.0"))      # B: 结构止损最大宽度(×ATR)
ENABLE_TREND_VOL_RELAX = _env_bool("ENABLE_TREND_VOL_RELAX", "true")       # D: 趋势中继放宽量比
TREND_VOL_RATIO = float(os.getenv("TREND_VOL_RATIO", "0.8"))               # D: 趋势中继量比下限
ENABLE_REENTRY = _env_bool("ENABLE_REENTRY", "true")                       # C: 止损后趋势未破再入场
REENTRY_WINDOW_SECONDS = int(os.getenv("REENTRY_WINDOW_SECONDS", "7200"))  # C: 止损后再入有效窗口(2h)
ENABLE_PULLBACK_EMA_ENTRY = _env_bool("ENABLE_PULLBACK_EMA_ENTRY", "true") # E: 回踩 EMA21 附近再入
PULLBACK_EMA_TOL_PCT = float(os.getenv("PULLBACK_EMA_TOL_PCT", "1.5"))     # E: 价格距 EMA21 容差(%)

# ---- P0：大周期顺势铁律（逆 1h 趋势一律不开仓，不被暴力启动/再入豁免）----
TREND_ALIGN_STRICT = _env_bool("TREND_ALIGN_STRICT", "true")  # 做多须非1h空头、做空须非1h多头，且不可豁免
# ---- P1：回踩确认入场（乖离率防追高/追低）----
ENABLE_BIAS_FILTER = _env_bool("ENABLE_BIAS_FILTER", "true")  # 价格距 EMA21 乖离过大则不开仓（等回踩/反抽）
MAX_BIAS_PCT = float(os.getenv("MAX_BIAS_PCT", "2.5"))        # 乖离率上限(%)，超过视为追高/追低

# ---- 监控范围 ----
SCAN_ALL = _env_bool("SCAN_ALL", "true")                   # 全市场扫描（所有可交易 USDT 永续）
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "0"))  # 24h成交额下限(USDT)，0=不过滤

# ---- 急跌中继 / 死猫跳 噪音过滤 ----
TREND_REQUIRE_ALIGN = _env_bool("TREND_REQUIRE_ALIGN", "true")  # 要求 1h EMA20/EMA50 多头(做多)或空头(做空)排列
BODY_RATIO_MIN = float(os.getenv("BODY_RATIO_MIN", "0.5"))      # 触发K线实体占比下限（过滤长影线诱多/诱空针）
OI_MIN_INCREASE_PCT = float(os.getenv("OI_MIN_INCREASE_PCT", "1.0"))  # 强信号要求的最小 OI 增量(%)
DRAWDOWN_LOOKBACK = int(os.getenv("DRAWDOWN_LOOKBACK", "48"))   # 回看 1h K线数量（48=2天）
DRAWDOWN_PCT = float(os.getenv("DRAWDOWN_PCT", "6.0"))          # 近期自高点跌幅超过此值 -> 屏蔽急涨(做多)
RUNUP_PCT = float(os.getenv("RUNUP_PCT", "6.0"))                # 近期自低点涨幅超过此值 -> 屏蔽急跌(做空)


@dataclass(frozen=True)
class GroupConfig:
    name: str
    label: str
    drop_threshold_pct: float
    pump_threshold_pct: float
    oi_change_threshold_pct: float
    vol_surge_ratio: float
    cooldown_seconds: int
    re_alert_pct: float


MAJOR_CONFIG = GroupConfig(
    name="MAJOR",
    label="主流币组",
    drop_threshold_pct=float(os.getenv("MAJOR_DROP_THRESHOLD_PCT", "1.8")),
    pump_threshold_pct=float(os.getenv("MAJOR_PUMP_THRESHOLD_PCT", "2.0")),
    oi_change_threshold_pct=float(os.getenv("MAJOR_OI_CHANGE_THRESHOLD_PCT", "1.0")),
    vol_surge_ratio=float(os.getenv("MAJOR_VOL_SURGE_RATIO", "1.5")),
    cooldown_seconds=int(os.getenv("MAJOR_COOLDOWN_SECONDS", "600")),
    re_alert_pct=float(os.getenv("MAJOR_RE_ALERT_PCT", "1.5")),
)

HIGH_VOL_CONFIG = GroupConfig(
    name="HIGH_VOL",
    label="高波动/山寨组",
    drop_threshold_pct=float(os.getenv("HIGH_VOL_DROP_THRESHOLD_PCT", "3.5")),
    pump_threshold_pct=float(os.getenv("HIGH_VOL_PUMP_THRESHOLD_PCT", "4.5")),
    oi_change_threshold_pct=float(os.getenv("HIGH_VOL_OI_CHANGE_THRESHOLD_PCT", "2.0")),
    vol_surge_ratio=float(os.getenv("HIGH_VOL_VOL_SURGE_RATIO", "1.8")),
    cooldown_seconds=int(os.getenv("HIGH_VOL_COOLDOWN_SECONDS", "900")),
    re_alert_pct=float(os.getenv("HIGH_VOL_RE_ALERT_PCT", "2.5")),
)


def parse_symbol_env(env_key: str, fallback: list[str]) -> list[str]:
    raw = os.getenv(env_key, "").strip()
    if raw:
        items = [s.strip().upper() for s in raw.split(",") if s.strip()]
    else:
        items = list(fallback)
    return list(dict.fromkeys(items))


def build_grouped_symbols(active_symbols: set[str], quote_volumes: dict[str, float] | None = None) -> dict[str, list[str]]:
    """构建监控分组。

    - MAJOR：主流币组（默认 10 个，仅保留可交易者）。
    - HIGH_VOL：
        * 若显式设置 HIGH_VOL_SYMBOLS -> 用该白名单；
        * 否则若 SCAN_ALL=true -> 扫描全市场所有可交易 USDT 永续（排除主流币组）；
        * 否则退回固定 DEFAULT_TOP100_SYMBOLS 白名单。
    """
    major_syms = [s for s in parse_symbol_env("MAJOR_SYMBOLS", DEFAULT_MAJOR_SYMBOLS) if s in active_symbols]
    major_set = set(major_syms)

    if os.getenv("HIGH_VOL_SYMBOLS", "").strip():
        high_vol_syms = [s for s in parse_symbol_env("HIGH_VOL_SYMBOLS", []) if s in active_symbols]
    elif SCAN_ALL:
        candidates = [s for s in active_symbols if s not in major_set]
        if quote_volumes is not None and MIN_QUOTE_VOLUME > 0:
            candidates = [s for s in candidates if quote_volumes.get(s, 0.0) >= MIN_QUOTE_VOLUME]
        high_vol_syms = sorted(candidates)
    else:
        base_high_vol = [s for s in DEFAULT_TOP100_SYMBOLS if s not in major_set]
        for focus_sym in ("EDENUSDT", "ICNTUSDT"):
            if focus_sym not in major_set and focus_sym not in base_high_vol:
                base_high_vol.append(focus_sym)
        high_vol_syms = list(dict.fromkeys(base_high_vol))

    return {
        MAJOR_CONFIG.name: major_syms,
        HIGH_VOL_CONFIG.name: high_vol_syms,
    }


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def fetch_active_perpetuals(client: httpx.Client) -> set[str]:
    resp = client.get(f"{BINANCE_FAPI}/fapi/v1/exchangeInfo")
    resp.raise_for_status()
    data = resp.json()
    active = set()
    for item in data.get("symbols", []):
        if (
            item.get("contractType") == "PERPETUAL"
            and item.get("quoteAsset") == "USDT"
            and item.get("status") == "TRADING"
        ):
            active.add(item["symbol"])
    return active


def fetch_funding_map(client: httpx.Client) -> dict[str, float]:
    resp = client.get(f"{BINANCE_FAPI}/fapi/v1/premiumIndex")
    resp.raise_for_status()
    funding_map: dict[str, float] = {}
    for row in resp.json():
        sym = row.get("symbol")
        rate_str = row.get("lastFundingRate")
        if sym and rate_str is not None:
            try:
                funding_map[sym] = float(rate_str) * 100.0
            except ValueError:
                pass
    return funding_map


def fetch_prices(client: httpx.Client, symbols: set[str]) -> dict[str, float]:
    if not symbols:
        return {}
    resp = client.get(f"{BINANCE_FAPI}/fapi/v1/ticker/price")
    resp.raise_for_status()
    prices: dict[str, float] = {}
    for row in resp.json():
        sym = row.get("symbol")
        if sym in symbols:
            try:
                prices[sym] = float(row["price"])
            except (KeyError, ValueError):
                pass
    return prices


def fetch_quote_volumes(client: httpx.Client) -> dict[str, float]:
    """获取所有合约 24h 成交额（quoteVolume，USDT），用于按成交额过滤小币。"""
    resp = client.get(f"{BINANCE_FAPI}/fapi/v1/ticker/24hr")
    resp.raise_for_status()
    volumes: dict[str, float] = {}
    for row in resp.json():
        sym = row.get("symbol")
        qv = row.get("quoteVolume")
        if sym and qv is not None:
            try:
                volumes[sym] = float(qv)
            except ValueError:
                pass
    return volumes


def _ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def _ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out: list[float] = []
    ema = values[0]
    for i, v in enumerate(values):
        ema = v if i == 0 else v * k + ema * (1 - k)
        out.append(ema)
    return out


def _macd_hist(closes: list[float]) -> list[float]:
    """MACD(12,26,9) 柱状体序列。"""
    if len(closes) < 26:
        return [0.0] * len(closes)
    e12 = _ema_series(closes, 12)
    e26 = _ema_series(closes, 26)
    macd = [a - b for a, b in zip(e12, e26)]
    sig = _ema_series(macd, 9)
    return [m - s for m, s in zip(macd, sig)]


def detect_structure(klines: list, n: int = 3) -> dict:
    """基于 K 线摆动点识别 HH/HL（上涨结构）与 LH/LL（下跌结构）。

    n 为摆动点两侧回看根数（越大越平滑）。返回 up_structure/down_structure 及明细。
    """
    highs = [float(k[2]) for k in klines]
    lows = [float(k[3]) for k in klines]
    sh: list[float] = []
    sl: list[float] = []
    for i in range(n, len(highs) - n):
        if highs[i] >= max(highs[i - n:i + n + 1]):
            sh.append(highs[i])
        if lows[i] <= min(lows[i - n:i + n + 1]):
            sl.append(lows[i])
    hh = len(sh) >= 2 and sh[-1] > sh[-2]
    lh = len(sh) >= 2 and sh[-1] < sh[-2]
    hl = len(sl) >= 2 and sl[-1] > sl[-2]
    ll = len(sl) >= 2 and sl[-1] < sl[-2]
    return {
        "hh": hh, "hl": hl, "lh": lh, "ll": ll,
        "up_structure": hh and hl,
        "down_structure": lh and ll,
    }


def fetch_market_context(client: httpx.Client, symbol: str) -> dict:
    """获取大周期(1h)市场结构：EMA20/EMA50 多空排列 + 近期回撤/涨幅。

    返回字段：
      bullish / bearish: EMA20 与 EMA50 排列方向（且 Close 站上/跌破 EMA50）
      drawdown_pct: 近 DRAWDOWN_LOOKBACK 根 1h K 线自最高点的跌幅(%)
      runup_pct:    自最低点的涨幅(%)
    拉取失败时返回中性值（放行）。
    """
    neutral = {"bullish": True, "bearish": True, "drawdown_pct": 0.0, "runup_pct": 0.0,
               "ema20": 0.0, "ema50": 0.0, "last": 0.0}
    try:
        resp = client.get(
            f"{BINANCE_FAPI}/fapi/v1/klines",
            params={"symbol": symbol, "interval": "1h", "limit": max(60, DRAWDOWN_LOOKBACK + 2)},
        )
        resp.raise_for_status()
        ks = resp.json()
        closes = [float(k[4]) for k in ks]
        highs = [float(k[2]) for k in ks]
        lows = [float(k[3]) for k in ks]
        if len(closes) < 2:
            return neutral
        last = closes[-1]
        ema20 = _ema(closes, 20)
        ema50 = _ema(closes, 50)
        recent_high = max(highs[-DRAWDOWN_LOOKBACK:])
        recent_low = min(lows[-DRAWDOWN_LOOKBACK:])
        drawdown_pct = ((recent_high - last) / recent_high * 100.0) if recent_high > 0 else 0.0
        runup_pct = ((last - recent_low) / recent_low * 100.0) if recent_low > 0 else 0.0
        return {
            "bullish": ema20 > ema50 and last > ema50,
            "bearish": ema20 < ema50 and last < ema50,
            "drawdown_pct": drawdown_pct,
            "runup_pct": runup_pct,
            "ema20": ema20,
            "ema50": ema50,
            "last": last,
        }
    except Exception:
        return neutral


def is_strong_signal(hit: dict) -> bool:
    """强信号：放量（vol_ratio >= STRONG_VOL_RATIO）且 OI 明显上升（同向增仓，过滤空头回补）。"""
    if not STRONG_ONLY:
        return True
    oi_th = max(hit.get("oi_threshold", 1.0), OI_MIN_INCREASE_PCT)
    return hit["vol_ratio"] >= STRONG_VOL_RATIO and hit["oi_delta_pct"] >= oi_th


def classify_signal(
    direction: str,
    oi_delta_pct: float,
    oi_threshold_pct: float,
    vol_ratio: float,
    vol_surge_ratio: float,
    funding_pct: float | None,
) -> str:
    vol_tag = (
        f"放量（量比 <b>{vol_ratio:.2f}x</b>）"
        if vol_ratio >= vol_surge_ratio
        else f"量能一般（量比 <b>{vol_ratio:.2f}x</b>）"
    )

    if direction == "PUMP":
        if oi_delta_pct >= oi_threshold_pct and vol_ratio >= vol_surge_ratio:
            base = f"🚀 急涨 + OI明显上升 + {vol_tag}（偏主力资金进场/逼空延续，结构较强）"
        elif oi_delta_pct >= oi_threshold_pct:
            base = f"🟢 急涨 + OI明显上升 + {vol_tag}（多空增仓博弈，留意是否持续放量）"
        elif oi_delta_pct <= -oi_threshold_pct:
            base = f"🟠 急涨 + OI明显下降 + {vol_tag}（偏空头止损平仓回补，谨防冲高回落/插针）"
        else:
            base = f"⚪ 急涨 + OI变化平缓 + {vol_tag}（观察是否突破前高并站稳）"

        if funding_pct is not None and funding_pct >= 0.05:
            base += (
                f"\n• 🔥 正费率偏高提示：当前资金费率 <b>{funding_pct:+.4f}%</b>，"
                f"短期做多拥挤度上升，注意高位获利盘回吐"
            )
        return base

    # DUMP 方向
    if oi_delta_pct >= oi_threshold_pct:
        base = f"🔴 急跌 + OI明显上升 + {vol_tag}（偏主力主动开空/砸盘，延续性较强）"
    elif oi_delta_pct <= -oi_threshold_pct:
        base = f"🟡 急跌 + OI明显下降 + {vol_tag}（偏多头止损/平仓，注意反抽与插针）"
    else:
        base = f"⚪ 急跌 + OI变化平缓 + {vol_tag}（观察成交量与下方承接）"

    if funding_pct is not None and funding_pct <= -0.5:
        base += (
            f"\n• ⚠️ 极端负费率提示：当前资金费率 <b>{funding_pct:.4f}%</b>，"
            f"空头成本高，急跌后需防空头平仓引发的反向轧空插针"
        )
    return base


def inspect_symbol(
    symbol: str,
    cfg: GroupConfig,
    funding_pct: float | None,
) -> list[dict]:
    signals: list[dict] = []
    with httpx.Client(timeout=10.0) as client:
        # 1. 拉取最近20根5m K线（用于区间涨跌幅 + 成交量比 + ATR 动态止损）
        k_resp = client.get(
            f"{BINANCE_FAPI}/fapi/v1/klines",
            params={"symbol": symbol, "interval": "5m", "limit": 100},
        )
        k_resp.raise_for_status()
        klines = k_resp.json()
        if len(klines) < 3:
            return signals

        recent_low = min(float(k[3]) for k in klines[-2:])
        recent_high = max(float(k[2]) for k in klines[-2:])
        last_close = float(klines[-1][4])

        pump_pct = (
            ((last_close - recent_low) / recent_low) * 100.0 if recent_low > 0 else 0.0
        )
        drop_pct = (
            ((recent_high - last_close) / recent_high) * 100.0 if recent_high > 0 else 0.0
        )

        need_pump = SCAN_MODE in ("both", "pump") and pump_pct >= cfg.pump_threshold_pct
        need_dump = SCAN_MODE in ("both", "dump") and drop_pct >= cfg.drop_threshold_pct
        if not need_pump and not need_dump:
            return signals

        # 量比：最新一根成交量 vs 前6根均值
        vols = [float(k[5]) for k in klines[-7:-1] if float(k[5]) > 0]
        avg_vol = sum(vols) / len(vols) if vols else 1.0
        last_vol = float(klines[-1][5])
        vol_ratio = last_vol / avg_vol if avg_vol > 0 else 1.0

        # ATR14（基于5m K线真实波幅），用于动态止损
        trs = []
        for i in range(1, len(klines)):
            h = float(klines[i][2])
            l = float(klines[i][3])
            pc = float(klines[i - 1][4])
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        recent_trs = trs[-ATR_LONG_WINDOW:] if len(trs) >= ATR_LONG_WINDOW else trs
        atr = sum(recent_trs) / len(recent_trs) if recent_trs else 0.0
        atr_pct = (atr / last_close * 100.0) if last_close > 0 else 0.0
        atr_sl_pct = min(max(atr_pct * ATR_SL_MULT, SL_MIN_PCT), SL_MAX_PCT)

        # 结构止损：做多放在摆动低点下方、做空放在摆动高点上方（0.3×ATR 缓冲），取较宽者并夹在上下限
        sl_pct_long = atr_sl_pct
        sl_pct_short = atr_sl_pct
        if ENABLE_STRUCT_STOP and klines and last_close > 0:
            _lb = klines[-STRUCT_STOP_LOOKBACK:] if len(klines) >= STRUCT_STOP_LOOKBACK else klines
            _swing_low = min(float(k[3]) for k in _lb)
            _swing_high = max(float(k[2]) for k in _lb)
            _buf = STRUCT_STOP_BUFFER_ATR * atr
            _struct_long = (last_close - (_swing_low - _buf)) / last_close * 100.0
            _struct_short = ((_swing_high + _buf) - last_close) / last_close * 100.0
            # 结构止损按真实摆动距离放宽（高波动币给足空间），仅受 SL_MAX_PCT 上限约束，
            # 不再用（可能很小的）ATR 倍数收敛，避免暴涨暴跌币止损被压到 1~2% 被正常回踩扫掉
            _cap = SL_MAX_PCT
            _struct_long = min(_struct_long, _cap)
            _struct_short = min(_struct_short, _cap)
            sl_pct_long = min(max(max(atr_sl_pct, _struct_long), SL_MIN_PCT), SL_MAX_PCT)
            sl_pct_short = min(max(max(atr_sl_pct, _struct_short), SL_MIN_PCT), SL_MAX_PCT)

        # 5m 多均线排列（启动确认：EMA9>EMA21>EMA50 且价在上方=多头启动；反之空头启动）
        closes = [float(k[4]) for k in klines]
        ema9 = _ema(closes, 9)
        ema21 = _ema(closes, 21)
        ema50 = _ema(closes, 50)
        ma_bull = ema9 > ema21 > ema50 and last_close > ema9
        ma_bear = ema9 < ema21 < ema50 and last_close < ema9

        # 触发 K 线实体占比（提前计算，供启动识别使用）
        last_k_trig = klines[-1]
        _ko = float(last_k_trig[1]); _kh = float(last_k_trig[2]); _kl = float(last_k_trig[3]); _kc = float(last_k_trig[4])
        _krng = _kh - _kl
        body_ratio = (abs(_kc - _ko) / _krng) if _krng > 0 else 0.0

        # 启动识别：压缩蓄势 + 放量突破/跌破 + MACD（多空对称）+ 暴力穿越均线（无横盘直拉/直泻）
        launch_info = {
            "launch_breakout": False, "launch_breakout_short": False,
            "impulse_long": False, "impulse_short": False,
            "ma_squeeze_pct": 99.0, "squeeze_range_pct": 99.0,
            "vol_squeeze": False, "macd_bull": False, "macd_bear": False,
            "breakout": False, "breakdown": False, "ma_golden": False, "ma_dead": False,
        }
        try:
            e9s = _ema_series(closes, 9)
            e21s = _ema_series(closes, 21)
            e50s = _ema_series(closes, 50)
            pre = klines[-(SQUEEZE_LOOKBACK + 1):-1] if len(klines) > SQUEEZE_LOOKBACK + 1 else klines[:-1]
            pre_closes = [float(k[4]) for k in pre]
            pre_highs = [float(k[2]) for k in pre]
            pre_lows = [float(k[3]) for k in pre]
            pre_vols = [float(k[5]) for k in pre]
            pre_close = pre_closes[-1] if pre_closes else last_close
            idx = len(closes) - 2
            if idx >= 0 and pre_close > 0:
                mv = [e9s[idx], e21s[idx], e50s[idx]]
                ma_squeeze = (max(mv) - min(mv)) / pre_close * 100.0
                squeeze_range = (max(pre_highs) - min(pre_lows)) / pre_close * 100.0
            else:
                ma_squeeze = 99.0
                squeeze_range = 99.0
            long_avg_vol = sum(float(k[5]) for k in klines) / len(klines) if klines else 0.0
            pre_avg_vol = sum(pre_vols) / len(pre_vols) if pre_vols else 0.0
            vol_squeeze = long_avg_vol > 0 and pre_avg_vol < long_avg_vol * 0.8
            squeezed = (ma_squeeze <= MA_SQUEEZE_PCT and squeeze_range <= SQUEEZE_RANGE_PCT)
            breakout = bool(pre_highs and last_close > max(pre_highs) and vol_ratio >= BREAKOUT_VOL_RATIO)
            breakdown = bool(pre_lows and last_close < min(pre_lows) and vol_ratio >= BREAKOUT_VOL_RATIO)
            hist = _macd_hist(closes)
            hist_now = hist[-1]
            hist_prev = hist[-2] if len(hist) >= 2 else hist_now
            macd_bull = hist_now > 0 and hist_now > hist_prev
            macd_bear = hist_now < 0 and hist_now < hist_prev
            macd_ok = macd_bull if ENABLE_MACD_CONFIRM else True
            macd_bear_ok = macd_bear if ENABLE_MACD_CONFIRM else True
            ma_golden = e9s[-1] > e21s[-1]
            ma_dead = e9s[-1] < e21s[-1]
            launch_breakout = bool(squeezed and breakout and ma_golden and macd_ok)
            launch_breakout_short = bool(squeezed and breakdown and ma_dead and macd_bear_ok)

            # 暴力突破/跌破（无横盘蓄势，放量+大实体+一次性穿越/站上(下)均线群）
            strong_vol = vol_ratio >= IMPULSE_VOL_RATIO
            big_body = body_ratio >= IMPULSE_BODY_RATIO
            above_all = last_close > ema9 and last_close > ema21 and last_close > ema50
            below_all = last_close < ema9 and last_close < ema21 and last_close < ema50
            impulse_long = bool(ENABLE_IMPULSE and strong_vol and big_body and above_all and ma_golden and macd_ok)
            impulse_short = bool(ENABLE_IMPULSE and strong_vol and big_body and below_all and ma_dead and macd_bear_ok)

            launch_info = {
                "launch_breakout": launch_breakout,
                "launch_breakout_short": launch_breakout_short,
                "impulse_long": impulse_long,
                "impulse_short": impulse_short,
                "ma_squeeze_pct": ma_squeeze,
                "squeeze_range_pct": squeeze_range,
                "vol_squeeze": vol_squeeze,
                "macd_bull": macd_bull,
                "macd_bear": macd_bear,
                "breakout": breakout,
                "breakdown": breakdown,
                "ma_golden": ma_golden,
                "ma_dead": ma_dead,
            }
        except Exception:
            pass

        # 摆动结构 HH/HL / LH/LL
        structure = detect_structure(klines, STRUCT_SWING_N)

        # 触发 K 线实体占比（|close-open| / (high-low)），用于过滤长上影/下影的诱多诱空针
        last_k = klines[-1]
        k_open = float(last_k[1]); k_high = float(last_k[2]); k_low = float(last_k[3]); k_close = float(last_k[4])
        k_range = k_high - k_low
        body_ratio = (abs(k_close - k_open) / k_range) if k_range > 0 else 0.0

        # 2. 拉取最近2条5m持仓量历史
        oi_resp = client.get(
            f"{BINANCE_FAPI}/futures/data/openInterestHist",
            params={"symbol": symbol, "period": "5m", "limit": 2},
        )
        oi_resp.raise_for_status()
        oi_hist = oi_resp.json()
        if len(oi_hist) < 2:
            return signals

        prev_oi_val = float(oi_hist[-2]["sumOpenInterestValue"])
        curr_oi_val = float(oi_hist[-1]["sumOpenInterestValue"])
        oi_delta_pct = (
            ((curr_oi_val - prev_oi_val) / prev_oi_val) * 100.0
            if prev_oi_val > 0
            else 0.0
        )

        if need_pump:
            signals.append({
                "direction": "PUMP",
                "group_name": cfg.name,
                "group_label": cfg.label,
                "threshold_pct": cfg.pump_threshold_pct,
                "cooldown_seconds": cfg.cooldown_seconds,
                "re_alert_pct": cfg.re_alert_pct,
                "symbol": symbol,
                "price": last_close,
                "anchor_price": recent_low,
                "anchor_label": "近期低点",
                "move_pct": pump_pct,
                "oi_value_m": curr_oi_val / 1e6,
                "oi_delta_pct": oi_delta_pct,
                "vol_ratio": vol_ratio,
                "funding_pct": funding_pct,
                "sl_pct": sl_pct_long,
                "ema21": ema21,
                "body_ratio": body_ratio,
                "ma_bull": ma_bull,
                "ma_bear": ma_bear,
                "trend_intact_long": bool(ema21 > ema50 and last_close > ema50),
                "trend_intact_short": bool(ema21 < ema50 and last_close < ema50),
                "launch_breakout": launch_info["launch_breakout"],
                "launch_breakout_short": launch_info["launch_breakout_short"],
                "impulse_long": launch_info["impulse_long"],
                "impulse_short": launch_info["impulse_short"],
                "ma_squeeze_pct": launch_info["ma_squeeze_pct"],
                "macd_bull": launch_info["macd_bull"],
                "macd_bear": launch_info["macd_bear"],
                "up_structure": structure["up_structure"],
                "down_structure": structure["down_structure"],
                "oi_threshold": cfg.oi_change_threshold_pct,
                "regime": classify_signal(
                    "PUMP", oi_delta_pct, cfg.oi_change_threshold_pct,
                    vol_ratio, cfg.vol_surge_ratio, funding_pct,
                ),
            })

        if need_dump:
            signals.append({
                "direction": "DUMP",
                "group_name": cfg.name,
                "group_label": cfg.label,
                "threshold_pct": cfg.drop_threshold_pct,
                "cooldown_seconds": cfg.cooldown_seconds,
                "re_alert_pct": cfg.re_alert_pct,
                "symbol": symbol,
                "price": last_close,
                "anchor_price": recent_high,
                "anchor_label": "近期高点",
                "move_pct": drop_pct,
                "oi_value_m": curr_oi_val / 1e6,
                "oi_delta_pct": oi_delta_pct,
                "vol_ratio": vol_ratio,
                "funding_pct": funding_pct,
                "sl_pct": sl_pct_short,
                "ema21": ema21,
                "body_ratio": body_ratio,
                "ma_bull": ma_bull,
                "ma_bear": ma_bear,
                "launch_breakout": launch_info["launch_breakout"],
                "launch_breakout_short": launch_info["launch_breakout_short"],
                "impulse_long": launch_info["impulse_long"],
                "impulse_short": launch_info["impulse_short"],
                "ma_squeeze_pct": launch_info["ma_squeeze_pct"],
                "macd_bull": launch_info["macd_bull"],
                "macd_bear": launch_info["macd_bear"],
                "up_structure": structure["up_structure"],
                "down_structure": structure["down_structure"],
                "oi_threshold": cfg.oi_change_threshold_pct,
                "regime": classify_signal(
                    "DUMP", oi_delta_pct, cfg.oi_change_threshold_pct,
                    vol_ratio, cfg.vol_surge_ratio, funding_pct,
                ),
            })

    return signals


def send_telegram(client: httpx.Client, text: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print(text)
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    resp = client.post(
        url,
        json={
            "chat_id": TG_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )
    resp.raise_for_status()


def should_send(state_entry: dict, hit: dict, now: int) -> bool:
    last_ts = int(state_entry.get("ts", 0))
    last_price = float(state_entry.get("price", 0.0))
    if (now - last_ts) >= hit["cooldown_seconds"]:
        return True
    if last_price <= 0:
        return True
    if hit["direction"] == "PUMP":
        further_move = ((hit["price"] - last_price) / last_price) * 100.0
    else:
        further_move = ((last_price - hit["price"]) / last_price) * 100.0
    return further_move >= hit["re_alert_pct"]


def main() -> None:
    state = load_state()
    now = int(time.time())
    utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with httpx.Client(timeout=15.0) as meta_client:
        active_symbols = fetch_active_perpetuals(meta_client)
        funding_map = fetch_funding_map(meta_client)
        quote_volumes = fetch_quote_volumes(meta_client) if (SCAN_ALL and MIN_QUOTE_VOLUME > 0) else None

    grouped_symbols = build_grouped_symbols(active_symbols, quote_volumes)
    configs = {
        MAJOR_CONFIG.name: MAJOR_CONFIG,
        HIGH_VOL_CONFIG.name: HIGH_VOL_CONFIG,
    }

    if SCAN_ALL and not os.getenv("HIGH_VOL_SYMBOLS", "").strip():
        print(f"[监控模式] 全市场扫描：共 {len(active_symbols)} 个可交易 USDT 永续，实时覆盖所有币种")

    tasks: list[tuple[str, GroupConfig]] = []
    skipped_all: list[str] = []
    for grp_name, syms in grouped_symbols.items():
        cfg = configs[grp_name]
        for sym in syms:
            if sym in active_symbols:
                tasks.append((sym, cfg))
            else:
                skipped_all.append(f"{grp_name}:{sym}")

    if skipped_all:
        print(f"已跳过非可交易/未上架永续标的 ({len(skipped_all)}): {', '.join(skipped_all)}")

    hits: list[dict] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {
            executor.submit(inspect_symbol, sym, cfg, funding_map.get(sym)): (sym, cfg)
            for sym, cfg in tasks
        }
        for future in as_completed(future_map):
            sym, cfg = future_map[future]
            try:
                res_list = future.result()
                if res_list:
                    hits.extend(res_list)
            except Exception as exc:
                print(f"[{cfg.name}:{sym}] 扫描异常: {exc}")

    hits.sort(key=lambda x: x["move_pct"], reverse=True)

    trader = PaperTrader()

    with httpx.Client(timeout=10.0) as tg_client:
        # 1) 先检查已有持仓是否触及止盈/止损（同一时间仅允许一个持仓）
        open_syms = {p["symbol"] for p in trader.state["positions"] if p["status"] == "OPEN"}
        check_syms = open_syms | {h["symbol"] for h in hits}
        price_map = fetch_prices(tg_client, check_syms)
        for h in hits:
            price_map.setdefault(h["symbol"], h["price"])

        cp_closed, cp_added = trader.check_positions(price_map, funding_map)
        for ad in cp_added:
            print(f"[模拟加仓] {ad['symbol']} {ad['direction']} 第{ad['add_index']}次加仓 @ {ad['price']} 均价={ad['avg_price']} 累计名义=${ad['notional']:.2f}")
            add_msg = (
                f"➕ <b>趋势加仓</b>：{ad['symbol']} {ad['direction']}（第 {ad['add_index']} 次）\n"
                f"• 加仓价：<code>{ad['price']}</code>\n"
                f"• 加仓后均价：<code>{ad['avg_price']}</code>\n"
                f"• 累计名义价值：${ad['notional']:.2f}\n"
                f"• 止损上移至：<code>{ad['stop_loss']:.6g}</code>"
            )
            send_telegram(tg_client, add_msg)
        for cp in cp_closed:
            print(f"[模拟平仓] {cp['symbol']} {cp['direction']} 原因={cp['reason']} 盈亏={cp['pnl_usdt']:+.4f} USDT")
            is_partial = cp.get("remaining_qty", 0) > 0
            reason_label = {
                "take_profit_1": "第一档止盈(部分平仓)",
                "take_profit_2": "第二档止盈(全部平仓)",
                "stop_loss": "止损平仓",
            }.get(cp["reason"], cp["reason"])
            close_msg = (
                f"🧾 <b>模拟{'部分' if is_partial else ''}平仓</b>：{cp['symbol']} {cp['direction']}\n"
                f"• 入场 <code>{cp['entry_price']}</code> → 出场 <code>{cp['exit_price']}</code>\n"
                f"• 本笔盈亏：<b>{cp['pnl_usdt']:+.2f} USDT</b>（{cp['pnl_pct']:+.2f}%）\n"
                f"• 原因：{reason_label}"
            )
            if is_partial:
                close_msg += f"\n• 剩余仓位：{cp['remaining_qty']:.4f}（已移至保本）"
            send_telegram(tg_client, close_msg)

        # 2) 发送提醒（始终发送，不受持仓限制影响）
        for hit in hits:
            state_key = f"{hit['direction']}:{hit['group_name']}:{hit['symbol']}"
            if not should_send(state.get(state_key, {}), hit, now):
                continue

            is_pump = hit["direction"] == "PUMP"
            title_prefix = "📈 <b>合约急涨异动" if is_pump else "🚨 <b>合约急跌异动"
            sign_prefix = "+" if is_pump else "-"

            funding_line = (
                f"• 资金费率：<b>{hit['funding_pct']:+.4f}%</b>\n"
                if hit["funding_pct"] is not None
                else ""
            )
            msg = (
                f"{title_prefix}：{hit['symbol']}</b> [{hit['group_label']}]\n"
                f"• 现价：<code>{hit['price']}</code>（{hit['anchor_label']} <code>{hit['anchor_price']}</code>）\n"
                f"• 短期幅度：<b>{sign_prefix}{hit['move_pct']:.2f}%</b>（阈值 {sign_prefix}{hit['threshold_pct']:.1f}%）\n"
                f"• 持仓量（OI）：<b>${hit['oi_value_m']:.2f}M</b>（5m变化 <b>{hit['oi_delta_pct']:+.2f}%</b>）\n"
                f"{funding_line}"
                f"• 盘面判别：{hit['regime']}\n"
                f"• 时间：{utc_str}"
            )
            # 0) 报警层噪音过滤：逆大周期 / 中继回撤 的急涨急跌，不再推送 Telegram 提醒（只打印控制台）
            _is_pump_dir = hit["direction"] == "PUMP"
            _launch = hit.get("launch_breakout") if _is_pump_dir else hit.get("launch_breakout_short")
            _impulse = hit.get("impulse_long") if _is_pump_dir else hit.get("impulse_short")
            _aligned = hit.get("ma_bull") if _is_pump_dir else hit.get("ma_bear")
            # D) 趋势中继放宽量比（已均线排列 + OI 增仓 + 量比≥TREND_VOL_RATIO）
            trend_relax = bool(
                ENABLE_TREND_VOL_RELAX and _aligned
                and hit.get("oi_delta_pct", 0.0) >= max(hit.get("oi_threshold", 1.0), OI_MIN_INCREASE_PCT)
                and hit.get("vol_ratio", 0.0) >= TREND_VOL_RATIO
            )
            # C+E) 止损后趋势未破再入：同向止损出局 + 仍均线排列 + 回踩 EMA21 附近
            reentry_relax = False
            if ENABLE_REENTRY:
                # 再入趋势未破：优先用「EMA21>EMA50 且价>EMA50」（允许回踩到 EMA9 下方）；
                # 兼容旧信号字段，回落到 5m 多头/空头排列
                _reentry_trend = hit.get("trend_intact_long") if _is_pump_dir else hit.get("trend_intact_short")
                if _reentry_trend is None:
                    _reentry_trend = hit.get("ma_bull") if _is_pump_dir else hit.get("ma_bear")
                if _reentry_trend:
                    try:
                        _stopped = trader.was_recently_stopped(hit["symbol"], hit["direction"], REENTRY_WINDOW_SECONDS)
                    except Exception:
                        _stopped = False
                    if _stopped:
                        _ema21_hit = hit.get("ema21") or 0.0
                        _near_ema = True
                        if ENABLE_PULLBACK_EMA_ENTRY and _ema21_hit > 0:
                            _near_ema = abs(hit["price"] - _ema21_hit) / _ema21_hit * 100.0 <= PULLBACK_EMA_TOL_PCT
                        if _near_ema:
                            reentry_relax = True
            # 暴力启动豁免 或 止损后再入（趋势未破）：放过逆大周期/回撤/结构拦截
            impulse_override = bool(ENABLE_IMPULSE_OVERRIDE and (_impulse or reentry_relax))

            ctx = None
            if TREND_FILTER:
                ctx = fetch_market_context(tg_client, hit["symbol"])
                hit["_ctx"] = ctx  # 供后面开仓过滤复用，避免重复拉 1h 数据
                if TREND_REQUIRE_ALIGN and not impulse_override and not trend_relax:
                    align_ok = ctx["bullish"] if _is_pump_dir else ctx["bearish"]
                    if not align_ok:
                        print(f"[静默噪音] {hit['symbol']} 大周期未形成{'多头' if _is_pump_dir else '空头'}排列，跳过报警")
                        continue
                if _is_pump_dir and ctx["drawdown_pct"] >= DRAWDOWN_PCT and not impulse_override and not trend_relax:
                    print(f"[静默噪音] {hit['symbol']} 近期自高点已跌 {ctx['drawdown_pct']:.1f}% (≥{DRAWDOWN_PCT}%)，急涨疑似中继死猫跳，跳过报警")
                    continue
                if (not _is_pump_dir) and ctx["runup_pct"] >= RUNUP_PCT and not impulse_override and not trend_relax:
                    print(f"[静默噪音] {hit['symbol']} 近期自低点已涨 {ctx['runup_pct']:.1f}% (≥{RUNUP_PCT}%)，急跌疑似中继回吐，跳过报警")
                    continue

            send_telegram(tg_client, msg)
            state[state_key] = {"ts": now, "price": hit["price"]}

            # 3) 开仓过滤（提醒已发，开仓受限）：过热 / 长影线 / 强信号 / 趋势排列 / 中继回撤惩罚
            if hit["move_pct"] > OVERHEAT_PCT:
                print(f"[跳过开仓] {hit['symbol']} 过热 {hit['move_pct']:.2f}% > {OVERHEAT_PCT}%")
                continue
            if hit.get("body_ratio", 1.0) < BODY_RATIO_MIN:
                print(f"[跳过开仓] {hit['symbol']} 触发K线实体占比过低 {hit.get('body_ratio', 0):.2f} < {BODY_RATIO_MIN}（疑似影线诱多/诱空）")
                continue

            # P1：回踩确认——价格距 EMA21 乖离过大视为追高/追低，等待回踩再入场
            if ENABLE_BIAS_FILTER:
                _ema21_bias = hit.get("ema21") or 0.0
                if _ema21_bias > 0:
                    _bias = (hit["price"] - _ema21_bias) / _ema21_bias * 100.0
                    _bias_dir = _bias if _is_pump_dir else -_bias
                    if _bias_dir > MAX_BIAS_PCT:
                        print(f"[跳过开仓] {hit['symbol']} 乖离过大 {_bias_dir:.2f}% > {MAX_BIAS_PCT}%（{'追高' if _is_pump_dir else '追低'}，等回踩确认）")
                        continue

            # A) 启动放量豁免 OI 门槛：放量+大实体+站上/下均线群即为启动，OI 可滞后
            launch_oi_override = bool(ENABLE_LAUNCH_OI_OVERRIDE and (_launch or _impulse))
            if not (is_strong_signal(hit) or launch_oi_override or trend_relax or reentry_relax):
                print(f"[跳过开仓] {hit['symbol']} 非强信号（量比 {hit['vol_ratio']:.2f}x / OI {hit['oi_delta_pct']:+.2f}%）")
                continue
            if TREND_FILTER:
                ctx = hit.get("_ctx") or fetch_market_context(tg_client, hit["symbol"])
                # P0：顺势铁律——逆大周期一律不开仓（不被暴力启动/再入豁免）
                if TREND_ALIGN_STRICT:
                    adverse = ctx["bearish"] if _is_pump_dir else ctx["bullish"]
                    if adverse:
                        print(f"[跳过开仓] {hit['symbol']} 逆大周期（1h{'空头' if _is_pump_dir else '多头'}），顺势铁律拦截{'做多' if _is_pump_dir else '做空'}")
                        continue
                if TREND_REQUIRE_ALIGN and not impulse_override and not trend_relax:
                    align_ok = ctx["bullish"] if _is_pump_dir else ctx["bearish"]
                    if not align_ok:
                        print(f"[跳过开仓] {hit['symbol']} 大周期未形成{'多头' if _is_pump_dir else '空头'}排列（EMA20/EMA50）")
                        continue
                # 前期急速反向惩罚：刚经历急跌屏蔽做多、刚经历急涨屏蔽做空（过滤死猫跳/中继回抽）
                if _is_pump_dir and ctx["drawdown_pct"] >= DRAWDOWN_PCT and not impulse_override:
                    print(f"[跳过开仓] {hit['symbol']} 近期自高点已跌 {ctx['drawdown_pct']:.1f}% (≥{DRAWDOWN_PCT}%)，急涨疑似中继死猫跳，屏蔽做多")
                    continue
                if (not _is_pump_dir) and ctx["runup_pct"] >= RUNUP_PCT and not impulse_override:
                    print(f"[跳过开仓] {hit['symbol']} 近期自低点已涨 {ctx['runup_pct']:.1f}% (≥{RUNUP_PCT}%)，急跌疑似中继回吐，屏蔽做空")
                    continue

            # 结构与均线启动过滤（逆结构拦截 / 多均线启动确认，含空头对称与暴力穿越通道）
            if ENABLE_STRUCTURE_FILTER:
                if _is_pump_dir and hit.get("down_structure") and not impulse_override and not trend_relax:
                    print(f"[跳过开仓] {hit['symbol']} 形成下跌结构(LH/LL)，拦截做多")
                    continue
                if (not _is_pump_dir) and hit.get("up_structure") and not impulse_override and not trend_relax:
                    print(f"[跳过开仓] {hit['symbol']} 形成上涨结构(HH/HL)，拦截做空")
                    continue
            if ENABLE_MA_CONFIRM:
                if _is_pump_dir:
                    launch_ok = (_aligned or (ENABLE_LAUNCH_DUAL and (_launch or _impulse)))
                    if not launch_ok:
                        print(f"[跳过开仓] {hit['symbol']} 非多头排列且非启动突破（粘合度{hit.get('ma_squeeze_pct', 9):.2f}% MACD多={hit.get('macd_bull')} 暴力多={hit.get('impulse_long')}），拦截做多")
                        continue
                else:
                    launch_ok = (_aligned or (ENABLE_LAUNCH_DUAL and (_launch or _impulse)))
                    if not launch_ok:
                        print(f"[跳过开仓] {hit['symbol']} 非空头排列且非启动跌破（粘合度{hit.get('ma_squeeze_pct', 9):.2f}% MACD空={hit.get('macd_bear')} 暴力空={hit.get('impulse_short')}），拦截做空")
                        continue

            # 4) 记录模拟开仓（多币种分散 + 反向冷却）
            opened = trader.open_position(
                symbol=hit["symbol"],
                direction=hit["direction"],
                price=hit["price"],
                group_name=hit["group_label"],
                client=tg_client,
                regime=hit["regime"],
                funding_pct=hit["funding_pct"],
                sl_pct=hit.get("sl_pct"),
            )
            if opened:
                if getattr(opened, "_is_add", False):
                    print(f"[模拟加仓] {opened.symbol} {opened.direction} 第{opened.add_count}次加仓（信号驱动）@ 均价{opened.entry_price} 累计名义=${opened.notional:.2f}")
                    add_sig_msg = (
                        f"➕ <b>趋势加仓</b>：{opened.symbol} {opened.direction}（第 {opened.add_count} 次，信号驱动）\n"
                        f"• 加仓后均价：<code>{opened.entry_price}</code>\n"
                        f"• 累计名义价值：${opened.notional:.2f}\n"
                        f"• 止损上移至：<code>{opened.stop_loss:.6g}</code>"
                    )
                    send_telegram(tg_client, add_sig_msg)
                else:
                    print(f"[模拟开仓] {opened.symbol} {opened.direction} @ {opened.entry_price} 杠杆x{opened.leverage}")
                    open_msg = (
                        f"💼 <b>模拟开仓</b>：{opened.symbol} {opened.direction}\n"
                        f"• 入场价：<code>{opened.entry_price}</code>\n"
                        f"• 杠杆：x{opened.leverage}（该币种最大可用）\n"
                        f"• 名义价值：${opened.notional:.2f}\n"
                        f"• 第一档止盈：<code>{opened.tp1_price:.6g}</code>（平 {int(TP1_QTY_PCT*100)}%）\n"
                        f"• 最终止盈：<code>{opened.take_profit:.6g}</code> / 止损：<code>{opened.stop_loss:.6g}</code>\n"
                        f"• 移动止损：浮盈 ≥{TRAILING_ACTIVATE_PCT:.1f}% 激活，回撤 {TRAILING_CALLBACK_PCT:.1f}%"
                    )
                    send_telegram(tg_client, open_msg)

    save_state(state)
    trader.save()
    print()
    print(trader.format_stats_report())


if __name__ == "__main__":
    main()