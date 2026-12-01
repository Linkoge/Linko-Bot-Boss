"""Token usage per execution, read from the provider's usage report in `executions.usage`.

Values are exact when the provider reported usage; otherwise (nothing reported) they are estimated from text length
(about 4 characters per token) and marked `estimated`. No schema is involved: everything derives from existing columns."""

import json
import time

WINDOW = 24 * 3600

# Estimated API-equivalent prices in US dollars per 1M tokens, by model family (matched by name, e.g. claude-opus-5-5).
# EDIT HERE when prices change. Opus 5.5 is the confirmed table; the Sonnet and Haiku rows are only editable defaults.
# Columns: input, output, cache write (5 minute), cache write (1 hour), cache read.
PRICES = {
    "opus": {"input": 4.0, "output": 20.0, "cache_write_5m": 5.0, "cache_write_1h": 8.0, "cache_read": 0.20},
    "sonnet": {"input": 3.0, "output": 15.0, "cache_write_5m": 3.75, "cache_write_1h": 6.0, "cache_read": 0.30},  # default, check
    "haiku": {"input": 1.0, "output": 5.0, "cache_write_5m": 1.25, "cache_write_1h": 2.0, "cache_read": 0.10},  # default, check
}
CACHE_WRITE = "cache_write_1h"  # workers run with the 1-hour prompt cache (ENABLE_PROMPT_CACHING_1H)


def _num(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def counts(usage):
    """(input, output, cache_read, cache_write) from a stored usage JSON, or None when none was reported."""
    try:
        data = json.loads(usage or "{}") or {}
    except ValueError:
        return None
    turn = data.get("turn") or data.get("last") or {}
    if not isinstance(turn, dict) or not turn:
        return None
    values = (_num(turn.get("inputTokens")), _num(turn.get("outputTokens")),
              _num(turn.get("cachedInputTokens")), _num(turn.get("cacheCreationInputTokens")))
    return values if any(values) else None


def summarize(row):
    """{'input','output','cache_read','cache_write','estimated','model'} for one executions row."""
    found = counts(row.get("usage"))
    estimated = found is None
    if estimated:  # *_chars: lengths computed in SQL, so archived (compressed) text is never inflated for an estimate
        chars = [next((row[n] for n in (k + "_chars", k + "_len") if row.get(n) is not None), None) for k in ("input", "output")]
        chars = [c if c is not None else len(row.get(k) or "") for c, k in zip(chars, ("input", "output"))]
        found = (chars[0] // 4, chars[1] // 4, 0, 0)
    return dict(zip(("input", "output", "cache_read", "cache_write"), found)) | {
        "estimated": estimated, "model": row.get("model") or ""}


def short(n):
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def line(summary):
    """One short human line, e.g. '12.3k in / 1.2k out (cache 8.0k read, 2.0k write), claude-opus-5-5'."""
    cache = [f"{short(summary[k])} {name}" for k, name in (("cache_read", "read"), ("cache_write", "write")) if summary[k]]
    text = f"{short(summary['input'])} in / {short(summary['output'])} out"
    if cache:
        text += f" (cache {', '.join(cache)})"
    if summary["model"]:
        text += f", {summary['model']}"
    return ("~" if summary["estimated"] else "") + text + (" (estimated)" if summary["estimated"] else "")


def task_line(db, task_id):
    """Combined line for every execution of a task ('' when it has none)."""
    rows = db.all("SELECT usage,length(input) AS input_chars,length(output) AS output_chars,model FROM executions "
                  "WHERE task_id=?", (task_id,))
    return combined(rows)


def combined(rows):
    if not rows:
        return ""
    parts = [summarize(r) for r in rows]
    # A run that made no model turn (a merge-wait retry) reports nothing: it must not mark the exact figures estimated.
    real = [p for p in parts if not (p["estimated"] and not (p["input"] or p["output"]))]
    parts = real or parts
    total = {k: sum(p[k] for p in parts) for k in ("input", "output", "cache_read", "cache_write")}
    models = list(dict.fromkeys(p["model"] for p in parts if p["model"]))
    return line(total | {"estimated": any(p["estimated"] for p in parts), "model": ", ".join(models)})


def day_total(db, now=None):
    """Tokens (input+output) across every execution that started in the last 24 hours, and whether any is estimated."""
    rows = db.all("SELECT usage,input,output,model FROM executions WHERE started_at>?", ((now or time.time()) - WINDOW,))
    parts = [summarize(r) for r in rows]
    return {"tokens": sum(p["input"] + p["output"] for p in parts), "executions": len(parts),
            "estimated": any(p["estimated"] for p in parts)}


def price_for(model):
    """The PRICES row of a model name, or None for a model without a price (for example a Codex model)."""
    name = (model or "").lower()
    return next((row for family, row in PRICES.items() if family in name), None)


def cost(summary):
    """Estimated dollars for one summarize() result, or None when its model has no price. `input` includes the cached
    tokens (the provider's total), so the fresh input is what is left after the cache read and write counts."""
    row = price_for(summary["model"])
    if not row:
        return None
    fresh = max(0, summary["input"] - summary["cache_read"] - summary["cache_write"])
    return (fresh * row["input"] + summary["output"] * row["output"] + summary["cache_write"] * row[CACHE_WRITE]
            + summary["cache_read"] * row["cache_read"]) / 1_000_000


def money(amount):
    return "<$0.01" if amount < 0.01 else f"${amount:.2f}"


def cost_line(rows):
    """One short line for executions rows ('' when no model has a price): an estimate, never a bill."""
    parts = [summarize(r) for r in rows]
    parts = [p for p in parts if not (p["estimated"] and not (p["input"] or p["output"]))]  # a run with no model turn
    priced = [(cost(p), p["estimated"]) for p in parts if price_for(p["model"])]
    if not priced:
        return ""
    partial = "+" if len(priced) < len(parts) else ""
    guess = " from estimated tokens" if any(e for _, e in priced) else ""
    return f"Estimated cost ~{money(sum(c for c, _ in priced))}{partial} (API-equivalent{guess})"


def task_cost(db, task_id):
    return cost_line(db.all("SELECT usage,length(input) AS input_chars,length(output) AS output_chars,model FROM executions "
                            "WHERE task_id=?", (task_id,)))
