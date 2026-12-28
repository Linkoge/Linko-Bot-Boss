"""What the owner can ask the manager in chat without a button: work beside the running task, and To-Dos removed."""
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from test_core import git, world  # noqa: F401
from test_followups import World
from test_parallel_send import finish, lab, states  # noqa: F401

from ai_manager import confirm, harness, taint
from ai_manager.chat import PARALLEL, Chat
from ai_manager.core import FILES_SHOWN, MAX_PARALLEL
from ai_manager.orchestration import MANAGER_TOOL, RESTRICTED_TOOL, Scheduler
from ai_manager.pipeline import RESTRICTED
from ai_manager.project_messaging import TURN
from ai_manager.todos import Todos


@pytest.fixture
def act(lab):  # noqa: F811
    """Manager actions of an owner-typed turn in the project's chat, on the real queue."""
    chat = Chat(lab.db, lab.registry, lab.lab.factory(lab.settings))
    lab.scheduler = Scheduler(lab.db, lab.registry, lab.settings, lab.core, chat)
    conversation = chat.conversation(lab.project["id"])["id"]

    async def run(action, *, turn="owner-turn", internal=False, project="own", **arguments):
        return await lab.scheduler.manager_action(lab.project["id"] if project == "own" else project, {
            "tool": "manager_action", "callId": "c", "internal": internal, "manager_execution_id": turn,
            "conversation_id": conversation, "arguments": {"action": action, **arguments}})
    return run


@pytest.fixture
def notices(tmp_path):
    return World(tmp_path)


# ---- parallel by chat ------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.asyncio
async def test_an_owner_turn_starts_work_beside_the_running_task_within_the_cap(lab, act):  # noqa: F811
    first, normal = lab.tasks.add(lab.project["id"], "first"), lab.tasks.add(lab.project["id"], "second, normal")
    await lab.core.runner.tick()
    asked = [await act("delegate", objective=f"beside {n}", parallel=True) for n in range(MAX_PARALLEL)]
    assert all(t["parallel"] == 1 for t in asked)
    assert (await act("delegate", objective="plain", parallel=False))["parallel"] == 0
    for _ in range(3):
        await lab.core.runner.tick()
    assert states(lab, first, normal, *asked) == ["running", "queued", "running", "running", "queued"]
    await finish(lab)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", (False, True))
async def test_a_waiting_task_is_flagged_and_starts_beside_the_running_one(lab, act, held):  # noqa: F811
    pid = lab.project["id"]
    first, ahead, wanted = (lab.tasks.add(pid, text) for text in ("first", "ahead", "wanted"))
    if held:
        lab.tasks.control(wanted["id"], "hold")
    await lab.core.runner.tick()
    flagged = await act("release", task_id=wanted["id"], parallel=True)
    assert flagged["parallel"] == 1 and flagged["status"] == "queued"
    assert (await act("release", task_id=wanted["id"], parallel=True))["revision"] == flagged["revision"]  # repeated: no change
    await lab.core.runner.tick()
    assert states(lab, first, ahead, wanted) == ["running", "queued", "running"]
    with pytest.raises(ValueError, match="already running"):
        await act("release", task_id=wanted["id"], parallel=True)
    await finish(lab)
    with pytest.raises(ValueError, match="already finished"):
        await act("release", task_id=wanted["id"], parallel=True)


@pytest.mark.asyncio
async def test_delegating_the_same_waiting_objective_flags_that_task(lab, act):  # noqa: F811
    waiting = await act("delegate", objective="Paint the fence", turn="t1")
    again = await act("delegate", objective="Paint the fence", parallel=True, turn="t2")
    assert waiting["parallel"] == 0 and again["id"] == waiting["id"] and again["parallel"] == 1


@pytest.mark.asyncio
async def test_a_scheduled_task_keeps_the_owners_start_time(lab, act):  # noqa: F811
    task = lab.tasks.add(lab.project["id"], "later", start_at=time.time() + 3600)
    with pytest.raises(ValueError, match="start time"):
        await act("release", task_id=task["id"], parallel=True)
    assert lab.tasks.get(task["id"])["parallel"] == 0 and lab.tasks.get(task["id"])["start_at"]


@pytest.mark.asyncio
async def test_only_the_owners_own_project_turn_on_main_gets_parallel_work(lab, act, monkeypatch):  # noqa: F811
    task = lab.tasks.add(lab.project["id"], "waiting")
    lab.db.set_setting(TURN + "peer", {"kind": "receive"})
    lab.db.set_setting(confirm.TYPED + "page", False)
    lab.db.set_setting(taint.TURN_KEY + "outside", "read a page")
    lab.db.set_setting(taint.HANDOFF_KEY + "handoff", True)
    calls = (("delegate", {"objective": "new"}), ("release", {"task_id": task["id"]}))
    for action, arguments in calls:
        for turn, match in (("page", "typed message"), ("outside", "typed message"), ("handoff", "typed message"),
                            ("peer", "Project messages")):
            with pytest.raises(ValueError, match=match):
                await act(action, parallel=True, turn=turn, **arguments)
        for extra in ({}, {"followup_trigger": "auto", "reason": "worth it"}):
            with pytest.raises(ValueError, match="typed message"):
                await act(action, parallel=True, internal=True, turn="notice", **arguments, **extra)
        with pytest.raises(ValueError, match="project's chat"):  # All Projects, where the button is refused too
            await act(action, parallel=True, project=None, project_id=lab.project["id"], **arguments)
        with pytest.raises(ValueError, match="parallel is true or false"):
            await act(action, parallel="yes", **arguments)
    with pytest.raises(ValueError, match="only with delegate or release"):
        await act("continue", task_id=task["id"], objective="more", parallel=True)
    with pytest.raises(ValueError, match="not with fast"):
        await act("delegate", objective="quick", parallel=True, fast=True)
    monkeypatch.setattr(lab.scheduler, "restricted", True)
    for action, arguments in calls:
        with pytest.raises(ValueError, match=RESTRICTED):
            await act(action, parallel=True, **arguments)
    assert [t["parallel"] for t in lab.db.all("SELECT parallel FROM tasks")] == [0]


@pytest.mark.asyncio
async def test_the_button_still_flags_the_delegated_task(lab, act):  # noqa: F811
    lab.db.set_setting(PARALLEL + "pressed", True)
    assert (await act("delegate", objective="With the button", turn="pressed"))["parallel"] == 1
    assert (await act("delegate", objective="Without", turn="other"))["parallel"] == 0


@pytest.mark.asyncio
async def test_a_running_tasks_changed_files_are_reported_or_unknown(lab, act):  # noqa: F811
    task = lab.tasks.add(lab.project["id"], "edit things")
    assert "changed_files" not in await act("read_task", task_id=task["id"])  # waiting: nothing to report
    row = lab.tasks.claim()
    assert (await act("read_task", task_id=task["id"]))["changed_files"]["status"] == "unknown"  # no workspace yet
    root = Path(lab.core.workspace(row, lab.project))

    async def changed():
        return (await act("read_task", task_id=task["id"]))["changed_files"]
    assert await changed() == {"status": "known", "files": [], "total": 0}
    (root / "committed.py").write_text("1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "one")
    git(root, "mv", "committed.py", "renamed.py")
    (root / "shared.txt").write_text("edited\n")
    (root / "ახალი.txt").write_text("new\n")
    git(root, "mv", "renamed.py", "final.py")
    assert await changed() == {"status": "known", "files": ["final.py", "shared.txt", "ახალი.txt"], "total": 3}
    for n in range(FILES_SHOWN):
        (root / f"many-{n}.txt").write_text("x")
    many = await changed()
    assert many["total"] == FILES_SHOWN + 3 and len(many["files"]) == FILES_SHOWN
    base = lab.tasks.get(task["id"])["workspace_base"]
    lab.db.run("UPDATE tasks SET workspace_base=? WHERE id=?", ("0" * 40, task["id"]))
    broken = await changed()  # what could be read is evidence, but never a complete list
    assert broken["status"] == "unknown" and broken["reason"] and "files" not in broken and broken["seen"]["total"]
    lab.db.run("UPDATE tasks SET workspace_base=? WHERE id=?", (base, task["id"]))
    root.rename(root.with_name("moved"))
    gone = await changed()
    assert gone["status"] == "unknown" and gone["reason"] and "files" not in gone


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
@pytest.mark.asyncio
async def test_a_folder_git_cannot_read_makes_the_list_unknown(lab, act):  # noqa: F811
    task = lab.tasks.add(lab.project["id"], "edit things")
    root = Path(lab.core.workspace(lab.tasks.claim(), lab.project))
    (root / "closed").mkdir(mode=0o000)
    try:
        assert subprocess.run(["git", "-C", str(root), "ls-files", "-o"], capture_output=True).returncode == 0  # only a warning
        found = (await act("read_task", task_id=task["id"]))["changed_files"]
        assert found["status"] == "unknown" and "files" not in found
    finally:
        (root / "closed").chmod(0o700)


def test_the_tool_offers_it_on_main_only():
    assert MANAGER_TOOL["inputSchema"]["properties"]["parallel"]["type"] == "boolean"
    assert "parallel" not in RESTRICTED_TOOL["inputSchema"]["properties"]
    for tool in (MANAGER_TOOL, RESTRICTED_TOOL):
        assert "archive_todo" in tool["inputSchema"]["properties"]["action"]["enum"]
    assert "archive_todo" in harness.builtin("admin").actions


# ---- To-Dos removed by chat ------------------------------------------------------------------------------------------------
def archived_events(world):  # noqa: F811
    return [json.loads(r["payload"]) for r in world.db.all("SELECT payload FROM events WHERE kind='todo.archived' ORDER BY seq")]


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_the_owner_removes_a_todo_in_chat_and_can_restore_it(notices):
    todos = Todos(notices.db)
    idea = todos.save(notices.project, "Loose thought", kind="idea")
    ready = todos.save(notices.project, "Paint the fence")
    # Its own task was cancelled, and another completed task did the work.
    original = notices.tasks.add(notices.project, "Paint the fence", notices.conversation, todos=[ready["id"]])
    other = notices.owner_task(state="done", blocker="")

    async def remove(entry, **more):
        return await notices.act("archive_todo", "owner-turn", internal=False, todo_id=entry["id"], **more)
    with pytest.raises(ValueError, match="still queued or running"):
        await remove(ready)
    notices.tasks.control(original["id"], "cancel")
    for _ in range(2):  # before and after the scheduler returns it to the list
        assert (await remove(ready, task_id=other["id"]))["already"] is False
        assert (await remove(ready, task_id=other["id"]))["already"] is True  # repeated: harmless
        assert todos.restore(ready["id"], notices.project)["archived_at"] is None
    assert (await remove(idea))["status"] == "archived"
    assert archived_events(notices) == [{"todo_id": ready["id"], "by": "manager", "completed_by": other["id"]}] * 2 + [
        {"todo_id": idea["id"], "by": "manager"}]


@pytest.mark.asyncio
async def test_what_is_refused_when_removing_a_todo(notices):
    todos = Todos(notices.db)
    ready, foreign = todos.save(notices.project, "Mine"), todos.save(notices.other, "Theirs")
    waiting = notices.tasks.add(notices.project, "waiting", notices.conversation)
    elsewhere = notices.owner_task(project=notices.other, state="done", blocker="")

    async def remove(turn="owner-turn", **arguments):
        return await notices.act("archive_todo", turn, internal=False, **arguments)
    for arguments, match in (({"todo_id": foreign["id"]}, "another project"), ({"todo_id": "nothing"}, "does not exist"), ({}, "does not exist"),
                             ({"todo_id": foreign["id"], "project_id": notices.other}, "intended project"),
                             ({"todo_id": ready["id"], "task_id": waiting["id"]}, "not done"),
                             ({"todo_id": ready["id"], "task_id": elsewhere["id"]}, "another project")):
        with pytest.raises(ValueError, match=match):
            await remove(**arguments)
    notices.db.set_setting(taint.TURN_KEY + "outside", "read a page")
    notices.db.set_setting(confirm.TYPED + "page", False)
    for turn in ("outside", "page"):
        with pytest.raises(ValueError, match="typed message"):
            await remove(turn, todo_id=ready["id"])
    # A failed try that was continued works on the entry again, although the list shows it.
    tried = notices.tasks.add(notices.project, "try", notices.conversation, todos=[ready["id"]])
    notices.fail(tried["id"])
    todos.reconcile()
    notices.tasks.control(tried["id"], "continue")
    with pytest.raises(ValueError, match="still queued or running"):
        await remove(todo_id=ready["id"])
    assert not archived_events(notices)


@pytest.mark.asyncio
async def test_a_result_turn_only_clears_a_ready_todo_with_a_done_task(notices):
    todos = Todos(notices.db)
    ready, idea = todos.save(notices.project, "Leftover copy"), todos.save(notices.project, "Thought", kind="idea")
    foreign = todos.save(notices.other, "Theirs")
    done, failed = notices.owner_task(state="done", blocker=""), notices.owner_task()
    elsewhere = notices.owner_task(project=notices.other, state="done", blocker="")
    turn = notices.notice(done)
    for arguments in ({"todo_id": ready["id"]}, {"todo_id": idea["id"], "task_id": done["id"]},
                      {"todo_id": ready["id"], "task_id": failed["id"]}, {"todo_id": ready["id"], "task_id": elsewhere["id"]},
                      {"todo_id": foreign["id"], "task_id": done["id"]}):
        with pytest.raises(ValueError):
            await notices.act("archive_todo", turn, **arguments)
    with pytest.raises(ValueError, match="no worker result"):
        await notices.act("archive_todo", "no-notice", todo_id=ready["id"], task_id=done["id"])
    outside = notices.owner_task(state="done", blocker="")
    with notices.db.transaction() as conn:
        taint.mark(notices.db, conn, notices.project, outside["id"], "browsed the web")
    with pytest.raises(ValueError, match="untrusted result"):
        await notices.act("archive_todo", notices.notice(outside), todo_id=ready["id"], task_id=done["id"])
    assert not archived_events(notices)
    assert (await notices.act("archive_todo", turn, todo_id=ready["id"], task_id=done["id"]))["status"] == "archived"
    assert todos.restore(ready["id"])["title"] == "Leftover copy"
