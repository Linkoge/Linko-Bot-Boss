"""A failed deploy check of a task's own merge goes back to that task as a repair round (shared 5-round counter)."""
import itertools
import json
import time

import pytest
from test_core import PASS
from test_core_deploy import Flow, runtime  # noqa: F401
from test_deploy_script import deploy_script, git

from ai_manager.core import REPAIR_ROUNDS
from ai_manager.task_board import board

COUNTER = itertools.count(1)


async def merged_task(runtime, monkeypatch):
    runtime.start()
    flow = Flow(runtime, monkeypatch)
    flow.lab.results = [PASS]
    task = await flow.run_task("add a note", lambda root: (root / "NOTE.md").write_text("note\n"))
    assert task["state"] == "done" and task["merge"]["state"] == "merged"
    return flow, task


def receipt(flow, task, **fields):
    """Write the deploy script's result file the way scripts/deploy.py does, then let the application report it."""
    request = deploy_script.read(flow.pipeline.root / "request.json") or {}
    (flow.pipeline.root / "request.json").unlink(missing_ok=True)
    value = {"id": fields.pop("id", "d" + str(next(COUNTER))), "status": "failed",
             "reason": "full backend suite failed: FAILED tests/test_x.py::test_y", "repairable": True,
             "task_id": task["id"], "source": request.get("source", "auto"), "project_id": task["project_id"],
             "conversation_id": None, "commit": "c", "previous": "p", **fields}
    deploy_script.atomic(flow.pipeline.root / "result.json", value)
    return flow.pipeline.report()


@pytest.mark.asyncio
async def test_failed_deploy_checks_requeue_the_task_with_the_failure_and_current_main(runtime, monkeypatch):
    flow, task = await merged_task(runtime, monkeypatch)
    main = git(runtime.repo, "rev-parse", "main")
    assert flow.core.repair_deploy(receipt(flow, task))
    again = flow.core.tasks.get(task["id"])
    assert again["state"] == "queued" and again["rounds"] == 1 and again["stage"] == "work"
    assert again["workspace_base"] == main
    last = again["history"][-1]
    assert not last["ok"] and "FAILED tests/test_x.py::test_y" in last["failures"][0]
    prompt = flow.core.prompt(again, flow.core.registry.get(again["project_id"]), again["workspace"], "repair")
    assert "FAILED tests/test_x.py::test_y" in json.dumps(prompt["repair"]) and prompt["repair"]["round"] == 1


@pytest.mark.asyncio
async def test_rolled_back_health_failure_requeues_and_the_counter_stops_at_five(runtime, monkeypatch):
    flow, task = await merged_task(runtime, monkeypatch)
    for number in range(1, REPAIR_ROUNDS + 1):
        assert flow.core.repair_deploy(receipt(flow, task, status="rolled_back", reason="health check failed: x"))
        again = flow.core.tasks.get(task["id"])
        assert again["state"] == "queued" and again["rounds"] == number
        flow.core.db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))  # the repair merged again
    assert flow.core.repair_deploy(receipt(flow, task))
    stopped = flow.core.tasks.get(task["id"])
    assert stopped["state"] == "failed" and stopped["rounds"] == REPAIR_ROUNDS
    assert "could not be fixed" in stopped["blocker"] and "5 repair rounds" in stopped["blocker"]
    notice = flow.db.one("SELECT delivery,error FROM executions WHERE task_id=? ORDER BY finished_at DESC", (task["id"],))
    assert notice["delivery"] == "pending" and notice["error"] == stopped["blocker"]


@pytest.mark.asyncio
async def test_each_deploy_receipt_repairs_once(runtime, monkeypatch):
    flow, task = await merged_task(runtime, monkeypatch)
    first = receipt(flow, task, id="same")
    assert flow.core.repair_deploy(first)
    flow.core.db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
    assert not flow.core.repair_deploy(first)
    assert flow.core.tasks.get(task["id"])["rounds"] == 1


@pytest.mark.asyncio
async def test_infrastructure_failures_and_deploys_without_a_task_do_not_requeue(runtime, monkeypatch):
    flow, task = await merged_task(runtime, monkeypatch)
    for fields in ({"repairable": False, "reason": "not idle after waiting: {}"},
                   {"repairable": False, "status": "cancelled", "reason": "withdrawn"},
                   {"repairable": False, "status": "rolled_back", "reason": "restart failed"},
                   {"status": "success", "reason": "deployed"},
                   {"task_id": None}, {"task_id": "missing"}, {"source": "owner", "task_id": None}):
        assert not flow.core.repair_deploy(receipt(flow, task, **fields))
    again = flow.core.tasks.get(task["id"])
    assert again["state"] == "done" and again["rounds"] == 0


@pytest.mark.asyncio
async def test_a_deploy_repair_is_its_projects_next_task_and_other_projects_keep_their_order(runtime, monkeypatch, tmp_path):
    flow, repaired = await merged_task(runtime, monkeypatch)
    tasks, project = flow.core.tasks, repaired["project_id"]
    other = tmp_path / "other"
    other.mkdir()
    foreign = flow.core.registry.add(other)["id"]
    names = ((project, "held"), (project, "scheduled"), (foreign, "foreign one"), (project, "older"),
             (foreign, "foreign two"), (project, "newer"))
    made = {name: tasks.add(where, name)["id"] for where, name in names}
    tasks.control(made["held"], "hold")
    flow.db.run("UPDATE tasks SET start_at=? WHERE id=?", (time.time() + 3600, made["scheduled"]))
    before = [row["title"] for row in board(flow.db, foreign)]

    def titles(project_id=project):
        return [row["title"] for row in board(flow.db, project_id)]

    assert titles() == ["older", "newer", "held", "scheduled"]
    assert flow.core.repair_deploy(receipt(flow, repaired))
    assert titles() == ["add a note", "older", "newer", "held", "scheduled"]
    assert [row["title"] for row in board(flow.db, project) if row["next"]] == ["add a note"]
    assert titles(foreign) == before == ["foreign one", "foreign two"]
    assert flow.core.runner.starved()["id"] == repaired["id"]
    tasks.control(made["held"], "release")  # released work does not overtake it either
    assert titles()[:2] == ["add a note", "held"]
    assert [tasks.claim()["id"] for _ in range(2)] == [repaired["id"], made["foreign one"]]
    assert tasks.claim() is None  # one running task per project, as before


@pytest.mark.asyncio
async def test_deploy_repairs_interrupt_nothing_and_keep_their_own_order(runtime, monkeypatch):
    flow, first = await merged_task(runtime, monkeypatch)
    (flow.pipeline.root / "request.json").unlink()  # the next merge waits for a pending deploy
    flow.lab.results = [PASS]
    second = await flow.run_task("add another", lambda root: (root / "OTHER.md").write_text("other\n"))
    assert second["state"] == "done", second["blocker"]
    tasks, project = flow.core.tasks, first["project_id"]
    running = tasks.add(project, "running")["id"]
    assert tasks.claim()["id"] == running
    waiting = tasks.add(project, "waiting")["id"]
    fast = tasks.add(project, "fast", fast=True)["id"]
    for task in (second, first):  # the failures arrive in this order
        assert flow.core.repair_deploy(receipt(flow, task))
    assert tasks.get(running)["state"] == "running"
    assert [row["id"] for row in board(flow.db, project)] == [running, fast, second["id"], first["id"], waiting]
    flow.db.run("UPDATE tasks SET state='done' WHERE id=?", (running,))
    assert flow.core.runner.starved()["id"] == fast
    for expected in (fast, second["id"], first["id"], waiting):
        assert tasks.claim()["id"] == expected
        flow.db.run("UPDATE tasks SET state='done' WHERE id=?", (expected,))
