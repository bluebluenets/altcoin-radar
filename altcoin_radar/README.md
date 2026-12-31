# altcoin_radar (V2.6)

核心源码目录。全部请求均为 Bitget 公开行情 GET 与 3 个合约只读 GET，不含下单和资金划转代码；敏感配置统一从本地 `.env` 读取。

## 主要模块

- **行情与订单流**：`bitget_client.py`（公开行情 + 只读持仓/委托同步）、`orderflow.py`（±2% 深度买卖比、近 100 笔主动买卖、流动性扫荡与高位吸收）
- **策略与打分**：`strategy.py`（Mode A/B/C 空单、L1 VWAP 回踩低多、1H ATR 动态止损、小时等效费率、已收盘 5m V 反急刹车）、`scorer.py`、`pa_smc.py`（PA/SMC/AB=CD 自动识别）
- **画图与通知**：`chart_gen.py`（1H+90D 双拼图与 PA/SMC 自动画线图，英文标签 + UTC+8）、`notifier.py`、`bot_handler.py`
- **模拟盘与风控**：`paper_trader.py`（1m 真实行情 6 账本对照）、`position_monitor.py`（Bitget 只读持仓同步、保本价与漏挂止损提醒）、`tracker.py`、`storage.py`

## V2.6 改动要点

1. **空单与低多门槛**
   - 空单保留 Mode A / B / C，止损下限抬到 `>= 3.5%` 避开高频插针；`0 < OI < 15M` 的小盘在卡片上给温和提示，不硬拦截；同时非阻断标出 `⭐ 精选共振(IFVG+VEGAS+OI≥15M)`（仅作标签提示，不改原 V2.6 硬门槛）。
   - 低多（VWAP 回踩）自动入模拟盘、进私人频道和导出 JSON 采用 10 个月回测验出的 **L1 线**（`4H Alpha >= +4.0%`、`24h 现货 >= 2M USDT`、`RR >= 1.4`）；`/long` 手动查榜仍给 Top 3 并标注是否过 L1 线。
   - **主流币独立线（`major_fib.py`）**：单独盯 `BTCUSDT / ETHUSDT` 的 `1H / 4H` **Fib `1.113–1.272 / 1.382–1.618` 假突破反转**（双向多空），配置 `MAJOR_SIGNAL_CHANNEL_ID` 后独立推到专属频道，并在模拟盘里使用完全隔离的 `MAJOR_FIB_BTCETH` 账本。
2. **出场与杠杆**
   - 模拟盘主仓用 `50% TP1 Maker 落袋 + 50% 移无损保本（含 0.12% 费）博 TP2`，从下一根 K 线开始判，不做同根假设。
   - 组合 C 顺势开关：BTC 日线跌破 `MA20 * 0.98` 停开新多，涨破 `MA20 * 1.02` 停开新空。
   - 安全逐仓杠杆上限 `15x`，删掉此前回测爆仓 541 次的 `50x` 账本，保留 6 个对照账本（主仓、+0.8R 提前保本、TP1 全平、纯空、纯低多、20x 真实强平）。
3. **PA / SMC**
   - 加了 4H EMA20 逆势提示，只用于 `/pa` 画图看盘，不自动喂给模拟盘抄底。

## 启动与命令

```bash
python -m venv .venv
.venv\Scripts\activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

python ../scripts/guard.py
python test_v26.py
python main.py                 # 常驻运行
python main.py --export-json   # 导出标准 JSON 到 latest_signals.json
```

### Telegram 8 个指令
- `/top`：实时涨幅榜前 3 体检 + 一键出双拼图
- `/check 币名`：单币空单点位卡 + 双拼图
- `/pa` / `/pa 币名`：PA / SMC / AB=CD 自动画线图
- `/long`：强势现货回踩低多前 3（标明是否过 L1 线）
- `/holds`：Bitget 只读持仓、保本价与止损检查
- `/paper`：6 账本 1m 模拟实盘对照面板
- `/stats`：S 级信号 1m/5m 核验战绩（扣 0.12% 费滑）
- `/status`：运行状态与同步检查

完整新手配置见根目录 [../SETUP_GUIDE.md](../SETUP_GUIDE.md)，JSON 字段说明见 [MUSE_INTEGRATION.md](./MUSE_INTEGRATION.md)。
