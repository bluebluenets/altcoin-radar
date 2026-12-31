"""
核心选币与策略引擎（V2.3 终极实战版）：
1. 模块 1：铁律级防挂单倒挂断言（entry_low >= current_price * 1.003 且 entry_high > entry_low）
2. 模块 2：36H 暴涨波段回撤目标（TP1/TP2 向上抢跑 +0.5% + 中后段保护）+ 三模式动态结构（模式A/模式B/模式C）+ 1.0/1.5 新盈亏比标准
3. 模块 3：分两批防踏空（50%/50%）+ 流动性分级算仓（极薄盘 2.5U / 常规 5.0U）
4. 模块 4：双层主动推送（🚨 S级可行动信号 >=70 / 👀 重点盯盘预警 >=65）+ 全网期指贴水 <= -1.5% 一票否决
5. 严格只读 Bitget V2 公开 REST 接口，单轮深度扫描严控 Top 10 防 429
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import config
from bitget_client import BitgetPublicClient
from orderflow import OrderflowResult, analyze_orderflow
from scorer import (
    ScoreResult,
    SpotDivergenceResult,
    evaluate_score,
    evaluate_spot_divergence,
)
from storage import RadarStorage


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def infer_price_decimals(price: float, price_place: Optional[int] = None) -> int:
    if price_place is not None and 0 <= price_place <= 10:
        return price_place
    if price >= 1000:
        return 2
    if price >= 10:
        return 3
    if price >= 1:
        return 4
    if price >= 0.01:
        return 5
    return 6


def format_price(price: float, decimals: int) -> str:
    return f"{price:.{decimals}f}"


fmt_price = format_price


def format_coin_qty(qty: float) -> str:
    """将参考仓位币数格式化为可直接照抄下单的友好数值。"""
    if qty <= 0:
        return "0"
    if qty >= 100:
        return f"{int(round(qty))}"
    if qty >= 10:
        return f"{qty:.1f}"
    if qty >= 1:
        return f"{qty:.2f}"
    return f"{qty:.4f}".rstrip("0").rstrip(".") or "0"


def to_beijing_naive(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if out.empty:
        return out
    if out.index.tz is None:
        out.index = out.index.tz_localize("UTC").tz_convert(config.BEIJING_TZ).tz_localize(None)
    else:
        out.index = out.index.tz_convert(config.BEIJING_TZ).tz_localize(None)
    return out


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """计算 MA5 / MA10 / MA20、滚动 15 周期 VWAP(15)、ATR(14) 与 Wilder RSI(14)。"""
    out = df.copy()
    if out.empty:
        return out

    out["MA5"] = out["Close"].rolling(window=5, min_periods=1).mean()
    out["MA10"] = out["Close"].rolling(window=10, min_periods=1).mean()
    out["MA20"] = out["Close"].rolling(window=20, min_periods=1).mean()

    typical_price = (out["High"] + out["Low"] + out["Close"]) / 3.0
    tp_vol = typical_price * out["Volume"]
    rolling_vol = out["Volume"].rolling(window=15, min_periods=1).sum()
    rolling_tp_vol = tp_vol.rolling(window=15, min_periods=1).sum()
    out["VWAP15"] = np.where(rolling_vol > 0, rolling_tp_vol / rolling_vol, out["Close"])

    prev_close = out["Close"].shift(1)
    tr = pd.concat(
        [
            (out["High"] - out["Low"]),
            (out["High"] - prev_close).abs(),
            (out["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["ATR14"] = tr.rolling(window=config.ATR_PERIOD_1H, min_periods=1).mean()

    delta = out["Close"].diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / config.RSI_PERIOD, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / config.RSI_PERIOD, adjust=False).mean()
    rs = np.where(loss > 1e-12, gain / loss, 100.0)
    out["RSI14"] = np.where(loss > 1e-12, 100.0 - (100.0 / (1.0 + rs)), 100.0)
    return out


def compute_rvol_1h(df_1h: pd.DataFrame) -> float:
    if df_1h is None or len(df_1h) < 8:
        return 1.0
    prior = df_1h.iloc[max(0, len(df_1h) - 22) : -2]["Volume"]
    if prior.empty:
        prior = df_1h.iloc[:-1]["Volume"]
    avg_vol = float(prior.mean()) if not prior.empty else 0.0
    if avg_vol <= 0:
        return 1.0
    cur_vol = float(df_1h.iloc[-1]["Volume"])
    prev_vol = float(df_1h.iloc[-2]["Volume"]) if len(df_1h) >= 2 else cur_vol
    eff_vol = max(cur_vol, prev_vol)
    return round(eff_vol / avg_vol, 2)


def detect_rsi_bearish_divergence(df: pd.DataFrame) -> bool:
    if df is None or len(df) < 16 or "RSI14" not in df.columns:
        return False

    window = df.iloc[-min(24, len(df)) :]
    highs = window["High"].to_numpy(dtype=float)
    closes = window["Close"].to_numpy(dtype=float)
    rsis = window["RSI14"].to_numpy(dtype=float)
    n = len(window)

    early_end = n - 3
    overbought_indices = [i for i in range(early_end) if rsis[i] > config.RSI_OVERBOUGHT]
    if not overbought_indices:
        return False

    idx1 = max(overbought_indices, key=lambda i: highs[i])
    h1 = highs[idx1]
    rsi1 = rsis[idx1]

    recent_start = max(idx1 + 2, n - 6)
    if recent_start >= n:
        return False

    idx2 = max(range(recent_start, n), key=lambda i: highs[i])
    h2 = highs[idx2]
    rsi2 = rsis[idx2]

    if h2 >= h1 * 0.985 and rsi2 <= rsi1 - 3.0 and closes[-1] < h2:
        return True
    return False


@dataclass
class BTCStatus:
    price: float
    change_1h_pct: float
    change_4h_pct: float
    rolling_4h_pct: float
    is_pumping: bool
    label: str


@dataclass
class CandidateSignal:
    symbol: str
    mode: str                       # LIVE / WATCH / DEMO / CHECK
    scan_time_bj: str
    setup_mode: str                 # MODE_A / MODE_B / MODE_C / WAIT_BREAK
    setup_mode_label: str
    has_valid_entry: bool
    wait_vwap_price: float
    price: float
    price_decimals: int
    change_24h_pct: float
    coin_4h_chg_pct: float
    alpha_4h_pct: float
    alpha_tag: str
    rvol_1h: float
    high_24h: float
    pump_low: float
    pump_high: float
    pullback_pct: float
    drawdown_pct: float
    usdt_volume_24h: float
    oi_usdt: float
    oi_vol_ratio_pct: float
    high_oi_vol_ratio: bool
    oi_stats: Dict[str, Any]
    oi_tag: str
    oi_15m_surge_pct: float
    funding_rate_pct: float
    funding_interval_hours: str
    funding_countdown: str
    funding_warn: str
    funding_blocked: bool
    thin_book_warn: str
    index_price: float
    index_basis_pct: Optional[float]
    index_basis_warn: str
    depth_bid_2pct: float
    depth_ask_2pct: float
    depth_min_side_2pct: float
    thin_depth_warn: str
    atr14_1h: float
    rsi_15m: float
    rsi_1h: float
    has_rsi_divergence: bool
    rsi_div_label: str
    h1_price: float
    h2_price: float
    has_secondary_high: bool
    has_upper_wick: bool
    below_ma10_or_vwap15: bool
    weakening_confirmed: bool
    structure_unready: bool
    bias_4h_ma20_pct: float
    entry_low: float
    entry_high: float
    entry_mid: float
    sl: float
    sl_pct: float
    tp1: float
    tp2: float
    rr: float                       # 兼容字段，等于 rr_tp1
    rr_tp1: float
    rr_tp2: float
    rr_warn: str
    is_late_stage: bool
    late_stage_warn: str
    is_ultra_thin: bool
    ultra_thin_reasons: List[str]
    ultra_thin_warn: str
    total_coins: float
    per_tranche_coins: float
    high_90d: float
    recent_swing_high_90d: float
    risk_usdt: float
    notional_usdt: float
    margin_usdt: float
    max_leverage: int
    btc_status: BTCStatus
    spot_divergence: SpotDivergenceResult
    orderflow: OrderflowResult
    score_result: ScoreResult
    df_1h: pd.DataFrame
    df_1d: pd.DataFrame
    oi_5m_rebound_pct: float = 0.0
    short_term_overheat_warn: str = ""
    v_rebound_brake: bool = False
    hourly_funding_pct: float = 0.0
    minutes_to_funding: Optional[int] = None
    near_funding_warn: str = ""
    safe_leverage: int = 5
    has_bear_ifvg: bool = False
    vegas_bear_aligned: bool = False
    is_elite_resonance: bool = False
    rejection_reasons: List[str] = field(default_factory=list)

    @property
    def is_demo(self) -> bool:
        return self.mode in ("DEMO", "CHECK")


def _detect_bear_ifvg_closed(df_1h_closed: pd.DataFrame, ref_price: float, lookback: int = 24) -> bool:
    """基于严格已收盘 1H K 线检测看跌 IFVG（上涨 FVG 被阴线砸穿中轴线反转为上方压力区）。"""
    if df_1h_closed is None or len(df_1h_closed) < 6 or ref_price <= 0:
        return False
    h_op = df_1h_closed["Open"].to_numpy(dtype=float)
    h_hi = df_1h_closed["High"].to_numpy(dtype=float)
    h_lo = df_1h_closed["Low"].to_numpy(dtype=float)
    h_cl = df_1h_closed["Close"].to_numpy(dtype=float)
    i = len(df_1h_closed) - 1
    k_start = max(2, i - lookback)
    lo_band, hi_band = ref_price * 0.985, ref_price * 1.055
    for k in range(k_start, i + 1):
        if h_hi[k - 2] < h_lo[k]:
            z_lo, z_hi = float(h_hi[k - 2]), float(h_lo[k])
            mid = 0.5 * (z_lo + z_hi)
            if k < i and np.any(h_cl[k + 1 : i + 1] < mid):
                later_cl, later_op = h_cl[k + 1 : i + 1], h_op[k + 1 : i + 1]
                inv_hits = np.nonzero((later_cl < mid) & (later_cl < later_op))[0]
                if len(inv_hits) > 0:
                    m = k + 1 + int(inv_hits[0])
                    if m == i or not np.any(h_cl[m + 1 : i + 1] > z_hi):
                        if (z_hi >= lo_band and z_lo <= hi_band) or (i - m) <= 6:
                            return True
    return False


class AltcoinRadarStrategy:
    """山寨合约次高点回归扫描策略（V2.3 终极实战版）。"""

    def __init__(self, client: BitgetPublicClient, storage: RadarStorage) -> None:
        self.client = client
        self.storage = storage
        self._contracts_cache: Dict[str, Dict[str, Any]] = {}
        self._contracts_cache_ts: float = 0.0
        self._spot_cache: Dict[str, Dict[str, Any]] = {}
        self._spot_cache_ts: float = 0.0

    def _get_contracts_map(self, ttl_seconds: float = 3600.0) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        if self._contracts_cache and (now - self._contracts_cache_ts) < ttl_seconds:
            return self._contracts_cache

        contracts = self.client.get_contracts()
        mapping: Dict[str, Dict[str, Any]] = {}
        for c in contracts:
            sym = str(c.get("symbol", "")).upper()
            if sym:
                mapping[sym] = c
        self._contracts_cache = mapping
        self._contracts_cache_ts = now
        return mapping

    def _get_spot_map(self, ttl_seconds: float = 60.0) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        if self._spot_cache and (now - self._spot_cache_ts) < ttl_seconds:
            return self._spot_cache

        mapping = self.client.get_spot_tickers_map()
        self._spot_cache = mapping
        self._spot_cache_ts = now
        return mapping

    def is_pure_crypto_altcoin(
        self, symbol: str, contracts_map: Dict[str, Dict[str, Any]]
    ) -> Tuple[bool, str]:
        sym = symbol.upper()
        if sym in config.EXCLUDED_SYMBOLS:
            return False, "排除主流币/稳定币"
        if any(sym.endswith(suf) for suf in config.EXCLUDED_SUFFIXES):
            return False, "排除法币/股票后缀合约"

        meta = contracts_map.get(sym)
        if meta:
            if str(meta.get("isRwa", "NO")).upper() == "YES":
                return False, "排除 TradFi/RWA 股票合约"
            if str(meta.get("symbolStatus", "")).lower() != "normal":
                return False, f"合约状态异常({meta.get('symbolStatus')})"
            if str(meta.get("symbolType", "")).lower() != "perpetual":
                return False, f"非永续合约({meta.get('symbolType')})"

        return True, ""

    def get_btc_status(self) -> BTCStatus:
        df_1h = self.client.get_candles(config.BTC_SYMBOL, granularity="1H", limit=10)
        df_4h = self.client.get_candles(config.BTC_SYMBOL, granularity="4H", limit=5)

        price = float(df_1h.iloc[-1]["Close"])
        open_1h = float(df_1h.iloc[-1]["Open"])
        chg_1h = (price - open_1h) / open_1h * 100.0 if open_1h > 0 else 0.0

        close_4h = float(df_4h.iloc[-1]["Close"])
        open_4h = float(df_4h.iloc[-1]["Open"])
        chg_4h = (close_4h - open_4h) / open_4h * 100.0 if open_4h > 0 else 0.0

        if len(df_1h) >= 5 and float(df_1h.iloc[-5]["Close"]) > 0:
            base_4h = float(df_1h.iloc[-5]["Close"])
            rolling_4h = (price - base_4h) / base_4h * 100.0
        else:
            rolling_4h = chg_4h

        is_pumping = (
            chg_1h >= config.BTC_1H_PUMP_PCT
            or chg_4h >= config.BTC_4H_PUMP_PCT
            or rolling_4h >= config.BTC_4H_PUMP_PCT
        )
        if is_pumping:
            label = (
                f"🟡 大盘偏强，慎空或减半"
                f" (BTC 1H {chg_1h:+.2f}% / 4H {rolling_4h:+.2f}%)"
            )
        else:
            label = f"正常 (BTC 1H {chg_1h:+.2f}% / 4H {rolling_4h:+.2f}%)"

        return BTCStatus(
            price=price,
            change_1h_pct=round(chg_1h, 2),
            change_4h_pct=round(chg_4h, 2),
            rolling_4h_pct=round(rolling_4h, 2),
            is_pumping=is_pumping,
            label=label,
        )

    @staticmethod
    def _detect_secondary_high(df_1h: pd.DataFrame) -> Tuple[bool, bool, float, float]:
        lookback = min(config.SECONDARY_HIGH_LOOKBACK_1H, len(df_1h))
        window = df_1h.iloc[-lookback:]
        highs = window["High"].to_numpy(dtype=float)
        lows = window["Low"].to_numpy(dtype=float)
        opens = window["Open"].to_numpy(dtype=float)
        closes = window["Close"].to_numpy(dtype=float)

        idx_h1 = int(np.argmax(highs))
        h1_price = float(highs[idx_h1])

        def _is_long_upper_wick(bar_idx: int) -> bool:
            hi, lo, op, cl = highs[bar_idx], lows[bar_idx], opens[bar_idx], closes[bar_idx]
            rng = hi - lo
            if rng <= 0:
                return False
            upper_wick = hi - max(op, cl)
            return (upper_wick / rng) >= 0.35

        if idx_h1 >= len(highs) - 2:
            return False, _is_long_upper_wick(len(highs) - 1), h1_price, h1_price

        after_highs = highs[idx_h1 + 1 :]
        after_lows = lows[idx_h1 + 1 :]

        candidate_peaks: List[Tuple[int, float]] = []
        for i in range(1, len(after_highs)):
            left_dip = float(np.min(after_lows[:i]))
            if after_highs[i] < h1_price and after_highs[i] > left_dip:
                if i == len(after_highs) - 1 or after_highs[i] >= after_highs[i + 1]:
                    candidate_peaks.append((idx_h1 + 1 + i, float(after_highs[i])))

        if candidate_peaks:
            best_idx, h2_price = max(candidate_peaks, key=lambda x: x[1])
            has_wick = _is_long_upper_wick(best_idx) or (
                best_idx + 1 < len(highs) and _is_long_upper_wick(best_idx + 1)
            )
            return True, has_wick, h1_price, h2_price

        fallback_rel_idx = int(np.argmax(after_highs))
        fallback_h2 = float(after_highs[fallback_rel_idx])
        return False, _is_long_upper_wick(idx_h1 + 1 + fallback_rel_idx), h1_price, fallback_h2

    @staticmethod
    def _detect_recent_swing_high_90d(df_1d: pd.DataFrame) -> Tuple[float, float]:
        if df_1d.empty:
            return 0.0, 0.0
        high_90d = float(df_1d["High"].max())
        if len(df_1d) > 5:
            prior = df_1d.iloc[max(0, len(df_1d) - 32) : -2]
            recent_swing = float(prior["High"].max()) if not prior.empty else high_90d
        else:
            recent_swing = high_90d
        return high_90d, recent_swing

    @staticmethod
    def _assert_no_inversion(symbol: str, current_price: float, entry_low: float, entry_high: float) -> None:
        """模块 1 铁律强制断言：严禁输出低于 current_price * 1.003 的做空挂单区！"""
        min_allowed = current_price * config.ENTRY_MIN_BUFFER_RATIO
        assert entry_low >= min_allowed - 1e-12, (
            f"[铁律拦截] {symbol} 挂空区倒挂: entry_low={entry_low} < current_price*1.003={min_allowed}"
        )
        assert entry_high > entry_low, (
            f"[铁律拦截] {symbol} 挂空区无效: entry_high={entry_high} <= entry_low={entry_low}"
        )

    def _select_prescreen_pool(
        self,
        tickers: List[Dict[str, Any]],
        contracts_map: Dict[str, Dict[str, Any]],
        spot_map: Dict[str, Dict[str, Any]],
        strict_live: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        V2.3 初筛池（通道 A + 通道 B + 模式 C 候补，严控最多返回 Top 10 防 Bitget 429）：
        - 优先按双通道大涨幅/急拉排序，不足 10 个时由活跃涨幅币（>= 6%）补齐供模式 C 评估。
        """
        primary_pool: List[Tuple[float, Dict[str, Any]]] = []
        mode_c_fillers: List[Tuple[float, Dict[str, Any]]] = []

        for t in tickers:
            sym = str(t.get("symbol", "")).upper()
            if not sym:
                continue
            is_crypto, _ = self.is_pure_crypto_altcoin(sym, contracts_map)
            if not is_crypto:
                continue

            usdt_vol = safe_float(t.get("usdtVolume"))
            if usdt_vol < config.MIN_USDT_VOLUME_24H:
                continue

            price = safe_float(t.get("lastPr"))
            high_24h = safe_float(t.get("high24h"))
            low_24h = safe_float(t.get("low24h"))
            if price <= 0 or high_24h <= 0:
                continue

            change_24h_pct = safe_float(t.get("change24h")) * 100.0
            rise_from_low_pct = (
                (price - low_24h) / low_24h * 100.0 if low_24h > 0 else 0.0
            )

            if strict_live:
                ticker_funding_pct = safe_float(t.get("fundingRate")) * 100.0
                if ticker_funding_pct <= config.FUNDING_HARD_BLOCK_PCT:
                    continue
                idx_pr = safe_float(t.get("indexPrice"))
                if (
                    idx_pr > 0
                    and ((price - idx_pr) / idx_pr * 100.0) <= config.INDEX_DISCOUNT_VETO_PCT
                ):
                    continue
                spot_div = evaluate_spot_divergence(price, usdt_vol, spot_map.get(sym))
                if spot_div.veto:
                    continue

            in_ch_a = change_24h_pct >= config.MIN_CHANGE_24H_PCT
            in_ch_b_candidate = (
                rise_from_low_pct >= config.CHANNEL_B_4H_GAIN_PCT
                and change_24h_pct >= 2.0
            )
            if in_ch_a or in_ch_b_candidate:
                rank_key = max(change_24h_pct, rise_from_low_pct * 0.7)
                primary_pool.append((rank_key, t))
            elif change_24h_pct >= config.MODE_C_MIN_CHANGE_24H_PCT:
                mode_c_fillers.append((change_24h_pct, t))

        primary_pool.sort(key=lambda item: item[0], reverse=True)
        mode_c_fillers.sort(key=lambda item: item[0], reverse=True)

        combined = [t for _, t in primary_pool]
        if len(combined) < config.MAX_DEEP_SCAN_CANDIDATES:
            remain = config.MAX_DEEP_SCAN_CANDIDATES - len(combined)
            combined.extend([t for _, t in mode_c_fillers[:remain]])
        return combined[: config.MAX_DEEP_SCAN_CANDIDATES]

    def analyze_symbol(
        self,
        symbol: str,
        ticker: Dict[str, Any],
        btc_status: BTCStatus,
        contracts_map: Dict[str, Dict[str, Any]],
        spot_map: Dict[str, Dict[str, Any]],
        mode: str = "LIVE",
        enforce_pool_filter: bool = False,
    ) -> Optional[CandidateSignal]:
        """对单个标的执行 V2.3 终极实战版全流程分析。"""
        sym = symbol.upper()
        rejection_reasons: List[str] = []

        price = safe_float(ticker.get("lastPr"))
        high_24h = safe_float(ticker.get("high24h"))
        change_24h_pct = safe_float(ticker.get("change24h")) * 100.0
        usdt_volume_24h = safe_float(ticker.get("usdtVolume"))
        pullback_pct = (
            (high_24h - price) / high_24h * 100.0 if high_24h > 0 and price > 0 else 0.0
        )

        meta = contracts_map.get(sym, {})
        raw_price_place = meta.get("pricePlace")
        price_decimals = infer_price_decimals(
            price, int(raw_price_place) if raw_price_place not in (None, "") else None
        )

        # 1) 1H K 线 + 36H 波段计算（limit=200 零额外请求，供 Vegas EMA144/169 与 IFVG 计算）
        df_1h = add_indicators(to_beijing_naive(self.client.get_candles(sym, "1H", limit=200)))
        if len(df_1h) < 20:
            if mode == "LIVE":
                return None

        rvol_1h = compute_rvol_1h(df_1h)
        if len(df_1h) >= 5 and float(df_1h.iloc[-5]["Close"]) > 0:
            coin_4h_chg_pct = round(
                (price - float(df_1h.iloc[-5]["Close"])) / float(df_1h.iloc[-5]["Close"]) * 100.0,
                2,
            )
        else:
            coin_4h_chg_pct = 0.0

        window_36h = df_1h.iloc[-min(config.PUMP_LOOKBACK_1H, len(df_1h)) :]
        pump_low = float(window_36h["Low"].min())
        pump_high = max(float(window_36h["High"].max()), high_24h, price)
        pump_range = max(pump_high - pump_low, price * 0.02)
        dd = max(0.0, (pump_high - price) / pump_high) if pump_high > 0 else 0.0
        drawdown_pct = round(dd * 100.0, 2)

        pump_amp_pct = (pump_high - pump_low) / pump_low * 100.0 if pump_low > 0 else 0.0
        is_macro_pump = (
            (change_24h_pct >= config.MIN_CHANGE_24H_PCT)
            or (coin_4h_chg_pct >= config.CHANNEL_B_4H_GAIN_PCT and rvol_1h >= config.CHANNEL_B_RVOL_1H_MIN)
            or (pump_amp_pct >= 22.0 and change_24h_pct >= 8.0)
        )

        # 2) 拉取 15m / 4H / 1D K 线（4H limit=180 零额外请求，供 Vegas EMA144≈1H EMA576 计算）
        df_15m = add_indicators(to_beijing_naive(self.client.get_candles(sym, "15m", limit=50)))
        df_4h = add_indicators(to_beijing_naive(self.client.get_candles(sym, "4H", limit=180)))
        df_1d = to_beijing_naive(self.client.get_candles(sym, "1D", limit=90))

        if len(df_15m) < 20 or len(df_4h) < 10 or df_1d.empty:
            if mode == "LIVE":
                return None

        # 3) 15m / 1H RSI(14) 顶背离
        rsi_15m = round(float(df_15m.iloc[-1]["RSI14"]), 1)
        rsi_1h = round(float(df_1h.iloc[-1]["RSI14"]), 1)
        rsi_div_15m = detect_rsi_bearish_divergence(df_15m)
        rsi_div_1h = detect_rsi_bearish_divergence(df_1h)
        has_rsi_divergence = rsi_div_15m or rsi_div_1h
        if rsi_div_15m and rsi_div_1h:
            rsi_div_label = "📉 RSI顶背离(15m+1H)"
        elif rsi_div_15m:
            rsi_div_label = "📉 RSI顶背离(15m)"
        elif rsi_div_1h:
            rsi_div_label = "📉 RSI顶背离(1H)"
        else:
            rsi_div_label = ""

        # 4) 15m/1H 均线与 VWAP 指标
        ma10_1h = float(df_1h.iloc[-1]["MA10"])
        ma20_1h = float(df_1h.iloc[-1]["MA20"])
        vwap15_1h = float(df_1h.iloc[-1]["VWAP15"])
        atr14_1h = float(df_1h.iloc[-1]["ATR14"])

        ma5_15m = float(df_15m.iloc[-1]["MA5"])
        ma10_15m = float(df_15m.iloc[-1]["MA10"])
        ma20_15m = float(df_15m.iloc[-1]["MA20"])
        vwap15_15m = float(df_15m.iloc[-1]["VWAP15"])
        atr14_15m = float(df_15m.iloc[-1]["ATR14"])

        # 模式 C（15m 微结构快单）初检：若既不是大周期暴涨币又无 15m 滞涨/背离/受阻，提前短路省深度与逐笔请求
        recent_15m_max_rsi = float(df_15m.iloc[-6:]["RSI14"].max())
        has_15m_micro_hint = (
            rsi_div_15m
            or (price <= vwap15_15m and recent_15m_max_rsi >= 66.0)
            or (float(df_15m.iloc[-1]["Volume"]) >= 2.0 * float(df_15m.iloc[-21:-1]["Volume"].mean()))
        )
        if enforce_pool_filter and (not is_macro_pump) and (not has_15m_micro_hint):
            return None

        # 5) 期现背离 + 全网期指价差 + Orderflow（±2% 深度 & 近 100 笔逐笔）
        spot_div = evaluate_spot_divergence(
            futures_price=price,
            futures_usdt_vol=usdt_volume_24h,
            spot_ticker=spot_map.get(sym),
        )
        index_price = safe_float(ticker.get("indexPrice"))
        index_basis_pct: Optional[float] = None
        if index_price > 0 and price > 0:
            index_basis_pct = round((price - index_price) / index_price * 100.0, 3)
        index_basis_warn = (
            "🚨 全网深度贴水，高危逼空前兆"
            if (index_basis_pct is not None and index_basis_pct <= config.INDEX_DISCOUNT_VETO_PCT)
            else ""
        )

        depth_available = True
        try:
            depth_info = self.client.get_depth_range_usdt(
                sym, current_price=price, range_pct=config.DEPTH_RANGE_PCT
            )
        except Exception:
            depth_available = False
            depth_info = {
                "bid_usdt": 0.0,
                "ask_usdt": 0.0,
                "min_side_usdt": 0.0,
                "total_usdt": 0.0,
                "bid_ask_ratio": 0.0,
                "ask_bid_ratio": 0.0,
            }

        fills_available = True
        try:
            fills_info = self.client.get_fills_summary(sym, limit=config.FILLS_LIMIT)
        except Exception:
            fills_available = False
            fills_info = {
                "buy_usdt": 0.0,
                "sell_usdt": 0.0,
                "total_usdt": 0.0,
                "taker_buy_pct": 50.0,
                "net_delta_usdt": 0.0,
                "count": 0,
            }

        orderflow_res = analyze_orderflow(
            df_15m=df_15m,
            df_1h=df_1h,
            depth_info=depth_info,
            depth_available=depth_available,
            fills_info=fills_info,
            fills_available=fills_available,
        )

        has_15m_micro_signal = (
            rsi_div_15m
            or orderflow_res.liquidity_sweep
            or orderflow_res.passive_absorption
            or (price <= vwap15_15m and recent_15m_max_rsi >= 68.0)
        )

        # 6) OI、OI/24h成交额比、4h OI 衰减与资金费率
        oi_raw = self.client.get_open_interest(sym)
        oi_size = 0.0
        if isinstance(oi_raw, dict):
            oi_list = oi_raw.get("openInterestList")
            if isinstance(oi_list, list) and oi_list:
                oi_size = safe_float(oi_list[0].get("size"))
        if oi_size <= 0:
            oi_size = safe_float(ticker.get("holdingAmount"))
        oi_usdt = oi_size * price

        oi_vol_ratio_pct = round(
            (oi_usdt / usdt_volume_24h * 100.0) if usdt_volume_24h > 0 else 0.0, 2
        )
        high_oi_vol_ratio = oi_vol_ratio_pct >= config.OI_VOL_RATIO_TIGHT_PCT

        # 先比对近 15 分钟与近 5 分钟历史 OI，再写入当前 OI 快照
        oi_15m_stats = self.storage.get_oi_15m_change(sym, current_oi_usdt=oi_usdt)
        oi_15m_surge_pct = float(oi_15m_stats["surge_pct"])
        oi_5m_stats = self.storage.get_oi_5m_rebound(sym, current_oi_usdt=oi_usdt)
        oi_5m_rebound_pct = float(oi_5m_stats["surge_pct"])
        oi_5m_turned_up = bool(oi_5m_stats["turned_up"]) and (
            oi_5m_rebound_pct >= config.OI_5M_REBOUND_SURGE_PCT
        )
        self.storage.record_oi(sym, oi_usdt=oi_usdt, price=price)
        oi_stats = self.storage.get_oi_change_stats(
            sym, current_oi_usdt=oi_usdt, window_hours=config.OI_WINDOW_HOURS
        )
        if not oi_stats["initialized"]:
            oi_tag = "OI初始化"
        elif oi_stats["drop_pct"] >= config.OI_DECAY_MIN_PCT:
            oi_tag = f"🔥OI衰减{oi_stats['drop_pct']:.1f}%"
        else:
            oi_tag = f"4h {oi_stats['change_pct']:+.1f}%"

        thin_book_warn = (
            "⚠️ OI偏薄谨防插针" if oi_usdt < config.MIN_OI_USDT_WARNING else ""
        )

        fund_raw = self.client.get_current_fund_rate(sym)
        raw_fund_rate = (
            fund_raw.get("fundingRate")
            if isinstance(fund_raw, dict) and fund_raw.get("fundingRate") is not None
            else ticker.get("fundingRate")
        )
        funding_rate_pct = safe_float(raw_fund_rate) * 100.0
        funding_interval_hours = str(
            fund_raw.get("fundingRateInterval") or meta.get("fundInterval") or "8"
        )
        iv_h_float = max(1.0, safe_float(funding_interval_hours, 8.0))
        hourly_funding_pct = round(funding_rate_pct / iv_h_float, 5)
        # 解析下次资金费率结算周期与倒计时（使用校准后的 Bitget 服务器时间，防本地时钟偏差）
        next_update_ms = safe_float(
            fund_raw.get("nextUpdate") if isinstance(fund_raw, dict) else None
        )
        now_ms = float(self.client.now_ms())
        minutes_to_funding: Optional[int] = None
        if next_update_ms > now_ms:
            rem_sec = int((next_update_ms - now_ms) / 1000.0)
            minutes_to_funding = rem_sec // 60
            rem_h, rem_s = divmod(rem_sec, 3600)
            rem_m = rem_s // 60
            funding_countdown = f"{hourly_funding_pct:+.3f}%/h｜{funding_interval_hours}h制｜距结算 {rem_h}h{rem_m:02d}m"
        else:
            funding_countdown = f"{hourly_funding_pct:+.3f}%/h｜每{funding_interval_hours}h结算"

        near_funding_warn = (
            f"⏰ 距负费率结算仅{minutes_to_funding}m"
            if (
                funding_rate_pct < 0
                and minutes_to_funding is not None
                and minutes_to_funding <= config.FUNDING_NEAR_SETTLE_MINUTES
            )
            else ""
        )
        funding_blocked = (
            funding_rate_pct <= config.FUNDING_HARD_BLOCK_PCT
            or hourly_funding_pct <= config.HOURLY_FUNDING_VETO_PCT
        )
        if funding_rate_pct <= config.FUNDING_BLOCK_PCT or hourly_funding_pct <= config.HOURLY_FUNDING_VETO_PCT:
            funding_warn = "⛔ 极端负费率高危"
        elif funding_rate_pct <= config.FUNDING_WARN_PCT or hourly_funding_pct <= config.HOURLY_FUNDING_WARN_PCT:
            funding_warn = f"🚨 负费率偏高({hourly_funding_pct:+.3f}%/h)"
        else:
            funding_warn = ""

        # 7) 1H 次高点、转弱判定、距破位距离与 Alpha
        has_secondary_high, has_upper_wick, h1_price, h2_price = self._detect_secondary_high(df_1h)
        # V2.5 防坑：1H 实体收盘必须真正落在 1H VWAP 下方，避免 4H 强守 VWAP 的高位洗盘误判破位
        prev_1h_closed_below_vwap = (
            len(df_1h) >= 2
            and float(df_1h.iloc[-2]["Close"]) < float(df_1h.iloc[-2]["VWAP15"])
        )
        below_1h_vwap = price <= vwap15_1h
        below_1h_ma10 = price <= ma10_1h
        below_1h_any = below_1h_vwap or below_1h_ma10
        below_15m_weak = (price <= vwap15_15m) and (
            has_rsi_divergence or orderflow_res.liquidity_sweep or orderflow_res.passive_absorption or price < ma20_15m
        )
        # 情况 B（已破位转弱）：必须满足 1H 实体收在 1H VWAP 下方 + 现价 <= 1H VWAP15 且 15m/1H 走弱
        case_b_broken = (
            prev_1h_closed_below_vwap
            and below_1h_vwap
            and (price <= ma10_1h or price <= ma20_15m or price <= vwap15_15m)
        )
        weakening_confirmed = case_b_broken or below_15m_weak

        # 计算距破位位（1H VWAP15 或 15m VWAP15）的距离，用于 👀 重点盯盘预警
        dist_1h_vwap_pct = (price - vwap15_1h) / vwap15_1h * 100.0 if vwap15_1h > 0 else 99.0
        dist_15m_vwap_pct = (price - vwap15_15m) / vwap15_15m * 100.0 if vwap15_15m > 0 else 99.0
        near_breakdown = (
            (0.0 < dist_1h_vwap_pct <= config.WATCH_NEAR_BREAK_PCT)
            or (0.0 < dist_15m_vwap_pct <= config.WATCH_NEAR_BREAK_PCT)
        )

        alpha_4h_pct = round(coin_4h_chg_pct - btc_status.rolling_4h_pct, 2)
        alpha_tag = "👾 独立妖币" if alpha_4h_pct >= config.ALPHA_4H_DEMON_PCT else ""

        ma20_4h = float(df_4h.iloc[-1]["MA20"])
        bias_4h_ma20_pct = (price - ma20_4h) / ma20_4h * 100.0 if ma20_4h > 0 else 0.0

        # =====================================================================
        # 模块 1 & 模块 2：36H 波段止盈 + 三模式动态挂空区 & 动态止损 + 铁律防倒挂
        # =====================================================================
        raw_tp1 = pump_high - 0.50 * pump_range
        raw_tp2 = pump_high - 0.618 * pump_range
        tp1 = raw_tp1 * config.TP_FRONTRUN_BUFFER
        tp2 = raw_tp2 * config.TP_FRONTRUN_BUFFER

        is_late_stage = price <= tp1 * config.LATE_STAGE_TP1_BUFFER
        late_stage_warn = "⚠️ 已跌至中后段，谨防低位追空" if is_late_stage else ""

        # 若 50% 回撤（TP1）已被砸穿，自动把 TP2（61.8% 回撤）晋升为主目标，78.6% 作为 TP2
        if tp1 >= price * 0.995:
            tp1 = raw_tp2 * config.TP_FRONTRUN_BUFFER
            tp2 = max(
                pump_low * config.TP_FRONTRUN_BUFFER,
                (pump_high - 0.786 * pump_range) * config.TP_FRONTRUN_BUFFER,
            )

        has_valid_entry = True
        setup_mode = "MODE_A"
        setup_mode_label = "模式A·顶部次高点空"
        entry_low = 0.0
        entry_high = 0.0
        sl = 0.0

        # V2.5 模式 B 硬过滤：必须满足 1H 实体收盘在 1H VWAP 下方且现价也在 1H VWAP 下方
        bearish_15m_1h = (
            prev_1h_closed_below_vwap
            and (price < vwap15_1h)
            and (price < ma20_15m)
            and (ma5_15m <= ma20_15m or ma10_1h <= ma20_1h)
        )

        # ---- 模式 B：破位顺势阶梯空（回撤 15% ~ 38%，15m/1H 空头排列且现价 < 15m MA20）----
        if (
            is_macro_pump
            and (config.MODE_A_MAX_DD <= dd <= config.MODE_B_MAX_DD)
            and bearish_15m_1h
            and (tp1 < price * 0.992)
        ):
            setup_mode = "MODE_B"
            setup_mode_label = "模式B·破位阶梯空"
            # 挂空区下移至 15m MA20 ~ 1H MA10 反抽区，严格控制在现价上方 0.8% ~ 4.0%
            entry_low = min(max(ma20_15m, price * 1.008), price * 1.026)
            upper_ref = max(ma10_1h, vwap15_1h, ma20_15m * 1.012)
            entry_high = min(max(upper_ref, entry_low * 1.010), price * 1.040)
            if entry_high <= entry_low:
                entry_high = entry_low * 1.010
            avg_entry = (entry_low + entry_high) / 2.0

            # 止损锚点：最近 6 根 1H 阶梯高点 + 0.5 * ATR_1H（边界 2.5% ~ 8.0%）
            step_high_6h = max(float(df_1h.iloc[-6:]["High"].max()), entry_high)
            sl_raw = step_high_6h + config.ATR_SL_MULTIPLIER * atr14_1h
            sl = min(
                max(sl_raw, avg_entry * (1.0 + config.MODE_AB_SL_MIN_PCT / 100.0)),
                avg_entry * (1.0 + config.MODE_AB_SL_MAX_PCT / 100.0),
            )

        # ---- 模式 C：15m 微结构快单（非大周期暴涨币，但 15m 滞涨/顶背离/VWAP 受阻）----
        elif (not is_macro_pump) and (has_15m_micro_signal or mode in ("DEMO", "CHECK")):
            setup_mode = "MODE_C"
            setup_mode_label = "15m快单"
            recent_15m_hi = float(df_15m.iloc[-8:]["High"].max())
            # 若 15m 正在创出新高加速拉升（无上方压力且在 15m VWAP 上方），不生成挂空价
            if price > vwap15_15m and recent_15m_hi < price * 1.004 and not orderflow_res.liquidity_sweep:
                has_valid_entry = False
                setup_mode = "WAIT_BREAK"
                setup_mode_label = "未转弱·暂不挂空"
            else:
                res_15m = max(vwap15_15m, ma10_15m, recent_15m_hi * 0.992)
                entry_low = min(max(price * 1.004, res_15m * 0.997), price * 1.018)
                entry_high = max(
                    entry_low * 1.007,
                    min(max(res_15m * 1.006, recent_15m_hi), price * 1.028),
                )
                avg_entry = (entry_low + entry_high) / 2.0
                sl_raw = max(recent_15m_hi, entry_high) + config.ATR_SL_MULTIPLIER * atr14_15m
                sl = min(
                    max(sl_raw, avg_entry * (1.0 + config.MODE_C_SL_MIN_PCT / 100.0)),
                    avg_entry * (1.0 + config.MODE_C_SL_MAX_PCT / 100.0),
                )
                # 快单紧凑目标：博 3.5% ~ 5.5% 短线快肉
                tp1 = min(price * 0.985, avg_entry * (1.0 - config.MODE_C_TP1_PCT / 100.0))
                tp2 = min(tp1 * 0.985, avg_entry * (1.0 - config.MODE_C_TP2_PCT / 100.0))
                is_late_stage = False
                late_stage_warn = ""

        # ---- 模式 A：顶部次高点空（回撤 < 15%，或非模式 B 的波段回落结构）----
        else:
            if dd > config.MODE_B_MAX_DD or tp1 >= price * 0.995:
                # 已砸穿 38% 回撤或已跌破 61.8% 回撤位，严禁低位追空
                has_valid_entry = False
                setup_mode = "WAIT_BREAK"
                setup_mode_label = "深跌末端·暂不追空"
            elif case_b_broken:
                # 情况 B（已破位转弱：现价 <= 1H VWAP15 且 15m/1H 走弱）
                setup_mode = "MODE_A"
                setup_mode_label = "模式A·顶部次高点空"
                overhead_candidates = [
                    x for x in (ma20_15m, ma10_1h, vwap15_1h) if x >= price * config.ENTRY_MIN_BUFFER_RATIO
                ]
                if overhead_candidates:
                    entry_low = max(price * 1.004, min(overhead_candidates))
                    entry_high = max(entry_low * 1.010, max(overhead_candidates))
                    # 防止挂空上沿高出过远导致无法成交
                    entry_high = min(entry_high, max(entry_low * 1.015, pump_high * 0.99))
                else:
                    entry_low = max(price * 1.005, pump_high * 0.94)
                    entry_high = max(entry_low * 1.010, pump_high * 0.98)
            else:
                # 情况 A（尚未转弱：现价 > 1H MA10 或 > 1H VWAP15）
                # 严禁使用脚下的 1H MA10/VWAP15，必须向上锚定上方真实压力带！
                if pump_high < price * 1.018 and not orderflow_res.liquidity_sweep:
                    # 上方已无有效参考阻力（正在加速创新高逼空），严禁生成挂空价
                    has_valid_entry = False
                    setup_mode = "WAIT_BREAK"
                    setup_mode_label = "未转弱·暂不挂空"
                else:
                    setup_mode = "MODE_A"
                    setup_mode_label = (
                        "模式A·顶部次高点(15m转弱)" if weakening_confirmed else "模式A·上方压力带(未破1H)"
                    )
                    if has_secondary_high and h2_price >= price * 1.008:
                        entry_low = max(price * 1.006, h2_price * 0.988)
                        entry_high = max(
                            entry_low * 1.010, min(h2_price * 1.004, pump_high * 0.992)
                        )
                    else:
                        band_low = pump_high * 0.94
                        band_high = pump_high * 0.98
                        if band_high <= price * 1.008:
                            has_valid_entry = False
                            setup_mode = "WAIT_BREAK"
                            setup_mode_label = "未转弱·暂不挂空"
                        else:
                            entry_low = max(price * 1.006, band_low)
                            entry_high = max(entry_low * 1.010, band_high)

            if has_valid_entry:
                avg_entry = (entry_low + entry_high) / 2.0
                local_hi_1h = max(
                    h2_price if (has_secondary_high and h2_price >= entry_low) else float(df_1h.iloc[-12:]["High"].max()),
                    entry_high,
                )
                sl_raw = local_hi_1h + config.ATR_SL_MULTIPLIER * atr14_1h
                sl = min(
                    max(sl_raw, avg_entry * (1.0 + config.MODE_AB_SL_MIN_PCT / 100.0)),
                    avg_entry * (1.0 + config.MODE_AB_SL_MAX_PCT / 100.0),
                )

        # ---- 模块 1 铁律强制断言 & 盈亏比计算 ----
        if has_valid_entry:
            self._assert_no_inversion(sym, price, entry_low, entry_high)
            entry_mid = (entry_low + entry_high) / 2.0
            stop_dist = sl - entry_mid
            sl_pct = round(stop_dist / entry_mid * 100.0, 2) if entry_mid > 0 else 0.0
            rr_tp1 = round((entry_mid - tp1) / stop_dist, 2) if (stop_dist > 0 and tp1 < entry_mid) else 0.0
            rr_tp2 = round((entry_mid - tp2) / stop_dist, 2) if (stop_dist > 0 and tp2 < entry_mid) else 0.0
            structure_unready = False
            if rr_tp1 <= 0:
                rr_warn = "⚠️ 目标空间不足/暂勿追空"
            elif rr_tp1 < config.MIN_RR_TP1 or rr_tp2 < config.MIN_RR_TP2:
                rr_warn = f"⚠️ 盈亏比未达 1:{config.MIN_RR_TP1:.1f}/1:{config.MIN_RR_TP2:.1f}"
            else:
                rr_warn = ""
        else:
            entry_low = 0.0
            entry_high = 0.0
            entry_mid = 0.0
            sl = 0.0
            sl_pct = 0.0
            rr_tp1 = 0.0
            rr_tp2 = 0.0
            structure_unready = True
            rr_warn = f"⏳ 暂不挂空（未转弱，等待跌破 1H VWAP {format_price(vwap15_1h, price_decimals)} 后再看）"

        # =====================================================================
        # 模块 3：流动性分级与内部风控计算（卡片挂单区不再输出强制币数/金额）
        # =====================================================================
        ultra_thin_reasons: List[str] = []
        if usdt_volume_24h < config.ULTRA_THIN_VOL_24H:
            ultra_thin_reasons.append(f"24h额{usdt_volume_24h/1e6:.1f}M<5M")
        if oi_vol_ratio_pct > config.ULTRA_THIN_OI_VOL_PCT:
            ultra_thin_reasons.append(f"OI/额={oi_vol_ratio_pct:.0f}%>40%")
        if depth_available and orderflow_res.min_side_usdt < config.ULTRA_THIN_DEPTH_USDT:
            ultra_thin_reasons.append(f"±2%深度{orderflow_res.min_side_usdt/1e3:.1f}k<80k")

        is_ultra_thin = len(ultra_thin_reasons) > 0
        risk_u = config.ULTRA_THIN_RISK_USDT if is_ultra_thin else config.NORMAL_RISK_USDT
        ultra_thin_warn = (
            "⚠️ 极薄盘/高控盘：严禁补仓，务必用逐仓" if is_ultra_thin else ""
        )

        if has_valid_entry and sl > entry_mid > 0:
            stop_pct_ratio = (sl - entry_mid) / entry_mid
            notional_usdt = round(risk_u / stop_pct_ratio, 2)
            total_coins = notional_usdt / entry_mid
            per_tranche_coins = total_coins / 2.0
            margin_usdt = round(
                notional_usdt / config.MAX_LEVERAGE if config.MAX_LEVERAGE > 0 else notional_usdt,
                2,
            )
        else:
            notional_usdt = 0.0
            total_coins = 0.0
            per_tranche_coins = 0.0
            margin_usdt = 0.0

        # =====================================================================
        # 模块 4：V2.3 百分制打分与双层主动推送分级
        # =====================================================================
        has_reversal_feature = (
            weakening_confirmed
            or has_rsi_divergence
            or orderflow_res.liquidity_sweep
            or orderflow_res.passive_absorption
        )
        score_result = evaluate_score(
            has_valid_entry=has_valid_entry,
            weakening_confirmed=weakening_confirmed,
            near_breakdown=near_breakdown,
            has_reversal_feature=has_reversal_feature,
            has_secondary_high=has_secondary_high,
            has_upper_wick=has_upper_wick,
            rr_tp1=rr_tp1,
            rr_tp2=rr_tp2,
            funding_rate_pct=funding_rate_pct,
            oi_stats=oi_stats,
            spot_div=spot_div,
            btc_1h_pct=btc_status.change_1h_pct,
            btc_4h_pct=btc_status.rolling_4h_pct,
            index_basis_pct=index_basis_pct,
            has_rsi_divergence=has_rsi_divergence,
            high_oi_vol_ratio=high_oi_vol_ratio,
            orderflow_score_delta=orderflow_res.score_delta,
            oi_15m_surge_pct=oi_15m_surge_pct,
            hourly_funding_pct=hourly_funding_pct,
        )

        # V2.5.2 仅使用已收盘 5m K 线检测 V 反急刹车（零未来函数，卡片提示+模拟盘急刹车保护）
        v_rebound_brake, short_term_overheat_warn = self._check_5m_rebound_overheat(
            sym, oi_5m_turned_up=oi_5m_turned_up, oi_15m_surge_pct=oi_15m_surge_pct
        )
        safe_leverage = (
            max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / sl_pct)))
            if sl_pct > 0
            else 5
        )

        # 若具备有效挂空结构，同步写入 radar_snapshots 供 Bitget 只读实盘接管匹配模式与原结构点位
        if has_valid_entry and sl > 0 and tp1 > 0:
            self.storage.upsert_radar_snapshot(
                symbol=sym,
                setup_mode=setup_mode,
                entry_low=entry_low,
                entry_high=entry_high,
                entry_mid=entry_mid,
                sl=sl,
                tp1=tp1,
                tp2=tp2,
                is_ultra_thin=is_ultra_thin,
                updated_at=self.client.now_ts(),
            )

        high_90d, recent_swing_high_90d = self._detect_recent_swing_high_90d(df_1d)
        scan_time_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")

        # V2.6 精选共振标签（严格已收盘 K 线，仅作标签展示，不改变原 V2.6 硬门槛与打分）
        has_bear_ifvg = False
        vegas_bear_aligned = False
        if len(df_1h) >= 10:
            df_1h_cl = df_1h.iloc[:-1]
            has_bear_ifvg = _detect_bear_ifvg_closed(df_1h_cl, price, lookback=24)
            cl_1h_s = df_1h_cl["Close"].astype(float)
            e144_1h = float(cl_1h_s.ewm(span=144, adjust=False).mean().iloc[-1])
            e169_1h = float(cl_1h_s.ewm(span=169, adjust=False).mean().iloc[-1])
            e144_4h = e144_1h
            if len(df_4h) >= 20:
                cl_4h_s = df_4h.iloc[:-1]["Close"].astype(float)
                e144_4h = float(cl_4h_s.ewm(span=144, adjust=False).mean().iloc[-1])
            vegas_bear_aligned = bool((price < max(e144_1h, e169_1h)) or (e144_1h < e144_4h))
        oi_ge_15m = bool((oi_usdt == 0.0) or (oi_usdt >= config.LOW_OI_WARN_USDT))
        is_elite_resonance = bool(has_bear_ifvg and vegas_bear_aligned and oi_ge_15m)

        return CandidateSignal(
            symbol=sym,
            mode=mode,
            scan_time_bj=scan_time_bj,
            setup_mode=setup_mode,
            setup_mode_label=setup_mode_label,
            has_valid_entry=has_valid_entry,
            wait_vwap_price=vwap15_1h,
            price=price,
            price_decimals=price_decimals,
            change_24h_pct=round(change_24h_pct, 2),
            coin_4h_chg_pct=coin_4h_chg_pct,
            alpha_4h_pct=alpha_4h_pct,
            alpha_tag=alpha_tag,
            rvol_1h=rvol_1h,
            high_24h=high_24h,
            pump_low=pump_low,
            pump_high=pump_high,
            pullback_pct=round(pullback_pct, 2),
            drawdown_pct=drawdown_pct,
            usdt_volume_24h=usdt_volume_24h,
            oi_usdt=oi_usdt,
            oi_vol_ratio_pct=oi_vol_ratio_pct,
            high_oi_vol_ratio=high_oi_vol_ratio,
            oi_stats=oi_stats,
            oi_tag=oi_tag,
            oi_15m_surge_pct=oi_15m_surge_pct,
            funding_rate_pct=round(funding_rate_pct, 4),
            funding_interval_hours=funding_interval_hours,
            funding_countdown=funding_countdown,
            funding_warn=funding_warn,
            funding_blocked=funding_blocked,
            thin_book_warn=thin_book_warn,
            index_price=index_price,
            index_basis_pct=index_basis_pct,
            index_basis_warn=index_basis_warn,
            depth_bid_2pct=orderflow_res.bid_usdt,
            depth_ask_2pct=orderflow_res.ask_usdt,
            depth_min_side_2pct=orderflow_res.min_side_usdt,
            thin_depth_warn=orderflow_res.thin_depth_warn,
            atr14_1h=atr14_1h,
            rsi_15m=rsi_15m,
            rsi_1h=rsi_1h,
            has_rsi_divergence=has_rsi_divergence,
            rsi_div_label=rsi_div_label,
            h1_price=h1_price,
            h2_price=h2_price,
            has_secondary_high=has_secondary_high,
            has_upper_wick=has_upper_wick,
            below_ma10_or_vwap15=below_1h_any,
            weakening_confirmed=weakening_confirmed,
            structure_unready=structure_unready,
            bias_4h_ma20_pct=round(bias_4h_ma20_pct, 2),
            entry_low=entry_low,
            entry_high=entry_high,
            entry_mid=entry_mid,
            sl=sl,
            sl_pct=sl_pct,
            tp1=tp1,
            tp2=tp2,
            rr=rr_tp1,
            rr_tp1=rr_tp1,
            rr_tp2=rr_tp2,
            rr_warn=rr_warn,
            is_late_stage=is_late_stage,
            late_stage_warn=late_stage_warn,
            is_ultra_thin=is_ultra_thin,
            ultra_thin_reasons=ultra_thin_reasons,
            ultra_thin_warn=ultra_thin_warn,
            total_coins=total_coins,
            per_tranche_coins=per_tranche_coins,
            high_90d=high_90d,
            recent_swing_high_90d=recent_swing_high_90d,
            risk_usdt=risk_u,
            notional_usdt=notional_usdt,
            margin_usdt=margin_usdt,
            max_leverage=config.MAX_LEVERAGE,
            btc_status=btc_status,
            spot_divergence=spot_div,
            orderflow=orderflow_res,
            score_result=score_result,
            df_1h=df_1h,
            df_1d=df_1d,
            oi_5m_rebound_pct=oi_5m_rebound_pct,
            short_term_overheat_warn=short_term_overheat_warn,
            v_rebound_brake=v_rebound_brake,
            hourly_funding_pct=hourly_funding_pct,
            minutes_to_funding=minutes_to_funding,
            near_funding_warn=near_funding_warn,
            safe_leverage=safe_leverage,
            has_bear_ifvg=has_bear_ifvg,
            vegas_bear_aligned=vegas_bear_aligned,
            is_elite_resonance=is_elite_resonance,
            rejection_reasons=rejection_reasons,
        )

    def _check_5m_rebound_overheat(
        self,
        symbol: str,
        oi_5m_turned_up: bool = False,
        oi_15m_surge_pct: float = 0.0,
    ) -> Tuple[bool, str]:
        """
        V2.5.2 仅使用【已收盘】5m K 线（df_5m.iloc[:-1]，零未来函数）检测 V 反急刹车：
        - 近 3 根已收盘 5m 有 >= 2 根强阳线（上影线 < 40%）且累计涨幅 > 1.5 * ATR_5m，且最新收盘站在 5m MA5 上方无拒接；或
        - 5m OI 由跌转升 >= 1.5% / 伴随反弹 15m OI 回升 >= 2.5% -> 触发 🛑 5m V反急刹车
        - 否则若近 3 根已收盘 5m 连续收阳且均在 5m VWAP 上方 -> 温和提示 ⚡ 5m反弹加速中
        """
        if oi_5m_turned_up:
            return True, "🛑 5m V反急刹车：OI回升加速中，慎防迎头接空"

        try:
            df_5m = add_indicators(
                to_beijing_naive(self.client.get_candles(symbol, "5m", limit=26))
            )
            # 严格只取已收盘 K 线（排除最后一根尚未完结的当前 K 线）
            df_closed = df_5m.iloc[:-1] if len(df_5m) >= 5 else df_5m
            if len(df_closed) < 3:
                return False, ""

            bars3 = df_closed.iloc[-3:]
            atr_5m = float(df_closed.iloc[-1]["ATR14"])
            strong_bulls = 0
            all_green_above_vwap = True
            for _, row in bars3.iterrows():
                op = float(row["Open"])
                hi = float(row["High"])
                lo = float(row["Low"])
                cl = float(row["Close"])
                vw = float(row["VWAP15"])
                rng = hi - lo
                upper_wick_ratio = (hi - max(op, cl)) / rng if rng > 0 else 0.0
                if cl > op and upper_wick_ratio < 0.40:
                    strong_bulls += 1
                if not (cl > op and cl > vw):
                    all_green_above_vwap = False

            last_bar = bars3.iloc[-1]
            last_rng = float(last_bar["High"]) - float(last_bar["Low"])
            last_wick = (
                (float(last_bar["High"]) - max(float(last_bar["Open"]), float(last_bar["Close"]))) / last_rng
                if last_rng > 0
                else 0.0
            )
            no_reject_above_ma5 = (
                float(last_bar["Close"]) > float(last_bar["MA5"])
                and last_wick < 0.40
            )
            cum_gain = float(bars3.iloc[-1]["Close"]) - float(bars3.iloc[0]["Open"])

            if (
                strong_bulls >= 2
                and atr_5m > 0
                and cum_gain > config.V_REBOUND_5M_ATR_MULT * atr_5m
                and no_reject_above_ma5
            ):
                return True, "🛑 5m V反急刹车：反弹加速中，慎防迎头接空"

            if (
                oi_15m_surge_pct >= config.OI_15M_REBOUND_BRAKE_PCT
                and float(last_bar["Close"]) > float(last_bar["Open"])
                and no_reject_above_ma5
            ):
                return True, "🛑 5m V反急刹车：放量增仓反弹中，慎防迎头接空"

            if all_green_above_vwap:
                return False, "⚡ 5m反弹加速中，勿抢跑追挂"
        except Exception:
            pass
        return False, ""

    def _record_top_tickers_oi(
        self, tickers: List[Dict[str, Any]], contracts_map: Dict[str, Dict[str, Any]]
    ) -> None:
        """零额外请求：每轮将涨幅前 25 纯加密标的的 tickers.holdingAmount*lastPr 写入 oi_history，保障 15m OI 突增数据连续。"""
        ranked: List[Tuple[float, str, float, float]] = []
        for t in tickers:
            sym = str(t.get("symbol", "")).upper()
            if not sym:
                continue
            is_crypto, _ = self.is_pure_crypto_altcoin(sym, contracts_map)
            if not is_crypto:
                continue
            price = safe_float(t.get("lastPr"))
            hold_sz = safe_float(t.get("holdingAmount"))
            if price <= 0 or hold_sz <= 0:
                continue
            chg = safe_float(t.get("change24h"))
            ranked.append((chg, sym, hold_sz * price, price))
        ranked.sort(key=lambda x: x[0], reverse=True)
        now_ts = int(time.time())
        for _, sym, oi_usdt, price in ranked[:25]:
            self.storage.record_oi(sym, oi_usdt=oi_usdt, price=price, timestamp=now_ts)

    def scan_once(
        self,
    ) -> Tuple[BTCStatus, List[CandidateSignal]]:
        """
        执行一轮 V2.5 扫描（严控 Top 10 深度拉取防 429）：
        返回 (btc_status, s_action_signals)，仅向私人信号频道推送真正的 🚨 S级可行动信号。
        """
        contracts_map = self._get_contracts_map()
        spot_map = self._get_spot_map(ttl_seconds=10.0)
        btc_status = self.get_btc_status()
        tickers = self.client.get_tickers()

        pre_candidates = self._select_prescreen_pool(
            tickers=tickers,
            contracts_map=contracts_map,
            spot_map=spot_map,
            strict_live=True,
        )

        s_action_signals: List[CandidateSignal] = []

        for ticker in pre_candidates:
            sym = str(ticker["symbol"]).upper()
            sig = self.analyze_symbol(
                symbol=sym,
                ticker=ticker,
                btc_status=btc_status,
                contracts_map=contracts_map,
                spot_map=spot_map,
                mode="LIVE",
                enforce_pool_filter=True,
            )
            if sig is None:
                continue

            if sig.score_result.push_tier == "S_ACTION":
                if self.storage.can_alert(
                    sym,
                    current_high_24h=sig.high_24h,
                    cooldown_hours=config.COOLDOWN_HOURS,
                    new_high_tolerance=config.NEW_HIGH_TOLERANCE,
                ):
                    s_action_signals.append(sig)

        # 本轮分析结束后，补充记录涨幅前 25 标的的 OI 快照，为下轮 15m OI 校验预热
        self._record_top_tickers_oi(tickers, contracts_map)

        return btc_status, s_action_signals

    def analyze_demo(self, symbol: str, mode: str = "DEMO") -> CandidateSignal:
        """--demo 或 /check 模式：强制对指定真实标的执行 V2.3 完整透明化体检。"""
        sym = symbol.strip().upper()
        if not sym.endswith("USDT"):
            sym += "USDT"

        contracts_map = self._get_contracts_map()
        spot_map = self._get_spot_map(ttl_seconds=60.0)
        btc_status = self.get_btc_status()
        tickers = self.client.get_tickers()

        ticker = next(
            (t for t in tickers if str(t.get("symbol", "")).upper() == sym), None
        )
        if ticker is None:
            raise ValueError(f"在 Bitget USDT-FUTURES 中未找到标的: {sym}")

        sig = self.analyze_symbol(
            symbol=sym,
            ticker=ticker,
            btc_status=btc_status,
            contracts_map=contracts_map,
            spot_map=spot_map,
            mode=mode,
            enforce_pool_filter=False,
        )
        if sig is None:
            raise RuntimeError(f"无法为 {sym} 生成分析数据")
        return sig

    def get_live_top(
        self, limit: int = 3
    ) -> Tuple[str, BTCStatus, List[CandidateSignal]]:
        """
        /top 实时拉取模式（V2.3）：
        跳过旧缓存，实时拉取 Bitget 合约+现货+深度+逐笔，最多评估前 10 个标的，
        按总分从高到低返回前 3 名（全明文展示挂空区/止损/止盈/仓位）。
        """
        fetch_time_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")
        contracts_map = self._get_contracts_map()
        spot_map = self._get_spot_map(ttl_seconds=0.0)
        btc_status = self.get_btc_status()
        tickers = self.client.get_tickers()

        pool = self._select_prescreen_pool(
            tickers=tickers,
            contracts_map=contracts_map,
            spot_map=spot_map,
            strict_live=False,
        )

        signals: List[CandidateSignal] = []
        for ticker in pool:
            sym = str(ticker["symbol"]).upper()
            sig = self.analyze_symbol(
                symbol=sym,
                ticker=ticker,
                btc_status=btc_status,
                contracts_map=contracts_map,
                spot_map=spot_map,
                mode="CHECK",
                enforce_pool_filter=True,
            )
            if sig is not None:
                signals.append(sig)

        signals.sort(
            key=lambda s: (
                s.score_result.total_score,
                1 if s.has_valid_entry else 0,
                -len(s.score_result.hard_gate_failures),
                s.rr_tp1,
            ),
            reverse=True,
        )
        return fetch_time_bj, btc_status, signals[:limit]

    def scan_manual_long(
        self, limit: int = 3
    ) -> Tuple[str, BTCStatus, List[Dict[str, Any]]]:
        """纯手动 /long 强势现货支撑回踩低吸通道（不参与自动推、不写入空单战绩表）。"""
        fetch_time_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")
        contracts_map = self._get_contracts_map()
        spot_map = self._get_spot_map(ttl_seconds=0.0)
        btc_status = self.get_btc_status()
        tickers = self.client.get_tickers()

        pre: List[Tuple[float, Dict[str, Any], float]] = []
        for t in tickers:
            sym = str(t.get("symbol", "")).upper()
            if not sym:
                continue
            is_crypto, _ = self.is_pure_crypto_altcoin(sym, contracts_map)
            if not is_crypto:
                continue

            spot_t = spot_map.get(sym)
            if not spot_t:
                continue
            spot_vol = safe_float(spot_t.get("usdtVolume") or spot_t.get("quoteVolume"))
            if spot_vol < 200_000.0:
                continue

            fut_vol = safe_float(t.get("usdtVolume"))
            if fut_vol < 5_000_000.0:
                continue

            chg_24h = safe_float(t.get("change24h")) * 100.0
            if not (2.0 <= chg_24h <= 45.0):
                continue

            pre.append((chg_24h, t, spot_vol))

        pre.sort(key=lambda x: x[0], reverse=True)
        top_pre = pre[: config.MAX_DEEP_SCAN_CANDIDATES]

        results: List[Dict[str, Any]] = []
        for chg_24h, t, spot_vol in top_pre:
            sym = str(t["symbol"]).upper()
            price = safe_float(t.get("lastPr"))
            high_24h = safe_float(t.get("high24h"))
            if price <= 0:
                continue

            df_1h = add_indicators(to_beijing_naive(self.client.get_candles(sym, "1H", limit=40)))
            df_4h = add_indicators(to_beijing_naive(self.client.get_candles(sym, "4H", limit=25)))
            if len(df_1h) < 20 or len(df_4h) < 10:
                continue

            base_4h = float(df_1h.iloc[-5]["Close"])
            coin_4h_chg = (price - base_4h) / base_4h * 100.0 if base_4h > 0 else 0.0
            alpha_4h = coin_4h_chg - btc_status.rolling_4h_pct
            if alpha_4h < 2.0:
                continue

            ma10_1h = float(df_1h.iloc[-1]["MA10"])
            ma20_1h = float(df_1h.iloc[-1]["MA20"])
            vwap15_1h = float(df_1h.iloc[-1]["VWAP15"])
            atr14_1h = float(df_1h.iloc[-1]["ATR14"])
            ma20_4h = float(df_4h.iloc[-1]["MA20"])

            if price <= ma20_4h or ma10_1h < ma20_1h * 0.995:
                continue

            support_low = min(ma10_1h, vwap15_1h)
            support_high = max(ma10_1h, vwap15_1h)
            entry_mid = (support_low + support_high) / 2.0

            dist_pct = (price - support_high) / support_high * 100.0 if support_high > 0 else 99.0
            if not (-1.5 <= dist_pct <= 4.5):
                continue
            if float(df_1h.iloc[-1]["Close"]) < support_low * 0.995:
                continue

            recent_3h_low = float(df_1h.iloc[-3:]["Low"].min())
            sl_raw = min(recent_3h_low, support_low) - config.ATR_SL_MULTIPLIER * atr14_1h
            sl_min_dist = entry_mid * (1.0 - config.LONG_SL_MIN_PCT / 100.0)
            sl_max_dist = entry_mid * (1.0 - config.LONG_SL_MAX_PCT / 100.0)
            sl = max(min(sl_raw, sl_min_dist), sl_max_dist)
            sl_pct = (entry_mid - sl) / entry_mid * 100.0 if entry_mid > 0 else 0.0

            risk_dist = entry_mid - sl
            tp1 = max(high_24h, entry_mid + 1.5 * risk_dist)
            tp2 = entry_mid + 2.2 * risk_dist
            rr = (tp1 - entry_mid) / risk_dist if risk_dist > 0 else 0.0

            sl_ratio = risk_dist / entry_mid if entry_mid > 0 else 0.0
            notional = round(config.NORMAL_RISK_USDT / sl_ratio, 2) if sl_ratio > 0 else 0.0
            margin = round(notional / config.MAX_LEVERAGE if config.MAX_LEVERAGE > 0 else notional, 2)

            meta = contracts_map.get(sym, {})
            raw_pp = meta.get("pricePlace")
            dec = infer_price_decimals(price, int(raw_pp) if raw_pp not in (None, "") else None)

            results.append(
                {
                    "symbol": sym,
                    "price": price,
                    "decimals": dec,
                    "change_24h_pct": round(chg_24h, 2),
                    "coin_4h_chg_pct": round(coin_4h_chg, 2),
                    "alpha_4h_pct": round(alpha_4h, 2),
                    "spot_vol_m": round(spot_vol / 1e6, 2),
                    "fut_vol_m": round(safe_float(t.get("usdtVolume")) / 1e6, 2),
                    "entry_low": support_low,
                    "entry_high": support_high,
                    "sl": sl,
                    "sl_pct": round(sl_pct, 2),
                    "tp1": tp1,
                    "tp2": tp2,
                    "rr": round(rr, 2),
                    "notional_usdt": notional,
                    "margin_usdt": margin,
                    "funding_pct": round(safe_float(t.get("fundingRate")) * 100.0, 4),
                }
            )

        results.sort(key=lambda x: (x["alpha_4h_pct"], x["spot_vol_m"]), reverse=True)
        return fetch_time_bj, btc_status, results[:limit]
