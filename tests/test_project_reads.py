"""What each connection stage lets a project read, over disposable installations: Main and two machines it polls."""
import asyncio
import base64
import json
import os
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from test_core import ScriptedServer, run_next, world  # noqa: F401
from test_core import git as commit
from test_project_messaging import Installation

from ai_manager import browser_agent, project_files, project_reads, taint
from ai_manager import project_messaging as pm
from ai_manager.db import Database
from ai_manager.tool_content import ImageResult
from ai_manager.wiki import Wiki

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40
BLOB = bytes(range(255, -1, -1)) * 3000
KEY = "AKIA" + "ABCDEFGHIJKLMNOP"  # key-shaped, built at run time
READS = {"wiki_search": {"query": "banner"}, "wiki_read": {"path": "brand.md"}, "list": {}, "search": {"query": "discount"},
         "read": {"path": "notes.txt"}}


def git(path, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=path, check=True,
                   capture_output=True)


def fill(root):
    """The project whose banner another project needs, with everything that must stay private."""
    def put(name, value):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else value.encode())

    put("notes.txt", "Summer discount\nkey " + KEY + "\nlast line\n")
    put("images/banner.png", PNG)
    put("images/banner.psd", BLOB)
    put("Wiki/brand.md", f"# Brand\n\nThe banner is blue.\naccess {KEY}\n")
    put(".gitignore", "ignored/\n")
    for name in PRIVATE:
        put(name, "discount " + name)
    put("leaky.js", f"const discount = '{KEY}'\n")
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "plan.txt").write_text("discount outside")
    (root / "link.txt").symlink_to(outside / "plan.txt")
    (root / "linked").symlink_to(outside)
    os.link(outside / "plan.txt", root / "hard.txt")
    git(root, "init", "-q")
    git(root, "add", "-A", "-f", ".")
    git(root, "rm", "-q", "-r", "--cached", "ignored")
    git(root, "commit", "-qm", "all")
    nested = root / "vendor"
    put("vendor/code.txt", "discount nested")
    git(nested, "init", "-q")


PRIVATE = (".env", "prod.env", "config/server.key", "keys/id_rsa", "credentials.json", "secrets/a.txt", "app.sqlite3",
           "app.sqlite3-wal", ".data/x.txt", "chromium/Default/x.txt", "profile/Login Data", "Wiki/.wiki/old.md",
           ".git-credentials", "ignored/out.txt", "infra/main.tfstate")


class Network:
    """Main, and machines that only answer it. `down` and `old` are what Main meets when it asks one of them."""
    def __init__(self, root):
        self.main = Installation(root / "main", main=True)
        self.vms = {name: Installation(root / name) for name in ("social", "website")}
        self.down, self.old, self.carried, self.tamper = set(), set(), [], None
        for vm in self.vms.values():
            vm.chat.wiki = Wiki(vm.db, vm.chat, vm.settings)
        entries = lambda: [{"id": name, "name": name.title(), "url": name} for name in self.vms]
        self.bridge = self.main.messaging.bridge = pm.Bridge(self.main.messaging, entries, self.poll, self.carry)
        self.social, self.website = self.vms.values()
        self.banner = self.social.project("Social")
        self.site = self.website.project("Website")
        self.root = self.social.root / "Social"
        fill(self.root)

    def poll(self, name, packet):
        if name in self.down:
            return "offline", None
        reply = self.vms[name].messaging.exchange(json.loads(json.dumps(packet)))
        if name in self.old:
            reply.pop("reads")
        return "online", json.loads(json.dumps(reply))

    def carry(self, name, packet):
        self.carried.append((name, packet))
        if name in self.down:
            return "offline", None
        reply = self.vms[name].messaging.reads.receive(json.loads(json.dumps(packet)))
        return "online", json.loads(json.dumps(self.tamper(reply) if self.tamper and "read" in packet else reply))

    async def sync(self):
        await self.bridge.scan_peers()
        await asyncio.gather(*self.bridge.jobs.values())

    @property
    def edge(self):
        return self.social.endpoint(self.banner), self.website.endpoint(self.site)

    async def connect(self, stage=None):
        await self.sync()
        self.main.messaging.connect(*self.edge, True)
        if stage:
            self.main.messaging.set_stage(*self.edge, stage)
        await self.sync()

    @asynccontextmanager
    async def polling(self):
        """Main polls all the time. It ends between two polls: cancelling one would also cancel Main's own jobs."""
        going = True

        async def pump():
            while going:
                await self.sync()
                await asyncio.sleep(0.005)
        task = asyncio.create_task(pump())
        try:
            yield
        finally:
            going = False
            await task

    async def ask(self, *calls, vm=None, project=None):
        """The results of project_read calls in one owner turn; a refusal is returned as its text."""
        vm, results = vm or self.website, []

        async def run(_prompt, call):
            for args in calls:
                try:
                    results.append(await call({"tool": "project_read", "arguments": {"target": "Social", **args}}))
                except ValueError as error:
                    results.append(str(error))
            return "Done."

        vm.server.run = run
        async with self.polling():
            await vm.typed(project or self.site, "Use the discount banner")
            await vm.settle()
        vm.server.run = None
        return results


@pytest.fixture
def network(tmp_path):
    return Network(tmp_path)


@pytest.mark.smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("stage,allowed", [(None, ()), ("wiki", ("wiki_search", "wiki_read")), ("everything", tuple(READS))])
async def test_each_stage_reads_only_its_own_part(network, stage, allowed):
    await network.connect(stage)
    results = dict(zip(READS, await network.ask(*({"action": action, **args} for action, args in READS.items()))))
    if not stage:  # the tool is not even offered, and the handler refuses it all the same
        with network.website.db.transaction() as conn:
            assert not network.website.messaging.reads.access(conn, *reversed(network.edge))
    assert {action for action, result in results.items() if not isinstance(result, str)} == set(allowed)
    for action, result in results.items():
        if action in allowed:
            assert result["trust"] == pm.PEER_DATA and result["from"] == "Social on Social"
            assert KEY not in json.dumps(result)
        else:
            assert "This connection is set to " + project_reads.LABELS[stage or "chat"] in result
    if "wiki_read" in allowed:
        assert "banner is blue" in results["wiki_read"]["data"]["reference_data"]["text"]
        assert results["wiki_search"]["data"]["reference_data"]["matches"][0]["path"] == "brand.md"
    if stage == "everything":
        assert "Summer discount" in results["read"]["data"]["text"]
        assert {"folder": "images", "files": 2} in results["list"]["data"]["entries"]
        assert {m["path"] for m in results["search"]["data"]["matches"]} == {"notes.txt", "leaky.js"}


@pytest.mark.asyncio
async def test_both_directions_and_two_projects_on_one_machine(network):
    await network.connect("everything")
    (network.website.root / "Website" / "index.html").write_text("<h1>Shop</h1>")
    back = await network.ask({"action": "read", "target": "Website", "path": "index.html"}, vm=network.social, project=network.banner)
    assert back[0]["data"]["text"] == "<h1>Shop</h1>"
    second = network.social.project("Accountant")
    await network.sync()
    network.main.messaging.connect_all([network.social.endpoint(second), network.social.endpoint(network.banner)], "everything")
    await network.sync()
    network.carried.clear()
    assert "Summer" in (await network.ask({"action": "read", "path": "notes.txt"}, vm=network.social, project=second))[0]["data"]["text"]
    assert not network.carried  # on the same machine nothing travels


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_old_and_unknown_records_are_chat_and_nothing_is_upgraded(network):
    messaging = network.main.messaging
    await network.connect()
    with network.main.db.transaction() as conn:
        conn.execute("INSERT INTO project_connection_stages VALUES(?,?,'admin')", network.edge)
    assert messaging.view()["stages"] == ["chat"]
    messaging.set_stage(*network.edge, "wiki")
    third = network.website.project("Third")
    await network.sync()
    view = messaging.connect_all([*network.edge, network.website.endpoint(third)], "everything")
    stages = dict(zip(map(tuple, view["pairs"]), view["stages"]))
    assert stages[network.edge] == "wiki" and sorted(stages.values()) == ["everything", "everything", "wiki"]

    # An older Main names no stages, and a copy that an older version left behind belongs to another poll.
    await network.sync()
    vm = network.website
    packet = messaging.outgoing("website")
    assert vm.messaging.view()["stages"].count("everything") == 2
    vm.db.set_setting("project_bridge_at", vm.messaging.clock() + 1)
    assert set(vm.messaging.view()["stages"]) == {"chat"}
    del packet["stages"]
    vm.messaging.exchange(packet)
    assert set(vm.messaging.view()["stages"]) == {"chat"}

    # Deleting a pair forgets its stage, also when an older version deletes it.
    network.main.db.run("DELETE FROM project_connections")
    messaging.connect(*network.edge, True)
    assert messaging.view()["stages"] == ["chat"]
    Database(network.main.settings.db_path)  # opens again with the same schema


def test_main_projects_stay_on_chat(network):
    main = network.main
    sysadmin, boss = (main.endpoint(main.project(name)) for name in ("SYSadmin", "Bot Boss"))
    assert main.messaging.view()["stages"] == ["chat"]
    with pytest.raises(ValueError, match="stay on Chat"):
        main.messaging.set_stage(sysadmin, boss, "wiki")
    main.messaging.connect(sysadmin, boss, False)
    with pytest.raises(ValueError, match="stay on Chat"):
        main.messaging.link([pm.pair(sysadmin, boss)], "everything")
    assert main.messaging.view()["pairs"] == []
    main.messaging.connect(sysadmin, boss, True)
    main.db.run("INSERT INTO project_connection_stages VALUES(?,?,'everything')", sorted((sysadmin, boss)))
    assert main.messaging.view()["stages"] == ["chat"]
    with main.db.transaction() as conn, pytest.raises(ValueError, match="set to Chat"):
        main.messaging.reads.check(conn, sysadmin, boss, "wiki_read")
    with pytest.raises(ValueError, match="on Main"):
        network.website.messaging.set_stage(*network.edge, "wiki")


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_forged_stage_or_origin_is_refused(network):
    await network.connect("wiki")
    banner, site = network.edge
    op = {"action": "read", "path": "notes.txt"}
    fetch = lambda peer, **changes: network.main.messaging.reads.fetch(
        peer, {"id": "a", "source": site, "target": banner, "op": op, **changes}, {"social": "social"}, network.carry)
    network.carried.clear()
    assert "set to Chat + Wiki" in fetch("website")["error"]
    assert "Invalid" in fetch("website", stage="everything")["error"]
    assert "read takes" in fetch("website", op={**op, "stage": "everything"})["error"]
    assert "did not originate" in fetch("social")["error"]
    assert "not connected" in fetch("website", source="website:other")["error"] or "unavailable" in fetch(
        "website", source="website:other")["error"]
    assert "Browser" in fetch("website", target="browser")["error"]
    assert not network.carried

    # A machine that lies about its copy of the list, in either place: Main and the holder each use their own.
    network.website.db.set_setting("project_bridge_stages", {
        "at": network.website.db.setting("project_bridge_at"), "rows": [[*network.edge, "everything"]]})
    holder = network.social.messaging.reads
    assert "set to Chat + Wiki" in holder.answer({"source": site, "target": banner, "op": op})["error"]
    assert "Invalid" in holder.answer({"source": site, "target": banner, "op": op, "stage": "everything"})["error"]
    assert "not on this machine" in holder.answer({"source": banner, "target": site, "op": op})["error"]
    for packet in ({"version": 1, "machine": "website"}, {"version": 2, "machine": "social"}):
        with pytest.raises(ValueError):
            holder.receive({**packet, "read": {"source": site, "target": banner, "op": op}})
    with pytest.raises(ValueError):
        network.main.messaging.reads.receive({"version": 1, "machine": "main", "read": {}})


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_lowering_and_deleting_stop_reads_even_before_the_machines_hear_of_it(network):
    messaging, read = network.main.messaging, {"action": "read", "path": "notes.txt"}
    await network.connect("everything")
    lowered = []

    def lower(reply):  # while the file is on its way
        messaging.set_stage(*network.edge, "wiki")
        lowered.append(reply)
        return reply
    network.tamper = lower
    assert "set to Chat + Wiki" in (await network.ask(read))[0] and "result" in lowered[0]
    network.tamper = None
    assert messaging.bridge.next == 0  # the machines are told at the next tick
    assert not isinstance((await network.ask({"action": "wiki_read", "path": "brand.md"}))[0], str)
    messaging.connect(*network.edge, False)
    stale = {"id": "b", "source": network.edge[1], "target": network.edge[0], "op": {"action": "wiki_read", "path": "brand.md"}}
    assert "not connected" in messaging.reads.fetch("website", stale, {"social": "social"}, network.carry)["error"]
    refused = (await network.ask({"action": "wiki_read", "path": "brand.md"}))[0]
    assert "not connected" in refused or "No connected project" in refused  # before or after the next poll
    # Without contact with Main a machine cannot know the list, so it reads nothing.
    messaging.connect(*network.edge, True)
    messaging.set_stage(*network.edge, "everything")
    await network.sync()
    late = network.social.messaging.clock() + pm.ONLINE + 1
    network.social.messaging.clock = lambda: late
    assert "no contact with Main" in network.social.messaging.reads.answer({k: v for k, v in stale.items() if k != "id"})["error"]


@pytest.mark.smoke
def test_secrets_traversal_and_links_are_blocked(network):
    files = project_files.Files(network.root, [network.root / "images" / "banner.psd"])
    for name in PRIVATE:
        for action in (files.read, files.copy):
            with pytest.raises(ValueError):
                action(name)
    for name in ("../outside/plan.txt", "images/../../outside/plan.txt", "/etc/passwd", "./notes.txt", "a//b", "",
                 ".git/config", "link.txt", "linked/plan.txt", "hard.txt", "vendor/code.txt", "images", "images/banner.psd",
                 "missing.txt", "notes.txt\n", "x" * 501):
        for action in (files.read, files.copy):
            with pytest.raises(ValueError):
                action(name)
    with pytest.raises(ValueError, match="secret"):
        files.copy("leaky.js")
    assert KEY not in files.read("leaky.js")["text"] and not files.search(KEY[:12])["matches"]
    found = {m["path"] for m in files.search("discount")["matches"]}
    assert found == {"notes.txt", "leaky.js"}
    listed = [row.get("file") or row["folder"] for row in files.list()["entries"]]
    assert sorted(listed) == ["Wiki", "images", "leaky.js", "notes.txt"]
    for folder in ("secrets", "linked", "vendor", "..", ".git", "ignored"):
        with pytest.raises(ValueError):
            files.list(folder)
    with pytest.raises(ValueError, match="private"):
        project_files.Files(network.root, [network.root.parent])


def test_a_link_swapped_in_after_the_check_does_not_open(network, monkeypatch):
    files, original = project_files.Files(network.root), project_files.Files.git

    def swapped(self, only):
        names = original(self, only)
        (network.root / "notes.txt").unlink()
        (network.root / "notes.txt").symlink_to(network.root.parent / "outside" / "plan.txt")
        return names
    monkeypatch.setattr(project_files.Files, "git", swapped)
    with pytest.raises(ValueError, match="cannot be opened"):
        files.read("notes.txt")


def test_a_project_without_git_and_another_project_inside_it(tmp_path):
    root = tmp_path / "plain"
    for name in ("a.txt", "sub/b.txt", "inner/c.txt", ".env", "vendor/.git/x", "vendor/d.txt"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("words")
    files = project_files.Files(root, [root / "inner"])
    assert {m["path"] for m in files.search("words")["matches"]} == {"a.txt", "sub/b.txt"}
    for name in ("inner/c.txt", "vendor/d.txt"):
        with pytest.raises(ValueError):
            files.read(name)


def test_bounds(tmp_path, monkeypatch):
    root = tmp_path / "big"
    root.mkdir()
    (root / "long.txt").write_text("line\n" * 2000)
    (root / "wide.txt").write_text("w" * 100_000)
    with (root / "huge.bin").open("wb") as stream:
        stream.truncate(project_files.MAX_FILE + 1)
    for index in range(project_files.LIST_MAX + 5):
        (root / f"f{index}").write_text("needle")
    files = project_files.Files(root)
    page = files.read("long.txt")
    assert (page["end_line"], page["next_line"], page["total_lines"]) == (500, 501, 2000)
    assert files.read("long.txt", 1999)["next_line"] is None
    assert len(files.read("wide.txt")["text"]) == project_files.READ_CHARS
    with pytest.raises(ValueError, match="larger than 8 MB"):
        files.copy("huge.bin")
    listed, found = files.list(), files.search("needle")
    assert len(listed["entries"]) == project_files.LIST_MAX and listed["partial"]
    assert len(found["matches"]) == project_files.SEARCH_MAX and found["partial"]
    monkeypatch.setattr(project_files, "SEARCH_SECONDS", -1)
    assert files.search("needle") == {"query": "needle", "matches": [], "partial": True}


@pytest.mark.asyncio
async def test_an_image_is_shown_and_a_reply_that_used_it_is_marked(network):
    await network.connect("everything")
    image, binary, copy = await network.ask({"action": "read", "path": "images/banner.png"},
                                            {"action": "read", "path": "images/banner.psd"},
                                            {"action": "copy", "path": "images/banner.png"})
    assert isinstance(image, ImageResult) and image.images == [PNG] and image.mime == "image/png"
    assert image.metadata["trust"] == pm.PEER_DATA and "data" not in image.metadata["data"]
    assert binary["data"]["binary"] and "Only a worker" in copy
    vm = network.website
    row = vm.db.one("SELECT * FROM messages WHERE role='assistant' ORDER BY created_at DESC LIMIT 1")
    assert taint.label(vm.db, row)["trust"] == "UNTRUSTED"
    assert vm.db.one("SELECT count(*) AS n FROM events WHERE kind='project.read'")["n"] == 2
    assert network.social.db.one("SELECT count(*) AS n FROM events WHERE kind='project.read_served'")["n"] == 2


async def worker(network, goal="Use the discount banner"):
    vm = network.website
    receipt = await vm.typed(network.site, goal)
    await vm.settle()
    chat = vm.chat.conversation(network.site)["id"]
    vm.tasks.add(network.site, goal, chat, chain_root=receipt["execution_id"])
    task, workspace = vm.tasks.claim(), vm.root / "workspace"
    workspace.mkdir(exist_ok=True)
    return task, workspace


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_worker_gets_exact_copies_in_its_own_workspace(network):
    await network.connect("everything")
    task, workspace = await worker(network)
    vm = network.website

    async def copy(**args):
        async with network.polling():
            return await vm.messaging.reads.call(network.site, task["lease_owner"], {"action": "copy", "target": "Social", **args},
                                                 task["id"], workspace)

    first = await copy(path="images/banner.png", to="assets/new/banner.png")
    assert first["data"]["copied_to"] == "assets/new/banner.png" and "data" not in first["data"]
    assert (workspace / "assets/new/banner.png").read_bytes() == PNG
    await copy(path="images/banner.psd")
    assert (workspace / ".linko-work/banner.psd").read_bytes() == BLOB
    with pytest.raises(ValueError, match="already exists"):
        await copy(path="images/banner.psd")
    outside = workspace.parent / "elsewhere"
    outside.mkdir()
    (workspace / "out").symlink_to(outside)
    (workspace / "dangling.png").symlink_to(outside / "made.png")
    for to in ("out/banner.png", "dangling.png", "../banner.png", "/tmp/banner.png", ".git/hooks/pre-commit", ".linko-work",
               "assets/.hidden"):
        with pytest.raises(ValueError):
            await copy(path="images/banner.png", to=to)
    assert not list(outside.iterdir())
    network.tamper = lambda reply: {"result": {**reply["result"], "data": base64.b64encode(b"other").decode()}}
    with pytest.raises(ValueError, match="incomplete"):
        await copy(path="images/banner.png", to="broken.png")
    assert not (workspace / "broken.png").exists()
    network.tamper = None
    listed = await vm.messaging.worker_call(task, task["lease_owner"], {"action": "list"})
    assert [p.get("can_read") for p in listed["targets"]] == [None, ["Wiki", "files"]]
    # Only a running, trusted task of its own project.
    vm.db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
    with pytest.raises(ValueError, match="This task"):
        await copy(path="images/banner.png", to="late.png")


@pytest.mark.asyncio
async def test_offline_older_and_silent_machines_fail_clearly(network, monkeypatch):
    read = {"action": "read", "path": "notes.txt"}
    await network.connect("everything")
    network.old.add("social")
    assert "Social needs an update before its projects can be read" in (await network.ask(read))[0]
    network.old.clear()
    await network.sync()
    network.down.add("social")
    assert "Social is offline" in (await network.ask(read))[0]
    assert not network.website.messaging.reads.pending
    # Nobody answers: the turn goes on after a bounded wait and holds nothing back.
    monkeypatch.setattr(project_reads, "WAIT", 0.05)
    network.down.add("website")
    assert "did not answer within" in (await network.ask(read))[0]
    assert not network.website.messaging.reads.pending
    monkeypatch.setattr(project_reads, "MAX_PENDING", 0)
    assert "Too many reads" in (await network.ask(read))[0]


@pytest.mark.asyncio
async def test_a_read_whose_answer_was_lost_is_carried_again(network):
    await network.connect("everything")
    original, lost = network.carry, []

    def flaky(name, packet):
        if "read_answer" in packet and not lost:
            lost.append(packet)
            return "offline", None
        return original(name, packet)
    network.bridge.carry = flaky
    assert "Summer" in (await network.ask({"action": "read", "path": "notes.txt"}))[0]["data"]["text"]
    assert lost


@pytest.mark.asyncio
async def test_a_reading_machine_is_polled_often_for_a_while(network, monkeypatch):
    bridge, polled = network.bridge, []
    await network.connect("everything")
    monkeypatch.setattr(bridge, "scan_peers", lambda only=None: polled.append(only) or asyncio.sleep(0))

    async def tick(later):
        monkeypatch.setattr(pm, "time", SimpleNamespace(monotonic=lambda: later))
        bridge.start()
        await asyncio.sleep(0.01)
    bridge.next, bridge.next_hot, bridge.hot = 1000, 0, {}
    await tick(990)
    assert polled == []
    bridge.hot = {"website": 1050}
    await tick(991)
    await tick(992)  # not yet two seconds
    await tick(993)
    await tick(1000)
    assert polled == [{"website"}, {"website"}, None]


@pytest.mark.asyncio
async def test_the_tool_is_offered_only_where_something_can_be_read(network):
    vm, seen = network.website, []
    original = vm.server.thread

    async def thread(cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        if not instructions.startswith("You name a chat."):  # the background title call is not a manager turn
            seen.append([tool["name"] for tool in dynamic_tools])
        return await original(cwd, instructions, thread_id, model, dynamic_tools)
    vm.server.thread = thread
    await network.connect()
    await network.ask()
    assert "can_read" not in json.dumps(vm.server.prompts[-1])
    network.main.messaging.set_stage(*network.edge, "wiki")
    await network.sync()
    await network.ask()
    assert [("project_read" in names) for names in seen] == [False, True]
    [row] = vm.server.prompts[-1]["context"]["connected_projects"]["projects"]
    assert row["stage"] == "Chat + Wiki" and row["can_read"] == ["Wiki"]
    # The Browser harness has only its own tools. What was read stays out of the event log.
    assert "project_read" not in {spec["name"] for spec in browser_agent.tools()}
    assert pm.tool_event({"tool": "project_read"}) and pm.tool_event({"item": {"name": "mcp__linko__project_read"}})
    assert not pm.tool_event({"tool": "wiki_note"})


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [True, False])
async def test_core_gives_the_tool_to_workers_that_can_message(world, monkeypatch, typed):  # noqa: F811
    """The same condition as project_message, and the worker's own workspace as the only place for a copy."""
    seen, calls = [], []

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        seen.append(([tool["name"] for tool in dynamic_tools or ()], self))
        self.cwd = cwd
        return "worker-thread"

    async def call(*args):
        calls.append(args)
        return {"data": "copied"}
    monkeypatch.setattr(ScriptedServer, "thread", thread)
    messaging = world.core.messaging = pm.Messaging(world.db, None, world.tasks, lambda: False, world.settings.data_dir)
    monkeypatch.setattr(messaging.reads, "call", call)
    world.db.set_setting("project_typed:root", typed)

    async def work(root, _prompt):
        if typed:
            handler = seen[-1][1].tool_handlers["worker-thread"]
            await handler({"tool": "project_read", "arguments": {"action": "copy"}})
            with pytest.raises(ValueError):
                await handler({"tool": "machine_shell", "arguments": {}})
        (root / "done.txt").write_text("done")
        commit(root, "add", "-A")
        commit(root, "commit", "-qm", "done")
        return "Added the banner."
    world.lab.actions = [work]
    task = world.tasks.add(world.project["id"], "Use the banner", chain_root="root")
    await run_next(world)
    assert seen[0][0] == (["project_message", "project_read"] if typed else [])
    if typed:
        [(project, _, arguments, task_id, workspace)] = calls
        assert (project, arguments, task_id) == (world.project["id"], {"action": "copy"}, task["id"])
        assert str(workspace) != str(world.app) and world.settings.data_dir in workspace.parents
