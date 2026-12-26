# Altcoin Radar (`altcoin_radar`) — Agent Rules

## 1. 模块地图（源码均在 `altcoin_radar/`）
- **行情与只读同步**：`bitget_client.py`（公开行情 + 3 个 Bitget 合约只读 GET）、`orderflow.py`
- **策略与打分**：`strategy.py`（A/B/C 空单 + 低多）、`scorer.py`、`pa_smc.py`（PA/SMC/AB=CD）
- **模拟盘与风控**：`paper_trader.py`（1m 真实行情玩法 A/B）、`position_monitor.py`、`tracker.py`、`storage.py`
- **交互与画图**：`main.py`（主循环 + `--export-json`）、`bot_handler.py`、`notifier.py`、`chart_gen.py`、`config.py`

## 2. Windows 验证命令（始终使用项目虚拟环境）
- 安全守卫：`altcoin_radar\.venv\Scripts\python.exe scripts\guard.py`
- 回归测试：`altcoin_radar\.venv\Scripts\python.exe altcoin_radar\test_v24.py`（按需跑 `test_phase1.py` / `test_v22.py` / `test_v23.py`）
- JSON 导出验收：`altcoin_radar\.venv\Scripts\python.exe altcoin_radar\main.py --export-json`

## 3. 模型与思考强度路由
- **策略设计 / 未来函数审查 / 强平与费率公式**：Gemini 4 Neon（`High`），重大改动先 `/grill-me`
- **日常编码 / 修 Bug / 补单测**：Gemini 4 Neon（`Medium`）
- **跨千行大文件阅读 / 批量巡检**：Orchestrator 或 `/swarm` 并行只读

## 4. 不可妥协的安全与工程红线
1. **Bitget 严格只读**：严禁出现任何下单、撤单、改杠杆、划转、提现端点或非 Telegram 的 `POST/PUT/DELETE/PATCH`。
2. **密钥零泄露**：严禁读取、打印或提交 `altcoin_radar/.env`（只允许参考 `.env.example`）；报错必须走 `config.redact_sensitive()`。
3. **零未来函数**：策略信号与急刹车仅可使用已收盘 K 线，撮合坚持悲观先判止损。
4. **风控与文档同步**：默认单笔硬损 `5U`（极薄盘 `2.5U`），仅高风险高收益机会可适度提至 `<= 10U`；修改版本号、指令数、风控参数或 JSON 字段时，同步更新 `README.md`、`MUSE_INTEGRATION.md` 与 `config.py`。

## 5. 按需加载的模块化技能（`.agents/skills/`）
- 量化/未来函数审计：`quant-audit` | 图表视觉验收：`chart-visual-check`
- 模拟盘 A/B 复盘：`paper-ab-report` | 发版前体检：`safe-release`
