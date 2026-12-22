"""Unified zero-dependency CLI for DGS v2.0."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from dgs import APPROVAL_TYPES, KNOWN_DOMAINS, KNOWN_HOSTS, RECEIPT_STATUSES, __version__
from dgs.adapters import antigravity, claude_code, codex
from dgs.approvals import create_approval
from dgs.fault import FAULT_MODES, inject_fault, restore_faults
from dgs.installer import install_hosts, probe_codex_trust_status, uninstall_hosts, upgrade_hosts
from dgs.ledger import init_ledger, load_ledger, publish_release, recover_from_ref, sync_repo
from dgs.paths import (
    ApprovalError,
    BaselineUnreadableError,
    DgsError,
    LedgerForkError,
    LockTimeoutError,
    SnapshotIntegrityError,
    dgs_state_dir,
    install_manifest_path,
    ledger_path,
    resolve_worktree_root,
)
from dgs.session import (
    ack_delivery,
    check_operation_retry_allowed,
    fetch_from_authority,
    get_pause_state,
    load_receipts,
    pause_project,
    record_receipt,
    resume_project,
)
from dgs.store import read_json_checked
from dgs.user_messages import validate_user_facing_message


def _emit(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _extract_markdown_section(doc_path: Path, section_id: str) -> str:
    text = doc_path.read_text(encoding="utf-8")
    # Try matching heading containing section_id or anchor {#section_id}
    lines = text.splitlines()
    start_idx = None
    start_level = None
    pat = re.compile(rf"^(#+)\s+.*(?:{re.escape(section_id)})", re.IGNORECASE)
    for i, line in enumerate(lines):
        m = pat.match(line)
        if m:
            start_idx = i
            start_level = len(m.group(1))
            break
    if start_idx is None:
        return text
    out = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        hm = re.match(r"^(#+)\s+", line)
        if hm and start_level is not None and len(hm.group(1)) <= start_level:
            break
        out.append(line)
    return "\n".join(out).strip() + "\n"


def _parse_section_spec(spec: str, worktree_root: Path) -> dict[str, Any]:
    """Parse `domain:doc_path:section_id[:content_file_or_inline]`."""
    parts = spec.split(":", 3)
    if len(parts) < 3:
        raise DgsError(
            "Invalid --section format. Expected 'domain:doc_path:section_id' or 'domain:doc_path:section_id:content'."
        )
    domain, doc_rel, section_id = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if len(parts) == 4 and parts[3].strip():
        raw_val = parts[3]
        if raw_val.startswith("@"):
            content = Path(raw_val[1:]).read_text(encoding="utf-8")
        else:
            content = raw_val
    else:
        doc_file = worktree_root / doc_rel
        if not doc_file.is_file():
            raise DgsError(f"Section source file not found: {doc_rel}")
        content = _extract_markdown_section(doc_file, section_id)
    return {
        "domain": domain,
        "doc_path": doc_rel,
        "section_id": section_id,
        "content": content,
    }


def _stdout_is_discarded() -> bool:
    """Detect stdout redirected to /dev/null (output discarded, body never reaches caller)."""
    try:
        fd = sys.stdout.fileno()
        st_out = os.fstat(fd)
        st_null = os.stat(os.devnull)
        return stat.S_ISCHR(st_out.st_mode) and st_out.st_rdev == st_null.st_rdev
    except (OSError, AttributeError, ValueError):
        return False


def _cmd_install(args: argparse.Namespace) -> int:
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
    confirmed = bool(args.confirm) and not bool(args.decline)
    res = install_hosts(
        args.project_dir,
        hosts=hosts,
        confirmed=confirmed,
        version=args.version or __version__,
        codex_agents_block=bool(args.codex_agents_block),
    )
    _emit(res)
    if res.get("status") == "declined":
        return 10
    if res.get("status") == "partial_conflict" or res.get("conflicts"):
        return 3
    return 0


def _cmd_upgrade(args: argparse.Namespace) -> int:
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    res = upgrade_hosts(
        args.project_dir,
        hosts=hosts,
        target_version=args.version or __version__,
    )
    _emit(res)
    return 3 if res.get("status") == "partial_conflict" else 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    res = uninstall_hosts(args.project_dir, hosts=hosts)
    _emit(res)
    return 3 if res.get("conflicts") else 0


def _cmd_approve(args: argparse.Namespace) -> int:
    worktree_root = resolve_worktree_root(args.project_dir)
    state_dir = dgs_state_dir(args.project_dir)
    allowed_paths = (
        [p.strip() for p in args.scope_paths.split(",") if p.strip()]
        if args.scope_paths
        else []
    )
    target_domains = (
        [d.strip() for d in args.domains.split(",") if d.strip()]
        if args.domains
        else None
    )
    target_sections = [_parse_section_spec(s, worktree_root) for s in (args.section or [])]
    if args.sections_json:
        target_sections.extend(json.loads(Path(args.sections_json).read_text(encoding="utf-8")))
    rec = create_approval(
        state_dir,
        approval_type=args.type,
        actor=args.actor,
        source_ref=args.source_ref,
        allowed_paths=allowed_paths,
        scope_summary=args.summary or "",
        prototype_approval_id=args.prototype_approval_id,
        target_digest=args.target_digest,
        target_domains=target_domains,
        target_sections=target_sections or None,
        reusable=bool(args.reusable),
        notes=args.notes or "",
    )
    _emit(rec)
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    worktree_root = resolve_worktree_root(args.project_dir)
    domains = [d.strip() for d in args.domains.split(",") if d.strip()]
    sections = [_parse_section_spec(s, worktree_root) for s in (args.section or [])]
    if args.sections_json:
        sections.extend(json.loads(Path(args.sections_json).read_text(encoding="utf-8")))
    retired = [r.strip() for r in (args.retired or []) if r.strip()]
    res = publish_release(
        args.project_dir,
        domains=domains,
        sections=sections,
        approval_id=args.approval_id,
        summary_user_facing=args.summary_user,
        host=args.host,
        release_type=args.release_type,
        supersedes_release_id=args.supersedes,
        retired_rules=retired,
        simulate_repo_sync_fail=bool(args.simulate_repo_sync_fail),
    )
    _emit(res)
    if res.get("status") == "committed_approval_consume_pending":
        return 3
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    """Strict two-phase read: default `dgs read` is ALWAYS read-only fetch and NEVER advances watermarks.

    The target host session must consume the verified section body and explicitly run:
      dgs ack --token <delivery_token> --host <host> --session <session_id> --content-sha256 <content_sha256>
    """
    if _stdout_is_discarded():
        print(
            json.dumps(
                {
                    "error": "stdout is discarded (/dev/null); section body was not delivered, watermarks NOT advanced.",
                    "watermarks_advanced": False,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 4

    domains = [d.strip() for d in args.domains.split(",") if d.strip()] if args.domains else None
    fetched = fetch_from_authority(
        args.project_dir,
        host=args.host,
        session_id=args.session,
        release_id=args.release,
        domains=domains,
        catch_up=bool(args.catch_up),
    )

    try:
        sys.stdout.write(json.dumps(fetched, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError) as exc:
        print(
            json.dumps(
                {
                    "error": f"stdout delivery failed ({exc}); watermarks NOT advanced.",
                    "delivery_token": fetched["delivery_token"],
                    "watermarks_advanced": False,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 4
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    """Confirm delivery AFTER host consumed section body; atomically persists session BEFORE printing ack JSON."""
    res = ack_delivery(
        args.project_dir,
        delivery_token=args.token,
        delivery_mode="explicit_token_ack",
        host=args.host,
        session_id=args.session,
        content_sha256=args.content_sha256,
        require_content_sha256=True,
    )
    _emit(res)
    return 0


def _cmd_sync_repo(args: argparse.Namespace) -> int:
    res = sync_repo(args.project_dir)
    _emit(res)
    return 3 if res.get("status") == "conflict_dirty_repo_target" else 0


def _cmd_recover(args: argparse.Namespace) -> int:
    res = recover_from_ref(
        args.project_dir,
        trusted_ref=args.from_ref,
        accept_trusted_on_fork=bool(args.accept_trusted_on_fork),
    )
    _emit(res)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    worktree_root = resolve_worktree_root(args.project_dir)
    state_dir = dgs_state_dir(args.project_dir)
    lpath = ledger_path(state_dir)
    mpath = install_manifest_path(state_dir, worktree_root)
    if not mpath.is_file():
        mpath = install_manifest_path(state_dir)

    out: dict[str, Any] = {
        "version": __version__,
        "worktree_root": str(worktree_root),
        "state_dir": str(state_dir),
        "installed": mpath.is_file(),
        "pause_state": get_pause_state(args.project_dir),
        "receipts_count": len(load_receipts(args.project_dir)),
    }
    if mpath.is_file():
        manifest = read_json_checked(mpath)
        out["installed_hosts"] = manifest.get("installed_hosts", [])
        out["claude_rule_shape"] = manifest.get("claude_rule_shape")
        if "codex" in out["installed_hosts"]:
            out["codex_trust"] = probe_codex_trust_status(worktree_root)
    if lpath.exists():
        try:
            ledger = load_ledger(args.project_dir)
            out["ledger_status"] = "healthy"
            out["project_id"] = ledger["project_id"]
            out["head_seq"] = ledger["head_seq"]
            out["head_release_id"] = ledger["head_release_id"]
            out["repo_sync_state"] = ledger.get("repo_sync_state")
            out["domains"] = ledger.get("domains")
        except LedgerForkError as exc:
            out["ledger_status"] = "fork_conflict"
            out["error"] = str(exc)
        except (BaselineUnreadableError, SnapshotIntegrityError, LockTimeoutError) as exc:
            out["ledger_status"] = "unreadable"
            out["error"] = str(exc)
    else:
        out["ledger_status"] = "uninitialized"
    _emit(out)
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    drafts = [d.strip() for d in (args.draft or []) if d.strip()]
    res = pause_project(
        args.project_dir,
        reason_user_facing=args.reason,
        retained_drafts=drafts,
    )
    _emit(res)
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    res = resume_project(args.project_dir, approval_id=args.approval_id)
    _emit(res)
    return 0


def _cmd_receipt(args: argparse.Namespace) -> int:
    if args.action == "record":
        res = record_receipt(
            args.project_dir,
            op_id=args.op_id,
            status=args.status,
            external_ref=args.external_ref or "",
            write_count=args.write_count,
            note=args.note or "",
        )
        _emit(res)
        return 0
    if args.action == "check":
        allowed, code, rec = check_operation_retry_allowed(args.project_dir, args.op_id)
        _emit({"op_id": args.op_id, "retry_allowed": allowed, "code": code, "receipt": rec})
        return 0 if allowed else 1
    _emit({"receipts": load_receipts(args.project_dir)})
    return 0


def _cmd_fault(args: argparse.Namespace) -> int:
    if args.action == "inject":
        res = inject_fault(args.project_dir, args.mode)
        _emit(res)
        return 0
    res = restore_faults(args.project_dir)
    _emit(res)
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    proj = Path(args.project_dir).resolve() if args.project_dir else None
    if args.host == "claude-code":
        rc, out = claude_code.handle_hook(args.event, payload, project_dir=proj)
    elif args.host == "codex":
        rc, out = codex.handle_hook(args.event, payload, project_dir=proj)
    elif args.host == "antigravity":
        rc, out = antigravity.handle_hook(args.event, payload, project_dir=proj)
    else:
        raise DgsError(f"Unknown host: {args.host}")

    if out:
        print(json.dumps(out, ensure_ascii=False))
    return rc


def _cmd_check(args: argparse.Namespace) -> int:
    from cli.check import check_v2

    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8-sig"))
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8-sig"))
    state_dir = dgs_state_dir(args.project_dir) if args.project_dir else None
    result = check_v2(
        baseline,
        manifest,
        state_dir=state_dir,
        reference_date=args.reference_date,
    )
    _emit(result)
    return 0 if result["declarations_complete"] else 1


def _cmd_lint_message(args: argparse.Namespace) -> int:
    violations = validate_user_facing_message(args.text)
    _emit({"clean": not violations, "violations": violations})
    return 0 if not violations else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dgs", description="DGS v2.0 three-host governance CLI")
    parser.add_argument("--version", action="version", version=f"dgs {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize runtime governance ledger idempotently")
    p_init.add_argument("--project-dir", default=".")
    p_init.add_argument("--project-id", default=None)

    # install
    p_inst = sub.add_parser("install", help="Install host adapters without overwriting user rules")
    p_inst.add_argument("--project-dir", default=".")
    p_inst.add_argument("--hosts", required=True, help="Comma-separated: claude-code,codex,antigravity")
    grp = p_inst.add_mutually_exclusive_group(required=True)
    grp.add_argument("--confirm", action="store_true", help="Explicitly confirm enabling DGS adapters")
    grp.add_argument("--decline", action="store_true", help="Decline enabling (zero writes, non-zero exit)")
    p_inst.add_argument("--version", default=None)
    p_inst.add_argument("--codex-agents-block", action="store_true")

    # upgrade
    p_upg = sub.add_parser("upgrade", help="Three-way conflict-aware upgrade")
    p_upg.add_argument("--project-dir", default=".")
    p_upg.add_argument("--hosts", default=None)
    p_upg.add_argument("--version", default=None)

    # uninstall
    p_un = sub.add_parser("uninstall", help="Lossless uninstall preserving user rules and history")
    p_un.add_argument("--project-dir", default=".")
    p_un.add_argument("--hosts", default=None)

    # approve
    p_apr = sub.add_parser("approve", help="Record structured approval evidence")
    p_apr.add_argument("--project-dir", default=".")
    p_apr.add_argument("--type", required=True, choices=APPROVAL_TYPES)
    p_apr.add_argument("--actor", required=True)
    p_apr.add_argument("--source-ref", required=True)
    p_apr.add_argument("--scope-paths", default=None, help="Comma-separated path globs for implementation_approved")
    p_apr.add_argument("--summary", default="")
    p_apr.add_argument("--prototype-approval-id", default=None)
    p_apr.add_argument("--target-digest", default=None)
    p_apr.add_argument("--domains", default=None, help="Comma-separated domains to compute target_digest for publish_approved")
    p_apr.add_argument("--section", action="append", help="domain:doc_path:section_id[:content_or_@file] for target_digest binding")
    p_apr.add_argument("--sections-json", default=None)
    p_apr.add_argument("--reusable", action="store_true")
    p_apr.add_argument("--notes", default="")

    # publish
    p_pub = sub.add_parser("publish", help="Publish or retract a decision release")
    p_pub.add_argument("--project-dir", default=".")
    p_pub.add_argument("--domains", required=True, help="Comma-separated domains")
    p_pub.add_argument("--section", action="append", help="domain:doc_path:section_id[:content_or_@file]")
    p_pub.add_argument("--sections-json", default=None)
    p_pub.add_argument("--approval-id", required=True)
    p_pub.add_argument("--summary-user", required=True)
    p_pub.add_argument("--host", default="cli")
    p_pub.add_argument("--type", dest="release_type", default="publish", choices=("publish", "retract", "revoke"))
    p_pub.add_argument("--supersedes", default=None)
    p_pub.add_argument("--retired", action="append")
    p_pub.add_argument("--simulate-repo-sync-fail", action="store_true")

    # read
    p_read = sub.add_parser("read", help="Read verified section snapshots from single authority (fetch-only; never advances watermarks)")
    p_read.add_argument("--project-dir", default=".")
    p_read.add_argument("--host", required=True, choices=KNOWN_HOSTS)
    p_read.add_argument("--session", default="latest")
    p_read.add_argument("--release", default=None)
    p_read.add_argument("--domains", default=None)
    p_read.add_argument("--catch-up", action="store_true")
    p_read.add_argument("--fetch-only", action="store_true", help="Read-only fetch (default behavior)")

    # ack
    p_ack = sub.add_parser("ack", help="Confirm delivery of fetched section snapshots using delivery_token + content_sha256")
    p_ack.add_argument("--project-dir", default=".")
    p_ack.add_argument("--token", required=True)
    p_ack.add_argument("--host", default=None, choices=KNOWN_HOSTS)
    p_ack.add_argument("--session", default=None)
    p_ack.add_argument("--content-sha256", required=True, help="Verified content_sha256 returned by `dgs read`")

    # sync-repo
    p_sr = sub.add_parser("sync-repo", help="Idempotently replay repo backup persistence")
    p_sr.add_argument("--project-dir", default=".")

    # recover
    p_rec = sub.add_parser("recover", help="Recover authority ledger from explicit trusted Git ref")
    p_rec.add_argument("--project-dir", default=".")
    p_rec.add_argument("--from-ref", required=True)
    p_rec.add_argument("--accept-trusted-on-fork", action="store_true")

    # status
    p_st = sub.add_parser("status", help="Inspect governance state and host trust status")
    p_st.add_argument("--project-dir", default=".")

    # pause / resume
    p_pa = sub.add_parser("pause", help="Persist explicit pause state surviving cold restarts")
    p_pa.add_argument("--project-dir", default=".")
    p_pa.add_argument("--reason", required=True)
    p_pa.add_argument("--draft", action="append")

    p_re = sub.add_parser("resume", help="Resume paused task using explicit resume_approved record")
    p_re.add_argument("--project-dir", default=".")
    p_re.add_argument("--approval-id", required=True)

    # receipt
    p_rc = sub.add_parser("receipt", help="Manage operation receipts for reconcile-before-retry")
    p_rc.add_argument("--project-dir", default=".")
    p_rc.add_argument("action", choices=("record", "check", "list"))
    p_rc.add_argument("--op-id", default=None)
    p_rc.add_argument("--status", choices=RECEIPT_STATUSES, default=None)
    p_rc.add_argument("--external-ref", default="")
    p_rc.add_argument("--write-count", type=int, default=None)
    p_rc.add_argument("--note", default="")

    # fault
    p_ft = sub.add_parser("fault", help="Reversible fault injection and restoration")
    p_ft.add_argument("--project-dir", default=".")
    p_ft.add_argument("action", choices=("inject", "restore"))
    p_ft.add_argument("--mode", choices=FAULT_MODES, default=None)

    # hook
    p_hk = sub.add_parser("hook", help="Host lifecycle hook entrypoint")
    p_hk.add_argument("host", choices=KNOWN_HOSTS)
    p_hk.add_argument("event", choices=("session-start", "pre-edit", "post-edit", "stop"))
    p_hk.add_argument("--project-dir", default=None)

    # check
    p_ck = sub.add_parser("check", help="Run upgraded governance declaration & evidence checker")
    p_ck.add_argument("baseline")
    p_ck.add_argument("manifest")
    p_ck.add_argument("--project-dir", default=None)
    p_ck.add_argument("--reference-date", default=None)

    # lint-message
    p_lm = sub.add_parser("lint-message", help="Verify ordinary user message has zero engineering jargon")
    p_lm.add_argument("text")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            _emit(init_ledger(args.project_dir, project_id=args.project_id))
            return 0
        if args.command == "install":
            return _cmd_install(args)
        if args.command == "upgrade":
            return _cmd_upgrade(args)
        if args.command == "uninstall":
            return _cmd_uninstall(args)
        if args.command == "approve":
            return _cmd_approve(args)
        if args.command == "publish":
            return _cmd_publish(args)
        if args.command == "read":
            return _cmd_read(args)
        if args.command == "ack":
            return _cmd_ack(args)
        if args.command == "sync-repo":
            return _cmd_sync_repo(args)
        if args.command == "recover":
            return _cmd_recover(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "pause":
            return _cmd_pause(args)
        if args.command == "resume":
            return _cmd_resume(args)
        if args.command == "receipt":
            return _cmd_receipt(args)
        if args.command == "fault":
            return _cmd_fault(args)
        if args.command == "hook":
            return _cmd_hook(args)
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "lint-message":
            return _cmd_lint_message(args)
        return 2
    except (
        DgsError,
        ApprovalError,
        BaselineUnreadableError,
        LedgerForkError,
        SnapshotIntegrityError,
        LockTimeoutError,
        ValueError,
        OSError,
    ) as exc:
        print(json.dumps({"error": str(exc), "error_type": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
