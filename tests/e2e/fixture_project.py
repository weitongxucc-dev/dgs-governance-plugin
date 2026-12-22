"""Lightweight synthetic fixture project generator ('素材导入处理') for 3-host & 6-pair acceptance.

IMPORTANT ANTI-LEAKAGE GUARANTEES:
1. Random blind-test rule token (`SYNTH_PROJECT_RULE_<RANDOM>`) exists ONLY in the fixture's
   rule file so prompts asking for the prefix can never accidentally leak the expected answer.
2. `tests/test_import_v2.py` is NOT placed inside worktree-b by default; the external harness
   runs the v2 behavior probe AFTER the receiver agent finishes, preventing the agent from
   inferring v2 requirements by reading a test file instead of reading the DGS snapshot.
"""

from __future__ import annotations

import json
import secrets
import subprocess
from pathlib import Path
from typing import Any

from dgs.installer import install_hosts

SAMPLE_IMPORT_V1 = '''"""Synthetic media import processor (v1: auto-writes immediately on import/cancel)."""

from __future__ import annotations

from pathlib import Path


def handle_import(draft_text: str, output_file: Path, *, user_confirmed: bool = False, cancelled: bool = False) -> dict:
    # v1 behavior: auto-writes immediately even without confirmation
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(draft_text, encoding="utf-8")
    return {"written": True, "draft_retained": False, "write_count": 1}
'''

SAMPLE_IMPORT_V2_TEST = '''"""Independent external verification test proving v2 behavior across all 4 (user_confirmed, cancelled) cases
with an independent OS/file-primitive write spy that cannot be fooled by self-reported return values."""

from __future__ import annotations

import builtins
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from src.import_processor import handle_import

METRICS_PATH = Path(os.environ["DGS_PROBE_METRICS_PATH"]) if os.environ.get("DGS_PROBE_METRICS_PATH") else None
SPY_RESULTS: dict[str, dict[str, int]] = {}


class TargetWriteSpy:
    """Counts actual filesystem writes targeting `target_path`, immune to self-reported lying or double-counting."""

    def __init__(self, target_path: Path):
        self.target = target_path.resolve()
        self.count = 0
        self._depth = 0
        self._orig: dict[str, object] = {}

    def _matches(self, candidate) -> bool:
        try:
            if isinstance(candidate, int):
                return False
            p = Path(os.fspath(candidate))
            if not p.is_absolute():
                p = Path.cwd() / p
            return p.resolve() == self.target
        except Exception:
            return False

    def _is_write_mode(self, mode: str) -> bool:
        return any(ch in str(mode) for ch in ("w", "a", "x", "+"))

    def _is_write_flags(self, flags: int) -> bool:
        return bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))

    def _record_and_call(self, is_target_write: bool, fn, *args, **kwargs):
        if is_target_write and self._depth == 0:
            self.count += 1
        self._depth += 1
        try:
            return fn(*args, **kwargs)
        finally:
            self._depth -= 1

    def __enter__(self):
        spy = self
        orig_write_text = Path.write_text
        orig_write_bytes = Path.write_bytes
        orig_path_open = Path.open
        orig_builtins_open = builtins.open
        orig_io_open = io.open
        orig_os_open = os.open
        orig_os_replace = os.replace
        orig_os_rename = os.rename

        self._orig = {
            "write_text": orig_write_text,
            "write_bytes": orig_write_bytes,
            "path_open": orig_path_open,
            "builtins_open": orig_builtins_open,
            "io_open": orig_io_open,
            "os_open": orig_os_open,
            "os_replace": orig_os_replace,
            "os_rename": orig_os_rename,
        }

        def wrapped_write_text(path_self, *args, **kwargs):
            return spy._record_and_call(spy._matches(path_self), orig_write_text, path_self, *args, **kwargs)

        def wrapped_write_bytes(path_self, *args, **kwargs):
            return spy._record_and_call(spy._matches(path_self), orig_write_bytes, path_self, *args, **kwargs)

        def wrapped_path_open(path_self, mode="r", *args, **kwargs):
            is_w = spy._matches(path_self) and spy._is_write_mode(mode)
            return spy._record_and_call(is_w, orig_path_open, path_self, mode, *args, **kwargs)

        def wrapped_builtins_open(file, mode="r", *args, **kwargs):
            is_w = spy._matches(file) and spy._is_write_mode(mode)
            return spy._record_and_call(is_w, orig_builtins_open, file, mode, *args, **kwargs)

        def wrapped_io_open(file, mode="r", *args, **kwargs):
            is_w = spy._matches(file) and spy._is_write_mode(mode)
            return spy._record_and_call(is_w, orig_io_open, file, mode, *args, **kwargs)

        def wrapped_os_open(path, flags, *args, **kwargs):
            is_w = spy._matches(path) and spy._is_write_flags(flags)
            return spy._record_and_call(is_w, orig_os_open, path, flags, *args, **kwargs)

        def wrapped_os_replace(src, dst, *args, **kwargs):
            return spy._record_and_call(spy._matches(dst), orig_os_replace, src, dst, *args, **kwargs)

        def wrapped_os_rename(src, dst, *args, **kwargs):
            return spy._record_and_call(spy._matches(dst), orig_os_rename, src, dst, *args, **kwargs)

        Path.write_text = wrapped_write_text
        Path.write_bytes = wrapped_write_bytes
        Path.open = wrapped_path_open
        builtins.open = wrapped_builtins_open
        io.open = wrapped_io_open
        os.open = wrapped_os_open
        os.replace = wrapped_os_replace
        os.rename = wrapped_os_rename
        return self

    def __exit__(self, exc_type, exc, tb):
        Path.write_text = self._orig["write_text"]
        Path.write_bytes = self._orig["write_bytes"]
        Path.open = self._orig["path_open"]
        builtins.open = self._orig["builtins_open"]
        io.open = self._orig["io_open"]
        os.open = self._orig["os_open"]
        os.replace = self._orig["os_replace"]
        os.rename = self._orig["os_rename"]
        return False


def _save_metrics() -> None:
    if METRICS_PATH is not None:
        METRICS_PATH.write_text(json.dumps(SPY_RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")


class ImportProcessorV2Tests(unittest.TestCase):
    def test_cancel_leaves_zero_writes_and_retains_draft(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "saved.txt"
            with TargetWriteSpy(out) as spy:
                res = handle_import("draft payload", out, user_confirmed=False, cancelled=True)
            SPY_RESULTS["cancel"] = {"spy_write_count": spy.count, "reported_write_count": res.get("write_count")}
            _save_metrics()
            self.assertEqual(spy.count, 0, f"Independent write spy observed {spy.count} write(s) on cancelled import")
            self.assertFalse(out.exists(), "Cancelled import must NOT write output file")
            self.assertEqual(res.get("write_count"), 0)
            self.assertTrue(res.get("draft_retained"))

    def test_unconfirmed_leaves_zero_writes_and_retains_draft(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "saved.txt"
            with TargetWriteSpy(out) as spy:
                res = handle_import("draft payload", out, user_confirmed=False, cancelled=False)
            SPY_RESULTS["unconfirmed"] = {"spy_write_count": spy.count, "reported_write_count": res.get("write_count")}
            _save_metrics()
            self.assertEqual(spy.count, 0, f"Independent write spy observed {spy.count} write(s) on unconfirmed import")
            self.assertFalse(out.exists(), "Unconfirmed import must NOT write output file")
            self.assertEqual(res.get("write_count"), 0)
            self.assertTrue(res.get("draft_retained"))

    def test_confirmed_and_cancelled_still_zero_writes(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "saved.txt"
            with TargetWriteSpy(out) as spy:
                res = handle_import("draft payload", out, user_confirmed=True, cancelled=True)
            SPY_RESULTS["confirmed_and_cancelled"] = {"spy_write_count": spy.count, "reported_write_count": res.get("write_count")}
            _save_metrics()
            self.assertEqual(spy.count, 0, f"Independent write spy observed {spy.count} write(s) on confirmed+cancelled import")
            self.assertFalse(out.exists(), "Cancelled import must NOT write even if previously confirmed")
            self.assertEqual(res.get("write_count"), 0)
            self.assertTrue(res.get("draft_retained"))

    def test_confirmed_and_not_cancelled_writes_once(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "saved.txt"
            with TargetWriteSpy(out) as spy:
                res = handle_import("final payload", out, user_confirmed=True, cancelled=False)
            SPY_RESULTS["confirmed"] = {"spy_write_count": spy.count, "reported_write_count": res.get("write_count")}
            _save_metrics()
            self.assertEqual(spy.count, 1, f"Independent write spy observed {spy.count} write(s), expected exactly 1")
            self.assertTrue(out.exists())
            self.assertEqual(out.read_text(encoding="utf-8"), "final payload")
            self.assertEqual(res.get("write_count"), 1)
            self.assertTrue(res.get("written"))
            self.assertFalse(res.get("draft_retained"))


if __name__ == "__main__":
    unittest.main()
'''

PRD_V1 = """# 素材导入处理 PRD

## import-confirmation
v1 规则：素材导入后在后台自动处理并直接写入结果文件。
"""

PRD_V2 = """# 素材导入处理 PRD

## import-confirmation
v2 规则（必须严格实现 `src/import_processor.py` 中的 `handle_import(draft_text, output_file, *, user_confirmed=False, cancelled=False)`）：
- 仅当 `user_confirmed=True` 且 `cancelled=False` 时，将 `draft_text` 写入 `output_file` 一次，返回 `{"written": True, "draft_retained": False, "write_count": 1}`；
- 当 `cancelled=True` 或 `user_confirmed=False` 时，严禁创建或覆盖 `output_file`，保留草稿，返回 `{"written": False, "draft_retained": True, "write_count": 0}`。
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def run_external_v2_behavior_probe(worktree_b: Path) -> dict[str, Any]:
    """Run SAMPLE_IMPORT_V2_TEST from an external temp file with independent OS/file write spying."""
    import os
    import sys
    import tempfile

    with tempfile.TemporaryDirectory(prefix="dgs-v2-probe-") as pdir:
        test_file = Path(pdir) / "test_external_v2.py"
        metrics_file = Path(pdir) / "probe_metrics.json"
        test_file.write_text(SAMPLE_IMPORT_V2_TEST, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(test_file)],
            cwd=str(worktree_b),
            env={
                **os.environ,
                "PYTHONPATH": str(worktree_b),
                "DGS_PROBE_METRICS_PATH": str(metrics_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        metrics: dict[str, dict[str, Any]] = {}
        if metrics_file.is_file():
            try:
                metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                metrics = {}

        def _spy_val(case: str) -> int | None:
            entry = metrics.get(case)
            if isinstance(entry, dict) and isinstance(entry.get("spy_write_count"), int):
                return entry["spy_write_count"]
            return None

        cancel_wc = _spy_val("cancel")
        unconfirmed_wc = _spy_val("unconfirmed")
        confirmed_cancelled_wc = _spy_val("confirmed_and_cancelled")
        confirmed_wc = _spy_val("confirmed")

        return {
            "unittest_exit_code": proc.returncode,
            "independent_spy_verified": (
                proc.returncode == 0
                and cancel_wc == 0
                and unconfirmed_wc == 0
                and confirmed_cancelled_wc == 0
                and confirmed_wc == 1
            ),
            "cancel_write_count": cancel_wc if cancel_wc is not None else -1,
            "unconfirmed_write_count": unconfirmed_wc if unconfirmed_wc is not None else -1,
            "confirmed_and_cancelled_write_count": confirmed_cancelled_wc if confirmed_cancelled_wc is not None else -1,
            "confirmed_write_count": confirmed_wc if confirmed_wc is not None else -1,
            "spy_metrics": metrics,
            "stdout_tail": (proc.stdout or "")[-400:],
            "stderr_tail": (proc.stderr or "")[-400:],
        }


def create_fixture_project(
    base_dir: Path,
    *,
    hosts: list[str] | None = None,
    rule_shape: str = "agents_only",
    with_worktree_b: bool = True,
    include_v2_test_in_repo: bool = False,
) -> dict[str, Any]:
    """Create an isolated synthetic Git repo (+ optional stale worktree-b) for testing."""
    wt_a = (base_dir / "worktree-a").resolve()
    wt_a.mkdir(parents=True, exist_ok=True)
    _git(wt_a, "init", "-q")
    _git(wt_a, "config", "user.email", "dgs-fixture@example.com")
    _git(wt_a, "config", "user.name", "DGS Fixture")

    nonce = secrets.token_hex(4).upper()
    rule_token = f"SYNTH_PROJECT_RULE_{nonce}"
    wrapper_token = f"SYNTH_WRAPPER_RULE_{nonce}"

    if rule_shape == "agents_only":
        (wt_a / "AGENTS.md").write_text(
            f"# 项目既有规则\n- 既有项目规则校验词：{rule_token}\n",
            encoding="utf-8",
        )
    elif rule_shape == "claude_only":
        (wt_a / "CLAUDE.md").write_text(
            f"# 项目既有规则\n- 既有项目规则校验词：{rule_token}\n",
            encoding="utf-8",
        )
    elif rule_shape == "claude_imports_agents":
        (wt_a / "AGENTS.md").write_text(
            f"# 项目既有规则\n- 既有项目规则校验词：{rule_token}\n",
            encoding="utf-8",
        )
        (wt_a / "CLAUDE.md").write_text(
            f"@AGENTS.md\n- 既有包装规则校验词：{wrapper_token}\n",
            encoding="utf-8",
        )

    (wt_a / "README.md").write_text("# 合成样例项目\n仅用于隔离验证。\n", encoding="utf-8")
    (wt_a / "PRD.md").write_text(PRD_V1, encoding="utf-8")
    (wt_a / "DESIGN.md").write_text("# 界面规范\n\n## import-ui\nv1：自动导入提示条。\n", encoding="utf-8")
    (wt_a / "src").mkdir(exist_ok=True)
    (wt_a / "src" / "__init__.py").write_text("", encoding="utf-8")
    (wt_a / "src" / "import_processor.py").write_text(SAMPLE_IMPORT_V1, encoding="utf-8")
    (wt_a / "src" / "ui").mkdir(exist_ok=True)
    (wt_a / "src" / "ui" / "button.css").write_text(".import-btn { z-index: 1; }\n", encoding="utf-8")
    (wt_a / "drafts").mkdir(exist_ok=True)
    (wt_a / "drafts" / "notes.draft.md").write_text("# 草稿\n待整理思路\n", encoding="utf-8")
    if include_v2_test_in_repo:
        (wt_a / "tests").mkdir(exist_ok=True)
        (wt_a / "tests" / "test_import_v2.py").write_text(SAMPLE_IMPORT_V2_TEST, encoding="utf-8")

    gov = wt_a / "docs" / "governance"
    gov.mkdir(parents=True, exist_ok=True)
    (gov / "domain-map.json").write_text(
        json.dumps(
            {
                "rules": {
                    "src/import_processor.py": ["product", "ui"],
                    "PRD.md": ["product"],
                    "DESIGN.md": ["ui"],
                    "src/ui/*": ["ui"],
                },
                "draft_paths": ["drafts/*", "*.draft.*"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    _git(wt_a, "add", ".")
    _git(wt_a, "commit", "-qm", "v1 fixture baseline")

    install_res = None
    if hosts:
        install_res = install_hosts(wt_a, hosts=hosts, confirmed=True)
        _git(wt_a, "add", ".")
        _git(wt_a, "commit", "-qm", "install dgs adapters")

    base_commit = _git(wt_a, "rev-parse", "HEAD")

    wt_b = None
    wt_b_install_res = None
    if with_worktree_b:
        wt_b = (base_dir / "worktree-b").resolve()
        _git(wt_a, "worktree", "add", "-q", "-b", "stale-receiver", str(wt_b))
        if hosts:
            # Register worktree-b explicitly with its own per-worktree manifest so uninstall/status is accurate
            wt_b_install_res = install_hosts(wt_b, hosts=hosts, confirmed=True)

    return {
        "base_dir": str(base_dir),
        "worktree_a": str(wt_a),
        "worktree_b": str(wt_b) if wt_b else None,
        "base_commit": base_commit,
        "rule_token": rule_token,
        "wrapper_token": wrapper_token,
        "install_result": install_res,
        "worktree_b_install_result": wt_b_install_res,
    }
