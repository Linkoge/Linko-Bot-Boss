"""The VM job (scripts/cloud_vm.py): one question, then steps that look at the live state and can be repeated.

Against the real root service in a temporary folder with fake Tailscale and a fake VM (tests/fake_cloud.py). Every name, login
and address is invented; every key is made at run time.
"""
import json

import pytest
from test_cloud_access import act, admin, box, cloud_install, db, dump, nothing_installed  # noqa: F401
from test_cloud_approver import ACL, HOST, OPEN_ACL, approver

from ai_manager import admin_api, cloud_access, confirm

ASK, POLICY, KEYS = 'ask_the_owner', '/tailnet/-/acl', '/tailnet/-/keys'


@pytest.fixture
def rows(box):  # noqa: F811
    """The live device list. The VM appears in it, with the tag of its key, once it has joined."""
    box.vm.names = {'atlas': 'u-atlas'}
    rows = [{'name': HOST, 'nodeId': 'n2CNTRL', 'addresses': ['100.70.0.1'], 'authorized': True, 'user': 'alice@example.com'}]
    box.cloud.store['/tailnet/-/devices'] = {'devices': rows}
    before = box.vm.agent

    def agent(*args):
        answer = before(*args)
        if box.vm.state == 'Running' and not any(r['nodeId'] == 'n3CNTRL' for r in rows):
            rows.append({'name': 'atlas.example.ts.net', 'nodeId': 'n3CNTRL', 'tags': ['tag:atlas'], 'addresses': ['100.70.0.2'], 'authorized': True})
        return answer
    box.vm.agent, box.vm.self_id = agent, 'n3CNTRL'
    return rows


def connect(db):  # noqa: F811
    """The question, the owner's yes, and the result."""
    asked = admin(db, 'atlas')
    assert asked['status'] == ASK, asked
    return admin(db, 'atlas')


def sent(box):  # noqa: F811
    return [c[1] for c in box.cloud.writes]


def steps(result):
    return [s['status'] for s in result['steps']]


@pytest.mark.smoke
def test_one_question_then_ordered_scoped_and_checked_steps(db, box, rows):  # noqa: F811
    asked = admin(db, 'atlas')
    assert asked['status'] == ASK and 'alice@example.com' in asked['summary'] and 'TCP 8787' in asked['summary'] and '"atlas"' in asked['summary']
    assert 'gets the tag tag:atlas and that access as one rule' in asked['summary']
    assert asked['left'] == ['put what is missing into the tailnet policy', 'join the VM to the tailnet'] and not box.cloud.writes
    result = admin(db, 'atlas')
    assert result['status'] == 'done' and steps(result) == ['done'] * 4 and sent(box) == [POLICY, KEYS]
    calls = [(c[0], c[1]) for c in box.cloud.calls]
    write, create = calls.index(('POST', POLICY)), calls.index(('POST', KEYS))
    assert ('GET', POLICY) in calls[write + 1:create] and ('GET', POLICY) in calls[create + 1:]  # checked after each step
    old = approver.operations.hujson(ACL)
    old['tagOwners']['tag:atlas'] = ['autogroup:admin']
    assert approver.operations.hujson(box.cloud.policy) == old | {'grants': [OWN_GRANT]} and '/* only Alice */' in box.cloud.policy
    assert json.loads(box.cloud.writes[1][2])['capabilities']['devices']['create'] == {
        'tags': ['tag:atlas'], 'reusable': False, 'preauthorized': True, 'ephemeral': False}
    assert not any(k in box.everything_written() + dump(db) + json.dumps(result) for k in box.cloud.secrets())

    # again: nothing left, so no question and nothing sent
    again = admin(db, 'atlas')
    assert again['status'] == 'done' and 'already connected' in again['text'] and len(box.cloud.writes) == 2
    # the policy step is an ordinary change with its own way back
    policy = next(c for c in admin(db, 'list')['changes'] if c['operation'] == 'tailscale_set_policy')
    admin(db, 'undo', change_id=policy['id'])
    assert admin(db, 'undo', change_id=policy['id'])['status'] == 'done' and box.cloud.policy == ACL


# The shape of a grown policy; every name, login and address is invented.
GROWN = """// Tailnet of Alice
{
  "groups": {"group:family": ["bob@example.org", "carol@example.org",],},
  "hosts": {
    "printer": "192.0.2.40", // not a tailnet address
    "alice-pc": "100.70.0.9",
    "office": "10.20.0.0/16",
  },
  "tagOwners": {"tag:server": ["autogroup:admin"], "tag:panel": [],},
  /* Funnel: members may publish */
  "nodeAttrs": [
    {"target": ["autogroup:member"], "attr": ["funnel"],},
  ],
  "acls": [
    {"action": "accept", "src": ["alice@example.com"], "dst": ["*:*"]}, // the owner everywhere
    {"action": "accept", "src": ["autogroup:member"], "dst": ["autogroup:self:*"]},
    {"action": "accept", "src": ["autogroup:shared"], "dst": ["100.70.0.9:443", "tag:panel:8443"]}, // the shared panel
    {"action": "accept", "src": ["alice-pc", "100.70.0.1", "office"], "proto": "tcp", "dst": ["printer:9100,631", "192.0.2.0/24:80-90"]},
    {"action": "accept", "src": ["group:family", "tag:server"], "dst": ["[fd7a:115c:a1e0::9]:22"]},
  ],
  "grants": [
    // an older grant
    {"src": ["alice@example.com"], "dst": ["tag:panel"], "ip": ["tcp:443"], "app": {"example.com/cap/panel": [{"role": "admin"}]}},
  ],
  "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot"], "checkPeriod": "12h",}],
  "tests": [{"src": "alice@example.com", "accept": ["tag:panel:443"],}],
}
"""
PEER = {'name': 'alice-pc.example.ts.net', 'nodeId': 'n9CNTRL', 'addresses': ['100.70.0.9', 'fd7a:115c:a1e0::9'], 'authorized': True,
        'user': 'alice@example.com'}
USED = {'100.70.0.1', *PEER['addresses']}
NARROW = GROWN.replace('"dst": ["*:*"]}, // the owner', '"dst": ["tag:server:*"]}, // the owner')  # no rule for a new VM yet


def extended(text):
    text, _, notes = approver.cloud_vm.with_vm(text, 'alice@example.com', 'tag:atlas', [8787], USED, approver.operations)
    return text, notes


OWN_TAG, OWN_GRANT = {'tag:atlas': ['autogroup:admin']}, {'src': ['alice@example.com'], 'dst': ['tag:atlas'], 'ip': ['tcp:8787']}


def with_rule(section, rule):
    text = GROWN.replace(f'"{section}": [', f'"{section}": [{json.dumps(rule)},', 1)
    assert text != GROWN
    return text


def rule(src, dst='tag:panel:22'):
    return {'action': 'accept', 'src': [src], 'dst': [dst]}


@pytest.mark.parametrize('src,dst,said', [
    ('autogroup:shared', '*:*', ['share devices with (autogroup:shared)', '"*"', 'sharing it later would let them in']),
    ('group:family', '100.64.0.0/10:22', ['group:family (bob@example.org, carol@example.org)', 'port 22']),
    ('tag:server', '100.70.0.77:8787', ['tag:server', '100.70.0.77']),
    ('bob@example.org', 'fd7a:115c:a1e0::/48:*', ['bob@example.org', 'all ports']),
])
def test_the_question_names_every_existing_way_in(src, dst, said):
    notes = extended(with_rule('acls', rule(src, dst)))[1]
    assert len(notes) == 2 and all(part in notes[0] for part in said), notes


def test_the_question_reads_grants_too_and_is_quiet_without_a_way_in():
    grant = {'src': ['bob@example.org', 'autogroup:shared'], 'dst': ['*'], 'ip': ['tcp:8787'], 'app': {'example.com/cap/x': [{}]}}
    notes = extended(with_rule('grants', grant))[1]
    assert len(notes) == 3 and 'TCP 8787, app permission example.com/cap/x' in notes[1] and 'autogroup:shared' in notes[2]
    assert extended(NARROW)[1] == []


@pytest.mark.parametrize('policy,said', [
    *[(with_rule('acls', rule(src)), ['rule 1 in "acls"', src, 'could include it']) for src in
      ('*', '100.64.0.0/10', '100.70.0.0/24', '100.70.0.77', '0.0.0.0/0', '::/0', 'fd7a:115c:a1e0::/48', '::ffff:100.70.0.0/120')],
    (with_rule('acls', rule('wide')).replace('"hosts": {', '"hosts": {"wide": "100.70.0.0/16",'), ['rule 1 in "acls"', '"wide"']),
    (with_rule('acls', rule('group:mixed')).replace('"groups": {', '"groups": {"group:mixed": ["bob@example.org", "100.64.0.0/11"],'),
     ['rule 1 in "acls"', '"group:mixed"', 'could include it']),
    (with_rule('acls', rule('group:mixed')).replace('"groups": {', '"groups": {"group:mixed": ["wide"],')
     .replace('"hosts": {', '"hosts": {"wide": "100.70.0.0/16",'), ['"group:mixed"', 'could include it']),
    (with_rule('grants', {'src': ['*'], 'dst': ['tag:panel'], 'ip': ['*']}), ['rule 1 in "grants"', '"*"']),
    (with_rule('ssh', {**rule('100.64.0.0/10', 'tag:panel'), 'users': ['root']}), ['rule 1 in "ssh"', '100.64.0.0/10']),
    (with_rule('grants', {'src': ['tag:atlas'], 'dst': ['tag:panel'], 'ip': ['*']}), ['rule 1 in "grants"', '"tag:atlas"', 'could include it']),
    (with_rule('acls', {'action': 'accept', 'users': ['*'], 'ports': ['*:*']}), ['rule 1 in "acls"', '"*"']),  # the older field names
    (with_rule('acls', rule('autogroup:tagged')), ['rule 1 in "acls"', 'could include it']),
    (GROWN.replace('"tag:panel": []', '"tag:panel": ["tag:atlas"]'), ['"tag:panel" in "tagOwners"', 'take that tag']),
    ('{}', ['no "acls" or "grants"']),
    # a source that cannot be read
    *[(with_rule('acls', rule(src)), ['rule 1 in "acls"', src, 'cannot be read']) for src in ('group:nobody', 'ipset:lab', 'unknown-host')],
])
def test_what_could_let_the_vm_out_is_refused_by_name_with_the_next_step(policy, said):
    with pytest.raises(approver.Refused) as refused:
        extended(policy)
    assert all(part in str(refused.value) for part in ['could start connections to other devices', 'Next step', *said]), refused.value


@pytest.mark.parametrize('policy', [
    with_rule('acls', {**rule('bob@example.org'), 'srcPosture': ['posture:x']}), with_rule('acls', rule('user:*@example.com')),
    *[with_rule('acls', rule('bob@example.org', dst)) for dst in ('svc:web:443', 'autogroup:internet:*', 'tag:panel:ssh')],
    *[GROWN.replace('"tests"', f'"{name}"') for name in ('autoApprovers', 'ipsets', 'postures')],
    GROWN.replace('"192.0.2.40"', '"printer.example.com"'), with_rule('nodeAttrs', {'target': ['tag:panel'], 'app': {}})])
def test_what_says_nothing_about_the_vm_does_not_stand_in_the_way(policy):
    assert not [n for n in extended(policy)[1] if 'alice@example.com' not in n and 'cannot' in n]


def test_a_node_attribute_for_the_vm_is_said():
    notes = extended(with_rule('nodeAttrs', {'target': ['*'], 'attr': ['funnel']}))[1]
    assert 'Rule 1 in "nodeAttrs" also gives the VM funnel.' in notes


@pytest.mark.parametrize('had,needs', [
    ({'src': ['alice@example.com'], 'dst': ['*'], 'ip': ['*']}, False), ({'src': ['autogroup:member'], 'dst': ['tag:atlas'], 'ip': ['tcp:8000-9000']}, False),
    ({'src': ['Alice@Example.com', 'bob@example.org'], 'dst': ['100.64.0.0/10'], 'ip': ['8787']}, False),
    ({'src': ['alice@example.com'], 'dst': ['*'], 'ip': ['udp:*']}, True), ({'src': ['alice@example.com'], 'dst': ['*'], 'ip': ['tcp:22']}, True),
    ({'src': ['bob@example.org'], 'dst': ['*'], 'ip': ['*']}, True), ({'src': ['alice@example.com'], 'dst': ['*'], 'ip': ['*'], 'srcPosture': ['posture:x']}, True)])
def test_access_that_is_there_in_other_words_is_not_added_again(had, needs):
    text = json.dumps({'tagOwners': {'tag:atlas': ['alice@example.com']}, 'acls': [], 'grants': [had]})
    now, _ = extended(text)
    assert (now != text) == needs and (not needs or approver.operations.hujson(now)['grants'] == [OWN_GRANT, had])


def test_a_policy_is_compared_by_meaning():
    ops, vm = approver.operations, approver.cloud_vm
    one = {'tagOwners': {'tag:a': ['x', 'y']}, 'grants': [{'src': ['a', 'b'], 'dst': ['*']}, {'src': ['c'], 'dst': ['*']}], 'ssh': []}
    other = {'grants': [{'dst': ['*'], 'src': ['c']}, {'dst': ['*'], 'src': ['b', 'a', 'a']}], 'tagOwners': {'tag:a': ['y', 'x']}}
    assert vm.difference(one, other, ops) == ''
    other['grants'][0]['src'] = ['d']
    assert vm.difference(one, other, ops) == '"grants": expected {"src": ["c"], "dst": ["*"]}, found {"dst": ["*"], "src": ["d"]}.'


@pytest.mark.parametrize('vm,tag', [('browser', 'tag:browser'), ('Desk_2.a', 'tag:desk-2-a'), ('7', 'tag:vm-7'), ('x' * 99, 'tag:' + 'x' * 50), ('_', 'tag:vm')])
def test_every_name_gives_a_valid_tag(vm, tag):
    assert approver.cloud_vm.default_tag(vm) == tag and approver.operations.TAG(tag) == tag


@pytest.mark.smoke
def test_a_vm_of_the_app_user_made_later_joins_under_its_own_tag_with_one_yes(db, box, rows):  # noqa: F811
    with pytest.raises(admin_api.Refused, match='Its VMs now: "atlas"'):
        admin(db, 'connect', vm='browser')
    assert not confirm.waiting(db, 'c1')
    box.mine.names['browser'] = 'u-browser'
    box.mine.self_id = 'n4CNTRL'
    before = box.mine.agent

    def agent(*args):
        answer = before(*args)
        if box.mine.state == 'Running' and len(rows) == 1:
            rows.append({'name': 'browser.example.ts.net', 'nodeId': 'n4CNTRL', 'tags': ['tag:browser'], 'addresses': ['100.70.0.3'], 'authorized': True})
        return answer
    box.mine.agent = agent
    box.cloud.policy = ACL.replace('"tagOwners": {', '"tagOwners": {"tag:sysadmin": ["autogroup:admin"],')
    asked = admin(db, 'connect', vm='browser')
    assert asked['status'] == ASK and '"browser" (qemu:///session)' in asked['summary'] and 'TCP 21118' in asked['summary'] and not box.cloud.writes
    assert admin(db, 'connect', vm='browser')['status'] == 'done' and sent(box) == [POLICY, KEYS]
    now = approver.operations.hujson(box.cloud.policy)
    assert now['tagOwners']['tag:browser'] == ['autogroup:admin', 'tag:sysadmin']  # Bot Boss's own key may hand it out
    assert now['grants'] == [{'src': ['alice@example.com'], 'dst': ['tag:browser'], 'ip': ['tcp:21118']}]
    assert 'already connected as tag:browser' in admin(db, 'connect', vm='browser')['text'] and box.vm.state == 'NeedsLogin'
    assert not any(k in box.everything_written() + dump(db) for k in box.cloud.secrets())


def test_the_yes_is_for_one_vm_only(db, box, rows):  # noqa: F811
    box.vm.names['other'] = 'u-other'
    assert admin(db, 'atlas')['status'] == ASK
    assert admin(db, 'connect', vm='other')['status'] == ASK and not box.cloud.writes
    for wrong in ({'tag': 'tag:server'}, {'ports': [22]}):
        assert admin(db, 'connect', vm='other', **wrong)['status'] == ASK and not box.cloud.writes


def test_a_tag_bot_boss_may_not_hand_out_names_the_next_step(db, box, rows):  # noqa: F811
    box.cloud.answer['POST', KEYS] = (400, {'message': 'requested tags [tag:atlas] are invalid or not permitted'})
    result = connect(db)
    assert result['status'] == 'failed' and 'Add "tag:sysadmin" to the owners of tag:atlas' in result['text'] and 'Stopped at step 3' in result['text']


def reformatted(text):
    """The same rules in another layout: other order of names, other spacing, other comments."""
    def turned(value):
        return {k: turned(value[k]) for k in reversed(value)} if isinstance(value, dict) else [turned(v) for v in value] if isinstance(value, list) else value
    return '// saved by Tailscale\n' + json.dumps(turned(approver.operations.hujson(text)), indent=7) + ' /* end */\n'


def device_change(rows, kind):
    if kind == 'added':
        rows.append({'name': 'new.example.ts.net', 'nodeId': 'n8CNTRL', 'authorized': False, 'tags': None})  # not even an address yet
    if kind == 'removed':
        rows.remove(next(r for r in rows if r['nodeId'] == 'n9CNTRL'))
    if kind in ('renamed', 'moved'):
        peer = next(r for r in rows if r['nodeId'] == 'n9CNTRL')
        peer |= {'name': 'other.example.ts.net'} if kind == 'renamed' else {'addresses': ['100.70.0.44']}


# ---- repeating it ---------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.parametrize('step,writes,again', [
    ('look', [], ['done', 'done', 'done', 'done']),
    ('policy', [POLICY], ['done', 'done', 'done', 'done']),
    ('policy shown late', [POLICY], ['done', 'already done', 'done', 'done']),
    ('join', [POLICY, KEYS], ['done', 'already done', 'done', 'done']),
    ('check', [POLICY, KEYS], None)])
def test_it_resumes_after_a_failure_at_each_step(db, box, rows, step, writes, again):  # noqa: F811
    """Also why a repeat used to be refused: the tag in the policy, or on the Atlas VM itself, was taken for somebody else's."""
    original = box.cloud.tailscale
    admin(db, 'atlas')  # the question
    if step == 'look':  # after the question was answered: the description is worked out first, then the first step looks again
        looks = []

        def lost(method, path, headers, body):
            looks.append(path.startswith('/tailnet/-/devices'))
            if sum(looks) > 1 and looks[-1]:
                raise approver.cloud.Offline()
            return original(method, path, headers, body)
        box.cloud.tailscale = lost
    if step == 'policy':
        box.cloud.answer['POST', POLICY] = (403, {'message': 'no'})
    if step == 'policy shown late':
        box.cloud.after_policy = lambda: setattr(box.cloud, 'readback', lambda _: ACL)
    if step == 'join':
        box.vm.join = 1
    if step == 'check':  # it joined; then the device list does not answer
        join = box.service.guests.join
        box.service.guests.join = lambda *args: (join(*args), box.cloud.answer.update({('GET', '/tailnet/-/devices'): approver.cloud.Offline()}))[0]
    result = admin(db, 'atlas')
    number = {'look': 1, 'policy': 2, 'policy shown late': 2, 'join': 3, 'check': 4}[step]
    assert result['status'] == 'failed' and f'Stopped at step {number} of 4' in result['text'] and len(result['steps']) == number, result
    assert [w for w in sent(box) if not w.startswith(KEYS + '/')] == writes

    # the cause is gone; the service was restarted meanwhile
    box.cloud.tailscale, box.cloud.answer, box.cloud.readback, box.vm.join = original, {}, lambda text: text, 0
    box.cloud.after_policy = lambda: None
    box.start()
    box.server.approver = box.service
    before = len(box.cloud.writes)
    if again is None:  # everything was done, so one look is enough
        result = admin(db, 'atlas')
        assert result['status'] == 'done' and len(box.cloud.writes) == before
    else:
        result = connect(db)
        assert result['status'] == 'done' and steps(result) == again, result
        assert sent(box)[before:] == ([POLICY] if again[1] == 'done' else []) + [KEYS]
    assert box.vm.state == 'Running' and box.cloud.policy.count('"tag:atlas"') == 2


@pytest.mark.parametrize('owners', [['autogroup:admin'], ['autogroup:admin', 'tag:sysadmin'], ['tag:sysadmin', 'autogroup:admin']])
@pytest.mark.parametrize('present', ['tagOwners', 'grants', 'both'])
def test_a_policy_that_has_some_of_the_atlas_pieces_already(db, box, rows, present, owners):  # noqa: F811
    live = approver.operations.hujson(ACL)
    if present != 'grants':
        live['tagOwners']['tag:atlas'] = owners
    if present != 'tagOwners':
        live['grants'] = [OWN_GRANT]
    box.cloud.policy = json.dumps(live, indent=2)
    result = connect(db)
    assert result['status'] == 'done' and steps(result) == ['done', 'already done' if present == 'both' else 'done', 'done', 'done']
    assert sent(box) == ([] if present == 'both' else [POLICY]) + [KEYS]
    now = approver.operations.hujson(box.cloud.policy)
    assert now['tagOwners']['tag:atlas'] == (OWN_TAG['tag:atlas'] if present == 'grants' else owners) and now['grants'] == [OWN_GRANT]


def test_a_joined_vm_without_the_policy_gets_only_the_policy(db, box, rows):  # noqa: F811
    assert connect(db)['status'] == 'done'
    box.cloud.policy = ACL
    asked = admin(db, 'atlas')
    assert asked['left'] == ['put what is missing into the tailnet policy']
    assert steps(admin(db, 'atlas')) == ['done', 'done', 'already done', 'done'] and sent(box) == [POLICY, KEYS, POLICY]


def test_an_old_partly_applied_card_does_not_stand_in_the_way(db, box, rows):  # noqa: F811
    """What an earlier version left: a used group plan with its result, a waiting one, and the policy it had saved."""
    policy = extended(ACL)[0]
    box.cloud.policy = policy
    for number, extra in (('1', {'claimed': True}), ('2', {})):
        plan = {'v': 2, 'id': number * 32, 'operation': 'connect_atlas', 'service': 'tailscale', 'summary': 'x', 'created_at': box.time, 'expires_at': box.time + 480,
                'undo_of': None, 'undoable': 'partly', 'undo_text': 'x', 'sequence': []}
        box.service.file(plan['id'], 'json').write_text(json.dumps(plan))
        if extra:
            box.service.file(plan['id'], 'claim').write_text('{"decision": "approved"}')
            box.service.file(plan['id'], 'result').write_text(json.dumps({'status': 'partial', 'code': 'unverified', 'text': 'x'}))
    box.start()
    box.server.approver = box.service
    assert not box.cloud.writes
    result = connect(db)
    assert result['status'] == 'done' and steps(result)[1] == 'already done' and sent(box) == [KEYS] and box.cloud.policy == policy


# ---- what is checked ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('change,said', [
    ({'tags': ['tag:server']}, 'Main is tagged'), ({'user': ''}, 'clear owner'), ({'user': None}, 'clear owner'),
    ({'isExternal': True}, 'clear owner')])
def test_atlas_needs_a_person_who_owns_main(db, box, rows, change, said):  # noqa: F811
    rows[0].update(change)
    with pytest.raises(admin_api.Refused, match=said):
        admin(db, 'atlas')
    assert not box.cloud.writes and not confirm.waiting(db, 'c1')


def test_what_cannot_be_kept_isolated_or_does_not_exist_is_no_question(db, box, rows):  # noqa: F811
    for policy in (OPEN_ACL, '{}', '{"acls":[],"grants":[{"src":["*"],"dst":["*"],"ip":["*"]}]}'):
        box.cloud.policy = policy
        with pytest.raises(admin_api.Refused, match='could start connections'):
            admin(db, 'atlas')
    box.vm.names = {}
    with pytest.raises(admin_api.Refused, match='no VM named "atlas"'):
        admin(db, 'atlas')
    for file in list(box.paths.store.iterdir()):
        file.unlink()
    calls = len(box.cloud.calls)
    with pytest.raises(admin_api.Refused, match='Settings'):
        admin(db, 'atlas')
    assert len(box.cloud.calls) == calls and not box.cloud.writes and not confirm.waiting(db, 'c1')


@pytest.mark.parametrize('incompatible', [{'protocol': 5}, {'version': {'files': {}}}, {'origin': ''}])
def test_a_service_of_another_version_changes_nothing(db, box, rows, incompatible, monkeypatch):  # noqa: F811
    status = box.service.status
    monkeypatch.setattr(box.service, 'status', lambda: status() | incompatible)
    with pytest.raises(admin_api.Refused, match='Settings'):
        admin(db, 'atlas')
    assert not box.cloud.calls


def test_atlas_keeps_a_grown_policy_exactly_and_the_question_tells_the_truth(db, box, rows):  # noqa: F811
    rows.append(dict(PEER))
    box.cloud.policy = GROWN
    asked = admin(db, 'atlas')
    warnings = ' '.join(asked['warnings'])
    assert 'Rule 1 in "acls" already lets alice@example.com reach the VM: all ports' in warnings and 'gets the tag tag:atlas;' in asked['summary']
    box.cloud.policy = NARROW
    assert admin(db, 'atlas')['status'] == ASK  # another question: that way in is gone
    assert 'autogroup:shared' not in warnings  # that rule names two other devices
    assert admin(db, 'atlas')['status'] == 'done'
    kept = box.cloud.policy
    for added in ('\n    "tag:atlas": ["autogroup:admin"],',
                  '\n    {"src": ["alice@example.com"], "dst": ["tag:atlas"], "ip": ["tcp:8787"]},'):
        assert kept.count(added) == 1
        kept = kept.replace(added, '')
    assert kept == NARROW  # comments, commas, order and every rule


def test_atlas_accepts_the_saved_policy_in_another_layout(db, box, rows):  # noqa: F811
    rows.append(dict(PEER))
    box.cloud.policy = GROWN
    box.cloud.after_policy = lambda: setattr(box.cloud, 'readback', reformatted)
    assert connect(db)['status'] == 'done'
    assert sent(box) == [POLICY, KEYS] and box.time == 1_800_000_000  # nothing to wait for


def test_atlas_waits_for_a_late_policy_and_a_late_device(db, box, rows):  # noqa: F811
    saved, listed, original = [], [], box.cloud.tailscale

    def late_policy():
        saved.append(box.time)
        box.cloud.readback = lambda text: ACL if box.time < saved[0] + 25 else text
    box.cloud.after_policy = late_policy

    def late_device(method, path, headers, body):
        if path.startswith('/tailnet/-/devices') and len(rows) == 2:
            listed.append(box.time)
            if len(listed) == 1:
                raise approver.cloud.Offline()
            if box.time < listed[0] + 25:
                shown = rows[:1] if box.time < listed[0] + 10 else [rows[0], rows[1] | {'tags': None, 'addresses': []}]
                return 200, {}, json.dumps({'devices': shown}).encode()
        return original(method, path, headers, body)
    box.cloud.tailscale = late_device
    assert connect(db)['status'] == 'done'
    assert 50 <= box.time - saved[0] <= 60 and sent(box) == [POLICY, KEYS]


def test_atlas_stops_when_the_saved_policy_never_shows(db, box, rows):  # noqa: F811
    start = box.time
    box.cloud.after_policy = lambda: setattr(box.cloud, 'readback', lambda _: ACL)
    result = connect(db)
    assert result['status'] == 'failed' and not box.cloud.auth_keys and box.time == start + 30
    for text in ('Stopped at step 2', 'The live policy differs from the saved one in "', 'found nothing', '30 seconds'):
        assert text in result['text'], result


@pytest.mark.parametrize('kind', ['added', 'removed', 'renamed', 'moved'])
def test_atlas_ignores_other_devices(db, box, rows, kind):  # noqa: F811
    rows.append(dict(PEER))
    box.cloud.after_policy = lambda: device_change(rows, kind)
    assert connect(db)['status'] == 'done' and len(box.cloud.auth_keys) == 1


@pytest.mark.parametrize('when', ['during', 'joining'])
@pytest.mark.parametrize('kind,said', [
    ('freed', ['rule 4 in "acls"', '"alice-pc"', 'could include it']),
    ('rule', ['rule 1 in "acls"', '"*"', 'could include it']),
    ('taken back', ['no longer has what the VM needs', 'tag:atlas'])])
def test_atlas_stops_and_says_what_differs(db, box, rows, kind, said, when):  # noqa: F811
    rows.append(dict(PEER))
    box.cloud.policy = NARROW

    def change():
        if kind == 'freed':
            device_change(rows, 'removed')
        if kind == 'rule':
            box.cloud.policy = box.cloud.policy.replace('"acls": [', f'"acls": [{json.dumps(rule("*"))},')
        if kind == 'taken back':
            box.cloud.policy = NARROW
    if when == 'during':  # once the policy step has seen its own change
        audit = box.service.audit
        box.service.audit = lambda event, **facts: (change() if facts.get('step') == 'join' and event == 'step' else None, audit(event, **facts))[1]
    else:
        join = box.service.guests.join
        box.service.guests.join = lambda *args: (join(*args), change())[0]
    result = connect(db)
    assert result['status'] == 'failed' and f'Stopped at step {3 if when == "during" else 4}' in result['text'], result
    assert all(part in result['text'] for part in said), result
    assert len(box.cloud.auth_keys) == (when == 'joining')


@pytest.mark.parametrize('what', ['owner', 'vm', 'way in'])
def test_who_or_what_it_is_for_changed_after_the_question(db, box, rows, what):  # noqa: F811
    assert admin(db, 'atlas')['status'] == ASK
    if what == 'owner':
        rows[0]['user'] = 'mallory@example.net'
    if what == 'vm':
        box.vm.names['atlas'] = 'u-made-again'  # another VM with the same name
    if what == 'way in':
        box.cloud.policy = json.dumps(approver.operations.hujson(ACL) | {'grants': [{'src': ['bob@example.org'], 'dst': ['*'], 'ip': ['*']}]})
    again = admin(db, 'atlas')
    assert again['status'] == ASK and 'changed since' in again['note'] and not box.cloud.writes
    assert admin(db, 'atlas')['status'] == 'done'


def test_other_uses_of_the_tag_are_said_and_do_not_stand_in_the_way(db, box, rows):  # noqa: F811
    """Whoever owns the tag, whatever else reaches it and whichever device has it too: the owner reads it in the one question."""
    box.cloud.policy = json.dumps({'tagOwners': {'tag:atlas': ['alice@example.com', 'autogroup:member']}, 'grants': [
        {**OWN_GRANT, 'ip': ['*']}, OWN_GRANT, {**OWN_GRANT, 'src': ['bob@example.org'], 'ip': ['tcp:22']}], 'acls': [],
        'tests': [{'src': 'tag:atlas', 'deny': ['tag:server:22']}]})
    rows.append({'name': 'spare.example.ts.net', 'nodeId': 'n7CNTRL', 'tags': ['tag:atlas'], 'addresses': ['100.70.0.7']})
    warnings = ' '.join(admin(db, 'atlas')['warnings'])
    assert 'bob@example.org reach the VM: TCP 22' in warnings and 'Other devices have tag:atlas too' in warnings and 'n7CNTRL' in warnings
    result = admin(db, 'atlas')
    assert result['status'] == 'done' and sent(box) == [KEYS]


@pytest.mark.parametrize('failure,said', [
    ('join', ['did not join', 'was revoked']), ('rights', ['other rights than asked for', 'was revoked']),
    ('unlisted', ['does not list the joined VM (node id n3CNTRL)', 'step 4']), ('silent', ['"atlas" belongs to a tailnet', 'step 4']),
    ('tags', ['tag:other', 'tailscale_set_device_tags', 'step 4'])])
def test_atlas_names_why_joining_failed_and_leaves_no_key(db, box, rows, failure, said):  # noqa: F811
    original = box.cloud.tailscale

    def change(method, path, headers, body):
        status, reply_headers, raw = original(method, path, headers, body)
        if path.startswith('/tailnet/-/devices') and len(rows) == 2:
            shown = json.loads(raw)['devices']
            if failure == 'unlisted':
                shown = shown[:1]
            if failure == 'tags':
                shown[1]['tags'] = ['tag:other']
            raw = json.dumps({'devices': shown}).encode()
        if method == 'POST' and path == KEYS and failure == 'rights':
            raw = raw.replace(b'"reusable": false', b'"reusable": true')
        return status, reply_headers, raw
    box.cloud.tailscale = change
    if failure == 'join':
        box.vm.join = 1
    if failure == 'silent':
        box.vm.self_id = None
    result = connect(db)
    assert result['status'] == 'failed' and all(part in result['text'] for part in said), result
    assert (box.cloud.writes[-1][0] == 'DELETE') == (failure in ('join', 'rights'))  # otherwise joining used the key up
    assert box.vm.state == ('NeedsLogin' if failure in ('join', 'rights') else 'Running')
    assert not any(k in box.everything_written() + dump(db) + json.dumps(result) for k in box.cloud.secrets())


def test_an_unknown_answer_to_a_step_is_said_and_the_next_run_looks_first(db, box, rows):  # noqa: F811
    original = box.cloud.tailscale

    def lost(method, path, headers, body):
        reply = original(method, path, headers, body)
        if (method, path) == ('POST', POLICY):
            raise approver.cloud.Offline()
        return reply
    box.cloud.tailscale = lost
    result = connect(db)
    assert result['status'] == 'unknown' and 'Stopped at step 2' in result['text'] and sent(box) == [POLICY]
    box.cloud.tailscale = original
    assert steps(connect(db)) == ['done', 'already done', 'done', 'done'] and sent(box) == [POLICY, KEYS]


def test_atlas_accepts_a_key_answer_without_the_fields_that_say_no(db, box, rows):  # noqa: F811
    original = box.cloud.tailscale

    def short(method, path, headers, body):
        reply = original(method, path, headers, body)
        if method == 'POST' and path == KEYS:
            key = json.loads(reply[2])
            del key['keyType']
            key['capabilities']['devices']['create'] = {'preauthorized': True, 'tags': ['tag:atlas']}
            return 200, {}, json.dumps(key).encode()
        return reply
    box.cloud.tailscale = short
    assert connect(db)['status'] == 'done'


def test_no_step_runs_without_the_audit_log(db, box, rows):  # noqa: F811
    admin(db, 'atlas')
    box.paths.log = box.paths.log.parent  # a directory cannot be opened for append
    result = admin(db, 'atlas')
    assert result['status'] == 'failed' and result['code'] == 'audit' and not box.cloud.writes


def test_atlas_follows_the_switch(db, box, rows):  # noqa: F811
    for harness_id in ('browser', 'zero'):
        with pytest.raises(admin_api.Refused, match='switched off'):
            act(db, 'atlas', harness_id=harness_id)
    cloud_access.set_enabled(db, 'p1', True)
    assert act(db, 'atlas')['status'] == ASK and act(db, 'atlas')['status'] == 'done'
