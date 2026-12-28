"""The real composer distinguishes fresh typing from clipboard and restored drafts."""
import pytest
from test_model_picker_browser import PROGRAM as SERVER_PROGRAM, browser_context, serving  # noqa: F401

from ai_manager.db import Database

def handoff_program(fake_bin):
    return SERVER_PROGRAM.replace(
        "uvicorn.run(create_app(s, server, CatalogServer),",
        f"""import os
import ai_manager.web as web
os.environ["AI_MANAGER_MACHINE_ROLE"] = "main"
os.environ["PATH"] = {str(fake_bin)!r} + ":" + os.environ["PATH"]
root = s.project_roots[0]
checkout = root / "Linko-Bot-Boss"
checkout.mkdir()
(root / "SYSadmin").mkdir()
original = web.SelfUpdate
web.SelfUpdate = lambda *args: original(*args, root=checkout)
app = create_app(s, server, CatalogServer)
app.state.registry.add(root / "SYSadmin")
target = app.state.registry.add(checkout)
app.state.db.run("UPDATE projects SET status='paused' WHERE id=?", (target["id"],))
uvicorn.run(app,""",
    )


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("sysadmin-handoff")
    fake_bin = root / "bin"
    fake_bin.mkdir()
    tailscale = fake_bin / "tailscale"
    tailscale.write_text("#!/bin/sh\necho '{}'\n")
    tailscale.chmod(0o755)
    with serving(root, handoff_program(fake_bin)) as running:
        yield running


def test_typing_queues_and_pasting_does_not(browser_context):  # noqa: F811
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
        command = "/bot-boss Add a search regression test"
        page.evaluate("text=>navigator.clipboard.writeText(text)", command)
        field.focus()
        field.press("Control+v")
        field.press("End")
        field.press("Space")
        with page.expect_response(lambda response: response.url.endswith("/api/chat")) as rejected:
            page.locator("#send").click()
        assert rejected.value.status == 409
        assert not db.all("SELECT 1 FROM tasks")
        page.reload()
        page.wait_for_function("id=>state.ready&&state.project===id&&!!state.history", arg=source)
        assert field.input_value().strip() == command
        with page.expect_response(lambda response: response.url.endswith("/api/chat")) as restored:
            page.locator("#send").click()
        assert restored.value.status == 409
        field.press("Control+a")
        field.press("Backspace")
        field.press_sequentially(command)
        with page.expect_response(lambda response: response.url.endswith("/api/chat")) as accepted:
            page.locator("#send").click()
        assert accepted.value.status == 200, accepted.value.text()
        page.get_by_text("Queued in Bot Boss. The result will appear in this conversation.", exact=True).wait_for()
        [task] = db.all("SELECT t.description, p.name FROM tasks t JOIN projects p ON p.id=t.project_id")
        assert task == {"description": "Add a search regression test", "name": "Linko-Bot-Boss"}
    finally:
        page.close()
