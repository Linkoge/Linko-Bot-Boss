"""Minute detail of usage: the start date, backfill, ranges, pruning, helper minutes, collection and upgrades."""

import copy
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from ai_manager import (
    claude_host,
    emergency_repair,
    usage_archive,
    usage_base,
    usage_cli,
    usage_detail,
    usage_ledger,
    usage_summary,
    usage_sync,
    usage_transport,
)
from ai_manager.db import Database
from ai_manager.usage_base import Totals, detail_digest, epoch, identity, minute, model_id
from ai_manager.usage_protocol import accept, daily_only_export, export
from ai_manager.usage_summary import Capture, daily_summary, maintain

NIGHT, TEN = "2026-12-27T00:00", "2026-12-27T10:00"
NOW = epoch(202612271800)
MAIN = usage_sync.Config()
MODEL = ("openai", "gpt-next")


def no_prices(provider):
    raise OSError("offline")


def add_event(conn, kind, at, payload, *, project=None, task=None, execution=None):
    conn.execute("INSERT INTO events(kind,project_id,task_id,execution_id,payload,created_at) VALUES(?,?,?,?,?,?)",
                 (kind, project, task, execution, json.dumps(payload), at))


def turn(db, name, start, reports, finish=None, *, project=None, task=None, role="manager", model="gpt-next"):
    """One provider turn with growing totals: `reports` is [(minute, fresh input so far)], each with one output token."""
    begin, finish = epoch(start), epoch(finish or reports[-1][0])
    ids = {"threadId": name, "turnId": "turn"}
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,project_id,task_id,agent_id,thread_id,turn_id,model,status,
            started_at,finished_at) VALUES(?,?,?,?,?,'turn',?,'completed',?,?)""",
                     (name, project, task, role, name, model, begin, finish))
        add_event(conn, "turn/started", begin, ids, project=project, task=task, execution=name)
        before = 0
        for number, (when, total) in enumerate(reports, 1):
            usage = {"total": {"inputTokens": total, "outputTokens": number},
                     "last": {"inputTokens": total - before, "outputTokens": 1}}
            before = total
            add_event(conn, "thread/tokenUsage/updated", epoch(when), {**ids, "tokenUsage": usage},
                      project=project, task=task, execution=name)
        add_event(conn, "turn/completed", finish, ids, project=project, task=task, execution=name)


def add_task(db, name, project, done, repairs=(), harness="coding"):
    with db.transaction() as conn:
        conn.execute("""INSERT OR IGNORE INTO projects(id,name,path,agent_id,created_at,updated_at)
            VALUES(?,?,?,'agent',1,1)""", (project, f"PRIVATE {project}", f"/private/{project}"))
        conn.execute("""INSERT INTO tasks(id,project_id,description,state,rounds,harness,created_at,updated_at)
            VALUES(?,?,'PRIVATE TASK','done',?,?,1,?)""",
                     (name, project, len(repairs), json.dumps({"id": harness}), epoch(done)))
        for number, when in enumerate(repairs, 1):
            add_event(conn, "task.round", epoch(when), {"rounds": number}, project=project, task=name)
        add_event(conn, "worker.finished", epoch(done), {"status": "done"}, project=project, task=name)


def earlier_counter(path, rows, installation="installation", revision=7):
    """The helper counter file of the version before minute detail."""
    project, model = identity("project", "p"), identity("model", *MODEL)
    (path / "usage").mkdir(exist_ok=True, parents=True)
    (path / "usage" / "daily-v1.json").write_text(json.dumps({
        "installation": installation, "revision": revision, "ids": [list(project), list(model)],
        "models": [[model[0], list(MODEL)]],
        "rows": [[when, project[0], model[0], fresh, 0, 0, 0, 0, 0, 0, 0, 7, 0, 0] for when, fresh in rows]}))


def earlier_export(path, monkeypatch, checkpoint=0, now=NOW):
    """What the version before minute detail sends: it knows no start date and includes undated usage."""
    with monkeypatch.context() as patch:
        patch.setattr(usage_base, "START_DAY", 20200101)
        doc = json.loads(json.dumps(daily_only_export(export(path, checkpoint, now=now))))
    undated = next(row for row in doc["rows"] if row[11] == 7)
    return {**doc, "rows": [[0, *undated[1:]], *doc["rows"]]}


def helper(path, when, tokens, before=None, project="p"):
    report = Totals()
    report.add(when, project, MODEL, (tokens, 0, 0, 0), category=7)
    usage_ledger.change_helper(path, before, report)
    return report


def spent(view):
    return sum(sum(row[4:8]) for row in view["rows"])


def column(view, name):
    index = view["columns"].index(name)
    return sum(row[index] for row in view["rows"])


def both(path, now=NOW, **chosen):
    """The same question to the installation's own view and to Main's combined view."""
    usage_sync.cycle(path, MAIN, fetch=no_prices, now=now)
    return (usage_sync.local_view(path, MAIN, now=now, **chosen), usage_sync.combined_view(path, MAIN, now=now, **chosen))


def remote_pull(*paths, now=NOW, calls=None, daily_only=()):
    """A pull that answers like each installation's forced command, through a JSON round trip."""
    names = {path.name: path for path in paths}

    def pull(alias, checkpoint, days=()):
        if calls is not None:
            calls.append((alias, tuple(days)))
        doc = export(names[alias], checkpoint, days, now=now)
        return json.loads(json.dumps(daily_only_export(doc) if alias in daily_only else doc))
    return pull


def config_for(*paths):
    return usage_sync.Config((usage_sync.Source(1, 1), *(usage_sync.Source(slot, slot, path.name)
                                                         for slot, path in enumerate(paths, 2))))


def test_from_ten_excludes_the_night_splits_the_crossing_turn_and_names_unknown_time(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    earlier_counter(tmp_path, [(0, 9000), (20261226, 8000), (20261227, 500)])
    turn(db, "night", 202612270345, [(202612270350, 1000)])
    turn(db, "crossing", 202612270950, [(202612270955, 100), (202612271005, 250), (202612271020, 400)])
    turn(db, "late", 202612271130, [(202612271135, 70)])
    whole = usage_sync.local_view(tmp_path, MAIN, now=NOW)
    assert spent(whole) == 1000 + 1 + 400 + 3 + 70 + 1 + 500
    assert whole["range"]["precision"] == "day" and whole["range"]["exact"]
    for view in both(tmp_path, begin=TEN):
        assert spent(view) == 300 + 2 + 70 + 1  # only the reports after 10:00 of the crossing turn
        assert column(view, "elapsed_ms") == (20 + 5) * 60000
        assert view["range"] == {
            "requested": {"from": TEN}, "timezone": "Asia/Tbilisi", "precision": "minute", "from": TEN, "to": None,
            "to_is_exclusive": True, "statistics_start": NIGHT, "minute_detail_from": NIGHT, "bucket_minutes": 5,
            "exact": True, "whole_days": []}
        assert view["unknown_time"]["tokens"] == 500
        unknown, = view["unknown_time"]["days"]
        assert (unknown["day"], unknown["included"], unknown["fresh_input"]) == (20261227, False, 500)
    for view in both(tmp_path, begin=NIGHT, stop=TEN):
        assert spent(view) == 1001 + 101
        assert column(view, "elapsed_ms") == (5 + 10) * 60000
    for view in both(tmp_path):
        assert spent(view) == spent(whole) and view["unknown_time"] == {"tokens": 0, "days": []}
    # A range of complete days includes the unknown-time amount and still names it.
    for view in both(tmp_path, begin=NIGHT, stop="2026-12-28T00:00"):
        assert spent(view) == spent(whole) and view["unknown_time"]["tokens"] == 0
        assert view["unknown_time"]["days"][0]["included"]


def test_statistics_begin_on_the_first_tbilisi_minute_of_27_december(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "before", 202612262350, [(202612262359, 1000)])
    turn(db, "first", 202612270000, [(202612270000, 10)], 202612270001)
    turn(db, "crossing", 202612262350, [(202612262355, 600), (202612262359, 700), (202612270001, 720)], 202612270010)
    add_task(db, "old", "p", 202612262359, [202612262358])
    add_task(db, "new", "p", 202612270000, [202612262359, 202612270000])
    helper(tmp_path, 202612262359, 5000)
    helper(tmp_path, 202612270000, 3)
    helper(tmp_path, 0, 4000)
    def records():
        return {table: db.all(f"SELECT * FROM {table}")
                for table in ("events", "executions", "tasks", "projects")}

    before = records()
    for view in both(tmp_path):
        assert {row[1] for row in view["rows"]} == {20261227}
        assert spent(view) == 10 + 1 + 20 + 1 + 3
        assert column(view, "elapsed_ms") == (1 + 10) * 60000
        assert (column(view, "completed_jobs"), column(view, "repair_attempts")) == (1, 1)
        assert column(view, "missing_usage") == column(view, "missing_elapsed") == 0
    assert records() == before
    assert usage_sync.local_view(tmp_path, MAIN, "2026-12-01", "2026-12-26", NOW)["rows"] == []


def test_first_run_purges_old_counters_and_main_cache_without_tripping_source_checks(tmp_path, monkeypatch):
    main, vm = tmp_path / "main", tmp_path / "vm"
    db, other = Database(main / "manager.sqlite3"), Database(vm / "manager.sqlite3")
    for data, source in ((db, main), (other, vm)):
        turn(data, f"{source.name}-old", 202612261000, [(202612261005, 900)])
        turn(data, f"{source.name}-new", 202612270900, [(202612270905, 40)])
        earlier_counter(source, [(0, 7000), (20261226, 6000), (20261227, 5)], installation=source.name)
    # What the version before kept: undated and pre-start days, in the base and in pending.
    config = config_for(vm)
    docs = {}
    for slot, path in enumerate((main, vm), 1):
        docs.update(usage_sync.docs_for(slot, slot, earlier_export(path, monkeypatch), None, NOW - 900, set()))
    docs["format.json"] = {"version": 2}
    docs[f"models/{model_id(*MODEL)}.json"] = {
        "provider": "openai", "model": "gpt-next", "verified_at": NOW - 900, "verified": True,
        "history": [{"effective_day": 20261226, "rates": [[2500000, None, None, None, 9000000]]}]}
    days = {path for path in docs if path.startswith("days/")}
    assert {path.split("/")[2] for path in days} == {"0.json", "20261226.json", "20261227.json"}
    base = {path: doc for path, doc in docs.items() if not path.startswith("days/2/")}
    pending = {path: {"base": usage_archive.digest(None), "value": doc} for path, doc in docs.items() if path not in base}
    (main / "usage" / "main-v2.json").write_text(json.dumps({
        "base": base, "pending": pending, "repo": "", "archive_error": "", "archive_day": 0, "publish_day": 0,
        "collected_at": NOW - 900, "price_checked": {}, "price_seen": {},
        "statuses": {"1": {"state": "ok", "checked_at": NOW - 900, "last_ok": NOW - 900},
                     "2": {"state": "ok", "checked_at": NOW - 900, "last_ok": NOW - 900}}}))
    # The dashboard already leaves the old days out before the first collection.
    before = usage_sync.combined_view(main, config, now=NOW)
    assert {row[1] for row in before["rows"]} == {20261227} and spent(before) == 2 * (41 + 5)

    state = usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=no_prices, now=NOW)
    assert {slot: entry["state"] for slot, entry in state["statuses"].items()} == {"1": "ok", "2": "ok"}
    assert not (main / "usage" / "main-v2.json").exists() and not (main / "usage" / "daily-v1.json").exists()
    saved = usage_sync.state_path(main).read_text()
    assert "20261226" not in saved and "/0.json" not in saved
    assert not any(doc.get("retained_gap") for doc in usage_sync.effective(state)[0].values())
    ledger = sqlite3.connect(usage_ledger.path_of(main))
    assert ledger.execute("SELECT DISTINCT at FROM daily").fetchall() == [(20261227,)]
    after = usage_sync.combined_view(main, config, now=NOW)
    assert spent(after) == spent(before) and not after["partial"]
    assert after["sources"][0]["instance_id"] == before["sources"][0]["instance_id"]
    assert db.one("SELECT COUNT(*) AS n FROM events")["n"] == other.one("SELECT COUNT(*) AS n FROM events")["n"] == 6


def test_minute_filter_covers_every_dimension_of_all_installations(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    db, other = Database(main / "manager.sqlite3"), Database(vm / "manager.sqlite3")
    add_task(db, "early", "alpha", 202612270930, [202612270915])
    add_task(db, "job", "alpha", 202612271030, [202612271015], harness="office")
    turn(db, "chat", 202612270900, [(202612270905, 100)])
    turn(db, "work", 202612271010, [(202612271012, 30), (202612271018, 90)], task="job", project="alpha", role="agent")
    add_task(other, "elsewhere", "beta", 202612271100)
    turn(other, "claude", 202612271058, [(202612271059, 7), (202612271101, 20)], task="elsewhere", project="beta",
         role="agent", model="claude-opus-5-5")
    config = config_for(vm)
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=no_prices, now=NOW)

    def read(begin, stop, **more):
        view = usage_sync.combined_view(main, config, now=NOW, begin=begin, stop=stop, **more)
        return view, [dict(zip(view["columns"], row)) for row in view["rows"]]

    view, rows = read("2026-12-27T10:15", "2026-12-27T11:01")
    machines = {source["instance_id"]: source["machine_id"] for source in view["sources"]}
    found = {(machines[row["instance_id"]], row["project_id"], row["model_id"], row["worker_type"]) for row in rows}
    alpha, beta = identity("project", "alpha")[0], identity("project", "beta")[0]
    assert found == {(1, alpha, model_id(*MODEL), 4), (1, alpha, 0, 4), (2, beta, 0, 2),
                     (2, beta, model_id("anthropic", "claude-opus-5-5"), 2)}
    assert spent(view) == 61 + 8
    assert (column(view, "completed_jobs"), column(view, "repair_attempts")) == (2, 1)
    assert column(view, "elapsed_ms") == (3 + 3) * 60000
    # The end is not included, the start is.
    assert spent(read("2026-12-27T10:12", "2026-12-27T10:18")[0]) == 31
    assert spent(read("2026-12-27T10:12", "2026-12-27T10:19")[0]) == 31 + 61
    view, rows = read("2026-12-27T10:00", "2026-12-27T12:00", bucket=60)
    assert {row["bucket_minute"] for row in rows} == {600, 660}
    assert view["range"]["bucket_minutes"] == 60


@pytest.mark.parametrize("chosen, message", [
    ({"begin": "2026-12-28T10:00", "stop": "2026-12-28T09:59"}, "reversed"),
    ({"begin": TEN, "stop": TEN}, "reversed"),
    ({"start": "2026-12-29", "end": "2026-12-28"}, "reversed"),
    ({"begin": TEN, "start": "2026-12-27"}, "either"),
    ({"begin": "27/12/2026 10:00"}, "2026-12-27T10:00"),
    ({"begin": "2026-12-27T10:00+04:00"}, "2026-12-27T10:00"),
    ({"begin": "2026-02-30T10:00"}, "real date"),
    ({"stop": "2026-12-27T24:00"}, "real date"),
    ({"start": "2026-13-01"}, "dates"),
    ({"begin": TEN, "bucket": 7}, "bucket"),
    ({"bucket": 60}, "bucket"),
])
def test_range_mistakes_are_explained(chosen, message):
    with pytest.raises(usage_sync.RangeError, match=message):
        usage_sync.Range(**chosen, now=NOW)


def test_owner_api_accepts_minutes_and_reports_the_applied_range(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_web import sign_in

    from ai_manager.config import Settings
    from ai_manager.web import create_app

    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "night", 202612270345, [(202612270350, 1000)])
    turn(db, "day", 202612271030, [(202612271035, 50)])
    usage_sync.cycle(tmp_path, MAIN, fetch=no_prices, now=NOW)
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    monkeypatch.delenv(usage_sync.CONFIG_ENV, raising=False)
    settings = Settings(data_dir=tmp_path, project_roots=(), secure_cookie=False, restricted=False)
    app = create_app(settings)
    app.state.auth.bootstrap()
    client = TestClient(app, base_url="http://localhost")
    sign_in(client, app, settings)
    for name in ("local", "combined"):
        whole = client.get(f"/api/usage/{name}", params={"start": "2026-12-27", "end": "2026-12-27"}).json()
        part = client.get(f"/api/usage/{name}", params={"from": TEN, "to": "2026-12-27T11:00"}).json()
        assert (spent(whole), spent(part)) == (1052, 51)
        assert (part["range"]["from"], part["range"]["to"]) == (TEN, "2026-12-27T11:00")
        assert part["range"]["requested"] == {"from": TEN, "to": "2026-12-27T11:00"}
        assert whole["range"]["to"] == "2026-12-28T00:00" and whole["version"] == 2
        reply = client.get(f"/api/usage/{name}", params={"from": "2026-12-27T11:00", "to": TEN})
        assert reply.status_code == 422 and "from must be before to" in reply.json()["detail"]
        assert client.get(f"/api/usage/{name}", params={"from": "27.12.2026"}).status_code == 422


def test_settled_days_equal_a_full_read_and_minutes_equal_days(tmp_path):
    """Folding finished days into the ledger changes nothing: not totals, minutes, replays or late facts."""
    db = Database(tmp_path / "manager.sqlite3")
    for number in range(6):
        when = (20261227 + number if number < 5 else 20270101) * 10000
        add_task(db, f"task{number}", "alpha", when + 1400, [when + 1330])
        turn(db, f"turn{number}", when + 2350, [(when + 2355, 100), (when + 2359, 150)],
             (20261228 + number if number < 4 else 20270101 + number - 4) * 10000 + 5, task=f"task{number}", project="alpha")
        helper(tmp_path, when + 1200, 11)
    later = epoch(202701021200)
    full = Capture(tmp_path)
    expected, digests = full.daily(), full.digests(0)
    assert full.settled == 0
    for now in (epoch(202612291200), later, later + 60):
        maintain(tmp_path, now)
        capture = Capture(tmp_path)
        assert capture.daily() == expected and capture.digests(0) == digests
    assert capture.settled == 20270101
    # A replay of a settled turn, a repeated completion and a later repair round.
    with db.transaction() as conn:
        ids = {"threadId": "turn0", "turnId": "turn"}
        usage = {"total": {"inputTokens": 150, "outputTokens": 2}, "last": {"inputTokens": 50, "outputTokens": 1}}
        add_event(conn, "thread/tokenUsage/updated", later - 60, {**ids, "tokenUsage": usage}, project="alpha",
                  task="task0", execution="turn0")
        add_event(conn, "worker.finished", later - 60, {"status": "done"}, project="alpha", task="task0")
        add_event(conn, "task.round", later - 60, {"rounds": 2}, project="alpha", task="task0")
    capture = Capture(tmp_path)
    changed = {key: tuple(values) for key, values in capture.daily().items()}
    before = {key: tuple(values) for key, values in expected.items()}
    extra = {key: values for key, values in changed.items() if values != before.get(key)}
    assert before.items() <= changed.items() and [(key[0], values[4:6]) for key, values in extra.items()] == [
        (20270102, (0, 1))]
    # Every day is exactly the sum of its minutes, plus nothing.
    doc, found, minutes = accept(json.loads(json.dumps(export(
        tmp_path, 0, [20261227 + n for n in range(5)] + [20270101, 20270102], now=later))))
    assert sum(map(len, minutes.values())) and set(minutes) == set(found) == {row[0] for row in doc["rows"]}
    for when, entries in minutes.items():
        total = [sum(values) for values in zip(*(values for _, values in entries))]
        assert total == [sum(values) for values in zip(*(usage_base.from_row(row)[1] for row in doc["rows"] if row[0] == when))]


def test_old_minutes_are_pruned_and_daily_totals_stay(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    db = Database(vm / "manager.sqlite3")
    turn(db, "old", 202612271000, [(202612271005, 100), (202612271105, 300)])
    turn(db, "recent", 202701201000, [(202701201005, 40)])
    first = helper(vm, 202612271200, 6)
    config = config_for(vm)

    def view(when, **chosen):
        usage_sync.tidy(vm, when)
        state = usage_sync.cycle(main, config, pull=remote_pull(vm, now=when), fetch=no_prices, now=when)
        assert state["statuses"]["2"]["state"] == "ok"
        return usage_sync.combined_view(main, config, now=when, **chosen)

    january = epoch(202701261200)  # the thirtieth day after the first one still has its minutes
    whole = view(january)
    assert spent(view(january, begin="2026-12-27T11:00", stop="2026-12-27T11:30")) == 201
    after = january + 86400
    assert spent(view(after)) == spent(whole) == 302 + 41 + 6
    for path, table in ((usage_ledger.path_of(vm), "detail"), (usage_detail.path_of(main), "detail")):
        low, = sqlite3.connect(path).execute(f"SELECT MIN(at) FROM {table}").fetchone()
        assert low >= 202612280000
    part = view(after, begin="2026-12-27T11:00", stop="2027-01-20T10:05")
    assert spent(part) == 302 + 6  # the whole old day, and nothing of 20 January before 10:05
    assert part["range"]["whole_days"] == [{"slot": 2, "first": 20261227, "last": 20261227,
                                            "reason": "older_than_minute_detail"}]
    assert not part["range"]["exact"] and part["range"]["minute_detail_from"] == "2026-12-28T00:00"
    own = usage_sync.local_view(vm, MAIN, now=after, begin="2026-12-27T11:00", stop="2027-01-20T10:05")
    assert spent(own) == spent(part) and own["range"]["whole_days"][0]["reason"] == "older_than_minute_detail"
    # A correction that arrives after its minutes were pruned still reaches the daily total, once.
    helper(vm, 202612271200, 9, first)
    assert spent(view(after)) == spent(whole) + 3
    assert spent(view(after + 86400)) == spent(whole) + 3


def test_helper_reports_have_minutes_and_corrections_replace_them(tmp_path, monkeypatch):
    Database(tmp_path / "manager.sqlite3")
    clock = SimpleNamespace(now=epoch(202612270958))
    monkeypatch.setattr(usage_transport, "time", SimpleNamespace(time=lambda: clock.now))
    transport = usage_transport.UsageTransport(tmp_path, "codex")
    marker = usage_transport.helper_project.set("project")
    try:
        transport.start({"threadId": "thread", "model": "gpt-next"})
    finally:
        usage_transport.helper_project.reset(marker)
    ids = {"threadId": "thread", "turnId": "active"}

    def report(when, total, last, **more):
        clock.now = epoch(when)
        transport.observe("thread/tokenUsage/updated", {**ids, "tokenUsage": {
            "total": {"inputTokens": total, "outputTokens": 0}, "last": {"inputTokens": last, "outputTokens": 0}, **more}})

    transport.observe("turn/started", ids)
    report(202612270958, 100, 100)
    report(202612271003, 160, 60)
    for view in both(tmp_path, begin=TEN):
        assert spent(view) == 60 and view["unknown_time"]["days"] == []
    # The final total is smaller: the newest minutes give way first, and nothing is counted twice.
    report(202612271004, 130, 130, final=True)
    transport.observe("turn/completed", ids)
    for view in both(tmp_path, begin=TEN):
        assert spent(view) == 30
    for view in both(tmp_path):
        assert spent(view) == 130 and {row[12] for row in view["rows"]} == {7}
    minutes = sqlite3.connect(usage_ledger.path_of(tmp_path)).execute(
        "SELECT at,fresh_input FROM detail WHERE fresh_input ORDER BY at").fetchall()
    assert minutes == [(202612270958, 100), (202612271003, 30)]


def test_late_correction_of_a_settled_day_reaches_main_again(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    db = Database(vm / "manager.sqlite3")
    turn(db, "first", 202612271000, [(202612271005, 40)])
    turn(db, "second", 202612290900, [(202612290905, 4)])
    first = helper(vm, 202612271200, 6)
    config, now, calls = config_for(vm), epoch(202612301200), []
    maintain(vm, now)
    pull = remote_pull(vm, now=now, calls=calls)
    usage_sync.cycle(main, config, pull=pull, fetch=no_prices, now=now)
    assert calls == [("vm", (20261230,)), ("vm", (20261229, 20261227))]
    calls.clear()
    usage_sync.cycle(main, config, pull=pull, fetch=no_prices, now=now + 900)
    assert calls == [("vm", (20261230,))]  # nothing changed: only today is asked for
    helper(vm, 202612271200, 10, first)
    usage_sync.cycle(main, config, pull=pull, fetch=no_prices, now=now + 1800)
    assert calls[1:] == [("vm", (20261230,)), ("vm", (20261227,))]
    view = usage_sync.combined_view(main, config, now=now + 1800, begin="2026-12-27T12:00", stop="2026-12-27T12:01")
    assert spent(view) == 10 and view["range"]["exact"]
    assert spent(usage_sync.combined_view(main, config, now=now + 1800)) == 41 + 5 + 10


def test_installation_on_the_earlier_protocol_is_daily_only_until_its_update(tmp_path, monkeypatch):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    db = Database(vm / "manager.sqlite3")
    turn(db, "old", 202612261000, [(202612261005, 9000)])
    turn(db, "night", 202612270345, [(202612270350, 1000)])
    turn(db, "day", 202612271030, [(202612271035, 50)])
    earlier_counter(vm, [(0, 7000), (20261226, 6000), (20261227, 5)])
    config = config_for(vm)

    def earlier_pull(alias, checkpoint, days=()):
        return earlier_export(vm, monkeypatch, checkpoint)

    assert {row[0] for row in earlier_pull("vm", 0)["rows"]} == {0, 20261226, 20261227}
    for offset in (0, 900):
        state = usage_sync.cycle(main, config, pull=earlier_pull, fetch=no_prices, now=NOW + offset)
        assert state["statuses"]["2"]["state"] == "ok"
    assert "20261226" not in usage_sync.state_path(main).read_text()
    view = usage_sync.combined_view(main, config, now=NOW + 900, begin=TEN)
    assert spent(view) == 1001 + 51 + 5  # the whole day, and said so
    assert view["range"]["whole_days"] == [{"slot": 2, "first": 20261227, "last": 20261227, "reason": "daily_only_source"}]
    source = view["sources"][1]
    assert (source["note"], source["needs_update"], source["detail"], source["status"], source["stale"]) == (
        "daily only, needs update", True, "daily", "ok", False)
    whole = usage_sync.combined_view(main, config, now=NOW + 900)
    assert whole["range"]["exact"] and spent(whole) == spent(view)

    usage_sync.tidy(vm, NOW + 1000)  # the update's own first run
    state = usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=no_prices, now=NOW + 1800)
    assert state["statuses"]["2"]["state"] == "ok" and state["collected_at"] == NOW + 1800
    after = usage_sync.combined_view(main, config, now=NOW + 1800)
    assert spent(after) == spent(whole) and after["sources"][1]["note"] is None
    exact = usage_sync.combined_view(main, config, now=NOW + 1800, begin=TEN)
    assert spent(exact) == 51 and exact["range"]["exact"] and exact["unknown_time"]["tokens"] == 5


def test_ssh_pull_falls_back_only_when_the_installation_refuses_the_request(monkeypatch):
    calls = []

    def bounded(argv, *, seconds, **kwargs):
        calls.append(argv[argv.index("vm") + 1:])
        if status := failures.get(argv[-2] if len(argv[argv.index("vm") + 1:]) == 2 else "usage-export-v3"):
            raise usage_archive.CommandFailed(status)
        return b"{}"

    monkeypatch.setattr(usage_archive, "bounded", bounded)
    failures = {}
    assert usage_sync.pull_ssh("vm", 7, (20261227, 20261228)) == {}
    assert calls == [["usage-export-v3", "7", "20261227", "20261228"]]
    calls.clear()
    failures = {"usage-export-v3": 1}
    usage_sync.pull_ssh("vm", 7, (20261227,))
    assert calls == [["usage-export-v3", "7", "20261227"], ["usage-export-v2", "7"]]
    for status in (usage_cli.EXPORT_FAILED, 255):  # a failed export, or SSH itself
        calls.clear()
        failures = {"usage-export-v3": status}
        with pytest.raises(OSError):
            usage_sync.pull_ssh("vm", 7, (20261227,))
        assert len(calls) == 1


def test_forced_command_answers_both_protocols(tmp_path, monkeypatch, capsysbinary):
    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "day", 202612271030, [(202612271035, 50)])
    monkeypatch.setattr(usage_cli.time, "time", lambda: NOW)
    monkeypatch.setattr("sys.argv", ["usage_sync.py", "--data", str(tmp_path), "export-ssh"])

    def ask(request):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", request)
        usage_cli.main()
        return json.loads(capsysbinary.readouterr().out)

    doc = ask("usage-export-v3 0 20261227")
    assert doc["version"] == 3 and [item["day"] for item in doc["minutes"]] == [20261227]
    assert ask("usage-export-v3 0")["minutes"] == []
    old = ask("usage-export-v2 0")
    assert old["version"] == 2 and not old.keys() & {"detail", "minutes"}
    assert all(len(row) == 14 for row in old["rows"])
    assert sum(sum(row[3:7]) for row in old["rows"]) == 51
    for request in ("", "usage-export-v4 0", "usage-export-v3 0 20261227;id", "usage-export-v3 0  20261227"):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", request)
        with pytest.raises(SystemExit) as stopped:
            usage_cli.main()
        assert stopped.value.code == usage_sync.REFUSED
    usage_ledger.path_of(tmp_path).parent.mkdir(exist_ok=True)
    usage_ledger.path_of(tmp_path).write_bytes(b"damaged" * 1000)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "usage-export-v3 0")
    with pytest.raises(SystemExit) as stopped:
        usage_cli.main()
    assert stopped.value.code == usage_cli.EXPORT_FAILED


def test_minutes_that_do_not_match_their_day_are_rejected(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "day", 202612271030, [(202612271035, 50), (202612271040, 90)])
    doc = json.loads(json.dumps(export(tmp_path, 0, [20261227], now=NOW)))
    accept(copy.deepcopy(doc))
    for change in (
        lambda bad: bad["minutes"][0]["rows"][0].__setitem__(5, 10**6),  # more than the day
        lambda bad: bad["minutes"][0]["rows"].reverse(),
        lambda bad: bad["minutes"][0]["rows"][0].__setitem__(0, 1075),
        lambda bad: bad["minutes"][0]["rows"][0].__setitem__(1, 99),
        lambda bad: bad["minutes"].append(bad["minutes"][0]),
        lambda bad: bad["detail"].update({"20261226": "0" * 64}),
        lambda bad: bad["detail"].update({"20261227": "0" * 64}),
        lambda bad: bad["rows"][0].__setitem__(0, 20261226),
    ):
        bad = copy.deepcopy(doc)
        change(bad)
        with pytest.raises((ValueError, KeyError)):
            accept(bad)


def test_no_minute_reaches_the_archive_and_restore_rebuilds_the_days(tmp_path):
    from test_usage_sync import git, remote_at

    main = tmp_path / "main"
    db = Database(main / "manager.sqlite3")
    add_task(db, "job", "alpha", 202612271030, [202612271015])
    turn(db, "night", 202612270345, [(202612270350, 1000)])
    turn(db, "work", 202612271010, [(202612271012, 30), (202612271018, 90)], task="job", project="alpha", role="agent")
    turn(db, "old", 202612261000, [(202612261005, 9000)])
    config = usage_sync.Config(repo="owner/usage", publish=True)
    remote = remote_at(tmp_path)
    state = usage_sync.cycle(main, config, fetch=no_prices, remote=remote, now=NOW)
    assert state["publish_day"] == 20261227 and not state["pending"]
    git(tmp_path, "clone", "-q", remote.url, "clone")
    names = git(tmp_path / "clone", "ls-tree", "-r", "--name-only", "HEAD").decode().split()
    assert sorted(names) == [
        "days/1/20261227.json", "format.json", f"models/{model_id(*MODEL)}.json", "sources/1.json"]
    history = git(tmp_path / "clone", "log", "-p").decode()
    for private in ("20261227035", "20261227101", "minutes", "digest", "PRIVATE", "/private", "alpha", "20261226"):
        assert private not in history
    restored = tmp_path / "restored"
    usage_sync.restore(restored, usage_archive.from_clone(tmp_path / "clone"), repo=config.repo)
    whole = usage_sync.combined_view(main, config, now=NOW)
    rebuilt = usage_sync.combined_view(restored, config, now=NOW)
    assert rebuilt["rows"] == whole["rows"]
    # A restored Main has only days until it collects again. It says so instead of guessing.
    part = usage_sync.combined_view(restored, config, now=NOW, begin=TEN)
    assert part["range"]["whole_days"][0]["reason"] == "minute_detail_not_collected"


@pytest.mark.parametrize("content", [b"damaged" * 1000, b"", b"{}", b"[]"])
def test_damaged_usage_files_never_stop_the_application(tmp_path, content):
    path = tmp_path / "manager.sqlite3"
    db = Database(path)
    turn(db, "day", 202612271030, [(202612271035, 50)])
    usage_sync.cycle(tmp_path, MAIN, fetch=no_prices, now=NOW)
    for file in ("ledger-v3.sqlite3", "daily-v1.json", "main-minutes-v3.sqlite3", "weekly-v1.json"):
        (tmp_path / "usage" / file).write_bytes(content)
    Database(path)  # starts
    transport = usage_transport.UsageTransport(tmp_path, "codex")
    marker = usage_transport.helper_project.set("project")
    try:
        transport.start({"threadId": "thread", "model": "gpt-next"})
    finally:
        usage_transport.helper_project.reset(marker)
    ids = {"threadId": "thread", "turnId": "active"}
    transport.observe("turn/started", ids)
    transport.observe("turn/completed", ids)  # logs, never raises
    # Main still shows its accepted daily totals; only their minutes are missing.
    view = usage_sync.combined_view(tmp_path, MAIN, now=NOW)
    assert spent(view) == 51
    part = usage_sync.combined_view(tmp_path, MAIN, now=NOW, begin=TEN)
    assert spent(part) == 51
    usage_sync.cycle(tmp_path, MAIN, fetch=no_prices, now=NOW + 900)
    assert spent(usage_sync.combined_view(tmp_path, MAIN, now=NOW + 900)) == 51
    usage_sync.state_path(tmp_path).write_bytes(content or b"x")
    with pytest.raises(usage_sync.ERRORS):
        usage_sync.combined_view(tmp_path, MAIN, now=NOW)
    Database(path)


def test_damaged_minute_store_is_replaced_and_collected_again(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    turn(Database(vm / "manager.sqlite3"), "day", 202612271030, [(202612271035, 50)])
    config = config_for(vm)
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=no_prices, now=NOW)
    usage_detail.path_of(main).write_bytes(b"damaged" * 1000)
    part = usage_sync.combined_view(main, config, now=NOW, begin="2026-12-27T11:00")
    assert spent(part) == 51 and part["range"]["whole_days"][0]["reason"] == "minute_detail_not_collected"
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=no_prices, now=NOW + 900)
    part = usage_sync.combined_view(main, config, now=NOW + 900, begin="2026-12-27T11:00")
    assert spent(part) == 0 and part["range"]["exact"]


def test_isolated_programs_use_the_same_context_edges():
    assert claude_host.CONTEXT_EDGES == emergency_repair.CONTEXT_EDGES == usage_base.CONTEXT_EDGES


def test_a_busy_month_stays_within_the_transfer_and_row_limits(tmp_path):
    """The densest day that fits: every minute of 30 days, for eight combinations, in one installation."""
    Database(tmp_path / "manager.sqlite3")
    days = [usage_base.shift_day(20261227, number) for number in range(31)]
    report = Totals()
    for when in days:
        for at in range(0, 1440, 3):
            stamp = when * 10000 + at // 60 * 100 + at % 60
            for project in range(8):
                report.add(stamp, f"p{project}", MODEL, (1200 + at, 30000 + at, 0, 700), category=2, band=1)
    usage_ledger.change_helper(tmp_path, None, report)
    now = epoch(days[-1] * 10000 + 2359)
    maintain(tmp_path, now)
    begun = time.monotonic()
    usage_sync.cycle(tmp_path, MAIN, fetch=no_prices, now=now)
    view = usage_sync.combined_view(tmp_path, MAIN, now=now, begin="2027-01-20T10:00", stop="2027-01-21T10:00")
    assert time.monotonic() - begun < 60
    assert column(view, "output") == 480 * 8 * 700
    reply = usage_sync.encode(export(tmp_path, 0, days[:0:-1], now=now))
    assert len(reply) < usage_sync.WIRE_BYTES
    assert sum(os.stat(path).st_size for path in (tmp_path / "usage").iterdir()) < 40 * 2**20
    assert detail_digest([]) and minute(now) // 10000 == days[-1]


def test_daily_export_command_keeps_only_counted_days(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "old", 202612261000, [(202612261005, 9000)])
    turn(db, "new", 202612271030, [(202612271035, 50)])
    summary = daily_summary(tmp_path)
    assert {row[0] for row in summary["rows"]} == {20261227}
    assert usage_summary.VERSION == summary["version"] == 3
