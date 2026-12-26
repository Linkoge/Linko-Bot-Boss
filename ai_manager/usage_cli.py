"""CLI modes for the instance export and Main's usage cache."""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from contextlib import suppress
from pathlib import Path

from .admin_api import on_main
from .config import CODE_ROOT
from .usage_archive import from_clone
from .usage_protocol import WIRE_BYTES, encode, number, require, snapshot
from .usage_summary import daily_summary
from .usage_sync import (
    CONFIG_ENV,
    ERRORS,
    INTERVAL,
    combined_view,
    cycle,
    read_config,
    restore,
)

VERSION = "2026.12.26.1"
log = logging.getLogger(__name__)


def main(version=VERSION):
    parser = argparse.ArgumentParser(description="Bot Boss daily usage accounting")
    parser.add_argument("--version", action="version", version=version)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--config", type=Path, default=os.getenv(CONFIG_ENV))
    modes = parser.add_subparsers(dest="mode", required=True)
    export = modes.add_parser("export", help="Read one installation's bounded numeric snapshot")
    modes.add_parser("export-ssh", help="Forced-command export for Main's read-only SSH key")
    combine = modes.add_parser("combine", help="Read Main's cached combined data offline")
    for command in (export, combine):
        command.add_argument("--start", metavar="YYYY-MM-DD")
        command.add_argument("--end", metavar="YYYY-MM-DD")
    modes.add_parser("pull", help="Collect installed sources, refresh prices and publish if enabled")
    restore_mode = modes.add_parser("restore", help="Load a committed archive from an existing clone")
    restore_mode.add_argument("clone", type=Path)
    args = parser.parse_args()
    data_dir = args.data or Path(os.environ.get("AI_MANAGER_DATA", "~/.local/share/linko-bot-manager")).expanduser()
    try:
        if args.mode in ("export", "export-ssh"):
            checkpoint = 0
            if args.mode == "export-ssh":
                request = re.fullmatch(r"usage-export-v2 (0|[1-9][0-9]{0,15})",
                                       os.getenv("SSH_ORIGINAL_COMMAND", ""))
                require(request is not None)
                checkpoint = number(int(request[1]))
            doc = daily_summary(data_dir, start=getattr(args, "start", None), end=getattr(args, "end", None),
                                checkpoint=checkpoint)
            snapshot(doc)
            raw = encode(doc)
            require(len(raw) < WIRE_BYTES)
            sys.stdout.buffer.write(raw + b"\n")
            return
        config = read_config(args.config)
        if args.mode == "pull":
            if not on_main() or os.getenv("AI_MANAGER_RESTRICTED") == "1":
                parser.exit(1, "Usage pull requires an unrestricted Main installation\n")
            state = cycle(data_dir, config)
            print(encode({"sources": state["statuses"], "archive_status": state["archive_error"],
                          "pending_documents": len(state["pending"])}).decode())
            return
        if args.mode == "restore":
            restore(data_dir, from_clone(args.clone.resolve()), repo=config.repo)
        sys.stdout.write(json.dumps(combined_view(
            data_dir, config, getattr(args, "start", None), getattr(args, "end", None)), separators=(",", ":")) + "\n")
    except ERRORS:
        parser.exit(1, "Usage operation failed. Check the configured sources, local data or archive.\n")


async def schedule(data_dir, config_path):
    """One child at a time, independent of the app server, its queue and its worker processes."""
    argv = [sys.executable, "-m", "ai_manager.usage_cli", "--data", str(data_dir)]
    if config_path:
        argv.extend(("--config", config_path))
    while True:
        try:
            child = await asyncio.create_subprocess_exec(
                *argv, "pull",
                cwd=CODE_ROOT, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                if await asyncio.wait_for(child.wait(), timeout=180):
                    log.warning("Usage collection process failed")
            finally:
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()
        except (OSError, TimeoutError):
            log.warning("Usage collection process unavailable or timed out")
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    main()
