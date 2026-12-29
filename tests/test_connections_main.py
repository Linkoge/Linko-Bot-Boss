"""Other machines recognise Main by its mark in the shared list. Two real apps, Main saved as "kitmint" and one peer,
exchange over the real transport with only the network replaced."""
import asyncio
import base64
import io
import json
import urllib.error
import urllib.request

import pytest
from fastapi.testclient import TestClient
from test_project_messaging import Manager
from test_restricted import sign_in

from ai_manager import machine_projects as mp
from ai_manager import machines, web
from ai_manager.config import Settings

MAIN_IP, PEER_IP = "100.64.1.1", "100.64.1.2"
MAIN, PEER = "https://kitmint.tail1.ts.net:8787", "https://codebox.tail1.ts.net:31847"
NODES = {ip: {"HostName": name, "DNSName": f"{name}.tail1.ts.net.", "TailscaleIPs": [ip]}
         for name, ip in (("kitmint", MAIN_IP), ("codebox", PEER_IP))}
KITMINT, CODING = {"name": "kitmint", "url": MAIN}, {"name": "coding", "url": PEER}


class Wire:
    """Stands in for urllib's opener: delivers Main's requests to the peer app from Main's Tailscale address."""
    def __init__(self, app):
        self.client = TestClient(app, base_url=PEER, client=(MAIN_IP, 50000), follow_redirects=False)

    def open(self, request, timeout):
        assert request.full_url.startswith(PEER)
        answer = self.client.request(request.get_method(), request.full_url, content=request.data, headers=dict(request.header_items()))
        if answer.status_code >= 300:
            raise urllib.error.HTTPError(request.full_url, answer.status_code, "", None, io.BytesIO(answer.content))
        return io.BufferedReader(io.BytesIO(answer.content))


@pytest.fixture
def world(tmp_path, monkeypatch):
    shared = tmp_path / "machines.json"
    monkeypatch.setenv(machines.SHARED_ENV, str(shared))
    save = lambda *entries: shared.write_text(json.dumps({"machines": entries}))
    save({**KITMINT, "main": True}, CODING)
    original = web.SelfUpdate

    def app(ip, main):
        root = tmp_path / ip
        checkout = root / "Bot Boss"
        checkout.mkdir(parents=True)

        def updater(*args):  # both apps live in one process, so the role is not read from the environment
            made = original(*args, root=checkout)
            made.main = lambda: main
            return made
        monkeypatch.setattr(web, "SelfUpdate", updater)
        settings = Settings(data_dir=root / "data", project_roots=(root,), secure_cookie=False,
                            allowed_hosts=("localhost", machines.host_of(PEER)))
        made = web.create_app(settings, Manager(settings))
        made.state.machine_discovery.status = lambda: {
            "Self": NODES[ip], "Peer": {k: v for k, v in NODES.items() if k != ip}, "MagicDNSSuffix": "tail1.ts.net"}
        return settings, made
    main, peer = app(MAIN_IP, True), app(PEER_IP, False)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: Wire(peer[1]))
    return main, peer, save


async def poll(main):
    bridge = main.state.chat.messaging.bridge
    await bridge.scan_peers()
    await asyncio.gather(*bridge.jobs.values())


@pytest.mark.asyncio
async def test_two_projects_on_one_peer_connect_and_pass_a_request(world):
    (settings, main), (_, peer), _ = world
    root = peer.state.registry.roots[0]
    for name in ("Source", "Target"):
        (root / name).mkdir()
    source, target = (peer.state.registry.add(root / name)["id"] for name in ("Source", "Target"))
    main.state.auth.bootstrap()
    owner = TestClient(main, base_url="http://localhost")
    sign_in(owner, settings)
    await poll(main)
    coding = machines.shared_id(PEER)
    view = owner.get("/api/connections").json()
    assert view["machines"] == [{"id": coding, "name": "coding", "online": True, "state": "online"}]
    ends = sorted(f"{coding}:{p}" for p in (source, target))
    assert sorted(p["id"] for p in view["projects"] if p["selectable"]) == ends
    saved = owner.put("/api/connections", json={"projects": ends})
    assert saved.status_code == 200 and saved.json()["pairs"] == [ends]
    await poll(main)
    chat, server = peer.state.chat, peer.state.chat.server
    assert chat.messaging.view(source)["pairs"] == [ends]

    async def ask(prompt, call):
        await call({"tool": "project_message", "arguments": {
            "action": "start", "target": f"{coding}:{target}", "goal": "Hello", "reason": "Ask this connected project"}})
        return "Request sent."
    server.run = ask
    await chat.submit(source, "Hello", typed=True, composed=True)
    await asyncio.gather(*chat.jobs.values())
    server.run = None
    await poll(main)  # Main takes the request
    await poll(main)  # and hands it to the same machine
    await chat.messaging.tick()
    await asyncio.gather(*chat.jobs.values())
    await chat.messaging.tick()
    assert server.prompts[-1]["project_request"]["goal"] == "Hello"
    assert chat.db.one("SELECT state FROM project_requests") == {"state": "answer"}


@pytest.mark.parametrize("entries,accepted", [
    ([{**KITMINT, "main": True}, CODING], True),
    ([KITMINT, CODING], False),  # no mark
    ([{**KITMINT, "name": "Main"}, CODING], False),  # only the name
    ([{**KITMINT, "main": True}, {**CODING, "main": True}], False),  # two marks
    ([{**KITMINT, "name": "Main"}, {"name": "x", "url": "https://other.tail1.ts.net:8787", "main": True}, CODING], False),
])
def test_only_the_one_marked_entry_is_main(world, entries, accepted):
    (_, main), (_, peer), save = world
    save(*entries)
    # What the peer itself has saved never selects Main.
    peer.state.db.set_setting(machines.KEY, [{"id": "aaaaaaaaaaaa", "name": "Main", "url": MAIN, "main": True}])
    packet = main.state.chat.messaging.outgoing(machines.shared_id(PEER))
    state, reply = mp.exchange(PEER, packet)
    assert (state, bool(reply)) == (("online", True) if accepted else ("refused", False))
    direct = Wire(peer).client.post(mp.PATH, json=packet, headers={"X-Linko-Project-Messaging": "1", "Tailscale-User-Login": "main"})
    assert direct.status_code == (200 if accepted else 401)


@pytest.mark.parametrize("answer,state,menu_state", [
    (urllib.error.URLError("no route"), "offline", "unknown"), (TimeoutError(), "offline", "unknown"),
    (502, "offline", "offline"), (404, "update", "update"),
    (403, "refused", "unavailable"), (500, "unavailable", "unavailable"),
    (b"<html>", "unavailable", "unavailable"), (b'{"hello": 1}', "unavailable", "unavailable"),
    (b'{"projects": []}', "update", "online"),  # an older version does not say whether it accepts the caller
    (b'{"projects": [], "project_messaging": 0}', "refused", "online"),
])
@pytest.mark.asyncio
async def test_connections_say_only_what_the_last_poll_proved(world, monkeypatch, answer, state, menu_state):
    (_, main), _, _ = world

    class Answer:
        def open(self, request, timeout):
            if isinstance(answer, int):
                raise urllib.error.HTTPError(request.full_url, answer, "", None, io.BytesIO(b""))
            if isinstance(answer, Exception):
                raise answer
            return io.BufferedReader(io.BytesIO(answer))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: Answer())
    messaging = main.state.chat.messaging
    shown = lambda: [(m["online"], m["state"]) for m in messaging.view()["machines"]]
    assert shown() == [(False, None)]  # not asked yet
    await poll(main)
    assert shown() == [(False, state)]
    directory = main.state.machine_directory
    assert next(row for row in directory.snapshot() if row["url"] == PEER)["state"] == menu_state
    now = messaging.clock()
    messaging.clock = lambda: now + 60
    assert shown() == [(False, None)]  # too long ago to still claim it


@pytest.mark.asyncio
async def test_isolated_menu_uses_main_polls_and_keeps_projects_when_stale(world, monkeypatch):
    (_, main), (settings, peer), save = world
    legacy = "https://legacy.tail1.ts.net:8787"
    save({**KITMINT, "main": True}, CODING, {"name": "Legacy", "url": legacy})
    calls = []
    wire = Wire(peer)

    def open_request(request, timeout):
        calls.append((request.get_method(), request.full_url))
        if request.full_url == legacy + mp.PATH:
            assert request.get_method() == "GET"
            return io.BufferedReader(io.BytesIO(b'{"projects":[{"id":"legacy","name":"Legacy project","order":0}]}'))
        return wire.open(request, timeout)

    wire_for_main = type("Network", (), {"open": staticmethod(open_request)})()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: wire_for_main)
    root = main.state.registry.roots[0]

    def add(name):
        (root / name).mkdir()
        return main.state.registry.add(root / name)["id"]

    rename, hide, remove = [add(name) for name in ("Rename", "Hide", "Remove")]
    peer.state.auth.bootstrap()
    owner = TestClient(peer, base_url=PEER)
    sign_in(owner, settings)
    directory = peer.state.machine_directory
    directory.clock = lambda: 100

    def menu():
        before = calls[:]
        rows = owner.get("/api/machines/projects").json()["machines"]
        assert calls == before
        assert not any(row["checking"] for row in rows)
        assert [row["url"] for row in rows] == [MAIN, PEER, legacy]
        return rows

    assert [row["state"] for row in menu()] == ["unknown", "here", "unknown"]
    await poll(main)
    await poll(main)  # the legacy handshake has been collected by the next directory snapshot
    rows = menu()
    assert [row["state"] for row in rows] == ["online", "here", "online"]
    assert [p["name"] for p in rows[0]["projects"]] == ["Rename", "Hide", "Remove"]
    assert rows[2]["projects"] == [{"id": "legacy", "name": "Legacy project", "order": 0}]
    assert main.state.chat.messaging.bridge.state(machines.shared_id(legacy)) == "update"

    main.state.registry.update(rename, main.state.registry.get(rename)["revision"], {"display_name": "<Renamed>"})
    main.state.registry.set_visibility(hide, False)
    main.state.db.run("UPDATE projects SET status='removed' WHERE id=?", (remove,))
    new = add("New")
    await poll(main)
    fresh = menu()[0]
    assert [(p["id"], p["name"]) for p in fresh["projects"]] == [(rename, "<Renamed>"), (new, "New")]
    directory.clock = lambda: 191
    assert menu()[0] == {**fresh, "state": "unknown"}
    assert mp.Directory(peer.state.db, directory.listed).view(directory.listed())[0]["projects"] == fresh["projects"]


def test_directory_validation_and_main_authentication(world):
    (_, main), (_, peer), _ = world
    packet = main.state.chat.messaging.outgoing(machines.shared_id(PEER))
    client = Wire(peer).client
    directory = peer.state.machine_directory
    row = {"url": MAIN, "state": "online", "checked_at": 1,
           "projects": [{"id": "one", "name": "<b>\nOne", "order": 0}]}
    changed = {**row, "url": MAIN + "/different"}
    extra = {**row, "url": "https://unlisted.tail1.ts.net"}
    payload = {**packet, mp.DIRECTORY: [row, changed, extra]}
    assert client.post(mp.PATH, json=payload).status_code == 200
    saved = peer.state.db.setting(mp.KEY)
    assert saved == {MAIN: [{"id": "one", "name": "<b> One", "order": 0}]}
    for bad in (None, [row, row], [dict(row, state="checking")], [dict(row, checked_at=True)],
                [dict(row, projects=[{"id": "../no", "name": "Bad", "order": 0}])],
                [dict(row, projects=[dict(row["projects"][0], name="a" * mp.DIRECTORY_BYTES)])],
                [row] * (2 * machines.MAX_MACHINES + 1)):
        assert client.post(mp.PATH, json={**packet, mp.DIRECTORY: bad}).status_code == 400
        assert peer.state.db.setting(mp.KEY) == saved
        assert directory.view(directory.listed())[0]["state"] == "online"
    other = TestClient(peer, base_url=PEER, client=(PEER_IP, 50000))
    assert other.post(mp.PATH, json={**packet, mp.DIRECTORY: []}).status_code == 401
    assert peer.state.db.setting(mp.KEY) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("old_side", ["main", "vm"])
async def test_directory_mixed_versions_preserve_message_exchange(world, monkeypatch, old_side):
    (_, main), (_, peer), _ = world
    wire = Wire(peer)
    if old_side == "main":
        main.state.chat.messaging.bridge.transport = mp.exchange
    else:
        class OldVM(Wire):
            def open(self, request, timeout):
                if request.data:
                    assert mp.DIRECTORY not in json.loads(request.data)
                    return super().open(request, timeout)
                with super().open(request, timeout) as body:
                    hello = json.load(body)
                del hello[mp.DIRECTORY]
                return io.BufferedReader(io.BytesIO(json.dumps(hello).encode()))

        wire = OldVM(peer)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: wire)
    await poll(main)
    ident = machines.shared_id(PEER)
    assert main.state.db.setting("project_bridge_peers")[ident]["messages"]
    assert peer.state.db.setting("project_bridge_identity") == ident
    directory = peer.state.machine_directory
    assert directory.view(directory.listed())[0]["state"] == "unknown"


@pytest.mark.asyncio
async def test_a_read_is_carried_over_http_and_only_for_main(world):
    """The isolated peer opens no connection: Main asks it, on the same authenticated address as the messages."""
    (_, main), (_, peer), _ = world
    root = peer.state.registry.roots[0]
    for name in ("Social", "Website"):
        (root / name).mkdir()
    banner = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 20000  # larger than a whole message batch
    (root / "Social" / "banner.png").write_bytes(banner)
    social, website = (peer.state.registry.add(root / name)["id"] for name in ("Social", "Website"))
    await poll(main)
    coding, messaging = machines.shared_id(PEER), main.state.chat.messaging
    ends = [f"{coding}:{p}" for p in (website, social)]
    messaging.connect_all(ends, "everything")
    await poll(main)
    op = {"action": "copy", "path": "banner.png"}
    read = lambda op: messaging.reads.fetch(coding, {"id": "r", "source": ends[0], "target": ends[1], "op": op},
                                            messaging.bridge.urls, messaging.bridge.carry)
    assert base64.b64decode(read(op)["result"]["data"]) == banner
    assert "data" not in str(read({"action": "read", "path": "../data/manager.sqlite3"}))
    assert mp.carry("https://example.com", {}) == ("unavailable", None)

    packet = {"version": 1, "machine": coding, "read": {"source": ends[0], "target": ends[1], "op": op}}
    headers = {mp.READ_HEADER: "1"}
    assert Wire(peer).client.post(mp.PATH, json=packet, headers=headers).status_code == 200
    assert TestClient(peer, base_url=PEER, client=(PEER_IP, 50000)).post(mp.PATH, json=packet, headers=headers).status_code == 401
    assert TestClient(main, base_url="http://localhost", client=(PEER_IP, 50000)).post(
        mp.PATH, json=packet, headers=headers).status_code == 401  # no new way into Main
    for wrong in ({"version": 1}, {**packet, "machine": "other"}, {"version": 1, "machine": coding}):
        assert Wire(peer).client.post(mp.PATH, json=wrong, headers=headers).status_code == 400
    assert Wire(peer).client.post(mp.PATH, content=b"x" * (mp.READ_BYTES + 1), headers=headers).status_code == 413
