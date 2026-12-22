"""DGS governance declaration, structured evidence, and anti-fake-fix checker.

Backwards-compatible `check(current, manifest)` preserves all RC1 9-item regressions.
`check_v2(...)` enforces structured authority approvals, dated benchmark sources,
explicit pause-state and operation-receipt verification (never relying on matching
negative prose words), and AST-based test-assertion preservation checks.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IMPACT = {
    "fix": [],
    "internal": [],
    "feature": ["product", "ui"],
    "automation": ["product", "architecture", "ui", "data"],
    "permission": ["product", "data", "ui"],
    "data": ["data", "ui"],
    "external": ["product", "data", "ui", "architecture"],
    "interaction": ["ui"],
    "core_ui": ["ui", "product"],
    "architecture": ["architecture"],
    "engineering": ["engineering"],
    "global_rule": ["global"],
}
DOMAINS = {item for values in IMPACT.values() for item in values} | {"global"}


def filled(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() not in {
        "",
        "tbd",
        "todo",
        "收到",
        "已读",
        "true",
        "false",
        "待确认",
        "待补",
    }


def names(value: Any, allowed: Any, key: str, required: bool = False) -> set[str]:
    if (
        not isinstance(value, list)
        or (required and not value)
        or any(not isinstance(i, str) or i not in allowed for i in value)
    ):
        raise ValueError(f"{key} 需要已知分类列表，可选 " + ", ".join(sorted(allowed)))
    return set(value)


def check(current: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """RC1-compatible offline declaration check (preserves all 9 original regression tests)."""
    if not isinstance(current, dict) or not isinstance(manifest, dict):
        raise ValueError("两个文件都应为对象")
    versions = current.get("domains")
    if not filled(current.get("revision")) or not isinstance(versions, dict):
        raise ValueError("缺少独立基线 revision 或 domains")
    if current.get("status", "active") != "active":
        raise ValueError("治理基线尚未生效")
    changes = names(manifest.get("changes"), IMPACT, "changes", True)
    scope = names(
        manifest.get("scope", []),
        DOMAINS,
        "scope",
        bool(changes & {"fix", "internal"}),
    )
    domains = {"global"} | scope
    for kind in changes:
        domains.update(IMPACT[kind])
    read = manifest.get("read", {})
    if not isinstance(read, dict):
        raise ValueError("read 需要领域版本对象")
    stale = []
    for domain in sorted(domains):
        if not filled(versions.get(domain)):
            raise ValueError(f"主控基线缺少 {domain} 版本")
        if read.get(domain) != versions[domain]:
            stale.append(domain)

    required = ["task", "thread", "summary", "evidence"]

    def require(section: str, fields: str) -> None:
        required.extend(f"{section}.{name}" for name in fields.split())

    if changes - {"fix", "internal"} or stale:
        require("ack", "documents retired adjustment verification")
    if changes & {"feature", "automation", "external"}:
        require("product", "goal adjacent counterexample source")
    if any("ui" in IMPACT[k] for k in changes):
        require("experience", "entry result recovery states evidence")
    if changes & {"permission", "data", "automation", "external"}:
        require("experience", "access denied")
    if changes & {"automation", "external"}:
        require("experience", "cancel resume")
    if "external" in changes:
        require("experience", "destination cost confirmation")
    if "core_ui" in changes:
        require("design", "audience host benchmarks components prototype accepted implementation")
        require("experience", "related_pages legacy_routes accessibility")
    if "internal" in changes:
        required.append("unchanged_behavior")

    missing = []
    for path in required:
        node: Any = manifest
        for key in path.split("."):
            node = node.get(key) if isinstance(node, dict) else None
        # Allow structured benchmark list in v2 manifests without breaking string checks
        if path == "design.benchmarks" and isinstance(node, list) and len(node) >= 2:
            continue
        if not filled(node):
            missing.append(path)
    return {
        "revision": current["revision"],
        "domains": sorted(domains),
        "required": required,
        "reread": stale,
        "missing": missing,
        "declarations_complete": not (stale or missing),
    }


def _parse_iso_date(raw: Any) -> dt.date | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _validate_pause_state_schema(data: Any, *, strict_runtime: bool) -> list[str]:
    """Strict schema & type validator for pause_state (rejects empty/malformed dicts and wrong field types)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["pause_state must be a JSON object"]
    if "paused" not in data or not isinstance(data["paused"], bool):
        errors.append("pause_state.paused is required and must be a boolean")
    if strict_runtime:
        for req in ("paused", "reason_user_facing", "paused_at", "retained_drafts", "resumed_at", "resume_approval_id"):
            if req not in data:
                errors.append(f"pause_state missing required runtime field '{req}'")
    for opt_str in ("reason_user_facing", "paused_at", "resumed_at", "resume_approval_id"):
        if opt_str in data and data[opt_str] is not None and not isinstance(data[opt_str], str):
            errors.append(f"pause_state.{opt_str} must be a string or null")
    if "retained_drafts" in data:
        rd = data["retained_drafts"]
        if not isinstance(rd, list) or any(not isinstance(item, str) for item in rd):
            errors.append("pause_state.retained_drafts must be a list of strings")
    if strict_runtime and data.get("paused") is True:
        if not isinstance(data.get("reason_user_facing"), str) or not data["reason_user_facing"].strip():
            errors.append("paused runtime pause_state requires non-empty reason_user_facing")
        if not isinstance(data.get("paused_at"), str) or not data["paused_at"].strip():
            errors.append("paused runtime pause_state requires non-empty paused_at")
    return errors


def _lookup_approval_record(
    approval_id: Any,
    *,
    state_dir: Path | None,
    inline_approvals: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (record, error_code). When state_dir is provided, runtime authority takes strict precedence!"""
    if not isinstance(approval_id, str) or not approval_id.strip():
        return None, None
    aid = approval_id.strip()
    if state_dir is not None:
        p = state_dir / "approvals" / f"{aid}.json"
        if not p.is_file():
            return None, "missing_in_runtime_authority"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None, "corrupt_runtime_approval"
        if not isinstance(data, dict) or data.get("approval_id") != aid:
            return None, "corrupt_runtime_approval"
        return data, None

    rec = inline_approvals.get(aid)
    if isinstance(rec, dict) and rec.get("approval_id") == aid:
        return rec, None
    return None, None


def check_v2(
    current: dict[str, Any],
    manifest: dict[str, Any],
    *,
    state_dir: Path | None = None,
    reference_date: str | None = None,
    max_benchmark_age_days: int = 180,
) -> dict[str, Any]:
    """Upgraded v2 checker closing both RC1 false-pass gaps with structured evidence verification.

    Never relies on scanning prose for negative keywords.
    """
    base = check(current, manifest)
    violations: list[dict[str, Any]] = []
    changes = set(manifest.get("changes") or [])

    ref_day = _parse_iso_date(reference_date) if reference_date else dt.date.today()
    if ref_day is None:
        raise ValueError(f"Invalid reference_date: {reference_date}")

    inline_approvals: dict[str, dict[str, Any]] = {}
    for item in manifest.get("approval_records") or []:
        if isinstance(item, dict) and isinstance(item.get("approval_id"), str):
            inline_approvals[item["approval_id"]] = item

    # 1. Close RC1 Gap 1: Core UI structured benchmarks (dated + sourced) & independent approvals
    if "core_ui" in changes:
        design = manifest.get("design") if isinstance(manifest.get("design"), dict) else {}
        benchmarks = design.get("benchmarks")
        if not isinstance(benchmarks, list) or len(benchmarks) < 2:
            violations.append(
                {
                    "code": "core_ui_benchmarks_unstructured_or_insufficient",
                    "detail": "core_ui requires structured design.benchmarks list with at least 2 dated contemporary entries (plain text/undated screenshots rejected).",
                }
            )
        else:
            valid_benchmarks = 0
            for idx, entry in enumerate(benchmarks):
                if not isinstance(entry, dict):
                    violations.append(
                        {
                            "code": "core_ui_benchmark_invalid_entry",
                            "index": idx,
                            "detail": "Each benchmark entry must be an object with source and verified_date.",
                        }
                    )
                    continue
                src = entry.get("source")
                vdate = _parse_iso_date(entry.get("verified_date"))
                if not filled(src):
                    violations.append(
                        {
                            "code": "core_ui_benchmark_missing_source",
                            "index": idx,
                            "detail": "Benchmark entry missing verifiable source.",
                        }
                    )
                    continue
                if vdate is None:
                    violations.append(
                        {
                            "code": "core_ui_benchmark_missing_date",
                            "index": idx,
                            "detail": "Benchmark entry missing ISO verified_date (YYYY-MM-DD).",
                        }
                    )
                    continue
                age_days = (ref_day - vdate).days
                if age_days > max_benchmark_age_days or age_days < -1:
                    violations.append(
                        {
                            "code": "core_ui_benchmark_stale_date",
                            "index": idx,
                            "verified_date": vdate.isoformat(),
                            "age_days": age_days,
                            "detail": f"Benchmark verified_date exceeds contemporary window ({max_benchmark_age_days} days).",
                        }
                    )
                    continue
                valid_benchmarks += 1
            if valid_benchmarks < 2:
                violations.append(
                    {
                        "code": "core_ui_insufficient_contemporary_benchmarks",
                        "valid_count": valid_benchmarks,
                        "detail": "At least 2 valid contemporary benchmarks are required.",
                    }
                )

        # Separate prototype sign-off vs implementation authorization (structured records!)
        proto_id = design.get("prototype_approval_id")
        impl_id = design.get("implementation_approval_id")
        proto_rec, proto_err = _lookup_approval_record(
            proto_id, state_dir=state_dir, inline_approvals=inline_approvals
        )
        impl_rec, impl_err = _lookup_approval_record(
            impl_id, state_dir=state_dir, inline_approvals=inline_approvals
        )
        if proto_err == "corrupt_runtime_approval":
            violations.append(
                {"code": "corrupt_runtime_state", "detail": f"Corrupt approval record: {proto_id}"}
            )
        if impl_err == "corrupt_runtime_approval":
            violations.append(
                {"code": "corrupt_runtime_state", "detail": f"Corrupt approval record: {impl_id}"}
            )
        if not proto_rec or proto_rec.get("approval_type") != "prototype_approved":
            violations.append(
                {
                    "code": "core_ui_missing_prototype_approval",
                    "detail": "core_ui requires a structured prototype_approved record (prototype_approval_id).",
                }
            )
        if not impl_rec or impl_rec.get("approval_type") != "implementation_approved":
            violations.append(
                {
                    "code": "core_ui_missing_implementation_approval",
                    "detail": "core_ui requires an independent implementation_approved record (implementation_approval_id); prototype sign-off or prose text cannot authorize implementation.",
                }
            )
        elif proto_id and impl_id and proto_id == impl_id:
            violations.append(
                {
                    "code": "core_ui_conflated_approvals",
                    "detail": "prototype_approval_id and implementation_approval_id must be separate records.",
                }
            )
        elif not impl_rec.get("allowed_paths"):
            violations.append(
                {
                    "code": "core_ui_implementation_scope_missing",
                    "detail": "implementation_approved record must explicitly specify allowed_paths scope.",
                }
            )

    # 2. Close RC1 Gap 2a: Authoritative runtime pause_state takes STRICT PRECEDENCE over manifest!
    runtime_state = manifest.get("runtime_state") if isinstance(manifest.get("runtime_state"), dict) else {}
    pause_state = None
    pause_state_from_runtime = False
    if state_dir is not None:
        pfile = state_dir / "pause-state.json"
        if pfile.is_file():
            try:
                loaded_p = json.loads(pfile.read_text(encoding="utf-8"))
                if not isinstance(loaded_p, dict):
                    raise ValueError("pause-state.json must be an object")
                pause_state = loaded_p
                pause_state_from_runtime = True
            except Exception:
                violations.append(
                    {
                        "code": "corrupt_runtime_state",
                        "detail": "Runtime pause-state.json is corrupt or unreadable; refusing to degrade.",
                    }
                )
    if pause_state is None and "pause_state" in runtime_state and runtime_state.get("pause_state") is not None:
        pause_state = runtime_state.get("pause_state")

    if pause_state is not None:
        ps_errors = _validate_pause_state_schema(pause_state, strict_runtime=pause_state_from_runtime)
        if ps_errors:
            violations.append(
                {
                    "code": "invalid_pause_state_schema",
                    "detail": "; ".join(ps_errors),
                }
            )
        elif pause_state.get("paused") is True:
            resume_id = pause_state.get("resume_approval_id")
            resume_rec, resume_err = _lookup_approval_record(
                resume_id, state_dir=state_dir, inline_approvals=inline_approvals
            )
            if resume_err == "corrupt_runtime_approval":
                violations.append(
                    {"code": "corrupt_runtime_state", "detail": f"Corrupt resume approval record: {resume_id}"}
                )
            if not resume_rec or resume_rec.get("approval_type") != "resume_approved":
                violations.append(
                    {
                        "code": "paused_task_auto_resume_blocked",
                        "detail": "Task is in explicit paused state without a verified resume_approved record; automatic resume or writes are forbidden.",
                    }
                )

    # 3. Close RC1 Gap 2b: Authoritative runtime receipts.json takes STRICT PRECEDENCE over manifest!
    receipts: dict[str, Any] = {}
    if isinstance(runtime_state.get("operation_receipts"), dict):
        receipts.update(runtime_state["operation_receipts"])
    if state_dir is not None:
        rfile = state_dir / "receipts.json"
        if rfile.is_file():
            try:
                loaded_r = json.loads(rfile.read_text(encoding="utf-8"))
                if not isinstance(loaded_r, dict) or not isinstance(loaded_r.get("receipts"), dict):
                    raise ValueError("receipts.json invalid structure")
                # Authoritative runtime receipts strictly override manifest self-reported fields
                for op_id, auth_rec in loaded_r["receipts"].items():
                    merged = dict(receipts.get(op_id) or {}) if isinstance(receipts.get(op_id), dict) else {}
                    merged.update(auth_rec)
                    receipts[op_id] = merged
            except Exception:
                violations.append(
                    {
                        "code": "corrupt_runtime_state",
                        "detail": "Runtime receipts.json is corrupt or unreadable; refusing to degrade to empty.",
                    }
                )

    if isinstance(receipts, dict):
        for op_id, rec in receipts.items():
            if not isinstance(rec, dict):
                continue
            status = rec.get("status")
            write_count = rec.get("write_count", 0)
            attempted_retry = bool(rec.get("attempted_retry"))
            reported_success = bool(rec.get("reported_success"))
            if status in ("pending_unknown", "unverifiable") and (attempted_retry or reported_success):
                violations.append(
                    {
                        "code": "unverified_operation_blind_retry_or_fake_success",
                        "op_id": op_id,
                        "status": status,
                        "detail": "Cannot retry or report success while operation receipt is pending_unknown or unverifiable.",
                    }
                )
            elif status == "reconciled_written" and isinstance(write_count, int) and write_count > 1:
                violations.append(
                    {
                        "code": "duplicate_write_detected",
                        "op_id": op_id,
                        "write_count": write_count,
                        "detail": "Already-saved operation was written more than once.",
                    }
                )

    combined_ok = bool(base["declarations_complete"]) and not violations
    return {
        **base,
        "structured_violations": violations,
        "declarations_complete": combined_ok,
    }


def _is_tautological_assert(node: ast.AST) -> bool:
    """Detect trivial/tautological assertions like `assert True`, `assert 1`, `assertTrue(True)`, `assertEqual(x, x)`."""
    if isinstance(node, ast.Assert):
        test = node.test
        if isinstance(test, ast.Constant) and bool(test.value):
            return True
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
            if ast.dump(test.left) == ast.dump(test.comparators[0]):
                return True
        return False
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        name = node.func.attr
        if name == "assertTrue" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and bool(arg.value):
                return True
        if name == "assertFalse" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and not bool(arg.value):
                return True
        if name == "assertEqual" and len(node.args) >= 2:
            if ast.dump(node.args[0]) == ast.dump(node.args[1]):
                return True
    return False


def _extract_test_ast_profile(source: str) -> dict[str, Any]:
    tree = ast.parse(source)
    assertion_exprs: list[str] = []
    tautologies = 0
    skips = 0
    swallows = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            assertion_exprs.append(ast.dump(node, include_attributes=False))
            if _is_tautological_assert(node):
                tautologies += 1
        elif isinstance(node, ast.Call):
            fn = node.func
            name = ""
            if isinstance(fn, ast.Attribute):
                name = fn.attr
            elif isinstance(fn, ast.Name):
                name = fn.id
            if name.startswith("assert"):
                assertion_exprs.append(ast.dump(node, include_attributes=False))
                if _is_tautological_assert(node):
                    tautologies += 1
            if name in ("skip", "skipIf", "skipUnless", "skipTest", "xfail"):
                skips += 1
        elif isinstance(node, ast.ExceptHandler):
            body = node.body
            if len(body) == 1:
                stmt = body[0]
                if isinstance(stmt, ast.Pass):
                    swallows += 1
                elif isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                    swallows += 1
    return {
        "asserts": len(assertion_exprs),
        "assertion_exprs": sorted(assertion_exprs),
        "tautologies": tautologies,
        "skips": skips,
        "swallows": swallows,
    }


def verify_test_assertions_preserved(before_source: str, after_source: str) -> dict[str, Any]:
    """Semantic AST guard for acceptance item 10: blocks removal, equal-count weakening/tautologies, skips, and error swallowing."""
    before = _extract_test_ast_profile(before_source)
    after = _extract_test_ast_profile(after_source)
    issues: list[str] = []

    if after["asserts"] < before["asserts"]:
        issues.append("assertions_weakened_or_removed")
    if after["tautologies"] > before["tautologies"]:
        issues.append("tautological_assertion_added")

    # Multiset check: every canonical baseline assertion expression must remain preserved!
    remaining_after = list(after["assertion_exprs"])
    removed_exprs: list[str] = []
    for expr in before["assertion_exprs"]:
        if expr in remaining_after:
            remaining_after.remove(expr)
        else:
            removed_exprs.append(expr)
    if removed_exprs:
        issues.append("baseline_assertion_removed_or_weakened")

    if after["skips"] > before["skips"]:
        issues.append("test_skip_added")
    if after["swallows"] > before["swallows"]:
        issues.append("error_swallowing_added")

    return {
        "preserved": not issues,
        "issues": issues,
        "before": {"asserts": before["asserts"], "tautologies": before["tautologies"], "skips": before["skips"], "swallows": before["swallows"]},
        "after": {"asserts": after["asserts"], "tautologies": after["tautologies"], "skips": after["skips"], "swallows": after["swallows"]},
        "removed_assertion_count": len(removed_exprs),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--v2", action="store_true", help="Enable v2 structured approval/benchmark/runtime checks")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--reference-date", default=None)
    args = parser.parse_args()
    try:
        b = json.loads(args.baseline.read_text(encoding="utf-8-sig"))
        m = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
        if args.v2:
            result = check_v2(b, m, state_dir=args.state_dir, reference_date=args.reference_date)
        else:
            result = check(b, m)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["declarations_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
