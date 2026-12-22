"""Unit tests for all three host adapters' exact stdin/stdout protocols and multi-file write extraction."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from dgs.adapters import antigravity, claude_code, codex
from dgs.approvals import create_approval
from dgs.ledger import init_ledger, publish_release
from dgs.paths import dgs_state_dir
from dgs.user_messages import validate_user_facing_message


def _init_published_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(path), check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(path), check=True)
    init_ledger(path)
    secs = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Confirm before write"}]
    apr = create_approval(
        dgs_state_dir(path),
        approval_type="publish_approved",
        actor="owner",
        source_ref="s:1",
        target_domains=["product"],
        target_sections=secs,
    )
    publish_release(
        path,
        domains=["product"],
        sections=secs,
        approval_id=apr["approval_id"],
        summary_user_facing="素材处理规则已更新。新导入的素材将等你确认后再处理。已有草稿已保留。",
    )
    return path


class HostAdapterTests(unittest.TestCase):
    def test_claude_code_protocol_write_edit_bash_and_session_start(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_published_repo(Path(td) / "cc")

            rc_s, out_s = claude_code.handle_hook(
                "session-start",
                {"cwd": str(repo), "session_id": "cc-1", "hook_event_name": "SessionStart"},
            )
            self.assertEqual(rc_s, 0)
            self.assertEqual(out_s["hookSpecificOutput"]["hookEventName"], "SessionStart")
            self.assertIn("additionalContext", out_s["hookSpecificOutput"])

            rc_d, out_d = claude_code.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cc-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Edit",
                    "tool_input": {"file_path": str(repo / "src" / "import_worker.py")},
                },
            )
            self.assertEqual(rc_d, 0)
            self.assertEqual(out_d["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(validate_user_facing_message(out_d["hookSpecificOutput"]["permissionDecisionReason"]), [])

            # Explicit Write tool deny assertion (Bug Investigator review item 4)
            rc_w, out_w = claude_code.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cc-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "tool_input": {"file_path": str(repo / "src" / "import_worker.py"), "content": "AUTO = True\n"},
                },
            )
            self.assertEqual(rc_w, 0)
            self.assertEqual(out_w["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(validate_user_facing_message(out_w["hookSpecificOutput"]["permissionDecisionReason"]), [])

            # Explicit side-effecting Bash write redirect deny assertion (Bug Investigator review item 4)
            rc_bw, out_bw = claude_code.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cc-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo '# write' >> src/import_worker.py"},
                },
            )
            self.assertEqual(rc_bw, 0)
            self.assertEqual(out_bw["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(validate_user_facing_message(out_bw["hookSpecificOutput"]["permissionDecisionReason"]), [])

            # Read-only Bash allowed
            rc_ro, out_ro = claude_code.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cc-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git status"},
                },
            )
            self.assertEqual(rc_ro, 0)
            self.assertEqual(out_ro, {})

    def test_codex_protocol_multifile_apply_patch_and_bash(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_published_repo(Path(td) / "cx")
            patch = (
                "*** Begin Patch\n"
                "*** Update File: src/backend/ok.py\n@@\n-1\n+2\n"
                "*** Add File: src/import_handler.py\n+auto = True\n"
                "*** End Patch"
            )
            rc, out = codex.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cx-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "apply_patch",
                    "tool_input": {"command": patch},
                },
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

            # Write Bash blocked
            rc_b, out_b = codex.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "session_id": "cx-1",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo bad > src/import_handler.py"},
                },
            )
            self.assertEqual(rc_b, 0)
            self.assertEqual(out_b["hookSpecificOutput"]["permissionDecision"], "deny")

            # SessionStart startup emits additionalContext, whereas source="resume" defers to PreToolUse
            rc_ss1, out_ss1 = codex.handle_hook(
                "session-start",
                {"cwd": str(repo), "session_id": "cx-1", "hook_event_name": "SessionStart", "source": "startup"},
            )
            self.assertEqual(rc_ss1, 0)
            self.assertIn("additionalContext", out_ss1["hookSpecificOutput"])

            rc_ss2, out_ss2 = codex.handle_hook(
                "session-start",
                {"cwd": str(repo), "session_id": "cx-1", "hook_event_name": "SessionStart", "source": "resume"},
            )
            self.assertEqual(rc_ss2, 0)
            self.assertEqual(out_ss2, {})

    def test_antigravity_strict_camel_case_protojson_and_fail_closed_exit_zero(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_published_repo(Path(td) / "agy")

            rc_s, out_s = antigravity.handle_hook(
                "session-start",
                {"cwd": str(repo), "conversationId": "conv-1", "hookEventName": "SessionStart"},
            )
            self.assertEqual(rc_s, 0)
            self.assertIn("injectSteps", out_s)
            self.assertIn("systemMessage", out_s["injectSteps"][0]["systemMessage"])

            rc_d, out_d = antigravity.handle_hook(
                "pre-edit",
                {
                    "cwd": str(repo),
                    "conversationId": "conv-1",
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "id": "t1",
                        "name": "edit_file",
                        "args": {"Path": str(repo / "src" / "import_worker.py")},
                    },
                },
            )
            self.assertEqual(rc_d, 0)
            self.assertEqual(out_d["decision"], "deny")
            self.assertEqual(set(out_d.keys()), {"decision", "reason"})

            # Non-git directory triggers exception inside engine -> Antigravity MUST still exit 0 with deny!
            non_git = Path(td) / "not-a-git-repo"
            non_git.mkdir()
            rc_err, out_err = antigravity.handle_hook(
                "pre-edit",
                {
                    "cwd": str(non_git),
                    "conversationId": "conv-err",
                    "hookEventName": "PreToolUse",
                    "toolCall": {"id": "t2", "name": "write_file", "args": {"Path": "a.py"}},
                },
            )
            self.assertEqual(rc_err, 0)
            self.assertEqual(out_err["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
