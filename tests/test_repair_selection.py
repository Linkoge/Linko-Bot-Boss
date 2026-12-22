"""The emergency host agent runs on the worker provider: app dispatch, the durable copy, launcher versions, bootstrap."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_model_settings import CLAUDE_AUTO, SOL, SONNET, CatalogServer, codex_worker
from test_model_settings import system as system_fixture
from test_project_worker_models import GLOBAL, pick, toggle, two_projects
from test_web import sign_in

from ai_manager.chat import Chat
from ai_manager.model_settings import RouteBlocked, save_worker_provider, update_default
from ai_manager.repair_agent import agent_status, compact_summary
from ai_manager.web import create_app
from scripts.emergency_repair import (
    CODEX_ONLY_ROOT_PROTOCOL,
    PROVIDERS,
    SELECTION_PROTOCOL,
    UPDATE_LAUNCHER,
    WORKER_PROVIDER,
    ProviderFailure,
    Repair,
    atomic,
)

system = system_fixture
ROOT = Path(__file__).resolve().parents[1]
RATIONALE = 'High reasoning fits the cross-service dependency and rollback risk.'
ON_CLAUDE = {'model': SONNET, 'effort': 'high', 'rationale': RATIONALE}
ON_CODEX = {'model': SOL, 'effort': 'high', 'rationale': RATIONALE}
READY = {provider: {'ready': True, 'reason': ''} for provider in PROVIDERS}


def installed(data, *, protocol=SELECTION_PROTOCOL, as_root=False, states=READY, launcher=None):
    """A host agent as the installer and its first tick leave it; `launcher` is where a root-owned copy would live."""
    repair = Repair(data, {'repo': str(data), 'as_root': as_root, 'codex_bin': sys.executable, 'claude_bin': sys.executable})
    atomic(repair.root / 'installed.json', repair.config)
    beat = {'selection_protocol': protocol, 'as_root': as_root}
    atomic(repair.root / 'heartbeat.json', {**beat, 'providers': states} if protocol >= 3 else beat)
    text = (ROOT / 'scripts/emergency_repair.py').read_text()
    (launcher or repair.root / 'launcher.py').write_text(
        text.replace(f'\nSELECTION_PROTOCOL = {SELECTION_PROTOCOL}\n', f'\nSELECTION_PROTOCOL = {protocol}\n'))
    return repair


def root_launcher(system, monkeypatch, **kwargs):
    data = system[2].data_dir
    path = data / 'root-launcher.py'
    for module in ('scripts.emergency_repair', 'ai_manager.emergency_repair'):
        monkeypatch.setattr(module + '.ROOT_LAUNCHER', path)
    return installed(data, as_root=True, launcher=path, **kwargs)


async def ask(system, key, project=None, objective='Repair a VM', internal=False, **arguments):
    *_, chat, _, scheduler = system
    return await scheduler.manager_action(project, {
        'tool': 'manager_action', 'callId': key, 'manager_execution_id': key, 'internal': internal,
        'conversation_id': chat.conversation(project)['id'],
        'arguments': {'action': 'emergency_repair', 'objective': objective, **arguments}})


async def prompt(system, message, chat=None):
    server, chat = system[3], chat or system[4]
    await chat.submit(None, message)
    await asyncio.wait_for(asyncio.gather(*chat.jobs.values()), timeout=5)
    return json.loads(server.prompts[-1])


# ---- app requests --------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize('worker,args,other,title', [(CLAUDE_AUTO, ON_CLAUDE, ON_CODEX, 'Claude'),
                                                     (codex_worker(), ON_CODEX, ON_CLAUDE, 'Codex')])
async def test_app_requests_follow_the_worker_provider_and_stay_pinned(system, worker, args, other, title):
    db, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    pick(db, server, manager=GLOBAL, worker=worker)
    with pytest.raises(RouteBlocked, match=f'Workers use {title}, so the emergency agent does too'):
        await ask(system, 'other', **other)
    row = await ask(system, 'mine', **{**args, 'rationale': '  ' + RATIONALE})
    assert row['selection'] == {'provider': worker['provider'], **args}
    assert (row['provider'], row['model'], row['effort']) == (worker['provider'], args['model'], 'high')
    assert RATIONALE in row['notices'][0] and row['execution_attempts'] == [] and 'bootstrap' not in row
    # A later worker switch changes neither the accepted request nor a repeated submission of it.
    pick(db, server, worker=codex_worker() if worker is CLAUDE_AUTO else CLAUDE_AUTO)
    assert (await ask(system, 'mine', **other))['selection'] == row['selection']
    seen = []
    repair.healthy = lambda: False
    repair.run(lambda row, lock: seen.append((row['provider'], row['model'], row['effort'])) or 'Done')
    assert seen == [(worker['provider'], args['model'], 'high')]
    assert (await ask(system, 'after', **other))['provider'] != worker['provider']


@pytest.mark.asyncio
async def test_each_chat_uses_its_projects_effective_worker_provider(system):
    db, _, settings, server, *_ = system
    one, two = two_projects(system)
    installed(settings.data_dir)
    pick(db, server, manager=GLOBAL, worker=codex_worker())
    toggle(db, one, True)
    pick(db, server, one, worker=CLAUDE_AUTO)
    assert (await ask(system, 'one', one, **ON_CLAUDE))['provider'] == 'claude'
    assert (await ask(system, 'two', two, **ON_CODEX))['provider'] == 'codex'
    with pytest.raises(RouteBlocked, match='Workers use Codex'):
        await ask(system, 'all', **ON_CLAUDE)


@pytest.mark.asyncio
async def test_tier_resolves_to_its_newest_installed_version(system):
    db, _, settings, server, *_ = system
    installed(settings.data_dir)
    pick(db, server, worker=CLAUDE_AUTO)
    newest = 'claude-sonnet-5-16'
    server.catalog.append({**next(m for m in server.catalog if m['model'] == SONNET), 'model': newest})
    for key, model in (('tier', 'Sonnet'), ('older', SONNET)):
        assert (await ask(system, key, **{**ON_CLAUDE, 'model': model}))['selection']['model'] == newest


@pytest.mark.asyncio
async def test_incomplete_or_unsupported_requests_are_refused_without_a_receipt(system, monkeypatch):
    db, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    pick(db, server, worker=CLAUDE_AUTO)
    for key, changes, match in (
            ('no_model', {'model': None}, 'Choose a Claude model'),
            ('no_effort', {'effort': None}, 'reasoning effort'),
            ('odd_effort', {'effort': 'extreme'}, 'Cannot use the selected Claude'),
            ('unknown', {'model': 'claude-unlisted-9'}, 'Cannot use the selected Claude'),
            ('blank_reason', {'rationale': ' '}, 'rationale'),
            ('long_reason', {'rationale': 'x' * 241}, 'rationale'),
            ('provider', {'provider': 'codex'}, 'Workers use Claude')):
        with pytest.raises(RouteBlocked, match=match):
            await ask(system, key, **{**ON_CLAUDE, **changes})

    async def offline():
        raise ValueError('not signed in')

    monkeypatch.setattr(server, 'start', offline)
    with pytest.raises(RouteBlocked, match='Cannot load the Claude model catalog: not signed in'):
        await ask(system, 'offline', **ON_CLAUDE)
    assert not repair.records()


@pytest.mark.asyncio
@pytest.mark.parametrize('worker,args', [(CLAUDE_AUTO, ON_CLAUDE), (codex_worker(), ON_CODEX)])
async def test_unready_host_runtime_is_named_and_never_replaced_by_the_other_provider(system, monkeypatch, worker, args):
    db, _, _, server, *_ = system
    provider = worker['provider']
    reason = f'{provider.title()} is not signed in for the root host agent. The owner runs: sudo example'
    repair = root_launcher(system, monkeypatch, states={**READY, provider: {'ready': False, 'reason': reason}})
    pick(db, server, worker=worker)
    with pytest.raises(RouteBlocked, match='is not signed in for the root host agent'):
        await ask(system, 'unready', **args)
    assert not repair.records()
    context = (await prompt(system, 'Can you fix the host?'))['context']['emergency_agent']
    assert context == {'provider': provider, 'available': False, 'instruction': reason}


@pytest.mark.asyncio
async def test_manager_context_tracks_worker_provider_and_launcher(system):
    db, registry, settings, server, chat, *_ = system
    pick(db, server, manager=GLOBAL, worker=codex_worker())
    first = (await prompt(system, 'Hello'))['context']
    assert first['emergency_agent']['available'] is False and 'install_repair.py' in first['emergency_agent']['instruction']
    assert 'privileged_administration' not in first
    restored = Chat(db, registry, server)
    assert await prompt(system, 'Keep talking', restored) == {'message': 'Keep talking'}
    installed(settings.data_dir)
    context = (await prompt(system, 'And now?', restored))['context_updates']['emergency_agent']
    assert context['available'] is True and context['provider'] == 'codex' and 'rationale' in context['instruction']
    pick(db, server, worker=CLAUDE_AUTO)
    context = (await prompt(system, 'On Claude?', restored))['context_updates']['emergency_agent']
    assert context['provider'] == 'claude' and context['available'] is True and 'bootstrap' not in context


# ---- the durable copy for unattended requests ----------------------------------------------------------------------
def test_every_global_worker_change_updates_the_durable_provider(system):
    db, _, settings, server, *_ = system
    one, _ = two_projects(system)
    path = settings.data_dir / 'repair' / WORKER_PROVIDER
    pick(db, server, manager=GLOBAL, worker=CLAUDE_AUTO)
    assert not path.parent.exists()  # no host agent spool (restricted instances): nothing is created
    save_worker_provider(db)
    repair = Repair(settings.data_dir, {'repo': 'x'})
    assert repair.worker_provider() == 'claude'
    assert set(json.loads(path.read_text())) == {'provider', 'updated_at'} and path.stat().st_mode & 0o777 == 0o600
    pick(db, server, worker=codex_worker())
    assert repair.worker_provider() == 'codex'
    toggle(db, one, True)
    pick(db, server, one, worker=CLAUDE_AUTO)
    assert repair.worker_provider() == 'codex'  # a locked project never moves the global choice
    revision = pick(db, server)['revision']
    update_default(db, revision, 'claude', reset=('worker',))
    assert repair.worker_provider() == 'claude'


@pytest.mark.parametrize('provider', PROVIDERS)
def test_watchdog_and_terminal_requests_use_the_saved_provider_with_the_app_down(tmp_path, monkeypatch, provider):
    from scripts import emergency_repair as launcher
    repair = Repair(tmp_path / 'data', {'repo': str(tmp_path), 'conversation_id': 'origin', 'auto_detect': True,
                                        'stuck_seconds': 1, 'provider': 'codex', 'model': 'old-installer-model'})
    atomic(repair.root / 'installed.json', repair.config)
    monkeypatch.setattr(Repair, 'healthy', lambda self: False)
    repair.save_worker_provider(provider)
    instructions = tmp_path / 'request.txt'
    instructions.write_text('Recover the application')
    launcher.main(['--data', str(repair.data), 'request', '--key', 'owner', '--conversation', 'origin',
                   '--instructions-file', str(instructions)])
    seen = []
    assert not (repair.data / 'manager.sqlite3').exists()
    repair.run(lambda row, lock: seen.append((row['key'], row['provider'], row['model'])) or 'Fixed')
    atomic(repair.root / 'monitor.json', {'down_since': 1})
    repair.run(lambda row, lock: seen.append((row['key'], row['provider'], row['model'])) or 'Fixed')
    assert seen == [('owner', provider, None), ('watchdog:outage:1', provider, None)]


@pytest.mark.parametrize('content', [
    None, '', '{', '[]', '"claude"', '{"provider": "gemini"}', '{"provider": ["claude"]}', '{"provider": null}',
    '{"provider": "claude", "binary": "/tmp/x"}', '{"provider": "claude"}' + ' ' * 2000, 'symlink', 'directory'])
def test_missing_or_invalid_saved_provider_never_guesses(tmp_path, monkeypatch, capsys, content):
    from scripts import emergency_repair as launcher
    repair = Repair(tmp_path / 'data', {'repo': str(tmp_path), 'conversation_id': 'origin', 'auto_detect': True,
                                        'stuck_seconds': 1, 'provider': 'codex'})
    atomic(repair.root / 'installed.json', repair.config)
    path = repair.root / WORKER_PROVIDER
    if content == 'symlink':
        (tmp_path / 'elsewhere').write_text('{"provider": "claude"}')
        path.symlink_to(tmp_path / 'elsewhere')
    elif content == 'directory':
        path.mkdir()
    elif content is not None:
        path.write_text(content)
    monkeypatch.setattr(Repair, 'healthy', lambda self: False)
    with pytest.raises(ValueError, match='no provider was chosen.*model settings'):
        repair.submit('owner', 'Fix it', 'origin')
    instructions = tmp_path / 'request.txt'
    instructions.write_text('Fix it')
    with pytest.raises(SystemExit) as stopped:
        launcher.main(['--data', str(repair.data), 'request', '--key', 'k', '--conversation', 'origin',
                       '--instructions-file', str(instructions)])
    assert stopped.value.code == 1 and 'no provider was chosen' in capsys.readouterr().err
    atomic(repair.root / 'monitor.json', {'down_since': 1})
    repair.run(lambda *args: pytest.fail('No provider may be guessed'))
    assert not repair.records()
    assert 'no provider was chosen' in agent_status(repair.data)['last_error']
    if content != 'directory':
        path.unlink(missing_ok=True)
        repair.save_worker_provider('claude')
        repair.run(lambda row, lock: 'on ' + row['provider'])  # the same incident runs once the choice is saved
        assert repair.records()[0]['result'] == 'on claude'
        assert not agent_status(repair.data)['last_error']


def test_terminal_model_must_belong_to_the_worker_provider(tmp_path):
    repair = Repair(tmp_path / 'data', {'repo': str(tmp_path)})
    repair.save_worker_provider('claude')
    with pytest.raises(ValueError, match='another provider'):
        repair.submit('k', 'x', 'origin', model=SOL)
    with pytest.raises(ValueError, match='Workers use Claude'):
        repair.submit('k', 'x', 'origin', provider='codex')
    assert repair.submit('k', 'x', 'origin', model=SONNET)['model'] == SONNET


# ---- launcher and application versions -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_old_codex_only_root_launcher_needs_updating_and_only_the_bootstrap_runs(system, monkeypatch):
    db, _, settings, server, *_ = system
    repair = root_launcher(system, monkeypatch, protocol=CODEX_ONLY_ROOT_PROTOCOL)
    pick(db, server, manager=GLOBAL, worker=CLAUDE_AUTO)
    with pytest.raises(RouteBlocked, match='launcher needs updating.*only Codex as root.*Nothing was started'):
        await ask(system, 'claude', **ON_CLAUDE)
    with pytest.raises(ValueError):  # a worker result can never start it, whatever model it names
        await ask(system, 'notice', internal=True, **ON_CODEX)
    from ai_manager.model_settings import submit_repair
    with pytest.raises(RouteBlocked, match='the owner typed in chat'):
        await submit_repair(db, server, repair, 'api', 'Update', 'origin', ON_CODEX)
    assert not repair.records()

    context = (await prompt(system, 'Update the host launcher'))['context']['emergency_agent']
    assert context['available'] is False and 'needs updating' in context['instruction']
    assert context['bootstrap']['provider'] == 'codex' and SOL in context['bootstrap']['supported_efforts_by_model']
    assert 'bootstrap' in context['bootstrap']['instruction']

    row = await ask(system, 'bootstrap', objective='Update the host launcher', **ON_CODEX)
    assert row['bootstrap'] is True and row['selection'] == {'provider': 'codex', **ON_CODEX}
    assert row['instructions'].startswith('BOOTSTRAP:') and row['instructions'].endswith('Update the host launcher')
    assert 'only updates the host launcher' in ' '.join(row['instructions'].split())
    assert 'Launcher update bootstrap: Codex runs this one request' in row['notices'][0]
    assert agent_status(settings.data_dir)['launcher_update'] == UPDATE_LAUNCHER
    assert compact_summary(settings.data_dir)['launcher_update'] == UPDATE_LAUNCHER

    root_launcher(system, monkeypatch)  # updated: Codex is no longer accepted while workers use Claude
    with pytest.raises(RouteBlocked, match='Workers use Claude'):
        await ask(system, 'again', **ON_CODEX)
    assert (await ask(system, 'normal', **ON_CLAUDE))['provider'] == 'claude'
    assert 'launcher_update' not in agent_status(settings.data_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize('as_root,worker,args', [(True, codex_worker(), ON_CODEX), (False, CLAUDE_AUTO, ON_CLAUDE)])
async def test_older_launcher_that_can_run_the_worker_provider_still_does_and_asks_for_an_update(
        system, monkeypatch, as_root, worker, args):
    db, _, settings, server, *_ = system
    repair = (root_launcher(system, monkeypatch, protocol=CODEX_ONLY_ROOT_PROTOCOL) if as_root else
              installed(settings.data_dir, protocol=CODEX_ONLY_ROOT_PROTOCOL))
    pick(db, server, worker=worker)
    assert repair.availability(worker['provider']) == {'ready': True, 'update': UPDATE_LAUNCHER}
    row = await ask(system, 'pinned', **args)
    assert row['provider'] == worker['provider'] and 'bootstrap' not in row
    context = (await prompt(system, 'Hello'))['context']['emergency_agent']
    assert context['launcher_update'] == UPDATE_LAUNCHER and 'bootstrap' not in context


def test_launcher_version_states_are_told_apart(system, monkeypatch):
    settings = system[2]
    repair = installed(settings.data_dir)
    assert repair.availability('claude') == repair.availability('codex') == {'ready': True}
    (repair.root / 'launcher.py').write_text('old launcher')
    assert repair.availability('claude') == {'ready': False, 'reason': UPDATE_LAUNCHER}
    installed(settings.data_dir, protocol=SELECTION_PROTOCOL + 1)
    assert 'newer than the application' in repair.availability('claude')['reason']
    installed(settings.data_dir)
    atomic(repair.root / 'heartbeat.json', {'selection_protocol': CODEX_ONLY_ROOT_PROTOCOL, 'as_root': False})
    assert 'first tick' in repair.availability('claude')['reason']  # replaced, but not run yet
    atomic(repair.root / 'heartbeat.json', {'selection_protocol': SELECTION_PROTOCOL, 'as_root': False})
    assert 'unavailable' in repair.availability('claude')['reason']  # no published runtime state is not a yes
    (repair.root / 'heartbeat.json').write_text('{')
    assert 'has not run' in repair.availability('claude')['reason']
    with pytest.raises(ValueError, match='has not run'):
        repair.submit('k', 'x', 'origin', 'claude', SONNET, 'high', rationale='r')


# ---- attempts ------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_limit_retry_keeps_same_pair_and_preserves_actual_attempts(system, monkeypatch):
    db, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    pick(db, server, worker=CLAUDE_AUTO)
    row = await ask(system, 'retry', **ON_CLAUDE)
    monkeypatch.setattr(repair, 'healthy', lambda: False)
    attempts = []

    def provider(row, lock):
        attempts.append({k: row[k] for k in ('provider', 'model', 'effort')})
        if len(attempts) == 1:
            raise ProviderFailure('usage limit', True, limit=True)
        return 'Reconciled the prior attempt and completed the change.'

    repair.run(provider)
    waiting = repair.records()[0]
    assert waiting['status'] == 'waiting'
    assert waiting['execution_attempts'][0]['error'] == 'usage limit'
    pick(db, server, worker=codex_worker())
    waiting['retry_at'] = 0
    repair.save(waiting)
    repair.run(provider)
    finished = repair.records()[0]
    assert finished['selection'] == row['selection']
    assert attempts == [{'provider': 'claude', 'model': SONNET, 'effort': 'high'}] * 2
    assert [a['status'] for a in finished['execution_attempts']] == ['failed', 'succeeded']
    assert [a['model'] for a in finished['execution_attempts']] == [SONNET, SONNET]
    status = compact_summary(settings.data_dir)['last_jobs'][0]
    assert status['selection'] == row['selection'] and status['last_execution']['attempt'] == 2


@pytest.mark.asyncio
async def test_recovery_records_actual_completion_without_launching_again(system, monkeypatch):
    db, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    pick(db, server, worker=CLAUDE_AUTO)
    await ask(system, 'recover', **ON_CLAUDE)
    monkeypatch.setattr(repair, 'healthy', lambda: False)

    def interrupted(row, lock):
        directory = repair.root / 'runs' / row['id']
        directory.mkdir(parents=True)
        (directory / '1.jsonl').write_text(
            json.dumps({'type': 'system', 'subtype': 'init', 'model': SONNET}) + '\n'
            '{"type":"result","result":"Verified the change"}\n')
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        repair.run(interrupted)
    repair.run(lambda *a: pytest.fail('Completed attempt must not be replayed'))
    row = repair.records()[0]
    assert row['result'] == 'Verified the change'
    assert len(row['execution_attempts']) == 1
    attempt = row['execution_attempts'][0]
    assert attempt['recovered'] and attempt['reported_model'] == SONNET and attempt['status'] == 'succeeded'


# ---- settings, API and installer -----------------------------------------------------------------------------------
LEGACY = [{'revision': 3, 'manual': GLOBAL, 'selection': {'mode': 'automatic', 'provider': 'codex',
                                                          'allowed_models': ['gpt-sol'], 'allowed_efforts': ['high']}},
          {'revision': 1, 'manual': None, 'selection': GLOBAL}, {'selection': 7}, 'broken']


@pytest.mark.parametrize('legacy', LEGACY)
def test_old_privileged_settings_are_ignored_and_the_endpoint_is_gone(system, legacy):
    db, _, settings, server, *_ = system
    pick(db, server, manager=GLOBAL, worker=CLAUDE_AUTO)
    db.set_setting('privileged_admin_model_choice', legacy)
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url='http://localhost') as client:
        sign_in(client, app, settings)
        panel = client.get('/api/model-settings')
        assert panel.status_code == 200 and 'privileged_administration' not in panel.json()
        assert client.put('/api/privileged-administration/models', json={}).status_code in {404, 405}
        repair = installed(settings.data_dir)
        assert repair.worker_provider() == 'claude'  # saved when the application started
        origin = app.state.chat.conversation(None)['id']
        body = {'request_id': 'owner', 'instructions': 'Repair host', 'conversation_id': origin}
        for bad in ({**ON_CLAUDE, 'provider': 'codex'}, ON_CODEX, {**ON_CLAUDE, 'effort': None}, {}):
            assert client.post('/api/repair', json={**body, **bad}).status_code == 409
        row = client.post('/api/repair', json={**body, **ON_CLAUDE}).json()
        assert row['selection'] == {'provider': 'claude', **ON_CLAUDE}


def test_owner_api_uses_the_provider_of_the_conversations_project(system):
    db, _, settings, server, *_ = system
    one, _ = two_projects(system)
    installed(settings.data_dir)
    pick(db, server, worker=codex_worker())
    toggle(db, one, True)
    pick(db, server, one, worker=CLAUDE_AUTO)
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url='http://localhost') as client:
        sign_in(client, app, settings)
        body = {'request_id': 'o', 'instructions': 'Repair host',
                'conversation_id': app.state.chat.conversation(one)['id'], **ON_CLAUDE}
        assert client.post('/api/repair', json=body).json()['provider'] == 'claude'


def installer():
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        spec = importlib.util.spec_from_file_location('install_repair', ROOT / 'scripts/install_repair.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def test_installer_has_no_provider_choice_and_status_shows_the_worker_provider(tmp_path, monkeypatch):
    from types import SimpleNamespace
    module = installer()
    data, home = tmp_path / 'data', tmp_path / 'home'
    monkeypatch.setattr(module, 'systemctl', lambda *a, check=True: SimpleNamespace(stdout='enabled'))
    atomic(data / 'repair/installed.json', {'provider': 'codex', 'model': 'old', 'turn_seconds': 5400})
    module.install(ROOT, data, home, 'origin', activate=False)
    config = module.read(data / 'repair/installed.json')
    assert not {'provider', 'model'} & set(config) and config['turn_seconds'] == 5400
    assert 'no provider was chosen' in module.status(data, home)['worker_provider']
    Repair(data, config).save_worker_provider('claude')
    assert module.status(data, home)['worker_provider'] == 'claude'
    with pytest.raises(SystemExit):
        module.main(['install', '--conversation', 'origin', '--provider', 'codex'])


def test_both_launcher_copies_are_identical():
    assert (ROOT / 'scripts/emergency_repair.py').read_bytes() == (ROOT / 'ai_manager/emergency_repair.py').read_bytes()
