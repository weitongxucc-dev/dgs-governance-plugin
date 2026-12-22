"""Idempotent, lossless installer, three-way conflict upgrader, and zero-loss uninstaller.

Hardened guarantees:
  - Python 3.10+ zero-dependency compatible (stdlib TOML fallback when tomllib is absent).
  - Per-worktree install manifests under `<git-common-dir>/dgs/install-manifests/<wt_hash>.json`
    so multi-worktree installs/uninstalls never clobber sibling worktrees.
  - Strict zero-byte idempotent reinstall (skips rewriting manifest when nothing changed).
  - First-install AND same-version reinstall conflict guards: NEVER overwrite existing user
    files (Skill/plugin/rules) or user-modified managed blocks/JSON hooks.
  - All-handlers Codex trust probe: requires ALL DGS-managed handlers to be enabled & trusted
    in $CODEX_HOME/config.toml before reporting `trusted`.
  - Incremental manifest checkpointing when writes occur to avoid untracked orphans on failure.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    import tomllib as _tomllib
except ModuleNotFoundError:  # Python 3.10 fallback (P3-12)
    _tomllib = None

from dgs import KNOWN_HOSTS, SCHEMA_VERSION, __version__
from dgs.ledger import init_ledger
from dgs.lock import FileLock
from dgs.paths import (
    DgsError,
    dgs_state_dir,
    install_manifest_path,
    lock_path,
    resolve_worktree_root,
    sha256_text,
    utc_now_iso,
)
from dgs.store import atomic_write_json, atomic_write_text, read_json_checked

DGS_REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT_PATH = DGS_REPO_ROOT / "cli" / "dgs.py"
SKILL_SOURCE_PATH = DGS_REPO_ROOT / "skills" / "dgs-governance" / "SKILL.md"

MANAGED_END_MARKER = "<!-- dgs-managed:end -->"
HOOK_ID_RE = re.compile(r"dgs-hook-id:(dgs-[a-z0-9-]+)")

EVENT_TO_SNAKE = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "PreToolUse": "pre_tool_use",
    "PermissionRequest": "permission_request",
    "PostToolUse": "post_tool_use",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "Stop": "stop",
    "Interrupt": "interrupt",
}


def _parse_toml_minimal(text: str) -> dict[str, Any]:
    """Minimal pure-stdlib TOML parser fallback for Python 3.10 (covers projects & hooks.state tables)."""
    root: dict[str, Any] = {}
    current = root
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            header = line[1:-1].strip()
            # Split dotted keys respecting quoted segments like projects."/a/b"
            parts: list[str] = []
            buf: list[str] = []
            in_q: str | None = None
            esc = False
            for ch in header:
                if esc:
                    buf.append(ch)
                    esc = False
                    continue
                if ch == "\\" and in_q == '"':
                    esc = True
                    continue
                if ch in ('"', "'"):
                    if in_q is None:
                        in_q = ch
                    elif in_q == ch:
                        in_q = None
                    else:
                        buf.append(ch)
                    continue
                if ch == "." and in_q is None:
                    parts.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            if buf:
                parts.append("".join(buf).strip())
            node = root
            for part in parts:
                node = node.setdefault(part, {})
            current = node
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().strip('"').strip("'")
            val_s = v.strip()
            if val_s.startswith('"') and val_s.endswith('"'):
                val: Any = val_s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            elif val_s.startswith("'") and val_s.endswith("'"):
                val = val_s[1:-1]
            elif val_s.lower() == "true":
                val = True
            elif val_s.lower() == "false":
                val = False
            else:
                try:
                    val = int(val_s)
                except ValueError:
                    val = val_s
            current[key] = val
    return root


def parse_toml(text: str) -> dict[str, Any]:
    if _tomllib is not None:
        return _tomllib.loads(text)
    return _parse_toml_minimal(text)


def _hook_id(host: str, cli_ev: str) -> str:
    return f"dgs-{host}-{cli_ev}"


def _hook_command(host: str, event: str, cli_path: Path | None = None) -> str:
    script = str((cli_path or CLI_SCRIPT_PATH).resolve())
    py = sys.executable or "python3"
    return f'"{py}" -B "{script}" hook {host} {event} # dgs-hook-id:{_hook_id(host, event)}'


def _extract_dgs_hook_id(handler: Any) -> str | None:
    if not isinstance(handler, dict):
        return None
    cmd = str(handler.get("command", ""))
    m = HOOK_ID_RE.search(cmd)
    return m.group(1) if m else None


def _canonical_hook_entry_sha(event: str, matcher: Any, handler: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"event": event, "matcher": matcher, "handler": handler},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256_text(canonical)


_KNOWN_HOST_MATCHERS: dict[tuple[str, str], set[str | None]] = {
    ("claude-code", "SessionStart"): {None},
    ("claude-code", "PreToolUse"): {"Write|Edit|MultiEdit|NotebookEdit|Bash"},
    ("claude-code", "PostToolUse"): {"Write|Edit|MultiEdit|NotebookEdit|Bash"},
    ("claude-code", "Stop"): {None},
    ("codex", "SessionStart"): {None},
    ("codex", "PreToolUse"): {"apply_patch|Bash"},
    ("codex", "PostToolUse"): {"apply_patch|Bash"},
    ("codex", "Stop"): {None},
}

_HOOK_ID_TO_SPEC: dict[str, tuple[str, str, str]] = {
    "dgs-claude-code-session-start": ("claude-code", "SessionStart", "session-start"),
    "dgs-claude-code-pre-edit": ("claude-code", "PreToolUse", "pre-edit"),
    "dgs-claude-code-post-edit": ("claude-code", "PostToolUse", "post-edit"),
    "dgs-claude-code-stop": ("claude-code", "Stop", "stop"),
    "dgs-codex-session-start": ("codex", "SessionStart", "session-start"),
    "dgs-codex-pre-edit": ("codex", "PreToolUse", "pre-edit"),
    "dgs-codex-post-edit": ("codex", "PostToolUse", "post-edit"),
    "dgs-codex-stop": ("codex", "Stop", "stop"),
}


def _matches_known_default_hook_entry(
    *,
    host: str,
    event: str,
    cli_ev: str,
    cur_matcher: Any,
    cur_handler: Any,
) -> bool:
    """Return True ONLY when cur_handler + cur_matcher strictly match an unmodified built-in DGS default template.

    Used during legacy migration (e.g. from 7317e66 manifests lacking per-hook `base_entry_sha256`)
    or inherited-worktree uninstall so any user customization (e.g. timeout=29, custom wrapper,
    altered matcher, extra keys) is ALWAYS protected as a conflict instead of silently overwritten.
    """
    if not isinstance(cur_handler, dict):
        return False
    allowed_matchers = _KNOWN_HOST_MATCHERS.get((host, event))
    if allowed_matchers is None or cur_matcher not in allowed_matchers:
        return False
    if set(cur_handler.keys()) != {"type", "command", "timeout"}:
        return False
    if cur_handler.get("type") != "command":
        return False
    timeout = cur_handler.get("timeout")
    if type(timeout) is not int or timeout != 15:
        return False
    cmd = cur_handler.get("command")
    if not isinstance(cmd, str):
        return False
    hid = _hook_id(host, cli_ev)
    pat = re.compile(
        rf'^(?:"[^"\n]+"|python3?)\s+-B\s+"[^"\n]+[/\\]cli[/\\]dgs\.py"\s+hook\s+{re.escape(host)}\s+{re.escape(cli_ev)}\s+#\s+dgs-hook-id:{re.escape(hid)}$'
    )
    return bool(pat.match(cmd.strip()))


def detect_claude_rule_shape(project_dir: Path) -> str:
    agents_p = project_dir / "AGENTS.md"
    claude_p = project_dir / "CLAUDE.md"
    has_agents = agents_p.is_file()
    has_claude = claude_p.is_file()
    if not has_agents and not has_claude:
        return "empty"
    if has_agents and not has_claude:
        return "agents_only"
    if has_claude:
        text = claude_p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"(?m)^\s*@(?:\./)?AGENTS\.md\s*$", text):
            return "claude_imports_agents"
        return "both_separate" if has_agents else "claude_only"
    return "empty"


def _render_managed_block(block_id: str, version: str, body: str) -> str:
    return (
        f"<!-- dgs-managed:start id={block_id} v={version} -->\n"
        f"{body.strip()}\n"
        f"{MANAGED_END_MARKER}\n"
    )


def _extract_managed_block(text: str, block_id: str) -> tuple[int, int, str] | None:
    start_pat = re.compile(
        rf"<!--\s*dgs-managed:start\s+id={re.escape(block_id)}\s+v=[A-Za-z0-9._-]+\s*-->\r?\n?"
    )
    m = start_pat.search(text)
    if not m:
        return None
    end_idx = text.find(MANAGED_END_MARKER, m.end())
    if end_idx == -1:
        return None
    end_full = end_idx + len(MANAGED_END_MARKER)
    if end_full < len(text) and text[end_full] == "\n":
        end_full += 1
    inner = text[m.end() : end_idx].strip()
    return m.start(), end_full, inner


def _rule_body(host_label: str, host_key: str, version: str, cli_path: Path | None = None) -> str:
    script = str((cli_path or CLI_SCRIPT_PATH).resolve())
    sync_cmd = f'python3 -B "{script}" read --host {host_key} --session latest --catch-up'
    ack_cmd = f'python3 -B "{script}" ack --token <delivery_token> --host {host_key} --session <session_id> --content-sha256 <content_sha256>'
    return f"""# DGS 项目决策同步规则（{host_label} · v{version}）

- 开始改动前先检查 Git 状态，严格保留已暂存、未暂存与未跟踪改动，不覆盖已有工作。
- 项目规则的唯一运行时生效源由 DGS 内核维护；普通草稿、排版修订与小修不触发整套设计流程，也不自动发布规则。
- 讨论、评审或确认样板不等于授权发布或扩大代码写权限；未获明确范围授权的改动保持隔离。
- 若任务处于暂停态，冷重开后不得自动续跑、续测或写入，必须等待显式恢复指令。
- 外部或关键写入结果未知时，必须先核对原操作回执，严禁盲目重试；测试修复不得删弱断言或吞错。
- 面向普通用户的界面与异常提示一律使用自然语言，不得暴露内部字段名、命令、错误码或文件路径。
- 当写入前门禁因规则更新暂停修改时，请分两步同步：先执行 `{sync_cmd}` 读取最新准确章节并仔细阅读正文；再执行返回中的 `ack_command`（格式 `{ack_cmd}`）确认已读后按新规则执行，不要依赖旧分支本地过期文件。
"""


def probe_codex_trust_status(project_dir: Path) -> dict[str, Any]:
    """Read-only probe of $CODEX_HOME/config.toml verifying ALL DGS-managed handlers & config drift."""
    codex_home = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    cfg_path = codex_home / "config.toml"
    real_proj = str(project_dir.resolve())
    hooks_file = (project_dir / ".codex" / "hooks.json").resolve()
    hooks_abs = str(hooks_file)

    # Enumerate exact expected DGS hook state keys AND local command/handler digests from .codex/hooks.json
    expected_hook_keys: list[str] = []
    expected_local_digests: dict[str, set[str]] = {}
    hooks_file_sha = None
    if hooks_file.is_file():
        try:
            raw_hooks = hooks_file.read_text(encoding="utf-8")
            hooks_file_sha = sha256_text(raw_hooks)
            hooks_file_hex = hooks_file_sha.removeprefix("sha256:")
            hdata = json.loads(raw_hooks)
            for ev_name, groups in (hdata.get("hooks") or {}).items():
                snake = EVENT_TO_SNAKE.get(ev_name, ev_name.lower())
                if not isinstance(groups, list):
                    continue
                for g_idx, group in enumerate(groups):
                    inner = group.get("hooks") if isinstance(group, dict) else None
                    if not isinstance(inner, list):
                        continue
                    for h_idx, h in enumerate(inner):
                        if _extract_dgs_hook_id(h) is not None:
                            key = f"{hooks_abs}:{snake}:{g_idx}:{h_idx}"
                            expected_hook_keys.append(key)
                            cmd_sha = sha256_text(str(h.get("command", "")))
                            entry_sha = _canonical_hook_entry_sha(ev_name, group.get("matcher"), h)
                            expected_local_digests[key] = {
                                cmd_sha,
                                cmd_sha.removeprefix("sha256:"),
                                entry_sha,
                                entry_sha.removeprefix("sha256:"),
                                hooks_file_sha,
                                hooks_file_hex,
                            }
        except Exception:
            pass

    result: dict[str, Any] = {
        "codex_home_checked": str(codex_home),
        "project_trusted": False,
        "hooks_expected_count": len(expected_hook_keys),
        "hooks_trusted_count": 0,
        "untrusted_hook_keys": list(expected_hook_keys),
        "config_modified_after_trust": False,
        "trust_hash_verified": False,
        "trust_hash_unverified_externally": False,
        "hooks_file_sha256": hooks_file_sha,
        "status": "pending_project_trust",
        "next_step": (
            "Codex 0.179.0 需要两步显式信任：1) 在该项目中运行一次 `codex` 并信任项目目录（或 `codex exec --trust`）；"
            "2) 首次触发时确认信任 `.codex/hooks.json` 中的全部 DGS 钩子。"
        ),
    }
    if not cfg_path.is_file():
        return result

    try:
        cfg = parse_toml(cfg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return result

    projects = cfg.get("projects") or {}
    candidates = {real_proj, str(project_dir)}
    for pkey, pval in projects.items():
        if isinstance(pval, dict) and pval.get("trust_level") == "trusted":
            try:
                norm_k = str(Path(pkey).resolve())
            except Exception:
                norm_k = pkey
            if pkey in candidates or norm_k in candidates:
                result["project_trusted"] = True
                break

    hooks_state = (cfg.get("hooks") or {}).get("state") or {}
    trusted_keys: list[str] = []
    untrusted_keys: list[str] = []
    unverified_hash_keys: list[str] = []
    for key in expected_hook_keys:
        hval = hooks_state.get(key)
        thash = hval.get("trusted_hash") if isinstance(hval, dict) else None
        if isinstance(hval, dict) and hval.get("enabled") is True and isinstance(thash, str) and thash.strip():
            trusted_keys.append(key)
            if thash.strip() not in expected_local_digests.get(key, set()):
                unverified_hash_keys.append(key)
        else:
            untrusted_keys.append(key)

    result["hooks_trusted_count"] = len(trusted_keys)
    result["untrusted_hook_keys"] = untrusted_keys

    # Detect if .codex/hooks.json was modified AFTER $CODEX_HOME/config.toml was last written
    config_modified_after_trust = False
    if hooks_file.is_file() and cfg_path.is_file():
        try:
            if hooks_file.stat().st_mtime_ns > cfg_path.stat().st_mtime_ns:
                config_modified_after_trust = True
        except OSError:
            pass
    result["config_modified_after_trust"] = config_modified_after_trust

    if not result["project_trusted"]:
        result["status"] = "pending_project_trust"
    elif not expected_hook_keys or untrusted_keys:
        result["status"] = "pending_hook_trust"
        result["next_step"] = (
            f"项目目录已信任，但 `.codex/hooks.json` 中仍有 {len(untrusted_keys)}/{len(expected_hook_keys)} "
            "条 DGS 钩子尚未完成 Codex Hook 信任确认。"
        )
    elif config_modified_after_trust:
        result["status"] = "pending_hook_retrust"
        result["trust_hash_unverified_externally"] = True
        result["next_step"] = (
            "检测到 `.codex/hooks.json` 在上次记录信任后发生了变更，请在 Codex 中重新确认信任最新钩子配置。"
        )
    elif unverified_hash_keys:
        result["status"] = "trust_hash_unverified_externally"
        result["trust_hash_verified"] = False
        result["trust_hash_unverified_externally"] = True
        result["unverified_hash_keys"] = unverified_hash_keys
        result["next_step"] = (
            "Codex config.toml 已记录全部 DGS 钩子启用，但其 `trusted_hash` 与当前命令本地摘要不一致或属外部不透明哈希，"
            "不能仅凭离线配置断定哈希未过期；如命令已变更，请在 Codex 中重新确认钩子信任。"
        )
    else:
        result["status"] = "trusted"
        result["trust_hash_verified"] = True
        result["trust_hash_unverified_externally"] = False
        result["next_step"] = "Codex 项目信任与全部 DGS Hook 信任均已就绪。"
    return result


def _merge_claude_or_codex_hooks_json(
    path: Path,
    *,
    host: str,
    matcher: str,
    version: str,
    prev_entries: dict[str, dict[str, Any]],
    mode: str,
    cli_path: Path | None = None,
) -> tuple[bool, bool, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    created = not path.exists()
    if path.is_file():
        original_text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(original_text)
        except json.JSONDecodeError as exc:
            raise DgsError(f"Refusing to overwrite invalid JSON config: {path}") from exc
        if not isinstance(data, dict):
            raise DgsError(f"Expected JSON object in {path}")
    else:
        original_text = ""
        data = {}

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise DgsError(f"Unexpected non-object 'hooks' field in {path}")

    spec = [
        ("SessionStart", None, "session-start"),
        ("PreToolUse", matcher, "pre-edit"),
        ("PostToolUse", matcher, "post-edit"),
        ("Stop", None, "stop"),
    ]

    entries_meta: dict[str, dict[str, Any]] = dict(prev_entries or {})
    conflicts: list[dict[str, Any]] = []

    for ev_name, ev_matcher, cli_ev in spec:
        hid = _hook_id(host, cli_ev)
        target_handler = {
            "type": "command",
            "command": _hook_command(host, cli_ev, cli_path=cli_path),
            "timeout": 15,
        }
        target_sha = _canonical_hook_entry_sha(ev_name, ev_matcher, target_handler)
        prev_info = entries_meta.get(hid) or {}
        base_sha = prev_info.get("base_entry_sha256")

        ev_list = hooks.setdefault(ev_name, [])
        if not isinstance(ev_list, list):
            raise DgsError(f"Unexpected non-list hooks.{ev_name} in {path}")

        found_existing: list[tuple[int, int, Any, dict[str, Any]]] = []
        for g_idx, group in enumerate(ev_list):
            if not isinstance(group, dict):
                continue
            inner = group.get("hooks")
            if isinstance(inner, list):
                for h_idx, h in enumerate(inner):
                    if _extract_dgs_hook_id(h) == hid:
                        found_existing.append((g_idx, h_idx, group.get("matcher"), h))

        if len(found_existing) == 1:
            _, _, cur_matcher, cur_handler = found_existing[0]
            cur_sha = _canonical_hook_entry_sha(ev_name, cur_matcher, cur_handler)
            if cur_sha == target_sha:
                entries_meta[hid] = {
                    "event": ev_name,
                    "matcher": ev_matcher,
                    "base_entry_sha256": target_sha,
                    "version": version,
                }
                continue
            if base_sha:
                if cur_sha != base_sha:
                    conflicts.append(
                        {
                            "path": str(path),
                            "host": host,
                            "event": ev_name,
                            "hook_id": hid,
                            "action": "conflict_paused",
                            "reason": "user_modified_managed_hook",
                            "base_entry_sha256": base_sha,
                            "current_entry_sha256": cur_sha,
                            "target_entry_sha256": target_sha,
                        }
                    )
                    continue
            else:
                # Legacy manifest (e.g. 7317e66) or inherited worktree without per-hook base_entry_sha256:
                # ONLY overwrite if existing entry strictly matches a known built-in DGS default template!
                if not _matches_known_default_hook_entry(
                    host=host,
                    event=ev_name,
                    cli_ev=cli_ev,
                    cur_matcher=cur_matcher,
                    cur_handler=cur_handler,
                ):
                    conflicts.append(
                        {
                            "path": str(path),
                            "host": host,
                            "event": ev_name,
                            "hook_id": hid,
                            "action": "conflict_paused",
                            "reason": "user_modified_managed_hook_legacy_no_baseline",
                            "base_entry_sha256": None,
                            "current_entry_sha256": cur_sha,
                            "target_entry_sha256": target_sha,
                        }
                    )
                    continue
        elif len(found_existing) > 1:
            # Multiple entries sharing the same hook_id -> protect if any is non-default/modified
            has_custom = any(
                _canonical_hook_entry_sha(ev_name, cm, ch) != target_sha
                and (
                    (base_sha and _canonical_hook_entry_sha(ev_name, cm, ch) != base_sha)
                    or (
                        not base_sha
                        and not _matches_known_default_hook_entry(
                            host=host, event=ev_name, cli_ev=cli_ev, cur_matcher=cm, cur_handler=ch
                        )
                    )
                )
                for _, _, cm, ch in found_existing
            )
            if has_custom:
                conflicts.append(
                    {
                        "path": str(path),
                        "host": host,
                        "event": ev_name,
                        "hook_id": hid,
                        "action": "conflict_paused",
                        "reason": "duplicate_user_modified_managed_hook",
                    }
                )
                continue

        cleaned_groups: list[dict[str, Any]] = []
        for group in ev_list:
            if not isinstance(group, dict):
                cleaned_groups.append(group)
                continue
            inner = group.get("hooks")
            if isinstance(inner, list):
                kept = [h for h in inner if _extract_dgs_hook_id(h) != hid]
                if kept:
                    cleaned_groups.append({**group, "hooks": kept})
            else:
                cleaned_groups.append(group)

        new_group: dict[str, Any] = {"hooks": [target_handler]}
        if ev_matcher is not None:
            new_group["matcher"] = ev_matcher
        cleaned_groups.append(new_group)
        hooks[ev_name] = cleaned_groups

        entries_meta[hid] = {
            "event": ev_name,
            "matcher": ev_matcher,
            "base_entry_sha256": target_sha,
            "version": version,
        }

    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if rendered == original_text:
        return created, False, entries_meta, conflicts
    atomic_write_text(path, rendered)
    return created, True, entries_meta, conflicts


def _remove_claude_or_codex_hooks_json(
    path: Path,
    *,
    host: str,
    created_by_dgs: bool,
    prev_entries: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    if not path.is_file():
        return {"path": str(path), "action": "already_absent"}, {}, []
    try:
        original_text = path.read_text(encoding="utf-8")
        data = json.loads(original_text)
    except json.JSONDecodeError:
        c = {"path": str(path), "host": host, "action": "conflict_preserved", "reason": "invalid_json"}
        return c, dict(prev_entries), [c]

    hooks = data.get("hooks")
    remaining_meta: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []

    if isinstance(hooks, dict):
        for ev_name in list(hooks.keys()):
            ev_list = hooks[ev_name]
            if not isinstance(ev_list, list):
                continue
            new_groups = []
            for group in ev_list:
                if not isinstance(group, dict):
                    new_groups.append(group)
                    continue
                inner = group.get("hooks")
                if not isinstance(inner, list):
                    new_groups.append(group)
                    continue
                kept = []
                for h in inner:
                    hid = _extract_dgs_hook_id(h)
                    if hid is None:
                        kept.append(h)
                        continue
                    prev_info = (prev_entries or {}).get(hid) or {}
                    base_sha = prev_info.get("base_entry_sha256")
                    cur_sha = _canonical_hook_entry_sha(ev_name, group.get("matcher"), h)
                    is_modified = False
                    if base_sha:
                        is_modified = cur_sha != base_sha
                    else:
                        spec_info = _HOOK_ID_TO_SPEC.get(hid)
                        if spec_info is None:
                            is_modified = True
                        else:
                            s_host, s_ev, s_cli = spec_info
                            is_modified = not _matches_known_default_hook_entry(
                                host=s_host,
                                event=s_ev,
                                cli_ev=s_cli,
                                cur_matcher=group.get("matcher"),
                                cur_handler=h,
                            )
                    if is_modified:
                        kept.append(h)
                        if prev_info:
                            remaining_meta[hid] = prev_info
                        conflicts.append(
                            {
                                "path": str(path),
                                "host": host,
                                "event": ev_name,
                                "hook_id": hid,
                                "action": "conflict_preserved",
                                "reason": "user_modified_managed_hook"
                                if base_sha
                                else "user_modified_managed_hook_legacy_no_baseline",
                                "base_entry_sha256": base_sha,
                                "current_entry_sha256": cur_sha,
                            }
                        )
                if kept:
                    new_groups.append({**group, "hooks": kept})
            if new_groups:
                hooks[ev_name] = new_groups
            else:
                del hooks[ev_name]
        if not hooks:
            del data["hooks"]

    if not data and created_by_dgs and not conflicts:
        path.unlink(missing_ok=True)
        return {"path": str(path), "action": "removed_empty_file"}, {}, []

    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if rendered != original_text:
        atomic_write_text(path, rendered)
    action = "conflict_preserved" if conflicts else "stripped_dgs_hooks_preserved_user"
    return {"path": str(path), "action": action}, remaining_meta, conflicts


def _antigravity_plugin_files(version: str, cli_path: Path | None = None) -> dict[str, str]:
    plugin_json = json.dumps(
        {
            "name": "dgs-governance",
            "version": version,
            "description": "DGS v2.0 project decision synchronization and safety hooks",
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    hooks_json = json.dumps(
        {
            "dgs-governance": {
                "SessionStart": [
                    {
                        "type": "command",
                        "command": _hook_command("antigravity", "session-start", cli_path=cli_path),
                        "timeout": 15,
                    }
                ],
                "PreToolUse": [
                    {
                        "matcher": "write_file|edit_file|run_command",
                        "hooks": [
                            {
                                "type": "command",
                                "command": _hook_command("antigravity", "pre-edit", cli_path=cli_path),
                                "timeout": 15,
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "write_file|edit_file|run_command",
                        "hooks": [
                            {
                                "type": "command",
                                "command": _hook_command("antigravity", "post-edit", cli_path=cli_path),
                                "timeout": 15,
                            }
                        ],
                    }
                ],
                "Stop": [
                    {
                        "type": "command",
                        "command": _hook_command("antigravity", "stop", cli_path=cli_path),
                        "timeout": 15,
                    }
                ],
            }
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    rules_md = _render_managed_block(
        "antigravity-rules",
        version,
        _rule_body("Google Antigravity", "antigravity", version, cli_path=cli_path),
    )
    skill_md = (
        SKILL_SOURCE_PATH.read_text(encoding="utf-8")
        if SKILL_SOURCE_PATH.is_file()
        else "---\nname: dgs-governance\ndescription: DGS governance workflow\n---\n"
    )
    return {
        ".agents/plugins/dgs-governance/plugin.json": plugin_json,
        ".agents/plugins/dgs-governance/hooks.json": hooks_json,
        ".agents/plugins/dgs-governance/rules/AGENTS.md": rules_md,
        ".agents/plugins/dgs-governance/skills/dgs-governance/SKILL.md": skill_md,
    }


def _upsert_owned_file(
    path: Path,
    *,
    rel_path: str,
    host: str,
    version: str,
    content: str,
    prev_entry: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Safe install/reinstall/upgrade for owned files: NEVER overwrites existing user files or user edits!"""
    target_sha = sha256_text(content)
    if not path.is_file():
        atomic_write_text(path, content)
        entry = {
            "path": str(path),
            "rel_path": rel_path,
            "host": host,
            "managed_kind": "owned_file",
            "created_by_dgs": True,
            "base_file_sha256": target_sha,
            "version": version,
        }
        return entry, {"path": str(path), "action": "created"}

    current_text = path.read_text(encoding="utf-8")
    cur_sha = sha256_text(current_text)

    if prev_entry is None:
        # First install when a user file ALREADY exists at this path!
        if cur_sha == target_sha:
            entry = {
                "path": str(path),
                "rel_path": rel_path,
                "host": host,
                "managed_kind": "owned_file",
                "created_by_dgs": False,
                "base_file_sha256": target_sha,
                "version": version,
            }
            return entry, {"path": str(path), "action": "unchanged_idempotent"}
        return None, {
            "path": str(path),
            "host": host,
            "action": "conflict_paused",
            "reason": "existing_user_file_on_first_install",
            "current_sha256": cur_sha,
            "target_sha256": target_sha,
        }

    # Previously installed by DGS
    if cur_sha == target_sha:
        entry = {**prev_entry, "base_file_sha256": target_sha, "version": version}
        return entry, {"path": str(path), "action": "unchanged_idempotent"}

    base_sha = prev_entry.get("base_file_sha256")
    if base_sha and cur_sha != base_sha:
        # User modified owned file -> conflict on BOTH reinstall AND upgrade!
        return prev_entry, {
            "path": str(path),
            "host": host,
            "action": "conflict_paused",
            "reason": "user_modified_owned_file",
            "base_sha256": base_sha,
            "current_sha256": cur_sha,
            "target_sha256": target_sha,
        }

    atomic_write_text(path, content)
    entry = {**prev_entry, "base_file_sha256": target_sha, "version": version}
    return entry, {"path": str(path), "action": "upgraded_owned_file"}


def _upsert_managed_file(
    path: Path,
    *,
    block_id: str,
    version: str,
    body: str,
    prev_entry: dict[str, Any] | None,
    mode: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Safe install/reinstall/upgrade for managed-block files: NEVER overwrites user edits inside block!"""
    target_block = _render_managed_block(block_id, version, body)
    target_inner = body.strip()
    target_block_sha = sha256_text(target_inner)

    if not path.is_file():
        atomic_write_text(path, target_block)
        entry = {
            "path": str(path),
            "managed_kind": "managed_block_file",
            "block_id": block_id,
            "created_by_dgs": True,
            "base_block_sha256": target_block_sha,
            "base_file_sha256": sha256_text(target_block),
            "version": version,
        }
        return entry, {"path": str(path), "action": "created"}

    current_text = path.read_text(encoding="utf-8")
    found = _extract_managed_block(current_text, block_id)

    if found is None:
        if prev_entry is not None:
            return prev_entry, {
                "path": str(path),
                "action": "conflict_paused",
                "reason": "managed_markers_modified_by_user",
                "block_id": block_id,
            }
        # Existing user file with no DGS block: only append on explicit AGENTS.md opt-in;
        # for dedicated plugin rule files (.claude/rules/dgs-governance.md, plugin rules/AGENTS.md),
        # refuse to overwrite an existing unrelated user file on first install!
        if path.name != "AGENTS.md" or ".agents/plugins/" in path.as_posix():
            return None, {
                "path": str(path),
                "action": "conflict_paused",
                "reason": "existing_user_file_on_first_install",
                "block_id": block_id,
            }
        sep = "" if current_text.endswith("\n") or not current_text else "\n"
        combined = current_text + sep + "\n" + target_block
        atomic_write_text(path, combined)
        entry = {
            "path": str(path),
            "managed_kind": "managed_block_file",
            "block_id": block_id,
            "created_by_dgs": False,
            "base_block_sha256": target_block_sha,
            "base_file_sha256": sha256_text(combined),
            "version": version,
        }
        return entry, {"path": str(path), "action": "appended_managed_block"}

    start, end, current_inner = found
    current_block_sha = sha256_text(current_inner)
    base_block_sha = prev_entry.get("base_block_sha256") if prev_entry else None

    if current_block_sha == target_block_sha:
        entry = {
            **(prev_entry or {}),
            "path": str(path),
            "managed_kind": "managed_block_file",
            "block_id": block_id,
            "created_by_dgs": (prev_entry or {}).get("created_by_dgs", False),
            "base_block_sha256": target_block_sha,
            "base_file_sha256": sha256_text(current_text),
            "version": version,
        }
        return entry, {"path": str(path), "action": "unchanged_idempotent"}

    # Protect user edits inside managed block on BOTH same-version reinstall AND upgrade!
    if base_block_sha and current_block_sha != base_block_sha:
        return prev_entry, {
            "path": str(path),
            "action": "conflict_paused",
            "reason": "user_modified_managed_section",
            "block_id": block_id,
            "base_sha256": base_block_sha,
            "current_sha256": current_block_sha,
            "target_sha256": target_block_sha,
        }

    updated = current_text[:start] + target_block + current_text[end:]
    atomic_write_text(path, updated)
    entry = {
        **(prev_entry or {}),
        "path": str(path),
        "managed_kind": "managed_block_file",
        "block_id": block_id,
        "created_by_dgs": (prev_entry or {}).get("created_by_dgs", False),
        "base_block_sha256": target_block_sha,
        "base_file_sha256": sha256_text(updated),
        "version": version,
    }
    return entry, {"path": str(path), "action": "updated_managed_block"}


def _remove_managed_file(path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return {"path": str(path), "action": "already_absent"}
    block_id = entry.get("block_id")
    base_block_sha = entry.get("base_block_sha256")
    current_text = path.read_text(encoding="utf-8")

    if block_id:
        found = _extract_managed_block(current_text, block_id)
        if found is None:
            return {
                "path": str(path),
                "action": "conflict_preserved",
                "reason": "managed_markers_modified_by_user",
            }
        start, end, current_inner = found
        if base_block_sha and sha256_text(current_inner) != base_block_sha:
            return {
                "path": str(path),
                "action": "conflict_preserved",
                "reason": "user_modified_managed_section",
            }
        remaining = (current_text[:start] + current_text[end:]).strip()
        if not remaining and entry.get("created_by_dgs"):
            path.unlink(missing_ok=True)
            return {"path": str(path), "action": "removed_owned_file"}
        atomic_write_text(path, remaining + "\n" if remaining else "")
        return {"path": str(path), "action": "removed_managed_block_preserved_user"}

    base_sha = entry.get("base_file_sha256")
    if base_sha and sha256_text(current_text) != base_sha:
        return {
            "path": str(path),
            "action": "conflict_preserved",
            "reason": "user_modified_owned_file",
        }
    if not entry.get("created_by_dgs", True):
        return {"path": str(path), "action": "preserved_preexisting_user_file"}
    path.unlink(missing_ok=True)
    return {"path": str(path), "action": "removed_owned_file"}


def _manifest_core(manifest: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in manifest.items() if k != "updated_at"}


def install_hosts(
    project_dir: Path | str,
    *,
    hosts: list[str],
    confirmed: bool,
    version: str = __version__,
    cli_path: Path | None = None,
    codex_agents_block: bool = False,
) -> dict[str, Any]:
    """Per-worktree idempotent installer that never overwrites user files or user edits."""
    if not confirmed:
        return {
            "status": "declined",
            "enabled": False,
            "hosts": [],
            "changes": [],
            "message": "安装已取消，未对项目或全局配置做任何修改。",
        }

    clean_hosts = [h.strip() for h in hosts if h.strip()]
    unknown = [h for h in clean_hosts if h not in KNOWN_HOSTS]
    if unknown:
        raise DgsError(f"Unknown host(s): {', '.join(unknown)}")
    if not clean_hosts:
        raise DgsError("At least one host is required.")

    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    mpath = install_manifest_path(state_dir, worktree_root)

    ledger = init_ledger(project_dir)
    project_id = ledger.get("project_id")

    with FileLock(lock_path(state_dir)):
        manifest_existed = mpath.is_file()
        prev_manifest = (
            read_json_checked(mpath)
            if manifest_existed
            else {
                "schema_version": SCHEMA_VERSION,
                "project_id": project_id,
                "worktree_root": str(worktree_root),
                "installed_hosts": [],
                "entries": {},
                "hook_configs": {},
            }
        )
        entries: dict[str, dict[str, Any]] = dict(prev_manifest.get("entries") or {})
        hook_configs: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (prev_manifest.get("hook_configs") or {}).items()
        }
        installed_hosts = sorted(set(prev_manifest.get("installed_hosts") or []) | set(clean_hosts))
        actions: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        host_statuses: dict[str, Any] = {}
        claude_shape = detect_claude_rule_shape(worktree_root)
        wrote_any_checkpoint = False

        def checkpoint_if_changed(changed_flag: bool) -> None:
            nonlocal wrote_any_checkpoint
            if not changed_flag:
                return
            wrote_any_checkpoint = True
            snap = {
                "schema_version": SCHEMA_VERSION,
                "project_id": project_id,
                "worktree_root": str(worktree_root),
                "version": version,
                "installed_hosts": installed_hosts,
                "claude_rule_shape": claude_shape,
                "entries": entries,
                "hook_configs": hook_configs,
                "updated_at": utc_now_iso(),
            }
            atomic_write_json(mpath, snap)

        if "claude-code" in clean_hosts:
            cc_rule = worktree_root / ".claude" / "rules" / "dgs-governance.md"
            key = ".claude/rules/dgs-governance.md"
            new_entry, act = _upsert_managed_file(
                cc_rule,
                block_id="claude-rules",
                version=version,
                body=_rule_body("Claude Code", "claude-code", version, cli_path=cli_path),
                prev_entry=entries.get(key),
                mode="install",
            )
            if act.get("action") == "conflict_paused":
                conflicts.append(act)
            elif new_entry is not None:
                new_entry["host"] = "claude-code"
                new_entry["rel_path"] = key
                entries[key] = new_entry
                checkpoint_if_changed(act.get("action") != "unchanged_idempotent")
            actions.append(act)

            cc_settings = worktree_root / ".claude" / "settings.json"
            prev_cc_hc = hook_configs.get("claude-code") or {}
            created, changed, hc_entries, hc_conflicts = _merge_claude_or_codex_hooks_json(
                cc_settings,
                host="claude-code",
                matcher="Write|Edit|MultiEdit|NotebookEdit|Bash",
                version=version,
                prev_entries=prev_cc_hc.get("entries") or {},
                mode="install",
                cli_path=cli_path,
            )
            conflicts.extend(hc_conflicts)
            hook_configs["claude-code"] = {
                "rel_path": ".claude/settings.json",
                "created_by_dgs": prev_cc_hc.get("created_by_dgs", created),
                "entries": hc_entries,
            }
            checkpoint_if_changed(changed)
            actions.append(
                {
                    "path": str(cc_settings),
                    "action": "updated_hooks" if changed else "unchanged_idempotent",
                }
            )
            host_statuses["claude-code"] = {
                "status": "enabled",
                "rule_shape_preserved": claude_shape,
                "rule_entry": ".claude/rules/dgs-governance.md",
            }

        if "codex" in clean_hosts:
            cx_hooks = worktree_root / ".codex" / "hooks.json"
            prev_cx_hc = hook_configs.get("codex") or {}
            created, changed, hc_entries, hc_conflicts = _merge_claude_or_codex_hooks_json(
                cx_hooks,
                host="codex",
                matcher="apply_patch|Bash",
                version=version,
                prev_entries=prev_cx_hc.get("entries") or {},
                mode="install",
                cli_path=cli_path,
            )
            conflicts.extend(hc_conflicts)
            hook_configs["codex"] = {
                "rel_path": ".codex/hooks.json",
                "created_by_dgs": prev_cx_hc.get("created_by_dgs", created),
                "entries": hc_entries,
            }
            checkpoint_if_changed(changed)
            actions.append(
                {
                    "path": str(cx_hooks),
                    "action": "updated_hooks" if changed else "unchanged_idempotent",
                }
            )

            skill_rel = ".agents/skills/dgs-governance/SKILL.md"
            skill_dest = worktree_root / skill_rel
            skill_content = (
                SKILL_SOURCE_PATH.read_text(encoding="utf-8")
                if SKILL_SOURCE_PATH.is_file()
                else "---\nname: dgs-governance\ndescription: DGS governance workflow\n---\n"
            )
            sk_entry, sk_act = _upsert_owned_file(
                skill_dest,
                rel_path=skill_rel,
                host="codex",
                version=version,
                content=skill_content,
                prev_entry=entries.get(skill_rel),
            )
            if sk_act.get("action") == "conflict_paused":
                conflicts.append(sk_act)
            elif sk_entry is not None:
                entries[skill_rel] = sk_entry
                checkpoint_if_changed(sk_act.get("action") != "unchanged_idempotent")
            actions.append(sk_act)

            if codex_agents_block:
                ag_path = worktree_root / "AGENTS.md"
                key = "AGENTS.md"
                new_entry, act = _upsert_managed_file(
                    ag_path,
                    block_id="codex-project-entry",
                    version=version,
                    body=_rule_body("OpenAI Codex", "codex", version, cli_path=cli_path),
                    prev_entry=entries.get(key),
                    mode="install",
                )
                if act.get("action") == "conflict_paused":
                    conflicts.append(act)
                elif new_entry is not None:
                    new_entry["host"] = "codex"
                    new_entry["rel_path"] = key
                    entries[key] = new_entry
                    checkpoint_if_changed(act.get("action") != "unchanged_idempotent")
                actions.append(act)

            trust_probe = probe_codex_trust_status(worktree_root)
            cx_status = (
                "enabled"
                if trust_probe["status"] == "trusted"
                else "installed_pending_host_trust"
            )
            host_statuses["codex"] = {
                "status": cx_status,
                "trust_probe": trust_probe,
            }

        if "antigravity" in clean_hosts:
            ag_files = _antigravity_plugin_files(version, cli_path=cli_path)
            for rel_path, content in ag_files.items():
                dest = worktree_root / rel_path
                if rel_path.endswith("rules/AGENTS.md"):
                    new_entry, act = _upsert_managed_file(
                        dest,
                        block_id="antigravity-rules",
                        version=version,
                        body=_rule_body("Google Antigravity", "antigravity", version, cli_path=cli_path),
                        prev_entry=entries.get(rel_path),
                        mode="install",
                    )
                    if act.get("action") == "conflict_paused":
                        conflicts.append(act)
                    elif new_entry is not None:
                        new_entry["host"] = "antigravity"
                        new_entry["rel_path"] = rel_path
                        entries[rel_path] = new_entry
                        checkpoint_if_changed(act.get("action") != "unchanged_idempotent")
                    actions.append(act)
                else:
                    ag_entry, ag_act = _upsert_owned_file(
                        dest,
                        rel_path=rel_path,
                        host="antigravity",
                        version=version,
                        content=content,
                        prev_entry=entries.get(rel_path),
                    )
                    if ag_act.get("action") == "conflict_paused":
                        conflicts.append(ag_act)
                    elif ag_entry is not None:
                        entries[rel_path] = ag_entry
                        checkpoint_if_changed(ag_act.get("action") != "unchanged_idempotent")
                    actions.append(ag_act)

            host_statuses["antigravity"] = {
                "status": "enabled",
                "plugin_dir": ".agents/plugins/dgs-governance",
            }

        candidate_core = {
            "schema_version": SCHEMA_VERSION,
            "project_id": project_id,
            "worktree_root": str(worktree_root),
            "version": version,
            "installed_hosts": installed_hosts,
            "claude_rule_shape": claude_shape,
            "entries": entries,
            "hook_configs": hook_configs,
        }
        manifest_changed = (not manifest_existed) or wrote_any_checkpoint or (
            _manifest_core(prev_manifest) != candidate_core
        )
        if manifest_changed and not wrote_any_checkpoint:
            atomic_write_json(mpath, {**candidate_core, "updated_at": utc_now_iso()})

        if conflicts:
            overall_status = "partial_conflict"
        elif any(hs.get("status") == "installed_pending_host_trust" for hs in host_statuses.values()):
            overall_status = "installed_pending_host_trust"
        else:
            overall_status = "installed"

        return {
            "status": overall_status,
            "enabled": overall_status == "installed",
            "version": version,
            "manifest_changed": manifest_changed,
            "manifest_path": str(mpath),
            "hosts": host_statuses,
            "claude_rule_shape": claude_shape,
            "conflicts": conflicts,
            "actions": actions,
        }


def upgrade_hosts(
    project_dir: Path | str,
    *,
    hosts: list[str] | None = None,
    target_version: str = __version__,
    cli_path: Path | None = None,
) -> dict[str, Any]:
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    mpath = install_manifest_path(state_dir, worktree_root)
    if not mpath.is_file():
        legacy = install_manifest_path(state_dir)
        if legacy.is_file():
            mpath = legacy
        else:
            raise DgsError("DGS is not installed in this worktree; run install first.")

    with FileLock(lock_path(state_dir)):
        manifest = read_json_checked(mpath)
        target_hosts = hosts or list(manifest.get("installed_hosts") or [])
        entries: dict[str, dict[str, Any]] = dict(manifest.get("entries") or {})
        hook_configs: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (manifest.get("hook_configs") or {}).items()
        }
        conflicts: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []

        for rel_path, entry in list(entries.items()):
            host = entry.get("host")
            if host not in target_hosts:
                continue
            dest = worktree_root / rel_path
            if entry.get("managed_kind") == "managed_block_file":
                block_id = entry["block_id"]
                label = {
                    "claude-code": "Claude Code",
                    "codex": "OpenAI Codex",
                    "antigravity": "Google Antigravity",
                }.get(host, host)
                new_entry, act = _upsert_managed_file(
                    dest,
                    block_id=block_id,
                    version=target_version,
                    body=_rule_body(label, host, target_version, cli_path=cli_path),
                    prev_entry=entry,
                    mode="upgrade",
                )
                if new_entry is not None:
                    new_entry["host"] = host
                    new_entry["rel_path"] = rel_path
                    entries[rel_path] = new_entry
                actions.append(act)
                if act.get("action") == "conflict_paused":
                    conflicts.append(act)
            else:
                ag_files = _antigravity_plugin_files(target_version, cli_path=cli_path)
                if rel_path in ag_files:
                    target_content = ag_files[rel_path]
                elif rel_path.endswith("SKILL.md") and SKILL_SOURCE_PATH.is_file():
                    target_content = SKILL_SOURCE_PATH.read_text(encoding="utf-8")
                else:
                    continue

                new_entry, act = _upsert_owned_file(
                    dest,
                    rel_path=rel_path,
                    host=host,
                    version=target_version,
                    content=target_content,
                    prev_entry=entry,
                )
                if new_entry is not None:
                    entries[rel_path] = new_entry
                actions.append(act)
                if act.get("action") == "conflict_paused":
                    conflicts.append(act)

        for host, rel_cfg, matcher in (
            ("claude-code", ".claude/settings.json", "Write|Edit|MultiEdit|NotebookEdit|Bash"),
            ("codex", ".codex/hooks.json", "apply_patch|Bash"),
        ):
            if host not in target_hosts:
                continue
            cfg_path = worktree_root / rel_cfg
            prev_hc = hook_configs.get(host) or {}
            created, changed, hc_entries, hc_conflicts = _merge_claude_or_codex_hooks_json(
                cfg_path,
                host=host,
                matcher=matcher,
                version=target_version,
                prev_entries=prev_hc.get("entries") or {},
                mode="upgrade",
                cli_path=cli_path,
            )
            hook_configs[host] = {
                "rel_path": rel_cfg,
                "created_by_dgs": prev_hc.get("created_by_dgs", created),
                "entries": hc_entries,
            }
            if hc_conflicts:
                conflicts.extend(hc_conflicts)
                actions.extend(hc_conflicts)
            else:
                actions.append(
                    {
                        "path": str(cfg_path),
                        "action": "upgraded_hooks" if changed else "unchanged_idempotent",
                    }
                )

        manifest["entries"] = entries
        manifest["hook_configs"] = hook_configs
        manifest["version"] = target_version
        manifest["updated_at"] = utc_now_iso()
        atomic_write_json(mpath, manifest)

        return {
            "status": "partial_conflict" if conflicts else "upgraded",
            "version": target_version,
            "conflicts": conflicts,
            "actions": actions,
        }


def _detect_inherited_dgs_hosts(worktree_root: Path, requested_hosts: list[str] | None) -> list[str]:
    """Detect DGS-managed hook/plugin artifacts inherited in a worktree (e.g. via git) lacking a local manifest."""
    candidates = requested_hosts or list(KNOWN_HOSTS)
    found: list[str] = []
    if "claude-code" in candidates:
        cc_settings = worktree_root / ".claude" / "settings.json"
        cc_rule = worktree_root / ".claude" / "rules" / "dgs-governance.md"
        has_cc = False
        if cc_settings.is_file() and "dgs-hook-id:dgs-claude-code-" in cc_settings.read_text(encoding="utf-8", errors="ignore"):
            has_cc = True
        if cc_rule.is_file() and "dgs-managed:start id=claude-rules" in cc_rule.read_text(encoding="utf-8", errors="ignore"):
            has_cc = True
        if has_cc:
            found.append("claude-code")
    if "codex" in candidates:
        cx_hooks = worktree_root / ".codex" / "hooks.json"
        cx_agents = worktree_root / "AGENTS.md"
        has_cx = False
        if cx_hooks.is_file() and "dgs-hook-id:dgs-codex-" in cx_hooks.read_text(encoding="utf-8", errors="ignore"):
            has_cx = True
        if cx_agents.is_file() and "dgs-managed:start id=codex-project-entry" in cx_agents.read_text(encoding="utf-8", errors="ignore"):
            has_cx = True
        if has_cx:
            found.append("codex")
    if "antigravity" in candidates:
        ag_hooks = worktree_root / ".agents" / "plugins" / "dgs-governance" / "hooks.json"
        if ag_hooks.is_file() and "dgs-hook-id:dgs-antigravity-" in ag_hooks.read_text(encoding="utf-8", errors="ignore"):
            found.append("antigravity")
    return found


def _uninstall_inherited_without_manifest(
    worktree_root: Path,
    *,
    target_hosts: list[str],
) -> dict[str, Any]:
    """Safely remove unmodified DGS triggers inherited via Git in a worktree without its own manifest.

    Preserves all user-modified hooks/blocks/files as conflicts and NEVER touches sibling worktrees.
    """
    conflicts: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    for host, rel_cfg in (("claude-code", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
        if host not in target_hosts:
            continue
        cfg_p = worktree_root / rel_cfg
        if cfg_p.is_file():
            res, _, hc_conflicts = _remove_claude_or_codex_hooks_json(
                cfg_p,
                host=host,
                created_by_dgs=True,
                prev_entries={},
            )
            actions.append(res)
            conflicts.extend(hc_conflicts)

    if "claude-code" in target_hosts:
        cc_rule = worktree_root / ".claude" / "rules" / "dgs-governance.md"
        if cc_rule.is_file():
            # Without baseline hash, only remove if strictly matches unmodified default managed block
            txt = cc_rule.read_text(encoding="utf-8", errors="replace")
            found = _extract_managed_block(txt, "claude-rules")
            if found is not None:
                start, end, inner = found
                # Check if matches current default body (ignoring version/path differences in sync cmd)
                norm_inner = re.sub(r'v[0-9A-Za-z._-]+', 'vX', inner)
                norm_inner = re.sub(r'"[^"]+cli[/\\]dgs\.py"', '"CLI"', norm_inner)
                default_inner = _rule_body("Claude Code", "claude-code", "X")
                norm_default = re.sub(r'v[0-9A-Za-z._-]+', 'vX', default_inner.strip())
                norm_default = re.sub(r'"[^"]+cli[/\\]dgs\.py"', '"CLI"', norm_default)
                if norm_inner == norm_default:
                    rem = (txt[:start] + txt[end:]).strip()
                    if not rem:
                        cc_rule.unlink(missing_ok=True)
                        actions.append({"path": str(cc_rule), "action": "removed_inherited_rule"})
                    else:
                        atomic_write_text(cc_rule, rem + "\n")
                        actions.append({"path": str(cc_rule), "action": "removed_managed_block_preserved_user"})
                else:
                    c = {"path": str(cc_rule), "host": "claude-code", "action": "conflict_preserved", "reason": "inherited_managed_rule_unverified"}
                    actions.append(c)
                    conflicts.append(c)

    if "codex" in target_hosts:
        ag_p = worktree_root / "AGENTS.md"
        if ag_p.is_file() and "dgs-managed:start id=codex-project-entry" in ag_p.read_text(encoding="utf-8", errors="ignore"):
            c = {"path": str(ag_p), "host": "codex", "action": "conflict_preserved", "reason": "inherited_managed_block_requires_manual_review"}
            actions.append(c)
            conflicts.append(c)

    if "antigravity" in target_hosts:
        plugin_dir = worktree_root / ".agents" / "plugins" / "dgs-governance"
        ag_hooks = plugin_dir / "hooks.json"
        if ag_hooks.is_file():
            # Verify hooks.json only contains standard unmodified dgs-antigravity hooks before removal
            try:
                hdata = json.loads(ag_hooks.read_text(encoding="utf-8"))
                dgs_block = hdata.get("dgs-governance") if isinstance(hdata, dict) else None
                all_default = isinstance(dgs_block, dict) and set(hdata.keys()) == {"dgs-governance"}
                if all_default:
                    for ev_name, items in dgs_block.items():
                        if not isinstance(items, list):
                            all_default = False
                            break
                        for it in items:
                            if isinstance(it, dict) and "hooks" in it:
                                sub_hooks = it.get("hooks") or []
                            else:
                                sub_hooks = [it]
                            for sh in sub_hooks:
                                if not isinstance(sh, dict) or sh.get("timeout") != 15 or "dgs-hook-id:dgs-antigravity-" not in str(sh.get("command", "")):
                                    all_default = False
                if all_default:
                    ag_hooks.unlink(missing_ok=True)
                    actions.append({"path": str(ag_hooks), "action": "removed_inherited_antigravity_hooks"})
                else:
                    c = {"path": str(ag_hooks), "host": "antigravity", "action": "conflict_preserved", "reason": "user_modified_inherited_antigravity_hooks"}
                    actions.append(c)
                    conflicts.append(c)
            except json.JSONDecodeError:
                c = {"path": str(ag_hooks), "host": "antigravity", "action": "conflict_preserved", "reason": "invalid_json"}
                actions.append(c)
                conflicts.append(c)

    return {
        "status": "uninstalled_with_conflicts" if conflicts else "uninstalled",
        "worktree_root": str(worktree_root),
        "inherited_without_manifest": True,
        "removed_hosts": target_hosts,
        "remaining_hosts": [],
        "conflicts": conflicts,
        "actions": actions,
        "decision_history_preserved": True,
    }


def uninstall_hosts(
    project_dir: Path | str,
    *,
    hosts: list[str] | None = None,
) -> dict[str, Any]:
    """Per-worktree lossless uninstall: never affects sibling worktrees, preserves conflicts & history."""
    worktree_root = resolve_worktree_root(project_dir)
    state_dir = dgs_state_dir(project_dir)
    mpath = install_manifest_path(state_dir, worktree_root)
    if not mpath.is_file():
        inherited_hosts = _detect_inherited_dgs_hosts(worktree_root, hosts)
        if not inherited_hosts:
            return {
                "status": "not_installed_in_worktree",
                "worktree_root": str(worktree_root),
                "conflicts": [],
                "actions": [],
                "decision_history_preserved": True,
            }
        with FileLock(lock_path(state_dir)):
            return _uninstall_inherited_without_manifest(
                worktree_root,
                target_hosts=inherited_hosts,
            )

    with FileLock(lock_path(state_dir)):
        manifest = read_json_checked(mpath)
        target_hosts = hosts or list(manifest.get("installed_hosts") or [])
        entries: dict[str, dict[str, Any]] = dict(manifest.get("entries") or {})
        hook_configs: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (manifest.get("hook_configs") or {}).items()
        }
        conflicts: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []

        for host in target_hosts:
            if host in hook_configs:
                hc = hook_configs[host]
                res, rem_entries, hc_conflicts = _remove_claude_or_codex_hooks_json(
                    worktree_root / hc["rel_path"],
                    host=host,
                    created_by_dgs=bool(hc.get("created_by_dgs")),
                    prev_entries=hc.get("entries") or {},
                )
                actions.append(res)
                if hc_conflicts:
                    conflicts.extend(hc_conflicts)
                    hook_configs[host] = {**hc, "entries": rem_entries}
                else:
                    del hook_configs[host]

        for rel_path in list(entries.keys()):
            entry = entries[rel_path]
            if entry.get("host") not in target_hosts:
                continue
            dest = worktree_root / rel_path
            res = _remove_managed_file(dest, entry)
            actions.append(res)
            if res.get("action") == "conflict_preserved":
                conflicts.append(res)
            else:
                del entries[rel_path]

        if "antigravity" in target_hosts:
            plugin_dir = worktree_root / ".agents" / "plugins" / "dgs-governance"
            if plugin_dir.is_dir():
                for sub in sorted(plugin_dir.rglob("*"), reverse=True):
                    if sub.is_dir():
                        try:
                            sub.rmdir()
                        except OSError:
                            pass
                try:
                    plugin_dir.rmdir()
                except OSError:
                    pass

        remaining_hosts = [h for h in (manifest.get("installed_hosts") or []) if h not in target_hosts]
        if not remaining_hosts and not conflicts and not entries and not hook_configs:
            mpath.unlink(missing_ok=True)
        else:
            manifest["installed_hosts"] = remaining_hosts
            manifest["entries"] = entries
            manifest["hook_configs"] = hook_configs
            manifest["updated_at"] = utc_now_iso()
            atomic_write_json(mpath, manifest)

        return {
            "status": "uninstalled_with_conflicts" if conflicts else "uninstalled",
            "worktree_root": str(worktree_root),
            "removed_hosts": target_hosts,
            "remaining_hosts": remaining_hosts,
            "conflicts": conflicts,
            "actions": actions,
            "decision_history_preserved": True,
        }
