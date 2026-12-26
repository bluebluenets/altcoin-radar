"""
Antigravity Lifecycle Hook 适配器（严格遵循 Antigravity protojson 契约）。

用法：
  python scripts/hook_runner.py --event pre-tool
  python scripts/hook_runner.py --event post-tool
  python scripts/hook_runner.py --event stop
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict

# 确保同目录的 guard.py 可导入
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import guard  # noqa: E402

BLOCKED_CMD_RE = re.compile(
    r"(place-order|batch-place-order|cancel-order|modify-order|place-plan-order|"
    r"set-leverage|set-margin|flash-close-position|/withdrawal|/transfer|"
    r"\b(?:cat|type|get-content|gc|more|head|tail|notepad|code)\b[^|\r\n]*[\\/\"'\s]\.env\b|"
    r"\b(?:cat|type|get-content|gc|more|head|tail)\s+\.env\b)",
    re.IGNORECASE,
)


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _emit(payload: Dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()
    return 0


def handle_pre_tool(payload: Dict[str, Any]) -> int:
    tool_call = payload.get("toolCall") or {}
    name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args") or {}

    # 1. 禁止通过文件工具读取/修改 .env（允许 .env.example）
    if name in {"read_file", "view_file", "edit_file", "write_file"}:
        path_val = str(args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile") or "")
        if path_val:
            basename = Path(path_val.replace("\\", "/")).name.lower()
            if basename == ".env":
                return _emit(
                    {
                        "decision": "deny",
                        "reason": "安全红线拦截：禁止读取或修改 .env 密钥文件（请改看 .env.example）。",
                    }
                )

    # 2. 禁止在命令行执行 Bitget 下单/资金操作或打印 .env
    if name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        m = BLOCKED_CMD_RE.search(cmd)
        if m:
            return _emit(
                {
                    "decision": "deny",
                    "reason": f"安全红线拦截：命令命中禁止操作（{m.group(0).strip()}）。本仓库严禁实盘下单或泄露 .env。",
                }
            )

    return _emit({"decision": "allow"})


def handle_post_tool(payload: Dict[str, Any]) -> int:
    tool_call = payload.get("toolCall") or {}
    args = tool_call.get("args") or {}
    path_val = str(args.get("Path") or args.get("TargetFile") or "")

    # 仅在修改了 altcoin_radar 下的 .py 或 .gitignore 时触发快速守卫
    norm = path_val.replace("\\", "/").lower()
    if norm.endswith(".py") or norm.endswith(".gitignore"):
        errors, _ = guard.run_guard()
        if errors:
            msg = "[GUARD VIOLATION - 请立即修复]\n" + "\n".join(errors)
            return _emit({"overwriteResult": msg})

    return _emit({})


def handle_stop(payload: Dict[str, Any]) -> int:
    # 防止无限续跑：若已触发过一次 Stop 续跑或非正常结束，直接放行
    if payload.get("continuationActive"):
        return _emit({"decision": "allow"})
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL":
        return _emit({"decision": "allow"})

    errors, _ = guard.run_guard()
    if errors:
        return _emit(
            {
                "decision": "continue",
                "reason": "安全守卫 scripts/guard.py 未通过，请先修复以下红线违规后再结束：\n"
                + "\n".join(errors),
            }
        )

    return _emit({"decision": "allow"})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--event", required=True, choices=["pre-tool", "post-tool", "stop"])
    ns = parser.parse_args()
    payload = _read_stdin_json()

    if ns.event == "pre-tool":
        return handle_pre_tool(payload)
    if ns.event == "post-tool":
        return handle_post_tool(payload)
    return handle_stop(payload)


if __name__ == "__main__":
    raise SystemExit(main())
