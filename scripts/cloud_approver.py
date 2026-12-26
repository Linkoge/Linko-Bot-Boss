#!/usr/bin/env python3
"""Root cloud approver: the only user of the owner's Tailscale and Cloudflare keys for changes asked for in the chat.

The app (and so its AI) can only ask over a unix socket. This service writes each change down itself from the live state,
and runs exactly that change once, after the owner approved it. What counts as an approval is one setting that only this
service and root can write, "Require passkey":
  off (default)  the app reports the owner's press of Approve on the card, bound to the digest of the shown plan. This
                 service cannot tell the app from other code of the same user, so such code could approve too.
  on             only a passkey signature over the stored plan counts. The app user, its database or its session prove nothing.
README "Root cloud approver" has the protocol, the operations and the limits. Standard library, /usr/bin/openssl and (only
for joining VMs) the system's python3-libvirt.

  sudo python3 scripts/cloud_approver.py install --origin https://HOSTNAME.TAILNET.ts.net:8787     from the checkout
  sudo linko-cloud-approver status | enrol [--label TEXT] | passkeys | passkey-remove FINGERPRINT | passkey-off
  sudo linko-cloud-approver targets | target-add NAME VM | target-remove NAME | uninstall [--purge]

  install    copy the program into /usr/local/lib/linko-cloud-approver (root-owned; replaced files are backed up), install the
             key tool (scripts/linko_cloud.py) in /usr/local/lib/linko-cloud, write the unit and start it. Safe to repeat;
             merged repository changes reach the installed copy only this way. It never enrols a passkey and keeps "Require
             passkey" as it is; an installation from before that setting that has passkeys keeps requiring them.
  enrol      open one short window in which the browser may offer a new passkey; it counts only after the owner has compared
             the fingerprint and confirmed here, in the terminal.
  passkey-off  switch "Require passkey" off without a passkey: when all passkeys are lost, or the saved setting is damaged.
  serve      (the unit) answer requests.

The keys stay where the key tool keeps them (/root/linko-cloud-keys); they are never copied, logged, printed or passed on.
"""
import argparse
import base64
import contextlib
import ctypes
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

VERSION = '2026.12.26.1'  # the installed copy runs outside the repository: bump on every change
HERE = Path(__file__).resolve().parent
UNIT_NAME = 'linko-cloud-approver.service'
PYTHON, SYSTEMCTL = '/usr/bin/python3', '/usr/bin/systemctl'
COMMAND = 'sudo linko-cloud-approver'
SOURCES = {'cloud_groups.py': 'scripts/cloud_groups.py', 'cloud_approver.py': 'scripts/cloud_approver.py', 'cloud_operations.py': 'scripts/cloud_operations.py',
           'cloud_webauthn.py': 'scripts/cloud_webauthn.py', 'risk.py': 'ai_manager/risk.py', 'dns_rules.py': 'ai_manager/dns_rules.py'}
TOOL = {'linko_cloud.py': ('scripts/linko_cloud.py', 0o755), 'test_linko_cloud.py': ('tests/test_linko_cloud.py', 0o644)}
PLAN_SECONDS, ENROL_SECONDS, SETTING_SECONDS = 600, 300, 120
MAX_PENDING, MAX_KEPT, MAX_PASSKEYS, MAX_TARGETS, MAX_CONNECTIONS = 20, 100, 20, 50, 8
MAX_REQUEST, MAX_CALL_REQUEST, MAX_SHOWN, MAX_LOG = 2_000_000, 12_000_000, 150_000, 1_000_000
READ_SECONDS, SEND_SECONDS = 30, 30
PLAN_ID = re.compile('[0-9a-f]{32}')
PROTOCOL = 3
NOT_GIVEN = object()  # an argument that was left out, unlike an explicit null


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
cloud, operations, webauthn, risk, dns_rules = (_load(n) for n in ('linko_cloud', 'cloud_operations', 'cloud_webauthn', 'risk', 'dns_rules'))
groups = _load('cloud_groups')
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
        self.config, self.passkeys, self.targets = (self.config_dir / n for n in ('config.json', 'passkeys.json', 'targets.json'))
        self.state = at('/var/lib/linko-cloud-approver')
        self.plans, self.counters = self.state / 'plans', self.state / 'counters.json'
        self.requirement = self.state / 'require-passkey.json'  # the one saved value of "Require passkey"
        self.window, self.candidate = self.state / 'enrol.json', self.state / 'enrol-candidate.json'
        self.log = at('/var/log/linko-cloud-approver/audit.log')
        self.unit = at(f'/etc/systemd/system/{UNIT_NAME}')
        self.socket = at('/run/linko-cloud-approver/approver.sock')
        self.command = at('/usr/local/sbin/linko-cloud-approver')
        self.wrappers = {at('/usr/local/bin/cloud-keys'): ('', 0o755), at('/usr/local/sbin/linko-cloudflare'): ('api cloudflare ', 0o750),
                         at('/usr/local/sbin/linko-tailscale'): ('api tailscale ', 0o750)}
        self.backup = at('/root/linko-cloud-approver-backup')
        self.store = at('/root/linko-cloud-keys')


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


def create_file(path, data):
    """Durable, and only if it does not exist yet (FileExistsError): the one-time marks rest on this."""
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        sync_folder(Path(path).parent)
        os.write(handle, data.encode())
        os.fsync(handle)
    finally:
        os.close(handle)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return default


def passkey_required(paths):
    """The saved "Require passkey". No file means off; anything that cannot be read as on or off is refused, never taken as off."""
    try:
        with open(paths.requirement, opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW)) as stream:
            value = json.loads(stream.read(1000))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        value = None
    if not isinstance(value, dict) or set(value) != {'require_passkey'} or type(value['require_passkey']) is not bool:
        raise Refused('setting_damaged', f'The saved "Require passkey" setting is damaged, so nothing can be approved. Next step, in a terminal on Main: {COMMAND} passkey-off')
    return value['require_passkey']


def save_requirement(paths, required):
    write_file(paths.requirement, json.dumps({'require_passkey': required}))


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


def challenge(plan):
    """What an approval is bound to: SHA-256 over the whole plan (its random id, request, previous state and texts included).
    A passkey signs it; without one the page returns it as the card's `digest`."""
    return hashlib.sha256(canonical(plan).encode()).digest()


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
    """Main's own VMs. Commands go to the QEMU guest agent inside this process, never through a command line."""

    def __init__(self):
        import libvirt
        import libvirt_qemu
        libvirt.registerErrorHandler(lambda *_: None, None)  # nothing of ours may reach the journal
        self.connection, self.qemu = libvirt.open('qemu:///system'), libvirt_qemu

    def find(self, name):
        """The uuid of a VM by name."""
        return self.connection.lookupByName(name).UUIDString()

    def agent(self, target, command, seconds):
        domain = self.connection.lookupByUUIDString(target['uuid'])
        if domain.name() != target['domain']:
            raise LookupError
        return self.qemu.qemuAgentCommand(domain, json.dumps(command), seconds, 0)

    def close(self):
        self.connection.close()


class Guests:
    """The two fixed scripts run inside a target VM. A key travels only as the input of the second one."""
    PATH = 'PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin; export PATH; '
    PROBE = PATH + 'command -v tailscale >/dev/null 2>&1 || exit 40; exec timeout 10 tailscale status --json --peers=false 2>/dev/null'
    JOIN = PATH + 'exec timeout 90 tailscale up --auth-key=file:/dev/stdin --timeout=80s >/dev/null 2>&1'  # no file is written

    def __init__(self, connect=Libvirt, wait=time.sleep):
        self.connect, self.wait = connect, wait

    def run(self, target, script, data=None, seconds=20):
        """(exit code, output) of a fixed script in the VM. Raises anything when the VM does not answer."""
        link = self.connect()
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
            raise Refused('target_unreachable', f'The VM {name} does not answer (is it running, with the QEMU guest agent?). No key was created.') from None
        if state != 'free':
            raise Refused(f'target_{state}', {'missing': f'Tailscale is not installed in the VM {name}. No key was created.',
                                              'stopped': f'Tailscale does not run in the VM {name}. No key was created.',
                                              'joined': f'The VM {name} already belongs to a tailnet. No key was created.'}[state])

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
    'propose': (('operation', 'args'), ()), 'group': (('job_id', 'spec'), ()), 'undo': (('plan_id',), ('step',)), 'card': (('plan_id',), ()), 'list': ((), ()),
    'approve': (('plan_id',), ('assertion', 'digest')), 'requirement_options': ((), ()), 'requirement': (('required',), ('id', 'assertion')), 'decline': (('plan_id',), ()), 'enrol_options': ((), ()), 'enrol_register': (('credential',), ())}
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


class Approver:
    def __init__(self, paths, guests=None, now=time.time, clock=time.monotonic, sleep=time.sleep):
        self.paths, self.guests, self.now, self.clock, self.sleep = paths, guests or Guests(), now, clock, sleep
        self.config = read_json(paths.config)
        if not self.config:
            raise SystemExit(f'{paths.config} is missing or damaged: install again')
        cloud.STORE = str(paths.store)
        cloud.record_call = lambda service, method, path, status: self.audit('call', service=service, method=method, path=path, status=status)
        self.applying, self.planning, self.logging, self.enrolling, self.deciding = (threading.Lock() for _ in range(5))
        self.running = set()
        self.offer = None  # the one open challenge for switching "Require passkey" off; a restart forgets it
        self.cloud, self.jobs = cloud, {}
        self.version = read_json(paths.manifest, {})
        paths.plans.mkdir(parents=True, exist_ok=True, mode=0o700)
        paths.log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.recover()

    def audit(self, event, *, required=False, **facts):
        """One line per event: ids, names of operations and results; never bodies, keys or texts from a service."""
        with self.logging, (contextlib.nullcontext() if required else contextlib.suppress(OSError)):
            write_log(self.paths.log, event, facts)

    # plans on disk: ID.json (the plan), ID.claim (decided, written before anything is sent), ID.result, ID.undo

    def file(self, plan_id, kind):
        return self.paths.plans / f'{plan_id}.{kind}'

    def load(self, plan_id):
        plan = read_json(self.file(plan_id, 'json')) if isinstance(plan_id, str) and PLAN_ID.fullmatch(plan_id) else None
        if not isinstance(plan, dict) or plan.get('id') != plan_id:
            raise Refused('unknown_plan', 'There is no such change (it may be long past). Ask for a new card.')
        return plan

    def status_of(self, plan):
        if result := read_json(self.file(plan['id'], 'result')):
            return result['status']
        if self.file(plan['id'], 'claim').exists():
            if (read_json(self.file(plan['id'], 'claim')) or {}).get('decision') == 'declined':
                return 'declined'
            return 'running' if plan['id'] in self.running else 'unknown'
        if plan.get('kind') == 'group':
            job = self.jobs.get(plan['id'])
            if not plan['created_at'] <= self.now() < plan['expires_at'] or job and time.monotonic() >= job.deadline:
                return 'expired'
            return 'pending' if job and not job.closed else 'cancelled'
        return 'pending' if plan['created_at'] - 60 <= self.now() < plan['expires_at'] else 'expired'

    def plans(self):
        """Every stored plan, oldest first."""
        found = [read_json(p) for p in self.paths.plans.glob('*.json')]
        return sorted((p for p in found if isinstance(p, dict)), key=lambda p: (p['created_at'], p['id']))

    def finish(self, plan, status, text, code='', **facts):
        result = {'status': status, 'text': text, 'code': code, 'finished_at': int(self.now()), **facts}
        with contextlib.suppress(OSError):  # without it the change is reported as unknown, which is safe
            write_file(self.file(plan['id'], 'result'), json.dumps(result))
        self.audit('result', plan=plan['id'], operation=plan['operation'], status=status, code=code)
        return result

    UNKNOWN = 'Outcome unknown: the change may or may not have been made. Look at Tailscale or Cloudflare before asking for it again. It is never repeated by itself.'

    def recover(self):
        """After a stop in the middle of a change: say so, never repeat it."""
        for plan in self.plans():
            if self.status_of(plan) == 'cancelled' and not self.file(plan['id'], 'result').exists():
                self.finish(plan, 'cancelled', 'The job connection ended before approval.', 'cancelled')
            if self.status_of(plan) == 'unknown' and not self.file(plan['id'], 'result').exists():
                record = read_json(self.file(plan['id'], 'undo')) or {}
                key = (record.get('progress') or {}).get('key_id')
                progress = f"Last recorded completed step: {record.get('completed', 0)}. " if plan['kind'] == 'group' else ''
                self.finish(plan, 'unknown', progress + self.UNKNOWN + (f' An auth key with id {key} was created; it expires within an hour.' if key else ''), 'interrupted')

    def prune(self):
        plans = self.plans()
        old = [p for p in plans if self.status_of(p) == 'expired' and p['expires_at'] < self.now() - 3600]
        final = [p for p in plans if p not in old and self.status_of(p) not in ('pending', 'running')]
        for plan in old + final[:max(0, len(final) - MAX_KEPT)]:
            for kind in ('json', 'result', 'undo', 'claim'):  # the plan first: without it nothing can be approved
                with contextlib.suppress(FileNotFoundError):
                    self.file(plan['id'], kind).unlink()

    # configuration only root commands write

    def passkeys(self):
        return read_json(self.paths.passkeys, [])

    def need_passkey(self):
        if not (found := self.passkeys()):
            raise Refused('no_passkey', f'A passkey is required but none is enrolled, so nothing can be approved. Next step, in a terminal on Main: {COMMAND} enrol '
                                        f'(or, if all passkeys are lost, {COMMAND} passkey-off)')
        return found

    def need_way(self):
        """A card is only worth making when it can be approved."""
        if passkey_required(self.paths):
            self.need_passkey()

    def signed_by(self, assertion, wanted):
        """The enrolled passkey that signed exactly `wanted`."""
        counters = read_json(self.paths.counters, {})
        passkey, count = webauthn.assertion(assertion, wanted, self.config['origin'], self.config['rp_id'], self.need_passkey(), counters)
        if count:
            write_file(self.paths.counters, json.dumps(counters | {passkey['id']: count}))
        return passkey

    def consent(self, plan, assertion, digest):
        """How the owner approved exactly this plan. Without a signature only while no passkey is required."""
        required, wanted = passkey_required(self.paths), challenge(plan)
        if digest is not NOT_GIVEN and digest != wanted.hex():
            raise Refused('not_shown', 'This is not the change that was shown. Nothing was run. Reload the page and look at the card again.')
        if assertion is not NOT_GIVEN:
            return {'method': 'passkey', 'passkey': self.signed_by(assertion, wanted)['fingerprint']}
        if required:
            raise Refused('passkey_needed', 'Approving needs your passkey. Nothing was run and the card still waits.')
        if digest is NOT_GIVEN:
            raise Refused('not_shown', 'The approval does not say which change was shown. Nothing was run. Reload the page.')
        return {'method': 'button'}

    # the setting "Require passkey": anyone on the socket may switch it on, only an enrolled passkey switches it off

    def requirement_options(self):
        """A fresh challenge for one thing only: no longer requiring a passkey. A newer one replaces it."""
        with self.deciding:
            if not passkey_required(self.paths):
                raise Refused('already', 'No passkey is required now.')
            now, passkeys = int(self.now()), self.need_passkey()
            self.offer = {'v': 1, 'purpose': 'linko cloud approver: stop requiring a passkey for approvals', 'id': secrets.token_hex(16),
                          'origin': self.config['origin'], 'require_passkey': False, 'created_at': now, 'expires_at': now + SETTING_SECONDS}
            return {'id': self.offer['id'], 'public_key': self.signing(self.offer, passkeys)}

    def requirement(self, required, id=None, assertion=None):
        if type(required) is not bool:
            raise Refused('invalid', 'required is true or false')
        with self.deciding:  # an approval is decided wholly before or wholly after the change
            facts = {'method': 'button'}
            if required == passkey_required(self.paths):
                return {'required': required}
            if required:
                if not self.passkeys():
                    raise Refused('no_passkey', f'Enrol a passkey first; it stays off until then. Next step, in a terminal on Main: {COMMAND} enrol')
            else:
                offer, self.offer = self.offer, None  # used up, whatever comes of it
                if assertion is None:
                    raise Refused('passkey_needed', 'Switching this off needs your passkey. Nothing was changed.')
                if not offer or offer['id'] != id or not offer['created_at'] <= self.now() < offer['expires_at']:
                    raise Refused('expired', 'This confirmation is used up or too old. Nothing was changed; try again.')
                facts = {'method': 'passkey', 'passkey': self.signed_by(assertion, challenge(offer))['fingerprint']}
            try:
                self.audit('require_passkey', required=True, on=required, **facts)
            except OSError:
                raise Refused('audit', 'The root audit log could not be written, so nothing was changed.') from None
            save_requirement(self.paths, required)
        return {'required': required}

    def planner(self, api):
        return operations.Planner(api, risk, dns_rules, self.guests, read_json(self.paths.targets, {}), urlsplit(self.config['origin']).hostname)

    # requests

    def dispatch(self, request, connection=None):
        """The reply to one parsed request. Errors never carry details of an unexpected failure."""
        action = request.get('action') if isinstance(request, dict) else None
        try:
            if not isinstance(request, dict) or set(request) != {'action', 'args'} or not isinstance(action, str) or action not in ACTIONS:
                raise Refused('invalid', 'a request is exactly {"action": one of ' + ', '.join(ACTIONS) + ', "args": {...}}')
            needed, optional = ACTIONS[action]
            args = request['args']
            if not isinstance(args, dict) or not set(needed) <= set(args) or set(args) - {*needed, *optional}:
                raise Refused('invalid', f'{action} takes {", ".join((*needed, *(f"[{o}]" for o in optional))) or "no arguments"}')
            if action == 'group':
                return {'ok': True, 'action': action, 'result': self.group(connection, **args)}
            return {'ok': True, 'action': action, 'result': getattr(self, action)(**args)}
        except Refused as reason:
            code, text = reason.code, str(reason)
        except webauthn.Rejected as reason:
            code, text = reason.code, f'Not approved: {reason}.'
        except cloud.Offline:
            code, text = 'unreachable', 'Tailscale or Cloudflare could not be reached or is having trouble. Nothing was changed.'
        except Exception as error:
            code, text = 'internal', f'Internal error ({type(error).__name__}).'
        if action not in ('status', 'card', 'list', 'operations'):
            given = request.get('args') if isinstance(request, dict) else None
            plan = given.get('plan_id') if isinstance(given, dict) else None
            self.audit('refused', action=action if isinstance(action, str) and action in ACTIONS else '?', code=code,
                       **({'plan': plan} if isinstance(plan, str) and PLAN_ID.fullmatch(plan) else {}))
        return {'ok': False, 'code': code, 'error': text}

    def status(self):
        window = read_json(self.paths.window)
        passkeys = [{k: p[k] for k in ('fingerprint', 'label', 'created_at')} for p in self.passkeys()]
        candidate = read_json(self.paths.candidate) or {}
        try:
            setting = 'on' if passkey_required(self.paths) else 'off'
        except Refused:
            setting = 'damaged'
        return {'protocol': PROTOCOL, 'version': self.version, 'origin': self.config['origin'], 'rp_id': self.config['rp_id'],
                'keys': {s: cloud.saved(s) is not None for s in cloud.SERVICES}, 'passkey_setting': setting, 'passkeys': passkeys,
                'enrolment': {'open': bool(window and self.now() < window['expires_at']), 'offered': candidate.get('fingerprint')},
                'targets': sorted(read_json(self.paths.targets, {})), 'pending': sum(self.status_of(p) == 'pending' for p in self.plans()),
                'next_step': f'{COMMAND} passkey-off' if setting == 'damaged' else f'{COMMAND} enrol' if setting == 'on' and not passkeys else ''}

    def operations(self):
        return operations.describe()

    def call(self, service, method, path, body=None, body_base64=None, content_type=None):
        """What needs no approval: reads, testing a policy, and exactly the ordinary changes of the key tool, by its own code."""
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

    def propose(self, operation, args):
        self.need_way()
        return self.plan(operation, args)

    def group(self, connection, job_id, spec):
        self.need_way()
        if connection is None or not isinstance(job_id, str) or not PLAN_ID.fullmatch(job_id):
            raise Refused('invalid', 'A live manager job is required.')
        details = groups.build(self.planner(operations.Api(cloud)), spec, operations)
        if sum(len(canonical(details[k])) for k in ('summary', 'steps', 'diff', 'warnings')) > MAX_SHOWN:
            raise Refused('too_large', 'Cannot show this plan completely.')
        now, plan_id = int(self.now()), secrets.token_hex(16)
        plan = {'v': 2, 'purpose': 'linko cloud approver: approve all in order', 'kind': 'group', 'id': plan_id,
                'origin': self.config['origin'], 'job_id': job_id, 'operation': 'group', 'spec': spec, **details,
                'undo_of': None, 'created_at': now, 'expires_at': now + groups.SECONDS}
        with self.planning:
            self.prune()
            if len(self.jobs) >= 3 or sum(self.status_of(p) == 'pending' for p in self.plans()) >= MAX_PENDING:
                raise Refused('busy', 'Too many pending approvals.')
            write_file(self.file(plan_id, 'json'), canonical(plan))
            self.jobs[plan_id] = groups.Job(connection)
        self.audit('proposed', plan=plan_id, operation='group', job=job_id, digest=challenge(plan).hex())
        return self.show(plan)

    def watch(self, plan_id):
        job, plan = self.jobs[plan_id], self.load(plan_id)
        try:
            while self.status_of(plan) in ('pending', 'running') and job.check():
                time.sleep(0.5)
        finally:
            job.closed = True
            self.jobs.pop(plan_id, None)
            self.audit('job_end', plan=plan_id, status=self.status_of(plan))

    def undo(self, plan_id, step=None):
        self.need_way()
        plan = self.load(plan_id)
        status, record = self.status_of(plan), read_json(self.file(plan_id, 'undo'))
        if plan['kind'] == 'group':
            if (status not in ('done', 'partial', 'unknown') or not record or type(step) is not int
                    or str(step) not in record['inverses'] or step > record['completed']):
                raise Refused('cannot_undo', 'Choose a completed reversible step.')
            inverse = record['inverses'][str(step)]
            return self.plan(inverse['operation'], inverse['args'], plan_id,
                             f' Restore the backup for step {step}. Later changes to this target will also be replaced.', step)
        if status not in ('done', 'unknown') or not record:
            raise Refused('cannot_undo', 'This change was not made, so there is nothing to undo.')
        if record['status'] == 'undone':
            raise Refused('cannot_undo', 'This change was already undone.')
        inverse = record['inverse']
        if not inverse:
            raise Refused('cannot_undo', plan['undo_text'])
        if 'id_arg' in inverse:
            raise Refused('cannot_undo', 'It is not known whether and under which id this was created. Look in the website, then ask to delete it.')
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(plan['created_at']))
        return self.plan(inverse['operation'], inverse['args'], plan_id, f' This undoes the change of {when}; anything changed in the same place since then is '
                                                                        'replaced too.')

    def plan(self, operation, args, undo_of=None, more='', undo_step=None):
        with self.planning:
            self.prune()
            if sum(self.status_of(p) == 'pending' for p in self.plans()) >= MAX_PENDING:
                raise Refused('too_many', f'{MAX_PENDING} changes already wait for a decision. Decide those first; they expire after {PLAN_SECONDS // 60} minutes.')
        draft = self.planner(operations.Api(cloud)).draft(operation, args, undo=undo_of is not None)
        if len(draft.summary) + len(draft.diff) + sum(map(len, draft.warnings)) > MAX_SHOWN:
            raise Refused('too_large', 'This change is too large to show completely, so it is refused. Make it in smaller steps or on the website.')
        now = int(self.now())
        plan = {'v': 1, 'purpose': 'linko cloud approver: approve this change', 'id': secrets.token_hex(16), 'origin': self.config['origin'],
                'service': 'tailscale' if operation.startswith('tailscale_') else 'cloudflare', 'operation': operation, 'args': args, 'kind': draft.kind,
                'previous': draft.previous, 'request': draft.send, 'summary': draft.summary + more, 'diff': draft.diff, 'warnings': draft.warnings,
                'undoable': draft.undoable, 'undo_text': draft.undo_text, 'inverse': draft.inverse, 'undo_of': undo_of,
                'created_at': now, 'expires_at': now + PLAN_SECONDS}
        if undo_step:
            plan['undo_step'] = undo_step
        plan = json.loads(canonical(plan))
        with self.planning:
            if sum(self.status_of(p) == 'pending' for p in self.plans()) >= MAX_PENDING:
                raise Refused('too_many', f'{MAX_PENDING} changes already wait for a decision. Decide those first.')
            write_file(self.file(plan['id'], 'json'), canonical(plan))
        self.audit('proposed', plan=plan['id'], operation=operation, undo_of=undo_of)
        return self.show(plan)

    def show(self, plan, short=False):
        """What the app may see: the texts, never the arguments, the previous state or the request."""
        names = ('id', 'service', 'operation', 'summary', 'warnings', 'undoable', 'undo_text', 'undo_of', 'created_at', 'expires_at')
        status, result = self.status_of(plan), read_json(self.file(plan['id'], 'result'))
        claim = read_json(self.file(plan['id'], 'claim')) or {}
        card = {**{k: plan[k] for k in names}, 'status': status, 'result': result,
                'undo_status': (read_json(self.file(plan['id'], 'undo')) or {}).get('status', 'none'),
                'approved_by': {k: claim[k] for k in ('method', 'passkey') if k in claim}}
        if plan['kind'] == 'group':
            record = read_json(self.file(plan['id'], 'undo')) or {}
            card['steps'] = plan['steps']
            card['rollback'] = sorted(int(k) for k in record.get('inverses', {}) if int(k) <= record['completed'])
        if short:
            return card
        card['diff'] = plan['diff']
        if status == 'pending':
            card['digest'] = challenge(plan).hex()
            with contextlib.suppress(Refused):  # a damaged setting: the card is shown, and approving it says what is wrong
                if passkey_required(self.paths):
                    card['public_key'] = self.signing(plan, self.passkeys())
        return card

    def signing(self, what, passkeys):
        """Options for navigator.credentials.get(): a signature over exactly `what`."""
        return {'challenge': webauthn.b64(challenge(what)), 'rpId': self.config['rp_id'], 'userVerification': 'required',
                'allowCredentials': [{'type': 'public-key', 'id': p['id']} for p in passkeys],
                'timeout': max(1, int(what['expires_at'] - self.now())) * 1000}

    def card(self, plan_id):
        return self.show(self.load(plan_id))

    def list(self):
        return {'cards': [self.show(p, short=True) for p in self.plans()[-30:]]}

    def need_pending(self, plan):
        status = self.status_of(plan)
        if status == 'expired':
            raise Refused('expired', f'This card is older than {(plan["expires_at"] - plan["created_at"]) // 60} minutes. Ask for a new one.')
        if status != 'pending':
            raise Refused('used', f'This change was already decided ({status}). It is never run twice.' + (f' {self.UNKNOWN}' if status == 'unknown' else ''))

    def claim(self, plan, decision, **facts):
        try:
            create_file(self.file(plan['id'], 'claim'), json.dumps({'decision': decision, 'at': int(self.now()), **facts}))
        except FileExistsError:
            raise Refused('used', 'This change was already decided. It is never run twice.') from None
        self.audit(decision, plan=plan['id'], operation=plan['operation'], **facts)

    def decline(self, plan_id):
        plan = self.load(plan_id)
        self.need_pending(plan)
        self.claim(plan, 'declined')
        return self.show(plan)

    def approve(self, plan_id, assertion=NOT_GIVEN, digest=NOT_GIVEN):
        """Checks that the owner approved the stored plan, marks the plan as used, then runs exactly that plan."""
        if not self.applying.acquire(timeout=1):
            raise Refused('busy', 'Another change is running. This card still waits: approve it again in a moment.')
        try:
            plan = self.load(plan_id)
            with self.deciding:
                self.need_pending(plan)
                facts = self.consent(plan, assertion, digest)
                self.need_pending(plan)
                self.running.add(plan['id'])
                try:
                    self.claim(plan, 'approved', **facts)
                except BaseException:
                    self.running.discard(plan['id'])
                    raise
            try:
                if plan['kind'] == 'group':
                    groups.execute(self, plan, operations, write_file, canonical)
                else:
                    self.execute(plan)
            finally:
                self.running.discard(plan['id'])
            return self.show(plan)
        finally:
            self.applying.release()

    def execute(self, plan):
        """Re-reads the live state, saves the way back, sends the one stored request."""
        api, undo_file = operations.Api(cloud), self.file(plan['id'], 'undo')
        try:
            now = self.planner(api).draft(plan['operation'], plan['args'], undo=plan['undo_of'] is not None, recheck=True)
            if canonical(now.previous) != canonical(plan['previous']) or canonical(now.send) != canonical(plan['request']):
                raise Refused('changed', 'It changed since this card was made. Ask for a new card.')
            record = {'status': 'unknown', 'inverse': plan['inverse'], 'progress': {}}
            write_file(undo_file, json.dumps(record))
        except Refused as reason:
            return self.finish(plan, 'refused', f'Nothing was sent. {reason}', reason.code)
        except cloud.Offline:
            return self.finish(plan, 'refused', 'Nothing was sent: the present state could not be read again.', 'unreachable')
        except Exception as error:
            return self.finish(plan, 'refused', f'Nothing was sent: internal error ({type(error).__name__}).', 'internal')
        try:
            if plan['kind'] == 'auth_key':
                return self.join(api, plan, record)
            answer = api.write(plan['service'], plan['request'])
        except Refused as reason:
            undo_file.unlink(missing_ok=True)
            return self.finish(plan, 'failed', str(reason), reason.code)
        except Exception:  # Unknown, or anything unexpected once the request may be out
            return self.finish(plan, 'unknown', self.UNKNOWN, 'unknown_outcome')
        created = self.settle(plan, record, answer)
        with contextlib.suppress(OSError):
            write_file(undo_file, json.dumps(record))
            if plan['undo_of'] and (first := read_json(self.file(plan['undo_of'], 'undo'))):
                if plan.get('undo_step'):
                    first['inverses'].pop(str(plan['undo_step']), None)
                if not first.get('inverses'):
                    first['status'] = 'undone'
                write_file(self.file(plan['undo_of'], 'undo'), json.dumps(first))
        return self.finish(plan, 'done', 'Done.' + (f' New id: {created}.' if created else ''), created_id=created)

    @staticmethod
    def settle(plan, record, answer):
        """Completes the way back with the id of what was created; returns that id."""
        inverse, created = record['inverse'], None
        if inverse and 'id_arg' in inverse:
            if inverse.get('id_from') == 'new_rule':
                known = {r['id'] for r in plan['previous']['rules']}
                new = [r.get('id') for r in answer.get('rules') or [] if isinstance(r, dict) and r.get('id') not in known]
                created = new[0] if len(new) == 1 else None
            else:
                created = answer.get('id')
            if not isinstance(created, str) or not re.fullmatch('[0-9a-f-]{32,36}', created):
                return None  # stays unknown: undo then asks to look first
            record['inverse'] = {'operation': inverse['operation'], 'args': inverse['args'] | {inverse['id_arg']: created}}
        record['status'] = 'available' if inverse else 'none'
        return created

    def join(self, api, plan, record):
        """Creates the key, gives it to the VM, and revokes it at once when joining fails. The key itself goes nowhere else."""
        target, tag = plan['previous']['target'], plan['previous']['tag']
        answer = api.write('tailscale', plan['request'])  # Refused and Unknown are handled by execute
        key, key_id, expires = answer.get('key'), answer.get('id'), answer.get('expires')
        if not isinstance(expires, str) or not re.fullmatch('[0-9T:.Z+-]{10,40}', expires):
            expires = time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(self.now() + json.loads(plan['request']['body'])['expirySeconds']))
        known = isinstance(key_id, str) and re.fullmatch('[A-Za-z0-9]{1,64}', key_id)
        joined = False
        if known and isinstance(key, str) and key:
            api.secrets.append(key)
            with contextlib.suppress(Exception):
                write_file(self.file(plan['id'], 'undo'), json.dumps(record | {'progress': {'key_id': key_id}}))
                joined = self.guests.join(target, key)
        del answer, key
        facts = {'id': key_id if known else None, 'tag': tag, 'expires': expires, 'target': plan['args']['target'], 'outcome': 'joined' if joined else 'failed'}
        with contextlib.suppress(OSError):
            write_file(self.file(plan['id'], 'undo'), json.dumps(record | {'status': 'none', 'progress': {'key_id': facts['id']}}))
        if joined:
            return self.finish(plan, 'done', f'The VM {operations.quote(target["domain"])} joined the tailnet as {tag}. Its key (id {key_id}) is used up.', key=facts)
        revoked = bool(known) and self.revoke(api, key_id)
        facts['revoked'] = revoked
        return self.finish(plan, 'failed', 'The VM did not join. ' + (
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

    # enrolment: the socket can only offer a passkey while the owner's terminal waits for one

    def open_window(self):
        window = read_json(self.paths.window)
        if not window or not self.now() < window['expires_at']:
            raise Refused('enrolment_closed', f'No enrolment is open. Next step, in a terminal on Main: {COMMAND} enrol')
        if self.paths.candidate.exists():
            raise Refused('enrolment_used', 'A passkey was already offered. Compare its fingerprint in the terminal; if it is not yours, answer no and start again.')
        return window

    def enrol_options(self):
        window = self.open_window()
        user = hashlib.sha256(f'linko-cloud-approver {self.config["rp_id"]}'.encode()).digest()
        return {'public_key': {
            'challenge': window['challenge'], 'rp': {'id': self.config['rp_id'], 'name': 'Bot Boss approvals'},
            'user': {'id': webauthn.b64(user), 'name': 'owner', 'displayName': 'Bot Boss owner'}, 'pubKeyCredParams': [{'type': 'public-key', 'alg': -7}],
            'authenticatorSelection': {'userVerification': 'required', 'residentKey': 'preferred'}, 'attestation': 'none',
            'excludeCredentials': [{'type': 'public-key', 'id': p['id']} for p in self.passkeys()],
            'timeout': max(1, int(window['expires_at'] - self.now())) * 1000}}

    def enrol_register(self, credential):
        with self.enrolling:
            window = self.open_window()
            found = webauthn.registration(credential, webauthn.unb64(window['challenge'], 'challenge', 32), self.config['origin'], self.config['rp_id'])
            if any(p['id'] == found['id'] for p in self.passkeys()):
                raise Refused('enrolment_used', 'This passkey is already enrolled.')
            create_file(self.paths.candidate, json.dumps(found | {'window': window['id']}))
        self.audit('enrol_offered', passkey=found['fingerprint'])
        return {'fingerprint': found['fingerprint'], 'next_step': 'Compare this fingerprint with the terminal and confirm there. Until then it does not count.'}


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
        return self

    def serve_forever(self):
        while not self.closed:
            try:
                connection, _ = self.sock.accept()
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
                if self.peer(connection) != self.uid:  # never parsed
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
                    reply = self.approver.dispatch(request, connection)
                connection.settimeout(SEND_SECONDS)
                watch = reply.get('ok') and reply['action'] == 'group'
                try:
                    connection.sendall((json.dumps(reply) + '\n').encode())
                finally:
                    if watch:
                        self.approver.watch(reply['result']['id'])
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
    webauthn.self_test()
    approver = Approver(paths)
    server = Server(approver, paths.socket, approver.config['uid']).bind()
    signal.signal(signal.SIGTERM, lambda *_: server.close())
    print('cloud approver: ready', file=sys.stderr, flush=True)
    server.serve_forever()
    approver.applying.acquire(timeout=200)  # let a running change finish and be written down


# -- root commands -----------------------------------------------------------------------------------------------------

UNIT_TEXT = f"""[Unit]
Description=Linko Bot Boss cloud approver (Tailscale and Cloudflare changes the owner approves)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={PYTHON} -I /usr/local/lib/linko-cloud-approver/cloud_approver.py serve
Restart=on-failure
RestartSec=5
TimeoutStopSec=240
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


def check_origin(text, rp_id=None):
    """(origin, rp id) as a browser reports them."""
    found = re.fullmatch(r'https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::([0-9]{1,5}))?/?', (text or '').lower())
    if not found or re.fullmatch(r'[0-9.]+', found[1]):
        raise SystemExit('--origin must be the exact https address of Bot Boss, such as https://HOSTNAME.TAILNET.ts.net:8787')
    host, port = found[1], found[2]
    rp_id = (rp_id or host).lower()
    if '.' not in rp_id or not (host == rp_id or host.endswith('.' + rp_id)):
        raise SystemExit('--rp-id must be the host name of --origin or a parent of it')
    return f'https://{host}' + (f':{int(port)}' if port and int(port) != 443 else ''), rp_id


class Installer:
    """Writes only what differs; every replaced file is first copied to the backup folder."""

    def __init__(self, paths, output=print):
        self.paths, self.output, self.changed = paths, output, []
        self.saved = paths.backup / time.strftime('%Y%m%d-%H%M%S')

    def folder(self, path, mode=0o755):
        if not path.is_dir():
            path.mkdir(parents=True, mode=mode)
            os.chmod(path, mode)
        if os.path.realpath(path) != os.path.realpath(path.parent) + '/' + path.name:
            raise SystemExit(f'{path} is a link: refusing')

    def put(self, path, data, mode):
        self.folder(path.parent)
        data = data if isinstance(data, bytes) else data.encode()
        if path.is_symlink():
            raise SystemExit(f'{path} is a link: refusing')
        if path.exists():
            if path.read_bytes() == data and path.stat().st_mode & 0o7777 == mode:
                return
            self.paths.backup.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy = self.saved / str(path).lstrip('/')
            copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, copy)
        write_file(path, data, mode)
        if os.geteuid() == 0:
            os.chown(path, 0, 0)
        self.changed.append(path)


def keep_requirement(paths, output=print):
    """Before new code is in place: the value stays. Without one, passkeys enrolled by an earlier version stay required."""
    if os.path.lexists(paths.requirement):
        return
    try:
        required = json.loads(paths.passkeys.read_text()) != []
    except FileNotFoundError:
        required = False
    except (OSError, ValueError):
        required = True  # there is a list, but it cannot be read
    save_requirement(paths, required)
    if required:
        output('Passkeys are enrolled here, so every approval keeps needing one ("Require passkey" is on).')


def setting_text(paths):
    try:
        return 'on: every approval needs a passkey' if passkey_required(paths) else 'off: pressing Approve in the signed-in chat is enough'
    except Refused:
        return f'DAMAGED: nothing can be approved until you run {COMMAND} passkey-off'


def install(paths, origin=None, rp_id=None, user=None, checkout=None, run=subprocess.run, output=print):
    repo = HERE.parent
    if any(not (repo / source).is_file() for source in SOURCES.values()):
        raise SystemExit('run install from the Bot Boss checkout: sudo python3 scripts/cloud_approver.py install')
    try:
        webauthn.self_test()
    except webauthn.Rejected as problem:
        raise SystemExit(f'install stopped, nothing was changed: {problem}') from None
    before = read_json(paths.config, {})
    if origin:
        origin, rp_id = check_origin(origin, rp_id)
    elif before:
        origin, rp_id = before['origin'], before['rp_id']
    else:
        raise SystemExit('the first install needs --origin, the exact address of Bot Boss: https://HOSTNAME.TAILNET.ts.net:8787')
    try:
        account = pwd.getpwnam(user) if user else pwd.getpwuid(before['uid'] if before else os.lstat(checkout or repo).st_uid)
    except KeyError:
        raise SystemExit('unknown app user: pass --user') from None
    if account.pw_uid == 0:
        raise SystemExit('the app user must not be root; pass --user')
    installer = Installer(paths, output)
    installer.folder(paths.config_dir.parent)
    for folder in (paths.config_dir, paths.state, paths.log.parent, paths.store):
        installer.folder(folder, 0o700)  # an empty key folder changes nothing for the key tool; the unit needs it to exist
    keep_requirement(paths, output)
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
    if before and before['rp_id'] != rp_id and read_json(paths.passkeys):
        output('WARNING: the site of the passkeys changed: enrolled passkeys no longer work. Remove them and enrol again.')
    installer.put(paths.config, json.dumps({'user': account.pw_name, 'uid': account.pw_uid, 'origin': origin, 'rp_id': rp_id}, indent=1), 0o600)
    installer.put(paths.unit, UNIT_TEXT, 0o644)
    if (read_json(paths.manifest) or {}).get('files') != hashes:
        installer.put(paths.manifest, json.dumps({'installed_at': int(time.time()), 'files': hashes}, indent=1), 0o644)
    if paths.real:
        for argv in (['daemon-reload'], ['enable', UNIT_NAME], ['restart' if installer.changed else 'start', UNIT_NAME]):
            run([SYSTEMCTL, *argv], check=True, timeout=300)
    output(f'{"Installed" if installer.changed else "Already up to date"}: {paths.lib}, app user {account.pw_name}, address {origin}, site {rp_id}.')
    if installer.saved.exists():
        output(f'Replaced files were saved in {installer.saved}')
    output(f'Require passkey is {setting_text(paths)}.')
    if not read_json(paths.passkeys):
        output(f'No passkey is enrolled. To require one for every approval: {COMMAND} enrol, then switch on Require passkey in Settings.')
    return installer.changed


def uninstall(paths, purge=False, run=subprocess.run, output=print):
    if paths.real:
        run([SYSTEMCTL, 'disable', '--now', UNIT_NAME], timeout=300)
    for path in (paths.unit, paths.command, paths.socket):
        path.unlink(missing_ok=True)
    for folder in (paths.lib, *((paths.config_dir, paths.state, paths.log.parent) if purge else ())):
        shutil.rmtree(folder, ignore_errors=True)
    if paths.real:
        run([SYSTEMCTL, 'daemon-reload'], timeout=60)
    output('The cloud approver is removed. The key tool (cloud-keys, linko-cloudflare, linko-tailscale) and the keys stay' + (
        '.' if purge else f'; so do passkeys, "Require passkey", saved undo states and the log (add --purge to remove {paths.config_dir}, {paths.state}, {paths.log.parent}).'))
    if paths.backup.is_dir():
        output(f'Files replaced by install, including an earlier key tool: {paths.backup}')


def terminal():
    return sys.stdin.isatty() and sys.stdout.isatty()


def enrol(paths, label='', ask=input, tty=terminal, output=print, wait=time.sleep, now=time.time, run=subprocess.run):
    """The only way a passkey starts to count: a person at a root terminal compares and confirms."""
    if not tty():
        raise SystemExit('enrol needs a real terminal with a person in front of it.')
    config, known = read_json(paths.config), read_json(paths.passkeys, [])
    if not config:
        raise SystemExit('not installed yet')
    if paths.real and run([SYSTEMCTL, 'is-active', '--quiet', UNIT_NAME], timeout=30).returncode:
        raise SystemExit(f'The service does not run. Look at: systemctl status {UNIT_NAME}')
    if len(known) >= MAX_PASSKEYS:
        raise SystemExit(f'{MAX_PASSKEYS} passkeys are enrolled; remove one first')
    label = plain(label or 'passkey')[:60]
    window = {'id': secrets.token_hex(16), 'challenge': webauthn.b64(secrets.token_bytes(32)), 'expires_at': int(now()) + ENROL_SECONDS}
    paths.candidate.unlink(missing_ok=True)
    write_file(paths.window, json.dumps(window))
    try:
        output(f'For the next {ENROL_SECONDS // 60} minutes one new passkey can be offered.\nOpen {config["origin"]} and add the passkey there. Waiting... (Ctrl+C stops)')
        while not (found := read_json(paths.candidate)) or found.get('window') != window['id']:
            if now() >= window['expires_at']:
                raise SystemExit('No passkey was offered in time. Nothing was changed.')
            wait(0.5)
        output(f'\nA passkey was offered. Its fingerprint:\n\n    {found["fingerprint"]}\n')
        answer = ask('Does the browser show exactly the same fingerprint, and did YOU just create it? Type yes to accept: ')
        if answer.strip().lower() != 'yes':
            raise SystemExit('Not accepted. Nothing was changed.')
        if now() >= window['expires_at']:
            raise SystemExit('Too late: the time for enrolling is over. Nothing was changed. Start again.')
        write_file(paths.passkeys, json.dumps([*known, {**{k: found[k] for k in ('id', 'point', 'sign_count', 'fingerprint')}, 'label': label,
                                                        'created_at': int(now())}], indent=1))
        output(f'Enrolled: {found["fingerprint"]} ({label}). Require passkey is {setting_text(paths)}.')
    except (KeyboardInterrupt, EOFError):
        raise SystemExit('\nStopped. Nothing was changed.') from None
    finally:
        paths.window.unlink(missing_ok=True)
        paths.candidate.unlink(missing_ok=True)


def list_passkeys(paths, output=print):
    found = read_json(paths.passkeys, [])
    for p in found:
        output(f'{p["fingerprint"]}  {p["label"]}  since {time.strftime("%Y-%m-%d", time.localtime(p["created_at"]))}')
    if not found:
        output(f'No passkey is enrolled. To add one: {COMMAND} enrol')


def remove_passkey(paths, fingerprint, output=print):
    found, wanted = read_json(paths.passkeys, []), fingerprint.replace(' ', '').lower()
    left = [p for p in found if p['fingerprint'].replace(' ', '') != wanted]
    if len(left) == len(found):
        raise SystemExit('No enrolled passkey has this fingerprint; see: passkeys')
    write_file(paths.passkeys, json.dumps(left, indent=1))
    output(f'Removed; it can no longer approve anything. {len(left)} left. Require passkey is {setting_text(paths)}.')
    if not left:
        output(f'Removing passkeys does not change that setting. If it is on, enrol another ({COMMAND} enrol) or switch it off ({COMMAND} passkey-off).')


def reset_requirement(paths, output=print):
    """Root's way out when every passkey is lost or the saved value is damaged."""
    if not paths.config.exists():
        raise SystemExit('not installed yet')
    try:
        write_log(paths.log, 'require_passkey', {'on': False, 'method': 'root terminal'})
    except OSError:
        raise SystemExit(f'{paths.log} could not be written. Nothing was changed.') from None
    save_requirement(paths, False)
    output(f'Require passkey is {setting_text(paths)}.')


def list_targets(paths, output=print):
    found = read_json(paths.targets, {})
    for name, t in sorted(found.items()):
        output(f'{name}  VM {t["domain"]}  {t["uuid"]}')
    if not found:
        output(f'The target list is empty: no VM can be joined. Add one: {COMMAND} target-add NAME VM')


def add_target(paths, name, domain, connect=Libvirt, output=print):
    if not re.fullmatch('[a-z0-9][a-z0-9-]{0,40}', name) or not re.fullmatch('[A-Za-z0-9_.+-]{1,100}', domain):
        raise SystemExit('NAME: small letters, digits and - ; VM: the name virsh list shows')
    found = read_json(paths.targets, {})
    if name in found or len(found) >= MAX_TARGETS:
        raise SystemExit('This target exists already, or the list is full: remove one first')
    try:
        link = connect()
    except ImportError:
        raise SystemExit('The package python3-libvirt is missing: sudo apt install python3-libvirt') from None
    except Exception:
        raise SystemExit('libvirt does not answer on this machine') from None
    try:
        uuid = str(link.find(domain))
    except Exception:
        raise SystemExit(f'libvirt has no VM named {domain}') from None
    finally:
        link.close()
    write_file(paths.targets, json.dumps(found | {name: {'domain': domain, 'uuid': uuid}}, indent=1))
    output(f'Added: {name} is the VM {domain} ({uuid}).')


def remove_target(paths, name, output=print):
    found = read_json(paths.targets, {})
    if name not in found:
        raise SystemExit('There is no such target')
    del found[name]
    write_file(paths.targets, json.dumps(found, indent=1))
    output('Removed.')


def show_status(paths, run=subprocess.run, output=print):
    config, manifest = read_json(paths.config, {}), read_json(paths.manifest, {})
    if not manifest:
        raise SystemExit('The cloud approver is not installed.')
    active = run([SYSTEMCTL, 'is-active', UNIT_NAME], capture_output=True, text=True, timeout=30).stdout.strip() if paths.real else 'not checked'
    output(f'Service: {active}. Address: {config.get("origin")}. Site: {config.get("rp_id")}. App user: {config.get("user")}.')
    output(f'Installed {time.strftime("%Y-%m-%d %H:%M", time.localtime(manifest["installed_at"]))}:')
    installed = {source: paths.lib / name for name, source in SOURCES.items()} | {source: paths.tool / name for name, (source, _) in TOOL.items()}
    for source, digest in manifest['files'].items():
        path = installed.get(source)
        same = path and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest
        output(f'  {source} {digest[:16]}{"" if same else "  CHANGED since it was installed"}')
    output(f'Require passkey is {setting_text(paths)}.')
    list_passkeys(paths, output)
    list_targets(paths, output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', default='/', help=argparse.SUPPRESS)  # tests: everything under a temporary folder
    parser.add_argument('--version', action='version', version=VERSION)
    commands = parser.add_subparsers(dest='command', required=True)
    add = commands.add_parser('install')
    add.add_argument('--origin', help='exact https address of Bot Boss in the browser (kept on later installs)')
    add.add_argument('--rp-id', help='passkey site (default: the host name of --origin)')
    add.add_argument('--user', help="the app user (default: the checkout's owner)")
    commands.add_parser('uninstall').add_argument('--purge', action='store_true', help='also remove passkeys, saved undo states and the log')
    commands.add_parser('enrol').add_argument('--label', default='', help='a name for this passkey')
    commands.add_parser('passkey-remove').add_argument('fingerprint', nargs='+')
    target = commands.add_parser('target-add')
    target.add_argument('name')
    target.add_argument('vm')
    commands.add_parser('target-remove').add_argument('name')
    for name in ('status', 'passkeys', 'passkey-off', 'targets', 'serve'):
        commands.add_parser(name)
    args = parser.parse_args(argv)
    paths = Paths(args.root)
    if paths.real and os.geteuid() != 0:
        raise SystemExit('Only root may use this: put sudo in front.')
    os.umask(0o077)
    {'install': lambda: install(paths, args.origin, args.rp_id, args.user), 'uninstall': lambda: uninstall(paths, args.purge),
     'enrol': lambda: enrol(paths, args.label), 'passkeys': lambda: list_passkeys(paths),
     'passkey-remove': lambda: remove_passkey(paths, ' '.join(args.fingerprint)), 'passkey-off': lambda: reset_requirement(paths), 'targets': lambda: list_targets(paths),
     'target-add': lambda: add_target(paths, args.name, args.vm), 'target-remove': lambda: remove_target(paths, args.name),
     'status': lambda: show_status(paths), 'serve': lambda: serve(paths)}[args.command]()
    return 0


if __name__ == '__main__':
    sys.exit(main())
