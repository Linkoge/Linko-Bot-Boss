"""Readiness of a provider, saving the instance default provider, and tasks following a manager change.

Disposable SQLite and controlled providers; no real CLI, login or account is touched."""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from test_provider_switching import CLAUDE, CODEX, providers
from test_restricted import sign_in

from ai_manager import chat_memory, model_settings, provider_settings
from ai_manager.account_usage import AccountUsage
from ai_manager.config import Settings
from ai_manager.web import create_app

ROUTE = '/api/model-settings/default-provider'
PARTS = ('manager', 'worker', 'compaction')
SIGNED_OUT = 'A Claude login is required. Run claude auth login as the instance user.'


def everywhere(provider):
    return dict.fromkeys(PARTS, provider)


class Instance:
    """One signed-in instance whose runtime checks answer from `checks`."""

    def __init__(self, tmp_path, monkeypatch, restricted=False):
        self.project_path = tmp_path / 'shop'
        self.project_path.mkdir()
        fixed = {'project_path': self.project_path, 'project_roots': (self.project_path,), 'restricted': True}
        self.settings = Settings(data_dir=tmp_path / 'data', secure_cookie=False,
                                 **(fixed if restricted else {'project_roots': (tmp_path,)}))
        self.server, self.checks, self.probed = providers(self.settings), {}, []

        async def readiness(settings, manager_factory, worker_factory, provider):
            self.probed.append(provider)
            return {role: self.checks.get((provider, role), {'ready': True}) for role in ('manager', 'worker')}
        monkeypatch.setattr(provider_settings, 'readiness', readiness)
        self.app = create_app(self.settings, self.server, providers)
        self.db = self.app.state.db
        self.client = TestClient(self.app, base_url='http://localhost')

    def __enter__(self):
        self.client.__enter__()
        sign_in(self.client, self.settings)
        return self

    def __exit__(self, *error):
        self.client.__exit__(*error)

    def panel(self, project=None):
        response = self.client.get('/api/model-settings', params={'project_id': project} if project else {})
        assert response.status_code == 200, response.text
        return response.json()

    def shown(self, project=None):
        return self.panel(project)['routing']['effective']

    def save_default(self, provider, revision=None):
        revision = self.panel()['routing']['revision'] if revision is None else revision
        return self.client.put(ROUTE, json={'provider': provider, 'revision': revision})

    def pick_manager(self, model):
        """What the Manager picker saves in the global scope."""
        settings = self.panel()['settings']
        settings['manager'] = {'model': model, 'effort': settings['manager']['effort']}
        return self.client.put('/api/model-settings', json=settings, params={'locked': 'false'})

    def records(self):
        return self.db.all("SELECT key,value FROM settings WHERE key LIKE 'model_choice%' OR key IN (?,?) ORDER BY key",
                           (chat_memory.SETTINGS_KEY, 'manager_favorites'))

    def dispatched(self, project=None):
        """What the next manager turn, delegated task and compaction really run on."""
        async def routes():
            from ai_manager.providers import resolve_route
            return (await resolve_route(self.server, model_settings.manager_route(self.db, project)),
                    model_settings.delegation(self.db, self.server, project_id=project),
                    await chat_memory.route(self.db, self.server, project))
        return dict(zip(PARTS, asyncio.run(routes())))

@pytest.fixture
def instance(tmp_path, monkeypatch):
    with Instance(tmp_path, monkeypatch) as running:
        yield running


def test_changing_the_manager_provider_moves_the_workers_and_keeps_the_rest(instance):
    db, favorite = instance.db, [{'provider': 'codex', 'pair': {'model': CODEX, 'effort': 'high'}}, None]
    db.set_setting('manager_favorites', favorite)
    db.set_setting(model_settings.KEY, {'revision': 4, 'manager': {'model': CODEX, 'effort': 'high'},
                                        'worker': model_settings.automatic_worker('codex', True)})
    compaction = {'model': CODEX, 'effort': 'high', 'threshold_tokens': 123000, 'revision': 2}
    db.set_setting(chat_memory.SETTINGS_KEY, compaction)
    for provider, model in (('claude', CLAUDE), ('codex', CODEX)):
        saved = instance.pick_manager(model)
        assert saved.status_code == 200, saved.text
        assert instance.panel()['settings']['worker'] == model_settings.automatic_worker(provider, True)
        assert db.setting(chat_memory.SETTINGS_KEY) == compaction and db.setting('manager_favorites') == favorite


def test_the_settings_response_has_no_instance_wide_switch_data(instance):
    assert set(instance.panel()['routing']) == {'default_provider', 'revision', 'effective', 'overrides'}


def test_saving_the_default_leaves_explicit_choices(instance):
    instance.db.set_setting(model_settings.KEY, {
        'revision': 0, 'manager': {'model': CODEX, 'effort': 'low'}, 'worker': model_settings.automatic_worker('codex')})
    assert instance.save_default('claude', 0).status_code == 200
    assert instance.shown() == {'manager': 'codex', 'worker': 'codex', 'compaction': 'claude'}
    for body in ({'provider': 'claude', 'revision': 1, 'everything': True}, {'provider': 'claude', 'revision': 1, 'x': 1},
                 {'provider': 'gemini', 'revision': 1}, {'provider': ['claude'], 'revision': 1}):
        assert instance.client.put(ROUTE, json=body).status_code == 409, body


@pytest.mark.parametrize('role,parts', [('manager', {'manager', 'compaction'}), ('worker', {'worker'})])
def test_a_part_that_is_not_ready_changes_nothing(instance, role, parts):
    instance.db.set_setting(chat_memory.SETTINGS_KEY, {'model': CODEX, 'effort': 'low'})
    before, instance.checks['claude', role] = instance.records(), {'ready': False, 'reason': SIGNED_OUT}
    refused = instance.save_default('claude', 0)
    assert refused.status_code == 409
    readiness = refused.json()['readiness']
    assert {part for part in PARTS if not readiness[part]['ready']} == parts
    assert all(readiness[part] == {'ready': False, 'state': 'sign_in', 'reason': SIGNED_OUT} for part in parts)
    assert SIGNED_OUT in refused.json()['detail']
    assert instance.records() == before and instance.shown() == everywhere('codex')
    instance.checks['claude', role] = {'ready': False, 'reason': 'Claude is disabled.'}
    assert instance.save_default('claude', 0).json()['readiness'][role]['state'] == 'unavailable'
    assert instance.records() == before


def test_reached_usage_limit_refuses_the_default_and_names_the_reset(instance):
    reset = time.time() + 7200
    backend = instance.server.backend('claude')
    request = backend.request

    async def limits(method, params, timeout=30):
        if method != 'account/rateLimits/read':
            return await request(method, params, timeout)
        return {'rateLimitsByLimitId': {'claude': {
            'primary': {'usedPercent': 100, 'windowDurationMins': 300, 'resetsAt': reset},
            'secondary': {'usedPercent': 40, 'windowDurationMins': 10080, 'resetsAt': reset + 90000}}}}
    backend.request = limits
    before = instance.records()
    refused = instance.save_default('claude', 0)
    assert refused.status_code == 409 and instance.records() == before
    for part in PARTS:
        check = refused.json()['readiness'][part]
        assert check['state'] == 'limit' and check['resets_at'] == pytest.approx(reset)
    ready = instance.client.get('/api/model-settings/provider-readiness?provider=codex').json()['readiness']
    assert ready == {part: {'ready': True, 'state': 'ready'} for part in PARTS}


def test_usage_limit_reads_the_existing_account_view():
    class Server:
        pass
    now = 1_000_000
    usage = AccountUsage(Server(), clock=lambda: now, provider='codex')

    def reading(used, resets, **credits):
        usage.update({'rateLimitsByLimitId': {'codex': {
            'primary': {'usedPercent': used, 'windowDurationMins': 300, 'resetsAt': resets}, 'credits': credits},
            'codex_other': {'primary': {'usedPercent': 100, 'windowDurationMins': 300, 'resetsAt': now + 9}}}}, replace=True)
        return provider_settings.usage_limit(usage.view(), 'codex', now)
    assert reading(100, now + 60) == {'resets_at': now + 60}
    assert reading(100, None) == {'resets_at': None}  # reached, reset time unknown
    assert reading(99, now + 60) is None
    assert reading(100, now - 60) is None  # already reset
    assert reading(100, now + 60, hasCredits=True) is None  # paid credits keep the provider usable
    assert provider_settings.usage_limit(None, 'codex') is None


def test_stale_revision_is_refused_also_when_the_edit_lands_during_the_check(instance, monkeypatch):
    assert instance.save_default('claude', 0).status_code == 200
    before = instance.records()
    assert instance.save_default('codex', 0).status_code == 409
    assert instance.records() == before
    original = provider_settings.readiness

    async def edited_meanwhile(*args):
        model_settings.update_default(instance.db, 1, 'claude')
        return await original(*args)
    monkeypatch.setattr(provider_settings, 'readiness', edited_meanwhile)
    refused = instance.save_default('codex', 1)
    assert refused.status_code == 409 and 'Settings changed' in refused.json()['detail']
    assert instance.panel()['routing']['default_provider'] == 'claude'


def test_running_and_queued_tasks_keep_their_pair_until_their_next_run_moves_them(instance):
    project = instance.app.state.registry.add(instance.project_path)['id']
    tasks = instance.app.state.core.tasks
    for text in ('Running before the switch', 'Queued before the switch'):
        tasks.add(project, text)
    rows = instance.db.all('SELECT * FROM tasks')
    pinned = [model_settings.assignment_route(instance.db, instance.server, task) for task in rows]
    assert len(rows) == 2 and [pair['model'] for pair in pinned] == [CODEX, CODEX]
    running = tasks.claim()
    assert instance.pick_manager(CLAUDE).status_code == 200
    rows = instance.db.all('SELECT * FROM tasks')
    assert next(row['state'] for row in rows if row['id'] == running['id']) == 'running'
    assert [model_settings.assignment_route(instance.db, instance.server, task) for task in rows] == pinned
    assert [tasks.get(row['id'])['next_worker_route'] for row in rows] == [{'provider': 'claude'}] * 2
    assert instance.dispatched(project)['worker']['model'] == CLAUDE  # new work


def test_sign_in_texts_of_every_runtime_are_recognised():
    from ai_manager.providers import ProviderServer
    server = ProviderServer(Settings())
    texts = [str(server.backend(name).login_error()) for name in ('codex', 'claude')]
    texts += [f'{name} is not signed in for the root host agent. The owner runs: x' for name in ('Codex', 'Claude')]
    for text in texts:
        checks = {role: {'ready': False, 'reason': text} for role in ('manager', 'worker')}
        assert {part['state'] for part in provider_settings.parts(checks).values()} == {'sign_in'}, text
