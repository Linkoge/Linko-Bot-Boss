#!/usr/bin/python3 -I
"""Private entry and root-only use of the Cloudflare and Tailscale keys on Main.
Undo steps and design: /usr/local/share/doc/linko-cloud/UNDO.md

  cloud-keys               hidden prompts in a terminal (also over SSH)
  cloud-keys --gui         window with three hidden boxes (desktop launcher "Enter Cloudflare and Tailscale keys")
  cloud-keys --check       test what is saved; changes nothing
  cloud-keys --version     which version is installed
  linko-cloudflare, linko-tailscale   root-only API calls for host jobs (see API_HELP)

Values come only from hidden input, travel to the root part of this program on stdin, are checked with Cloudflare and
Tailscale (HTTPS) and are stored in STORE, readable by root only. They are never put in arguments, environments, logs
or files elsewhere. Bot Boss itself does not get them: its chat asks the root cloud approver (cloud_approver.py).
"""
import ctypes
import fcntl
import getpass
import http.client
import json
import os
import pwd
import re
import resource
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import warnings

VERSION = '2026.12.27.1'  # the installed copy runs outside the repository: bump on every change
USER, HOST = 'mint1', 'kitmint'
SELF = '/usr/local/lib/linko-cloud/linko_cloud.py'
ROOT_HELPER = ['/usr/bin/sudo', '-n', '/usr/bin/python3', '-I', SELF]
STORE = '/root/linko-cloud-keys'  # outside /etc: the nightly backup copies /etc
FILES = {'cloudflare': 'cloudflare.json', 'tailscale': 'tailscale.json'}  # the Tailscale pair is one file: saved together
LOG = '/var/log/linko-cloud-api.log'
SERVICES = {'cloudflare': 'Cloudflare', 'tailscale': 'Tailscale'}
BOXES = (('cf', 'cloudflare', 'Cloudflare API token', 'A custom API token. Not the Global API Key.'),
         ('ts_id', 'tailscale', 'Tailscale OAuth client ID', 'The short ID of the OAuth client.'),
         ('ts_secret', 'tailscale', 'Tailscale OAuth client secret', 'Starts with tskey-client-. The ID and the secret go together.'))
CF, TS = 'api.cloudflare.com', 'api.tailscale.com'
CF_BASE, TS_BASE = '/client/v4', '/api/v2'
TAG = 'tag:sysadmin'
TS_WANTED = {'policy_file': 'Policy File', 'devices:core': 'Devices Core', 'auth_keys': 'Auth Keys'}
TS_OLD = {'policy_file': 'acl', 'devices:core': 'devices', 'auth_keys': 'devices'}  # names used by older OAuth clients
CF_ZONE = (('DNS', 'dns_records?per_page=5'), ('Zone Settings', 'settings'), ('SSL and Certificates', 'ssl/certificate_packs'),
           ('Firewall Services', 'firewall/access_rules/rules?per_page=5'))
CF_ACCOUNT = (('Cloudflare Tunnel', 'cfd_tunnel?per_page=5'), ('Access: Apps and Policies', 'access/apps?per_page=5'),
              ('Workers Scripts', 'workers/scripts'), ('Cloudflare Pages', 'pages/projects'))
CF_FIX = ('Cloudflare > your picture > My Profile > API Tokens > the three dots of this token > Edit. '
          'The token text stays the same, so after editing just run the check again.')
CF_UNPROVEN = ('Only reading was tested. Not provable without changing something: the "Edit" right of DNS, Zone Settings, SSL and '
               'Certificates, Firewall Services, Tunnel, Access, Workers and Pages, and Cache Purge as a whole.')
TS_UNPROVEN = 'Only reading was tested. Not provable without changing something: writing the policy, changing devices, creating auth keys.'


class Offline(Exception):
    """The service could not be reached; nothing can be said about the key."""


# --- The one way out -------------------------------------------------------------------------------------------------

def fetch_all(method, host, path, headers, body=None):
    """(status, headers with lower-case names, body) of one HTTPS call. No redirects, no proxies; errors carry no request details."""
    link = http.client.HTTPSConnection(host, timeout=20, context=ssl.create_default_context())
    try:
        link.request(method, path, body=body, headers=headers)
        reply = link.getresponse()
        return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read(8_000_000)
    except (OSError, http.client.HTTPException):
        raise Offline() from None
    finally:
        link.close()


def fetch(method, host, path, headers, body=None):
    status, _, raw = fetch_all(method, host, path, headers, body)
    return status, raw


def call(method, host, path, bearer=None, body=None, kind='application/json'):
    """(status, parsed JSON or None). Raises Offline when the service itself has trouble."""
    headers = {'Accept': 'application/json', 'User-Agent': 'cloud-key-helper'}
    if bearer:
        headers['Authorization'] = 'Bearer ' + bearer
    if body is not None:
        headers['Content-Type'] = kind
    status, raw = fetch(method, host, path, headers, body)
    if status >= 500 or status == 429:
        raise Offline()
    try:
        return status, json.loads(raw or b'null')
    except ValueError:
        return status, None


def cf_get(token, path):
    status, data = call('GET', CF, CF_BASE + path, token)
    data = data if isinstance(data, dict) else {}
    return (status if status != 200 or data.get('success') is not False else 400), data


def ts_exchange(client, secret, **extra):
    form = urllib.parse.urlencode({'grant_type': 'client_credentials', 'client_id': client, 'client_secret': secret, **extra})
    status, data = call('POST', TS, TS_BASE + '/oauth/token', None, form.encode(), 'application/x-www-form-urlencoded')
    return status, data if isinstance(data, dict) else {}


# --- Judging ---------------------------------------------------------------------------------------------------------

def verdict_maker():
    lines = []

    def no(text):
        return {'ok': False, 'lines': [*lines, 'NOT SAVED: ' + text]}
    return lines, no


def judge_cloudflare(token):
    lines, no = verdict_maker()
    custom = 'Needed: a custom API token (Cloudflare > your picture > My Profile > API Tokens > Create Token > Create Custom Token).'
    if token.startswith('tskey-'):
        return no('this is a Tailscale key, but this box needs the Cloudflare API token.')
    if re.fullmatch(r'[0-9a-f]{37}', token) or token.startswith('cfk_'):
        return no('this is the Global API Key. It can do everything in the account, so it is refused. ' + custom)
    if token.startswith('v1.0-'):
        return no('this is an Origin CA key. ' + custom)
    if not re.fullmatch(r'[A-Za-z0-9_-]{30,250}', token):
        return no('this is not a complete Cloudflare API token. Copy it again from the password manager.')
    try:
        status, found = cf_get(token, '/user/tokens/verify')
        a_status, a_data = cf_get(token, '/accounts?per_page=50')
        accounts = items(a_data) if a_status == 200 else []
        if status != 200:  # a token owned by an account instead of a person is verified at the account
            for account in accounts:
                status, found = cf_get(token, f'/accounts/{account["id"]}/tokens/verify')
                if status == 200:
                    break
        if status != 200:
            return no('Cloudflare does not accept this token (wrong, expired or deleted).')
        state = found.get('result') or {}
        if state.get('status') != 'active':
            return no(f'Cloudflare says this token is {tidy(state.get("status") or "not active")}.')
        lines.append('Token: active.' + (f' Expires: {tidy(state["expires_on"])[:10]}.' if state.get('expires_on') else ' No expiry date.'))
        z_status, z_data = cf_get(token, '/zones?per_page=50')
        zones = items(z_data) if z_status == 200 else []
        if not zones:
            return no('it cannot see any website (zone). Missing: Zone > Zone > Read, or Zone Resources is not set to include your sites. ' + CF_FIX)
        lines.append(f'Websites (zones): {len(zones)} ({names(zones)}). OK')
        zone = next((z for z in zones if z.get('status') == 'active'), zones[0])
        dns = cf_get(token, f'/zones/{zone["id"]}/{CF_ZONE[0][1]}')[0]
        if dns in (401, 403):
            return no(f'it may not read DNS. Missing: Zone > DNS > Edit. {CF_FIX}')
        readable, missing, unclear = ([CF_ZONE[0][0]], [], []) if dns == 200 else ([], [], [CF_ZONE[0][0]])
        probes = [(title, f'/zones/{zone["id"]}/{path}') for title, path in CF_ZONE[1:]]
        if accounts:
            lines.append(f'Accounts: {len(accounts)} ({names(accounts)}). OK')
            probes += [(title, f'/accounts/{accounts[0]["id"]}/{path}') for title, path in CF_ACCOUNT]
        else:
            lines.append('WARNING: it cannot list the account. Missing: Account > Account Settings > Read. '
                         'Tunnel, Access, Workers and Pages could not be checked.')
        for title, path in probes:
            status, data = cf_get(token, path)
            off = 'not_enabled' in json.dumps(data.get('errors'), default=str)
            (readable if status == 200 else missing if status in (401, 403) and not off else unclear).append(title)
        lines.append('Can read: ' + (', '.join(readable) or 'nothing more') + '. OK')
        if missing:
            lines.append(f'WARNING: missing permission: {", ".join(missing)}. To add it: {CF_FIX}')
        if unclear:
            lines.append(f'Could not be tested (perhaps not switched on in the account): {", ".join(unclear)}.')
        if cf_get(token, '/user/tokens?per_page=5')[0] == 200:
            lines.append('WARNING: this token can also see or manage API tokens. Better remove "API Tokens" from it.')
        lines.append(CF_UNPROVEN)
        return {'ok': True, 'lines': lines}
    except Offline:
        return no('Cloudflare could not be reached, so it could not be checked. Try again in a few minutes.')


def judge_tailscale(client, secret):
    lines, no = verdict_maker()
    needed = 'Needed: an OAuth client, whose secret starts with tskey-client- (Tailscale admin console > Settings > OAuth clients).'
    if not client or not secret:
        return no(f'the {"ID" if not client else "secret"} is missing. The Tailscale ID and secret must be entered together.')
    for value in (secret, client):
        for prefix, what in (('tskey-api-', 'an API access token'), ('tskey-auth-', 'an auth key'), ('tskey-scim-', 'a SCIM key'),
                             ('tskey-webhook-', 'a webhook secret')):
            if value.startswith(prefix):
                return no(f'this is {what}, not an OAuth client. {needed}')
    if client.startswith('tskey-client-'):
        return no('the secret is in the ID box. ' + ('The two are swapped.' if not secret.startswith('tskey-') else 'Put the short ID there.'))
    if not re.fullmatch(r'tskey-client-[A-Za-z0-9_-]{10,250}', secret):
        return no(f'the secret is not a complete OAuth client secret. {needed}')
    if not re.fullmatch(r'[A-Za-z0-9_-]{6,100}', client):
        return no('the client ID is not complete. Copy it again from the password manager.')
    inside = re.fullmatch(r'tskey-client-([A-Za-z0-9]+)-.+', secret)
    if inside and inside[1] != client:
        return no('the ID and the secret belong to two different OAuth clients. Copy both from the same one.')
    try:
        status, reply = ts_exchange(client, secret)
        bearer = reply.get('access_token')
        if status != 200 or not isinstance(bearer, str) or not bearer:
            return no('Tailscale does not accept this ID and secret (wrong or deleted).')
        lines.append('OAuth client: accepted. OK')
        scopes = sorted(set(re.split(r'[\s,]+', str(reply.get('scope') or reply.get('scopes') or '').strip())) - {''})
        if scopes:
            lines.append(f'Granted, as reported by Tailscale: {tidy(", ".join(scopes), 300)}.')
            lacking = [title for key, title in TS_WANTED.items() if not {'all', key, TS_OLD[key]} & set(scopes)]
            if lacking:
                lines.append(f'WARNING: write access is not in that list for: {", ".join(lacking)}. If you want it, create a new OAuth '
                             'client with Write ticked for these and enter it here.')
            extra = [s for s in scopes if s.removesuffix(':read') not in {*TS_WANTED, *TS_OLD.values()}]
            if extra:
                lines.append(f'WARNING: more access than needed: {tidy(", ".join(extra), 200)}.')
        else:
            lines.append('Tailscale did not report the granted scopes, so write access cannot be told from here.')
        status, data = call('GET', TS, TS_BASE + '/tailnet/-/devices', bearer)
        if status != 200 or not isinstance(data, dict):
            return no('it may not read devices. Create an OAuth client with Devices > Core > Write (and Policy File, Auth Keys).')
        devices = [d for d in data.get('devices') or [] if isinstance(d, dict)]
        lines.append(f'Devices: {len(devices)} listed, {sum(TAG in (d.get("tags") or []) for d in devices)} with {TAG}. OK')
        status, policy = call('GET', TS, TS_BASE + '/tailnet/-/acl', bearer)
        if status != 200 or not isinstance(policy, dict):
            return no('it may not read the access policy. Create an OAuth client with Policy File > Write (and Devices Core, Auth Keys).')
        lines.append('Policy file: readable. OK')
        if TAG not in (policy.get('tagOwners') or {}):
            lines.append(f'WARNING: the policy does not define {TAG}, so keys for new VMs could not use it yet.')
        # Asking for a token limited to a tag is refused when the client may not use it; a made-up tag is the control.
        mine = ts_exchange(client, secret, tags=TAG)[0] == 200
        control = ts_exchange(client, secret, tags='tag:key-helper-no-such-tag')[0] == 200
        lines.append(f'Tag {TAG}: ' + ('may be used by this OAuth client. OK' if mine and not control else
                                       'could not be confirmed.' if mine else 'WARNING: Tailscale refused it for this OAuth client.'))
        lines.append(TS_UNPROVEN)
        return {'ok': True, 'lines': lines}
    except Offline:
        return no('Tailscale could not be reached, so it could not be checked. Try again in a few minutes.')


def items(data):
    return [r for r in data.get('result') or [] if isinstance(r, dict) and re.fullmatch(r'[0-9a-f]{32}', str(r.get('id')))] \
        if isinstance(data.get('result'), list) else []


def names(rows):
    return tidy(', '.join(str(r.get('name')) for r in rows[:5]), 200) + (', ...' if len(rows) > 5 else '')


def tidy(text, limit=80):
    return re.sub(r'[^\x20-\x7e]', '?', str(text))[:limit]


def judge(service, value):
    return judge_cloudflare(value['token']) if service == 'cloudflare' else judge_tailscale(value['id'], value['secret'])


# --- Storage (root) --------------------------------------------------------------------------------------------------

def saved(service):
    try:
        with open(os.path.join(STORE, FILES[service])) as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def write_private(path, text):
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.new-')  # mkstemp: 0600
    try:
        with os.fdopen(handle, 'w') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def store(service, value):
    old, path = saved(service), os.path.join(STORE, FILES[service])
    if old == value:
        return 'SAVED (the same key was already saved).'
    if old:
        write_private(path + '.previous', json.dumps(old))
    write_private(path, json.dumps(value))
    return 'SAVED on Main, readable by root only.' + (' The key used before is kept beside it.' if old else '')


def process(values):
    """Check and save the entered values. {service: [lines]}; a service left empty is skipped."""
    values = {box: str(values.get(box) or '').strip() for box, *_ in BOXES}
    entered = {'cloudflare': {'token': values['cf']} if values['cf'] else None,
               'tailscale': {'id': values['ts_id'], 'secret': values['ts_secret']} if values['ts_id'] or values['ts_secret'] else None}
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    os.chmod(STORE, 0o700)
    lock, report = os.open(STORE, os.O_RDONLY), {}
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {s: ['NOT SAVED: another key window is saving right now. Close it and try again.'] for s in SERVICES}
        for service, value in entered.items():
            if not value:
                report[service] = ['Skipped. Nothing was changed.']
                continue
            verdict = judge(service, value)
            report[service] = verdict['lines'] + [store(service, value) if verdict['ok'] else 'What was saved before is unchanged.']
    finally:
        os.close(lock)
    return {s: [clean(line, values.values()) for line in lines] for s, lines in report.items()}


def check():
    report = {}
    for service, title in SERVICES.items():
        value = saved(service)
        lines = [line.replace('NOT SAVED: ', 'PROBLEM: ') for line in judge(service, value)['lines']] if value else \
            [f'No {title} key entered yet.']
        report[service] = [clean(line, (value or {}).values()) for line in lines]
    return report


SECRET_TEXT = re.compile(r'(tskey-[a-z]+-|cf[a-z]{1,3}_(?=[A-Za-z0-9]{20}))[A-Za-z0-9_-]{4,}')


def clean(text, secrets=()):
    for secret in secrets:
        if secret:
            text = text.replace(secret, '***')
    return SECRET_TEXT.sub('***', text)


# --- API calls for host jobs (root only) -----------------------------------------------------------------------------

API_HELP = """Usage (root only):
  linko-cloudflare [--change] [--type TYPE] METHOD PATH     e.g. linko-cloudflare GET '/zones?per_page=50'
  linko-tailscale METHOD PATH                               e.g. linko-tailscale GET /tailnet/-/devices
A request body is read from stdin (JSON unless --type says otherwise). The key is added here and never shown.

GET works for everything except addresses that hand out secrets.
With --change, and only when the owner asked for exactly that:
  Cloudflare  POST  /zones/ID/purge_cache
              PATCH /zones/ID/settings/NAME                       speed and cache settings only
              POST  /zones/ID/dns_records                         a NEW name (A, AAAA, CNAME, TXT); full name required
              PUT   /accounts/ID/workers/scripts/NAME             a NEW Worker
              POST  /accounts/ID/workers/scripts/NAME/versions, .../deployments
              POST  /accounts/ID/pages/projects/NAME/deployments
  Tailscale   none. POST /tailnet/-/acl/validate and /tailnet/-/acl/preview only test a policy.
Everything else is refused here and belongs in Bot Boss, where a change to who can get in or a deletion waits for the owner
(a project with "Tailscale and Cloudflare" switched on in its Settings, or the Admin chat), or is done by the owner in the
Cloudflare or Tailscale website. Nothing is ever deleted here."""
ACCESS = ('REFUSED, nothing was sent. This is not on the short list of ordinary changes. '
          'Next step: ask for it in Bot Boss (a project with "Tailscale and Cloudflare" switched on in its '
          'Settings, or the Admin chat), or the Cloudflare/Tailscale website. See --help.')
SPEED = ('always_online|browser_cache_ttl|brotli|cache_level|development_mode|early_hints|http3|mirage|polish|rocket_loader|'
         'sort_query_string_for_cache|webp')
ID, SLUG = '[0-9a-f]{32}', '[A-Za-z0-9_-]{1,64}'
CF_CHANGES = {'purge': ('POST', f'/zones/{ID}/purge_cache'), 'speed': ('PATCH', f'/zones/{ID}/settings/(?:{SPEED})'),
              'dns': ('POST', f'/zones/{ID}/dns_records'), 'worker': ('PUT', f'/accounts/{ID}/workers/scripts/{SLUG}'),
              'release': ('POST', f'/accounts/{ID}/workers/scripts/{SLUG}/(?:versions|deployments)'),
              'pages': ('POST', f'/accounts/{ID}/pages/projects/{SLUG}/deployments')}
HIDDEN_FIELD = re.compile(r'(?i)(secret|password|private_?key|auth_?key|access_?token|^token$|service_token$)')


class Refused(Exception):
    """Not allowed here; nothing was sent."""


def mask(value, secrets):
    if isinstance(value, dict):
        return {k: '***' if isinstance(v, str) and v and HIDDEN_FIELD.search(k) else mask(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v, secrets) for v in value]
    return clean(value, secrets) if isinstance(value, str) else value


def dns_body(token, zone_path, body):
    """Only a brand-new name: changing or shadowing an existing record can redirect traffic and is a separate change."""
    try:
        record = json.loads(body)
    except ValueError:
        record = None
    if not isinstance(record, dict) or set(record) - {'type', 'name', 'content', 'ttl', 'proxied', 'comment'} \
            or record.get('type') not in ('A', 'AAAA', 'CNAME', 'TXT') or not isinstance(record.get('content'), str):
        raise Refused('REFUSED: a new DNS record is JSON with type (A, AAAA, CNAME, TXT), name, content, and optionally ttl, proxied, comment.')
    name = str(record.get('name')).lower()
    status, data = cf_get(token, zone_path)
    zone = str((data.get('result') or {}).get('name', '')).lower() if status == 200 else ''
    if not zone or not re.fullmatch(r'[a-z0-9_.-]{1,253}', name) or not (name == zone or name.endswith('.' + zone)):
        raise Refused('REFUSED: name must be the full name inside this zone (www.example.com), without a wildcard.')
    if record['content'].lower().rstrip('.').endswith('.cfargotunnel.com'):
        raise Refused(ACCESS)  # publishes a private service
    status, data = cf_get(token, f'{zone_path}/dns_records?name={name}')
    if status != 200 or not isinstance(data.get('result'), list):
        raise Refused('REFUSED: the existing records could not be read first.')
    if any(r.get('type') != 'TXT' or record['type'] != 'TXT' for r in data['result']):
        raise Refused('REFUSED: this name already has a record. ' + ACCESS)
    return json.dumps(record | {'name': name}).encode()


def api(service, argv, body=None):
    """(exit code, JSON text to print, note for stderr)"""
    change = kind = None
    argv = list(argv)
    while argv and argv[0].startswith('--'):
        option = argv.pop(0)
        if option == '--change':
            change = True
        elif option == '--type' and argv and re.fullmatch(r'[\x20-\x7e]{1,200}', argv[0]):
            kind = argv.pop(0)
        else:
            raise Refused(API_HELP)
    if len(argv) != 2:
        raise Refused(API_HELP)
    method, path = argv[0].upper(), argv[1]
    plain = path.partition('?')[0]
    if not re.fullmatch(r'(?:/[A-Za-z0-9_.@:,-]+)+(?:\?[!-~]*)?', path) or re.search(r'/\.{1,2}(?:/|$)', plain) or '#' in path:
        raise Refused('REFUSED: PATH must look like /zones?per_page=50 (no full address, no trailing slash).')
    rule = None
    if method == 'GET':
        if re.search(r'/token$', plain):
            raise Refused('REFUSED: this address hands out a secret.')
        body = None
    elif service == 'tailscale':
        if method != 'POST' or not re.fullmatch(r'/tailnet/[^/]+/acl/(?:validate|preview)', plain):
            raise Refused(ACCESS)
    else:
        rule = next((r for r, (m, p) in CF_CHANGES.items() if m == method and re.fullmatch(p, plain)), None)
        if not rule or '?' in path:
            raise Refused(ACCESS)
        if not change:
            raise Refused('REFUSED: this changes something. Add --change, only when the owner asked for exactly this.')
    value = saved(service)
    if not value:
        raise Refused(f'No {SERVICES[service]} key is saved. The owner enters it with "Enter Cloudflare and Tailscale keys" on the desktop.')
    secrets, note = list(value.values()), ''
    if service == 'cloudflare':
        host, base, bearer = CF, CF_BASE, value['token']
        if rule == 'dns':
            body = dns_body(bearer, plain.removesuffix('/dns_records'), body)
        elif rule == 'speed':
            status, before = cf_get(bearer, plain)
            if status != 200:
                raise Refused('REFUSED: the present setting could not be read first.')
            note = 'Before this change (to undo it): ' + json.dumps((before.get('result') or {}).get('value'))
        elif rule == 'worker':
            status, data = cf_get(bearer, plain.rsplit('/', 1)[0])
            if status != 200 or not isinstance(data.get('result'), list):
                raise Refused('REFUSED: the existing Workers could not be read first.')
            if plain.rsplit('/', 1)[1] in {w.get('id') for w in data['result']}:
                raise Refused('REFUSED: this Worker exists; overwriting can lose its secrets. Use .../versions, then .../deployments.')
    else:
        status, reply = ts_exchange(value['id'], value['secret'])
        bearer, host, base = reply.get('access_token'), TS, TS_BASE
        if status != 200 or not bearer:
            raise Refused('Tailscale does not accept the saved key. Run: cloud-keys --check')
        secrets.append(bearer)
    status, data = 'no answer', None
    try:
        status, data = call(method, host, base + path, bearer, body, kind or 'application/json')
    finally:
        record_call(service, method, plain, status)
    if data is None and method == 'GET':
        note = 'The answer was not JSON and is not shown.'
    good = 200 <= status < 300 and not (isinstance(data, dict) and data.get('success') is False)
    return (0 if good else 1), json.dumps(mask(data, secrets), indent=1, ensure_ascii=False), (f'{note}\n' if note else '') + f'HTTP {status}'


def record_call(service, method, path, status):
    """One line per call: when, what, result. Never bodies or keys."""
    handle = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, 'a') as file:
        file.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S%z")} {service} {method} {path} {status}\n')


def api_main(argv):
    if len(argv) < 2 or argv[1] in ('--help', '-h'):
        sys.exit(API_HELP)
    try:
        body = None
        if next((a for a in argv[1:] if not a.startswith('--')), 'GET').upper() != 'GET' and not sys.stdin.isatty():
            body = sys.stdin.buffer.read(20_000_000)
        code, text, note = api(argv[0], argv[1:], body)
    except Refused as reason:
        sys.exit(str(reason))
    except Offline:
        sys.exit(f'{SERVICES[argv[0]]} could not be reached or is having trouble. If this was a change, look before repeating it.')
    print(text)
    print(note, file=sys.stderr)
    sys.exit(code)


# --- Terminal and window ---------------------------------------------------------------------------------------------

def show(report):
    for service, title in SERVICES.items():
        print(f'\n{title}')
        for line in report.get(service, []):
            print('  - ' + line)
    print()


def terminal():
    print('Enter Cloudflare and Tailscale keys. What you paste stays invisible. Press Enter alone to skip, Ctrl+C to cancel.\n')
    values = {}
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)  # never fall back to visible typing
        for box, _, title, hint in BOXES:
            print(f'{title}: {hint}')
            values[box] = getpass.getpass('  paste here (hidden): ')
            print('  received.' if values[box].strip() else '  skipped.')
    if not any(v.strip() for v in values.values()):
        print('\nNothing entered, nothing changed.')
        return
    print('\nChecking with Cloudflare and Tailscale... (please wait, do not close)')
    try:
        show(process(values))
    except KeyboardInterrupt:
        print('\nInterrupted while checking or saving. Run: cloud-keys --check')


def helper(mode, values=None):
    """The root part of this program; the values travel on its stdin."""
    try:
        done = subprocess.run([*ROOT_HELPER, mode], input=json.dumps(values or {}), capture_output=True, text=True, timeout=600,
                              cwd='/', env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})
        report = json.loads(done.stdout)
        return {s: [str(line) for line in report[s]] for s in SERVICES}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return {s: ['FAILED: the protected part did not answer. Use "Check saved keys" to see what is saved.'] for s in SERVICES}


def window():
    import threading
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gdk, GLib, Gtk
    win = Gtk.Window(title='Enter Cloudflare and Tailscale keys', default_width=720, border_width=18)
    column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    win.add(column)

    def label(text, markup=False, top=0):
        item = Gtk.Label(xalign=0, wrap=True, max_width_chars=84, margin_top=top, selectable=False)
        item.set_markup(text) if markup else item.set_text(text)
        column.pack_start(item, False, False, 0)
        return item
    label('Paste each value into its box. The text stays hidden. You can leave Cloudflare or Tailscale empty and do it later.')
    entries, results = {}, {}
    for box, service, title, hint in BOXES:
        label(f'<b>{GLib.markup_escape_text(title)}</b>', True, 10)
        label(hint)
        entry = Gtk.Entry(visibility=False, input_purpose=Gtk.InputPurpose.PASSWORD, caps_lock_warning=False)
        entry.get_accessible().set_name(title)
        column.pack_start(entry, False, False, 0)
        entries[box] = entry
        if box != 'ts_id':
            results[service] = label('')
    buttons = Gtk.Box(spacing=10, margin_top=14)
    column.pack_end(buttons, False, False, 0)
    checker, spinner = Gtk.Button(label='Check saved keys'), Gtk.Spinner()
    save, close = Gtk.Button(label='Check and save'), Gtk.Button(label='Close')
    save.get_style_context().add_class('suggested-action')
    buttons.pack_start(checker, False, False, 0)
    buttons.pack_start(spinner, False, False, 0)
    buttons.pack_end(save, False, False, 0)
    buttons.pack_end(close, False, False, 0)
    busy = [False]

    def finish(report):
        busy[0] = False
        spinner.stop()
        for widget in (checker, save, close, *entries.values()):
            widget.set_sensitive(True)
        for service, lines in report.items():
            text = '\n'.join(lines)
            color = '#b00020' if re.search(r'NOT SAVED|FAILED|PROBLEM', text) else '#9a5b00' if 'WARNING' in text else \
                '#1b7a2f' if re.search(r'SAVED|OK', text) else '#666666'
            results[service].set_markup(f'<span foreground="{color}">{GLib.markup_escape_text(text)}</span>')
        return False

    def start(work):
        busy[0] = True
        spinner.start()
        for widget in (checker, save, close, *entries.values()):
            widget.set_sensitive(False)
        for item in results.values():
            item.set_text('Checking...')
        threading.Thread(target=lambda: GLib.idle_add(finish, work()), daemon=True).start()

    def on_save(_):
        values = {box: entry.get_text() for box, entry in entries.items()}
        for entry in entries.values():
            entry.set_text('')
        if any(v.strip() for v in values.values()):
            board = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            if (board.wait_for_text() or '').strip() in {v.strip() for v in values.values() if v.strip()}:
                board.set_text('', -1)  # do not leave the last pasted key on the clipboard
            start(lambda: helper('--apply', values))
        else:
            for item in results.values():
                item.set_text('Nothing entered, nothing changed.')
    save.connect('clicked', on_save)
    checker.connect('clicked', lambda _: start(lambda: helper('--check-json')))
    close.connect('clicked', lambda _: win.close())
    win.connect('delete-event', lambda *_: busy[0])  # wait for a running save
    win.connect('destroy', lambda _: Gtk.main_quit())
    win.show_all()
    close.grab_focus()
    window.parts = {'entries': entries, 'save': save, 'check': checker, 'close': close, 'results': results, 'busy': busy}
    Gtk.main()


def main(argv):
    if argv == ['--version']:
        return print(VERSION)
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE=0: other processes of this user cannot read our memory
    root = os.geteuid() == 0
    if socket.gethostname() != HOST:
        sys.exit(f'This works only on Main ({HOST}).')
    if argv[:1] == ['api'] and argv[1:2] and argv[1] in SERVICES:
        if not root:
            sys.exit('Only root (a host job) may use this.')
        return api_main(argv[1:])
    if argv not in ([], ['--gui'], ['--check'], ['--apply'], ['--check-json']):
        sys.exit('Usage: cloud-keys [--gui | --check]. Keys are never accepted as arguments.')
    if argv == ['--gui']:
        if root:
            sys.exit(f'Open the window as {USER}, from the desktop.')
        return window()
    if not root:
        if pwd.getpwuid(os.getuid()).pw_name != USER:
            sys.exit(f'This works only as {USER}.')
        os.execv('/usr/bin/sudo', ['sudo', '/usr/bin/python3', '-I', SELF, *argv])  # the keys are stored for root only
    if argv == ['--apply']:
        print(json.dumps(process(json.loads(sys.stdin.read(20_000)))))
        return
    if argv == ['--check-json']:
        print(json.dumps(check()))
        return
    try:
        if argv == ['--check']:
            print('Checking (this changes nothing)...')
            show(check())
        else:
            terminal()
    except (KeyboardInterrupt, EOFError):
        print('\nCancelled. Nothing was changed.')
    except getpass.GetPassWarning:
        sys.exit('This terminal cannot hide typing. Connect with a normal terminal (ssh -t).')


if __name__ == '__main__':
    main(sys.argv[1:])
