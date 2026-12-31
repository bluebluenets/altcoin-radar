"""
山寨合约雷达 V2.6（实证精选版：VWAP低多 + V2.6雷达空双核 + 50%TP1移保本博TP2 + 组合C宏观开关 + Bitget只读自动同步）主入口。

用法：
  python main.py                  # 常驻模式：私人频道精选双核信号 + 1m真实行情模拟实盘 + Bitget 45s只读同步 + 私聊 8 指令交互
  python main.py --once           # 单次扫描与战绩核验后退出
  python main.py --demo HOMEUSDT  # 强制对指定真实标的生成双拼图与作战卡并推送到私聊窗口验收
  python main.py --export-json    # 导出标准结构化 JSON 信号供 Muse / 外部 Agent 调用
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

import config
from bitget_client import BitgetPublicClient
from bot_handler import TelegramBotHandler
from chart_gen import generate_dual_chart, generate_pa_smc_chart
from major_fib import MajorFibScanner
from notifier import TelegramNotifier, _strip_html
from pa_smc import PASMCAnalyzer
from paper_trader import PaperTrader
from position_monitor import PositionMonitor
from storage import RadarStorage
from strategy import AltcoinRadarStrategy, CandidateSignal
from tracker import SignalTracker


def bj_now() -> datetime:
    return datetime.now(config.BEIJING_TZ)


def bj_now_str() -> str:
    return bj_now().strftime("%Y-%m-%d %H:%M:%S UTC+8")


def seconds_until_next_aligned_slot(
    interval_seconds: int, offset_seconds: int = config.SCAN_ALIGN_OFFSET_SECONDS
) -> float:
    """计算距离下一个整点周期 + offset_seconds（如每 5 分钟整点后第 5 秒）的等待秒数。"""
    interval = max(15, int(interval_seconds))
    now = time.time()
    next_slot = ((int(now) // interval) + 1) * interval + offset_seconds
    wait_sec = next_slot - now
    if wait_sec <= 1.0:
        wait_sec += interval
    return wait_sec


def dispatch_signal(
    signal: CandidateSignal,
    notifier: TelegramNotifier,
    storage: RadarStorage,
    client: BitgetPublicClient,
    record_live: bool = True,
    target_chat_id: Optional[str] = None,
    include_delete: bool = False,
) -> Optional[int]:
    """
    生成双拼图并推送到指定窗口：
    - 实盘 S 级可行动信号（record_live=True）：仅推送至私人信号频道 SIGNAL_CHANNEL_ID，记录 channel_msg_id 供失效自动回复
    - 演示模式（--demo）：推送至私聊窗口，带删除按钮，不写冷却/战绩
    """
    caption = notifier.format_caption(signal)
    plain_preview = _strip_html(caption)
    print("\n" + "-" * 72)
    print(f"[{bj_now_str()}] 准备推送 {signal.symbol}（可见字数 {len(plain_preview)} / 1024）:")
    print("-" * 72)
    print(plain_preview)
    print("-" * 72)

    print(f"[{bj_now_str()}] 正在生成 {signal.symbol} 1H + 90D 双拼 K 线图...")
    image_bytes = generate_dual_chart(signal)
    dest = (
        target_chat_id
        if target_chat_id is not None
        else (config.SIGNAL_CHANNEL_ID if record_live else config.TELEGRAM_CHAT_ID)
    )
    print(
        f"[{bj_now_str()}] 双拼图生成完成（{len(image_bytes) / 1024:.1f} KB），"
        f"正在推送至 {'私人信号频道' if record_live else '私聊窗口'} ({dest})..."
    )

    msg_id = notifier.send_signal(
        signal,
        image_bytes=image_bytes,
        chat_id=dest,
        reply_markup=None if not include_delete else notifier.build_signal_keyboard(signal, include_delete=True),
        include_delete=include_delete,
    )
    print(f"[{bj_now_str()}] ✅ Telegram 图文推送成功：{signal.symbol} (msg_id={msg_id})")

    if record_live and signal.mode == "LIVE" and signal.has_valid_entry:
        storage.record_alert(
            symbol=signal.symbol,
            high_24h=signal.high_24h,
            price=signal.price,
        )
        rec_id = storage.create_signal_record(
            symbol=signal.symbol,
            score=signal.score_result.total_score,
            entry_low=signal.entry_low,
            entry_high=signal.entry_high,
            entry_mid=signal.entry_mid,
            sl=signal.sl,
            tp1=signal.tp1,
            tp2=signal.tp2,
            rr=signal.rr_tp1,
            channel_msg_id=msg_id,
            created_at=client.now_ts(),
            setup_mode=signal.setup_mode,
        )
        print(
            f"[{bj_now_str()}] 📝 已写入 24H 战绩记分牌（signal_records id={rec_id}, channel_msg_id={msg_id}）"
        )
    return msg_id


def run_scan_cycle(
    strategy: AltcoinRadarStrategy,
    tracker: SignalTracker,
    notifier: TelegramNotifier,
    storage: RadarStorage,
    client: BitgetPublicClient,
    paper_trader: Optional[PaperTrader] = None,
    pa_analyzer: Optional[PASMCAnalyzer] = None,
    major_scanner: Optional[MajorFibScanner] = None,
) -> int:
    """执行一轮 V2.6 公共雷达扫描 + 1m/5m 战绩核验 + 实证双核（VWAP低多 + V2.6雷达空）分发与组合C宏观风控。"""
    print(
        f"\n[{bj_now_str()}] 开始新一轮 Bitget V2.6 扫描"
        f"（VWAP低多 + V2.6雷达空双核 ｜ 50%TP1+保本TP2 ｜ 组合C宏观开关）..."
    )
    btc_status, s_action_signals = strategy.scan_once()
    print(f"[{bj_now_str()}] BTC 大盘状态：{btc_status.label}")
    print(f"[{bj_now_str()}] 本轮结果：🚨 S级可行动空单 {len(s_action_signals)} 个")

    macro_state: Dict[str, Any] = {"is_macro_bull": False, "is_macro_bear": False}
    if paper_trader is not None:
        macro_state = paper_trader.refresh_btc_macro_status(btc_status=btc_status)
    is_macro_bull = bool(macro_state.get("is_macro_bull"))
    is_macro_bear = bool(macro_state.get("is_macro_bear"))
    btc_dumping = (
        btc_status.change_1h_pct <= -config.BTC_1H_PUMP_PCT
        or btc_status.rolling_4h_pct <= -config.BTC_4H_PUMP_PCT
    )

    # 1) 核心引擎 A：V2.6 雷达 S 级空单（小时费率归一化 + 已收盘 5m 急刹车 + 组合C宏观防牛市硬空）
    for sig in s_action_signals:
        if pa_analyzer is not None:
            try:
                pa_chk = pa_analyzer.analyze_symbol(
                    sig.symbol, btc_4h_pct=btc_status.rolling_4h_pct
                )
                if pa_chk.direction == "short" and pa_chk.has_plan and sig.has_valid_entry and sig.entry_low > 0:
                    diff_p = abs(pa_chk.entry_price - sig.entry_low) / sig.entry_low * 100.0
                    if diff_p <= config.CONFLUENCE_ENTRY_MAX_SPREAD_PCT:
                        sig.setup_mode_label = f"🔥跨维度共振·{sig.setup_mode_label}(与PA/SMC差{diff_p:.1f}%)"
            except Exception:
                pass

        # 私人频道精筛：通过 5m 急刹车 + 非 BTC 急拉；精选共振(IFVG+VEGAS+OI≥15M)特批穿透 BTC 日线多头区拦截
        macro_bull_blocked = is_macro_bull and (not sig.is_elite_resonance)
        if (
            config.SIGNAL_CHANNEL_ID
            and not sig.v_rebound_brake
            and not btc_status.is_pumping
            and not macro_bull_blocked
        ):
            if is_macro_bull and sig.is_elite_resonance:
                print(
                    f"[{bj_now_str()}] ⭐ 精选共振空单特批放行 {sig.symbol}"
                    f"（命中 IFVG+VEGAS+OI≥15M，穿透 BTC 日线多头区拦截）"
                )
            dispatch_signal(
                sig,
                notifier=notifier,
                storage=storage,
                client=client,
                record_live=True,
                target_chat_id=config.SIGNAL_CHANNEL_ID,
                include_delete=False,
            )
        elif sig.v_rebound_brake or macro_bull_blocked or btc_status.is_pumping:
            print(
                f"[{bj_now_str()}] 🛡 频道风控拦截空单 {sig.symbol}"
                f"（5m急刹车={sig.v_rebound_brake} / BTC急拉={btc_status.is_pumping} / BTC日线多头区={is_macro_bull} / 精选共振={sig.is_elite_resonance}）"
            )

        if paper_trader is not None:
            try:
                paper_res = paper_trader.on_signal(sig, btc_status=btc_status)
                print(f"[{bj_now_str()}] 🧪 模拟实盘空单分发({sig.symbol}): {paper_res}")
            except Exception as exc:
                print(
                    f"[{bj_now_str()}] [WARN] 模拟实盘空单分发失败({sig.symbol}): "
                    f"{config.redact_sensitive(exc)}"
                )

    # 2) 核心引擎 B：VWAP_PULLBACK L1 精选低多（10个月审计过关：Alpha>=4.0% + 现货>=2M + RR>=1.4 + 4H>MA20 + 组合C防熊市接刀）
    #    注：/long 手动查询仍展示全部前 3 并标注是否达 L1 精选线；自动模拟盘与私人频道仅接入 L1 精选！
    try:
        _, _, long_items = strategy.scan_manual_long(limit=5)
        for it in long_items:
            sym_l = str(it["symbol"]).upper()
            is_l1_long = (
                float(it.get("alpha_4h_pct") or 0.0) >= config.CHANNEL_LONG_MIN_ALPHA_4H
                and float(it.get("spot_vol_m") or 0.0) * 1e6 >= config.CHANNEL_LONG_MIN_SPOT_VOL
                and float(it.get("rr") or 0.0) >= config.CHANNEL_LONG_MIN_RR
            )
            if not is_l1_long:
                continue

            if paper_trader is not None:
                l_res = paper_trader.on_long_signal(it, btc_status=btc_status)
                print(f"[{bj_now_str()}] 🧪 模拟实盘 L1精选低多分发({sym_l}): {l_res}")

            if config.SIGNAL_CHANNEL_ID and not btc_dumping and not is_macro_bear:
                cd_key = f"V26_VWAP_LONG_{sym_l}"
                if storage.can_alert(
                    cd_key,
                    current_high_24h=float(it["price"]),
                    cooldown_hours=config.COOLDOWN_HOURS,
                    new_high_tolerance=1.03,
                ):
                    pa_note = ""
                    pa_img: Optional[bytes] = None
                    if pa_analyzer is not None:
                        try:
                            st_l = pa_analyzer.analyze_symbol(
                                sym_l, btc_4h_pct=btc_status.rolling_4h_pct
                            )
                            pa_img = generate_pa_smc_chart(st_l)
                            if st_l.direction == "long" and st_l.has_plan and st_l.entry_price > 0:
                                l_ep = min(float(it["entry_high"]), float(it["price"]) * 0.997)
                                diff_l = abs(st_l.entry_price - l_ep) / l_ep * 100.0 if l_ep > 0 else 99.0
                                if diff_l <= config.CONFLUENCE_ENTRY_MAX_SPREAD_PCT:
                                    pa_note = f"🔥 跨维度共振：叠加 {st_l.pattern_label_cn}（点位差 {diff_l:.1f}%）"
                        except Exception:
                            pa_img = None
                    cap = notifier.format_channel_vwap_long_caption(
                        it, btc_label=btc_status.label, pa_confluence_note=pa_note
                    )
                    try:
                        if pa_img is not None:
                            ch_mid = notifier.send_photo_caption(
                                caption=cap,
                                image_bytes=pa_img,
                                filename=f"{sym_l}_vwap_long.png",
                                chat_id=config.SIGNAL_CHANNEL_ID,
                            )
                        else:
                            ch_mid = notifier.send_text(
                                cap, chat_id=config.SIGNAL_CHANNEL_ID, parse_mode="HTML"
                            )
                        storage.record_alert(
                            cd_key, high_24h=float(it["price"]), price=float(it["price"])
                        )
                        cur_p = float(it["price"])
                        bid_first = min(float(it["entry_high"]), cur_p * 0.997)
                        bid_deep = min(float(it["entry_low"]), cur_p * 0.992)
                        e_low = min(bid_deep, bid_first)
                        e_high = max(bid_deep, bid_first)
                        e_mid = (e_low + e_high) / 2.0
                        sl_p = float(it["sl"])
                        tp1_p = float(it["tp1"])
                        tp2_p = float(it.get("tp2") or tp1_p)
                        if e_low > sl_p > 0 and tp1_p > e_high:
                            rr_l = round((tp1_p - e_mid) / (e_mid - sl_p), 2)
                            score_l = int(
                                round(min(99.0, max(60.0, 65.0 + float(it.get("alpha_4h_pct") or 0.0) * 2.0)))
                            )
                            rec_l_id = storage.create_signal_record(
                                symbol=sym_l,
                                score=score_l,
                                entry_low=e_low,
                                entry_high=e_high,
                                entry_mid=e_mid,
                                sl=sl_p,
                                tp1=tp1_p,
                                tp2=tp2_p,
                                rr=rr_l,
                                channel_msg_id=ch_mid,
                                created_at=client.now_ts(),
                                setup_mode="VWAP_L1_LONG",
                                side="long",
                            )
                            print(
                                f"[{bj_now_str()}] 📝 已写入 24H 战绩记分牌（L1低多 signal_records id={rec_l_id}, channel_msg_id={ch_mid}）"
                            )
                        print(
                            f"[{bj_now_str()}] 🟢 ✅ 已向私人频道推送 V2.6 王牌 VWAP 低多："
                            f"{sym_l} (Alpha {it['alpha_4h_pct']:+.1f}%, RR 1:{it['rr']:.2f}, msg_id={ch_mid})"
                        )
                    except Exception as exc:
                        print(
                            f"[{bj_now_str()}] [WARN] 私人频道推送 VWAP 低多失败({sym_l}): "
                            f"{config.redact_sensitive(exc)}"
                        )
    except Exception as exc:
        print(
            f"[{bj_now_str()}] [WARN] 强势低多扫描分发失败: "
            f"{config.redact_sensitive(exc)}"
        )

    # 3) 核心引擎 C：主流币（BTC / ETH）独立 Fib 1.113–1.618 假突破反转（单独推至 MAJOR_SIGNAL_CHANNEL_ID）
    if major_scanner is not None:
        try:
            major_sigs = major_scanner.scan_once()
            for m_sig in major_sigs:
                if paper_trader is not None:
                    try:
                        m_res = paper_trader.on_major_fib_signal(m_sig, btc_status=btc_status)
                        print(f"[{bj_now_str()}] 🧪 模拟实盘主流币Fib分发({m_sig.symbol} {m_sig.timeframe}): {m_res}")
                    except Exception as exc:
                        print(
                            f"[{bj_now_str()}] [WARN] 模拟实盘主流币Fib分发失败: "
                            f"{config.redact_sensitive(exc)}"
                        )
                if config.MAJOR_SIGNAL_CHANNEL_ID:
                    cd_key = f"MAJOR_FIB_{m_sig.symbol}_{m_sig.timeframe}_{m_sig.side}"
                    cd_h = (
                        config.MAJOR_FIB_1H_COOLDOWN_HOURS
                        if m_sig.timeframe == "1H"
                        else config.MAJOR_FIB_4H_COOLDOWN_HOURS
                    )
                    if storage.can_alert(
                        cd_key,
                        current_high_24h=m_sig.current_price,
                        cooldown_hours=cd_h,
                        new_high_tolerance=1.05,
                    ):
                        cap = notifier.format_major_fib_card(m_sig, btc_label=btc_status.label)
                        try:
                            mid = notifier.send_text(
                                cap, chat_id=config.MAJOR_SIGNAL_CHANNEL_ID, parse_mode="HTML"
                            )
                            storage.record_alert(
                                cd_key, high_24h=m_sig.current_price, price=m_sig.current_price
                            )
                            print(
                                f"[{bj_now_str()}] 📐 ✅ 已向主流币频道推送 {m_sig.symbol} "
                                f"[{m_sig.timeframe} {m_sig.side} {m_sig.zone_label}] (msg_id={mid})"
                            )
                        except Exception as exc:
                            print(
                                f"[{bj_now_str()}] [WARN] 主流币频道推送失败({m_sig.symbol}): "
                                f"{config.redact_sensitive(exc)}"
                            )
        except Exception as exc:
            print(
                f"[{bj_now_str()}] [WARN] 主流币 Fib 扫描异常: "
                f"{config.redact_sensitive(exc)}"
            )

    # 核验 PENDING / FILLED 历史 S 级信号（扣 0.12% 费用滑点 + 未成交失效静音回复频道原消息）
    updated_cnt = tracker.verify_open_signals(now_ts=client.now_ts())
    if updated_cnt > 0:
        print(f"[{bj_now_str()}] 📊 战绩记分牌已更新 {updated_cnt} 条信号状态。")

    storage.prune_old_oi(keep_hours=48.0)
    storage.prune_old_dedup(keep_days=14)
    return len(s_action_signals)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Bitget 山寨合约雷达 {config.APP_VERSION}（VWAP低多 + 雷达空双核 + 50%TP1移保本博TP2 + Bitget 只读同步）"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="执行单次扫描与战绩核验后退出",
    )
    parser.add_argument(
        "--demo",
        type=str,
        default="",
        metavar="SYMBOL",
        help="演示模式：强制对指定币种（如 HOMEUSDT）生成双拼图与作战卡并推送到私聊窗口",
    )
    parser.add_argument(
        "--export-json",
        action="store_true",
        help="面向 Muse / 外部 Agent：执行单次只读扫描并导出标准结构化 JSON 信号（latest_signals.json + stdout）",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=config.SCAN_INTERVAL_SECONDS,
        help=f"常驻扫描间隔秒数（默认 {config.SCAN_INTERVAL_SECONDS} 秒）",
    )
    return parser.parse_args()


def export_signals_json(
    strategy: AltcoinRadarStrategy,
    pa_analyzer: PASMCAnalyzer,
) -> Dict[str, Any]:
    """面向 Muse 等外部 Agent 输出零噪声、经 6 个月正期望验证的 V2.6 标准 JSON 信号清单（100% 公开只读）。"""
    btc_status, s_shorts = strategy.scan_once()
    _, _, vwap_longs = strategy.scan_manual_long(limit=5)
    btc_dumping = (
        btc_status.change_1h_pct <= -config.BTC_1H_PUMP_PCT
        or btc_status.rolling_4h_pct <= -config.BTC_4H_PUMP_PCT
    )

    signals_out: List[Dict[str, Any]] = []
    for s in s_shorts:
        if not s.has_valid_entry or s.v_rebound_brake:
            continue
        signals_out.append(
            {
                "symbol": s.symbol,
                "side": "short",
                "source": "RADAR_S_SHORT",
                "pattern": s.setup_mode,
                "score": int(s.score_result.total_score),
                "current_price": s.price,
                "entry_price": s.entry_low,
                "sl": s.sl,
                "sl_pct": s.sl_pct,
                "tp1": s.tp1,
                "tp2": s.tp2,
                "rr_tp1": s.rr_tp1,
                "recommended_safe_leverage": min(s.safe_leverage, config.PAPER_SAFE_LEV_MAX),
                "margin_mode": "isolated",
                "is_ultra_thin": s.is_ultra_thin,
                "hourly_funding_pct": s.hourly_funding_pct,
                "v_rebound_brake": s.v_rebound_brake,
                "is_elite_resonance": bool(s.is_elite_resonance),
                "exit_plan": "50% TP1 + 50% BE -> TP2",
                "tags": s.orderflow.tags,
            }
        )
    for l_it in vwap_longs:
        entry_p = min(float(l_it["entry_high"]), float(l_it["price"]) * 0.997)
        sl_p = float(l_it["sl"])
        sl_pct = round((entry_p - sl_p) / entry_p * 100.0, 2) if entry_p > 0 else 4.0
        is_l1 = (
            float(l_it.get("alpha_4h_pct") or 0.0) >= config.CHANNEL_LONG_MIN_ALPHA_4H
            and float(l_it.get("spot_vol_m") or 0.0) * 1e6 >= config.CHANNEL_LONG_MIN_SPOT_VOL
            and float(l_it.get("rr") or 0.0) >= config.CHANNEL_LONG_MIN_RR
        )
        if not is_l1 or sl_pct < config.LONG_SL_MIN_PCT * 0.95:
            continue
        signals_out.append(
            {
                "symbol": l_it["symbol"],
                "side": "long",
                "source": "VWAP_PULLBACK_LONG_L1",
                "pattern": "VWAP_PULLBACK",
                "score": int(round(min(96.0, max(72.0, 68.0 + float(l_it["alpha_4h_pct"]) * 2.0)))),
                "current_price": l_it["price"],
                "entry_price": entry_p,
                "sl": sl_p,
                "sl_pct": sl_pct,
                "tp1": l_it["tp1"],
                "tp2": l_it["tp2"],
                "rr_tp1": l_it["rr"],
                "recommended_safe_leverage": max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / max(sl_pct, 1.0)))),
                "margin_mode": "isolated",
                "is_ultra_thin": float(l_it["fut_vol_m"]) < 5.0,
                "exit_plan": "50% TP1 + 50% BE -> TP2",
                "tags": ["L1精选低多", f"Alpha {l_it['alpha_4h_pct']:+.1f}%", f"现货 {l_it['spot_vol_m']:.1f}M"],
            }
        )

    # 同步导出主流币（BTC / ETH）Fib 1.113–1.618 独立反转信号
    try:
        for m_sig in MajorFibScanner(client=strategy.client).scan_once():
            signals_out.append(
                {
                    "symbol": m_sig.symbol,
                    "side": m_sig.side,
                    "source": "MAJOR_FIB_REVERSAL",
                    "pattern": f"FIB_{m_sig.timeframe}_{m_sig.zone_label}",
                    "score": 80,
                    "current_price": m_sig.current_price,
                    "entry_price": m_sig.entry_price,
                    "sl": m_sig.sl,
                    "sl_pct": m_sig.sl_pct,
                    "tp1": m_sig.tp1,
                    "tp2": m_sig.tp2,
                    "rr_tp1": m_sig.rr_tp1,
                    "recommended_safe_leverage": m_sig.safe_leverage,
                    "margin_mode": "isolated",
                    "is_ultra_thin": False,
                    "exit_plan": "50% TP1 + 50% BE -> TP2",
                    "tags": [f"主流币Fib({m_sig.timeframe})", m_sig.zone_label],
                }
            )
    except Exception:
        pass

    payload = {
        "version": config.APP_VERSION,
        "generated_at_bj": bj_now_str(),
        "btc": {
            "price": btc_status.price,
            "change_1h_pct": btc_status.change_1h_pct,
            "change_4h_pct": btc_status.rolling_4h_pct,
            "is_pumping": btc_status.is_pumping,
            "is_dumping": btc_dumping,
            "label": btc_status.label,
        },
        "risk_guardrails": {
            "default_risk_usdt": config.RISK_PER_TRADE_USDT,
            "max_high_conviction_risk_usdt": config.MAX_HIGH_CONVICTION_RISK_USDT,
            "ultra_thin_risk_usdt": config.ULTRA_THIN_RISK_USDT,
            "min_sl_pct": config.LONG_SL_MIN_PCT,
            "max_safe_leverage": config.PAPER_SAFE_LEV_MAX,
            "low_oi_warn_usdt": config.LOW_OI_WARN_USDT,
            "l1_long_filter": {
                "min_alpha_4h_pct": config.CHANNEL_LONG_MIN_ALPHA_4H,
                "min_spot_vol_usdt": config.CHANNEL_LONG_MIN_SPOT_VOL,
                "min_rr": config.CHANNEL_LONG_MIN_RR,
            },
            "exit_plan": "50% TP1 + 50% BE -> TP2",
            "early_be_r": config.PAPER_EARLY_BE_R,
            "btc_macro_trend_switch": True,
            "margin_mode": "isolated",
            "sl_trigger_type": "mark_price",
            "max_concurrent_positions": config.PAPER_MAX_CONCURRENT,
            "single_symbol_mutex": True,
            "major_signal_channel_configured": bool(config.MAJOR_SIGNAL_CHANNEL_ID),
        },
        "signals": signals_out,
    }
    out_path = config.BASE_DIR / "latest_signals.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def main() -> int:
    args = parse_args()
    client = BitgetPublicClient(proxy_url=config.PROXY_URL)
    offset_ms = client.sync_server_time(force=True)
    notifier = TelegramNotifier(
        bot_token=config.TELEGRAM_BOT_TOKEN,
        chat_id=config.TELEGRAM_CHAT_ID,
        proxy_url=config.PROXY_URL,
    )

    with RadarStorage(db_path=config.DB_PATH) as storage:
        strategy = AltcoinRadarStrategy(client=client, storage=storage)
        pa_analyzer = PASMCAnalyzer(client=client)
        major_scanner = MajorFibScanner(client=client)
        tracker = SignalTracker(client=client, storage=storage, notifier=notifier)

        try:
            if args.export_json:
                payload = export_signals_json(strategy=strategy, pa_analyzer=pa_analyzer)
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            if args.demo:
                print(f"[{bj_now_str()}] 启动 V2.6 --demo 验收模式，目标标的：{args.demo.upper()}")
                sig = strategy.analyze_demo(args.demo, mode="DEMO")
                dispatch_signal(
                    sig,
                    notifier=notifier,
                    storage=storage,
                    client=client,
                    record_live=False,
                    target_chat_id=config.TELEGRAM_CHAT_ID,
                    include_delete=True,
                )
                return 0

            if args.once:
                run_scan_cycle(
                    strategy=strategy,
                    tracker=tracker,
                    notifier=notifier,
                    storage=storage,
                    client=client,
                    major_scanner=major_scanner,
                )
                return 0

            # ==================== V2.6 常驻模式 ====================
            print("=" * 68)
            print("  山寨合约雷达 V2.6（VWAP低多+雷达空双核 ｜ 50%TP1移保本博TP2 ｜ 组合C宏观开关）")
            print(
                f"  • 公共扫描：每 {args.interval}s 整点后延迟 {config.SCAN_ALIGN_OFFSET_SECONDS}s"
                f"（Top {config.MAX_DEEP_SCAN_CANDIDATES} 限流保护 | 时钟偏移校准 {offset_ms:+d}ms）"
            )
            print(
                f"  • 私人信号频道：{config.SIGNAL_CHANNEL_ID}（仅推 V2.6 S级空单 + L1精选VWAP低多 + 实盘风控警报）"
            )
            print(
                f"  • 主流币独立频道：{config.MAJOR_SIGNAL_CHANNEL_ID or '未配置（仅跑本地模拟账本）'}"
                f"（BTC/ETH Fib 1.113–1.618 1H/4H 反转专线）"
            )
            print(
                f"  • Bitget 只读同步：每 {config.BITGET_SYNC_INTERVAL_SECONDS}s 静默同步（仅 GET 持仓/委托/计划单）"
            )
            print(
                f"  • 模拟实盘引擎：每 {config.PAPER_TICK_INTERVAL_SECONDS}s 1m 真实行情撮合（V2.6主仓 50%TP1+保本TP2 ｜ 对照 +0.8R保本 / TP1全平 / 20x）"
            )
            print("  • 提示：0 交易权限、0 AI 额度消耗；关闭窗口或按 Ctrl+C 安全退出")
            print("=" * 68)

            # 1) 注册左下角常驻 8 指令菜单（含 /pa 与 /paper）
            cmd_ok = notifier.register_bot_commands()
            print(
                f"[{bj_now_str()}] {'✅' if cmd_ok else '⚠️'} Telegram 左下角 8 指令菜单注册"
                f"{'成功' if cmd_ok else '失败（不影响后续指令响应）'}"
            )

            stop_event = threading.Event()
            pos_monitor = PositionMonitor(
                storage=storage,
                stop_event=stop_event,
                public_client=client,
                notifier=notifier,
            )
            paper_trader = PaperTrader(
                client=client,
                stop_event=stop_event,
                notifier=notifier,
                db_path=config.PAPER_DB_PATH,
            )

            # 2) 启动前执行一次 Bitget 只读连通自检（严禁打印密钥和账户敏感明细）
            init_snap = pos_monitor.sync_now(startup=True, emit_alerts=False)
            print(
                f"[{bj_now_str()}] [Bitget 只读自检] "
                f"{PositionMonitor.format_sync_summary_line(init_snap)}"
            )

            # 3) 向私人信号频道发送连通测试消息
            try:
                ch_msg_id = notifier.send_text(
                    f"✅ {config.APP_VERSION} 双核专线已连通（私人频道仅推：VWAP回踩低多 + V2.6 S级空单 + 组合C宏观风控与实盘预警）",
                    chat_id=config.SIGNAL_CHANNEL_ID,
                )
                print(
                    f"[{bj_now_str()}] ✅ 已向私人频道 {config.SIGNAL_CHANNEL_ID} 发送连通消息"
                    f" (msg_id={ch_msg_id})"
                )
            except Exception as exc:
                print(
                    f"[{bj_now_str()}] [WARN] 私人频道 {config.SIGNAL_CHANNEL_ID} 发送测试消息失败: "
                    f"{config.redact_sensitive(exc)}"
                )

            # 3b) 向主流币（BTC/ETH）独立策略频道发送连通测试消息
            if config.MAJOR_SIGNAL_CHANNEL_ID:
                try:
                    m_msg_id = notifier.send_text(
                        f"✅ {config.APP_VERSION} 主流币(BTC/ETH) Fib 1.113–1.618 独立专线已连通（1H/4H 多空双向假突破反转）",
                        chat_id=config.MAJOR_SIGNAL_CHANNEL_ID,
                    )
                    print(
                        f"[{bj_now_str()}] ✅ 已向主流币频道 {config.MAJOR_SIGNAL_CHANNEL_ID} 发送连通消息"
                        f" (msg_id={m_msg_id})"
                    )
                except Exception as exc:
                    print(
                        f"[{bj_now_str()}] [WARN] 主流币频道 {config.MAJOR_SIGNAL_CHANNEL_ID} 发送测试消息失败: "
                        f"{config.redact_sensitive(exc)}"
                    )

            # 4) 启动后台线程（私聊 7 指令监听 + Bitget 45s 只读同步 + 模拟实盘 60s 撮合）
            bot_handler = TelegramBotHandler(
                storage=storage,
                stop_event=stop_event,
                pos_monitor=pos_monitor,
                notifier=notifier,
                paper_trader=paper_trader,
            )
            bot_thread = threading.Thread(
                target=bot_handler.run_forever,
                name="TelegramBotPolling",
                daemon=True,
            )
            bot_thread.start()

            pos_thread = threading.Thread(
                target=pos_monitor.run_forever,
                name="BitgetReadOnlySync",
                daemon=True,
            )
            pos_thread.start()

            paper_thread = threading.Thread(
                target=paper_trader.run_forever,
                name="PaperTraderLoop",
                daemon=True,
            )
            paper_thread.start()

            print(
                f"[{bj_now_str()}] 🚀 Quant Monitor {config.APP_VERSION} 常驻模式已全面启动（Ctrl+C 退出）"
            )

            while not stop_event.is_set():
                try:
                    run_scan_cycle(
                        strategy=strategy,
                        tracker=tracker,
                        notifier=notifier,
                        storage=storage,
                        client=client,
                        paper_trader=paper_trader,
                        pa_analyzer=pa_analyzer,
                        major_scanner=major_scanner,
                    )
                except requests.exceptions.RequestException as exc:
                    print(
                        f"[{bj_now_str()}] [WARN] 本轮网络请求异常（{config.redact_sensitive(exc)}），将在下轮重试。",
                        file=sys.stderr,
                    )
                except Exception as exc:
                    print(
                        f"[{bj_now_str()}] [ERROR] 本轮扫描异常：{config.redact_sensitive(exc)}",
                        file=sys.stderr,
                    )

                wait_sec = seconds_until_next_aligned_slot(args.interval)
                next_run_bj = datetime.fromtimestamp(
                    time.time() + wait_sec, tz=config.BEIJING_TZ
                ).strftime("%H:%M:%S UTC+8")
                print(
                    f"[{bj_now_str()}] 下轮扫描时间：{next_run_bj}（等待 {wait_sec:.1f} 秒）"
                )
                stop_event.wait(wait_sec)

        except KeyboardInterrupt:
            print(f"\n[{bj_now_str()}] 收到中断信号，正在安全退出 {config.APP_VERSION} 行情雷达...")
            return 0
        except requests.exceptions.RequestException as exc:
            print(
                f"\n[ERROR] 网络请求失败或超时：{config.redact_sensitive(exc)}",
                file=sys.stderr,
            )
            print(
                "\n提示：如果 Telegram 或 Bitget 请求超时，请在 altcoin_radar/.env 中填写本地代理，例如：\n"
                "  PROXY_URL=http://127.0.0.1:7890",
                file=sys.stderr,
            )
            return 2
        except Exception as exc:
            print(
                f"\n[ERROR] 运行失败：{config.redact_sensitive(exc)}",
                file=sys.stderr,
            )
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
