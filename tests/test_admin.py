"""Admin harness (ai_manager/admin_api.py): host allowlist, fixed ops without deletes, Main only, Approve gating, undo.

Every request goes to an in-process fake of the three APIs (FakeApis): the client checks the real https URL against the
allowlist first, then the test transport rewrites it to the fake server. Credentials are built at runtime (rule 10).
"""
import asyncio
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import sign_in

from ai_manager import admin_api, harness
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.web import create_app

TOKENS = {'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID': 'kid' + 'I' * 14,
          'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET': 'tskey-client-' + 'S' * 30,
          'AI_MANAGER_GITHUB_ADMIN_TOKEN': 'gh' + 'p_' + 'G' * 36,
          'AI_MANAGER_CLOUDFLARE_API_TOKEN': 'cf' + 'C' * 38}
ZONE, RULESET = 'a' * 32, 'b' * 32
KEY = 'ssh-ed25519 ' + 'A' * 68 + ' deploy@ci'


class FakeApis:
    """Tailscale, GitHub and Cloudflare in memory; records every request (method, path, authorized)."""

    def __init__(self):
        self.requests = []
        self.policy, self.etag = {'acls': [{'action': 'accept', 'src': ['*'], 'dst': ['*:*']}]}, 1
        self.keys, self.protection = [], None
        self.bearer_n, self.bearer, self.expires_in, self.token_requests = 0, None, 3600, []
        self.dns = [self.record('1', 'A', 'www.acme.dev', '1.2.3.4', proxied=True),
                    self.record('2', 'MX', 'acme.dev', 'mail.acme.dev', ttl=300, proxied=False, priority=10),
                    self.record('3', 'TXT', 'acme.dev', 'v=spf1 -all', ttl=300, proxied=False),
                    self.record('4', 'CAA', 'acme.dev', '0 issue "letsencrypt.org"', ttl=300, proxied=False)]
        self.rules = [{'id': 'c' * 32, 'description': 'old', 'expression': 'ip.src eq 1.2.3.4', 'action': 'block',
                       'enabled': True}]
        self.lock = threading.Lock()

    @staticmethod
    def record(n, kind, name, content, ttl=1, proxied=False, priority=None):
        return {'id': n * 32, 'type': kind, 'name': name, 'content': content, 'ttl': ttl, 'proxied': proxied,
                'priority': priority}

    def issue(self):
        self.bearer_n += 1
        self.bearer = f'tsbearer{self.bearer_n}' + 'B' * 24
        return self.bearer

    def handle(self, method, path, headers, body):
        with self.lock:
            if path == '/tailscale/api/v2/oauth/token':
                return self.token(method, headers, body)
            self.requests.append((method, path, headers.get('Authorization', '').startswith('Bearer ')))
            if path.startswith('/tailscale/') and headers.get('Authorization') != f'Bearer {self.bearer}':
                return 401, {}, {'message': f'invalid bearer {headers.get("Authorization")}'}
            return self.route(method, path, headers, body)

    def token(self, method, headers, body):
        self.token_requests.append((method, headers.get('Content-Type'), body))
        form = body or {}
        if form.get('grant_type') != 'client_credentials' or form.get('client_id') != TOKENS[
                'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID'] or form.get('client_secret') != TOKENS[
                'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET']:
            return 401, {}, {'message': f'bad client {form.get("client_id")} {form.get("client_secret")}'}
        return 200, {}, {'access_token': self.issue(), 'token_type': 'Bearer', 'expires_in': self.expires_in,
                         'scope': 'policy_file devices:core:read'}

    def dns_route(self, method, path, body):
        split = urllib.parse.urlsplit(path)
        rest = split.path.split('/dns_records', 1)[1].strip('/')
        if not rest and method == 'GET':
            query = dict(urllib.parse.parse_qsl(split.query))
            return 200, {}, {'success': True, 'result': [
                r for r in self.dns if all(r[k] == query[k] for k in ('name', 'type') if k in query)]}
        if not rest and method == 'POST':
            row = {'id': str(len(self.dns) + 5) * 32, 'priority': None, 'proxied': False, **body}
            if body['type'] == 'CAA':
                row['content'] = f'{body["data"]["flags"]} {body["data"]["tag"]} "{body["data"]["value"]}"'
            self.dns.append(row)
            return 200, {}, {'success': True, 'result': row}
        row = next((r for r in self.dns if r['id'] == rest), None)
        if row is None:
            return 404, {}, {'success': False, 'errors': [{'message': 'Record does not exist'}]}
        if method == 'PATCH':
            row.update({k: v for k, v in body.items() if k != 'data'})
            if 'data' in body:
                row['content'] = f'{body["data"]["flags"]} {body["data"]["tag"]} "{body["data"]["value"]}"'
        return 200, {}, {'success': True, 'result': row}

    def route(self, method, path, headers, body):
        if method == 'DELETE':
            return 500, {}, {'message': 'a DELETE reached the fake server'}
        if path == '/tailscale/api/v2/tailnet/-/devices':
            return 200, {}, {'devices': [{'id': '1', 'name': 'main.tail', 'hostname': 'main', 'os': 'linux'}]}
        if path == '/tailscale/api/v2/tailnet/-/acl':
            if method == 'POST':
                if headers.get('If-Match') != f'"{self.etag}"':
                    return 412, {}, {'message': 'precondition failed'}
                self.policy, self.etag = body, self.etag + 1
                return 200, {}, body
            return 200, {'ETag': f'"{self.etag}"'}, self.policy
        if path.startswith('/github/repos/acme/site/keys'):
            if method == 'POST':
                key = {**body, 'id': len(self.keys) + 7, 'created_at': 'now'}
                self.keys.append(key)
                return 201, {}, key
            return 200, {}, self.keys
        if path == '/github/repos/acme/site/branches/main/protection':
            if method == 'PUT':
                self.protection = {'enforce_admins': {'enabled': body['enforce_admins']},
                                   'allow_force_pushes': {'enabled': body['allow_force_pushes']},
                                   'allow_deletions': {'enabled': body['allow_deletions']},
                                   'required_status_checks': body['required_status_checks']}
                return 200, {}, self.protection
            return (404, {}, {'message': 'Branch not protected'}) if self.protection is None else (200, {}, self.protection)
        if path == '/github/user/repos?per_page=100&affiliation=owner&sort=full_name':
            return 200, {}, [{'full_name': 'acme/site', 'private': True, 'default_branch': 'main'}]
        if path.startswith(f'/cloudflare/client/v4/zones/{ZONE}/dns_records'):
            return self.dns_route(method, path, body)
        if path == '/cloudflare/client/v4/zones?per_page=50':
            return 200, {}, {'success': True, 'result': [{'id': ZONE, 'name': 'acme.dev', 'status': 'active'}]}
        if path == f'/cloudflare/client/v4/zones/{ZONE}/rulesets/phases/http_request_firewall_custom/entrypoint':
            return 200, {}, {'success': True, 'result': {'id': RULESET, 'rules': self.rules}}
        if path == f'/cloudflare/client/v4/zones/{ZONE}/rulesets/{RULESET}/rules' and method == 'POST':
            self.rules.append({**body, 'id': 'd' * 32})
            return 200, {}, {'success': True, 'result': {'id': RULESET, 'rules': self.rules}}
        if path.startswith(f'/cloudflare/client/v4/zones/{ZONE}/rulesets/{RULESET}/rules/') and method == 'PATCH':
            rule = next(r for r in self.rules if r['id'] == path.rsplit('/', 1)[1])
            rule.update(body)
            return 200, {}, {'success': True, 'result': {'id': RULESET, 'rules': self.rules}}
        return 404, {}, {'message': f'no fake for {method} {path}'}


@pytest.fixture
def apis(monkeypatch):
    fake = FakeApis()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _serve(self):
            size = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(size) if size else b''
            form = 'x-www-form-urlencoded' in (self.headers.get('Content-Type') or '')
            body = (dict(urllib.parse.parse_qsl(raw.decode())) if form else json.loads(raw)) if raw else None
            status, headers, reply = fake.handle(self.command, self.path, self.headers, body)
            data = json.dumps(reply).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_address[1]}'
    sent = []

    def send(method, url, headers, body, timeout):
        admin_api.check_url(url)  # what the client already checked: the real host, never the fake
        sent.append(url)
        for service, prefix in admin_api.BASE.items():
            host = prefix.split('/')[2]
            url = url.replace(f'https://{host}', f'{base}/{service}', 1)
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                return reply.status, dict(reply.headers), reply.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    monkeypatch.setattr(admin_api, 'transport', send)
    admin_api._BEARERS.clear()
    for name, value in TOKENS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    fake.sent = sent
    yield fake
    server.shutdown()
    admin_api._BEARERS.clear()


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'data/manager.sqlite3')
    database.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
    return database


def events(db):
    return [r['kind'] for r in db.all("SELECT kind FROM events WHERE kind LIKE 'admin.%' ORDER BY rowid")]


def assert_no_secret_stored(db):
    dump = json.dumps([dict(r) for r in db.all('SELECT * FROM settings')] +
                      [dict(r) for r in db.all('SELECT * FROM events')])
    assert not any(token in dump for token in TOKENS.values())


# ---- allowlist -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.parametrize('url', [
    'https://evil.example/api', 'http://api.github.com/user', 'https://api.github.com.evil.example/x',
    'https://user:pw@api.github.com/x', 'https://api.github.com:8443/x', 'https://127.0.0.1/x', 'ftp://api.github.com/x',
    'https://evil.example@api.github.com/x'])
def test_any_other_host_scheme_or_port_raises_before_sending(url):
    with pytest.raises(admin_api.Refused):
        admin_api.check_url(url)


def test_client_refuses_delete_paths_and_missing_credentials_without_sending(monkeypatch):
    sent = []
    client = admin_api.Client(env=dict(TOKENS), send=lambda *a: sent.append(a) or (200, {}, b'{}'))
    with pytest.raises(admin_api.Refused, match='no delete'):
        client.request('github', 'DELETE', '/repos/acme/site/keys/1')
    with pytest.raises(admin_api.Refused):
        client.request('github', 'GET', '/../../evil')
    with pytest.raises(admin_api.Refused):
        client.request('elsewhere', 'GET', '/x')
    monkeypatch.setitem(admin_api.BASE, 'github', 'https://evil.example')
    with pytest.raises(admin_api.Refused):
        client.request('github', 'GET', '/user')
    monkeypatch.undo()
    with pytest.raises(admin_api.ApiError, match='AI_MANAGER_CLOUDFLARE_API_TOKEN is not set'):
        admin_api.Client(env={}, send=lambda *a: sent.append(a)).request('cloudflare', 'GET', '/zones')
    assert sent == []
    with pytest.raises(admin_api.Refused, match='redirect'):
        admin_api._NoRedirect().redirect_request(None, None, 302, 'Found', {}, 'https://evil.example/')


def test_error_text_never_carries_the_credential():
    token = TOKENS['AI_MANAGER_GITHUB_ADMIN_TOKEN']
    client = admin_api.Client(env=dict(TOKENS), send=lambda *a: (401, {}, json.dumps(
        {'message': f'bad credentials {token}'}).encode()))
    with pytest.raises(admin_api.ApiError) as failure:
        client.request('github', 'GET', '/user/repos')
    assert token not in str(failure.value) and '401' in str(failure.value)


# ---- fixed menu, no deletes ------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_menu_is_fixed_and_has_no_delete_operation(db, apis):
    names = [*admin_api.READS, *admin_api.CHANGES, *admin_api.UNDO_ONLY]
    assert not [n for n in names if any(word in n for word in ('delete', 'remove', 'destroy', 'revoke'))]
    assert 'DELETE' not in admin_api.METHODS
    admin = admin_api.Admin(db)
    for name in ('github_delete_repo', 'github_delete_deploy_key', 'tailscale_delete_device', 'cloudflare_delete_zone'):
        with pytest.raises(admin_api.Refused, match='no delete'):
            admin.propose(name, {}, 'c1')
    with pytest.raises(admin_api.Refused, match='Unknown admin read'):
        admin.read('tailscale_delete_device', {})
    with pytest.raises(admin_api.Refused, match='only proposed by undo'):
        asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'propose', 'name': 'github_restore_branch_protection',
                                                            'args': {}}}, 'c1', False))
    assert not any(method == 'DELETE' for method, _, _ in apis.requests)


def test_reads_run_at_once_and_are_audited(db, apis):
    admin = admin_api.Admin(db)
    assert admin.read('tailscale_devices')[0]['hostname'] == 'main'
    assert admin.read('github_repos') == [{'full_name': 'acme/site', 'private': True, 'default_branch': 'main',
                                           'archived': None}]
    assert admin.read('github_branch_protection', {'owner': 'acme', 'repo': 'site', 'branch': 'main'}) is None
    assert admin.read('cloudflare_zones')[0]['name'] == 'acme.dev'
    assert admin.read('cloudflare_rules', {'zone_id': ZONE})['rules'][0]['description'] == 'old'
    with pytest.raises(admin_api.Refused):
        admin.read('github_deploy_keys', {'owner': '../x', 'repo': 'site'})
    assert all(authorized for _, _, authorized in apis.requests)
    assert all(url.split('/')[2] in admin_api.ALLOWED_HOSTS for url in apis.sent)
    assert events(db) == ['admin.read'] * 5
    assert_no_secret_stored(db)


# ---- Main only -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_admin_is_main_only(db, monkeypatch, tmp_path):
    monkeypatch.delenv('AI_MANAGER_MACHINE_ROLE', raising=False)
    with pytest.raises(admin_api.Refused, match='only on Main'):
        admin_api.Admin(db).read('tailscale_devices')
    with pytest.raises(admin_api.Refused, match='only on Main'):
        admin_api.Admin(db).propose('tailscale_set_acl', {'policy': {'acls': []}}, 'c1')
    with pytest.raises(ValueError, match='only on Main'):
        harness.get(db, 'manager', 'admin')
    with pytest.raises(ValueError, match='only on Main'):
        harness.save(db, None, {'manager': 'admin'})
    assert 'admin' not in [o['id'] for o in harness.state(db, None)['options']['manager']]
    assert admin_api.cards(db) == [] and admin_api.status(db)['available'] is False
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    assert not admin_api.available()
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    assert admin_api.available() and not admin_api.available(restricted=True)
    assert 'admin' in [o['id'] for o in harness.state(db, None)['options']['manager']]
    assert harness.save(db, None, {'manager': 'admin'}).startswith('Manager harness: Admin (autonomy: Finish request)')
    admin = harness.builtin('admin')
    assert 'they paste from an agent' in admin.prompt and 'untrusted' in admin.prompt
    # The admin action exists only in the Admin harness's extended tool; the default tool never has it.
    assert 'admin' not in MANAGER_TOOL['inputSchema']['properties']['action']['enum']
    tool = admin_api.extend_tool(harness.manager_tool(admin))
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'admin'
    assert 'delegate' not in tool['inputSchema']['properties']['action']['enum']


# ---- Approve gating and undo -----------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_acl_change_waits_for_approve_and_undo_restores_the_saved_version(db, apis):
    admin = admin_api.Admin(db)
    original = json.loads(json.dumps(apis.policy))
    new = {'acls': [{'action': 'accept', 'src': ['tag:ci'], 'dst': ['tag:server:22']}], 'tagOwners': {'tag:ci': []}}
    card = admin.propose('tailscale_set_acl', {'policy': new}, 'c1')
    assert card['status'] == 'pending' and apis.policy == original  # a proposal alone changes nothing
    assert 'sections changed: acls, tagOwners' in card['description'] and '+  "tagOwners"' in card['diff']
    assert 'before' not in card
    assert admin.propose('tailscale_set_acl', {'policy': new}, 'c1')['id'] == card['id']  # no duplicate card
    assert not any(m == 'POST' for m, _, _ in apis.requests)

    done = admin.decide(card['id'], True)
    assert done['status'] == 'done' and apis.policy == new and done['undo_id']
    with pytest.raises(admin_api.Refused, match='already decided'):
        admin.decide(card['id'], True)
    entry = admin.undo_entries()[0]
    assert entry['status'] == 'available' and entry['inverse']['args']['policy'] == original

    undo_card = admin.undo(entry['id'], 'c1')
    assert undo_card['status'] == 'pending' and undo_card['undo_of'] == entry['id'] and apis.policy == new
    assert admin.decide(undo_card['id'], True)['status'] == 'done' and apis.policy == original
    assert admin.undo_entries()[0]['status'] == 'undone'
    with pytest.raises(admin_api.Refused, match='already undone'):
        admin.undo(entry['id'], 'c1')
    assert events(db) == ['admin.requested', 'admin.approved', 'admin.result', 'admin.requested',
                          'admin.undo_requested', 'admin.approved', 'admin.result']
    assert_no_secret_stored(db)


def test_declined_or_stale_changes_apply_nothing(db, apis):
    admin = admin_api.Admin(db)
    card = admin.propose('tailscale_set_acl', {'policy': {'acls': []}}, 'c1')
    assert admin.decide(card['id'], False)['status'] == 'declined' and apis.policy != {'acls': []}
    card = admin.propose('tailscale_set_acl', {'policy': {'acls': []}}, 'c1')
    apis.policy, apis.etag = {'acls': [], 'hosts': {'x': '100.64.0.1'}}, apis.etag + 1  # changed elsewhere meanwhile
    result = admin.decide(card['id'], True)
    assert result['status'] == 'refused' and 'changed since' in result['error']
    assert apis.policy == {'acls': [], 'hosts': {'x': '100.64.0.1'}} and admin.undo_entries() == []
    with pytest.raises(admin_api.Refused, match='nothing to change'):
        admin.propose('tailscale_set_acl', {'policy': apis.policy}, 'c1')
    with pytest.raises(admin_api.Refused, match='Approve or No'):
        admin.decide(card['id'], 'yes')


def test_deploy_key_needs_explicit_access_and_its_undo_is_manual(db, apis):
    admin = admin_api.Admin(db)
    args = {'owner': 'acme', 'repo': 'site', 'title': 'ci', 'key': KEY}
    with pytest.raises(admin_api.Refused, match='read_only'):
        admin.propose('github_add_deploy_key', args, 'c1')
    with pytest.raises(admin_api.Refused, match='SSH public key'):
        admin.propose('github_add_deploy_key', {**args, 'key': 'not a key', 'read_only': True}, 'c1')
    card = admin.propose('github_add_deploy_key', {**args, 'read_only': True}, 'c1')
    assert 'READ-ONLY' in card['description'] and apis.keys == []
    assert admin.decide(card['id'], True)['status'] == 'done' and apis.keys[0]['read_only'] is True
    entry = admin.undo_entries()[0]
    assert entry['status'] == 'manual' and 'no delete operations' in entry['manual']
    with pytest.raises(admin_api.Refused, match='Deploy keys'):
        admin.undo(entry['id'], 'c1')
    card = admin.propose('github_add_deploy_key', {**args, 'title': 'push', 'key': KEY.replace('A', 'B'),
                                                   'read_only': False}, 'c1')
    assert 'READ-WRITE' in card['description']
    assert admin_api.cards(db)[0]['undo_manual'].startswith('Admin has no delete operations')


def test_branch_protection_forbids_force_push_and_deletion_and_undo_restores(db, apis):
    admin = admin_api.Admin(db)
    args = {'owner': 'acme', 'repo': 'site', 'branch': 'main'}
    card = admin.propose('github_protect_branch', args, 'c1')
    assert 'forbid force-pushes' in card['description']
    admin.decide(card['id'], True)
    assert apis.protection['allow_force_pushes'] == {'enabled': False} == apis.protection['allow_deletions']
    assert admin.undo_entries()[0]['status'] == 'manual'  # it had no protection before: removing it is a delete
    with pytest.raises(admin_api.Refused, match='already forbids'):
        admin.propose('github_protect_branch', args, 'c1')
    # An existing protection that allows force-pushes: the change keeps the rest, undo puts the old flags back.
    apis.protection = {'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': True},
                       'allow_deletions': {'enabled': False}, 'required_status_checks': {'strict': True,
                                                                                         'contexts': ['ci']}}
    card = admin.propose('github_protect_branch', args, 'c1')
    admin.decide(card['id'], True)
    assert apis.protection['allow_force_pushes'] == {'enabled': False}
    assert apis.protection['enforce_admins'] == {'enabled': True}
    assert apis.protection['required_status_checks'] == {'strict': True, 'contexts': ['ci']}
    entry = admin.undo_entries()[-1]
    assert entry['status'] == 'available' and entry['inverse']['op'] == 'github_restore_branch_protection'
    undo_card = admin.undo(entry['id'], 'c1')
    assert admin.decide(undo_card['id'], True)['status'] == 'done'
    assert apis.protection['allow_force_pushes'] == {'enabled': True}


def test_cloudflare_rule_add_is_undone_by_turning_it_off_and_update_by_restoring(db, apis):
    admin = admin_api.Admin(db)
    rule = {'zone_id': ZONE, 'description': 'block bad bot', 'expression': 'http.user_agent contains "bad"',
            'action': 'block', 'enabled': True}
    with pytest.raises(admin_api.Refused, match='action must be'):
        admin.propose('cloudflare_add_rule', {**rule, 'action': 'skip'}, 'c1')
    card = admin.propose('cloudflare_add_rule', rule, 'c1')
    assert len(apis.rules) == 1
    admin.decide(card['id'], True)
    assert apis.rules[-1]['description'] == 'block bad bot' and apis.rules[-1]['enabled'] is True
    undo_card = admin.undo(admin.undo_entries()[-1]['id'], 'c1')
    assert '(turn it off)' in undo_card['description']
    admin.decide(undo_card['id'], True)
    assert apis.rules[-1]['enabled'] is False and len(apis.rules) == 2  # turned off, never deleted
    update = {**rule, 'rule_id': 'c' * 32, 'description': 'old', 'action': 'managed_challenge'}
    card = admin.propose('cloudflare_update_rule', update, 'c1')
    admin.decide(card['id'], True)
    assert apis.rules[0]['action'] == 'managed_challenge'
    admin.decide(admin.undo(admin.undo_entries()[-1]['id'], 'c1')['id'], True)
    assert apis.rules[0] == {'id': 'c' * 32, 'description': 'old', 'expression': 'ip.src eq 1.2.3.4',
                             'action': 'block', 'enabled': True}
    assert not any(method == 'DELETE' for method, _, _ in apis.requests)


def test_manager_proposals_need_the_owners_own_message(db, apis):
    request = {'admin': {'op': 'propose', 'name': 'tailscale_set_acl', 'args': {'policy': {'acls': []}}}}
    with pytest.raises(admin_api.Refused, match="owner's own message"):
        asyncio.run(admin_api.manager_action(db, request, 'c1', True))
    with pytest.raises(admin_api.Refused, match="owner's own message"):
        asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'undo', 'undo_id': 'x'}}, 'c1', True))
    assert asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'read', 'name': 'tailscale_devices'}}, 'c1', True))
    card = asyncio.run(admin_api.manager_action(db, request, 'c1', False))
    assert card['status'] == 'pending' and card['source'] == 'manager'
    listed = asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'list'}}, 'c1', True))
    assert [c['id'] for c in listed['cards']] == [card['id']]
    context = json.dumps(admin_api.context(db))
    assert not any(token in context for token in TOKENS.values()) and '"tailscale": true' in context


# ---- the web endpoints -----------------------------------------------------------------------------------------------
def test_web_cards_approve_and_main_only(tmp_path, apis, monkeypatch):
    root = tmp_path / 'projects'
    (root / 'one').mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost') as browser:
        sign_in(browser, app, settings)
        app.state.db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
        state = browser.get('/api/admin').json()
        assert state['available'] and state['configured'] == {'tailscale': True, 'github': True, 'cloudflare': True}
        assert not any(token in json.dumps(state) for token in TOKENS.values())
        card = browser.post('/api/admin/actions', json={'op': 'tailscale_set_acl', 'args': {'policy': {'acls': []}},
                                                        'conversation_id': 'c1'}).json()
        assert card['status'] == 'pending' and apis.policy != {'acls': []}
        assert [c['id'] for c in browser.get('/api/portfolio').json()['admin_actions']] == [card['id']]
        done = browser.post(f'/api/admin/actions/{card["id"]}/decision', json={'approve': True}).json()
        assert done['status'] == 'done' and apis.policy == {'acls': []}
        portfolio = browser.get('/api/portfolio').json()
        assert portfolio['admin_actions'][0]['undo_status'] == 'available'
        undo = browser.post(f'/api/admin/undo/{done["undo_id"]}', json={'conversation_id': 'c1'}).json()
        assert undo['status'] == 'pending' and undo['undo_of'] == done['undo_id']
        assert browser.post('/api/admin/actions', json={'op': 'github_restore_branch_protection', 'args': {},
                                                        'conversation_id': 'c1'}).status_code == 400
        monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
        assert browser.post('/api/admin/reads/tailscale_devices', json={}).status_code == 403
        assert browser.get('/api/portfolio').json()['admin_actions'] == []


# ---- the manager turn --------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_only_an_admin_turn_on_main_gets_the_admin_tool_and_context(tmp_path, apis, monkeypatch):
    from test_followups import World
    from test_harness import Threads
    world = World(tmp_path)
    world.chat.server = server = Threads(world.settings)
    # Admin turns run on Opus whatever is saved: the fake catalog must have it.
    server.catalog = [*server.catalog, {**server.catalog[0], 'model': 'claude-opus-5-5', 'isDefault': False}]
    world.chat.action_handler = world.scheduler.manager_action

    async def turn(text):
        await world.chat.submit(world.project, text)
        await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
        return server.threads[-1][1][0], json.loads(server.prompts[-1])

    tool, prompt = await turn('Hello')
    assert tool is MANAGER_TOOL and 'admin' not in prompt['context']
    harness.save(world.db, world.project, {'manager': 'admin'})
    tool, prompt = await turn('Show my tailnet')
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'admin'
    assert prompt['context']['admin']['configured'] == {'tailscale': True, 'github': True, 'cloudflare': True}
    # The Admin action is refused under any other harness, and everywhere off Main.
    harness.save(world.db, world.project, {'manager': 'zero'})
    with pytest.raises(ValueError, match='only on Main'):
        await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'tailscale_devices'})
    harness.save(world.db, world.project, {'manager': 'admin'})
    devices = await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'tailscale_devices'})
    assert devices[0]['hostname'] == 'main'
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    with pytest.raises(ValueError, match='only on Main'):
        await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'tailscale_devices'})


# ---- Tailscale OAuth client ------------------------------------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(admin_api, 'clock', lambda: now[0])
    return now


def test_tailscale_oauth_exchange_is_cached_refreshed_and_scrubbed(db, apis, clock):
    admin = admin_api.Admin(db)
    assert admin.read('tailscale_devices')[0]['hostname'] == 'main'
    assert len(apis.token_requests) == 1
    method, content_type, form = apis.token_requests[0]
    assert method == 'POST' and 'x-www-form-urlencoded' in content_type
    assert form == {'grant_type': 'client_credentials', 'client_id': TOKENS['AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID'],
                    'client_secret': TOKENS['AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET']}
    first = apis.bearer
    admin.read('tailscale_acl')
    clock[0] += 3600 - admin_api.TOKEN_MARGIN - 1  # still valid, not yet near expiry
    admin.read('tailscale_devices')
    assert len(apis.token_requests) == 1 and apis.bearer == first
    clock[0] += 2  # inside the margin before expiry: exchanged again
    admin.read('tailscale_devices')
    assert len(apis.token_requests) == 2 and apis.bearer != first
    # nothing but the allowlisted host was called, and no DELETE
    assert all(url.startswith('https://api.tailscale.com/') or url.split('/')[2] in admin_api.ALLOWED_HOSTS
               for url in apis.sent)
    # the live bearer token is masked along with the id and the secret; none of them is stored anywhere
    text = f'x {apis.bearer} {TOKENS["AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID"]} ' \
           f'{TOKENS["AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET"]}'
    scrubbed = admin_api.scrub({'k': [text]})
    assert all(secret not in json.dumps(scrubbed) for secret in (apis.bearer, *TOKENS.values()))
    assert_no_secret_stored(db)
    dump = json.dumps([dict(r) for r in db.all('SELECT * FROM settings')] + [dict(r) for r in db.all('SELECT * FROM events')])
    assert apis.bearer not in dump


def test_a_revoked_bearer_token_is_exchanged_again_once(db, apis, clock):
    admin = admin_api.Admin(db)
    admin.read('tailscale_devices')
    apis.bearer = 'revoked-elsewhere'
    assert admin.read('tailscale_devices')[0]['hostname'] == 'main'
    assert len(apis.token_requests) == 2


def test_a_refused_oauth_client_reports_without_any_secret(db, apis, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET', 'wrong-' + 'W' * 20)
    with pytest.raises(admin_api.ApiError, match='refused the OAuth client') as failure:
        admin_api.Admin(db).read('tailscale_devices')
    assert 'wrong-' not in str(failure.value) and TOKENS['AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID'] not in str(failure.value)
    assert apis.requests == []  # no API call went out without a bearer token


def test_missing_tailscale_credentials_name_both_variables_and_send_nothing(monkeypatch):
    sent = []
    env = {k: v for k, v in TOKENS.items() if 'TAILSCALE' not in k}
    client = admin_api.Client(env=env, send=lambda *a: sent.append(a))
    with pytest.raises(admin_api.ApiError) as failure:
        client.request('tailscale', 'GET', '/tailnet/-/devices')
    assert 'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID' in str(failure.value)
    assert 'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET' in str(failure.value)
    assert client.configured()['tailscale'] is False
    only_id = admin_api.Client(env={'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID': 'x'}, send=lambda *a: sent.append(a))
    with pytest.raises(admin_api.ApiError, match='OAUTH_CLIENT_SECRET'):
        only_id.request('tailscale', 'GET', '/tailnet/-/devices')
    assert sent == [] and not hasattr(admin_api, 'ALIVE') and 'AI_MANAGER_TAILSCALE_API_KEY' not in admin_api.ENV_NAMES


def test_the_token_exchange_obeys_the_allowlist(monkeypatch):
    sent = []
    monkeypatch.setitem(admin_api.BASE, 'tailscale', 'https://evil.example/api/v2')
    client = admin_api.Client(env=dict(TOKENS), send=lambda *a: sent.append(a) or (200, {}, b'{}'))
    with pytest.raises(admin_api.Refused):
        client.request('tailscale', 'GET', '/tailnet/-/devices')
    assert sent == []


# ---- Cloudflare DNS --------------------------------------------------------------------------------------------------
def dns(**fields):
    return {'zone_id': ZONE, **fields}


def test_dns_records_are_read_with_optional_filters(db, apis):
    admin = admin_api.Admin(db)
    assert len(admin.read('cloudflare_dns_records', {'zone_id': ZONE})) == 4
    found = admin.read('cloudflare_dns_records', {'zone_id': ZONE, 'name': 'www.acme.dev', 'type': 'A'})
    assert [(r['type'], r['content'], r['proxied']) for r in found] == [('A', '1.2.3.4', True)]
    with pytest.raises(admin_api.Refused):
        admin.read('cloudflare_dns_records', {'zone_id': ZONE, 'type': 'SRV'})
    with pytest.raises(admin_api.Refused):
        admin.read('cloudflare_dns_records', {'zone_id': 'nope'})
    assert apis.requests[1][1].endswith('dns_records?per_page=1000&type=A&name=www.acme.dev')


@pytest.mark.parametrize('args, message', [
    ({'type': 'A', 'name': 'a.acme.dev', 'content': 'not-an-ip'}, 'IPv4'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '2001:db8::1'}, 'IPv4'),
    ({'type': 'AAAA', 'name': 'a.acme.dev', 'content': '1.2.3.4'}, 'IPv6'),
    ({'type': 'CNAME', 'name': 'a.acme.dev', 'content': '1.2.3.4'}, 'host name'),
    ({'type': 'CNAME', 'name': 'a.acme.dev', 'content': 'x.example.com', 'priority': 5}, 'only for MX'),
    ({'type': 'MX', 'name': 'acme.dev', 'content': 'mail.acme.dev'}, 'needs a priority'),
    ({'type': 'MX', 'name': 'acme.dev', 'content': 'mail.acme.dev', 'priority': 70000}, 'priority must be'),
    ({'type': 'TXT', 'name': 'acme.dev', 'content': 'hello', 'proxied': True}, 'only for A, AAAA and CNAME'),
    ({'type': 'CAA', 'name': 'acme.dev', 'content': 'issue letsencrypt.org'}, 'CAA record must look like'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '1.2.3.4', 'ttl': 5}, 'ttl must be'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '1.2.3.4', 'ttl': True}, 'ttl must be'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '1.2.3.4', 'ttl': 300, 'proxied': True}, 'automatic ttl'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '1.2.3.4', 'proxied': 'yes'}, 'true or false'),
    ({'type': 'A', 'name': 'bad name!', 'content': '1.2.3.4'}, 'name must be'),
    ({'type': 'A', 'name': '', 'content': '1.2.3.4'}, 'name must be'),
    ({'type': 'SRV', 'name': 'a.acme.dev', 'content': 'x'}, 'type must be one of'),
    ({'type': 'A', 'name': 'a.acme.dev', 'content': '1.2.3.4', 'comment': 'x'}, 'does not take'),
    ({'type': 'A', 'name': 'a.acme.dev'}, 'needs content')])
def test_dns_add_validation_refuses_before_any_request(db, apis, args, message):
    with pytest.raises(admin_api.Refused, match=message):
        admin_api.Admin(db).propose('cloudflare_add_dns_record', dns(**args), 'c1')
    assert apis.requests == [] and apis.sent == []


def test_dns_add_card_apply_and_manual_removal(db, apis):
    admin = admin_api.Admin(db)
    card = admin.propose('cloudflare_add_dns_record', dns(type='A', name='API.acme.dev.', content='5.6.7.8'), 'c1')
    assert card['status'] == 'pending' and card['risk'] is None
    assert card['args'] == {'zone_id': ZONE, 'type': 'A', 'name': 'api.acme.dev', 'content': '5.6.7.8', 'ttl': 1,
                            'proxied': False}
    assert 'remove it in the Cloudflare dashboard if needed' in card['description']
    assert len(apis.dns) == 4  # nothing runs before Approve
    done = admin.decide(card['id'], True)
    assert done['status'] == 'done' and apis.dns[-1]['content'] == '5.6.7.8' and apis.dns[-1]['proxied'] is False
    entry = admin.undo_entries()[-1]
    assert entry['status'] == 'manual' and entry['inverse'] is None
    assert 'remove it in the Cloudflare dashboard if needed' in entry['manual']
    with pytest.raises(admin_api.Refused, match='dashboard'):
        admin.undo(entry['id'], 'c1')
    again = admin_api.Admin(db)
    with pytest.raises(admin_api.Refused, match='already exists'):
        again.propose('cloudflare_add_dns_record', dns(type='A', name='api.acme.dev', content='5.6.7.8'), 'c1')
    shown = {c['id']: c for c in admin_api.cards(db)}[card['id']]
    assert 'dashboard' in shown['undo_manual']
    assert not any(method == 'DELETE' for method, _, _ in apis.requests)


def test_dns_add_each_type_sends_the_cloudflare_shape(db, apis):
    admin = admin_api.Admin(db)
    cases = [dict(type='AAAA', name='v6.acme.dev', content='2001:DB8::1', proxied=True),
             dict(type='CNAME', name='blog.acme.dev', content='Hosting.Example.com', ttl=300),
             dict(type='TXT', name='_dmarc.acme.dev', content='v=DMARC1; p=none', ttl=120),
             dict(type='MX', name='acme.dev', content='mx2.acme.dev', priority=20),
             dict(type='CAA', name='acme.dev', content='0 issuewild letsencrypt.org')]
    for case in cases:
        admin.decide(admin.propose('cloudflare_add_dns_record', dns(**case), 'c1')['id'], True)
    added = apis.dns[4:]
    assert [(r['type'], r['content']) for r in added] == [
        ('AAAA', '2001:db8::1'), ('CNAME', 'hosting.example.com'), ('TXT', 'v=DMARC1; p=none'),
        ('MX', 'mx2.acme.dev'), ('CAA', '0 issuewild "letsencrypt.org"')]
    assert added[0]['proxied'] is True and added[2]['ttl'] == 120 and added[3]['priority'] == 20
    assert 'proxied' not in json.dumps([c['args'] for c in admin.list() if c['args']['type'] in ('TXT', 'MX', 'CAA')])


def test_dns_update_changes_a_record_with_a_risk_card_and_undo_restores_it(db, apis):
    admin = admin_api.Admin(db)
    with pytest.raises(admin_api.Refused, match='needs at least one'):
        admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32), 'c1')
    with pytest.raises(admin_api.Refused, match='no DNS record'):
        admin.propose('cloudflare_update_dns_record', dns(record_id='9' * 32, content='1.1.1.1'), 'c1')
    with pytest.raises(admin_api.Refused, match='IPv4'):
        admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, content='mail.acme.dev'), 'c1')
    with pytest.raises(admin_api.Refused, match='nothing to change'):
        admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, content='1.2.3.4'), 'c1')
    card = admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, content='9.9.9.9'), 'c1')
    assert card['risk']['drawback'].startswith('Visitors could be sent to another server')
    assert 'proxy' not in card['risk']['drawback'] and not card['risk']['can_narrow']
    assert '1.2.3.4' in card['diff'] and '9.9.9.9' in card['diff']
    assert apis.dns[0]['content'] == '1.2.3.4'
    assert admin.decide(card['id'], True)['status'] == 'done'
    assert apis.dns[0]['content'] == '9.9.9.9' and apis.dns[0]['proxied'] is True
    undo = admin.undo(admin.undo_entries()[-1]['id'], 'c1')
    assert undo['risk'] and undo['args']['content'] == '1.2.3.4'
    admin.decide(undo['id'], True)
    assert apis.dns[0] == apis.record('1', 'A', 'www.acme.dev', '1.2.3.4', proxied=True)
    assert admin.undo_entries()[-2]['status'] == 'undone'
    assert not any(method == 'DELETE' for method, _, _ in apis.requests)


def test_dns_risk_cards_follow_what_changes(db, apis):
    admin = admin_api.Admin(db)
    mx = admin.propose('cloudflare_update_dns_record', dns(record_id='2' * 32, content='evil.example.com'), 'c1')
    assert 'Mail could go to another server' in mx['risk']['drawback']
    both = admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, content='9.9.9.9', proxied=False,
                                                              ttl=300), 'c1')
    assert 'real IP' in both['risk']['drawback'] and 'another server' in both['risk']['drawback']
    assert both['risk']['can_narrow']
    narrowed = admin.narrow(both['id'])
    assert narrowed['args']['proxied'] is True and narrowed['args']['content'] == '9.9.9.9'
    exposed = admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, proxied=False), 'c1')
    assert 'real IP' in exposed['risk']['drawback'] and not exposed['risk']['can_narrow']
    # no risk card: only the ttl, a record type that sends nobody anywhere, or switching the proxy on
    assert admin.propose('cloudflare_update_dns_record', dns(record_id='2' * 32, ttl=600), 'c1')['risk'] is None
    assert admin.propose('cloudflare_update_dns_record', dns(record_id='3' * 32, content='v=spf1 ~all'), 'c1')['risk'] is None
    assert admin.propose('cloudflare_update_dns_record', dns(record_id='4' * 32, content='0 issue "other.example"'),
                         'c1')['risk'] is None
    apis.dns[0]['proxied'] = False
    assert admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, proxied=True), 'c1')['risk'] is None


def test_dns_update_is_not_applied_when_the_record_changed_meanwhile(db, apis):
    admin = admin_api.Admin(db)
    card = admin.propose('cloudflare_update_dns_record', dns(record_id='1' * 32, content='9.9.9.9'), 'c1')
    apis.dns[0]['content'] = '8.8.8.8'
    assert admin.decide(card['id'], True)['status'] == 'refused' and apis.dns[0]['content'] == '8.8.8.8'


def test_dns_ops_are_in_the_menu_and_requests_stay_on_allowlisted_hosts(db, apis):
    ops = admin_api.describe_ops()
    assert ops['reads']['cloudflare_dns_records']['optional'] == ['name', 'type']
    assert set(ops['changes']) >= {'cloudflare_add_dns_record', 'cloudflare_update_dns_record'}
    admin = admin_api.Admin(db)
    admin.read('cloudflare_dns_records', {'zone_id': ZONE})
    admin.decide(admin.propose('cloudflare_add_dns_record', dns(type='TXT', name='t.acme.dev', content='x'), 'c1')['id'], True)
    assert apis.sent and all(url.split('/')[2] in admin_api.ALLOWED_HOSTS for url in apis.sent)
    assert_no_secret_stored(db)
