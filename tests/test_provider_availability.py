"""Startup, deploy health, and Main's queue with a missing optional provider."""
import asyncio
import shutil
import sys
from types import SimpleNamespace

import httpx
import pytest
from fake_codex import FakeServer

from ai_manager import deploy_health, model_settings, web
from ai_manager.codex import AppServer, CodexError
from ai_manager.config import Settings
from ai_manager.providers import ProviderServer
from ai_manager.web import create_app
from scripts.deploy import Deploy


CLAUDE = {"model": "claude-sonnet-5-5", "effort": "low"}
CODEX = {"model": "gpt-6-luna", "effort": "low"}


@pytest.mark.asyncio
async def test_main_health_and_claude_worker_with_missing_codex(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    monkeypatch.setenv("AI_MANAGER_WORKER_ISOLATION", "off")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    binary = tmp_path / "releases" / "old" / "bin" / "codex"
    settings = Settings(data_dir=tmp_path / "data", project_roots=(tmp_path,), codex_bin=str(binary))

    def factory(settings, native=False):
        claude = FakeServer(settings)
        claude.catalog[0]["model"] = CLAUDE["model"]
        return ProviderServer(settings, native=native, backends={"codex": AppServer(settings, native), "claude": claude})

    app = create_app(settings, factory(settings), worker_factory=factory)
    db = app.state.db
    db.set_setting(model_settings.KEY, {"manager": CODEX, "worker": CLAUDE, "revision": 0})
    project = app.state.registry.add(project_dir)["id"]
    tasks = app.state.core.tasks
    blocked = tasks.add(project, "Pinned Codex assignment", model_route=CODEX)
    pinned = tasks.add(project, "Pinned Claude assignment", model_route=CLAUDE)
    manual = tasks.add(project, "Assignment using the saved Claude worker")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            health = await client.get("/api/auth-status")
            assert health.status_code == 200 and health.json()["scheduler_running"]
            assert (await client.get("/api/portfolio")).status_code == 401
            assert (await client.post(deploy_health.PATH)).status_code != 200
            secret = deploy_health.read_secret(settings.db_path)
            assert secret
            session = await client.post(deploy_health.PATH, headers={deploy_health.SECRET_HEADER: secret})
            assert session.status_code == 200
            token = session.json()["token"]
            assert (await client.get("/api/portfolio", headers={"Cookie": f"ai_manager_session={token}"})).status_code == 200
            assert (await client.post(deploy_health.PATH + "/close", headers={
                deploy_health.SECRET_HEADER: secret, deploy_health.TOKEN_HEADER: token})).status_code == 200

        async def finish():
            while tasks.get(manual["id"])["state"] not in {"done", "failed"}:
                await asyncio.sleep(0.05)

        await asyncio.wait_for(finish(), timeout=15)
        failed = tasks.get(blocked["id"])
        assert failed["state"] == "failed" and failed["worker_route"] == CODEX
        assert f"Codex unavailable: cannot execute {binary}" in failed["blocker"]
        assert "AI_MANAGER_CODEX" in failed["blocker"]
        # The pinned pair stays exact; without one, the saved Claude worker's effort follows the brief (normal work: medium).
        for task, pair in ((pinned, CLAUDE), (manual, {**CLAUDE, "effort": "medium"})):
            finished = tasks.get(task["id"])
            assert finished["state"] == "done", finished["blocker"]
            assert finished["worker_route"] == pair


@pytest.mark.asyncio
async def test_isolated_codex_names_the_worker_runtime_instead_of_the_service_runtime(tmp_path, monkeypatch):
    worker_binary = tmp_path / "old-release" / "bin" / "codex"
    settings = Settings(data_dir=tmp_path / "data", codex_bin=str(tmp_path / "service-codex"))
    server = AppServer(settings, native=True)
    server.isolate(SimpleNamespace(codex_bin=str(worker_binary), wrap=lambda *_: ["worker-launcher"]), "test")

    async def unexpected_launch(*args, **kwargs):
        pytest.fail("The worker launcher should not start with a missing configured executable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_launch)
    with pytest.raises(CodexError, match=f"cannot execute {worker_binary}.*install_worker_user.py"):
        await server.start()


def test_deploy_reports_failed_instance_start_and_still_attempts_later_services(tmp_path, monkeypatch):
    from scripts import deploy

    runtime = Deploy({"repo": str(tmp_path), "data": str(tmp_path / "data"),
                      "service_cmds": {"start": ["main"]},
                      "instances": [{"name": name, "data": str(tmp_path / name), "url": "http://127.0.0.1:1",
                                     "service_cmds": {"start": [name]}} for name in ("work", "other")]})
    starts = []

    def run(argv, **kwargs):
        starts.append(argv[0])
        if argv == ["work"]:
            raise RuntimeError("start request repeated too quickly")

    monkeypatch.setattr(deploy, "run", run)
    with pytest.raises(RuntimeError, match="work: start request repeated too quickly"):
        runtime.service("start")
    assert starts == ["main", "work", "other"]


@pytest.mark.asyncio
async def test_cross_user_instance_restarts_across_provider_removal_and_upgrade(tmp_path, monkeypatch):
    # Keep the old unit value, as an adapter migration preserves the instance's unit and env file.
    home = tmp_path / "kaxa"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    (system_bin / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"/opt/linko-codex/bin:{system_bin}")
    monkeypatch.setenv("AI_MANAGER_CODEX", "/opt/linko-codex/bin/codex")
    monkeypatch.delenv("AI_MANAGER_CLAUDE", raising=False)
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "")
    monkeypatch.setenv("AI_MANAGER_WORKER_ISOLATION", "off")
    monkeypatch.setattr(web.deploy_install, "self_heal", lambda *_: None)
    data = home / "data"
    projects = home / "projects"
    projects.mkdir()

    async def restart_and_read():
        app = create_app(Settings(data_dir=data, project_roots=(projects,)))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                health = await client.get("/api/auth-status")
                assert health.status_code == 200 and health.json()["scheduler_running"]
                session = await client.post(deploy_health.PATH, headers={
                    deploy_health.SECRET_HEADER: deploy_health.read_secret(data / "manager.sqlite3"),
                })
                assert session.status_code == 200
                cookie = {"Cookie": f"ai_manager_session={session.json()['token']}"}
                response = await client.get("/api/model-settings", headers=cookie)
                assert response.status_code == 200, response.text
                return response.json()["providers"]

    launcher = bin_dir / "codex"
    removed = home / ".nvm/versions/node/v22.0.0/bin/codex"
    removed.parent.mkdir(parents=True)
    removed.touch(mode=0o700)
    launcher.symlink_to(removed)
    removed.unlink()
    removed.parent.rmdir()
    providers = await restart_and_read()
    assert "AI_MANAGER_CODEX" in providers["codex"]["error"]
    assert "AI_MANAGER_CLAUDE" in providers["claude"]["error"]
    assert all(not p["efforts"] for p in providers.values())

    # The updated stable executable resolves even though the old unit still names the removed bind.
    new = removed.parent.parent.parent / "v24.0.0/bin/codex"
    new.parent.mkdir(parents=True)
    new.write_text(f'''#!{sys.executable}
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    result = {{'account/read': {{'account': {{'type': 'chatgpt'}}}}, 'model/list': {{'data': [
        {{'model': 'gpt-6-luna', 'defaultReasoningEffort': 'low',
          'supportedReasoningEfforts': [{{'reasoningEffort': 'low'}}]}}
    ]}}}}.get(request['method'], {{}})
    print(json.dumps({{'id': request['id'], 'result': result}}), flush=True)
''')
    new.chmod(0o700)
    launcher.unlink()
    launcher.symlink_to(new)
    claude = bin_dir / "claude"
    claude.write_text('''#!/bin/sh
echo '{"loggedIn":false}'
exit 1
''')
    claude.chmod(0o700)
    providers = await restart_and_read()
    assert providers["codex"]["efforts"] == ["low"] and "error" not in providers["codex"]
    assert "claude auth login" in providers["claude"]["error"]
    assert not providers["claude"]["efforts"]

    monkeypatch.setenv("AI_MANAGER_CODEX", "off")
    claude.write_text('''#!/bin/sh
echo '{"loggedIn":true}'
exit 0
''')
    providers = await restart_and_read()
    assert "AI_MANAGER_CODEX=off" in providers["codex"]["error"]
    assert not providers["codex"]["efforts"]
    assert providers["claude"]["efforts"] and "error" not in providers["claude"]
