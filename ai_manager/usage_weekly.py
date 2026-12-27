"""Compare what was recorded in each provider's weekly window with the share of the allowance it used."""

import json
from datetime import datetime
from pathlib import Path

from . import usage_base as base
from .account_usage import number, timestamp
from .usage_base import TOKEN_COLUMNS, ZONE, epoch, model_id, tokens
from .usage_summary import atomic
from .usage_view import FORMAT, Cost, Range

NAME = "weekly-v1.json"
WEEK = 7 * 24 * 60
PROVIDERS = {"openai": "codex", "anthropic": "claude"}
KEEP = 8  # recent readings per provider, a few minutes apart, so one can be paired with fully collected usage
SPACING = 300
SAME_WINDOW = 3600
MINIMUM_PERCENT, ROUGH_PERCENT = 1, 5
BEHIND = 45 * 60
FIGURES = ("usd", "usd_low", "usd_high", "usd_best")
NOTICE = ("Estimates compare usage recorded by Bot Boss with the account's own percentage. Usage outside Bot Boss, and "
          "machines signed in to a different account, make them wrong.")
REASONS = {
    "no_reading": "There is no weekly reading for this provider.",
    "no_reset_time": "The provider did not report when the window resets.",
    "before_statistics": "The window began before usage statistics did.",
    "percent_too_low": "The used percentage is too low to divide by.",
    "percent_low": "The used percentage is low, so its rounding matters.",
    "nothing_recorded": "No usage was recorded in this window up to the reading.",
    "stale_reading": "The reading is old.",
    "window_ended": "The window of this reading has already ended.",
    "whole_days": "Some usage has no minute detail, so whole days were counted at the edges of the window.",
    "unknown_time": "Some usage at the edges of the window has no known time and was left out.",
    "sources_behind": "Some installations were not collected up to the reading.",
    "unknown_provider": "Some recorded tokens belong to a model whose provider is unknown and were left out.",
    "this_installation_only": "Only this installation's usage is counted here. Main counts all of them.",
    "unpriced": "Some models have no known price, so there is no dollar figure.",
}


def reading_of(view, provider):
    """The weekly window of one account view: numbers and times only, never an account detail."""
    for bucket in view.get("buckets") or ():
        if bucket.get("id") == PROVIDERS[provider]:
            for window in bucket.get("windows") or ():
                if window.get("duration_minutes") == WEEK and window.get("used_percent") is not None:
                    return {"used_percent": window["used_percent"], "resets_at": window["resets_at"],
                            "observed_at": window["observed_at"]}, window["stale"]
    return None, False


def saved_readings(data_dir):
    """{provider: readings, oldest first}. A missing or damaged file only means nothing is remembered."""
    try:
        doc = json.loads((Path(data_dir) / "usage" / NAME).read_text())
    except (OSError, ValueError, RecursionError):
        doc = {}
    found = {}
    for provider in PROVIDERS:
        entries = doc.get(provider) if isinstance(doc, dict) else None
        found[provider] = [
            {key: entry.get(key) for key in ("used_percent", "resets_at", "observed_at")}
            for entry in (entries if isinstance(entries, list) else ())[-KEEP:]
            if isinstance(entry, dict) and number(entry.get("used_percent")) and entry["used_percent"] >= 0
            and timestamp(entry.get("observed_at")) and (entry.get("resets_at") is None or timestamp(entry["resets_at"]))]
    return found


def remember(data_dir, readings, current):
    """Add new readings. Several within a few minutes keep only the newest, so the file stays small."""
    changed = False
    for provider, reading in current.items():
        kept = readings[provider]
        if reading and (not kept or reading["observed_at"] > kept[-1]["observed_at"]):
            if len(kept) > 1 and reading["observed_at"] - kept[-2]["observed_at"] < SPACING:
                kept.pop()
            kept.append(reading)
            del kept[:-KEEP]
            changed = True
    if changed:
        try:
            path = Path(data_dir) / "usage" / NAME
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic(path, readings)
        except OSError:
            pass  # the live reading still answers this request


def paired(kept, complete_through):
    """The newest reading that all collected usage reaches, within the latest reading's window."""
    latest = kept[-1]
    for reading in reversed(kept):
        same = reading["resets_at"] and latest["resets_at"] and abs(reading["resets_at"] - latest["resets_at"]) < SAME_WINDOW
        if same and reading["observed_at"] <= complete_through:
            return reading
    return latest


def window_start(reading):
    """The window's first minute. Reported reset times wander by seconds around it."""
    return round(reading["resets_at"] / 60) * 60 - WEEK * 60 if reading["resets_at"] else None


def local_time(at):
    return datetime.fromtimestamp(at, ZONE).strftime(FORMAT)


def recorded_usage(source, provider, begin, stop, now):
    """(tokens per column, Cost, reasons) of one provider in [begin, stop)."""
    report = source.report(Range(begin=local_time(begin), stop=local_time(stop), bucket=1440, now=now))
    providers = {key: doc["provider"] for key, doc in source.models.items()}
    providers.update((key, name[0]) for key, name in getattr(source, "names", {}).items())
    providers.update((model_id(name, ""), name) for name in PROVIDERS)
    amounts, cost, reasons = [0] * 4, Cost(), []
    for (_, _, _, _, model, _), values, part in report.rows():
        if providers.get(model) == provider:
            amounts = [a + b for a, b in zip(amounts, values)]
            cost.merge(part)
        elif tokens(values) and model not in providers and "unknown_provider" not in reasons:
            reasons.append("unknown_provider")
    if report.whole_days:
        reasons.append("whole_days")
    if any(not item["included"] for item in report.untimed):
        reasons.append("unknown_time")
    return amounts, cost, reasons


def scaled(value, percent):
    return None if value is None else value * 100 / percent


def describe(source, provider, kept, live, stale, now, scope):
    result = {"provider": provider, "state": "unavailable", "used_percent": None, "resets_at": None, "window_start": None,
              "window_minutes": WEEK, "observed_at": None, "age_seconds": None, "recorded": None}
    estimate = {"status": "unavailable", "tokens": None, **dict.fromkeys(FIGURES), "best_assumed": False,
                "reading_at": None, "reading_percent": None}
    blocking, rough = [], []
    if not kept:
        return {**result, "estimate": {**estimate, "reasons": reasons_of(["no_reading"])}}
    latest = kept[-1]
    result.update(latest, state=("stale" if stale else "available") if live else "last_known",
                  window_start=window_start(latest), age_seconds=max(0, round(now - latest["observed_at"])))
    complete = source.last_complete()
    reading = paired(kept, complete)
    begin, percent = window_start(reading), reading["used_percent"]
    estimate.update(reading_at=reading["observed_at"], reading_percent=percent)
    if begin is None:
        blocking.append("no_reset_time")
    else:
        stop = min(reading["observed_at"], reading["resets_at"])
        first = max(begin, epoch(base.START_DAY))
        if begin < epoch(base.START_DAY):
            blocking.append("before_statistics")
        amounts, cost, notes = [0] * 4, Cost(), []
        if stop - first >= 60:
            amounts, cost, notes = recorded_usage(source, provider, first, stop, now)
        rough += notes
        figures = cost.view()
        result["recorded"] = {"from": first, "to": stop, "tokens": sum(amounts), **dict(zip(TOKEN_COLUMNS, amounts)),
                              **{key: figures[key] for key in (*FIGURES, "best_assumed", "assumed")}}
        if not sum(amounts):
            blocking.append("nothing_recorded")
    if percent < MINIMUM_PERCENT:
        blocking.append("percent_too_low")
    elif percent < ROUGH_PERCENT:
        rough.append("percent_low")
    if latest["resets_at"] and latest["resets_at"] <= now:
        rough.append("window_ended")
    elif not live or stale:
        rough.append("stale_reading")
    if source.partial or complete < reading["observed_at"] - BEHIND:
        rough.append("sources_behind")
    if scope == "local":
        rough.append("this_installation_only")
    if not blocking:
        recorded = result["recorded"]
        estimate.update(status="rough" if rough else "ok", tokens=round(scaled(recorded["tokens"], percent)),
                        best_assumed=recorded["best_assumed"], **{key: scaled(recorded[key], percent) for key in FIGURES})
        if recorded["usd_low"] is None:
            rough.append("unpriced")
    return {**result, "estimate": {**estimate, "reasons": reasons_of(blocking + rough)}}


def reasons_of(codes):
    return [{"code": code, "text": REASONS[code]} for code in dict.fromkeys(codes)]


def weekly_view(data_dir, source, views, now, scope):
    """`source` is one open usage reading, `views` the account views by provider process name."""
    found = {provider: reading_of(views.get(name) or {}, provider) for provider, name in PROVIDERS.items()}
    readings = saved_readings(data_dir)
    remember(data_dir, readings, {provider: reading for provider, (reading, _) in found.items()})
    return {"version": 1, "as_of": now, "scope": scope, "notice": NOTICE, "providers": {
        provider: describe(source, provider, readings[provider], reading is not None, stale, now, scope)
        for provider, (reading, stale) in found.items()}}
