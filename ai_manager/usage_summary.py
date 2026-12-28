"""Usage of this installation, reduced from retained application records and its own usage ledger."""

import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path

from . import usage_base as base
from . import usage_correction as correction
from . import usage_ledger as ledger
from . import usage_session as session
from .history import install as install_history
from .usage_base import (
    CONTEXT_EDGES,
    VERSION,
    Totals,
    context_band,
    count,
    day,
    day_key,
    day_of,
    detail_digest,
    epoch,
    identity,
    minute,
    model_key,
    model_name,
    obj,
    shift_day,
    to_row,
    undated,
)

CATEGORIES = {"coding": 2, "visual": 3, "office": 4, "zero-worker": 5, "humanizer": 6}
INSTANCE_KEY = "usage_identity_v2"
REPAIR_COUNTS = ("input_tokens", "cached_input_tokens", "cache_creation_input_tokens", "output_tokens")
RPC_COUNTS = ("inputTokens", "cachedInputTokens", "cacheCreationInputTokens", "outputTokens")
ZERO = (0, 0, 0, 0)
# While reducing a turn, cache writes are kept apart by lifetime: fresh, read, write (unknown, short, long), output.
PARTS = (0, 0, 0, 0, 0, 0)
MEASURE = (0, 1, 2, 2, 2, 3)
READ_SECONDS = 12
SETTLE_DAYS = 1  # full days before a finished record is folded into the ledger
LOG_SLACK = 2
HELPER_SECONDS = 3600  # no helper runs longer, so what it recorded before is no longer replaced by a later report
OVERLAP = 7 * 86400  # longest accepted run, and the reach of a resumed turn
USAGE_KINDS = """('thread/tokenUsage/updated','turn/started','worker.started','chat.started','turn/completed',
 'usage/attemptFinished','usage/incomplete')"""


def legacy_provider(model):
    model = model_name(model)
    if model.startswith("claude-"):
        return "anthropic"
    return "openai" if model else ""


def counts(raw, fields=RPC_COUNTS, fresh=None):
    raw = obj(raw)
    values = [value if type(value := raw.get(name)) is int and value >= 0 else None for name in fields]
    direct = raw.get(fresh)
    direct = direct if type(direct) is int and direct >= 0 else None
    if direct is None and values == [None] * 4:
        return None
    total, read, write, output = (value or 0 for value in values)
    # Cached input and reasoning output are subsets of Codex input/output. Claude reports fresh input separately.
    return (max(0, total - read - write) if direct is None else direct), read, write, output


def plus(left, right):
    return tuple([a + b for a, b in zip(left, right)])


def lower(usage, previous):
    """Whether a snapshot is not a plain continuation of the previous one, such as a replayed older report."""
    models, old = obj(usage.get("modelUsage")), obj(previous.get("modelUsage"))
    if usage.get("noStableMessages") or previous.get("noStableMessages") or not old.keys() <= models.keys():
        return True
    return any(new is None or any(a < b for a, b in zip(new, counts(raw) or ZERO))
               for name, raw in old.items() for new in (counts(models[name]),))


class Turn:
    """An in-memory reduction of reports for one provider turn or Claude process attempt.

    `models` is the current total per model. `spread` keeps where each token was first reported, so an increase
    belongs to the minute of its report and a later correction moves names, not times."""

    def __init__(self):
        self.previous = None
        self.finished = False
        self.models = {}
        self.known = {}  # model -> {context band: PARTS} for requests whose own size and cache lifetime were reported
        self.state = {}  # (*model, band) -> PARTS
        self.spread = {}  # (*model, band) -> {minute: PARTS}
        self.waiting = None

    def observe(self, usage, key, when):
        """update() for a long history: a run's complete snapshots replace each other within one minute."""
        waiting, self.waiting = self.waiting, None
        snapshot = usage.get("runCumulative") and not usage.get("final") and usage.get("modelUsage")
        if waiting and not (snapshot and waiting[1:] == (key, when) and not lower(usage, waiting[0])):
            self.update(*waiting)
        if snapshot:
            self.waiting = usage, key, when
        else:
            self.update(usage, key, when)

    def settle(self):
        if self.waiting:
            self.update(*self.waiting)
            self.waiting = None

    def update(self, usage, key, when):
        if self.finished or usage.get("noStableMessages"):
            return
        last, total = counts(usage.get("last")), counts(usage.get("total"))
        final = bool(usage.get("final"))
        if not final and total is not None and self.previous is not None and any(
                value < old for value, old in zip(total, self.previous)):
            # A replayed older cumulative report must not move the watermark backwards.
            return
        models = {}
        for name, raw in obj(usage.get("modelUsage")).items():
            if (part := counts(raw)) is not None:
                model = model_key(key[0], name)
                models[model] = plus(models.get(model, ZERO), part)
        if details := obj(usage.get("requests")):
            self.known = request_details(key[0], details)
        if models or (final and last is not None):
            self.models = models or self.final_models(key, last)
            self.finished = final
        elif total is not None:
            if usage.get("runCumulative"):
                # A complete snapshot for this Claude process, independent of the resumed conversation.
                self.models = {key: total}
            else:
                if self.previous is None:
                    increment = last
                else:
                    increment = tuple(value - old for value, old in zip(total, self.previous))
                if increment is not None and (any(increment) or not self.models):
                    self.models = {**self.models, key: plus(self.models.get(key, ZERO), increment)}
                    if increment == last:  # exactly one request, so its own prompt size is known
                        bands = self.known.setdefault(key, {})
                        band = context_band(sum(last[:3]))
                        bands[band] = plus(bands.get(band, PARTS), (*last[:3], 0, 0, last[3]))
        elif last is not None and not self.models:
            self.models = {key: last}  # no cumulative counter with which to distinguish repeated reports
        if total is not None:
            self.previous = total
        self.place(self.parts(self.known), when)

    def parts(self, *details):
        details = [aligned(known, self.models) for known in details]
        return {(*model, band): part for model, value in self.models.items()
                for band, part in divide(value, *(known.get(model) for known in details)).items()}

    def lacking(self, provider="anthropic"):
        """Whether the provider's own session log can still tell more about this turn."""
        return any(reported == provider and unknown({band: part}, provider) for (reported, _, band), part in self.state.items())

    def recover(self, requests, provider="anthropic"):
        """Fill in what the reports left unknown from the logged requests of this turn. No token count or time changes."""
        if requests and self.models:
            self.place(self.parts(self.known, request_bands(requests, provider)), 0)

    def final_models(self, key, total):
        if not self.models or self.models.keys() == {key}:
            return {key: total}
        observed = tuple(map(sum, zip(*self.models.values())))
        remainder = tuple(value - old for value, old in zip(total, observed))
        unknown = (key[0], "")
        if any(value < 0 for value in remainder):
            return {unknown: total}
        if not any(remainder):
            return self.models
        return {**self.models, unknown: plus(self.models.get(unknown, ZERO), remainder)}

    def place(self, target, when):
        """Move from the last state to `target`, putting only what is new at `when`.

        What one part loses keeps its minutes in the parts that gain it, first within the same model."""
        removed, gains = {}, []
        for part in sorted(self.state.keys() | target.keys()):
            old, new = self.state.get(part, PARTS), target.get(part, PARTS)
            if old != new:
                for index, (before, after) in enumerate(zip(old, new)):
                    if after < before:
                        self.take(part, index, before - after, removed.setdefault((part[:2], MEASURE[index]), []))
                    elif after > before:
                        gains.append((part, index, after - before))
        if removed:
            gains = self.reuse(gains, lambda part, index: [removed.get((part[:2], MEASURE[index]), [])])
            gains = self.reuse(gains, lambda part, index: [
                pool for (_, measure), pool in removed.items() if measure == MEASURE[index]])
        for part, index, amount in gains:
            self.put(part, index, when, amount)
        self.state = target

    def reuse(self, gains, pools):
        rest = []
        for part, index, amount in gains:
            for pool in pools(part, index):
                while amount and pool:
                    at, available = pool.pop()
                    used = min(amount, available)
                    self.put(part, index, at, used)
                    amount -= used
                    if available > used:
                        pool.append((at, available - used))
            if amount:
                rest.append((part, index, amount))
        return rest

    def put(self, part, index, at, amount):
        self.spread.setdefault(part, {}).setdefault(at, [0] * len(PARTS))[index] += amount

    def take(self, part, index, amount, pool):
        for at, values in sorted(self.spread[part].items(), reverse=True):
            if used := min(amount, values[index]):
                values[index] -= used
                pool.append((at, used))
                amount -= used
            if not amount:
                return

    def date(self, timed):
        """Divide each part over the minutes of this run's own requests, in their proportions.

        `timed` is {time: {model: {band: PARTS}}}. No token count changes, nothing moves before the minute the usage was
        booked to, and what no request explains stays there."""
        if not timed or not self.spread:
            return
        first = min((at for minutes in self.spread.values() for at in minutes), default=0)
        if day_of(first) < base.START_DAY:
            return  # moving it past the start of the statistics would change the totals
        found = [(at, aligned(models, self.models)) for at, models in sorted(timed.items())]
        if len(self.models) == 1 and not any(models.keys() & self.models.keys() for _, models in found):
            # One model under two names: all requests are its requests.
            found = [(at, {next(iter(self.models)): bands}) for at, models in sorted(timed.items()) for bands in models.values()]
        weights = {}  # (*model, band) -> {minute: PARTS}
        for at, models in found:
            when = max(first, minute(at))
            for model, bands in models.items():
                for band, part in bands.items():
                    row = weights.setdefault((*model, band), {})
                    row[when] = plus(row.get(when, PARTS), part)
        for part, held in self.spread.items():
            own = [weights[part]] if part in weights else []
            same = [minutes for other, minutes in weights.items() if other[:2] == part[:2]]
            placed = {}
            for index, amount in enumerate(map(sum, zip(*held.values()))):
                if not amount:
                    continue
                measure = [other for other in range(len(PARTS)) if MEASURE[other] == MEASURE[index]]
                for rows, indexes in ((own, [index]), (same, [index]), (own, measure), (same, measure)):
                    shares = Counter()
                    for minutes in rows:
                        for at, values in minutes.items():
                            shares[at] += sum(values[other] for other in indexes)
                    if any(shares.values()):
                        break
                else:
                    shares = {at: values[index] for at, values in held.items()}
                whole, seen, done = sum(shares.values()), 0, 0
                for at in sorted(shares):
                    seen += shares[at]
                    share, done = amount * seen // whole - done, amount * seen // whole
                    if share:
                        placed.setdefault(at, [0] * len(PARTS))[index] += share
            self.spread[part] = placed

    def add(self, totals, project, category):
        for model in self.models:
            first = None
            for (*key, band), minutes in self.spread.items():
                if tuple(key) != model:
                    continue
                for at, (fresh, read, write, short, long, output) in minutes.items():
                    if any((fresh, read, write, short, long, output)):
                        totals.add(at, project, model, (fresh, read, write + short + long, output),
                                   category=category, band=band, short=short, long=long)
                        if day_of(at) >= base.START_DAY:
                            first = min(first or at, at)
            if first and not all(model):
                totals.add(first, project, model, unattributed=1, category=category)


def request_details(provider, details):
    """Claude's own request reports grouped by prompt size: {model: {band: PARTS}}."""
    known = {}
    for name, bands in details.items():
        found = known.setdefault(model_key(provider, name), {})
        for band, values in obj(bands).items():
            if band in ("0", "1", "2", "3", "4") and type(values) is list and len(values) == len(PARTS):
                found[int(band)] = plus(found.get(int(band), PARTS), map(count, values))
    return known


def request_bands(requests, provider):
    """Logged requests [(model, fresh, read, write, short, long, output)] in the form of request_details()."""
    found = {}
    for name, fresh, read, write, short, long, output in requests:
        if short + long > write:
            short, long = max(0, write - long), max(0, write - short)
        bands = found.setdefault(model_key(provider, name), {})
        band = context_band(fresh + read + write)
        bands[band] = plus(bands.get(band, PARTS), (fresh, read, write - short - long, short, long, output))
    return found


def timed_requests(requests, provider):
    """{time: {model: {band: PARTS}}} of logged requests [(time, model, fresh, read, write, short, long, output)]."""
    found = {}
    for at, *request in requests:
        for model, bands in request_bands([request], provider).items():
            row = found.setdefault(at, {}).setdefault(model, {})
            for band, part in bands.items():
                row[band] = plus(row.get(band, PARTS), part)
    return found


def recorded_minutes(provider, raw):
    """The same from a repair receipt's own `request_minutes`: {time: request details of that minute}."""
    return {int(at): request_details(provider, obj(models)) for at, models in obj(raw).items() if str(at).isdigit()}


def aligned(known, models):
    """`known` under the names of the totals, when a run names one model with its release date in only one of them."""
    if known.keys() <= models.keys():
        return known
    result = {model: known[model] for model in known.keys() & models.keys()}
    for model in known.keys() - models.keys():
        same = [other for other in models if other[0] == model[0] and undated(other[1]) == undated(model[1]) != ""]
        if len(same) == 1:
            bands = result[same[0]] = dict(result.get(same[0], {}))
            for band, part in known[model].items():
                bands[band] = plus(bands.get(band, PARTS), part)
    return result


def split(total, bands):
    """Divide a model's tokens by context band and cache lifetime, using only what was reported or follows from it.

    Each measure is judged by itself. When the requests hold more of it than the total, the total counts only some of
    them: of each part, what the others together cannot replace is certain, and the rest keeps what all parts share."""
    bands = {band: part for band, part in (bands or {}).items() if any(part)}
    small = sum(total[:3]) < CONTEXT_EDGES[0]
    if small and bands:  # every single request fits below the first edge
        bands = {1: tuple(map(sum, zip(*bands.values())))}
    result, left, excess = {}, [], []

    def put(band, index, amount):
        if amount:
            result.setdefault(band, list(PARTS))[index] += amount

    for measure, amount in enumerate(total):
        cells = {(band, index): part[index] for band, part in bands.items() for index in range(len(PARTS))
                 if MEASURE[index] == measure and part[index]}
        over = max(0, sum(cells.values()) - amount)
        for cell, value in cells.items():
            put(*cell, max(0, value - over))
            amount -= max(0, value - over)
        if over:
            places, kinds = {band for band, _ in cells}, {index for _, index in cells}
            put(places.pop() if len(places) == 1 else 0, kinds.pop() if len(kinds) == 1 else MEASURE.index(measure), amount)
        left.append(0 if over else amount)
        excess.append(over)
    prompt = sum(left[:3])
    # Prompts that no request explains belong to further requests, none of them larger than all of them together.
    further = 1 if small or 0 < prompt < CONTEXT_EDGES[0] and not any(excess[:3]) else 0
    possible = bands.keys() | ({further} if prompt or not bands else set())
    late = min(possible) if len(possible) == 1 else 0  # output is reported last, so it can belong to any of them
    for measure, amount in enumerate(left):
        put(late if measure == 3 else further, MEASURE.index(measure), amount)
    return {band: tuple(part) for band, part in result.items()}


def unknown(bands, provider="anthropic"):
    """How many tokens lack their prompt size, plus how many cache writes lack a lifetime that only Claude reports."""
    return sum((sum(part) if band == 0 else 0) + (part[2] if provider == "anthropic" else 0) for band, part in bands.items())


def divide(total, *details):
    """The split by whichever details leave the least unknown, the first of them when equal."""
    return min((split(total, bands) for bands in details), key=unknown)


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".usage-", delete=False, mode="w") as stream:
        draft = Path(stream.name)
        try:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(draft, path)
        finally:
            draft.unlink(missing_ok=True)


def initialize_identity(conn, data_dir):
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (INSTANCE_KEY,)).fetchone():
        return
    try:
        meta = ledger.Snapshot(data_dir).meta
    except (OSError, ValueError, RecursionError):
        # A damaged usage file must not make the application database unavailable.
        return
    # Pre-upgrade copies of a database with execution history share the same origin.
    oldest = conn.execute("SELECT id FROM executions ORDER BY rowid LIMIT 1").fetchone()
    origin = oldest[0] if oldest else uuid.uuid4().hex
    instance = meta.get("installation") or uuid.uuid4().hex
    conn.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (INSTANCE_KEY, json.dumps([instance, origin])))


class Timing:
    """Pair runtime boundaries within one execution, then deduplicate replayed native turns."""

    def __init__(self):
        self.start = {}
        self.finish = {}
        self.final = {}

    def observe(self, eid, scope, kind, attempt, at):
        if kind in ("worker.started", "chat.started", "turn/started"):
            self.start.setdefault((*scope, eid), {}).setdefault((attempt, kind), at)
        elif kind == "usage/attemptFinished" and attempt:
            self.finish.setdefault((*scope, eid, attempt), at)
        elif kind == "turn/completed":
            self.final.setdefault((*scope, eid), at)

    def add(self, totals, executions, categories):
        attempts = {}
        for (*scope, eid), starts in self.start.items():
            key = (*scope, eid)
            native = {number: at for (number, kind), at in starts.items() if kind == "turn/started"}
            if not native:
                native = {0: next(iter(starts.values()))}
            for number, at in native.items():
                end = self.finish.get((*key, number))
                if end is None and number == max(native):
                    end = self.final.get(key)
                value = elapsed_ms(at, end)
                previous = attempts.get((*scope, number))
                if previous is None or (previous[-1] is None and value is not None):
                    attempts[(*scope, number)] = (eid, at, value)
        numbered = {key[:2] for key in attempts if key[-1]}
        for scope in numbered:
            attempts.pop((*scope, 0), None)
        seen = {key[:2] for key in attempts}
        for (*scope, eid), at in self.final.items():
            scope = tuple(scope)
            if scope not in seen:
                attempts[(*scope, 0)] = (eid, at, None)
                seen.add(scope)
        for eid, row in executions.items():
            scope = execution_scope(eid, row)
            if row["turn_id"] and scope not in seen:
                attempts[(*scope, 0)] = (eid, row["started_at"], None)
                seen.add(scope)
        for eid, at, value in attempts.values():
            add_elapsed(totals, executions[eid]["project_id"], categories[eid], at, value)


def elapsed_ms(start, finish):
    if type(start) in (float, int) and type(finish) in (float, int):
        delta = finish - start
        if start > 0 and 0 < delta <= OVERLAP:
            return round(delta * 1000)
    return None


def add_elapsed(totals, project, category, start, value):
    """Divide a run over the minutes it covers. An unknown duration is one gap at its start."""
    if value is None:
        totals.add(minute(start), project, category=category, gap=1)
        return
    at, stop = round(start * 1000), round(start * 1000) + value
    while at < stop:
        # Tbilisi is a whole number of minutes from UTC, so epoch minutes are local minutes.
        end = min(stop, (at // 60000 + 1) * 60000)
        totals.add(minute(at / 1000), project, category=category, elapsed=end - at)
        at = end


def execution_scope(eid, row):
    return row["thread_id"] or eid, row["turn_id"] or eid


def batches(values, size=500):
    values = sorted(values)
    for index in range(0, len(values), size):
        part = values[index:index + size]
        yield ",".join("?" * len(part)), part


class Window:
    """The records that can still contribute at or after the ledger's settled boundary.

    `seq` is an event before which nothing was created after `since`. Rows of an execution, resumed turn or task that is
    touched after it are read in full, so an increase, replay or repeated completion is judged like in a full read."""

    def __init__(self, conn, meta):
        self.conn = conn
        self.day = meta.get("settled", base.START_DAY)
        self.since = epoch(self.day)
        self.seq = meta.get("settled_seq") or self.first_seq(self.since)

    def first_seq(self, since, seq=0):
        row = self.conn.execute("SELECT seq FROM events WHERE seq>=? AND created_at>=? ORDER BY seq LIMIT 1",
                                (seq, since)).fetchone()
        if row:
            return row[0]
        last = self.conn.execute("SELECT MAX(seq) FROM events").fetchone()[0]
        return (last or 0) + 1

    def usage(self):
        """(executions, usage events) in event order."""
        columns = "id,thread_id,turn_id,project_id,model,usage,started_at,finished_at,task_id,agent_id"
        select = f"SELECT seq,execution_id,kind,payload,created_at,project_id FROM events WHERE kind IN {USAGE_KINDS}"
        events = self.conn.execute(f"{select} AND execution_id IS NOT NULL AND seq>=? ORDER BY seq", (self.seq,)).fetchall()
        touched = {row["execution_id"] for row in events}
        near = {row["id"]: row for row in self.conn.execute(
            f"SELECT {columns} FROM executions WHERE started_at>=?", (self.since - OVERLAP,))}
        for marks, ids in batches(touched - near.keys()):
            near.update((row["id"], row) for row in self.conn.execute(
                f"SELECT {columns} FROM executions WHERE id IN ({marks})", ids))
        threads = {near[eid]["thread_id"] for eid in touched if eid in near} - {None}
        related = touched | {eid for eid, row in near.items() if row["thread_id"] in threads}
        older = []
        for marks, ids in batches(related):
            older += self.conn.execute(f"{select} AND execution_id IN ({marks}) AND seq<?", (*ids, self.seq))
        executions = {eid: row for eid, row in near.items() if eid in related or row["started_at"] >= self.since}
        return executions, sorted(older, key=lambda row: row["seq"]) + events

    def tasks(self):
        """(tasks, completion and repair events, completed executions) for every task touched since the boundary."""
        kinds = "kind IN ('worker.finished','task.round')"
        columns = "SELECT id,project_id,state,rounds,updated_at,harness FROM tasks"
        tasks = {row["id"]: row for row in self.conn.execute(f"{columns} WHERE updated_at>=?", (self.since,))}
        touched = {row[0] for row in self.conn.execute(
            f"SELECT DISTINCT task_id FROM events WHERE {kinds} AND task_id IS NOT NULL AND seq>=?", (self.seq,))}
        touched |= {row[0] for row in self.conn.execute(
            "SELECT DISTINCT task_id FROM executions WHERE task_id IS NOT NULL AND finished_at>=?", (self.since,))}
        for marks, ids in batches(touched - tasks.keys()):
            tasks.update((row["id"], row) for row in self.conn.execute(f"{columns} WHERE id IN ({marks})", ids))
        events, completed = [], []
        for marks, ids in batches(touched | tasks.keys()):
            events += self.conn.execute(f"""SELECT seq,kind,task_id,project_id,created_at,payload FROM events
                WHERE {kinds} AND task_id IN ({marks})""", ids)
            completed += self.conn.execute(f"""SELECT task_id,project_id,finished_at,id FROM executions
                WHERE status='completed' AND finished_at IS NOT NULL AND task_id IN ({marks})""", ids)
        return (tasks, sorted(events, key=lambda row: row["seq"]),
                sorted(completed, key=lambda row: (row["finished_at"], row["id"])))

    def categories(self, tasks):
        """The pinned worker type of each task."""
        found = {}
        for marks, ids in batches(tasks):
            found.update((row["id"], task_category(row["harness"])) for row in self.conn.execute(
                f"SELECT id,harness FROM tasks WHERE id IN ({marks})", ids))
        for marks, ids in batches(task for task in tasks if not found.get(task)):
            for task, payload in self.conn.execute(f"""SELECT task_id,payload FROM events
                    WHERE kind='task.harness' AND task_id IN ({marks}) ORDER BY seq""", ids):
                found[task] = found.get(task) or task_category(payload)
        return found


class Logged:
    """The requests recovered from session logs (usage_recovery.py), and the sessions that could still use some.

    It also keeps which request times divide a run's usage, so that a folded day is never divided in another way."""

    def __init__(self, requests=None, dates=None, meta=None):
        self.requests = requests or {}  # session -> [(time, model, fresh, read, write, short, long, output)]
        meta = meta or {}
        self.settled = meta.get("settled", 0)
        self.dated_from = meta.get("dated_from", self.settled)  # days folded by an earlier version keep their minutes
        self.dates, self.placed = dates or {}, {}
        self.lacking = set()

    def open(self, when):
        """Whether the day of this minute can still be divided anew."""
        return day_of(when) >= max(self.dated_from, self.settled)

    def dated(self, run, when, find):
        """The times that divide the usage of a run booked to the minute `when`, empty to leave it there.

        `find` gives them while that day is open; a folded day keeps those it was folded with."""
        if not self.open(when):
            stored = self.dates.get(run, []) if day_of(when) >= self.dated_from else []
            found = {}
            for at, provider, name, band, *part in stored:
                found.setdefault(at, {}).setdefault((provider, name), {})[band] = tuple(part)
            return found
        if found := find():
            self.placed[run] = day_of(when), [[at, *model, band, *part] for at, models in found.items()
                                              for model, bands in models.items() for band, part in bands.items()]
        return found

    def of_run(self, session, begin, following):
        """The requests from one run's launch until the next one's, so that none belongs to two runs."""
        return [list(request) for request in self.requests.get(session, ())
                if int(begin) <= request[0] < (int(following) if following and following != float("inf") else 10**12)]

    def want(self, session):
        if isinstance(session, str):
            self.lacking.add(session)

    def during(self, session, begin=0, end=float("inf")):
        # A request is logged and reported at about the same moment.
        return [request for request in self.requests.get(session, ()) if begin - LOG_SLACK <= request[0] <= end + LOG_SLACK]

    def between(self, session, begin=0, end=float("inf")):
        return [request for _, *request in self.during(session, begin, end)]

    def complete(self, meter, session, begin=0, end=float("inf")):
        if isinstance(session, str) and meter.lacking():
            meter.recover(self.between(session, begin, end))
            if meter.lacking():
                self.want(session)


class Spans:
    """When each provider attempt of a thread ran, so that a logged request finds its own turn."""

    def __init__(self):
        self.seen, self.starts, self.ends = {}, {}, {}

    def observe(self, scope, attempt, kind, at, execution):
        slot = (*scope, attempt)
        self.seen.setdefault(slot, (at, execution))
        if kind == "turn/started":
            self.starts.setdefault(slot, at)
        elif kind in ("usage/attemptFinished", "turn/completed"):
            self.ends[slot] = at

    def bounds(self):
        """{slot: (begin, end)}. A thread runs one attempt at a time."""
        found, previous = {}, {}
        for slot, (first, execution) in sorted(self.seen.items(), key=lambda item: item[1][0]):
            before = previous.get(slot[0])
            begin = self.starts.get(slot)
            if begin is None:
                begin = min(first, max(execution["started_at"] if execution else first, found[before][1] if before else 0))
            if before:
                found[before] = found[before][0], min(found[before][1], begin)
            # Older reports have no end of their own attempt, only of the whole turn.
            end = self.ends.get(slot) or self.ends.get((*slot[:2], 0)) or (execution and execution["finished_at"])
            found[slot] = begin, end or float("inf")
            previous[slot[0]] = slot
        return found


def usage_history(window, totals, logged, reported=False):
    executions, events = window.usage()
    task_categories = window.categories({row["task_id"] for row in executions.values()} - {None})
    categories = {eid: 1 if row["agent_id"] == "manager" else task_categories.get(row["task_id"], 0)
                  for eid, row in executions.items()}
    meters, reporters = {}, {}
    expected, expected_attempts, stopped, reports = {}, {}, {}, {}
    timing, spans = Timing(), Spans()
    for _, eid, kind, payload, at, project in events:
        execution = executions.get(eid)
        event = obj(payload)
        thread_id = event.get("threadId") or event.get("thread_id") or (execution and execution["thread_id"])
        turn_id = event.get("turnId") or event.get("turn_id") or obj(event.get("turn")).get("id")
        turn_id = turn_id or (execution and execution["turn_id"])
        scope = (thread_id if isinstance(thread_id, str) else eid, turn_id if isinstance(turn_id, str) else eid)
        category = categories.get(eid, 0)
        if execution:
            project = execution["project_id"]
        if kind == "usage/incomplete":
            if execution:
                begin = event.get("started")
                stopped[scope] = eid, begin if type(begin) in (int, float) else at
            continue
        if kind != "thread/tokenUsage/updated":
            attempt = count(event.get("usageAttempt"))
            if kind in ("turn/started", "usage/attemptFinished", "turn/completed"):
                spans.observe(scope, attempt, kind, at, execution)
            if execution and turn_id and (kind != "chat.started" or event.get("turn_id")):
                timing.observe(eid, scope, kind, attempt, at)
            if kind not in ("usage/attemptFinished", "chat.started"):
                if attempt:
                    expected_attempts.setdefault((*scope, attempt), (minute(at), project, category))
                else:
                    expected.setdefault(scope, (minute(at), project, category))
            continue
        usage = obj(event.get("tokenUsage"))
        usage = correction.as_reported(usage) if reported else usage
        model = usage.get("accountingModel") or (execution and execution["model"])
        key = model_key(usage.get("accountingProvider") or legacy_provider(model), model)
        slot = (*scope, count(usage.get("usageAttempt")))
        meter, project, category = meters.setdefault(slot, (Turn(), project, category))
        meter.observe(usage, key, minute(at))
        reports[scope] = at
        spans.observe(scope, slot[2], kind, at, execution)
        reporters.setdefault(slot, set()).add(eid)
    observed, seen, measured_attempts = set(), set(), set()
    bounds = spans.bounds()
    for slot, (meter, project, category) in meters.items():
        meter.settle()
        logged.complete(meter, slot[0], *bounds[slot])
        if meter.models:
            meter.add(totals, project, category)
            observed |= reporters[slot]
            seen.add(slot[:2])
            measured_attempts.add(slot)
    for eid, row in executions.items():
        scope = execution_scope(eid, row)
        if eid in observed or scope in seen:
            continue
        usage = obj(row["usage"])
        key = model_key(usage.get("accountingProvider") or legacy_provider(row["model"]),
                        usage.get("accountingModel") or row["model"])
        category = categories[eid]
        if stored_usage(totals, row["project_id"], key, usage, minute(row["started_at"]), category,
                        stored_details(logged, eid, row, key[0])):
            seen.add(scope)
            measured_attempts.add((*scope, count(usage.get("usageAttempt"))))
        elif row["turn_id"]:
            expected.setdefault(scope, (minute(row["started_at"]), row["project_id"], category))
    for scope in stopped_turns(totals, logged, stopped, executions, categories, meters, bounds, reports):
        seen.add(scope)
        measured_attempts.update(slot for slot in expected_attempts if slot[:2] == scope)
    for slot, (when, project, category) in expected_attempts.items():
        if slot not in measured_attempts:
            totals.add(when, project, missing=1, category=category)
        seen.add(slot[:2])
    for scope, (when, project, category) in expected.items():
        if scope not in seen:
            totals.add(when, project, missing=1, category=category)
    timing.add(totals, executions, categories)


def stored_details(logged, eid, row, provider):
    """Complete usage that only its execution holds, and divide it over the times of its requests."""
    def complete(meter):
        thread, begin, end = row["thread_id"], row["started_at"], row["finished_at"] or float("inf")
        logged.complete(meter, thread, begin, end)
        when = minute(begin)
        timed = logged.dated(f"execution:{eid}", when, lambda: timed_requests(logged.during(thread, begin, end), provider))
        if not timed and logged.open(when) and (end == float("inf") or minute(end) != when):
            logged.want(thread)
        meter.date(timed)
    return complete


def stopped_turns(totals, logged, stopped, executions, categories, meters, bounds, reports):
    """Turns ended because their usage could not be saved (chat.py) take what their session log holds beyond the reports.

    Both count the same requests, so the larger of the two is the turn's usage, however often this is read. Returns the
    turns whose log was found."""
    begins = {}  # session -> [(begin, turn)]
    for slot, (begin, _) in bounds.items():
        begins.setdefault(slot[0], []).append((begin, slot[:2]))
    for scope, (_, since) in stopped.items():
        begins.setdefault(scope[0], []).append((since, scope))
    found = []
    for scope, (eid, since) in stopped.items():
        row, thread = executions[eid], scope[0]
        begin = min(at for at, other in begins[thread] if other == scope)
        following = min((at for at, other in begins[thread] if other != scope and at > begin), default=float("inf"))
        logged.want(thread)
        requests = logged.of_run(thread, begin, following)
        recorded = {}
        for slot, (meter, _, _) in meters.items():
            if slot[:2] == scope:
                for model, value in meter.models.items():
                    recorded[model] = plus(recorded.get(model, ZERO), value)
        project, category = row["project_id"], categories[eid]
        if not requests:
            if recorded:  # what was saved is counted, and the rest is a gap until a log tells it
                totals.add(minute(since), project, missing=1, category=category)
            continue
        found.append(scope)
        provider = legacy_provider(row["model"])
        in_log = session.request_totals(request_bands([request[1:] for request in requests], provider))
        # Never more than the log holds beyond the reports over all models, also when one is named in two ways.
        room = [max(0, a - b) for a, b in zip(session.size(in_log), session.size(recorded))]
        rest = {}
        for model, value in sorted(in_log.items()):
            same = [other for other in recorded if other[0] == model[0] and undated(other[1]) == undated(model[1])]
            name = model if model in recorded or len(same) != 1 else same[0]
            part = [min(left, max(0, a - b)) for left, a, b in zip(room, value, recorded.get(name, ZERO))]
            room = [left - used for left, used in zip(room, part)]
            if any(part):
                rest[name] = plus(rest.get(name, ZERO), part)
        if not rest:
            continue
        # The missing requests are mostly the ones after the last saved report.
        late = [request for request in requests if request[0] > reports.get(scope, 0)] or requests
        meter = Turn()
        meter.models = rest
        meter.known = request_bands([request[1:] for request in late], provider)
        when = minute(begin)
        meter.place(meter.parts(meter.known), when)
        meter.date(logged.dated(f"stopped:{eid}", when, lambda: timed_requests(late, provider)))
        meter.add(totals, project, category)
    return found


def task_category(choice):
    harness = model_name(obj(choice).get("id"))
    return CATEGORIES.get(harness, 9 if harness else 0)


def job_history(window, totals):
    tasks, events, executions = window.tasks()
    categories = window.categories(tasks.keys() | {row["task_id"] for row in events})
    completed, rounds, latest = {}, Counter(), {}
    for _, kind, task_id, project, at, payload in events:
        event = obj(payload)
        latest[task_id] = max(at, latest.get(task_id, 0))
        if kind == "worker.finished" and event.get("status") == "done":
            completed.setdefault(task_id, (at, project))
        if kind == "task.round":
            reached = count(event.get("rounds"))
            if reached > rounds[task_id]:
                totals.add(minute(at), project, repairs=reached - rounds[task_id], category=categories.get(task_id, 0))
                rounds[task_id] = reached
    for task_id, project, at, _ in executions:
        latest[task_id] = max(at, latest.get(task_id, 0))
        if task_id not in completed or at < completed[task_id][0]:
            completed[task_id] = at, project
    for task_id, (at, project) in completed.items():
        totals.add(minute(at), project, completed=1, category=categories.get(task_id, 0))
    for task in tasks.values():
        finished = task["state"] == "done" and task["id"] not in completed
        repairs = max(0, task["rounds"] - rounds[task["id"]])
        if finished or repairs:
            # updated_at moves with later edits. A retained record of the task is a fixed time for the same facts.
            totals.add(minute(latest.get(task["id"], task["updated_at"])), task["project_id"], completed=int(finished),
                       repairs=repairs, category=categories.get(task["id"], 0))


def stored_usage(totals, project, key, usage, when, category, complete):
    meter = Turn()
    meter.update({**usage, "last": usage.get("turn") or usage.get("last"), "final": True}, key, when)
    if not meter.models:
        return False
    complete(meter)
    meter.add(totals, project, category)
    return True


def reviews(conn, totals, logged):
    for project, content in conn.execute("SELECT project_id,content FROM memory WHERE name LIKE 'review:%'"):
        review = obj(content)
        usage = obj(review.get("usage"))
        when = minute(review.get("created_at"))
        key = model_key(usage.get("accountingProvider"), usage.get("accountingModel"))
        if not stored_usage(totals, project, key, usage, when, 7,
                            lambda meter: logged.complete(meter, review.get("thread_id"))) and review.get("turn_id"):
            totals.add(when, project, missing=1, category=7)


def receipts(data_dir):
    for path in sorted((Path(data_dir) / "repair" / "requests").glob("*.json")):
        try:
            receipt = obj(path.read_text()) if not path.is_symlink() else {}
        except (OSError, UnicodeError):
            continue
        if receipt.get("id") == path.stem:
            yield receipt


def repair_attempts(receipt, logged=None, *, reported=False):
    """[(number, attempt, usage of only this attempt {model: [fresh, read, write, output]} or None, its logged requests)].

    An attempt that resumes a session reports the whole session by model, except where `usage_source` names its own messages
    or the session's log. An attempt without usage takes its requests from that log. With `reported`, all as reported."""
    attempts = {}
    for attempt in map(obj, found if isinstance(found := receipt.get("execution_attempts"), list) else ()):
        if index := count(attempt.get("attempt")):
            attempts.setdefault(index, attempt)
    result, last, following = [], None, None
    limits = {}
    for index, attempt in reversed(attempts.items()):
        begin = attempt.get("launched_at") or attempt.get("started_at")
        limits[index] = begin if type(begin) in (int, float) else 0, following
        following = limits[index][0] or following
    for index, attempt in attempts.items():
        name = attempt.get("session") or receipt.get("session")
        provider, _ = model_key(attempt.get("provider") or receipt.get("provider"), "")
        if (provider, name) != last:
            last, totals, stopped, spent = (provider, name), [], {}, (0, 0, 0, 0)
        requests = logged.of_run(name, *limits[index]) if logged else []
        logs = session.request_totals(request_bands([] if reported else [request[1:] for request in requests], provider))
        total = {model: list(value) for model, raw in (obj(attempt.get("model_usage")) or {"": attempt.get("usage")}).items()
                 if (value := counts(raw, REPAIR_COUNTS, "uncached_input_tokens"))}
        if not total:
            usage = {model: value for (_, model), value in logs.items()} or None
            stopped = correction.plus(stopped, usage or {})
        elif reported or attempt.get("usage_source") in ("session_log", "observed_messages") or (
                provider == "anthropic" and not obj(attempt.get("model_usage"))):
            usage, stopped = total, correction.plus(stopped, total)
        elif provider == "openai":  # its counter goes on through every earlier attempt, also one that was stopped
            rest = session.since({"": session.size(total)}, {"": spent})
            usage = total if rest is None else {next(iter(total)): rest.get("", [0, 0, 0, 0])}
        else:
            own = session.request_totals(obj(attempt.get("requests"))) or {model: value for (_, model), value in logs.items()}
            usage, stopped = correction.run_share(total, own, totals, stopped) or own, {}
            totals.append(total)
        spent = plus(spent, session.size(usage or {}))
        result.append((index, attempt, usage, requests))
    return result


def emergency(data_dir, totals, conversations, logged, reported=False):
    """Emergency repair receipts. A receipt or attempt without a usable time is undated, so it is left out."""
    for receipt in receipts(data_dir):
        conversation = receipt.get("conversation_id")
        project = conversations.get(conversation) if isinstance(conversation, str) else None
        seen = set()
        for index, attempt, usage, requests in repair_attempts(receipt, logged, reported=reported):
            seen.add(index)
            when = minute(attempt.get("started_at"))
            totals.add(when, project, repairs=1, category=8)
            launched = attempt.get("launched_at")
            value = elapsed_ms(launched, attempt.get("finished_at"))
            add_elapsed(totals, project, 8, attempt.get("started_at") if value is None else launched, value)
            provider = attempt.get("provider") or receipt.get("provider")
            key = model_key(provider, attempt.get("reported_model") or attempt.get("model") or receipt.get("model"))
            meter = Turn()
            meter.known = request_details(key[0], obj(attempt.get("requests")))
            for name, value in (usage or {}).items():
                model = model_key(provider, name) if name else key
                meter.models[model] = plus(meter.models.get(model, ZERO), value)
            meter.place(meter.parts(meter.known), when)
            if meter.lacking(key[0]) and requests and not reported:
                meter.recover([request[1:] for request in requests], key[0])
            name = attempt.get("session") or receipt.get("session")
            if usage is None or meter.lacking(key[0]):
                logged.want(name)
            if usage:
                end = attempt.get("finished_at")
                end = end if type(end) in (int, float) else None
                timed = logged.dated(f"repair:{receipt['id']}:{index}", when, lambda: recorded_minutes(
                    key[0], attempt.get("request_minutes")) or timed_requests(
                    [request for request in requests if end is None or request[0] <= end + LOG_SLACK], key[0]))
                if not timed and logged.open(when) and (end is None or minute(end) != when):
                    logged.want(name)  # its log can tell when in the run the tokens were used
                meter.date(timed)
            meter.add(totals, project, 8)
            if usage is None:
                totals.add(when, project, key, missing=1, category=8)
        last_attempt = count(receipt.get("attempts"))
        if last_attempt > len(seen) and last_attempt not in seen:
            totals.add(minute(receipt.get("started_at")), project, repairs=1, missing=1, gap=1, category=8)
        if receipt.get("status") == "succeeded":
            totals.add(minute(receipt.get("completed_at") or receipt.get("updated_at")), project, completed=1, category=8)


def date_key(value, default):
    if value is None:
        return default
    if not re.fullmatch(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Usage dates must be YYYY-MM-DD")
    return day_key(date.fromisoformat(value))


def history_tail(conn, origin, seq):
    if not seq:
        return 0
    event = conn.execute("SELECT kind,task_id,execution_id,created_at FROM events WHERE seq=?", (seq,)).fetchone()
    return identity("history-tail", origin, seq, *event)[0] if event else 0


def opened(data_dir, seconds=None):
    database = (Path(data_dir) / "manager.sqlite3").resolve().as_uri()
    conn = sqlite3.connect(database + "?mode=ro", uri=True)
    stop = time.monotonic() + (seconds or READ_SECONDS)
    conn.set_progress_handler(lambda: int(time.monotonic() > stop), 10000)
    install_history(conn)
    return conn


def recent(conn, data_dir, meta, logged, reported=False):
    """Usage at or after the ledger's settled boundary, reduced from the retained records. With `reported`, as it was before
    resumed sessions were corrected."""
    totals, window = Totals(meta.get("settled", 0)), Window(conn, meta)
    usage_history(window, totals, logged, reported)
    job_history(window, totals)
    reviews(conn, totals, logged)
    emergency(data_dir, totals, dict(conn.execute(
        "SELECT id,project_id FROM conversations WHERE project_id IS NOT NULL")), logged, reported)
    return totals, window


class Capture:
    """Everything this installation knows about its usage, from one read of the ledger and one of the database."""

    def __init__(self, data_dir, checkpoint=0, days=()):
        self.ledger = ledger.Snapshot(data_dir, days)
        meta, totals = self.ledger.meta, self.ledger.totals
        self.totals = totals
        with closing(opened(data_dir)) as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT value FROM settings WHERE key=?", (INSTANCE_KEY,)).fetchone()
            if not row:
                raise ValueError("Start the upgraded installation before exporting usage")
            instance, origin = json.loads(row[0])
            watermark = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
            watermark = watermark[0] if watermark else 0
            self.source = {
                "instance_id": totals.identify("machine", instance),  # keep the v1 numeric alias
                "lineage": totals.identify("database-lineage", origin),
                "counter_lineage": totals.identify("counter-lineage", meta["installation"]) if "installation" in meta else 0,
                "event_watermark": watermark, "event_tail": history_tail(conn, origin, watermark),
                "checkpoint": checkpoint, "checkpoint_tail": history_tail(conn, origin, checkpoint),
                "counter_revision": meta.get("revision", 0)}
            totals.merge(recent(conn, data_dir, meta, Logged(self.ledger.requests, self.ledger.dates, meta))[0])
        self.settled = meta.get("settled", 0)
        self.detail = {**self.ledger.detail, **totals.detail()}  # days asked for, and all since the settled day

    def daily(self, first=0, last=99991231):
        result = self.totals.daily(first, last)
        for key, values in self.ledger.sums.items():
            if first <= key[0] <= last:
                result[key] = [a + b for a, b in zip(result.get(key, base.EMPTY), values)]
        return {key: result[key] for key in sorted(result) if any(result[key])}

    def digests(self, floor):
        found = {**self.ledger.digests, **{when: detail_digest(entries) for when, entries in self.detail.items()
                                           if when >= self.settled}}
        return {when: digest for when, digest in sorted(found.items()) if when >= floor}

    def witnesses(self, keys):
        source = {self.source[name] for name in ("instance_id", "lineage", "counter_lineage")}
        ids = self.totals.ids
        return [[key, *(int(ids[key][i:i + 8], 16) for i in range(0, 64, 8))]
                for key in sorted((source | {part for key in keys for part in key[1:3]}) - {0})]


def daily_summary(data_dir, *, start=None, end=None, checkpoint=0):
    """This installation's numeric daily totals. ISO date bounds are inclusive."""
    first, last = date_key(start, 0), date_key(end, 99991231)
    if first > last:
        raise ValueError("Usage start is after end")
    capture = Capture(data_dir, checkpoint)
    daily = capture.daily(first, last)
    return {"version": VERSION, **capture.source, "rows": [to_row(key, values) for key, values in daily.items()],
            "ids": capture.witnesses(daily)}


def local_model_catalog(data_dir):
    """Resolve observed model IDs to (provider, model) on the installation that observed them."""
    return dict(sorted(Capture(data_dir).totals.models.items()))


def maintain(data_dir, now=None):
    """Bound later reads: fold settled days into the ledger and drop minutes that left the detail window.

    A day settles once two more full days have passed and nothing that started on it is still running."""
    now = time.time() if now is None else now
    with ledger.settling(data_dir):
        with ledger.writing(data_dir) as (conn, meta):  # also imports and removes an earlier version's counter file
            ledger.prune(conn, meta, now)
            meta.setdefault("dated_from", meta.get("settled", base.START_DAY))
        with closing(opened(data_dir, 90)) as conn:
            conn.execute("BEGIN")
            snapshot = ledger.Snapshot(data_dir)
            logged = Logged(snapshot.requests, snapshot.dates, snapshot.meta)
            goal = shift_day(day(now), -SETTLE_DAYS)
            for (started,) in conn.execute("SELECT started_at FROM executions WHERE finished_at IS NULL AND started_at>=?",
                                           (now - OVERLAP - 86400,)):
                goal = min(goal, day(started))
            settled = meta.get("settled", base.START_DAY)
            wrong = right = None
            revision = correction.revision(conn)
            if (correct := revision > meta.get("sessions_corrected", 0)) and settled > base.START_DAY:
                wrong, right = (recent(conn, data_dir, {}, logged, reported)[0] for reported in (True, False))
            totals, window = Totals(), Window(conn, meta)
            if goal > settled:
                totals, window = recent(conn, data_dir, meta, logged)
            goal = max(goal, settled)
            seq = window.first_seq(epoch(goal), window.seq)
            full = right or (recent(conn, data_dir, {}, logged)[0] if meta.get("refine") else Totals())
        if correct:
            with ledger.writing(data_dir) as (conn, meta):
                ledger.correct(conn, meta, wrong, right, revision)
        settle_days(data_dir, meta.get("settled"), settled, goal, totals, seq, logged.placed)
        with ledger.writing(data_dir) as (conn, meta):
            ledger.refine(conn, meta, full)  # requests recovered, or turns corrected, after their day was folded
            ledger.refine_repairs(conn, meta, full)
            ledger.refine_helpers(conn, meta, minute(now - HELPER_SECONDS))
            meta["refine"] = 0
            ledger.forget_requests(conn, epoch(meta.get("settled", base.START_DAY)) - OVERLAP,
                                   epoch(base.detail_floor(now)))
        ledger.note_digests(data_dir)


def settle_days(data_dir, expected, settled, goal, totals, seq, placed):
    """Move finished days into the ledger, each in its own short transaction, so helpers never wait long."""
    days = {}
    for key, values in totals.rows.items():
        days.setdefault(day_of(key[0]), {})[key] = values
    while True:
        part = Totals()
        part.ids, part.models = totals.ids, totals.models
        part.rows = days.get(settled, {}) if settled < goal else {}
        following = shift_day(settled, 1) if settled < goal else settled
        with ledger.writing(data_dir) as (conn, meta):
            if meta.get("settled") != expected:
                return  # another run was faster
            ledger.add(conn, meta, part)
            if settled < goal:
                ledger.keep_dates(conn, {run: found for run, (when, found) in placed.items() if when == settled})
            meta["settled"] = expected = following
            if following == goal:
                meta["settled_seq"] = seq
                return
            meta.setdefault("settled_seq", 1)
        settled = following
