#!/usr/bin/env python3
"""Run Bot Boss usage modes from a repository checkout."""

import os
import sys
from pathlib import Path

VERSION = "2026.12.27.4"

sys.dont_write_bytecode = os.geteuid() == 0  # `sudo ... extract` leaves no root-owned files in the checkout
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_manager.usage_cli import main  # noqa: E402

if __name__ == "__main__":
    main(VERSION)
