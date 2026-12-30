"""Best-effort local diagnostics for application turns. The usage ledger does not read this store."""

import argparse
import asyncio
import json
import logging
import re
import sqlite3
from collections import deque
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from weakref import WeakKeyDictionary

from .usage_base import obj

KEPT = 512
PENDING = 32
TEXT_LIMIT = 128 * 1024
TOOL_LIMIT = 64
SCHEMA_VERSION = 1
FIELDS = ("input", "cached", "uncached", "cache_write", "fresh", "output")
CLAUDE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
EMPTY = dict.fromkeys(FIELDS)
active = ContextVar("token_diagnostics", default=None)
writers = WeakKeyDictionary()
lexemes = re.compile(r"\w+|[^\w\s]+|\s+")


def number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def add(*values):
    return sum(values) if None not in values else None


def subtract(value, baseline):
    return value - baseline if value is not None and baseline is not None and value >= baseline else None


def codex_counts(raw):
    raw = obj(raw)
    total, cached, output = (number(raw.get(key)) for key in ("inputTokens", "cachedInputTokens", "outputTokens"))
    return {**EMPTY, "input": total, "cached": cached, "uncached": subtract(total, cached), "output": output}


def claude_counts(raw):
    fresh, cached, write, output = (number(obj(raw).get(key)) for key in CLAUDE_FIELDS)
    return dict(zip(FIELDS, (add(fresh, cached, write), cached, add(fresh, write), write, fresh, output)))


def estimate(text):
    """Split into lexical units and approximate subwords by UTF-8 length. No model vocabulary is required."""
    if len(text) > TEXT_LIMIT:
        return None
    return sum((len(part[0].encode("utf-8", errors="replace")) + 3) // 4 for part in lexemes.finditer(text))


def estimate_json(value, *, ascii_json):
    # Bound the tree walk and reject oversized strings before the JSON encoder can expand them.
    remaining = TEXT_LIMIT

    def visit(part, depth=0):
        nonlocal remaining
        remaining -= 1 + (len(part) if isinstance(part, str) else 0)
        if remaining < 0 or depth > 32:
            raise ValueError
        if isinstance(part, dict):
            for key, item in part.items():
                visit(key, depth + 1)
                visit(item, depth + 1)
        elif isinstance(part, (list, tuple)):
            for item in part:
                visit(item, depth + 1)

    try:
        visit(value)
        return estimate(json.dumps(value, ensure_ascii=ascii_json, separators=(", ", ": ") if ascii_json else (",", ":")))
    except (ValueError, TypeError, RecursionError):
        return None


def setup(instructions, tools, reused):
    """The application supplied these to thread configuration. Record tool schemas only when sent."""
    tools_estimate = estimate_json(tools, ascii_json=True) if tools and not reused else 0
    return {
        "native_thread_reused": reused,
        "harness_instructions_estimate": estimate(instructions),
        "tool_schemas_estimate": None if reused else tools_estimate,
    }


def components(role, prompt, inputs):
    context = obj(prompt.get("context", prompt.get("context_updates")))
    history = prompt.get("conversation_history")
    instructions = {key: context[key] for key in ("instructions", "shared_instructions") if context.get(key)}
    if project_instructions := obj(prompt.get("project")).get("instructions"):
        instructions["project"] = project_instructions
    topics = obj(obj(context.get("wiki")).get("reference_data")).get("topics")
    estimates = {
        "prompt_instructions": instructions or None, "memory": context.get("chat_memory"),
        "wiki_index": topics, "history": history,
    }
    return {
        "text_estimate": estimate(inputs[0]["text"]),
        **{key + "_estimate": estimate_json(value, ascii_json=role == "worker") if value else 0
           for key, value in estimates.items()},
        "replayed_messages": len(history) if isinstance(history, list) else 0,
        "image_inputs": len(inputs) - 1,
    }


class Turn:
    def __init__(self, path, execution, role, prompt, inputs, thread, context_selection):
        self.path, self.execution, self.role = path, execution, role
        selection = context_selection if context_selection == "full" or type(context_selection) is int else None
        self.application = {**thread, **components(role, prompt, inputs), "context_selection": selection}
        self.latest, self.native, self.cumulative = EMPTY, EMPTY, EMPTY
        self.baseline, self.watermark = {}, {}
        self.reports = 0
        self.attempts = {}
        self.tool_replies = self.tool_images = self.tool_estimate = self.tool_chars = 0
        self.tool_estimate_complete = True

    def codex(self, raw):
        latest, native = codex_counts(raw.get("last")), codex_counts(raw.get("total"))
        comparable = [key for key in FIELDS if native[key] is not None and key in self.watermark]
        if any(native[key] < self.watermark[key] for key in comparable):
            return  # a replay of an older thread snapshot
        if comparable and all(native[key] == self.watermark.get(key) for key in FIELDS):
            return
        self.reports += 1
        self.latest, self.native = latest, native
        for key in FIELDS:
            if native[key] is not None:
                self.watermark[key] = native[key]
            if self.reports == 1:
                self.baseline[key] = subtract(native[key], latest[key])
        # Include requests between observed reports without summing duplicate notifications.
        self.cumulative = {key: subtract(native[key], self.baseline.get(key)) for key in FIELDS}

    def claude(self, attempt, report):
        if type(attempt) is not int or attempt not in (1, 2):
            return
        found = self.attempts.setdefault(attempt, {})
        if type(report.get("session_reused")) is bool:
            found["session_reused"] = report["session_reused"]
        if "observed_messages" not in report:
            return
        found.update(
            latest_request=claude_counts(report.get("latest")),
            observed_request_total=claude_counts(report.get("observed")),
            main_run_result=claude_counts(report.get("run")),
            native_total=claude_counts(report.get("session")),
            observed_messages=number(report.get("observed_messages")),
            unidentified_reports=number(report.get("unidentified_reports")),
            attempt_finished=report.get("attempt_finished") is True,
        )

    def tool_reply(self, items):
        self.tool_replies += 1
        if self.tool_replies > TOOL_LIMIT:
            self.tool_estimate_complete = False
            return
        if len(items) > TOOL_LIMIT:
            self.tool_estimate_complete = False
        for item in items[:TOOL_LIMIT]:
            if item.get("type") == "inputImage":
                self.tool_images += 1
            elif isinstance(content := item.get("text"), str):
                self.tool_chars += len(content)
                if self.tool_chars <= TEXT_LIMIT:
                    self.tool_estimate += estimate(content)
                else:
                    self.tool_estimate_complete = False

    def finish(self, turn_id, provider, ended):
        if provider == "anthropic":
            attempts = [self.attempts[key] for key in sorted(self.attempts)]
            latest = attempts[-1] if attempts else {}
            metrics = {
                "latest_request": latest.get("latest_request", EMPTY), "native_total": latest.get("native_total", EMPTY),
                "attempts": attempts,
                "observed_request_total": {
                    key: add(*(attempt.get("observed_request_total", EMPTY)[key] for attempt in attempts))
                    if attempts else None for key in FIELDS
                },
            }
        else:
            metrics = {"latest_request": self.latest, "native_total": self.native,
                       "observed_turn_total": self.cumulative, "usage_updates": self.reports}
        data = {
            "schema_version": SCHEMA_VERSION, "provider": provider, "turn_completed_event": ended,
            "provider_overhead_tokens": None,
            "application": {**self.application, "tool_replies_observed": self.tool_replies,
                            "tool_reply_image_items_counted": self.tool_images,
                            "tool_reply_text_estimate": self.tool_estimate if self.tool_estimate_complete else None},
            **metrics,
        }
        loop = asyncio.get_running_loop()
        writer = writers.get(loop)
        if writer is None:
            writer = writers[loop] = Writer()
        writer.enqueue(self.path, (self.execution, turn_id, self.role, json.dumps(data)))


async def start(server, params, db, execution, role, prompt, thread, context_selection=None):
    """Attach metadata to this call without adding it to model input."""
    token = active.set(Turn(db.path, execution, role, prompt, params["input"], thread, context_selection))
    try:
        return await server.request("turn/start", params)
    finally:
        active.reset(token)


class Writer:
    def __init__(self):
        self.pending = deque(maxlen=PENDING)
        self.job = None

    def enqueue(self, path, values):
        self.pending.append((path, values))
        if not self.job or self.job.done():
            self.job = asyncio.create_task(self.drain())

    async def drain(self):
        try:
            while self.pending:
                path, values = self.pending.popleft()
                try:
                    await asyncio.to_thread(save, path, values)
                except (OSError, sqlite3.Error):
                    logging.getLogger(__name__).debug("Could not save token diagnostics")
        finally:
            self.job = None


def save(path, values):
    with closing(sqlite3.connect(path, timeout=.05)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("""INSERT INTO token_diagnostics(execution_id,turn_id,role,counts) VALUES(?,?,?,?)
            ON CONFLICT(execution_id,turn_id) DO UPDATE SET counts=excluded.counts""", values)
        conn.execute("""DELETE FROM token_diagnostics WHERE rowid <=
            (SELECT rowid FROM token_diagnostics ORDER BY rowid DESC LIMIT 1 OFFSET ?)""", (KEPT,))


def read(path, *, role, execution=None, limit=20):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
        rows = conn.execute("""SELECT execution_id,turn_id,counts FROM token_diagnostics
            WHERE role=? AND (? IS NULL OR execution_id=?) ORDER BY rowid DESC LIMIT ?""",
                            (role, execution, execution, max(1, min(limit, KEPT))))
        return [{"execution_id": eid, "turn_id": turn, "role": role, **json.loads(counts)} for eid, turn, counts in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--role", required=True, choices=("manager", "worker"))
    parser.add_argument("--execution")
    parser.add_argument("--limit", type=int, default=20)
    options = parser.parse_args()
    try:
        rows = read(options.db, role=options.role, execution=options.execution, limit=options.limit)
    except sqlite3.Error as error:
        parser.exit(1, f"Could not read token diagnostics: {error}\n")
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
