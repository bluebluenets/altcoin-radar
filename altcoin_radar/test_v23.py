"""
V2.3 终极实战版实盘验收自检脚本（严禁模拟数据替代实盘）：
验证：
1. 卡片已明文显示 分批挂空 / 标记价止损 / 止盈目标: TP1 / 参考仓位
2. 铁律防倒挂：所有生成挂空区的标的严格满足 entry_low >= current_price * 1.003 > current_price
3. 盈亏比新门槛已生效为 RR_TP1 >= 1.0 且 RR_TP2 >= 1.5（废除旧版 1.5 硬卡 TP1）
4. 双拼图生成无报错且 Caption <= 1024 字符
"""

from __future__ import annotations

import config
from bitget_client import BitgetPublicClient
from chart_gen import generate_dual_chart
from notifier import TelegramNotifier
from scorer import evaluate_score, evaluate_spot_divergence
from storage import RadarStorage
from strategy import AltcoinRadarStrategy


def verify_v23_rr_threshold() -> None:
    """断言验证：RR_TP1=1.15 / RR_TP2=1.60 在 V2.3 下合格且可达 S_ACTION，旧版 1.5 门槛已废除。"""
    assert config.MIN_RR_TP1 == 1.0 and config.MIN_RR_TP2 == 1.5
    spot_div = evaluate_spot_divergence(1.0, 15_000_000.0, None)
    sr = evaluate_score(
        has_valid_entry=True,
        weakening_confirmed=True,
        near_breakdown=False,
        has_reversal_feature=True,
        has_secondary_high=True,
        has_upper_wick=True,
        rr_tp1=1.15,
        rr_tp2=1.60,
        funding_rate_pct=-0.02,
        oi_stats={"initialized": True, "drop_pct": 5.5},
        spot_div=spot_div,
        btc_1h_pct=0.0,
        btc_4h_pct=0.0,
        index_basis_pct=0.05,
        has_rsi_divergence=False,
        high_oi_vol_ratio=False,
        orderflow_score_delta=0,
    )
    assert sr.rr_qualified, f"Expected RR 1.15/1.60 to pass V2.3 gate, failures={sr.hard_gate_failures}"
    assert sr.push_tier == "S_ACTION", f"Expected S_ACTION, got {sr.push_tier} (score={sr.total_score})"
    print(
        f"[CHECK 3 OK] 新盈亏比门槛已生效：MIN_RR_TP1={config.MIN_RR_TP1}, MIN_RR_TP2={config.MIN_RR_TP2} "
        f"(测试 1:1.15 / 1:1.60 -> qualified={sr.rr_qualified}, push_tier={sr.push_tier}, score={sr.total_score})"
    )


def main() -> int:
    verify_v23_rr_threshold()

    client = BitgetPublicClient(proxy_url=config.PROXY_URL)
    with RadarStorage(db_path=config.DB_PATH) as storage:
        strat = AltcoinRadarStrategy(client, storage)

        # 1. 实盘验收 HOMEUSDT
        print("\n" + "=" * 72)
        print("【实盘验收 1】/check HOMEUSDT（V2.3 透明化作战卡）")
        print("=" * 72)
        home_sig = strat.analyze_demo("HOMEUSDT", mode="CHECK")
        home_cap = TelegramNotifier.format_caption(home_sig)
        home_img = generate_dual_chart(home_sig)

        assert len(home_cap) <= 1024, f"HOMEUSDT caption 超长: {len(home_cap)}"
        for required_token in ("分批挂空:", "标记价止损:", "止盈目标: TP1", "参考仓位:"):
            assert required_token in home_cap, f"HOMEUSDT 卡片缺少字段: {required_token}"
        if home_sig.has_valid_entry:
            assert home_sig.entry_low >= home_sig.price * config.ENTRY_MIN_BUFFER_RATIO - 1e-12
            assert home_sig.entry_low > home_sig.price
            assert home_sig.entry_high > home_sig.entry_low

        print(home_cap)
        print(
            f"\n[HOMEUSDT 校验通过] has_valid_entry={home_sig.has_valid_entry} | "
            f"price={home_sig.price} | entry_low={home_sig.entry_low:.6f} | entry_high={home_sig.entry_high:.6f} | "
            f"SL={home_sig.sl:.6f} | TP1={home_sig.tp1:.6f} | TP2={home_sig.tp2:.6f} | "
            f"RR={home_sig.rr_tp1}/{home_sig.rr_tp2} | risk_u={home_sig.risk_usdt}U | "
            f"CaptionLen={len(home_cap)}/1024 | ChartPNG={len(home_img)/1024:.1f}KB"
        )

        # 2. 实盘验收 /top
        print("\n" + "=" * 72)
        print("【实盘验收 2】/top 实时 Top 3 实战作战卡")
        print("=" * 72)
        fetch_time_bj, btc_status, top_signals = strat.get_live_top(limit=3)
        top_text = TelegramNotifier.format_live_top(fetch_time_bj, btc_status.label, top_signals)
        print(top_text)

        for s in top_signals:
            card = TelegramNotifier.format_signal_card(s, index=1)
            for required_token in ("分批挂空:", "标记价止损:", "止盈目标: TP1", "参考仓位:"):
                assert required_token in card, f"{s.symbol} 卡片缺少字段: {required_token}"
            if s.has_valid_entry:
                assert s.entry_low >= s.price * config.ENTRY_MIN_BUFFER_RATIO - 1e-12, (
                    f"{s.symbol} 发生倒挂! entry_low={s.entry_low}, price={s.price}"
                )
                assert s.entry_low > s.price
                assert s.entry_high > s.entry_low
            # 确认任何提示文案中绝不再出现旧版 1.5 的 TP1 硬卡字样
            assert "TP1盈亏比不足 1.5" not in card and "盈亏比不足 1.5" not in card

        print(f"\n[ALL V2.3 SELF-TESTS PASSED] 共校验 /top {len(top_signals)} 个实盘标的，零倒挂、全明文、新 1.0/1.5 门槛生效！")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
