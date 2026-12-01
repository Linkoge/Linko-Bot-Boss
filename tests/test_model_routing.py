"""Size-based automatic worker model picks (deterministic; never Haiku for untrusted work)."""
import pytest

from ai_manager import taint
from ai_manager.model_settings import job_size, size_order

POOL = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
EFFORTS = ["low", "medium", "high"]


@pytest.mark.smoke
@pytest.mark.parametrize("objective,size", [
    ("Fix the typo in the README", "small"),
    ("Reconcile the merge conflict in docs", "small"),
    ("Add a filter to the task list and a test for it", "normal"),
    ("Change the password hashing and the auth session migration", "large"),
    ("Rename the button " + "x" * 3000, "large"),
    ("Tune the database index", "normal"),
])
def test_job_size_is_deterministic(objective, size):
    assert job_size(objective) == size == job_size(objective)


@pytest.mark.smoke
@pytest.mark.parametrize("size,model,effort", [
    ("small", "claude-haiku-5-5", "low"), ("normal", "claude-sonnet-5-5", "medium"), ("large", "claude-opus-5-5", "high")])
def test_each_size_leads_with_its_tier_and_effort(size, model, effort):
    models, efforts = size_order(POOL, EFFORTS, size)
    assert (models[0], efforts[0]) == (model, effort)


@pytest.mark.smoke
def test_untrusted_work_never_starts_on_haiku_and_a_missing_tier_falls_to_the_nearest():
    assert size_order(POOL, EFFORTS, "small", haiku_ok=False)[0][0] == "claude-sonnet-5-5"
    assert "claude-haiku-5-5" not in size_order(POOL, EFFORTS, "small", haiku_ok=False)[0]
    assert size_order(["claude-haiku-5-5", "claude-opus-5-5"], EFFORTS, "normal")[0][0] == "claude-opus-5-5"  # ties go up
    assert size_order(["claude-sonnet-5-5"], EFFORTS, "large")[0] == ["claude-sonnet-5-5"]
    assert size_order(["gpt-6-luna", "gpt-6.1-sol"], EFFORTS, "large")[0] == ["gpt-6-luna", "gpt-6.1-sol"]  # unranked: saved order


@pytest.mark.smoke
def test_haiku_is_off_for_outside_content_and_the_office_harness():
    assert taint.haiku_ok("Fix a typo")
    assert not taint.haiku_ok("Summarise https://example.org/page")
    assert not taint.haiku_ok("Fix a typo", "office")
