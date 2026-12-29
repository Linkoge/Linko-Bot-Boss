"""The fixed menu of the root cloud approver (scripts/cloud_approver.py): what may be changed at Tailscale and Cloudflare,
which of these changes the owner is asked about first, and the plain words that describe each change.

Every operation takes a few strictly checked arguments, reads the live state itself and returns a Draft: the state it
saw, the ONE request that would be sent, a summary, the complete diff, what gets weaker and what undo can do. Draft.asks says
why the owner is asked first: ACCESS (it changes who can get in, or that cannot be told) or DELETION (it cannot be
restored). It is ACCESS unless the code below says otherwise; only an empty one runs without a question. Nothing here
writes. After the owner's answer the approver drafts again from the live state and sends the request only if that Draft is
the one the question was about. Operations not listed here do not exist: Cloudflare API tokens, members, billing,
account settings and zone deletion, Tailscale OAuth clients, users and other account administration have no entry, and WRITES
is a second fixed list of methods and paths checked at the way out.

Standard library only; linko_cloud.py (keys, HTTPS, masking), ai_manager/risk.py and ai_manager/dns_rules.py are handed in.
"""
import difflib
import ipaddress
import json
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

POLICY_LIMIT = 200_000
ID = '[0-9a-f]{32}'
UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SLUG = '[A-Za-z0-9_-]{1,64}'
NODE = '[A-Za-z0-9]{1,64}'
FIREWALL = 'rulesets/phases/http_request_firewall_custom/entrypoint'
ZONE, ACCOUNT = f'/zones/{ID}', f'/accounts/{ID}'
PATH = re.compile(r'(?:/[A-Za-z0-9_.@:,-]+)+(?:\?[!-~]*)?')
# Everything the approver can ever send besides GET (and the few free changes in linko_cloud.py), method and whole path.
WRITES = {'tailscale': (
    ('POST', '/tailnet/-/acl'), ('POST', '/tailnet/-/acl/validate'), ('POST', '/tailnet/-/keys'), ('DELETE', f'/tailnet/-/keys/{NODE}'),
    ('POST', f'/device/{NODE}/(?:authorized|tags|routes|key|name|expire)'), ('DELETE', f'/device/{NODE}'),
), 'cloudflare': (
    ('POST', f'{ZONE}/dns_records'), ('PATCH', f'{ZONE}/dns_records/{ID}'), ('DELETE', f'{ZONE}/dns_records/{ID}'),
    ('PATCH', f'{ZONE}/settings/[a-z0-9_]{{1,60}}'),
    ('PUT', f'{ZONE}/{FIREWALL}'), ('POST', f'{ZONE}/rulesets/{ID}/rules'), ('PATCH', f'{ZONE}/rulesets/{ID}/rules/{ID}'),
    ('DELETE', f'{ZONE}/rulesets/{ID}/rules/{ID}'),
    ('POST', f'{ZONE}/firewall/access_rules/rules'), ('PATCH', f'{ZONE}/firewall/access_rules/rules/{ID}'),
    ('DELETE', f'{ZONE}/firewall/access_rules/rules/{ID}'),
    ('POST', f'{ACCOUNT}/cfd_tunnel'), ('PATCH', f'{ACCOUNT}/cfd_tunnel/{UUID}'), ('DELETE', f'{ACCOUNT}/cfd_tunnel/{UUID}'),
    ('PUT', f'{ACCOUNT}/cfd_tunnel/{UUID}/configurations'),
    ('POST', f'{ACCOUNT}/access/apps'), ('PUT', f'{ACCOUNT}/access/apps/{UUID}'), ('DELETE', f'{ACCOUNT}/access/apps/{UUID}'),
    ('POST', f'{ACCOUNT}/access/(?:apps/{UUID}/)?policies'), ('PUT', f'{ACCOUNT}/access/(?:apps/{UUID}/)?policies/{UUID}'),
    ('DELETE', f'{ACCOUNT}/access/(?:apps/{UUID}/)?policies/{UUID}'),
    ('DELETE', f'{ACCOUNT}/workers/scripts/{SLUG}'), ('DELETE', f'{ACCOUNT}/pages/projects/{SLUG}'),
)}
NEVER = ('This is not on the menu, so it is refused, whatever the owner says. Never possible here: Cloudflare API tokens, members, '
         'billing, account settings, deleting a zone; Tailscale OAuth clients, users and other account administration.')


ACCESS, DELETION = 'access', 'deletion'


class Refused(ValueError):
    """Not allowed or not possible; nothing was changed. `code` is stable for the app, the text is for the owner."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Unknown(Exception):
    """A change was sent and no clear answer came back."""


@dataclass
class Draft:
    previous: object            # the live state this was planned against, compared with the one the owner was asked about
    send: dict                  # {'method', 'path', 'body' (exact text or None), 'type', 'if_match'}
    summary: str
    diff: str
    undoable: str               # 'yes', 'partly' or 'no'
    undo_text: str
    warnings: list = field(default_factory=list)
    inverse: dict | None = None  # {'operation', 'args', 'id_arg'?, 'id_from'?}: id_arg is filled from the service's answer
    kind: str = 'request'       # or 'auth_key': the approver creates, delivers and if needed revokes
    asks: str = ACCESS          # why the owner is asked first; '' runs at once


# -- the way out -------------------------------------------------------------------------------------------------------

class Api:
    """Calls for one request of the approver: the saved keys, one Tailscale bearer token, both masked everywhere."""

    def __init__(self, cloud):
        self.cloud, self.keys, self.secrets, self.bearer = cloud, {}, [], None

    def key(self, service):
        if service not in self.keys:
            value = self.cloud.saved(service)
            if not value:
                raise Refused('no_key', f'No {self.cloud.SERVICES[service]} key is saved on Main. Next step: the owner enters it with '
                                        '"Enter Cloudflare and Tailscale keys" on the desktop, or runs cloud-keys in a terminal.')
            self.secrets += [v for v in value.values() if isinstance(v, str)]
            self.keys[service] = value
        return self.keys[service]

    def clean(self, text):
        return self.cloud.clean(text, self.secrets)

    def _token(self, service):
        key = self.key(service)
        if service == 'cloudflare':
            return key['token']
        if not self.bearer:
            status, reply = self.cloud.ts_exchange(key['id'], key['secret'])
            token = reply.get('access_token')
            if status != 200 or not isinstance(token, str) or not token:
                raise Refused('no_key', 'Tailscale does not accept the saved key. Next step: run cloud-keys --check on Main.')
            self.bearer = token
            self.secrets.append(token)
        return self.bearer

    def send(self, service, method, path, body=None, kind='application/json', if_match=None, accept='application/json'):
        """(status, headers, bytes). Fixed hosts, no redirects, no proxies; any change must be in WRITES."""
        if not PATH.fullmatch(path) or re.search(r'/\.{1,2}(?:/|$)', path.partition('?')[0]) or \
                not (method == 'GET' or any(m == method and re.fullmatch(p, path) for m, p in WRITES[service])):
            raise Refused('not_allowed', NEVER)
        headers = {'Accept': accept, 'User-Agent': 'cloud-key-helper', 'Authorization': 'Bearer ' + self._token(service)}
        if body is not None:
            headers['Content-Type'] = kind
        if if_match:
            headers['If-Match'] = if_match
        host, base = (self.cloud.CF, self.cloud.CF_BASE) if service == 'cloudflare' else (self.cloud.TS, self.cloud.TS_BASE)
        status, reply_headers, raw = self.cloud.fetch_all(method, host, base + path, headers, body)
        if status >= 500 or status == 429:
            raise self.cloud.Offline()
        return status, reply_headers, raw

    def reason(self, service, status, raw):
        """A short, masked reason from an error answer."""
        try:
            data = json.loads(raw or b'null')
        except (ValueError, RecursionError):
            data = None
        said = ''
        if isinstance(data, dict):
            errors = data.get('errors')
            said = '; '.join(str(e.get('message') if isinstance(e, dict) else e) for e in errors[:5]) if isinstance(errors, list) and errors \
                else str(data.get('message') or '')
        said = f': {plain(self.clean(said))[:300]}' if said else ''
        return f'{self.cloud.SERVICES[service]} answered {status}{said}'

    def get(self, service, path, missing_ok=False):
        status, _, raw = self.send(service, 'GET', path)
        if status == 404 and missing_ok:
            return None
        try:
            data = json.loads(raw or b'null')
        except (ValueError, RecursionError):
            data = None
        if status != 200 or not isinstance(data, dict) or data.get('success') is False:
            raise Refused('service_error', f'The present state could not be read. {self.reason(service, status, raw)}')
        return data.get('result') if service == 'cloudflare' else data

    def policy(self):
        """(HuJSON text exactly as stored, with comments, and its ETag)."""
        status, headers, raw = self.send('tailscale', 'GET', '/tailnet/-/acl', accept='application/hujson')
        if status != 200 or not headers.get('etag'):
            raise Refused('service_error', f'The present policy could not be read. {self.reason("tailscale", status, raw)}')
        try:
            return raw.decode(), headers['etag']
        except UnicodeDecodeError:
            raise Refused('service_error', 'The present policy is not text.') from None

    def test_policy(self, text):
        """Why Tailscale would not accept this policy, or ''."""
        status, _, raw = self.send('tailscale', 'POST', '/tailnet/-/acl/validate', text.encode(), 'application/hujson')
        try:
            data = json.loads(raw or b'null')
        except ValueError:
            data = None
        if status == 200 and not (isinstance(data, dict) and data.get('message')):
            return ''
        details = data.get('data') if isinstance(data, dict) else None
        return plain(self.clean(self.reason('tailscale', status, raw) + (f' {json.dumps(details)}' if details else '')))[:1500]

    def write(self, service, send):
        """The answer of the one change. Raises Refused when it was clearly not done, Unknown when that is not clear."""
        body = send['body'].encode() if send['body'] is not None else None
        try:
            status, _, raw = self.send(service, send['method'], send['path'], body, send['type'], send['if_match'])
        except self.cloud.Offline:
            raise Unknown() from None
        if status == 412:
            raise Refused('changed', 'It was changed by someone else in the same moment, so nothing was written. Ask for it again.')
        try:
            data = json.loads(raw or b'null')
        except (ValueError, RecursionError):
            data = None
        if not 200 <= status < 300 or (isinstance(data, dict) and data.get('success') is False):
            raise Refused('service_error', f'It was not done. {self.reason(service, status, raw)}')
        if service == 'cloudflare':
            data = data.get('result') if isinstance(data, dict) else None
        return data if isinstance(data, dict) else {}


# -- text for the owner ------------------------------------------------------------------------------------------------

def plain(value):
    """One line of text with every invisible or direction-changing character shown as \\uXXXX."""
    return ''.join(c if c == ' ' or unicodedata.category(c)[0] not in 'CZ' else f'\\u{ord(c):04x}' for c in str(value))


def quote(value):
    return f'"{plain(value)}"'


def unified(old, new, name):
    return '\n'.join(difflib.unified_diff([plain(x) for x in old], [plain(x) for x in new], f'{name} (now)', f'{name} (after)',
                                          lineterm='', n=3))


def hujson(text, openings=None):
    """The value of a HuJSON text (JSON with comments and trailing commas), or Refused. Repeated names are refused: they
    would let the text say two things."""
    def pairs(items):
        if len({k for k, _ in items}) != len(items):
            raise ValueError
        return dict(items)
    out, at, depth, name = [], 0, 0, None
    try:
        while at < len(text):
            char, two = text[at], text[at:at + 2]
            if two == '//':
                end = text.find('\n', at)
                at = len(text) if end < 0 else end
            elif two == '/*':
                at = text.index('*/', at + 2) + 2
                out.append(' ')
            elif char == '"':
                end = at + 1
                while text[end] != '"':
                    end += 2 if text[end] == '\\' else 1
                if openings is not None and depth == 1:
                    name = json.loads(text[at:end + 1])
                out.append(text[at:end + 1])
                at = end + 1
            else:
                if char in '[{':
                    if openings is not None and depth <= 1:
                        openings[name] = at + 1  # insert inside the outer object or a named section, keeping comments
                    depth += 1
                if char in ']}':
                    depth -= 1
                    last = next((i for i in range(len(out) - 1, -1, -1) if not out[i].isspace()), None)
                    if last is not None and out[last] == ',':
                        del out[last:]
                out.append(char)
                at += 1
        value = json.loads(''.join(out), object_pairs_hook=pairs)
    except (ValueError, IndexError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise Refused('invalid', 'The policy is not valid HuJSON (or a name appears twice in one object).')
    return value


# -- argument rules ----------------------------------------------------------------------------------------------------

def match(pattern, what):
    def rule(value):
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise Refused('invalid', f'must be {what}')
        return value
    return rule


def words(limit, empty=False):
    def rule(value):
        if not isinstance(value, str) or len(value) > limit or (not value.strip() and not empty) or plain(value) != value:
            raise Refused('invalid', f'must be one line of ordinary text, at most {limit} characters')
        return value.strip()
    return rule


def number(low, high):
    def rule(value):
        if type(value) is not int or not low <= value <= high:
            raise Refused('invalid', f'must be a whole number from {low} to {high}')
        return value
    return rule


def yes_no(value):
    if not isinstance(value, bool):
        raise Refused('invalid', 'must be true or false')
    return value


def one_of(*options):
    def rule(value):
        if not isinstance(value, str) or value not in options:
            raise Refused('invalid', f'must be one of {", ".join(options)}')
        return value
    return rule


def list_of(rule, low, high):
    def check(value):
        if not isinstance(value, list) or not low <= len(value) <= high:
            raise Refused('invalid', f'must be a list of {low} to {high} entries')
        found = [rule(v) for v in value]
        if len({json.dumps(v, sort_keys=True) for v in found}) != len(found):
            raise Refused('invalid', 'names the same entry twice')
        return found
    return check


def any_value(value):
    return value


def network(value):
    try:
        if isinstance(value, str):
            return str(ipaddress.ip_network(value))
    except ValueError:
        pass
    raise Refused('invalid', 'must be a network such as 192.0.2.0/24 (no host bits)')


def policy_text(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode('utf-8', 'surrogatepass')) > POLICY_LIMIT:
        raise Refused('invalid', f'must be the whole policy as HuJSON text, at most {POLICY_LIMIT} bytes')
    try:
        value.encode()
    except UnicodeEncodeError:
        raise Refused('invalid', 'is not valid text') from None
    return value


def web_domain(value):
    if not isinstance(value, str) or len(value) > 500 or not re.fullmatch(
            r'(?:\*\.)?(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?:/[A-Za-z0-9_.*/-]*)?', value) or '..' in value:
        raise Refused('invalid', 'must be a name such as app.example.com or app.example.com/path')
    return value


DURATION = match(r'(?:0|[1-9][0-9]{0,4}(?:\.[0-9])?(?:ms|s|m|h))(?:[0-9]{1,4}(?:s|m))*', 'a time such as 30m or 24h')
TAG = match(r'tag:[a-z][a-z0-9-]{0,49}', 'a tag such as tag:server')
UUID_RULE = match(UUID, 'an id such as 01234567-89ab-cdef-0123-456789abcdef')
ID_RULE = match(ID, 'a 32-character Cloudflare id')
DEVICE = match(NODE, 'a Tailscale device id')
VM = match(r'[A-Za-z0-9_][A-Za-z0-9_.+-]{0,99}', 'the name of a VM of Main: letters, digits and _ . + -')
RULE_ACTIONS = ('block', 'managed_challenge', 'js_challenge', 'challenge', 'log')
ACCESS_MODES = ('block', 'managed_challenge', 'js_challenge', 'challenge', 'whitelist')

# Who a Cloudflare Access policy talks about: selector -> its fields.
WHO = {'email': {'email': words(320)}, 'email_domain': {'domain': words(253)}, 'email_list': {'id': UUID_RULE}, 'everyone': {},
       'ip': {'ip': network}, 'ip_list': {'id': UUID_RULE}, 'group': {'id': UUID_RULE}, 'geo': {'country_code': match('[A-Z][A-Z0-9]', 'a country code')},
       'service_token': {'token_id': UUID_RULE}, 'any_valid_service_token': {}, 'certificate': {}, 'common_name': {'common_name': words(253)},
       'auth_method': {'auth_method': words(40)}, 'login_method': {'id': UUID_RULE}, 'device_posture': {'integration_uid': UUID_RULE},
       'github-organization': {'name': words(100), 'identity_provider_id': UUID_RULE}, 'gsuite': {'email': words(320), 'identity_provider_id': UUID_RULE},
       'azureAD': {'id': words(100), 'identity_provider_id': UUID_RULE}, 'okta': {'name': words(200), 'identity_provider_id': UUID_RULE},
       'saml': {'attribute_name': words(200), 'attribute_value': words(500), 'identity_provider_id': UUID_RULE}}


def who(value):
    kind = next(iter(value)) if isinstance(value, dict) and len(value) == 1 else None
    if kind not in WHO or not isinstance(value[kind], dict) or set(value[kind]) != set(WHO[kind]):
        raise Refused('invalid', 'each entry is one of ' + ', '.join(f'{k}{{{", ".join(v)}}}' for k, v in WHO.items()))
    return {kind: {k: rule(value[kind][k]) for k, rule in WHO[kind].items()}}


ORIGIN = {'connectTimeout': number(0, 600), 'tlsTimeout': number(0, 600), 'tcpKeepAlive': number(0, 3600), 'keepAliveTimeout': number(0, 3600),
          'keepAliveConnections': number(0, 10000), 'noHappyEyeballs': yes_no, 'noTLSVerify': yes_no, 'disableChunkedEncoding': yes_no,
          'http2Origin': yes_no, 'httpHostHeader': words(253), 'originServerName': words(253), 'caPool': words(500),
          'proxyType': one_of('', 'socks')}


def origin_request(value):
    if not isinstance(value, dict) or (unknown := sorted(set(value) - {*ORIGIN, 'access'}, key=str)):
        raise Refused('invalid', f'originRequest has unknown fields ({plain(", ".join(map(str, unknown)))})' if isinstance(value, dict) else
                      'originRequest must be an object')
    checked = {k: ORIGIN[k](v) for k, v in value.items() if k != 'access'}
    if (access := value.get('access')) is not None:
        if not isinstance(access, dict) or set(access) != {'required', 'teamName', 'audTag'}:
            raise Refused('invalid', 'originRequest.access needs required, teamName and audTag')
        checked['access'] = {'required': yes_no(access['required']), 'teamName': words(100)(access['teamName']),
                             'audTag': list_of(match('[0-9a-f]{64}', 'a 64-character audience tag'), 1, 20)(access['audTag'])}
    return checked


def tunnel_config(value):
    if not isinstance(value, dict) or 'ingress' not in value or set(value) - {'ingress', 'originRequest'}:
        raise Refused('invalid', 'must be {"ingress": [...]} and optionally "originRequest"')
    rules = value['ingress']
    if not isinstance(rules, list) or not 1 <= len(rules) <= 200:
        raise Refused('invalid', 'ingress must be a list of 1 to 200 entries')
    checked = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or 'service' not in rule or set(rule) - {'hostname', 'path', 'service', 'originRequest'}:
            raise Refused('invalid', 'each ingress entry has service and optionally hostname, path, originRequest')
        last = index == len(rules) - 1
        if last == bool(rule.get('hostname') or rule.get('path')):
            raise Refused('invalid', 'the last ingress entry (and only that one) must have no hostname and no path')
        new = {'service': match(r'http_status:[1-5][0-9]{2}|hello_world|unix:/[A-Za-z0-9_./-]{1,200}|'
                                r'(?:https?|tcp|ssh|rdp|smb)://[A-Za-z0-9_.\[\]:-]{1,300}(?:/[A-Za-z0-9_./-]*)?',
                                'a service such as http://localhost:8080 or http_status:404')(rule['service'])}
        if rule.get('hostname'):
            new['hostname'] = web_domain(rule['hostname']).partition('/')[0]
        if rule.get('path'):
            new['path'] = words(500)(rule['path'])
        if rule.get('originRequest'):
            new['originRequest'] = origin_request(rule['originRequest'])
        checked.append(new)
    return {'ingress': checked, **({'originRequest': origin_request(value['originRequest'])} if value.get('originRequest') else {})}


# Zone settings: name -> allowed values, weakest first where the order means something (None: any order).
ON_OFF = ('off', 'on')
SETTINGS = {
    'ssl': (('off', 'flexible', 'full', 'strict', 'origin_pull'), True), 'min_tls_version': (('1.0', '1.1', '1.2', '1.3'), True),
    'tls_1_3': (('off', 'on', 'zrt'), False), 'tls_client_auth': (ON_OFF, True), 'always_use_https': (ON_OFF, True),
    'automatic_https_rewrites': (ON_OFF, True), 'opportunistic_encryption': (ON_OFF, True), 'opportunistic_onion': (ON_OFF, False),
    'security_level': (('off', 'essentially_off', 'low', 'medium', 'high', 'under_attack'), True), 'browser_check': (ON_OFF, True),
    'waf': (ON_OFF, True), 'email_obfuscation': (ON_OFF, True), 'server_side_exclude': (ON_OFF, True), 'hotlink_protection': (ON_OFF, True),
    'replace_insecure_js': (ON_OFF, True), 'privacy_pass': (ON_OFF, False), 'websockets': (ON_OFF, False), 'ipv6': (ON_OFF, False),
    'ip_geolocation': (ON_OFF, False), 'true_client_ip_header': (ON_OFF, False), '0rtt': (ON_OFF, False), 'http2': (ON_OFF, False),
    'pseudo_ipv4': (('off', 'add_header', 'overwrite_header'), False), 'orange_to_orange': (ON_OFF, False), 'ech': (ON_OFF, True),
    'response_buffering': (ON_OFF, False), 'prefetch_preload': (ON_OFF, False), 'origin_error_page_pass_thru': (ON_OFF, False),
    'image_resizing': (('off', 'on', 'open'), False), 'origin_max_http_version': (('1', '2'), False),
}
# Lowering one of these lets in visitors or connections that are stopped now. The other settings change speed or content.
GATES = ('ssl', 'min_tls_version', 'tls_client_auth', 'always_use_https', 'security_level', 'browser_check', 'waf', 'hotlink_protection')
SPECIAL_SETTINGS = {
    'challenge_ttl': number(300, 31536000), 'max_upload': number(1, 1000), 'proxy_read_timeout': number(1, 6000),
    'ciphers': list_of(match('[A-Z0-9_-]{5,60}', 'a cipher name'), 0, 50),
}
HSTS = {'enabled': yes_no, 'max_age': number(0, 63072000), 'include_subdomains': yes_no, 'preload': yes_no, 'nosniff': yes_no}


def setting_value(name, value):
    if name in SETTINGS:
        return one_of(*SETTINGS[name][0])(value)
    if name in SPECIAL_SETTINGS:
        return SPECIAL_SETTINGS[name](value)
    inner = value.get('strict_transport_security') if isinstance(value, dict) and set(value) == {'strict_transport_security'} else None
    if not isinstance(inner, dict) or set(inner) != set(HSTS):  # security_header
        raise Refused('invalid', f'must be {{"strict_transport_security": {{{", ".join(HSTS)}}}}}')
    return {'strict_transport_security': {k: rule(inner[k]) for k, rule in HSTS.items()}}


ZONE_ARG, ACCOUNT_ARG = {'zone_id': ID_RULE}, {'account_id': ID_RULE}
DNS_ARGS = {'name': any_value, 'content': any_value, 'ttl': any_value, 'proxied': any_value, 'priority': any_value, 'comment': words(100, empty=True)}
RULE_ARGS = {'description': words(500), 'expression': words(4096), 'action': one_of(*RULE_ACTIONS), 'enabled': yes_no}
APP_ARGS = {'name': words(200), 'domain': web_domain, 'session_duration': DURATION, 'allowed_idps': list_of(UUID_RULE, 0, 50),
            'auto_redirect_to_identity': yes_no, 'app_launcher_visible': yes_no}
POLICY_ARGS = {'name': words(200), 'decision': one_of('allow', 'deny', 'non_identity', 'bypass'), 'include': list_of(who, 1, 100),
               'exclude': list_of(who, 0, 100), 'require': list_of(who, 0, 100), 'precedence': number(1, 1000), 'session_duration': DURATION}
POLICY_ID = {**ACCOUNT_ARG, 'app_id': UUID_RULE, 'policy_id': UUID_RULE}

# operation -> (service, arguments, optional ones, what it does). Its code is Planner.<operation>.
OPERATIONS = {
    'tailscale_set_policy': ('tailscale', {'policy': policy_text}, (), 'replace the whole access policy (HuJSON text, comments kept)'),
    'tailscale_authorize_device': ('tailscale', {'device_id': DEVICE, 'authorized': yes_no}, (), 'let a device in or shut it out'),
    'tailscale_set_device_tags': ('tailscale', {'device_id': DEVICE, 'tags': list_of(TAG, 1, 20)}, (), 'set the tags of a device'),
    'tailscale_set_device_routes': ('tailscale', {'device_id': DEVICE, 'routes': list_of(network, 0, 100)}, (), 'set the enabled subnet routes of a device'),
    'tailscale_set_key_expiry': ('tailscale', {'device_id': DEVICE, 'disabled': yes_no}, (), 'switch the key expiry of a device off or on'),
    'tailscale_rename_device': ('tailscale', {'device_id': DEVICE, 'name': match('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', 'a short machine name')}, (), 'rename a device'),
    'tailscale_expire_device': ('tailscale', {'device_id': DEVICE}, (), 'expire the key of a device now'),
    'tailscale_delete_device': ('tailscale', {'device_id': DEVICE}, (), 'remove a device from the tailnet'),
    'tailscale_create_auth_key': ('tailscale', {'target': VM, 'tag': TAG, 'expiry_seconds': number(60, 3600)}, ('expiry_seconds',),
                                  'join a VM of Main under a tag the policy has already (cloud op connect also adds the tag)'),
    'tailscale_revoke_auth_key': ('tailscale', {'key_id': DEVICE}, (), 'revoke an auth key'),
    'cloudflare_add_dns_record': ('cloudflare', {**ZONE_ARG, 'type': any_value, **DNS_ARGS}, ('ttl', 'proxied', 'priority', 'comment'), 'add a DNS record'),
    'cloudflare_update_dns_record': ('cloudflare', {**ZONE_ARG, 'record_id': ID_RULE, **DNS_ARGS}, tuple(DNS_ARGS), 'change a DNS record'),
    'cloudflare_delete_dns_record': ('cloudflare', {**ZONE_ARG, 'record_id': ID_RULE}, (), 'delete a DNS record'),
    'cloudflare_set_zone_setting': ('cloudflare', {**ZONE_ARG, 'setting': one_of(*SETTINGS, *SPECIAL_SETTINGS, 'security_header'), 'value': any_value}, (),
                                    'change an SSL, security or other zone setting'),
    'cloudflare_add_firewall_rule': ('cloudflare', {**ZONE_ARG, **RULE_ARGS}, (), 'add a custom firewall rule (last in the list)'),
    'cloudflare_update_firewall_rule': ('cloudflare', {**ZONE_ARG, 'rule_id': ID_RULE, **RULE_ARGS}, tuple(RULE_ARGS), 'change a custom firewall rule'),
    'cloudflare_delete_firewall_rule': ('cloudflare', {**ZONE_ARG, 'rule_id': ID_RULE}, (), 'delete a custom firewall rule'),
    'cloudflare_add_access_rule': ('cloudflare', {**ZONE_ARG, 'mode': one_of(*ACCESS_MODES), 'target': one_of('ip', 'ip6', 'ip_range', 'asn', 'country'),
                                                  'value': words(60), 'notes': words(500, empty=True)}, ('notes',), 'add an IP access rule'),
    'cloudflare_update_access_rule': ('cloudflare', {**ZONE_ARG, 'rule_id': ID_RULE, 'mode': one_of(*ACCESS_MODES), 'notes': words(500, empty=True)},
                                      ('mode', 'notes'), 'change an IP access rule'),
    'cloudflare_delete_access_rule': ('cloudflare', {**ZONE_ARG, 'rule_id': ID_RULE}, (), 'delete an IP access rule'),
    'cloudflare_create_tunnel': ('cloudflare', {**ACCOUNT_ARG, 'name': words(100)}, (), 'create a tunnel (configured at Cloudflare)'),
    'cloudflare_rename_tunnel': ('cloudflare', {**ACCOUNT_ARG, 'tunnel_id': UUID_RULE, 'name': words(100)}, (), 'rename a tunnel'),
    'cloudflare_set_tunnel_config': ('cloudflare', {**ACCOUNT_ARG, 'tunnel_id': UUID_RULE, 'config': tunnel_config}, (), 'replace what a tunnel publishes'),
    'cloudflare_delete_tunnel': ('cloudflare', {**ACCOUNT_ARG, 'tunnel_id': UUID_RULE}, (), 'delete a tunnel'),
    'cloudflare_create_access_app': ('cloudflare', {**ACCOUNT_ARG, **APP_ARGS}, tuple(APP_ARGS)[2:], 'create a self-hosted Access app'),
    'cloudflare_update_access_app': ('cloudflare', {**ACCOUNT_ARG, 'app_id': UUID_RULE, **APP_ARGS}, tuple(APP_ARGS), 'change a self-hosted Access app'),
    'cloudflare_delete_access_app': ('cloudflare', {**ACCOUNT_ARG, 'app_id': UUID_RULE}, (), 'delete an Access app'),
    'cloudflare_create_access_policy': ('cloudflare', {**ACCOUNT_ARG, 'app_id': UUID_RULE, **POLICY_ARGS},
                                        ('app_id', 'exclude', 'require', 'precedence', 'session_duration'), 'create an Access policy (reusable without app_id)'),
    'cloudflare_update_access_policy': ('cloudflare', {**POLICY_ID, **POLICY_ARGS}, ('app_id', *POLICY_ARGS), 'change an Access policy'),
    'cloudflare_delete_access_policy': ('cloudflare', POLICY_ID, ('app_id',), 'delete an Access policy'),
    'cloudflare_delete_worker': ('cloudflare', {**ACCOUNT_ARG, 'name': match(SLUG, 'a Worker name')}, (), 'delete a Worker'),
    'cloudflare_delete_pages_project': ('cloudflare', {**ACCOUNT_ARG, 'name': match(SLUG, 'a Pages project name')}, (), 'delete a Pages project'),
}
# Put saved state back; only the approver's own undo records can ask for these, never a request.
UNDO_ONLY = {'restore_dns_record': 'cloudflare', 'restore_zone_setting': 'cloudflare', 'restore_firewall_rule': 'cloudflare',
             'reset_firewall_rule': 'cloudflare', 'restore_tunnel_config': 'cloudflare', 'restore_access_app': 'cloudflare',
             'reset_access_app': 'cloudflare', 'restore_access_policy': 'cloudflare', 'reset_access_policy': 'cloudflare'}
CHANGE_NEEDS_ONE = {name: optional for name, (_, _, optional, _) in OPERATIONS.items() if '_update_' in name}


def check_vm(vm, tag=None, ports=None):
    """The checked arguments of the VM job (cloud_vm.py): (name, tag or None, ports or None)."""
    checked = []
    for name, rule, value in (('vm', VM, vm), ('tag', TAG, tag), ('ports', list_of(number(1, 65535), 1, 10), ports)):
        try:
            checked.append(None if value is None and name != 'vm' else rule(value))
        except Refused as problem:
            raise Refused('invalid', f'{name}: {problem}') from None
    return checked


def describe():
    return {name: {'args': list(spec), 'optional': list(optional), 'does': does} for name, (_, spec, optional, does) in OPERATIONS.items()}


def check(operation, args):
    """The checked arguments of a listed operation."""
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise Refused('not_allowed', NEVER)
    _, spec, optional, _ = OPERATIONS[operation]
    if not isinstance(args, dict) or (unknown := sorted(map(str, set(args) - set(spec)))):
        raise Refused('invalid', f'{operation} does not take {plain(", ".join(unknown))[:200]}' if isinstance(args, dict) else 'args must be an object')
    if missing := sorted(set(spec) - set(args) - set(optional)):
        raise Refused('invalid', f'{operation} needs {", ".join(missing)}')
    changes = [k for k in CHANGE_NEEDS_ONE.get(operation, ()) if k != 'app_id']
    if changes and not set(changes) & set(args):
        raise Refused('invalid', f'{operation} needs at least one of {", ".join(changes)}')
    checked = {}
    for name in spec:
        if name in args:
            try:
                checked[name] = spec[name](args[name])
            except Refused as problem:
                raise Refused('invalid', f'{name}: {problem}') from None
    return checked


# -- the operations ----------------------------------------------------------------------------------------------------

NO_UNDO = 'Cannot be undone.'
CAN_UNDO = 'Can be undone: the previous state is saved on Main first.'
DEVICE_FIELDS = ('id', 'nodeId', 'name', 'hostname', 'os', 'user', 'addresses', 'authorized', 'tags', 'keyExpiryDisabled', 'expires',
                 'isExternal', 'advertisedRoutes', 'enabledRoutes')
DNS_RAW = ('type', 'name', 'content', 'data', 'ttl', 'proxied', 'priority', 'comment', 'tags', 'settings')
RULE_FIELDS = ('action', 'action_parameters', 'expression', 'description', 'enabled', 'logging', 'ratelimit', 'exposed_credential_check', 'ref')
APP_FIELDS = ('name', 'domain', 'type', 'destinations', 'session_duration', 'allowed_idps', 'auto_redirect_to_identity', 'app_launcher_visible',
              'allow_authenticate_via_warp', 'allow_iframe', 'cors_headers', 'custom_deny_message', 'custom_deny_url',
              'custom_non_identity_deny_url', 'custom_pages', 'enable_binding_cookie', 'http_only_cookie_attribute', 'logo_url',
              'options_preflight_bypass', 'path_cookie_attribute', 'read_service_tokens_from_header', 'same_site_cookie_attribute',
              'service_auth_401_redirect', 'skip_interstitial', 'tags')
APP_READ_ONLY = ('id', 'uid', 'aud', 'created_at', 'updated_at', 'policies', 'self_hosted_domains', 'domain_type')
POLICY_FIELDS = ('name', 'decision', 'include', 'exclude', 'require', 'precedence', 'session_duration', 'approval_required', 'approval_groups',
                 'purpose_justification_required', 'purpose_justification_prompt', 'isolation_required')
POLICY_READ_ONLY = ('id', 'uid', 'created_at', 'updated_at', 'reusable', 'app_count')


def keep(value, names):
    return {k: value[k] for k in names if value.get(k) is not None}


def request(method, path, body=None):
    return {'method': method, 'path': path, 'body': None if body is None else json.dumps(body, sort_keys=True), 'type': 'application/json',
            'if_match': None}


class Planner:
    def __init__(self, api, risk, dns, guests=None, address=''):
        self.api, self.risk, self.dns, self.guests, self.address = api, risk, dns, guests, address
        self.hidden = False

    def draft(self, operation, args, undo=False):
        """The Draft of one operation from the live state. `undo` marks the saved arguments of an undo record: they are the
        service's own earlier state, may use UNDO_ONLY operations and may contain what a request may not."""
        self.hidden = False
        if not undo:
            args = check(operation, args)
        elif operation not in UNDO_ONLY and operation not in OPERATIONS:
            raise Refused('not_allowed', NEVER)
        self.api.key('tailscale' if operation.startswith('tailscale_') else 'cloudflare')
        text = json.dumps(args, ensure_ascii=False)
        if not undo and self.api.clean(text) != text:
            raise Refused('invalid', 'This contains something that looks like a key or token. It could not be shown to the owner, so it is refused.')
        try:
            draft = getattr(self, operation)(**args)
        except self.dns.Refused as problem:
            raise Refused('invalid', str(problem)) from None
        shown = [self.api.clean(t) for t in (draft.summary, draft.diff, *draft.warnings)]
        if self.hidden or shown != [draft.summary, draft.diff, *draft.warnings]:
            shown.append('Text that looks like a key or token is shown as ***.')
        draft.summary, draft.diff, draft.warnings = shown[0], shown[1], shown[2:]
        return draft

    # helpers

    def cf(self, path, missing_ok=False):
        return self.api.get('cloudflare', path, missing_ok)

    def object(self, path, what):
        found = self.cf(path, missing_ok=True)
        if not isinstance(found, dict) or not found:
            raise Refused('not_found', f'Cloudflare has no such {what}.')
        return found

    def rows(self, path):
        found = self.cf(path)
        if found is not None and not isinstance(found, list):
            raise Refused('service_error', 'Cloudflare gave an unexpected answer.')
        return [r for r in found or [] if isinstance(r, dict)]

    def zone(self, zone_id):
        found = self.object(f'/zones/{zone_id}', 'zone')
        if found.get('id') != zone_id or not found.get('name'):
            raise Refused('service_error', 'Cloudflare gave an unexpected answer for this zone.')
        return found['name']

    def account(self, account_id):
        return f'Cloudflare account {quote(self.object(f"/accounts/{account_id}", "account").get("name"))}'

    def view(self, value):
        """Pretty JSON lines with secret fields and key-shaped text masked."""
        masked = self.api.cloud.mask(value, self.api.secrets)
        self.hidden = self.hidden or masked != value
        return json.dumps(masked, indent=2, sort_keys=True, ensure_ascii=False).split('\n')

    def difference(self, old, new, name):
        if old is None or new is None:
            sign, value = ('+ ', new) if old is None else ('- ', old)
            return '\n'.join(sign + plain(line) for line in self.view(value))
        return unified(self.view(old), self.view(new), name)

    @staticmethod
    def changed(old, new):
        if old == new:
            raise Refused('nothing_to_do', 'It already is like this; there is nothing to change.')

    # Tailscale

    def tailscale_set_policy(self, policy):
        new = hujson(policy)
        if problem := self.api.test_policy(policy):
            raise Refused('invalid', f'Tailscale does not accept this policy. {problem}')
        text, etag = self.api.policy()
        self.changed(text, policy)
        old = hujson(text)
        sections = sorted(k for k in {*old, *new} if old.get(k) != new.get(k))
        what = f'The rules change in: {", ".join(plain(s) for s in sections)}.' if sections else 'Only comments or layout change; the rules stay the same.'
        return Draft(
            {'policy': text, 'etag': etag},
            {'method': 'POST', 'path': '/tailnet/-/acl', 'body': policy, 'type': 'application/hujson', 'if_match': etag},
            f'Replace the Tailscale access policy (who may reach what in the tailnet). {what}',
            unified(text.split('\n'), policy.split('\n'), 'policy'), 'yes',
            CAN_UNDO + ' The old text comes back exactly, comments included.', self.risk.acl_findings(old, new),
            {'operation': 'tailscale_set_policy', 'args': {'policy': text}})

    def device(self, device_id):
        found = self.api.get('tailscale', f'/device/{device_id}?fields=all', missing_ok=True)
        if not found or not found.get('name'):
            raise Refused('not_found', 'Tailscale has no such device.')
        found = {k: sorted(found[k]) if isinstance(found.get(k), list) else found.get(k) for k in DEVICE_FIELDS}
        owner = f'tagged {", ".join(found["tags"])}' if found['tags'] else f'of {found["user"]}'
        warnings = ['This is the machine Bot Boss itself runs on: you could lose access to it.'] if self.address and \
            str(found['name']).rstrip('.').lower() == self.address else []
        return found, f'device {quote(found["name"])} ({plain(owner)}, {plain(found["os"])}, id {device_id})', warnings

    def tailscale_authorize_device(self, device_id, authorized):
        old, label, warnings = self.device(device_id)
        self.changed(bool(old['authorized']), authorized)
        if authorized:
            warnings = ['Lets this device into the tailnet with whatever the policy allows it.']
        return Draft(old, request('POST', f'/device/{device_id}/authorized', {'authorized': authorized}),
                     f'{"Let" if authorized else "Shut"} the {label} {"into" if authorized else "out of"} the tailnet.',
                     unified([f'authorized: {bool(old["authorized"])}'], [f'authorized: {authorized}'], 'device'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'tailscale_authorize_device', 'args': {'device_id': device_id, 'authorized': not authorized}})

    def tailscale_set_device_tags(self, device_id, tags):
        old, label, warnings = self.device(device_id)
        before, tags = sorted(old['tags'] or []), sorted(tags)
        self.changed(before, tags)
        if added := [t for t in tags if t not in before]:
            warnings.append(f'The device gets everything the policy allows {", ".join(added)}.')
        if before:
            undo = 'yes', CAN_UNDO, {'operation': 'tailscale_set_device_tags', 'args': {'device_id': device_id, 'tags': before}}
        else:
            undo = 'no', ('Cannot be undone here: a tagged device no longer belongs to a person. To go back, sign in again on the device itself.'), None
        return Draft(old, request('POST', f'/device/{device_id}/tags', {'tags': tags}),
                     f'Set the tags of the {label} to {", ".join(tags)} (now: {", ".join(map(plain, before)) or "none"}).',
                     unified(before, tags, 'tags'), undo[0], undo[1], warnings, undo[2])

    def tailscale_set_device_routes(self, device_id, routes):
        old, label, warnings = self.device(device_id)
        before, routes = sorted(old['enabledRoutes'] or []), sorted(routes)
        self.changed(before, routes)
        if missing := [r for r in routes if r not in (old['advertisedRoutes'] or [])]:
            warnings.append(f'The device does not offer {", ".join(missing)} now; that takes effect as soon as it does.')
        if added := [r for r in routes if r not in before]:
            exits = [r for r in added if r in ('0.0.0.0/0', '::/0')]
            warnings.append('Lets this device carry the internet traffic of others (exit node).' if exits else
                            f'Opens these networks through the device to everyone the policy allows: {", ".join(added)}.')
        return Draft(old, request('POST', f'/device/{device_id}/routes', {'routes': routes}),
                     f'Set the enabled routes of the {label} to {", ".join(routes) or "none"} (now: {", ".join(map(plain, before)) or "none"}).',
                     unified(before, routes, 'routes'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'tailscale_set_device_routes', 'args': {'device_id': device_id, 'routes': before}})

    def tailscale_set_key_expiry(self, device_id, disabled):
        old, label, warnings = self.device(device_id)
        before = bool(old['keyExpiryDisabled'])
        self.changed(before, disabled)
        warnings = ['The device then stays signed in for ever, also if it is lost or stolen, until you remove it.'] if disabled else warnings
        return Draft(old, request('POST', f'/device/{device_id}/key', {'keyExpiryDisabled': disabled}),
                     f'Switch key expiry {"off" if disabled else "on"} for the {label}.' + ('' if disabled else
                     f' Its key expires at {plain(old["expires"])}; if that has passed it must sign in again.'),
                     unified([f'key expiry disabled: {before}'], [f'key expiry disabled: {disabled}'], 'device'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'tailscale_set_key_expiry', 'args': {'device_id': device_id, 'disabled': before}})

    def tailscale_rename_device(self, device_id, name):
        old, label, warnings = self.device(device_id)
        before, _, rest = str(old['name']).partition('.')
        self.changed(before, name)
        if warnings:
            warnings.append('The address of Bot Boss changes.')
        new = f'{name}.{rest}' if rest else name
        asks = ACCESS if warnings or new.rstrip('.').lower() == self.address else ''
        return Draft(old, request('POST', f'/device/{device_id}/name', {'name': name}),
                     f'Rename the {label} to {quote(new)}. Links and scripts that use the old name stop working.',
                     unified([before], [name], 'name'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'tailscale_rename_device', 'args': {'device_id': device_id, 'name': before}}, asks=asks)

    def tailscale_expire_device(self, device_id):
        old, label, warnings = self.device(device_id)
        return Draft(old, request('POST', f'/device/{device_id}/expire'),
                     f'Expire the key of the {label} now. It is disconnected until someone signs in again on the device itself.',
                     '- key valid\n+ key expired', 'no', 'Cannot be undone from here: someone must sign in again on the device itself.', warnings)

    def tailscale_delete_device(self, device_id):
        old, label, warnings = self.device(device_id)
        return Draft(old, request('DELETE', f'/device/{device_id}'), f'Remove the {label} from the tailnet.', self.difference(old, None, 'device'),
                     'no', 'Cannot be undone: to come back the device must join again, and gets a new id and maybe a new address.', warnings)

    def tailscale_create_auth_key(self, target, tag, expiry_seconds=600):
        found = self.guests.find(target)
        policy, _ = self.api.policy()
        owners = hujson(policy).get('tagOwners')
        if not isinstance(owners, dict) or tag not in owners:
            raise Refused('invalid', f'The Tailscale policy does not define {tag}. Next step: cloud op connect with this VM and tag adds it with the same one question.')
        return self.joining(found, tag, expiry_seconds)

    def joining(self, found, tag, expiry_seconds):
        self.guests.ready(found)  # refuses before any key exists
        body = {'keyType': 'auth', 'description': 'linko ' + re.sub('[^A-Za-z0-9-]', '-', found["domain"])[:44], 'expirySeconds': expiry_seconds, 'capabilities': {'devices': {'create': {
            'reusable': False, 'ephemeral': False, 'preauthorized': True, 'tags': [tag]}}}}
        return Draft({'target': found, 'tag': tag, 'joined': False}, request('POST', '/tailnet/-/keys', body),
                     f'Join the VM {quote(found["domain"])} ({found["where"]}) to the tailnet as {tag}. Main creates a key for one use that is valid for '
                     f'{expiry_seconds} seconds, gives it directly to the VM and shows it to nobody. If joining fails the key is revoked at once.',
                     self.difference(None, body, 'key'), 'no',
                     'Undo is not automatic: to take the VM out again, delete its device. The key itself is used up by joining.',
                     [f'The VM gets everything the policy allows {tag}, without another confirmation.'], kind='auth_key')

    def tailscale_revoke_auth_key(self, key_id):
        found = self.api.get('tailscale', f'/tailnet/-/keys/{key_id}', missing_ok=True)
        if not found:
            raise Refused('not_found', 'Tailscale has no such key.')
        create = ((found.get('capabilities') or {}).get('devices') or {}).get('create')
        if found.get('keyType', 'auth') != 'auth' or found.get('scopes') or not isinstance(create, dict) or key_id == self.api.key('tailscale')['id']:
            raise Refused('not_allowed', 'This is not an auth key (perhaps an OAuth client or API token), so it is never touched here.')
        if found.get('revoked') or found.get('invalid'):
            raise Refused('nothing_to_do', 'This key is already revoked or expired.')
        old = {k: found.get(k) for k in ('id', 'description', 'created', 'expires', 'capabilities')}
        return Draft(old, request('DELETE', f'/tailnet/-/keys/{key_id}'),
                     f'Revoke the Tailscale auth key {quote(old["description"] or "without description")} (id {key_id}, expires {plain(old["expires"])}). Devices that '
                     'already joined with it stay.', self.difference(old, None, 'key'), 'no', 'Cannot be undone: a revoked key never works again.')

    # Cloudflare DNS

    @staticmethod
    def dns_asks(old, new):
        """Whether a record change (None: no record) can open access: it leads to a tunnel, shows the server's own address, hands
        over mail, or is of a type that decides who controls a name (NS, CAA and every type not named here)."""
        if {r['type'] for r in (old, new) if r} - {'A', 'AAAA', 'CNAME', 'TXT', 'MX'} or new and new['type'] == 'MX':
            return ACCESS
        if not new:
            return ''
        tunnel = str(new.get('content')).lower().rstrip('.').endswith('.cfargotunnel.com')
        if tunnel and any((old or {}).get(k) != new.get(k) for k in ('name', 'content', 'proxied')):
            return ACCESS
        return ACCESS if old and old.get('proxied') and not new.get('proxied') else ''

    def record(self, zone_id, record_id):
        found = self.object(f'/zones/{zone_id}/dns_records/{record_id}', 'DNS record')
        return {k: found.get(k) for k in ('id', *DNS_RAW, 'modified_on')}

    def strict(self, raw):
        """The checked form dns_rules uses, of a record as Cloudflare sends it."""
        kind = raw['type']
        if kind not in self.dns.DNS_TYPES:
            raise Refused('not_allowed', f'{plain(kind)} records cannot be changed here, only deleted.')
        return self.dns.dns_record(kind, {k: raw[k] for k in self.dns.DNS_FIELDS if raw.get(k) is not None and (
            k != 'proxied' or kind in self.dns.PROXIABLE) and (k != 'priority' or kind == 'MX')})

    def add_record(self, zone_id, zone, body, line, warnings):
        name = body['name']
        same = self.rows(f'/zones/{zone_id}/dns_records?per_page=1000&name={urllib.parse.quote(name, safe="")}')
        key = self.dns.record_key({**body, 'content': body.get('content') or line})
        if any(self.dns.record_key(r) == key for r in same):
            raise Refused('nothing_to_do', 'This DNS record already exists.')
        if name.startswith('*.'):
            warnings.append('Answers for every name below it that has no record of its own.')
        if str(body.get('content', '')).lower().rstrip('.').endswith('.cfargotunnel.com'):
            warnings.append('Publishes a private service on the internet through a tunnel.')
        if body['type'] in ('A', 'AAAA', 'CNAME') and any(r.get('type') in ('A', 'AAAA', 'CNAME') for r in same):
            warnings.append('This name already points somewhere: some visitors will go to the new address.')
        if body['type'] == 'MX' and any(r.get('type') == 'MX' for r in same):
            warnings.append('Mail for this name could go to the new server.')
        if body['type'] == 'NS':
            warnings.append('Hands this name and everything below it to another name server.')
        previous = {'zone': zone, 'same_name': sorted((keep(r, ('id', *DNS_RAW)) for r in same), key=lambda r: str(r.get('id')))}
        return previous, warnings, [plain(self.api.clean(f'{r.get("type")} {r.get("content")}')) for r in previous['same_name']]

    def cloudflare_add_dns_record(self, zone_id, type, comment='', **fields):  # noqa: A002 (the name Cloudflare uses)
        zone = self.zone(zone_id)
        record = self.dns.dns_record(type, fields)
        if not (record['name'] == zone or record['name'].endswith('.' + zone)):
            raise Refused('invalid', f'name must be the full name inside the zone {plain(zone)}')
        body = self.dns.dns_body(record) | ({'comment': comment} if comment else {})
        previous, warnings, others = self.add_record(zone_id, zone, body, record['content'], [])
        return Draft(previous, request('POST', f'/zones/{zone_id}/dns_records', body),
                     f'Add to zone {quote(zone)}: {plain(self.dns.dns_line(record))}. Records this name has now: {"; ".join(others) or "none"}.',
                     self.difference(None, body, 'record'), 'yes', 'Can be undone: undo deletes the new record.', warnings,
                     {'operation': 'cloudflare_delete_dns_record', 'args': {'zone_id': zone_id}, 'id_arg': 'record_id'}, asks=self.dns_asks(None, record))

    def cloudflare_update_dns_record(self, zone_id, record_id, comment=None, **fields):
        zone, old = self.zone(zone_id), self.record(zone_id, record_id)
        before = self.strict(old)
        if fields.get('proxied') and 'ttl' not in fields:
            fields['ttl'] = 1  # Cloudflare ignores the ttl of a proxied record
        record = self.dns.dns_record(before['type'], {**before, **fields})
        if not (record['name'] == zone or record['name'].endswith('.' + zone)):
            raise Refused('invalid', f'name must be the full name inside the zone {plain(zone)}')
        old_comment = old['comment'] or ''
        comment = old_comment if comment is None else comment
        self.changed((before, old_comment), (record, comment))
        body = self.dns.dns_body(record) | ({'comment': comment} if comment != old_comment else {})
        found = self.risk.admin('cloudflare_update_dns_record', fields, {'record': before, 'new': record})
        warnings = [found['drawback']] if found else []
        if str(record['content']).lower().endswith('.cfargotunnel.com') and record['content'] != before['content']:
            warnings.append('Publishes a private service on the internet through a tunnel.')
        return Draft({'zone': zone, 'record': old}, request('PATCH', f'/zones/{zone_id}/dns_records/{record_id}', body),
                     f'Change a DNS record in zone {quote(zone)} from {plain(self.dns.dns_line(before))} to {plain(self.dns.dns_line(record))}.',
                     self.difference(before | {'comment': old_comment}, record | {'comment': comment}, 'record'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'cloudflare_update_dns_record', 'args': {'zone_id': zone_id, 'record_id': record_id, 'comment': old_comment, **{
                         k: v for k, v in before.items() if k != 'type'}}}, asks=self.dns_asks(before, record))

    def cloudflare_delete_dns_record(self, zone_id, record_id):
        zone, old = self.zone(zone_id), self.record(zone_id, record_id)
        body = {k: v for k, v in keep(old, DNS_RAW).items() if v not in ([], {}, '')}
        if 'data' in body:
            body.pop('content', None)
            body.pop('priority', None)
        if old['type'] not in self.dns.PROXIABLE:
            body.pop('proxied', None)
        line = f'{old["type"]} {old["name"]} -> {old["content"]}'
        warnings = ['Mail for this name may stop arriving.' if old['type'] == 'MX' else 'Also used to prove who may send mail or who owns the domain.'
                    if old['type'] == 'TXT' else 'Any certificate authority may then issue certificates if no CAA record is left.'
                    if old['type'] == 'CAA' else 'Whatever uses this name stops working.']
        return Draft({'zone': zone, 'record': old}, request('DELETE', f'/zones/{zone_id}/dns_records/{record_id}'),
                     f'Delete a DNS record from zone {quote(zone)}: {plain(self.api.clean(line))}.', self.difference(keep(old, DNS_RAW), None, 'record'), 'yes',
                     'Can be undone: undo creates the same record again, with a new id.', warnings,
                     {'operation': 'restore_dns_record', 'args': {'zone_id': zone_id, 'body': body}}, asks=self.dns_asks(old, None))

    def restore_dns_record(self, zone_id, body):
        zone = self.zone(zone_id)
        previous, warnings, others = self.add_record(zone_id, zone, body, '', [])
        return Draft(previous, request('POST', f'/zones/{zone_id}/dns_records', body),
                     f'Undo: create the deleted DNS record {plain(body["type"])} {quote(body["name"])} in zone {quote(zone)} again. Records this name has now: '
                     f'{"; ".join(others) or "none"}.', self.difference(None, body, 'record'), 'yes', 'Can be undone: undo deletes the record.',
                     warnings, {'operation': 'cloudflare_delete_dns_record', 'args': {'zone_id': zone_id}, 'id_arg': 'record_id'}, asks=self.dns_asks(None, body))

    # Cloudflare zone settings

    def cloudflare_set_zone_setting(self, zone_id, setting, value):
        try:
            value = setting_value(setting, value)
        except Refused as problem:
            raise Refused('invalid', f'value: {problem}') from None
        return self.restore_zone_setting(zone_id, setting, value, 'Change')

    def restore_zone_setting(self, zone_id, setting, value, verb='Undo: change'):
        zone = self.zone(zone_id)
        old = self.object(f'/zones/{zone_id}/settings/{setting}', 'zone setting')
        if 'value' not in old:
            raise Refused('service_error', 'Cloudflare did not send the present value.')
        if old.get('editable') is False:
            raise Refused('not_allowed', f'Cloudflare does not let this zone change {setting} (perhaps not in its plan).')
        self.changed(old['value'], value)
        order, ranked = SETTINGS.get(setting, ((), False))
        warnings, undo = [], CAN_UNDO
        weaker = ranked and (old['value'] not in order or value not in order or order.index(value) < order.index(old['value']))
        asks = ACCESS if weaker and setting in GATES or setting == 'ciphers' or setting == '0rtt' and value == 'on' else ''
        if weaker:
            warnings.append('Weakens the protection of every visitor of this zone.' + (
                ' Traffic between Cloudflare and your server is no longer encrypted or checked.' if setting == 'ssl' else ''))
        elif ranked and setting in ('ssl', 'min_tls_version', 'tls_client_auth'):
            warnings.append('Stricter: the site can fail if your server or old browsers do not support it.')
        if setting == '0rtt' and value == 'on':
            warnings.append('Early data can be replayed by an attacker.')
        if setting == 'security_header':
            inner = value.get('strict_transport_security') or {} if isinstance(value, dict) else {}
            if inner.get('enabled'):
                undo += f' But browsers remember "only HTTPS" for {inner.get("max_age")} seconds, so undo does not work at once.'
                warnings.append('Visitors can no longer reach the site without working HTTPS' + (', nor any subdomain.' if inner.get('include_subdomains') else '.'))
            else:
                warnings.append('Weakens the protection of every visitor of this zone.')
            before = old['value'].get('strict_transport_security') or {} if isinstance(old['value'], dict) else {}
            if any((inner.get(k) or 0) < (before.get(k) or 0) for k in HSTS):
                asks = ACCESS
        if setting == 'ciphers':
            warnings.append('Decides which encryption is accepted: weak entries lower security, missing ones lock visitors out.')
        shown = [json.dumps(self.api.cloud.mask(v, self.api.secrets), sort_keys=True) for v in (old['value'], value)]
        return Draft({'zone': zone, 'value': old['value'], 'modified_on': old.get('modified_on')},
                     request('PATCH', f'/zones/{zone_id}/settings/{setting}', {'value': value}),
                     f'{verb} the setting {quote(setting)} of zone {quote(zone)} from {plain(shown[0])} to {plain(shown[1])}.',
                     self.difference({setting: old['value']}, {setting: value}, 'setting'), 'partly' if undo != CAN_UNDO else 'yes', undo, warnings,
                     {'operation': 'restore_zone_setting', 'args': {'zone_id': zone_id, 'setting': setting, 'value': old['value']}}, asks=asks)

    # Cloudflare firewall

    def ruleset(self, zone_id):
        found = self.cf(f'/zones/{zone_id}/{FIREWALL}', missing_ok=True) or {}
        return {'zone': self.zone(zone_id), 'id': found.get('id'), 'version': found.get('version'),
                'rules': [{k: r.get(k) for k in ('id', *RULE_FIELDS)} for r in found.get('rules') or []]}

    def rule(self, zone_id, rule_id):
        rules = self.ruleset(zone_id)
        at = next((i for i, r in enumerate(rules['rules']) if r['id'] == rule_id), None)
        if at is None:
            raise Refused('not_found', f'Zone {plain(rules["zone"])} has no such custom firewall rule.')
        raw = keep(rules['rules'][at], RULE_FIELDS)
        if raw.get('ref') == rule_id:
            del raw['ref']  # only Cloudflare's default
        return rules, at, raw

    def weaker_rule(self, old, new):
        """Uses the Admin risk rules; `new` None is a deletion."""
        if new is None:
            new = {**old, 'enabled': False}
        if not {old.get('action'), new.get('action')} <= set(self.risk.STRENGTH):
            return ['This rule uses an action whose effect cannot be judged here: read the change carefully.']
        full = {k: bool(v.get('enabled')) if k == 'enabled' else v.get(k) for v in (new,) for k in ('action', 'expression', 'enabled')}
        found = self.risk.admin('cloudflare_update_rule', full, {'rule': {**old, 'enabled': bool(old.get('enabled'))}})
        return [found['drawback']] if found else []

    def cloudflare_add_firewall_rule(self, zone_id, **body):
        return self.restore_firewall_rule(zone_id, body, None, 'Add')

    def restore_firewall_rule(self, zone_id, body, index, verb='Undo: create again'):
        rules = self.ruleset(zone_id)
        inverse = {'operation': 'cloudflare_delete_firewall_rule', 'args': {'zone_id': zone_id}, 'id_arg': 'rule_id', 'id_from': 'new_rule'}
        if any(all(r.get(k) == body.get(k) for k in RULE_ARGS) for r in rules['rules']):
            raise Refused('nothing_to_do', 'The same firewall rule already exists.')
        if rules['id']:
            place = {'position': {'index': min(index, len(rules['rules']) + 1)}} if index else {}
            send = request('POST', f'/zones/{zone_id}/rulesets/{rules["id"]}/rules', body | place)
        else:
            send = request('PUT', f'/zones/{zone_id}/{FIREWALL}', {'rules': [body]})
        return Draft(rules, send, f'{verb} the firewall rule {quote(body.get("description") or "")} in zone {quote(rules["zone"])}: {body.get("action")} every request that '
                     f'matches its expression ({"on" if body.get("enabled") else "off"}).', self.difference(None, body, 'rule'), 'yes',
                     'Can be undone: undo deletes the rule.',
                     ['It can also stop visitors you want: check the expression.'] if body.get('enabled') and body.get('action') != 'log' else [], inverse)

    def cloudflare_update_firewall_rule(self, zone_id, rule_id, **fields):
        old = self.rule(zone_id, rule_id)[2]
        new = {**old, **fields}
        if new.get('action') != old.get('action'):
            new.pop('action_parameters', None)
        return self.reset_firewall_rule(zone_id, rule_id, new, 'Change')

    def reset_firewall_rule(self, zone_id, rule_id, body, verb='Undo: change back'):
        rules, _, old = self.rule(zone_id, rule_id)
        self.changed(old, body)
        state = ' It is switched off.' if old.get('enabled') and not body.get('enabled') else ' It is switched on.' if body.get('enabled') and not old.get('enabled') else ''
        return Draft(rules, request('PATCH', f'/zones/{zone_id}/rulesets/{rules["id"]}/rules/{rule_id}', body),
                     f'{verb} the firewall rule {quote(old.get("description") or rule_id)} in zone {quote(rules["zone"])}.{state}', self.difference(old, body, 'rule'),
                     'yes', CAN_UNDO, self.weaker_rule(old, body), {'operation': 'reset_firewall_rule', 'args': {'zone_id': zone_id, 'rule_id': rule_id, 'body': old}})

    def cloudflare_delete_firewall_rule(self, zone_id, rule_id):
        rules, at, old = self.rule(zone_id, rule_id)
        return Draft(rules, request('DELETE', f'/zones/{zone_id}/rulesets/{rules["id"]}/rules/{rule_id}'),
                     f'Delete the firewall rule {quote(old.get("description") or rule_id)} ({plain(old.get("action"))}) from zone {quote(rules["zone"])}.',
                     self.difference(old, None, 'rule'), 'yes', 'Can be undone: undo creates the same rule again in the same place, with a new id.',
                     self.weaker_rule(old, None), {'operation': 'restore_firewall_rule', 'args': {'zone_id': zone_id, 'body': old, 'index': at + 1}})

    def access_rule(self, zone_id, rule_id):
        found = self.object(f'/zones/{zone_id}/firewall/access_rules/rules/{rule_id}', 'IP access rule')
        if (found.get('scope') or {}).get('type', 'zone') != 'zone':
            raise Refused('not_allowed', 'This rule belongs to the whole account, not to this zone.')
        where = found.get('configuration') or {}
        return {'zone': self.zone(zone_id), 'mode': found.get('mode'), 'target': where.get('target'), 'value': where.get('value'),
                'notes': found.get('notes') or '', 'modified_on': found.get('modified_on')}

    MODE = {'block': 'block', 'whitelist': 'always let in', 'challenge': 'challenge', 'js_challenge': 'challenge', 'managed_challenge': 'challenge'}

    def weaker_access(self, old, new):
        rank = {'whitelist': 0, None: 1, 'js_challenge': 2, 'challenge': 3, 'managed_challenge': 3, 'block': 4}
        if new == 'whitelist' and old != 'whitelist':
            return ['Visitors from there skip your firewall rules.']
        return ['Weakens your firewall: visitors this rule stops today would get in.'] if rank.get(new, 1) < rank.get(old, 1) else []

    def cloudflare_add_access_rule(self, zone_id, mode, target, value, notes=''):
        try:
            ok = {'ip': lambda: str(ipaddress.IPv4Address(value)), 'ip6': lambda: str(ipaddress.IPv6Address(value)),
                  'ip_range': lambda: str(ipaddress.ip_network(value)), 'asn': lambda: re.fullmatch('AS[0-9]{1,10}', value)[0],
                  'country': lambda: re.fullmatch('[A-Z][A-Z0-9]', value)[0]}[target]()
        except (ValueError, TypeError):
            raise Refused('invalid', f'value: does not fit target {target}') from None
        zone = self.zone(zone_id)
        same = [r for r in self.rows(f'/zones/{zone_id}/firewall/access_rules/rules?per_page=100&configuration.target={target}&configuration.value='
                                     + urllib.parse.quote(ok, safe='')) if (r.get('configuration') or {}).get('value') == ok]
        if same:
            raise Refused('nothing_to_do', 'There already is an IP access rule for this; change that one.')
        body = {'mode': mode, 'configuration': {'target': target, 'value': ok}, 'notes': notes}
        return Draft({'zone': zone, 'same': same}, request('POST', f'/zones/{zone_id}/firewall/access_rules/rules', body),
                     f'New IP access rule in zone {quote(zone)}: {self.MODE[mode]} everyone from {target} {ok}.', self.difference(None, body, 'rule'), 'yes',
                     'Can be undone: undo deletes the rule.', self.weaker_access(None, mode),
                     {'operation': 'cloudflare_delete_access_rule', 'args': {'zone_id': zone_id}, 'id_arg': 'rule_id'})

    def cloudflare_update_access_rule(self, zone_id, rule_id, **fields):
        old = self.access_rule(zone_id, rule_id)
        before = {k: old[k] for k in ('mode', 'notes')}
        new = {**before, **fields}
        self.changed(before, new)
        return Draft(old, request('PATCH', f'/zones/{zone_id}/firewall/access_rules/rules/{rule_id}', new),
                     f'Change the IP access rule for {plain(old["target"])} {plain(old["value"])} in zone {quote(old["zone"])}: '
                     f'{self.MODE.get(before["mode"], plain(before["mode"]))} -> {self.MODE[new["mode"]] if new["mode"] in self.MODE else plain(new["mode"])}.',
                     self.difference(before, new, 'rule'), 'yes', CAN_UNDO, self.weaker_access(before['mode'], new['mode']),
                     {'operation': 'cloudflare_update_access_rule', 'args': {'zone_id': zone_id, 'rule_id': rule_id, **before}})

    def cloudflare_delete_access_rule(self, zone_id, rule_id):
        old = self.access_rule(zone_id, rule_id)
        return Draft(old, request('DELETE', f'/zones/{zone_id}/firewall/access_rules/rules/{rule_id}'),
                     f'Delete the IP access rule for {plain(old["target"])} {plain(old["value"])} ({self.MODE.get(old["mode"], plain(old["mode"]))}) from zone {quote(old["zone"])}.',
                     self.difference(old, None, 'rule'), 'yes', 'Can be undone: undo creates the same rule again, with a new id.',
                     self.weaker_access(old['mode'], None), {'operation': 'cloudflare_add_access_rule', 'args': {
                         'zone_id': zone_id, **{k: old[k] for k in ('mode', 'target', 'value', 'notes')}}})

    # Cloudflare tunnels

    def tunnel(self, account_id, tunnel_id):
        found = self.object(f'/accounts/{account_id}/cfd_tunnel/{tunnel_id}', 'tunnel')
        if found.get('deleted_at'):
            raise Refused('not_found', 'This tunnel was already deleted.')
        return {k: found.get(k) for k in ('id', 'name', 'created_at', 'config_src')}, found.get('status')

    def cloudflare_create_tunnel(self, account_id, name):
        account = self.account(account_id)
        same = [r.get('id') for r in self.rows(f'/accounts/{account_id}/cfd_tunnel?is_deleted=false&name={urllib.parse.quote(name, safe="")}') if r.get('name') == name]
        if same:
            raise Refused('nothing_to_do', 'A tunnel with this name already exists.')
        body = {'name': name, 'config_src': 'cloudflare'}
        return Draft({'account': account, 'same': same}, request('POST', f'/accounts/{account_id}/cfd_tunnel', body),
                     f'Create the tunnel {quote(name)} in the {account}. It publishes nothing yet. Its secret token is not shown: get it in the Cloudflare website.',
                     self.difference(None, body, 'tunnel'), 'yes', 'Can be undone: undo deletes the tunnel.', [],
                     {'operation': 'cloudflare_delete_tunnel', 'args': {'account_id': account_id}, 'id_arg': 'tunnel_id'})

    def cloudflare_rename_tunnel(self, account_id, tunnel_id, name):
        account, (old, _) = self.account(account_id), self.tunnel(account_id, tunnel_id)
        self.changed(old['name'], name)
        return Draft(old, request('PATCH', f'/accounts/{account_id}/cfd_tunnel/{tunnel_id}', {'name': name}),
                     f'Rename the tunnel {quote(old["name"])} in the {account} to {quote(name)}.', unified([str(old['name'])], [name], 'name'), 'yes', CAN_UNDO, [],
                     {'operation': 'cloudflare_rename_tunnel', 'args': {'account_id': account_id, 'tunnel_id': tunnel_id, 'name': old['name']}})

    def tunnel_state(self, account_id, tunnel_id):
        found = self.cf(f'/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations', missing_ok=True) or {}
        return {'config': found.get('config'), 'version': found.get('version')}

    def cloudflare_set_tunnel_config(self, account_id, tunnel_id, config):
        live = self.tunnel_state(account_id, tunnel_id)['config'] or {}
        return self.restore_tunnel_config(account_id, tunnel_id, config | {k: v for k, v in live.items() if k not in ('ingress', 'originRequest')}, 'Change')

    def restore_tunnel_config(self, account_id, tunnel_id, config, verb='Undo: change back'):
        account, (old, _), state = self.account(account_id), self.tunnel(account_id, tunnel_id), self.tunnel_state(account_id, tunnel_id)
        if old['config_src'] not in (None, 'cloudflare'):
            raise Refused('not_allowed', 'This tunnel is configured by a file on its own server, not at Cloudflare.')
        self.changed(state['config'], config)

        def published(value):
            return {r['hostname']: r.get('service') for r in (value or {}).get('ingress') or [] if isinstance(r, dict) and r.get('hostname')}
        before, after = published(state['config']), published(config)
        warnings = []
        if new := [f'{h} -> {s}' for h, s in after.items() if before.get(h) != s]:
            warnings.append(f'Publishes on the internet (unless Access protects it): {plain("; ".join(new))}.')
        if gone := [h for h in before if h not in after]:
            warnings.append(f'No longer published: {plain(", ".join(gone))}.')
        if '"noTLSVerify": true' in json.dumps(config) and '"noTLSVerify": true' not in json.dumps(state['config']):
            warnings.append('Stops checking the certificate of a server behind the tunnel.')
        if json.dumps(state['config']).count('"required": true') > json.dumps(config).count('"required": true'):
            warnings.append('Stops requiring an Access sign-in at the tunnel.')
        undo = ('yes', CAN_UNDO, {'operation': 'restore_tunnel_config', 'args': {'account_id': account_id, 'tunnel_id': tunnel_id, 'config': state['config']}}) \
            if state['config'] else ('no', 'Cannot be undone here: the tunnel has no configuration now to go back to. You can set another one.', None)
        return Draft({'tunnel': old, **state}, request('PUT', f'/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations', {'config': config}),
                     f'{verb} what the tunnel {quote(old["name"])} in the {account} publishes.', self.difference(state['config'], config, 'tunnel'),
                     undo[0], undo[1], warnings, undo[2])

    def cloudflare_delete_tunnel(self, account_id, tunnel_id):
        account, (old, status), state = self.account(account_id), self.tunnel(account_id, tunnel_id), self.tunnel_state(account_id, tunnel_id)
        return Draft({'tunnel': old, **state}, request('DELETE', f'/accounts/{account_id}/cfd_tunnel/{tunnel_id}'),
                     f'Delete the tunnel {quote(old["name"])} (now {plain(status)}) in the {account}. Everything it publishes goes offline.',
                     self.difference({'tunnel': old, 'config': state['config']}, None, 'tunnel'), 'no',
                     'Cannot be undone: a new tunnel has another id and secret, so its server and DNS records must be set up again.', [])

    # Cloudflare Access

    def app(self, account_id, app_id):
        found = self.object(f'/accounts/{account_id}/access/apps/{app_id}', 'Access app')
        policies = self.rows(f'/accounts/{account_id}/access/apps/{app_id}/policies?per_page=100')
        return found, sorted(policies, key=lambda p: (p.get('precedence') or 0, str(p.get('id'))))

    @staticmethod
    def app_body(found):
        body = keep(found, APP_FIELDS)
        if 'destinations' not in body and found.get('self_hosted_domains'):
            body['self_hosted_domains'] = found['self_hosted_domains']
        return body

    @staticmethod
    def app_view(found, policies):
        return {k: v for k, v in found.items() if k != 'policies'} | {'policies': policies}

    def unknown(self, found, known):
        extra = sorted(k for k, v in found.items() if k not in known and v not in (None, [], {}, ''))
        return [f'Cloudflare also has settings this service does not know, and saving may reset them: {plain(", ".join(extra))}.'] if extra else []

    def cloudflare_create_access_app(self, account_id, **fields):
        account = self.account(account_id)
        same = [r.get('id') for r in self.rows(f'/accounts/{account_id}/access/apps?per_page=1000') if r.get('domain') == fields['domain']]
        if same:
            raise Refused('nothing_to_do', 'There already is an Access app for this address; change that one.')
        return self.new_app(account_id, account, {'type': 'self_hosted', 'session_duration': '24h', **fields}, 'Create',
                            ' Nobody gets in until it has a policy that allows someone.')

    def new_app(self, account_id, account, body, verb, more):
        return Draft({'account': account, 'domain': body['domain']}, request('POST', f'/accounts/{account_id}/access/apps', body),
                     f'{verb} the Access app {quote(body["name"])}, which puts a sign-in in front of {plain(body["domain"])}, in the {account}.{more}',
                     self.difference(None, body, 'app'), 'yes', 'Can be undone: undo deletes the app.', [],
                     {'operation': 'cloudflare_delete_access_app', 'args': {'account_id': account_id}, 'id_arg': 'app_id'})

    def restore_access_app(self, account_id, body):
        return self.new_app(account_id, self.account(account_id), body, 'Undo: create again',
                            ' It gets a new id and a new audience tag; anything that checks the old tag must be changed.')

    def cloudflare_update_access_app(self, account_id, app_id, **fields):
        found, _ = self.app(account_id, app_id)
        body = self.app_body(found) | fields
        if 'domain' in fields and fields['domain'] != found.get('domain'):
            for key, single in (('destinations', [{'type': 'public', 'uri': fields['domain']}]), ('self_hosted_domains', [fields['domain']])):
                if len(body.get(key) or []) > 1:
                    raise Refused('not_allowed', 'This app has several addresses; change them in the Cloudflare website.')
                if body.get(key):
                    body[key] = single
        return self.reset_access_app(account_id, app_id, body, 'Change')

    def reset_access_app(self, account_id, app_id, body, verb='Undo: change back'):
        account, (found, policies) = self.account(account_id), self.app(account_id, app_id)
        if found.get('type') != 'self_hosted' or found.get('scim_config'):
            raise Refused('not_allowed', 'Only plain self-hosted Access apps can be changed here (no SaaS, SSH in the browser or SCIM); use the Cloudflare website.')
        old = self.app_body(found)
        self.changed(old, body)
        warnings = self.unknown(found, (*APP_FIELDS, *APP_READ_ONLY, 'scim_config'))
        if old.get('domain') != body.get('domain'):
            warnings.append(f'{plain(old.get("domain"))} is no longer protected by this sign-in.')
        if old.get('allowed_idps') != body.get('allowed_idps'):
            warnings.append('Changes which sign-in methods are accepted (an empty list accepts all of them).')
        if old.get('session_duration') != body.get('session_duration'):
            warnings.append(f'People stay signed in for {plain(body.get("session_duration"))} (now {plain(old.get("session_duration"))}).')
        links = [{'id': p.get('id'), 'precedence': p.get('precedence') or i} for i, p in enumerate(policies, 1)]
        return Draft(self.app_view(found, policies), request('PUT', f'/accounts/{account_id}/access/apps/{app_id}', body | {'policies': links}),
                     f'{verb} the Access app {quote(found.get("name"))} ({plain(found.get("domain"))}) in the {account}. Its {len(links)} policies stay.',
                     self.difference(old, body, 'app'), 'yes', CAN_UNDO, warnings,
                     {'operation': 'reset_access_app', 'args': {'account_id': account_id, 'app_id': app_id, 'body': old}})

    def cloudflare_delete_access_app(self, account_id, app_id):
        account, (found, policies) = self.account(account_id), self.app(account_id, app_id)
        view = self.app_view(found, policies)
        undo = 'no', 'Cannot be undone here: this kind of app holds secrets or settings that cannot be recreated.', None
        if found.get('type') == 'self_hosted' and not found.get('scim_config'):
            body = self.app_body(found) | {'policies': [{'id': p['id'], 'precedence': p.get('precedence') or i} if p.get('reusable') else keep(p, POLICY_FIELDS)
                                                        for i, p in enumerate(policies, 1)]}
            undo = ('partly', 'Only partly undoable: undo creates it again with the same settings and policies, but with a new id and audience tag.',
                    {'operation': 'restore_access_app', 'args': {'account_id': account_id, 'body': body}})
        return Draft(view, request('DELETE', f'/accounts/{account_id}/access/apps/{app_id}'),
                     f'Delete the Access app {quote(found.get("name"))} with its {len(policies)} policies from the {account}.', self.difference(view, None, 'app'),
                     undo[0], undo[1], [f'{plain(found.get("domain"))} is then open without this sign-in.'], undo[2])

    @staticmethod
    def policies_path(account_id, app_id):
        return f'/accounts/{account_id}/access/' + (f'apps/{app_id}/policies' if app_id else 'policies')

    def policy_place(self, account_id, app_id):
        if not app_id:
            return f'the reusable policies of the {self.account(account_id)}', None
        app = self.object(f'/accounts/{account_id}/access/apps/{app_id}', 'Access app')
        return f'the Access app {quote(app.get("name"))} ({plain(app.get("domain"))})', app.get('domain')

    def access_policy(self, account_id, app_id, policy_id):
        found = self.object(f'{self.policies_path(account_id, app_id)}/{policy_id}', 'Access policy')
        if app_id and found.get('reusable'):
            raise Refused('invalid', 'This is a reusable policy: ask again without app_id. The change then counts for every app that uses it.')
        return found

    @staticmethod
    def weaker_policy(old, new):
        """What gets weaker; old or new {} is a creation or deletion."""
        found = []

        def everyone(p):
            return any('everyone' in r for r in p.get('include') or [])
        if new.get('decision') == 'bypass' and old.get('decision') != 'bypass':
            found.append('Bypass: the people it names get in without signing in.')
        if new.get('decision') in ('allow', 'non_identity', 'bypass'):
            if everyone(new) and not (everyone(old) and old.get('decision') == new.get('decision')):
                found.append('It counts for EVERYONE on the internet.')
            elif added := [r for r in new.get('include') or [] if r not in (old.get('include') or [])]:
                found.append(f'Lets more in: {plain(json.dumps(added, sort_keys=True))}.')
            if [r for k in ('require', 'exclude') for r in old.get(k) or [] if r not in (new.get(k) or [])]:
                found.append('Drops a condition that people must meet today.')
        if old.get('decision') == 'deny' and new.get('decision') != 'deny':
            found.append('People this policy keeps out today may get in.')
        return found

    def cloudflare_create_access_policy(self, account_id, app_id=None, **body):
        if not app_id and 'precedence' in body:
            raise Refused('invalid', 'precedence: only for a policy of one app')
        return self.restore_access_policy(account_id, app_id, body, 'Create')

    def restore_access_policy(self, account_id, app_id, body, verb='Undo: create again'):
        place, domain = self.policy_place(account_id, app_id)
        same = [r.get('id') for r in self.rows(f'{self.policies_path(account_id, app_id)}?per_page=100') if r.get('name') == body['name']]
        if same:
            raise Refused('nothing_to_do', 'There already is a policy with this name; change that one.')
        return Draft({'place': place, 'domain': domain, 'same': same}, request('POST', self.policies_path(account_id, app_id), body),
                     f'{verb} the policy {quote(body["name"])} ({body["decision"]}) in {place}.', self.difference(None, body, 'policy'), 'yes',
                     'Can be undone: undo deletes the policy.', self.weaker_policy({}, body),
                     {'operation': 'cloudflare_delete_access_policy', 'args': {'account_id': account_id, **({'app_id': app_id} if app_id else {})}, 'id_arg': 'policy_id'})

    def cloudflare_update_access_policy(self, account_id, policy_id, app_id=None, **fields):
        found = self.access_policy(account_id, app_id, policy_id)
        if not app_id and 'precedence' in fields:
            raise Refused('invalid', 'precedence: only for a policy of one app')
        return self.reset_access_policy(account_id, app_id, policy_id, keep(found, POLICY_FIELDS) | fields, 'Change')

    def reset_access_policy(self, account_id, app_id, policy_id, body, verb='Undo: change back'):
        place, _ = self.policy_place(account_id, app_id)
        found = self.access_policy(account_id, app_id, policy_id)
        old = keep(found, POLICY_FIELDS)
        self.changed(old, body)
        warnings = self.weaker_policy(old, body) + self.unknown(found, (*POLICY_FIELDS, *POLICY_READ_ONLY))
        if not app_id and found.get('app_count'):
            warnings.append(f'Counts for all {found["app_count"]} apps that use this policy.')
        return Draft({'place': place, 'policy': found}, request('PUT', f'{self.policies_path(account_id, app_id)}/{policy_id}', body),
                     f'{verb} the policy {quote(found.get("name"))} ({plain(old.get("decision"))} -> {plain(body.get("decision"))}) in {place}.',
                     self.difference(old, body, 'policy'), 'yes', CAN_UNDO, warnings, {'operation': 'reset_access_policy', 'args': {
                         'account_id': account_id, 'app_id': app_id, 'policy_id': policy_id, 'body': old}})

    def cloudflare_delete_access_policy(self, account_id, policy_id, app_id=None):
        place, _ = self.policy_place(account_id, app_id)
        found = self.access_policy(account_id, app_id, policy_id)
        old = keep(found, POLICY_FIELDS)
        body = dict(old) if app_id else {k: v for k, v in old.items() if k != 'precedence'}
        return Draft({'place': place, 'policy': found}, request('DELETE', f'{self.policies_path(account_id, app_id)}/{policy_id}'),
                     f'Delete the policy {quote(found.get("name"))} ({plain(old.get("decision"))}) from {place}.', self.difference(old, None, 'policy'), 'yes',
                     'Can be undone: undo creates the same policy again, with a new id.', self.weaker_policy(old, {}) or
                     ['People who get in only through this policy can no longer sign in.'],
                     {'operation': 'restore_access_policy', 'args': {'account_id': account_id, 'app_id': app_id, 'body': body}})

    # Cloudflare Workers and Pages

    def cloudflare_delete_worker(self, account_id, name):
        account = self.account(account_id)
        found = next((r for r in self.rows(f'/accounts/{account_id}/workers/scripts') if r.get('id') == name), None)
        if not found:
            raise Refused('not_found', 'Cloudflare has no such Worker.')
        old = {k: found.get(k) for k in ('id', 'created_on', 'modified_on', 'etag', 'handlers', 'routes')}
        return Draft(old, request('DELETE', f'/accounts/{account_id}/workers/scripts/{name}'),
                     f'Delete the Worker {quote(name)} (last changed {plain(old["modified_on"])}) from the {account}. Everything it serves stops.',
                     self.difference(old, None, 'worker'), 'no',
                     'Cannot be undone: its code and secrets are not saved here. To bring it back, deploy it again from its repository and enter its secrets again.', asks=DELETION)

    def cloudflare_delete_pages_project(self, account_id, name):
        account, found = self.account(account_id), self.object(f'/accounts/{account_id}/pages/projects/{name}', 'Pages project')
        latest = found.get('latest_deployment') or {}
        old = {k: found.get(k) for k in ('id', 'name', 'subdomain', 'domains', 'production_branch', 'created_on')} | {'latest_deployment': latest.get('id')}
        return Draft(old, request('DELETE', f'/accounts/{account_id}/pages/projects/{name}'),
                     f'Delete the Pages project {quote(name)} with all its deployments from the {account}. These addresses go offline: '
                     f'{plain(", ".join(map(str, old["domains"] or [old["subdomain"]])))}.', self.difference(old, None, 'project'), 'no',
                     'Cannot be undone: the project, its deployments, settings and secrets are gone. To bring it back, create and deploy it again.', asks=DELETION)
