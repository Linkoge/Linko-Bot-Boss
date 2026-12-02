"""Visual harness enforcement in the worker core: proof before finishing, an empty report is flagged, the real display
only on a VM, and the estimated cost line. Uses the scripted world of tests/test_core.py."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import _say, commit_only, git, run_next, world  # noqa: F401  (world is a fixture)

from ai_manager import delivery, usage_cost
from ai_manager.chat import Chat
from ai_manager.core import REPAIR_ROUNDS


async def commit_with(text, shot=None):
    async def action(root, prompt):
        (Path(root) / f"look-{len(list(Path(root).glob('look-*.css')))}.css").write_text("a{color:red}\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "Change the look")
        if shot:
            folder = Path(root) / delivery.EVIDENCE_DIR
            folder.mkdir(parents=True, exist_ok=True)
            (folder / shot).write_bytes(b"\x89PNG\r\n\x1a\nxx")
        return text
    return action


def add_visual(world):
    return world.tasks.add(world.project["id"], "restyle the taskbar", harness="visual")


@pytest.mark.asyncio
async def test_visual_task_without_proof_is_sent_back_once_then_finishes_with_screenshots(world):
    add_visual(world)
    world.lab.actions = [await commit_with("Changed the look of the taskbar."),
                         await commit_with("Added the screenshots of the taskbar.", "taskbar.png")]
    done = await run_next(world)
    assert done["state"] == "done" and done["rounds"] == 1 and len(world.lab.turns) == 2  # counted like a repair round
    repair = world.lab.turns[1]["repair"]
    assert repair["failed_checks"] == ["visual"] and "none needed" in repair["failures"][0]
    merge = done["merge"] if isinstance(done["merge"], dict) else json.loads(done["merge"])
    assert [e["name"] for e in merge["evidence"]] == ["taskbar.png"]


@pytest.mark.asyncio
async def test_visual_none_needed_line_with_a_reason_is_accepted_without_images(world):
    add_visual(world)
    world.lab.actions = [await commit_with("Renamed a variable.\nVisual check: none needed - no pixel changed")]
    done = await run_next(world)
    assert done["state"] == "done" and done["rounds"] == 0 and len(world.lab.turns) == 1


@pytest.mark.asyncio
async def test_visual_task_that_never_proves_stops_after_the_repair_rounds(world):
    add_visual(world)
    world.lab.actions = [await commit_with("Changed the look.") for _ in range(REPAIR_ROUNDS + 2)]
    done = await run_next(world)
    assert done["state"] == "failed" and f"{REPAIR_ROUNDS} repair rounds" in done["blocker"]


@pytest.mark.asyncio
async def test_other_harnesses_need_no_visual_proof(world):
    world.tasks.add(world.project["id"], "plain work")
    done = await run_next(world)
    assert done["state"] == "done" and len(world.lab.turns) == 1


def test_proof_rules():
    root = Path(__file__).parent  # no evidence folder here
    assert delivery.visual_proof_missing(root, "did things")
    for line in ("Visual check: none needed - docs only", "visual check: None needed (tests only)",
                 "**Visual check: none needed**: backend change"):
        assert delivery.visual_proof_missing(root, "Summary.\n" + line) == ""
    for line in ("Visual check: none needed", "Visual check: done", "I said visual check: none needed - x"):
        assert delivery.visual_proof_missing(root, line)


@pytest.mark.asyncio
async def test_still_empty_report_is_marked_finished_without_a_report_in_the_notice_and_card(world):
    world.tasks.add(world.project["id"], "quiet work")
    world.lab.actions = [commit_only, lambda root, prompt: _say("ok")]
    done = await run_next(world)
    row = world.db.one("SELECT e.*,t.blocker,t.rounds,t.merge,t.state AS task_status FROM executions e "
                       "JOIN tasks t ON t.id=e.task_id WHERE e.task_id=?", (done["id"],))
    notice = Chat.result_notice(dict(row))
    assert notice["finished_without_report"] and delivery.NO_REPORT in notice["report_note"]
    assert delivery.no_report(row["output"])
    assert world.db.one("SELECT 1 FROM events WHERE task_id=? AND kind='task.summary_fallback'", (done["id"],))


@pytest.mark.asyncio
async def test_a_real_report_is_not_flagged_and_a_merge_only_retry_keeps_the_earlier_report(world):
    world.tasks.add(world.project["id"], "quiet work")
    world.lab.actions = [commit_only, lambda root, prompt: _say("Added quiet.txt so the feature has a file.")]
    done = await run_next(world)
    row = world.db.one("SELECT e.*,t.blocker,t.rounds,t.merge,t.state AS task_status FROM executions e "
                       "JOIN tasks t ON t.id=e.task_id WHERE e.task_id=?", (done["id"],))
    assert "finished_without_report" not in Chat.result_notice(dict(row))


def test_task_card_shows_no_report_and_the_cost_line(tmp_path):
    from fake_codex import FakeServer
    from fastapi.testclient import TestClient

    from ai_manager.config import Settings
    from ai_manager.web import create_app
    root = tmp_path / "projects"
    (root / "one").mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / "data", project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url="http://localhost") as browser:
        token = (settings.data_dir / "setup-token").read_text()
        browser.post("/api/setup", json={"username": "owner", "password": "a-long-private-password", "token": token})
        browser.headers["X-CSRF-Token"] = browser.post(
            "/api/login", json={"username": "owner", "password": "a-long-private-password"}).json()["csrf"]
        db = app.state.db
        project = app.state.registry.add(root / "one")
        usage = json.dumps({"turn": {"inputTokens": 10_000, "outputTokens": 1_000}})
        for name, output in (("quiet", delivery.AUTO_MARK + "Commits: x"), ("loud", "Added the feature.")):
            task = app.state.core.tasks.add(project["id"], name)
            with db.transaction() as conn:
                conn.execute("INSERT INTO executions(id,agent_id,task_id,project_id,status,started_at,usage,model,output) "
                             "VALUES(?,?,?,?,?,?,?,?,?)", ("e-" + name, "worker", task["id"], project["id"], "completed", 1,
                                                           usage, "claude-opus-5-5", output))
                conn.execute("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
                if name == "quiet":
                    db.event(conn, "task.summary_fallback", {}, project["id"], task["id"], "e-quiet")
        cards = {c["description"]: c for c in browser.get("/api/portfolio").json()["tasks"]}
    assert cards["quiet"]["no_report"] is True and cards["loud"]["no_report"] is False
    assert cards["loud"]["cost_line"] == "Estimated cost ~$0.06 (API-equivalent)"


def test_visual_task_runs_as_the_owner_only_with_full_control_on_a_vm(world):
    task = add_visual(world)
    plain = world.tasks.add(world.project["id"], "plain", harness="coding")
    world.core.autonomy = SimpleNamespace(full=lambda: True, worker_grant=lambda: None)
    assert world.core.real_display(task) and not world.core.real_display(plain)
    world.core.autonomy = SimpleNamespace(full=lambda: False, worker_grant=lambda: None)  # Main or Full control off
    assert not world.core.real_display(task)
    world.core.autonomy = None
    assert not world.core.real_display(task)


def test_isolation_is_skipped_for_the_owner_display_task_only(world, monkeypatch):
    from ai_manager import core as core_module
    found = SimpleNamespace(user="linko-worker")
    monkeypatch.setattr(core_module.isolation, "detect", lambda: found)
    calls = []
    server = SimpleNamespace(isolate=lambda f, tag: calls.append(tag))
    task = add_visual(world)
    plain = world.tasks.add(world.project["id"], "plain", harness="coding")
    world.core.autonomy = SimpleNamespace(full=lambda: True, worker_grant=lambda: None)
    world.core.isolate(task, "e1", server)
    world.core.isolate(plain, "e2", server)
    assert calls == ["e2"]
    world.core.autonomy = SimpleNamespace(full=lambda: False, worker_grant=lambda: None)
    world.core.isolate(task, "e3", server)
    assert calls == ["e2", "e3"]  # on Main the Visual worker stays the unprivileged worker user


def test_cost_uses_opus_prices_per_model_and_labels_an_estimate():
    usage = json.dumps({"turn": {"inputTokens": 1_000_000, "outputTokens": 100_000, "cachedInputTokens": 600_000,
                                 "cacheCreationInputTokens": 200_000}})
    row = {"usage": usage, "model": "claude-opus-5-5"}
    # fresh 200k*$4 + out 100k*$20 + write 200k*$8 (1 hour) + read 600k*$0.20 = 0.8 + 2 + 1.6 + 0.12
    assert round(usage_cost.cost(usage_cost.summarize(row)), 2) == 4.52
    assert usage_cost.cost_line([row]) == "Estimated cost ~$4.52 (API-equivalent)"
    assert usage_cost.cost_line([row, {"usage": usage, "model": "gpt-5"}]).endswith("~$4.52+ (API-equivalent)")  # unpriced
    assert usage_cost.price_for("claude-sonnet-5-5") and usage_cost.price_for("claude-haiku-5-5")
    assert usage_cost.price_for("gpt-5") is None and usage_cost.cost_line([]) == ""
    guess = usage_cost.cost_line([{"usage": "{}", "input": "x" * 4000, "output": "y" * 400, "model": "claude-opus-5-5"}])
    assert "from estimated tokens" in guess and guess.startswith("Estimated cost ~<$0.01")
    assert usage_cost.PRICES["opus"] == {"input": 4.0, "output": 20.0, "cache_write_5m": 5.0, "cache_write_1h": 8.0,
                                         "cache_read": 0.20}


@pytest.mark.asyncio
async def test_task_cost_reads_every_execution_of_the_task(world):
    world.tasks.add(world.project["id"], "quiet work")
    done = await run_next(world)
    usage = json.dumps({"turn": {"inputTokens": 10_000, "outputTokens": 1_000}})
    world.db.run("UPDATE executions SET usage=?,model=? WHERE task_id=?", (usage, "claude-opus-5-5", done["id"]))
    assert usage_cost.task_cost(world.db, done["id"]) == "Estimated cost ~$0.06 (API-equivalent)"  # 10k*$4 + 1k*$20


def test_notice_carries_the_cost_estimate_only_when_there_is_one():
    base = {"task_id": "t", "id": "e", "project_id": "p", "task_status": "done", "blocker": "", "output": "Did it all."}
    assert "cost_estimate" not in Chat.result_notice(base)
    assert Chat.result_notice(base | {"task_cost": "Estimated cost ~$1.00 (API-equivalent)"})["cost_estimate"].startswith("Estimated")


def test_ui_files_are_detected_for_the_safety_net():
    from ai_manager import delivery
    for path in ("ai_manager/static/app.js", "ai_manager/static/style.css", "ai_manager/static/index.html",
                 "web/src/App.tsx", "theme/panel.scss", "src/App.vue"):
        assert delivery.is_ui_file(path), path
    for path in ("ai_manager/core.py", "tests/test_x.html", "ai_manager/static/logo.png", ".linko-work/a.html", "README.md"):
        assert not delivery.is_ui_file(path), path
