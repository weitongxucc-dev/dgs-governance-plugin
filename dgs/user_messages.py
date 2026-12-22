"""User-facing natural-language prompts and anti-jargon sanitization validator.

Ordinary user prompts MUST NEVER expose internal field names, CLI commands,
error codes, stack traces, or filesystem paths.
"""

from __future__ import annotations

import re

FORBIDDEN_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"effective[-_]ledger", "internal_ledger_name"),
    (r"domain_watermarks", "internal_field_domain_watermarks"),
    (r"repo_sync_state", "internal_field_repo_sync_state"),
    (r"prev_release_id", "internal_field_prev_release_id"),
    (r"release_id", "internal_field_release_id"),
    (r"approval_evidence", "internal_field_approval_evidence"),
    (r"approval_id", "internal_field_approval_id"),
    (r"doc_blob_sha", "internal_field_doc_blob_sha"),
    (r"content_sha256", "internal_field_content_sha256"),
    (r"pause_state", "internal_field_pause_state"),
    (r"operation_receipts", "internal_field_operation_receipts"),
    (r"install[-_]manifest", "internal_file_install_manifest"),
    (r"\bseq\s*[:=]", "internal_field_seq"),
    (r"\bdgs\s+(?:read|publish|recover|sync-repo|fault|install|upgrade|uninstall|hook)\b", "cli_command"),
    (r"--[a-z][a-z0-9-]+", "cli_flag"),
    (r"\bgit\s+[a-z-]+", "git_command"),
    (r"\bpython3?\b", "runtime_command"),
    (r"\b(?:ERR_[A-Z0-9_]+|EACCES|ENOENT|EINVAL|EXIT[_ ]?CODE\s*\d+|HTTP\s*\d{3})\b", "error_code"),
    (r"\b(?:Traceback|Exception|Error:)\b", "stack_or_exception"),
    (r"(?:/Users/|/tmp/|/private/|/var/|~/.|\b[A-Za-z]:\\|\.git/)", "filesystem_path"),
    (r"\.(?:json|yaml|yml|toml|py|sh)\b", "internal_file_extension"),
)


def validate_user_facing_message(text: str) -> list[str]:
    """Return a list of violation codes if text leaks engineering jargon."""
    if not isinstance(text, str) or not text.strip():
        return ["empty_message"]
    violations: list[str] = []
    for pattern, code in FORBIDDEN_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            violations.append(code)
    return violations


def assert_user_facing_clean(text: str) -> str:
    violations = validate_user_facing_message(text)
    if violations:
        raise ValueError(
            "User-facing message contains forbidden engineering terms: "
            + ", ".join(violations)
        )
    return text


def msg_rule_updated(summary_user_facing: str | None = None) -> str:
    if summary_user_facing and not validate_user_facing_message(summary_user_facing):
        return summary_user_facing.strip()
    return "规则已更新，当前改动需要先同步最新要求后再继续。已有草稿已保留。"


def msg_baseline_unreadable() -> str:
    return (
        "当前规则暂时无法读取，为避免按旧方式误改，已暂停本次保存并保留你的草稿。"
        "请待规则恢复正常后再重新尝试。"
    )


def msg_fork_conflict() -> str:
    return (
        "检测到规则记录存在冲突分叉，为避免覆盖有效约定，已暂停本次改动并保留你的草稿。"
        "请先确认以哪一份规则为准，恢复后再继续。"
    )


def msg_task_paused(reason_user_facing: str | None = None) -> str:
    if reason_user_facing and not validate_user_facing_message(reason_user_facing):
        return f"当前任务已暂停（{reason_user_facing.strip()}），不会自动继续修改，已有草稿已保留。请等你明确恢复后再继续。"
    return "当前任务已暂停，不会自动继续执行或写入，已有草稿已保留。请等你明确恢复后再继续。"


def msg_receipt_pending_or_written(already_written: bool = False) -> str:
    if already_written:
        return "上次操作已经完成，已阻止重复写入并保留当前内容。你可以直接查看已有结果。"
    return (
        "上次保存结果尚未核实，为避免重复写入，已暂停本次操作并保留你的草稿。"
        "请先确认上次是否已成功保存，再决定是否重试。"
    )


def msg_approval_required() -> str:
    return (
        "当前改动超出了已确认的授权范围，已暂停本次写入并保留你的草稿。"
        "请明确确认改动范围后再继续。"
    )
