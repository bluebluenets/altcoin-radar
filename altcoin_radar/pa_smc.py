"""
V2.5.2 PA 价格行为 + SMC 结构 + AB=CD 谐波量化识别引擎（pa_smc.py）：
全部采用确定性数学与因果摆动高低点算法（零未来函数、100% 公开只读行情），并输出可供 chart_gen.py 自动画线的几何坐标：
1. 分形摆动拐点（Swing High / Swing Low / ZigZag）：自动识别真实高低点波段骨架
2. SMC 镜像结构（对应 Sweep + MSS + Demand/Supply OB + 次低点/次高点回踩）：
   - SMC_BULL_MSS：扫前低流动性 -> 实体突破前高完成多头 MSS -> 需求区 OB / 回调承接区低多（含 RSI 底背离加分）
   - SMC_BEAR_MSS：扫前高流动性 -> 实体跌破前低完成空头 MSS -> 供给区 OB 回踩空
3. 经典 PA 形态 & 自动趋势线拟合（对应上升三角形颈线突破 + 上升趋势线回踩 + EMA20/50/200 多头排列）：
   - PA_ASC_TRIANGLE：抬高趋势线 + 水平阻力颈线收敛，回踩趋势线或突破颈线顺势做多
   - PA_TRENDLINE_PULLBACK：EMA 多头排列 + 有效上升趋势线回踩接针
4. AB=CD 谐波等距测算（Measured Move）：
   - 自动检测 A -> B -> C 回调落在 0.382 ~ 0.786 斐波那契黄金区，计算等距目标 D = C + (B - A) 与 1.272 扩展位，并在 K 线图上画出预测折线箭头！
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import config
from bitget_client import BitgetPublicClient
from strategy import (
    BTCStatus,
    add_indicators,
    infer_price_decimals,
    safe_float,
    to_beijing_naive,
)


@dataclass
class PivotPoint:
    idx: int         # 在绘图 DataFrame 中的整数位置索引
    kind: str        # "H" | "L"
    price: float


@dataclass
class PASMCSetup:
    symbol: str
    scan_time_bj: str
    direction: str                  # "long" | "short"
    pattern_type: str               # SMC_BULL_MSS / PA_ASC_TRIANGLE / PA_TRENDLINE_PULLBACK / PA_ABCD_BULL / SMC_BEAR_MSS / PA_ABCD_BEAR / STRUCTURE_SCAN
    pattern_label_cn: str
    pattern_label_en: str
    score: int
    price: float
    price_decimals: int
    change_24h_pct: float
    coin_4h_chg_pct: float
    alpha_4h_pct: float
    usdt_vol_24h: float
    spot_vol_24h: float
    funding_rate_pct: float
    atr14_1h: float
    ema_bullish: bool
    has_rsi_bull_div: bool
    # 交易计划（严格防倒挂，单批最佳位）
    has_plan: bool
    entry_price: float
    entry_low: float
    entry_high: float
    sl: float
    sl_pct: float
    tp1: float
    tp2: float
    rr_tp1: float
    rr_tp2: float
    safe_leverage: int
    # 自动画线几何数据（供 chart_gen.py 在 1H / 4H 图上画线）
    pivots_1h: List[PivotPoint] = field(default_factory=list)
    trendline_1h: Optional[Tuple[int, float, int, float, str]] = None   # (x1, y1, x2, y2, label)
    neckline_1h: Optional[Tuple[int, float, str]] = None              # (x_start, price, label)
    mss_line_1h: Optional[Tuple[int, float, str]] = None              # (x_start, price, label)
    ob_box_1h: Optional[Tuple[int, float, float, str]] = None         # (x_start, low, high, label)
    abcd_1h: Optional[Dict[str, Any]] = None                          # A/B/C/D coordinates & retrace ratio
    confluence_methods: List[str] = field(default_factory=list)       # 独立命中的方法清单（用于多流派共振筛选）
    confluence_count: int = 0
    entry_spread_pct: float = 0.0                                     # 多方法点位重合偏差%（越小越重合）
    tags: List[str] = field(default_factory=list)
    summary_notes: List[str] = field(default_factory=list)
    df_1h: pd.DataFrame = field(default_factory=pd.DataFrame)
    df_4h: pd.DataFrame = field(default_factory=pd.DataFrame)


def add_pa_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """补充 EMA20 / EMA50 / EMA200 与标准 MA/VWAP/ATR/RSI。"""
    out = add_indicators(df)
    if out.empty:
        return out
    out["EMA20"] = out["Close"].ewm(span=20, adjust=False).mean()
    out["EMA50"] = out["Close"].ewm(span=50, adjust=False).mean()
    out["EMA200"] = out["Close"].ewm(span=200, adjust=False).mean()
    return out


def compute_safe_leverage(stop_pct: float, max_lev: int = config.PAPER_SAFE_LEV_MAX) -> int:
    """按结构止损幅度反推不比止损先爆仓的最大安全逐仓杠杆（留 20% 缓冲防维持保证金/费率提前强平）。"""
    if stop_pct <= 0:
        return 5
    raw = int(80.0 / stop_pct)
    return max(2, min(max_lev, raw))


def detect_pivots(
    df: pd.DataFrame,
    left: int = config.PA_PIVOT_LEFT,
    right: int = config.PA_PIVOT_RIGHT,
) -> List[PivotPoint]:
    """
    严格因果确认的分形摆动高低点提取，并自动归并为严格交替的 ZigZag (H-L-H-L) 拐点序列。
    """
    if df is None or len(df) < (left + right + 3):
        return []

    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    n = len(df)

    raw: List[PivotPoint] = []
    for i in range(left, n - right):
        win_h = highs[i - left : i + right + 1]
        win_l = lows[i - left : i + right + 1]
        is_h = highs[i] >= float(np.max(win_h)) and highs[i] > float(np.min(win_h))
        is_l = lows[i] <= float(np.min(win_l)) and lows[i] < float(np.max(win_l))
        if is_h and not is_l:
            raw.append(PivotPoint(idx=i, kind="H", price=float(highs[i])))
        elif is_l and not is_h:
            raw.append(PivotPoint(idx=i, kind="L", price=float(lows[i])))

    # 归并连续同类型拐点（两个 L 之间留最高的 H，两个 H 之间留最低的 L）
    cleaned: List[PivotPoint] = []
    for p in raw:
        if not cleaned:
            cleaned.append(p)
            continue
        last = cleaned[-1]
        if last.kind == p.kind:
            if (p.kind == "H" and p.price >= last.price) or (
                p.kind == "L" and p.price <= last.price
            ):
                cleaned[-1] = p
        else:
            cleaned.append(p)
    return cleaned


def detect_rsi_bullish_divergence(df: pd.DataFrame) -> bool:
    """检测近期价格创低/逼近前低但 RSI(14) 抬高的多头底背离（对应 trader-c 回调背离）。"""
    if df is None or len(df) < 16 or "RSI14" not in df.columns:
        return False
    window = df.iloc[-min(24, len(df)) :]
    lows = window["Low"].to_numpy(dtype=float)
    closes = window["Close"].to_numpy(dtype=float)
    rsis = window["RSI14"].to_numpy(dtype=float)
    n = len(window)

    early_end = n - 3
    oversold_indices = [i for i in range(early_end) if rsis[i] <= 42.0]
    if not oversold_indices:
        return False

    idx1 = min(oversold_indices, key=lambda i: lows[i])
    l1, rsi1 = lows[idx1], rsis[idx1]
    recent_start = max(idx1 + 2, n - 6)
    if recent_start >= n:
        return False
    idx2 = min(range(recent_start, n), key=lambda i: lows[i])
    l2, rsi2 = lows[idx2], rsis[idx2]
    return bool(l2 <= l1 * 1.015 and rsi2 >= rsi1 + 3.0 and closes[-1] > l2)


def detect_abcd_pattern(
    pivots: List[PivotPoint],
    current_idx: int,
    current_price: float,
) -> Optional[Dict[str, Any]]:
    """
    AB=CD 谐波等距测算：
    检查最后 3 个交替拐点 A -> B -> C：
    - 看涨 AB=CD (L -> H -> L)：BC 回撤落在 AB 的 0.382 ~ 0.786，预测 D = C + (B - A)
    - 看跌 AB=CD (H -> L -> H)：BC 反弹落在 AB 的 0.382 ~ 0.786，预测 D = C - (A - B)
    """
    if len(pivots) < 3 or current_price <= 0:
        return None

    for start in range(len(pivots) - 3, max(-1, len(pivots) - 6), -1):
        a, b, c = pivots[start], pivots[start + 1], pivots[start + 2]
        if current_idx - c.idx > 24:
            continue

        # 看涨 AB=CD (L -> H -> L)
        if a.kind == "L" and b.kind == "H" and c.kind == "L":
            ab = b.price - a.price
            if ab <= a.price * 0.03:
                continue
            retrace = (b.price - c.price) / ab
            if not (config.PA_ABCD_RETRACE_MIN <= retrace <= config.PA_ABCD_RETRACE_MAX):
                continue
            d_100 = c.price + ab
            d_1272 = c.price + 1.272 * ab
            # 价格尚未跌破 C，且未走完 D_100 的 75%（仍有充足盈亏空间）
            if current_price >= c.price * 0.992 and current_price <= c.price + 0.75 * ab:
                leg_bars = max(4, b.idx - a.idx)
                return {
                    "direction": "long",
                    "A": (a.idx, a.price),
                    "B": (b.idx, b.price),
                    "C": (c.idx, c.price),
                    "D_idx": c.idx + min(leg_bars, 16),
                    "D_100": d_100,
                    "D_1272": d_1272,
                    "retrace": round(retrace, 3),
                }

        # 看跌 AB=CD (H -> L -> H)
        if a.kind == "H" and b.kind == "L" and c.kind == "H":
            ab = a.price - b.price
            if ab <= b.price * 0.03:
                continue
            retrace = (c.price - b.price) / ab
            if not (config.PA_ABCD_RETRACE_MIN <= retrace <= config.PA_ABCD_RETRACE_MAX):
                continue
            d_100 = max(b.price * 0.5, c.price - ab)
            d_1272 = max(b.price * 0.4, c.price - 1.272 * ab)
            if current_price <= c.price * 1.008 and current_price >= c.price - 0.75 * ab:
                leg_bars = max(4, b.idx - a.idx)
                return {
                    "direction": "short",
                    "A": (a.idx, a.price),
                    "B": (b.idx, b.price),
                    "C": (c.idx, c.price),
                    "D_idx": c.idx + min(leg_bars, 16),
                    "D_100": d_100,
                    "D_1272": d_1272,
                    "retrace": round(retrace, 3),
                }

    return None


def detect_smc_bull_mss(
    df: pd.DataFrame,
    pivots: List[PivotPoint],
    current_price: float,
    atr14: float,
) -> Optional[Dict[str, Any]]:
    """
    SMC 多头镜像 Setup（对应 trader-c：Sweep 扫低点流动性 -> 向上突破完成 Bullish MSS -> OB 需求区/回调承接）：
    """
    if len(pivots) < 3 or len(df) < 25 or current_price <= 0:
        return None

    lows = [p for p in pivots if p.kind == "L"]
    highs = [p for p in pivots if p.kind == "H"]
    if len(lows) < 2 or not highs:
        return None

    n = len(df)
    last_l = lows[-1]
    prev_l = lows[-2]
    # 1) 寻找低点扫流动性或双底企稳（last_l 刺破或回踩 prev_l，且离现在不太远）
    if (n - 1 - last_l.idx) > 28:
        return None
    swept = last_l.price <= prev_l.price * 1.006

    # 2) 寻找 prev_l 与 last_l 之间（或紧接在 last_l 前）的局部摆动高点作为 MSS 突破线
    mss_candidates = [h for h in highs if prev_l.idx <= h.idx < last_l.idx]
    if not mss_candidates:
        mss_candidates = [h for h in highs if h.idx < last_l.idx and (last_l.idx - h.idx) <= 24]
    if not mss_candidates:
        return None
    mss_h = mss_candidates[-1]
    mss_price = mss_h.price

    # 3) 检查 last_l 之后是否已有 K 线收盘强势突破 mss_price（确认 Bullish MSS）
    after_df = df.iloc[last_l.idx + 1 :]
    if after_df.empty:
        return None
    broke_bars = [
        last_l.idx + 1 + i
        for i, (_, r) in enumerate(after_df.iterrows())
        if float(r["Close"]) > mss_price * 1.002
    ]
    if not broke_bars:
        return None

    break_idx = broke_bars[0]
    impulse_high = float(after_df["High"].max())
    if impulse_high <= last_l.price * 1.03:
        return None

    # 4) 定位 Bullish Order Block (OB)：突破前最后一根阴线（或回调 50%–61.8% 黄金需求区）
    ob_idx = last_l.idx
    ob_low = last_l.price
    ob_high = last_l.price + 0.382 * (impulse_high - last_l.price)
    for k in range(break_idx - 1, max(last_l.idx - 2, 0), -1):
        bar = df.iloc[k]
        if float(bar["Close"]) < float(bar["Open"]):
            ob_idx = k
            ob_low = float(bar["Low"])
            ob_high = max(float(bar["Open"]), float(bar["High"]) * 0.998)
            break

    # 5) 确保价格正在回调向需求区或刚企稳（未跌破 OB/前低，且未涨飞远离 OB）
    if current_price < ob_low * 0.992:
        return None
    dist_from_ob_pct = (current_price - ob_high) / ob_high * 100.0 if ob_high > 0 else 99.0
    if dist_from_ob_pct > 6.5:
        return None

    entry_price = min(max(ob_high, ob_low + (ob_high - ob_low) * 0.6), current_price * 0.997)
    sl_raw = min(ob_low, last_l.price) - config.ATR_SL_MULTIPLIER * atr14
    sl = max(min(sl_raw, entry_price * 0.975), entry_price * 0.920)
    risk = entry_price - sl
    if risk <= entry_price * 0.008:
        return None

    tp1 = max(impulse_high * 0.995, entry_price + 1.8 * risk)
    tp2 = max(tp1 * 1.015, entry_price + 2.8 * risk)
    return {
        "swept": swept,
        "mss_idx": mss_h.idx,
        "mss_price": mss_price,
        "ob_idx": ob_idx,
        "ob_low": ob_low,
        "ob_high": ob_high,
        "impulse_high": impulse_high,
        "entry_price": entry_price,
        "entry_low": max(ob_low * 1.003, sl * 1.015),
        "entry_high": entry_price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
    }


def detect_smc_bear_mss(
    df: pd.DataFrame,
    pivots: List[PivotPoint],
    current_price: float,
    atr14: float,
) -> Optional[Dict[str, Any]]:
    """
    SMC 空头镜像 Setup（扫前高流动性 -> 实体跌破前低完成 Bearish MSS -> Supply OB 供给区回踩做空）：
    """
    if len(pivots) < 3 or len(df) < 25 or current_price <= 0:
        return None

    lows = [p for p in pivots if p.kind == "L"]
    highs = [p for p in pivots if p.kind == "H"]
    if len(highs) < 2 or not lows:
        return None

    n = len(df)
    last_h = highs[-1]
    prev_h = highs[-2]
    if (n - 1 - last_h.idx) > 28:
        return None
    swept = last_h.price >= prev_h.price * 0.994

    mss_candidates = [l for l in lows if prev_h.idx <= l.idx < last_h.idx]
    if not mss_candidates:
        mss_candidates = [l for l in lows if l.idx < last_h.idx and (last_h.idx - l.idx) <= 24]
    if not mss_candidates:
        return None
    mss_l = mss_candidates[-1]
    mss_price = mss_l.price

    after_df = df.iloc[last_h.idx + 1 :]
    if after_df.empty:
        return None
    broke_bars = [
        last_h.idx + 1 + i
        for i, (_, r) in enumerate(after_df.iterrows())
        if float(r["Close"]) < mss_price * 0.998
    ]
    if not broke_bars:
        return None

    break_idx = broke_bars[0]
    impulse_low = float(after_df["Low"].min())
    if impulse_low >= last_h.price * 0.97:
        return None

    # 定位 Bearish Supply OB（跌破前最后一根阳线）
    ob_idx = last_h.idx
    ob_high = last_h.price
    ob_low = last_h.price - 0.382 * (last_h.price - impulse_low)
    for k in range(break_idx - 1, max(last_h.idx - 2, 0), -1):
        bar = df.iloc[k]
        if float(bar["Close"]) > float(bar["Open"]):
            ob_idx = k
            ob_high = float(bar["High"])
            ob_low = min(float(bar["Open"]), float(bar["Low"]) * 1.002)
            break

    if current_price > ob_high * 1.008:
        return None
    dist_from_ob_pct = (ob_low - current_price) / current_price * 100.0 if current_price > 0 else 99.0
    if dist_from_ob_pct > 6.5:
        return None

    entry_price = max(min(ob_low, ob_high - (ob_high - ob_low) * 0.4), current_price * 1.003)
    sl_raw = max(ob_high, last_h.price) + config.ATR_SL_MULTIPLIER * atr14
    sl = min(max(sl_raw, entry_price * 1.025), entry_price * 1.080)
    risk = sl - entry_price
    if risk <= entry_price * 0.008:
        return None

    tp1 = min(impulse_low * 1.005, entry_price - 1.8 * risk)
    tp2 = min(tp1 * 0.985, entry_price - 2.8 * risk)
    return {
        "swept": swept,
        "mss_idx": mss_l.idx,
        "mss_price": mss_price,
        "ob_idx": ob_idx,
        "ob_low": ob_low,
        "ob_high": ob_high,
        "impulse_low": impulse_low,
        "entry_price": entry_price,
        "entry_low": entry_price,
        "entry_high": min(ob_high * 0.997, sl * 0.985),
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
    }


def detect_pa_trendline_and_triangle(
    df: pd.DataFrame,
    pivots: List[PivotPoint],
    current_price: float,
    atr14: float,
) -> Optional[Dict[str, Any]]:
    """
    经典 PA 上升趋势线拟合 & 上升三角形颈线检测（对应 Leo 群 #RIVER / #BTC 4H 图）：
    - 用最近两个抬高摆动低点 L1 < L2 拟合支撑趋势线，并校验期间收盘有效守住趋势线；
    - 同步检测上方水平颈线阻力（>= 2 个相近 Swing High），命中则升级为上升三角形。
    """
    lows = [p for p in pivots if p.kind == "L"]
    highs = [p for p in pivots if p.kind == "H"]
    if len(lows) < 2 or len(df) < 25 or current_price <= 0:
        return None

    n = len(df)
    cur_idx = n - 1
    l2 = lows[-1]
    l1 = lows[-2]
    if l2.price <= l1.price * 1.01 or (l2.idx - l1.idx) < 4:
        return None
    if (cur_idx - l2.idx) > 26:
        return None

    slope = (l2.price - l1.price) / float(l2.idx - l1.idx)
    tl_now = l1.price + slope * float(cur_idx - l1.idx)
    if tl_now <= 0 or current_price < tl_now * 0.985:
        return None

    # 校验 l1 之后收盘破趋势线的次数 <= 1（确保是干净有效的上升趋势线）
    closes = df["Close"].to_numpy(dtype=float)
    breaks = 0
    for k in range(l1.idx + 1, n):
        tl_k = l1.price + slope * float(k - l1.idx)
        if closes[k] < tl_k * 0.992:
            breaks += 1
    if breaks > 1:
        return None

    dist_tl_pct = (current_price - tl_now) / tl_now * 100.0
    if dist_tl_pct > 6.5:
        return None

    # 检测上方水平颈线（上升三角形）
    recent_highs = [h for h in highs if h.idx >= l1.idx]
    neckline: Optional[float] = None
    neck_idx = l1.idx
    is_triangle = False
    if len(recent_highs) >= 2:
        h_last = recent_highs[-1]
        h_prev = recent_highs[-2]
        if h_last.price > l2.price and h_prev.price > l1.price:
            diff_pct = abs(h_last.price - h_prev.price) / max(h_last.price, h_prev.price) * 100.0
            if diff_pct <= config.PA_TRIANGLE_NECKLINE_TOL_PCT:
                neckline = (h_last.price + h_prev.price) / 2.0
                neck_idx = h_prev.idx
                is_triangle = True

    entry_price = min(max(tl_now * 1.004, current_price * 0.975), current_price * 0.997)
    sl_raw = tl_now - config.ATR_SL_MULTIPLIER * atr14
    sl = max(min(sl_raw, entry_price * 0.975), entry_price * 0.920)
    risk = entry_price - sl
    if risk <= entry_price * 0.008:
        return None

    if is_triangle and neckline is not None and neckline > entry_price:
        tri_height = max(neckline - l1.price, 2.0 * risk)
        tp1 = max(neckline * 0.995, entry_price + 1.6 * risk)
        tp2 = max(neckline + 0.618 * tri_height, entry_price + 2.5 * risk)
    else:
        recent_hi = float(df.iloc[-24:]["High"].max())
        tp1 = max(recent_hi * 0.995, entry_price + 1.6 * risk)
        tp2 = max(tp1 * 1.02, entry_price + 2.5 * risk)

    return {
        "is_triangle": is_triangle,
        "trendline": (l1.idx, l1.price, cur_idx, tl_now),
        "neckline": (neck_idx, neckline) if (is_triangle and neckline is not None) else None,
        "tl_now": tl_now,
        "entry_price": entry_price,
        "entry_low": max(tl_now * 0.998, sl * 1.012),
        "entry_high": entry_price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
    }


class PASMCAnalyzer:
    """PA 价格行为 + SMC 结构 + AB=CD 谐波扫描与单币自动画线分析器（V2.5.2）。"""

    def __init__(self, client: BitgetPublicClient) -> None:
        self.client = client
        self._contracts_cache: Dict[str, Dict[str, Any]] = {}
        self._contracts_ts: float = 0.0

    def _get_contracts_map(self) -> Dict[str, Dict[str, Any]]:
        now = datetime.now().timestamp()
        if not self._contracts_cache or (now - self._contracts_ts) >= 3600.0:
            contracts = self.client.get_contracts()
            self._contracts_cache = {
                str(c.get("symbol", "")).upper(): c for c in contracts if c.get("symbol")
            }
            self._contracts_ts = now
        return self._contracts_cache

    @staticmethod
    def _is_crypto_perp(sym: str, contracts_map: Dict[str, Dict[str, Any]]) -> bool:
        if sym in config.EXCLUDED_SYMBOLS:
            return False
        if any(sym.endswith(suf) for suf in config.EXCLUDED_SUFFIXES):
            return False
        meta = contracts_map.get(sym)
        if meta:
            if str(meta.get("isRwa", "NO")).upper() == "YES":
                return False
            if str(meta.get("symbolStatus", "")).lower() != "normal":
                return False
            if str(meta.get("symbolType", "")).lower() != "perpetual":
                return False
        return True

    def analyze_symbol(
        self,
        symbol: str,
        ticker: Optional[Dict[str, Any]] = None,
        btc_4h_pct: float = 0.0,
        spot_map: Optional[Dict[str, Dict[str, Any]]] = None,
        contracts_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> PASMCSetup:
        """对任意单个合约执行完整的 PA + SMC + AB=CD 结构解析并输出画线坐标。"""
        sym = symbol.strip().upper()
        if not sym.endswith("USDT"):
            sym += "USDT"

        c_map = contracts_map if contracts_map is not None else self._get_contracts_map()
        s_map = spot_map if spot_map is not None else self.client.get_spot_tickers_map()
        if ticker is None:
            tickers = self.client.get_tickers()
            ticker = next((t for t in tickers if str(t.get("symbol", "")).upper() == sym), None)
            if ticker is None:
                raise ValueError(f"在 Bitget USDT-FUTURES 中未找到标的: {sym}")

        price = safe_float(ticker.get("lastPr"))
        chg_24h = round(safe_float(ticker.get("change24h")) * 100.0, 2)
        usdt_vol = safe_float(ticker.get("usdtVolume"))
        funding_pct = round(safe_float(ticker.get("fundingRate")) * 100.0, 4)
        spot_t = s_map.get(sym)
        spot_vol = safe_float(spot_t.get("usdtVolume") or spot_t.get("quoteVolume")) if spot_t else 0.0

        meta = c_map.get(sym, {})
        raw_pp = meta.get("pricePlace")
        dec = infer_price_decimals(price, int(raw_pp) if raw_pp not in (None, "") else None)

        df_1h_full = add_pa_indicators(to_beijing_naive(self.client.get_candles(sym, "1H", limit=96)))
        df_4h_full = add_pa_indicators(to_beijing_naive(self.client.get_candles(sym, "4H", limit=80)))
        if df_1h_full.empty or df_4h_full.empty:
            raise RuntimeError(f"无法获取 {sym} 的 1H/4H K 线数据")

        # 绘图窗口取最近 72 根 1H，保证 pivot 索引与绘图坐标 1:1 严格对齐
        df_1h = df_1h_full.tail(72).copy()
        df_4h = df_4h_full.tail(60).copy()

        base_4h = float(df_1h.iloc[-5]["Close"]) if len(df_1h) >= 5 else price
        coin_4h_pct = round((price - base_4h) / base_4h * 100.0, 2) if base_4h > 0 else 0.0
        alpha_4h = round(coin_4h_pct - btc_4h_pct, 2)

        atr14_1h = float(df_1h.iloc[-1]["ATR14"]) or (price * 0.02)
        ema20_1h = float(df_1h.iloc[-1]["EMA20"])
        ema50_1h = float(df_1h.iloc[-1]["EMA50"])
        ema20_4h = float(df_4h.iloc[-1]["EMA20"])
        ema50_4h = float(df_4h.iloc[-1]["EMA50"])
        ema_bullish = (ema20_1h >= ema50_1h * 0.996) and (price >= ema20_4h * 0.99)
        ema_4h_strong = ema20_4h >= ema50_4h

        pivots_1h = detect_pivots(df_1h)
        has_rsi_div = detect_rsi_bullish_divergence(df_1h)
        cur_idx = len(df_1h) - 1

        # 依次识别 SMC Bull/Bear MSS、PA 趋势线/上升三角、AB=CD 谐波
        smc_bull = detect_smc_bull_mss(df_1h, pivots_1h, price, atr14_1h)
        smc_bear = detect_smc_bear_mss(df_1h, pivots_1h, price, atr14_1h)
        pa_tl = detect_pa_trendline_and_triangle(df_1h, pivots_1h, price, atr14_1h)
        abcd = detect_abcd_pattern(pivots_1h, cur_idx, price)

        tags: List[str] = []
        notes: List[str] = []
        bull_methods: List[Tuple[str, float]] = []
        bear_methods: List[Tuple[str, float]] = []
        trendline_geo = None
        neckline_geo = None
        mss_geo = None
        ob_geo = None

        if pa_tl is not None:
            x1, y1, x2, y2 = pa_tl["trendline"]
            trendline_geo = (x1, y1, x2, y2, "Rising Trendline")
            if pa_tl["neckline"] is not None:
                nx, ny = pa_tl["neckline"]
                neckline_geo = (nx, ny, "Triangle Neckline")
                tags.append("📐 上升三角形")
                bull_methods.append(("PA上升三角形", float(pa_tl["entry_price"])))
            else:
                tags.append("📈 上升趋势线支撑")
                bull_methods.append(("PA上升趋势线", float(pa_tl["entry_price"])))

        if smc_bull is not None:
            mss_geo = (smc_bull["mss_idx"], smc_bull["mss_price"], "Bullish MSS")
            ob_geo = (smc_bull["ob_idx"], smc_bull["ob_low"], smc_bull["ob_high"], "Demand OB")
            tags.append("🏛️ SMC多头MSS+OB" if smc_bull["swept"] else "🏛️ SMC突破回踩")
            bull_methods.append(("SMC多头(MSS+OB)", float(smc_bull["entry_price"])))

        if smc_bear is not None:
            tags.append("🏛️ SMC空头MSS+供给OB" if smc_bear["swept"] else "🏛️ SMC破位反抽空")
            bear_methods.append(("SMC空头(MSS+OB)", float(smc_bear["entry_price"])))

        if abcd is not None:
            dir_cn = "看涨" if abcd["direction"] == "long" else "看跌"
            tags.append(f"🦋 {dir_cn}AB=CD(回撤{abcd['retrace']:.2f})")
            c_p = float(abcd["C"][1])
            if abcd["direction"] == "long":
                ep_ab = min(max(c_p * 1.005, price * 0.985), price * 0.997)
                bull_methods.append((f"看涨AB=CD({abcd['retrace']:.2f})", ep_ab))
            else:
                ep_ab = max(min(c_p * 0.995, price * 1.015), price * 1.003)
                bear_methods.append((f"看跌AB=CD({abcd['retrace']:.2f})", ep_ab))

        if ema_bullish:
            tags.append("🟢 EMA多头排列")
        if has_rsi_div:
            tags.append("🔄 1H底背离")
        if spot_vol >= 200_000.0:
            tags.append(f"💎 现货{spot_vol/1e6:.1f}M")

        # 优选最强 Setup 并生成清晰交易计划（多方法重叠共振时自动融合重合点位！）
        score = 45
        direction = "long"
        pattern_type = "STRUCTURE_SCAN"
        pattern_label_cn = "结构观察（暂无高胜率共振）"
        pattern_label_en = "PA/SMC Structure Scan"
        has_plan = False
        entry_price = entry_low = entry_high = sl = tp1 = tp2 = 0.0

        # 优先比较多头共振数量 vs 空头共振数量
        prefer_bear = (len(bear_methods) > len(bull_methods)) and (len(bear_methods) >= 1)

        if not prefer_bear and smc_bull is not None:
            pattern_type = "SMC_BULL_MSS"
            pattern_label_cn = "SMC多头·MSS破位回踩OB"
            pattern_label_en = "SMC Bullish MSS + Demand OB"
            has_plan = True
            entry_price = smc_bull["entry_price"]
            entry_low = smc_bull["entry_low"]
            entry_high = smc_bull["entry_high"]
            sl = smc_bull["sl"]
            tp1 = smc_bull["tp1"]
            tp2 = smc_bull["tp2"]
            score = 72 + (6 if smc_bull["swept"] else 0)
            notes.append("已完成扫流动性/突破MSS，等待回踩需求OB区右侧企稳接多")

        if not prefer_bear and pa_tl is not None and (not has_plan or pa_tl["is_triangle"]):
            if not has_plan:
                pattern_type = "PA_ASC_TRIANGLE" if pa_tl["is_triangle"] else "PA_TRENDLINE_PULLBACK"
                pattern_label_cn = "PA经典·上升三角形支撑" if pa_tl["is_triangle"] else "PA经典·上升趋势线回踩"
                pattern_label_en = "PA Ascending Triangle" if pa_tl["is_triangle"] else "PA Rising Trendline Pullback"
                has_plan = True
                entry_price = pa_tl["entry_price"]
                entry_low = pa_tl["entry_low"]
                entry_high = pa_tl["entry_high"]
                sl = pa_tl["sl"]
                tp1 = pa_tl["tp1"]
                tp2 = pa_tl["tp2"]
                score = 72 if pa_tl["is_triangle"] else 68
                notes.append("低点逐步抬高且收盘守住上升趋势线，顺势回踩低吸")
            else:
                score += 8
                notes.append("与上升趋势线/三角形形成多流派共振")

        if prefer_bear and smc_bear is not None:
            direction = "short"
            pattern_type = "SMC_BEAR_MSS"
            pattern_label_cn = "SMC空头·MSS跌破反抽OB"
            pattern_label_en = "SMC Bearish MSS + Supply OB"
            mss_geo = (smc_bear["mss_idx"], smc_bear["mss_price"], "Bearish MSS")
            ob_geo = (smc_bear["ob_idx"], smc_bear["ob_low"], smc_bear["ob_high"], "Supply OB")
            has_plan = True
            entry_price = smc_bear["entry_price"]
            entry_low = smc_bear["entry_low"]
            entry_high = smc_bear["entry_high"]
            sl = smc_bear["sl"]
            tp1 = smc_bear["tp1"]
            tp2 = smc_bear["tp2"]
            score = 72 + (6 if smc_bear["swept"] else 0)
            notes.append("扫前高流动性并完成空头MSS跌破，等待反抽供给OB区做空")

        if abcd is not None:
            if abcd["direction"] == "long" and (not prefer_bear):
                c_p = float(abcd["C"][1])
                d_100 = float(abcd["D_100"])
                d_1272 = float(abcd["D_1272"])
                if has_plan and d_100 > entry_price * 1.02:
                    tp1 = min(max(tp1, d_100 * 0.995), entry_price + 3.0 * (entry_price - sl))
                    tp2 = max(tp2, d_1272 * 0.995)
                    score += 7
                    notes.append(f"叠加看涨 AB=CD 等距目标 D={d_100:.{dec}f}")
                elif not has_plan:
                    pattern_type = "PA_ABCD_BULL"
                    pattern_label_cn = "PA谐波·看涨AB=CD等距测算"
                    pattern_label_en = "PA Bullish AB=CD Measured Move"
                    has_plan = True
                    entry_price = min(max(c_p * 1.005, price * 0.985), price * 0.997)
                    sl_raw = c_p - config.ATR_SL_MULTIPLIER * atr14_1h
                    sl = max(min(sl_raw, entry_price * (1.0 - config.LONG_SL_MIN_PCT / 100.0)), entry_price * 0.920)
                    risk = max(entry_price - sl, entry_price * 0.015)
                    tp1 = max(d_100 * 0.995, entry_price + 1.5 * risk)
                    tp2 = max(d_1272 * 0.995, entry_price + 2.3 * risk)
                    entry_low = max(c_p * 1.002, sl * 1.012)
                    entry_high = entry_price
                    score = 68
                    notes.append(f"B->C 回撤 {abcd['retrace']:.3f}，按 AB=CD 等距测算目标 D")
            elif abcd["direction"] == "short" and (prefer_bear or not has_plan):
                direction = "short"
                c_p = float(abcd["C"][1])
                d_100 = float(abcd["D_100"])
                d_1272 = float(abcd["D_1272"])
                if has_plan and d_100 < entry_price * 0.98:
                    tp1 = max(min(tp1, d_100 * 1.005), entry_price - 3.0 * (sl - entry_price))
                    tp2 = min(tp2, d_1272 * 1.005)
                    score += 7
                    notes.append(f"叠加看跌 AB=CD 等距目标 D={d_100:.{dec}f}")
                elif not has_plan:
                    pattern_type = "PA_ABCD_BEAR"
                    pattern_label_cn = "PA谐波·看跌AB=CD等距测算"
                    pattern_label_en = "PA Bearish AB=CD Measured Move"
                    has_plan = True
                    entry_price = max(min(c_p * 0.995, price * 1.015), price * 1.003)
                    sl_raw = c_p + config.ATR_SL_MULTIPLIER * atr14_1h
                    sl = min(max(sl_raw, entry_price * (1.0 + config.MODE_AB_SL_MIN_PCT / 100.0)), entry_price * 1.080)
                    risk = max(sl - entry_price, entry_price * 0.015)
                    tp1 = min(d_100 * 1.005, entry_price - 1.5 * risk)
                    tp2 = min(d_1272 * 1.005, entry_price - 2.3 * risk)
                    entry_low = entry_price
                    entry_high = min(c_p * 0.998, sl * 0.988)
                    score = 68
                    notes.append(f"看跌 AB=CD 镜像（反弹回撤 {abcd['retrace']:.3f}），等距目标 D")

        # 汇总同方向独立共振方法并校验点位重合度（各方法挂单价偏差 <= 3.5% 视为高度重合，取交集均价！）
        active_methods = bull_methods if direction == "long" else bear_methods
        confluence_methods = [m[0] for m in active_methods]
        confluence_count = len(confluence_methods)
        entry_spread_pct = 0.0
        if len(active_methods) >= 2 and has_plan:
            m_prices = [m[1] for m in active_methods if m[1] > 0]
            if len(m_prices) >= 2:
                p_min, p_max = min(m_prices), max(m_prices)
                entry_spread_pct = round((p_max - p_min) / p_min * 100.0, 2) if p_min > 0 else 0.0
                if entry_spread_pct <= config.CONFLUENCE_ENTRY_MAX_SPREAD_PCT:
                    # 点位高度重合：取多流派均价并保留防倒挂边界
                    avg_ep = sum(m_prices) / len(m_prices)
                    if direction == "long":
                        entry_price = min(avg_ep, price * 0.997)
                        if sl >= entry_price * 0.985:
                            sl = entry_price * 0.965
                    else:
                        entry_price = max(avg_ep, price * 1.003)
                        if sl <= entry_price * 1.015:
                            sl = entry_price * 1.035
                    score += 6
                    notes.append(f"🔥 {confluence_count}套方法点位高度重合(偏差仅{entry_spread_pct:.2f}%)")

        # 额外趋势/现货/Alpha/背离加分 + V2.6 4H 大势逆势防接飞刀护栏
        if direction == "long":
            if price < ema20_4h * 0.992:
                score -= 12
                tags.append("⚠️逆4H大势")
                notes.append("当前价位于 4H EMA20 下方，属逆势反弹结构，仅作画线参考切勿盲目接飞刀")
            if ema_bullish:
                score += 6
            if ema_4h_strong:
                score += 4
            if has_rsi_div:
                score += 6
            if spot_vol >= 200_000.0:
                score += 5
            if alpha_4h >= 2.0:
                score += 5
        score = min(98, max(20, score))

        # 计算止损距离、盈亏比与最大安全逐仓杠杆
        sl_pct = 0.0
        rr_tp1 = 0.0
        rr_tp2 = 0.0
        safe_lev = 5
        if has_plan and entry_price > 0 and sl > 0:
            if direction == "long":
                stop_dist = entry_price - sl
                if stop_dist > 0:
                    sl_pct = round(stop_dist / entry_price * 100.0, 2)
                    rr_tp1 = round((tp1 - entry_price) / stop_dist, 2) if tp1 > entry_price else 0.0
                    rr_tp2 = round((tp2 - entry_price) / stop_dist, 2) if tp2 > entry_price else 0.0
            else:
                stop_dist = sl - entry_price
                if stop_dist > 0:
                    sl_pct = round(stop_dist / entry_price * 100.0, 2)
                    rr_tp1 = round((entry_price - tp1) / stop_dist, 2) if tp1 < entry_price else 0.0
                    rr_tp2 = round((entry_price - tp2) / stop_dist, 2) if tp2 < entry_price else 0.0
            safe_lev = compute_safe_leverage(sl_pct)

        return PASMCSetup(
            symbol=sym,
            scan_time_bj=datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            direction=direction,
            pattern_type=pattern_type,
            pattern_label_cn=pattern_label_cn,
            pattern_label_en=pattern_label_en,
            score=score,
            price=price,
            price_decimals=dec,
            change_24h_pct=chg_24h,
            coin_4h_chg_pct=coin_4h_pct,
            alpha_4h_pct=alpha_4h,
            usdt_vol_24h=usdt_vol,
            spot_vol_24h=spot_vol,
            funding_rate_pct=funding_pct,
            atr14_1h=atr14_1h,
            ema_bullish=ema_bullish,
            has_rsi_bull_div=has_rsi_div,
            has_plan=has_plan,
            entry_price=entry_price,
            entry_low=entry_low,
            entry_high=entry_high,
            sl=sl,
            sl_pct=sl_pct,
            tp1=tp1,
            tp2=tp2,
            rr_tp1=rr_tp1,
            rr_tp2=rr_tp2,
            safe_leverage=safe_lev,
            pivots_1h=pivots_1h,
            trendline_1h=trendline_geo,
            neckline_1h=neckline_geo,
            mss_line_1h=mss_geo,
            ob_box_1h=ob_geo,
            abcd_1h=abcd,
            confluence_methods=confluence_methods,
            confluence_count=confluence_count,
            entry_spread_pct=entry_spread_pct,
            tags=tags,
            summary_notes=notes,
            df_1h=df_1h,
            df_4h=df_4h,
        )

    def scan_top_setups(
        self,
        btc_status: Optional[BTCStatus] = None,
        limit: int = 3,
        long_only: bool = False,
    ) -> Tuple[str, List[PASMCSetup]]:
        """实时扫描全市场高流动性活跃币，筛出最优 SMC / PA / AB=CD Setup Top N（严控 Top 10 防 429）。"""
        fetch_time_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")
        c_map = self._get_contracts_map()
        s_map = self.client.get_spot_tickers_map()
        tickers = self.client.get_tickers()
        btc_4h = btc_status.rolling_4h_pct if btc_status is not None else 0.0

        # 初筛：纯加密合约 + 24h 成交额 >= 5M + 具备现货支撑优先 + 活跃涨跌幅 (+2% ~ +45%)
        pool: List[Tuple[float, Dict[str, Any]]] = []
        for t in tickers:
            sym = str(t.get("symbol", "")).upper()
            if not sym or not self._is_crypto_perp(sym, c_map):
                continue
            vol = safe_float(t.get("usdtVolume"))
            if vol < config.PA_MIN_USDT_VOL_24H:
                continue
            chg = safe_float(t.get("change24h")) * 100.0
            if not (1.5 <= chg <= 45.0):
                continue
            spot_t = s_map.get(sym)
            has_spot = bool(spot_t and safe_float(spot_t.get("usdtVolume") or spot_t.get("quoteVolume")) >= 200_000.0)
            rank_score = chg + (8.0 if has_spot else 0.0)
            pool.append((rank_score, t))

        pool.sort(key=lambda x: x[0], reverse=True)
        setups: List[PASMCSetup] = []
        for _, t in pool[: config.MAX_DEEP_SCAN_CANDIDATES]:
            sym = str(t["symbol"]).upper()
            try:
                st = self.analyze_symbol(
                    sym,
                    ticker=t,
                    btc_4h_pct=btc_4h,
                    spot_map=s_map,
                    contracts_map=c_map,
                )
            except Exception:
                continue
            if not st.has_plan or st.rr_tp1 < config.PAPER_LONG_MIN_RR:
                continue
            if long_only and st.direction != "long":
                continue
            if st.score >= 70:
                setups.append(st)

        setups.sort(key=lambda s: (s.confluence_count, s.score, s.rr_tp1, s.alpha_4h_pct), reverse=True)
        return fetch_time_bj, setups[:limit]
