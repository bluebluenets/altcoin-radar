---
name: paper-ab-report
description: >-
  Use this skill when the user asks to review paper trading performance,
  compare Plan A vs Plan B (20x/50x), analyze radar.db or paper_trading.db
  results, or generate a weekly quant performance report.
---

# Paper Trading A/B Review Runbook

以**纯只读方式**查询 `altcoin_radar/paper_trading.db` 与 `altcoin_radar/radar.db`，生成结构化对比复盘报告：

## 步骤
1. 使用 `altcoin_radar\.venv\Scripts\python.exe` 以只读 SQLite URI（`file:...?mode=ro`）探查表结构与近 7 天/全量记录，禁止写库或删表。
2. 核心统计维度：
   - **玩法 A（主仓安全杠杆）vs 玩法 B（10U×20x / 10U×50x）**：总单数、成交率、胜率、扣除费滑后的净 R / 净 USDT、最大连续回撤、玩法 B 爆仓次数与占比。
   - **分策略拆解**：Mode A / Mode B / Mode C 空单、`/long` 低多、PA/SMC/AB=CD 多单、顺势切换（组合 C）的各自表现。
   - **异常与拖累项**：亏损最多的前 5 个币种、6h 超时撤单比例、极薄盘与正常盘表现差异。
3. 给出不超过 3 条**可验证的调参建议**（明确说明数据支撑，不拍脑袋）。
4. 若用户要求存档，可导出 Markdown 报告或配合 Google Drive 上传。
