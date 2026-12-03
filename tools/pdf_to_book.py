#!/usr/bin/env python3
"""Checkout entry point for the installed bundle command."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from book_maker.pipeline.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
