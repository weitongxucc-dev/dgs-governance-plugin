"""Single controlled runtime ledger, atomic commit point, repo sync, and recovery."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from dgs import KNOWN_DOMAINS, SCHEMA_VERSION
from dgs.approvals import (
    assert_approval_writable,
    compute_publish_target_digest,
    consume_approval,
    export_sanitized_approval_evidence,
    verify_approval,
)
from dgs.lock import FileLock
from dgs.paths import (
    ApprovalError,
    BaselineUnreadableError,
    DgsError,
    LedgerForkError,
    approvals_dir,
    dgs_state_dir,
    generate_id,
    git_blob_sha,
    install_manifest_path,
    ledger_path,
    lock_path,
    repo_decisions_path,
    repo_sync_meta_path,
    resolve_git_ref,
    resolve_worktree_root,
    sanitize_token,
    sessions_dir,
    sha256_bytes,
    snapshots_dir,
    utc_now_iso,
)
from dgs.store import (
    atomic_write_bytes,
    atomic_write_json,
    detect_ledger_fork,
    read_json_checked,
    validate_ledger_integrity,
)
from dgs.user_messages import assert_user_facing_clean


def _has_existing_dgs_enablement(worktree_root: Path, state_dir: Path) -> bool:
    """Detect whether DGS was previously enabled/initialized in this repo or worktree."""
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


def init_ledger(
    project_dir: Path | str,
    *,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Initialize effective-ledger.json idempotently without overwriting existing state.

    Refuses to silently mint a new project_id / seq=0 when DGS is already enabled in the
    project/worktree but effective-ledger.json is missing (requires controlled `dgs recover`).
    """
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    lpath = ledger_path(state_dir)
    with FileLock(lock_path(state_dir)):
        if lpath.exists():
            existing = read_json_checked(lpath)
            validate_ledger_integrity(existing)
            return existing

        if _has_existing_dgs_enablement(worktree_root, state_dir):
            raise BaselineUnreadableError(
                "DGS is already enabled in this project/worktree, but effective-ledger.json is missing. "
                "Refusing to reset project identity; run `dgs recover --from-ref <trusted_ref>`."
            )

        pid = project_id or generate_id("proj")
        baseline = {
            "schema_version": SCHEMA_VERSION,
            "project_id": pid,
            "created_at": utc_now_iso(),
            "head_seq": 0,
            "head_release_id": None,
            "repo_sync_state": "synced",
            "repo_sync_last_error": None,
            "domains": {
                d: {"rev": "0", "seq": 0, "release_id": None}
                for d in KNOWN_DOMAINS
            },
            "releases": [],
        }
        atomic_write_json(lpath, baseline)
        return baseline


def load_ledger(
    project_dir: Path | str,
    *,
    verify_snapshots: bool = False,
) -> dict[str, Any]:
    state_dir = dgs_state_dir(project_dir)
    lpath = ledger_path(state_dir)
    if not lpath.exists():
        raise BaselineUnreadableError("Governance baseline ledger has not been initialized.")
    ledger = read_json_checked(lpath)
    validate_ledger_integrity(
        ledger,
        state_dir=state_dir,
        verify_snapshots=verify_snapshots,
    )
    return ledger


def _git_object_bytes(worktree_root: Path, spec: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "show", spec],
        cwd=str(worktree_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _load_last_repo_sync_sha(state_dir: Path) -> str | None:
    mpath = repo_sync_meta_path(state_dir)
    if not mpath.is_file():
        return None
    try:
        data = read_json_checked(mpath)
        val = data.get("last_repo_sync_sha256")
        return val if isinstance(val, str) and val.startswith("sha256:") else None
    except Exception:
        return None


def _save_last_repo_sync_sha(state_dir: Path, sha: str | None, *, project_id: str | None = None) -> None:
    payload: dict[str, Any] = {
        "last_repo_sync_sha256": sha,
        "updated_at": utc_now_iso(),
    }
    if project_id:
        payload["project_id"] = project_id
    atomic_write_json(repo_sync_meta_path(state_dir), payload)


def _known_project_id(state_dir: Path) -> str | None:
    mpath = repo_sync_meta_path(state_dir)
    if mpath.is_file():
        try:
            pid = read_json_checked(mpath).get("project_id")
            if isinstance(pid, str) and pid.strip():
                return pid.strip()
        except Exception:
            pass
    imdir = state_dir / "install-manifests"
    if imdir.is_dir():
        for p in sorted(imdir.glob("*.json")):
            try:
                pid = read_json_checked(p).get("project_id")
                if isinstance(pid, str) and pid.strip():
                    return pid.strip()
            except Exception:
                continue
    return None


def _check_repo_decisions_target_conflict(worktree_root: Path, state_dir: Path) -> dict[str, Any] | None:
    """Detect staged, unstaged, or externally modified changes in docs/governance/decisions.json.

    Never overwrites user changes in working tree or git index.
    """
    rel = "docs/governance/decisions.json"
    target = repo_decisions_path(worktree_root)
    last_sha = _load_last_repo_sync_sha(state_dir)

    proc = subprocess.run(
        ["git", "status", "--porcelain", "--", rel],
        cwd=str(worktree_root),
        capture_output=True,
        text=True,
        check=False,
    )
    porcelain = proc.stdout.strip()
    worktree_sha = sha256_bytes(target.read_bytes()) if target.is_file() else None
    index_bytes = _git_object_bytes(worktree_root, f":{rel}")
    head_bytes = _git_object_bytes(worktree_root, f"HEAD:{rel}")
    index_sha = sha256_bytes(index_bytes) if index_bytes is not None else None
    head_sha = sha256_bytes(head_bytes) if head_bytes is not None else None

    if porcelain:
        # Allow ONLY when the dirty entry is strictly the untouched DGS-generated file from last sync
        # (neither index nor working tree diverged from last_sha / head_sha).
        worktree_matches_last = last_sha is not None and worktree_sha == last_sha
        index_safe = (
            index_sha is None
            or index_sha == head_sha
            or (last_sha is not None and index_sha == last_sha)
        )
        if not (worktree_matches_last and index_safe):
            return {
                "path": rel,
                "porcelain": porcelain,
                "last_repo_sync_sha256": last_sha,
                "worktree_sha256": worktree_sha,
                "index_sha256": index_sha,
                "head_sha256": head_sha,
                "reason": "Target docs/governance/decisions.json has staged or unstaged user changes; refusing to overwrite.",
            }
    elif target.is_file() and last_sha is not None and worktree_sha != last_sha:
        # Committed external modification outside DGS sync (e.g. manual edit or divergent branch copy)
        if head_sha != last_sha:
            return {
                "path": rel,
                "porcelain": "",
                "last_repo_sync_sha256": last_sha,
                "worktree_sha256": worktree_sha,
                "index_sha256": index_sha,
                "head_sha256": head_sha,
                "reason": "Target docs/governance/decisions.json content differs from last_repo_sync_sha256; refusing to overwrite.",
            }
    return None


def _build_repo_backup_payload(state_dir: Path, ledger: dict[str, Any]) -> dict[str, Any]:
    """Build portable repo backup including embedded snapshot texts for controlled recovery."""
    embedded_snapshots: dict[str, dict[str, Any]] = {}
    for rel in ledger.get("releases", []):
        for sec in rel.get("sections", []):
            relpath = sec.get("snapshot_relpath")
            if relpath:
                p = state_dir / relpath
                if p.is_file():
                    embedded_snapshots[relpath] = {
                        "content": p.read_text(encoding="utf-8"),
                        "content_sha256": sec.get("content_sha256"),
                    }
    return {
        "schema_version": SCHEMA_VERSION,
        "backup_generated_at": utc_now_iso(),
        "ledger": ledger,
        "snapshots": embedded_snapshots,
    }


def publish_release(
    project_dir: Path | str,
    *,
    domains: list[str],
    sections: list[dict[str, Any]],
    approval_id: str,
    summary_user_facing: str,
    host: str = "cli",
    release_type: str = "publish",
    supersedes_release_id: str | None = None,
    retired_rules: list[str] | None = None,
    simulate_repo_sync_fail: bool = False,
) -> dict[str, Any]:
    """Publish or retract a decision release using effective-ledger.json as the single commit point.

    Each item in `sections` requires:
      - domain: str
      - doc_path: str (repo-relative path)
      - section_id: str
      - content: str (exact text of the affected section)
    """
    if release_type == "revoke":
        release_type = "retract"
    if release_type not in ("publish", "retract"):
        raise DgsError(f"Unsupported release_type: {release_type}")

    clean_domains = sorted({d.strip() for d in domains if d.strip()})
    if not clean_domains:
        raise DgsError("At least one affected domain is required.")
    unknown = [d for d in clean_domains if d not in KNOWN_DOMAINS]
    if unknown:
        raise DgsError(f"Unknown domain(s): {', '.join(unknown)}")
    if not sections:
        raise DgsError("At least one section snapshot is required for publishing.")

    # Pre-validate ALL sections and enforce full coverage of EVERY declared domain BEFORE touching state
    covered_domains: set[str] = set()
    pre_seen_keys: set[tuple[str, str, str]] = set()
    for idx, sec in enumerate(sections):
        if not isinstance(sec, dict):
            raise DgsError(f"Section at index {idx} must be an object.")
        dom = str(sec.get("domain", "")).strip()
        if dom not in clean_domains:
            raise DgsError(
                f"Section domain '{dom}' not in declared domains {clean_domains}."
            )
        doc_path = str(sec.get("doc_path", "")).strip().replace("\\", "/")
        section_id = str(sec.get("section_id", f"section-{idx+1}")).strip()
        content = sec.get("content")
        if not doc_path or not isinstance(content, str) or not content.strip():
            raise DgsError("Each section must provide doc_path and non-empty content.")
        sec_key = (dom, doc_path, section_id)
        if sec_key in pre_seen_keys:
            raise DgsError(
                f"Duplicate section in release: domain={dom}, doc_path={doc_path}, section_id={section_id}."
            )
        pre_seen_keys.add(sec_key)
        covered_domains.add(dom)

    missing_domains = [d for d in clean_domains if d not in covered_domains]
    if missing_domains:
        raise DgsError(
            f"Declared domain(s) missing valid section content: {', '.join(missing_domains)}."
        )

    assert_user_facing_clean(summary_user_facing)

    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    lpath = ledger_path(state_dir)

    with FileLock(lock_path(state_dir)):
        if lpath.exists():
            ledger = read_json_checked(lpath)
            validate_ledger_integrity(ledger)
        else:
            if _has_existing_dgs_enablement(worktree_root, state_dir):
                raise BaselineUnreadableError(
                    "DGS is already enabled in this project, but effective-ledger.json is missing; recover first."
                )
            ledger = {
                "schema_version": SCHEMA_VERSION,
                "project_id": generate_id("proj"),
                "created_at": utc_now_iso(),
                "head_seq": 0,
                "head_release_id": None,
                "repo_sync_state": "synced",
                "repo_sync_last_error": None,
                "domains": {
                    d: {"rev": "0", "seq": 0, "release_id": None}
                    for d in KNOWN_DOMAINS
                },
                "releases": [],
            }

        # Reconcile ledger-recorded approval usage so a previously failed consume_approval can NEVER be replayed
        for prev_rel in ledger.get("releases", []):
            ev = prev_rel.get("approval_evidence") or {}
            if ev.get("approval_id") == approval_id:
                try:
                    consume_approval(state_dir, approval_id, consumed_by=f"release:{prev_rel['release_id']}")
                except Exception:
                    pass
                raise ApprovalError(
                    f"Approval '{approval_id}' was already consumed by committed release {prev_rel['release_id']}."
                )

        sections_digest = compute_publish_target_digest(clean_domains, sections)

        approval = verify_approval(
            state_dir,
            approval_id,
            expected_type="publish_approved",
            target_digest=sections_digest,
            target_domains=clean_domains,
            require_unconsumed=True,
        )
        # Pre-flight check: refuse to commit ledger if approvals directory cannot persist consumption!
        assert_approval_writable(state_dir, approval["approval_id"])

        if release_type == "retract":
            if not supersedes_release_id:
                raise DgsError("Retracting a release requires supersedes_release_id.")
            known_ids = {r["release_id"] for r in ledger["releases"]}
            if supersedes_release_id not in known_ids:
                raise DgsError(
                    f"Cannot retract unknown release_id: {supersedes_release_id}"
                )

        next_seq = int(ledger["head_seq"]) + 1
        release_id = generate_id("rel")
        prev_release_id = ledger.get("head_release_id")
        source_ref = resolve_git_ref(worktree_root)

        # 1. Stage section snapshots with UNIQUE filenames per (domain, doc_path_hash, section_id)
        rel_snap_dir = snapshots_dir(state_dir) / release_id
        rel_snap_dir.mkdir(parents=True, exist_ok=True)
        sections_meta: list[dict[str, Any]] = []
        manifest_entries: list[dict[str, Any]] = []
        seen_section_keys: set[tuple[str, str, str]] = set()
        seen_filenames: set[str] = set()

        for idx, sec in enumerate(sections):
            dom = str(sec.get("domain", "")).strip()
            if dom not in clean_domains:
                raise DgsError(
                    f"Section domain '{dom}' not in declared domains {clean_domains}."
                )
            doc_path = str(sec.get("doc_path", "")).strip().replace("\\", "/")
            section_id = str(sec.get("section_id", f"section-{idx+1}")).strip()
            content = sec.get("content")
            if not doc_path or not isinstance(content, str) or not content.strip():
                raise DgsError("Each section must provide doc_path and non-empty content.")

            sec_key = (dom, doc_path, section_id)
            if sec_key in seen_section_keys:
                raise DgsError(
                    f"Duplicate section in release: domain={dom}, doc_path={doc_path}, section_id={section_id}."
                )
            seen_section_keys.add(sec_key)

            raw_bytes = content.encode("utf-8")
            content_hash = sha256_bytes(raw_bytes)
            blob_sha = git_blob_sha(worktree_root, raw_bytes)
            doc_hash = hashlib.sha256(doc_path.encode("utf-8")).hexdigest()[:8]
            fname = f"{sanitize_token(dom)}__{doc_hash}__{sanitize_token(section_id)}.md"
            if fname in seen_filenames:
                fname = f"{sanitize_token(dom)}__{doc_hash}__{idx+1}__{sanitize_token(section_id)}.md"
            seen_filenames.add(fname)

            snap_file = rel_snap_dir / fname
            atomic_write_bytes(snap_file, raw_bytes)

            # Verify staged snapshot immediately before commit point
            if sha256_bytes(snap_file.read_bytes()) != content_hash:
                raise DgsError(f"Staged snapshot verification failed for {fname}.")

            relpath = f"snapshots/{release_id}/{fname}"
            meta = {
                "domain": dom,
                "doc_path": doc_path,
                "section_id": section_id,
                "source_ref": source_ref,
                "doc_blob_sha": blob_sha,
                "content_sha256": content_hash,
                "snapshot_relpath": relpath,
            }
            sections_meta.append(meta)
            manifest_entries.append({**meta, "file": fname})

        atomic_write_json(
            rel_snap_dir / "manifest.json",
            {
                "release_id": release_id,
                "seq": next_seq,
                "release_type": release_type,
                "created_at": utc_now_iso(),
                "sections": manifest_entries,
            },
        )

        # 2. Compute monotonic domain revisions
        new_domain_revs: dict[str, str] = {}
        domains_map = dict(ledger.get("domains") or {})
        for d in KNOWN_DOMAINS:
            domains_map.setdefault(d, {"rev": "0", "seq": 0, "release_id": None})
        for d in clean_domains:
            prev_rev = int(domains_map[d].get("rev", "0"))
            next_rev = str(prev_rev + 1)
            new_domain_revs[d] = next_rev
            domains_map[d] = {
                "rev": next_rev,
                "seq": next_seq,
                "release_id": release_id,
            }

        evidence_relpath = f"docs/governance/evidence/approvals/{release_id}.json"
        release_record: dict[str, Any] = {
            "seq": next_seq,
            "release_id": release_id,
            "prev_release_id": prev_release_id,
            "release_type": release_type,
            "supersedes_release_id": supersedes_release_id,
            "published_at": utc_now_iso(),
            "published_by_host": host,
            "domains_affected": clean_domains,
            "domain_revs": new_domain_revs,
            "summary_user_facing": summary_user_facing.strip(),
            "retired_rules": list(retired_rules or []),
            "approval_evidence": {
                "approval_id": approval["approval_id"],
                "approval_type": approval["approval_type"],
                "actor_role": "authorized-approver",
                "source_ref": approval["source_ref"],
                "approved_at": approval["approved_at"],
                "evidence_path": evidence_relpath,
            },
            "sections": sections_meta,
        }

        ledger["head_seq"] = next_seq
        ledger["head_release_id"] = release_id
        ledger["domains"] = domains_map
        ledger["releases"].append(release_record)
        ledger["repo_sync_state"] = "pending"
        ledger["repo_sync_last_error"] = None

        # 3. SINGLE COMMIT POINT: atomic replace of effective-ledger.json
        release_record["approval_consume_state"] = "pending_reconcile"
        atomic_write_json(lpath, ledger)
        try:
            consume_approval(state_dir, approval["approval_id"], consumed_by=f"release:{release_id}")
            release_record["approval_consume_state"] = "consumed"
            release_record.pop("approval_consume_error", None)
        except (OSError, ApprovalError, DgsError) as exc:
            release_record["approval_consume_state"] = "pending_reconcile"
            release_record["approval_consume_error"] = str(exc)
            pending_list = list(ledger.get("approval_consume_pending") or [])
            if approval["approval_id"] not in pending_list:
                pending_list.append(approval["approval_id"])
            ledger["approval_consume_pending"] = pending_list
            ledger["repo_sync_state"] = "pending"
            ledger["repo_sync_last_error"] = f"Approval consumption pending reconcile: {exc}"
            atomic_write_json(lpath, ledger)
            return {
                "status": "committed_approval_consume_pending",
                "approval_consume_state": "pending_reconcile",
                "approval_consume_error": str(exc),
                "release": release_record,
                "repo_sync_state": "pending",
                "evidence_path": None,
            }

        # 4. Post-commit idempotent repo persistence (honest half-write state if it fails)
        half_write_fault = (state_dir / ".fault-half-write-repo").exists()
        if simulate_repo_sync_fail or half_write_fault:
            ledger["repo_sync_state"] = "pending"
            ledger["repo_sync_last_error"] = "Repo backup sync deferred or failed; run sync-repo to retry."
            atomic_write_json(lpath, ledger)
            return {
                "status": "committed_repo_sync_pending",
                "release": release_record,
                "repo_sync_state": "pending",
                "evidence_path": None,
            }

        try:
            conflict = _check_repo_decisions_target_conflict(worktree_root, state_dir)
            if conflict is not None:
                ledger["repo_sync_state"] = "conflict_dirty_repo_target"
                ledger["repo_sync_last_error"] = conflict["reason"]
                atomic_write_json(lpath, ledger)
                return {
                    "status": "committed_repo_sync_conflict",
                    "release": release_record,
                    "repo_sync_state": "conflict_dirty_repo_target",
                    "conflict": conflict,
                    "evidence_path": None,
                }

            ev_path = export_sanitized_approval_evidence(
                worktree_root,
                release_id=release_id,
                seq=next_seq,
                approval_record=approval,
                domains_affected=clean_domains,
                sections_meta=sections_meta,
            )
            backup_payload = _build_repo_backup_payload(state_dir, ledger)
            backup_payload["ledger"] = {
                **ledger,
                "repo_sync_state": "synced",
                "repo_sync_last_error": None,
            }
            decisions_p = repo_decisions_path(worktree_root)
            atomic_write_json(decisions_p, backup_payload)
            _save_last_repo_sync_sha(
                state_dir,
                sha256_bytes(decisions_p.read_bytes()),
                project_id=ledger["project_id"],
            )
            ledger["repo_sync_state"] = "synced"
            ledger["repo_sync_last_error"] = None
            atomic_write_json(lpath, ledger)
        except OSError as exc:
            ledger["repo_sync_state"] = "pending"
            ledger["repo_sync_last_error"] = str(exc)
            atomic_write_json(lpath, ledger)
            return {
                "status": "committed_repo_sync_pending",
                "release": release_record,
                "repo_sync_state": "pending",
                "error": str(exc),
            }

        return {
            "status": "published",
            "release": release_record,
            "repo_sync_state": "synced",
            "evidence_path": str(ev_path.relative_to(worktree_root)),
        }


def reconcile_pending_approvals(state_dir: Path, ledger: dict[str, Any]) -> list[str]:
    """Idempotently backfill any committed release whose approval consumption failed post-commit."""
    reconciled: list[str] = []
    pending_ids = set(ledger.get("approval_consume_pending") or [])
    for rel in ledger.get("releases", []):
        ev = rel.get("approval_evidence") or {}
        aid = ev.get("approval_id")
        if not aid:
            continue
        if rel.get("approval_consume_state") == "pending_reconcile" or aid in pending_ids:
            consume_approval(state_dir, aid, consumed_by=f"release:{rel['release_id']}")
            rel["approval_consume_state"] = "consumed"
            rel.pop("approval_consume_error", None)
            pending_ids.discard(aid)
            reconciled.append(aid)
    if pending_ids:
        ledger["approval_consume_pending"] = sorted(pending_ids)
    elif "approval_consume_pending" in ledger:
        ledger["approval_consume_pending"] = []
    return reconciled


def sync_repo(project_dir: Path | str) -> dict[str, Any]:
    """Idempotently replay repo backup persistence from the committed effective-ledger.json."""
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    lpath = ledger_path(state_dir)

    with FileLock(lock_path(state_dir)):
        if (state_dir / ".fault-half-write-repo").exists():
            raise DgsError("Repo sync fault is still active; restore fault before sync-repo.")
        ledger = read_json_checked(lpath)
        validate_ledger_integrity(ledger, state_dir=state_dir, verify_snapshots=True)
        reconciled_approvals = reconcile_pending_approvals(state_dir, ledger)
        if reconciled_approvals:
            atomic_write_json(lpath, ledger)

        conflict = _check_repo_decisions_target_conflict(worktree_root, state_dir)
        if conflict is not None:
            ledger["repo_sync_state"] = "conflict_dirty_repo_target"
            ledger["repo_sync_last_error"] = conflict["reason"]
            atomic_write_json(lpath, ledger)
            return {
                "status": "conflict_dirty_repo_target",
                "repo_sync_state": "conflict_dirty_repo_target",
                "conflict": conflict,
                "head_seq": ledger["head_seq"],
                "head_release_id": ledger["head_release_id"],
            }

        # Ensure sanitized evidence files exist for releases whose approval record is present
        for rel in ledger.get("releases", []):
            ev_info = rel.get("approval_evidence") or {}
            ev_file = worktree_root / ev_info.get(
                "evidence_path",
                f"docs/governance/evidence/approvals/{rel['release_id']}.json",
            )
            if not ev_file.exists():
                export_sanitized_approval_evidence(
                    worktree_root,
                    release_id=rel["release_id"],
                    seq=rel["seq"],
                    approval_record={
                        "approval_id": ev_info.get("approval_id", "unknown"),
                        "approval_type": ev_info.get("approval_type", "publish_approved"),
                        "actor": ev_info.get("actor_role", "authorized-approver"),
                        "source_ref": ev_info.get("source_ref", "ledger-replay"),
                        "approved_at": ev_info.get("approved_at"),
                        "scope_summary": rel.get("summary_user_facing", ""),
                    },
                    domains_affected=rel.get("domains_affected", []),
                    sections_meta=rel.get("sections", []),
                )

        synced_ledger = {
            **ledger,
            "repo_sync_state": "synced",
            "repo_sync_last_error": None,
        }
        backup_payload = _build_repo_backup_payload(state_dir, synced_ledger)
        decisions_p = repo_decisions_path(worktree_root)
        atomic_write_json(decisions_p, backup_payload)
        _save_last_repo_sync_sha(
            state_dir,
            sha256_bytes(decisions_p.read_bytes()),
            project_id=synced_ledger["project_id"],
        )
        atomic_write_json(lpath, synced_ledger)
        return {
            "status": "synced",
            "repo_sync_state": "synced",
            "head_seq": synced_ledger["head_seq"],
            "head_release_id": synced_ledger["head_release_id"],
            "repo_decisions_path": str(decisions_p.relative_to(worktree_root)),
        }


def _load_backup_from_ref(worktree_root: Path, trusted_ref: str) -> tuple[dict[str, Any], bytes | None]:
    if trusted_ref == "WORKTREE":
        path = repo_decisions_path(worktree_root)
        data = read_json_checked(path)
        if "ledger" not in data:
            raise BaselineUnreadableError("Backup file missing 'ledger' payload.")
        # Only claim worktree bytes as a synced baseline if worktree file is clean in git
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", "docs/governance/decisions.json"],
            cwd=str(worktree_root),
            capture_output=True,
            text=True,
            check=False,
        )
        raw_clean = path.read_bytes() if proc.returncode == 0 and proc.stdout.strip() == "" else None
        return data, raw_clean

    proc = subprocess.run(
        ["git", "show", f"{trusted_ref}:docs/governance/decisions.json"],
        cwd=str(worktree_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise BaselineUnreadableError(
            f"Unable to read docs/governance/decisions.json from trusted ref '{trusted_ref}'."
        )
    raw_bytes = proc.stdout
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BaselineUnreadableError(
            f"Corrupt decisions.json at trusted ref '{trusted_ref}': {exc}"
        ) from exc
    if not isinstance(data, dict) or "ledger" not in data:
        raise BaselineUnreadableError("Backup file missing 'ledger' payload.")
    return data, raw_bytes


def recover_from_ref(
    project_dir: Path | str,
    *,
    trusted_ref: str,
    accept_trusted_on_fork: bool = False,
) -> dict[str, Any]:
    """Controlled recovery of effective-ledger.json and snapshots from an explicit trusted Git ref.

    Safeguards (P1-4):
      1. Refuses cross-project backup mismatch unconditionally.
      2. Refuses rolling back a healthy local authority head (`local.head_seq >= backup.head_seq`).
      3. Refuses silent merge on fork (same seq different release_id or same seq/id different hashes).
      4. Validates & stages ALL backup snapshots in a temporary staging dir BEFORE atomic directory switch
         with rollback on mid-flight error.
      5. NEVER claims dirty worktree decisions.json bytes as `last_repo_sync_sha256`!
    """
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    lpath = ledger_path(state_dir)

    with FileLock(lock_path(state_dir)):
        backup, trusted_raw_bytes = _load_backup_from_ref(worktree_root, trusted_ref)
        remote_ledger = backup["ledger"]
        remote_snaps = backup.get("snapshots") or {}
        validate_ledger_integrity(remote_ledger)

        # Check independent known project identity even if local ledger is corrupt/missing
        known_pid = _known_project_id(state_dir)
        if known_pid and remote_ledger.get("project_id") != known_pid:
            raise LedgerForkError(
                f"Cross-project recovery refused: local project_id={known_pid}, backup project_id={remote_ledger.get('project_id')}."
            )

        local_healthy = False
        local_ledger: dict[str, Any] | None = None
        if lpath.exists():
            try:
                local_ledger = read_json_checked(lpath)
                validate_ledger_integrity(local_ledger, state_dir=state_dir, verify_snapshots=True)
                local_healthy = True
            except (BaselineUnreadableError, DgsError):
                # Local ledger or snapshots are corrupt/unreadable — recovery is allowed after project_id check
                if isinstance(local_ledger, dict):
                    lpid = local_ledger.get("project_id")
                    if lpid and lpid != remote_ledger.get("project_id"):
                        raise LedgerForkError(
                            f"Cross-project recovery refused: local project_id={lpid}, backup project_id={remote_ledger.get('project_id')}."
                        )

        if local_healthy and local_ledger is not None:
            if local_ledger.get("project_id") != remote_ledger.get("project_id"):
                raise LedgerForkError(
                    f"Cross-project recovery refused: local project_id={local_ledger.get('project_id')}, backup project_id={remote_ledger.get('project_id')}."
                )
            fork = detect_ledger_fork(local_ledger, remote_ledger)
            if fork is not None and not accept_trusted_on_fork:
                raise LedgerForkError(
                    f"Refusing silent merge on fork ({fork['kind']}). "
                    "Inspect divergence and explicitly confirm recovery."
                )
            if fork is None and int(local_ledger.get("head_seq", 0)) >= int(remote_ledger.get("head_seq", 0)):
                raise DgsError(
                    f"Refusing to roll back healthy authority head (local seq={local_ledger.get('head_seq')} "
                    f">= backup seq={remote_ledger.get('head_seq')})."
                )

        # Stage complete snapshots tree in a temporary directory and verify EVERY file hash on disk BEFORE switch
        staging_root = state_dir / f".recover-staging-{generate_id('stg')}"
        staged_snaps_root = staging_root / "snapshots"
        staged_snaps_root.mkdir(parents=True, exist_ok=True)
        old_snaps_backup = state_dir / f".recover-old-snaps-{generate_id('old')}"
        live_snaps = snapshots_dir(state_dir)
        swapped_snaps = False
        try:
            for rel in remote_ledger.get("releases", []):
                rel_id = rel["release_id"]
                rel_manifest_entries: list[dict[str, Any]] = []
                for sec in rel.get("sections", []):
                    relpath = sec.get("snapshot_relpath")
                    expected_hash = sec.get("content_sha256")
                    if not isinstance(relpath, str) or not relpath.startswith("snapshots/"):
                        raise BaselineUnreadableError("Trusted backup section missing valid snapshot_relpath.")
                    entry = remote_snaps.get(relpath)
                    if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
                        raise BaselineUnreadableError(
                            f"Trusted backup missing snapshot content for {relpath}."
                        )
                    raw = entry["content"].encode("utf-8")
                    if sha256_bytes(raw) != expected_hash:
                        raise BaselineUnreadableError(
                            f"Trusted backup snapshot hash mismatch for {relpath}."
                        )
                    staged_dest = (staging_root / relpath).resolve()
                    staged_dest.relative_to(staged_snaps_root.resolve())
                    atomic_write_bytes(staged_dest, raw)
                    # Re-read staged file from disk to verify integrity before switch
                    if sha256_bytes(staged_dest.read_bytes()) != expected_hash:
                        raise BaselineUnreadableError(
                            f"Staged snapshot verification failed on disk for {relpath}."
                        )
                    rel_manifest_entries.append({**sec, "file": staged_dest.name})

                if rel_manifest_entries:
                    atomic_write_json(
                        staged_snaps_root / rel_id / "manifest.json",
                        {
                            "release_id": rel_id,
                            "seq": rel["seq"],
                            "release_type": rel.get("release_type", "publish"),
                            "created_at": rel.get("published_at") or utc_now_iso(),
                            "sections": rel_manifest_entries,
                        },
                    )

            # Verify staged tree against validate_ledger_integrity(verify_snapshots=True) BEFORE live switch!
            validate_ledger_integrity(remote_ledger, state_dir=staging_root, verify_snapshots=True)

            # Atomic directory swap with rollback if ledger replacement fails
            if live_snaps.exists():
                live_snaps.rename(old_snaps_backup)
            staged_snaps_root.rename(live_snaps)
            swapped_snaps = True

            restored_ledger = {
                **remote_ledger,
                "repo_sync_state": "synced",
                "repo_sync_last_error": None,
            }
            try:
                if lpath.exists():
                    lpath.chmod(0o644)
            except OSError:
                pass
            atomic_write_json(lpath, restored_ledger)

            # Record ONLY the trusted ref's canonical backup SHA (NEVER dirty worktree decisions.json bytes!)
            trusted_sync_sha = sha256_bytes(trusted_raw_bytes) if trusted_raw_bytes is not None else None
            _save_last_repo_sync_sha(
                state_dir,
                trusted_sync_sha,
                project_id=restored_ledger["project_id"],
            )
            swapped_snaps = False
            shutil.rmtree(old_snaps_backup, ignore_errors=True)
            return {
                "status": "recovered",
                "trusted_ref": trusted_ref,
                "project_id": restored_ledger["project_id"],
                "head_seq": restored_ledger["head_seq"],
                "head_release_id": restored_ledger["head_release_id"],
            }
        except Exception:
            if swapped_snaps:
                try:
                    if live_snaps.exists():
                        shutil.rmtree(live_snaps, ignore_errors=True)
                    if old_snaps_backup.exists():
                        old_snaps_backup.rename(live_snaps)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)
