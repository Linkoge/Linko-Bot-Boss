"""The Browser harness against a real Chromium: the driver process, started as the application starts it.

Two local servers stand for two sites: 127.0.0.1 (whitelisted under /app) and localhost (never whitelisted)."""

import asyncio
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from owner_turns import owner_says
from ai_manager import browser_agent, browser_driver
from ai_manager.db import Database

pytest.importorskip("playwright")
CTX = {"conversation_id": "c1", "project_id": None, "execution_id": "x1", "internal": False}


def site(hits, pages, cookies=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve(self):
            hits.append((self.command, self.path))
            if cookies is not None:
                cookies[self.path] = self.headers.get("Cookie") or ""
            status, headers, body = pages().get(self.path, (200, {}, "<p>plain</p>"))
            self.send_response(status)
            for key, value in {"Content-Type": "text/html", **headers, "Content-Length": str(len(body))}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

        do_GET = do_POST = serve

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # tmp_path sits in a hidden folder of the real home
    monkeypatch.setattr(browser_agent, "user_exists", lambda *a: False)
    hits, outside = [], []
    other = site(outside, dict)
    bad = f"http://localhost:{other.server_port}"
    pages = {
        "/app/": (200, {}, f"""<h1>Home</h1>
            <a href="/app/next">Next page</a> <a href="{bad}/clicked">Outside</a> <a href="/other">Elsewhere</a>
            <a href="/app/get.txt">Get report</a>
            <iframe src="{bad}/frame"></iframe><img src="{bad}/pixel">
            <script>fetch("{bad}/xhr").catch(()=>{{}}); fetch("/app/hop").catch(()=>{{}});
                    new WebSocket("ws://localhost:{other.server_port}/ws");</script>
            <form method="post" action="/app/send"><input name="email"><input type="file" name="f">
              <button>Send message</button></form>
            <button onclick="fetch('/app/plain')">Refresh list</button>
            <button onclick="if (confirm('Really?')) fetch('/app/sure')">Archive</button>
            <button onclick="document.forms[0].submit()">Frobnicate</button>"""),
        "/app/next": (200, {}, "<h1>Second</h1>"),
        "/app/away": (302, {"Location": bad + "/redirected"}, ""),
        "/app/chain": (302, {"Location": "/app/away"}, ""),
        "/app/hop": (302, {"Location": bad + "/sub-redirect"}, ""),
        "/app/moved": (302, {"Location": "/app/next"}, ""),
        "/app/offpath": (302, {"Location": "/other"}, ""),
        "/app/get.txt": (200, {"Content-Disposition": 'attachment; filename="report.txt"',
                               "Content-Type": "text/plain"}, "numbers"),
    }
    server = site(hits, lambda: pages)
    db = Database(tmp_path / "data" / "manager.db")
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','global',1)")
    box = tmp_path / "box"
    base = f"http://127.0.0.1:{server.server_port}"
    browser_agent.save_settings(db, {"whitelist": [f"127.0.0.1:{server.server_port}/app"], "folder": str(box)})
    yield db, base, box, hits, outside
    server.shutdown()
    other.shutdown()


@pytest.mark.asyncio
async def test_only_whitelisted_sites_are_ever_reached(world):
    db, base, box, hits, outside = world
    browser = browser_agent.Browser(db)

    async def call(name, **args):
        reply = await browser.call("browser_" + name, args, {**CTX, "execution_id": owner_says(db, "Go on")})
        return {**reply, **reply["untrusted_data"]}

    async def element(**wanted):
        for item in (await call("read"))["elements"]:
            if all(item.get(k) == v for k, v in wanted.items()):
                return item["ref"]
        raise AssertionError(f"no element {wanted}")

    try:
        opened = await call("open", url=base + "/app/")
        assert opened["url"] == base + "/app/"
        assert any("site not whitelisted" in b["why"] for b in opened["blocked"])
        for url in (base + "/other", base + "/application", "https://example.com/"):
            with pytest.raises(ValueError, match="site not whitelisted"):
                await call("open", url=url)
        # Redirects: directly, through a chain, to another path of the same host; an allowed one is followed.
        for path in ("/app/away", "/app/chain", "/app/offpath"):
            with pytest.raises(ValueError, match="site not whitelisted"):
                await call("open", url=base + path)
        assert (await call("open", url=base + "/app/moved"))["url"] == base + "/app/next"
        # Clicked links.
        for name in ("Outside", "Elsewhere"):
            await call("open", url=base + "/app/")
            clicked = await call("click", ref=await element(name=name))
            assert any("site not whitelisted" in b["why"] for b in clicked["blocked"])
        assert ("GET", "/other") not in hits

        # A download lands in the box; submitting a form asks the owner.
        await call("open", url=base + "/app/")
        got = await call("click", ref=await element(name="Get report"))
        assert got["downloads"][0]["file"] == "report.txt" and (box / "report.txt").read_text() == "numbers"
        await call("open", url=base + "/app/")
        waiting = await call("click", ref=await element(name="Send message"))
        assert waiting["status"] == "ask_the_owner" and ("POST", "/app/send") not in hits
        assert (await call("click", ref=await element(name="Send message")))["done"] == "click"
        assert ("POST", "/app/send") in hits

        # A plain click runs at once; one that asks back or submits a form is held and asks the next time.
        await call("open", url=base + "/app/")
        assert (await call("click", ref=await element(name="Refresh list")))["done"] == "click"
        assert ("GET", "/app/plain") in hits
        asked = await call("click", ref=await element(name="Archive"))
        assert asked["dialog"] == "Really?" and "Not done" in asked["note"] and ("GET", "/app/sure") not in hits
        assert (await call("click", ref=await element(name="Archive")))["status"] == "ask_the_owner" and ("GET", "/app/sure") not in hits
        assert (await call("click", ref=await element(name="Archive")))["done"] == "click" and ("GET", "/app/sure") in hits
        posts = hits.count(("POST", "/app/send"))
        assert "Not done" in (await call("click", ref=await element(name="Frobnicate")))["note"]
        await call("open", url=base + "/app/")
        assert (await call("click", ref=await element(name="Frobnicate")))["status"] == "ask_the_owner"
        assert hits.count(("POST", "/app/send")) == posts

        # Upload: asks first, then sends exactly the box file; paths outside are refused before any question.
        await call("open", url=base + "/app/")
        file_input = await element(type="file")
        for path in ("../x", "/etc/hostname"):
            with pytest.raises(ValueError, match="Refused"):
                await call("upload", ref=file_input, path=path)
        assert (await call("upload", ref=file_input, path="report.txt"))["status"] == "ask_the_owner"
        assert (await call("upload", ref=file_input, path="report.txt"))["done"] == "upload"
        # The site that is not on the list never received anything.
        assert outside == []
        assert (Path(db.path).parent / "browser" / "profile").is_dir()
    finally:
        await browser.close()


# ---- the owner's sign-in window and the persistent profile ----------------------------------------------------------
@pytest.fixture
def display():
    """A private virtual X display (no TCP), standing in for the owner's VNC desktop."""
    if not shutil.which("Xvfb"):
        pytest.skip("Xvfb is not installed")
    read, write = os.pipe()
    server = subprocess.Popen(["Xvfb", "-displayfd", str(write), "-nolisten", "tcp"], pass_fds=[write],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(write)
    try:
        with os.fdopen(read) as stream:
            yield ":" + stream.readline().strip()
    finally:
        server.terminate()
        server.wait(10)


@pytest.fixture
def login(tmp_path, monkeypatch):
    """A site whose login page posts itself (standing for the owner typing) and answers with the session cookies."""
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(browser_agent, "user_exists", lambda *a: False)
    hits, outside, cookies = [], [], {}
    other = site(outside, dict)
    bad = f"http://localhost:{other.server_port}"

    class Pages(dict):
        def get(self, path, default):
            return pages[path] if path in pages else default

    pages = {
        "/app/login": (200, {}, """<form method="post" action="/app/session">
            <input name="user"></form><script>document.forms[0].submit()</script>"""),
        "/app/session": (302, {"Set-Cookie": "sid=session-only; Path=/", "Location": "/app/account"}, ""),
        "/app/account": (200, {"Set-Cookie": "kept=long; Max-Age=86400; Path=/"}, f'<h1>Signed in</h1><img src="{bad}/pixel">'),
    }
    server = site(hits, Pages, cookies)
    db = Database(tmp_path / "data" / "manager.db")
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','global',1)")
    browser_agent.save_settings(db, {"whitelist": [f"127.0.0.1:{server.server_port}/app"],
                                     "folder": str(tmp_path / "box")})
    yield db, f"http://127.0.0.1:{server.server_port}", bad, hits, outside, cookies
    server.shutdown()
    other.shutdown()


async def until(check, seconds=30):
    for _ in range(seconds * 10):
        if check():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("timed out")


@pytest.mark.asyncio
async def test_a_sign_in_survives_closing_and_restarting_the_browser(login, display, monkeypatch):
    db, base, _, hits, outside, cookies = login
    monkeypatch.setenv("AI_MANAGER_BROWSER_DISPLAY", display)
    browser = browser_agent.Browser(db)
    try:
        opened = await browser.signin(base + "/app/login")
        assert opened["signin_active"] and display in opened["view"]
        await until(lambda: ("GET", "/app/account") in hits)
        await asyncio.sleep(1)  # the page's picture from the other site is asked for and blocked
        with pytest.raises(ValueError, match="owner is signing in"):
            await browser.call("browser_screenshot", {}, CTX)
        status = await browser.status()
        assert status["signin"]["active"] and status["mode"] == "headed" and status["profile"]["exists"]
        assert any("pixel" in b["url"] for b in status["signin"]["blocked"]), status
        done = await browser.signin_done()
        assert not done["signin_active"] and done["last_signin"]
        for number in (1, 2):  # the same process, then a restarted one (an app restart or reboot)
            result = (await browser.call("browser_open", {"url": f"{base}/app/after{number}"}, CTX))["untrusted_data"]
            assert display in result["view"]
            assert "sid=session-only" in cookies[f"/app/after{number}"]
            assert "kept=long" in cookies[f"/app/after{number}"]
            await browser.close()
            browser = browser_agent.Browser(db)
        profile = Path(db.path).parent / "browser" / "profile"
        assert profile.stat().st_mode & 0o777 == 0o700 and (await browser.status())["profile"]["exists"]
        # Without a display the same profile is used headless, and signing in says why it cannot.
        monkeypatch.setenv("AI_MANAGER_BROWSER_DISPLAY", ":987")
        with pytest.raises(ValueError, match="Cannot open a sign-in window"):
            await browser.signin(base + "/app/login")
        result = (await browser.call("browser_open", {"url": base + "/app/headless"}, CTX))["untrusted_data"]
        assert result["view"].startswith("headless") and "sid=session-only" in cookies["/app/headless"]
        assert outside == []
    finally:
        await browser.close()


@pytest.mark.asyncio
async def test_the_sign_in_window_keeps_the_whitelist_and_ends_when_closed(login, display, tmp_path):
    db, base, bad, hits, outside, _ = login
    session = browser_driver.Session(tmp_path / "profile")
    request = {"whitelist": browser_agent.whitelist(db), "folder": str(tmp_path / "box"), "display": display}
    try:
        with pytest.raises(browser_driver.Refused, match="site not whitelisted"):
            await session.command({**request, "op": "signin", "url": bad + "/login"})
        state = await session.command({**request, "op": "signin", "url": base + "/app/start"})
        assert state["signin_active"] and session.headed
        page = session.page
        for url in (bad + "/typed", base + "/other"):  # as typed in the address bar
            with pytest.raises(Exception, match="ERR_BLOCKED_BY_CLIENT"):
                await page.goto(url, timeout=10000)
            await until(lambda: page.url.startswith("chrome-error:"))
            await asyncio.sleep(0.3)
        await page.goto(base + "/app/start")
        async with session.context.expect_page() as popup:
            await page.evaluate("url => { window.open(url + '/popup'); fetch(url + '/xhr').catch(() => {}) }", bad)
        await popup.value
        await until(lambda: len(session.blocked) >= 4)
        assert outside == [] and ("GET", "/other") not in hits
        for opened in list(session.context.pages):  # the owner closes the window
            await opened.close()
        await until(lambda: not session.signing and session.context is None)
        state = await session.command({**request, "op": "signin_status"})
        assert not state["signin_active"] and state["signin_ended"] and state["profile_exists"]
    finally:
        await session.close()
