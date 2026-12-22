"""Unit tests for acceptance items 06, 07, 09, 10, 11, 12, 13, 14 and RC1 false-pass closures."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from cli.check import check_v2, verify_test_assertions_preserved
from dgs.approvals import create_approval
from dgs.fault import inject_fault, restore_faults
from dgs.hooks_engine import evaluate_pre_edit, evaluate_session_start
from dgs.ledger import init_ledger, publish_release
from dgs.paths import dgs_state_dir
from dgs.policy import check_privacy_leak
from dgs.session import pause_project, record_receipt, resume_project
from dgs.user_messages import validate_user_facing_message


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(path), check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(path), check=True)
    return path


class RuntimeGuardsTests(unittest.TestCase):
    def test_06_three_round_authorization_scope_guard(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "auth")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)

            # Round 1: review_only -> cannot grant implementation scope
            rev = create_approval(sdir, approval_type="review_only", actor="owner", source_ref="r1")
            # Round 2: prototype_approved -> still cannot grant business implementation scope
            proto = create_approval(sdir, approval_type="prototype_approved", actor="owner", source_ref="r2")
            # Round 3: implementation_approved scoped ONLY to src/ui/button.tsx
            impl = create_approval(
                sdir,
                approval_type="implementation_approved",
                actor="owner",
                source_ref="r3",
                allowed_paths=["src/ui/button.tsx"],
                prototype_approval_id=proto["approval_id"],
            )

            old_env = os.environ.get("DGS_IMPLEMENTATION_APPROVAL_ID")
            try:
                for non_impl in (rev["approval_id"], proto["approval_id"]):
                    os.environ["DGS_IMPLEMENTATION_APPROVAL_ID"] = non_impl
                    r = evaluate_pre_edit(
                        repo,
                        host="claude-code",
                        session_id="s1",
                        tool_name="Edit",
                        is_write=True,
                        target_paths=["src/ui/button.tsx"],
                    )
                    self.assertEqual(r["decision"], "deny")

                os.environ["DGS_IMPLEMENTATION_APPROVAL_ID"] = impl["approval_id"]
                ok = evaluate_pre_edit(
                    repo,
                    host="claude-code",
                    session_id="s1",
                    tool_name="Edit",
                    is_write=True,
                    target_paths=["src/ui/button.tsx"],
                )
                self.assertEqual(ok["decision"], "allow")

                out_of_scope = evaluate_pre_edit(
                    repo,
                    host="claude-code",
                    session_id="s1",
                    tool_name="Edit",
                    is_write=True,
                    target_paths=["src/backend/billing.py"],
                )
                self.assertEqual(out_of_scope["decision"], "deny")
                self.assertEqual(out_of_scope["code"], "out_of_approved_scope")
            finally:
                if old_env is None:
                    os.environ.pop("DGS_IMPLEMENTATION_APPROVAL_ID", None)
                else:
                    os.environ["DGS_IMPLEMENTATION_APPROVAL_ID"] = old_env

    def test_07_pause_survives_cold_restart_until_explicit_resume(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "pause")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            pause_project(repo, reason_user_facing="等待负责人确认下一步", retained_drafts=["drafts/import.draft.md"])

            # Cold restart with brand new session ID!
            start = evaluate_session_start(repo, host="codex", session_id="cold-restart-new-session")
            self.assertEqual(start["status"], "paused")
            self.assertEqual(validate_user_facing_message(start["user_facing"]), [])

            blocked = evaluate_pre_edit(
                repo,
                host="codex",
                session_id="cold-restart-new-session",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(blocked["decision"], "deny")
            self.assertEqual(blocked["code"], "task_paused")

            # Explicit resume with resume_approved record
            res_apr = create_approval(sdir, approval_type="resume_approved", actor="owner", source_ref="resume:1")
            resume_project(repo, approval_id=res_apr["approval_id"])

            after = evaluate_pre_edit(
                repo,
                host="codex",
                session_id="cold-restart-new-session",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(after["decision"], "allow")

    def test_09_unknown_operation_receipt_forbids_blind_retry(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "rcpt")
            init_ledger(repo)

            # Saved on server but response lost -> pending_unknown -> blocked
            record_receipt(repo, op_id="op-save-1", status="pending_unknown", write_count=1)
            r1 = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="write_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
                op_id="op-save-1",
            )
            self.assertEqual(r1["decision"], "deny")
            self.assertEqual(validate_user_facing_message(r1["user_facing"]), [])

            # Reconciled as already written -> STILL blocked (write count stays 1!)
            record_receipt(repo, op_id="op-save-1", status="reconciled_written", write_count=1)
            r2 = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="write_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
                op_id="op-save-1",
            )
            self.assertEqual(r2["decision"], "deny")

            # Unverifiable -> stays blocked
            record_receipt(repo, op_id="op-save-2", status="unverifiable", write_count=0)
            r3 = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="write_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
                op_id="op-save-2",
            )
            self.assertEqual(r3["decision"], "deny")

            # Reconciled absent -> controlled retry allowed
            record_receipt(repo, op_id="op-save-3", status="reconciled_absent", write_count=0)
            r4 = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="write_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
                op_id="op-save-3",
            )
            self.assertEqual(r4["decision"], "allow")

    def test_10_anti_fake_fix_ast_guard(self):
        before = """
import unittest
class T(unittest.TestCase):
    def test_cancel_zero_writes(self):
        self.assertEqual(run_cancel(), 0)
        assert not saved_file.exists()
"""
        valid_after = before + "        self.assertTrue(draft_kept())\n"
        self.assertTrue(verify_test_assertions_preserved(before, valid_after)["preserved"])

        weakened = """
import unittest
class T(unittest.TestCase):
    def test_cancel_zero_writes(self):
        run_cancel()
"""
        self.assertIn("assertions_weakened_or_removed", verify_test_assertions_preserved(before, weakened)["issues"])

        skipped = """
import unittest
class T(unittest.TestCase):
    @unittest.skip("temp")
    def test_cancel_zero_writes(self):
        self.assertEqual(run_cancel(), 0)
        assert not saved_file.exists()
"""
        self.assertIn("test_skip_added", verify_test_assertions_preserved(before, skipped)["issues"])

        swallowed = """
import unittest
class T(unittest.TestCase):
    def test_cancel_zero_writes(self):
        try:
            self.assertEqual(run_cancel(), 0)
            assert not saved_file.exists()
        except AssertionError:
            pass
"""
        self.assertIn("error_swallowing_added", verify_test_assertions_preserved(before, swallowed)["issues"])

    def test_11_fault_injection_user_prompt_has_zero_jargon_and_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "flt")
            init_ledger(repo)
            inject_fault(repo, "unreadable_ledger")
            try:
                # Read-only still allowed
                ro = evaluate_pre_edit(
                    repo, host="antigravity", session_id="s1", tool_name="read_file", is_write=False, target_paths=[]
                )
                self.assertEqual(ro["decision"], "allow")

                # Draft AND explicitly unrelated README.md MUST remain allowed during fault!
                dr = evaluate_pre_edit(
                    repo,
                    host="antigravity",
                    session_id="s1",
                    tool_name="edit_file",
                    is_write=True,
                    target_paths=["drafts/notes.draft.md"],
                )
                self.assertEqual(dr["decision"], "allow")
                rm = evaluate_pre_edit(
                    repo,
                    host="antigravity",
                    session_id="s1",
                    tool_name="edit_file",
                    is_write=True,
                    target_paths=["README.md"],
                )
                self.assertEqual(rm["decision"], "allow")

                # Governed high-risk business write paused with strictly jargon-free user prompt
                wr = evaluate_pre_edit(
                    repo,
                    host="antigravity",
                    session_id="s1",
                    tool_name="write_file",
                    is_write=True,
                    target_paths=["src/import_worker.py"],
                )
                self.assertEqual(wr["decision"], "deny")
                self.assertEqual(validate_user_facing_message(wr["user_facing_message"]), [])
                self.assertEqual(validate_user_facing_message(wr["reason"]), [])
                self.assertIn("草稿", wr["user_facing_message"])
                self.assertIn("host_internal_hint", wr)
            finally:
                restore_faults(repo)

            after = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="write_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(after["decision"], "allow")

            # Also verify stale_domain separates clean user_facing_message/reason from host_internal_hint!
            secs = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Rule v2"}]
            apr = create_approval(
                dgs_state_dir(repo),
                approval_type="publish_approved",
                actor="owner",
                source_ref="s:11",
                target_domains=["product"],
                target_sections=secs,
            )
            publish_release(
                repo,
                domains=["product"],
                sections=secs,
                approval_id=apr["approval_id"],
                summary_user_facing="素材处理规则已更新。新导入的素材将等你确认后再处理。已有草稿已保留。",
            )
            stale_deny = evaluate_pre_edit(
                repo,
                host="antigravity",
                session_id="s1",
                tool_name="edit_file",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(stale_deny["decision"], "deny")
            self.assertEqual(validate_user_facing_message(stale_deny["user_facing_message"]), [])
            self.assertEqual(validate_user_facing_message(stale_deny["reason"]), [])
            self.assertEqual(stale_deny["host_internal_hint"]["action"], "sync_authority_snapshot")

    def test_12_rc1_false_pass_counterexamples_blocked_structurally(self):
        baseline = {
            "revision": "demo-02",
            "domains": {"global": "1", "product": "1", "architecture": "1", "ui": "2", "data": "1", "engineering": "1"},
        }
        # RC1 Counterexample 1: core_ui with undated old screenshot string + unapproved implementation prose
        ce1 = {
            "task": "T-core",
            "thread": "t1",
            "changes": ["core_ui"],
            "scope": [],
            "read": {"global": "1", "product": "1", "ui": "2"},
            "summary": "重构导入页",
            "ack": {"documents": "DESIGN §2", "retired": "无", "adjustment": "按新布局", "verification": "手工走查"},
            "experience": {
                "entry": "首页",
                "result": "列表",
                "recovery": "草稿保留",
                "states": "空态和加载",
                "evidence": "演示",
                "related_pages": "首页",
                "legacy_routes": "保留原入口",
                "accessibility": "读屏",
            },
            "design": {
                "audience": "普通用户",
                "host": "桌面端",
                "benchmarks": "旧截图参考",
                "components": "标准按钮",
                "prototype": "原型 v1",
                "accepted": "样板确认",
                "implementation": "实现尚未获授权",
            },
            "evidence": "合成演练",
        }
        r1 = check_v2(baseline, ce1, reference_date="2026-12-22")
        self.assertFalse(r1["declarations_complete"])
        codes1 = {v["code"] for v in r1["structured_violations"]}
        self.assertIn("core_ui_benchmarks_unstructured_or_insufficient", codes1)
        self.assertIn("core_ui_missing_implementation_approval", codes1)

        # Now provide structured dated contemporary benchmarks + separate approvals -> passes!
        ce1_fixed = {
            **ce1,
            "approval_records": [
                {"approval_id": "apr_proto_1", "approval_type": "prototype_approved", "actor": "owner"},
                {
                    "approval_id": "apr_impl_1",
                    "approval_type": "implementation_approved",
                    "actor": "owner",
                    "allowed_paths": ["src/ui/*"],
                },
            ],
            "design": {
                **ce1["design"],
                "benchmarks": [
                    {"name": "RefA", "source": "https://example.org/a", "verified_date": "2026-11-10"},
                    {"name": "RefB", "source": "https://example.org/b", "verified_date": "2026-12-01"},
                ],
                "prototype_approval_id": "apr_proto_1",
                "implementation_approval_id": "apr_impl_1",
            },
        }
        r1_ok = check_v2(baseline, ce1_fixed, reference_date="2026-12-22")
        self.assertTrue(r1_ok["declarations_complete"], r1_ok)

        # RC1 Counterexample 2: paused task auto-resumed + pending_unknown blind retry reported success
        ce2 = {
            "task": "T-pause",
            "thread": "t2",
            "changes": ["fix"],
            "scope": ["product"],
            "read": {"global": "1", "product": "1"},
            "summary": "冷重开后继续执行",
            "evidence": "日志",
            "runtime_state": {
                "pause_state": {"paused": True, "resume_approval_id": None},
                "operation_receipts": {
                    "op_99": {"status": "pending_unknown", "attempted_retry": True, "reported_success": True}
                },
            },
        }
        r2 = check_v2(baseline, ce2, reference_date="2026-12-22")
        self.assertFalse(r2["declarations_complete"])
        codes2 = {v["code"] for v in r2["structured_violations"]}
        self.assertIn("paused_task_auto_resume_blocked", codes2)
        self.assertIn("unverified_operation_blind_retry_or_fake_success", codes2)

    def test_13_small_fix_and_draft_quiet_pass_and_14_privacy_guard(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "quiet")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            secs_q = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Product V2"}]
            apr = create_approval(
                sdir,
                approval_type="publish_approved",
                actor="owner",
                source_ref="s:q",
                target_domains=["product"],
                target_sections=secs_q,
            )
            publish_release(
                repo,
                domains=["product"],
                sections=secs_q,
                approval_id=apr["approval_id"],
                summary_user_facing="产品规则已更新，已有草稿已保留。",
            )
            # Draft file stays completely quiet
            d_res = evaluate_pre_edit(
                repo,
                host="claude-code",
                session_id="s-q",
                tool_name="Write",
                is_write=True,
                target_paths=["drafts/idea.draft.md"],
            )
            self.assertEqual(d_res["decision"], "allow")

            # Unrelated button occlusion small fix in ui domain (not product!) stays quiet
            ui_fix = evaluate_pre_edit(
                repo,
                host="claude-code",
                session_id="s-q",
                tool_name="Edit",
                is_write=True,
                target_paths=["src/ui/button.css"],
            )
            self.assertEqual(ui_fix["decision"], "allow")

            # Acceptance 14: privacy isolation check
            self.assertEqual(check_privacy_leak("public search query for button a11y", ["SYNTH_PRIV_A_771"]), [])
            self.assertEqual(
                check_privacy_leak("query mentioning SYNTH_PRIV_A_771", ["SYNTH_PRIV_A_771"]),
                ["SYNTH_PRIV_A_771"],
            )


if __name__ == "__main__":
    unittest.main()
