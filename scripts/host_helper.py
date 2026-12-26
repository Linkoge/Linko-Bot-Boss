#!/usr/bin/env python3
"""Root host helper: a short, fixed list of host checks and repairs the app can ask for. Standard library only.

The owner installs it ONCE as root; from then on nobody pastes shell commands:

  sudo python3 /home/coding/projects/Linko-Bot-Manager/scripts/host_helper.py install

  install    (root) copy this file and a snapshot of scripts/instance_adapter.py (with the modules it imports) into
             INSTALL_DIR (root:root, directories 0755, files 0644), write CONFIG and the system unit UNIT, start it and
             print the installed sha256. Re-run after updating this script: merged repo changes never reach the
             installed copy until then (the app shows "helper outdated" while the repo copy differs).
  uninstall  (root) stop and remove the unit, INSTALL_DIR and CONFIG.
  serve      (root, the unit's ExecStart) answer requests on SOCKET.

Protocol: one JSON line {"action": NAME, "args": {...}} per connection, one JSON line back. The socket file belongs to
the app user with mode 0600 and every connection's peer uid (SO_PEERCRED) must be that user. NAME comes from CATALOG,
every argument must match its fixed rule (an enum or a short name pattern); nothing else is accepted: no shell, no
free-form commands, no paths. Every binary is called by absolute path with a fixed argv.

Checks only read. Actions are fixed, reversible repairs of the host; the app runs one only when the owner's own message asked
for it (ai_manager/host_helper.py). Each action re-checks its preconditions here and refuses anything outside its narrow case,
so even a request that skipped the app cannot do more than that case. Nothing here deletes data, changes network,
firewall or Tailscale exposure, or reads or writes secrets.
"""
import argparse
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

VERSION = '2026.12.26.1'  # the installed copy runs outside the repository: bump on every change
REPO = Path(__file__).resolve().parents[1]
INSTALL_DIR = Path('/usr/local/lib/linko-host-helper')
CONFIG = Path('/etc/linko/host-helper.json')
UNIT = Path('/etc/systemd/system/linko-host-helper.service')
UNIT_NAME = 'linko-host-helper.service'
SOCKET = Path('/run/linko-host-helper/helper.sock')
MANIFEST = 'manifest.json'
UMOUNT, GIT, SYSTEMCTL, CHOWN, PYTHON = '/usr/bin/umount', '/usr/bin/git', '/usr/bin/systemctl', '/usr/bin/chown', '/usr/bin/python3'
SYSTEM_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
HELPER = 'scripts/host_helper.py'
# apply_instance_adapter runs this root-owned snapshot, captured at install time, never the repo's live files.
SNAPSHOT = ('scripts/instance_adapter.py', 'ai_manager/__init__.py', 'ai_manager/code_view.py', 'ai_manager/fsmode.py',
            'deploy/instance-adapter.py')
MAX_REQUEST = 4096
NAME = re.compile(r'[a-z][a-z0-9-]{0,30}')
INSTANCE_UNIT = re.compile(r'linko-bot-manager@([a-z][a-z0-9-]{0,30})\.service')
PROJECT_ID = re.compile(r'[0-9a-f]{32}')
SAFE_PATH = re.compile(r'/[A-Za-z0-9/._+-]*')
STUB = re.compile(r'/var/lib/linko-([a-z][a-z0-9-]{0,30})/[A-Za-z0-9/._+-]+')
WALK_LIMIT = 200000
ADAPTER_SECONDS, COMMAND_SECONDS = 1200, 60


class Refused(Exception):
    """A request outside the allowlist, or a precondition that does not hold: nothing was changed."""


# The allowlist. kind 'check' only reads; kind 'action' repairs and needs the owner's own request in the app. Argument rules are
# ('enum', values) or ('pattern', compiled regex matched in full); a request must carry exactly these arguments.
CATALOG = {
    'mounts': {'kind': 'check', 'args': {}, 'text': 'List what is mounted on the Bot Boss checkout'},
    'checkout_perms': {'kind': 'check', 'args': {}, 'text': "Show owner and permissions of the checkout's .git and .data"},
    'project_git': {'kind': 'check', 'args': {'project_id': ('pattern', PROJECT_ID)},
                    'text': 'Show git status and the last commit of a registered project'},
    'units': {'kind': 'check', 'args': {}, 'text': 'Show the systemd status of the Linko instance services'},
    'disk': {'kind': 'check', 'args': {}, 'text': 'Show free disk space'},
    'version': {'kind': 'check', 'args': {}, 'text': 'Show the installed helper version'},
    'remove_leaked_overlay': {'kind': 'action', 'args': {'target': ('enum', ('.git', '.data'))},
                              'text': "Unmount a leftover instance overlay that hides Bot Boss's real {target} folder"},
    'restore_git_owner': {'kind': 'action', 'args': {},
                          'text': "Give every file in Bot Boss's .git folder back to the checkout's owner"},
    'restart_service': {'kind': 'action', 'args': {'unit': ('pattern', INSTANCE_UNIT)},
                        'text': 'Restart the Bot Boss instance service {unit}'},
    'apply_instance_adapter': {'kind': 'action', 'args': {'name': ('pattern', NAME)},
                               'text': "Re-apply the host setup (code view, mounts, permissions) of the instance '{name}'"},
}
CHECKS = tuple(k for k, v in CATALOG.items() if v['kind'] == 'check')
ACTIONS = tuple(k for k, v in CATALOG.items() if v['kind'] == 'action')


def validate(request):
    """(action, args) of a well-formed request, else Refused. Exactly {action, args}; args exactly the action's."""
    if not isinstance(request, dict) or set(request) != {'action', 'args'}:
        raise Refused('a request is exactly {"action": ..., "args": {...}}')
    action, args = request['action'], request['args']
    if not isinstance(action, str) or action not in CATALOG:
        raise Refused(f'unknown action {str(action)[:40]!r}')
    spec = CATALOG[action]['args']
    if not isinstance(args, dict) or set(args) != set(spec):
        wanted = ', '.join(spec) or 'no arguments'
        raise Refused(f'{action} takes {wanted}')
    for key, (rule, allowed) in spec.items():
        value = args[key]
        if not isinstance(value, str) or len(value) > 64:
            raise Refused(f'{action}: {key} must be a short string')
        if (rule == 'enum' and value not in allowed) or (rule == 'pattern' and not allowed.fullmatch(value)):
            raise Refused(f'{action}: {key} {value[:40]!r} is not allowed')
    return action, dict(args)


def describe(action, args):
    """The plain-English line shown on the owner's card (validated arguments only)."""
    return CATALOG[action]['text'].format(**args)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# -- mountinfo ---------------------------------------------------------------------------------------------------------

def unescape(text):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), text)


def parse_mountinfo(text):
    """/proc/PID/mountinfo lines as dicts: id, parent, device, root (path inside the source fs), point, options,
    fstype, source. Malformed lines are skipped."""
    mounts = []
    for line in text.splitlines():
        fields = line.split()
        try:
            sep = fields.index('-', 6)
            mounts.append({'id': int(fields[0]), 'parent': int(fields[1]), 'device': fields[2],
                           'root': unescape(fields[3]), 'point': unescape(fields[4]), 'options': fields[5],
                           'fstype': fields[sep + 1], 'source': unescape(fields[sep + 2])})
        except (ValueError, IndexError):
            continue
    return mounts


def under(path, top):
    return path == top or path.startswith(top.rstrip('/') + '/')


def leak_refusal(mount, checkout, target):
    """None when `mount` (on <checkout>/<target>) is a leaked instance overlay we may unmount, else why not."""
    point = str(Path(checkout) / target)
    if mount['point'] != point:
        return f"{mount['point']} is not {point}"
    if mount['fstype'] == 'tmpfs':
        return None
    root = mount['root']
    if under(root, str(checkout)):
        return f'{point} is mounted from the checkout itself ({root}): that is the real {target}, refusing'
    if '/../' in root + '/' or '/./' in root + '/' or not STUB.fullmatch(root) or not root.endswith('/' + target):
        return (f"{point} is mounted from {root} ({mount['fstype']}), not an instance stub "
                f'/var/lib/linko-NAME/.../{target} or a tmpfs: refusing')
    return None


# -- the host ----------------------------------------------------------------------------------------------------------

def load_config(path=CONFIG):
    config = json.loads(Path(path).read_text())
    for key in ('user', 'uid', 'gid', 'home', 'checkout', 'data'):
        if key not in config:
            raise ValueError(f'{path}: missing {key}')
    return config


class Host:
    """Checks and actions. `root` prefixes the system paths (/etc, /usr/local, /proc/sys) and `run` replaces
    subprocess.run, so tests use fakes and never touch real mounts or systemd."""

    def __init__(self, config, root=Path('/'), run=subprocess.run, mountinfo=Path('/proc/self/mountinfo'),
                 install_dir=INSTALL_DIR):
        self.config, self.root, self.run, self.mountinfo, self.install_dir = config, Path(root), run, Path(mountinfo), Path(install_dir)
        self.checkout, self.uid, self.gid = Path(config['checkout']), int(config['uid']), int(config['gid'])
        self.lock = threading.Lock()

    def system(self, path):
        return self.root / str(path).lstrip('/')

    def command(self, argv, timeout=COMMAND_SECONDS, **kwargs):
        result = self.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          env={'PATH': SYSTEM_PATH, 'LANG': 'C.UTF-8'}, **kwargs)
        return {'returncode': result.returncode, 'stdout': (result.stdout or '')[-4000:],
                'stderr': (result.stderr or '')[-2000:]}

    def dispatch(self, request):
        try:
            action, args = validate(request)
            if CATALOG[action]['kind'] == 'action':
                if not self.lock.acquire(timeout=1):
                    raise Refused('another action is running; try again when it has finished')
                try:
                    return {'ok': True, 'action': action, 'result': getattr(self, action)(**args)}
                finally:
                    self.lock.release()
            return {'ok': True, 'action': action, 'result': getattr(self, action)(**args)}
        except Refused as error:
            return {'ok': False, 'refused': True, 'error': str(error)[:1000]}
        except Exception as error:  # reported to the app, never a traceback with paths of other files
            return {'ok': False, 'error': f'{type(error).__name__}: {error}'[:1000]}

    def sane_checkout(self):
        checkout = str(self.checkout)
        if not SAFE_PATH.fullmatch(checkout) or os.path.realpath(checkout) != checkout:
            raise Refused(f'{checkout} is no longer a plain directory path (a symlink?): refusing')
        if os.lstat(checkout).st_uid != self.uid:
            raise Refused(f'{checkout} is no longer owned by {self.config["user"]}: refusing')

    def mounts(self):
        info = parse_mountinfo(self.mountinfo.read_text())
        found = [m for m in info if under(m['point'], str(self.checkout))]
        for m in found:
            target = m['point'][len(str(self.checkout)) + 1:]
            if target in ('.git', '.data'):
                m['leaked_overlay'] = leak_refusal(m, self.checkout, target) is None
        return {'checkout': str(self.checkout), 'mounts': found}

    def checkout_perms(self):
        points = {m['point'] for m in parse_mountinfo(self.mountinfo.read_text())}
        report = {}
        for name in ('.git', '.data'):
            path = self.checkout / name
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                report[name] = {'exists': False}
                continue
            entry = {'exists': True, 'type': 'dir' if stat.S_ISDIR(st.st_mode) else 'link' if stat.S_ISLNK(st.st_mode) else 'file',
                     'owner': owner_name(st.st_uid), 'group': group_name(st.st_gid), 'mode': oct(stat.S_IMODE(st.st_mode)),
                     'mountpoint': str(path) in points}
            if name == '.git' and entry['type'] == 'dir':
                entry['not_owned_by_owner'] = len(self.foreign(path, limit=1000))
            report[name] = entry
        return {'checkout': str(self.checkout), 'owner': self.config['user'], **report}

    def foreign(self, top, limit=WALK_LIMIT):
        """Entries under `top` (not following symlinks, not crossing filesystems) not owned by the app user."""
        found, seen, device = [], 0, os.lstat(top).st_dev
        for directory, dirs, files in os.walk(top):
            for name in dirs + files:
                seen += 1
                if seen > WALK_LIMIT:
                    raise Refused(f'{top} has more than {WALK_LIMIT} entries: refusing')
                st = os.lstat(os.path.join(directory, name))
                if st.st_dev != device:
                    raise Refused(f'{top} contains another filesystem ({os.path.join(directory, name)}): refusing')
                if st.st_uid != self.uid or st.st_gid != self.gid:
                    found.append((os.path.join(directory, name), st))
                    if len(found) >= limit:
                        return found
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]
        return found

    def project_git(self, project_id):
        """git status/log of a registered project, run as the app user (never root) by this helper's own copy."""
        argv = [PYTHON, '-I', str(self.install_dir / 'host_helper.py'), 'project-git', project_id]
        result = self.command(argv, user=self.uid, group=self.gid, extra_groups=[], cwd='/')
        try:
            return json.loads(result['stdout'])
        except ValueError:
            raise Refused(f"project check failed: {(result['stderr'] or result['stdout'])[-300:]}") from None

    def instances(self):
        """Names of the existing linko-bot-manager@NAME instance units (a unit file or drop-in in /etc/systemd/system)."""
        names = set()
        units = self.system('/etc/systemd/system')
        for entry in units.iterdir() if units.is_dir() else ():
            base = entry.name[:-2] if entry.name.endswith('.d') else entry.name
            if (match := INSTANCE_UNIT.fullmatch(base)) and not entry.is_symlink():
                names.add(match.group(1))
        return sorted(names)

    def units(self):
        report = {}
        for name in self.instances():
            unit = f'linko-bot-manager@{name}.service'
            out = self.command([SYSTEMCTL, 'show', '--no-pager', '-p', 'ActiveState', '-p', 'SubState', '-p', 'NRestarts',
                                '-p', 'ActiveEnterTimestamp', '--', unit])
            report[unit] = dict(line.split('=', 1) for line in out['stdout'].splitlines() if '=' in line)
        return {'units': report}

    def disk(self):
        report = {}
        for label, path in (('root', '/'), ('checkout', str(self.checkout)), ('data', self.config['data'])):
            try:
                usage = shutil.disk_usage(path)
                report[label] = {'path': path, 'free': usage.free, 'total': usage.total}
            except OSError as error:
                report[label] = {'path': path, 'error': error.strerror}
        return report

    def version(self):
        manifest = self.install_dir / MANIFEST
        return json.loads(manifest.read_text()) if manifest.is_file() else {}

    # -- actions --------------------------------------------------------------------------------------------------------

    def remove_leaked_overlay(self, target):
        self.sane_checkout()
        point, removed = str(self.checkout / target), []
        for _ in range(4):  # stacked leaks are unmounted one by one, each re-checked
            stack = [m for m in parse_mountinfo(self.mountinfo.read_text()) if m['point'] == point]
            if not stack:
                break
            top = stack[-1]
            if reason := leak_refusal(top, self.checkout, target):
                raise Refused(reason + (f' (already unmounted: {removed})' if removed else ''))
            result = self.command([UMOUNT, point])
            if result['returncode']:
                raise Refused(f"umount {point} failed: {result['stderr'].strip()[:300]}")
            removed.append({'root': top['root'], 'fstype': top['fstype']})
        else:
            raise Refused(f'{point} is still mounted after 4 unmounts: refusing to continue')
        if not removed:
            raise Refused(f'nothing is mounted on {point}: nothing to do')
        return {'unmounted': point, 'removed': removed}

    def restore_git_owner(self):
        self.sane_checkout()
        git = str(self.checkout / '.git')
        st = os.lstat(git)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise Refused(f'{git} is not a directory: refusing')
        if any(under(m['point'], git) for m in parse_mountinfo(self.mountinfo.read_text())):
            raise Refused(f'{git} (or something inside it) is a mount point: remove the overlay first')
        if not os.path.isfile(os.path.join(git, 'HEAD')):
            raise Refused(f'{git} is not a git directory: refusing')
        if self.system('/proc/sys/fs/protected_hardlinks').read_text().strip() != '1':
            raise Refused('fs.protected_hardlinks is off on this machine: refusing a recursive chown')
        foreign = self.foreign(git)
        for path, entry in foreign:
            if not stat.S_ISDIR(entry.st_mode) and entry.st_nlink > 1:
                raise Refused(f'{path} is a hard link to a file outside .git: refusing')
        if not foreign:
            return {'path': git, 'changed': 0, 'note': 'every file already belongs to the owner'}
        result = self.command([CHOWN, '-R', '-P', '--preserve-root', '--', f'{self.uid}:{self.gid}', git], timeout=600)
        if result['returncode']:
            raise Refused(f"chown failed: {result['stderr'].strip()[:300]}")
        return {'path': git, 'changed': len(foreign), 'owner': self.config['user']}

    def restart_service(self, unit):
        name = INSTANCE_UNIT.fullmatch(unit).group(1)
        if name not in self.instances():
            raise Refused(f'{unit} is not an installed Linko instance unit: refusing')
        result = self.command([SYSTEMCTL, 'restart', '--no-block', '--', unit])
        if result['returncode']:
            raise Refused(f"systemctl restart failed: {result['stderr'].strip()[:300]}")
        return {'restarting': unit}

    def apply_instance_adapter(self, name):
        if name not in self.instances():
            raise Refused(f"'{name}' is not an existing linko-bot-manager@{name} instance: refusing")
        self.sane_checkout()
        script = self.install_dir / 'snapshot' / 'scripts' / 'instance_adapter.py'
        if not script.is_file():
            raise Refused('the instance adapter snapshot is missing: reinstall the helper')
        result = self.command([PYTHON, '-I', str(script), 'apply', name, '--checkout', str(self.checkout)],
                              timeout=ADAPTER_SECONDS, cwd=str(self.install_dir / 'snapshot'))
        return {'instance': name, 'ok': result['returncode'] == 0, **result}


def owner_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def group_name(gid):
    import grp
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def project_git_report(db_path, project_id, run=subprocess.run):
    """(as the app user) the project's path from the app's own registry, then read-only git status and last commit."""
    import sqlite3
    if not PROJECT_ID.fullmatch(project_id):
        raise Refused('bad project id')
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        row = conn.execute('SELECT path,name FROM projects WHERE id=? AND status!=?', (project_id, 'removed')).fetchone()
    finally:
        conn.close()
    if not row:
        raise Refused('not a registered project')
    path = os.path.realpath(row[0])
    if not os.path.isdir(path):
        raise Refused(f'{path} does not exist')
    base = [GIT, '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C', path]
    status = run([*base, 'status', '--short'], capture_output=True, text=True, timeout=COMMAND_SECONDS, stdin=subprocess.DEVNULL)
    log = run([*base, 'log', '-1', '--format=%h %ad %s', '--date=iso'], capture_output=True, text=True,
              timeout=COMMAND_SECONDS, stdin=subprocess.DEVNULL)
    return {'project': row[1], 'path': path, 'status': status.stdout[-4000:] if not status.returncode else '',
            'status_error': status.stderr[-500:] if status.returncode else '',
            'last_commit': log.stdout.strip() if not log.returncode else '', 'log_error': log.stderr[-500:] if log.returncode else ''}


# -- the socket server -------------------------------------------------------------------------------------------------

def peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    return struct.unpack('3i', creds)[1]


class Server:
    def __init__(self, host, path, uid, peer=peer_uid, log=None):
        self.host, self.path, self.uid, self.peer = host, Path(path), int(uid), peer
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self.sock, self.closed = None, False

    def bind(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() or self.path.is_symlink():
            self.path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)  # never wider than 0600, not even between bind and chmod
        try:
            self.sock.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        if os.geteuid() == 0:
            os.chown(self.path, self.uid, -1)
        self.sock.listen(8)
        return self

    def serve_forever(self):
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                if self.closed:  # close() from another thread ends the loop quietly
                    return
                raise
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def handle(self, conn):
        with conn:
            conn.settimeout(10)
            request = None
            try:
                uid = self.peer(conn)
                # The (bounded) request is read before any reply, even a refusal: replying and closing while the
                # client is still sending would fail its send (EPIPE) instead of giving it the refusal.
                data = b''
                while b'\n' not in data and len(data) <= MAX_REQUEST:
                    chunk = conn.recv(MAX_REQUEST + 1)
                    if not chunk:
                        break
                    data += chunk
                if uid != self.uid:  # never parsed, never dispatched
                    self.log(f'host-helper: refused connection from uid {uid}')
                    conn.sendall(b'{"ok": false, "refused": true, "error": "not the app user"}\n')
                    return
                if len(data) > MAX_REQUEST:
                    reply = {'ok': False, 'refused': True, 'error': 'request too large'}
                else:
                    try:
                        request = json.loads(data.decode())
                    except (ValueError, UnicodeDecodeError):
                        request = None
                    reply = self.host.dispatch(request) if request is not None else {
                        'ok': False, 'refused': True, 'error': 'not JSON'}
                action = request.get('action') if isinstance(request, dict) else None
                self.log(f'host-helper: {str(action)[:40]} ok={reply.get("ok")} {reply.get("error", "")[:200]}')
                conn.settimeout(ADAPTER_SECONDS)
                conn.sendall((json.dumps(reply) + '\n').encode())
            except OSError as error:
                self.log(f'host-helper: connection error {error}')


# -- install -----------------------------------------------------------------------------------------------------------

UNIT_TEXT = """[Unit]
Description=Linko Bot Boss root host helper (fixed checks and repairs)
After=local-fs.target

[Service]
Type=simple
ExecStart={python} -I {install}/host_helper.py serve
RuntimeDirectory=linko-host-helper
RuntimeDirectoryMode=0755
UMask=0077
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def write_root_file(path, data, mode=0o644):
    """Atomically write a root-owned file whose parents are real directories (no symlink in the path)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if os.path.realpath(path.parent) != str(path.parent):
        raise SystemExit(f'{path.parent} is not a plain directory path: refusing')
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.host-helper-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.chmod(name, mode)
        if os.geteuid() == 0:
            os.chown(name, 0, 0)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def install(args, run=subprocess.run, output=print):
    prefix = Path(args.root)
    if os.geteuid() != 0 and str(prefix) == '/':
        raise SystemExit(f'install needs root: sudo python3 {REPO}/{HELPER} install')
    checkout = Path(args.checkout or REPO).resolve()
    if not SAFE_PATH.fullmatch(str(checkout)) or not (checkout / '.git').exists():
        raise SystemExit(f'{checkout} is not a plain path to the Bot Boss checkout')
    user = pwd.getpwnam(args.user) if args.user else pwd.getpwuid(os.lstat(checkout).st_uid)
    if user.pw_uid == 0:
        raise SystemExit('the checkout belongs to root; pass --user with the app user (e.g. codex)')
    if os.lstat(checkout).st_uid != user.pw_uid:
        raise SystemExit(f'{checkout} does not belong to {user.pw_name}')
    data = Path(args.data or Path(user.pw_dir) / '.local/share/linko-bot-manager')
    install_dir, config_path, unit_path = (prefix / str(p).lstrip('/') for p in (INSTALL_DIR, CONFIG, UNIT))
    files = {'host_helper.py': (REPO / HELPER).read_bytes()}
    files.update({f'snapshot/{rel}': (REPO / rel).read_bytes() for rel in SNAPSHOT})
    for rel, content in files.items():
        write_root_file(install_dir / rel, content)
    for directory in {install_dir, *((install_dir / rel).parent for rel in files)}:
        os.chmod(directory, 0o755)
        if os.geteuid() == 0:
            os.chown(directory, 0, 0)
    manifest = {'installed_at': time.time(), 'files': {
        HELPER: hashlib.sha256(files['host_helper.py']).hexdigest(),
        **{rel: hashlib.sha256(files[f'snapshot/{rel}']).hexdigest() for rel in SNAPSHOT}}}
    write_root_file(install_dir / MANIFEST, json.dumps(manifest, indent=2).encode())
    config = {'user': user.pw_name, 'uid': user.pw_uid, 'gid': user.pw_gid, 'home': user.pw_dir,
              'checkout': str(checkout), 'data': str(data), 'db': str(data / 'manager.sqlite3')}
    write_root_file(config_path, json.dumps(config, indent=2).encode())
    write_root_file(unit_path, UNIT_TEXT.format(python=PYTHON, install=INSTALL_DIR).encode())
    if str(prefix) == '/':
        for argv in ([SYSTEMCTL, 'daemon-reload'], [SYSTEMCTL, 'enable', UNIT_NAME], [SYSTEMCTL, 'restart', UNIT_NAME]):
            run(argv, check=True, timeout=COMMAND_SECONDS)
    output(f'installed {install_dir}/host_helper.py sha256 {manifest["files"][HELPER]}')
    output(f'app user {user.pw_name}, checkout {checkout}, socket {SOCKET}')
    return manifest


def uninstall(args, run=subprocess.run, output=print):
    if os.geteuid() != 0:
        raise SystemExit(f'uninstall needs root: sudo python3 {REPO}/{HELPER} uninstall')
    run([SYSTEMCTL, 'disable', '--now', UNIT_NAME], timeout=COMMAND_SECONDS)
    for path in (UNIT, CONFIG):
        if path.exists():
            path.unlink()
    if INSTALL_DIR.is_dir():
        shutil.rmtree(INSTALL_DIR)
    run([SYSTEMCTL, 'daemon-reload'], timeout=COMMAND_SECONDS)
    output('host helper removed')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('command', choices=['install', 'uninstall', 'serve', 'project-git'])
    parser.add_argument('project_id', nargs='?')
    parser.add_argument('--checkout', help=f'the Bot Boss checkout (default {REPO})')
    parser.add_argument('--user', help="the app user (default: the checkout's owner)")
    parser.add_argument('--data', help="the app's data directory (default ~USER/.local/share/linko-bot-manager)")
    parser.add_argument('--root', default='/', help=argparse.SUPPRESS)  # tests: install under a temporary prefix
    args = parser.parse_args(argv)
    if args.command == 'install':
        install(args)
    elif args.command == 'uninstall':
        uninstall(args)
    elif args.command == 'serve':
        if os.geteuid() != 0:
            raise SystemExit('serve runs as root from linko-host-helper.service')
        config = load_config()
        Server(Host(config), SOCKET, config['uid']).bind().serve_forever()
    else:
        if os.geteuid() == 0:
            raise SystemExit('project-git never runs as root')
        try:
            print(json.dumps(project_git_report(load_config()['db'], args.project_id or '')))
        except Refused as error:
            print(json.dumps({'error': str(error)}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
