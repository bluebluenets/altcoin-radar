"""
独立本地真实行情模拟实盘引擎（paper_trader.py，V2.6 实证精选版 · VWAP低多+雷达空双核 + 50%TP1移保本博TP2 + 组合C宏观开关）：
- 100% 仅使用 Bitget V2 公开只读行情接口（1m/5m/1D K线 + tickers + current-fund-rate），零下单 API、零真实资金风险
- 经 6 个月 47 标的牛熊回测 + MAE/MFE 诊断验证，正式淘汰 50x 爆仓玩法与无 4H 过滤的裸 PA/SMC 接飞刀，保留 6 大高质量对照账本：
  1) MAIN_COMBO_A（V2.6 主仓·玩法A）：VWAP低多 + V2.6 雷达空，固定硬损 10U（极薄盘 5U），安全逐仓杠杆封顶 15x，50% TP1 落袋 + 50% 移无损保本博 TP2，开启组合 C 宏观开关（BTC 破日线 MA20 禁多 / 破上线禁空）与 5m 收盘急刹车
  2) CMP_EARLY_BE（对照·主仓+0.8R提前保本）：在主仓基础上叠加浮盈 +0.8R 提前推无损保本（6个月回测最大回撤压至 3.7%、PF 最高 1.55）
  3) CMP_TP1_FULL（对照·原版 TP1 全平）：与主仓同信号同宏观风控，仅 TP1 100% 全平，实盘前向验证分批博 TP2 增量收益
  4) CMP_SHORT_ONLY（对照·纯做空·50%TP1+保本TP2）
  5) CMP_LONG_ONLY（对照·纯低多 VWAP·50%TP1+保本TP2）
  6) PLAY_B_20X（对照·玩法B 10U×20x 逐仓真强平）
"""

from __future__ import annotations

import html
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config
from bitget_client import BitgetPublicClient
from strategy import BTCStatus, CandidateSignal, fmt_price, format_coin_qty, infer_price_decimals, safe_float


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _bj_now_str() -> str:
    return datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")


@dataclass(frozen=True)
class AccountProfile:
    account_id: str
    display_name: str
    short_name: str
    entry_slot: str                 # "low" | "mid" | "high"
    exit_mode: str                  # "tp1_all" | "tp1_50_be"
    sizing_mode: str                # "risk_fixed" (玩法A) | "margin_max_lev" (玩法B)
    fixed_leverage: int             # 仅玩法B生效（20）
    allow_short: bool
    allow_long: bool
    use_btc_spike_filter: bool
    use_btc_macro_trend_filter: bool
    use_v_rebound_brake: bool
    max_concurrent: int
    max_per_side: int
    early_be_r: float = 0.0         # >0 时浮盈触及 +early_be_r 提前将 SL 移至无损保本位
    is_main: bool = False
    major_only: bool = False        # True 时仅接收 BTC/ETH 独立主流币信号


DEFAULT_PROFILES: Tuple[AccountProfile, ...] = (
    AccountProfile(
        account_id="MAIN_COMBO_A",
        display_name="V2.6主仓·玩法A（50%TP1+保本TP2｜组合C顺势）",
        short_name="V2.6主仓·50%TP1+TP2",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=True,
        allow_long=True,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=True,
        max_concurrent=config.PAPER_MAX_CONCURRENT,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=0.0,
        is_main=True,
    ),
    AccountProfile(
        account_id="CMP_EARLY_BE",
        display_name="对照·V2.6主仓(+0.8R提前保本)",
        short_name="主仓+0.8R提前保本",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=True,
        allow_long=True,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=True,
        max_concurrent=config.PAPER_MAX_CONCURRENT,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=config.PAPER_EARLY_BE_R,
        is_main=False,
    ),
    AccountProfile(
        account_id="CMP_TP1_FULL",
        display_name="对照·TP1全平(组合C顺势)",
        short_name="对照·TP1全平",
        entry_slot="low",
        exit_mode="tp1_all",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=True,
        allow_long=True,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=True,
        max_concurrent=config.PAPER_MAX_CONCURRENT,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=0.0,
        is_main=False,
    ),
    AccountProfile(
        account_id="CMP_SHORT_ONLY",
        display_name="对照·纯做空(50%TP1+保本TP2)",
        short_name="纯做空·50%TP1+TP2",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=True,
        allow_long=False,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=True,
        max_concurrent=config.PAPER_MAX_PER_SIDE,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=0.0,
        is_main=False,
    ),
    AccountProfile(
        account_id="CMP_LONG_ONLY",
        display_name="对照·纯低多VWAP(50%TP1+保本TP2)",
        short_name="纯低多·VWAP回踩",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=False,
        allow_long=True,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=False,
        max_concurrent=config.PAPER_MAX_PER_SIDE,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=0.0,
        is_main=False,
    ),
    AccountProfile(
        account_id="PLAY_B_20X",
        display_name="对照·玩法B 10U×20x逐仓(4.4%真强平)",
        short_name="玩法B·10U×20x",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="margin_max_lev",
        fixed_leverage=config.PAPER_PLAY_B_LEV_HIGH,
        allow_short=True,
        allow_long=True,
        use_btc_spike_filter=True,
        use_btc_macro_trend_filter=True,
        use_v_rebound_brake=True,
        max_concurrent=config.PAPER_MAX_CONCURRENT,
        max_per_side=config.PAPER_MAX_PER_SIDE,
        early_be_r=0.0,
        is_main=False,
    ),
    AccountProfile(
        account_id="MAJOR_FIB_BTCETH",
        display_name="独立·主流币BTC/ETH Fib反转(1H/4H)",
        short_name="主流币·Fib反转",
        entry_slot="low",
        exit_mode="tp1_50_be",
        sizing_mode="risk_fixed",
        fixed_leverage=0,
        allow_short=True,
        allow_long=True,
        use_btc_spike_filter=False,
        use_btc_macro_trend_filter=False,
        use_v_rebound_brake=False,
        max_concurrent=2,
        max_per_side=2,
        early_be_r=0.0,
        is_main=False,
        major_only=True,
    ),
)

PROFILE_MAP: Dict[str, AccountProfile] = {p.account_id: p for p in DEFAULT_PROFILES}
MAIN_ACCOUNT_ID = "MAIN_COMBO_A"


class PaperTrader:
    """线程安全的本地真实行情多空混合模拟实盘撮合与风控账本引擎（V2.6）。"""

    def __init__(
        self,
        client: BitgetPublicClient,
        stop_event: threading.Event,
        notifier: Optional[Any] = None,
        db_path: str | Path = config.PAPER_DB_PATH,
    ) -> None:
        self.client = client
        self.stop_event = stop_event
        self.notifier = notifier
        self.db_path = Path(db_path)
        self._lock = threading.RLock()

        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

        self._btc_macro_cache_ts: float = 0.0
        self._btc_macro_state: Dict[str, Any] = {
            "initialized": False,
            "prev_1d_close": 0.0,
            "prev_1d_ma20": 0.0,
            "is_macro_bull": False,
            "is_macro_bear": False,
            "btc_1h_pct": 0.0,
            "btc_4h_pct": 0.0,
            "is_pumping": False,
            "is_dumping": False,
            "status_label": "检测中",
            "updated_at_bj": "",
        }
        self._last_prices: Dict[str, float] = {}

    def _ensure_column(self, table: str, col_name: str, col_def: str) -> None:
        cols = {
            row[1]
            for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if col_name not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_tables(self) -> None:
        now_ts = int(time.time())
        with self._lock, self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    account_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    initial_balance REAL NOT NULL,
                    balance_usdt REAL NOT NULL,
                    peak_equity_usdt REAL NOT NULL,
                    max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
                    signals_seen INTEGER NOT NULL DEFAULT 0,
                    skipped_btc_pump INTEGER NOT NULL DEFAULT 0,
                    skipped_btc_bull INTEGER NOT NULL DEFAULT 0,
                    skipped_max_conc INTEGER NOT NULL DEFAULT 0,
                    skipped_dup_sym INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL DEFAULT 'short',
                    setup_mode TEXT NOT NULL DEFAULT '',
                    score INTEGER NOT NULL DEFAULT 0,
                    entry_slot TEXT NOT NULL DEFAULT 'low',
                    exit_mode TEXT NOT NULL DEFAULT 'tp1_all',
                    sizing_mode TEXT NOT NULL DEFAULT 'risk_fixed',
                    leverage INTEGER NOT NULL DEFAULT 10,
                    margin_usdt REAL NOT NULL DEFAULT 0.0,
                    liq_price REAL NOT NULL DEFAULT 0.0,
                    is_ultra_thin INTEGER NOT NULL DEFAULT 0,
                    price_decimals INTEGER NOT NULL DEFAULT 4,
                    entry_price REAL NOT NULL,
                    sl_price REAL NOT NULL,
                    current_sl REAL NOT NULL,
                    tp1_price REAL NOT NULL,
                    tp2_price REAL NOT NULL,
                    qty REAL NOT NULL,
                    remaining_qty REAL NOT NULL,
                    risk_usdt REAL NOT NULL,
                    notional_usdt REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    close_reason TEXT NOT NULL DEFAULT '',
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    tp1_realized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
                    realized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
                    fees_usdt REAL NOT NULL DEFAULT 0.0,
                    slippage_usdt REAL NOT NULL DEFAULT 0.0,
                    funding_pnl_usdt REAL NOT NULL DEFAULT 0.0,
                    net_pnl_usdt REAL NOT NULL DEFAULT 0.0,
                    net_r REAL NOT NULL DEFAULT 0.0,
                    exit_price REAL NOT NULL DEFAULT 0.0,
                    next_funding_ms INTEGER NOT NULL DEFAULT 0,
                    funding_interval_hours INTEGER NOT NULL DEFAULT 8,
                    created_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    filled_at_ms INTEGER NOT NULL DEFAULT 0,
                    closed_at_ms INTEGER NOT NULL DEFAULT 0,
                    last_closed_bar_ms INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # 平滑迁移旧数据库
            self._ensure_column("paper_orders", "side", "TEXT NOT NULL DEFAULT 'short'")
            self._ensure_column("paper_orders", "sizing_mode", "TEXT NOT NULL DEFAULT 'risk_fixed'")
            self._ensure_column("paper_orders", "leverage", "INTEGER NOT NULL DEFAULT 10")
            self._ensure_column("paper_orders", "margin_usdt", "REAL NOT NULL DEFAULT 0.0")
            self._ensure_column("paper_orders", "liq_price", "REAL NOT NULL DEFAULT 0.0")
            self._ensure_column("paper_orders", "be_moved", "INTEGER NOT NULL DEFAULT 0")

            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_orders_acc_status
                ON paper_orders (account_id, status)
                """
            )
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_orders_sym_status
                ON paper_orders (symbol, status)
                """
            )

            for prof in DEFAULT_PROFILES:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO paper_accounts (
                        account_id, display_name, initial_balance, balance_usdt,
                        peak_equity_usdt, max_drawdown_pct, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, 0.0, ?)
                    """,
                    (
                        prof.account_id,
                        prof.display_name,
                        config.PAPER_INITIAL_BALANCE_USDT,
                        config.PAPER_INITIAL_BALANCE_USDT,
                        config.PAPER_INITIAL_BALANCE_USDT,
                        now_ts,
                    ),
                )
                self.conn.execute(
                    "UPDATE paper_accounts SET display_name = ? WHERE account_id = ?",
                    (prof.display_name, prof.account_id),
                )

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ==================== BTC 宏观双向状态 ====================

    def refresh_btc_macro_status(
        self,
        btc_status: Optional[BTCStatus] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            need_1d = (
                force
                or (not self._btc_macro_state["initialized"])
                or ((now_mono - self._btc_macro_cache_ts) >= 900.0)
            )

        prev_close = self._btc_macro_state["prev_1d_close"]
        prev_ma20 = self._btc_macro_state["prev_1d_ma20"]
        is_macro_bull = self._btc_macro_state["is_macro_bull"]
        is_macro_bear = self._btc_macro_state["is_macro_bear"]

        if need_1d:
            try:
                df_1d = self.client.get_candles(config.BTC_SYMBOL, granularity="1D", limit=30)
                if len(df_1d) >= 22:
                    ma20 = df_1d["Close"].rolling(window=20, min_periods=20).mean()
                    c_val = float(df_1d.iloc[-2]["Close"])
                    m_val = float(ma20.iloc[-2])
                    if c_val > 0 and m_val > 0:
                        prev_close = c_val
                        prev_ma20 = m_val
                        is_macro_bull = prev_close > prev_ma20 * config.PAPER_BTC_MACRO_BULL_MULT
                        is_macro_bear = prev_close < prev_ma20 * config.PAPER_BTC_MACRO_BEAR_MULT
                        with self._lock:
                            self._btc_macro_cache_ts = now_mono
                            self._btc_macro_state["initialized"] = True
            except Exception as exc:
                print(
                    f"[{_bj_now_str()}] [PaperTrader] 拉取 BTC 日线 MA20 失败: "
                    f"{config.redact_sensitive(exc)}"
                )

        btc_1h_pct = self._btc_macro_state["btc_1h_pct"]
        btc_4h_pct = self._btc_macro_state["btc_4h_pct"]
        is_pumping = self._btc_macro_state["is_pumping"]
        is_dumping = self._btc_macro_state["is_dumping"]

        if btc_status is not None:
            btc_1h_pct = float(btc_status.change_1h_pct)
            btc_4h_pct = float(btc_status.rolling_4h_pct)
            is_pumping = bool(btc_status.is_pumping)
            is_dumping = (
                btc_1h_pct <= -config.BTC_1H_PUMP_PCT
                or btc_4h_pct <= -config.BTC_4H_PUMP_PCT
            )
        elif force or not self._btc_macro_state["updated_at_bj"]:
            try:
                df_1h = self.client.get_candles(config.BTC_SYMBOL, granularity="1H", limit=6)
                if len(df_1h) >= 5:
                    cur = float(df_1h.iloc[-1]["Close"])
                    op1 = float(df_1h.iloc[-1]["Open"])
                    base4 = float(df_1h.iloc[-5]["Close"])
                    btc_1h_pct = round((cur - op1) / op1 * 100.0, 2) if op1 > 0 else 0.0
                    btc_4h_pct = round((cur - base4) / base4 * 100.0, 2) if base4 > 0 else 0.0
                    is_pumping = (
                        btc_1h_pct >= config.BTC_1H_PUMP_PCT
                        or btc_4h_pct >= config.BTC_4H_PUMP_PCT
                    )
                    is_dumping = (
                        btc_1h_pct <= -config.BTC_1H_PUMP_PCT
                        or btc_4h_pct <= -config.BTC_4H_PUMP_PCT
                    )
            except Exception:
                pass

        if is_pumping:
            main_fire = f"🟡 急拉暂缓空/正常多（BTC 1H {btc_1h_pct:+.2f}% / 4H {btc_4h_pct:+.2f}%）"
        elif is_dumping:
            main_fire = f"🟡 急砸暂缓多/正常空（BTC 1H {btc_1h_pct:+.2f}% / 4H {btc_4h_pct:+.2f}%）"
        else:
            main_fire = f"🟢 多空双开（BTC 1H {btc_1h_pct:+.2f}% / 4H {btc_4h_pct:+.2f}%）"

        if is_macro_bull:
            trend_note = "｜日线多头区(组合C仅多)"
        elif is_macro_bear:
            trend_note = "｜日线空头区(组合C仅空)"
        else:
            trend_note = "｜日线震荡区"
        label = main_fire + trend_note

        with self._lock:
            self._btc_macro_state.update(
                {
                    "prev_1d_close": prev_close,
                    "prev_1d_ma20": prev_ma20,
                    "is_macro_bull": is_macro_bull,
                    "is_macro_bear": is_macro_bear,
                    "btc_1h_pct": btc_1h_pct,
                    "btc_4h_pct": btc_4h_pct,
                    "is_pumping": is_pumping,
                    "is_dumping": is_dumping,
                    "status_label": label,
                    "updated_at_bj": _bj_now_str(),
                }
            )
            return dict(self._btc_macro_state)

    def _notify_main_event(self, text: str) -> None:
        if self.notifier is None or not config.TELEGRAM_CHAT_ID:
            return
        try:
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "🧪 查看模拟仓 /paper", "callback_data": "cmd_paper"},
                        {"text": "🗑 删掉这条", "callback_data": "del_msg"},
                    ]
                ]
            }
            self.notifier.send_text(
                text,
                chat_id=config.TELEGRAM_CHAT_ID,
                parse_mode="HTML",
                reply_markup=markup,
                disable_notification=True,
            )
        except Exception as exc:
            print(
                f"[{_bj_now_str()}] [PaperTrader] 私聊事件推送失败: "
                f"{config.redact_sensitive(exc)}"
            )

    def _fetch_next_funding_info(self, symbol: str, default_interval_h: int = 8) -> Tuple[int, int]:
        try:
            raw = self.client.get_current_fund_rate(symbol)
            if isinstance(raw, dict):
                nxt = int(safe_float(raw.get("nextUpdate"), 0.0))
                iv = int(safe_float(raw.get("fundingRateInterval"), float(default_interval_h))) or default_interval_h
                return nxt, iv
        except Exception:
            pass
        return 0, default_interval_h

    # ==================== 统一信号分发入口（玩法A + 玩法B 真强平 + 5m 急刹车） ====================

    def _dispatch_order_to_profiles(
        self,
        *,
        symbol: str,
        side: str,
        setup_mode: str,
        score: int,
        price_decimals: int,
        cur_price: float,
        slot_prices: Dict[str, float],
        sl_price: float,
        tp1_price: float,
        tp2_price: float,
        is_ultra_thin: bool,
        macro: Dict[str, Any],
        default_iv_h: int,
        ts_ms: int,
        enforce_cooldown_hours: float = 0.0,
        v_rebound_brake: bool = False,
        major_only_dispatch: bool = False,
        bypass_macro_bull: bool = False,
    ) -> Dict[str, str]:
        sym = symbol.upper()
        side = side.lower()
        expires_ms = ts_ms + int(config.PAPER_ORDER_EXPIRE_HOURS * 3_600_000)
        next_fund_ms, iv_h = self._fetch_next_funding_info(sym, default_interval_h=default_iv_h)
        results: Dict[str, str] = {}
        main_order_notice: Optional[str] = None

        with self._lock, self.conn:
            for prof in DEFAULT_PROFILES:
                if prof.major_only != major_only_dispatch:
                    continue
                if side == "short" and not prof.allow_short:
                    results[prof.account_id] = "SKIP_SIDE_DISABLED"
                    continue
                if side == "long" and not prof.allow_long:
                    results[prof.account_id] = "SKIP_SIDE_DISABLED"
                    continue

                self.conn.execute(
                    "UPDATE paper_accounts SET signals_seen = signals_seen + 1 WHERE account_id = ?",
                    (prof.account_id,),
                )

                # 0b) 5m 已收盘 V 反急刹车保护（防空单在反弹加速期迎头吃大浮亏）
                if prof.use_v_rebound_brake and side == "short" and v_rebound_brake:
                    self.conn.execute(
                        "UPDATE paper_accounts SET skipped_btc_pump = skipped_btc_pump + 1 WHERE account_id = ?",
                        (prof.account_id,),
                    )
                    results[prof.account_id] = "SKIP_5M_V_BRAKE"
                    continue

                # 1) 双向宏观风控开关校验
                if prof.use_btc_macro_trend_filter:
                    if side == "short" and macro["is_macro_bull"] and (not bypass_macro_bull):
                        self.conn.execute(
                            "UPDATE paper_accounts SET skipped_btc_bull = skipped_btc_bull + 1 WHERE account_id = ?",
                            (prof.account_id,),
                        )
                        results[prof.account_id] = "SKIP_BTC_MACRO_BULL"
                        continue
                    if side == "long" and macro["is_macro_bear"]:
                        self.conn.execute(
                            "UPDATE paper_accounts SET skipped_btc_bull = skipped_btc_bull + 1 WHERE account_id = ?",
                            (prof.account_id,),
                        )
                        results[prof.account_id] = "SKIP_BTC_MACRO_BEAR"
                        continue

                if prof.use_btc_spike_filter:
                    if side == "short" and macro["is_pumping"]:
                        self.conn.execute(
                            "UPDATE paper_accounts SET skipped_btc_pump = skipped_btc_pump + 1 WHERE account_id = ?",
                            (prof.account_id,),
                        )
                        results[prof.account_id] = "SKIP_BTC_PUMP"
                        continue
                    if side == "long" and macro["is_dumping"]:
                        self.conn.execute(
                            "UPDATE paper_accounts SET skipped_btc_pump = skipped_btc_pump + 1 WHERE account_id = ?",
                            (prof.account_id,),
                        )
                        results[prof.account_id] = "SKIP_BTC_DUMP"
                        continue

                # 2) 单币种全局互斥铁律
                dup_cnt = int(
                    self.conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM paper_orders
                        WHERE account_id = ? AND symbol = ? AND status IN ('PENDING', 'OPEN')
                        """,
                        (prof.account_id, sym),
                    ).fetchone()["cnt"]
                )
                if dup_cnt > 0:
                    self.conn.execute(
                        "UPDATE paper_accounts SET skipped_dup_sym = skipped_dup_sym + 1 WHERE account_id = ?",
                        (prof.account_id,),
                    )
                    results[prof.account_id] = "SKIP_DUP_SYMBOL"
                    continue

                if enforce_cooldown_hours > 0:
                    cd_cutoff = ts_ms - int(enforce_cooldown_hours * 3_600_000)
                    recent_cnt = int(
                        self.conn.execute(
                            """
                            SELECT COUNT(*) AS cnt FROM paper_orders
                            WHERE account_id = ? AND symbol = ? AND side = ? AND created_at_ms >= ?
                            """,
                            (prof.account_id, sym, side, cd_cutoff),
                        ).fetchone()["cnt"]
                    )
                    if recent_cnt > 0:
                        self.conn.execute(
                            "UPDATE paper_accounts SET skipped_dup_sym = skipped_dup_sym + 1 WHERE account_id = ?",
                            (prof.account_id,),
                        )
                        results[prof.account_id] = "SKIP_COOLDOWN"
                        continue

                # 3) 总并发上限 & 单方向并发上限
                active_total = int(
                    self.conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM paper_orders
                        WHERE account_id = ? AND status IN ('PENDING', 'OPEN')
                        """,
                        (prof.account_id,),
                    ).fetchone()["cnt"]
                )
                active_side = int(
                    self.conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM paper_orders
                        WHERE account_id = ? AND side = ? AND status IN ('PENDING', 'OPEN')
                        """,
                        (prof.account_id, side),
                    ).fetchone()["cnt"]
                )
                if active_total >= prof.max_concurrent or active_side >= prof.max_per_side:
                    self.conn.execute(
                        "UPDATE paper_accounts SET skipped_max_conc = skipped_max_conc + 1 WHERE account_id = ?",
                        (prof.account_id,),
                    )
                    results[prof.account_id] = "SKIP_MAX_CONCURRENT"
                    continue

                # 4) 防倒挂单批最佳点位校验
                entry_p = float(slot_prices.get(prof.entry_slot) or slot_prices.get("low") or 0.0)
                if entry_p <= 0 or sl_price <= 0 or tp1_price <= 0:
                    results[prof.account_id] = "SKIP_INVALID_LEVELS"
                    continue

                if side == "short":
                    if cur_price > 0 and entry_p < cur_price * 1.001:
                        results[prof.account_id] = "SKIP_INVERTED_SHORT"
                        continue
                    stop_dist = sl_price - entry_p
                    reward_dist = entry_p - tp1_price
                else:
                    if cur_price > 0 and entry_p > cur_price * 0.999:
                        results[prof.account_id] = "SKIP_INVERTED_LONG"
                        continue
                    stop_dist = entry_p - sl_price
                    reward_dist = tp1_price - entry_p

                if stop_dist <= entry_p * 0.005 or reward_dist <= 0:
                    results[prof.account_id] = "SKIP_INVALID_LEVELS"
                    continue
                rr_single = reward_dist / stop_dist
                if side == "long" and rr_single < config.PAPER_LONG_MIN_RR:
                    results[prof.account_id] = "SKIP_LOW_RR"
                    continue

                acc_row = self.conn.execute(
                    "SELECT balance_usdt FROM paper_accounts WHERE account_id = ?",
                    (prof.account_id,),
                ).fetchone()
                bal = float(acc_row["balance_usdt"]) if acc_row else config.PAPER_INITIAL_BALANCE_USDT
                if bal <= 20.0:
                    results[prof.account_id] = "SKIP_LOW_BALANCE"
                    continue

                # 5) 区分【玩法A：固定硬损10U+最大安全逐仓杠杆】vs【玩法B：固定10U逐仓保证金+高倍真强平】
                stop_pct = stop_dist / entry_p * 100.0
                if prof.sizing_mode == "margin_max_lev":
                    lev = max(5, int(prof.fixed_leverage or 20))
                    margin_u = min(config.PAPER_PLAY_B_MARGIN_USDT, bal * 0.20)
                    notional = margin_u * lev
                    qty = notional / entry_p
                    eff_risk = margin_u
                    liq_move = max(0.004, (1.0 / lev) - config.PAPER_MAINT_MARGIN_RATE - 0.0012)
                    liq_p = entry_p * (1.0 + liq_move) if side == "short" else entry_p * (1.0 - liq_move)
                    order_sl = liq_p  # 玩法B：真强平即逐仓止损边界
                else:
                    target_risk = (
                        config.PAPER_ULTRA_THIN_RISK_USDT
                        if is_ultra_thin
                        else config.PAPER_RISK_USDT
                    )
                    qty = target_risk / stop_dist
                    notional = qty * entry_p
                    lev = max(2, min(config.PAPER_SAFE_LEV_MAX, int(80.0 / stop_pct)))
                    max_notional = bal * 0.30 * lev
                    if notional > max_notional and max_notional > 0:
                        qty = max_notional / entry_p
                        notional = max_notional
                    eff_risk = qty * stop_dist
                    margin_u = notional / lev
                    liq_move = max(0.008, (1.0 / lev) - config.PAPER_MAINT_MARGIN_RATE - 0.0012)
                    liq_p = entry_p * (1.0 + liq_move) if side == "short" else entry_p * (1.0 - liq_move)
                    order_sl = sl_price

                last_bar_anchor = (ts_ms // 60_000) * 60_000

                self.conn.execute(
                    """
                    INSERT INTO paper_orders (
                        account_id, symbol, side, setup_mode, score, entry_slot, exit_mode,
                        sizing_mode, leverage, margin_usdt, liq_price,
                        is_ultra_thin, price_decimals, entry_price, sl_price, current_sl,
                        tp1_price, tp2_price, qty, remaining_qty, risk_usdt, notional_usdt,
                        status, next_funding_ms, funding_interval_hours,
                        created_at_ms, expires_at_ms, last_closed_bar_ms
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?)
                    """,
                    (
                        prof.account_id,
                        sym,
                        side,
                        setup_mode,
                        int(score),
                        prof.entry_slot,
                        prof.exit_mode,
                        prof.sizing_mode,
                        int(lev),
                        round(margin_u, 2),
                        liq_p,
                        1 if is_ultra_thin else 0,
                        price_decimals,
                        entry_p,
                        order_sl,
                        order_sl,
                        tp1_price,
                        tp2_price,
                        qty,
                        qty,
                        round(eff_risk, 4),
                        round(notional, 2),
                        next_fund_ms,
                        iv_h,
                        ts_ms,
                        expires_ms,
                        last_bar_anchor,
                    ),
                )
                results[prof.account_id] = "PLACED"

                if prof.is_main:
                    side_cn = "🔴空单·上方压力接针" if side == "short" else f"🟢多单·{setup_mode}"
                    main_order_notice = (
                        f"🧪 <b>V2.6 模拟实盘(玩法A)·新挂单｜{_esc(sym)} ({side_cn})</b>\n"
                        f"├─ 挂单价：<code>{fmt_price(entry_p, price_decimals)}</code> ｜ 自动安全杠杆 <b>{lev}x</b> 逐仓 (占保证金 {margin_u:.1f}U)\n"
                        f"├─ 止损 SL：<code>{fmt_price(order_sl, price_decimals)}</code> (-{stop_pct:.2f}% ｜ 硬损 {eff_risk:g}U)\n"
                        f"├─ 止盈 TP1：<code>{fmt_price(tp1_price, price_decimals)}</code> (1:{rr_single:.2f} ｜ 平50%+移无损保本博 TP2 <code>{fmt_price(tp2_price, price_decimals)}</code>)\n"
                        f"└─ <i>已同步喂给 +0.8R保本 / TP1全平 / 20x 对照账本 · 6h未接针自动撤单 · 并发 {active_total + 1}/{prof.max_concurrent}</i>"
                    )

        if main_order_notice:
            tag = "空" if side == "short" else "多"
            print(
                f"[{_bj_now_str()}] [PaperTrader] 📌 主模拟仓新挂{tag}单: {sym} @ "
                f"{fmt_price(slot_prices['low'], price_decimals)}"
            )
            self._notify_main_event(main_order_notice)

        return results

    def on_major_fib_signal(
        self,
        sig: Any,
        btc_status: Optional[BTCStatus] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, str]:
        """将 BTC/ETH 独立 Fib 1.113–1.618 反转信号仅分发至 MAJOR_FIB_BTCETH 独立账本。"""
        sym = str(getattr(sig, "symbol", "")).upper()
        side = str(getattr(sig, "side", "")).lower()
        cur_p = float(getattr(sig, "current_price", 0.0) or 0.0)
        ep = float(getattr(sig, "entry_price", 0.0) or 0.0)
        sl_p = float(getattr(sig, "sl", 0.0) or 0.0)
        tp1_p = float(getattr(sig, "tp1", 0.0) or 0.0)
        tp2_p = float(getattr(sig, "tp2", 0.0) or 0.0)
        if not sym or side not in ("long", "short") or cur_p <= 0 or ep <= 0 or sl_p <= 0 or tp1_p <= 0:
            return {}

        macro = self.refresh_btc_macro_status(btc_status=btc_status)
        ts_ms = int(now_ms if now_ms is not None else self.client.now_ms())
        tf = str(getattr(sig, "timeframe", "4H")).upper()
        cd_h = config.MAJOR_FIB_1H_COOLDOWN_HOURS if tf == "1H" else config.MAJOR_FIB_4H_COOLDOWN_HOURS
        dec = int(getattr(sig, "price_decimals", 2))
        return self._dispatch_order_to_profiles(
            symbol=sym,
            side=side,
            setup_mode=f"主流币Fib({tf} {getattr(sig, 'zone_label', '')})",
            score=80,
            price_decimals=dec,
            cur_price=cur_p,
            slot_prices={"low": ep, "mid": ep, "high": ep},
            sl_price=sl_p,
            tp1_price=tp1_p,
            tp2_price=tp2_p,
            is_ultra_thin=False,
            macro=macro,
            default_iv_h=8,
            ts_ms=ts_ms,
            enforce_cooldown_hours=cd_h,
            v_rebound_brake=False,
            major_only_dispatch=True,
        )

    def on_signal(
        self,
        signal: CandidateSignal,
        btc_status: Optional[BTCStatus] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, str]:
        if not signal.has_valid_entry or signal.sl <= 0 or signal.tp1 <= 0:
            return {}
        macro = self.refresh_btc_macro_status(btc_status=btc_status or signal.btc_status)
        ts_ms = int(now_ms if now_ms is not None else self.client.now_ms())
        try:
            iv_h = int(float(signal.funding_interval_hours or "8"))
        except ValueError:
            iv_h = 8

        return self._dispatch_order_to_profiles(
            symbol=signal.symbol,
            side="short",
            setup_mode=signal.setup_mode,
            score=int(signal.score_result.total_score),
            price_decimals=signal.price_decimals,
            cur_price=float(signal.price),
            slot_prices={
                "low": float(signal.entry_low),
                "mid": float(signal.entry_mid),
                "high": float(signal.entry_high),
            },
            sl_price=float(signal.sl),
            tp1_price=float(signal.tp1),
            tp2_price=float(signal.tp2),
            is_ultra_thin=bool(signal.is_ultra_thin),
            macro=macro,
            default_iv_h=iv_h,
            ts_ms=ts_ms,
            enforce_cooldown_hours=config.COOLDOWN_HOURS,
            v_rebound_brake=bool(getattr(signal, "v_rebound_brake", False)),
            bypass_macro_bull=bool(getattr(signal, "is_elite_resonance", False)),
        )

    def on_long_signal(
        self,
        long_item: Dict[str, Any],
        btc_status: Optional[BTCStatus] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, str]:
        sym = str(long_item.get("symbol", "")).upper()
        cur_p = float(long_item.get("price") or 0.0)
        sup_low = float(long_item.get("entry_low") or 0.0)
        sup_high = float(long_item.get("entry_high") or 0.0)
        sl_p = float(long_item.get("sl") or 0.0)
        tp1_p = float(long_item.get("tp1") or 0.0)
        tp2_p = float(long_item.get("tp2") or 0.0)
        if not sym or cur_p <= 0 or sup_low <= 0 or sup_high <= 0 or sl_p <= 0 or tp1_p <= 0:
            return {}

        macro = self.refresh_btc_macro_status(btc_status=btc_status)
        ts_ms = int(now_ms if now_ms is not None else self.client.now_ms())
        dec = int(long_item.get("decimals") or infer_price_decimals(cur_p))
        sup_mid = (sup_low + sup_high) / 2.0

        bid_first = min(sup_high, cur_p * 0.997)
        bid_mid = min(sup_mid, cur_p * 0.995)
        bid_deep = min(sup_low, cur_p * 0.992)
        is_thin = float(long_item.get("fut_vol_m") or 10.0) < (config.ULTRA_THIN_VOL_24H / 1e6)

        return self._dispatch_order_to_profiles(
            symbol=sym,
            side="long",
            setup_mode="VWAP回踩低多",
            score=int(round(min(99.0, max(60.0, 65.0 + float(long_item.get("alpha_4h_pct") or 0.0) * 2.0)))),
            price_decimals=dec,
            cur_price=cur_p,
            slot_prices={"low": bid_first, "mid": bid_mid, "high": bid_deep},
            sl_price=sl_p,
            tp1_price=tp1_p,
            tp2_price=tp2_p,
            is_ultra_thin=is_thin,
            macro=macro,
            default_iv_h=8,
            ts_ms=ts_ms,
            enforce_cooldown_hours=config.PAPER_LONG_COOLDOWN_HOURS,
        )

    def on_pa_smc_setup(
        self,
        setup: Any,
        btc_status: Optional[BTCStatus] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, str]:
        """接收 PA / SMC / AB=CD 高分 Setup 并送入多空混合模拟实盘。"""
        if not setup.has_plan or setup.entry_price <= 0 or setup.sl <= 0 or setup.tp1 <= 0:
            return {}
        macro = self.refresh_btc_macro_status(btc_status=btc_status)
        ts_ms = int(now_ms if now_ms is not None else self.client.now_ms())
        is_thin = float(setup.usdt_vol_24h) < config.ULTRA_THIN_VOL_24H
        mid_p = (setup.entry_low + setup.entry_high) / 2.0 if (setup.entry_low > 0 and setup.entry_high > 0) else setup.entry_price
        return self._dispatch_order_to_profiles(
            symbol=setup.symbol,
            side=setup.direction,
            setup_mode=setup.pattern_label_cn,
            score=int(setup.score),
            price_decimals=int(setup.price_decimals),
            cur_price=float(setup.price),
            slot_prices={
                "low": float(setup.entry_price),
                "mid": float(mid_p),
                "high": float(setup.entry_low if setup.direction == "long" else setup.entry_high),
            },
            sl_price=float(setup.sl),
            tp1_price=float(setup.tp1),
            tp2_price=float(setup.tp2),
            is_ultra_thin=is_thin,
            macro=macro,
            default_iv_h=8,
            ts_ms=ts_ms,
            enforce_cooldown_hours=config.PAPER_LONG_COOLDOWN_HOURS,
        )

    # ==================== 1m 双向撮合、真实逐仓强平与资金费率结算 ====================

    @staticmethod
    def _slip_ratio(is_ultra_thin: int) -> float:
        return config.PAPER_SLIPPAGE_THIN if is_ultra_thin else config.PAPER_SLIPPAGE_NORMAL

    def _settle_funding_if_due(
        self,
        order: Dict[str, Any],
        mark_price: float,
        ticker: Optional[Dict[str, Any]],
        server_now_ms: int,
    ) -> None:
        nxt_ms = int(order["next_funding_ms"] or 0)
        iv_ms = max(1, int(order["funding_interval_hours"] or 8)) * 3_600_000

        if nxt_ms <= 0:
            fetched_nxt, fetched_iv = self._fetch_next_funding_info(
                order["symbol"], default_interval_h=int(order["funding_interval_hours"] or 8)
            )
            if fetched_nxt > 0:
                order["next_funding_ms"] = fetched_nxt
                order["funding_interval_hours"] = fetched_iv
            return

        if server_now_ms < nxt_ms or mark_price <= 0 or float(order["remaining_qty"]) <= 0:
            return

        fund_rate = 0.0
        if ticker is not None and ticker.get("fundingRate") not in (None, ""):
            fund_rate = safe_float(ticker.get("fundingRate"), 0.0)
        else:
            try:
                raw = self.client.get_current_fund_rate(order["symbol"])
                if isinstance(raw, dict):
                    fund_rate = safe_float(raw.get("fundingRate"), 0.0)
            except Exception:
                fund_rate = 0.0

        notional_now = float(order["remaining_qty"]) * mark_price
        side = str(order.get("side") or "short").lower()
        delta_funding = round(
            notional_now * fund_rate if side == "short" else -notional_now * fund_rate,
            4,
        )
        order["funding_pnl_usdt"] = round(float(order["funding_pnl_usdt"]) + delta_funding, 4)

        fetched_nxt, fetched_iv = self._fetch_next_funding_info(
            order["symbol"], default_interval_h=int(order["funding_interval_hours"] or 8)
        )
        if fetched_nxt > server_now_ms:
            order["next_funding_ms"] = fetched_nxt
            order["funding_interval_hours"] = fetched_iv
        else:
            while nxt_ms <= server_now_ms:
                nxt_ms += iv_ms
            order["next_funding_ms"] = nxt_ms

        self.conn.execute(
            "UPDATE paper_accounts SET balance_usdt = balance_usdt + ? WHERE account_id = ?",
            (delta_funding, order["account_id"]),
        )

    def _finalize_liquidation(self, order: Dict[str, Any], closed_at_ms: int) -> float:
        """玩法B 逐仓强平结算：严格封顶亏损为逐仓保证金（-margin_usdt，绝不穿仓）。"""
        margin_u = float(order.get("margin_usdt") or order.get("risk_usdt") or 10.0)
        liq_p = float(order.get("liq_price") or order.get("current_sl") or 0.0)
        rem_qty = float(order["remaining_qty"])
        entry_p = float(order["entry_price"])
        entry_fee = entry_p * rem_qty * config.PAPER_MAKER_FEE
        liq_fee = liq_p * rem_qty * config.PAPER_TAKER_FEE

        order["realized_pnl_usdt"] = round(-margin_u + entry_fee + liq_fee, 4)
        order["fees_usdt"] = round(float(order["fees_usdt"]) + entry_fee + liq_fee, 4)
        order["remaining_qty"] = 0.0
        order["status"] = "CLOSED"
        order["close_reason"] = "LIQUIDATED"
        order["exit_price"] = liq_p
        order["closed_at_ms"] = int(closed_at_ms)

        total_net = round(-margin_u + float(order["funding_pnl_usdt"]), 4)
        order["net_pnl_usdt"] = total_net
        order["net_r"] = round(total_net / margin_u, 2) if margin_u > 0 else -1.0

        self.conn.execute(
            "UPDATE paper_accounts SET balance_usdt = balance_usdt + ? WHERE account_id = ?",
            (round(-margin_u, 4), order["account_id"]),
        )
        return total_net

    def _finalize_close(
        self,
        order: Dict[str, Any],
        exit_price: float,
        close_reason: str,
        closed_at_ms: int,
        is_taker: bool,
    ) -> float:
        rem_qty = float(order["remaining_qty"])
        entry_p = float(order["entry_price"])
        side = str(order.get("side") or "short").lower()
        slip_r = self._slip_ratio(int(order["is_ultra_thin"])) if is_taker else 0.0
        fee_rate = config.PAPER_TAKER_FEE if is_taker else config.PAPER_MAKER_FEE

        if side == "short":
            eff_exit = exit_price * (1.0 + slip_r)
            gross_leg = (entry_p - exit_price) * rem_qty
            slip_cost = (eff_exit - exit_price) * rem_qty
        else:
            eff_exit = exit_price * (1.0 - slip_r)
            gross_leg = (exit_price - entry_p) * rem_qty
            slip_cost = (exit_price - eff_exit) * rem_qty

        exit_fee = eff_exit * rem_qty * fee_rate
        entry_fee_leg = entry_p * rem_qty * config.PAPER_MAKER_FEE
        leg_net = gross_leg - slip_cost - exit_fee - entry_fee_leg

        # 逐仓保护：单笔最大亏损不得超过逐仓保证金
        margin_u = float(order.get("margin_usdt") or 0.0)
        if margin_u > 0 and leg_net < -margin_u:
            leg_net = -margin_u

        order["realized_pnl_usdt"] = round(float(order["realized_pnl_usdt"]) + gross_leg, 4)
        order["fees_usdt"] = round(float(order["fees_usdt"]) + exit_fee + entry_fee_leg, 4)
        order["slippage_usdt"] = round(float(order["slippage_usdt"]) + slip_cost, 4)
        order["remaining_qty"] = 0.0
        order["status"] = "CLOSED"
        order["close_reason"] = close_reason
        order["exit_price"] = eff_exit
        order["closed_at_ms"] = int(closed_at_ms)

        total_net = round(
            float(order["realized_pnl_usdt"])
            - float(order["fees_usdt"])
            - float(order["slippage_usdt"])
            + float(order["funding_pnl_usdt"]),
            4,
        )
        if margin_u > 0 and total_net < (-margin_u + float(order["funding_pnl_usdt"])):
            total_net = round(-margin_u + float(order["funding_pnl_usdt"]), 4)

        risk_u = float(order["risk_usdt"])
        order["net_pnl_usdt"] = total_net
        order["net_r"] = round(total_net / risk_u, 2) if risk_u > 0 else 0.0

        self.conn.execute(
            "UPDATE paper_accounts SET balance_usdt = balance_usdt + ? WHERE account_id = ?",
            (round(leg_net, 4), order["account_id"]),
        )
        return total_net

    def _take_partial_tp1(self, order: Dict[str, Any], tp1_price: float) -> float:
        """V2.6 实证出场：触及 TP1 时按 Maker 平仓 50% 落袋，剩余 50% 止损移至无损保本位博 TP2。"""
        rem_qty = float(order["remaining_qty"])
        close_qty = rem_qty * config.PAPER_EXIT_TP1_PARTIAL_RATIO
        keep_qty = max(0.0, rem_qty - close_qty)
        entry_p = float(order["entry_price"])
        side = str(order.get("side") or "short").lower()

        gross1 = (
            (entry_p - tp1_price) * close_qty
            if side == "short"
            else (tp1_price - entry_p) * close_qty
        )
        entry_fee1 = entry_p * close_qty * config.PAPER_MAKER_FEE
        exit_fee1 = tp1_price * close_qty * config.PAPER_MAKER_FEE
        leg1_net = gross1 - entry_fee1 - exit_fee1

        be_p = (
            entry_p * (1.0 - config.BREAKEVEN_FEE_RATIO)
            if side == "short"
            else entry_p * (1.0 + config.BREAKEVEN_FEE_RATIO)
        )
        order["tp1_hit"] = 1
        order["be_moved"] = 1
        order["tp1_realized_pnl_usdt"] = round(leg1_net, 4)
        order["realized_pnl_usdt"] = round(float(order["realized_pnl_usdt"]) + gross1, 4)
        order["fees_usdt"] = round(float(order["fees_usdt"]) + entry_fee1 + exit_fee1, 4)
        order["remaining_qty"] = keep_qty
        order["current_sl"] = be_p

        self.conn.execute(
            "UPDATE paper_accounts SET balance_usdt = balance_usdt + ? WHERE account_id = ?",
            (round(leg1_net, 4), order["account_id"]),
        )
        return leg1_net

    def _step_order_on_bar(
        self,
        order: Dict[str, Any],
        bar_ts_ms: int,
        op: float,
        hi: float,
        lo: float,
        cl: float,
        is_closed_bar: bool,
    ) -> Optional[str]:
        pen = config.PAPER_PENETRATION_RATIO
        status = order["status"]
        side = str(order.get("side") or "short").lower()
        sizing_mode = str(order.get("sizing_mode") or "risk_fixed")
        exit_mode = str(order.get("exit_mode") or "tp1_50_be")
        entry_p = float(order["entry_price"])
        sl_p = float(order["current_sl"])
        tp1_p = float(order["tp1_price"])
        tp2_p = float(order["tp2_price"])
        event: Optional[str] = None

        if status == "PENDING":
            if bar_ts_ms >= int(order["expires_at_ms"]):
                order["status"] = "CANCELED"
                order["close_reason"] = "CANCEL_EXPIRED_6H"
                order["closed_at_ms"] = int(order["expires_at_ms"])
                return "CANCELED"

            if side == "short":
                missed_tp1 = lo <= tp1_p and hi < entry_p * (1.0 + pen)
                gap_sl = op > entry_p * 1.005 and hi >= sl_p
                filled_hit = hi >= entry_p * (1.0 + pen)
                same_bar_sl = hi >= sl_p
            else:
                missed_tp1 = hi >= tp1_p and lo > entry_p * (1.0 - pen)
                gap_sl = op < entry_p * 0.995 and lo <= sl_p
                filled_hit = lo <= entry_p * (1.0 - pen)
                same_bar_sl = lo <= sl_p

            if missed_tp1:
                order["status"] = "CANCELED"
                order["close_reason"] = "CANCEL_TP1_MISS"
                order["closed_at_ms"] = bar_ts_ms
                return "CANCELED"

            if gap_sl:
                order["status"] = "CANCELED"
                order["close_reason"] = "CANCEL_SL_BREAK"
                order["closed_at_ms"] = bar_ts_ms
                return "CANCELED"

            if filled_hit:
                order["status"] = "OPEN"
                order["filled_at_ms"] = bar_ts_ms
                event = "FILLED"
                if same_bar_sl:
                    if sizing_mode == "margin_max_lev":
                        self._finalize_liquidation(order, closed_at_ms=bar_ts_ms)
                    else:
                        self._finalize_close(
                            order, exit_price=sl_p, close_reason="SL", closed_at_ms=bar_ts_ms, is_taker=True
                        )
                    return "CLOSED"
                return event

        elif status == "OPEN":
            sl_hit = (hi >= sl_p) if side == "short" else (lo <= sl_p)
            tp1_already = int(order.get("tp1_hit") or 0) == 1

            # 1) 悲观原则：无论处于哪个阶段，均先判强平/止损（含已移至保本的 current_sl）
            if sl_hit:
                if sizing_mode == "margin_max_lev" and not tp1_already:
                    self._finalize_liquidation(order, closed_at_ms=bar_ts_ms)
                else:
                    if tp1_already:
                        c_reason = "TP1_THEN_BE"
                    elif int(order.get("be_moved") or 0) == 1:
                        c_reason = "EARLY_BE_EXIT"
                    else:
                        c_reason = "SL"
                    self._finalize_close(
                        order, exit_price=sl_p, close_reason=c_reason, closed_at_ms=bar_ts_ms, is_taker=True
                    )
                return "CLOSED"

            if not tp1_already:
                # 2) TP1 穿透止盈：tp1_50_be 落袋 50% + 移保本（下一根 K 线再判 TP2/保本，零同根未来函数）
                tp1_hit_bar = (
                    (lo <= tp1_p * (1.0 - pen))
                    if side == "short"
                    else (hi >= tp1_p * (1.0 + pen))
                )
                if tp1_hit_bar:
                    if exit_mode == "tp1_50_be":
                        self._take_partial_tp1(order, tp1_price=tp1_p)
                        return "TP1_PARTIAL"
                    self._finalize_close(
                        order, exit_price=tp1_p, close_reason="TP1_FULL", closed_at_ms=bar_ts_ms, is_taker=False
                    )
                    return "CLOSED"

                # 2b) 可选 +0.8R 提前推无损保本（严格在先判止损之后触发，仅对后续 K 线生效，零未来函数）
                prof = PROFILE_MAP.get(order["account_id"])
                early_be_r = float(prof.early_be_r) if prof else 0.0
                if early_be_r > 0 and int(order.get("be_moved") or 0) == 0:
                    orig_sl = float(order["sl_price"])
                    risk_d = abs(orig_sl - entry_p)
                    if risk_d > 0:
                        trig_p = (
                            entry_p - early_be_r * risk_d
                            if side == "short"
                            else entry_p + early_be_r * risk_d
                        )
                        be_hit = (lo <= trig_p) if side == "short" else (hi >= trig_p)
                        if be_hit:
                            be_p = (
                                entry_p * (1.0 - config.BREAKEVEN_FEE_RATIO)
                                if side == "short"
                                else entry_p * (1.0 + config.BREAKEVEN_FEE_RATIO)
                            )
                            order["current_sl"] = be_p
                            order["be_moved"] = 1
                            event = "EARLY_BE"
            else:
                # 3) TP1 已落袋 50%，剩 50% 尾仓无损博 TP2
                tp2_hit_bar = (
                    (lo <= tp2_p * (1.0 - pen))
                    if side == "short"
                    else (hi >= tp2_p * (1.0 + pen))
                )
                if tp2_p > 0 and tp2_hit_bar:
                    self._finalize_close(
                        order, exit_price=tp2_p, close_reason="TP2_FULL", closed_at_ms=bar_ts_ms, is_taker=False
                    )
                    return "CLOSED"

            # 4) 持仓满 48 小时超时市价平仓
            max_hold_ms = int(config.PAPER_MAX_HOLD_HOURS * 3_600_000)
            if int(order["filled_at_ms"]) > 0 and (bar_ts_ms - int(order["filled_at_ms"])) >= max_hold_ms:
                self._finalize_close(
                    order, exit_price=cl, close_reason="TIMEOUT_48H", closed_at_ms=bar_ts_ms, is_taker=True
                )
                return "CLOSED"

        if is_closed_bar and bar_ts_ms > int(order["last_closed_bar_ms"]):
            order["last_closed_bar_ms"] = bar_ts_ms
        return event

    def _save_order(self, order: Dict[str, Any]) -> None:
        self.conn.execute(
            """
            UPDATE paper_orders SET
                current_sl = ?, remaining_qty = ?, status = ?, close_reason = ?,
                tp1_hit = ?, be_moved = ?, tp1_realized_pnl_usdt = ?, realized_pnl_usdt = ?,
                fees_usdt = ?, slippage_usdt = ?, funding_pnl_usdt = ?,
                net_pnl_usdt = ?, net_r = ?, exit_price = ?,
                next_funding_ms = ?, funding_interval_hours = ?,
                filled_at_ms = ?, closed_at_ms = ?, last_closed_bar_ms = ?
            WHERE id = ?
            """,
            (
                float(order["current_sl"]),
                float(order["remaining_qty"]),
                str(order["status"]),
                str(order["close_reason"]),
                int(order["tp1_hit"]),
                int(order.get("be_moved") or 0),
                float(order["tp1_realized_pnl_usdt"]),
                float(order["realized_pnl_usdt"]),
                float(order["fees_usdt"]),
                float(order["slippage_usdt"]),
                float(order["funding_pnl_usdt"]),
                float(order["net_pnl_usdt"]),
                float(order["net_r"]),
                float(order["exit_price"]),
                int(order["next_funding_ms"]),
                int(order["funding_interval_hours"]),
                int(order["filled_at_ms"]),
                int(order["closed_at_ms"]),
                int(order["last_closed_bar_ms"]),
                int(order["id"]),
            ),
        )

    def _update_equity_watermarks(self, price_map: Dict[str, float]) -> None:
        acc_rows = self.conn.execute("SELECT * FROM paper_accounts").fetchall()
        for acc in acc_rows:
            aid = acc["account_id"]
            if aid not in PROFILE_MAP:
                continue
            bal = float(acc["balance_usdt"])
            open_rows = self.conn.execute(
                "SELECT symbol, side, entry_price, remaining_qty, margin_usdt FROM paper_orders WHERE account_id = ? AND status = 'OPEN'",
                (aid,),
            ).fetchall()
            upnl = 0.0
            for r in open_rows:
                cur_p = price_map.get(r["symbol"], float(r["entry_price"]))
                rem = float(r["remaining_qty"])
                ep = float(r["entry_price"])
                side = str(r["side"] or "short").lower()
                gross = (ep - cur_p) * rem if side == "short" else (cur_p - ep) * rem
                val = gross - (ep * rem * config.PAPER_MAKER_FEE)
                m_u = float(r["margin_usdt"] or 0.0)
                if m_u > 0 and val < -m_u:
                    val = -m_u
                upnl += val
            equity = bal + upnl
            peak = max(float(acc["peak_equity_usdt"]), equity)
            dd_pct = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
            max_dd = max(float(acc["max_drawdown_pct"]), dd_pct)
            self.conn.execute(
                """
                UPDATE paper_accounts
                SET peak_equity_usdt = ?, max_drawdown_pct = ?
                WHERE account_id = ?
                """,
                (round(peak, 4), round(max_dd, 2), aid),
            )

    def tick(self, notify: bool = True) -> int:
        server_now_ms = self.client.now_ms()
        self.refresh_btc_macro_status(force=False)

        with self._lock:
            active_rows = self.conn.execute(
                "SELECT * FROM paper_orders WHERE status IN ('PENDING', 'OPEN') ORDER BY id ASC"
            ).fetchall()
            active_orders = [dict(r) for r in active_rows if r["account_id"] in PROFILE_MAP]

        if not active_orders:
            return 0

        needed_syms = sorted({o["symbol"] for o in active_orders})

        ticker_map: Dict[str, Dict[str, Any]] = {}
        price_map: Dict[str, float] = {}
        try:
            tickers = self.client.get_tickers()
            for t in tickers:
                sym = str(t.get("symbol", "")).upper()
                if sym in needed_syms:
                    ticker_map[sym] = t
                    p = safe_float(t.get("markPrice") or t.get("lastPr"))
                    if p > 0:
                        price_map[sym] = p
        except Exception as exc:
            print(
                f"[{_bj_now_str()}] [PaperTrader] 拉取 tickers 失败: "
                f"{config.redact_sensitive(exc)}"
            )

        bars_by_sym: Dict[str, Tuple[int, List[Tuple[int, float, float, float, float]]]] = {}
        for sym in needed_syms:
            sym_orders = [o for o in active_orders if o["symbol"] == sym]
            oldest_bar_ms = min(int(o["last_closed_bar_ms"] or o["created_at_ms"]) for o in sym_orders)
            gap_sec = max(60, (server_now_ms - oldest_bar_ms) // 1000)
            if gap_sec <= 11_000:
                gran, step_ms, limit = "1m", 60_000, min(200, max(15, int(gap_sec // 60) + 5))
            else:
                gran, step_ms, limit = "5m", 300_000, min(200, max(30, int(gap_sec // 300) + 5))
            try:
                df = self.client.get_candles(sym, granularity=gran, limit=limit)
                bars: List[Tuple[int, float, float, float, float]] = []
                for ts_idx, row in df.iterrows():
                    bars.append(
                        (
                            int(ts_idx.timestamp() * 1000),
                            float(row["Open"]),
                            float(row["High"]),
                            float(row["Low"]),
                            float(row["Close"]),
                        )
                    )
                bars_by_sym[sym] = (step_ms, bars)
            except Exception as exc:
                print(
                    f"[{_bj_now_str()}] [PaperTrader] 拉取 {sym} {gran} K线失败: "
                    f"{config.redact_sensitive(exc)}"
                )

        notices: List[str] = []
        changed = 0

        with self._lock, self.conn:
            for order in active_orders:
                sym = order["symbol"]
                dec = int(order["price_decimals"] or 4)
                is_main = order["account_id"] == MAIN_ACCOUNT_ID
                orig_status = order["status"]
                orig_tp1_hit = int(order["tp1_hit"])
                orig_be_moved = int(order.get("be_moved") or 0)
                orig_sl = float(order["current_sl"])
                orig_fund = float(order["funding_pnl_usdt"])
                orig_last_bar = int(order["last_closed_bar_ms"])

                step_ms, bars = bars_by_sym.get(sym, (60_000, []))
                last_done_ms = int(order["last_closed_bar_ms"])
                created_ms = int(order["created_at_ms"])

                for bar_ts, op, hi, lo, cl in bars:
                    if bar_ts + step_ms > server_now_ms:
                        continue
                    if bar_ts <= last_done_ms or bar_ts < created_ms:
                        continue
                    if order["status"] not in ("PENDING", "OPEN"):
                        break

                    if order["status"] == "OPEN" and bar_ts <= int(order["filled_at_ms"]):
                        order["last_closed_bar_ms"] = max(int(order["last_closed_bar_ms"]), bar_ts)
                        continue

                    ev = self._step_order_on_bar(order, bar_ts, op, hi, lo, cl, is_closed_bar=True)
                    if bar_ts > int(order["last_closed_bar_ms"]):
                        order["last_closed_bar_ms"] = bar_ts
                    if is_main and ev:
                        notices.append(self._format_event_notice(order, ev, dec))

                live_p = price_map.get(sym, 0.0)
                if live_p > 0 and order["status"] in ("PENDING", "OPEN"):
                    ev = self._step_order_on_bar(
                        order, server_now_ms, live_p, live_p, live_p, live_p, is_closed_bar=False
                    )
                    if is_main and ev:
                        notices.append(self._format_event_notice(order, ev, dec))

                if order["status"] == "OPEN":
                    self._settle_funding_if_due(
                        order,
                        mark_price=live_p or float(order["entry_price"]),
                        ticker=ticker_map.get(sym),
                        server_now_ms=server_now_ms,
                    )

                if (
                    order["status"] != orig_status
                    or int(order["tp1_hit"]) != orig_tp1_hit
                    or int(order.get("be_moved") or 0) != orig_be_moved
                    or float(order["current_sl"]) != orig_sl
                    or float(order["funding_pnl_usdt"]) != orig_fund
                    or int(order["last_closed_bar_ms"]) != orig_last_bar
                ):
                    self._save_order(order)
                    changed += 1

            self._last_prices.update(price_map)
            self._update_equity_watermarks(self._last_prices)

        if notify:
            for msg in notices:
                if msg:
                    self._notify_main_event(msg)

        return changed

    def _format_event_notice(self, order: Dict[str, Any], event: str, dec: int) -> str:
        sym = order["symbol"]
        side = str(order.get("side") or "short").lower()
        side_cn = "空单" if side == "short" else "多单"
        ep = float(order["entry_price"])
        sl = float(order["current_sl"])
        tp1 = float(order["tp1_price"])
        lev = int(order.get("leverage") or 10)
        acc = self.conn.execute(
            "SELECT balance_usdt FROM paper_accounts WHERE account_id = ?",
            (order["account_id"],),
        ).fetchone()
        bal = float(acc["balance_usdt"]) if acc else config.PAPER_INITIAL_BALANCE_USDT

        if event == "FILLED":
            return (
                f"✅ <b>模拟实盘(玩法A)·限价成交｜{_esc(sym)} ({side_cn} {lev}x逐仓)</b>\n"
                f"├─ 成交均价：<code>{fmt_price(ep, dec)}</code> ｜ 数量：<code>{format_coin_qty(float(order['qty']))}</code>\n"
                f"├─ 标记止损：<code>{fmt_price(sl, dec)}</code> ｜ 止盈 TP1：<code>{fmt_price(tp1, dec)}</code>\n"
                f"└─ <i>已按 0.05% 穿透成交，正在逐分钟盯盘结算（含真实费率与滑点）。</i>"
            )
        if event == "TP1_PARTIAL":
            tp1_pnl = float(order.get("tp1_realized_pnl_usdt") or 0.0)
            tp2 = float(order.get("tp2_price") or 0.0)
            return (
                f"🎯 <b>V2.6 模拟实盘·TP1 落袋 50%｜{_esc(sym)} ({side_cn})</b>\n"
                f"├─ 首半仓净落袋：<b>{tp1_pnl:+.2f}U</b>（TP1 <code>{fmt_price(tp1, dec)}</code>）\n"
                f"├─ 尾仓 50% 保护：止损已自动移至无损保本 <code>{fmt_price(sl, dec)}</code>\n"
                f"└─ 下一目标 TP2：<code>{fmt_price(tp2, dec)}</code> ｜ 当前余额 <code>{bal:.2f}</code> U"
            )
        if event == "EARLY_BE":
            return (
                f"🛡 <b>V2.6 模拟实盘·浮盈推保本｜{_esc(sym)} ({side_cn})</b>\n"
                f"└─ 浮盈已达 +0.8R，止损已自动移至无损保本位 <code>{fmt_price(sl, dec)}</code>"
            )
        if event == "CLOSED":
            reason = str(order["close_reason"])
            net_u = float(order["net_pnl_usdt"])
            net_r = float(order["net_r"])
            ex_p = float(order["exit_price"])
            emoji = "🎯" if net_u >= 0 else "❌"
            reason_cn = {
                "TP1_FULL": "止盈 TP1 全平落袋",
                "TP2_FULL": "止盈 TP1(50%)+TP2(50%) 全胜落袋",
                "TP1_THEN_BE": "TP1落袋50% + 尾仓保本离场",
                "EARLY_BE_EXIT": "浮盈+0.8R后保本离场",
                "SL": "触及止损 SL（含滑点）",
                "LIQUIDATED": "💥逐仓强平爆仓",
                "TIMEOUT_48H": "持仓满 48h 超时平仓",
            }.get(reason, reason)
            friction = float(order["fees_usdt"]) + float(order["slippage_usdt"])
            return (
                f"{emoji} <b>模拟实盘·平仓结算｜{_esc(sym)} ({side_cn}·{reason_cn})</b>\n"
                f"├─ 开仓：<code>{fmt_price(ep, dec)}</code> → 平仓：<code>{fmt_price(ex_p, dec)}</code>\n"
                f"├─ 本笔净盈亏：<b>{net_u:+.2f}U</b> (<b>{net_r:+.2f}R</b>) <i>(费滑 -{friction:.2f}U ｜ 资金费 {float(order['funding_pnl_usdt']):+.2f}U)</i>\n"
                f"└─ 当前模拟余额：<code>{bal:.2f}</code> U"
            )
        if event == "CANCELED":
            reason_cn = {
                "CANCEL_EXPIRED_6H": "挂单满 6 小时未接针，自动撤单释放名额",
                "CANCEL_TP1_MISS": "未成交前已直接触及 TP1（踏空撤单）",
                "CANCEL_SL_BREAK": "未成交前已跳空冲穿止损（结构失效撤单）",
            }.get(str(order["close_reason"]), "挂单失效撤单")
            return (
                f"🧹 <b>模拟实盘·自动撤单｜{_esc(sym)} ({side_cn})</b>\n"
                f"└─ 原因：{reason_cn}（挂单价 <code>{fmt_price(ep, dec)}</code>）"
            )
        return ""

    # ==================== 生成 /paper 卡片完整快照数据 ====================

    def _summarize_account(
        self, acc_row: Dict[str, Any], price_map: Dict[str, float]
    ) -> Dict[str, Any]:
        aid = acc_row["account_id"]
        init_bal = float(acc_row["initial_balance"])
        bal = float(acc_row["balance_usdt"])

        closed_rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND status = 'CLOSED' ORDER BY closed_at_ms DESC",
                (aid,),
            ).fetchall()
        ]
        open_rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND status = 'OPEN' ORDER BY filled_at_ms DESC",
                (aid,),
            ).fetchall()
        ]
        pending_rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND status = 'PENDING' ORDER BY created_at_ms DESC",
                (aid,),
            ).fetchall()
        ]
        canceled_cnt = int(
            self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM paper_orders WHERE account_id = ? AND status = 'CANCELED'",
                (aid,),
            ).fetchone()["cnt"]
        )

        total_upnl = 0.0
        enriched_open: List[Dict[str, Any]] = []
        for r in open_rows:
            cur_p = price_map.get(r["symbol"], float(r["entry_price"]))
            ep = float(r["entry_price"])
            rem = float(r["remaining_qty"])
            side = str(r.get("side") or "short").lower()
            gross = (ep - cur_p) * rem if side == "short" else (cur_p - ep) * rem
            upnl = gross - (ep * rem * config.PAPER_MAKER_FEE)
            m_u = float(r.get("margin_usdt") or 0.0)
            if m_u > 0 and upnl < -m_u:
                upnl = -m_u
            upnl_pct = (
                ((ep - cur_p) / ep * 100.0) if side == "short" else ((cur_p - ep) / ep * 100.0)
            ) if ep > 0 else 0.0
            total_upnl += upnl
            item = dict(r)
            item["side"] = side
            item["cur_price"] = cur_p
            item["upnl_usdt"] = round(upnl, 2)
            item["upnl_pct"] = round(upnl_pct, 2)
            enriched_open.append(item)

        enriched_pending: List[Dict[str, Any]] = []
        for r in pending_rows:
            cur_p = price_map.get(r["symbol"], 0.0)
            ep = float(r["entry_price"])
            dist_pct = ((ep - cur_p) / cur_p * 100.0) if (cur_p > 0 and ep > 0) else 0.0
            item = dict(r)
            item["side"] = str(r.get("side") or "short").lower()
            item["cur_price"] = cur_p
            item["dist_pct"] = round(dist_pct, 2)
            enriched_pending.append(item)

        wins = [r for r in closed_rows if float(r["net_pnl_usdt"]) > 0]
        losses = [r for r in closed_rows if float(r["net_pnl_usdt"]) <= 0]
        liq_cnt = sum(1 for r in closed_rows if str(r.get("close_reason")) == "LIQUIDATED")
        closed_cnt = len(closed_rows)
        win_rate = (len(wins) / closed_cnt * 100.0) if closed_cnt > 0 else 0.0

        short_closed = [r for r in closed_rows if str(r.get("side") or "short").lower() == "short"]
        long_closed = [r for r in closed_rows if str(r.get("side") or "short").lower() == "long"]
        short_wins = sum(1 for r in short_closed if float(r["net_pnl_usdt"]) > 0)
        long_wins = sum(1 for r in long_closed if float(r["net_pnl_usdt"]) > 0)
        short_net_r = round(sum(float(r["net_r"]) for r in short_closed), 2)
        long_net_r = round(sum(float(r["net_r"]) for r in long_closed), 2)

        gross_win = sum(float(r["net_pnl_usdt"]) for r in wins)
        gross_loss = abs(sum(float(r["net_pnl_usdt"]) for r in losses))
        pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

        net_r_closed = sum(float(r["net_r"]) for r in closed_rows)
        total_fees = sum(float(r["fees_usdt"]) for r in closed_rows)
        total_slip = sum(float(r["slippage_usdt"]) for r in closed_rows)
        total_funding = sum(float(r["funding_pnl_usdt"]) for r in closed_rows) + sum(
            float(r["funding_pnl_usdt"]) for r in open_rows
        )

        equity = round(bal + total_upnl, 2)
        total_pnl_u = round(equity - init_bal, 2)
        total_pnl_pct = round((total_pnl_u / init_bal * 100.0) if init_bal > 0 else 0.0, 2)
        peak = max(float(acc_row["peak_equity_usdt"]), equity)
        cur_dd = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        max_dd = round(max(float(acc_row["max_drawdown_pct"]), cur_dd), 2)

        prof = PROFILE_MAP[aid]
        return {
            "account_id": aid,
            "display_name": prof.display_name,
            "short_name": prof.short_name,
            "sizing_mode": prof.sizing_mode,
            "max_concurrent": prof.max_concurrent,
            "max_per_side": prof.max_per_side,
            "initial_balance": init_bal,
            "balance_usdt": round(bal, 2),
            "unrealized_pnl_usdt": round(total_upnl, 2),
            "equity_usdt": equity,
            "total_pnl_usdt": total_pnl_u,
            "total_pnl_pct": total_pnl_pct,
            "max_drawdown_pct": max_dd,
            "closed_count": closed_cnt,
            "wins": len(wins),
            "losses": len(losses),
            "liq_count": liq_cnt,
            "win_rate": round(win_rate, 1),
            "short_wins": short_wins,
            "short_losses": len(short_closed) - short_wins,
            "short_net_r": short_net_r,
            "long_wins": long_wins,
            "long_losses": len(long_closed) - long_wins,
            "long_net_r": long_net_r,
            "pf": pf,
            "net_r": round(net_r_closed, 2),
            "canceled_count": canceled_cnt,
            "total_fees": round(total_fees, 2),
            "total_slip": round(total_slip, 2),
            "total_funding": round(total_funding, 2),
            "signals_seen": int(acc_row["signals_seen"]),
            "skipped_btc_pump": int(acc_row["skipped_btc_pump"]),
            "skipped_btc_bull": int(acc_row["skipped_btc_bull"]),
            "skipped_max_conc": int(acc_row["skipped_max_conc"]),
            "skipped_dup_sym": int(acc_row["skipped_dup_sym"]),
            "created_at": int(acc_row["created_at"]),
            "open_orders": enriched_open,
            "pending_orders": enriched_pending,
            "recent_closed": closed_rows[:5],
        }

    def get_dashboard_data(self, refresh_live: bool = True) -> Dict[str, Any]:
        if refresh_live:
            self.tick(notify=False)
            macro = self.refresh_btc_macro_status(force=False)
        else:
            with self._lock:
                macro = dict(self._btc_macro_state)

        with self._lock:
            acc_rows = [
                dict(r) for r in self.conn.execute("SELECT * FROM paper_accounts").fetchall()
            ]
            acc_map = {r["account_id"]: r for r in acc_rows}
            price_map = dict(self._last_prices)

            main_summary = self._summarize_account(acc_map[MAIN_ACCOUNT_ID], price_map)
            comparisons = [
                self._summarize_account(acc_map[p.account_id], price_map)
                for p in DEFAULT_PROFILES
                if p.account_id in acc_map
            ]

        return {
            "now_bj": _bj_now_str(),
            "now_ms": self.client.now_ms(),
            "macro": macro,
            "main": main_summary,
            "comparisons": comparisons,
        }

    def get_compact_status_line(self) -> str:
        data = self.get_dashboard_data(refresh_live=False)
        m = data["main"]
        return (
            f"V2.6 50%TP1+保本TP2 · 主仓 {m['equity_usdt']:.2f}U ({m['total_pnl_pct']:+.2f}% ｜ {m['net_r']:+.2f}R) ｜ "
            f"持仓 {len(m['open_orders'])} / 挂单 {len(m['pending_orders'])} / 已平 {m['closed_count']}"
        )

    def run_forever(self) -> None:
        print(
            f"[{_bj_now_str()}] [PaperTrader] V2.6 模拟实盘已启动"
            f"（主仓: VWAP低多+雷达空 · 50%TP1+保本TP2 · 组合C顺势 ｜ 对照: +0.8R保本 / TP1全平 / 20x）"
        )
        self.refresh_btc_macro_status(force=True)
        while not self.stop_event.is_set():
            try:
                self.tick(notify=True)
            except Exception as exc:
                if not self.stop_event.is_set():
                    print(
                        f"[{_bj_now_str()}] [PaperTrader] 巡检异常（不影响主雷达）: "
                        f"{config.redact_sensitive(exc)}"
                    )
            self.stop_event.wait(config.PAPER_TICK_INTERVAL_SECONDS)
