"""Root-only grouped plans. The caller supplies the installed menu and service, never executable steps."""
import dataclasses
import hashlib
import ipaddress
import itertools
import json
import re
import secrets
import threading
import time

SECONDS = 480
SETTLE_SECONDS = 30  # how long a check is repeated while Tailscale may only be slow to show a change
ELIGIBLE = ('cloudflare_set_zone_setting', 'cloudflare_update_dns_record')
TAG = 'tag:atlas'
OWNERS = {TAG: ['autogroup:admin']}
DEVICES = '/tailnet/-/devices?fields=all'
LOGIN = r'[\w.+-]+@[\w.-]+'
TAILNET = [ipaddress.ip_network(n) for n in ('100.64.0.0/10', 'fd7a:115c:a1e0::/48')]  # where Tailscale takes device addresses from
SECTIONS = ('tagOwners', 'groups', 'hosts', 'nodeAttrs', 'acls', 'grants', 'tests', 'ssh')
FIELDS = {'acls': {'action', 'src', 'dst', 'proto'}, 'grants': {'src', 'dst', 'ip', 'app'}, 'nodeAttrs': {'target', 'attr'},
          'ssh': {'action', 'src', 'dst', 'users', 'checkPeriod', 'acceptEnv'}}
TAG_OWNERS = rf'tag:[a-z0-9-]+|group:[a-z0-9_-]+|{LOGIN}|autogroup:(?:member|owner|admin|it-admin|network-admin|billing-admin|auditor)'


class Job:
    """Only the original, still-open proposal connection can attest that its manager turn is still waiting."""

    def __init__(self, connection):
        self.connection = connection
        self.lock = threading.Lock()
        self.deadline = time.monotonic() + SECONDS
        self.closed = False

    def check(self):
        with self.lock:
            if self.closed or time.monotonic() >= self.deadline:
                return False
            try:
                nonce = secrets.token_hex(16).encode() + b'\n'
                self.connection.settimeout(3)
                self.connection.sendall(nonce)
                # A short response is also a refusal. No buffered keepalives.
                self.closed = self.connection.recv(len(nonce)) != nonce
            except OSError:
                self.closed = True
            return not self.closed and time.monotonic() < self.deadline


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
        raise ops.Refused('occupied', f'Another device already has tag:atlas: {", ".join(map(label, others))}.'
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
                                        'Tailscale policy first, then ask for a new card.')

    def recipe(self, login):
        """Whether the recipe's own tag owner and grant are both live already. Any other mention of the tag is refused by name."""
        grant, found = grant_for(login), set()
        only = f'may be mentioned only by {shown(OWNERS, self.ops)} in "tagOwners" and {shown(grant, self.ops)} in "grants", once each'
        for section, value in self.policy.items():
            entries = ([(f'{self.ops.quote(k)} in "{section}"', {k: v}) for k, v in value.items()] if isinstance(value, dict) else
                       [(f'rule {n} in "{section}"', v) for n, v in enumerate(value, 1)] if isinstance(value, list) else [(f'section "{section}"', value)])
            for where, entry in entries:
                if TAG not in json.dumps(entry).lower():
                    continue
                if section in found or not same(entry, {'tagOwners': OWNERS, 'grants': grant}.get(section)):
                    self.refuse(where, f'already mentions tag:atlas: found {shown(entry, self.ops, self.clean)}, but it {only}')
                found.add(section)
        if len(found) == 1:
            have, lack = ('tagOwners', 'grants') if 'tagOwners' in found else ('grants', 'tagOwners')
            self.refuse(f'section "{have}"', f'already mentions tag:atlas, but its counterpart in "{lack}" is missing: it {only}')
        return bool(found)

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
    """(new text, what existing rules already allow). Adds one tag and one grant and leaves every other character alone. The text
    comes back unchanged when exactly these two are live already."""
    openings = {}
    old = ops.hujson(text, openings)
    rules, notes = Rules(old, login, used, ops, clean), []
    for where, sources, target, ports in rules.reaching():
        where = where[0].upper() + where[1:]
        people = [rules.shown(s) for s in sources if s != 'autogroup:shared']
        if people:
            wider = '' if ports == 'TCP 8787' else ' That is more than the TCP 8787 this card adds.'
            notes.append(f'{where} already lets {", ".join(people)} reach Atlas: {ports} (destination {ops.quote(rules.shown(target))}).{wider} '
                         'It stays as it is.')
        if len(people) < len(sources):
            notes.append(f'{where} is for people you share devices with (autogroup:shared) and its destination {ops.quote(rules.shown(target))} '
                         f'includes Atlas: {ports}. Tailscale lets them reach only devices shared with them. Atlas joins unshared, so they '
                         'cannot open it, but sharing Atlas later would let them in.')
    if rules.placed:
        return text, notes
    grant, owners = grant_for(login), OWNERS
    expected = old | {'tagOwners': owners | old.get('tagOwners', {}), 'grants': [grant, *old.get('grants', [])]}
    inserts, extra = [], {}
    for key, value in [('tagOwners', owners), ('grants', [grant])]:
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


def build(planner, spec, ops):
    """Derive every request, dependency, expected state and display string from the fixed menu."""
    api = planner.api
    steps, warnings = [], ['Risk of partial changes. A failed check stops the remaining steps.']
    atlas = spec == {'recipe': 'atlas'}
    service = 'tailscale' if atlas else 'cloudflare'
    key = api.key(service)
    if atlas:
        title = 'Connect Atlas to Tailscale'
        target = planner.targets.get('atlas')
        if not target:
            raise ops.Refused('unknown_target', 'Register atlas in a trusted Main terminal with sudo linko-cloud-approver target-add atlas VM-NAME.')
        main, used = inventory(planner, ops)
        old, etag = api.policy()
        policy, notes = atlas_policy(old, main['login'], used, ops, api.clean)
        placed = policy == old
        join = planner.joining('atlas', target, TAG, 300)
        scope = (f"Every device signed in to Tailscale as {main['login']}, the owner of Main ({main['host']}), may open Atlas (tag:atlas) on TCP 8787. "
                 'The grant includes nobody else, also not people you share devices with. '
                 + ('Existing rules also include Atlas: see the warnings. ' if notes else 'No other rule includes Atlas. ')
                 + 'No rule lets tag:atlas start connections to other devices.')
        checks = 'check Main, its owner, that no rule lets Atlas out and that no device has tag:atlas yet.'
        if placed:
            steps = [{'operation': 'verify_policy', 'text': f'The policy is already in place, so it is not written again. {scope} Read it again and {checks}'}]
            undo = 'This card does not change the policy. Remove the device separately.'
        else:
            change = planner.draft('tailscale_set_policy', {'policy': policy})
            if change.previous != {'policy': old, 'etag': etag}:
                raise ops.Refused('changed', 'The policy changed during planning.')
            steps = [
                {'operation': 'tailscale_set_policy', 'draft': dataclasses.asdict(change), 'text': 'Back up and extend the tailnet policy. ' + scope},
                {'operation': 'verify_policy', 'text': f'Read back the live policy, compare its rules with the plan and {checks}'}]
            warnings += change.warnings
            undo = 'Policy rollback needs a new approval. Remove the device separately.'
        steps += [
            {'operation': 'tailscale_create_auth_key', 'draft': dataclasses.asdict(join),
             'delivery': planner.guests.JOIN, 'failure': 'DELETE /tailnet/-/keys/{created_id}',
             'text': f"Join {ops.quote(target['domain'])} ({target['uuid']}) to the tailnet with a fresh, preauthorized, single-use tag:atlas key (5 minutes). Revoke on failure."},
            {'operation': 'verify_device', 'text': 'Match the running guest to the only device with tag:atlas, and check the policy, Main and its owner again.'}]
        warnings += notes + ['Atlas stays in the tailnet until removed. Tailnet admins can assign this tag.']
        # What execute() checks again, wherever the steps stand.
        facts = {'undoable': 'no' if placed else 'partly', 'atlas': {'main': main, 'target': target, 'policy': policy}}
    else:
        title = 'Update Cloudflare settings and DNS'
        items = spec.get('steps') if isinstance(spec, dict) else None
        if not isinstance(items, list) or set(spec) != {'steps'} or not 2 <= len(items) <= 5:
            raise ops.Refused('invalid', 'Choose the atlas recipe or 2 to 5 Cloudflare setting or DNS updates.')
        paths = set()
        for item in items:
            if not isinstance(item, dict) or set(item) != {'operation', 'args'} or item['operation'] not in ELIGIBLE:
                raise ops.Refused('not_allowed', 'Only zone setting changes and DNS record updates can be grouped.')
            draft = planner.draft(**item)
            if item['operation'] == 'cloudflare_update_dns_record' and draft.previous['record']['id'] != item['args']['record_id']:
                raise ops.Refused('changed', 'Cloudflare returned a different DNS target.')
            path = draft.send['path']
            if path in paths or not draft.inverse:
                raise ops.Refused('invalid', 'Each grouped change needs a distinct reversible target.')
            paths.add(path)
            warnings.extend(draft.warnings)
            if draft.undoable != 'yes':
                warnings.append(draft.undo_text)
            steps.append({**item, 'draft': dataclasses.asdict(draft), 'text': draft.summary + ' ' + path})
        undo, facts = 'Each rollback needs a separate approval.', {'undoable': 'partly'}
    diffs = []
    for number, step in enumerate(steps, 1):
        step['after'] = number - 1
        if 'draft' in step:
            diffs.append(f"Step {number} · {step['operation']}\n" + step['draft']['diff'])
    display = {'summary': title, 'warnings': warnings, 'diff': '\n\n'.join(diffs), 'steps': [s['text'] for s in steps]}
    text = json.dumps(display, ensure_ascii=False)
    if api.clean(text) != text or any('***' in part for part in diffs):
        raise ops.Refused('hidden', 'Cannot show this group in full.')
    return {**display, **facts, 'service': service, 'sequence': steps, 'undo_text': undo,
            'account': hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()}


def rights(value):
    """The capabilities of a key without the fields that say no, which Tailscale may leave out or add."""
    return {k: found for k, v in value.items() if (found := rights(v))} if isinstance(value, dict) else value


def recheck(plan, fresh, ops, clean):
    """Refuses when what the card said is no longer so. The texts are not compared: a device that came or went may change a warning."""
    changed = 'changed since the card was made'
    if plan['account'] != fresh['account']:
        raise ops.Refused('changed', f'The saved {plan["service"]} key {changed}. Request a new plan.')
    if 'atlas' in plan and (text := difference(*(ops.hujson(p['atlas']['policy']) for p in (plan, fresh)), ops, clean)):
        raise ops.Refused('changed', f'The live policy {changed}, in {text} Request a new plan.')
    for number, (old, new) in enumerate(itertools.zip_longest(plan['sequence'], fresh['sequence'], fillvalue={}), 1):
        old, new = ({k: v for k, v in step.items() if k != 'text'} for step in (old, new))
        if same(old, new):
            continue
        if 'atlas' in plan and 'tailscale_set_policy' in (old.get('operation'), new.get('operation')):
            text = f'The text of the live policy {changed} (its layout, its comments, or the change was already saved).'
        else:
            what = difference(*((step.get('draft') or {}).get('previous') or {} for step in (old, new)), ops, clean)
            text = f'Step {number} ({old.get("operation")}) {changed}' + (f', in {what}' if what else '.')
        raise ops.Refused('changed', f'{text} Request a new plan.')


def execute(service, plan, ops, save, canonical):
    """Stop at the first discrepancy. Persist the inverse before each write and the last verified step afterwards."""
    api = ops.Api(service.cloud)
    plan_id, steps = plan['id'], plan['sequence']
    record = {'status': 'none', 'progress': {}, 'inverses': {}, 'completed': 0}
    path = service.file(plan_id, 'undo')
    uncertain = False
    key_id = None

    def checkpoint():
        save(path, canonical(record))

    def guard():
        job = service.jobs.get(plan_id)
        if not job or not job.check():
            raise ops.Refused('cancelled', 'The job ended or stopped responding.')
        if not plan['created_at'] <= service.now() < plan['expires_at']:
            raise ops.Refused('expired', 'The approval expired.')

    def send(draft):
        nonlocal uncertain
        guard()
        uncertain = True
        try:
            return api.write(plan['service'], draft['send'])
        except ops.Refused:  # explicit refusal, unlike a lost response
            uncertain = False
            raise

    def settled(check):
        """Repeat a check for a short while: Tailscale may show a saved policy or a new device a little later."""
        end = service.clock() + SETTLE_SECONDS
        while True:
            guard()
            try:
                return check()
            except Unsettled as late:
                text = str(late)
            except service.cloud.Offline:
                text = 'Tailscale could not be reached for a check.'
            left = end - service.clock()
            if left <= 0:
                raise ops.Refused('changed', f'{text} It was checked again for {SETTLE_SECONDS} seconds.')
            service.sleep(min(2, left))

    def current(joined=None):
        """The addresses other devices hold now, once Main, its owner and the VM are the ones on the card."""
        planner = service.planner(api)
        main, used = inventory(planner, ops, joined)
        old, target = atlas['main'], planner.targets.get('atlas')
        for what, expected, found in (('The registered VM target atlas', atlas['target'], target), ("Main's device", old['node'], main['node']),
                                      ("Main's owner", old['login'], main['login'])):
            if not same(expected, found):
                raise ops.Refused('changed', f'{what} changed: expected {shown(expected, ops)}, found {shown(found, ops)}.')
        return used

    def verify():
        used, live = current(joined), ops.hujson(api.policy()[0])
        # Judged by the rules and addresses of this moment: a removed device may have freed an address for Atlas.
        Rules(live, atlas['main']['login'], used, ops, api.clean).reaching()
        if text := difference(ops.hujson(atlas['policy']), live, ops, api.clean):
            raise Unsettled(f'The live policy differs from the plan in {text}')

    def verify_joined():
        nonlocal joined
        try:
            joined = service.guests.identity(atlas['target'])
        except Exception:
            raise Unsettled(f'The VM {vm} does not report a running Tailscale.') from None
        verify()

    number, joined, atlas = 1, None, plan.get('atlas')
    vm = atlas and ops.quote(atlas['target']['domain'])
    try:
        guard()
        if atlas:
            current()
        recheck(plan, build(service.planner(api), plan['spec'], ops), ops, api.clean)
        for number, step in enumerate(steps, 1):
            guard()
            operation, draft = step['operation'], step.get('draft')
            try:
                service.audit('step', required=True, plan=plan_id, step=number, operation=operation)
            except OSError:
                raise ops.Refused('audit', 'The root audit log could not be written.') from None
            if operation == 'verify_policy':
                settled(verify)
            elif operation == 'verify_device':
                settled(verify_joined)
                key_id = None  # used and verified
            elif operation == 'tailscale_create_auth_key':
                service.guests.ready(atlas['target'])
                settled(verify)
                answer = send(draft)
                if answer.get('keyType', 'auth') != 'auth' or answer.get('id') == api.key('tailscale')['id'] or answer.get('scopes'):
                    raise ops.Refused('unverified', 'Tailscale did not answer with a new device key.')
                key_id = ops.DEVICE(answer.get('id'))
                record['progress'] = {'key_id': key_id}
                checkpoint()
                key = answer.get('key')
                if not isinstance(key, str) or not key:
                    raise ops.Refused('unverified', 'Tailscale created a key but did not return it.')
                api.secrets.append(key)
                wanted, given = (rights(v) or {} for v in (json.loads(draft['send']['body'])['capabilities'], answer.get('capabilities')))
                if not same(wanted, given):
                    raise ops.Refused('unverified', f'The new key has other rights than planned: expected {shown(wanted, ops)}, found {shown(given, ops, api.clean)}.')
                service.guests.ready(atlas['target'])
                settled(verify)
                guard()
                if not service.guests.join(atlas['target'], key):
                    raise ops.Refused('join_failed', f'The VM {vm} did not join the tailnet.')
                # A guest command exit alone cannot establish success.
            else:
                if operation in ELIGIBLE:
                    fresh = service.planner(api).draft(operation, step['args'])
                    if canonical(dataclasses.asdict(fresh)) != canonical(draft):
                        raise ops.Refused('changed', 'The target changed. Request a new plan.')
                elif operation != 'tailscale_set_policy':
                    raise ops.Refused('invalid', 'Unsupported step.')
                record['inverses'][str(number)] = draft['inverse']
                record['status'] = 'available'
                checkpoint()
                send(draft)
                if operation in ELIGIBLE:
                    live = api.get('cloudflare', draft['send']['path'])
                    expected = json.loads(draft['send']['body'])
                    if any(k not in live or canonical(live[k]) != canonical(v) for k, v in expected.items()):
                        raise ops.Unknown()
                uncertain = False
            record['completed'] = number
            checkpoint()
            service.audit('step_done', plan=plan_id, step=number)
        facts = {}
        if plan['service'] == 'tailscale':
            facts['key'] = {'id': record['progress']['key_id'], 'target': 'atlas', 'tag': TAG, 'expires': 'used up', 'outcome': 'joined'}
        return service.finish(plan, 'done', f'Completed all {len(steps)} steps.', **facts)
    except Exception as error:
        code = error.code if isinstance(error, ops.Refused) else 'verification_failed'
        reason = (str(error) if isinstance(error, ops.Refused) else 'Tailscale or Cloudflare could not be reached.' if isinstance(error, service.cloud.Offline)
                  else 'The operation or verification did not return a reliable result.')
        if uncertain and operation == 'tailscale_create_auth_key' and not key_id:
            reason += ' A new key may exist. Inspect and revoke it in Tailscale now.'
        if key_id:
            reason = reason.replace(' No key was created.', '')
            revoked = service.revoke(api, key_id)
            service.audit('key_cleanup', plan=plan_id, revoked=revoked)
            reason += f' Key id {key_id} ' + ('revoked.' if revoked else 'could not be confirmed revoked. Check it in Tailscale now.')
        status = 'unknown' if uncertain else 'partial' if record['completed'] else 'refused'
        prefix = f"Completed {record['completed']} of {len(steps)} steps. Stopped at step {number}. "
        return service.finish(plan, status, prefix + api.clean(reason) + (' ' + service.UNKNOWN if uncertain else ''), code)
