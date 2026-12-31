"""
策略阈值、风控参数与运行环境配置（V2.6 实证精选版：VWAP低多+雷达空双核 + 50%TP1移保本博TP2 + 组合C宏观开关 + SL>=3.5%防扫针）。
所有敏感信息（Telegram Token / Chat ID / Channel ID / Bitget 只读密钥 / Proxy）均从 .env 读取，严禁硬编码。
"""

from __future__ import annotations

import json
import os
import urllib.parse
from datetime import timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PARENT_ENV_PATH = BASE_DIR.parent / ".env"
if ENV_PATH.exists():
    load_dotenv(ENV_PATH)
elif PARENT_ENV_PATH.exists():
    load_dotenv(PARENT_ENV_PATH)


def _env_float(key: str, default: float) -> float:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _load_local_channels() -> dict[str, str]:
    """读取可选的本地非敏感频道路由覆盖文件 local_channels.json（仅限频道 ID，不读密钥）。"""
    path = BASE_DIR / "local_channels.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: v.strip()
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str)
    }


_LOCAL_CHANNELS: dict[str, str] = _load_local_channels()

# ==================== 双窗口推送配置 ====================
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SIGNAL_CHANNEL_ID: str = (
    os.getenv("SIGNAL_CHANNEL_ID", "").strip()
    or _LOCAL_CHANNELS.get("SIGNAL_CHANNEL_ID", "")
)
MAJOR_SIGNAL_CHANNEL_ID: str = (
    os.getenv("MAJOR_SIGNAL_CHANNEL_ID", "").strip()
    or _LOCAL_CHANNELS.get("MAJOR_SIGNAL_CHANNEL_ID", "")
)
PROXY_URL: str = os.getenv("PROXY_URL", "").strip()

# ==================== Bitget V2 只读 API 配置（严禁硬编码） ====================
BITGET_API_KEY: str = os.getenv("BITGET_API_KEY", "").strip()
BITGET_SECRET_KEY: str = os.getenv("BITGET_SECRET_KEY", "").strip()
BITGET_PASSPHRASE: str = os.getenv("BITGET_PASSPHRASE", "").strip()
BITGET_PRODUCT_TYPE: str = os.getenv("BITGET_PRODUCT_TYPE", "USDT-FUTURES").strip() or "USDT-FUTURES"
BITGET_MARGIN_COIN: str = os.getenv("BITGET_MARGIN_COIN", "USDT").strip() or "USDT"


def redact_sensitive(text: object) -> str:
    """将日志、报错或状态文本中可能出现的任何密钥明文统一脱敏。"""
    s = str(text)
    secrets = (
        BITGET_API_KEY,
        BITGET_SECRET_KEY,
        BITGET_PASSPHRASE,
        TELEGRAM_BOT_TOKEN,
    )
    for sec in secrets:
        if not sec:
            continue
        if sec in s:
            s = s.replace(sec, "[REDACTED]")
        encoded = urllib.parse.quote(sec, safe="")
        if encoded and encoded != sec and encoded in s:
            s = s.replace(encoded, "[REDACTED]")
    return s


APP_VERSION: str = "V2.6"
DB_PATH: Path = BASE_DIR / "radar.db"
BEIJING_TZ = timezone(timedelta(hours=8))

# 定时扫描间隔（默认 300 秒 = 5 分钟整点后延迟 5 秒执行）
SCAN_INTERVAL_SECONDS: int = _env_int("SCAN_INTERVAL_SECONDS", 300)
SCAN_ALIGN_OFFSET_SECONDS: int = 5

# ==================== 风控与以损定仓参数（流动性分级） ====================
RISK_PER_TRADE_USDT: float = _env_float("RISK_PER_TRADE_USDT", 5.0)
NORMAL_RISK_USDT: float = RISK_PER_TRADE_USDT
MAX_HIGH_CONVICTION_RISK_USDT: float = _env_float("MAX_HIGH_CONVICTION_RISK_USDT", 10.0)  # 高信念机会上限 <= 10U
ULTRA_THIN_RISK_USDT: float = 2.5            # 极薄盘/高控盘单笔硬损 2.5U
MAX_NOTIONAL_USDT: float = _env_float("MAX_NOTIONAL_USDT", 100.0)
MAX_LEVERAGE: int = _env_int("MAX_LEVERAGE", 10)

ULTRA_THIN_VOL_24H: float = 5_000_000.0
ULTRA_THIN_OI_VOL_PCT: float = 40.0
ULTRA_THIN_DEPTH_USDT: float = 80_000.0

# ==================== V2.5 大盘过滤细化（标黄提示慎空或减半） ====================
BTC_SYMBOL: str = "BTCUSDT"
BTC_1H_PUMP_PCT: float = 0.7                 # BTC 1H >= +0.7% 标黄提示
BTC_4H_PUMP_PCT: float = 1.5                 # BTC 4H >= +1.5% 标黄提示

# ==================== 初筛鱼塘与限流保护 ====================
MIN_CHANGE_24H_PCT: float = 15.0
MIN_USDT_VOLUME_24H: float = 4_500_000.0
CHANNEL_B_4H_GAIN_PCT: float = 10.0
CHANNEL_B_RVOL_1H_MIN: float = 3.0
MODE_C_MIN_CHANGE_24H_PCT: float = 6.0
MAX_DEEP_SCAN_CANDIDATES: int = 10           # 严防 429：单轮最多对前 10 名拉取深度/逐笔/K线
MIN_OI_USDT_WARNING: float = 1_000_000.0
LOW_OI_WARN_USDT: float = 15_000_000.0       # V2.6 审计提示：空单 OI < 15M 提示低OI小盘易插针（仅提示不硬拦）

EXCLUDED_SYMBOLS = {
    "BTCUSDT",
    "ETHUSDT",
    "USDCUSDT",
    "USDEUSDT",
    "FDUSDUSDT",
    "DAIUSDT",
    "TUSDUSDT",
    "PYUSDUSDT",
    "EURUSDT",
    "PAXGUSDT",
    "XAUTUSDT",
}

EXCLUDED_SUFFIXES = (
    "HKDUSDT",
    "JPYUSDT",
    "EURUSDT",
    "GBPUSDT",
    "KRWUSDT",
    "CNYUSDT",
    "AUDUSDT",
    "CADUSDT",
    "CHFUSDT",
)

# ==================== 铁律防倒挂 + 三模式动态结构 + 36H 波段目标 ====================
ENTRY_MIN_BUFFER_RATIO: float = 1.003        # 铁律：entry_low >= current_price * 1.003
PUMP_LOOKBACK_1H: int = 36
TP_FRONTRUN_BUFFER: float = 1.005            # 实际止盈向上抢跑 +0.5%
LATE_STAGE_TP1_BUFFER: float = 1.03

MODE_A_MAX_DD: float = 0.15
MODE_B_MAX_DD: float = 0.38
MODE_AB_SL_MIN_PCT: float = 3.5              # V2.6 实证护栏：>= 3.5% 避开高频 2% 扫针区并压低费滑
MODE_AB_SL_MAX_PCT: float = 8.0
LONG_SL_MIN_PCT: float = 3.5                 # V2.6 实证护栏：低多止损宽度 3.5% ~ 8.0%
LONG_SL_MAX_PCT: float = 8.0
MODE_C_SL_MIN_PCT: float = 2.0
MODE_C_SL_MAX_PCT: float = 3.5
MODE_C_TP1_PCT: float = 3.6
MODE_C_TP2_PCT: float = 5.4

SECONDARY_HIGH_LOOKBACK_1H: int = 12
OI_WINDOW_HOURS: float = 4.0
OI_DECAY_MIN_PCT: float = 3.0
OI_DECAY_STRONG_PCT: float = 5.0
PRE_SHORT_OI_15M_SURGE_MAX_PCT: float = 5.0  # V2.5 防坑：近 15m OI 突增 >= 5% 暂缓推空

# ==================== 盈亏比门槛与 S 级推送 ====================
MIN_RR_TP1: float = 1.0
MIN_RR_TP2: float = 1.5
MIN_RR: float = MIN_RR_TP1
S_TIER_SCORE: int = 70
WATCH_TIER_SCORE: int = 65
A_TIER_SCORE: int = WATCH_TIER_SCORE
WATCH_NEAR_RR_MIN: float = 0.85
WATCH_NEAR_BREAK_PCT: float = 1.5

# ==================== 进阶量化指标 ====================
RSI_PERIOD: int = 14
RSI_OVERBOUGHT: float = 72.0
RSI_DIV_SCORE_BONUS: int = 8
OI_VOL_RATIO_TIGHT_PCT: float = 12.0
OI_VOL_SCORE_BONUS: int = 5
ALPHA_4H_DEMON_PCT: float = 10.0

# ==================== 期现背离与 Orderflow ====================
SPOT_MIN_USDT_VOLUME: float = 100_000.0
VOL_RATIO_BUBBLE: float = 5.0
VOL_RATIO_BALANCED_MIN: float = 1.5
SPOT_STRONG_BASIS_PCT: float = 0.3

DEPTH_RANGE_PCT: float = 2.0
MIN_ONE_SIDE_DEPTH_USDT: float = 20_000.0
THIN_DEPTH_SCORE_PENALTY: int = 10
ASK_BID_WALL_RATIO: float = 1.8              # 上方卖墙 >= 1.8x 下方买墙（即 bid/ask <= 0.56）才给做空加分
BID_WALL_WARN_RATIO: float = 1.3             # 下方买墙 / 上方卖墙 > 1.3 标注买墙托单偏厚，绝不给做空加分
ASK_WALL_SCORE_BONUS: int = 4

# ==================== V2.5.2 资金费率小时等效归一化 + 5m 已收盘急刹车 ====================
HOURLY_FUNDING_WARN_PCT: float = -0.05        # 等效 1h 费率 <= -0.05%/h（等效8h -0.40%）扣分预警
HOURLY_FUNDING_VETO_PCT: float = -0.20        # 等效 1h 费率 <= -0.20%/h（等效8h -1.60%）极端逼空硬拦截
HOURLY_FUNDING_WARN_PENALTY: int = 10
FUNDING_NEAR_SETTLE_MINUTES: int = 20         # 负费率且距结算 <= 20 分钟提示临近扣费

OI_5M_REBOUND_SURGE_PCT: float = 1.5          # 近 5m OI 由跌转升 >= 1.5% 触发 5m 急刹车
OI_15M_REBOUND_BRAKE_PCT: float = 2.5         # 伴随反弹且近 15m OI 回升 >= 2.5% 触发 5m 急刹车
V_REBOUND_5M_ATR_MULT: float = 1.5            # 最近 3 根已收盘 5m 累计涨幅 > 1.5 * ATR_5m 触发急刹车

FILLS_LIMIT: int = 100
SWEEP_WICK_RATIO_MIN: float = 0.45
SWEEP_SCORE_BONUS: int = 8
ABSORPTION_VOL_MULT: float = 2.0
ABSORPTION_MAX_BODY_PCT: float = 1.0
ABSORPTION_TAKER_BUY_MIN_PCT: float = 52.0
ABSORPTION_SCORE_BONUS: int = 8

INDEX_DISCOUNT_VETO_PCT: float = -1.5        # 核心红线：全网期指深度贴水 <= -1.5% 一票否决

# ==================== 资金费率风控（单位：百分比 %） ====================
FUNDING_WARN_PCT: float = -0.5
FUNDING_HARD_BLOCK_PCT: float = -0.8
FUNDING_BLOCK_PCT: float = -1.0

# ==================== ATR 波动率周期 ====================
ATR_PERIOD_1H: int = 14
ATR_SL_MULTIPLIER: float = 0.5
SL_MIN_PCT: float = MODE_AB_SL_MIN_PCT
SL_MAX_PCT: float = MODE_AB_SL_MAX_PCT

# ==================== Bitget 只读 API 自动同步与实盘风控参数 ====================
BITGET_SYNC_INTERVAL_SECONDS: int = _env_int("BITGET_SYNC_INTERVAL_SECONDS", 45)
MISSING_SL_GRACE_SECONDS: int = 60           # 新开仓超 60 秒未挂止损提醒
CORRELATED_POS_THRESHOLD: int = 3            # 同方向持仓 >= 3 个提示大盘共振联动风险
HOLD_OI_15M_SURGE_PCT: float = 10.0          # 持仓期间 15m OI 突增 >= 10% 预警
HOLD_FUNDING_ALERT_PCT: float = -0.30        # 空单资金费率 <= -0.30% / 多单 >= +0.30% 预警
HOLD_NEAR_TARGET_PCT: float = 0.8            # 标记价距 TP1 / SL <= 0.8% 预警
STALE_ORDER_RUNAWAY_PCT: float = 8.0         # 无雷达记录的手工挂单跑远 >= 8% 过期提醒
STALE_ORDER_MOVE_FROM_SEEN_PCT: float = 4.0  # 且较首次发现已移动 >= 4%
CROSS_MARGIN_HIGH_VOL_AMP_PCT: float = 12.0  # 全仓防呆：24h 振幅 >= 12% 判定为高波动山寨
PARTIAL_PROFIT_CANCEL_TP1_PROGRESS: float = 0.50  # 单批浮盈达距 TP1 进度 >= 50% 提醒撤第二批挂单
BREAKEVEN_FEE_RATIO: float = 0.0012          # 无损保本价双边手续费缓冲（0.12%）

# ==================== 24H 战绩复盘（含 0.12% 双边手续费+滑点） & 冷却 ====================
ROUND_TRIP_FEE_SLIPPAGE_RATIO: float = 0.0012
TRACKER_MAX_AGE_HOURS: float = 24.0
COOLDOWN_HOURS: float = 4.0
NEW_HIGH_TOLERANCE: float = 1.005

# ==================== 独立本地模拟实盘引擎（Paper Trader V2.6 · 50%TP1+保本TP2 + 组合C宏观开关） ====================
PAPER_DB_PATH: Path = BASE_DIR / "paper_trading.db"
PAPER_INITIAL_BALANCE_USDT: float = _env_float("PAPER_INITIAL_BALANCE_USDT", 1000.0)
PAPER_RISK_USDT: float = _env_float("PAPER_RISK_USDT", 10.0)          # 玩法A：常规单笔固定硬损 10 U（自动贴损安全逐仓杠杆）
PAPER_ULTRA_THIN_RISK_USDT: float = 5.0                               # 玩法A：极薄盘单笔固定硬损 5 U
PAPER_EXIT_TP1_PARTIAL_RATIO: float = 0.50                            # V2.6 实证出场：TP1 平 50% 落袋，剩余 50% 移无损保本博 TP2
PAPER_EARLY_BE_R: float = 0.80                                        # V2.6 低回撤对照：浮盈触及 +0.8R 提前移无损保本
PAPER_PLAY_B_MARGIN_USDT: float = 10.0                                # 玩法B对照：固定每单 10 U 逐仓保证金（仅保留 20x 对照，淘汰 50x）
PAPER_PLAY_B_LEV_HIGH: int = 20                                       # 玩法B-20x：名义 200 U，强平距约 4.4%
PAPER_MAINT_MARGIN_RATE: float = 0.005                                # 逐仓维持保证金率 0.5%
PAPER_SAFE_LEV_MAX: int = 15                                          # V2.6 实证护栏：安全逐仓杠杆封顶 15x，防 25x 费滑抽血
PAPER_MAX_CONCURRENT: int = _env_int("PAPER_MAX_CONCURRENT", 4)
PAPER_MAX_PER_SIDE: int = _env_int("PAPER_MAX_PER_SIDE", 3)
PAPER_ORDER_EXPIRE_HOURS: float = 6.0         # 限价挂单超过 6 小时未成交自动撤单释放名额
PAPER_MAX_HOLD_HOURS: float = 48.0            # 持仓超过 48 小时按市价超时平仓
PAPER_PENETRATION_RATIO: float = 0.0005       # 0.05% 限价穿透缓冲（防擦边假成交）
PAPER_MAKER_FEE: float = 0.0002               # 限价入场/止盈 Maker 0.02%
PAPER_TAKER_FEE: float = 0.0006               # 市价止损/超时 Taker 0.06%
PAPER_SLIPPAGE_NORMAL: float = 0.0010         # 常规币止损滑点 0.10%
PAPER_SLIPPAGE_THIN: float = 0.0025           # 极薄盘止损滑点 0.25%
PAPER_TICK_INTERVAL_SECONDS: int = 60         # 每 60 秒用真实 1m K线与资金费率撮合结算
PAPER_BTC_MACRO_BULL_MULT: float = 1.02       # 组合 C：BTC 日线前收 > MA20 * 1.02 视为主升浪（休战空单、照常做多）
PAPER_BTC_MACRO_BEAR_MULT: float = 0.98       # 组合 C：BTC 日线前收 < MA20 * 0.98 视为主跌浪（休战多单、照常做空）
PAPER_LONG_COOLDOWN_HOURS: float = 4.0        # 多单单币冷却 4 小时防频繁重挂
PAPER_LONG_MIN_RR: float = 1.2                # 模拟多单最低计划盈亏比门槛

# ==================== PA / SMC / AB=CD 价格行为引擎参数 ====================
PA_PIVOT_LEFT: int = 3
PA_PIVOT_RIGHT: int = 3
PA_TRIANGLE_NECKLINE_TOL_PCT: float = 1.8     # 上升三角形水平颈线容差 1.8%
PA_ABCD_RETRACE_MIN: float = 0.382            # AB=CD 黄金回调下限
PA_ABCD_RETRACE_MAX: float = 0.786            # AB=CD 黄金回调上限
PA_MIN_USDT_VOL_24H: float = 5_000_000.0      # PA/SMC 扫描最低 24h 成交额 500万U
CHANNEL_PA_MIN_SCORE: int = 75                # 私人频道推送高分 PA/SMC/AB=CD 的最低分门槛
CHANNEL_PA_MIN_RR: float = 1.5                # 私人频道推送 PA/SMC/AB=CD 的最低盈亏比
CHANNEL_LONG_MIN_ALPHA_4H: float = 4.0        # V2.6 10个月审计L1高原：模拟盘与私人频道低多 4H Alpha >= 4.0%
CHANNEL_LONG_MIN_SPOT_VOL: float = 2_000_000.0  # V2.6 10个月审计L1高原：24h 现货成交额 >= 2M USDT
CHANNEL_LONG_MIN_RR: float = 1.4              # V2.6 10个月审计L1高原：最低计划盈亏比 >= 1.4
CHANNEL_MIN_CONFLUENCE: int = 2               # 私人频道多策略共振门槛：至少 2 种独立方法重叠命中
CONFLUENCE_ENTRY_MAX_SPREAD_PCT: float = 3.5  # 多方法建议挂单价最大允许偏差（3.5% 内视为点位重合）

# ==================== 主流币（BTC / ETH）独立 Fib 1.113–1.618 反转策略参数 ====================
MAJOR_FIB_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
MAJOR_FIB_TIMEFRAMES: tuple[str, ...] = ("4H",)  # 10个月带严格滑点实测：仅 4H 正期望(PF 1.49)，关停 1H 降噪声与费滑
MAJOR_FIB_1H_MIN_RNG_PCT: float = 2.5
MAJOR_FIB_1H_SL_MIN_PCT: float = 1.5
MAJOR_FIB_1H_SL_MAX_PCT: float = 4.5
MAJOR_FIB_1H_COOLDOWN_HOURS: float = 6.0
MAJOR_FIB_4H_MIN_RNG_PCT: float = 4.5
MAJOR_FIB_4H_SL_MIN_PCT: float = 2.0
MAJOR_FIB_4H_SL_MAX_PCT: float = 6.0
MAJOR_FIB_4H_COOLDOWN_HOURS: float = 16.0
MAJOR_FIB_MIN_RR1: float = 1.1
MAJOR_FIB_USE_MACRO_FILTER: bool = False  # 10个月+12月盲测：Raw 三段全绿优于 Combo C
