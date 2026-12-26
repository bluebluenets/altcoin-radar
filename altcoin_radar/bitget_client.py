"""
Bitget V2 公开行情与只读实盘同步 REST 客户端（V2.5）：

安全红线（硬编码白名单保护）：
1. BitgetPublicClient 仅允许 GET 公开市场行情端点（/api/v2/mix/market/*、/api/v2/spot/market/*、/api/v2/public/time）。
2. BitgetReadOnlyClient 仅允许 GET 三个合约只读查询端点：
   - /api/v2/mix/position/all-position
   - /api/v2/mix/order/orders-pending
   - /api/v2/mix/order/orders-plan-pending
3. 严禁包含任何下单、撤单、改杠杆、划转或强依赖钱包余额接口代码；严禁在日志/报错中打印任何密钥明文。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

import config


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val in (None, ""):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val in (None, ""):
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


class BitgetAPIError(RuntimeError):
    """Bitget V2 REST 业务或鉴权错误（报错信息强制脱敏）。"""

    def __init__(self, code: str, msg: str, http_status: int = 200) -> None:
        self.code = str(code or "UNKNOWN")
        self.msg = config.redact_sensitive(msg or "unknown error")
        self.http_status = int(http_status)
        super().__init__(f"Bitget API 错误 code={self.code} (HTTP {self.http_status}): {self.msg}")


@dataclass
class SyncedStopOrder:
    order_id: str
    trigger_price: float
    trigger_type: str  # mark_price / fill_price / index_price / unknown
    plan_type: str     # pos_loss / loss_plan / normal_plan / moving_plan / track_plan / position_field


@dataclass
class SyncedPosition:
    symbol: str
    hold_side: str                  # short / long
    size: float
    entry_price: float
    mark_price: float
    leverage: str
    margin_mode: str                # isolated / crossed
    unrealized_pnl: float
    margin_usdt: float
    liq_price: float
    c_time_ms: int
    has_sl: bool
    sl_orders: List[SyncedStopOrder] = field(default_factory=list)
    tp_prices: List[float] = field(default_factory=list)

    @property
    def pos_uid(self) -> str:
        anchor = str(self.c_time_ms) if self.c_time_ms > 0 else f"{self.entry_price:.8g}"
        return f"{self.symbol}:{self.hold_side}:{anchor}"

    @property
    def has_fill_price_sl(self) -> bool:
        return any(o.trigger_type == "fill_price" for o in self.sl_orders)

    @property
    def primary_sl_price(self) -> float:
        prices = [o.trigger_price for o in self.sl_orders if o.trigger_price > 0]
        if not prices:
            return 0.0
        # 空单取最近（最低）止损触发价，多单取最近（最高）止损触发价
        return min(prices) if self.hold_side == "short" else max(prices)

    @property
    def primary_tp_price(self) -> float:
        prices = [p for p in self.tp_prices if p > 0]
        if not prices:
            return 0.0
        # 空单取最高（最先触发）止盈价，多单取最低（最先触发）止盈价
        return max(prices) if self.hold_side == "short" else min(prices)

    @property
    def pnl_pct(self) -> float:
        if self.entry_price <= 0 or self.mark_price <= 0:
            return 0.0
        if self.hold_side == "short":
            return round((self.entry_price - self.mark_price) / self.entry_price * 100.0, 2)
        return round((self.mark_price - self.entry_price) / self.entry_price * 100.0, 2)


@dataclass
class SyncedPendingOrder:
    order_id: str
    symbol: str
    open_direction: str             # short / long
    side: str                       # sell / buy
    trade_side: str
    price: float
    size: float
    c_time_ms: int
    preset_sl: float = 0.0
    preset_tp: float = 0.0


@dataclass
class AccountSyncSnapshot:
    ok: bool
    configured: bool
    synced_at_bj: str
    synced_ts: int
    server_offset_ms: int
    positions: List[SyncedPosition] = field(default_factory=list)
    open_pending_orders: List[SyncedPendingOrder] = field(default_factory=list)
    total_pending_orders: int = 0
    plan_orders_count: int = 0
    sl_covered_count: int = 0
    error_code: str = ""
    error_msg: str = ""


class BitgetPublicClient:
    """Bitget V2 U 本位永续合约与现货公开行情客户端（线程安全 + 服务器时钟校准）。"""

    BASE_URL = "https://api.bitget.com"
    DEFAULT_PRODUCT_TYPE = "USDT-FUTURES"
    ALLOWED_PUBLIC_PREFIXES = (
        "/api/v2/mix/market/",
        "/api/v2/spot/market/",
        "/api/v2/public/time",
    )

    def __init__(
        self,
        proxy_url: Optional[str] = None,
        timeout: float = 10.0,
        rate_limit_delay: float = 0.15,
        max_retries: int = 3,
    ) -> None:
        self.proxy_url = (
            proxy_url if proxy_url is not None else os.getenv("PROXY_URL", "")
        ).strip()
        self.timeout = timeout
        self.rate_limit_delay = rate_limit_delay
        self.max_retries = max_retries
        self._last_request_ts: float = 0.0
        self._rate_lock = threading.Lock()
        self._time_lock = threading.Lock()
        self._time_offset_ms: int = 0
        self._time_synced_mono: float = 0.0
        self._time_synced: bool = False

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "AltcoinRadar/2.5 (PublicMarketReadOnly)",
                "Accept": "application/json",
            }
        )
        if self.proxy_url:
            self.session.proxies.update(
                {
                    "http": self.proxy_url,
                    "https": self.proxy_url,
                }
            )

    def _respect_rate_limit(self) -> None:
        """单次循环内的请求间隔限速，防止触发交易所频率限制。"""
        with self._rate_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if self._last_request_ts > 0 and elapsed < self.rate_limit_delay:
                time.sleep(self.rate_limit_delay - elapsed)
            self._last_request_ts = time.monotonic()

    def _get_public(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """发送公开 GET 请求，带端点白名单校验、超时、限速和最多 3 次重试。"""
        if not endpoint.startswith(self.ALLOWED_PUBLIC_PREFIXES):
            raise ValueError(f"安全红线拦截：仅允许调用公开行情端点，禁止访问 {endpoint}")

        url = f"{self.BASE_URL}{endpoint}"
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            self._respect_rate_limit()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(
                        f"HTTP {resp.status_code}: {resp.text[:200]}", response=resp
                    )
                resp.raise_for_status()
                payload = resp.json()
                code = str(payload.get("code", ""))
                if code != "00000":
                    raise RuntimeError(
                        f"Bitget API 返回业务错误: code={code}, msg={payload.get('msg')}"
                    )
                return payload.get("data")
            except (requests.RequestException, ValueError, RuntimeError) as exc:
                last_exc = exc
                if isinstance(exc, requests.RequestException):
                    self.session.close()
                if attempt < self.max_retries:
                    time.sleep(0.6 * attempt)
                else:
                    raise last_exc

        raise RuntimeError(f"请求失败: {url}")

    # ==================== 服务器时钟偏移校准（容错本地时间不准） ====================

    def sync_server_time(self, force: bool = False, ttl_seconds: float = 600.0) -> int:
        """同步 Bitget 服务器时间并缓存本地偏移（ms），兼容本地时钟偏差。"""
        with self._time_lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._time_synced
                and (now_mono - self._time_synced_mono) < ttl_seconds
            ):
                return self._time_offset_ms

        try:
            t_req_start = int(time.time() * 1000)
            data = self._get_public("/api/v2/public/time")
            t_req_end = int(time.time() * 1000)
            local_mid = (t_req_start + t_req_end) // 2
            server_ms = 0
            if isinstance(data, dict):
                server_ms = _safe_int(data.get("serverTime"), 0)
            elif isinstance(data, (int, float, str)):
                server_ms = _safe_int(data, 0)
            if server_ms > 0:
                offset = server_ms - local_mid
                with self._time_lock:
                    self._time_offset_ms = offset
                    self._time_synced_mono = time.monotonic()
                    self._time_synced = True
                return offset
        except Exception:
            pass
        return self._time_offset_ms

    def now_ms(self) -> int:
        """返回与 Bitget 服务器校准后的当前毫秒时间戳。"""
        if not self._time_synced or (time.monotonic() - self._time_synced_mono) >= 600.0:
            self.sync_server_time(force=False)
        return int(time.time() * 1000) + self._time_offset_ms

    def now_ts(self) -> int:
        """返回与 Bitget 服务器校准后的当前秒级 Unix 时间戳。"""
        return self.now_ms() // 1000

    @property
    def time_offset_ms(self) -> int:
        return self._time_offset_ms

    # ==================== 合约公开行情接口 ====================

    def get_tickers(self, product_type: str = DEFAULT_PRODUCT_TYPE) -> List[Dict[str, Any]]:
        """获取全量 U 本位永续合约行情。"""
        data = self._get_public(
            "/api/v2/mix/market/tickers",
            params={"productType": product_type},
        )
        return data if isinstance(data, list) else []

    def get_contracts(self, product_type: str = DEFAULT_PRODUCT_TYPE) -> List[Dict[str, Any]]:
        """获取全量 U 本位永续合约基础配置（含 isRwa、pricePlace、symbolStatus 等）。"""
        data = self._get_public(
            "/api/v2/mix/market/contracts",
            params={"productType": product_type},
        )
        return data if isinstance(data, list) else []

    def get_candles_raw(
        self,
        symbol: str,
        granularity: str = "1H",
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> List[List[str]]:
        """获取指定周期的原始 K 线数组（granularity 如 1m、5m、15m、1H、4H、1D）。"""
        data = self._get_public(
            "/api/v2/mix/market/candles",
            params={
                "symbol": symbol,
                "productType": product_type,
                "granularity": granularity,
                "limit": str(limit),
            },
        )
        return data if isinstance(data, list) else []

    def get_candles(
        self,
        symbol: str,
        granularity: str = "1H",
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> pd.DataFrame:
        """获取 K 线并转换为按时间升序排列的标准 OHLCV DataFrame（UTC 索引）。"""
        raw = self.get_candles_raw(
            symbol=symbol,
            granularity=granularity,
            limit=limit,
            product_type=product_type,
        )
        if not raw:
            return pd.DataFrame(
                columns=["Open", "High", "Low", "Close", "Volume", "QuoteVolume"]
            )

        records = []
        for row in raw:
            records.append(
                {
                    "timestamp": int(row[0]),
                    "Open": float(row[1]),
                    "High": float(row[2]),
                    "Low": float(row[3]),
                    "Close": float(row[4]),
                    "Volume": float(row[5]),
                    "QuoteVolume": float(row[6]) if len(row) > 6 else 0.0,
                }
            )

        df = pd.DataFrame(records)
        df["datetime"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"])
        df = df.set_index("datetime")
        return df[["Open", "High", "Low", "Close", "Volume", "QuoteVolume"]]

    def get_open_interest(
        self, symbol: str, product_type: str = DEFAULT_PRODUCT_TYPE
    ) -> Dict[str, Any]:
        """获取单个合约的当前持仓量（OI）。"""
        data = self._get_public(
            "/api/v2/mix/market/open-interest",
            params={"symbol": symbol, "productType": product_type},
        )
        return data if isinstance(data, dict) else {"raw": data}

    def get_current_fund_rate(
        self, symbol: str, product_type: str = DEFAULT_PRODUCT_TYPE
    ) -> Dict[str, Any]:
        """获取单个合约的当前资金费率及结算周期信息。"""
        data = self._get_public(
            "/api/v2/mix/market/current-fund-rate",
            params={"symbol": symbol, "productType": product_type},
        )
        if isinstance(data, list) and data:
            return data[0]
        return data if isinstance(data, dict) else {"raw": data}

    def get_merge_depth(
        self,
        symbol: str,
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> Dict[str, Any]:
        """获取 Bitget V2 合约公开合并盘口深度。"""
        data = self._get_public(
            "/api/v2/mix/market/merge-depth",
            params={
                "symbol": symbol,
                "productType": product_type,
                "limit": str(limit),
            },
        )
        return data if isinstance(data, dict) else {"asks": [], "bids": []}

    def get_depth_range_usdt(
        self,
        symbol: str,
        current_price: float,
        range_pct: float = 2.0,
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> Dict[str, float]:
        """统计当前价 ±range_pct% 范围内的买卖盘挂单总金额（USDT），统一买卖比 bid_ask_ratio = bid_usdt / ask_usdt。"""
        if current_price <= 0:
            return {
                "bid_usdt": 0.0,
                "ask_usdt": 0.0,
                "min_side_usdt": 0.0,
                "total_usdt": 0.0,
                "bid_ask_ratio": 0.0,
                "ask_bid_ratio": 0.0,
            }

        depth = self.get_merge_depth(
            symbol=symbol, limit=limit, product_type=product_type
        )
        upper = current_price * (1.0 + range_pct / 100.0)
        lower = current_price * (1.0 - range_pct / 100.0)

        ask_usdt = 0.0
        for level in depth.get("asks", []) or []:
            if len(level) < 2:
                continue
            p = float(level[0])
            sz = float(level[1])
            if p <= upper:
                ask_usdt += p * sz

        bid_usdt = 0.0
        for level in depth.get("bids", []) or []:
            if len(level) < 2:
                continue
            p = float(level[0])
            sz = float(level[1])
            if p >= lower:
                bid_usdt += p * sz

        bid_ask_ratio = round(bid_usdt / ask_usdt, 2) if ask_usdt > 0 else 0.0
        ask_bid_ratio = round(ask_usdt / bid_usdt, 2) if bid_usdt > 0 else 0.0
        return {
            "bid_usdt": round(bid_usdt, 2),
            "ask_usdt": round(ask_usdt, 2),
            "min_side_usdt": round(min(bid_usdt, ask_usdt), 2),
            "total_usdt": round(bid_usdt + ask_usdt, 2),
            "bid_ask_ratio": bid_ask_ratio,
            "ask_bid_ratio": ask_bid_ratio,
        }

    def get_recent_fills(
        self,
        symbol: str,
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> List[Dict[str, Any]]:
        """获取 Bitget V2 合约公开最近逐笔成交（fills）。"""
        data = self._get_public(
            "/api/v2/mix/market/fills",
            params={
                "symbol": symbol,
                "productType": product_type,
                "limit": str(limit),
            },
        )
        return data if isinstance(data, list) else []

    def get_fills_summary(
        self,
        symbol: str,
        limit: int = 100,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> Dict[str, Any]:
        """统计近 N 笔逐笔成交的主动买入占比（taker_buy_pct）与净主动买卖差（USDT）。"""
        fills = self.get_recent_fills(
            symbol=symbol, limit=limit, product_type=product_type
        )
        buy_usdt = 0.0
        sell_usdt = 0.0
        for f in fills:
            try:
                p = float(f.get("price", 0.0))
                sz = float(f.get("size", 0.0))
            except (TypeError, ValueError):
                continue
            notional = p * sz
            side = str(f.get("side", "")).lower()
            if side == "buy":
                buy_usdt += notional
            elif side == "sell":
                sell_usdt += notional

        total_usdt = buy_usdt + sell_usdt
        taker_buy_pct = round(buy_usdt / total_usdt * 100.0, 2) if total_usdt > 0 else 50.0
        net_delta_usdt = round(buy_usdt - sell_usdt, 2)
        return {
            "buy_usdt": round(buy_usdt, 2),
            "sell_usdt": round(sell_usdt, 2),
            "total_usdt": round(total_usdt, 2),
            "taker_buy_pct": taker_buy_pct,
            "net_delta_usdt": net_delta_usdt,
            "count": len(fills),
        }

    # ==================== 现货公开行情接口（期现背离排雷） ====================

    def get_spot_tickers(self) -> List[Dict[str, Any]]:
        """获取 Bitget V2 全量现货行情。"""
        data = self._get_public("/api/v2/spot/market/tickers")
        return data if isinstance(data, list) else []

    def get_spot_tickers_map(self) -> Dict[str, Dict[str, Any]]:
        """获取全量现货行情并按大写 symbol 建立内存映射字典。"""
        tickers = self.get_spot_tickers()
        mapping: Dict[str, Dict[str, Any]] = {}
        for item in tickers:
            sym = str(item.get("symbol", "")).upper()
            if sym:
                mapping[sym] = item
        return mapping


class BitgetReadOnlyClient:
    """
    Bitget V2 合约持仓与订单只读同步客户端（严禁任何写/交易/钱包余额调用）。

    白名单端点（严格 GET）：
    - /api/v2/mix/position/all-position
    - /api/v2/mix/order/orders-pending
    - /api/v2/mix/order/orders-plan-pending
    """

    BASE_URL = "https://api.bitget.com"
    ALLOWED_PRIVATE_GET_PATHS = frozenset(
        {
            "/api/v2/mix/position/all-position",
            "/api/v2/mix/order/orders-pending",
            "/api/v2/mix/order/orders-plan-pending",
        }
    )

    def __init__(
        self,
        public_client: BitgetPublicClient,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        passphrase: Optional[str] = None,
        proxy_url: Optional[str] = None,
        timeout: float = 12.0,
        rate_limit_delay: float = 0.2,
        max_retries: int = 3,
    ) -> None:
        self.public_client = public_client
        self.api_key = (api_key if api_key is not None else config.BITGET_API_KEY).strip()
        self.secret_key = (secret_key if secret_key is not None else config.BITGET_SECRET_KEY).strip()
        self.passphrase = (passphrase if passphrase is not None else config.BITGET_PASSPHRASE).strip()
        self.proxy_url = (proxy_url if proxy_url is not None else config.PROXY_URL).strip()
        self.timeout = timeout
        self.rate_limit_delay = rate_limit_delay
        self.max_retries = max_retries
        self._last_req_ts: float = 0.0
        self._lock = threading.Lock()

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "AltcoinRadar/2.5 (ContractReadOnlySync)",
                "Accept": "application/json",
            }
        )
        if self.proxy_url:
            self.session.proxies.update(
                {
                    "http": self.proxy_url,
                    "https": self.proxy_url,
                }
            )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key and self.passphrase)

    def _respect_rate_limit(self) -> None:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_req_ts
            if self._last_req_ts > 0 and elapsed < self.rate_limit_delay:
                time.sleep(self.rate_limit_delay - elapsed)
            self._last_req_ts = time.monotonic()

    def _sign(self, timestamp_ms: str, request_path: str, query_string: str) -> str:
        """按 Bitget V2 官方规范生成 Base64(HMAC-SHA256) 签名。"""
        prehash = (
            f"{timestamp_ms}GET{request_path}?{query_string}"
            if query_string
            else f"{timestamp_ms}GET{request_path}"
        )
        mac = hmac.new(
            self.secret_key.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        )
        return base64.b64encode(mac.digest()).decode("utf-8")

    def _get_private(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """严格只读 GET 请求：端点白名单 + 时钟偏移自动重校准 + 429 指数退避 + 密钥脱敏。"""
        if endpoint not in self.ALLOWED_PRIVATE_GET_PATHS:
            raise ValueError(f"安全红线拦截：严禁访问只读白名单以外的接口 {endpoint}")
        if not self.is_configured:
            raise BitgetAPIError("NOT_CONFIGURED", "未配置 Bitget 只读 API 凭证", 0)

        query_items: List[Tuple[str, str]] = sorted(
            (str(k), str(v))
            for k, v in (params or {}).items()
            if v is not None and str(v) != ""
        )
        query_string = urllib.parse.urlencode(query_items)
        full_url = f"{self.BASE_URL}{endpoint}" + (f"?{query_string}" if query_string else "")

        time_resynced = False
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            self._respect_rate_limit()
            ts_str = str(self.public_client.now_ms())
            sign = self._sign(ts_str, endpoint, query_string)
            headers = {
                "ACCESS-KEY": self.api_key,
                "ACCESS-SIGN": sign,
                "ACCESS-TIMESTAMP": ts_str,
                "ACCESS-PASSPHRASE": self.passphrase,
                "Content-Type": "application/json",
                "locale": "zh-CN",
            }
            try:
                resp = self.session.get(full_url, headers=headers, timeout=self.timeout)
                payload: Optional[Dict[str, Any]] = None
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        payload = parsed
                except ValueError:
                    payload = None

                if payload is not None:
                    code = str(payload.get("code", ""))
                    msg = str(payload.get("msg", ""))
                    if code == "00000" and resp.status_code == 200:
                        return payload.get("data")

                    # 时钟偏移错误：强制校准 Bitget 服务器时间后立即重试
                    if (
                        code in ("40005", "40102")
                        or "timestamp" in msg.lower()
                        or "expired" in msg.lower()
                    ) and not time_resynced:
                        self.public_client.sync_server_time(force=True)
                        time_resynced = True
                        continue

                    # 429 / 频率限制：指数退避重试
                    if resp.status_code == 429 or code in ("429", "40014", "40725"):
                        if attempt < self.max_retries:
                            time.sleep(1.2 * (2 ** (attempt - 1)))
                            continue
                        raise BitgetAPIError(code or "429", msg or "Rate limit exceeded", resp.status_code)

                    # 鉴权 / 口令 / 权限 / 参数类确定性业务报错：不盲目重试，直接返回清晰错误码
                    raise BitgetAPIError(
                        code or f"HTTP_{resp.status_code}",
                        msg or f"HTTP {resp.status_code}",
                        resp.status_code,
                    )

                if resp.status_code in (429, 500, 502, 503, 504):
                    if attempt < self.max_retries:
                        time.sleep(1.0 * (2 ** (attempt - 1)))
                        continue
                raise BitgetAPIError(
                    f"HTTP_{resp.status_code}",
                    config.redact_sensitive(resp.text[:200]),
                    resp.status_code,
                )

            except BitgetAPIError:
                raise
            except requests.RequestException as exc:
                last_exc = exc
                self.session.close()
                if attempt < self.max_retries:
                    time.sleep(0.8 * attempt)
                else:
                    raise BitgetAPIError(
                        "NETWORK_ERROR",
                        config.redact_sensitive(str(exc)),
                        0,
                    ) from exc

        raise BitgetAPIError(
            "REQUEST_FAILED",
            config.redact_sensitive(str(last_exc or "unknown error")),
            0,
        )

    # ==================== 三大合约只读接口 ====================

    def get_all_positions_raw(
        self,
        product_type: str = config.BITGET_PRODUCT_TYPE,
        margin_coin: str = config.BITGET_MARGIN_COIN,
    ) -> List[Dict[str, Any]]:
        data = self._get_private(
            "/api/v2/mix/position/all-position",
            params={"productType": product_type, "marginCoin": margin_coin},
        )
        return data if isinstance(data, list) else []

    def get_pending_orders_raw(
        self,
        product_type: str = config.BITGET_PRODUCT_TYPE,
    ) -> List[Dict[str, Any]]:
        data = self._get_private(
            "/api/v2/mix/order/orders-pending",
            params={"productType": product_type},
        )
        if isinstance(data, dict):
            entrusted = data.get("entrustedList")
            return entrusted if isinstance(entrusted, list) else []
        return data if isinstance(data, list) else []

    def get_plan_pending_orders_raw(
        self,
        product_type: str = config.BITGET_PRODUCT_TYPE,
    ) -> List[Dict[str, Any]]:
        """
        合并拉取仓位止盈止损（profit_loss）、普通计划委托（normal_plan）与移动止损（track_plan），
        按 orderId 去重，避免把任何合法止损单误报成裸奔。
        """
        combined: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for plan_type, optional in (
            ("profit_loss", False),
            ("normal_plan", False),
            ("track_plan", True),
        ):
            try:
                data = self._get_private(
                    "/api/v2/mix/order/orders-plan-pending",
                    params={"productType": product_type, "planType": plan_type},
                )
            except BitgetAPIError:
                if optional:
                    continue
                raise
            rows: List[Dict[str, Any]] = []
            if isinstance(data, dict):
                entrusted = data.get("entrustedList")
                if isinstance(entrusted, list):
                    rows = entrusted
            elif isinstance(data, list):
                rows = data

            for row in rows:
                oid = str(row.get("orderId") or row.get("clientOid") or "")
                dedup = oid or f"{row.get('symbol')}:{row.get('planType')}:{row.get('triggerPrice')}"
                if dedup in seen_ids:
                    continue
                seen_ids.add(dedup)
                # 补充查询来源，便于后续识别
                item = dict(row)
                item.setdefault("_queryPlanType", plan_type)
                combined.append(item)
        return combined

    # ==================== 持仓、挂单与止损覆盖统一解析 ====================

    @staticmethod
    def _normalize_trigger_type(raw: Any) -> str:
        val = str(raw or "").strip().lower()
        if "mark" in val:
            return "mark_price"
        if "fill" in val or "last" in val or "market" in val:
            return "fill_price"
        if "index" in val:
            return "index_price"
        return "mark_price" if not val else val

    @staticmethod
    def _is_close_plan_for_position(po: Dict[str, Any], hold_side: str) -> bool:
        """判断一条计划委托/止盈止损单是否对应平掉指定方向的持仓。"""
        pt = str(po.get("planType") or po.get("_queryPlanType") or "").lower()
        po_pos = str(po.get("posSide") or po.get("holdSide") or "").lower()
        po_side = str(po.get("side") or "").lower()
        po_trade = str(po.get("tradeSide") or "").lower()

        explicit_tpsl = pt in (
            "pos_loss",
            "loss_plan",
            "pos_profit",
            "profit_plan",
            "moving_plan",
            "track_plan",
            "profit_loss",
        )
        if explicit_tpsl:
            if po_pos in ("short", "long"):
                return po_pos == hold_side
            if po_side in ("close_short", "close_long"):
                return (hold_side == "short" and po_side == "close_short") or (
                    hold_side == "long" and po_side == "close_long"
                )
            if po_trade == "open":
                return False
            if hold_side == "short" and po_side == "buy":
                return True
            if hold_side == "long" and po_side == "sell":
                return True
            return True

        # normal_plan 普通计划委托：严防把开仓计划单误判成止损
        if po_trade == "open":
            return False
        if po_pos in ("short", "long") and po_pos != hold_side:
            return False
        if hold_side == "short":
            return po_side in ("buy", "close_short") or (
                po_trade == "close" and po_pos == "short"
            )
        return po_side in ("sell", "close_long") or (
            po_trade == "close" and po_pos == "long"
        )

    def fetch_account_snapshot(
        self,
        product_type: str = config.BITGET_PRODUCT_TYPE,
        margin_coin: str = config.BITGET_MARGIN_COIN,
    ) -> AccountSyncSnapshot:
        """
        拉取完整只读实盘快照（持仓 + 未成交开仓委托 + 止盈止损/计划委托覆盖检测）。
        任何认证或网络异常均被安全封装到 AccountSyncSnapshot(ok=False)，绝不抛异常崩溃主程序。
        """
        now_ts = int(time.time())
        now_bj = datetime.now(config.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")

        if not self.is_configured:
            return AccountSyncSnapshot(
                ok=False,
                configured=False,
                synced_at_bj=now_bj,
                synced_ts=now_ts,
                server_offset_ms=self.public_client.time_offset_ms,
                error_code="NOT_CONFIGURED",
                error_msg="未配置 BITGET_API_KEY / SECRET / PASSPHRASE",
            )

        try:
            # 首次调用确保服务器时钟偏移已校准
            self.public_client.sync_server_time(force=False)
            pos_raw = self.get_all_positions_raw(
                product_type=product_type, margin_coin=margin_coin
            )
            pending_raw = self.get_pending_orders_raw(product_type=product_type)
            plan_raw = self.get_plan_pending_orders_raw(product_type=product_type)
        except BitgetAPIError as exc:
            return AccountSyncSnapshot(
                ok=False,
                configured=True,
                synced_at_bj=now_bj,
                synced_ts=now_ts,
                server_offset_ms=self.public_client.time_offset_ms,
                error_code=exc.code,
                error_msg=exc.msg,
            )
        except Exception as exc:
            return AccountSyncSnapshot(
                ok=False,
                configured=True,
                synced_at_bj=now_bj,
                synced_ts=now_ts,
                server_offset_ms=self.public_client.time_offset_ms,
                error_code="UNEXPECTED_ERROR",
                error_msg=config.redact_sensitive(str(exc)),
            )

        # 按币种归类计划委托
        plans_by_sym: Dict[str, List[Dict[str, Any]]] = {}
        for po in plan_raw:
            sym = str(po.get("symbol", "")).upper()
            if sym:
                plans_by_sym.setdefault(sym, []).append(po)

        # 区分未成交限价委托中的“开仓单”与“平仓/止盈限价单”
        open_pending_orders: List[SyncedPendingOrder] = []
        close_limit_by_sym: Dict[str, List[Dict[str, Any]]] = {}
        for o in pending_raw:
            sym = str(o.get("symbol", "")).upper()
            if not sym:
                continue
            side = str(o.get("side", "")).lower()
            trade_side = str(o.get("tradeSide", "")).lower()
            reduce_only = str(o.get("reduceOnly", "")).upper() in ("YES", "TRUE", "1")
            price = _safe_float(o.get("price") or o.get("priceAvg"))
            size = _safe_float(o.get("size") or o.get("baseVolume"))
            if size <= 0:
                continue

            is_close = reduce_only or trade_side == "close" or side in ("close_short", "close_long")
            if is_close:
                close_limit_by_sym.setdefault(sym, []).append(o)
            else:
                open_dir = "short" if side in ("sell", "open_short") else "long"
                open_pending_orders.append(
                    SyncedPendingOrder(
                        order_id=str(o.get("orderId", "")),
                        symbol=sym,
                        open_direction=open_dir,
                        side=side,
                        trade_side=trade_side,
                        price=price,
                        size=size,
                        c_time_ms=_safe_int(o.get("cTime") or o.get("uTime"), 0),
                        preset_sl=_safe_float(o.get("presetStopLossPrice")),
                        preset_tp=_safe_float(o.get("presetStopSurplusPrice")),
                    )
                )

        # 解析所有有效持仓并合并止损/止盈单
        positions: List[SyncedPosition] = []
        for p in pos_raw:
            total = _safe_float(p.get("total"))
            if abs(total) <= 0:
                continue
            sym = str(p.get("symbol", "")).upper()
            if not sym:
                continue
            raw_hold_side = str(p.get("holdSide") or p.get("posSide") or "").lower()
            if raw_hold_side in ("short", "long"):
                hold_side = raw_hold_side
            else:
                hold_side = "short" if total < 0 else "long"

            size = abs(total)
            entry_price = _safe_float(p.get("openPriceAvg") or p.get("averageOpenPrice"))
            mark_price = _safe_float(p.get("markPrice"))
            leverage = str(p.get("leverage", "") or "")
            margin_mode = str(p.get("marginMode", "") or "").lower()
            unrealized_pnl = _safe_float(p.get("unrealizedPL"))
            margin_usdt = _safe_float(p.get("marginSize") or p.get("margin"))
            liq_price = _safe_float(p.get("liquidationPrice"))
            c_time_ms = _safe_int(p.get("cTime") or p.get("uTime"), 0)

            sl_orders: List[SyncedStopOrder] = []
            tp_prices: List[float] = []

            # 1) 持仓自带止损/止盈字段
            pos_sl = _safe_float(
                p.get("stopLoss") or p.get("presetStopLossPrice") or p.get("stopLossPrice")
            )
            if pos_sl > 0:
                sl_orders.append(
                    SyncedStopOrder(
                        order_id=f"pos_sl:{sym}:{hold_side}",
                        trigger_price=pos_sl,
                        trigger_type=self._normalize_trigger_type(p.get("stopLossTriggerType")),
                        plan_type="position_field",
                    )
                )
            pos_tp = _safe_float(
                p.get("takeProfit") or p.get("presetStopSurplusPrice") or p.get("takeProfitPrice")
            )
            if pos_tp > 0:
                tp_prices.append(pos_tp)

            # 2) 合并 orders-plan-pending 中的仓位止盈止损、部分止损、移动止损与普通计划单
            ref_p = mark_price if mark_price > 0 else entry_price
            for po in plans_by_sym.get(sym, []):
                if not self._is_close_plan_for_position(po, hold_side):
                    continue
                pt = str(po.get("planType") or po.get("_queryPlanType") or "").lower()
                oid = str(po.get("orderId", ""))
                sl_trig = _safe_float(po.get("stopLossTriggerPrice"))
                tp_trig = _safe_float(po.get("stopSurplusTriggerPrice"))
                trig = _safe_float(po.get("triggerPrice"))
                trig_type = self._normalize_trigger_type(
                    po.get("stopLossTriggerType") or po.get("triggerType")
                )

                if pt in ("pos_loss", "loss_plan", "moving_plan", "track_plan"):
                    sl_orders.append(
                        SyncedStopOrder(
                            order_id=oid,
                            trigger_price=sl_trig if sl_trig > 0 else trig,
                            trigger_type=trig_type,
                            plan_type=pt,
                        )
                    )
                elif pt in ("pos_profit", "profit_plan"):
                    val = tp_trig if tp_trig > 0 else trig
                    if val > 0:
                        tp_prices.append(val)
                else:
                    # 复合计划单或 normal_plan
                    matched_explicit = False
                    if sl_trig > 0:
                        sl_orders.append(
                            SyncedStopOrder(
                                order_id=oid,
                                trigger_price=sl_trig,
                                trigger_type=trig_type,
                                plan_type=pt or "normal_plan",
                            )
                        )
                        matched_explicit = True
                    if tp_trig > 0:
                        tp_prices.append(tp_trig)
                        matched_explicit = True
                    if not matched_explicit and trig > 0 and ref_p > 0:
                        is_sl = (
                            (hold_side == "short" and trig > ref_p)
                            or (hold_side == "long" and trig < ref_p)
                        )
                        if is_sl:
                            sl_orders.append(
                                SyncedStopOrder(
                                    order_id=oid,
                                    trigger_price=trig,
                                    trigger_type=trig_type,
                                    plan_type=pt or "normal_plan",
                                )
                            )
                        else:
                            tp_prices.append(trig)

            # 3) 合并 orders-pending 中的减仓限价止盈单
            for co in close_limit_by_sym.get(sym, []):
                co_side = str(co.get("side", "")).lower()
                co_pos = str(co.get("posSide", "")).lower()
                co_price = _safe_float(co.get("price"))
                if co_price <= 0:
                    continue
                if co_pos in ("short", "long") and co_pos != hold_side:
                    continue
                if hold_side == "short" and co_side in ("buy", "close_short"):
                    if ref_p <= 0 or co_price < ref_p:
                        tp_prices.append(co_price)
                elif hold_side == "long" and co_side in ("sell", "close_long"):
                    if ref_p <= 0 or co_price > ref_p:
                        tp_prices.append(co_price)

            positions.append(
                SyncedPosition(
                    symbol=sym,
                    hold_side=hold_side,
                    size=size,
                    entry_price=entry_price,
                    mark_price=mark_price,
                    leverage=leverage,
                    margin_mode=margin_mode,
                    unrealized_pnl=unrealized_pnl,
                    margin_usdt=margin_usdt,
                    liq_price=liq_price,
                    c_time_ms=c_time_ms,
                    has_sl=len(sl_orders) > 0,
                    sl_orders=sl_orders,
                    tp_prices=tp_prices,
                )
            )

        sl_covered = sum(1 for pos in positions if pos.has_sl)
        return AccountSyncSnapshot(
            ok=True,
            configured=True,
            synced_at_bj=now_bj,
            synced_ts=now_ts,
            server_offset_ms=self.public_client.time_offset_ms,
            positions=positions,
            open_pending_orders=open_pending_orders,
            total_pending_orders=len(pending_raw),
            plan_orders_count=len(plan_raw),
            sl_covered_count=sl_covered,
        )
