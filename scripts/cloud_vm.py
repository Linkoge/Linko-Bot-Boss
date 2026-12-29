"""The VM job of the root cloud approver: connect one of Main's own VMs to the tailnet, in steps that can be repeated.

Every run looks at the live state, skips what is already right, continues with the first missing step and stops at a real
failure, which it names together with the next step. Nothing about an earlier run is remembered or needed.
"""
import hashlib
import ipaddress
import json
import re

SETTLE_SECONDS = 30  # how long a check is repeated while Tailscale may only be slow to show a change
KEY_SECONDS = 300
CLIENT = 'tag:sysadmin'  # the tag of Bot Boss's own Tailscale key: it may only hand out tags which this tag owns
PORTS, OTHER_PORTS = {'atlas': [8787]}, [21118]  # what the owner's devices need: Bot Boss on atlas, RustDesk on any other VM
DEVICES = '/tailnet/-/devices?fields=all'
LOGIN = r'[\w.+-]+@[\w.-]+'
PEOPLE = r'autogroup:(?:member|owner|admin|it-admin|network-admin|billing-admin|auditor)'
TAILNET = [ipaddress.ip_network(n) for n in ('100.64.0.0/10', 'fd7a:115c:a1e0::/48')]  # where Tailscale takes device addresses from


class Unsettled(Exception):
    """Not (yet) as planned; Tailscale may only be slow to show it. The text says what differs."""


def default_tag(vm):
    """tag:NAME, in the letters a tag may have."""
    name = re.sub('[^a-z0-9]+', '-', vm.lower()).strip('-')
    return 'tag:' + (name if name[:1].isalpha() else f'vm-{name}')[:50].rstrip('-')


def owners_for(policy):
    """The owners of a new tag: the admins, and Bot Boss's own key where it has a tag."""
    return ['autogroup:admin', *([CLIENT] if CLIENT in (policy.get('tagOwners') or {}) else [])]


def grant_for(login, tag, ports):
    return {'src': [login], 'dst': [tag], 'ip': [f'tcp:{port}' for port in ports]}


def meaning(value):
    """A value of the policy without what Tailscale does not read anything from: the order of names, rules and members, and repeats."""
    if isinstance(value, dict):
        return {k: meaning(v) for k, v in sorted(value.items())}
    return sorted({json.dumps(meaning(v), sort_keys=True) for v in value}) if isinstance(value, list) else value


def same(one, other):
    """Equal in meaning. Compared as text, because Python's == says that true is 1."""
    return json.dumps(meaning(one)) == json.dumps(meaning(other))


def shown(value, ops, clean=str):
    return 'nothing' if value is None else ops.plain(clean(json.dumps(value, ensure_ascii=False)))[:400]


def difference(expected, found, ops, clean=str):
    """The first section, and in it the first rule or name, whose meaning differs, with both values. '' when there is none."""
    for section in [*expected, *(k for k in found if k not in expected)]:
        old, new = expected.get(section), found.get(section)
        if same(old or None, new or None):  # an empty section says as much as none
            continue
        where = ops.quote(section)
        if isinstance(old, dict) and isinstance(new, dict):
            name = next(k for k in [*old, *new] if k not in old or k not in new or not same(old[k], new[k]))
            where, old, new = f'{ops.quote(name)} in {where}', old.get(name), new.get(name)
        elif isinstance(old, list) and isinstance(new, list):
            old, new = (next((x for x in one if not any(same(x, y) for y in other)), None) for one, other in ((old, new), (new, old)))
        return f'{where}: expected {shown(old, ops, clean)}, found {shown(new, ops, clean)}.'
    return ''


def network(value):
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None


def inventory(planner, ops, tag, joined=None):
    """(Main and its owner, the addresses other devices of this tailnet hold now, the other devices with `tag`), from Tailscale's
    own device list. `joined` is the node id reported inside the VM: that device must have the tag."""
    rows = planner.api.get('tailscale', DEVICES).get('devices')
    if not isinstance(rows, list):
        raise ops.Refused('inventory', 'Tailscale gave no device list. Next step: ask again in a moment.')
    rows = [row for row in rows if isinstance(row, dict)]

    def label(row):
        return f'{ops.quote(row.get("name"))} (node id {ops.plain(row.get("nodeId"))})'

    def tags(row):
        return [str(t).lower() for t in row.get('tags') or []]
    mains = [row for row in rows if str(row.get('name')).lower().rstrip('.') == planner.address]
    if len(mains) != 1 or mains[0].get('authorized') is not True or not mains[0].get('nodeId'):
        raise ops.Refused('main', f'Cannot tell which device is Main: expected one authorized device named {ops.quote(planner.address)}, found '
                                  f'{", ".join(map(label, mains)) or "none"}{" (not authorized)" if len(mains) == 1 else ""}. Next step: if Main was renamed, '
                                  'the host agent runs `linko-cloud-approver install --origin` with the new address.')
    main = mains[0]
    if main.get('tags'):
        raise ops.Refused('main', f'Main is tagged ({ops.plain(", ".join(main["tags"]))}). A tagged device belongs to no person, so it is unknown whose '
                                  'devices may open the VM. Next step: sign Main in to Tailscale as the owner, without a tag.')
    login = main.get('user')
    if main.get('isExternal') or not isinstance(login, str) or not re.fullmatch(LOGIN, login):
        raise ops.Refused('main', 'Tailscale does not name a clear owner of Main, so it is unknown whose devices may open the VM. Next step: sign Main in to '
                                  'Tailscale as the owner.')
    if joined:
        vm = next((row for row in rows if row.get('nodeId') == joined), None)
        if not vm:
            raise Unsettled(f'Tailscale does not list the joined VM (node id {joined}).')
        if tags(vm) != [tag] or vm.get('authorized') is not True or not vm.get('addresses'):
            raise Unsettled(f'The joined VM {label(vm)} differs: expected authorized, only {tag} and an address; found authorized '
                            f'{shown(vm.get("authorized"), ops)}, tags {shown(vm.get("tags"), ops)}, addresses {shown(vm.get("addresses"), ops)}. Next step: '
                            f'propose tailscale_authorize_device or tailscale_set_device_tags with device_id {joined}.')
    # An address of a device shared in from another tailnet is not reserved in this one.
    used = {str(found.network_address) for row in rows if row.get('nodeId') != joined and not row.get('isExternal')
            for a in row.get('addresses') or [] if (found := network(a))}
    others = [label(row) for row in rows if tag in tags(row) and row.get('nodeId') != joined]
    return {'host': planner.address, 'node': ops.DEVICE(main['nodeId']), 'login': login}, used, others


def covers(net, used):
    """Could the VM get an address in this network? Not one that another device of this tailnet holds."""
    if net.version == 6 and net.overlaps(ipaddress.ip_network('::ffff:0:0/96')):
        return True  # IPv4 written as IPv6
    return any(net.version == n.version and net.overlaps(n) for n in TAILNET) and not (
        net.num_addresses == 1 and str(net.network_address) in used)


class Rules:
    """Reads a policy for one question: which rules include a device whose only identity is `tag`? A tagged device has no
    user, so logins, autogroup:member and autogroup:self never include it. A rule that lets the VM start connections, or whose
    source cannot be read, is refused by name; everything else is only said."""

    def __init__(self, policy, login, tag, used, ops, clean=str):
        self.policy, self.login, self.tag, self.used, self.ops, self.clean = policy, login, tag, used, ops, clean
        self.hosts, self.groups, self.owners = (v if isinstance(v := policy.get(k), dict) else {} for k in ('hosts', 'groups', 'tagOwners'))

    def refuse(self, where, why):
        raise self.ops.Refused('scope', f'The VM could start connections to other devices: {where} {why}. Next step: narrow that part of the policy with propose '
                                        'tailscale_set_policy (such as autogroup:member instead of "*"), or connect the VM with another tag; then ask again.')

    def includes(self, value):
        """Whether this selector includes the VM, or could once the VM has an address; None when it cannot be read."""
        value = value.lower() if isinstance(value, str) else ''
        if value in ('*', 'autogroup:tagged', 'autogroup:danger-all', self.tag):
            return True
        if re.fullmatch(rf'tag:[a-z0-9-]+|user:\S+|svc:\S+|{LOGIN}|{PEOPLE}|autogroup:(?:shared|self|internet)', value):
            return False
        if value in self.groups:
            found = [False if re.fullmatch(LOGIN, str(m)) else self.includes(m) for m in self.groups[value] or [] if m != value]
            return True if True in found else None if None in found else False
        net = network(self.hosts.get(value, value))
        return covers(net, self.used) if net else None

    def shown(self, value):
        """A selector as the owner reads it: with the people or the address behind a name."""
        behind = ', '.join(map(str, self.groups[value] or [])) if value in self.groups else self.hosts.get(value)
        return self.ops.plain(self.clean(f'{value} ({behind})' if behind else value))

    def each(self, section):
        """(where, rule, sources, destinations) of every rule, in today's or the older field names."""
        for number, rule in enumerate(self.policy.get(section) or [], 1):
            if isinstance(rule, dict):
                yield (f'rule {number} in "{section}"', rule,
                       *([str(v) for v in found] if isinstance(found := rule.get(new, rule.get(old)), list) else [str(found)]
                         for new, old in (('src', 'users'), ('dst', 'ports'))))

    def outward(self):
        """Refuses whatever lets the VM start connections."""
        if 'acls' not in self.policy and not self.policy.get('grants'):
            self.refuse('the policy', 'has no "acls" or "grants" rules, and Tailscale then allows everything')
        for name, owners in self.owners.items():
            if name.lower() != self.tag and any(str(o).lower() in (self.tag, 'autogroup:tagged') for o in owners or []):
                self.refuse(f'{self.ops.quote(name)} in "tagOwners"', f'lets {self.tag} take that tag too')
        for section in ('acls', 'grants', 'ssh'):
            for where, _, sources, _ in self.each(section):
                for source in sources:
                    if (included := self.includes(source)) is not False:
                        self.refuse(where, f'has the source {self.ops.quote(self.clean(source))}, which ' + ('could include it' if included else 'cannot be read'))

    def inward(self):
        """[(where, sources, destination, ports as text, does it hold without conditions, [(first, last port)])] of the rules that let someone reach the VM."""
        found = []
        for section in ('acls', 'grants', 'ssh'):
            for where, rule, sources, targets in self.each(section):
                for target in targets:
                    host, ports = target.rpartition(':')[::2] if section == 'acls' else (target, rule.get('ip') or [])
                    if self.includes(re.sub(r'^\[(.*)\]$', r'\1', host)) is False:
                        continue
                    if section == 'ssh':
                        text, spans = 'Tailscale SSH', []
                    else:
                        proto = str(rule.get('proto', ''))
                        named = [f'{proto}:{p}' if proto else p for p in ports.split(',')] if section == 'acls' else [str(p) for p in ports]
                        spans = [(int(m[1] or 0), int(m[2] or m[1] or 65535)) for p in named if (m := re.fullmatch(r'(?:(?:tcp|6):)?(?:\*|(\d+)(?:-(\d+))?)', p))]
                        text = ', '.join(['all ports' if p == '*' else f'port {p}' if p.isdigit() else p.replace('tcp:', 'TCP ') for p in named] + [f'app permission {a}' for a in rule.get('app') or {}])
                    found.append((where, sources, host, self.ops.plain(text), not {'srcPosture', 'via'} & set(rule), spans))
        return found

    def is_owner(self, source):
        return source.lower() in ('*', 'autogroup:member', self.login.lower()) or self.login.lower() in [str(m).lower() for m in self.groups.get(source) or []]


def with_vm(text, login, tag, ports, used, ops, clean=str):
    """(new text, what is added, what the owner should know). Adds what is missing of one tag owner and one grant and leaves every
    other character alone; the text comes back unchanged when the live rules already mean the same."""
    openings = {}
    old = ops.hujson(text, openings)
    rules, notes = Rules(old, login, tag, used, ops, clean), []
    rules.outward()
    spans = []
    for where, sources, target, what, plain, found in rules.inward():
        where = where[0].upper() + where[1:]
        people = [s for s in sources if s != 'autogroup:shared']
        if plain and any(map(rules.is_owner, sources)):
            spans += found
        if people:
            notes.append(f'{where} already lets {", ".join(map(rules.shown, people))} reach the VM: {what} (destination {ops.quote(rules.shown(target))}). It stays as it is.')
        if len(people) < len(sources):
            notes.append(f'{where} is for people you share devices with (autogroup:shared) and its destination {ops.quote(rules.shown(target))} includes the VM: '
                         f'{what}. The VM joins unshared, so they cannot open it, but sharing it later would let them in.')
    for where, rule, _, _ in rules.each('nodeAttrs'):
        if any(rules.includes(t) is not False for t in rule.get('target') or []):
            notes.append(f'{where[0].upper() + where[1:]} also gives the VM {ops.plain(", ".join(map(str, rule.get("attr") or ["an app"])))}.')
    needed = [p for p in ports if not any(first <= p <= last for first, last in spans)]
    tagged = tag in [name.lower() for name in rules.owners]
    missing = {**({} if tagged else {'tagOwners': {tag: owners_for(old)}}), **({'grants': [grant_for(login, tag, needed)]} if needed else {})}
    if not missing:
        return text, missing, notes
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
        raise ops.Refused('invalid', 'The policy could not be extended without touching what is there. Next step: add this with propose tailscale_set_policy, then '
                                     f'ask again: {shown(missing, ops, clean)}')
    return text, missing, notes


class Vm:
    """One run. `service` is the Approver: its clock, its audit log and its ordinary changes, each recorded with its own undo."""
    STEPS = ('look', 'policy', 'join', 'check')
    NAMES = {'look': 'read Main, the VM, the device list and the policy', 'policy': 'put what is missing into the tailnet policy',
             'join': 'join the VM to the tailnet', 'check': 'check the finished connection'}

    def __init__(self, service, api, ops, vm, tag=None, ports=None):
        self.service, self.api, self.ops = service, api, ops
        self.planner = service.planner(api)
        self.target = service.guests.find(vm)
        self.vm, self.tag, self.ports = ops.quote(vm), tag or default_tag(vm), ports or PORTS.get(vm, OTHER_PORTS)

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
            raise Unsettled(f'The VM {self.vm} belongs to a tailnet, but its Tailscale is not running. Next step, in the VM: sudo tailscale up') from None

    def look(self):
        """(Main and its owner, the node id of the VM or None, live policy text, the text with nothing missing, what is added, notes)."""
        return self.settled(self.live)

    def live(self):
        node = self.node()
        main, used, others = inventory(self.planner, self.ops, self.tag, node)
        live, _ = self.api.policy()
        policy, missing, notes = with_vm(live, main['login'], self.tag, self.ports, used, self.ops, self.api.clean)
        if others:
            notes.append(f'Other devices have {self.tag} too and get the same access: {", ".join(others)}.')
        return main, node, live, policy, missing, notes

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
        main, node, live, policy, missing, notes = self.look()
        left = [self.NAMES[s] for s, open_ in (('policy', policy != live), ('join', not node)) if open_]
        added = [*(['the tag ' + self.tag] if 'tagOwners' in missing else []), *(['that access as one rule'] if 'grants' in missing else [])]
        text = (f"Connect the VM {self.vm} ({self.target['where']}) to Tailscale as {self.tag}. Every device signed in as {main['login']}, the owner of Main "
                f"({main['host']}), may then open it on TCP {', '.join(map(str, self.ports))}. No rule lets the VM start connections to other devices. "
                + (f'The tailnet policy gets {" and ".join(added)}; nothing else in it changes.' if added else 'The tailnet policy already allows this and stays as it is.'))
        facts = [main, self.target, self.tag, self.ports, notes, self.api.key('tailscale')['id']]
        return {'operation': 'connect_vm', 'service': 'tailscale', 'summary': self.api.clean(text), 'left': left,
                'warnings': [self.api.clean(n) for n in notes], 'undoable': 'partly',
                'undo_text': 'The policy can be put back by undo; the device is removed separately.',
                'state': hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()}

    # the steps: each returns whether there was something to do

    def policy(self):
        _, _, live, policy, _, _ = self.look()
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
        self.change('tailscale_create_auth_key', self.planner.joining(self.target, self.tag, KEY_SECONDS))
        return True

    def check(self):
        if not self.checked():
            raise self.ops.Refused('unverified', f'The VM {self.vm} is not in the tailnet: expected a running Tailscale with {self.tag}, found none.')
        return True

    def checked(self):
        """The node id of the VM, or None. Refuses when the rules are not in place, whoever changed them."""
        _, node, live, policy, missing, _ = self.look()
        if policy != live:
            raise self.ops.Refused('unverified', f'The live policy no longer has what the VM needs; missing: {shown(missing, self.ops, self.api.clean)}.')
        return node

    def change(self, operation, draft):
        made = self.service.run(self.api, operation, draft)
        if made['status'] != 'done':
            more = (f' Next step: Bot Boss\'s own Tailscale key may not hand out {self.tag}. Add "{CLIENT}" to the owners of {self.tag} in "tagOwners" with propose '
                    'tailscale_set_policy.') if made['code'] == 'service_error' and 'tag' in made['text'].lower() else ''
            raise self.ops.Refused('unknown_outcome' if made['status'] == 'unknown' else made['code'] or 'failed', made['text'] + more)

    def run(self):
        done = []
        for number, step in enumerate(self.STEPS, 1):
            try:
                self.service.audit('step', required=True, operation='connect_vm', step=step)
                made = getattr(self, step)()
            except Exception as error:
                code, reason = ((error.code, str(error)) if isinstance(error, self.ops.Refused) else
                                ('audit', 'The root audit log could not be written.') if isinstance(error, OSError) else
                                ('unreachable', 'Tailscale could not be reached.') if isinstance(error, self.service.cloud.Offline) else
                                ('internal', f'Internal error ({type(error).__name__}).'))
                status = 'unknown' if code == 'unknown_outcome' else 'failed'
                self.service.audit('result', operation='connect_vm', status=status, code=code, step=step)
                return {'operation': 'connect_vm', 'status': status, 'code': code, 'steps': [*done, {'step': self.NAMES[step], 'status': status}],
                        'text': f'Stopped at step {number} of {len(self.STEPS)} ({self.NAMES[step]}): {self.api.clean(reason)} '
                                'Running it again continues here; finished steps are not repeated.'}
            done.append({'step': self.NAMES[step], 'status': 'done' if made else 'already done'})
        self.service.audit('result', operation='connect_vm', status='done', code='')
        return {'operation': 'connect_vm', 'status': 'done', 'code': '', 'steps': done, 'text': f'The VM {self.vm} is connected as {self.tag} and checked.'}
