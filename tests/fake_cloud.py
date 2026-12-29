"""Fakes for the root cloud approver tests: Tailscale, Cloudflare and a VM's guest agent. Every key is made at run time."""
import base64
import json
import secrets
import string
import urllib.parse

ALNUM = string.ascii_letters + string.digits


def rnd(size, letters=ALNUM):
    return ''.join(secrets.choice(letters) for _ in range(size))


class FakeCloud:
    """Both services behind linko_cloud.fetch_all. `store` maps a path to the object a GET returns; every other call is recorded."""

    def __init__(self, module):
        self.module = module
        self.token, self.client = rnd(40), rnd(12)
        self.secret = f'tskey-client-{self.client}-{rnd(32)}'
        self.store, self.lists, self.calls, self.bearers, self.auth_keys = {}, {}, [], [], []
        self.policy, self.version = '{}', 1
        self.answer = {}        # (method, path) -> (status, body) or an exception to raise
        self.before_write = None
        self.policy_problem = None
        self.readback = lambda text: text  # what a GET of the policy shows, such as another layout or an older text
        self.after_policy = lambda: None   # runs once a policy was saved

    @property
    def etag(self):
        return f'"v{self.version}"'

    @property
    def writes(self):
        """Changes that were really sent, without logins and policy tests."""
        return [c for c in self.calls if c[0] != 'GET' and not c[1].endswith(('/oauth/token', '/acl/validate', '/acl/preview'))]

    def secrets(self):
        return [self.token, self.secret, *self.bearers, *self.auth_keys]

    def fetch(self, method, host, path, headers, body=None):
        assert host in (self.module.CF, self.module.TS) and not any(s in path for s in self.secrets())
        base = self.module.CF_BASE if host == self.module.CF else self.module.TS_BASE
        assert path.startswith(base + '/')
        path = path[len(base):]
        self.calls.append((method, path, body.decode() if body else None, headers))
        special = self.answer.get((method, path)) or self.answer.get((method, path.partition('?')[0]))
        if isinstance(special, Exception):
            raise special
        if special:
            return special[0], {}, json.dumps(special[1]).encode()
        return (self.cloudflare if host == self.module.CF else self.tailscale)(method, path, headers, body)

    def cloudflare(self, method, path, headers, body):
        def reply(status, result, error=''):
            return status, {}, json.dumps({'success': status == 200, 'errors': [{'message': error}] if error else [], 'result': result}).encode()
        if headers.get('Authorization') != f'Bearer {self.token}':
            return reply(401, None, 'Authentication error')
        bare, _, query = path.partition('?')
        if method == 'GET':
            if bare in self.lists:
                wanted = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
                return reply(200, [r for r in self.lists[bare] if 'name' not in wanted or r.get('name') == wanted['name']])
            if bare.endswith('/policies'):
                return reply(200, [])
            return reply(200, self.store[bare]) if bare in self.store else reply(404, None, f'not found {headers["Authorization"]}')
        new = json.loads(body) if body and headers.get('Content-Type') == 'application/json' else {}
        if method == 'POST':
            shape = '{}-{}-{}-{}-{}'.format(*(rnd(n, '0123456789abcdef') for n in (8, 4, 4, 4, 12))) if '/access/' in bare or 'cfd_tunnel' in bare else rnd(32, '0123456789abcdef')
            made = {**new, 'id': shape, 'token': rnd(40), 'credentials_file': {'TunnelSecret': rnd(40)}}
            if bare.endswith('/rules') and '/rulesets/' in bare:
                entry = bare.split('/rulesets/')[0] + '/rulesets/phases/http_request_firewall_custom/entrypoint'
                self.store[entry]['rules'].insert(new.get('position', {}).get('index', 99) - 1, {k: v for k, v in made.items() if k not in ('token', 'credentials_file', 'position')})
                return reply(200, self.store[entry])
            self.store[f'{bare}/{made["id"]}'] = made
            self.lists.setdefault(bare, []).append(made)
            return reply(200, made)
        parent, _, name = bare.rpartition('/')
        if '/rulesets/' in bare and '/rules/' in bare:
            rules = self.store[bare.split('/rulesets/')[0] + '/rulesets/phases/http_request_firewall_custom/entrypoint']['rules']
            rules[:] = [{'id': name, **new} if r['id'] == name else r for r in rules if r['id'] != name or method != 'DELETE']
            return reply(200, {'rules': rules})
        if method == 'DELETE':
            self.store.pop(bare, None)
            self.lists[parent] = [r for r in self.lists.get(parent, []) if r.get('id') != name]
            return reply(200, {'id': name})
        self.store[bare] = {**self.store.get(bare, {}), **new}
        return reply(200, self.store[bare])

    def tailscale(self, method, path, headers, body):
        if path == '/oauth/token':
            form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
            if (form['client_id'], form['client_secret']) != (self.client, self.secret):
                return 401, {}, b'{"message": "invalid client"}'
            self.bearers.append('tskey-api-' + rnd(24))
            return 200, {}, json.dumps({'access_token': self.bearers[-1]}).encode()
        assert headers['Authorization'].removeprefix('Bearer ') in self.bearers
        if path == '/tailnet/-/acl/validate':
            return 200, {}, json.dumps({'message': self.policy_problem} if self.policy_problem else {}).encode()
        if path == '/tailnet/-/acl' and method == 'GET':
            return 200, {'etag': self.etag}, self.readback(self.policy).encode()
        if path == '/tailnet/-/acl':
            if self.before_write:
                self.before_write()
            if headers.get('If-Match') != self.etag:
                return 412, {}, b'{"message": "precondition failed"}'
            self.policy, self.version = body.decode(), self.version + 1
            self.after_policy()
            return 200, {'etag': self.etag}, body
        if path == '/tailnet/-/keys' and method == 'POST':
            self.auth_keys.append(f'tskey-auth-{rnd(12)}CNTRL-{rnd(32)}')
            key = {'id': f'k{rnd(10)}CNTRL', 'keyType': 'auth', 'key': self.auth_keys[-1], 'expires': '2030-01-01T00:00:00Z',
                   'capabilities': json.loads(body)['capabilities']}
            self.store[f'/tailnet/-/keys/{key["id"]}'] = {k: v for k, v in key.items() if k != 'key'}
            return 200, {}, json.dumps(key).encode()
        bare = path.partition('?')[0]
        if method == 'GET':
            return (200, {}, json.dumps(self.store[bare]).encode()) if bare in self.store else (404, {}, b'{"message": "no such thing"}')
        if method == 'DELETE':
            self.store.pop(bare, None)
        elif body:
            device, change = self.store[bare.rpartition('/')[0]], json.loads(body)
            if 'routes' in change:
                change = {'enabledRoutes': change['routes']}
            if 'name' in change:
                change['name'] += '.' + device['name'].partition('.')[2]
            device.update(change)
        return 200, {}, b'null'


class FakeVm:
    """One libvirt address with its VMs (`names`: name -> uuid) and their one guest agent. Runs nothing: it recognises the two
    fixed scripts."""

    def __init__(self, guests, state='NeedsLogin', join=0, names=(('vm-one', '11111111-2222-3333-4444-555555555555'),)):
        self.names, self.off = dict(names), set()
        self.guests, self.state, self.join, self.commands, self.done, self.down = guests, state, join, [], {}, False

    def __call__(self):
        return self

    def close(self):
        pass

    def all(self):
        return [{'name': name, 'uuid': uuid, 'running': name not in self.off} for name, uuid in self.names.items()]

    def agent(self, target, command, seconds):
        if self.down or target['domain'] in self.off or target['uuid'] != self.names.get(target['domain']):
            raise RuntimeError(f'guest agent is not connected {json.dumps(command)}')
        self.commands.append(command)
        given = command['arguments']
        if command['execute'] == 'guest-exec-status':
            return json.dumps({'return': self.done[given['pid']]})
        script, pid = given['arg'][1], len(self.done) + 1
        assert given['path'] == '/bin/sh' and given['arg'][0] == '-c' and script in (self.guests.PROBE, self.guests.JOIN)
        code, out = self.join, ''
        if script == self.guests.PROBE:
            code, out = (40, '') if self.state is None else (1, '') if self.state == 'down' else (0, json.dumps({'BackendState': self.state, 'Self': {'ID': getattr(self, 'self_id', None)}}))
        elif self.join == 0:
            self.state = 'Running'
        self.done[pid] = {'exited': True, 'exitcode': code, 'out-data': base64.b64encode(out.encode()).decode()}
        return json.dumps({'return': {'pid': pid}})
