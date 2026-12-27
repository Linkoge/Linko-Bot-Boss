"""Bounds and validation shared by the read-only export, collector and archive."""

import hashlib
import json

from . import usage_base as base
from .usage_base import (
    COLUMNS,
    CONTEXT_BANDS,
    EMPTY,
    VERSION,
    WORKER_TYPES,
    calendar_date,
    detail_digest,
    detail_floor,
    digest_key,
    encode,
    from_row,
    identity,
    to_row,
)
from .usage_summary import Capture

WIRE_BYTES = 8 * 1024 * 1024
# Leaves room for the daily totals' growth and the rest of the document in one bounded reply.
DETAIL_BYTES = 4 * 1024 * 1024
STATE_BYTES = 64 * 1024 * 1024
MAX_ROWS = 75_000
MAX_DAY_ROWS = 60_000  # minute rows of one installation in one day: over 40 combinations active in every minute
MAX_IDS = 30_000
MAX_NUM = 2**53 - 1
MAX_ID = 2**52
MAX_DAY = 99991231
DAILY_ONLY = 2  # the protocol before minute detail; Main still reads it from installations not yet updated
DAILY_ONLY_COLUMNS = 14
SOURCE_FIELDS = {"instance_id", "lineage", "counter_lineage", "counter_revision", "event_watermark", "event_tail"}


def require(condition):
    if not condition:
        raise ValueError("Invalid usage data")


def number(value, low=0, high=MAX_NUM):
    require(type(value) is int and low <= value <= high)
    return value


def calendar(value, *, undated=False):
    number(value, 0 if undated else 10000101, MAX_DAY)
    if value:
        calendar_date(value)
    return value


def fields(value, keys):
    require(type(value) is dict and set(value) == keys)


def array(value, limit):
    require(type(value) is list and len(value) <= limit)
    return value


def decode(raw, limit):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items))
        return result

    def reject(_):
        raise ValueError("Invalid usage number")

    def integer(value):
        require(len(value) <= 16 and not value.startswith("-"))
        return int(value)

    require(len(raw) <= limit)
    # RecursionError (deeply nested input) is also a validation failure for the caller.
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_int=integer,
                      parse_float=reject, parse_constant=reject)


def witnesses(values, expected):
    found = {}
    for item in array(values, MAX_IDS):
        require(type(item) is list and len(item) == 9)
        key = number(item[0], 1, MAX_ID)
        parts = tuple(number(value, high=2**32 - 1) for value in item[1:])
        require(key not in found and key == 1 + (parts[0] << 20 | parts[1] >> 12))
        found[key] = parts
    require(found.keys() == expected)
    return found


def witness_parts(digest):
    return tuple(int(digest[i:i + 8], 16) for i in range(0, 64, 8))


def model_witness(provider, model):
    key, digest = identity("model", provider, model)
    return key, witness_parts(digest)


def dated_witness(provider, model):
    """model_witness for a large search, without filling the identity cache."""
    digest = hashlib.sha256(json.dumps(["model", provider, model], separators=(",", ":")).encode()).hexdigest()
    return digest_key(digest), digest


def merge_witnesses(known, incoming):
    for key, witness in incoming.items():
        require(known.get(key, witness) == witness)
    known.update(incoming)


def measures(values):
    """Validate one row's VALUES: a model row carries no run time, and known cache lifetimes are part of the writes."""
    for value in values:
        number(value)
    require(any(values) and values[10] + values[11] <= values[2])
    return values


def rows(values, only_day=None, *, daily_only=False):
    previous = None
    used = set()
    for row in array(values, MAX_ROWS):
        require(type(row) is list and len(row) == (DAILY_ONLY_COLUMNS if daily_only else len(COLUMNS)))
        key, amounts = from_row([*row, 0, 0, 0] if daily_only else row)
        when = calendar(key[0], undated=daily_only)
        require(daily_only or when >= base.START_DAY)
        require(only_day is None or when == only_day)
        used.update((number(key[1], high=MAX_ID), number(key[2], high=MAX_ID)))
        require(number(key[3]) in WORKER_TYPES)
        number(key[4], high=CONTEXT_BANDS)
        measures(amounts)
        require(not key[2] or not any(amounts[8:10]))
        require(previous is None or previous < key)
        previous = key
    return used - {0}


def source_ids(doc):
    instance = number(doc["instance_id"], 1, MAX_ID)
    lineage = number(doc["lineage"], 1, MAX_ID)
    helper = number(doc["counter_lineage"], high=MAX_ID)
    number(doc["counter_revision"])
    watermark = number(doc["event_watermark"])
    tail = number(doc["event_tail"], high=MAX_ID)
    require(bool(tail) == bool(watermark))
    return {instance, lineage, helper} - {0}


def pack_minutes(when, entries, position):
    """One day of minute rows: [minute of day, project index, model index, worker, band, values without final zeros]."""
    packed = []
    for (at, project, model, worker, band), values in entries:
        values = list(values)
        while not values[-1]:
            values.pop()
        packed.append([at % 10000, position[project], position[model], worker, band, *values])
    return {"day": when, "rows": packed}


def unpack_minutes(doc, ids):
    fields(doc, {"day", "rows"})
    when = calendar(doc["day"])
    entries, previous = [], None
    keys = (0, *(item[0] for item in ids))
    for row in array(doc["rows"], MAX_DAY_ROWS):
        require(type(row) is list and 5 < len(row) <= 5 + len(EMPTY))
        at = number(row[0], high=2359)
        require(at % 100 < 60)
        key = (when * 10000 + at, keys[number(row[1], high=len(ids))], keys[number(row[2], high=len(ids))],
               number(row[3]), number(row[4], high=CONTEXT_BANDS))
        require(key[3] in WORKER_TYPES and (previous is None or previous < key))
        previous = key
        entries.append((key, tuple(measures([*row[5:], *EMPTY[len(row) - 5:]]))))
    return when, entries


def export(data_dir, checkpoint=0, days=(), *, now, budget=DETAIL_BYTES):
    """The versioned snapshot: all daily totals, a digest per day of minute detail, and the minutes of requested days.

    Days that do not fit the budget are left out. The reader sees their digest and asks for them again."""
    floor = detail_floor(now)
    capture = Capture(data_dir, checkpoint, [when for when in days if when >= floor])
    daily = capture.daily()
    ids = capture.witnesses(daily)
    position = {0: 0, **{item[0]: index for index, item in enumerate(ids, 1)}}
    minutes = []
    doc = {"version": VERSION, **capture.source, "rows": [to_row(key, values) for key, values in daily.items()],
           "ids": ids, "detail": {str(when): digest for when, digest in capture.digests(floor).items()}, "minutes": minutes}
    for when in dict.fromkeys(days):
        if entries := capture.detail.get(when):
            item = pack_minutes(when, entries, position)
            budget -= len(encode(item))
            if budget < 0 and minutes:
                break
            minutes.append(item)
    return doc


def daily_only_export(doc):
    """The same daily totals in the earlier protocol, for a Main that was not updated."""
    merged = {}
    for row in doc["rows"]:
        key, values = from_row(row)
        total = merged.setdefault(key[:4], [0] * len(values))
        total[:] = [a + b for a, b in zip(total, values)]
    old = {key: value for key, value in doc.items() if key not in ("detail", "minutes")}
    return {**old, "version": DAILY_ONLY,
            "rows": [to_row((*key, 0), values)[:DAILY_ONLY_COLUMNS] for key, values in merged.items()]}


HEADER = {"version", "rows", "ids", "checkpoint", "checkpoint_tail", *SOURCE_FIELDS}


def snapshot(doc):
    """Validate a snapshot of either protocol. Returns its identity witnesses."""
    daily_only = type(doc) is dict and doc.get("version") == DAILY_ONLY
    fields(doc, HEADER if daily_only else HEADER | {"detail", "minutes"})
    require(daily_only or number(doc["version"]) == VERSION)
    checkpoint = number(doc["checkpoint"])
    tail = number(doc["checkpoint_tail"], high=MAX_ID)
    source = source_ids(doc)
    require(not tail or 0 < checkpoint <= doc["event_watermark"])
    return witnesses(doc["ids"], source | rows(doc["rows"], daily_only=daily_only))


def accept(doc):
    """Validate a snapshot and return (daily totals document, {day: digest}, {day: minute entries}).

    Undated and pre-start rows of an installation not yet updated are discarded here, before anything is stored."""
    snapshot(doc)
    if doc["version"] == DAILY_ONLY:
        kept = [[*row, 0, 0, 0] for row in doc["rows"] if row[0] >= base.START_DAY]
        used = source_ids(doc) | {key for row in kept for key in row[1:3]}
        return {**doc, "rows": kept, "ids": [item for item in doc["ids"] if item[0] in used]}, None, {}
    digests = doc["detail"]
    require(type(digests) is dict and len(digests) <= base.DETAIL_DAYS + 2)
    for when, digest in digests.items():
        require(when.isascii() and when.isdigit() and calendar(int(when)) >= base.START_DAY)
        require(type(digest) is str and len(digest) == 64)
    totals = {}
    for row in doc["rows"]:
        key, values = from_row(row)
        totals[key] = values
    minutes = {}
    for item in array(doc["minutes"], base.DETAIL_DAYS + 2):
        when, entries = unpack_minutes(item, doc["ids"])
        require(when not in minutes and digests.get(str(when)) == detail_digest(entries))
        require(fits(day_sums(entries), {key: values for key, values in totals.items() if key[0] == when}))
        minutes[when] = entries
    return doc, {int(when): digest for when, digest in digests.items()}, minutes


def day_sums(entries):
    """The sum of minute entries, keyed like daily rows."""
    total = {}
    for (at, *rest), values in entries:
        row = total.setdefault((at // 10000, *rest), [0] * len(EMPTY))
        for index, value in enumerate(values):
            if value:
                row[index] += value
    return total


def fits(part, whole):
    return all(value <= limit for key, values in part.items() for value, limit in zip(values, whole.get(key, EMPTY)))
