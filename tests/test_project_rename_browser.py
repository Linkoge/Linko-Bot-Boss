"""Phone and desktop coverage of Main's rename dialog, using disposable apps and fake GitHub."""
import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''
import sys
import urllib.request
from pathlib import Path
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from test_project_rename import GitHub
from test_connections_main import MAIN_IP, NODES, PEER, PEER_IP, Wire
from test_github_projects import existing_project
from ai_manager import machines, web
from ai_manager.config import Settings
main = Settings()
vm_root = main.data_dir.parent / 'vm'
(vm_root / 'projects').mkdir(parents=True)
vm = Settings(data_dir=vm_root / 'data', project_roots=(vm_root / 'projects',),
              allowed_hosts=(machines.host_of(PEER),), secure_cookie=False,
              github_token_file=vm_root / 'private' / 'github-token')
original = web.SelfUpdate
github = GitHub()
github.owner = 'eAuction'
github.name = 'eAuctioner'
apps = []
for role, ip, settings in (('main', MAIN_IP, main), ('vm', PEER_IP, vm)):
    def updater(*args, role=role):
        made = original(*args, root=main.data_dir.parent)
        made.main = lambda: role == 'main'
        return made
    web.SelfUpdate = updater
    app = web.create_app(settings, FakeServer(settings), github_fetch=github)
    app.state.machine_discovery.status = lambda ip=ip: {
        'Self': NODES[ip], 'Peer': {k: v for k, v in NODES.items() if k != ip}, 'MagicDNSSuffix': 'tail1.ts.net'}
    app.state.github_projects.pipeline.backups.tick = lambda: None
    app.state.github_projects.pipeline.sync.tick = lambda: None
    apps.append(app)
a, b = apps
a.state.github_projects.store.write(github.credential)
existing_project(a, main, 'Notes', 'notes', 'octo')
existing_project(b, vm, 'eAuctioner', 'eAuctioner', 'eAuction')
paused = existing_project(b, vm, 'Auction tools', 'auction-tools', 'eAuction')
b.state.db.set_setting('deploy_setup:' + paused['id'], {'service': 'auction.service'})

wire = Wire(b)
original_open = wire.open
def only_disposable_peers(request, timeout):
    if request.full_url.startswith(PEER + '/api/peer/projects'):
        return original_open(request, timeout)
    raise OSError('Unexpected address in the disposable fixture')
wire.open = only_disposable_peers
urllib.request.build_opener = lambda *args: wire
urllib.request.urlopen = only_disposable_peers
uvicorn.run(a, host='127.0.0.1', port=main.port, log_level='error')
'''


@contextlib.contextmanager
def serve(root):
    from test_connections_main import CODING, KITMINT, PEER
    (root / 'projects').mkdir()
    (root / 'bin').mkdir()
    fake = root / 'bin' / 'tailscale'
    fake.write_text('#!/bin/sh\necho \'{"Self": {}, "Peer": {}}\'\n')
    fake.chmod(0o755)
    shared = root / 'machines.json'
    shared.write_text(json.dumps({'machines': [{**KITMINT, 'name': 'Main', 'main': True},
                                                {**CODING, 'name': 'Coding'},
                                                {'name': 'Atlas', 'url': PEER.replace('codebox', 'atlas')}]}))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'), 'AI_MANAGER_SECURE_COOKIE': '0',
           'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '', 'PYTHONPATH': str(ROOT),
           'AI_MANAGER_MACHINE_ROLE': 'main', 'AI_MANAGER_MACHINES_FILE': str(shared),
           'AI_MANAGER_GITHUB_TOKEN_FILE': str(root / 'private/github-token'),
           'PATH': f"{root / 'bin'}:{os.environ['PATH']}"}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail('Disposable server exited')
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        yield url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def capture(page, name):
    if folder := os.getenv('LINKO_RENAME_EVIDENCE'):
        page.locator('#editor').screenshot(path=Path(folder) / name, animations='disabled')


@pytest.mark.parametrize('width,height', [(1200, 900), (390, 844)])
def test_main_rename_dialog_on_desktop_and_phone(tmp_path, width, height):
    with serve(tmp_path) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': width, 'height': height}, has_touch=width < 500)
        failures = []
        page.on('pageerror', lambda error: failures.append(str(error)))
        page.goto(url)
        page.locator('#username').fill('owner')
        page.locator('#password').fill(secrets.token_urlsafe(16))
        page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
        page.locator('#login-button').click()
        page.wait_for_function('()=>state.ready&&state.machinesMain===true&&state.githubStatus?.personal.configured')
        page.evaluate("""async()=>{
          pollUpdates=async()=>{}; clearTimeout(pollTimer);
          while(pollRunning)await new Promise(resolve=>setTimeout(resolve,20));
          await loadVersion(); await loadMachineVersions(true);
          await selectProject(null);
        }""")

        def open_dialog():
            page.get_by_role('button', name='Manage projects').click()
            page.locator('#project-menu [data-project="github-rename"]').click()
            expect(page.get_by_role('heading', name='Rename project')).to_be_visible()

        open_dialog()  # All Projects can open it.
        expect(page.get_by_role('button', name='Rename', exact=True)).to_be_disabled()
        page.get_by_role('button', name='Cancel').click()
        page.evaluate("()=>selectProject(state.portfolio.projects.find(p=>p.name==='Notes').id)")
        open_dialog()
        expect(page.locator('.rename-picker summary')).to_have_text('Main / Notes')
        expect(page.locator('.rename-origin')).to_have_text('octo/notes')
        page.locator('.rename-picker summary').click()
        expect(page.get_by_role('heading', name='Main', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Coding', exact=True)).to_be_visible()
        blocked = page.get_by_role('button', name='Auction tools Saved deploy setup or pending deploy uses the folder path')
        expect(blocked).to_be_disabled()
        expect(blocked).to_be_visible()
        if width < 500:
            capture(page, 'rename-phone-grouped-list.png')
        page.get_by_role('button', name='eAuctioner', exact=True).click()
        expect(page.locator('.rename-origin')).to_have_text('eAuction/eAuctioner')
        expect(page.locator('.rename-picker summary')).to_have_text('Coding / eAuctioner')
        if width < 500:
            capture(page, 'rename-phone.png')
        else:
            page.get_by_label('New repository name').fill('new-auction')
            capture(page, 'rename-desktop.png')
        box = page.locator('#editor').bounding_box()
        assert box['x'] >= 0 and box['x'] + box['width'] <= width
        page.get_by_label('New repository name').fill('new-auction')
        if width < 500:
            def report_lost_confirmation(route):
                response = route.fetch()
                result = response.json()
                assert result['result'] == 'done'
                route.fulfill(json={**result, 'result': 'pending', 'message': 'Hosting machine confirmation was lost.'})
            page.route('**/api/github/rename', report_lost_confirmation, times=1)
        page.get_by_role('button', name='Rename', exact=True).click()
        if width < 500:
            expect(page.get_by_text('Hosting machine confirmation was lost.')).to_be_visible()
            page.get_by_role('button', name='Retry', exact=True).click()
        expect(page.get_by_text('Renamed to new-auction on GitHub and the hosting machine.')).to_be_visible()
        expect(page.get_by_text('Update project in manager · done')).to_be_visible()
        page.locator('#editor-cancel').click()
        page.locator('#machine-back-button').click()
        expect(page.get_by_role('dialog', name='Projects', exact=True).get_by_role('button', name='new-auction')).to_be_visible()
        assert failures == []
        browser.close()
