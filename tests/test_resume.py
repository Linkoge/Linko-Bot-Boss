"""Automatic resume of interrupted tasks (ai_manager/resume.py): classification, delay, limits, pre-checks, autonomy."""
import time

import pytest
from test_core import limited_by, run_next, world  # noqa: F401  (the scripted world fixture)

from ai_manager import autonomy_level, resume
from ai_manager.codex import CodexError

LOST = {"codexErrorInfo": "transportLost", "message": "Worker connection lost"}
ONLINE = lambda: (True, "")  # noqa: E731


def finish_request(world):
    world.db.set_setting("harness_selection:" + world.project["id"], {"autonomy": "finish_request"})
    world.core.resume.check = ONLINE


def interrupted(world, kind, began=True):
    """Claim the waiting task, optionally start its turn, then interrupt it the way runner.py does."""
    world.db.run("UPDATE tasks SET retry_at=NULL")
    task = world.tasks.claim()
    eid = task["lease_owner"]
    if began:
        world.core.event(task, eid, "worker.started", {})
        world.core.resume.started(task, eid)
    return world.core.resume.interrupt(task, eid, kind, "boom"), task


def events(world, kind):
    return len(world.db.all("SELECT 1 FROM events WHERE kind=?", (kind,)))


def test_classification_separates_interruptions_from_real_failures():
    assert resume.kind_of(CodexError("Worker connection lost", LOST)) == "connection"
    assert resume.kind_of({"codexErrorInfo": "transportLost", "message": "The Claude process exited (1) without a result"}) == "crash"
    assert resume.kind_of(CodexError("The Codex process stopped unexpectedly", {"codexErrorInfo": "transportLost"})) == "crash"
    for real in ({"codexErrorInfo": "unauthorized"}, {"codexErrorInfo": "usageLimitExceeded"}, {"message": "tests failed"}):
        assert resume.kind_of(CodexError("x", real)) is None
    assert resume.kind_of(ValueError("boom")) is None


@pytest.mark.asyncio
async def test_ask_never_resumes_and_the_notice_says_why(world):
    world.core.resume.check = ONLINE
    world.db.set_setting("harness_selection:" + world.project["id"], {"autonomy": "ask"})
    task = world.tasks.add(world.project["id"], "ask")
    world.lab.actions = [limited_by(LOST)]
    failed = await run_next(world)
    assert failed["state"] == "failed" and failed["retry_at"] is None
    assert "Ask" in resume.note(world.db, task["id"]) and "not resumed" in resume.note(world.db, task["id"])


@pytest.mark.asyncio
async def test_finish_request_requeues_the_same_task_after_a_delay_and_resumes_it(world):
    finish_request(world)
    task = world.tasks.add(world.project["id"], "resume me")
    world.lab.actions = [limited_by(LOST)]
    waiting = await run_next(world)
    assert waiting["id"] == task["id"] and waiting["state"] == "queued"
    assert 170 <= waiting["retry_at"] - time.time() <= 185 and waiting["blocker"].startswith("Waiting for connection")
    assert world.tasks.claim() is None  # not before the delay
    world.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (time.time() - 1, task["id"]))
    await world.core.resume.gate()
    done = await run_next(world)
    assert done["id"] == task["id"] and done["state"] == "done"
    prompt = world.lab.turns[-1]
    assert "git log" in prompt["continuation"] and "foreground" in prompt["continuation"] and "idle" in prompt["continuation"]
    assert resume.load(world.db, task["id"])["resumes"] == 1 and events(world, "task.auto_resumed") == 1
    assert "auto-resumed 1 time" in resume.note(world.db, task["id"])


@pytest.mark.asyncio
async def test_full_autonomy_resumes_too(world):
    world.core.resume.level = type("L", (), {"full": lambda self: True, "over": lambda self: ""})()
    world.core.resume.check = ONLINE
    world.tasks.add(world.project["id"], "full")
    world.lab.actions = [limited_by(LOST)]
    assert (await run_next(world))["state"] == "queued"


def test_a_failing_precheck_counts_nothing_backs_off_and_after_24_hours_reports_once(world):
    import asyncio
    finish_request(world)
    world.core.resume.check = lambda: (False, "connection")
    world.tasks.add(world.project["id"], "offline")
    interrupted_ok, task = interrupted(world, "connection", began=False)
    assert interrupted_ok
    seen = []
    for _ in range(4):
        world.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (time.time() - 1, task["id"]))
        asyncio.run(world.core.resume.gate())
        row = world.tasks.get(task["id"])
        seen.append(round(row["retry_at"] - time.time(), -1))
        assert row["state"] == "queued" and row["blocker"].startswith("Waiting for connection")
    assert seen == [300, 600, 900, 900]
    rec = resume.load(world.db, task["id"])
    assert rec.get("resumes", 0) == 0 and events(world, "task.auto_resumed") == 0 and autonomy_level.used(world.db)["jobs"] == 0
    rec["waiting_since"] = time.time() - 25 * 3600
    world.db.set_setting(resume.SETTING + task["id"], rec)
    world.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (time.time() - 1, task["id"]))
    asyncio.run(world.core.resume.gate())
    failed = world.tasks.get(task["id"])
    assert failed["state"] == "failed" and "24 hours" in failed["blocker"]
    assert events(world, "task.resume_stopped") == 1 and "24 hours" in resume.note(world.db, task["id"])
    asyncio.run(world.core.resume.gate())
    assert events(world, "task.resume_stopped") == 1  # reported once


def test_login_and_known_usage_reset_also_wait_without_counting(world):
    import asyncio
    finish_request(world)
    world.tasks.add(world.project["id"], "login")
    _, task = interrupted(world, "connection", began=False)
    world.core.resume.check = lambda: (False, "login")
    world.db.run("UPDATE tasks SET retry_at=NULL")
    asyncio.run(world.core.resume.gate())
    assert world.tasks.get(task["id"])["blocker"].startswith("Waiting for worker login")
    rec = resume.load(world.db, task["id"]) | {"reset_at": time.time() + 7200}
    world.db.set_setting(resume.SETTING + task["id"], rec)
    world.db.run("UPDATE tasks SET retry_at=NULL")
    asyncio.run(world.core.resume.gate())
    row = world.tasks.get(task["id"])
    assert row["blocker"].startswith("Waiting for usage limit reset") and row["retry_at"] > time.time() + 7000
    assert resume.load(world.db, task["id"]).get("resumes", 0) == 0


def test_at_most_two_started_resumes_then_it_stops_and_reports(world):
    finish_request(world)
    world.tasks.add(world.project["id"], "again")
    assert interrupted(world, "connection")[0]  # the original run began, then was interrupted
    assert interrupted(world, "crash")[0]  # resume 1 began, interrupted another way
    ok, task = interrupted(world, "connection")  # resume 2 began and was interrupted: no third
    assert not ok and resume.load(world.db, task["id"])["resumes"] == 2
    assert world.tasks.get(task["id"])["state"] == "failed" and "2 times" in resume.note(world.db, task["id"])
    assert events(world, "task.auto_resumed") == 2 and events(world, "task.resume_stopped") == 1


def test_the_same_interruption_twice_in_a_row_stops(world):
    finish_request(world)
    world.tasks.add(world.project["id"], "same")
    assert interrupted(world, "connection")[0]
    ok, task = interrupted(world, "connection")
    assert not ok and "same way" in resume.note(world.db, task["id"])
    assert resume.load(world.db, task["id"])["resumes"] == 1


def test_an_attempt_that_never_started_is_not_a_repeat_or_a_resume(world):
    finish_request(world)
    world.tasks.add(world.project["id"], "never started")
    for _ in range(4):
        assert interrupted(world, "connection", began=False)[0]
    assert events(world, "task.auto_resumed") == 0


def test_every_started_resume_counts_toward_the_daily_job_limit(world):
    finish_request(world)
    world.db.set_setting(autonomy_level.LIMITS, {"finish_request": {"jobs": 1}})
    world.tasks.add(world.project["id"], "limit")
    assert interrupted(world, "connection")[0]
    ok, task = interrupted(world, "crash")  # resume 1 began: it used the day's one job
    assert autonomy_level.used(world.db)["jobs"] == 1
    assert not ok and "limit of 1" in resume.note(world.db, task["id"])
    assert world.tasks.get(task["id"])["state"] == "failed"


def test_the_gate_refuses_a_waiting_resume_when_the_limit_was_reached_meanwhile(world):
    import asyncio
    finish_request(world)
    world.tasks.add(world.project["id"], "gate limit")
    _, task = interrupted(world, "connection")
    world.db.set_setting(autonomy_level.LIMITS, {"finish_request": {"jobs": 1}})
    world.core.event(task, task["lease_owner"], resume.EVENT, {})  # another resume used the day's job
    world.db.run("UPDATE tasks SET retry_at=?", (time.time() - 1,))
    asyncio.run(world.core.resume.gate())
    assert world.tasks.get(task["id"])["state"] == "failed" and "limit of 1" in resume.note(world.db, task["id"])


def test_back_to_ask_stops_a_waiting_resume(world):
    import asyncio
    finish_request(world)
    world.tasks.add(world.project["id"], "switched")
    _, task = interrupted(world, "connection", began=False)
    world.db.set_setting("harness_selection:" + world.project["id"], {"autonomy": "ask"})
    world.db.run("UPDATE tasks SET retry_at=NULL")
    asyncio.run(world.core.resume.gate())
    assert world.tasks.get(task["id"])["state"] == "failed"


@pytest.mark.asyncio
async def test_the_result_notice_tells_the_manager(world):
    from ai_manager.chat import Chat
    finish_request(world)
    task = world.tasks.add(world.project["id"], "notice")
    interrupted(world, "connection")
    text = resume.note(world.db, task["id"])
    notice = Chat.result_notice({"task_id": task["id"], "id": "e", "project_id": "p", "task_status": "done", "blocker": "",
                                 "output": "ok", "merge": None}, 0, text)
    assert notice["interruption"] == text and "interrupted" in text


@pytest.mark.asyncio
async def test_a_dead_worker_found_a_second_time_is_resumed_under_finish_request(world):
    finish_request(world)
    task = world.tasks.add(world.project["id"], "worker will vanish")
    world.tasks.claim()
    await world.core.runner.watchdog()  # first: requeued once, as before
    world.tasks.claim()
    await world.core.runner.watchdog()  # second: an interruption, not a failure
    row = world.tasks.get(task["id"])
    assert row["state"] == "queued" and row["blocker"].startswith("Waiting for connection")
