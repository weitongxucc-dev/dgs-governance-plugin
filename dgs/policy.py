"""Path-to-domain mapping, quiet-path rules, multi-file patch/shell extraction, and privacy checks."""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import Any

from dgs import KNOWN_DOMAINS

DEFAULT_DOMAIN_RULES: list[tuple[str, list[str]]] = [
    ("PRD.md", ["product"]),
    ("docs/product/*", ["product"]),
    ("src/import*", ["product", "ui"]),
    ("src/product/*", ["product"]),
    ("src/workflow/*", ["product"]),
    ("DESIGN.md", ["ui"]),
    ("docs/design/*", ["ui"]),
    ("src/ui/*", ["ui"]),
    ("src/components/*", ["ui"]),
    ("frontend/*", ["ui"]),
    ("web/*", ["ui"]),
    ("docs/architecture/*", ["architecture"]),
    ("src/core/*", ["architecture"]),
    ("src/service*", ["architecture"]),
    ("src/backend/*", ["architecture"]),
    ("src/data/*", ["data"]),
    ("src/storage/*", ["data"]),
    ("schema/*", ["data"]),
    ("migrations/*", ["data"]),
    ("src/*", ["engineering"]),
    ("docs/development.md", ["engineering"]),
    ("tests/*", ["engineering"]),
    ("scripts/*", ["engineering"]),
    ("AGENTS.md", ["global"]),
    ("CLAUDE.md", ["global"]),
    ("GEMINI.md", ["global"]),
    ("docs/governance/*", ["global"]),
]

DEFAULT_DRAFT_PATTERNS: list[str] = [
    "drafts/*",
    "*.draft.*",
    "docs/proposals/*",
    "docs/drafts/*",
    "scratch/*",
]

DEFAULT_UNRELATED_PATTERNS: list[str] = [
    "README.md",
    "README.*",
    "LICENSE",
    "LICENSE.*",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    ".gitignore",
    ".editorconfig",
    "docs/*.md",
]

_READONLY_SHELL_PREFIXES = (
    "ls",
    "cat",
    "head",
    "tail",
    "pwd",
    "echo",
    "printf",
    "rg",
    "grep",
    "find",
    "wc",
    "stat",
    "diff",
    "git status",
    "git diff",
    "git log",
    "git show",
    "git branch",
    "git rev-parse",
    "python3 -m unittest",
    "python -m unittest",
    "pytest",
)

_WRITE_SHELL_RE = re.compile(
    r"(?:>>?|<<|\btee\b|\bcp\b|\bmv\b|\brm\b|\bmkdir\b|\btouch\b|\bsed\s+-i|\bperl\s+-i|\btruncate\b|\bpatch\b|\bdd\s+[^\n]*\bof=|\bchmod\b|\bgit\s+(?:add|commit|checkout|reset|merge|rebase|pull|push|apply)\b|write_text|write_bytes|writeFile|open\([^)]*['\"][wax])",
    re.IGNORECASE,
)


def load_domain_config(worktree_root: Path) -> dict[str, Any]:
    cfg_path = worktree_root / "docs" / "governance" / "domain-map.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def normalize_rel_path(raw_path: str, worktree_root: Path, *, cwd: Path | None = None) -> str:
    text = raw_path.strip().strip('"').strip("'")
    if not text:
        return ""
    p = Path(text)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(worktree_root.resolve()).as_posix()
        except ValueError:
            return p.as_posix()
    if cwd is not None:
        try:
            return (cwd.resolve() / p).resolve().relative_to(worktree_root.resolve()).as_posix()
        except ValueError:
            pass
    return text.replace("\\", "/").lstrip("./")


def is_draft_path(rel_path: str, worktree_root: Path) -> bool:
    cfg = load_domain_config(worktree_root)
    patterns = cfg.get("draft_paths") or DEFAULT_DRAFT_PATTERNS
    norm = normalize_rel_path(rel_path, worktree_root)
    return any(fnmatch.fnmatch(norm, pat) for pat in patterns)


def is_small_fix_path(rel_path: str, worktree_root: Path) -> bool:
    cfg = load_domain_config(worktree_root)
    patterns = cfg.get("small_fix_paths") or []
    norm = normalize_rel_path(rel_path, worktree_root)
    return any(fnmatch.fnmatch(norm, pat) for pat in patterns)


def is_unrelated_path(rel_path: str, worktree_root: Path) -> bool:
    """Explicit allowlist of non-governed meta/readme/top-level doc paths.

    Unmatched business source paths (e.g. lib/importer.py) are NOT unrelated;
    they remain governed by the `global` domain.
    """
    cfg = load_domain_config(worktree_root)
    patterns = cfg.get("unrelated_paths") or DEFAULT_UNRELATED_PATTERNS
    norm = normalize_rel_path(rel_path, worktree_root)
    if not norm:
        return False
    for pat in patterns:
        if pat == "docs/*.md":
            if norm.startswith("docs/") and norm.count("/") == 1 and norm.endswith(".md"):
                return True
            continue
        if "/" not in pat:
            # Root-level meta/readme files only (never match nested source files)
            if "/" not in norm and fnmatch.fnmatch(norm, pat):
                return True
            continue
        if fnmatch.fnmatch(norm, pat):
            return True
    return False


def _effective_domain_rules(worktree_root: Path) -> list[tuple[str, list[str]]]:
    cfg = load_domain_config(worktree_root)
    custom_rules = cfg.get("rules")
    rules: list[tuple[str, list[str]]] = []
    if isinstance(custom_rules, dict):
        for pat, doms in custom_rules.items():
            if isinstance(doms, list):
                rules.append((pat, [d for d in doms if d in KNOWN_DOMAINS]))
    rules.extend(DEFAULT_DOMAIN_RULES)
    return rules


def classify_paths(paths: list[str], worktree_root: Path) -> dict[str, Any]:
    """Classify touched paths into draft, governed (with domains), or explicitly unrelated.

    Unmatched business/code paths (such as lib/importer.py) remain governed under `global`.
    """
    rules = _effective_domain_rules(worktree_root)
    draft_paths: list[str] = []
    governed_paths: list[str] = []
    unrelated_paths: list[str] = []
    domains: set[str] = set()

    for raw in paths:
        norm = normalize_rel_path(raw, worktree_root)
        if not norm:
            continue
        if is_draft_path(norm, worktree_root):
            draft_paths.append(norm)
            continue
        matched_doms: set[str] = set()
        for pat, doms in rules:
            if fnmatch.fnmatch(norm, pat) or norm == pat:
                matched_doms.update(doms)
        if matched_doms:
            governed_paths.append(norm)
            domains.update(matched_doms)
        elif is_unrelated_path(norm, worktree_root):
            unrelated_paths.append(norm)
        else:
            # Unmatched non-allowlisted path (e.g. lib/importer.py) stays governed by `global`!
            governed_paths.append(norm)
            domains.add("global")

    if governed_paths:
        domains.add("global")
    return {
        "draft_paths": draft_paths,
        "governed_paths": governed_paths,
        "unrelated_paths": unrelated_paths,
        "domains": sorted(domains),
        "all_draft": bool(paths) and not governed_paths and not unrelated_paths,
        "all_unrelated_or_draft": bool(paths) and not governed_paths,
    }


def map_paths_to_domains(paths: list[str], worktree_root: Path) -> list[str]:
    """Map touched repository paths to governed domains (excluding drafts and unrelated docs)."""
    return classify_paths(paths, worktree_root)["domains"]


def extract_targets_from_apply_patch(patch_text: str) -> list[str]:
    """Extract all added, updated, deleted, or moved file paths from Codex apply_patch text."""
    targets: list[str] = []
    for line in patch_text.splitlines():
        m = re.match(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s+(.+?)\s*$", line)
        if m:
            targets.append(m.group(1).strip())
            continue
        m2 = re.match(r"^\*\*\*\s+Move\s+to:\s+(.+?)\s*$", line)
        if m2:
            targets.append(m2.group(1).strip())
    return list(dict.fromkeys(targets))


def is_dgs_read_or_status_command(command: str) -> bool:
    cmd = command.strip()
    if any(tok in cmd for tok in ("&&", "||", ";", "|", ">", "<")):
        return False
    return bool(
        re.search(
            r"\b(?:dgs(?:\.py)?|python3?\s+(?:-B\s+)?(?:-m\s+dgs|[^\s]*dgs\.py))\s+(?:read|ack|status|check|hook|receipt)\b",
            cmd,
        )
    )


def analyze_shell_command(command: str) -> tuple[bool, list[str]]:
    """Return (is_write, extracted_target_paths) for a shell command string."""
    cmd = command.strip()
    if not cmd:
        return False, []
    if is_dgs_read_or_status_command(cmd):
        return False, []

    # Check if purely a read-only command with no redirection/mutation operators
    has_write_op = bool(_WRITE_SHELL_RE.search(cmd))
    if not has_write_op:
        for prefix in _READONLY_SHELL_PREFIXES:
            if cmd == prefix or cmd.startswith(prefix + " "):
                return False, []
        return False, []

    # Extract probable file paths from redirections or common write patterns
    targets: list[str] = []
    for m in re.finditer(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*['\"]?([^\s'\";&|]+)['\"]?", cmd):
        cand = m.group(1)
        if cand not in ("/dev/null", "&1", "&2"):
            targets.append(cand)
    for m in re.finditer(r"Path\(\s*['\"]([^'\"]+)['\"]\s*\)", cmd):
        targets.append(m.group(1))
    for m in re.finditer(r"open\(\s*['\"]([^'\"]+)['\"]\s*,", cmd):
        targets.append(m.group(1))
    for m in re.finditer(r"\b(?:touch|rm(?:\s+-[rf]+)?|cp\s+\S+|mv\s+\S+)\s+['\"]?([^\s'\";&|]+)['\"]?", cmd):
        targets.append(m.group(1))
    return True, list(dict.fromkeys(targets))


def check_privacy_leak(text: str, forbidden_markers: list[str]) -> list[str]:
    """Return any forbidden project-private markers detected in outbound text or artifacts."""
    hits: list[str] = []
    for marker in forbidden_markers:
        if marker and marker in text:
            hits.append(marker)
    return hits
