"""Each installation's own usage ledger: helper counters, and settled usage already reduced from application records.

`detail` holds minutes of the last 30 days, and `sums` their total per day, changed only together with them. `daily`
holds what has no minute: helper usage recorded before minutes existed, and days whose detail was pruned. A daily total
is always `sums` plus `daily`, so nothing is counted twice.

`dates` holds, for a run whose start day is folded, the request times its usage was divided by.

`requests` holds the counts of single provider requests recovered from session logs (usage_recovery.py). They tell the
prompt size and cache lifetime of tokens that are already counted, and the usage of repair attempts that recorded none."""

import fcntl
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .usage_base import (
    DETAIL_DAYS,
    EMPTY,
    MINUTES,
    VALUES,
    Totals,
    context_band,
    count,
    day,
    day_of,
    detail_digest,
    identity,
    minute,
    model_key,
    shift_day,
    undated,
)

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
CREATE TABLE IF NOT EXISTS dates(run TEXT PRIMARY KEY, requests TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS logs(file TEXT PRIMARY KEY, mark TEXT NOT NULL, read_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS requests(session TEXT NOT NULL, message TEXT NOT NULL, model TEXT NOT NULL, at INTEGER NOT NULL,
 fresh INTEGER NOT NULL, read INTEGER NOT NULL, written INTEGER NOT NULL, short INTEGER NOT NULL, long INTEGER NOT NULL,
 output INTEGER NOT NULL, helper INTEGER NOT NULL, PRIMARY KEY(session,message)) WITHOUT ROWID;
"""
TURN, HELPER, USED = 0, 1, 2  # requests.helper: of a turn with its own records, of a helper, and already told to its row
COUNTS = ("fresh", "read", "written", "short", "long", "output")
HELPER_TYPE, REPAIR_TYPE = 7, 8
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
        self.sums, self.detail, self.digests, self.requests, self.dates = {}, {}, {}, {}, {}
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
        if has_table(conn, "dates"):
            self.dates.update((run, json.loads(found)) for run, found in conn.execute("SELECT run,requests FROM dates"))
        if has_table(conn, "requests"):
            for session, *request in conn.execute(f"SELECT session,at,model,{','.join(COUNTS)} FROM requests WHERE helper=? "
                                                  "ORDER BY session,at,message", (TURN,)):
                self.requests.setdefault(session, []).append(request)
        settled = self.meta.get("settled", 0)
        for key, values in entries_of(conn, "daily", 0, MINUTES) + entries_of(conn, "detail", settled * 10000, 10**12):
            self.totals.put(key, values)
        self.sums = {key: values for key, values in entries_of(conn, "sums", 0, settled) if self.totals.counts_at(key[0])}
        held = dict(conn.execute("SELECT day,digest FROM digests"))
        for when in sorted({key[0] for key in self.sums}):
            if when in days or when not in held:
                self.detail[when] = entries_of(conn, "detail", when * 10000, (when + 1) * 10000)
            self.digests[when] = held.get(when) or detail_digest(self.detail[when])


def has_table(conn, name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone())


def keep_dates(conn, placed):
    """Fix the request times of folded runs: {run: JSON value}. A folded run is never divided in another way."""
    conn.executemany("INSERT OR IGNORE INTO dates VALUES(?,?)", ((run, json.dumps(found)) for run, found in placed.items()))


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
            if not has_table(conn, "dates"):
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


def keep_requests(conn, meta, requests, helpers, marks, now):
    """Store logged requests {(session, message): (model, at, *COUNTS)}. A repeated one keeps its largest counts."""
    larger = ",".join(f"{name}=max({name},excluded.{name})" for name in COUNTS)
    more = " OR ".join(f"excluded.{name}>{name}" for name in COUNTS)
    changed = 0
    for (session, message), (model, at, *counts) in requests.items():
        new = conn.execute(f"""INSERT INTO requests VALUES({','.join('?' * 11)}) ON CONFLICT DO UPDATE SET {larger} WHERE {more}""",
                           (session, message, model, at, *counts, HELPER if session in helpers else TURN)).rowcount
        changed += new
        if new and day(at) < meta.get("settled", 0):
            meta["refine"] = 1
    conn.executemany("INSERT OR REPLACE INTO logs VALUES(?,?,?)", ((name, mark, now) for name, mark in marks.items()))
    return changed


def forget_requests(conn, before, floor):
    """Drop requests that no unfinished day can still need. A used one is known as long as its row has minutes."""
    conn.execute("DELETE FROM requests WHERE at<? OR at<? AND helper<>?", (floor, before, USED))
    conn.execute("DELETE FROM logs WHERE read_at<?", (before,))


SHORT, LONG = VALUES.index("cache_write_short"), VALUES.index("cache_write_long")
MISSING = VALUES.index("missing_usage")
DETAILS = (0, 1, 2, 3, SHORT, LONG)


def lacking(rows):
    """Tokens of {band: values} without a prompt size, and cache writes without a lifetime."""
    return sum((sum(values[:4]) if band == 0 else 0) + values[2] - values[SHORT] - values[LONG] for band, values in rows.items())


def by_band(rows):
    found = {}
    for (*key, band), values in rows:
        found.setdefault(tuple(key), {})[band] = values
    return found


def summed(bands, index):
    return sum(values[index] for values in bands.values())


def correct(conn, meta, wrong, right, revision=1):
    """Once per correction, give folded days the usage that resumed sessions really had (usage_correction.py).

    `wrong` and `right` are full readings of the same records, as they were reported and as they are now. Usage in the ledger
    that neither explains stays: a day may have been folded from either, such as a repair whose usage was already found."""
    if meta.get("sessions_corrected", 0) >= revision:
        return
    meta["sessions_corrected"] = revision
    if not wrong:
        return
    meta["searched"] = 0  # logs can complete the corrected turns, also those of folded days

    def folded(totals):
        rows = Totals()
        for (at, *rest), values in totals.rows.items():
            if day_of(at) < meta["settled"]:
                rows.put((at if day_of(at) >= meta.get("pruned", 0) else day_of(at), *rest), values)
        return by_band(rows.rows.items())

    old, new, change = folded(wrong), folded(right), Totals()
    held = by_band(entries_of(conn, "daily", 0, MINUTES) + entries_of(conn, "detail", 0, meta["settled"] * 10000))
    change.ids, change.models = right.ids, right.models
    for key in old.keys() | new.keys():
        before, after, have = old.get(key, {}), new.get(key, {}), held.get(key, {})
        same = all(summed(before, index) == summed(after, index) for index in range(len(VALUES)) if index not in (SHORT, LONG))
        # Only an earlier correction can have left less than was reported and is right.
        if same and not (revision > 1 and any(summed(have, index) < summed(after, index) for index in range(4))):
            continue
        rest = [max(0, summed(have, index) - max(summed(before, index), summed(after, index))) for index in range(len(VALUES))]
        if not any(rest[:4]):
            rest[SHORT] = rest[LONG] = 0
        for band in have.keys() | after.keys() | {0}:
            change.rows[(*key, band)] = [
                (after[band][index] if band in after else 0) + (rest[index] if band == 0 else 0)
                - (have[band][index] if band in have else 0) for index in range(len(VALUES))]
    add(conn, meta, change)


def refine_repairs(conn, meta, totals):
    """Add the usage of folded emergency repairs that was found in a session log later.

    A day's repairs of a project are replaced together, and only by a reading that knows more, so nothing counts twice."""
    end = meta.get("settled", 0) * 10000

    def grouped_rows(entries):
        found = {}
        for key, values in entries:
            if key[3] == REPAIR_TYPE and MINUTES <= key[0] < end:
                found.setdefault((day_of(key[0]), key[1]), {})[key] = values
        return found

    def known(rows):
        return (sum(sum(values[:4]) for values in rows.values()), -sum(values[MISSING] for values in rows.values()),
                -sum(sum(values[:4]) for key, values in rows.items() if key[4] == 0))

    change, held = Totals(), grouped_rows(entries_of(conn, "detail", 0, end))
    change.ids, change.models = totals.ids, totals.models
    for group, new in grouped_rows(totals.rows.items()).items():
        old = held.get(group, {})
        if group[0] >= meta.get("pruned", 0) and known(new) > known(old):
            for key in old.keys() | new.keys():
                change.rows[key] = [a - b for a, b in zip(new.get(key, EMPTY), old.get(key, EMPTY))]
    add(conn, meta, change)


def refine(conn, meta, totals):
    """Give settled minutes the details that a later full reading knows, wherever both hold the same tokens."""
    end, change = meta.get("settled", 0) * 10000, Totals()
    full = by_band((key, values) for key, values in totals.rows.items() if MINUTES <= key[0] < end)
    held = by_band(entries_of(conn, "detail", 0, end)) if full else {}
    for key, new in full.items():
        old = held.get(key, {})
        if lacking(new) < lacking(old) and all(
                sum(values[index] for values in new.values()) == sum(values[index] for values in old.values()) for index in range(4)):
            for band in old.keys() | new.keys():
                row = [0] * len(VALUES)
                for index in DETAILS:
                    row[index] = (new[band][index] if band in new else 0) - (old[band][index] if band in old else 0)
                change.rows[(*key, band)] = row
    add(conn, meta, change)


def lacking_helpers(data_dir):
    """Whether any recorded helper usage of Claude lacks a detail."""
    with writing(data_dir) as (conn, _):
        claude = {key for key, in conn.execute("SELECT id FROM models WHERE provider='anthropic'")}
        return any(key[2] in claude and lacking(rows) for key, rows in by_band(
            entry for entry in entries_of(conn, "detail", 0, 10**12) if entry[0][3] == HELPER_TYPE).items())


def refine_helpers(conn, meta, before):
    """Tell recorded helper minutes the details of their logged requests.

    The ledger keeps no session of a helper. A request belongs to the only row of its model in its minute that can hold it
    and that no report gave any cache lifetime. Otherwise the row stays as it is."""
    waiting = conn.execute(f"SELECT session,message,model,at,{','.join(COUNTS)} FROM requests WHERE helper=? ORDER BY at,message",
                           (HELPER,)).fetchall()
    if not waiting:
        return
    held = by_band(entries for entries in entries_of(conn, "detail", 0, before) if entries[0][3] == HELPER_TYPE)
    held = {key: {band: list(values) for band, values in rows.items()} for key, rows in held.items()
            if lacking(rows) and not any(values[SHORT] + values[LONG] for values in rows.values())}
    names = {}
    for model, provider, name in conn.execute("SELECT id,provider,name FROM models"):
        names.setdefault((provider, undated(name)), set()).add(model)
    change = Totals()

    def tell(key, band, index, amount):
        held[key].setdefault(band, [0] * len(VALUES))[index] += amount
        change.rows.setdefault((*key, band), [0] * len(VALUES))[index] += amount

    def move(key, band, index, amount):
        tell(key, 0, index, -amount)
        tell(key, band, index, amount)

    for session, message, name, at, fresh, read, written, short, long, output in waiting:
        exact = identity("model", *model_key("anthropic", name))[0]
        same = names.get(("anthropic", undated(name)), set())
        models = {exact} & same or (same if len(same) == 1 else set())
        band, found = context_band(fresh + read + written), []
        for when in dict.fromkeys((minute(at), minute(at + 60))):
            for key, rows in held.items():
                if key[0] == when and key[2] in models:
                    sources = [source for source in {0, band} if source in rows and all(
                        have >= need for have, need in zip((rows[source][0], rows[source][1],
                                                            rows[source][2] - rows[source][SHORT] - rows[source][LONG]),
                                                           (fresh, read, written)))]
                    found += [(key, min(sources))] if sources else []
            if found:
                break
        if len(found) != 1 or short + long > written:
            continue
        key, source = found[0]
        tell(key, band if source else 0, SHORT, short)
        tell(key, band if source else 0, LONG, long)
        if source == 0 != band:
            for index, amount in ((0, fresh), (1, read), (2, written), (SHORT, short), (LONG, long)):
                move(key, band, index, amount)
            # The end of an answer was recorded with a later report.
            for following in sorted({key[0], *(minute(at + 60 * late) for late in range(11))}):
                row = held.get((following, *key[1:]), {}).get(0)
                if following >= key[0] and row and (part := min(output, row[3])):
                    move((following, *key[1:]), band, 3, part)
                    output -= part
        conn.execute("UPDATE requests SET helper=? WHERE session=? AND message=?", (USED, session, message))
    add(conn, meta, change)


@contextmanager
def settling(data_dir):
    """One maintenance run at a time, without holding the ledger itself while records are read."""
    root = path_of(data_dir).parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "ledger.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
