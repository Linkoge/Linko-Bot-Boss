import asyncio
from types import SimpleNamespace

import pytest
from test_web import client as web_client  # noqa: F401, F811
from test_web import sign_in

from ai_manager.account_usage import AccountUsage
from ai_manager.codex import AppServer


def snapshot(used=48, duration=300, reset=2000):
    return {"usedPercent": used, "windowDurationMins": duration, "resetsAt": reset}


def payload():
    # Installed 0.162.1 read shape; durations/percentages actually observed.
    return {"rateLimitsByLimitId": {"codex": {
        "limitId": "codex", "planType": "plus", "primary": snapshot(),
        "secondary": snapshot(41, 10080, 3000),
    }}, "rateLimits": {"primary": snapshot(99)}}


def cache():
    return AccountUsage(SimpleNamespace(), clock=lambda: 1000, monotonic=lambda: 10)


def test_installed_shape_multi_bucket_precedence_and_reset_math():
    usage = cache()
    usage.update(payload(), replace=True)
    result = usage.view()
    one, two = result["buckets"][0]["windows"]
    assert (one["used_percent"], one["remaining_percent"], one["reset_in_seconds"]) == (48, 52, 1000)
    assert (one["label"], two["label"], two["remaining_percent"]) == (
        "Five-hour allowance", "Weekly allowance", 59)
    assert result["scope"] == "account" and result["status"] == "available"
    assert result["last_successful_refresh_at"] == 1000


@pytest.mark.parametrize("used", [None, True, -1, "41", float('nan'), float('inf')])
def test_invalid_values_never_fabricate_remaining(used):
    usage = cache()
    usage.update({"rateLimits": {"primary": snapshot(used, None, None)}})
    w = usage.view()["buckets"][0]["windows"][0]
    assert w["used_percent"] is None and w["remaining_percent"] is None
    assert w["resets_at"] is None and w["reset_in_seconds"] is None
    assert usage.view()["status"] == "unavailable"


def test_changed_missing_reversed_windows_and_expired_reset():
    usage = cache()
    usage.update({"rateLimits": {"primary": snapshot(0, 10080, 900), "secondary": snapshot(100, 15, None)}})
    a, b = usage.view()["buckets"][0]["windows"]
    assert a["remaining_percent"] == 100 and a["stale"] and a["reset_in_seconds"] == 0
    assert b["remaining_percent"] == 0 and b["label"] == "15-minute allowance"
    usage.update({"rateLimits": {"primary": snapshot(105, 60)}}, replace=True)
    w = usage.view()["buckets"][0]["windows"]
    assert len(w) == 1 and w[0]["remaining_percent"] == 0 and w[0]["used_percent"] == 105
    usage.update({}, replace=True)
    assert usage.view()["status"] == "unavailable" and not usage.view()["buckets"]


def test_notifications_do_not_relabel_other_buckets_or_refresh_old_observations():
    usage = cache()
    usage.update(payload())
    usage.clock = lambda: 1200
    usage.update({"rateLimits": {"limitId": "codex_other", "primary": snapshot(17, 60)}})
    buckets = usage.view()["buckets"]
    assert len(buckets) == 2 and buckets[0]["windows"][0]["stale"]
    assert not buckets[1]["windows"][0]["stale"]
    usage.invalidate()
    assert not usage.view()["buckets"]


@pytest.mark.asyncio
async def test_coalesced_metadata_only_read_cooldown_stale_failure_and_recovery():
    usage = cache()
    calls = []

    async def start():
        if not calls:
            usage.invalidate()  # Installed App Server initializes account/updated.

    async def request(method, params, timeout):
        calls.append((method, params, timeout))
        await asyncio.sleep(0)
        return payload()

    usage.server.start, usage.server.request = start, request
    results = await asyncio.gather(*[usage.read() for _ in range(10)])
    assert len(calls) == 1 and all(r["status"] == "available" for r in results)
    assert calls[0][0] == 'account/rateLimits/read'
    assert calls[0][1] == {}

    async def fail(*args, **kwargs):
        raise RuntimeError("private diagnostics")

    usage.server.request = fail
    usage.monotonic = lambda: 71
    usage.clock = lambda: 1061
    result = await usage.read()
    assert result["status"] == "stale" and 'private' not in result["error"]
    assert result["last_attempt_at"] == 1061
    assert result["last_successful_refresh_at"] == 1000
    assert result["buckets"][0]["windows"][0]["remaining_percent"] == 52
    usage.server.request = request
    usage.monotonic = lambda: 132
    usage.clock = lambda: 1122
    recovered = await usage.read()
    assert recovered["error"] is None
    assert recovered["last_successful_refresh_at"] == 1122
    usage.clock = lambda: 1130
    cached = await usage.read()
    assert cached["last_successful_refresh_at"] == 1122
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_real_transport_notification_and_account_change(tmp_path):
    usage = cache()
    server = AppServer(SimpleNamespace(data_dir=tmp_path))
    server.usage_listener, server.usage_invalidate = usage.update, usage.invalidate
    stream = asyncio.StreamReader()
    import json
    stream.feed_data((json.dumps({"method": "account/rateLimits/updated", "params": payload()})+'\n').encode())
    stream.feed_eof()
    await server._read(SimpleNamespace(stdout=stream))
    assert usage.view()["buckets"][0]["windows"][0]["remaining_percent"] == 52
    stream = asyncio.StreamReader()
    stream.feed_data(b'{"method":"account/updated","params":{"authMode":null}}\n')
    stream.feed_eof()
    await server._read(SimpleNamespace(stdout=stream))
    assert not usage.view()["buckets"]


def test_authenticated_api_unavailable_and_account_wide(web_client):  # noqa: F811
    browser, app, settings = web_client
    assert browser.get('/api/account-usage').status_code == 401
    sign_in(browser, app, settings)
    assert browser.get('/api/account-usage').json()['status'] == 'unavailable'
    assert browser.get('/api/account-usage?project_id=nonexistent').status_code == 409


def test_authenticated_api_real_shape_and_throttling(web_client):  # noqa: F811
    browser, app, settings = web_client
    sign_in(browser, app, settings)
    calls = []

    async def request(method, params, timeout):
        calls.append(method)
        return payload()

    app.state.chat.server.request = request
    first = browser.get('/api/account-usage').json()
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    second = browser.get('/api/account-usage?project_id=' + project).json()
    assert first['buckets'][0]['windows'][0]['remaining_percent'] == 52
    assert first['buckets'] == second['buckets']
    assert calls == ['account/rateLimits/read']
    assert not app.state.db.all('SELECT * FROM executions')


@pytest.mark.asyncio
async def test_account_change_during_read_discards_old_account_result():
    usage = cache()

    async def start():
        pass

    async def request(*args, **kwargs):
        usage.invalidate()
        return payload()

    usage.server.start, usage.server.request = start, request
    assert not (await usage.read())['buckets']


def test_absent_codex_bucket_is_not_replaced_by_model_specific_quota():
    usage = cache()
    usage.update({'rateLimitsByLimitId': {'codex_other': {'primary': snapshot(42, 300)}}})
    assert [b['id'] for b in usage.view()['buckets']] == ['codex_other']


@pytest.mark.asyncio
async def test_failed_first_refresh_never_establishes_success():
    usage = cache()

    async def fail():
        raise RuntimeError("unavailable")

    usage.server.start = fail
    result = await usage.read()
    assert result["last_attempt_at"] == 1000
    assert result["last_successful_refresh_at"] is None
    assert result["status"] == "unavailable"


def test_successful_freshness_requires_usable_account_window_and_invalidates():
    usage = cache()
    for reading in ({}, {"rateLimits": {"primary": snapshot(None)}},
                    {"rateLimitsByLimitId": {"codex_other": {"primary": snapshot()}}}):
        usage.update(reading, replace=True)
        assert usage.view()["last_successful_refresh_at"] is None
    usage.update(payload(), replace=True)
    usage.clock = lambda: 1100
    usage.update({"rateLimitsByLimitId": {"codex_other": {"primary": snapshot()}}})
    assert usage.view()["last_successful_refresh_at"] == 1000
    usage.invalidate()
    assert usage.view()["last_successful_refresh_at"] is None


@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_reset_credit_details_counts_and_balance_are_independent(provider):
    usage = cache()
    usage.update({'rateLimits': {'limitId': provider, 'primary': snapshot(),
                                'credits': {'balance': '12.50', 'hasCredits': True, 'unlimited': False}},
                  'rateLimitResetCredits': {'availableCount': 4, 'credits': [
                      {'status': 'available', 'expiresAt': 2000},
                      {'status': 'available', 'expiresAt': None},
                      {'status': 'available'},
                      {'status': 'consumed', 'expiresAt': 3000}]}}, replace=True)
    result = usage.view()
    assert result['provider'] == provider
    assert result['reset_credits'] == {'available_count': 4, 'credits': [
        {'expires_at': 2000, 'expiration_known': True},
        {'expires_at': None, 'expiration_known': True},
        {'expires_at': None, 'expiration_known': False}]}
    assert result['buckets'][0]['credits']['balance'] == '12.50'
    usage.update({'rateLimitResetCredits': {'availableCount': 0, 'credits': None}}, replace=True)
    assert usage.view()['reset_credits'] == {'available_count': 0, 'credits': None}
    usage.invalidate()
    assert usage.view()['reset_credits'] == {'available_count': None, 'credits': None}


@pytest.mark.parametrize('count', [True, -1, '3', float('nan'), None])
def test_unsupported_reset_credit_values_are_unavailable(count):
    usage = cache()
    usage.update({'rateLimitResetCredits': {'availableCount': count, 'credits': 'unknown'}})
    assert usage.view()['reset_credits'] == {'available_count': None, 'credits': None}


@pytest.mark.asyncio
async def test_claude_persisted_readings_keep_observation_time(tmp_path):
    from ai_manager.claude_host import Host

    host = Host.__new__(Host)
    host.limits_file = tmp_path / 'limits.json'
    events = []

    async def notify(method, payload):
        events.append(payload)

    host.notify = notify
    await host.limits({'unifiedWindows': {'five_hour': {'utilization': .25, 'resetsAt': 2000}}})
    first = await host.rpc_account_rateLimits_read({})
    assert first == events[-1]
    assert first == await host.rpc_account_rateLimits_read({})
    usage = cache()
    usage.clock = lambda: first['observedAt'] + 200
    usage.update(first, replace=True)
    result = usage.view()
    assert result['provider'] == 'claude' and result['buckets'][0]['windows'][0]['stale']
    assert result['reset_credits']['available_count'] is None
    assert result['buckets'][0]['credits']['balance'] is None
    assert result['last_successful_refresh_at'] == first['observedAt']


def test_count_only_refresh_and_expiring_credit_staleness():
    usage = cache()
    usage.update({'rateLimitResetCredits': {'availableCount': 2, 'credits': [
        {'status': 'available', 'expiresAt': 1100}]}}, replace=True)
    assert usage.view()['status'] == 'available'
    assert usage.view()['last_successful_refresh_at'] == 1000
    usage.clock = lambda: 1101
    assert usage.view()['metadata_stale'] and usage.view()['status'] == 'stale'
    usage.update({}, replace=True)
    assert usage.view()['reset_credits']['available_count'] is None


@pytest.mark.asyncio
async def test_claude_flat_events_merge_windows_without_refreshing_other_window(tmp_path, monkeypatch):
    from ai_manager.claude_host import Host

    host = Host.__new__(Host)
    host.limits_file = tmp_path / 'limits.json'
    emitted = []

    async def notify(method, data):
        emitted.append(data)

    host.notify = notify
    monkeypatch.setattr('ai_manager.claude_host.time.time', lambda: 1000)
    await host.limits({'status': 'allowed_warning', 'rateLimitType': 'five_hour',
                       'utilization': .37, 'resetsAt': 3000})
    monkeypatch.setattr('ai_manager.claude_host.time.time', lambda: 1200)
    await host.limits({'status': 'allowed_warning', 'rateLimitType': 'seven_day',
                       'utilization': .12, 'resetsAt': 9000})
    usage = cache()
    usage.clock = lambda: 1200
    usage.update(await host.rpc_account_rateLimits_read({}), replace=True)
    five, week = usage.view()['buckets'][0]['windows']
    assert (five['remaining_percent'], five['observed_at'], five['stale']) == (63, 1000, True)
    assert (week['remaining_percent'], week['observed_at'], week['stale']) == (88, 1200, False)
    for bad in [None, [], {'unifiedWindows': []}, {'unifiedWindows': {'five_hour': []}},
                {'rateLimitType': 'five_hour', 'utilization': True},
                {'rateLimitType': 'five_hour', 'utilization': float('nan')},
                {'rateLimitType': 'five_hour', 'utilization': -1}]:
        await host.limits(bad)
    assert len(emitted) == 2
    assert (await host.rpc_account_rateLimits_read({}))['observedAt'] == 1200


@pytest.mark.smoke
def test_usage_api_resolves_same_saved_manager_as_dispatch_with_provider_isolation(tmp_path):
    from fastapi.testclient import TestClient
    from test_model_settings import SOL, SONNET, CatalogServer

    from ai_manager.config import Settings
    from ai_manager.model_settings import active, current, manager_route, save, set_lock
    from ai_manager.providers import ProviderServer
    from ai_manager.web import create_app

    root = tmp_path / 'projects'
    root.mkdir()
    (root / 'locked').mkdir()
    (root / 'unlocked').mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    calls, failing = [], set()

    class UsageServer(CatalogServer):
        def __init__(self, provider):
            super().__init__(settings)
            self.provider = provider

        async def request(self, method, params, timeout=30):
            if method != 'account/rateLimits/read':
                return await super().request(method, params, timeout)
            calls.append(self.provider)
            if self.provider in failing:
                raise RuntimeError('No limits')
            return {'rateLimits': {'limitId': self.provider, 'primary': snapshot(25 if self.provider == 'claude' else 80,
                                                                                reset=time.time()+3600)}}

    import time
    backends = {p: UsageServer(p) for p in ('codex', 'claude')}
    server = ProviderServer(settings, active=lambda: active(app.state.db), backends=backends)
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url="http://localhost") as browser:
        sign_in(browser, app, settings)
        db = app.state.db
        locked = app.state.registry.add(root / 'locked')['id']
        unlocked = app.state.registry.add(root / 'unlocked')['id']
        save(db, server, {**current(db, server), 'manager': {'model': SOL, 'effort': 'low'}})
        set_lock(db, locked, {'revision': current(db, server, locked)['revision'], 'locked': True}, server)
        save(db, server, {**current(db, server, locked), 'manager': {'model': SONNET, 'effort': 'high'}}, locked)
        for project, provider, remaining in [(locked, 'claude', 75), (unlocked, 'codex', 20), (None, 'codex', 20)]:
            data = browser.get('/api/account-usage', params={'project_id': project} if project else {}).json()
            assert data['manager'] == manager_route(db, project) and data['provider'] == provider
            assert data['buckets'][0]['id'] == provider
            assert data['buckets'][0]['windows'][0]['remaining_percent'] == remaining
            assert set(data['providers']) == {'codex', 'claude'}
            assert data['providers']['codex']['buckets'][0]['windows'][0]['remaining_percent'] == 20
            assert data['providers']['claude']['buckets'][0]['windows'][0]['remaining_percent'] == 75
        assert calls == ['codex', 'claude']  # One read per provider, shared across all contexts and both UI views.
        # A provider notification stays in its own cache even while global uses the other provider.
        backends['claude'].usage_invalidate()
        failing.add('claude')
        unavailable = browser.get('/api/account-usage', params={'project_id': locked}).json()
        assert unavailable['provider'] == 'claude' and unavailable['status'] == 'unavailable'
        assert unavailable['buckets'] == []
        assert unavailable['providers']['claude']['status'] == 'unavailable'
        assert unavailable['providers']['codex']['buckets'][0]['windows'][0]['remaining_percent'] == 20
        # Failure in the current manager's backend cannot hide the other provider either.
        backends['codex'].usage_invalidate()
        failing.remove('claude')
        backends['claude'].usage_invalidate()
        failing.add('codex')
        failed_codex = browser.get('/api/account-usage').json()
        assert failed_codex['status'] == 'unavailable'
        assert failed_codex['providers']['codex']['buckets'] == []
        assert failed_codex['providers']['claude']['buckets'][0]['windows'][0]['remaining_percent'] == 75
        set_lock(db, locked, {'revision': current(db, server, locked)['revision'], 'locked': False}, server)
        assert browser.get('/api/account-usage', params={'project_id': locked}).json()['provider'] == 'codex'
