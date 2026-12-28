"""Fill the prompt sizes and cache lifetimes that reports left out from the providers' session logs.

Only sessions this installation started are looked up, and only while some of their recorded usage lacks a detail. The
logs divide tokens that are already counted (Turn.recover, usage_ledger.refine). They add usage in one case: an emergency
repair attempt that recorded none (usage_summary.repair_attempts, usage_ledger.refine_repairs)."""

import hashlib
import os
import time
from contextlib import closing
from pathlib import Path

from . import usage_base as base
from . import usage_ledger as ledger
from . import usage_logs as logs
from .usage_base import detail_floor, epoch, obj
from .usage_summary import OVERLAP, Capture, Logged, maintain, opened, recent

ROOTS_ENV = "AI_MANAGER_USAGE_LOGS"
READ_SECONDS = 30
WAIT_SECONDS = 90  # for the collector's own maintenance to finish


def log_roots():
    """The Claude and Codex directories whose logs this user reads: its own, unless others are set."""
    if chosen := os.environ.get(ROOTS_ENV):
        return [Path(path) for path in chosen.split(os.pathsep) if path]
    return [Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"),
            Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")]


def lacking_sessions(data_dir, now, everything):
    """(sessions with a turn that lacks details, helper sessions that may explain a helper row that does)."""
    snapshot, floor = ledger.Snapshot(data_dir), epoch(detail_floor(now))
    logged = Logged(snapshot.requests, snapshot.dates, snapshot.meta)
    with closing(opened(data_dir, 90)) as conn:
        conn.execute("BEGIN")
        recent(conn, data_dir, {} if everything else snapshot.meta, logged)
        named = {row[0] for row in conn.execute("SELECT DISTINCT thread_id FROM executions WHERE thread_id IS NOT NULL")}
        named |= {obj(content).get("thread_id") for (content,) in
                  conn.execute("SELECT content FROM memory WHERE name LIKE 'review:%'")}
    helpers = set()
    if ledger.lacking_helpers(data_dir):
        for path in (Path(data_dir) / "claude-threads").glob("*.json"):
            if path.stem not in named and path.stat().st_mtime >= floor:
                helpers.add(path.stem)
    return logged.lacking, helpers


def recover(data_dir, now, *, roots=None):
    """Read the logs this user can read. Files that did not change since their last reading are skipped."""
    with ledger.settling(data_dir):
        with ledger.writing(data_dir) as (conn, meta):
            marks = dict(conn.execute("SELECT file,mark FROM logs"))
            everything = not meta.get("searched")  # the first run also looks at days that are already folded
        sessions, helpers = lacking_sessions(data_dir, now, everything)
        since = max(epoch(detail_floor(now)), 0 if everything else epoch(meta.get("settled", base.START_DAY)) - OVERLAP)
        wanted, found, read = sessions | helpers, {}, {}
        deadline, finished = time.monotonic() + READ_SECONDS, True
        for root in (roots or log_roots()) if wanted else ():
            for path in logs.log_files(root, wanted):
                name = hashlib.sha256(os.fsencode(path)).hexdigest()
                try:
                    stream, info = logs.opened(path)
                    with stream:
                        mark = f"{info.st_size}:{info.st_mtime_ns}"
                        if marks.get(name) == mark or info.st_mtime < since:
                            continue
                        logs.read_log(path, stream, found, since, wanted, deadline)
                        read[name] = mark
                except logs.LogLimit:
                    finished = False  # what was read is kept, and the rest follows next time
                    break
                except OSError:
                    continue
        with ledger.writing(data_dir) as (conn, meta):
            changed = ledger.keep_requests(conn, meta, found, helpers, read, now)
            if finished:
                meta["searched"] = 1
    return changed


def patiently(work):
    """Run maintenance work, waiting for a run of the application that holds it."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            return work()
        except BlockingIOError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def import_requests(data_dir, raw, now=None):
    """Use what `extract` read from another user's logs. Returns counts for the person who runs it."""
    now = time.time() if now is None else now
    requests = logs.accept(raw)

    def keep():
        with ledger.settling(data_dir):
            sessions, helpers = lacking_sessions(data_dir, now, True)
            wanted = {key: request for key, request in requests.items() if key[0] in sessions | helpers}
            with ledger.writing(data_dir) as (conn, meta):
                return len(wanted), ledger.keep_requests(conn, meta, wanted, helpers, {}, now)

    before, repairs_before = unknown_details(data_dir)
    matching, changed = patiently(keep)
    patiently(lambda: maintain(data_dir, now))
    after, repairs_after = unknown_details(data_dir)
    return {"requests_read": len(requests), "of_sessions_lacking_details": matching, "new_or_larger": changed,
            "unknown_before": before, "unknown_after": after,
            "repairs_without_usage_before": repairs_before, "repairs_without_usage_after": repairs_after}


def unknown_details(data_dir):
    """(Claude tokens this installation still knows too little about for an exact price, repair attempts without any usage)."""
    capture = Capture(data_dir)
    models = {key for key, (provider, _) in capture.totals.models.items() if provider == "anthropic"}
    writes = prompts = repairs = 0
    for (_, _, model, worker, band), values in capture.daily().items():
        repairs += values[ledger.MISSING] if worker == ledger.REPAIR_TYPE else 0
        if model in models:
            writes += ledger.lacking({1: values})
            prompts += sum(values[:4]) if band == 0 else 0
    return {"cache_writes_without_lifetime": writes, "tokens_without_prompt_size": prompts}, repairs
