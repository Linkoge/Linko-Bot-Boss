"""End-to-end project messaging over disposable SQLite installations and a fake provider."""
import asyncio
import json

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_restricted import sign_in
from test_core import ScriptedServer, run_next, world  # noqa: F401

from ai_manager import project_messaging as pm
from ai_manager.chat import Chat
from ai_manager.config import Settings
from ai_manager.core import Tasks
from ai_manager.db import Database
from ai_manager.registry import Registry
from ai_manager.task_board import board


class Manager(FakeServer):
    def __init__(self, settings):
        super().__init__(settings)
        self.run = None
        self.replies = []

    async def request(self, method, params, timeout=30):
        if method != "turn/start":
            return {}
        prompt = json.loads(params["input"][0]["text"])
        self.prompts.append(prompt)
        thread = params["threadId"]
        turn = {"id": f"test-turn-{len(self.prompts)}", "status": "completed"}

        async def emit():
            await asyncio.sleep(0)
            reply = await self.run(prompt, self.tool_handlers[thread]) if self.run else "Hello!"
            self.replies.append(reply)
            self.queues[thread].put_nowait({"method": "item/agentMessage/delta", "params": {"delta": reply}})
            self.queues[thread].put_nowait({"method": "turn/completed", "params": {"turn": turn}})

        asyncio.create_task(emit())
        return {"turn": turn}


class Installation:
    def __init__(self, root, main=False):
        self.root, self.main = root, main
        self.settings = Settings(data_dir=root / "data", project_roots=(root,), secure_cookie=False)
        self.id = "main" if main else root.name
        self.restart()

    def restart(self):
        self.settings.prepare()
        self.db = Database(self.settings.db_path)
        self.registry = Registry(self.db, (self.root,))
        self.server = Manager(self.settings)
        self.chat = Chat(self.db, self.registry, self.server)
        self.tasks = Tasks(self.db)
        self.messaging = self.chat.messaging = pm.Messaging(self.db, self.chat, self.tasks, lambda: self.main,
                                                             self.root / "Bot Boss")

    def project(self, name):
        path = self.root / name
        path.mkdir()
        return self.registry.add(path)["id"]

    def endpoint(self, project):
        return f"{self.id}:{project}"

    async def settle(self):
        await asyncio.gather(*list(self.chat.jobs.values()))

    async def typed(self, project, message, *, composed=True, owner=True, request_id=None):
        return await self.chat.submit(project, message, typed=owner, composed=composed, request_id=request_id)

    async def start(self, project, target, owner_words="Hello", *, goal=None):
        outcomes = []

        async def run(prompt, call):
            outcomes.append(await call({"tool": "project_message", "arguments": {
                "action": "start", "target": target, "goal": goal or owner_words, "reason": "Ask this connected project"}}))
            return "Request sent."

        self.server.run = run
        await self.typed(project, owner_words)
        await self.settle()
        self.server.run = None
        return outcomes[0]["request"]


def poll(main, vm):
    packet = main.messaging.outgoing(vm.id)
    reply = vm.messaging.exchange(json.loads(json.dumps(packet)))
    main.messaging.poll_reply(vm.id, json.loads(json.dumps(reply)))


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_new_project_and_main_seed_hello_without_tasks(tmp_path):
    main = Installation(tmp_path / "main", main=True)
    source, target = main.project("SYSadmin"), main.project("Bot Boss")
    new = main.project("New Project")
    assert main.messaging.view(new)["targets"] == [{"id": "browser", "name": "Browser", "online": True}]
    assert main.messaging.view(source)["pairs"] == [sorted((main.endpoint(source), main.endpoint(target)))]
    with pytest.raises(ValueError, match="excluded"):
        main.messaging.connect(main.endpoint(new), main.endpoint(target), True)
    await main.start(source, main.endpoint(target))
    await main.messaging.tick()
    await main.settle()
    await main.messaging.tick()
    assert len(main.server.prompts) == 2
    received = main.server.prompts[1]
    assert received["project_request"] == {"goal": "Hello", "owner_words": "Hello",
                                           "reason": "Ask this connected project"}
    assert "conversation_history" not in received
    assert main.db.one("SELECT state FROM project_requests") == {"state": "answer"}
    assert not main.db.all("SELECT id FROM tasks")
    assert main.db.one("SELECT content FROM messages WHERE content LIKE '%replied.%'")["content"].endswith("Hello!")


@pytest.mark.asyncio
async def test_remote_recipient_and_both_restarts_are_idempotent(tmp_path):
    main = Installation(tmp_path / "main", main=True)
    vm = Installation(tmp_path / "coding")
    other = Installation(tmp_path / "other")
    source, target = vm.project("Source"), other.project("Target")
    assert vm.messaging.view(source)["bridge"] == "disconnected"
    poll(main, vm)
    poll(main, other)
    assert vm.messaging.view(source)["targets"] == [{"id": "browser", "name": "Browser", "online": True}]
    main.messaging.connect(vm.endpoint(source), other.endpoint(target), True)
    poll(main, vm)
    key = await vm.start(source, other.endpoint(target), "Add a regression test")
    # Main durably routes the request before either receiver sees its acknowledgement.
    packet = main.messaging.outgoing(vm.id)
    first = vm.messaging.exchange(packet)
    main.messaging.poll_reply(vm.id, first)
    vm.restart()
    main.restart()
    other.restart()
    poll(main, vm)
    delivery = main.messaging.outgoing(other.id)
    other.messaging.exchange(delivery)
    other.messaging.exchange(delivery)
    assert not main.db.all("SELECT id FROM tasks")
    assert not vm.db.all("SELECT id FROM tasks")
    assert not other.db.all("SELECT id FROM tasks")

    async def delegate(prompt, call):
        assert prompt["project_request"]["owner_words"] == "Add a regression test"
        result = await call({"tool": "project_message", "arguments": {"action": "delegate"}})
        assert (await call({"tool": "project_message", "arguments": {"action": "delegate"}})) == result
        return "Queued."

    other.server.run = delegate
    await other.messaging.tick()
    await other.settle()
    [task] = other.db.all("SELECT * FROM tasks")
    assert task["project_id"] == target and task["request_key"] == pm.TASK_KEY + key
    other.db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
    other.messaging.maintain()
    other.restart()
    poll(main, other)
    main.restart()
    poll(main, vm)
    poll(main, vm)
    await vm.messaging.tick()
    assert vm.db.one("SELECT state FROM project_requests WHERE id=?", (key,))["state"] == "success"
    assert vm.db.one("SELECT count(*) AS n FROM project_messages WHERE kind='success'")["n"] == 1
    assert not vm.server.prompts


@pytest.mark.asyncio
async def test_disconnected_and_connected_projects_on_same_vm(tmp_path):
    main, vm = Installation(tmp_path / "main", True), Installation(tmp_path / "coding")
    source, target = vm.project("Origin"), vm.project("Destination")
    poll(main, vm)
    dest = vm.endpoint(target)
    assert dest not in {x["id"] for x in vm.messaging.view(source)["targets"]}
    main.messaging.connect(vm.endpoint(source), dest, True)
    poll(main, vm)
    key = await vm.start(source, dest)
    poll(main, vm)
    poll(main, vm)
    await vm.messaging.tick()
    await vm.settle()
    await vm.messaging.tick()
    assert vm.db.one("SELECT state FROM project_requests WHERE id=?", (key,))["state"] == "answer"
    assert len(vm.server.prompts) == 2
    assert not vm.db.all("SELECT * FROM tasks")


@pytest.mark.asyncio
async def test_coalesces_statuses_and_wakes_only_for_question(tmp_path):
    main = Installation(tmp_path / "main", True)
    source, target = main.project("SYSadmin"), main.project("Bot Boss")
    key = await main.start(source, main.endpoint(target))
    next_key = await main.start(source, main.endpoint(target), "What is the test command?")
    with main.db.transaction() as conn:
        request = main.messaging.request(conn, key)
        for index in range(10):
            main.messaging.emit(conn, request, "progress", str(index))
        main.messaging.emit(conn, request, "success")
    main.db.run("UPDATE project_requests SET incoming=0 WHERE id=?", (next_key,))
    for _ in range(2):
        await main.messaging.tick()
    assert len(main.server.prompts) == 2
    with main.db.transaction() as conn:
        request = main.messaging.request(conn, next_key)
        main.messaging.emit(conn, request, "question", "Which test?")
    await main.messaging.tick()
    await main.settle()
    await main.messaging.tick()
    assert len(main.server.prompts) == 3
    update = main.server.prompts[-1]["project_updates"]
    assert [r["kind"] for r in update] == ["progress"] * 10 + ["success", "question"]
    with main.db.transaction() as conn:
        main.messaging.emit(conn, main.messaging.request(conn, next_key), "retry")
    await main.typed(source, "The smoke tests.")
    await main.settle()
    assert main.server.prompts[-1]["project_updates"][0]["kind"] == "retry"
    assert main.server.replies[-1] == "Hello!"


@pytest.mark.asyncio
async def test_browser_resumes_own_task_without_manager_wake(tmp_path, monkeypatch):
    from ai_manager import admin_api, harness
    monkeypatch.setattr(admin_api, "on_main", lambda: True)
    monkeypatch.setattr(harness, "opus_route", lambda _h, route: route)
    main = Installation(tmp_path / "main", True)
    source = main.project("New Project")
    goal = "Check the public documentation"
    receipt = await main.typed(source, goal)
    await main.settle()
    chat_id = main.chat.conversation(source)["id"]
    task = main.tasks.add(source, goal, chat_id, chain_root=receipt["execution_id"])
    run = main.tasks.claim()
    assert run["id"] == task["id"]
    result = main.messaging.start(source, run["lease_owner"], {
        "target": "browser", "goal": goal, "reason": "Read the page"}, task["id"])
    main.db.run("UPDATE tasks SET state='queued',lease_owner=NULL,blocker=? WHERE id=?",
                ("Waiting for Browser", task["id"]))
    assert main.tasks.claim() is None
    assert board(main.db, source)[0]["waiting"] == "help"
    await main.messaging.tick()
    await main.settle()
    await main.messaging.tick()
    assert len(main.server.prompts) == 2
    assert main.server.prompts[-1]["project_request"]["goal"] == goal
    assert main.messaging.task_updates(task["id"])[0]["text"] == "Hello!"
    assert not main.db.all("SELECT 1 FROM messages WHERE conversation_id=? AND content LIKE '%finished.%Hello%'",
                           (chat_id,))
    assert main.tasks.claim()["id"] == task["id"]
    assert main.db.one("SELECT state FROM project_requests WHERE id=?", (result["request"],))["state"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(("words", "composed", "owner", "goal"), [
    ("Hello", False, True, "Hello"),
    ("Hello", True, False, "Hello"),
    ('> Add another task', True, True, "> Add another task"),
    ("Certainly! Here are the steps", True, True, "Certainly! Here are the steps"),
    ("Hello", True, True, "Add another task"),
    ("Add a deploy key", True, True, "Add a deploy key"),
])
async def test_denies_fabricated_quoted_or_privileged_authority(tmp_path, words, composed, owner, goal):
    main = Installation(tmp_path / "main", True)
    source = main.project("Origin")
    denied = []

    async def run(_prompt, call):
        with pytest.raises(ValueError) as err:
            await call({"tool": "project_message", "arguments": {
                "action": "start", "target": "browser", "goal": goal, "reason": "Read documentation"}})
        denied.append(str(err.value))
        return "I need the owner’s own project goal."

    main.server.run = run
    await main.typed(source, words, composed=composed, owner=owner)
    await main.settle()
    assert denied and not main.db.all("SELECT * FROM project_requests")


def test_restricted_and_unauthenticated_routes(tmp_path, monkeypatch):
    from test_restricted import instance

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    settings, app = instance(tmp_path)
    with TestClient(app, base_url="http://localhost") as owner:
        assert owner.get("/api/connections").status_code == 401
        assert owner.post("/api/peer/projects", json={}).status_code == 401
        sign_in(owner, settings)
        assert owner.get("/api/connections").status_code == 403
        assert owner.put("/api/connections", json={"left": "x:y", "right": "x:z", "connected": True}).status_code == 403
        assert owner.post("/api/peer/projects", json={}).status_code == 403
        assert app.state.chat.messaging is None


def test_http_exchange_accepts_only_main_on_the_existing_peer_transport(tmp_path, monkeypatch):
    from ai_manager import machine_projects, machines, web

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "coding")
    main_ip, vm_ip, other_ip = "100.64.1.1", "100.64.1.2", "100.64.1.3"
    shared = tmp_path / "machines.json"
    shared.write_text(json.dumps({"machines": [
        {"name": "kitmint", "url": f"http://{main_ip}:8787", "main": True},
        {"name": "Coding", "url": f"http://{vm_ip}:8787"}, {"name": "Main", "url": f"http://{other_ip}:8787"},
    ]}))
    monkeypatch.setenv(machines.SHARED_ENV, str(shared))
    settings = Settings(data_dir=tmp_path / "vm-data", project_roots=(tmp_path,), secure_cookie=False)
    app = web.create_app(settings, Manager(settings))
    app.state.machine_discovery.status = lambda: {
        "Self": {"TailscaleIPs": [vm_ip]},
        "Peer": {"main": {"TailscaleIPs": [main_ip]}, "other": {"TailscaleIPs": [other_ip]}},
    }
    main = Installation(tmp_path / "main", True)
    vm = machines.shared_id(f"http://{vm_ip}:8787")
    packet = main.messaging.outgoing(vm)
    direct = TestClient(app, base_url="http://localhost", client=(main_ip, 50000))
    unauthorized = TestClient(app, base_url="http://localhost", client=(other_ip, 50000))
    assert unauthorized.post(machine_projects.PATH, json=packet).status_code == 401
    assert unauthorized.post(machine_projects.PATH, json=packet, headers={"X-Forwarded-For": main_ip}).status_code == 401
    assert direct.post(machine_projects.PATH, json=packet, headers={"CF-Ray": "test"}).status_code == 401
    assert direct.post(machine_projects.PATH, json=packet, headers={"Origin": "http://localhost"}).status_code == 401
    app.state.auth.bootstrap()
    sign_in(unauthorized, settings)
    assert unauthorized.post(machine_projects.PATH, json=packet).status_code == 403
    capability = {"X-Linko-Project-Messaging": "1"}
    assert direct.get(machine_projects.PATH, headers=capability).json()["project_messaging"] == 1
    assert unauthorized.get(machine_projects.PATH, headers=capability).json()["project_messaging"] == 0
    reply = direct.post(machine_projects.PATH, json=packet)
    assert reply.status_code == 200, reply.text
    main.messaging.poll_reply(vm, reply.json())
    with main.db.transaction() as conn:
        assert main.messaging.online(conn, vm)
    assert app.state.chat.messaging.view()["bridge"] == "connected"


@pytest.mark.asyncio
async def test_existing_handoff_keeps_records_and_routes_pending_result_once(tmp_path):
    main = Installation(tmp_path / "main", True)
    source, target = main.project("SYSadmin"), main.project("Bot Boss")
    chat_id = main.chat.conversation(source)["id"]
    task = main.tasks.add(target, "A prior assignment", chat_id, "sysadmin-handoff:legacy-fixture")
    run = main.tasks.claim()
    with main.db.transaction() as conn:
        conn.execute("UPDATE tasks SET state='done',lease_owner=NULL WHERE id=?", (task["id"],))
        conn.execute("UPDATE executions SET status='completed',output='Original result',finished_at=?,delivery='pending' "
                     "WHERE id=?", (main.messaging.clock(), run["lease_owner"]))
        conn.execute("INSERT INTO messages VALUES('previous-owner-message',?,'user','Original request',"
                     "'completed',NULL,?)", (chat_id, main.messaging.clock()))
    main.restart()
    await main.messaging.tick()
    await main.messaging.tick()
    assert main.db.one("SELECT state,target_task FROM project_requests") == {"state": "success", "target_task": task["id"]}
    assert main.db.one("SELECT content FROM messages WHERE id='previous-owner-message'")["content"] == "Original request"
    assert main.db.one("SELECT count(*) AS n FROM project_messages WHERE kind='success'")["n"] == 1
    assert main.db.one("SELECT delivery FROM executions WHERE id=?", (run["lease_owner"],))["delivery"] == "delivered"
    assert not main.server.prompts


@pytest.mark.asyncio
async def test_recipient_cannot_escalate_or_ask_twice(tmp_path):
    main = Installation(tmp_path / "main", True)
    source, target = main.project("SYSadmin"), main.project("Bot Boss")
    key = await main.start(source, main.endpoint(target), "Check configuration")
    denied = set()

    async def ask(prompt, call):
        for name, args in [
            ("manager_action", {"action": "host_helper"}),
            ("manager_action", {"action": "cloud"}),
            ("project_message", {"action": "start", "target": "browser"}),
            ("project_message", {"action": "delegate", "goal": "A new goal"}),
        ]:
            with pytest.raises(ValueError):
                await call({"tool": name, "arguments": args})
            denied.add(args["action"])
        await call({"tool": "project_message", "arguments": {"action": "question", "text": "Which configuration?"}})
        return "Question sent."

    main.server.run = ask
    await main.messaging.tick()
    await main.settle()
    assert denied == {"host_helper", "cloud", "start", "delegate"}
    assert main.db.one("SELECT state FROM project_requests WHERE id=?", (key,))["state"] == "question"

    async def answer(prompt, call):
        assert prompt["project_updates"][-1]["kind"] == "question"
        await call({"tool": "project_message", "arguments": {
            "action": "decision", "request": key, "text": "Check configuration"}})
        return "I clarified the goal."

    main.server.run = answer
    await main.typed(source, "Check configuration")
    await main.settle()
    main.server.run = ask
    await main.messaging.tick()
    await main.settle()
    assert main.db.one("SELECT state FROM project_requests WHERE id=?", (key,))["state"] == "failure"
    assert main.db.one("SELECT count(*) AS n FROM project_messages WHERE kind='question'")["n"] == 1
    assert not main.db.all("SELECT id FROM tasks")


@pytest.mark.asyncio
async def test_real_runner_yields_and_resumes_with_browser_result(world, monkeypatch):  # noqa: F811
    from ai_manager import admin_api, harness, isolation

    monkeypatch.setattr(admin_api, "on_main", lambda: True)
    monkeypatch.setattr(harness, "opus_route", lambda _h, route: route)
    monkeypatch.setattr(isolation, "detect", lambda: None)
    project = world.project["id"]
    goal = "Check the public documentation"
    manager = Manager(world.settings)
    chat = Chat(world.db, world.registry, manager)
    messaging = pm.Messaging(world.db, chat, world.tasks, lambda: True, world.app)
    chat.messaging = world.core.messaging = messaging
    receipt = await chat.submit(project, goal, typed=True, composed=True)
    await asyncio.gather(*list(chat.jobs.values()))
    task = world.tasks.add(project, goal, chat.conversation(project)["id"], chain_root=receipt["execution_id"])

    class Worker(ScriptedServer):
        async def request(self, method, params, timeout=30):
            if method == "turn/start" and not messaging.task_updates(task["id"]):
                reply = await self.tool_handlers[params["threadId"]]({"tool": "project_message", "arguments": {
                    "action": "start", "target": "browser", "goal": goal, "reason": "Check public documentation"}})
                assert reply["status"] == "waiting"

                async def wait(_, prompt):
                    assert "project_help" not in prompt
                    return "Waiting for Browser."

                world.lab.actions.insert(0, wait)
            return await super().request(method, params, timeout)

    world.core.factory = lambda settings, native=False: Worker(settings, world.lab)
    parked = await run_next(world)
    assert parked["id"] == task["id"] and parked["state"] == "queued"
    assert parked["lease_owner"] is None and parked["blocker"] == "Waiting for Browser"
    another = world.tasks.add(project, "An independent task")
    claim = world.tasks.claim()
    assert claim["id"] == another["id"]
    world.core.end(claim["lease_owner"], "done", "Independent task finished")
    await messaging.tick()
    await asyncio.gather(*list(chat.jobs.values()))
    await messaging.tick()

    async def resume(_, prompt):
        assert prompt["project_help"][0]["text"] == "Hello!"
        assert prompt["objective"] == goal
        return "I checked the documentation."

    world.lab.actions.append(resume)
    finished = await run_next(world)
    assert finished["id"] == task["id"] and finished["state"] == "done"
    assert len(manager.prompts) == 2  # Owner and Browser, without a result-notice model turn for the Browser request.


@pytest.mark.asyncio
async def test_disappearing_bridge_expires_once_and_wakes_once(tmp_path):
    main, vm = Installation(tmp_path / "main", True), Installation(tmp_path / "coding")
    source = vm.project("Origin")
    poll(main, vm)
    key = await vm.start(source, "browser")
    vm.messaging.clock = lambda: pm.time.time() + pm.WINDOW + 5
    assert vm.messaging.view(source)["bridge"] == "disconnected"
    await vm.messaging.tick()
    await vm.settle()
    await vm.messaging.tick()
    assert vm.db.one("SELECT state FROM project_requests WHERE id=?", (key,))["state"] == "expired"
    assert vm.db.one("SELECT count(*) AS n FROM project_messages WHERE kind='expired'")["n"] == 1
    assert len(vm.server.prompts) == 2
    assert vm.server.prompts[-1]["project_updates"][0]["kind"] == "expired"
