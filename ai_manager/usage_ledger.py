"""Each installation's own usage ledger: helper counters, and settled usage already reduced from application records.

`detail` holds minutes of the last 30 days, and `sums` their total per day, changed only together with them. `daily`
holds what has no minute: helper usage recorded before minutes existed, and days whose detail was pruned. A daily total
is always `sums` plus `daily`, so nothing is counted twice."""

import fcntl
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .usage_base import DETAIL_DAYS, MINUTES, VALUES, Totals, count, day, day_of, detail_digest, shift_day

NAME = "ledger-v3.sqlite3"
LEGACY = "daily-v1.json"
LEGACY_BYTES = 8 * 1024 * 1024
KEYS = ("at", "project", "model", "worker", "band")
ROW = f"""({','.join(f'{name} INTEGER NOT NULL' for name in (*KEYS, *VALUES))},
 PRIMARY KEY({','.join(KEYS)})) WITHOUT ROWID"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value NOT NULL);
CREATE TABLE IF NOT EXISTS detail{ROW};
CREATE TABLE IF NOT EXISTS sums{ROW};
CREATE TABLE IF NOT EXISTS daily{ROW};
CREATE TABLE IF NOT EXISTS digests(day INTEGER PRIMARY KEY, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ids(id INTEGER PRIMARY KEY, witness TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS models(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, name TEXT NOT NULL);
"""
ADD = """INSERT INTO {} VALUES(%s) ON CONFLICT DO UPDATE SET %s""" % (
    ",".join("?" * (len(KEYS) + len(VALUES))), ",".join(f"{name}={name}+excluded.{name}" for name in VALUES))


class LedgerError(ValueError):
    """A damaged or busy ledger. Callers already treat usage ValueErrors as "usage unavailable", never as fatal."""


def path_of(data_dir):
    return Path(data_dir) / "usage" / NAME


def legacy_bytes(data_dir):
    try:
        with (Path(data_dir) / "usage" / LEGACY).open("rb") as stream:
            raw = stream.read(LEGACY_BYTES + 1)
    except FileNotFoundError:
        return b""
    if len(raw) > LEGACY_BYTES:
        raise LedgerError("Local usage counters exceed the import limit")
    return raw


def merge_legacy(meta, totals, raw):
    """Add an earlier version's daily helper counters. Their minute was never recorded, so they stay whole-day usage."""
    mark = hashlib.sha256(raw).hexdigest()
    if not raw or meta.get("imported") == mark:
        return False
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise LedgerError("Invalid usage counter file")
    witnesses = dict(data["ids"])
    names = {key: tuple(model) for key, model in data.get("models", [])}
    for row in data["rows"]:
        worker, elapsed, gap = row[11:14] if len(row) > 11 else (7, 0, 0)
        if totals.counts_at(row[0]):
            for key in filter(None, row[1:3]):
                totals.register(key, witnesses[key])
                if key in names:
                    totals.models[key] = names[key]
            totals.put((*row[:3], worker, 0), (*row[3:11], elapsed, gap, 0, 0))
    if "installation" in data:
        meta.setdefault("installation", data["installation"])
    meta["revision"] = max(meta.get("revision", 0), count(data.get("revision")))
    meta["imported"] = mark
    return True


def entries_of(conn, table, low, high):
    """[(key, values)] in key order."""
    return [(row[:5], row[5:]) for row in conn.execute(f"SELECT * FROM {table} WHERE at>=? AND at<? ORDER BY {','.join(KEYS)}",
                                                       (low, high)) if any(row[5:])]


class Snapshot:
    """One consistent reading that creates and changes no file.

    `totals` has every contribution since the settled day, minute by minute, and all usage of unknown time. Settled
    minutes are only summed per day in `sums`, with their digests, unless their day is asked for in `days`."""

    def __init__(self, data_dir, days=()):
        self.meta, self.totals = {}, Totals()
        self.sums, self.detail, self.digests = {}, {}, {}
        try:
            raw = legacy_bytes(data_dir)  # before the ledger: an import in between is then recognized by its mark
            path = path_of(data_dir)
            if path.exists():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                    conn.execute("BEGIN")
                    self.load(conn, days)
            merge_legacy(self.meta, self.totals, raw)
        except (sqlite3.Error, KeyError, TypeError, IndexError, AttributeError) as error:
            raise LedgerError("The local usage ledger is unreadable") from error

    def load(self, conn, days):
        self.meta.update(conn.execute("SELECT key,value FROM meta"))
        self.totals.ids.update(conn.execute("SELECT id,witness FROM ids"))
        self.totals.models.update((key, (provider, name)) for key, provider, name in
                                  conn.execute("SELECT id,provider,name FROM models"))
        settled = self.meta.get("settled", 0)
        for key, values in entries_of(conn, "daily", 0, MINUTES) + entries_of(conn, "detail", settled * 10000, 10**12):
            self.totals.put(key, values)
        self.sums = {key: values for key, values in entries_of(conn, "sums", 0, settled) if self.totals.counts_at(key[0])}
        held = dict(conn.execute("SELECT day,digest FROM digests"))
        for when in sorted({key[0] for key in self.sums}):
            if when in days or when not in held:
                self.detail[when] = entries_of(conn, "detail", when * 10000, (when + 1) * 10000)
            self.digests[when] = held.get(when) or detail_digest(self.detail[when])


def grouped(conn, low, high, size, slot=None):
    """Sum the minutes in [low, high) of one day into buckets of `size` minutes: [((first minute, ...), values)]."""
    bucket = {1: "at", 60: "at/100", 1440: "at*0"}.get(size, f"at/100*100+at%100/{int(size)}")
    source, start = ("slot=? AND", (slot,)) if slot is not None else ("", ())
    dims = ",".join(KEYS[1:])
    return [(row[:5], row[5:]) for row in conn.execute(
        f"SELECT MIN(at),{dims},{','.join(f'SUM({name})' for name in VALUES)} FROM detail WHERE {source} at>=? AND at<? "
        f"GROUP BY {bucket},{dims}", (*start, low, high))]


def minutes(data_dir, low, high, size):
    """grouped() for a settled day of this installation."""
    try:
        with closing(sqlite3.connect(path_of(data_dir).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            return grouped(conn, low, high, size)
    except sqlite3.Error as error:
        raise LedgerError("The local usage ledger is unreadable") from error


@contextmanager
def writing(data_dir):
    """One short exclusive transaction. Yields (conn, meta); meta is saved with the rows."""
    from .db import synchronous

    path = path_of(data_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as conn:
            conn.execute(f"PRAGMA synchronous={synchronous(path)}")
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='models'").fetchone():
                for statement in filter(str.strip, SCHEMA.split(";")):
                    conn.execute(statement)
                path.chmod(0o600)
            meta = dict(conn.execute("SELECT key,value FROM meta"))
            raw, old = legacy_bytes(data_dir), Totals()
            if merge_legacy(meta, old, raw):
                add(conn, meta, old)
            meta.setdefault("installation", uuid.uuid4().hex)
            yield conn, meta
            conn.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", meta.items())
            conn.execute("COMMIT")
        if raw:
            (path.parent / LEGACY).unlink(missing_ok=True)
    except (sqlite3.Error, KeyError, TypeError, IndexError, AttributeError) as error:
        raise LedgerError("The local usage ledger is unavailable") from error


def add(conn, meta, totals):
    """Add rows. A correction to a day whose detail is already pruned goes to its daily total."""
    for key, witness in totals.ids.items():
        conn.execute("INSERT OR IGNORE INTO ids VALUES(?,?)", (key, witness))
        if conn.execute("SELECT witness FROM ids WHERE id=?", (key,)).fetchone()[0] != witness:
            raise LedgerError(f"Usage identity collision for {key}")
    conn.executemany("INSERT OR REPLACE INTO models VALUES(?,?,?)",
                     [(key, *model) for key, model in totals.models.items()])
    for (at, *rest), values in totals.rows.items():
        if any(values):
            when = day_of(at)
            if at >= MINUTES and when >= meta.get("pruned", 0):
                conn.execute(ADD.format("detail"), (at, *rest, *values))
                conn.execute(ADD.format("sums"), (when, *rest, *values))
                conn.execute("DELETE FROM digests WHERE day=?", (when,))
            else:
                conn.execute(ADD.format("daily"), (when, *rest, *values))


def change_helper(data_dir, before, after):
    """Replace one helper's earlier report with its later one, minute by minute."""
    change = Totals()
    change.merge(after)
    if before:
        change.merge(before, -1)
    if any(map(any, change.rows.values())):
        with writing(data_dir) as (conn, meta):
            add(conn, meta, change)
            meta["revision"] = meta.get("revision", 0) + 1


def prune(conn, meta, now):
    """Fold minutes older than the detail window into their daily totals."""
    floor = shift_day(day(now), -DETAIL_DAYS)
    if floor > meta.get("pruned", 0):
        conn.executemany(ADD.format("daily"), conn.execute("SELECT * FROM sums WHERE at<?", (floor,)).fetchall())
        for table, column, limit in (("detail", "at", floor * 10000), ("sums", "at", floor), ("digests", "day", floor)):
            conn.execute(f"DELETE FROM {table} WHERE {column}<?", (limit,))
        meta["pruned"] = floor


def note_digests(data_dir):
    """Keep the digests of settled days, so an export does not read a month of minutes to name them."""
    snapshot = Snapshot(data_dir)
    for when in snapshot.detail:  # exactly the settled days without a kept digest
        with writing(data_dir) as (conn, _):
            entries = entries_of(conn, "detail", when * 10000, (when + 1) * 10000)
            conn.execute("INSERT OR REPLACE INTO digests VALUES(?,?)", (when, detail_digest(entries)))


@contextmanager
def settling(data_dir):
    """One maintenance run at a time, without holding the ledger itself while records are read."""
    root = path_of(data_dir).parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "ledger.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
