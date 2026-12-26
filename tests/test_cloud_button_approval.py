"""Approving a Tailscale or Cloudflare card with the button alone, and the setting "Require passkey" that forbids it.

The root service and its fakes are those of tests/test_cloud_approver.py and tests/test_cloud_approvals.py, which run with the
setting on. Here it is off, as after a fresh install, unless a test switches it on.
"""
import asyncio
import json
import os
import pwd
import re
import threading
import time
from pathlib import Path

import pytest
from fake_cloud import Authenticator
from test_autonomy import CTX, FakeLocks
from test_cloud_approvals import (  # noqa: F401 -- fixtures
    ACL,
    DELETE,
    GROUP,
    OPEN_ACL,
    RECORD,
    ZONE,
    Threads,
    Waiting,
    World,
    act,
    box,
    db,
    dump,
    events,
    nothing_installed,
    one,
    turn,
    web,
    with_opus,
)
from test_cloud_approver import ORIGIN, RP, SSL, Box, approver, cloud_install  # noqa: F401
from test_core import run_next, world  # noqa: F401

from ai_manager import admin_api, autonomy, cloud_approvals, deploy_health, isolation, orchestration, sensitive
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.cloud_approvals import Approvals
from scripts import host_helper

ROOT = Path(__file__).resolve().parents[1]
QUIET = {'output': lambda *_: None}


@pytest.fixture
def plain(tmp_path, monkeypatch, cloud_install):  # noqa: F811
    """The service alone, as installed: no passkey, none required."""
    return Box(tmp_path, monkeypatch, cloud_install, enrolled=False, required=False)


@pytest.fixture
def off(box):  # noqa: F811
    """The service behind its socket with nothing enrolled and nothing required."""
    box.paths.passkeys.unlink()
    box.require(False)
    return box


def press(box, card):  # noqa: F811
    reply = box.ask('approve', plan_id=card['id'], digest=card['digest'])
    return reply['result'] if reply['ok'] else reply


def click(approvals, card):
    """What the page sends: the digest of the card it shows."""
    return approvals.decide(card['id'], True, digest=one(approvals, card['id'])['digest'])


def log(box, *names):  # noqa: F811
    lines = [json.loads(line) for line in box.paths.log.read_text().splitlines()]
    return [e for e in lines if e['event'] in names]


def switch_off(box, options=None, **changes):  # noqa: F811
    options = options or box.ask('requirement_options')['result']
    return box.ask('requirement', required=False, id=options['id'], assertion=box.key.get(options['public_key'], **changes))


# ---- the service: the button -------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_button_approves_exactly_the_shown_plan_once(plain):
    card = plain.propose('cloudflare_set_zone_setting', **SSL)
    assert 'public_key' not in card and card['approved_by'] == {}
    other = plain.propose('cloudflare_set_zone_setting', **{**SSL, 'value': 'off'})
    for code, given in (('not_shown', {}), ('not_shown', {'digest': None}), ('not_shown', {'digest': True}), ('not_shown', {'digest': card['digest'][:-1]}),
                        ('not_shown', {'digest': other['digest']}), ('no_passkey', {'digest': card['digest'], 'assertion': None}),
                        ('invalid', {'digest': card['digest'], 'approve': True})):
        plain.refused('approve', code, plan_id=card['id'], **given)
    assert plain.cloud.writes == [] and plain.ask('card', plan_id=card['id'])['result']['status'] == 'pending'
    done = press(plain, card)
    assert done['status'] == 'done' and done['approved_by'] == {'method': 'button'} and len(plain.cloud.writes) == 1
    assert 'digest' not in done and press(plain, card)['code'] == 'used'
    back = plain.undo(card)
    assert press(plain, back)['status'] == 'done' and plain.cloud.store[f'/zones/{ZONE}/settings/ssl']['value'] == 'strict'
    assert [(e['plan'], e['method']) for e in log(plain, 'approved')] == [(card['id'], 'button'), (back['id'], 'button')]


def test_an_expired_altered_or_outdated_plan_is_refused(plain):
    card, late = plain.propose('cloudflare_set_zone_setting', **SSL), plain.propose('cloudflare_set_zone_setting', **SSL)
    file = plain.paths.plans / f'{card["id"]}.json'
    file.write_text(file.read_text().replace('full', 'off'))
    assert press(plain, card)['code'] == 'not_shown'
    plain.time += 600
    assert press(plain, late)['code'] == 'expired'
    fresh = plain.propose('cloudflare_set_zone_setting', **SSL)
    plain.cloud.store[f'/zones/{ZONE}/settings/ssl']['value'] = 'flexible'
    assert press(plain, fresh)['result']['code'] == 'changed' and plain.cloud.writes == []


def test_two_presses_at_once_send_one_request(plain):
    card, answers = plain.propose('cloudflare_set_zone_setting', **SSL), []
    threads = [threading.Thread(target=lambda: answers.append(press(plain, card))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sum(a.get('status') == 'done' for a in answers) == 1 and len(plain.cloud.writes) == 1


# ---- the service: the setting ------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_while_on_only_a_signature_approves(plain):
    plain.refused('requirement', 'no_passkey', required=True)
    assert plain.ask('status')['result']['passkey_setting'] == 'off'
    waiting = plain.propose('cloudflare_set_zone_setting', **SSL)
    plain.enrol(plain.key)
    assert plain.ask('status')['result']['passkey_setting'] == 'off'  # enrolling alone requires nothing
    for wrong in (1, 'true', None):
        plain.refused('requirement', 'invalid', required=wrong)
    assert plain.ask('requirement', required=True)['result'] == {'required': True}
    plain.start()  # saved: a restart changes nothing
    assert press(plain, waiting)['code'] == 'passkey_needed'
    card = plain.ask('card', plan_id=waiting['id'])['result']  # the same card asks for the passkey now
    plain.refused('approve', 'not_shown', plan_id=card['id'], digest='0' * 64, assertion=plain.key.get(card['public_key']))
    done = plain.approve(card)
    fingerprint = plain.ask('status')['result']['passkeys'][0]['fingerprint']
    assert done['status'] == 'done' and done['approved_by'] == {'method': 'passkey', 'passkey': fingerprint}
    assert [(e['method'], e['passkey']) for e in log(plain, 'approved')] == [('passkey', fingerprint)]
    assert [(e['on'], e['method']) for e in log(plain, 'require_passkey')] == [(True, 'button')]


def test_switching_off_needs_a_fresh_signature_over_exactly_that(box, tmp_path):  # noqa: F811
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    plan_signature = box.key.get(card['public_key'])
    options = box.ask('requirement_options')['result']
    signature = box.key.get(options['public_key'])
    assert options['public_key']['challenge'] != card['public_key']['challenge'] and options['public_key']['userVerification'] == 'required'
    box.refused('approve', 'wrong_challenge', plan_id=card['id'], assertion=signature)  # nor does it approve a plan
    box.refused('requirement', 'wrong_challenge', required=False, id=options['id'], assertion=plan_signature)
    box.refused('requirement', 'expired', required=False, id=options['id'], assertion=signature)  # one attempt per challenge
    box.refused('requirement', 'passkey_needed', required=False)
    stranger = Authenticator(tmp_path, ORIGIN, RP)
    options = box.ask('requirement_options')['result']
    box.refused('requirement', 'unknown_passkey', required=False, id=options['id'], assertion=stranger.get(options['public_key']))
    assert switch_off(box, flags=0x01)['code'] == 'not_verified'
    first, second = (box.ask('requirement_options')['result'] for _ in range(2))
    assert switch_off(box, first)['code'] == 'expired'  # replaced by the second, which is spent with it
    assert switch_off(box, second)['code'] == 'expired'
    options = box.ask('requirement_options')['result']
    box.time += approver.SETTING_SECONDS
    assert switch_off(box, options)['code'] == 'expired'
    options = box.ask('requirement_options')['result']
    box.start()
    assert switch_off(box, options)['code'] == 'expired'
    assert box.ask('status')['result']['passkey_setting'] == 'on' and log(box, 'require_passkey') == []

    options = box.ask('requirement_options')['result']
    signature = box.key.get(options['public_key'])
    assert box.ask('requirement', required=False, id=options['id'], assertion=signature)['result'] == {'required': False}
    assert press(box, card)['status'] == 'done'
    assert box.ask('requirement', required=True)['ok']
    box.refused('requirement', 'expired', required=False, id=options['id'], assertion=signature)  # replayed
    entries = log(box, 'require_passkey')
    assert [(e['on'], e['method']) for e in entries] == [(False, 'passkey'), (True, 'button')] and entries[0]['passkey']


def test_an_approval_that_waited_sees_the_newer_setting(box):  # noqa: F811
    box.require(False)
    card, answers = box.propose('cloudflare_set_zone_setting', **SSL), []
    with box.service.applying:  # another change is still running
        waiting = threading.Thread(target=lambda: answers.append(press(box, card)))
        waiting.start()
        time.sleep(0.1)
        assert box.ask('requirement', required=True)['ok']  # does not have to wait for it
    waiting.join(10)
    assert answers[0]['code'] == 'passkey_needed' and box.cloud.writes == []


@pytest.mark.parametrize('damage', ['', 'null', '[]', '{}', 'false', '{"require_passkey": "false"}', '{"require_passkey": 0}', '{"require_passkey": false', 'folder', 'link'])
def test_a_damaged_setting_refuses_everything_until_root_resets_it(plain, damage):
    card, file = plain.propose('cloudflare_set_zone_setting', **SSL), plain.paths.requirement
    file.unlink()
    if damage == 'folder':
        file.mkdir()
    elif damage == 'link':
        file.symlink_to(plain.paths.state / 'missing')
    else:
        file.write_text(damage)
    assert 'passkey-off' in press(plain, card)['error'] and press(plain, card)['code'] == 'setting_damaged'
    plain.refused('propose', 'setting_damaged', operation='cloudflare_set_zone_setting', args=SSL)
    plain.refused('undo', 'setting_damaged', plan_id=card['id'])
    for required in (True, False):
        plain.refused('requirement', 'setting_damaged', required=required)
    plain.refused('requirement_options', 'setting_damaged')
    shown, status = plain.ask('card', plan_id=card['id'])['result'], plain.ask('status')['result']
    assert shown['status'] == 'pending' and 'public_key' not in shown
    assert status['passkey_setting'] == 'damaged' and status['next_step'].endswith('passkey-off')
    assert plain.cloud.writes == []
    if damage in ('folder', 'link'):
        return
    out = []
    approver.install(plain.paths, output=out.append)  # an update does not repair it silently
    assert file.read_text() == damage and 'DAMAGED' in '\n'.join(out)
    approver.reset_requirement(plain.paths, output=out.append)
    assert press(plain, card)['status'] == 'done' and log(plain, 'require_passkey')[-1]['method'] == 'root terminal'


def test_a_missing_value_is_off_and_losing_the_last_passkey_is_not(box):  # noqa: F811
    out = []
    approver.remove_passkey(box.paths, box.ask('status')['result']['passkeys'][0]['fingerprint'], out.append)
    assert 'does not change that setting' in out[-1]
    status = box.ask('status')['result']
    assert status['passkey_setting'] == 'on' and status['passkeys'] == [] and status['next_step'].endswith('enrol')
    box.refused('propose', 'no_passkey', operation='cloudflare_set_zone_setting', args=SSL)
    box.refused('requirement_options', 'no_passkey')
    assert approver.main(['--root', str(box.paths.lib.parents[3]), 'passkey-off']) == 0
    assert box.ask('status')['result']['passkey_setting'] == 'off'
    box.paths.requirement.unlink()
    assert box.ask('status')['result']['passkey_setting'] == 'off'


def test_a_setting_that_cannot_be_logged_is_not_changed(box):  # noqa: F811
    options = box.ask('requirement_options')['result']
    box.paths.log = box.paths.log.parent  # a directory cannot be opened for append
    assert switch_off(box, options)['code'] == 'audit' and box.ask('status')['result']['passkey_setting'] == 'on'
    with pytest.raises(SystemExit, match='Nothing was changed'):
        approver.reset_requirement(box.paths, **QUIET)
    assert approver.passkey_required(box.paths) is True


# ---- installing and updating --------------------------------------------------------------------------------------------
def test_install_keeps_the_setting_and_never_downgrades_enrolled_passkeys(tmp_path):
    paths, out = approver.Paths(tmp_path / 'root'), []
    me = pwd.getpwuid(os.getuid()).pw_name

    def update():
        out.clear()
        approver.install(paths, ORIGIN, user=me, output=out.append)
        return approver.passkey_required(paths)
    assert update() is False and 'pressing Approve in the signed-in chat is enough' in '\n'.join(out)
    assert paths.requirement.stat().st_mode & 0o777 == 0o600 and paths.requirement.parent.stat().st_mode & 0o777 == 0o700
    paths.passkeys.write_text('[{"id": "x"}]')
    assert update() is False  # saved as off: enrolling a passkey later does not switch it on
    approver.save_requirement(paths, True)
    assert update() is True
    approver.uninstall(paths, **QUIET)
    assert update() is True
    # an installation from before the setting: its passkeys stay required, also when the list cannot be read
    for passkeys, required in (('[{"id": "x"}]', True), ('[{"id"', True), ('[]', False)):
        paths.requirement.unlink()
        paths.passkeys.write_text(passkeys)
        (paths.lib / 'cloud_approver.py').write_text('# an earlier version\n')
        assert update() is required, passkeys
    # decided before any new code is in place
    paths.requirement.unlink()
    paths.passkeys.write_text('[{"id": "x"}]')
    (paths.lib / 'cloud_groups.py').unlink()
    (paths.lib / 'cloud_groups.py').symlink_to('/dev/null')
    with pytest.raises(SystemExit, match='is a link'):
        update()
    assert approver.passkey_required(paths) is True


# ---- the app ------------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_a_press_in_the_chat_runs_a_card_and_its_undo_without_any_passkey(db, off):  # noqa: F811
    approvals = Approvals(db)
    assert cloud_approvals.state()['problem'] == '' and cloud_approvals.context()['passkey_required'] is False
    card = approvals.propose('tailscale_set_policy', {'policy': OPEN_ACL}, 'c1')
    assert 'passkey' not in card['note'] and off.cloud.policy == ACL
    for digest in (None, True, 'x', '0' * 64):
        with pytest.raises(admin_api.Refused, match='not the change that was shown'):
            approvals.decide(card['id'], True, digest=digest)
    with pytest.raises(admin_api.Refused, match='Approve or No'):
        approvals.decide(card['id'], 'yes', digest=one(approvals, card['id'])['digest'])
    assert off.cloud.writes == [] and one(approvals, card['id'])['status'] == 'pending'
    digest = one(approvals, card['id'])['digest']
    done = click(approvals, card)
    assert done['status'] == 'done' and off.cloud.policy == OPEN_ACL and done['approved_by'] == {'method': 'button'}
    with pytest.raises(admin_api.Refused, match='already decided'):
        approvals.decide(card['id'], True, digest='0' * 64)
    back = approvals.undo(card['id'], 'c1')
    assert click(approvals, back)['status'] == 'done' and off.cloud.policy == ACL
    assert events(db) == ['admin.requested', 'admin.approved', 'admin.result', 'admin.undo_requested', 'admin.approved', 'admin.result']
    payload = json.loads(db.one("SELECT payload FROM events WHERE kind='admin.approved' LIMIT 1")['payload'])
    assert payload['method'] == 'button' and digest not in dump(db)


def test_a_group_and_the_undo_of_a_step_run_on_the_button(db, off):  # noqa: F811
    waiting, approvals = Waiting(db, off), Approvals(db)
    assert click(approvals, waiting.card)['status'] == 'done'
    waiting.finish('done')
    assert len(off.cloud.writes) == 2 and not set(cloud_approvals.PAGE_ONLY) & set(waiting.result)
    back = approvals.undo(waiting.card['id'], 'c1', step=2)
    assert click(approvals, back)['status'] == 'done' and off.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] == '192.0.2.1'


@pytest.mark.parametrize('cause', ['expired', 'cancelled', 'stale'])
def test_a_group_on_the_button_keeps_its_limits(db, off, cause):  # noqa: F811
    waiting, approvals = Waiting(db, off), Approvals(db)
    digest = waiting.card['digest']
    if cause == 'expired':
        off.time += 481
    if cause == 'cancelled':
        db.run('UPDATE executions SET stop_requested=1 WHERE id=?', (waiting.job,))
        waiting.thread.join(8)
    if cause == 'stale':
        off.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}']['content'] = '192.0.2.201'
        assert approvals.decide(waiting.card['id'], True, digest=digest)['status'] == 'refused'
    assert not off.ask('approve', plan_id=waiting.card['plan_id'], digest=digest)['ok'] and off.cloud.writes == []


def test_the_setting_decides_about_a_card_that_was_already_shown(db, box):  # noqa: F811
    box.require(False)
    approvals = Approvals(db)
    card = one(approvals, approvals.propose('cloudflare_delete_dns_record', DELETE, 'c1')['id'])
    assert 'public_key' not in card
    cloud_approvals.set_requirement(True)
    with pytest.raises(admin_api.Refused, match='needs your passkey'):
        approvals.decide(card['id'], True, digest=card['digest'])
    now = one(approvals, card['id'])
    assert now['status'] == 'pending' and approvals.decide(card['id'], True, box.key.get(now['public_key']), now['digest'])['status'] == 'done'


def test_the_address_matters_only_for_passkeys_but_a_browser_harness_page_is_never_the_owner(db, box):  # noqa: F811
    for required, origin, fine in ((True, ORIGIN, True), (True, 'https://other.example', False), (True, '', False),
                                   (False, 'https://other.example', True), (False, '', False)):
        box.require(required)
        db.set_setting(cloud_approvals.ORIGIN + 'e1', origin)
        assert ('problem' not in cloud_approvals.context(origin)) is fine
        if fine:
            card = act(db, 'propose', harness_id='admin', execution='e1', operation='cloudflare_delete_dns_record', args=DELETE)
            Approvals(db).decide(card['id'], False)
        else:
            with pytest.raises(admin_api.Refused, match='Open Bot Boss at'):
                act(db, 'propose', harness_id='admin', execution='e1', operation='cloudflare_delete_dns_record', args=DELETE)


def test_an_older_service_is_reported_as_outdated(db, box, monkeypatch):  # noqa: F811
    old = {k: v for k, v in box.service.status().items() if k != 'passkey_setting'} | {'protocol': 2}
    monkeypatch.setattr(box.service, 'status', lambda: old)
    found = cloud_approvals.state(fresh=True)
    assert found['reachable'] and found['outdated'] and found['next_step'] == cloud_approvals.UPDATE and found['passkey_setting'] == ''
    with pytest.raises(admin_api.Refused, match='outdated'):
        cloud_approvals.set_requirement(True)


# ---- only the owner's press ---------------------------------------------------------------------------------------------
def test_over_the_web_only_the_owners_own_page_approves_or_changes_the_setting(web, off):  # noqa: F811
    web.db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all2',1)")
    ids = [web.post('/api/admin/actions', json={'op': 'cloudflare_set_zone_setting', 'args': {**SSL, 'value': value}, 'conversation_id': 'c1'}).json()['id']
           for value in ('full', 'off')]
    cards = {c['id']: c for c in web.get('/api/portfolio').json()['admin_actions']}
    card, other = (cards[i] for i in ids)
    url, approval = f'/api/admin/actions/{card["id"]}/decision', {'approve': True, 'digest': card['digest']}
    routes = (('POST', url, approval), ('PUT', '/api/cloud/requirement', {'required': True}), ('POST', '/api/cloud/requirement/options', {}))
    csrf = web.headers['x-csrf-token']
    for method, path, body in routes:
        assert web.request(method, path, json=body, headers={BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
        assert web.request(method, path, json=body, headers={'origin': 'https://evil.example'}).status_code == 403
        assert web.request(method, path, json=body, headers={'x-csrf-token': 'wrong'}).status_code == 403
        del web.headers['x-csrf-token']
        assert web.request(method, path, json=body).status_code == 403
        web.headers['x-csrf-token'] = csrf
    # the deploy check's own short session is not the owner
    cookies = dict(web.cookies)
    web.cookies.clear()
    for method, path, body in routes:
        assert web.request(method, path, json=body).status_code == 401
    web.cookies.set('ai_manager_session', deploy_health.open_session(web.db))
    web.headers['x-csrf-token'] = web.get('/api/auth-status').json()['csrf']
    for method, path, body in routes:
        assert web.request(method, path, json=body).status_code == 403
    web.cookies.clear()
    web.cookies.update(cookies)
    web.headers['x-csrf-token'] = csrf
    for body in ({'approve': True}, {'approve': 'true', 'digest': card['digest']}, {'approve': True, 'digest': other['digest']}):
        assert web.post(url, json=body).status_code == 400
    assert off.cloud.writes == [] and off.ask('status')['result']['passkey_setting'] == 'off'
    done = web.post(url, json=approval)
    assert done.status_code == 200 and done.json()['status'] == 'done' and len(off.cloud.writes) == 1
    assert web.post(url, json=approval).status_code == 400


def test_the_setting_over_the_web(web, box):  # noqa: F811
    def setting():
        return web.get('/api/cloud').json()['passkey_setting']
    url = '/api/cloud/requirement'
    assert setting() == 'on'
    for bad in ({}, {'required': 0}, {'required': 'off'}, {'required': False, 'force': True}):
        assert web.put(url, json=bad).status_code == 422
    assert web.put(url, json={'required': False}).status_code == 400 and setting() == 'on'
    options = web.post(url + '/options', json={}).json()
    change = {'required': False, 'id': options['id'], 'assertion': box.key.get(options['public_key'])}
    assert web.put(url, json=change).json() == {'required': False} and setting() == 'off'
    assert web.post(url + '/options', json={}).status_code == 400
    assert web.put(url, json={'required': True}).json() == {'required': True} and setting() == 'on'
    assert web.put(url, json=change).status_code == 400 and setting() == 'on'
    assert 'require' not in dump(web.db)  # no copy of it in the app
    box.require(False)
    box.paths.passkeys.unlink()
    refused = web.put(url, json={'required': True})
    assert refused.status_code == 400 and 'enrol' in refused.json()['detail'] and setting() == 'off'


async def test_no_manager_turn_message_or_notice_can_approve(tmp_path, off):  # noqa: F811
    world = World(tmp_path / 'app')
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.action_handler = world.scheduler.manager_action
    cloud_approvals.set_enabled(world.db, world.project, True)
    approvals = Approvals(world.db)
    world.db.run('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', ('m1', world.conversation, 'user', 'Delete the www record', 'completed', 'owner-turn', 1))
    card = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'propose', 'operation': 'cloudflare_delete_dns_record', 'args': DELETE})
    listed = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'list'})
    page = one(approvals, card['id'])
    for seen in (card, listed):  # nothing to approve with
        assert not any(f'"{name}"' in json.dumps(seen) for name in (*cloud_approvals.PAGE_ONLY, 'plan_id')) and page['digest'] not in json.dumps(seen)

    # the owner's words, even "yes", are a message; the turn they start has no way to approve either
    for text in ('yes', 'Approve it', f'approve {card["id"]}'):
        tool, prompt = await turn(world, server, text)
        assert page['digest'] not in json.dumps(prompt) and prompt.get('context', {}).get('cloud', {'passkey_required': False})['passkey_required'] is False
    assert 'neither you nor a chat message can approve' in json.dumps(tool)
    attempts = [{'op': op, 'card_id': card['id'], 'plan_id': page['plan_id'], 'digest': page['digest'], 'approve': True, 'required': False, 'assertion': {}}
                for op in ('approve', 'decide', 'decision', 'requirement', 'requirement_options', 'passkey-off', 'call')]
    world.scheduler.followups.auto.set(True)  # auto mode widens what a notice may start, never this
    notice = world.notice(world.tasks.add(world.project, 'Fix the build', world.conversation))
    for request in attempts:
        for execution, internal in (('owner-turn', False), (notice, True)):
            with pytest.raises(ValueError):
                await world.act('cloud', execution, internal=internal, cloud=request)
            with pytest.raises(ValueError):
                await world.act('admin', execution, internal=internal, admin={**request, 'undo_id': card['id'], 'name': 'x'})
            with pytest.raises(ValueError):
                await world.act('host_helper', execution, internal=internal, host_helper=request)
            with pytest.raises((ValueError, KeyError)):
                await world.act('approve', execution, internal=internal, **{k: v for k, v in request.items() if k != 'op'})
    for _ in range(2):
        await world.scheduler.tick()
    assert one(approvals, card['id'])['status'] == 'pending' and off.cloud.writes == []
    assert off.ask('status')['result']['passkey_setting'] == 'off' and log(off, 'approved', 'require_passkey') == []


def test_nothing_but_the_owners_routes_leads_to_an_approval():
    sources = {p.name: p.read_text() for p in (ROOT / 'ai_manager').glob('*.py')}
    assert [n for n, text in sources.items() if re.search(r'Approvals\(db\)\)?\.decide|\.set_requirement|requirement_options', text)] == ['web.py']
    # whoever else decides something decides about other cards, or says no
    assert re.findall(r'self\.decide\((.*)\)', sources['admin_api.py']) == ['card_id, False']
    assert sorted(n for n, text in sources.items() if 'approver.sock' in text or 'CLOUD_APPROVER_SOCKET' in text) == ['cloud_approvals.py']
    assert re.findall(r"_ask\('approve'", sources['cloud_approvals.py']) == ["_ask('approve'"]
    cloud = sources['cloud_approvals.py']
    manager = cloud[cloud.index('# ---- the manager\'s action'):]
    assert not re.search(r'\.decide\(|set_requirement|requirement_options|_ask\(', manager)
    assert not [a for a in (*orchestration.MANAGER_ACTIONS, *host_helper.ACTIONS) if re.search('approv|decid|passkey|require', a)]
    route = sources['web.py'].split("'/api/admin/actions/{card_id}/decision'")[1].splitlines()[0]
    assert 'require_owner' in route and 'unrestricted' in route and 'owner_cloud' in route


async def test_no_shell_runs_beside_the_service(tmp_path, db, off, monkeypatch):  # noqa: F811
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
    card = sensitive.MachineActions(db).propose(tool, command, [sensitive.UNCLEAR], 'c1')
    with pytest.raises(ValueError, match='off'):
        await vm.decide(card['id'], True)
    assert not left.exists()
    monkeypatch.setenv(cloud_approvals.SOCKET_ENV, '/nonexistent/s')
    assert vm.on() and (await vm.call(tool, command, CTX))['exit_code'] == 0 and left.exists()


def test_a_worker_with_the_apps_rights_does_not_start_while_the_button_is_enough(world, box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(isolation, 'detect', lambda *_: None)
    cloud_approvals.need_isolated_workers()  # a passkey is required: such a worker could approve nothing
    box.require(False)
    world.tasks.add(world.project['id'], 'plain work')
    done = asyncio.run(run_next(world))
    assert done['state'] == 'failed' and 'Worker launch blocked' in done['blocker']
    box.server.close()
    with pytest.raises(PermissionError, match='Worker launch blocked'):  # the service does not say: the safe side
        cloud_approvals.need_isolated_workers()
    monkeypatch.setenv(cloud_approvals.SOCKET_ENV, '/nonexistent/s')
    cloud_approvals.need_isolated_workers()
