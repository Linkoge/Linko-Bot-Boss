
import asyncio
import json

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import sign_in

from ai_manager.chat import Chat
from ai_manager.claude_host import CATALOG
from ai_manager.config import Settings
from ai_manager.core import Core, Tasks
from ai_manager.db import Database
from ai_manager.model_settings import (
    FAMILIES,
    active,
    assignment_route,
    choices,
    codex_worker,
    current,
    delegation,
    favorites,
    initial_pool,
    insert_favorite,
    manager_route,
    picker_providers,
    recall_favorite,
    save,
    worker_context,
)
from ai_manager.orchestration import Scheduler
from ai_manager.pipeline import Pipeline
from ai_manager.providers import ProviderServer
from ai_manager.registry import Registry
from ai_manager.web import create_app

MODELS = {'Luna': 'gpt-6-luna', 'Sol': 'gpt-6.1-sol', 'Astra': 'gpt-6-astra'}
SOL, SONNET = MODELS['Sol'], 'claude-sonnet-5-6'
TERRA = 'gpt-6.1-terra'
CLAUDE_AUTO = {**codex_worker(), 'provider': 'claude'}
TERRA_ENTRY = {'model': TERRA, 'displayName': 'GPT-6.1 Terra', 'defaultReasoningEffort': 'low',
               'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')]}


class CatalogServer(FakeServer):
    turns = []
    threads = []

    def __init__(self, settings, native=False):
        super().__init__(settings)
        self.catalog = [{'model': model, 'displayName': name, 'isDefault': name == 'Sol',
                         'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('low', 'medium', 'high')],
                         'defaultReasoningEffort': 'low'} for name, model in MODELS.items()] + [TERRA_ENTRY.copy(), *[dict(m) for m in CATALOG]]

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.threads.append({'model': model, 'prior': thread_id})
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)

    async def request(self, method, params, timeout=30):
        if method == 'turn/start':
            self.turns.append(params)
        return await super().request(method, params, timeout)


@pytest.fixture
def system(tmp_path):
    root = tmp_path / 'projects'
    root.mkdir()
    (root / 'one').mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    settings.prepare()
    db = Database(settings.db_path)
    registry = Registry(db, (root,))
    registry.add(root / 'one')
    server = CatalogServer(settings)
    chat = Chat(db, registry, server)
    workers = Core(db, registry, settings, Pipeline(db, registry), CatalogServer)
    scheduler = Scheduler(db, registry, settings, workers, chat)
    chat.action_handler = scheduler.manager_action
    return db, registry, settings, server, chat, workers, scheduler


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_explicit_sol_dispatch_is_pinned_even_with_a_claude_manager(system):
    db, registry, settings, server, chat, workers, scheduler = system
    project = registry.list()[0]['id']
    save(db, server, {**current(db, server), 'manager': {'model': SONNET, 'effort': 'high'},
                              'worker': {'model': SOL, 'effort': 'medium'}})
    save(db, server, {**current(db, server), 'worker': codex_worker()})
    assert current(db, server)['worker'] == codex_worker() and active(db) == 'claude'
    params = {'tool': 'manager_action', 'callId': 'c', 'manager_execution_id': 'manager-test', 'mode': 'auto',
              'conversation_id': chat.conversation(project)['id'],
              'arguments': {'action': 'delegate', 'objective': 'Small change', 'model': SOL, 'effort': 'medium'}}
    result = await scheduler.manager_action(project, params)
    assert result['worker_route'] == {'model': SOL, 'effort': 'medium'}
    task = Tasks(db).claim()
    await workers._run(task)
    execution = db.one('SELECT * FROM executions WHERE id=?', (task['lease_owner'],))
    assert (execution['model'], execution['effort']) == (SOL, 'medium')
    assert (CatalogServer.turns[-1]['model'], CatalogServer.turns[-1]['effort']) == (SOL, 'medium')  # actual turn/start arguments
    assert CatalogServer.threads[-1]['model'] == SOL
    # Changing the saved worker later never moves a pinned task.
    save(db, server, {**current(db, server), 'worker': {'model': SONNET, 'effort': 'low'}})
    assert assignment_route(db, server, Tasks(db).get(task['id'])) == {'model': SOL, 'effort': 'medium'}
    assert delegation(db, server, 'Sonnet')['model'] == SONNET


def test_one_global_choice_any_provider_validation_and_revisions(system):
    db, _, _, server, *_ = system
    config = current(db, server)
    assert set(config) == {'revision', 'manager', 'worker'} and config['revision'] == 0
    first = save(db, server, {**config, 'manager': {'model': 'claude-opus-5-6', 'effort': 'low'},
                              'worker': {'model': MODELS['Luna'], 'effort': 'high'}})
    assert first['revision'] == 1 and manager_route(db) == first['manager']
    with pytest.raises(ValueError, match='changed'):
        save(db, server, config)  # stale revision
    for bad in ({'model': 'nope', 'effort': 'low'}, {'model': SOL, 'effort': 'ultra'}, {'model': SOL}):
        with pytest.raises(ValueError):
            save(db, server, {**first, 'worker': bad})
    assert current(db, server)['worker'] == first['worker']  # nothing half-saved


def test_picker_shows_the_compact_family_layout_while_dispatch_accepts_any_catalog_model(system):
    db, _, _, server, *_ = system
    server.catalog.append({'model': 'custom-model-x', 'displayName': 'Custom X', 'isDefault': False,
                           'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('minimal', 'ultra')],
                           'defaultReasoningEffort': 'minimal'})
    server.catalog.append({'model': 'gpt-5-sol', 'displayName': 'Old Sol', 'isDefault': False,
                           'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('low', 'xhigh')],
                           'defaultReasoningEffort': 'low'})
    # The normal picker: three families per provider in fixed order, newest model each, Low/Medium/High only.
    codex = choices(server, 'codex')
    assert [(c['name'], c['model'], c['levels']) for c in codex] == [
        ('Luna', MODELS['Luna'], ['low', 'medium', 'high']), ('Sol', SOL, ['low', 'medium', 'high']),
        ('Astra', MODELS['Astra'], ['low', 'medium', 'high'])]
    claude = choices(server, 'claude')
    assert [c['name'] for c in claude] == ['Haiku', 'Sonnet', 'Opus'] and len(claude) == 3
    assert all(set(c['levels']) <= {'low', 'medium', 'high'} for c in claude)
    # A family missing from the catalog stays visible but disabled; no other family is substituted.
    server.catalog[:] = [m for m in server.catalog if 'astra' not in m['model']]
    assert next(c for c in choices(server, 'codex') if c['name'] == 'Astra') == {'name': 'Astra', 'model': 'Astra', 'levels': []}
    # Dispatch is unrestricted: any catalog model and effort saves and is dispatched...
    saved = save(db, server, {**current(db, server), 'manager': {'model': 'custom-model-x', 'effort': 'ultra'},
                              'worker': {'model': 'gpt-5-sol', 'effort': 'xhigh'}})
    assert saved['manager'] == {'model': 'custom-model-x', 'effort': 'ultra'}
    # ...and a saved off-family selection stays visible (and so pressed) without cluttering the normal picker.
    shown = choices(server, 'codex', {'custom-model-x', 'gpt-5-sol'})
    assert [c['name'] for c in shown] == ['Luna', 'Sol', 'Astra', 'Custom X', 'Old Sol']
    assert shown[3]['levels'] == ['minimal', 'ultra'] and shown[4]['levels'] == ['low', 'xhigh']
    with pytest.raises(ValueError, match='not supported'):
        save(db, server, {**saved, 'manager': {'model': SOL, 'effort': 'ultra'}})  # the catalog decides, nothing else


def test_a_newer_family_version_replaces_the_older_one_numerically(system):
    _, _, _, server, *_ = system
    for model in ('gpt-6.10-sol', 'gpt-6.9-sol', 'claude-sonnet-5-10'):
        server.catalog.append({'model': model, 'displayName': model, 'isDefault': False,
                               'supportedReasoningEfforts': [{'reasoningEffort': e} for e in ('low', 'medium', 'high')],
                               'defaultReasoningEffort': 'low'})
    assert next(c for c in choices(server, 'codex') if c['name'] == 'Sol')['model'] == 'gpt-6.10-sol'
    assert next(c for c in choices(server, 'claude') if c['name'] == 'Sonnet')['model'] == 'claude-sonnet-5-10'


def pool(models=None, efforts=None, provider='codex'):
    return {'mode': 'automatic', 'provider': provider, 'allowed_models': [MODELS['Luna'], SOL] if models is None else models,
            'allowed_efforts': ['low', 'high'] if efforts is None else efforts}


@pytest.mark.parametrize('provider,older,newest,custom', [
    ('codex', 'gpt-6.9-sol', 'gpt-6.10-sol', 'gpt-5.6-terra'),
    ('claude', 'claude-sonnet-5-9', 'claude-sonnet-5-10', 'claude-custom'),
])
def test_initial_pool_uses_only_newest_family_models(system, provider, older, newest, custom):
    _, _, _, server, *_ = system
    for model in (newest, custom, older):  # Neither catalog order nor lexicographic order selects the newest.
        server.catalog.append({**server.catalog[0], 'model': model,
                               'supportedReasoningEfforts': [{'reasoningEffort': 'low'},
                                                            {'reasoningEffort': 'ultra' if model == custom else 'high'}]})
    fresh = initial_pool(server, provider)
    assert set(fresh['allowed_models']) == {c['model'] for c in picker_providers(server)[provider]['tiers']}
    assert newest in fresh['allowed_models']
    assert older not in fresh['allowed_models'] and custom not in fresh['allowed_models']
    assert ('ultra' in fresh['allowed_efforts']) == (provider == 'codex')  # Terra supports ultra
    assert 'ultra' in picker_providers(server)[provider]['efforts']  # Exact catalog efforts remain available.


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_codex_automatic_keeps_all_catalog_pairs_and_pins_comparisons(system):
    db, registry, settings, server, chat, workers, scheduler = system
    project = registry.list()[0]['id']
    manager = {'model': SONNET, 'effort': 'low'}
    manual = {'model': MODELS['Luna'], 'effort': 'low'}
    db.set_setting('model_choice', {'revision': 3, 'manager': manager, 'worker': pool(), 'manual': manual})
    before = worker_context(db, server)
    assert before['favor_savings'] is False
    assert set(before['supported_efforts_by_model']) == {*MODELS.values(), TERRA}
    assert before['supported_efforts_by_model'][TERRA] == ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']

    auto = save(db, server, {**current(db, server), 'worker': codex_worker(True)})
    assert auto['worker'] == codex_worker(True) and 'manual' not in auto
    assert current(Database(settings.db_path), server) == auto
    context = worker_context(db, server)
    assert context['favor_savings'] is True and all(name in context['automatic'] for name in (*MODELS, 'Terra'))
    assert context['supported_efforts_by_model'] == before['supported_efforts_by_model']

    async def delegate(objective, **picks):
        return await scheduler.manager_action(project, {
            'tool': 'manager_action', 'callId': objective, 'manager_execution_id': 'same-turn',
            'conversation_id': chat.conversation(project)['id'],
            'arguments': {'action': 'delegate', 'objective': objective, **picks}})

    pairs = [{'model': TERRA, 'effort': 'ultra'}, {'model': MODELS['Astra'], 'effort': 'high'}]
    for pair in pairs:
        result = await delegate('Compare the change using ' + pair['model'], **pair)
        assert result['worker_route'] == pair
    for picks, error in (({'model': SONNET}, 'not in the Codex worker catalog'),
                         ({'model': TERRA, 'effort': 'unsupported'}, 'not supported')):
        with pytest.raises(ValueError, match=error):
            await delegate('rejected', **picks)
    assert len(db.all('SELECT id FROM tasks')) == 2
    save(db, server, {**current(db, server), 'worker': codex_worker()})
    for expected in pairs:
        task = Tasks(db).claim()
        await workers._run(task)
        assert db.one('SELECT model,effort FROM executions WHERE id=?', (task['lease_owner'],)) == expected
        assert {k: CatalogServer.turns[-1][k] for k in ('model', 'effort')} == expected
        assert assignment_route(db, server, task) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('codex_available', [True, False])
async def test_claude_manager_loads_its_codex_worker_catalog_on_first_turn(system, codex_available):
    db, registry, settings, _, _, *_ = system
    manager = {'model': SONNET, 'effort': 'low'}
    db.set_setting('model_choice', {'revision': 1, 'manager': manager, 'worker': codex_worker(True)})
    claude = CatalogServer(settings)
    claude.catalog = [entry for entry in claude.catalog if entry['model'] == SONNET]

    class ColdCodex(CatalogServer):
        async def start(self):
            if not codex_available:
                raise ValueError('Codex unavailable')
            self.catalog = [TERRA_ENTRY.copy()]

    codex = ColdCodex(settings)
    codex.catalog = []
    server = ProviderServer(settings, active=lambda: 'claude', backends={'codex': codex, 'claude': claude})
    chat = Chat(db, registry, server)
    await chat.submit(None, 'Choose a worker pair')
    await asyncio.wait_for(asyncio.gather(*chat.jobs.values()), timeout=5)
    worker = json.loads(claude.prompts[-1])['worker']
    assert worker['favor_savings'] is True
    assert worker['supported_efforts_by_model'] == (
        {TERRA: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']} if codex_available else {})


@pytest.mark.parametrize('legacy', [None, {'model': SOL, 'effort': 'medium'}, pool()])
def test_legacy_codex_choices_use_the_live_catalog_and_migrate_on_read(system, legacy):
    db, _, settings, server, *_ = system
    assert current(db, server)['worker'] == codex_worker()
    stored = {'revision': 3, 'manager': {'model': SOL, 'effort': 'low'}, 'worker': legacy}
    db.set_setting('model_choice', stored)
    assert current(db, server)['worker'] == codex_worker()
    assert db.setting('model_choice') == {**stored, 'worker': codex_worker()}
    server.catalog.append({**TERRA_ENTRY, 'model': 'gpt-6.2-terra'})
    assert current(Database(settings.db_path), server)['worker'] == codex_worker()
    assert delegation(db, server, 'gpt-6.2-terra', 'ultra') == {'model': 'gpt-6.2-terra', 'effort': 'ultra'}
    assert delegation(db, server) == {'model': SOL, 'effort': 'low'}
    server.catalog[:] = [{**entry, 'hidden': True} if entry['model'] == TERRA else entry for entry in server.catalog]
    assert TERRA not in worker_context(db, server)['supported_efforts_by_model']
    assert delegation(db, server, TERRA, 'ultra')['model'] == 'gpt-6.2-terra'
    server.catalog[:] = [m for m in server.catalog if m['model'] == SONNET]
    with pytest.raises(ValueError, match='Codex worker catalog is unavailable'):
        delegation(db, server)


@pytest.mark.parametrize('worker', [None, {**pool(), 'allowed_models': []},
    {**pool(), 'allowed_efforts': []}, {**pool(), 'provider': 'unknown'}, {**pool(), 'provider': []},
    pool([SONNET]), pool([SOL, SOL]), {**pool(), 'allowed_efforts': ['unsupported']},
    {**pool(), 'allowed_models': 'gpt-6-luna'}, {**pool(), 'allowed_pairs': []},
    codex_worker('true'), {**codex_worker(), 'allowed_models': [TERRA]}])
def test_invalid_pools_are_refused_atomically(system, worker):
    db, _, _, server, *_ = system
    before = current(db, server)
    with pytest.raises(ValueError):
        save(db, server, {**before, 'worker': worker})
    assert current(db, server) == before


def test_claude_pool_migrates_to_all_current_tiers_and_efforts(system):
    db, _, _, server, *_ = system
    haiku = 'claude-haiku-5-5'
    server.catalog = [{**m, 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}]}
                      if m['model'] == haiku else m for m in server.catalog]
    worker = pool([haiku, SONNET], ['high'], 'claude')
    save(db, server, {**current(db, server), 'worker': worker})
    assert delegation(db, server, 'Sonnet', 'high') == {'model': SONNET, 'effort': 'high'}
    assert delegation(db, server, model=haiku) == {'model': haiku, 'effort': 'low'}
    with pytest.raises(ValueError, match='not supported'):
        delegation(db, server, haiku, 'high')
    db.set_setting('model_choice', {**current(db, server), 'worker': {**worker, 'allowed_models': []}})
    assert delegation(db, server, 'Opus')['model'] == 'claude-opus-5-6'


def test_claude_legacy_pool_and_catalog_temporarily_unavailable(system):
    db, _, _, server, *_ = system
    db.set_setting('model_choice', {'revision': 2, 'manager': {'model': SONNET, 'effort': 'low'},
                                  'worker': None, 'manual': {'model': SONNET, 'effort': 'high'}})
    catalog, server.catalog = server.catalog, []
    assert current(db, server)['worker'] == CLAUDE_AUTO
    assert db.setting('model_choice')['worker'] == CLAUDE_AUTO
    with pytest.raises(ValueError, match='pool is empty'):
        delegation(db, server)
    server.catalog = catalog
    migrated = current(db, server)['worker']
    assert migrated == CLAUDE_AUTO
    assert delegation(db, server)['model'].startswith('claude-')


def test_implicit_worker_provider_and_manager_come_from_one_global_read(system, monkeypatch):
    db, _, _, server, *_ = system
    read = db.setting
    first = {'revision': 1, 'manager': {'model': SOL, 'effort': 'low'}, 'worker': {'effort': 'medium'}}
    records = iter([first, {**first, 'manager': {'model': SONNET, 'effort': 'low'}}])

    def setting(key, default=None):
        return next(records) if key == 'model_choice' else read(key, default)

    monkeypatch.setattr(db, 'setting', setting)
    config = current(db, server)
    assert config['manager'] == first['manager']
    assert config['worker'] == codex_worker()
    assert next(records)['manager']['model'] == SONNET


def test_old_per_provider_settings_migrate_to_the_most_recently_edited_choice(system):
    db, _, _, server, *_ = system
    policy = {}
    db.set_setting('model_settings', {'revision': 84, 'manager': {'model': SOL, 'effort': 'low'},
                                      'bot': {'mode': 'manual', 'manual': {'model': SOL, 'effort': 'medium'}, 'policy': policy}})
    db.set_setting('model_settings:claude', {'revision': 48, 'manager': {'model': SONNET, 'effort': 'low'},
                                             'bot': {'mode': 'manual', 'manual': {'model': SONNET, 'effort': 'high'}, 'policy': policy}})
    db.set_setting('model_provider', 'claude')
    config = current(db, server)
    assert config['worker'] == codex_worker() and config['manager']['model'] == SOL
    assert delegation(db, server)['model'] == SOL  # the stale Claude store no longer wins


def test_favorites_switch_worker_with_manager_provider(system):
    db, _, _, server, *_ = system
    save(db, server, {**current(db, server), 'manager': {'model': SONNET, 'effort': 'high'}})
    insert_favorite(db, server, 0)
    save(db, server, {**current(db, server), 'manager': {'model': SOL, 'effort': 'low'}, 'worker': {'model': MODELS['Luna'], 'effort': 'low'}})
    assert favorites(db, server)[0]['pair'] == {'model': SONNET, 'effort': 'high'}
    recall_favorite(db, server, 0)
    config = current(db, server)
    assert config['manager'] == {'model': SONNET, 'effort': 'high'} and config['worker'] == CLAUDE_AUTO
    with pytest.raises(ValueError, match='unavailable'):
        recall_favorite(db, server, 1)


def test_provider_changes_preserve_savings_and_independent_worker_choice(system):
    db, _, settings, server, *_ = system
    original = save(db, server, {**current(db, server), 'worker': codex_worker(True)})
    claude = save(db, server, {**original, 'manager': {'model': SONNET, 'effort': 'high'}})
    assert claude['worker'] == {**CLAUDE_AUTO, 'favor_savings': True}
    override = save(db, server, {**claude, 'worker': codex_worker(True)})
    assert override['manager'] == claude['manager']
    edited = save(db, server, {**override, 'manager': {'model': SONNET, 'effort': 'low'}})
    assert edited['worker'] == codex_worker(True)
    back = save(db, server, {**edited, 'manager': {'model': SOL, 'effort': 'low'}})
    assert back['worker'] == codex_worker(True)
    assert current(Database(settings.db_path), server) == back
    with pytest.raises(ValueError):
        save(db, server, {**back, 'manager': {'model': SONNET, 'effort': 'low'}, 'worker': {'model': SOL}})
    assert current(db, server) == back


def test_provider_change_replaces_inherited_legacy_worker(system):
    db, _, _, server, *_ = system
    db.set_setting('model_choice', {'revision': 2, 'default_provider': 'codex',
                                    'manager': {'effort': 'low'}, 'worker': {'effort': 'medium'}})
    choice = current(db, server)
    changed = save(db, server, {**choice, 'manager': {'model': SONNET, 'effort': 'low'}})
    assert changed['worker'] == CLAUDE_AUTO
    assert db.setting('model_choice')['worker'] == CLAUDE_AUTO


def test_api_saves_exactly_what_the_panel_sent(tmp_path):
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,), secure_cookie=False)
    server = CatalogServer(settings)
    server.catalog.append({'model': 'custom-model-x', 'displayName': 'Custom X', 'isDefault': False,
                           'supportedReasoningEfforts': [{'reasoningEffort': 'minimal'}], 'defaultReasoningEffort': 'minimal'})
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.get('/api/model-settings').status_code == 401
        sign_in(client, app, settings)
        panel = client.get('/api/model-settings').json()
        assert set(panel['providers']) == {'codex', 'claude'} and set(panel['settings']) == {'revision', 'manager', 'worker'}
        assert [c['name'] for c in panel['providers']['codex']['choices']] == ['Luna', 'Sol', 'Astra']
        assert [c['name'] for c in panel['providers']['claude']['choices']] == ['Haiku', 'Sonnet', 'Opus']
        choice = {**panel['settings'], 'manager': {'model': SONNET, 'effort': 'high'}, 'worker': {'model': SOL, 'effort': 'medium'}}
        assert client.put('/api/model-settings', json=choice, headers={'X-CSRF-Token': 'bad'}).status_code == 403
        assert client.put('/api/model-settings', json=choice).json()['worker'] == CLAUDE_AUTO
        panel = client.get('/api/model-settings').json()
        assert panel['provider'] == 'claude' and panel['settings']['worker'] == CLAUDE_AUTO
        assert client.put('/api/model-settings', json=choice).status_code == 409  # stale revision
        auto = {**client.get('/api/model-settings').json()['settings'], 'worker': codex_worker(True)}
        assert client.put('/api/model-settings', json=auto).json()['worker'] == codex_worker(True)  # Automatic worker
        assert client.get('/api/model-settings').json()['settings']['worker'] == codex_worker(True)
        now = client.get('/api/model-settings').json()['settings']
        assert client.put('/api/model-settings', json={**now, 'worker': {'model': SOL}}).status_code == 409  # a half pair is refused
        assert client.get('/api/model-settings').json()['settings']['worker'] == codex_worker(True)
        assert client.get('/api/models').status_code == 404  # the unused models endpoint is gone
        # Unsaved non-family models stay hidden but remain available for exact selection.
        now = client.get('/api/model-settings').json()
        assert 'Custom X' not in [c['name'] for c in now['providers']['codex']['choices']]
        custom = {**now['settings'], 'manager': {'model': 'custom-model-x', 'effort': 'minimal'}}
        assert client.put('/api/model-settings', json=custom).status_code == 200
        names = [c['name'] for c in client.get('/api/model-settings').json()['providers']['codex']['choices']]
        assert names == ['Luna', 'Sol', 'Astra', 'Custom X']
        # A favorite alone retains the extra after all current pairs return to family models.
        insert_favorite(app.state.db, server, 0)
        now = client.get('/api/model-settings').json()['settings']
        assert client.put('/api/model-settings', json={**now, 'manager': {'model': SOL, 'effort': 'low'}}).status_code == 200
        assert client.get('/api/model-settings').json()['providers']['codex']['choices'][-1]['model'] == 'custom-model-x'
        app.state.db.set_setting('manager_favorites', [None, None])
        # Legacy worker settings never add a manager button.
        now = client.get('/api/model-settings').json()['settings']
        assert client.put('/api/model-settings', json={**now, 'worker': {'model': 'custom-model-x', 'effort': 'minimal'}}).status_code == 200
        now = client.get('/api/model-settings').json()['settings']
        assert client.put('/api/model-settings', json={**now, 'worker': pool()}).status_code == 200
        assert client.get('/api/model-settings').json()['providers']['codex']['choices'][-1]['model'] == MODELS['Astra']


def test_legacy_provider_settings_migrate_automatic_without_reusing_the_pair_policy(system):
    db, _, _, server, *_ = system
    db.set_setting('model_settings:claude', {'revision': 12, 'manager': {'model': SONNET, 'effort': 'low'},
        'bot': {'mode': 'automatic', 'manual': {'model': SONNET, 'effort': 'high'},
                'policy': {'allowed_pairs': []}}})
    assert current(db, server)['worker'] == CLAUDE_AUTO
    assert db.setting('model_choice')['worker'] == CLAUDE_AUTO
    assert delegation(db, server)['model'].startswith('claude-')


def test_a_non_catalog_saved_id_never_becomes_a_picker_button(system):
    db, _, _, server, *_ = system
    db.set_setting('manager_favorites', [{'provider': 'codex', 'pair': {'model': 'gpt-9-ghost', 'effort': 'low'}}, None])
    extra = {'gpt-9-ghost', 'claude-ghost-1'}
    for provider in ('codex', 'claude'):
        assert [c['name'] for c in choices(server, provider, extra)] == [n for n in FAMILIES[provider] if n != 'Terra']
    # The favorite itself stays, shown as unavailable.
    assert favorites(db, server)[0]['available'] is False
    # Even with no catalog at all (provider logged out) the families stay disabled and nothing else appears.
    server.catalog[:] = []
    assert [(c['name'], c['levels']) for c in choices(server, 'codex', extra)] == [(n, []) for n in MODELS]


def test_schema_18_upgrade_keeps_sol_now_that_codex_advertises_the_id(tmp_path):
    path = tmp_path / 'data' / 'manager.sqlite3'
    db = Database(path)
    pair = {'model': 'gpt-6.1-sol', 'effort': 'low'}
    slots = [{'provider': 'codex', 'pair': pair}, None]
    record = {'revision': 3, 'manager': pair, 'worker': pool(), 'manual': pair}
    db.set_setting('manager_favorites', slots)
    db.set_setting('model_choice', record)
    db.run('DELETE FROM schema_version WHERE version=18')
    reopened = Database(path)
    assert reopened.setting('manager_favorites') == slots
    assert reopened.setting('model_choice') == record


def test_provider_visibility_defaults_to_available_providers_and_persists(tmp_path):
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,), secure_cookie=False)
    server = CatalogServer(settings)
    server.catalog[:] = [m for m in server.catalog if m['model'].startswith('claude-')]  # ChatGPT logged out
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.put('/api/model-picker/providers', json={'hidden': []}).status_code == 401
        sign_in(client, app, settings)
        panel = client.get('/api/model-settings').json()
        assert panel['provider_visibility'] == {'hidden': ['codex'], 'saved': False}
        before = panel['settings']
        assert client.put('/api/model-picker/providers', json={'hidden': ['claude']},
                          headers={'X-CSRF-Token': 'bad'}).status_code == 403
        for bad in ({'hidden': ['codex', 'claude']}, {'hidden': ['nope']}, {'hidden': 'codex'}, {},
                    {'hidden': ['claude', 'claude']}):
            assert client.put('/api/model-picker/providers', json=bad).status_code == 409, bad
        assert client.put('/api/model-picker/providers', json={'hidden': ['claude']}).json() == \
            {'hidden': ['claude'], 'saved': True}
        panel = client.get('/api/model-settings').json()
        assert panel['provider_visibility'] == {'hidden': ['claude'], 'saved': True}
        assert panel['settings'] == before  # display only: the saved choice is unchanged
        assert client.put('/api/model-picker/providers', json={'hidden': []}).status_code == 200
        assert client.get('/api/model-settings').json()['provider_visibility'] == {'hidden': [], 'saved': True}
    # With no provider available nothing is hidden by default (at least one provider always shows).
    server.catalog[:] = []
    from ai_manager.model_settings import provider_visibility
    empty = Database(tmp_path / 'empty' / 'manager.sqlite3')
    assert provider_visibility(empty, picker_providers(server)) == {'hidden': [], 'saved': False}


@pytest.mark.parametrize('provider,name,old,latest,older', [
    ('codex', 'Terra', TERRA, 'gpt-12.10-terra', 'gpt-12.9-terra'),
    ('claude', 'Sonnet', SONNET, 'claude-sonnet-7.1', 'claude-sonnet-7-20270101'),
])
def test_live_tiers_project_new_efforts_without_moving_manager_or_pinned_tasks(system, provider, name, old, latest, older):
    db, registry, settings, server, *_ = system
    pair = {'model': old, 'effort': 'high'}
    db.set_setting('model_choice', {'revision': 5, 'manager': pair, 'worker': pair, 'manual': pair})
    task = Tasks(db).add(registry.list()[0]['id'], 'retain pin', model_route=delegation(db, server, name, 'high'))
    assert db.setting('model_choice') == {'revision': 5, 'manager': pair, 'worker': {**codex_worker(), 'provider': provider}}
    server.catalog.extend({**TERRA_ENTRY, 'model': model, 'defaultReasoningEffort': 'medium',
                           'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]} for model in (latest, older))
    restarted = Database(settings.db_path)
    context = worker_context(restarted, server)
    assert context['tiers'][name] == latest
    assert context['supported_efforts_by_model'][latest] == ['medium']
    assert not {old, older}.intersection(context['supported_efforts_by_model'])
    assert delegation(restarted, server, old, 'medium') == delegation(restarted, server, name, 'medium') == {
        'model': latest, 'effort': 'medium'}
    assert manager_route(restarted) == assignment_route(restarted, server, task) == pair
