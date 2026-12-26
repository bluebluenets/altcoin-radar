"""
V2.2 Orderflow 订单流与做市商特征识别模块（orderflow.py）：
全部基于 Bitget V2 公开 REST 数据（15m/1H K线、merge-depth ±2% 深度、fills 近 100 笔逐笔成交），
作为独立加分项和盘面标签（总分封顶 100，不设为死板一票否决）：
1. 流动性扫荡（Liquidity Sweep）         -> 🎯 猎杀前高流动性 (+8分)
2. 高位被动吸收（Passive Absorption）    -> 🧱 高位被动吸收 (+8分)
3. 盘口墙压制与薄盘警示                  -> 🛡️ 上方卖墙压制 (+4分) / ⚠️ 薄盘易滑点 (-10分)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

import pandas as pd

import config


@dataclass
class OrderflowResult:
    bid_usdt: float
    ask_usdt: float
    min_side_usdt: float
    bid_ask_ratio: float
    ask_bid_ratio: float
    depth_available: bool
    taker_buy_pct: float
    net_delta_usdt: float
    fills_count: int
    fills_available: bool
    liquidity_sweep: bool
    passive_absorption: bool
    ask_wall_pressure: bool
    bid_wall_support: bool
    thin_depth: bool
    thin_depth_warn: str
    score_delta: int
    tags: List[str] = field(default_factory=list)


def _check_liquidity_sweep(df: pd.DataFrame) -> bool:
    """
    检查最近 3 根 K 线：
    最高价刺破前 20 根区间高点，但收盘缩回前高下方，且上影线占整根振幅 >= 45%。
    """
    if df is None or len(df) < 23:
        return False

    n = len(df)
    for idx in range(n - 3, n):
        prior_window = df.iloc[idx - 20 : idx]
        if prior_window.empty:
            continue
        prior_high = float(prior_window["High"].max())
        bar = df.iloc[idx]
        hi = float(bar["High"])
        lo = float(bar["Low"])
        op = float(bar["Open"])
        cl = float(bar["Close"])
        rng = hi - lo
        if rng <= 0:
            continue
        upper_wick = hi - max(op, cl)
        if (
            hi > prior_high
            and cl < prior_high
            and (upper_wick / rng) >= config.SWEEP_WICK_RATIO_MIN
        ):
            return True
    return False


def _check_volume_stall(df: pd.DataFrame) -> bool:
    """
    检查最近 1~2 根 K 线是否放巨量（>= 前 20 根均量 2.0 倍）但滞涨
    （实体涨幅 <= 1.0% 或收阴或长上影线 >= 40%）。
    """
    if df is None or len(df) < 22:
        return False

    n = len(df)
    for idx in range(n - 2, n):
        prior_window = df.iloc[idx - 20 : idx]
        if prior_window.empty:
            continue
        avg_vol = float(prior_window["Volume"].mean())
        if avg_vol <= 0:
            continue
        bar = df.iloc[idx]
        vol = float(bar["Volume"])
        if vol < config.ABSORPTION_VOL_MULT * avg_vol:
            continue

        hi = float(bar["High"])
        lo = float(bar["Low"])
        op = float(bar["Open"])
        cl = float(bar["Close"])
        body_gain_pct = (cl - op) / op * 100.0 if op > 0 else 0.0
        rng = hi - lo
        upper_wick_ratio = (hi - max(op, cl)) / rng if rng > 0 else 0.0

        if body_gain_pct <= config.ABSORPTION_MAX_BODY_PCT or upper_wick_ratio >= 0.40:
            return True
    return False


def analyze_orderflow(
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    depth_info: Dict[str, Any],
    depth_available: bool,
    fills_info: Dict[str, Any],
    fills_available: bool,
) -> OrderflowResult:
    """综合 15m/1H K线、±2% 深度与近 100 笔逐笔成交识别 Orderflow 特征。"""
    bid_usdt = float(depth_info.get("bid_usdt", 0.0))
    ask_usdt = float(depth_info.get("ask_usdt", 0.0))
    min_side_usdt = float(depth_info.get("min_side_usdt", 0.0))
    if "bid_ask_ratio" in depth_info:
        bid_ask_ratio = float(depth_info.get("bid_ask_ratio", 0.0))
    else:
        bid_ask_ratio = round(bid_usdt / ask_usdt, 2) if ask_usdt > 0 else 0.0
    ask_bid_ratio = (
        round(ask_usdt / bid_usdt, 2)
        if bid_usdt > 0
        else float(depth_info.get("ask_bid_ratio", 0.0))
    )

    taker_buy_pct = float(fills_info.get("taker_buy_pct", 50.0))
    net_delta_usdt = float(fills_info.get("net_delta_usdt", 0.0))
    fills_count = int(fills_info.get("count", 0))

    tags: List[str] = []
    score_delta = 0

    # 1. 流动性扫荡（Liquidity Sweep）
    liquidity_sweep = _check_liquidity_sweep(df_15m) or _check_liquidity_sweep(df_1h)
    if liquidity_sweep:
        tags.append("🎯 猎杀前高流动性")
        score_delta += config.SWEEP_SCORE_BONUS

    # 2. 高位被动吸收（Passive Absorption）
    vol_stalled = _check_volume_stall(df_15m) or _check_volume_stall(df_1h)
    passive_absorption = (
        vol_stalled
        and fills_available
        and taker_buy_pct >= config.ABSORPTION_TAKER_BUY_MIN_PCT
    )
    if passive_absorption:
        tags.append("🧱 高位被动吸收")
        score_delta += config.ABSORPTION_SCORE_BONUS

    # 3. 盘口墙压制与薄盘警示（统一以 bid_ask_ratio = 买盘/卖盘 判定方向）
    thin_depth = False
    thin_depth_warn = ""
    ask_wall_pressure = False
    bid_wall_support = False
    if depth_available:
        sell_wall_bid_ask_max = 1.0 / config.ASK_BID_WALL_RATIO
        if min_side_usdt < config.MIN_ONE_SIDE_DEPTH_USDT:
            thin_depth = True
            thin_depth_warn = "⚠️ 薄盘易滑点（建议仓位减半）"
            tags.append("⚠️ 薄盘易滑点")
            score_delta -= config.THIN_DEPTH_SCORE_PENALTY
        elif bid_usdt > 0 and ask_usdt > 0 and bid_ask_ratio <= sell_wall_bid_ask_max:
            # 卖盘厚度 >= 1.8x 买盘（即 买/卖 <= 0.56）：上方卖墙压制，给做空加分
            ask_wall_pressure = True
            tags.append("🛡️ 上方卖墙压制")
            score_delta += config.ASK_WALL_SCORE_BONUS
        elif bid_ask_ratio > config.BID_WALL_WARN_RATIO:
            # 买盘显著厚于卖盘（买/卖 > 1.3）：下方托单厚易轧空，绝不给做空加分，仅作风险提醒
            bid_wall_support = True
            tags.append("⚠️ 下方买墙偏厚")

    return OrderflowResult(
        bid_usdt=bid_usdt,
        ask_usdt=ask_usdt,
        min_side_usdt=min_side_usdt,
        bid_ask_ratio=bid_ask_ratio,
        ask_bid_ratio=ask_bid_ratio,
        depth_available=depth_available,
        taker_buy_pct=taker_buy_pct,
        net_delta_usdt=net_delta_usdt,
        fills_count=fills_count,
        fills_available=fills_available,
        liquidity_sweep=liquidity_sweep,
        passive_absorption=passive_absorption,
        ask_wall_pressure=ask_wall_pressure,
        bid_wall_support=bid_wall_support,
        thin_depth=thin_depth,
        thin_depth_warn=thin_depth_warn,
        score_delta=score_delta,
        tags=tags,
    )
