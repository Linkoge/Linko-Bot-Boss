"""Rename through Main and its actual authenticated peer route, with disposable Git and SQLite."""
import asyncio
import io
import json
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_connections_main import CODING, KITMINT, MAIN_IP, NODES, PEER, PEER_IP, Wire
from test_github_projects import existing_project, remote_of, run
from test_restricted import sign_in

from ai_manager import browser_driver, github_projects, machine_projects, machines, project_rename, web
from ai_manager.claude_host import Host as ClaudeHost
from ai_manager.config import Settings
from ai_manager.core import Tasks
from ai_manager.db import Database, new_id

URL = '/api/github/rename'


class GitHub:
    def __init__(self):
        self.name, self.owner = 'alpha', 'octo'
        self.credential = 'ghp_' + secrets.token_hex(18)
        self.patches, self.occupied, self.aliases, self.fail = [], set(), set(), None

    def __call__(self, method, url, headers, body, timeout):
        assert url.startswith(github_projects.API + '/repos/')
        assert headers['Authorization'] == f'Bearer {self.credential}'
        owner, name = url.rsplit('/', 2)[-2:]
        assert owner == self.owner
        repo = {'id': 123, 'full_name': f'{owner}/{self.name}'}
        if method == 'GET':
            if name in self.occupied:
                return 200, {}, {'id': 456, 'full_name': f'{owner}/{name}'}
            return (200, {}, repo) if name == self.name or name in self.aliases else (404, {}, {})
        assert method == 'PATCH' and name == self.name
        destination = json.loads(body)['name']
        self.patches.append(destination)
        if self.fail == 403:
            return 403, {}, {'message': self.credential}
        self.aliases.add(self.name)
        self.aliases.discard(destination)
        self.name = destination
        if self.fail == 'lost':
            self.fail = None
            raise TimeoutError(self.credential)
        return 200, {}, {**repo, 'full_name': f'{owner}/{self.name}'}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    shared = tmp_path / 'shared-machines.json'
    monkeypatch.setenv(machines.SHARED_ENV, str(shared))
    shared.write_text(json.dumps({'machines': [{**KITMINT, 'main': True}, CODING]}))
    github = GitHub()
    original = web.SelfUpdate
    apps = []
    for ip, role in ((MAIN_IP, 'main'), (PEER_IP, 'vm')):
        root = tmp_path / role
        projects = root / 'projects'
        projects.mkdir(parents=True)

        def updater(*args, root=root, role=role):
            made = original(*args, root=root)
            made.main = lambda: role == 'main'
            return made

        monkeypatch.setattr(web, 'SelfUpdate', updater)
        settings = Settings(data_dir=root / 'data', project_roots=(projects,), secure_cookie=False,
                            allowed_hosts=('localhost', machines.host_of(PEER)),
                            github_token_file=root / 'private' / 'github-token')
        app = web.create_app(settings, FakeServer(settings), github_fetch=github)
        app.state.machine_discovery.status = lambda ip=ip: {
            'Self': NODES[ip], 'Peer': {k: v for k, v in NODES.items() if k != ip}, 'MagicDNSSuffix': 'tail1.ts.net'}
        app.state.auth.bootstrap()
        apps.append((app, settings))
    (main, main_settings), (peer, peer_settings) = apps
    main.state.github_projects.stores['company'].write(github.credential)
    project = existing_project(peer, peer_settings)
    peer.state.db.set_setting('github_tier:' + project['id'], 'company')
    client = TestClient(main, base_url='http://localhost')
    sign_in(client, main_settings)
    wire = Wire(peer)
    packets = []
    network = SimpleNamespace(mode=None, hook=lambda op: None)

    class Network:
        def open(self, request, timeout):
            assert request.full_url == PEER + machine_projects.PATH
            if request.data:
                assert request.get_header('X-linko-project-rename') == '1'
                packet = json.loads(request.data)
                packets.append((dict(request.header_items()), packet))
                operation = packet['op']
                network.hook(operation)
                if network.mode == 'legacy':
                    raise urllib.error.HTTPError(request.full_url, 400, '', None, io.BytesIO())
                if network.mode == 'offline' or network.mode == 'unknown' and operation == 'status':
                    raise TimeoutError()
                result = wire.open(request, timeout)
                if network.mode in ('lost', 'lose contact') and operation == 'apply':
                    result.close()
                    network.mode = 'unknown' if network.mode == 'lose contact' else None
                    raise TimeoutError()
                return result
            return wire.open(request, timeout)

    monkeypatch.setattr(urllib.request, 'build_opener', lambda *handlers: Network())
    body = {'id': new_id(), 'machine': machines.shared_id(PEER), 'project': project['id'],
            'name': 'beta', 'owner': 'octo', 'repo': 'alpha', 'tier': 'company'}
    return SimpleNamespace(main=main, peer=peer, client=client, peer_settings=peer_settings, main_settings=main_settings,
                           github=github, project=project, body=body, packets=packets, network=network, wire=wire)


def post(world, body=None):
    response = world.client.post(URL, json=world.body if body is None else body)
    assert response.status_code == 200, response.text
    return response.json()


def chosen(world):
    response = world.client.get(URL)
    assert response.status_code == 200, response.text
    return response.json()['groups'][1]['projects'][0]


def test_remote_success_preserves_checkout_and_refreshes_quick_switch(world, caplog):
    old = Path(world.project['path'])
    run('git', '-C', str(old), 'remote', 'set-url', '--push', 'origin', 'https://github.com/octo/alpha.git')
    world.peer.state.registry.update(world.project['id'], world.project['revision'], {'display_name': 'My project'})
    assert chosen(world) == {'id': world.project['id'], 'name': 'My project',
                             'tier': 'company', 'owner': 'octo', 'repo': 'alpha'}
    assert world.peer.state.db.all('SELECT * FROM project_renames') == []
    result = post(world)
    assert result['result'] == 'done' and [row['status'] for row in result['steps']] == ['done'] * 4
    new = old.with_name('beta')
    assert not old.exists() and remote_of(new) == 'git@github.com:octo/beta.git'
    assert github_projects.git(new, 'remote', 'get-url', '--push', 'origin') == 'https://github.com/octo/beta.git'
    assert world.peer.state.registry.get(world.project['id'])['display_name'] == 'My project'
    view = world.client.get('/api/machines/projects').json()['machines']
    assert next(m for m in view if m['url'] == PEER)['projects'][0]['name'] == 'My project'
    assert world.github.patches == ['beta']
    assert not any(store.configured() for store in world.peer.state.github_projects.stores.values())
    records = [app.state.db.all('SELECT * FROM project_renames') for app in (world.main, world.peer)]
    assert world.github.credential not in json.dumps([records, world.packets, result, caplog.text])
    assert any(packet['op'] == 'apply' for _, packet in world.packets)
    assert world.peer.state.db.all('SELECT id FROM projects') == [{'id': world.project['id']}]


@pytest.mark.parametrize('refusal, reason', [
    ('offline', 'Offline project'), ('missing', 'Project folder is offline'), ('no_origin', 'No supported GitHub origin'),
    ('running', 'Task or execution running'), ('execution', 'Task or execution running'),
    ('deploy', 'Saved deploy setup or pending deploy uses the folder path'),
    ('pending_deploy', 'Saved deploy setup or pending deploy uses the folder path'),
    ('own', "Bot Boss's own checkout"),
])
def test_remote_refusals_are_listed_and_cannot_be_submitted(world, monkeypatch, refusal, reason):
    path, project = Path(world.project['path']), world.project['id']
    db, pipeline = world.peer.state.db, world.peer.state.github_projects.pipeline
    if refusal == 'offline':
        db.set_setting('github_tier:' + project, 'offline')
    elif refusal == 'missing':
        path.rename(path.with_name('elsewhere'))
    elif refusal == 'no_origin':
        run('git', '-C', str(path), 'remote', 'set-url', 'origin',
            f'https://{world.github.credential}@github.com/octo/alpha.git')
    elif refusal == 'running':
        task = Tasks(db).add(project, 'running')
        db.run("UPDATE tasks SET state='running' WHERE id=?", (task['id'],))
    elif refusal == 'execution':
        db.run("INSERT INTO executions(id,project_id,agent_id,status,started_at) VALUES(?,?,'manager','running',?)",
               (new_id(), project, time.time()))
    elif refusal == 'deploy':
        db.set_setting('deploy_setup:' + project, {'service': 'a.service'})
    elif refusal == 'pending_deploy':
        pipeline.root.mkdir(exist_ok=True)
        (pipeline.root / 'request.json').write_text('{}')
    elif refusal == 'own':
        monkeypatch.setattr(github_projects, 'CODE_ROOT', path)
    assert chosen(world)['reason'] == reason
    refused = world.client.post(URL, json=world.body)
    assert refused.status_code == 409 and refused.json()['detail'] == reason
    assert world.github.patches == []
    assert world.github.credential not in refused.text + json.dumps(world.packets)


@pytest.mark.parametrize('state,reason', [('legacy', 'Machine needs an update'), ('offline', 'Machine offline')])
def test_unsupported_or_offline_machine_keeps_its_cached_projects(world, state, reason):
    world.main.state.machine_directory.record(PEER, 'online', machine_projects.own_projects(world.peer.state.db))
    world.network.mode = state
    assert chosen(world)['reason'] == reason
    assert world.client.post(URL, json=world.body).status_code == 409
    assert world.github.patches == []


def test_destination_must_be_free_on_both_machines(world):
    old = Path(world.project['path'])
    old.with_name('beta').mkdir()
    response = world.client.post(URL, json=world.body)
    assert response.status_code == 409 and 'destination folder' in response.text
    old.with_name('beta').rmdir()
    world.github.occupied.add('beta')
    response = world.client.post(URL, json=world.body)
    assert response.status_code == 409 and 'taken on GitHub' in response.text
    assert world.github.patches == []


def test_github_refusal_never_calls_apply(world, caplog):
    world.github.fail = 403
    result = post(world)
    assert result['result'] == 'failed'
    assert [r['status'] for r in result['steps']] == ['failed', 'not run', 'not run', 'not run']
    assert [row['op'] for _, row in world.packets] == ['validate']
    assert world.github.name == 'alpha' and Path(world.project['path']).is_dir()
    assert world.github.credential not in caplog.text + json.dumps(result)


@pytest.mark.parametrize('failure', ['origin_changed', 'task_started', 'destination_taken', 'database'])
def test_vm_failure_rolls_back_github_after_definite_local_failure(world, monkeypatch, failure):
    old = Path(world.project['path'])

    def hook(op):
        if op != 'apply':
            return
        if failure == 'origin_changed':
            run('git', '-C', str(old), 'remote', 'set-url', 'origin', 'git@github.com:octo/another.git')
        if failure == 'task_started':
            db = world.peer.state.db
            task = Tasks(db).add(world.project['id'], 'unexpected')
            db.run("UPDATE tasks SET state='running' WHERE id=?", (task['id'],))
        if failure == 'destination_taken':
            old.with_name('beta').mkdir()
        if failure == 'database':
            def reject(*args, **kwargs):
                raise RuntimeError('cannot update')
            monkeypatch.setattr(world.peer.state.github_projects, 'update_project', reject)

    world.network.hook = hook
    result = post(world)
    assert result['result'] == 'failed' and world.github.patches == ['beta', 'alpha']
    assert {s['step']: s['status'] for s in result['steps']}['rename GitHub repository back'] == 'rolled back'
    assert old.is_dir()
    if failure != 'destination_taken':
        assert not old.with_name('beta').exists()
    assert remote_of(old).endswith('/another.git' if failure == 'origin_changed' else '/alpha.git')


def test_lost_success_reply_is_checked_and_duplicate_apply_is_harmless(world):
    world.network.mode = 'lost'
    assert post(world)['result'] == 'done'
    assert [p['op'] for _, p in world.packets] == ['validate', 'status', 'apply', 'status']
    apply = next(p for _, p in world.packets if p['op'] == 'apply')
    for _ in range(2):
        state, reply = machine_projects.rename_exchange(PEER, apply)
        assert state == 'online' and reply['state'] == 'done'
    assert post(world, {'id': world.body['id']})['result'] == 'done'
    assert world.github.patches == ['beta']
    assert world.peer.state.db.one("SELECT COUNT(*) AS count FROM events WHERE kind='project.renamed'")['count'] == 1


def test_unknown_host_outcome_is_resumable_on_main_after_restart(world):
    world.network.mode = 'lose contact'
    result = post(world)
    assert result['result'] == 'pending' and 'GitHub was renamed' in result['message']
    assert not Path(world.project['path']).exists() and world.github.name == 'beta'
    assert world.client.get(URL).json()['pending'][0]['id'] == world.body['id']
    world.network.mode = None
    service = world.main.state.github_projects
    service.db = Database(world.main_settings.db_path)
    restarted = project_rename.Main(service, project_rename.Host(service), world.main.state.machine_directory)
    assert restarted.submit([{**CODING, 'id': machines.shared_id(PEER)}], {'id': world.body['id']})['result'] == 'done'
    assert world.github.patches == ['beta']


def test_lost_rollback_reply_is_checked_before_retrying_github(world):
    def hook(op):
        if op == 'apply':
            world.github.fail = 'lost'
            Path(world.project['path']).with_name('beta').mkdir()
    world.network.hook = hook
    result = post(world)
    assert result['result'] == 'pending' and 'GitHub rollback is unconfirmed' in result['message']
    assert world.github.name == 'alpha'
    result = post(world, {'id': world.body['id']})
    assert result['result'] == 'failed' and world.github.patches == ['beta', 'alpha']
    assert any(step['status'] == 'rolled back' and step['step'] == 'rename GitHub repository back'
               for step in result['steps'])


def test_missing_matching_tier_on_main_disables_the_project(world):
    main = world.main.state.github_projects
    main.store.write('ghp_' + secrets.token_hex(18))
    main.stores['company'].remove()
    assert chosen(world)['reason'] == 'No Company GitHub token on Main'
    response = world.client.post(URL, json=world.body)
    assert response.status_code == 409 and 'No GitHub token is saved for Company' in response.text
    assert world.github.patches == []


def test_unknown_github_reply_resumes_by_repository_identity(world):
    world.github.fail = 'lost'
    assert post(world)['result'] == 'pending' and world.github.name == 'beta'
    assert Path(world.project['path']).exists()
    assert post(world, {'id': world.body['id']})['result'] == 'done'
    assert world.github.patches == ['beta']


def test_host_restart_after_folder_move_is_recovered_without_duplicate_project(world, monkeypatch):
    service = world.peer.state.github_projects
    rename = github_projects.fence.rename_checkout

    class Stopped(BaseException):
        pass

    def interrupt(source, destination):
        rename(source, destination)
        raise Stopped

    host = project_rename.Host(service)
    project, name = world.body['project'], world.body['name']
    checked = host.inspect(project, name)
    monkeypatch.setattr(github_projects.fence, 'rename_checkout', interrupt)
    with pytest.raises(Stopped):
        host.apply(world.body['id'], project, name, checked['snapshot'])
    assert host.status(world.body['id'], project)['state'] == 'applying'
    service.registry.discover()
    assert [row['id'] for row in service.registry.list()] == [project]
    monkeypatch.setattr(github_projects.fence, 'rename_checkout', rename)
    service.db = Database(world.peer_settings.db_path)
    restarted = project_rename.Host(service)
    restarted.recover()
    assert restarted.status(world.body['id'], project)['state'] == 'done'
    assert service.registry.get(project)['name'] == 'beta'


def test_owner_and_peer_authorization_are_independent(world):
    unauthenticated = TestClient(world.main, base_url='http://localhost')
    assert unauthenticated.get(URL).status_code == 401
    assert unauthenticated.post(URL, json=world.body).status_code == 401
    assert world.client.post(URL, json=world.body, headers={'X-CSRF-Token': ''}).status_code == 403
    assert world.client.post(URL, json=world.body, headers={browser_driver.BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
    owner_on_vm = TestClient(world.peer, base_url='http://localhost')
    sign_in(owner_on_vm, world.peer_settings)
    assert owner_on_vm.post(URL, json=world.body).status_code == 403
    headers = {machine_projects.RENAME_HEADER: '1'}
    packet = {'op': 'catalog', 'version': 1}
    assert owner_on_vm.post(machine_projects.PATH, headers=headers, json=packet).status_code == 403
    stranger = TestClient(world.peer, base_url=PEER, client=(PEER_IP, 12345))
    assert stranger.post(machine_projects.PATH, headers=headers, json=packet).status_code == 401
    assert world.wire.client.post(machine_projects.PATH, headers={**headers, 'cf-ray': 'fake'}, json=packet).status_code == 401
    assert world.github.patches == []


@pytest.mark.parametrize('body', [
    b'{"op":"catalog","version":1,"version":1}', b'{"op":"catalog","version":true}',
    b'{"op":"catalog","version":1,"token":"secret"}', b'{"op":"validate","version":1,"project":"abc","name":"../x"}',
    b'{"op":"apply","version":1,"id":"bogus","project":"abc","name":"xyz","snapshot":[]}', b'[]', b'{',
])
def test_malformed_peer_packets_are_rejected_without_reflecting_input(world, body):
    response = world.wire.client.post(machine_projects.PATH, headers={machine_projects.RENAME_HEADER: '1'}, content=body)
    assert response.status_code == 400 and response.json() == {'detail': 'Invalid project rename request'}
    assert world.peer.state.db.all('SELECT * FROM project_renames') == []


def test_rename_peer_is_size_bounded_and_disjoint_from_reads(world):
    headers = {machine_projects.RENAME_HEADER: '1'}
    assert world.wire.client.post(machine_projects.PATH, headers=headers, content=b' ' * 2049).status_code == 413
    answer = world.wire.client.post(machine_projects.PATH, headers={**headers, machine_projects.READ_HEADER: '1'}, json={})
    assert answer.status_code == 400


def test_main_local_rename_moves_wiki_and_every_chat_session_in_the_same_transaction(world):
    project = existing_project(world.main, world.main_settings)
    project_id = project['id']
    service = world.main.state.github_projects
    db, chat = service.db, world.main.state.chat
    db.set_setting('github_tier:' + project_id, 'company')
    old = Path(project['path'])
    root = old / 'Wiki'
    root.mkdir()
    (root / 'Note.md').write_text('Wiki content')
    task = Tasks(db).add(project_id, 'prior task')
    db.run('UPDATE tasks SET workspace=? WHERE id=?', (str(old / 'worktree'), task['id']))
    open_chat = chat.conversation(project_id)['id']
    parked, archived = new_id(), new_id()
    other = new_id()
    with db.transaction() as conn:
        for cid, context in ((parked, 'chat:' + parked), (archived, 'archive:' + archived)):
            conn.execute('INSERT INTO conversations(id,context,project_id,thread_id,session_cwd,created_at) VALUES(?,?,?,?,?,?)',
                         (cid, context, project_id, 'thread-' + cid, str(old), time.time()))
        conn.execute('UPDATE conversations SET thread_id=?,session_cwd=? WHERE id=?', ('thread-open', str(old), open_chat))
        conn.execute('INSERT INTO chat_archives VALUES(?,?,?)', (archived, 'Archived', time.time()))
        conn.execute('INSERT INTO conversations(id,context,session_cwd,created_at) VALUES(?,?,?,?)',
                     (other, 'global', str(old) + '-another', time.time()))
        for cid in (open_chat, parked, archived):
            conn.execute("INSERT INTO messages VALUES(?,?, 'user',?,'completed',NULL,?)",
                         (new_id(), cid, f'Working in {old}', time.time()))
        conn.execute('INSERT INTO wiki_file_roots VALUES(?,?)', (project_id, str(root)))
        conn.execute('INSERT INTO wiki_file_heads VALUES(?,?,?,?)', (project_id, str(root), 'Note.md', 'one'))
        conn.execute('INSERT INTO wiki_file_pending VALUES(?,?,?,?)', (project_id, str(root), 'Later.md', '{}'))
        conn.execute('INSERT INTO wiki_versions VALUES(?,?,?,?,?,?,?,?,?)',
                     (project_id, str(root), 'Note.md', 0, 'one', 'Wiki content', 0, 'edit', time.time()))
    db.set_setting('wiki_migration:' + project_id, {'root': str(root), 'sources': {str(root): True}, 'protected': []})
    result = post(world, {**world.body, 'machine': 'here', 'project': project_id})
    assert result['result'] == 'done'
    new = old.with_name('beta')
    assert (new / 'Wiki' / 'Note.md').read_text() == 'Wiki content'
    assert db.setting('wiki_migration:' + project_id)['root'] == str(new / 'Wiki')
    assert list(db.setting('wiki_migration:' + project_id)['sources']) == [str(new / 'Wiki')]
    for table in ('wiki_file_roots', 'wiki_file_heads', 'wiki_file_pending', 'wiki_versions'):
        assert db.one(f'SELECT root FROM {table}')['root'] == str(new / 'Wiki')
    assert db.one('SELECT workspace FROM tasks WHERE id=?', (task['id'],))['workspace'] == str(new / 'worktree')
    for cid, thread in ((open_chat, 'thread-open'), (parked, 'thread-' + parked), (archived, 'thread-' + archived)):
        assert db.one('SELECT thread_id,session_cwd FROM conversations WHERE id=?', (cid,)) == {
            'thread_id': thread, 'session_cwd': str(new)}
        assert db.one('SELECT content FROM messages WHERE conversation_id=?', (cid,))['content'] == f'Working in {old}'
    assert db.one('SELECT session_cwd FROM conversations WHERE id=?', (other,))['session_cwd'] == str(old) + '-another'
    assert world.client.get('/api/wiki/page', params={'project_id': project_id, 'path': 'Note.md'}).json()['content'] == 'Wiki content'
    new_task = Tasks(db).add(project_id, 'new task')
    db.run("UPDATE tasks SET state='done' WHERE id=?", (task['id'],))
    assert Tasks(db).claim()['id'] == new_task['id']
    assert db.one('SELECT worktree FROM executions WHERE task_id=?', (new_task['id'],))['worktree'] == str(new)


def test_claude_resume_moves_only_the_matching_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    monkeypatch.setattr('ai_manager.claude_host.scrubbed_env', lambda: {'CLAUDE_CONFIG_DIR': str(tmp_path / 'claude')})
    old, new = '/projects/old-repo', '/projects/new-repo'
    before = tmp_path / 'claude/projects/-projects-old-repo'
    after = tmp_path / 'claude/projects/-projects-new-repo'
    before.mkdir(parents=True)
    host = ClaudeHost(tmp_path / 'host', 'unused', native=False)
    try:
        params = {'cwd': old, 'model': 'claude-sonnet-5-6'}
        started = asyncio.run(host.rpc_thread_start(params))['thread']['id']
        thread = host.load(started)
        host.save({**thread, 'session': True})
        (before / f'{started}.jsonl').write_text('{"cwd":"/projects/old-repo","historical":"keep the bytes"}\n')
        (before / 'another-session.jsonl').touch()
        expected = (before / f'{started}.jsonl').read_bytes()
        result = asyncio.run(host.rpc_thread_resume({**params, 'cwd': new, 'threadId': started}))
        assert result['thread']['id'] == started and host.load(started)['cwd'] == new
        assert (after / f'{started}.jsonl').read_bytes() == expected
        assert (before / 'another-session.jsonl').exists()
    finally:
        host.socket.parent.rmdir()


def test_reopened_parked_chat_resumes_on_renamed_checkout(world, monkeypatch):
    chat = world.peer.state.chat
    project_id = world.project['id']
    seen = []
    original = chat.server.thread

    async def track(cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        seen.append((str(cwd), thread_id))
        return await original(cwd, instructions, thread_id, model, dynamic_tools)

    monkeypatch.setattr(chat.server, 'thread', track)

    async def send(text):
        conversation = chat.conversation(project_id)
        await chat.submit(project_id, text, conversation_id=conversation['id'], typed=True)
        await asyncio.gather(*chat.jobs.values())
        return chat.conversation(project_id)

    first = asyncio.run(send('First project chat'))
    assert first['thread_id']
    chat.office.new(project_id)
    second = asyncio.run(send('Second project chat'))
    assert second['id'] != first['id'] and second['thread_id'] != first['thread_id']
    assert post(world)['result'] == 'done'
    new = str(Path(world.project['path']).with_name('beta'))
    assert asyncio.run(send('Continue second chat'))['thread_id'] == second['thread_id']
    async def open_first():
        chat.office.open(project_id, first['id'])
    asyncio.run(open_first())
    assert asyncio.run(send('Continue first chat'))['thread_id'] == first['thread_id']
    assert (new, first['thread_id']) in seen and (new, second['thread_id']) in seen
