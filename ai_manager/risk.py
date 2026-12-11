"""Security risk of one concrete action, decided by code (no model call): what the Approve card warns about.

admin() looks at an Admin change (the current state against the proposed one), browser() at a browser control and the
value going into it. Both return None for anything that does not weaken security, else {'drawback': one or two plain
lines, 'alternative': a narrower way or '', 'narrower': args of that narrower change (Admin only) or None}.
request_warnings() says when the owner's request itself deserves a second look: the first message of a chat,
unrelated to the recent conversation, or looking pasted.
"""
import copy
import json
import re

# ---- the Tailscale policy -------------------------------------------------------------------------------------------
ALL_PORTS = (0, 65535)
BROAD = frozenset({'*', 'autogroup:member', 'autogroup:members', 'autogroup:shared', 'autogroup:tagged',
                   'autogroup:danger-all'})
ADMINS = 'autogroup:admin'


def _list(value):
    return value if isinstance(value, list) else []


def _dict(value):
    return value if isinstance(value, dict) else {}


def _ports(text):
    for part in str(text).split(','):
        low, _, high = part.strip().partition('-')
        if low.isdigit() and (not high or high.isdigit()):
            yield int(low), int(high or low)
        else:
            yield ALL_PORTS  # '*' and anything unreadable count as every port


def _posture(rule):
    return json.dumps(rule['srcPosture'], sort_keys=True) if rule.get('srcPosture') else None


def reach(policy):
    """What the policy lets through: {(src, dst, proto, low, high, posture)}. No acls and no grants = allow all."""
    if 'acls' not in policy and 'grants' not in policy:
        return {('*', '*', None, *ALL_PORTS, None)}
    found = set()
    for rule in map(_dict, _list(policy.get('acls'))):
        if rule.get('action', 'accept') != 'accept':
            continue
        for src in _list(rule.get('src') or rule.get('users')):
            for entry in _list(rule.get('dst') or rule.get('ports')):
                host, _, ports = str(entry).rpartition(':')
                for low, high in _ports(ports):
                    proto = str(rule.get('proto') or '') or None
                    found.add((str(src), host or str(entry), proto, low, high, _posture(rule)))
    for rule in map(_dict, _list(policy.get('grants'))):
        for src in _list(rule.get('src')):
            for dst in _list(rule.get('dst')):
                for spec in _list(rule.get('ip')):
                    proto, _, ports = str(spec).rpartition(':')
                    for low, high in _ports(ports):
                        found.add((str(src), str(dst), proto or None, low, high, _posture(rule)))
                if rule.get('app'):
                    app = 'app:' + json.dumps(rule['app'], sort_keys=True)
                    found.add((str(src), str(dst), app, *ALL_PORTS, _posture(rule)))
    return found


def _covered(new, old):
    src, dst, proto, low, high, posture = new
    app = str(proto).startswith('app:')
    return any(o[0] in ('*', src) and o[1] in ('*', dst) and (o[2] == proto or (o[2] is None and not app))
               and o[3] <= low and high <= o[4] and o[5] in (None, posture) for o in old)


def _ssh(policy):
    return {(str(rule.get('action')), str(s), str(d), str(u)) for rule in map(_dict, _list(policy.get('ssh')))
            for s in _list(rule.get('src')) for d in _list(rule.get('dst')) for u in _list(rule.get('users'))}


def _ssh_covered(new, old):
    action, src, dst, user = new
    return any(o[1:] == (src, dst, user) and (o[0] == 'accept' or action == o[0]) for o in old)


def _members(value, path=()):
    if isinstance(value, dict):
        return {pair for key, item in value.items() for pair in _members(item, (*path, key))}
    return {(path, str(item)) for item in _list(value)}


def _attrs(policy):
    return {(str(t), str(a)) for rule in map(_dict, _list(policy.get('nodeAttrs')))
            for t in _list(rule.get('target')) for a in _list(rule.get('attr'))}


def _where(item):
    src, dst, proto, low, high, _ = item
    port = 'every port' if (low, high) == ALL_PORTS else f'port {low}' if low == high else f'ports {low}-{high}'
    if str(proto).startswith('app:'):
        port = 'app permissions'
    return f'{"everyone" if src == "*" else src} → {"every machine" if dst == "*" else dst}, {port}'


def acl_findings(old, new):
    """Plain lines for every way the new policy is weaker than the old one ([] = not weaker)."""
    old, new = _dict(old), _dict(new)
    found = []
    if _attrs(new) - _attrs(old) and any(a == 'funnel' for _, a in _attrs(new) - _attrs(old)):
        found.append('Lets machines publish services to the whole internet (Funnel).')
    before = reach(old)
    opened = sorted((t for t in reach(new) if not _covered(t, before)), key=str)
    if opened:
        more = f' and {len(opened) - 2} more' if len(opened) > 2 else ''
        found.append(f'Opens new access: {"; ".join(map(_where, opened[:2]))}{more}.')
    ssh_before = _ssh(old)
    shells = sorted((t for t in _ssh(new) if not _ssh_covered(t, ssh_before)), key=str)
    if shells:
        found.append(f'Opens SSH access: {shells[0][1]} → {shells[0][2]} as {shells[0][3]}.')
    for section, text in (('groups', 'Adds people to a group that rules already trust'),
                          ('ipsets', 'Widens an address set that rules already trust'),
                          ('tagOwners', 'Lets more people tag machines')):
        had = _dict(old.get(section))
        added = [(k, m) for k, v in _dict(new.get(section)).items() if k in had
                 for m in _list(v) if m not in _list(had[k])]
        if added:
            found.append(f'{text}: {added[0][1]} → {added[0][0]}.')
    if _members(_dict(new.get('autoApprovers'))) - _members(_dict(old.get('autoApprovers'))):
        found.append('Approves routes or exit nodes automatically, without asking you.')
    hosts = _dict(new.get('hosts'))
    if moved := [k for k, v in _dict(old.get('hosts')).items() if k in hosts and hosts[k] != v]:
        found.append(f'Points the allowed name {moved[0]} at a different address.')
    postures = _dict(new.get('postures'))
    if (old.get('defaultSrcPosture') and new.get('defaultSrcPosture') != old.get('defaultSrcPosture')) or any(
            set(map(str, _list(v))) - set(map(str, _list(postures.get(k)))) for k, v in
            _dict(old.get('postures')).items() if k in postures):
        found.append('Weakens the device security checks.')
    return found


def _admin_source(old):
    """The narrowest admin source the CURRENT policy already knows (never one the proposal brings itself)."""
    for names in (_dict(old.get('hosts')), _dict(old.get('tagOwners'))):
        if found := sorted(n for n in names if 'admin' in n.lower()):
            return found[0]
    return ADMINS


def narrowed_acl(old, new):
    """(policy, source): the new policy with every newly opened broad source replaced by an admin one, or None."""
    old, new = _dict(old), _dict(new)
    source, result = _admin_source(old), copy.deepcopy(new)
    before, ssh_before = reach(old), _ssh(old)
    for section in ('acls', 'grants', 'ssh'):
        for rule in map(_dict, _list(result.get(section))):
            key = 'users' if section == 'acls' and 'src' not in rule else 'src'
            sources = _list(rule.get(key))

            def opens(src):
                if src not in BROAD:
                    return False
                single = {section: [{**rule, key: [src]}]}
                if section == 'ssh':
                    return any(not _ssh_covered(t, ssh_before) for t in _ssh(single))
                return any(not _covered(t, before) for t in reach(single))
            if bad := [s for s in sources if opens(s)]:
                rule[key] = list(dict.fromkeys([*(s for s in sources if s not in bad), source]))
    if result in (new, old):
        return None
    return result, source


# ---- Admin changes --------------------------------------------------------------------------------------------------
STRENGTH = {'block': 4, 'challenge': 3, 'managed_challenge': 3, 'js_challenge': 2, 'log': 0}


def _risk(drawback, alternative='', narrower=None):
    return {'drawback': drawback, 'alternative': alternative, 'narrower': narrower}


def admin(op, args, before, saved=None):
    """The risk of one Admin change; `before` is the state it was planned against."""
    if op == 'tailscale_set_acl':
        old = before['policy'] or {}
        found = acl_findings(old, args['policy'])
        if not found:
            return None
        text = ' '.join(found[:2])
        if narrow := narrowed_acl(old, args['policy']):
            return _risk(text, f'Narrower: allow the new access only from {narrow[1]}.', {'policy': narrow[0]})
        return _risk(text)
    if op == 'github_add_deploy_key':
        if args['read_only']:
            return _risk('Creates a key: whoever holds its private half can read the whole repository until you '
                         'remove it by hand.')
        return _risk('Creates a key that can PUSH code: whoever holds its private half can change the repository.',
                     'Narrower: the same key, read-only.', {**args, 'read_only': True})
    if op == 'github_restore_branch_protection':
        now, then = before or {}, saved or {}
        weaker = [text for key, text in (('allow_force_pushes', 'force-pushes'), ('allow_deletions', 'deleting it'))
                  if then.get(key) and not now.get(key)]
        dropped = [k for k in ('enforce_admins', 'required_pull_request_reviews', 'required_status_checks',
                               'restrictions', 'lock_branch') if now.get(k) and not then.get(k)]
        if not weaker and not dropped:
            return None
        what = f'allows {" and ".join(weaker)} again' if weaker else 'drops branch rules that are on now'
        return _risk(f'Weakens the branch protection: it {what}, so history or reviews can be bypassed.')
    if op == 'cloudflare_update_rule':
        old = before['rule']
        if not old['enabled'] or old['action'] == 'log':
            return None
        weaker = not args['enabled'] or STRENGTH[args['action']] < STRENGTH.get(old['action'], 0)
        if not weaker and args['expression'] == old['expression']:
            return None
        text = ('Weakens your firewall: requests this rule stops today would get through.' if weaker else
                'Changes which requests the firewall stops: some blocked today may get through.')
        narrow = {**args, 'enabled': True, 'action': 'managed_challenge', 'expression': old['expression']}
        if weaker and old['action'] == 'block' and STRENGTH[args['action'] if args['enabled'] else 'log'] < 3 \
                and narrow != args:
            return _risk(text, 'Narrower: keep the rule on and only challenge those visitors.', narrow)
        return _risk(text)
    if op == 'cloudflare_update_dns_record':
        return _dns_risk(args, before)
    return None


REDIRECTING = ('A', 'AAAA', 'CNAME', 'MX')


def _dns_risk(args, before):
    """Changing where an existing A/AAAA/CNAME/MX record points, or switching Cloudflare's proxy off."""
    old, new = before['record'], before['new']
    kind = old['type']
    if kind not in REDIRECTING:
        return None
    unproxied = bool(old.get('proxied')) and not new.get('proxied')
    moved = any(old.get(k) != new.get(k) for k in ('name', 'content', 'priority'))
    if not unproxied and not moved:
        return None  # only the ttl changes: nothing goes anywhere else
    parts = []
    if moved:
        parts.append('Mail could go to another server or be lost.' if kind == 'MX' else
                     'Visitors could be sent to another server: traffic to this name goes elsewhere.')
    if unproxied:
        parts.append('Turning the Cloudflare proxy off shows your server\'s real IP address to everyone.')
    if unproxied and moved:
        narrow = {**args, 'proxied': True, **({'ttl': 1} if args.get('ttl', 1) != 1 else {})}
        return _risk(' '.join(parts), 'Narrower: make the same change but keep the Cloudflare proxy on.', narrow)
    return _risk(' '.join(parts))


# ---- browser actions ------------------------------------------------------------------------------------------------
def _p(pattern):
    return re.compile(pattern, re.I)


CONTROLS = (
    (_p(r'\b(generate|create|new|add|reveal|share|regenerate|rotate|issue)\b[^.]{0,30}'
        r'\b(tokens?|(api |ssh |access |deploy |auth )?keys?|secrets?|credentials?|app passwords?)\b'),
     'Creates or shares a key or token: anyone who gets it can use your account until you revoke it.',
     'Give it only the access and lifetime this job needs.'),
    (_p(r'\b(disable|turn off|remove|delete|deactivate|bypass|skip|pause)\b[^.]{0,30}\b(2fa|mfa|two[- ]factor|'
        r'authentication|sign[- ]?in|login|firewall|waf|protection|(firewall|access|security|acl) rules?|'
        r'verification|security)\b'),
     'Turns a protection off: your account or service is easier to get into.',
     'Keep it on and allow only the one exception you need.'),
    (_p(r'\b(make|set|change)\b[^.]{0,20}\bpublic\b|^\s*public\b|\b(enable|turn on)\b[^.]{0,20}\b(funnel|'
        r'public access)\b|\b(open|expose|forward|publish)\b[^.]{0,20}\b(ports?|to the internet|publicly)\b'),
     'Makes something reachable by anyone on the internet.', 'Keep it private and add only the people who need it.'),
    (_p(r'\b(invite|add|grant)\b[^.]{0,30}\b(members?|collaborators?|users?|admins?|owners?|access|devices?)\b|'
        r'\ballow (all|everyone|any)\b'),
     'Gives more people or devices access.', 'Give only the lowest role that does the job.'),
)
OPEN_VALUE = _p(r'0\.0\.0\.0/0|::/0|"\*:\*"')
KEY_VALUE = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY|ssh-(ed25519|rsa) AAAA|\bgh[pousr]_[A-Za-z0-9]{20,}|'
                       r'\btskey-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9_-]{20,}')


def browser(action, facts, value='', key=''):
    """The risk of one browser action on a control (facts from the driver), else None."""
    if action == 'press' and key not in ('Enter', 'Space'):
        return None
    if action in ('fill', 'select'):
        if OPEN_VALUE.search(value):
            return _risk('Opens access to everyone (the value allows any address).', 'Name only the addresses you need.')
        if KEY_VALUE.search(value):
            return _risk('Puts a key or token into this website: it can then use what the key opens.',
                         'Use a new key with the least access, only for this site.')
        if action == 'fill':
            return None
        if value.strip().lower() in ('public', 'anyone', 'everyone'):
            return _risk(CONTROLS[2][1], CONTROLS[2][2])
    if action not in ('click', 'press', 'select'):
        return None
    for text in (facts.get('name') or '', facts.get('label') or ''):
        for pattern, drawback, alternative in CONTROLS:
            if pattern.search(text):
                return _risk(drawback, alternative)
    return None


# ---- the owner's request --------------------------------------------------------------------------------------------
FIRST = 'This is the first message in this chat: nothing before it explains why. Approve only if you really want this.'
UNRELATED = 'This does not follow from what you were talking about. Approve only if you really want this.'
PASTED = ('Your message looks pasted (long or formatted like AI or web output). If someone else wrote these steps, '
          'check them before approving.')
HANDOFF = 'This job was handed over by Admin; you did not type it in this chat.'
STOPWORDS = frozenset('please this that with from have want could would should make then them they what when also just '
                      'need like your here there into about some will does done okay thanks'.split())
AI_PHRASES = _p(r"as an ai\b|here(’|')?s (how|what|a step)|here (is|are) the (steps|commands)|i hope this helps|"
                r'follow these steps|^step 1\b|run the following|copy and paste|great question|certainly!')
FORMATTING = (r'^#{1,6} ', r'```', r'(?:^[ \t]*(?:[-*•]|\d+\.) [^\n]*(?:\n|\Z)){3}', r'\*\*[^*\n]+\*\*', r'^\|.*\|$')


def looks_pasted(text):
    marks = sum(bool(re.search(p, text, re.M)) for p in FORMATTING) + 2 * bool(re.search(AI_PHRASES.pattern, text,
                                                                                         re.I | re.M))
    return len(text) >= 1500 or marks >= 2 or (marks >= 1 and len(text) >= 400)


def _words(text):
    return {w[:5] for w in re.findall(r'[^\W\d_]{4,}', text.lower()) if w not in STOPWORDS}


def request_warnings(db, execution_id):
    """Warnings about the owner message that started this turn ([] when there is none or nothing stands out)."""
    row = db.one("SELECT rowid AS position,content,conversation_id FROM messages WHERE execution_id=? AND role='user'",
                 (execution_id,)) if execution_id else None
    if not row:
        return []
    earlier = db.all("SELECT role,content FROM messages WHERE conversation_id=? AND rowid<? AND content!='' AND "
                     "role IN ('user','assistant') ORDER BY rowid DESC LIMIT 8",
                     (row['conversation_id'], row['position']))
    warnings = []
    words = _words(row['content'])
    if not any(r['role'] == 'user' for r in earlier):
        warnings.append(FIRST)
    elif len(words) >= 3 and not words & _words(' '.join(r['content'][-4000:] for r in earlier)):
        warnings.append(UNRELATED)
    if looks_pasted(row['content']):
        warnings.append(PASTED)
    return warnings
