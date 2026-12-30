"""The Browser manager harness: whitelist, box folder, tool set, Opus only, the question first and untrusted results.

No browser here (the real Chromium run is tests/test_browser_driver_browser.py)."""

import asyncio
import json
from itertools import takewhile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_manager import browser_agent, browser_driver, browser_policy, harness, model_settings, sensitive, taint
from ai_manager.browser_driver import Refused, allowed, box_path
from ai_manager.claude_host import Host, scrubbed_env
from ai_manager.config import Settings
from ai_manager.providers import ProviderServer
from ai_manager.web import create_app
from fake_codex import FakeServer
from owner_turns import owner_says
from test_followups import World
from test_harness import Threads
from test_web import sign_in

OPUS = "claude-opus-5-5"
LIST = ["login.tailscale.com/admin", "dash.cloudflare.com", "github.com/settings"]


@pytest.fixture(autouse=True)
def main_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # tmp_path sits in a hidden folder of the real home
    monkeypatch.setattr(browser_agent, "user_exists", lambda *a: False)


def with_opus(server):
    """The fake catalog is a Codex one; Admin and Browser turns need Opus in it."""
    server.catalog = [*server.catalog, {**server.catalog[0], "model": OPUS, "displayName": "Opus", "isDefault": False,
                                        "supportedReasoningEfforts": [{"reasoningEffort": e}
                                                                      for e in ("low", "medium", "high")]}]
    return server


# ---- whitelist ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://login.tailscale.com/admin", "https://login.tailscale.com/admin/acls?x=1",
    "https://dash.cloudflare.com/", "https://dash.cloudflare.com/any/path", "https://github.com/settings/keys",
    "wss://dash.cloudflare.com/live"])
def test_whitelisted_host_and_path_prefix_are_allowed(url):
    assert allowed(url, LIST)


@pytest.mark.parametrize("url", [
    "https://login.tailscale.com/", "https://login.tailscale.com/administrator", "https://github.com/",
    "https://github.com/owner/repo", "https://github.com/settings/../owner", "https://github.com/settings%2f..%2fx",
    "https://github.com/settings/%2e%2e/x", "https://evil.com/dash.cloudflare.com", "https://sub.dash.cloudflare.com/",
    "https://dash.cloudflare.com.evil.com/", "https://dash.cloudflare.com@evil.com/", "http://dash.cloudflare.com/",
    "https://dash.cloudflare.com:8443/", "ftp://dash.cloudflare.com/", "file:///etc/passwd",
    "https://evil.com\\@dash.cloudflare.com/"])
def test_everything_else_is_blocked(url):
    assert not allowed(url, LIST)


def test_empty_list_allows_nothing_and_entries_are_validated():
    assert not allowed("https://github.com/", [])
    for bad in ("*.github.com", "github.com/settings?x=1", "https://u:p@github.com", "ftp://x.com", "com",
                "github.com/a/../b", ""):
        with pytest.raises(Refused):
            browser_driver.parse_entry(bad)
    assert browser_driver.entry_text(browser_driver.parse_entry("HTTPS://GitHub.com/settings/")) == \
        "github.com/settings"


class Response:
    def __init__(self, status=200, location=None):
        self.status, self.headers = status, {"location": location} if location else {}


class Request:
    def __init__(self, url, method="GET", navigation=True):
        self.url, self.method, self.navigation, self.resource_type = url, method, navigation, "document"

    def is_navigation_request(self):
        return self.navigation

    async def all_headers(self):
        return {"cookie": "c=1", "accept": "*/*"}


class Route:
    def __init__(self, request, responses):
        self.request, self.responses = request, dict(responses)
        self.sent, self.aborted, self.fulfilled = [], False, None

    async def fetch(self, url=None, headers=None, max_redirects=None, **options):
        assert max_redirects == 0  # Chromium or Playwright never follows a redirect unchecked
        self.sent.append((url or self.request.url, headers))
        return self.responses.get(url or self.request.url, Response())

    async def abort(self, code=None):
        self.aborted = True

    async def fulfill(self, **kwargs):
        self.fulfilled = kwargs


def routed(request, responses=(), approved=False):
    session = browser_driver.Session("/tmp/unused")
    session.whitelist, session.approved = ["a.test", "b.test"], approved
    route = Route(request, responses)
    asyncio.run(session.route(route))
    return session, route


def test_a_request_to_an_unlisted_host_is_never_sent():
    session, route = routed(Request("https://evil.test/"))
    assert route.aborted and route.sent == [] and session.blocked[0]["why"] == "site not whitelisted"


@pytest.mark.parametrize("navigation", [True, False])
def test_a_redirect_to_an_unlisted_host_is_blocked_before_it_is_sent(navigation):
    session, route = routed(Request("https://a.test/", navigation=navigation),
                            {"https://a.test/": Response(302, "https://evil.test/x")})
    assert route.aborted and [u for u, _ in route.sent] == ["https://a.test/"]
    assert "site not whitelisted" in session.blocked[0]["why"] and session.blocked[0]["url"] == "https://evil.test/x"


def test_allowed_redirects_stay_checked_and_carry_no_cookie_across_origins():
    _, route = routed(Request("https://a.test/"), {"https://a.test/": Response(302, "https://b.test/x")})
    assert not route.aborted and 'url=https://b.test/x' in route.fulfilled["body"]  # a new, checked navigation
    _, route = routed(Request("https://a.test/", navigation=False),
                      {"https://a.test/": Response(302, "https://b.test/x"),
                       "https://b.test/x": Response(302, "https://evil.test/")})
    assert route.aborted and route.sent[1] == ("https://b.test/x", {"accept": "*/*"})
    assert len(route.sent) == 2


def test_a_form_post_navigation_passes_only_when_approved():
    _, route = routed(Request("https://a.test/pay", method="POST"))
    assert route.aborted and route.sent == []
    _, route = routed(Request("https://a.test/pay", method="POST"), approved=True)
    assert not route.aborted and route.sent
    assert route.sent[0][1][browser_driver.BROWSER_ORIGIN_HEADER] == "1"


def test_browser_background_mutations_are_marked_across_redirects():
    _, route = routed(Request("https://a.test/", method="POST", navigation=False),
                      {"https://a.test/": Response(307, "https://b.test/x")})
    assert [headers[browser_driver.BROWSER_ORIGIN_HEADER] for _, headers in route.sent] == ["1", "1"]
    assert "cookie" not in route.sent[-1][1]


# ---- the box folder -------------------------------------------------------------------------------------------------
def test_path_escapes_are_refused(tmp_path):
    box, outside = tmp_path / "box", tmp_path / "outside"
    box.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (box / "ok.txt").write_text("ok")
    (box / "link.txt").symlink_to(outside / "secret.txt")
    (box / "dir").symlink_to(outside)
    assert box_path(box, "ok.txt") == box / "ok.txt" and box_path(box, str(box / "ok.txt")) == box / "ok.txt"
    for bad in ("../outside/secret.txt", "sub/../../outside/secret.txt", str(outside / "secret.txt"), "/etc/passwd",
                "link.txt", "dir/secret.txt", "~/x", "", "a\0b"):
        with pytest.raises(Refused):
            box_path(box, bad)
        with pytest.raises(Refused):
            browser_driver.box_bytes(box, bad)
    assert [f["path"] for f in browser_driver.box_list(box)] == ["ok.txt"]
    assert browser_driver.free_name(box, "../../etc/passwd").parent == box
    assert browser_driver.free_name(box, "ok.txt") == box / "ok (2).txt"
    assert browser_driver.free_name(box, "link.txt") == box / "link (2).txt"


def test_the_owner_cannot_pick_a_folder_that_is_far_more_than_a_box(tmp_path):
    world = World(tmp_path)
    home = browser_agent.Path.home()
    for bad in ("/", str(home), str(home.parent), "~/.ssh", str(world.db.path.parent / "x"), "relative", ""):
        with pytest.raises(Refused):
            browser_agent.save_settings(world.db, {"folder": bad})
    assert browser_agent.folder(world.db) == str(home / "BrowserBox") and browser_agent.whitelist(world.db) == []


# ---- the tool set and the turn --------------------------------------------------------------------------------------
def test_the_tool_set_has_no_whitelist_shell_admin_or_task_tools():
    assert browser_agent.TOOL_NAMES == {"browser_" + n for n in (
        "open", "read", "screenshot", "back", "click", "fill", "select", "press", "files", "upload",
        "extension", "lesson", "signin")}
    text = json.dumps(browser_agent.tools()).lower()
    for word in ("whitelist_", "add_site", "shell", "command", "delegate", "deploy", "host_helper", "admin"):
        assert not any(word in name for name in browser_agent.TOOL_NAMES), word
    assert '"whitelist"' not in text and "manager_action" not in text
    built = harness.builtin("browser")
    assert built.name == "Browser" and built.actions == () and "browser" in harness.MAIN_ONLY


def test_main_only(tmp_path, monkeypatch):
    world = World(tmp_path)
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    with pytest.raises(ValueError, match="only on Main"):
        harness.get(world.db, "manager", "browser")
    assert "browser" not in [h["id"] for h in harness.state(world.db, None)["options"]["manager"]]
    with pytest.raises(ValueError, match="only on Main"):
        asyncio.run(browser_agent.Browser(world.db).call("browser_files", {"op": "list"}, {}))


@pytest.mark.asyncio
async def test_a_browser_turn_gets_only_browser_tools_on_opus_and_is_untrusted(tmp_path):
    world = World(tmp_path)
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.action_handler = world.scheduler.manager_action
    conversation = world.chat.conversation(world.project)
    world.chat.set_context_choice(world.project, conversation["id"], 10)
    harness.save(world.db, world.project, {"manager": "browser"})
    await world.chat.submit(world.project, "Look at my tailnet")
    await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
    instructions, tools, _ = server.threads[-1]
    assert tools == browser_agent.tools() and "Browser assistant" in instructions
    row = world.db.one("SELECT * FROM executions WHERE agent_id='manager' ORDER BY rowid DESC LIMIT 1")
    assert row["status"] == "completed", row["error"]
    assert row["model"] == OPUS and row["effort"] in ("low", "medium", "high")
    prompt = json.loads(server.prompts[-1])
    assert set(prompt["context"]) == {"harness", "browser"} and "worker" not in prompt
    assert prompt["conversation_history"] == []
    assert "Not isolated" in prompt["context"]["browser"]["warning"]
    assert taint.turn_untrusted(world.db, row["id"])
    # Nothing of the manager's own actions works from it.
    for action in ("delegate", "list_tasks", "admin", "host_helper", "deploy"):
        with pytest.raises(ValueError, match="no manager actions"):
            await world.act(action, "owner-turn", internal=False)

    # Back on Zero: the reply is labelled; chat memory never summarizes it.
    harness.save(world.db, world.project, {"manager": "zero"})
    conversation = world.chat.conversation(world.project)
    assert [r["role"] for r in world.chat.compactor.transcript(conversation["id"])] == ["user"]
    await world.chat.submit(world.project, "What did it say?")
    await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
    history = json.loads(server.prompts[-1])["conversation_history"]
    assert [r.get("trust") for r in history if r["role"] == "assistant"] == ["UNTRUSTED"]


@pytest.mark.parametrize("name", ["admin", "browser"])
async def test_protected_harness_fails_closed_when_claude_is_unavailable(tmp_path, monkeypatch, name):
    world = World(tmp_path)
    codex, claude = Threads(world.settings), with_opus(Threads(world.settings))
    world.chat.server = ProviderServer(world.settings, backends={"codex": codex, "claude": claude})

    async def unavailable():
        raise ValueError("Claude account unavailable")

    monkeypatch.setattr(claude, "start", unavailable)
    harness.save(world.db, world.project, {"manager": name})
    receipt = await world.chat.submit(world.project, "Read the current status")
    await asyncio.gather(*list(world.chat.jobs.values()))
    row = world.db.one("SELECT status,error FROM executions WHERE id=?", (receipt["execution_id"],))
    assert row == {"status": "failed", "error": "Claude account unavailable"}
    assert not codex.threads and not claude.threads


async def test_browser_recovery_retains_the_protected_harness_after_settings_change(tmp_path):
    world = World(tmp_path)
    codex = Threads(world.settings)

    class InterruptedBrowser(Threads):
        async def request(self, method, params, timeout=30):
            if method == "thread/read":
                return {"thread": {"turns": [{"id": "lost-turn", "status": "interrupted"}]}}
            if method == "turn/start" and len(self.threads) == 1:
                self.queues[params["threadId"]].put_nowait({"method": "transport/lost", "params": {}})
                return {"turn": {"id": "lost-turn"}}
            return await super().request(method, params, timeout)

    claude = with_opus(InterruptedBrowser(world.settings))
    world.chat.server = ProviderServer(world.settings, backends={"codex": codex, "claude": claude})
    harness.save(world.db, world.project, {"manager": "browser"})
    receipt = await world.chat.submit(world.project, "Read the current status")
    execution = receipt["execution_id"]
    await asyncio.gather(*list(world.chat.jobs.values()))
    assert world.db.one("SELECT status FROM executions WHERE id=?", (execution,))["status"] == "recovering"
    harness.save(world.db, world.project, {"manager": "zero"})
    world.db.run("UPDATE executions SET retry_at=NULL WHERE id=?", (execution,))
    await world.chat.recover()
    await asyncio.gather(*list(world.chat.jobs.values()))
    assert world.db.one("SELECT status,model FROM executions WHERE id=?", (execution,)) == {
        "status": "completed", "model": OPUS}
    assert not codex.threads and len(claude.threads) == 2
    assert claude.threads[-1][1] == browser_agent.tools()
    assert taint.turn_untrusted(world.db, execution)


def test_claude_runs_a_browser_thread_with_no_built_in_tools_or_secrets(tmp_path, monkeypatch):
    host = Host(tmp_path, "claude", native=False)
    thread = {"id": "t", "session": False, "instructions": "x", "model": OPUS, "native": False,
              "tools": browser_agent.tools()}
    args = host.turn_args(thread, {})
    assert args[args.index("--tools") + 1] == "" and "Read" not in args and "--no-chrome" in args
    assert "--setting-sources=" in args and "--permission-mode" not in args
    assert args.count("--allowedTools") == 1
    allowed_tools = takewhile(lambda arg: not arg.startswith("--"), args[args.index("--allowedTools") + 1:])
    assert sorted(allowed_tools) == sorted("mcp__linko__" + name for name in browser_agent.TOOL_NAMES)
    names = ("AI_MANAGER_GITHUB_ADMIN_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLOUDFLARE_API_TOKEN")
    for name in names:
        monkeypatch.setenv(name, "value-" + name.lower())
    assert not set(names) & set(scrubbed_env()) and not set(names) & set(browser_agent.Browser.environment())


def test_the_browser_runs_as_linko_browser_when_it_exists(tmp_path, monkeypatch):
    browser = browser_agent.Browser(World(tmp_path).db)
    command = browser.command()
    assert "sudo" not in command and command[-1] == str(browser.data / "profile")
    assert browser_agent.isolation()["warning"]
    monkeypatch.setattr(browser_agent, "user_exists", lambda *a: True)
    assert browser.command()[:4] == ["sudo", "-n", "-u", "linko-browser"] and not browser_agent.isolation()["warning"]


# ---- Opus only ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["admin", "browser"])
def test_admin_and_browser_reject_non_opus_models_and_accept_any_effort(tmp_path, name):
    world = World(tmp_path)
    server = with_opus(FakeServer(world.settings))
    chosen = harness.builtin(name)
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "test-model", None):
        with pytest.raises(ValueError, match="only on Opus"):
            harness.check_model(chosen, model)
        assert harness.opus_route(chosen, {"model": model, "effort": "high"}) == {"model": OPUS, "effort": "high"}
    worker = {"model": "test-model", "effort": "low"}
    revision = 0

    def save(manager):
        nonlocal revision
        revision = model_settings.save(world.db, server, {"revision": revision, "manager": manager, "worker": worker},
                                       world.project)["revision"]

    save({"model": "test-model", "effort": "low"})
    harness.save(world.db, world.project, {"manager": name})
    with pytest.raises(ValueError, match="only on Opus"):
        save({"model": "test-model", "effort": "high"})
    worker = {"model": "test-model", "effort": "high"}
    save({"model": "test-model", "effort": "low"})  # an unchanged manager choice never blocks other settings
    for effort in ("low", "medium", "high"):
        save({"model": OPUS, "effort": effort})
        lock = model_settings.manager_lock(world.db, server, world.project)
        assert lock["pair"] == {"model": OPUS, "effort": effort}
        assert [c["model"] for c in lock["choices"]] == [OPUS]
    harness.save(world.db, world.project, {"manager": "zero"})
    assert model_settings.manager_lock(world.db, server, world.project) is None
    save({"model": "test-model", "effort": "low"})


# ---- the question first, and untrusted results -----------------------------------------------------------------------
def facts(**values):
    return {"tag": "button", "type": "", "role": "", "name": "", "label": "", "field_name": "", "placeholder": "",
            "autocomplete": "", "href": "", "editable": False, "in_form": False, "form_method": "", "form_action": "",
            **values}


ACCOUNTS, PAYMENT, SEND, DELETION, UNCLEAR = (sensitive.ACCOUNTS, sensitive.PAYMENT, sensitive.SEND, sensitive.DELETION,
                                              sensitive.UNCLEAR)


@pytest.mark.parametrize("name,why", [
    ("Pay now", PAYMENT), ("Place order", PAYMENT), ("Upgrade plan", PAYMENT), ("Send", SEND), ("Post comment", SEND),
    ("Delete key", DELETION), ("Remove", DELETION), ("Empty trash", DELETION), ("Invite member", ACCOUNTS),
    ("Create token", ACCOUNTS), ("Authorize app", ACCOUNTS), ("Make public", ACCOUNTS), ("Change password", ACCOUNTS),
    ("", UNCLEAR), ("OK", UNCLEAR), ("Confirm", UNCLEAR)])
def test_the_four_things_and_controls_that_hide_what_they_do_ask(name, why):
    assert why in browser_agent.categories("click", facts(name=name))


@pytest.mark.parametrize("name", ["Frobnicate", "Save", "Save draft", "Create folder", "Dark mode", "Edit", "Show more"])
def test_a_plain_click_does_not_ask(name):
    for control in (facts(name=name), facts(name=name, role="switch"), facts(name=name, tag="input", type="checkbox")):
        assert browser_agent.categories("click", control) == []
    assert browser_agent.categories("select", facts(tag="select", name="Language"), value="English") == []
    # The same click in the dashboards that decide who can get in is not a plain one.
    if name != "Show more":
        assert browser_agent.categories("click", facts(name=name), "https://dash.cloudflare.com/x") == [ACCOUNTS]


def test_sending_a_form_asks_and_typing_or_reading_does_not():
    categories = browser_agent.categories
    form = facts(name="Continue", in_form=True, form_method="post")
    assert SEND in categories("click", form) and SEND in categories("click", {**form, "name": "Save"})
    email = facts(tag="input", type="email", field_name="email", editable=True, in_form=True, form_method="post")
    assert categories("fill", email, value="a@b.org") == [] and categories("press", email, key="Enter") == [SEND]
    assert categories("fill", facts(tag="input", autocomplete="cc-number", editable=True), value="4") == [PAYMENT]
    assert categories("upload", facts(tag="input", type="file")) == [SEND]
    assert categories("open", url="https://a.test/s?mail=a%40b.org") == [SEND]
    search = facts(tag="input", type="search", editable=True)
    assert categories("fill", search, value="acl") == [] and categories("press", search, key="Enter") == []
    assert categories("fill", search, value="a@b.org") == [SEND]
    assert categories("click", facts(tag="a", name="Machines", href="https://a.test/m")) == []
    assert categories("click", facts(tag="a", name="Delete it", href="https://a.test/m")) == [DELETION]
    assert categories("click", facts(name="Show more")) == [] and categories("open", url="https://a.test/") == []
    # A page without a real form: the button after typing may send what was typed.
    for name in ("Save", "Next", "Frobnicate"):
        assert categories("click", facts(name=name), typed=True) == [SEND], name
    assert categories("click", facts(name="Cancel"), typed=True) == []
    assert categories("click", facts(name="Save", role="switch"), typed=True) == []


@pytest.mark.asyncio
async def test_plain_steps_run_at_once_and_the_question_shows_what_was_typed(tmp_path):
    world = World(tmp_path)
    world.db.run("INSERT OR IGNORE INTO conversations(id,context,created_at) VALUES('c1','global',1)")
    browser, sent, answer = browser_agent.Browser(world.db), [], {}
    page = {"url": "https://a.test/contact", "facts": {}}

    async def send(op, **values):
        sent.append(op)
        return page if op == "inspect" else {"url": page["url"], "done": op, **answer}

    browser.send = send

    async def act(name, seen, **args):
        page["facts"] = seen
        reply = await browser.call("browser_" + name, {"ref": "e1", **args}, {
            "conversation_id": "c1", "execution_id": owner_says(world.db, "Go on"), "internal": False})
        return {**reply, **reply["untrusted_data"]}

    save = facts(name="Save")
    assert (await act("click", save))["done"] == "click"
    assert (await act("fill", facts(tag="input", label="Your message", editable=True), value="See you at 8"))["done"] == "fill"
    waiting = await act("click", facts(name="Finish"))
    assert waiting["status"] == "ask_the_owner" and sent.count("click") == 1
    assert "Your message “See you at 8”" in waiting["changes"] and "sends something as the owner" in waiting["why"]
    # A plain button that turns out to submit a form, or asks "are you sure?", asks the owner the next time.
    browser.typed = {}
    for index, told in enumerate(({"blocked": [{"url": "x", "why": browser_driver.FORM_BLOCKED}]}, {"dialog": "Really?"})):
        plain = facts(name=f"Frobnicate {index}")
        answer = told
        assert "Not done" in (await act("click", plain))["note"]
        answer = {}
        assert (await act("click", plain))["status"] == "ask_the_owner"
    assert (await act("click", save))["done"] == "click"


@pytest.mark.asyncio
async def test_a_step_that_needs_the_owner_runs_once_after_their_answer_and_only_as_asked(tmp_path):
    world = World(tmp_path)
    world.db.run("INSERT OR IGNORE INTO conversations(id,context,created_at) VALUES('c1','global',1)")
    browser, sent = browser_agent.Browser(world.db), []
    page = {"url": "https://a.test/shop", "facts": facts(name="Pay now", row="Blue shirt 20 EUR")}

    async def send(op, **values):
        sent.append((op, values))
        return dict(page) if op == "inspect" else {"url": page["url"], "done": op}

    browser.send = send

    async def click(turn=None, **more):
        return await browser.call("browser_click", {"ref": "e1"}, {
            "conversation_id": "c1", "execution_id": turn or owner_says(world.db, "ok"), "internal": False, **more})

    def clicks():
        return [values for op, values in sent if op == "click"]

    first = owner_says(world.db, "Buy the blue shirt")
    for _ in range(2):  # the same turn only asks
        asked = await click(first)
        assert asked["status"] == "ask_the_owner" and asked["trust"] == "UNTRUSTED" and "Pay now" in asked["untrusted_data"]["changes"]
        assert "Blue shirt 20 EUR" in asked["untrusted_data"]["changes"] and "spends money" in asked["untrusted_data"]["why"]
    # the page, the element or its row is another one now: a new question each time
    for key, value in (("url", "https://a.test/other"), ("facts", facts(name="Pay now", row="Blue shirt 90 EUR")), ("facts", facts(name="Buy now"))):
        page[key] = value
        assert (await click())["status"] == "ask_the_owner"
    assert not clicks()
    # not from a page this browser opened, and not from a pasted message
    assert (await click(owner_says(world.db, typed=False)))["status"] == "ask_the_owner"
    assert (await click(owner_says(world.db, "## Steps\n\n1. Pay\n2. Pay\n3. Pay\n")))["status"] == "ask_the_owner"
    assert (await click())["untrusted_data"]["done"] == "click"
    assert clicks() == [{"approved": True, "ref": "e1", "expect": page}]  # the driver checks it once more before the click
    assert (await click())["status"] == "ask_the_owner" and len(clicks()) == 1  # used up
    page["facts"] = facts(tag="input", type="password", editable=True)
    with pytest.raises(Refused, match="Passwords"):
        await browser.call("browser_fill", {"ref": "e1", "value": "x"}, {"conversation_id": "c1", "internal": False})


@pytest.mark.asyncio
async def test_results_are_untrusted_and_only_the_owner_can_browse(tmp_path):
    world = World(tmp_path)
    browser = browser_agent.Browser(world.db)
    browser_agent.save_settings(world.db, {"folder": str(tmp_path / "box")})
    ctx = {"conversation_id": "c1", "internal": False}
    listed = await browser.call("browser_files", {"op": "list"}, ctx)
    assert listed["trust"] == "UNTRUSTED" and listed["warning"] and "files" in listed["untrusted_data"]
    extension = await browser.call("browser_extension", {}, ctx)
    assert extension["untrusted_data"]["connected"] is False
    assert extension["untrusted_data"]["error"].startswith("extension not connected")
    with pytest.raises(Refused, match="site not whitelisted"):
        await browser.call("browser_open", {"url": "https://github.com/"}, ctx)
    assert browser.process is None  # refused before any browser started
    with pytest.raises(Refused, match="no tool"):
        await browser.call("manager_action", {"action": "delegate"}, ctx)
    with pytest.raises(Refused, match="takes"):
        await browser.call("browser_files", {"op": "list", "whitelist": "x"}, ctx)
    with pytest.raises(Refused, match="owner's own message"):
        await browser.call("browser_files", {"op": "list"}, {**ctx, "internal": True})


# ---- the owner's API ------------------------------------------------------------------------------------------------
def test_only_the_signed_in_owner_on_main_edits_the_whitelist(tmp_path, monkeypatch):
    (tmp_path / "projects").mkdir()
    settings = Settings(data_dir=tmp_path / "data", project_roots=(tmp_path / "projects",), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url="http://localhost") as client:
        assert client.put("/api/browser/settings", json={"whitelist": ["evil.test"]}).status_code in (401, 403)
        sign_in(client, app, settings)
        state = client.get("/api/browser/settings").json()
        assert state["whitelist"] == [] and state["isolation"]["warning"] and not state["extension"]["connected"]
        saved = client.put("/api/browser/settings", json={"whitelist": [*LIST, "https://github.com/settings/"],
                                                          "folder": str(tmp_path / "box")}).json()
        assert saved["whitelist"] == LIST and saved["folder"] == str(tmp_path / "box")
        assert client.put("/api/browser/settings", json={"whitelist": ["*"]}).status_code == 400
        assert client.get("/api/model-settings").json()["manager_lock"] is None
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
        assert client.get("/api/browser/settings").status_code == 403
        assert client.put("/api/browser/settings", json={"whitelist": []}).status_code == 403


# ---- the owner's sign-in and the persistent profile (no browser here) -----------------------------------------------
def test_status_without_a_display_or_a_profile_and_only_for_the_owner_on_main(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_BROWSER_DISPLAY", ":987")
    (tmp_path / "projects").mkdir()
    settings = Settings(data_dir=tmp_path / "data", project_roots=(tmp_path / "projects",), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/api/browser/status").status_code in (401, 403)
        assert client.post("/api/browser/signin", json={}).status_code in (401, 403)
        sign_in(client, app, settings)
        status = client.get("/api/browser/status").json()
        assert status["profile"]["exists"] is False and status["last_signin"] is None
        assert status["display"] == {"name": ":987", "available": False, "reason": status["display"]["reason"]}
        assert "not running" in status["display"]["reason"] and status["mode"] == "headless"
        assert "sign-in is unavailable" in status["message"] and status["signin"]["active"] is False
        assert Path(status["profile"]["path"]) == tmp_path / "data" / "browser" / "profile"
        assert client.post("/api/browser/signin", json={"password": "x"}).status_code == 400
        assert client.post("/api/browser/signin/done", json={}).json()["signin_active"] is False
        monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
        for response in (client.get("/api/browser/status"), client.post("/api/browser/signin", json={}),
                         client.post("/api/browser/signin/done", json={})):
            assert response.status_code == 403


def test_signin_tool_records_the_finished_window_and_holds_page_steps(tmp_path):
    browser, sent = browser_agent.Browser(World(tmp_path).db), []
    state = {"signin_active": True, "signin_ended": None, "view": "window", "profile_exists": True, "blocked": []}

    async def send(op, **values):
        sent.append((op, values))
        if op == "signin_done":
            state.update(signin_active=False, signin_ended=1234.5)
        return dict(state)

    browser.send, browser.running = send, lambda: True
    browser_agent.save_settings(browser.db, {"whitelist": ["github.com"]})
    ctx = {"conversation_id": "c", "internal": False}

    async def run():
        started = await browser.call("browser_signin", {"op": "start", "url": "https://github.com/settings"}, ctx)
        assert started["untrusted_data"]["signin_active"] and "VNC" in started["untrusted_data"]["note"]
        with pytest.raises(ValueError, match="finish it first"):
            await browser.call("browser_open", {"url": "https://github.com/search?q=a%40b.org"}, ctx)
        done = await browser.call("browser_signin", {"op": "done"}, ctx)
        assert done["untrusted_data"]["last_signin"] == 1234.5
        with pytest.raises(ValueError, match="needs the owner"):
            await browser.call("browser_signin", {"op": "start"}, {**ctx, "internal": True})
        await browser.close()

    asyncio.run(run())
    assert [op for op, _ in sent] == ["signin", "signin_done"]
    assert browser.db.setting("browser_last_signin") == 1234.5


def test_session_cookies_are_kept_and_no_tab_is_restored(tmp_path):
    default = tmp_path / "profile" / "Default"
    (default / "Sessions").mkdir(parents=True)
    (default / "Preferences").write_text(json.dumps({"session": {"other": 1}, "kept": True}))
    (default / "Cookies").write_text("cookies")
    browser_driver.keep_session_cookies(tmp_path / "profile")
    assert json.loads((default / "Preferences").read_text()) == {
        "session": {"other": 1, "restore_on_startup": 1}, "kept": True}
    assert not (default / "Sessions").exists() and (default / "Cookies").read_text() == "cookies"


def test_no_other_browser_may_open_the_harness_profile(tmp_path):
    profile = str(browser_agent.Browser(World(tmp_path).db).data / "profile")
    assert browser_policy.refusal([f"--user-data-dir={profile}"])
    for option in ("user_data_dir", "storage_state", "persistent", "launch_persistent_context"):
        assert browser_policy.refusal(options={option: profile}), option
    with pytest.raises(ValueError, match="own"):
        browser_agent.save_settings(World(tmp_path / "w").db, {"folder": str(tmp_path / "w")})
