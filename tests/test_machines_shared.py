"""Shared machine list (ai_manager/machines.json), tailnet-only filtering, Main-only discovery, merge and "this machine"."""
import http.server
import json
import logging
import socket
import subprocess
import threading

import pytest
from test_web import client, sign_in  # noqa: F401  (the app fixture)

from ai_manager import fence, machines
from ai_manager import machine_discovery as md
from ai_manager.db import Database

VERSION = {'version': '2026.11.29.5', 'commit': 'abcdef1', 'commit_count': 5}
STATUS = {
    'Self': {'HostName': 'mainpc', 'DNSName': 'mainpc.tail1234.ts.net.', 'TailscaleIPs': ['100.64.0.1', 'fd7a::1']},
    'Peer': {
        'k1': {'HostName': 'vm-one', 'DNSName': 'vm-one.tail1234.ts.net.', 'Online': True, 'TailscaleIPs': ['100.64.0.2', 'fd7a::2']},
        'k2': {'HostName': 'vm-off', 'DNSName': 'vm-off.tail1234.ts.net.', 'Online': False, 'TailscaleIPs': ['100.64.0.3']},
        'k3': {'HostName': 'printer', 'DNSName': 'printer.tail1234.ts.net.', 'Online': True, 'TailscaleIPs': ['100.64.0.4']},
        'k4': {'HostName': 'public', 'Online': True, 'TailscaleIPs': ['8.8.8.8']},
    },
}


def write(path, items):
    path.write_text(json.dumps({'machines': items}))


@pytest.fixture
def shared(tmp_path, monkeypatch):
    path = tmp_path / 'machines.json'
    monkeypatch.setenv(machines.SHARED_ENV, str(path))
    return path


def test_the_committed_shared_file_is_valid_and_only_has_allowed_keys():
    data = json.loads(machines.SHARED_FILE.read_text())
    assert set(data) == {'machines'}
    assert all(set(m) <= {'name', 'url', 'hostname', 'main'} for m in data['machines'])
    assert len(machines.read_shared(machines.SHARED_FILE)) == len(data['machines'])  # every committed entry is tailnet
    assert machines.dedupe(data['machines']) == data['machines']  # no duplicate name or address


@pytest.mark.parametrize('url', ['http://100.64.0.2:8787', 'http://100.127.255.254:9000', 'http://vm.tail1234.ts.net:8787',
                                 'https://vm.tail1234.ts.net', 'http://vm-one:8787'])
def test_tailnet_urls_are_kept(shared, url):
    write(shared, [{'name': 'A', 'url': url}])
    assert [m['url'] for m in machines.read_shared()] == [url]


@pytest.mark.parametrize('url', ['http://100.63.255.255:8787', 'http://100.128.0.1', 'http://example.com', 'https://evil.ts.net.example.com',
                                 'http://192.168.1.5:8787', 'http://8.8.8.8', 'javascript:alert(1)', 'http://u:p@100.64.0.2', 42, None])
def test_outside_urls_are_dropped_with_a_log_line(shared, caplog, url):
    write(shared, [{'name': 'Bad', 'url': url}, {'name': 'Good', 'url': 'http://100.64.0.9:8787'}])
    with caplog.at_level(logging.WARNING, logger='ai_manager.machines'):
        assert [m['name'] for m in machines.read_shared()] == ['Good']
    assert 'dropped' in caplog.text


def test_bad_hostname_and_bad_file_are_ignored(shared, caplog):
    write(shared, [{'name': 'X', 'url': 'http://100.64.0.9', 'hostname': 'evil.example.com'}])
    assert machines.read_shared() == []
    shared.write_text('not json')
    assert machines.read_shared() == []
    shared.unlink()
    assert machines.read_shared() == []


def test_adding_a_valid_tailnet_url_works_with_or_without_scheme():
    for typed, saved in (('http://100.64.0.2:8787', 'http://100.64.0.2:8787'), ('100.64.0.2:8787', 'http://100.64.0.2:8787'),
                         ('http://box.tail1234.ts.net:8787/', 'http://box.tail1234.ts.net:8787'), ('box.tail1234.ts.net', 'http://box.tail1234.ts.net')):
        assert machines.clean_url(typed) == saved
    for bad in ('javascript:alert(1)', 'data:text/html,x', 'ftp://h', 'a b', ''):
        with pytest.raises(ValueError):
            machines.clean_url(bad)


def test_rejection_reasons_are_short_and_specific():
    with pytest.raises(ValueError, match='already used'):
        machines.clean([{'name': 'A', 'url': 'http://a.example'}, {'name': 'a', 'url': 'http://b.example'}])
    with pytest.raises(ValueError, match='already in the list'):
        machines.clean([{'name': 'A', 'url': 'http://a.example'}, {'name': 'B', 'url': 'http://a.example'}])


def test_merge_override_hide_and_ids(shared, tmp_path):
    write(shared, [{'name': 'VM One', 'url': 'http://100.64.0.2:8787', 'hostname': 'vm-one.tail1234.ts.net'},
                   {'name': 'VM Two', 'url': 'http://100.64.0.5:8787'}])
    db = Database(tmp_path / 'db.sqlite')
    db.set_setting(machines.KEY, [{'id': 'aaaaaaaaaaaa', 'name': 'Mine', 'url': 'http://localhost:9999'}])
    merged = machines.read(db)
    assert [(m['name'], m.get('shared', False)) for m in merged] == [('VM One', True), ('VM Two', True), ('Mine', False)]
    ids = [m['id'] for m in merged]
    assert len(set(ids)) == 3 and ids[0] == machines.shared_id('http://100.64.0.2:8787')
    # Saving what is shown changes nothing: shared entries stay shared, nothing is hidden.
    machines.save(db, merged)
    assert db.setting(machines.KEY) == [{'id': 'aaaaaaaaaaaa', 'name': 'Mine', 'url': 'http://localhost:9999'}]
    assert db.setting(machines.HIDDEN_KEY) == []
    # Rename a shared entry: a local override, found again by url; the shared file is untouched.
    renamed = [{**merged[0], 'name': 'Office VM'}, *merged[1:]]
    out = machines.save(db, renamed)
    assert [m['name'] for m in out] == ['Office VM', 'VM Two', 'Mine']
    assert json.loads(shared.read_text())['machines'][0]['name'] == 'VM One'
    # An override matched by hostname + port (the local entry uses the MagicDNS name).
    out = machines.save(db, [{'name': 'Via DNS', 'url': 'http://vm-one.tail1234.ts.net:8787'}, *merged[1:]])
    assert [m['name'] for m in out] == ['Via DNS', 'VM Two', 'Mine']
    # Hide (remove) a shared entry here only.
    out = machines.save(db, [m for m in merged if m['name'] != 'VM Two'])
    assert [m['name'] for m in out] == ['VM One', 'Mine']
    assert [h['url'] for h in db.setting(machines.HIDDEN_KEY)] == ['http://100.64.0.5:8787']
    # The same host on another port is another machine, not an override.
    out = machines.save(db, [*out, {'name': 'Second instance', 'url': 'http://100.64.0.2:8788'}])
    assert 'VM One' in [m['name'] for m in out] and 'Second instance' in [m['name'] for m in out]


def test_this_machine_is_marked_by_own_tailscale_identity_or_request_host():
    items = [{'name': 'Me', 'url': 'http://100.64.0.1:8787'}, {'name': 'Me by name', 'url': 'https://mainpc.tail1234.ts.net'},
             {'name': 'Other', 'url': 'http://100.64.0.2:8787'}, {'name': 'Hostnamed', 'url': 'http://100.64.0.7', 'hostname': 'mainpc'}]
    marked = machines.mark_self(items, md.self_hosts(STATUS))
    assert [m['name'] for m in marked if m.get('self')] == ['Me', 'Me by name', 'Hostnamed']
    asked = machines.mark_self(items, set(), '100.64.0.2:8787')
    assert [m['name'] for m in asked if m.get('self')] == ['Other']
    assert not any(m.get('self') for m in machines.mark_self(items, set(), ''))


def test_status_parsing_picks_online_tailnet_peers_only():
    peers = md.online_peers(STATUS)
    assert [(p['name'], p['ip'], p['hostname']) for p in peers] == [('vm-one', '100.64.0.2', 'vm-one.tail1234.ts.net'),
                                                                     ('printer', '100.64.0.4', 'printer.tail1234.ts.net')]
    assert md.self_hosts(STATUS) >= {'100.64.0.1', 'mainpc', 'mainpc.tail1234.ts.net'}
    assert md.online_peers({}) == [] and md.self_hosts(None) == set()


def discovery(path, *, main=True, status=STATUS, answers=None):
    probed = []

    def probe(url, timeout):
        probed.append((url, timeout))
        answer = (answers or {}).get(url)
        return (True, 'Bot Boss found') if md.bot_boss(answer) else (False, 'not Bot Boss (HTTP 200)')
    found = md.Discovery(lambda: main, 8787, status=lambda: status, probe=probe, path=path)
    found.probed = probed
    return found


def test_discovery_adds_responding_bot_boss_peers_to_the_shared_file(shared):
    write(shared, [{'name': 'Old', 'url': 'http://100.64.0.9:8787'}])
    found = discovery(shared, answers={'http://100.64.0.2:8787': VERSION, 'http://100.64.0.4:8787': {'hello': 'printer'}})
    result = found.find()
    assert [a['name'] for a in result['added']] == ['vm-one']
    urls = {url for url, _ in found.probed}
    assert {'http://100.64.0.2:8787', 'http://100.64.0.4:8787'} <= urls  # offline, outside and self are not probed
    assert not any('100.64.0.1' in u or '100.64.0.3' in u or '100.64.0.9' in u for u in urls)
    assert 'https://vm-one.tail1234.ts.net' in urls and 'http://vm-one.tail1234.ts.net:8787' not in urls  # name only after the IP failed
    assert all(timeout <= 3 for _, timeout in found.probed)
    assert json.loads(shared.read_text())['machines'] == [
        {'name': 'Old', 'url': 'http://100.64.0.9:8787'},
        {'name': 'vm-one', 'url': 'http://100.64.0.2:8787', 'hostname': 'vm-one.tail1234.ts.net'}]
    assert discovery(shared, answers={'http://100.64.0.2:8787': VERSION}).find()['added'] == []  # again: nothing new


def test_discovery_probes_extra_ports_and_names_them_apart(shared, monkeypatch):
    monkeypatch.setenv(md.PORTS_ENV, '8800')
    both = {'http://100.64.0.2:8787': VERSION, 'http://100.64.0.2:8800': VERSION}
    found = discovery(shared, answers=both)
    assert [a['name'] for a in found.find()['added']] == ['vm-one', 'vm-one:8800']
    assert [m['url'] for m in machines.read_shared(shared)] == list(both)


def test_a_vm_refuses_to_find_or_write(shared):
    found = discovery(shared, main=False, answers={'http://100.64.0.2:8787': VERSION})
    with pytest.raises(ValueError, match='Only Main'):
        found.find()
    assert found.probed == [] and not shared.exists()


def test_missing_tailscale_skips_cleanly(shared, monkeypatch):
    with pytest.raises(ValueError, match='Tailscale is not available'):
        discovery(shared, status=None).find()
    assert not shared.exists()
    monkeypatch.setattr(md, 'tailscale_bin', lambda: None)
    assert md.run_status() is None


def test_run_status_parses_the_cli_output(tmp_path, monkeypatch):
    fake = tmp_path / 'tailscale'
    fake.write_text('#!/bin/sh\necho \'{"Self":{"HostName":"x"}}\'\n')
    fake.chmod(0o755)
    monkeypatch.setattr(md, 'tailscale_bin', lambda: str(fake))
    assert md.run_status() == {'Self': {'HostName': 'x'}}


def test_write_shared_keeps_only_allowed_keys(shared):
    assert machines.write_shared([{'name': 'A', 'url': 'http://100.64.0.2', 'token': 'x', 'id': '1'}], shared)
    assert json.loads(shared.read_text()) == {'machines': [{'name': 'A', 'url': 'http://100.64.0.2'}]}
    assert not machines.write_shared([{'name': 'A', 'url': 'http://100.64.0.2'}], shared)


def test_api_merges_marks_self_and_discovery_is_main_only(client, shared, monkeypatch):
    browser, app, settings = client
    sign_in(browser, app, settings)
    write(shared, [{'name': 'Shared VM', 'url': 'http://100.64.0.2:8787'}, {'name': 'Outside', 'url': 'http://example.com'}])
    found = app.state.machine_discovery
    found.status = lambda: STATUS
    found.probe = lambda url, timeout: (url in ('http://100.64.0.2:8787', 'http://100.64.0.4:8787'), 'x')
    found.path = shared
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')  # last: Main's bridge starts polling with these fakes
    got = browser.get('/api/machines').json()['machines']
    assert [m['name'] for m in got] == ['Main', 'Shared VM'] and got[1]['shared']  # Main lists itself
    assert got[0]['url'] == f'http://100.64.0.1:{settings.port}'
    saved = browser.put('/api/machines', json={'machines': [{**got[0], 'name': 'Me'}, got[1]]}).json()['machines']
    assert [(m['name'], bool(m.get('self'))) for m in saved] == [('Me', True), ('Shared VM', False)]
    rejected = browser.put('/api/machines', json={'machines': [*saved, {'name': 'Bad', 'url': 'javascript:alert(1)'}]})
    assert rejected.status_code == 422 and 'valid http' in rejected.json()['detail']
    assert json.loads(shared.read_text())['machines'][-1]['name'] == 'Shared VM'
    found.main = lambda: False
    refused = browser.post('/api/machines/discover')
    assert refused.status_code == 409 and 'Only Main' in refused.json()['detail']
    assert [m['name'] for m in machines.read_shared(shared)] == ['Me', 'Shared VM']  # discovery on a VM wrote nothing
    found.main = lambda: True  # noqa
    result = browser.post('/api/machines/discover').json()
    assert [a['name'] for a in result['added']] == ['printer'] and result['summary'] and result['details']
    assert {m['name'] for m in result['machines']} == {'Shared VM', 'Me', 'printer'}
    assert json.loads(shared.read_text())['machines'][-1]['name'] == 'printer'


def test_shared_machine_updates_wait_for_the_deploy(client, shared, monkeypatch):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    write(shared, [{'name': 'Peer', 'url': 'http://100.64.0.2:8787'}])
    original = shared.read_text()
    discovery = app.state.machine_discovery
    discovery.status = lambda: STATUS
    discovery.probe = lambda url, timeout: (True, 'Bot Boss found')
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    pending = settings.data_dir / 'deploy' / 'request.json'
    pending.parent.mkdir(exist_ok=True)
    pending.write_text('{}')
    try:
        assert browser.get('/api/machines').status_code == 200
        assert browser.put('/api/machines', json={'machines': []}).status_code == 409
        assert browser.post('/api/machines/discover').status_code == 409
        assert shared.read_text() == original
    finally:
        pending.unlink()
    rows = browser.get('/api/machines').json()['machines']
    assert rows[0]['self'] and rows[0]['main']


def test_saving_machines_outlasts_the_brief_hold_of_a_queue_tick(client, shared, monkeypatch):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    write(shared, [])
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    held, release = threading.Event(), threading.Event()

    def tick():
        with fence.hold(settings.data_dir, exclusive=False):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=tick)
    holder.start()
    assert held.wait(10)
    timer = threading.Timer(0.5, release.set)
    timer.start()
    try:
        answer = browser.put('/api/machines', json={'machines': [{'name': 'Peer', 'url': 'http://100.64.0.2:8787'}]})
    finally:
        release.set()
        holder.join(10)
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize('role', ['', 'main'])
def test_another_main_cannot_reassign_the_shared_list(client, shared, monkeypatch, role):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    checkout = settings.project_roots[0] / 'one'
    app.state.registry.add(checkout)
    app.state.core.pipeline.self_update.root = checkout
    first = {'name': 'Home', 'url': 'https://home.tail1234.ts.net:8787', 'main': True}
    coding = {'name': 'Coding', 'url': f'http://100.64.0.1:{settings.port}'}
    write(shared, [first, coding])
    original = shared.read_bytes()
    discovery = app.state.machine_discovery
    discovery.status = lambda: STATUS
    discovery.probe = lambda url, timeout: (True, 'Bot Boss found')
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', role)

    response = browser.get('/api/machines')
    assert response.status_code == 200 and response.json()['main'] is True
    assert [(m['name'], m.get('main', False)) for m in response.json()['machines']] == [('Home', True), ('Coding', False)]
    assert browser.put('/api/machines', json={'machines': [coding]}).status_code == 403
    assert browser.post('/api/machines/discover').status_code == 403
    assert shared.read_bytes() == original


def test_per_peer_report_and_one_line_summary_when_nothing_is_found(shared):
    result = discovery(shared).find()
    assert result['added'] == [] and result['peers_seen'] == len(STATUS['Peer'])
    assert result['summary'].startswith(f"{result['peers_seen']} peer(s) seen, 2 online") and 'nothing new' in result['summary']
    lines = result['details']
    assert len(lines) == 2 and lines[0].startswith('vm-one (100.64.0.2): http://100.64.0.2:8787 → not Bot Boss (HTTP 200)')
    assert 'http://vm-one.tail1234.ts.net:8787' in lines[0] and 'https://vm-one.tail1234.ts.net' in lines[0]


def test_dns_name_and_https_are_tried_when_the_ip_fails(shared):
    found = discovery(shared, answers={'https://vm-one.tail1234.ts.net': VERSION})
    result = found.find()
    assert [a['url'] for a in result['added']] == ['https://vm-one.tail1234.ts.net']
    other = shared.with_name('other.json')
    named = discovery(other, answers={'http://vm-one.tail1234.ts.net:8787': VERSION}).find()
    assert [a['url'] for a in named['added']] == ['http://vm-one.tail1234.ts.net:8787']


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code = {'/401': 401, '/403': 403, '/login': 302, '/plain': 200, '/marker': 200, '/refused': 200}[self.server.mode]
        self.send_response(code)
        if code == 302:
            self.send_header('Location', '/login')
        body = b'<h1>Bot Boss</h1>' if self.server.mode == '/marker' else b'{}' if code != 302 else b''
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize('mode,found,text', [('/401', True, 'login required'), ('/403', True, 'login required'),
                                              ('/login', True, 'redirect to login'), ('/marker', True, 'marker'),
                                              ('/plain', False, 'not Bot Boss (HTTP 200)')])
def test_probe_treats_login_walls_and_markers_as_bot_boss(mode, found, text):
    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    server.mode = mode
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        got = md.probe_url(f'http://127.0.0.1:{server.server_port}', 2)
        assert got[0] is found and text in got[1]
    finally:
        server.shutdown()


def test_probe_reports_connection_refused():
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    assert md.probe_url(f'http://127.0.0.1:{port}', 2) == (False, 'connection refused')


def test_missing_tailscale_is_said_plainly(shared, monkeypatch):
    monkeypatch.setattr(md, 'tailscale_bin', lambda: None)
    assert 'not found for the service user' in md.status_detail()[1]
    with pytest.raises(ValueError, match='tailscale command was not found'):
        md.Discovery(lambda: True, 8787, path=shared).find()


def test_failing_tailscale_reports_its_error(tmp_path, monkeypatch):
    fake = tmp_path / 'tailscale'
    fake.write_text('#!/bin/sh\necho "access denied: not operator" >&2\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setattr(md, 'tailscale_bin', lambda: str(fake))
    status, why = md.status_detail()
    assert status is None and 'exit 1' in why and 'not operator' in why


def test_non_main_is_read_only_shows_shared_plus_local_rows_and_main_commits_the_file(client, shared, monkeypatch, tmp_path):
    browser, app, settings = client
    sign_in(browser, app, settings)
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    write(shared, [{'name': 'Shared VM', 'url': 'http://100.64.0.2:8787'}])
    app.state.db.set_setting(machines.KEY, [{'id': 'aaaaaaaaaaaa', 'name': 'Mine', 'url': 'http://localhost:9999'}])
    got = browser.get('/api/machines').json()
    assert got['main'] is False and [m['name'] for m in got['machines']] == ['Shared VM', 'Mine']
    refused = browser.put('/api/machines', json={'machines': []})
    assert refused.status_code == 403 and refused.json()['detail'] == 'Add machines on Main'
    assert app.state.db.setting(machines.KEY)  # kept, not deleted
    # Main: the edit is committed with the bot identity, only that file, and holds name/url/hostname only.
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    repo = tmp_path / 'repo'
    repo.mkdir()
    for args in (['init', '-q'], ['-c', 'user.name=t', '-c', 'user.email=t@x', 'commit', '-q', '--allow-empty', '-m', 'base']):
        subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
    path = repo / 'machines.json'
    (repo / 'other.txt').write_text('x')
    subprocess.run(['git', '-C', str(repo), 'add', 'other.txt'], check=True)
    out = machines.save_main(app.state.db, [{'name': 'VM', 'url': 'http://100.64.0.2:8787', 'password': 'p'}], path)
    assert [m['name'] for m in out] == ['VM'] and json.loads(path.read_text()) == {'machines': [{'name': 'VM', 'url': 'http://100.64.0.2:8787'}]}
    log = subprocess.run(['git', '-C', str(repo), 'log', '-1', '--name-only', '--format=%an|%s'], capture_output=True, text=True).stdout
    assert log.split() [0].startswith('Linko') and 'machines.json' in log and 'other.txt' not in log


def test_sync_main_moves_local_entries_adds_main_and_is_idempotent(shared, tmp_path):
    db = Database(tmp_path / 'db.sqlite')
    db.set_setting(machines.KEY, [{'id': 'aaaaaaaaaaaa', 'name': 'mint-10', 'url': 'http://100.64.0.5:8787'},
                                  {'id': 'bbbbbbbbbbbb', 'name': 'lan', 'url': 'http://example.com'}])
    identity = {'100.64.0.1', 'fd7a::1', 'mainpc.tail1234.ts.net', 'mainpc'}
    assert machines.sync_main(db, identity, 8787) is True
    assert json.loads(shared.read_text())['machines'] == [
        {'name': 'Main', 'url': 'http://100.64.0.1:8787', 'hostname': 'mainpc.tail1234.ts.net', 'main': True},
        {'name': 'mint-10', 'url': 'http://100.64.0.5:8787'}]
    assert [m['name'] for m in db.setting(machines.KEY)] == ['lan']  # non-tailnet stays local
    assert machines.sync_main(db, identity, 8787) is False
    assert len(machines.read_shared()) == 2


def test_sync_main_keeps_a_renamed_main(shared, tmp_path):
    db = Database(tmp_path / 'db.sqlite')
    write(shared, [{'name': 'Home PC', 'url': 'http://100.64.0.1:8787'}])
    machines.sync_main(db, {'100.64.0.1'}, 8787)
    assert [m['name'] for m in machines.read_shared()] == ['Home PC']
    assert machines.sync_main(db, {'100.64.0.1'}, 8787) is False


@pytest.mark.parametrize('url', ['https://mainpc.tail1234.ts.net:8787', 'http://mainpc:8787', 'https://mainpc.tail1234.ts.net'])
def test_sync_main_puts_its_own_entry_first_unchanged(shared, tmp_path, url):
    others = [{'name': 'coding', 'url': 'http://100.64.0.2:31847'}, {'name': 'adminx', 'url': 'http://100.64.0.3:8787'}]
    own = {'name': 'homebox', 'url': url, 'hostname': 'mainpc.tail1234.ts.net'}
    write(shared, [*others, own])
    db = Database(tmp_path / 'db.sqlite')
    identity = {'100.64.0.1', 'mainpc.tail1234.ts.net', 'mainpc'}
    assert machines.sync_main(db, identity, 8787) is True
    assert json.loads(shared.read_text())['machines'] == [{**own, 'main': True}, *others]
    assert machines.sync_main(db, identity, 8787) is False


def test_the_committed_list_has_main_first():
    names = [m['name'] for m in machines.read_shared(machines.SHARED_FILE)]
    assert names[:2] == ['kitmint', 'coding']
    assert [m['name'] for m in machines.read_shared(machines.SHARED_FILE) if m.get('main')] == ['kitmint']


def test_shared_sync_prefers_the_marked_entry_over_another_local_port(shared, tmp_path):
    main = {'name': 'Home', 'url': 'https://mainpc.tail1234.ts.net', 'main': True}
    second = {'name': 'Other instance', 'url': 'http://100.64.0.1:8787'}
    write(shared, [second, main])
    identity = {'100.64.0.1', 'mainpc.tail1234.ts.net'}
    assert machines.is_shared_writer(identity)
    assert machines.sync_main(Database(tmp_path / 'db.sqlite'), identity)
    assert machines.read_shared(shared) == [main, second]


def test_the_mark_of_main_survives_every_write_and_only_main_sets_it(shared, tmp_path):
    db = Database(tmp_path / 'db.sqlite')
    identity = {'100.64.0.1', 'mainpc.tail1234.ts.net', 'mainpc'}
    marked = lambda: [m['name'] for m in json.loads(shared.read_text())['machines'] if m.get('main')]
    box, vm = {'name': 'box', 'url': 'http://mainpc:8787'}, {'name': 'vm-one', 'url': 'http://100.64.0.2:8787'}
    # A wrong mark is moved to Main's own entry, by the sync and by discovery.
    write(shared, [{**vm, 'main': True}, box])
    assert machines.sync_main(db, identity, 8787) and marked() == ['box']
    write(shared, [box, {**vm, 'main': True}])
    discovery(shared).find()
    assert marked() == ['box']
    # Discovery, rename, reorder and a new address keep it; what the page sends never sets it.
    discovery(shared, answers={'http://100.64.0.4:8787': VERSION}).find()
    assert marked() == ['box'] and len(machines.read_shared()) == 3
    machines.save_main(db, [{**vm, 'name': 'Main', 'main': True}, {**box, 'name': 'home'}])
    assert marked() == ['home']  # also while tailscale does not say who this machine is
    machines.save_main(db, [{'name': 'home', 'url': 'http://100.64.0.1:8787'}, vm], identity=identity)
    assert marked() == ['home']
    assert not machines.sync_main(db, set(), 8787) and marked() == ['home']
    # A local override on another machine neither gains nor hides it.
    db.set_setting(machines.KEY, [{'id': 'aaaaaaaaaaaa', 'name': 'mine', 'url': 'http://100.64.0.1:8787'}])
    assert [m['name'] for m in machines.read(db) if m.get('main')] == ['mine']
    # Only a plain true counts as a mark.
    write(shared, [{**box, 'main': 'yes'}, {**vm, 'main': 1}])
    assert not any(m.get('main') for m in machines.read_shared())


def test_sync_main_commits_only_after_the_startup_grace(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t.invalid']
    subprocess.run([*git, 'init', '-q'], check=True)
    path = repo / 'machines.json'
    path.write_text('{"machines": []}\n')
    subprocess.run([*git, 'add', '.'], check=True)
    subprocess.run([*git, 'commit', '-qm', 'base'], check=True)
    monkeypatch.setattr(machines, 'STARTED', machines.time.monotonic())  # a long suite run is past the real grace
    db = Database(tmp_path / 'db.sqlite')
    count = lambda: int(subprocess.run([*git, 'rev-list', '--count', 'HEAD'], capture_output=True, text=True).stdout)
    assert machines.sync_main(db, {'100.64.0.1'}, 8787, path) is True
    assert count() == 1 and machines.uncommitted(path)  # written, not committed: HEAD must not move right after startup
    monkeypatch.setattr(machines, 'STARTED', machines.time.monotonic() - machines.COMMIT_GRACE - 1)
    assert machines.sync_main(db, {'100.64.0.1'}, 8787, path) is False
    assert count() == 2 and not machines.uncommitted(path)


def test_saving_never_keeps_two_entries_with_the_same_name_or_address(shared, tmp_path):
    machines.write_shared([{'name': 'Main', 'url': 'http://100.64.0.1:5001', 'hostname': 'm.tail1234.ts.net'},
                           {'name': 'main', 'url': 'http://100.64.0.1:5002'},
                           {'name': 'coding', 'url': 'https://m.tail1234.ts.net:5001'},
                           {'name': 'vm', 'url': 'http://100.64.0.2:8787'}])
    assert [m['name'] for m in machines.read_shared()] == ['Main', 'vm']
    # sync_main: this server's current address replaces a stale "Main"; a local row whose name is taken stays local.
    db = Database(tmp_path / 'db.sqlite')
    db.set_setting(machines.KEY, [{'id': 'aaaaaaaaaaaa', 'name': 'vm', 'url': 'http://100.64.0.3:8787'}])
    machines.sync_main(db, {'100.64.0.1'}, 6000)
    assert [m['url'] for m in machines.read_shared()] == ['http://100.64.0.1:6000', 'http://100.64.0.2:8787']
    assert [m['url'] for m in db.setting(machines.KEY)] == ['http://100.64.0.3:8787']


def test_a_vm_sync_writes_and_commits_nothing(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t.invalid']
    subprocess.run([*git, 'init', '-q'], check=True, timeout=60)
    path = repo / 'machines.json'
    path.write_text('{"machines": []}\n')
    subprocess.run([*git, 'add', '.'], check=True, timeout=60)
    subprocess.run([*git, 'commit', '-qm', 'base'], check=True, timeout=60)
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    monkeypatch.setattr(machines, 'STARTED', machines.time.monotonic() - machines.COMMIT_GRACE - 1)
    count = lambda: int(subprocess.run([*git, 'rev-list', '--count', 'HEAD'], capture_output=True, text=True, timeout=60).stdout)
    assert machines.sync_main(Database(tmp_path / 'db.sqlite'), {'100.64.0.1'}, 8787, path) is False
    assert path.read_text() == '{"machines": []}\n' and count() == 1
    path.write_text('{"machines": [ ]}\n')  # an already dirty file is not committed either
    assert machines.commit_shared(path) is False and count() == 1
