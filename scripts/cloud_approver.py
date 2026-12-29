#!/usr/bin/env python3
"""Root cloud approver: the only user of the owner's Tailscale and Cloudflare keys for changes asked for in the chat.

The app (and so its AI) can only ask over a unix socket. This service works out each change itself from the live state and runs
it once. A change to who can get in, or one that cannot be restored, is only described at first, with a `state` that stands for
the request and the live state; the app asks the owner in the chat and sends the same request again with that `state`, and it
runs only if nothing has changed. Which changes those are is decided here (Draft.asks in cloud_operations.py), never by the
app; every other change on the list runs when it is asked for. Nothing waits here. This service cannot tell the app from other
code of the same user, so the app never runs such code as its own user (README "Root cloud approver": protocol, operations,
limits). Standard library only, and for joining VMs the system's python3-libvirt.

  sudo python3 scripts/cloud_approver.py install --origin https://HOSTNAME.TAILNET.ts.net:8787     from the checkout
  sudo linko-cloud-approver status | vms | uninstall [--purge]

  install    copy the program into /usr/local/lib/linko-cloud-approver (root-owned; replaced files are backed up), install the
             key tool (scripts/linko_cloud.py) in /usr/local/lib/linko-cloud, write the units and start them. Safe to repeat.
             Needed once: from then on a deploy that changes one of these files updates the installed copy itself.
  serve      (the service's unit) answer requests.
  session    (the session unit, as the app user, one per connection of the service) reach that user's own VMs, which root cannot.
  update     (the updater's unit, one per connection of scripts/deploy.py) install the same fixed list of files from the
             commit the checkout is at, or put the version before that back.

The keys stay where the key tool keeps them (/root/linko-cloud-keys); they are never copied, logged, printed or passed on.
"""
import argparse
import ast
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import importlib.util
import json
import os
import pwd
import re
import resource
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

VERSION = '2026.12.29.1'  # the installed copy runs outside the repository: bump on every change
HERE = Path(__file__).resolve().parent
UNIT_NAME = 'linko-cloud-approver.service'
UPDATE_NAME, SESSION_NAME = 'linko-cloud-update', 'linko-cloud-session'  # .socket and @.service
DAILY_NAME = 'linko-daily-check'  # .timer and .service
PYTHON, SYSTEMCTL = '/usr/bin/python3', '/usr/bin/systemctl'
COMMAND = 'sudo linko-cloud-approver'
SOURCES = {'cloud_vm.py': 'scripts/cloud_vm.py', 'cloud_approver.py': 'scripts/cloud_approver.py', 'cloud_operations.py': 'scripts/cloud_operations.py',
           'daily_check.py': 'scripts/daily_check.py', 'risk.py': 'ai_manager/risk.py', 'dns_rules.py': 'ai_manager/dns_rules.py'}
TOOL = {'linko_cloud.py': ('scripts/linko_cloud.py', 0o755), 'test_linko_cloud.py': ('tests/test_linko_cloud.py', 0o644)}
MAX_KEPT, MAX_CONNECTIONS = 100, 8
MAX_REQUEST, MAX_CALL_REQUEST, MAX_SHOWN, MAX_LOG = 2_000_000, 12_000_000, 150_000, 1_000_000
READ_SECONDS, SEND_SECONDS = 30, 30
FINISH_SECONDS = 580  # a stop waits this long for a change that is running: longer than any change takes
UPDATE_SECONDS, RESTORE_SECONDS = 1200, 3600  # one update altogether; how long afterwards it can be taken back
CHANGE_ID = re.compile('[0-9a-f]{32}')
TURN_SECONDS = 10  # how long a request waits for the change before it
PROTOCOL = 6
VMS_SECONDS = 60  # how old the list of VMs in `status` may be; a request about a VM always looks again


def _load(name):
    """A sibling module: beside this file when installed; the repository's own file in the checkout. Never sys.path."""
    for folder in (HERE, HERE.parent / 'linko-cloud', HERE.parent / 'ai_manager'):
        if (folder / f'{name}.py').is_file():
            spec = importlib.util.spec_from_file_location(f'linko_approver_{name}', folder / f'{name}.py')
            module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise SystemExit(f'{name}.py is missing beside {HERE}: install again')


if __name__ == '__main__':
    sys.dont_write_bytecode = True  # root must not leave files in the checkout
cloud, operations, risk, dns_rules = (_load(n) for n in ('linko_cloud', 'cloud_operations', 'risk', 'dns_rules'))
cloud_vm = _load('cloud_vm')
Refused, Unknown, plain = operations.Refused, operations.Unknown, operations.plain


class Paths:
    """Every place this program uses; `root` puts them under a temporary folder in tests."""

    def __init__(self, root='/'):
        def at(path):
            return Path(root) / path.lstrip('/')
        self.real = str(root) == '/'
        self.lib, self.tool = at('/usr/local/lib/linko-cloud-approver'), at('/usr/local/lib/linko-cloud')
        self.manifest = self.lib / 'manifest.json'
        self.config_dir = at('/etc/linko/cloud-approver')  # read-only for the service: only root commands write here
        self.config = self.config_dir / 'config.json'
        self.state = at('/var/lib/linko-cloud-approver')
        self.plans = self.state / 'plans'
        self.log = at('/var/log/linko-cloud-approver/audit.log')
        self.unit = at(f'/etc/systemd/system/{UNIT_NAME}')
        self.socket = at('/run/linko-cloud-approver/approver.sock')
        self.update_socket = at('/run/linko-cloud-update/update.sock')  # its own folder: the other one goes when the service stops
        self.session_socket = at('/run/linko-cloud-session/session.sock')
        self.update_units, self.session_units = (tuple(at(f'/etc/systemd/system/{name}{kind}') for kind in ('.socket', '@.service'))
                                                 for name in (UPDATE_NAME, SESSION_NAME))
        self.daily_units = tuple(at(f'/etc/systemd/system/{DAILY_NAME}{kind}') for kind in ('.timer', '.service'))
        self.command = at('/usr/local/sbin/linko-cloud-approver')
        self.wrappers = {at('/usr/local/bin/cloud-keys'): ('', 0o755), at('/usr/local/sbin/linko-cloudflare'): ('api cloudflare ', 0o750),
                         at('/usr/local/sbin/linko-tailscale'): ('api tailscale ', 0o750)}
        self.backup = at('/root/linko-cloud-approver-backup')
        self.last_update = self.backup / 'update.json'
        self.store = at('/root/linko-cloud-keys')
        # What versions with passkeys left behind; install removes it after the backup.
        self.old = (self.config_dir / 'passkeys.json',
                    *(self.state / n for n in ('require-passkey.json', 'counters.json', 'enrol.json', 'enrol-candidate.json')))


# -- files -------------------------------------------------------------------------------------------------------------

def sync_folder(folder):
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_file(path, data, mode=0o600):
    """Atomic and durable: after this returns, the content survives a crash."""
    path = Path(path)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix='.new-')
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data if isinstance(data, bytes) else data.encode())
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    sync_folder(path.parent)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return default


def write_log(path, event, facts):
    """One durable line. Raises OSError."""
    line = json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'event': event, **facts}) + '\n'
    if path.exists() and path.stat().st_size + len(line) > MAX_LOG:
        os.replace(path, path.with_name('audit.log.1'))
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, 'a') as stream:
        stream.write(line)
        stream.flush()
        os.fsync(handle)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


# -- VMs ---------------------------------------------------------------------------------------------------------------

def bounded(work, seconds):
    """work() in a helper thread, given up after `seconds` (libvirt has calls without a time limit)."""
    box = []

    def run():
        try:
            box.append((True, work()))
        except Exception as error:
            box.append((False, error))
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if not box:
        raise TimeoutError
    if not box[0][0]:
        raise box[0][1]
    return box[0][1]


class Libvirt:
    """Main's own VMs at one libvirt address. Commands go to the QEMU guest agent inside this process, never through a command line."""

    def __init__(self, address='qemu:///system'):
        import libvirt
        import libvirt_qemu
        libvirt.registerErrorHandler(lambda *_: None, None)  # nothing of ours may reach the journal
        self.connection, self.qemu = libvirt.open(address), libvirt_qemu

    def all(self):
        return [{'name': d.name(), 'uuid': d.UUIDString(), 'running': bool(d.isActive())} for d in self.connection.listAllDomains()]

    def agent(self, target, command, seconds):
        domain = self.connection.lookupByUUIDString(target['uuid'])
        if domain.name() != target['domain']:
            raise LookupError
        return self.qemu.qemuAgentCommand(domain, json.dumps(command), seconds, 0)

    def close(self):
        self.connection.close()


class Session:
    """The app user's own VMs (qemu:///session). Only that user reaches them, so the session unit runs `session` as that user."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(30)
        self.sock.connect(str(path))
        self.stream = self.sock.makefile('rwb')

    def ask(self, do, *args):
        self.stream.write((json.dumps([do, *args]) + '\n').encode())
        self.stream.flush()
        reply = json.loads(self.stream.readline(MAX_REQUEST))
        if 'ok' not in reply:
            raise RuntimeError(reply.get('error'))
        return reply['ok']

    def all(self):
        return self.ask('all')

    def agent(self, target, command, seconds):
        return self.ask('agent', target, command, seconds)

    def close(self):
        self.stream.close()
        self.sock.close()


def session(connection=None, connect=lambda: Libvirt('qemu:///session')):
    """The other end of Session: the same two calls for the VMs of the user it runs as. It answers root only and keeps nothing."""
    harden()
    connection = connection or socket.socket(fileno=os.dup(0))
    with connection, connection.makefile('rwb') as stream:
        if peer_uid(connection) not in (0, os.getuid()):
            raise SystemExit('not root')
        link = None
        while line := stream.readline(MAX_REQUEST):
            try:
                do, *args = json.loads(line)
                link = link or connect()
                reply = {'ok': {'all': link.all, 'agent': link.agent}[do](*args)}
            except Exception as error:
                reply = {'error': type(error).__name__}
            stream.write((json.dumps(reply) + '\n').encode())
            stream.flush()


class Guests:
    """Every VM of Main, looked up when it is asked for, and the two fixed scripts run inside one. A key travels only as the input
    of the second one. `links`: the libvirt address the owner knows -> how to reach it."""
    PATH = 'PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin; export PATH; '
    PROBE = PATH + 'command -v tailscale >/dev/null 2>&1 || exit 40; exec timeout 10 tailscale status --json --peers=false 2>/dev/null'
    JOIN = PATH + 'exec timeout 90 tailscale up --auth-key=file:/dev/stdin --timeout=80s >/dev/null 2>&1'  # no file is written

    def __init__(self, links, wait=time.sleep):
        self.links, self.wait = links, wait

    def vms(self):
        """([{name, uuid, running, where}] of every VM now, {address that did not answer: why})."""
        found, problems = [], {}
        for where, connect in self.links.items():
            def look():
                link = connect()
                try:
                    return link.all()
                finally:
                    link.close()
            try:
                found += [{**vm, 'where': where} for vm in bounded(look, 15)]
            except Exception as error:
                problems[where] = type(error).__name__
        return sorted(found, key=lambda vm: (vm['name'], vm['where'])), problems

    def find(self, name):
        """The one VM with this name, pinned by its uuid."""
        vms, problems = self.vms()
        same = [vm for vm in vms if vm['name'] == name]
        if problems:  # the name could be there too
            raise Refused('libvirt', f'The VMs of {" and ".join(problems)} cannot be read ({", ".join(problems.values())}), so it is not certain which VM is meant. '
                                     'Next step: the host agent checks libvirt on Main with `sudo linko-cloud-approver vms`; then ask again. Nothing was changed.')
        if len(same) > 1:
            raise Refused('ambiguous_vm', f'Main has {len(same)} VMs named {operations.quote(name)}: in {" and ".join(vm["where"] for vm in same)}. Next step: rename one '
                                          'while it is off (virsh -c ADDRESS domrename OLD NEW), then ask again. Nothing was changed.')
        if not same:
            raise Refused('unknown_target', f'Main has no VM named {operations.quote(name)}. Its VMs now: {", ".join(operations.quote(vm["name"]) for vm in vms) or "none"}. '
                                            'Next step: ask again with one of these names. Nothing was changed.')
        return {'domain': name, 'uuid': same[0]['uuid'], 'where': same[0]['where']}

    def running(self, target):
        return any(vm['running'] for vm in self.vms()[0] if vm['uuid'] == target['uuid'])

    def run(self, target, script, data=None, seconds=20):
        """(exit code, output) of a fixed script in the VM. Raises anything when the VM does not answer."""
        link = self.links[target['where']]()
        try:
            def ask(execute, **arguments):
                return json.loads(link.agent(target, {'execute': execute, 'arguments': arguments}, 10))['return']
            given = {'input-data': base64.b64encode(data).decode()} if data is not None else {}
            pid = ask('guest-exec', path='/bin/sh', arg=['-c', script], **given, **{'capture-output': data is None})['pid']
            for _ in range(seconds * 2):
                state = ask('guest-exec-status', pid=pid)
                if state.get('exited'):
                    return state.get('exitcode'), base64.b64decode(state.get('out-data') or '')[:200_000]
                self.wait(0.5)
            raise TimeoutError
        finally:
            link.close()

    def state(self, target):
        """'joined', 'free', 'missing' (no Tailscale) or 'stopped' (its service does not answer)."""
        code, output = bounded(lambda: self.run(target, self.PROBE), 45)
        if code == 40:
            return 'missing'
        try:
            found = json.loads(output).get('BackendState') if code == 0 else None
        except (ValueError, AttributeError):
            found = None
        return {'NeedsLogin': 'free', 'NoState': 'free'}.get(found, 'joined') if isinstance(found, str) else 'stopped'

    def ready(self, target):
        name = operations.quote(target['domain'])
        try:
            state = self.state(target)
        except Exception:
            raise Refused('target_unreachable', (
                f'The VM {name} runs, but its QEMU guest agent does not answer. Next step, in the VM: sudo apt install qemu-guest-agent && sudo systemctl start '
                'qemu-guest-agent.' if self.running(target) else
                f'The VM {name} is switched off. Next step: start it with virsh -c {target["where"]} start {target["domain"]}.')
                + ' The host agent can do that; then ask again. No key was created.') from None
        if state != 'free':
            raise Refused(f'target_{state}', {
                'missing': f'Tailscale is not installed in the VM {name}. Next step: the host agent installs it there from https://tailscale.com/install.sh; then ask again.',
                'stopped': f'Tailscale does not run in the VM {name}. Next step, in the VM: sudo systemctl enable --now tailscaled; then ask again.',
                'joined': f'The VM {name} already belongs to a tailnet.'}[state] + ' No key was created.')

    def identity(self, target):
        code, output = bounded(lambda: self.run(target, self.PROBE), 45)
        status = json.loads(output)
        if code != 0 or status.get('BackendState') != 'Running':
            raise Unknown()
        return operations.DEVICE(status['Self']['ID'])

    def join(self, target, key):
        """True when the VM is in the tailnet afterwards."""
        try:
            code, _ = bounded(lambda: self.run(target, self.JOIN, key.encode(), 100), 130)
            for _ in range(5):
                if code == 0 and self.state(target) == 'joined':
                    return True
                self.wait(2)
        except Exception:
            return False
        return False


# -- the service -------------------------------------------------------------------------------------------------------

ACTIONS = {  # action -> (needed, optional) arguments
    'status': ((), ()), 'operations': ((), ()), 'call': (('service', 'method', 'path'), ('body', 'body_base64', 'content_type')),
    'change': (('operation', 'args'), ('state',)), 'undo': (('change_id',), ('state',)), 'connect': (('vm',), ('tag', 'ports', 'state')),
    'list': ((), ()), 'vms': ((), ())}
# Reads that hand out secrets as their normal answer, on top of the ones the key tool refuses.
SECRET_READS = re.compile(r'/(?:storage/kv/namespaces/[^/]+/(?:values|bulk)|stream/(?:live_inputs|keys)|images/v1/keys|logpush|secrets_store)(?:/|$)')
SECRET_FIELD = re.compile(r'(?i)(secret|passw|passphrase|private_?key|api_?key|credential|psk|stream_?key|destination_conf)')


def hide(value, variables=False):
    """Masks more than the key tool does: variables of Workers and Pages, and a few other fields with secrets."""
    if isinstance(value, dict):
        inside = variables or value.get('type') in ('plain_text', 'secret_text', 'json')
        return {k: '***' if isinstance(v, str) and v and (SECRET_FIELD.search(k) and k != 'type' or inside and k in ('text', 'value', 'json'))
                else hide(v, k == 'env_vars' or variables) for k, v in value.items()}
    return [hide(v, variables) for v in value] if isinstance(value, list) else value


def rights(value):
    """The capabilities of a key without the fields that say no, which Tailscale may leave out or add."""
    return {k: found for k, v in value.items() if (found := rights(v))} if isinstance(value, dict) else value


class Approver:
    def __init__(self, paths, guests=None, now=time.time, clock=time.monotonic, sleep=time.sleep):
        self.paths, self.now, self.clock, self.sleep = paths, now, clock, sleep
        self.guests = guests or Guests({'qemu:///system': Libvirt, 'qemu:///session': lambda: Session(paths.session_socket)})
        self.seen = None  # (when, the VMs) for `status`
        self.config = read_json(paths.config)
        if not self.config:
            raise SystemExit(f'{paths.config} is missing or damaged: install again')
        cloud.STORE = str(paths.store)
        cloud.record_call = lambda service, method, path, status: self.audit('call', service=service, method=method, path=path, status=status)
        self.applying, self.logging = threading.Lock(), threading.Lock()
        self.running, self.cloud = set(), cloud
        self.version = read_json(paths.manifest, {})
        paths.plans.mkdir(parents=True, exist_ok=True, mode=0o700)
        paths.log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.recover()

    def audit(self, event, *, required=False, **facts):
        """One line per event: ids, names of operations and results; never bodies, keys or texts from a service."""
        with self.logging, (contextlib.nullcontext() if required else contextlib.suppress(OSError)):
            write_log(self.paths.log, event, facts)

    # changes on disk: ID.json (what it is, written before anything is sent), ID.undo (the way back), ID.result. Earlier versions
    # also kept plans that waited for an approval; without ID.claim such a plan never ran, and it never will.

    def file(self, change_id, kind):
        return self.paths.plans / f'{change_id}.{kind}'

    def status_of(self, change):
        if result := read_json(self.file(change['id'], 'result')):
            return result['status']
        if change['id'] in self.running:
            return 'running'
        claimed = (read_json(self.file(change['id'], 'claim')) or {}).get('decision') not in (None, 'declined')
        return 'unknown' if change.get('v') == 3 or claimed else 'dropped'

    def changes(self):
        """Every stored change, oldest first."""
        found = [read_json(p) for p in self.paths.plans.glob('*.json')]
        return sorted((c for c in found if isinstance(c, dict)), key=lambda c: (c['created_at'], c['id']))

    def finish(self, change, status, text, code='', **facts):
        result = {'status': status, 'text': text, 'code': code, 'finished_at': int(self.now()), **facts}
        with contextlib.suppress(OSError):  # without it the change is reported as unknown, which is safe
            write_file(self.file(change['id'], 'result'), json.dumps(result))
        self.audit('result', plan=change['id'], operation=change['operation'], status=status, code=code)
        return result

    UNKNOWN = 'Outcome unknown: the change may or may not have been made. Look at Tailscale or Cloudflare before asking for it again. It is never repeated by itself.'

    def recover(self):
        """After a stop in the middle of a change: say so, never repeat it."""
        for change in self.changes():
            if self.status_of(change) == 'unknown' and not self.file(change['id'], 'result').exists():
                key = ((read_json(self.file(change['id'], 'undo')) or {}).get('progress') or {}).get('key_id')
                self.finish(change, 'unknown', self.UNKNOWN + (f' An auth key with id {key} was created; it expires within an hour.' if key else ''), 'interrupted')

    def prune(self):
        final = [c for c in self.changes() if self.status_of(c) != 'running']
        dropped = [c for c in final if self.status_of(c) == 'dropped']
        for change in dropped + [c for c in final if c not in dropped][:-MAX_KEPT]:
            for kind in ('json', 'result', 'undo', 'claim'):
                self.file(change['id'], kind).unlink(missing_ok=True)

    def planner(self, api):
        return operations.Planner(api, risk, dns_rules, self.guests, urlsplit(self.config['origin']).hostname)

    # requests

    def dispatch(self, request):
        """The reply to one parsed request. Errors never carry details of an unexpected failure."""
        action = request.get('action') if isinstance(request, dict) else None
        try:
            if not isinstance(request, dict) or set(request) != {'action', 'args'} or not isinstance(action, str) or action not in ACTIONS:
                raise Refused('invalid', 'a request is exactly {"action": one of ' + ', '.join(ACTIONS) + ', "args": {...}}')
            needed, optional = ACTIONS[action]
            args = request['args']
            if not isinstance(args, dict) or not set(needed) <= set(args) or set(args) - {*needed, *optional}:
                raise Refused('invalid', f'{action} takes {", ".join((*needed, *(f"[{o}]" for o in optional))) or "no arguments"}')
            return {'ok': True, 'result': getattr(self, action)(**args)}
        except Refused as reason:
            code, text = reason.code, str(reason)
        except cloud.Offline:
            code, text = 'unreachable', 'Tailscale or Cloudflare could not be reached or is having trouble. Nothing was changed.'
        except Exception as error:
            code, text = 'internal', f'Internal error ({type(error).__name__}).'
        if action not in ('status', 'list', 'operations', 'vms'):
            self.audit('refused', action=action if isinstance(action, str) and action in ACTIONS else '?', code=code)
        return {'ok': False, 'code': code, 'error': text}

    def status(self):
        return {'protocol': PROTOCOL, 'version': self.version, 'origin': self.config['origin'],
                'keys': {s: cloud.saved(s) is not None for s in cloud.SERVICES},
                'applying': self.applying.locked(), 'vms': self.known_vms()}

    def known_vms(self):
        """For the app's page and prompt, which ask often: at most VMS_SECONDS old, and a slow libvirt only makes it older."""
        def look():
            self.seen = (self.clock(), [{k: vm[k] for k in ('name', 'where', 'running')} for vm in self.guests.vms()[0]])
        if not self.seen or self.clock() - self.seen[0] > VMS_SECONDS:
            with contextlib.suppress(TimeoutError):
                bounded(look, 2)
        return self.seen[1] if self.seen else []

    def vms(self):
        """Reads only: every VM as `connect` would find it, and what is wrong with the look-up."""
        found, problems = self.guests.vms()
        names = [vm['name'] for vm in found]
        return {'vms': found, 'problems': [*(f'The VMs of {where} cannot be read ({why}).' for where, why in problems.items()), *(
            f'Main has more than one VM named {operations.quote(name)}.' for name in sorted({n for n in names if names.count(n) > 1}))]}

    def operations(self):
        return operations.describe()

    def call(self, service, method, path, body=None, body_base64=None, content_type=None):
        """Reads, testing a policy, and exactly the ordinary changes of the key tool, by its own code."""
        if service not in ('cloudflare', 'tailscale') or method not in ('GET', 'POST', 'PUT', 'PATCH') or not isinstance(path, str) \
                or not isinstance(content_type, (str, type(None))) or (body is not None and body_base64 is not None):
            raise Refused('invalid', 'call needs service (cloudflare or tailscale), method (GET, POST, PUT, PATCH), path, and at most one body')
        if method == 'GET' and SECRET_READS.search(path.partition('?')[0]):
            raise Refused('not_allowed', 'REFUSED: this address hands out secrets.')
        if body_base64 is not None:
            try:
                raw = base64.b64decode(body_base64, validate=True)
            except (TypeError, ValueError):
                raise Refused('invalid', 'body_base64 is not base64') from None
        else:
            raw = None if body is None else (body if isinstance(body, str) else json.dumps(body)).encode()
        try:
            code, text, note = cloud.api(service, ['--change', *(['--type', content_type] if content_type else []), method, path], raw)
        except cloud.Refused as reason:
            raise Refused('not_allowed', str(reason)) from None
        except cloud.Offline:
            if method == 'GET' or service == 'tailscale':
                raise
            raise Refused('unknown_outcome', self.UNKNOWN) from None
        return {'success': code == 0, 'data': hide(json.loads(text)), 'note': note}

    @contextlib.contextmanager
    def turn(self):
        """One change at a time."""
        if not self.applying.acquire(timeout=TURN_SECONDS):
            raise Refused('busy', 'Another change is running, so this one was not started. Ask for it again in a moment.')
        try:
            yield
        finally:
            self.applying.release()

    @staticmethod
    def agreed(state, live):
        """True: this is what the owner was asked about. False: nobody was asked yet."""
        if state is not None and state != live:
            raise Refused('changed', 'Something changed since the owner was asked, so nothing was sent.')
        return state is not None

    def connect(self, vm, tag=None, ports=None, state=None):
        wanted = operations.check_vm(vm, tag, ports)
        with self.turn():
            job = cloud_vm.Vm(self, operations.Api(cloud), operations, *wanted)
            plan = job.plan()
            if not plan['left']:
                return {'operation': plan['operation'], 'status': 'done', 'code': '', 'text': f'The VM {job.vm} is already connected as {job.tag}; there was nothing left to do.'}
            if self.agreed(state, plan['state']):
                return job.run()
        self.audit('asked', operation=plan['operation'], asks='access')
        return {'status': 'ask', 'asks': 'access', **plan}

    def undo(self, change_id, state=None):
        first = read_json(self.file(change_id, 'json')) if isinstance(change_id, str) and CHANGE_ID.fullmatch(change_id) else None
        if not isinstance(first, dict):
            raise Refused('cannot_undo', 'There is no such change (it may be long past).')
        record = self.way_back(first)
        if self.status_of(first) not in ('done', 'partial', 'unknown') or not record:
            raise Refused('cannot_undo', 'This change was not made, so there is nothing to undo.')
        if record['status'] == 'undone':
            raise Refused('cannot_undo', 'This change was already undone.')
        inverse = record.get('inverse')
        if not inverse:
            raise Refused('cannot_undo', first['undo_text'])
        if 'id_arg' in inverse:
            raise Refused('cannot_undo', 'It is not known whether and under which id this was created. Look in the website, then ask to delete it.')
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(first['created_at']))
        return self.change(inverse['operation'], inverse['args'], state, change_id,
                           f' This undoes the change of {when}; anything changed in the same place since then is replaced too.')

    def way_back(self, change):
        record = read_json(self.file(change['id'], 'undo'))
        if record and 'inverses' in record:  # an earlier version's plan of several steps: only its policy step can go back
            record['inverse'] = next(iter(record.pop('inverses').values()), None)
        return record

    def change(self, operation, args, state=None, undo_of=None, more=''):
        """Runs the change and returns its result, or describes it when the owner has to be asked first."""
        with self.turn():
            self.prune()
            api = operations.Api(cloud)

            def look():
                found = self.planner(api).draft(operation, args, undo=undo_of is not None)
                return found, hashlib.sha256(canonical([operation, args, found.previous, found.send, found.asks]).encode()).hexdigest()
            draft, live = look()
            draft.summary += more
            if len(draft.summary) + len(draft.diff) + sum(map(len, draft.warnings)) > MAX_SHOWN:
                raise Refused('too_large', 'This change is too large to show completely, so it is refused. Make it in smaller steps or on the website.')
            if self.agreed(state, live) or not draft.asks:
                if state is None and look()[1] != live:
                    raise Refused('changed', 'It changed in the meantime, so nothing was sent. Ask for it again.')
                return self.run(api, operation, draft, undo_of)
        self.audit('asked', operation=operation, undo_of=undo_of, asks=draft.asks)
        return {'status': 'ask', 'asks': draft.asks, 'operation': operation, 'state': live, 'diff': draft.diff,
                **{k: getattr(draft, k) for k in ('summary', 'warnings', 'undoable', 'undo_text')}}

    def run(self, api, operation, draft, undo_of=None):
        """Writes the change and its way back down, then sends the one request. The caller holds the turn."""
        change = {'v': 3, 'id': secrets.token_hex(16), 'service': 'tailscale' if operation.startswith('tailscale_') else 'cloudflare', 'operation': operation,
                  'undo_of': undo_of, 'created_at': int(self.now()), **{k: getattr(draft, k) for k in ('summary', 'warnings', 'undoable', 'undo_text')}}
        self.running.add(change['id'])
        try:
            self.audit('started', required=True, plan=change['id'], operation=operation, undo_of=undo_of, asks=draft.asks)
            write_file(self.file(change['id'], 'undo'), json.dumps({'status': 'unknown', 'inverse': draft.inverse}))
            write_file(self.file(change['id'], 'json'), canonical(change))
            result = self.send(api, change, draft)
        finally:
            self.running.discard(change['id'])
        return {**change, **result, 'diff': draft.diff}

    def list(self):
        """The last changes, newest last. Texts only: never the arguments, the previous state or the request."""
        found = [c for c in self.changes() if self.status_of(c) != 'dropped'][-30:]
        names = ('id', 'service', 'operation', 'summary', 'undoable', 'undo_text', 'undo_of', 'created_at')
        return {'changes': [{**{k: c.get(k) for k in names}, 'status': self.status_of(c), 'text': (read_json(self.file(c['id'], 'result')) or {}).get('text', ''),
                             'undone': (self.way_back(c) or {}).get('status') == 'undone'} for c in found]}

    def send(self, api, change, draft):
        undo_file, record = self.file(change['id'], 'undo'), {'status': 'unknown', 'inverse': draft.inverse}
        try:
            if draft.kind == 'auth_key':
                return self.join(api, change, draft)
            answer = api.write(change['service'], draft.send)
        except Refused as reason:
            undo_file.unlink(missing_ok=True)
            return self.finish(change, 'failed', str(reason), reason.code)
        except Exception:  # Unknown, or anything unexpected once the request may be out
            return self.finish(change, 'unknown', self.UNKNOWN + (' A new key may exist: look for it in Tailscale and revoke it.' if draft.kind == 'auth_key' else ''),
                               'unknown_outcome')
        created = self.settle(draft, record, answer)
        with contextlib.suppress(OSError):
            write_file(undo_file, json.dumps(record))
            if change['undo_of'] and (first := read_json(self.file(change['undo_of'], 'undo'))):
                write_file(self.file(change['undo_of'], 'undo'), json.dumps(first | {'status': 'undone'}))
        return self.finish(change, 'done', 'Done.' + (f' New id: {created}.' if created else ''), created_id=created)

    @staticmethod
    def settle(draft, record, answer):
        """Completes the way back with the id of what was created; returns that id."""
        inverse, created = record['inverse'], None
        if inverse and 'id_arg' in inverse:
            if inverse.get('id_from') == 'new_rule':
                known = {r['id'] for r in draft.previous['rules']}
                new = [r.get('id') for r in answer.get('rules') or [] if isinstance(r, dict) and r.get('id') not in known]
                created = new[0] if len(new) == 1 else None
            else:
                created = answer.get('id')
            if not isinstance(created, str) or not re.fullmatch('[0-9a-f-]{32,36}', created):
                return None  # stays unknown: undo then asks to look first
            record['inverse'] = {'operation': inverse['operation'], 'args': inverse['args'] | {inverse['id_arg']: created}}
        record['status'] = 'available' if inverse else 'none'
        return created

    def join(self, api, change, draft):
        """Creates the key, gives it to the VM, and revokes it at once when joining fails. The key itself goes nowhere else."""
        target, tag, body = draft.previous['target'], draft.previous['tag'], json.loads(draft.send['body'])
        answer = api.write('tailscale', draft.send)  # Refused and Unknown are handled by send
        key, key_id, expires = answer.get('key'), answer.get('id'), answer.get('expires')
        if not isinstance(expires, str) or not re.fullmatch('[0-9T:.Z+-]{10,40}', expires):
            expires = time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(self.now() + body['expirySeconds']))
        known = isinstance(key_id, str) and re.fullmatch('[A-Za-z0-9]{1,64}', key_id) and key_id != api.key('tailscale')['id']
        joined, reason = False, 'The VM did not join.'
        if known and isinstance(key, str) and key:
            api.secrets.append(key)
            if answer.get('keyType', 'auth') != 'auth' or answer.get('scopes') or rights(answer.get('capabilities')) != rights(body['capabilities']):
                reason = 'The new key has other rights than asked for, so it was not used.'
            else:
                with contextlib.suppress(Exception):
                    write_file(self.file(change['id'], 'undo'), json.dumps({'status': 'none', 'progress': {'key_id': key_id}}))
                    joined = self.guests.join(target, key)
        del answer, key
        facts = {'id': key_id if known else None, 'tag': tag, 'expires': expires, 'target': target['domain'], 'outcome': 'joined' if joined else 'failed'}
        if joined:
            return self.finish(change, 'done', f'The VM {operations.quote(target["domain"])} joined the tailnet as {tag}. Its key (id {key_id}) is used up.', key=facts)
        revoked = facts['revoked'] = bool(known) and self.revoke(api, key_id)
        return self.finish(change, 'failed', f'{reason} ' + (
            f'The new key (id {key_id}) was revoked. Check the device list if the VM was slow.' if revoked else
            f'The new key (id {facts["id"] or "unknown"}) could NOT be revoked: revoke it in the Tailscale website. It stops working by itself at {expires}.'),
            'join_failed', key=facts)

    @staticmethod
    def revoke(api, key_id):
        for _ in range(2):
            try:
                if api.send('tailscale', 'DELETE', f'/tailnet/-/keys/{key_id}')[0] == 200:
                    return True
            except Exception:
                continue
        return False


# -- the socket --------------------------------------------------------------------------------------------------------

def peer_uid(connection):
    return struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[1]


class Server:
    def __init__(self, approver, path, uid, peer=peer_uid):
        self.approver, self.path, self.uid, self.peer = approver, Path(path), int(uid), peer
        self.slots, self.sock, self.closed = threading.BoundedSemaphore(MAX_CONNECTIONS), None, False

    def bind(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)  # never wider than 0600
        try:
            self.sock.bind(str(self.path))
        finally:
            os.umask(old)
        if os.geteuid() == 0:
            os.chown(self.path, self.uid, -1)
        self.sock.listen(MAX_CONNECTIONS)
        self.sock.settimeout(1)  # a stop signal just before accept() would otherwise wait for the next request
        return self

    def serve_forever(self):
        while not self.closed:
            try:
                connection, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                if self.closed:
                    return
                raise
            if self.slots.acquire(blocking=False):
                threading.Thread(target=self.handle, args=(connection,), daemon=True).start()
            else:
                with connection, contextlib.suppress(OSError):
                    connection.settimeout(1)
                    connection.sendall(b'{"ok": false, "code": "busy", "error": "Too many requests at once. Try again in a moment."}\n')

    def close(self):
        self.closed = True
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()

    def receive(self, connection, limit):
        """The one request line, or None when it is too large. Bounded in size and time."""
        data, end = bytearray(), time.monotonic() + READ_SECONDS
        while not data.endswith(b'\n'):
            connection.settimeout(max(0.01, end - time.monotonic()))
            chunk = connection.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > limit:
                return None
        return bytes(data)

    def handle(self, connection):
        try:
            with connection, contextlib.suppress(OSError):
                if self.peer(connection) not in (self.uid, 0):  # never parsed; root asks after an update
                    self.receive(connection, 4096)
                    connection.sendall(b'{"ok": false, "code": "not_the_app", "error": "not the app user"}\n')
                    return
                data = self.receive(connection, MAX_CALL_REQUEST)
                try:
                    request = json.loads(data) if data is not None else None
                except (ValueError, RecursionError):
                    request = None
                if data is None or (len(data) > MAX_REQUEST and not (isinstance(request, dict) and request.get('action') == 'call')):
                    reply = {'ok': False, 'code': 'too_large', 'error': 'The request is too large.'}
                else:
                    reply = self.approver.dispatch(request)
                connection.settimeout(SEND_SECONDS)
                connection.sendall((json.dumps(reply) + '\n').encode())
        finally:
            self.slots.release()


def harden():
    """No core dumps, and no other process may read this one's memory."""
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0):  # PR_SET_DUMPABLE
        raise SystemExit('PR_SET_DUMPABLE could not be switched off')


def serve(paths):
    harden()
    approver = Approver(paths)
    server = Server(approver, paths.socket, approver.config['uid']).bind()
    signal.signal(signal.SIGTERM, lambda *_: server.close())
    print('cloud approver: ready', file=sys.stderr, flush=True)
    server.serve_forever()
    approver.applying.acquire(timeout=FINISH_SECONDS)  # let a running change finish and be written down


# -- root commands -----------------------------------------------------------------------------------------------------

UNIT_TEXT = f"""[Unit]
Description=Linko Bot Boss cloud approver (Tailscale and Cloudflare changes from the chat)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={PYTHON} -I /usr/local/lib/linko-cloud-approver/cloud_approver.py serve
Restart=on-failure
RestartSec=5
TimeoutStopSec={FINISH_SECONDS + 20}
UMask=0077
RuntimeDirectory=linko-cloud-approver
RuntimeDirectoryMode=0755
StateDirectory=linko-cloud-approver
StateDirectoryMode=0700
LogsDirectory=linko-cloud-approver
LogsDirectoryMode=0700
ProtectSystem=strict
ProtectHome=tmpfs
BindReadOnlyPaths=/root/linko-cloud-keys
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_CHOWN
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
LimitCORE=0
TasksMax=64
MemoryMax=512M

[Install]
WantedBy=multi-user.target
"""
# Runs as the app user, with that user's libvirt. It may have to start that user's libvirt daemon, which others then use too: so
# the daemon stays when the unit ends (it stops by itself when idle) and nothing here narrows what it may do.
SESSION_SOCKET = f"""[Unit]
Description=Linko Bot Boss cloud approver: the app user's own VMs

[Socket]
ListenStream=/run/{SESSION_NAME}/session.sock
Accept=yes
SocketUser=root
SocketMode=0600
DirectoryMode=0755
RemoveOnStop=yes
MaxConnections=8

[Install]
WantedBy=sockets.target
"""
SESSION_UNIT = f"""[Unit]
Description=Linko Bot Boss cloud approver: one look at the app user's own VMs

[Service]
User=@USER@
Environment=XDG_RUNTIME_DIR=/run/user/@UID@
ExecStart={PYTHON} -I /usr/local/lib/linko-cloud-approver/cloud_approver.py session
StandardInput=socket
StandardOutput=null
StandardError=journal
RuntimeMaxSec=600
KillMode=process
"""
DAILY_TIMER = """[Unit]
Description=Linko Bot Boss daily check of the host agent and the VM look-up

[Timer]
OnCalendar=*-*-* 09:00:00
RandomizedDelaySec=5m
Persistent=yes

[Install]
WantedBy=timers.target
"""
DAILY_UNIT = f"""[Unit]
Description=Linko Bot Boss daily check: silent when all is well, a message in the chat when not
After=network-online.target {UNIT_NAME}

[Service]
Type=oneshot
ExecStart={PYTHON} -I /usr/local/lib/linko-cloud-approver/daily_check.py
SuccessExitStatus=1
TimeoutStartSec=600
UMask=0077
PrivateTmp=yes
"""
UPDATE_SOCKET = f"""[Unit]
Description=Linko Bot Boss cloud approver: updates that belong to a deploy

[Socket]
ListenStream=/run/{UPDATE_NAME}/update.sock
Accept=yes
SocketUser=@USER@
SocketMode=0600
DirectoryMode=0755
RemoveOnStop=yes
MaxConnections=1

[Install]
WantedBy=sockets.target
"""
UPDATE_UNIT = f"""[Unit]
Description=Linko Bot Boss cloud approver: one update or its withdrawal

[Service]
ExecStart={PYTHON} -I /usr/local/lib/linko-cloud-approver/cloud_approver.py update
StandardInput=socket
StandardOutput=null
StandardError=journal
RuntimeMaxSec={UPDATE_SECONDS}
UMask=0077
PrivateTmp=yes
NoNewPrivileges=yes
LimitCORE=0
"""


def check_origin(text):
    """The origin as a browser reports it."""
    found = re.fullmatch(r'https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::([0-9]{1,5}))?/?', (text or '').lower())
    if not found or re.fullmatch(r'[0-9.]+', found[1]):
        raise SystemExit('--origin must be the exact https address of Bot Boss, such as https://HOSTNAME.TAILNET.ts.net:8787')
    host, port = found[1], found[2]
    return f'https://{host}' + (f':{int(port)}' if port and int(port) != 443 else '')


class Installer:
    """Writes only what differs. Every replaced or removed file is first copied to the backup folder, and `journal.jsonl`
    there names each change before it is made ({"path", "copy" or null}), so `put_back` can take all of it back."""

    def __init__(self, paths, output=print, saved=None):
        self.paths, self.output, self.changed, self.copied = paths, output, [], False
        self.saved = saved or paths.backup / time.strftime('%Y%m%d-%H%M%S')

    def folder(self, path, mode=0o755):
        if not path.is_dir():
            path.mkdir(parents=True, mode=mode)
            os.chmod(path, mode)
        if os.path.realpath(path) != os.path.realpath(path.parent) + '/' + path.name:
            raise SystemExit(f'{path} is a link: refusing')

    def keep(self, path):
        """A copy of what is about to be replaced or removed, and the line about it."""
        self.saved.mkdir(parents=True, exist_ok=True, mode=0o700)
        copy = None
        if os.path.lexists(path):
            copy = self.saved / str(path).lstrip('/')
            copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, copy, follow_symlinks=False)
            self.copied = True
        with open(self.saved / 'journal.jsonl', 'a') as stream:
            stream.write(json.dumps({'path': str(path), 'copy': copy and str(copy)}) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def remove(self, path):
        if os.path.lexists(path):
            self.keep(path)
            path.unlink()
            self.changed.append(path)

    def put(self, path, data, mode):
        self.folder(path.parent)
        data = data if isinstance(data, bytes) else data.encode()
        if path.is_symlink():
            raise SystemExit(f'{path} is a link: refusing')
        if path.exists() and path.read_bytes() == data and path.stat().st_mode & 0o7777 == mode:
            return
        self.keep(path)
        write_file(path, data, mode)
        if os.geteuid() == 0:
            os.chown(path, 0, 0)
        self.changed.append(path)


def put_back(folder):
    """Everything an Installer changed, back as it was, the last change first."""
    lines = [json.loads(line) for line in (folder / 'journal.jsonl').read_text().splitlines()] if (folder / 'journal.jsonl').exists() else []
    for entry in reversed(lines):
        path = Path(entry['path'])
        if entry['copy'] is None:
            path.unlink(missing_ok=True)
        else:
            write_file(path, Path(entry['copy']).read_bytes(), Path(entry['copy']).stat().st_mode & 0o7777)


def install(paths, origin=None, user=None, checkout=None, run=subprocess.run, output=print, saved=None):
    """`saved` (the updater only): the backup folder of this update; the files then come from a copy of a commit, not from the
    checkout, whose address stays the known one."""
    repo = HERE.parent
    if any(not (repo / source).is_file() for source in SOURCES.values()):
        raise SystemExit('run install from the Bot Boss checkout: sudo python3 scripts/cloud_approver.py install')
    before = read_json(paths.config, {})
    if origin:
        origin = check_origin(origin)
    elif before:
        origin = before['origin']
    else:
        raise SystemExit('the first install needs --origin, the exact address of Bot Boss: https://HOSTNAME.TAILNET.ts.net:8787')
    try:
        account = pwd.getpwnam(user) if user else pwd.getpwuid(before['uid'] if before else os.lstat(checkout or repo).st_uid)
    except KeyError:
        raise SystemExit('unknown app user: pass --user') from None
    if account.pw_uid == 0:
        raise SystemExit('the app user must not be root; pass --user')
    installer = Installer(paths, output, saved)
    installer.folder(paths.config_dir.parent)
    for folder in (paths.config_dir, paths.state, paths.log.parent, paths.store):
        installer.folder(folder, 0o700)  # an empty key folder changes nothing for the key tool; the unit needs it to exist
    hashes = {}
    for name, source in SOURCES.items():
        data = (repo / source).read_bytes()
        hashes[source] = hashlib.sha256(data).hexdigest()
        installer.put(paths.lib / name, data, 0o644)
    for name, (source, mode) in TOOL.items():
        data = (repo / source).read_bytes()
        hashes[source] = hashlib.sha256(data).hexdigest()
        installer.put(paths.tool / name, data, mode)
    for path, (words, mode) in paths.wrappers.items():
        if not path.exists():  # existing ones already start the installed tool and stay as they are
            installer.put(path, f'#!/bin/sh\nexec {PYTHON} -I /usr/local/lib/linko-cloud/linko_cloud.py {words}"$@"\n', mode)
    installer.put(paths.command, f'#!/bin/sh\nexec {PYTHON} -I /usr/local/lib/linko-cloud-approver/cloud_approver.py "$@"\n', 0o750)
    installer.put(paths.config, json.dumps({'user': account.pw_name, 'uid': account.pw_uid, 'origin': origin,
                                             'checkout': str(before['checkout'] if saved else checkout or repo)}, indent=1), 0o600)
    for path, text in ((paths.unit, UNIT_TEXT), *zip(
            (*paths.update_units, *paths.session_units, *paths.daily_units), (UPDATE_SOCKET, UPDATE_UNIT, SESSION_SOCKET, SESSION_UNIT, DAILY_TIMER, DAILY_UNIT))):
        installer.put(path, text.replace('@USER@', account.pw_name).replace('@UID@', str(account.pw_uid)), 0o644)
    earlier = (read_json(paths.manifest) or {}).get('files') or {}
    for source in set(earlier) - set(hashes):  # no longer part of it
        installer.remove(paths.lib / Path(source).name)
        installer.remove(paths.tool / Path(source).name)
    if earlier != hashes:
        installer.put(paths.manifest, json.dumps({'installed_at': int(time.time()), 'files': hashes}, indent=1), 0o644)
    for path in paths.old:
        installer.remove(path)
    if paths.real:
        socket_unit, session_unit = f'{UPDATE_NAME}.socket', f'{SESSION_NAME}.socket'
        for argv in (['daemon-reload'], ['enable', UNIT_NAME, socket_unit, session_unit], ['enable', '--now', f'{DAILY_NAME}.timer'],
                     ['restart' if paths.session_units[0] in installer.changed else 'start', session_unit], ['restart' if installer.changed else 'start', UNIT_NAME],
                     ['restart' if paths.update_units[0] in installer.changed and not saved else 'start', socket_unit]):
            run([SYSTEMCTL, *argv], check=True, timeout=FINISH_SECONDS + 60)
    output(f'{"Installed" if installer.changed else "Already up to date"}: {paths.lib}, app user {account.pw_name}, address {origin}.')
    if installer.copied:
        output(f'Replaced and removed files were saved in {installer.saved}')
    return installer.changed


def uninstall(paths, purge=False, run=subprocess.run, output=print):
    if paths.real:
        run([SYSTEMCTL, 'disable', '--now', f'{DAILY_NAME}.timer', f'{UPDATE_NAME}.socket', f'{SESSION_NAME}.socket', UNIT_NAME], timeout=FINISH_SECONDS + 60)
    for path in (paths.unit, *paths.update_units, *paths.session_units, *paths.daily_units, paths.command, paths.socket, paths.update_socket, paths.session_socket):
        path.unlink(missing_ok=True)
    for folder in (paths.lib, *((paths.config_dir, paths.state, paths.log.parent) if purge else ())):
        shutil.rmtree(folder, ignore_errors=True)
    if paths.real:
        run([SYSTEMCTL, 'daemon-reload'], timeout=60)
    output('The cloud approver is removed. The key tool (cloud-keys, linko-cloudflare, linko-tailscale) and the keys stay' + (
        '.' if purge else f'; so do saved undo states and the log (add --purge to remove {paths.config_dir}, {paths.state}, {paths.log.parent}).'))
    if paths.backup.is_dir():
        output(f'Files replaced by install, including an earlier key tool: {paths.backup}')


# -- the updater -------------------------------------------------------------------------------------------------------

class Systemd:
    """The service as the updater handles it; tests start the installed copy themselves."""

    def __init__(self, run=subprocess.run):
        self.run = run

    def stop(self):
        self.run([SYSTEMCTL, 'stop', UNIT_NAME], check=True, timeout=FINISH_SECONDS + 60)

    def start(self):
        for argv in (['daemon-reload'], ['reset-failed', UNIT_NAME], ['start', UNIT_NAME]):
            self.run([SYSTEMCTL, *argv], check=argv[0] == 'start', timeout=60)

    def active(self):
        return self.run([SYSTEMCTL, 'is-active', '--quiet', UNIT_NAME], timeout=30).returncode == 0


class Updater:
    """The part of a deploy that needs root (scripts/deploy.py asks, scripts/root_update.py is its side). Two requests and
    nothing else in them: `update` installs the fixed list of files from the commit the checkout is at, read from Git's
    objects; `restore` puts back what the last update replaced, once and only soon after it. Every wait is bounded."""
    LISTED = re.compile(r'(?:scripts|ai_manager|tests)/[a-z][a-z0-9_]*\.py')

    def __init__(self, paths, units=None, seconds=30, now=time.time):
        self.paths, self.units, self.seconds, self.now = paths, units or Systemd(), seconds, now
        self.config = read_json(paths.config)
        if not self.config or not self.config.get('checkout'):
            raise SystemExit('install it from the checkout first')

    def answer(self, data):
        try:
            request = json.loads(data)
            if not isinstance(request, dict) or list(request) != ['action'] or request['action'] not in ('update', 'restore'):
                raise Refused('invalid', 'a request is exactly {"action": "update"} or {"action": "restore"}')
            self.paths.backup.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(self.paths.backup / 'update.lock', 'w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return {'ok': True, 'result': getattr(self, request['action'])()}
        except Refused as reason:
            return {'ok': False, 'code': reason.code, 'error': str(reason)}
        except RuntimeError as reason:
            return {'ok': False, 'error': str(reason)}
        except Exception as error:
            return {'ok': False, 'error': f'internal error ({type(error).__name__})'}

    # reading the commit: Git runs as the app user, so nothing in its repository runs as root

    def git(self, *args):
        drop = {'user': self.config['uid'], 'group': pwd.getpwuid(self.config['uid']).pw_gid, 'extra_groups': []} if os.geteuid() == 0 else {}
        done = subprocess.run(['/usr/bin/git', '-C', self.config['checkout'], *args], capture_output=True, timeout=60, stdin=subprocess.DEVNULL, **drop,
                              env={'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
                                   'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_TERMINAL_PROMPT': '0'})
        if done.returncode:
            raise RuntimeError(f'git {args[0]} failed')
        return done.stdout

    def blob(self, commit, source):
        found = re.fullmatch(rb'100(?:644|755) blob ([0-9a-f]{40})\t.*\0', self.git('ls-tree', '-z', commit, '--', source))
        data = self.git('cat-file', 'blob', found[1].decode()) if found else b''
        if not found or len(data) > MAX_REQUEST or hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest().encode() != found[1]:
            raise RuntimeError(f'{source} is not a plain file in the commit')
        return data

    def files(self, commit):
        """{path in the repository: content}. The list is the one this very commit declares; its code is not run for that."""
        listed = {}
        for node in ast.parse(self.blob(commit, 'scripts/cloud_approver.py')).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') in ('SOURCES', 'TOOL'):
                listed[node.targets[0].id] = ast.literal_eval(node.value)
        names = [*listed['SOURCES'].values(), *(source for source, _ in listed['TOOL'].values())]
        if len(names) > 30 or not all(self.LISTED.fullmatch(name) for name in names):
            raise RuntimeError('the list of files in the commit is not a plain list')
        return {name: self.blob(commit, name) for name in names}

    # what has to stay as it is, and whether the service answers

    def kept(self):
        """Digests of the address, saved plans and keys."""
        config = read_json(self.paths.config, {})
        files = [*sorted(self.paths.plans.glob('*.json')), *sorted(self.paths.store.glob('*.json'))]
        return {'config': {k: config.get(k) for k in ('user', 'uid', 'origin', 'checkout')},
                **{str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}}

    def status(self):
        """The service's answer to `status`; {} when it says no in another way (an earlier version does not talk to root)."""
        with socket.socket(socket.AF_UNIX) as link, contextlib.suppress(ConnectionResetError, BrokenPipeError):
            link.settimeout(5)
            link.connect(str(self.paths.socket))
            link.sendall(b'{"action": "status", "args": {}}\n')
            with link.makefile('rb') as stream:
                return json.loads(stream.readline(MAX_REQUEST)).get('result') or {}
        return {}

    def wait(self, check):
        """The first reason `check` gives, once it has given one for the whole time; '' as soon as all is well."""
        end = time.monotonic() + self.seconds
        while True:
            try:
                problem = check(self.status()) if self.units.active() else 'the service is not running'
            except (OSError, ValueError):
                problem = 'the service does not answer'
            if not problem or time.monotonic() > end:
                return problem
            time.sleep(0.2)

    def update(self):
        commit = self.git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
        files = self.files(commit)
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        protocol = next(ast.literal_eval(n.value) for n in ast.parse(files['scripts/cloud_approver.py']).body
                        if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'PROTOCOL')
        saved = self.paths.backup / f'{time.strftime("%Y%m%d-%H%M%S")}-{commit[:10]}-{secrets.token_hex(2)}'
        copy = saved / 'commit'
        for name, data in files.items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_file(copy / name, data)
        self.close_last()  # from here on there is only this update to take back
        self.units.stop()  # a change that is running finishes first
        try:
            before = self.kept()
            write_file(self.paths.last_update, json.dumps({'folder': str(saved), 'commit': commit, 'at': int(self.now()), 'open': True}))
            root = [] if self.paths.real else ['--root', str(self.paths.lib.parents[3])]
            done = subprocess.run([PYTHON, '-I', str(copy / 'scripts/cloud_approver.py'), *root, 'install', '--saved', str(saved)],
                                  capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL, cwd='/')
            problem = 'its installation failed: ' + plain(done.stderr.strip()[-300:]) if done.returncode else ''
            if not problem:
                self.units.start()
                problem = self.wait(lambda now: 'the running version is not the deployed one' if (now.get('version') or {}).get('files') != hashes
                                    else 'its protocol does not match' if now.get('protocol') != protocol else '')
            if not problem and self.kept() != before:
                problem = 'its address, saved plans or keys changed'
        except Exception as error:
            problem = f'internal error ({type(error).__name__})'
        shutil.rmtree(copy, ignore_errors=True)
        if problem:
            raise RuntimeError(f'The new cloud approval service is not healthy: {problem}. ' + self.restore()['text'])
        return {'commit': commit}

    def close_last(self):
        if last := read_json(self.paths.last_update):
            write_file(self.paths.last_update, json.dumps(last | {'open': False}))

    def restore(self):
        last = read_json(self.paths.last_update) or {}
        if not last.get('open') or not 0 <= self.now() - last['at'] < RESTORE_SECONDS:
            raise Refused('nothing', 'There is no update to take back.')
        self.units.stop()
        put_back(Path(last['folder']))
        self.close_last()
        self.units.start()
        if problem := self.wait(lambda _: ''):
            raise RuntimeError(f'The previous cloud approval service was put back, but {problem}.')
        return {'text': 'The previous version of it was put back.'}


def update(paths, connection=None, units=None, **options):
    """One request of the socket unit, on standard input."""
    connection = connection or socket.socket(fileno=os.dup(0))
    with connection:
        updater = Updater(paths, units, **options)
        if peer_uid(connection) not in (updater.config['uid'], 0):
            raise SystemExit('not the app user')
        connection.settimeout(READ_SECONDS)
        with connection.makefile('rb') as stream:
            reply = updater.answer(stream.readline(200))
        connection.sendall((json.dumps(reply) + '\n').encode())


def list_vms(paths, output=print):
    """What the running service sees, asked over its socket."""
    try:
        with socket.socket(socket.AF_UNIX) as link:
            link.settimeout(60)
            link.connect(str(paths.socket))
            link.sendall(b'{"action": "vms", "args": {}}\n')
            with link.makefile('rb') as stream:
                found = json.loads(stream.readline(MAX_REQUEST))['result']
    except (OSError, ValueError, KeyError):
        return output(f'VMs: the service does not answer. Next step: {SYSTEMCTL} restart {UNIT_NAME}')
    for vm in found['vms']:
        output(f'VM {plain(vm["name"])}  {vm["where"]}  {vm["uuid"]}  {"running" if vm["running"] else "off"}')
    for problem in found['problems']:
        output(problem)


def show_status(paths, run=subprocess.run, output=print):
    config, manifest = read_json(paths.config, {}), read_json(paths.manifest, {})
    if not manifest:
        raise SystemExit('The cloud approver is not installed.')
    active = run([SYSTEMCTL, 'is-active', UNIT_NAME], capture_output=True, text=True, timeout=30).stdout.strip() if paths.real else 'not checked'
    output(f'Service: {active}. Address: {config.get("origin")}. App user: {config.get("user")}.')
    output(f'Installed {time.strftime("%Y-%m-%d %H:%M", time.localtime(manifest["installed_at"]))}:')
    installed = {source: paths.lib / name for name, source in SOURCES.items()} | {source: paths.tool / name for name, (source, _) in TOOL.items()}
    for source, digest in manifest['files'].items():
        path = installed.get(source)
        same = path and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest
        output(f'  {source} {digest[:16]}{"" if same else "  CHANGED since it was installed"}')
    list_vms(paths, output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', default='/', help=argparse.SUPPRESS)  # tests: everything under a temporary folder
    parser.add_argument('--version', action='version', version=VERSION)
    commands = parser.add_subparsers(dest='command', required=True)
    add = commands.add_parser('install')
    add.add_argument('--origin', help='exact https address of Bot Boss in the browser (kept on later installs)')
    add.add_argument('--user', help="the app user (default: the checkout's owner)")
    add.add_argument('--saved', type=Path, help=argparse.SUPPRESS)  # the updater
    commands.add_parser('uninstall').add_argument('--purge', action='store_true', help='also remove saved undo states and the log')
    for name in ('status', 'vms', 'serve', 'session', 'update'):
        commands.add_parser(name)
    args = parser.parse_args(argv)
    paths = Paths(args.root)
    if args.command == 'session':
        return session()
    if paths.real and os.geteuid() != 0:
        raise SystemExit('Only root may use this: put sudo in front.')
    os.umask(0o077)
    {'install': lambda: install(paths, args.origin, args.user, saved=args.saved), 'uninstall': lambda: uninstall(paths, args.purge),
     'vms': lambda: list_vms(paths), 'status': lambda: show_status(paths), 'serve': lambda: serve(paths), 'update': lambda: update(paths)}[args.command]()
    return 0


if __name__ == '__main__':
    sys.exit(main())
