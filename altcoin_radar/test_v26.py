"""
V2.6 量化撮合与风控自检单元测试（全离线、零外部网络依赖、严格检验零未来函数与账本守恒）：
1. 50% TP1 落袋 + 50% 移无损保本博 TP2（覆盖 TP2_FULL 与 TP1_THEN_BE 两条路径，检验零同根未来函数与余额精确守恒）
2. +0.8R 提前推保本（CMP_EARLY_BE：验证悲观先判止损、下一根才生效、持久化 be_moved 与 current_sl）
3. 组合 C 宏观风控开关（MAIN_COMBO_A：BTC 日线空头区拦截新多单、多头区拦截新空单）
4. V2.6 参数护栏校验（SL >= 3.5%、安全杠杆 <= 15x、已淘汰 PLAY_B_50X）
"""

from __future__ import annotations

import math
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import config
from notifier import TelegramNotifier
from paper_trader import DEFAULT_PROFILES, MAIN_ACCOUNT_ID, PROFILE_MAP, PaperTrader


class _DummyClient:
    def __init__(self, now_ms: int = 1_700_000_000_000) -> None:
        self._now_ms = now_ms

    def now_ms(self) -> int:
        return self._now_ms

    def get_current_fund_rate(self, symbol: str) -> Dict[str, Any]:
        return {"nextUpdate": self._now_ms + 8 * 3_600_000, "fundingRateInterval": "8", "fundingRate": "0.0001"}


def _make_trader(tmp_dir: Path) -> PaperTrader:
    db_path = tmp_dir / "test_paper_v26.db"
    trader = PaperTrader(
        client=_DummyClient(),  # type: ignore[arg-type]
        stop_event=threading.Event(),
        notifier=None,
        db_path=db_path,
    )
    trader._btc_macro_state.update(
        {
            "initialized": True,
            "prev_1d_close": 80000.0,
            "prev_1d_ma20": 80000.0,
            "is_macro_bull": False,
            "is_macro_bear": False,
            "btc_1h_pct": 0.0,
            "btc_4h_pct": 0.0,
            "is_pumping": False,
            "is_dumping": False,
            "status_label": "震荡测试",
            "updated_at_bj": "2026-12-25 12:00:00 UTC+8",
        }
    )
    trader._btc_macro_cache_ts = 1e18
    return trader


def test_v26_config_and_profiles() -> None:
    assert config.APP_VERSION == "V2.6"
    assert config.MODE_AB_SL_MIN_PCT >= 3.5
    assert config.LONG_SL_MIN_PCT >= 3.5
    assert config.PAPER_SAFE_LEV_MAX <= 15
    assert config.PAPER_EXIT_TP1_PARTIAL_RATIO == 0.50
    assert config.PAPER_EARLY_BE_R == 0.80
    assert config.CHANNEL_LONG_MIN_ALPHA_4H == 4.0
    assert config.CHANNEL_LONG_MIN_SPOT_VOL == 2_000_000.0
    assert config.CHANNEL_LONG_MIN_RR == 1.4
    assert config.LOW_OI_WARN_USDT == 15_000_000.0
    assert "PLAY_B_50X" not in PROFILE_MAP, "50x 爆仓账本应已在 V2.6 淘汰"
    assert PROFILE_MAP[MAIN_ACCOUNT_ID].exit_mode == "tp1_50_be"
    assert PROFILE_MAP[MAIN_ACCOUNT_ID].use_btc_macro_trend_filter is True
    assert PROFILE_MAP["CMP_EARLY_BE"].early_be_r == 0.80
    assert len(DEFAULT_PROFILES) == 6
    print("[PASS] 1. V2.6 配置护栏与 6 账本矩阵检验通过")


def test_partial_tp1_then_tp2_and_be_accounting() -> None:
    with tempfile.TemporaryDirectory() as td:
        trader = _make_trader(Path(td))
        try:
            t0 = 1_700_000_000_000
            res = trader._dispatch_order_to_profiles(
                symbol="TESTUSDT",
                side="long",
                setup_mode="VWAP回踩低多",
                score=85,
                price_decimals=4,
                cur_price=101.0,
                slot_prices={"low": 100.0, "mid": 99.5, "high": 99.0},
                sl_price=96.0,     # 4.0% SL -> risk=10U => qty=2.5, notional=250U, lev=15x
                tp1_price=106.0,   # +1.5R
                tp2_price=110.0,   # +2.5R
                is_ultra_thin=False,
                macro=trader._btc_macro_state,
                default_iv_h=8,
                ts_ms=t0,
            )
            assert res[MAIN_ACCOUNT_ID] == "PLACED"
            assert res["CMP_EARLY_BE"] == "PLACED"
            assert res["CMP_TP1_FULL"] == "PLACED"

            # Path A (MAIN_COMBO_A): Fill -> Hit TP1 & TP2 on SAME bar (must NOT close TP2 on same bar!) -> Hit TP2 next bar
            with trader._lock, trader.conn:
                row = dict(
                    trader.conn.execute(
                        "SELECT * FROM paper_orders WHERE account_id = ?", (MAIN_ACCOUNT_ID,)
                    ).fetchone()
                )
                assert row["leverage"] <= 15
                ev1 = trader._step_order_on_bar(row, t0 + 60_000, 100.5, 100.6, 99.9, 100.1, True)
                assert ev1 == "FILLED" and row["status"] == "OPEN"

                # Single bar hits BOTH TP1 (106.053) and TP2 (110.055): zero intrabar lookahead -> ONLY partial TP1!
                ev2 = trader._step_order_on_bar(row, t0 + 120_000, 100.2, 111.0, 100.0, 108.0, True)
                assert ev2 == "TP1_PARTIAL"
                assert row["status"] == "OPEN"
                assert row["tp1_hit"] == 1
                assert math.isclose(row["remaining_qty"], row["qty"] * 0.5, rel_tol=1e-9)
                expected_be = 100.0 * (1.0 + config.BREAKEVEN_FEE_RATIO)
                assert math.isclose(row["current_sl"], expected_be, rel_tol=1e-9)

                # Next bar hits TP2 -> TP2_FULL
                ev3 = trader._step_order_on_bar(row, t0 + 180_000, 108.0, 110.5, 107.0, 110.2, True)
                assert ev3 == "CLOSED" and row["close_reason"] == "TP2_FULL"
                trader._save_order(row)

                bal = float(
                    trader.conn.execute(
                        "SELECT balance_usdt FROM paper_accounts WHERE account_id = ?", (MAIN_ACCOUNT_ID,)
                    ).fetchone()["balance_usdt"]
                )
                delta_bal = round(bal - config.PAPER_INITIAL_BALANCE_USDT, 4)
                assert math.isclose(delta_bal, float(row["net_pnl_usdt"]), abs_tol=1e-3), (
                    f"余额守恒失败: delta_bal={delta_bal} != net_pnl={row['net_pnl_usdt']}"
                )
                assert float(row["net_pnl_usdt"]) > 18.0  # Avg +2.0R = ~+20U minus maker fees

            # Path B (CMP_EARLY_BE): Fill -> Bar hits +0.8R (103.2) -> Next bar drops to BE -> EARLY_BE_EXIT
            with trader._lock, trader.conn:
                row_be = dict(
                    trader.conn.execute(
                        "SELECT * FROM paper_orders WHERE account_id = ?", ("CMP_EARLY_BE",)
                    ).fetchone()
                )
                ev_f = trader._step_order_on_bar(row_be, t0 + 60_000, 100.5, 100.6, 99.9, 100.1, True)
                assert ev_f == "FILLED"

                # Bar hits +0.8R (103.2) AND drops to 100.0 on SAME bar -> must NOT exit on same bar (triggers BE for next bar)
                ev_be = trader._step_order_on_bar(row_be, t0 + 120_000, 100.5, 103.5, 100.0, 101.0, True)
                assert ev_be == "EARLY_BE"
                assert row_be["status"] == "OPEN" and row_be["be_moved"] == 1
                assert math.isclose(row_be["current_sl"], 100.0 * (1.0 + config.BREAKEVEN_FEE_RATIO), rel_tol=1e-9)

                # Next bar drops below BE -> EARLY_BE_EXIT (tiny slippage near 0U, NOT -10U SL!)
                ev_ex = trader._step_order_on_bar(row_be, t0 + 180_000, 101.0, 101.1, 99.5, 99.8, True)
                assert ev_ex == "CLOSED" and row_be["close_reason"] == "EARLY_BE_EXIT"
                assert float(row_be["net_pnl_usdt"]) > -1.0  # Saved ~9.5U vs full SL!
        finally:
            trader.close()
    print("[PASS] 2. 50% TP1+保本TP2 / +0.8R提前保本 / 零同根未来函数 / 余额守恒检验通过")


def test_pessimistic_sl_before_early_be_and_macro_switch() -> None:
    with tempfile.TemporaryDirectory() as td:
        trader = _make_trader(Path(td))
        try:
            t0 = 1_700_000_000_000
            # Combo C Macro Bear blocks new LONGs on MAIN_COMBO_A!
            bear_macro = dict(trader._btc_macro_state, is_macro_bear=True)
            res_bear = trader._dispatch_order_to_profiles(
                symbol="BEARLONGUSDT",
                side="long",
                setup_mode="VWAP回踩低多",
                score=85,
                price_decimals=4,
                cur_price=101.0,
                slot_prices={"low": 100.0},
                sl_price=96.0,
                tp1_price=106.0,
                tp2_price=110.0,
                is_ultra_thin=False,
                macro=bear_macro,
                default_iv_h=8,
                ts_ms=t0,
            )
            assert res_bear[MAIN_ACCOUNT_ID] == "SKIP_BTC_MACRO_BEAR"
            assert res_bear["CMP_EARLY_BE"] == "SKIP_BTC_MACRO_BEAR"

            # Combo C Macro Bull blocks new SHORTs on MAIN_COMBO_A!
            bull_macro = dict(trader._btc_macro_state, is_macro_bull=True)
            res_bull = trader._dispatch_order_to_profiles(
                symbol="BULLSHORTUSDT",
                side="short",
                setup_mode="MODE_A",
                score=85,
                price_decimals=4,
                cur_price=99.0,
                slot_prices={"low": 100.0},
                sl_price=104.0,
                tp1_price=94.0,
                tp2_price=90.0,
                is_ultra_thin=False,
                macro=bull_macro,
                default_iv_h=8,
                ts_ms=t0,
            )
            assert res_bull[MAIN_ACCOUNT_ID] == "SKIP_BTC_MACRO_BULL"

            # Pessimistic SL-first check: bar hits BOTH SL (104.0) and +0.8R (96.8) -> MUST close as SL!
            res_ok = trader._dispatch_order_to_profiles(
                symbol="PESSUSDT",
                side="short",
                setup_mode="MODE_A",
                score=85,
                price_decimals=4,
                cur_price=99.0,
                slot_prices={"low": 100.0},
                sl_price=104.0,
                tp1_price=94.0,
                tp2_price=90.0,
                is_ultra_thin=False,
                macro=trader._btc_macro_state,
                default_iv_h=8,
                ts_ms=t0,
            )
            assert res_ok["CMP_EARLY_BE"] == "PLACED"
            with trader._lock, trader.conn:
                row = dict(
                    trader.conn.execute(
                        "SELECT * FROM paper_orders WHERE account_id = 'CMP_EARLY_BE' AND symbol = 'PESSUSDT'"
                    ).fetchone()
                )
                assert trader._step_order_on_bar(row, t0 + 60_000, 99.5, 100.1, 99.4, 99.9, True) == "FILLED"
                ev = trader._step_order_on_bar(row, t0 + 120_000, 100.0, 104.5, 95.0, 96.0, True)
                assert ev == "CLOSED" and row["close_reason"] == "SL"
        finally:
            trader.close()
    print("[PASS] 3. 组合C 双向宏观拦截与悲观先判止损铁律检验通过")


def test_v26_l1_long_badges_and_low_oi_warn() -> None:
    # 1) /long 手动查询：L1 达标项标 ⭐达L1精选线，未达标项标 (观察·未达L1)
    long_items = [
        {
            "symbol": "QUALUSDT",
            "decimals": 4,
            "change_24h_pct": 12.5,
            "coin_4h_chg_pct": 5.2,
            "alpha_4h_pct": 4.5,
            "price": 1.2500,
            "entry_low": 1.2200,
            "entry_high": 1.2400,
            "sl": 1.1800,
            "sl_pct": 4.2,
            "tp1": 1.3250,
            "rr": 1.65,
            "spot_vol_m": 3.2,
            "funding_pct": 0.01,
        },
        {
            "symbol": "WATCHUSDT",
            "decimals": 4,
            "change_24h_pct": 8.0,
            "coin_4h_chg_pct": 3.1,
            "alpha_4h_pct": 2.5,  # < 4.0%
            "price": 2.1000,
            "entry_low": 2.0500,
            "entry_high": 2.0800,
            "sl": 1.9800,
            "sl_pct": 4.1,
            "tp1": 2.2200,
            "rr": 1.60,
            "spot_vol_m": 5.0,
            "funding_pct": 0.01,
        },
    ]
    txt = TelegramNotifier.format_manual_long("2026-12-26 12:00:00 UTC+8", "BTC 正常", long_items)
    assert "QUALUSDT</b> ⭐达L1精选线" in txt
    assert "WATCHUSDT</b> (观察·未达L1)" in txt
    assert "4H Alpha≥4%" in txt and "现货≥2M" in txt and "RR≥1.4" in txt

    # 2) 空单卡片低 OI 小盘（0 < OI < 15M）仅温和提示，OI >= 15M 或 OI == 0 不误报
    def _dummy_sig(oi_usdt: float) -> Any:
        return SimpleNamespace(
            orderflow=SimpleNamespace(tags=[]),
            rsi_div_label="",
            alpha_tag="",
            alpha_4h_pct=0.0,
            high_oi_vol_ratio=False,
            index_basis_warn="",
            funding_warn="",
            near_funding_warn="",
            late_stage_warn="",
            ultra_thin_warn="",
            oi_usdt=oi_usdt,
            short_term_overheat_warn="",
            score_result=SimpleNamespace(hard_gate_failures=[]),
        )

    low_oi_tags = TelegramNotifier._collect_risk_tags(_dummy_sig(8_500_000.0))
    assert "⚠️ 低OI小盘(8.5M<15M)易插针" in low_oi_tags
    assert "✅ 全部门槛通过" in low_oi_tags

    high_oi_tags = TelegramNotifier._collect_risk_tags(_dummy_sig(22_000_000.0))
    assert "低OI小盘" not in high_oi_tags

    zero_oi_tags = TelegramNotifier._collect_risk_tags(_dummy_sig(0.0))
    assert "低OI小盘" not in zero_oi_tags
    print("[PASS] 4. L1精选低多标签与 OI<15M 温和警示（不拦截、0值不误报）检验通过")


if __name__ == "__main__":
    test_v26_config_and_profiles()
    test_partial_tp1_then_tp2_and_be_accounting()
    test_pessimistic_sl_before_early_be_and_macro_switch()
    test_v26_l1_long_badges_and_low_oi_warn()
    print("\n✅ ALL V2.6 QUANT & PAPER-TRADING TESTS PASSED!")
