"""
SQLite 本地持久化模块（V2.5 极简双窗口 + Bitget 只读 API 自动同步版，线程安全）：
1. oi_history：历史 OI 记录（支持 4h 衰减与 15m 突增校验）
2. alert_cooldown：S 级报警 4 小时冷却防刷屏
3. signal_records：24 小时 1m/5m 战绩记分牌（含 channel_msg_id 与失效自动回复标记）
4. bitget_alert_dedup：Bitget 实盘只读监控事件去重表（同一事件严格只推一次，跨重启不刷屏）
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class RadarStorage:
    """行情雷达本地 SQLite 存储封装（V2.5 线程安全版）。"""

    def __init__(self, db_path: str | Path = "radar.db") -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _ensure_column(self, table: str, col_name: str, col_def: str) -> None:
        cols = {
            row[1]
            for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if col_name not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_tables(self) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS oi_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    timestamp INTEGER NOT NULL,
                    oi_usdt REAL NOT NULL,
                    price REAL NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_oi_history_symbol_ts
                ON oi_history (symbol, timestamp)
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_cooldown (
                    symbol TEXT PRIMARY KEY,
                    last_alert_ts INTEGER NOT NULL,
                    last_high_24h REAL NOT NULL,
                    last_price REAL NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    score INTEGER NOT NULL,
                    entry_low REAL NOT NULL,
                    entry_high REAL NOT NULL,
                    entry_mid REAL NOT NULL,
                    sl REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL,
                    rr REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    filled_at INTEGER,
                    closed_at INTEGER,
                    pnl_r REAL NOT NULL DEFAULT 0.0,
                    fill_level INTEGER NOT NULL DEFAULT 0,
                    channel_msg_id INTEGER,
                    invalid_replied INTEGER NOT NULL DEFAULT 0,
                    setup_mode TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL DEFAULT 'short'
                )
                """
            )
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signal_records_status_created
                ON signal_records (status, created_at)
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS radar_snapshots (
                    symbol TEXT PRIMARY KEY,
                    setup_mode TEXT NOT NULL DEFAULT '',
                    entry_low REAL NOT NULL DEFAULT 0.0,
                    entry_high REAL NOT NULL DEFAULT 0.0,
                    entry_mid REAL NOT NULL DEFAULT 0.0,
                    sl REAL NOT NULL DEFAULT 0.0,
                    tp1 REAL NOT NULL DEFAULT 0.0,
                    tp2 REAL NOT NULL DEFAULT 0.0,
                    is_ultra_thin INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bitget_alert_dedup (
                    dedup_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                )
                """
            )

            # 安全迁移旧数据库表结构
            self._ensure_column("signal_records", "fill_level", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("signal_records", "channel_msg_id", "INTEGER")
            self._ensure_column("signal_records", "invalid_replied", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("signal_records", "setup_mode", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("signal_records", "side", "TEXT NOT NULL DEFAULT 'short'")

    # ==================== OI 历史追踪（4h 衰减 + 15m 突增校验） ====================

    def record_oi(
        self,
        symbol: str,
        oi_usdt: float,
        price: float,
        timestamp: Optional[int] = None,
    ) -> int:
        ts = int(timestamp if timestamp is not None else time.time())
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO oi_history (symbol, timestamp, oi_usdt, price)
                VALUES (?, ?, ?, ?)
                """,
                (symbol.upper(), ts, float(oi_usdt), float(price)),
            )
        return ts

    def get_oi_change_stats(
        self,
        symbol: str,
        current_oi_usdt: float,
        window_hours: float = 4.0,
        min_samples: int = 2,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        now = int(now_ts if now_ts is not None else time.time())
        since_ts = now - int(window_hours * 3600)
        with self._lock:
            row = self.conn.execute(
                """
                SELECT MAX(oi_usdt) AS peak_oi, COUNT(*) AS cnt
                FROM oi_history
                WHERE symbol = ? AND timestamp >= ?
                """,
                (symbol.upper(), since_ts),
            ).fetchone()

        sample_count = int(row["cnt"]) if row and row["cnt"] is not None else 0
        peak_oi = (
            float(row["peak_oi"])
            if row and row["peak_oi"] is not None
            else current_oi_usdt
        )
        peak_oi = max(peak_oi, current_oi_usdt)

        if sample_count < min_samples or peak_oi <= 0:
            return {
                "peak_oi_usdt": peak_oi,
                "change_pct": 0.0,
                "drop_pct": 0.0,
                "sample_count": sample_count,
                "initialized": False,
            }

        change_pct = (current_oi_usdt - peak_oi) / peak_oi * 100.0
        drop_pct = max(0.0, -change_pct)
        return {
            "peak_oi_usdt": peak_oi,
            "change_pct": round(change_pct, 2),
            "drop_pct": round(drop_pct, 2),
            "sample_count": sample_count,
            "initialized": True,
        }

    def get_oi_15m_change(
        self,
        symbol: str,
        current_oi_usdt: float,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """计算当前 OI 较近 15 分钟（45s ~ 1080s 前）历史最低 OI 的突增幅度。"""
        now = int(now_ts if now_ts is not None else time.time())
        win_start = now - 1080
        win_end = now - 45
        with self._lock:
            row = self.conn.execute(
                """
                SELECT MIN(oi_usdt) AS min_oi, COUNT(*) AS cnt
                FROM oi_history
                WHERE symbol = ? AND timestamp BETWEEN ? AND ?
                """,
                (symbol.upper(), win_start, win_end),
            ).fetchone()

        cnt = int(row["cnt"]) if row and row["cnt"] is not None else 0
        min_oi = float(row["min_oi"]) if row and row["min_oi"] is not None else 0.0
        if cnt < 1 or min_oi <= 0 or current_oi_usdt <= 0:
            return {"initialized": False, "surge_pct": 0.0, "ref_oi": min_oi}

        surge_pct = (current_oi_usdt - min_oi) / min_oi * 100.0
        return {
            "initialized": True,
            "surge_pct": round(surge_pct, 2),
            "ref_oi": min_oi,
        }

    def get_oi_5m_rebound(
        self,
        symbol: str,
        current_oi_usdt: float,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """检测近 5 分钟（45s ~ 420s 前）OI 是否出现由跌转升（或短线骤增）。"""
        now = int(now_ts if now_ts is not None else time.time())
        recent_start = now - 420
        recent_end = now - 45
        prior_start = now - 2100

        if current_oi_usdt <= 0:
            return {"initialized": False, "surge_pct": 0.0, "turned_up": False}

        with self._lock:
            rows = self.conn.execute(
                """
                SELECT timestamp, oi_usdt
                FROM oi_history
                WHERE symbol = ? AND timestamp BETWEEN ? AND ?
                ORDER BY timestamp ASC
                """,
                (symbol.upper(), prior_start, recent_end),
            ).fetchall()

        recent_rows = [r for r in rows if int(r["timestamp"]) >= recent_start and float(r["oi_usdt"]) > 0]
        if not recent_rows:
            return {"initialized": False, "surge_pct": 0.0, "turned_up": False}

        trough_row = min(recent_rows, key=lambda r: float(r["oi_usdt"]))
        trough_oi = float(trough_row["oi_usdt"])
        trough_ts = int(trough_row["timestamp"])
        if trough_oi <= 0:
            return {"initialized": False, "surge_pct": 0.0, "turned_up": False}

        surge_pct = (current_oi_usdt - trough_oi) / trough_oi * 100.0
        prior_ois = [
            float(r["oi_usdt"])
            for r in rows
            if int(r["timestamp"]) < trough_ts and float(r["oi_usdt"]) > 0
        ]
        # 若此前存在更高 OI 点，确认“由跌转升”；若冷启动仅有单个 5m 样本则直接按增幅判定
        turned_up = (surge_pct > 0.0) and ((not prior_ois) or (max(prior_ois) > trough_oi))
        return {
            "initialized": True,
            "surge_pct": round(surge_pct, 2),
            "turned_up": turned_up,
            "ref_oi": trough_oi,
        }

    def prune_old_oi(self, keep_hours: float = 48.0, now_ts: Optional[int] = None) -> int:
        now = int(now_ts if now_ts is not None else time.time())
        cutoff_ts = now - int(keep_hours * 3600)
        with self._lock, self.conn:
            cur = self.conn.execute(
                "DELETE FROM oi_history WHERE timestamp < ?", (cutoff_ts,)
            )
            return cur.rowcount

    # ==================== S 级信号冷却 ====================

    def can_alert(
        self,
        symbol: str,
        current_high_24h: float,
        cooldown_hours: float = 4.0,
        new_high_tolerance: float = 1.005,
        now_ts: Optional[int] = None,
    ) -> bool:
        now = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            row = self.conn.execute(
                "SELECT last_alert_ts, last_high_24h FROM alert_cooldown WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()

        if row is None:
            return True
        if (now - int(row["last_alert_ts"])) >= int(cooldown_hours * 3600):
            return True
        if current_high_24h > float(row["last_high_24h"]) * new_high_tolerance:
            return True
        return False

    def record_alert(
        self,
        symbol: str,
        high_24h: float,
        price: float,
        now_ts: Optional[int] = None,
    ) -> int:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO alert_cooldown (symbol, last_alert_ts, last_high_24h, last_price)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    last_alert_ts = excluded.last_alert_ts,
                    last_high_24h = excluded.last_high_24h,
                    last_price = excluded.last_price
                """,
                (symbol.upper(), ts, float(high_24h), float(price)),
            )
        return ts

    # ==================== 24H 战绩记分牌 (signal_records) ====================

    def create_signal_record(
        self,
        symbol: str,
        score: int,
        entry_low: float,
        entry_high: float,
        entry_mid: float,
        sl: float,
        tp1: float,
        tp2: float,
        rr: float,
        channel_msg_id: Optional[int] = None,
        created_at: Optional[int] = None,
        setup_mode: str = "",
        side: str = "short",
    ) -> int:
        ts = int(created_at if created_at is not None else time.time())
        norm_side = "long" if str(side or "").strip().lower() == "long" else "short"
        with self._lock, self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO signal_records (
                    symbol, created_at, score,
                    entry_low, entry_high, entry_mid,
                    sl, tp1, tp2, rr, status, pnl_r, fill_level,
                    channel_msg_id, invalid_replied, setup_mode, side
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0.0, 0, ?, 0, ?, ?)
                """,
                (
                    symbol.upper(),
                    ts,
                    int(score),
                    float(entry_low),
                    float(entry_high),
                    float(entry_mid),
                    float(sl),
                    float(tp1),
                    float(tp2),
                    float(rr),
                    channel_msg_id,
                    str(setup_mode or "").upper(),
                    norm_side,
                ),
            )
            return int(cur.lastrowid)

    def upsert_radar_snapshot(
        self,
        symbol: str,
        setup_mode: str,
        entry_low: float,
        entry_high: float,
        entry_mid: float,
        sl: float,
        tp1: float,
        tp2: float,
        is_ultra_thin: bool = False,
        updated_at: Optional[int] = None,
    ) -> None:
        """缓存近期雷达结构快照（含 /check、/top 与扫描），供实盘只读接管匹配 Mode A/B/C。"""
        ts = int(updated_at if updated_at is not None else time.time())
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO radar_snapshots (
                    symbol, setup_mode, entry_low, entry_high, entry_mid,
                    sl, tp1, tp2, is_ultra_thin, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    setup_mode = excluded.setup_mode,
                    entry_low = excluded.entry_low,
                    entry_high = excluded.entry_high,
                    entry_mid = excluded.entry_mid,
                    sl = excluded.sl,
                    tp1 = excluded.tp1,
                    tp2 = excluded.tp2,
                    is_ultra_thin = excluded.is_ultra_thin,
                    updated_at = excluded.updated_at
                """,
                (
                    symbol.upper(),
                    str(setup_mode or "").upper(),
                    float(entry_low),
                    float(entry_high),
                    float(entry_mid),
                    float(sl),
                    float(tp1),
                    float(tp2),
                    1 if is_ultra_thin else 0,
                    ts,
                ),
            )

    def get_recent_radar_snapshot(
        self,
        symbol: str,
        max_age_hours: float = 12.0,
        now_ts: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        now = int(now_ts if now_ts is not None else time.time())
        since_ts = now - int(max_age_hours * 3600)
        with self._lock:
            row = self.conn.execute(
                """
                SELECT * FROM radar_snapshots
                WHERE symbol = ? AND updated_at >= ?
                """,
                (symbol.upper(), since_ts),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_open_signal_records(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM signal_records
                WHERE status IN ('PENDING', 'FILLED')
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_signal_for_symbol(
        self,
        symbol: str,
        max_age_hours: float = 24.0,
        now_ts: Optional[int] = None,
        side: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """获取某币种最近 24 小时内的雷达信号记录，供实盘监控匹配参考 TP1/SL。"""
        now = int(now_ts if now_ts is not None else time.time())
        since_ts = now - int(max_age_hours * 3600)
        norm_side = str(side or "").strip().lower()
        with self._lock:
            if norm_side:
                row = self.conn.execute(
                    """
                    SELECT * FROM signal_records
                    WHERE symbol = ? AND created_at >= ? AND side = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (symbol.upper(), since_ts, norm_side),
                ).fetchone()
            else:
                row = self.conn.execute(
                    """
                    SELECT * FROM signal_records
                    WHERE symbol = ? AND created_at >= ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (symbol.upper(), since_ts),
                ).fetchone()
        return dict(row) if row is not None else None

    def update_signal_record(
        self,
        record_id: int,
        status: str,
        filled_at: Optional[int] = None,
        closed_at: Optional[int] = None,
        pnl_r: float = 0.0,
        fill_level: int = 0,
    ) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                UPDATE signal_records
                SET status = ?, filled_at = ?, closed_at = ?, pnl_r = ?, fill_level = ?
                WHERE id = ?
                """,
                (status, filled_at, closed_at, float(pnl_r), int(fill_level), int(record_id)),
            )

    def mark_signal_invalid_replied(self, record_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE signal_records SET invalid_replied = 1 WHERE id = ?",
                (int(record_id),),
            )

    def get_signal_records(
        self, since_ts: Optional[int] = None, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM signal_records"
        params: List[Any] = []
        if since_ts is not None:
            query += " WHERE created_at >= ?"
            params.append(int(since_ts))
        query += " ORDER BY created_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    # ==================== Bitget 实盘事件去重表 (bitget_alert_dedup) ====================

    def has_dedup_alert(self, dedup_key: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM bitget_alert_dedup WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
        return row is not None

    def mark_dedup_alert(
        self,
        dedup_key: str,
        category: str = "",
        symbol: str = "",
        now_ts: Optional[int] = None,
    ) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO bitget_alert_dedup (dedup_key, category, symbol, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET created_at = excluded.created_at
                """,
                (dedup_key, category, symbol.upper(), ts),
            )

    def clear_dedup_by_prefix(self, prefix: str) -> int:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "DELETE FROM bitget_alert_dedup WHERE dedup_key LIKE ?",
                (f"{prefix}%",),
            )
            return cur.rowcount

    def prune_old_dedup(self, keep_days: int = 14, now_ts: Optional[int] = None) -> int:
        now = int(now_ts if now_ts is not None else time.time())
        cutoff_ts = now - int(keep_days * 86400)
        with self._lock, self.conn:
            cur = self.conn.execute(
                "DELETE FROM bitget_alert_dedup WHERE created_at < ?", (cutoff_ts,)
            )
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "RadarStorage":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
