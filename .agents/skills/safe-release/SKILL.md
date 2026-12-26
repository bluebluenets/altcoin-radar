---
name: safe-release
description: >-
  Use this skill before cutting a new version, packaging a zip/commit, or
  connecting Muse / external agents to verify guardrails, config-doc alignment,
  JSON export schema, and regression tests.
---

# Pre-Release Safety & Consistency Runbook

发版、打包或对接 Muse 实盘前，按顺序执行以下检查：

## 1. 安全红线守卫
运行：
```powershell
altcoin_radar\.venv\Scripts\python.exe scripts\guard.py
```
确认返回 `[GUARD OK]`，零违规。

## 2. 文档与配置一致性核对
对比 `altcoin_radar/config.py`、`altcoin_radar/.env.example`、`altcoin_radar/README.md`、`altcoin_radar/MUSE_INTEGRATION.md`、`altcoin_radar/main.py`：
- 版本号一致（避免残留旧版本注释）。
- 默认硬损金额与极薄盘硬损一致（明确 5U/2.5U 或 10U/5U）。
- Telegram 指令列表与 `bot_handler.py` 实际注册指令一致。

## 3. 回归与 JSON 导出验收
1. 运行回归脚本：`altcoin_radar\.venv\Scripts\python.exe altcoin_radar\test_v24.py`（需要网络连通 Bitget 公开行情）。
2. 验证 `altcoin_radar\.venv\Scripts\python.exe altcoin_radar\main.py --export-json` 输出的 JSON 字段与 `MUSE_INTEGRATION.md` 契约完全对齐。
3. 确认未遗留临时测试图片、未把 `.env` 或 `.db` 打进任何发布包。
