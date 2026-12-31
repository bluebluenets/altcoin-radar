"""
Telegram 双窗口富文本与交互按钮推送模块（V2.6 实证精选版：VWAP低多+雷达空双核 + 50%TP1移保本博TP2 + Bitget 自动同步）：
- 双窗口分流：
  1) 私人信号频道（SIGNAL_CHANNEL_ID）：推送 🚨 V2.6 S级空单、🟢 王牌 VWAP 回踩低多单（配 PA/SMC 画线图）、失效静音撤单回复、实盘紧急风控预警
  2) 机器人私聊（TELEGRAM_CHAT_ID）：专供 /top /check /pa /long /holds /paper /stats /status 主动查询，每条底部带 [🗑 删掉这条]
- 纯数字 <code> 规范：作战卡内的价格与币数仅包裹纯数字，手机单击即精准复制进交易所，不含任何单位
- 斜杠可点击规范：所有提示与菜单中的斜杠指令严禁包 <code>，且指令前后保留空格
- 左下角常驻菜单：启动时通过 setMyCommands 注册 8 个高频核心指令
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

import config
from bitget_client import AccountSyncSnapshot
from strategy import CandidateSignal, fmt_price, format_coin_qty, format_price, infer_price_decimals


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _fmt_usdt_k(val: float) -> str:
    if abs(val) >= 1e6:
        return f"{val / 1e6:.2f}M"
    return f"{val / 1e3:.1f}k"


def _short_sym(sym: str) -> str:
    return sym[:-4] if sym.upper().endswith("USDT") else sym


class TelegramNotifier:
    """Telegram Bot V2.5 双窗口富文本 + 常驻菜单 + 删除按钮推送客户端。"""

    MAX_CAPTION_LEN = 1024

    BOT_COMMANDS = [
        {"command": "top", "description": "实时精简对比榜 + 一键出图"},
        {"command": "check", "description": "单币作战卡 + 双拼图（用法: /check HOME）"},
        {"command": "pa", "description": "PA/SMC/AB=CD 自动画线扫描（可加币名如 /pa RIVER）"},
        {"command": "long", "description": "强势币回踩低吸前 3"},
        {"command": "holds", "description": "Bitget 实盘持仓、挂单与止损体检表"},
        {"command": "paper", "description": "模拟实盘玩法A/B净值、持仓与爆仓对照卡"},
        {"command": "stats", "description": "1m/5m 精准战绩复盘（扣手续费净R）"},
        {"command": "status", "description": "运行存活与 Bitget API 同步状态"},
    ]

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        proxy_url: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.bot_token = (
            bot_token if bot_token is not None else config.TELEGRAM_BOT_TOKEN
        ).strip()
        self.chat_id = (
            chat_id if chat_id is not None else config.TELEGRAM_CHAT_ID
        ).strip()
        self.proxy_url = (
            proxy_url if proxy_url is not None else config.PROXY_URL
        ).strip()
        self.timeout = timeout

        self.session = requests.Session()
        if self.proxy_url:
            self.session.proxies.update(
                {
                    "http": self.proxy_url,
                    "https": self.proxy_url,
                }
            )

    @property
    def _api_base(self) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}"

    # ==================== 左下角常驻菜单与消息清理 ====================

    def register_bot_commands(self) -> bool:
        """调用 Telegram setMyCommands 将 8 个高频核心指令注册到输入框左下角「菜单」按钮。"""
        if not self.bot_token:
            return False
        payload = {"commands": self.BOT_COMMANDS}
        ok_default = False
        try:
            resp = self.session.post(
                f"{self._api_base}/setMyCommands",
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            ok_default = bool(resp.json().get("ok"))
        except Exception as exc:
            print(f"[WARN] setMyCommands(default) 失败: {config.redact_sensitive(exc)}")

        # 同步注册到所有私聊窗口，确保即时生效
        try:
            resp_priv = self.session.post(
                f"{self._api_base}/setMyCommands",
                json={
                    "commands": self.BOT_COMMANDS,
                    "scope": {"type": "all_private_chats"},
                },
                timeout=self.timeout,
            )
            if resp_priv.status_code == 200 and resp_priv.json().get("ok"):
                ok_default = True
        except Exception:
            pass
        return ok_default

    def delete_message(self, chat_id: str, message_id: int) -> bool:
        """删除机器人发送的私聊查询消息（供 [🗑 删掉这条] 按钮使用）。"""
        if not self.bot_token or not chat_id or not message_id:
            return False
        try:
            resp = self.session.post(
                f"{self._api_base}/deleteMessage",
                data={"chat_id": str(chat_id), "message_id": int(message_id)},
                timeout=10.0,
            )
            if resp.status_code == 200 and resp.json().get("ok"):
                return True
        except Exception:
            pass
        return False

    # ==================== Inline Keyboard 按钮构造器 ====================

    @staticmethod
    def build_delete_keyboard(
        refresh_cb: Optional[str] = None,
        refresh_label: str = "🔄 刷新",
    ) -> Dict[str, Any]:
        row: List[Dict[str, str]] = []
        if refresh_cb:
            row.append({"text": refresh_label, "callback_data": refresh_cb})
        row.append({"text": "🗑 删掉这条", "callback_data": "del_msg"})
        return {"inline_keyboard": [row]}

    @staticmethod
    def build_start_keyboard() -> Dict[str, Any]:
        """/start 底部快捷按钮栏。"""
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 实时榜 /top", "callback_data": "cmd_top"},
                    {"text": "📐 PA/SMC画线 /pa", "callback_data": "cmd_pa"},
                ],
                [
                    {"text": "🧪 模拟实盘 /paper", "callback_data": "cmd_paper"},
                    {"text": "🛡 我的持仓 /holds", "callback_data": "cmd_holds"},
                ],
                [
                    {"text": "🟢 低吸参考 /long", "callback_data": "cmd_long"},
                    {"text": "🏆 战绩 /stats", "callback_data": "cmd_stats"},
                ],
                [
                    {"text": "🚦 状态 /status", "callback_data": "cmd_status"},
                    {"text": "🗑 删掉这条", "callback_data": "del_msg"},
                ],
            ]
        }

    @staticmethod
    def build_signal_keyboard(
        signal: CandidateSignal, include_delete: bool = True
    ) -> Optional[Dict[str, Any]]:
        """私聊 /check 卡片底部按钮（刷新点位 + 删掉这条）；私人频道信号不挂冗余按钮。"""
        if not include_delete:
            return None
        return {
            "inline_keyboard": [
                [
                    {"text": "🔄 刷新点位", "callback_data": f"chk|{signal.symbol}"},
                    {"text": "🗑 删掉这条", "callback_data": "del_msg"},
                ]
            ]
        }

    @staticmethod
    def build_top_keyboard(signals: List[CandidateSignal]) -> Dict[str, Any]:
        """为 /top 精简榜挂载一键展开双拼图按钮 + 刷新 + 删掉这条。"""
        rows: List[List[Dict[str, str]]] = []
        if signals:
            btn_row = []
            for idx, s in enumerate(signals, start=1):
                btn_row.append(
                    {
                        "text": f"🔍 #{idx} {_short_sym(s.symbol)} 双拼图",
                        "callback_data": f"chk|{s.symbol}",
                    }
                )
            rows.append(btn_row)
        rows.append(
            [
                {"text": "🔄 刷新榜单", "callback_data": "top_refresh"},
                {"text": "🗑 删掉这条", "callback_data": "del_msg"},
            ]
        )
        return {"inline_keyboard": rows}

    @staticmethod
    def build_holds_keyboard(snapshot: AccountSyncSnapshot) -> Dict[str, Any]:
        """为 /holds 实盘体检表挂载持仓双拼图按钮 + 刷新 + 删掉这条。"""
        rows: List[List[Dict[str, str]]] = []
        seen_syms: List[str] = []
        for p in snapshot.positions:
            if p.symbol not in seen_syms:
                seen_syms.append(p.symbol)
        if seen_syms:
            rows.append(
                [
                    {
                        "text": f"🔍 {_short_sym(sym)} 双拼图",
                        "callback_data": f"chk|{sym}",
                    }
                    for sym in seen_syms[:3]
                ]
            )
        rows.append(
            [
                {"text": "🔄 刷新实盘同步", "callback_data": "holds_refresh"},
                {"text": "🗑 删掉这条", "callback_data": "del_msg"},
            ]
        )
        return {"inline_keyboard": rows}

    @staticmethod
    def build_paper_keyboard(dashboard: Dict[str, Any]) -> Dict[str, Any]:
        """为 /paper 模拟实盘卡片挂载活跃币双拼图 + 刷新 + 删掉这条按钮。"""
        rows: List[List[Dict[str, str]]] = []
        main_acc = dashboard.get("main") or {}
        seen_syms: List[str] = []
        for grp in (main_acc.get("open_orders") or [], main_acc.get("pending_orders") or []):
            for item in grp:
                sym = str(item.get("symbol", "")).upper()
                if sym and sym not in seen_syms:
                    seen_syms.append(sym)
        if seen_syms:
            rows.append(
                [
                    {
                        "text": f"🔍 {_short_sym(sym)} 双拼图",
                        "callback_data": f"chk|{sym}",
                    }
                    for sym in seen_syms[:3]
                ]
            )
        rows.append(
            [
                {"text": "🔄 刷新模拟仓", "callback_data": "paper_refresh"},
                {"text": "🗑 删掉这条", "callback_data": "del_msg"},
            ]
        )
        return {"inline_keyboard": rows}

    # ==================== 富文本卡片排版（V2.5 纯数字 code 规范） ====================

    @staticmethod
    def _collect_risk_tags(signal: CandidateSignal) -> str:
        notes: List[str] = []
        if getattr(signal, "is_elite_resonance", False):
            notes.append("⭐ 精选共振(IFVG+VEGAS+OI≥15M)")
        notes.extend(signal.orderflow.tags)
        if signal.rsi_div_label:
            notes.append(signal.rsi_div_label)
        if signal.alpha_tag:
            notes.append(f"{signal.alpha_tag}({signal.alpha_4h_pct:+.0f}%)")
        if signal.high_oi_vol_ratio:
            notes.append("🔒高锁仓")
        if signal.index_basis_warn:
            notes.append(signal.index_basis_warn)
        if signal.funding_warn:
            notes.append(signal.funding_warn)
        if getattr(signal, "near_funding_warn", ""):
            notes.append(signal.near_funding_warn)
        if signal.late_stage_warn:
            notes.append(signal.late_stage_warn)
        if signal.ultra_thin_warn:
            notes.append(signal.ultra_thin_warn)
        oi_val = float(getattr(signal, "oi_usdt", 0.0) or 0.0)
        if 0 < oi_val < config.LOW_OI_WARN_USDT:
            notes.append(f"⚠️ 低OI小盘({oi_val/1e6:.1f}M<15M)易插针")
        if signal.short_term_overheat_warn:
            notes.append(signal.short_term_overheat_warn)
        if signal.score_result.hard_gate_failures:
            notes.append("缺口：" + "；".join(signal.score_result.hard_gate_failures))
        else:
            notes.append("✅ 全部门槛通过")
        return " ｜ ".join(notes)

    @staticmethod
    def format_caption(signal: CandidateSignal) -> str:
        """
        生成 V2.5 HTML 富文本作战卡（用于私人频道 🚨 S级可行动信号、/check 与 --demo）。
        严格保证卡片内所有 <code>...</code> 只包含纯数字（价格、币数、VWAP、ATR），单击即精准复制！
        """
        dec = signal.price_decimals
        score = signal.score_result.total_score
        of = signal.orderflow

        if signal.mode == "DEMO":
            emoji, title = "🧪", "DEMO演练"
        elif signal.mode == "CHECK":
            emoji, title = "🔍", "实时体检"
        elif signal.score_result.push_tier == "S_ACTION":
            emoji, title = "🚨", "S级可行动"
        else:
            emoji, title = "🎯", "候选扫描"

        time_short = (
            signal.scan_time_bj.split(" ")[1]
            if " " in signal.scan_time_bj
            else signal.scan_time_bj
        )

        lines = [
            f"{emoji} <b>{title}｜{_esc(signal.symbol)}</b>  <b>{score}分</b>",
            f"🏷️ <b>{_esc(signal.setup_mode_label)}</b> ｜ 24h <b>{signal.change_24h_pct:+.1f}%</b> ｜ 4H <b>{signal.coin_4h_chg_pct:+.1f}%</b>",
            "",
            f"<b>【🎯 挂单区】</b>（现价 <code>{fmt_price(signal.price, dec)}</code>）",
        ]

        if signal.has_valid_entry:
            rr1_str = f"1:{signal.rr_tp1:.2f}" if signal.rr_tp1 > 0 else "待确认"
            rr2_str = f"1:{signal.rr_tp2:.2f}" if signal.rr_tp2 > 0 else "待确认"
            lines.extend(
                [
                    f"├─ <b>第一批</b>：<code>{fmt_price(signal.entry_low, dec)}</code>",
                    f"├─ <b>第二批</b>：<code>{fmt_price(signal.entry_high, dec)}</code>",
                    f"├─ <b>标记价止损</b>：<code>{fmt_price(signal.sl, dec)}</code>  <i>(-{signal.sl_pct:.2f}%)</i>",
                    f"├─ <b>止盈 TP1</b>：<code>{fmt_price(signal.tp1, dec)}</code>  <i>(盈亏比 {rr1_str}｜平50%+移无损保本)</i>",
                    f"└─ <b>止盈 TP2</b>：<code>{fmt_price(signal.tp2, dec)}</code>  <i>(盈亏比 {rr2_str})</i>",
                ]
            )
            if not signal.weakening_confirmed:
                lines.append(
                    f"   ⏳ <i>尚未跌破 1H VWAP <code>{fmt_price(signal.wait_vwap_price, dec)}</code>，仅限上方压力接针</i>"
                )
        else:
            if signal.setup_mode_label.startswith("深跌末端"):
                wait_msg = "已跌至61.8%回撤深跌末端，谨防低位地板追空"
            else:
                wait_msg = f"未转弱，等待跌破 1H VWAP <code>{fmt_price(signal.wait_vwap_price, dec)}</code>"
            lines.extend(
                [
                    f"├─ <b>挂空状态</b>：⏳ <b>暂不挂空</b>（{wait_msg}）",
                    f"├─ <b>波段参考</b>：TP1 <code>{fmt_price(signal.tp1, dec)}</code> ｜ TP2 <code>{fmt_price(signal.tp2, dec)}</code>",
                    f"└─ <b>波动参考</b>：1H ATR <code>{fmt_price(signal.atr14_1h, dec)}</code>",
                ]
            )

        depth_str = (
            f"买{_fmt_usdt_k(of.bid_usdt)}/卖{_fmt_usdt_k(of.ask_usdt)}(买卖比{of.bid_ask_ratio:.2f}x)"
            if of.depth_available
            else "暂不可用"
        )
        idx_str = (
            f"{signal.index_basis_pct:+.2f}%"
            if signal.index_basis_pct is not None
            else "N/A"
        )
        spot_short = (
            "纯合约泡沫🟢"
            if signal.spot_divergence.status == "BUBBLE"
            else ("现货强承接🔴" if signal.spot_divergence.status == "SPOT_STRONG" else "期现均衡🟡")
        )
        risk_summary = TelegramNotifier._collect_risk_tags(signal)

        lines.extend(
            [
                "",
                "<b>【🔬 盘面与订单流】</b>",
                f"• <b>量仓</b>：{_esc(signal.oi_tag)} ｜ RVOL {signal.rvol_1h:.1f}x ｜ OI/额 {signal.oi_vol_ratio_pct:.1f}%",
                f"• <b>深度</b>：±2% {depth_str} ｜ 主买 {of.taker_buy_pct:.1f}%",
                f"• <b>排雷</b>：{spot_short} ｜ 期指差 {idx_str} ｜ 费率 {signal.funding_rate_pct:+.4f}% ({_esc(signal.funding_countdown)})",
                f"• <b>风控</b>：{_esc(risk_summary)}",
                f"• <b>大盘</b>：{_esc(signal.btc_status.label)}",
                "",
                f"📌 <i>止损必选「标记价格」｜推荐 5x–10x 逐仓｜🕒 {_esc(time_short)} UTC+8</i>",
            ]
        )

        text = "\n".join(lines)
        if len(_strip_html(text)) > TelegramNotifier.MAX_CAPTION_LEN:
            plain = _strip_html(text)[: TelegramNotifier.MAX_CAPTION_LEN - 3] + "..."
            return _esc(plain)
        return text

    @staticmethod
    def format_live_top(
        fetch_time_bj: str,
        btc_label: str,
        signals: List[CandidateSignal],
    ) -> str:
        """V2.5 精简版 /top 对比榜（纯数字 code + 点击按钮出双拼图）。"""
        lines = [
            "🏆 <b>V2.6 实时 Top 3 精选榜</b>（点击下方按钮秒出双拼图）",
            f"🕒 <i>{_esc(fetch_time_bj)}</i> ｜ 📊 {_esc(btc_label)}",
            "",
        ]
        if not signals:
            lines.append(
                f"当前全市场暂无满足池内条件（纯加密山寨 + 24h成交额 ≥ {config.MIN_USDT_VOLUME_24H/1e6:.1f}M）的标的。"
            )
            return "\n".join(lines)

        medal = {1: "🥇", 2: "🥈", 3: "🥉"}
        for idx, s in enumerate(signals, start=1):
            dec = s.price_decimals
            score = s.score_result.total_score
            badge = "🚨S级" if s.score_result.push_tier == "S_ACTION" else "观察"
            lines.append(
                f"{medal.get(idx, f'{idx}.')} <b>{_esc(s.symbol)}</b>  <b>{score}分</b> [{badge}｜{_esc(s.setup_mode_label)}]"
            )
            lines.append(
                f"   现价 <code>{format_price(s.price, dec)}</code> ｜ 24h <b>{s.change_24h_pct:+.1f}%</b> ｜ 4H <b>{s.coin_4h_chg_pct:+.1f}%</b> (RVOL {s.rvol_1h:.1f}x)"
            )
            if s.has_valid_entry:
                rr_str = (
                    f"1:{s.rr_tp1:.2f} / 1:{s.rr_tp2:.2f}"
                    if s.rr_tp1 > 0
                    else "待确认"
                )
                lines.append(
                    f"   ├─ 第一批 <code>{fmt_price(s.entry_low, dec)}</code> ｜ 第二批 <code>{fmt_price(s.entry_high, dec)}</code>"
                )
                lines.append(
                    f"   ├─ 标记止损 <code>{fmt_price(s.sl, dec)}</code> (-{s.sl_pct:.1f}%)"
                )
                lines.append(
                    f"   └─ 止盈 TP1 <code>{fmt_price(s.tp1, dec)}</code> ｜ TP2 <code>{fmt_price(s.tp2, dec)}</code> ({rr_str})"
                )
            else:
                if s.setup_mode_label.startswith("深跌末端"):
                    reason_short = "深跌末端暂不追空"
                else:
                    reason_short = f"未转弱，等破 1H VWAP <code>{fmt_price(s.wait_vwap_price, dec)}</code>"
                lines.append(
                    f"   └─ ⏳ <b>暂不挂空</b>（{reason_short}）"
                )

            gap_or_ok = (
                "⛔ " + "；".join(s.score_result.hard_gate_failures)
                if s.score_result.hard_gate_failures
                else "✅ 全部门槛通过"
            )
            extras = [x for x in (s.ultra_thin_warn, s.short_term_overheat_warn) if x]
            if getattr(s, "is_elite_resonance", False):
                extras.insert(0, "⭐ 精选共振(IFVG+VEGAS+OI≥15M)")
            oi_val = float(getattr(s, "oi_usdt", 0.0) or 0.0)
            if 0 < oi_val < config.LOW_OI_WARN_USDT:
                extras.append(f"⚠️ 低OI小盘({oi_val/1e6:.1f}M<15M)易插针")
            warn_extra = (" ｜ " + " ｜ ".join(extras)) if extras else ""
            lines.append(f"   <i>{_esc(gap_or_ok + warn_extra)}</i>")
            lines.append("")

        lines.append("📌 <i>点击数字可一键复制｜挂单成交后 Bitget 只读同步自动接管盯盘</i>")
        return "\n".join(lines)

    @staticmethod
    def format_manual_long(
        fetch_time_bj: str,
        btc_label: str,
        items: List[Dict[str, Any]],
    ) -> str:
        lines = [
            "🟢 <b>强势现货低吸参考 Top 3</b>（纯手动，不入空单战绩）",
            f"🕒 <i>{_esc(fetch_time_bj)}</i> ｜ 📊 {_esc(btc_label)}",
            "",
        ]
        if not items:
            lines.append(
                "当前暂无同时满足「有 Bitget 现货支撑 + 4H 强于 BTC + 上升趋势 + 1H 回踩 MA10/VWAP15 企稳」的强势山寨标的。"
            )
            return "\n".join(lines)

        for idx, it in enumerate(items, start=1):
            dec = it["decimals"]
            is_l1 = (
                float(it.get("alpha_4h_pct") or 0.0) >= config.CHANNEL_LONG_MIN_ALPHA_4H
                and float(it.get("spot_vol_m") or 0.0) * 1e6 >= config.CHANNEL_LONG_MIN_SPOT_VOL
                and float(it.get("rr") or 0.0) >= config.CHANNEL_LONG_MIN_RR
            )
            l1_badge = " ⭐达L1精选线" if is_l1 else " (观察·未达L1)"
            lines.append(
                f"{idx}. <b>{_esc(it['symbol'])}</b>{l1_badge} ｜ 24h <b>{it['change_24h_pct']:+.1f}%</b> ｜ 4H <b>{it['coin_4h_chg_pct']:+.1f}%</b> (Alpha {it['alpha_4h_pct']:+.1f}%)"
            )
            lines.append(
                f"   ├─ 现价 <code>{format_price(it['price'], dec)}</code> ｜ 低吸区 <code>{format_price(it['entry_low'], dec)}</code> ~ <code>{format_price(it['entry_high'], dec)}</code>"
            )
            lines.append(
                f"   ├─ 标记止损 <code>{format_price(it['sl'], dec)}</code> (-{it['sl_pct']:.1f}%) ｜ TP1 <code>{format_price(it['tp1'], dec)}</code> (1:{it['rr']:.2f})"
            )
            lines.append(
                f"   └─ 现货额 {it['spot_vol_m']:.2f}M ｜ 费率 {it['funding_pct']:+.4f}%"
            )
            lines.append("")

        lines.append(
            f"📌 <i>L1精选线：4H Alpha≥{config.CHANNEL_LONG_MIN_ALPHA_4H:g}% + 现货≥{config.CHANNEL_LONG_MIN_SPOT_VOL/1e6:g}M + RR≥{config.CHANNEL_LONG_MIN_RR:g}；止损选「标记价」，TP1平50%+移保本博TP2。</i>"
        )
        return "\n".join(lines)

    @staticmethod
    def format_major_fib_card(sig: Any, btc_label: str = "") -> str:
        """渲染主流币（BTC / ETH）Fib 1.113–1.618 独立反转作战卡（纯数字 code 一键复制）。"""
        dec = int(getattr(sig, "price_decimals", 2))
        is_short = str(sig.side).lower() == "short"
        emoji = "🔴" if is_short else "🟢"
        dir_cn = "空" if is_short else "多"
        action_cn = "假突破做空" if is_short else "假跌破做多"
        lines = [
            f"{emoji} <b>主流币 Fib 反转｜{_esc(sig.symbol)} [{_esc(sig.timeframe)} · {action_cn}]</b>",
            f"🎯 <b>触发区间</b>：<code>{_esc(sig.zone_label)}</code>（前波段幅 {sig.swing_range_pct:.2f}%）",
            "",
            f"<b>【📌 挂单区】</b>（现价 <code>{fmt_price(sig.current_price, dec)}</code>）",
            f"├─ <b>挂{dir_cn}点位</b>：<code>{fmt_price(sig.entry_price, dec)}</code>",
            f"├─ <b>标记价止损</b>：<code>{fmt_price(sig.sl, dec)}</code>  <i>({'+' if is_short else '-'}{sig.sl_pct:.2f}% ｜ 建议安全逐仓 {sig.safe_leverage}x)</i>",
            f"├─ <b>止盈 TP1</b>：<code>{fmt_price(sig.tp1, dec)}</code>  <i>(1:{sig.rr_tp1:.2f} ｜ 平50%+移无损保本)</i>",
            f"└─ <b>止盈 TP2</b>：<code>{fmt_price(sig.tp2, dec)}</code>  <i>(1:{sig.rr_tp2:.2f} ｜ 尾仓博弈)</i>",
            "",
            "<b>【📐 斐波那契锚点】</b>（严格已收盘 K 线）",
            f"• 0% 起点 <code>{fmt_price(sig.swing_0_price, dec)}</code> → 100% 终点 <code>{fmt_price(sig.swing_1_price, dec)}</code>",
            f"• 扩展位 <code>{fmt_price(sig.fib_trigger_price, dec)}</code> ~ <code>{fmt_price(sig.fib_ext_price, dec)}</code>",
            f"• <b>大盘参考</b>：{_esc(btc_label or '无宏观硬拦截（三段盲测全绿版）')}",
            "",
            f"📌 <i>止损必选「标记价格」｜仅作观察参考，手动执行｜🕒 {_esc(sig.scan_time_bj)}</i>",
        ]
        return "\n".join(lines)

    @staticmethod
    def format_channel_vwap_long_caption(
        item: Dict[str, Any],
        btc_label: str = "",
        pa_confluence_note: str = "",
    ) -> str:
        """渲染 V2.6 私人信号频道 L1 精选 VWAP 回踩低多作战卡（纯数字 code，支持图文发送）。"""
        dec = int(item.get("decimals") or 4)
        cur_p = float(item["price"])
        ep = min(float(item["entry_high"]), cur_p * 0.997)
        sl = float(item["sl"])
        tp1 = float(item["tp1"])
        tp2 = float(item["tp2"])
        sl_pct = round((ep - sl) / ep * 100.0, 2) if ep > 0 else float(item.get("sl_pct") or 3.5)
        rr1 = round((tp1 - ep) / (ep - sl), 2) if ep > sl else float(item.get("rr") or 1.5)
        rr2 = round((tp2 - ep) / (ep - sl), 2) if ep > sl else round(rr1 * 1.45, 2)
        safe_lev = max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / max(sl_pct, 1.0))))
        now_short = datetime.now(config.BEIJING_TZ).strftime("%H:%M:%S UTC+8")

        lines = [
            f"🟢 <b>V2.6 L1精选低多｜{_esc(item['symbol'])}</b>  <b>4H Alpha {float(item['alpha_4h_pct']):+.1f}%</b>",
            f"🏷️ <b>VWAP/MA10 顺势回踩（4H>MA20）</b> ｜ 24h <b>{float(item['change_24h_pct']):+.1f}%</b>",
        ]
        if pa_confluence_note:
            lines.append(f"🧩 <b>{_esc(pa_confluence_note)}</b>")
        lines.extend(
            [
                "",
                f"<b>【🎯 挂单区】</b>（现价 <code>{fmt_price(cur_p, dec)}</code>）",
                f"├─ <b>挂多点位</b>：<code>{fmt_price(ep, dec)}</code>  <i>(回踩区 <code>{fmt_price(float(item['entry_low']), dec)}</code>~<code>{fmt_price(float(item['entry_high']), dec)}</code>)</i>",
                f"├─ <b>标记价止损</b>：<code>{fmt_price(sl, dec)}</code>  <i>(-{sl_pct:.2f}% ｜ 建议安全逐仓 {safe_lev}x)</i>",
                f"├─ <b>止盈 TP1</b>：<code>{fmt_price(tp1, dec)}</code>  <i>(1:{rr1:.2f} ｜ 平50%+移无损保本)</i>",
                f"└─ <b>止盈 TP2</b>：<code>{fmt_price(tp2, dec)}</code>  <i>(1:{rr2:.2f} ｜ 尾仓博弈)</i>",
                "",
                "<b>【🔬 现货与风控】</b>",
                f"• <b>现货承接</b>：{float(item['spot_vol_m']):.2f}M ｜ 合约额 {float(item['fut_vol_m']):.1f}M ｜ 费率 {float(item['funding_pct']):+.4f}%",
                f"• <b>大盘状态</b>：{_esc(btc_label or '正常')}",
                "",
                f"📌 <i>止损必选「标记价格」｜🕒 {_esc(now_short)}</i>",
            ]
        )
        text = "\n".join(lines)
        if len(_strip_html(text)) > TelegramNotifier.MAX_CAPTION_LEN:
            return _esc(_strip_html(text)[: TelegramNotifier.MAX_CAPTION_LEN - 3] + "...")
        return text

    @staticmethod
    def format_holds_report(
        snapshot: AccountSyncSnapshot,
        market_info: Optional[Dict[str, Dict[str, Any]]] = None,
        pos_analytics: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> str:
        """渲染 /holds 实时同步自 Bitget 的真实持仓、智能算账、无损保本位与止损体检表（纯数字 code）。"""
        info_map = market_info or {}
        ana_map = pos_analytics or {}
        if not snapshot.configured:
            return (
                "🛡 <b>Bitget 实盘持仓与止损体检表</b>\n\n"
                "⚠️ 尚未配置 Bitget 只读 API 凭证，请在本地 .env 中配置后重启。"
            )
        if not snapshot.ok:
            return (
                "🛡 <b>Bitget 实盘持仓与止损体检表</b>\n"
                f"🕒 <i>{_esc(snapshot.synced_at_bj)}</i>\n\n"
                f"🔴 <b>Bitget 只读同步异常</b>\n"
                f"├─ 错误码：<b>{_esc(snapshot.error_code)}</b>\n"
                f"└─ 原因：{_esc(snapshot.error_msg)}\n\n"
                "<i>提示：请核对 API 权限（合约持仓只读、合约订单只读）、口令或 IP 限制；公共行情雷达仍在正常运行。</i>"
            )

        pos_cnt = len(snapshot.positions)
        ord_cnt = len(snapshot.open_pending_orders)
        sl_cnt = snapshot.sl_covered_count

        lines = [
            "🛡 <b>Bitget 实盘持仓与智能算账体检表</b>",
            f"🕒 <i>{_esc(snapshot.synced_at_bj)}</i>",
            f"📊 <b>总览</b>：当前持仓 <code>{pos_cnt}</code> 个 ｜ 未成交委托 <code>{ord_cnt}</code> 个 ｜ 止损覆盖 <code>{sl_cnt}</code>/{pos_cnt}",
            "",
        ]

        if snapshot.positions:
            lines.append("<b>【📌 实时持仓与算账】</b>")
            short_cnt = sum(1 for p in snapshot.positions if p.hold_side == "short")
            long_cnt = sum(1 for p in snapshot.positions if p.hold_side == "long")
            for idx, p in enumerate(snapshot.positions, start=1):
                ana = ana_map.get(p.pos_uid, {})
                m_info = info_map.get(p.symbol, {})
                ref_p = p.entry_price if p.entry_price > 0 else p.mark_price
                dec = int(
                    ana.get("dec")
                    or m_info.get("price_decimals")
                    or infer_price_decimals(ref_p if ref_p > 0 else 1.0)
                )
                side_tag = "🔴空单" if p.hold_side == "short" else "🟢多单"
                is_crossed = p.margin_mode.lower() in ("crossed", "cross")
                mode_cn = "逐仓" if p.margin_mode == "isolated" else ("全仓" if is_crossed else p.margin_mode or "-")
                lev_str = f"{p.leverage}x" if p.leverage else ""
                pnl_emoji = "🟢" if p.unrealized_pnl >= 0 else "🔴"

                lines.append(
                    f"{idx}. <b>{_esc(p.symbol)}</b> [{side_tag} {lev_str} {mode_cn}] ｜ {pnl_emoji} <b>{p.unrealized_pnl:+.2f}U</b> ({p.pnl_pct:+.2f}%)"
                )
                if ana.get("is_cross_risk"):
                    lines.append("   ├─ ⚠️ <b>检测到全仓模式，极薄盘建议尽快切回逐仓防连坐</b>")

                be_price = float(
                    ana.get("breakeven_price")
                    or (
                        p.entry_price * (1.0 - config.BREAKEVEN_FEE_RATIO)
                        if p.hold_side == "short"
                        else p.entry_price * (1.0 + config.BREAKEVEN_FEE_RATIO)
                    )
                )
                liq_str = f"<code>{fmt_price(p.liq_price, dec)}</code>" if p.liq_price > 0 else "无"
                lines.append(
                    f"   ├─ 数量 <code>{format_coin_qty(p.size)}</code> ｜ 均价 <code>{fmt_price(p.entry_price, dec)}</code> ｜ 标记 <code>{fmt_price(p.mark_price, dec)}</code>"
                )
                lines.append(
                    f"   ├─ 无损保本 <code>{fmt_price(be_price, dec)}</code> <i>(含0.12%费)</i> ｜ 强平 {liq_str}"
                )

                # 止损与真实硬损算账
                sl_loss_note = ""
                if ana.get("sl_is_locked_profit") and ana.get("est_sl_pnl_usdt") is not None:
                    sl_loss_note = f" ｜ 预计锁盈 +{abs(float(ana['est_sl_pnl_usdt'])):.2f}U"
                elif ana.get("est_sl_loss_usdt") is not None:
                    sl_loss_note = f" ｜ 预计硬损 -{float(ana['est_sl_loss_usdt']):.2f}U"

                if p.has_sl:
                    sl_p = p.primary_sl_price
                    sl_val = f"<code>{fmt_price(sl_p, dec)}</code>" if sl_p > 0 else "移动止损"
                    if p.has_fill_price_sl:
                        sl_status = f"⚠️ 实盘止损 {sl_val} (最新价·建议改标记价){sl_loss_note}"
                    else:
                        sl_status = f"✅ 实盘止损 {sl_val} (标记价){sl_loss_note}"
                else:
                    eff_sl = float(ana.get("effective_sl") or 0.0)
                    if eff_sl > 0:
                        sl_status = f"🚨 未挂止损（{ana.get('sl_src', '参考止损')} <code>{fmt_price(eff_sl, dec)}</code>{sl_loss_note}）"
                    else:
                        sl_status = "🚨 未检测到止损单（请立即补挂！）"
                lines.append(f"   ├─ 风控：{sl_status}")

                # 分模式 TP1 预计盈利 & 真实盈亏比
                ref_tp1 = float(ana.get("ref_tp1") or 0.0)
                tp1_src = str(ana.get("tp1_src") or "TP1")
                if ref_tp1 > 0:
                    meta_bits: List[str] = []
                    if ana.get("est_tp1_profit_usdt") is not None:
                        meta_bits.append(f"预计 {float(ana['est_tp1_profit_usdt']):+.2f}U")
                    if ana.get("real_rr") is not None:
                        meta_bits.append(f"真实RR 1:{float(ana['real_rr']):.2f}")
                    if p.primary_tp_price > 0 and tp1_src != "实盘止盈":
                        meta_bits.append(f"实盘止盈 {fmt_price(p.primary_tp_price, dec)}")
                    meta_txt = f" <i>({' ｜ '.join(meta_bits)})</i>" if meta_bits else ""
                    lines.append(
                        f"   ├─ 目标：{tp1_src} <code>{fmt_price(ref_tp1, dec)}</code>{meta_txt}"
                    )
                elif p.primary_tp_price > 0:
                    lines.append(
                        f"   ├─ 目标：实盘止盈 <code>{fmt_price(p.primary_tp_price, dec)}</code>"
                    )

                if ana.get("is_manual_fallback"):
                    lines.append(
                        f"   ├─ 参考结构：止损 <code>{fmt_price(ana['manual_struct_sl'], dec)}</code> ｜ TP1 <code>{fmt_price(ana['manual_struct_tp1'], dec)}</code>"
                    )
                if ana.get("low_rr_warn"):
                    lines.append(f"   ├─ {ana['low_rr_warn']}")
                if ana.get("should_warn_cancel_batch2"):
                    lines.append("   ├─ 🧹 已走出明显浮盈，可检查是否撤销未成交的第二批挂单防反抽补仓")

                # 15m OI 与资金费率
                if m_info:
                    oi15 = m_info.get("oi_15m_surge_pct")
                    oi_str = f"15m OI {oi15:+.1f}%" if oi15 is not None else "15m OI 采样中"
                    fund_pct = m_info.get("funding_pct")
                    fund_str = f"费率 {fund_pct:+.4f}%" if fund_pct is not None else "费率 N/A"
                    lines.append(f"   └─ 盘面：{oi_str} ｜ {fund_str}")
                else:
                    lines.append("   └─ 盘面：自动盯盘运行中")
                lines.append("")

            if short_cnt >= config.CORRELATED_POS_THRESHOLD or long_cnt >= config.CORRELATED_POS_THRESHOLD:
                lines.append("⚠️ <b>敞口提示</b>：同方向持仓 ≥ 3 个，请注意大盘共振反抽联动风险。")
                lines.append("")
        else:
            lines.append("<b>【📌 实时持仓与算账】</b>")
            lines.append("当前无持仓。")
            lines.append("")

        if snapshot.open_pending_orders:
            lines.append("<b>【⏳ 未成交开仓委托】</b>")
            for idx, o in enumerate(snapshot.open_pending_orders[:10], start=1):
                m_info = info_map.get(o.symbol, {})
                dec = int(
                    m_info.get("price_decimals")
                    or infer_price_decimals(o.price if o.price > 0 else 1.0)
                )
                dir_tag = "挂空" if o.open_direction == "short" else "挂多"
                cur_p = float(m_info.get("price", 0.0) or 0.0)
                dist_str = ""
                if cur_p > 0 and o.price > 0:
                    dist_pct = (o.price - cur_p) / cur_p * 100.0
                    dist_str = f"（距现价 {dist_pct:+.1f}%）"
                lines.append(
                    f"{idx}. <b>{_esc(o.symbol)}</b> [{dir_tag}] 价 <code>{fmt_price(o.price, dec)}</code> ｜ 量 <code>{format_coin_qty(o.size)}</code>{dist_str}"
                )
            lines.append("")
        else:
            lines.append("<b>【⏳ 未成交开仓委托】</b>")
            lines.append("当前无未成交开仓限价单。")
            lines.append("")

        lines.append("📌 <i>仅调用 Bitget 只读查询接口，每 45 秒静默同步一次；单击数字即可精准复制。</i>")
        return "\n".join(lines)

    @staticmethod
    def format_paper_report(dashboard: Dict[str, Any]) -> str:
        """渲染 /paper 真实行情模拟实盘 Telegram 作战面板（纯数字 code + 静默点位对照）。"""
        now_bj = str(dashboard.get("now_bj") or "")
        now_ms = int(dashboard.get("now_ms") or 0)
        macro = dashboard.get("macro") or {}
        m = dashboard.get("main") or {}
        comparisons = dashboard.get("comparisons") or []

        created_ts = int(m.get("created_at") or 0)
        run_days = max(0.0, ((now_ms / 1000.0) - created_ts) / 86400.0) if (created_ts > 0 and now_ms > 0) else 0.0
        active_cnt = len(m.get("open_orders") or []) + len(m.get("pending_orders") or [])
        btc_skips = int(m.get("skipped_btc_pump") or 0) + int(m.get("skipped_btc_bull") or 0)
        dup_skips = int(m.get("skipped_dup_sym") or 0)
        conc_skips = int(m.get("skipped_max_conc") or 0)
        pnl_emoji = "🟢" if float(m.get("total_pnl_usdt") or 0.0) >= 0 else "🔴"
        friction_u = float(m.get("total_fees") or 0.0) + float(m.get("total_slip") or 0.0)

        lines = [
            "🧪 <b>模拟实盘作战面板（V2.6｜50%TP1+保本TP2 · 组合C顺势双核）</b>",
            f"🕒 <i>{_esc(now_bj)}</i> ｜ 已运行 <code>{run_days:.1f}</code> 天",
            "",
            "<b>【💰 V2.6 主仓·玩法A总览】</b>（VWAP低多+雷达空 ｜ 10U硬损≤15x ｜ 50%TP1移保本博TP2）",
            f"├─ 资金净值：<code>{float(m.get('initial_balance', 1000.0)):.2f}</code> U → {pnl_emoji} <b><code>{float(m.get('equity_usdt', 1000.0)):.2f}</code> U</b> (<b>{float(m.get('total_pnl_pct', 0.0)):+.2f}%</b>)",
            f"├─ 收益拆分：总净盈亏 <b>{float(m.get('total_pnl_usdt', 0.0)):+.2f}U</b> ｜ 浮盈亏 {float(m.get('unrealized_pnl_usdt', 0.0)):+.2f}U ｜ 累计净R <b>{float(m.get('net_r', 0.0)):+.2f}R</b>",
            f"├─ 战绩统计：已平 <code>{int(m.get('closed_count', 0))}</code> 笔（<b>{int(m.get('wins', 0))}胜 / {int(m.get('losses', 0))}负</b>，胜率 <code>{float(m.get('win_rate', 0.0)):.1f}</code>%，PF <code>{float(m.get('pf', 0.0)):.2f}</code>）",
            f"├─ 多空拆分：🔴空 <b>{int(m.get('short_wins', 0))}胜/{int(m.get('short_losses', 0))}负</b> ({float(m.get('short_net_r', 0.0)):+.2f}R) ｜ 🟢多 <b>{int(m.get('long_wins', 0))}胜/{int(m.get('long_losses', 0))}负</b> ({float(m.get('long_net_r', 0.0)):+.2f}R)",
            f"├─ 回撤摩擦：最大回撤 <code>{float(m.get('max_drawdown_pct', 0.0)):.2f}</code>% ｜ 费滑 <code>{friction_u:.2f}</code>U ｜ 资金费 {float(m.get('total_funding', 0.0)):+.2f}U",
            f"└─ 并发拦截：活跃 <code>{active_cnt}</code>/{int(m.get('max_concurrent', 4))} (单向≤{int(m.get('max_per_side', 3))}) ｜ 撤单 <code>{int(m.get('canceled_count', 0))}</code> ｜ 急刹车/BTC拦 <code>{btc_skips}</code> ｜ 防重/满额 <code>{dup_skips + conc_skips}</code>",
            "",
            "<b>【🛡 BTC 宏观参考】</b>",
            f"├─ 当前状态：{_esc(macro.get('status_label') or '检测中')}",
        ]
        prev_c = float(macro.get("prev_1d_close") or 0.0)
        prev_m = float(macro.get("prev_1d_ma20") or 0.0)
        if prev_c > 0 and prev_m > 0:
            bull_line = prev_m * config.PAPER_BTC_MACRO_BULL_MULT
            bear_line = prev_m * config.PAPER_BTC_MACRO_BEAR_MULT
            lines.append(
                f"└─ 日线锚点：前收 <code>{prev_c:.1f}</code> ｜ 多头线 <code>{bull_line:.1f}</code> ｜ 空头线 <code>{bear_line:.1f}</code>"
            )
        else:
            lines.append("└─ 日线锚点：正在初始化 BTC 1D MA20...")

        # 当前模拟持仓
        lines.append("")
        lines.append("<b>【📌 当前模拟持仓】</b>")
        open_orders = m.get("open_orders") or []
        if open_orders:
            for idx, o in enumerate(open_orders, start=1):
                dec = int(o.get("price_decimals") or 4)
                upnl = float(o.get("upnl_usdt") or 0.0)
                upnl_pct = float(o.get("upnl_pct") or 0.0)
                u_emoji = "🟢" if upnl >= 0 else "🔴"
                side_lbl = "🔴空单" if str(o.get("side") or "short").lower() == "short" else "🟢多单"
                be_tag = (
                    "·已TP1保本博TP2"
                    if int(o.get("tp1_hit") or 0) == 1
                    else ("·已+0.8R保本" if int(o.get("be_moved") or 0) == 1 else "")
                )
                lines.append(
                    f"{idx}. <b>{_esc(o['symbol'])}</b> [{side_lbl}{be_tag}] ｜ {u_emoji} <b>{upnl:+.2f}U</b> ({upnl_pct:+.2f}%)"
                )
                lines.append(
                    f"   ├─ 均价 <code>{fmt_price(float(o['entry_price']), dec)}</code> ｜ 现价 <code>{fmt_price(float(o['cur_price']), dec)}</code> ｜ 量 <code>{format_coin_qty(float(o['remaining_qty']))}</code>"
                )
                lines.append(
                    f"   └─ 止损 <code>{fmt_price(float(o['current_sl']), dec)}</code> ｜ TP1 <code>{fmt_price(float(o['tp1_price']), dec)}</code> ｜ 资金费 {float(o.get('funding_pnl_usdt') or 0.0):+.2f}U"
                )
        else:
            lines.append("当前无模拟持仓（等待多/空信号触发接针）。")

        # 当前未成交模拟挂单
        lines.append("")
        lines.append("<b>【⏳ 未成交模拟挂单】</b>（单批最佳位 · 单币互斥 · 6h撤单）")
        pending_orders = m.get("pending_orders") or []
        if pending_orders:
            for idx, o in enumerate(pending_orders, start=1):
                dec = int(o.get("price_decimals") or 4)
                rem_min = max(0, int((int(o.get("expires_at_ms") or 0) - now_ms) / 60_000)) if now_ms > 0 else 0
                rh, rm = divmod(rem_min, 60)
                side_tag = "挂空" if str(o.get("side") or "short").lower() == "short" else "挂多"
                dist_str = f"距现价 {float(o.get('dist_pct') or 0.0):+.1f}%" if float(o.get("cur_price") or 0.0) > 0 else ""
                lines.append(
                    f"{idx}. <b>{_esc(o['symbol'])}</b> [{side_tag}] 价 <code>{fmt_price(float(o['entry_price']), dec)}</code> ({dist_str}) ｜ SL <code>{fmt_price(float(o['sl_price']), dec)}</code> ｜ TP1 <code>{fmt_price(float(o['tp1_price']), dec)}</code> ｜ 剩 {rh}h{rm:02d}m"
                )
        else:
            lines.append("当前无未成交模拟挂单。")

        # 最近 5 笔平仓明细
        recent_closed = m.get("recent_closed") or []
        if recent_closed:
            lines.append("")
            lines.append("<b>【🧾 最近 5 笔平仓明细】</b>")
            reason_short = {
                "TP1_FULL": "✅TP1全平",
                "TP2_FULL": "✅TP1+TP2全胜",
                "TP1_THEN_BE": "🟢TP1半仓+保本",
                "EARLY_BE_EXIT": "🟡+0.8R保本",
                "TP1_TP2": "✅TP1+TP2",
                "TP1_BE": "🟡TP1保本",
                "SL": "❌止损SL",
                "LIQUIDATED": "💥逐仓爆仓",
                "TIMEOUT_48H": "⌛48h超时",
            }
            for r in recent_closed:
                dt_str = datetime.fromtimestamp(
                    int(r["closed_at_ms"]) / 1000.0, tz=config.BEIJING_TZ
                ).strftime("%m-%d %H:%M")
                r_lbl = reason_short.get(str(r["close_reason"]), str(r["close_reason"]))
                s_tag = "空" if str(r.get("side") or "short").lower() == "short" else "多"
                lines.append(
                    f"• {dt_str} <b>{_esc(r['symbol'])}</b>({s_tag}) ｜ {r_lbl} ｜ <b>{float(r['net_pnl_usdt']):+.2f}U</b> ({float(r['net_r']):+.2f}R)"
                )

        # V2.6 实盘对照组（+0.8R提前保本 / TP1全平 / 纯空 / 纯低多 / 20x真强平）
        if comparisons:
            lines.append("")
            lines.append("<b>【🔬 V2.6 出场机制与玩法实时对照】</b>")
            for cmp_acc in comparisons:
                liq_note = (
                    f" 💥爆{int(cmp_acc.get('liq_count') or 0)}"
                    if cmp_acc.get("sizing_mode") == "margin_max_lev"
                    else ""
                )
                lines.append(
                    f"• <b>{_esc(cmp_acc['short_name'])}</b>：<code>{float(cmp_acc['equity_usdt']):.2f}</code>U ｜ <b>{float(cmp_acc['net_r']):+.2f}R</b> ｜ {int(cmp_acc['closed_count'])}笔 (胜{float(cmp_acc['win_rate']):.0f}%{liq_note})"
                )

        lines.append("")
        lines.append("📌 <i>100% 真实公开行情模拟，0 资金风险、0 AI 额度消耗；随时点 /paper 刷新。</i>")
        return "\n".join(lines)

    @staticmethod
    def build_pa_top_keyboard(setups: List[Any]) -> Dict[str, Any]:
        rows: List[List[Dict[str, str]]] = []
        if setups:
            rows.append(
                [
                    {
                        "text": f"📐 #{idx} {_short_sym(s.symbol)} 画线图",
                        "callback_data": f"pa|{s.symbol}",
                    }
                    for idx, s in enumerate(setups[:3], start=1)
                ]
            )
        rows.append(
            [
                {"text": "🔄 刷新 PA/SMC", "callback_data": "pa_refresh"},
                {"text": "🗑 删掉这条", "callback_data": "del_msg"},
            ]
        )
        return {"inline_keyboard": rows}

    @staticmethod
    def format_pa_top(fetch_time_bj: str, btc_label: str, setups: List[Any]) -> str:
        """渲染 /pa 全市场 PA / SMC / AB=CD 自动画线精选 Top 3。"""
        lines = [
            "📐 <b>V2.6 PA / SMC / AB=CD 画线参考榜</b>（已加4H大势过滤 · 点按钮出画线图）",
            f"🕒 <i>{_esc(fetch_time_bj)}</i> ｜ 📊 {_esc(btc_label)}",
            "",
        ]
        if not setups:
            lines.append(
                "当前全市场暂未扫到同时满足高分共振的 SMC/PA/AB=CD Setup；你也可以直接发送 /pa 币名（如 /pa RIVER ）对任意币种实时画线体检。"
            )
            return "\n".join(lines)

        medal = {1: "🥇", 2: "🥈", 3: "🥉"}
        for idx, s in enumerate(setups, start=1):
            dec = int(s.price_decimals)
            dir_tag = "🟢多" if s.direction == "long" else "🔴空"
            lines.append(
                f"{medal.get(idx, f'{idx}.')} <b>{_esc(s.symbol)}</b> [{dir_tag}·<b>{s.score}分</b>] ｜ <b>{_esc(s.pattern_label_cn)}</b>"
            )
            lines.append(
                f"   ├─ 现价 <code>{fmt_price(s.price, dec)}</code> ｜ 挂单 <code>{fmt_price(s.entry_price, dec)}</code> ｜ 安全杠杆 <b>{s.safe_leverage}x</b>"
            )
            lines.append(
                f"   ├─ 止损 <code>{fmt_price(s.sl, dec)}</code> (-{s.sl_pct:.1f}%) ｜ TP1 <code>{fmt_price(s.tp1, dec)}</code> (1:{s.rr_tp1:.2f}) ｜ TP2 <code>{fmt_price(s.tp2, dec)}</code>"
            )
            tag_str = " ｜ ".join(s.tags[:4]) if s.tags else "PA结构共振"
            lines.append(f"   └─ <i>{_esc(tag_str)}</i>")
            lines.append("")

        lines.append("📌 <i>点击下方按钮立刻生成含趋势线/MSS/OB/AB=CD 自动画线双拼图；纯数字单击复制。</i>")
        return "\n".join(lines)

    @staticmethod
    def format_pa_single_caption(
        setup: Any,
        extra_methods: Optional[List[str]] = None,
        overlap_note: str = "",
    ) -> str:
        """渲染 /pa 币名 及私人频道多策略共振自动画线图的 HTML 富文本作战卡（纯数字 code）。"""
        dec = int(setup.price_decimals)
        dir_cn = "🟢 做多 Setup" if setup.direction == "long" else "🔴 做空 Setup"
        all_methods = list(getattr(setup, "confluence_methods", []) or [])
        for em in (extra_methods or []):
            if em and em not in all_methods:
                all_methods.append(em)
        conf_n = len(all_methods)

        if conf_n >= 3:
            hdr_badge = f"🔥👑 超级共振({conf_n}重方法重叠)"
        elif conf_n == 2:
            hdr_badge = "🔥 双重共振(2重方法重叠)"
        else:
            hdr_badge = "📐 PA/SMC自动画线"

        lines = [
            f"<b>{hdr_badge}｜{_esc(setup.symbol)}</b>  <b>{setup.score}分</b>",
            f"🏷️ <b>{_esc(setup.pattern_label_cn)}</b> ｜ {dir_cn} ｜ 24h <b>{setup.change_24h_pct:+.1f}%</b>",
        ]
        if all_methods:
            spread_val = float(getattr(setup, "entry_spread_pct", 0.0) or 0.0)
            ov_txt = overlap_note or (
                f"（点位重合差 {spread_val:.1f}%）" if (conf_n >= 2 and spread_val > 0) else ""
            )
            lines.append(
                f"🧩 <b>重叠流派</b>：{_esc(' + '.join(all_methods))}{_esc(ov_txt)}"
            )
        lines.extend(
            [
                "",
                f"<b>【🎯 挂单区】</b>（现价 <code>{fmt_price(setup.price, dec)}</code>）",
            ]
        )
        if setup.has_plan:
            lines.extend(
                [
                    f"├─ <b>最佳挂单</b>：<code>{fmt_price(setup.entry_price, dec)}</code>  <i>(建议最大安全逐仓 {setup.safe_leverage}x)</i>",
                    f"├─ <b>标记价止损</b>：<code>{fmt_price(setup.sl, dec)}</code>  <i>(-{setup.sl_pct:.2f}%)</i>",
                    f"├─ <b>止盈 TP1</b>：<code>{fmt_price(setup.tp1, dec)}</code>  <i>(盈亏比 1:{setup.rr_tp1:.2f})</i>",
                    f"└─ <b>止盈 TP2</b>：<code>{fmt_price(setup.tp2, dec)}</code>  <i>(盈亏比 1:{setup.rr_tp2:.2f})</i>",
                ]
            )
        else:
            lines.append("└─ ⏳ 当前暂无高胜率 PA/SMC 挂单共振，图中已标注最新 1H 拐点与 EMA20/50/200。")

        geo_items: List[str] = []
        if setup.trendline_1h is not None:
            geo_items.append(f"上升趋势线支撑 {fmt_price(setup.trendline_1h[3], dec)}")
        if setup.neckline_1h is not None:
            geo_items.append(f"三角颈线 {fmt_price(setup.neckline_1h[1], dec)}")
        if setup.mss_line_1h is not None:
            geo_items.append(f"MSS {fmt_price(setup.mss_line_1h[1], dec)}")
        if setup.ob_box_1h is not None:
            geo_items.append(f"OB {fmt_price(setup.ob_box_1h[1], dec)}~{fmt_price(setup.ob_box_1h[2], dec)}")
        if setup.abcd_1h is not None:
            geo_items.append(f"AB=CD目标D {fmt_price(float(setup.abcd_1h['D_100']), dec)} (回撤{setup.abcd_1h['retrace']:.2f})")

        lines.extend(
            [
                "",
                "<b>【🔬 自动画线与结构识别】</b>",
                f"• <b>几何</b>：{_esc(' ｜ '.join(geo_items) if geo_items else '仅基础均线与拐点骨架')}",
                f"• <b>特征</b>：{_esc(' ｜ '.join(setup.tags) if setup.tags else '观察中')}",
                f"• <b>要点</b>：{_esc('；'.join(setup.summary_notes) if setup.summary_notes else '顺大趋势等待结构确认')}",
                "",
                f"📌 <i>止损必选「标记价格」｜🕒 {_esc(setup.scan_time_bj)}</i>",
            ]
        )
        text = "\n".join(lines)
        if len(_strip_html(text)) > TelegramNotifier.MAX_CAPTION_LEN:
            plain = _strip_html(text)[: TelegramNotifier.MAX_CAPTION_LEN - 3] + "..."
            return _esc(plain)
        return text

    def send_photo_caption(
        self,
        caption: str,
        image_bytes: bytes,
        filename: str = "chart.png",
        chat_id: Optional[str] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """通用 HTML 图文发送方法（供 /pa 自动画线双拼图使用）。"""
        target_chat = (chat_id or self.chat_id).strip()
        if not self.bot_token or not target_chat:
            raise ValueError("未配置 TELEGRAM_BOT_TOKEN 或目标 Chat ID")
        data: Dict[str, Any] = {
            "chat_id": target_chat,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        resp = self.session.post(
            f"{self._api_base}/sendPhoto",
            data=data,
            files={"photo": (filename, image_bytes, "image/png")},
            timeout=self.timeout,
        )
        if resp.status_code == 400:
            data.pop("parse_mode", None)
            data["caption"] = _strip_html(caption)[: self.MAX_CAPTION_LEN]
            resp = self.session.post(
                f"{self._api_base}/sendPhoto",
                data=data,
                files={"photo": (filename, image_bytes, "image/png")},
                timeout=self.timeout,
            )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("ok"):
            result = payload.get("result") or {}
            return int(result["message_id"]) if "message_id" in result else None
        raise RuntimeError(f"Telegram sendPhoto 返回失败: {config.redact_sensitive(payload)}")

    # ==================== 发送通道（返回 message_id + 静音回复 + HTML 降级） ====================

    def send_text(
        self,
        text: str,
        chat_id: Optional[str] = None,
        parse_mode: Optional[str] = "HTML",
        reply_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        disable_notification: bool = False,
    ) -> Optional[int]:
        target_chat = (chat_id or self.chat_id).strip()
        if not self.bot_token or not target_chat:
            raise ValueError("未配置 TELEGRAM_BOT_TOKEN 或目标 Chat/Channel ID，请检查 .env")

        data: Dict[str, Any] = {
            "chat_id": target_chat,
            "text": text,
        }
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        if reply_to_message_id is not None:
            data["reply_to_message_id"] = int(reply_to_message_id)
        if disable_notification:
            data["disable_notification"] = "true"

        resp = self.session.post(
            f"{self._api_base}/sendMessage",
            data=data,
            timeout=self.timeout,
        )
        if resp.status_code == 400 and parse_mode:
            print(
                f"[WARN] sendMessage HTML 解析异常({config.redact_sensitive(resp.text[:160])})，自动降级纯文字重发..."
            )
            data.pop("parse_mode", None)
            data["text"] = _strip_html(text)
            resp = self.session.post(
                f"{self._api_base}/sendMessage",
                data=data,
                timeout=self.timeout,
            )

        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram sendMessage 失败: {config.redact_sensitive(payload)}")
        result = payload.get("result") or {}
        return int(result["message_id"]) if "message_id" in result else None

    def send_signal(
        self,
        signal: CandidateSignal,
        image_bytes: Optional[bytes] = None,
        chat_id: Optional[str] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
        include_delete: bool = False,
    ) -> Optional[int]:
        target_chat = (chat_id or self.chat_id).strip()
        if not self.bot_token or not target_chat:
            raise ValueError("未配置 TELEGRAM_BOT_TOKEN 或目标 Chat/Channel ID，请检查 .env")

        caption = self.format_caption(signal)
        markup = (
            reply_markup
            if reply_markup is not None
            else self.build_signal_keyboard(signal, include_delete=include_delete)
        )

        if not image_bytes:
            return self.send_text(
                caption, chat_id=target_chat, parse_mode="HTML", reply_markup=markup
            )

        data: Dict[str, Any] = {
            "chat_id": target_chat,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if markup is not None:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)

        try:
            resp = self.session.post(
                f"{self._api_base}/sendPhoto",
                data=data,
                files={
                    "photo": (f"{signal.symbol}_radar.png", image_bytes, "image/png"),
                },
                timeout=self.timeout,
            )
            if resp.status_code == 400:
                print(
                    f"[WARN] sendPhoto HTML 解析异常({config.redact_sensitive(resp.text[:160])})，降级纯文字 Caption 重试..."
                )
                data.pop("parse_mode", None)
                data["caption"] = _strip_html(caption)[: self.MAX_CAPTION_LEN]
                resp = self.session.post(
                    f"{self._api_base}/sendPhoto",
                    data=data,
                    files={
                        "photo": (f"{signal.symbol}_radar.png", image_bytes, "image/png"),
                    },
                    timeout=self.timeout,
                )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("ok"):
                result = payload.get("result") or {}
                return int(result["message_id"]) if "message_id" in result else None
            raise RuntimeError(f"Telegram sendPhoto 返回失败: {config.redact_sensitive(payload)}")
        except requests.exceptions.RequestException:
            raise
        except Exception as exc:
            print(f"[WARN] sendPhoto 失败（{config.redact_sensitive(exc)}），自动降级为纯文字推送...")
            return self.send_text(
                caption, chat_id=target_chat, parse_mode="HTML", reply_markup=markup
            )
