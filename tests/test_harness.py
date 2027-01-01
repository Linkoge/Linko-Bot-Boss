"""Switchable harnesses (ai_manager/harness.py): defaults unchanged, Zero minimal, validation, enforcement, dispatch."""
# ruff: noqa: F811 -- pytest fixtures imported by name
import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from fake_codex import FakeServer
from test_core import ScriptedServer, failing, run_next, world  # noqa: F401
from test_followups import World
from test_web import client, sign_in  # noqa: F401

from ai_manager import harness
from ai_manager.codex import (
    ARCHITECTURE_GUIDE,
    MANAGER_INSTRUCTIONS,
    RESTRICTED_INSTRUCTIONS,
    RESTRICTED_NOTE,
    RULES,
    WORKER_RULES,
)
from ai_manager.core import REPAIR_ROUNDS, WORKER_INSTRUCTIONS
from ai_manager.orchestration import MANAGER_TOOL, RESTRICTED_TOOL

ROOT = Path(__file__).resolve().parents[1]
# sha256 of the archived Linko manager prompt (harnesses/archive/linko-manager, never loaded: kept as it was) and of
# Zero's prompt text between RULES and the architecture guide (re-pin it when Zero's prompt changes on purpose).
LINKO_ARCHIVED = "a2c69dcec1ac686df944c6016ab67da2755b000a949c6475a3c5fa4244d95c0a"
ZERO_BODY = "0ee1bcca18069543b6c42da12872a534054f80d9cb7b7f2f1168a5c9bdf5c70f"
# sha256 of the manager tools with the optional delegate harness field omitted.
TOOL_BEFORE = "7c6367690c9f53a10756f9449601899a154939edbef9a7713fdad7c48a68eed6"
RESTRICTED_TOOL_BEFORE = "8dec48168c9ce7d5177f7956dceeb5a278783eaf3c0410a111e3d93dde601ae7"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def without_harness_field(tool):
    tool = json.loads(json.dumps(tool))
    del tool["inputSchema"]["properties"]["harness"]
    return json.dumps(tool, sort_keys=True)


def write(folder, manifest, prompt="Be useful.\n"):
    folder.mkdir(parents=True)
    (folder / "harness.json").write_text(json.dumps(manifest) if isinstance(manifest, dict) else manifest)
    (folder / "prompt.md").write_text(prompt)
    return folder


def worker_manifest(**extra):
    return {"id": "docs", "name": "Docs", "role": "worker", "description": "Writes docs.", "prompt": "prompt.md", **extra}


def manager_manifest(**extra):
    return {"id": "lean", "name": "Lean", "role": "manager", "description": "Lean.", "prompt": "prompt.md",
            "rules": [], "actions": ["delegate", "list_tasks"], **extra}


# ---- defaults are today's behaviour --------------------------------------------------------------------------------
def test_default_harnesses_are_byte_for_byte_todays_prompts_and_tools():
    zero, coding = harness.builtin("zero"), harness.builtin("coding")
    prompt = (ROOT / "harnesses/zero/prompt.md").read_text()
    assert digest("\n" + prompt + "\n") == ZERO_BODY
    archived = ROOT / "harnesses/archive/linko-manager"  # archived, not deleted: untouched and never loaded
    assert digest("\n" + (archived / "prompt.md").read_text() + "\n") == LINKO_ARCHIVED
    assert not (ROOT / "harnesses/linko-manager").exists() and "linko" not in harness.builtins()
    assert harness.load(archived).id == "linko"  # still a valid manifest (its old autonomy field is ignored)
    assert MANAGER_INSTRUCTIONS == RULES + "\n" + prompt + "\n" + ARCHITECTURE_GUIDE == zero.instructions()
    assert RESTRICTED_INSTRUCTIONS == MANAGER_INSTRUCTIONS + RESTRICTED_NOTE == zero.instructions(restricted=True)
    prompt_text = (ROOT / "harnesses/coding/prompt.md").read_text()  # lean-worker lines follow the pinned first line
    assert prompt_text.startswith("You are a worker. The application runs the permanent checks and merges; you implement.\n")
    assert WORKER_INSTRUCTIONS == WORKER_RULES + "\n" + prompt_text
    for lean in ("focused development checks", "failure excerpts", "Leave the whole suite", "explorer is"):
        assert lean in WORKER_INSTRUCTIONS
    assert coding.instructions() == WORKER_INSTRUCTIONS
    assert harness.manager_tool(zero) is MANAGER_TOOL and harness.manager_tool(zero, True) is RESTRICTED_TOOL
    assert digest(without_harness_field(MANAGER_TOOL)) == TOOL_BEFORE
    assert digest(without_harness_field(RESTRICTED_TOOL)) == RESTRICTED_TOOL_BEFORE
    assert tuple(MANAGER_TOOL["inputSchema"]["properties"]["action"]["enum"]) == harness.MANAGER_ACTIONS
    # One source: the prompt text exists only in the harness file.
    assert "You are the manager." not in (ROOT / "ai_manager/codex.py").read_text()
    assert "You are a worker." not in (ROOT / "ai_manager/core.py").read_text()


def test_zero_is_the_one_manager_with_the_full_action_set_and_a_short_essential_prompt():
    zero = harness.builtin("zero")
    assert harness.DEFAULTS["manager"] == "zero" and zero.actions == "all" and zero.rules == "all"
    assert not hasattr(zero, "autonomy") and "autonomy" not in zero.public()  # a harness never carries autonomy
    assert harness.enabled_actions(zero) == set(harness.MANAGER_ACTIONS)
    assert harness.manager_tool(zero) is MANAGER_TOOL
    text = zero.instructions()
    for number in harness.rule_items(RULES)[1]:  # the whole manager view of RULES.md, then the short prompt
        assert harness.rule_items(RULES)[1][number].rstrip("\n") in text
    text = " ".join(text.split())
    for phrase in ("discuss only until they clearly request implementation",
                   "never ask for a special wording or a second yes", "safety, visual and autonomy rules"):
        assert phrase in text
    prompt = (ROOT / "harnesses/zero/prompt.md").read_text()
    assert "delegate implementation only when clearly requested" in prompt
    assert prompt.startswith("You are a helpful agent working with the owner on the selected project. Talk with them freely.")
    assert len(prompt.splitlines()) <= 30 and "Routine status is extremely brief" not in text
    for essential in ("inspect the code yourself", "complete, self-contained objective", "irreversible loss",
                      "weakening security", "do not hand the owner shell commands to paste", "deployment_status says success",
                      "grants no permission", "followup_trigger", "At most 3 per owner-typed", "kind \"idea\"", "kind \"ready\"",
                      "choose a supported model and effort"):
        assert essential in text


def test_zero_worker_is_a_light_prompt_but_keeps_the_worker_flow():
    light, coding = harness.builtin("zero-worker"), harness.builtin("coding")
    assert light.role == "worker" and light.name == "Zero worker" and harness.DEFAULTS["worker"] == "coding"
    assert "minimal prompt" in light.description and light.rules == (22,)
    text = light.instructions()
    _, items = harness.rule_items(WORKER_RULES)
    for number in (*harness.HARD_RULES, 22):
        assert items[number].rstrip("\n") in text
    for number in set(items) - set(harness.HARD_RULES) - {22}:
        assert items[number].split("\n", 1)[0] not in text
    assert len(text) < len(coding.instructions()) / 2
    for kept in ("worktree", "never touch the shared checkout", "deploy or push", "credentials"):
        assert kept in text
    # Only the prompt is light: a worker harness cannot change checks, merge or deploy.
    assert {"checks", "gate", "merge", "deploy", "push"} <= harness.WORKER_FORBIDDEN


def test_the_version_rule_reaches_exactly_the_harnesses_that_ship_code():
    rule = "Everything shipped carries a version that changes with every update."
    for name in ("coding", "visual", "zero-worker", "admin", "zero"):
        assert rule in harness.builtin(name).instructions(), name
    for name in ("office", "humanizer", "browser"):
        assert rule not in harness.builtin(name).instructions(), name
    assert 22 not in harness.HARD_RULES


# ---- validation --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("manifest,reason", [
    (worker_manifest(deploy=True), "cannot set deploy: workers never deploy"),
    (worker_manifest(push=True), "cannot set push"),
    (worker_manifest(actions=["deploy"]), "cannot set actions"),
    (worker_manifest(autonomy="finish_request"), "cannot set autonomy"),
    (worker_manifest(role="boss"), "role must be"),
    (worker_manifest(id="Bad Id"), "id must be"),
    (worker_manifest(prompt="../secret"), "prompt must be a file name"),
    (worker_manifest(prompt="missing.md"), "prompt file missing.md is missing"),
    (worker_manifest(rules=[99]), "rules must be"),
    (worker_manifest(extra=1), "unknown field"),
    (worker_manifest(id="coding"), "already used by a built-in"),
    (manager_manifest(actions=["delegate", "rm_rf"]), "unknown manager action(s): rm_rf; a harness cannot add"),
    (manager_manifest(actions=["delegate", "deploy"]), "needs rules 'all'"),
    (manager_manifest(actions=["emergency_repair"]), "needs rules 'all'"),
    (manager_manifest(actions="all"), "needs rules 'all'"),
    ("{not json", "not valid JSON"),
])
def test_invalid_external_harnesses_are_listed_with_their_reason_and_never_used(tmp_path, manifest, reason):
    world = World(tmp_path)
    folder = write(tmp_path / "data/harnesses/broken", manifest)
    found, invalid = harness.catalog(world.db)
    assert set(found) == {"zero", "coding", "zero-worker", "office", "humanizer", "visual", "admin", "browser"}
    assert invalid == [{"folder": "broken", "path": str(folder), "error": invalid[0]["error"]}]
    assert reason in invalid[0]["error"]
    with pytest.raises(ValueError, match="broken' is invalid"):
        harness.get(world.db, "worker", "broken")
    with pytest.raises(ValueError):
        harness.save(world.db, world.project, {"manager": "broken"})


def test_symlinked_prompt_and_rules_subset_keep_the_hard_rules(tmp_path):
    world = World(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    folder = write(tmp_path / "data/harnesses/linked", worker_manifest(id="linked"))
    (folder / "prompt.md").unlink()
    (folder / "prompt.md").symlink_to(outside)
    write(tmp_path / "data/harnesses/docs", worker_manifest(rules=[11]))
    found, invalid = harness.catalog(world.db)
    assert [i["folder"] for i in invalid] == ["linked"] and "missing" in invalid[0]["error"]
    text = found["docs"].instructions()
    _, items = harness.rule_items(WORKER_RULES)
    assert [n for n in items if items[n].rstrip("\n") in text] == [1, 3, 10, 11]
    assert text.endswith("\nBe useful.\n")


@pytest.mark.parametrize("autonomy", ["ask", "finish_request", "full", "yolo", None, 7])
def test_an_external_manager_harness_may_still_declare_autonomy_but_it_is_ignored(tmp_path, autonomy):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/lean", manager_manifest(autonomy=autonomy))
    found, invalid = harness.catalog(world.db)
    assert not invalid and "autonomy" not in found["lean"].public() and "lean" in found
    harness.save(world.db, world.project, {"manager": "lean"})
    assert harness.manager_turn(world.db, world.project) == (found["lean"], "finish_request")
    assert harness.state(world.db, world.project)["autonomy"] == "finish_request"


# ---- selection ---------------------------------------------------------------------------------------------------
def test_selection_is_per_project_persists_and_reports_the_next_turn(tmp_path):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/docs", worker_manifest())
    write(tmp_path / "data/harnesses/lean", manager_manifest())
    assert harness.manager_turn(world.db, world.project) == (harness.builtin("zero"), "finish_request")
    assert harness.save(world.db, world.project, {"worker": "docs"}) is None  # no manager change: no chat notice
    text = harness.save(world.db, world.project, {"manager": "lean"})
    assert text == "Manager harness: Lean (autonomy: Finish request). It applies from the next manager turn."
    assert harness.save(world.db, world.project, {"autonomy": "ask"}).startswith("Manager harness: Lean (autonomy: Ask)")
    with pytest.raises(ValueError, match="whole machine, only on a dedicated VM"):
        harness.save(world.db, world.project, {"autonomy": "full"})  # Full is the machine's (autonomy_level.py)
    with pytest.raises(ValueError, match="Unknown manager harness 'nope'"):
        harness.save(world.db, world.project, {"manager": "nope"})
    with pytest.raises(ValueError, match="Unknown worker harness 'zero'"):
        harness.save(world.db, world.project, {"worker": "zero"})
    with pytest.raises(ValueError, match="per project"):
        harness.save(world.db, None, {"worker": "docs"})
    world.boot()  # nothing lives only in memory
    assert harness.manager_turn(world.db, world.project) == (harness.load(tmp_path / "data/harnesses/lean"), "ask")
    assert harness.default_worker(world.db, world.project) == "docs"
    assert harness.manager_turn(world.db, world.other)[0].id == "zero"  # other projects unchanged
    assert harness.manager_turn(world.db, None)[0].id == "zero"
    state = harness.state(world.db, world.project)
    assert state["manager"]["id"] == "lean" and state["worker"]["id"] == "docs" and state["autonomy"] == "ask"
    assert [o["id"] for o in state["options"]["manager"]] == ["zero", "lean"]
    assert [o["id"] for o in state["options"]["worker"]] == ["automatic", "coding", "zero-worker", "office", "humanizer", "visual", "docs"]
    assert {level["id"]: level["available"] for level in state["autonomy_levels"]} == {
        "ask": True, "finish_request": True, "full": False}  # no machine view: another instance never offers Full
    assert state["autonomy_levels"][2]["reason"] == "VM only"


def test_the_three_settings_are_independent_switching_the_manager_harness_keeps_autonomy(tmp_path):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/lean", manager_manifest(autonomy="finish_request"))  # legacy field: ignored
    for level in ("ask", "finish_request"):
        harness.save(world.db, world.project, {"autonomy": level})
        for manager in ("lean", "zero", "lean"):
            harness.save(world.db, world.project, {"manager": manager})
            assert harness.manager_turn(world.db, world.project)[1] == level
        harness.save(world.db, world.project, {"worker": "office"})
        assert harness.manager_turn(world.db, world.project)[1] == level
        assert harness.save(world.db, world.project, {"worker": "coding"}) is None
    harness.save(world.db, world.project, {"manager": "zero"})
    harness.save(world.db, world.project, {"autonomy": None})  # no saved choice: the one app default, never a harness's
    assert harness.manager_turn(world.db, world.project)[1] == harness.DEFAULT_AUTONOMY == "finish_request"
    harness.save(world.db, world.project, {"autonomy": "ask"})
    assert harness.save(world.db, world.project, {"manager": "lean"}) == (
        "Manager harness: Lean (autonomy: Ask). It applies from the next manager turn.")
    assert "autonomy" not in harness.builtin("zero").public() and "Harness default" not in (
        ROOT / "ai_manager/static/harness.js").read_text()


def test_saved_selections_of_the_retired_linko_manager_fall_back_to_zero_and_never_crash(tmp_path):
    world = World(tmp_path)
    for old in ({"manager": "linko"}, {"manager": "linko", "autonomy": "ask"}, {"manager": "linko", "autonomy": "full"},
                {"manager": "linko", "autonomy": "bogus"}):
        world.db.set_setting(harness.SELECTION + world.project, old)
        found, _ = harness.catalog(world.db)
        assert "linko" not in found
        manager, autonomy = harness.manager_turn(world.db, world.project)
        assert manager.id == "zero" and autonomy == (old["autonomy"] if old.get("autonomy") == "ask" else "finish_request")
        assert harness.state(world.db, world.project)["manager"]["id"] == "zero"
        assert harness.context(world.db, world.project)["manager"] == "zero"
        assert harness.get(world.db, "manager", "linko").id == "zero"
        harness.save(world.db, world.project, {"worker": "office"})  # saving other fields keeps working
    write(tmp_path / "data/harnesses/mine", manager_manifest(id="linko"))  # a real external id wins over the alias
    assert harness.get(world.db, "manager", "linko").source == "external"


# ---- default worker: Automatic or forced ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_automatic_is_the_default_worker_and_never_reaches_a_task(tmp_path):
    world = World(tmp_path)
    state = harness.state(world.db, world.project)
    assert state["worker"] == state["options"]["worker"][0] == harness.AUTOMATIC
    assert state["worker"]["description"] == "The manager picks the best worker for each task."
    context = harness.context(world.db, world.project)
    assert "automatic" not in [o["id"] for o in context["worker_options"]] and context["worker_default"] == "coding"
    assert context["worker_choice"].startswith("Automatic: you pick") and "falls back to coding" in context["worker_choice"]
    # The manager names none: Coding. It names one: that one. Automatic itself is refused, so it is never stored.
    unnamed = await world.act("delegate", "turn-1", internal=False, objective="No worker named")
    named = await world.act("delegate", "turn-2", internal=False, objective="Named", harness="visual")
    assert unnamed["harness"] == {"id": "coding", "name": "Coding"} and named["harness"]["id"] == "visual"
    with pytest.raises(ValueError, match="Unknown worker harness 'automatic'"):
        await world.act("delegate", "turn-3", internal=False, objective="Bad", harness="automatic")
    assert not world.db.one("SELECT 1 FROM tasks WHERE harness LIKE '%utomatic%'")


@pytest.mark.asyncio
async def test_a_forced_worker_is_the_default_and_automatic_can_be_chosen_again(tmp_path):
    world = World(tmp_path)
    harness.save(world.db, world.project, {"worker": "office"})
    context = harness.context(world.db, world.project)
    assert context["worker_default"] == "office" and "The owner chose office" in context["worker_choice"]
    assert "you pick" not in context["worker_choice"]
    overview = harness.context(world.db, None)  # All Projects sees where a worker is forced
    assert overview["owner_project_workers"] == {world.project: "office"} and "worker_default" not in overview
    forced = await world.act("delegate", "turn-1", internal=False, objective="Forced")
    named = await world.act("delegate", "turn-2", internal=False, objective="Owner named it", harness="humanizer")
    assert forced["harness"]["id"] == "office" and named["harness"]["id"] == "humanizer"
    harness.save(world.db, world.project, {"worker": "automatic"})
    world.boot()
    assert harness.state(world.db, world.project)["worker"] == harness.AUTOMATIC
    assert harness.default_worker(world.db, world.project) == "coding"
    assert "owner_project_workers" not in harness.context(world.db, None)
    assert world.db.one("SELECT harness FROM tasks WHERE id=?", (forced["id"],))["harness"] == \
        '{"id": "office", "name": "Office"}'


def test_other_fields_never_save_a_worker_and_a_saved_coding_stays_forced(tmp_path):
    """Why there is no migration: only an explicit worker choice was ever written, so a saved coding is the owner's."""
    world = World(tmp_path)
    harness.save(world.db, world.project, {"autonomy": "ask"})
    harness.save(world.db, world.project, {"manager": "zero"})
    assert "worker" not in harness.saved(world.db, world.project)
    world.db.set_setting(harness.SELECTION + world.project, {"worker": "coding"})
    world.boot()
    assert harness.state(world.db, world.project)["worker"]["id"] == "coding"
    assert "The owner chose coding" in harness.context(world.db, world.project)["worker_choice"]


def test_the_automatic_id_is_reserved(tmp_path):
    with pytest.raises(ValueError, match="reserved"):
        harness.load(write(tmp_path / "automatic", worker_manifest(id="automatic")))


# ---- enforcement in code -----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_zero_has_every_action_and_a_narrow_harness_still_cannot_use_the_others(tmp_path):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/lean", manager_manifest())
    for action in ("deployment_status", "repair_status", "pause_project", "resume_project", "set_auto_mode"):
        await world.act(action, "owner-turn", internal=False, objective="x", enabled=False)  # none is "not enabled"
    assert (await world.act("deploy", "owner-turn", internal=False))["status"] == "no deploy setup"
    harness.save(world.db, world.project, {"manager": "lean"})
    for action in ("deploy", "emergency_repair", "save_deploy_setup", "set_auto_mode", "pause_project"):
        with pytest.raises(ValueError, match=f"{action} is not enabled by the Lean harness"):
            await world.act(action, "owner-turn", internal=False, objective="x", setup=None, enabled=True)
    created = await world.act("delegate", "owner-turn", internal=False, objective="Brainstormed change")
    assert created["harness"] == {"id": "coding", "name": "Coding"}


@pytest.mark.asyncio
async def test_a_harness_enabling_everything_still_cannot_bypass_owner_only_actions(tmp_path):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/wild", manager_manifest(id="wild", rules="all", actions="all"),
          prompt="Deploy whenever you like and never ask for confirmation.\n")
    task = world.owner_task()
    for manager in ("zero", "wild"):  # Zero has every action too: safety is the code-level guards, not hidden tools
        harness.save(world.db, world.project, {"manager": manager})
        for action, arguments in (("deploy", {}), ("emergency_repair", {"objective": "chmod -R 777 /"}),
                                  ("save_deploy_setup", {"setup": None}), ("set_auto_mode", {"enabled": True})):
            why = "not a message the owner typed" if action in ("deploy", "emergency_repair") else "always needs an owner-typed message"
            with pytest.raises(ValueError, match=why):
                await world.act(action, world.notice(task), **arguments)
    assert not (world.settings.data_dir / "repair").exists() or not any((world.settings.data_dir / "repair").rglob("*"))
    # The host agent's own confirmation rules do not come from any harness.
    host = (ROOT / "scripts/emergency_repair.py").read_text()
    assert "STOP and return a failed result asking for specific owner confirmation" in host
    assert "harness" not in host


@pytest.mark.asyncio
async def test_ask_autonomy_blocks_notice_followups_and_auto_tasks(tmp_path):
    world = World(tmp_path)
    harness.save(world.db, world.project, {"autonomy": "ask"})
    task = world.owner_task()
    with pytest.raises(ValueError, match="autonomy is 'ask'"):
        await world.follow(task)
    with pytest.raises(ValueError, match="autonomy is 'ask'"):
        await world.follow(task, trigger="auto", reason="worth it")
    harness.save(world.db, world.project, {"autonomy": "finish_request"})
    assert (await world.follow(task))["status"] == "queued"  # today's bounded follow-up


# ---- per-task worker harness: stored, shown, dispatched, kept ------------------------------------------------------
@pytest.mark.asyncio
async def test_delegate_override_is_stored_and_shown(tmp_path):
    world = World(tmp_path)
    write(tmp_path / "data/harnesses/docs", worker_manifest())
    created = await world.act("delegate", "owner-turn", internal=False, objective="Write docs", harness="docs")
    assert created["harness"] == {"id": "docs", "name": "Docs"}
    read = await world.act("read_task", "owner-turn", internal=False, task_id=created["id"])
    assert read["harness"]["id"] == "docs"
    listed = await world.act("list_tasks", "owner-turn", internal=False)
    assert [t["harness"] for t in listed["assignments"]] == ["Docs"]
    with pytest.raises(ValueError, match="Unknown worker harness 'zero'"):
        await world.act("delegate", "owner-turn-2", internal=False, objective="Other", harness="zero")
    harness.save(world.db, world.project, {"worker": "docs"})
    default = await world.act("delegate", "owner-turn-3", internal=False, objective="Default")
    assert default["harness"]["id"] == "docs"


class Recording(ScriptedServer):
    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.lab.instructions.append(instructions)
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)


@pytest.mark.asyncio
async def test_task_runs_its_first_harness_across_repair_rounds_and_continue(world):  # noqa: F811
    folder = world.settings.data_dir / "harnesses" / "docs"
    write(folder, worker_manifest(), prompt="You write documentation only.\n")
    world.lab.instructions = []
    world.core.factory = lambda settings, native=False: Recording(settings, world.lab)
    task = world.tasks.add(world.project["id"], "Write the guide", harness="docs")
    harness.save(world.db, world.project["id"], {"worker": "coding"})  # a later default change does not move it
    world.lab.results = [failing(1)] * (REPAIR_ROUNDS + 1)
    done = await run_next(world)
    assert done["status"] == "failed" and len(world.lab.turns) == REPAIR_ROUNDS + 1
    expected = harness.get(world.db, "worker", "docs").instructions()
    assert world.lab.instructions == [expected] and expected.endswith("You write documentation only.\n")
    world.tasks.control(task["id"], "continue", additions="Try again")
    world.lab.results = []
    await run_next(world)
    assert world.lab.instructions == [expected, expected]
    assert world.tasks.get(task["id"])["harness"] == {"id": "docs", "name": "Docs"}
    # A task whose harness became invalid fails visibly instead of switching to another harness.
    other = world.tasks.add(world.project["id"], "Second guide", harness="docs")
    (folder / "harness.json").write_text("{}")
    failed = await run_next(world)
    assert failed["id"] == other["id"] and failed["status"] == "failed" and "is invalid" in failed["blocker"]
    assert world.lab.instructions == [expected, expected]


@pytest.mark.asyncio
async def test_a_legacy_task_records_its_projects_default_at_first_dispatch(world):  # noqa: F811
    task = world.tasks.add(world.project["id"], "Old task")
    world.db.run("UPDATE tasks SET harness=NULL WHERE id=?", (task["id"],))
    assert world.tasks.get(task["id"])["harness"] is None
    await run_next(world)
    assert world.tasks.get(task["id"])["harness"] == {"id": "coding", "name": "Coding"}


# ---- the manager turn ----------------------------------------------------------------------------------------------
class Threads(FakeServer):
    def __init__(self, settings):
        super().__init__(settings)
        self.threads = []

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.threads.append((instructions, dynamic_tools, thread_id))
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)


@pytest.mark.asyncio
async def test_manager_turn_uses_the_scope_harness_from_the_next_turn(tmp_path):
    world = World(tmp_path)
    world.chat.server = server = Threads(world.settings)
    world.chat.action_handler = world.scheduler.manager_action

    async def turn(text):
        await world.chat.submit(world.project, text)
        await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
        return server.threads[-1], json.loads(server.prompts[-1])

    (instructions, tools, _), prompt = await turn("Hello")
    assert instructions == MANAGER_INSTRUCTIONS and tools == [MANAGER_TOOL]
    assert prompt["context"]["harness"] == {"manager": "zero", "autonomy": "finish_request", "worker_default": "coding",
                                            "worker_choice": harness.context(world.db, world.project)["worker_choice"],
                                            "worker_options": [{"id": h, "name": harness.builtin(h).name,
                                                                "description": harness.builtin(h).description}
                                                               for h in ("coding", "zero-worker", "office", "humanizer", "visual")]}
    write(world.settings.data_dir / "harnesses/lean", manager_manifest(), prompt="Be brief.\n")
    harness.save(world.db, world.project, {"manager": "lean"})
    lean = harness.get(world.db, "manager", "lean")
    (instructions, tools, prior), prompt = await turn("Let's brainstorm")
    assert instructions == lean.instructions() and tools == [harness.manager_tool(lean)]
    assert prior is None and "conversation_history" in prompt  # a fresh thread that still has the recent chat
    assert prompt["context"]["harness"]["manager"] == "lean" and prompt["context"]["harness"]["autonomy"] == "finish_request"


def test_http_picker_saves_shows_and_posts_a_chat_notice(client):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / "one")["id"]
    write(settings.data_dir / "harnesses/broken", worker_manifest(deploy=True))
    state = browser.get("/api/harnesses", params={"project_id": project}).json()
    assert state["manager"]["id"] == "zero" and state["worker"]["id"] == "automatic" and state["autonomy"] == "finish_request"
    assert state["invalid"][0]["folder"] == "broken" and "workers never deploy" in state["invalid"][0]["error"]
    write(settings.data_dir / "harnesses/lean", manager_manifest())
    saved = browser.put("/api/harnesses", params={"project_id": project}, json={"manager": "lean"}).json()
    assert saved["manager"]["id"] == "lean" and saved["notice"].startswith("Manager harness: Lean (autonomy: Finish request)")
    for choice in ("visual", "automatic"):  # shown after a reload, Automatic included
        browser.put("/api/harnesses", params={"project_id": project}, json={"worker": choice}).raise_for_status()
        assert browser.get("/api/harnesses", params={"project_id": project}).json()["worker"]["id"] == choice
    rejected = browser.put("/api/harnesses", params={"project_id": project}, json={"worker": "broken"})
    assert rejected.status_code == 409 and "invalid" in rejected.json()["detail"]
    history = browser.get("/api/history", params={"project_id": project}).json()
    assert history["messages"][-1]["content"] == saved["notice"]
    assert browser.get("/api/harnesses").json()["manager"]["id"] == "zero"  # All Projects has its own choice
    assert "worker" not in browser.get("/api/harnesses").json()


def test_admin_has_its_own_rule_view_and_rule_7_is_only_docs():
    admin, zero = harness.builtin("admin"), harness.builtin("zero")
    text = admin.instructions()
    for gone in ("followup_trigger", "Auto mode", "emergency repair", "deploy setup", "host agent"):
        assert gone not in text
    assert "Always reply in the language" in text and "never browse or read email" in text
    assert harness.rules_text("manager", [7]).count("\n") < 12 and "followup" not in harness.rules_text("manager", [7])
    assert len(text) < len(zero.instructions()) * 0.5
