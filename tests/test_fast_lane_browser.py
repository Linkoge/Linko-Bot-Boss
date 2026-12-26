"""Real Chromium on Main: holding Send for the fast lane, its badges, and the result with Undo. The page clock is
controlled, so every step of the hold is exact and nothing here waits for real time."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from test_model_picker_browser import browser_context, server  # noqa: F401

from ai_manager.core import Tasks
from ai_manager.db import Database
from ai_manager.registry import Registry

DELAY, FILL = 500, 1000
PLACES = [("mouse", 1280, 850), ("mouse", 390, 844), ("touch", 1280, 850), ("touch", 390, 844)]


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True, timeout=60).stdout.strip()


@pytest.fixture
def site(browser_context, request):  # noqa: F811
    """A Git project with paused work (the live scheduler dispatches nothing) and pages opened on it."""
    context, url, root = browser_context
    db = Database(root / "data/manager.sqlite3")
    path = root / "projects" / ("site-" + str(time.time_ns()))
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "title.txt").write_text("red\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "start")
    project = Registry(db, (root / "projects",)).add(path)["id"]
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))
    db.set_setting("deploy_none:" + project, {"reason": "fixture", "digest": "x"})
    contexts = []

    def open_page(width=390, height=844, text="make the title blue", **options):
        mine = context.browser.new_context(storage_state=context.storage_state(), viewport={"width": width, "height": height},
                                           **options)
        contexts.append(mine)
        page = mine.new_page()
        page.set_default_timeout(10000)
        page.sent, page.problems = [], []
        page.on("request", lambda r: page.sent.append(r.post_data_json)
                if r.url.endswith("/api/chat") and r.method == "POST" else None)
        page.on("pageerror", lambda error: page.problems.append(str(error)))
        page.clock.install()
        page.goto(url)
        page.wait_for_function("()=>state.ready&&!!state.history")
        page.evaluate("id=>selectProject(id)", project)
        page.wait_for_function("id=>state.project===id&&!!state.history", arg=project)
        if text:
            page.locator("#message-input").fill(text)
            page.wait_for_function("()=>!document.getElementById('send').hidden")
        return page

    yield SimpleNamespace(db=db, path=path, project=project, open=open_page)
    problems = [p for c in contexts for page in c.pages for p in page.problems]
    for mine in contexts:
        mine.close()
    assert problems == []


class Press:
    """One press on Send by mouse or by a real touch, with the page clock stopped."""

    def __init__(self, page, kind="mouse"):
        self.page, self.kind = page, kind
        page.clock.pause_at(page.evaluate("Date.now()") / 1000 + 1)  # seconds
        box = page.locator("#send").bounding_box()
        self.x, self.y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        self.cdp = page.context.new_cdp_session(page) if kind == "touch" else None

    def _touch(self, name, *points):
        self.cdp.send("Input.dispatchTouchEvent", {"type": name, "touchPoints": [{"x": x, "y": y} for x, y in points]})

    def down(self):
        if self.cdp:
            self._touch("touchStart", (self.x, self.y))
        else:
            self.page.mouse.move(self.x, self.y)
            self.page.mouse.down()
        return self

    def move(self, x, y):
        self._touch("touchMove", (x, y)) if self.cdp else self.page.mouse.move(x, y)

    def up(self):
        self._touch("touchEnd") if self.cdp else self.page.mouse.up()

    def wait(self, milliseconds):
        self.page.clock.run_for(milliseconds)
        return self

    def look(self):
        """What the button shows now."""
        return self.page.evaluate("""()=>{const b=document.getElementById('send'),s=getComputedStyle(b);return {
            text:b.textContent,label:b.getAttribute('aria-label'),classes:b.className,fill:b.style.getPropertyValue('--fast-fill'),
            image:s.backgroundImage}}""")


def settled(page, count):
    """Every request the gesture causes has been sent: the page is idle again and a later turn of its loop has passed."""
    page.clock.resume()
    page.wait_for_function("n=>!state.pending.size&&(n===0||!document.getElementById('message-input').value)", arg=count)
    page.evaluate("()=>new Promise(done=>setTimeout(done,50))")
    assert len(page.sent) == count, page.sent


@pytest.mark.parametrize("kind,width,height", PLACES)
def test_a_tap_or_an_early_release_sends_normally_once_and_shows_nothing_before_half_a_second(site, kind, width, height):
    page = site.open(width, height, has_touch=kind == "touch")
    assert page.evaluate("[FAST_HOLD_DELAY_MS,FAST_HOLD_FILL_MS]") == [DELAY, FILL]
    press = Press(page, kind)
    rest = press.look()
    assert rest["text"] == "↑" and rest["label"] == "Send message" and not rest["fill"]
    assert "hold" in page.locator("#send").get_attribute("title").lower()
    press.down()
    assert press.look()["classes"] == rest["classes"]
    press.wait(120)
    seen = press.look()
    assert (seen["text"], seen["classes"], seen["fill"]) == (rest["text"], rest["classes"], "")  # a quick tap changes nothing
    press.up()
    settled(page, 1)
    assert "fast" not in page.sent[0] and page.sent[0]["content"] == "make the title blue"

    page.locator("#message-input").fill("second")
    press = Press(page, kind).down().wait(DELAY - 1)
    assert press.look()["classes"] == rest["classes"] and not press.look()["fill"]  # still nothing at 499 ms
    press.wait(1 + FILL - 1)  # 1499 ms: full, not ready
    assert press.look()["text"] == "↑" and "fast-filling" in press.look()["classes"]
    press.up()
    assert press.look()["classes"] == rest["classes"]
    settled(page, 2)
    assert "fast" not in page.sent[1] and not site.db.all("SELECT 1 FROM tasks WHERE project_id=?", (site.project,))


@pytest.mark.parametrize("kind,width,height", PLACES)
def test_a_full_hold_fills_turns_ready_and_sends_to_the_fast_lane_once(site, kind, width, height):
    page = site.open(width, height, has_touch=kind == "touch")
    press = Press(page, kind).down().wait(DELAY)
    fills = []
    for _ in range(3):
        press.wait(250)
        fills.append(int(press.look()["fill"].rstrip("%")))
        assert "fast-filling" in press.look()["classes"] and "gradient" in press.look()["image"]
    assert all(abs(fill - expected) <= 3 for fill, expected in zip(fills, (25, 50, 75))), fills  # steady, over one second
    assert page.evaluate("()=>!document.dispatchEvent(new MouseEvent('contextmenu',{cancelable:true,bubbles:true}))"
                         "&&!document.dispatchEvent(new Event('selectstart',{cancelable:true,bubbles:true}))")
    assert press.look()["text"] == "↑"
    press.wait(250)
    ready = press.look()
    assert ready["text"] == "⚡" and "fast-ready" in ready["classes"] and "fast lane" in ready["label"]
    press.wait(3000)
    assert not page.sent  # holding longer changes nothing; only the release sends
    press.up()
    assert press.look()["text"] == "↑" and press.look()["label"] == "Send message"
    settled(page, 1)
    assert page.sent[0]["fast"] is True and page.sent[0]["content"] == "make the title blue"
    [task] = site.db.all("SELECT * FROM tasks WHERE project_id=?", (site.project,))
    assert task["fast"] == 1 and task["description"] == "make the title blue"
    page.wait_for_selector("#messages .message.user .message-fast")
    page.locator("[data-view=tasks]").click()
    page.wait_for_selector(f"#task-list [data-task-id='{task['id']}'] .parallel-badge")
    page.reload()
    page.wait_for_function("id=>state.ready&&state.project===id", arg=site.project)
    page.wait_for_selector("#messages .message.user .message-fast", state="attached")  # the badge survives a reload


@pytest.mark.parametrize("kind", ["mouse", "touch"])
@pytest.mark.parametrize("held", [200, 1000, 1700])
def test_sliding_off_escape_and_pointercancel_send_nothing_and_keep_the_draft(site, kind, held):
    page = site.open(has_touch=kind == "touch")

    def slide(press):
        press.move(press.x - 120, press.y - 200)
        press.move(press.x, press.y)  # coming back does not bring it back

    def stop(press):
        if press.cdp:
            press._touch("touchCancel")
        else:
            page.evaluate("()=>document.getElementById('send').dispatchEvent(new PointerEvent('pointercancel',"
                          "{pointerId:fastHold.pointer,bubbles:true}))")

    for cancel in (slide, lambda press: page.keyboard.press("Escape"), stop):
        press = Press(page, kind).down().wait(held)
        cancel(press)
        look = press.look()
        assert look["text"] == "↑" and not look["classes"] and not look["fill"]
        press.wait(2000)
        if not (press.cdp and cancel is stop):
            press.up()
        settled(page, 0)
        assert page.locator("#message-input").input_value() == "make the title blue"
    # The next ordinary press works as always.
    page.locator("#send").click()
    settled(page, 1)
    assert "fast" not in page.sent[0]


def test_enter_on_send_sends_once_and_an_empty_message_does_nothing(site):
    page = site.open(1280, 850)
    page.locator("#send").focus()
    page.keyboard.press("Enter")
    settled(page, 1)
    page.locator("#message-input").fill("   ")
    press = Press(page).down().wait(2000)
    assert press.look()["text"] == "↑" and not press.look()["classes"]
    press.up()
    page.clock.resume()
    page.evaluate("()=>new Promise(done=>setTimeout(done,50))")
    assert len(page.sent) == 1


def test_reduced_motion_shows_the_states_without_an_animated_fill(site):
    page = site.open(reduced_motion="reduce")
    press = Press(page).down().wait(DELAY + 600)
    assert "fast-filling" in press.look()["classes"] and not press.look()["fill"] and press.look()["image"] == "none"
    press.wait(400)
    assert press.look()["text"] == "⚡"
    page.keyboard.press("Escape")
    press.up()
    settled(page, 0)


def test_an_unconfirmed_fast_order_is_retried_as_the_same_fast_order(site):
    page = site.open()
    page.route("**/api/chat", lambda route: (route.fetch(), route.abort())[1])  # accepted, but the answer is lost
    Press(page).down().wait(DELAY + FILL).up()
    page.clock.resume()
    page.wait_for_function("()=>submissions.size===1&&!state.pending.size")
    page.unroute("**/api/chat")
    press = Press(page).down().wait(DELAY + FILL)  # an unconfirmed message is only confirmed: no hold on it
    assert press.look()["text"] == "↑"
    press.up()
    page.clock.resume()
    page.wait_for_function("()=>!submissions.size&&!state.pending.size")
    assert len(page.sent) == 2 and page.sent[0] == page.sent[1] and page.sent[0]["fast"] is True
    assert len(site.db.all("SELECT 1 FROM tasks WHERE project_id=?", (site.project,))) == 1


def merged_fast_task(site):
    """A finished fast task as the queue leaves it; the running server writes its result message."""
    page = site.open()
    Press(page).down().wait(DELAY + FILL).up()
    settled(page, 1)
    [task] = site.db.all("SELECT * FROM tasks WHERE project_id=?", (site.project,))
    git(site.path, "checkout", "-qb", "work")
    (site.path / "title.txt").write_text("blue\n")
    git(site.path, "commit", "-qam", "blue title")
    git(site.path, "checkout", "-q", "main")
    git(site.path, "merge", "-q", "--no-ff", "--no-edit", "work")
    now, head = time.time(), git(site.path, "rev-parse", "HEAD")
    site.db.run("INSERT INTO executions(id,task_id,project_id,agent_id,status,output,started_at,finished_at,delivery) "
                "VALUES(?,?,?,'execution','completed','The title is blue now.',?,?,'delivered')",
                ("run-" + task["id"], task["id"], site.project, now, now))
    site.db.run("UPDATE tasks SET state='done',merge=?,updated_at=? WHERE id=?", (json.dumps(
        {"state": "merged", "main": head, "commit": head, "deployment": "not deployable: fixture"}), now, task["id"]))
    return page, task["id"]


def test_the_result_has_one_undo_that_works_once_and_survives_a_reload(site):
    page, task_id = merged_fast_task(site)
    page.wait_for_selector("#messages .fast-undo", timeout=20000)
    row = page.locator("#messages .message.assistant").filter(has=page.locator(".fast-undo"))
    text = row.locator(".message-content").inner_text()
    assert "The title is blue now." in text and "Not tested." in text and "not live" in text
    page.reload()
    page.wait_for_selector("#messages .fast-undo")
    box = page.locator(".fast-undo").bounding_box()
    assert box["height"] >= 44 and box["x"] >= 0 and box["x"] + box["width"] <= 390
    head = git(site.path, "rev-parse", "HEAD")
    page.locator(".fast-undo").click()
    page.wait_for_function("()=>document.querySelector('#messages').innerText.includes('Undone.')")
    assert page.locator(".fast-undo").count() == 0
    assert (site.path / "title.txt").read_text() == "red\n" and git(site.path, "rev-parse", "HEAD~1") == head
    page.reload()
    page.wait_for_function("()=>document.querySelector('#messages').innerText.includes('Undone.')")
    assert page.locator(".fast-undo").count() == 0 and Tasks(site.db).get(task_id)["merge"]["undone"]["by"] == "owner"


def test_a_refused_undo_says_why_and_keeps_the_button(site):
    page, _ = merged_fast_task(site)
    page.wait_for_selector("#messages .fast-undo", timeout=20000)
    (site.path / "title.txt").write_text("blue, then green\n")
    git(site.path, "commit", "-qam", "later change")
    page.locator(".fast-undo").click()
    page.wait_for_function("()=>document.getElementById('app').innerText.includes('Undo is not possible')")
    assert page.locator(".fast-undo").is_enabled() and (site.path / "title.txt").read_text() == "blue, then green\n"
