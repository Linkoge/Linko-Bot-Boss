"""Use the real composer with a disposable recipient manager and owner session."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect
from test_model_picker_browser import PROGRAM as SERVER_PROGRAM, browser_context, serving  # noqa: F401

from ai_manager import project_messaging as pm
from ai_manager.db import Database, new_id

LONG = "Hello Bot Boss,\nhow do you run the tests?\n\n" + "\n".join([
    '<img src=x onerror="window.projectMarkupRan=true">',
    "We are setting up checks for the next release.",
    "Which command runs the smoke tests?",
    "Which command runs the full suite?",
    "Is there a separate command for browser tests?",
])
REPLY = "Two steps:\n\n1. Run the smoke tests.\n2. Run the full suite."


def messaging_program(fake_bin):
    return SERVER_PROGRAM.replace(
        "uvicorn.run(create_app(s, server, CatalogServer),",
        f"""import os
from pathlib import Path
from fastapi.responses import HTMLResponse
import ai_manager.web as web
from test_project_messaging import Manager
os.environ["AI_MANAGER_MACHINE_ROLE"] = "main"
os.environ["PATH"] = {str(fake_bin)!r} + ":" + os.environ["PATH"]
root = s.project_roots[0]
checkout = root / "Bot Boss"
checkout.mkdir()
(root / "SYSadmin").mkdir()
original = web.SelfUpdate
web.SelfUpdate = lambda *args: original(*args, root=checkout)
server = Manager(s)
app = create_app(s, server, Manager)
source = app.state.registry.add(root / "SYSadmin")
target = app.state.registry.add(checkout)
(root / "Operations").mkdir()
app.state.registry.add(root / "Operations")
app.state.chat.messaging.bridge.start = lambda: None

async def reply(prompt, call):
    if "project_request" in prompt:
        return "The target project received your request."
    if "from" in prompt.get("project_message", {{}}):
        return {REPLY!r}
    if "project_message" in prompt:
        return "Bot Boss runs the smoke tests first, then the full suite."
    if prompt.get("message", "").strip() == "Ask Bot Boss how it tests":
        await call({{"tool": "project_message", "arguments": {{"action": "send", "target": "Bot Boss",
            "text": {LONG!r}}}}})
        return "I asked Bot Boss."
    if prompt.get("message", "").strip() == "Check archive search":
        try:
            await call({{"tool": "project_message", "arguments": {{
                "action": "start", "target": "main:" + target["id"], "goal": "Check archive search",
                "reason": "Ask the target project"}}}})
        except ValueError:
            return "Type your goal directly in this chat."
        return "I’ll ask Bot Boss."
    return "Hello!"

server.run = reply

@app.get("/project-messaging-preview")
def preview():
    return HTMLResponse((s.data_dir.parent / "preview.html").read_text())

uvicorn.run(app,""",
    )


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("project-messaging")
    fake_bin = root / "bin"
    fake_bin.mkdir()
    tailscale = fake_bin / "tailscale"
    tailscale.write_text("#!/bin/sh\necho '{}'\n")
    tailscale.chmod(0o755)
    with serving(root, messaging_program(fake_bin)) as running:
        yield running


def test_ordinary_chat_provenance_for_connected_help(browser_context):  # noqa: F811
    context, url, root = browser_context
    context.grant_permissions(["clipboard-read", "clipboard-write"])
    db = Database(root / "data" / "manager.sqlite3")
    source = db.one("SELECT id FROM projects WHERE name='SYSadmin'")["id"]
    page = context.new_page()
    page.set_default_timeout(10000)
    try:
        page.goto(f"{url}/#from=x&project={source}")
        page.wait_for_function("id=>state.ready&&state.project===id&&!!state.history", arg=source)
        field = page.locator("#message-input")
        goal = "Check archive search"
        page.evaluate("text=>navigator.clipboard.writeText(text)", goal)
        field.focus()
        field.press("Control+v")
        field.press("End")
        field.press("Space")
        page.reload()
        page.wait_for_function("id=>state.ready&&state.project===id&&!!state.history", arg=source)
        assert field.input_value().strip() == goal
        with page.expect_request(lambda req: req.url.endswith("/api/chat")) as pasted:
            page.locator("#send").click()
        assert not pasted.value.post_data_json.get("composed")
        page.get_by_text("Type your goal directly in this chat.", exact=True).wait_for()
        assert not db.all("SELECT id FROM project_requests")
        field.press_sequentially(goal)
        with page.expect_request(lambda req: req.url.endswith("/api/chat")) as typed:
            page.locator("#send").click()
        assert typed.value.post_data_json["composed"] is True
        page.get_by_text("Bot Boss replied. The target project received your request.", exact=True).wait_for()
        [request] = db.all("SELECT goal,state FROM project_requests")
        assert request == {"goal": goal, "state": "answer"}
        assert not db.all("SELECT id FROM tasks")

        # A pasted text can still send a message. The reply comes back here in full, its line breaks kept.
        page.evaluate("text=>navigator.clipboard.writeText(text)", "Ask Bot Boss how it tests")
        field.focus()
        field.press("Control+v")
        page.locator("#send").click()
        page.get_by_text("Bot Boss runs the smoke tests first, then the full suite.", exact=True).wait_for()
        sent, reply = exchange(page)
        expect(sent.get_by_role("button", name="Show more")).to_be_visible()
        assert sent.locator(".message-content").text_content() == LONG
        assert not sent.locator("img").count()
        assert not page.evaluate("Boolean(window.projectMarkupRan)")
        assert not page.get_by_text("A connected project replied").count()
        capture(page, url, root, "asking-collapsed")
        sent.get_by_role("button", name="Show more").click()
        expect(sent.get_by_role("button", name="Show less")).to_have_attribute("aria-expanded", "true")
        assert sent.locator(".message-content").evaluate("n=>n.clientHeight===n.scrollHeight")
        capture(page, url, root, "asking-expanded")
        sent.get_by_role("button", name="Show less").click()
        assert sent.locator(".message-content").evaluate("n=>n.clientHeight<n.scrollHeight")
        page.locator("#chat-menu-button").click()
        page.get_by_role("menuitem", name="Copy 5").click()
        expect(page.locator("#chat-notice")).to_contain_text("Copied the latest")
        assert "SYSadmin → Bot Boss:\n" + LONG in page.evaluate("navigator.clipboard.readText()")
        target = db.one("SELECT id FROM projects WHERE name='Bot Boss'")["id"]
        reopen(page, url, target)
        exchange(page)
        capture(page, url, root, "receiving")
        assert not db.all("SELECT id FROM tasks")
    finally:
        page.close()


def exchange(page):
    sent = page.locator('#messages [data-project-message-kind="send"]')
    reply = page.locator('#messages [data-project-message-kind="reply"]')
    for row, heading, value in ((sent, "SYSadmin → Bot Boss", LONG), (reply, "Bot Boss → SYSadmin", REPLY)):
        expect(row).to_have_count(1)
        expect(row.locator(".project-message-meta")).to_contain_text(heading)
        assert row.locator(".message-content").text_content() == value
        assert row.locator("time").get_attribute("datetime")
        assert ":" in row.locator("time").inner_text()
    assert page.locator('#messages [data-project-message-kind="send"], #messages [data-project-message-kind="reply"]').evaluate_all(
        "rows=>rows.map(row=>row.dataset.projectMessageKind)") == ["send", "reply"]
    return sent, reply


def reopen(page, url, project):
    # A new URL loads the document even when only the target project changed.
    page.goto(f"{url}/?visit={new_id()}#from=x&project={project}")
    page.wait_for_function("id=>state.ready&&state.project===id&&!!state.history", arg=project)


def test_cross_machine_cards_visibility_copy_and_older_pages(browser_context):  # noqa: F811
    context, url, root = browser_context
    context.grant_permissions(["clipboard-read", "clipboard-write"])
    db = Database(root / "data" / "manager.sqlite3")
    project = db.one("SELECT id FROM projects WHERE name='Operations'")["id"]
    chat = new_id()
    db.run("INSERT OR IGNORE INTO conversations(id,context,project_id,created_at) VALUES(?,?,?,?)",
           (chat, project, project, time.time()))
    chat = db.one("SELECT id FROM conversations WHERE context=?", (project,))["id"]
    db.set_setting("project_bridge_names", {"atlas": "Atlas"})
    remote = "atlas:business"
    db.set_setting("project_bridge_peers", {"atlas": {"at": time.time(), "projects": {remote: "Business"}, "messages": True}})
    messages = pm.Messaging(db, None, None, lambda: True, root)
    source, thread = f"main:{project}", new_id()
    far_back, answer = "An earlier message from the owner.", "The release notes are ready."
    db.run("INSERT INTO messages VALUES(?,?, 'user',?,'completed',NULL,?)", (new_id(), chat, far_back, time.time()))
    with db.transaction() as conn:
        for index in range(62):
            value = "Can you send the release notes?" if index == 61 else f"Journal entry {index}"
            request = messages.insert(conn, new_id(), source, remote, value, "", "", "manager",
                                      time.time()+1800, chat, thread=thread)
            messages.emit(conn, request, "send", value)
            messages.emit(conn, request, "reply", answer)
        for kind, value in (("question", "Which release should I check?"), ("failure", "Atlas is offline.")):
            request = messages.insert(conn, new_id(), source, remote, "Check release notes", "Release check",
                                      "Check release notes", "manager", time.time()+1800, chat)
            messages.emit(conn, request, kind, value)
            if kind == "question":
                messages.emit(conn, request, "decision", "Check release notes")
                messages.emit(conn, request, "answer", "Ready to review.")
        conn.execute("UPDATE project_messages SET seen=1,wake_id='fixture' WHERE request_id IN "
                     "(SELECT id FROM project_requests WHERE origin_chat=?)", (chat,))
    recent = "Please keep this owner message visible."
    db.run("INSERT INTO messages VALUES(?,?, 'user',?,'completed',NULL,?)", (new_id(), chat, recent, time.time()))
    page = context.new_page()
    try:
        reopen(page, url, project)
        send = page.locator('#messages [data-project-message-kind="send"]').last
        expect(send.locator(".project-message-meta")).to_contain_text("Operations → Atlas · Business")
        expect(page.locator('#messages [data-project-message-kind="reply"]').last.locator(".project-message-meta")).to_contain_text(
            "Atlas · Business → Operations")
        expect(page.get_by_text("Business could not finish. Atlas is offline.")).to_be_visible()
        capture(page, url, root, "cross-machine-and-failure")
        page.locator("#chat-menu-button").click()
        tick = page.get_by_role("menuitemcheckbox", name="AI messages")
        expect(tick).to_have_attribute("aria-checked", "true")
        tick.press("Space")
        expect(tick).to_have_attribute("aria-checked", "false")
        expect(send).to_be_hidden()
        expect(page.get_by_text("Business needs a decision. Which release should I check?")).to_be_visible()
        expect(page.get_by_text("Business could not finish. Atlas is offline.")).to_be_visible()
        expect(page.get_by_text(recent)).to_be_visible()
        expect(page.get_by_text(far_back)).to_be_visible()
        page.wait_for_function("()=>!state.aiMessagesSaving")
        assert db.setting(pm.SHOW_IN_CHAT) is False
        capture(page, url, root, "hidden-menu-open")
        page.keyboard.press("Escape")
        capture(page, url, root, "hidden")
        for label in ("Copy 5", "Copy all"):
            if page.locator("#chat-menu").is_hidden():
                page.locator("#chat-menu-button").click()
            page.get_by_role("menuitem", name=label).click()
            expect(page.locator("#chat-notice")).to_contain_text("Copied the latest" if label == "Copy 5" else "Copied the whole chat")
            copied = page.evaluate("navigator.clipboard.readText()")
            assert all(text in copied for text in (far_back, recent, "Atlas is offline.", "Which release should I check?"))
            assert answer not in copied and "Journal entry" not in copied
        # A fresh page has no session preview. The saved preference applies in a different project, too.
        target = db.one("SELECT id FROM projects WHERE name='Bot Boss'")["id"]
        reopen(page, url, target)
        expect(page.locator('#messages [data-project-message-kind="send"]')).to_be_hidden()
        reopen(page, url, project)
        expect(send).to_be_hidden()
        expect(page.get_by_text(far_back)).to_be_visible()
        page.locator("#chat-menu-button").click()
        expect(tick).to_have_attribute("aria-checked", "false")
        tick.click()
        expect(send).to_be_visible()
        page.wait_for_function("()=>!state.aiMessagesSaving")
        assert db.setting(pm.SHOW_IN_CHAT) is True

        with db.transaction() as conn:
            for index in range(15):
                conn.execute("INSERT INTO messages VALUES(?,?, 'user',?,'completed',NULL,?)", (
                    new_id(), chat, f"Owner reading position {index:02d}", time.time()))
                request = messages.insert(conn, new_id(), source, remote, "Review complete.", "", "", "manager",
                                          time.time()+1800, chat, thread=thread)
                messages.emit(conn, request, "send", "Review complete.")
                conn.execute("UPDATE project_requests SET state='answer' WHERE id=?", (request["id"],))
        reopen(page, url, project)
        page.wait_for_function("()=>!initialChatPosition")
        anchor = page.get_by_text("Owner reading position 08", exact=True)
        anchor.evaluate("""node=>{
            const list=document.querySelector('#messages');
            list.scrollTop+=node.getBoundingClientRect().top-list.getBoundingClientRect().top-80;
        }""")
        top = anchor.bounding_box()["y"]
        page.locator("#chat-menu-button").click()
        tick.click()
        expect(tick).to_have_attribute("aria-checked", "false")
        assert abs(anchor.bounding_box()["y"] - top) < 2
        tick.click()
        expect(tick).to_have_attribute("aria-checked", "true")
    finally:
        page.close()


def capture(page, url, root, name):
    if evidence := os.getenv("LINKO_PROJECT_MESSAGING_PREVIEW"):
        snapshot = page.evaluate("""limit => {
            const doc = document.documentElement.cloneNode(true);
            doc.querySelectorAll('script').forEach(node => node.remove());
            [...doc.querySelectorAll('#messages .message')].filter(node=>
                !doc.querySelector('body').classList.contains('hide-ai-messages')||!node.hasAttribute('data-hide-ai'))
                .slice(0, -limit).forEach(node => node.remove());
            return '<!doctype html>' + doc.outerHTML;
        }""", {"asking-expanded": 3, "cross-machine-and-failure": 7}.get(name, 5))
        (root / "preview.html").write_text(snapshot)
        tool = Path(__file__).resolve().parents[1] / "harnesses/visual/tools/visual.py"
        for device, size in (("phone", "393x851"), ("desktop", "1100x760")):
            subprocess.run([sys.executable, str(tool), "web", "--url", url + "/project-messaging-preview",
                            "--size", size, "--out", f"{evidence}/{device}-{name}.png"], check=True, timeout=60)
