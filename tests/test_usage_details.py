"""Prompt sizes and cache lifetimes: kept on every path, recovered from Claude's logs, and estimated when unknown."""

import io
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_claude_provider import run_turn
from test_usage_minutes import MAIN, NOW, add_event, config_for, remote_pull
from test_usage_sync import PROVIDER_DOCS

from ai_manager import (
    claude_host,
    emergency_repair,
    usage_base,
    usage_cli,
    usage_ledger,
    usage_prices,
    usage_sync,
    usage_transport,
)
from ai_manager.codex import TurnUsage
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.providers import ClaudeServer
from ai_manager.usage_base import epoch, minute, model_id, model_key
from ai_manager.usage_logs import extract
from ai_manager.usage_protocol import export
from ai_manager.usage_recovery import import_requests, recover
from ai_manager.usage_summary import Capture, Turn, maintain, split

HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"
MILLION = 1_000_000
SECRET = "PRIVATE conversation text"
ROOT = Path(__file__).resolve().parents[1]
START = 202612271000


def session(number):
    return f"00000000-0000-4000-8000-{number:012d}"


def raw(fresh, read, short, long, output):
    return {"input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": short + long,
            "output_tokens": output, "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long}}


def claude_turn(db, thread, requests, *, model=HAIKU, start=START, turn="turn", role="manager", task=None, named=None):
    """A finished turn as recorded before details were: only its totals. `requests` are raw() arguments."""
    at, name = epoch(start), f"{thread}-{turn}"
    fresh, read, short, long, output = map(sum, zip(*requests))
    counts = {"inputTokens": fresh + read + short + long, "cachedInputTokens": read,
              "cacheCreationInputTokens": short + long, "outputTokens": output}
    ids = {"threadId": thread, "turnId": turn, "usageAttempt": 1}
    report = {"total": counts, "last": counts, "final": True, "usageAttempt": 1, "accountingProvider": "anthropic",
              "accountingModel": model, "modelUsage": {named or model: counts}}
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,agent_id,task_id,thread_id,turn_id,model,status,started_at,finished_at)
            VALUES(?,?,?,?,?,?,'completed',?,?)""", (name, role, task, thread, turn, model, at, at + 50))
        for kind, when, payload in (("turn/started", at, ids), ("thread/tokenUsage/updated", at + 50, {**ids, "tokenUsage": report}),
                                    ("usage/attemptFinished", at + 50, ids)):
            add_event(conn, kind, when, payload, execution=name)


def log_line(thread, message, at, usage, model=HAIKU):
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": "assistant", "sessionId": thread, "timestamp": stamp, "cwd": "/PRIVATE/path", "message": {
        "id": message, "model": model, "role": "assistant", "content": [{"type": "text", "text": SECRET}], "usage": usage}})


def write_log(root, thread, requests, *, start=START, model=HAIKU, prefix="msg", agent=False):
    """Each request as Claude writes it: one line per content block, the first with an unfinished output count."""
    path = root / "projects" / "-PRIVATE-path"
    path = path / thread / "subagents" / "agent-a1.jsonl" if agent else path / f"{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        print(json.dumps({"type": "user", "sessionId": thread, "message": {"content": SECRET}}), file=stream)
        for number, request in enumerate(requests):
            at = epoch(start) + 5 + number
            print(log_line(thread, f"{prefix}_{number}", at, raw(*request[:4], 1), model), file=stream)
            print(log_line(thread, f"{prefix}_{number}", at + 1, raw(*request), model), file=stream)
    os.utime(path, (at, at))
    return path


def fetch_prices(path, now=NOW):
    usage_sync.refresh(path, fetch=PROVIDER_DOCS.__getitem__, now=now)


def figure(path, now=NOW, **chosen):
    return usage_sync.local_view(path, MAIN, now=now, **chosen)["api_equivalent"]


def tokens(path):
    return sorted((*key[:4], *values[:4]) for key, values in by_measure(path).items())


def by_measure(path):
    found = {}
    for key, values in Capture(path).daily().items():
        row = found.setdefault(key[:4], [0] * 4)
        row[:] = [a + b for a, b in zip(row, values)]
    return found


REQUESTS = [(1000, 50_000, 2000, 0, 300), (500, 150_000, 0, 4000, 700)]
EXACT = (1000 * .1 + 50_000 * .01 + 2000 * .125 + 300 * .5 + 500 * .5 + 150_000 * .05 + 4000 * 1 + 700 * 2.5) / MILLION


# -- details are kept -------------------------------------------------------------------------------------------------

def test_each_consistent_part_of_the_details_is_kept():
    # Only the output does not fit. Prompts keep their size and lifetime.
    assert split((10, 150_000, 40, 5), {2: (10, 150_000, 0, 0, 40, 9)}) == {2: (10, 150_000, 0, 0, 40, 5)}
    # More writes reported than counted, all of one kind: whichever were counted, they are of that kind.
    assert split((0, 150_000, 40, 0), {1: (0, 0, 0, 0, 30, 0), 2: (0, 150_000, 0, 0, 20, 0)}) == {
        0: (0, 0, 0, 0, 10, 0), 1: (0, 0, 0, 0, 20, 0), 2: (0, 150_000, 0, 0, 10, 0)}
    # Of two kinds only what the other cannot replace is certain.
    assert split((0, 150_000, 40, 0), {2: (0, 150_000, 0, 20, 30, 0)}) == {2: (0, 150_000, 10, 10, 20, 0)}
    # Nothing is known about a further large request, and one below the first edge is certain.
    assert split((0, 400_000, 10, 7), {2: (0, 150_000, 0, 10, 0, 7)}) == {
        0: (0, 250_000, 0, 0, 0, 0), 2: (0, 150_000, 0, 10, 0, 7)}
    assert split((0, 190_000, 10, 9), {2: (0, 150_000, 0, 10, 0, 7)}) == {
        0: (0, 0, 0, 0, 0, 2), 1: (0, 40_000, 0, 0, 0, 0), 2: (0, 150_000, 0, 10, 0, 7)}
    for total in ((3, 5, 7, 11), (90_000, 90_000, 0, 1), (0, 0, 0, 0)):
        for bands in (None, {1: (9, 9, 9, 9, 9, 9), 3: (1, 0, 2, 0, 8, 100)}):
            parts = split(total, bands)
            assert tuple(sum(sum(part[i] for i in measure) for part in parts.values())
                         for measure in ((0,), (1,), (2, 3, 4), (5,))) == total
            assert all(value >= 0 for part in parts.values() for value in part)


def test_inconsistent_lifetimes_of_one_request_keep_what_is_certain():
    message = lambda short, long: raw(0, 5, 0, 0, 1) | {  # noqa: E731
        "cache_creation_input_tokens": 40, "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long}}
    for value, writes in ((message(0, 50), [0, 0, 40]), (message(30, 30), [20, 10, 10]), (message(10, 20), [10, 10, 20])):
        host = claude_host.request_details([("m", claude_host.usage_counts(value), claude_host.cache_lifetimes(value))])
        repair = emergency_repair.request_details([
            ("m", emergency_repair.claude_usage(value), emergency_repair.cache_lifetimes(value))])
        assert host == repair and host["m"]["1"][2:5] == writes


@pytest.mark.parametrize("total,reported", [("claude-opus-5-5[1m]", OPUS), (HAIKU + "-20261001", HAIKU), (HAIKU, HAIKU + "-20261001")])
def test_details_follow_a_model_reported_under_two_names(total, reported):
    counts = claude_host.usage_counts(raw(10, 150_000, 0, 40, 5))
    turn = Turn()
    turn.update({"final": True, "total": counts, "last": counts, "modelUsage": {total: counts},
                 "requests": {reported: {"2": [10, 150_000, 0, 0, 40, 5]}}}, ("anthropic", total), START)
    assert turn.state == {(*model_key("claude", total), 2): (10, 150_000, 0, 0, 40, 5)}
    assert not turn.lacking() and all(model_key("claude", total))


STREAM = '''#!{python}
import json, sys
args = sys.argv[1:]
sys.stdin.read()
session = args[args.index('--resume') + 1] if '--resume' in args else args[args.index('--session-id') + 1]
def out(event):
    print(json.dumps(event), flush=True)
def start(identity, usage):
    out({{'type': 'stream_event', 'event': {{'type': 'message_start', 'message': {{'id': identity, 'model': 'claude-haiku-5-5', 'usage': usage}}}}}})
def block(identity, usage):
    out({{'type': 'assistant', 'message': {{'id': identity, 'model': 'claude-haiku-5-5', 'content': [], 'usage': usage}}}})
def end(output):
    out({{'type': 'stream_event', 'event': {{'type': 'message_delta', 'usage': {{'output_tokens': output}}}}}})
one, two = {one}, {two}
out({{'type': 'system', 'subtype': 'init', 'session_id': session}})
start('one', one); block('one', one); block('one', one); end(500)
start('two', two)
{rest}
'''


async def run_host(tmp_path, rest, *, native=True, attempts=1):
    fake = tmp_path / "claude"
    fake.write_text(STREAM.format(python=sys.executable, one=raw(10, 90_000, 200, 0, 1), two=raw(20, 150_000, 0, 400, 1), rest=rest))
    fake.chmod(0o700)
    settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=native)
    try:
        await server.start()
        thread = await server.thread(tmp_path, "x", None, HAIKU)
        _, events = await run_turn(server, thread, "hello")
    finally:
        await server.close()
    return [e["params"]["tokenUsage"] for e in events if e["method"] == "thread/tokenUsage/updated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rest,output", [
    ("", 501),  # stopped while the second answer began: its prompt was already used
    ("block('two', two); end(700)", 1200),  # stopped after its end, which no later report carried
    ("block('two', two); end(700)\nout({'type': 'result', 'is_error': True, 'subtype': 'error_during_execution', 'result': 'x', "
     "'session_id': session, 'usage': {'input_tokens': 0, 'output_tokens': 0}, 'modelUsage': {}})", 1200)])
async def test_a_run_without_a_total_reports_every_request_to_its_end(tmp_path, rest, output):
    reports = await run_host(tmp_path, rest)
    last = reports[-1]
    assert last["runCumulative"] and last["total"]["outputTokens"] == output and last["total"]["cachedInputTokens"] == 240_000
    assert last["requests"] == {HAIKU: {"1": [10, 90_000, 0, 200, 0, 500], "2": [20, 150_000, 0, 0, 400, output - 500]}}
    usage = TurnUsage()
    for report in reports:
        turn = usage.record(report)["turn"]
    assert turn["cachedInputTokens"] == 240_000  # the closing report adds only what no earlier one held
    meter = Turn()
    for report in reports:
        meter.update(report, ("anthropic", HAIKU), START)
    assert not meter.lacking() and meter.models == {("anthropic", HAIKU): (30, 240_000, 600, output)}


def test_openai_requests_keep_their_size_in_stored_usage(tmp_path):
    db, usage = Database(tmp_path / "manager.sqlite3"), TurnUsage()
    total = 0
    for prompt in (90_000, 150_000):
        total += prompt
        stored = usage.record({"total": {"inputTokens": total}, "last": {"inputTokens": prompt, "outputTokens": 5},
                               "accountingProvider": "openai", "accountingModel": "gpt-next"})
    db.run("INSERT INTO memory(project_id,name,content,updated_at) VALUES(NULL,'review:x',?,1)",
           (json.dumps({"created_at": epoch(START), "turn_id": "t", "usage": stored}),))
    db.run("INSERT INTO executions(id,agent_id,thread_id,turn_id,model,usage,status,started_at) VALUES('e','manager','x','t','gpt-next',?,"
           "'completed',?)", (json.dumps(stored), epoch(START)))
    rows = {key[3:]: values[:4] for key, values in Capture(tmp_path).daily().items() if key[2]}
    assert rows == {(worker, band): [prompt, 0, 0, 5] for worker in (1, 7) for band, prompt in ((1, 90_000), (2, 150_000))}


def helper_transport(path, monkeypatch, thread, reports, start=START):
    clock = SimpleNamespace(now=epoch(start))
    monkeypatch.setattr(usage_transport, "time", SimpleNamespace(time=lambda: clock.now))
    transport = usage_transport.UsageTransport(path, "claude")
    marker = usage_transport.helper_project.set("project")
    try:
        transport.start({"threadId": thread, "model": HAIKU})
    finally:
        usage_transport.helper_project.reset(marker)
    ids = {"threadId": thread, "turnId": "t", "usageAttempt": 1}
    transport.observe("turn/started", ids)
    for later, report in reports:
        clock.now = epoch(start) + later
        transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": {**report, "usageAttempt": 1}})
    transport.observe("turn/completed", ids)


def test_helpers_and_emergency_repairs_keep_details(tmp_path, monkeypatch):
    Database(tmp_path / "manager.sqlite3")
    messages = [(HAIKU, claude_host.usage_counts(raw(*request)), claude_host.cache_lifetimes(raw(*request))) for request in REQUESTS]
    total = claude_host.sum_counts(counts for _, counts, _ in messages)
    helper_transport(tmp_path, monkeypatch, session(1), [(5, {
        "total": total, "last": total, "final": True, "modelUsage": {HAIKU: total},
        "requests": claude_host.request_details(messages)})])
    receipts = tmp_path / "repair" / "requests"
    receipts.mkdir(parents=True)
    parts = [emergency_repair.claude_usage(raw(*request)) for request in REQUESTS]
    (receipts / "r.json").write_text(json.dumps({"id": "r", "status": "running", "attempts": 1, "execution_attempts": [{
        "attempt": 1, "provider": "claude", "started_at": epoch(START), "model_usage": {HAIKU: emergency_repair.sum_usage(parts)},
        "requests": emergency_repair.request_details((HAIKU, part, emergency_repair.cache_lifetimes(raw(*request)))
                                                     for part, request in zip(parts, REQUESTS))}]}))
    fetch_prices(tmp_path)
    found = figure(tmp_path)
    assert found["usd"] == found["usd_best"] == pytest.approx(2 * EXACT) and not found["best_assumed"]


# -- recovery ---------------------------------------------------------------------------------------------------------

def test_recovery_gives_one_exact_figure_and_leaves_every_token(tmp_path, monkeypatch):
    path, logs = tmp_path / "data", tmp_path / "claude"
    db, mine, foreign = Database(path / "manager.sqlite3"), session(1), session(2)
    claude_turn(db, mine, REQUESTS)
    claude_turn(db, mine, REQUESTS[:1], start=START + 10, turn="second")  # the same session goes on
    write_log(logs, mine, REQUESTS[:1])
    write_log(logs, mine, REQUESTS[1:], agent=True, prefix="agent")
    write_log(logs, mine, REQUESTS[:1], start=START + 10, prefix="second")
    write_log(logs, mine, [(9, 9, 9, 9, 9)], start=START + 30, prefix="terminal")  # the owner used it outside Bot Boss
    write_log(logs, foreign, REQUESTS)
    fetch_prices(path)
    before, counted = figure(path), tokens(path)
    assert before["usd"] is None and before["best_assumed"] and before["usd_low"] <= before["usd_best"] < before["usd_high"]
    second = (1000 * .1 + 50_000 * .01 + 2000 * .125 + 300 * .5) / MILLION
    assert recover(path, NOW, roots=[logs]) == 4
    after = figure(path)
    assert after["usd"] == after["usd_best"] == after["usd_low"] == pytest.approx(EXACT + second) and not after["best_assumed"]
    assert tokens(path) == counted
    with usage_ledger.writing(path) as (conn, _):
        assert {row[0] for row in conn.execute("SELECT session FROM requests")} == {mine}
    state = Capture(path).daily()
    assert recover(path, NOW + 900, roots=[logs]) == 0 and Capture(path).daily() == state
    assert SECRET.encode() not in usage_ledger.path_of(path).read_bytes()
    # The application does it by itself for the logs its own user can read.
    other = tmp_path / "other"
    claude_turn(Database(other / "manager.sqlite3"), mine, REQUESTS)
    monkeypatch.setenv("AI_MANAGER_USAGE_LOGS", str(logs))
    fetch_prices(other)
    assert figure(other)["usd"] == pytest.approx(EXACT)


def test_an_incomplete_log_leaves_the_rest_unknown(tmp_path):
    path, logs = tmp_path / "data", tmp_path / "claude"
    claude_turn(Database(path / "manager.sqlite3"), session(1), REQUESTS)
    write_log(logs, session(1), REQUESTS[1:])
    fetch_prices(path)
    before = figure(path)
    recover(path, NOW, roots=[logs])
    after = figure(path)
    assert before["usd_low"] < after["usd_low"] < EXACT < after["usd_high"] < before["usd_high"]
    assert after["usd_low"] <= after["usd_best"] <= after["usd_high"] and after["best_assumed"]


def run_script(*args, **more):
    return subprocess.run([sys.executable, str(ROOT / "scripts/usage_sync.py"), *map(str, args)], capture_output=True, timeout=60,
                          check=True, **more)


def test_extract_and_import_hold_numbers_and_ids_only(tmp_path):
    path, logs = tmp_path / "data", tmp_path / "worker"
    db = Database(path / "manager.sqlite3")
    claude_turn(db, session(1), REQUESTS, role="worker")
    write_log(logs, session(1), REQUESTS)
    log = write_log(logs, session(2), REQUESTS)
    write_log(logs, session(3), REQUESTS, start=202612262300)  # before the statistics
    (log.parent / "link.jsonl").symlink_to(log)
    os.mkfifo(log.parent / "pipe.jsonl")  # never waited for
    with log.open("a") as stream:
        stream.write('{"type":"assistant","usage" broken\n' + log_line("not a session", "m", epoch(START), raw(1, 1, 1, 1, 1)) + "\n"
                     + log_line(session(2), "bad id " + SECRET, epoch(START), raw(1, 1, 1, 1, 1)) + "\n")
    raw_doc = run_script("extract", "--logs", logs, "--logs", tmp_path / "absent").stdout
    doc = json.loads(raw_doc)
    assert len(doc["requests"]) == 4 and b"PRIVATE" not in raw_doc
    assert doc["requests"][0] == [session(1), "msg_0", HAIKU, epoch(START) + 5, 1000, 50_000, 2000, 2000, 0, 300]
    fetch_prices(path)
    counted = tokens(path)
    result = json.loads(run_script("--data", path, "import", input=raw_doc).stdout)
    assert result["requests_read"] == 4 and result["of_sessions_lacking_details"] == result["new_or_larger"] == 2
    assert result["unknown_before"] == {"cache_writes_without_lifetime": 6000, "tokens_without_prompt_size": 208_500}
    assert set(result["unknown_after"].values()) == {0}
    assert figure(path)["usd"] == pytest.approx(EXACT) and tokens(path) == counted
    again = json.loads(run_script("--data", path, "import", input=raw_doc).stdout)
    assert again["new_or_larger"] == 0 and again["unknown_before"] == again["unknown_after"] == result["unknown_after"]
    text = json.dumps(export(path, 0, [20261227], now=NOW))
    assert "PRIVATE" not in text and session(1) not in text and "msg_0" not in text


@pytest.mark.parametrize("change", [
    {"version": 2}, {"text": "x"}, {"requests": [[session(1), "m", HAIKU, 1, 1, 1, 1, 1, 1]]},
    {"requests": [["x", "m", HAIKU, 1, 1, 1, 1, 1, 1, 1]]}, {"requests": [[session(1), "a b", HAIKU, 1, 1, 1, 1, 1, 1, 1]]},
    {"requests": [[session(1), "m", "two words", 1, 1, 1, 1, 1, 1, 1]]}, {"requests": [[session(1), "m", HAIKU, 1, "1", 1, 1, 1, 1, 1]]}])
def test_import_refuses_anything_but_requests(tmp_path, change, monkeypatch, capsys):
    Database(tmp_path / "manager.sqlite3")
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps({"version": 1, "requests": [], **change}).encode()))
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["usage", "--data", str(tmp_path), "import"])
    with pytest.raises(SystemExit) as stopped:
        usage_cli.main()
    assert stopped.value.code == 1 and not usage_ledger.path_of(tmp_path).exists()


@pytest.mark.parametrize("folded_first", [False, True])
def test_recovered_details_survive_folding_and_reach_main(tmp_path, folded_first):
    main, vm, logs = tmp_path / "main", tmp_path / "vm", tmp_path / "worker"
    Database(main / "manager.sqlite3")
    claude_turn(Database(vm / "manager.sqlite3"), session(1), REQUESTS)
    write_log(logs, session(1), REQUESTS)
    config, later = config_for(vm), epoch(202612301200)

    def collected(now):
        usage_sync.cycle(main, config, pull=remote_pull(vm, now=now), fetch=PROVIDER_DOCS.__getitem__, now=now)
        view = usage_sync.combined_view(main, config, now=now)
        return view["api_equivalent"], sum(sum(row[4:8]) for row in view["rows"])

    first, counted = collected(NOW)
    assert first["usd"] is None
    requests, _ = extract([logs], NOW)
    if folded_first:
        maintain(vm, later)
        assert collected(later)[0]["usd"] is None
    assert import_requests(vm, requests, later if folded_first else NOW)["new_or_larger"] == 2
    maintain(vm, later)
    assert Capture(vm).settled > 20261227
    found, total = collected(later + 900)
    assert found["usd"] == found["usd_best"] == pytest.approx(EXACT) and total == counted
    january = epoch(202701201200)
    fetch_prices(vm, january)  # its requests are no longer kept, its details are
    with usage_ledger.writing(vm) as (conn, _):
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
    assert figure(vm, january)["usd"] == pytest.approx(EXACT)


def test_helper_minutes_and_emergency_receipts_are_recovered(tmp_path, monkeypatch):
    path, logs = tmp_path / "data", tmp_path / "claude"
    Database(path / "manager.sqlite3")
    first, both = (claude_host.usage_counts(raw(*map(sum, zip(*REQUESTS[:n])))) for n in (1, 2))
    # The first report, then the final total two minutes later.
    helper_transport(path, monkeypatch, session(1), [
        (5, {"total": first, "last": first, "runCumulative": True, "modelUsage": {HAIKU: first}}),
        (6, {"total": both, "last": both, "runCumulative": True, "modelUsage": {HAIKU: both}}),
        (125, {"total": both, "last": both, "final": True, "modelUsage": {HAIKU: both}})])
    monkeypatch.undo()
    (path / "claude-threads").mkdir()
    for number in (1, 4):
        thread = path / "claude-threads" / f"{session(number)}.json"
        thread.write_text("{}")
        os.utime(thread, (epoch(START), epoch(START)))
    receipts = path / "repair" / "requests"
    receipts.mkdir(parents=True)
    usage = emergency_repair.sum_usage(emergency_repair.claude_usage(raw(*request)) for request in REQUESTS)
    (receipts / "r.json").write_text(json.dumps({"id": "r", "status": "running", "attempts": 1, "session": session(3), "execution_attempts": [{
        "attempt": 1, "provider": "claude", "started_at": epoch(START), "finished_at": epoch(START) + 60, "model_usage": {HAIKU: usage}}]}))
    for number in (1, 3):
        write_log(logs, session(number), REQUESTS)
    fetch_prices(path)
    counted = tokens(path)
    assert figure(path)["usd"] is None
    for _ in range(2):
        recover(path, NOW, roots=[logs])
        maintain(path, NOW)
        assert figure(path)["usd"] == pytest.approx(2 * EXACT) and tokens(path) == counted
        maintain(path, epoch(202612301200))


def test_an_ambiguous_helper_minute_stays_unknown(tmp_path):
    Database(tmp_path / "manager.sqlite3")
    for project in ("a", "b"):
        report = usage_base.Totals()
        report.add(START, project, ("anthropic", HAIKU), (1, 2, 30, 4), category=7, band=1)
        usage_ledger.change_helper(tmp_path, None, report)
    before = Capture(tmp_path).daily()
    with usage_ledger.writing(tmp_path) as (conn, meta):
        usage_ledger.keep_requests(conn, meta, {(session(1), "m"): (HAIKU, epoch(START), 1, 2, 30, 0, 30, 4)}, {session(1)}, {}, NOW)
        usage_ledger.refine_helpers(conn, meta, minute(NOW))
    assert Capture(tmp_path).daily() == before


# -- one figure -------------------------------------------------------------------------------------------------------

def estimated(evidence=None, **details):
    doc = usage_prices.record(usage_prices.model_doc("anthropic", HAIKU), usage_prices.parse(
        "anthropic", PROVIDER_DOCS["anthropic"])[0][HAIKU], epoch(START))
    found = usage_prices.estimate(usage_prices.Timeline(doc), START, details.pop("tokens"), NOW, model=1, evidence=evidence, **details)
    assert found["usd_low"] <= found["usd_best"] <= found["usd_high"]
    return found["usd_best"] * MILLION


def test_the_best_figure_follows_configuration_then_evidence_then_the_default():
    evidence = usage_prices.Evidence({1: "anthropic"})
    writes = (0, 0, 1000, 0)
    assert estimated(evidence, tokens=writes, band=1, worker=2) == pytest.approx(200)  # workers run with the 1-hour cache
    assert estimated(evidence, tokens=writes, band=1, worker=1) == pytest.approx(125)  # default: 5 minutes
    evidence.add(1, 1, 1, (0, 0, 40, 0, *[0] * 6, 10, 30))
    evidence.add(1, 8, 1, (0, 0, 10, 0, *[0] * 6, 10, 0))
    assert estimated(evidence, tokens=writes, band=1, worker=1) == pytest.approx(125 * .25 + 200 * .75)
    assert estimated(evidence, tokens=writes, band=1, worker=8) == pytest.approx(125)  # each worker type has its own share
    assert estimated(evidence, tokens=writes, band=1, worker=2) == pytest.approx(200)
    outputs = (0, 0, 0, 1000)
    assert estimated(evidence, tokens=outputs) == pytest.approx(500)  # default: the price below the size limit
    evidence.add(1, 2, 1, (0, 0, 0, 100, *[0] * 8))
    evidence.add(1, 3, 4, (0, 0, 0, 300, *[0] * 8))
    assert estimated(evidence, tokens=outputs) == pytest.approx(500 * .25 + 2500 * .75)
    assert estimated(evidence, tokens=outputs, band=1) == pytest.approx(500)


def test_every_price_has_a_best_figure_and_unknown_prices_none(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    claude_turn(db, session(1), REQUESTS)
    claude_turn(db, session(2), REQUESTS, model="claude-opus-9-9", start=START + 100)
    fetch_prices(tmp_path)
    for chosen in ({}, {"begin": "2026-12-27T09:00", "stop": "2026-12-27T12:00"}, {"start": "2026-12-27", "end": "2026-12-27"}):
        view = usage_sync.local_view(tmp_path, MAIN, now=NOW, **chosen)
        prices = {row[3]: row[-1] for row in view["rows"] if row[3]}
        known, missing = prices[model_id("anthropic", HAIKU)], prices[model_id("anthropic", "claude-opus-9-9")]
        assert known["usd_low"] <= known["usd_best"] < known["usd_high"] and known["best_assumed"] and known["usd"] is None
        assert missing["usd_best"] is None and not missing["best_assumed"]
        total = view["api_equivalent"]
        assert total["usd_best"] is None and total["known_usd_best"] == known["usd_best"] and total["best_assumed"]
