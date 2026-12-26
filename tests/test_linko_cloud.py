#!/usr/bin/python3 -I
"""Offline tests with runtime-generated fake keys and mocked Cloudflare/Tailscale answers. Run as any user:
   python3 -I /usr/local/lib/linko-cloud/test_linko_cloud.py
The source is tests/test_linko_cloud.py in the Bot Boss repository; scripts/cloud_approver.py installs it."""
import importlib.util
import json
import os
import re
import secrets
import shutil
import string
import sys
import tempfile
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(HERE, 'linko_cloud.py')):  # in the repository, not installed beside the program
    HERE = os.path.join(os.path.dirname(HERE), 'scripts')
sys.dont_write_bytecode = True
ALNUM = string.ascii_letters + string.digits
ZONE, ACCOUNT = 'a' * 32, 'b' * 32
ALL = ['zone', 'dns', 'settings', 'ssl', 'firewall', 'account', 'tunnel', 'access', 'workers', 'pages']
SCOPES = 'policy_file devices:core auth_keys'
AREA = (('dns_records', 'dns'), ('/settings', 'settings'), ('certificate_packs', 'ssl'), ('access_rules', 'firewall'),
        ('cfd_tunnel', 'tunnel'), ('access/apps', 'access'), ('workers/scripts', 'workers'), ('pages/projects', 'pages'))


def rnd(size, letters=ALNUM):
    return ''.join(secrets.choice(letters) for _ in range(size))


def pair():
    client = 'k' + rnd(11) + 'CNTRL'
    return client, f'tskey-client-{client}-{rnd(32)}'


class Fake:
    """Both services. cf: token -> permissions; ts: (id, secret) -> scope text."""

    def __init__(self, module):
        self.m, self.cf, self.ts, self.bearers, self.calls, self.down = module, {}, {}, {}, [], set()
        self.records, self.workers, self.tag_ok, self.report, self.state = [], [], True, True, 'active'
        self.policy, self.disabled = {'tagOwners': {'tag:sysadmin': []}}, set()

    def token(self, *without):
        value = rnd(40)
        self.cf[value] = [p for p in ALL if p not in without]
        return value

    def oauth(self, scope=SCOPES):
        value = pair()
        self.ts[value] = scope
        return value

    def fetch(self, method, host, path, headers, body=None):
        self.calls.append((method, host, path, body))
        if host in self.down:
            raise self.m.Offline()
        reply = (self.cloudflare if host == self.m.CF else self.tailscale)(method, path, headers, body)
        return reply[0], json.dumps(reply[1]).encode()

    def cloudflare(self, method, path, headers, body):
        def ok(result):
            return 200, {'success': True, 'errors': [], 'result': result}

        def deny(status=403, text='Authentication error'):
            return status, {'success': False, 'errors': [{'code': 10000, 'message': text}], 'result': None}
        assert path.startswith('/client/v4/')
        path, rights = path[10:], self.cf.get(headers['Authorization'][7:])
        if rights is None:
            return deny(401)
        bare = path.partition('?')[0]
        if bare.endswith('/tokens/verify'):
            owned = 'owned' in rights
            return ok({'id': 'c' * 32, 'status': self.state}) if owned == bare.startswith('/accounts') else deny(401)
        if bare == '/user/tokens':
            return ok([]) if 'api-tokens' in rights else deny()
        if bare == '/zones':
            return ok([{'id': ZONE, 'name': 'example.com', 'status': 'active'}] if 'zone' in rights else [])
        if bare == '/accounts':
            return ok([{'id': ACCOUNT, 'name': 'Fake'}] if 'account' in rights else [])
        if bare == f'/zones/{ZONE}':
            return ok({'id': ZONE, 'name': 'example.com'})
        area = next((a for part, a in AREA if part in bare), None)
        if area in self.disabled:
            return deny(403, 'access.api.error.not_enabled: Access is not enabled')
        if area and area not in rights:
            return deny()
        if method == 'GET' and area == 'dns':
            wanted = urllib.parse.parse_qs(path.partition('?')[2]).get('name', [None])[0]
            return ok([r for r in self.records if wanted in (None, r['name'])])
        if method == 'GET' and area == 'workers':
            return ok([{'id': w} for w in self.workers])
        if method == 'GET' and '/settings/' in bare:
            return ok({'id': 'brotli', 'value': 'off'})
        if method == 'GET' and area == 'tunnel':
            return ok([{'name': 't', 'tunnel_secret': 'visible-' + rnd(8), 'echo': headers['Authorization']}])
        return ok([] if method == 'GET' else {'id': 'd' * 32})

    def tailscale(self, method, path, headers, body):
        if path == '/api/v2/oauth/token':
            form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
            scope = self.ts.get((form['client_id'], form['client_secret']))
            if scope is None:
                return 401, {'message': 'invalid client'}
            if 'tags' in form and not (form['tags'] == 'tag:sysadmin' and self.tag_ok):
                return 400, {'message': 'requested tags are invalid'}
            bearer = 'tskey-api-' + rnd(24)
            self.bearers[bearer] = scope.split()
            return 200, {'access_token': bearer, 'expires_in': 3600, **({'scope': scope} if self.report else {})}
        have = self.bearers.get(headers['Authorization'][7:])
        if have is None:
            return 401, {'message': 'bad token'}
        have = {s.removesuffix(':read') for s in have}
        if path.endswith('/devices'):
            return (200, {'devices': [{'name': 'x', 'tags': ['tag:sysadmin']}, {'name': 'y'}]}) if 'devices:core' in have else (403, {})
        if path.endswith('/acl') or '/acl/' in path:
            return (200, self.policy) if 'policy_file' in have else (403, {})
        return 200, {'key': 'tskey-auth-' + rnd(20)}


class Case(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='linko-cloud-test-')
        self.addCleanup(shutil.rmtree, self.root)
        spec = importlib.util.spec_from_file_location('linko_cloud', os.path.join(HERE, 'linko_cloud.py'))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m.STORE, self.m.LOG = os.path.join(self.root, 'keys'), os.path.join(self.root, 'log')
        self.f = Fake(self.m)
        self.m.fetch = self.f.fetch

    def run_all(self, cf='', ts=('', '')):
        report = self.m.process({'cf': cf, 'ts_id': ts[0], 'ts_secret': ts[1]})
        for value in (cf, *ts, *self.f.bearers):
            if value:
                self.assertNotIn(value, json.dumps(report))
        return {k: '\n'.join(v) for k, v in report.items()}

    def kept(self):
        return self.m.saved('cloudflare'), self.m.saved('tailscale')

    def api(self, service, *argv, body=None):
        return self.m.api(service, argv, json.dumps(body).encode() if body is not None else None)

    def refused(self, service, *argv, body=None, sent=0):
        before = len(self.f.calls)
        with self.assertRaises(self.m.Refused) as caught:
            self.api(service, *argv, body=body)
        self.assertEqual([c for c in self.f.calls[before:] if c[0] != 'GET' and 'oauth' not in c[2]], [])
        if not sent:
            self.assertEqual(len(self.f.calls), before)
        return str(caught.exception)

    # --- entering ---
    def test_success(self):
        token, oauth = self.f.token(), self.f.oauth()
        r = self.run_all(token, oauth)
        for service in ('cloudflare', 'tailscale'):
            self.assertIn('SAVED on Main', r[service])
            self.assertNotRegex(r[service], 'WARNING|NOT SAVED')
            self.assertIn('Not provable without changing', r[service])
        self.assertIn('Firewall Services, Cloudflare Tunnel, Access: Apps and Policies, Workers Scripts, Cloudflare Pages. OK', r['cloudflare'])
        self.assertIn('policy_file', r['tailscale'])
        self.assertIn('may be used by this OAuth client. OK', r['tailscale'])
        self.assertEqual(self.kept(), ({'token': token}, {'id': oauth[0], 'secret': oauth[1]}))
        self.assertEqual(os.stat(self.m.STORE).st_mode & 0o777, 0o700)
        for name in os.listdir(self.m.STORE):
            self.assertEqual(os.stat(os.path.join(self.m.STORE, name)).st_mode & 0o777, 0o600)
        # validation is read-only: only GET, and the login exchange
        self.assertTrue(all(m == 'GET' or p == '/api/v2/oauth/token' for m, _, p, _ in self.f.calls))
        for method, _, path, _ in self.f.calls:  # nothing secret in an address
            for value in (token, *oauth):
                self.assertNotIn(value, path)
        shown = json.dumps(self.m.check())
        self.assertNotRegex(shown, 'PROBLEM|WARNING')
        for value in (token, *oauth):
            self.assertNotIn(value, shown)

    def test_skip_each(self):
        oauth, token = self.f.oauth(), self.f.token()
        r = self.run_all(ts=oauth)
        self.assertIn('Skipped', r['cloudflare'])
        self.assertIsNone(self.kept()[0])
        r = self.run_all(token)
        self.assertIn('Skipped', r['tailscale'])
        self.assertEqual(self.kept(), ({'token': token}, {'id': oauth[0], 'secret': oauth[1]}))

    def test_half_pair(self):
        oauth = self.f.oauth()
        for ts, word in (((oauth[0], ''), 'secret is missing'), (('', oauth[1]), 'ID is missing')):
            self.assertIn(word, self.run_all(ts=ts)['tailscale'])
        self.assertEqual((self.kept(), self.f.calls), ((None, None), []))

    def test_invalid_keeps_working(self):
        token, oauth = self.f.token(), self.f.oauth()
        self.run_all(token, oauth)
        before = self.kept()
        r = self.run_all(rnd(40), pair())
        self.assertIn('does not accept', r['cloudflare'])
        self.assertIn('does not accept', r['tailscale'])
        self.assertIn('unchanged', r['cloudflare'])
        self.f.state = 'expired'
        self.assertIn('is expired', self.run_all(self.f.token())['cloudflare'])
        self.assertIn('not a complete', self.run_all('short x')['cloudflare'])
        self.assertEqual(self.kept(), before)

    def test_wrong_type(self):
        oauth, other = self.f.oauth(), self.f.oauth()
        for value, word in ((rnd(37, '0123456789abcdef'), 'Global API Key'), ('cfk_' + rnd(40), 'Global API Key'), ('v1.0-' + rnd(60), 'Origin CA'),
                            (oauth[1], 'Tailscale key')):
            self.assertIn(word, self.run_all(value)['cloudflare'])
        for ts, word in (((oauth[0], 'tskey-api-' + rnd(30)), 'API access token'), ((oauth[0], 'tskey-auth-' + rnd(30)), 'auth key'),
                         ((oauth[1], oauth[0]), 'swapped'), ((oauth[0], other[1]), 'different OAuth clients'), ((oauth[0], rnd(40)), 'OAuth client')):
            self.assertIn(word, self.run_all(ts=ts)['tailscale'])
        self.assertEqual((self.kept(), self.f.calls), ((None, None), []))  # refused before anything was sent

    def test_missing_scope(self):
        self.assertIn('Zone > Read', self.run_all(self.f.token('zone'))['cloudflare'])
        self.assertIn('Zone > DNS > Edit', self.run_all(self.f.token('dns'))['cloudflare'])
        for scope, word in (('policy_file auth_keys', 'read devices'), ('devices:core auth_keys', 'access policy')):
            self.assertIn(word, self.run_all(ts=self.f.oauth(scope))['tailscale'])
        self.assertEqual(self.kept(), (None, None))
        r = self.run_all(self.f.token('pages', 'ssl'), self.f.oauth('policy_file:read devices:core'))
        self.assertIn('WARNING: missing permission: SSL and Certificates, Cloudflare Pages', r['cloudflare'])
        self.assertIn('not in that list for: Policy File, Auth Keys', r['tailscale'])
        self.assertIn('Account Settings > Read', self.run_all(self.f.token('account'))['cloudflare'])

    def test_other_notes(self):
        token = self.f.token()
        self.f.cf[token] += ['api-tokens']
        self.f.disabled = {'access'}
        self.f.tag_ok, self.f.report, self.f.policy = False, False, {'acls': []}
        r = self.run_all(token, self.f.oauth())
        self.assertIn('manage API tokens', r['cloudflare'])
        self.assertIn('Could not be tested (perhaps not switched on in the account): Access', r['cloudflare'])
        self.assertIn('did not report', r['tailscale'])
        self.assertIn('does not define tag:sysadmin', r['tailscale'])
        self.assertIn('refused it', r['tailscale'])
        owned = self.f.token()
        self.f.cf[owned] += ['owned']
        self.assertIn('SAVED', self.run_all(owned)['cloudflare'])  # a token owned by the account

    def test_offline(self):
        token, oauth = self.f.token(), self.f.oauth()
        self.run_all(token, oauth)
        before, self.f.down = self.kept(), {self.m.CF}
        r = self.run_all(self.f.token(), self.f.oauth())
        self.assertIn('could not be reached', r['cloudflare'])
        self.assertIn('SAVED on Main', r['tailscale'])  # one service in trouble does not block the other
        self.assertEqual(self.kept()[0], before[0])
        self.assertEqual(self.m.saved('tailscale').keys(), before[1].keys())
        previous = json.load(open(os.path.join(self.m.STORE, 'tailscale.json.previous')))
        self.assertEqual(previous, before[1])
        self.assertFalse([n for n in os.listdir(self.m.STORE) if n.startswith('.new-')])

    def test_real_network_error(self):
        spec = importlib.util.spec_from_file_location('fresh', os.path.join(HERE, 'linko_cloud.py'))
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)

        class Broken:
            def __init__(self, *a, **k): pass
            def request(self, *a, **k): raise OSError('no route')
            def close(self): pass
        fresh.http = type('x', (), {'client': type('y', (), {'HTTPSConnection': Broken, 'HTTPException': Exception})})
        self.assertIn('could not be reached', fresh.judge_cloudflare(rnd(40))['lines'][-1])
        self.assertIn('could not be reached', fresh.judge_tailscale(*pair())['lines'][-1])

    # --- calls for host jobs ---
    def test_api_read(self):
        self.assertIn('No Cloudflare key', self.refused('cloudflare', 'GET', '/zones'))
        token, oauth = self.f.token(), self.f.oauth()
        self.run_all(token, oauth)
        code, text, note = self.api('cloudflare', 'GET', f'/accounts/{ACCOUNT}/cfd_tunnel?per_page=5')
        self.assertEqual((code, note), (0, 'HTTP 200'))
        self.assertNotIn('visible-', text)
        self.assertNotIn(token, text)  # even when the service echoes it
        code, text, _ = self.api('tailscale', 'GET', '/tailnet/-/devices')
        self.assertIn('tag:sysadmin', text)
        self.assertNotIn('tskey-auth-', re.sub(r'\*\*\*', '', self.api('tailscale', 'GET', '/tailnet/-/keys')[1]))
        self.assertEqual(self.api('tailscale', 'POST', '/tailnet/-/acl/validate', body={'acls': []})[0], 0)
        log = open(self.m.LOG).read()
        for value in (token, *oauth, *self.f.bearers):
            self.assertNotIn(value, log)
        self.assertIn('cloudflare GET /accounts/', log)
        self.assertEqual(os.stat(self.m.LOG).st_mode & 0o777, 0o600)
        self.f.down = {self.m.TS}
        with self.assertRaises(self.m.Offline):
            self.api('tailscale', 'GET', '/tailnet/-/devices')

    def test_api_refuses_access_changes(self):
        self.run_all(self.f.token(), self.f.oauth())
        z, a = f'/zones/{ZONE}', f'/accounts/{ACCOUNT}'
        for method, path in (('POST', f'{a}/access/apps'), ('PUT', f'{a}/access/apps/x/policies/y'), ('POST', f'{a}/cfd_tunnel'),
                             ('PUT', f'{a}/cfd_tunnel/x/configurations'), ('POST', f'{z}/firewall/access_rules/rules'),
                             ('PATCH', f'{z}/settings/ssl'), ('PATCH', f'{z}/settings/security_level'), ('PATCH', f'{z}/settings'),
                             ('PATCH', f'{z}/dns_records/{"e" * 32}'), ('PUT', f'{z}/rulesets/phases/x/entrypoint'),
                             ('DELETE', f'{z}/dns_records/{"e" * 32}'), ('DELETE', z), ('POST', '/user/tokens'), ('POST', '/graphql')):
            self.assertIn('ask for it in Bot Boss', self.refused('cloudflare', '--change', method, path, body={}))
        for method, path in (('POST', '/tailnet/-/acl'), ('POST', '/tailnet/-/keys'), ('POST', '/device/1/authorized'), ('POST', '/device/1/tags'),
                             ('POST', '/device/1/routes'), ('POST', '/device/1/key'), ('DELETE', '/device/1'), ('POST', '/device/1/name')):
            self.assertIn('ask for it in Bot Boss', self.refused('tailscale', '--change', method, path, body={}))
        self.assertIn('secret', self.refused('cloudflare', 'GET', f'{a}/cfd_tunnel/x/token'))
        self.assertIn('secret', self.refused('cloudflare', 'GET', f'{a}/cfd_tunnel/x/token?a=b'))
        for path in ('https://evil.example/', '//evil.example/x', '/zones/../user', '/zones/%2e%2e/user', '/zones/', '/a\r\nX: y', '/zones#x', 'zones',
                     f'{a}/cfd_tunnel/x/token/', '/zones/./x'):
            self.assertIn('PATH', self.refused('cloudflare', 'GET', path))
        self.assertIn('Add --change', self.refused('cloudflare', 'POST', f'{z}/purge_cache', body={}))

    def test_api_ordinary_changes(self):
        self.run_all(self.f.token(), self.f.oauth())
        dns, a = f'/zones/{ZONE}/dns_records', f'/accounts/{ACCOUNT}'
        new = {'type': 'A', 'name': 'new.example.com', 'content': '192.0.2.1'}
        self.assertEqual(self.api('cloudflare', '--change', 'POST', dns, body=new)[0], 0)
        self.assertEqual(json.loads(self.f.calls[-1][3]), new)
        self.f.records = [new, {'type': 'TXT', 'name': 't.example.com'}]
        self.assertEqual(self.api('cloudflare', '--change', 'POST', dns, body=new | {'type': 'TXT', 'name': 'T.example.com'})[0], 0)
        for change in ({}, {'type': 'TXT'}, {'name': 'NEW.example.com'}, {'name': 'new'}, {'name': '*.example.com'}, {'name': 'x.other.com'}, {'type': 'NS'},
                       {'name': 'q.example.com', 'type': 'CNAME', 'content': 'x.cfargotunnel.com.'}, {'extra': 1}, {'name': 'a.example.com&x=1'}):
            self.refused('cloudflare', '--change', 'POST', dns, body=new | change, sent=1)
        code, _, note = self.api('cloudflare', '--change', 'PATCH', f'/zones/{ZONE}/settings/brotli', body={'value': 'on'})
        self.assertIn('undo it): "off"', note)
        self.f.workers = ['old']
        self.assertIn('overwriting', self.refused('cloudflare', '--change', 'PUT', f'{a}/workers/scripts/old', body={}, sent=1))
        self.assertEqual(self.api('cloudflare', '--change', '--type', 'application/javascript', 'PUT', f'{a}/workers/scripts/fresh', body={})[0], 0)
        self.assertEqual(self.api('cloudflare', '--change', 'POST', f'{a}/workers/scripts/old/versions', body={})[0], 0)


if __name__ == '__main__':
    unittest.main(warnings='ignore')
