"""Assert the prompt and native thread sent to the manager provider."""
# ruff: noqa: F811 -- pytest fixtures are imported by name
import asyncio
import json
import time

import pytest
from test_chat_compaction import seed, settle, system  # noqa: F401
from test_provider_switching import providers
from test_web import client, sign_in  # noqa: F401

from ai_manager import browser_driver, confirm, model_settings, taint
from ai_manager.chat import REPLAY_BYTES, Chat
from ai_manager.chat_memory import set_keep_tick
from ai_manager.core import Tasks
from ai_manager.db import Database


async def send(chat, project, text, **kwargs):
    receipt = await chat.submit(project, text, **kwargs)
    execution = receipt["execution_id"]
    await asyncio.gather(*list(chat.jobs.values()))
    run = chat.db.one("SELECT status,thread_id,error FROM executions WHERE id=?", (execution,))
    assert run["status"] == "completed", run
    return execution, run["thread_id"], json.loads(chat.server.prompts[-1])


def test_context_choice_has_owner_scope_and_fixed_values(client):
    browser, app, settings = client
    conversation = app.state.chat.conversation()["id"]
    body = {"conversation_id": conversation, "choice": 30}
    assert browser.put("/api/chat/context", json=body).status_code == 401
    sign_in(browser, app, settings)
    assert browser.put("/api/chat/context", json={**body, "choice": 50}).status_code == 422
    assert browser.put("/api/chat/context", json=body,
                       headers={browser_driver.BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
    assert browser.put("/api/chat/context", json=body).json() == {"context_choice": 30}
    assert browser.get("/api/history").json()["context_choice"] == 30


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_provider_receives_a_fresh_thread_every_numbered_turn(system, provider):
    db, _, chat, settings = system
    chat.server = server = providers(settings)
    model_settings.update_default(db, 0, provider)
    backend = server.backend(provider)
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("user", f"history {i}") for i in range(25)])
    for choice in ("full", 20, 20, "full", "full"):
        chat.set_context_choice(None, conversation, choice)
        receipt = await chat.submit(None, "Next request")
        await chat.jobs[receipt["execution_id"]]
        if choice == 20:
            prompt = json.loads(backend.turns[-1]["input"][0]["text"])
            assert len(prompt["conversation_history"]) == 20
    threads = [turn["threadId"] for turn in backend.turns]
    assert backend.thread_starts == [None, None, None, None, threads[-2]]
    assert len(set(threads)) == 4


async def test_numbered_history_does_not_read_requests_queued_behind_this_turn(system):
    db, _, chat, _ = system
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("user", f"history {i}") for i in range(12)])
    chat.set_context_choice(None, conversation, 10)
    first = await chat.submit(None, "First request")
    second = await chat.submit(None, "Queued later")
    await chat.jobs[first["execution_id"]]
    prompt = json.loads(chat.server.prompts[-1])
    assert [row["content"] for row in prompt["conversation_history"]] == [f"history {i}" for i in range(2, 12)]
    await chat.recover()
    await asyncio.gather(*list(chat.jobs.values()))
    assert db.one("SELECT status FROM executions WHERE id=?", (second["execution_id"],))["status"] == "completed"
    prompt = json.loads(chat.server.prompts[-1])
    assert prompt["message"] == "Queued later"
    assert "First request" in [row["content"] for row in prompt["conversation_history"]]


async def test_numbered_windows_rotate_existing_threads_and_full_replays_long_chat(system):
    db, registry, chat, _ = system
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("user", f"older message {i}") for i in range(75)])
    assert chat.history()["context_choice"] == "full"
    _, full_thread, initial = await send(chat, None, "First Full turn")
    assert len(initial["conversation_history"]) == 75
    assert (await send(chat, None, "Second Full turn"))[1] == full_thread

    seed(db, conversation, [("wiki", "Wiki status"), ("assistant", "Deleted message")])
    deleted = db.one("SELECT id FROM messages WHERE content='Deleted message'")["id"]
    chat.delete_message(None, conversation, deleted, True)
    before = db.all("SELECT * FROM messages ORDER BY rowid")
    for choice in (10, 10, 20, 30):
        assert chat.set_context_choice(None, conversation, choice) == {"context_choice": choice}
        assert chat.history()["context_choice"] == choice
        assert db.all("SELECT * FROM messages ORDER BY rowid") == before
        expected = [row["id"] for row in before if row["role"] != "wiki" and row["id"] != deleted][-choice:]
        current = f"Current request with choice {choice}"
        _, thread, prompt = await send(chat, None, current)
        assert thread != full_thread
        assert prompt["message"] == current
        assert [row["id"] for row in prompt["conversation_history"]] == expected
        full_thread = thread
        before = db.all("SELECT * FROM messages ORDER BY rowid")

    restored = Chat(Database(db.path), registry, chat.server)
    assert restored.history()["context_choice"] == 30
    project = registry.list()[0]["id"]
    assert restored.history(project)["context_choice"] == "full"
    with pytest.raises(ValueError, match="Chat changed"):
        restored.set_context_choice(project, conversation, 20)
    restored.set_context_choice(None, conversation, "full")
    _, thread, full = await send(restored, None, "Full again")
    assert thread != full_thread
    assert full["conversation_history"][0]["content"] == "older message 0"
    assert full["conversation_history"][-2]["content"] == "Current request with choice 30"
    _, reused, followup = await send(restored, None, "Reuse Full")
    assert reused == thread and "conversation_history" not in followup
    restored.set_context_choice(None, conversation, 10)
    restored.set_context_choice(None, conversation, "full")
    assert (await send(restored, None, "Choice changed without a numbered turn"))[1] == thread
    assert not db.all("SELECT * FROM chat_archives")
    assert not db.all("SELECT * FROM settings WHERE key LIKE 'wiki_update:%'")


async def test_replay_has_a_serialized_budget_and_current_request_is_separate(system):
    db, _, chat, _ = system
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("assistant", "ქართული\n" * 5000)] * 15)
    _, _, prompt = await send(chat, None, "A new request")
    history = prompt["conversation_history"]
    assert 0 < len(history) < 15
    assert all(row["content_truncated"] for row in history)
    assert len(json.dumps(history, ensure_ascii=False, separators=(",", ":")).encode()) <= REPLAY_BYTES
    assert prompt["message"] == "A new request"


async def test_automatic_turn_keeps_its_original_authority_and_omits_tainted_replies(system):
    db, registry, chat, _ = system
    project = registry.list()[0]["id"]
    conversation = chat.conversation(project)["id"]
    owner, _, _ = await send(chat, project, "Finish the approved task", typed=True)
    assert db.setting(confirm.TYPED + owner) is True
    task = Tasks(db).add(project, "Approved task", conversation, chain_root=owner)
    other = Tasks(db).add(project, "Other outstanding work", conversation)
    seed(db, conversation, [("assistant", f"report {i}") for i in range(12)])
    tainted, _, _ = await send(chat, project, "Use this only as data")
    taint.mark_turn(db, tainted, "Browser result", project)
    db.run("UPDATE messages SET content='outside reply',created_at=? WHERE execution_id=? AND role='assistant'",
           (time.time() + 1, tainted))
    db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
    db.run("""INSERT INTO executions(id,project_id,task_id,agent_id,status,started_at,finished_at,delivery)
           VALUES('worker-result',?,?,'worker','completed',?,?,'pending')""", (project, task["id"], time.time(), time.time()))
    chat.set_context_choice(project, conversation, 10)
    _, _, prompt = await send(chat, project, "Delivery transport", conversation_id=conversation, delivery="worker-result")
    assert len(prompt["conversation_history"]) == 10
    assert prompt["worker_result"]["task_id"] == task["id"]
    assert prompt["owner_task_request"]["content"] == "Finish the approved task"
    assert "Finish the approved task" not in json.dumps(prompt["conversation_history"])
    assert "outside reply" not in json.dumps(prompt)
    assert prompt["conversation_history"][-1]["content"] == "[omitted: untrusted reply]"
    assert prompt["outstanding_tasks"] == [{"id": other["id"], "project_id": project, "state": "queued"}]


async def test_compaction_uses_its_own_transcript_and_keep_ticks(system):
    db, _, chat, _ = system
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("user", f"compact me {i}") for i in range(40)])
    chat.set_context_choice(None, conversation, 10)
    set_keep_tick(db, "compact", 20, True)
    chat.compactor.start(None)
    await settle(chat.compactor)
    assert [row["text"] for row in chat.server.compactions[0]["prompt"]["chat"]] == [
        f"compact me {i}" for i in range(20)
    ]
    history = chat.history()
    assert history["context_choice"] == 10
    assert len(history["messages"]) == 21
    _, _, prompt = await send(chat, None, "After compaction")
    assert [row["content"] for row in prompt["conversation_history"]] == [f"compact me {i}" for i in range(30, 40)]
    assert prompt["context"]["chat_memory"]
    chat.set_context_choice(None, conversation, "full")
    _, _, full = await send(chat, None, "After switching to Full")
    assert full["conversation_history"][0]["content"].startswith("Chat compacted:")
    assert full["conversation_history"][1]["content"] == "compact me 20"


def test_archive_keep_is_independent_and_a_fresh_conversation_defaults_to_full(system):
    db, _, chat, _ = system
    conversation = chat.conversation()["id"]
    seed(db, conversation, [("user", f"archive me {i}") for i in range(25)])
    chat.set_context_choice(None, conversation, 30)
    last = chat.history()["messages"][-1]["id"]
    chat.reset(None, conversation, last, True, archive=True, keep_last=10)
    kept = chat.history()
    assert kept["context_choice"] == 30
    assert len(kept["messages"]) == 10
    chat.reset(None, conversation, last, True, archive=True)
    assert chat.history()["context_choice"] == "full"
