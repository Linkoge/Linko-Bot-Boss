"""Office mode routing: measured light/heavy requests, and the O button's Opus-only turns and tasks (saved, durable, never
another model), with Main unchanged. Disposable data; the models are protocol fixtures."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from test_core import Lab, ScriptedServer, failing, limited_by, run_next, world  # noqa: F401
from test_instance_models import pair  # noqa: F401
from test_minimal_flow import NativeFixture, system  # noqa: F401
from test_office_harness import book, office  # noqa: F401
from test_recovery import Faults, FaultServer

from ai_manager import harness, model_settings, office_work, writing
from ai_manager.chat import Chat
from ai_manager.claude_host import helpers
from ai_manager.core import Core, Tasks
from ai_manager.fence import hold
from ai_manager.orchestration import Scheduler
from ai_manager.pipeline import Pipeline

SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"
MODELS = ("claude-haiku-5-5", SONNET, "claude-opus-5-5", OPUS)
SAVED = {"revision": 1, "manager": {"model": SONNET, "effort": "medium"},
         "worker": {"mode": "automatic", "provider": "claude", "favor_savings": False}}
LOW = {"model": OPUS, "effort": "low"}


def catalog(models=MODELS):
    return [{"model": m, "displayName": m, "isDefault": m == SONNET, "defaultReasoningEffort": "medium",
             "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high")]} for m in models]


class ClaudeFaults(Faults):
    """Scripted outcomes; `routes` is the (model, effort) each manager turn was really started with."""

    def __init__(self, outcomes=(), models=MODELS):
        super().__init__(outcomes)
        self.models, self.routes = models, []

        async def record(server, params, prompt):
            self.routes.append((params["model"], params["effort"]))
        self.on_start = record

    def factory(self, settings, native=False):
        server = FaultServer(settings, self, native)
        server.catalog = catalog(self.models)
        return server


@pytest.fixture
def desk(system):  # noqa: F811
    """An office-mode chat on one project whose saved manager is Sonnet medium."""
    db, registry, chat, settings = system
    db.set_setting(model_settings.KEY, SAVED)
    project = registry.list()[0]["id"]

    def reopen(faults):  # a new service process on the same data
        chat = Chat(db, registry, faults.factory(settings))
        chat.restricted = True
        chat.office.owner_message = lambda *args: False  # no title call: only manager turns reach the model
        return chat
    return SimpleNamespace(db=db, registry=registry, settings=settings, project=project, reopen=reopen)


async def idle(chat):
    while chat.jobs:
        await asyncio.gather(*list(chat.jobs.values()), return_exceptions=True)


def turn(desk, receipt):
    return desk.db.one("SELECT * FROM executions WHERE id=?", (receipt["execution_id"],))


def scheduler(desk, chat):
    desk.settings.restricted = True
    core = Core(desk.db, desk.registry, desk.settings, Pipeline(desk.db, desk.registry, True), NativeFixture)
    return Scheduler(desk.db, desk.registry, desk.settings, core, chat)


def call(chat, project, execution, **arguments):
    return {"tool": "manager_action", "arguments": arguments, "conversation_id": chat.conversation(project)["id"],
            "manager_execution_id": execution, "callId": "c-" + str(time.time_ns())}


# ---- measured size ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,handling", [
    ("a" * 79_000, "light"), ("a" * 80_000, "heavy"),
    ("ა" * 31_900, "light"), ("ა" * 32_000, "heavy"),  # Georgian: the same length costs far more tokens than English
    ("Dear Nino, please confirm Friday.", "light"),
])
def test_light_and_heavy_follow_the_measured_tokens(system, text, handling):  # noqa: F811
    size = office_work.request_size(system[0], text, [])
    assert size["handling"] == handling and size["total_tokens"] == size["message_tokens"]
    assert office_work.HEAVY_TOKENS == office_work.tool.SMALL_TOKENS == 20000


def test_files_count_together_and_an_unmeasured_one_is_never_light(system):  # noqa: F811
    db = system[0]
    for key, size in {"a": 12000, "b": 9000, "c": 10}.items():
        db.set_setting(office_work.SIZE + key, {"tokens": size})
    db.set_setting(office_work.SIZE + "scan", {"not_measured": "scanned"})
    item = lambda key, **more: {"id": key, "name": key + ".txt", **more}  # noqa: E731
    size = lambda *items: office_work.request_size(db, "Translate", items)["handling"]  # noqa: E731
    assert size(item("a")) == "light" and size(item("a"), item("b")) == "heavy"
    assert size(item("c"), item("scan")) == "not_measured" and size(item("a"), item("b"), item("scan")) == "heavy"
    assert size(item("new")) == "not_measured"  # no measurement yet is not a small file
    many = [item("c", native_image=image) for image in (False,) * office_work.MANY_FILES]
    assert size(*many) == "heavy" and size(*many[1:]) == "light"
    assert size(*[item("c", native_image=True)] * office_work.MANY_FILES) == "light"  # photos are not documents


def blank_pdf(path):
    path.write_bytes(b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>"
                     b"endobj\n3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]>>endobj\n"
                     b"trailer<</Root 1 0 R>>\n%%EOF\n")
    return path


def test_files_are_measured_with_the_office_tool_or_say_why_not(tmp_path):
    text = tmp_path / "letter.txt"
    text.write_text("გამარჯობა ნინო. " * 500, encoding="utf-8")
    assert office_work.measure_file({"path": str(text)}) == {"tokens": office_work.tool.estimate_tokens(text.read_text())}
    assert "not_measured" in office_work.measure_file({"path": str(blank_pdf(tmp_path / "scan.pdf"))})
    (tmp_path / "sheet.xlsx").write_bytes(b"PK\0\0\0")
    assert "no text" in office_work.measure_file({"path": str(tmp_path / "sheet.xlsx")})["not_measured"]
    assert "not_measured" in office_work.measure_file({"path": str(tmp_path / "missing.txt")})
    assert "Word" in office_work.measure_file({"path": "/x/a.docx"})["not_measured"]  # extraction failed on upload
    assert office_work.measure_file({"path": "/x/a.docx", "text_path": str(text)})["tokens"] > 1000
    assert office_work.measure_file({"path": "/x/a.png", "native_image": True}) == {"tokens": office_work.IMAGE_TOKENS}


@pytest.mark.asyncio
async def test_the_manager_gets_sizes_and_the_office_writing_rules_once(desk, tmp_path):
    faults = ClaudeFaults()
    chat = desk.reopen(faults)
    writing.save(desk.db, {"samples": {"en": "I write short. I like it that way."}})
    conversation, path = chat.conversation(desk.project)["id"], tmp_path / "long.txt"
    path.write_text("word " * 20_000)
    first = await chat.submit(desk.project, "Summarise the file")
    desk.db.set_setting("execution_attachments:" + first["execution_id"], [
        {"id": "f1", "name": "long.txt", "mime": "text/plain", "path": str(path)}])
    await idle(chat)
    await chat.submit(desk.project, "And a short thank you note")
    await idle(chat)
    prompt, later = faults.calls
    assert prompt["request_size"]["handling"] == "heavy" and prompt["request_size"]["files"][0]["tokens"] > 20_000
    assert prompt["context"]["chat_files"]["files"][0]["tokens"] > 20_000
    work = prompt["context"]["office_work"]
    assert work["writing_rules"].startswith("# Writing style") and work["writing_rules"] in harness.builtin("office").prompt
    assert "# Reply" not in work["writing_rules"] and "delve" in work["writing_rules"]
    assert work["writing_style"]["samples"]["en"]["sample"].startswith("I write short")
    assert later["request_size"]["handling"] == "light" and "files" not in later["request_size"]
    assert "office_work" not in later.get("context_updates", {})  # unchanged rules are not sent again
    assert desk.db.one("SELECT id FROM conversations WHERE project_id=?", (desk.project,))["id"] == conversation


@pytest.mark.asyncio
async def test_main_prompt_and_history_carry_nothing_of_it(system):  # noqa: F811
    db, registry, chat, settings = system
    faults = ClaudeFaults()
    chat.server = faults.factory(settings)
    db.set_setting(model_settings.KEY, SAVED)
    project = registry.list()[0]["id"]
    await chat.submit(project, "Write a letter")
    await idle(chat)
    assert "request_size" not in faults.calls[0] and "office_work" not in faults.calls[0]["context"]
    history = chat.history(project)
    assert "opus" not in history and all("opus" not in m for m in history["messages"])
    with pytest.raises(ValueError, match="only in office mode"):
        await chat.submit(project, "Important", opus=True)


def test_main_server_rejects_the_flag_and_an_instance_on_codex_says_why(pair):  # noqa: F811
    owner, client, *_ = pair
    assert owner.post("/api/chat", json={"content": "Hi", "opus": True}).status_code == 403
    refused = client.post("/api/chat", json={"content": "Hi", "opus": True})  # this instance's provider is Codex
    assert refused.status_code == 409 and "Claude" in refused.text
    assert client.get("/api/history").json()["opus"]["available"] is False
    assert not pair[3].state.db.all("SELECT 1 FROM messages")


# ---- the marked manager turn -----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_queued_marked_message_runs_on_opus_low_and_the_next_one_on_the_saved_choice(desk):
    faults = ClaudeFaults()
    chat = desk.reopen(faults)
    receipts = [await chat.submit(desk.project, text, opus=opus, request_id="request-number-" + text)
                for text, opus in (("first", False), ("second", True), ("third", False))]
    assert await chat.submit(desk.project, "second", opus=True, request_id="request-number-second") == receipts[1]
    while not all(turn(desk, r)["finished_at"] for r in receipts):
        await idle(chat)
        await chat.recover()
    assert faults.routes == [(SONNET, "medium"), (OPUS, "low"), (SONNET, "medium")]
    assert [m["opus"] for m in chat.history(desk.project)["messages"] if m["role"] == "user"] == [False, True, False]
    assert desk.db.setting(model_settings.KEY) == SAVED  # the button never changes the settings


@pytest.mark.asyncio
async def test_the_mark_survives_a_deploy_hold_a_restart_and_a_limit_retry(desk):
    chat = desk.reopen(ClaudeFaults())
    with hold(desk.db.path.parent):
        receipt = await chat.submit(desk.project, "Held", opus=True)
        assert not turn(desk, receipt)  # nothing starts during the deploy
        assert chat.history(desk.project)["messages"][0]["opus"] is True
    limited = ClaudeFaults(["usage"])
    chat = desk.reopen(limited)  # the restarted service
    await chat.recover()
    await idle(chat)
    waiting = turn(desk, receipt)
    assert limited.routes == [(OPUS, "low")] and waiting["status"] == "recovering" and waiting["retry_at"]
    after = ClaudeFaults()
    after.turns = limited.turns
    chat = desk.reopen(after)
    desk.db.run("UPDATE executions SET retry_at=? WHERE id=?", (time.time() - 1, receipt["execution_id"]))  # the limit is over
    await chat.recover()
    await idle(chat)
    assert after.routes == [(OPUS, "low")] and turn(desk, receipt)["status"] == "completed"


@pytest.mark.asyncio
async def test_without_opus_the_turn_fails_plainly_and_nothing_else_answers(desk):
    faults = ClaudeFaults(models=("claude-haiku-5-5", SONNET))
    chat = desk.reopen(faults)
    receipt = await chat.submit(desk.project, "Important", opus=True)
    await idle(chat)
    assert faults.routes == [] and turn(desk, receipt)["status"] == "failed"
    assert "Opus is not available" in turn(desk, receipt)["error"]


# ---- tasks -----------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tasks_of_a_marked_message_are_pinned_to_opus_low(desk):
    chat = desk.reopen(ClaudeFaults())
    marked, plain = (await chat.submit(desk.project, "Important", opus=True))["execution_id"], "plain-turn"
    manager, project = scheduler(desk, chat), desk.project
    ask = lambda execution, **a: manager.manager_action(project, call(chat, project, execution, **a))  # noqa: E731
    task = await ask(marked, action="delegate", objective="Write it", harness="office", model="haiku", effort="high")
    assert task["worker_route"] == {**LOW, "opus_only": True}
    # Unmarked Office work writes on Opus low by default; a named model and other workers keep the ordinary choice.
    assert (await ask(plain, action="delegate", objective="Small file", harness="office"))["worker_route"] == LOW
    named = await ask(plain, action="delegate", objective="As the owner asked", harness="office", model="sonnet", effort="low")
    assert named["worker_route"] == {"model": SONNET, "effort": "low"}
    code = await ask(plain, action="delegate", objective="Fix a typo", model=SONNET, effort="low")
    assert code["worker_route"]["model"] == SONNET
    # The same words again in a marked message never reuse the ordinary queued task.
    again = await ask(marked, action="delegate", objective="As the owner asked", harness="office")
    assert again["id"] != named["id"] and again["worker_route"]["opus_only"]
    # A marked message that continues an earlier task moves it to Opus as well.
    desk.db.run("UPDATE tasks SET state='done' WHERE id=?", (code["id"],))
    moved = await ask(marked, action="continue", task_id=code["id"], details="Also the title")
    assert moved["worker_route"] == {**LOW, "opus_only": True}
    await idle(chat)


@pytest.mark.asyncio
async def test_the_report_on_a_marked_task_stays_on_opus_without_a_badge(desk):
    faults = ClaudeFaults()
    chat = desk.reopen(faults)
    for pin, route in (({**LOW, "opus_only": True}, (OPUS, "low")), (LOW, (SONNET, "medium"))):
        task = Tasks(desk.db).add(desk.project, f"Work {len(faults.routes)}", chat.conversation(desk.project)["id"],
                                  model_route=pin)
        desk.db.run("UPDATE tasks SET state='done' WHERE id=?", (task["id"],))
        desk.db.run("INSERT INTO executions(id,task_id,project_id,agent_id,status,output,error,started_at,finished_at,delivery) "
                    "VALUES(?,?,?,'execution','done','Done.','',1,2,'pending')", ("run-" + task["id"], task["id"], desk.project))
        await chat.deliver_results()
        await idle(chat)
        assert faults.routes[-1] == route
    assert not any(m["opus"] for m in chat.history(desk.project)["messages"])


class RecordingServer(ScriptedServer):
    def __init__(self, settings, lab):
        super().__init__(settings, lab)
        self.catalog = catalog(lab.models)

    async def request(self, method, params, timeout=30):
        if method == "turn/start":
            self.lab.params.append(params)
        return await super().request(method, params, timeout)


class ClaudeLab(Lab):
    models = MODELS

    def __init__(self):
        super().__init__()
        self.params = []

    def factory(self, settings, native=False):
        return RecordingServer(settings, self)


@pytest.fixture
def instance(world):  # noqa: F811
    lab = ClaudeLab()
    world.settings.restricted = True
    world.db.set_setting(model_settings.KEY, SAVED)
    world.deployable(False)
    world.lab = lab
    world.core = Core(world.db, world.registry, world.settings, world.pipeline, lab.factory, gate=lab.gate)
    return world


@pytest.mark.asyncio
async def test_a_marked_task_keeps_opus_through_a_limit_a_restart_and_a_repair_round(instance):
    task = instance.tasks.add(instance.project["id"], "Important change", model_route={**LOW, "opus_only": True})
    instance.lab.actions = [limited_by({"codexErrorInfo": "usageLimitExceeded", "resetsAt": time.time() + 9000})]
    assert (await run_next(instance))["state"] == "queued"
    instance.db.run("UPDATE tasks SET retry_at=NULL WHERE id=?", (task["id"],))
    lab = instance.lab
    instance.core = Core(instance.db, instance.registry, instance.settings, instance.pipeline, lab.factory, gate=lab.gate)
    lab.results = [failing(1)]
    done = await run_next(instance)
    assert done["state"] == "done" and done["rounds"] == 1 and len(lab.params) >= 3
    for params in lab.params:
        assert (params["model"], params["effort"], params["onlyModel"]) == (OPUS, "low", OPUS)
    ordinary = instance.tasks.add(instance.project["id"], "Next change", model_route={"model": SONNET, "effort": "medium"})
    await run_next(instance)
    assert lab.params[-1]["model"] == SONNET and "onlyModel" not in lab.params[-1] and ordinary["id"] != task["id"]


@pytest.mark.asyncio
async def test_a_marked_task_waits_with_a_reason_when_opus_is_gone(instance):
    instance.tasks.add(instance.project["id"], "Important change", model_route={**LOW, "opus_only": True})
    instance.lab.models = (SONNET,)
    failed = await run_next(instance)
    assert failed["state"] == "failed" and failed["blocker"] and instance.lab.params == []


@pytest.mark.asyncio
async def test_office_tasks_read_chunks_with_a_cheaper_model_only_on_an_instance(instance):
    async def write(root, prompt):
        name = f"Letter {len(instance.lab.params)}.md"
        (root / name).write_text(f"Dear Nino, thank you. {name}\n")
        return "Wrote the letter for the owner."

    async def run(**pin):
        instance.lab.actions = [write]
        instance.tasks.add(instance.project["id"], f"Letter {len(instance.lab.params)}", harness="office",
                           model_route={**LOW, **pin})
        done = await run_next(instance)
        assert done["state"] == "done", done["blocker"]
        return instance.lab.params[-1], json.loads(instance.lab.params[-1]["input"][0]["text"])

    params, prompt = await run()
    assert params["readerModel"] == "sonnet" and params["model"] == OPUS and "onlyModel" not in params
    assert "`reader`" in prompt["managed_helper"]
    params, _ = await run(opus_only=True)
    assert params["readerModel"] and params["onlyModel"] == OPUS
    instance.settings.restricted = False  # Main's Office tasks stay as they are
    params, prompt = await run()
    assert "readerModel" not in params and "managed_helper" not in prompt


def test_the_worker_session_can_use_no_other_model_for_a_marked_task():
    agents, env = helpers({"explorerModel": "sonnet", "readerModel": "sonnet"})
    assert agents["reader"]["model"] == "sonnet" and "Write" in agents["reader"]["tools"]
    assert env == {"ENABLE_PROMPT_CACHING_1H": "1", "OFFICE_READER": "sonnet"}
    agents, env = helpers({"explorerModel": "sonnet", "readerModel": "sonnet", "onlyModel": OPUS, "effort": "low"})
    assert {a["model"] for a in agents.values()} == {OPUS} and env["OFFICE_READER"] == "opus"
    assert {v for k, v in env.items() if k.startswith("ANTHROPIC_DEFAULT_")} == {OPUS}
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "low"
    agents, env = helpers({})  # Main's workers: exactly the explorer and the cache switch
    assert list(agents) == ["explorer"] and env == {"ENABLE_PROMPT_CACHING_1H": "1"}


def test_the_cost_stop_counts_the_model_that_reads_the_chunks(office, tmp_path, monkeypatch):  # noqa: F811
    source, percent = book(tmp_path / "Book.txt", paragraphs=1500), {}
    for reader in ("haiku", "sonnet", "opus"):
        monkeypatch.setattr(office, "READER", reader)
        percent[reader] = office.plan(source, fresh=True)[0]["estimate"]["percent"]
    assert percent["haiku"] < percent["sonnet"] < percent["opus"]
    assert percent["opus"] == office.plan(source, subagents=False, fresh=True)[0]["estimate"]["percent"]
    # A confirmed plan continued on a dearer reader asks again; the same or a cheaper one goes on.
    monkeypatch.setattr(office, "CONFIRM_PERCENT", percent["haiku"] - 1)
    monkeypatch.setattr(office, "READER", "sonnet")
    office.plan(source, fresh=True)
    office.confirm(source, cap=100)
    monkeypatch.setattr(office, "READER", "opus")
    assert any(line.startswith("STOP:") for line in office.plan(source)[1])
    with pytest.raises(office.Stop, match="waiting for the owner"):
        office.handout(source)
    office.confirm(source, cap=100)
    assert office.handout(source)[0].startswith("chunk 1/")
    monkeypatch.setattr(office, "READER", "sonnet")
    assert office.handout(source)[0].startswith("chunk 1/")
