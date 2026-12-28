"""Stopping jobs through the application: harmless dummy processes, scripted workers and disposable data directories only."""
import asyncio
import contextlib
import json
import os
import secrets
import subprocess
import sys
import time

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_core import ScriptedServer, git, run_next
from test_core import world as world_fixture  # noqa: F401

from ai_manager import confirm, fence, stops, taint
from ai_manager import pipeline as pipeline_module
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.chat import Chat
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.core import Core
from ai_manager.emergency_repair import ANYWAY_SECONDS, STOP_PROTOCOL, Repair, atomic
from ai_manager.followups import Followups
from ai_manager.orchestration import Scheduler
from ai_manager.stops import AFTER_MERGE, names
from ai_manager.task_board import overview
from ai_manager.web import create_app

INSTALL = "sudo apt-get install -y example"


class Worker(ScriptedServer):
    """A worker whose turn goes on while the test acts: say() sends its events, spawn() starts what a tool would start."""

    async def request(self, method, params, timeout=30):
        if method != "turn/start":
            return {}
        self.lab.turns.append(json.loads(params["input"][0]["text"]))
        self.turn_id, self.queue = f"turn-{len(self.lab.turns)}", self.queues[params["threadId"]]
        action = self.lab.actions.pop(0) if self.lab.actions else None

        async def run():
            if action:
                text = await action(self)
            else:
                text = await self.lab.default(self.cwd, None)
            self.queue.put_nowait({"method": "item/agentMessage/delta", "params": {"turnId": self.turn_id, "delta": text}})
            self.queue.put_nowait({"method": "turn/completed", "params": {"turn": {"id": self.turn_id, "status": "completed"}}})

        self.running = asyncio.create_task(run())
        return {"turn": {"id": self.turn_id}}

    def say(self, method, **item):
        self.queue.put_nowait({"method": method, "params": {"turnId": self.turn_id, "item": item}})

    def begin(self, key, command):
        self.say("item/started", id=key, type="commandExecution", command=command)

    def finish(self, key, command):
        self.say("item/completed", id=key, type="commandExecution", command=command, status="completed")

    def spawn(self, code="import time; time.sleep(60)", **options):
        process = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, stops.WORKER_TAG: self.scratch}, **options)
        self.lab.processes.append(process)
        return process


async def until(check, seconds=15, message="condition"):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        await asyncio.sleep(0.02)
    pytest.fail(f"{message} not reached")


base = world_fixture


@pytest.fixture
def world(base, monkeypatch):
    world = base
    monkeypatch.setattr(stops, "GRACE_SECONDS", 1)
    world.lab.processes = []
    world.core.factory = lambda settings, native=False: Worker(settings, world.lab)
    world.chat = Chat(world.db, world.registry, FakeServer(world.settings))
    world.conversation = world.chat.conversation(world.project["id"])["id"]
    world.scheduler = Scheduler(world.db, world.registry, world.settings, world.core, world.chat)
    world.stops = world.core.stops
    yield world
    for process in world.lab.processes:
        process.kill()
        process.wait()


def add(world, text="Change the header", **options):
    return world.tasks.add(world.project["id"], text, world.conversation, **options)


async def launch(world, action, text="Change the header"):
    """Start a task whose worker runs `action`; returns when the action says it is ready."""
    ready, seen = asyncio.Event(), {}

    async def run(server):
        seen["server"] = server
        await action(server, ready)
        await asyncio.sleep(60)
        return "never"

    world.lab.actions.append(run)
    task = add(world, text)
    world.core.launch(world.tasks.claim())
    await asyncio.wait_for(ready.wait(), 20)
    return task["id"], seen["server"]


def messages(world):
    return [r["content"] for r in world.db.all("SELECT content FROM messages WHERE id LIKE 'stop-%' OR id LIKE 'pipeline-%' ORDER BY rowid")]


def entries(world, project=None):
    cards, activity = overview(world.db, world.pipeline, project)
    return world.stops.jobs(cards, activity, project)


def stopped_events(world):
    return [json.loads(r["payload"]) for r in world.db.all("SELECT payload FROM events WHERE kind='stop.finished' ORDER BY seq")]


def alive(process):
    return process.poll() is None


# ---- waiting jobs --------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", ["queued", "held", "scheduled", "retry"])
async def test_a_waiting_task_is_removed_at_once_and_never_starts(world, waiting):
    task = add(world)
    if waiting == "held":
        world.tasks.control(task["id"], "hold")
    elif waiting == "scheduled":
        world.tasks.control(task["id"], "schedule", task["revision"], start_at=time.time() + 3600)
    elif waiting == "retry":
        world.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (time.time() + 3600, task["id"]))
    assert [(e["id"], e["state"], e["elapsed"]) for e in entries(world)] == [(task["id"], "waiting", None)] or waiting == "retry"
    state = await world.stops.stop("task", task["id"])
    row = world.tasks.get(task["id"])
    assert state["state"] == "stopped" and row["state"] == "failed" and row["blocker"] == "Cancelled by owner"
    assert not row["retry_at"] and not row["start_at"] and world.tasks.claim() is None and entries(world) == []
    assert (await world.stops.stop("task", task["id"]))["state"] == "stopped"  # twice: the same true answer
    assert len(messages(world)) == 1 and messages(world)[0].startswith("Stopped") and len(stopped_events(world)) == 1
    event = stopped_events(world)[0]
    assert (event["by"], event["route"], event["anyway"], event["state"]) == ("owner", "page", False, "stopped")
    follower = add(world, "next in line")
    assert (await run_next(world))["id"] == follower["id"]


# ---- running workers -----------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_running_worker_ends_with_every_child_and_the_queue_continues(world):
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    world.lab.processes.append(foreign)

    async def action(server, ready):
        server.spawn()
        server.spawn(start_new_session=True)
        server.spawn("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('x', flush=True); time.sleep(60)",
                     start_new_session=True, stdout=subprocess.PIPE).stdout.readline()
        server.begin("one", "make build")
        ready.set()

    task_id, _ = await launch(world, action)
    follower = add(world, "next in line")
    await until(lambda: entries(world)[0]["step"] != "Working" and world.stops.steps, message="step")
    entry = entries(world, world.project["id"])[0]
    assert entry["kind"] == "task" and entry["id"] == task_id and entry["state"] == "running" and not entry["protected"]
    assert "make" not in entry["step"] and entry["elapsed"] >= 0 and not entry["stop_anyway"]
    result = await world.core.control(task_id, "cancel")
    assert result["state"] == "failed" and result["blocker"].startswith("Cancelled by owner")
    assert not any(alive(p) for p in world.lab.processes[1:]) and alive(foreign)  # nothing that is not provably its own
    assert git(world.app, "branch", "--list", "linko/assignment-" + task_id) and world.stops.view("task", task_id)["state"] == "stopped"
    run = world.db.one("SELECT delivery FROM executions WHERE task_id=?", (task_id,))
    assert run["delivery"] == "delivered"  # no manager turn that could start follow-up work
    for _ in range(3):
        await world.core.runner.tick()
        await world.stops.tick()
    await until(lambda: world.tasks.get(follower["id"])["state"] == "done", message="next task")
    row = world.tasks.get(task_id)
    assert row["state"] == "failed" and row["rounds"] == 0 and len(world.db.all("SELECT 1 FROM executions WHERE task_id=?", (task_id,))) == 1
    assert "branch linko/assignment-" + task_id in messages(world)[0]


@pytest.mark.asyncio
async def test_a_protected_step_finishes_and_nothing_starts_after_it(world):
    async def action(server, ready):
        server.begin("one", f"bash -lc 'cd /tmp && {INSTALL}'")
        server.process_ = server.spawn()
        ready.set()

    task_id, server = await launch(world, action)
    await until(lambda: world.stops.steps.get(server.scratch) and world.stops.steps[server.scratch].protected(), message="step")
    assert entries(world)[0]["protected"] and entries(world)[0]["step"] == "Installing packages"
    state = await world.stops.stop("task", task_id)
    assert state["state"] == "stopping_after_step" and state["step"] == "Installing packages" and not state["stop_anyway"]
    assert alive(server.process_) and world.tasks.get(task_id)["state"] == "running"
    with pytest.raises(ValueError, match="not offered"):
        await world.stops.stop("task", task_id, anyway=True)
    server.finish("one", INSTALL)
    await until(lambda: world.stops.view("task", task_id)["state"] == "stopped", message="stopped")
    assert not alive(server.process_) and "Installing packages" in messages(world)[0] and INSTALL not in messages(world)[0]


@pytest.mark.asyncio
async def test_reading_with_a_protected_tool_is_ended_at_once(world):
    async def action(server, ready):
        server.begin("one", "sudo apt-get -s install example; systemctl status nginx; sudo ufw status")
        server.spawn()
        ready.set()

    task_id, _ = await launch(world, action)
    await until(lambda: world.stops.steps, message="step")
    assert (await world.stops.stop("task", task_id))["state"] == "stopped"


@pytest.mark.asyncio
async def test_stop_anyway_needs_ten_minutes_and_the_owners_page(world, monkeypatch):
    async def action(server, ready):
        server.begin("one", INSTALL)
        server.spawn()
        ready.set()

    task_id, server = await launch(world, action)
    await until(lambda: world.stops.steps.get(server.scratch) and world.stops.steps[server.scratch].protected(), message="step")
    await world.stops.stop("task", task_id)
    record = world.stops.record("task", task_id)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + ANYWAY_SECONDS - 30)
    await asyncio.sleep(0.2)
    assert not world.stops.view("task", task_id)["stop_anyway"]
    monkeypatch.setattr(time, "time", lambda: real() + ANYWAY_SECONDS + 5)
    await until(lambda: world.stops.view("task", task_id)["stop_anyway"], message="offer")
    assert entries(world)[0]["stop_anyway"]
    for route, by in (("chat", "owner"), ("page", "autopilot")):
        with pytest.raises(ValueError, match="owner's page"):
            await world.stops.stop("task", task_id, anyway=True, route=route, by=by)
    assert (await world.stops.stop("task", task_id, anyway=True))["state"] == "stopped"
    assert not alive(world.lab.processes[0]) and stopped_events(world)[-1]["anyway"] is True
    assert world.stops.record("task", task_id)["requested_at"] == record["requested_at"]


@pytest.mark.asyncio
async def test_a_job_that_cannot_be_ended_is_not_shown_as_stopped(world, monkeypatch):
    async def action(server, ready):
        ready.set()

    left = ["python3 (process 4242)"]
    monkeypatch.setattr(stops.Job, "end", lambda self, grace=None: list(left))
    task_id, _ = await launch(world, action)
    follower = add(world, "next in line")
    state = await world.stops.stop("task", task_id)
    assert state["state"] == "could_not_stop" and state["remains"] == left
    assert "python3 (process 4242)" in messages(world)[0] and not messages(world)[0].startswith("Stopped")
    assert [e["state"] for e in entries(world) if e["id"] == task_id] == ["could_not_stop"]
    with pytest.raises(ValueError, match="still running"):
        await world.core.control(task_id, "continue")
    assert (await run_next(world))["id"] == follower["id"]  # the queue is not stuck behind it
    left.clear()
    world.stops.checked.clear()
    await world.stops.tick()
    assert world.stops.view("task", task_id)["state"] == "stopped"


@pytest.mark.asyncio
async def test_a_job_that_finished_first_is_reported_finished(world):
    task = add(world)
    await run_next(world)
    (world.pipeline.root / "request.json").unlink()
    assert (await world.stops.stop("task", task["id"]))["state"] == "finished"
    assert (await world.core.control(task["id"], "cancel"))["state"] == "done"
    assert world.stops.record("task", task["id"]) is None and not messages(world)


@pytest.mark.asyncio
async def test_only_the_owner_continues_a_stopped_task(world):
    task = add(world)
    await world.stops.stop("task", task["id"])
    source = world.tasks.get(task["id"])
    world.db.run("UPDATE tasks SET chain_root='root' WHERE id=?", (task["id"],))
    follow = Followups(world.db, world.registry, world.pipeline)
    follow.source = lambda execution: {**source, "chain_root": "root", "task_id": source["id"]}
    for args in ({"followup_trigger": "auto", "reason": "x"}, {"followup_trigger": "repair_exhausted", "task_id": task["id"]}):
        for action in ("delegate", "continue"):
            with pytest.raises(ValueError, match="stopped"):
                follow.authorize(action, {"objective": "again", **args}, world.project["id"], {"manager_execution_id": "m"})
    assert (await world.core.control(task["id"], "continue"))["state"] == "queued"
    assert world.stops.view("task", task["id"])["state"] == "waiting"
    assert (await run_next(world))["state"] == "done"


@pytest.mark.asyncio
async def test_autopilots_own_cancel_is_not_recorded_as_the_owners(world):
    task = add(world)
    result = await world.core.control(task["id"], "cancel", by="autopilot", route="autopilot")
    assert result["blocker"] == "Cancelled by Autopilot" and not messages(world)
    assert stopped_events(world)[0]["by"] == "autopilot"


@pytest.mark.asyncio
async def test_stopping_an_autopilot_step_pauses_its_goal(world):
    from ai_manager.autopilot import Goals
    task = add(world)
    goal = Goals(world.db).create(world.project["id"], "Goal", "", ["a"])
    world.db.run("UPDATE autopilot_goals SET task_id=?,status='active' WHERE id=?", (task["id"], goal["id"]))
    await world.stops.stop("task", task["id"])
    row = world.db.one("SELECT status,pause_reason FROM autopilot_goals WHERE id=?", (goal["id"],))
    assert row["status"] == "paused" and "stopped" in row["pause_reason"]


def test_worker_processes_carry_the_tag_that_proves_whose_they_are(tmp_path, monkeypatch):
    monkeypatch.delenv(stops.WORKER_TAG, raising=False)  # these tests may run inside a worker
    server = AppServer(Settings(data_dir=tmp_path), native=True)
    server.scratch = "run-1"
    assert server.environment()[stops.WORKER_TAG] == "run-1"
    manager = AppServer(Settings(data_dir=tmp_path))
    manager.scratch = "run-2"
    assert stops.WORKER_TAG not in manager.environment()


def test_claude_steps_end_with_their_result():
    steps = stops.Steps()
    follow = stops.Stops.follow
    described = stops.Steps.describe("Bash", {"command": INSTALL})
    assert INSTALL not in json.dumps(described)
    follow(steps, "item/updated", {"item": {"id": "a", "type": "toolCall", "step": described}})
    follow(steps, "item/updated", {"item": {"id": "b", "type": "toolCall", "step": stops.Steps.describe("Read", {"file_path": "/x"})}})
    assert steps.protected() and steps.label() == "Installing packages"
    follow(steps, "item/updated", {"item": {"id": "a", "type": "toolCall", "status": "completed"}})
    assert not steps.protected() and len(steps.done) == 1
    follow(steps, "item/updated", {"item": None})
    follow(steps, "item/updated", "nonsense")


@pytest.mark.asyncio
async def test_claude_host_reports_what_a_step_does_and_never_its_command(tmp_path):
    from types import SimpleNamespace

    from ai_manager.claude_host import Host

    async def lines(events):
        for event in events:
            yield json.dumps(event).encode()

    async def nothing():
        return 0

    def call(key, command, parent=None):
        return {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [
            {"type": "tool_use", "id": key, "name": "Bash", "input": {"command": command}}]}}

    for native in (True, False):
        sent, steps = [], stops.Steps()

        async def notify(method, params):
            sent.append((method, params))

        host = Host(tmp_path / "data", "claude", native)
        host.notify = notify
        done = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]}}
        with contextlib.suppress(Exception):  # the turn's own end needs a stored thread, which is not the subject here
            await host.pump("t", "u", SimpleNamespace(stdout=lines([call("a", INSTALL), call("b", "ls", "a"), done]), wait=nothing,
                                                      returncode=0))
        updates = [(m, p) for m, p in sent if m == "item/updated"]
        assert INSTALL not in json.dumps(sent)
        for method, params in updates[:2]:
            stops.Stops.follow(steps, method, params)
        assert bool(steps.protected()) is native
        for method, params in updates[2:]:
            stops.Stops.follow(steps, method, params)
        assert not steps.protected() and len(updates) == (3 if native else 0)


# ---- merge and restarts --------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_stop_during_the_merge_lets_it_complete_and_never_deploys(world, monkeypatch):
    import threading
    writing, go, real = threading.Event(), threading.Event(), pipeline_module.merge_into_main

    def slow(*args, **kwargs):
        writing.set()
        assert go.wait(20)
        return real(*args, **kwargs)

    monkeypatch.setattr(pipeline_module, "merge_into_main", slow)
    task = add(world)
    world.core.launch(world.tasks.claim())
    await until(writing.is_set, message="merge")
    state = await world.stops.stop("task", task["id"])
    assert state["state"] == "stopping_after_step" and state["step"] == "Merging into main"
    go.set()
    await until(lambda: world.stops.view("task", task["id"])["state"] in stops.SETTLED, message="end")
    row = world.tasks.get(task["id"])
    assert row["state"] == "done" and row["merge"]["deployment"] == AFTER_MERGE and not world.pipeline.pending()
    assert world.stops.view("task", task["id"])["state"] == "stopped" and "complete" in messages(world)[0]
    assert git(world.app, "status", "--porcelain") == "" and "worker change" in git(world.app, "log", "--format=%s")


@pytest.mark.asyncio
async def test_a_stop_before_the_merge_is_written_merges_nothing(world, monkeypatch):
    task, head = add(world), git(world.app, "rev-parse", "HEAD")
    real, asked = world.pipeline.merge, []

    def merge(*args, **kwargs):
        with world.db.transaction() as conn:
            asked.append(world.stops.begin(conn, "task", task["id"], "owner", "page"))
        return real(*args, **kwargs)

    monkeypatch.setattr(world.pipeline, "merge", merge)
    row = await run_next(world)
    assert asked and row["state"] == "failed" and row["blocker"].startswith("Cancelled by owner")
    assert git(world.app, "rev-parse", "HEAD") == head and git(world.app, "status", "--porcelain") == ""


def half_merge(world):
    """The checkout as a killed `git merge` leaves it: some files new, one cut in the middle, the index still locked."""
    app = world.app
    (app / "old.txt").write_text("will be removed\n")
    (app / "owner.txt").write_text("base\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "base")
    head = git(app, "rev-parse", "HEAD")
    git(app, "checkout", "-q", "-b", "side")
    (app / "shared.txt").write_text("a completely new text\n")
    (app / "new.txt").write_text("new\n")
    (app / "owner.txt").write_text("from the task\n")
    (app / "old.txt").unlink()
    git(app, "add", "-A")
    git(app, "commit", "-qm", "side")
    tree = git(app, "rev-parse", "HEAD^{tree}")
    git(app, "checkout", "-q", "main")
    world.pipeline.root.mkdir(parents=True, exist_ok=True)
    atomic(world.pipeline.root / "merge.json", {"repo": str(app), "head": head, "tree": tree, "at": time.time() - 1})
    (app / "shared.txt").write_text("a completely")
    (app / "new.txt").write_text("new\n")
    (app / "old.txt").unlink()
    (app / "owner.txt").write_text("the owner typed this meanwhile\n")
    return app, head


def test_a_merge_cut_by_a_restart_is_cleanly_undone_and_owner_edits_stay(world, monkeypatch):
    app, head = half_merge(world)
    world.core.runner.startup()
    assert git(app, "rev-parse", "HEAD") == head and git(app, "status", "--porcelain") == "M owner.txt"
    assert (app / "owner.txt").read_text() == "the owner typed this meanwhile\n" and not (world.pipeline.root / "merge.json").exists()
    world.core.runner.startup()  # nothing left to do


def test_a_merge_whose_repository_is_gone_never_blocks_the_start(world, tmp_path):
    world.pipeline.root.mkdir(parents=True, exist_ok=True)
    atomic(world.pipeline.root / "merge.json", {"repo": str(tmp_path / "gone"), "head": "0", "tree": "0", "at": time.time()})
    world.core.runner.startup()
    assert not (world.pipeline.root / "merge.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [False, True])
async def test_a_stop_saved_before_a_crash_still_ends_in_stopped(world, protected):
    """The application died right after saving the request; the worker's processes outlived it."""
    async def action(server, ready):
        server.begin("one", INSTALL if protected else "make")
        server.spawn(start_new_session=True)
        ready.set()

    task_id, _ = await launch(world, action)
    with world.db.transaction() as conn:
        world.stops.begin(conn, "task", task_id, "owner", "page", world.project["id"], world.conversation, "Change the header")
    for job in list(world.core.jobs.values()):
        job.cancel()
    core = Core(world.db, world.registry, world.settings, world.pipeline, lambda settings, native=False: Worker(settings, world.lab))
    if world.tasks.get(task_id)["state"] == "running":
        core.runner.startup()
    await until(lambda: core.tasks.get(task_id)["state"] == "failed", message="failed")
    await core.stops.tick()
    await until(lambda: core.stops.view("task", task_id)["state"] == "stopped", message="stopped")
    assert not alive(world.lab.processes[0])
    core.runner.startup()  # and one more restart after it
    await core.stops.tick()
    row = core.tasks.get(task_id)
    assert row["state"] == "failed" and row["blocker"].startswith("Cancelled by owner") and core.tasks.claim() is None
    assert len(messages(world)) == 1
    await core.close()


# ---- deploys ---------------------------------------------------------------------------------------------------------------
def request_deploy(world, **values):
    value = {"id": "d" * 16, "project_id": world.project["id"], "source": "owner", "task_id": None, "repo": str(world.app),
             "conversation_id": world.conversation, "reason": "asked", "requested_at": time.time(), "setup": None, **values}
    atomic(world.pipeline.root / "request.json", value)
    return value["id"]


@pytest.mark.asyncio
async def test_a_deploy_before_its_backup_is_withdrawn(world):
    deploy = request_deploy(world)
    entry = entries(world)[0]
    assert (entry["kind"], entry["id"], entry["state"], entry["protected"]) == ("deploy", deploy, "running", False)
    assert (await world.stops.stop("deploy", deploy))["state"] == "stopped" and not world.pipeline.pending()
    assert messages(world) == [world.pipeline.STOPPED_TEXT]
    with fence.hold(world.settings.data_dir, exclusive=True):  # nothing blocks the checkout
        pass
    assert (await world.stops.stop("deploy", deploy))["state"] == "stopped" and len(messages(world)) == 1
    follower = add(world, "next in line")
    assert (await run_next(world))["id"] == follower["id"]


@pytest.mark.asyncio
async def test_a_withdrawn_deploy_is_stopped_in_the_line_of_its_task_too(world):
    task = add(world)
    await run_next(world)
    assert [(e["kind"], e["id"]) for e in entries(world)] == [("task", task["id"])]  # the page knows only this name
    for _ in range(2):
        assert (await world.stops.stop("task", task["id"]))["state"] == "stopped"
    assert not world.pipeline.pending() and world.tasks.get(task["id"])["state"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "rolled_back"])
async def test_a_deploy_after_its_backup_started_always_reaches_its_own_end(world, status):
    task = add(world)
    await run_next(world)
    deploy = json.loads((world.pipeline.root / "request.json").read_text())["id"]
    atomic(world.pipeline.root / "state.json", {"id": deploy, "phase": "backing_up", "pid": os.getpid(), "at": time.time()})
    state = await world.stops.stop("task", task["id"])  # one line with the task that asked for it
    assert state["state"] == "stopping_after_step" and state["step"] == "Deploying" and not state["stop_anyway"]
    for kind, job_id in (("deploy", deploy), ("task", task["id"])):
        with pytest.raises(ValueError, match="finishes or rolls back"):
            await world.stops.stop(kind, job_id, anyway=True)
    assert world.pipeline.pending()
    result = {"id": deploy, "status": status, "reason": "health check failed", "repairable": True, "source": "auto",
              "task_id": task["id"], "project_id": world.project["id"], "conversation_id": world.conversation, "finished_at": time.time()}
    atomic(world.pipeline.root / "result.json", result)
    (world.pipeline.root / "request.json").unlink()
    (world.pipeline.root / "state.json").unlink()
    await world.stops.tick()
    assert world.stops.view("deploy", deploy)["state"] == "finished"  # never shown as stopped
    receipt = world.pipeline.report()
    assert receipt["status"] == status and not world.core.repair_deploy(receipt)
    assert world.tasks.get(task["id"])["state"] == "done"


@pytest.mark.asyncio
async def test_a_deploy_that_holds_the_checkout_is_stopped_as_soon_as_it_can_be(world):
    deploy = request_deploy(world)
    with fence.hold(world.settings.data_dir, exclusive=True):
        assert (await world.stops.stop("deploy", deploy))["state"] == "stopping" and world.pipeline.pending()
    await world.stops.tick()
    assert world.stops.view("deploy", deploy)["state"] == "stopped" and not world.pipeline.pending()


# ---- the direct-stop rule and the manager's action ------------------------------------------------------------------------
def test_a_message_names_a_job_only_unambiguously():
    header = {"kind": "task", "id": "abcdef1234567890", "title": "Change the header"}
    footer = {"kind": "task", "id": "bbbbbb1234567890", "title": "Change the footer"}
    admin = {"kind": "host", "id": "cccccc1234567890", "title": "Install packages"}
    everything = [header, footer, admin]
    assert names("stop the footer", footer, everything) and not names("stop the footer", header, everything)
    assert names("stop abcdef12", header, everything) and not names("stop change", header, everything)
    assert names("გააჩერე ადმინის სამუშაო", admin, everything) and not names("stop", admin, everything)


async def say(world, text, *, project="own", internal=False, conversation=None, execution=None, restricted=None, **arguments):
    """The manager calls cancel in the turn of this owner message."""
    execution = execution or "m-" + secrets.token_hex(4)
    conversation = conversation or world.conversation
    world.db.run("INSERT INTO executions(id,project_id,agent_id,status,started_at,conversation_id) VALUES(?,?,'manager','running',?,?)",
                 (execution, world.project["id"], time.time(), conversation))
    if text is not None:
        world.db.run("INSERT INTO messages(id,conversation_id,role,content,status,execution_id,created_at) VALUES(?,?,'user',?,'completed',?,?)",
                     ("u-" + execution, conversation, text, execution, time.time()))
    if restricted is not None:
        world.scheduler.restricted = restricted
    return await world.scheduler.manager_action(world.project["id"] if project == "own" else project, {
        "tool": "manager_action", "callId": "c", "internal": internal, "manager_execution_id": execution,
        "conversation_id": conversation, "arguments": {"action": "cancel", **arguments}})


@pytest.mark.asyncio
async def test_the_owners_message_stops_at_once_whatever_its_length(world):
    first = add(world, "Change the header")
    world.db.set_setting("execution_attachments:m-long", [{"id": "a"}])
    long = "The header looks fine to me now, thanks. Please stop the job that is still working on it and tell me what it changed"
    assert (await say(world, long, execution="m-long"))["state"] == "stopped" and not entries(world)
    assert world.stops.record("task", first["id"])["route"] == "chat"
    second = add(world, "Change the footer")
    done = await say(world, "გააჩერე")
    assert done["state"] == "stopped" and world.tasks.get(second["id"])["state"] == "failed"
    assert world.stops.record("task", second["id"])["route"] == "chat"
    assert (await say(world, "stop"))["status"] == "nothing to stop"


@pytest.mark.asyncio
async def test_several_matches_return_candidates_and_the_answer_decides(world):
    first, second = add(world, "Change the header"), add(world, "Change the footer")
    offered = await say(world, "stop")
    assert offered["status"] == "choose" and [c["id"] for c in offered["candidates"]] == [first["id"], second["id"]]
    execution = "m-guess"  # the manager cannot answer its own question in the same turn
    assert (await say(world, "stop", execution=execution))["status"] == "choose"
    guess = await world.scheduler.manager_action(world.project["id"], {
        "tool": "manager_action", "callId": "c", "manager_execution_id": execution, "conversation_id": world.conversation,
        "arguments": {"action": "cancel", "task_id": first["id"]}})
    assert guess["status"] == "choose" and world.tasks.get(first["id"])["state"] == "queued"
    assert (await say(world, "the second one", task_id=second["id"]))["state"] == "stopped"
    assert world.tasks.get(first["id"])["state"] == "queued"
    third = add(world, "Update the sidebar")
    assert (await say(world, "stop the sidebar", task_id=third["id"]))["state"] == "stopped"  # named in the message itself


@pytest.mark.asyncio
async def test_waiting_tasks_are_cancelled_by_exact_id_but_a_running_one_must_be_named(world):
    running, queued, held = (add(world, f"Change the {part}") for part in ("header", "footer", "sidebar"))
    world.tasks.control(held["id"], "hold")
    world.db.run("UPDATE tasks SET state='running' WHERE id=?", (running["id"],))
    # A pasted text, and a page the Browser harness opened, keep the identification rule.
    pasted = "# Plan\n\n**Do this**\n\n```\ncancel those two\n```"
    assert (await say(world, pasted, task_id=held["id"]))["status"] == "choose"
    forget = lambda: world.db.run("DELETE FROM settings WHERE key=?", (stops.OFFER + world.conversation,))  # noqa: E731
    forget()  # the next message is no answer to this question
    world.db.set_setting(confirm.TYPED + "m-page", False)
    assert (await say(world, "Do it", task_id=held["id"], execution="m-page"))["status"] == "choose"
    assert world.tasks.get(held["id"])["status"] == "held"
    forget()
    # The incident: one owner message, several ids, none of them named; a refused running one does not block the rest.
    execution = "m-both"
    assert (await say(world, "Sure, cancel those two", task_id=running["id"], execution=execution))["status"] == "choose"
    for task in (queued, held):
        done = await world.scheduler.manager_action(world.project["id"], {
            "tool": "manager_action", "callId": "c", "manager_execution_id": execution, "conversation_id": world.conversation,
            "arguments": {"action": "cancel", "task_id": task["id"]}})
        assert done["state"] == "stopped" and world.stops.record("task", task["id"])["route"] == "chat"
    assert world.tasks.get(running["id"])["state"] == "running" and world.stops.record("task", running["id"]) is None


@pytest.mark.asyncio
async def test_a_task_that_starts_meanwhile_is_not_stopped_unnamed(world, monkeypatch):
    first, _ = add(world, "Change the header"), add(world, "Change the footer")

    def started(task_id, *args, **kwargs):  # the queue claims it between the look and the cancel
        world.db.run("UPDATE tasks SET state='running' WHERE id=?", (task_id,))
        return False
    monkeypatch.setattr(world.stops, "stop_queued", started)
    assert (await say(world, "yes, do it", task_id=first["id"]))["status"] == "choose"
    assert world.stops.record("task", first["id"]) is None


@pytest.mark.asyncio
async def test_a_job_of_another_chat_needs_its_own_name(world):
    other = world.registry.add(world.settings.project_roots[0] / "other") if (world.settings.project_roots[0] / "other").mkdir() is None else None
    elsewhere = world.tasks.add(other["id"], "Elsewhere work", world.chat.conversation(other["id"])["id"])
    with pytest.raises(ValueError, match="another project"):
        await say(world, "stop elsewhere", task_id=elsewhere["id"])
    same_project = world.tasks.add(world.project["id"], "Sidebar work", None)
    assert (await say(world, "stop"))["status"] == "nothing to stop"
    world.db.run("UPDATE tasks SET state='running' WHERE id=?", (same_project["id"],))
    assert (await say(world, "stop", task_id=same_project["id"]))["status"] == "choose"  # running: its name is needed
    world.db.run("UPDATE tasks SET state='queued' WHERE id=?", (same_project["id"],))
    assert (await say(world, "stop", task_id=same_project["id"]))["state"] == "stopped"  # waiting: its exact id is enough
    assert (await say(world, "stop elsewhere", project=None, conversation=world.chat.conversation(None)["id"],
                      task_id=elsewhere["id"]))["state"] == "stopped"


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_notices_and_outside_content_never_stop_a_job(world):
    task = add(world)
    with pytest.raises(ValueError, match="explicit owner"):
        await say(world, "stop", internal=True)
    with pytest.raises(ValueError, match="typed message"):
        await say(world, None)
    for number, key in enumerate((taint.HANDOFF_KEY, taint.TURN_KEY)):
        world.db.set_setting(key + f"m-taint-{number}", {"reason": "outside"})
        with pytest.raises(ValueError):
            await say(world, "stop", execution=f"m-taint-{number}")
    assert world.tasks.get(task["id"])["state"] == "queued" and world.stops.record("task", task["id"]) is None
    world.db.set_setting(taint.WIKI_REFERENCE + "m-ok", True)  # our own notes are not outside content
    asked = await say(world, "stop", task_id=task["id"], execution="m-ok")
    assert asked["state"] == "stopped" and asked["status"] == "failed"


# ---- admin jobs -------------------------------------------------------------------------------------------------------------
def launcher(world, version=STOP_PROTOCOL):
    folder = world.settings.data_dir / "repair"
    folder.mkdir(mode=0o700, exist_ok=True)
    (folder / "launcher.py").write_text(f"STOP_PROTOCOL = {version}\nSELECTION_PROTOCOL = 3\n" if version else "SELECTION_PROTOCOL = 3\n")
    atomic(folder / "installed.json", {"repo": str(world.app), "conversation_id": world.conversation, "max_attempts": 3})
    atomic(folder / "heartbeat.json", {"at": time.time(), "as_root": False, "selection_protocol": 3, **({"stop_protocol": version} if version else {})})
    repair = Repair(world.settings.data_dir)
    repair.save_worker_provider("codex")
    return repair


def running(repair, request_id):
    row = repair.receipt(request_id)
    row.update(status="running", attempts=1, pid=os.getpid(), started_at=time.time())
    repair.save(row)


@pytest.mark.asyncio
async def test_a_waiting_admin_job_is_removed_from_the_chat_that_started_it(world):
    repair = launcher(world)
    job = repair.submit("one", "Install the example package", world.conversation)["id"]
    entry = entries_with_host(world)[0]
    assert (entry["kind"], entry["id"], entry["state"]) == ("host", job, "waiting") and "Install" in entry["title"]
    assert (await say(world, "stop"))["state"] == "stopped"
    row = repair.receipt(job)
    assert row["status"] == "failed" and row["stop"]["route"] == "chat" and repair.line() == [] and entries_with_host(world) == []
    assert world.stops.record("host", job)["state"] == "stopped"


def entries_with_host(world):
    from ai_manager.repair_agent import agent_status
    from ai_manager.repair_progress import host_requests
    cards, activity = overview(world.db, world.pipeline, None, host_requests(world.settings.data_dir), agent_status(world.settings.data_dir))
    return world.stops.jobs(cards, activity)


@pytest.mark.asyncio
async def test_a_running_admin_job_gets_a_saved_request_and_the_state_the_launcher_reports(world):
    repair = launcher(world)
    job = repair.submit("one", "Install the example package", world.conversation)["id"]
    running(repair, job)
    from ai_manager.emergency_repair import locked
    with locked(repair.root / "run.lock", False):  # the launcher is at work
        assert (await world.stops.stop("host", job))["state"] == "stopping"
        assert json.loads(repair.stop_path(job).read_text())["route"] == "page"
        with pytest.raises(ValueError, match="not offered"):
            await world.stops.stop("host", job, anyway=True)
        row = repair.receipt(job)
        row["stop"] = {"state": "stopping_after_step", "step": "Installing packages", "anyway_offered_at": None}
        repair.save(row)
        state = world.stops.view("host", job)
        assert state["state"] == "stopping_after_step" and state["protected"] and state["step"] == "Installing packages"
    row.update(status="succeeded")
    repair.save(row)
    await world.stops.tick()
    assert world.stops.record("host", job)["state"] == "finished"  # it reached its own end first


@pytest.mark.asyncio
async def test_an_older_launcher_is_named_and_nothing_looks_requested(world):
    repair = launcher(world, version=None)
    job = repair.submit("one", "Install the example package", world.conversation)["id"]
    running(repair, job)
    with pytest.raises(ValueError, match="older version.*Update it on the host: .*install_repair.py install"):
        await world.stops.stop("host", job)
    assert world.stops.record("host", job) is None and world.stops.view("host", job)["state"] == "running"
    assert "older version" in entries_with_host(world)[0]["cannot_stop"]
    assert repair.submit("two", "Another job", world.conversation)["id"]  # new admin jobs still start


@pytest.mark.asyncio
async def test_a_restricted_instance_stops_only_its_tasks(world):
    repair = launcher(world)
    job = repair.submit("one", "Install the example package", world.conversation)["id"]
    deploy = request_deploy(world)
    for job_id in (job, deploy):
        with pytest.raises(ValueError, match="(?i)restricted|not available|main"):
            await say(world, "stop " + job_id, restricted=True, job_id=job_id)
    assert (await say(world, "stop"))["status"] == "nothing to stop"  # not even listed
    task = add(world)
    assert (await say(world, "stop"))["state"] == "stopped" and world.tasks.get(task["id"])["state"] == "failed"
    assert repair.receipt(job)["status"] == "pending" and world.pipeline.pending()


# ---- the owner's API ----------------------------------------------------------------------------------------------------------
def browser_for(tmp_path, restricted=False):
    root = tmp_path / "projects"
    (root / "one").mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / "data", project_roots=(root,), secure_cookie=False, restricted=restricted,
                        project_path=root / "one" if restricted else None)
    return create_app(settings, FakeServer(settings)), settings


def sign_in(browser, settings):
    owner = {"username": "owner", "password": secrets.token_urlsafe(16)}
    browser.post("/api/setup", json={**owner, "token": (settings.data_dir / "setup-token").read_text()})
    browser.headers["X-CSRF-Token"] = browser.post("/api/login", json=owner).json()["csrf"]


def test_the_stop_endpoint_is_the_owners_alone(tmp_path):
    app, settings = browser_for(tmp_path)
    with TestClient(app, base_url="http://localhost") as browser:
        assert browser.post("/api/stop", json={"kind": "task", "id": "x"}).status_code in {401, 403}
        sign_in(browser, settings)
        state = app.state
        project = state.registry.add(settings.project_roots[0] / "one")
        state.db.run("UPDATE projects SET status='paused' WHERE id=?", (project["id"],))
        task = state.core.tasks.add(project["id"], "Change the header")
        body = {"kind": "task", "id": task["id"]}
        assert browser.post("/api/stop", json=body, headers={"X-CSRF-Token": "bad"}).status_code == 403
        for path, method, value in (("/api/stop", "post", body), ("/api/tasks/" + task["id"], "patch", {"revision": 1, "action": "cancel"}),
                                    ("/api/deployment/cancel", "post", {})):
            assert getattr(browser, method)(path, json=value, headers={BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
        assert browser.post("/api/stop", json={**body, "extra": 1}).status_code == 422
        assert browser.post("/api/stop", json={**body, "anyway": True}).status_code == 409
        listed = browser.get("/api/portfolio", params={"project_id": project["id"]}).json()["stoppable"]
        assert [(e["id"], e["state"], e["step"]) for e in listed] == [(task["id"], "waiting", "Project paused")]
        assert set(listed[0]) == {"kind", "id", "project_id", "title", "step", "since", "elapsed", "state", "protected", "stop_anyway",
                                  "remains"}
        assert browser.post("/api/stop", json=body).json()["state"] == "stopped"
        assert browser.post("/api/stop", json=body).json()["state"] == "stopped"
        assert browser.get("/api/portfolio").json()["stoppable"] == []
        assert browser.post("/api/deployment/cancel", json={}).json() == {"cancelled": False}


def test_a_restricted_instance_offers_no_admin_or_deploy_stop(tmp_path):
    app, settings = browser_for(tmp_path, restricted=True)
    with TestClient(app, base_url="http://localhost") as browser:
        sign_in(browser, settings)
        for kind in ("host", "deploy"):
            assert browser.post("/api/stop", json={"kind": kind, "id": "x"}).status_code == 403
        assert browser.get("/api/portfolio").json()["stoppable"] == []
