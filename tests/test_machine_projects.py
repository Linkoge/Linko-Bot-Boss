"""Project names shared between listed Bot Boss machines: who may read them, what is sent, and how answers are checked."""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import client, sign_in  # noqa: F401  (the fixture)

from ai_manager import machine_projects as mp
from ai_manager import machines
from ai_manager.config import Settings
from ai_manager.web import create_app

LISTED, UNLISTED, OWN = '100.64.0.2', '100.64.0.9', '100.64.0.1'
LISTED6 = 'fd7a:115c:a1e0::2'
STATUS = {'Self': {'HostName': 'mainpc', 'DNSName': 'mainpc.tail1.ts.net.', 'TailscaleIPs': [OWN]},
          'MagicDNSSuffix': 'tail1.ts.net',
          'Peer': {'a': {'HostName': 'whatever', 'DNSName': 'coding.tail1.ts.net.', 'TailscaleIPs': [LISTED, LISTED6], 'Online': True},
                   # reports a listed machine's name as its own host name; Tailscale named it differently
                   'b': {'HostName': 'coding', 'DNSName': 'phone.tail1.ts.net.', 'TailscaleIPs': [UNLISTED], 'Online': True},
                   'c': {'HostName': 'coding', 'DNSName': 'coding.other.ts.net.', 'TailscaleIPs': ['100.64.0.10'], 'Online': True}}}
LIST = [{'name': 'Main', 'url': 'https://mainpc.tail1.ts.net:8787'}, {'name': 'Coding', 'url': 'https://coding.tail1.ts.net:31847'}]


@pytest.fixture(autouse=True)
def match_fixture_port(monkeypatch):
    # The synthetic Main URLs use this port to distinguish this app from other instances on the same host.
    monkeypatch.setenv('AI_MANAGER_PORT', '8787')


@pytest.fixture
def shared(tmp_path, monkeypatch):
    path = tmp_path / 'machines.json'
    monkeypatch.setenv('AI_MANAGER_MACHINES_FILE', str(path))
    path.write_text(json.dumps({'machines': LIST}))
    return path


def instance(tmp_path, status=STATUS, **over):
    (tmp_path / 'projects').mkdir(exist_ok=True)
    settings = Settings(**{'data_dir': tmp_path / 'data', 'project_roots': (tmp_path / 'projects',), 'secure_cookie': False,
                           'trusted_proxies': ('127.0.0.1', '::1'), **over})
    app = create_app(settings, FakeServer(settings))
    app.state.machine_discovery.status = lambda: status
    return app


def ask(app, peer='127.0.0.1', headers=None):
    return TestClient(app, base_url='http://localhost', client=(peer, 50000)).get(mp.PATH, headers=headers or {})


def via_serve(address):
    return {'x-forwarded-for': address}


# ---- who may ask -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_only_a_listed_machine_is_answered(tmp_path, shared):
    app = instance(tmp_path)
    for address in (LISTED, LISTED6, '::ffff:' + LISTED):
        assert ask(app, headers=via_serve(address)).status_code == 200, address  # through Tailscale Serve
        assert ask(app, peer=address).status_code == 200, address  # served on the tailnet address itself
    for address in (UNLISTED, '100.64.0.10', OWN, '203.0.113.7', '127.0.0.1', 'garbage', ''):
        assert ask(app, headers=via_serve(address)).status_code == 403, address
    assert ask(app, peer=UNLISTED).status_code == 403
    assert ask(app).status_code == 403  # a local caller without an address
    assert ask(app, headers=via_serve(UNLISTED)).json() == {'detail': 'Only for the Bot Boss machines on this list'}


def test_forged_and_cloudflare_headers_are_refused(tmp_path, shared):
    app = instance(tmp_path)
    assert ask(app, peer=UNLISTED, headers=via_serve(LISTED)).status_code == 403
    assert ask(app, headers=via_serve(f'{LISTED}, {UNLISTED}')).status_code == 403  # Serve appended the real one
    assert ask(app, headers={'tailscale-user-login': 'owner@example.com', 'tailscale-user-name': 'Owner'}).status_code == 403
    for header in ('cf-connecting-ip', 'cf-ray', 'CF-Visitor'):
        assert ask(app, headers={**via_serve(LISTED), header: LISTED}).status_code == 403, header
        assert ask(app, peer=LISTED, headers={header: LISTED}).status_code == 403, header


@pytest.mark.parametrize('status', [None, {}, {'Self': None}, {'Peer': {}}, {**STATUS, 'Peer': None}])
def test_without_a_usable_tailscale_status_nobody_is_answered(tmp_path, shared, status):
    assert ask(instance(tmp_path, status), headers=via_serve(LISTED)).status_code == 403


def test_the_list_decides_at_once_and_an_address_or_short_name_works_too(tmp_path, shared):
    app = instance(tmp_path)
    for url, code in (('http://100.64.0.2:8787', 200), ('http://coding:8787', 200), ('http://100.64.0.77:8787', 403),
                      ('http://whatever:8787', 403), ('https://example.com', 403)):
        shared.write_text(json.dumps({'machines': [{'name': 'X', 'url': url}]}))
        assert ask(app, headers=via_serve(LISTED)).status_code == code, url
    shared.write_text('broken')
    assert ask(app, headers=via_serve(LISTED)).status_code == 403


def test_another_instance_on_the_same_computer_is_a_listed_machine(tmp_path, shared):
    shared.write_text(json.dumps({'machines': [*LIST, {'name': 'Work', 'url': 'https://mainpc.tail1.ts.net:9001'}]}))
    assert ask(instance(tmp_path), headers=via_serve(OWN)).status_code == 200


def test_the_client_allow_list_stays_in_force(tmp_path, shared):
    app = instance(tmp_path, allowed_clients=(UNLISTED,))
    refused = ask(app, headers=via_serve(LISTED))
    assert refused.status_code == 403 and refused.json() == {'detail': 'Forbidden'}
    assert ask(app, headers=via_serve(UNLISTED)).status_code == 403  # allowed to connect, still not a listed machine


def test_many_requests_run_one_tailscale_status(tmp_path, shared):
    app, calls = instance(tmp_path), []
    app.state.machine_discovery.status = lambda: calls.append(1) or STATUS
    assert [ask(app, headers=via_serve(a)).status_code for a in (LISTED, UNLISTED, LISTED)] == [200, 403, 200]
    assert len(calls) == 1


# ---- what is sent ------------------------------------------------------------------------------------------------------
def fill(app, root, names):
    ids = {}
    for index, name in enumerate(names):
        (root / name).mkdir(exist_ok=True)
        ids[name] = app.state.registry.add(root / name)['id']
        with app.state.db.transaction() as conn:
            conn.execute('UPDATE projects SET created_at=? WHERE id=?', (1000 + index, ids[name]))
    return ids


def test_exact_fields_and_the_order_projects_were_added_in(tmp_path, shared):
    app = instance(tmp_path)
    ids = fill(app, tmp_path / 'projects', ['zebra', 'apple', 'hidden', 'gone', 'old', 'mango'])
    registry, db = app.state.registry, app.state.db
    registry.update(ids['apple'], registry.get(ids['apple'])['revision'], {'display_name': 'Fruit shop', 'description': 'private'})
    registry.set_visibility(ids['hidden'], False)
    with db.transaction() as conn:
        conn.execute("UPDATE projects SET status='removed' WHERE id=?", (ids['gone'],))
        conn.execute("UPDATE projects SET status='archived' WHERE id=?", (ids['old'],))
        conn.execute('UPDATE projects SET last_used_at=9e9,repository=? WHERE id=?', ('git@example.com:x/y', ids['mango']))
    expected = {'projects': [{'id': ids['zebra'], 'name': 'zebra', 'order': 0}, {'id': ids['apple'], 'name': 'Fruit shop', 'order': 1},
                             {'id': ids['mango'], 'name': 'mango', 'order': 2}]}
    assert ask(app, headers=via_serve(LISTED)).json() == expected
    assert mp.clean_answer(expected) == expected['projects']
    with db.transaction() as conn:  # the same moment: by id
        conn.execute('UPDATE projects SET created_at=5')
    assert [p['id'] for p in mp.own_projects(db)] == sorted(ids[n] for n in ('zebra', 'apple', 'mango'))


def test_a_restricted_instance_sends_its_one_project_and_has_no_menu_endpoint(tmp_path, shared):
    project = tmp_path / 'work' / 'folder'
    project.mkdir(parents=True)
    app = instance(tmp_path, data_dir=tmp_path / 'work' / 'data', project_roots=(tmp_path / 'work',), restricted=True, project_path=project)
    ident = app.state.registry.add(project)['id']
    with app.state.db.transaction() as conn:
        conn.execute("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('x','other','/other','a',1,1)")
    assert ask(app, headers=via_serve(LISTED)).json() == {'projects': [{'id': ident, 'name': 'folder', 'order': 0}]}
    assert ask(app, headers=via_serve(UNLISTED)).status_code == 403
    with TestClient(app, base_url='http://localhost') as browser:
        sign_in(browser, app, Settings(data_dir=tmp_path / 'work' / 'data'))
        assert browser.get('/api/machines/projects').status_code == 403


# ---- checking an answer ------------------------------------------------------------------------------------------------
def test_hostile_answers_are_reduced_to_plain_names():
    def row(**over):
        return {'id': 'a', 'name': 'A', 'order': 0, **over}
    bad = [row(id=1), row(id='../x'), row(id='a' * 65), row(id=''), row(name=None), row(name=['x']), row(name=' ‮\x00 '),
           row(order='1'), row(order=True), row(order=-1), row(order=1.5), 'text', None, ['a']]
    assert mp.clean_answer({'projects': bad}) == []
    good = mp.clean_answer({'projects': [row(id='b', order=2, name='<img src=x>\n‮B', path='/secret'), row(name='x' * 5000),
                                         row(name='twice'), row(id='s', order=3, name='bad \ud800 end')]})
    assert good == [{'id': 'a', 'name': 'x' * 80, 'order': 0}, {'id': 'b', 'name': '<img src=x> B', 'order': 2},
                    {'id': 's', 'name': 'bad ? end', 'order': 3}]
    json.dumps(good, ensure_ascii=False).encode()
    assert len(mp.clean_answer({'projects': [row(id=f'p{i}', order=i) for i in range(900)]})) == mp.MAX_PROJECTS
    for answer in (None, [], 'x', {}, {'projects': {}}, {'projects': None}):
        assert mp.clean_answer(answer) is None


@pytest.fixture
def peer():
    class Handler(BaseHTTPRequestHandler):
        reply, seen = (200, {}, b'{}'), []

        def do_GET(self):
            type(self).seen.append(self.path)
            status, headers, body = type(self).reply
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                for piece in ([body] if isinstance(body, bytes) else body):
                    self.wfile.write(piece)
                    self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.url = f'http://127.0.0.1:{server.server_port}'
    yield Handler
    server.shutdown()
    server.server_close()


def test_fetch_states(peer):
    peer.reply = (200, {}, json.dumps({'projects': [{'id': 'a', 'name': 'A', 'order': 0}]}).encode())
    assert mp.fetch(peer.url + '/') == ('online', [{'id': 'a', 'name': 'A', 'order': 0}])
    peer.reply = (302, {'Location': peer.url + '/elsewhere'}, b'')
    peer.seen.clear()
    assert mp.fetch(peer.url) == ('unavailable', None) and peer.seen == [mp.PATH]  # the redirect is not followed
    for status, state in ((404, 'update'), (403, 'unavailable'), (401, 'unavailable'), (500, 'unavailable'), (502, 'offline'), (503, 'offline'),
                          (504, 'offline')):
        peer.reply = (status, {}, b'{"detail":"x"}')
        assert mp.fetch(peer.url) == (state, None), status
    for body in (b'<html>', b'[]', b'\xff\xfe', b'[' * 100000, b' ' * (mp.MAX_BYTES + 1)):
        peer.reply = (200, {}, body)
        assert mp.fetch(peer.url) == ('unavailable', None), body[:10]

    def drip():
        for _ in range(40):
            time.sleep(0.1)
            yield b' '
    peer.reply = (200, {}, drip())
    began = time.monotonic()
    assert mp.fetch(peer.url, timeout=0.5) == ('unknown', None) and time.monotonic() - began < 2
    # No HTTP answer: refused, unresolvable, broken off and timed out.
    assert mp.fetch('http://127.0.0.1:1') == ('unknown', None)
    assert mp.fetch('http://nobody.invalid:1') == ('unknown', None)
    for silence in (0, 1):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            sock.listen()
            if not silence:
                threading.Thread(target=lambda: sock.accept()[0].close(), daemon=True).start()
            assert mp.fetch(f'http://127.0.0.1:{sock.getsockname()[1]}', timeout=0.5) == ('unknown', None), silence
    # Project messaging and usage collection keep their own states.
    assert mp.exchange('http://127.0.0.1:1', {}) == ('unavailable', None)
    assert mp.failure(ConnectionRefusedError()) == mp.failure(TimeoutError()) == 'offline'


# ---- the owner's list --------------------------------------------------------------------------------------------------
def settled(browser):
    for _ in range(200):
        rows = browser.get('/api/machines/projects?follow=1').json()['machines']
        if not any(r['checking'] for r in rows):
            return rows
        time.sleep(0.02)
    raise AssertionError('still checking')


def test_the_owner_list_keeps_order_and_last_known_names_and_never_waits(client, shared, monkeypatch):  # noqa: F811
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    browser, app, settings = client
    app.state.machine_discovery.status = lambda: STATUS
    assert browser.get('/api/machines/projects').status_code == 401
    sign_in(browser, app, settings)
    urls = {n: f'http://{n}.tail1.ts.net:8787' for n in ('slow', 'good', 'old', 'mainpc', 'shut')}
    shared.write_text(json.dumps({'machines': [{'name': n, 'url': u} for n, u in urls.items()]}))
    app.state.db.set_setting(machines.KEY, [{'id': 'a' * 12, 'name': 'Outside', 'url': 'https://example.com'}])
    release, asked = threading.Event(), []
    good = ('online', [{'id': 'p1', 'name': 'One', 'order': 0}])
    answers = {'good': good, 'old': ('update', None), 'shut': ('unavailable', None)}

    def fetch(url):
        name = machines.host_of(url).split('.')[0]
        asked.append(name)
        if name == 'slow':
            release.wait(10)
            return good
        return answers[name]
    app.state.peer_projects.fetch = fetch
    first = browser.get('/api/machines/projects').json()['machines']
    assert [m['name'] for m in first] == ['slow', 'good', 'old', 'mainpc', 'shut', 'Outside']
    for _ in range(200):  # everyone else is answered while the slow one is still being asked
        rows = {m['name']: m for m in browser.get('/api/machines/projects?follow=1').json()['machines']}
        if sum(m['checking'] for m in rows.values()) == 1:
            break
        time.sleep(0.02)
    assert rows['slow']['checking'] and rows['good']['projects'] == good[1] and rows['good']['state'] == 'online'
    assert rows['old']['state'] == 'update' and rows['shut']['state'] == rows['Outside']['state'] == 'unavailable'
    assert rows['mainpc'] | {'state': 'here', 'self': True, 'projects': []} == rows['mainpc']
    browser.get('/api/machines/projects')
    time.sleep(0.05)
    assert asked.count('slow') == 1 and 'mainpc' not in asked and 'example' not in asked  # one request at a time each
    app.state.peer_projects.clock = lambda: time.monotonic() + 10  # past its time: unknown, and no longer waited for
    late = browser.get('/api/machines/projects?follow=1').json()['machines'][0]
    assert (late['state'], late['checking']) == ('unknown', False)
    app.state.peer_projects.clock = time.monotonic
    release.set()
    assert settled(browser)[0]['projects'] == good[1]

    for state in ('unknown', 'offline'):
        answers['good'] = (state, None)
        browser.get('/api/machines/projects')
        row = settled(browser)[1]
        assert row['state'] == state and row['projects'] == good[1]
    # Kept across a restart, and only for machines still on the list.
    again = mp.PeerProjects(app.state.db, fetch)
    assert again.view([{'id': '1', 'name': 'good', 'url': urls['good']}])[0] == {
        'id': '1', 'name': 'good', 'url': urls['good'], 'checking': False, 'state': 'known', 'projects': good[1]}
    shared.write_text(json.dumps({'machines': [{'name': 'slow', 'url': urls['slow']}]}))
    good[1].append({'id': 'p2', 'name': 'Two', 'order': 1})
    browser.get('/api/machines/projects')
    settled(browser)
    assert set(app.state.db.setting(mp.KEY)) == {urls['slow']}


def test_main_is_recognised_as_a_listed_caller_after_sync(tmp_path, shared, monkeypatch):
    """A list without Main gets it from sync_main; the other machine then knows Main by the address in that entry."""
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    shared.write_text(json.dumps({'machines': LIST[1:]}))
    main = instance(tmp_path)
    assert machines.sync_main(main.state.db, {OWN, 'mainpc.tail1.ts.net'}, 8787, shared)
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    seen_from_coding = {**STATUS, 'Self': STATUS['Peer']['a'], 'Peer': {'m': STATUS['Self']}}
    other = tmp_path / 'other'
    other.mkdir()
    assert ask(instance(other, seen_from_coding), headers=via_serve(OWN)).status_code == 200


def test_the_page_never_builds_markup_from_names():
    script = (Path(__file__).resolve().parents[1] / 'ai_manager/static/machine-menu.js').read_text()
    assert 'innerHTML' not in script and 'insertAdjacentHTML' not in script
