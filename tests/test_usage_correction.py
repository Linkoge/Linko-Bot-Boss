"""The one-time correction of recorded sessions, on databases as the application really writes them."""

import json
import logging
import sys
import time

import pytest
from test_claude_provider import run_turn
from test_usage_details import HAIKU, OPUS, SECRET, by_measure, session
from test_usage_minutes import NOW, add_event, config_for, remote_pull
from test_usage_sessions import (
    LATER,
    TURNS,
    claude_usage,
    codex_log,
    counts_of,
    earlier_session,
    earlier_turn,
    helper_report,
    plus,
    receipt,
    total_of,
    upgrade,
)
from test_usage_sync import PROVIDER_DOCS

from ai_manager import usage_correction as correction
from ai_manager import usage_ledger, usage_sync
from ai_manager.codex import TurnUsage
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.providers import ClaudeServer
from ai_manager.usage_base import epoch, model_id
from ai_manager.usage_correction import CORRECTED_KEY, FIRST_KEY, Session
from ai_manager.usage_logs import extract
from ai_manager.usage_recovery import import_requests
from ai_manager.usage_summary import Capture, maintain, repair_attempts

BIG = [90, 4_000_000, 60_000, 241_175]  # what a long run really used, sub-agents and compaction included
SEEN = [80, 3_900_000, 60_000, 1_215]  # its messages: old reports hold an output count from before each answer was written
STOPPED = [4, 50_000, 9_000, 3]
SMALL = [7, 80_000, 500, 900]


def dump(db):
    return (db.all("SELECT seq,payload FROM events ORDER BY seq"), db.all("SELECT id,usage FROM executions ORDER BY id"))


def state_of(db):
    return db.setting(CORRECTED_KEY)


def reopened(path):
    return Database(path / "manager.sqlite3")


class Recorder:
    """Stores what the host sends as Core and Chat do. An execution can hold several turns."""

    def __init__(self, path, at=202612271000):
        self.db, self.at = Database(path / "manager.sqlite3"), epoch(at)

    def execution(self, name, thread, model=HAIKU, agent="manager"):
        self.db.run("""INSERT INTO executions(id,agent_id,thread_id,model,status,started_at,finished_at) VALUES(?,?,?,?,'completed',?,?)""",
                    (name, agent, thread, model, self.at, self.at + 500))

    def turn(self, name, events, turn=None):
        usage = TurnUsage()
        with self.db.transaction() as conn:
            for method, params in events:
                self.at += 5
                if method == "thread/tokenUsage/updated":
                    turn = turn or params.get("turnId")
                    conn.execute("UPDATE executions SET usage=? WHERE id=?", (json.dumps(usage.record(params["tokenUsage"])), name))
                add_event(conn, method, self.at, params, execution=name)
            conn.execute("UPDATE executions SET turn_id=?,finished_at=? WHERE id=?", (turn, self.at, name))
        self.at += 60


# -- events of the real host ----------------------------------------------------------------------------------------------

# Like Claude Code 2.1: a counter that is saved with the session, and messages whose first report has no real output count.
CLI = '''#!{python}
import json, os, pathlib, sys
args, words = sys.argv[1:], sys.stdin.read().split()
session = args[args.index('--resume' if '--resume' in args else '--session-id') + 1]
store = pathlib.Path({store!r}) / session
counter = json.loads(store.read_text()) if store.exists() else {{}}
NAMES = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')
def out(event):
    print(json.dumps(event), flush=True)
def refused(text, status):
    out({{'type': 'assistant', 'message': {{'id': words[1] + text[:2], 'model': '<synthetic>', 'content': [], 'usage': dict.fromkeys(NAMES, 0)}}}})
    out({{'type': 'result', 'is_error': True, 'api_error_status': status, 'result': text, 'usage': dict.fromkeys(NAMES, 0), 'modelUsage': counter}})
    sys.exit(1)
out({{'type': 'system', 'subtype': 'init', 'session_id': session, 'model': {model!r}}})
if 'limit' in words:
    out({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 4102444800}}}})
    sys.exit(1)
if 'login' in words and not store.with_suffix('.login').exists():
    store.with_suffix('.login').touch()
    refused('OAuth session expired', 401)
size = int(words[0])
for number in range(2):
    counts = (size, 1000 * size, 10 * size, 1)
    out({{'type': 'assistant', 'message': {{'id': f'{{words[1]}}-{{number}}', 'model': {model!r}, 'content': [], 'usage': dict(zip(NAMES, counts))}}}})
    total = counter.setdefault({model!r}, dict.fromkeys(('inputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens', 'outputTokens'), 0))
    for field, value in zip(total, (*counts[:3], 500 * size)):
        total[field] += value
    if 'killed' in words:
        os._exit(9)
total['cacheReadInputTokens'] += 7000  # hidden: compaction appears in no message
total['outputTokens'] += 300
store.write_text(json.dumps(counter))
out({{'type': 'result', 'subtype': 'success', 'result': 'ok', 'session_id': session, 'usage': {{'input_tokens': size}}, 'modelUsage': counter}})
'''


def used(size):
    return [2 * size, 2000 * size + 7000, 20 * size, 1000 * size + 300]


async def host_turns(path, prompts):
    """[[(method, params)] of each prompt] in one session of the real host, each like after a restart."""
    (path / "store").mkdir()
    fake = path / "claude"
    fake.write_text(CLI.format(python=sys.executable, store=str(path / "store"), model=HAIKU))
    fake.chmod(0o700)
    settings, thread, found = Settings(data_dir=path / "host", claude_bin=str(fake)), None, []
    settings.prepare()
    for prompt in prompts:
        server = ClaudeServer(settings, native=True)
        try:
            await server.start()
            thread = await server.thread(path, "x", thread, HAIKU)
            _, events = await run_turn(server, thread, prompt)
        finally:
            await server.close()
        found.append([(event["method"], event["params"]) for event in events])
    return thread, found


def as_before(events):
    """The host's reports as versions before the rule wrote them: the whole counter, and no details of its requests."""
    for method, params in events:
        if method == "thread/tokenUsage/updated" and (usage := params["tokenUsage"]).pop("requests", None) is not None:
            if usage.get("final") and (total := usage.pop("sessionUsage")) is not None:
                counts = counts_of(plus([0] * 4, *total.values()))
                usage.update(total=counts, last=counts, modelUsage={name: counts_of(part) for name, part in total.items()})
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("prompts,expected", [
    (["3 a", "5 b"], plus(used(3), used(5))),
    (["3 a login", "5 b"], plus(used(3), used(5))),
    (["3 a limit", "3 b", "5 c limit", "5 d"], plus(used(3), used(5))),
    (["3 a", "5 b login", "7 c"], plus(used(3), used(5), used(7))),
    (["9 a killed", "3 b", "5 c"], plus([9, 9000, 90, 1], used(3), used(5))),
    (["3 a", "9 b killed", "5 c"], plus([9, 9000, 90, 1], used(3), used(5)))])
@pytest.mark.parametrize("upgraded", [0, 1, 9])  # the prompt from which the host already kept the counter itself
async def test_the_hosts_own_events_total_exactly_what_the_session_used(tmp_path, prompts, expected, upgraded):
    thread, turns = await host_turns(tmp_path, prompts)
    record = Recorder(tmp_path / "data")
    for number, events in enumerate(turns):
        kinds = [method for method, _ in events]
        assert kinds[0] == "turn/started" and events[0][1].keys() == {"threadId", "usageAttempt", "turn"}
        record.execution(f"e{number}", thread)
        record.turn(f"e{number}", as_before(events) if number < upgraded else events)
    db = upgrade(tmp_path / "data")
    assert state_of(db)["skipped"] == {}
    found = total_of(tmp_path / "data")
    if upgraded == 9 or "killed" not in " ".join(prompts):
        assert found == expected
    else:  # the host itself counts the messages after a run that was stopped, whose output it knows
        assert found[0] == expected[0] and expected[1] - 7000 <= found[1] <= expected[1]


# -- the rule for a recorded session ------------------------------------------------------------------------------------------

def running(own, attempt=1, **more):
    return {"total": counts_of(own), "last": counts_of(own), "modelUsage": {HAIKU: counts_of(own)}, "runCumulative": True,
            "accountingProvider": "anthropic", "accountingModel": HAIKU, **({"usageAttempt": attempt} if attempt else {}), **more}


def final(total, attempt=1, model=HAIKU, **more):
    return {**running(total, attempt), "modelUsage": {model: counts_of(total)} if any(total) else {}, "final": True, **more}


def replay(*events, at=epoch(202612271000)):
    """The usage per final report after [(turn, attempt, usage)]."""
    found, kept = Session(), []
    for number, (turn, attempt, usage) in enumerate(events):
        if right := found.observe(turn, attempt, at + number, usage):
            kept.append([right["total"][name] for name in ("cachedInputTokens", "outputTokens")])
    return kept


BOTH = plus(BIG, SMALL)
FIRST, SECOND = [BIG[1], BIG[3]], [SMALL[1], SMALL[3]]


@pytest.mark.parametrize("events", [
    # The start of a turn with its attempt, without one, and not at all.
    [("a", 1, {}), ("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("b", 1, {}), ("b", 1, final(BOTH))],
    [("a", 0, {}), ("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("b", 0, {}), ("b", 1, final(BOTH))],
    [("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("b", 1, final(BOTH))],
    # A start that was filed under the last turn of its execution, and one after the reports.
    [("b", 0, {}), ("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("b", 1, final(BOTH))],
    [("a", 1, running(SEEN)), ("a", 0, {}), ("a", 1, final(BIG)), ("a", 0, {}), ("b", 1, final(BOTH))],
    # A launch that never reported, a refused one with an empty report, and one with an empty total.
    [("x", 1, {}), ("a", 1, {}), ("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("y", 1, {}), ("b", 1, final(BOTH))],
    [("a", 1, {}), ("a", 1, running([0] * 4)), ("a", 2, {}), ("a", 2, running(SEEN, 2)), ("a", 2, final(BIG, 2)), ("b", 1, final(BOTH))],
    [("a", 1, {}), ("a", 1, running(SEEN)), ("a", 1, final(BIG)), ("y", 1, {}), ("y", 1, final([0] * 4)), ("b", 1, running(SMALL)),
     ("b", 1, final(BOTH))],
    # A total under the name of the model with its size, and a replay of the first turn.
    [("a", 1, running(SEEN)), ("a", 1, final(BIG, model=f"{HAIKU}[1m]")), ("a", 0, {}), ("b", 1, final(BOTH, model=f"{HAIKU}[1m]"))]])
def test_the_first_run_counts_its_whole_result_however_its_start_was_recorded(events):
    kept = [pair for pair in replay(*events) if any(pair)]
    assert kept == [FIRST, SECOND]


def test_a_run_after_a_stopped_one_keeps_what_only_the_counter_tells():
    stopped = [("s", 1, {}), ("s", 1, running(STOPPED)), ("a", 1, {}), ("a", 1, running(SEEN))]
    # Whether or not the stopped run was saved with the session, both together are the session.
    assert replay(*stopped, ("a", 1, final(plus(STOPPED, BIG)))) == [FIRST]
    close = plus(SEEN, [1, 100, 0, 200_000])
    assert replay(*stopped, ("a", 1, final(close))) == [[close[1], close[3]]]  # it holds too little to include the stopped run
    # Before the statistics began, what the messages do not explain could belong to the stopped run.
    assert replay(*stopped, ("a", 1, final(plus(STOPPED, BIG))), at=epoch(202612261000)) == [[SEEN[1], SEEN[3]]]
    # Messages can name the model with its release date.
    dated = running(STOPPED)
    dated["modelUsage"] = {f"{HAIKU}-20260101": counts_of(STOPPED)}
    assert replay(("s", 1, dated), ("a", 1, running(SEEN)), ("a", 1, final(plus(STOPPED, BIG)))) == [FIRST]


def test_an_error_without_counts_keeps_what_its_messages_reported(tmp_path):
    record = Recorder(tmp_path)
    record.execution("e", session(1))
    record.turn("e", [("thread/tokenUsage/updated", {"turnId": "a", "tokenUsage": usage}) for usage in (running(SEEN), final([0] * 4))])
    record.execution("f", session(1))
    record.turn("f", [("thread/tokenUsage/updated", {"turnId": "b", "tokenUsage": usage})
                      for usage in (running(SMALL), final(plus(SEEN, SMALL)))])
    upgrade(tmp_path)
    assert total_of(tmp_path) == plus(SEEN, SMALL)


# -- whole databases ----------------------------------------------------------------------------------------------------

def codex_turn(record, name, totals, *, closing=None):
    """A Codex worker's turn. The app server reports the thread's totals and names no attempt and no models."""
    ids, before = {"threadId": session(50), "turnId": f"turn-{name}"}, [0] * 4
    record.execution(name, session(50), "gpt-6-luna", "worker")
    account = {"accountingProvider": "openai", "accountingModel": "gpt-6-luna"}
    reports = []
    for total in totals:
        reports.append({"total": counts_of(total), "last": counts_of([a - b for a, b in zip(total, before)]), "modelContextWindow": 258400, **account})
        before = total
    if closing:
        reports.append({"total": counts_of(closing), "last": counts_of(closing), "final": True, **account})
    record.turn(name, [("turn/started", {"threadId": ids["threadId"], "turn": {"id": ids["turnId"], "status": "inProgress"}}),
                       *(("thread/tokenUsage/updated", {**ids, "tokenUsage": usage}) for usage in reports),
                       ("turn/completed", {"threadId": ids["threadId"], "turn": {"id": ids["turnId"], "status": "completed"}})])


def claude_turn(record, name, thread, turn, reports, *, start=True, model=HAIKU):
    """A Claude turn of the host before the rule: [(attempt, [reports])]."""
    ids = {"threadId": thread, "turnId": turn}
    events = []
    for attempt, usages in reports:
        events += [("turn/started", {"threadId": thread, "usageAttempt": attempt, "turn": {"id": turn, "status": "inProgress"}})] if start else []
        events += [("thread/tokenUsage/updated", {**ids, "tokenUsage": usage}) for usage in usages]
        events += [("usage/attemptFinished", {**ids, "usageAttempt": attempt})]
    record.turn(name, events, turn)


CODEX = [500, 9_000, 0, 60]


def mixed(path):
    """A database that the version of 3385f73 opened, failed on and then used. Returns what really was used per model."""
    record = Recorder(path, 202612261000)
    # A session from the days when a final report had no counts per model.
    record.execution("old", session(1))
    whole = {"total": counts_of(BIG), "last": counts_of(BIG), "final": True, "modelContextWindow": None}
    record.turn("old", [("thread/tokenUsage/updated", {"threadId": session(1), "turnId": "t0", "tokenUsage": whole})])
    record.at = epoch(202612271000)
    record.execution("old2", session(1))
    claude_turn(record, "old2", session(1), "t1", [(1, [running(plus([0] * 3 + [1])), final(plus(BIG, TURNS[0]))])])
    # Codex workers, one with a closing total.
    codex_turn(record, "codex", [CODEX, plus(CODEX, CODEX)])
    codex_turn(record, "codex2", [plus(CODEX, CODEX, CODEX)], closing=CODEX)
    # A worker: a refused login, the long run, a round that was stopped, and one execution with two turns.
    record.execution("w1", session(2), agent="worker")
    claude_turn(record, "w1", session(2), "t1", [(1, [running([0] * 4)]), (2, [running(SEEN, 2), final(BIG, 2)])])
    record.execution("w2", session(2), agent="worker")
    claude_turn(record, "w2", session(2), "t2", [(1, [running(STOPPED)])])
    claude_turn(record, "w2", session(2), "t3", [(1, [running(TURNS[1]), final(plus(BIG, STOPPED, TURNS[1]))])])
    # The failed version kept the counter itself from here on. It did not know the start of this session.
    now = plus(BIG, STOPPED, TURNS[1], TURNS[2], [0, 9_000, 0, 800])
    record.execution("w3", session(2), agent="worker")
    claude_turn(record, "w3", session(2), "t4", [(1, [running(TURNS[2]), {
        **final(TURNS[2]), "sessionUsage": {HAIKU: now}, "requests": {HAIKU: {"1": [*TURNS[2][:2], 0, 0, *TURNS[2][2:]]}}}])])
    record.execution("w4", session(2), agent="worker")
    claude_turn(record, "w4", session(2), "t5", [(1, [{**final(SMALL), "sessionUsage": {HAIKU: plus(now, SMALL)}}])])
    return plus(TURNS[0], BIG, STOPPED, TURNS[1], TURNS[2], [0, 9_000, 0, 800], SMALL), plus(CODEX, CODEX, CODEX)


def models_of(path):
    found = {}
    for key, values in by_measure(path).items():
        found[key[2]] = plus(found.get(key[2], [0] * 4), values)
    return {model: values for model, values in found.items() if model}


@pytest.mark.parametrize("folded", [False, True])
def test_a_used_database_is_corrected_at_its_next_start_and_main_follows(tmp_path, folded):
    main, vm, now = tmp_path / "main", tmp_path / "vm", LATER if folded else NOW
    Database(main / "manager.sqlite3")
    claude, codex = mixed(vm)
    usage_ledger.change_helper(vm, None, helper_report())
    before = reopened(vm)
    before.run("DELETE FROM settings WHERE key=?", (CORRECTED_KEY,))
    codex_before = before.all("SELECT seq,payload FROM events WHERE execution_id LIKE 'codex%' ORDER BY seq")
    thread = vm / "claude-threads" / f"{session(2)}.json"
    thread.parent.mkdir()
    thread.write_text(json.dumps({"id": session(2), "session": True, "sessionUsage": {"totals": [], "open": True}}))
    config = config_for(vm)

    def collected(at):
        usage_sync.cycle(main, config, pull=remote_pull(vm, now=at), fetch=PROVIDER_DOCS.__getitem__, now=at)
        return plus(*(row[4:8] for row in usage_sync.combined_view(main, config, now=at)["rows"]))

    # Its days are folded by the version whose correction failed, which must not count as done.
    maintain(vm, now)
    with usage_ledger.writing(vm) as (_, meta):
        assert not meta.get("sessions_corrected")
    wrong = collected(now)
    db = reopened(vm)
    assert state_of(db)["revision"] == 1 and state_of(db)["skipped"] == {}
    right = plus(claude, codex, [7, 0, 0, 0])
    maintain(vm, now + 900)  # its own schedule, which also corrects folded days
    assert collected(now + 900) == right and sum(right) < sum(wrong)
    assert models_of(vm) == {model_id("anthropic", HAIKU): plus(claude, [7, 0, 0, 0]), model_id("openai", "gpt-6-luna"): codex}
    assert db.all("SELECT seq,payload FROM events WHERE execution_id LIKE 'codex%' ORDER BY seq") == codex_before
    known = json.loads(thread.read_text())["sessionUsage"]
    assert known["open"] is False and len(known["totals"]) == 4
    # A second start, also one of a database restored without the mark, changes nothing.
    records, days = dump(db), Capture(vm).daily()
    for again in (reopened, upgrade):
        assert dump(again(vm)) == records
        maintain(vm, now + 1800)
        assert Capture(vm).daily() == days
    assert collected(now + 2700) == right


def test_an_execution_with_two_turns_stores_the_usage_of_its_last_one(tmp_path):
    record = Recorder(tmp_path)
    record.execution("first", session(1))
    claude_turn(record, "first", session(1), "t0", [(1, [final(BIG)])])
    record.execution("e", session(1))
    claude_turn(record, "e", session(1), "t1", [(1, [running(TURNS[1]), final(plus(BIG, TURNS[1]))])])
    claude_turn(record, "e", session(1), "t2", [(1, [running(TURNS[2]), final(TURNS[2])])])  # its counter started again
    db = upgrade(tmp_path)
    assert json.loads(db.one("SELECT usage FROM executions WHERE id='e'")["usage"])["turn"] == counts_of(TURNS[2])
    assert total_of(tmp_path) == plus(BIG, TURNS[1], TURNS[2])


BROKEN = [{"modelUsage": [1, 2]}, {"modelUsage": {HAIKU: 5}}, {"sessionUsage": {HAIKU: ["1"]}}, {"requests": {HAIKU: {"1": [1]}}}]


@pytest.mark.parametrize("broken", BROKEN)
def test_a_session_that_cannot_be_read_is_skipped_named_and_never_holds_up_the_others(tmp_path, caplog, broken):
    record = Recorder(tmp_path)
    earlier_session(record.db, session(1))
    record.execution("bad", session(2))
    claude_turn(record, "bad", session(2), "t0", [(1, [final(BIG)])])
    record.execution("bad2", session(2))
    claude_turn(record, "bad2", session(2), "t1", [(1, [running(SMALL), final(BOTH)])])
    record.execution("bad3", session(2))
    claude_turn(record, "bad3", session(2), "t2", [(1, [{**final(BOTH, text=SECRET), **broken}])])
    earlier_session(record.db, session(3))
    untouched = "SELECT seq,payload FROM events WHERE execution_id LIKE 'bad%' ORDER BY seq"
    before = record.db.all(untouched)
    with caplog.at_level(logging.WARNING):
        db = upgrade(tmp_path)
    corrected = db.all("SELECT id FROM executions WHERE usage LIKE '%\"corrected\": true%'")
    assert {row["id"][:36] for row in corrected} == {session(1), session(3)}
    assert db.all(untouched) == before and state_of(db)["skipped"] == {session(2): 1}
    assert session(2) in caplog.text and "Error" in caplog.text and SECRET not in caplog.text
    maintain(tmp_path, LATER)
    # It is tried at a few more starts, each named in the log, and then left as recorded.
    for tries in (2, 3, 3):
        caplog.clear()
        assert state_of(reopened(tmp_path))["skipped"] == {session(2): tries}
    assert not caplog.text


def test_a_skipped_session_is_corrected_later_also_in_folded_days(tmp_path, monkeypatch):
    earlier_session(Database(tmp_path / "manager.sqlite3"), session(1))
    earlier_session(Database(tmp_path / "manager.sqlite3"), session(2), start=202612271200)
    real = correction.correct_session

    def failing(conn, executions):
        if any(eid.startswith(session(2)) for eid in executions):
            raise RuntimeError(SECRET)
        return real(conn, executions)

    monkeypatch.setattr(correction, "correct_session", failing)
    upgrade(tmp_path)
    maintain(tmp_path, LATER)
    one = plus(*TURNS, [2, 45_000, 0, 800])
    assert sum(total_of(tmp_path)) > sum(plus(one, one))
    monkeypatch.setattr(correction, "correct_session", real)
    db = reopened(tmp_path)
    assert (state_of(db)["skipped"], state_of(db)["revision"]) == ({}, 2)
    maintain(tmp_path, LATER)
    assert total_of(tmp_path) == plus(one, one)


def test_a_failure_of_the_whole_pass_names_its_type_and_is_tried_again(tmp_path, monkeypatch, caplog):
    earlier_session(Database(tmp_path / "manager.sqlite3"), session(1))
    real, _ = correction.epoch, Database(tmp_path / "manager.sqlite3").run("DELETE FROM settings WHERE key=?", (CORRECTED_KEY,))
    monkeypatch.setattr(correction, "epoch", lambda _: 1 / 0)
    assert state_of(reopened(tmp_path)) is None and "ZeroDivisionError" in caplog.text
    maintain(tmp_path, LATER)
    monkeypatch.setattr(correction, "epoch", real)
    assert state_of(reopened(tmp_path))["revision"] == 1
    maintain(tmp_path, LATER)
    assert total_of(tmp_path) == plus(*TURNS, [2, 45_000, 0, 800])


@pytest.mark.parametrize("folded", [False, True])
def test_figures_that_the_first_version_recorded_too_low_come_back(tmp_path, folded):
    record, now = Recorder(tmp_path), LATER if folded else NOW
    record.execution("e", session(1))
    low = {**final(SEEN), "sessionUsage": {HAIKU: BIG}, "corrected": True}  # what 3385f73 made of the run after a refused one
    claude_turn(record, "e", session(1), "t", [(1, [running([0] * 4)]), (2, [running(SEEN, 2), {**low, "usageAttempt": 2}])])
    record.db.run("DELETE FROM settings WHERE key=?", (CORRECTED_KEY,))
    record.db.run("INSERT INTO settings VALUES(?,?)", (FIRST_KEY, json.dumps(time.time())))
    with usage_ledger.writing(tmp_path) as (_, meta):
        meta["sessions_corrected"] = 1
    maintain(tmp_path, now)
    assert total_of(tmp_path) == SEEN
    db = reopened(tmp_path)
    maintain(tmp_path, now)
    assert total_of(tmp_path) == BIG
    assert json.loads(db.one("SELECT usage FROM executions")["usage"])["turn"]["outputTokens"] == BIG[3]


# -- emergency repairs beside them ----------------------------------------------------------------------------------------------

def test_a_folded_repair_whose_usage_was_already_found_is_not_added_again(tmp_path):
    path, start = tmp_path / "data", epoch(202612271000)
    earlier_session(Database(path / "manager.sqlite3"), session(1))
    receipt(path, "lost", [(start, {})])
    codex_log(tmp_path, session(9), [(start + 5, 200_000, 150_000, 400)])
    Database(path / "manager.sqlite3").run("DELETE FROM settings WHERE key=?", (CORRECTED_KEY,))
    maintain(path, LATER)
    import_requests(path, extract([tmp_path], LATER)[0], LATER)  # done while the correction of sessions still failed
    reopened(path)
    for _ in range(2):
        maintain(path, LATER)
        assert total_of(path) == plus(*TURNS, [2, 45_000, 0, 800], [50_000, 150_000, 0, 400])


def test_a_claude_repair_after_a_refused_or_stopped_attempt_keeps_its_total(tmp_path):
    start = epoch(202612271000)

    def used_by(first, total):
        row = receipt(tmp_path, "r", [(start, first), (start + 300, {
            "usage": claude_usage(*total), "usage_source": "run_total", "model_usage": {HAIKU: claude_usage(*total)},
            "requests": {HAIKU: {"1": [*SEEN[:2], 0, 0, *SEEN[2:]]}}})], provider="claude", model=HAIKU)
        return [usage and usage[HAIKU] for _, _, usage, _ in repair_attempts(row)]

    assert used_by({}, BIG) == [None, BIG]
    messages = {"usage": claude_usage(*STOPPED), "usage_source": "observed_messages", "model_usage": {HAIKU: claude_usage(*STOPPED)}}
    assert used_by(messages, plus(STOPPED, BIG)) == [STOPPED, BIG]


def test_the_model_that_an_old_total_does_not_name_is_not_guessed(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    earlier_turn(db, session(1), 0, BIG, {HAIKU: BIG}, start=202612261000)
    for row in db.all("SELECT seq,payload FROM events WHERE payload LIKE '%\"final\": true%'"):
        event = json.loads(row["payload"])
        del event["tokenUsage"]["modelUsage"]
        db.run("UPDATE events SET payload=? WHERE seq=?", (json.dumps(event), row["seq"]))
    earlier_turn(db, session(1), 1, SMALL, {HAIKU: plus(BIG, SMALL), OPUS: [1, 1, 1, 1]})
    upgrade(tmp_path)
    assert total_of(tmp_path) == SMALL  # two models could hold it, so the messages tell
