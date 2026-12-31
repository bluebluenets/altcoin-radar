"""
V2.5.1 Bitget 只读实盘自动同步与智能算账保姆模块（position_monitor.py）：
- 后台每 45 秒静默调用 Bitget V2 只读 API 同步真实持仓、未成交开仓挂单与止盈止损计划单
- 仅将高优先级实盘风控预警推送至私人信号频道（SIGNAL_CHANNEL_ID），通过 SQLite bitget_alert_dedup 严格去重：
  1) 全仓模式防呆告警：全仓(crossed) + 极薄盘/高波动山寨 -> 立即去重提醒切回逐仓防连坐
  2) 真实持仓重算硬损与真实盈亏比：保留原结构 SL 不动，优先用实盘止损单计算预计硬损(USDT)与真实 RR，低于 1:1 标黄提示
  3) 一键复制精准无损保本位：按真实均价计入 0.12% 双边手续费（空单 *0.9988 / 多单 *1.0012），独立 <code> 输出
  4) 分模式 TP1 参考微调与预期盈利：Mode C 按真实均价微调 TP1，Mode A/B 保持原结构 TP1 不动，直接算出预计盈利(USDT)
  5) 单批浮盈撤单提醒 & 非信号手动单兜底：部分成交且浮盈达 TP1 进度 >= 50% 提醒撤第二批挂单；非信号手动单自动拉取 15m/1H 给出参考结构止损/TP1
  6) 漏挂止损 / 最新价触发提醒 / 同向 >= 3 敞口 / 15m OI >= 10% / 逼近 TP1·SL / 费率恶化 / 过期挂单提醒 / 平仓自动移除
- 所有价格统一走合约精度 fmt_price()，严禁任何写/交易接口调用
"""

from __future__ import annotations

import html
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import config
from bitget_client import (
    AccountSyncSnapshot,
    BitgetPublicClient,
    BitgetReadOnlyClient,
    SyncedPendingOrder,
    SyncedPosition,
)
from notifier import TelegramNotifier
from storage import RadarStorage
from strategy import (
    add_indicators,
    fmt_price,
    format_coin_qty,
    infer_price_decimals,
    safe_float,
    to_beijing_naive,
)


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _bj_now_str() -> str:
    return datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")


class PositionMonitor:
    """Bitget V2 只读实盘自动同步与去重风控引擎（V2.5）。"""

    def __init__(
        self,
        storage: RadarStorage,
        stop_event: threading.Event,
        public_client: Optional[BitgetPublicClient] = None,
        notifier: Optional[TelegramNotifier] = None,
    ) -> None:
        self.storage = storage
        self.stop_event = stop_event
        self.public_client = public_client or BitgetPublicClient(proxy_url=config.PROXY_URL)
        self.ro_client = BitgetReadOnlyClient(
            public_client=self.public_client,
            proxy_url=config.PROXY_URL,
        )
        self.notifier = notifier or TelegramNotifier(
            bot_token=config.TELEGRAM_BOT_TOKEN,
            chat_id=config.TELEGRAM_CHAT_ID,
            proxy_url=config.PROXY_URL,
        )

        self._lock = threading.RLock()
        self._last_snapshot: Optional[AccountSyncSnapshot] = None
        self._last_market_info: Dict[str, Dict[str, Any]] = {}
        self._last_pos_analytics: Dict[str, Dict[str, Any]] = {}
        self._initialized: bool = False
        self._last_error_sig: str = ""

        # 合约价格精度缓存 & 轻量化缓存（防频繁请求 429）
        self._contracts_price_place: Dict[str, int] = {}
        self._contracts_cache_ts: float = 0.0
        self._manual_struct_cache: Dict[str, Tuple[float, Dict[str, float]]] = {}
        self._depth_min_side_cache: Dict[str, Tuple[float, float]] = {}

        # 实时状态追踪（平仓/撤单后自动清理）
        self._pos_first_seen: Dict[str, int] = {}
        self._pos_sl_missing_since: Dict[str, int] = {}
        self._pos_known_sizes: Dict[str, float] = {}
        self._prev_pending_orders: Dict[str, SyncedPendingOrder] = {}
        self._pending_first_price: Dict[str, float] = {}

    @staticmethod
    def format_sync_summary_line(snapshot: AccountSyncSnapshot) -> str:
        """生成脱敏状态摘要（严禁打印任何密钥或账户敏感明细）。"""
        if not snapshot.configured:
            return "未配置 Bitget 只读 API 凭证"
        if snapshot.ok:
            return (
                f"当前持仓 {len(snapshot.positions)} 个"
                f" / 未成交委托 {len(snapshot.open_pending_orders)} 个"
                f" / 止损覆盖 {snapshot.sl_covered_count} 个"
            )
        return f"认证/同步失败 (code={snapshot.error_code}): {snapshot.error_msg}"

    def get_last_snapshot(self) -> Tuple[Optional[AccountSyncSnapshot], Dict[str, Dict[str, Any]]]:
        with self._lock:
            return self._last_snapshot, dict(self._last_market_info)

    def get_last_pos_analytics(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._last_pos_analytics.items()}

    def _get_price_place(self, symbol: str) -> Optional[int]:
        """缓存 Bitget 合约 pricePlace，确保所有实盘价格均保留交易所完整精度。"""
        now = time.monotonic()
        if not self._contracts_price_place or (now - self._contracts_cache_ts) >= 3600.0:
            try:
                contracts = self.public_client.get_contracts()
                mapping: Dict[str, int] = {}
                for c in contracts:
                    sym = str(c.get("symbol", "")).upper()
                    pp = c.get("pricePlace")
                    if sym and pp not in (None, ""):
                        try:
                            mapping[sym] = int(pp)
                        except (TypeError, ValueError):
                            pass
                if mapping:
                    self._contracts_price_place = mapping
                    self._contracts_cache_ts = now
            except Exception:
                pass
        return self._contracts_price_place.get(symbol.upper())

    def _price_decimals(self, symbol: str, ref_price: float) -> int:
        p = ref_price if ref_price > 0 else 1.0
        return infer_price_decimals(p, self._get_price_place(symbol))

    def _get_cached_depth_min_side(self, symbol: str, current_price: float) -> Optional[float]:
        """仅对全仓山寨做按需 ±2% 深度核查（缓存 5 分钟，防限流）。"""
        sym = symbol.upper()
        now = time.monotonic()
        cached = self._depth_min_side_cache.get(sym)
        if cached and (now - cached[0]) < 300.0:
            return cached[1]
        if current_price <= 0:
            return None
        try:
            d = self.public_client.get_depth_range_usdt(
                sym, current_price=current_price, range_pct=config.DEPTH_RANGE_PCT
            )
            val = float(d.get("min_side_usdt", 0.0))
            self._depth_min_side_cache[sym] = (now, val)
            return val
        except Exception:
            return None

    def _find_matched_radar_signal(
        self, pos: SyncedPosition, server_now_ts: int
    ) -> Optional[Dict[str, Any]]:
        """
        匹配近期同方向雷达信号（仅空单匹配空单雷达；手动多单不误匹配，走非信号结构兜底）：
        优先匹配 signal_records（24h 内正式 S 级信号），其次回退 radar_snapshots（12h 内 /check·/top 结构）。
        """
        if pos.hold_side != "short":
            return None

        rec = self.storage.get_recent_signal_for_symbol(
            pos.symbol, max_age_hours=24.0, now_ts=server_now_ts, side="short"
        )
        snap = self.storage.get_recent_radar_snapshot(
            pos.symbol, max_age_hours=24.0, now_ts=server_now_ts
        )
        if rec is not None:
            merged = dict(rec)
            if not merged.get("setup_mode") and snap and snap.get("setup_mode"):
                merged["setup_mode"] = snap["setup_mode"]
            merged["is_ultra_thin"] = int(snap.get("is_ultra_thin", 0)) if snap else 0
            merged["_source"] = "signal"
            return merged

        snap_12h = self.storage.get_recent_radar_snapshot(
            pos.symbol, max_age_hours=12.0, now_ts=server_now_ts
        )
        if snap_12h is not None and float(snap_12h.get("sl") or 0.0) > 0:
            merged = dict(snap_12h)
            merged["_source"] = "snapshot"
            return merged
        return None

    def _compute_manual_structure_levels(
        self, pos: SyncedPosition
    ) -> Dict[str, float]:
        """
        非信号手动单兜底：拉取 15m/1H 近期波段高低点与 ATR(14)，给出参考结构止损与参考 TP1（缓存 15 分钟）。
        """
        uid = pos.pos_uid
        now = time.monotonic()
        cached = self._manual_struct_cache.get(uid)
        if cached and (now - cached[0]) < 900.0:
            return cached[1]

        entry = pos.entry_price if pos.entry_price > 0 else pos.mark_price
        if entry <= 0:
            return {"sl": 0.0, "tp1": 0.0, "atr_1h": 0.0}

        try:
            df_15m = add_indicators(
                to_beijing_naive(self.public_client.get_candles(pos.symbol, "15m", limit=40))
            )
            df_1h = add_indicators(
                to_beijing_naive(self.public_client.get_candles(pos.symbol, "1H", limit=36))
            )
            if df_15m.empty or df_1h.empty:
                return {"sl": 0.0, "tp1": 0.0, "atr_1h": 0.0}

            atr_1h = float(df_1h.iloc[-1]["ATR14"])
            if atr_1h <= 0:
                atr_1h = float(df_15m.iloc[-1]["ATR14"]) or (entry * 0.02)

            if pos.hold_side == "long":
                swing_low = min(
                    float(df_15m.iloc[-12:]["Low"].min()),
                    float(df_1h.iloc[-6:]["Low"].min()),
                )
                sl_raw = swing_low - config.ATR_SL_MULTIPLIER * atr_1h
                sl = max(min(sl_raw, entry * 0.980), entry * 0.920)
                risk = max(entry - sl, entry * 0.015)
                swing_high = float(df_1h.iloc[-24:]["High"].max())
                if swing_high >= entry + 1.2 * risk:
                    tp1 = min(swing_high * 0.995, entry + 2.5 * risk)
                else:
                    tp1 = entry + 1.5 * risk
            else:
                swing_high = max(
                    float(df_15m.iloc[-12:]["High"].max()),
                    float(df_1h.iloc[-6:]["High"].max()),
                )
                sl_raw = swing_high + config.ATR_SL_MULTIPLIER * atr_1h
                sl = min(max(sl_raw, entry * 1.020), entry * 1.080)
                risk = max(sl - entry, entry * 0.015)
                swing_low = float(df_1h.iloc[-24:]["Low"].min())
                if swing_low <= entry - 1.2 * risk:
                    tp1 = max(swing_low * 1.005, entry - 2.5 * risk)
                else:
                    tp1 = max(entry * 0.5, entry - 1.5 * risk)

            res = {"sl": sl, "tp1": tp1, "atr_1h": atr_1h}
            self._manual_struct_cache[uid] = (now, res)
            return res
        except Exception:
            return {"sl": 0.0, "tp1": 0.0, "atr_1h": 0.0}

    def _build_position_analytics(
        self,
        pos: SyncedPosition,
        m_info: Dict[str, Any],
        radar_sig: Optional[Dict[str, Any]],
        pending_orders: List[SyncedPendingOrder],
        allow_network_fallback: bool = True,
    ) -> Dict[str, Any]:
        """
        汇总单个真实持仓的 V2.5.1 实战算账与风控分析（供接管卡片、实时警报与 /holds 共享）：
        - 严守原则：不因均价变动挪动原结构止损
        - 含：全仓防呆、真实硬损 USDT、真实 RR（<1:1 警告）、精准无损保本位、分模式 TP1 与预计盈利、单批浮盈撤单、非信号手动单结构兜底
        """
        entry = pos.entry_price
        cur_mark = pos.mark_price if pos.mark_price > 0 else float(m_info.get("price") or 0.0)
        dec = self._price_decimals(pos.symbol, entry if entry > 0 else cur_mark)

        # 3) 精准无损保本价（计入 0.12% 双边手续费）
        fee = config.BREAKEVEN_FEE_RATIO
        if entry > 0:
            breakeven_price = (
                entry * (1.0 - fee) if pos.hold_side == "short" else entry * (1.0 + fee)
            )
        else:
            breakeven_price = 0.0

        # 1) 全仓防呆判定（crossed + 极薄盘/高波动山寨）
        is_crossed = pos.margin_mode.lower() in ("crossed", "cross")
        cross_reasons: List[str] = []
        if is_crossed and pos.symbol not in ("BTCUSDT", "ETHUSDT"):
            usdt_vol = float(m_info.get("usdt_vol_24h") or 0.0)
            amp_24h = float(m_info.get("amp_24h_pct") or 0.0)
            chg_24h_abs = abs(float(m_info.get("chg_24h_pct") or 0.0))
            oi_vol_pct = float(m_info.get("oi_vol_ratio_pct") or 0.0)
            min_side = (
                self._get_cached_depth_min_side(pos.symbol, cur_mark or entry)
                if allow_network_fallback
                else None
            )
            if min_side is not None and min_side < config.ULTRA_THIN_DEPTH_USDT:
                cross_reasons.append(f"±2%深度{min_side/1e3:.1f}k<80k")
            if usdt_vol > 0 and usdt_vol < config.ULTRA_THIN_VOL_24H:
                cross_reasons.append(f"24h额{usdt_vol/1e6:.1f}M<5M")
            if oi_vol_pct > config.ULTRA_THIN_OI_VOL_PCT and (
                min_side is None or min_side < 250_000.0
            ):
                cross_reasons.append(f"OI/额{oi_vol_pct:.0f}%>40%")
            if amp_24h >= config.CROSS_MARGIN_HIGH_VOL_AMP_PCT:
                cross_reasons.append(f"24h振幅{amp_24h:.1f}%")
            elif chg_24h_abs >= 10.0:
                cross_reasons.append(f"24h涨跌{chg_24h_abs:.1f}%")
            if radar_sig and int(radar_sig.get("is_ultra_thin") or 0) == 1:
                cross_reasons.append("雷达标记极薄盘")
        is_cross_risk = is_crossed and len(cross_reasons) > 0

        # 5b) 非信号手动单兜底（拉取 15m/1H 近期波段高低点与 ATR）
        matched_radar = radar_sig is not None
        setup_mode = str(radar_sig.get("setup_mode") or "").upper() if radar_sig else ""
        manual_struct_sl = 0.0
        manual_struct_tp1 = 0.0
        if (not matched_radar) and allow_network_fallback:
            ms = self._compute_manual_structure_levels(pos)
            manual_struct_sl = float(ms.get("sl") or 0.0)
            manual_struct_tp1 = float(ms.get("tp1") or 0.0)

        # 2) 有效止损价（优先采用实盘已挂止损单，其次原结构止损不变，最后非信号手动单参考结构止损）
        radar_sl = float(radar_sig.get("sl") or 0.0) if radar_sig else 0.0
        if pos.primary_sl_price > 0:
            effective_sl = pos.primary_sl_price
            sl_src = "实盘止损"
        elif radar_sl > 0:
            effective_sl = radar_sl
            sl_src = "原结构止损"
        elif manual_struct_sl > 0:
            effective_sl = manual_struct_sl
            sl_src = "参考结构止损"
        else:
            effective_sl = 0.0
            sl_src = ""

        # 计算打到止损的实际预计盈亏（USDT）
        est_sl_pnl_usdt: Optional[float] = None
        est_sl_loss_usdt: Optional[float] = None
        sl_is_locked_profit = False
        if effective_sl > 0 and entry > 0 and pos.size > 0:
            if pos.hold_side == "short":
                signed_sl_pnl = (entry - effective_sl) * pos.size
            else:
                signed_sl_pnl = (effective_sl - entry) * pos.size
            est_sl_pnl_usdt = round(signed_sl_pnl, 2)
            if signed_sl_pnl >= 0:
                sl_is_locked_profit = True
                est_sl_loss_usdt = 0.0
            else:
                est_sl_loss_usdt = round(-signed_sl_pnl, 2)

        # 4) 分模式 TP1 参考与预计盈利（USDT）
        ref_tp1 = 0.0
        tp1_src = ""
        if matched_radar and pos.hold_side == "short" and entry > 0:
            orig_tp1 = float(radar_sig.get("tp1") or 0.0)
            orig_mid = float(radar_sig.get("entry_mid") or 0.0)
            if setup_mode == "MODE_C":
                # Mode C（15m快单）：结合真实成交均价微调贴合短线惯性的参考 TP1
                if orig_mid > 0 and 0 < orig_tp1 < orig_mid:
                    rel_pct = min(max((orig_mid - orig_tp1) / orig_mid, 0.028), 0.045)
                else:
                    rel_pct = config.MODE_C_TP1_PCT / 100.0
                ref_tp1 = entry * (1.0 - rel_pct)
                tp1_src = "Mode C微调TP1"
            else:
                # Mode A / B：严格保持原结构 TP1 不动
                if orig_tp1 > 0:
                    ref_tp1 = orig_tp1
                    tp1_src = "原结构TP1"
                elif pos.primary_tp_price > 0:
                    ref_tp1 = pos.primary_tp_price
                    tp1_src = "实盘止盈"
        else:
            # 非信号手动单：有实盘止盈优先按实盘止盈，否则用 15m/1H 参考 TP1
            if pos.primary_tp_price > 0:
                ref_tp1 = pos.primary_tp_price
                tp1_src = "实盘止盈"
            elif manual_struct_tp1 > 0:
                ref_tp1 = manual_struct_tp1
                tp1_src = "参考TP1"

        est_tp1_profit_usdt: Optional[float] = None
        if ref_tp1 > 0 and entry > 0 and pos.size > 0:
            if pos.hold_side == "short":
                est_tp1_profit_usdt = round((entry - ref_tp1) * pos.size, 2)
            else:
                est_tp1_profit_usdt = round((ref_tp1 - entry) * pos.size, 2)

        # 2b) 按真实成交均价重算真实盈亏比（R 值）
        real_rr: Optional[float] = None
        if effective_sl > 0 and ref_tp1 > 0 and entry > 0 and not sl_is_locked_profit:
            if pos.hold_side == "short":
                risk_dist = effective_sl - entry
                reward_dist = entry - ref_tp1
            else:
                risk_dist = entry - effective_sl
                reward_dist = ref_tp1 - entry
            if risk_dist > 0:
                real_rr = round(reward_dist / risk_dist, 2)

        low_rr_warn = (
            "⚠️ 实际盈亏比低于 1:1，建议关注减仓或提前择机离场"
            if (real_rr is not None and real_rr < 1.0)
            else ""
        )

        # 5a) 单批浮盈撤单检测（存在同方向未成交开仓委托 + 明显浮盈）
        same_dir_pending = [
            o
            for o in pending_orders
            if o.symbol == pos.symbol and o.open_direction == pos.hold_side
        ]
        tp1_progress: Optional[float] = None
        if ref_tp1 > 0 and entry > 0 and cur_mark > 0:
            if pos.hold_side == "short" and entry > ref_tp1:
                tp1_progress = (entry - cur_mark) / (entry - ref_tp1)
            elif pos.hold_side == "long" and ref_tp1 > entry:
                tp1_progress = (cur_mark - entry) / (ref_tp1 - entry)

        should_warn_cancel_batch2 = (
            len(same_dir_pending) > 0
            and pos.unrealized_pnl > 0
            and (
                (
                    tp1_progress is not None
                    and tp1_progress >= config.PARTIAL_PROFIT_CANCEL_TP1_PROGRESS
                )
                or (tp1_progress is None and pos.pnl_pct >= 2.0)
            )
        )

        return {
            "dec": dec,
            "breakeven_price": breakeven_price,
            "is_crossed": is_crossed,
            "is_cross_risk": is_cross_risk,
            "cross_reasons": cross_reasons,
            "matched_radar": matched_radar,
            "setup_mode": setup_mode,
            "radar_sl": radar_sl,
            "effective_sl": effective_sl,
            "sl_src": sl_src,
            "est_sl_pnl_usdt": est_sl_pnl_usdt,
            "est_sl_loss_usdt": est_sl_loss_usdt,
            "sl_is_locked_profit": sl_is_locked_profit,
            "ref_tp1": ref_tp1,
            "tp1_src": tp1_src,
            "est_tp1_profit_usdt": est_tp1_profit_usdt,
            "real_rr": real_rr,
            "low_rr_warn": low_rr_warn,
            "is_manual_fallback": (not matched_radar) and manual_struct_sl > 0 and manual_struct_tp1 > 0,
            "manual_struct_sl": manual_struct_sl,
            "manual_struct_tp1": manual_struct_tp1,
            "same_dir_pending": same_dir_pending,
            "tp1_progress": tp1_progress,
            "should_warn_cancel_batch2": should_warn_cancel_batch2,
        }

    def _send_channel_alert_once(
        self,
        dedup_key: str,
        category: str,
        symbol: str,
        text: str,
    ) -> bool:
        """向私人信号频道发送去重警报，同一 dedup_key 严格只推一次。"""
        if self.storage.has_dedup_alert(dedup_key):
            return False
        target = config.SIGNAL_CHANNEL_ID or config.TELEGRAM_CHAT_ID
        if not target:
            return False
        try:
            self.notifier.send_text(text, chat_id=target, parse_mode="HTML")
            self.storage.mark_dedup_alert(dedup_key, category=category, symbol=symbol)
            return True
        except Exception as exc:
            print(
                f"[{_bj_now_str()}] [SyncMonitor] 频道推送失败({category}/{symbol}): "
                f"{config.redact_sensitive(exc)}"
            )
            return False

    def _collect_market_info(
        self,
        positions: List[SyncedPosition],
        pending_orders: List[SyncedPendingOrder],
    ) -> Dict[str, Dict[str, Any]]:
        """仅当存在持仓或挂单时拉取一次公开 tickers，补充 15m OI、费率与最新价。"""
        needed_syms = {p.symbol for p in positions} | {o.symbol for o in pending_orders}
        if not needed_syms:
            return {}

        info_map: Dict[str, Dict[str, Any]] = {}
        try:
            tickers = self.public_client.get_tickers()
            t_map = {str(t.get("symbol", "")).upper(): t for t in tickers}
        except Exception as exc:
            print(
                f"[{_bj_now_str()}] [SyncMonitor] 拉取公开行情补充信息失败: "
                f"{config.redact_sensitive(exc)}"
            )
            return {}

        held_syms = {p.symbol for p in positions}
        now_local = int(time.time())
        for sym in needed_syms:
            t = t_map.get(sym)
            if not t:
                continue
            price = safe_float(t.get("lastPr"))
            funding_pct = round(safe_float(t.get("fundingRate")) * 100.0, 4)
            hold_sz = safe_float(t.get("holdingAmount"))
            oi_usdt = hold_sz * price if (hold_sz > 0 and price > 0) else 0.0
            usdt_vol_24h = safe_float(t.get("usdtVolume"))
            high_24h = safe_float(t.get("high24h"))
            low_24h = safe_float(t.get("low24h"))
            amp_24h_pct = (
                round((high_24h - low_24h) / low_24h * 100.0, 2)
                if (high_24h > 0 and low_24h > 0)
                else 0.0
            )
            chg_24h_pct = round(safe_float(t.get("change24h")) * 100.0, 2)
            oi_vol_ratio_pct = (
                round(oi_usdt / usdt_vol_24h * 100.0, 2)
                if (oi_usdt > 0 and usdt_vol_24h > 0)
                else 0.0
            )

            oi_15m_surge: Optional[float] = None
            if sym in held_syms and oi_usdt > 0:
                oi15 = self.storage.get_oi_15m_change(sym, current_oi_usdt=oi_usdt, now_ts=now_local)
                if oi15.get("initialized"):
                    oi_15m_surge = float(oi15["surge_pct"])
                self.storage.record_oi(sym, oi_usdt=oi_usdt, price=price, timestamp=now_local)

            info_map[sym] = {
                "price": price,
                "funding_pct": funding_pct,
                "oi_usdt": oi_usdt,
                "oi_15m_surge_pct": oi_15m_surge,
                "usdt_vol_24h": usdt_vol_24h,
                "amp_24h_pct": amp_24h_pct,
                "chg_24h_pct": chg_24h_pct,
                "oi_vol_ratio_pct": oi_vol_ratio_pct,
                "price_decimals": self._price_decimals(sym, price),
            }
        return info_map

    def _evaluate_positions_and_orders(
        self,
        snapshot: AccountSyncSnapshot,
        market_info: Dict[str, Dict[str, Any]],
        startup: bool,
        emit_alerts: bool,
    ) -> None:
        now_local = int(time.time())
        server_now_ts = self.public_client.now_ts()

        current_pos_uids = {p.pos_uid for p in snapshot.positions}
        current_order_ids = {o.order_id for o in snapshot.open_pending_orders if o.order_id}

        # 4) 自动结束跟踪：清理已平仓的持仓与已撤/已成的挂单状态
        for old_uid in list(self._pos_known_sizes.keys()):
            if old_uid not in current_pos_uids:
                self._pos_known_sizes.pop(old_uid, None)
                self._pos_first_seen.pop(old_uid, None)
                self._pos_sl_missing_since.pop(old_uid, None)
                self._manual_struct_cache.pop(old_uid, None)
                print(f"[{_bj_now_str()}] [SyncMonitor] ✅ 检测到平仓，已自动移除跟踪：{old_uid.split(':')[0]}")

        for old_oid in list(self._pending_first_price.keys()):
            if old_oid not in current_order_ids:
                self._pending_first_price.pop(old_oid, None)

        # 检查上一轮未成交挂单有哪些刚刚消失（用于识别限价单成交转化）
        prev_pending_by_key = {
            (o.symbol, o.open_direction): o for o in self._prev_pending_orders.values()
        }

        short_syms: List[str] = []
        long_syms: List[str] = []
        new_pos_analytics: Dict[str, Dict[str, Any]] = {}

        for pos in snapshot.positions:
            uid = pos.pos_uid
            side_cn = "空单" if pos.hold_side == "short" else "多单"
            if pos.hold_side == "short":
                short_syms.append(pos.symbol)
            else:
                long_syms.append(pos.symbol)

            is_new_pos = uid not in self._pos_known_sizes
            prev_size = self._pos_known_sizes.get(uid, 0.0)
            size_increased = (not is_new_pos) and (pos.size > prev_size * 1.01)

            if uid not in self._pos_first_seen:
                self._pos_first_seen[uid] = now_local

            # 更新止损缺失计时
            if pos.has_sl:
                if uid in self._pos_sl_missing_since:
                    self._pos_sl_missing_since.pop(uid, None)
                    self.storage.clear_dedup_by_prefix(f"no_sl:{uid}")
            else:
                if uid not in self._pos_sl_missing_since:
                    self._pos_sl_missing_since[uid] = now_local

            self._pos_known_sizes[uid] = pos.size

            m_info = market_info.get(pos.symbol, {})
            cur_mark = pos.mark_price if pos.mark_price > 0 else float(m_info.get("price") or 0.0)
            radar_sig = self._find_matched_radar_signal(pos, server_now_ts=server_now_ts)
            ana = self._build_position_analytics(
                pos=pos,
                m_info=m_info,
                radar_sig=radar_sig,
                pending_orders=snapshot.open_pending_orders,
                allow_network_fallback=not startup,
            )
            new_pos_analytics[uid] = ana
            dec = int(ana["dec"])
            be_price = float(ana["breakeven_price"])
            effective_sl = float(ana["effective_sl"])
            ref_sl = pos.primary_sl_price if pos.primary_sl_price > 0 else effective_sl
            ref_tp1 = pos.primary_tp_price if pos.primary_tp_price > 0 else float(ana["ref_tp1"])
            tp_source = "实盘止盈" if pos.primary_tp_price > 0 else (str(ana["tp1_src"]) or "参考TP1")

            # 首次启动仅静默建档存量仓位，不刷屏推送接管消息
            if startup or not self._initialized or not emit_alerts:
                continue

            # ==================== 1a) 全仓模式防呆告警（去重只推一次） ====================
            if ana["is_cross_risk"]:
                reasons_str = " / ".join(ana["cross_reasons"])
                msg = (
                    f"⚠️ <b>全仓模式防呆告警｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                    f"├─ ⚠️ 检测到全仓模式，极薄盘建议尽快切回逐仓防连坐\n"
                    f"├─ 开仓均价：<code>{fmt_price(pos.entry_price, dec)}</code> ｜ 标记价：<code>{fmt_price(cur_mark, dec)}</code>\n"
                    f"└─ 风险特征：{_esc(reasons_str)}"
                )
                self._send_channel_alert_once(
                    dedup_key=f"cross_margin:{uid}",
                    category="cross_margin",
                    symbol=pos.symbol,
                    text=msg,
                )

            # ==================== 2) 成交自动接管（含实时算账、无损保本位与分模式 TP1） ====================
            came_from_pending = (pos.symbol, pos.hold_side) in prev_pending_by_key and (
                prev_pending_by_key[(pos.symbol, pos.hold_side)].order_id not in current_order_ids
            )
            if is_new_pos or (size_increased and came_from_pending):
                action_title = "限价挂单成交·自动接管" if came_from_pending else "检测到新实盘持仓·自动接管"
                mode_cn = (
                    "逐仓"
                    if pos.margin_mode == "isolated"
                    else ("全仓" if ana["is_crossed"] else (pos.margin_mode or "-"))
                )
                lev_str = f" {pos.leverage}x" if pos.leverage else ""

                msg_lines = [
                    f"🛡 <b>{action_title}｜{_esc(pos.symbol)} ({side_cn}{lev_str}·{mode_cn})</b>",
                    f"├─ 真实均价：<code>{fmt_price(pos.entry_price, dec)}</code> ｜ 数量：<code>{format_coin_qty(pos.size)}</code>",
                    f"├─ 无损保本价：<code>{fmt_price(be_price, dec)}</code> <i>(含0.12%双边手续费，一键复制)</i>",
                ]

                if effective_sl > 0:
                    if ana["sl_is_locked_profit"]:
                        sl_pnl_txt = f"预计锁盈 +{abs(float(ana['est_sl_pnl_usdt'] or 0.0)):.2f}U"
                    elif ana["est_sl_loss_usdt"] is not None:
                        sl_pnl_txt = f"预计硬损 -{float(ana['est_sl_loss_usdt']):.2f}U"
                    else:
                        sl_pnl_txt = "已保护"
                    sl_tag = "" if pos.has_sl else "｜⚠️暂未挂实盘止损"
                    msg_lines.append(
                        f"├─ {ana['sl_src']}：<code>{fmt_price(effective_sl, dec)}</code> <i>({sl_pnl_txt}{sl_tag})</i>"
                    )
                else:
                    sl_txt = "已挂移动止损" if pos.has_sl else "⚠️ 暂未检测到止损（60秒后复核）"
                    msg_lines.append(f"├─ 止损状态：{sl_txt}")

                acct_tp1 = float(ana["ref_tp1"] or 0.0)
                if acct_tp1 > 0:
                    tp_parts: List[str] = []
                    if ana["est_tp1_profit_usdt"] is not None:
                        p_val = float(ana["est_tp1_profit_usdt"])
                        tp_parts.append(f"预计盈利 {p_val:+.2f}U")
                    if ana["real_rr"] is not None:
                        tp_parts.append(f"真实RR 1:{float(ana['real_rr']):.2f}")
                    tp_meta = f" <i>({' ｜ '.join(tp_parts)})</i>" if tp_parts else ""
                    msg_lines.append(
                        f"├─ {ana['tp1_src']}：<code>{fmt_price(acct_tp1, dec)}</code>{tp_meta}"
                    )

                if ana["is_manual_fallback"]:
                    msg_lines.append(
                        f"├─ 非信号手动单参考：参考结构止损 <code>{fmt_price(ana['manual_struct_sl'], dec)}</code> ｜ 参考 TP1 <code>{fmt_price(ana['manual_struct_tp1'], dec)}</code>"
                    )
                if ana["low_rr_warn"]:
                    msg_lines.append(f"├─ {ana['low_rr_warn']}")

                msg_lines.append(
                    "└─ <i>已开启自动盯盘：全仓防呆 / 漏挂止损 / 15m OI 突增≥10% / 逼近 TP1·SL / 单批浮盈撤单提醒。</i>"
                )
                self._send_channel_alert_once(
                    dedup_key=f"takeover:{uid}:{pos.size:.8g}",
                    category="takeover",
                    symbol=pos.symbol,
                    text="\n".join(msg_lines),
                )

            # ==================== 1) 漏挂止损 & 最新价触发温和提醒 ====================
            if not pos.has_sl:
                missing_sec = now_local - self._pos_sl_missing_since.get(uid, now_local)
                if missing_sec >= config.MISSING_SL_GRACE_SECONDS:
                    ref_sl_hint = (
                        f"\n├─ 原结构参考止损：<code>{fmt_price(effective_sl, dec)}</code>"
                        if effective_sl > 0
                        else ""
                    )
                    msg = (
                        f"⚠️ <b>漏挂止损提醒｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                        f"├─ 已持仓超过 <code>{config.MISSING_SL_GRACE_SECONDS}</code> 秒仍未检测到任何有效止损单（仓位止损 / 计划委托均为空）！\n"
                        f"├─ 开仓均价：<code>{fmt_price(pos.entry_price, dec)}</code> ｜ 标记价：<code>{fmt_price(cur_mark, dec)}</code>"
                        f"{ref_sl_hint}\n"
                        f"└─ <i>山寨合约极易插针，请立刻补挂「标记价格」触发止损！</i>"
                    )
                    self._send_channel_alert_once(
                        dedup_key=f"no_sl:{uid}",
                        category="no_sl",
                        symbol=pos.symbol,
                        text=msg,
                    )
            elif pos.has_fill_price_sl:
                fill_ids = ",".join(
                    sorted(o.order_id for o in pos.sl_orders if o.trigger_type == "fill_price")
                )
                msg = (
                    f"💡 <b>止损触发方式温和提醒｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                    f"└─ 检测到当前止损单为「最新价」触发，山寨插针容易被误扫，建议改为「标记价格」触发。"
                )
                self._send_channel_alert_once(
                    dedup_key=f"fill_trig:{uid}:{fill_ids}",
                    category="fill_trig",
                    symbol=pos.symbol,
                    text=msg,
                )

            # ==================== 5a) 单批浮盈撤单提醒（未成交第二批挂单） ====================
            if ana["should_warn_cancel_batch2"]:
                pending_list: List[SyncedPendingOrder] = ana["same_dir_pending"]
                oids_key = ",".join(sorted(o.order_id or f"{o.price:.8g}" for o in pending_list))
                pending_prices_str = " / ".join(
                    f"<code>{fmt_price(o.price, dec)}</code>" for o in pending_list[:4]
                )
                prog = ana.get("tp1_progress")
                prog_str = f"｜TP1进度 {float(prog) * 100.0:.0f}%" if prog is not None else ""
                msg = (
                    f"🧹 <b>单批浮盈撤单提醒｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                    f"├─ 🧹 已走出明显浮盈，可检查是否撤销未成交的第二批挂单防反抽补仓\n"
                    f"├─ 当前浮盈：<b>{pos.unrealized_pnl:+.2f}U</b> ({pos.pnl_pct:+.2f}%{prog_str}) ｜ 标记价：<code>{fmt_price(cur_mark, dec)}</code>\n"
                    f"└─ 未成交同向挂单：{pending_prices_str}"
                )
                self._send_channel_alert_once(
                    dedup_key=f"cancel_batch2:{uid}:{oids_key}",
                    category="cancel_batch2",
                    symbol=pos.symbol,
                    text=msg,
                )

            # ==================== 2b) 持仓期间盘中异动预警 ====================
            # (a) 15m OI 突增 >= 10%
            oi15 = m_info.get("oi_15m_surge_pct")
            if (
                pos.hold_side == "short"
                and oi15 is not None
                and float(oi15) >= config.HOLD_OI_15M_SURGE_PCT
            ):
                msg = (
                    f"🚨 <b>持仓逼空预警｜{_esc(pos.symbol)} (空单)</b>\n"
                    f"├─ 近 15 分钟全网 OI 突增 <b>+{float(oi15):.1f}%</b>（≥ {config.HOLD_OI_15M_SURGE_PCT:g}%），谨防主力拉盘扫损！\n"
                    f"└─ 标记价：<code>{fmt_price(cur_mark, dec)}</code> ｜ 浮盈亏：<b>{pos.unrealized_pnl:+.2f}U</b> ({pos.pnl_pct:+.2f}%)"
                )
                self._send_channel_alert_once(
                    dedup_key=f"oi10:{uid}",
                    category="oi10",
                    symbol=pos.symbol,
                    text=msg,
                )

            # (b) 接近 / 触及 TP1（附上精准无损保本位，单击复制推保本）
            if ref_tp1 > 0 and cur_mark > 0:
                near_buf = config.HOLD_NEAR_TARGET_PCT / 100.0
                hit_or_near_tp1 = (
                    (pos.hold_side == "short" and cur_mark <= ref_tp1 * (1.0 + near_buf))
                    or (pos.hold_side == "long" and cur_mark >= ref_tp1 * (1.0 - near_buf))
                )
                if hit_or_near_tp1:
                    reached = (
                        (pos.hold_side == "short" and cur_mark <= ref_tp1)
                        or (pos.hold_side == "long" and cur_mark >= ref_tp1)
                    )
                    tag = "已达" if reached else "逼近"
                    msg = (
                        f"🎯 <b>{tag} TP1 止盈提醒｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                        f"├─ 标记价：<code>{fmt_price(cur_mark, dec)}</code> ｜ {tp_source}：<code>{fmt_price(ref_tp1, dec)}</code>\n"
                        f"└─ 建议分批止盈 65%，并将剩余底仓止损移至无损保本位 <code>{fmt_price(be_price, dec)}</code>（已含0.12%双边费）！"
                    )
                    self._send_channel_alert_once(
                        dedup_key=f"tp1:{uid}",
                        category="tp1",
                        symbol=pos.symbol,
                        text=msg,
                    )

            # (c) 逼近 SL
            if ref_sl > 0 and cur_mark > 0:
                near_buf = config.HOLD_NEAR_TARGET_PCT / 100.0
                near_sl = (
                    (pos.hold_side == "short" and cur_mark >= ref_sl * (1.0 - near_buf))
                    or (pos.hold_side == "long" and cur_mark <= ref_sl * (1.0 + near_buf))
                )
                if near_sl:
                    msg = (
                        f"🚨 <b>逼近止损预警｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                        f"├─ 标记价：<code>{fmt_price(cur_mark, dec)}</code> 已临近止损位 <code>{fmt_price(ref_sl, dec)}</code>\n"
                        f"└─ 浮盈亏：<b>{pos.unrealized_pnl:+.2f}U</b> ({pos.pnl_pct:+.2f}%)，严守止损纪律切勿扛单。"
                    )
                    self._send_channel_alert_once(
                        dedup_key=f"near_sl:{uid}",
                        category="near_sl",
                        symbol=pos.symbol,
                        text=msg,
                    )

            # (d) 资金费率异常恶化
            fund_pct = m_info.get("funding_pct")
            if fund_pct is not None:
                fund_bad = (
                    (pos.hold_side == "short" and float(fund_pct) <= config.HOLD_FUNDING_ALERT_PCT)
                    or (pos.hold_side == "long" and float(fund_pct) >= abs(config.HOLD_FUNDING_ALERT_PCT))
                )
                if fund_bad:
                    msg = (
                        f"💸 <b>资金费率恶化预警｜{_esc(pos.symbol)} ({side_cn})</b>\n"
                        f"├─ 当前费率：<b>{float(fund_pct):+.4f}%</b>，持仓扣费加重且易引发逼仓！\n"
                        f"└─ 标记价：<code>{fmt_price(cur_mark, dec)}</code> ｜ 浮盈亏：<b>{pos.unrealized_pnl:+.2f}U</b>"
                    )
                    self._send_channel_alert_once(
                        dedup_key=f"fund:{uid}",
                        category="fund",
                        symbol=pos.symbol,
                        text=msg,
                    )

        self._last_pos_analytics = new_pos_analytics

        # ==================== 1b) 同方向持仓 >= 3 个大盘共振敞口提醒 ====================
        if (not startup) and self._initialized and emit_alerts:
            for side_name, syms in (("空单", short_syms), ("多单", long_syms)):
                unique_syms = sorted(set(syms))
                if len(unique_syms) >= config.CORRELATED_POS_THRESHOLD:
                    combo_key = f"corr3:{side_name}:{'_'.join(unique_syms)}"
                    msg = (
                        f"⚠️ <b>同向敞口联动提醒（{len(unique_syms)} 个{side_name}）</b>\n"
                        f"├─ 当前同向仓位：<b>{_esc(' / '.join(unique_syms))}</b>\n"
                        f"└─ <i>同方向持仓 ≥ {config.CORRELATED_POS_THRESHOLD} 个，若大盘共振反抽易同步扫损，请注意控制总风险敞口。</i>"
                    )
                    self._send_channel_alert_once(
                        dedup_key=combo_key,
                        category="corr3",
                        symbol=unique_syms[0],
                        text=msg,
                    )

        # ==================== 3) 过期挂单提醒 ====================
        for order in snapshot.open_pending_orders:
            oid = order.order_id
            m_info = market_info.get(order.symbol, {})
            cur_p = float(m_info.get("price") or 0.0)
            if cur_p <= 0 or order.price <= 0:
                continue

            if oid and oid not in self._pending_first_price:
                self._pending_first_price[oid] = cur_p

            if startup or not self._initialized or not emit_alerts or not oid:
                continue

            dec = self._price_decimals(order.symbol, order.price)
            stale_reason = ""

            # 3a) 优先比对 24h 内同币种雷达信号结构（触及 TP1 或突破 SL）
            radar_sig = self.storage.get_recent_signal_for_symbol(
                order.symbol, max_age_hours=24.0, now_ts=server_now_ts, side="short"
            )
            if radar_sig and order.open_direction == "short":
                r_tp1 = float(radar_sig.get("tp1") or 0.0)
                r_sl = float(radar_sig.get("sl") or 0.0)
                if r_tp1 > 0 and cur_p <= r_tp1 and order.price > cur_p:
                    stale_reason = f"现价 <code>{fmt_price(cur_p, dec)}</code> 已跌达雷达 TP1 <code>{fmt_price(r_tp1, dec)}</code>（踏空失效）"
                elif r_sl > 0 and cur_p >= r_sl:
                    stale_reason = f"现价 <code>{fmt_price(cur_p, dec)}</code> 已突破原止损结构 <code>{fmt_price(r_sl, dec)}</code>"

            # 3b) 通用价格跑远检测（覆盖无雷达记录的手动限价委托）
            if not stale_reason:
                init_p = self._pending_first_price.get(oid, cur_p)
                if order.open_direction == "short" and order.price > cur_p:
                    dist_pct = (order.price - cur_p) / order.price * 100.0
                    moved_pct = (init_p - cur_p) / init_p * 100.0 if init_p > 0 else 0.0
                    order_age_h = (
                        max(0.0, (server_now_ts * 1000 - order.c_time_ms) / 3_600_000.0)
                        if order.c_time_ms > 0
                        else 0.0
                    )
                    if dist_pct >= config.STALE_ORDER_RUNAWAY_PCT and (
                        moved_pct >= config.STALE_ORDER_MOVE_FROM_SEEN_PCT or order_age_h >= 4.0
                    ):
                        stale_reason = f"现价 <code>{fmt_price(cur_p, dec)}</code> 已向下偏离挂空价 <b>{dist_pct:.1f}%</b>"
                elif order.open_direction == "long" and cur_p > order.price:
                    dist_pct = (cur_p - order.price) / order.price * 100.0
                    moved_pct = (cur_p - init_p) / init_p * 100.0 if init_p > 0 else 0.0
                    order_age_h = (
                        max(0.0, (server_now_ts * 1000 - order.c_time_ms) / 3_600_000.0)
                        if order.c_time_ms > 0
                        else 0.0
                    )
                    if dist_pct >= config.STALE_ORDER_RUNAWAY_PCT and (
                        moved_pct >= config.STALE_ORDER_MOVE_FROM_SEEN_PCT or order_age_h >= 4.0
                    ):
                        stale_reason = f"现价 <code>{fmt_price(cur_p, dec)}</code> 已向上偏离挂多价 <b>{dist_pct:.1f}%</b>"

            if stale_reason:
                dir_cn = "挂空" if order.open_direction == "short" else "挂多"
                msg = (
                    f"🧹 <b>挂单可能过期，请检查是否撤单｜{_esc(order.symbol)} ({dir_cn})</b>\n"
                    f"├─ 委托价：<code>{fmt_price(order.price, dec)}</code> ｜ 数量：<code>{format_coin_qty(order.size)}</code>\n"
                    f"└─ 原因：{stale_reason}"
                )
                self._send_channel_alert_once(
                    dedup_key=f"stale_ord:{oid}",
                    category="stale_order",
                    symbol=order.symbol,
                    text=msg,
                )

        # 保存本轮未成交开仓委托，供下轮判断限价单成交接管
        self._prev_pending_orders = {
            o.order_id: o for o in snapshot.open_pending_orders if o.order_id
        }
        self._initialized = True

    def sync_now(
        self, startup: bool = False, emit_alerts: bool = True
    ) -> AccountSyncSnapshot:
        """立即执行一次 Bitget 只读同步与风控巡检（线程安全，绝不抛未捕获异常）。"""
        snapshot = self.ro_client.fetch_account_snapshot()

        if not snapshot.ok:
            with self._lock:
                self._last_snapshot = snapshot
            err_sig = f"{snapshot.error_code}:{snapshot.error_msg}"
            if err_sig != self._last_error_sig:
                self._last_error_sig = err_sig
                print(
                    f"[{_bj_now_str()}] [SyncMonitor] ⚠️ Bitget 只读同步异常 "
                    f"(code={snapshot.error_code}): {snapshot.error_msg}（公共雷达继续正常运行）"
                )
            return snapshot

        self._last_error_sig = ""
        market_info = self._collect_market_info(
            snapshot.positions, snapshot.open_pending_orders
        )

        with self._lock:
            self._last_snapshot = snapshot
            self._last_market_info = market_info
            self._evaluate_positions_and_orders(
                snapshot=snapshot,
                market_info=market_info,
                startup=startup,
                emit_alerts=emit_alerts,
            )

        return snapshot

    def run_forever(self) -> None:
        print(
            f"[{_bj_now_str()}] [SyncMonitor] Bitget 只读实盘自动同步已启动"
            f"（每 {config.BITGET_SYNC_INTERVAL_SECONDS} 秒静默同步一次，严禁写接口）"
        )
        while not self.stop_event.is_set():
            try:
                self.sync_now(startup=False, emit_alerts=True)
            except Exception as exc:
                if not self.stop_event.is_set():
                    print(
                        f"[{_bj_now_str()}] [SyncMonitor] 同步巡检异常（不影响主雷达）: "
                        f"{config.redact_sensitive(exc)}"
                    )
            self.stop_event.wait(config.BITGET_SYNC_INTERVAL_SECONDS)
