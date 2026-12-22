"""Structured approval records with target digest binding, single-use consumption, and sanitized evidence."""

from __future__ import annotations

import fnmatch
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from dgs import APPROVAL_TYPES
from dgs.paths import (
    ApprovalError,
    approvals_dir,
    generate_id,
    repo_approvals_evidence_dir,
    sha256_bytes,
    sha256_text,
    utc_now_iso,
)
from dgs.store import atomic_write_json, read_json_checked


def compute_publish_target_digest(
    domains: list[str],
    sections: list[dict[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 digest binding both affected domains and exact section contents."""
    clean_domains = sorted({str(d).strip() for d in (domains or []) if str(d).strip()})
    norm_sections = sorted(
        [
            {
                "domain": str(s.get("domain", "")).strip(),
                "doc_path": str(s.get("doc_path", "")).strip().replace("\\", "/"),
                "section_id": str(s.get("section_id", "")).strip(),
                "content_sha256": sha256_bytes(str(s.get("content", "")).encode("utf-8")),
            }
            for s in (sections or [])
            if isinstance(s, dict)
        ],
        key=lambda x: (x["domain"], x["doc_path"], x["section_id"]),
    )
    canonical = json.dumps(
        {"domains": clean_domains, "sections": norm_sections},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256_bytes(canonical.encode("utf-8"))


def assert_approval_writable(state_dir: Path, approval_id: str) -> None:
    """Pre-flight check ensuring approvals directory can atomically persist consumption."""
    adir = approvals_dir(state_dir)
    if not adir.is_dir():
        raise ApprovalError(f"Approvals directory missing: {adir}")
    target = adir / f"{approval_id.strip()}.json"
    if not target.is_file():
        raise ApprovalError(f"Approval record not found: {approval_id}")
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".dgs-apr-check-", dir=str(adir))
        os.close(fd)
        Path(tmp_name).unlink(missing_ok=True)
    except OSError as exc:
        raise ApprovalError(
            f"Approvals directory is not writable; refusing commit to preserve consistency: {exc}"
        ) from exc


def create_approval(
    state_dir: Path,
    *,
    approval_type: str,
    actor: str,
    source_ref: str,
    allowed_paths: list[str] | None = None,
    scope_summary: str = "",
    prototype_approval_id: str | None = None,
    target_digest: str | None = None,
    target_domains: list[str] | None = None,
    target_sections: list[dict[str, Any]] | None = None,
    reusable: bool = False,
    notes: str = "",
) -> dict[str, Any]:
    if approval_type not in APPROVAL_TYPES:
        raise ApprovalError(
            f"Unknown approval_type '{approval_type}'. Allowed: {', '.join(APPROVAL_TYPES)}"
        )
    if not actor or not actor.strip():
        raise ApprovalError("Approval actor is required.")
    if not source_ref or not source_ref.strip():
        raise ApprovalError("Approval source_ref is required.")

    if approval_type == "implementation_approved" and allowed_paths is not None:
        if not isinstance(allowed_paths, list) or not all(
            isinstance(p, str) and p.strip() for p in allowed_paths
        ):
            raise ApprovalError("allowed_paths must be a list of non-empty path patterns.")

    if prototype_approval_id:
        proto = load_approval(state_dir, prototype_approval_id)
        if proto.get("approval_type") != "prototype_approved":
            raise ApprovalError(
                f"prototype_approval_id '{prototype_approval_id}' is not a prototype_approved record."
            )

    clean_domains = (
        sorted({str(d).strip() for d in target_domains if str(d).strip()})
        if target_domains
        else None
    )
    resolved_digest = (
        target_digest.strip()
        if isinstance(target_digest, str) and target_digest.strip()
        else None
    )
    if resolved_digest is None and clean_domains and target_sections:
        resolved_digest = compute_publish_target_digest(clean_domains, target_sections)

    if approval_type == "publish_approved":
        if not resolved_digest or not resolved_digest.startswith("sha256:") or len(resolved_digest) <= len("sha256:"):
            raise ApprovalError(
                "publish_approved requires a valid sha256 target_digest (or target_domains + target_sections) bound to the release content."
            )

    approval_id = generate_id("apr")
    record: dict[str, Any] = {
        "approval_id": approval_id,
        "approval_type": approval_type,
        "actor": actor.strip(),
        "source_ref": source_ref.strip(),
        "allowed_paths": list(allowed_paths or []),
        "scope_summary": scope_summary.strip(),
        "prototype_approval_id": prototype_approval_id,
        "target_digest": resolved_digest,
        "target_domains": clean_domains,
        "reusable": bool(reusable) and approval_type != "resume_approved",
        "consumed_at": None,
        "consumed_by": None,
        "notes": notes.strip(),
        "approved_at": utc_now_iso(),
    }
    target = approvals_dir(state_dir) / f"{approval_id}.json"
    atomic_write_json(target, record)
    return record


def load_approval(state_dir: Path, approval_id: str) -> dict[str, Any]:
    if not isinstance(approval_id, str) or not approval_id.strip():
        raise ApprovalError("Missing approval_id.")
    path = approvals_dir(state_dir) / f"{approval_id.strip()}.json"
    if not path.is_file():
        raise ApprovalError(f"Approval record not found: {approval_id}")
    try:
        record = read_json_checked(path)
    except Exception as exc:
        raise ApprovalError(f"Approval record unreadable: {approval_id}") from exc
    if record.get("approval_id") != approval_id.strip():
        raise ApprovalError("Approval record ID mismatch.")
    return record


def list_approvals(state_dir: Path) -> list[dict[str, Any]]:
    adir = approvals_dir(state_dir)
    if not adir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for item in sorted(adir.glob("*.json")):
        try:
            records.append(read_json_checked(item))
        except Exception:
            continue
    return records


def path_matches_scope(rel_path: str, allowed_paths: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    for pat in allowed_paths:
        norm_pat = pat.replace("\\", "/").lstrip("./")
        if norm == norm_pat or fnmatch.fnmatch(norm, norm_pat):
            return True
        if norm_pat.endswith("/") and norm.startswith(norm_pat):
            return True
    return False


def verify_approval(
    state_dir: Path,
    approval_id: str,
    *,
    expected_type: str,
    target_paths: list[str] | None = None,
    target_digest: str | None = None,
    target_domains: list[str] | None = None,
    require_unconsumed: bool = True,
) -> dict[str, Any]:
    record = load_approval(state_dir, approval_id)
    actual_type = record.get("approval_type")
    if actual_type != expected_type:
        raise ApprovalError(
            f"Approval '{approval_id}' has type '{actual_type}', expected '{expected_type}'."
        )
    if require_unconsumed and not record.get("reusable") and record.get("consumed_at"):
        raise ApprovalError(
            f"Approval '{approval_id}' was already consumed at {record.get('consumed_at')} ({record.get('consumed_by')})."
        )
    bound_digest = record.get("target_digest")
    if expected_type == "publish_approved":
        if not isinstance(bound_digest, str) or not bound_digest.startswith("sha256:") or len(bound_digest) <= len("sha256:"):
            raise ApprovalError(
                f"Publish approval '{approval_id}' is missing required target_digest binding."
            )
        if not target_digest or bound_digest != target_digest:
            raise ApprovalError(
                f"Approval '{approval_id}' target_digest mismatch: bound to {bound_digest}, got {target_digest}."
            )
    elif bound_digest:
        if not target_digest or bound_digest != target_digest:
            raise ApprovalError(
                f"Approval '{approval_id}' target_digest mismatch: bound to {bound_digest}, got {target_digest}."
            )
    bound_domains = record.get("target_domains")
    if isinstance(bound_domains, list) and bound_domains:
        req_doms = sorted({str(d).strip() for d in (target_domains or []) if str(d).strip()})
        exp_doms = sorted({str(d).strip() for d in bound_domains if str(d).strip()})
        if req_doms != exp_doms:
            raise ApprovalError(
                f"Approval '{approval_id}' target_domains mismatch: bound to {exp_doms}, got {req_doms}."
            )
    if expected_type == "implementation_approved" and target_paths:
        allowed = record.get("allowed_paths") or []
        if not allowed:
            raise ApprovalError(
                f"Approval '{approval_id}' does not declare allowed_paths scope."
            )
        outside = [p for p in target_paths if not path_matches_scope(p, allowed)]
        if outside:
            raise ApprovalError(
                f"Target path(s) outside approved scope: {', '.join(outside)}"
            )
    return record


def consume_approval(state_dir: Path, approval_id: str, *, consumed_by: str) -> dict[str, Any]:
    """Mark a single-use approval as consumed so it cannot be replayed on later pauses/releases."""
    record = load_approval(state_dir, approval_id)
    if record.get("reusable"):
        return record
    record["consumed_at"] = utc_now_iso()
    record["consumed_by"] = consumed_by
    target = approvals_dir(state_dir) / f"{record['approval_id']}.json"
    atomic_write_json(target, record)
    return record


def export_sanitized_approval_evidence(
    worktree_root: Path,
    *,
    release_id: str,
    seq: int,
    approval_record: dict[str, Any],
    domains_affected: list[str],
    sections_meta: list[dict[str, Any]],
) -> Path:
    """Write sanitized, VCS-safe approval evidence with zero local paths or secrets."""
    ev_dir = repo_approvals_evidence_dir(worktree_root)
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_path = ev_dir / f"{release_id}.json"

    sanitized_actor = approval_record.get("actor", "owner")
    actor_hash = sha256_text(str(sanitized_actor))
    source_ref = str(approval_record.get("source_ref", ""))
    if "/" in source_ref and (source_ref.startswith("/") or "~" in source_ref):
        source_ref = "redacted-local-ref:" + sha256_text(source_ref)[:19]

    evidence = {
        "schema_version": "2.0",
        "release_id": release_id,
        "seq": seq,
        "approval_id": approval_record["approval_id"],
        "approval_type": approval_record["approval_type"],
        "actor_role": "authorized-approver",
        "actor_fingerprint": actor_hash[:23],
        "source_ref": source_ref,
        "approved_at": approval_record.get("approved_at"),
        "scope_summary": approval_record.get("scope_summary", ""),
        "domains_affected": list(domains_affected),
        "section_hashes": [
            {
                "domain": s.get("domain"),
                "doc_path": s.get("doc_path"),
                "section_id": s.get("section_id"),
                "content_sha256": s.get("content_sha256"),
            }
            for s in sections_meta
        ],
    }
    atomic_write_json(ev_path, evidence)
    return ev_path
