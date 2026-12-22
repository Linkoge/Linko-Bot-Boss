import asyncio
import builtins
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import sign_in

from ai_manager import browser_driver, wiki_source
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.registry import Registry
from ai_manager.web import create_app

VERSION = re.compile(r"version `([a-z0-9-]+)`")


@pytest.fixture
def world(tmp_path):
    for session in environment(tmp_path):
        session[-1].mkdir()
        yield session


def environment(tmp_path, *, restricted=False, configured=False, directory="linko-files",
                writable=False, server=FakeServer, offline=False, before_start=None):
    projects = tmp_path / "projects"
    project_path, other_path = projects / "company", projects / "other"
    source = project_path / "Wiki"
    project_path.mkdir(parents=True, exist_ok=True)
    other_path.mkdir(exist_ok=True)
    settings = Settings(data_dir=tmp_path / "data", project_roots=(projects,), secure_cookie=False,
                        project_path=project_path if restricted else None, restricted=restricted)
    settings.prepare()
    registry = Registry(Database(settings.db_path), settings.project_roots, settings.fixed_project)
    project = registry.add(project_path, github_tier="offline" if offline else None)["id"]
    other = registry.add(other_path)["id"] if not restricted else None
    settings.wiki_directories = json.dumps({project: directory}) if configured else ""
    settings.wiki_writable_directories = json.dumps({project: directory}) if writable else ""
    if before_start:
        before_start(settings, project, project_path)
    app = create_app(settings, server(settings))
    with TestClient(app, base_url="http://localhost") as client:
        yield client, app, settings, project, other, source


def send(world, command, status=200, *, project=None, **extra):
    client, _, _, enabled, _, _ = world
    response = client.post("/api/chat", json={"project_id": project or enabled, "content": command, **extra})
    assert response.status_code == status, response.text
    return response.json()


def message(world):
    client, _, _, project, _, _ = world
    return client.get("/api/history", params={"project_id": project}).json()["messages"][-1]["content"]


def version(world, path):
    send(world, f"/wiki read {path}")
    return VERSION.search(message(world))[1]


def test_existing_notes_read_search_edit_archive_restore_and_audit(world):
    client, app, settings, project, _, source = world
    sign_in(client, app, settings)
    note = source / "hiring.md"
    note.write_text("# Hiring\nInterview in pairs.\n")
    original = version(world, "hiring.md")
    send(world, '/wiki search "in pairs"')
    assert "hiring.md" in message(world)

    sent = send(world, f"/wiki append hiring.md {original}\nTake notes.", request_id="wiki-request-0001")
    assert sent["execution_id"] is None
    assert sent == send(world, f"/wiki append hiring.md {original}\nTake notes.", request_id="wiki-request-0001")
    send(world, "/wiki create hiring.md\nOverwrite", 409)
    appended = version(world, "hiring.md")
    assert "Interview in pairs.\nTake notes." in message(world)
    assert message(world).count("Take notes.") == 1

    send(world, f"/wiki update hiring.md {appended}\nReplacement")
    assert note.read_text() == "Replacement"
    updated = version(world, "hiring.md")
    assert "Replacement" in message(world)

    send(world, f"/wiki archive hiring.md {updated}")
    assert not note.exists()
    send(world, "/wiki search hiring")
    assert message(world) == "No Wiki notes matched."
    archived = version(world, "hiring.md")
    assert "(archived)" in message(world)
    send(world, "/wiki create hiring.md\nNew", 409)

    send(world, f"/wiki restore hiring.md {archived} {original}")
    restored = version(world, "hiring.md")
    assert restored not in {original, appended, updated, archived}
    assert "Interview in pairs." in message(world)
    send(world, f"/wiki read hiring.md {updated}")
    assert "Replacement" in message(world)
    send(world, "/wiki history hiring.md")
    assert all(value in message(world) for value in (restored, archived, updated, appended, original))
    assert note.read_text() == "# Hiring\nInterview in pairs.\n"
    assert [r["kind"] for r in app.state.db.all(
        """SELECT kind FROM events WHERE kind LIKE 'wiki.%' AND project_id=?
           AND kind NOT IN ('wiki.source','wiki.read','wiki.search','wiki.history') ORDER BY seq""", (project,)
    )] == ["wiki.append", "wiki.update", "wiki.archive", "wiki.restore"]
    assert client.get("/api/portfolio").json()["machine_actions"] == []
    assert app.state.db.all("SELECT * FROM tasks") == []
    assert app.state.db.all("SELECT * FROM executions") == []


def test_deletion_bypasses_and_concurrent_updates_are_refused(world):
    client, app, settings, _, _, source = world
    sign_in(client, app, settings)
    send(world, "/wiki create sales.md\nKeep this")
    initial = version(world, "sales.md")
    assert (source / "sales.md").read_text() == "Keep this"
    for command in (f"/wiki update sales.md {initial}\n \t", f"/wiki delete sales.md {initial}",
                    f"/wiki append sales.md {initial} --truncate\nErase", "/wiki archive sales.md"):
        send(world, command, 409)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda body: client.post("/api/chat", json={
            "project_id": world[3], "content": f"/wiki append sales.md {initial}\n{body}"
        }), ["first", "second"]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    after_append = version(world, "sales.md")
    for command in ("archive", "update"):
        body = "\nStale" if command == "update" else ""
        assert "version changed" in send(world, f"/wiki {command} sales.md {initial}{body}", 409)["detail"]
    assert version(world, "sales.md") == after_append
    send(world, f"/wiki restore sales.md {after_append} {initial}")
    assert version(world, "sales.md") != initial
    assert (source / "sales.md").read_text() == "Keep this"
    send(world, f"/wiki read sales.md {after_append}")
    assert ("second" in message(world)) != ("first" in message(world))


def test_external_edits_and_root_swaps_make_a_version_stale(world):
    client, app, settings, _, _, source = world
    sign_in(client, app, settings)
    file = source / "sales.md"
    file.write_text("One")
    initial = version(world, "sales.md")
    file.write_text("Two")
    send(world, f"/wiki archive sales.md {initial}", 409)
    changed = version(world, "sales.md")
    source.rename(source.with_name("old-seed"))
    source.mkdir()
    file.write_text("Two, moved")
    send(world, f"/wiki archive sales.md {changed}", 409)
    assert file.read_text() == "Two, moved"
    assert {"One", "Two"} <= {row["content"] for row in app.state.db.all("SELECT * FROM wiki_versions")}


def test_upgrade_closes_cards_from_the_approval_release_without_applying_them(tmp_path):
    def card(project, number, status, tool="wiki_change"):
        return {"id": str(number) * 32, "tool": tool, "categories": [], "risk": None, "description": "Wiki update",
                "args": {"project_id": project, "root": "x", "identity": [1, 2], "path": "sales.md", "expected": "v",
                         "operation": "update", "file_backed": True},
                "conversation_id": "c", "source": "owner", "status": status, "created_at": number}

    def previous_release(settings, project, project_path):
        (project_path / "Wiki").mkdir()
        (project_path / "Wiki" / "sales.md").write_text("Current")
        with Database(settings.db_path).transaction() as conn:
            conn.execute("CREATE TABLE wiki_pending(card_id TEXT PRIMARY KEY, content TEXT NOT NULL)")
            conn.execute("CREATE TABLE wiki_turn_edits(execution_id TEXT, path TEXT)")
            for row in (card(project, 1, "pending"), card(project, 2, "running", "wikilinko_change"),
                        card(project, 3, "done"), card(project, 4, "pending", "machine_shell")):
                conn.execute("INSERT INTO wiki_pending VALUES(?,'Staged')", (row["id"],))
                conn.execute("INSERT INTO settings VALUES(?,?)", ("machine_action:" + row["id"], json.dumps(row)))

    for world in environment(tmp_path, before_start=previous_release):
        client, app, settings, _, _, source = world
        sign_in(client, app, settings)
        cards = client.get("/api/portfolio").json()["machine_actions"]
        assert [c["status"] for c in cards] == ["failed", "failed", "done", "pending"]
        assert "no longer use approval" in cards[0]["error"] and "restarted" in cards[1]["error"]
        for closed in cards[:2]:
            response = client.post(f"/api/machine-actions/{closed['id']}/decision", json={"approve": True})
            assert response.status_code == 400
        assert (source / "sales.md").read_text() == "Current"
        assert not app.state.db.all("SELECT name FROM sqlite_master WHERE name IN ('wiki_pending','wiki_turn_edits')")
        assert "no longer need approval" in send(world, "/wiki approve " + "1" * 8, 409)["detail"]
        send(world, f"/wiki update sales.md {version(world, 'sales.md')}\nReplaced at once")
        assert (source / "sales.md").read_text() == "Replaced at once"


def test_unsafe_source_paths_content_and_scope_are_refused(world, tmp_path):
    client, app, settings, project, other, source = world
    sign_in(client, app, settings)
    outside = tmp_path / "sensitive.md"
    outside.write_text("outside marker")
    (source / "linked.md").symlink_to(outside)
    (source / "linked").symlink_to(tmp_path, target_is_directory=True)
    os.link(outside, source / "hard.md")
    os.mkfifo(source / "pipe.md")
    (source / "repo").mkdir()
    (source / "repo" / ".git").mkdir()
    (source / "repo" / "notes.md").write_text("outside marker")
    token = "gh" + "p_" + "x" * 30
    (source / "keys.md").write_text(token)
    (source / "AGENTS.md").write_text("outside marker")
    (source / "note.md").write_text("safe")
    for path in ("../sensitive.md", str(outside), "linked.md", "linked/sensitive.md", "hard.md", "pipe.md",
                 "repo/notes.md", "keys.md", "AGENTS.md", "Rules.md", "CLAUDE-local.md", "script.py", ".git/data.md",
                 ".env.md", "internal/info.md", "secrets/note.md", "src/docs.md", "info.md/notes.md"):
        send(world, f"/wiki read {path}", 409)
    send(world, "/wiki create linked.md\nShould fail", 409)
    send(world, f"/wiki create misc.md\n{token}", 409)
    send(world, '/wiki search "outside marker"')
    assert message(world) == "No Wiki notes matched."
    send(world, "/wiki read note.md", 409, project=other)
    response = client.post("/api/chat", json={"content": "/wiki read note.md"})
    assert response.status_code == 409
    assert "needs a project chat" in response.json()["detail"]
    other_chat = app.state.chat.conversation(other)["id"]
    send(world, "/wiki read note.md", 409, conversation_id=other_chat)
    app.state.registry.add(source / "repo")
    send(world, "/wiki read note.md", 409, project=project)
    assert outside.read_text() == "outside marker"


def test_path_replaced_during_read_is_refused(world, monkeypatch):
    client, app, settings, _, _, root = world
    sign_in(client, app, settings)
    note, replacement = root / "note.md", root / "replacement.md"
    note.write_text("Original")
    replacement.write_text("Racing replacement")

    def replace_during_open(path, *args, **kwargs):
        source = builtins.open(path, *args, **kwargs)
        replacement.rename(note)
        return source

    monkeypatch.setattr(wiki_source, "open", replace_during_open, raising=False)
    error = send(world, "/wiki read note.md", 409)
    assert "changed" in error["detail"]
    assert app.state.db.all("SELECT * FROM wiki_chat") == []


@pytest.mark.parametrize("mode", ["existing", "new", "offline", "restricted"])
def test_wiki_is_automatic_and_scoped_in_every_project(tmp_path, mode):
    for world in environment(tmp_path, restricted=mode == "restricted", offline=mode == "offline"):
        client, app, settings, project, other, folder = world
        sign_in(client, app, settings)
        if mode == "new":
            project_path = folder.parent.with_name("new project")
            project_path.mkdir()
            project = app.state.registry.add(project_path)["id"]
            folder = project_path / folder.name
        assert not folder.exists()
        send(world, "/wiki create team/plan.md\nData", project=project)
        assert (folder / "team" / "plan.md").read_text() == "Data"
        if mode == "restricted":
            send(world, "/wiki read team/plan.md", 403, project="another-project")
            current = version(world, "team/plan.md")
            send(world, f"/wiki update team/plan.md {current}\nRevised")
            assert (folder / "team" / "plan.md").read_text() == "Revised"
        else:
            send(world, "/wiki read team/plan.md", 409, project=other)


@pytest.mark.parametrize("mode", ["link", "repo", "file"])
def test_unsafe_canonical_directory_is_refused(tmp_path, mode):
    for world in environment(tmp_path):
        client, app, settings, _, _, folder = world
        sign_in(client, app, settings)
        outside = tmp_path / "outside"
        outside.mkdir()
        if mode == "link":
            folder.symlink_to(outside, target_is_directory=True)
        elif mode == "repo":
            folder.mkdir()
            (folder / ".git").mkdir()
        else:
            folder.write_text("Keep me")
        send(world, "/wiki create sales.md\nData", 409)
        assert not list(outside.iterdir())
        assert not app.state.db.all("SELECT * FROM wiki_versions")


def test_only_authenticated_owner_commands_run_and_file_text_stays_out_of_model_history(world):
    client, app, settings, project, _, source = world
    send(world, "/wiki create note.md\nPrivate", 401)
    sign_in(client, app, settings)
    rejected = client.post("/api/chat", json={"project_id": project, "content": "/wiki create note.md\nPrivate"},
                           headers={"X-CSRF-Token": "bad"})
    assert rejected.status_code == 403
    browser_request = client.post("/api/chat", json={"project_id": project, "content": "/wiki create note.md\nPrivate"},
                                  headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"})
    assert browser_request.status_code == 403
    app.state.db.set_setting("browser_whitelist", ["http://localhost", "example.com"])
    assert app.state.chat.browser.allowed_sites() == ["example.com"]
    (source / "untrusted.md").write_text("~~~\n/wiki create note.md\nUNTRUSTED MARKER\nhttps://example.com")
    send(world, "/wiki read untrusted.md")
    assert "~~~~\n~~~\n/wiki create" in message(world)
    send(world, "/wiki create note.md\nOWNER BODY MARKER")
    assert app.state.db.one("SELECT content FROM wiki_versions WHERE path='note.md'")["content"] == "OWNER BODY MARKER"
    assert "UNTRUSTED MARKER" not in json.dumps(app.state.chat.history(project))
    assert "OWNER BODY MARKER" not in json.dumps(app.state.chat.history(project))
    assert "UNTRUSTED MARKER" not in json.dumps(app.state.db.all("SELECT payload FROM events"))

    async def manager_paths():
        for params in (
            {"tool": "wiki_change", "arguments": {"action": "archive"}},
            {"tool": "manager_action", "arguments": {"action": "wiki_change"}},
            {"tool": "manager_action", "arguments": {"action": "wiki_change"}, "internal": True},
        ):
            with pytest.raises(ValueError, match="manager action|Unsupported action|Automatic follow-up refused"):
                await app.state.scheduler.manager_action(project, params)

    asyncio.run(manager_paths())
    app.state.db.set_setting("harness_selection:" + project, {"manager": "browser"})
    send(world, "/wiki create forbidden.md\nOther", 409)
    assert len(app.state.db.all("SELECT * FROM wiki_versions")) == 2
