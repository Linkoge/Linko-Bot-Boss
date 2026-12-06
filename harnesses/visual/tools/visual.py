#!/usr/bin/env python3
"""Visual harness helper (standard library only): desktop captures and the evidence folder.

  visual.py tools                          which capture tools are installed
  visual.py capture --out FILE [--display :0] [--window NAME | --id WID] [--strip X,Y,W,H] [--dry-run]
  visual.py evidence add FILE [FILE...]    copy screenshots into .linko-work/evidence/ (git-ignored; max 12)
  visual.py evidence list
  visual.py web --url URL --out FILE [--selector SEL] [--size WxH]   Playwright screenshot in a FRESH profile
  visual.py real-capture --out FILE [--window NAME | --id WID | --strip X,Y,W,H] [--display :0] [--dry-run]
                                           the machine's REAL screen on any VM (the app takes the shot for a running
                                           task; no Full control needed); on Main STOP
  visual.py shrink IN OUT                  copy of an image with the long side at most 1200 px (PNG, never upscaled)
  visual.py pair REF SHOT OUT              reference (left) and screenshot (right) in one image at the same height

web is for public pages and our own apps only: it always starts a new, empty browser profile. A persistent profile,
user-data directory, saved cookies or storage state are refused (RULES.md rule 12); logged-in sites, email, forms and
payments go through the owner's Chrome extension, never through a headless browser.

capture crops to ONE window (found with xdotool or wmctrl); with no window it takes a fixed strip (default: the
bottom 64 px of the screen). The application attaches the files of .linko-work/evidence/ to the task result in chat.
Lines that start with `STOP:` are errors: report them, do not work around them.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_EVIDENCE = 12
SHRINK_LONG_SIDE = 1200  # the model never needs more; the ORIGINAL goes into evidence
EVIDENCE_TYPES = (".png", ".jpg", ".jpeg", ".webp")
GRABBERS = ("import", "maim", "scrot")
DEFAULT_STRIP = 64


class Stop(Exception):
    pass


# The same rule as ai_manager/browser_policy.py (this tool is self-contained; tests keep the two equal).
PROFILE_ARG = re.compile(r"^--(user-data-dir|profile-directory|load-extension|disable-extensions-except|"
                         r"remote-debugging-(port|pipe|address)|restore-last-session)\b", re.I)
PROFILE_REFUSED = ("STOP: headless browsing runs only in a fresh profile (no persistent context, user-data directory, "
                   "saved cookies or logins). Use the owner's Chrome extension for logged-in sites.")


def profile_refusal(browser_args=(), user_data_dir=None, storage_state=None):
    """None for a fresh profile, else the STOP line refusing a persistent or saved one."""
    for arg in browser_args or ():
        if PROFILE_ARG.match(str(arg)):
            return f"{PROFILE_REFUSED} ({str(arg).split('=', 1)[0]})"
    if user_data_dir:
        return f"{PROFILE_REFUSED} (--user-data-dir)"
    if storage_state:
        return f"{PROFILE_REFUSED} (--storage-state)"
    return None


def web(args):
    """One Playwright screenshot of a public page or our own app, in a new empty profile (never persistent)."""
    if reason := profile_refusal(args.browser_arg, args.user_data_dir, args.storage_state):
        raise Stop(reason)
    width, _, height = (args.size or "1280x800").partition("x")
    if not (width.isdigit() and height.isdigit()):
        raise Stop("STOP: --size is WIDTHxHEIGHT, e.g. 1280x800")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise Stop("STOP: Playwright is not installed here (skip web screenshots and say so)") from None
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=list(args.browser_arg or []))  # never launch_persistent_context
        try:
            context = browser.new_context(viewport={"width": int(width), "height": int(height)})
            page = context.new_page()
            page.goto(args.url, timeout=45000)
            if args.selector:
                page.locator(args.selector).first.screenshot(path=args.out, timeout=15000)
            else:
                page.screenshot(path=args.out)
        finally:
            browser.close()
    print(args.out)


def available(which=shutil.which):
    return {"finders": [t for t in ("xdotool", "wmctrl") if which(t)],
            "grabbers": [t for t in GRABBERS if which(t)]}


def parse_xdotool(text):
    """`xdotool getwindowgeometry --shell` output -> (x, y, w, h)."""
    values = dict(re.findall(r"^(\w+)=(-?\d+)$", text, re.M))
    try:
        return tuple(int(values[k]) for k in ("X", "Y", "WIDTH", "HEIGHT"))
    except KeyError as error:
        raise Stop("STOP: cannot read the window geometry from xdotool output") from error


def parse_wmctrl(text, wid=None, name=None):
    """`wmctrl -lG` output -> (x, y, w, h) of the window with that id (0x...) or whose title contains name."""
    for line in text.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        title = parts[7] if len(parts) > 7 else ""
        if (wid is not None and int(parts[0], 16) == int(str(wid), 0)) or (name and name.lower() in title.lower()):
            return tuple(int(parts[i]) for i in (2, 3, 4, 5))
    raise Stop("STOP: wmctrl lists no matching window")


def clamp(geometry, screen):
    """Keep the rectangle inside the screen (a window may hang over the edge) and make sure it is not empty."""
    x, y, w, h = geometry
    sw, sh = screen
    x2, y2 = min(x + w, sw), min(y + h, sh)
    x, y = max(x, 0), max(y, 0)
    if x2 - x <= 0 or y2 - y <= 0:
        raise Stop("STOP: the capture area is outside the screen")
    return x, y, x2 - x, y2 - y


def strip(screen, height=DEFAULT_STRIP):
    """The fixed fallback: a full-width strip at the bottom of the screen."""
    sw, sh = screen
    height = min(height, sh)
    return 0, sh - height, sw, height


def parse_rect(text):
    try:
        x, y, w, h = (int(v) for v in text.split(","))
    except ValueError as error:
        raise Stop("STOP: --strip must be X,Y,W,H in pixels") from error
    return x, y, w, h


def grab_command(tool, geometry, out):
    """The argument list that captures exactly this rectangle with the given tool."""
    x, y, w, h = geometry
    if tool == "import":
        return ["import", "-window", "root", "-crop", f"{w}x{h}+{x}+{y}", "+repage", str(out)]
    if tool == "maim":
        return ["maim", "-g", f"{w}x{h}+{x}+{y}", str(out)]
    if tool == "scrot":
        return ["scrot", "-o", "-a", f"{x},{y},{w},{h}", str(out)]
    raise Stop(f"STOP: unknown capture tool {tool}")


def run(cmd, env):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
    if done.returncode:
        raise Stop(f"STOP: {cmd[0]} failed: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout


def screen_size(env, which=shutil.which):
    if which("xdotool"):
        out = run(["xdotool", "getdisplaygeometry"], env).split()
        return int(out[0]), int(out[1])
    if which("xdpyinfo"):
        match = re.search(r"dimensions:\s+(\d+)x(\d+)", run(["xdpyinfo"], env))
        if match:
            return int(match.group(1)), int(match.group(2))
    raise Stop("STOP: cannot read the screen size (install xdotool or x11-utils)")


def find_window(args, env, which=shutil.which):
    if which("xdotool"):
        wid = args.id
        if wid is None:
            found = run(["xdotool", "search", "--onlyvisible", "--name", args.window], env).split()
            if not found:
                raise Stop(f"STOP: no visible window named {args.window!r}")
            wid = found[0]
        return parse_xdotool(run(["xdotool", "getwindowgeometry", "--shell", str(wid)], env))
    if which("wmctrl"):
        return parse_wmctrl(run(["wmctrl", "-lG"], env), wid=args.id, name=args.window)
    raise Stop("STOP: no window finder installed (xdotool or wmctrl); use --strip X,Y,W,H")


REAL_REFUSED = ("STOP: the real screen is only for a VM (a machine role other than main). This machine counts as Main: "
                "use the private display (`visual.py display`) and a fresh-profile browser instead.")
NO_CREDENTIAL = ("STOP: the real screen is only for a VM and a running task: there is no capture credential "
                 "(.linko-work/capture.json) here, so this is Main, a restricted instance or not a task workspace. "
                 "Use the private display (`visual.py display`) and a fresh-profile browser instead.")
CREDENTIAL = Path(".linko-work") / "capture.json"
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


def vm_machine(env=None, run=subprocess.run):
    """True only when this machine counts as a VM: the same detection Autopilot and Machine access use
    (ai_manager.autopilot.vm_locks). Anything unknown, missing or unreadable counts as Main."""
    root = str(Path(__file__).resolve().parents[3])
    if root not in sys.path:
        sys.path.append(root)
    try:
        from ai_manager.autopilot import vm_locks
        return bool(vm_locks(os.environ if env is None else env, run))
    except Exception:
        return False


def real_env(args, base=None):
    """The environment for the owner's real X screen (DISPLAY from --display, the session or :0)."""
    env = dict(os.environ if base is None else base)
    env["DISPLAY"] = args.display or env.get("DISPLAY") or ":0"
    home = env.get("HOME")
    if not env.get("XAUTHORITY") and home and (Path(home) / ".Xauthority").is_file():
        env["XAUTHORITY"] = str(Path(home) / ".Xauthority")
    return env


def find_credential(start=None):
    """The per-execution credential the app wrote into this task's workspace (.linko-work/capture.json), or None.
    Looks in the current directory and its parents; a malformed file or a non-loopback URL counts as none."""
    here = Path(start or Path.cwd()).resolve()
    for folder in (here, *here.parents)[:12]:
        path = folder / CREDENTIAL
        if path.is_file():
            try:
                found = json.loads(path.read_text())
                host = urllib.parse.urlsplit(found["url"]).hostname or ""
                if found["token"] and host in LOOPBACK:
                    return found
            except (OSError, ValueError, KeyError, TypeError):
                return None
            return None
    return None


def app_capture(args, credential, urlopen=None):
    """Ask the app (it runs as the owner and sees the real display) for the shot and write the PNG to --out.
    The app picks the display: the worker never has DISPLAY, XAUTHORITY or any owner file."""
    body = {k: getattr(args, k) for k in ("window", "id", "strip") if getattr(args, k, None)}
    if args.window or args.id:
        body.pop("strip", None)  # the same precedence as capture(): a window wins over a strip
    if getattr(args, "dry_run", False):
        print(f"POST {credential['url']} {json.dumps(body)}  (the app takes the shot; the token is not shown)")
        return
    request = urllib.request.Request(credential["url"], data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + credential["token"], "Content-Type": "application/json"})
    opener = urlopen or urllib.request.build_opener(urllib.request.ProxyHandler({})).open  # never through a proxy
    try:
        with opener(request, timeout=90) as response:
            data = response.read()
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode() or "{}").get("detail")
        except (ValueError, AttributeError):
            detail = None
        detail = detail if isinstance(detail, str) else f"the app answered HTTP {error.code}"
        raise Stop(detail if detail.startswith("STOP:") else f"STOP: the app refused the real-screen capture: {detail}") from None
    except (urllib.error.URLError, OSError) as error:
        raise Stop(f"STOP: the app's capture service is not reachable: {getattr(error, 'reason', error)}") from None
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise Stop("STOP: the app returned something that is not a PNG image")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_bytes(data)
    size = png_size(args.out)
    print(f"captured {'x'.join(map(str, size)) if size else len(data)} via the app -> {args.out}")


def real_capture(args, which=shutil.which, vm=vm_machine, credential=None):
    """capture the REAL display. A process that itself passes the VM locks (Full control: it runs as the owner) takes the
    shot directly; any other worker asks the app through its per-execution credential. Main has neither: STOP."""
    if vm():
        return capture(args, which, env=real_env(args))
    found = credential if credential is not None else find_credential()
    if not found:
        raise Stop(NO_CREDENTIAL)
    return app_capture(args, found)


def capture(args, which=shutil.which, env=None):
    # Never the owner's session unless real_capture passes its environment: otherwise only an explicit --display
    # (a private Xvfb, see `display`) is used.
    if env is None:
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY")}
        if args.display:
            env["DISPLAY"] = args.display
        elif not args.dry_run:
            raise Stop("STOP: no --display given; start a private one with `visual.py display` (never the owner's screen)")
    tools = available(which)
    if not tools["grabbers"]:
        raise Stop("STOP: no screenshot tool installed (need one of import, maim, scrot)")
    if args.strip and not (args.window or args.id):
        geometry = parse_rect(args.strip)
        if not any(geometry[2:]) or geometry[2] <= 0 or geometry[3] <= 0:
            raise Stop("STOP: --strip needs a positive width and height")
        screen = None
    elif args.window or args.id:
        geometry = find_window(args, env, which)
        screen = screen_size(env, which) if which("xdotool") or which("xdpyinfo") else None
    else:
        screen = screen_size(env, which)
        geometry = strip(screen)
    if screen:
        geometry = clamp(geometry, screen)
    cmd = grab_command(tools["grabbers"][0], geometry, args.out)
    if args.dry_run:
        print(" ".join(cmd))
        return
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    run(cmd, env)
    print(f"captured {geometry[2]}x{geometry[3]} at {geometry[0]},{geometry[1]} -> {args.out}")
    return geometry


def evidence_dir():
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=20)
        root = Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip() else Path.cwd()
    except (OSError, subprocess.SubprocessError):
        root = Path.cwd()
    work = root / ".linko-work"
    work.mkdir(parents=True, exist_ok=True)
    if not (work / ".gitignore").exists():
        (work / ".gitignore").write_text("# Working files: never committed or synced.\n*\n")
    folder = work / "evidence"
    folder.mkdir(exist_ok=True)
    return folder


def evidence_files(folder):
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EVIDENCE_TYPES)


def evidence_add(files, folder=None):
    folder = folder or evidence_dir()
    for name in files:
        source = Path(name)
        if source.suffix.lower() not in EVIDENCE_TYPES or not source.is_file():
            raise Stop(f"STOP: {name} is not an image file ({', '.join(EVIDENCE_TYPES)})")
        if source.resolve().parent != folder.resolve():
            if len(evidence_files(folder)) >= MAX_EVIDENCE and not (folder / source.name).exists():
                raise Stop(f"STOP: already {MAX_EVIDENCE} screenshots as evidence; that is the cap")
            shutil.copyfile(source, folder / source.name)
    return evidence_files(folder)


def _tool(which, *names):
    return next((n for n in names if which(n)), None)


def png_size(path):
    """(width, height) of a PNG from its header, else None."""
    try:
        with open(path, "rb") as stream:
            head = stream.read(24)
    except OSError:
        return None
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def image_size(path, which=shutil.which, run=run):
    """(width, height) of an image: PNG header, else Pillow if installed, else ImageMagick identify."""
    if size := png_size(path):
        return size
    try:
        from PIL import Image
        with Image.open(path) as image:
            return image.size
    except Exception:
        pass
    ident = _tool(which, "identify")
    if ident:
        match = re.match(r"(\d+)x(\d+)", run([ident, "-format", "%wx%h", str(path) + "[0]"], os.environ).strip())
        if match:
            return int(match.group(1)), int(match.group(2))
    raise Stop(f"STOP: cannot read the size of {path} (need a PNG, Pillow or ImageMagick identify)")


def shrunk_size(size, limit=SHRINK_LONG_SIDE):
    """The size with the long side at most `limit`; never upscaled (a smaller original is unchanged)."""
    width, height = size
    long_side = max(width, height)
    if long_side <= limit:
        return width, height
    scale = limit / long_side
    return max(1, round(width * scale)), max(1, round(height * scale))


def magick_prefix(which):
    tool = _tool(which, "magick", "convert")
    return [tool] if tool == "convert" else [tool, "convert"] if tool else None


def shrink_command(prefix, source, out, size):
    return [*prefix, str(source), "-resize", f"{size[0]}x{size[1]}!", "PNG:" + str(out)]


def pair_command(prefix, ref, shot, out, height):
    return [*prefix, str(ref), "-resize", f"x{height}", str(shot), "-resize", f"x{height}", "+append", "PNG:" + str(out)]


def shrink(source, out, which=shutil.which, run=run):
    """A PNG copy of `source` with the long side at most SHRINK_LONG_SIDE. Returns a note ('' when done)."""
    if not Path(source).is_file():
        raise Stop(f"STOP: {source} is not a file")
    size = image_size(source, which, run)
    target = shrunk_size(size)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    if target == tuple(size) and png_size(source):
        shutil.copyfile(source, out)  # already small enough: the same pixels
        return ""
    try:
        from PIL import Image  # only when already installed: never a dependency of this tool
        with Image.open(source) as image:
            image.convert("RGBA" if "A" in image.getbands() else "RGB").resize(target).save(out, "PNG")
        return ""
    except ImportError:
        pass
    prefix = magick_prefix(which)
    if not prefix:
        return "skipped: no Pillow or ImageMagick (convert/magick) here; look at the original instead"
    run(shrink_command(prefix, source, out, target), os.environ)
    return ""


def pair(ref, shot, out, which=shutil.which, run=run):
    """Reference (left) and screenshot (right) in one PNG at the same height. Returns a note ('' when done)."""
    for name in (ref, shot):
        if not Path(name).is_file():
            raise Stop(f"STOP: {name} is not a file")
    height = min(image_size(ref, which, run)[1], image_size(shot, which, run)[1])  # never upscale either
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image
        with Image.open(ref) as left, Image.open(shot) as right:
            left, right = (i.convert("RGB").resize((max(1, round(i.width * height / i.height)), height)) for i in (left, right))
            sheet = Image.new("RGB", (left.width + right.width, height))
            sheet.paste(left, (0, 0))
            sheet.paste(right, (left.width, 0))
            sheet.save(out, "PNG")
        return ""
    except ImportError:
        pass
    prefix = magick_prefix(which)
    if not prefix:
        return "skipped: no Pillow or ImageMagick (convert/magick) here; look at both images one after the other"
    run(pair_command(prefix, ref, shot, out, height), os.environ)
    return ""


def start_display(which=shutil.which, size="1280x800x24"):
    """Start a private headless X display (Xvfb) that outlives this command; returns ':N'. Never the owner's screen."""
    xvfb = which("Xvfb")
    if not xvfb:
        raise Stop("STOP: no private display: Xvfb is not installed (skip display screenshots and say so)")
    read, write = os.pipe()
    subprocess.Popen([xvfb, "-displayfd", str(write), "-screen", "0", size, "-nolisten", "tcp"], pass_fds=(write,),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    os.close(write)
    with os.fdopen(read) as pipe:
        number = pipe.readline().strip()
    if not number.isdigit():
        raise Stop("STOP: Xvfb did not start a private display")
    return ":" + number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tools")
    sub.add_parser("display", help="start a private headless display and print its name, e.g. :99")
    cap = sub.add_parser("capture")
    cap.add_argument("--out", required=True)
    cap.add_argument("--display")
    cap.add_argument("--window", help="part of the window title")
    cap.add_argument("--id", help="window id (xdotool decimal or wmctrl 0x...)")
    cap.add_argument("--strip", help="X,Y,W,H fixed rectangle (used when no window is given)")
    cap.add_argument("--dry-run", action="store_true", help="print the capture command instead of running it")
    shot = sub.add_parser("web", help="Playwright screenshot of a public page or our own app (fresh profile only)")
    shot.add_argument("--url", required=True)
    shot.add_argument("--out", required=True)
    shot.add_argument("--selector")
    shot.add_argument("--size", help="WIDTHxHEIGHT, default 1280x800")
    shot.add_argument("--browser-arg", action="append", default=[], help="extra Chromium switch (profiles refused)")
    shot.add_argument("--user-data-dir", help=argparse.SUPPRESS)  # accepted only to refuse it plainly
    shot.add_argument("--storage-state", help=argparse.SUPPRESS)
    real = sub.add_parser("real-capture", help="capture the machine's REAL screen (any VM, via the app; refuses on Main)")
    real.add_argument("--out", required=True)
    real.add_argument("--display", help="default: $DISPLAY or :0")
    real.add_argument("--window", help="part of the window title")
    real.add_argument("--id", help="window id (xdotool decimal or wmctrl 0x...)")
    real.add_argument("--strip", help="X,Y,W,H fixed rectangle (used when no window is given)")
    real.add_argument("--dry-run", action="store_true", help="print the capture command instead of running it")
    small = sub.add_parser("shrink", help="PNG copy with the long side at most 1200 px (look at this; keep the original)")
    small.add_argument("source")
    small.add_argument("out")
    both = sub.add_parser("pair", help="reference (left) and screenshot (right) in one image at the same height")
    both.add_argument("ref")
    both.add_argument("shot")
    both.add_argument("out")
    ev = sub.add_parser("evidence")
    ev.add_argument("action", choices=("add", "list"))
    ev.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    try:
        if args.command == "tools":
            found = available()
            print(f"finders: {', '.join(found['finders']) or 'none'}; grabbers: {', '.join(found['grabbers']) or 'none'}")
        elif args.command == "display":
            print(start_display())
        elif args.command == "capture":
            capture(args)
        elif args.command == "real-capture":
            real_capture(args)
        elif args.command == "shrink":
            print(shrink(args.source, args.out) or args.out)
        elif args.command == "pair":
            print(pair(args.ref, args.shot, args.out) or args.out)
        elif args.command == "web":
            web(args)
        else:
            files = evidence_add(args.files) if args.action == "add" else evidence_files(evidence_dir())
            print("\n".join(f"{p.name} ({p.stat().st_size} bytes)" for p in files) or "no evidence yet")
    except Stop as stop:
        print(stop, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
