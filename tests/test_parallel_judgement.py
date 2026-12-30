"""Parallel work by the manager's own judgement (Main only): owner turns and trusted result turns start independent work
beside the running task without asking; what stays refused is refused in code. See README.md, "Parallel work"."""
import time
from pathlib import Path

import pytest
from test_core import world  # noqa: F401
from test_followups import World
from test_manager_chat_control import act  # noqa: F401
from test_parallel_send import finish, lab, states  # noqa: F401

from ai_manager import taint
from ai_manager.codex import MANAGER_INSTRUCTIONS
from ai_manager.core import MAX_PARALLEL
from ai_manager.harness import save
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.pipeline import RESTRICTED

ROOT = Path(__file__).parents[1]


@pytest.fixture
def notices(tmp_path):
    made = World(tmp_path)
    made.running = made.tasks.add(made.project, "running work", made.conversation)
    assert made.tasks.claim()["id"] == made.running["id"]
    made.waiting = made.tasks.add(made.project, "independent work", made.conversation, chain_root="another-request")
    made.finished = made.owner_task(state="done", blocker="", rounds=0)
    made.turn = made.notice(made.finished)
    return made


async def release(world, turn=None, **arguments):  # noqa: F811
    return await world.act("release", turn or world.turn, **{"task_id": world.waiting["id"], "parallel": True, **arguments})


def followups(world):  # noqa: F811
    return world.db.all("SELECT 1 FROM events WHERE kind='task.auto_followup'")


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_trusted_result_turn_starts_independent_queued_work_once_and_uncounted(notices):
    flagged = await release(notices)
    assert flagged["parallel"] == 1 and flagged["status"] == "queued"
    assert (await release(notices))["revision"] == flagged["revision"]  # replayed: no change
    assert len(notices.db.all("SELECT 1 FROM events WHERE kind='task.parallel'")) == 1
    assert notices.tasks.claim()["id"] == notices.waiting["id"]
    with pytest.raises(ValueError, match="already running"):
        await release(notices)
    assert not followups(notices) and not notices.chat_lines()
    follow = await notices.follow(notices.finished, trigger="incomplete", reason="The button is missing", parallel=True)
    assert follow["parallel"] == 1 and len(followups(notices)) == 1  # an authorized follow-up may run beside too
    assert notices.chat_lines()[0].startswith("Auto follow-up 1/3")


@pytest.mark.asyncio
async def test_a_result_turn_never_touches_held_scheduled_foreign_or_plain_work(notices):
    tasks, foreign = notices.tasks, notices.tasks.add(notices.other, "elsewhere")
    with pytest.raises(ValueError, match="project of the result"):
        await release(notices, task_id=foreign["id"])
    with pytest.raises(ValueError, match="project of the result"):
        await release(notices, project=notices.other, task_id=foreign["id"])
    with pytest.raises(ValueError, match="project of the result"):
        await release(notices, task_id="unknown")
    with pytest.raises(ValueError, match="no worker result"):
        await release(notices, "not-a-notice")
    with pytest.raises(ValueError, match="needs an owner-typed message"):
        await release(notices, parallel=False)
    with pytest.raises(ValueError, match="To-Dos"):
        await notices.act("delegate", notices.turn, objective="Start it", todos=["t"], parallel=True, followup_trigger="incomplete",
                          reason="x")
    tasks.control(notices.waiting["id"], "hold")
    with pytest.raises(ValueError, match="held"):
        await release(notices)
    # The same objective as a held task does not release it through a follow-up either.
    with pytest.raises(ValueError, match="held"):
        await notices.follow(notices.finished, trigger="incomplete", reason="missing", objective="independent work", parallel=True)
    assert tasks.get(notices.waiting["id"])["status"] == "held"
    task = tasks.get(notices.waiting["id"])
    tasks.control(task["id"], "schedule", task["revision"], start_at=time.time() + 7200)
    with pytest.raises(ValueError, match="start time"):
        await release(notices)
    assert not notices.db.all("SELECT 1 FROM tasks WHERE parallel=1") and not followups(notices)


@pytest.mark.asyncio
async def test_a_result_turn_starts_nothing_paused_offline_stopped_untrusted_or_on_ask(notices):
    def status(value):
        notices.registry.update(notices.project, notices.registry.get(notices.project)["revision"], {"status": value})
    status("paused")
    with pytest.raises(ValueError, match="paused"):
        await release(notices)
    status("active")
    notices.db.set_setting("github_tier:" + notices.project, "offline")
    with pytest.raises(ValueError, match="offline"):
        await release(notices)
    notices.db.set_setting("github_tier:" + notices.project, "personal")
    save(notices.db, notices.project, {"autonomy": "ask"})
    with pytest.raises(ValueError, match="'ask'"):
        await release(notices)
    save(notices.db, notices.project, {"autonomy": "finish_request"})
    stopped = notices.owner_task(root="stopped-request", blocker="Cancelled by owner")
    with pytest.raises(ValueError, match="owner stopped"):
        await release(notices, notices.notice(stopped))
    sibling = notices.owner_task(root="stopped-request", state="done", blocker="")
    with pytest.raises(ValueError, match="owner stopped"):  # another task of the request the owner stopped
        await release(notices, notices.notice(sibling))
    notices.db.set_setting("stop:task:" + notices.waiting["id"], {"state": "stopping"})
    with pytest.raises(ValueError, match="owner stopped"):
        await release(notices)
    notices.db.run("DELETE FROM settings WHERE key LIKE 'stop:task:%'")
    outside = notices.owner_task(state="done", blocker="")
    with notices.db.transaction() as conn:
        taint.mark(notices.db, conn, notices.project, outside["id"], "browsed the web")
    with pytest.raises(ValueError, match="untrusted result"):
        await release(notices, notices.notice(outside))
    notices.db.run("UPDATE executions SET stop_requested=1 WHERE id=?", (notices.turn,))
    with pytest.raises(ValueError, match="has stopped"):
        await release(notices)
    notices.scheduler.restricted = True
    with pytest.raises(ValueError, match=RESTRICTED):
        await release(notices, notices.notice(notices.finished))
    assert not notices.db.all("SELECT 1 FROM tasks WHERE parallel=1")


@pytest.mark.asyncio
async def test_a_waiting_flagged_task_never_starts_beside_later_work_it_was_not_compared_with(lab):  # noqa: F811
    pid, tasks = lab.project["id"], lab.tasks
    first = tasks.add(pid, "first")
    assert tasks.claim()["id"] == first["id"]
    flagged = tasks.add(pid, "flagged", parallel=True)
    lab.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (time.time() + 600, flagged["id"]))
    colliding = tasks.add(pid, "collides with flagged")  # queued normally: the manager saw the collision
    lab.db.run("UPDATE tasks SET state='done' WHERE id=?", (first["id"],))
    assert tasks.claim()["id"] == colliding["id"]
    lab.db.run("UPDATE tasks SET retry_at=NULL WHERE id=?", (flagged["id"],))
    assert tasks.claim() is None
    compared = tasks.add(pid, "compared with both", parallel=True)
    assert tasks.claim()["id"] == compared["id"]  # it does not hold up work that was compared
    renewed = tasks.run_beside(flagged["id"])  # a new comparison
    assert renewed["revision"] == tasks.run_beside(flagged["id"])["revision"]
    assert tasks.claim()["id"] == flagged["id"]


@pytest.mark.asyncio
async def test_continued_flagged_work_starts_beside_known_work_only(lab):  # noqa: F811
    pid, tasks = lab.project["id"], lab.tasks
    known, flagged = tasks.add(pid, "known"), tasks.add(pid, "flagged", parallel=True)
    assert [tasks.claim()["id"], tasks.claim()["id"]] == [known["id"], flagged["id"]]
    lab.db.run("UPDATE tasks SET state='failed' WHERE id=?", (flagged["id"],))
    tasks.control(flagged["id"], "continue")
    assert tasks.claim()["id"] == flagged["id"]
    lab.db.run("UPDATE tasks SET state='failed' WHERE id=?", (flagged["id"],))
    newer = tasks.add(pid, "flagged while the other was finished", parallel=True)
    assert tasks.claim()["id"] == newer["id"]
    tasks.control(flagged["id"], "continue")
    assert tasks.claim() is None
    lab.db.run("UPDATE tasks SET state='done' WHERE id=?", (newer["id"],))
    assert tasks.claim()["id"] == flagged["id"]


@pytest.mark.asyncio
async def test_the_cap_holds_for_work_released_by_the_manager(lab, act):  # noqa: F811
    queued = [lab.tasks.add(lab.project["id"], f"task {n}") for n in range(MAX_PARALLEL + 2)]
    await lab.core.runner.tick()
    for task in queued[1:]:
        assert (await act("release", task_id=task["id"], parallel=True))["parallel"] == 1
    for _ in range(3):
        await lab.core.runner.tick()
    assert states(lab, *queued) == ["running"] * MAX_PARALLEL + ["queued"] * 2
    await finish(lab)


@pytest.mark.asyncio
async def test_all_projects_may_start_independent_work_too(lab, act):  # noqa: F811
    made = await act("delegate", objective="independent", parallel=True, project=None, project_id=lab.project["id"])
    assert made["parallel"] == 1


def test_no_text_asks_for_an_owner_request_any_more():
    prompt = (ROOT / "harnesses/zero/prompt.md").read_text()
    described = MANAGER_TOOL["inputSchema"]["properties"]["parallel"]["description"]
    assert "Parallel work (Main only) is your call; never ask" in prompt and "wait for their answer" not in prompt
    assert "Your own judgement" in described and "typed message" not in described
    assert "the owner may ask for a task to run beside" not in MANAGER_INSTRUCTIONS
    assert "On Main the manager may run independent work beside it (at most 3)" in MANAGER_INSTRUCTIONS


@pytest.mark.asyncio
async def test_six_joins_only_two_after_restart(lab, act):
    from ai_manager.core import Tasks
    from ai_manager.db import Database
    from ai_manager.task_board import board

    pid = lab.project["id"]
    ids = [lab.tasks.add(pid, f"Task {i}")["id"] for i in range(1, 6)]
    six = await act("delegate", objective="Task 6", parallel=True, parallel_with=[ids[1]])
    assert next(t for t in board(lab.db) if t["id"] == six["id"])["partner_title"] == "Task 2"
    tasks = Tasks(Database(lab.db.path))
    assert tasks.claim()["id"] == ids[0]
    assert tasks.claim() is None
    lab.db.run("UPDATE tasks SET state='done' WHERE id=?", (ids[0],))
    assert tasks.claim()["id"] == ids[1]
    assert tasks.claim(parallel=False) is None
    assert tasks.claim()["id"] == six["id"]
    assert tasks.claim() is None


@pytest.mark.parametrize("outcome", ["cancel", "hold", "schedule", "failed", "done"])
def test_partner_fallback_preserves_fifo(lab, outcome):
    tasks, pid = lab.tasks, lab.project["id"]
    partner, ahead = [tasks.add(pid, name)["id"] for name in ("Partner", "Ahead")]
    last = tasks.add(pid, "Last", parallel=True, parallel_with=[partner])
    if outcome == "schedule":
        tasks.control(partner, outcome, tasks.get(partner)["revision"], start_at=time.time() + 7200)
    elif outcome in ("cancel", "hold"):
        tasks.control(partner, outcome)
    else:
        lab.db.run("UPDATE tasks SET state=? WHERE id=?", (outcome, partner))
    assert tasks.claim()["id"] == ahead
    assert tasks.claim() is None
    lab.db.run("UPDATE tasks SET state='done' WHERE id=?", (ahead,))
    assert tasks.claim()["id"] == last["id"]


def test_pair_checks_every_running_id_and_cap(lab):
    tasks, pid = lab.tasks, lab.project["id"]
    one = tasks.add(pid, "One")["id"]
    two = tasks.add(pid, "Two", parallel=True)["id"]
    only_two = tasks.add(pid, "Only two", parallel=True, parallel_with=[two])
    both = tasks.add(pid, "Both", parallel=True, parallel_with=[two, one])
    tasks.add(pid, "Fourth", parallel=True, parallel_with=[two, one, both["id"]])
    assert [tasks.claim()["id"] for _ in range(3)] == [one, two, both["id"]]
    assert tasks.claim() is None
    assert tasks.get(only_two["id"])["state"] == "queued"


@pytest.mark.asyncio
async def test_release_pairs_once_and_owner_can_override(lab, act):
    tasks, pid = lab.tasks, lab.project["id"]
    first, partner, last = [tasks.add(pid, name)["id"] for name in ("First", "Partner", "Last")]
    assert tasks.claim()["id"] == first
    args = dict(task_id=last, parallel=True, parallel_with=[partner])
    paired = await act("release", **args)
    assert paired["parallel_with"] == [partner]
    assert (await act("release", **args))["revision"] == paired["revision"]
    assert tasks.claim() is None
    await act("release", task_id=last, parallel=True)
    assert tasks.claim()["id"] == last


@pytest.mark.asyncio
async def test_one_by_one_drains_in_order(lab):
    from ai_manager.task_board import board

    tasks, pid = lab.tasks, lab.project["id"]
    first = tasks.add(pid, "First")
    second = tasks.add(pid, "Second", parallel=True)
    await lab.core.runner.tick()
    tasks.set_one_by_one(pid, True)
    assert states(lab, first, second) == ["running", "running"]
    normal = tasks.add(pid, "Normal")
    parallel = tasks.add(pid, "Parallel", parallel=True)
    fast = tasks.add(pid, "Fast", fast=True)
    assert tasks.claim() is None
    await finish(lab)
    assert states(lab, first, second) == ["done", "done"]
    order = [normal["id"], parallel["id"], fast["id"]]
    assert [row["id"] for row in board(lab.db, pid)] == order
    for tid in order:
        assert lab.db.one_by_one_projects() == [pid]
        assert tasks.claim()["id"] == tid
        assert tasks.claim() is None
        lab.db.run("UPDATE tasks SET state='done' WHERE id=?", (tid,))
    assert not lab.db.one_by_one_projects()


def test_one_by_one_restart_and_manual_off(lab):
    from ai_manager.chat import Chat
    from ai_manager.core import Tasks
    from ai_manager.db import Database

    tasks, pid = lab.tasks, lab.project["id"]
    partner = tasks.add(pid, "Partner")["id"]
    paired = tasks.add(pid, "Paired", parallel=True, parallel_with=[partner])
    tasks.add(pid, "Independent", parallel=True)
    assert tasks.claim()["id"] == partner
    tasks.set_one_by_one(pid, True)
    tasks = Tasks(Database(lab.db.path))
    chat = Chat(tasks.db, lab.registry, None)
    assert chat.context(pid)["one_by_one"]["projects"] == [pid]
    other = lab.app.parent / "other"
    other.mkdir()
    oid = lab.registry.add(other)["id"]
    tasks.add(oid, "Other")
    tasks.add(oid, "Other parallel", parallel=True)
    assert [tasks.claim()["project_id"] for _ in range(2)] == [oid, oid]
    assert tasks.claim() is None
    tasks.set_one_by_one(pid, False)
    assert tasks.claim()["parallel_with"] == paired["parallel_with"]
    assert tasks.claim()["description"] == "Independent"


def test_one_by_one_waits_for_retry_only(lab):
    tasks, pid = lab.tasks, lab.project["id"]
    later = time.time() + 3600
    tasks.add(pid, "Scheduled", start_at=later)
    held = tasks.add(pid, "Held")
    tasks.control(held["id"], "hold")
    retry = tasks.add(pid, "Retry")
    lab.db.run("UPDATE tasks SET retry_at=? WHERE id=?", (later, retry["id"]))
    tasks.set_one_by_one(pid, True)
    assert tasks.claim() is None
    assert lab.db.one_by_one_projects() == [pid]
    tasks.control(retry["id"], "cancel")
    assert not lab.db.one_by_one_projects()
