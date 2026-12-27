"""Token counts of single provider requests from the session logs of Claude Code (projects/**/*.jsonl of a Claude directory)
and Codex (sessions/**/*.jsonl of a Codex directory).

Only an answer's session and message ID, model, time and token counts leave this module. A line's text is never kept."""

import json
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path

from .emergency_repair import codex_logs, codex_requests
from .usage_base import count, detail_floor, epoch, model_name
from .usage_protocol import MAX_NUM, array, decode, encode, fields, number, require

VERSION = 1
SESSION = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
CODEX_LOG = re.compile(rf"rollout-.*-({SESSION.pattern})\.jsonl")
MESSAGE = re.compile(r"[A-Za-z0-9_-]{1,128}")
LINE_BYTES = 32 * 1024 * 1024
MAX_REQUESTS = 400_000
DOCUMENT_BYTES = 128 * 1024 * 1024


class LogLimit(ValueError):
    """More requests or time than one reading may take."""


def request_of(line):
    """((session, message), (model, time, fresh, read, written, 5-minute, 1-hour, output)) of an answer's line, or None."""
    if b'"assistant"' not in line or b'"usage"' not in line:
        return None  # most text, such as prompts and tool results, is not even parsed
    try:
        event = json.loads(line)
        message = event["message"]
        usage, session, identity = message["usage"], event["sessionId"], message["id"]
        at = int(datetime.fromisoformat(event["timestamp"]).timestamp())
        model = model_name(message["model"])
        if event["type"] != "assistant" or not SESSION.fullmatch(session) or not MESSAGE.fullmatch(identity) or not model:
            return None
        lifetimes = usage.get("cache_creation")
        lifetimes = lifetimes if isinstance(lifetimes, dict) else {}
        counts = [count(value) for value in (
            usage.get("input_tokens"), usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens"),
            lifetimes.get("ephemeral_5m_input_tokens"), lifetimes.get("ephemeral_1h_input_tokens"), usage.get("output_tokens"))]
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return None
    return ((session, identity), (model, at, *counts)) if 0 < at and max(counts) <= MAX_NUM else None


def collect(found, request):
    """Add one request. Its repeated lines count once, with the largest counts and the earliest time."""
    key, (model, at, *counts) = request
    if old := found.get(key):
        model, at, counts = old[0], min(at, old[1]), map(max, counts, old[2:])
    found[key] = (model, at, *counts)
    if len(found) > MAX_REQUESTS:
        raise LogLimit("Too many requests in these logs")


def log_files(root, sessions=None):
    """Session logs below a Claude or Codex directory, optionally only those that can hold one of the given sessions."""
    for path in codex_logs(root):
        if (name := CODEX_LOG.fullmatch(path.name)) and (sessions is None or name[1] in sessions):
            yield path
    projects = Path(root) / "projects"
    for path in sorted(projects.rglob("*.jsonl")):
        # PROJECT/SESSION.jsonl and PROJECT/SESSION/subagents/*.jsonl. Older sub-agent logs carry no session in their name.
        name = Path(path.relative_to(projects).parts[1:2][0]).stem if path.parent != projects else ""
        if sessions is None or name in sessions or name.startswith("agent-"):
            yield path


def opened(path):
    """A binary stream and its (size, change time). Only a regular file: a log directory belongs to somebody else."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise OSError("Not a regular file")
    return os.fdopen(descriptor, "rb"), info


def read_log(path, stream, found, since, sessions=None, deadline=None):
    if name := CODEX_LOG.fullmatch(path.name):
        try:
            requests = codex_requests(stream, deadline)
        except TimeoutError as error:
            raise LogLimit("Reading the logs took too long") from error
        for at, model, fresh, read, output, total in requests:
            if at >= since and model_name(model) and max(fresh, read, output, total) <= MAX_NUM:
                # The counter only grows, so it names the request within its session.
                collect(found, ((name[1], f"t{total}"), (model, int(at), fresh, read, 0, 0, 0, output)))
        return
    while line := stream.readline(LINE_BYTES):
        if deadline and time.monotonic() > deadline:
            raise LogLimit("Reading the logs took too long")
        if (request := request_of(line)) and request[1][1] >= since and (sessions is None or request[0][0] in sessions):
            collect(found, request)


def extract(roots, now):
    """Every request in the logs of these directories since the statistics or their minute detail began."""
    found, since, files = {}, epoch(detail_floor(now)), 0
    for root in roots:
        for path in log_files(root):
            try:
                stream, info = opened(path)
                with stream:
                    if info.st_mtime >= since:
                        read_log(path, stream, found, since)
                        files += 1
            except OSError:
                continue
    return encode({"version": VERSION, "requests": [[*key, *values] for key, values in sorted(found.items())]}), files


def accept(raw):
    """Validate extract()'s output: {(session, message): (model, time, *counts)}."""
    doc = decode(raw, DOCUMENT_BYTES)
    fields(doc, {"version", "requests"})
    require(doc["version"] == VERSION)
    found = {}
    for row in array(doc["requests"], MAX_REQUESTS):
        require(type(row) is list and len(row) == 10)
        session, message, model, at, *counts = row
        require(type(session) is str and SESSION.fullmatch(session) and type(message) is str and MESSAGE.fullmatch(message)
                and model_name(model))
        collect(found, ((session, message), (model, number(at, 1, 253402286399), *map(number, counts))))
    return found
