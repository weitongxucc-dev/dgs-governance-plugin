"""Claude Code (verified 2.1.307) thin hook protocol adapter."""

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

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def extract_tool_write_info(tool_name: str, tool_input: dict[str, Any]) -> tuple[bool, list[str]]:
    if tool_name in WRITE_TOOLS:
        paths: list[str] = []
        fp = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(fp, str) and fp.strip():
            paths.append(fp.strip())
        # MultiEdit or batch edits
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            for ed in edits:
                if isinstance(ed, dict) and isinstance(ed.get("file_path"), str):
                    paths.append(ed["file_path"].strip())
        return True, list(dict.fromkeys(paths))

    if tool_name == "Bash":
        cmd = str(tool_input.get("command") or "")
        return analyze_shell_command(cmd)

    return False, []


def handle_hook(event: str, payload: dict[str, Any], *, project_dir: Path | None = None) -> tuple[int, dict[str, Any]]:
    cwd = Path(project_dir or payload.get("cwd") or ".").resolve()
    session_id = str(payload.get("session_id") or "default")

    if event == "session-start":
        res = evaluate_session_start(cwd, host="claude-code", session_id=session_id)
        ctx = res.get("context_text") or ""
        if ctx:
            return 0, {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": ctx,
                }
            }
        return 0, {}

    if event == "pre-edit":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        is_write, paths = extract_tool_write_info(tool_name, tool_input)
        res = evaluate_pre_edit(
            cwd,
            host="claude-code",
            session_id=session_id,
            tool_name=tool_name,
            is_write=is_write,
            target_paths=paths,
        )
        if res["decision"] == "deny":
            return 0, {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": res["reason"],
                }
            }
        return 0, {}

    if event == "post-edit":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        _, paths = extract_tool_write_info(tool_name, tool_input)
        evaluate_post_edit(
            cwd,
            host="claude-code",
            session_id=session_id,
            tool_name=tool_name,
            target_paths=paths,
        )
        return 0, {}

    if event == "stop":
        evaluate_stop(
            cwd,
            host="claude-code",
            session_id=session_id,
            already_continuing=bool(payload.get("stop_hook_active")),
        )
        return 0, {}

    return 0, {}
