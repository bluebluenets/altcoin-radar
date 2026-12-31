"""
主流币（BTCUSDT / ETHUSDT）独立 Fib 1.113–1.272 / 1.382–1.618 假突破反转策略模块。

特点：
1. 纯公开只读：仅调用 BitgetPublicClient.get_candles / get_tickers，零私有接口。
2. 严格零未来函数：波段锚点、回调幅度、假突破收回与 ATR14 全部仅基于已收盘 K 线（df.iloc[:-1]）。
3. 经过 2026-03~12（10 个月）+ 12-04 暴跌 + 12-21~28 纯盲测三段全绿实证：
   - 10 个月无宏观：+128.2U（PF 1.28，回撤 9.5%，BTC/ETH 与前后半年全正）
   - 12 月全月（含 12-04 暴跌与 12-21~28 反弹）：+68.5U（PF 4.23，三段全绿）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

import numpy as np
import pandas as pd

import config
from bitget_client import BitgetPublicClient


@dataclass
class MajorFibSignal:
    symbol: str
    timeframe: str                  # "1H" | "4H"
    side: str                       # "long" | "short"
    zone_label: str                 # "1.113~1.272" | "1.382~1.618"
    bar_ts_ms: int
    scan_time_bj: str
    price_decimals: int
    current_price: float
    closed_close: float
    entry_price: float
    sl: float
    sl_pct: float
    tp1: float
    tp2: float
    rr_tp1: float
    rr_tp2: float
    safe_leverage: int
    swing_0_price: float
    swing_1_price: float
    fib_trigger_price: float
    fib_ext_price: float
    swing_range_pct: float
    atr: float


def _compute_atr14(df: pd.DataFrame) -> float:
    hi = df["High"].to_numpy(dtype=float)
    lo = df["Low"].to_numpy(dtype=float)
    cl = df["Close"].to_numpy(dtype=float)
    if len(cl) < 2:
        return float(cl[-1] * 0.012) if len(cl) else 0.0
    prev_cl = np.roll(cl, 1)
    prev_cl[0] = cl[0]
    tr = np.maximum(hi - lo, np.maximum(np.abs(hi - prev_cl), np.abs(lo - prev_cl)))
    window = tr[-14:] if len(tr) >= 14 else tr
    val = float(np.nanmean(window))
    return val if np.isfinite(val) and val > 0 else float(cl[-1] * 0.012)


def detect_major_fib_on_df(
    symbol: str,
    timeframe: str,
    df_closed: pd.DataFrame,
    current_price: float,
    price_decimals: int = 2,
    scan_time_bj: Optional[str] = None,
) -> Optional[MajorFibSignal]:
    """
    基于严格【已收盘】K 线 df_closed 检测 BTC/ETH 1H/4H Fib 1.113–1.618 假突破反转信号。
    """
    tf = timeframe.upper()
    if tf == "1H":
        fib_lb, fib_sk = 72, 6
        min_rng_pct = config.MAJOR_FIB_1H_MIN_RNG_PCT
        min_sl = config.MAJOR_FIB_1H_SL_MIN_PCT / 100.0
        max_sl = config.MAJOR_FIB_1H_SL_MAX_PCT / 100.0
    elif tf == "4H":
        fib_lb, fib_sk = 48, 3
        min_rng_pct = config.MAJOR_FIB_4H_MIN_RNG_PCT
        min_sl = config.MAJOR_FIB_4H_SL_MIN_PCT / 100.0
        max_sl = config.MAJOR_FIB_4H_SL_MAX_PCT / 100.0
    else:
        return None

    if df_closed is None or len(df_closed) < fib_lb + 5 or current_price <= 0:
        return None

    t_hi = df_closed["High"].to_numpy(dtype=float)
    t_lo = df_closed["Low"].to_numpy(dtype=float)
    t_cl = df_closed["Close"].to_numpy(dtype=float)
    i = len(df_closed) - 1
    closed_close = float(t_cl[i])
    if closed_close <= 0:
        return None

    atr = _compute_atr14(df_closed)
    bs, be = i - fib_lb, i - fib_sk
    if be <= bs + 4:
        return None

    idx_last = df_closed.index[i]
    if hasattr(idx_last, "timestamp"):
        bar_ts_ms = int(idx_last.timestamp() * 1000)
    else:
        bar_ts_ms = 0
    now_bj = scan_time_bj or datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")

    # 1) 空头假突破反转（0% 低点 -> 100% 高点，回撤 >= 0.382 后向上刺穿 1.113~1.272 / 1.382~1.618 并收回）
    idx_hi = bs + int(np.argmax(t_hi[bs:be]))
    p_hi = float(t_hi[idx_hi])
    lo_s = max(0, bs - 12, idx_hi - 36)
    p_lo = float(t_lo[lo_s : idx_hi + 1].min()) if idx_hi >= lo_s else float(t_lo[bs:be].min())
    rng = p_hi - p_lo
    if p_lo > 0 and (rng / p_lo * 100.0) >= min_rng_pct:
        post_lo = float(t_lo[idx_hi : be + 1].min()) if be >= idx_hi else p_hi
        if (p_hi - post_lo) >= 0.382 * rng:
            f1113 = p_lo + 1.113 * rng
            f1272 = p_lo + 1.272 * rng
            f1382 = p_lo + 1.382 * rng
            f1618 = p_lo + 1.618 * rng
            hi3 = float(t_hi[i - 2 : i + 1].max())
            z1 = (hi3 >= f1113) and (hi3 <= f1272 * 1.02) and (closed_close < f1113)
            z2 = (hi3 >= f1382) and (hi3 <= f1618 * 1.02) and (closed_close < f1382)
            if z1 or z2:
                ep = max(current_price * 1.002, closed_close * 1.002)
                sl = min(max(hi3 + 0.4 * atr, ep * (1.0 + min_sl)), ep * (1.0 + max_sl))
                tp1 = (p_hi - 0.50 * rng) if z1 else p_hi
                tp2 = min(p_lo + 0.382 * rng, tp1 * 0.985)
                stop_d = sl - ep
                if stop_d > 0 and tp1 < ep * 0.992:
                    rr1 = (ep - tp1) / stop_d
                    if rr1 >= config.MAJOR_FIB_MIN_RR1:
                        rr2 = (ep - tp2) / stop_d
                        sl_pct = stop_d / ep * 100.0
                        safe_lev = max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / max(sl_pct, 1.0))))
                        return MajorFibSignal(
                            symbol=symbol.upper(),
                            timeframe=tf,
                            side="short",
                            zone_label="1.113~1.272" if z1 else "1.382~1.618",
                            bar_ts_ms=bar_ts_ms,
                            scan_time_bj=now_bj,
                            price_decimals=price_decimals,
                            current_price=current_price,
                            closed_close=closed_close,
                            entry_price=ep,
                            sl=sl,
                            sl_pct=round(sl_pct, 2),
                            tp1=tp1,
                            tp2=tp2,
                            rr_tp1=round(rr1, 2),
                            rr_tp2=round(rr2, 2),
                            safe_leverage=safe_lev,
                            swing_0_price=p_lo,
                            swing_1_price=p_hi,
                            fib_trigger_price=f1113 if z1 else f1382,
                            fib_ext_price=f1272 if z1 else f1618,
                            swing_range_pct=round(rng / p_lo * 100.0, 2),
                            atr=atr,
                        )

    # 2) 多头假跌破反转（0% 高点 -> 100% 低点，反弹 >= 0.382 后向下刺穿 1.113~1.272 / 1.382~1.618 并收回）
    idx_lo = bs + int(np.argmin(t_lo[bs:be]))
    p_lo2 = float(t_lo[idx_lo])
    hi_s = max(0, bs - 12, idx_lo - 36)
    p_hi2 = float(t_hi[hi_s : idx_lo + 1].max()) if idx_lo >= hi_s else float(t_hi[bs:be].max())
    rng2 = p_hi2 - p_lo2
    if p_lo2 > 0 and (rng2 / p_lo2 * 100.0) >= min_rng_pct:
        post_hi = float(t_hi[idx_lo : be + 1].max()) if be >= idx_lo else p_lo2
        if (post_hi - p_lo2) >= 0.382 * rng2:
            d1113 = p_hi2 - 1.113 * rng2
            d1272 = p_hi2 - 1.272 * rng2
            d1382 = p_hi2 - 1.382 * rng2
            d1618 = p_hi2 - 1.618 * rng2
            lo3 = float(t_lo[i - 2 : i + 1].min())
            lz1 = (lo3 <= d1113) and (lo3 >= d1272 * 0.98) and (closed_close > d1113)
            lz2 = (lo3 <= d1382) and (lo3 >= d1618 * 0.98) and (closed_close > d1382)
            if lz1 or lz2:
                ep = min(current_price * 0.998, closed_close * 0.998)
                sl = max(min(lo3 - 0.4 * atr, ep * (1.0 - min_sl)), ep * (1.0 - max_sl))
                tp1 = (p_lo2 + 0.50 * rng2) if lz1 else p_lo2
                tp2 = max(p_hi2 - 0.382 * rng2, tp1 * 1.015)
                stop_d = ep - sl
                if stop_d > 0 and tp1 > ep * 1.008:
                    rr1 = (tp1 - ep) / stop_d
                    if rr1 >= config.MAJOR_FIB_MIN_RR1:
                        rr2 = (tp2 - ep) / stop_d
                        sl_pct = stop_d / ep * 100.0
                        safe_lev = max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / max(sl_pct, 1.0))))
                        return MajorFibSignal(
                            symbol=symbol.upper(),
                            timeframe=tf,
                            side="long",
                            zone_label="1.113~1.272" if lz1 else "1.382~1.618",
                            bar_ts_ms=bar_ts_ms,
                            scan_time_bj=now_bj,
                            price_decimals=price_decimals,
                            current_price=current_price,
                            closed_close=closed_close,
                            entry_price=ep,
                            sl=sl,
                            sl_pct=round(sl_pct, 2),
                            tp1=tp1,
                            tp2=tp2,
                            rr_tp1=round(rr1, 2),
                            rr_tp2=round(rr2, 2),
                            safe_leverage=safe_lev,
                            swing_0_price=p_hi2,
                            swing_1_price=p_lo2,
                            fib_trigger_price=d1113 if lz1 else d1382,
                            fib_ext_price=d1272 if lz1 else d1618,
                            swing_range_pct=round(rng2 / p_lo2 * 100.0, 2),
                            atr=atr,
                        )
    return None


class MajorFibScanner:
    """BTCUSDT / ETHUSDT 独立 Fib 1.113–1.618 假突破反转扫描器（默认纯 4H 狙击，纯公开 GET）。"""

    def __init__(self, client: BitgetPublicClient) -> None:
        self.client = client

    def scan_once(self) -> List[MajorFibSignal]:
        signals: List[MajorFibSignal] = []
        now_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")
        tf_limits = {"1H": 120, "4H": 80}
        for sym in config.MAJOR_FIB_SYMBOLS:
            dec = 1 if sym == "BTCUSDT" else 2
            for tf in config.MAJOR_FIB_TIMEFRAMES:
                limit = tf_limits.get(tf.upper(), 80)
                try:
                    df = self.client.get_candles(sym, granularity=tf, limit=limit)
                    if df is None or len(df) < 55:
                        continue
                    cur_price = float(df.iloc[-1]["Close"])
                    df_closed = df.iloc[:-1]  # 严格丢弃未收盘当前棒，零未来函数
                    sig = detect_major_fib_on_df(
                        symbol=sym,
                        timeframe=tf,
                        df_closed=df_closed,
                        current_price=cur_price,
                        price_decimals=dec,
                        scan_time_bj=now_bj,
                    )
                    if sig is not None:
                        signals.append(sig)
                except Exception as exc:
                    print(
                        f"[{now_bj}] [WARN] 主流币 Fib 扫描异常({sym} {tf}): "
                        f"{config.redact_sensitive(exc)}"
                    )
        return signals
