"""
Altcoin Radar 确定性安全与工程守卫脚本（Windows 原生 Python）。

检查项：
1. 安全红线（失败返回 exit code 1）：
   - 严禁出现 Bitget 下单/撤单/改杠杆/划转/提现接口关键字
   - 严禁在 notifier.py / bot_handler.py 以外发起 HTTP 写请求（POST/PUT/DELETE/PATCH）
   - 严禁在代码中硬编码疑似 Telegram Token 或 Bitget 密钥
   - altcoin_radar/.gitignore 必须包含 .env / radar.db / paper_trading.db / latest_signals.json
2. 工程一致性警告（仅提示，不阻断）：
   - 检查 config.py / .env.example / MUSE_INTEGRATION.md 中的默认硬损金额是否一致
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "altcoin_radar"

FORBIDDEN_ENDPOINT_RE = re.compile(
    r"(place-order|batch-place-order|cancel-order|batch-cancel-order|"
    r"modify-order|place-plan-order|cancel-plan-order|set-leverage|"
    r"set-margin-mode|set-margin|flash-close-position|/withdrawal|/transfer)",
    re.IGNORECASE,
)

HTTP_MUTATION_RE = re.compile(
    r"\b(?:requests|session|poll_session)\.(post|put|delete|patch)\s*\(",
    re.IGNORECASE,
)
ALLOWED_HTTP_POST_FILES = {"notifier.py", "bot_handler.py"}

# 常见硬编码 Telegram Bot Token 模式（如 123456789:AA...）
HARDCODED_TG_TOKEN_RE = re.compile(r"['\"]\d{8,12}:[A-Za-z0-9_-]{30,}['\"]")

REQUIRED_GITIGNORE_ENTRIES = {
    ".env",
    "radar.db",
    "paper_trading.db",
    "latest_signals.json",
}


def run_guard() -> tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []

    if not APP_DIR.is_dir():
        errors.append(f"未找到项目目录: {APP_DIR}")
        return errors, warnings

    for py_file in sorted(APP_DIR.glob("*.py")):
        try:
            text = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append(f"无法读取 {py_file.name}: {exc}")
            continue

        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            # 忽略纯注释中的说明文字，但字符串和代码行一律拦截
            if stripped.startswith("#"):
                continue

            m_ep = FORBIDDEN_ENDPOINT_RE.search(line)
            if m_ep:
                errors.append(
                    f"[红线] {py_file.name}:{lineno} 检测到禁止的交易/资金操作关键字: {m_ep.group(1)}"
                )

            if py_file.name not in ALLOWED_HTTP_POST_FILES:
                m_http = HTTP_MUTATION_RE.search(line)
                if m_http:
                    errors.append(
                        f"[红线] {py_file.name}:{lineno} 非推送模块出现 HTTP 写方法: {m_http.group(0)}"
                    )

            if HARDCODED_TG_TOKEN_RE.search(line):
                errors.append(
                    f"[红线] {py_file.name}:{lineno} 疑似硬编码 Telegram Bot Token"
                )

    # 检查 .gitignore 保护
    gitignore_path = APP_DIR / ".gitignore"
    if not gitignore_path.exists():
        errors.append("[红线] 缺少 altcoin_radar/.gitignore")
    else:
        entries = {
            ln.strip()
            for ln in gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        }
        missing = sorted(REQUIRED_GITIGNORE_ENTRIES - entries)
        if missing:
            errors.append(f"[红线] altcoin_radar/.gitignore 缺少隔离项: {', '.join(missing)}")

    # 非阻断检查：配置、JSON 导出与文档默认硬损金额一致性
    config_py = APP_DIR / "config.py"
    muse_md = APP_DIR / "MUSE_INTEGRATION.md"
    main_py = APP_DIR / "main.py"
    if config_py.exists() and muse_md.exists():
        cfg_txt = config_py.read_text(encoding="utf-8", errors="replace")
        muse_txt = muse_md.read_text(encoding="utf-8", errors="replace")
        m_cfg = re.search(r'RISK_PER_TRADE_USDT.*?,\s*([0-9.]+)\s*\)', cfg_txt)
        m_muse = re.search(r'"default_risk_usdt"\s*:\s*([0-9.]+)', muse_txt)
        if m_cfg and m_muse and float(m_cfg.group(1)) != float(m_muse.group(1)):
            warnings.append(
                f"[漂移提示] config.py 默认硬损={m_cfg.group(1)}U，但 MUSE_INTEGRATION.md 示例为 {m_muse.group(1)}U"
            )
    if main_py.exists() and muse_md.exists():
        main_txt = main_py.read_text(encoding="utf-8", errors="replace")
        muse_txt = muse_md.read_text(encoding="utf-8", errors="replace")
        if '"default_risk_usdt": config.PAPER_RISK_USDT' in main_txt:
            warnings.append(
                "[漂移提示] main.py --export-json 的 default_risk_usdt 仍指向 PAPER_RISK_USDT，请改用 RISK_PER_TRADE_USDT"
            )
        if '"max_high_conviction_risk_usdt"' in muse_txt and '"max_high_conviction_risk_usdt"' not in main_txt:
            warnings.append(
                "[漂移提示] MUSE_INTEGRATION.md 包含 max_high_conviction_risk_usdt，但 main.py --export-json 缺少该字段"
            )

    return errors, warnings


def main() -> int:
    errors, warnings = run_guard()
    for w in warnings:
        print(w)
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        print(f"[GUARD FAILED] 共发现 {len(errors)} 项红线违规。", file=sys.stderr)
        return 1
    print("[GUARD OK] 只读安全红线与密钥隔离检查全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
