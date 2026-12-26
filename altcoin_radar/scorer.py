"""
V2.3 终极实战版打分与双层主动推送系统：
1. 核心红线一票否决：全网期指深度贴水 <= -1.5% / 资金费率 <= -0.8% / 现货爆量承接
2. 接地气盈亏比门槛：RR_TP1 >= 1.0 且 RR_TP2 >= 1.5 即合格（废除旧版死卡 1.5 的硬门槛）
3. 双层主动推送：
   - 🚨 S级可行动信号（push_tier="S_ACTION"）：总分 >= 70 + 已转弱 + 通过核心风控 + RR_TP1 >= 1.0 且 RR_TP2 >= 1.5
   - 👀 重点盯盘预警（push_tier="WATCH_ALERT"）：总分 >= 65 + 已出现破位/背离/吸收/扫荡特征，仅差单一非致命门槛
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import config


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


@dataclass
class SpotDivergenceResult:
    has_spot: bool
    spot_price: Optional[float]
    spot_usdt_vol: float
    vol_ratio: Optional[float]
    basis_pct: Optional[float]
    status: str                     # BUBBLE / BALANCED / SPOT_STRONG
    label: str
    veto: bool
    warn: str


@dataclass
class ScoreResult:
    total_score: int
    tier: str                       # S / A / IGNORE
    push_tier: str                  # S_ACTION / WATCH_ALERT / IGNORE
    hard_gates_passed: bool
    core_risk_vetoed: bool
    rr_qualified: bool
    hard_gate_failures: List[str] = field(default_factory=list)
    breakdown: Dict[str, int] = field(default_factory=dict)


def evaluate_spot_divergence(
    futures_price: float,
    futures_usdt_vol: float,
    spot_ticker: Optional[Dict[str, Any]],
) -> SpotDivergenceResult:
    """计算期现成交额比（Vol_Ratio）与期现基差（Basis_Pct）。"""
    if not spot_ticker:
        return SpotDivergenceResult(
            has_spot=False,
            spot_price=None,
            spot_usdt_vol=0.0,
            vol_ratio=None,
            basis_pct=None,
            status="BUBBLE",
            label="🟢 纯合约泡沫盘（无现货）",
            veto=False,
            warn="",
        )

    spot_price = _safe_float(spot_ticker.get("lastPr"))
    spot_usdt_vol = _safe_float(
        spot_ticker.get("usdtVolume") or spot_ticker.get("quoteVolume")
    )

    basis_pct: Optional[float] = None
    if spot_price > 0 and futures_price > 0:
        basis_pct = round((futures_price - spot_price) / spot_price * 100.0, 3)

    if spot_usdt_vol < config.SPOT_MIN_USDT_VOLUME:
        basis_str = f"，基差 {basis_pct:+.2f}%" if basis_pct is not None else ""
        return SpotDivergenceResult(
            has_spot=True,
            spot_price=spot_price if spot_price > 0 else None,
            spot_usdt_vol=spot_usdt_vol,
            vol_ratio=None,
            basis_pct=basis_pct,
            status="BUBBLE",
            label=f"🟢 纯合约泡沫盘（现货极薄 {spot_usdt_vol/1e4:.1f}万U{basis_str}）",
            veto=False,
            warn="",
        )

    vol_ratio = round(futures_usdt_vol / spot_usdt_vol, 2)
    basis_str = f"{basis_pct:+.2f}%" if basis_pct is not None else "N/A"

    if vol_ratio >= config.VOL_RATIO_BUBBLE:
        return SpotDivergenceResult(
            has_spot=True,
            spot_price=spot_price,
            spot_usdt_vol=spot_usdt_vol,
            vol_ratio=vol_ratio,
            basis_pct=basis_pct,
            status="BUBBLE",
            label=f"🟢 纯合约泡沫盘（期现比 {vol_ratio:.1f}x | 基差 {basis_str}）",
            veto=False,
            warn="",
        )

    if vol_ratio < config.VOL_RATIO_BALANCED_MIN and (
        basis_pct is not None and basis_pct > config.SPOT_STRONG_BASIS_PCT
    ):
        return SpotDivergenceResult(
            has_spot=True,
            spot_price=spot_price,
            spot_usdt_vol=spot_usdt_vol,
            vol_ratio=vol_ratio,
            basis_pct=basis_pct,
            status="SPOT_STRONG",
            label=f"🔴 现货爆量承接（期现比 {vol_ratio:.2f}x | 基差 {basis_str}）",
            veto=True,
            warn="🚨 现货强承接，谨防强庄二段逼空",
        )

    return SpotDivergenceResult(
        has_spot=True,
        spot_price=spot_price,
        spot_usdt_vol=spot_usdt_vol,
        vol_ratio=vol_ratio,
        basis_pct=basis_pct,
        status="BALANCED",
        label=f"🟡 期现均衡（期现比 {vol_ratio:.2f}x | 基差 {basis_str}）",
        veto=False,
        warn="",
    )


def evaluate_score(
    *,
    has_valid_entry: bool,
    weakening_confirmed: bool,
    near_breakdown: bool,
    has_reversal_feature: bool,
    has_secondary_high: bool,
    has_upper_wick: bool,
    rr_tp1: float,
    rr_tp2: float,
    funding_rate_pct: float,
    oi_stats: Dict[str, Any],
    spot_div: SpotDivergenceResult,
    btc_1h_pct: float,
    btc_4h_pct: float,
    index_basis_pct: Optional[float] = None,
    has_rsi_divergence: bool = False,
    high_oi_vol_ratio: bool = False,
    orderflow_score_delta: int = 0,
    oi_15m_surge_pct: float = 0.0,
    hourly_funding_pct: Optional[float] = None,
) -> ScoreResult:
    """
    执行 V2.3 终极实战版硬门槛校验、百分制打分（封顶 100）与双层推送分级。
    """
    failures: List[str] = []
    core_risk_vetoed = False

    # 核心一票否决风控
    if index_basis_pct is not None and index_basis_pct <= config.INDEX_DISCOUNT_VETO_PCT:
        core_risk_vetoed = True
        failures.append(
            f"全网期指深度贴水一票否决（{index_basis_pct:+.2f}% <= {config.INDEX_DISCOUNT_VETO_PCT}%）"
        )
    if funding_rate_pct <= config.FUNDING_HARD_BLOCK_PCT:
        core_risk_vetoed = True
        failures.append(
            f"资金费率触及硬门槛（{funding_rate_pct:+.4f}% <= {config.FUNDING_HARD_BLOCK_PCT}%）"
        )
    if hourly_funding_pct is not None and hourly_funding_pct <= config.HOURLY_FUNDING_VETO_PCT:
        core_risk_vetoed = True
        failures.append(
            f"小时等效负费率极端逼空（{hourly_funding_pct:+.3f}%/h <= {config.HOURLY_FUNDING_VETO_PCT}%/h）"
        )
    if spot_div.veto:
        core_risk_vetoed = True
        failures.append("触发🔴现货爆量承接一票否决")

    # V2.5 15m 持仓量突发回流校验（近 15 分钟 OI 突增 >= 5% 暂缓推空）
    oi_15m_blocked = oi_15m_surge_pct >= config.PRE_SHORT_OI_15M_SURGE_MAX_PCT
    if oi_15m_blocked:
        failures.append(
            f"近15m OI突增+{oi_15m_surge_pct:.1f}%>=5%暂缓推空"
        )

    # 结构转弱与盈亏比校验（V2.3 新门槛：RR_TP1 >= 1.0 且 RR_TP2 >= 1.5）
    if not weakening_confirmed:
        failures.append("未转弱(等待跌破1H/15m VWAP)")

    rr_qualified = (
        has_valid_entry
        and (rr_tp1 >= config.MIN_RR_TP1)
        and (rr_tp2 >= config.MIN_RR_TP2)
    )
    if not has_valid_entry:
        failures.append("加速逼空/深跌末端无有效上方挂空区")
    elif rr_tp1 < config.MIN_RR_TP1:
        failures.append(
            f"TP1盈亏比不足 {config.MIN_RR_TP1:.1f}（当前 1:{rr_tp1:.2f}）"
        )
    elif rr_tp2 < config.MIN_RR_TP2:
        failures.append(
            f"TP2盈亏比不足 {config.MIN_RR_TP2:.1f}（当前 1:{rr_tp2:.2f}）"
        )

    hard_gates_passed = (
        (not core_risk_vetoed)
        and (not oi_15m_blocked)
        and has_valid_entry
        and weakening_confirmed
        and rr_qualified
    )

    # 1) OI 衰减动能（最高 30 分）
    oi_drop = float(oi_stats.get("drop_pct", 0.0)) if oi_stats.get("initialized") else 0.0
    if oi_drop >= config.OI_DECAY_STRONG_PCT:
        oi_pts = 30
    elif oi_drop >= config.OI_DECAY_MIN_PCT:
        oi_pts = 20
    else:
        oi_pts = 5

    # 2) 结构质量（最高 25 分）
    if has_secondary_high and has_upper_wick:
        struct_pts = 25
    elif has_secondary_high or weakening_confirmed:
        struct_pts = 15
    else:
        struct_pts = 6

    # 3) 盈亏比优势（最高 20 分，适配 V2.3 的 1.0 / 1.5 新标准）
    if has_valid_entry and rr_tp1 >= 1.6 and rr_tp2 >= 2.2:
        rr_pts = 20
    elif rr_qualified:
        rr_pts = 15
    elif has_valid_entry and rr_tp1 >= config.WATCH_NEAR_RR_MIN:
        rr_pts = 8
    else:
        rr_pts = 0

    # 4) 期现背离加分（最高 15 分）
    if spot_div.status == "BUBBLE":
        spot_pts = 15
    elif spot_div.status == "BALANCED":
        spot_pts = 8
    else:
        spot_pts = 0

    # 5) 大盘顺风环境（最高 10 分）
    btc_max_up = max(btc_1h_pct, btc_4h_pct)
    if btc_1h_pct < 0.5 and btc_4h_pct < 0.5:
        btc_pts = 10
    elif btc_max_up < config.BTC_1H_PUMP_PCT:
        btc_pts = 5
    else:
        btc_pts = 0

    # 6) 进阶量价 + Orderflow 附加项（封顶 100）
    addon_pts = 0
    if has_rsi_divergence:
        addon_pts += config.RSI_DIV_SCORE_BONUS
    if high_oi_vol_ratio:
        addon_pts += config.OI_VOL_SCORE_BONUS
    if (
        hourly_funding_pct is not None
        and hourly_funding_pct <= config.HOURLY_FUNDING_WARN_PCT
    ):
        addon_pts -= config.HOURLY_FUNDING_WARN_PENALTY
    addon_pts += int(orderflow_score_delta)

    raw_total = oi_pts + struct_pts + rr_pts + spot_pts + btc_pts + addon_pts
    total_score = min(100, max(0, raw_total))

    breakdown = {
        "OI": oi_pts,
        "结构": struct_pts,
        "RR": rr_pts,
        "期现": spot_pts,
        "大盘": btc_pts,
        "附加": addon_pts,
    }

    # V2.5 极简双窗口分级：私人频道仅推送真正的 🚨 S级可行动信号
    if hard_gates_passed and total_score >= config.S_TIER_SCORE:
        tier = "S"
        push_tier = "S_ACTION"
    else:
        tier = "A" if (not core_risk_vetoed and total_score >= config.WATCH_TIER_SCORE) else "IGNORE"
        push_tier = "IGNORE"

    return ScoreResult(
        total_score=total_score,
        tier=tier,
        push_tier=push_tier,
        hard_gates_passed=hard_gates_passed,
        core_risk_vetoed=core_risk_vetoed,
        rr_qualified=rr_qualified,
        hard_gate_failures=failures,
        breakdown=breakdown,
    )
