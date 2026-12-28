"""The 10 and 20 ticks beside Archive and Compact: what each action covers, what stays in the chat and in the manager's
next turn, short chats, automatic compaction with a large kept tail, and the saved ticks. Disposable data."""
import asyncio

import pytest
from test_chat_compaction import seed, settle
from test_chat_compaction import system  # noqa: F401 -- fixture
from test_web import client as client_fixture
from test_web import sign_in
from test_wiki_updates import World, said

from ai_manager import chat_memory, instance_sync

client = client_fixture


def tick(db, action, *keeps):
    for keep in chat_memory.KEEP_CHOICES:
        chat_memory.set_keep_tick(db, action, keep, keep in keeps)


def talk(db, chat, count, size=0):
    conversation = chat.conversation(None)["id"]
    seed(db, conversation, [("user" if n % 2 == 0 else "assistant", f"message {n}" + "x" * size) for n in range(count)])
    return conversation


def contents(chat):
    return [m["content"] for m in chat.history(None)["messages"]]


def archived(chat):
    return [c["message_count"] for c in chat.search_history(None)["conversations"] if c["archived_at"]]


def names(first, end):
    return [f"message {n}" for n in range(first, end)]


@pytest.mark.parametrize("ticks,keep", [((), 0), ((10,), 10), ((20,), 20), ((10, 20), 20)])
async def test_compact_summarises_only_the_earlier_messages_and_keeps_the_latest(system, ticks, keep):  # noqa: F811
    db, _, chat, _ = system
    conversation = talk(db, chat, 26)
    tick(db, "compact", *ticks)
    before = chat.history(None)["messages"]
    chat.compactor.start(None)
    await settle(chat.compactor)
    assert [m["text"] for m in chat.server.compactions[0]["prompt"]["chat"]] == names(0, 26 - keep)
    current = chat.history(None)["messages"]
    summary, kept = current[0]["content"], current[1:]
    assert summary.startswith("Chat compacted: 2 items kept") and "newer messages" not in summary
    assert [(m["id"], m["content"], m["created_at"]) for m in kept] == [
        (m["id"], m["content"], m["created_at"]) for m in before[26 - keep:]]
    assert (f"The latest {keep} messages stay in the chat." in summary) == bool(keep)
    assert archived(chat) == [26 - keep]
    prompt, _ = chat.prompt(chat.conversation(None), "next", "next-execution", None, None)
    assert [m["content"] for m in prompt["conversation_history"]] == [summary, *names(26 - keep, 26)]
    assert chat.conversation(None)["id"] == conversation


async def test_compact_with_ticks_keeps_messages_sent_meanwhile_and_counts_them_apart(system):  # noqa: F811
    db, _, chat, _ = system
    conversation = talk(db, chat, 16)
    tick(db, "compact", 10)
    chat.server.gate = asyncio.Event()
    chat.compactor.start(None)
    seed(db, conversation, [("user", "sent meanwhile"), ("assistant", "answered meanwhile")])
    chat.server.gate.set()
    await settle(chat.compactor)
    current = contents(chat)
    assert "The latest 10 messages stay in the chat." in current[0]
    assert "2 newer messages sent during compaction stay in the chat." in current[0]
    assert current[1:] == [*names(6, 16), "sent meanwhile", "answered meanwhile"]


@pytest.mark.parametrize("count,keep", [(10, 10), (3, 10), (20, 20)])
async def test_a_chat_no_longer_than_the_kept_tail_is_left_alone_with_a_short_message(system, count, keep):  # noqa: F811
    db, _, chat, _ = system
    conversation = talk(db, chat, count)
    tick(db, "compact", keep)
    before = db.all("SELECT * FROM messages ORDER BY rowid")
    with pytest.raises(ValueError, match=f"{keep} messages or fewer, so nothing was compacted"):
        chat.compactor.start(None)
    with pytest.raises(ValueError, match="no earlier messages to archive"):
        chat.reset(None, conversation, chat.history(None)["messages"][-1]["id"], True, archive=True, keep_last=keep)
    assert not chat.compactor.jobs and not chat.server.compactions and not archived(chat)
    assert db.all("SELECT * FROM messages ORDER BY rowid") == before


@pytest.mark.parametrize("keep", [10, 20])
def test_archive_keeps_exactly_the_latest_ten_or_twenty(system, keep):  # noqa: F811
    db, _, chat, _ = system
    conversation = talk(db, chat, 26)
    result = chat.reset(None, conversation, chat.history(None)["messages"][-1]["id"], True, archive=True,
                        title="Earlier", keep_last=keep)
    assert f"The latest {keep} messages remain" in result["message"] and result["conversation_id"] == conversation
    assert contents(chat) == names(26 - keep, 26) and archived(chat) == [26 - keep]


async def test_a_failed_compaction_with_a_tick_leaves_the_chat_unchanged(system):  # noqa: F811
    db, _, chat, _ = system
    talk(db, chat, 16)
    tick(db, "compact", 10)
    chat.server.reply = "not json"
    before = db.all("SELECT * FROM messages ORDER BY rowid")
    chat.compactor.start(None)
    await settle(chat.compactor)
    assert chat.compactor.status(None)["notice"]["state"] == "failed"
    assert db.all("SELECT * FROM messages ORDER BY rowid") == before and not archived(chat)


@pytest.mark.parametrize("count,size,kept", [
    (30, 1500, 10),   # the latest 10 fit under half the threshold: exactly what is ticked
    (30, 4000, 4),    # they do not: fewer stay
    (8, 6000, 3),     # a chat shorter than the tick, but past the threshold, still frees space
    (12, 30000, 0),   # one message alone is too large to keep
])
async def test_automatic_compaction_follows_the_ticks_and_always_frees_space(system, count, size, kept):  # noqa: F811
    db, _, chat, _ = system
    db.set_setting("chat_compaction", {"threshold_tokens": 10000})  # 40 000 characters
    talk(db, chat, count, size)
    tick(db, "compact", 10)
    chat.compactor.check(now=1000)
    await settle(chat.compactor)
    current = contents(chat)
    assert len(current) == kept + 1
    assert current[1:] == [f"message {n}" + "x" * size for n in range(count - kept, count)]
    fewer = "of the latest 10 messages" in current[0]
    assert fewer == (kept < 10)
    if fewer:
        assert "automatic compaction threshold" in current[0]
        assert (f"Only {kept} of" if kept else "None of") in current[0]
    chat.compactor.check(now=2000)  # no endless repeat
    assert not chat.compactor.jobs and len(chat.server.compactions) == 1


async def test_the_wiki_job_reads_only_the_compacted_messages(tmp_path):
    world = World(tmp_path)
    world.talk(*(("user", f"message {n}") for n in range(16)))
    tick(world.db, "compact", 10)
    world.chat.compactor.start(world.project)
    await world.settle()
    assert said(world.server.wiki_calls[0]) == names(0, 6)
    tick(world.db, "compact")
    world.chat.compactor.start(world.project)  # the kept ones are covered next time, and only once
    await world.settle()
    assert said(world.server.wiki_calls[1]) == names(6, 16)


def test_the_ticks_are_separate_saved_start_unticked_and_reach_office_instances(client):
    browser, app, settings = client
    db = app.state.db
    body = {"action": "compact", "keep": 20, "enabled": True}
    assert browser.put("/api/chat/keep", json=body).status_code == 401
    sign_in(browser, app, settings)
    assert browser.get("/api/history").json()["keep_ticks"] == {"archive": [], "compact": []}
    for bad in ({**body, "keep": 5}, {**body, "action": "clear"}, {**body, "enabled": "yes"}):
        assert browser.put("/api/chat/keep", json=bad).status_code == 422
    assert browser.put("/api/chat/keep", json=body).json()["keep_ticks"] == {"archive": [], "compact": [20]}
    browser.put("/api/chat/keep", json={**body, "keep": 10})
    browser.put("/api/chat/keep", json={**body, "action": "archive", "keep": 10})
    browser.put("/api/chat/keep", json={**body, "enabled": False})
    assert browser.get("/api/history").json()["keep_ticks"] == {"archive": [10], "compact": [10]}
    assert chat_memory.keep_count(db, "compact") == 10
    wanted = instance_sync.values(db)
    assert wanted["chat_keep:compact"] == [10] and "chat_keep:archive" not in wanted
