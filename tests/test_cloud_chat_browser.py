"""Real Chromium: a Tailscale change asked for, answered and reported in the chat, and the project's switch.

The app and the root service (tests/test_cloud_access.py) run in this process with disposable data and fake APIs.
"""
import asyncio
import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fake_codex import FakeServer
from playwright.sync_api import expect, sync_playwright
from test_cloud_access import box, cloud_install, nothing_installed  # noqa: F401 -- fixtures
from test_cloud_atlas import rows  # noqa: F401 -- fixture

from ai_manager import cloud_access
from ai_manager.config import Settings
from ai_manager.web import create_app

ASK = 'Connect Atlas to Tailscale.'


class Manager(FakeServer):
    """A scripted manager with the real tool: it calls it for the request and after a yes, and says what came back."""

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.threads = getattr(self, 'threads', 0) + (not thread_id)
        return thread_id or f'thread-{self.threads}'

    async def request(self, method, params, timeout=30):
        if method != 'turn/start':
            return await super().request(method, params, timeout)
        thread, message = params['threadId'], json.loads(params['input'][0]['text'])['message']

        async def answer():
            try:
                if message.startswith('No'):
                    text = 'All right. Nothing was changed.'
                else:
                    result = await self.tool_handlers[thread]({'tool': 'manager_action', 'arguments': {'action': 'cloud', 'cloud': {'op': 'atlas'}}})
                    text = {'ask_the_owner': f"{result.get('summary')}\n\nShall I do it?", 'done': 'Done.\n\n' + '\n'.join(
                        f"- {s['step'][0].upper() + s['step'][1:]}: {s['status']}" for s in result.get('steps', []))}.get(result['status'], result.get('text'))
            except Exception as error:
                text = str(error)
            self.queues[thread].put_nowait({'method': 'item/agentMessage/delta', 'params': {'delta': text}})
            self.queues[thread].put_nowait({'method': 'turn/completed', 'params': {'turn': {'id': 'test', 'status': 'completed'}}})
        asyncio.create_task(answer())
        return {'turn': {'id': 'test'}}


class Owner:
    """The signed-in owner's page and the service behind it."""

    def __init__(self, page, service_box, app, url):
        self.page, self.box, self.db, self.url = page, service_box, app.state.db, url

    def say(self, text, answer):
        """Types and sends a message, and waits for the reply that contains `answer`."""
        self.page.locator('#message-input').fill(text)
        self.page.locator('#send').click()
        expect(self.page.locator('.message.user').last).to_contain_text(text)
        expect(self.page.locator('.message.assistant').last).to_contain_text(answer, timeout=15000)

    def settings(self):
        self.page.evaluate("()=>showView('settings')")
        expect(self.page.locator('#cloud-panel')).to_be_visible()

    def fits(self):
        """Nothing is cut off or pushes the page sideways."""
        return self.page.evaluate('()=>document.documentElement.scrollWidth<=innerWidth')


@pytest.fixture
def owner(tmp_path, box):  # noqa: F811
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://localhost:{port}'
    # `install` accepts only https; a test page is http on localhost.
    box.paths.config.write_text(json.dumps({**json.loads(box.paths.config.read_text()), 'origin': url}))
    box.server.close()
    box.time = int(time.time())
    box.start()
    box.listen()
    (tmp_path / 'projects/sysadmin').mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / 'webdata', project_roots=(tmp_path / 'projects',), secure_cookie=False)
    app = create_app(settings, Manager(settings))
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_context(viewport={'width': 1280, 'height': 900}).new_page()
            page.set_default_timeout(10000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(url)
            page.locator('#username').fill('owner')
            page.locator('#password').fill('disposable-browser-password')
            page.locator('#setup-token').fill((settings.data_dir / 'setup-token').read_text())
            page.locator('#login-button').click()
            page.wait_for_function('()=>state.ready&&!!state.history')
            page.evaluate("async path=>{const p=await api('/api/projects',{method:'POST',body:JSON.stringify({path})});await refresh();await selectProject(p.id);}",
                          str(tmp_path / 'projects/sysadmin'))
            page.wait_for_function('()=>!!state.project&&!!state.history')
            yield Owner(page, box, app, url)
            assert errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(15)


def test_the_settings_block_has_the_switch_and_nothing_else(owner):
    page = owner.page
    owner.settings()
    switch = page.locator('#cloud-switch')
    expect(page.locator('#cloud-problem')).to_be_hidden()
    assert page.locator('#cloud-panel :is(button,input,a)').count() == 1
    project = page.evaluate('()=>state.project')
    expect(switch).not_to_be_checked()
    switch.check()
    page.wait_for_function('()=>!cloudPanel.busy&&cloudPanel.state.enabled')
    assert cloud_access.enabled(owner.db, project)
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.evaluate('id=>selectProject(id)', project)
    owner.settings()
    expect(switch).to_be_checked()

    for width in (320, 393, 1280):
        page.set_viewport_size({'width': width, 'height': 851})
        assert owner.fits(), width
    switch.uncheck()
    page.wait_for_function('()=>!cloudPanel.busy&&!cloudPanel.state.enabled')
    assert not cloud_access.enabled(owner.db, project)


@pytest.mark.parametrize('width,height', [(1280, 900), (320, 860)])
def test_the_question_the_reply_and_the_result_are_plain_messages(owner, rows, width, height):  # noqa: F811
    page, cloud = owner.page, owner.box.cloud
    rows[0]['name'] = 'localhost'  # Main, by the address of this page
    page.set_viewport_size({'width': width, 'height': height})
    cloud_access.set_enabled(owner.db, page.evaluate('()=>state.project'), True)
    page.evaluate('()=>refresh()')
    owner.say(ASK, 'Shall I do it?')
    assert cloud.writes == []
    # only messages: no button to press, and no room taken between them and the composer
    assert page.locator('#messages .message button:text-matches("approve|do it|undo", "i")').count() == 0
    assert page.locator('#host-notices > *').count() == 0
    gap = page.evaluate("""()=>{const at=s=>document.querySelector(s).getBoundingClientRect();
        return [at('#host-notices').height,at('.composer-area').top-at('#messages').bottom]}""")
    assert gap[0] == 0 and abs(gap[1]) <= 12, gap
    owner.say('Yes, do it.', 'Check the finished connection: done')
    assert len(cloud.writes) == 2 and len(cloud.auth_keys) == 1 and owner.fits()
    if folder := os.getenv('VISUAL_EVIDENCE'):
        page.wait_for_timeout(300)
        page.screenshot(path=Path(folder) / f'chat-{width}.png')


def test_a_no_changes_nothing(owner, rows):  # noqa: F811
    rows[0]['name'] = 'localhost'
    cloud_access.set_enabled(owner.db, owner.page.evaluate('()=>state.project'), True)
    owner.say(ASK, 'Shall I do it?')
    owner.say('No, not today.', 'Nothing was changed')
    assert owner.box.cloud.writes == []


def test_a_stopped_service_is_said_above_the_chat_with_the_next_step(owner):
    page = owner.page
    cloud_access.set_enabled(owner.db, page.evaluate('()=>state.project'), True)
    owner.box.server.close()
    page.evaluate("()=>{showView('chat');return refresh();}")
    expect(page.locator('#host-notices .cloud-outdated')).to_contain_text('systemctl')
    page.get_by_role('button', name='Open cloud settings').click()
    panel = page.locator('#cloud-panel')
    expect(panel.locator('#cloud-problem')).to_contain_text('does not answer')
    assert panel.bounding_box()['y'] >= page.locator('.navigation').bounding_box()['height']
