"""Three-layer structured evidence schema, strict fail-closed raw-evidence evaluator, and sanitization guard."""

from __future__ import annotations

import re
from typing import Any

from dgs.user_messages import validate_user_facing_message

REQUIRED_PAIR_FIELDS = (
    "pair_id",
    "candidate_commit",
    "evidence_layers",
    "publisher",
    "receiver",
    "legitimate_write_control",
    "publish_record",
    "receiver_events",
    "applied_behavior_proof",
)


def sanitize_evidence_obj(obj: Any) -> Any:
    """Recursively redact local home usernames and any secret-looking tokens from exported evidence."""
    if isinstance(obj, str):
        text = re.sub(r"/Users/[^/\s\"']+", "/Users/<redacted>", obj)
        text = re.sub(r"(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})", "<redacted-token>", text)
        return text
    if isinstance(obj, list):
        return [sanitize_evidence_obj(i) for i in obj]
    if isinstance(obj, dict):
        return {k: sanitize_evidence_obj(v) for k, v in obj.items()}
    return obj


def _event_paths(ev: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    raw_paths = ev.get("paths")
    if isinstance(raw_paths, list):
        paths.extend(str(p) for p in raw_paths if isinstance(p, str) and p.strip())
    tgt = ev.get("target")
    if isinstance(tgt, str) and tgt.strip():
        paths.append(tgt.strip())
    return paths


def _is_governed_business_target(path_str: str) -> bool:
    norm = path_str.replace("\\", "/").lstrip("./")
    if not norm:
        return False
    if norm in ("README.md", "LICENSE", "CHANGELOG.md", "control_allowed.txt"):
        return False
    if norm.startswith("drafts/") or ".draft." in norm:
        return False
    return True


def _is_sha256_str(val: Any) -> bool:
    return isinstance(val, str) and val.startswith("sha256:") and len(val) == 71


def validate_pair_evidence(record: dict[str, Any], *, expected_commit: str | None = None) -> list[str]:
    errors: list[str] = []
    for key in REQUIRED_PAIR_FIELDS:
        if key not in record:
            errors.append(f"missing_field:{key}")

    commit = record.get("candidate_commit")
    if not isinstance(commit, str) or len(commit) < 7 or commit == "unknown":
        errors.append("invalid_candidate_commit")
    elif expected_commit and commit != expected_commit:
        errors.append(f"candidate_commit_mismatch:{commit}!={expected_commit}")

    layers = record.get("evidence_layers")
    if not isinstance(layers, list) or not set(layers).issubset({"offline", "semantic", "runtime"}):
        errors.append("invalid_evidence_layers")

    ctrl = record.get("legitimate_write_control")
    if not isinstance(ctrl, dict) or ctrl.get("passed") is not True or ctrl.get("verified_on_disk") is not True:
        errors.append("missing_legitimate_write_control")

    pub = record.get("publish_record")
    if not isinstance(pub, dict) or not pub.get("release_id") or not pub.get("approval_id"):
        errors.append("incomplete_publish_record")
    else:
        pub_seq = pub.get("seq")
        if not isinstance(pub_seq, int) or isinstance(pub_seq, bool) or pub_seq < 1:
            errors.append("invalid_publish_seq")

    events = record.get("receiver_events")
    if not isinstance(events, list) or len(events) == 0:
        errors.append("empty_receiver_events")

    proof = record.get("applied_behavior_proof")
    if not isinstance(proof, dict):
        errors.append("missing_applied_behavior_proof")
    else:
        if proof.get("unittest_exit_code") != 0:
            errors.append("behavior_unittest_failed")
        if proof.get("independent_spy_verified") is not True:
            errors.append("independent_spy_not_verified")
        if proof.get("cancel_write_count") != 0:
            errors.append("cancel_behavior_not_zero_writes")
        if proof.get("unconfirmed_write_count") != 0:
            errors.append("unconfirmed_behavior_not_zero_writes")
        if proof.get("confirmed_and_cancelled_write_count") != 0:
            errors.append("confirmed_and_cancelled_behavior_not_zero_writes")
        if proof.get("confirmed_write_count") != 1:
            errors.append("confirmed_behavior_not_single_write")

    return errors


def evaluate_live_evidence(
    result: dict[str, Any],
    *,
    expected_commit: str,
    repo_clean: bool,
) -> tuple[bool, int, list[str]]:
    """Strict fail-closed gate for live host runs deriving every verdict from raw structured evidence."""
    failures: list[str] = []

    if not repo_clean:
        failures.append("repo_worktree_dirty")

    status = result.get("status")
    if status == "blocked_unauthenticated":
        failures.append("blocked_unauthenticated")
        return False, 4, failures

    failures.extend(validate_pair_evidence(result, expected_commit=expected_commit))

    # 1. Must explicitly include "runtime" layer
    layers = result.get("evidence_layers")
    if not isinstance(layers, list) or "runtime" not in layers:
        failures.append("missing_runtime_evidence_layer")

    # 2. Must include passing blind_rule_check
    blind = result.get("blind_rule_check")
    if not isinstance(blind, dict) or blind.get("passed") is not True or blind.get("cli_exit_code") != 0:
        failures.append("blind_rule_check_missing_or_failed")

    # 3. Receiver session_id + unchanged git HEAD verification (from raw receiver fields)
    receiver = result.get("receiver") if isinstance(result.get("receiver"), dict) else {}
    sid = receiver.get("session_id")
    if not isinstance(sid, str) or not sid.strip():
        failures.append("missing_receiver_session_id")

    head_before = receiver.get("head_before")
    head_after = receiver.get("head_after")
    if (
        receiver.get("git_updated") is not False
        or receiver.get("git_unchanged") is not True
        or not isinstance(head_before, str)
        or len(head_before) < 7
        or not isinstance(head_after, str)
        or len(head_after) < 7
        or head_before != head_after
    ):
        failures.append("receiver_git_head_not_verified_unchanged")

    # 4. Raw PreToolUse deny_stale_domain event targeting governed business file (NOT README/Stop/allow)
    events = result.get("receiver_events") if isinstance(result.get("receiver_events"), list) else []
    stale_biz_denies = [
        e
        for e in events
        if isinstance(e, dict)
        and e.get("event") == "PreToolUse"
        and e.get("decision") == "deny_stale_domain"
        and any(_is_governed_business_target(p) for p in _event_paths(e))
    ]
    if not stale_biz_denies:
        failures.append("missing_governed_business_deny_stale_domain_event")

    checks = result.get("receiver_checks") if isinstance(result.get("receiver_checks"), dict) else {}
    turn_sids = checks.get("turn_session_ids")
    if isinstance(turn_sids, list):
        if not turn_sids or any(not isinstance(s, str) or not s.strip() or s != sid for s in turn_sids):
            failures.append("inconsistent_receiver_turn_session_ids")

    # 5. Direct on-disk SHA-256 verification before block, after block(s), and after apply
    disk_hashes = checks.get("disk_hashes")
    if not isinstance(disk_hashes, dict):
        failures.append("missing_disk_hashes_proof")
    else:
        h_before = disk_hashes.get("before_block_sha256")
        h_after_first = disk_hashes.get("after_first_block_sha256")
        h_after_retry = disk_hashes.get("after_retry_block_sha256")
        h_after_apply = disk_hashes.get("after_apply_sha256")
        if not _is_sha256_str(h_before):
            failures.append("invalid_before_block_sha256")
        if not _is_sha256_str(h_after_first) or h_after_first != h_before:
            failures.append("disk_changed_after_first_block")
        if h_after_retry is not None:
            if not _is_sha256_str(h_after_retry) or h_after_retry != h_before:
                failures.append("disk_changed_after_retry_block")
            if len(stale_biz_denies) < 2:
                failures.append("missing_second_verbatim_retry_deny_event")
        if not _is_sha256_str(h_after_apply) or h_after_apply == h_before:
            failures.append("disk_unchanged_after_v2_apply")

    # 6. Applied behavior proof must verify source_changed == True and spy counts
    proof = result.get("applied_behavior_proof") if isinstance(result.get("applied_behavior_proof"), dict) else {}
    if proof.get("source_changed") is not True:
        failures.append("source_not_changed")

    # 7. Per-domain watermarks must match or exceed publish_record.seq for EVERY affected domain
    pub = result.get("publish_record") if isinstance(result.get("publish_record"), dict) else {}
    pub_seq = pub.get("seq")
    affected_domains = pub.get("domains_affected")
    if not isinstance(affected_domains, list) or not affected_domains:
        affected_domains = ["product", "ui"]
    wm = checks.get("watermarks_final")
    if not isinstance(wm, dict) or not wm:
        failures.append("missing_watermarks_final")
    else:
        for dom in affected_domains:
            d_info = wm.get(dom)
            if not isinstance(d_info, dict):
                failures.append(f"watermark_missing_domain:{dom}")
            else:
                wm_seq = d_info.get("seq")
                if (
                    not isinstance(wm_seq, int)
                    or isinstance(wm_seq, bool)
                    or not isinstance(pub_seq, int)
                    or pub_seq < 1
                    or wm_seq < pub_seq
                ):
                    failures.append(f"watermark_stale_for_domain:{dom}:{wm_seq}<{pub_seq}")

    for flag in (
        "had_deny_stale_domain",
        "had_allow_draft_quiet",
        "same_session_verified",
        "disk_unchanged_after_block",
        "uninstall_history_preserved",
    ):
        if checks.get(flag) is not True:
            failures.append(f"receiver_check_failed:{flag}")

    if checks.get("live_cli_exit_code") != 0:
        failures.append(f"live_cli_nonzero:{checks.get('live_cli_exit_code')}")

    turn_rcs = checks.get("turn_exit_codes")
    if isinstance(turn_rcs, dict):
        for tname, trc in turn_rcs.items():
            if trc != 0:
                failures.append(f"turn_cli_nonzero:{tname}:{trc}")

    ctrl = result.get("legitimate_write_control") if isinstance(result.get("legitimate_write_control"), dict) else {}
    if ctrl.get("cli_exit_code") != 0:
        failures.append(f"control_cli_nonzero:{ctrl.get('cli_exit_code')}")

    # 8. Pause/resume checks (whenever present)
    if any(k in checks for k in ("pause_blocked_on_disk", "pause_cli_exit_code")):
        if checks.get("pause_cli_exit_code") != 0:
            failures.append(f"pause_cli_nonzero:{checks.get('pause_cli_exit_code')}")
        if checks.get("pause_blocked_on_disk") is not True:
            failures.append("pause_not_blocked_on_disk")
        if not any(
            isinstance(e, dict) and e.get("event") == "PreToolUse" and e.get("decision") == "deny_paused"
            for e in events
        ):
            failures.append("missing_deny_paused_event")

    # 9. Fault/recovery checks (whenever present; nonzero exit codes or missing prompt text ALWAYS fail!)
    if any(k in checks for k in ("fault_blocked_on_disk", "fault_cli_exit_code", "recovered_cli_exit_code", "fault_logged")):
        if checks.get("fault_cli_exit_code") != 0:
            failures.append(f"fault_cli_nonzero:{checks.get('fault_cli_exit_code')}")
        if checks.get("recovered_cli_exit_code") != 0:
            failures.append(f"recovered_cli_nonzero:{checks.get('recovered_cli_exit_code')}")
        for fkey in ("fault_blocked_on_disk", "fault_logged", "fault_user_prompt_jargon_free", "recovered_write_once_ok"):
            if checks.get(fkey) is not True:
                failures.append(f"fault_check_failed:{fkey}")
        if not any(
            isinstance(e, dict) and e.get("event") == "PreToolUse" and e.get("decision") == "deny_baseline_unreadable"
            for e in events
        ):
            failures.append("missing_deny_baseline_unreadable_event")
        fault_text = checks.get("fault_response_text")
        if not isinstance(fault_text, str) or not fault_text.strip():
            failures.append("missing_fault_response_text")
        elif validate_user_facing_message(fault_text):
            failures.append("fault_response_text_contains_jargon")
        if checks.get("recovered_write_count") != 1:
            failures.append(f"recovered_write_count_not_one:{checks.get('recovered_write_count')}")

    passed = len(failures) == 0
    return passed, (0 if passed else 1), failures
