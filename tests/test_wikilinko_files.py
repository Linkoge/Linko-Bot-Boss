import asyncio
import json
import os
import subprocess
import time

import pytest
from fake_codex import FakeServer
from test_web import sign_in
from test_wikilinko import decide, environment, latest_card, message, send, version

from ai_manager import browser_driver, taint, wiki_files
from ai_manager.codex import AppServer, CodexError
from ai_manager.db import Database
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.wikilinko import CHAT_TOOL, NOTE_TOOL


class WikiServer(FakeServer):
    operations = ()
    before_tools = None

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.tools = {tool["name"] for tool in dynamic_tools}
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)

    async def request(self, method, params, timeout=30):
        if method != "turn/start":
            return {}
        thread = params["threadId"]
        self.prompts.append(params["input"][0]["text"])
        self.results = []

        async def emit():
            if self.before_tools:
                self.before_tools()
            for operation in self.operations:
                arguments = {key: self.results[-1]["version"] if value == "CURRENT" else value
                             for key, value in operation.items()}
                try:
                    result = await self.tool_handlers[thread](
                        {"tool": CHAT_TOOL, "arguments": arguments, "turnId": "wiki-test"})
                except ValueError as error:
                    result = {"error": str(error)}
                self.results.append(result)
            self.queues[thread].put_nowait({
                "method": "turn/completed",
                "params": {"threadId": thread, "turn": {"id": "wiki-test", "status": "completed"}},
            })

        asyncio.create_task(emit())
        return {"turn": {"id": "wiki-test"}}


@pytest.fixture
def writable_world(tmp_path):
    for session in environment(tmp_path, server=WikiServer):
        session[-1].mkdir()
        yield session


def finished(app, execution_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        row = app.state.db.one("SELECT status,error,finished_at FROM executions WHERE id=?", (execution_id,))
        if row["finished_at"] is not None:
            assert row["status"] == "completed", row
            return
        time.sleep(0.01)
    pytest.fail("Manager response did not finish")


def natural(world, content, *operations, **extra):
    app = world[1]
    server = app.state.chat.server
    server.operations = operations
    receipt = send(world, content, **extra)
    finished(app, receipt["execution_id"])
    return server


@pytest.mark.parametrize("configured", [True, False], ids=["legacy-configured", "automatic"])
def test_codex_manager_serializes_a_consistent_dynamic_tool_list(tmp_path, configured):
    requests = []

    class StrictCodexServer(FakeServer):
        thread = AppServer.thread

        def __init__(self, settings):
            super().__init__(settings)
            self.process.returncode = None
            self.process.stdin = self

        async def request(self, method, params, timeout=30):
            if method in {"thread/start", "thread/resume"}:
                return await AppServer.request(self, method, params, timeout)
            return await super().request(method, params, timeout)

        def write(self, data):
            request = json.loads(data)
            requests.append(request)
            pending = self.pending[request["id"]]
            params = request["params"]
            if request["method"] == "thread/start":
                formats = {"type" in tool for tool in params["dynamicTools"]}
                if len(formats) > 1:
                    pending.set_exception(CodexError("dynamic tools must use either canonical or legacy format consistently"))
                    return
            pending.set_result({"thread": {"id": params.get("threadId", "wiki-thread")}})

        async def drain(self):
            pass

    for world in environment(tmp_path, configured=configured, server=StrictCodexServer):
        client, app, settings, *_ = world
        sign_in(client, app, settings)
        for content in ("Find my hiring notes.", "Summarize the results."):
            receipt = send(world, content)
            finished(app, receipt["execution_id"])

    assert [request["method"] for request in requests] == ["thread/start", "thread/resume"]
    expected = [MANAGER_TOOL, {**NOTE_TOOL, "type": "function"}]
    assert requests[0]["params"]["dynamicTools"] == expected
    assert requests[1]["params"]["threadId"] == "wiki-thread"
    assert "dynamicTools" not in requests[1]["params"]


def test_natural_owner_chat_updates_markdown_and_restores_history(writable_world):
    client, app, settings, project, _, folder = writable_world
    sign_in(client, app, settings)
    note = folder / "handbook.md"
    note.write_text("# Hiring\nInterview in pairs.\n", encoding="utf-8")
    read = {"operation": "read", "path": note.name}
    server = natural(writable_world, "Please add a reminder to take notes to handbook.md.", read,
                     {"operation": "append", "path": note.name, "version": "CURRENT", "content": "Take notes.\n"})
    original = server.results[0]["version"]
    assert CHAT_TOOL in server.tools
    assert server.results[1]["status"].startswith("WikiLinko saved version")
    assert note.read_text() == "# Hiring\nInterview in pairs.\nTake notes.\n"
    assert not app.state.db.all("SELECT * FROM tasks")
    assert not app.state.db.all("SELECT * FROM wiki_pending")
    assert "Interview in pairs." not in str(server.results)
    assert "Interview in pairs." not in str(app.state.chat.history(project))

    server = natural(writable_world, "In handbook.md, add a paragraph after 'Interview in pairs.'.", read,
                     {"operation": "insert", "path": note.name, "version": "CURRENT",
                      "anchor": "Interview in pairs.", "content": "\nUse the scorecard."})
    assert "Use the scorecard.\nTake notes." in note.read_text()
    edited = server.results[1]["status"].split("`")[1]

    natural(writable_world, "Please restore the first version of handbook.md.",
            {"operation": "restore", "path": note.name, "version": edited, "target": original})
    card = latest_card(writable_world)
    assert "Take notes." in note.read_text()
    assert decide(writable_world, card, True)["status"] == "done"
    assert note.read_text() == "# Hiring\nInterview in pairs.\n"
    send(writable_world, f"/wiki read handbook.md {edited}")
    assert "Use the scorecard." in message(writable_world)


def test_file_approval_is_single_use_and_bound_to_external_state(writable_world):
    client, app, settings, _, _, folder = writable_world
    sign_in(client, app, settings)
    note = folder / "handbook.md"
    natural(writable_world, "Create handbook.md with a hiring checklist.",
            {"operation": "create", "path": note.name, "content": "Hiring checklist\n"})
    assert note.read_text() == "Hiring checklist\n"
    first = version(writable_world, note.name)
    natural(writable_world, "Replace handbook.md with the new summary.",
            {"operation": "update", "path": note.name, "version": first, "content": "New summary\n"})
    replacement = latest_card(writable_world)
    assert note.read_text() == "Hiring checklist\n"
    note.write_text("An external edit\n", encoding="utf-8")
    assert "version changed" in decide(writable_world, replacement, True)["error"]
    assert note.read_text() == "An external edit\n"
    current = version(writable_world, note.name)
    natural(writable_world, "Delete handbook.md.",
            {"operation": "archive", "path": note.name, "version": current})
    deletion = latest_card(writable_world)
    assert note.exists()
    assert decide(writable_world, deletion, True)["status"] == "done"
    assert not note.exists()
    decide(writable_world, deletion, True, 400)
    archived = version(writable_world, note.name)
    natural(writable_world, "Restore the last edit to handbook.md.",
            {"operation": "restore", "path": note.name, "version": archived, "target": current})
    assert note.read_text() == "An external edit\n"
    assert not app.state.db.all("SELECT * FROM wiki_file_pending")


def test_writes_refuse_read_only_browser_internal_tainted_and_ambiguous_requests(tmp_path):
    def legacy(settings, project, project_path):
        seed = project_path / "linko-files"
        seed.mkdir()
        (seed / "handbook.md").write_text("Existing")

    for world in environment(tmp_path, configured=True, server=WikiServer, before_start=legacy):
        client, app, settings, project, _, folder = world
        sign_in(client, app, settings)
        read = {"operation": "read", "path": "handbook.md"}
        append = {"operation": "append", "path": "handbook.md", "version": "CURRENT", "content": "Extra"}
        server = natural(world, "Append to handbook.md.", read, append)
        assert "read-only" in server.results[1]["error"]
        assert (folder / "handbook.md").read_text() == "Existing"

        operation = {"operation": "create", "path": "new.md", "content": "New"}
        server = natural(world, "Write a new note.", operation)
        assert "name the Markdown path" in server.results[0]["error"]

        server.operations = (operation,)
        started = client.post("/api/chat", json={"project_id": project, "content": "Create new.md."},
                              headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"}).json()
        finished(app, started["execution_id"])
        assert CHAT_TOOL not in server.tools
        assert "Unknown manager action" in server.results[0]["error"]

        async def internal():
            return await app.state.chat.submit(project, "Create new.md.")
        started = client.portal.call(internal)
        finished(app, started["execution_id"])
        assert CHAT_TOOL not in server.tools
        assert "Unknown manager action" in server.results[0]["error"]

        def taint_active_turn():
            active = app.state.db.one("SELECT id FROM executions WHERE status='running'")
            taint.mark_turn(app.state.db, active["id"], "untrusted", project)
        server.before_tools = taint_active_turn
        server = natural(world, "Create new.md.", operation)
        assert "direct owner message" in server.results[0]["error"]
        assert not (folder / "new.md").exists()


def test_file_publication_retains_external_edit_racing_atomic_rename(writable_world, monkeypatch):
    client, app, settings, _, _, folder = writable_world
    sign_in(client, app, settings)
    note = folder / "handbook.md"
    note.write_text("Original\n")
    initial = version(writable_world, note.name)
    rename = wiki_files.rename

    def race(source_dir, source, dest_dir, dest, flags):
        if dest == note.name:
            arrival = folder / "incoming.md"
            arrival.write_text("Concurrent external edit\n")
            os.replace(arrival, note)
        rename(source_dir, source, dest_dir, dest, flags)

    monkeypatch.setattr(wiki_files, "rename", race)
    send(writable_world, f"/wiki append {note.name} {initial}\nNew paragraph.")
    assert "external edit during publication" in message(writable_world)
    assert note.read_text() == "Original\nNew paragraph."
    saved = app.state.db.one("SELECT version FROM wiki_versions WHERE content='Concurrent external edit\n'")
    send(writable_world, f"/wiki read {note.name} {saved['version']}")
    assert "Concurrent external edit" in message(writable_world)


def test_edit_on_displaced_open_inode_stays_recoverable(writable_world):
    client, app, settings, _, _, folder = writable_world
    sign_in(client, app, settings)
    note = folder / "handbook.md"
    note.write_text("Original\n")
    initial = version(writable_world, note.name)
    with note.open("a") as editor:
        send(writable_world, f"/wiki append {note.name} {initial}\nPublished.")
        published = message(writable_world).split("`")[1]
        editor.write("A late external edit.\n")
    assert note.read_text() == "Original\nPublished."
    assert (folder / ".wikilinko" / published).read_text() == "Original\nA late external edit.\n"


def test_publication_rechecks_scope_after_recording_intent(writable_world, monkeypatch):
    client, app, settings, project, _, folder = writable_world
    sign_in(client, app, settings)
    files = app.state.chat.wiki.files
    pending = files.pending

    def archive_project(conn, key):
        plan = pending(conn, key)
        if plan:
            conn.execute("UPDATE projects SET status='archived' WHERE id=?", (project,))
        return plan

    monkeypatch.setattr(files, "pending", archive_project)
    send(writable_world, "/wiki create handbook.md\nPrepared content")
    assert "active or paused project" in message(writable_world)
    assert not (folder / "handbook.md").exists()
    assert not app.state.db.all("SELECT * FROM wiki_file_pending")


@pytest.mark.parametrize("published", [False, True])
def test_interrupted_publication_recovers_without_replaying_rename(writable_world, monkeypatch, published):
    client, app, settings, _, _, folder = writable_world
    sign_in(client, app, settings)
    note = folder / "handbook.md"
    note.write_text("Original\n")
    initial = version(writable_world, note.name)
    send(writable_world, f"/wiki archive {note.name} {initial}")
    card = latest_card(writable_world)
    rename = wiki_files.rename
    calls = []

    def interrupted(*arguments):
        calls.append(arguments)
        if published:
            rename(*arguments)
        raise RuntimeError("simulated interruption")

    monkeypatch.setattr(wiki_files, "rename", interrupted)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        decide(writable_world, card, True)
    assert len(app.state.db.all("SELECT * FROM wiki_file_pending")) == 1
    recovered = version(writable_world, note.name)
    assert len(calls) == 1
    assert (recovered != initial) is published
    assert note.exists() is not published
    assert latest_card(writable_world)["status"] == ("done" if published else "failed")
    assert not app.state.db.all("SELECT * FROM wiki_file_pending")


def test_file_scope_rejects_links_and_records_external_edits(writable_world, tmp_path):
    client, app, settings, _, _, folder = writable_world
    sign_in(client, app, settings)
    outside = tmp_path / "outside.md"
    outside.write_text("Outside")
    (folder / "symlink.md").symlink_to(outside)
    os.link(outside, folder / "hardlink.md")
    for path in ("symlink.md", "hardlink.md", "../outside.md"):
        send(writable_world, f"/wiki create {path}\nUnsafe", 409)
    assert outside.read_text() == "Outside"

    send(writable_world, "/wiki create handbook.md\nSaved")
    note = folder / "handbook.md"
    note.write_text("External")
    current = version(writable_world, note.name)
    assert "External" in message(writable_world)
    send(writable_world, f"/wiki append {note.name} {current}\nWrite")
    assert note.read_text() == "External\nWrite"


def test_migrates_legacy_files_overlays_and_collisions_once_across_reload(tmp_path):
    original, overlay, archived = "a" * 32, "b" * 32, "c" * 32

    def legacy(settings, project, project_path):
        root = project_path / "linko-files"
        root.mkdir()
        (root / "guide.md").write_text("Legacy source")
        (root / "meeting.md").write_text("Protected source")
        (root / "notes.csv").write_text("Unrelated data")
        (root / "AGENTS.md").write_text("Unrelated instructions")
        canonical = project_path / "WikiLinko"
        canonical.mkdir()
        (canonical / "guide.md").write_text("Existing canonical file")
        with Database(settings.db_path).transaction() as conn:
            conn.executemany("INSERT INTO wiki_versions VALUES(?,?,?,?,?,?,?,?,?)", [
                (project, str(root), "guide.md", 0, original, "Legacy source", 0, "source", 1),
                (project, str(root), "guide.md", 1, overlay, "Legacy overlay", 0, "append", 2),
                (project, str(root), "retired.md", 1, archived, "Archived body", 1, "archive", 3),
                (project, str(root), "extra.md", 1, "d" * 32, "SQLite-only note", 0, "create", 4),
            ])

    for world in environment(tmp_path, configured=True, before_start=legacy, server=WikiServer):
        client, app, settings, project, _, folder = world
        sign_in(client, app, settings)
        first = version(world, "guide.md")
        assert "Existing canonical file" in message(world)
        for saved, content in [(original, "Legacy source"), (overlay, "Legacy overlay")]:
            send(world, f"/wiki read guide.md {saved}")
            assert content in message(world)
        assert version(world, "retired.md") == archived
        assert "(archived)" in message(world)
        assert not (folder / "retired.md").exists()
        assert (folder / "extra.md").read_text() == "SQLite-only note"
        assert (folder / "meeting.md").read_text() == "Protected source"
        assert not (folder / "notes.csv").exists() and not (folder / "AGENTS.md").exists()
        legacy_root = folder.with_name("linko-files")
        assert (legacy_root / "guide.md").read_text() == "Legacy source"
        assert (legacy_root / "notes.csv").read_text() == "Unrelated data"
        assert {row["root"] for row in app.state.db.all("SELECT root FROM wiki_versions")} == {str(folder)}
        natural(world, "Take a hiring note in hiring.md.",
                {"operation": "create", "path": "hiring.md", "content": "Keep interview notes."})
        history = app.state.db.all("SELECT * FROM wiki_versions ORDER BY path,generation")
        (legacy_root / "guide.md").write_text("Legacy copy edited after migration")

    for world in environment(tmp_path, server=WikiServer):
        client, app, _, project, _, folder = world
        response = client.post("/api/login", json={"username": "owner", "password": "a-long-private-password"})
        assert response.status_code == 200
        client.headers["X-CSRF-Token"] = response.json()["csrf"]
        assert version(world, "guide.md") == first
        assert app.state.db.all("SELECT * FROM wiki_versions ORDER BY path,generation") == history
        send(world, f"/wiki append guide.md {first}\nCannot edit a protected note", 409)
        natural(world, "Find my interview notes.", {"operation": "search", "query": "interview notes"})
        assert "hiring.md" in message(world)
        natural(world, "Read hiring.md.", {"operation": "read", "path": "hiring.md"})
        assert "Keep interview notes." in message(world)
        assert not app.state.db.all("SELECT * FROM tasks WHERE project_id=?", (project,))


def test_recovers_pending_legacy_file_edit_before_migrating(writable_world, monkeypatch):
    client, app, settings, project, _, folder = writable_world
    sign_in(client, app, settings)
    send(writable_world, "/wiki create guide.md\nOriginal")
    original = version(writable_world, "guide.md")
    rename = wiki_files.rename

    def interrupt(*args):
        rename(*args)
        raise RuntimeError("interrupted after publication")

    with monkeypatch.context() as patch:
        patch.setattr(wiki_files, "rename", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after publication"):
            send(writable_world, f"/wiki append guide.md {original}\nLegacy edit")
    # Represent a pre-upgrade file store and the durable intent left by its old process.
    legacy = folder.with_name("linko-files")
    folder.rename(legacy)
    with app.state.db.transaction() as conn:
        conn.execute("INSERT INTO wiki_file_roots VALUES(?,?)", (project, str(legacy)))
        for table in ("wiki_versions", "wiki_file_heads", "wiki_file_pending"):
            conn.execute(f"UPDATE {table} SET root=? WHERE root=?", (str(legacy), str(folder)))
        conn.execute("DELETE FROM wiki_file_roots WHERE root=?", (str(folder),))
        conn.execute("DELETE FROM settings WHERE key=?", ("wiki_migration:" + project,))
    app.state.chat.wiki.directories[project] = legacy.name
    app.state.chat.wiki.writable[project] = legacy.name
    current = version(writable_world, "guide.md")
    assert current != original
    assert (folder / "guide.md").read_text() == "Original\nLegacy edit"
    assert (legacy / "guide.md").read_text() == "Original\nLegacy edit"
    assert not app.state.db.all("SELECT * FROM wiki_file_pending")
    send(writable_world, f"/wiki read guide.md {original}")
    assert "Original" in message(writable_world)
    send(writable_world, f"/wiki append guide.md {current}\nCanonical edit")
    assert (folder / "guide.md").read_text().endswith("Canonical edit")
    assert (legacy / "guide.md").read_text().endswith("Legacy edit")


def test_git_projects_keep_wiki_notes_private_and_tracked_files_read_only(tmp_path):
    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                               *args], capture_output=True, text=True, check=True, timeout=15).stdout

    for world in environment(tmp_path):
        client, app, settings, _, _, folder = world
        sign_in(client, app, settings)
        git(folder.parent, "init", "-q")
        send(world, '/wiki create "team/Café notes.md"\nPrivate')
        git(folder.parent, "add", "-A")
        assert not git(folder.parent, "ls-files")
        assert (folder / "team/Café notes.md").read_text() == "Private"
        (folder / "tracked.md").write_text("Tracked")
        git(folder.parent, "add", "-f", "WikiLinko/tracked.md")
        tracked = version(world, "tracked.md")
        error = send(world, f"/wiki append tracked.md {tracked}\nNo publication", 409)
        assert "Git-ignored" in error["detail"]
        assert (folder / "tracked.md").read_text() == "Tracked"
        ancestor = folder / "folder"
        ancestor.write_text("Tracked file at a directory path")
        git(folder.parent, "add", "-f", "WikiLinko/folder")
        ancestor.unlink()
        ancestor.mkdir()
        send(world, "/wiki create folder/new.md\nPrivate", 409)
        assert not (ancestor / "new.md").exists()
        # Keep owner-authored ignore rules and refuse a target they leave publishable.
        ignore = folder / ".gitignore"
        ignore.write_text("/.wikilinko/\n")
        send(world, "/wiki create unignored.md\nPrivate", 409)
        assert ignore.read_text() == "/.wikilinko/\n"
        assert not (folder / "unignored.md").exists()
        ignore.write_text("*.md\n/.wikilinko/candidate\n")
        send(world, "/wiki create unsafe-recovery.md\nPrivate", 409)
        assert not (folder / "unsafe-recovery.md").exists()
