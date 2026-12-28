"""Usage of a long run lands in the minutes of its requests, without changing any total."""

import io
import json
import time
from datetime import datetime, timezone

import pytest
from test_usage_details import log_line, raw, session

from ai_manager import emergency_repair, usage_base, usage_ledger
from ai_manager.db import Database
from ai_manager.usage_base import epoch
from ai_manager.usage_recovery import recover
from ai_manager.usage_summary import Capture, maintain

MODEL = "claude-opus-5-5"
START = epoch(202612272359)  # a minute before midnight in Tbilisi
NOW, LATER = epoch(202612280200), epoch(202612311200)
# (seconds after START, (fresh, read, 5-minute, 1-hour, output))
REQUESTS = [(10, (100, 1000, 10, 0, 5)), (120, (200, 2000, 0, 20, 7)), (180, (300, 3000, 30, 0, 9))]
BEFORE, AFTER = [100, 1000, 10, 5], [500, 5000, 50, 16]
ALL = [600, 6000, 60, 21]


def counts(fresh, read, write, output):
    return {"input_tokens": fresh + read + write, "uncached_input_tokens": fresh, "cached_input_tokens": read,
            "cache_creation_input_tokens": write, "output_tokens": output}


def messages(requests):
    return [(MODEL, counts(fresh, read, short + long, output), (short, long))
            for _, (fresh, read, short, long, output) in requests]


def receipt(path, *, minutes=False, total=ALL, finished=START + 200):
    attempt = {"attempt": 1, "provider": "claude", "model": MODEL, "started_at": START, "launched_at": START,
               "finished_at": finished, "usage": counts(*total), "usage_source": "run_total",
               "model_usage": {MODEL: counts(*total)}, "requests": emergency_repair.request_details(messages(REQUESTS))}
    if minutes:
        attempt["request_minutes"] = {str((START + after) // 60 * 60): emergency_repair.request_details(messages([(after, part)]))
                                      for after, part in REQUESTS}
    folder = path / "repair" / "requests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "job.json").write_text(json.dumps({"id": "job", "status": "failed", "attempts": 1, "session": session(1),
                                                 "provider": "claude", "model": MODEL, "execution_attempts": [attempt]}))


def write_log(home, requests=REQUESTS):
    path = home / "projects" / "-repo" / f"{session(1)}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(log_line(session(1), f"msg_{number}", START + after, raw(*request), MODEL) + "\n"
                            for number, (after, request) in enumerate(requests)))


def days(path, worker=8):
    found = {}
    for key, values in Capture(path).daily().items():
        if key[3] == worker and any(values[:4]):
            row = found.setdefault(key[0], [0] * 4)
            row[:] = [a + b for a, b in zip(row, values)]
    return found


@pytest.fixture
def path(tmp_path):
    Database(tmp_path / "data" / "manager.sqlite3")
    return tmp_path / "data"


def test_a_repair_over_midnight_is_dated_by_its_receipt(path):
    receipt(path)
    assert days(path) == {20261227: ALL}  # without request times everything stays at the start
    receipt(path, minutes=True)
    assert days(path) == {20261227: BEFORE, 20261228: AFTER}
    minutes = {key[0]: sum(values[:4]) for key, values in Capture(path).totals.rows.items() if any(values[:4])}
    assert minutes == {202612272359: 1115, 202612280001: 2227, 202612280002: 3339}


def test_a_repair_without_times_takes_them_from_its_log_once(path, tmp_path):
    receipt(path)
    home = tmp_path / "claude"
    recover(path, NOW, roots=[home])  # no log: today's behaviour
    assert days(path) == {20261227: ALL}
    write_log(home)
    for _ in range(3):
        recover(path, NOW, roots=[home])
        maintain(path, NOW)
        assert days(path) == {20261227: BEFORE, 20261228: AFTER}


def test_reports_that_hold_more_than_the_log_are_divided_in_proportion(path):
    total = [value * 2 for value in ALL]
    receipt(path, minutes=True, total=total)
    found = days(path)
    assert found == {20261227: [value * 2 for value in BEFORE], 20261228: [value * 2 for value in AFTER]}


@pytest.mark.parametrize("source", ["receipt", "log"])
def test_a_folded_repair_keeps_its_days(path, tmp_path, source):
    receipt(path, minutes=source == "receipt")
    if source == "log":
        write_log(tmp_path / "claude")
        recover(path, NOW, roots=[tmp_path / "claude"])
    expected = {20261227: BEFORE, 20261228: AFTER}
    # Only the first day is folded at first; the second is still read from the receipt.
    maintain(path, epoch(202612291200))
    assert usage_ledger.Snapshot(path).meta["settled"] == 20261228 and days(path) == expected
    for _ in range(2):
        maintain(path, LATER)
        assert days(path) == expected
    with usage_ledger.writing(path) as (conn, meta):
        conn.execute("DELETE FROM requests")
        meta["refine"] = 1
    maintain(path, LATER + 86400)
    assert days(path) == expected


def test_a_log_that_arrives_after_its_day_was_folded_moves_nothing(path, tmp_path):
    receipt(path)
    maintain(path, epoch(202612301200))  # folded at its start minute
    write_log(tmp_path / "claude")
    recover(path, LATER, roots=[tmp_path / "claude"])
    maintain(path, LATER)
    assert days(path) == {20261227: ALL}


def test_days_folded_by_an_earlier_version_stay_as_recorded(path):
    receipt(path)
    maintain(path, epoch(202612301200))
    with usage_ledger.writing(path) as (conn, meta):
        del meta["dated_from"]
        conn.execute("DELETE FROM meta WHERE key='dated_from'")
    receipt(path, minutes=True)
    maintain(path, LATER)
    assert days(path) == {20261227: ALL}


def test_a_run_that_began_before_the_statistics_keeps_its_total(path, monkeypatch):
    monkeypatch.setattr(usage_base, "START_DAY", 20261228)
    receipt(path, minutes=True)
    assert days(path) == {}


def test_usage_only_its_execution_holds_is_dated_by_its_log(path, tmp_path):
    usage = {"last": {"inputTokens": 6660, "cachedInputTokens": 6000, "cacheCreationInputTokens": 60, "outputTokens": 21},
             "accountingProvider": "anthropic", "accountingModel": MODEL}
    Database(path / "manager.sqlite3").run(
        """INSERT INTO executions(id,agent_id,thread_id,turn_id,model,usage,status,started_at,finished_at)
        VALUES('run','manager',?,'turn',?,?,'completed',?,?)""",
        (session(1), MODEL, json.dumps(usage), START, START + 200))
    assert days(path, 1) == {20261227: ALL}
    write_log(tmp_path / "claude")
    recover(path, NOW, roots=[tmp_path / "claude"])
    assert days(path, 1) == {20261227: BEFORE, 20261228: AFTER}


def test_the_launcher_records_when_a_claude_repair_used_its_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "data").mkdir()
    repair = emergency_repair.Repair(tmp_path / "data", {"repo": str(tmp_path), "conversation_id": "origin"})
    now = time.time()
    path = tmp_path / "claude" / "projects" / "-repo" / f"{session(1)}.jsonl"
    path.parent.mkdir(parents=True)
    lines = [(now - 3600, "old"), (now, "msg_0"), (now + 1, "msg_0"), (now + 60, "msg_1")]
    path.write_text("".join(log_line(session(1), name, int(at), raw(100, 1000, 10, 0, 5), MODEL) + "\n" for at, name in lines))
    events = [{"type": "system", "subtype": "init", "session_id": session(1), "model": MODEL}]
    events += [{"type": "assistant", "session_id": session(1), "message": {
        "id": name, "model": MODEL, "usage": raw(100, 1000, 10, 0, 5)}} for name in ("msg_0", "msg_1")]
    row = {"id": "job", "provider": "claude", "attempts": 1, "execution_attempts": [{"attempt": 1, "launched_at": now - 5}]}
    log = tmp_path / "log"
    log.write_text("".join(json.dumps(event) + "\n" for event in events))
    repair.note_usage(row, log)
    minutes = row["execution_attempts"][0]["request_minutes"]
    one = {MODEL: {"1": [100, 1000, 0, 10, 0, 5]}}
    assert minutes == {str(int(at) // 60 * 60): one for at in (now, now + 60)}
