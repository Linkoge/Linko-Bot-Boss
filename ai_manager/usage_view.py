"""Owner views of usage: date and minute ranges, prices at the time of use, and how exact the answer is."""

import re
from bisect import bisect_right
from datetime import datetime, timedelta

from . import usage_base as base
from . import usage_prices as prices
from .usage_base import (
    COLUMNS,
    EMPTY,
    TOKEN_COLUMNS,
    WORKER_TYPES,
    ZONE,
    calendar_date,
    day_key,
    detail_floor,
    epoch,
    shift_day,
)
from .usage_protocol import fits
from .usage_summary import date_key

# The dashboard reads named columns of format 2. New columns and fields are additions to it.
API_VERSION = 2
FORMAT = "%Y-%m-%dT%H:%M"
BUCKETS = (1, 5, 15, 60, 1440)
AUTO_BUCKETS, MAX_BUCKETS = 200, 400
OPEN = datetime(9999, 12, 31)
OLD, DAILY_SOURCE, NOT_COLLECTED = "older_than_minute_detail", "daily_only_source", "minute_detail_not_collected"


class RangeError(ValueError):
    """A range the owner can fix. Its text is shown as it is."""


def moment(value, name):
    if not re.fullmatch(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value):
        raise RangeError(f"{name} must be a Tbilisi time like 2026-12-27T10:00")
    try:
        return datetime.strptime(value, FORMAT)
    except ValueError:
        raise RangeError(f"{name} is not a real date and time") from None


def stamp(value):
    return day_key(value) * 10000 + value.hour * 100 + value.minute


class Range:
    """Whole days `start`..`end`, or the minutes from `begin` up to but not including `stop`."""

    def __init__(self, start=None, end=None, begin=None, stop=None, bucket=None, *, now):
        self.requested = {key: value for key, value in (("start", start), ("end", end), ("from", begin), ("to", stop))
                          if value is not None}
        self.minutes = begin is not None or stop is not None
        first = datetime.combine(calendar_date(base.START_DAY), datetime.min.time())
        if self.minutes:
            if start is not None or end is not None:
                raise RangeError("Use either from/to or start/end")
            low = moment(begin, "from") if begin is not None else first
            high = moment(stop, "to") if stop is not None else OPEN
            if low >= high:
                raise RangeError("The range is reversed or empty: from must be before to")
        else:
            try:
                keys = date_key(start, base.START_DAY), date_key(end, day_key(OPEN))
            except ValueError as error:
                raise RangeError("start and end must be dates like 2026-12-27") from error
            if keys[0] > keys[1]:
                raise RangeError("The range is reversed: start is after end")
            low, high = (datetime.combine(calendar_date(key), datetime.min.time()) for key in keys)
            high = min(high, OPEN - timedelta(days=1)) + timedelta(days=1)
        self.low, self.high = max(low, first), max(high, first)
        self.start, self.stop = stamp(self.low), stamp(self.high)
        self.first, self.last = self.start // 10000, stamp(self.high - timedelta(minutes=1)) // 10000
        # An open end reaches to the end of today for the size of time buckets.
        today = datetime.fromtimestamp(now, ZONE).replace(tzinfo=None)
        horizon = datetime.combine(today.date(), datetime.min.time()) + timedelta(days=1)
        self.span = max(0, (min(self.high, max(horizon, self.low)) - self.low).total_seconds() / 60)
        self.bucket = self.choose(bucket)

    def choose(self, bucket):
        if bucket is not None:
            if not self.minutes or bucket not in BUCKETS or self.span / bucket > MAX_BUCKETS:
                raise RangeError(f"bucket must be one of {', '.join(map(str, BUCKETS))} minutes and suit the from/to range")
            return bucket
        return next(size for size in BUCKETS if size == 1440 or self.minutes and self.span / size <= AUTO_BUCKETS)

    def holds(self, when):
        return self.first <= when <= self.last

    def whole(self, when):
        return self.start <= when * 10000 and shift_day(when, 1) * 10000 <= self.stop


class Report:
    """Collect source days, keeping apart what has a minute, what has only a day, and what cannot be divided."""

    def __init__(self, span, models, now, evidence):
        self.span, self.now, self.floor, self.evidence = span, now, detail_floor(now), evidence
        self.lines = {key: prices.Timeline(doc) for key, doc in models.items()}
        self.changes = sorted({at for line in self.lines.values() for at in line.starts})
        self.groups, self.whole_days, self.untimed = {}, [], []

    def add(self, slot, when, bucket, key, values, priced_at):
        group = (slot, when, bucket, *key, bisect_right(self.changes, priced_at))
        row = self.groups.get(group)
        if row is None:
            self.groups[group] = [priced_at, *values]
        else:
            for index, value in enumerate(values, 1):
                if value:
                    row[index] += value

    def add_day(self, slot, when, daily, detail, reason=NOT_COLLECTED):
        """`daily` is {(project, model, worker, band): values}. `detail` answers sums() and minutes() for the day."""
        if not self.span.holds(when):
            return
        whole, begin, last_minute = self.span.whole(when), when * 10000, when * 10000 + 2359
        # A day splits at a price change. Its last known price is used when there are no minutes to split it by.
        cuts = self.changes[bisect_right(self.changes, begin):bisect_right(self.changes, last_minute)]
        divide = not whole or bool(cuts) or self.span.bucket < 1440
        sums = detail.sums(slot, when) if divide or self.span.minutes else None
        entries = []
        if sums is not None and fits(sums, daily) and divide:
            edges = [max(begin, self.span.start), *(at for at in cuts if self.span.start < at < self.span.stop),
                     min(last_minute + 1, self.span.stop)]
            entries = [detail.minutes(slot, low, high, self.span.bucket) for low, high in zip(edges, edges[1:])]
        if sums is None or not fits(sums, daily) or None in entries:
            if not whole:
                self.whole_days.append((slot, when, OLD if when < self.floor else reason))
            rest = daily
        else:
            rest = {key: tuple(a - b for a, b in zip(values, sums.get(key, EMPTY))) for key, values in daily.items()}
            if self.span.minutes:
                self.note_untimed(slot, when, whole, rest)
            if not divide:
                rest = daily
            size = self.span.bucket
            for (at, *key), values in (entry for part in entries for entry in part):
                clock = at % 10000 // 100 * 60 + at % 100
                self.add(slot, when, None if size == 1440 else clock // size * size, key, values, at)
            if not whole:
                return
        for key, values in rest.items():
            if any(values):
                self.add(slot, when, None, key, values, last_minute)

    def price(self, model, worker, band, values, at):
        return prices.estimate(self.lines.get(model), at, values[:4], self.now, band=band, short=values[10],
                               long=values[11], model=model, worker=worker, evidence=self.evidence)

    def note_untimed(self, slot, when, whole, rest):
        amounts = [0] * 4
        cost = Cost()
        for (_, model, worker, band), values in rest.items():
            if any(values[:4]):
                amounts = [a + b for a, b in zip(amounts, values)]
                cost.add(self.price(model, worker, band, values, when * 10000 + 2359))
        if any(amounts):
            self.untimed.append({"slot": slot, "day": when, "included": whole, "tokens": sum(amounts),
                                 **dict(zip(TOKEN_COLUMNS, amounts)), **cost.view()})

    def rows(self):
        """((slot, day, bucket, project, model, worker), VALUES, Cost) with bands and price periods summed."""
        merged = {}
        for (slot, when, bucket, project, model, worker, band, _), (at, *values) in self.groups.items():
            total, cost = merged.setdefault((slot, when, bucket, project, model, worker), ([0] * len(EMPTY), Cost()))
            for index, value in enumerate(values):
                total[index] += value
            cost.add(self.price(model, worker, band, values, at))
        order = sorted(merged, key=lambda key: (*key[:2], -1 if key[2] is None else key[2], *key[3:]))
        return [(key, *merged[key]) for key in order]


class Cost:
    """A sum of estimates. One unknown part makes the figure unknown, never silently smaller."""

    def __init__(self):
        self.low = self.high = self.best = 0
        self.priced = self.unknown = self.stale = self.assumed = False

    def add(self, estimated):
        if estimated:
            self.stale |= estimated["stale"]
            self.assumed |= estimated["assumed"]
            if estimated["usd_low"] is None:
                self.unknown = True
            else:
                self.priced = True
                self.low += estimated["usd_low"]
                self.high += estimated["usd_high"]
                self.best += estimated["usd_best"]

    def merge(self, other):
        self.low, self.high, self.best = self.low + other.low, self.high + other.high, self.best + other.best
        for name in ("priced", "unknown", "stale", "assumed"):
            setattr(self, name, getattr(self, name) or getattr(other, name))

    def view(self):
        if self.unknown or not self.priced:
            low = high = best = None
        else:
            low, high, best = self.low, self.high, self.figure()
        return {"usd": low if same(low, high) else None, "usd_low": low, "usd_high": high, "usd_best": best,
                "best_assumed": best is not None and not same(low, high), "stale": self.stale, "assumed": self.assumed}

    def figure(self):
        """The one figure to show: the exact one when every detail is known."""
        return self.low if same(self.low, self.high) else min(max(self.best, self.low), self.high)


def same(low, high):
    return low is not None and high - low <= 1e-9 * high


def spans(whole_days):
    """Compact runs of whole days that a minute range had to take in full."""
    result = []
    for slot, when, reason in sorted(whole_days):
        if result and result[-1]["slot"] == slot and result[-1]["reason"] == reason \
                and shift_day(result[-1]["last"], 1) == when:
            result[-1]["last"] = when
        else:
            result.append({"slot": slot, "first": when, "last": when, "reason": reason})
    return result


def applied(report):
    span = report.span
    whole_days = spans(report.whole_days)
    opened = span.high >= OPEN
    return {
        "requested": span.requested, "timezone": "Asia/Tbilisi", "precision": "minute" if span.minutes else "day",
        "from": span.low.strftime(FORMAT), "to": None if opened else span.high.strftime(FORMAT), "to_is_exclusive": True,
        "statistics_start": datetime.fromtimestamp(epoch(base.START_DAY), ZONE).strftime(FORMAT),
        "minute_detail_from": datetime.fromtimestamp(epoch(report.floor), ZONE).strftime(FORMAT),
        "bucket_minutes": span.bucket,
        # False when a part of the answer covers more time than asked for. `whole_days` says which part and why.
        "exact": not whole_days, "whole_days": whole_days}


def model_info(key, doc, name=None):
    provider, model = (doc["provider"], doc["model"]) if doc else name or (None, None)
    names = {"provider": provider, "model": model} if model else {}
    return {"model_id": key, **names, "price_verified_at": doc["verified_at"] if doc else None,
            "resolved": bool(doc), "priced_as": (doc["priced_as"] or None) if doc else None,
            "price_history": prices.described(doc) if doc else []}


def missing_price(doc, name, pricing):
    """Why a seen model has no price at all, in plain words."""
    provider, model = (doc["provider"], doc["model"]) if doc else name or ("", "")
    if not model or provider not in prices.URLS:
        return "unknown name"
    check = pricing.get(provider, {})
    known = prices.undated(provider, model)
    if reason := check.get("skipped", {}).get(model) or check.get("skipped", {}).get(known):
        return with_ai(check, reason)
    if not check.get("attempted_at"):
        return "not checked yet"
    return "fetch failed" if check.get("error") else "not on the price page"


def with_ai(check, reason):
    """A reason why the script could not read something, and why AI did not help with this page content."""
    tried = check.get("ai", {})
    return f"{reason}; {tried['error']}" if reason and tried.get("error") and tried["hash"] == check.get("page") else reason


def held_view(check):
    held = [{"model": name, "since": entry["since"], **prices.shown(dict(zip(("rates", "over"), entry["price"])))}
            for name, entry in sorted(check.get("held", {}).items()) if entry["open"]]
    return {"held_prices": held} if held else {}


def pricing_view(pricing):
    return {provider: {"source": prices.URLS[provider], "last_success_at": check.get("checked_at") or None,
                       "last_attempt_at": check.get("attempted_at") or None, "error": with_ai(check, check.get("error")) or None,
                       "skipped_models": [{"model": name, "reason": with_ai(check, reason)}
                                          for name, reason in sorted(check.get("skipped", {}).items())], **held_view(check)}
            for provider in prices.URLS for check in (pricing.get(provider, {}),)}


def view(report, sources, models, pricing, *, partial, names=None, **status):
    """The API document of one report. `names` are models known only from this installation's own records."""
    instances = {source["slot"]: source["instance_id"] for source in sources}
    names, by_model, result = names or {}, {}, []
    overall, unpriced, unpriced_models = Cost(), 0, {}
    missing_usage = missing_elapsed = 0
    for (slot, when, bucket, project, model, worker), values, cost in report.rows():
        missing_usage += values[6]
        missing_elapsed += values[9]
        doc = models.get(model)
        if model and model not in by_model:
            by_model[model] = model_info(model, doc, names.get(model))
        estimated = cost.view() if cost.priced or cost.unknown else None
        if cost.unknown:
            unpriced += 1
            if model and not (doc and (doc["history"] or doc["corrections"])):
                unpriced_models.setdefault(model, {**{key: by_model[model].get(key) for key in ("model_id", "provider", "model")},
                                                   "reason": missing_price(doc, names.get(model), pricing)})
        overall.merge(cost)
        result.append([instances[slot], when, project, model, *values[:8], worker, *values[8:], bucket, estimated])
    price_partial = partial or bool(missing_usage or unpriced)
    figures = {"usd_low": overall.low, "usd_high": overall.high, "usd_best": overall.figure()}
    waiting = [item for item in report.untimed if not item["included"]]
    return {
        "version": API_VERSION, "as_of": report.now, "range": applied(report),
        "columns": ["instance_id", *(name for name in COLUMNS if name != "context_band"), "bucket_minute", "api_equivalent"],
        "sources": sources, "worker_types": WORKER_TYPES, "models": by_model, "rows": result, "partial": partial,
        "missing_elapsed": missing_elapsed, "missing_usage": missing_usage,
        "unknown_time": {"tokens": sum(item["tokens"] for item in waiting), "days": report.untimed},
        "api_equivalent": {
            **(dict.fromkeys(figures) if price_partial else figures),
            "usd": overall.low if not price_partial and same(overall.low, overall.high) else None,
            "known_usd_low": overall.low, "known_usd_high": overall.high, "known_usd_best": overall.figure(),
            "best_assumed": not same(overall.low, overall.high),
            "unpriced_rows": unpriced, "stale": overall.stale, "assumed": overall.assumed, "partial": price_partial},
        "pricing": pricing_view(pricing), "unpriced_models": list(unpriced_models.values()), **status}

