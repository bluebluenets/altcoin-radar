# Altcoin Radar / Quant Monitor V2.6

> 经过 10 个月 47 标的（含 BTC/ETH 主流与活跃山寨）牛熊全周期审计 + 压力测试 + MAE/MFE 诊断实证的纯公开只读量化雷达、Bitget 只读实盘风控接管、以及 1m 真实行情模拟实盘引擎。

**安全红线**：本仓库代码 **100% 仅调用公开行情 GET 接口与 Bitget 合约持仓/订单只读 GET 接口**，严禁包含任何下单、撤单、改杠杆或提现代码；所有个人密钥均通过本地 `.env` 读取，已由 `.gitignore` 严格隔离。

---

## V2.6 核心升级亮点（全部由 10 个月真实回测 + MAE/MFE 实证驱动）

1. **双核正期望主线（`strategy.py` / `scorer.py` / `orderflow.py`）**
   - **空单核心（V2.6 雷达空）**：Mode A（顶部次高点空）/ Mode B（破位阶梯空）/ Mode C（15m 微结构快单），带资金费率 **1 小时等效归一化**（区分 1h/4h/8h）、**已收盘 5m K 线 V 反急刹车**（零未来函数），以及 `0 < OI < 15M USDT` 时卡片自动追加温和防插针提示（仅警示，不硬拦截）
   - **多单核心（VWAP 回踩低多 · L1 精选线）**：强制 `现价 > 4H MA20` + `1H MA10 >= MA20`；自动接入模拟盘、私人频道与 Muse JSON 导出采用 10 个月实证稳健高原 **L1 门槛**（`4H Alpha >= +4.0%` + `24h 现货 >= 2M USDT` + `RR >= 1.4`，3 倍费滑压测仍稳健正收益）；`/long` 手动查询保留 Top 3 并显式标注 `⭐达L1精选线` / `(观察·未达L1)`
   - **止损宽度与杠杆护栏**：Mode A/B 与低多止损下限提升至 **`>= 3.5%`**（彻底避开高频 2% 扫针区与费滑抽血），玩法 A 自动安全逐仓杠杆封顶 **`15x`**

2. **实证升级出场：`50% TP1 落袋 + 50% 移无损保本博 TP2`（`paper_trader.py`）**
   - MAE/MFE 实测显示原版 TP1 全平严重卖飞大肉（`85.7%` 低多与 `65.4%` 空单止盈后保本不打直接奔向 TP2）；
   - V2.6 模拟实盘主仓升级为 **`50% TP1 Maker 落袋 + 剩余 50% 移无损保本（含 0.12% 费）博 TP2`**，严格从下一根 K 线开始判定（零同根未来函数）；
   - 同步开启 **组合 C 宏观开关**（BTC 日线跌破 MA20×0.98 休战多单，涨破 MA20×1.02 休战空单）；
   - 淘汰 6 个月爆仓 541 次归零的 `50x` 账本，保留 6 大高质量对照账本：`V2.6 主仓(50%TP1+TP2)`、`主仓+0.8R 提前保本`、`TP1 全平对照`、`纯做空`、`纯低多`、`玩法B 10U×20x 真强平`。

3. **PA / SMC / AB=CD 自动画线看图参考（`pa_smc.py` + `chart_gen.py`）**
   - 新增 **4H EMA20 逆势防接飞刀降分警示**；
   - 不再让无 4H 大势过滤的裸 PA/SMC 形态自动喂给模拟盘抄底，保留 `/pa` 与 `/pa 币名` 作为手动自动画线看图神器，并在推送高分 VWAP 低多时自动附带 PA/SMC 画线图与跨维度共振标签。

4. **Bitget 只读实盘智能算账（`position_monitor.py`）**
   - 仅调用 3 个 GET 白名单端点同步真实持仓、未成交委托与计划止损单；
   - 提供全仓模式极薄盘防呆告警、保留原结构止损重算真实硬损与真实 RR、精准无损保本位（含 0.12% 双边费）、分模式 TP1 预计盈利、单批浮盈撤单提醒及非信号手动单 15m/1H 结构兜底。

5. **Muse / 外部 Agent 标准 JSON 信号输出**
   - 运行 `python main.py --export-json` 即输出经过正期望验证的双核标准化 JSON 信号（写入 `latest_signals.json` 并打印到 stdout），默认实盘护栏 `5U`（极薄盘 `2.5U`，高信念机会 `<= 10U`），详见 [MUSE_INTEGRATION.md](./MUSE_INTEGRATION.md)。

---

## 快速启动

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.venv/Scripts/activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 2. 复制并填写环境变量（严禁提交 .env 到 GitHub）
cp .env.example .env

# 3. 启动 V2.6 常驻雷达 + 模拟实盘 + Telegram 8 指令交互
python main.py

# 4. 导出标准 JSON 信号供 Muse 或外部执行器调用
python main.py --export-json
```

### Telegram 8 个核心指令
- `/top` — 实时精简对比榜 + 一键出图
- `/check 币名` — 单币空单体检卡 + 双拼图
- `/pa` / `/pa 币名` — PA / SMC / AB=CD 自动画线看图参考（带 4H 大势提示）
- `/long` — 强势现货支撑 VWAP 回踩低多前 3
- `/holds` — Bitget 只读实盘持仓与智能算账体检表
- `/paper` — V2.6 模拟实盘（50%TP1+保本TP2 vs +0.8R保本 / TP1全平 / 20x 对照面板）
- `/stats` — 1m/5m 精准战绩复盘（扣除 0.12% 费滑净 R）
- `/status` — 运行存活、Bitget 同步与模拟仓状态
