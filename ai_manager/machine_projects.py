"""Project names shared between the owner's own Bot Boss machines, for the menu behind the top row's machine button.

Two halves. `own_projects` with `Access` answers another machine: only id, display name and order, and only to a
machine on this instance's own list, recognised by its real Tailscale address (anything that cannot be established is
refused). `PeerProjects` asks the listed machines from the server, each in its own thread with a hard time limit, and
keeps the last answer of each in the `machine_projects` settings row. A peer's answer is data: it is checked here and
shown as text only.
"""
import ipaddress
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.request

from . import machines
from .proxy import peer_address

PATH = '/api/peer/projects'
KEY = 'machine_projects'  # settings row: {machine url: [{'id', 'name', 'order'}]}
MAX_PROJECTS = 200
MAX_NAME = 80
MAX_BYTES = 128 * 1024
MESSAGE_BYTES = 1024 * 1024
FETCH_SECONDS = 3
STATUS_TTL = 30
FAILED_TTL = 5
_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
# Control characters, and the marks that reorder or hide text around a name.
_INVISIBLE = re.compile('[\x00-\x1f\x7f-\x9f​‎‏ -‮⁠-⁩﻿]')


def clean_name(value) -> str:
    if not isinstance(value, str):
        return ''
    value = value[:MAX_NAME * 4].encode('utf-8', 'replace').decode()  # a lone surrogate cannot be sent on
    return ' '.join(_INVISIBLE.sub(' ', value).split())[:MAX_NAME].strip()


def clean_answer(value):
    """The valid projects of a peer's answer in its order, or None when it is not a project list."""
    items = value.get('projects') if isinstance(value, dict) else None
    if not isinstance(items, list):
        return None
    out = {}
    for item in items[:MAX_PROJECTS]:
        if not isinstance(item, dict):
            continue
        ident, name, order = item.get('id'), clean_name(item.get('name')), item.get('order')
        if (isinstance(ident, str) and _ID.fullmatch(ident) and name and type(order) is int and 0 <= order < 10**6
                and ident not in out):
            out[ident] = {'id': ident, 'name': name, 'order': order}
    return sorted(out.values(), key=lambda p: p['order'])


def own_projects(db, fixed=None) -> list[dict]:
    """The projects in this machine's top row, oldest first; on a restricted instance only its fixed one."""
    rows = db.all("SELECT p.id,p.path,COALESCE(p.display_name,p.name) AS name,COALESCE(s.value,'true') AS visible "
                  "FROM projects p LEFT JOIN settings s ON s.key='project_visible:' || p.id "
                  "WHERE p.status NOT IN ('removed','archived') ORDER BY p.created_at,p.id")
    shown = [r for r in rows if json.loads(r['visible']) and (fixed is None or r['path'] == str(fixed))]
    return [{'id': r['id'], 'name': clean_name(r['name']) or 'Project', 'order': i}
            for i, r in enumerate(shown[:MAX_PROJECTS])]


def _address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return getattr(address, 'ipv4_mapped', None) or address


def _name(value) -> str:
    return value.lower().rstrip('.') if isinstance(value, str) else ''


def listed_addresses(status, entries) -> set:
    """Every Tailscale address of the devices that `entries` name. A device is matched only by what Tailscale itself
    assigned (its addresses and its DNS name), never by the host name the device reports."""
    if not isinstance(status, dict) or not isinstance(status.get('Self'), dict):
        return set()
    suffix = _name(status.get('MagicDNSSuffix'))
    wanted = set()
    for entry in entries:
        for host in (machines.host_of(entry['url']), _name(entry.get('hostname'))):
            if not machines.tailnet_host(host):
                continue
            address = _address(host)
            if address:
                wanted.add(address)
            elif '.' in host:
                wanted.add(host)
            elif suffix:
                wanted.add(f'{host}.{suffix}')
    found = set()
    peers = status.get('Peer')
    for node in [status['Self'], *(peers.values() if isinstance(peers, dict) else [])]:
        if not isinstance(node, dict):
            continue
        ips = node.get('TailscaleIPs')
        own = {a for ip in (ips if isinstance(ips, list) else []) if isinstance(ip, str) and (a := _address(ip))}
        if wanted & (own | ({_name(node.get('DNSName'))} - {''})):
            found |= own
    return found


class Access:
    """Whether a request comes from another listed Bot Boss machine. Blocking (runs `tailscale`): call it in a thread."""

    def __init__(self, discovery, entries, port, clock=time.monotonic):
        self.discovery, self.entries, self.port, self.clock = discovery, entries, port, clock
        self.lock = threading.Lock()
        self.cached, self.until = None, 0

    def status(self):
        with self.lock:  # many requests at once start one `tailscale status`
            if self.clock() >= self.until:
                self.cached = self.discovery.status()
                self.until = self.clock() + (STATUS_TTL if self.cached else FAILED_TTL)
            return self.cached

    def allowed(self, request, trusted, *, main_only=False) -> bool:
        # Anything that came through Cloudflare is public. Tailscale-User-* headers are never read.
        if any(name.startswith('cf-') for name in request.headers.keys()):
            return False
        address = _address(peer_address(request, trusted) or '')
        if address is None or address.is_loopback:
            return False
        status = self.status()
        if not status:
            return False
        from .machine_discovery import self_hosts
        listed = machines.mark_self(self.entries(), self_hosts(status), '', self.port)
        # An instance on this same computer has this address too, so only this instance's own entry is left out.
        peers = [m for m in listed if not m.get('self')]
        if main_only:
            # Only the mark in the shared list selects Main: no name, local override or caller-supplied header does.
            mains = [m for m in machines.read_shared() if m.get('main')]
            if len(mains) != 1 or not any(machines.same(m, mains[0]) for m in peers):
                return False
            peers = mains
        return address in listed_addresses(status, peers)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def failure(error) -> str:
    """The state a failed request proves: 'offline', 'update' (no such page there: an older version), 'refused', or
    'unavailable' when it answered with something else."""
    if isinstance(error, urllib.error.HTTPError):
        error.close()
        # Tailscale Serve answers 502 for a Bot Boss that is not running.
        return {401: 'refused', 403: 'refused', 404: 'update', 502: 'offline', 503: 'offline',
                504: 'offline'}.get(error.code, 'unavailable')
    if isinstance(error, (ValueError, RecursionError)) or isinstance(getattr(error, 'reason', None), ssl.SSLError):
        return 'unavailable'
    return 'offline'  # refused, unresolvable, timed out, broken off or not HTTP at all


def reach(error) -> str:
    """`failure` for what is shown about a machine: 'offline' only when an HTTP answer proves it, 'unknown' when there
    was no HTTP answer at all, which may mean only that this server cannot reach it."""
    state = failure(error)
    return 'unknown' if state == 'offline' and not isinstance(error, urllib.error.HTTPError) else state


def fetch(url, headers=None, timeout=FETCH_SECONDS):
    """(state, projects) of one machine: 'online' with its list, else 'unknown' (no HTTP answer in time), 'offline'
    (502, 503 or 504), 'update' (no such page there: an older version) or 'unavailable' (it refused, or did not answer
    with a project list)."""
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url.rstrip('/') + PATH, headers={'Accept': 'application/json', **(headers or {})})
    body = b''
    try:
        with opener.open(request, timeout=timeout) as response:
            while chunk := response.read1(16384):
                body += chunk
                if len(body) > MAX_BYTES:
                    return 'unavailable', None
                if time.monotonic() > deadline:
                    return 'unknown', None
        projects = clean_answer(json.loads(body))
    except Exception as error:
        state = reach(error)
        return ('unavailable' if state == 'refused' else state), None
    return ('unavailable', None) if projects is None else ('online', projects)


def read_reply(request, limit, deadline) -> bytes:
    """The bounded body of one request to a peer, without redirects or proxies. `failure` names what an exception means."""
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    chunks, size = [], 0
    with opener.open(request, timeout=max(0.05, deadline - time.monotonic())) as response:
        while chunk := response.read1(65536):
            size += len(chunk)
            if size > limit:
                raise ValueError("Peer reply exceeded its limits")
            if time.monotonic() > deadline:
                raise TimeoutError
            chunks.append(chunk)
    return b"".join(chunks)


def exchange(url, packet, timeout=FETCH_SECONDS):
    """(state, reply) over the same Main-to-peer address and no-redirect transport as the project catalog: 'online' with
    the peer's reply, else a state of `failure` and None."""
    if not machines.tailnet_host(machines.host_of(url)):
        return 'unavailable', None
    body = json.dumps(packet, ensure_ascii=False, allow_nan=False).encode()
    if len(body) > MESSAGE_BYTES:
        return 'unavailable', None
    address = url.rstrip('/') + PATH
    deadline = time.monotonic() + timeout

    def read(request, limit):
        return json.loads(read_reply(request, limit, deadline))

    try:
        hello = read(urllib.request.Request(address, headers={"X-Linko-Project-Messaging": "1"}), MAX_BYTES)
        if clean_answer(hello) is None:
            return 'unavailable', None
        if hello.get("project_messaging") != 1:
            # A current version always says whether it accepts this caller; an answer without the field is an older one.
            return ('refused' if "project_messaging" in hello else 'update'), None
        return 'online', read(urllib.request.Request(address, data=body, headers={"Content-Type": "application/json"}),
                    MESSAGE_BYTES)
    except Exception as error:
        return failure(error), None


class PeerProjects:
    def __init__(self, db, fetch=fetch, clock=time.monotonic):
        self.db, self.fetch, self.clock = db, fetch, clock
        self.lock = threading.Lock()
        self.states = {}  # url: the last answer's state since this process started
        self.flying = {}  # url: when the running request started

    def start(self, listed):
        """Ask every other listed tailnet machine that is not being asked already. Never waits for an answer."""
        urls = {m['url'] for m in listed}
        for m in listed:
            url = m['url']
            if m.get('self') or not machines.tailnet_host(machines.host_of(url)):
                continue
            with self.lock:
                if url in self.flying:
                    continue
                self.flying[url] = self.clock()
            threading.Thread(target=self._ask, args=(url, urls), name='machine-projects', daemon=True).start()

    def _ask(self, url, urls):
        state, projects = 'unknown', None
        try:
            state, projects = self.fetch(url)
        finally:
            with self.lock:
                try:
                    if projects is not None:
                        saved = self.db.setting(KEY, {})
                        kept = {u: p for u, p in saved.items() if u in urls} | {url: projects}
                        if kept != saved:
                            self.db.set_setting(KEY, kept)
                finally:
                    self.states[url] = state
                    self.flying.pop(url, None)

    def view(self, listed) -> list[dict]:
        """The list in its own order with what is known now. `checking`: an answer may still come in time."""
        with self.lock:
            saved, states, flying = self.db.setting(KEY, {}), dict(self.states), dict(self.flying)
        out = []
        for m in listed:
            url = m['url']
            row = {'id': m['id'], 'name': m['name'], 'url': url, 'checking': False, 'projects': saved.get(url, [])}
            if m.get('self'):
                row.update(self=True, state='here', projects=[])
            elif not machines.tailnet_host(machines.host_of(url)):
                row.update(state='unavailable', projects=[])  # an outside address is never asked
            else:
                late = url in flying and self.clock() - flying[url] > FETCH_SECONDS + 0.5
                row['checking'] = url in flying and not late
                row['state'] = 'unknown' if late else states.get(url, 'known')
                if row['state'] in ('update', 'unavailable'):
                    row['projects'] = []
            out.append(row)
        return out
