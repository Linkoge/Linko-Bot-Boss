"""The Atlas job of the root cloud approver: connect the registered VM `atlas` to the tailnet, in steps that can be repeated.

Every run looks at the live state, skips what is already right, continues with the first missing step and stops at a real
failure, which it names with the expected and the found values. Nothing about an earlier run is remembered or needed.
"""
import hashlib
import ipaddress
import itertools
import json
import re

SETTLE_SECONDS = 30  # how long a check is repeated while Tailscale may only be slow to show a change
KEY_SECONDS = 300
TAG = 'tag:atlas'
OWNERS = {TAG: ['autogroup:admin']}
DEVICES = '/tailnet/-/devices?fields=all'
LOGIN = r'[\w.+-]+@[\w.-]+'
TAILNET = [ipaddress.ip_network(n) for n in ('100.64.0.0/10', 'fd7a:115c:a1e0::/48')]  # where Tailscale takes device addresses from
SECTIONS = ('tagOwners', 'groups', 'hosts', 'nodeAttrs', 'acls', 'grants', 'tests', 'ssh')
FIELDS = {'acls': {'action', 'src', 'dst', 'proto'}, 'grants': {'src', 'dst', 'ip', 'app'}, 'nodeAttrs': {'target', 'attr'},
          'ssh': {'action', 'src', 'dst', 'users', 'checkPeriod', 'acceptEnv'}}
TAG_OWNERS = rf'tag:[a-z0-9-]+|group:[a-z0-9_-]+|{LOGIN}|autogroup:(?:member|owner|admin|it-admin|network-admin|billing-admin|auditor)'


class Unsettled(Exception):
    """Not (yet) as planned; Tailscale may only be slow to show it. The text says what differs."""


def grant_for(login):
    return {'src': [login], 'dst': [TAG], 'ip': ['tcp:8787']}


def same(one, other):
    """Equal in meaning: the order of names in an object does not count, unlike Python's == true is not 1."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def shown(value, ops, clean=str):
    return 'nothing' if value is None else ops.plain(clean(json.dumps(value, ensure_ascii=False)))[:400]


def difference(expected, found, ops, clean=str):
    """The first section, and in it the first rule or name, whose meaning differs, with both values. '' when there is none."""
    for section in [*expected, *(k for k in found if k not in expected)]:
        old, new = expected.get(section), found.get(section)
        if same(old, new):
            continue
        where = ops.quote(section)
        if isinstance(old, dict) and isinstance(new, dict):
            name = next(k for k in [*old, *new] if k not in old or k not in new or not same(old[k], new[k]))
            where, old, new = f'{ops.quote(name)} in {where}', old.get(name), new.get(name)
        elif isinstance(old, list) and isinstance(new, list):
            number, old, new = next((n, a, b) for n, (a, b) in enumerate(itertools.zip_longest(old, new), 1) if not same(a, b))
            where = f'rule {number} in {where}'
            if isinstance(old, dict) and isinstance(new, dict):  # only the fields that differ
                old, new = ({k: v for k, v in one.items() if not same(v, other.get(k))} or None for one, other in ((old, new), (new, old)))
        return f'{where}: expected {shown(old, ops, clean)}, found {shown(new, ops, clean)}.'
    return ''


def inventory(planner, ops, joined=None):
    """(Main and its owner, the addresses other devices of this tailnet hold now), from Tailscale's own device list. `joined`
    is the node id reported inside the Atlas VM: only that device may, and must, have tag:atlas."""
    data = planner.api.get('tailscale', DEVICES)
    rows = data.get('devices')
    if not isinstance(rows, list) or set(data) != {'devices'}:
        raise ops.Refused('inventory', 'Cannot verify the complete tailnet device list.')

    def label(row):
        return f'{ops.quote(row.get("name"))} (node id {ops.plain(row.get("nodeId"))})'
    mains, tagged, devices = [], [], {}
    for row in rows:
        node, tags = row.get('nodeId'), row.get('tags') or []
        if not node or node in devices or not isinstance(tags, list):
            raise ops.Refused('inventory', f'The identity or tags of the device {label(row)} are unclear.')
        try:
            devices[node] = sorted(str(ipaddress.ip_address(a)) for a in row['addresses'])
        except (KeyError, TypeError, ValueError):
            devices[node] = []  # reserves nothing, so its addresses count as free for Atlas
        if TAG in [str(tag).lower() for tag in tags]:
            tagged.append(row)
        if str(row.get('name')).lower().rstrip('.') == planner.address:
            mains.append(row)
    if len(mains) != 1 or mains[0].get('authorized') is not True:
        raise ops.Refused('main', f'Cannot identify Main uniquely: expected one authorized device named {ops.quote(planner.address)}, found '
                                  f'{", ".join(map(label, mains)) or "none"}{" (not authorized)" if len(mains) == 1 else ""}.')
    main = mains[0]
    addresses = [a for a in devices[main['nodeId']] if ipaddress.ip_address(a) in TAILNET[0]]
    if len(addresses) != 1 or any(addresses[0] in found for node, found in devices.items() if node != main['nodeId']):
        raise ops.Refused('main', f'Main needs one Tailscale IPv4 address that no other device has, found {", ".join(addresses) or "none"}.')
    if main.get('tags'):
        raise ops.Refused('main', f'Main is tagged ({ops.plain(", ".join(main["tags"]))}). A tagged device belongs to no person, so the owner '
                                  'whose devices may open Atlas is unknown.')
    login = main.get('user')
    if main.get('isExternal') or not isinstance(login, str) or not re.fullmatch(LOGIN, login):
        raise ops.Refused('main', 'Tailscale does not name a clear owner of Main, so nobody can be given access to Atlas.')
    if others := [row for row in tagged if row['nodeId'] != joined]:
        raise ops.Refused('occupied', f'Another device already has tag:atlas: expected none besides the Atlas VM, found {", ".join(map(label, others))}.'
                          + (f' The Atlas VM itself reports node id {joined}.' if joined else ''))
    # An address of a device shared in from another tailnet is not reserved in this one.
    used = {a for row in rows if row['nodeId'] != joined and not row.get('isExternal') for a in devices[row['nodeId']]}
    if joined:
        atlas = next((row for row in rows if row['nodeId'] == joined), None)
        if not atlas:
            raise Unsettled(f'Tailscale does not list the joined Atlas device (node id {joined}).')
        if atlas.get('tags') != [TAG] or atlas.get('authorized') is not True or not devices[joined]:
            raise Unsettled(f'The joined Atlas device {label(atlas)} differs: expected authorized, only {TAG} and an address; found '
                            f'authorized {shown(atlas.get("authorized"), ops)}, tags {shown(atlas.get("tags"), ops)}, addresses {shown(devices[joined], ops)}.')
        if wrong := [a for a in devices[joined] if not covers(ipaddress.ip_network(a), used)]:
            raise ops.Refused('unverified', f'The address {wrong[0]} of Atlas is not a Tailscale address of its own.')
    return {'host': planner.address, 'node': ops.DEVICE(main['nodeId']), 'login': login}, used


def network(value):
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None


def covers(net, used):
    """Could Atlas get an address in this network? Not one that another device of this tailnet holds."""
    if net.version == 6 and net.overlaps(ipaddress.ip_network('::ffff:0:0/96')):
        return True  # IPv4 written as IPv6
    return any(net.version == n.version and net.overlaps(n) for n in TAILNET) and not (
        net.num_addresses == 1 and str(net.network_address) in used)


class Rules:
    """Reads a policy for one question: which rules include a device whose only identity is tag:atlas? A tagged device has
    no user, so logins, autogroup:member and autogroup:self never include it. Anything not understood is refused."""

    def __init__(self, policy, login, used, ops, clean=str):
        self.policy, self.used, self.ops, self.clean = policy, used, ops, clean
        if odd := [k for k in policy if k not in SECTIONS]:
            self.refuse(f'section {ops.quote(odd[0])}', 'is not one this recipe understands')
        self.placed = self.recipe(login)
        if 'acls' not in policy and not policy.get('grants'):
            self.refuse('the policy', 'has no "acls" or "grants" rules, and Tailscale then allows everything')
        for name in ('groups', 'hosts', 'tagOwners'):
            if not isinstance(policy.get(name, {}), dict):
                self.refuse(f'section "{name}"', 'is not a list of names')
        self.hosts, self.groups = policy.get('hosts', {}), policy.get('groups', {})
        for name, value in self.hosts.items():
            if not re.fullmatch(r'\w[\w.-]*', name) or network(name) or not isinstance(value, str) or not network(value):
                self.refuse(f'the name {ops.quote(name)} in "hosts"', 'does not stand for one plain address or range')
        for name, members in self.groups.items():
            where = f'{ops.quote(name)} in "groups"'
            for member in self.texts(members, where, 'members', empty=True):
                if not (re.fullmatch(LOGIN, member) or member in self.hosts or network(member)):
                    self.refuse(where, f'has the member {ops.quote(member)}, which is not a login or address')
        for name, owners in policy.get('tagOwners', {}).items():
            where = f'{ops.quote(name)} in "tagOwners"'
            for owner in self.texts(owners, where, 'owners', empty=True):
                if not re.fullmatch(TAG_OWNERS, owner):  # autogroup:tagged would let Atlas give itself another tag
                    self.refuse(where, f'has the owner {ops.quote(owner)}, which could let Atlas take that tag or is not understood')

    def refuse(self, where, why):
        raise self.ops.Refused('scope', f'Cannot prove Atlas isolation: {where} {why}. Review that part of the '
                                        'Tailscale policy first, then ask again.')

    def recipe(self, login):
        """Which of the two own pieces, tag owner and grant, are live already. Any other mention of the tag is refused by name."""
        grant, found = grant_for(login), set()
        only = f'may be mentioned only by {shown(OWNERS, self.ops)} or admin plus tag:sysadmin in "tagOwners" and {shown(grant, self.ops)} in "grants", once each'
        for section, value in self.policy.items():
            entries = ([(f'{self.ops.quote(k)} in "{section}"', {k: v}) for k, v in value.items()] if isinstance(value, dict) else
                       [(f'rule {n} in "{section}"', v) for n, v in enumerate(value, 1)] if isinstance(value, list) else [(f'section "{section}"', value)])
            for where, entry in entries:
                if TAG not in json.dumps(entry).lower():
                    continue
                if section in found or not (same(entry, {'tagOwners': OWNERS, 'grants': grant}.get(section)) or
                                            (section == 'tagOwners' and entry in (
                                                {TAG: ['autogroup:admin', 'tag:sysadmin']},
                                                {TAG: ['tag:sysadmin', 'autogroup:admin']}))):
                    self.refuse(where, f'already mentions tag:atlas: found {shown(entry, self.ops, self.clean)}, but it {only}')
                found.add(section)
        return found

    def texts(self, values, where, what, empty=False):
        if not isinstance(values, list) or not (values or empty) or any(not isinstance(v, str) for v in values):
            self.refuse(where, f'has no clear list of {what}')
        return values

    def includes(self, value, where, side):
        """Whether this selector includes Atlas, or could once Atlas has an address."""
        if value == '*':
            return True
        if (value == 'autogroup:member' or value == {'source': 'autogroup:shared', 'destination': 'autogroup:self'}.get(side)
                or re.fullmatch(rf'tag:[a-z0-9-]+|{LOGIN}', value)):
            return False
        if value.startswith('group:') and value in self.groups:
            return any(self.includes(member, where, side) for member in self.groups[value])
        net = network(self.hosts.get(value, value))
        if not net:
            self.refuse(where, f'has the {side} {self.ops.quote(value)}, which this recipe does not understand')
        return covers(net, self.used)

    def shown(self, value):
        """A selector as the owner reads it: with the people or the address behind a name."""
        behind = ', '.join(self.groups[value]) if value in self.groups else self.hosts.get(value)
        return self.ops.plain(f'{value} ({behind})' if behind else value)

    def each(self, section):
        rules = self.policy.get(section, [])
        if not isinstance(rules, list):
            self.refuse(f'section "{section}"', 'is not a list of rules')
        for number, rule in enumerate(rules, 1):
            where = f'rule {number} in "{section}"'
            if not isinstance(rule, dict):
                self.refuse(where, 'is not a rule')
            if odd := [k for k in rule if k not in FIELDS[section]]:
                self.refuse(where, f'has the field {self.ops.quote(odd[0])}, which this recipe does not understand')
            if section in ('acls', 'ssh') and rule.get('action') not in (('accept',) if section == 'acls' else ('accept', 'check')):
                self.refuse(where, 'has an action this recipe does not understand')
            yield where, rule

    def reaching(self):
        """[(where, sources, destination, ports)] of the existing rules that already let someone reach Atlas. Refuses every
        rule that lets Atlas reach something, or gives it a node attribute."""
        found = []
        for where, rule in self.each('nodeAttrs'):
            self.texts(rule.get('attr'), where, 'attributes')
            for target in self.texts(rule.get('target'), where, 'targets'):
                if self.includes(target, where, 'target'):
                    self.refuse(where, f'has the target {self.ops.quote(target)}, which could include Atlas and give it '
                                       f'{self.ops.quote(", ".join(rule["attr"]))}')
        for section in ('acls', 'grants', 'ssh'):
            for where, rule in self.each(section):
                sources = self.texts(rule.get('src'), where, 'sources')
                for source in sources:
                    if self.includes(source, where, 'source'):
                        self.refuse(where, f'has the source {self.ops.quote(source)}, which could include Atlas and let it start '
                                           'connections to other devices')
                for target in self.texts(rule.get('dst'), where, 'destinations'):
                    ports = self.ports(section, rule, where, target)
                    host = target.rpartition(':')[0] if section == 'acls' else target
                    if self.includes(re.sub(r'^\[(.*)\]$', r'\1', host), where, 'destination'):
                        found.append((where, sources, host, ports))
        return found

    def ports(self, section, rule, where, target):
        if section == 'ssh':
            return 'Tailscale SSH'
        if section == 'acls':
            ports, proto = target.rpartition(':')[2], rule.get('proto', '')
            if not re.fullmatch('[0-9,*-]+', ports) or not isinstance(proto, str):
                self.refuse(where, f'has the destination {self.ops.quote(target)} without clear ports')
            return ' '.join(filter(None, (self.ops.plain(proto).upper(), 'all ports' if ports == '*' else ports if proto else f'ports {ports}')))
        if 'ip' not in rule and 'app' not in rule or not isinstance(rule.get('app', {}), dict):
            self.refuse(where, 'does not say clearly what it allows')
        allowed = self.texts(rule['ip'], where, 'ports') if 'ip' in rule else []
        apps = [f'app permission {name}' for name in rule.get('app', {})]
        return self.ops.plain(', '.join(['all ports' if a == '*' else a.replace('tcp:', 'TCP ') for a in allowed] + apps))


def atlas_policy(text, login, used, ops, clean=str):
    """(new text, what existing rules already allow). Adds what is missing of one tag owner and one grant and leaves every other
    character alone. The text comes back unchanged when both are live already."""
    openings = {}
    old = ops.hujson(text, openings)
    rules, notes = Rules(old, login, used, ops, clean), []
    for where, sources, target, ports in rules.reaching():
        where = where[0].upper() + where[1:]
        people = [rules.shown(s) for s in sources if s != 'autogroup:shared']
        if people:
            wider = '' if ports == 'TCP 8787' else ' That is more than the TCP 8787 this job adds.'
            notes.append(f'{where} already lets {", ".join(people)} reach Atlas: {ports} (destination {ops.quote(rules.shown(target))}).{wider} '
                         'It stays as it is.')
        if len(people) < len(sources):
            notes.append(f'{where} is for people you share devices with (autogroup:shared) and its destination {ops.quote(rules.shown(target))} '
                         f'includes Atlas: {ports}. Tailscale lets them reach only devices shared with them. Atlas joins unshared, so they '
                         'cannot open it, but sharing Atlas later would let them in.')
    grant = grant_for(login)
    missing = {k: v for k, v in (('tagOwners', OWNERS), ('grants', [grant])) if k not in rules.placed}
    if not missing:
        return text, notes
    expected = old | {k: v | old.get(k, {}) if k == 'tagOwners' else [*v, *old.get(k, [])] for k, v in missing.items()}
    inserts, extra = [], {}
    for key, value in missing.items():
        if key in old:
            inserts.append((openings[key], '\n    ' + json.dumps(value, ensure_ascii=False)[1:-1] + ','))
        else:
            extra[key] = value
    if extra:
        inserts.append((openings[None], '\n  ' + json.dumps(extra, indent=2, ensure_ascii=False)[2:-2].strip() + ','))
    for at, addition in sorted(inserts, reverse=True):
        text = text[:at] + addition + text[at:]
    if ops.hujson(text) != expected:
        rules.refuse('the policy', 'could not be extended without touching existing content')
    return text, notes


class Atlas:
    """One run. `service` is the Approver: its clock, its audit log and its ordinary changes, each recorded with its own undo."""
    STEPS = ('look', 'policy', 'join', 'check')
    NAMES = {'look': 'read Main, the VM, the device list and the policy', 'policy': 'put the Atlas rules into the tailnet policy',
             'join': 'join the VM to the tailnet', 'check': 'check the finished connection'}

    def __init__(self, service, api, ops):
        self.service, self.api, self.ops = service, api, ops
        self.planner = service.planner(api)
        self.target = self.planner.targets.get('atlas')
        if not self.target:
            raise ops.Refused('unknown_target', 'Atlas is not registered. Next step, in a terminal on Main: sudo linko-cloud-approver target-add atlas VM-NAME')
        self.vm = ops.quote(self.target['domain'])

    # the live state

    def node(self):
        """The node id the VM itself reports; None while it belongs to no tailnet."""
        guests = self.service.guests
        try:
            guests.ready(self.target)
            return None
        except self.ops.Refused as reason:
            if reason.code != 'target_joined':
                raise
        try:
            return guests.identity(self.target)
        except Exception:
            raise Unsettled(f'The VM {self.vm} belongs to a tailnet, but its Tailscale is not running: expected a running Tailscale.') from None

    def look(self):
        """(Main and its owner, the node id of Atlas or None, live policy text, the text with nothing missing, notes)."""
        return self.settled(self.live)

    def live(self):
        node = self.node()
        main, used = inventory(self.planner, self.ops, node)
        live, _ = self.api.policy()
        return main, node, live, *atlas_policy(live, main['login'], used, self.ops, self.api.clean)

    def settled(self, check):
        """Repeat a check for a short while: Tailscale may show a saved policy or a new device a little later."""
        end = self.service.clock() + SETTLE_SECONDS
        while True:
            try:
                return check()
            except Unsettled as late:
                text = str(late)
            except self.service.cloud.Offline:
                text = 'Tailscale could not be reached for a check.'
            left = end - self.service.clock()
            if left <= 0:
                raise self.ops.Refused('unverified', f'{text} It was checked again for {SETTLE_SECONDS} seconds.')
            self.service.sleep(min(2, left))

    def plan(self):
        """What the owner is asked about. `state` covers who and what it is for, not which steps are left."""
        main, node, live, policy, notes = self.look()
        left = [self.NAMES[s] for s, missing in (('policy', policy != live), ('join', not node)) if missing]
        text = (f"Connect the VM {self.vm} to Tailscale as {TAG}. Every device signed in as {main['login']}, the owner of Main ({main['host']}), may then "
                'open it on TCP 8787. The new rule includes nobody else, and no rule lets Atlas start connections to other devices.')
        facts = [main, self.target, notes, self.api.key('tailscale')['id']]
        return {'operation': 'connect_atlas', 'service': 'tailscale', 'summary': self.api.clean(text), 'left': left,
                'warnings': [self.api.clean(n) for n in notes], 'undoable': 'partly',
                'undo_text': 'The policy can be put back by undo; the device is removed separately.',
                'state': hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()}

    # the steps: each returns whether there was something to do

    def policy(self):
        _, _, live, policy, _ = self.look()
        if policy == live:
            return False
        self.change('tailscale_set_policy', self.planner.draft('tailscale_set_policy', {'policy': policy}))

        def saved():
            if text := difference(self.ops.hujson(policy), self.ops.hujson(self.api.policy()[0]), self.ops, self.api.clean):
                raise Unsettled(f'The live policy differs from the saved one in {text}')
        self.settled(saved)
        return True

    def join(self):
        if self.checked():
            return False
        self.change('tailscale_create_auth_key', self.planner.joining('atlas', self.target, TAG, KEY_SECONDS))
        return True

    def check(self):
        if not self.checked():
            raise self.ops.Refused('unverified', f'The VM {self.vm} is not in the tailnet: expected a running Tailscale with {TAG}, found none.')
        return True

    def checked(self):
        """The node id of Atlas, or None. Refuses when the rules are not in place, whoever changed them."""
        _, node, live, policy, _ = self.look()
        if policy != live:
            raise self.ops.Refused('unverified', 'The live policy no longer has the Atlas rules: expected ' + shown(OWNERS, self.ops) + ' in "tagOwners" and the TCP 8787 grant.')
        return node

    def change(self, operation, draft):
        made = self.service.run(self.api, operation, draft)
        if made['status'] != 'done':
            raise self.ops.Refused('unknown_outcome' if made['status'] == 'unknown' else made['code'] or 'failed', made['text'])

    def run(self):
        done = []
        for number, step in enumerate(self.STEPS, 1):
            try:
                self.service.audit('step', required=True, operation='connect_atlas', step=step)
                made = getattr(self, step)()
            except Exception as error:
                code, reason = ((error.code, str(error)) if isinstance(error, self.ops.Refused) else
                                ('audit', 'The root audit log could not be written.') if isinstance(error, OSError) else
                                ('unreachable', 'Tailscale could not be reached.') if isinstance(error, self.service.cloud.Offline) else
                                ('internal', f'Internal error ({type(error).__name__}).'))
                status = 'unknown' if code == 'unknown_outcome' else 'failed'
                self.service.audit('result', operation='connect_atlas', status=status, code=code, step=step)
                return {'operation': 'connect_atlas', 'status': status, 'code': code, 'steps': [*done, {'step': self.NAMES[step], 'status': status}],
                        'text': f'Stopped at step {number} of {len(self.STEPS)} ({self.NAMES[step]}): {self.api.clean(reason)} '
                                'Running it again continues here; finished steps are not repeated.'}
            done.append({'step': self.NAMES[step], 'status': 'done' if made else 'already done'})
        self.service.audit('result', operation='connect_atlas', status='done', code='')
        return {'operation': 'connect_atlas', 'status': 'done', 'code': '', 'steps': done, 'text': 'Atlas is connected and checked.'}
