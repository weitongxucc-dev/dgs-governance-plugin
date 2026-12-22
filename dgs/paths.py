"""Path resolution anchored on git-common-dir for single-authority worktree sync."""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
import secrets
import subprocess
from pathlib import Path


class DgsError(Exception):
    """Base error for DGS runtime operations."""


class DgsNotGitRepoError(DgsError):
    """Raised when a target directory is not inside a Git repository."""


class BaselineUnreadableError(DgsError):
    """Raised when the single runtime authority ledger cannot be read or parsed."""


class LedgerForkError(DgsError):
    """Raised when release history diverges (same seq with different release_id or broken chain)."""


class SnapshotIntegrityError(DgsError):
    """Raised when a release snapshot is missing or fails SHA-256 verification."""


class LockTimeoutError(DgsError):
    """Raised when acquiring the local concurrency file lock times out."""


class ApprovalError(DgsError):
    """Raised when a required structured approval record is missing or insufficient."""


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_id(prefix: str) -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d%H%M%S%f")
    return f"{prefix}_{stamp}_{secrets.token_hex(4)}"


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def _run_git(project_dir: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise DgsNotGitRepoError(
            f"Directory is not a Git repository: {project_dir}"
        )
    return proc.stdout.strip()


def resolve_git_common_dir(project_dir: Path | str) -> Path:
    base = Path(project_dir).resolve()
    raw = _run_git(base, ["rev-parse", "--git-common-dir"])
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (base / candidate).resolve()
    else:
        candidate = candidate.resolve()
    return candidate


def resolve_worktree_root(project_dir: Path | str) -> Path:
    base = Path(project_dir).resolve()
    return Path(_run_git(base, ["rev-parse", "--show-toplevel"])).resolve()


def resolve_git_ref(project_dir: Path | str) -> str:
    base = Path(project_dir).resolve()
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(base),
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip() or "detached"
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(base),
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip() or "unborn"
    return f"{branch}@{sha}"


def git_blob_sha(project_dir: Path | str, content: bytes) -> str:
    header = f"blob {len(content)}\0".encode("utf-8")
    return "sha1:" + hashlib.sha1(header + content).hexdigest()


def dgs_state_dir(project_dir: Path | str) -> Path:
    return resolve_git_common_dir(project_dir) / "dgs"


def ledger_path(state_dir: Path) -> Path:
    return state_dir / "effective-ledger.json"


def snapshots_dir(state_dir: Path) -> Path:
    return state_dir / "snapshots"


def sessions_dir(state_dir: Path) -> Path:
    return state_dir / "sessions"


def approvals_dir(state_dir: Path) -> Path:
    return state_dir / "approvals"


def install_manifest_path(state_dir: Path, worktree_root: Path | None = None) -> Path:
    """Return per-worktree install manifest path (prevents multi-worktree uninstall clobbering)."""
    if worktree_root is not None:
        wt_hash = hashlib.sha256(str(worktree_root.resolve()).encode("utf-8")).hexdigest()[:12]
        return state_dir / "install-manifests" / f"{wt_hash}.json"
    return state_dir / "install-manifest.json"


def pending_reads_dir(state_dir: Path) -> Path:
    return state_dir / "pending-reads"


def repo_sync_meta_path(state_dir: Path) -> Path:
    return state_dir / "repo-sync-meta.json"


def pause_state_path(state_dir: Path) -> Path:
    return state_dir / "pause-state.json"


def receipts_path(state_dir: Path) -> Path:
    return state_dir / "receipts.json"


def lock_path(state_dir: Path) -> Path:
    return state_dir / ".dgs.lock"


def fault_backup_dir(state_dir: Path) -> Path:
    return state_dir / ".fault-backup"


def repo_decisions_path(worktree_root: Path) -> Path:
    return worktree_root / "docs" / "governance" / "decisions.json"


def repo_approvals_evidence_dir(worktree_root: Path) -> Path:
    return worktree_root / "docs" / "governance" / "evidence" / "approvals"


def sanitize_token(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip())
    return cleaned[:120] or "default"
