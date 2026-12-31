# altcoin-radar (V2.6)

我自己写来盯 Bitget 山寨合约的扫描脚本，顺带挂了一套 1 分钟 K 线的模拟盘用来跑对照。

代码只调 Bitget 公开行情和 3 个合约只读 GET 接口，**没有任何下单、撤单、改杠杆或提现代码**。我自己都是手动看图开单，不想把交易权限交出去；想用的人复制 `.env.example` 填自己的 Telegram 和（可选）只读 API 就行，仓库里不包含任何私人配置和历史数据。

---

## 它平时干什么

1. **暴涨山寨做空扫描（Mode A / B / C）**
   每 5 分钟扫一遍 Bitget U 本位永续涨幅榜，过滤掉 TradFi/股票类合约和极薄盘。重点看暴涨后的回撤结构、1H/15m VWAP、盘口 ±2% 深度、主动买卖比、小时归一化资金费率以及 5m 已收盘 K 线的 V 反急刹车。OI 低于 15M 的小盘只给提示不硬拦；命中 `⭐ 精选共振(IFVG+VEGAS+OI≥15M)` 的 S 级空单可穿透 BTC 日线多头区拦截放行。
2. **强势币回踩低多（L1 精选）**
   只挑有现货成交支撑、站稳 4H MA20 且 1H MA10 >= MA20 的强势山寨回踩机会。自动进模拟盘、信号频道和 `/stats` 多空拆分战绩走 L1 门槛（`4H Alpha >= 4%`、`24h 现货 >= 2M`、`RR >= 1.4`）；手动 `/long` 仍列前 3 并标出有没有过 L1 线。
3. **主流币纯 `4H` 假突破反转（`major_fib.py`，可选独立频道）**
   单独盯 `BTCUSDT / ETHUSDT` 的 **`4H` Fib `1.113–1.272 / 1.382–1.618`** 假突破反转（双向多空，10 个月带严格滑点实测 `PF 1.49`）。配了 `MAJOR_SIGNAL_CHANNEL_ID` 会独立推到专属频道，模拟盘也使用完全隔离的 `MAJOR_FIB_BTCETH` 账本。
4. **PA / SMC / AB=CD 自动画线**
   `/pa` 用来看趋势线、MSS、OB 区间和 AB=CD 目标位。回测下来裸 PA/SMC 直接抄底容易在熊市接飞刀，所以没让它自动进模拟盘，只保留作画图辅助。
5. **Bitget 只读持仓盯盘（完全可选）**
   填了只读 API 后，每 45 秒同步一次真实持仓和挂单：没挂止损会提醒、按真实均价和 0.12% 双边费算出无损保本价、全仓开极薄盘会提示切逐仓。**不填、甚至没有 Bitget 账号，也能正常跑所有行情扫描、画图、模拟盘和主流币 `4H` Fib。**
6. **1 分钟 K 线模拟盘对照**
   后台用实时 1m K 线跑对照账本（主仓是 `50% TP1 落袋 + 50% 移无损保本博 TP2` + BTC 日线 MA20 顺势过滤，另有 `+0.8R 提前保本`、`TP1 全平`、纯空、纯低多、20x 真实强平以及主流币独立账本）。之前测过的 50x 账本半年爆了 541 次归零，V2.6 直接删掉了。

---

## 不会用 GitHub / 没有交易所账号也能用（给 AI 助手看）

- **不需要任何交易所账号或 API Key**：扫盘、画图、主流币 `4H` Fib、模拟盘和 `--export-json` **全部只调 Bitget 公开行情 GET 接口**。
- **不一定要用 Telegram**：如果给国内手机/长辈收提醒，最省事的是接**飞书群自定义机器人 Webhook**（国内直连、无需代理），其次是**企业微信群机器人**或 **PushPlus / Server酱**。

如果你把本仓库丢给 AI 助手（Claude / ChatGPT / Cursor / Antigravity 等）帮忙配置，直接复制下面这段话给它：

```text
请阅读这个仓库的 SETUP_GUIDE.md 和 altcoin_radar/MUSE_INTEGRATION.md。
目标：帮我部署一个只读行情提醒，不需要交易所账号、不要填任何 Bitget API Key。
请把 python altcoin_radar/main.py --export-json（或定时扫描结果）接入我指定的通知渠道（飞书群 Webhook / 企业微信 Webhook / Telegram 任选其一），
重点推送主流币 BTC/ETH 的 4H Fib 反转信号、L1 精选低多和 ⭐ 精选共振空单，运行前先跑 scripts/guard.py 和 altcoin_radar/test_v26.py。
```

---

## 实际出图效果

机器人推送到 Telegram 的图片全部用英文标注（防止 Linux 服务器缺中文字体变方块），时间轴统一 UTC+8。

### 1. 暴涨空单 1H + 90D 双拼图（`/check` / `/top`）
左图画最近 48 根 1H K 线、均线、VWAP 和分批挂单/止损/止盈线；右图给 90 天日线位置，方便一眼看清是在半山腰还是历史底部反弹。

![雷达双拼K线示例](./docs/sample_radar_dual_chart.png)

### 2. PA / SMC / AB=CD 自动画线图（`/pa`）
左图 1H 自动标出上升趋势线、MSS 突破位、OB 区间和 AB=CD 预测点，右图配 4H EMA20/50/200 大趋势。

![PA SMC 自动画线示例](./docs/sample_pa_smc_chart.png)

---

## 10 个月回测结果（2026-03 ~ 2026-12，47 标的）

在把低多门槛升到 L1 之前，用 Binance Vision 的 5m K 线、真实资金费率和 5m OI 数据跑了一遍 10 个月离线回测（按已收盘整点发信号，同根 K 线同时碰到止损和止盈一律先判止损，含手续费与滑点）。

完整记录和单笔 K 线抽检看 [audit_charts/v26_10m_audit_report.md](./audit_charts/v26_10m_audit_report.md)。

### 1. 净值曲线、水下回撤与月度拆解
`H1 混合（V2.6 纯空 + L1 低多）` 10 个月净收益 `+299.2U (+36.4R)`，PF `1.27`，最大回撤 `-11.5%`，最长水下套牢 60 天。需要注意 L1 低多的利润高度集中在顺风月（2026-09 单月占了 75%），平时信号不多，别手痒硬做。

![10个月净值曲线与水下回撤](./audit_charts/01_equity_underwater_monthly.png)

### 2. 去掉最大几笔赢单还能不能赚（去尾测试）
直接删掉前 1 / 3 / 5 大赢单后，L1 低多还剩 `+208.4U / +165.0U / +123.0U`（`+16.8R`），纯空还剩 `+23.9U`（`+6.1R`），不是靠一两笔妖币撞大运撑出来的。

![单笔R分布与去尾验证](./audit_charts/02_r_hist_and_tail_removal.png)

### 3. L1 参数二维热力图（看有没有过拟合）
横纵轴扫 `Alpha`、`现货成交额` 和 `RR`，整片绿区比较平缓，不是只有某一个孤立数字能赚钱的尖峰。

![L1 参数热力图](./audit_charts/03_l1_2d_parameter_heatmaps.png)

### 4. 单币贡献与亏损月归因
3 月纯空亏得最多，拆开看基本栽在 `OI < 15M` 的极小盘插针上（7 笔只赢 1 笔，亏掉 `-46.5U`），同月 `OI > 50M` 的空单胜率 75%。所以 V2.6 在卡片上加了 `OI < 15M` 提醒。

![单币贡献与亏损月归因](./audit_charts/04_symbol_contrib_and_dd_months.png)

### 5. 手续费与滑点放大 1x ~ 3x 压测
把手续费和冲击滑点拉到 2 倍，混合策略还能赚 `+206.4U`（PF `1.18`）；拉到 3 倍后纯空微亏（`-15.5U`），L1 低多仍有 `+172.7U`（PF `1.35`）。这也说明做空必须尽量挂限价单，少追市价。

![费滑压力测试与流动性分级对账](./audit_charts/05_u_vs_r_audit_and_fee_stress.png)

---

## 自己跑回测（Colab）

不想搭本地环境可以直接在 Google Colab 免费 CPU 上跑：

- 主回测（V2.5.2 / V2.6 + MAE/MFE）：[v252_colab_quant_lab.ipynb](./v252_colab_quant_lab.ipynb) · [Open in Colab](https://colab.research.google.com/github/bluebluenets/altcoin-radar/blob/main/v252_colab_quant_lab.ipynb)
- 初版长周期回测：[v25_colab_quant_lab.ipynb](./v25_colab_quant_lab.ipynb) · [Open in Colab](https://colab.research.google.com/github/bluebluenets/altcoin-radar/blob/main/v25_colab_quant_lab.ipynb)
- V2.7 VCP / 沉睡唤醒对照实验（实测效果不好已放弃，留档防踩坑）：[v27_vcp_wakeup_ablation_lab.ipynb](./v27_vcp_wakeup_ablation_lab.ipynb) · [Open in Colab](https://colab.research.google.com/github/bluebluenets/altcoin-radar/blob/main/v27_vcp_wakeup_ablation_lab.ipynb)

---

## 怎么跑起来

Telegram Bot、私人频道和 Bitget 只读 Key 的申请步骤都写在 [SETUP_GUIDE.md](./SETUP_GUIDE.md) 里（如果不想用 Telegram，里面也写了 Discord、飞书、钉钉、Bark 等替代办法）。

```bash
cd altcoin_radar
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env    # 填你自己的 Token / Chat ID（Bitget 只读 Key 可留空）

# 跑一遍只读安全检查和离线单测
python ../scripts/guard.py
python test_v26.py

# 启动常驻扫描 + 模拟盘 + Telegram 交互
python main.py

# 如果只想定时拿 JSON 信号接自己的脚本或 Muse
python main.py --export-json
```

更多说明：
- 模块清单与 Telegram 8 个指令：[altcoin_radar/README.md](./altcoin_radar/README.md)
- 配置步骤与替代推送方案：[SETUP_GUIDE.md](./SETUP_GUIDE.md)
- JSON 输出格式与外部 Agent 接入：[altcoin_radar/MUSE_INTEGRATION.md](./altcoin_radar/MUSE_INTEGRATION.md)
- 10 个月回测详细记录（含单笔 K 线抽检图）：[audit_charts/v26_10m_audit_report.md](./audit_charts/v26_10m_audit_report.md)
