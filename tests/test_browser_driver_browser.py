"""The Browser harness against a real Chromium: the driver process, started as the application starts it.

Two local servers stand for two sites: 127.0.0.1 (whitelisted under /app) and localhost (never whitelisted)."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_manager import browser_agent
from ai_manager.db import Database

pytest.importorskip("playwright")
CTX = {"conversation_id": "c1", "project_id": None, "execution_id": "x1", "internal": False}


def site(hits, pages):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve(self):
            hits.append((self.command, self.path))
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
              <button>Send message</button></form>"""),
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
        return (await browser.call("browser_" + name, args, CTX))["untrusted_data"]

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

        # A download lands in the box; submitting a form waits for the owner.
        await call("open", url=base + "/app/")
        got = await call("click", ref=await element(name="Get report"))
        assert got["downloads"][0]["file"] == "report.txt" and (box / "report.txt").read_text() == "numbers"
        await call("open", url=base + "/app/")
        waiting = await call("click", ref=await element(name="Send message"))
        assert waiting["status"] == "waiting_for_owner" and ("POST", "/app/send") not in hits
        done = await browser.decide(waiting["card_id"], True)
        assert done["status"] == "done", done["error"]
        assert ("POST", "/app/send") in hits

        # Upload: asks first, then sends exactly the box file; paths outside are refused before any card.
        await call("open", url=base + "/app/")
        file_input = await element(type="file")
        for path in ("../x", "/etc/hostname"):
            with pytest.raises(ValueError, match="Refused"):
                await call("upload", ref=file_input, path=path)
        upload = await call("upload", ref=file_input, path="report.txt")
        done = await browser.decide(upload["card_id"], True)
        assert done["status"] == "done", done["error"]
        # The site that is not on the list never received anything.
        assert outside == []
        assert (Path(db.path).parent / "browser" / "profile").is_dir()
    finally:
        await browser.close()
