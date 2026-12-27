"""Correct, once, what earlier versions recorded for resumed Claude sessions.

They took the session's whole counter for the usage of its last turn (usage_session.py). The reports are retained, so each
final report and the usage stored with its execution are reduced to their own turn when the upgraded application starts.
The reported counter stays beside them as `sessionUsage`. usage_ledger.correct() does the same for days that are already
folded. This is separate from the recovery of details from logs, which never changes a token count."""

import json
import logging
import sqlite3
import time
from pathlib import Path

from . import usage_base as base
from . import usage_session as session
from .usage_base import count, epoch, obj

CORRECTED_KEY = "usage_sessions_corrected_v1"
OVERLAP = 7 * 86400  # longest accepted run
FIELDS = ("cachedInputTokens", "cacheCreationInputTokens", "outputTokens")
log = logging.getLogger(__name__)


def is_corrected(conn):
    return bool(conn.execute("SELECT 1 FROM settings WHERE key=?", (CORRECTED_KEY,)).fetchone())


def measures(models):
    """{model: [fresh, read, write, output]} from the protocol's counts per model."""
    found = {}
    for name, raw in obj(models).items():
        read, write, output = (count(obj(raw).get(field)) for field in FIELDS)
        found[name] = [max(0, count(obj(raw).get("inputTokens")) - read - write), read, write, output]
    return found


def report(usage, models):
    """A final report with these tokens per model."""
    named = {name: dict(zip(("inputTokens", *FIELDS), (fresh + read + write, read, write, output)))
             for name, (fresh, read, write, output) in models.items()}
    fresh, read, write, output = session.size(models)
    total = {**dict(zip(("inputTokens", *FIELDS), (fresh + read + write, read, write, output))),
             "totalTokens": fresh + read + write + output}
    return {**{key: value for key, value in usage.items() if key != "noStableMessages"},
            "total": total, "last": total, "modelUsage": named}


def as_reported(usage):
    """A corrected report as it was before, for finding what was folded from it."""
    return report(usage, usage["sessionUsage"]) if usage.get("corrected") else usage


def corrected(usage, own, earlier, known):
    """The report of only its own turn, or the same one when it already is."""
    total = measures(usage["modelUsage"])
    share = session.run_usage(total, own, earlier, known)
    if share == total:
        return usage
    marks = {"sessionUsage": total, "corrected": True}
    if share is None and not own:  # nothing tells what this turn used: a gap, not a guess
        return {**report(usage, {}), "noStableMessages": True, **marks}
    return {**report(usage, own if share is None else share), **marks}


class Session:
    """The reports of one native session in the order they came."""

    def __init__(self):
        self.totals, self.closed = [], True
        self.slot, self.known, self.own = None, True, {}
        self.finals = {}  # slot -> its report as it should be

    def observe(self, slot, usage):
        """Returns the corrected report when a report has to be replaced."""
        if slot in self.finals:  # a replay
            return self.finals[slot] if usage and usage.get("final") else None
        if slot != self.slot:
            self.slot, self.known, self.own, self.closed = slot, self.closed, {}, False
        if not usage:
            return None
        if not usage.get("final"):
            self.own = measures(usage.get("modelUsage")) or self.own
            return None
        total = usage.get("sessionUsage") or measures(usage.get("modelUsage"))
        if not total and self.totals:
            return None  # its counter is not known
        fixed = None
        if "sessionUsage" not in usage:
            own = session.request_totals(obj(usage.get("requests"))) or self.own
            fixed = corrected(usage, own, self.totals[-session.KEPT:], self.known)
            fixed = None if fixed is usage else fixed
        self.finals[slot], self.closed = fixed, True
        self.totals.append(total)
        return fixed


def correct_session(conn, executions):
    """Replace the wrong reports of one session with these executions {id: turn}. Returns its counter for later turns, or
    None without any report."""
    found, stored, events = Session(), {}, []
    for eid in executions:
        events += conn.execute("""SELECT seq,execution_id,payload FROM events WHERE execution_id=?
            AND kind IN ('turn/started','thread/tokenUsage/updated')""", (eid,))
    for row in sorted(events, key=lambda row: row["seq"]):
        event = obj(row["payload"])
        usage = obj(event.get("tokenUsage"))
        turn = event.get("turnId") or obj(event.get("turn")).get("id") or executions[row["execution_id"]]
        attempt = count(usage.get("usageAttempt") or event.get("usageAttempt"))
        if fixed := found.observe((turn, attempt), usage):
            conn.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps({**event, "tokenUsage": fixed}), row["seq"]))
            stored[row["execution_id"]] = fixed
    for eid, fixed in stored.items():
        old = obj(conn.execute("SELECT usage FROM executions WHERE id=?", (eid,)).fetchone()["usage"])
        if old.get("final") and "sessionUsage" not in old and old.get("usageAttempt") == fixed.get("usageAttempt"):
            turn = {} if fixed.get("noStableMessages") else fixed["last"]
            conn.execute("UPDATE executions SET usage=? WHERE id=?", (json.dumps({**old, **fixed, "turn": turn}), eid))
    return {"totals": found.totals[-session.KEPT:], "open": not found.closed} if found.totals else None


def remember(data_dir, thread, counter):
    """Tell claude_host.py where the counter of a session stands that it started before it kept this itself."""
    path = Path(data_dir) / "claude-threads" / f"{thread}.json"
    try:
        if Path(thread).name == thread and path.is_file() and "sessionUsage" not in (state := json.loads(path.read_text())):
            draft = path.with_suffix(".tmp")
            draft.write_text(json.dumps({**state, "sessionUsage": counter}))
            draft.replace(path)
    except (OSError, ValueError, TypeError):
        pass  # its next turn then counts its own messages


def correct_sessions(conn, data_dir):
    """Once per database, for the sessions used since the statistics began. A failure leaves everything for the next start."""
    if is_corrected(conn):
        return
    conn.execute("SAVEPOINT usage_sessions")
    try:
        threads = {}
        for row in conn.execute("""SELECT id,thread_id,turn_id FROM executions WHERE thread_id IN
                (SELECT thread_id FROM executions WHERE started_at>=?)""", (epoch(base.START_DAY) - OVERLAP,)):
            threads.setdefault(row["thread_id"], {})[row["id"]] = row["turn_id"]
        for thread, executions in threads.items():
            if counter := correct_session(conn, executions):
                remember(data_dir, thread, counter)
        conn.execute("INSERT INTO settings VALUES(?,?)", (CORRECTED_KEY, json.dumps(time.time())))
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        conn.execute("ROLLBACK TO usage_sessions")
        log.warning("Recorded usage of resumed sessions could not be corrected")
    conn.execute("RELEASE usage_sessions")
