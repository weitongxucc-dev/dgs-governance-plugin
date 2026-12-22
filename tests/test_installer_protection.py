"""Unit tests for acceptance items 01-04 & 08: lossless install, 4 CC shapes, idempotent reinstall, 3-way upgrade, uninstall, dirty git preservation."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from dgs.approvals import create_approval
from dgs.cli import main as dgs_main
from dgs.installer import detect_claude_rule_shape, install_hosts, uninstall_hosts, upgrade_hosts
from dgs.ledger import publish_release
from dgs.paths import dgs_state_dir, install_manifest_path


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# Sample\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path


class InstallerProtectionTests(unittest.TestCase):
    def test_01_decline_makes_zero_changes_and_never_reports_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "proj")
            res = install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=False)
            self.assertEqual(res["status"], "declined")
            self.assertFalse(res["enabled"])
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            self.assertFalse((repo / ".claude").exists())
            self.assertFalse((repo / ".codex").exists())
            self.assertFalse((repo / ".agents").exists())

    def test_01_claude_four_project_shapes_never_break_agents_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Shape 1: AGENTS.md only -> MUST NOT create CLAUDE.md!
            p1 = _init_repo(root / "s1")
            (p1 / "AGENTS.md").write_text("# User Project Rule\nKEEP_PROJECT_RULE_1\n", encoding="utf-8")
            self.assertEqual(detect_claude_rule_shape(p1), "agents_only")
            install_hosts(p1, hosts=["claude-code"], confirmed=True)
            self.assertFalse((p1 / "CLAUDE.md").exists(), "Must NEVER create CLAUDE.md in AGENTS.md-only repo!")
            self.assertIn("KEEP_PROJECT_RULE_1", (p1 / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertTrue((p1 / ".claude" / "rules" / "dgs-governance.md").is_file())

            # Shape 2: CLAUDE.md only -> CLAUDE.md untouched byte-for-byte
            p2 = _init_repo(root / "s2")
            orig_claude = "# Existing CLAUDE\nKEEP_CLAUDE_RULE_2\n"
            (p2 / "CLAUDE.md").write_text(orig_claude, encoding="utf-8")
            self.assertEqual(detect_claude_rule_shape(p2), "claude_only")
            install_hosts(p2, hosts=["claude-code"], confirmed=True)
            self.assertEqual((p2 / "CLAUDE.md").read_text(encoding="utf-8"), orig_claude)
            self.assertTrue((p2 / ".claude" / "rules" / "dgs-governance.md").is_file())

            # Shape 3: CLAUDE.md with @AGENTS.md -> both untouched
            p3 = _init_repo(root / "s3")
            (p3 / "AGENTS.md").write_text("KEEP_AGENTS_3\n", encoding="utf-8")
            orig_wrap = "@AGENTS.md\nKEEP_WRAPPER_3\n"
            (p3 / "CLAUDE.md").write_text(orig_wrap, encoding="utf-8")
            self.assertEqual(detect_claude_rule_shape(p3), "claude_imports_agents")
            install_hosts(p3, hosts=["claude-code"], confirmed=True)
            self.assertEqual((p3 / "CLAUDE.md").read_text(encoding="utf-8"), orig_wrap)
            self.assertEqual((p3 / "AGENTS.md").read_text(encoding="utf-8"), "KEEP_AGENTS_3\n")

            # Shape 4: Empty project -> does not force-create CLAUDE.md
            p4 = _init_repo(root / "s4")
            self.assertEqual(detect_claude_rule_shape(p4), "empty")
            install_hosts(p4, hosts=["claude-code"], confirmed=True)
            self.assertFalse((p4 / "CLAUDE.md").exists())
            self.assertTrue((p4 / ".claude" / "rules" / "dgs-governance.md").is_file())

    def test_01_codex_trust_probe_is_readonly_and_honest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_repo(root / "cx")
            fake_home = root / "codex_home"
            fake_home.mkdir()
            old_env = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(fake_home)
            try:
                res = install_hosts(repo, hosts=["codex"], confirmed=True)
                self.assertEqual(res["status"], "installed_pending_host_trust")
                self.assertFalse(res["enabled"])
                self.assertFalse((fake_home / "config.toml").exists(), "Must NEVER write to CODEX_HOME/config.toml!")
                self.assertFalse((repo / "AGENTS.override.md").exists(), "Must NEVER create AGENTS.override.md!")
            finally:
                if old_env is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = old_env

    def test_02_reinstall_is_strictly_idempotent_with_single_hook_per_event(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "idem")
            # Pre-seed a user hook in .claude/settings.json to ensure preservation
            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "echo user-hook"}]}]}}),
                encoding="utf-8",
            )
            install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            mpath = install_manifest_path(dgs_state_dir(repo), repo)
            manifest_bytes_1 = mpath.read_bytes()
            manifest_mtime_1 = mpath.stat().st_mtime_ns
            manifest_updated_1 = json.loads(manifest_bytes_1.decode("utf-8"))["updated_at"]
            snap1 = {
                p: (repo / p).read_text(encoding="utf-8")
                for p in (
                    ".claude/settings.json",
                    ".claude/rules/dgs-governance.md",
                    ".codex/hooks.json",
                    ".agents/plugins/dgs-governance/hooks.json",
                )
            }
            # Sleep > 1s to verify updated_at and install-manifest.json are NOT rewritten!
            time.sleep(1.1)
            res2 = install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            self.assertFalse(res2["manifest_changed"])
            self.assertEqual(mpath.read_bytes(), manifest_bytes_1)
            self.assertEqual(mpath.stat().st_mtime_ns, manifest_mtime_1)
            self.assertEqual(json.loads(mpath.read_text(encoding="utf-8"))["updated_at"], manifest_updated_1)
            snap2 = {p: (repo / p).read_text(encoding="utf-8") for p in snap1}
            self.assertEqual(snap1, snap2)

            cc_cfg = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            pre_groups = cc_cfg["hooks"]["PreToolUse"]
            dgs_cmds = [
                h["command"]
                for g in pre_groups
                for h in g.get("hooks", [])
                if "dgs-hook-id:" in h.get("command", "")
            ]
            user_cmds = [
                h["command"]
                for g in pre_groups
                for h in g.get("hooks", [])
                if h.get("command") == "echo user-hook"
            ]
            self.assertEqual(len(dgs_cmds), 1)
            self.assertEqual(len(user_cmds), 1)

    def test_03_three_way_upgrade_pauses_conflicted_section_and_preserves_user_clauses(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "upg")
            install_hosts(repo, hosts=["claude-code", "antigravity"], confirmed=True, version="2.0.0-rc.1")

            # 1) Edit inside Claude managed block AND add local clause outside -> conflict!
            cc_rule = repo / ".claude" / "rules" / "dgs-governance.md"
            text = cc_rule.read_text(encoding="utf-8")
            edited = text.replace("不覆盖已有工作。", "不覆盖已有工作（用户人工改动）。") + "\n## 用户本地新增条款\nUSER_CLAUSE_KEEP\n"
            cc_rule.write_text(edited, encoding="utf-8")

            # 2) Only append local clause outside Antigravity managed block -> clean upgrade + preserve!
            ag_rule = repo / ".agents" / "plugins" / "dgs-governance" / "rules" / "AGENTS.md"
            ag_rule.write_text(
                ag_rule.read_text(encoding="utf-8") + "\n## 用户附加条款\nAGY_USER_CLAUSE_KEEP\n",
                encoding="utf-8",
            )

            upg = upgrade_hosts(repo, target_version="2.0.0-rc.9")
            self.assertEqual(upg["status"], "partial_conflict")
            self.assertEqual(len(upg["conflicts"]), 1)
            self.assertIn("dgs-governance.md", upg["conflicts"][0]["path"])

            # Conflicted file preserved 100% untouched
            self.assertEqual(cc_rule.read_text(encoding="utf-8"), edited)
            # Non-conflicted file upgraded to rc.9 AND preserved user clause outside block
            ag_after = ag_rule.read_text(encoding="utf-8")
            self.assertIn("2.0.0-rc.9", ag_after)
            self.assertIn("AGY_USER_CLAUSE_KEEP", ag_after)

    def test_04_uninstall_preserves_user_rules_conflicts_and_decision_history(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "uninst")
            (repo / "AGENTS.md").write_text("# Old User Rule\nOLD_RULE_KEEP\n", encoding="utf-8")
            install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)

            # User adds new rule file AND publishes 1 confirmed decision
            (repo / ".claude" / "rules" / "my-team.md").write_text("NEW_USER_RULE_KEEP\n", encoding="utf-8")
            secs = [{"domain": "product", "doc_path": "PRD.md", "section_id": "s1", "content": "Decision V1"}]
            apr = create_approval(
                dgs_state_dir(repo),
                approval_type="publish_approved",
                actor="owner",
                source_ref="s:1",
                target_domains=["product"],
                target_sections=secs,
            )
            publish_release(
                repo,
                domains=["product"],
                sections=secs,
                approval_id=apr["approval_id"],
                summary_user_facing="已确认一条产品决策，草稿已保留。",
            )

            # User also modifies Claude managed rule to trigger uninstall conflict preservation
            cc_rule = repo / ".claude" / "rules" / "dgs-governance.md"
            cc_rule.write_text(cc_rule.read_text(encoding="utf-8").replace("不覆盖已有工作。", "人工修改保留。"), encoding="utf-8")

            res = uninstall_hosts(repo)
            self.assertEqual(res["status"], "uninstalled_with_conflicts")
            self.assertTrue(res["decision_history_preserved"])
            self.assertTrue(cc_rule.is_file(), "Conflicted file must be preserved on uninstall")
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), "# Old User Rule\nOLD_RULE_KEEP\n")
            self.assertEqual((repo / ".claude" / "rules" / "my-team.md").read_text(encoding="utf-8"), "NEW_USER_RULE_KEEP\n")
            self.assertTrue((repo / "docs" / "governance" / "decisions.json").is_file())
            # Triggers stopped: hooks removed
            self.assertFalse((repo / ".claude" / "settings.json").exists())
            self.assertFalse((repo / ".codex" / "hooks.json").exists())
            self.assertFalse((repo / ".agents" / "plugins" / "dgs-governance" / "hooks.json").exists())

    def test_08_dirty_staged_unstaged_untracked_files_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td) / "dirty")
            (repo / "staged.txt").write_text("v1\n", encoding="utf-8")
            (repo / "unstaged.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-qm", "seed")

            (repo / "staged.txt").write_text("staged-change\n", encoding="utf-8")
            _git(repo, "add", "staged.txt")
            (repo / "unstaged.txt").write_text("unstaged-change\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("untracked-content\n", encoding="utf-8")

            install_hosts(repo, hosts=["claude-code", "codex", "antigravity"], confirmed=True)
            self.assertEqual(_git(repo, "show", ":staged.txt"), "staged-change")
            self.assertEqual((repo / "unstaged.txt").read_text(encoding="utf-8"), "unstaged-change\n")
            self.assertEqual((repo / "untracked.txt").read_text(encoding="utf-8"), "untracked-content\n")

    def test_03_and_04_json_hook_timeout_edit_protected_on_upgrade_and_uninstall(self):
        """Repro Design Expert 03 & 04 findings: timeout 15 -> 29 must be preserved on upgrade AND uninstall for Codex and Claude Code."""
        for host, rel_cfg in (("codex", ".codex/hooks.json"), ("claude-code", ".claude/settings.json")):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as td:
                repo = _init_repo(Path(td) / f"hook-{host}")
                # Seed a pre-existing user custom hook to verify it is always preserved too
                cfg_p = repo / rel_cfg
                cfg_p.parent.mkdir(parents=True, exist_ok=True)
                cfg_p.write_text(
                    json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-user"}]}]}}),
                    encoding="utf-8",
                )
                install_hosts(repo, hosts=[host], confirmed=True, version="2.0.0-rc.2")

                # User manually edits DGS PreToolUse timeout from 15 to 29
                data = json.loads(cfg_p.read_text(encoding="utf-8"))
                edited = False
                for g in data["hooks"]["PreToolUse"]:
                    for h in g.get("hooks", []):
                        if "dgs-hook-id:" in h.get("command", ""):
                            h["timeout"] = 29
                            edited = True
                self.assertTrue(edited)
                cfg_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

                # Upgrade MUST detect conflict, exit 3, and preserve timeout == 29!
                rc_upg = dgs_main(["upgrade", "--project-dir", str(repo), "--hosts", host, "--version", "2.0.0-audit"])
                self.assertEqual(rc_upg, 3)
                after_upg = json.loads(cfg_p.read_text(encoding="utf-8"))
                dgs_timeouts = [
                    h["timeout"]
                    for g in after_upg["hooks"]["PreToolUse"]
                    for h in g.get("hooks", [])
                    if "dgs-hook-id:" in h.get("command", "")
                ]
                self.assertEqual(dgs_timeouts, [29], f"{host} upgrade overwrote user timeout=29!")

                # Uninstall MUST preserve modified hook entry (timeout == 29) + user hook, NOT delete file, and exit 3!
                rc_un = dgs_main(["uninstall", "--project-dir", str(repo), "--hosts", host])
                self.assertEqual(rc_un, 3)
                self.assertTrue(cfg_p.is_file(), f"{host} uninstall deleted config file containing user-modified hook!")
                after_un = json.loads(cfg_p.read_text(encoding="utf-8"))
                dgs_timeouts_un = [
                    h["timeout"]
                    for g in after_un["hooks"]["PreToolUse"]
                    for h in g.get("hooks", [])
                    if "dgs-hook-id:" in h.get("command", "")
                ]
                user_cmds_un = [
                    h["command"]
                    for g in after_un["hooks"]["PreToolUse"]
                    for h in g.get("hooks", [])
                    if h.get("command") == "echo keep-user"
                ]
                self.assertEqual(dgs_timeouts_un, [29])
                self.assertEqual(user_cmds_un, ["echo keep-user"])
                # Unmodified hooks (SessionStart, PostToolUse, Stop) were cleanly removed
                self.assertNotIn("SessionStart", after_un["hooks"])
                self.assertNotIn("PostToolUse", after_un["hooks"])
                self.assertNotIn("Stop", after_un["hooks"])


if __name__ == "__main__":
    unittest.main()
