"""Token usage per execution: exact when reported, estimated otherwise; notice line and 24h total."""
import json
import time

from ai_manager import usage_cost
from ai_manager.claude_host import usage_counts
from ai_manager.chat import Chat
from ai_manager.db import Database


def reported(**turn):
    return json.dumps({"turn": turn})


def test_reported_usage_is_exact_with_cache_split():
    summary = usage_cost.summarize({"usage": reported(inputTokens=12300, outputTokens=1200, cachedInputTokens=8000,
                                                      cacheCreationInputTokens=2000), "model": "m1"})
    assert summary == {"input": 12300, "output": 1200, "cache_read": 8000, "cache_write": 2000,
                       "estimated": False, "model": "m1"}
    assert usage_cost.line(summary) == "12.3k in / 1.2k out (cache 8.0k read, 2.0k write), m1"


def test_missing_usage_is_estimated_and_marked():
    summary = usage_cost.summarize({"usage": "{}", "input": "x" * 400, "output": "y" * 80, "model": ""})
    assert summary["estimated"] and (summary["input"], summary["output"]) == (100, 20)
    assert usage_cost.line(summary).startswith("~100 in / 20 out") and usage_cost.line(summary).endswith("(estimated)")


def test_claude_counts_keep_cache_write():
    assert usage_counts({"input_tokens": 1, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 3,
                         "output_tokens": 2})["cacheCreationInputTokens"] == 5


def test_notice_and_day_total(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    now = time.time()
    for eid, started, usage in (("a", now - 60, reported(inputTokens=100, outputTokens=50)),
                                ("b", now - 90000, reported(inputTokens=999, outputTokens=1))):
        db.run("INSERT INTO executions(id,agent_id,status,started_at,usage,model) VALUES(?,?,?,?,?,?)",
               (eid, "manager", "completed", started, usage, "m1"))
    assert usage_cost.day_total(db) == {"tokens": 150, "executions": 1, "estimated": False}
    row = db.one("SELECT * FROM executions WHERE id='a'")
    notice = Chat.result_notice({**row, "task_id": "t", "project_id": None, "task_status": "done", "blocker": "",
                                 "output": "ok"})
    assert notice["usage"] == "100 in / 50 out, m1"
