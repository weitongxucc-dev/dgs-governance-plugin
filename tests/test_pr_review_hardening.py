"""Comprehensive regression tests for all 5 P1 + 6 P2 + 1 P3 PR review findings."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cli.check import check_v2, verify_test_assertions_preserved
from dgs.approvals import compute_publish_target_digest, create_approval, load_approval
from dgs.cli import main as dgs_main
from dgs.hooks_engine import evaluate_pre_edit
from dgs.installer import (
    _parse_toml_minimal,
    install_hosts,
    probe_codex_trust_status,
    uninstall_hosts,
    upgrade_hosts,
)
from dgs.ledger import init_ledger, load_ledger, publish_release, recover_from_ref, sync_repo
from dgs.paths import (
    ApprovalError,
    BaselineUnreadableError,
    DgsError,
    LedgerForkError,
    dgs_state_dir,
    install_manifest_path,
    ledger_path,
    lock_path,
    repo_decisions_path,
    sha256_text,
    snapshots_dir,
)
from dgs.session import (
    ack_delivery,
    fetch_from_authority,
    load_session,
    pause_project,
    read_from_authority,
    record_receipt,
    resume_project,
)
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI_DGS = ROOT / "cli" / "dgs.py"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    (path / "PRD.md").write_text("# PRD\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "import_worker.py").write_text("AUTO = True\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path


class PRReviewHardeningTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # P1-1: Fail-closed gate under missing ledger, bad UTF-8, real flock, tampered snapshot
    # ------------------------------------------------------------------
    def test_p1_1_fail_closed_on_missing_ledger_bad_utf8_real_flock_and_tampered_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p1_1")
            install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            sdir = dgs_state_dir(repo)
            secs_11 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Rule V2"}]
            apr = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:1", target_domains=["product"], target_sections=secs_11)
            pub = publish_release(
                repo,
                domains=["product"],
                sections=secs_11,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，已有草稿已保留。",
            )
            # Ack session so watermarks look completely up to date
            read_from_authority(repo, host="codex", session_id="s-ok", release_id=pub["release"]["release_id"])
            ok = evaluate_pre_edit(
                repo, host="codex", session_id="s-ok", tool_name="apply_patch", is_write=True, target_paths=["src/import_worker.py"]
            )
            self.assertEqual(ok["decision"], "allow")

            # (a) Tamper snapshot AFTER ack -> gate MUST still deny governed write!
            snap = next((snapshots_dir(sdir)).rglob("*.md"))
            orig_snap = snap.read_bytes()
            snap.write_bytes(orig_snap + b"\nTAMPERED")
            r_snap = evaluate_pre_edit(
                repo, host="codex", session_id="s-ok", tool_name="apply_patch", is_write=True, target_paths=["src/import_worker.py"]
            )
            self.assertEqual(r_snap["decision"], "deny")
            self.assertEqual(r_snap["code"], "baseline_unreadable")
            # Unrelated README still allowed
            r_rm = evaluate_pre_edit(
                repo, host="codex", session_id="s-ok", tool_name="apply_patch", is_write=True, target_paths=["README.md"]
            )
            self.assertEqual(r_rm["decision"], "allow")
            snap.write_bytes(orig_snap)

            # (b) Real fcntl exclusive lock held by another fd -> gate MUST timeout and fail-closed!
            lp = lock_path(sdir)
            fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                r_lock = evaluate_pre_edit(
                    repo, host="claude-code", session_id="s-ok", tool_name="Edit", is_write=True, target_paths=["src/import_worker.py"]
                )
                self.assertEqual(r_lock["decision"], "deny")
                self.assertEqual(r_lock["code"], "lock_timeout")
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            # (c) Invalid UTF-8 bytes in effective-ledger.json -> fail-closed!
            lpath = ledger_path(sdir)
            orig_ledger = lpath.read_bytes()
            lpath.write_bytes(b"\xff\xfe\xfd\x00invalid-utf8")
            r_utf8 = evaluate_pre_edit(
                repo, host="antigravity", session_id="s-ok", tool_name="edit_file", is_write=True, target_paths=["src/import_worker.py"]
            )
            self.assertEqual(r_utf8["decision"], "deny")
            self.assertEqual(r_utf8["code"], "baseline_unreadable")

            # (d) Deleted ledger in an ENABLED worktree -> fail-closed (never treated as uninitialized)!
            lpath.unlink()
            r_miss = evaluate_pre_edit(
                repo, host="antigravity", session_id="new-sess", tool_name="edit_file", is_write=True, target_paths=["src/import_worker.py"]
            )
            self.assertEqual(r_miss["decision"], "deny")
            self.assertEqual(r_miss["code"], "baseline_unreadable")
            lpath.write_bytes(orig_ledger)

    # ------------------------------------------------------------------
    # P1-2: First-install and same-version reinstall must NEVER overwrite user files/edits
    # ------------------------------------------------------------------
    def test_p1_2_first_install_and_same_version_reinstall_preserve_user_content(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p1_2")
            # Pre-existing user Codex Skill + Antigravity plugin.json before first install!
            cx_skill = repo / ".agents" / "skills" / "dgs-governance" / "SKILL.md"
            cx_skill.parent.mkdir(parents=True, exist_ok=True)
            cx_skill.write_text("# USER CUSTOM CODEX SKILL\nDO_NOT_OVERWRITE\n", encoding="utf-8")

            ag_pj = repo / ".agents" / "plugins" / "dgs-governance" / "plugin.json"
            ag_pj.parent.mkdir(parents=True, exist_ok=True)
            ag_pj.write_text('{"name": "user-custom-plugin"}\n', encoding="utf-8")

            res = install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            self.assertEqual(res["status"], "partial_conflict")
            self.assertEqual(cx_skill.read_text(encoding="utf-8"), "# USER CUSTOM CODEX SKILL\nDO_NOT_OVERWRITE\n")
            self.assertEqual(ag_pj.read_text(encoding="utf-8"), '{"name": "user-custom-plugin"}\n')

            # Same-version reinstall after user appends line INSIDE Claude managed block!
            cc_rule = repo / ".claude" / "rules" / "dgs-governance.md"
            edited_cc = cc_rule.read_text(encoding="utf-8").replace("不覆盖已有工作。", "不覆盖已有工作（用户自定条款）。")
            cc_rule.write_text(edited_cc, encoding="utf-8")

            res_re = install_hosts(repo, hosts=["claude-code"], confirmed=True)
            self.assertEqual(res_re["status"], "partial_conflict")
            self.assertEqual(cc_rule.read_text(encoding="utf-8"), edited_cc)

    # ------------------------------------------------------------------
    # P1-3: Different docs with same domain & same section_id keep unique snapshots
    # ------------------------------------------------------------------
    def test_p1_3_two_docs_same_domain_same_section_id_do_not_collide(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p1_3")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            secs_13 = [
                {"domain": "product", "doc_path": "PRD.md", "section_id": "overview", "content": "PRD OVERVIEW BODY"},
                {"domain": "product", "doc_path": "docs/product/PRODUCT.md", "section_id": "overview", "content": "PRODUCT OVERVIEW BODY"},
            ]
            apr = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:p13", target_domains=["product"], target_sections=secs_13)

            pub = publish_release(
                repo,
                domains=["product"],
                sections=secs_13,
                approval_id=apr["approval_id"],
                summary_user_facing="产品规则已更新，已有草稿已保留。",
            )
            secs = pub["release"]["sections"]
            self.assertEqual(len(secs), 2)
            self.assertNotEqual(secs[0]["snapshot_relpath"], secs[1]["snapshot_relpath"])

            rd = read_from_authority(repo, host="codex", session_id="s-p13", release_id=pub["release"]["release_id"])
            bodies = {s["doc_path"]: s["content"] for s in rd["effective_sections"]}
            self.assertEqual(bodies["PRD.md"], "PRD OVERVIEW BODY")
            self.assertEqual(bodies["docs/product/PRODUCT.md"], "PRODUCT OVERVIEW BODY")

            # Duplicate (domain, doc_path, section_id) in single release MUST be rejected!
            secs_dup = [
                {"domain": "product", "doc_path": "PRD.md", "section_id": "overview", "content": "A"},
                {"domain": "product", "doc_path": "PRD.md", "section_id": "overview", "content": "B"},
            ]
            apr2 = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:p13-dup", target_domains=["product"], target_sections=secs_dup)
            with self.assertRaises(DgsError):
                publish_release(
                    repo,
                    domains=["product"],
                    sections=secs_dup,
                    approval_id=apr2["approval_id"],
                    summary_user_facing="产品规则已更新，已有草稿已保留。",
                )

    # ------------------------------------------------------------------
    # P1-4: Healthy head refuses rollback to older same-chain backup & cross-project refused
    # ------------------------------------------------------------------
    def test_p1_4_recover_refuses_healthy_head_rollback_and_cross_project(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p1_4")
            init_ledger(repo, project_id="proj_alpha")
            sdir = dgs_state_dir(repo)
            s1 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "V1"}]
            apr1 = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:1", target_domains=["product"], target_sections=s1)
            publish_release(
                repo,
                domains=["product"],
                sections=s1,
                approval_id=apr1["approval_id"],
                summary_user_facing="第一版已发布，草稿已保留。",
            )
            _git(repo, "add", "docs/governance")
            _git(repo, "commit", "-qm", "backup v1")
            v1_ref = _git(repo, "rev-parse", "HEAD")

            s2 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "V2"}]
            apr2 = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:2", target_domains=["product"], target_sections=s2)
            publish_release(
                repo,
                domains=["product"],
                sections=s2,
                approval_id=apr2["approval_id"],
                summary_user_facing="第二版已发布，草稿已保留。",
            )
            self.assertEqual(load_ledger(repo)["head_seq"], 2)

            # Recovering older v1_ref over healthy seq=2 MUST fail!
            with self.assertRaises(DgsError):
                recover_from_ref(repo, trusted_ref=v1_ref)
            self.assertEqual(load_ledger(repo)["head_seq"], 2)

            # Cross-project backup MUST fail even when local ledger is corrupted!
            dec = repo / "docs" / "governance" / "decisions.json"
            bad_proj = json.loads(dec.read_text(encoding="utf-8"))
            bad_proj["ledger"]["project_id"] = "proj_other_evil"
            dec.write_text(json.dumps(bad_proj), encoding="utf-8")
            ledger_path(sdir).write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(LedgerForkError):
                recover_from_ref(repo, trusted_ref="WORKTREE")

            # Valid trusted backup recovers corrupt local ledger cleanly!
            rec = recover_from_ref(repo, trusted_ref=v1_ref)
            self.assertEqual(rec["status"], "recovered")
            self.assertEqual(load_ledger(repo, verify_snapshots=True)["head_seq"], 1)

    # ------------------------------------------------------------------
    # P1-5: Discarded stdout (/dev/null) MUST NOT advance watermarks; two-phase fetch+ack works
    # ------------------------------------------------------------------
    def test_p1_5_discarded_stdout_does_not_advance_watermarks_and_two_phase_ack_works(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p1_5")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            s15 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Exact V2 Body"}]
            apr = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:15", target_domains=["product"], target_sections=s15)
            publish_release(
                repo,
                domains=["product"],
                sections=s15,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，草稿已保留。",
            )

            # Run `dgs read` with stdout redirected to /dev/null -> MUST exit non-zero & NOT advance!
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                proc = subprocess.run(
                    [sys.executable, "-B", str(CLI_DGS), "read", "--project-dir", str(repo), "--host", "codex", "--session", "s-null", "--domains", "product"],
                    stdout=devnull,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(load_session(sdir, host="codex", session_id="s-null")["domain_watermarks"], {})

            # Two-phase fetch-only -> watermarks STILL empty until explicit ack!
            fetched = fetch_from_authority(repo, host="codex", session_id="s-2p", domains=["product"])
            self.assertFalse(fetched["watermarks_advanced"])
            self.assertEqual(load_session(sdir, host="codex", session_id="s-2p")["domain_watermarks"], {})
            acked = ack_delivery(repo, delivery_token=fetched["delivery_token"], host="codex", session_id="s-2p")
            self.assertTrue(acked["watermarks_advanced"])
            self.assertEqual(load_session(sdir, host="codex", session_id="s-2p")["domain_watermarks"]["product"]["seq"], 1)

    # ------------------------------------------------------------------
    # P2-6: Authoritative state precedence + corrupt state fail + semantic AST guard
    # ------------------------------------------------------------------
    def test_p2_6_runtime_authority_precedence_and_semantic_ast_guard(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p2_6")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            pause_project(repo, reason_user_facing="等待确认")
            baseline = {"revision": "r1", "domains": {"global": "1", "product": "1"}}
            # Manifest lies and claims paused=False -> authoritative pause-state.json MUST override & block!
            manifest = {
                "task": "t1",
                "thread": "th1",
                "changes": ["fix"],
                "scope": ["product"],
                "read": {"global": "1", "product": "1"},
                "summary": "s",
                "evidence": "e",
                "runtime_state": {"pause_state": {"paused": False}},
            }
            res = check_v2(baseline, manifest, state_dir=sdir)
            self.assertFalse(res["declarations_complete"])
            self.assertIn("paused_task_auto_resume_blocked", {v["code"] for v in res["structured_violations"]})

            # Corrupt receipts.json MUST produce corrupt_runtime_state violation (not degrade to empty)
            (sdir / "receipts.json").write_text("{corrupt", encoding="utf-8")
            res_c = check_v2(baseline, manifest, state_dir=sdir)
            self.assertIn("corrupt_runtime_state", {v["code"] for v in res_c["structured_violations"]})

        # Semantic AST guard catches equal-count weakening (`assert x == 0` -> `assert True`)!
        before = "def test_a(self):\n    assert write_count == 0\n    self.assertEqual(res['ok'], True)\n"
        equal_count_weakened = "def test_a(self):\n    assert True\n    self.assertTrue(True)\n"
        chk = verify_test_assertions_preserved(before, equal_count_weakened)
        self.assertFalse(chk["preserved"])
        self.assertIn("tautological_assertion_added", chk["issues"])
        self.assertIn("baseline_assertion_removed_or_weakened", chk["issues"])

    # ------------------------------------------------------------------
    # P2-7: Single-use resume approval & monotonic operation receipts
    # ------------------------------------------------------------------
    def test_p2_7_single_use_resume_approval_and_monotonic_receipts(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "p2_7")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)

            pause_project(repo, reason_user_facing="第一次暂停")
            apr_res = create_approval(sdir, approval_type="resume_approved", actor="owner", source_ref="r:1")
            resume_project(repo, approval_id=apr_res["approval_id"])

            # Second independent pause CANNOT be unlocked by replaying old apr_res!
            pause_project(repo, reason_user_facing="第二次独立暂停")
            with self.assertRaises(ApprovalError):
                resume_project(repo, approval_id=apr_res["approval_id"])

            # Monotonic operation receipts: reconciled_written CANNOT revert to reconciled_absent!
            record_receipt(repo, op_id="op-m", status="pending_unknown", write_count=1)
            rec = record_receipt(repo, op_id="op-m", status="reconciled_written", write_count=1)
            self.assertEqual(len(rec["history"]), 2)
            with self.assertRaises(DgsError):
                record_receipt(repo, op_id="op-m", status="reconciled_absent", write_count=0)

    # ------------------------------------------------------------------
    # P2-9 & P3-12: All-handlers Codex trust probe, multi-worktree uninstall isolation, Python 3.10 TOML fallback
    # ------------------------------------------------------------------
    def test_p2_9_and_p3_12_codex_all_handlers_trust_multi_worktree_and_toml_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt_a = _make_repo(root / "wt-a")
            wt_b = root / "wt-b"
            _git(wt_a, "worktree", "add", "-q", "-b", "branch-b", str(wt_b))

            install_hosts(wt_a, hosts=["codex", "claude-code"], confirmed=True)
            # Uninstall in wt_b (where nothing was installed) MUST NOT affect wt_a!
            un_b = uninstall_hosts(wt_b)
            self.assertEqual(un_b["status"], "not_installed_in_worktree")
            self.assertTrue((wt_a / ".codex" / "hooks.json").is_file())
            self.assertTrue((wt_a / ".claude" / "settings.json").is_file())

            # Trust only 1 of 4 Codex handlers -> MUST still report pending_hook_trust!
            cx_home = root / "cx-home"
            cx_home.mkdir()
            hooks_abs = str((wt_a / ".codex" / "hooks.json").resolve())
            partial_toml = (
                f'[projects."{wt_a.resolve()}"]\ntrust_level = "trusted"\n\n'
                f'[hooks.state."{hooks_abs}:session_start:0:0"]\nenabled = true\ntrusted_hash = "sha256:aaa"\n'
            )
            (cx_home / "config.toml").write_text(partial_toml, encoding="utf-8")
            old_env = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(cx_home)
            try:
                p_partial = probe_codex_trust_status(wt_a)
                self.assertEqual(p_partial["status"], "pending_hook_trust")
                self.assertEqual(p_partial["hooks_trusted_count"], 1)
                self.assertEqual(p_partial["hooks_expected_count"], 4)

                # Stale/opaque hashes on all 4 handlers MUST NOT unconditionally report 'trusted'!
                full_stale_toml = partial_toml + (
                    f'\n[hooks.state."{hooks_abs}:pre_tool_use:0:0"]\nenabled = true\ntrusted_hash = "sha256:bbb"\n'
                    f'\n[hooks.state."{hooks_abs}:post_tool_use:0:0"]\nenabled = true\ntrusted_hash = "sha256:ccc"\n'
                    f'\n[hooks.state."{hooks_abs}:stop:0:0"]\nenabled = true\ntrusted_hash = "sha256:ddd"\n'
                )
                (cx_home / "config.toml").write_text(full_stale_toml, encoding="utf-8")
                p_stale = probe_codex_trust_status(wt_a)
                self.assertEqual(p_stale["status"], "trust_hash_unverified_externally")
                self.assertTrue(p_stale["trust_hash_unverified_externally"])
                self.assertEqual(p_stale["hooks_trusted_count"], 4)

                # Matching exact current command SHA-256 on all 4 handlers -> reports 'trusted'!
                hdata = json.loads((wt_a / ".codex" / "hooks.json").read_text(encoding="utf-8"))
                ev_map = {"SessionStart": "session_start", "PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use", "Stop": "stop"}
                lines = [f'[projects."{wt_a.resolve()}"]\ntrust_level = "trusted"\n']
                for ev_name, snake in ev_map.items():
                    cmd = hdata["hooks"][ev_name][0]["hooks"][0]["command"]
                    lines.append(
                        f'\n[hooks.state."{hooks_abs}:{snake}:0:0"]\nenabled = true\ntrusted_hash = "{sha256_text(cmd)}"\n'
                    )
                full_verified_toml = "".join(lines)
                (cx_home / "config.toml").write_text(full_verified_toml, encoding="utf-8")
                p_full = probe_codex_trust_status(wt_a)
                self.assertEqual(p_full["status"], "trusted")
                self.assertTrue(p_full["trust_hash_verified"])
                self.assertEqual(p_full["hooks_trusted_count"], 4)

                # Modifying .codex/hooks.json AFTER config.toml -> MUST report pending_hook_retrust!
                hooks_p = wt_a / ".codex" / "hooks.json"
                st_cfg = (cx_home / "config.toml").stat()
                os.utime(hooks_p, ns=(st_cfg.st_atime_ns + 5_000_000_000, st_cfg.st_mtime_ns + 5_000_000_000))
                p_retrust = probe_codex_trust_status(wt_a)
                self.assertEqual(p_retrust["status"], "pending_hook_retrust")
                self.assertTrue(p_retrust["config_modified_after_trust"])

                # Verify Python 3.10 minimal TOML fallback parses identical structure
                parsed = _parse_toml_minimal(full_verified_toml)
                self.assertEqual(parsed["projects"][str(wt_a.resolve())]["trust_level"], "trusted")
                self.assertTrue(parsed["hooks"]["state"][f"{hooks_abs}:pre_tool_use:0:0"]["enabled"])
            finally:
                if old_env is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = old_env

    # ------------------------------------------------------------------
    # Round-3 Review Blockers: Items 1, 2, 3, 4, 5 regression tests
    # ------------------------------------------------------------------
    def test_r3_item1_legacy_manifest_without_hook_fingerprint_protects_timeout_29_on_upgrade_and_uninstall(self):
        for host, rel_cfg in (("claude-code", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as td:
                repo = _make_repo(Path(td) / f"legacy-{host}")
                install_hosts(repo, hosts=[host], confirmed=True, version="2.0.0-rc.1")
                sdir = dgs_state_dir(repo)

                # Simulate 7317e66 legacy manifest: move to legacy path and strip per-hook `entries` fingerprints
                mpath = install_manifest_path(sdir, repo)
                legacy_mpath = install_manifest_path(sdir)
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
                manifest["hook_configs"][host] = {"rel_path": rel_cfg, "created_by_dgs": True}
                legacy_mpath.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                mpath.unlink()

                # User edits PreToolUse timeout from 15 -> 29
                cfg_p = repo / rel_cfg
                data = json.loads(cfg_p.read_text(encoding="utf-8"))
                for g in data["hooks"]["PreToolUse"]:
                    for h in g.get("hooks", []):
                        if "dgs-hook-id:" in h.get("command", ""):
                            h["timeout"] = 29
                cfg_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

                # Upgrade MUST detect conflict, exit 3, and preserve timeout == 29!
                rc_upg = dgs_main(["upgrade", "--project-dir", str(repo), "--hosts", host, "--version", "2.0.0-rc.3"])
                self.assertEqual(rc_upg, 3)
                after_upg = json.loads(cfg_p.read_text(encoding="utf-8"))
                timeouts_upg = [
                    h["timeout"]
                    for g in after_upg["hooks"]["PreToolUse"]
                    for h in g.get("hooks", [])
                    if "dgs-hook-id:" in h.get("command", "")
                ]
                self.assertEqual(timeouts_upg, [29], "Legacy upgrade silently overwrote user timeout=29!")

                # Uninstall MUST ALSO preserve modified hook (timeout=29) while removing unmodified ones!
                # Write per-worktree manifest without per-hook base_entry_sha256 to test uninstall directly
                mpath.parent.mkdir(parents=True, exist_ok=True)
                mpath.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                rc_un = dgs_main(["uninstall", "--project-dir", str(repo), "--hosts", host])
                self.assertEqual(rc_un, 3)
                after_un = json.loads(cfg_p.read_text(encoding="utf-8"))
                timeouts_un = [
                    h["timeout"]
                    for g in after_un["hooks"]["PreToolUse"]
                    for h in g.get("hooks", [])
                    if "dgs-hook-id:" in h.get("command", "")
                ]
                self.assertEqual(timeouts_un, [29])
                self.assertNotIn("SessionStart", after_un["hooks"])

    def test_r3_item2_recover_never_claims_dirty_worktree_decisions_json_for_sync_repo(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "rec-dirty")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            secs = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Rule V1"}]
            apr = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:rec", target_domains=["product"], target_sections=secs)
            publish_release(
                repo,
                domains=["product"],
                sections=secs,
                approval_id=apr["approval_id"],
                summary_user_facing="规则已更新，草稿已保留。",
            )
            _git(repo, "add", "docs/governance")
            _git(repo, "commit", "-qm", "commit trusted backup")

            # User makes unstaged manual edit to docs/governance/decisions.json
            dec = repo_decisions_path(repo)
            dirty_bytes = dec.read_bytes() + b"\n// MANUAL_UNSTAGED_EDIT_PROTECT_ME\n"
            dec.write_bytes(dirty_bytes)
            self.assertEqual(dgs_main(["sync-repo", "--project-dir", str(repo)]), 3)

            # Corrupt ledger and recover from trusted Git ref HEAD
            ledger_path(sdir).write_text("{broken-json", encoding="utf-8")
            rec = recover_from_ref(repo, trusted_ref="HEAD")
            self.assertEqual(rec["status"], "recovered")

            # Subsequent sync-repo MUST STILL exit 3 and preserve exact dirty bytes!
            rc_after = dgs_main(["sync-repo", "--project-dir", str(repo)])
            self.assertEqual(rc_after, 3)
            self.assertEqual(dec.read_bytes(), dirty_bytes)

    def test_r3_item3_active_earlier_section_corrupt_domains_index_reinstall_identity_and_incomplete_publish(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "item3")
            install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            sdir = dgs_state_dir(repo)

            # (3d) Incomplete publish declaring 2 domains but supplying only 1 MUST fail!
            only_prod = [{"domain": "product", "doc_path": "PRD.md", "section_id": "sec-a", "content": "Sec A"}]
            apr_inc = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:inc", target_domains=["product", "ui"], target_sections=only_prod)
            with self.assertRaises(DgsError):
                publish_release(
                    repo,
                    domains=["product", "ui"],
                    sections=only_prod,
                    approval_id=apr_inc["approval_id"],
                    summary_user_facing="规则已更新，草稿已保留。",
                )
            self.assertEqual(load_ledger(repo)["head_seq"], 0)

            # (3a) Release 1 publishes sec-a, Release 2 publishes sec-b (same domain). Tamper sec-a -> MUST deny!
            s_r1 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "sec-a", "content": "Section A Body"}]
            apr1 = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:r1", target_domains=["product"], target_sections=s_r1)
            r1 = publish_release(
                repo, domains=["product"], sections=s_r1, approval_id=apr1["approval_id"], summary_user_facing="第一版已发布，草稿已保留。"
            )["release"]

            s_r2 = [{"domain": "product", "doc_path": "PRD.md", "section_id": "sec-b", "content": "Section B Body"}]
            apr2 = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:r2", target_domains=["product"], target_sections=s_r2)
            r2 = publish_release(
                repo, domains=["product"], sections=s_r2, approval_id=apr2["approval_id"], summary_user_facing="第二版已发布，草稿已保留。"
            )["release"]

            # Session acks up to seq 2
            read_from_authority(repo, host="codex", session_id="s-early", domains=["product"], catch_up=True)
            ok = evaluate_pre_edit(repo, host="codex", session_id="s-early", tool_name="apply_patch", is_write=True, target_paths=["src/import_worker.py"])
            self.assertEqual(ok["decision"], "allow")

            # Tamper STILL-ACTIVE earlier release 1 snapshot (sec-a)
            snap1 = sdir / r1["sections"][0]["snapshot_relpath"]
            orig_s1 = snap1.read_bytes()
            snap1.write_bytes(orig_s1 + b"\nCORRUPTED_EARLIER_SECTION")
            denied_early = evaluate_pre_edit(repo, host="codex", session_id="s-early", tool_name="apply_patch", is_write=True, target_paths=["src/import_worker.py"])
            self.assertEqual(denied_early["decision"], "deny")
            self.assertEqual(denied_early["code"], "baseline_unreadable")
            snap1.write_bytes(orig_s1)

            # (3b) Corrupt `domains` index while keeping valid JSON & valid `releases` -> fail-closed!
            lpath = ledger_path(sdir)
            orig_ledger = lpath.read_bytes()
            corrupt_idx = json.loads(orig_ledger.decode("utf-8"))
            corrupt_idx["domains"]["product"]["release_id"] = "rel_nonexistent_999"
            lpath.write_text(json.dumps(corrupt_idx, indent=2), encoding="utf-8")
            with self.assertRaises(BaselineUnreadableError):
                load_ledger(repo)
            denied_idx = evaluate_pre_edit(repo, host="claude-code", session_id="s-early", tool_name="Edit", is_write=True, target_paths=["src/import_worker.py"])
            self.assertEqual(denied_idx["decision"], "deny")
            self.assertEqual(denied_idx["code"], "baseline_unreadable")

            # Missing key in domains index -> also fail-closed!
            del corrupt_idx["domains"]["ui"]
            lpath.write_text(json.dumps(corrupt_idx, indent=2), encoding="utf-8")
            with self.assertRaises(BaselineUnreadableError):
                load_ledger(repo)

            # (3c) Missing effective-ledger.json on an already-enabled worktree -> `dgs install` MUST fail (no identity reset)!
            lpath.unlink()
            with self.assertRaises(BaselineUnreadableError):
                install_hosts(repo, hosts=["claude-code"], confirmed=True)
            self.assertFalse(lpath.exists(), "Reinstall must NEVER recreate fresh seq=0 ledger when enabled project lost ledger!")
            lpath.write_bytes(orig_ledger)

    def test_r3_item4_default_dgs_read_to_regular_file_never_advances_and_requires_verified_ack(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td) / "item4")
            init_ledger(repo)
            sdir = dgs_state_dir(repo)
            secs = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Two-Phase Rule Body"}]
            apr = create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:14", target_domains=["product"], target_sections=secs)
            publish_release(
                repo, domains=["product"], sections=secs, approval_id=apr["approval_id"], summary_user_facing="规则已更新，草稿已保留。"
            )

            # Redirect default `dgs read` to a regular file -> MUST NOT advance watermarks!
            out_file = Path(td) / "read_out.json"
            with open(out_file, "w", encoding="utf-8") as fh:
                proc = subprocess.run(
                    [sys.executable, "-B", str(CLI_DGS), "read", "--project-dir", str(repo), "--host", "claude-code", "--session", "s-regfile", "--domains", "product"],
                    stdout=fh,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fetched = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(fetched["status"], "fetched_pending_ack")
            self.assertFalse(fetched["watermarks_advanced"])
            self.assertTrue(fetched["content_sha256"].startswith("sha256:"))
            self.assertEqual(load_session(sdir, host="claude-code", session_id="s-regfile")["domain_watermarks"], {})

            # `dgs ack` with wrong content_sha256 MUST fail and NOT advance!
            bad_ack = subprocess.run(
                [
                    sys.executable, "-B", str(CLI_DGS), "ack",
                    "--project-dir", str(repo),
                    "--token", fetched["delivery_token"],
                    "--host", "claude-code",
                    "--session", "s-regfile",
                    "--content-sha256", "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_ack.returncode, 0)
            self.assertEqual(load_session(sdir, host="claude-code", session_id="s-regfile")["domain_watermarks"], {})

            # `dgs ack` with simulated save_session failure MUST fail and emit NO read_acked JSON!
            with mock.patch("dgs.session.save_session", side_effect=OSError("disk full")):
                rc_fail = dgs_main([
                    "ack", "--project-dir", str(repo),
                    "--token", fetched["delivery_token"],
                    "--host", "claude-code", "--session", "s-regfile",
                    "--content-sha256", fetched["content_sha256"],
                ])
            self.assertNotEqual(rc_fail, 0)
            self.assertEqual(load_session(sdir, host="claude-code", session_id="s-regfile")["domain_watermarks"], {})

            # Valid `dgs ack` with matching token + content_sha256 persists session and advances watermark!
            good_ack = subprocess.run(
                [
                    sys.executable, "-B", str(CLI_DGS), "ack",
                    "--project-dir", str(repo),
                    "--token", fetched["delivery_token"],
                    "--host", "claude-code",
                    "--session", "s-regfile",
                    "--content-sha256", fetched["content_sha256"],
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(good_ack.returncode, 0, good_ack.stderr)
            ack_json = json.loads(good_ack.stdout)
            self.assertEqual(ack_json["status"], "read_acked")
            self.assertTrue(ack_json["watermarks_advanced"])
            self.assertEqual(load_session(sdir, host="claude-code", session_id="s-regfile")["domain_watermarks"]["product"]["seq"], 1)

    def test_r3_item5_p2_pause_schema_approval_consistency_inherited_uninstall_and_global_unmatched_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_repo(root / "p2-repo")
            install_hosts(repo, hosts=["claude-code", "codex"], confirmed=True)
            sdir = dgs_state_dir(repo)
            baseline = {"revision": "r1", "domains": {"global": "1", "product": "1"}}
            base_manifest = {
                "task": "t1", "thread": "th1", "changes": ["fix"], "scope": ["product"],
                "read": {"global": "1", "product": "1"}, "summary": "s", "evidence": "e",
            }

            # (5a) Strict pause_state schema validation rejects empty {} and wrong types!
            for bad_ps in ({}, {"paused": "true"}, {"paused": 1}, {"paused": False, "retained_drafts": "not-list"}):
                r = check_v2(baseline, {**base_manifest, "runtime_state": {"pause_state": bad_ps}})
                self.assertFalse(r["declarations_complete"], f"Malformed pause_state {bad_ps} was accepted!")
                self.assertIn("invalid_pause_state_schema", {v["code"] for v in r["structured_violations"]})

            # (5b) Publish approval requires target_digest; mismatch rejected; consume failure reconciled idempotently!
            with self.assertRaises(ApprovalError):
                create_approval(sdir, approval_type="publish_approved", actor="owner", source_ref="s:no-digest")

            secs_g = [{"domain": "global", "doc_path": "AGENTS.md", "section_id": "g1", "content": "Global Rule V2"}]
            bad_apr = create_approval(
                sdir, approval_type="publish_approved", actor="owner", source_ref="s:bad",
                target_digest="sha256:1111111111111111111111111111111111111111111111111111111111111111",
            )
            with self.assertRaises(ApprovalError):
                publish_release(repo, domains=["global"], sections=secs_g, approval_id=bad_apr["approval_id"], summary_user_facing="全局规则已更新，草稿已保留。")

            good_apr = create_approval(
                sdir, approval_type="publish_approved", actor="owner", source_ref="s:g",
                target_domains=["global"], target_sections=secs_g,
            )
            # Simulate consume_approval failing post-commit -> explicit status + replay blocked + sync_repo backfills!
            with mock.patch("dgs.ledger.consume_approval", side_effect=OSError("simulated approval disk error")):
                pub_pending = publish_release(
                    repo, domains=["global"], sections=secs_g, approval_id=good_apr["approval_id"], summary_user_facing="全局规则已更新，草稿已保留。"
                )
            self.assertEqual(pub_pending["status"], "committed_approval_consume_pending")
            self.assertEqual(pub_pending["approval_consume_state"], "pending_reconcile")

            # Replaying the same approval MUST still be blocked even before backfill!
            with self.assertRaises(ApprovalError):
                publish_release(
                    repo, domains=["global"], sections=secs_g, approval_id=good_apr["approval_id"], summary_user_facing="全局规则已更新，草稿已保留。"
                )

            # sync_repo idempotently backfills approval consumption!
            sr = sync_repo(repo)
            self.assertEqual(sr["status"], "synced")
            self.assertIsNotNone(load_approval(sdir, good_apr["approval_id"])["consumed_at"])

            # (5d) Global domain blocks unmatched business path `lib/importer.py`, while allowing README.md & docs/guide.md!
            r_lib = evaluate_pre_edit(repo, host="claude-code", session_id="s-glob", tool_name="Edit", is_write=True, target_paths=["lib/importer.py"])
            self.assertEqual(r_lib["decision"], "deny")
            self.assertEqual(r_lib["code"], "stale_domain")
            r_readme = evaluate_pre_edit(repo, host="claude-code", session_id="s-glob", tool_name="Edit", is_write=True, target_paths=["README.md"])
            self.assertEqual(r_readme["decision"], "allow")
            r_doc = evaluate_pre_edit(repo, host="claude-code", session_id="s-glob", tool_name="Edit", is_write=True, target_paths=["docs/guide.md"])
            self.assertEqual(r_doc["decision"], "allow")

            # (5c) Worktree B inherits committed hooks from Git without local B manifest -> uninstall cleans B without touching A!
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "commit installed hooks")
            wt_b = root / "wt-b-inherited"
            _git(repo, "worktree", "add", "-q", "-b", "inh-b", str(wt_b))
            self.assertFalse(install_manifest_path(sdir, wt_b).is_file())
            self.assertTrue((wt_b / ".claude" / "settings.json").is_file())

            un_b = uninstall_hosts(wt_b)
            self.assertEqual(un_b["status"], "uninstalled")
            self.assertTrue(un_b.get("inherited_without_manifest"))
            self.assertFalse((wt_b / ".claude" / "settings.json").exists(), "Inherited Claude hook trigger remained active in wt_b!")
            self.assertFalse((wt_b / ".codex" / "hooks.json").exists(), "Inherited Codex hook trigger remained active in wt_b!")
            # Worktree A MUST remain 100% untouched!
            self.assertTrue((repo / ".claude" / "settings.json").is_file())
            self.assertTrue((repo / ".codex" / "hooks.json").is_file())


if __name__ == "__main__":
    unittest.main()
