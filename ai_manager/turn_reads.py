"""Exact repeats of a manager's repository read inside one turn answer with a short reference.

The read itself always runs, with every check before it: only its fresh result is compared with what the same call
already gave this turn. In any doubt the full result goes out again:
- another turn, project, task, folder, path, query or page, a changed result, or a call that failed in between;
- a provider report that it compacted or cleared its context (TurnEvents), or an earlier result older than MAX_AGE;
- the call right after a reference. That makes "repeat the call" a sure way to the full text, without a new option.
"""

import asyncio
import hashlib
import json
import time

from .token_diagnostics import estimate

MAX_AGE = 300  # seconds; a provider may silently clear old tool results once its prompt cache expired (5 minutes)
MAX_CHARS = 40000  # a longer reply may be shortened by the provider, so the model may never have had all of it
MIN_SAVING = 200  # estimated tokens; less is not worth the risk of a second call
NOTE = "Read again now: same as the full result this call gave earlier in this turn. Repeat the call for the full text."


def context_changed(event):
    """A provider notification after which earlier tool results may be gone from the model's context."""
    item = (event.get("params") or {}).get("item")
    return event.get("method") == "thread/compacted" or (
        isinstance(item, dict) and item.get("type") == "contextCompaction")


class TurnReads:
    def __init__(self):
        self.given = {}  # call: (digest, time) of a full result that is still expected in the model's context

    def forget(self):
        self.given.clear()

    def reply(self, call, read):
        key = json.dumps(call)
        earlier = self.given.pop(key, None)  # so a failing read, and the call after a reference, start afresh
        result = read()
        text = json.dumps(result)  # as the provider transport sends it (codex.py)
        if len(text) > MAX_CHARS:
            return result
        digest, now = hashlib.sha256(text.encode()).hexdigest(), time.monotonic()
        if earlier and earlier[0] == digest and now - earlier[1] <= MAX_AGE:
            reference = {**{name: result[name] for name in ("path", "query", "next_offset") if name in result},
                         "unchanged": NOTE}
            if estimate(text) - estimate(json.dumps(reference)) >= MIN_SAVING:
                return reference
        self.given[key] = digest, now
        return result


class TurnEvents(asyncio.Queue):
    """A turn's event queue. It sees a compaction as it arrives, before any later tool call is handled."""

    def __init__(self, reads):
        super().__init__()
        self.reads = reads

    def put_nowait(self, event):
        if context_changed(event):
            self.reads.forget()
        super().put_nowait(event)
