"""CLI modes for the instance export, the price list and Main's usage cache."""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .admin_api import on_main
from .config import CODE_ROOT
from .usage_archive import from_clone
from .usage_base import epoch
from .usage_fleet import listings
from .usage_logs import DOCUMENT_BYTES, extract
from .usage_prices import URLS, Price, described
from .usage_protocol import WIRE_BYTES, calendar, daily_only_export, encode, export, number, require
from .usage_recovery import import_requests, log_roots
from .usage_summary import daily_summary
from .usage_sync import (
    CONFIG_ENV,
    ERRORS,
    INTERVAL,
    combined_view,
    correct_price,
    cycle,
    read_config,
    refresh,
    restore,
)
from .usage_view import RangeError, moment, stamp

VERSION = "2026.12.28.3"
REFRESH_DELAY = 60  # an installation that collects from nobody has nothing urgent to do at startup
CYCLE_SECONDS = 300  # sources are read side by side, each for about a minute at most
EXPORT_FAILED = 3  # not 1, which Main reads as "this installation does not know the current protocol"
log = logging.getLogger(__name__)


class UnknownRequest(Exception):
    pass


def answer(data_dir, request):
    """Reply to Main's fixed request grammar: a protocol, a checkpoint and, in the current one, days of minute detail."""
    match = re.fullmatch(r"usage-export-(?:v2 (0|[1-9][0-9]{0,15})|v3 (0|[1-9][0-9]{0,15})((?: [1-9][0-9]{7}){0,40}))", request)
    if match is None:
        raise UnknownRequest("Unknown export request")
    if match[1]:
        return daily_only_export(export(data_dir, number(int(match[1])), now=time.time()))
    return export(data_dir, number(int(match[2])), [calendar(int(value)) for value in match[3].split()], now=time.time())


def rates(values):
    """Five USD prices per million tokens as microdollars; "-" is a price the provider does not have."""
    found = []
    for value in values:
        try:
            found.append(None if value == "-" else int(Decimal(value) * 1_000_000))
        except (InvalidOperation, ValueError, OverflowError):
            raise ValueError("Prices are USD numbers per million tokens, or -") from None
    return found


def instant(value, name):
    return epoch(stamp(moment(value, name)))


def main(version=VERSION):
    parser = argparse.ArgumentParser(description="Bot Boss usage accounting")
    parser.add_argument("--version", action="version", version=version)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--config", type=Path, default=os.getenv(CONFIG_ENV))
    modes = parser.add_subparsers(dest="mode", required=True)
    exporting = modes.add_parser("export", help="Read one installation's bounded numeric daily totals")
    modes.add_parser("export-ssh", help="Forced-command export for Main's read-only SSH key")
    combine = modes.add_parser("combine", help="Read Main's cached combined data offline")
    for command in (exporting, combine):
        command.add_argument("--start", metavar="YYYY-MM-DD")
        command.add_argument("--end", metavar="YYYY-MM-DD")
    combine.add_argument("--from", dest="begin", metavar="YYYY-MM-DDTHH:MM", help="Tbilisi time, included")
    combine.add_argument("--to", dest="stop", metavar="YYYY-MM-DDTHH:MM", help="Tbilisi time, not included")
    modes.add_parser("pull", help="Collect installed sources, refresh prices and publish if enabled")
    modes.add_parser("refresh", help="Maintain this installation's own ledger and price list")
    extracting = modes.add_parser("extract", help="Print the token counts of Claude and Codex session logs, for import",
                                  description="Run it as a user who can read the logs. It prints numbers, times, model names "
                                              "and session and message IDs, never text, and changes nothing.")
    extracting.add_argument("--logs", type=Path, action="append", metavar="DIR",
                            help="a Claude directory with a projects folder or a Codex directory with a sessions folder, "
                                 "repeatable (default: this user's own)")
    modes.add_parser("import", help="Complete recorded usage with extract's output from standard input")
    restore_mode = modes.add_parser("restore", help="Load a committed archive from an existing clone")
    restore_mode.add_argument("clone", type=Path)
    price = modes.add_parser("correct-price", help="Append a price correction; recorded prices stay visible",
                             description="Prices are USD per million tokens: input, cache read, 5-minute (short) cache "
                                         "write, 1-hour (long) cache write, output. Use - for a price that does not exist.")
    price.add_argument("provider", choices=list(URLS))
    price.add_argument("model")
    names = ("INPUT", "CACHE_READ", "WRITE_SHORT", "WRITE_LONG", "OUTPUT")
    price.add_argument("--rates", nargs=5, metavar=names, required=True)
    price.add_argument("--long-rates", nargs=5, metavar=names, help="prices of prompts above --long-over tokens")
    price.add_argument("--long-over", type=int, default=0, metavar="TOKENS")
    price.add_argument("--from", dest="begin", required=True, metavar="YYYY-MM-DDTHH:MM", help="Tbilisi time")
    price.add_argument("--until", metavar="YYYY-MM-DDTHH:MM", help="Tbilisi time; without it, until the page's price changes")
    price.add_argument("--reason", required=True)
    args = parser.parse_args()
    data_dir = args.data or Path(os.environ.get("AI_MANAGER_DATA", "~/.local/share/linko-bot-manager")).expanduser()
    try:
        if args.mode in ("export", "export-ssh"):
            if args.mode == "export-ssh":
                doc = answer(data_dir, os.getenv("SSH_ORIGINAL_COMMAND", ""))
            else:
                doc = daily_summary(data_dir, start=args.start, end=args.end)
            raw = encode(doc)
            require(len(raw) < WIRE_BYTES)
            sys.stdout.buffer.write(raw + b"\n")
            return
        if args.mode == "extract":
            raw, files = extract(args.logs or log_roots(), time.time())
            sys.stdout.buffer.write(raw + b"\n")
            print(f"Read {files} log files", file=sys.stderr)
            return
        if args.mode == "import":
            print(json.dumps(import_requests(data_dir, sys.stdin.buffer.read(DOCUMENT_BYTES + 1).strip()), indent=1))
            return
        if args.mode == "refresh":
            refresh(data_dir)
            return
        if args.mode == "correct-price":
            long_rates = [rates(args.long_rates)] if args.long_rates else []
            require(bool(long_rates) == bool(args.long_over))
            doc = correct_price(data_dir, args.provider, args.model, Price([rates(args.rates), *long_rates], args.long_over),
                                instant(args.begin, "--from"), instant(args.until, "--until") if args.until else 0, args.reason)
            print(json.dumps(described(doc), indent=1))
            return
        config = read_config(args.config)
        if args.mode == "pull":
            if not on_main() or os.getenv("AI_MANAGER_RESTRICTED") == "1":
                parser.exit(1, "Usage pull requires an unrestricted Main installation\n")
            state = cycle(data_dir, config, listings=listings)
            print(encode({"sources": state["statuses"], "archive_status": state["archive_error"],
                          "pending_documents": len(state["pending"])}).decode())
            return
        if args.mode == "restore":
            restore(data_dir, from_clone(args.clone.resolve()), repo=config.repo)
        chosen = {name: getattr(args, name, None) for name in ("start", "end", "begin", "stop")}
        sys.stdout.write(json.dumps(combined_view(data_dir, config, **chosen), separators=(",", ":")) + "\n")
    except (UnknownRequest, RangeError) as error:
        parser.exit(1, f"{error}\n")
    except ERRORS:
        parser.exit(EXPORT_FAILED if args.mode == "export-ssh" else 1,
                    "Usage operation failed. Check the configured sources, local data or archive.\n")


async def schedule(data_dir, config_path, mode="pull", delay=0):
    """One child at a time, independent of the app server, its queue and its worker processes."""
    argv = [sys.executable, "-m", "ai_manager.usage_cli", "--data", str(data_dir)]
    if config_path:
        argv.extend(("--config", config_path))
    await asyncio.sleep(delay)
    while True:
        try:
            child = await asyncio.create_subprocess_exec(
                *argv, mode,
                cwd=CODE_ROOT, stdout=asyncio.subprocess.DEVNULL)  # its warnings go to the service log
            try:
                if await asyncio.wait_for(child.wait(), timeout=CYCLE_SECONDS):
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
