---
name: quant-audit
description: >-
  Use this skill when modifying or auditing strategy.py, scorer.py, pa_smc.py,
  orderflow.py, paper_trader.py, or position_monitor.py to check for lookahead
  bias, funding-rate normalization, liquidation/fee/slippage math, and concurrency
  mutex edge cases.
---

# Quant & Risk Audit Runbook

在修改或审查策略与模拟撮合代码时，按以下清单逐项核查（建议切到 Gemini 4 Neon High）：

## 1. 零未来函数（Lookahead Bias）检查
1. 检查所有 K 线切片（尤其是 5m V 反急刹车、15m 微结构、1H/4H 分形摆动拐点）：确认排除了未收盘的最后一根动态 K 线（如 `iloc[:-1]` 或基于 `ts + interval <= now` 过滤）。
2. 检查 `tracker.py` 与 `paper_trader.py`：成交时间戳 `filled_at` 必须严格 `>= created_at`；同一根 1m K 线同时触及止损与止盈时，必须悲观先判止损。

## 2. 资金费率与强平/费用公式检查
1. 资金费率 1 小时等效归一化：确认正确区分 1h / 4h / 8h 结算周期，且多空支付/收取方向无反号。
2. 玩法 A（硬损 + 最大安全逐仓杠杆）：确认结构止损价严格早于逐仓强平价，极薄盘自动降仓。
3. 玩法 B（固定 10U × 20x / 50x）：确认维持保证金率、双边手续费（Maker 0.02% / Taker 0.06%）与动态滑点已计入强平价和净盈亏。

## 3. 并发、互斥与大盘过滤检查
1. 单币全局互斥（已有持仓或未成交限价单禁止重复开单）、总并发 ≤ 4、单向 ≤ 3、挂单 6h 超时撤单。
2. BTC 顺逆风过滤：`btc.is_pumping` 禁开新空单；BTC 急跌阈值禁开新多单；`v_rebound_brake` 禁开空。

## 4. 验收输出
列出按 `严重 / 中等 / 建议` 分级的问题清单，附具体文件名与行号；未获用户确认前不自动改动策略参数。
