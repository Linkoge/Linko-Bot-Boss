"""Real Chromium: the Connections screen behind the machine menu, on a disposable Main with fake machines."""
import json
import os
import secrets
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import serving

from ai_manager.db import Database
from ai_manager.machines import shared_id

URLS = {name: f"http://{name}box:8787" for name in ("coding", "office", "sleepy", "locked", "older", "empty", "odd")}
IDS = {name: shared_id(url) for name, url in URLS.items()}
LONG = "An unusually long project name that wraps on a phone"
STATES = {URLS["locked"]: "refused", URLS["older"]: "update", URLS["odd"]: "unavailable"}
PASSWORD = secrets.token_urlsafe(16)
SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1200, "height": 900}}
PROGRAM = '''
import os, sys
sys.path.insert(0, 'tests')
os.environ.update(ENVIRONMENT)
import uvicorn
from fake_codex import FakeServer
import ai_manager.web as web
from ai_manager import self_update
from ai_manager.config import Settings
self_update.peers = lambda mine, machines, fetch=None: []
s = Settings()
root = s.project_roots[0]
for name in ('Zebra', 'Bot Boss', 'SYSadmin'):
    (root / name).mkdir()
original = web.SelfUpdate
web.SelfUpdate = lambda *args: original(*args, root=root / 'Bot Boss')
app = web.create_app(s, FakeServer(s))
for name in ('Zebra', 'Bot Boss', 'SYSadmin'):
    app.state.registry.add(root / name)
app.state.peer_projects.fetch = lambda url: ('offline', None)
app.state.chat.messaging.bridge.transport = lambda url, packet: (STATES.get(url, 'offline'), None)
app.state.db.set_setting('project_bridge_peers', PEERS)
uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='error')
'''


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("connections")
    fake = root / "bin" / "tailscale"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho '{\"Self\": {\"HostName\": \"mainbox\"}, \"Peer\": {}}'\n")
    fake.chmod(0o755)
    shared = root / "machines.json"
    shared.write_text(json.dumps({"machines": [{"name": "kitmint", "url": "http://mainbox:8787", "main": True},
                                               *({"name": n.title(), "url": u} for n, u in URLS.items())]}))
    far = 4e9  # stays online without a poll
    peers = {IDS[name]: {"at": at, "projects": {f"{IDS[name]}:{key}": label for key, label in projects.items()}}
             for name, at, projects in (("coding", far, {"a": "Archive", "b": LONG, "x": "<img src=x>"}),
                                        ("office", far, {"c": "Calendar"}), ("sleepy", 1, {"d": "Dormant"}), ("empty", far, {}))}
    env = {"AI_MANAGER_MACHINE_ROLE": "main", "AI_MANAGER_MACHINES_FILE": str(shared), "AI_MANAGER_RESTRICTED": "0",
           "AI_MANAGER_PROJECT": "", "PATH": f"{fake.parent}:{os.environ['PATH']}"}
    program = PROGRAM.replace("ENVIRONMENT", repr(env)).replace("PEERS", repr(peers)).replace("STATES", repr(STATES))
    with serving(root, program) as (url, _), sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser, url, root
        browser.close()


@pytest.fixture(params=SIZES)
def page(request, site):
    browser, url, root = site
    db = Database(root / "data" / "manager.sqlite3")
    phone = request.param == "phone"
    context = browser.new_context(viewport=SIZES[request.param], has_touch=phone, is_mobile=phone)
    page = context.new_page()
    page.set_default_timeout(10000)
    page.size, page.db, page.errors = request.param, db, []
    page.on("pageerror", lambda error: page.errors.append(str(error)))
    page.goto(url)
    page.locator("#username").fill("owner")
    page.locator("#password").fill(PASSWORD)
    if page.locator("#setup-token").is_visible():
        page.locator("#setup-token").fill((root / "data/setup-token").read_text())
    page.locator("#login-button").click()
    page.wait_for_function("()=>state.ready&&state.connectionsProject")
    page.wait_for_function("()=>api('/api/connections').then(d=>d.machines.every(m=>m.state))")  # every machine was asked
    db.run("DELETE FROM project_connections")
    db.run("INSERT INTO project_connections VALUES(?,?)", builtin(db))
    yield page
    assert page.errors == []
    context.close()


def builtin(db):
    return sorted("main:" + p["id"] for p in db.all("SELECT id FROM projects WHERE name IN ('SYSadmin','Bot Boss')"))


def pairs(page):
    return page.db.all("SELECT * FROM project_connections ORDER BY left_endpoint,right_endpoint")


def open_project(page, name):
    page.evaluate("""async name=>{const p=state.portfolio.projects.find(p=>p.name===name);
        if(p)await openProject(p.id);else await selectProject(null);}""", name)


def open_menu(page):
    page.locator("#machine-back-button").click()
    expect(page.locator("#machine-menu")).to_be_visible()


def open_list(page):
    open_project(page, "Bot Boss")
    open_menu(page)
    page.locator("#connections-open").click()
    expect(page.locator(".connections-pairs li").first).to_be_visible()


def shot(page, name):
    assert page.evaluate("""()=>[...document.querySelectorAll('dialog[open],dialog[open] *')]
        .filter(n=>n.scrollWidth>n.clientWidth+1&&getComputedStyle(n).display!=='inline').map(n=>n.outerHTML.slice(0,80))""") == []
    for control in page.locator("dialog[open] :is(button,label):visible").all():
        assert control.bounding_box()["height"] >= 44
    if folder := os.getenv("LINKO_CONNECTIONS_SHOTS"):
        page.screenshot(path=Path(folder) / f"{page.size}-{name}.png")


def test_page_never_builds_markup_from_names():
    script = (Path(__file__).resolve().parents[1] / "ai_manager/static/connections.js").read_text()
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script


def test_button_only_in_bot_boss_on_main(page):
    button = page.locator("#connections-open")
    for name in ("Zebra", "SYSadmin", None):
        open_project(page, name)
        open_menu(page)
        expect(button).to_have_count(0)
        page.keyboard.press("Escape")
        expect(page.locator("#machine-menu")).to_be_hidden()
        page.wait_for_function("()=>!history.state?.machineMenu")
    open_project(page, "Bot Boss")
    open_menu(page)
    expect(button).to_be_visible()
    expect(page.locator("#machine-menu-close")).to_be_focused()
    shot(page, "1-menu")
    page.evaluate("()=>{state.machinesMain=false;state.connectionsProject=null;renderMachineMenu()}")  # what a VM answers
    expect(button).to_have_count(0)


def test_connect_three_then_delete_one(page):
    open_list(page)
    row = page.locator(".connections-pairs li")
    expect(row).to_have_count(1)
    for text in ("SYSadmin", "Bot Boss", "Main"):
        expect(row).to_contain_text(text)

    page.locator("#connections-add").click()
    save = page.locator("#connections-save")
    content = page.locator("#connections-content")
    assert content.locator("h3").all_inner_texts() == ["CODING", "OFFICE", "SLEEPY\n· offline", "LOCKED\n· refused Main",
                                                   "OLDER\n· needs an update", "EMPTY\n· no projects", "ODD\n· unavailable"]
    assert content.locator("label").all_inner_texts() == ["<img src=x>", LONG, "Archive", "Calendar", "Dormant"]
    expect(save).to_be_disabled()
    for name in ("Archive", LONG):
        content.get_by_label(name, exact=True).check()
    expect(save).to_be_enabled()
    content.get_by_label("Calendar", exact=True).check()
    shot(page, "3-checklist")
    save.click()
    expect(row).to_have_count(4)
    expect(page.locator("#connections-title")).to_have_text("Connections")
    a, b, c = f"{IDS['coding']}:a", f"{IDS['coding']}:b", f"{IDS['office']}:c"
    wanted = {tuple(sorted(edge)) for edge in ((a, b), (a, c), (b, c))}
    assert {tuple(p.values()) for p in pairs(page)} == {*wanted, tuple(builtin(page.db))}

    # The same projects again, with an offline one: only its own pairs are new.
    page.locator("#connections-add").click()
    expect(save).to_be_disabled()
    for name in ("Archive", "Calendar", "Dormant"):
        content.get_by_label(name, exact=True).check()
    save.click()
    expect(row).to_have_count(6)
    expect(row.filter(has_text="Dormant").first).to_contain_text("Sleepy · offline")
    assert row.locator("strong").all_inner_texts() == [LONG, "Archive", LONG, "Calendar", "Archive", "Calendar", "Archive", "Dormant",
                                                       "Bot Boss", "SYSadmin", "Calendar", "Dormant"]
    shot(page, "2-list")

    # Delete asks; Cancel, Escape and Back keep the pair.
    target = row.filter(has_text="Archive").filter(has_text="Calendar")
    confirm = page.locator("#connections-confirm")
    for keep in (lambda: page.locator("#connections-confirm-cancel").click(), lambda: page.keyboard.press("Escape"), page.go_back):
        target.get_by_role("button").click()
        expect(confirm).to_be_visible()
        keep()
        expect(confirm).to_be_hidden()
        expect(target.get_by_role("button")).to_be_focused()
        page.wait_for_function("()=>history.state?.connections==='list'")
    assert len(pairs(page)) == 6
    target.get_by_role("button").click()
    expect(page.locator("#connections-confirm-pair")).to_have_text("Archive (Coding) ↔ Calendar (Office)")
    shot(page, "4-delete")
    page.locator("#connections-confirm-delete").click()
    expect(confirm).to_be_hidden()
    expect(target).to_have_count(0)
    expect(row).to_have_count(5)
    assert tuple(sorted((a, c))) not in {tuple(p.values()) for p in pairs(page)}

    # The built-in pair is connected again from the list, as the checklist has no Main projects.
    own = row.filter(has_text="SYSadmin")
    own.get_by_role("button").click()
    page.locator("#connections-confirm-delete").click()
    expect(own.get_by_role("button")).to_have_text("Connect")
    own.get_by_role("button").click()
    expect(own.get_by_role("button")).to_have_text("Delete")
    assert tuple(builtin(page.db)) in {tuple(p.values()) for p in pairs(page)}


def test_back_and_close_return_one_step_at_a_time(page):
    open_list(page)
    menu, screen, title = page.locator("#machine-menu"), page.locator("#connections"), page.locator("#connections-title")
    for leave in (page.go_back, lambda: page.locator("#connections-close").click(), lambda: page.keyboard.press("Escape")):
        page.locator("#connections-add").click()
        expect(title).to_have_text("Connect projects")
        leave()
        expect(title).to_have_text("Connections")
        page.wait_for_function("()=>history.state?.connections==='list'&&!connectionsLeaving")
        leave()
        expect(screen).to_be_hidden()
        expect(menu).to_be_visible()
        expect(page.locator("#connections-open")).to_be_focused()
        page.wait_for_function("()=>history.state?.machineMenu&&!history.state.connections")
        page.locator("#connections-open").click()
        expect(page.locator(".connections-pairs li").first).to_be_visible()
    page.go_back()
    expect(screen).to_be_hidden()
    page.go_back()
    expect(menu).to_be_hidden()
    page.wait_for_function("()=>!history.state?.machineMenu")
    assert page.evaluate("()=>state.ready&&projectName(state.project)") == "Bot Boss"
    # Signing out closes everything at once and leaves no step behind.
    open_menu(page)
    page.locator("#connections-open").click()
    page.locator("#connections-add").click()
    page.evaluate("()=>showAuth()")
    expect(menu).to_be_hidden()
    expect(screen).to_be_hidden()
    page.wait_for_function("()=>!history.state?.machineMenu")


def test_empty_failed_and_refused(page):
    page.db.run("DELETE FROM project_connections")
    page.route("**/api/connections", lambda route: route.abort())
    open_project(page, "Bot Boss")
    open_menu(page)
    page.locator("#connections-open").click()
    content = page.locator("#connections-content")
    expect(content).to_contain_text("Connections could not be loaded")
    expect(page.locator("#connections-add")).to_be_disabled()
    page.unroute("**/api/connections")

    def without_builtin(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "builtin": None})
    page.route("**/api/connections", without_builtin)
    page.get_by_role("button", name="Try again").click()
    expect(content).to_have_text("No connections")
    page.unroute("**/api/connections")

    page.locator("#connections-add").click()
    for name in ("Archive", "Calendar"):
        content.get_by_label(name, exact=True).check()
    page.route("**/api/connections", lambda route: route.fulfill(status=409, json={"detail": "Too many connections"}))
    page.locator("#connections-save").click()
    expect(page.locator("#connections-error")).to_have_text("Too many connections")
    expect(content.get_by_label("Archive", exact=True)).to_be_checked()
    shot(page, "5-refused")
    assert pairs(page) == []
