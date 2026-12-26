"""
Phase 1 实测验证脚本（严禁使用模拟数据）：
1. 拉取 Bitget 实时 U 本位永续合约涨幅榜前 10
2. 拉取 BTCUSDT 1H / 4H 涨跌幅
3. 拉取涨幅榜第 1 名山寨币的 1H / 1D K 线、持仓量（OI）和资金费率
4. 验证 SQLite storage.py 的 OI 记录与冷却读写
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

from bitget_client import BitgetPublicClient
from storage import RadarStorage

EXCLUDED_SYMBOLS = {
    "BTCUSDT",
    "ETHUSDT",
    "USDCUSDT",
    "USDEUSDT",
    "FDUSDUSDT",
    "DAIUSDT",
    "TUSDUSDT",
}


def safe_float(val: object, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    env_path = base_dir / ".env"
    if env_path.exists():
        load_dotenv(env_path)
        print(f"[INFO] 已加载配置文件: {env_path}")
    else:
        print(f"[INFO] 未检测到 .env 文件，当前以直连模式运行（PROXY_URL 为空）")

    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        print(f"[INFO] 当前代理 PROXY_URL = {proxy_url}")

    client = BitgetPublicClient(proxy_url=proxy_url)

    try:
        # 1. 全量 U 本位永续合约行情 & 涨幅榜前 10
        print("\n" + "=" * 70)
        print("1. 拉取 Bitget V2 USDT-FUTURES 全量行情 & 涨幅榜前 10")
        print("=" * 70)
        tickers = client.get_tickers()
        print(f"成功获取合约总数: {len(tickers)}")
        if not tickers:
            print("[ERROR] 未获取到任何合约数据。")
            return 1

        print(f"单条 ticker 原始字段: {list(tickers[0].keys())}")

        sorted_tickers = sorted(
            tickers,
            key=lambda x: safe_float(x.get("change24h")),
            reverse=True,
        )
        top10 = sorted_tickers[:10]
        top10_rows = []
        for idx, t in enumerate(top10, start=1):
            top10_rows.append(
                {
                    "Rank": idx,
                    "Symbol": t.get("symbol"),
                    "LastPr": safe_float(t.get("lastPr")),
                    "Change24h(%)": round(safe_float(t.get("change24h")) * 100, 2),
                    "High24h": safe_float(t.get("high24h")),
                    "UsdtVol(M)": round(safe_float(t.get("usdtVolume")) / 1e6, 2),
                    "FundingRate(%)": round(safe_float(t.get("fundingRate")) * 100, 4),
                }
            )
        pd.set_option("display.max_columns", None)
        pd.set_option("display.width", 140)
        print(pd.DataFrame(top10_rows).to_string(index=False))

        # 2. BTCUSDT 1H / 4H 涨跌幅
        print("\n" + "=" * 70)
        print("2. 拉取 BTCUSDT 1H / 4H K 线及涨跌幅")
        print("=" * 70)
        btc_1h = client.get_candles("BTCUSDT", granularity="1H", limit=5)
        btc_4h = client.get_candles("BTCUSDT", granularity="4H", limit=5)

        btc_1h_open = float(btc_1h.iloc[-1]["Open"])
        btc_1h_close = float(btc_1h.iloc[-1]["Close"])
        btc_1h_chg = (btc_1h_close - btc_1h_open) / btc_1h_open * 100.0

        btc_4h_open = float(btc_4h.iloc[-1]["Open"])
        btc_4h_close = float(btc_4h.iloc[-1]["Close"])
        btc_4h_chg = (btc_4h_close - btc_4h_open) / btc_4h_open * 100.0

        print(
            f"BTCUSDT 最新价: {btc_1h_close:.2f} | "
            f"当前 1H 涨跌幅: {btc_1h_chg:+.2f}% | "
            f"当前 4H 涨跌幅: {btc_4h_chg:+.2f}%"
        )
        print("\nBTCUSDT 最近 3 根 1H K 线:")
        print(btc_1h.tail(3))

        # 3. 选取涨幅榜第 1 名山寨币，拉取 1H/1D K 线、OI 与资金费率
        target_ticker = next(
            (t for t in sorted_tickers if t.get("symbol") not in EXCLUDED_SYMBOLS),
            sorted_tickers[0],
        )
        target_symbol = str(target_ticker["symbol"])
        target_price = safe_float(target_ticker.get("lastPr"))
        target_high_24h = safe_float(target_ticker.get("high24h"))

        print("\n" + "=" * 70)
        print(f"3. 拉取涨幅榜标的 [{target_symbol}] 1H / 1D K 线、持仓量(OI)与资金费率")
        print("=" * 70)

        df_1h = client.get_candles(target_symbol, granularity="1H", limit=60)
        print(f"\n[{target_symbol}] 1H K 线（共 {len(df_1h)} 根，展示最后 5 根）:")
        print(df_1h.tail(5))

        df_1d = client.get_candles(target_symbol, granularity="1D", limit=90)
        print(f"\n[{target_symbol}] 1D K 线（共 {len(df_1d)} 根，展示最后 5 根）:")
        print(df_1d.tail(5))

        oi_raw = client.get_open_interest(target_symbol)
        print(f"\n[{target_symbol}] 持仓量 (OI) 原始返回 JSON:")
        print(json.dumps(oi_raw, ensure_ascii=False, indent=2))

        oi_size = 0.0
        if isinstance(oi_raw, dict):
            oi_list = oi_raw.get("openInterestList")
            if isinstance(oi_list, list) and oi_list:
                oi_size = safe_float(oi_list[0].get("size"))
        oi_usdt = oi_size * target_price
        print(
            f"解析结果: OI 币数 = {oi_size:,.2f} | 估算 OI_USDT = {oi_usdt:,.2f} USDT "
            f"({oi_usdt / 1e6:.2f}M)"
        )

        fund_raw = client.get_current_fund_rate(target_symbol)
        print(f"\n[{target_symbol}] 当前资金费率原始返回 JSON:")
        print(json.dumps(fund_raw, ensure_ascii=False, indent=2))

        # 4. 验证 SQLite storage.py
        print("\n" + "=" * 70)
        print("4. 验证 SQLite storage.py（写入真实 OI 快照与冷却状态读取）")
        print("=" * 70)
        db_path = base_dir / "radar.db"
        with RadarStorage(db_path=db_path) as storage:
            ts = storage.record_oi(target_symbol, oi_usdt=oi_usdt, price=target_price)
            oi_stats = storage.get_oi_change_stats(target_symbol, current_oi_usdt=oi_usdt)
            can_send = storage.can_alert(target_symbol, current_high_24h=target_high_24h)
            print(f"SQLite 数据库路径: {db_path}")
            print(f"写入 OI 快照成功: symbol={target_symbol}, ts={ts}, oi_usdt={oi_usdt:,.2f}")
            print(f"4h OI 变化统计: {oi_stats}")
            print(f"冷却检查 can_alert({target_symbol}): {can_send}")

        print("\n[SUCCESS] Phase 1 全部公开行情接口与本地存储验证通过！")
        return 0

    except requests.exceptions.RequestException as exc:
        print("\n[ERROR] 网络请求失败或超时！", file=sys.stderr)
        print(f"错误详情: {exc}", file=sys.stderr)
        print(
            "\n提示：如果在本地 Windows 环境访问 Bitget 受限，请在 altcoin_radar/.env 中配置代理，例如：\n"
            "  PROXY_URL=http://127.0.0.1:7890\n"
            "（端口号请按你本地 Clash / v2rayN 等代理软件的实际 HTTP 端口填写）",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(f"\n[ERROR] 运行异常: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
