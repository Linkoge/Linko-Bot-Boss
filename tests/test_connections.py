"""The Connections list on Main: what the owner's page may save, and who may not. Disposable data and fake machines."""
import json

import pytest
from fastapi.testclient import TestClient
from test_project_messaging import Installation, Manager, poll
from test_restricted import sign_in

from ai_manager import browser_driver, deploy_health, machines, project_messaging as pm, web
from ai_manager.config import Settings


def add_peers(main, peers):
    """`peers`: {machine ID: {project ID: name}}, as if Main's bridge had just polled them."""
    with main.db.transaction() as conn:
        pm.save(conn, "project_bridge_peers", {ident: {"at": main.clock(), "projects": {f"{ident}:{key}": name
                                                                                       for key, name in projects.items()}}
                                               for ident, projects in peers.items()})


@pytest.fixture
def main(tmp_path):
    main = Installation(tmp_path / "main", main=True)
    main.sysadmin, main.boss = (main.endpoint(main.project(name)) for name in ("SYSadmin", "Bot Boss"))
    main.builtin = sorted((main.sysadmin, main.boss))
    main.clock = main.messaging.clock
    add_peers(main, {"coding": {"a": "A", "b": "B"}, "office": {"c": "C"}, "gone": {"d": "D"}})
    main.messaging.listed = lambda: [{"id": i, "name": i.title()} for i in ("coding", "office", "locked")]
    return main


def pairs(messaging):
    return messaging.view()["pairs"]


@pytest.mark.smoke
def test_three_projects_make_exactly_three_pairs_without_duplicates(main):
    messaging = main.messaging
    messaging.connect("coding:b", "coding:a", True)
    messaging.connect_all(["office:c", "coding:a", "coding:b", "coding:a"])
    wanted = [["coding:a", "coding:b"], ["coding:a", "office:c"], ["coding:b", "office:c"]]
    assert pairs(messaging) == [*wanted, main.builtin]
    messaging.connect_all(["coding:b", "office:c"])
    messaging.connect("office:c", "coding:b", True)
    assert pairs(messaging) == [*wanted, main.builtin]


@pytest.mark.parametrize("extra", ["boss", "gone:d", "locked:x", "coding:unknown", "browser", "../x", 7, None])
def test_a_refused_project_saves_nothing(main, extra):
    projects = ["coding:a", "office:c", main.boss if extra == "boss" else extra]
    with pytest.raises(ValueError):
        main.messaging.connect_all(projects)
    with pytest.raises(ValueError):
        main.messaging.connect("coding:a", projects[-1], True)
    assert pairs(main.messaging) == [main.builtin]


@pytest.mark.parametrize("projects", [None, "coding:a", [], ["coding:a"], ["coding:a", "coding:a"]])
def test_one_project_is_not_a_connection(main, projects):
    with pytest.raises(ValueError):
        main.messaging.connect_all(projects)


def test_the_list_never_outgrows_what_machines_accept(main, monkeypatch):
    monkeypatch.setattr(pm, "MAX_PAIRS", 3)
    with pytest.raises(ValueError, match="Too many"):
        main.messaging.connect_all(["coding:a", "coding:b", "office:c"])
    assert pairs(main.messaging) == [main.builtin]


def test_view_marks_machines_and_the_builtin_pair(main):
    messaging = main.messaging
    view = messaging.view()
    assert view["machines"] == [{"id": "coding", "name": "Coding", "online": True, "state": "online"},
                                {"id": "office", "name": "Office", "online": True, "state": "online"},
                                {"id": "locked", "name": "Locked", "online": False, "state": None}]
    assert {p["id"] for p in view["projects"] if p["selectable"]} == {"coding:a", "coding:b", "office:c"}
    messaging.connect(*main.builtin, False)
    view = messaging.view()
    assert (view["pairs"], view["builtin"]) == ([], main.builtin)
    messaging.connect(*main.builtin, True)
    assert pairs(messaging) == [main.builtin]


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_delete_blocks_a_request_even_before_the_machine_hears_of_it(tmp_path):
    main, vm = Installation(tmp_path / "main", main=True), Installation(tmp_path / "coding")
    source, target = vm.endpoint(first := vm.project("Source")), vm.endpoint(vm.project("Target"))
    poll(main, vm)
    main.messaging.connect_all([source, target])
    poll(main, vm)
    main.messaging.connect(target, source, False)
    await vm.start(first, target)  # its own copy of the list is one poll old
    poll(main, vm)
    poll(main, vm)
    assert vm.db.one("SELECT state,incoming FROM project_requests") == {"state": "failure", "incoming": 0}
    with vm.db.transaction() as conn:
        assert not vm.messaging.allowed(conn, source, target)


def app_on(tmp_path, monkeypatch, role):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", role)
    shared = tmp_path / "machines.json"
    shared.write_text(json.dumps({"machines": [{"name": "kitmint", "url": "http://mainbox:8787", "main": True},
                                               {"name": "Coding", "url": "http://codebox:8787"}]}))
    monkeypatch.setenv(machines.SHARED_ENV, str(shared))
    checkout = tmp_path / "Bot Boss"
    checkout.mkdir()
    original = web.SelfUpdate
    monkeypatch.setattr(web, "SelfUpdate", lambda *args: original(*args, root=checkout))
    settings = Settings(data_dir=tmp_path / "data", project_roots=(tmp_path,), secure_cookie=False)
    app = web.create_app(settings, Manager(settings))
    app.state.machine_discovery.status = lambda: {"Self": {"HostName": "mainbox"}, "Peer": {}}
    app.state.boss = app.state.registry.add(checkout)["id"]
    app.state.auth.bootstrap()
    return settings, app


def test_only_the_owners_page_on_main_changes_the_list(tmp_path, monkeypatch):
    settings, app = app_on(tmp_path, monkeypatch, "main")
    coding = machines.shared_id("http://codebox:8787")
    messaging = app.state.chat.messaging
    with app.state.db.transaction() as conn:
        pm.save(conn, "project_bridge_peers", {coding: {"at": messaging.clock(), "projects": {
            f"{coding}:a": "A", f"{coding}:b": "B"}}})
    body = {"projects": [f"{coding}:a", f"{coding}:b"]}
    owner = TestClient(app, base_url="http://localhost")

    def refused(expected, **kwargs):
        response = owner.put("/api/connections", json=body, **kwargs)
        assert response.status_code == expected, response.text
        assert not app.state.db.all("SELECT * FROM project_connections")

    refused(401)
    sign_in(owner, settings)
    refused(403, headers={"X-CSRF-Token": "wrong"})
    refused(403, headers={"Origin": "http://other.example"})
    refused(403, headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"})
    token = deploy_health.open_session(app.state.db)
    csrf = app.state.auth.session(token)["csrf"]
    health = TestClient(app, base_url="http://localhost", cookies={"ai_manager_session": token})
    assert health.put("/api/connections", json=body, headers={"X-CSRF-Token": csrf}).status_code == 403
    assert health.get("/api/connections").status_code == 403
    for wrong in ({"projects": [f"{coding}:a", "main:" + app.state.boss]}, {**body, "connected": True}, {}):
        assert owner.put("/api/connections", json=wrong).status_code == 409
    assert not app.state.db.all("SELECT * FROM project_connections")

    saved = owner.put("/api/connections", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["pairs"] == [body["projects"]]
    assert saved.json()["machines"] == [{"id": coding, "name": "Coding", "online": True, "state": "online"}]
    assert saved.json()["stages"] == ["chat"]

    # A stage: for new pairs only, changed for one pair, and never an unknown one or one of a Main project.
    left, right = body["projects"]
    assert owner.put("/api/connections", json={**body, "stage": "everything"}).json()["stages"] == ["chat"]
    change = lambda stage, **ends: owner.put("/api/connections", json={"left": left, "right": right, **ends, "stage": stage})
    assert change("wiki").json()["stages"] == ["wiki"]
    for wrong in (change("all"), change(2), change("wiki", right=f"{coding}:c"), change("wiki", right="browser"),
                  owner.put("/api/connections", json={**body, "stage": None})):
        assert wrong.status_code == 409
    assert owner.get("/api/connections").json()["stages"] == ["wiki"]
    assert owner.put("/api/connections", json={"left": left, "right": right, "stage": "everything"},
                     headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"}).status_code == 403


def test_a_vm_and_its_agents_cannot_change_the_list(tmp_path, monkeypatch):
    settings, app = app_on(tmp_path, monkeypatch, "coding")
    owner = TestClient(app, base_url="http://localhost")
    sign_in(owner, settings)
    assert owner.get("/api/machines").json()["main"] is False
    for body in ({"projects": ["x:a", "x:b"]}, {"left": "x:a", "right": "x:b", "connected": True},
                 {"left": "x:a", "right": "x:b", "connected": False}, {"left": "x:a", "right": "x:b", "stage": "wiki"},
                 {"projects": ["x:a", "x:b"], "stage": "everything"}):
        response = owner.put("/api/connections", json=body)
        assert response.status_code == 409 and "on Main" in response.text
    # No tool of a manager or worker names an action that changes the list, and a poll answer cannot carry one.
    actions = {a for tool in (pm.PROJECT_TOOL, pm.WORKER_TOOL) for a in tool["inputSchema"]["properties"]["action"]["enum"]}
    assert actions == {"list", "send", "start", "answer", "question", "failure", "delegate", "decision"}
    main = Installation(tmp_path / "main", main=True)
    main.messaging.poll_reply("coding", {"version": 1, "projects": {"coding:a": "A", "coding:b": "B"}, "events": [], "ack": [],
                                         "pairs": [["coding:a", "coding:b"]]})
    assert pairs(main.messaging) == []
