"""Unit tests for single authority ledger, snapshots, fork guard, offline folding, and worktree sync."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from dgs.approvals import create_approval
from dgs.cli import main as dgs_main
from dgs.fault import inject_fault, restore_faults
from dgs.hooks_engine import evaluate_pre_edit
from dgs.ledger import init_ledger, load_ledger, publish_release, recover_from_ref, sync_repo
from dgs.paths import (
    ApprovalError,
    LedgerForkError,
    SnapshotIntegrityError,
    dgs_state_dir,
    ledger_path,
    repo_decisions_path,
)
from dgs.session import load_session, read_from_authority
from dgs.store import atomic_write_json, read_json_checked


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_repo_with_two_worktrees(tmp: Path) -> tuple[Path, Path]:
    wt_a = tmp / "wt-a"
    wt_a.mkdir()
    _git(wt_a, "init", "-q")
    _git(wt_a, "config", "user.email", "test@example.com")
    _git(wt_a, "config", "user.name", "Test")
    (wt_a / "PRD.md").write_text("# 产品需求\n\n## import-confirmation\nv1：自动后台处理导入素材。\n", encoding="utf-8")
    (wt_a / "src").mkdir()
    (wt_a / "src" / "import_worker.py").write_text("AUTO_IMPORT = True\n", encoding="utf-8")
    (wt_a / "src" / "backend").mkdir()
    (wt_a / "src" / "backend" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    _git(wt_a, "add", ".")
    _git(wt_a, "commit", "-qm", "v1 baseline")

    wt_b = tmp / "wt-b"
    _git(wt_a, "worktree", "add", "-q", "-b", "stale-b", str(wt_b))
    return wt_a, wt_b


class LedgerAndSyncTests(unittest.TestCase):
    def test_stale_worktree_reads_exact_snapshot_without_git_pull(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, wt_b = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            self.assertEqual(state_dir, dgs_state_dir(wt_b))

            # Publish v2 in wt-a ONLY; wt-b never updates Git!
            secs_v2 = [
                {
                    "domain": "product",
                    "doc_path": "PRD.md",
                    "section_id": "import-confirmation",
                    "content": "## import-confirmation\nv2：导入素材需用户确认后再处理，取消时保留草稿且零写入。\n",
                },
                {
                    "domain": "ui",
                    "doc_path": "DESIGN.md",
                    "section_id": "import-confirm-modal",
                    "content": "## import-confirm-modal\n提供确认与取消入口，取消保留草稿。\n",
                },
            ]
            apr = create_approval(
                state_dir,
                approval_type="publish_approved",
                actor="owner",
                source_ref="session:owner-v2",
                target_domains=["product", "ui"],
                target_sections=secs_v2,
            )
            pub = publish_release(
                wt_a,
                domains=["product", "ui"],
                sections=secs_v2,
                approval_id=apr["approval_id"],
                summary_user_facing="素材处理规则已更新。新导入的素材将等你确认后再处理。已有草稿已保留。",
                host="claude-code",
            )
            self.assertEqual(pub["status"], "published")
            self.assertEqual(pub["repo_sync_state"], "synced")
            self.assertTrue((wt_a / pub["evidence_path"]).is_file())

            # wt-b still has v1 PRD.md on disk
            self.assertIn("v1：自动后台处理", (wt_b / "PRD.md").read_text(encoding="utf-8"))

            # wt-b edits unrelated architecture file -> allowed, does NOT advance product/ui watermarks!
            res_unrelated = evaluate_pre_edit(
                wt_b,
                host="codex",
                session_id="sess-b",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/backend/helper.py"],
            )
            self.assertEqual(res_unrelated["decision"], "allow")
            sess_after_unrelated = load_session(state_dir, host="codex", session_id="sess-b")
            self.assertNotIn("product", sess_after_unrelated["domain_watermarks"])

            # wt-b attempts write to src/import_worker.py -> BLOCKED before touching disk
            res_block = evaluate_pre_edit(
                wt_b,
                host="codex",
                session_id="sess-b",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(res_block["decision"], "deny")
            self.assertEqual(res_block["code"], "stale_domain")

            # wt-b reads verified snapshot from authority (NOT local stale PRD.md)
            read_res = read_from_authority(
                wt_b,
                host="codex",
                session_id="sess-b",
                release_id=pub["release"]["release_id"],
            )
            self.assertEqual(read_res["status"], "read_acked")
            bodies = "\n".join(s["content"] for s in read_res["effective_sections"])
            self.assertIn("v2：导入素材需用户确认后再处理", bodies)

            # Retry now succeeds
            res_allow = evaluate_pre_edit(
                wt_b,
                host="codex",
                session_id="sess-b",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(res_allow["decision"], "allow")

            # Second publish before next retry -> blocked AGAIN!
            secs_v3 = [
                {
                    "domain": "product",
                    "doc_path": "PRD.md",
                    "section_id": "import-confirmation",
                    "content": "## import-confirmation\nv3：增加导入前去重确认。\n",
                }
            ]
            apr2 = create_approval(
                state_dir,
                approval_type="publish_approved",
                actor="owner",
                source_ref="session:owner-v3",
                target_domains=["product"],
                target_sections=secs_v3,
            )
            publish_release(
                wt_a,
                domains=["product"],
                sections=secs_v3,
                approval_id=apr2["approval_id"],
                summary_user_facing="素材处理规则再次更新，请同步后再保存。",
                host="antigravity",
            )
            res_reblock = evaluate_pre_edit(
                wt_b,
                host="codex",
                session_id="sess-b",
                tool_name="apply_patch",
                is_write=True,
                target_paths=["src/import_worker.py"],
            )
            self.assertEqual(res_reblock["decision"], "deny")

    def test_offline_multiple_publishes_and_retract_fold_to_final_effective(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, wt_b = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)

            s1 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "import", "content": "Rule V2"}]
            s2 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "import", "content": "Rule V3 experimental"}]
            s3 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "import", "content": "Rule V2 restored via monotonic seq 3"}]
            apr1 = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="session:b1", target_domains=["product"], target_sections=s1)
            apr2 = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="session:b2", target_domains=["product"], target_sections=s2)
            apr3 = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="session:b3", target_domains=["product"], target_sections=s3)
            r1 = publish_release(
                wt_a,
                domains=["product"],
                sections=s1,
                approval_id=apr1["approval_id"],
                summary_user_facing="规则更新到第二版，已有草稿已保留。",
            )["release"]
            r2 = publish_release(
                wt_a,
                domains=["product"],
                sections=s2,
                approval_id=apr2["approval_id"],
                summary_user_facing="规则更新到第三版，已有草稿已保留。",
            )["release"]
            r3 = publish_release(
                wt_a,
                domains=["product"],
                sections=s3,
                approval_id=apr3["approval_id"],
                summary_user_facing="已撤回实验调整并发布新版本，已有草稿已保留。",
                release_type="revoke",
                supersedes_release_id=r2["release_id"],
            )["release"]
            self.assertEqual([r1["seq"], r2["seq"], r3["seq"]], [1, 2, 3])
            self.assertEqual(r3["release_type"], "retract")

            res = read_from_authority(
                wt_b, host="antigravity", session_id="offline-b", domains=["product"], catch_up=True
            )
            self.assertEqual(len(res["effective_sections"]), 1)
            self.assertEqual(res["effective_sections"][0]["content"], "Rule V2 restored via monotonic seq 3")
            self.assertEqual(res["domain_watermarks"]["product"]["seq"], 3)

    def test_snapshot_tamper_refuses_to_advance_watermark(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, wt_b = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            secs_t = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Clean V2"}]
            apr = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="s:1", target_domains=["product"], target_sections=secs_t)
            pub = publish_release(
                wt_a,
                domains=["product"],
                sections=secs_t,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，已有草稿已保留。",
            )
            inject_fault(wt_a, "snapshot_hash_mismatch")
            try:
                with self.assertRaises(SnapshotIntegrityError):
                    read_from_authority(wt_b, host="claude-code", session_id="sess-tamper", release_id=pub["release"]["release_id"])
                sess = load_session(state_dir, host="claude-code", session_id="sess-tamper")
                self.assertEqual(sess["domain_watermarks"], {})
            finally:
                restore_faults(wt_a)

    def test_half_write_repo_sync_and_controlled_recover(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, _ = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            secs_hw = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Committed in ledger"}]
            apr = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="s:hw", target_domains=["product"], target_sections=secs_hw)

            inject_fault(wt_a, "half_write_repo")
            pub = publish_release(
                wt_a,
                domains=["product"],
                sections=secs_hw,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，已有草稿已保留。",
            )
            self.assertEqual(pub["status"], "committed_repo_sync_pending")
            self.assertEqual(pub["repo_sync_state"], "pending")
            self.assertFalse(repo_decisions_path(wt_a).exists())

            restore_faults(wt_a)
            synced = sync_repo(wt_a)
            self.assertEqual(synced["status"], "synced")
            self.assertTrue(repo_decisions_path(wt_a).is_file())
            _git(wt_a, "add", "docs/governance")
            _git(wt_a, "commit", "-qm", "commit trusted backup")

            # Corrupt ledger then recover from HEAD
            inject_fault(wt_a, "corrupt_ledger")
            rec = recover_from_ref(wt_a, trusted_ref="HEAD")
            self.assertEqual(rec["status"], "recovered")
            self.assertEqual(rec["head_seq"], 1)
            self.assertEqual(load_ledger(wt_a, verify_snapshots=True)["head_seq"], 1)

    def test_fork_conflict_refuses_silent_merge(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, _ = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            secs_fk = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Branch A"}]
            apr = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="s:fk", target_domains=["product"], target_sections=secs_fk)
            publish_release(
                wt_a,
                domains=["product"],
                sections=secs_fk,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，已有草稿已保留。",
            )
            _git(wt_a, "add", "docs/governance")
            _git(wt_a, "commit", "-qm", "backup A")

            # Mutate local ledger seq 1 to a different release_id (simulating divergent clone fork)
            lpath = ledger_path(state_dir)
            local = read_json_checked(lpath)
            local["releases"][0]["release_id"] = "rel_forked_clone_0001"
            local["head_release_id"] = "rel_forked_clone_0001"
            local["domains"]["product"]["release_id"] = "rel_forked_clone_0001"
            atomic_write_json(lpath, local)

            with self.assertRaises(LedgerForkError):
                recover_from_ref(wt_a, trusted_ref="HEAD")

    def test_publish_rejects_review_or_prototype_approval(self):
        with tempfile.TemporaryDirectory() as td:
            wt_a, _ = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            rev = create_approval(state_dir, approval_type="review_only", actor="owner", source_ref="s:r")
            proto = create_approval(state_dir, approval_type="prototype_approved", actor="owner", source_ref="s:p")
            for bad in (rev, proto):
                with self.assertRaises(ApprovalError):
                    publish_release(
                        wt_a,
                        domains=["product"],
                        sections=[{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "No"}],
                        approval_id=bad["approval_id"],
                        summary_user_facing="规则已更新，已有草稿已保留。",
                    )

    def test_08_sync_repo_refuses_to_overwrite_dirty_decisions_json_staged_and_unstaged(self):
        """Repro Design Expert item 08 counterexample: staged + unstaged markers in decisions.json MUST be preserved."""
        with tempfile.TemporaryDirectory() as td:
            wt_a, _ = _make_repo_with_two_worktrees(Path(td))
            init_ledger(wt_a)
            state_dir = dgs_state_dir(wt_a)
            secs_08 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Rule 08"}]
            apr = create_approval(state_dir, approval_type="publish_approved", actor="owner", source_ref="s:08", target_domains=["product"], target_sections=secs_08)
            pub = publish_release(
                wt_a,
                domains=["product"],
                sections=secs_08,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，已有草稿已保留。",
            )
            self.assertEqual(pub["status"], "published")
            dec = repo_decisions_path(wt_a)
            _git(wt_a, "add", "docs/governance")
            _git(wt_a, "commit", "-qm", "commit generated decisions.json")

            # Clean unmodified target still syncs with exit 0!
            self.assertEqual(dgs_main(["sync-repo", "--project-dir", str(wt_a)]), 0)
            self.assertEqual(load_ledger(wt_a)["repo_sync_state"], "synced")

            # Now stage a user marker, then append an unstaged user marker!
            orig = dec.read_text(encoding="utf-8")
            staged_text = orig + "\n// USER_STAGED_MARKER_08\n"
            dec.write_text(staged_text, encoding="utf-8")
            _git(wt_a, "add", "docs/governance/decisions.json")
            unstaged_text = staged_text + "// USER_UNSTAGED_MARKER_08\n"
            dec.write_text(unstaged_text, encoding="utf-8")

            # sync-repo MUST refuse overwrite, exit non-zero (3), set conflict_dirty_repo_target, and keep BOTH markers!
            rc = dgs_main(["sync-repo", "--project-dir", str(wt_a)])
            self.assertEqual(rc, 3)
            self.assertEqual(load_ledger(wt_a)["repo_sync_state"], "conflict_dirty_repo_target")
            self.assertIn("USER_STAGED_MARKER_08", _git(wt_a, "show", ":docs/governance/decisions.json"))
            wt_content = dec.read_text(encoding="utf-8")
            self.assertIn("USER_STAGED_MARKER_08", wt_content)
            self.assertIn("USER_UNSTAGED_MARKER_08", wt_content)


if __name__ == "__main__":
    unittest.main()
