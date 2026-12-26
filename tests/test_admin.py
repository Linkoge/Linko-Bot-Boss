"""Admin harness (ai_manager/admin_api.py): host allowlist, fixed GitHub ops without deletes, Main only, Approve gating, undo.

Every request goes to an in-process fake of the GitHub API (FakeApis): the client checks the real https URL against the
allowlist first, then the test transport rewrites it to the fake server. Credentials are built at runtime (rule 10).
Tailscale and Cloudflare go through the root cloud approver: tests/test_cloud_approvals.py.
"""
import asyncio
import json
import os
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

TOKENS = {'AI_MANAGER_GITHUB_ADMIN_TOKEN': 'gh' + 'p_' + 'G' * 36}
# The key path before the root cloud approver: still set on a machine that was not tidied up, and ignored.
OLD_KEYS = {'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID': 'kid' + 'I' * 14,
            'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET': 'tskey-client-' + 'S' * 30,
            'AI_MANAGER_CLOUDFLARE_API_TOKEN': 'cf' + 'C' * 38}
ZONE = 'a' * 32
KEY = 'ssh-ed25519 ' + 'A' * 68 + ' deploy@ci'
BRANCH = {'owner': 'acme', 'repo': 'site', 'branch': 'main'}


class FakeApis:
    """GitHub in memory; records every request (method, path, authorized)."""

    def __init__(self):
        self.requests = []
        self.keys, self.protection = [], None
        self.lock = threading.Lock()

    def handle(self, method, path, headers, body):
        with self.lock:
            self.requests.append((method, path, headers.get('Authorization') == f'Bearer {TOKENS["AI_MANAGER_GITHUB_ADMIN_TOKEN"]}'))
            return self.route(method, path, headers, body)

    def route(self, method, path, headers, body):
        if method == 'DELETE':
            return 500, {}, {'message': 'a DELETE reached the fake server'}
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
            body = json.loads(raw) if raw else None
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
    # shutdown() waits for the next poll even when the last request has finished.
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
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
    for name, value in {**TOKENS, **OLD_KEYS}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    fake.sent = sent
    yield fake
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()
    assert not thread.is_alive()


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
    assert not any(token in dump for token in (*TOKENS.values(), *OLD_KEYS.values()))


# ---- allowlist -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.parametrize('url', [
    'https://evil.example/api', 'http://api.github.com/user', 'https://api.github.com.evil.example/x',
    'https://user:pw@api.github.com/x', 'https://api.github.com:8443/x', 'https://127.0.0.1/x', 'ftp://api.github.com/x',
    'https://evil.example@api.github.com/x', 'https://api.tailscale.com/api/v2/x', 'https://api.cloudflare.com/client/v4/x'])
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
    for service in ('tailscale', 'cloudflare'):  # only the root cloud approver talks to these
        with pytest.raises(admin_api.Refused, match='Unknown admin service'):
            client.request(service, 'GET', '/x')
    monkeypatch.setitem(admin_api.BASE, 'github', 'https://evil.example')
    with pytest.raises(admin_api.Refused):
        client.request('github', 'GET', '/user')
    monkeypatch.undo()
    with pytest.raises(admin_api.ApiError, match='AI_MANAGER_GITHUB_ADMIN_TOKEN is not set'):
        admin_api.Client(env={}, send=lambda *a: sent.append(a)).request('github', 'GET', '/user')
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
    assert admin.read('github_repos') == [{'full_name': 'acme/site', 'private': True, 'default_branch': 'main',
                                           'archived': None}]
    assert admin.read('github_branch_protection', {'owner': 'acme', 'repo': 'site', 'branch': 'main'}) is None
    apis.keys.append({'id': 7, 'title': 'ci', 'key': KEY, 'read_only': True, 'created_at': 'now'})
    assert admin.read('github_deploy_keys', {'owner': 'acme', 'repo': 'site'})[0]['title'] == 'ci'
    with pytest.raises(admin_api.Refused):
        admin.read('github_deploy_keys', {'owner': '../x', 'repo': 'site'})
    assert all(authorized for _, _, authorized in apis.requests)
    assert all(url.split('/')[2] in admin_api.ALLOWED_HOSTS for url in apis.sent)
    assert events(db) == ['admin.read'] * 3
    assert_no_secret_stored(db)


# ---- Main only -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_admin_is_main_only(db, monkeypatch, tmp_path):
    monkeypatch.delenv('AI_MANAGER_MACHINE_ROLE', raising=False)
    with pytest.raises(admin_api.Refused, match='only on Main'):
        admin_api.Admin(db).read('github_repos')
    with pytest.raises(admin_api.Refused, match='only on Main'):
        admin_api.Admin(db).propose('github_protect_branch', BRANCH, 'c1')
    with pytest.raises(ValueError, match='only on Main'):
        harness.get(db, 'manager', 'admin')
    with pytest.raises(ValueError, match='only on Main'):
        harness.save(db, None, {'manager': 'admin'})
    assert 'admin' not in [o['id'] for o in harness.state(db, None)['options']['manager']]
    assert admin_api.status(db)['available'] is False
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
OPEN_BRANCH = {'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': True}, 'allow_deletions': {'enabled': False},
               'required_status_checks': {'strict': True, 'contexts': ['ci']}}


@pytest.mark.smoke
def test_a_protection_is_set_at_once_and_lowering_it_again_waits_for_approve(db, apis):
    admin = admin_api.Admin(db)
    apis.protection = json.loads(json.dumps(OPEN_BRANCH))
    done = admin.propose('github_protect_branch', BRANCH, 'c1')
    assert '-  "allow_force_pushes": true' in done['diff'] and 'before' not in done and 'no approval' in done['note']
    assert done['status'] == 'done' and apis.protection['allow_force_pushes'] == {'enabled': False} and done['undo_id']
    with pytest.raises(admin_api.Refused, match='already decided'):
        admin.decide(done['id'], True)
    entry = admin.undo_entries()[0]
    assert entry['status'] == 'available' and entry['saved']['allow_force_pushes'] is True

    undo_card = admin.undo(entry['id'], 'c1')
    assert undo_card['status'] == 'pending' and undo_card['undo_of'] == entry['id'] and undo_card['risk']
    assert admin.undo(entry['id'], 'c1')['id'] == undo_card['id']  # no duplicate card
    assert apis.protection['allow_force_pushes'] == {'enabled': False}
    assert admin.decide(undo_card['id'], True)['status'] == 'done' and apis.protection['allow_force_pushes'] == {'enabled': True}
    with pytest.raises(admin_api.Refused, match='already decided'):
        admin.decide(undo_card['id'], True)
    assert admin.undo_entries()[0]['status'] == 'undone'
    with pytest.raises(admin_api.Refused, match='already undone'):
        admin.undo(entry['id'], 'c1')
    assert events(db) == ['admin.requested', 'admin.result', 'admin.requested', 'admin.undo_requested', 'admin.undo_requested',
                          'admin.approved', 'admin.result']
    assert_no_secret_stored(db)


def test_declined_or_stale_changes_apply_nothing(db, apis):
    admin = admin_api.Admin(db)
    args = {'owner': 'acme', 'repo': 'site', 'title': 'ci', 'key': KEY, 'read_only': True}
    card = admin.propose('github_add_deploy_key', args, 'c1')
    assert admin.decide(card['id'], False)['status'] == 'declined' and apis.keys == []
    apis.protection = json.loads(json.dumps(OPEN_BRANCH))
    entry = admin.propose('github_protect_branch', BRANCH, 'c1')['undo_id']
    card = admin.undo(entry, 'c1')
    apis.protection['enforce_admins'] = {'enabled': False}  # changed elsewhere meanwhile
    result = admin.decide(card['id'], True)
    assert result['status'] == 'refused' and 'changed since' in result['error']
    assert apis.protection['allow_force_pushes'] == {'enabled': False} and [e['id'] for e in admin.undo_entries()] == [entry]
    with pytest.raises(admin_api.Refused, match='Approve or No'):
        admin.decide(card['id'], 'yes')


def test_only_the_change_that_opens_nothing_runs_at_once():
    """A new GitHub change waits for Approve until it is named here."""
    assert admin_api.AT_ONCE == ('github_protect_branch',) and set(admin_api.CHANGES) == {'github_protect_branch', 'github_add_deploy_key'}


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
    assert admin.cards()[0]['undo_manual'].startswith('Admin has no delete operations')


def test_branch_protection_forbids_force_push_and_deletion_and_undo_restores(db, apis):
    admin = admin_api.Admin(db)
    args = {'owner': 'acme', 'repo': 'site', 'branch': 'main'}
    card = admin.propose('github_protect_branch', args, 'c1')
    assert 'forbid force-pushes' in card['description'] and card['status'] == 'done'
    assert apis.protection['allow_force_pushes'] == {'enabled': False} == apis.protection['allow_deletions']
    assert admin.undo_entries()[0]['status'] == 'manual'  # it had no protection before: removing it is a delete
    with pytest.raises(admin_api.Refused, match='already forbids'):
        admin.propose('github_protect_branch', args, 'c1')
    # An existing protection that allows force-pushes: the change keeps the rest, undo puts the old flags back.
    apis.protection = {'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': True},
                       'allow_deletions': {'enabled': False}, 'required_status_checks': {'strict': True,
                                                                                         'contexts': ['ci']}}
    admin.propose('github_protect_branch', args, 'c1')
    assert apis.protection['allow_force_pushes'] == {'enabled': False}
    assert apis.protection['enforce_admins'] == {'enabled': True}
    assert apis.protection['required_status_checks'] == {'strict': True, 'contexts': ['ci']}
    entry = admin.undo_entries()[-1]
    assert entry['status'] == 'available' and entry['inverse']['op'] == 'github_restore_branch_protection'
    undo_card = admin.undo(entry['id'], 'c1')
    assert admin.decide(undo_card['id'], True)['status'] == 'done'
    assert apis.protection['allow_force_pushes'] == {'enabled': True}


def test_manager_proposals_need_the_owners_own_message(db, apis):
    request = {'admin': {'op': 'propose', 'name': 'github_protect_branch', 'args': BRANCH}}
    with pytest.raises(admin_api.Refused, match="owner's own message"):
        asyncio.run(admin_api.manager_action(db, request, 'c1', True))
    with pytest.raises(admin_api.Refused, match="owner's own message"):
        asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'undo', 'undo_id': 'x'}}, 'c1', True))
    assert asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'read', 'name': 'github_repos'}}, 'c1', True))
    card = asyncio.run(admin_api.manager_action(db, request, 'c1', False))
    assert card['status'] == 'done' and card['source'] == 'manager'
    listed = asyncio.run(admin_api.manager_action(db, {'admin': {'op': 'list'}}, 'c1', True))
    assert [c['id'] for c in listed['cards']] == [card['id']]
    context = json.dumps(admin_api.context(db))
    assert not any(token in context for token in TOKENS.values()) and '"github": true' in context and 'tailscale' not in context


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
        assert state['available'] and state['configured'] == {'github': True}
        assert not any(token in json.dumps(state) for token in (*TOKENS.values(), *OLD_KEYS.values()))
        assert not [n for n in os.environ if n in {**TOKENS, **OLD_KEYS}]  # taken out: no child process can inherit them
        apis.protection = json.loads(json.dumps(OPEN_BRANCH))
        done = browser.post('/api/admin/actions', json={'op': 'github_protect_branch', 'args': BRANCH,
                                                        'conversation_id': 'c1'}).json()
        assert done['status'] == 'done' and apis.protection['allow_force_pushes'] == {'enabled': False}
        portfolio = browser.get('/api/portfolio').json()
        assert portfolio['admin_actions'][0]['undo_status'] == 'available'
        undo = browser.post(f'/api/admin/undo/{done["undo_id"]}', json={'conversation_id': 'c1'}).json()
        assert undo['status'] == 'pending' and undo['undo_of'] == done['undo_id']
        assert [c['status'] for c in browser.get('/api/portfolio').json()['admin_actions']] == ['done', 'pending']
        assert browser.post(f'/api/admin/actions/{undo["id"]}/decision', json={'approve': True}).json()['status'] == 'done'
        assert apis.protection['allow_force_pushes'] == {'enabled': True}
        assert browser.post('/api/admin/actions', json={'op': 'github_restore_branch_protection', 'args': {},
                                                        'conversation_id': 'c1'}).status_code == 400
        monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
        assert browser.post('/api/admin/reads/github_repos', json={}).status_code == 403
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
    tool, prompt = await turn('Show my repositories')
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'admin'
    assert prompt['context']['admin']['configured'] == {'github': True} and 'cloud' not in prompt['context']
    assert 'not installed' in prompt['context']['admin']['tailscale_and_cloudflare']['problem']
    # The Admin action is refused under any other harness, and everywhere off Main.
    harness.save(world.db, world.project, {'manager': 'zero'})
    with pytest.raises(ValueError, match='only on Main'):
        await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'github_repos'})
    harness.save(world.db, world.project, {'manager': 'admin'})
    repos = await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'github_repos'})
    assert repos[0]['full_name'] == 'acme/site'
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    with pytest.raises(ValueError, match='only on Main'):
        await world.act('admin', 'owner-turn', internal=False, admin={'op': 'read', 'name': 'github_repos'})


# ---- the key path before the root cloud approver ----------------------------------------------------------------------
def old_card(number, op, status, **extra):
    return {'id': f'old{number}', 'op': op, 'args': {'policy': {}}, 'description': f'Old change {number}', 'diff': '- a\n+ b', 'risk': None,
            'narrower': None, 'before': {'policy': {}}, 'saved': None, 'conversation_id': 'c1', 'source': 'manager', 'undo_of': None,
            'status': status, 'created_at': number, **extra}


def test_cards_of_the_old_key_path_expire_and_stay_readable(db, apis):
    cards = [old_card(1, 'tailscale_set_acl', 'pending'), old_card(2, 'cloudflare_update_rule', 'running'),
             old_card(3, 'cloudflare_add_dns_record', 'done', undo_id='u3', result={'id': 'x'}, error=''),
             old_card(4, 'github_protect_branch', 'pending', args=BRANCH)]
    for card in cards:
        db.set_setting('admin_action:' + card['id'], card)
    db.set_setting('admin_undo:u3', {'id': 'u3', 'card_id': 'old3', 'op': 'cloudflare_add_dns_record', 'description': 'Old change 3',
                                     'inverse': {'op': 'cloudflare_update_rule', 'args': {}}, 'saved': None, 'manual': '',
                                     'status': 'available', 'created_at': 3})
    admin = admin_api.Admin(db)
    with pytest.raises(admin_api.Refused, match='earlier key path'):  # even before the start-up step
        admin.decide('old1', True)
    with pytest.raises(admin_api.Refused, match='earlier key path'):
        admin.undo('u3', 'c1')
    admin_api.retire_old_key_path(db)
    admin_api.retire_old_key_path(db)  # every start does it; nothing more happens
    found = {c['id']: c for c in admin.cards()}
    assert [found[c['id']]['status'] for c in cards] == ['expired', 'unknown', 'done', 'pending']
    assert 'prepare it again' in found['old1']['error'] and found['old1']['diff'] == '- a\n+ b'
    assert found['old3']['undo_status'] == 'manual' and 'no longer available' in found['old3']['undo_manual']
    assert events(db) == ['admin.retired'] * 2
    with pytest.raises(admin_api.Refused, match='already decided'):
        admin.decide('old1', True)
    assert apis.requests == []


@pytest.mark.smoke
def test_the_app_takes_the_admin_keys_out_of_its_environment(monkeypatch):
    for name, value in {**TOKENS, **OLD_KEYS}.items():
        monkeypatch.setenv(name, value)
    assert admin_api.hold_credentials() == sorted(OLD_KEYS)
    assert not [n for n in os.environ if n in {**TOKENS, **OLD_KEYS}]
    assert admin_api.credentials() == TOKENS and admin_api.Client().configured() == {'github': True}
    text = admin_api.scrub(f'x {TOKENS["AI_MANAGER_GITHUB_ADMIN_TOKEN"]}')
    assert TOKENS['AI_MANAGER_GITHUB_ADMIN_TOKEN'] not in text
    assert admin_api.hold_credentials() == [] and admin_api.credentials() == TOKENS  # a second application in this process
