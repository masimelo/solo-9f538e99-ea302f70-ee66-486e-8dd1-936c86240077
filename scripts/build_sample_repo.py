#!/usr/bin/env python3
"""Build the bundled local Git sample repository.

Usage:
    python scripts/build_sample_repo.py [--target /path/to/sample-repo]

Default target is ``data/sample-repo`` at the project root.  The Docker image
runs this script at build time with ``--target /data/sample-repo``.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.fixture import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
