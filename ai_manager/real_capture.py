"""Real-screen screenshots for a running worker, taken BY THE APP (docs: README "Visual").

A worker runs as the unprivileged `linko-worker`: its launcher drops the environment and it cannot reach the owner's X
display. Instead of making the worker the owner's account (Machine access Full control, `Core.real_display`), the app,
which runs as the owner and sees the display, takes the screenshot on request and returns only the image bytes.

Who: any running worker task (any harness) on a NON-Main machine: the app's own AI_MANAGER_MACHINE_ROLE is set and is not
`main`, and the instance is not restricted (office mode). The Autopilot locks and the Machine access level are not needed.
Main (role `main` or unset) and restricted instances are always refused: Main keeps only the private Xvfb screen.

How: when a task run starts, `issue` writes `.linko-work/capture.json` (git-ignored) in its worktree with a loopback URL
and a random token. `visual.py real-capture` reads it and POSTs to `PATH`. The token lives only while that execution runs
(`revoke` at its end, and with the service), allows `MAX_CAPTURES` captures and `MAX_BYTES` per image. Every capture is
recorded as a `worker.real_capture` event (target, size), never the image. The worker never receives DISPLAY, XAUTHORITY
or any owner file.
"""
import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import harness as harnesses

ROLE_ENV = "AI_MANAGER_MACHINE_ROLE"
PATH = "/api/real-capture"
FILE = ".linko-work/capture.json"
MAX_CAPTURES = 40
MAX_BYTES = 8 * 1024 * 1024
EVENT = "worker.real_capture"
MAIN_REFUSED = ("STOP: the real screen is only for a VM (a machine role other than main). This machine counts as Main: "
                "use the private display (`visual.py display`) and a fresh-profile browser instead.")
RESTRICTED_REFUSED = "STOP: a restricted (office mode) instance has no real screen to capture."
INVALID = "STOP: the capture credential is not valid (this task run ended or the credential is not this run's)."
STRIP = re.compile(r"^\s*-?\d{1,5}\s*,\s*-?\d{1,5}\s*,\s*\d{1,5}\s*,\s*\d{1,5}\s*$")
WINDOW_ID = re.compile(r"^(0x[0-9a-fA-F]{1,12}|\d{1,12})$")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def load_visual():
    """The Visual harness's own capture code (xdotool/wmctrl, strip, clamp, grabbers), loaded once: never duplicated."""
    path = harnesses.BUILTIN_DIR / "visual" / "tools" / "visual.py"
    spec = importlib.util.spec_from_file_location("linko_visual_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refusal(restricted, env=None):
    """None where the real screen may be captured for workers, else the plain STOP line."""
    if restricted:
        return RESTRICTED_REFUSED
    role = (os.environ if env is None else env).get(ROLE_ENV, "").strip().lower()
    return None if role and role != "main" else MAIN_REFUSED


def request_args(body):
    """(namespace for visual.capture, target text) from the worker's request, or raises ValueError (plain reason)."""
    if not isinstance(body, dict):
        raise ValueError("the request must be a JSON object")
    window, wid, strip = (body.get(k) for k in ("window", "id", "strip"))
    for name, value in (("window", window), ("id", wid), ("strip", strip)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be text")
    if window is not None and (not window.strip() or window.startswith("-") or len(window) > 200 or "\x00" in window):
        raise ValueError("window must be part of a window title (max 200 characters, not starting with -)")
    if wid is not None and not WINDOW_ID.match(wid):
        raise ValueError("id must be a window id (decimal or 0x...)")
    if strip is not None and not STRIP.match(strip):
        raise ValueError("strip must be X,Y,W,H in pixels")
    target = (f"window {window!r}" if window else f"id {wid}" if wid else f"strip {strip.strip()}" if strip
              else "default strip")
    return SimpleNamespace(out="", display=None, window=window or None, id=wid or None, strip=strip or None,
                           dry_run=False), target


class Grant:
    def __init__(self, task, eid, root, used):
        self.task = {"id": task["id"], "project_id": task["project_id"]}
        self.eid, self.root, self.used = eid, Path(root), used


class RealCapture:
    """Per-execution credentials and the capture itself. `env`, `which` and the loaded tool are injectable for tests."""

    def __init__(self, core, env=None, which=shutil.which, visual=None):
        self.core, self.env, self.which = core, env, which
        self.visual = visual
        self.grants = {}  # sha256(token) -> Grant
        self.lock = threading.Lock()  # one grab at a time: it is the owner's screen

    def refused(self):
        return refusal(self.core.settings.restricted, self.env)

    def url(self):
        return f"http://127.0.0.1:{self.core.settings.port}{PATH}"

    # -- credential life ----------------------------------------------------------------------------------------
    def issue(self, task, eid, root):
        """Write this execution's credential into its worktree. False (and no file) where the screen is not allowed."""
        self.revoke(eid)
        if self.refused():
            return False
        work = Path(root) / ".linko-work"
        if work.is_symlink():
            return False
        work.mkdir(exist_ok=True)
        if not (work / ".gitignore").exists():
            (work / ".gitignore").write_text("# Working files: never committed or synced.\n*\n")
        row = self.core.db.one("SELECT COUNT(*) AS n FROM events WHERE execution_id=? AND kind=?", (eid, EVENT))
        token = secrets.token_urlsafe(32)
        text = json.dumps({"url": self.url(), "token": token})
        temp = work / f".capture-{secrets.token_hex(4)}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)  # 640: the ACL mask keeps the worker
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(temp, work / "capture.json")
        self.grants[digest(token)] = Grant(task, eid, root, row["n"] if row else 0)
        return True

    def revoke(self, eid):
        for key in [k for k, g in self.grants.items() if g.eid == eid]:
            grant = self.grants.pop(key)
            with contextlib.suppress(OSError):
                (grant.root / FILE).unlink()

    # -- one request ----------------------------------------------------------------------------------------------
    async def handle(self, token, body):
        """(200, png bytes) or (status, STOP line). Never raises for a worker's mistake."""
        if reason := self.refused():
            return 403, reason
        grant = self.grants.get(digest(token or ""))
        if not grant:
            return 403, INVALID
        try:
            args, target = request_args(body)
        except ValueError as error:
            return 422, f"STOP: bad capture request: {error}"
        if grant.used >= MAX_CAPTURES:
            return 429, f"STOP: this task run has used its {MAX_CAPTURES} real-screen captures; use fewer, tighter shots."
        grant.used += 1
        started = time.time()
        try:
            data, geometry = await asyncio.to_thread(self.grab, args)
        except Exception as error:
            text = str(error).removeprefix("STOP: ").strip() or type(error).__name__
            await asyncio.to_thread(self.core.event, grant.task, grant.eid, EVENT,
                                    {"target": target, "error": text[:300], "n": grant.used})
            return 502, f"STOP: capture failed: {text[:400]}"
        payload = {"target": target, "n": grant.used, "bytes": len(data), "seconds": round(time.time() - started, 2)}
        if geometry:
            payload["area"] = f"{geometry[2]}x{geometry[3]}+{geometry[0]}+{geometry[1]}"
        await asyncio.to_thread(self.core.event, grant.task, grant.eid, EVENT, payload)
        return 200, data

    def grab(self, args):
        """The capture itself, in a private temp folder of the app: (png bytes, geometry). Raises with a plain reason."""
        visual = self.visual = self.visual or load_visual()
        with self.lock, tempfile.TemporaryDirectory(prefix="linko-capture-") as folder:
            args.out = str(Path(folder) / "shot.png")
            args.display = self.core.settings.autopilot_display or None
            env = visual.real_env(args, base=self.env if self.env is not None else None)
            with contextlib.redirect_stdout(io.StringIO()):
                geometry = visual.capture(args, self.which, env=env)
            out = Path(args.out)
            if not out.is_file() or out.stat().st_size == 0:
                raise RuntimeError("the screenshot tool produced no image")
            if out.stat().st_size > MAX_BYTES:
                raise RuntimeError(f"the image is over {MAX_BYTES // 1024 // 1024} MB; take a smaller window or strip")
            return out.read_bytes(), geometry
