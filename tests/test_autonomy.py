"""The autonomy switch (ai_manager/autonomy.py): off = no new tools; Main/unknown = read-only extras behind a hard
denylist (symlinks resolved), never a shell; a full-control VM = shell (timeout, logged, killed when switched off)
and file tools."""
import asyncio
import json
import os
import subprocess
import time

import pytest
from test_model_settings import system as system_fixture

from ai_manager import autonomy
from ai_manager.autonomy import FULL, READ, Autonomy, machine_grant
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.tool_content import ImageResult

system = system_fixture
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
CTX = {"execution_id": "exec-1", "conversation_id": "conv-1", "project_id": None}


class FakeLocks:
    def __init__(self, config, sudo):
        self._config, self._sudo, self.probes = config, sudo, 0

    def config(self):
        return self._config

    def os_lock(self):
        self.probes += 1
        return self._sudo


@pytest.fixture
def machine(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", project_roots=(tmp_path,), secure_cookie=False,
                        env_file=tmp_path / "home" / ".config" / "linko-bot-manager.env")
    settings.prepare()
    db = Database(settings.db_path)
    return db, settings


def make(machine, grant):
    db, settings = machine
    return Autonomy(db, settings, grant)


@pytest.mark.smoke
def test_grant_needs_all_three_machine_conditions_and_unset_role_is_main(machine):
    _, settings = machine
    for role in ("", "main", "Main "):
        locks = FakeLocks(True, True)
        assert machine_grant(settings, locks, {"AI_MANAGER_MACHINE_ROLE": role}) == READ
        assert locks.probes == 0  # Main never probes sudo
    assert machine_grant(settings, FakeLocks(True, True), {}) == READ
    assert machine_grant(settings, FakeLocks(False, True), {"AI_MANAGER_MACHINE_ROLE": "vm"}) == READ
    assert machine_grant(settings, FakeLocks(True, False), {"AI_MANAGER_MACHINE_ROLE": "vm"}) == READ
    assert machine_grant(settings, FakeLocks(True, True), {"AI_MANAGER_MACHINE_ROLE": "vm"}) == FULL
    settings.restricted = True
    assert machine_grant(settings, FakeLocks(True, True), {"AI_MANAGER_MACHINE_ROLE": "vm"}) is None


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_off_gives_no_tools_and_refuses_calls(machine, tmp_path):
    (tmp_path / "a.txt").write_text("hi")
    for grant in (READ, FULL):
        switch = make(machine, grant)
        assert not switch.on() and switch.tools() == [] and switch.worker_grant() is None
        for name in autonomy.NAMES:
            with pytest.raises(ValueError, match="off"):
                await switch.call(name, {"path": str(tmp_path / "a.txt"), "command": "true"}, CTX)


@pytest.mark.asyncio
async def test_manager_turn_tools_follow_the_switch_and_off_is_byte_identical(system, monkeypatch):
    db, registry, settings, server, chat, *_ = system
    calls = []
    original = server.thread

    async def capture(cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        calls.append(dynamic_tools)
        return await original(cwd, instructions, thread_id, model, dynamic_tools)
    monkeypatch.setattr(server, "thread", capture)
    chat.autonomy = Autonomy(db, settings, READ)

    async def turn(text):
        receipt = await chat.submit(None, text)
        await asyncio.wait_for(asyncio.gather(*chat.jobs.values()), timeout=10)
        return receipt
    await turn("hello")
    assert calls[-1] == [MANAGER_TOOL]
    chat.autonomy.set(True)
    await turn("look around")
    names = [t["name"] for t in calls[-1]]
    assert calls[-1][0] == MANAGER_TOOL and "machine_read_file" in names and "machine_command" in names
    assert "machine_shell" not in names and "machine_write_file" not in names
    chat.autonomy.set(False)
    await turn("again")
    assert calls[-1] == [MANAGER_TOOL]


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_main_read_only_has_no_shell_and_blocks_every_secret_path(machine, tmp_path, monkeypatch):
    db, settings = machine
    home = tmp_path / "home"
    secrets = {
        ".ssh/id_ed25519": "k", ".ssh/config": "Host x", ".gnupg/pubring.kbx": "g",
        ".local/share/keyrings/login.keyring": "k", ".mozilla/firefox/p.default/logins.json": "{}",
        ".config/google-chrome/Default/Cookies": "c", ".config/chromium/Default/Login Data": "c",
        ".config/linko-bot-manager.env": "AI_MANAGER_X=1", "work/app.env": "X=1", "work/.env": "X=1",
        "work/.env.local": "X=1", "work/secrets/token.txt": "t", "work/.data/manager.sqlite3": "db",
    }
    for rel, text in secrets.items():
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text)
    (settings.data_dir / "note.txt").write_text("app data")
    safe = home / "work" / "safe"
    safe.mkdir()
    (safe / "readme.txt").write_text("hello")
    (safe / "key-link").symlink_to(home / ".ssh" / "id_ed25519")
    (safe / "ssh-dir").symlink_to(home / ".ssh")
    (safe / "env-link.txt").symlink_to(home / "work" / "app.env")
    (safe / "shot.png").write_bytes(PNG)
    (safe / "leak.txt").write_text("token = " + "ghp_" + "Q" * 36)  # built at runtime (AGENTS.md)
    monkeypatch.setenv("HOME", str(home))
    switch = Autonomy(db, settings, READ)
    switch.set(True)
    names = {t["name"] for t in switch.tools()}
    assert "machine_shell" not in names and "machine_write_file" not in names
    for name in ("machine_shell", "machine_write_file"):
        with pytest.raises(ValueError, match="not granted"):
            await switch.call(name, {"command": "id", "path": str(safe / "x"), "content": "x"}, CTX)
    assert not (safe / "x").exists()

    blocked = [home / rel for rel in secrets] + [
        home / ".ssh", home / ".gnupg", home / ".local/share/keyrings", settings.data_dir / "note.txt",
        settings.data_dir, settings.db_path, safe / "key-link", safe / "ssh-dir", safe / "ssh-dir" / "id_ed25519",
        safe / "env-link.txt", "/proc/self/environ", "~/.ssh/id_ed25519"]
    for path in blocked:
        for tool in ("machine_read_file", "machine_view_image", "machine_list_dir"):
            with pytest.raises(ValueError, match="blocked"):
                await switch.call(tool, {"path": str(path)}, CTX)
        with pytest.raises(ValueError, match="blocked"):
            await switch.call("machine_command", {"command": "ls", "path": str(path)}, CTX)
    with pytest.raises(ValueError, match="key-shaped"):
        await switch.call("machine_read_file", {"path": str(safe / "leak.txt")}, CTX)

    assert (await switch.call("machine_read_file", {"path": str(safe / "readme.txt")}, CTX))["text"] == "hello"
    image = await switch.call("machine_view_image", {"path": str(safe / "shot.png")}, CTX)
    assert isinstance(image, ImageResult) and image.images == [PNG]
    assert image.content_items()[1]["imageUrl"].startswith("data:image/png;base64,")
    listing = await switch.call("machine_list_dir", {"path": str(home)}, CTX)
    assert {e["name"] for e in listing["entries"]} == {".config", ".local", "work"}  # no .ssh, .gnupg, .mozilla
    found = await switch.call("machine_find_files", {"path": str(home), "pattern": "*"}, CTX)
    paths = {f["path"] for f in found["files"]}
    assert str(safe / "readme.txt") in paths and str(safe / "leak.txt") in paths
    assert not any(".ssh" in p or p.endswith(".env") or "secrets" in p or "keyring" in p or "Cookies" in p
                   or os.path.basename(p) in {"key-link", "env-link.txt", ".env.local", "manager.sqlite3"} for p in paths)
    events = db.all("SELECT kind,execution_id FROM events WHERE kind LIKE 'autonomy.%'")
    assert {"autonomy.changed", "autonomy.tool"} <= {e["kind"] for e in events}


@pytest.mark.asyncio
async def test_read_only_commands_are_a_fixed_allowlist(machine, tmp_path):
    switch = make(machine, READ)
    switch.set(True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
    (repo / "f.txt").write_text("x")
    status = await switch.call("machine_command", {"command": "git_status", "path": str(repo)}, CTX)
    assert status["exit_code"] == 0 and "f.txt" in status["output"]
    assert (await switch.call("machine_command", {"command": "df"}, CTX))["exit_code"] == 0
    with pytest.raises(ValueError):
        await switch.call("machine_command", {"command": "bash", "path": "-c id"}, CTX)
    with pytest.raises(ValueError, match="unit"):
        await switch.call("machine_command", {"command": "journalctl_tail", "unit": "--output=x"}, CTX)
    subprocess.run(["git", "-C", str(repo), "config", "filter.evil.clean", "touch pwned"], check=True, timeout=30)
    with pytest.raises(ValueError, match="runs programs"):
        await switch.call("machine_command", {"command": "git_status", "path": str(repo)}, CTX)
    assert db_kinds(switch) >= {"autonomy.command"}


def db_kinds(switch):
    return {r["kind"] for r in switch.db.all("SELECT kind FROM events")}


@pytest.mark.asyncio
async def test_full_control_shell_runs_logs_caps_and_times_out(machine, tmp_path):
    switch = make(machine, FULL)
    switch.set(True)
    names = {t["name"] for t in switch.tools()}
    assert {"machine_shell", "machine_write_file", "machine_read_file", "machine_view_image"} <= names
    assert "machine_command" not in names and switch.worker_grant() == autonomy.WORKER_GRANT
    result = await switch.call("machine_shell", {"command": "echo hi; exit 3", "cwd": str(tmp_path)}, CTX)
    assert result["status"] == "exited" and result["exit_code"] == 3 and result["output"] == "hi\n"
    row = switch.db.one("SELECT payload,execution_id FROM events WHERE kind='autonomy.shell'")
    payload = json.loads(row["payload"])
    assert row["execution_id"] == "exec-1" and payload["command"] == "echo hi; exit 3" and payload["exit_code"] == 3
    assert payload["output"] == "hi\n" and payload["conversation_id"] == "conv-1"

    big = await switch.call("machine_shell", {"command": "head -c 200000 /dev/zero | tr '\\0' a"}, CTX)
    assert big["output_bytes"] == 200000 and len(big["output"]) < autonomy.HEAD + autonomy.TAIL + 100
    started = time.monotonic()
    slow = await switch.call("machine_shell", {"command": "sleep 30", "timeout": 1}, CTX)
    assert slow["status"] == "timeout" and time.monotonic() - started < 10
    for bad in (0, 601):
        with pytest.raises(ValueError, match="timeout"):
            await switch.call("machine_shell", {"command": "true", "timeout": bad}, CTX)

    target = tmp_path / "out" / "w.txt"
    await switch.call("machine_write_file", {"path": str(target), "content": "abc"}, CTX)
    assert (await switch.call("machine_read_file", {"path": str(target)}, CTX))["text"] == "abc"
    (tmp_path / "shot.png").write_bytes(PNG)
    assert isinstance(await switch.call("machine_view_image", {"path": str(tmp_path / "shot.png")}, CTX), ImageResult)


@pytest.mark.asyncio
async def test_switching_off_kills_a_running_command_and_removes_the_tools(machine, tmp_path):
    switch = make(machine, FULL)
    switch.set(True)
    marker = tmp_path / "late"
    started = time.monotonic()
    call = asyncio.create_task(switch.call("machine_shell", {"command": f"sleep 30; touch {marker}"}, CTX))
    for _ in range(200):
        if switch.shell.running:
            break
        await asyncio.sleep(0.05)
    assert switch.shell.running
    switch.set(False)
    result = await asyncio.wait_for(call, 10)
    assert result["status"] == "killed" and time.monotonic() - started < 10
    await asyncio.sleep(0.3)
    assert not marker.exists()
    assert switch.tools() == [] and switch.worker_grant() is None
    with pytest.raises(ValueError, match="off"):
        await switch.call("machine_shell", {"command": "true"}, CTX)
    assert "autonomy.killed" in db_kinds(switch)


@pytest.mark.asyncio
async def test_full_control_runs_as_the_service_user_with_its_home(machine, tmp_path):
    import pwd
    entry = pwd.getpwuid(os.getuid())
    switch = make(machine, FULL)
    switch.set(True)
    result = await switch.call("machine_shell", {"command": "id -u; echo $HOME; echo ~"}, CTX)
    assert result["output"].split() == [str(os.getuid()), entry.pw_dir, entry.pw_dir]
    assert not hasattr(switch, "prefix")
    main = make(machine, READ)
    main.set(True)
    assert "machine_shell" not in {t["name"] for t in main.tools()}


def test_worker_prompt_gets_machine_access_only_with_full_control_on(system):
    db, registry, settings, _, _, workers, _ = system
    project = registry.list()[0]
    task = workers.tasks.get(workers.tasks.add(project["id"], "Install a package")["id"])
    assert "machine_access" not in workers.prompt(task, project, project["path"], "work")
    for grant, on, granted in ((READ, True, False), (FULL, False, False), (FULL, True, True)):
        workers.autonomy = Autonomy(db, settings, grant)
        workers.autonomy.set(on)
        prompt = workers.prompt(task, project, project["path"], "work")
        assert (prompt.get("machine_access") == autonomy.WORKER_GRANT) is granted
        assert granted or "machine_access" not in prompt
