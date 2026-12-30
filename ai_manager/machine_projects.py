"""Display-only project directory collected by Main's project messaging bridge."""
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
DIRECTORY_TTL = 90
# Room for the union of the shared and local lists, each with MAX_PROJECTS full-length UTF-8 names.
DIRECTORY_BYTES = 9 * 1024 * 1024
READ_HEADER = 'x-linko-project-read'  # a read of a connected project (project_reads.py) on the same authenticated POST
READ_BYTES = 12 * 1024 * 1024  # one file of project_files.MAX_FILE as base64, with room for its fields
READ_SECONDS = 30
RENAME_HEADER = 'x-linko-project-rename'
RENAME_REQUEST_BYTES = 2048
RENAME_APPLY_SECONDS = 25
EXCHANGE_BYTES = MESSAGE_BYTES + DIRECTORY_BYTES + 32
DIRECTORY = 'machine_directory'
DIRECTORY_STATES = ('online', 'offline', 'update', 'unavailable', 'unknown')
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


def exchange(url, packet, timeout=FETCH_SECONDS, *, directory=None):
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
        projects = clean_answer(hello)
    except Exception as error:
        state = failure(error)
        if directory is not None:
            menu_state = 'unknown' if state == 'offline' and not isinstance(error, urllib.error.HTTPError) else state
            directory.record(url, 'unavailable' if menu_state == 'refused' else menu_state)
        return state, None
    if directory is not None:
        directory.record(url, 'unavailable' if projects is None else 'online', projects)
    if projects is None:
        return 'unavailable', None
    if hello.get("project_messaging") != 1:
        return ('refused' if "project_messaging" in hello else 'update'), None

    if directory is not None and hello.get(DIRECTORY) == 1:
        encoded = encode_directory(directory.snapshot())
        field = b', "machine_directory": ' + encoded
        if len(encoded) <= DIRECTORY_BYTES:
            body = body[:-1] + field + b'}'
    try:
        return 'online', read(urllib.request.Request(address, data=body, headers={"Content-Type": "application/json"}),
                              MESSAGE_BYTES)
    except Exception as error:
        return failure(error), None


def carry(url, packet, timeout=READ_SECONDS):
    """(state, reply) of one read that Main carries to or from a listed machine: `exchange` without the polling, with its
    own deadline and size limit, so a large file or a slow machine never delays the messages."""
    body = json.dumps(packet, ensure_ascii=False, allow_nan=False).encode()
    if not machines.tailnet_host(machines.host_of(url)) or len(body) > READ_BYTES:
        return 'unavailable', None
    request = urllib.request.Request(url.rstrip('/') + PATH, data=body,
                                     headers={'Content-Type': 'application/json', READ_HEADER: '1'})
    try:
        return 'online', json.loads(read_reply(request, READ_BYTES, time.monotonic() + timeout))
    except Exception as error:
        return failure(error), None


def rename_exchange(url, packet):
    """One owner rename request over the listed Tailnet peer's existing POST."""
    body = json.dumps(packet, allow_nan=False).encode()
    if not machines.tailnet_host(machines.host_of(url)) or len(body) > RENAME_REQUEST_BYTES:
        return 'unavailable', None
    timeout = RENAME_APPLY_SECONDS if packet['op'] == 'apply' else FETCH_SECONDS
    request = urllib.request.Request(url.rstrip('/') + PATH, data=body,
                                     headers={'Content-Type': 'application/json', RENAME_HEADER: '1'})
    try:
        return 'online', json.loads(read_reply(request, MAX_BYTES, time.monotonic() + timeout))
    except Exception as error:
        state = failure(error)
        if isinstance(error, urllib.error.HTTPError) and error.code == 400 and packet['op'] in ('catalog', 'validate'):
            state = 'update'  # Earlier peers parse this POST only as a messaging batch.
        return state, None


def fetch_projects(url):
    """Refresh the normal quick-switch catalog, including its visibility filter and order."""
    if not machines.tailnet_host(machines.host_of(url)):
        return None
    try:
        request = urllib.request.Request(url.rstrip('/') + PATH)
        return clean_answer(json.loads(read_reply(request, MAX_BYTES, time.monotonic() + FETCH_SECONDS)))
    except Exception as error:
        failure(error)  # closes HTTPError responses
        return None


def encode_directory(rows):
    return json.dumps(rows, ensure_ascii=False, allow_nan=False).encode()


def validate_directory(rows):
    if not isinstance(rows, list) or len(rows) > 2 * machines.MAX_MACHINES or len(encode_directory(rows)) > DIRECTORY_BYTES:
        raise ValueError('Invalid machine directory size')
    seen, out = set(), []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'url', 'state', 'checked_at', 'projects'}:
            raise ValueError('Invalid machine directory row')
        url, state, checked, projects = row['url'], row['state'], row['checked_at'], row['projects']
        if (machines.clean_url(url) != url or url in seen or state not in DIRECTORY_STATES
                or (checked is not None and (type(checked) is not int or not 0 <= checked < 10**12))):
            raise ValueError('Invalid machine directory row')
        if projects is not None:
            cleaned = clean_answer(row)
            if cleaned is None or len(cleaned) != len(projects) or any(set(p) != {'id', 'name', 'order'} for p in projects):
                raise ValueError('Invalid machine directory projects')
            row = {**row, 'projects': cleaned}
        elif state == 'online':
            raise ValueError('Missing online project list')
        seen.add(url)
        out.append(row)
    return out


class Directory:
    def __init__(self, db, listed, clock=time.monotonic):
        self.db, self.listed, self.clock = db, listed, clock
        self.lock = threading.Lock()
        self.states = {}

    def record(self, url, state, projects=None):
        """Keep the GET result independently of the messaging POST."""
        with self.lock:
            if projects is not None:
                saved = self.db.setting(KEY, {})
                if saved.get(url) != projects:
                    listed = {m['url'] for m in self.listed()}
                    self.db.set_setting(KEY, {u: p for u, p in (saved | {url: projects}).items() if u in listed})
            self.states[url] = state, self.clock(), int(time.time())

    def receive(self, rows):
        """Keep matching projects across restarts and time reachability claims locally."""
        listed = {m['url'] for m in self.listed()}
        with self.lock:
            kept = [r for r in rows if r['url'] in listed]
            saved = self.db.setting(KEY, {})
            projects = {u: p for u, p in saved.items() if u in listed}
            projects.update({r['url']: r['projects'] for r in kept if r['projects'] is not None})
            if projects != saved:
                self.db.set_setting(KEY, projects)
            now = self.clock()
            self.states = {r['url']: (r['state'], now, r['checked_at']) for r in kept}

    def _rows(self, listed):
        with self.lock:
            saved, now = self.db.setting(KEY, {}), self.clock()
            rows = []
            for m in listed:
                url = m['url']
                state, at, checked = self.states.get(url, ('unknown', now, None))
                rows.append({'url': url, 'state': state if now - at <= DIRECTORY_TTL else 'unknown',
                             'checked_at': checked, 'projects': saved.get(url)})
            return rows

    def snapshot(self):
        listed = self.listed()
        rows = self._rows(listed)
        for m, row in zip(listed, rows):
            if m.get('self') or m.get('main'):
                row.update(state='online', checked_at=int(time.time()), projects=own_projects(self.db))
            elif not machines.tailnet_host(machines.host_of(m['url'])):
                row.update(state='unavailable', projects=None)
        return rows

    def view(self, listed, *, main=False):
        out = []
        for m, row in zip(listed, self._rows(listed)):
            state, projects = row['state'], row['projects'] or []
            if m.get('self'):
                state, projects = 'here', []
            elif main and not machines.tailnet_host(machines.host_of(m['url'])):
                state, projects = 'unavailable', []
            elif state in ('update', 'unavailable'):
                projects = []
            out.append({**{k: m[k] for k in ('id', 'name', 'url')}, **({'self': True} if m.get('self') else {}),
                        'state': state, 'projects': projects, 'checking': False})
        return out
