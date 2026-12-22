"""Google Antigravity (verified agy 1.6.1) strict camelCase protojson hook adapter.

CRITICAL CONTRACT: Antigravity user/workspace PreToolUse hooks fail OPEN on non-zero
exit codes or malformed JSON. This adapter therefore ALWAYS catches unexpected errors
and returns exit code 0 with strict protojson `{"decision": "deny", "reason": "..."}`
on any block or safety pause.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dgs.hooks_engine import (
    evaluate_post_edit,
    evaluate_pre_edit,
    evaluate_session_start,
    evaluate_stop,
)
from dgs.policy import analyze_shell_command
from dgs.user_messages import msg_baseline_unreadable

WRITE_TOOLS = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}


def extract_tool_write_info(tool_name: str, tool_args: dict[str, Any]) -> tuple[bool, list[str]]:
    if tool_name in WRITE_TOOLS:
        paths: list[str] = []
        for key in ("Path", "TargetFile", "path", "file_path"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        return True, list(dict.fromkeys(paths))

    if tool_name == "run_command":
        cmd = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
        return analyze_shell_command(cmd)

    return False, []


def _resolve_cwd(payload: dict[str, Any], project_dir: Path | None) -> Path:
    if project_dir is not None:
        return project_dir.resolve()
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return Path(raw_cwd).resolve()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str):
        return Path(ws[0]).resolve()
    return Path(".").resolve()


def handle_hook(event: str, payload: dict[str, Any], *, project_dir: Path | None = None) -> tuple[int, dict[str, Any]]:
    try:
        cwd = _resolve_cwd(payload, project_dir)
        session_id = str(payload.get("conversationId") or "default")

        if event == "session-start":
            res = evaluate_session_start(cwd, host="antigravity", session_id=session_id)
            ctx = res.get("context_text") or ""
            if ctx:
                return 0, {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": ctx,
                            }
                        }
                    ]
                }
            return 0, {}

        if event == "pre-edit":
            tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool_name = str(tc.get("name") or "")
            tool_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            is_write, paths = extract_tool_write_info(tool_name, tool_args)
            res = evaluate_pre_edit(
                cwd,
                host="antigravity",
                session_id=session_id,
                tool_name=tool_name,
                is_write=is_write,
                target_paths=paths,
            )
            if res["decision"] == "deny":
                return 0, {
                    "decision": "deny",
                    "reason": res["reason"],
                }
            return 0, {"decision": "allow"}

        if event == "post-edit":
            tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool_name = str(tc.get("name") or "")
            tool_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            _, paths = extract_tool_write_info(tool_name, tool_args)
            evaluate_post_edit(
                cwd,
                host="antigravity",
                session_id=session_id,
                tool_name=tool_name,
                target_paths=paths,
                tool_error=str(payload.get("error") or ""),
            )
            return 0, {}

        if event == "stop":
            evaluate_stop(
                cwd,
                host="antigravity",
                session_id=session_id,
                already_continuing=bool(payload.get("continuationActive")),
            )
            return 0, {"decision": "allow"}

        return 0, {}
    except Exception:
        # Fail-closed for PreToolUse using strict valid protojson and exit 0
        if event == "pre-edit":
            return 0, {
                "decision": "deny",
                "reason": msg_baseline_unreadable(),
            }
        return 0, {}
