"""The owner composer is the only entry point for the Main SYSadmin handoff."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from fake_codex import FakeServer
from test_core import PASS, run_next, world  # noqa: F401
from test_minimal_flow import NativeFixture
from test_restricted import sign_in

from ai_manager import browser_driver, deploy_health, sysadmin_handoff, web
from ai_manager.chat import Chat
from ai_manager.config import Settings
from ai_manager.orchestration import Scheduler
from ai_manager.pipeline import atomic, read


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    projects = tmp_path / "projects"
    for name in ("SYSadmin", "Linko-Bot-Boss", "Bot Boss"):
        (projects / name).mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / "data", project_roots=(projects,), secure_cookie=False)
    root = projects / "Linko-Bot-Boss"
    original = web.SelfUpdate
    monkeypatch.setattr(web, "SelfUpdate", lambda *args: original(*args, root=root))
    app = web.create_app(settings, FakeServer(settings))
    source = app.state.registry.add(projects / "SYSadmin")["id"]
    target = app.state.registry.add(root)["id"]
    decoy = app.state.registry.add(projects / "Bot Boss")["id"]
    conversation = app.state.chat.conversation(source)["id"]
    message = {"content": "/bot-boss Add a test for archive search", "project_id": source,
               "conversation_id": conversation, "request_id": "handoff-fixture-1", "handoff_typed": True}
    app.state.db.run("UPDATE projects SET status='paused' WHERE id=?", (target,))
    with TestClient(app, base_url="http://localhost") as owner:
        sign_in(owner, settings)
        yield SimpleNamespace(app=app, owner=owner, db=app.state.db, source=source, target=target, decoy=decoy,
                              conversation=conversation, message=message)


@pytest.mark.smoke
def test_owner_queues_the_running_checkout_once(site):
    first = site.owner.post("/api/chat", json={**site.message, "target_project_id": site.decoy})
    assert first.status_code == 200, first.text
    assert site.owner.post("/api/chat", json=site.message).json() == first.json()
    [task] = site.db.all("SELECT * FROM tasks")
    assert task["id"] == first.json()["task_id"]
    assert task["project_id"] == site.target
    assert task["origin_conversation"] == site.conversation
    assert task["description"] == "Add a test for archive search"
    assert task["state"] == "queued" and not task["fast"] and not task["parallel"]
    assert not site.db.all("SELECT 1 FROM executions")
    assert not site.db.all("SELECT 1 FROM events WHERE kind='task.context'")
    assert site.owner.post("/api/chat", json={**site.message, "content": "/bot-boss A different request"}).status_code == 409


@pytest.mark.parametrize("changes", [
    {"handoff_typed": False}, {"project_id": None}, {"conversation_id": "stale"},
    {"content": '/bot-boss "Add a test"'}, {"content": "/bot-boss\nAdd a test"},
    {"content": "/bot-boss Certainly! Add a test"}, {"fast": True}, {"parallel": True},
    {"attachment_ids": ["file"]}, {"todos": ["item"]}, {"opus": True},
])
def test_rejects_unproven_or_nonordinary_commands(site, changes):
    assert site.owner.post("/api/chat", json={**site.message, **changes}).status_code == 409
    assert not site.db.all("SELECT 1 FROM tasks")


def test_authentication_browser_deploy_and_machine_provenance(site, monkeypatch):
    assert TestClient(site.app, base_url="http://localhost").post("/api/chat", json=site.message).status_code == 401
    assert site.owner.post("/api/chat", json=site.message, headers={"X-CSRF-Token": "invalid"}).status_code == 403
    assert site.owner.post("/api/chat", json=site.message, headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
    csrf = site.owner.headers["X-CSRF-Token"]
    probe_csrf = deploy_health.CSRF_PREFIX + "fixture"
    site.db.run("UPDATE sessions SET csrf=? WHERE csrf=?", (probe_csrf, csrf))
    assert site.owner.post("/api/chat", json=site.message, headers={"X-CSRF-Token": probe_csrf}).status_code == 403
    site.db.run("UPDATE sessions SET csrf=? WHERE csrf=?", (csrf, probe_csrf))
    for role in ("", "vm"):
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", role)
        assert site.owner.post("/api/chat", json=site.message).status_code == 403
    assert not site.db.all("SELECT 1 FROM tasks")


def test_no_fallback_to_a_named_project_or_duplicate_source(site):
    site.db.run("UPDATE projects SET status='removed' WHERE id=?", (site.target,))
    assert site.owner.post("/api/chat", json=site.message).status_code == 409
    site.db.run("UPDATE projects SET status='active' WHERE id=?", (site.target,))
    site.db.run("UPDATE projects SET display_name='SYSadmin' WHERE id=?", (site.decoy,))
    assert site.owner.post("/api/chat", json=site.message).status_code == 409
    assert not site.db.all("SELECT 1 FROM tasks")


def test_restricted_instance_rejects_even_with_main_role(tmp_path, monkeypatch):
    from test_restricted import instance

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    settings, app = instance(tmp_path)
    with TestClient(app, base_url="http://localhost") as owner:
        sign_in(owner, settings)
        response = owner.post("/api/chat", json={"content": "/bot-boss Add a test", "handoff_typed": True})
        assert response.status_code == 403
        assert not app.state.db.all("SELECT 1 FROM tasks")


@pytest.mark.asyncio
async def test_reports_use_origin_and_can_only_read_the_delivered_execution(world, monkeypatch):  # noqa: F811
    from ai_manager import harness, isolation

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    monkeypatch.setattr(isolation, "detect", lambda *args, **kwargs: None)
    (world.app.parent / "SYSadmin").mkdir()
    source = world.registry.add(world.app.parent / "SYSadmin")["id"]
    world.db.set_setting(harness.SELECTION + source, {"manager": "admin"})

    class ReportServer(NativeFixture):
        async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
            self.tools = dynamic_tools
            return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)

    server = ReportServer(world.settings)
    server.release = asyncio.Event()
    chat = Chat(world.db, world.registry, server)
    scheduler = Scheduler(world.db, world.registry, world.settings, world.core, chat)
    chat.action_handler = scheduler.manager_action
    origin = chat.conversation(source)["id"]
    target = world.project["id"]
    target_chat = chat.conversation(target)["id"]
    request = web.MessageBody(project_id=source, conversation_id=origin, request_id="handoff-fixture-2",
                              content="/bot-boss Add a tested change", handoff_typed=True)
    receipt = sysadmin_handoff.order(chat, world.tasks, world.app, request)
    checked = []
    world.core.gate = lambda root, base: checked.append(root) or PASS
    task = await run_next(world)
    assert checked and task["id"] == receipt["task_id"] and task["state"] == "done"
    deploy_file = world.pipeline.root / "request.json"
    deploy = read(deploy_file)
    assert deploy["project_id"] == target and deploy["conversation_id"] == origin and deploy["task_id"] == task["id"]
    await chat.deliver_results()
    jobs = list(chat.jobs.values())
    try:
        worker = world.db.one("SELECT * FROM executions WHERE task_id=?", (task["id"],))
        reply = worker["delivery_execution"]
        assert reply and world.db.one("SELECT conversation_id FROM executions WHERE id=?", (reply,))["conversation_id"] == origin
        params = {"tool": "manager_action", "conversation_id": origin, "manager_execution_id": reply,
                  "internal": True, "harness": harness.DEFAULTS["manager"]}
        result = await scheduler.manager_action(source, {**params, "arguments": {"action": "read_result"}})
        assert result["task_id"] == task["id"] and result["id"] == worker["id"]
        for args in ({"action": "read_result", "execution_id": "different"},
                     {"action": "delegate", "objective": request.content},
                     {"action": "sysadmin_handoff", "objective": request.content},
                     {"action": "deploy"}, {"action": "emergency_repair"}):
            with pytest.raises(ValueError, match="only read its own"):
                await scheduler.manager_action(source, {**params, "arguments": args})
        with pytest.raises(ValueError, match="cross-project"):
            await scheduler.manager_action(source, {**params, "manager_execution_id": "other-turn",
                "internal": False, "arguments": {"action": "delegate", "project_id": target, "objective": request.content}})
    finally:
        server.release.set()
        await asyncio.gather(*jobs)
    [tool] = server.tools
    assert tool["inputSchema"]["properties"]["action"]["enum"] == ["read_result"]
    [report] = [json.loads(prompt) for prompt in server.prompts]
    assert report["worker_result"]["execution_id"] == worker["id"] and "conversation_history" not in report
    assert world.db.one("SELECT delivery FROM executions WHERE id=?", (worker["id"],))["delivery"] == "delivered"
    deploy_file.unlink()
    atomic(world.pipeline.root / "result.json", {**deploy, "status": "success", "reason": "Healthy"})
    assert world.pipeline.report() and not world.pipeline.report()
    assert world.db.one("SELECT conversation_id FROM messages WHERE content='Deploy succeeded: Healthy'")["conversation_id"] == origin
    assert not world.db.all("SELECT 1 FROM messages WHERE conversation_id=?", (target_chat,))
