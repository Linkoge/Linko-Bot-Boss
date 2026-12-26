"""Root cloud approver: the owner's approval of exactly one stored change, the fixed menu, undo, VM joins, install.

Nothing real is touched: Tailscale and Cloudflare, the VM and libvirt are fakes (fake_cloud.py), every key is made at run
time, and everything is installed under a temporary folder.
"""
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fake_cloud import FakeCloud, FakeVm, rnd

from scripts import cloud_approver as approver

ROOT = Path(__file__).resolve().parents[1]
ORIGIN, HOST = 'https://main.example.ts.net:8787', 'main.example.ts.net'
ZONE, ACCOUNT, RECORD, RULE, SET = 'a' * 32, 'b' * 32, 'c' * 32, 'd' * 32, 'e' * 32
TUNNEL, APP, POLICY = (f'{c * 8}-{c * 4}-{c * 4}-{c * 4}-{c * 12}' for c in '123')
FIREWALL = f'/zones/{ZONE}/rulesets/phases/http_request_firewall_custom/entrypoint'
ACL = '''{
  // who may reach what
  "tagOwners": {"tag:server": ["autogroup:admin"],},
  "acls": [
    {"action": "accept", "src": ["alice@example.com"], "dst": ["tag:server:22"]}, /* only Alice */
  ],
}
'''
OPEN_ACL = ACL.replace('"alice@example.com"', '"*"')
ops = approver.operations


@pytest.fixture(scope='session')
def cloud_install(tmp_path_factory):
    """A pristine installation without keys, credentials, targets or runtime state."""
    root = tmp_path_factory.mktemp('cloud-install')
    approver.install(approver.Paths(root), ORIGIN, user=pwd.getpwuid(os.getuid()).pw_name, output=lambda *_: None)
    return root


class Box:
    """An installed service with saved fake keys and fake services."""

    def __init__(self, tmp_path, monkeypatch, cloud_install):
        self.time = 1_800_000_000
        # A private copy for each test, including files that tests replace in place.
        self.paths = approver.Paths(shutil.copytree(cloud_install, tmp_path / 'root'))
        self.cloud = FakeCloud(approver.cloud)
        monkeypatch.setattr(approver.cloud, 'fetch_all', self.cloud.fetch)
        monkeypatch.setattr(approver.cloud, 'STORE', '')
        monkeypatch.setattr(approver.cloud, 'record_call', None)
        for name, value in (('cloudflare', {'token': self.cloud.token}), ('tailscale', {'id': self.cloud.client, 'secret': self.cloud.secret})):
            (self.paths.store / f'{name}.json').write_text(json.dumps(value))
        self.vm = FakeVm(approver.Guests)
        self.start()
        self.fill()
        self.replies = []

    def sleep(self, seconds):
        """The service waits: only this box's clock moves."""
        self.time += seconds

    def start(self):
        """What a restart of the service does."""
        self.service = approver.Approver(self.paths, approver.Guests(self.vm, wait=lambda _: None), now=lambda: self.time,
                                         clock=lambda: self.time, sleep=self.sleep)
        return self.service

    def fill(self):
        c, z, a = self.cloud, f'/zones/{ZONE}', f'/accounts/{ACCOUNT}'
        c.policy = ACL
        c.store |= {
            z: {'id': ZONE, 'name': 'example.com'}, a: {'id': ACCOUNT, 'name': 'Home'},
            f'{z}/dns_records/{RECORD}': {'id': RECORD, 'type': 'A', 'name': 'www.example.com', 'content': '192.0.2.1', 'ttl': 1, 'proxied': True, 'comment': 'web'},
            f'{z}/settings/ssl': {'id': 'ssl', 'value': 'strict', 'editable': True}, f'{z}/settings/brotli': {'id': 'brotli', 'value': 'off'},
            FIREWALL: {'id': SET, 'version': '4', 'rules': [
                {'id': 'f' * 32, 'action': 'log', 'expression': 'true', 'description': 'first', 'enabled': True},
                {'id': RULE, 'action': 'block', 'expression': '(ip.src eq 192.0.2.7)', 'description': 'bad guest', 'enabled': True, 'ref': RULE,
                 'action_parameters': {'response': {'status_code': 403}}}]},
            f'{z}/firewall/access_rules/rules/{RULE}': {'id': RULE, 'mode': 'block', 'configuration': {'target': 'ip', 'value': '192.0.2.9'}, 'notes': 'n',
                                                        'scope': {'type': 'zone'}},
            f'{a}/cfd_tunnel/{TUNNEL}': {'id': TUNNEL, 'name': 'home', 'config_src': 'cloudflare', 'status': 'healthy'},
            f'{a}/cfd_tunnel/{TUNNEL}/configurations': {'version': 3, 'config': {'ingress': [{'service': 'http_status:404'}], 'warp-routing': {'enabled': False}}},
            f'{a}/access/apps/{APP}': {'id': APP, 'type': 'self_hosted', 'name': 'Wiki', 'domain': 'wiki.example.com', 'session_duration': '24h', 'aud': 'x',
                                       'destinations': [{'type': 'public', 'uri': 'wiki.example.com'}]},
            f'{a}/access/apps/{APP}/policies/{POLICY}': {'id': POLICY, 'name': 'Me', 'decision': 'allow', 'include': [{'email': {'email': 'me@example.com'}}],
                                                         'exclude': [], 'require': [{'geo': {'country_code': 'SE'}}], 'precedence': 1},
            f'{a}/pages/projects/site': {'id': 'p1', 'name': 'site', 'subdomain': 'site.pages.dev', 'domains': ['site.pages.dev'], 'latest_deployment': {'id': 'x'}},
            '/device/n1CNTRL': {'id': '1', 'nodeId': 'n1CNTRL', 'name': 'laptop.example.ts.net', 'os': 'linux', 'user': 'alice@example.com', 'authorized': True,
                                'keyExpiryDisabled': False, 'expires': '2027-01-01T00:00:00Z', 'advertisedRoutes': ['10.1.0.0/24'], 'enabledRoutes': [],
                                'lastSeen': 'now'},
            '/device/n2CNTRL': {'id': '2', 'nodeId': 'n2CNTRL', 'name': HOST, 'os': 'linux', 'tags': ['tag:server'], 'authorized': True},
            '/tailnet/-/keys/k1CNTRL': {'id': 'k1CNTRL', 'keyType': 'auth', 'description': 'old', 'expires': '2027-01-01', 'capabilities': {'devices': {'create': {}}}},
            '/tailnet/-/keys/k2CNTRL': {'id': 'k2CNTRL', 'keyType': 'client', 'scopes': ['all'], 'description': 'oauth'},
        }
        c.lists |= {f'{z}/dns_records': [c.store[f'{z}/dns_records/{RECORD}']], f'{z}/firewall/access_rules/rules': [], f'{a}/cfd_tunnel': [], f'{a}/access/apps': [],
                    f'{a}/access/policies': [], f'{a}/access/apps/{APP}/policies': [c.store[f'{a}/access/apps/{APP}/policies/{POLICY}']],
                    f'{a}/workers/scripts': [{'id': 'worker', 'modified_on': 'm', 'etag': 'e'}]}

    def ask(self, action, **args):
        reply = json.loads(json.dumps(self.service.dispatch({'action': action, 'args': args})))
        getattr(self, 'replies', []).append(reply)
        return reply

    def propose(self, operation, **args):
        reply = self.ask('propose', operation=operation, args=args)
        assert reply['ok'], reply
        return reply['result']

    def refused(self, action, code, **args):
        reply = self.ask(action, **args)
        assert not reply['ok'] and reply['code'] == code, reply
        return reply['error']

    def approve(self, card):
        reply = self.ask('approve', plan_id=card['id'], digest=card['digest'])
        return reply['result'] if reply['ok'] else reply

    def undo(self, card):
        reply = self.ask('undo', plan_id=card['id'])
        assert reply['ok'], reply
        return reply['result']

    def everything_written(self):
        """All replies plus every file this service wrote (not the key store)."""
        files = [p for p in self.paths.lib.parents[3].rglob('*') if p.is_file() and self.paths.store not in p.parents]
        return json.dumps(self.replies) + ''.join(p.read_text(errors='replace') for p in files)


@pytest.fixture
def box(tmp_path, monkeypatch, cloud_install):
    return Box(tmp_path, monkeypatch, cloud_install)


SSL = {'zone_id': ZONE, 'setting': 'ssl', 'value': 'full'}


# -- approval ----------------------------------------------------------------------------------------------------------

@pytest.mark.smoke
def test_an_approved_plan_runs_exactly_once(box):
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    assert card['status'] == 'pending' and '"example.com"' in card['summary'] and '"strict" to "full"' in card['summary'] and card['undoable'] == 'yes'
    assert 'Weakens' in card['warnings'][0] and '-  "ssl": "strict"' in card['diff'] and '+  "ssl": "full"' in card['diff']
    assert box.cloud.writes == []
    plan = json.loads(box.paths.plans.joinpath(f'{card["id"]}.json').read_text())
    text = json.dumps(plan, sort_keys=True, separators=(',', ':'))
    assert card['digest'] == hashlib.sha256(text.encode()).hexdigest()  # over the whole plan
    done = box.ask('approve', plan_id=card['id'], digest=card['digest'])['result']
    assert done['status'] == 'done' and done['result']['text'] == 'Done.'
    assert [c[:3] for c in box.cloud.writes] == [('PATCH', f'/zones/{ZONE}/settings/ssl', '{"value": "full"}')]
    box.refused('approve', 'used', plan_id=card['id'], digest=card['digest'])
    box.refused('decline', 'used', plan_id=card['id'])
    assert len(box.cloud.writes) == 1


@pytest.mark.smoke
def test_a_wrong_or_missing_digest_is_refused_and_leaves_the_card_waiting(box):
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    for digest in ('0' * 64, card['digest'].upper(), card['digest'][:-1], '', None, True, {}, [card['digest']]):
        box.refused('approve', 'not_shown', plan_id=card['id'], digest=digest)
    box.refused('approve', 'invalid', plan_id=card['id'])
    box.refused('approve', 'invalid', plan_id=card['id'], digest=card['digest'], args={'value': 'off'})  # nothing can ride along
    assert box.cloud.writes == [] and box.ask('card', plan_id=card['id'])['result']['status'] == 'pending'
    assert box.approve(card)['status'] == 'done'


def test_the_digest_of_another_plan_an_altered_plan_or_an_unknown_one(box):
    first, second = box.propose('cloudflare_set_zone_setting', **SSL), box.propose('cloudflare_set_zone_setting', **SSL)
    assert first['digest'] != second['digest']  # same change, own random id
    box.refused('approve', 'not_shown', plan_id=second['id'], digest=first['digest'])
    for unknown in ('0' * 32, '../' + first['id'], None, ['x']):
        box.refused('approve', 'unknown_plan', plan_id=unknown, digest=first['digest'])
    file = box.paths.plans / f'{first["id"]}.json'
    file.write_text(file.read_text().replace('full', 'off'))
    box.refused('approve', 'not_shown', plan_id=first['id'], digest=first['digest'])
    other = box.paths.plans / f'{second["id"]}.json'
    other.write_text(file.read_text())  # a plan stored under another plan's name
    box.refused('approve', 'unknown_plan', plan_id=second['id'], digest=first['digest'])
    assert box.cloud.writes == []


def test_expired_and_declined_cards_cannot_run(box):
    card, other = box.propose('cloudflare_set_zone_setting', **SSL), box.propose('cloudflare_set_zone_setting', **SSL)
    assert box.ask('decline', plan_id=other['id'])['result']['status'] == 'declined'
    box.refused('approve', 'used', plan_id=other['id'], digest=other['digest'])
    box.time += 600
    box.refused('approve', 'expired', plan_id=card['id'], digest=card['digest'])
    assert box.ask('card', plan_id=card['id'])['result']['status'] == 'expired' and box.cloud.writes == []
    box.time -= 4000  # a clock set back does not revive it either
    box.refused('approve', 'expired', plan_id=card['id'], digest=card['digest'])


def test_two_approvals_at_once_send_one_request(box):
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    answers, original = [], box.cloud.fetch

    def slow(method, *args):
        if method == 'PATCH':
            time.sleep(0.2)
        return original(method, *args)
    approver.cloud.fetch_all = slow
    threads = [threading.Thread(target=lambda: answers.append(box.ask('approve', plan_id=card['id'], digest=card['digest']))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sum(a['ok'] for a in answers) == 1 and {a.get('code') for a in answers if not a['ok']} <= {'used', 'busy'}
    assert len(box.cloud.writes) == 1
    # also without the lock of one process: the mark on disk can be made only once
    with pytest.raises(FileExistsError):
        approver.create_file(box.paths.plans / f'{card["id"]}.claim', '{}')


def test_a_stop_after_the_claim_is_reported_and_never_replayed(box, monkeypatch):
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    seen = []

    class PowerCut(BaseException):
        pass

    def cut(*_):
        seen.append(box.paths.plans.joinpath(f'{card["id"]}.claim').exists())  # marked before anything is sent
        raise PowerCut
    monkeypatch.setattr(ops.Api, 'write', cut)
    with pytest.raises(PowerCut):
        box.ask('approve', plan_id=card['id'], digest=card['digest'])
    monkeypatch.undo()
    approver.cloud.fetch_all = box.cloud.fetch
    assert seen == [True]
    box.start()
    shown = box.ask('card', plan_id=card['id'])['result']
    assert shown['status'] == 'unknown' and 'Outcome unknown' in shown['result']['text'] and 'digest' not in shown
    assert 'Look at' in box.refused('approve', 'used', plan_id=card['id'], digest=card['digest'])
    assert box.cloud.writes == []


def test_a_lost_answer_is_unknown_and_an_error_answer_is_a_failure(box):
    path = f'/zones/{ZONE}/settings/ssl'
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    box.cloud.answer[('PATCH', path)] = approver.cloud.Offline()
    done = box.approve(card)
    assert done['status'] == 'unknown' and 'may or may not' in done['result']['text']
    assert box.approve(card)['code'] == 'used' and len(box.cloud.writes) == 1
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    box.cloud.answer[('PATCH', path)] = (403, {'success': False, 'errors': [{'message': f'no right for {box.cloud.token}'}]})
    done = box.approve(card)
    assert done['status'] == 'failed' and 'no right for ***' in done['result']['text']


@pytest.mark.smoke
def test_nothing_is_sent_when_the_live_state_changed(box):
    card = box.propose('cloudflare_set_zone_setting', **SSL)
    box.cloud.store[f'/zones/{ZONE}/settings/ssl']['value'] = 'flexible'
    done = box.approve(card)
    assert done['status'] == 'refused' and done['result']['code'] == 'changed' and 'Nothing was sent' in done['result']['text']
    policy = box.propose('tailscale_set_policy', policy=OPEN_ACL)
    box.cloud.policy += '// a new comment\n'
    assert box.approve(policy)['result']['code'] == 'changed'
    assert box.cloud.writes == []
    policy = box.propose('tailscale_set_policy', policy=OPEN_ACL)
    box.cloud.before_write = lambda: setattr(box.cloud, 'version', box.cloud.version + 1)  # changed in the very last moment: If-Match
    done = box.approve(policy)
    assert done['status'] == 'failed' and done['result']['code'] == 'changed' and box.cloud.policy.endswith('comment\n')


@pytest.mark.smoke
def test_the_socket_reaches_no_configuration():
    assert not {a for a in approver.ACTIONS if re.search('target|remove|confirm|activate|install|require', a)}
    source = (ROOT / 'scripts/cloud_approver.py').read_text()
    service = source[source.index('class Approver:'):source.index('# -- the socket')]
    assert not re.search(r'write_file\(self\.paths\.(targets|config)', service)


# -- the socket --------------------------------------------------------------------------------------------------------

@pytest.fixture
def short():
    """A folder with a short name: a unix socket path may have only 107 characters."""
    folder = Path(tempfile.mkdtemp(prefix='lca-', dir='/tmp'))
    yield folder
    shutil.rmtree(folder)


def talk(path, data, close=True):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(20)
        s.connect(str(path))
        s.sendall(data)
        if close:
            s.shutdown(socket.SHUT_WR)
        with s.makefile('rb') as stream:
            return json.loads(stream.readline())


def test_socket_mode_peer_uid_and_limits(box, short, monkeypatch):
    peer = [os.getuid()]
    server = approver.Server(box.service, short / 's' / 'a.sock', os.getuid(), peer=lambda c: peer[0] or approver.peer_uid(c)).bind()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert (short / 's' / 'a.sock').stat().st_mode & 0o777 == 0o600
        peer[0] = None  # the real check of the kernel
        assert talk(server.path, b'{"action": "status", "args": {}}\n', close=False)['result']['origin'] == ORIGIN
        peer[0] = os.getuid() + 1
        assert talk(server.path, b'{"action": "status", "args": {}}\n')['code'] == 'not_the_app'
        peer[0] = os.getuid()
        for bad in (b'', b'no json\n', b'[]\n', b'{"action": "status"}\n', b'{"action": "status", "args": {"x": 1}}\n', b'{"action": "__init__", "args": {}}\n',
                    b'{"action": "execute", "args": {}}\n', b'{"action": ["status"], "args": {}}\n', b'[' * 100_000 + b'\n'):
            assert talk(server.path, bad)['code'] == 'invalid'
        monkeypatch.setattr(approver, 'MAX_REQUEST', 200)
        assert talk(server.path, json.dumps({'action': 'propose', 'args': {'operation': 'x' * 300, 'args': {}}}).encode() + b'\n')['code'] == 'too_large'
        monkeypatch.setattr(approver, 'MAX_CALL_REQUEST', 500)
        assert talk(server.path, b'x' * 501)['code'] == 'too_large'
    finally:
        server.close()
        thread.join(10)
    assert not thread.is_alive()


def test_waiting_cards_and_stored_plans_are_bounded(box, monkeypatch):
    monkeypatch.setattr(approver, 'MAX_PENDING', 2)
    monkeypatch.setattr(approver, 'MAX_KEPT', 3)
    cards = [box.propose('cloudflare_set_zone_setting', **SSL) for _ in range(2)]
    box.refused('propose', 'too_many', operation='cloudflare_set_zone_setting', args=SSL)
    for _ in range(6):
        box.ask('decline', plan_id=cards.pop()['id'])
        box.time += 1
        cards.append(box.propose('cloudflare_set_zone_setting', **SSL))
    assert len(list(box.paths.plans.glob('*.json'))) <= 3 + 2
    assert len(box.ask('list')['result']['cards']) <= 5


def test_a_change_too_large_to_show_is_refused_not_cut(box):
    big = ACL.replace('"alice@example.com"', ', '.join(f'"user{i}@example.com"' for i in range(7000)))
    assert 'too large to show' in box.refused('propose', 'too_large', operation='tailscale_set_policy', args={'policy': big})
    lines = '\n'.join(f'  // line {i}' for i in range(3000))
    card = box.propose('tailscale_set_policy', policy=ACL.replace('  // who', lines + '\n  // who'))
    assert all(f'+  // line {i}\n' in card['diff'] for i in (0, 1500, 2999))  # nothing is left out


# -- what needs what ---------------------------------------------------------------------------------------------------

def test_free_calls_are_exactly_the_key_tools_own_list(box):
    z, a = f'/zones/{ZONE}', f'/accounts/{ACCOUNT}'

    def call(method, path, body=None, service='cloudflare', **more):
        return box.ask('call', service=service, method=method, path=path, **({} if body is None else {'body': body}), **more)
    assert call('GET', z)['result']['data']['result']['name'] == 'example.com'
    assert call('PATCH', f'{z}/settings/brotli', {'value': 'on'})['result']['note'].startswith('Before this change (to undo it): "off"')
    assert call('POST', f'{z}/dns_records', {'type': 'A', 'name': 'new.example.com', 'content': '192.0.2.5'})['ok']
    assert call('POST', f'{z}/purge_cache', {'purge_everything': True})['ok']
    assert call('PUT', f'{a}/workers/scripts/fresh', content_type='application/javascript', body='export default {}')['ok']
    assert box.cloud.writes[-1][2:] == ('export default {}', box.cloud.writes[-1][3]) and box.cloud.writes[-1][3]['Content-Type'] == 'application/javascript'
    assert call('POST', '/tailnet/-/acl/validate', {'acls': []}, 'tailscale')['ok']
    count = len(box.cloud.writes)
    assert count == 4
    for method, path, body in (('POST', f'{z}/dns_records', {'type': 'A', 'name': 'www.example.com', 'content': '192.0.2.5'}),
                               ('POST', f'{z}/dns_records', {'type': 'CNAME', 'name': 'n.example.com', 'content': 'x.cfargotunnel.com'}),
                               ('POST', f'{z}/dns_records', {'type': 'MX', 'name': 'n.example.com', 'content': 'm.example.com'}),
                               ('PATCH', f'{z}/settings/ssl', {'value': 'off'}), ('PUT', f'{a}/workers/scripts/worker', {}), ('PATCH', f'{z}/dns_records/{RECORD}', {}),
                               ('POST', '/user/tokens', {}), ('POST', f'{a}/access/apps', {}), ('PUT', FIREWALL, {})):
        assert call(method, path, body)['code'] == 'not_allowed', path
    for method, path in (('POST', '/tailnet/-/acl'), ('POST', '/tailnet/-/keys'), ('POST', '/device/n1CNTRL/tags')):
        assert call(method, path, {}, 'tailscale')['code'] == 'not_allowed'
    assert call('DELETE', f'{z}/dns_records/{RECORD}')['code'] == 'invalid'
    for path in (f'{a}/cfd_tunnel/{TUNNEL}/token', f'{a}/storage/kv/namespaces/x/values/y', f'{a}/images/v1/keys', f'{z}/logpush/jobs'):
        assert call('GET', path)['code'] == 'not_allowed'
    assert len(box.cloud.writes) == count
    rules = {k: v for k, v in approver.cloud.CF_CHANGES.items()}
    assert set(rules) == {'purge', 'speed', 'dns', 'worker', 'release', 'pages'}  # a longer free list must be a decision


def test_forbidden_things_do_not_exist_even_with_approval(box):
    for name in ('cloudflare_create_api_token', 'cloudflare_delete_zone', 'cloudflare_add_member', 'cloudflare_set_billing', 'cloudflare_update_account',
                 'tailscale_create_oauth_client', 'tailscale_delete_user', 'tailscale_update_tailnet_settings', 'restore_dns_record', 'draft', '__init__', '', None, ['x']):
        assert 'with or without approval' in box.refused('propose', 'not_allowed', operation=name, args={})
    assert 'never touched' in box.refused('propose', 'not_allowed', operation='tailscale_revoke_auth_key', args={'key_id': 'k2CNTRL'})
    api = ops.Api(approver.cloud)
    for service, method, path in (('cloudflare', 'DELETE', f'/zones/{ZONE}'), ('cloudflare', 'POST', '/user/tokens'), ('cloudflare', 'POST', f'/accounts/{ACCOUNT}/tokens'),
                                  ('cloudflare', 'POST', f'/accounts/{ACCOUNT}/members'), ('cloudflare', 'PUT', f'/accounts/{ACCOUNT}'),
                                  ('cloudflare', 'DELETE', f'/zones/{ZONE}/dns_records'), ('cloudflare', 'DELETE', f'/zones/{ZONE}/dns_records/{RECORD}/../..'),
                                  ('cloudflare', 'DELETE', f'/zones/{ZONE}/dns_records/{RECORD}?x=1'), ('tailscale', 'DELETE', '/users/1'),
                                  ('tailscale', 'POST', '/users/1/role'), ('tailscale', 'PATCH', '/tailnet/-/settings'), ('tailscale', 'DELETE', '/tailnet/-')):
        with pytest.raises(ops.Refused) as refused:
            api.send(service, method, path, b'{}')
        assert refused.value.code == 'not_allowed', path
    assert box.cloud.writes == []
    assert {p for m, p in ops.WRITES['cloudflare'] if m == 'DELETE'} | {p for m, p in ops.WRITES['tailscale'] if m == 'DELETE'} == {
        p for s in ops.WRITES.values() for m, p in s if m == 'DELETE' and re.search(
            'dns_records|/rules|cfd_tunnel|access|workers|pages|/device|/keys', p)}
    assert set(ops.OPERATIONS) | set(ops.UNDO_ONLY) <= set(dir(ops.Planner)) and not set(ops.OPERATIONS) & set(ops.UNDO_ONLY)


@pytest.mark.parametrize('operation, args', [
    ('cloudflare_set_zone_setting', {**SSL, 'zone_id': '../user'}), ('cloudflare_set_zone_setting', {**SSL, 'setting': 'nonsense'}),
    ('cloudflare_set_zone_setting', {**SSL, 'value': 'maybe'}), ('cloudflare_set_zone_setting', {**SSL, 'extra': 1}), ('cloudflare_set_zone_setting', {'zone_id': ZONE}),
    ('cloudflare_set_zone_setting', []), ('cloudflare_set_zone_setting', {'zone_id': ZONE, 'setting': 'security_header', 'value': {'x': 1}}),
    ('tailscale_delete_device', {'device_id': '1/../../users'}), ('tailscale_set_device_tags', {'device_id': 'n1CNTRL', 'tags': []}),
    ('tailscale_set_device_tags', {'device_id': 'n1CNTRL', 'tags': ['server']}), ('tailscale_set_device_routes', {'device_id': 'n1CNTRL', 'routes': ['10.0.0.1/8']}),
    ('tailscale_set_policy', {'policy': '{"acls": [}'}), ('tailscale_set_policy', {'policy': '{"acls": [], "acls": [1]}'}), ('tailscale_set_policy', {'policy': '[]'}),
    ('tailscale_create_auth_key', {'target': 'one', 'tag': 'tag:server', 'expiry_seconds': 7200}),
    ('cloudflare_add_dns_record', {'zone_id': ZONE, 'type': 'A', 'name': 'x.example.com', 'content': 'no address'}),
    ('cloudflare_add_dns_record', {'zone_id': ZONE, 'type': 'A', 'name': 'x.other.com', 'content': '192.0.2.1'}),
    ('cloudflare_add_dns_record', {'zone_id': ZONE, 'type': ['A'], 'name': 'x.example.com', 'content': '192.0.2.1'}),
    ('cloudflare_update_dns_record', {'zone_id': ZONE, 'record_id': RECORD}),
    ('cloudflare_set_tunnel_config', {'account_id': ACCOUNT, 'tunnel_id': TUNNEL, 'config': {'ingress': [{'hostname': 'a.example.com', 'service': 'http://x'}]}}),
    ('cloudflare_set_tunnel_config', {'account_id': ACCOUNT, 'tunnel_id': TUNNEL, 'config': {'ingress': [{'service': 'file:///etc'}]}}),
    ('cloudflare_create_access_policy', {'account_id': ACCOUNT, 'name': 'x', 'decision': 'allow', 'include': [{'anyone': {}}]}),
    ('cloudflare_create_access_policy', {'account_id': ACCOUNT, 'name': 'x', 'decision': 'allow', 'include': [{'email': {'email': 'a@b.c', 'x': 1}}]}),
    ('cloudflare_add_access_rule', {'zone_id': ZONE, 'mode': 'block', 'target': 'ip', 'value': '10.0.0.0/8'}),
    ('cloudflare_add_firewall_rule', {'zone_id': ZONE, 'description': 'a‮b', 'expression': 'true', 'action': 'block', 'enabled': True}),
])
def test_arguments_are_checked_strictly(box, operation, args):
    box.refused('propose', 'invalid', operation=operation, args=args)
    assert box.cloud.writes == []


def test_a_request_with_a_key_in_it_is_refused(box):
    for text in ('tskey-auth-' + rnd(20), box.cloud.token):
        error = box.refused('propose', 'invalid', operation='cloudflare_add_dns_record', args={'zone_id': ZONE, 'type': 'TXT', 'name': 'x.example.com', 'content': text})
        assert text not in error


Z, A = {'zone_id': ZONE}, {'account_id': ACCOUNT}
P = {**A, 'app_id': APP}
CHANGES = [  # operation, arguments, (method, path) that is sent, a part of the summary, words in the warnings, undoable, operation of the undo request
    ('tailscale_authorize_device', {'device_id': 'n1CNTRL', 'authorized': False}, ('POST', '/device/n1CNTRL/authorized'), 'Shut the device "laptop.', '', 'yes', 'POST'),
    ('tailscale_set_device_tags', {'device_id': 'n1CNTRL', 'tags': ['tag:server']}, ('POST', '/device/n1CNTRL/tags'), 'to tag:server (now: none)', 'policy allows', 'no', None),
    ('tailscale_set_device_tags', {'device_id': 'n2CNTRL', 'tags': ['tag:web']}, ('POST', '/device/n2CNTRL/tags'), '(now: tag:server)', 'Bot Boss itself', 'yes', 'POST'),
    ('tailscale_set_device_routes', {'device_id': 'n1CNTRL', 'routes': ['0.0.0.0/0']}, ('POST', '/device/n1CNTRL/routes'), 'routes', 'exit node', 'yes', 'POST'),
    ('tailscale_set_key_expiry', {'device_id': 'n1CNTRL', 'disabled': True}, ('POST', '/device/n1CNTRL/key'), 'expiry off', 'for ever', 'yes', 'POST'),
    ('tailscale_rename_device', {'device_id': 'n2CNTRL', 'name': 'other'}, ('POST', '/device/n2CNTRL/name'), '"other.example.ts.net"', 'address of Bot Boss', 'yes', 'POST'),
    ('tailscale_expire_device', {'device_id': 'n1CNTRL'}, ('POST', '/device/n1CNTRL/expire'), 'Expire', '', 'no', None),
    ('tailscale_delete_device', {'device_id': 'n1CNTRL'}, ('DELETE', '/device/n1CNTRL'), 'Remove', '', 'no', None),
    ('tailscale_revoke_auth_key', {'key_id': 'k1CNTRL'}, ('DELETE', '/tailnet/-/keys/k1CNTRL'), '"old"', '', 'no', None),
    ('cloudflare_add_dns_record', {**Z, 'type': 'MX', 'name': 'example.com', 'content': 'mail.example.com', 'priority': 5}, ('POST', f'/zones/{ZONE}/dns_records'),
     'MX example.com', '', 'yes', 'DELETE'),
    ('cloudflare_add_dns_record', {**Z, 'type': 'CNAME', 'name': '*.example.com', 'content': 'x.cfargotunnel.com'}, ('POST', f'/zones/{ZONE}/dns_records'), '*.example.com',
     'private service', 'yes', 'DELETE'),
    ('cloudflare_update_dns_record', {**Z, 'record_id': RECORD, 'content': '192.0.2.2', 'proxied': False}, ('PATCH', f'/zones/{ZONE}/dns_records/{RECORD}'),
     'from A www.example.com -> 192.0.2.1', 'real IP address', 'yes', 'PATCH'),
    ('cloudflare_delete_dns_record', {**Z, 'record_id': RECORD}, ('DELETE', f'/zones/{ZONE}/dns_records/{RECORD}'), 'zone "example.com"', 'stops working', 'yes', 'POST'),
    ('cloudflare_add_firewall_rule', {**Z, 'description': 'x', 'expression': 'true', 'action': 'block', 'enabled': True}, ('POST', f'/zones/{ZONE}/rulesets/{SET}/rules'),
     'block every request', '', 'yes', 'DELETE'),
    ('cloudflare_update_firewall_rule', {**Z, 'rule_id': RULE, 'enabled': False}, ('PATCH', f'/zones/{ZONE}/rulesets/{SET}/rules/{RULE}'), 'switched off', 'Weakens', 'yes', 'PATCH'),
    ('cloudflare_delete_firewall_rule', {**Z, 'rule_id': RULE}, ('DELETE', f'/zones/{ZONE}/rulesets/{SET}/rules/{RULE}'), '"bad guest"', 'Weakens', 'yes', None),
    ('cloudflare_add_access_rule', {**Z, 'mode': 'whitelist', 'target': 'country', 'value': 'SE'}, ('POST', f'/zones/{ZONE}/firewall/access_rules/rules'), 'always let in',
     'skip your firewall', 'yes', 'DELETE'),
    ('cloudflare_update_access_rule', {**Z, 'rule_id': RULE, 'mode': 'challenge'}, ('PATCH', f'/zones/{ZONE}/firewall/access_rules/rules/{RULE}'), 'block -> challenge', 'Weakens',
     'yes', 'PATCH'),
    ('cloudflare_delete_access_rule', {**Z, 'rule_id': RULE}, ('DELETE', f'/zones/{ZONE}/firewall/access_rules/rules/{RULE}'), '192.0.2.9', 'Weakens', 'yes', 'POST'),
    ('cloudflare_create_tunnel', {**A, 'name': 'lab'}, ('POST', f'/accounts/{ACCOUNT}/cfd_tunnel'), 'account "Home"', '', 'yes', 'DELETE'),
    ('cloudflare_rename_tunnel', {**A, 'tunnel_id': TUNNEL, 'name': 'lab'}, ('PATCH', f'/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}'), '"home"', '', 'yes', 'PATCH'),
    ('cloudflare_set_tunnel_config', {**A, 'tunnel_id': TUNNEL, 'config': {'ingress': [{'hostname': 'nas.example.com', 'service': 'http://localhost:80',
                                                                                        'originRequest': {'noTLSVerify': True}}, {'service': 'http_status:404'}]}},
     ('PUT', f'/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}/configurations'), '"home"', 'nas.example.com -> http://localhost:80', 'yes', 'PUT'),
    ('cloudflare_delete_tunnel', {**A, 'tunnel_id': TUNNEL}, ('DELETE', f'/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}'), 'now healthy', '', 'no', None),
    ('cloudflare_create_access_app', {**A, 'name': 'NAS', 'domain': 'nas.example.com'}, ('POST', f'/accounts/{ACCOUNT}/access/apps'), 'nas.example.com', '', 'yes', 'DELETE'),
    ('cloudflare_update_access_app', {**P, 'domain': 'w.example.com'}, ('PUT', f'/accounts/{ACCOUNT}/access/apps/{APP}'), 'Its 1 policies stay', 'no longer protected', 'yes', 'PUT'),
    ('cloudflare_delete_access_app', P, ('DELETE', f'/accounts/{ACCOUNT}/access/apps/{APP}'), '"Wiki"', 'open without', 'partly', 'POST'),
    ('cloudflare_create_access_policy', {**A, 'name': 'All', 'decision': 'bypass', 'include': [{'everyone': {}}]}, ('POST', f'/accounts/{ACCOUNT}/access/policies'), '"All" (bypass)',
     'EVERYONE', 'yes', 'DELETE'),
    ('cloudflare_update_access_policy', {**P, 'policy_id': POLICY, 'require': []}, ('PUT', f'/accounts/{ACCOUNT}/access/apps/{APP}/policies/{POLICY}'), 'app "Wiki"',
     'Drops a condition', 'yes', 'PUT'),
    ('cloudflare_delete_access_policy', {**P, 'policy_id': POLICY}, ('DELETE', f'/accounts/{ACCOUNT}/access/apps/{APP}/policies/{POLICY}'), '"Me"', 'no longer sign in', 'yes', None),
    ('cloudflare_delete_worker', {**A, 'name': 'worker'}, ('DELETE', f'/accounts/{ACCOUNT}/workers/scripts/worker'), 'Worker "worker"', '', 'no', None),
    ('cloudflare_delete_pages_project', {**A, 'name': 'site'}, ('DELETE', f'/accounts/{ACCOUNT}/pages/projects/site'), 'site.pages.dev', '', 'no', None),
]


@pytest.mark.parametrize('operation, args, sent, summary, warning, undoable, undone', CHANGES, ids=[f'{i}-{c[0]}' for i, c in enumerate(CHANGES)])
def test_every_operation_sends_one_listed_request_and_its_undo_follows_the_same_rule(box, operation, args, sent, summary, warning, undoable, undone):
    card = box.propose(operation, **args)
    assert summary in card['summary'], card['summary']
    assert warning in ' '.join(card['warnings']), card['warnings']
    assert card['undoable'] == undoable and card['diff']
    dns = operation.endswith('_dns_record')  # here only the changes away from a safe state wait
    if operation == 'cloudflare_delete_dns_record':
        done = card
        assert 'digest' not in card
    else:
        assert card['status'] == 'pending' and box.cloud.writes == []
        done = box.approve(card)
    assert done['status'] == 'done', done
    assert [c[:2] for c in box.cloud.writes] == [sent]
    if undoable == 'no':
        assert box.refused('undo', 'cannot_undo', plan_id=card['id']) == card['undo_text']
    elif undone:
        undo = box.undo(card)
        assert undo['undo_of'] == card['id'] and (undo['status'], len(box.cloud.writes)) == (('done', 2) if dns else ('pending', 1))


ADDRESS = {**Z, 'type': 'A', 'name': 'new.example.com', 'content': '192.0.2.5'}
RECORD_ARGS, TUNNEL_NAME = {**Z, 'record_id': RECORD}, f'{TUNNEL}.cfargotunnel.com'
SORTED = [  # operation, arguments, what the live object has before, why it asks ('' runs at once)
    ('tailscale_rename_device', {'device_id': 'n1CNTRL', 'name': 'other'}, {}, ''),
    ('tailscale_rename_device', {'device_id': 'n1CNTRL', 'name': ORIGIN.split('//')[1].partition('.')[0]}, {}, 'access'),
    ('cloudflare_add_dns_record', ADDRESS, {}, ''),
    ('cloudflare_add_dns_record', {**Z, 'type': 'TXT', 'name': 'x.example.com', 'content': 'v=1'}, {}, ''),
    ('cloudflare_add_dns_record', {**ADDRESS, 'type': 'CNAME', 'content': TUNNEL_NAME.upper() + '.', 'proxied': True}, {}, 'access'),
    ('cloudflare_add_dns_record', {**Z, 'type': 'MX', 'name': 'example.com', 'content': 'mail.example.net', 'priority': 5}, {}, 'access'),
    ('cloudflare_add_dns_record', {**Z, 'type': 'CAA', 'name': 'example.com', 'content': '0 issue "ca.example"'}, {}, 'access'),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'content': '192.0.2.7'}, {}, ''),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'proxied': True}, {'proxied': False}, ''),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'proxied': False}, {}, 'access'),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'comment': 'new'}, {'type': 'CNAME', 'content': TUNNEL_NAME}, ''),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'name': 'b.example.com'}, {'type': 'CNAME', 'content': TUNNEL_NAME}, 'access'),
    ('cloudflare_update_dns_record', {**RECORD_ARGS, 'content': TUNNEL_NAME}, {'type': 'CNAME', 'content': 'a.example.net'}, 'access'),
    ('cloudflare_delete_dns_record', RECORD_ARGS, {'type': 'CNAME', 'content': TUNNEL_NAME}, ''),
    ('cloudflare_delete_dns_record', RECORD_ARGS, {'type': 'CAA', 'content': '0 issue "ca.example"', 'proxied': None}, 'access'),
    ('cloudflare_delete_dns_record', RECORD_ARGS, {'type': 'NS', 'content': 'ns.example.net', 'proxied': None}, 'access'),
    ('cloudflare_set_zone_setting', {**SSL, 'value': 'origin_pull'}, {}, ''),
    ('cloudflare_set_zone_setting', SSL, {}, 'access'),
    ('cloudflare_set_zone_setting', {**SSL, 'value': 'strict'}, {'value': 'something new'}, 'access'),
    ('cloudflare_delete_worker', {**A, 'name': 'worker'}, {}, 'deletion'),
    ('cloudflare_delete_pages_project', {**A, 'name': 'site'}, {}, 'deletion'),
]


@pytest.mark.smoke
@pytest.mark.parametrize('operation, args, before, asks', SORTED, ids=[f'{i}-{c[0]}' for i, c in enumerate(SORTED)])
def test_the_service_itself_sorts_what_waits_for_approval(box, operation, args, before, asks):
    path = f'/zones/{ZONE}/dns_records/{RECORD}' if 'dns' in operation else f'/zones/{ZONE}/settings/ssl'
    box.cloud.store[path] |= before
    card = box.propose(operation, **args)
    assert box.service.load(card['id'])['asks'] == asks
    assert (card['status'], len(box.cloud.writes)) == (('pending', 0) if asks else ('done', 1)), card
    if not asks:  # it is used up like an approved one
        box.refused('approve', 'used', plan_id=card['id'], digest='0' * 64)
        assert not box.service.applying.locked() and not box.service.running


def test_only_named_changes_run_without_approval(box):
    """A new operation asks until its code says otherwise."""
    assert ops.Draft({}, {}, '', '', 'yes', '').asks == ops.ACCESS
    for setting, (order, ranked) in ops.SETTINGS.items():
        box.cloud.store[f'/zones/{ZONE}/settings/{setting}'] = {'id': setting, 'value': order[-1]}
        card = box.propose('cloudflare_set_zone_setting', zone_id=ZONE, setting=setting, value=order[0])
        assert (card['status'] == 'pending') == (setting in ops.GATES), setting
        if card['status'] == 'pending':
            box.ask('decline', plan_id=card['id'])
    hsts = {'enabled': True, 'max_age': 100, 'include_subdomains': False, 'preload': False, 'nosniff': True}
    for name, old, new, status in (('0rtt', 'off', 'on', 'pending'), ('ciphers', [], ['ECDHE-RSA-AES128-GCM-SHA256'], 'pending'), ('max_upload', 100, 200, 'done'),
                                   ('security_header', {'strict_transport_security': hsts}, {'strict_transport_security': {**hsts, 'max_age': 5}}, 'pending'),
                                   ('security_header', {'strict_transport_security': hsts}, {'strict_transport_security': {**hsts, 'max_age': 500}}, 'done')):
        box.cloud.store[f'/zones/{ZONE}/settings/{name}'] = {'id': name, 'value': old}
        assert box.propose('cloudflare_set_zone_setting', zone_id=ZONE, setting=name, value=new)['status'] == status, name


def test_a_direct_change_never_waits_or_overtakes(box, monkeypatch):
    args = {'operation': 'cloudflare_update_dns_record', 'args': {**RECORD_ARGS, 'content': '192.0.2.7'}}
    with box.service.applying:
        box.refused('propose', 'busy', **args)
    assert box.service.plans() == [] and box.cloud.writes == []
    path = f'/zones/{ZONE}/dns_records/{RECORD}'
    box.cloud.answer[('PATCH', path)] = approver.cloud.Offline()
    lost = box.propose(args['operation'], **args['args'])
    assert lost['status'] == 'unknown' and 'may or may not' in lost['result']['text']
    # the state changes between planning and sending, so that it would open access now: nothing is sent
    box.cloud.answer.clear()
    box.cloud.calls.clear()
    fetch, seen = box.cloud.fetch, []

    def switching(method, host, target, *rest):
        if method == 'GET' and target.endswith(path):
            seen.append(target)
            if len(seen) == 2:
                box.cloud.store[path] |= {'type': 'CNAME', 'content': TUNNEL_NAME}
        return fetch(method, host, target, *rest)
    monkeypatch.setattr(approver.cloud, 'fetch_all', switching)
    late = box.propose(args['operation'], **args['args'])
    assert late['status'] == 'refused' and box.cloud.writes == []


def test_every_operation_is_covered_above():
    assert {c[0] for c in CHANGES} | {'tailscale_set_policy', 'tailscale_create_auth_key', 'cloudflare_set_zone_setting'} == set(ops.OPERATIONS)


def test_names_from_the_services_cannot_disguise_the_text(box):
    box.cloud.store['/device/n1CNTRL']['name'] = 'nice‮\n+ harmless\x1b[2K'
    card = box.propose('tailscale_delete_device', device_id='n1CNTRL')
    assert '\\u202e\\u000a+ harmless\\u001b' in card['summary'] and not re.search('[‮\x1b]', card['summary'] + card['diff']) and '\n' not in card['summary']


# -- undo --------------------------------------------------------------------------------------------------------------

def test_policy_undo_restores_the_exact_text_with_comments(box):
    card = box.propose('tailscale_set_policy', policy=OPEN_ACL)
    assert 'Opens new access: everyone' in card['warnings'][0] and '-    {"action": "accept", "src": ["alice@example.com"]' in card['diff']
    assert box.approve(card)['status'] == 'done' and box.cloud.policy == OPEN_ACL
    method, path, body, headers = box.cloud.writes[0]
    assert (body, headers['Content-Type'], headers['If-Match']) == (OPEN_ACL, 'application/hujson', '"v1"')
    undo = box.undo(card)
    assert 'This undoes the change of' in undo['summary'] and box.cloud.policy == OPEN_ACL
    assert box.approve(undo)['status'] == 'done' and box.cloud.policy == ACL
    box.refused('undo', 'cannot_undo', plan_id=card['id'])  # already undone
    comments = box.propose('tailscale_set_policy', policy=ACL.replace('only Alice', 'nobody else'))
    assert 'Only comments' in comments['summary'] and comments['warnings'] == []
    box.cloud.policy_problem = 'test(s) failed'
    assert 'test(s) failed' in box.refused('propose', 'invalid', operation='tailscale_set_policy', args={'policy': OPEN_ACL})


def test_undo_restores_deleted_and_changed_objects(box):
    def round_trip(operation, **args):
        card = box.propose(operation, **args)
        for one in (card, None):
            one = one or box.undo(card)
            assert one['status'] == 'done' or box.approve(one)['status'] == 'done'
        return json.loads(box.cloud.writes[-1][2] or 'null'), box.cloud.writes[-1][:2]
    body, _ = round_trip('cloudflare_update_dns_record', zone_id=ZONE, record_id=RECORD, content='192.0.2.2', comment='new')
    assert body == {'type': 'A', 'name': 'www.example.com', 'content': '192.0.2.1', 'ttl': 1, 'proxied': True, 'comment': 'web'}
    assert round_trip('cloudflare_set_zone_setting', **SSL)[0] == {'value': 'strict'}
    record = dict(box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}'])
    body, _ = round_trip('cloudflare_delete_dns_record', zone_id=ZONE, record_id=RECORD)
    assert body == {k: record[k] for k in ('type', 'name', 'content', 'ttl', 'proxied', 'comment')}
    _, sent = round_trip('cloudflare_add_access_rule', zone_id=ZONE, mode='block', target='asn', value='AS64500')
    created = [c for c in box.cloud.writes if c[0] == 'POST'][-1]
    assert sent[0] == 'DELETE' and sent[1].startswith(created[1] + '/')
    rules = box.cloud.store[FIREWALL]['rules']
    before = json.dumps(rules)
    _, sent = round_trip('cloudflare_add_firewall_rule', zone_id=ZONE, description='n', expression='true', action='log', enabled=True)
    assert sent[0] == 'DELETE' and sent[1].startswith(f'/zones/{ZONE}/rulesets/{SET}/rules/') and json.dumps(rules) == before
    round_trip('cloudflare_update_firewall_rule', zone_id=ZONE, rule_id=RULE, action='log')
    card = box.propose('cloudflare_delete_firewall_rule', zone_id=ZONE, rule_id=RULE)
    assert box.approve(card)['status'] == 'done'
    assert len(rules) == 1
    assert box.approve(box.undo(card))['status'] == 'done'
    body = json.loads(box.cloud.writes[-1][2])
    assert body['position'] == {'index': 2} and body['action_parameters'] == {'response': {'status_code': 403}} and body['description'] == 'bad guest'
    card = box.propose('cloudflare_delete_access_app', account_id=ACCOUNT, app_id=APP)
    assert 'new id and audience tag' in card['undo_text'] and box.approve(card)['status'] == 'done'
    assert box.approve(box.undo(card))['status'] == 'done'
    body = json.loads(box.cloud.writes[-1][2])
    assert body['domain'] == 'wiki.example.com' and body['policies'][0]['include'] == [{'email': {'email': 'me@example.com'}}]


def test_the_way_back_is_saved_root_only_before_writing(box):
    card, seen = box.propose('cloudflare_set_zone_setting', **SSL), []
    original = box.cloud.fetch

    def look(method, *args):
        if method == 'PATCH':
            file = box.paths.plans / f'{card["id"]}.undo'
            seen.append((json.loads(file.read_text())['inverse']['args']['value'], file.stat().st_mode & 0o777))
        return original(method, *args)
    approver.cloud.fetch_all = look
    box.approve(card)
    assert seen == [('strict', 0o600)]
    assert '"inverse"' not in json.dumps(box.ask('card', plan_id=card['id'])) and '"previous"' not in json.dumps(box.ask('list'))
    assert box.paths.plans.stat().st_mode & 0o777 == 0o700


# -- joining a VM ------------------------------------------------------------------------------------------------------

JOIN = {'target': 'one', 'tag': 'tag:server', 'expiry_seconds': 300}


def test_a_new_auth_key_goes_only_into_the_vm(box):
    assert 'target-add one' in box.refused('propose', 'unknown_target', operation='tailscale_create_auth_key', args=JOIN)
    approver.add_target(box.paths, 'one', 'vm-one', box.vm, lambda _: None)
    with pytest.raises(SystemExit):
        approver.add_target(box.paths, 'two', 'no-such-vm', box.vm)
    card = box.propose('tailscale_create_auth_key', **JOIN)
    assert 'vm-one' in card['summary'] and 'shows it to nobody' in card['summary'] and box.cloud.auth_keys == []
    done = box.approve(card)
    key = box.cloud.auth_keys[0]
    assert done['status'] == 'done' and set(done['result']['key']) == {'id', 'tag', 'expires', 'target', 'outcome'} and done['result']['key']['outcome'] == 'joined'
    sent = json.loads(box.cloud.writes[0][2])
    assert sent['expirySeconds'] == 300 and sent['capabilities']['devices']['create'] == {'reusable': False, 'ephemeral': False, 'preauthorized': True, 'tags': ['tag:server']}
    script = [c for c in box.vm.commands if c['arguments'].get('arg', [0, 0])[1] == approver.Guests.JOIN]
    assert len(script) == 1 and key not in json.dumps([script[0]['arguments']['arg'], script[0]['arguments']['path']])  # not in the guest's argv
    assert approver.base64.b64decode(script[0]['arguments']['input-data']).decode() == key  # only as input
    assert key not in box.everything_written()
    assert box.refused('propose', 'target_joined', operation='tailscale_create_auth_key', args=JOIN).endswith('No key was created.')
    assert len(box.cloud.auth_keys) == 1


def test_a_failed_join_revokes_the_key(box):
    approver.add_target(box.paths, 'one', 'vm-one', box.vm, lambda _: None)
    box.vm.join = 1
    done = box.approve(box.propose('tailscale_create_auth_key', **JOIN))
    key_id = done['result']['key']['id']
    assert done['status'] == 'failed' and done['result']['key']['revoked'] is True and 'was revoked' in done['result']['text']
    assert [c[:2] for c in box.cloud.writes] == [('POST', '/tailnet/-/keys'), ('DELETE', f'/tailnet/-/keys/{key_id}')]
    original = box.cloud.fetch

    def broken(method, *args):
        if method == 'DELETE':
            raise approver.cloud.Offline()
        return original(method, *args)
    approver.cloud.fetch_all = broken
    done = box.approve(box.propose('tailscale_create_auth_key', **JOIN))
    assert done['status'] == 'failed' and done['result']['key']['revoked'] is False and 'could NOT be revoked' in done['result']['text']
    assert not [k for k in box.cloud.auth_keys if k in box.everything_written()]


def test_no_key_is_created_for_a_target_that_cannot_join(box):
    approver.add_target(box.paths, 'one', 'vm-one', box.vm, lambda _: None)
    card = box.propose('tailscale_create_auth_key', **JOIN)
    for state, code in ((None, 'target_missing'), ('down', 'target_stopped'), ('Running', 'target_joined'), ('Stopped', 'target_joined')):
        box.vm.state = state
        box.refused('propose', code, operation='tailscale_create_auth_key', args=JOIN)
    assert box.approve(card)['result']['code'] == 'target_joined'  # joined since the card was made
    box.vm.state, box.vm.down = 'NeedsLogin', True
    box.refused('propose', 'target_unreachable', operation='tailscale_create_auth_key', args=JOIN)
    box.refused('propose', 'invalid', operation='tailscale_create_auth_key', args={**JOIN, 'tag': 'tag:unknown'})
    approver.remove_target(box.paths, 'one', lambda _: None)
    box.refused('propose', 'unknown_target', operation='tailscale_create_auth_key', args=JOIN)
    assert box.cloud.auth_keys == [] and box.cloud.writes == []


def test_a_stop_while_joining_names_the_key_after_restart(box, monkeypatch):
    approver.add_target(box.paths, 'one', 'vm-one', box.vm, lambda _: None)
    card = box.propose('tailscale_create_auth_key', **JOIN)

    class PowerCut(BaseException):
        pass
    monkeypatch.setattr(approver.Guests, 'join', lambda *_: (_ for _ in ()).throw(PowerCut()))
    with pytest.raises(PowerCut):
        box.approve(card)
    box.start()
    shown = box.ask('card', plan_id=card['id'])['result']
    key_id = next(p.rsplit('/', 1)[1] for p in box.cloud.store if p.startswith('/tailnet/-/keys/') and p[-8:] not in ('/k1CNTRL', '/k2CNTRL'))
    assert shown['status'] == 'unknown' and key_id in shown['result']['text'] and box.cloud.auth_keys[0] not in box.everything_written()


# -- secrets -----------------------------------------------------------------------------------------------------------

def test_keys_and_bearer_tokens_are_masked_even_when_echoed(box):
    a = f'/accounts/{ACCOUNT}'
    plain = 'plain-' + rnd(20)
    box.cloud.answer[('GET', f'{a}/cfd_tunnel')] = (200, {'success': True, 'result': [{'name': box.cloud.token, 'tunnel_secret': plain, 'x': f'Bearer {box.cloud.token}'}]})
    box.cloud.answer[('GET', f'{a}/pages/projects/x')] = (200, {'success': True, 'result': {'env_vars': {'DB': {'type': 'plain_text', 'value': plain}}, 'api_key': plain}})
    box.cloud.answer[('GET', '/tailnet/-/devices')] = (200, {'secret': plain, 'devices': [{'name': 'tskey-auth-' + rnd(20)}]})
    for service, path in (('cloudflare', f'{a}/cfd_tunnel'), ('cloudflare', f'{a}/pages/projects/x'), ('tailscale', '/tailnet/-/devices')):
        assert '***' in json.dumps(box.ask('call', service=service, method='GET', path=path)['result'])

    class Echo(dict):
        def get(self, key, default=None):
            return (400, {'message': f'bad request by {box.cloud.bearers[-1]} {box.cloud.secret}'}) if key == ('GET', '/device/n1CNTRL') else default
    box.cloud.answer = Echo()
    assert '***' in box.refused('propose', 'service_error', operation='tailscale_delete_device', args={'device_id': 'n1CNTRL'})
    box.cloud.answer = {}
    box.cloud.store[f'/zones/{ZONE}/dns_records/{RECORD}'] |= {'type': 'TXT', 'content': f'key={box.cloud.token}', 'proxied': False}
    card = box.propose('cloudflare_delete_dns_record', zone_id=ZONE, record_id=RECORD)
    assert 'key=***' in card['summary'] and any('shown as ***' in w for w in card['warnings'])
    box.ask('call', service='cloudflare', method='GET', path='/zones/' + '9' * 32)
    text, replies = box.everything_written(), json.dumps(box.replies)
    assert plain not in text and box.cloud.token not in replies and not [s for s in (box.cloud.secret, *box.cloud.bearers) if s in text]
    assert box.cloud.bearers and (box.paths.log.stat().st_mode & 0o777) == 0o600
    for name in ('cloudflare.json', 'tailscale.json'):  # used where they are
        assert (box.paths.store / name).is_file()


def test_no_error_detail_of_a_crash_and_no_process_argument_leaks(box, monkeypatch):
    def crash(*_, **__):
        raise RuntimeError(box.cloud.token)
    monkeypatch.setattr(ops.Planner, 'zone', crash)
    assert box.refused('propose', 'internal', operation='cloudflare_set_zone_setting', args=SSL) == 'Internal error (RuntimeError).'
    source = (ROOT / 'scripts/cloud_approver.py').read_text() + (ROOT / 'scripts/cloud_operations.py').read_text()
    assert 'shell=True' not in source and 'os.system' not in source and 'environ' not in source
    assert 'virsh' not in re.sub(r'virsh list shows', '', source)


def test_the_log_is_bounded_and_has_no_bodies(box, monkeypatch):
    card = box.propose('cloudflare_add_dns_record', zone_id=ZONE, type='MX', name='t.example.com', content='special.example.net', priority=1)
    box.approve(card)
    box.undo(card)
    lines = [json.loads(line) for line in box.paths.log.read_text().splitlines()]
    assert [e['event'] for e in lines if e['event'] != 'call'] == ['proposed', 'approved', 'result', 'proposed', 'started', 'result']
    assert [e['asks'] for e in lines if e['event'] == 'proposed'] == ['access', '']
    assert 'special.example' not in box.paths.log.read_text() and lines[-1]['status'] == 'done'
    monkeypatch.setattr(approver, 'MAX_LOG', 2000)
    for _ in range(60):
        box.ask('card', plan_id='x')
        box.ask('decline', plan_id='x')
    assert sum(p.stat().st_size for p in box.paths.log.parent.iterdir()) <= 4000


# -- install -----------------------------------------------------------------------------------------------------------

def test_install_upgrade_and_uninstall_in_a_temporary_root(tmp_path):
    root, out = tmp_path / 'root', []
    paths = approver.Paths(root)
    old = root / 'usr/local/lib/linko-cloud'
    old.mkdir(parents=True)
    (old / 'linko_cloud.py').write_text('# the installed key tool\n')
    wrapper = root / 'usr/local/sbin/linko-cloudflare'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('# the installed wrapper\n')

    def run(*args):
        done = subprocess.run([sys.executable, str(ROOT / 'scripts/cloud_approver.py'), '--root', str(root), *args], capture_output=True, text=True, timeout=60)
        out.append(done.stdout + done.stderr)
        return done.returncode
    assert run('install') and 'needs --origin' in out[-1]
    for bad in ('http://main.example.ts.net', 'https://main.example.ts.net/path', 'https://127.0.0.1:1', 'https://localhost'):
        assert run('install', '--origin', bad)
    assert not paths.lib.exists()
    assert run('install', '--origin', ORIGIN) == 0 and ORIGIN in out[-1]
    installed = {p.name for p in paths.lib.iterdir()}
    assert installed == {*approver.SOURCES, 'manifest.json'}
    manifest = json.loads(paths.manifest.read_text())
    for source, digest in manifest['files'].items():
        assert hashlib.sha256((ROOT / source).read_bytes()).hexdigest() == digest
    assert (paths.lib.stat().st_mode & 0o777, paths.manifest.stat().st_mode & 0o777) == (0o755, 0o644)  # the app compares it for "outdated"
    assert {p.stat().st_mode & 0o777 for p in (paths.config_dir, paths.state, paths.store)} == {0o700} and paths.config.stat().st_mode & 0o777 == 0o600
    assert json.loads(paths.config.read_text()) | {'user': '', 'uid': 0} == {'user': '', 'uid': 0, 'origin': ORIGIN, 'checkout': str(ROOT)}
    assert (old / 'linko_cloud.py').read_bytes() == (ROOT / 'scripts/linko_cloud.py').read_bytes() and (old / 'test_linko_cloud.py').is_file()
    backup = [p for p in paths.backup.rglob('linko_cloud.py')]
    assert [p.read_text() for p in backup] == ['# the installed key tool\n']
    assert wrapper.read_text() == '# the installed wrapper\n' and 'api tailscale "$@"' in (wrapper.parent / 'linko-tailscale').read_text()
    assert not list(paths.store.iterdir())
    assert run('install') == 0 and 'Already up to date' in out[-1]
    # the installed copy runs alone: no checkout, no virtual environment, isolated system python
    alone = subprocess.run(['/usr/bin/python3', '-I', str(paths.lib / 'cloud_approver.py'), '--root', str(root), 'status'], capture_output=True, text=True, timeout=60, cwd='/')
    assert alone.returncode == 0 and ORIGIN in alone.stdout and 'CHANGED' not in alone.stdout, alone.stderr
    tool = subprocess.run(['/usr/bin/python3', '-I', str(old / 'test_linko_cloud.py')], capture_output=True, text=True, timeout=60, cwd='/')
    assert tool.returncode == 0, tool.stderr[-2000:]
    (paths.lib / 'risk.py').write_text('# old version\n')
    paths.targets.write_text('{}')
    assert run('install', '--origin', ORIGIN + '/') == 0 and 'were saved in' in out[-1] and paths.targets.exists()
    (paths.store / 'cloudflare.json').write_text('{}')
    assert run('uninstall') == 0 and not paths.lib.exists() and not paths.unit.exists() and not paths.command.exists() and paths.targets.exists()
    assert run('uninstall', '--purge') == 0 and not paths.config_dir.exists() and not paths.state.exists()
    assert (paths.store / 'cloudflare.json').exists() and (old / 'linko_cloud.py').exists()


@pytest.mark.parametrize('was', ['absent', 'enrolled', 'required'])
def test_an_upgrade_removes_the_passkey_files_and_keeps_everything_else(box, was):
    """Over a version with passkeys, whatever their state: only its files go, after a backup."""
    paths = box.paths
    done = box.propose('cloudflare_set_zone_setting', **SSL)
    box.approve(done)
    waiting = box.propose('cloudflare_delete_access_rule', zone_id=ZONE, rule_id=RULE)
    claim = paths.plans / f'{done["id"]}.claim'
    paths.targets.write_text(json.dumps({'vm': {'domain': 'vm-one', 'uuid': 'u'}}))
    config = json.loads(paths.config.read_text())
    paths.config.write_text(json.dumps({k: v for k, v in config.items() if k != 'checkout'} | {'rp_id': HOST}))
    manifest = json.loads(paths.manifest.read_text())
    paths.manifest.write_text(json.dumps(manifest | {'files': manifest['files'] | {'scripts/cloud_webauthn.py': '0' * 64}}))
    [unit.unlink() for unit in paths.update_units]
    left = {paths.lib / 'cloud_webauthn.py': '# old'}
    if was != 'absent':
        claim.write_text(json.dumps(json.loads(claim.read_text()) | {'method': 'passkey', 'passkey': 'ab cd'}))
        left |= {paths.config_dir / 'passkeys.json': '[{"id": "x"}]', paths.state / 'counters.json': '{}', paths.state / 'enrol.json': '{}',
                 paths.state / 'enrol-candidate.json': '{}', paths.state / 'require-passkey.json': json.dumps({'require_passkey': was == 'required'})}
    for path, text in left.items():
        path.write_text(text)
    kept = [paths.targets, paths.log, *paths.store.iterdir(), *paths.plans.iterdir()]
    before = {p: p.read_bytes() for p in kept}
    approver.install(paths, output=lambda *_: None)
    assert not [p for p in left if p.exists()] and {p.name for p in paths.lib.iterdir()} == {*approver.SOURCES, 'manifest.json'}
    assert all(unit.exists() for unit in paths.update_units)
    saved = max(paths.backup.iterdir())
    assert {p: (saved / str(p).lstrip('/')).read_text() for p in left} == left
    assert {p: p.read_bytes() for p in kept} == before and json.loads(paths.config.read_text()) == config
    box.start()
    assert box.ask('card', plan_id=done['id'])['result']['status'] == 'done' and box.approve(waiting)['status'] == 'done'
    assert box.undo(done)['status'] == 'done'
    assert approver.install(paths, output=lambda *_: None) == []


def test_the_unit_is_narrow_and_the_service_starts_alone():
    unit = approver.UNIT_TEXT
    for line in ('NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=tmpfs', 'BindReadOnlyPaths=/root/linko-cloud-keys', 'CapabilityBoundingSet=CAP_CHOWN', 'LimitCORE=0',
                 'ExecStart=/usr/bin/python3 -I /usr/local/lib/linko-cloud-approver/cloud_approver.py serve'):
        assert f'\n{line}\n' in unit
    assert 'ReadWritePaths' not in unit and 'Environment' not in unit
    done = subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, "."); from scripts import cloud_approver as c; c.harden(); '
                           'import resource, ctypes; print(resource.getrlimit(resource.RLIMIT_CORE), ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))'],
                          capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert done.stdout.strip() == '(0, 0) 0', done.stderr


def test_serve_answers_and_stops_cleanly(box, tmp_path, short):
    # the installed copy as its own process, reached over its real socket
    (short / 'r').symlink_to(tmp_path / 'root')
    process = subprocess.Popen(['/usr/bin/python3', '-I', str(box.paths.lib / 'cloud_approver.py'), '--root', str(short / 'r'), 'serve'], stderr=subprocess.PIPE, text=True, cwd='/')
    try:
        assert 'ready' in process.stderr.readline()
        reply = talk(approver.Paths(short / 'r').socket, b'{"action": "status", "args": {}}\n')
        assert reply['ok'], reply
        assert reply['result']['keys'] == {'cloudflare': True, 'tailscale': True}
        assert Path(f'/proc/{process.pid}/cmdline').read_text().count(box.cloud.token) == 0
        process.terminate()
        assert process.wait(20) == 0
    finally:
        process.kill()
        process.stderr.close()
