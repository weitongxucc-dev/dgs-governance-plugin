#!/usr/bin/env python3
"""Standalone entrypoint for DGS v2.0 CLI (zero external dependencies)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dgs.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
