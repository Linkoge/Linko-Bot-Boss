import asyncio
import json
import stat
import sys
from pathlib import Path

import pytest
from fake_codex import FakeServer
from test_core import (
    PASS,
    failing,
    run_next,
    world,  # noqa: F401
)
from test_usage_accounting import DETAILS
from test_usage_minutes import MAIN, MODEL, NOW, turn
from test_usage_sync import PROVIDER_DOCS

from ai_manager import isolation, usage_sync
from ai_manager import token_diagnostics as diagnostic
from ai_manager.chat import Chat
from ai_manager.claude_host import DiagnosticMessages
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.providers import ClaudeServer
from ai_manager.usage_base import model_id
from ai_manager.usage_summary import daily_summary

PRIVATE = "Private fixture phrase"


def reported(input_tokens, cached, output):
    return {"inputTokens": input_tokens, "cachedInputTokens": cached, "outputTokens": output}


class RpcFixture(FakeServer):
    """Exchange JSON-RPC through the real reader and request handling with an in-memory Codex stream."""

    def __init__(self, settings, lab=None):
        super().__init__(settings)
        self.lab = lab
        self.process.stdout = asyncio.StreamReader()
        self.reader = asyncio.create_task(self._read(self.process))
        self.calls = {}

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.cwd = Path(cwd)
        self.instructions, self.tools = instructions, dynamic_tools
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)

    request = AppServer.request

    def emit(self, message, params=None):
        if params is not None:
            message = {"method": message, "params": params}
        self.process.stdout.feed_data(json.dumps(message).encode() + b"\n")

    async def send(self, message):
        if "result" in message:
            ids = self.calls.pop(message["id"])
            self.end(ids, "A reply from the manager.")
            return
        assert message["method"] == "turn/start"
        params = message["params"]
        assert "_tokenDiagnostics" not in params
        self.prompts.append(params["input"][0]["text"])
        turn_id = f"turn-{len(self.prompts)}"
        ids = {"threadId": params["threadId"], "turnId": turn_id}
        self.emit({"id": message["id"], "result": {"turn": {"id": turn_id}}})
        self.emit("turn/started", {**ids, "turn": {"id": turn_id}})
        if self.lab:
            self.lab.turns.append(json.loads(self.prompts[-1]))
            self.end(ids, await self.lab.default(self.cwd, self.lab.turns[-1]))
        else:
            self.calls[turn_id] = ids
            self.emit({"id": turn_id, "method": "item/tool/call",
                       "params": {**ids, "tool": "manager_action", "arguments": {"action": "read_memory"}}})

    def end(self, ids, text):
        first = {"total": reported(300, 200, 70), "last": reported(110, 60, 10)}
        latest = {"total": reported(430, 290, 96), "last": reported(80, 52, 11)}
        for counts in (first, latest, latest, first):  # one skipped cumulative update, a duplicate and stale replay
            self.emit("thread/tokenUsage/updated", {**ids, "tokenUsage": counts})
        self.emit("item/agentMessage/delta", {**ids, "delta": text})
        self.emit("turn/completed", {**ids, "turn": {"id": ids["turnId"], "status": "completed"}})

    async def close(self):
        self.process.stdout.feed_eof()
        await self.reader


async def drained():
    writer = diagnostic.writers.get(asyncio.get_running_loop())
    if writer and writer.job:
        await writer.job


def seed(db, execution, role):
    db.run("INSERT INTO executions(id,agent_id,status,started_at) VALUES(?,?,'running',1)", (execution, role))


@pytest.mark.asyncio
async def test_manager_rolling_context_and_actual_request_totals(world, monkeypatch):  # noqa: F811
    server = RpcFixture(world.settings)
    chat = Chat(world.db, world.registry, server)
    conversation = chat.conversation(world.project["id"])
    chat.set_context_choice(world.project["id"], conversation["id"], 4)
    prompt = chat.prompt
    seen_context = []

    def with_components(*args, **kwargs):
        value, context = prompt(*args, **kwargs)
        value["context"].pop("shared_instructions", None)
        value["context"]["instructions"] = PRIVATE
        value["context"]["chat_memory"] = [{"content": PRIVATE}]
        value["context"]["wiki"] = {"reference_data": {"topics": [{"path": PRIVATE}]}}
        seen_context.append(value)
        return value, context

    async def tool(*args):
        return {"content": PRIVATE}

    monkeypatch.setattr(chat, "prompt", with_components)
    chat.action_handler = tool
    try:
        for message in (PRIVATE + " first", PRIVATE + " second"):
            await chat.submit(world.project["id"], message)
            await asyncio.gather(*list(chat.jobs.values()))
        await drained()
        latest, first = diagnostic.read(world.db.path, role="manager")
        assert first["application"]["replayed_messages"] == 0
        assert latest["application"] == {
            "native_thread_reused": False, "context_selection": 4, "replayed_messages": 2, "image_inputs": 0,
            "harness_instructions_estimate": diagnostic.estimate(server.instructions),
            "tool_schemas_estimate": diagnostic.estimate_json(server.tools, ascii_json=True),
            "history_estimate": diagnostic.estimate_json(seen_context[1]["conversation_history"], ascii_json=False),
            "text_estimate": diagnostic.estimate(server.prompts[1]),
            "memory_estimate": diagnostic.estimate_json([{"content": PRIVATE}], ascii_json=False),
            "prompt_instructions_estimate": diagnostic.estimate_json({"instructions": PRIVATE}, ascii_json=False),
            "wiki_index_estimate": diagnostic.estimate_json([{"path": PRIVATE}], ascii_json=False),
            "tool_replies_observed": 1, "tool_reply_image_items_counted": 0,
            "tool_reply_text_estimate": diagnostic.estimate(json.dumps({"content": PRIVATE})),
        }
        assert latest["application"]["tool_schemas_estimate"] > 0
        assert latest["latest_request"] == codex(80, 52, 11)
        assert latest["observed_turn_total"] == codex(240, 150, 36)
        assert latest["native_total"] == codex(430, 290, 96)
        assert latest["usage_updates"] == 2 and latest["provider_overhead_tokens"] is None
        assert PRIVATE not in json.dumps(latest)
        assert PRIVATE not in world.db.one("SELECT group_concat(counts) AS data FROM token_diagnostics")["data"]
        # The original counter still uses the tail notification, independently of the diagnostics watermark.
        assert chat.context_tokens(conversation["id"]) == 110
        assert diagnostic.read(world.db.path, role="worker") == []
    finally:
        await chat.close()


def codex(total, cache, output):
    return {"input": total, "cached": cache, "uncached": total - cache, "output": output,
            "cache_write": None, "fresh": None}


@pytest.mark.asyncio
async def test_worker_repair_turns_have_separate_records(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(isolation, "detect", lambda: None)
    world.core.factory = lambda settings, native=False: RpcFixture(settings, world.lab)
    world.lab.results.extend([failing(1), PASS])
    world.tasks.add(world.project["id"], PRIVATE)
    assert (await run_next(world))["state"] == "done"
    await drained()
    repair, first = diagnostic.read(world.db.path, role="worker")
    assert repair["execution_id"] == first["execution_id"]
    assert repair["turn_id"] != first["turn_id"]
    assert first["application"]["native_thread_reused"] is False
    assert repair["application"]["native_thread_reused"] is True
    assert first["application"]["harness_instructions_estimate"] > 0
    assert repair["application"]["tool_schemas_estimate"] is None
    assert repair["application"]["tool_replies_observed"] == 0
    assert repair["latest_request"] == first["latest_request"] == codex(80, 52, 11)
    assert PRIVATE not in json.dumps([repair, first])


@pytest.mark.asyncio
async def test_claude_scopes_and_missing_provider_metrics(tmp_path):
    fake = tmp_path / "claude"
    script = DETAILS.format(python=sys.executable).replace("'one'", "'private-provider-message-id'")
    fake.write_text(script.replace("sys.stdin.read()", """if args == ['auth', 'status', '--json']:
    print(json.dumps({'loggedIn': True}))
    sys.exit()
sys.stdin.read()"""))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
    settings.prepare()
    db = Database(settings.db_path)
    seed(db, "e", "manager")
    server = ClaudeServer(settings)
    try:
        thread = await server.thread(tmp_path, PRIVATE, None, "claude-haiku-5-5")
        queue = server.queues[thread] = asyncio.Queue()
        for reused in (False, True):
            prompt = {"message": PRIVATE}
            await diagnostic.start(
                server, {"threadId": thread, "input": [{"type": "text", "text": json.dumps(prompt)}]},
                db, "e", "manager", prompt, diagnostic.setup(PRIVATE, None, reused), "full")
            while True:
                event = await asyncio.wait_for(queue.get(), 5)
                assert "_tokenDiagnostics" not in json.dumps(event)
                if event["method"] == "turn/completed":
                    break
        await drained()
        latest, first = diagnostic.read(db.path, role="manager", execution="e")
        assert latest["latest_request"] == {
            "input": 150420, "cached": 150000, "uncached": 420, "cache_write": 400, "fresh": 20, "output": 500}
        assert latest["observed_request_total"] == {
            "input": 240630, "cached": 240000, "uncached": 630, "cache_write": 600, "fresh": 30, "output": 800}
        assert latest["native_total"] == latest["observed_request_total"]
        attempt, = latest["attempts"]
        assert attempt["session_reused"] and attempt["attempt_finished"] and attempt["observed_messages"] == 2
        assert first["attempts"][0]["session_reused"] is False
        assert attempt["main_run_result"] == {**diagnostic.EMPTY, "output": 800}
        assert PRIVATE not in json.dumps(latest) and "private-provider-message-id" not in json.dumps(latest)
    finally:
        await server.close()


def test_missing_native_totals_are_not_zeros_and_estimates_are_bounded(tmp_path):
    meter = diagnostic.Turn(tmp_path, "e", "worker", {}, [{"text": "text"}], {}, None)
    meter.codex({"last": {"inputTokens": 10, "outputTokens": 0}, "total": {"inputTokens": 100}})
    assert meter.latest == {**diagnostic.EMPTY, "input": 10, "output": 0}
    assert meter.cumulative == {**diagnostic.EMPTY, "input": 10}
    meter.codex({"last": {"inputTokens": 5, "cachedInputTokens": 0, "outputTokens": 10}})
    assert meter.latest == codex(5, 0, 10)
    assert meter.cumulative == diagnostic.EMPTY
    assert diagnostic.estimate_json({"big": "x" * (diagnostic.TEXT_LIMIT + 1)}, ascii_json=False) is None
    meter.tool_reply([{"type": "inputImage", "imageUrl": PRIVATE},
                      {"type": "inputText", "text": "x" * (diagnostic.TEXT_LIMIT + 1)}])
    assert meter.tool_images == 1 and not meter.tool_estimate_complete


def test_claude_partial_message_fields_and_child_requests_have_separate_scopes():
    messages = DiagnosticMessages()
    messages.observe("main", {"input_tokens": 100, "cache_read_input_tokens": 30}, True)
    messages.observe("main", {"output_tokens": 10}, True)
    messages.observe("main", {"input_tokens": 100, "output_tokens": 1, "cache_creation_input_tokens": 0}, True)
    messages.observe("child", {"input_tokens": 5, "output_tokens": 3}, False)
    report = messages.finish(None)
    assert report["observed_messages"] == 2
    assert diagnostic.claude_counts(report["latest"]) == {
        "input": 130, "cached": 30, "uncached": 100, "fresh": 100, "cache_write": 0, "output": 10}
    assert diagnostic.claude_counts(report["observed"]) == {**diagnostic.EMPTY, "fresh": 105, "output": 13}


@pytest.mark.asyncio
async def test_a_busy_database_drops_diagnostics_and_the_writer_recovers(tmp_path):
    db = Database(tmp_path / "manager.sqlite3")
    seed(db, "execution", "worker")
    meter = diagnostic.Turn(db.path, "execution", "worker", {}, [{"text": ""}], {}, None)
    with db.transaction():
        meter.finish("busy", "openai", True)
        await asyncio.wait_for(drained(), 2)
    assert diagnostic.read(db.path, role="worker") == []
    meter.finish("finished", "openai", True)
    await drained()
    row, = diagnostic.read(db.path, role="worker")
    assert row["turn_id"] == "finished" and row["latest_request"] == diagnostic.EMPTY


def test_diagnostic_storage_is_bounded_and_dashboard_accounting_is_independent(tmp_path, monkeypatch):
    db = Database(tmp_path / "manager.sqlite3")
    turn(db, "existing", 202612271200, [(202612271201, 1_000_000)])
    usage_sync.refresh(tmp_path, fetch=PROVIDER_DOCS.__getitem__, now=NOW)

    def dashboard():
        return usage_sync.local_view(tmp_path, MAIN, now=NOW)

    before = dashboard()
    summary = daily_summary(tmp_path)
    assert before["models"][model_id(*MODEL)]["price_history"]
    assert before["api_equivalent"]["usd"] > 0
    monkeypatch.setattr(diagnostic, "KEPT", 2)
    assert diagnostic.read(db.path, role="manager") == []
    for index in range(3):
        role = "manager" if index != 1 else "worker"
        diagnostic.save(db.path, ("existing", str(index), role, json.dumps({"latest_request": codex(900, 400, 5)})))
    assert [item["turn_id"] for item in diagnostic.read(db.path, role="manager")] == ["2"]
    assert [item["turn_id"] for item in diagnostic.read(db.path, role="worker")] == ["1"]
    after = dashboard()
    assert after == before
    assert daily_summary(tmp_path) == summary
