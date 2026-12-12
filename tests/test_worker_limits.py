"""The per-turn task JSON shows the limits that really apply to a worker (HARNESS_AUDIT J2)."""
import json

import pytest
from test_core import run_next, world  # noqa: F401

from ai_manager import core as core_module
from ai_manager import runner as runner_module


@pytest.mark.asyncio
async def test_task_json_limits_equal_the_code_constants(world):  # noqa: F811
    world.tasks.add(world.project["id"], "add a file")
    await run_next(world)
    prompt = world.lab.turns[0]
    limits = prompt["limits"]
    assert limits["silence_stop_minutes"] * 60 == runner_module.STALL_SECONDS
    assert limits["check_seconds"] == {"smoke": core_module.SMOKE_SECONDS, "tests": core_module.SUITE_SECONDS,
                                       "deploy_full_suite": core_module.FULL_SECONDS}
    assert prompt["repair_rounds"] == {"used": 0, "limit": core_module.REPAIR_ROUNDS}
    assert len(json.dumps(limits)) < 400  # about 60 tokens
