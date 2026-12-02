"""Real Chromium: the Memory page has three tabs (chat memory, lessons, rules); Delete archives an item."""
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
import sys, time
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from ai_manager.config import Settings
from ai_manager.chat_memory import ACTIVE, write_row
from ai_manager.web import create_app
s = Settings()
app = create_app(s, FakeServer(s))
pid = app.state.registry.add(s.project_path)["id"]
now = time.time()
with app.state.db.transaction() as c:
    write_row(c, pid, ACTIVE, {"items": [
        {"id": "m_1", "text": "Owner likes short answers", "tier": "long", "created_at": now, "last_used": now, "reuses": 0},
        {"id": "m_2", "text": "Waiting for the PC", "tier": "short", "created_at": now, "last_used": now, "reuses": 0}]})
uvicorn.run(app, host='127.0.0.1', port=s.port, log_level='error')
'''


@pytest.mark.parametrize('width', [1200, 390])
def test_memory_tabs_and_delete_archives(tmp_path, width):
    (tmp_path / 'work').mkdir()
    (tmp_path / 'work/AGENTS.md').write_text('## About this project\nA test app.\n\n## Known pitfalls\n\n### Trap (last helped 2026-11-01)\nWhen: x.\n')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(tmp_path / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_RESTRICTED': '1', 'AI_MANAGER_PROJECT': str(tmp_path / 'work'), 'AI_MANAGER_SECURE_COOKIE': '0',
           'PYTHONPATH': str(ROOT)}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        for _ in range(200):
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={'width': width, 'height': 800})
            page.set_default_timeout(10000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(url)
            page.locator('#username').fill('owner')
            page.locator('#password').fill(secrets.token_urlsafe(16))
            page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
            page.locator('#login-button').click()
            page.wait_for_function('()=>state.ready&&!!state.project')
            page.evaluate("showView('memory')")
            expect(page.locator('.mem-row')).to_have_count(2)
            assert page.evaluate('()=>document.documentElement.scrollWidth<=innerWidth')
            page.locator('.mem-row', has_text='Waiting for the PC').get_by_text('Delete').click()
            expect(page.locator('.mem-row')).to_have_count(1)
            page.locator('#memory-tabs [data-tab=lessons]').click()
            expect(page.locator('#memory-body')).to_contain_text('A test app.')
            expect(page.locator('#memory-body')).to_contain_text('last helped 2026-11-01')
            expect(page.locator('.mem-archived summary')).to_have_text('Archived (0)')
            page.locator('#memory-tabs [data-tab=rules]').click()
            expect(page.locator('.mem-rules')).to_contain_text('Rules')
            assert not errors
    finally:
        process.terminate()
