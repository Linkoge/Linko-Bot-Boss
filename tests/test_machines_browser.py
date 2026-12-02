"""Real Chromium: the machine list in the project menu (shared + local, "this machine", add errors, Find machines)."""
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
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''
import sys
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from ai_manager import self_update
from ai_manager.config import Settings
from ai_manager.web import create_app
self_update.peers = lambda mine, machines, fetch=None: []  # no real network from the disposable server
s = Settings()
uvicorn.run(create_app(s, FakeServer(s)), host='127.0.0.1', port=s.port, log_level='error')
'''
STATUS = {'Self': {'HostName': 'mainpc', 'TailscaleIPs': ['100.64.0.1']}, 'Peer': {}}


def test_machine_list_shared_local_self_errors_and_find(tmp_path):
    (tmp_path / 'projects').mkdir()
    (tmp_path / 'bin').mkdir()
    fake = tmp_path / 'bin' / 'tailscale'
    fake.write_text(f"#!/bin/sh\necho '{json.dumps(STATUS)}'\n")
    fake.chmod(0o755)
    shared = tmp_path / 'machines.json'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    shared.write_text(json.dumps({'machines': [
        {'name': 'Main PC', 'url': f'http://100.64.0.1:{port}'}, {'name': 'VM One', 'url': 'http://100.64.0.2:8787'},
        {'name': 'Outside', 'url': 'http://example.com'}]}))
    env = {**os.environ, 'AI_MANAGER_DATA': str(tmp_path / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(tmp_path / 'projects'), 'AI_MANAGER_SECURE_COOKIE': '0',
           'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '', 'AI_MANAGER_MACHINE_ROLE': 'main', 'PYTHONPATH': str(ROOT),
           'AI_MANAGER_MACHINES_FILE': str(shared), 'PATH': f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(url + '/api/version', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={'width': 1200, 'height': 900})
            page.set_default_timeout(15000)
            page.goto(url)
            page.locator('#username').fill('owner')
            page.locator('#password').fill(secrets.token_urlsafe(16))
            page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
            page.locator('#login-button').click()
            page.wait_for_function('()=>state.ready&&!!state.history&&!pollRunning')
            page.evaluate("async()=>{pollUpdates=async()=>{};clearTimeout(pollTimer);while(pollRunning)await new Promise(r=>setTimeout(r,20));clearTimeout(pollTimer)}")
            # Preload what opening the menu would fetch late (each re-renders the open menu under the test).
            page.evaluate("async()=>{const r=await api('/api/machines');state.machines=r.machines;machinesLoaded=true;await loadVersion();await loadMachineVersions(true);}")
            page.locator('#project-menu-button').click()
            rows = '#project-menu .project-menu-machine'
            page.wait_for_function('()=>document.querySelectorAll("#project-menu .project-menu-machine").length===2')
            texts = page.evaluate('()=>[...document.querySelectorAll("#project-menu .project-menu-machine")].map(r=>r.firstElementChild.textContent)')
            assert texts == ['✓ Main PC', 'VM One']  # outside entry dropped, own tailscale IP marked
            assert page.locator(rows + '.current').count() == 1
            assert page.locator('#machine-here').count() == 0  # nothing about the machine on the main screen
            assert 'This machine' not in page.locator('#project-menu').inner_text()
            assert page.locator('[aria-label="Edit Main PC"]').count() == 1  # own name is editable

            # A rejected save keeps the form open and says why in one short line.
            page.locator('[data-project=add-machine]').click()
            form = page.locator('.project-menu-machine-form')
            form.locator('input').nth(0).fill('Bad')
            form.locator('input').nth(1).fill('javascript:alert(1)')
            form.locator('button[type=submit]').click()
            page.wait_for_function('()=>document.querySelector(".project-menu-machine-note")?.textContent.includes("valid http")')
            assert form.count() == 1
            # A tailnet address typed without a scheme works.
            form.locator('input').nth(1).fill('100.64.0.9:8787')
            form.locator('button[type=submit]').click()
            page.wait_for_function('()=>document.querySelectorAll("#project-menu .project-menu-machine").length===3')
            assert page.locator('.project-menu-machine-form').count() == 0
            assert page.evaluate('()=>state.machines.at(-1).url') == 'http://100.64.0.9:8787'
            assert json.loads(shared.read_text())['machines'][-1]['name'] == 'Bad'  # Main's hand edit is written to the shared file (no password or other field)

            # Removing a shared entry hides it here only.
            page.locator('[aria-label="Remove VM One"]').click()
            page.wait_for_function('()=>document.querySelectorAll("#project-menu .project-menu-machine").length===2')
            assert 'VM One' not in shared.read_text()  # removing on Main removes it from the shared list

            # Find machines: Main only; the fake tailscale has no peers.
            page.locator('[data-project=find-machines]').click()
            page.wait_for_function('()=>document.querySelector(".project-menu-machine-note")?.textContent.includes("peer(s) seen")&&document.querySelector(".project-menu-machine-details")')
            browser.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
