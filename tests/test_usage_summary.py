import json
import sys
from collections import defaultdict
from datetime import datetime, timezone

import pytest
from test_usage_accounting import STEPS

from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.history import pack
from ai_manager.office_chats import ask
from ai_manager.providers import ClaudeServer
from ai_manager.usage_base import Totals, identity, model_id
from ai_manager.usage_ledger import change_helper
from ai_manager.usage_summary import daily_summary, local_model_catalog
from ai_manager.usage_transport import UsageTransport, helper_project


def utc(hour):
    return datetime(2026, 12, 28, hour, tzinfo=timezone.utc).timestamp()


def helper(path, project, when, models, before=None):
    """Record one helper report the way the transport does. Returns it, to be corrected by a later one."""
    report = Totals()
    for key, tokens in models.items():
        report.add(when, project, key, tokens, category=7)
    change_helper(path, before, report)
    return report


def by_dimension(summary):
    # Compare the original accounting totals, summed across the new worker dimension.
    totals = defaultdict(lambda: [0] * 8)
    for row in summary["rows"]:
        for index, value in enumerate(row[3:11]):
            totals[tuple(row[:3])][index] += value
    return {key: tuple(values) for key, values in totals.items() if any(values)}


def event(conn, kind, at, payload, *, project=None, task=None, execution=None, archived=False):
    payload = json.dumps(payload)
    if archived:
        payload = pack(conn, payload, at)
    conn.execute("INSERT INTO events(kind,project_id,task_id,execution_id,payload,created_at) VALUES(?,?,?,?,?,?)",
                 (kind, project, task, execution, payload, at))


def native_usage(input_tokens, cached, output):
    return {"inputTokens": input_tokens, "cachedInputTokens": cached, "outputTokens": output,
            "reasoningOutputTokens": output // 2}


def test_backfill_uses_retained_turns_and_counts_jobs_and_rounds_once(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    with db.transaction() as conn:
        conn.execute("""INSERT INTO projects(id,name,path,status,agent_id,created_at,updated_at)
            VALUES('retired','PRIVATE PROJECT','/private/path','removed','hidden',?,?)""", (utc(12), utc(22)))
        conn.execute("""INSERT INTO tasks(id,project_id,description,state,rounds,fast,created_at,updated_at)
            VALUES('t','retired','PRIVATE TASK','done',2,1,?,?)""", (utc(12), utc(22)))
        for execution, task, project, thread, turn, model in [
            ("manager", None, None, "m", "m2", "gpt-future"),
            ("worker", "t", "retired", "w", "w1", "gpt-future"),
            ("same-replayed-turn", "t", "retired", "w", "w1", "gpt-future"),
            ("merge-only", "t", "retired", None, None, "gpt-future"),
            ("missing", "t", "retired", "w", "w2", "gpt-future"),
        ]:
            conn.execute("""INSERT INTO executions(id,task_id,project_id,agent_id,thread_id,turn_id,model,status,
                output,started_at) VALUES(?,?,?,'private-agent',?,?,?,'completed','PRIVATE OUTPUT',?)""",
                         (execution, task, project, thread, turn, model, utc(19)))
        for turn, at in [("m1", utc(19)), ("m2", utc(20))]:
            report = {"threadId": "m", "turnId": turn, "tokenUsage": {
                "total": native_usage(300, 180, 120), "last": native_usage(20, 15, 7)}}
            event(conn, "thread/tokenUsage/updated", at, report, execution="manager", archived=True)
            event(conn, "thread/tokenUsage/updated", at, report, execution="manager")
        for execution, total in [("worker", (100, 65, 20)), ("worker", (143, 92, 37)),
                                 ("same-replayed-turn", (100, 65, 20)), ("same-replayed-turn", (143, 92, 37))]:
            report = {"threadId": "w", "turnId": "w1", "tokenUsage": {
                "total": native_usage(*total), "last": native_usage(100, 65, 20),
                "accountingProvider": "openai", "accountingModel": "gpt-rerouted-2026-12-28"}}
            event(conn, "thread/tokenUsage/updated", utc(20), report, execution=execution)
        # A stored row is a fallback only. Its deliberately larger total must not be added to events.
        conn.execute("UPDATE executions SET usage=? WHERE id='worker'",
                     (json.dumps({"turn": native_usage(1000, 0, 1000)}),))
        for hour, rounds in [(19, 0), (19, 1), (20, 1), (21, 2), (22, 2)]:
            event(conn, "task.round", utc(hour), {"rounds": rounds}, project="retired", task="t")
        for hour in (19, 21):
            event(conn, "worker.finished", utc(hour), {"status": "done"}, project="retired", task="t")
    snapshot = daily_summary(tmp_path)
    assert snapshot == daily_summary(tmp_path)
    assert "PRIVATE" not in json.dumps(snapshot) and "gpt-" not in json.dumps(snapshot)
    project = identity("project", "retired")[0]
    manager = model_id("openai", "gpt-future")
    worker = model_id("openai", "gpt-rerouted-2026-12-28")
    assert by_dimension(snapshot) == {
        (20261228, 0, manager): (5, 15, 0, 7, 0, 0, 0, 0),
        (20261229, 0, manager): (5, 15, 0, 7, 0, 0, 0, 0),
        (20261229, project, worker): (51, 92, 0, 37, 0, 0, 0, 0),
        (20261228, project, 0): (0, 0, 0, 0, 1, 1, 1, 0),
        (20261229, project, 0): (0, 0, 0, 0, 0, 1, 0, 0),
    }
    filtered = daily_summary(tmp_path, start="2026-12-29", end="2026-12-29")
    assert filtered["instance_id"] == snapshot["instance_id"]
    assert all(row[0] == 20261229 for row in filtered["rows"])
    assert local_model_catalog(tmp_path)[worker] == ("openai", "gpt-rerouted-2026-12-28")


def test_fallback_review_and_emergency_receipts(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    db.run("INSERT INTO executions(id,agent_id,model,usage,status,started_at) VALUES(?,?,?,?,?,?)",
           ("legacy", "manager", "gpt-legacy", json.dumps({"last": native_usage(25, 15, 3)}), "completed", utc(20)))
    db.run("INSERT INTO memory(project_id,name,content,updated_at) VALUES(NULL,?,?,?)",
           ("review:legacy", json.dumps({"created_at": utc(20), "usage": {"turn": native_usage(4, 2, 7)}}), utc(20)))
    directory = tmp_path / "repair" / "requests"
    directory.mkdir(parents=True)
    attempt = {"attempt": 1, "provider": "claude", "model": "claude-alias", "started_at": utc(19),
               "usage": {"uncached_input_tokens": 1234}, "model_usage": {
                   "claude-next": {"uncached_input_tokens": 5, "cached_input_tokens": 8,
                                   "cache_creation_input_tokens": 20, "output_tokens": 15},
                   "claude-another": {"uncached_input_tokens": 7, "output_tokens": 1}}}
    (directory / "receipt.json").write_text(json.dumps({
        "id": "receipt", "status": "succeeded", "attempts": 3, "updated_at": utc(23), "completed_at": utc(20),
        "instructions": "PRIVATE RECEIPT",
        "execution_attempts": [attempt, attempt, {"attempt": 2, "provider": "codex", "started_at": utc(20)}]}))
    summary = daily_summary(tmp_path)
    assert by_dimension(summary) == {
        (20261228, 0, 0): (0, 0, 0, 0, 0, 1, 0, 0),
        (20261228, 0, model_id("anthropic", "claude-next")): (5, 8, 20, 15, 0, 0, 0, 0),
        (20261228, 0, model_id("anthropic", "claude-another")): (7, 0, 0, 1, 0, 0, 0, 0),
        (20261229, 0, 0): (2, 2, 0, 7, 1, 1, 0, 1),
        (20261229, 0, model_id("openai", "")): (0, 0, 0, 0, 0, 0, 1, 0),
        (20261229, 0, model_id("openai", "gpt-legacy")): (10, 15, 0, 3, 0, 0, 0, 0),
    }
    assert "PRIVATE RECEIPT" not in json.dumps(summary)
    assert daily_summary(tmp_path, start="2026-12-30")["rows"] == []


def test_transport_without_a_data_directory_still_annotates_usage(monkeypatch):
    from ai_manager import usage_transport

    def unexpected_write(*args):
        pytest.fail("A standalone transport must not write counters")

    monkeypatch.setattr(usage_transport, "change_helper", unexpected_write)
    transport = UsageTransport(None, "codex")
    project = helper_project.set("project")
    try:
        transport.start({"threadId": "thread", "model": "gpt-next"})
    finally:
        helper_project.reset(project)
    ids = {"threadId": "thread", "turnId": "active"}
    report = {"total": native_usage(10, 6, 3), "last": native_usage(4, 2, 2)}
    transport.observe("turn/started", ids)
    transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": report})
    transport.observe("turn/completed", ids)
    assert report["accountingProvider"] == "openai"
    assert report["accountingModel"] == "gpt-next"


def test_transport_keeps_partial_usage_across_restart_and_ignores_replayed_updates(tmp_path):
    Database(tmp_path / "manager.sqlite3")
    transport = UsageTransport(tmp_path, "codex")
    project = helper_project.set("project")
    try:
        transport.start({"threadId": "thread", "model": "requested"})
    finally:
        helper_project.reset(project)
    ids = {"threadId": "thread", "turnId": "active"}
    transport.observe("turn/started", ids)
    transport.observe("model/rerouted", {**ids, "toModel": "gpt-next"})
    report = {"total": native_usage(10, 6, 3), "last": native_usage(4, 2, 2)}
    transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": report})
    transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": report})
    transport.reset()
    transport = UsageTransport(tmp_path, "codex")
    transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": report})
    transport.observe("turn/completed", ids)
    row, = daily_summary(tmp_path)["rows"]
    assert row[1:] == [identity("project", "project")[0], model_id("openai", "gpt-next"), 2, 2, 0, 2, 0, 0, 0, 0, 7, 0, 0, 1, 0, 0]
    state = (tmp_path / "usage" / "ledger-v3.sqlite3").read_bytes()
    assert b"thread" not in state and b"active" not in state


@pytest.mark.asyncio
async def test_helper_through_claude_transport_uses_authoritative_per_model_totals(tmp_path):
    fake = tmp_path / "claude"
    stream = (
        "out({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'text'}}})\n"
        "out({'type': 'stream_event', 'event': {'type': 'content_block_delta', "
        "'delta': {'type': 'text_delta', 'text': 'ab'}}})\n"
    )
    fake.write_text(STEPS.format(python=sys.executable).replace("out({'type': 'result'", stream + "out({'type': 'result'"))
    fake.chmod(0o700)
    settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
    Database(settings.db_path)
    server = ClaudeServer(settings, native=True)
    try:
        assert await ask(server, tmp_path, "PRIVATE INSTRUCTIONS", "PRIVATE PROMPT",
                         {"model": "claude-haiku-5-5", "effort": "low"}, 10, project_id="helper") == "ab"
    finally:
        await server.close()
    summary = daily_summary(settings.data_dir)
    assert {row[2]: row[3:] for row in summary["rows"]} == {
        model_id("anthropic", "claude-opus-5-5"): [15, 600, 40, 3000, 0, 0, 0, 0, 7, 0, 0, 1, 0, 0],
        model_id("anthropic", "claude-haiku-5-5"): [1, 0, 0, 1000, 0, 0, 0, 0, 7, 0, 0, 1, 0, 0],
    }
    assert b"PRIVATE" not in (settings.data_dir / "usage" / "ledger-v3.sqlite3").read_bytes()
    other = tmp_path / "another-installation"
    Database(other / "manager.sqlite3")
    assert daily_summary(other)["instance_id"] != summary["instance_id"]


def test_identity_collision_is_reported(tmp_path, monkeypatch):
    from ai_manager import usage_base

    Database(tmp_path / "manager.sqlite3")
    original = usage_base.identity
    monkeypatch.setattr(usage_base, "identity", lambda kind, *parts: (1, original(kind, *parts)[1]))
    helper(tmp_path, "project", 202612281200, {("", ""): (1, 0, 0, 0)})
    with pytest.raises(ValueError, match="identity collision"):
        daily_summary(tmp_path)


def test_claude_attempts_replace_provisional_usage_and_keep_missing_attempts(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    old = {"inputTokens": 4, "cachedInputTokens": 3, "outputTokens": 2}
    final = {"inputTokens": 30, "cachedInputTokens": 12, "outputTokens": 6}
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,agent_id,thread_id,turn_id,model,status,started_at)
            VALUES('m','manager','thread','turn','claude-alias','completed',?)""", (utc(19),))
        for attempt in (1, 2, 3):
            ids = {"threadId": "thread", "turnId": "turn", "usageAttempt": attempt}
            event(conn, "turn/started", utc(19), ids, execution="m")
            if attempt == 1:
                continue
            until = {2: [old, final, old], 3: [old]}[attempt]
            for values in until:
                payload = {**ids, "tokenUsage": {"usageAttempt": attempt, "runCumulative": True,
                           "accountingProvider": "anthropic", "total": values, "last": values,
                           "modelUsage": {"claude-actual-v2": values}}}
                event(conn, "thread/tokenUsage/updated", utc(19), payload, execution="m")
    assert by_dimension(daily_summary(tmp_path)) == {
        (20261228, 0, model_id("anthropic", "claude-actual-v2")): (19, 15, 0, 8, 0, 0, 0, 0),
        (20261228, 0, 0): (0, 0, 0, 0, 0, 0, 1, 0),
    }


def test_concurrent_helpers_and_cli_share_the_same_daily_counters(tmp_path, monkeypatch, capsys):
    from concurrent.futures import ThreadPoolExecutor

    from ai_manager.cli import main

    Database(tmp_path / "manager.sqlite3")

    def record(_):
        helper(tmp_path, "stored-project", 202612281200, {("anthropic", "claude-new"): (2, 3, 4, 5)})

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(record, range(12)))
    monkeypatch.setenv("AI_MANAGER_DATA", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["cli", "usage-summary", "--end", "2026-12-28"])
    main()
    output = capsys.readouterr().out
    summary = json.loads(output)
    assert summary == daily_summary(tmp_path)
    assert summary["rows"][0][3:7] == [24, 36, 48, 60]
    assert "claude-new" not in output and "stored-project" not in output


def earlier_counter(path, rows, revision=5):
    """The helper counter file of the version before minute detail: {(day, project, model): tokens}."""
    ids, models, out = {}, {}, []
    for (when, project, model), tokens in rows.items():
        (project_id, project_witness), (key, witness) = identity("project", project), identity("model", *model)
        ids.update({project_id: project_witness, key: witness})
        models[key] = model
        out.append([when, project_id, key, *tokens, 0, 0, 0, 0])
    (path / "usage").mkdir(exist_ok=True)
    target = path / "usage" / "daily-v1.json"
    target.write_text(json.dumps({"installation": "earlier-installation", "rows": sorted(out), "ids": sorted(ids.items()),
                                  "models": sorted(models.items()), "revision": revision}))
    return target


def test_earlier_counters_keep_their_identity_and_lose_pre_start_and_undated_rows(tmp_path):
    from ai_manager.usage_protocol import encode
    from ai_manager.usage_protocol import snapshot as validate
    from ai_manager.usage_summary import INSTANCE_KEY, maintain

    model = ("openai", "gpt-next")
    db = Database(tmp_path / "manager.sqlite3")
    counter = earlier_counter(tmp_path, {
        (0, "project", model): (900, 0, 0, 0), (20261226, "old project", model): (800, 0, 0, 0),
        (20261227, "project", model): (12, 3, 4, 5)})
    raw = counter.read_bytes()
    db.run("DELETE FROM settings WHERE key=?", (INSTANCE_KEY,))
    Database(db.path)
    before = daily_summary(tmp_path)
    assert before["instance_id"] == identity("machine", "earlier-installation")[0]
    assert counter.read_bytes() == raw  # reading for an export changes nothing
    maintain(tmp_path, utc(12))
    assert not counter.exists()
    after = daily_summary(tmp_path)
    assert after == before and after["counter_revision"] == 5
    assert [row[0] for row in after["rows"]] == [20261227]
    assert after["rows"][0][3:] == [12, 3, 4, 5, 0, 0, 0, 0, 7, 0, 0, 0, 0, 0]
    assert identity("project", "old project")[0] not in {item[0] for item in after["ids"]}
    # The same file again, as after an interrupted import, counts nothing twice. A changed one is a real addition.
    counter.write_bytes(raw)
    maintain(tmp_path, utc(12))
    assert daily_summary(tmp_path) == before
    helper(tmp_path, "project", 202612281200, {model: (1, 0, 0, 0)})
    assert daily_summary(tmp_path)["counter_revision"] == 6
    validate({**json.loads(encode(daily_summary(tmp_path))), "detail": {}, "minutes": []})


def test_backfill_pairs_execution_boundaries_and_keeps_time_off_model_rows(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    start = utc(18)
    with db.transaction() as conn:
        conn.execute("""INSERT INTO projects(id,name,path,agent_id,created_at,updated_at)
            VALUES('p','Name','/some/path','random-id',?,?)""", (start, start))
        conn.execute("""INSERT INTO tasks(id,project_id,description,state,rounds,harness,created_at,updated_at)
            VALUES('t','p','Task','done',1,'{"id":"visual","name":"Visual"}',?,?)""", (start, start))
        for eid, task, project, agent, thread, turn in [
            ("work", "t", "p", "other-random-id", "worker", "b"),
            ("replay", "t", "p", "other-random-id", "worker", "a"),
            ("checks", "t", "p", "other-random-id", None, None),
            ("manager", None, "p", "manager", "manager", "c"),
            ("unknown", None, "p", "unknown-agent", "old", "d"),
        ]:
            conn.execute("""INSERT INTO executions(id,task_id,project_id,agent_id,thread_id,turn_id,model,status,
                started_at,finished_at,latency_ms) VALUES(?,?,?,?,?,?,?,'completed',?,?,?)""",
                         (eid, task, project, agent, thread, turn, "gpt-next", start, start + 3000, 3000000))

        for eid, attempt, begin, finish in (("work", "a", 10, 20), ("replay", "a", 10, 20), ("work", "b", 700, 730)):
            ids = {"threadId": "worker", "turnId": attempt}
            event(conn, "worker.started", start + begin, ids, project="p", execution=eid)
            event(conn, "turn/completed", start + finish, ids, project="p", execution=eid)
        event(conn, "task.round", start + 400, {"rounds": 1}, project="p", task="t")
        event(conn, "worker.finished", start + 1500, {"status": "done"}, project="p", task="t", execution="work")
        ids = {"threadId": "manager", "turnId": "c"}
        event(conn, "turn/started", start + 30, {**ids, "usageAttempt": 1}, project="p", execution="manager")
        event(conn, "usage/attemptFinished", start + 35, {**ids, "usageAttempt": 1}, project="p", execution="manager")
        event(conn, "turn/started", start + 40, {**ids, "usageAttempt": 2}, project="p", execution="manager")
        event(conn, "thread/tokenUsage/updated", start + 43, {**ids, "tokenUsage": {
            "usageAttempt": 2, "accountingProvider": "anthropic", "final": True,
            "modelUsage": {"claude-first": native_usage(8, 0, 7), "claude-second": native_usage(12, 0, 5)}}},
              execution="manager")
        event(conn, "turn/completed", start + 45, ids, project="p", execution="manager")
    rows = daily_summary(tmp_path)["rows"]
    assert {row[11]: row[12:14] for row in rows if row[2] == 0} == {0: [0, 1], 1: [10000, 0], 3: [40000, 0]}
    assert sorted((row[3], row[11:14]) for row in rows if row[2]) == [(8, [1, 0, 0]), (12, [1, 0, 0])]
    visual, = (row for row in rows if row[11] == 3)
    assert visual[7:9] == [1, 1]
