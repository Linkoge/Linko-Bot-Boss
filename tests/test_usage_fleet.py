"""Automatic usage collection from every listed machine and registered instance: enrolment, groups, names and failures."""
import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient
from test_machine_projects import LISTED, OWN, STATUS, UNLISTED, instance, peer, shared, via_serve  # noqa: F401
from test_usage_sync import NOW, PROVIDER_DOCS, add_turn, git, inputs, remote_at, totals
from test_web import sign_in

from ai_manager import machine_discovery, usage_fleet, usage_peer, usage_sync
from ai_manager.db import Database
from ai_manager.usage_base import encode, identity
from ai_manager.usage_protocol import decode, export

CODING, ATLAS = 'https://coding.tail1.ts.net:31847', 'https://atlas.tail1.ts.net:8787'
SIX = ('kax', 'lol', 'iaa', 'qee', 'kit', 'ili')


class World:
    """Main and other machines as data directories; requests between them stay in this process."""

    def __init__(self, root, monkeypatch, listed):
        self.root, self.listed = root, listed
        self.machines, self.broken, self.asked, self.ssh = {}, {}, [], {}
        self.now, self.config = NOW, usage_sync.Config()
        self.main = self.database('main')
        monkeypatch.setattr(machine_discovery, 'run_status', lambda: STATUS)
        monkeypatch.setattr(usage_peer, 'fetch', self.fetch)
        monkeypatch.setattr(usage_peer, 'snapshot',
                            lambda data, checkpoint, days: encode(export(data, checkpoint, days, now=self.now)))
        self.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'))

    def list_machines(self, *entries):
        self.listed.write_text(json.dumps({'machines': [
            {'name': name, 'url': url, **({'main': True} if index == 0 else {})} for index, (name, url) in enumerate(entries)]}))

    def path(self, name):
        return self.root / name

    def database(self, name, amount=0):
        db = Database(self.path(name) / 'manager.sqlite3')
        if amount:
            add_turn(db, f'{name}-turn', NOW, amount=amount)
        return db

    def register(self, machine, *names):
        folder = self.path(machine) / 'deploy'
        folder.mkdir(exist_ok=True)
        (folder / 'installed.json').write_text(json.dumps({'instances': [
            {'name': name, 'data': str(self.path(name))} for name in names]}))

    def fetch(self, url, query, limit, seconds):
        self.asked.append((url, query))
        broken = self.broken.get(url)
        if isinstance(broken, str):
            raise usage_peer.PeerError(broken)
        if broken is not None:
            return broken
        asked = {key: value[0] for key, value in parse_qs(query[1:], keep_blank_values=True).items()}
        checkpoint = int(asked['checkpoint']) if 'checkpoint' in asked else None
        raw = usage_peer.reply(self.path(self.machines[url]), asked.get('instance', ''), checkpoint, asked.get('days', ''))
        assert str(self.root).encode() not in raw
        return raw

    def pull(self, alias, checkpoint, days):
        if alias not in self.ssh:
            raise OSError('offline')
        return inputs(self.path(self.ssh[alias]), checkpoint, days, self.now)

    def cycle(self, **more):
        return usage_sync.cycle(self.path('main'), self.config, pull=self.pull, fetch=PROVIDER_DOCS.__getitem__, now=self.now,
                                listings=usage_fleet.listings, **more)

    def view(self, names=None):
        view = usage_sync.combined_view(self.path('main'), self.config, now=self.now, names=names)
        rows = view['installations']
        assert len({row['key'] for row in rows}) == len(rows)
        assert {row['slot'] for row in rows} >= {source['slot'] for source in view['sources']}
        return view, {row['name']: row for row in rows}


@pytest.fixture
def world(tmp_path, monkeypatch, shared):  # noqa: F811
    return World(tmp_path, monkeypatch, shared)


def coding(world, *instances, amount=20):
    """The machine "coding" with its own Bot Boss and registered instances."""
    world.database('coding', amount)
    for index, name in enumerate(instances):
        world.database(name, 100 * (index + 1))
    world.register('coding', *instances)
    world.machines[CODING] = 'coding'
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Coding', CODING))


def used(view, *slots):
    """Fresh input of some installations."""
    ids = {row['instance_id'] for row in view['installations'] if row['slot'] in slots}
    return sum(row[4] for row in view['rows'] if row[0] in ids)


def project(db, ident, name):
    db.run("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES(?,?,?,'a',1,1)", (ident, name, f'/secret/{ident}'))
    return str(identity('project', ident)[0])


def test_a_registered_instance_appears_by_itself_and_groups_add_up(world):
    add_turn(world.main, 'main-turn', NOW, amount=5)
    coding(world, *SIX[:2])
    world.cycle()
    view, rows = world.view()
    assert set(rows) == {'Main', 'Coding', 'kax', 'lol'} and not view['partial']
    first = {name: row['slot'] for name, row in rows.items()}
    world.register('coding', *SIX)
    for name in SIX[2:]:
        world.database(name, 1000)
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert {name: row['group'] for name, row in rows.items()} == {
        'Main': 'machines', 'Coding': 'machines', **dict.fromkeys(SIX, 'instances')}
    assert {name: rows[name]['slot'] for name in first} == first
    assert all(row['state'] == 'ok' and row['has_data'] and row['machine'] == 'Coding' for name, row in rows.items() if name != 'Main')
    assert len({row['machine_id'] for row in rows.values()}) == 2
    parts = [used(view, *(row['slot'] for row in rows.values() if row['group'] == group)) for group in ('machines', 'instances')]
    assert parts == [5 + 20, 100 + 200 + 4000] and sum(parts) == totals(view)[0]
    assert {source['slot'] for source in view['sources']} == {row['slot'] for row in rows.values()}
    assert view['names']['installations'][str(first['kax'])] == 'kax'  # the page of today shows it too


OWN_VM = 'https://kax-vm.tail1.ts.net:8787'


def old_records(world):
    """Save Main's directory as versions before the `instance` field did."""
    path = usage_fleet.path_of(world.path('main'))
    doc = json.loads(path.read_text())
    for item in (*doc['known'].values(), *doc['waiting']):
        del item['instance']
    path.write_text(json.dumps(doc))


def move_to_own_vm(world):
    """kax leaves Coding with its database and is from now on the own Bot Boss of a new machine."""
    Database(world.path('kax') / 'manager.sqlite3').backup(world.path('moved') / 'manager.sqlite3')
    add_turn(Database(world.path('moved') / 'manager.sqlite3'), 'after-move', NOW + 60, amount=3)
    world.machines[OWN_VM] = 'moved'
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Coding', CODING), ('kax VM', OWN_VM))
    world.now += 900


@pytest.mark.parametrize('old_copy', [True, False])
def test_an_instance_stays_one_as_the_own_bot_boss_of_its_vm(world, old_copy):
    coding(world, 'kax', 'lol')
    world.cycle()
    before = world.view()[1]
    old_records(world)  # an upgrade happens between the two collections
    assert world.view()[1]['kax'] == before['kax'] and before['kax']['group'] == 'instances'
    move_to_own_vm(world)
    if not old_copy:
        world.register('coding', 'lol')
    for _ in range(2):
        world.cycle()
        view, rows = world.view()
        assert set(rows) == {'Main', 'Coding', 'kax', 'lol'} and totals(view)[0] == 20 + 100 + 200 + 3
        kax = rows['kax']
        assert (kax['slot'], kax['group'], kax['kind'], kax['machine'], kax['state']) == (
            before['kax']['slot'], 'instances', 'machine', 'kax VM', 'ok')
        assert used(view, kax['slot']) == 103
        assert len({row['machine_id'] for row in rows.values()}) == 3  # the new VM has a number of its own
        world.now += 900
    world.broken = {OWN_VM: 'offline'}
    world.cycle()
    view, rows = world.view()
    assert rows['kax']['state'] == 'offline' and rows['kax']['group'] == 'instances' and len(rows) == 4
    assert totals(view)[0] == 323


def test_an_instance_registered_on_another_vm_stays_one(world):
    coding(world, 'kax')
    world.cycle()
    slot = world.view()[1]['kax']['slot']
    move_to_own_vm(world)
    world.register('coding')
    world.database('host', 1)
    world.register('host', 'moved')
    world.machines[OWN_VM] = 'host'
    world.cycle()
    view, rows = world.view()
    assert (rows['moved']['slot'], rows['moved']['group'], rows['kax VM']['group']) == (slot, 'instances', 'machines')
    assert totals(view)[0] == 20 + 103 + 1


def test_a_machine_can_be_marked_as_an_instance_from_scratch(world, monkeypatch):
    assert usage_fleet.INSTANCE_MACHINES == ()
    monkeypatch.setattr(usage_fleet, 'INSTANCE_MACHINES', ('FRESH',))
    world.database('fresh', 9)
    world.machines[OWN_VM] = 'fresh'
    world.broken = {OWN_VM: 'offline'}
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Fresh', OWN_VM))
    world.cycle()
    row = world.view()[1]['Fresh']
    assert (row['group'], row['state'], row['has_data']) == ('instances', 'offline', False)
    world.broken = {}
    world.cycle()
    assert world.view()[1]['Fresh']['group'] == 'instances'
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Renamed', OWN_VM))
    world.cycle()
    view, rows = world.view()
    assert rows['Fresh']['group'] == 'instances' and len(rows) == 2 and totals(view)[0] == 9


def test_a_new_machine_appears_by_itself_as_a_machine(world, monkeypatch):
    coding(world, 'ili')
    world.cycle()
    world.database('new', 7)
    world.machines[ATLAS] = 'new'
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Coding', CODING), ('New VM', ATLAS))
    # The committed list drops such an address, but one saved on this machine alone can have it.
    read = usage_fleet.machines.read
    monkeypatch.setattr(usage_fleet.machines, 'read',
                        lambda *args, **more: [*read(*args, **more), {'name': 'Outside', 'url': 'https://example.com'}])
    world.cycle()
    view, rows = world.view()
    assert (rows['New VM']['group'], rows['New VM']['state']) == ('machines', 'ok') and totals(view)[0] == 127
    assert rows['ili']['group'] == 'instances'
    # One whose address Main never asks is listed with the reason.
    assert rows['Outside']['state'] == 'unsupported' and rows['Outside']['reason'] and view['partial']


def test_instances_registered_on_main_are_collected(world):
    world.database('kaxa', 70)
    world.register('main', 'kaxa')
    world.cycle()
    view, rows = world.view()
    assert rows['kaxa']['group'] == 'instances' and rows['kaxa']['machine_id'] == rows['Main']['machine_id']
    assert totals(view)[0] == 70


def test_an_ssh_source_keeps_its_slot_and_is_counted_once(world):
    coding(world, 'kax')
    world.ssh = {'usage-vm-coding': 'coding', 'usage-vm-kaxa': 'kax'}
    world.config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, 'usage-vm-coding'),
                                      usage_sync.Source(3, 20, 'usage-vm-kaxa')))
    usage_sync.cycle(world.path('main'), world.config, pull=world.pull, fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    before, rows = world.view()
    assert rows['kaxa']['group'] == rows['coding']['group'] == 'machines'  # no machine list was read yet
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert totals(view) == totals(before) and [source['slot'] for source in view['sources']] == [1, 2, 3]
    assert (rows['Coding']['slot'], rows['Coding']['group'], rows['kax']['slot'], rows['kax']['group']) == (2, 'machines', 3, 'instances')
    assert rows['kax']['machine_id'] == 20
    # The owner's own display name stays in front. Without SSH the same slot is read through the machine.
    _, named = world.view({'machines': {'20': 'VM'}, 'installations': {'3': 'Kaxa'}})
    assert named['Kaxa']['slot'] == 3 and named['Kaxa']['machine'] == 'VM'
    world.ssh.clear()
    add_turn(Database(world.path('kax') / 'manager.sqlite3'), 'later', NOW + 60, amount=7)
    world.now += 900
    state = world.cycle()
    assert {slot: status['state'] for slot, status in state['statuses'].items()} == dict.fromkeys('123', 'ok')
    assert totals(world.view()[0])[0] == 20 + 100 + 7
    # Taken out of the configuration, it is still the same installation in the same slot.
    world.config = usage_sync.Config(world.config.sources[:1])
    world.cycle()
    view, rows = world.view()
    assert totals(view)[0] == 127 and rows['kax']['slot'] == 3 and rows['Coding']['slot'] == 2


def test_an_ssh_source_configured_later_joins_the_automatic_slot(world):
    coding(world, 'kax')
    world.cycle()
    slot = world.view()[1]['kax']['slot']
    world.ssh = {'usage-kax': 'kax'}
    world.config = usage_sync.Config((usage_sync.Source(1, 1), usage_sync.Source(2, 5, 'usage-kax')))
    for _ in range(2):
        world.now += 900
        state = world.cycle()
        view, rows = world.view()
        assert rows['kax']['slot'] == slot and totals(view)[0] == 120 and '2' not in state['statuses']
        assert rows['kax']['state'] == 'ok' and len(rows) == 3


def test_a_moved_installation_is_followed_and_a_diverged_copy_is_not(world):
    coding(world, 'kax')
    world.cycle()
    slot = world.view()[1]['kax']['slot']
    # Moved to Atlas with the old copy left behind and still registered.
    Database(world.path('kax') / 'manager.sqlite3').backup(world.path('moved') / 'manager.sqlite3')
    moved = Database(world.path('moved') / 'manager.sqlite3')
    add_turn(moved, 'after-move', NOW + 60, amount=3)
    world.database('atlas', 1)
    (world.path('atlas') / 'deploy').mkdir()
    (world.path('atlas') / 'deploy/installed.json').write_text(json.dumps(
        {'instances': [{'name': 'kaxnew', 'data': str(world.path('moved'))}]}))
    world.machines[ATLAS] = 'atlas'
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Coding', CODING), ('Atlas', ATLAS))
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert rows['kaxnew']['slot'] == slot and rows['kaxnew']['machine'] == 'Atlas' and rows['kaxnew']['state'] == 'ok'
    assert 'kax' not in rows and totals(view)[0] == 20 + 100 + 3 + 1
    # Both copies go on: neither is trusted, the accepted figures stay and nobody else is touched.
    add_turn(Database(world.path('kax') / 'manager.sqlite3'), 'fork', NOW + 70, amount=9000)
    add_turn(world.main, 'main-later', NOW + 70, amount=2)
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert [row['state'] for row in rows.values() if row['slot'] == slot] == ['ambiguous'] and totals(view)[0] == 126
    assert rows['Main']['state'] == rows['Coding']['state'] == 'ok' and view['partial']


def test_a_newcomer_cannot_block_an_established_installation(world):
    coding(world)
    world.cycle()
    world.database('copy')
    main, established, copy = (Database(world.path(name) / 'manager.sqlite3') for name in ('main', 'coding', 'copy'))
    copy.set_setting('usage_identity_v2', ['another', established.setting('usage_identity_v2')[1]])
    world.database('twin')
    Database(world.path('twin') / 'manager.sqlite3').set_setting('usage_identity_v2', main.setting('usage_identity_v2'))
    world.register('coding', 'copy', 'twin')
    world.now += 900
    world.cycle()
    _, rows = world.view()
    assert {name: row['state'] for name, row in rows.items()} == {
        'Main': 'ok', 'Coding': 'ok', 'copy': 'ambiguous', 'twin': 'ambiguous'}


@pytest.mark.parametrize('broken, state', [
    ('needs_update', 'needs_update'), ('offline', 'offline'), ('refused', 'refused'), ('invalid', 'invalid'),
    pytest.param(b'<html>', 'invalid', id='html'), pytest.param(b'{"version":1}', 'invalid', id='fields'), pytest.param(b'[' * 90000, 'invalid', id='nested'),
    pytest.param(b'{"version":1,"complete":true,"installations":[{"kind":"machine","name":"","state":"ok","instance_id":-1}]}',
                 'invalid', id='number')])
def test_a_machine_without_an_answer_keeps_its_figures_and_disturbs_nobody(world, broken, state):
    coding(world, 'kax')
    world.cycle()
    add_turn(world.main, 'main-turn', NOW, amount=5)
    world.list_machines(('Main', 'https://mainpc.tail1.ts.net:8787'), ('Coding', CODING), ('Atlas', ATLAS))
    world.broken = {CODING: broken, ATLAS: broken}
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert totals(view)[0] == 125 and view['partial']
    assert (rows['Coding']['state'], rows['kax']['state'], rows['Atlas']['state'], rows['Main']['state']) == (state,) * 3 + ('ok',)
    assert rows['kax']['last_ok'] == NOW and rows['kax']['has_data']
    assert rows['Atlas'] | {'slot': None, 'has_data': False, 'last_ok': None, 'group': 'machines'} == rows['Atlas']
    assert all(rows[name]['reason'] for name in ('Coding', 'kax', 'Atlas'))
    world.broken = {ATLAS: 'offline'}
    world.cycle()
    assert world.view()[1]['kax']['state'] == 'ok'


def test_a_broken_snapshot_affects_only_its_installation(world, monkeypatch):
    coding(world, 'kax', 'lol')
    good = usage_peer.snapshot

    def snapshot(data, checkpoint, days):
        doc = decode(good(data, checkpoint, days), 10**7)
        if Path(data).name == 'kax':
            doc['rows'][0][3] = 'text'
        if Path(data).name == 'coding':
            raise TimeoutError
        return encode(doc)

    monkeypatch.setattr(usage_peer, 'snapshot', snapshot)
    world.cycle()
    view, rows = world.view()
    assert {name: row['state'] for name, row in rows.items()} == {'Main': 'ok', 'Coding': 'offline', 'kax': 'invalid', 'lol': 'ok'}
    assert totals(view)[0] == 200 and view['partial'] and not rows['kax']['has_data']


def test_unreadable_and_unstarted_instances_are_listed_with_a_reason(world, monkeypatch):
    coding(world, 'kax', 'lol')
    world.register('coding', 'kax', 'lol', 'empty')
    real = usage_peer.os.access
    hidden = {'kax'}
    monkeypatch.setattr(usage_peer.os, 'access',
                        lambda path, mode: Path(path).parent.name not in hidden and real(path, mode))
    world.cycle()
    view, rows = world.view()
    assert (rows['kax']['state'], rows['empty']['state'], rows['lol']['state']) == ('unreadable', 'no_data', 'ok')
    assert 'read access' in rows['kax']['reason'] and rows['kax']['group'] == 'instances' and rows['kax']['slot'] is None
    assert view['partial'] and totals(view)[0] == 220
    hidden.clear()
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert rows['kax']['state'] == 'ok' and not view['partial'] and rows['empty']['state'] == 'no_data'
    hidden.add('kax')  # access is lost again: the figures stay
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert rows['kax']['state'] == 'unreadable' and 'read access' in rows['kax']['reason'] and totals(view)[0] == 320
    world.register('coding', 'lol')
    world.cycle()
    view, rows = world.view()
    assert rows['kax']['state'] == 'archived' and rows['kax']['group'] == 'instances' and totals(view)[0] == 320


def test_an_unreadable_instance_that_ssh_collects_is_shown_once(world, monkeypatch):
    world.database('kaxa', 70)
    world.register('main', 'kaxa')
    monkeypatch.setattr(usage_peer.os, 'access', lambda path, mode: Path(path).parent.name != 'kaxa')
    world.ssh = {'usage-kaxa': 'kaxa'}
    world.config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 10, 'usage-kaxa')))
    world.cycle()
    view, rows = world.view()
    assert len(rows) == 2 and rows['kaxa']['slot'] == 2 and rows['kaxa']['state'] == 'ok' and not view['partial']


def test_an_old_machine_that_ssh_collects_is_shown_once_with_the_machines(world):
    coding(world)
    world.broken = {CODING: 'needs_update'}
    world.ssh = {'usage-vm-coding': 'coding'}
    world.config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, 'usage-vm-coding')))
    world.cycle()
    view, rows = world.view()
    assert set(rows) == {'Main', 'Coding'} and not view['partial'] and totals(view)[0] == 20
    assert rows['Coding']['group'] == 'machines' and rows['Coding']['state'] == 'ok' and rows['Coding']['projects'] is None


def test_the_limit_is_reported_and_leaves_the_rest_alone(world, monkeypatch):
    monkeypatch.setattr(usage_fleet, 'MAX_SOURCES', 3)
    coding(world, 'kax', 'lol')
    world.cycle()
    view, rows = world.view()
    assert [rows[name]['state'] for name in ('Main', 'Coding', 'kax', 'lol')] == ['ok', 'ok', 'ok', 'limit']
    assert 'at most' in rows['lol']['reason'] and view['partial'] and totals(view)[0] == 120
    world.register('coding', 'lol', 'kax')  # the order of the list takes nobody's place away
    world.cycle()
    assert world.view()[1]['kax']['state'] == 'ok' and world.view()[1]['lol']['state'] == 'limit'
    # One that was collected before, and one that never was, stay visible also when their machine is offline.
    world.register('coding', 'lol')
    world.cycle()
    world.register('coding', 'lol', 'kax')
    world.cycle()
    view, rows = world.view()
    assert (rows['lol']['state'], rows['kax']['state']) == ('ok', 'limit') and len(rows) == 4
    assert totals(view)[0] == 320 and view['partial']
    world.broken = {CODING: 'offline'}
    world.cycle()
    assert set(world.view()[1]) == {'Main', 'Coding', 'kax', 'lol'}


def test_slots_are_never_reused_and_survive_a_lost_directory(world):
    coding(world, 'kax')
    world.cycle()
    slot = world.view()[1]['kax']['slot']
    world.register('coding')
    world.cycle()
    world.database('lol', 5)
    world.register('coding', 'lol')
    world.cycle()
    assert world.view()[1]['lol']['slot'] > slot
    slots = {name: row['slot'] for name, row in world.view()[1].items()}
    usage_fleet.path_of(world.path('main')).write_text('{')
    assert totals(world.view()[0])[0] == 125
    world.register('coding', 'kax', 'lol')
    world.cycle()
    view, rows = world.view()
    assert {name: row['slot'] for name, row in rows.items()} == slots and totals(view)[0] == 125


def test_an_unreadable_machine_list_archives_nothing(world):
    coding(world, 'kax')
    world.cycle()
    world.listed.write_text('{')
    world.now += 900
    world.cycle()
    view, rows = world.view()
    assert (rows['kax']['state'], rows['Coding']['state'], rows['Main']['state']) == ('offline', 'offline', 'ok')
    assert totals(view)[0] == 120


def test_project_names_follow_renames_and_never_leave_main(world, tmp_path):
    coding(world, 'kax')
    main, kax = world.main, Database(world.path('kax') / 'manager.sqlite3')
    ours, theirs = project(main, 'own', 'Zanzibar own'), project(kax, 'shop', 'Zanzibar shop')
    add_turn(main, 'a', NOW, project='own')
    add_turn(kax, 'b', NOW, project='shop')
    world.config = usage_sync.Config(repo='owner/usage', publish=True)
    remote = remote_at(tmp_path)
    world.cycle(remote=remote)
    _, rows = world.view()
    assert rows['Main']['projects'] == {ours: 'Zanzibar own'} and rows['kax']['projects'] == {theirs: 'Zanzibar shop'}
    main.run("UPDATE projects SET display_name='Zanzibar new' WHERE id='own'")
    kax.run("UPDATE projects SET display_name='Zanzibar‮ bazaar' WHERE id='shop'")
    world.now += 900
    world.cycle(remote=remote)
    _, rows = world.view()
    assert rows['Main']['projects'] == {ours: 'Zanzibar new'} and rows['kax']['projects'] == {theirs: 'Zanzibar bazaar'}
    # An offline machine keeps the last known names.
    world.broken = {CODING: 'offline'}
    world.now += 900
    world.cycle(remote=remote)
    assert world.view()[1]['kax']['projects'] == {theirs: 'Zanzibar bazaar'}
    world.broken = {}
    main.run("UPDATE projects SET status='removed'")
    kax.run("UPDATE projects SET status='removed'")
    world.cycle(remote=remote)
    _, rows = world.view()
    assert rows['Main']['projects'] == {ours: 'Deleted project'} and rows['kax']['projects'] == {theirs: 'Deleted project'}
    data = world.path('main')
    assert usage_fleet.path_of(data).stat().st_mode & 0o77 == 0
    published = git(remote.url, 'log', '-p', '--all')
    for raw in (published, usage_sync.state_path(data).read_bytes(), encode(inputs(world.path('kax'))), encode(inputs(data))):
        assert b'Zanzibar' not in raw and b'kax' not in raw and b'oding' not in raw


def test_the_local_view_has_its_own_project_names(world):
    key = project(world.main, 'own', 'Shop')
    add_turn(world.main, 'a', NOW, project='own')
    row, = usage_sync.local_view(world.path('main'), usage_sync.Config(), now=NOW)['installations']
    assert row['projects'] == {key: 'Shop'} and row['group'] is None and row['has_data']


# ---- the machine's endpoint --------------------------------------------------------------------------------------------
def machine_app(tmp_path, shared, monkeypatch, **over):  # noqa: F811
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', over.pop('role', 'vm'))
    shared.write_text(json.dumps({'machines': [
        {'name': 'Boss', 'url': f'http://{LISTED}:8787', 'main': True}, {'name': 'Coding', 'url': f'http://{OWN}:8787'},
        {'name': 'Main', 'url': 'http://100.64.0.10:8787'}]}))
    return instance(tmp_path, **over)


def get(app, query='', client='127.0.0.1', headers=None):
    return TestClient(app, base_url='http://localhost', client=(client, 1)).get(usage_peer.PATH + query, headers=headers or {})


def test_only_main_may_read_a_machine(tmp_path, shared, monkeypatch):  # noqa: F811
    app = machine_app(tmp_path, shared, monkeypatch)
    assert get(app, headers=via_serve(LISTED)).status_code == 200
    for address in ('100.64.0.10', UNLISTED, OWN, '203.0.113.7', '127.0.0.1', ''):  # "Main" is only another machine's name
        assert get(app, headers=via_serve(address)).status_code == 403, address
    assert get(app).status_code == 403 and get(app, client=UNLISTED, headers=via_serve(LISTED)).status_code == 403
    for header in ('cf-connecting-ip', 'cf-ray'):
        assert get(app, headers={**via_serve(LISTED), header: LISTED}).status_code == 403
    assert get(app, headers={'tailscale-user-login': 'owner@example.com'}).status_code == 403
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    assert get(app, headers=via_serve(LISTED)).status_code == 403  # Main itself hands out nothing
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    browser = TestClient(app, base_url='http://localhost')
    from ai_manager.config import Settings
    app.state.auth.bootstrap()
    sign_in(browser, app, Settings(data_dir=tmp_path / 'data'))
    assert browser.get(usage_peer.PATH).status_code == 403


def test_the_reply_has_only_numbers_and_display_names(tmp_path, shared, monkeypatch):  # noqa: F811
    app = machine_app(tmp_path, shared, monkeypatch)
    key = project(app.state.db, 'p', 'Shop')
    add_turn(app.state.db, 'secret-thread', NOW, project='p')
    kax = Database(tmp_path / 'private-folder' / 'manager.sqlite3')
    add_turn(kax, 'secret-kax', NOW, amount=33)
    (tmp_path / 'data' / 'deploy').mkdir()
    (tmp_path / 'data' / 'deploy' / 'installed.json').write_text(json.dumps({'instances': [
        {'name': 'kax', 'data': str(tmp_path / 'private-folder')}, {'name': 'gone', 'data': str(tmp_path / 'nowhere')}]}))
    listed = get(app, headers=via_serve(LISTED))
    doc = listed.json()
    known = {'kind', 'name', 'state', 'instance_id', 'event_watermark', 'event_tail', 'projects'}
    assert doc.keys() == {'version', 'complete', 'installations'}
    own, instance_, gone = doc['installations']
    assert own.keys() == instance_.keys() == known and own['projects'] == [[int(key), 'Shop']]
    assert gone == {'kind': 'instance', 'name': 'gone', 'state': 'no_data', 'reason': 'not_started'}
    snapshot = get(app, '?instance=kax&checkpoint=0&days=20261228', headers=via_serve(LISTED))
    assert snapshot.status_code == 200 and sum(row[3] for row in snapshot.json()['rows']) == 33
    assert snapshot.json().keys() == inputs(tmp_path / 'private-folder').keys()
    for text in (listed.text, snapshot.text):
        assert not any(word in text for word in ('secret', 'private', str(tmp_path), 'gpt-next'))
    for query in ('?instance=other&checkpoint=0', '?instance=kax&checkpoint=-1', '?checkpoint=0&days=x', '?checkpoint=0&days=20261399',
                  '?checkpoint=0&days=' + ','.join(['20261228'] * 41)):
        assert get(app, query, headers=via_serve(LISTED)).status_code == 400, query


def test_real_permissions_and_a_damaged_database_are_told_apart(tmp_path):
    data = tmp_path / 'one'
    Database(data / 'manager.sqlite3')
    assert usage_peer.look(data)['state'] == 'ok'
    (data / 'manager.sqlite3').chmod(0)
    if not usage_peer.os.access(data / 'manager.sqlite3', usage_peer.os.R_OK):  # not when run as root
        assert usage_peer.look(data) == {'state': 'unreadable', 'reason': 'permission'}
    (data / 'manager.sqlite3').chmod(0o600)
    other = tmp_path / 'two'
    other.mkdir()
    (other / 'manager.sqlite3').write_bytes(b'damaged' * 1000)
    assert usage_peer.look(other) == {'state': 'unreadable', 'reason': 'damaged'}


def test_every_http_answer_has_a_state(peer, monkeypatch):  # noqa: F811
    monkeypatch.setattr(usage_peer.machines, 'tailnet_host', lambda host: True)
    peer.reply = (200, {}, b'{"a":1}')
    peer.seen.clear()
    assert usage_peer.fetch(peer.url + '/', '?checkpoint=0', 100, 2) == b'{"a":1}' and peer.seen == [usage_peer.PATH + '?checkpoint=0']
    for reply, state in (((404, {}, b''), 'needs_update'), ((403, {}, b''), 'refused'), ((502, {}, b''), 'offline'),
                         ((503, {}, b''), 'offline'), ((500, {}, b''), 'invalid'), ((200, {}, b' ' * 101), 'invalid'),
                         ((302, {'Location': peer.url}, b''), 'invalid')):
        peer.reply = reply
        with pytest.raises(usage_peer.PeerError) as failed:
            usage_peer.fetch(peer.url, '', 100, 2)
        assert failed.value.state == state
    with pytest.raises(usage_peer.PeerError) as failed:
        usage_peer.fetch('http://127.0.0.1:1', '', 100, 1)
    assert failed.value.state == 'offline'


def test_only_tailnet_addresses_are_asked():
    with pytest.raises(usage_peer.PeerError) as failed:
        usage_peer.fetch('https://example.com', '', 100, 1)
    assert failed.value.state == 'invalid'
