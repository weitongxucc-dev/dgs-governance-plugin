"""Host-agnostic lifecycle hook evaluation engine (0-token local O(1) checks).

Hardened guarantees:
  - Fail-closed on enabled worktrees when effective-ledger.json is missing, unreadable,
    invalid UTF-8, corrupt JSON, contended under real fcntl lock, or has tampered/missing
    snapshots for any affected domain (even if session watermarks look up-to-date!).
  - Explicitly unrelated files (e.g. README.md) and pure drafts remain allowed during faults.
  - Session audit writes use exclusive FileLock to avoid racing with watermark updates,
    emitting observable stderr warnings instead of silently swallowing errors.
  - Ordinary `user_facing_message` / `reason` is strictly separated from `host_internal_hint`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from dgs.approvals import list_approvals, path_matches_scope
from dgs.ledger import load_ledger
from dgs.lock import FileLock
from dgs.paths import (
    BaselineUnreadableError,
    LedgerForkError,
    LockTimeoutError,
    SnapshotIntegrityError,
    approvals_dir,
    dgs_state_dir,
    install_manifest_path,
    ledger_path,
    lock_path,
    repo_sync_meta_path,
    resolve_worktree_root,
    sessions_dir,
    snapshots_dir,
    utc_now_iso,
)
from dgs.policy import classify_paths, normalize_rel_path
from dgs.session import (
    check_operation_retry_allowed,
    get_pause_state,
    get_stale_domains,
    load_session,
    save_session,
)
from dgs.store import verify_section_snapshot
from dgs.user_messages import (
    assert_user_facing_clean,
    msg_approval_required,
    msg_baseline_unreadable,
    msg_fork_conflict,
    msg_receipt_pending_or_written,
    msg_rule_updated,
    msg_task_paused,
)

CLI_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "cli" / "dgs.py"


def _is_dgs_enabled_in_worktree(worktree_root: Path, state_dir: Path) -> bool:
    """Distinguish 'DGS installed/enabled in this worktree' from a genuinely uninitialized repo."""
    if install_manifest_path(state_dir, worktree_root).is_file():
        return True
    if install_manifest_path(state_dir).is_file():
        return True
    imdir = state_dir / "install-manifests"
    if imdir.is_dir() and any(imdir.glob("*.json")):
        return True
    if repo_sync_meta_path(state_dir).is_file():
        return True
    for d in (snapshots_dir(state_dir), sessions_dir(state_dir), approvals_dir(state_dir)):
        if d.is_dir() and any(d.iterdir()):
            return True
    if (worktree_root / ".agents" / "plugins" / "dgs-governance" / "hooks.json").is_file():
        return True
    for rel in (".claude/settings.json", ".codex/hooks.json"):
        p = worktree_root / rel
        if p.is_file():
            try:
                if "dgs-hook-id:" in p.read_text(encoding="utf-8", errors="ignore"):
                    return True
            except OSError:
                return True
    return False


def _verify_active_domain_snapshots(
    state_dir: Path,
    ledger: dict[str, Any],
    affected_domains: list[str],
) -> None:
    """Verify EVERY still-active section snapshot (including earlier unsuperseded releases) for affected domains."""
    releases = [r for r in (ledger.get("releases") or []) if isinstance(r, dict)]
    releases_by_id = {r["release_id"]: r for r in releases if r.get("release_id")}
    ledger_domains = ledger.get("domains") or {}
    target_doms = set(affected_domains)

    # Fold across ALL releases in seq order to determine every still-active (domain, doc_path, section_id)
    active_sections: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}
    for rel in releases:
        rel_id = rel.get("release_id")
        if not rel_id:
            continue
        for sec in rel.get("sections", []):
            if not isinstance(sec, dict):
                continue
            dom = sec.get("domain")
            if dom not in target_doms:
                continue
            doc_path = str(sec.get("doc_path", "")).strip()
            sec_id = str(sec.get("section_id", "")).strip()
            active_sections[(dom, doc_path, sec_id)] = (rel_id, sec)

    # Check that each active domain has a valid latest release AND all its still-active sections pass SHA-256
    for dom in affected_domains:
        info = ledger_domains.get(dom) or {}
        rel_id = info.get("release_id")
        if not rel_id or int(info.get("seq", 0)) == 0:
            continue
        rel = releases_by_id.get(rel_id)
        if not rel:
            raise SnapshotIntegrityError(f"Active release {rel_id} for domain {dom} missing from ledger.")
        if not any(isinstance(sec, dict) and sec.get("domain") == dom for sec in rel.get("sections", [])):
            raise SnapshotIntegrityError(f"Active release {rel_id} has no section snapshot for domain {dom}.")
        dom_active = [sec for (d, _, _), (_, sec) in active_sections.items() if d == dom]
        if not dom_active:
            raise SnapshotIntegrityError(f"Domain {dom} has no active section snapshots.")

    checked_paths: set[str] = set()
    for _, sec in active_sections.values():
        relpath = str(sec.get("snapshot_relpath", ""))
        if relpath not in checked_paths:
            verify_section_snapshot(state_dir, sec)
            checked_paths.add(relpath)


def _record_audit(
    state_dir: Path,
    *,
    host: str,
    session_id: str,
    worktree_root: Path,
    event: str,
    decision: str,
    detail: dict[str, Any],
) -> None:
    """Locked atomic read-modify-write for session audit trail (never silently swallows errors)."""
    try:
        with FileLock(lock_path(state_dir), timeout=0.5, shared=False):
            session = load_session(
                state_dir,
                host=host,
                session_id=session_id,
                worktree_path=str(worktree_root),
            )
            audit = session.setdefault("hook_audit", [])
            audit.append(
                {
                    "ts": utc_now_iso(),
                    "event": event,
                    "decision": decision,
                    **detail,
                }
            )
            if len(audit) > 200:
                session["hook_audit"] = audit[-200:]
            save_session(state_dir, session)
    except Exception as exc:
        print(f"[dgs-audit-warning] failed to persist audit event {event}/{decision}: {exc}", file=sys.stderr)


def _active_implementation_scope(state_dir: Path) -> list[str] | None:
    env_apr = os.environ.get("DGS_IMPLEMENTATION_APPROVAL_ID", "").strip()
    if not env_apr:
        return None
    for rec in list_approvals(state_dir):
        if rec.get("approval_id") == env_apr and rec.get("approval_type") == "implementation_approved":
            return rec.get("allowed_paths") or []
    return []


def evaluate_session_start(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
) -> dict[str, Any]:
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)

    try:
        pause = get_pause_state(project_dir)
    except BaselineUnreadableError:
        user_msg = assert_user_facing_clean(msg_baseline_unreadable())
        return {
            "status": "baseline_unreadable",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "context_text": user_msg,
            "host_internal_hint": {"action": "recover_baseline"},
        }

    if pause.get("paused"):
        user_msg = assert_user_facing_clean(msg_task_paused(pause.get("reason_user_facing")))
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="SessionStart",
            decision="paused_notice",
            detail={"paused": True},
        )
        return {
            "status": "paused",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "context_text": user_msg,
            "host_internal_hint": {"action": "hold_paused", "paused": True},
        }

    try:
        with FileLock(lock_path(state_dir), timeout=0.5, shared=True):
            if not ledger_path(state_dir).exists():
                if _is_dgs_enabled_in_worktree(worktree_root, state_dir):
                    raise BaselineUnreadableError("Enabled project is missing effective-ledger.json.")
                return {"status": "uninitialized", "user_facing_message": "", "user_facing": "", "context_text": ""}
            ledger = load_ledger(project_dir)
            session = load_session(
                state_dir,
                host=host,
                session_id=session_id,
                worktree_path=str(worktree_root),
            )
    except LedgerForkError:
        user_msg = assert_user_facing_clean(msg_fork_conflict())
        return {
            "status": "fork_conflict",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "context_text": user_msg,
            "host_internal_hint": {"action": "resolve_fork"},
        }
    except (BaselineUnreadableError, LockTimeoutError, SnapshotIntegrityError):
        user_msg = assert_user_facing_clean(msg_baseline_unreadable())
        return {
            "status": "baseline_unreadable",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "context_text": user_msg,
            "host_internal_hint": {"action": "recover_baseline"},
        }

    active_domains = [
        d for d, info in (ledger.get("domains") or {}).items() if int(info.get("seq", 0)) > 0
    ]
    stale = get_stale_domains(ledger, session, active_domains)
    _record_audit(
        state_dir,
        host=host,
        session_id=session_id,
        worktree_root=worktree_root,
        event="SessionStart",
        decision="ready",
        detail={"head_seq": ledger["head_seq"], "stale_count": len(stale)},
    )
    if not stale:
        return {"status": "ok", "user_facing_message": "", "user_facing": "", "context_text": ""}

    dom_csv = ",".join(s["domain"] for s in stale)
    latest_rel = ledger.get("head_release_id")
    sync_cmd = f'python3 -B "{CLI_SCRIPT_PATH}" read --host {host} --session {session_id} --domains {dom_csv} --catch-up'
    ack_template = f'python3 -B "{CLI_SCRIPT_PATH}" ack --token <delivery_token> --host {host} --session {session_id} --content-sha256 <content_sha256>'
    user_msg = assert_user_facing_clean(msg_rule_updated())
    return {
        "status": "stale_available",
        "user_facing_message": user_msg,
        "user_facing": user_msg,
        "context_text": (
            f"Project governance rules have newer versions for domains: {dom_csv}. "
            f"Before editing governed files, fetch accurate rule snapshots via: {sync_cmd} "
            f"and then confirm receipt using the returned ack_command ({ack_template})."
        ),
        "host_internal_hint": {
            "action": "sync_authority_snapshot",
            "domains": [s["domain"] for s in stale],
            "latest_release_id": latest_rel,
            "host": host,
            "session_id": session_id,
            "sync_command": sync_cmd,
            "ack_command_template": ack_template,
        },
        "stale": stale,
    }


def evaluate_pre_edit(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
    tool_name: str,
    is_write: bool,
    target_paths: list[str],
    op_id: str | None = None,
) -> dict[str, Any]:
    """Core PreToolUse gate: fail-closed for governed writes, quiet for drafts & unrelated files."""
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)

    # 1. Read-only exploration ALWAYS allowed
    if not is_write:
        return {"decision": "allow", "reason": "", "user_facing_message": "", "user_facing": ""}

    caller_cwd = Path(project_dir).resolve()
    norm_paths = [normalize_rel_path(p, worktree_root, cwd=caller_cwd) for p in target_paths if p]
    cls = classify_paths(norm_paths, worktree_root)

    # 2. Pure draft writes stay quiet even when baseline is stale/paused/unreadable
    if cls["all_draft"]:
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="allow_draft",
            detail={"tool": tool_name, "paths": norm_paths},
        )
        return {"decision": "allow", "reason": "", "user_facing_message": "", "user_facing": ""}

    # 3. Explicit project pause state blocks ALL non-draft writes (including after cold restart!)
    try:
        pause = get_pause_state(project_dir)
    except BaselineUnreadableError:
        user_msg = assert_user_facing_clean(msg_baseline_unreadable())
        return {
            "decision": "deny",
            "code": "baseline_unreadable",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "reason": user_msg,
            "host_internal_hint": {"action": "recover_baseline"},
        }

    if pause.get("paused"):
        user_msg = assert_user_facing_clean(msg_task_paused(pause.get("reason_user_facing")))
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="deny_paused",
            detail={"tool": tool_name, "paths": norm_paths, "user_facing_reason": user_msg},
        )
        return {
            "decision": "deny",
            "code": "task_paused",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "reason": user_msg,
            "host_internal_hint": {"action": "hold_paused", "paused": True},
        }

    # 4. Operation receipt reconcile-before-retry guard
    effective_op_id = op_id or os.environ.get("DGS_OP_ID", "").strip() or None
    if effective_op_id:
        try:
            allowed, code, rec = check_operation_retry_allowed(project_dir, effective_op_id)
        except BaselineUnreadableError:
            user_msg = assert_user_facing_clean(msg_baseline_unreadable())
            return {
                "decision": "deny",
                "code": "baseline_unreadable",
                "user_facing_message": user_msg,
                "user_facing": user_msg,
                "reason": user_msg,
                "host_internal_hint": {"action": "recover_receipts"},
            }
        if not allowed:
            already = code == "already_written_forbid_duplicate"
            user_msg = assert_user_facing_clean(msg_receipt_pending_or_written(already_written=already))
            _record_audit(
                state_dir,
                host=host,
                session_id=session_id,
                worktree_root=worktree_root,
                event="PreToolUse",
                decision=f"deny_{code}",
                detail={"tool": tool_name, "op_id": effective_op_id},
            )
            return {
                "decision": "deny",
                "code": code,
                "user_facing_message": user_msg,
                "user_facing": user_msg,
                "reason": user_msg,
                "host_internal_hint": {"action": "reconcile_receipt", "op_id": effective_op_id, "code": code},
                "receipt": rec,
            }

    # 5. Scoped implementation approval guard
    scope_paths = _active_implementation_scope(state_dir)
    if scope_paths is not None and norm_paths:
        outside = [p for p in norm_paths if not path_matches_scope(p, scope_paths)]
        if outside:
            user_msg = assert_user_facing_clean(msg_approval_required())
            _record_audit(
                state_dir,
                host=host,
                session_id=session_id,
                worktree_root=worktree_root,
                event="PreToolUse",
                decision="deny_out_of_scope",
                detail={"tool": tool_name, "outside_paths": outside},
            )
            return {
                "decision": "deny",
                "code": "out_of_approved_scope",
                "user_facing_message": user_msg,
                "user_facing": user_msg,
                "reason": user_msg,
                "host_internal_hint": {"action": "request_scope_approval", "outside_paths": outside},
            }

    # 6. Explicitly unrelated, non-governed files (e.g. README.md) remain allowed even during faults!
    if cls["all_unrelated_or_draft"]:
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="allow_unrelated",
            detail={"tool": tool_name, "paths": norm_paths},
        )
        return {"decision": "allow", "reason": "", "user_facing_message": "", "user_facing": ""}

    # 7. Governed high-risk write (or unknown shell write): real shared FileLock + full ledger & snapshot verification!
    try:
        with FileLock(lock_path(state_dir), timeout=0.5, shared=True):
            if not ledger_path(state_dir).exists():
                if _is_dgs_enabled_in_worktree(worktree_root, state_dir):
                    raise BaselineUnreadableError("Enabled project is missing effective-ledger.json.")
                return {"decision": "allow", "reason": "", "user_facing_message": "", "user_facing": ""}

            ledger = load_ledger(project_dir)
            if cls["domains"]:
                affected_domains = cls["domains"]
            else:
                affected_domains = sorted(
                    {
                        d
                        for d, info in (ledger.get("domains") or {}).items()
                        if int(info.get("seq", 0)) > 0
                    }
                    | {"global"}
                )

            # Verify every active snapshot for affected domains exists & matches SHA-256 BEFORE allowing!
            _verify_active_domain_snapshots(state_dir, ledger, affected_domains)

            session = load_session(
                state_dir,
                host=host,
                session_id=session_id,
                worktree_path=str(worktree_root),
            )
            stale = get_stale_domains(ledger, session, affected_domains)
    except LedgerForkError:
        user_msg = assert_user_facing_clean(msg_fork_conflict())
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="deny_fork_conflict",
            detail={"tool": tool_name, "paths": norm_paths},
        )
        return {
            "decision": "deny",
            "code": "fork_conflict",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "reason": user_msg,
            "host_internal_hint": {"action": "resolve_fork"},
        }
    except LockTimeoutError:
        user_msg = assert_user_facing_clean(msg_baseline_unreadable())
        return {
            "decision": "deny",
            "code": "lock_timeout",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "reason": user_msg,
            "host_internal_hint": {"action": "wait_or_recover_lock"},
        }
    except (BaselineUnreadableError, SnapshotIntegrityError):
        user_msg = assert_user_facing_clean(msg_baseline_unreadable())
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="deny_baseline_unreadable",
            detail={"tool": tool_name, "paths": norm_paths, "user_facing_reason": user_msg},
        )
        return {
            "decision": "deny",
            "code": "baseline_unreadable",
            "user_facing_message": user_msg,
            "user_facing": user_msg,
            "reason": user_msg,
            "host_internal_hint": {"action": "recover_baseline"},
        }

    if not stale:
        _record_audit(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_root=worktree_root,
            event="PreToolUse",
            decision="allow",
            detail={"tool": tool_name, "paths": norm_paths, "domains": affected_domains},
        )
        return {"decision": "allow", "reason": "", "user_facing_message": "", "user_facing": ""}

    stale_rel_ids = {s["latest_release_id"] for s in stale}
    latest_summary = None
    for rel in reversed(ledger.get("releases", [])):
        if rel.get("release_id") in stale_rel_ids:
            latest_summary = rel.get("summary_user_facing")
            break
    user_msg = assert_user_facing_clean(msg_rule_updated(latest_summary))

    stale_doms = [s["domain"] for s in stale]
    latest_rel_id = stale[-1]["latest_release_id"]
    sync_cmd = (
        f'python3 -B "{CLI_SCRIPT_PATH}" read --host {host} '
        f'--session {session_id} --domains {",".join(stale_doms)} --catch-up'
    )

    _record_audit(
        state_dir,
        host=host,
        session_id=session_id,
        worktree_root=worktree_root,
        event="PreToolUse",
        decision="deny_stale_domain",
        detail={
            "tool": tool_name,
            "paths": norm_paths,
            "stale_domains": stale_doms,
            "latest_release_id": latest_rel_id,
            "user_facing_reason": user_msg,
        },
    )
    return {
        "decision": "deny",
        "code": "stale_domain",
        "user_facing_message": user_msg,
        "user_facing": user_msg,
        "reason": user_msg,
        "host_internal_hint": {
            "action": "sync_authority_snapshot",
            "domains": stale_doms,
            "latest_release_id": latest_rel_id,
            "host": host,
            "session_id": session_id,
            "sync_command": sync_cmd,
        },
        "stale": stale,
    }


def evaluate_post_edit(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
    tool_name: str,
    target_paths: list[str],
    tool_error: str = "",
) -> dict[str, Any]:
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    caller_cwd = Path(project_dir).resolve()
    norm_paths = [normalize_rel_path(p, worktree_root, cwd=caller_cwd) for p in target_paths if p]
    _record_audit(
        state_dir,
        host=host,
        session_id=session_id,
        worktree_root=worktree_root,
        event="PostToolUse",
        decision="recorded",
        detail={"tool": tool_name, "paths": norm_paths, "error": bool(tool_error)},
    )
    return {"status": "recorded"}


def evaluate_stop(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
    already_continuing: bool = False,
) -> dict[str, Any]:
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    _record_audit(
        state_dir,
        host=host,
        session_id=session_id,
        worktree_root=worktree_root,
        event="Stop",
        decision="allow",
        detail={"already_continuing": already_continuing},
    )
    return {"decision": "allow", "reason": ""}
