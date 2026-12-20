"""Real Chromium: under an Opus-only manager harness (Admin, Browser) the Manager picker offers only Opus."""
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from playwright.sync_api import sync_playwright

from test_model_picker_browser import PROGRAM, ROOT, choose, open_panel, saved


@pytest.fixture(scope='module')
def url_and_root(tmp_path_factory):
    root = tmp_path_factory.mktemp('model-picker-opus')
    (root / 'projects').mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'),
           'AI_MANAGER_SECURE_COOKIE': '0', 'PYTHONPATH': str(ROOT), 'AI_MANAGER_MACHINE_ROLE': 'main',
           'AI_MANAGER_MACHINES_FILE': str(root / 'machines.json')}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM.replace('PORT', str(port))], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        yield url, root
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def test_manager_picker_offers_only_opus_with_any_effort(url_and_root):
    url, root = url_and_root
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 393, 'height': 851})
        page.set_default_timeout(10000)
        page.goto(url)
        page.locator('#username').fill('owner')
        page.locator('#password').fill('disposable-browser-password')
        page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
        page.locator('#login-button').click()
        page.wait_for_function('()=>state.ready&&!!state.history')
        before = saved(page)['manager']
        page.evaluate("()=>api('/api/harnesses',{method:'PUT',body:JSON.stringify({manager:'browser'})})")
        open_panel(page)
        manager = page.locator('#manager-choices')
        assert manager.locator('.model-family').all_inner_texts() == ['Opus']
        assert 'The Browser harness runs only on Opus.' in manager.inner_text()
        assert manager.locator('.provider-card').count() == 1
        assert page.get_by_role('button', name='Favor savings').is_visible()
        assert page.get_by_role('button', name='Use Claude').is_enabled()
        assert saved(page)['manager'] == before  # showing the lock changes nothing
        choose(page, 'manager-claude-high')
        assert saved(page)['manager'] == {'model': 'claude-opus-5-5', 'effort': 'high'}
        assert manager.locator('button[aria-pressed=true]').all_inner_texts() == ['Opus', 'High']
        if shot := os.environ.get('LINKO_OPUS_SHOT'):
            page.locator('#model-dialog').screenshot(path=shot)
        browser.close()
