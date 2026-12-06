"""Real-screen screenshots taken by the app for a running worker (ai_manager/real_capture.py): a per-execution credential
in the worktree, VM-only (any non-Main machine role, no Autopilot locks needed), capped, revoked at the end.
Never touches a real display: the grabber is replaced by a fake that writes a tiny PNG."""
import asyncio
import importlib.util
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_core import run_next, world  # noqa: F401  (world is a fixture)
from test_model_settings import CatalogServer
from test_restricted import sign_in

from ai_manager import deploy_health, real_capture
from ai_manager.config import Settings
from ai_manager.web import create_app

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("visual_tool_rc", ROOT / "harnesses" / "visual" / "tools" / "visual.py")
visual = importlib.util.module_from_spec(spec)
spec.loader.exec_module(visual)

PNG = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + (1920).to_bytes(4, "big") + (100).to_bytes(4, "big")


class Fake:
    """Stands in for the screenshot tool: records the command and environment, writes a PNG where asked."""

    def __init__(self, data=PNG, error=None):
        self.calls, self.data, self.error = [], data, error

    def __call__(self, cmd, env):
        self.calls.append((cmd, env))
        if self.error:
            raise visual.Stop(self.error)
        Path(cmd[-1]).write_bytes(self.data)
        return ""


@pytest.fixture
def vm(world, monkeypatch):  # noqa: F811
    """A VM: role set, no Autopilot locks, the screenshot tool faked, the owner's session variables absent."""
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    for name in ("DISPLAY", "XAUTHORITY", "AI_MANAGER_AUTOPILOT"):
        monkeypatch.delenv(name, raising=False)
    fake = Fake()
    monkeypatch.setattr(visual, "run", fake)
    captures = world.core.captures
    captures.visual = visual
    captures.which = lambda name: "/usr/bin/maim" if name == "maim" else None
    world.fake = fake
    return world


def args(**extra):
    return SimpleNamespace(out=extra.pop("out", "x.png"), display=None, window=extra.pop("window", None),
                           id=extra.pop("id", None), strip=extra.pop("strip", "0,980,1920,100"), dry_run=False)


def credential(root):
    return json.loads((Path(root) / ".linko-work" / "capture.json").read_text())


def bridge(loop, captures):
    """A urlopen that answers a worker's request from the app's own handler (no socket): what the loopback HTTP does."""
    def opener(request, timeout=0):
        token = request.get_header("Authorization").removeprefix("Bearer ")
        status, result = asyncio.run_coroutine_threadsafe(captures.handle(token, json.loads(request.data)), loop).result()
        if isinstance(result, bytes):
            return Body(result)
        raise urllib.error.HTTPError(request.full_url, status, "x", {}, Body(json.dumps({"detail": result}).encode()))
    return opener


class Body:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass


@pytest.mark.asyncio
async def test_worker_with_no_locks_and_empty_env_gets_the_real_screen_through_the_app(vm, tmp_path, monkeypatch):
    seen = {}

    async def action(root, prompt):
        seen["cred"] = credential(root)
        assert (Path(root) / ".linko-work" / ".gitignore").read_text().strip().endswith("*")
        loop = asyncio.get_running_loop()
        # the worker side: linko-worker has no role, no locks, no DISPLAY: vm_machine() is False, the app is asked
        assert visual.vm_machine({}) is False
        out = tmp_path / "shot.png"
        await asyncio.to_thread(visual.app_capture, args(out=str(out)), seen["cred"], bridge(loop, vm.core.captures))
        seen["png"] = out.read_bytes()
        seen["status"] = await vm.core.captures.handle(seen["cred"]["token"], {"window": "Terminal"})
        return "Took shots."

    vm.tasks.add(vm.project["id"], "look at the desktop", harness="visual")
    vm.lab.actions = [action]
    done = await run_next(vm)
    assert seen["png"] == PNG
    assert seen["cred"]["url"] == f"http://127.0.0.1:{vm.settings.port}/api/real-capture" and len(seen["cred"]["token"]) > 30
    cmd, env = vm.fake.calls[0]
    assert cmd[0] == "maim" and "1920x100+0+980" in cmd[2]
    assert env["DISPLAY"] == ":0"  # the app's choice; the worker never gave or saw one
    # the window-name request found no finder (fake `which`): a plain app-side failure, not a crash
    assert seen["status"][0] == 502 and "STOP: capture failed:" in seen["status"][1]
    events = [json.loads(e["payload"]) for e in vm.db.all("SELECT payload FROM events WHERE kind='worker.real_capture' ORDER BY seq")]
    assert events[0]["target"] == "strip 0,980,1920,100" and events[0]["area"] == "1920x100+0+980" and events[0]["bytes"] == len(PNG)
    assert "error" in events[1] and "png" not in json.dumps(events).lower()
    assert done["state"] in ("done", "failed")
    # revoked at the end of the run: the token no longer works and the file is gone
    assert (await vm.core.captures.handle(seen["cred"]["token"], {}))[0] == 403
    assert not (Path(done["workspace"]) / ".linko-work" / "capture.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, "main", "MAIN"])
async def test_main_and_unset_role_get_no_credential_and_are_refused(world, monkeypatch, role):
    monkeypatch.delenv("AI_MANAGER_MACHINE_ROLE", raising=False)
    if role:
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", role)
    seen = {}

    async def action(root, prompt):
        seen["file"] = (Path(root) / ".linko-work" / "capture.json").exists()
        return "ok"

    world.tasks.add(world.project["id"], "x", harness="visual")
    world.lab.actions = [action]
    await run_next(world)
    assert seen["file"] is False
    status, text = await world.core.captures.handle("anything", {})
    assert status == 403 and text.startswith("STOP: the real screen is only for a VM") and "private display" in text
    assert world.core.captures.issue({"id": "t", "project_id": "p"}, "e", world.app) is False
    assert not (world.app / ".linko-work").exists()


@pytest.mark.asyncio
async def test_restricted_instance_is_refused_even_on_a_vm_role(world, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    world.settings.restricted = True
    assert world.core.captures.issue({"id": "t", "project_id": "p"}, "e", world.app) is False
    status, text = await world.core.captures.handle("x", {})
    assert status == 403 and "restricted" in text


@pytest.mark.asyncio
async def test_foreign_and_empty_tokens_are_refused_and_requests_are_validated(vm):
    captures = vm.core.captures
    assert vm.core.captures.issue({"id": "t", "project_id": vm.project["id"]}, "e1", vm.app)
    token = credential(vm.app)["token"]
    for bad in ("", "nope", token[:-1] + "x"):
        assert (await captures.handle(bad, {}))[0] == 403
    for body in ({"window": "-display"}, {"id": "rm -rf"}, {"strip": "1,2"}, {"window": 5}, ["x"]):
        status, text = await captures.handle(token, body)
        assert status == 422 and text.startswith("STOP: bad capture request"), body
    assert vm.fake.calls == []
    assert (await captures.handle(token, {"strip": "0,0,10,10"}))[0] == 200
    captures.revoke("e1")  # expired: the same token is dead
    assert (await captures.handle(token, {"strip": "0,0,10,10"}))[0] == 403
    assert not (vm.app / ".linko-work" / "capture.json").exists()


@pytest.mark.asyncio
async def test_cap_per_execution_and_it_survives_a_credential_reissue(vm, monkeypatch):
    monkeypatch.setattr(real_capture, "MAX_CAPTURES", 2)
    captures = vm.core.captures
    task = vm.tasks.add(vm.project["id"], "x")
    assert captures.issue({"id": task["id"], "project_id": vm.project["id"]}, "ex1", vm.app)
    token = credential(vm.app)["token"]
    assert [(await captures.handle(token, {"strip": "0,0,9,9"}))[0] for _ in range(3)] == [200, 200, 429]
    status, text = await captures.handle(token, {"strip": "0,0,9,9"})
    assert status == 429 and "2 real-screen captures" in text and len(vm.fake.calls) == 2
    # a restart of the same execution cannot reset the count: it is read back from the recorded events
    assert captures.issue({"id": task["id"], "project_id": vm.project["id"]}, "ex1", vm.app)
    assert (await captures.handle(credential(vm.app)["token"], {"strip": "0,0,9,9"}))[0] == 429


@pytest.mark.asyncio
async def test_capture_failure_and_oversized_image_are_plain_stop_lines(vm, monkeypatch):
    captures = vm.core.captures
    assert captures.issue({"id": "t", "project_id": vm.project["id"]}, "e2", vm.app)
    token = credential(vm.app)["token"]
    monkeypatch.setattr(visual, "run", Fake(error="STOP: maim failed: cannot open display :0"))
    status, text = await captures.handle(token, {"strip": "0,0,9,9"})
    assert status == 502 and text == "STOP: capture failed: maim failed: cannot open display :0"
    monkeypatch.setattr(visual, "run", Fake(data=PNG + b"x" * 2048))
    monkeypatch.setattr(real_capture, "MAX_BYTES", 1024)
    status, text = await captures.handle(token, {"strip": "0,0,9,9"})
    assert status == 502 and "MB" in text and "smaller" in text


def test_the_worker_tool_prefers_a_direct_capture_and_gives_clear_stop_lines(tmp_path, monkeypatch, capsys):
    shots = []
    monkeypatch.setattr(visual, "run", lambda cmd, env: shots.append(env) or Path(cmd[-1]).write_bytes(PNG) or "")
    which = lambda name: "/usr/bin/maim" if name == "maim" else None  # noqa: E731
    out = tmp_path / "direct.png"
    monkeypatch.chdir(tmp_path)
    assert visual.find_credential() is None
    # Full control (the process passes the VM locks): captures itself, never asks the app
    visual.real_capture(args(out=str(out)), which=which, vm=lambda: True, credential={"url": "http://127.0.0.1:1/x", "token": "t"})
    assert out.read_bytes() == PNG and shots
    # no credential and not a VM: Main / not a task
    with pytest.raises(visual.Stop, match="STOP: the real screen is only for a VM and a running task"):
        visual.real_capture(args(), which=which, vm=lambda: False)
    # a credential: dry-run prints the request without the token and without any network
    cred = {"url": "http://127.0.0.1:1/api/real-capture", "token": "SECRET-TOKEN"}
    dry = args()
    dry.dry_run = True
    visual.real_capture(dry, which=which, vm=lambda: False, credential=cred)
    shown = capsys.readouterr().out
    assert "POST http://127.0.0.1:1/api/real-capture" in shown and "SECRET" not in shown and '"strip": "0,980,1920,100"' in shown

    def refuse(request, timeout=0):
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, Body(b'{"detail": "STOP: nope"}'))

    with pytest.raises(visual.Stop, match="^STOP: nope$"):
        visual.app_capture(args(), cred, refuse)

    def odd(request, timeout=0):
        raise urllib.error.HTTPError(request.full_url, 500, "no", {}, Body(b"not json"))

    with pytest.raises(visual.Stop, match="HTTP 500"):
        visual.app_capture(args(), cred, odd)

    def down(request, timeout=0):
        raise urllib.error.URLError("refused")

    with pytest.raises(visual.Stop, match="not reachable"):
        visual.app_capture(args(), cred, down)
    with pytest.raises(visual.Stop, match="not a PNG"):
        visual.app_capture(args(out=str(tmp_path / "bad.png")), cred, lambda r, timeout=0: Body(b"<html>"))


def test_credential_discovery_ignores_non_loopback_and_broken_files(tmp_path, monkeypatch):
    folder = tmp_path / "ws" / "sub"
    folder.mkdir(parents=True)
    work = tmp_path / "ws" / ".linko-work"
    work.mkdir()
    (work / "capture.json").write_text(json.dumps({"url": "http://127.0.0.1:8787/api/real-capture", "token": "t"}))
    assert visual.find_credential(folder)["token"] == "t"  # found from a subfolder of the workspace
    (work / "capture.json").write_text(json.dumps({"url": "http://evil.example/api/real-capture", "token": "t"}))
    assert visual.find_credential(folder) is None  # the token is never sent off this machine
    (work / "capture.json").write_text("{broken")
    assert visual.find_credential(folder) is None


def app_for(tmp_path, restricted=False):
    (tmp_path / "p").mkdir(exist_ok=True)
    settings = Settings(data_dir=tmp_path / "d", project_roots=(tmp_path / "p",), secure_cookie=False, restricted=restricted,
                        project_path=tmp_path / "p" if restricted else None)
    return settings, create_app(settings, CatalogServer(settings), CatalogServer)


def test_http_route_is_loopback_only_token_only_and_refuses_main(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    settings, app = app_for(tmp_path)
    captures = app.state.core.captures
    events = []
    app.state.core.event = lambda task, eid, kind, payload: events.append((kind, payload))
    monkeypatch.setattr(visual, "run", Fake())
    captures.visual, captures.which = visual, lambda name: "/usr/bin/maim" if name == "maim" else None
    captures.grants[real_capture.digest("tok")] = real_capture.Grant({"id": "t", "project_id": "p"}, "e", tmp_path, 0)
    post = lambda client, token="tok", body=None: client.post(  # noqa: E731
        real_capture.PATH, json=body if body is not None else {"strip": "0,0,9,9"}, headers={"Authorization": "Bearer " + token})
    with TestClient(app, base_url="http://localhost") as client:
        sign_in(client, settings)
        client.headers.pop("x-csrf-token", None)
        assert post(client).status_code == 404  # TestClient is not a loopback peer
        monkeypatch.setattr(deploy_health, "is_local", lambda request: True)
        client.cookies.clear()  # no login at all: the token is the credential
        good = post(client)
        assert good.status_code == 200 and good.headers["content-type"] == "image/png" and good.content == PNG
        assert post(client, "wrong").status_code == 403 and "credential is not valid" in post(client, "wrong").json()["detail"]
        assert post(client, body={"window": "-x"}).status_code == 422
        assert [k for k, _ in events] == ["worker.real_capture"]
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
        main = post(client)
        assert main.status_code == 403 and main.json()["detail"].startswith("STOP: the real screen is only for a VM")


def test_http_route_refuses_a_restricted_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    settings, app = app_for(tmp_path, restricted=True)
    monkeypatch.setattr(deploy_health, "is_local", lambda request: True)
    with TestClient(app, base_url="http://localhost") as client:
        answer = client.post(real_capture.PATH, json={}, headers={"Authorization": "Bearer x"})
        assert answer.status_code == 403 and "restricted" in answer.json()["detail"]
