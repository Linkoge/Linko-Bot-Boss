"""The app's side of the root host helper (scripts/host_helper.py; README "Root host helper").

The helper is installed once by the owner as root and listens on a unix socket only the app user may use. Checks run at
once (they only read). An action never runs from a request: it becomes a pending card in the chat it came from, with a
plain-English line, and runs only when the owner presses Approve (POST /api/host-helper/actions/ID/decision). Every
check, request, decision and result is an `events` row (kind host.*); the cards live in settings rows host_action:ID.

The manager gets one more tool action, host_helper, only where the helper is installed (extend_tool, like Autopilot's),
so the default manager tool stays byte for byte unchanged.
"""
import copy
import hashlib
import json
import os
import socket
import time
from pathlib import Path

from .cards import UNCLEAR, surplus
from .db import new_id

SOCKET_ENV, DIR_ENV = 'AI_MANAGER_HOST_HELPER_SOCKET', 'AI_MANAGER_HOST_HELPER_DIR'
DEFAULT_SOCKET, DEFAULT_DIR = '/run/linko-host-helper/helper.sock', '/usr/local/lib/linko-host-helper'
REPO = Path(__file__).resolve().parents[1]
INSTALL = f'sudo python3 {REPO}/scripts/host_helper.py install'
ACTION = 'host_helper'
PREFIX = 'host_action:'
KEEP = 40  # cards kept; older final ones are dropped (their events stay)
CHECK_SECONDS, ACTION_SECONDS = 60, 1300


def catalog():
    from scripts import host_helper  # standard library only; the same allowlist the root copy enforces
    return host_helper


def socket_path():
    return Path(os.getenv(SOCKET_ENV) or DEFAULT_SOCKET)


def install_dir():
    return Path(os.getenv(DIR_ENV) or DEFAULT_DIR)


def _sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def status():
    """installed / outdated (repo copy differs from the installed one) / reachable, and the one install command."""
    try:
        manifest = json.loads((install_dir() / 'manifest.json').read_text())
        files = manifest['files']
    except (OSError, ValueError, KeyError, TypeError):
        return {'installed': False, 'outdated': False, 'reachable': False, 'install_command': INSTALL}
    outdated = sorted(rel for rel, digest in files.items() if _sha(REPO / rel) != digest)
    return {'installed': True, 'outdated': bool(outdated), 'outdated_files': outdated,
            'installed_sha256': files.get('scripts/host_helper.py', ''), 'reachable': socket_path().is_socket(),
            'install_command': INSTALL}


def available():
    """The socket exists and this process may connect (only the app user may; an instance running as another user
    may not) and the allowlist module is visible here."""
    path = socket_path()
    if not (path.is_socket() and os.access(path, os.W_OK)):
        return False
    try:
        catalog()
    except ImportError:
        return False
    return True


def call(action, args, timeout=CHECK_SECONDS):
    """One request to the helper; its JSON reply. ValueError when it cannot be reached."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(str(socket_path()))
            try:
                conn.sendall((json.dumps({'action': action, 'args': args}) + '\n').encode())
            except (BrokenPipeError, ConnectionResetError):
                pass  # the helper answered early (a refusal) and closed: its reply is still readable below
            data = b''
            while not data.endswith(b'\n'):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError as error:
        raise ValueError(f'The host helper is not reachable ({error.strerror or error}); install it with: {INSTALL}') from None
    try:
        return json.loads(data.decode())
    except ValueError:
        raise ValueError('The host helper gave no answer') from None


def extend_tool(tool):
    """The manager tool where the helper is installed: one more action. Elsewhere the tool is unchanged."""
    helper = catalog()
    tool = copy.deepcopy(tool)
    properties = tool['inputSchema']['properties']
    properties['action']['enum'] = [*properties['action']['enum'], ACTION]
    properties['host'] = {'type': 'object', 'description': (
        'host_helper: {op: check|propose|list, name, args}. check runs a read-only host check now: '
        + ', '.join(helper.CHECKS) + '. propose puts a fixed root repair on an Approve card in this chat (it runs only '
        'when the owner approves): ' + ', '.join(helper.ACTIONS) + '. args per name in context host_helper. '
        'list shows the cards.')}
    tool['description'] += (' A root host helper is installed: host_helper runs fixed host checks and proposes fixed '
                            'repairs on owner Approve cards; never give the owner shell commands for those.')
    return tool


def context():
    """The manager's view: what exists, the argument rules and whether the installed copy is current."""
    helper = catalog()
    def rules(spec):
        return {k: list(v) if kind == 'enum' else v.pattern for k, (kind, v) in spec.items()}
    state = status()
    return {'installed': True, 'outdated': state['outdated'], 'reachable': state['reachable'],
            'checks': {k: rules(helper.CATALOG[k]['args']) for k in helper.CHECKS},
            'actions': {k: {'args': rules(helper.CATALOG[k]['args']), 'does': helper.CATALOG[k]['text']}
                        for k in helper.ACTIONS},
            'note': 'Propose a repair only after a check shows it is needed. The owner sees the plain line and '
                    'Approve/No; tell them in one sentence what it fixes.'
                    + (f' The installed helper is outdated; the owner reinstalls it with: {INSTALL}' if state['outdated'] else '')}


class HostHelper:
    def __init__(self, db, caller=call, *, record_result=None):
        self.db, self.call = db, caller
        self.record_result = record_result

    def _validate(self, name, args, kind):
        helper = catalog()
        try:
            name, args = helper.validate({'action': name, 'args': args if args is not None else {}})
        except helper.Refused as error:
            raise ValueError(str(error)) from None
        if helper.CATALOG[name]['kind'] != kind:
            raise ValueError(f'{name} is a host {helper.CATALOG[name]["kind"]}, not a host {kind}')
        return name, args

    def check(self, name, args=None, source='owner'):
        """Read-only: runs at once, no approval. Audited as host.check."""
        name, args = self._validate(name, args, 'check')
        try:
            reply = self.call(name, args, CHECK_SECONDS)
        except ValueError as error:
            reply = {'ok': False, 'error': str(error)}
        with self.db.transaction() as conn:
            self.db.event(conn, 'host.check', {'name': name, 'args': args, 'source': source, 'ok': reply.get('ok'),
                                               'error': reply.get('error', '')[:500]})
        return reply

    def propose(self, name, args, conversation_id, source='owner'):
        """A pending Approve card; nothing runs. Audited as host.requested."""
        name, args = self._validate(name, args, 'action')
        if not self.db.one('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)):
            raise ValueError('Select an existing conversation for the approval card')
        for card in self.list(conversation_id):
            if card['status'] == 'pending' and card['action'] == name and card['args'] == args:
                return {**card, 'note': 'Already waiting for the owner'}
        card = {'id': new_id(), 'action': name, 'args': args, 'description': catalog().describe(name, args),
                'conversation_id': conversation_id, 'source': source, 'status': 'pending', 'created_at': time.time()}
        with self.db.transaction() as conn:
            conn.execute('INSERT INTO settings(key,value) VALUES(?,?)', (PREFIX + card['id'], json.dumps(card)))
            self.db.event(conn, 'host.requested', {k: card[k] for k in ('id', 'action', 'args', 'source', 'conversation_id')})
        self._trim()
        return {**card, 'note': 'Shown to the owner as an Approve card; it runs only if they approve'}

    def list(self, conversation_id=None):
        rows = self.db.all("SELECT value FROM settings WHERE key LIKE 'host\\_action:%' ESCAPE '\\'")
        cards = sorted((json.loads(r['value']) for r in rows), key=lambda c: c['created_at'])
        return [c for c in cards if conversation_id is None or c['conversation_id'] == conversation_id]

    def _trim(self):
        for card in surplus(self.list(), KEEP):
            self.db.run('DELETE FROM settings WHERE key=?', (PREFIX + card['id'],))

    def _save(self, conn, card):
        conn.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(card), PREFIX + card['id']))

    def decide(self, card_id, approve):
        """The owner's Approve (runs the action through the helper) or No. Audited as host.approved/declined/result."""
        if not isinstance(approve, bool):
            raise ValueError('Choose Approve or No')
        with self.db.transaction() as conn:
            row = conn.execute('SELECT value FROM settings WHERE key=?', (PREFIX + str(card_id),)).fetchone()
            if not row:
                raise ValueError('Unknown host action')
            card = json.loads(row['value'])
            if card['status'] != 'pending':
                raise ValueError('This host action was already decided')
            card.update(status='running' if approve else 'declined', decided_at=time.time())
            self._save(conn, card)
            self.db.event(conn, 'host.approved' if approve else 'host.declined', {'id': card['id'], 'action': card['action'],
                                                                                 'args': card['args']})
        if not approve:
            return card
        unclear = False
        try:
            reply = self.call(card['action'], card['args'], ACTION_SECONDS)
            if not isinstance(reply, dict):
                raise TypeError('The host helper gave no clear answer')
        except ValueError as error:
            reply = {'ok': False, 'error': str(error)}
        except Exception as error:  # never leave an approved card running
            reply, unclear = {'ok': False, 'error': UNCLEAR + str(error)[:500]}, True
        result = reply.get('result') if isinstance(reply.get('result'), dict) else {}
        ok = bool(reply.get('ok')) and result.get('ok', True) is not False  # apply_instance_adapter reports its exit
        error = '' if ok else str(reply.get('error') or result.get('stderr') or result.get('stdout') or 'failed')
        card.update(status='unknown' if unclear else 'done' if ok else 'refused' if reply.get('refused') else 'failed', finished_at=time.time(),
                    result=reply.get('result'), error=error[-1000:])
        with self.db.transaction() as conn:
            self._save(conn, card)
            self.db.event(conn, 'host.result', {'id': card['id'], 'action': card['action'], 'status': card['status'],
                                                'error': card['error'][:500]})
            if self.record_result:
                self.record_result(conn, card)
        return card


async def manager_action(db, args, conversation_id, internal):
    """The manager's host_helper action: checks run now; proposals only from the owner's own message."""
    import asyncio
    host = args.get('host') or {}
    if not isinstance(host, dict):
        raise ValueError('host must be an object {op, name, args}')
    op, helper = host.get('op', 'check'), HostHelper(db)
    if op == 'list':
        return {'cards': helper.list(conversation_id)[-10:], 'status': status()}
    if op == 'check':
        return await asyncio.to_thread(helper.check, host.get('name', ''), host.get('args'), 'manager')
    if op == 'propose':
        if internal:
            raise ValueError('host_helper propose needs the owner\'s own message; report and wait')
        return helper.propose(host.get('name', ''), host.get('args'), conversation_id, 'manager')
    raise ValueError('host.op is check, propose or list')
