"""
V2.4 自检与实盘验收脚本：
1. 验证 signal_records 的 fill_level 迁移与 pre-signal filled_at 自愈 + 1m K线精准核验
2. 验证 HTML 富文本、callback_data <= 64 字节、防倒挂断言与可见长度 <= 1024
3. 打印 V2.4 /stats 与 /top 预览
"""

from __future__ import annotations

import config
from bitget_client import BitgetPublicClient
from notifier import TelegramNotifier, _strip_html
from storage import RadarStorage
from strategy import AltcoinRadarStrategy
from tracker import SignalTracker


def main() -> int:
    client = BitgetPublicClient(proxy_url=config.PROXY_URL)
    with RadarStorage(db_path=config.DB_PATH) as storage:
        # 1. 验证 fill_level 列与 1m 精准核验
        cols = [r[1] for r in storage.conn.execute("PRAGMA table_info(signal_records)").fetchall()]
        assert "fill_level" in cols, f"缺少 fill_level 列: {cols}"

        tracker = SignalTracker(client, storage)
        updated = tracker.verify_open_signals()
        recs = storage.get_signal_records(limit=5)
        print(f"[TRACKER OK] fill_level 迁移成功，1m/5m 核验更新 {updated} 条；最近信号：")
        for r in recs:
            if r["filled_at"] is not None:
                assert int(r["filled_at"]) >= int(r["created_at"]), (
                    f"仍存在发信前误判成交: {r}"
                )
            print(
                f"  id={r['id']} {r['symbol']} status={r['status']} fill_level={r.get('fill_level')} "
                f"pnl_r={r['pnl_r']:+.2f}R created={r['created_at']} filled={r['filled_at']}"
            )

        # 2. 验证 V2.4 HTML 卡片与按钮字节数 <= 64
        strat = AltcoinRadarStrategy(client, storage)
        sig = strat.analyze_demo("HOMEUSDT", mode="CHECK")
        cap = TelegramNotifier.format_caption(sig)
        vis_len = len(_strip_html(cap))
        assert vis_len <= 1024, f"可见字数超限: {vis_len}"
        kb = TelegramNotifier.build_signal_keyboard(sig)
        for row in kb["inline_keyboard"]:
            for btn in row:
                b_len = len(btn["callback_data"].encode("utf-8"))
                assert b_len <= 64, f"callback_data 超 64 字节: {btn}"
        if sig.has_valid_entry:
            assert sig.entry_low >= sig.price * config.ENTRY_MIN_BUFFER_RATIO - 1e-12
        print(f"\n[CARD OK] HOMEUSDT 可见字数={vis_len}/1024, 按钮={kb['inline_keyboard']}")

        # 3. 验证 /top 精简榜与按钮
        t_bj, btc_s, top_sigs = strat.get_live_top(limit=3)
        top_html = TelegramNotifier.format_live_top(t_bj, btc_s.label, top_sigs)
        top_kb = TelegramNotifier.build_top_keyboard(top_sigs)
        for row in top_kb["inline_keyboard"]:
            for btn in row:
                assert len(btn["callback_data"].encode("utf-8")) <= 64
        print("\n=== /top 精简榜纯文字预览 ===")
        print(_strip_html(top_html))
        print("底部按钮:", [b["text"] for row in top_kb["inline_keyboard"] for b in row])

        print("\n=== /stats 精准战绩表预览 ===")
        print(_strip_html(tracker.build_stats_report()))

    print("\n[ALL V2.4 SELF-TESTS PASSED]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
