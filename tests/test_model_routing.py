"""Size-based automatic worker model picks (deterministic; never Haiku for untrusted work)."""
import pytest
from test_web import sign_in

from ai_manager import taint
from ai_manager.model_settings import assignment_route, current, job_size, save, size_order
from ai_manager.todos import Todos

pytest_plugins = ["test_web"]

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


@pytest.mark.smoke
@pytest.mark.parametrize("brief", [
    "Change what may start root host repair and approval boundaries",
    "Change Git merge, delivery and recovery",
])
def test_changes_to_host_repair_approvals_and_delivery_are_large(brief):
    assert job_size(brief) == "large"


def claude_project(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    browser.portal.call(app.state.scheduler.close)
    project = app.state.registry.add(settings.project_roots[0] / "one")["id"]
    db, server = app.state.db, app.state.chat.server
    for model in POOL:
        server.catalog.append({**server.catalog[0], "model": model, "isDefault": False,
                               "supportedReasoningEfforts": [{"reasoningEffort": e} for e in EFFORTS]})
    save(db, server, {**current(db, server), "worker": {"model": POOL[1], "effort": "medium"}})
    return browser, app, project


@pytest.mark.parametrize("title,details,model,effort", [
    ("Fix the typo in the README", "", "claude-haiku-5-5", "low"),
    ("Add a task list filter", "Add a filter and a test for it.", "claude-sonnet-5-5", "medium"),
    ("Change merge and recovery", "Change Git merge, delivery and recovery.", "claude-opus-5-5", "high"),
    ("Fix a typo", "As shown on https://example.org/page", "claude-sonnet-5-5", "low"),
])
def test_starting_a_todo_picks_the_same_pair_as_the_manager(client, title, details, model, effort):
    browser, app, project = claude_project(client)
    todos, scheduler = Todos(app.state.db), app.state.scheduler
    todo = todos.save(project, title, details)
    response = browser.post(f"/api/todos/{todo['id']}/start")
    assert response.status_code == 200, response.text
    objective = title + ("\n\n" + details if details else "")
    delegated = browser.portal.call(scheduler.manager_action, project, {
        "tool": "manager_action", "manager_execution_id": "fixture-manager", "callId": "fixture",
        "conversation_id": app.state.chat.conversation(project)["id"],
        "arguments": {"action": "delegate", "objective": objective}})
    pairs = [scheduler.tasks.get(i)["worker_route"] for i in (response.json()["task_id"], delegated["id"])]
    assert pairs == [{"model": model, "effort": effort}] * 2


@pytest.mark.parametrize("objective,model", [
    ("Change Git merge, delivery and recovery", "claude-opus-5-5"),
    ("Fix a typo shown on https://example.org/page", "claude-sonnet-5-5"),
])
def test_a_task_queued_without_a_pair_is_sized_at_dispatch(client, objective, model):
    _, app, project = claude_project(client)
    tasks = app.state.scheduler.tasks
    task = tasks.get(tasks.add(project, objective)["id"])
    assert assignment_route(app.state.db, app.state.chat.server, task)["model"] == model
