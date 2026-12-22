"""Atomic file I/O, ledger chain integrity, fork detection, and snapshot verification."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from dgs import KNOWN_DOMAINS, SCHEMA_VERSION
from dgs.paths import (
    BaselineUnreadableError,
    LedgerForkError,
    SnapshotIntegrityError,
    sha256_bytes,
)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dgs-tmp-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, payload: Any) -> None:
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, rendered)


def read_json_checked(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BaselineUnreadableError(f"Unable to read {path.name}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BaselineUnreadableError(f"Invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise BaselineUnreadableError(f"Expected JSON object in {path.name}")
    return data


def validate_ledger_integrity(
    ledger: dict[str, Any],
    *,
    expected_project_id: str | None = None,
    state_dir: Path | None = None,
    verify_snapshots: bool = False,
) -> None:
    if ledger.get("schema_version") != SCHEMA_VERSION:
        raise BaselineUnreadableError("Unsupported or missing ledger schema_version.")

    project_id = ledger.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        raise BaselineUnreadableError("Ledger missing project_id.")
    if expected_project_id and project_id != expected_project_id:
        raise LedgerForkError(
            f"Project identity mismatch: expected {expected_project_id}, got {project_id}."
        )

    releases = ledger.get("releases")
    if not isinstance(releases, list):
        raise BaselineUnreadableError("Ledger releases must be a list.")

    domains_index = ledger.get("domains")
    if not isinstance(domains_index, dict):
        raise BaselineUnreadableError("Ledger domains index must be an object.")
    unknown_idx_domains = [d for d in domains_index if d not in KNOWN_DOMAINS]
    if unknown_idx_domains:
        raise BaselineUnreadableError(
            f"Ledger domains index contains unknown domain(s): {', '.join(unknown_idx_domains)}."
        )
    missing_idx_domains = [d for d in KNOWN_DOMAINS if d not in domains_index]
    if missing_idx_domains:
        raise BaselineUnreadableError(
            f"Ledger domains index missing domain(s): {', '.join(missing_idx_domains)}."
        )
    for dom, info in domains_index.items():
        if not isinstance(info, dict):
            raise BaselineUnreadableError(f"Ledger domains['{dom}'] must be an object.")
        d_seq = info.get("seq")
        d_rev = info.get("rev")
        d_rel = info.get("release_id")
        if not isinstance(d_seq, int) or isinstance(d_seq, bool) or d_seq < 0:
            raise BaselineUnreadableError(f"Ledger domains['{dom}'].seq must be a non-negative integer.")
        if not isinstance(d_rev, str) or not d_rev.isdigit():
            raise BaselineUnreadableError(f"Ledger domains['{dom}'].rev must be a non-negative numeric string.")
        if d_seq == 0:
            if d_rel is not None:
                raise BaselineUnreadableError(
                    f"Ledger domains['{dom}'] has seq=0 but non-null release_id={d_rel}."
                )
        else:
            if not isinstance(d_rel, str) or not d_rel.strip():
                raise BaselineUnreadableError(
                    f"Ledger domains['{dom}'] has seq={d_seq} but missing release_id."
                )

    seen_seqs: dict[int, str] = {}
    seen_release_ids: set[str] = set()
    prev_release_id: str | None = None
    expected_seq = 1
    expected_domains: dict[str, dict[str, Any]] = {
        d: {"seq": 0, "rev": 0, "release_id": None} for d in KNOWN_DOMAINS
    }

    for entry in releases:
        if not isinstance(entry, dict):
            raise BaselineUnreadableError("Invalid release entry in ledger.")
        seq = entry.get("seq")
        rel_id = entry.get("release_id")
        entry_prev = entry.get("prev_release_id")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise BaselineUnreadableError("Release seq must be an integer.")
        if not isinstance(rel_id, str) or not rel_id.strip():
            raise BaselineUnreadableError("Release missing release_id.")
        if seq in seen_seqs:
            if seen_seqs[seq] != rel_id:
                raise LedgerForkError(
                    f"Fork detected at seq={seq}: {seen_seqs[seq]} vs {rel_id}."
                )
            raise LedgerForkError(f"Duplicate seq={seq} detected in ledger.")
        if rel_id in seen_release_ids:
            raise LedgerForkError(f"Duplicate release_id={rel_id} detected in ledger.")
        if seq != expected_seq:
            raise LedgerForkError(
                f"Non-monotonic sequence detected: expected seq={expected_seq}, got {seq}."
            )
        if entry_prev != prev_release_id:
            raise LedgerForkError(
                f"Broken release chain at seq={seq}: expected prev_release_id={prev_release_id}, got {entry_prev}."
            )
        doms_affected = entry.get("domains_affected")
        if (
            not isinstance(doms_affected, list)
            or not doms_affected
            or any(not isinstance(d, str) or d not in KNOWN_DOMAINS for d in doms_affected)
        ):
            raise BaselineUnreadableError(
                f"Release {rel_id} has invalid or empty domains_affected."
            )
        sections = entry.get("sections")
        if not isinstance(sections, list) or not sections:
            raise BaselineUnreadableError(f"Release {rel_id} has invalid or empty sections.")
        section_domains: set[str] = set()
        for sec in sections:
            if not isinstance(sec, dict):
                raise BaselineUnreadableError(f"Release {rel_id} contains non-object section.")
            sdom = sec.get("domain")
            if not isinstance(sdom, str) or sdom not in doms_affected:
                raise BaselineUnreadableError(
                    f"Release {rel_id} section domain '{sdom}' not in domains_affected."
                )
            section_domains.add(sdom)
        missing_sec_doms = [d for d in doms_affected if d not in section_domains]
        if missing_sec_doms:
            raise BaselineUnreadableError(
                f"Release {rel_id} missing section snapshot(s) for domain(s): {', '.join(missing_sec_doms)}."
            )

        for d in sorted(set(doms_affected)):
            expected_domains[d]["seq"] = seq
            expected_domains[d]["rev"] += 1
            expected_domains[d]["release_id"] = rel_id

        seen_seqs[seq] = rel_id
        seen_release_ids.add(rel_id)
        prev_release_id = rel_id
        expected_seq += 1

        if verify_snapshots and state_dir is not None:
            for section in sections:
                verify_section_snapshot(state_dir, section)

    for dom in KNOWN_DOMAINS:
        actual = domains_index[dom]
        exp = expected_domains[dom]
        if actual["seq"] != exp["seq"] or actual["release_id"] != exp["release_id"] or int(actual["rev"]) != exp["rev"]:
            raise BaselineUnreadableError(
                f"Ledger domains index mismatch for '{dom}': "
                f"index=({actual['seq']}, rev={actual['rev']}, rel={actual['release_id']}) "
                f"vs releases=({exp['seq']}, rev={exp['rev']}, rel={exp['release_id']})."
            )

    head_seq = ledger.get("head_seq", 0)
    head_rel = ledger.get("head_release_id")
    if not isinstance(head_seq, int) or isinstance(head_seq, bool):
        raise BaselineUnreadableError("Ledger head_seq must be an integer.")
    if releases:
        last = releases[-1]
        if head_seq != last["seq"] or head_rel != last["release_id"]:
            raise LedgerForkError("Ledger head pointer disagrees with latest release.")
    else:
        if head_seq != 0 or head_rel is not None:
            raise BaselineUnreadableError("Empty ledger has non-zero head pointer.")


def verify_section_snapshot(state_dir: Path, section: dict[str, Any]) -> str:
    relpath = section.get("snapshot_relpath")
    expected_hash = section.get("content_sha256")
    if not isinstance(relpath, str) or not relpath:
        raise SnapshotIntegrityError("Section record missing snapshot_relpath.")
    if not isinstance(expected_hash, str) or not expected_hash.startswith("sha256:"):
        raise SnapshotIntegrityError("Section record missing valid content_sha256.")

    snap_path = (state_dir / relpath).resolve()
    try:
        snap_path.relative_to(state_dir.resolve())
    except ValueError as exc:
        raise SnapshotIntegrityError("Snapshot path escapes state directory.") from exc
    if not snap_path.is_file():
        raise SnapshotIntegrityError(f"Snapshot missing: {relpath}")

    raw = snap_path.read_bytes()
    actual_hash = sha256_bytes(raw)
    if actual_hash != expected_hash:
        raise SnapshotIntegrityError(
            f"Snapshot hash mismatch for {relpath}: expected {expected_hash}, got {actual_hash}"
        )
    return raw.decode("utf-8")


def detect_ledger_fork(local_ledger: dict[str, Any], other_ledger: dict[str, Any]) -> dict[str, Any] | None:
    """Compare two ledgers and report fork/divergence without silently merging."""
    if local_ledger.get("project_id") != other_ledger.get("project_id"):
        return {
            "kind": "project_id_mismatch",
            "local_project_id": local_ledger.get("project_id"),
            "other_project_id": other_ledger.get("project_id"),
        }

    local_by_seq = {r["seq"]: r for r in local_ledger.get("releases", []) if isinstance(r, dict)}
    other_by_seq = {r["seq"]: r for r in other_ledger.get("releases", []) if isinstance(r, dict)}

    for seq in sorted(set(local_by_seq) & set(other_by_seq)):
        a = local_by_seq[seq]
        b = other_by_seq[seq]
        if a.get("release_id") != b.get("release_id"):
            return {
                "kind": "seq_release_id_fork",
                "seq": seq,
                "local_release_id": a.get("release_id"),
                "other_release_id": b.get("release_id"),
            }
        a_hashes = [s.get("content_sha256") for s in a.get("sections", [])]
        b_hashes = [s.get("content_sha256") for s in b.get("sections", [])]
        if a_hashes != b_hashes:
            return {
                "kind": "seq_content_fork",
                "seq": seq,
                "release_id": a.get("release_id"),
            }

    return None
