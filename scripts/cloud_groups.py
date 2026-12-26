"""Root-only grouped plans. The caller supplies the installed menu and service, never executable steps."""
import dataclasses
import hashlib
import ipaddress
import json
import re
import secrets
import threading
import time

SECONDS = 480
ELIGIBLE = ('cloudflare_set_zone_setting', 'cloudflare_update_dns_record')
TAG = 'tag:atlas'
DEVICES = '/tailnet/-/devices?fields=all'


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


def inventory(planner, ops, joined=None):
    data = planner.api.get('tailscale', DEVICES)
    rows = data.get('devices')
    if not isinstance(rows, list) or set(data) != {'devices'}:
        raise ops.Refused('inventory', 'Cannot verify the complete tailnet device list.')
    mains, tagged, ids = [], [], set()
    for row in rows:
        node, tags = row.get('nodeId'), row.get('tags', [])
        if not node or node in ids or not isinstance(tags, list):
            raise ops.Refused('inventory', 'Device identity or tags are unclear.')
        ids.add(node)
        if TAG in [tag.lower() for tag in tags]:
            tagged.append(row)
        if row['name'].lower().rstrip('.') == planner.address:
            mains.append(row)
    if len(mains) != 1 or mains[0].get('authorized') is not True:
        raise ops.Refused('main', 'Cannot identify Main uniquely by the configured origin host in this tailnet.')
    main = mains[0]
    addresses = [a for a in main['addresses'] if ipaddress.ip_address(a) in ipaddress.ip_network('100.64.0.0/10')]
    if len(addresses) != 1 or any(addresses[0] in r['addresses'] for r in rows if r is not main):
        raise ops.Refused('main', 'Main needs a unique Tailscale IPv4 address.')
    if joined is None:
        if tagged:
            raise ops.Refused('occupied', 'Another device already has tag:atlas.')
    elif (not joined or len(tagged) != 1 or tagged[0]['nodeId'] != joined or tagged[0] is main
          or tagged[0]['tags'] != [TAG] or tagged[0].get('authorized') is not True):
        raise ops.Refused('unverified', 'The guest and the authorized tag:atlas device do not match.')
    # The only new node allowed at final verification is the one identified inside the guest.
    if joined:
        ids.remove(joined)
    return {'host': planner.address, 'node': ops.DEVICE(main['nodeId']), 'ip': addresses[0], 'peers': sorted(ids)}


def atlas_policy(text, ip, ops):
    """Extend only explicit allow lists whose existing selectors cannot include the new tagged identity."""
    openings = {}
    old = ops.hujson(text, openings)
    unsafe = ops.Refused('scope', 'Cannot prove Atlas isolation. Review existing rules separately with a fresh approval.')
    if (set(old) - {'tagOwners', 'groups', 'acls', 'grants', 'tests', 'ssh'} or
            not ('acls' in old or old.get('grants')) or TAG in json.dumps(old).lower()):
        raise unsafe
    selector = r'(?:tag:[a-z0-9-]+|group:[a-z0-9_-]+|autogroup:member|[\w.+-]+@[\w.-]+)'
    for section in ('acls', 'grants', 'ssh'):
        for rule in old.get(section, []):
            for field in ('src', 'dst'):
                values = rule.get(field)
                pattern = selector + (r':[0-9,*-]+' if section == 'acls' and field == 'dst' else '')
                if not isinstance(values, list) or not values or any(not re.fullmatch(pattern, v) for v in values):
                    raise unsafe
    for members in old.get('groups', {}).values():
        if not isinstance(members, list) or any(not re.fullmatch(r'[\w.+-]+@[\w.-]+', v) for v in members):
            raise unsafe
    grant = {'src': [ip], 'dst': [TAG], 'ip': ['tcp:8787']}
    owners = {TAG: ['autogroup:admin']}
    expected = old | {'tagOwners': owners | old.get('tagOwners', {}), 'grants': [grant, *old.get('grants', [])]}
    inserts, extra = [], {}
    for key, value in [('tagOwners', owners), ('grants', [grant])]:
        if key in old:
            inserts.append((openings[key], '\n    ' + json.dumps(value)[1:-1] + ','))
        else:
            extra[key] = value
    if extra:
        inserts.append((openings[None], '\n  ' + json.dumps(extra, indent=2)[2:-2].strip() + ','))
    for at, addition in sorted(inserts, reverse=True):
        text = text[:at] + addition + text[at:]
    if ops.hujson(text) != expected:
        raise unsafe
    return text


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
        main = inventory(planner, ops)
        old, etag = api.policy()
        policy = atlas_policy(old, main['ip'], ops)
        change = planner.draft('tailscale_set_policy', {'policy': policy})
        if change.previous != {'policy': old, 'etag': etag}:
            raise ops.Refused('changed', 'The policy changed during planning.')
        join = planner.enrollment('atlas', target, TAG, 300)
        scope = f"Only Main ({main['host']}, {main['ip']}) may initiate TCP 8787 to tag:atlas. Atlas cannot initiate to Main or peers."
        steps = [
            {'operation': 'tailscale_set_policy', 'main': main, 'draft': dataclasses.asdict(change),
             'text': 'Back up and extend the tailnet policy. ' + scope},
            {'operation': 'verify_policy', 'text': 'Read back the exact live policy and check Main and tag exclusivity.'},
            {'operation': 'tailscale_create_auth_key', 'draft': dataclasses.asdict(join),
             'delivery': planner.guests.JOIN, 'failure': 'DELETE /tailnet/-/keys/{created_id}',
             'text': f"Enroll {ops.quote(target['domain'])} ({target['uuid']}) with a fresh, preauthorized, single-use tag:atlas key (5 minutes). Revoke on failure."},
            {'operation': 'verify_device', 'text': 'Match the running guest to the sole authorized tag:atlas device and recheck the policy.'}]
        warnings += change.warnings + ['Atlas stays enrolled until removed. Tailnet admins can assign this tag.']
        undo = 'Policy rollback needs a new approval. Remove the device separately.'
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
        undo = 'Each rollback needs a separate approval.'
    diffs = []
    for number, step in enumerate(steps, 1):
        step['after'] = number - 1
        if 'draft' in step:
            diffs.append(f"Step {number} · {step['operation']}\n" + step['draft']['diff'])
    display = {'summary': title, 'warnings': warnings, 'diff': '\n\n'.join(diffs), 'steps': [s['text'] for s in steps]}
    text = json.dumps(display, ensure_ascii=False)
    if api.clean(text) != text or any('***' in part for part in diffs):
        raise ops.Refused('hidden', 'Cannot show this group in full.')
    return {**display, 'service': service, 'sequence': steps, 'undo_text': undo,
            'account': hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()}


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

    def verify(joined=None):
        planner = service.planner(api)
        if (planner.targets.get('atlas') != target or inventory(planner, ops, joined) != steps[0]['main']
                or api.policy()[0] != steps[0]['draft']['send']['body']):
            raise ops.Refused('changed', 'Live policy, Main or target differs from the plan. Check the tailnet before requesting a fresh approval.')

    number = 1
    try:
        guard()
        rebuilt = build(service.planner(api), plan['spec'], ops)
        if canonical(rebuilt) != canonical({k: plan[k] for k in rebuilt}):
            raise ops.Refused('changed', 'The approved plan no longer matches current state. Request a new plan.')
        if plan['service'] == 'tailscale':
            target = steps[2]['draft']['previous']['target']
        for number, step in enumerate(steps, 1):
            guard()
            operation, draft = step['operation'], step.get('draft')
            try:
                service.audit('step', required=True, plan=plan_id, step=number, operation=operation)
            except OSError:
                raise ops.Refused('audit', 'The root audit log could not be written.') from None
            if operation == 'verify_policy':
                verify()
            elif operation == 'verify_device':
                joined = service.guests.identity(target)
                verify(joined)
                key_id = None  # used and verified
            elif operation == 'tailscale_create_auth_key':
                service.guests.ready(target)
                verify()
                answer = send(draft)
                if answer.get('keyType') != 'auth' or answer.get('id') == api.key('tailscale')['id'] or answer.get('scopes'):
                    raise ops.Unknown()
                key_id = ops.DEVICE(answer.get('id'))
                record['progress'] = {'key_id': key_id}
                checkpoint()
                key = answer.get('key')
                if (not isinstance(key, str) or not key
                        or canonical(answer.get('capabilities')) != canonical(json.loads(draft['send']['body'])['capabilities'])):
                    raise ops.Unknown()
                api.secrets.append(key)
                service.guests.ready(target)
                verify()
                guard()
                if not service.guests.join(target, key):
                    raise ops.Unknown()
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
        reason = str(error) if isinstance(error, ops.Refused) else 'The operation or verification did not return a reliable result.'
        if uncertain and operation == 'tailscale_create_auth_key' and not key_id:
            reason += ' A new key may exist. Inspect and revoke it in Tailscale now.'
        if key_id:
            revoked = service.revoke(api, key_id)
            service.audit('key_cleanup', plan=plan_id, revoked=revoked)
            reason += f' Key id {key_id} ' + ('revoked.' if revoked else 'could not be confirmed revoked. Check it in Tailscale now.')
        status = 'unknown' if uncertain else 'partial' if record['completed'] else 'refused'
        prefix = f"Completed {record['completed']} of {len(steps)} steps. Stopped at step {number}. "
        return service.finish(plan, status, prefix + reason + (' ' + service.UNKNOWN if uncertain else ''), code)
