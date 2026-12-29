"""Usage is summed over every step of a run, and a merge-wait retry never reports empty."""
import asyncio
import json
import stat
import sys

import pytest

from ai_manager import usage_cost
from ai_manager.chat import Chat
from ai_manager.claude_host import result_usage, sum_counts, usage_counts
from ai_manager.codex import TurnUsage
from ai_manager.config import Settings
from ai_manager.providers import ClaudeServer
from test_claude_provider import run_turn
from test_core import run_next, world  # noqa: F401  (world is a fixture)

STEPS = '''#!{python}
import json, sys
args = sys.argv[1:]
sys.stdin.read()
session = args[args.index('--resume') + 1] if '--resume' in args else args[args.index('--session-id') + 1]
def out(event):
    print(json.dumps(event), flush=True)
out({{'type': 'system', 'subtype': 'init', 'session_id': session}})
for index in range(3):  # three API steps; each message streams as two events that repeat its usage
    usage = {{'input_tokens': 5, 'cache_read_input_tokens': 100 * (index + 1), 'output_tokens': 2}}
    for part in ('a', 'b'):
        out({{'type': 'assistant', 'message': {{'id': 'msg_%d' % index, 'content': [{{'type': 'text', 'text': part}}], 'usage': usage}}}})
out({{'type': 'result', 'is_error': False, 'result': 'ab', 'session_id': session,
     'usage': {{'input_tokens': 15, 'cache_read_input_tokens': 600, 'cache_creation_input_tokens': 40, 'output_tokens': 4000}},
     'modelUsage': {{'claude-opus-5-5': {{'inputTokens': 15, 'outputTokens': 3000, 'cacheReadInputTokens': 600, 'cacheCreationInputTokens': 40}},
                     'claude-haiku-5-5': {{'inputTokens': 1, 'outputTokens': 1000, 'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}}}}}})
'''


def test_result_usage_prefers_the_whole_run_across_models_and_falls_back_to_usage():
    both, models = result_usage({"usage": {"output_tokens": 1}, "modelUsage": {
        "a": {"inputTokens": 1, "outputTokens": 10}, "b": {"outputTokens": 5, "cacheReadInputTokens": 7}}})
    assert both["outputTokens"] == 15 and both["inputTokens"] == 8 and both["cachedInputTokens"] == 7
    assert result_usage({"usage": {"output_tokens": 9}})[0]["outputTokens"] == 9
    assert result_usage({}) == result_usage({"usage": {}}) == (None, {}) and models["a"]["outputTokens"] == 10
    assert sum_counts([usage_counts({"output_tokens": 2})] * 3)["outputTokens"] == 6


def test_a_final_report_replaces_the_running_sum():
    usage = TurnUsage()
    usage.record({"total": {"outputTokens": 2}, "last": {"outputTokens": 2}})
    final = {"outputTokens": 3000, "inputTokens": 50}
    turn = usage.record({"total": final, "last": final, "final": True})["turn"]
    assert turn == final


@pytest.mark.asyncio
async def test_claude_host_counts_each_message_once_and_reports_the_runs_full_output(tmp_path):
    fake = tmp_path / "claude"
    fake.write_text(STEPS.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=True)
    try:
        await server.start()
        thread = await server.thread(tmp_path, "x", None, "claude-haiku-5-5")
        _, events = await run_turn(server, thread, "hello")
    finally:
        await server.close()
    updates = [e["params"]["tokenUsage"] for e in events if e["method"] == "thread/tokenUsage/updated"]
    assert updates[-2]["total"]["outputTokens"] == 6  # three messages, not six events
    assert updates[-2]["total"]["inputTokens"] == 5 * 3 + 600
    assert updates[-1]["final"] and updates[-1]["last"]["outputTokens"] == 4000


DETAILS = '''#!{python}
import json, sys
args = sys.argv[1:]
sys.stdin.read()
session = args[args.index('--resume') + 1] if '--resume' in args else args[args.index('--session-id') + 1]
def out(event):
    print(json.dumps(event), flush=True)
def message(identity, fresh, read, short, long, output):
    usage = {{'input_tokens': fresh, 'cache_read_input_tokens': read, 'cache_creation_input_tokens': short + long,
             'cache_creation': {{'ephemeral_5m_input_tokens': short, 'ephemeral_1h_input_tokens': long}}, 'output_tokens': 1}}
    out({{'type': 'stream_event', 'event': {{'type': 'message_start', 'message': {{'id': identity}}}}}})
    out({{'type': 'assistant', 'message': {{'id': identity, 'model': 'claude-haiku-5-5',
         'content': [{{'type': 'text', 'text': 'a'}}], 'usage': usage}}}})
    out({{'type': 'stream_event', 'event': {{'type': 'message_delta', 'usage': {{'output_tokens': output}}}}}})
out({{'type': 'system', 'subtype': 'init', 'session_id': session}})
message('one', 10, 90000, 200, 0, 300)
message('two', 20, 150000, 0, 400, 500)
out({{'type': 'result', 'is_error': False, 'result': 'a', 'session_id': session, 'usage': {{'output_tokens': 800}},
     'modelUsage': {{'claude-haiku-5-5': {{'inputTokens': 30, 'outputTokens': 800, 'cacheReadInputTokens': 240000,
                                        'cacheCreationInputTokens': 600}}}}}})
'''


@pytest.mark.asyncio
async def test_claude_host_reports_prompt_size_and_cache_lifetime_of_every_request(tmp_path):
    fake = tmp_path / "claude"
    fake.write_text(DETAILS.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / "data", claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=True)
    try:
        await server.start()
        thread = await server.thread(tmp_path, "x", None, "claude-haiku-5-5")
        _, events = await run_turn(server, thread, "hello")
    finally:
        await server.close()
    final = [e["params"]["tokenUsage"] for e in events if e["method"] == "thread/tokenUsage/updated"][-1]
    assert final["managerLast"]["inputTokens"] == 150420  # second prompt, including cache reads and writes
    # By context band: fresh, read, writes of unknown, 5-minute and 1-hour lifetime, and the real output counts.
    assert final["final"] and final["requests"] == {"claude-haiku-5-5": {
        "1": [10, 90000, 0, 200, 0, 300], "2": [20, 150000, 0, 0, 400, 500]}}


def test_a_run_without_a_turn_does_not_mark_the_task_usage_estimated():
    exact = {"usage": json.dumps({"turn": {"inputTokens": 900, "outputTokens": 4000}}), "model": "m", "input": "", "output": "x"}
    idle = {"usage": "{}", "model": "m", "input": "", "output": ""}
    line = usage_cost.combined([exact, idle])
    assert "estimated" not in line and "4.0k out" in line
    assert "estimated" in usage_cost.combined([idle])


def test_the_result_notice_reports_the_whole_task_usage_not_the_empty_last_run():
    result = {"task_id": "t", "id": "e", "project_id": "p", "task_status": "done", "blocker": "", "output": "",
              "usage": "{}", "model": "m", "task_usage": "9.0k in / 4.0k out, m"}
    assert Chat._result_notice(result)["usage"] == "9.0k in / 4.0k out, m"


@pytest.mark.asyncio
async def test_a_merge_only_retry_keeps_the_earlier_report(world, monkeypatch):
    original = world.pipeline.merge
    monkeypatch.setattr(world.pipeline, "merge", lambda *a, **k: (_ for _ in ()).throw(ValueError("temporary")))
    task = world.tasks.add(world.project["id"], "merge retry report")
    assert (await run_next(world))["state"] == "failed"
    first = world.db.one("SELECT output FROM executions WHERE task_id=?", (task["id"],))["output"]
    assert len(first.strip()) > 8
    monkeypatch.setattr(world.pipeline, "merge", original)
    world.tasks.control(task["id"], "continue")
    assert (await run_next(world))["state"] == "done"
    rows = world.db.all("SELECT output FROM executions WHERE task_id=? ORDER BY started_at", (task["id"],))
    assert len(rows) == 2 and rows[-1]["output"] == first  # the retry ran no turn yet records the real report
