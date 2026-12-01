import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

from ai_manager import core, session_env

ROOT = Path(__file__).resolve().parents[1]
OWNER = {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x",
         "XDG_RUNTIME_DIR": "/run/user/1000", "HOME": "/home/owner", "AI_MANAGER_SQLITE_SYNCHRONOUS": "OFF"}


def test_isolated_env_drops_session_and_uses_temp_home(tmp_path):
    env = session_env.isolated(OWNER, tmp_path / "h")
    assert not set(session_env.SESSION_VARS) & set(env)
    assert env["HOME"] == str(tmp_path / "h")
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert env[key].startswith(str(tmp_path))
    assert env["AI_MANAGER_SQLITE_SYNCHRONOUS"] == "OFF"


def test_isolated_env_keeps_the_installed_browsers_reachable(tmp_path):
    """The throwaway HOME must not hide Playwright's installed browsers, or every browser test fails in the gate."""
    owner = tmp_path / "owner"
    (owner / ".cache" / "ms-playwright").mkdir(parents=True)
    env = session_env.isolated({**OWNER, "HOME": str(owner)}, tmp_path / "h")
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(owner / ".cache" / "ms-playwright")
    assert env["HOME"] == str(tmp_path / "h")
    kept = session_env.isolated({**OWNER, "PLAYWRIGHT_BROWSERS_PATH": "/opt/pw"}, tmp_path / "h2")
    assert kept["PLAYWRIGHT_BROWSERS_PATH"] == "/opt/pw"
    assert "PLAYWRIGHT_BROWSERS_PATH" not in session_env.isolated(OWNER, tmp_path / "h3")  # nothing installed


def test_gate_subprocess_env_is_isolated(tmp_path, monkeypatch):
    for key, value in OWNER.items():
        monkeypatch.setenv(key, value)
    seen = {}
    monkeypatch.setattr(core, "execute", lambda argv, cwd, env, timeout: seen.update(env=env) or (0, "", False))
    monkeypatch.setattr(core, "secret_check", lambda *a: None)
    monkeypatch.setattr(core, "changed_tests", lambda *a: [])
    (tmp_path / "tests").mkdir()
    assert core.run_gate(tmp_path, "HEAD")["ok"]
    env = seen["env"]
    assert not set(session_env.SESSION_VARS) & set(env)
    assert env["HOME"] != "/home/owner" and env["HOME"] == env["XDG_CONFIG_HOME"].rsplit("/", 1)[0]
    assert env["AI_MANAGER_SQLITE_SYNCHRONOUS"] == "OFF"


def test_installer_refused_on_live_session(tmp_path):
    live = {"DISPLAY": ":0"}
    assert "live graphical session" in session_env.installer_skip(["bash", "install.sh"], live, tmp_path)
    assert session_env.installer_skip(["bash", "install.sh"], {}, tmp_path) == ""
    assert session_env.installer_skip(["make", "deploy"], live, tmp_path) == ""
    assert session_env.installer_skip(["./install.sh"], {**live, session_env.EXPLICIT: "1"}, tmp_path) == ""
    (tmp_path / "bus").write_text("")
    assert session_env.live_session({}, tmp_path)


@pytest.mark.skipif(not shutil.which("Xvfb"), reason="Xvfb not installed")
def test_private_display_is_not_owner_display(tmp_path):
    env = session_env.isolated(OWNER, tmp_path)
    with session_env.private_display(env) as (private, reason):
        assert not reason and private["DISPLAY"].startswith(":") and "DISPLAY" not in env


def test_private_display_skips_cleanly_without_xvfb(tmp_path):
    with session_env.private_display({}, which=lambda name: None) as (env, reason):
        assert "DISPLAY" not in env and "Xvfb is not installed" in reason


def test_visual_capture_never_uses_owner_display(monkeypatch):
    spec = importlib.util.spec_from_file_location("visual_tool2", ROOT / "harnesses" / "visual" / "tools" / "visual.py")
    visual = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(visual)
    monkeypatch.setenv("DISPLAY", ":0")
    with pytest.raises(visual.Stop, match="--display"):
        visual.capture(visual.argparse.Namespace(display=None, dry_run=False, strip="0,0,10,10", window=None, id=None, out="x.png"))
    with pytest.raises(visual.Stop, match="Xvfb"):
        visual.start_display(which=lambda name: None)
