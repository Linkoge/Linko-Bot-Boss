"""Usage of resumed sessions: each turn and repair attempt counts only itself, also in what is already recorded."""

import copy
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_claude_provider import run_turn
from test_usage_details import HAIKU, OPUS, SECRET, by_measure, figure, session, write_log
from test_usage_minutes import NOW, add_event, config_for, remote_pull
from test_usage_pricing import PAGES
from test_usage_sync import PROVIDER_DOCS

from ai_manager import emergency_repair, repair_agent, usage_cost, usage_ledger, usage_prices, usage_sync
from ai_manager.codex import TurnUsage
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.providers import ClaudeServer
from ai_manager.usage_base import Totals, epoch, model_id
from ai_manager.usage_correction import CORRECTED_KEY
from ai_manager.usage_logs import extract
from ai_manager.usage_prices import parse
from ai_manager.usage_recovery import import_requests, recover
from ai_manager.usage_session import run_usage
from ai_manager.usage_summary import Capture, maintain, repair_attempts

LATER = epoch(202612301200)

# -- the rule -----------------------------------------------------------------------------------------------------------


def usage(*counts, model="m"):
    return {model: list(counts)}


def test_a_run_is_the_increase_of_its_sessions_counter():
    first, second = usage(100, 5000, 40, 9), usage(130, 9000, 50, 20)
    own = usage(30, 4000, 10, 11)
    assert run_usage(first, first, []) == first
    assert run_usage(second, own, [first]) == own
    # Compaction is only in the result. It stays, once.
    assert run_usage(usage(133, 9700, 50, 120), own, [first]) == usage(33, 4700, 10, 111)
    # Another model than before: the earlier one adds nothing.
    assert run_usage({**first, **usage(1, 2, 3, 4, model="n")}, usage(1, 2, 3, 4, model="n"), [first]) == usage(1, 2, 3, 4, model="n")
    # A counter that restarted, a result of one run only, and one that hides usage beside its messages.
    assert run_usage(own, own, [first]) == own
    assert run_usage(usage(30, 4500, 10, 60), own, [first]) == usage(30, 4500, 10, 60)
    # The last total was never saved, so the counter went on from the one before it.
    assert run_usage(usage(130, 9000, 50, 20), own, [first, usage(900, 9900, 90, 90)]) == own
    # A failed run that sent nothing.
    assert run_usage(first, usage(0, 0, 0, 0), [first]) == {}


def test_an_unknown_start_leaves_it_to_the_runs_own_messages():
    first, own = usage(100, 5000, 40, 9), usage(30, 4000, 10, 11)
    assert run_usage(usage(130, 9000, 50, 20), own, [first], known=False) == own  # exactly its messages: certain
    assert run_usage(usage(150, 9900, 60, 30), own, [first], known=False) is None
    assert run_usage(usage(150, 9900, 60, 30), own, [], known=False) is None
    # A total that misses some of its messages explains nothing, and the whole session is never taken instead.
    assert run_usage(usage(129, 8000, 50, 20), own, [first]) is None


# -- the Claude host ------------------------------------------------------------------------------------------------------

# Counts like Claude Code 2.1: the counter is saved with the session at a regular end and restored when it is resumed.
CLI = '''#!{python}
import json, os, pathlib, sys
args, prompt = sys.argv[1:], sys.stdin.read().split()
session = args[args.index('--resume' if '--resume' in args else '--session-id') + 1]
model = 'claude-opus-5-5' if 'opus' in prompt else 'claude-haiku-5-5'
store = pathlib.Path({store!r}) / session
counter = json.loads(store.read_text()) if store.exists() and 'reset' not in prompt else {{}}
FIELDS = ('inputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens', 'outputTokens')
def out(event):
    print(json.dumps(event), flush=True)
def count(*counts):
    total = counter.setdefault(model, dict.fromkeys(FIELDS, 0))
    for field, value in zip(FIELDS, counts):
        total[field] += value
out({{'type': 'system', 'subtype': 'init', 'session_id': session, 'model': model}})
if 'login' in prompt and not store.with_suffix('.login').exists():
    store.with_suffix('.login').touch()
    out({{'type': 'result', 'is_error': True, 'api_error_status': 401, 'result': 'OAuth session expired', 'usage': dict.fromkeys(
        ('input_tokens', 'output_tokens'), 0), 'modelUsage': counter}})
    sys.exit(1)
size = int(prompt[0])
for number in range(2):
    counts = (size, 1000 * size, 10 * size, size + number)
    out({{'type': 'assistant', 'message': {{'id': f'{{session}}-{{prompt[1]}}-{{number}}', 'model': model, 'content': [], 'usage': dict(zip(
        ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'), counts))}}}})
    count(*counts)
    if 'killed' in prompt:
        os._exit(9)
    if 'terminated' in prompt:
        store.write_text(json.dumps(counter))
        os._exit(9)
if 'compact' in prompt:
    count(5, 50_000, 0, 700)
if 'alone' in prompt:  # reports only itself, and leaves the saved counter as it was
    counter = {{}}
    count(2 * size, 2000 * size, 20 * size, 2 * size + 1)
else:
    store.write_text(json.dumps(counter))
out({{'type': 'result', 'subtype': 'success', 'result': 'ok', 'session_id': session, 'usage': {{'input_tokens': 2 * size}},
     'modelUsage': counter}})
'''


def spent(size, messages=2):
    """The CLI's own counts of one prompt: fresh, read, write, output."""
    return [messages * size, messages * 1000 * size, messages * 10 * size, messages * size + messages - 1]


class Chat:
    """Turns of one native thread, each in a new host, as after a restart of the application."""

    def __init__(self, tmp_path):
        (tmp_path / "store").mkdir()
        fake = tmp_path / "claude"
        fake.write_text(CLI.format(python=sys.executable, store=str(tmp_path / "store")))
        fake.chmod(0o700)
        self.settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
        self.settings.prepare()
        self.path, self.thread, self.server = tmp_path, None, None

    async def open(self, restart=False):
        if restart and self.server:
            await self.server.close()
        if restart or not self.server:
            self.server = ClaudeServer(self.settings, native=True)
            await self.server.start()
            self.thread = await self.server.thread(self.path, "x", self.thread, HAIKU)

    async def turn(self, prompt, restart=False):
        """(tokens of this turn by model, the reports)."""
        await self.open(restart)
        _, events = await run_turn(self.server, self.thread, prompt)
        reports = [event["params"]["tokenUsage"] for event in events if event["method"] == "thread/tokenUsage/updated"]
        return {model: [part["inputTokens"] - part["cachedInputTokens"] - part["cacheCreationInputTokens"], part["cachedInputTokens"],
                        part["cacheCreationInputTokens"], part["outputTokens"]]
                for model, part in reports[-1]["modelUsage"].items()}, reports


@pytest.mark.asyncio
async def test_a_session_resumed_over_many_turns_totals_exactly_its_turns(tmp_path):
    chat = Chat(tmp_path)
    plan = [("3 a", False), ("5 b", False), ("7 c", True), ("2 d opus", False), ("9 e compact", True), ("4 f reset", False),
            ("6 g", True), ("8 h alone", False), ("3 i", False)]
    recorded = {}
    try:
        for prompt, restart in plan:
            found, reports = await chat.turn(prompt, restart)
            size = int(prompt.split()[0])
            expected = spent(size)
            if "compact" in prompt:
                expected = [a + b for a, b in zip(expected, (5, 50_000, 0, 700))]
            assert found == {OPUS if "opus" in prompt else HAIKU: expected}, prompt
            stored = TurnUsage()
            for report in reports:
                kept = stored.record(report)
            # What a task's notice shows and prices is the same turn.
            assert usage_cost.counts(json.dumps(kept)) == (sum(expected[:3]), expected[3], expected[1], expected[2])
            for model, counts in found.items():
                recorded[model] = [a + b for a, b in zip(recorded.get(model, [0] * 4), counts)]
    finally:
        await chat.server.close()
    haiku = [int(prompt.split()[0]) for prompt, _ in plan if "opus" not in prompt]
    assert recorded == {OPUS: spent(2), HAIKU: [a + b for a, b in zip(
        map(sum, zip(*map(spent, haiku))), (5, 50_000, 0, 700))]}


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["killed", "terminated"])
async def test_a_turn_after_one_without_a_result_counts_neither_twice_nor_the_session(tmp_path, end):
    chat = Chat(tmp_path)
    try:
        assert (await chat.turn("3 a"))[0] == {HAIKU: spent(3)}
        assert (await chat.turn(f"5 b {end}"))[0] == {HAIKU: spent(5, 1)}
        assert (await chat.turn("7 c", restart=True))[0] == {HAIKU: spent(7)}
        assert (await chat.turn("9 d compact"))[0] == {HAIKU: [23, 68_000, 180, 719]}  # its start is certain again
    finally:
        await chat.server.close()


@pytest.mark.asyncio
async def test_a_retry_after_a_refused_login_starts_from_the_same_counter(tmp_path):
    chat = Chat(tmp_path)
    try:
        await chat.turn("3 a")
        found, reports = await chat.turn("5 b login")
    finally:
        await chat.server.close()
    assert found == {HAIKU: spent(5)} and {report["usageAttempt"] for report in reports} == {1, 2}
    refused = [report for report in reports if report["usageAttempt"] == 1]
    assert not any(any(report["total"].values()) for report in refused)


@pytest.mark.asyncio
async def test_a_session_from_before_the_upgrade_is_never_counted_whole(tmp_path):
    chat = Chat(tmp_path)
    try:
        await chat.turn("3 a")
        path = chat.settings.data_dir / "claude-threads" / f"{chat.thread}.json"
        state = json.loads(path.read_text())
        assert state.pop("sessionUsage")["open"] is False
        path.write_text(json.dumps(state))
        assert (await chat.turn("5 b"))[0] == {HAIKU: spent(5)}
        assert (await chat.turn("7 c compact"))[0] == {HAIKU: [19, 64_000, 140, 715]}
    finally:
        await chat.server.close()


# -- what is already recorded ---------------------------------------------------------------------------------------------

def counts_of(vector):
    fresh, read, write, output = vector
    return {"inputTokens": fresh + read + write, "cachedInputTokens": read, "cacheCreationInputTokens": write, "outputTokens": output,
            "totalTokens": sum(vector)}


def earlier_turn(db, thread, number, own, total, *, start=202612271000, model=HAIKU, details=True, final=True, attempt=1):
    """A turn as earlier versions recorded it: its messages, then the session's whole counter as its final usage."""
    at, name, ids = epoch(start) + 600 * number, f"{thread}-{number}", {"threadId": thread, "turnId": f"t{number}", "usageAttempt": attempt}
    account = {"accountingProvider": "anthropic", "accountingModel": model, "usageAttempt": attempt}
    running = {"total": counts_of(own), "last": counts_of(own), "modelUsage": {model: counts_of(own)}, "runCumulative": True, **account}
    whole = counts_of([sum(part) for part in zip(*total.values())])
    closing = {"total": whole, "last": whole, "final": True, "modelUsage": {name: counts_of(part) for name, part in total.items()},
               **({"requests": {model: {"1": [own[0], own[1], 0, own[2], 0, own[3]]}}} if details else {}), **account}
    stored = {**(closing if final else running), "turn": (closing if final else running)["last"], "usageReports": 2}
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,agent_id,thread_id,turn_id,model,status,started_at,finished_at,usage)
            VALUES(?,'manager',?,?,?,'completed',?,?,?)""", (name, thread, ids["turnId"], model, at, at + 60, json.dumps(stored)))
        add_event(conn, "turn/started", at, ids, execution=name)
        for when, report in ((at + 30, running), *([(at + 60, closing)] if final else [])):
            add_event(conn, "thread/tokenUsage/updated", when, {**ids, "tokenUsage": report}, execution=name)
        add_event(conn, "usage/attemptFinished", at + 60, ids, execution=name)


def upgrade(path):
    """The first start of the upgraded application."""
    db = Database(path / "manager.sqlite3")
    db.run("DELETE FROM settings WHERE key=?", (CORRECTED_KEY,))  # these reports are from before it
    return Database(path / "manager.sqlite3")


def plus(*parts):
    return [sum(values) for values in zip(*parts)]


TURNS = [[10, 20_000, 300, 40], [20, 30_000, 100, 60], [5, 40_000, 50, 70], [1, 25_000, 25, 9]]
HIDDEN = [2, 45_000, 0, 800]  # a compaction in the third turn


def earlier_session(db, thread, **more):
    total = [0] * 4
    for number, own in enumerate(TURNS):
        total = plus(total, own, HIDDEN if number == 2 else [0] * 4)
        earlier_turn(db, thread, number, own, {HAIKU: total}, **more)


def total_of(path):
    return plus(*by_measure(path).values())


@pytest.mark.parametrize("folded,details", [(False, True), (True, True), (True, False)])
def test_recorded_history_is_corrected_once_and_main_accepts_the_lower_totals(tmp_path, folded, details):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    earlier_session(Database(vm / "manager.sqlite3"), session(1), details=details)
    usage_ledger.change_helper(vm, None, helper_report())
    helper = [7, 0, 0, 0]
    config = config_for(vm)
    with usage_ledger.writing(vm) as (_, meta):
        meta["sessions_corrected"] = 1  # so that these days are folded as an earlier version did
    now = LATER if folded else NOW

    def collected(at):
        usage_sync.cycle(main, config, pull=remote_pull(vm, now=at), fetch=PROVIDER_DOCS.__getitem__, now=at)
        rows = usage_sync.combined_view(main, config, now=at)
        minutes = usage_sync.combined_view(main, config, now=at, begin="2026-12-27T00:00", stop="2026-12-28T00:00")
        assert plus(*(row[4:8] for row in rows["rows"])) == plus(*(row[4:8] for row in minutes["rows"]))
        return plus(*(row[4:8] for row in rows["rows"]))

    maintain(vm, now)
    assert (Capture(vm).settled > 20261227) is folded
    wrong, running = [0] * 4, [0] * 4
    for number, own in enumerate(TURNS):
        running = plus(running, own, HIDDEN if number == 2 else [0] * 4)
        wrong = plus(wrong, running)
    assert total_of(vm) == collected(now) == plus(wrong, helper)

    with usage_ledger.writing(vm) as (_, meta):
        meta["sessions_corrected"] = 0
    db, right = upgrade(vm), plus(*TURNS, HIDDEN, helper)
    maintain(vm, now)
    assert total_of(vm) == right == collected(now + 900)
    state = Capture(vm).daily()
    assert not any(value < 0 for values in state.values() for value in values)
    for execution, own in zip(db.all("SELECT usage FROM executions ORDER BY started_at"), (*TURNS[:2], plus(TURNS[2], HIDDEN), TURNS[3])):
        assert usage_cost.counts(execution["usage"]) == (sum(own[:3]), own[3], own[1], own[2])
    # A second run changes nothing, not even when the database was restored without its mark.
    events = db.all("SELECT seq,payload FROM events ORDER BY seq")
    db = upgrade(vm)
    for _ in range(2):
        maintain(vm, now)
    assert Capture(vm).daily() == state and db.all("SELECT seq,payload FROM events ORDER BY seq") == events
    assert collected(now + 1800) == right
    maintain(vm, epoch(202702051200))  # pruned to days
    assert total_of(vm) == right


def helper_report():
    report = Totals()
    report.add(202612271005, None, ("anthropic", HAIKU), (7, 0, 0, 0), category=7)
    return report


def test_recorded_turns_with_an_uncertain_start_keep_their_own_messages(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    first, stopped, third, fourth = TURNS
    earlier_turn(db, session(1), 0, first, {HAIKU: first})
    # Stopped without a result. The counter was saved with it, which nothing recorded shows.
    earlier_turn(db, session(1), 1, stopped, {HAIKU: stopped}, final=False)
    total = plus(first, stopped, third)
    earlier_turn(db, session(1), 2, third, {HAIKU: total})
    # Another model, whose turn also reports the earlier one.
    earlier_turn(db, session(1), 3, fourth, {HAIKU: total, OPUS: fourth}, model=OPUS)
    # A counter that started again, and a session of results that cover one turn each.
    earlier_turn(db, session(1), 4, first, {HAIKU: first})
    for number, own in enumerate(TURNS):
        earlier_turn(db, session(2), number, own, {HAIKU: own})
    # A session of another version whose earlier turns have no total at all.
    earlier_turn(db, session(3), 0, first, {HAIKU: first}, start=202612262200, final=False)
    earlier_turn(db, session(3), 1, second := [3, 3, 3, 3], {HAIKU: plus(first, second, [900] * 4)}, start=202612271200)
    upgrade(tmp_path)
    found = by_measure(tmp_path)
    by_model = {key[2]: values for key, values in found.items() if key[2]}
    assert by_model == {model_id("anthropic", OPUS): fourth,
                        model_id("anthropic", HAIKU): plus(first, stopped, third, first, *TURNS, second)}


def test_a_turn_from_before_the_statistics_is_only_a_start_and_the_host_learns_the_counter(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    earlier_turn(db, session(1), 0, TURNS[0], {HAIKU: TURNS[0]}, start=202612201000)
    earlier_turn(db, session(1), 1, TURNS[1], {HAIKU: plus(*TURNS[:2])})
    state = tmp_path / "claude-threads" / f"{session(1)}.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"id": session(1), "session": True, "turns": []}))
    upgrade(tmp_path)
    assert total_of(tmp_path) == TURNS[1]
    assert json.loads(state.read_text())["sessionUsage"] == {"totals": [{HAIKU: TURNS[0]}, {HAIKU: plus(*TURNS[:2])}], "open": False}


@pytest.mark.parametrize("folded", [False, True])
def test_recovery_completes_the_corrected_turns(tmp_path, folded):
    path, logs, now = tmp_path / "data", tmp_path / "claude", LATER if folded else NOW
    db, total = Database(path / "manager.sqlite3"), [0] * 4
    requests = [(1000, 50_000, 0, 2000, 300), (500, 150_000, 0, 4000, 700)]
    with usage_ledger.writing(path) as (_, meta):
        meta["sessions_corrected"] = 1
    for number, (fresh, read, _, write, output) in enumerate(requests):
        own = [fresh, read, write, output]
        total = plus(total, own)
        earlier_turn(db, session(1), number, own, {HAIKU: total}, details=False)
        write_log(logs, session(1), requests[number:number + 1], start=202612271000 + 10 * number, prefix=f"m{number}")
    recover(path, now, roots=[logs])
    maintain(path, now)
    with usage_ledger.writing(path) as (_, meta):
        meta["sessions_corrected"] = 0
    upgrade(path)
    for _ in range(2):  # the correction, then the details of folded days
        recover(path, now, roots=[logs])
        maintain(path, now)
    usage_sync.refresh(path, fetch=PROVIDER_DOCS.__getitem__, now=now)
    assert total_of(path) == total and figure(path, now)["usd"] is not None


# -- emergency repairs ------------------------------------------------------------------------------------------------------

def token_count(at, total, last, model=None):
    """A Codex counter report as `codex exec` 0.180 writes it to its session log."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"
    named = [dict(zip(("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens"), (*part, part[0] + part[2])))
             for part in (total, last)]
    lines = [{"timestamp": stamp, "type": "turn_context", "payload": {"model": model, "summary": SECRET}}] if model else []
    return [*lines, {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": named[0], "last_token_usage": named[1], "model_context_window": 258400}, "rate_limits": {}}}]


def codex_log(home, thread, requests):
    """Requests [(time, input, cached, output)] of one session. Each counter is written twice, as Codex does."""
    path = home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T10-00-00-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    total, lines = (0, 0, 0), [{"timestamp": "2026-12-27T06:00:00Z", "type": "session_meta", "payload": {"id": thread, "cwd": SECRET}},
                               {"timestamp": "2026-12-27T06:00:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": None}}]
    for at, *used in requests:
        total = tuple(plus(total, used))
        lines += token_count(at, total, used, "gpt-6-luna") + token_count(at + .01, total, used)
        lines.append({"timestamp": "x", "type": "response_item", "payload": {"text": f'{SECRET} "token_count"'}})
    path.write_text("\n".join(map(json.dumps, lines)) + '\n{"type":"event_msg", "token_count" broken')
    return path


CODEX = '''#!{python}
import json, os, pathlib, sys, time
sys.stdin.read()
thread = {thread!r}
mode = pathlib.Path({mode!r}).read_text()
print(json.dumps({{'type': 'thread.started', 'thread_id': thread}}), flush=True)
store = pathlib.Path(os.environ['CODEX_HOME']) / 'sessions/2026/12/27' / f'rollout-2026-12-27T10-00-00-{{thread}}.jsonl'
store.parent.mkdir(parents=True, exist_ok=True)
total = [0, 0, 0]
for line in store.read_text().splitlines() if store.exists() else ():
    counted = json.loads(line)['payload'].get('info', {{}}).get('total_token_usage')
    total = list(counted.values()) if counted else total
def log(kind, payload):
    now = time.time()
    stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(now)) + f'.{{int(now % 1 * 1000):03d}}Z'
    with store.open('a') as stream:
        print(json.dumps({{'timestamp': stamp, 'type': kind, 'payload': payload}}), file=stream)
names = ('input_tokens', 'cached_input_tokens', 'output_tokens')
log('turn_context', {{'model': 'gpt-6-luna'}})
for used in ([90_000, 80_000, 500], [150_000, 140_000, 700]):
    total = [a + b for a, b in zip(total, used)]
    log('event_msg', {{'type': 'token_count', 'info': {{'total_token_usage': dict(zip(names, total)), 'last_token_usage': dict(zip(names, used))}}}})
if mode == 'hang':
    pathlib.Path({mode!r}).with_suffix('.ready').touch()
    time.sleep(60)
if mode == 'fail':
    print(json.dumps({{'type': 'turn.failed', 'error': {{'message': 'connection lost'}}}}), flush=True)
    sys.exit(1)
print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': 'Fixed'}}}}), flush=True)
print(json.dumps({{'type': 'turn.completed', 'usage': dict(zip(names, total))}}), flush=True)
'''
RUN = [20_000, 220_000, 0, 1200]
SIZES = {"gpt-6-luna": {"1": [10_000, 80_000, 0, 0, 0, 500], "2": [10_000, 140_000, 0, 0, 0, 700]}}


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    data, mode, cli = tmp_path / "data", tmp_path / "mode", tmp_path / "codex-cli"
    Database(data / "manager.sqlite3")
    (data / "repair").mkdir(mode=0o700)
    cli.write_text(CODEX.format(python=sys.executable, thread=session(9), mode=str(mode)))
    cli.chmod(0o700)

    def new():
        repair = emergency_repair.Repair(data, {"repo": str(tmp_path), "conversation_id": "origin", "max_attempts": 3, "codex_bin": str(cli)})
        repair.healthy = lambda: False
        return repair

    repair = new()
    repair.save_worker_provider("codex")
    return SimpleNamespace(data=data, mode=mode, new=new, repair=repair, codex=tmp_path / "codex", row=lambda: repair.records()[0],
                           used=lambda: {number: found and next(iter(found.values())) for number, _, found, _ in repair_attempts(repair.records()[0])})


def test_failed_and_successful_codex_repairs_are_recorded_once_with_request_sizes(host):
    host.repair.submit("job", "Fix it", "origin")
    host.mode.write_text("fail")
    host.repair.run()
    row = host.row()
    assert row["status"] == "waiting" and row["execution_attempts"][0]["usage_source"] == "session_log"
    host.mode.write_text("complete")
    host.repair.save({**row, "retry_at": 0})
    host.repair.run()
    row = host.row()
    assert row["status"] == "succeeded" and [attempt["requests"] for attempt in row["execution_attempts"]] == [SIZES, SIZES]
    assert host.used() == {1: RUN, 2: RUN}
    # The logs hold the same requests. Importing them adds nothing.
    codex_only, _ = extract([host.codex], time.time())
    assert len(json.loads(codex_only)["requests"]) == 4 and SECRET.encode() not in codex_only
    assert total_of(host.data) == plus(RUN, RUN)
    import_requests(host.data, codex_only)
    assert total_of(host.data) == plus(RUN, RUN)


def test_a_stopped_codex_repair_keeps_its_usage(host):
    name = host.repair.submit("job", "Fix it", "origin")["id"]
    host.mode.write_text("hang")
    thread = threading.Thread(target=host.new().run, daemon=True)
    thread.start()
    ready = host.mode.with_suffix(".ready")
    deadline = time.monotonic() + 15
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    root = host.data / "repair"
    (root / "launcher.py").write_text(Path(emergency_repair.__file__).read_text())
    emergency_repair.atomic(root / "heartbeat.json", {"at": time.time(), "as_root": False, "stop_protocol": emergency_repair.STOP_PROTOCOL,
                                                      "selection_protocol": emergency_repair.SELECTION_PROTOCOL})
    host.new().stop(name, "chat")
    thread.join(30)
    assert not thread.is_alive() and host.row()["stop"]["state"] == "stopped"
    assert host.used() == {1: RUN} and host.row()["execution_attempts"][0]["requests"] == SIZES


def test_a_session_log_that_cannot_be_read_leaves_the_reported_total(host, monkeypatch):
    monkeypatch.setattr(emergency_repair, "CODEX_LOG_SECONDS", -1)
    host.repair.submit("job", "Fix it", "origin")
    host.mode.write_text("complete")
    host.repair.run()
    assert host.row()["execution_attempts"][0]["usage_source"] == "turn_total" and host.used() == {1: RUN}


def receipt(path, name, attempts, *, provider="codex", thread=None, model="gpt-6-luna"):
    folder = path / "repair" / "requests"
    folder.mkdir(parents=True, exist_ok=True)
    row = {"id": name, "status": "failed", "attempts": len(attempts), "session": thread or session(9), "provider": provider, "model": model,
           "execution_attempts": [{"attempt": number, "provider": provider, "model": model, "started_at": at - 1, "launched_at": at,
                                   "finished_at": at + 100, **more} for number, (at, more) in enumerate(attempts, 1)]}
    (folder / f"{name}.json").write_text(json.dumps(row))
    return row


def codex_usage(prompt, cached, output):
    return {"input_tokens": prompt, "cached_input_tokens": cached, "uncached_input_tokens": prompt - cached, "output_tokens": output}


@pytest.mark.parametrize("folded", [False, True])
def test_a_finished_repair_without_usage_is_filled_in_once_from_its_own_session(tmp_path, folded):
    path, home, start, now = tmp_path / "data", tmp_path / "codex", epoch(202612271000), LATER if folded else NOW
    Database(path / "manager.sqlite3")
    lost = [(start + 5, 190_000, 140_000, 400), (start + 50, 290_000, 280_000, 600)]
    later = [(start + 305, 90_000, 80_000, 10)]
    whole = codex_usage(570_000, 500_000, 1010)  # the second attempt resumed the session and reports both
    receipt(path, "lost", [(start, {}), (start + 300, {"usage": whole, "usage_source": "turn_total"})])
    receipt(path, "known", [(start, {"usage": codex_usage(100, 0, 1), "usage_source": "turn_total"})], thread=session(8))
    codex_log(home, session(9), lost + later)
    codex_log(home, session(8), [(start + 5, 100, 0, 1), (start + 9, 7777, 0, 7)])  # has usage, so its log adds none
    codex_log(home, session(7), [(start + 5, 5555, 0, 5)])  # of no known repair
    if folded:
        maintain(path, now)
    assert total_of(path) == [70_100, 500_000, 0, 1011]
    raw_doc, files = extract([home], now)
    assert files == 3 and SECRET.encode() not in raw_doc and b"/" not in raw_doc
    result = import_requests(path, raw_doc, now)
    assert (result["repairs_without_usage_before"], result["repairs_without_usage_after"]) == (1, 0)
    state = Capture(path).daily()
    assert total_of(path) == [70_100, 500_000, 0, 1011]  # now each attempt holds its own part
    luna = {key[4]: values[:4] for key, values in state.items() if key[2] == model_id("openai", "gpt-6-luna")}
    assert luna == {1: [10_100, 80_000, 0, 11], 2: [50_000, 140_000, 0, 400], 4: [10_000, 280_000, 0, 600]}
    for _ in range(2):
        assert import_requests(path, raw_doc, now)["new_or_larger"] == 0
        maintain(path, now + 900)
    maintain(path, epoch(202701201200))  # the logged requests are dropped, what they told stays
    assert Capture(path).daily() == state


def test_a_lost_repair_adds_its_tokens_exactly_once(tmp_path):
    path, start = tmp_path / "data", epoch(202612271000)
    Database(path / "manager.sqlite3")
    receipt(path, "lost", [(start, {})])
    codex_log(tmp_path, session(9), [(start + 5, 200_000, 150_000, 400)])
    maintain(path, LATER)
    assert total_of(path) == [0] * 4
    raw_doc, _ = extract([tmp_path], LATER)
    for _ in range(2):
        import_requests(path, raw_doc, LATER)
        assert total_of(path) == [50_000, 150_000, 0, 400]
        assert sum(values[6] for values in Capture(path).daily().values()) == 0


def claude_usage(fresh, read, write, output):
    return dict(zip(("uncached_input_tokens", "cached_input_tokens", "cache_creation_input_tokens", "output_tokens"), (fresh, read, write, output)))


def test_resumed_claude_repairs_count_each_attempt_once_everywhere(tmp_path):
    Database(tmp_path / "manager.sqlite3")
    start, attempts, total = epoch(202612271000), [], [0] * 4
    for number, own in enumerate(TURNS):
        total = plus(total, own, HIDDEN if number == 2 else [0] * 4)
        attempts.append((start + 300 * number, {"usage": claude_usage(*total), "usage_source": "run_total", "model_usage": {HAIKU: claude_usage(*total)},
                                                **({"requests": {HAIKU: {"1": [*own[:2], 0, 0, own[2], own[3]]}}} if number % 2 else {})}))
    row = receipt(tmp_path, "r", attempts, provider="claude", model=HAIKU)
    assert total_of(tmp_path) == plus(*TURNS, HIDDEN)
    shown = repair_agent._models(row)["execution_attempts"]
    assert [attempt["usage"] for attempt in shown] == [claude_usage(*own) for own in (*TURNS[:2], plus(TURNS[2], HIDDEN), TURNS[3])]


# -- the GPT price limit ----------------------------------------------------------------------------------------------------

SENTENCE = (b"For models and service tiers with **Long** rates, use **Short** for requests with up to 272,000 input tokens, including "
            b"cached input. Above 272,000 input tokens, Long rates apply to all input and output tokens in that request.")


def openai_page():

    assert PAGES["openai"].count(SENTENCE) == 1
    return PAGES["openai"]


def test_the_limit_sentence_gives_gpt_6_one_exact_figure(tmp_path):
    page = openai_page()
    prices, skipped = parse("openai", page)
    assert skipped == {} and prices["gpt-6-luna"].over == 272_000  # "up to" includes the number
    assert prices["gpt-5.5"].over == 271_999 and prices["gpt-5.4-mini"].over == 0  # its own label, and a single price
    model, now = model_id("openai", "gpt-6-luna"), epoch(202612271200)
    unknown = parse("openai", page.replace(SENTENCE, b""))[0]["gpt-6-luna"]
    before = usage_prices.record(usage_prices.model_doc("openai", "gpt-6-luna"), unknown, now)
    after = usage_prices.record(copy.deepcopy(before), prices["gpt-6-luna"], now + 60)
    assert len(after["history"]) == 1 and after["history"][0] == {**before["history"][0], "over": 272_000}
    usage_prices.validate_model(after, model)
    # A page that no longer tells the limit is no price change either, a different limit is one.
    assert usage_prices.record(after, unknown, now + 120)["history"] == after["history"]
    assert len(usage_prices.record(after, unknown._replace(over=300_000), now + 120)["history"]) == 2
    minute = 202612271100
    for band, exact in ((1, True), (2, True), (3, True), (4, True), (0, False)):
        old, new = (usage_prices.estimate(usage_prices.Timeline(doc), minute, (1000, 100_000, 0, 10), now, band=band) for doc in (before, after))
        assert old["usd_low"] < old["usd_high"] and (new["usd_low"] == new["usd_high"] == new["usd_best"]) is exact


@pytest.mark.parametrize("change", [
    lambda text: b"", lambda text: text.replace(b"up to 272,000", b"fewer than 272,000"), lambda text: text.replace(b"Above 272,000", b"Above 200,000"),
    lambda text: text.replace(b"For models and", b"For some models and"), lambda text: text + b"\n\n" + text,
    lambda text: text + b"\n\nFor gpt-6-luna, Long rates start above 128K input tokens.",
    lambda text: text.replace(b" in that request.", b" in that request. Batch requests differ.")])
def test_a_missing_or_ambiguous_sentence_keeps_the_limit_unknown(change):
    prices, _ = parse("openai", openai_page().replace(SENTENCE, change(SENTENCE)))
    assert prices["gpt-6-luna"].over == 0 and len(prices["gpt-6-luna"].rates) == 2 and prices["gpt-5.5"].over == 271_999
