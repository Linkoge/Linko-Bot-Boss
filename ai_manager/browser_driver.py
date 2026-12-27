"""The Browser harness's browser process: one Playwright Chromium that can reach only the owner's whitelist.

Self-contained (standard library and Playwright only) so scripts/setup_browser_user.sh can install this one file for the
dedicated `linko-browser` user. The application starts it and talks JSON lines over stdin/stdout; the model never
reaches this process except through the fixed tools in ai_manager/browser_agent.py.

What is enforced here:
* Every request is checked against the whitelist the application sends with each command (route interception). Redirects
  are never left to Chromium (it would follow them without asking): each hop is fetched with redirects off and checked
  before anything is sent to the next URL. WebSockets are routed too, and Chromium's own traffic goes through a local
  proxy that refuses hosts that are not on the list (a backstop for anything route interception does not see).
* A form POST navigation passes only while an action the owner approved is running.
* Uploads, downloads and file reads stay inside the one box folder (no `..`, no symlinks out).

The persistent profile (kept logins) is the owner-approved exception to RULES.md rule 12, for whitelisted sites only.
It is never deleted here and session cookies are kept too, so a sign-in survives restarts and reboots.

When the display the application names is running (the owner's VNC desktop, a local X socket, never TCP) Chromium is a
visible window there, else headless. `signin` opens that window for the owner to sign in themselves: the whitelist still
applies, their own form posts pass, and the agent's page commands are refused until it is done or closed.
"""

import argparse
import asyncio
import base64
import html
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

VERSION = "2026.12.26.1"  # the installed copy runs outside the repository: bump on every change
NOT_WHITELISTED = "site not whitelisted"
FORM_BLOCKED = "form submission without the owner's approval"
BROWSER_ORIGIN_HEADER = "x-linko-browser-harness"
DEFAULT_PORTS = {"http": 80, "https": 443}
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$|^::1$")
REDIRECT_TITLE = "linko-redirect"
MAX_FILE = 50_000_000
TEXT_LIMIT, ELEMENT_LIMIT, READ_LIMIT = 20_000, 150, 100_000
SIGNING_IN = ("The owner is signing in in the browser window, so the page cannot be used now. Wait until they press done "
              "or close the window.")
INTERACTIVE = ("a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [role=link], "
               "[role=tab], [role=menuitem], [role=checkbox], [role=switch], [role=radio], [role=option], "
               "[contenteditable=''], [contenteditable=true], [onclick]")
# What an element is, as the application's approval rules see it. Read right before every action.
FACTS = """el => {
  const clip = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
  const form = el.form || el.closest('form');
  const labels = el.labels ? [...el.labels].map(l => l.innerText).join(' ') : '';
  const tag = el.tagName.toLowerCase();
  const field = tag === 'input' || tag === 'textarea' || tag === 'select';
  const named = clip(el.getAttribute('aria-label') || (field ? '' : el.innerText) || el.getAttribute('title')
    || el.getAttribute('alt') || (['submit', 'button', 'reset'].includes(el.type) ? el.value : '')
    || (el.querySelector('img[alt]') || {}).alt || '');
  const row = el.closest('tr, li, [role=row], [role=listitem]');  // which of several equal buttons this is
  return {tag, type: (el.getAttribute('type') || '').toLowerCase(), role: (el.getAttribute('role') || '').toLowerCase(),
    name: named, label: clip(labels), field_name: clip(el.getAttribute('name') || el.id || ''),
    placeholder: clip(el.getAttribute('placeholder')), autocomplete: clip(el.getAttribute('autocomplete')),
    href: tag === 'a' ? el.href : '', editable: field || el.isContentEditable, in_form: !!form,
    form_method: form ? (form.getAttribute('method') || 'get').toLowerCase() : '',
    form_action: form ? form.action && String(form.action).slice(0, 300) : '',
    row: row ? clip((row.innerText || '').trim().split('\\n')[0]) : ''};
}"""


class Refused(ValueError):
    """Refused by the whitelist or the box folder rules; nothing was done."""


# --- whitelist -------------------------------------------------------------------------------------------------------
def parse_entry(text):
    """'host[:port][/path]' (optionally 'http://...') as (scheme, host, port, path); Refused with a plain reason."""
    if not isinstance(text, str) or not text.strip() or len(text) > 300:
        raise Refused("A whitelist entry is a host or host/path, e.g. github.com/settings")
    value = text.strip()
    scheme = "https"
    if "://" in value:
        scheme, value = value.split("://", 1)
        scheme = scheme.lower()
        if scheme not in DEFAULT_PORTS:
            raise Refused(f"{text}: only http and https sites can be whitelisted")
    if any(c in value for c in "*?#@\\% \t\r\n"):
        raise Refused(f"{text}: use a plain host or host/path (no wildcards, queries or logins)")
    netloc, _, path = value.partition("/")
    try:
        parts = urlsplit("//" + netloc)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise Refused(f"{text}: not a valid host") from None
    if not HOST.match(host) or ("." not in host and host not in LOOPBACK):
        raise Refused(f"{text}: not a valid host")
    segments = [s for s in path.split("/") if s]
    if any(s in (".", "..") for s in segments):
        raise Refused(f"{text}: the path cannot contain . or ..")
    if host in LOOPBACK:
        scheme = "http" if "://" not in text else scheme
    return scheme, host, port, "/" + "/".join(segments) if segments else ""


def entry_text(entry):
    """The stored, normalized form of a parsed entry."""
    scheme, host, port, path = entry
    prefix = "http://" if scheme == "http" and host not in LOOPBACK else ""
    host = f"[{host}]" if ":" in host else host
    return f"{prefix}{host}{':' + str(port) if port else ''}{path}"


def _target(url):
    """(scheme, host, port, path) of a request URL, or None when it must never be allowed."""
    try:
        parts = urlsplit(url)
        scheme = {"ws": "http", "wss": "https"}.get(parts.scheme.lower(), parts.scheme.lower())
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        return None
    if scheme not in DEFAULT_PORTS or not host or parts.username or parts.password or "\\" in url:
        return None
    return scheme, host, port or DEFAULT_PORTS[scheme], parts.path or "/"


def _host_matches(entry, target):
    scheme, host, port, _ = entry
    wanted_scheme, wanted_host, wanted_port, _ = target
    if host != wanted_host:
        return False
    # https is always as safe as asked; plain http only where the entry says so.
    if wanted_scheme == "http" and scheme != "http":
        return False
    return wanted_port == (port or DEFAULT_PORTS[wanted_scheme])


def allowed(url, whitelist):
    """True when `url` is on the list: same host (and port) and, for an entry with a path, under that path."""
    target = _target(url)
    if not target:
        return False
    path = target[3]
    # A server may decode these into another path than the one checked.
    decoded = unquote(path)
    unsafe = re.search(r"%(2f|5c|25)", path, re.I) or "\\" in decoded or {".", ".."} & set(decoded.split("/"))
    for text in whitelist or ():
        entry = parse_entry(text)
        if not _host_matches(entry, target):
            continue
        prefix = entry[3]
        if not prefix or (not unsafe and (path == prefix or path.startswith(prefix + "/"))):
            return True
    return False


def host_allowed(scheme, host, port, whitelist):
    return any(_host_matches(parse_entry(t), (scheme, host, port, "/")) for t in whitelist or ())


def refusal_text(url):
    return (f"{NOT_WHITELISTED}: {url[:300]} is not on the owner's whitelist, so the request was blocked. Only the "
            "owner can change the whitelist; tell them the host or path you need.")


# --- the box folder --------------------------------------------------------------------------------------------------
def box_path(folder, name):
    """The real path of `name` inside the box folder; Refused for anything that is or resolves outside it."""
    if not isinstance(name, str) or not name.strip() or "\0" in name or len(name) > 1000:
        raise Refused("Name a file inside the box folder")
    root = Path(os.path.realpath(folder))
    asked = Path(name)
    if ".." in asked.parts or name.startswith("~"):
        raise Refused(f"Refused: {name} leaves the box folder {root} (no '..' or '~')")
    path = Path(os.path.realpath(asked if asked.is_absolute() else root / asked))
    if path != root and root not in path.parents:
        raise Refused(f"Refused: {name} is outside the box folder {root}")
    return path


def box_list(folder):
    root = box_path(folder, ".")
    found = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(base, d)))
        for name in sorted(files):
            path = Path(base) / name
            if path.is_symlink():
                continue
            found.append({"path": str(path.relative_to(root)), "size": path.stat().st_size})
            if len(found) >= 500:
                return found
    return found


def box_bytes(folder, name, limit=MAX_FILE):
    """The file's bytes, opened without following a last-moment symlink."""
    path = box_path(folder, name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused(f"Cannot open {name}: {error.strerror}") from None
    with os.fdopen(fd, "rb") as stream:
        import stat
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused(f"{name} is not a regular file")
        if info.st_size > limit:
            raise Refused(f"{name} is larger than {limit} bytes")
        return stream.read(limit + 1)[:limit]


LESSONS = "lessons.md"  # written only after the owner approves a lesson (browser_agent.py): never by a download


def free_name(folder, suggested):
    """A new file path in the box for a download: never a path, never overwriting."""
    name = re.sub(r"[\x00-\x1f/\\]", "_", os.path.basename(str(suggested or "")))[:180].lstrip(".") or "download"
    if name.casefold() == LESSONS:
        name = "downloaded-" + name
    root = box_path(folder, ".")
    stem, suffix = os.path.splitext(name)
    for number in range(1, 1000):
        path = root / (name if number == 1 else f"{stem} ({number}){suffix}")
        if not os.path.lexists(path):
            return path
    raise Refused("Too many files with that name")


# --- the display and the profile -------------------------------------------------------------------------------------
def display_status(display):
    """(available, reason) for an X display of this machine such as ':1'. Only its local socket is ever used."""
    match = re.fullmatch(r":(\d{1,5})(\.\d+)?", display or "")
    if not match:
        return False, "no display is configured"
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        try:
            probe.connect(f"/tmp/.X11-unix/X{match[1]}")
        except OSError as error:
            return False, f"display {display} is not running ({error.strerror or error})"
    return True, None


def keep_session_cookies(profile):
    """Many sign-ins are session cookies, which Chromium keeps over a restart only with "continue where you left off".
    The saved tabs are removed, so no page ever loads by itself."""
    default = Path(profile) / "Default"
    default.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = default / "Preferences"
    try:
        preferences = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        preferences = {}
    preferences.setdefault("session", {})["restore_on_startup"] = 1
    staged = default / "Preferences.linko"
    staged.write_text(json.dumps(preferences), encoding="utf-8")
    os.replace(staged, path)
    shutil.rmtree(default / "Sessions", ignore_errors=True)


# --- the browser -----------------------------------------------------------------------------------------------------
class Proxy:
    """Chromium's only way out: refuses hosts that are not on the current whitelist."""

    def __init__(self, whitelist):
        self.whitelist, self.server, self.port = whitelist, None, None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        remote = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            first, _, rest = head.partition(b"\r\n")
            method, target, version = first.decode("latin-1").split(" ", 2)
            if method == "CONNECT":
                parts = urlsplit("//" + target)
                host, port, scheme = parts.hostname, parts.port or 443, "https"
                # ws:// is tunnelled with CONNECT too.
                permitted = (host_allowed("https", host, port, self.whitelist())
                             or host_allowed("http", host, port, self.whitelist()))
            else:
                parts = urlsplit(target)
                host, port, scheme = parts.hostname, parts.port or 80, parts.scheme
                permitted = scheme == "http" and host_allowed("http", host, port, self.whitelist())
            if not permitted:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            upstream_reader, remote = await asyncio.wait_for(asyncio.open_connection(host, port), 30)
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
                lines = [h for h in rest.split(b"\r\n") if h and not h.lower().startswith((b"proxy-", b"connection:"))]
                remote.write(f"{method} {path} {version}\r\n".encode("latin-1")
                             + b"\r\n".join([*lines, b"Connection: close"]) + b"\r\n\r\n")
            await asyncio.gather(self.pipe(reader, remote), self.pipe(upstream_reader, writer))
        except Exception:
            pass
        finally:
            for side in (writer, remote):
                if side:
                    side.close()

    @staticmethod
    async def pipe(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()


class Session:
    def __init__(self, profile):
        self.profile = Path(profile)
        self.whitelist, self.folder = [], None
        self.playwright = self.context = self.page = self.proxy = None
        self.blocked, self.downloads, self.refs, self.dialog = [], [], {}, None
        self.approved = False
        self.saving = set()
        self.display, self.headed, self.window_failed = None, False, False
        self.view = "not started"
        self.signing, self.signin_ended = False, None

    async def start(self):
        if self.context:
            return
        from playwright.async_api import async_playwright
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.profile, 0o700)
        keep_session_cookies(self.profile)
        if not self.proxy:
            self.proxy = Proxy(lambda: self.whitelist)
            await self.proxy.start()
        if not self.playwright:
            self.playwright = await async_playwright().start()
        headed, reason = display_status(self.display)
        try:
            context = await self.launch(headed)
        except Exception as error:
            if not headed or self.signing:
                raise
            self.window_failed, headed = True, False
            reason = f"no window could open on {self.display}: {str(error).splitlines()[0][:200]}"
            context = await self.launch(False)
        self.context, self.headed = context, headed
        self.view = (f"visible window on display {self.display} (watch over VNC)" if headed
                     else f"headless, nothing to watch: {reason}")
        context.on("close", self.gone)
        await context.route("**/*", self.route)
        await context.route_web_socket("**/*", self.web_socket)
        context.on("page", self.watch)
        for page in context.pages:
            self.watch(page)
        self.page = context.pages[0] if context.pages else await context.new_page()

    async def launch(self, headed):
        options = {"env": {**os.environ, "DISPLAY": self.display}} if headed else {}
        if self.signing:
            options["no_viewport"] = True  # the page follows the window the owner sizes
        return await self.playwright.chromium.launch_persistent_context(
            # The same full Chromium with and without a window, so both read the profile the same way.
            str(self.profile), channel="chromium", headless=not headed, accept_downloads=True,
            service_workers="block", proxy={"server": f"http://127.0.0.1:{self.proxy.port}"},
            args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-quic",
                  "--dns-prefetch-disable", "--disable-background-networking", "--disable-component-update",
                  "--no-pings"], **options)

    def end_signin(self):
        if self.signing:
            self.signing, self.signin_ended = False, time.time()

    def gone(self, context):
        """Chromium ended by itself: the owner closed the window, or the display went away."""
        if context is self.context:
            self.context = self.page = None
            self.refs = {}
            self.end_signin()

    def watch(self, page):
        self.page = page  # a popup or new tab becomes the page the tools work on
        page.on("download", lambda download: self.saving.add(asyncio.ensure_future(self.save(download))))
        page.on("close", lambda closed: self.closed(closed))
        page.on("dialog", lambda dialog: asyncio.ensure_future(
            dialog.accept() if self.approved or self.signing and dialog.type == "beforeunload" else self.decline(dialog)))

    async def decline(self, dialog):
        """"Are you sure?" is answered yes only for an action the owner approved."""
        if dialog.type in ("confirm", "prompt"):
            self.dialog = dialog.message[:300]
        await dialog.dismiss()

    def closed(self, page):
        if not self.context:
            return
        if not self.context.pages:  # the last window is closed: end Chromium so everything is written to the profile
            asyncio.ensure_future(self.close())
        elif page is self.page:
            self.page = self.context.pages[-1]

    async def save(self, download):
        try:
            if not allowed(download.url, self.whitelist) and not download.url.startswith(("blob:", "data:")):
                await download.cancel()
                return
            path = free_name(self.folder, download.suggested_filename)
            await download.save_as(path)
            self.downloads.append({"file": path.name, "size": path.stat().st_size, "from": download.url[:300]})
        except Exception as error:
            self.downloads.append({"error": f"download failed: {error}"[:300]})

    def block(self, url, why=None):
        if len(self.blocked) < 50:
            self.blocked.append({"url": url[:300], "why": why or NOT_WHITELISTED})

    async def route(self, route):
        try:
            await self.checked(route)
        except Exception as error:  # fail closed
            self.block(route.request.url, f"request failed: {str(error).splitlines()[0][:200]}")
            try:
                await route.abort()
            except Exception:
                pass

    async def checked(self, route):
        request = route.request
        url, method = request.url, request.method
        navigation = request.is_navigation_request()
        if not allowed(url, self.whitelist):
            self.block(url)
            return await route.abort("blockedbyclient")
        if navigation and method not in ("GET", "HEAD") and not (self.approved or self.signing):
            self.block(url, FORM_BLOCKED)
            return await route.abort("blockedbyclient")
        if request.resource_type == "eventsource":
            self.block(url, "event streams are not supported")
            return await route.abort()
        headers = None
        if method not in ("GET", "HEAD", "OPTIONS"):
            headers = {k: v for k, v in (await request.all_headers()).items()
                       if k.lower() != BROWSER_ORIGIN_HEADER and not k.startswith(":")}
            headers[BROWSER_ORIGIN_HEADER] = "1"
        response = await route.fetch(headers=headers, max_redirects=0)
        current = url
        for _ in range(10):
            location = response.headers.get("location")
            if response.status not in (301, 302, 303, 307, 308) or not location:
                return await route.fulfill(response=response)
            target = urljoin(current, location)
            if not allowed(target, self.whitelist):
                self.block(target, f"{NOT_WHITELISTED} (redirect from {current[:200]})")
                return await route.abort("blockedbyclient")
            keeps_method = response.status in (307, 308) or method in ("GET", "HEAD")
            if navigation:
                if not keeps_method:
                    method = "GET"
                elif method not in ("GET", "HEAD"):
                    self.block(target, "a redirect that re-sends a form is not followed")
                    return await route.abort("blockedbyclient")
                # A new navigation of the page itself, so the next hop comes back through this check.
                page = (f'<!doctype html><title>{REDIRECT_TITLE}</title><meta http-equiv="refresh" '
                        f'content="0;url={html.escape(target, quote=True)}">')
                return await route.fulfill(status=200, content_type="text/html", body=page)
            if headers is None:
                headers = await request.all_headers()
            if urlsplit(target)[:2] != urlsplit(url)[:2]:  # never carry cookies or logins to another origin
                headers = {k: v for k, v in headers.items()
                           if k.lower() not in ("cookie", "authorization", "host", "origin", "referer")
                           and not k.startswith(":")}
            options = {} if keeps_method else {"method": "GET", "post_data": ""}
            response = await route.fetch(url=target, headers={k: v for k, v in headers.items() if k[0] != ":"},
                                         max_redirects=0, **options)
            current = target
        self.block(url, "too many redirects")
        await route.abort()

    async def web_socket(self, socket):
        if allowed(socket.url, self.whitelist):
            socket.connect_to_server()
        else:
            self.block(socket.url)
            await socket.close()

    async def settle(self):
        """Wait for the page (and any checked redirect hops) to finish loading, and for downloads to be saved."""
        await asyncio.sleep(0.2)
        for _ in range(100):
            try:
                await self.page.wait_for_load_state("load", timeout=5000)
                if await self.page.title() != REDIRECT_TITLE or any(NOT_WHITELISTED in b["why"] for b in self.blocked):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)
        if self.saving:
            await asyncio.wait(self.saving, timeout=60)
            self.saving = {t for t in self.saving if not t.done()}

    async def report(self, extra=None):
        """Where the browser is now, what was blocked and what was downloaded since the last report."""
        value = {"url": self.page.url, "title": await self.page.title(), "view": self.view, **(extra or {})}
        if value["title"] == REDIRECT_TITLE or value["url"].startswith("chrome-error:"):
            value["title"] = ""
        if self.dialog:
            value["dialog"], self.dialog = self.dialog, None
        if self.blocked:
            value["blocked"], self.blocked = self.blocked, []
        if self.downloads:
            value["downloads"], self.downloads = self.downloads, []
        return value

    def handle_of(self, ref):
        handle = self.refs.get(ref)
        if not handle:
            raise Refused("Unknown element reference; call browser_read again and use a ref from it")
        return handle

    async def facts(self, ref):
        try:
            return await self.handle_of(ref).evaluate(FACTS)
        except Refused:
            raise
        except Exception:
            raise Refused("That element is no longer on the page; call browser_read again") from None

    async def snapshot(self):
        self.refs, elements = {}, []
        for number, handle in enumerate(await self.page.query_selector_all(INTERACTIVE)):
            if len(elements) >= ELEMENT_LIMIT:
                break
            try:
                if not await handle.is_visible() and await handle.evaluate("e => e.type !== 'file'"):
                    continue
                facts = await handle.evaluate(FACTS)
            except Exception:
                continue
            ref = f"e{number}"
            self.refs[ref] = handle
            elements.append({"ref": ref, **{k: v for k, v in facts.items()
                                            if v and k in ("tag", "type", "role", "name", "label", "field_name",
                                                           "placeholder", "href")}})
        try:
            text = await self.page.inner_text("body", timeout=5000)
        except Exception:
            text = ""
        return {"text": text[:TEXT_LIMIT], "text_truncated": len(text) > TEXT_LIMIT, "elements": elements}

    def state(self):
        """Sign-in and profile status; never starts Chromium."""
        return {"signin_active": self.signing, "signin_ended": self.signin_ended, "view": self.view,
                "profile_exists": self.profile.is_dir(), "blocked": list(self.blocked)}

    async def signin(self, url):
        """A visible window on the display for the owner to sign in themselves."""
        if not url:
            if not self.whitelist:
                raise Refused("The whitelist is empty; add the site to sign in to first")
            scheme, host, port, path = parse_entry(self.whitelist[0])
            url = f"{scheme}://{f'[{host}]' if ':' in host else host}{f':{port}' if port else ''}{path}"
        elif "://" not in url:
            url = "https://" + url
        if not allowed(url, self.whitelist):
            raise Refused(refusal_text(url))
        available, reason = display_status(self.display)
        if not available:
            raise Refused(f"Cannot open a sign-in window: {reason}. Start the VNC desktop and try again.")
        if not self.signing:
            await self.close()
            self.blocked, self.signing, self.signin_ended = [], True, None
            try:
                await self.start()
            except Exception as error:
                self.signing = False
                await self.close()
                raise Refused(f"No sign-in window could open on {self.display}: "
                              f"{str(error).splitlines()[0][:300]}") from None
        try:
            await self.page.goto(url, timeout=30000)
        except Exception:
            pass  # the window stays; the owner sees what happened and what was blocked is in the status
        return self.state()

    async def command(self, request):
        op = request["op"]
        self.whitelist = [entry_text(parse_entry(t)) for t in request.get("whitelist") or []]
        self.folder = request.get("folder")
        self.display = request.get("display")
        self.approved = bool(request.get("approved"))
        try:
            return await self.run(op, request)
        finally:
            self.approved = False

    async def run(self, op, request):
        if op == "signin_status":
            return self.state()
        if op == "signin":
            return await self.signin(request.get("url"))
        if op == "signin_done":
            if self.signing:
                await self.close()  # closing writes cookies and storage to the profile
            state, self.blocked = self.state(), []
            return state
        if self.signing:
            raise Refused(SIGNING_IN)
        if op == "open":
            url = request["url"]
            if "://" not in url:
                url = "https://" + url
            if not allowed(url, self.whitelist):
                raise Refused(refusal_text(url))
            if self.context and not self.headed and not self.window_failed and display_status(self.display)[0]:
                await self.close()  # the display appeared: show the new page there
        await self.start()
        if op == "open":
            self.refs = {}
            try:
                await self.page.goto(url, timeout=30000)
            except Exception as error:
                await self.settle()
                if self.blocked:
                    raise Refused(refusal_text(self.blocked[-1]["url"])) from None
                if not self.downloads and "Download is starting" not in str(error):
                    raise Refused("Could not open the page: " + str(error).splitlines()[0][:300]) from None
            await self.settle()
            if any(NOT_WHITELISTED in b["why"] for b in self.blocked) and (
                    await self.page.title() == REDIRECT_TITLE or self.page.url.startswith("chrome-error:")):
                raise Refused(refusal_text(self.blocked[-1]["url"]))
            return await self.report()
        if not allowed(self.page.url, self.whitelist) and self.page.url not in ("about:blank", ""):
            if not self.page.url.startswith("chrome-error:"):
                await self.page.goto("about:blank")  # the list was narrowed: nothing off it stays readable
        if op == "read":
            return await self.report(await self.snapshot())
        if op == "back":
            self.refs = {}
            await self.page.go_back(timeout=30000)
            await self.settle()
            return await self.report()
        if op == "screenshot":
            image = await self.page.screenshot(type="jpeg", quality=70, timeout=30000)
            return await self.report({"image": base64.b64encode(image).decode()})
        if op == "inspect":
            return {"url": self.page.url, "facts": await self.facts(request["ref"])}
        if op in ("click", "fill", "select", "press", "upload"):
            ref = request["ref"]
            facts = await self.facts(ref)
            expected = request.get("expect") or {}
            if self.page.url != expected.get("url") or facts != expected.get("facts"):
                raise Refused("The page changed since this action was checked; nothing was done. Read it again.")
            handle = self.handle_of(ref)
            if op == "click":
                await handle.click(timeout=10000)
            elif op == "fill":
                await handle.fill(request["value"], timeout=10000)
            elif op == "select":
                await handle.select_option(request["value"], timeout=10000)
            elif op == "press":
                await handle.press(request["key"], timeout=10000)
            else:
                name = request["path"]
                data = box_bytes(self.folder, name)
                await handle.set_input_files({"name": box_path(self.folder, name).name, "buffer": data,
                                              "mimeType": mimetypes.guess_type(name)[0] or "application/octet-stream"},
                                             timeout=30000)
            await self.settle()
            return await self.report({"done": op})
        raise Refused(f"Unknown browser command {op}")

    async def close(self):
        """End Chromium; the profile stays."""
        context, self.context, self.page, self.refs = self.context, None, None, {}
        playwright, self.playwright = self.playwright, None
        proxy, self.proxy = self.proxy, None
        for closer in (context and context.close, playwright and playwright.stop):
            if closer:
                try:
                    await closer()
                except Exception:
                    pass
        if proxy and proxy.server:
            proxy.server.close()
        self.end_signin()


async def serve(profile, stdin=None, stdout=None):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), stdin or sys.stdin)
    out = stdout or sys.stdout
    session = Session(profile)
    # A service stop or reboot closes Chromium properly, so the profile is written.
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        while line := await reader.readline():
            request = json.loads(line)
            try:
                reply = {"ok": True, "result": await asyncio.wait_for(session.command(request), 120)}
            except Refused as error:
                reply = {"ok": False, "refused": True, "error": str(error)}
                if session.blocked and not session.signing:  # a sign-in keeps its list for the owner
                    reply["blocked"], session.blocked = session.blocked, []
            except Exception as error:
                reply = {"ok": False, "error": f"{type(error).__name__}: {error}"[:600]}
            out.write(json.dumps({"id": request.get("id"), **reply}) + "\n")
            out.flush()
    finally:
        await session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--profile", help="profile directory (default: ~/profile of the user running this)")
    args = parser.parse_args()
    os.umask(0o007)  # downloads stay readable by the owner through the box folder's default ACL
    try:
        asyncio.run(serve(args.profile or Path.home() / "profile"))
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    main()
