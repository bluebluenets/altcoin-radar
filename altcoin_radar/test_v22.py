"""
V2.2 实测自检脚本（严禁使用模拟数据替代实盘验收）：
1. 单元测试：RSI(14) 顶背离、Orderflow 扫荡/被动吸收/卖墙判定
2. 实盘测试：对 Bitget 真实标的 HOMEUSDT / FRAXUSDT 打印 merge-depth 深度、fills 主动买盘占比、
   RSI(14) 顶背离、1H RVOL、OI/成交额比、全网期指价差与 1H ATR(14) 动态止损
3. 实盘测试：纯手动 /long 强势低吸扫描
"""

from __future__ import annotations

import pandas as pd

import config
from bitget_client import BitgetPublicClient
from notifier import TelegramNotifier
from orderflow import analyze_orderflow
from storage import RadarStorage
from strategy import AltcoinRadarStrategy, add_indicators, detect_rsi_bearish_divergence


def run_unit_checks() -> None:
    closes = [1.0 + i * 0.03 for i in range(18)] + [1.50, 1.48, 1.52, 1.55, 1.53, 1.49]
    highs = [c + 0.01 for c in closes]
    highs[17] = 1.54
    highs[21] = 1.57
    lows = [c - 0.01 for c in closes]
    df_div = add_indicators(
        pd.DataFrame(
            {"Open": closes, "High": highs, "Low": lows, "Close": closes, "Volume": [100.0] * 24}
        )
    )
    max_rsi = float(df_div["RSI14"].max())
    div_hit = detect_rsi_bearish_divergence(df_div)
    assert max_rsi > 72.0 and div_hit, f"RSI divergence unit check failed: max_rsi={max_rsi}, hit={div_hit}"
    print(f"[UNIT OK] RSI(14) 顶背离检测通过 (max_rsi={max_rsi:.1f}, detected={div_hit})")

    df_of = pd.DataFrame(
        {
            "Open": [1.0] * 23 + [1.05],
            "High": [1.02] * 23 + [1.10],
            "Low": [0.98] * 23 + [1.00],
            "Close": [1.00] * 23 + [1.01],
            "Volume": [100.0] * 23 + [260.0],
        }
    )
    of_unit = analyze_orderflow(
        df_of,
        df_of,
        depth_info={"bid_usdt": 30000.0, "ask_usdt": 60000.0, "min_side_usdt": 30000.0, "ask_bid_ratio": 2.0},
        depth_available=True,
        fills_info={"taker_buy_pct": 58.0, "net_delta_usdt": 5000.0, "count": 100},
        fills_available=True,
    )
    assert of_unit.liquidity_sweep and of_unit.passive_absorption and of_unit.ask_wall_pressure
    assert of_unit.score_delta == 20
    print(f"[UNIT OK] Orderflow 扫荡/被动吸收/卖墙检测通过 (delta=+{of_unit.score_delta}, tags={of_unit.tags})")


def main() -> int:
    run_unit_checks()

    client = BitgetPublicClient(proxy_url=config.PROXY_URL)
    with RadarStorage(db_path=config.DB_PATH) as storage:
        strat = AltcoinRadarStrategy(client, storage)

        for sym in ("HOMEUSDT", "FRAXUSDT"):
            sig = strat.analyze_demo(sym, mode="CHECK")
            cap = TelegramNotifier.format_caption(sig)
            assert len(cap) <= 1024, f"Caption 超过 1024 字符: {len(cap)}"
            of = sig.orderflow
            print(f"\n==================== V2.2 实盘解析：{sym} ====================")
            print(
                f"现价={sig.price} | 24h={sig.change_24h_pct:+.2f}% | 4H={sig.coin_4h_chg_pct:+.2f}% "
                f"| Alpha={sig.alpha_4h_pct:+.2f}% | 1H RVOL={sig.rvol_1h:.2f}x"
            )
            print(
                f"OI={sig.oi_usdt/1e6:.2f}M | OI/24h额={sig.oi_vol_ratio_pct:.2f}% "
                f"| 全网期指差={sig.index_basis_pct:+.3f}%"
            )
            print(
                f"merge-depth ±2%: Bid={of.bid_usdt:,.2f}U | Ask={of.ask_usdt:,.2f}U "
                f"| Ask/Bid={of.ask_bid_ratio:.2f}x | MinSide={of.min_side_usdt:,.2f}U"
            )
            print(
                f"fills (近{of.fills_count}笔): TakerBuy={of.taker_buy_pct:.2f}% "
                f"| NetDelta={of.net_delta_usdt:+,.2f}U | Tags={of.tags}"
            )
            print(
                f"RSI(14): 15m={sig.rsi_15m:.1f} | 1H={sig.rsi_1h:.1f} "
                f"| 顶背离={sig.has_rsi_divergence} ({sig.rsi_div_label or '无'})"
            )
            print(
                f"1H ATR(14)={sig.atr14_1h:.6f} | 挂空区={sig.entry_low:.5f}~{sig.entry_high:.5f} "
                f"| 动态SL={sig.sl:.5f} ({sig.sl_pct:.2f}%) | RR={sig.rr} | 结构未就绪={sig.structure_unready}"
            )
            print(
                f"总分={sig.score_result.total_score}/100 | 明细={sig.score_result.breakdown} "
                f"| 正文长度={len(cap)}/1024"
            )
            if sym == "HOMEUSDT":
                print("\n--- HOMEUSDT 体检单预览 ---")
                print(cap)

        print("\n==================== V2.2 实盘 /long 预览 ====================")
        t_long, btc_s, long_items = strat.scan_manual_long(limit=3)
        print(TelegramNotifier.format_manual_long(t_long, btc_s.label, long_items))

    print("\n[SUCCESS] V2.2 全部自检与实盘解析通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
