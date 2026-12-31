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

import numpy as np
import pandas as pd

import config
from major_fib import detect_major_fib_on_df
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
    assert PROFILE_MAP["MAJOR_FIB_BTCETH"].major_only is True
    assert len(DEFAULT_PROFILES) == 7
    print("[PASS] 1. V2.6 配置护栏与 7 账本矩阵（含主流币独立账本）检验通过")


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

    elite_sig = _dummy_sig(25_000_000.0)
    elite_sig.is_elite_resonance = True
    elite_tags = TelegramNotifier._collect_risk_tags(elite_sig)
    assert "⭐ 精选共振(IFVG+VEGAS+OI≥15M)" in elite_tags
    print("[PASS] 4. L1精选低多标签、OI<15M温和警示与精选共振标签检验通过")


def test_major_fib_detection_and_isolation() -> None:
    # 1) 构造严格已收盘 4H K 线：前波段 0%=1000, 100%=1100 (rng=100)，回撤到 1050 (>=0.382)
    #    倒数第 2 根刺穿 1.113 (1111.3) 达 1118 (<=1.272=1127.2)，最后 1 根收回 1105 (<1111.3)
    n = 60
    idx = pd.date_range("2026-12-01", periods=n, freq="4h", tz="UTC")
    op = np.full(n, 1040.0)
    hi = np.full(n, 1045.0)
    lo = np.full(n, 1035.0)
    cl = np.full(n, 1040.0)
    lo[15], hi[15] = 1000.0, 1010.0  # 0% swing low
    hi[30], lo[30] = 1100.0, 1090.0  # 100% swing high
    lo[42], hi[42] = 1045.0, 1055.0  # pullback >= 0.382 * 100
    hi[-2], cl[-2] = 1118.0, 1112.0  # spike into 1.113~1.272
    hi[-1], lo[-1], cl[-1] = 1110.0, 1100.0, 1105.0  # snapback < 1111.3
    df_short = pd.DataFrame({"Open": op, "High": hi, "Low": lo, "Close": cl, "Volume": np.ones(n) * 100}, index=idx)

    sig_s = detect_major_fib_on_df("ETHUSDT", "4H", df_short, current_price=1104.0, price_decimals=2)
    assert sig_s is not None and sig_s.side == "short"
    assert sig_s.zone_label == "1.113~1.272"
    assert sig_s.entry_price > 1104.0  # 严格防挂单倒挂
    assert sig_s.sl > sig_s.entry_price and sig_s.tp1 < sig_s.entry_price and sig_s.tp2 < sig_s.tp1
    card_s = TelegramNotifier.format_major_fib_card(sig_s, btc_label="BTC 正常")
    assert "主流币 Fib 反转｜ETHUSDT" in card_s and "<code>1.113~1.272</code>" in card_s

    # 2) 镜像多头假跌破反转（0%=1100, 100%=1000，反弹 >=0.382，刺穿 988.7 收回 995）
    op2 = np.full(n, 1060.0)
    hi2 = np.full(n, 1065.0)
    lo2 = np.full(n, 1055.0)
    cl2 = np.full(n, 1060.0)
    hi2[15], lo2[15] = 1100.0, 1090.0  # 0% swing high
    lo2[30], hi2[30] = 1000.0, 1010.0  # 100% swing low
    hi2[42], lo2[42] = 1055.0, 1045.0  # bounce >= 0.382 * 100
    lo2[-2], cl2[-2] = 982.0, 988.0    # spike down into 1.113~1.272
    lo2[-1], hi2[-1], cl2[-1] = 990.0, 1000.0, 995.0  # snapback > 988.7
    df_long = pd.DataFrame({"Open": op2, "High": hi2, "Low": lo2, "Close": cl2, "Volume": np.ones(n) * 100}, index=idx)

    sig_l = detect_major_fib_on_df("BTCUSDT", "4H", df_long, current_price=996.0, price_decimals=1)
    assert sig_l is not None and sig_l.side == "long"
    assert sig_l.entry_price < 996.0  # 严格防挂单倒挂
    assert sig_l.sl < sig_l.entry_price and sig_l.tp1 > sig_l.entry_price and sig_l.tp2 > sig_l.tp1

    # 3) 验证 MAJOR_FIB_BTCETH 与山寨主账本严格隔离
    with tempfile.TemporaryDirectory() as td:
        trader = _make_trader(Path(td))
        try:
            res_m = trader.on_major_fib_signal(sig_s, now_ms=1_700_000_000_000)
            assert res_m == {"MAJOR_FIB_BTCETH": "PLACED"}, f"主流币信号不应串入山寨账本: {res_m}"

            res_a = trader._dispatch_order_to_profiles(
                symbol="TESTALTUSDT",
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
                ts_ms=1_700_000_000_000,
            )
            assert "MAJOR_FIB_BTCETH" not in res_a, "山寨信号不应串入主流币账本"
            assert res_a[MAIN_ACCOUNT_ID] == "PLACED"
        finally:
            trader.close()
    print("[PASS] 5. 主流币 Fib 1.113–1.618 双向识别、防倒挂卡片与独立账本隔离检验通过")


def test_elite_short_macro_bypass_and_long_stats_tracking() -> None:
    from storage import RadarStorage
    from tracker import SignalTracker

    # 1) 精选共振空单穿透 BTC 日线多头区，但仍受 5m 急刹车与 BTC 急拉硬拦截
    with tempfile.TemporaryDirectory() as td:
        trader = _make_trader(Path(td))
        try:
            t0 = 1_700_000_000_000
            bull_macro = dict(trader._btc_macro_state, is_macro_bull=True, is_pumping=False)
            res_norm = trader._dispatch_order_to_profiles(
                symbol="NORMUSDT",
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
                bypass_macro_bull=False,
            )
            assert res_norm[MAIN_ACCOUNT_ID] == "SKIP_BTC_MACRO_BULL"

            res_elite = trader._dispatch_order_to_profiles(
                symbol="ELITEUSDT",
                side="short",
                setup_mode="MODE_A",
                score=90,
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
                bypass_macro_bull=True,
            )
            assert res_elite[MAIN_ACCOUNT_ID] == "PLACED"

            res_brake = trader._dispatch_order_to_profiles(
                symbol="BRAKEUSDT",
                side="short",
                setup_mode="MODE_A",
                score=90,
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
                v_rebound_brake=True,
                bypass_macro_bull=True,
            )
            assert res_brake[MAIN_ACCOUNT_ID] == "SKIP_5M_V_BRAKE"

            pump_macro = dict(bull_macro, is_pumping=True)
            res_pump = trader._dispatch_order_to_profiles(
                symbol="PUMPUSDT",
                side="short",
                setup_mode="MODE_A",
                score=90,
                price_decimals=4,
                cur_price=99.0,
                slot_prices={"low": 100.0},
                sl_price=104.0,
                tp1_price=94.0,
                tp2_price=90.0,
                is_ultra_thin=False,
                macro=pump_macro,
                default_iv_h=8,
                ts_ms=t0,
                bypass_macro_bull=True,
            )
            assert res_pump[MAIN_ACCOUNT_ID] == "SKIP_BTC_PUMP"
        finally:
            trader.close()

    # 2) storage side 隔离 + tracker 双向 1m/5m 核验 + build_stats_report 多空拆分
    class _FakeCandleClient:
        def __init__(self, now_s: int, bars_map: Dict[str, pd.DataFrame]) -> None:
            self._now_s = now_s
            self._bars_map = bars_map

        def now_ts(self) -> int:
            return self._now_s

        def get_candles(self, symbol: str, granularity: str = "1m", limit: int = 200) -> pd.DataFrame:
            return self._bars_map[symbol]

    base_ts = 1_700_000_000
    t_idx = pd.to_datetime([base_ts + 60, base_ts + 120, base_ts + 180], unit="s", utc=True)
    bars_map = {
        # 多单 WIN_TP1: 先回踩接满两批 (99.0<=99.0), 下一根冲破 TP1 (106.5>=106.0)
        "LWINUSDT": pd.DataFrame(
            {"Open": [100.5, 99.5, 103.0], "High": [100.6, 106.5, 107.0], "Low": [98.9, 99.2, 102.0], "Close": [99.4, 106.2, 106.5], "Volume": [100.0, 100.0, 100.0]},
            index=t_idx,
        ),
        # 多单 LOSS_SL (悲观先判止损): 先接第一批 (99.8<=100.0), 下一根同时打 SL (95.5<=96.0) 和 TP1 (107.0>=106.0) -> 必判 SL
        "LLOSSUSDT": pd.DataFrame(
            {"Open": [100.5, 99.9, 97.0], "High": [100.6, 107.0, 98.0], "Low": [99.8, 95.5, 96.5], "Close": [99.9, 105.0, 97.5], "Volume": [100.0, 100.0, 100.0]},
            index=t_idx,
        ),
        # 多单 INVALIDATED: 未成交前直接拉过 TP1 (106.5>=106.0 且 low 100.5>100.0)
        "LINVUSDT": pd.DataFrame(
            {"Open": [101.0, 103.0, 105.0], "High": [106.5, 107.0, 106.0], "Low": [100.5, 102.5, 104.0], "Close": [106.0, 106.5, 105.0], "Volume": [100.0, 100.0, 100.0]},
            index=t_idx,
        ),
    }

    with tempfile.TemporaryDirectory() as td:
        st = RadarStorage(Path(td) / "test_radar_v26.db")
        try:
            st.create_signal_record("LWINUSDT", 80, 99.0, 100.0, 99.5, 95.5, 106.0, 109.0, 1.62, created_at=base_ts, setup_mode="VWAP_L1_LONG", side="long")
            st.create_signal_record("LLOSSUSDT", 80, 99.0, 100.0, 99.5, 96.0, 106.0, 109.0, 1.86, created_at=base_ts, setup_mode="VWAP_L1_LONG", side="long")
            st.create_signal_record("LINVUSDT", 80, 99.0, 100.0, 99.5, 96.0, 106.0, 109.0, 1.86, created_at=base_ts, setup_mode="VWAP_L1_LONG", side="long")
            st.create_signal_record("SHRTUSDT", 85, 100.0, 101.0, 100.5, 105.0, 94.0, 90.0, 1.44, created_at=base_ts, setup_mode="MODE_A", side="short")

            # side='short' 不得误匹配同币种 'long'
            assert st.get_recent_signal_for_symbol("LWINUSDT", now_ts=base_ts + 60, side="short") is None
            assert st.get_recent_signal_for_symbol("SHRTUSDT", now_ts=base_ts + 60, side="short") is not None

            tracker = SignalTracker(_FakeCandleClient(base_ts + 300, bars_map), st)  # type: ignore[arg-type]
            # 仅核验 3 笔多单（跳过空单以免查空字典）
            with st._lock:
                st.conn.execute("UPDATE signal_records SET status = 'WIN_TP1', pnl_r = 1.40, filled_at = ? WHERE symbol = 'SHRTUSDT'", (base_ts + 60,))
                st.conn.commit()
            updated = tracker.verify_open_signals(now_ts=base_ts + 300)
            assert updated == 3

            recs = {r["symbol"]: r for r in st.get_signal_records()}
            assert recs["LWINUSDT"]["status"] == "WIN_TP1" and float(recs["LWINUSDT"]["pnl_r"]) > 1.5
            assert recs["LLOSSUSDT"]["status"] == "LOSS_SL" and float(recs["LLOSSUSDT"]["pnl_r"]) < -1.0
            assert recs["LINVUSDT"]["status"] == "INVALIDATED" and float(recs["LINVUSDT"]["pnl_r"]) == 0.0

            report = tracker.build_stats_report()
            assert "多空拆分" in report
            assert "🟢[多]" in report and "🔴[空]" in report
            assert "推送信号" in report
        finally:
            st.close()
    print("[PASS] 6. 精选共振空单穿透宏观多头区 + /stats L1低多双向精准核验与多空拆分检验通过")


if __name__ == "__main__":
    test_v26_config_and_profiles()
    test_partial_tp1_then_tp2_and_be_accounting()
    test_pessimistic_sl_before_early_be_and_macro_switch()
    test_v26_l1_long_badges_and_low_oi_warn()
    test_major_fib_detection_and_isolation()
    test_elite_short_macro_bypass_and_long_stats_tracking()
    print("\n✅ ALL V2.6 QUANT & PAPER-TRADING TESTS PASSED!")
