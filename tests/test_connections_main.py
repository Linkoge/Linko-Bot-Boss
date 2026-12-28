"""Other machines recognise Main by its mark in the shared list. Two real apps, Main saved as "kitmint" and one peer,
exchange over the real transport with only the network replaced."""
import asyncio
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


@pytest.mark.parametrize("answer,state", [
    (urllib.error.URLError("no route"), "offline"), (TimeoutError(), "offline"), (502, "offline"), (404, "update"),
    (403, "refused"), (500, "unavailable"), (b"<html>", "unavailable"), (b'{"hello": 1}', "unavailable"),
    (b'{"projects": []}', "update"),  # an older version does not say whether it accepts the caller
    (b'{"projects": [], "project_messaging": 0}', "refused"),
])
@pytest.mark.asyncio
async def test_connections_say_only_what_the_last_poll_proved(world, monkeypatch, answer, state):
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
    now = messaging.clock()
    messaging.clock = lambda: now + 60
    assert shown() == [(False, None)]  # too long ago to still claim it
