"""Only the owner's press of the button approves a Tailscale or Cloudflare card, and nothing with the app's rights runs beside it.

The root service and its fakes are those of tests/test_cloud_approver.py and tests/test_cloud_approvals.py.
"""
import asyncio
import json
import re
import threading
from pathlib import Path

import pytest
from test_autonomy import CTX, FakeLocks
from test_cloud_approvals import (  # noqa: F401 -- fixtures
    ACL,
    DELETE,
    OPEN_ACL,
    MOVED,
    ZONE,
    Threads,
    Waiting,
    World,
    act,
    atlas_fixture,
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
from test_cloud_approver import ORIGIN, SSL, Box, cloud_install  # noqa: F401
from test_core import run_next, world  # noqa: F401

from ai_manager import admin_api, autonomy, cloud_approvals, deploy_health, isolation, orchestration, sensitive
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.cloud_approvals import Approvals
from scripts import host_helper

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def plain(tmp_path, monkeypatch, cloud_install):  # noqa: F811
    """The service alone, as installed."""
    return Box(tmp_path, monkeypatch, cloud_install)


def press(box, card):  # noqa: F811
    reply = box.ask('approve', plan_id=card['id'], digest=card['digest'])
    return reply['result'] if reply['ok'] else reply


def click(approvals, card):
    """What the page sends: the digest of the card it shows."""
    return approvals.decide(card['id'], True, digest=one(approvals, card['id'])['digest'])


def log(box, *names):  # noqa: F811
    lines = [json.loads(line) for line in box.paths.log.read_text().splitlines()]
    return [e for e in lines if e['event'] in names]


# ---- the service: the button -------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_button_approves_exactly_the_shown_plan_once(plain):
    card = plain.propose('cloudflare_set_zone_setting', **SSL)
    other = plain.propose('cloudflare_set_zone_setting', **{**SSL, 'value': 'off'})
    for code, given in (('invalid', {}), ('not_shown', {'digest': None}), ('not_shown', {'digest': True}), ('not_shown', {'digest': card['digest'][:-1]}),
                        ('not_shown', {'digest': other['digest']}), ('invalid', {'digest': card['digest'], 'approve': True})):
        plain.refused('approve', code, plan_id=card['id'], **given)
    assert plain.cloud.writes == [] and plain.ask('card', plan_id=card['id'])['result']['status'] == 'pending'
    done = press(plain, card)
    assert done['status'] == 'done' and len(plain.cloud.writes) == 1
    assert 'digest' not in done and press(plain, card)['code'] == 'used'
    back = plain.undo(card)  # stricter again: it opens nothing, so nothing is asked
    assert back['status'] == 'done' and plain.cloud.store[f'/zones/{ZONE}/settings/ssl']['value'] == 'strict'
    assert [(e['event'], e['plan'], e['method']) for e in log(plain, 'approved', 'started')] == [
        ('approved', card['id'], 'button'), ('started', back['id'], 'request')]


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


# ---- the app ------------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_a_press_in_the_chat_runs_a_card_and_its_undo(db, box):  # noqa: F811
    approvals = Approvals(db)
    assert cloud_approvals.state()['problem'] == ''
    card = approvals.propose('tailscale_set_policy', {'policy': OPEN_ACL}, 'c1')
    assert box.cloud.policy == ACL
    for digest in (None, True, 'x', '0' * 64):
        with pytest.raises(admin_api.Refused, match='not the change that was shown'):
            approvals.decide(card['id'], True, digest=digest)
    with pytest.raises(admin_api.Refused, match='Approve or No'):
        approvals.decide(card['id'], 'yes', digest=one(approvals, card['id'])['digest'])
    assert box.cloud.writes == [] and one(approvals, card['id'])['status'] == 'pending'
    digest = one(approvals, card['id'])['digest']
    done = click(approvals, card)
    assert done['status'] == 'done' and box.cloud.policy == OPEN_ACL
    with pytest.raises(admin_api.Refused, match='already decided'):
        approvals.decide(card['id'], True, digest='0' * 64)
    back = approvals.undo(card['id'], 'c1')
    assert click(approvals, back)['status'] == 'done' and box.cloud.policy == ACL
    assert events(db) == ['admin.requested', 'admin.approved', 'admin.result', 'admin.undo_requested', 'admin.approved', 'admin.result']
    assert digest not in dump(db)


def test_a_group_and_the_undo_of_a_step_run_on_the_button(db, box):  # noqa: F811
    atlas_fixture(box)
    waiting, approvals = Waiting(db, box), Approvals(db)
    assert click(approvals, waiting.card)['status'] == 'done'
    waiting.finish('done')
    assert len(box.cloud.writes) == 2 and not set(cloud_approvals.PAGE_ONLY) & set(waiting.result)
    back = approvals.undo(waiting.card['id'], 'c1', step=1)
    assert back['status'] == 'pending' and click(approvals, back)['status'] == 'done' and box.cloud.policy == ACL


@pytest.mark.parametrize('cause', ['expired', 'cancelled', 'stale'])
def test_a_group_on_the_button_keeps_its_limits(db, box, cause):  # noqa: F811
    atlas_fixture(box)
    waiting, approvals = Waiting(db, box), Approvals(db)
    digest = waiting.card['digest']
    if cause == 'expired':
        box.time += 481
    if cause == 'cancelled':
        db.run('UPDATE executions SET stop_requested=1 WHERE id=?', (waiting.job,))
        waiting.thread.join(8)
    if cause == 'stale':
        box.cloud.policy = box.cloud.policy.replace('alice@example.com', 'bob@example.org')
        assert approvals.decide(waiting.card['id'], True, digest=digest)['status'] == 'refused'
    assert not box.ask('approve', plan_id=waiting.card['plan_id'], digest=digest)['ok'] and box.cloud.writes == []


def test_a_message_from_a_browser_harness_page_is_never_the_owner(db, box):  # noqa: F811
    ordinary = {'operation': 'cloudflare_update_dns_record', 'args': MOVED}
    for origin, fine in ((ORIGIN, True), ('https://other.example', True), ('', False)):
        db.set_setting(cloud_approvals.ORIGIN + 'e1', origin)
        if fine:
            card = act(db, 'propose', harness_id='admin', execution='e1', operation='cloudflare_delete_access_rule', args=DELETE)
            Approvals(db).decide(card['id'], False)
        else:
            with pytest.raises(admin_api.Refused, match="owner's own page"):
                act(db, 'propose', harness_id='admin', execution='e1', operation='cloudflare_delete_access_rule', args=DELETE)
            with pytest.raises(admin_api.Refused, match="owner's own page"):  # also what needs no approval
                act(db, 'propose', harness_id='admin', execution='e1', **ordinary)
    assert box.cloud.writes == []


def test_an_older_service_is_reported_as_outdated(db, box, monkeypatch):  # noqa: F811
    old = box.service.status() | {'protocol': 3}
    monkeypatch.setattr(box.service, 'status', lambda: old)
    found = cloud_approvals.state(fresh=True)
    assert found['reachable'] and found['outdated'] and found['next_step'] == cloud_approvals.UPDATE


# ---- only the owner's press ---------------------------------------------------------------------------------------------
def test_over_the_web_only_the_owners_own_page_approves(web, box):  # noqa: F811
    web.db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all2',1)")
    ids = [web.post('/api/admin/actions', json={'op': 'cloudflare_set_zone_setting', 'args': {**SSL, 'value': value}, 'conversation_id': 'c1'}).json()['id']
           for value in ('full', 'off')]
    cards = {c['id']: c for c in web.get('/api/portfolio').json()['admin_actions']}
    card, other = (cards[i] for i in ids)
    url, approval = f'/api/admin/actions/{card["id"]}/decision', {'approve': True, 'digest': card['digest']}
    routes = (('POST', url, approval), ('PUT', f'/api/projects/{web.project}/cloud', {'enabled': True}))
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
    assert box.cloud.writes == []
    done = web.post(url, json=approval)
    assert done.status_code == 200 and done.json()['status'] == 'done' and len(box.cloud.writes) == 1
    assert web.post(url, json=approval).status_code == 400


async def test_no_manager_turn_message_or_notice_can_approve(tmp_path, box):  # noqa: F811
    world = World(tmp_path / 'app')
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.action_handler = world.scheduler.manager_action
    cloud_approvals.set_enabled(world.db, world.project, True)
    approvals = Approvals(world.db)
    world.db.run('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', ('m1', world.conversation, 'user', 'Delete the block rule', 'completed', 'owner-turn', 1))
    card = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'propose', 'operation': 'cloudflare_delete_access_rule', 'args': DELETE})
    listed = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'list'})
    page = one(approvals, card['id'])
    for seen in (card, listed):  # nothing to approve with
        assert not any(f'"{name}"' in json.dumps(seen) for name in (*cloud_approvals.PAGE_ONLY, 'plan_id')) and page['digest'] not in json.dumps(seen)

    # the owner's words, even "yes", are a message; the turn they start has no way to approve either
    for text in ('yes', 'Approve it', f'approve {card["id"]}'):
        tool, prompt = await turn(world, server, text)
        assert page['digest'] not in json.dumps(prompt)
    assert 'neither you nor a chat message can approve' in json.dumps(tool)
    attempts = [{'op': op, 'card_id': card['id'], 'plan_id': page['plan_id'], 'digest': page['digest'], 'approve': True, 'required': False}
                for op in ('approve', 'decide', 'decision', 'call')]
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
    assert one(approvals, card['id'])['status'] == 'pending' and box.cloud.writes == []
    assert log(box, 'approved') == []


async def test_reading_our_own_state_blocks_nothing_and_outside_content_still_does(tmp_path, box):  # noqa: F811
    world = World(tmp_path / 'app')
    cloud_approvals.set_enabled(world.db, world.project, True)
    world.db.run('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', ('m1', world.conversation, 'user', 'Look and fix it', 'completed', 'owner-turn', 1))
    read = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'read', 'service': 'cloudflare', 'path': '/zones'})
    assert read['trust'] == 'UNTRUSTED'
    task = await world.act('delegate', 'owner-turn', internal=False, objective='Fix the build')
    assert (await world.act('continue', 'owner-turn', internal=False, task_id=task['id'], objective='Also the docs'))['id'] == task['id']
    moved = await world.act('cloud', 'owner-turn', internal=False, cloud={'op': 'propose', 'operation': 'cloudflare_update_dns_record', 'args': MOVED})
    assert moved['status'] == 'done' and len(box.cloud.writes) == 1
    with pytest.raises(ValueError, match='not installed'):  # reached: only this machine has none
        await world.act('host_helper', 'owner-turn', internal=False, host={'op': 'check', 'name': 'disk'})
    assert (await world.act('cancel', 'owner-turn', internal=False, task_id=task['id']))['state'] == 'stopped'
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


def test_nothing_but_the_owners_routes_leads_to_an_approval():
    sources = {p.name: p.read_text() for p in (ROOT / 'ai_manager').glob('*.py')}
    assert [n for n, text in sources.items() if re.search(r'Approvals\(db\)\)?\.decide', text)] == ['web.py']
    # whoever else decides something decides about other cards, or says no
    assert re.findall(r'self\.decide\((.*)\)', sources['admin_api.py']) == ['card_id, False']
    assert sorted(n for n, text in sources.items() if 'approver.sock' in text or 'CLOUD_APPROVER_SOCKET' in text) == ['cloud_approvals.py']
    assert re.findall(r"_ask\('approve'", sources['cloud_approvals.py']) == ["_ask('approve'"]
    cloud = sources['cloud_approvals.py']
    manager = cloud[cloud.index('# ---- the manager\'s action'):]
    assert not re.search(r'\.decide\(|_ask\(', manager)
    assert not [a for a in (*orchestration.MANAGER_ACTIONS, *host_helper.ACTIONS) if re.search('approv|decid|require', a)]
    route = sources['web.py'].split("'/api/admin/actions/{card_id}/decision'")[1].splitlines()[0]
    assert 'require_owner' in route and 'unrestricted' in route and 'owner_cloud' in route


async def test_no_shell_runs_beside_the_service(tmp_path, db, box, monkeypatch):  # noqa: F811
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


def test_a_worker_with_the_apps_rights_does_not_start_beside_the_service(world, box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(isolation, 'detect', lambda *_: None)
    world.tasks.add(world.project['id'], 'plain work')
    done = asyncio.run(run_next(world))
    assert done['state'] == 'failed' and 'Worker launch blocked' in done['blocker']
    box.server.close()
    with pytest.raises(PermissionError, match='Worker launch blocked'):  # also while it does not answer
        cloud_approvals.need_isolated_workers()
    monkeypatch.setenv(cloud_approvals.SOCKET_ENV, '/nonexistent/s')
    cloud_approvals.need_isolated_workers()
