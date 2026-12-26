"""Tailscale and Cloudflare from the chat (ai_manager/cloud_approvals.py) against the real root service in a temporary folder.

The service (scripts/cloud_approver.py) runs in a thread on its own socket with fake Tailscale and Cloudflare APIs, a fake VM
and a software passkey that makes real signatures; every key is made at run time. The owner's side in a real browser:
tests/test_cloud_approvals_browser.py.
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
from test_cloud_approver import ACCOUNT, ACL, OPEN_ACL, RECORD, RULE, ZONE, Box, approver, cloud_install  # noqa: F401
from test_followups import World
from test_harness import TOOL_BEFORE, Threads, digest, without_harness_field
from test_web import sign_in

from ai_manager import admin_api, browser_agent, cloud_approvals, harness, orchestration, risk, safe_env, taint
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.claude_host import CATALOG
from ai_manager.cloud_approvals import Approvals
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.providers import ClaudeServer
from ai_manager.web import create_app

REPO = cloud_approvals.REPO
DELETE = {'zone_id': ZONE, 'record_id': RECORD}
NEW_NAME = {'type': 'A', 'name': 'new.example.com', 'content': '192.0.2.5'}


@pytest.fixture
def nothing_installed(monkeypatch):
    """Main, without the root service."""
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    monkeypatch.setattr(cloud_approvals, '_SEEN', {})
    monkeypatch.setattr(cloud_approvals, 'SEEN_SECONDS', 0)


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
    monkeypatch.setenv(cloud_approvals.SOCKET_ENV, path)
    monkeypatch.setenv(cloud_approvals.DIR_ENV, str(box.paths.lib))
    yield box
    box.server.close()
    shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'data/manager.sqlite3')
    database.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
    return database


def one(approvals, card_id):
    return next(c for c in approvals.cards() if c['id'] == card_id)


def sign(box, approvals, card, **changes):
    return box.key.get(one(approvals, card['id'])['public_key'], **changes)


def approve(box, approvals, card):
    return approvals.decide(card['id'], True, sign(box, approvals, card))


def events(db):
    return [r['kind'] for r in db.all("SELECT kind FROM events WHERE kind LIKE 'admin.%' OR kind LIKE 'cloud.%' ORDER BY rowid")]


def dump(db):
    return '\n'.join(db.connect().iterdump())


def act(db, op, project='p1', harness_id='zero', internal=False, restricted=False, execution=None, **request):
    return asyncio.run(cloud_approvals.manager_action(db, {'cloud': {'op': op, **request}}, project, 'c1', harness_id, internal, execution,
                                                      restricted))


# ---- the card stands for the service's plan ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_a_change_waits_for_the_passkey_runs_once_and_undo_is_a_new_card(db, box):
    approvals = Approvals(db)
    card = approvals.propose('tailscale_set_policy', {'policy': OPEN_ACL}, 'c1')
    assert card['status'] == 'pending' and box.cloud.policy == ACL and 'args' not in card
    plan = box.ask('card', plan_id=card['plan_id'])['result']
    for ours, theirs in (('description', 'summary'), ('diff', 'diff'), ('drawbacks', 'warnings'), ('expires_at', 'expires_at'),
                         ('undo_text', 'undo_text'), ('undoable', 'undoable')):
        assert card[ours] == plan[theirs]  # the service's own words, unchanged
    assert approvals.propose('tailscale_set_policy', {'policy': OPEN_ACL}, 'c1')['id'] == card['id']  # no second card

    # an "approve" without a valid signature runs nothing and the card still waits
    good = sign(box, approvals, card)
    for bad in (None, True, {}, {'id': 'x'}, {**good, 'signature': 5}, {**good, 'more': 'x'}):
        with pytest.raises(admin_api.Refused, match='needs your passkey'):
            approvals.decide(card['id'], True, bad)
    with pytest.raises(cloud_approvals.ServiceRefused, match='Not approved'):
        approvals.decide(card['id'], True, {**good, 'signature': good['signature'][:-8] + 'AAAAAAAA'})
    assert one(approvals, card['id'])['status'] == 'pending' and box.cloud.policy == ACL and box.cloud.writes == []

    done = approve(box, approvals, card)
    assert done['status'] == 'done' and box.cloud.policy == OPEN_ACL and len(box.cloud.writes) == 1
    with pytest.raises(admin_api.Refused, match='already decided'):
        approvals.decide(card['id'], True, good)
    assert one(approvals, card['id'])['undo_status'] == 'available'

    back = approvals.undo(card['id'], 'c1')
    assert back['status'] == 'pending' and back['undo_of'] == card['id'] and box.cloud.policy == OPEN_ACL
    assert approvals.undo(card['id'], 'c1')['id'] == back['id']
    assert approve(box, approvals, back)['status'] == 'done' and box.cloud.policy == ACL
    assert one(approvals, card['id'])['undo_status'] == 'undone'
    with pytest.raises(admin_api.Refused, match='already undone'):
        approvals.undo(card['id'], 'c1')
    assert events(db) == ['admin.requested', 'admin.not_approved', 'admin.approved', 'admin.result', 'admin.undo_requested',
                          'admin.approved', 'admin.result']
    assert not any(secret in dump(db) for secret in box.cloud.secrets())


def test_editing_a_saved_card_changes_nothing_that_is_shown_or_runs(db, box):
    approvals = Approvals(db)
    card = approvals.propose('cloudflare_delete_dns_record', DELETE, 'c1')
    other = approvals.propose('cloudflare_delete_worker', {'account_id': ACCOUNT, 'name': 'worker'}, 'c1')
    saved = db.setting('admin_action:' + card['id'])
    db.set_setting('admin_action:' + card['id'], {**saved, 'description': 'Something harmless', 'diff': '', 'drawbacks': [], 'status': 'pending',
                                                  'args': {'zone_id': ZONE, 'record_id': RULE}, 'op': 'cloudflare_add_dns_record'})
    assert one(approvals, card['id'])['description'] == card['description'] and one(approvals, card['id'])['diff'] == card['diff']
    assert approve(box, approvals, card)['status'] == 'done'
    assert [c[:2] for c in box.cloud.writes] == [('DELETE', f'/zones/{ZONE}/dns_records/{RECORD}')]
    # pointing a card at another plan needs a signature over that plan
    signature = sign(box, approvals, other)
    third = approvals.propose('cloudflare_set_zone_setting', {'zone_id': ZONE, 'setting': 'ssl', 'value': 'off'}, 'c1')
    db.set_setting('admin_action:' + other['id'], {**db.setting('admin_action:' + other['id']), 'plan_id': third['plan_id']})
    with pytest.raises(admin_api.Refused, match='signed something else'):
        approvals.decide(other['id'], True, signature)
    # a card marked as decided in the database is not a decision either
    db.set_setting('admin_action:' + third['id'], {**db.setting('admin_action:' + third['id']), 'status': 'done'})
    assert len(box.cloud.writes) == 1


def test_no_needs_no_passkey_and_a_declined_card_is_final(db, box):
    approvals = Approvals(db)
    card = approvals.propose('cloudflare_delete_dns_record', DELETE, 'c1')
    signature = sign(box, approvals, card)
    assert approvals.decide(card['id'], False)['status'] == 'declined'
    assert box.ask('card', plan_id=card['plan_id'])['result']['status'] == 'declined'
    with pytest.raises(admin_api.Refused, match='already decided'):
        approvals.decide(card['id'], True, signature)
    with pytest.raises(admin_api.Refused, match='Approve or No'):
        approvals.decide(card['id'], 'yes')
    with pytest.raises(admin_api.Refused, match='cannot be prepared again'):
        approvals.again(card['id'])
    assert box.cloud.writes == []


def test_an_expired_or_changed_card_can_be_prepared_again_from_the_live_state(db, box):
    approvals = Approvals(db)
    args = {'zone_id': ZONE, 'record_id': RECORD, 'content': '192.0.2.77'}
    card = approvals.propose('cloudflare_update_dns_record', args, 'c1', warnings=[risk.PASTED])
    signature = sign(box, approvals, card)
    box.time += 601
    assert one(approvals, card['id'])['status'] == 'expired'
    with pytest.raises(admin_api.Refused, match='expired'):
        approvals.decide(card['id'], True, signature)
    box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] = '192.0.2.50'  # changed in the meantime
    fresh = approvals.again(card['id'])
    assert fresh['plan_id'] != card['plan_id'] and '192.0.2.50' in fresh['diff'] and '192.0.2.50' not in card['diff']
    assert fresh['request_warnings'] == [risk.PASTED] and one(approvals, card['id'])['replaced_by'] == fresh['id']
    with pytest.raises(admin_api.Refused, match='cannot be prepared again'):
        approvals.again(card['id'])

    box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] = '192.0.2.51'
    refused = approve(box, approvals, fresh)
    assert refused['status'] == 'refused' and refused['code'] == 'changed' and box.cloud.writes == []
    last = approvals.again(fresh['id'])
    assert approve(box, approvals, last)['status'] == 'done'
    # an expired undo is prepared again as an undo
    back = approvals.undo(last['id'], 'c1')
    box.time += 601
    again = approvals.again(back['id'])
    assert again['undo_of'] == last['id'] and approve(box, approvals, again)['status'] == 'done'
    assert box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] == '192.0.2.51'


def test_an_unknown_outcome_is_said_and_never_offered_again(db, box, monkeypatch):
    approvals = Approvals(db)
    card = approvals.propose('cloudflare_delete_dns_record', DELETE, 'c1')
    box.cloud.answer[('DELETE', f'/zones/{ZONE}/dns_records/{RECORD}')] = approver.cloud.Offline()
    result = approve(box, approvals, card)
    assert result['status'] == 'unknown' and 'may or may not' in result['error']
    with pytest.raises(admin_api.Refused, match='cannot be prepared again'):
        approvals.again(card['id'])

    # the service's answer is lost on the way: the app asks what happened and never sends the change again
    card = approvals.propose('cloudflare_delete_worker', {'account_id': ACCOUNT, 'name': 'worker'}, 'c1')
    signature, real = sign(box, approvals, card), cloud_approvals.call
    asked = []

    def losing(action, *args, **kwargs):
        asked.append(action)
        result = real(action, *args, **kwargs)
        if action == 'approve':
            raise cloud_approvals.Unreachable('gone', True)
        return result
    monkeypatch.setattr(cloud_approvals, 'call', losing)
    with pytest.raises(cloud_approvals.Unreachable):
        approvals.decide(card['id'], True, signature)
    assert one(approvals, card['id'])['status'] == 'done' and asked.count('approve') == 1

    # nobody answers afterwards: unknown, until the service is there again and knows
    card = approvals.propose('cloudflare_delete_pages_project', {'account_id': ACCOUNT, 'name': 'site'}, 'c1')
    signature = sign(box, approvals, card)

    def dead(action, *args, **kwargs):
        if action == 'card' and 'approve' not in asked:
            return real(action, *args, **kwargs)
        asked.append(action)
        raise cloud_approvals.Unreachable('gone', True)
    asked.clear()
    monkeypatch.setattr(cloud_approvals, 'call', dead)
    with pytest.raises(cloud_approvals.Unreachable):
        approvals.decide(card['id'], True, signature)
    assert one(approvals, card['id'])['status'] == 'unknown' and 'never repeated' in one(approvals, card['id'])['error']
    monkeypatch.setattr(cloud_approvals, 'call', real)
    assert one(approvals, card['id'])['status'] == 'pending'  # the request never arrived


def test_a_stopped_service_leaves_the_card_waiting(db, box):
    approvals = Approvals(db)
    card = approvals.propose('cloudflare_delete_dns_record', DELETE, 'c1')
    signature = sign(box, approvals, card)
    box.server.close()
    shown = one(approvals, card['id'])
    assert shown['unreachable'] and shown['status'] == 'pending' and 'public_key' not in shown
    for decision in ((True, signature), (False,)):
        with pytest.raises(cloud_approvals.Unreachable, match='does not answer'):
            approvals.decide(card['id'], *decision)
    assert cloud_approvals.state()['next_step'] == cloud_approvals.START
    box.listen()
    assert approve(box, approvals, card)['status'] == 'done'


def test_a_new_auth_key_shows_only_its_facts(db, box):
    approver.add_target(box.paths, 'one', 'vm-one', connect=box.vm, output=lambda *_: None)
    approvals = Approvals(db)
    card = approvals.propose('tailscale_create_auth_key', {'target': 'one', 'tag': 'tag:server'}, 'c1')
    done = approve(box, approvals, card)
    assert done['status'] == 'done' and set(done['key']) == {'id', 'tag', 'target', 'expires', 'outcome'} and done['key']['outcome'] == 'joined'
    key = box.cloud.auth_keys[0]
    assert key not in dump(db) and key not in json.dumps(approvals.cards()) and done['undoable'] == 'no'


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
def test_what_the_service_refuses_makes_no_card(db, box, args, message):
    with pytest.raises(admin_api.Refused, match=message):
        Approvals(db).propose('cloudflare_add_dns_record', {'zone_id': ZONE, **args}, 'c1')
    assert Approvals(db).list() == [] and box.cloud.writes == []


def test_dns_and_firewall_changes_warn_run_and_go_back(db, box):
    approvals = Approvals(db)
    moved = approvals.propose('cloudflare_update_dns_record', {**DELETE, 'content': '192.0.2.99', 'proxied': False}, 'c1')
    assert 'another server' in ' '.join(moved['drawbacks']) and 'real IP' in ' '.join(moved['drawbacks'])
    weaker = approvals.propose('cloudflare_update_firewall_rule', {'zone_id': ZONE, 'rule_id': RULE, 'enabled': False}, 'c1')
    assert 'Weakens your firewall' in ' '.join(weaker['drawbacks'])
    added = approvals.propose('cloudflare_add_dns_record', {'zone_id': ZONE, 'type': 'TXT', 'name': 'x.example.com', 'content': 'v=1'}, 'c1')
    assert added['drawbacks'] == [] and added['undoable'] == 'yes'
    record = box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']
    assert approve(box, approvals, moved)['status'] == 'done'
    assert box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] == '192.0.2.99'
    assert approve(box, approvals, approvals.undo(moved['id'], 'c1'))['status'] == 'done'
    now = box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']
    assert (now['content'], now['proxied']) == (record['content'], True) == ('192.0.2.1', True)


# ---- the manager's action ----------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_switch_and_the_owners_own_message_decide(db, box, monkeypatch):
    read = {'service': 'tailscale', 'path': '/device/n1CNTRL'}
    with pytest.raises(admin_api.Refused, match='switched off for this project'):
        act(db, 'read', **read)
    assert act(db, 'read', harness_id='admin', **read)['success']  # the Admin harness needs no switch
    assert cloud_approvals.set_enabled(db, 'p1', True) is True and cloud_approvals.enabled(db, 'p1')
    assert not cloud_approvals.enabled(db, 'p2') and not cloud_approvals.enabled(db, None)
    answer = act(db, 'read', internal=True, **read)
    assert answer['trust'] == 'UNTRUSTED' and answer['untrusted_data']['name'] == 'laptop.example.ts.net'

    before = len(box.cloud.calls)
    proposal = {'operation': 'cloudflare_delete_dns_record', 'args': DELETE}
    run = {'method': 'POST', 'path': f'/zones/{ZONE}/dns_records', 'body': NEW_NAME}
    for op, request in (('run', run), ('propose', proposal), ('undo', {'card_id': 'x'})):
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
    assert len(box.cloud.calls) == before and Approvals(db).list() == []

    made = act(db, 'run', **run)
    assert made['success'] and made['untrusted_data']['result']['name'] == 'new.example.com'
    card = act(db, 'propose', **proposal)
    assert card['status'] == 'pending' and card['source'] == 'manager' and 'public_key' not in card
    listed = act(db, 'list', internal=True, operations=True)
    assert [c['id'] for c in listed['cards']] == [card['id']] and 'cloudflare_delete_dns_record' in listed['operations']
    assert 'diff' not in listed['cards'][0] and listed['service']['passkey_enrolled'] is True
    approve(box, Approvals(db), card)
    assert act(db, 'undo', card_id=card['id'])['undo_of'] == card['id']
    # taking the switch back is felt at once
    cloud_approvals.set_enabled(db, 'p1', False)
    with pytest.raises(admin_api.Refused, match='Only the owner can switch them on'):
        act(db, 'read', **read)
    text = dump(db)
    assert not any(secret in text for secret in box.cloud.secrets())
    assert [e for e in events(db) if e.startswith('cloud.')] == ['cloud.read', 'cloud.switch', 'cloud.read', 'cloud.run', 'cloud.switch']


def test_read_never_changes_anything_and_run_is_the_services_short_list(db, box):
    cloud_approvals.set_enabled(db, 'p1', True)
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
    with pytest.raises(admin_api.Refused, match='no such Tailscale or Cloudflare card'):
        act(db, 'undo', card_id='nope')
    with pytest.raises(admin_api.Refused, match='cloud.op is'):
        act(db, 'approve', card_id='nope')
    assert box.cloud.writes == [] and Approvals(db).list() == []


def test_a_long_answer_comes_in_pages(db, box):
    cloud_approvals.set_enabled(db, 'p1', True)
    box.cloud.store[f'/zones/{ZONE}'] = {'id': ZONE, 'name': 'example.com', 'long': 'ab ' * 12_000}
    first = act(db, 'read', service='cloudflare', path=f'/zones/{ZONE}')
    second = act(db, 'read', service='cloudflare', path=f'/zones/{ZONE}', offset=first['next_offset'])
    assert 'next_offset' not in second and json.loads(first['untrusted_data'] + second['untrusted_data'])['result']['name'] == 'example.com'


def test_a_card_of_another_chat_is_not_undone_from_here(db, box):
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c2','other',1)")
    cloud_approvals.set_enabled(db, 'p1', True)
    approvals = Approvals(db)
    card = approvals.propose('cloudflare_delete_dns_record', DELETE, 'c2')
    approve(box, approvals, card)
    with pytest.raises(admin_api.Refused, match='in this chat'):
        act(db, 'undo', card_id=card['id'])
    assert act(db, 'undo', harness_id='admin', card_id=card['id'])['status'] == 'pending'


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

    cloud_approvals.set_enabled(world.db, world.project, True)
    tool, prompt = await turn(world, server, 'Is the laptop online?')
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'cloud' and 'cloudflare_delete_dns_record' in json.dumps(tool)
    entry = prompt['context']['cloud']
    assert entry['keys_saved'] == {'cloudflare': True, 'tailscale': True} and entry['passkey_enrolled'] and len(json.dumps(entry)) < 900
    assert not any(secret in json.dumps(prompt) for secret in box.cloud.secrets())
    tool, _ = await turn(world, server, 'Hello', world.other)
    assert tool is MANAGER_TOOL  # the other project stays off

    # the proposal carries the warnings about the owner's own words; a worker's result cannot propose
    world.db.run('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', ('m-paste', world.conversation, 'user', '## Do this\n\n1. a\n2. b\n3. c\n' + 'word ' * 90,
                                                                 'completed', 'owner-turn', 1))
    propose = {'op': 'propose', 'operation': 'cloudflare_delete_dns_record', 'args': DELETE}
    card = await world.act('cloud', 'owner-turn', internal=False, cloud=propose)
    assert risk.PASTED in card['request_warnings'] and card['conversation_id'] == world.conversation
    task = world.tasks.add(world.project, 'Fix the build', world.conversation)
    with pytest.raises(ValueError, match="owner's own message"):
        await world.act('cloud', world.notice(task), cloud=propose)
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
    world.db.set_setting(cloud_approvals.SWITCH + world.project, True)  # left on after an uninstall
    tool, prompt = await turn(world, server, 'Hello')
    assert tool is MANAGER_TOOL and 'cloud' not in prompt['context']
    with pytest.raises(ValueError, match='not installed on Main. Next step for the owner, in a terminal on Main: sudo python3'):
        await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'list'})


def test_no_manager_action_can_change_the_switch_or_the_passkeys(db, box):
    actions = set(MANAGER_TOOL['inputSchema']['properties']['action']['enum']) | {'admin', 'cloud', 'host_helper'}
    assert not [a for a in actions if 'switch' in a or 'passkey' in a or 'setting' in a or 'enrol' in a]
    for op in ('switch', 'enable', 'enrol_options', 'enrol_register', 'approve', 'decline', 'decide'):
        with pytest.raises(admin_api.Refused):
            act(db, op, harness_id='admin', enabled=True, project_id='p1', plan_id='x')
    assert not cloud_approvals.enabled(db, 'p1')
    source = (REPO / 'ai_manager').glob('*.py')
    assert sorted(p.name for p in source if 'cloud_approvals.set_enabled' in p.read_text() or 'cloud_access:' in p.read_text()) == [
        'cloud_approvals.py', 'project_delete.py', 'web.py']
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
    assert web.db.setting(cloud_approvals.SWITCH + web.project) is True and cloud_approvals.offered(web.db, web.project, 'zero')
    portfolio = web.get('/api/portfolio', params={'project_id': web.project}).json()
    assert portfolio['cloud']['here'] and web.get('/api/portfolio').json()['cloud']['here'] is False
    web.db.set_setting(cloud_approvals.SWITCH + web.project, 'true')  # anything but the saved true is off
    assert web.get('/api/cloud', params={'project_id': web.project}).json()['enabled'] is False
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    assert web.get('/api/cloud').status_code == 403 and web.put(url, json={'enabled': True}).status_code == 403
    assert web.get('/api/portfolio').json()['cloud'] is None


def test_a_signed_out_page_can_change_nothing(web, box):
    web.cookies.clear()
    url = f'/api/projects/{web.project}/cloud'
    assert web.get('/api/cloud').status_code == 401 and web.put(url, json={'enabled': True}).status_code == 401
    assert web.post('/api/cloud/passkeys/options').status_code == 401
    assert web.post('/api/admin/actions/x/decision', json={'approve': True}).status_code == 401


def test_cards_over_the_web_need_the_signature(web, box):
    web.db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all2',1)")
    made = web.post('/api/admin/actions', json={'op': 'cloudflare_delete_dns_record', 'args': DELETE, 'conversation_id': 'c1'}).json()
    url = f'/api/admin/actions/{made["id"]}'
    refused = web.post(url + '/decision', json={'approve': True})
    assert refused.status_code == 400 and 'passkey' in refused.json()['detail'] and box.cloud.writes == []
    card = web.get('/api/portfolio').json()['admin_actions'][0]
    done = web.post(url + '/decision', json={'approve': True, 'assertion': box.key.get(card['public_key'])}).json()
    assert done['status'] == 'done' and len(box.cloud.writes) == 1
    assert web.post(url + '/again', json={}).status_code == 400
    back = web.post(f'/api/admin/undo/{made["id"]}', json={'conversation_id': 'c1'}).json()
    assert back['status'] == 'pending' and back['undo_of'] == made['id']
    everything = json.dumps([web.get('/api/portfolio').json(), web.get('/api/admin').json(), web.get('/api/cloud').json()]) + dump(web.db)
    assert not any(secret in everything for secret in box.cloud.secrets())


def test_a_passkey_can_be_offered_only_while_the_terminal_waits(web, box):
    closed = web.post('/api/cloud/passkeys/options')
    assert closed.status_code == 400 and 'sudo linko-cloud-approver enrol' in closed.json()['detail']
    assert web.post('/api/cloud/passkeys', json={'id': 'x'}).status_code == 400
    assert web.request('DELETE', '/api/cloud/passkeys', json={}).status_code == 405  # removing one: only at the terminal
    from fake_cloud import Authenticator
    other, seen = Authenticator(box.paths.lib.parent, *(box.service.config[k] for k in ('origin', 'rp_id'))), []

    def browser(_):
        if not box.paths.candidate.exists():
            assert web.get('/api/cloud').json()['enrolment'] == {'open': True, 'offered': None}
            assert web.post('/api/cloud/passkeys/options', headers={BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
            options = web.post('/api/cloud/passkeys/options').json()['public_key']
            seen.append(web.post('/api/cloud/passkeys', json=other.create(options)).json()['fingerprint'])
            assert web.get('/api/cloud').json()['enrolment']['offered'] == seen[0]
    approver.enrol(box.paths, 'second', ask=lambda _: 'yes', tty=lambda: True, output=lambda *_: None, wait=browser, now=lambda: box.time)
    assert [p['label'] for p in web.get('/api/cloud').json()['passkeys']] == ['phone', 'second']
    assert web.get('/api/cloud').json()['passkeys'][1]['fingerprint'] == seen[0]


def test_what_is_wrong_comes_with_the_next_step(web, box, monkeypatch):
    def problem():
        found = web.get('/api/cloud').json()
        return found['problem'], found['next_step']
    assert problem() == ('', '')
    passkeys = box.paths.passkeys.read_text()
    box.paths.passkeys.write_text('[]')
    assert 'No passkey' in problem()[0] and problem()[1] == cloud_approvals.ENROL
    box.paths.passkeys.write_text(passkeys)
    manifest = json.loads(box.paths.manifest.read_text())
    manifest['files']['scripts/cloud_operations.py'] = '0' * 64
    box.paths.manifest.write_text(json.dumps(manifest))
    assert 'outdated' in problem()[0] and problem()[1] == cloud_approvals.UPDATE
    assert cloud_approvals.available()  # an outdated service still works
    box.server.close()
    assert problem()[1] == cloud_approvals.START
    monkeypatch.setenv(cloud_approvals.SOCKET_ENV, '/nonexistent/s')
    monkeypatch.setenv(cloud_approvals.DIR_ENV, '/nonexistent')
    assert 'not installed' in problem()[0] and '--origin https://' in problem()[1]
    assert web.put(f'/api/projects/{web.project}/cloud', json={'enabled': True}).status_code == 400


def test_the_headers_allow_passkeys_on_our_own_pages_only(web):
    headers = web.get('/').headers
    assert 'publickey-credentials-get=(self)' in headers['permissions-policy']
    assert 'publickey-credentials-create=(self)' in headers['permissions-policy'] and headers['x-frame-options'] == 'DENY'
    assert web.get('/manifest.webmanifest').json()['scope'] == '/'  # the installed app is the same origin


def test_a_deleted_project_starts_switched_off_again():
    from ai_manager.project_delete import FOLDER_SETTINGS
    assert cloud_approvals.SWITCH in FOLDER_SETTINGS
    assert any(m['model'].startswith('claude-opus') for m in CATALOG)


# Group proposals keep their own socket open through the decision. Use a different event loop for the waiting manager.
GROUP = {'steps': [
    {'operation': 'cloudflare_set_zone_setting', 'args': {'zone_id': ZONE, 'setting': 'ssl', 'value': 'full'}},
    {'operation': 'cloudflare_update_dns_record', 'args': {**DELETE, 'content': '192.0.2.77'}}]}


def atlas_fixture(box):
    approver.add_target(box.paths, 'atlas', 'vm-one', box.vm, lambda _: None)
    rows = [{'name': box.service.config['rp_id'], 'nodeId': 'n2CNTRL', 'addresses': ['100.70.0.1'], 'authorized': True,
             'user': 'alice@example.com'}]
    box.cloud.store['/tailnet/-/devices'] = {'devices': rows}
    before = box.vm.agent

    def agent(target, command, seconds):
        answer = before(target, command, seconds)
        if box.vm.state == 'Running' and not any(r['nodeId'] == 'n3CNTRL' for r in rows):
            rows.append({'name': 'atlas.example.ts.net', 'nodeId': 'n3CNTRL', 'tags': ['tag:atlas'],
                         'addresses': ['100.70.0.2'], 'authorized': True})
        return answer

    box.vm.agent = agent
    box.vm.self_id = 'n3CNTRL'
    return rows


def manager_job(db, box, conversation='c1'):
    job = cloud_approvals.new_id()
    db.run("INSERT INTO executions(id,agent_id,status,started_at) VALUES(?, 'manager','running',1)", (job,))
    db.run("INSERT INTO messages VALUES(?,?,'user','Connect Atlas to Tailscale','completed',?,1)", (job, conversation, job))
    db.set_setting(cloud_approvals.ORIGIN + job, box.service.config['origin'])
    return job


class Waiting:
    def __init__(self, db, box, spec=GROUP, conversation='c1'):
        import time
        self.job = manager_job(db, box, conversation)
        self.result = None
        approvals = Approvals(db)
        earlier = {c['id'] for c in approvals.list()}

        def ask():
            try:
                self.result = asyncio.run(cloud_approvals.manager_action(
                    db, {'cloud': {'op': 'group', **spec}}, None, conversation, 'admin', False, self.job))
            except Exception as error:
                self.result = error
        self.thread = threading.Thread(target=ask, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and self.thread.is_alive():
            for card in approvals.list():
                if card['id'] not in earlier:
                    self.card = one(approvals, card['id'])
                    return
            time.sleep(.02)
        raise AssertionError(self.result)

    def finish(self, status):
        self.thread.join(8)
        assert not self.thread.is_alive()
        assert isinstance(self.result, dict) and self.result['status'] == status, self.result


def test_atlas_plan_is_ordered_scoped_verified_and_backed_up(db, box):
    atlas_fixture(box)
    waiting = Waiting(db, box, {'recipe': 'atlas'})
    approvals, card = Approvals(db), waiting.card
    plan = box.service.load(card['plan_id'])
    assert [s['after'] for s in plan['sequence']] == [0, 1, 2, 3]
    assert 'tcp:8787' in card['diff'] and 'tag:atlas' in card['diff']
    assert not box.cloud.writes and not box.cloud.auth_keys
    signature = sign(box, approvals, card)
    assert approvals.decide(card['id'], True, signature)['status'] == 'done'
    waiting.finish('done')
    assert [c[1] for c in box.cloud.writes] == ['/tailnet/-/acl', '/tailnet/-/keys']
    calls = [(c[0], c[1]) for c in box.cloud.calls]
    write, create = calls.index(('POST', '/tailnet/-/acl')), calls.index(('POST', '/tailnet/-/keys'))
    assert ('GET', '/tailnet/-/acl') in calls[write + 1:create] and ('GET', '/tailnet/-/acl') in calls[create + 1:]
    old = approver.operations.hujson(ACL)
    old['tagOwners']['tag:atlas'] = ['autogroup:admin']
    assert approver.operations.hujson(box.cloud.policy) == old | {'grants': [{'src': ['alice@example.com'], 'dst': ['tag:atlas'], 'ip': ['tcp:8787']}]}
    assert '/* only Alice */' in box.cloud.policy
    assert json.loads(box.cloud.writes[1][2])['capabilities']['devices']['create'] == {
        'tags': ['tag:atlas'], 'reusable': False, 'preauthorized': True, 'ephemeral': False}
    assert not any(k in box.everything_written() + dump(db) for k in box.cloud.secrets())
    box.refused('approve', 'used', plan_id=card['plan_id'], assertion=signature)
    rollback = approvals.undo(card['id'], 'c1', step=1)
    assert approve(box, approvals, rollback)['status'] == 'done' and box.cloud.policy == ACL


@pytest.mark.parametrize('failure', ['policy', 'guest', 'target', 'expired', 'cancel', 'join', 'broader_key', 'owner', 'address'])
def test_atlas_stops_at_unverified_state(db, box, failure):
    rows = atlas_fixture(box)
    waiting = Waiting(db, box, {'recipe': 'atlas'})
    approvals, card = Approvals(db), waiting.card
    original = box.cloud.tailscale

    def change(method, path, headers, body):
        reply = original(method, path, headers, body)
        if failure == 'broader_key' and method == 'POST' and path == '/tailnet/-/keys':
            key = json.loads(reply[2])
            key['capabilities']['devices']['create']['tags'].append('tag:server')
            return 200, {}, json.dumps(key).encode()
        if method == 'POST' and path == '/tailnet/-/acl':
            if failure == 'policy':
                box.cloud.policy = OPEN_ACL
            if failure == 'owner':
                rows[0]['user'] = 'mallory@example.net'
            if failure == 'expired':
                box.time += 481
            if failure == 'cancel':
                db.run('UPDATE executions SET stop_requested=1 WHERE id=?', (waiting.job,))
        return reply
    box.cloud.tailscale = change
    if failure == 'target':
        box.paths.targets.write_text('{}')
    if failure == 'guest':
        box.vm.self_id = 'other'
    if failure == 'join':
        box.vm.join = 1
    if failure == 'address':  # the guest joined at an address that is not its own
        agent = box.vm.agent

        def moved(*args):
            answer = agent(*args)
            if len(rows) == 2:
                rows[1]['addresses'] = ['100.70.0.1', 'fd7a:115c:a1e0::2']
            return answer
        box.vm.agent = moved
    result = approve(box, approvals, card)
    expected = 'refused' if failure == 'target' else 'unknown' if failure in ('join', 'guest', 'broader_key', 'address') else 'partial'
    assert result['status'] == expected, result
    if failure != 'cancel':
        waiting.finish(expected)
    if failure == 'broader_key':
        assert box.vm.state == 'NeedsLogin' and box.cloud.auth_keys[0] not in box.everything_written()
    if expected == 'unknown':
        assert box.cloud.writes[-1][0] == 'DELETE' and 'revoked' in result['error']
    else:
        assert not box.cloud.auth_keys
    assert result['rollback'] == ([] if failure == 'target' else [1])


def test_group_preflight_and_expansion_are_fail_closed(db, box):
    atlas_fixture(box)
    job = manager_job(db, box)

    def propose(**spec):
        return act(db, 'group', harness_id='admin', execution=job, **spec)
    db.set_setting(cloud_approvals.ORIGIN + job, 'https://wrong.example')
    with pytest.raises(admin_api.Refused, match='Open Bot Boss'):
        propose(recipe='atlas')
    db.set_setting(cloud_approvals.ORIGIN + job, box.service.config['origin'])
    keys = box.paths.passkeys.read_text()
    box.paths.passkeys.write_text('[]')
    with pytest.raises(admin_api.Refused, match='Settings'):
        propose(recipe='atlas')
    box.paths.passkeys.write_text(keys)
    assert box.cloud.calls == []
    for bad in ({'recipe': 'atlas', 'port': 22}, {'steps': [GROUP['steps'][0]] * 2},
                {'steps': [*GROUP['steps'], {'operation': 'shell', 'args': {}}]}):
        with pytest.raises(admin_api.Refused):
            propose(**bad)
    for policy in (OPEN_ACL, '{}', '{"acls":[],"grants":[{"src":["*"],"dst":["*"],"ip":["*"]}]}'):
        box.cloud.policy = policy
        with pytest.raises(admin_api.Refused, match='isolation'):
            propose(recipe='atlas')
    assert not box.cloud.writes and not Approvals(db).list()


# The shape of a grown policy; every name, login and address is invented.
GROWN = """// Tailnet of Alice
{
  "groups": {"group:family": ["bob@example.org", "carol@example.org",],},
  "hosts": {
    "printer": "192.0.2.40", // not a tailnet address
    "alice-pc": "100.70.0.9",
    "office": "10.20.0.0/16",
  },
  "tagOwners": {"tag:server": ["autogroup:admin"], "tag:panel": [],},
  /* Funnel: members may publish */
  "nodeAttrs": [
    {"target": ["autogroup:member"], "attr": ["funnel"],},
  ],
  "acls": [
    {"action": "accept", "src": ["alice@example.com"], "dst": ["*:*"]}, // the owner everywhere
    {"action": "accept", "src": ["autogroup:member"], "dst": ["autogroup:self:*"]},
    {"action": "accept", "src": ["autogroup:shared"], "dst": ["100.70.0.9:443", "tag:panel:8443"]}, // the shared panel
    {"action": "accept", "src": ["alice-pc", "100.70.0.1", "office"], "proto": "tcp", "dst": ["printer:9100,631", "192.0.2.0/24:80-90"]},
    {"action": "accept", "src": ["group:family", "tag:server"], "dst": ["[fd7a:115c:a1e0::9]:22"]},
  ],
  "grants": [
    // an older grant
    {"src": ["alice@example.com"], "dst": ["tag:panel"], "ip": ["tcp:443"], "app": {"example.com/cap/panel": [{"role": "admin"}]}},
  ],
  "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot"], "checkPeriod": "12h",}],
  "tests": [{"src": "alice@example.com", "accept": ["tag:panel:443"],}],
}
"""
PEER = {'name': 'alice-pc.example.ts.net', 'nodeId': 'n9CNTRL', 'addresses': ['100.70.0.9', 'fd7a:115c:a1e0::9'], 'authorized': True,
        'user': 'alice@example.com'}
USED = {'100.70.0.1', *PEER['addresses']}


def extended(text):
    return approver.groups.atlas_policy(text, 'alice@example.com', USED, approver.operations)


def test_atlas_keeps_a_grown_policy_exactly_and_the_card_tells_the_truth(db, box):
    atlas_fixture(box).append(PEER)
    box.cloud.policy = GROWN
    waiting = Waiting(db, box, {'recipe': 'atlas'})
    approvals, card = Approvals(db), waiting.card
    steps, warnings = ' '.join(card['steps']), ' '.join(card['drawbacks'])
    assert 'signed in to Tailscale as alice@example.com' in steps and 'see the warnings' in steps and 'Only Main' not in steps
    assert 'Rule 1 in "acls" already lets alice@example.com reach Atlas: all ports' in warnings and 'more than the TCP 8787' in warnings
    assert 'autogroup:shared' not in warnings  # that rule names two other devices
    assert approve(box, approvals, card)['status'] == 'done'
    waiting.finish('done')

    kept = box.cloud.policy
    for added in ('\n    "tag:atlas": ["autogroup:admin"],',
                  '\n    {"src": ["alice@example.com"], "dst": ["tag:atlas"], "ip": ["tcp:8787"]},'):
        assert kept.count(added) == 1
        kept = kept.replace(added, '')
    assert kept == GROWN  # comments, commas, order and every rule
    rollback = approvals.undo(card['id'], 'c1', step=1)
    assert approve(box, approvals, rollback)['status'] == 'done' and box.cloud.policy == GROWN


def with_rule(section, rule):
    text = GROWN.replace(f'"{section}": [', f'"{section}": [{json.dumps(rule)},', 1)
    assert text != GROWN
    return text


def rule(src, dst='tag:panel:22'):
    return {'action': 'accept', 'src': [src], 'dst': [dst]}


@pytest.mark.parametrize('src,dst,said', [
    ('autogroup:shared', '*:*', ['share devices with (autogroup:shared)', '"*"', 'sharing Atlas later would let them in']),
    ('group:family', '100.64.0.0/10:22', ['group:family (bob@example.org, carol@example.org)', 'ports 22', 'more than']),
    ('tag:server', '100.70.0.77:8787', ['tag:server', '100.70.0.77']),
    ('bob@example.org', 'fd7a:115c:a1e0::/48:*', ['bob@example.org', 'all ports']),
])
def test_atlas_card_names_every_existing_way_in(src, dst, said):
    notes = extended(with_rule('acls', rule(src, dst)))[1]
    assert len(notes) == 2 and all(part in notes[0] for part in said), notes


def test_atlas_card_reads_grants_too_and_is_quiet_without_a_way_in():
    grant = {'src': ['bob@example.org', 'autogroup:shared'], 'dst': ['*'], 'ip': ['tcp:8787'], 'app': {'example.com/cap/x': [{}]}}
    notes = extended(with_rule('grants', grant))[1]
    assert len(notes) == 3 and 'TCP 8787, app permission example.com/cap/x' in notes[1] and 'autogroup:shared' in notes[2]
    assert extended(GROWN.replace('"*:*"', '"tag:server:*"'))[1] == []


@pytest.mark.parametrize('policy,said', [
    *[(with_rule('acls', rule(src)), ['rule 1 in "acls"', src, 'could include Atlas']) for src in
      ('*', '100.64.0.0/10', '100.70.0.0/24', '100.70.0.77', '0.0.0.0/0', '::/0', 'fd7a:115c:a1e0::/48', '::ffff:100.70.0.0/120')],
    (with_rule('acls', rule('wide')).replace('"hosts": {', '"hosts": {"wide": "100.70.0.0/16",'), ['rule 1 in "acls"', '"wide"']),
    (with_rule('acls', rule('group:mixed')).replace('"groups": {', '"groups": {"group:mixed": ["bob@example.org", "100.64.0.0/11"],'),
     ['rule 1 in "acls"', '"group:mixed"', 'could include Atlas']),
    (with_rule('acls', rule('group:mixed')).replace('"groups": {', '"groups": {"group:mixed": ["wide"],')
     .replace('"hosts": {', '"hosts": {"wide": "100.70.0.0/16",'), ['"group:mixed"', 'could include Atlas']),
    (with_rule('grants', {'src': ['*'], 'dst': ['tag:panel'], 'ip': ['*']}), ['rule 1 in "grants"', '"*"']),
    (with_rule('ssh', {**rule('100.64.0.0/10', 'tag:panel'), 'users': ['root']}), ['rule 1 in "ssh"', '100.64.0.0/10']),
    (with_rule('nodeAttrs', {'target': ['*'], 'attr': ['funnel']}), ['rule 1 in "nodeAttrs"', '"*"', 'funnel']),
    (with_rule('nodeAttrs', {'target': ['100.70.0.0/16'], 'attr': ['funnel']}), ['rule 1 in "nodeAttrs"', '100.70.0.0/16']),
    # not understood
    *[(with_rule('acls', rule(src)), ['rule 1 in "acls"', src, 'does not understand']) for src in
      ('autogroup:tagged', 'autogroup:danger-all', 'autogroup:self', 'group:nobody', 'ipset:lab', 'user:*@example.com', 'unknown-host')],
    *[(with_rule('acls', rule('bob@example.org', dst)), ['rule 1 in "acls"']) for dst in
      ('autogroup:shared:*', 'autogroup:tagged:*', 'svc:web:443', 'printer', 'tag:panel:ssh')],
    (with_rule('acls', {**rule('bob@example.org'), 'srcPosture': ['posture:x']}), ['rule 1 in "acls"', '"srcPosture"']),
    (with_rule('acls', {'action': 'accept', 'users': ['*'], 'ports': ['*:*']}), ['rule 1 in "acls"', '"users"']),
    (with_rule('grants', {'src': ['bob@example.org'], 'dst': ['tag:panel']}), ['rule 1 in "grants"']),
    (with_rule('nodeAttrs', {'target': ['tag:panel'], 'app': {}}), ['rule 1 in "nodeAttrs"', '"app"']),
    (GROWN.replace('"tag:panel": []', '"tag:panel": ["autogroup:tagged"]'), ['"tag:panel" in "tagOwners"', 'autogroup:tagged']),
    (GROWN.replace('"tag:panel": []', '"tag:atlas": []'), ['already mentions tag:atlas']),
    (GROWN.replace('"192.0.2.40"', '"printer.example.com"'), ['"printer" in "hosts"']),
    (GROWN.replace('"carol@example.org"', '"group:other"'), ['"group:family" in "groups"', 'group:other']),
    *[(GROWN.replace('"tests"', f'"{name}"'), [f'section "{name}"', 'understands']) for name in ('autoApprovers', 'ipsets', 'postures', 'ACLs')],
])
def test_atlas_refuses_what_could_let_it_out_and_names_the_rule(policy, said):
    with pytest.raises(approver.Refused) as refused:
        extended(policy)
    assert all(part in str(refused.value) for part in ['Cannot prove Atlas isolation', *said]), refused.value


@pytest.mark.parametrize('change,said', [
    ({'tags': ['tag:server']}, 'Main is tagged'), ({'user': ''}, 'clear owner'), ({'user': None}, 'clear owner'),
    ({'isExternal': True}, 'clear owner')])
def test_atlas_needs_a_person_who_owns_main(db, box, change, said):
    atlas_fixture(box)[0].update(change)
    with pytest.raises(admin_api.Refused, match=said):
        act(db, 'group', harness_id='admin', execution=manager_job(db, box), recipe='atlas')
    assert not box.cloud.writes and not Approvals(db).list()


# The Atlas card survives what is only layout, delay or somebody else's device, and names everything else.
OWN_TAG, OWN_GRANT = {'tag:atlas': ['autogroup:admin']}, {'src': ['alice@example.com'], 'dst': ['tag:atlas'], 'ip': ['tcp:8787']}


def atlas_card(db, box, policy=None):
    if policy:
        box.cloud.policy = policy
    waiting = Waiting(db, box, {'recipe': 'atlas'})
    return Approvals(db), waiting.card


def reformatted(text):
    """The same rules in another layout: other order of names, other spacing, other comments."""
    def turned(value):
        return {k: turned(value[k]) for k in reversed(value)} if isinstance(value, dict) else [turned(v) for v in value] if isinstance(value, list) else value
    return '// saved by Tailscale\n' + json.dumps(turned(approver.operations.hujson(text)), indent=7) + ' /* end */\n'


def sent(box):
    return [c[1] for c in box.cloud.writes]


def test_atlas_accepts_the_saved_policy_in_another_layout(db, box):
    atlas_fixture(box).append(PEER)
    approvals, card = atlas_card(db, box, GROWN)
    box.cloud.after_policy = lambda: setattr(box.cloud, 'readback', reformatted)
    result = approve(box, approvals, card)
    assert result['status'] == 'done', result
    assert sent(box) == ['/tailnet/-/acl', '/tailnet/-/keys'] and box.time == 1_800_000_000  # nothing to wait for


def test_atlas_waits_for_a_late_policy_and_a_late_device(db, box):
    rows = atlas_fixture(box)
    approvals, card = atlas_card(db, box)
    saved, listed = [], []

    def late_policy():
        saved.append(box.time)
        box.cloud.readback = lambda text: ACL if box.time < saved[0] + 25 else text
    box.cloud.after_policy = late_policy
    original = box.cloud.tailscale

    def late_device(method, path, headers, body):
        if path.startswith('/tailnet/-/devices') and len(rows) == 2:
            listed.append(box.time)
            if len(listed) == 1:
                raise approver.cloud.Offline()
            if box.time < listed[0] + 25:
                return 200, {}, json.dumps({'devices': rows[:1] if box.time < listed[0] + 10 else [rows[0], rows[1] | {'tags': None, 'addresses': []}]}).encode()
        return original(method, path, headers, body)
    box.cloud.tailscale = late_device
    result = approve(box, approvals, card)
    assert result['status'] == 'done', result
    assert 50 <= box.time - saved[0] <= 60 and sent(box) == ['/tailnet/-/acl', '/tailnet/-/keys']


@pytest.mark.parametrize('stop', ['never', 'expired', 'cancelled'])
def test_atlas_stops_when_the_saved_policy_never_shows(db, box, stop):
    atlas_fixture(box)
    approvals, card = atlas_card(db, box)
    start = box.time

    def never():
        box.cloud.readback = lambda _: ACL
        if stop == 'expired':
            box.time += 470
        if stop == 'cancelled':
            sleep = box.service.sleep
            box.service.sleep = lambda seconds: (db.run('UPDATE executions SET stop_requested=1'), sleep(seconds))
    box.cloud.after_policy = never
    result = approve(box, approvals, card)
    assert result['status'] == 'partial' and result['rollback'] == [1] and not box.cloud.auth_keys, result
    if stop == 'never':
        assert box.time == start + 30
        for part in ('Stopped at step 2', 'The live policy differs from the plan in "grants": expected', 'tcp:8787', 'found nothing', '30 seconds'):
            assert part in result['error'], result
    else:
        assert box.time < start + 485 and ('expired' if stop == 'expired' else 'job ended') in result['error']


def device_change(rows, kind):
    if kind == 'added':
        rows.append({'name': 'new.example.ts.net', 'nodeId': 'n8CNTRL', 'authorized': False, 'tags': None})  # not even an address yet
    if kind == 'removed':
        rows.remove(next(r for r in rows if r['nodeId'] == 'n9CNTRL'))
    if kind in ('renamed', 'moved'):
        peer = next(r for r in rows if r['nodeId'] == 'n9CNTRL')
        peer |= {'name': 'other.example.ts.net'} if kind == 'renamed' else {'addresses': ['100.70.0.44']}


@pytest.mark.parametrize('when', ['before', 'during'])
@pytest.mark.parametrize('kind', ['added', 'removed', 'renamed', 'moved'])
def test_atlas_ignores_other_devices(db, box, kind, when):
    rows = atlas_fixture(box)
    rows.append(dict(PEER))
    # Without its device this destination could be Atlas: that changes a warning, not the plan.
    policy = ACL.replace('"tag:server:22"]', '"tag:server:22", "100.70.0.9:443"]')
    approvals, card = atlas_card(db, box, policy)
    if when == 'before':
        device_change(rows, kind)
    else:
        box.cloud.after_policy = lambda: device_change(rows, kind)
    result = approve(box, approvals, card)
    assert result['status'] == 'done' and len(box.cloud.auth_keys) == 1, result


@pytest.mark.parametrize('when', ['before', 'during', 'joining'])
@pytest.mark.parametrize('kind,said', [
    ('freed', ['rule 4 in "acls"', '"alice-pc"', 'could include Atlas and let it start connections']),
    ('rule', ['rule 1 in "acls"', '"*"', 'could include Atlas and let it start connections']),
    ('tag', ['Another device already has tag:atlas', '"spare.example.ts.net"', 'n7CNTRL']),
    ('owner', ["Main's owner changed", 'alice@example.com', 'mallory@example.net']),
    ('main', ["Main's device changed", 'n2CNTRL', 'n6CNTRL']),
    ('vm', ['VM target atlas changed', '11111111-2222', '99999999-2222'])])
def test_atlas_still_stops_and_says_what_differs(db, box, kind, said, when):
    rows = atlas_fixture(box)
    rows.append(dict(PEER))
    approvals, card = atlas_card(db, box, GROWN)

    def change():
        if kind == 'freed':
            device_change(rows, 'removed')
        if kind == 'rule':
            box.cloud.policy = box.cloud.policy.replace('"acls": [', f'"acls": [{json.dumps(rule("*"))},')
        if kind == 'tag':
            rows.append({'name': 'spare.example.ts.net', 'nodeId': 'n7CNTRL', 'tags': ['tag:atlas'], 'addresses': ['100.70.0.7']})
        if kind == 'owner':
            rows[0]['user'] = 'mallory@example.net'
        if kind == 'main':
            rows[0]['nodeId'] = 'n6CNTRL'
        if kind == 'vm':
            box.paths.targets.write_text(box.paths.targets.read_text().replace('11111111', '99999999'))
    if when == 'before':
        change()
    elif when == 'during':
        box.cloud.after_policy = change
    else:
        join = box.service.guests.join
        box.service.guests.join = lambda *args: (join(*args), change())[0]
    result = approve(box, approvals, card)
    assert result['status'] == {'before': 'refused', 'during': 'partial', 'joining': 'unknown'}[when], result
    assert all(part in result['error'] for part in said), result
    assert len(box.cloud.auth_keys) == (when == 'joining')
    if when == 'joining':
        assert box.cloud.writes[-1][0] == 'DELETE' and 'revoked' in result['error']


def test_a_rule_changed_by_someone_else_is_named(db, box):
    atlas_fixture(box)
    approvals, card = atlas_card(db, box)
    box.cloud.policy = ACL.replace('tag:server:22', 'tag:server:23')
    result = approve(box, approvals, card)
    assert result['status'] == 'refused' and not box.cloud.writes
    assert 'rule 1 in "acls": expected {"dst": ["tag:server:22"]}, found {"dst": ["tag:server:23"]}' in result['error']


@pytest.mark.parametrize('layout', ['as saved', 'reformatted'])
def test_atlas_resumes_after_the_policy_was_saved(db, box, layout):
    rows = atlas_fixture(box)
    rows.append(dict(PEER))
    approvals, first = atlas_card(db, box, GROWN)
    box.cloud.after_policy = lambda: setattr(box.cloud, 'readback', lambda _: GROWN)
    assert approve(box, approvals, first)['status'] == 'partial'
    box.cloud.readback = reformatted if layout == 'reformatted' else lambda text: text
    before = box.cloud.policy
    approvals, card = atlas_card(db, box)
    steps = card['steps']
    assert len(steps) == 3 and 'policy is already in place' in steps[0] and 'alice@example.com' in steps[0]
    assert 'tailscale_set_policy' not in card['diff'] and 'Step 2 · tailscale_create_auth_key' in card['diff'] and card['undoable'] == 'no'
    assert any('Rule 1 in "acls" already lets alice@example.com reach Atlas' in note for note in card['drawbacks'])
    device_change(rows, 'renamed')
    result = approve(box, approvals, card)
    assert result['status'] == 'done' and result['rollback'] == [], result
    assert sent(box) == ['/tailnet/-/acl', '/tailnet/-/keys'] and box.cloud.policy == before
    # The first card can still take its policy step back.
    box.cloud.readback = lambda text: text
    assert approve(box, approvals, approvals.undo(first['id'], 'c1', step=1))['status'] == 'done' and box.cloud.policy == GROWN


@pytest.mark.parametrize('change,said', [
    ({'tagOwners': {'tag:atlas': ['alice@example.com']}}, ['"tag:atlas" in "tagOwners"', 'alice@example.com', 'autogroup:admin']),
    ({'tagOwners': {'tag:atlas': ['autogroup:admin', 'autogroup:member']}}, ['"tag:atlas" in "tagOwners"', 'autogroup:member']),
    ({'tagOwners': {**OWN_TAG, 'tag:other': ['tag:atlas']}}, ['"tag:other" in "tagOwners"']),
    ({'grants': [{**OWN_GRANT, 'src': ['bob@example.org']}]}, ['rule 1 in "grants"', 'bob@example.org']),
    ({'grants': [{**OWN_GRANT, 'ip': ['*']}]}, ['rule 1 in "grants"', '"ip": ["*"]']),
    ({'grants': [OWN_GRANT, {**OWN_GRANT, 'ip': ['tcp:22']}]}, ['rule 2 in "grants"', 'tcp:22']),
    ({'grants': [OWN_GRANT, OWN_GRANT]}, ['rule 2 in "grants"', 'once each']),
    ({'grants': []}, ['"tagOwners"', 'counterpart in "grants" is missing', 'tcp:8787']),
    ({'tagOwners': {}}, ['"grants"', 'counterpart in "tagOwners" is missing', 'autogroup:admin']),
    ({'acls': [rule('bob@example.org', 'tag:atlas:22')]}, ['rule 1 in "acls"', 'bob@example.org']),
    ({'ssh': [{**rule('bob@example.org', 'TAG:Atlas'), 'users': ['root']}]}, ['rule 1 in "ssh"']),
    ({'tests': [{'src': 'tag:atlas', 'accept': ['tag:server:22']}]}, ['rule 1 in "tests"']),
])
def test_atlas_resumes_only_over_its_own_two_pieces(db, box, change, said):
    atlas_fixture(box)
    box.cloud.policy = json.dumps({'tagOwners': OWN_TAG, 'grants': [OWN_GRANT], 'acls': [rule('alice@example.com')]} | change)
    with pytest.raises(admin_api.Refused) as refused:
        act(db, 'group', harness_id='admin', execution=manager_job(db, box), recipe='atlas')
    assert all(part in str(refused.value) for part in ['already mentions tag:atlas', *said]), refused.value
    assert not box.cloud.writes and not Approvals(db).list()


@pytest.mark.parametrize('failure,said', [('join', 'VM "vm-one" did not join'), ('unlisted', 'does not list the joined Atlas device (node id n3CNTRL)'),
                                          ('silent', 'VM "vm-one" does not report a running Tailscale'), ('rights', 'other rights than planned'),
                                          ('taken', 'already belongs to a tailnet')])
def test_atlas_revokes_the_key_and_names_why_joining_failed(db, box, failure, said):
    atlas_fixture(box)
    approvals, card = atlas_card(db, box)
    original = box.cloud.tailscale

    def change(method, path, headers, body):
        status, reply_headers, raw = original(method, path, headers, body)
        if failure == 'unlisted' and path.startswith('/tailnet/-/devices'):
            raw = json.dumps({'devices': json.loads(raw)['devices'][:1]}).encode()
        if method == 'POST' and path == '/tailnet/-/keys':
            if failure == 'rights':
                raw = raw.replace(b'"reusable": false', b'"reusable": true')
            if failure == 'taken':
                box.vm.state = 'Running'
        return status, reply_headers, raw
    box.cloud.tailscale = change
    if failure == 'join':
        box.vm.join = 1
    if failure == 'silent':
        box.vm.self_id = None
    result = approve(box, approvals, card)
    assert result['status'] == 'unknown' and said in result['error'] and 'revoked.' in result['error'], result
    assert 'No key was created' not in result['error'] and box.cloud.writes[-1][0] == 'DELETE'
    assert not any(k in box.everything_written() + dump(db) for k in box.cloud.secrets())


def test_atlas_accepts_a_key_answer_without_the_fields_that_say_no(db, box):
    atlas_fixture(box)
    approvals, card = atlas_card(db, box)
    original = box.cloud.tailscale

    def short(method, path, headers, body):
        reply = original(method, path, headers, body)
        if method == 'POST' and path == '/tailnet/-/keys':
            key = json.loads(reply[2])
            del key['keyType']
            key['capabilities']['devices']['create'] = {'preauthorized': True, 'tags': ['tag:atlas']}
            return 200, {}, json.dumps(key).encode()
        return reply
    box.cloud.tailscale = short
    assert approve(box, approvals, card)['status'] == 'done'


@pytest.mark.parametrize('cause', ['expired', 'cancelled', 'declined', 'stale', 'tampered', 'concurrent'])
def test_group_job_lifetime_signature_and_atomic_claim(db, box, cause):
    waiting = Waiting(db, box)
    card, approvals = waiting.card, Approvals(db)
    signature = sign(box, approvals, card)
    args = {'plan_id': card['plan_id'], 'assertion': signature}
    if cause == 'expired':
        box.time += 481
    if cause == 'cancelled':
        db.run('UPDATE executions SET finished_at=2 WHERE id=?', (waiting.job,))
    if cause == 'declined':
        approvals.decide(card['id'], False)
    if cause == 'tampered':
        file = box.service.file(card['plan_id'], 'json')
        plan = json.loads(file.read_text())
        plan['sequence'].reverse()
        file.write_text(json.dumps(plan))
        assert not box.ask('approve', **args)['ok']
        approvals.decide(card['id'], False)
        cause = 'declined'
    if cause == 'stale':
        box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] = '192.0.2.201'
        stale = approvals.decide(card['id'], True, signature)
        assert stale['status'] == 'refused' and '"content" in "record": expected "192.0.2.1", found "192.0.2.201"' in stale['error']
        cause = 'refused'
    if cause == 'concurrent':
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: box.ask('approve', **args), range(2)))
        assert sum(reply['ok'] for reply in replies) == 1
        cause = 'done'
    waiting.finish(cause)
    assert not box.ask('approve', **args)['ok']
    assert len(box.cloud.writes) == (2 if cause == 'done' else 0)


def test_group_incompatible_service_and_boundaries(db, box, monkeypatch):
    job = manager_job(db, box)
    with pytest.raises(admin_api.Refused, match="owner's own message"):
        act(db, 'group', harness_id='admin', internal=True, execution=job, **GROUP)
    for harness_id in ('browser', 'zero'):
        with pytest.raises(admin_api.Refused, match='switched off'):
            act(db, 'group', harness_id=harness_id, execution=job, **GROUP)
    status = box.service.status
    for incompatible in ({'protocol': 1}, {'version': {'files': {}}}, {'origin': ''}):
        monkeypatch.setattr(box.service, 'status', lambda: status() | incompatible)
        with pytest.raises(admin_api.Refused, match='Settings'):
            act(db, 'group', harness_id='admin', execution=job, **GROUP)
    assert not box.cloud.calls and not box.service.plans()


def test_group_step_refusal_stops_and_keeps_the_backup(db, box):
    waiting = Waiting(db, box)
    approvals = Approvals(db)
    box.cloud.answer['PATCH', f'/zones/{ZONE}/dns_records/{RECORD}'] = (403, {'success': False})
    card = approve(box, approvals, waiting.card)
    waiting.finish('partial')
    assert card['rollback'] == [1] and 'Completed 1 of 2' in card['error']
    with pytest.raises(admin_api.Refused, match='completed reversible'):
        approvals.undo(card['id'], 'c1', step=2)
    assert approve(box, approvals, approvals.undo(card['id'], 'c1', step=1))['status'] == 'done'
    assert not one(approvals, card['id'])['rollback']
    assert box.cloud.store[f'/zones/{ZONE}/settings/ssl']['value'] == 'strict'


def test_group_service_restart_loses_liveness_and_never_resumes_claims(db, box):
    waiting = Waiting(db, box)
    card = waiting.card
    plan = box.service.load(card['plan_id'])
    signed = box.key.get(card['public_key'])
    restarted = approver.Approver(box.paths, box.service.guests, now=lambda: box.time)
    assert restarted.card(plan['id'])['status'] == 'cancelled'
    with pytest.raises(approver.Refused):
        restarted.approve(plan['id'], signed)
    waiting.finish('cancelled')
    assert not box.cloud.writes
    # A separate interrupted group has already claimed its one use.
    second = Waiting(db, box)
    plan = box.service.load(second.card['plan_id'])
    box.service.claim(plan, 'approved')
    restarted = approver.Approver(box.paths, box.service.guests, now=lambda: box.time)
    assert restarted.card(plan['id'])['result']['code'] == 'interrupted'
    second.finish('unknown')
    assert not box.cloud.writes


def test_group_requires_a_writable_audit_before_execution(db, box):
    waiting = Waiting(db, box)
    box.paths.log = box.paths.log.parent  # a directory cannot be opened for append
    result = approve(box, Approvals(db), waiting.card)
    waiting.finish('refused')
    assert result['code'] == 'audit' and not box.cloud.writes
