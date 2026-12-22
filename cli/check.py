"""Read-only DGS pilot. Inputs are declarations, never proof of approval."""
import argparse
import json
import sys
from pathlib import Path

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


def filled(value):
    return isinstance(value, str) and value.strip().lower() not in {
        "", "tbd", "todo", "收到", "已读", "true", "false", "待确认", "待补"
    }


def names(value, allowed, key, required=False):
    if (not isinstance(value, list) or (required and not value)
            or any(not isinstance(i, str) or i not in allowed for i in value)):
        raise ValueError(f"{key} 需要已知分类列表，可选 " + ", ".join(sorted(allowed)))
    return set(value)


def check(current, manifest):
    if not isinstance(current, dict) or not isinstance(manifest, dict):
        raise ValueError("两个文件都应为对象")
    versions = current.get("domains")
    if not filled(current.get("revision")) or not isinstance(versions, dict):
        raise ValueError("缺少独立基线 revision 或 domains")
    if current.get("status", "active") != "active":
        raise ValueError("治理基线尚未生效")
    changes = names(manifest.get("changes"), IMPACT, "changes", True)
    scope = names(manifest.get("scope", []), DOMAINS, "scope",
                  bool(changes & {"fix", "internal"}))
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

    def require(section, fields):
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
        node = manifest
        for key in path.split("."):
            node = node.get(key) if isinstance(node, dict) else None
        if not filled(node):
            missing.append(path)
    return {"revision": current["revision"], "domains": sorted(domains),
            "required": required, "reread": stale, "missing": missing,
            "declarations_complete": not (stale or missing)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        result = check(*(json.loads(p.read_text(encoding="utf-8-sig"))
                         for p in (args.baseline, args.manifest)))
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["declarations_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
