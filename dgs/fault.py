"""Reversible fault injection and clean restoration for acceptance testing."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from dgs.paths import (
    DgsError,
    dgs_state_dir,
    fault_backup_dir,
    ledger_path,
    snapshots_dir,
    utc_now_iso,
)
from dgs.store import atomic_write_json, read_json_checked

FAULT_MODES = (
    "unreadable_ledger",
    "corrupt_ledger",
    "snapshot_hash_mismatch",
    "lock_timeout",
    "half_write_repo",
)


def inject_fault(project_dir: Path | str, mode: str) -> dict[str, Any]:
    if mode not in FAULT_MODES:
        raise DgsError(f"Unknown fault mode '{mode}'. Allowed: {', '.join(FAULT_MODES)}")

    state_dir = dgs_state_dir(project_dir)
    bdir = fault_backup_dir(state_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    meta_path = bdir / "active-faults.json"
    active = read_json_checked(meta_path) if meta_path.is_file() else {"faults": []}
    faults = active.setdefault("faults", [])

    if mode == "unreadable_ledger":
        lpath = ledger_path(state_dir)
        if not lpath.exists():
            raise DgsError("Cannot inject unreadable_ledger: ledger does not exist.")
        backup = bdir / "effective-ledger.json.bak"
        if not backup.exists():
            shutil.copy2(lpath, backup)
        lpath.chmod(0o000)
        faults.append({"mode": mode, "target": str(lpath), "backup": str(backup), "at": utc_now_iso()})

    elif mode == "corrupt_ledger":
        lpath = ledger_path(state_dir)
        if not lpath.exists():
            raise DgsError("Cannot inject corrupt_ledger: ledger does not exist.")
        backup = bdir / "effective-ledger.json.bak"
        if not backup.exists():
            shutil.copy2(lpath, backup)
        lpath.write_text("{corrupt_json_injected", encoding="utf-8")
        faults.append({"mode": mode, "target": str(lpath), "backup": str(backup), "at": utc_now_iso()})

    elif mode == "snapshot_hash_mismatch":
        sdir = snapshots_dir(state_dir)
        md_files = sorted(sdir.rglob("*.md")) if sdir.is_dir() else []
        if not md_files:
            raise DgsError("Cannot inject snapshot_hash_mismatch: no snapshots exist.")
        target = md_files[-1]
        backup = bdir / (target.name + ".bak")
        if not backup.exists():
            shutil.copy2(target, backup)
        target.write_text(target.read_text(encoding="utf-8") + "\n<!--TAMPERED-->", encoding="utf-8")
        faults.append({"mode": mode, "target": str(target), "backup": str(backup), "at": utc_now_iso()})

    elif mode == "lock_timeout":
        flag = state_dir / ".fault-lock-timeout"
        flag.write_text("active\n", encoding="utf-8")
        faults.append({"mode": mode, "target": str(flag), "backup": None, "at": utc_now_iso()})

    elif mode == "half_write_repo":
        flag = state_dir / ".fault-half-write-repo"
        flag.write_text("active\n", encoding="utf-8")
        faults.append({"mode": mode, "target": str(flag), "backup": None, "at": utc_now_iso()})

    atomic_write_json(meta_path, active)
    return {"status": "fault_injected", "mode": mode}


def restore_faults(project_dir: Path | str) -> dict[str, Any]:
    state_dir = dgs_state_dir(project_dir)
    bdir = fault_backup_dir(state_dir)
    meta_path = bdir / "active-faults.json"
    restored: list[str] = []

    if meta_path.is_file():
        active = read_json_checked(meta_path)
        for entry in reversed(active.get("faults", [])):
            mode = entry.get("mode")
            target = Path(entry["target"])
            backup = Path(entry["backup"]) if entry.get("backup") else None
            if mode == "unreadable_ledger":
                try:
                    target.chmod(0o644)
                except OSError:
                    pass
                if backup and backup.exists():
                    shutil.copy2(backup, target)
            elif mode in ("corrupt_ledger", "snapshot_hash_mismatch"):
                if backup and backup.exists():
                    shutil.copy2(backup, target)
            elif mode in ("lock_timeout", "half_write_repo"):
                target.unlink(missing_ok=True)
            restored.append(str(mode))

    # Clean up any stray flags and backup directory
    (state_dir / ".fault-lock-timeout").unlink(missing_ok=True)
    (state_dir / ".fault-half-write-repo").unlink(missing_ok=True)
    if bdir.is_dir():
        shutil.rmtree(bdir, ignore_errors=True)
    return {"status": "faults_restored", "restored": restored}
