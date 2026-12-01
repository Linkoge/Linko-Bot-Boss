"""Token usage per execution, read from the provider's usage report in `executions.usage`.

Values are exact when the provider reported usage; otherwise (nothing reported) they are estimated from text length
(about 4 characters per token) and marked `estimated`. No schema is involved: everything derives from existing columns."""

import json
import time

WINDOW = 24 * 3600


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
