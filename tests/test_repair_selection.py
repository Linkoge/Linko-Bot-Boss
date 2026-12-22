"""Global Privileged Administration settings, dispatch, installed launcher and durable receipts."""
import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_model_settings import MODELS, SOL, SONNET, CatalogServer, pool
from test_model_settings import system as system_fixture
from test_project_worker_models import GLOBAL, pick, toggle, two_projects
from test_web import sign_in

from ai_manager.chat import Chat
from ai_manager.db import Database
from ai_manager.model_settings import REPAIR_KEY, RouteBlocked, repair_choice, save_repair_choice
from ai_manager.repair_agent import compact_summary
from ai_manager.web import create_app
from scripts.emergency_repair import SELECTION_PROTOCOL, ProviderFailure, Repair, atomic

system = system_fixture
CLAUDE = {'model': SONNET, 'effort': 'high'}
ROOT = Path(__file__).resolve().parents[1]
RATIONALE = 'High reasoning fits the cross-service dependency and rollback risk.'


def installed(data):
    repair = Repair(data, {'repo': str(data), 'provider': 'claude', 'model': 'legacy-fallback'})
    atomic(repair.root / 'installed.json', repair.config)
    atomic(repair.root / 'heartbeat.json', {'selection_protocol': SELECTION_PROTOCOL, 'as_root': False})
    shutil.copyfile(ROOT / 'scripts/emergency_repair.py', repair.root / 'launcher.py')
    return repair


async def ask(system, key, project=None, **arguments):
    *_, chat, _, scheduler = system
    return await scheduler.manager_action(project, {
        'tool': 'manager_action', 'callId': key, 'manager_execution_id': key,
        'conversation_id': chat.conversation(project)['id'],
        'arguments': {'action': 'emergency_repair', 'objective': 'Repair a VM', **arguments}})


async def choose(system, choice):
    db, _, _, server, *_ = system
    revision = repair_choice(db, server)['revision']
    return await save_repair_choice(db, server, {'revision': revision, 'selection': choice}, ('codex', 'claude'))


@pytest.mark.asyncio
async def test_manual_bootstraps_once_from_global_and_survives_projects_and_reload(system, monkeypatch):
    db, _, settings, server, *_ = system
    one, two = two_projects(system)
    repair = installed(settings.data_dir)
    db.set_setting('model_choice', {'revision': 0, 'manager': GLOBAL, 'worker': CLAUDE})
    assert repair_choice(db, server)['selection'] == CLAUDE
    assert db.setting(REPAIR_KEY)['selection'] == {**CLAUDE, 'model': 'claude-sonnet'}
    toggle(db, one, True)
    pick(db, server, one, worker=GLOBAL)

    async def offline():
        pytest.fail('Manual requests use the host login independently of the app provider')

    monkeypatch.setattr(server, 'start', offline)
    first = await ask(system, 'one', one)
    assert first['selection'] == {'provider': 'claude', **CLAUDE,
                                  'rationale': 'Exact pair from the owner’s Manual Privileged Administration settings.'}
    command = repair.command(first, '/tmp/out')
    assert command[0] == 'claude' and command[command.index('--model') + 1] == SONNET
    assert command[command.index('--effort') + 1] == 'high'
    pick(db, server, manager=CLAUDE, worker=GLOBAL)
    assert repair_choice(Database(settings.db_path), server)['selection'] == CLAUDE
    assert (await ask(system, 'two', two))['selection'] == first['selection']
    assert (await ask(system, 'all'))['selection'] == first['selection']
    with pytest.raises(RouteBlocked, match='exact pair'):
        await ask(system, 'bad', model=SOL, effort='medium')


@pytest.mark.asyncio
async def test_automatic_dispatch_and_manager_context_use_allowed_pair_and_reason(system):
    db, _, settings, server, chat, *_ = system
    repair = installed(settings.data_dir)
    candidates = pool([SOL, MODELS['Astra']], ['low', 'high'])
    await choose(system, candidates)
    for key, kwargs, match in (
            ('missing', {}, 'model from'),
            ('outside_model', {'model': SONNET}, 'model from'),
            ('outside_effort', {'model': SOL, 'effort': 'medium'}, 'effort from'),
            ('blank_reason', {'model': SOL, 'effort': 'high', 'rationale': ' '}, 'rationale'),
            ('long_reason', {'model': SOL, 'effort': 'high', 'rationale': 'x' * 241}, 'rationale')):
        with pytest.raises(RouteBlocked, match=match):
            await ask(system, key, **kwargs)
    assert not repair.records()
    await chat.submit(None, 'Explain a host repair')
    await asyncio.wait_for(asyncio.gather(*chat.jobs.values()), timeout=5)
    context = json.loads(server.prompts[-1])['context']['privileged_administration']
    assert {k: context[k] for k in candidates} == candidates
    assert context['supported_efforts_by_model'][MODELS['Astra']] == ['low', 'high']
    assert 'complexity and risk' in context['instruction']

    row = await ask(system, 'automatic', model=MODELS['Astra'], effort='high', rationale='  ' + RATIONALE)
    assert row['selection'] == dict(provider='codex', model=MODELS['Astra'], effort='high', rationale=RATIONALE)
    assert RATIONALE in row['notices'][0]
    assert row['execution_attempts'] == []
    command = repair.command(row, '/tmp/out')
    assert command[1] == 'exec' and MODELS['Astra'] in command and 'model_reasoning_effort="high"' in command
    await choose(system, CLAUDE)
    assert (await ask(system, 'automatic'))['selection'] == row['selection']
    assert db.setting(REPAIR_KEY)['selection'] == {**CLAUDE, 'model': 'claude-sonnet'}


@pytest.mark.asyncio
async def test_privileged_administration_context_survives_restart_and_tracks_changes(system):
    db, registry, settings, server, chat, *_ = system

    async def prompt(manager, message):
        await manager.submit(None, message)
        await asyncio.wait_for(asyncio.gather(*manager.jobs.values()), timeout=5)
        return json.loads(server.prompts[-1])

    first = await prompt(chat, 'Hello')
    assert first['context']['privileged_administration']['available'] is False
    restored = Chat(db, registry, server)
    repeated = await prompt(restored, 'Keep talking')
    assert repeated == {'message': 'Keep talking'}

    repair = installed(settings.data_dir)
    candidates = pool([SOL], ['low', 'high'])
    await choose(system, candidates)
    updated = await prompt(restored, 'Select a pair for a host repair')
    automatic = updated['context_updates']['privileged_administration']
    assert {k: automatic[k] for k in candidates} == candidates
    assert automatic['supported_efforts_by_model'] == {SOL: ['low', 'high']}

    await choose(system, CLAUDE)
    updated = await prompt(restored, 'What is the current host selection?')
    manual = updated['context_updates']['privileged_administration']
    assert {k: manual[k] for k in ('mode', 'model', 'effort')} == {'mode': 'manual', **CLAUDE}
    assert 'allowed_models' not in manual

    (repair.root / 'launcher.py').write_text('old launcher')
    updated = await prompt(restored, 'Can the host launcher accept a request?')
    unavailable = updated['context_updates']['privileged_administration']
    assert unavailable['available'] is False and 'first tick' in unavailable['instruction']
    assert 'model' not in unavailable
    assert not repair.records()


@pytest.mark.asyncio
async def test_unavailable_routes_stale_launcher_and_unsupported_root_provider_do_not_submit(system, monkeypatch):
    _, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    await choose(system, pool([SONNET], ['medium', 'high'], 'claude'))
    args = dict(model=SONNET, effort='high', rationale=RATIONALE)
    sonnet = next(m for m in server.catalog if m['model'] == SONNET)
    monkeypatch.setitem(sonnet, 'supportedReasoningEfforts', [{'reasoningEffort': 'medium'}])
    with pytest.raises(RouteBlocked, match='effort from'):
        await ask(system, 'unsupported_effort', **args)
    args['effort'] = 'medium'
    (repair.root / 'launcher.py').write_text('old launcher')
    with pytest.raises(ValueError, match='Update the installed host repair launcher'):
        await ask(system, 'old', **args)
    atomic(repair.root / 'heartbeat.json', {'as_root': True})
    with pytest.raises(RouteBlocked, match='does not support claude'):
        await ask(system, 'root', **args)
    atomic(repair.root / 'heartbeat.json', {'as_root': False})

    async def offline():
        raise ValueError('selected provider catalog unavailable')

    monkeypatch.setattr(server, 'start', offline)
    with pytest.raises(RouteBlocked, match='selected provider catalog unavailable'):
        await ask(system, 'offline', **args)
    assert not repair.records()


@pytest.mark.asyncio
async def test_trusted_root_keeps_codex_and_reports_unavailable_manual_pair(system, monkeypatch):
    _, _, settings, server, *_ = system
    repair = installed(settings.data_dir)
    monkeypatch.setattr('scripts.emergency_repair.ROOT_LAUNCHER', repair.root / 'launcher.py')
    installer().install(ROOT, settings.data_dir, settings.data_dir / 'home', 'origin', activate=False,
                        privileged=['/usr/bin/sudo', '-n', 'fake-root-launcher'])
    await choose(system, GLOBAL)
    with pytest.raises(ValueError, match='first tick'):
        await ask(system, 'wrong-launcher')
    atomic(repair.root / 'heartbeat.json', {'selection_protocol': SELECTION_PROTOCOL, 'as_root': True})
    route = (await ask(system, 'codex'))['selection']
    assert {k: route[k] for k in ('provider', 'model', 'effort')} == {'provider': 'codex', **GLOBAL}
    server.catalog = [m for m in server.catalog if m['model'] != SOL]
    with pytest.raises(RouteBlocked, match='Manual Privileged Administration pair is unavailable'):
        await ask(system, 'removed')
    assert len(repair.records()) == 1


@pytest.mark.asyncio
async def test_limit_retry_keeps_same_pair_and_preserves_actual_attempts(system, monkeypatch):
    _, _, settings, _, *_ = system
    repair = installed(settings.data_dir)
    await choose(system, CLAUDE)
    row = await ask(system, 'retry')
    monkeypatch.setattr(repair, 'healthy', lambda: False)
    monkeypatch.setattr(repair, 'alternative', lambda row: pytest.fail('Selected operations never switch providers'))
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
    await choose(system, GLOBAL)
    waiting['retry_at'] = 0
    repair.save(waiting)
    repair.run(provider)
    finished = repair.records()[0]
    assert finished['selection'] == row['selection']
    assert attempts == [{'provider': 'claude', **CLAUDE}] * 2
    assert [a['status'] for a in finished['execution_attempts']] == ['failed', 'succeeded']
    assert [a['model'] for a in finished['execution_attempts']] == [SONNET, SONNET]
    status = compact_summary(settings.data_dir)['last_jobs'][0]
    assert status['selection'] == row['selection'] and status['last_execution']['attempt'] == 2


@pytest.mark.asyncio
async def test_recovery_records_actual_completion_without_launching_again(system, monkeypatch):
    _, _, settings, _, *_ = system
    repair = installed(settings.data_dir)
    await choose(system, CLAUDE)
    await ask(system, 'recover')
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


def test_settings_api_stays_global_and_cannot_be_bypassed_by_owner_endpoint(system):
    db, _, settings, server, *_ = system
    one, two = two_projects(system)
    repair = installed(settings.data_dir)
    toggle(db, one, True)
    pick(db, server, one, worker=CLAUDE)
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url='http://localhost') as client:
        url = '/api/privileged-administration/models'
        assert client.put(url, json={}).status_code == 401
        sign_in(client, app, settings)
        panel = client.get('/api/model-settings', params={'project_id': one}).json()
        choice = panel['privileged_administration']['settings']
        value = {'revision': choice['revision'], 'selection': pool([SONNET], ['high'], 'claude')}
        assert client.put(url, json=value, headers={'X-CSRF-Token': 'invalid'}).status_code == 403
        saved = client.put(url, json=value).json()
        assert saved['revision'] == choice['revision'] + 1
        assert client.put(url, json=value).status_code == 409
        assert client.put(url, json={'revision': saved['revision'], 'selection': {'model': SONNET, 'effort': None}}).status_code == 409
        assert client.get('/api/model-settings', params={'project_id': two}).json()['privileged_administration']['settings'] == saved
        assert repair_choice(Database(settings.db_path), server) == saved
        body = {'request_id': 'owner', 'instructions': 'Repair host',
                'conversation_id': app.state.chat.conversation(two)['id'],
                'model': SONNET, 'effort': 'high', 'rationale': RATIONALE}
        for bad in ({'provider': 'codex'}, {'model': 'outside'}, {'effort': None}):
            assert client.post('/api/repair', json={**body, **bad}).status_code == 409
        row = client.post('/api/repair', json=body).json()
        assert row['selection'] == {'provider': 'claude', 'model': SONNET, 'effort': 'high', 'rationale': RATIONALE}
        assert repair.records()[0]['selection'] == row['selection']


def test_request_without_provider_uses_installed_fallback(tmp_path):
    repair = Repair(tmp_path / 'data', {'repo': str(tmp_path), 'provider': 'claude', 'model': 'fb'})
    row = repair.submit('k', 'x', 'origin')
    assert row['provider'] == 'claude' and row['model'] == 'fb' and row['fallback_provider']
    assert 'fallback provider' in row['notices'][0]
    other = Repair(tmp_path / 'd2', {'repo': str(tmp_path), 'provider': 'claude', 'model': 'fb'})
    assert other.submit('k', 'x', 'origin', 'codex', 'm')['model'] == 'm'  # a recorded provider never takes the fallback model


def test_limit_switch_is_visible_in_the_chat_result(tmp_path, monkeypatch):
    repair = Repair(tmp_path / 'data', {'repo': str(tmp_path), 'conversation_id': 'o'})
    monkeypatch.setattr(repair, 'healthy', lambda: False)
    monkeypatch.setattr(repair, 'alternative', lambda row: 'codex')
    repair.submit('k', 'x', 'o', 'claude', 'm', 'high')
    calls = []

    def provider(row, lock):
        calls.append(row['provider'])
        if len(calls) == 1:
            raise ProviderFailure('usage limit', True, limit=True)
        return "Added the requested change."
    repair.run(provider)
    repair.run(provider)
    row = repair.records()[0]
    assert calls == ['claude', 'codex'] and row['effort'] is None
    assert 'on Codex after switching from Claude' in row['notices'][-1]


def installer():
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        spec = importlib.util.spec_from_file_location('install_repair', ROOT / 'scripts/install_repair.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def test_installer_default_prefers_installed_claude_and_status_shows_fallback(tmp_path, monkeypatch):
    module = installer()
    home, data = tmp_path / 'home', tmp_path / 'data'
    (home / '.local/bin').mkdir(parents=True)
    for name in (home / '.local/bin/claude', tmp_path / 'codex'):
        name.write_text('#!/bin/sh\n')
        name.chmod(0o755)
    monkeypatch.setenv('AI_MANAGER_CODEX', str(tmp_path / 'codex'))
    monkeypatch.delenv('AI_MANAGER_CLAUDE', raising=False)
    (home / '.codex').mkdir()
    (home / '.codex/auth.json').write_text('{}')
    assert module.detect_provider(home) == 'codex'  # only codex is logged in
    (home / '.claude').mkdir()
    (home / '.claude/.credentials.json').write_text('{}')
    assert module.detect_provider(home) == 'claude'  # both logged in: claude
    monkeypatch.setattr(module, 'systemctl', lambda *a, check=True: subprocess.CompletedProcess(a, 0, 'enabled', ''))
    module.install(Path(ROOT), data, home, 'origin', activate=False)
    assert module.read(data / 'repair/installed.json')['provider'] == 'claude'
    assert module.status(data, home)['fallback_provider'] == 'claude'
    module.install(Path(ROOT), data, home, 'origin', provider='codex', activate=False)
    assert module.status(data, home)['fallback_provider'] == 'codex'


@pytest.mark.asyncio
async def test_versioned_host_and_compaction_settings_follow_newest_tier_and_clamp_efforts(system):
    from ai_manager import chat_memory
    db, _, settings, server, *_ = system
    installed(settings.data_dir)
    raw = {'revision': 3, 'manual': CLAUDE, 'selection': pool([SONNET], ['high'], 'claude')}
    db.set_setting(REPAIR_KEY, raw)
    db.set_setting(chat_memory.SETTINGS_KEY, CLAUDE)
    newest = 'claude-sonnet-5-16'
    server.catalog.append({**server.catalog[-1], 'model': newest,
                           'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('low', 'medium')]})
    expected = {'model': newest, 'effort': 'medium'}
    assert await chat_memory.route(db, server) == expected
    assert db.setting(chat_memory.SETTINGS_KEY) == {'model': 'claude-sonnet', 'effort': 'medium'}
    assert repair_choice(db, server)['manual'] == expected
    assert db.setting(REPAIR_KEY)['selection'] == pool(['claude-sonnet'], ['medium'], 'claude')
    result = await ask(system, 'updated', model=SONNET, effort='medium', rationale=RATIONALE)
    assert result['selection'] == {'provider': 'claude', **expected, 'rationale': RATIONALE}
