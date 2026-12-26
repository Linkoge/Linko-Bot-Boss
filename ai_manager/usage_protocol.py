"""Bounds and validation shared by the read-only export, collector and archive."""

import json
from datetime import date

from .usage_summary import COLUMNS, VERSION, WORKER_TYPES, identity

WIRE_BYTES = 8 * 1024 * 1024
STATE_BYTES = 64 * 1024 * 1024
MAX_ROWS = 75_000
MAX_IDS = 30_000
MAX_NUM = 2**53 - 1
MAX_ID = 2**52
MAX_DAY = 99991231
SOURCE_FIELDS = {"instance_id", "lineage", "counter_lineage", "counter_revision", "event_watermark", "event_tail"}
DIMENSIONS = (0, 1, 2, 11)


def require(condition):
    if not condition:
        raise ValueError("Invalid usage data")


def number(value, low=0, high=MAX_NUM):
    require(type(value) is int and low <= value <= high)
    return value


def calendar(value, *, undated=False):
    number(value, 0 if undated else 10000101, MAX_DAY)
    if value:
        date(value // 10000, value // 100 % 100, value % 100)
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


def encode(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True).encode()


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


def model_witness(provider, model):
    key, digest = identity("model", provider, model)
    return key, tuple(int(digest[i:i + 8], 16) for i in range(0, 64, 8))


def merge_witnesses(known, incoming):
    for key, witness in incoming.items():
        require(known.get(key, witness) == witness)
    known.update(incoming)


def rows(values, only_day=None):
    previous = None
    used = set()
    for row in array(values, MAX_ROWS):
        require(type(row) is list and len(row) == len(COLUMNS))
        when = calendar(row[0], undated=True)
        require(only_day is None or when == only_day)
        used.update((number(row[1], high=MAX_ID), number(row[2], high=MAX_ID)))
        require(number(row[11]) in WORKER_TYPES)
        for value in (*row[3:11], *row[12:]):
            number(value)
        key = tuple(row[i] for i in DIMENSIONS)
        require(previous is None or previous < key)
        require(any((*row[3:11], *row[12:])) and (not row[2] or not any(row[12:])))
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


def snapshot(doc):
    fields(doc, {"version", "rows", "ids", "checkpoint", "checkpoint_tail", *SOURCE_FIELDS})
    require(number(doc["version"]) == VERSION)
    checkpoint = number(doc["checkpoint"])
    tail = number(doc["checkpoint_tail"], high=MAX_ID)
    source = source_ids(doc)
    require(not tail or 0 < checkpoint <= doc["event_watermark"])
    return witnesses(doc["ids"], source | rows(doc["rows"]))
