"""Saved machines (other Bot Boss instances) for the header menu's one-click instance switcher.

Two sources, merged on every read: the shared list `ai_manager/machines.json` (committed; only name, url, an
optional tailscale hostname and `main` on Main's own entry; only Main writes it, see also machine_discovery.py) and
this instance's own settings rows (`machines`: local additions, renames; `machines_hidden`: shared entries this instance hides). A local entry with
the same url or hostname overrides the shared one. The shared list's order is the order every machine shows; Main keeps
its own entry first and marks it (`claim_main`): the others recognise Main by that mark, never by its
name. Each instance keeps its own login.
"""
import hashlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger('ai_manager.machines')
KEY = 'machines'
HIDDEN_KEY = 'machines_hidden'
MAX_MACHINES = 50
DEFAULT_PORT = 8787
SHARED_ENV = 'AI_MANAGER_MACHINES_FILE'
SHARED_FILE = Path(__file__).resolve().parent / 'machines.json'
_CONTROL = re.compile(r'[\x00-\x20\x7f]')


def clean_url(value) -> str:
    """Normalise an http(s) URL to scheme://host[:port][/path]; reject anything else."""
    if not isinstance(value, str):
        raise ValueError('URL must be text')
    value = value.strip()
    if value and '://' not in value and not _CONTROL.search(value):
        value = 'http://' + value  # "100.1.2.3:8787" or "host.tail.ts.net" typed without a scheme
    if not value or len(value) > 300 or _CONTROL.search(value) or '\\' in value:
        raise ValueError('Enter a valid http or https URL')
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        raise ValueError('Enter a valid http or https URL') from None
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise ValueError('Enter a valid http or https URL')
    if parts.fragment or parts.query:
        raise ValueError('URL must not contain a query or fragment')
    return f'{parts.scheme}://{parts.netloc}{parts.path.rstrip("/")}'


def clean(items) -> list[dict]:
    """Validate a full replacement list; ids are kept or assigned, names and URLs must be unique."""
    if not isinstance(items, list) or len(items) > MAX_MACHINES:
        raise ValueError(f'At most {MAX_MACHINES} machines fit in the list')
    out, names, urls = [], set(), set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('Each machine needs a name and a URL')
        name = item.get('name')
        if not isinstance(name, str) or not (name := ' '.join(name.split())) or len(name) > 60:
            raise ValueError('Name must be 1-60 characters')
        url = clean_url(item.get('url'))
        if name.lower() in names:
            raise ValueError(f'The name "{name}" is already used by another machine')
        if url.lower() in urls:
            raise ValueError(f'{url} is already in the list')
        names.add(name.lower())
        urls.add(url.lower())
        ident = item.get('id')
        out.append({'id': ident if isinstance(ident, str) and re.fullmatch(r'[0-9a-f]{12}', ident) else uuid.uuid4().hex[:12],
                    'name': name, 'url': url})
    return out


def host_of(url) -> str:
    try:
        return (urlsplit(url).hostname or '').lower().rstrip('.')
    except ValueError:
        return ''


def tailnet_host(host) -> bool:
    """A Tailscale address: 100.64.0.0/10, a *.ts.net name, or a bare MagicDNS name (one label, no dots)."""
    host = (host or '').lower().rstrip('.')
    if not host or not re.fullmatch(r'[a-z0-9.\-]+', host):
        return False
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network('100.64.0.0/10')
    except ValueError:
        pass
    return host.endswith('.ts.net') or '.' not in host


def shared_path() -> Path:
    return Path(os.environ.get(SHARED_ENV) or SHARED_FILE)


def shared_id(url) -> str:
    return hashlib.sha256(url.lower().encode()).hexdigest()[:12]


def read_shared(path=None) -> list[dict]:
    """The committed list, tailnet entries only; anything else is dropped with a log line (a repo change must not
    be able to inject outside links)."""
    path = Path(path) if path else shared_path()
    try:
        data = json.loads(path.read_text())
        items = data.get('machines') if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError('expected {"machines": [...]}')
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        log.warning('shared machine list %s unreadable: %s', path, error)
        return []
    out, urls = [], set()
    for item in items[:MAX_MACHINES * 2]:
        try:
            if not isinstance(item, dict):
                raise ValueError('not an object')
            name = ' '.join(str(item.get('name', '')).split())
            url = clean_url(item.get('url'))
            if not name or len(name) > 60:
                raise ValueError('bad name')
            if not tailnet_host(host_of(url)):
                raise ValueError('not a tailnet address')
            hostname = item.get('hostname')
            hostname = hostname.strip().lower().rstrip('.') if isinstance(hostname, str) else ''
            if hostname and not tailnet_host(hostname):
                raise ValueError('hostname is not a tailnet name')
        except ValueError as error:
            log.warning('shared machine entry dropped (%s): %.80r', error, item)
            continue
        if url.lower() in urls:
            continue
        urls.add(url.lower())
        out.append({'name': name, 'url': url, **({'hostname': hostname} if hostname else {}),
                    **({'main': True} if item.get('main') is True else {})})
    return out


def dedupe(entries) -> list[dict]:
    """The first of each name (any case) and of each address (`same`) wins."""
    out = []
    for entry in entries:
        if not any(o['name'].casefold() == entry['name'].casefold() or same(o, entry) for o in out):
            out.append(entry)
    return out


def vm_role() -> bool:
    """AI_MANAGER_MACHINE_ROLE names a machine other than Main: it only downloads the shared list."""
    role = os.getenv('AI_MANAGER_MACHINE_ROLE', '').strip().lower()
    return bool(role) and role != 'main'


def write_shared(entries, path=None) -> bool:
    """Atomically write the shared file (name, url, optional hostname and Main's mark only; no duplicate name or
    address); False when nothing changed."""
    path = Path(path) if path else shared_path()
    entries = dedupe(entries)
    body = json.dumps({'machines': [{k: e[k] for k in ('name', 'url', 'hostname', 'main') if e.get(k)} for e in entries]},
                      indent=2) + '\n'
    try:
        if path.read_text() == body:
            return False
    except OSError:
        pass
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(body)
    os.replace(temporary, path)
    return True


def keys(entry) -> set:
    """(host, port) pairs naming this machine: its url's, and its tailscale hostname on the same port."""
    parts = urlsplit(entry['url'])
    try:
        port = parts.port or (443 if parts.scheme == 'https' else 80)
    except ValueError:
        port = 0
    found = {(host_of(entry['url']), port)}
    if entry.get('hostname'):
        found.add((entry['hostname'].lower().rstrip('.'), port))
    return found


def same(entry, other) -> bool:
    """Two entries are the same machine: the same url, or the same host/hostname on the same port."""
    return entry['url'].lower() == other['url'].lower() or bool(keys(entry) & keys(other))


def read_local(db) -> list[dict]:
    return db.setting(KEY, [])


def read(db, shared=None, main=True) -> list[dict]:
    """What this machine shows: shared entries (minus hidden, local overrides replacing them) then local entries.
    A machine that is not Main shows the shared list plus its old local rows (read-only, de-duplicated), never an empty list."""
    shared = read_shared() if shared is None else shared
    if not main:
        out = [{'id': shared_id(e['url']), **e, 'shared': True} for e in shared]
        return out + [m for m in read_local(db) if not any(same(e, m) for e in out)]
    local, hidden = read_local(db), db.setting(HIDDEN_KEY, [])
    out, used = [], []
    for entry in shared:
        if any(same(entry, h) for h in hidden):
            continue
        override = next((m for m in local if same(entry, m)), None)
        if override:  # the local entry replaces the shared one, in its place
            used.append(override)
            out.append({**override, **({'main': True} if entry.get('main') else {})})
        else:
            out.append({'id': shared_id(entry['url']), **entry, 'shared': True})
    return out + [m for m in local if m not in used]


def mark_self(machines, identity, request_host='', port=DEFAULT_PORT) -> list[dict]:
    """Flag the entry that is this machine: its url is the host (and port) the request came to, or a host in `identity`
    (lowercase tailscale names/addresses from `tailscale status --json` Self) on this server's port or a default web port."""
    here = {h.lower().rstrip('.') for h in (identity or ())}
    asked = None
    if request_host:
        parts = urlsplit('//' + request_host)
        try:
            asked = (parts.hostname or '', parts.port)
        except ValueError:
            pass

    def mine(m):
        parts = urlsplit(m['url'])
        host = host_of(m['url'])
        try:
            number = parts.port or (443 if parts.scheme == 'https' else 80)
        except ValueError:
            return False
        if asked and host == asked[0].lower() and number == (asked[1] or (443 if parts.scheme == 'https' else 80)):
            return True
        names = {host, (m.get('hostname') or '').lower()} - {''}
        return bool(names & here) and number in (port, 80, 443)
    return [{**m, 'self': True} if mine(m) else m for m in machines]


class ReadOnly(ValueError):
    """This process is not the machine marked as Main in the shared list."""


def is_shared_writer(identity, port=DEFAULT_PORT) -> bool:
    """A configured Main can bootstrap an unmarked list. An established Main must match local Tailscale identity."""
    shared = read_shared()
    marked = [i for i, entry in enumerate(shared) if entry.get('main')]
    return not marked or marked == [own_index(shared, identity, port)]


def save(db, items, shared=None) -> list[dict]:
    """Replace the visible list: entries equal to a shared one stay shared, changed ones become local overrides,
    shared entries missing from `items` become hidden."""
    shared = read_shared() if shared is None else shared
    cleaned = clean(items)
    local = [m for m in cleaned if not any(same(s, m) and s['name'] == m['name'] and s['url'].lower() == m['url'].lower() for s in shared)]
    hidden = [{'name': s['name'], 'url': s['url'], **({'hostname': s['hostname']} if s.get('hostname') else {})}
              for s in shared if not any(same(s, m) for m in cleaned)]
    db.set_setting(KEY, local)
    db.set_setting(HIDDEN_KEY, hidden)
    return read(db, shared)


STARTED = time.monotonic()
COMMIT_GRACE = 600  # seconds after process start before sync_main may commit (deploy compares HEAD with the running release)


def uncommitted(path) -> bool:
    try:
        out = subprocess.run(['git', '-C', str(Path(path).parent), 'status', '--porcelain', '--', str(path)],
                             capture_output=True, text=True, timeout=30)
        return out.returncode == 0 and bool(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


IDENTITY = ['-c', 'user.name=Linko Bot Boss', '-c', 'user.email=bot-boss@linko.invalid']


def own_index(shared, identity, port=DEFAULT_PORT) -> int | None:
    """Where this machine's own entry is, by its tailscale identity; None when it is not listed or not known."""
    local = mark_self(shared, identity, port=port)
    marked = next((i for i, row in enumerate(local) if row.get('main') and row.get('self')), None)
    if marked is not None:
        return marked
    mine = self_entry(identity, port)
    if not mine:
        return None
    at = next((i for i, s in enumerate(shared) if same(s, mine)), None)
    if at is None:  # listed under its bare tailnet name or a web port
        at = next((i for i, s in enumerate(local) if s.get('self')), None)
    return at


def claim_main(shared, identity, port=DEFAULT_PORT) -> bool:
    """Main: put the mark on its own entry and on no other. While its own entry is unknown the marks stay as they are.
    True when that changed `shared`."""
    at = own_index(shared, identity, port)
    if at is None or [i for i, s in enumerate(shared) if s.get('main')] == [at]:
        return False
    shared[:] = [{**{k: v for k, v in s.items() if k != 'main'}, **({'main': True} if i == at else {})}
                 for i, s in enumerate(shared)]
    return True


def save_main(db, items, path=None, identity=(), port=DEFAULT_PORT) -> list[dict]:
    """Main: the hand-edited list becomes the shared file (tailnet entries: name, url, hostname only); anything else
    (a non-tailnet URL) stays a local row on Main. Main's mark comes from the old list and `identity`, never from
    `items`. Returns what Main now shows."""
    path = Path(path) if path else shared_path()
    cleaned = clean(items)
    old = read_shared(path)
    shared, local = [], []
    for m in cleaned:
        if tailnet_host(host_of(m['url'])):
            known = next((o for o in old if same(o, m)), None)
            shared.append({'name': m['name'], 'url': m['url'],
                           **({'hostname': known['hostname']} if known and known.get('hostname') and known['url'].lower() == m['url'].lower() else {}),
                           **({'main': True} if known and known.get('main') else {})})
        else:
            local.append(m)
    claim_main(shared, identity, port)
    if write_shared(shared, path):
        commit_shared(path)
    db.set_setting(KEY, local)
    db.set_setting(HIDDEN_KEY, [])
    return read(db, read_shared(path))


def self_entry(identity, port=DEFAULT_PORT, name='Main') -> dict | None:
    """Main's own shared entry from its tailscale identity (names/addresses): the tailnet IPv4 as served, plus the .ts.net name."""
    addresses = []
    for host in sorted(identity or ()):
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network('100.64.0.0/10'):
                addresses.append(host)
        except ValueError:
            pass
    if not addresses:
        return None
    names = sorted(h for h in identity if h.endswith('.ts.net'))
    return {'name': name, 'url': f'http://{addresses[0]}:{port}', **({'hostname': names[0]} if names else {})}


def sync_main(db, identity, port=DEFAULT_PORT, path=None) -> bool:
    """Main: move its old local tailnet entries into the shared file and make sure Main itself is listed, first and
    marked (under whatever name the list gives it); commit like a hand edit. Idempotent; True when the file
    changed. Does nothing on a VM."""
    if vm_role():
        return False
    path = Path(path) if path else shared_path()
    shared = read_shared(path)
    local = read_local(db)
    moved = [m for m in local if tailnet_host(host_of(m['url']))]
    for m in moved:
        if not any(same(s, m) for s in shared):
            shared.append({'name': m['name'], 'url': m['url']})
    mine = self_entry(identity, port)
    if mine:
        at = own_index(shared, identity, port)
        shared.insert(0, mine if at is None else shared.pop(at))
        claim_main(shared, identity, port)
    changed = write_shared(shared[:MAX_MACHINES], path)
    if time.monotonic() - STARTED >= COMMIT_GRACE and (changed or uncommitted(path)):
        commit_shared(path)  # never right after startup: a new HEAD there makes the deploy health check fail
    stored = read_shared(path)
    moved = [m for m in moved if any(same(s, m) for s in stored)]  # a name already taken stays a local row
    if moved:
        db.set_setting(KEY, [m for m in local if m not in moved])
    return changed


def commit_shared(path=None) -> bool:
    """Commit only the shared file in its git checkout with the bot identity (Main pushes it with the normal backup).
    False, never raising, on a VM, when it is not in a checkout or when git refuses."""
    if vm_role():
        return False
    path = Path(path) if path else shared_path()
    try:
        top = subprocess.run(['git', '-C', str(path.parent), 'rev-parse', '--show-toplevel'], capture_output=True,
                             text=True, timeout=30)
        if top.returncode or Path(top.stdout.strip()).resolve() not in (path.resolve().parent, *path.resolve().parents):
            return False
        root = top.stdout.strip()
        subprocess.run(['git', '-C', root, 'add', '--', str(path)], capture_output=True, timeout=30, check=True)
        done = subprocess.run(['git', '-C', root, *IDENTITY, 'commit', '--quiet', '--only', '-m',
                               'Update the shared machine list', '--', str(path)], capture_output=True, text=True, timeout=60)
        if done.returncode:
            log.info('shared machine list not committed: %.200s', (done.stdout + done.stderr).strip())
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError) as error:
        log.warning('shared machine list commit failed: %s', error)
        return False
