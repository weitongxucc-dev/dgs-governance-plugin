"""DGS v2.0 zero-dependency governance core (Python 3.10+ stdlib only)."""

__version__ = "2.0.0-rc.2"
SCHEMA_VERSION = "2.0"

KNOWN_HOSTS = ("claude-code", "codex", "antigravity")
KNOWN_DOMAINS = ("global", "product", "architecture", "ui", "data", "engineering")
APPROVAL_TYPES = (
    "review_only",
    "prototype_approved",
    "implementation_approved",
    "publish_approved",
    "resume_approved",
)
RECEIPT_STATUSES = (
    "pending_unknown",
    "reconciled_written",
    "reconciled_absent",
    "unverifiable",
)
