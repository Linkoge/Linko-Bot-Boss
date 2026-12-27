"""Shared vocabulary of usage accounting: the start date, Tbilisi time stamps, anonymous IDs and additive rows."""

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

# Usage statistics begin on this Tbilisi day at 00:00, on every installation. Earlier and undated usage is never counted.
START_DAY = 20261227
# Minute detail covers today and the 30 days before it. Older days keep their daily totals.
DETAIL_DAYS = 30

VERSION = 3
ZONE = ZoneInfo("Asia/Tbilisi")
MINUTES = 10**8  # a time stamp is a minute YYYYMMDDHHMM above this, and a day YYYYMMDD of unknown time below it
TOKEN_COLUMNS = ("fresh_input", "cache_read", "cache_write", "output")
VALUES = (*TOKEN_COLUMNS, "completed_jobs", "repair_attempts", "missing_usage", "unattributed_models",
          "elapsed_ms", "missing_elapsed", "cache_write_short", "cache_write_long")
COLUMNS = ("day", "project_id", "model_id", *VALUES[:8], "worker_type", *VALUES[8:10], "context_band", *VALUES[10:])
EMPTY = (0,) * len(VALUES)
WORKER_TYPES = {0: "Unknown", 1: "Manager", 2: "Coding", 3: "Visual", 4: "Office", 5: "Zero",
                6: "Humanizer", 7: "Helper", 8: "Emergency repair", 9: "Other worker"}
# Their Claude turns run with the 1-hour prompt cache (ENABLE_PROMPT_CACHING_1H in claude_host.helpers).
NATIVE_WORKERS = (2, 3, 4, 5, 6, 9)
# Prompt sizes at which providers change their price. claude_host.py runs alone and keeps an equal copy.
# Band 1 is a prompt below the first edge and band 4 above the last. Band 0 is unknown.
CONTEXT_EDGES = (100_000, 200_000, 272_000)
CONTEXT_BANDS = len(CONTEXT_EDGES) + 1


def minute(timestamp):
    """The Tbilisi minute YYYYMMDDHHMM of an epoch time, or 0 when there is no usable time."""
    if type(timestamp) in (int, float):
        try:
            at = datetime.fromtimestamp(timestamp, ZONE)
            return (at.year * 10000 + at.month * 100 + at.day) * 10000 + at.hour * 100 + at.minute
        except (ValueError, OSError, OverflowError):
            pass
    return 0


def day(timestamp):
    return minute(timestamp) // 10000


def day_of(when):
    return when // 10000 if when >= MINUTES else when


def calendar_date(key):
    return date(key // 10000, key // 100 % 100, key % 100)


def day_key(value):
    return value.year * 10000 + value.month * 100 + value.day


def shift_day(key, days):
    return day_key(calendar_date(key) + timedelta(days=days))


def epoch(when):
    """The epoch second at which a stamped minute or day begins."""
    if when < MINUTES:
        when *= 10000
    value = calendar_date(when // 10000)
    return int(datetime(value.year, value.month, value.day, when // 100 % 100, when % 100, tzinfo=ZONE).timestamp())


def detail_floor(now):
    """The first day that keeps minute detail."""
    return max(START_DAY, shift_day(day(now), -DETAIL_DAYS))


def context_band(prompt):
    """The band of one request's prompt tokens. Exactly on an edge the providers' wording differs, so it is unknown."""
    return 0 if prompt in CONTEXT_EDGES else 1 + sum(prompt > edge for edge in CONTEXT_EDGES)


def obj(value):
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (ValueError, UnicodeError):
            return {}
    return value if isinstance(value, dict) else {}


def count(value):
    return value if type(value) is int and value >= 0 else 0


@lru_cache(maxsize=1024)
def valid_name(value):
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", value) is not None


def model_name(value):
    return value if isinstance(value, str) and valid_name(value) else ""


def model_key(provider, model):
    provider = model_name(provider)
    if isinstance(model, str):
        model = re.sub(r"\[[0-9]+[km]\]$", "", model)  # Claude Code's own mark for a context size, not a part of the name
    return {"codex": "openai", "claude": "anthropic"}.get(provider, provider), model_name(model)


def undated(name):
    """A model name without its release date. One run can report the same model with and without it."""
    return re.sub(r"-(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})$", "", name)


def digest_key(digest):
    return 1 + int(digest[:13], 16)


@lru_cache(maxsize=4096)
def identity(kind, *parts):
    """A JSON-safe integer and its full collision witness, independently reproducible on every installation."""
    digest = hashlib.sha256(json.dumps([kind, *parts], separators=(",", ":")).encode()).hexdigest()
    return digest_key(digest), digest


def model_id(provider, model):
    """Resolve a provider/model identifier into the summary's numeric namespace."""
    key = model_key(provider, model)
    return identity("model", *key)[0] if any(key) else 0


def to_row(key, values):
    """One positional COLUMNS row from (when, project, model, worker, band) and VALUES."""
    return [*key[:3], *values[:8], key[3], *values[8:10], key[4], *values[10:]]


def from_row(row):
    return (*row[:3], row[11], row[14]), (*row[3:11], *row[12:14], *row[15:])


def tokens(values):
    return sum(values[:4])


def encode(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True).encode()


def detail_digest(entries):
    """A fingerprint of one day's minute entries, equal on every installation that holds the same minutes."""
    return hashlib.sha256(encode([[*key, *values] for key, values in entries])).hexdigest()


class Totals:
    """Additive usage rows keyed by (when, project, model, worker type, context band)."""

    def __init__(self, floor=0):
        self.floor = floor  # a day: earlier contributions already have their place in the local ledger
        self.rows = {}
        self.ids = {}
        self.models = {}

    def register(self, key, witness):
        if self.ids.setdefault(key, witness) != witness:
            raise ValueError(f"Usage identity collision for {key}")

    def identify(self, kind, *parts):
        key, witness = identity(kind, *parts)
        self.register(key, witness)
        return key

    def counts_at(self, when):
        """The one place that leaves out undated usage and usage before the start."""
        return day_of(when) >= max(START_DAY, self.floor)

    def put(self, key, values, sign=1):
        if self.counts_at(key[0]):
            row = self.rows.setdefault(key, [0] * len(VALUES))
            for index, value in enumerate(values):
                row[index] += sign * value

    def add(self, when, project, model=("", ""), tokens=(0, 0, 0, 0), *, completed=0, repairs=0, missing=0,
            unattributed=0, category=0, elapsed=0, gap=0, band=0, short=0, long=0):
        if not self.counts_at(when):
            return
        project_id = self.identify("project", project) if project else 0
        key = self.identify("model", *model) if any(model) else 0
        if key and all(model):
            self.models[key] = tuple(model)
        self.put((when, project_id, key, category, band),
                 (*tokens, completed, repairs, missing, unattributed, elapsed, gap, short, long))

    def merge(self, other, sign=1):
        for key, witness in other.ids.items():
            self.register(key, witness)
        self.models.update(other.models)
        for key, values in other.rows.items():
            self.put(key, values, sign)

    def daily(self, first=0, last=99991231):
        """Whole-day totals: every minute and every contribution of unknown time, each exactly once."""
        result = {}
        for (when, *rest), values in self.rows.items():
            if first <= (key := day_of(when)) <= last:
                row = result.setdefault((key, *rest), [0] * len(VALUES))
                for index, value in enumerate(values):
                    row[index] += value
        return {key: result[key] for key in sorted(result) if any(result[key])}

    def detail(self, floor=0):
        """{day: [(key, values)]} of the minutes since a day, in key order."""
        result = {}
        for key, values in sorted(self.rows.items()):
            if key[0] >= MINUTES and (when := key[0] // 10000) >= floor and any(values):
                result.setdefault(when, []).append((key, values))
        return result
