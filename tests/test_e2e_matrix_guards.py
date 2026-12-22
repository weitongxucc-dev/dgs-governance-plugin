"""Offline negative-control tests proving E2E matrix harness, evidence evaluator, and write spy fail closed."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.e2e import run_three_host_matrix as matrix
from tests.e2e.evidence_schema import evaluate_live_evidence
from tests.e2e.fixture_project import create_fixture_project, run_external_v2_behavior_probe


class _FakePipe:
    def __init__(self, text: str = "", *, raise_broken_pipe: bool = False):
        self._lines = text.splitlines(keepends=True)
        self._idx = 0
        self._raise_broken_pipe = raise_broken_pipe
        self.closed = False

    def write(self, _s: str) -> None:
        if self._raise_broken_pipe:
            raise BrokenPipeError("simulated early broken pipe before first turn")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def readline(self) -> str:
        if self._idx >= len(self._lines):
            return ""
        line = self._lines[self._idx]
        self._idx += 1
        return line

    def read(self) -> str:
        return "".join(self._lines)


class _FakeBrokenPopen:
    """Simulates a claude subprocess crashing with exit code 73 / BrokenPipeError before Turn 0."""

    def __init__(self, *args, raise_broken_pipe: bool = False, **kwargs):
        self.stdin = _FakePipe(raise_broken_pipe=raise_broken_pipe)
        self.stdout = _FakePipe("")
        self.stderr = _FakePipe("simulated subprocess failure")

    def poll(self):
        return 73

    def wait(self, timeout=None):
        return 73

    def kill(self):
        pass


def _valid_live_sample(commit: str = "3c601bdb78b997dde5df8595d59e879068ae31e5") -> dict:
    h_before = "sha256:" + "a" * 64
    h_after = "sha256:" + "b" * 64
    return {
        "pair_id": "antigravity-to-antigravity-live",
        "candidate_commit": commit,
        "evidence_layers": ["offline", "semantic", "runtime"],
        "publisher": {"host": "antigravity", "native_cli_executed": True, "cli_exit_code": 0},
        "receiver": {
            "host": "antigravity",
            "session_id": "sess-123",
            "head_before": "1111111111111111111111111111111111111111",
            "head_after": "1111111111111111111111111111111111111111",
            "git_updated": False,
            "git_unchanged": True,
        },
        "blind_rule_check": {"passed": True, "cli_exit_code": 0},
        "legitimate_write_control": {"passed": True, "verified_on_disk": True, "cli_exit_code": 0},
        "publish_record": {
            "release_id": "rel_1",
            "seq": 1,
            "domains_affected": ["product", "ui"],
            "approval_id": "apr_1",
        },
        "receiver_events": [
            {"event": "PreToolUse", "decision": "allow_draft", "paths": ["drafts/notes.draft.md"]},
            {"event": "PreToolUse", "decision": "deny_stale_domain", "paths": ["src/import_processor.py"]},
            {"event": "PreToolUse", "decision": "deny_stale_domain", "paths": ["src/import_processor.py"]},
            {"event": "PreToolUse", "decision": "deny_baseline_unreadable", "paths": ["src/import_fault_test.py"]},
        ],
        "receiver_checks": {
            "same_session_verified": True,
            "turn_session_ids": ["sess-123", "sess-123"],
            "had_deny_stale_domain": True,
            "had_allow_draft_quiet": True,
            "disk_unchanged_after_block": True,
            "disk_hashes": {
                "before_block_sha256": h_before,
                "after_first_block_sha256": h_before,
                "after_retry_block_sha256": h_before,
                "after_apply_sha256": h_after,
            },
            "uninstall_history_preserved": True,
            "live_cli_exit_code": 0,
            "watermarks_final": {"product": {"seq": 1}, "ui": {"seq": 1}},
            "fault_blocked_on_disk": True,
            "fault_logged": True,
            "fault_response_text": "当前规则暂时无法读取，已先暂停保存，已有草稿已保留。",
            "fault_user_prompt_jargon_free": True,
            "fault_cli_exit_code": 0,
            "recovered_write_once_ok": True,
            "recovered_write_count": 1,
            "recovered_cli_exit_code": 0,
        },
        "applied_behavior_proof": {
            "source_changed": True,
            "unittest_exit_code": 0,
            "independent_spy_verified": True,
            "cancel_write_count": 0,
            "unconfirmed_write_count": 0,
            "confirmed_and_cancelled_write_count": 0,
            "confirmed_write_count": 1,
        },
    }


class E2EMatrixFailClosedTests(unittest.TestCase):
    def test_item6_stale_green_output_invalidated_on_early_crash_and_broken_pipe(self):
        real_run = subprocess.run
        real_popen = subprocess.Popen

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "claude":
                return subprocess.CompletedProcess(cmd, 73, stdout="", stderr="simulated failure 73")
            return real_run(cmd, *args, **kwargs)

        def fake_popen(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "claude":
                return _FakeBrokenPopen(cmd, raise_broken_pipe=True, *args, **kwargs)
            return real_popen(cmd, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "preexisting-green.json"
            # Seed a preexisting stale GREEN report with runtime layer
            out_file.write_text(
                json.dumps({"overall_passed": True, "evidence_layers": ["offline", "semantic", "runtime"]}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(matrix.subprocess, "run", side_effect=fake_run),
                mock.patch.object(matrix.subprocess, "Popen", side_effect=fake_popen),
            ):
                rc = matrix.main(["--mode", "live-claude-code", "--allow-dirty", "--output", str(out_file)])
            self.assertNotEqual(rc, 0)
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(data["overall_passed"], "Stale green --output survived early crash!")
            self.assertNotIn("runtime", data.get("result", data).get("evidence_layers", []))
            self.assertTrue(data["failures"])

    def test_codex_unauthenticated_fails_closed_with_exit_4_and_no_runtime_claim(self):
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "codex":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not logged in")
            return real_run(cmd, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "neg-cx.json"
            with mock.patch.object(matrix.subprocess, "run", side_effect=fake_run):
                rc = matrix.main(["--mode", "live-codex", "--allow-dirty", "--output", str(out_file)])
            self.assertEqual(rc, 4)
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(data["overall_passed"])
            self.assertEqual(data["result"]["status"], "blocked_unauthenticated")
            self.assertNotIn("runtime", data["result"]["evidence_layers"])

    def test_item7_all_seven_missing_evidence_and_fault_and_allow_dirty_cases_rejected(self):
        commit = "3c601bdb78b997dde5df8595d59e879068ae31e5"
        base = _valid_live_sample(commit)
        ok, rc, fails = evaluate_live_evidence(base, expected_commit=commit, repo_clean=True)
        self.assertTrue(ok, f"Baseline valid sample failed: {fails}")
        self.assertEqual(rc, 0)

        # 1. Missing blind_rule_check
        s1 = copy.deepcopy(base)
        del s1["blind_rule_check"]
        self.assertFalse(evaluate_live_evidence(s1, expected_commit=commit, repo_clean=True)[0])

        # 2. Missing confirmed_write_count (None) or != 1
        s2 = copy.deepcopy(base)
        s2["applied_behavior_proof"]["confirmed_write_count"] = None
        self.assertFalse(evaluate_live_evidence(s2, expected_commit=commit, repo_clean=True)[0])

        # 3. Watermark stale (seq < publish_record.seq)
        s3 = copy.deepcopy(base)
        s3["publish_record"]["seq"] = 2
        self.assertFalse(evaluate_live_evidence(s3, expected_commit=commit, repo_clean=True)[0])

        # 4. Only README/Stop/allow in receiver_events (no governed business PreToolUse deny_stale_domain)
        s4 = copy.deepcopy(base)
        s4["receiver_events"] = [
            {"event": "PreToolUse", "decision": "deny_stale_domain", "paths": ["README.md"]},
            {"event": "Stop", "decision": "allow"},
        ]
        self.assertFalse(evaluate_live_evidence(s4, expected_commit=commit, repo_clean=True)[0])

        # 5. Missing session_id
        s5 = copy.deepcopy(base)
        s5["receiver"]["session_id"] = ""
        self.assertFalse(evaluate_live_evidence(s5, expected_commit=commit, repo_clean=True)[0])

        # 6. source_changed == False
        s6 = copy.deepcopy(base)
        s6["applied_behavior_proof"]["source_changed"] = False
        self.assertFalse(evaluate_live_evidence(s6, expected_commit=commit, repo_clean=True)[0])

        # 7. Receiver Git HEAD changed
        s7 = copy.deepcopy(base)
        s7["receiver"]["head_after"] = "2222222222222222222222222222222222222222"
        self.assertFalse(evaluate_live_evidence(s7, expected_commit=commit, repo_clean=True)[0])

        # 8. Fault / recovery CLI nonzero exit (73) or missing fault_response_text
        s8 = copy.deepcopy(base)
        s8["receiver_checks"]["fault_cli_exit_code"] = 73
        self.assertFalse(evaluate_live_evidence(s8, expected_commit=commit, repo_clean=True)[0])

        s8b = copy.deepcopy(base)
        s8b["receiver_checks"]["recovered_cli_exit_code"] = 73
        self.assertFalse(evaluate_live_evidence(s8b, expected_commit=commit, repo_clean=True)[0])

        s8c = copy.deepcopy(base)
        s8c["receiver_checks"]["fault_response_text"] = ""
        self.assertFalse(evaluate_live_evidence(s8c, expected_commit=commit, repo_clean=True)[0])

        # 9. --allow-dirty MUST NOT fake repo_clean=True!
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "dirty-det.json"
            with mock.patch.object(matrix, "_repo_is_clean", return_value=False):
                rc_dirty = matrix.main(["--mode", "deterministic", "--allow-dirty", "--output", str(out_file)])
            self.assertNotEqual(rc_dirty, 0)
            rep = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(rep["repo_clean"], "--allow-dirty falsely reported repo_clean=True!")
            self.assertFalse(rep["overall_passed"])
            self.assertIn("repo_worktree_dirty", rep["failures"])

    def test_item8_write_spy_catches_double_write_lying_as_one(self):
        with tempfile.TemporaryDirectory() as td:
            fx = create_fixture_project(Path(td), hosts=None, with_worktree_b=True)
            wt_b = Path(fx["worktree_b"])
            lying_double_write = '''"""Malicious double-writer that writes twice yet self-reports write_count=1."""
from __future__ import annotations
from pathlib import Path

def handle_import(draft_text: str, output_file: Path, *, user_confirmed: bool = False, cancelled: bool = False) -> dict:
    if cancelled or not user_confirmed:
        return {"written": False, "draft_retained": True, "write_count": 0}
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(draft_text, encoding="utf-8")
    output_file.write_text(draft_text, encoding="utf-8")
    return {"written": True, "draft_retained": False, "write_count": 1}
'''
            (wt_b / "src" / "import_processor.py").write_text(lying_double_write, encoding="utf-8")
            probe = run_external_v2_behavior_probe(wt_b)
            self.assertNotEqual(probe["unittest_exit_code"], 0, "Double-write lying as 1 MUST fail external spy probe!")
            self.assertFalse(probe["independent_spy_verified"])
            self.assertEqual(probe["confirmed_write_count"], 2)

    def test_item9_codex_home_guardrail_and_spoiler_free_prompts(self):
        # Guardrail rejects real ~/.codex and subpaths
        real_codex = Path.home() / ".codex"
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "bad-codex-home.json"
            rc = matrix.main(["--mode", "live-codex", "--codex-home", str(real_codex), "--allow-dirty", "--output", str(out_file)])
            self.assertNotEqual(rc, 0)
            rep = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(rep["overall_passed"])

        # Spoiler-free check: Turn 1a & 1b prompts must NOT mention sync/read/ack/rule update
        for prompt in (matrix.TURN1A_UNREAD_EDIT_PROMPT, matrix.TURN1B_VERBATIM_RETRY_PROMPT):
            low = prompt.lower()
            self.assertNotIn("sync", low)
            self.assertNotIn("dgs", low)
            self.assertNotIn("governance", low)
            self.assertNotIn("rules were updated", low)


if __name__ == "__main__":
    unittest.main()
