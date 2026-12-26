"""Daily usage from retained application records and the small helper counter file."""

import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .history import install as install_history

VERSION = 1
ZONE = ZoneInfo("Asia/Tbilisi")
TOKEN_COLUMNS = ("fresh_input", "cache_read", "cache_write", "output")
COLUMNS = ("day", "project_id", "model_id", *TOKEN_COLUMNS, "completed_jobs", "repair_attempts",
           "missing_usage", "unattributed_models")
RPC_COUNTS = ("inputTokens", "cachedInputTokens", "cacheCreationInputTokens", "outputTokens")
ZERO = (0, 0, 0, 0)
log = logging.getLogger(__name__)


def day(timestamp):
    if type(timestamp) in (int, float):
        try:
            local = datetime.fromtimestamp(timestamp, ZONE)
            return 10000 * local.year + 100 * local.month + local.day
        except (ValueError, OSError, OverflowError):
            pass
    return 0


def obj(value):
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (ValueError, UnicodeError):
            return {}
    return value if isinstance(value, dict) else {}


def count(value):
    return value if type(value) is int and value >= 0 else 0


def counts(raw, fields=RPC_COUNTS, fresh=None):
    raw = obj(raw)
    if not any(type(raw.get(k)) is int and raw[k] >= 0 for k in (*fields, fresh)):
        return None
    total, read, write, output = (count(raw.get(k)) for k in fields)
    direct = raw.get(fresh)
    if type(direct) is int and direct >= 0:
        total = direct
    else:
        # Cached input and reasoning output are subsets of Codex input/output. Claude reports fresh input separately.
        total = max(0, total - read - write)
    return total, read, write, output


def model_name(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", value) else ""


def model_key(provider, model):
    provider = model_name(provider)
    return {"codex": "openai", "claude": "anthropic"}.get(provider, provider), model_name(model)


def legacy_provider(model):
    model = model_name(model)
    if model.startswith("claude-"):
        return "anthropic"
    return "openai" if model else ""


def identity(kind, *parts):
    """A JSON-safe integer and its full collision witness, independently reproducible on every installation."""
    digest = hashlib.sha256(json.dumps([kind, *parts], separators=(",", ":")).encode()).hexdigest()
    return 1 + (int(digest[:13], 16)), digest


def model_id(provider, model):
    """Resolve a provider/model identifier into the summary's numeric namespace."""
    key = model_key(provider, model)
    return identity("model", *key)[0] if any(key) else 0


class Totals:
    def __init__(self, data=None):
        self.rows = {}
        self.ids = {}
        self.models = {}
        if data:
            for key, witness in data["ids"]:
                self.register(key, witness)
            self.rows.update((tuple(row[:3]), list(row[3:])) for row in data["rows"])
            self.models.update((key, tuple(model)) for key, model in data.get("models", []))

    def register(self, key, witness):
        if self.ids.setdefault(key, witness) != witness:
            raise ValueError(f"Usage identity collision for {key}")

    def identify(self, kind, *parts):
        key, witness = identity(kind, *parts)
        self.register(key, witness)
        return key

    def add(self, when, project, model=("", ""), tokens=ZERO, *, completed=0, repairs=0, missing=0, unattributed=0):
        project_id = self.identify("project", project) if project else 0
        key = self.identify("model", *model) if any(model) else 0
        if key and all(model):
            self.models[key] = model
        values = self.rows.setdefault((when, project_id, key), [0] * (len(COLUMNS) - 3))
        for index, value in enumerate((*tokens, completed, repairs, missing, unattributed)):
            values[index] += value

    def rows_for(self, start=0, end=99991231):
        return [[*key, *values] for key, values in sorted(self.rows.items())
                if (not key[0] or start <= key[0] <= end) and any(values)]


class Turn:
    """An in-memory reduction of reports for one provider turn or Claude process attempt."""

    def __init__(self):
        self.previous = None
        self.finished = False
        self.models = {}
        self.when = 0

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
                models[model] = tuple(a + b for a, b in zip(models.get(model, ZERO), part))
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
                    self.models[key] = tuple(a + b for a, b in zip(self.models.get(key, ZERO), increment))
        elif last is not None and not self.models:
            self.models[key] = last  # no cumulative counter with which to distinguish repeated reports
        if total is not None:
            self.previous = total
        if self.models and not self.when:
            self.when = when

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
        return {**self.models, unknown: tuple(a + b for a, b in zip(self.models.get(unknown, ZERO), remainder))}

    def add(self, totals, project):
        for key, tokens in self.models.items():
            totals.add(self.when, project, key, tokens, unattributed=int(not all(key)))


@contextmanager
def counter_file(data_dir):
    """Single locked read/modify/write across app processes, with no turn IDs or provider payloads on disk."""
    root = Path(data_dir) / "usage"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "daily-v1.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {"installation": uuid.uuid4().hex, "rows": [], "ids": []}
            atomic(path, data)
        yield path, data


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".usage-", delete=False, mode="w") as stream:
        draft = Path(stream.name)
        try:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.replace(draft, path)
                try:
                    os.fsync(directory)
                except OSError:
                    # The rename was visible. Retrying the delta could double-count it.
                    log.warning("Local usage directory could not be synced")
            finally:
                os.close(directory)
        finally:
            draft.unlink(missing_ok=True)


def change_helper(data_dir, project, previous, current):
    if previous == current:
        return
    with counter_file(data_dir) as (path, data):
        totals = Totals(data)
        for sign, (when, models, missing) in ((-1, previous), (1, current)):
            for key, tokens in models.items():
                totals.add(when, project, key, tuple(sign * v for v in tokens),
                           unattributed=sign * int(not all(key)))
            if missing:
                totals.add(when, project, missing=sign)
        data["rows"] = totals.rows_for()
        data["ids"] = sorted(totals.ids.items())
        data["models"] = sorted(totals.models.items())
        atomic(path, data)


def usage_history(conn, totals):
    executions = {r["id"]: r for r in conn.execute(
        "SELECT id,thread_id,turn_id,project_id,model,usage,started_at FROM executions")}
    meters, observed = {}, set()
    expected, expected_attempts = {}, {}
    for row in conn.execute("""SELECT execution_id,kind,payload,created_at,project_id FROM events
        WHERE execution_id IS NOT NULL AND kind IN ('thread/tokenUsage/updated','turn/started','worker.started',
        'turn/completed') ORDER BY seq"""):
        eid, kind, payload, at, project = row
        execution = executions.get(eid)
        event = obj(payload)
        thread_id = event.get("threadId") or event.get("thread_id") or (execution and execution["thread_id"])
        turn_id = event.get("turnId") or event.get("turn_id") or obj(event.get("turn")).get("id")
        turn_id = turn_id or (execution and execution["turn_id"])
        scope = (thread_id if isinstance(thread_id, str) else eid, turn_id if isinstance(turn_id, str) else eid)
        if execution:
            project = execution["project_id"]
        if kind != "thread/tokenUsage/updated":
            if attempt := count(event.get("usageAttempt")):
                expected_attempts.setdefault((*scope, attempt), (day(at), project))
            else:
                expected.setdefault(scope, (day(at), project))
            continue
        usage = obj(event.get("tokenUsage"))
        model = usage.get("accountingModel") or (execution and execution["model"])
        key = model_key(usage.get("accountingProvider") or legacy_provider(model), model)
        slot = (*scope, count(usage.get("usageAttempt")))
        meter, project = meters.setdefault(slot, (Turn(), project))
        meter.update(usage, key, day(at))
        if meter.models:
            observed.add(eid)
    seen, measured_attempts = set(), set()
    for slot, (meter, project) in meters.items():
        if meter.models:
            meter.add(totals, project)
            seen.add(slot[:2])
            measured_attempts.add(slot)
    for eid, row in executions.items():
        scope = (row["thread_id"] or eid, row["turn_id"] or eid)
        if eid in observed or scope in seen:
            continue
        usage = obj(row["usage"])
        key = model_key(usage.get("accountingProvider") or legacy_provider(row["model"]),
                        usage.get("accountingModel") or row["model"])
        if stored_usage(totals, row["project_id"], key, usage, day(row["started_at"])):
            seen.add(scope)
            measured_attempts.add((*scope, count(usage.get("usageAttempt"))))
        elif row["turn_id"]:
            expected.setdefault(scope, (day(row["started_at"]), row["project_id"]))
    for slot, (when, project) in expected_attempts.items():
        if slot not in measured_attempts:
            totals.add(when, project, missing=1)
        seen.add(slot[:2])
    for scope, (when, project) in expected.items():
        if scope not in seen:
            totals.add(when, project, missing=1)


def job_history(conn, totals):
    tasks = {row["id"]: row for row in conn.execute("SELECT id,project_id,state,rounds,updated_at FROM tasks")}
    completed, rounds = {}, Counter()
    for kind, task_id, project, at, payload in conn.execute("""SELECT kind,task_id,project_id,created_at,payload
        FROM events WHERE kind IN ('worker.finished','task.round') AND task_id IS NOT NULL ORDER BY seq"""):
        event = obj(payload)
        if kind == "worker.finished" and event.get("status") == "done":
            completed.setdefault(task_id, (at, project))
        if kind == "task.round":
            reached = count(event.get("rounds"))
            if reached > rounds[task_id]:
                totals.add(day(at), project, repairs=reached - rounds[task_id])
                rounds[task_id] = reached
    for task_id, project, at in conn.execute("""SELECT task_id,project_id,finished_at FROM executions
        WHERE task_id IS NOT NULL AND status='completed' AND finished_at IS NOT NULL
        ORDER BY finished_at,id"""):
        if task_id not in completed or at < completed[task_id][0]:
            completed[task_id] = at, project
    for at, project in completed.values():
        totals.add(day(at), project, completed=1)
    for task in tasks.values():
        finished = task["state"] == "done" and task["id"] not in completed
        repairs = max(0, task["rounds"] - rounds[task["id"]])
        if finished or repairs:
            totals.add(day(task["updated_at"]), task["project_id"], completed=int(finished), repairs=repairs)


def stored_usage(totals, project, key, usage, when):
    meter = Turn()
    meter.update({**usage, "last": usage.get("turn") or usage.get("last"), "final": True}, key, when)
    if not meter.models:
        return False
    meter.add(totals, project)
    return True


def reviews(conn, totals):
    for project, content in conn.execute("SELECT project_id,content FROM memory WHERE name LIKE 'review:%'"):
        review = obj(content)
        usage = obj(review.get("usage"))
        when = day(review.get("created_at"))
        key = model_key(usage.get("accountingProvider"), usage.get("accountingModel"))
        if not stored_usage(totals, project, key, usage, when) and review.get("turn_id"):
            totals.add(when, project, missing=1)


def emergency(data_dir, totals, conversations):
    for path in sorted((Path(data_dir) / "repair" / "requests").glob("*.json")):
        try:
            receipt = obj(path.read_text()) if not path.is_symlink() else {}
        except (OSError, UnicodeError):
            receipt = {}
        if receipt.get("id") != path.stem:
            totals.add(0, None, missing=1)
            continue
        conversation = receipt.get("conversation_id")
        project = conversations.get(conversation) if isinstance(conversation, str) else None
        seen = set()
        attempts = receipt.get("execution_attempts")
        for attempt in attempts if isinstance(attempts, list) else ():
            attempt = obj(attempt)
            index = count(attempt.get("attempt"))
            if not index or index in seen:
                continue
            seen.add(index)
            when = day(attempt.get("started_at"))
            totals.add(when, project, repairs=1)
            provider = attempt.get("provider") or receipt.get("provider")
            key = model_key(provider, attempt.get("reported_model") or attempt.get("model") or receipt.get("model"))
            fields = ("input_tokens", "cached_input_tokens", "cache_creation_input_tokens", "output_tokens")
            parts = [(model_key(provider, name), counts(raw, fields, "uncached_input_tokens"))
                     for name, raw in obj(attempt.get("model_usage")).items()]
            parts = [(key, value) for key, value in parts if value is not None]
            if not parts:
                parts = [(key, counts(attempt.get("usage"), fields, "uncached_input_tokens"))]
            for key, value in parts:
                if value is None:
                    totals.add(when, project, key, missing=1)
                else:
                    totals.add(when, project, key, value, unattributed=int(not all(key)))
        last_attempt = count(receipt.get("attempts"))
        unrecorded = max(0, last_attempt - len(seen))
        if unrecorded and last_attempt not in seen and (when := day(receipt.get("started_at"))):
            totals.add(when, project, repairs=1, missing=1)
            unrecorded -= 1
        if unrecorded:
            totals.add(0, project, repairs=unrecorded, missing=unrecorded)
        if receipt.get("status") == "succeeded":
            totals.add(day(receipt.get("completed_at") or receipt.get("updated_at")), project, completed=1)


def date_key(value, default):
    return int(date.fromisoformat(value).strftime("%Y%m%d")) if value is not None else default


def build_summary(data_dir, start, end):
    data_dir = Path(data_dir)
    first, last = date_key(start, 0), date_key(end, 99991231)
    if first > last:
        raise ValueError("Usage start is after end")
    # Read one SQLite snapshot, including cold event payloads, without creating or upgrading the database.
    database = (data_dir / "manager.sqlite3").resolve().as_uri()
    with closing(sqlite3.connect(database + "?mode=ro", uri=True)) as conn:
        install_history(conn)
        conn.execute("BEGIN")
        with counter_file(data_dir) as (_, data):
            totals = Totals(data)
            machine = totals.identify("machine", data["installation"])
        usage_history(conn, totals)
        job_history(conn, totals)
        reviews(conn, totals)
        conversations = dict(conn.execute("SELECT id,project_id FROM conversations WHERE project_id IS NOT NULL"))
    emergency(data_dir, totals, conversations)
    rows = totals.rows_for(first, last)
    visible_ids = {machine, *(key for row in rows for key in row[1:3] if key)}
    summary = {"version": VERSION, "machine_id": machine, "rows": rows,
               "ids": [[key, totals.ids[key]] for key in sorted(visible_ids)]}
    return summary, {key: model for key, model in sorted(totals.models.items()) if key in visible_ids}


def daily_summary(data_dir, *, start=None, end=None):
    """Return a versioned numeric snapshot. ISO date bounds are inclusive; day 0 is always included."""
    return build_summary(data_dir, start, end)[0]


def local_model_catalog(data_dir, *, start=None, end=None):
    """Resolve observed model IDs to (provider, model) on the installation that observed them."""
    return build_summary(data_dir, start, end)[1]
