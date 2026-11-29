"""Real Chromium: Settings > Remote access (public key, copy buttons, a Test run through a fake ssh)."""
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



def test_remote_access_box_key_copy_and_a_test_run(tmp_path):
    (tmp_path / 'projects').mkdir()
    (tmp_path / 'bin').mkdir()
    fake = tmp_path / 'bin' / 'ssh'
    fake.write_text('#!/bin/sh\ncat >/dev/null\necho "connected as mint@vm-one"\n')
    fake.chmod(0o755)
    shared = tmp_path / 'machines.json'
    shared.write_text(json.dumps({'machines': [{'name': 'VM One', 'url': 'http://100.64.0.2:8787'}]}))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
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
            context = browser.new_context(viewport={'width': 1200, 'height': 1200}, permissions=['clipboard-read', 'clipboard-write'])
            page = context.new_page()
            page.set_default_timeout(15000)
            page.goto(url)
            page.locator('#username').fill('owner')
            page.locator('#password').fill(secrets.token_urlsafe(16))
            page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
            page.locator('#login-button').click()
            page.wait_for_function('()=>state.ready&&!!state.history&&!pollRunning')
            page.locator('.tabs [data-view=settings]').click()
            page.wait_for_function('()=>!document.getElementById("remote-panel").hidden&&document.querySelectorAll("#remote-machines .remote-machine").length===1')
            key = page.locator('#remote-public-key').inner_text()
            command = page.locator('#remote-authorize').inner_text()
            assert key.startswith('ssh-ed25519 ') and key in command and command.startswith('mkdir -p ~/.ssh && echo')
            assert 'PRIVATE' not in page.locator('#remote-panel').inner_text()
            assert page.locator('#remote-panel [data-copy="remote-authorize"]').count() == 1
            page.locator('#remote-panel [data-copy="remote-authorize"]').click()
            page.wait_for_function('()=>document.querySelector("#remote-panel [data-copy=remote-authorize]").textContent==="Copied"')
            assert page.evaluate('()=>navigator.clipboard.readText()') == command
            card = page.locator('.remote-machine')
            assert card.locator('[data-field=user]').input_value() == 'mint'
            assert card.locator('[data-field=host]').input_value() == '100.64.0.2'
            assert [b.get_attribute('data-op') for b in card.locator('.remote-actions button').all()] == ['test', 'status', 'update', 'restart', 'logs']
            assert card.locator('[data-op=task]').inner_text() == 'Send task to this machine'
            card.locator('[data-op=test]').click()
            page.wait_for_function('()=>document.querySelector(".remote-output pre")?.textContent.includes("connected as mint@vm-one")')
            assert 'test: ok' in card.locator('.remote-output summary').inner_text()
            browser.close()
    finally:
        process.terminate()
        process.wait(10)
