"""Per-domain session watermarks, two-phase delivery-verified reads, single-use resume, and monotonic receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dgs import KNOWN_DOMAINS, RECEIPT_STATUSES, SCHEMA_VERSION
from dgs.approvals import consume_approval, verify_approval
from dgs.ledger import load_ledger
from dgs.lock import FileLock
from dgs.paths import (
    BaselineUnreadableError,
    DgsError,
    SnapshotIntegrityError,
    dgs_state_dir,
    generate_id,
    lock_path,
    pause_state_path,
    pending_reads_dir,
    receipts_path,
    resolve_worktree_root,
    sanitize_token,
    sessions_dir,
    sha256_bytes,
    utc_now_iso,
)
from dgs.store import atomic_write_json, read_json_checked, verify_section_snapshot
from dgs.user_messages import assert_user_facing_clean

CLI_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "cli" / "dgs.py"

LEGAL_RECEIPT_TRANSITIONS: dict[str | None, set[str]] = {
    None: {"pending_unknown", "reconciled_written", "reconciled_absent", "unverifiable"},
    "pending_unknown": {"pending_unknown", "reconciled_written", "reconciled_absent", "unverifiable"},
    "unverifiable": {"unverifiable", "reconciled_written", "reconciled_absent"},
    "reconciled_absent": {"pending_unknown", "reconciled_written", "reconciled_absent", "unverifiable"},
    # Terminal: once confirmed written on the external target, it can NEVER revert to absent or unknown!
    "reconciled_written": {"reconciled_written"},
}


def session_file_path(state_dir: Path, host: str, session_id: str) -> Path:
    fname = f"{sanitize_token(host)}-{sanitize_token(session_id)}.json"
    return sessions_dir(state_dir) / fname


def load_session(
    state_dir: Path,
    *,
    host: str,
    session_id: str,
    worktree_path: str = "",
    host_version: str = "",
) -> dict[str, Any]:
    path = session_file_path(state_dir, host, session_id)
    if path.is_file():
        try:
            data = read_json_checked(path)
            if isinstance(data.get("domain_watermarks"), dict):
                return data
        except Exception:
            pass

    return {
        "schema_version": SCHEMA_VERSION,
        "host": host,
        "host_version": host_version,
        "session_id": session_id,
        "worktree_path": worktree_path,
        "created_at": utc_now_iso(),
        "domain_watermarks": {},
        "hook_audit": [],
    }


def save_session(state_dir: Path, session: dict[str, Any]) -> Path:
    path = session_file_path(state_dir, session["host"], session["session_id"])
    atomic_write_json(path, session)
    return path


def get_stale_domains(
    ledger: dict[str, Any],
    session: dict[str, Any],
    domains: list[str],
) -> list[dict[str, Any]]:
    watermarks = session.get("domain_watermarks") or {}
    ledger_domains = ledger.get("domains") or {}
    stale: list[dict[str, Any]] = []
    for dom in sorted(set(domains)):
        info = ledger_domains.get(dom) or {"rev": "0", "seq": 0, "release_id": None}
        latest_seq = int(info.get("seq", 0))
        latest_rel = info.get("release_id")
        if latest_seq == 0 or not latest_rel:
            continue
        wm = watermarks.get(dom) or {}
        if int(wm.get("seq", 0)) != latest_seq or wm.get("release_id") != latest_rel:
            stale.append(
                {
                    "domain": dom,
                    "latest_seq": latest_seq,
                    "latest_rev": info.get("rev", "0"),
                    "latest_release_id": latest_rel,
                    "acked_seq": int(wm.get("seq", 0)),
                    "acked_release_id": wm.get("release_id"),
                }
            )
    return stale


def resolve_latest_session_id(state_dir: Path, host: str, worktree_root: Path) -> str:
    sdir = sessions_dir(state_dir)
    if not sdir.is_dir():
        return "default"
    prefix = f"{sanitize_token(host)}-"
    candidates: list[tuple[float, str]] = []
    wt_str = str(worktree_root.resolve())
    for p in sdir.glob(f"{prefix}*.json"):
        try:
            data = read_json_checked(p)
            sid = str(data.get("session_id") or "")
            if not sid:
                continue
            p_wt = str(Path(data.get("worktree_path") or "").resolve()) if data.get("worktree_path") else ""
            bonus = 1e12 if p_wt == wt_str else 0.0
            candidates.append((bonus + p.stat().st_mtime, sid))
        except Exception:
            continue
    if not candidates:
        return "default"
    candidates.sort(reverse=True)
    return candidates[0][1]


def fetch_from_authority(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
    release_id: str | None = None,
    domains: list[str] | None = None,
    catch_up: bool = False,
) -> dict[str, Any]:
    """Phase 1 of delivery-verified read: verify ALL snapshots and mint a pending delivery_token.

    CRITICAL (P1-5): Does NOT advance `domain_watermarks`! Watermarks only advance in
    `ack_delivery(...)` AFTER the full section bodies have actually been delivered.
    """
    state_dir = dgs_state_dir(project_dir)
    worktree_root = resolve_worktree_root(project_dir)

    with FileLock(lock_path(state_dir)):
        ledger = load_ledger(project_dir, verify_snapshots=False)
        if session_id in ("latest", "auto", ""):
            session_id = resolve_latest_session_id(state_dir, host, worktree_root)
        session = load_session(
            state_dir,
            host=host,
            session_id=session_id,
            worktree_path=str(worktree_root),
        )
        releases = ledger.get("releases") or []
        watermarks = session.get("domain_watermarks") or {}

        target_releases: list[dict[str, Any]] = []
        target_domains: set[str] = set()

        if release_id:
            match = [r for r in releases if r.get("release_id") == release_id]
            if not match:
                raise DgsError(f"Release not found in authority ledger: {release_id}")
            rel = match[0]
            if domains:
                requested = {d.strip() for d in domains if d.strip()}
                target_domains = requested & set(rel.get("domains_affected", []))
                if not target_domains:
                    raise DgsError(
                        f"Release {release_id} does not affect requested domains {sorted(requested)}."
                    )
            else:
                target_domains = set(rel.get("domains_affected", []))
            for r in releases:
                if r["seq"] <= rel["seq"]:
                    overlap = set(r.get("domains_affected", [])) & target_domains
                    if overlap and any(
                        int((watermarks.get(d) or {}).get("seq", 0)) < r["seq"]
                        for d in overlap
                    ):
                        target_releases.append(r)
            if rel not in target_releases:
                target_releases.append(rel)
        else:
            if domains:
                target_domains = {d.strip() for d in domains if d.strip()}
            else:
                target_domains = {
                    d
                    for d, info in (ledger.get("domains") or {}).items()
                    if int(info.get("seq", 0)) > 0
                }
            unknown = [d for d in target_domains if d not in KNOWN_DOMAINS]
            if unknown:
                raise DgsError(f"Unknown domain(s): {', '.join(unknown)}")
            for r in releases:
                overlap = set(r.get("domains_affected", [])) & target_domains
                if not overlap:
                    continue
                if catch_up or any(
                    int((watermarks.get(d) or {}).get("seq", 0)) < r["seq"]
                    for d in overlap
                ):
                    target_releases.append(r)

        folded_effective: dict[tuple[str, str, str], dict[str, Any]] = {}
        domain_pending_wm: dict[str, dict[str, Any]] = {}
        verified_at = utc_now_iso()

        for rel in target_releases:
            for sec in rel.get("sections", []):
                dom = sec.get("domain")
                if dom not in target_domains:
                    continue
                body = verify_section_snapshot(state_dir, sec)
                item = {
                    "seq": rel["seq"],
                    "release_id": rel["release_id"],
                    "release_type": rel.get("release_type", "publish"),
                    "supersedes_release_id": rel.get("supersedes_release_id"),
                    "domain": dom,
                    "doc_path": sec["doc_path"],
                    "section_id": sec["section_id"],
                    "content_sha256": sec["content_sha256"],
                    "source_ref": sec.get("source_ref"),
                    "summary_user_facing": rel.get("summary_user_facing"),
                    "retired_rules": rel.get("retired_rules", []),
                    "content": body,
                }
                key = (dom, sec["doc_path"], sec["section_id"])
                folded_effective[key] = item
                prev_dom = domain_pending_wm.get(dom)
                hashes = list(prev_dom["verified_section_hashes"]) if (prev_dom and prev_dom["seq"] == rel["seq"]) else []
                hashes.append(sec["content_sha256"])
                domain_pending_wm[dom] = {
                    "seq": rel["seq"],
                    "release_id": rel["release_id"],
                    "snapshot_verified_at": verified_at,
                    "verified_sha256": sec["content_sha256"],
                    "verified_section_hashes": hashes,
                }

        for rel in target_releases:
            for dom in rel.get("domains_affected", []):
                if dom in target_domains and dom not in domain_pending_wm:
                    raise SnapshotIntegrityError(
                        f"Release {rel['release_id']} affects domain '{dom}' but has no verified snapshot."
                    )

        # Also verify every still-active earlier section for target_domains to guarantee complete integrity
        active_all: dict[tuple[str, str, str], dict[str, Any]] = {}
        for rel in releases:
            for sec in rel.get("sections", []):
                dom = sec.get("domain")
                if dom in target_domains:
                    active_all[(dom, sec["doc_path"], sec["section_id"])] = sec
        for sec in active_all.values():
            verify_section_snapshot(state_dir, sec)

        effective_sections = list(folded_effective.values())
        canonical_delivery = json.dumps(
            sorted(
                [
                    {
                        "domain": s["domain"],
                        "doc_path": s["doc_path"],
                        "section_id": s["section_id"],
                        "content_sha256": s["content_sha256"],
                    }
                    for s in effective_sections
                ],
                key=lambda x: (x["domain"], x["doc_path"], x["section_id"]),
            ),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        delivery_content_sha256 = sha256_bytes(canonical_delivery.encode("utf-8"))

        delivery_token = generate_id("dlv")
        pending_record = {
            "delivery_token": delivery_token,
            "content_sha256": delivery_content_sha256,
            "host": host,
            "session_id": session_id,
            "worktree_path": str(worktree_root),
            "created_at": verified_at,
            "releases_processed": [r["release_id"] for r in target_releases],
            "domain_updates": domain_pending_wm,
        }
        atomic_write_json(pending_reads_dir(state_dir) / f"{delivery_token}.json", pending_record)
        ack_cmd = (
            f'python3 -B "{CLI_SCRIPT_PATH}" ack --token {delivery_token} '
            f'--host {host} --session {session_id} --content-sha256 {delivery_content_sha256}'
        )

        return {
            "status": "fetched_pending_ack",
            "watermarks_advanced": False,
            "delivery_token": delivery_token,
            "content_sha256": delivery_content_sha256,
            "ack_command": ack_cmd,
            "host": host,
            "session_id": session_id,
            "domains_fetched": sorted(domain_pending_wm.keys()),
            "releases_processed": [r["release_id"] for r in target_releases],
            "effective_sections": effective_sections,
            "domain_watermarks": watermarks,
        }


def ack_delivery(
    project_dir: Path | str,
    *,
    delivery_token: str,
    delivery_mode: str = "explicit_token_ack",
    host: str | None = None,
    session_id: str | None = None,
    content_sha256: str | None = None,
    require_content_sha256: bool = False,
) -> dict[str, Any]:
    """Phase 2 of delivery-verified read: verify token + content_sha256, atomically persist session FIRST, then return."""
    if not delivery_token or not delivery_token.strip():
        raise DgsError("delivery_token is required.")

    state_dir = dgs_state_dir(project_dir)
    worktree_root = resolve_worktree_root(project_dir)
    tok_path = pending_reads_dir(state_dir) / f"{sanitize_token(delivery_token)}.json"

    with FileLock(lock_path(state_dir)):
        if not tok_path.is_file():
            raise DgsError(f"Unknown or already-consumed delivery_token: {delivery_token}")
        pending = read_json_checked(tok_path)
        p_host = pending["host"]
        p_sid = pending["session_id"]
        expected_sha = pending.get("content_sha256")
        if host and host != p_host:
            raise DgsError(f"delivery_token host mismatch: expected {p_host}, got {host}.")
        if session_id and session_id not in ("latest", "auto") and session_id != p_sid:
            raise DgsError(f"delivery_token session mismatch: expected {p_sid}, got {session_id}.")
        if require_content_sha256 and (not isinstance(content_sha256, str) or not content_sha256.strip()):
            raise DgsError("content_sha256 is required to confirm delivery.")
        if content_sha256 is not None:
            if not expected_sha or content_sha256.strip() != expected_sha:
                raise DgsError(
                    f"delivery content_sha256 mismatch: expected {expected_sha}, got {content_sha256}."
                )

        session = load_session(
            state_dir,
            host=p_host,
            session_id=p_sid,
            worktree_path=str(worktree_root),
        )
        watermarks = session.get("domain_watermarks") or {}
        delivered_at = utc_now_iso()
        domains_acked: list[str] = []

        for dom, wm in (pending.get("domain_updates") or {}).items():
            prev_seq = int((watermarks.get(dom) or {}).get("seq", 0))
            if int(wm["seq"]) >= prev_seq:
                watermarks[dom] = {
                    **wm,
                    "acked_at": delivered_at,
                    "delivered_at": delivered_at,
                    "delivery_token": delivery_token,
                    "delivery_content_sha256": expected_sha,
                    "delivery_mode": delivery_mode,
                }
                domains_acked.append(dom)

        session["domain_watermarks"] = watermarks
        # Persist session atomically BEFORE deleting token or emitting acked confirmation!
        save_session(state_dir, session)
        tok_path.unlink(missing_ok=True)

        return {
            "status": "read_acked",
            "watermarks_advanced": True,
            "delivery_token": delivery_token,
            "content_sha256": expected_sha,
            "delivery_mode": delivery_mode,
            "host": p_host,
            "session_id": p_sid,
            "domains_acked": sorted(domains_acked),
            "releases_processed": pending.get("releases_processed", []),
            "domain_watermarks": watermarks,
        }


def read_from_authority(
    project_dir: Path | str,
    *,
    host: str,
    session_id: str,
    release_id: str | None = None,
    domains: list[str] | None = None,
    catch_up: bool = False,
) -> dict[str, Any]:
    """Direct in-process helper that fetches verified sections and acknowledges delivery immediately."""
    fetched = fetch_from_authority(
        project_dir,
        host=host,
        session_id=session_id,
        release_id=release_id,
        domains=domains,
        catch_up=catch_up,
    )
    acked = ack_delivery(
        project_dir,
        delivery_token=fetched["delivery_token"],
        content_sha256=fetched["content_sha256"],
        require_content_sha256=True,
        delivery_mode="in_process_verified",
    )
    return {
        **fetched,
        **acked,
        "effective_sections": fetched["effective_sections"],
    }


# ---------------------------------------------------------------------------
# Explicit Project Pause State (persists across cold restarts, single-use resume!)
# ---------------------------------------------------------------------------


def validate_pause_state_dict(data: Any, *, strict_runtime: bool = True) -> None:
    """Strictly validate pause_state schema and field types."""
    if not isinstance(data, dict):
        raise BaselineUnreadableError("pause_state must be a JSON object.")
    if "paused" not in data or not isinstance(data["paused"], bool):
        raise BaselineUnreadableError("pause_state.paused must be a boolean.")
    if strict_runtime:
        required_keys = (
            "paused",
            "reason_user_facing",
            "paused_at",
            "retained_drafts",
            "resumed_at",
            "resume_approval_id",
        )
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise BaselineUnreadableError(
                f"pause-state.json missing required field(s): {', '.join(missing)}."
            )
    for str_opt in ("reason_user_facing", "paused_at", "resumed_at", "resume_approval_id"):
        if str_opt in data and data[str_opt] is not None and not isinstance(data[str_opt], str):
            raise BaselineUnreadableError(f"pause_state.{str_opt} must be a string or null.")
    if "retained_drafts" in data:
        rd = data["retained_drafts"]
        if not isinstance(rd, list) or any(not isinstance(item, str) for item in rd):
            raise BaselineUnreadableError("pause_state.retained_drafts must be a list of strings.")
    if strict_runtime and data["paused"] is True:
        if not isinstance(data.get("reason_user_facing"), str) or not data["reason_user_facing"].strip():
            raise BaselineUnreadableError("Paused pause-state.json requires non-empty reason_user_facing.")
        if not isinstance(data.get("paused_at"), str) or not data["paused_at"].strip():
            raise BaselineUnreadableError("Paused pause-state.json requires non-empty paused_at.")


def get_pause_state(project_dir: Path | str) -> dict[str, Any]:
    state_dir = dgs_state_dir(project_dir)
    ppath = pause_state_path(state_dir)
    if not ppath.is_file():
        return {
            "paused": False,
            "reason_user_facing": None,
            "paused_at": None,
            "retained_drafts": [],
            "resumed_at": None,
            "resume_approval_id": None,
        }
    data = read_json_checked(ppath)
    validate_pause_state_dict(data, strict_runtime=True)
    return data


def pause_project(
    project_dir: Path | str,
    *,
    reason_user_facing: str,
    retained_drafts: list[str] | None = None,
) -> dict[str, Any]:
    assert_user_facing_clean(reason_user_facing)
    state_dir = dgs_state_dir(project_dir)
    with FileLock(lock_path(state_dir)):
        state = {
            "paused": True,
            "reason_user_facing": reason_user_facing.strip(),
            "paused_at": utc_now_iso(),
            "retained_drafts": list(retained_drafts or []),
            "resumed_at": None,
            "resume_approval_id": None,
        }
        atomic_write_json(pause_state_path(state_dir), state)
        return state


def resume_project(
    project_dir: Path | str,
    *,
    approval_id: str,
) -> dict[str, Any]:
    """Resume paused project using a single-use `resume_approved` record (consumed immediately)."""
    state_dir = dgs_state_dir(project_dir)
    with FileLock(lock_path(state_dir)):
        verify_approval(
            state_dir,
            approval_id,
            expected_type="resume_approved",
            require_unconsumed=True,
        )
        prev = get_pause_state(project_dir)
        state = {
            "paused": False,
            "reason_user_facing": prev.get("reason_user_facing"),
            "paused_at": prev.get("paused_at"),
            "retained_drafts": prev.get("retained_drafts", []),
            "resumed_at": utc_now_iso(),
            "resume_approval_id": approval_id,
        }
        atomic_write_json(pause_state_path(state_dir), state)
        consume_approval(
            state_dir,
            approval_id,
            consumed_by=f"resume:{prev.get('paused_at') or utc_now_iso()}",
        )
        return state


# ---------------------------------------------------------------------------
# Monotonic Operation Receipts (reconcile-before-retry state machine)
# ---------------------------------------------------------------------------


def load_receipts(project_dir: Path | str) -> dict[str, dict[str, Any]]:
    state_dir = dgs_state_dir(project_dir)
    rpath = receipts_path(state_dir)
    if not rpath.is_file():
        return {}
    data = read_json_checked(rpath)
    return data.get("receipts") if isinstance(data.get("receipts"), dict) else {}


def record_receipt(
    project_dir: Path | str,
    *,
    op_id: str,
    status: str,
    external_ref: str = "",
    write_count: int | None = None,
    note: str = "",
) -> dict[str, Any]:
    if status not in RECEIPT_STATUSES:
        raise DgsError(
            f"Unknown receipt status '{status}'. Allowed: {', '.join(RECEIPT_STATUSES)}"
        )
    if not op_id or not op_id.strip():
        raise DgsError("op_id is required.")

    state_dir = dgs_state_dir(project_dir)
    with FileLock(lock_path(state_dir)):
        rpath = receipts_path(state_dir)
        data = (
            read_json_checked(rpath)
            if rpath.is_file()
            else {"schema_version": SCHEMA_VERSION, "receipts": {}}
        )
        receipts = data.setdefault("receipts", {})
        clean_id = op_id.strip()
        prev = receipts.get(clean_id)
        prev_status = prev.get("status") if isinstance(prev, dict) else None
        allowed_next = LEGAL_RECEIPT_TRANSITIONS.get(prev_status, set())
        if status not in allowed_next:
            raise DgsError(
                f"Illegal operation receipt transition for '{clean_id}': {prev_status} -> {status}."
            )

        prev_wc = int(prev.get("write_count", 0)) if isinstance(prev, dict) else 0
        if write_count is not None:
            if write_count < prev_wc:
                raise DgsError(
                    f"Operation receipt write_count cannot decrease ({prev_wc} -> {write_count}) for '{clean_id}'."
                )
            new_wc = int(write_count)
        else:
            new_wc = prev_wc

        now = utc_now_iso()
        history = list(prev.get("history") or []) if isinstance(prev, dict) else []
        history.append(
            {
                "from_status": prev_status,
                "to_status": status,
                "write_count": new_wc,
                "external_ref": external_ref.strip() or (prev.get("external_ref", "") if isinstance(prev, dict) else ""),
                "note": note.strip(),
                "at": now,
            }
        )
        entry = {
            "op_id": clean_id,
            "status": status,
            "external_ref": external_ref.strip() or (prev.get("external_ref", "") if isinstance(prev, dict) else ""),
            "write_count": new_wc,
            "note": note.strip(),
            "updated_at": now,
            "history": history,
        }
        receipts[clean_id] = entry
        atomic_write_json(rpath, data)
        return entry


def check_operation_retry_allowed(
    project_dir: Path | str,
    op_id: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    receipts = load_receipts(project_dir)
    rec = receipts.get(op_id)
    if rec is None:
        return True, "new_operation", None
    status = rec.get("status")
    if status == "reconciled_absent":
        return True, "reconciled_absent_retry_allowed", rec
    if status == "reconciled_written":
        return False, "already_written_forbid_duplicate", rec
    if status == "unverifiable":
        return False, "unverifiable_forbid_blind_retry", rec
    return False, "pending_unknown_must_reconcile_first", rec
