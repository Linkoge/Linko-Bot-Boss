"""Real Chromium: a restricted work instance opens straight into its one project and hides what the server rejects."""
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
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from ai_manager.config import Settings
from ai_manager.web import create_app
s = Settings()
uvicorn.run(create_app(s, FakeServer(s)), host='127.0.0.1', port=s.port, log_level='error')
'''


@pytest.mark.parametrize('width', [1200, 390])
def test_restricted_ui_selects_the_one_project_and_hides_rejected_controls(tmp_path, width):
    (tmp_path / 'work').mkdir()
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
            page.wait_for_function('()=>state.ready&&!!state.history&&!!state.project')
            assert page.evaluate('()=>state.restricted') is True
            assert page.locator('#projects button').all_inner_texts() == ['work']
            assert page.locator('#projects button.selected').count() == 1
            # Office mode (every instance but Main): one clean chat screen; chat, voice and attachments stay.
            assert page.evaluate("()=>document.body.classList.contains('office')") is True
            for hidden in ('.project-row', '.tabs', '#harness-button', '#harness-menu'):
                assert not page.locator(hidden).is_visible(), hidden
            page.locator('#usage-button').click()
            page.get_by_role('link', name='Usage dashboard').click()
            dashboard = page.frame_locator('#usage-page iframe')
            expect(dashboard.locator('#chart-total')).to_contain_text('no data yet')
            expect(dashboard.locator('#empty')).to_have_text('No recorded activity in this period.')
            expect(dashboard.locator('#chart-reading')).to_have_text('No activity in this period')
            for hidden in ('#machines-bars', '#instances-bars'):  # only its own usage
                expect(dashboard.locator(hidden)).to_be_hidden()
            assert dashboard.locator('html').evaluate('n=>n.scrollWidth<=innerWidth')
            dashboard.get_by_role('button', name='Close usage dashboard').click()
            expect(page.locator('#usage-page')).to_be_hidden()
            page.keyboard.press('Escape')
            for visible in ('#message-input', '#microphone', '#attach', '#humanizer-button', '#opus-button'):
                assert page.locator(visible).is_visible(), visible
            # No chat menu at all on an instance: the round H button replaces it.
            for hidden in ('#chat-menu-button', '#chat-menu', '#compact-chat', '#archive-chat', '#archive-keep-10', '#archive-keep-20', '#compact-keep-10', '#compact-keep-20',
                           '#clear-chat', '#show-ai-messages', '#copy-all', '#copy-five', '#restore-trash', '#empty-trash'):
                assert not page.locator(hidden).is_visible(), hidden
            # UI hiding only: no new server-side refusal of the chat-scoped endpoints.
            assert page.evaluate("async()=>(await fetch('/api/harnesses')).status") == 200
            assert page.evaluate("async()=>(await fetch('/api/environments')).status") == 403  # Main's picker only
            # Parallel send is Main's only: never rendered here, even with a task running; the server rejects the flag.
            page.evaluate("()=>{state.portfolio.tasks=[{id:'x',project_id:state.project,status:'running'}];updateComposer();}")
            page.locator('#message-input').fill('Parallel?')
            page.wait_for_function("()=>!document.getElementById('send').hidden")
            assert page.locator('#send-parallel').count() == 0
            assert page.evaluate('()=>parallelAvailable()') is False
            assert page.evaluate("""async()=>{try{await api('/api/chat',{method:'POST',body:JSON.stringify(
                {project_id:state.project,content:'Parallel?',parallel:true})});return 0;}catch(e){return e.status;}}""") == 403
            page.locator('#message-input').fill('')
            assert page.locator('#messages').is_visible()
            page.evaluate("()=>showView('settings')")  # the tabs row is hidden in office mode
            for hidden in ('#all-projects', '#machine-back-button', '#project-menu-button', '#deployment-panel',
                           '#model-settings-button', '#models-panel', '#model-dialog', '#model-environment', '#github-panel',
                           '#github-token', '#github-company-token'):
                assert not page.locator(hidden).is_visible(), hidden
            page.evaluate('()=>renderProjectMenu()')
            assert page.locator('[data-project="github-settings"], [data-project="github-create"], [data-project="github-rename"]').count() == 0
            assert page.locator('#project-menu [data-project=""]').count() == 0
            assert page.locator('#project-menu [data-project="ideas"]').count() == 0
            assert page.locator('#project-menu [data-project="delete"]').count() == 0  # even with a project selected
            page.evaluate("()=>showView('ideas')")
            assert not page.locator('#view-ideas').is_visible()
            assert page.locator('#project-menu').is_hidden()
            # Settings of an instance: Instructions, Language and Sign out (Humanizer samples live in the chat menu) (everything else follows Main).
            assert [t.strip() for t in page.locator('#view-settings > article:visible h2').all_inner_texts()] == ['Version', 'Language', 'Instructions', 'Session']
            for shown in ('#global-instructions', '#logout'):
                assert page.locator(shown).is_visible(), shown
            for hidden in ('#rename-project', '#project-settings', '#delete-project', '#chat-memory-panel', '#chat-memory-model',
                           '#revoke-sessions', '#password-panel', '#load-models'):
                assert not page.locator(hidden).is_visible(), hidden
            assert page.evaluate("async()=>(await fetch('/api/deployment')).status") == 403
            assert page.evaluate("async()=>('users' in await api('/api/model-settings'))") is False
            assert page.evaluate("async()=>(await fetch('/api/instance-model-settings?name=work')).status") == 403
            assert errors == []
            browser.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
