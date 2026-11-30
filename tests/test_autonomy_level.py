"""The one Autonomy select's machine side (ai_manager/autonomy_level.py): Full (VM only), per-machine job/token limits,
the always-on follow-up loop stop and the daily autonomy report."""
import json
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from fake_codex import FakeServer
from test_auto_mode import auto, switch
from test_autopilot import settings_for, sign_in
from test_followups import World

from ai_manager import autonomy_level, autopilot
from ai_manager.autonomy import Autonomy
from ai_manager.autonomy_level import Level
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.web import create_app


class FakeLocks:
    def __init__(self, ok=True):
        self.ok = ok

    def config(self):
        return self.ok

    def os_lock(self):
        return self.ok

    def level(self):
        return "full" if self.ok else "off"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def attach(world, monkeypatch, vm=True, locks=True, clock=time.time):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm" if vm else "main")
    level = Level(world.db, world.settings, FakeLocks(locks), clock=clock)
    world.scheduler.followups.auto.level = world.scheduler.level = level
    return level


# Level and limits ------------------------------------------------------------------------------------------------------

@pytest.mark.smoke
@pytest.mark.parametrize("vm,locks,reason", [(False, True, "VM only"), (True, False, "not set up"), (True, True, "")])
def test_full_needs_a_dedicated_machine_with_both_locks(world, monkeypatch, vm, locks, reason):
    level = attach(world, monkeypatch, vm, locks)
    assert level.available() == (not reason, reason)
    if reason:  # Main or locks missing: Full is refused and every limit must be a number
        with pytest.raises(ValueError, match="not available"):
            level.set_full(True)
        assert level.full() is False
        for body in ({"level": "finish_request", "jobs": "no limit"}, {"level": "full", "tokens": "no limit"}):
            with pytest.raises(ValueError, match="only possible for Full"):
                level.set_limits(body)
        return
    assert level.full() is True  # set up: on unless the owner turned it off (Autopilot's local soft switch)
    level.set_full(False)
    assert level.full() is False and world.db.setting(autopilot.PAUSED) is True
    level.set_full(True)
    view = level.set_limits({"level": "full", "jobs": "no limit", "tokens": "1,500,000"})
    assert view["limits"]["full"] == {"jobs": None, "tokens": 1_500_000}
    with pytest.raises(ValueError, match="only possible for Full"):
        level.set_limits({"level": "finish_request", "jobs": "no limit"})  # Finish request always has a number


def test_limits_are_validated_and_stored_per_machine(world, monkeypatch):
    level = attach(world, monkeypatch, vm=False)
    assert autonomy_level.limits(world.db)["finish_request"] == {"jobs": 10}
    assert level.set_limits({"level": "finish_request", "jobs": "3"})["limits"]["finish_request"] == {"jobs": 3}
    for bad in ({"level": "finish_request", "jobs": 0}, {"level": "finish_request", "jobs": "lots"},
                {"level": "finish_request", "tokens": 5000}, {"level": "full", "tokens": 10},
                {"level": "rounds", "jobs": 1}, {"level": "full"}):
        with pytest.raises(ValueError):
            level.set_limits(bad)
    from ai_manager import instance_sync
    assert autonomy_level.LIMITS not in instance_sync.KEYS  # never pushed from Main to instances


def test_the_manager_cannot_change_limits_or_rules():
    actions = MANAGER_TOOL["inputSchema"]["properties"]["action"]["enum"]
    assert not [a for a in actions if "limit" in a or "autonomy" in a]
    assert any("limits" in rule for rule in autopilot.APPROVALS)  # Autopilot's never-list keeps it for the owner


@pytest.mark.asyncio
async def test_finish_request_job_limit_replaces_the_constant(world, monkeypatch):
    attach(world, monkeypatch, vm=False)
    world.scheduler.level.set_limits({"level": "finish_request", "jobs": 2})
    await switch(world, True)
    await auto(world)
    await auto(world)
    with pytest.raises(ValueError, match="limit of 2 autonomous jobs"):
        await auto(world)
    assert world.db.one("SELECT 1 FROM events WHERE kind='autonomy.limit_reached'")


@pytest.mark.asyncio
async def test_full_starts_own_fixes_without_the_auto_mode_switch_within_its_limits(world, monkeypatch):
    level = attach(world, monkeypatch)
    level.set_limits({"level": "full", "jobs": "no limit", "tokens": 1000})
    assert world.scheduler.followups.auto.state()["enabled"] is False  # the old switch stays off
    task = await auto(world)
    assert world.tasks.get(task["id"])["state"] == "queued"
    world.db.run("INSERT INTO executions(id,task_id,project_id,agent_id,status,started_at,usage) "
                 "VALUES('x1',?,?,'execution','completed',?,?)",
                 (task["id"], world.project, time.time(),
                  json.dumps({"turn": {"inputTokens": 900, "outputTokens": 200}})))
    assert level.view()["used"] == {"jobs": 1, "tokens": 1100, "estimated": False}
    with pytest.raises(ValueError, match="limit of 1000 tokens"):
        await auto(world)
    level.set_full(False)  # back to Finish request: the auto-mode switch is needed again
    with pytest.raises(ValueError, match="auto mode is off"):
        await auto(world)


def test_machine_access_full_control_is_part_of_full(world, monkeypatch):
    level = attach(world, monkeypatch)
    access = Autonomy(world.db, world.settings, "full")
    access.level = level
    level.access = access
    level.set_full(False)
    with pytest.raises(ValueError, match="choose Full first"):
        access.set(True)
    level.set_full(True)  # choosing Full turns Machine access on
    assert access.on() and access.tools()
    access.set(False)  # the sub-option can be switched off inside Full
    assert not access.on() and level.full()
    access.set(True)
    level.set_full(False)  # leaving Full turns it off
    assert not access.on() and not access.tools()


def test_main_keeps_its_read_only_machine_access_switch(world, monkeypatch):
    level = attach(world, monkeypatch, vm=False)
    access = Autonomy(world.db, world.settings, "read")
    access.level = level
    access.set(True)
    assert access.on() and {t["name"] for t in access.tools()} >= {"machine_command"}
    assert "machine_shell" not in {t["name"] for t in access.tools()}


def test_autopilot_engine_runs_only_on_full_and_waits_at_the_limit(world, monkeypatch):
    level = attach(world, monkeypatch)
    engine = autopilot.Engine(world.db, world.registry, world.settings, locks=FakeLocks())
    engine.level = level
    assert engine.runs()
    level.set_full(False)
    assert not engine.runs()
    level.set_full(True)
    level.set_limits({"level": "full", "jobs": 1})
    world.tasks.add(world.project, "step", request_key="autopilot:g:1:0")
    goal = engine.goals.create(world.project, "Blue desktop", checklist=["blue"])
    import asyncio
    asyncio.run(engine.plan(engine.goals.get(goal["id"]), autopilot.Loop()))
    after = engine.goals.get(goal["id"])
    assert after["rounds"] == 0 and after["next_wake"] > time.time() + 3000  # no step started; it waits


# Loop stop --------------------------------------------------------------------------------------------------------------

@pytest.mark.smoke
def test_failure_signature_is_the_failing_tests_or_the_error_line():
    from ai_manager.followups import failure_signature
    one = failure_signature("Stopped after 5 repair rounds; FAILED tests/test_a.py::test_x - assert 1 == 2\n"
                            "FAILED tests/test_b.py::test_y[3] - boom")
    two = failure_signature("Checks failed: tests/test_b.py::test_y[3] and tests/test_a.py::test_x (attempt 9)")
    assert one == two == "tests:tests/test_a.py::test_x,tests/test_b.py::test_y[3]"
    assert failure_signature("deploy\nHealth check failed: refused on 8123") == failure_signature(
        "deploy\nHealth check failed: refused on 9000")
    assert failure_signature("") is None


@pytest.mark.asyncio
async def test_an_auto_fix_failing_the_same_way_stops_its_chain_and_says_so(world, monkeypatch):
    attach(world, monkeypatch)
    source = world.owner_task(blocker="FAILED tests/test_a.py::test_x - boom")
    manager = world.notice(source)
    fix = await world.act("delegate", manager, followup_trigger="auto", reason="Fix the failing test",
                          objective="Fix test_x")
    world.fail(fix["id"], blocker="Still: FAILED tests/test_a.py::test_x - boom again")
    world.scheduler.followups.loops_at = float("-inf")
    assert world.scheduler.followups.check_loops() == [fix["id"]]  # noticed by the scheduler, before any new turn
    lines = world.db.all("SELECT content FROM messages WHERE id LIKE 'loop-stop-%'")
    assert len(lines) == 1 and "tests/test_a.py::test_x" in lines[0]["content"]
    with pytest.raises(ValueError, match="stopped"):
        await world.act("delegate", world.notice(world.tasks.get(fix["id"])), followup_trigger="auto",
                        reason="Try another way", objective="Another way")


# Report -----------------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_daily_report_lists_own_work_tokens_and_what_is_left(world, monkeypatch):
    morning = datetime(2026, 12, 1, 8, 0).timestamp()
    level = attach(world, monkeypatch, clock=lambda: morning)
    task = await auto(world, reason="Fix the flaky login test")
    world.db.run("INSERT INTO executions(id,task_id,project_id,agent_id,status,started_at,usage) "
                 "VALUES('x1',?,?,'execution','completed',?,?)",
                 (task["id"], world.project, morning - 60, json.dumps({"turn": {"inputTokens": 12000,
                                                                                "outputTokens": 300}})))
    world.db.run("UPDATE tasks SET created_at=? WHERE id=?", (morning - 3600, task["id"]))
    assert level.report(morning) == [world.project]
    text = world.db.one("SELECT content FROM messages WHERE id LIKE 'autonomy-report-%'")["content"]
    assert text.startswith("Autonomy report: 1 job on my own, 12.3k tokens.")
    assert "- New work" in text and "Left: 1 still running or queued." in text
    assert len(text) < 600 and len(text.splitlines()) <= 8
    assert level.report(morning + 600) == []  # once a day
    assert level.report(morning + 86400) == []  # nothing new since: no report


@pytest.mark.asyncio
async def test_report_comes_at_once_when_autonomous_work_stops(world, monkeypatch):
    monkeypatch.setattr(autonomy_level, "REPORT_HOUR", 25)  # never the daily trigger: only the stop counts here
    now = time.time()
    level = attach(world, monkeypatch)
    world.db.set_setting(autonomy_level.REPORTED + world.project, {"at": now - 3600})
    await auto(world)
    assert level.report(now + 1) == []  # nothing stopped
    level.set_full(False)
    assert level.report(now + 2) == [world.project]


def test_api_selects_full_on_a_vm_and_refuses_it_on_main(tmp_path, monkeypatch):
    monkeypatch.setattr(autopilot, "sudo_works", lambda run=None: True)
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    settings = settings_for(tmp_path, autopilot="full")
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url="http://localhost") as client:
        sign_in(client, settings)
        state = client.get("/api/harnesses").json()
        full = state["autonomy_levels"][2]
        assert full == {**full, "id": "full", "available": False, "reason": "VM only"}
        refused = client.put("/api/harnesses", json={"autonomy": "full"})
        assert refused.status_code == 409 and "not available" in refused.json()["detail"]
        assert client.put("/api/autonomy/limits", json={"level": "finish_request", "jobs": "no limit"}).status_code == 409
        assert client.put("/api/autonomy/limits", json={"level": "finish_request", "jobs": 4}).json()[
            "limits"]["finish_request"] == {"jobs": 4}
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
        client.post("/api/autopilot/switch", json={"on": False})
        assert client.get("/api/auth-status").json()["autonomy_full"] is False
        saved = client.put("/api/harnesses", json={"autonomy": "full"}).json()
        assert saved["autonomy"] == "full" and saved["machine"]["full"] is True
        assert saved["notice"].startswith("Autonomy: Full on this machine")
        project = app.state.registry.add(settings.project_roots[0] / "one")["id"]
        assert client.get(f"/api/harnesses?project_id={project}").json()["autonomy"] == "full"  # every scope
        assert client.put("/api/autonomy/limits", json={"level": "full", "jobs": "no limit"}).json()[
            "limits"]["full"]["jobs"] is None
        back = client.put("/api/harnesses", json={"autonomy": "ask"}).json()
        assert back["autonomy"] == "ask" and back["machine"]["full"] is False
        assert client.get("/api/autopilot").json()["on"] is False  # Autopilot follows the one select
