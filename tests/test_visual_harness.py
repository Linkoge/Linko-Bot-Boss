"""Visual harness: the desktop capture helper (geometry and argument building, no real X) and the screenshot evidence
that rides on a merged task's result."""
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from ai_manager import delivery, harness

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("visual_tool", ROOT / "harnesses" / "visual" / "tools" / "visual.py")
visual = importlib.util.module_from_spec(spec)
spec.loader.exec_module(visual)


def test_visual_is_a_coding_style_merge_worker_with_a_short_description():
    found = harness.builtin("visual")
    assert found.role == "worker" and not found.delivers_files and found.rules == "all"
    assert "screenshots" in found.description and len(found.description) < 200
    text = found.instructions()
    assert "visual.py" in text and "{{HARNESS_DIR}}" not in text
    assert (ROOT / "harnesses" / "visual" / "tools" / "visual.py").is_file()
    assert harness.builtin("coding").prompt in text  # the Coding prompt and rules are kept


def test_geometry_parsing_clamping_and_strip():
    assert visual.parse_xdotool("WINDOW=5\nX=10\nY=20\nWIDTH=300\nHEIGHT=40\nSCREEN=0\n") == (10, 20, 300, 40)
    listing = "0x01 0 0 0 1920 30 host panel\n0x02 0 100 200 640 480 host Terminal\n"
    assert visual.parse_wmctrl(listing, name="terminal") == (100, 200, 640, 480)
    assert visual.parse_wmctrl(listing, wid="0x01") == (0, 0, 1920, 30)
    assert visual.clamp((-10, 1000, 500, 200), (1920, 1080)) == (0, 1000, 490, 80)
    assert visual.strip((1920, 1080)) == (0, 1016, 1920, 64)
    assert visual.parse_rect("1,2,3,4") == (1, 2, 3, 4)
    for bad in (lambda: visual.parse_xdotool("nothing"), lambda: visual.parse_wmctrl(listing, name="zzz"),
                lambda: visual.clamp((2000, 0, 10, 10), (1920, 1080)), lambda: visual.parse_rect("1,2")):
        with pytest.raises(visual.Stop):
            bad()


def test_grab_commands_per_tool():
    geometry = (10, 20, 300, 40)
    assert visual.grab_command("import", geometry, "a.png") == ["import", "-window", "root", "-crop", "300x40+10+20", "+repage", "a.png"]
    assert visual.grab_command("maim", geometry, "a.png") == ["maim", "-g", "300x40+10+20", "a.png"]
    assert visual.grab_command("scrot", geometry, "a.png") == ["scrot", "-o", "-a", "10,20,300,40", "a.png"]
    with pytest.raises(visual.Stop):
        visual.grab_command("nope", geometry, "a.png")


def test_capture_without_any_tool_is_a_clear_error_and_dry_run_builds_the_command(capsys):
    args = types.SimpleNamespace(out="x.png", display=":9", window=None, id=None, strip="0,980,1920,100", dry_run=True)
    with pytest.raises(visual.Stop, match="no screenshot tool"):
        visual.capture(args, which=lambda name: None)
    visual.capture(args, which=lambda name: "/usr/bin/" + name if name == "maim" else None)
    assert capsys.readouterr().out.strip() == "maim -g 1920x100+0+980 x.png"
    assert visual.main(["capture", "--out", "x.png", "--strip", "bad", "--dry-run"]) == 2


def test_evidence_add_copies_images_and_caps_at_twelve(tmp_path):
    folder = tmp_path / "evidence"
    folder.mkdir()
    shots = []
    for number in range(13):
        shots.append(tmp_path / f"s{number:02}.png")
        shots[-1].write_bytes(b"png")
    assert len(visual.evidence_add([str(p) for p in shots[:12]], folder)) == 12
    with pytest.raises(visual.Stop, match="cap"):
        visual.evidence_add([str(shots[12])], folder)
    (tmp_path / "note.txt").write_text("x")
    with pytest.raises(visual.Stop):
        visual.evidence_add([str(tmp_path / "note.txt")], folder)


def test_evidence_becomes_chat_attachment_references(tmp_path):
    from ai_manager.db import Database
    db = Database(tmp_path / "data" / "app.sqlite")
    root = tmp_path / "ws"
    (root / delivery.EVIDENCE_DIR).mkdir(parents=True)
    (root / delivery.EVIDENCE_DIR / "top.png").write_bytes(b"\x89PNG-top")
    (root / delivery.EVIDENCE_DIR / "notes.txt").write_text("skipped")
    task = {"id": "t" * 32, "project_id": "p", "origin_conversation": None}
    shots = delivery.collect_evidence(db, task, root)
    assert [s["name"] for s in shots] == ["top.png"]
    refs = delivery.references({"state": "merged", "evidence": shots})
    assert [r["name"] for r in refs] == ["top.png"] and refs[0]["mime"] == "image/png"
    assert db.setting("attachment:" + shots[0]["id"])["task_id"] == task["id"]
    assert delivery.references({"state": "merged"}) == [] and delivery.collect_evidence(db, task, tmp_path / "none") == []
    json.dumps(refs)


# ---- the real screen: a VM only ---------------------------------------------------------------------------------
def real_args(**extra):
    return types.SimpleNamespace(out="x.png", display=None, window=None, id=None, strip="0,980,1920,100", dry_run=True,
                                 **extra)


def test_vm_detection_needs_role_and_both_locks_and_counts_everything_else_as_main():
    from ai_manager import autopilot
    sudo_ok = lambda *a, **k: types.SimpleNamespace(returncode=0)  # noqa: E731
    sudo_no = lambda *a, **k: types.SimpleNamespace(returncode=1)  # noqa: E731
    vm = {"AI_MANAGER_MACHINE_ROLE": "vm", "AI_MANAGER_AUTOPILOT": "full"}
    assert autopilot.vm_locks(vm, sudo_ok)
    assert not autopilot.vm_locks(vm, sudo_no)  # no OS lock
    assert not autopilot.vm_locks({**vm, "AI_MANAGER_AUTOPILOT": ""}, sudo_ok)  # no config lock
    assert not autopilot.vm_locks({**vm, "AI_MANAGER_MACHINE_ROLE": "main"}, sudo_ok)
    assert not autopilot.vm_locks({"AI_MANAGER_AUTOPILOT": "full"}, sudo_ok)  # unset role is Main
    assert visual.vm_machine({}, sudo_ok) is False


def test_real_capture_refuses_on_main_before_touching_anything(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .linko-work/capture.json up the tree: not a running task's workspace
    called = []
    with pytest.raises(visual.Stop, match="STOP: the real screen is only for a VM"):
        visual.real_capture(real_args(), which=lambda name: called.append(name), vm=lambda: False)
    assert called == []
    assert visual.main(["real-capture", "--out", "x.png", "--dry-run"]) == 2  # this test host is not a VM
    assert "STOP: the real screen" in capsys.readouterr().err


def test_real_capture_on_a_vm_uses_the_real_display_and_session(capsys, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(visual, "run", lambda cmd, env: seen.update(cmd=cmd, env=env) or "")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".Xauthority").write_text("")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    which = lambda name: "/usr/bin/" + name if name == "maim" else None  # noqa: E731
    visual.real_capture(real_args(), which=which, vm=lambda: True)  # --dry-run: prints the command
    assert capsys.readouterr().out.strip() == "maim -g 1920x100+0+980 x.png"
    args = real_args()
    args.dry_run = False
    args.out = str(tmp_path / "shot.png")
    visual.real_capture(args, which=which, vm=lambda: True)
    assert seen["env"]["DISPLAY"] == ":0" and seen["env"]["XAUTHORITY"] == str(tmp_path / ".Xauthority")
    args.display = ":3"
    visual.real_capture(args, which=which, vm=lambda: True)
    assert seen["env"]["DISPLAY"] == ":3"
    # the private-display capture still never takes the owner's screen
    private = real_args()
    private.display, private.dry_run = None, False
    with pytest.raises(visual.Stop, match="no --display"):
        visual.capture(private, which=which)


def png(width, height):
    return b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big")


def test_shrink_sizes_never_upscale_and_cap_the_long_side_at_1200():
    assert visual.shrunk_size((3000, 1500)) == (1200, 600)
    assert visual.shrunk_size((800, 2400)) == (400, 1200)
    assert visual.shrunk_size((1200, 700)) == (1200, 700) and visual.shrunk_size((640, 480)) == (640, 480)
    assert max(visual.shrunk_size((1250, 100))) == 1200  # never below 1000 on the long side for a bigger original


def test_shrink_and_pair_use_imagemagick_when_present_and_skip_with_a_note_otherwise(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)  # Pillow is not a dependency: never required
    big, small, ref = tmp_path / "big.png", tmp_path / "small.png", tmp_path / "ref.png"
    big.write_bytes(png(3000, 1500))
    small.write_bytes(png(640, 480))
    ref.write_bytes(png(1000, 800))
    ran = []
    run = lambda cmd, env: ran.append(cmd) or ""  # noqa: E731
    magick = lambda name: "/usr/bin/" + name if name == "convert" else None  # noqa: E731
    assert visual.shrink(str(big), str(tmp_path / "out.png"), magick, run) == ""
    assert ran[-1] == ["convert", str(big), "-resize", "1200x600!", "PNG:" + str(tmp_path / "out.png")]
    assert visual.shrink(str(small), str(tmp_path / "same.png"), magick, run) == ""  # small: a plain copy
    assert (tmp_path / "same.png").read_bytes() == small.read_bytes() and len(ran) == 1
    assert visual.pair(str(ref), str(small), str(tmp_path / "pair.png"), magick, run) == ""
    assert ran[-1] == ["convert", str(ref), "-resize", "x480", str(small), "-resize", "x480", "+append",
                       "PNG:" + str(tmp_path / "pair.png")]  # same height, reference left, screenshot right
    nothing = lambda name: None  # noqa: E731
    assert "skipped" in visual.shrink(str(big), str(tmp_path / "o2.png"), nothing, run)
    assert "skipped" in visual.pair(str(ref), str(small), str(tmp_path / "p2.png"), nothing, run)
    assert not (tmp_path / "o2.png").exists()
    with pytest.raises(visual.Stop):
        visual.shrink(str(tmp_path / "missing.png"), str(tmp_path / "o3.png"), magick, run)
    assert visual.magick_prefix(lambda n: "/x/" + n if n == "magick" else None) == ["magick", "convert"]


def test_prompt_tells_a_vm_to_use_the_real_screen_and_main_the_private_display():
    text = harness.builtin("visual").instructions()
    for needle in ("real-capture", "REAL screen", "private display", "revert script", "only for Main", "shrink",
                   "pair", "ORIGINAL", "Visual check: none needed"):
        assert needle in text, needle
    added = (ROOT / "harnesses" / "visual" / "prompt.md").read_text()
    assert len(added) < 4000 and "Work lean" not in added  # still short; Coding's text is said once, there
    assert harness.builtin("visual").prompt.count("Work lean") == 1
    assert "Coding or Zero worker" in harness.builtin("visual").description
