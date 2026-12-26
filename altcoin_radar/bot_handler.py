"""
Telegram 交互指令与按钮回调监听模块（V2.6 实证精选版：VWAP低多+雷达空双核 + 50%TP1移保本博TP2 + Bitget 自动同步）：
- 前台保留 8 个高频核心指令：/top、/check、/pa、/long、/holds、/paper、/stats、/status（外加 /start 菜单）
- 彻底移除 /loss、/reset_lock、/ban、/bans、/hold、/unhold
- 严格校验 TELEGRAM_CHAT_ID，仅在私聊窗口响应主人主动查询，所有查询卡片底部自带 [🗑 删掉这条]
- 所有斜杠指令均为纯文本且前后留空格，绝不包 <code>，手机点击即发
"""

from __future__ import annotations

import html
import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, Optional

import requests

import config
from bitget_client import BitgetPublicClient
from chart_gen import generate_dual_chart, generate_pa_smc_chart
from notifier import TelegramNotifier
from pa_smc import PASMCAnalyzer
from position_monitor import PositionMonitor
from storage import RadarStorage
from strategy import AltcoinRadarStrategy
from tracker import SignalTracker


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _bj_now_str() -> str:
    return datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def _normalize_symbol(raw: str) -> str:
    sym = raw.strip().upper()
    if not sym.endswith("USDT"):
        sym += "USDT"
    return sym


class TelegramBotHandler:
    """独立线程运行的 Telegram 私聊交互与按钮回调监听器（V2.5）。"""

    def __init__(
        self,
        storage: RadarStorage,
        stop_event: threading.Event,
        pos_monitor: PositionMonitor,
        notifier: Optional[TelegramNotifier] = None,
        paper_trader: Optional[Any] = None,
    ) -> None:
        self.storage = storage
        self.stop_event = stop_event
        self.pos_monitor = pos_monitor
        self.paper_trader = paper_trader
        self.allowed_chat_id = str(config.TELEGRAM_CHAT_ID).strip()
        self.bot_token = config.TELEGRAM_BOT_TOKEN.strip()
        self.proxy_url = config.PROXY_URL.strip()
        self._started_at = time.time()

        self.client = BitgetPublicClient(proxy_url=self.proxy_url)
        self.strategy = AltcoinRadarStrategy(client=self.client, storage=self.storage)
        self.pa_analyzer = PASMCAnalyzer(client=self.client)
        self.notifier = notifier or TelegramNotifier(
            bot_token=self.bot_token,
            chat_id=self.allowed_chat_id,
            proxy_url=self.proxy_url,
        )
        self.tracker = SignalTracker(
            client=self.client, storage=self.storage, notifier=self.notifier
        )

        self.poll_session = requests.Session()
        if self.proxy_url:
            self.poll_session.proxies.update(
                {"http": self.proxy_url, "https": self.proxy_url}
            )
        self._offset: Optional[int] = None

    @property
    def _api_base(self) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}"

    def _skip_stale_updates(self) -> None:
        try:
            resp = self.poll_session.get(
                f"{self._api_base}/getUpdates",
                params={"timeout": 0},
                timeout=10,
            )
            resp.raise_for_status()
            results = resp.json().get("result", [])
            if results:
                self._offset = int(results[-1]["update_id"]) + 1
        except Exception as exc:
            print(
                f"[{_bj_now_str()}] [Bot] 启动跳过旧消息失败（不影响后续监听）: "
                f"{config.redact_sensitive(exc)}"
            )

    def _answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self.poll_session.post(
                f"{self._api_base}/answerCallbackQuery",
                data={"callback_query_id": callback_id, "text": text[:180]},
                timeout=8,
            )
        except Exception:
            pass

    @staticmethod
    def build_start_help_text() -> str:
        """生成 V2.6 /start 欢迎菜单（所有斜杠指令纯文本且前后留空格，严禁包 code）。"""
        return (
            "🤖 <b>山寨合约雷达 V2.6（VWAP低多+雷达空双核 ｜ 50%TP1移保本博TP2）</b>\n\n"
            "<b>【核心指令（点击即发）】</b>\n"
            "• /top — 实时精简对比榜 + 一键出图\n"
            "• /check — 单币作战卡 + 双拼图（用法： /check HOME ）\n"
            "• /pa — PA/SMC/AB=CD 自动画线看图参考（用法： /pa 或 /pa RIVER ）\n"
            "• /long — 强势币 VWAP 回踩低多前 3\n"
            "• /holds — 实时同步自 Bitget 的持仓、挂单与止损体检表\n"
            "• /paper — V2.6 模拟实盘（50%TP1+保本TP2 vs +0.8R保本 / TP1全平 / 20x 对照）\n"
            "• /stats — 1m/5m 精准分仓战绩复盘（扣 0.12% 手续费净 R）\n"
            "• /status — 极简运行存活与 Bitget API 同步状态\n\n"
            "<b>【双窗口分流说明】</b>\n"
            "• <b>私人信号频道</b>：仅推经过 6 个月正期望验证的 🚨 S级空单、🟢 王牌 VWAP 低多与实盘风控预警（开启组合C宏观顺势开关）\n"
            "• <b>当前私聊窗口</b>：专供主动查询与 /pa 画线看图，所有卡片底部带「🗑 删掉这条」随时清理"
        )

    def _run_pa_single(self, chat_id: str, symbol_arg: str) -> None:
        print(f"[{_bj_now_str()}] [Bot] 正在自动画线体检 /pa {symbol_arg}")
        t0 = time.monotonic()
        try:
            btc_st = self.strategy.get_btc_status()
            setup = self.pa_analyzer.analyze_symbol(symbol_arg, btc_4h_pct=btc_st.rolling_4h_pct)
            img = generate_pa_smc_chart(setup)
            cap = self.notifier.format_pa_single_caption(setup)
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 刷新画线", "callback_data": f"pa|{setup.symbol}"},
                        {"text": "🔍 空单体检", "callback_data": f"chk|{setup.symbol}"},
                        {"text": "🗑 删掉这条", "callback_data": "del_msg"},
                    ]
                ]
            }
            self.notifier.send_photo_caption(
                caption=cap,
                image_bytes=img,
                filename=f"{setup.symbol}_pa_smc.png",
                chat_id=chat_id,
                reply_markup=markup,
            )
            print(
                f"[{_bj_now_str()}] [Bot] ✅ /pa {setup.symbol} 自动画线回复成功"
                f"（耗时 {time.monotonic() - t0:.2f}s，{setup.pattern_type} / {setup.score}分）"
            )
        except Exception as exc:
            self.notifier.send_text(
                f"❌ 自动画线查询 <b>{_esc(symbol_arg)}</b> 失败：{_esc(config.redact_sensitive(exc))}",
                chat_id=chat_id,
                reply_markup=self.notifier.build_delete_keyboard(),
            )

    def _run_check(self, chat_id: str, symbol_arg: str) -> None:
        print(f"[{_bj_now_str()}] [Bot] 正在体检 /check {symbol_arg}")
        t0 = time.monotonic()
        try:
            sig = self.strategy.analyze_demo(symbol_arg, mode="CHECK")
            img = generate_dual_chart(sig)
            self.notifier.send_signal(
                sig,
                image_bytes=img,
                chat_id=chat_id,
                include_delete=True,
            )
            print(
                f"[{_bj_now_str()}] [Bot] ✅ /check {sig.symbol} 回复成功"
                f"（耗时 {time.monotonic() - t0:.2f}s，得分 {sig.score_result.total_score}）"
            )
        except Exception as exc:
            self.notifier.send_text(
                f"❌ 查询 <b>{_esc(symbol_arg)}</b> 失败：{_esc(config.redact_sensitive(exc))}",
                chat_id=chat_id,
                reply_markup=self.notifier.build_delete_keyboard(),
            )

    def _handle_callback_query(self, cb: Dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        from_id = str((cb.get("from") or {}).get("id", ""))
        msg = cb.get("message") or {}
        msg_chat_id = str((msg.get("chat") or {}).get("id", ""))
        msg_id = int(msg.get("message_id") or 0)

        if from_id != self.allowed_chat_id and msg_chat_id != self.allowed_chat_id:
            self._answer_callback(cb_id, "无权限操作")
            return

        data = str(cb.get("data", "")).strip()
        parts = data.split("|")
        action = parts[0] if parts else ""
        dm_chat = self.allowed_chat_id

        if action == "del_msg":
            ok = self.notifier.delete_message(msg_chat_id or dm_chat, msg_id)
            self._answer_callback(cb_id, "已清理" if ok else "消息已过期或无法删除")
            return

        if action == "chk" and len(parts) >= 2:
            sym = _normalize_symbol(parts[1])
            self._answer_callback(cb_id, f"正在实时体检 {sym} 并生成双拼图...")
            self._run_check(dm_chat, sym)
            return

        if action == "pa" and len(parts) >= 2:
            sym = _normalize_symbol(parts[1])
            self._answer_callback(cb_id, f"正在为 {sym} 自动画线(PA/SMC/AB=CD)...")
            self._run_pa_single(dm_chat, sym)
            return

        if action in ("cmd_pa", "pa_refresh"):
            self._answer_callback(cb_id, "正在扫描全市场 PA / SMC / AB=CD Setup...")
            self._handle_command(dm_chat, "/pa")
            return

        if action in ("cmd_top", "top_refresh"):
            self._answer_callback(cb_id, "正在实时抓取 /top 榜单...")
            self._handle_command(dm_chat, "/top")
            return

        if action in ("cmd_holds", "holds_refresh"):
            self._answer_callback(cb_id, "正在同步 Bitget 实盘持仓与止损状态...")
            self._handle_command(dm_chat, "/holds")
            return

        if action in ("cmd_paper", "paper_refresh"):
            self._answer_callback(cb_id, "正在刷新模拟实盘净值与持仓卡片...")
            self._handle_command(dm_chat, "/paper")
            return

        if action in ("cmd_long", "long_refresh"):
            self._answer_callback(cb_id, "正在实时扫描 /long 强势低吸...")
            self._handle_command(dm_chat, "/long")
            return

        if action in ("cmd_stats", "stats_refresh"):
            self._answer_callback(cb_id, "正在生成精准战绩复盘...")
            self._handle_command(dm_chat, "/stats")
            return

        if action in ("cmd_status", "status_refresh"):
            self._answer_callback(cb_id, "正在检查运行状态与 Bitget 同步...")
            self._handle_command(dm_chat, "/status")
            return

        self._answer_callback(cb_id, "该按钮已停用，请使用下方最新指令菜单")

    def _handle_command(self, chat_id: str, text: str) -> None:
        raw = text.strip()
        if not raw.startswith("/"):
            return

        parts = raw.split()
        cmd = parts[0].split("@")[0].lower()

        if cmd == "/top":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /top，正在实时拉取 Bitget Top 3 并算分...")
            t0 = time.monotonic()
            try:
                fetch_time_bj, btc_status, signals = self.strategy.get_live_top(limit=3)
                msg = self.notifier.format_live_top(
                    fetch_time_bj=fetch_time_bj,
                    btc_label=btc_status.label,
                    signals=signals,
                )
                self.notifier.send_text(
                    msg,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_top_keyboard(signals),
                )
                print(
                    f"[{_bj_now_str()}] [Bot] ✅ /top 实时回复成功"
                    f"（耗时 {time.monotonic() - t0:.2f}s，命中 {len(signals)} 个标的）"
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 实时查询 /top 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("top_refresh", "🔄 重试"),
                )
            return

        if cmd == "/check":
            if len(parts) < 2:
                self.notifier.send_text(
                    "用法：发送 /check 后加空格和币名，例如 /check HOME 或 /check FRAX 。",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard(),
                )
                return
            self._run_check(chat_id, parts[1].strip().upper())
            return

        if cmd == "/pa":
            if len(parts) >= 2:
                self._run_pa_single(chat_id, parts[1].strip().upper())
                return
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /pa，正在扫描全市场 PA / SMC / AB=CD Setup Top 3...")
            t0 = time.monotonic()
            try:
                btc_st = self.strategy.get_btc_status()
                fetch_time_bj, setups = self.pa_analyzer.scan_top_setups(btc_status=btc_st, limit=3)
                msg = self.notifier.format_pa_top(fetch_time_bj, btc_st.label, setups)
                self.notifier.send_text(
                    msg,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_pa_top_keyboard(setups),
                )
                print(
                    f"[{_bj_now_str()}] [Bot] ✅ /pa 扫描完成（耗时 {time.monotonic() - t0:.2f}s，命中 {len(setups)} 个 Setup）"
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 查询 /pa 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("pa_refresh", "🔄 重试"),
                )
            return

        if cmd == "/long":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /long，正在实时扫描现货支撑强势低吸 Top 3...")
            t0 = time.monotonic()
            try:
                fetch_time_bj, btc_status, items = self.strategy.scan_manual_long(limit=3)
                msg = self.notifier.format_manual_long(
                    fetch_time_bj=fetch_time_bj,
                    btc_label=btc_status.label,
                    items=items,
                )
                self.notifier.send_text(
                    msg,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("long_refresh", "🔄 刷新低吸"),
                )
                print(
                    f"[{_bj_now_str()}] [Bot] ✅ /long 实时回复成功"
                    f"（耗时 {time.monotonic() - t0:.2f}s，命中 {len(items)} 个强势标的）"
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 查询 /long 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("long_refresh", "🔄 重试"),
                )
            return

        if cmd == "/holds":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /holds，正在向 Bitget 只读接口实时同步...")
            try:
                snap = self.pos_monitor.sync_now(startup=False, emit_alerts=True)
                _, market_info = self.pos_monitor.get_last_snapshot()
                pos_analytics = self.pos_monitor.get_last_pos_analytics()
                report = self.notifier.format_holds_report(
                    snap, market_info=market_info, pos_analytics=pos_analytics
                )
                self.notifier.send_text(
                    report,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_holds_keyboard(snap),
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 实时同步 /holds 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("holds_refresh", "🔄 重试"),
                )
            return

        if cmd == "/paper":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /paper，正在刷新模拟实盘作战面板...")
            if self.paper_trader is None:
                self.notifier.send_text(
                    "⚠️ 模拟实盘引擎尚未启动。",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard(),
                )
                return
            try:
                dashboard = self.paper_trader.get_dashboard_data(refresh_live=True)
                report = self.notifier.format_paper_report(dashboard)
                self.notifier.send_text(
                    report,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_paper_keyboard(dashboard),
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 查询 /paper 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("paper_refresh", "🔄 重试"),
                )
            return

        if cmd == "/stats":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /stats")
            try:
                report = self.tracker.build_stats_report()
                self.notifier.send_text(
                    report,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("stats_refresh", "🔄 刷新战绩"),
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 查询 /stats 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard(),
                )
            return

        if cmd == "/status":
            print(f"[{_bj_now_str()}] [Bot] 收到指令 /status")
            try:
                snap, _ = self.pos_monitor.get_last_snapshot()
                if snap is None:
                    snap = self.pos_monitor.sync_now(startup=False, emit_alerts=False)
                uptime_min = int((time.time() - self._started_at) // 60)
                up_h, up_m = divmod(uptime_min, 60)
                uptime_str = f"{up_h}h{up_m:02d}m" if up_h > 0 else f"{up_m}m"

                if not snap.configured:
                    api_status = "⚪ 未配置 Bitget 只读密钥"
                elif snap.ok:
                    api_status = (
                        f"🟢 连通正常（{PositionMonitor.format_sync_summary_line(snap)}）\n"
                        f"   <i>最近同步：{_esc(snap.synced_at_bj)} ｜ 时钟校准 {snap.server_offset_ms:+d}ms</i>"
                    )
                else:
                    api_status = (
                        f"🔴 同步异常（code={_esc(snap.error_code)}：{_esc(snap.error_msg)}）\n"
                        f"   <i>公共行情扫描不受影响，仍正常运行。</i>"
                    )

                paper_line = (
                    f"├─ <b>模拟实盘</b>：🟢 {self.paper_trader.get_compact_status_line()}\n"
                    if self.paper_trader is not None
                    else ""
                )
                msg = (
                    f"🚦 <b>Quant Monitor {config.APP_VERSION} 运行存活状态</b>\n"
                    f"🕒 <i>{_bj_now_str()}</i> ｜ 已运行 {uptime_str}\n\n"
                    f"├─ <b>公共扫描</b>：🟢 运行中（每 {config.SCAN_INTERVAL_SECONDS}s 整点 +{config.SCAN_ALIGN_OFFSET_SECONDS}s，Top {config.MAX_DEEP_SCAN_CANDIDATES} 限流）\n"
                    f"├─ <b>信号专线</b>：私人频道 {config.SIGNAL_CHANNEL_ID}（V2.6 双核：S级空 + VWAP低多 + 组合C风控）\n"
                    f"{paper_line}"
                    f"├─ <b>实盘同步</b>：每 {config.BITGET_SYNC_INTERVAL_SECONDS}s 静默只读同步\n"
                    f"└─ <b>Bitget API</b>：{api_status}\n\n"
                    "快捷操作：点 /top 看实时榜 ｜ 点 /holds 看实盘体检 ｜ 点 /paper 看模拟实盘 ｜ 点 /stats 看战绩"
                )
                self.notifier.send_text(
                    msg,
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard("status_refresh", "🔄 刷新状态"),
                )
            except Exception as exc:
                self.notifier.send_text(
                    f"❌ 查询 /status 失败：{_esc(config.redact_sensitive(exc))}",
                    chat_id=chat_id,
                    reply_markup=self.notifier.build_delete_keyboard(),
                )
            return

        if cmd in ("/start", "/help"):
            self.notifier.send_text(
                self.build_start_help_text(),
                chat_id=chat_id,
                reply_markup=self.notifier.build_start_keyboard(),
            )
            return

        # 其余已下线指令（如旧版 /loss /ban /hold 等）给出极简引导
        self.notifier.send_text(
            "ℹ️ 当前支持 8 个核心指令： /top 、 /check 币名 、 /pa 币名 、 /long 、 /holds 、 /paper 、 /stats 、 /status 。\n"
            "点击输入框左下角「菜单」按钮或发送 /start 打开快捷面板。",
            chat_id=chat_id,
            reply_markup=self.notifier.build_delete_keyboard(),
        )

    def run_forever(self) -> None:
        if not self.bot_token or not self.allowed_chat_id:
            print(f"[{_bj_now_str()}] [Bot] 未配置 Token 或 Chat ID，跳过 Telegram 指令监听。")
            return

        self._skip_stale_updates()
        print(
            f"[{_bj_now_str()}] [Bot] Telegram V2.6 指令监听已启动（仅响应 Chat ID: {self.allowed_chat_id}）"
        )

        allowed = json.dumps(["message", "edited_message", "callback_query"])

        while not self.stop_event.is_set():
            try:
                params: Dict[str, Any] = {
                    "timeout": 20,
                    "allowed_updates": allowed,
                }
                if self._offset is not None:
                    params["offset"] = self._offset

                resp = self.poll_session.get(
                    f"{self._api_base}/getUpdates",
                    params=params,
                    timeout=30,
                )
                if resp.status_code == 409:
                    print(
                        f"[{_bj_now_str()}] [Bot] ⚠️ 检测到另一个雷达进程正在运行（Telegram 409 冲突），请仅保留一个进程！"
                    )
                    self.stop_event.wait(5.0)
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if not payload.get("ok"):
                    time.sleep(3)
                    continue

                for update in payload.get("result", []):
                    self._offset = int(update["update_id"]) + 1
                    if "callback_query" in update:
                        self._handle_callback_query(update["callback_query"])
                        continue
                    msg = update.get("message") or update.get("edited_message")
                    if not msg:
                        continue
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    if chat_id != self.allowed_chat_id:
                        continue
                    text = str(msg.get("text", "") or "")
                    if text.startswith("/"):
                        self._handle_command(chat_id, text)

            except requests.exceptions.RequestException as exc:
                if not self.stop_event.is_set():
                    print(
                        f"[{_bj_now_str()}] [Bot] 轮询网络波动（{config.redact_sensitive(exc)}），5 秒后重连..."
                    )
                    self.stop_event.wait(5.0)
            except Exception as exc:
                if not self.stop_event.is_set():
                    print(
                        f"[{_bj_now_str()}] [Bot] 指令处理异常: {config.redact_sensitive(exc)}"
                    )
                    self.stop_event.wait(3.0)
