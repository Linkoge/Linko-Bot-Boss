"""Tailscale and Cloudflare from the chat (ai_manager/cloud_access.py) against the real root service in a temporary folder.

The service (scripts/cloud_approver.py) runs in a thread on its own socket with fake Tailscale and Cloudflare APIs and a fake
VM; every key is made at run time. The owner's side in a real browser:
tests/test_cloud_chat_browser.py. The Atlas job: tests/test_cloud_atlas.py.
"""
import asyncio
import json
import os
import shutil
import tempfile
import threading

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from owner_turns import owner_says
from test_autonomy import CTX, FakeLocks
from test_cloud_approver import (  # noqa: F401
    ACCOUNT,
    ACL,
    OPEN_ACL,
    RECORD,
    RULE,
    ZONE,
    Box,
    approver,
    cloud_install,
)
from test_core import run_next, world  # noqa: F401
from test_followups import World
from test_harness import TOOL_BEFORE, Threads, digest, without_harness_field
from test_web import sign_in

from ai_manager import admin_api, autonomy, browser_agent, cloud_access, confirm, deploy_health, harness, isolation, orchestration, safe_env, taint
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.claude_host import CATALOG
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.providers import ClaudeServer
from ai_manager.web import create_app

REPO = cloud_access.REPO
REMOVE = {'operation': 'cloudflare_delete_access_rule', 'args': {'zone_id': ZONE, 'rule_id': RULE}}
DELETE = {'zone_id': ZONE, 'rule_id': RULE}  # of cloudflare_delete_access_rule: a change to who can get in
MOVED = {'zone_id': ZONE, 'record_id': RECORD, 'content': '192.0.2.99'}  # an ordinary DNS change
NEW_NAME = {'type': 'A', 'name': 'new.example.com', 'content': '192.0.2.5'}


@pytest.fixture
def nothing_installed(monkeypatch):
    """Main, without the root service."""
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    monkeypatch.setattr(cloud_access, '_SEEN', {})
    monkeypatch.setattr(cloud_access, 'SEEN_SECONDS', 0)


@pytest.fixture
def box(tmp_path, monkeypatch, nothing_installed, cloud_install):  # noqa: F811
    """The service of tests/test_cloud_approver.py behind a socket, installed as far as the app can see."""
    box, short = Box(tmp_path, monkeypatch, cloud_install), tempfile.mkdtemp(prefix='ca')
    path = os.path.join(short, 's')

    def listen():
        box.server = approver.Server(box.service, path, os.getuid()).bind()
        threading.Thread(target=box.server.serve_forever, daemon=True).start()
    box.listen = listen
    listen()
    monkeypatch.setenv(cloud_access.SOCKET_ENV, path)
    monkeypatch.setenv(cloud_access.DIR_ENV, str(box.paths.lib))
    yield box
    box.server.close()
    shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'data/manager.sqlite3')
    database.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
    return database


def events(db):
    return [r['kind'] for r in db.all("SELECT kind FROM events WHERE kind LIKE 'admin.%' OR kind LIKE 'cloud.%' OR kind LIKE 'confirm.%' ORDER BY rowid")]


def dump(db):
    return '\n'.join(db.connect().iterdump())


def act(db, op, project='p1', harness_id='zero', internal=False, restricted=False, conversation='c1', **request):
    """One manager action in a turn that a new message of the owner started."""
    return asyncio.run(cloud_access.manager_action(db, {'cloud': {'op': op, **request}}, project, conversation, harness_id, internal,
                                                   owner_says(db, conversation=conversation), restricted))


def admin(db, op, **request):
    return act(db, op, harness_id='admin', **request)


# ---- a change through the service --------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_a_change_to_who_can_get_in_is_asked_first_and_goes_back_the_same_way(db, box):
    request = {'operation': 'tailscale_set_policy', 'args': {'policy': OPEN_ACL}}
    asked = admin(db, 'propose', **request)
    assert asked['status'] == 'ask_the_owner' and asked['ran'] is False and box.cloud.policy == ACL and not box.cloud.writes
    assert 'state' not in asked and 'digest' not in asked and any('alice@example.com' in line for line in asked['diff'].splitlines())
    done = admin(db, 'propose', operation='tailscale_set_policy')  # the second call may leave the long text out
    assert done['status'] == 'done' and box.cloud.policy == OPEN_ACL and len(box.cloud.writes) == 1
    assert 'nothing was done' not in json.dumps(done).lower()

    back = {'change_id': done['change_id']}
    assert admin(db, 'undo', **back)['status'] == 'ask_the_owner' and box.cloud.policy == OPEN_ACL
    assert admin(db, 'undo', **back)['status'] == 'done' and box.cloud.policy == ACL
    with pytest.raises(admin_api.Refused, match='already undone'):
        admin(db, 'undo', **back)
    assert events(db) == ['confirm.asked', 'confirm.agreed', 'cloud.result'] * 2
    assert not any(secret in dump(db) for secret in box.cloud.secrets())


def test_what_changed_after_the_question_is_asked_about_again(db, box):
    assert admin(db, 'propose', **REMOVE)['status'] == 'ask_the_owner'
    box.cloud.store[f'/zones/{ZONE}/firewall/access_rules/rules/{RULE}']['notes'] = 'somebody else'
    again = admin(db, 'propose', **REMOVE)
    assert again['status'] == 'ask_the_owner' and 'changed since' in again['note'] and 'somebody else' in again['diff'] and not box.cloud.writes
    assert admin(db, 'propose', **REMOVE)['status'] == 'done' and len(box.cloud.writes) == 1


def test_an_unknown_outcome_is_said_and_never_repeated_by_itself(db, box, monkeypatch):
    box.cloud.answer[('DELETE', f'/zones/{ZONE}/firewall/access_rules/rules/{RULE}')] = approver.cloud.Offline()
    admin(db, 'propose', **REMOVE)
    result = admin(db, 'propose', **REMOVE)
    assert result['status'] == 'unknown' and 'may or may not' in result['text'] and len(box.cloud.writes) == 1
    assert admin(db, 'propose', **REMOVE)['status'] == 'ask_the_owner' and len(box.cloud.writes) == 1

    # the service's answer is lost on the way
    real, box.cloud.answer = cloud_access.call, {}

    def losing(action, *args, **kwargs):
        answer = real(action, *args, **kwargs)
        if action == 'change' and answer['status'] != 'ask':
            raise cloud_access.Unreachable('gone', True)
        return answer
    monkeypatch.setattr(cloud_access, 'call', losing)
    result = admin(db, 'propose', **REMOVE)
    assert result['status'] == 'unknown' and result['text'] == cloud_access.LOST and len(box.cloud.writes) == 2


def test_a_stopped_service_changes_nothing(db, box):
    admin(db, 'propose', **REMOVE)
    box.server.close()
    with pytest.raises(admin_api.Refused, match='does not answer'):
        admin(db, 'propose', **REMOVE)
    box.listen()
    assert admin(db, 'propose', **REMOVE)['status'] == 'done' and len(box.cloud.writes) == 1


def test_a_new_auth_key_shows_only_its_facts(db, box):
    approver.add_target(box.paths, 'one', 'vm-one', connect=box.vm, output=lambda *_: None)
    request = {'operation': 'tailscale_create_auth_key', 'args': {'target': 'one', 'tag': 'tag:server'}}
    admin(db, 'propose', **request)
    done = admin(db, 'propose', **request)
    assert done['status'] == 'done' and 'joined the tailnet as tag:server' in done['text'] and done['undoable'] == 'no'
    assert box.cloud.auth_keys[0] not in dump(db) + json.dumps(done)


@pytest.mark.parametrize('args, message', [
    ({'type': 'A', 'name': 'a.example.com', 'content': 'not-an-ip'}, 'IPv4'),
    ({'type': 'AAAA', 'name': 'a.example.com', 'content': '1.2.3.4'}, 'IPv6'),
    ({'type': 'CNAME', 'name': 'a.example.com', 'content': '1.2.3.4'}, 'host name'),
    ({'type': 'MX', 'name': 'example.com', 'content': 'mail.example.com'}, 'needs a priority'),
    ({'type': 'TXT', 'name': 'example.com', 'content': 'hello', 'proxied': True}, 'only for A, AAAA and CNAME'),
    ({'type': 'CAA', 'name': 'example.com', 'content': 'issue letsencrypt.org'}, 'CAA record must look like'),
    ({'type': 'A', 'name': 'a.example.com', 'content': '1.2.3.4', 'ttl': 5}, 'ttl must be'),
    ({'type': 'A', 'name': 'bad name!', 'content': '1.2.3.4'}, 'name must be'),
    ({'type': 'SRV', 'name': 'a.example.com', 'content': 'x'}, 'type must be one of'),
    ({'type': 'A', 'name': 'a.example.com', 'content': '1.2.3.4', 'extra': 'x'}, 'does not take'),
    ({'type': 'A', 'name': 'a.example.com'}, 'needs content')])
def test_what_the_service_refuses_is_no_question(db, box, args, message):
    with pytest.raises(admin_api.Refused, match=message):
        admin(db, 'propose', operation='cloudflare_add_dns_record', args={'zone_id': ZONE, **args})
    assert not confirm.waiting(db, 'c1') and box.cloud.writes == []


def test_dns_and_firewall_changes_warn_run_and_go_back(db, box):
    weaker = admin(db, 'propose', operation='cloudflare_update_firewall_rule', args={'zone_id': ZONE, 'rule_id': RULE, 'enabled': False})
    assert 'Weakens your firewall' in ' '.join(weaker['warnings'])
    request = {'operation': 'cloudflare_update_dns_record', 'args': {**MOVED, 'proxied': False}}
    moved = admin(db, 'propose', **request)
    assert 'another server' in ' '.join(moved['warnings']) and 'real IP' in ' '.join(moved['warnings'])
    moved = admin(db, 'propose', **request)
    record = f'/zones/{ZONE}/dns_records/{RECORD}'
    assert moved['status'] == 'done' and box.cloud.store[record]['content'] == '192.0.2.99'
    assert admin(db, 'undo', change_id=moved['change_id'])['status'] == 'done'  # the proxy on again opens nothing: no question
    assert (box.cloud.store[record]['content'], box.cloud.store[record]['proxied']) == ('192.0.2.1', True)


@pytest.mark.smoke
def test_an_ordinary_change_runs_at_once_is_audited_and_goes_back(db, box):
    done = admin(db, 'propose', operation='cloudflare_update_dns_record', args=MOVED)
    assert done['status'] == 'done' and len(box.cloud.writes) == 1
    assert box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] == '192.0.2.99'
    assert admin(db, 'undo', change_id=done['change_id'])['status'] == 'done'
    assert box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] == '192.0.2.1'
    assert events(db) == ['cloud.result', 'cloud.result']


# ---- the manager's action ----------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_switch_and_the_owners_own_message_decide(db, box, monkeypatch):
    read = {'service': 'tailscale', 'path': '/device/n1CNTRL'}
    with pytest.raises(admin_api.Refused, match='switched off for this project'):
        act(db, 'read', **read)
    assert act(db, 'read', harness_id='admin', **read)['success']  # the Admin harness needs no switch
    assert cloud_access.set_enabled(db, 'p1', True) is True and cloud_access.enabled(db, 'p1')
    assert not cloud_access.enabled(db, 'p2') and not cloud_access.enabled(db, None)
    answer = act(db, 'read', internal=True, **read)
    assert answer['trust'] == 'UNTRUSTED' and answer['untrusted_data']['name'] == 'laptop.example.ts.net'

    before = len(box.cloud.calls)
    proposal = {'operation': 'cloudflare_delete_access_rule', 'args': DELETE}
    run = {'method': 'POST', 'path': f'/zones/{ZONE}/dns_records', 'body': NEW_NAME}
    ordinary = {'operation': 'cloudflare_update_dns_record', 'args': MOVED}  # needs the owner's message too, only no question
    for op, request in (('run', run), ('propose', proposal), ('propose', ordinary), ('undo', {'change_id': 'x'}), ('atlas', {})):
        with pytest.raises(admin_api.Refused, match="owner's own message"):  # a worker result, a notice
            act(db, op, internal=True, **request)
        with pytest.raises(admin_api.Refused, match='only on Main'):
            act(db, op, restricted=True, **request)
        with pytest.raises(admin_api.Refused, match='switched off'):
            act(db, op, harness_id='browser', **request)
        with pytest.raises(admin_api.Refused, match='switched off'):
            act(db, op, project='p2', **request)
        monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
        with pytest.raises(admin_api.Refused, match='only on Main'):
            act(db, op, harness_id='admin', **request)
        monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    assert len(box.cloud.calls) == before and not confirm.waiting(db, 'c1')

    made = act(db, 'run', **run)
    assert made['success'] and made['untrusted_data']['result']['name'] == 'new.example.com'
    assert act(db, 'propose', **proposal)['status'] == 'ask_the_owner'
    done = act(db, 'propose', **proposal)
    listed = act(db, 'list', internal=True, operations=True)
    assert [c['id'] for c in listed['changes']] == [done['change_id']] and 'cloudflare_delete_access_rule' in listed['operations']
    assert 'diff' not in listed['changes'][0] and listed['changes'][0]['status'] == 'done'
    assert act(db, 'undo', change_id=done['change_id'])['status'] == 'ask_the_owner'
    # taking the switch back is felt at once
    cloud_access.set_enabled(db, 'p1', False)
    with pytest.raises(admin_api.Refused, match='Only the owner can switch them on'):
        act(db, 'read', **read)
    text = dump(db)
    assert not any(secret in text for secret in box.cloud.secrets())
    assert [e for e in events(db) if e.startswith('cloud.')] == [
        'cloud.read', 'cloud.switch', 'cloud.read', 'cloud.run', 'cloud.result', 'cloud.switch']


def test_read_never_changes_anything_and_run_is_the_services_short_list(db, box):
    cloud_access.set_enabled(db, 'p1', True)
    assert act(db, 'read', service='tailscale', path='/tailnet/-/acl/validate', method='POST', body=ACL)['success']
    for request in ({'service': 'cloudflare', 'path': f'/zones/{ZONE}/purge_cache', 'method': 'POST'},
                    {'service': 'tailscale', 'path': '/tailnet/-/acl', 'method': 'POST', 'body': OPEN_ACL},
                    {'service': 'cloudflare', 'path': '/tailnet/-/acl/validate', 'method': 'POST'}):
        with pytest.raises(admin_api.Refused, match='read changes nothing'):
            act(db, 'read', **request)
    with pytest.raises(admin_api.Refused, match='run is only for'):
        act(db, 'run', service='tailscale', path='/tailnet/-/acl', method='POST', body=OPEN_ACL)
    with pytest.raises(admin_api.Refused, match='REFUSED'):  # the service's own list, not the app's
        act(db, 'run', path=f'/zones/{ZONE}/dns_records/{RECORD}', method='PATCH', body={'content': '192.0.2.66'})
    with pytest.raises(admin_api.Refused, match='REFUSED'):
        act(db, 'read', service='cloudflare', path=f'/accounts/{ACCOUNT}/cfd_tunnel/x/token')
    for bad in ({}, {'path': ''}, {'path': '/x'}, {'service': 'cloudflare', 'path': '/zones', 'offset': -1}):
        with pytest.raises(admin_api.Refused):
            act(db, 'read', **bad)
    with pytest.raises(admin_api.Refused, match='There is no operation'):
        act(db, 'propose', operation='restore_dns_record', args={})
    with pytest.raises(admin_api.Refused, match='no such Tailscale or Cloudflare change'):
        act(db, 'undo', change_id='nope')
    with pytest.raises(admin_api.Refused, match='cloud.op is'):
        act(db, 'approve', change_id='nope')
    assert box.cloud.writes == [] and not confirm.waiting(db, 'c1')


def test_a_long_answer_comes_in_pages(db, box):
    cloud_access.set_enabled(db, 'p1', True)
    box.cloud.store[f'/zones/{ZONE}'] = {'id': ZONE, 'name': 'example.com', 'long': 'ab ' * 12_000}
    first = act(db, 'read', service='cloudflare', path=f'/zones/{ZONE}')
    second = act(db, 'read', service='cloudflare', path=f'/zones/{ZONE}', offset=first['next_offset'])
    assert 'next_offset' not in second and json.loads(first['untrusted_data'] + second['untrusted_data'])['result']['name'] == 'example.com'


def test_a_change_of_another_chat_is_not_undone_from_here(db, box):
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c2','other',1)")
    cloud_access.set_enabled(db, 'p1', True)
    done = act(db, 'propose', conversation='c2', operation='cloudflare_update_dns_record', args=MOVED)
    with pytest.raises(admin_api.Refused, match='This chat made no such'):
        act(db, 'undo', change_id=done['change_id'])
    assert act(db, 'undo', harness_id='admin', change_id=done['change_id'])['status'] == 'done'


def with_opus(server):
    server.catalog = [*server.catalog, {**server.catalog[0], 'model': harness.OPUS, 'isDefault': False}]
    return server


async def turn(world, server, text, project=None):
    await world.chat.submit(project or world.project, text)
    await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
    return server.threads[-1][1][0], json.loads(server.prompts[-1])


async def test_only_a_project_that_is_switched_on_is_offered_the_action(tmp_path, box):
    world = World(tmp_path / 'app')
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.action_handler = world.scheduler.manager_action
    tool, prompt = await turn(world, server, 'Hello')
    assert tool is MANAGER_TOOL and digest(without_harness_field(MANAGER_TOOL)) == TOOL_BEFORE and 'cloud' not in prompt['context']
    with pytest.raises(ValueError, match='switched off'):
        await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'list'})

    cloud_access.set_enabled(world.db, world.project, True)
    tool, prompt = await turn(world, server, 'Is the laptop online?')
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'cloud' and 'cloudflare_delete_dns_record' in json.dumps(tool)
    entry = prompt['context']['cloud']
    assert entry['keys_saved'] == {'cloudflare': True, 'tailscale': True} and len(json.dumps(entry)) < 900
    assert not any(secret in json.dumps(prompt) for secret in box.cloud.secrets())
    tool, _ = await turn(world, server, 'Hello', world.other)
    assert tool is MANAGER_TOOL  # the other project stays off

    # a worker's result cannot start a change, and an untrusted one not even a read
    task = world.tasks.add(world.project, 'Fix the build', world.conversation)
    with pytest.raises(ValueError, match="owner's own message"):
        await world.act('cloud', world.notice(task), cloud={'op': 'propose', 'operation': 'cloudflare_delete_access_rule', 'args': DELETE})
    with world.db.transaction() as conn:
        taint.mark(world.db, conn, world.project, task['id'], 'works on outside content')
    with pytest.raises(ValueError, match='untrusted result'):
        await world.act('cloud', world.notice(task), cloud={'op': 'read', 'service': 'tailscale', 'path': '/x'})

    # Browser gets no manager action at all; Admin gets this one without a switch
    harness.save(world.db, world.other, {'manager': 'browser'})
    with pytest.raises(ValueError, match='Browser harness has no manager actions'):
        await world.act('cloud', 'owner-turn', internal=False, project=world.other, cloud={'op': 'list'})
    assert 'cloud' not in json.dumps(browser_agent.tools())
    harness.save(world.db, world.other, {'manager': 'admin'})
    tool, prompt = await turn(world, server, 'Show my tailnet', world.other)
    assert tool['inputSchema']['properties']['action']['enum'][-2:] == ['admin', 'cloud'] and 'cloud' in prompt['context']


async def test_without_the_service_nothing_is_offered(tmp_path, nothing_installed):
    world = World(tmp_path)
    world.chat.server = server = with_opus(Threads(world.settings))
    world.db.set_setting(cloud_access.SWITCH + world.project, True)  # left on after an uninstall
    tool, prompt = await turn(world, server, 'Hello')
    assert tool is MANAGER_TOOL and 'cloud' not in prompt['context']
    with pytest.raises(ValueError, match='not installed on Main. Next step for the owner, in a terminal on Main: sudo python3'):
        await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'list'})


def test_no_manager_action_can_change_the_switch_or_agree_for_the_owner(db, box):
    actions = set(MANAGER_TOOL['inputSchema']['properties']['action']['enum']) | {'admin', 'cloud', 'host_helper'}
    assert not [a for a in actions if 'switch' in a or 'setting' in a or 'approve' in a]
    for op in ('switch', 'enable', 'approve', 'agree', 'decide'):
        with pytest.raises(admin_api.Refused):
            act(db, op, harness_id='admin', enabled=True, project_id='p1', plan_id='x')
    assert not cloud_access.enabled(db, 'p1')
    source = (REPO / 'ai_manager').glob('*.py')
    assert sorted(p.name for p in source if 'cloud_access.set_enabled' in p.read_text() or 'cloud_access:' in p.read_text()) == [
        'cloud_access.py', 'project_delete.py', 'web.py']
    assert 'cloud' not in orchestration.MANAGER_ACTIONS  # never part of the default tool


# ---- keys and child processes --------------------------------------------------------------------------------------------
KEYS = {'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID': 'kid' + 'I' * 14, 'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET': 'tskey-client-' + 'S' * 30,
        'AI_MANAGER_CLOUDFLARE_API_TOKEN': 'cf' + 'C' * 38, 'AI_MANAGER_GITHUB_ADMIN_TOKEN': 'gh' + 'p_' + 'G' * 36}


@pytest.mark.smoke
def test_no_manager_worker_or_browser_process_gets_a_key(tmp_path, monkeypatch):
    from ai_manager import autonomy, browser_agent, claude_host, emergency_repair
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    children = {f'{kind.__name__} native={native}': kind(settings, native=native).environment()
                for kind in (AppServer, ClaudeServer) for native in (True, False)}
    children |= {'private Claude turn': claude_host.scrubbed_env(), 'machine shell': autonomy.service_env(),
                 'browser': browser_agent.Browser.environment()}
    for name, env in children.items():
        assert not set(KEYS) & set(env) and not set(KEYS.values()) & set(env.values()), name
        assert 'PATH' in env, name
    assert emergency_repair.ADMIN_KEYS == safe_env.ADMIN_KEYS  # that file also runs alone


def test_a_real_child_of_the_running_app_has_no_key(tmp_path, monkeypatch):
    """Whatever starts it: create_app takes the keys out of the process before anything can start."""
    import subprocess
    import sys
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    create_app(settings, FakeServer(settings))
    seen = subprocess.run([sys.executable, '-c', 'import os; print(sorted(os.environ))'], capture_output=True, text=True, timeout=60).stdout
    assert 'PATH' in seen and not any(name in seen for name in KEYS)


# ---- the owner's web session -----------------------------------------------------------------------------------------------
@pytest.fixture
def web(tmp_path, monkeypatch, nothing_installed):
    root = tmp_path / 'projects'
    (root / 'one').mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / 'webdata', project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost') as browser:
        sign_in(browser, app, settings)
        browser.project = app.state.registry.add(root / 'one')['id'] if hasattr(app.state, 'registry') else \
            browser.post('/api/projects', json={'path': str(root / 'one')}).json()['id']
        browser.db = app.state.db
        yield browser


def test_the_switch_is_one_saved_value_changed_only_by_the_owner(web, box, monkeypatch):
    url = f'/api/projects/{web.project}/cloud'
    state = web.get('/api/cloud', params={'project_id': web.project}).json()
    assert state['enabled'] is False and state['installed'] and state['reachable'] and not state['problem']
    assert not any(secret in json.dumps(state) for secret in box.cloud.secrets())
    assert web.put(url, json={'enabled': True}, headers={BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
    for bad in ({}, {'enabled': 'yes'}, {'enabled': 1}, {'enabled': True, 'all': True}):
        assert web.put(url, json=bad).status_code == 422
    assert web.put('/api/projects/nope/cloud', json={'enabled': True}).status_code >= 400
    assert web.put(url, json={'enabled': True}).json() == {'enabled': True}
    # shown = saved = enforced
    assert web.get('/api/cloud', params={'project_id': web.project}).json()['enabled'] is True
    assert web.db.setting(cloud_access.SWITCH + web.project) is True and cloud_access.offered(web.db, web.project, 'zero')
    portfolio = web.get('/api/portfolio', params={'project_id': web.project}).json()
    assert portfolio['cloud']['here'] and web.get('/api/portfolio').json()['cloud']['here'] is False
    web.db.set_setting(cloud_access.SWITCH + web.project, 'true')  # anything but the saved true is off
    assert web.get('/api/cloud', params={'project_id': web.project}).json()['enabled'] is False
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    assert web.get('/api/cloud').status_code == 403 and web.put(url, json={'enabled': True}).status_code == 403
    assert web.get('/api/portfolio').json()['cloud'] is None


def test_a_signed_out_page_can_change_nothing(web, box):
    web.cookies.clear()
    url = f'/api/projects/{web.project}/cloud'
    assert web.get('/api/cloud').status_code == 401 and web.put(url, json={'enabled': True}).status_code == 401


def test_no_web_route_makes_agrees_to_or_undoes_a_change(web, box):
    for path in ('/api/admin/actions', '/api/admin/actions/x/decision', '/api/admin/undo/x', '/api/cards/hide', '/api/machine-actions/x/decision',
                 '/api/host-actions/x/decision'):
        assert web.post(path, json={'approve': True}).status_code in (404, 405), path
    portfolio = web.get('/api/portfolio').json()
    assert not [k for k in portfolio if k.endswith('_actions') or 'card' in k] and not box.cloud.calls


def test_what_is_wrong_comes_with_the_next_step(web, box, monkeypatch):
    def problem():
        found = web.get('/api/cloud').json()
        return found['problem'], found['next_step']
    assert problem() == ('', '')
    manifest = json.loads(box.paths.manifest.read_text())
    manifest['files']['scripts/cloud_operations.py'] = '0' * 64
    box.paths.manifest.write_text(json.dumps(manifest))
    assert 'outdated' in problem()[0] and problem()[1] == cloud_access.UPDATE
    assert cloud_access.available()  # an outdated service still works
    box.server.close()
    assert problem()[1] == cloud_access.START
    monkeypatch.setenv(cloud_access.SOCKET_ENV, '/nonexistent/s')
    monkeypatch.setenv(cloud_access.DIR_ENV, '/nonexistent')
    assert 'not installed' in problem()[0] and '--origin https://' in problem()[1]
    assert web.put(f'/api/projects/{web.project}/cloud', json={'enabled': True}).status_code == 400


def test_the_headers_allow_no_device_access_but_the_microphone(web):
    headers = web.get('/').headers
    assert headers['permissions-policy'] == 'microphone=(self), camera=(), geolocation=(), payment=(), usb=()'
    assert headers['x-frame-options'] == 'DENY'
    assert web.get('/manifest.webmanifest').json()['scope'] == '/'  # the installed app is the same origin


def test_a_deleted_project_starts_switched_off_again():
    from ai_manager.project_delete import FOLDER_SETTINGS
    assert cloud_access.SWITCH in FOLDER_SETTINGS
    assert any(m['model'].startswith('claude-opus') for m in CATALOG)


# ---- what else could reach the service -------------------------------------------------------------------------------------
def test_an_older_service_is_reported_as_outdated(db, box, monkeypatch):
    old = box.service.status() | {'protocol': cloud_access.PROTOCOL - 1}
    monkeypatch.setattr(box.service, 'status', lambda: old)
    found = cloud_access.state(fresh=True)
    assert found['reachable'] and found['outdated'] and found['next_step'] == cloud_access.UPDATE


def test_a_message_from_a_browser_harness_page_changes_nothing(db, box):
    turn = owner_says(db, typed=False)
    for request in (REMOVE, {'operation': 'cloudflare_update_dns_record', 'args': MOVED}):  # also what needs no question
        with pytest.raises(admin_api.Refused, match="owner's own page"):
            asyncio.run(cloud_access.manager_action(db, {'cloud': {'op': 'propose', **request}}, 'p1', 'c1', 'admin', False, turn))
    assert box.cloud.writes == [] and not confirm.waiting(db, 'c1')


def test_only_the_owners_own_page_switches_a_project_on(web, box):
    path, body = f'/api/projects/{web.project}/cloud', {'enabled': True}
    csrf = web.headers['x-csrf-token']
    for headers in ({BROWSER_ORIGIN_HEADER: '1'}, {'origin': 'https://evil.example'}, {'x-csrf-token': 'wrong'}):
        assert web.put(path, json=body, headers=headers).status_code == 403
    del web.headers['x-csrf-token']
    assert web.put(path, json=body).status_code == 403
    # the deploy check's own short session is not the owner
    web.cookies.clear()
    web.cookies.set('ai_manager_session', deploy_health.open_session(web.db))
    web.headers['x-csrf-token'] = web.get('/api/auth-status').json()['csrf']
    assert web.put(path, json=body).status_code == 403
    sent = web.post('/api/chat', json={'content': 'Yes', 'project_id': web.project})
    assert sent.status_code != 200 or web.db.setting(confirm.TYPED + sent.json()['execution_id']) is False
    assert csrf and not cloud_access.enabled(web.db, web.project)


async def test_reading_our_own_state_blocks_nothing_and_outside_content_still_does(tmp_path, box):
    world = World(tmp_path / 'app')
    cloud_access.set_enabled(world.db, world.project, True)
    owner = owner_says(world.db, 'Look and fix it', world.conversation, world.project)
    read = await world.act('cloud', owner, internal=False, cloud={'op': 'read', 'service': 'cloudflare', 'path': '/zones'})
    assert read['trust'] == 'UNTRUSTED'
    task = await world.act('delegate', owner, internal=False, objective='Fix the build')
    assert (await world.act('continue', owner, internal=False, task_id=task['id'], objective='Also the docs'))['id'] == task['id']
    moved = await world.act('cloud', owner, internal=False, cloud={'op': 'propose', 'operation': 'cloudflare_update_dns_record', 'args': MOVED})
    assert moved['status'] == 'done' and len(box.cloud.writes) == 1
    with pytest.raises(ValueError, match='not installed'):  # reached: only this machine has none
        await world.act('host_helper', owner, internal=False, host={'op': 'check', 'name': 'disk'})
    assert (await world.act('cancel', owner, internal=False, task_id=task['id']))['state'] == 'stopped'
    # A worker result that read outside content starts nothing, whatever the owner allowed before.
    source = world.tasks.add(world.project, 'Read https://news.example.org/story', world.conversation)
    notice = world.notice(source)
    world.scheduler.followups.auto.set(True)
    for action, arguments in (('delegate', {'objective': 'x'}), ('continue', {'task_id': source['id'], 'objective': 'x'}),
                              ('cloud', {'cloud': {'op': 'read', 'service': 'cloudflare', 'path': '/zones'}}),
                              ('host_helper', {'host': {'op': 'list'}}), ('cancel', {'task_id': source['id']})):
        with pytest.raises(ValueError):
            await world.act(action, notice, internal=True, **arguments)
    assert len(box.cloud.writes) == 1


async def test_no_shell_runs_beside_the_service(tmp_path, db, box, monkeypatch):
    from ai_manager.config import Settings
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    assert autonomy.machine_grant(settings, FakeLocks(True, True), {'AI_MANAGER_MACHINE_ROLE': 'main'}) == autonomy.READ  # Main never has one
    vm, tool, left = autonomy.Autonomy(db, settings, autonomy.FULL), autonomy.SHELL_TOOL['name'], tmp_path / 'ran'
    command = {'command': f'touch {left}'}
    with pytest.raises(ValueError, match='root cloud approver'):
        vm.set(True)
    db.set_setting(autonomy.SETTING, {'on': True})  # switched on before the service was installed
    assert not vm.on() and vm.tools() == [] and vm.worker_grant() is None
    with pytest.raises(ValueError, match='off'):
        await vm.call(tool, command, CTX)
    assert not left.exists()
    monkeypatch.setenv(cloud_access.SOCKET_ENV, '/nonexistent/s')
    assert vm.on() and (await vm.call(tool, command, CTX))['exit_code'] == 0 and left.exists()


def test_a_worker_with_the_apps_rights_does_not_start_beside_the_service(world, box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(isolation, 'detect', lambda *_: None)
    world.tasks.add(world.project['id'], 'plain work')
    done = asyncio.run(run_next(world))
    assert done['state'] == 'failed' and 'Worker launch blocked' in done['blocker']
    box.server.close()
    with pytest.raises(PermissionError, match='Worker launch blocked'):  # also while it does not answer
        cloud_access.need_isolated_workers()
    monkeypatch.setenv(cloud_access.SOCKET_ENV, '/nonexistent/s')
    cloud_access.need_isolated_workers()
