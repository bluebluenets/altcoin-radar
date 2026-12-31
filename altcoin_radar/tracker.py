"""
V2.5 24 小时高精度战绩记分牌（tracker.py）：
- 严格使用 1m / 5m K 线，仅统计信号发出时间戳（created_at）之后的真实价格
- 自动扣除 0.12% 双边手续费与滑点（ROUND_TRIP_FEE_SLIPPAGE_RATIO = 0.0012）计算真实净 R 值
- 真实区分半仓（第一批）与满仓（两批）成交
- 私人频道失效撤单自动回复：未成交前若价格直接打到 TP1 或跳空/放量突破 SL，静音回复原频道消息 `🧹 结构失效，未成交请撤单`
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import config
from bitget_client import BitgetPublicClient
from storage import RadarStorage


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


class SignalTracker:
    """S 级信号 24 小时 1m/5m 精准核验与真实净 R 战绩统计器（V2.5）。"""

    def __init__(
        self,
        client: BitgetPublicClient,
        storage: RadarStorage,
        notifier: Optional[Any] = None,
    ) -> None:
        self.client = client
        self.storage = storage
        self.notifier = notifier

    @staticmethod
    def _select_granularity(now: int, base_ts: int) -> Tuple[str, int]:
        age = max(0, now - base_ts)
        if age <= 11_000:
            return "1m", 200
        if age <= 58_000:
            return "5m", 200
        return "15m", 100

    @staticmethod
    def _fee_in_r(weight: float, eff_entry: float, unit_risk: float) -> float:
        """按 0.12% 双边手续费与滑点折算成 R 值成本。"""
        if unit_risk <= 0 or eff_entry <= 0 or weight <= 0:
            return 0.0
        return weight * config.ROUND_TRIP_FEE_SLIPPAGE_RATIO * eff_entry / unit_risk

    def _reply_channel_invalidated(self, rec: Dict[str, Any]) -> None:
        """向私人信号频道原信号静音回复撤单提示。"""
        if self.notifier is None:
            return
        msg_id = rec.get("channel_msg_id")
        if not msg_id or int(rec.get("invalid_replied") or 0) != 0:
            return
        target_channel = config.SIGNAL_CHANNEL_ID
        if not target_channel:
            return
        try:
            self.notifier.send_text(
                "🧹 结构失效，未成交请撤单",
                chat_id=target_channel,
                reply_to_message_id=int(msg_id),
                disable_notification=True,
            )
            self.storage.mark_signal_invalid_replied(int(rec["id"]))
            print(
                f"[Tracker] 🧹 已向私人频道原消息 (msg_id={msg_id}) 静音回复 {rec['symbol']} 撤单提醒"
            )
        except Exception as exc:
            print(f"[WARN] 频道失效撤单回复失败({rec['symbol']}): {exc}")

    def verify_open_signals(self, now_ts: Optional[int] = None) -> int:
        """核验所有 PENDING / FILLED 信号，扣除 0.12% 双边手续费滑点并处理未成交失效撤单回复。"""
        now = int(now_ts if now_ts is not None else self.client.now_ts())
        open_records = self.storage.get_open_signal_records()
        if not open_records:
            return 0

        updated = 0
        candles_cache: Dict[Tuple[str, str], Any] = {}

        for rec in open_records:
            sym = str(rec["symbol"])
            created_at = int(rec["created_at"])
            filled_at: Optional[int] = rec["filled_at"]
            base_ts = int(filled_at) if filled_at is not None else created_at
            gran, limit = self._select_granularity(now, base_ts)

            cache_key = (sym, gran)
            if cache_key not in candles_cache:
                try:
                    candles_cache[cache_key] = self.client.get_candles(
                        sym, granularity=gran, limit=limit
                    )
                except Exception as exc:
                    print(f"[WARN] Tracker 拉取 {sym} {gran} K 线失败: {exc}")
                    continue

            df_bars = candles_cache[cache_key]
            if df_bars.empty:
                continue

            side = str(rec.get("side") or "short").lower()
            entry_low = float(rec["entry_low"])
            entry_high = float(rec["entry_high"])
            entry_mid = float(rec["entry_mid"])
            sl = float(rec["sl"])
            tp1 = float(rec["tp1"])
            rr = float(rec["rr"])
            unit_risk = (entry_mid - sl) if side == "long" else (sl - entry_mid)

            status = str(rec["status"])
            closed_at: Optional[int] = rec["closed_at"]
            pnl_r = float(rec["pnl_r"] or 0.0)
            fill_level = int(rec.get("fill_level") or (1 if status == "FILLED" else 0))

            orig_state = (status, filled_at, fill_level, closed_at, pnl_r)
            last_close_in_window: Optional[float] = None
            expire_ts = created_at + int(config.TRACKER_MAX_AGE_HOURS * 3600)

            vols = df_bars["Volume"].to_numpy(dtype=float)
            avg_vol_all = float(vols.mean()) if len(vols) > 0 else 0.0

            for ts_idx, row in df_bars.iterrows():
                candle_ts = int(ts_idx.timestamp())
                if candle_ts < created_at:
                    continue
                if candle_ts > expire_ts:
                    break

                op = float(row["Open"])
                high = float(row["High"])
                low = float(row["Low"])
                close = float(row["Close"])
                vol = float(row["Volume"])
                last_close_in_window = close

                if side == "long":
                    if status == "PENDING":
                        # 未成交前直接拉到 TP1（踏空）或放量/跳空直接跌穿止损 SL -> 结构失效撤单
                        if high >= tp1 and low > entry_high:
                            status = "INVALIDATED"
                            closed_at = candle_ts
                            pnl_r = 0.0
                            break
                        if (op < entry_low and low <= sl) or (
                            low <= sl and close <= sl and avg_vol_all > 0 and vol >= 2.0 * avg_vol_all
                        ):
                            status = "INVALIDATED"
                            closed_at = candle_ts
                            pnl_r = 0.0
                            break

                        if low <= entry_low:
                            if low <= sl:
                                status = "LOSS_SL"
                                fill_level = 2
                                filled_at = candle_ts
                                closed_at = candle_ts
                                fee_r = self._fee_in_r(1.0, entry_mid, unit_risk)
                                pnl_r = round(-1.0 - fee_r, 2)
                                break
                            status = "FILLED"
                            fill_level = 2
                            filled_at = candle_ts
                            continue
                        if low <= entry_high:
                            if low <= sl:
                                status = "LOSS_SL"
                                fill_level = 2
                                filled_at = candle_ts
                                closed_at = candle_ts
                                fee_r = self._fee_in_r(1.0, entry_mid, unit_risk)
                                pnl_r = round(-1.0 - fee_r, 2)
                                break
                            status = "FILLED"
                            fill_level = 1
                            filled_at = candle_ts
                            continue

                    if status == "FILLED":
                        if filled_at is not None and candle_ts <= filled_at:
                            continue
                        if low <= sl:
                            status = "LOSS_SL"
                            fill_level = 2
                            closed_at = candle_ts
                            fee_r = self._fee_in_r(1.0, entry_mid, unit_risk)
                            pnl_r = round(-1.0 - fee_r, 2)
                            break
                        if fill_level == 1 and low <= entry_low:
                            fill_level = 2
                            continue
                        if high >= tp1:
                            eff_entry = entry_mid if fill_level == 2 else entry_high
                            weight = 1.0 if fill_level == 2 else 0.5
                            gross_r = (
                                weight * (tp1 - eff_entry) / unit_risk
                                if unit_risk > 0
                                else rr * weight
                            )
                            fee_r = self._fee_in_r(weight, eff_entry, unit_risk)
                            pnl_r = round(gross_r - fee_r, 2)
                            status = "WIN_TP1"
                            closed_at = candle_ts
                            break
                else:
                    if status == "PENDING":
                        # 未成交前直接砸到 TP1（踏空）或放量/跳空直接冲穿止损 SL -> 结构失效撤单
                        if low <= tp1 and high < entry_low:
                            status = "INVALIDATED"
                            closed_at = candle_ts
                            pnl_r = 0.0
                            break
                        if (op > entry_high and high >= sl) or (
                            high >= sl and close >= sl and avg_vol_all > 0 and vol >= 2.0 * avg_vol_all
                        ):
                            status = "INVALIDATED"
                            closed_at = candle_ts
                            pnl_r = 0.0
                            break

                        if high >= entry_high:
                            status = "FILLED"
                            fill_level = 2
                            filled_at = candle_ts
                            continue
                        if high >= entry_low:
                            status = "FILLED"
                            fill_level = 1
                            filled_at = candle_ts
                            continue

                    if status == "FILLED":
                        if filled_at is not None and candle_ts <= filled_at:
                            continue
                        if high >= sl:
                            status = "LOSS_SL"
                            fill_level = 2
                            closed_at = candle_ts
                            fee_r = self._fee_in_r(1.0, entry_mid, unit_risk)
                            pnl_r = round(-1.0 - fee_r, 2)
                            break
                        if fill_level == 1 and high >= entry_high:
                            fill_level = 2
                            continue
                        if low <= tp1:
                            eff_entry = entry_mid if fill_level == 2 else entry_low
                            weight = 1.0 if fill_level == 2 else 0.5
                            gross_r = (
                                weight * (eff_entry - tp1) / unit_risk
                                if unit_risk > 0
                                else rr * weight
                            )
                            fee_r = self._fee_in_r(weight, eff_entry, unit_risk)
                            pnl_r = round(gross_r - fee_r, 2)
                            status = "WIN_TP1"
                            closed_at = candle_ts
                            break

            if status in ("PENDING", "FILLED") and now >= expire_ts:
                if status == "FILLED" and last_close_in_window is not None and unit_risk > 0:
                    if side == "long":
                        eff_entry = entry_mid if fill_level == 2 else entry_high
                        weight = 1.0 if fill_level == 2 else 0.5
                        gross_r = weight * (last_close_in_window - eff_entry) / unit_risk
                    else:
                        eff_entry = entry_mid if fill_level == 2 else entry_low
                        weight = 1.0 if fill_level == 2 else 0.5
                        gross_r = weight * (eff_entry - last_close_in_window) / unit_risk
                    fee_r = self._fee_in_r(weight, eff_entry, unit_risk)
                    pnl_r = round(gross_r - fee_r, 2)
                else:
                    pnl_r = 0.0
                status = "EXPIRED"
                closed_at = expire_ts

            new_state = (status, filled_at, fill_level, closed_at, pnl_r)
            if new_state != orig_state:
                self.storage.update_signal_record(
                    record_id=int(rec["id"]),
                    status=status,
                    filled_at=filled_at,
                    closed_at=closed_at,
                    pnl_r=pnl_r,
                    fill_level=fill_level,
                )
                updated += 1
                if status == "INVALIDATED":
                    self._reply_channel_invalidated(rec)

        return updated

    @staticmethod
    def _summarize_records(records: List[Dict[str, Any]]) -> Dict[str, Any]:
        total = len(records)
        filled = [
            r
            for r in records
            if r["status"] not in ("PENDING", "INVALIDATED")
            and (r["filled_at"] is not None or r["status"] in ("WIN_TP1", "LOSS_SL"))
        ]
        wins = [r for r in records if r["status"] == "WIN_TP1"]
        losses = [r for r in records if r["status"] == "LOSS_SL"]
        invalidated = [r for r in records if r["status"] == "INVALIDATED"]
        closed_decided = len(wins) + len(losses)

        fill_rate = (len(filled) / total * 100.0) if total > 0 else 0.0
        win_rate = (len(wins) / closed_decided * 100.0) if closed_decided > 0 else 0.0
        avg_rr = sum(float(r["rr"]) for r in records) / total if total > 0 else 0.0
        net_r = sum(float(r["pnl_r"] or 0.0) for r in records)

        best = max(records, key=lambda r: float(r["pnl_r"] or 0.0)) if records else None
        worst = min(records, key=lambda r: float(r["pnl_r"] or 0.0)) if records else None

        short_recs = [r for r in records if str(r.get("side") or "short").lower() != "long"]
        long_recs = [r for r in records if str(r.get("side") or "short").lower() == "long"]
        short_wins = sum(1 for r in short_recs if r["status"] == "WIN_TP1")
        short_losses = sum(1 for r in short_recs if r["status"] == "LOSS_SL")
        short_net_r = sum(float(r["pnl_r"] or 0.0) for r in short_recs)
        long_wins = sum(1 for r in long_recs if r["status"] == "WIN_TP1")
        long_losses = sum(1 for r in long_recs if r["status"] == "LOSS_SL")
        long_net_r = sum(float(r["pnl_r"] or 0.0) for r in long_recs)

        return {
            "total": total,
            "filled_count": len(filled),
            "fill_rate": round(fill_rate, 1),
            "wins": len(wins),
            "losses": len(losses),
            "invalidated": len(invalidated),
            "win_rate": round(win_rate, 1),
            "avg_rr": round(avg_rr, 2),
            "net_r": round(net_r, 2),
            "best": best,
            "worst": worst,
            "short_wins": short_wins,
            "short_losses": short_losses,
            "short_net_r": round(short_net_r, 2),
            "long_wins": long_wins,
            "long_losses": long_losses,
            "long_net_r": round(long_net_r, 2),
        }

    def build_stats_report(
        self, title: str = "📊 策略战绩复盘（V2.6｜1m精准核验）", days: int = 7
    ) -> str:
        """生成 HTML 富文本战绩复盘（已扣除 0.12% 双边手续费与滑点，纯数字 code）。"""
        now = int(self.client.now_ts())
        since_7d = now - days * 86400

        rec_7d = self.storage.get_signal_records(since_ts=since_7d)
        rec_all = self.storage.get_signal_records()

        s7 = self._summarize_records(rec_7d)
        sall = self._summarize_records(rec_all)
        now_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M UTC+8")

        lines = [
            f"<b>{_esc(title)}</b>",
            f"🕒 <i>{now_bj} ｜ 每笔已扣 0.12% 双边手续费+滑点</i>",
            "",
            f"<b>【近 {days} 天战绩】</b>",
            f"├─ 推送信号：<code>{s7['total']}</code> ｜ 成交：<code>{s7['filled_count']}</code> (<code>{s7['fill_rate']:.1f}</code>%) ｜ 失效撤单：<code>{s7['invalidated']}</code>",
            f"├─ 胜负统计：<b>{s7['wins']}胜 / {s7['losses']}负</b>（胜率 <code>{s7['win_rate']:.1f}</code>%）",
            f"├─ 多空拆分：🔴空 <b>{s7['short_wins']}胜/{s7['short_losses']}负</b> ({s7['short_net_r']:+.2f}R) ｜ 🟢多 <b>{s7['long_wins']}胜/{s7['long_losses']}负</b> ({s7['long_net_r']:+.2f}R)",
            f"└─ 平均盈亏比：1:<code>{s7['avg_rr']:.2f}</code> ｜ 真实净 R：<b>{s7['net_r']:+.2f}R</b>",
        ]

        if s7["best"] and float(s7["best"]["pnl_r"] or 0.0) != 0.0:
            lines.append(
                f"   🏆 最佳：<b>{_esc(s7['best']['symbol'])}</b> ({float(s7['best']['pnl_r']):+.2f}R)"
                f" ｜ 📉 最差：<b>{_esc(s7['worst']['symbol'])}</b> ({float(s7['worst']['pnl_r']):+.2f}R)"
            )

        lines.extend(
            [
                "",
                "<b>【历史累计总计】</b>",
                f"• 总信号 <code>{sall['total']}</code> ｜ 成交 <code>{sall['filled_count']}</code> ｜ 胜率 <code>{sall['win_rate']:.1f}</code>% ｜ 真实净 R <b>{sall['net_r']:+.2f}R</b>",
            ]
        )

        recent = rec_all[:5]
        if recent:
            lines.append("")
            lines.append("<b>【最近 5 笔信号追踪】</b>")
            for r in recent:
                dt_str = datetime.fromtimestamp(
                    int(r["created_at"]), tz=config.BEIJING_TZ
                ).strftime("%m-%d %H:%M")
                st = str(r["status"])
                fl = int(r.get("fill_level") or 0)
                if st == "PENDING":
                    st_label = "⏳等接针"
                elif st == "FILLED":
                    st_label = "📌满仓(两批)" if fl >= 2 else "📌半仓(第一批)"
                elif st == "WIN_TP1":
                    st_label = f"✅止盈TP1({'满' if fl >= 2 else '半'}仓)"
                elif st == "LOSS_SL":
                    st_label = "❌止损SL"
                elif st == "INVALIDATED":
                    st_label = "🧹失效撤单"
                else:
                    st_label = "⌛24h到期"
                side_tag = "🟢[多]" if str(r.get("side") or "short").lower() == "long" else "🔴[空]"
                lines.append(
                    f"• {dt_str} {side_tag} <b>{_esc(r['symbol'])}</b> ({r['score']}分) ｜ {st_label} ｜ {float(r['pnl_r'] or 0.0):+.2f}R"
                )
        else:
            lines.append("")
            lines.append("<i>暂无 S 级信号追踪记录。</i>")

        return "\n".join(lines)
