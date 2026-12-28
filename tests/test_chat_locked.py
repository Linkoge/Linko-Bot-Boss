"""A locked database during a manager turn: short locks are retried, long ones end the turn plainly, and the usage of a
stopped turn is read from its session log once."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from fake_codex import FakeServer
from test_minimal_flow import system as system_fixture
from test_usage_details import log_line, raw

from ai_manager import chat as chat_module
from ai_manager import db as database
from ai_manager import usage_base
from ai_manager.usage_recovery import recover
from ai_manager.usage_summary import Capture, maintain

system = system_fixture
MODEL = "claude-opus-5-5"
THREAD = "00000000-0000-4000-8000-000000000001"
FIRST = {"inputTokens": 1000, "cachedInputTokens": 600, "cacheCreationInputTokens": 0, "outputTokens": 50, "totalTokens": 1050}
# What the log holds: the request of that report, and one made after it: (fresh, read, 5-minute, 1-hour, output).
LOGGED = [(400, 600, 0, 0, 50), (300, 2000, 0, 100, 700)]


class Server(FakeServer):
    """Starts a turn and leaves its events to the test."""

    def __init__(self, settings):
        super().__init__(settings)
        self.catalog[0]["model"] = MODEL
        self.started, self.interrupted = asyncio.Event(), []
        self.on_start = None

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        return thread_id or THREAD

    async def request(self, method, params, timeout=30):
        if method == "turn/interrupt":
            self.interrupted.append(params["turnId"])
        if method != "turn/start":
            return {}
        self.prompts.append(params["input"][0]["text"])
        if self.on_start:
            self.on_start()
        self.started.set()
        return {"turn": {"id": "turn-1"}}

    def emit(self, method, **params):
        self.queues[THREAD].put_nowait({"method": method, "params": {"threadId": THREAD, **params}})

    def answer(self):
        self.emit("turn/started", usageAttempt=1, turn={"id": "turn-1"})
        self.emit("item/agentMessage/delta", turnId="turn-1", delta="The answer")
        self.report()

    def report(self):
        self.emit("thread/tokenUsage/updated", turnId="turn-1", tokenUsage={
            "total": FIRST, "last": FIRST, "modelUsage": {MODEL: FIRST}, "runCumulative": True, "usageAttempt": 1,
            "accountingProvider": "anthropic", "accountingModel": MODEL})


class Lock:
    """Another writer that holds the database."""

    def __init__(self, path):
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)

    def take(self):
        self.conn.execute("BEGIN IMMEDIATE")

    def release(self):
        self.conn.execute("ROLLBACK")


@pytest.fixture
def turn(system, monkeypatch, tmp_path):
    db, registry, chat, settings = system
    monkeypatch.setattr(database, "ATTEMPT_SECONDS", .05)
    monkeypatch.setattr(database, "PAUSE_SECONDS", .02)
    monkeypatch.setattr(database, "LOCK_SECONDS", 10)
    monkeypatch.setattr(usage_base, "START_DAY", 20200101)  # these turns run at the real time
    server = chat.server = Server(settings)
    project = registry.list()[0]["id"]
    lock = Lock(db.path)
    with closing(lock.conn):
        yield SimpleNamespace(db=db, chat=chat, server=server, lock=lock, project=project, settings=settings,
                              home=tmp_path / "claude")


async def submit(turn):
    accepted = await turn.chat.submit(turn.project, "A question")
    await asyncio.wait_for(turn.server.started.wait(), 5)
    return accepted["execution_id"]


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(.01)


async def ended(turn):
    await until(lambda: not turn.chat.jobs)


def row(turn, execution):
    return turn.db.one("SELECT * FROM executions WHERE id=?", (execution,))


def kinds(turn, execution, kind):
    return turn.db.all("SELECT * FROM events WHERE execution_id=? AND kind=?", (execution, kind))


def replies(turn):
    return turn.db.all("SELECT * FROM messages WHERE role='assistant'")


@pytest.mark.asyncio
async def test_a_short_lock_is_retried_and_nothing_is_saved_twice(turn):
    execution = await submit(turn)
    await until(lambda: row(turn, execution)["status"] == "running")
    turn.lock.take()
    turn.server.answer()
    turn.server.emit("turn/completed", turn={"id": "turn-1", "status": "completed"})
    await asyncio.sleep(.4)
    assert turn.chat.jobs and row(turn, execution)["output"] == ""  # still waiting for the database
    turn.lock.release()
    await ended(turn)
    saved = row(turn, execution)
    assert (saved["status"], saved["error"], saved["output"]) == ("completed", "", "The answer")
    assert [m["content"] for m in replies(turn)] == ["The answer"]
    for kind in ("chat.delta", "thread/tokenUsage/updated", "turn/completed", "chat.finished"):
        assert len(kinds(turn, execution, kind)) == 1, kind
    assert json.loads(saved["usage"])["turn"]["inputTokens"] == 1000  # counted once
    assert not turn.server.interrupted and len(turn.server.prompts) == 1


@pytest.mark.asyncio
async def test_a_lock_past_the_bound_stops_the_turn_with_a_plain_message(turn, monkeypatch):
    execution = await submit(turn)
    await until(lambda: row(turn, execution)["status"] == "running")
    turn.server.answer()
    await until(lambda: kinds(turn, execution, "thread/tokenUsage/updated"))
    monkeypatch.setattr(database, "LOCK_SECONDS", .2)
    turn.lock.take()
    turn.server.emit("item/agentMessage/delta", turnId="turn-1", delta=" and more")
    await ended(turn)  # both bounds passed: the outcome waits for the database, and the provider is stopped
    assert turn.server.interrupted == ["turn-1"] and execution in turn.chat.unsaved
    assert row(turn, execution)["finished_at"] is None
    turn.lock.release()
    await turn.chat.recover()
    await turn.chat.recover()
    saved = row(turn, execution)
    assert (saved["status"], saved["error"]) == ("failed", chat_module.BUSY_STOPPED)
    assert "locked" not in saved["error"]
    assert [(m["status"], m["content"]) for m in replies(turn)] == [("failed", "The answer and more")]  # also the text that was waiting
    assert len(kinds(turn, execution, "usage/incomplete")) == 1 == len(kinds(turn, execution, "chat.finished"))
    assert not turn.chat.unsaved and not turn.chat.jobs and len(turn.server.prompts) == 1


@pytest.mark.asyncio
async def test_a_lock_before_the_turn_starts_sends_nothing(turn, monkeypatch):
    monkeypatch.setattr(database, "LOCK_SECONDS", .2)
    real = chat_module.launching

    def locked_launch(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(chat_module, "launching", locked_launch)
    accepted = await turn.chat.submit(turn.project, "A question")
    await ended(turn)
    monkeypatch.setattr(chat_module, "launching", real)
    saved = row(turn, accepted["execution_id"])
    assert (saved["status"], saved["error"]) == ("failed", chat_module.BUSY_UNSENT)
    assert not turn.server.prompts and not turn.server.interrupted
    assert not kinds(turn, accepted["execution_id"], "usage/incomplete")


async def stopped_turn(turn, monkeypatch, *, lock_start=False):
    """A turn stopped by a lock after its first report, or already at the write of its start."""
    if lock_start:
        monkeypatch.setattr(database, "LOCK_SECONDS", .2)
        turn.server.on_start = turn.lock.take
    execution = await submit(turn)
    if not lock_start:
        await until(lambda: row(turn, execution)["status"] == "running")
        turn.server.answer()
        await until(lambda: kinds(turn, execution, "thread/tokenUsage/updated"))
        monkeypatch.setattr(database, "LOCK_SECONDS", .2)
        turn.lock.take()
        turn.server.report()
    await ended(turn)
    turn.lock.release()
    await turn.chat.recover()
    assert row(turn, execution)["error"] == chat_module.BUSY_STOPPED
    return execution


def usage(path):
    """(fresh, cache read, cache write, output, turns without usage) of the manager."""
    total = [0] * 5
    for key, values in Capture(path).daily().items():
        if key[3] == 1:
            total = [a + b for a, b in zip(total, (*values[:4], values[usage_base.VALUES.index("missing_usage")]))]
    return total


def log(turn, requests):
    """The session log as Claude writes it, with requests made just now, during the turn."""
    path = turn.home / "projects" / "-workspace" / f"{THREAD}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = time.time()
    path.write_text("".join(log_line(THREAD, f"msg_{number}", at + number, raw(*request), MODEL) + "\n"
                            for number, request in enumerate(requests)))


@pytest.mark.asyncio
async def test_a_stopped_turns_usage_comes_from_its_log_exactly_once(turn, monkeypatch):
    await stopped_turn(turn, monkeypatch)
    path, now = turn.settings.data_dir, time.time() + 90
    assert usage(path) == [400, 600, 0, 50, 1]  # what was saved before the lock, and the gap
    log(turn, LOGGED)
    recover(path, now, roots=[turn.home])
    complete = [700, 2600, 100, 750, 0]
    assert usage(path) == complete
    for later in (now, now + 86400):
        recover(path, later, roots=[turn.home])
        maintain(path, later)
        assert usage(path) == complete
    maintain(path, now + 5 * 86400)  # its day is folded into the ledger
    recover(path, now + 5 * 86400, roots=[turn.home])
    assert usage(path) == complete


@pytest.mark.asyncio
async def test_a_turn_stopped_before_any_report_is_a_gap_until_its_log_is_read(turn, monkeypatch):
    await stopped_turn(turn, monkeypatch, lock_start=True)
    path = turn.settings.data_dir
    assert usage(path) == [0, 0, 0, 0, 1]
    log(turn, LOGGED)
    recover(path, time.time() + 90, roots=[turn.home])
    assert usage(path) == [700, 2600, 100, 750, 0]


@pytest.mark.asyncio
async def test_a_log_that_holds_no_more_than_the_reports_adds_nothing(turn, monkeypatch):
    await stopped_turn(turn, monkeypatch)
    path = turn.settings.data_dir
    log(turn, LOGGED[:1])
    recover(path, time.time() + 90, roots=[turn.home])
    assert usage(path) == [400, 600, 0, 50, 0]

