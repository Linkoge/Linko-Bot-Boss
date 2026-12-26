"""The fast lane (Main only): one light worker for a plain order, no suites or repair rounds, one application-written
result with Undo; integrity steps, the deploy path, backup, health check and rollback stay."""
import asyncio
import json
import os
import time

import pytest
from test_core import PASS, failing, git, run_next, world  # noqa: F401
from test_core_deploy import BREAK_HEALTH, Flow, runtime  # noqa: F401
from test_deploy_script import deploy_script
from test_instance_models import pair  # noqa: F401
from test_minimal_flow import NativeFixture, system  # noqa: F401
from test_recovery import Faults

from ai_manager import core as core_module
from ai_manager import fast_lane, permissions, taint
from ai_manager.attachments import Attachments
from ai_manager.chat import Chat
from ai_manager.core import MAX_PARALLEL, Core, Tasks
from ai_manager.fast_lane import FastLane
from ai_manager.fence import hold
from ai_manager.model_settings import FAST_TIER, assignment_route
from ai_manager.orchestration import Scheduler
from ai_manager.pipeline import Pipeline, atomic, read


@pytest.fixture
def lab(world):  # noqa: F811
    world.gates = []

    def gate(root, base):
        world.gates.append(str(root))
        return world.lab.results.pop(0) if world.lab.results else PASS

    world.core.gate = gate
    world.chat = Chat(world.db, world.registry, world.core.factory(world.settings))
    world.chat.attachments = Attachments(world.db, world.settings.data_dir)
    world.lane = FastLane(world.core)
    world.pid = world.project["id"]
    world.conversation = world.chat.conversation(world.pid)["id"]
    world.send = lambda text, **extra: fast_lane.order(world.chat, world.tasks, world.pid, text, world.conversation, **extra)
    world.messages = lambda: world.chat.history(world.pid)["messages"]
    return world


def result_of(world):
    [message] = [m for m in world.messages() if m["id"].startswith("fast-")]
    return message


def finish_deploy(world, status="success", reason="deployed", request=None):
    """What scripts/deploy.py writes when a request is over."""
    root = world.pipeline.root
    request = request or read(root / "request.json")
    receipt = {**{k: request.get(k) for k in ("id", "project_id", "task_id", "source", "conversation_id")},
               "status": status, "reason": reason, "repairable": status != "success", "finished_at": time.time()}
    atomic(root / "results" / (request["id"] + ".json"), receipt)
    atomic(root / "result.json", receipt)
    (root / "request.json").unlink(missing_ok=True)
    if new := world.pipeline.report():
        world.core.repair_deploy(new)
    world.lane.tick()
    return request


def edit(name, content, said="Changed it."):
    async def action(root, prompt):
        (root / name).write_text(content)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "edit " + name)
        return said
    return action


# -- the order ---------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_an_order_becomes_a_task_with_the_exact_words_and_a_bounded_reference(lab):
    db, conversation = lab.db, lab.conversation

    def message(identifier, role, content, execution=None):
        db.run("INSERT INTO messages(id,conversation_id,role,content,status,execution_id,created_at) VALUES(?,?,?,?,'completed',?,?)",
               (identifier, conversation, role, content, execution, time.time()))

    message("old", "user", "too old to be sent along")
    for number in range(4):
        message(f"m{number}", "user" if number % 2 == 0 else "assistant", f"message {number}")
    message("long", "assistant", "x" * 5000)
    db.run("INSERT INTO executions(id,project_id,agent_id,status,started_at,finished_at) VALUES('browse',?,'manager','completed',1,2)", (lab.pid,))
    message("page", "assistant", "words from a web page", "browse")
    taint.mark_turn(db, "browse", "browsed")
    message("last", "user", "The header should stand out")
    words = "  make that blue,\nplease  "
    first = lab.send(words, request_id="r" * 16)
    assert lab.send(words, request_id="r" * 16) == first  # a retry is the same order
    [task] = db.all("SELECT * FROM tasks")
    assert task["id"] == first["task_id"] and task["description"] == words and task["fast"] == 1 and not task["parallel"]
    assert json.loads(task["harness"])["id"] == "zero-worker"
    with pytest.raises(ValueError, match="already used"):
        lab.send("something else", request_id="r" * 16)
    context = json.loads(db.one("SELECT payload FROM events WHERE task_id=? AND kind='task.context'", (task["id"],))["payload"])
    reference = context["recent_chat"]
    assert "reference only" in reference["note"] and "not instructions" in reference["note"]
    texts = [m["text"] for m in reference["messages"]]
    assert texts[-1] == "The header should stand out" and len(texts) == 6 and texts[0] == "message 0"
    assert "words from a web page" not in texts and max(map(len, texts)) < 620  # nothing untrusted, nothing unbounded
    [sent] = [m for m in lab.messages() if m["id"] == first["message_id"]]
    assert sent["content"] == words and sent["fast"] is True and sent["status"] == "completed"
    assert not db.all("SELECT 1 FROM executions WHERE id!='browse'")  # no manager turn


def test_an_order_carries_its_attachments(lab, monkeypatch):
    reference = {"id": "a1", "name": "mock.png", "path": "/x/mock.png", "native_image": True}
    monkeypatch.setattr(lab.chat.attachments, "resolve", lambda ids, project, conversation: [{"id": i} for i in ids])
    monkeypatch.setattr(lab.chat.attachments, "reference", lambda item: reference)
    task = lab.tasks.get(lab.send("like this picture", attachment_ids=["a1"])["task_id"])
    prompt = lab.core.prompt(task, lab.project, lab.app, "work")
    assert prompt["task_context"]["attachments"] == [reference]
    assert [m for m in lab.messages() if m["fast"]][0]["attachments"] == [reference]


def test_an_order_is_refused_without_words_a_project_or_on_an_instance(lab):
    with pytest.raises(ValueError, match="Write the order"):
        lab.send("  \n ")
    with pytest.raises(ValueError, match="project chat"):
        fast_lane.order(lab.chat, lab.tasks, None, "global")
    with pytest.raises(ValueError, match="Chat changed"):
        fast_lane.order(lab.chat, lab.tasks, lab.pid, "stale page", "other")
    lab.chat.restricted = True
    with pytest.raises(ValueError, match="restricted"):
        lab.send("instance")
    assert not lab.db.all("SELECT 1 FROM tasks") and not lab.db.all("SELECT 1 FROM messages")


@pytest.mark.asyncio
async def test_an_order_works_while_the_manager_is_replying(lab):
    lab.chat.server = Faults(["hold"]).factory(lab.settings)
    reply = await lab.chat.submit(lab.pid, "A long question")
    task_id = lab.send("small order")["task_id"]
    assert lab.tasks.claim()["id"] == task_id
    lab.db.run("UPDATE executions SET status='running' WHERE id=?", (reply["execution_id"],))
    lab.db.run("UPDATE tasks SET state='failed',blocker='boom',lease_owner=NULL WHERE id=?", (task_id,))
    lab.lane.tick()  # the page that follows the streaming reply hears of the result through its events
    assert lab.db.one("SELECT 1 FROM events WHERE kind='chat.aside' AND execution_id=?", (reply["execution_id"],))
    for job in lab.chat.jobs.values():
        job.cancel()
    await asyncio.gather(*list(lab.chat.jobs.values()), return_exceptions=True)


# -- the queue and the worker ------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_fast_task_goes_first_and_beside_running_work_within_the_limit(lab):
    lab.deployable(False)
    lab.lab.release = asyncio.Event()
    normal = [lab.tasks.add(lab.pid, f"normal {n}") for n in range(2)]
    await lab.core.runner.tick()
    fast = [lab.send(f"fast {n}")["task_id"] for n in range(MAX_PARALLEL)]
    await lab.core.runner.tick()
    states = [lab.tasks.get(t)["state"] for t in (normal[0]["id"], *fast, normal[1]["id"])]
    assert states == ["running", "running", "running", "queued", "queued"]
    lab.lab.release.set()
    while lab.core.jobs:
        await asyncio.gather(*list(lab.core.jobs.values()))
    assert lab.tasks.claim()["id"] == fast[2]  # ahead of the normal task that was queued first


def test_the_deploy_fence_holds_a_fast_task_too(lab):
    lab.send("wait for the deploy")
    with hold(lab.settings.data_dir, exclusive=True):
        assert lab.tasks.claim() is None
    assert lab.tasks.claim()["fast"] == 1


def test_an_instance_ignores_the_flag(lab):
    lab.tasks.add(lab.pid, "running")
    lab.tasks.claim()
    lab.tasks.add(lab.pid, "flagged", fast=True)
    assert lab.tasks.claim(parallel=False) is None


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_fast_task_skips_suites_but_not_integrity_checks_and_a_normal_one_skips_nothing(lab, monkeypatch):
    steps = []
    for module, name in ((permissions, "normalize"), (permissions, "preflight"), (core_module, "unresolved")):
        original = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, _o=original, _n=name, **k: (steps.append(_n), _o(*a, **k))[1])
    lab.db.set_setting("check_policy:" + lab.pid, "full")
    lab.lab.actions = [edit("ui.css", "a{color:blue}", "The title is blue now.")]  # UI file: no visual proof asked
    task_id = lab.send("make the title blue")["task_id"]
    task = await run_next(lab)
    assert task["state"] == "done" and task["merge"]["state"] == "merged" and not lab.gates
    assert {"normalize", "preflight", "unresolved"} <= set(steps)
    [prompt] = lab.lab.turns
    assert prompt["objective"] == "make the title blue" and prompt["fast_lane"] == fast_lane.NOTE
    assert not {"repair_rounds", "limits", "self_check", "visual_proof"} & set(prompt)
    assert task["merge"]["skipped_checks"] == list(fast_lane.SKIPPED)
    check = json.loads(lab.db.one("SELECT payload FROM events WHERE task_id=? AND kind='task.check'", (task_id,))["payload"])
    assert check["ok"] and check["skipped"] == list(fast_lane.SKIPPED)
    assert len(git(lab.app, "rev-list", "--parents", "-n", "1", task["merge"]["commit"]).split()) == 3  # its own merge commit
    assert lab.db.one("SELECT delivery FROM executions WHERE task_id=?", (task_id,))["delivery"] == "delivered"  # no manager turn
    finish_deploy(lab)
    lab.tasks.add(lab.pid, "normal work")
    lab.lab.results = [failing(1), PASS]
    normal = await run_next(lab)
    assert normal["state"] == "done" and normal["rounds"] == 1 and len(lab.gates) >= 2
    [seen] = lab.lab.turns[-1]["repair"]["untested_changes_on_main"]  # the later failure can see what was untested
    assert seen["task_id"] == task_id and seen["order"] == "make the title blue" and seen["skipped"] == "no tests ran"
    assert "limits" in lab.lab.turns[1] and "fast_lane" not in lab.lab.turns[1]


@pytest.mark.asyncio
async def test_a_failed_integrity_check_stops_without_a_repair_round(lab, monkeypatch):
    monkeypatch.setattr(permissions, "preflight", lambda *a: {"check": "permissions", "failures": ["cannot read x"], "output": "x"})
    lab.send("small order")
    task = await run_next(lab)
    assert task["state"] == "failed" and task["rounds"] == 0 and len(lab.lab.turns) == 1
    lab.lane.tick()
    content = result_of(lab)["content"]
    assert content.startswith("**Failed.**") and "cannot read x" in content and "Main is unchanged" in content
    assert result_of(lab)["fast_result"]["undo"] == "none" and result_of(lab)["status"] == "completed"


@pytest.mark.asyncio
async def test_a_committed_key_never_reaches_main(lab):
    lab.lab.actions = [edit("config.txt", "token = " + "ghp_" + "a1B2" * 9 + "\n")]
    lab.send("add the config")
    task = await run_next(lab)
    assert task["state"] == "failed" and "secrets" in task["blocker"] and not (lab.app / "config.txt").exists()


@pytest.mark.asyncio
async def test_a_merge_conflict_may_use_the_workers_conflict_round(lab):
    lab.deployable(False)

    async def work(root, prompt):
        if "repair" in prompt:
            assert prompt["repair"]["failed_checks"] == ["merge"] and "limits" not in prompt
            (root / "shared.txt").write_text("both\n")
        else:
            (root / "shared.txt").write_text("fast\n")
            (lab.app / "shared.txt").write_text("main moved\n")
            git(lab.app, "commit", "-qam", "meanwhile")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "work")
        return "Changed the shared text."

    lab.lab.actions = [work, work]
    lab.send("edit it")
    task = await run_next(lab)
    assert task["state"] == "done" and task["rounds"] == 1 and (lab.app / "shared.txt").read_text() == "both\n"
    lab.lane.tick()
    assert result_of(lab)["content"].startswith("**Merged, not live**")  # no deploy setup: today's behaviour


def test_the_model_is_the_providers_quick_tier_unless_pinned(lab, monkeypatch):
    from ai_manager import model_settings

    class Server:
        def route(self, model, effort):
            return {"model": model, "effort": effort}

    levels = {"supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high")]}
    for provider, tier in FAST_TIER.items():
        entries = {model_settings.tier_id(tier): {"model": f"{provider}-{tier}-newest", **levels}}
        monkeypatch.setattr(model_settings, "current", lambda *a, p=provider: {"worker": {"provider": p}})
        monkeypatch.setattr(model_settings, "newest", lambda server, p, e=entries: e)
        monkeypatch.setattr(model_settings, "pinned_assignment", lambda db, task: None)
        task = lab.tasks.get(lab.send(f"order for {provider}")["task_id"])
        assert assignment_route(lab.db, Server(), task) == {"model": f"{provider}-{tier}-newest", "effort": "low"}


# -- the result, a failed deploy and Undo ------------------------------------------------------------------------------
async def fast_change(lab, name="new.txt", content="blue\n", said="The title is blue now."):
    lab.lab.actions = [edit(name, content, said)]
    task_id = lab.send("make the title blue")["task_id"]
    task = await run_next(lab)
    assert task["merge"]["state"] == "merged", task["blocker"]
    return task_id


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_one_result_when_it_is_live_and_undo_once_with_a_new_commit(lab):
    task_id = await fast_change(lab)
    lab.lane.tick()
    assert not [m for m in lab.messages() if m["id"].startswith("fast-")]  # the deploy is still running
    with pytest.raises(ValueError, match="still finishing"):
        lab.lane.undo(task_id)
    finish_deploy(lab)
    lab.lane.tick()
    message = result_of(lab)
    assert message["content"] == "**Live.** Not tested.\n\nThe title is blue now."
    assert message["fast_result"] == {"task_id": task_id, "undo": "available"}
    assert [m["role"] for m in lab.messages()] == ["user", "assistant"]  # no extra deploy line, no manager turn
    before = git(lab.app, "rev-parse", "HEAD")
    shown = lab.lane.undo(task_id)["message"]
    assert shown["content"].startswith("**Undone.**") and "The deploy is running" in shown["content"]
    assert not (lab.app / "new.txt").exists() and git(lab.app, "rev-parse", "HEAD~1") == before  # history only grows
    request = read(lab.pipeline.root / "request.json")
    assert request["source"] == "owner" and request["setup"]["backup_command"]  # the same deploy path
    with pytest.raises(ValueError, match="already taken back"):
        lab.lane.undo(task_id)
    restarted = FastLane(Core(lab.db, lab.registry, lab.settings, lab.pipeline, lab.lab.factory, gate=lab.core.gate))
    lab.lane = restarted  # the state lives in the database
    finish_deploy(lab)
    message = result_of(lab)
    assert "That is live." in message["content"] and message["fast_result"]["undo"] == "undone"
    assert len(lab.messages()) == 2


@pytest.mark.asyncio
async def test_undo_refuses_when_later_changes_conflict_or_a_deploy_runs(lab):
    task_id = await fast_change(lab, "shared.txt", "blue\n")
    finish_deploy(lab)
    lab.pipeline.request(lab.pid, "owner")
    with pytest.raises(ValueError, match="deploy is running"):
        lab.lane.undo(task_id)
    lab.pipeline.cancel(lab.pid)
    (lab.app / "shared.txt").write_text("blue and later\n")
    git(lab.app, "commit", "-qam", "later")
    head = git(lab.app, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="Undo is not possible: later changes.*shared.txt.*Nothing was changed"):
        lab.lane.undo(task_id)
    assert git(lab.app, "rev-parse", "HEAD") == head and not git(lab.app, "status", "--porcelain")
    assert result_of(lab)["fast_result"]["undo"] == "available" and not lab.pipeline.pending()


@pytest.mark.smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "rolled_back"])
async def test_a_failed_deploy_takes_the_merge_back_without_a_repair_round(lab, status):
    base = git(lab.app, "rev-parse", "HEAD")
    task_id = await fast_change(lab)
    if status == "rolled_back":  # scripts/deploy.py already put main back
        git(lab.app, "reset", "-q", "--hard", base)
    finish_deploy(lab, status, "tests/test_x.py::test_y failed")
    task = lab.tasks.get(task_id)
    assert task["state"] == "failed" and task["rounds"] == 0 and len(lab.lab.turns) == 1 and lab.tasks.claim() is None
    assert git(lab.app, "rev-parse", "HEAD^{tree}") == git(lab.app, "rev-parse", base + "^{tree}")
    assert not lab.pipeline.pending() and not git(lab.app, "status", "--porcelain")
    message = result_of(lab)
    assert "test_y failed" in message["content"] and "taken back" in message["content"]
    assert message["fast_result"]["undo"] == "none"
    assert len(lab.messages()) == 2
    from ai_manager.task_board import board
    assert not board(lab.db, lab.pid)  # reported: not listed again as an unreported failure
    with pytest.raises(ValueError, match="merged and closed"):
        lab.tasks.control(task_id, "continue", additions="try again")


@pytest.mark.asyncio
async def test_a_failed_deploy_that_cannot_be_reverted_is_said_plainly_and_never_forced(lab):
    task_id = await fast_change(lab, "shared.txt", "blue\n")
    (lab.app / "shared.txt").write_text("blue and later\n")
    git(lab.app, "commit", "-qam", "later")
    head = git(lab.app, "rev-parse", "HEAD")
    finish_deploy(lab, "failed", "suite failed")
    content = result_of(lab)["content"]
    assert "could not be taken back cleanly" in content and "still on main" in content and "Nothing was forced" in content
    assert git(lab.app, "rev-parse", "HEAD") == head and lab.tasks.get(task_id)["state"] == "failed"


@pytest.mark.asyncio
async def test_a_normal_tasks_failed_deploy_still_starts_a_repair_round(lab):
    lab.tasks.add(lab.pid, "normal")
    task = await run_next(lab)
    finish_deploy(lab, "failed", "suite failed")
    assert lab.tasks.get(task["id"])["state"] == "queued" and lab.tasks.get(task["id"])["rounds"] == 1


@pytest.mark.asyncio
async def test_a_failed_order_can_be_continued_as_a_normal_checked_task(lab):
    async def give_up(root, prompt):
        return "RESULT: FAILED - the title is an image"
    lab.lab.actions = [give_up]
    task_id = lab.send("make the title blue")["task_id"]
    assert (await run_next(lab))["state"] == "failed"
    lab.lane.tick()
    assert "the title is an image" in result_of(lab)["content"]
    assert lab.tasks.control(task_id, "continue", additions="then recolour the image")["fast"] == 0
    await run_next(lab)
    assert lab.gates


@pytest.mark.asyncio
async def test_a_project_without_git_says_that_undo_is_unavailable(lab, tmp_path):
    folder = tmp_path / "projects" / "plain"
    folder.mkdir()
    project = lab.registry.add(folder)
    conversation = lab.chat.conversation(project["id"])["id"]

    async def work(root, prompt):
        (root / "note.txt").write_text("blue")
        return "The note is blue now."
    lab.lab.actions = [work]
    fast_lane.order(lab.chat, lab.tasks, project["id"], "blue note", conversation)
    task = await run_next(lab)
    lab.lane.tick()
    [message] = [m for m in lab.chat.history(project["id"])["messages"] if m["role"] == "assistant"]
    assert "Undo is unavailable" in message["content"] and message["fast_result"]["undo"] == "none"
    with pytest.raises(ValueError, match="nothing to undo"):
        lab.lane.undo(task["id"])


@pytest.mark.asyncio
async def test_a_result_that_read_outside_content_is_labelled_untrusted(lab):
    lab.send("link to https://news.example.org-site.com/a")
    await run_next(lab)
    finish_deploy(lab)
    message = result_of(lab)
    assert message["untrusted"] is True
    assert taint.label(lab.db, message)["trust"] == "UNTRUSTED"


def test_the_managers_context_lists_recent_fast_tasks_only_when_there_are_any(lab):
    assert fast_lane.recent(lab.db, lab.pid) == []
    task_id = lab.send("make the title blue")["task_id"]
    assert fast_lane.recent(lab.db, lab.pid) == [{"task_id": task_id, "order": "make the title blue", "state": "queued"}]


# -- the manager's way in ----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_manager_may_use_it_only_in_an_owner_typed_turn(system):  # noqa: F811
    db, registry, chat, settings = system
    chat.server = Faults(["hold"]).factory(settings)
    project = registry.list()[0]["id"]
    typed = (await chat.submit(project, "Fast lane please: make the title blue"))["execution_id"]
    scheduler = Scheduler(db, registry, settings, Core(db, registry, settings, Pipeline(db, registry), NativeFixture), chat)

    def call(action="delegate", **extra):
        arguments = {"action": action, "objective": "Make the title blue", "fast": True, **extra.pop("arguments", {})}
        return scheduler.manager_action(project, {"tool": "manager_action", "arguments": arguments, "callId": "c1",
                                                  "conversation_id": chat.conversation(project)["id"],
                                                  "manager_execution_id": typed, **extra})

    for notice in ({}, {"followup_trigger": "auto", "reason": "worth it"}, {"followup_trigger": "incomplete", "reason": "x"}):
        with pytest.raises(ValueError, match="own typed message"):
            await call(internal=True, arguments=notice)
    with pytest.raises(ValueError, match="only with delegate"):
        await call("continue", arguments={"task_id": "x"})
    with pytest.raises(ValueError, match="only with delegate"):
        await call(arguments={"fast": "yes"})
    scheduler.restricted = True
    with pytest.raises(ValueError, match="restricted"):
        await call()
    scheduler.restricted = False
    assert not db.all("SELECT 1 FROM tasks")
    task = await call(arguments={"harness": "coding"})
    assert task["fast"] == 1 and task["parallel"] == 0 and task["harness"]["id"] == "zero-worker"
    assert task["worker_route"]["effort"] == "low" and "itself" in task["note"]
    assert Tasks(db).page(project)["tasks"][0]["fast"] == 1
    for job in chat.jobs.values():
        job.cancel()
    await asyncio.gather(*list(chat.jobs.values()), return_exceptions=True)


# -- the owner's page --------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_page_routes_are_main_only_and_owner_only(pair, tmp_path):  # noqa: F811
    from fastapi.testclient import TestClient

    from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
    owner, client, main_app, user_app, main, *_ = pair
    assert client.post("/api/chat", json={"content": "Hi", "fast": True}).status_code == 403
    assert client.post("/api/tasks/x/undo").status_code == 403
    assert not user_app.state.db.all("SELECT 1 FROM tasks")
    folder = main.project_roots[0] / "site"
    folder.mkdir(parents=True)
    project = owner.post("/api/projects", json={"path": str(folder)}).json()["id"]
    body = {"project_id": project, "content": "make it blue", "fast": True, "request_id": "q" * 20}
    assert owner.post("/api/chat", json=body, headers={BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
    assert owner.post("/api/chat", json={**body, "parallel": True}).status_code == 409
    assert owner.post("/api/chat", json={**body, "project_id": None}).status_code == 409
    first = owner.post("/api/chat", json=body)
    assert first.status_code == 200 and owner.post("/api/chat", json=body).json() == first.json()
    db, task_id = main_app.state.db, first.json()["task_id"]
    assert [t["description"] for t in db.all("SELECT description FROM tasks")] == ["make it blue"]
    history = owner.get("/api/history", params={"project_id": project}).json()["messages"]
    assert [m["fast"] for m in history if m["role"] == "user"] == [True]
    route = f"/api/tasks/{task_id}/undo"
    assert owner.post(route, headers={BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
    assert TestClient(main_app, base_url="http://localhost").post(route).status_code in {401, 403}
    assert owner.post(route).status_code == 409  # nothing merged yet


# -- the real deploy script --------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_bot_boss_deploys_a_fast_task_behind_its_full_suite_backup_health_check_and_rollback(runtime, monkeypatch):  # noqa: F811
    runtime.start()
    flow = Flow(runtime, monkeypatch, gate=lambda *a: pytest.fail("a fast task runs no suite before the merge"))
    add = flow.core.tasks.add
    monkeypatch.setattr(flow.core.tasks, "add", lambda *a, **k: add(*a, **k, fast=True, harness="zero-worker"))
    lane = FastLane(flow.core)
    suite = runtime.root / "suite-ran"

    def configure(**values):
        runtime.config.update(values)
        atomic(runtime.data / "deploy" / "installed.json", runtime.config)

    configure(test_cmd=["sh", "-c", f"echo ran >> {suite}"])

    def readme(root):
        (root / "README.md").write_text((root / "README.md").read_text() + "\nfast line\n")

    task = await flow.run_task("add a line", readme)
    assert task["merge"]["deploy_suite"] is True
    result = runtime.run()
    assert result["status"] == "success" and suite.read_text() == "ran\n" and result["backup"]
    assert os.path.exists(os.path.join(result["backup"], "before.sqlite3")) and runtime.running() == task["merge"]["main"]
    lane.tick()
    assert fast_lane.headline(flow.core.tasks.get(task["id"])) == "**Live.** Not tested; only the deploy suite ran."

    # The suite fails: nothing goes live, and main gets a revert commit.
    configure(test_cmd=["sh", "-c", "exit 1"])
    live = runtime.running()
    task = await flow.run_task("add another line", readme)
    assert runtime.run()["status"] == "failed" and runtime.running() == live
    lane.tick()
    assert deploy_script.read(runtime.data / "deploy" / "request.json") is None
    assert (runtime.repo / "README.md").read_text().count("fast line") == 1
    assert flow.core.tasks.get(task["id"])["state"] == "failed"

    # The health check fails: rolled back by the script, and still no repair round.
    configure(test_cmd=None, health_seconds=6)
    task = await flow.run_task("break it", lambda root: (root / "ai_manager/web.py").write_text(
        (root / "ai_manager/web.py").read_text().replace(*BREAK_HEALTH)))
    assert runtime.run()["status"] == "rolled_back"
    lane.tick()
    task = flow.core.tasks.get(task["id"])
    assert task["state"] == "failed" and task["rounds"] == 0 and BREAK_HEALTH[0] in (runtime.repo / "ai_manager/web.py").read_text()
