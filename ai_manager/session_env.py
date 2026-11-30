"""Isolated environments for checks and deploy steps: never the owner's graphical session or real HOME.

Gate runs (and tests started by deploy) get no DISPLAY/WAYLAND_DISPLAY/DBUS_SESSION_BUS_ADDRESS/XDG_RUNTIME_DIR, a
throwaway HOME and XDG dirs, and, only when a test needs one, a private Xvfb display. Deploy never runs a project
installer against a live desktop session on its own: `live_session` detects one and `installer_skip` explains the skip.
AI_MANAGER_* variables (the suite's speed switches) are kept, and PLAYWRIGHT_BROWSERS_PATH points at the real
browser cache (installed browsers only; no session state), else every browser test fails under the throwaway HOME.
"""
import contextlib
import os
import shutil
import subprocess
from pathlib import Path

SESSION_VARS = ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_SESSION_ID",
                "XDG_SESSION_TYPE", "XAUTHORITY", "XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "SESSION_MANAGER")
EXPLICIT = "AI_MANAGER_DESKTOP_INSTALL"  # set to 1 by the owner's explicit request for a desktop install


def isolated(environ, home):
    """A copy of `environ` without the owner's session variables, living in the throwaway directory `home`."""
    home = Path(home)
    env = {k: v for k, v in environ.items() if k not in SESSION_VARS}
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache = environ.get("XDG_CACHE_HOME") or (environ.get("HOME") and os.path.join(environ["HOME"], ".cache"))
        if cache and os.path.isdir(os.path.join(cache, "ms-playwright")):
            env["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(cache, "ms-playwright")
    dirs = {"HOME": home, "XDG_CONFIG_HOME": home / ".config", "XDG_DATA_HOME": home / ".local" / "share",
            "XDG_CACHE_HOME": home / ".cache"}
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    env.update({k: str(v) for k, v in dirs.items()})
    return env


@contextlib.contextmanager
def private_display(env, which=shutil.which):
    """Start a private Xvfb and yield (env with DISPLAY set to it, ''), or (env, reason) when none is available."""
    xvfb = which("Xvfb")
    if not xvfb:
        yield env, "no private display: Xvfb is not installed, so display tests are skipped"
        return
    read, write = os.pipe()
    process = subprocess.Popen([xvfb, "-displayfd", str(write), "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
                               pass_fds=(write,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={k: v for k, v in env.items() if k not in SESSION_VARS})
    os.close(write)
    try:
        with os.fdopen(read) as pipe:
            number = pipe.readline().strip()
        if not number.isdigit():
            yield env, "no private display: Xvfb did not start, so display tests are skipped"
        else:
            yield {**env, "DISPLAY": ":" + number}, ""
    finally:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()


def live_session(environ=None, runtime_dir=None):
    """True when a real graphical session of this user looks available (display variables or a session bus)."""
    environ = os.environ if environ is None else environ
    if any(environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")):
        return True
    runtime = Path(runtime_dir or environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        return any((runtime / name).exists() for name in ("bus", "wayland-0"))
    except OSError:
        return False


def installer_skip(argv, environ=None, runtime_dir=None):
    """The reason an automatic project install step must not run now, or '' when it may."""
    environ = os.environ if environ is None else environ
    name = Path(str(argv[0])).name.lower() if argv else ""
    names = [Path(str(a)).name.lower() for a in argv[:3]]
    if not any(n.startswith("install") or n.startswith("setup") for n in [name, *names]):
        return ""
    if environ.get(EXPLICIT) == "1" or not live_session(environ, runtime_dir):
        return ""
    return ("skipped: a live graphical session is available and project install scripts never run against the "
            f"owner's desktop automatically; ask for a desktop install explicitly ({EXPLICIT}=1)")
