# Altcoin Radar / Quant Monitor V2.6

> **100% 纯公开只读量化雷达 + Bitget 合约只读实盘算账接管 + 1m 真实行情多账本模拟实盘 + 10 个月 47 标的机构级回测审计**

**安全红线**：本仓库代码 **严禁包含任何下单、撤单、改杠杆、划转或提现接口**，仅调用 Bitget V2 公开行情 GET 与 3 个合约只读 GET 端点；所有个人 Token / 密钥 / 频道 ID 均通过本地 `.env` 读取，严禁入库。

---

## 核心架构与文档导航

| 模块 / 文档 | 说明 |
| --- | --- |
| [`SETUP_GUIDE.md`](./SETUP_GUIDE.md) | **零基础配置与部署指南**（手把手申请 Telegram Bot / 私人频道 / 可选 Bitget 只读 API，附 Discord、飞书、钉钉、Bark 等替代通知方案推荐） |
| [`altcoin_radar/`](./altcoin_radar/) | **V2.6 线上主程序**（雷达扫描、订单流显微镜、PA/SMC/AB=CD 自动画线、6 账本 1m 模拟实盘、Bitget 只读持仓接管、Telegram 8 指令交互） |
| [`altcoin_radar/README.md`](./altcoin_radar/README.md) | 详细部署步骤、V2.6 双核策略说明与 Telegram 8 指令手册 |
| [`altcoin_radar/MUSE_INTEGRATION.md`](./altcoin_radar/MUSE_INTEGRATION.md) | **Muse / 外部 Agent 接入规范**（`python main.py --export-json` 标准 JSON 信号契约与实盘风控护栏） |
| [`audit_charts/v26_10m_audit_report.md`](./audit_charts/v26_10m_audit_report.md) | **10 个月（2026-03 ~ 2026-12）47 标的深度审计报告**（含水下回撤、去尾测试、L1 参数高原热力图、3x 费滑压测与逐笔 K 线零未来函数抽检） |
| [`scripts/guard.py`](./scripts/guard.py) | 发版安全守卫（强制检查只读红线、密钥隔离与配置-文档一致性） |

---

## V2.6 核心实证亮点

1. **双核正期望引擎（零未来函数）**
   - **空单核心（V2.6 雷达空）**：Mode A 顶部次高点 / Mode B 破位阶梯 / Mode C 15m 微结构快单；小时等效资金费率归一化、已收盘 5m K 线 V 反急刹车、`0 < OI < 15M` 极小盘温和防插针提示。
   - **多单核心（VWAP 回踩低多 · L1 精选线）**：强制 `4H > MA20` + `1H MA10 >= MA20`；自动接入模拟盘、私人频道与 Muse JSON 的精选阈值锁定在 10 个月实证稳健高原 **L1**（`4H Alpha >= +4.0%`、`24h 现货 >= 2M USDT`、`RR >= 1.4`）。
2. **实证出场与风控护栏**
   - Mode A/B 与低多止损下限 `>= 3.5%`，安全逐仓杠杆封顶 `15x`；
   - 主模拟仓采用 **`50% TP1 Maker 落袋 + 50% 移无损保本（含 0.12% 双边费）博 TP2`**，同步开启 **组合 C 宏观开关**（BTC 日线跌破 MA20×0.98 休战多单、涨破 MA20×1.02 休战空单）。
3. **10 个月回测实证总览（H1 混合 = V2.6 纯空 + L1 精选低多）**
   - 净收益 `+299.2U (+36.4R)`，PF `1.27`，最大回撤 `-11.5%`，蒙特卡洛正收益概率 `96.8%`；
   - 删掉前 5 大赢单后 `L1` 仍赚 `+123.0U (+16.8R)`；费滑放大至 `3.0x` 后 `L1` 仍赚 `+172.7U (PF 1.35)`。

![V2.6 10个月净值曲线、水下回撤与月度拆解](./audit_charts/01_equity_underwater_monthly.png)

---

## Google Colab 一键回测实验台

- **V2.5.2 / V2.6 双核 + MAE/MFE 回测笔记本**：[`v252_colab_quant_lab.ipynb`](./v252_colab_quant_lab.ipynb) · [在 Colab 中打开](https://colab.research.google.com/github/p3213192442-bit/altcoin-radar/blob/main/v252_colab_quant_lab.ipynb)
- **V2.5 初始版长周期回测笔记本**：[`v25_colab_quant_lab.ipynb`](./v25_colab_quant_lab.ipynb) · [在 Colab 中打开](https://colab.research.google.com/github/p3213192442-bit/altcoin-radar/blob/main/v25_colab_quant_lab.ipynb)
- **V2.7 VCP / 沉睡唤醒消融实验笔记本（实证淘汰记录）**：[`v27_vcp_wakeup_ablation_lab.ipynb`](./v27_vcp_wakeup_ablation_lab.ipynb) · [在 Colab 中打开](https://colab.research.google.com/github/p3213192442-bit/altcoin-radar/blob/main/v27_vcp_wakeup_ablation_lab.ipynb)

---

## 快速启动

```bash
cd altcoin_radar
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填入你自己的 Telegram Bot Token / Chat ID（可选填 Bitget 只读 Key）

# 1. 运行安全红线守卫与离线量化单测
python ../scripts/guard.py
python test_v26.py

# 2. 启动 V2.6 常驻雷达 + 模拟实盘 + Telegram 8 指令交互
python main.py

# 3. 导出标准 JSON 信号供 Muse 或外部 Agent 读取
python main.py --export-json
```
