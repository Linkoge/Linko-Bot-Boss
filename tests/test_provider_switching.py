"""Instance-local provider routing exercised with disposable SQLite and controlled providers."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_chat_compaction import CompactServer, seed, settle
from test_restricted import sign_in

from ai_manager import chat_memory, instance_sync, model_settings, provider_settings
from ai_manager.config import Settings
from ai_manager.providers import ClaudeServer, ProviderServer, provider_of
from ai_manager.web import create_app
from scripts.worker_socket import validate


CLAUDE = 'claude-sonnet-9-9'
CODEX = 'test-model'


class Controlled(CompactServer):
    def __init__(self, settings, provider):
        super().__init__(settings)
        self.name = provider
        self.catalog = [m for m in self.catalog if m['model'] == {'claude': CLAUDE, 'codex': CODEX}[provider]]
        self.turns = []
        self.thread_starts = []

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        native = await super().thread(cwd, instructions, thread_id, model, dynamic_tools)
        if instructions.startswith(chat_memory.INSTRUCTIONS):
            return native
        self.thread_starts.append(thread_id)
        return native if thread_id else f'{self.name}-{native}'

    async def request(self, method, params, timeout=30):
        if method == 'turn/start':
            self.turns.append(params)
        return await super().request(method, params, timeout)


def providers(settings, native=False):
    return ProviderServer(settings, native, backends={name: Controlled(settings, name)
                                                     for name in ('codex', 'claude')})


@pytest.mark.asyncio
async def test_switches_chat_worker_and_compaction_with_history_and_retained_running_pin(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_WORKER_ISOLATION', 'off')
    project_path = tmp_path / 'project'
    project_path.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    server = providers(settings)
    entered, release = asyncio.Event(), asyncio.Event()

    def worker_factory(settings, native=False):
        worker = providers(settings, native)
        backend = worker.backend('claude')
        request = backend.request

        async def pause_first_turn(method, params, timeout=30):
            if method == 'turn/start' and not release.is_set():
                entered.set()
                await release.wait()
            return await request(method, params, timeout)
        backend.request = pause_first_turn
        return worker

    app = create_app(settings, server, worker_factory)
    db, chat, core = app.state.db, app.state.chat, app.state.core
    project = app.state.registry.add(project_path)['id']
    conversation = chat.conversation(project)['id']
    claimed = None
    for index, (provider, model) in enumerate((('claude', CLAUDE), ('codex', CODEX), ('claude', CLAUDE))):
        assert all(check['ready'] for check in (await provider_settings.readiness(
            settings, providers, providers, provider)).values())
        model_settings.update_default(db, index, provider)
        receipt = await chat.submit(project, f'Owner request {index}')
        await asyncio.wait_for(chat.jobs[receipt['execution_id']], 5)
        row = db.one('SELECT thread_id,conversation_id,model,status FROM executions WHERE id=?',
                     (receipt['execution_id'],))
        assert (row['conversation_id'], row['model'], row['status']) == (conversation, model, 'completed')
        backend = server.backend(provider)
        assert backend.thread_starts[-1] is None
        prompt = json.loads(backend.turns[-1]['input'][0]['text'])
        assert [m['content'] for m in prompt['conversation_history'] if m['role'] == 'user'] == [
            f'Owner request {earlier}' for earlier in range(index)]
        assert db.one('SELECT COUNT(DISTINCT thread_id) AS n FROM executions WHERE agent_id="manager"')['n'] == index + 1

        task = await app.state.scheduler.manager_action(project, {
            'tool': 'manager_action', 'callId': f'switch-{index}', 'manager_execution_id': f'fixture-{index}',
            'conversation_id': conversation, 'arguments': {'action': 'delegate', 'objective': f'Worker job {index}'},
        })
        assert task['worker_route']['model'] == model
        if claimed is None:
            claimed = core.tasks.claim()
            running = asyncio.create_task(core._run(claimed))
            await asyncio.wait_for(entered.wait(), 5)
        else:
            if index == 1:
                assert not running.done()
                release.set()
                await asyncio.wait_for(running, 5)
                worker = db.one('SELECT model,status FROM executions WHERE id=?', (claimed['lease_owner'],))
                assert (worker['model'], worker['status']) == (CLAUDE, 'completed')
            selected = core.tasks.claim()
            await asyncio.wait_for(core._run(selected), 5)
            worker = db.one('SELECT model,status FROM executions WHERE id=?', (selected['lease_owner'],))
            assert (worker['model'], worker['status']) == (model, 'completed')
        # Compact a separate chat so the manager history above remains visible.
        compact_chat = chat.conversation(None)['id']
        seed(db, compact_chat, [('user', f'Memory request {index}'), ('assistant', 'Memory response')])
        chat.compactor.start(None)
        await asyncio.wait_for(settle(chat.compactor), 5)
        assert backend.compactions[-1]['model'] == model
    assert chat.conversation(project)['id'] == conversation
    assert len(chat.history(project)['messages']) == 6


def test_switch_api_rejects_worker_login_and_keeps_main_and_kaxa_local(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_WORKER_ISOLATION', 'off')
    project = tmp_path / 'project'
    project.mkdir()
    main = Settings(data_dir=tmp_path / 'main', project_roots=(tmp_path,), secure_cookie=False)
    kaxa = Settings(data_dir=tmp_path / 'kaxa', project_path=project, project_roots=(project,), restricted=True,
                    secure_cookie=False)
    config = {'instances': [{'name': 'KAXA', 'data': str(kaxa.data_dir)}]}
    main_app, kaxa_app = (create_app(settings, providers(settings), providers) for settings in (main, kaxa))
    path = main.data_dir / 'deploy' / 'installed.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(config))
    fail_worker = True
    real_readiness = provider_settings.readiness

    async def readiness(settings, manager_factory, worker_factory, provider):
        def workers(settings, native):
            server = worker_factory(settings, native)
            if settings.data_dir == kaxa.data_dir and fail_worker:
                async def worker_login(tag):
                    raise ValueError('Run claude auth login as the isolated worker user.')
                server.backend('claude').check_worker_login = worker_login
            return server
        return await real_readiness(settings, providers, workers, provider)

    monkeypatch.setattr(provider_settings, 'readiness', readiness)
    main_db, kaxa_db = main_app.state.db, kaxa_app.state.db
    with TestClient(main_app, base_url='http://localhost') as owner, TestClient(kaxa_app, base_url='http://localhost') as worker:
        sign_in(owner, main)
        sign_in(worker, kaxa)
        route = '/api/model-settings/default-provider'
        body = {'provider': 'claude', 'revision': 0}
        before = kaxa_db.setting(model_settings.KEY)
        rejected = worker.put(route, json=body)
        assert rejected.status_code == 409
        assert rejected.json()['readiness']['manager']['ready']
        assert 'isolated worker' in rejected.json()['readiness']['worker']['reason']
        assert kaxa_db.setting(model_settings.KEY) == before
        fail_worker = False
        assert worker.put(route, json=body).status_code == 200
        assert worker.put(route, json=body).status_code == 409
        assert owner.get('/api/model-settings').json()['routing']['default_provider'] == 'codex'
        assert owner.put(route, json={'provider': 'codex', 'revision': 0}).status_code == 200
        assert not instance_sync.push(main_db, main.data_dir)
        routing = worker.get('/api/model-settings').json()['routing']
        assert routing['effective'] == dict.fromkeys(('manager', 'worker', 'compaction'), 'claude')


@pytest.mark.asyncio
async def test_old_exact_choices_and_pool_survive_switch_until_reset(tmp_path):
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    app = create_app(settings, providers(settings), providers)
    db, server = app.state.db, app.state.chat.server
    pair = {'model': CODEX, 'effort': 'high'}
    db.set_setting('model_routes', {'interactive': pair, 'execution': pair})
    db.set_setting(chat_memory.SETTINGS_KEY, {'model': CODEX, 'effort': 'high', 'threshold_tokens': 123000})
    db.set_setting('model_settings:claude', {'revision': 0, 'manager': pair,
                                           'bot': {'mode': 'manual', 'manual': pair}})
    old = model_settings.global_choice(db.setting)
    model_settings.update_default(db, 0, 'claude')
    assert model_settings.manager_route(db) == old['manager']
    assert model_settings.delegation(db, server)['model'] == CODEX
    assert await chat_memory.route(db, server) == pair
    assert db.setting('model_routes')['interactive'] == pair
    assert chat_memory.reset_route(db, 0)['threshold_tokens'] == 123000
    assert (await chat_memory.route(db, server))['model'] == CLAUDE
    assert model_settings.manager_route(db) == pair
    model_settings.update_default(db, 1, reset=('manager', 'worker'))
    assert model_settings.active(db) == 'claude'
    assert provider_of(model_settings.delegation(db, server)['model']) == 'claude'
    # A legacy picker save showing the defaults must retain inheritance.
    shown = model_settings.current(db, server)
    model_settings.save(db, server, shown)
    model_settings.update_default(db, 3, 'codex')
    assert model_settings.active(db) == 'codex'
    assert model_settings.delegation(db, server)['model'] == CODEX


def test_manager_only_project_record_keeps_its_pair_and_inherits_missing_worker_role(tmp_path):
    project_path = tmp_path / 'project'
    project_path.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    app = create_app(settings, providers(settings), providers)
    db, server = app.state.db, app.state.chat.server
    project = app.state.registry.add(project_path)['id']
    pair = {'model': CODEX, 'effort': 'high'}
    db.set_setting(model_settings.KEY + ':' + project, {'revision': 1, 'manager': pair})
    assert model_settings.manager_route(db, project) == pair
    assert model_settings.delegation(db, server, project_id=project)['model'] == CODEX
    model_settings.update_default(db, 0, 'claude')
    assert model_settings.manager_route(db, project) == pair
    assert model_settings.delegation(db, server, project_id=project)['model'] == CLAUDE
    model_settings.update_default(db, 1, reset=('manager',), project_id=project)
    assert 'worker' not in model_settings.scoped_choice(db, project)
    assert model_settings.active(db, project) == 'claude'


@pytest.mark.asyncio
@pytest.mark.parametrize('binary,reason', [('off', 'AI_MANAGER_CODEX=off'),
                                           ('missing-codex', 'cannot execute')])
async def test_unavailable_provider_explains_disabled_or_missing_cli(tmp_path, monkeypatch, binary, reason):
    monkeypatch.setenv('AI_MANAGER_WORKER_ISOLATION', 'off')
    settings = Settings(data_dir=tmp_path, codex_bin=binary if binary == 'off' else str(tmp_path / binary))
    checks = await provider_settings.readiness(settings, ProviderServer, ProviderServer, 'codex')
    assert all(not check['ready'] and reason in check['reason'] for check in checks.values())


@pytest.mark.asyncio
async def test_claude_checks_worker_launcher_without_credential_arguments(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    server = ClaudeServer(settings, native=True)
    server.isolate(SimpleNamespace(user='worker-fixture', socket_client=('launcher',),
                                   wrap=lambda program, args, tag: ['run', '--tag', tag, program, '--', *args]), 'check')
    observed = []

    def signed_out(command, **kwargs):
        validate(command, {}, tmp_path)
        observed.append(command)
        return SimpleNamespace(stdout=b'{"loggedIn": false}', stderr=b'', returncode=1)

    monkeypatch.setattr('ai_manager.providers.subprocess.run', signed_out)
    with pytest.raises(ValueError, match='claude auth login as the isolated worker user worker-fixture'):
        await server.check_worker_login('check')
    assert observed == [['run', '--tag', 'check', 'claude', '--', 'auth', 'status', '--json']]
    with pytest.raises(ValueError, match='not allowed'):
        validate(['run', '--tag', 'check', 'claude', '--', 'auth', 'login'], {}, tmp_path)
