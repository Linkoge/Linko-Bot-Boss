"""Use the real composer with a disposable recipient manager and owner session."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_model_picker_browser import PROGRAM as SERVER_PROGRAM, browser_context, serving  # noqa: F401

from ai_manager.db import Database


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

async def reply(prompt, call):
    if "project_request" in prompt:
        return "The target project received your request."
    if "from" in prompt.get("project_message", {{}}):
        return "Two steps:\\n\\n1. Run the smoke tests.\\n2. Run the full suite."
    if "project_message" in prompt:
        return "Bot Boss runs the smoke tests first, then the full suite."
    if prompt.get("message", "").strip() == "Ask Bot Boss how it tests":
        await call({{"tool": "project_message", "arguments": {{"action": "send", "target": "Bot Boss",
            "text": "Hello Bot Boss,\\nhow do you run the tests?\\n\\nThe owner wants the same here."}}}})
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
        sent = page.locator(".message", has_text="Message to Bot Boss")
        assert sent.locator("p").all_inner_texts() == ["Message to Bot Boss", "Hello Bot Boss,\nhow do you run the tests?",
                                                       "The owner wants the same here."]
        reply = page.locator(".message", has_text="Reply from Bot Boss")
        assert reply.locator("li").count() == 2 and not page.get_by_text("A connected project replied").count()
        capture(page, url, root, "asking")
        target = db.one("SELECT id FROM projects WHERE name='Bot Boss'")["id"]
        page.goto(f"{url}/#from=x&project={target}")
        page.reload()
        page.wait_for_function("id=>state.ready&&state.project===id&&!!state.history", arg=target)
        page.get_by_text("Message from SYSadmin", exact=True).wait_for()
        assert page.locator(".message", has_text="Message from SYSadmin").count() == 1
        capture(page, url, root, "receiving")
        assert not db.all("SELECT id FROM tasks")
    finally:
        page.close()


def capture(page, url, root, name):
    if evidence := os.getenv("LINKO_PROJECT_MESSAGING_PREVIEW"):
        snapshot = page.evaluate("""() => {
            const doc = document.documentElement.cloneNode(true);
            doc.querySelectorAll('script').forEach(node => node.remove());
            [...doc.querySelectorAll('.message')].slice(0, -5).forEach(node => node.remove());
            return '<!doctype html>' + doc.outerHTML;
        }""")
        (root / "preview.html").write_text(snapshot)
        tool = Path(__file__).resolve().parents[1] / "harnesses/visual/tools/visual.py"
        subprocess.run([sys.executable, str(tool), "web", "--url", url + "/project-messaging-preview",
                        "--size", "393x851", "--out", f"{evidence}/{name}.png"], check=True, timeout=60)
