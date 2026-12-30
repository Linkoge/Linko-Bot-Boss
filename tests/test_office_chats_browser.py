"""Real Chromium: the office-mode chat list (menu button, + New, sidebar, pin, rename, delete, search) on desktop and
mobile, and on Main."""
import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from playwright.sync_api import expect
import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''
import sys
import asyncio
sys.path.insert(0, 'tests')
import uvicorn
from test_office_chats import OfficeServer
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.registry import Registry
from ai_manager.web import create_app
s = Settings()
if not s.restricted:
    s.prepare()
    registry = Registry(Database(s.db_path), s.project_roots)
    for name in ('Bot Boss', 'SYSadmin', 'ძალიან გრძელი ქართული პროექტის სახელი'):
        path = s.project_roots[0] / name
        path.mkdir()
        registry.add(path)
class Server(OfficeServer):
    async def request(self, method, params, timeout=30):
        if method == 'turn/start' and 'Leave while replying' in params['input'][0]['text']:
            await asyncio.sleep(2)
        return await super().request(method, params, timeout)
server = Server(s)
server.title = lambda text: 'May offsite plan' if 'offsite' in text else 'ACME invoice draft'
uvicorn.run(create_app(s, server), host='127.0.0.1', port=s.port, log_level='error')
'''


@contextmanager
def served(tmp_path, office=True, extra_env=None):
    (tmp_path / 'work').mkdir()
    fake = tmp_path / 'tailscale'
    fake.write_text("""#!/bin/sh
echo '{"Self": {}, "Peer": {}}'
""")
    fake.chmod(0o755)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(tmp_path / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_SECURE_COOKIE': '0', 'PYTHONPATH': str(ROOT),
           'AI_MANAGER_MACHINE_ROLE': '' if office else 'main', 'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '',
           'AI_MANAGER_MACHINES_FILE': str(tmp_path / 'machines.json'), 'PATH': f'{tmp_path}:' + os.environ['PATH']}
    if office:
        env.update(AI_MANAGER_RESTRICTED='1', AI_MANAGER_PROJECT=str(tmp_path / 'work'))
    else:
        env.update(AI_MANAGER_PROJECT_ROOTS=str(tmp_path / 'work'))
    env.update(extra_env or {})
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
            try:
                yield browser, url
            finally:
                browser.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def sign_in(page, url, tmp_path):
    page.goto(url)
    page.locator('#username').fill('owner')
    page.locator('#password').fill(secrets.token_urlsafe(16))
    page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    page.wait_for_function('()=>state.ready&&!!state.history')


def send(page, text):
    page.locator('#message-input').fill(text)
    page.locator('#send').click()
    page.wait_for_function('text=>[...document.querySelectorAll("#messages .message.assistant")].some('
                           'n=>n.textContent.includes("Saved streamed answer"))&&state.history.messages.some('
                           'm=>m.content===text)', arg=text)


def on_top(page, selector):
    """The control is visible and nothing covers its centre."""
    return page.evaluate('''selector=>{const node=document.querySelector(selector),box=node.getBoundingClientRect();
        const hit=document.elementFromPoint(box.left+box.width/2,box.top+box.height/2);
        return box.width>0&&!!hit&&(hit===node||node.contains(hit));}''', selector)


def titles(page):
    return page.locator('#chat-list .chat-item .chat-title').all_inner_texts()


@pytest.mark.parametrize('width', [1200, 390])
def test_office_chat_list_desktop_and_mobile(tmp_path, width):
    with served(tmp_path) as (browser, url):
        page = browser.new_page(viewport={'width': width, 'height': 800})
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sign_in(page, url, tmp_path)
        mobile = width < 900
        assert on_top(page, '#chat-list-button') and on_top(page, '#new-chat')
        if mobile:  # narrow screens start with the list closed
            assert not page.locator('#chat-sidebar').is_visible()
            page.locator('#chat-list-button').click()
        page.wait_for_selector('#chat-sidebar #chat-list .chat-item')
        assert page.locator('#chat-list-button').get_attribute('aria-expanded') == 'true'
        if mobile:  # the overlay leaves both buttons usable on top
            assert page.locator('#chat-sidebar-backdrop').is_visible()
            assert on_top(page, '#chat-list-button') and on_top(page, '#new-chat')
            page.locator('#chat-list-button').click()
            assert not page.locator('#chat-sidebar').is_visible()
        else:  # desktop: the list stays open beside the chat
            sidebar, chat = page.locator('#chat-sidebar').bounding_box(), page.locator('#messages').bounding_box()
            assert sidebar['x'] + sidebar['width'] <= chat['x'] + 1
        send(page, 'Write the ACME invoice')
        first = page.evaluate('()=>state.history.conversation.id')
        # Sending must not scroll the chat under the open list or the buttons off screen.
        assert on_top(page, '#chat-list-button') and on_top(page, '#new-chat')
        if not mobile:
            sidebar, chat = page.locator('#chat-sidebar').bounding_box(), page.locator('#messages').bounding_box()
            assert sidebar['x'] + sidebar['width'] <= chat['x'] + 1
        # + New: one click, a fresh empty chat.
        page.locator('#new-chat').click()
        page.wait_for_function('id=>state.history&&state.history.conversation.id!==id', arg=first)
        assert page.locator('#messages .message').count() == 0
        send(page, 'Plan the May offsite')
        second = page.evaluate('()=>state.history.conversation.id')
        if mobile:
            page.locator('#chat-list-button').click()
        # Generated titles from the OpenAI-only fixture, most recent first, current highlighted.
        page.wait_for_function('()=>[...document.querySelectorAll("#chat-list .chat-title")].map(n=>n.textContent)'
                               '.join("|")==="May offsite plan|ACME invoice draft"')
        assert titles(page) == ['May offsite plan', 'ACME invoice draft']
        assert page.locator('#chat-list .chat-item.current').get_attribute('data-chat') == second
        # Pick the older chat: its messages come back; mobile closes the overlay.
        page.locator(f'#chat-list .chat-item[data-chat="{first}"] .chat-open').click()
        page.wait_for_function('id=>state.history&&state.history.conversation.id===id', arg=first)
        assert 'Write the ACME invoice' in page.locator('#messages').inner_text()
        if mobile:
            page.wait_for_function('()=>document.querySelector("#chat-sidebar").hidden')
            page.locator('#chat-list-button').click()
        page.wait_for_selector(f'#chat-list .chat-item.current[data-chat="{first}"]')
        # Pinned chats come first: pin the older one and it moves above the more recently active one.
        page.locator(f'#chat-list .chat-item[data-chat="{first}"] .chat-pin').click()
        page.wait_for_selector(f'#chat-list .chat-item[data-chat="{first}"] .chat-pin-mark')
        assert page.locator('#chat-list .chat-item').first.get_attribute('data-chat') == first
        page.locator(f'#chat-list .chat-item[data-chat="{first}"] .chat-pin').click()
        page.wait_for_function('id=>!document.querySelector(`#chat-list .chat-item[data-chat="${id}"] .chat-pin-mark`)',
                               arg=first)
        assert page.locator('#chat-list .chat-item').first.get_attribute('data-chat') == second
        # Rename.
        page.locator(f'#chat-list .chat-item[data-chat="{first}"] .chat-rename').click()
        page.locator('#editor-fields input[name=title]').fill('ACME invoice')
        page.locator('#editor-form .primary').click()
        page.wait_for_function('()=>[...document.querySelectorAll("#chat-list .chat-title")].some(n=>n.textContent==="ACME invoice")')
        # Search filters server-side by title and message text.
        page.locator('#chat-search').fill('offsite')
        page.wait_for_function('()=>document.querySelectorAll("#chat-list .chat-item").length===1')
        assert titles(page) == ['May offsite plan']
        page.locator('#chat-search').fill('')
        page.wait_for_function('()=>document.querySelectorAll("#chat-list .chat-item").length===2')
        # Delete: the open chat goes to the archive and the other chat opens.
        page.locator(f'#chat-list .chat-item[data-chat="{first}"] .chat-delete').click()
        # The switch closes the mobile list only after the new chat loaded: wait for it to finish before toggling.
        page.wait_for_function('id=>state.history&&state.history.conversation.id===id&&!officeChats.switching', arg=second)
        if mobile:
            page.wait_for_function('()=>document.querySelector("#chat-sidebar").hidden')
            page.locator('#chat-list-button').click()
        page.wait_for_function('()=>document.querySelectorAll("#chat-list .chat-item").length===1')
        # Chat controls, voice and attachments stay in every chat.
        for visible in ('#message-input', '#microphone', '#attach', '#humanizer-button'):
            assert page.locator(visible).is_visible() or mobile, visible
        if mobile:
            page.locator('#chat-list-button').click()
        for visible in ('#message-input', '#microphone', '#attach', '#humanizer-button'):
            assert page.locator(visible).is_visible(), visible
        # Settings in office mode: only Instructions and Sign out; chat memory numbers follow Main.
        if mobile:
            page.locator('#chat-list-button').click()
        page.locator('#office-settings').click()
        page.wait_for_function('()=>!$("view-settings").hidden')
        assert not page.locator('#chat-memory-panel').is_visible()
        assert not page.locator('#chat-memory-leave').is_visible()
        assert page.locator('#global-instructions').is_visible() and page.locator('#logout').is_visible()
        assert errors == []


def choose_project(page, name):
    page.locator('#machine-back-button').click()
    expect(page.locator('#machine-menu-title')).to_have_text('Projects')
    page.locator('#machine-menu').get_by_role('button', name=name, exact=True).click()
    expect(page.locator('#current-project')).to_have_text('All' if name == 'All projects' else name)
    page.wait_for_function('()=>state.history?.conversation.project_id===state.project')


def test_main_chat_list_project_switching_and_two_tabs(tmp_path):
    with served(tmp_path, office=False) as (browser, url):
        context = browser.new_context(viewport={'width': 393, 'height': 800})
        page = context.new_page()
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sign_in(page, url, tmp_path)
        choose_project(page, 'Bot Boss')
        first = page.evaluate('state.history.conversation.id')
        send(page, 'Plan the May offsite')
        page.locator('#message-input').fill('Draft for the May offsite')
        page.locator('#attachment-input').set_input_files({
            'name': 'planning.txt', 'mimeType': 'text/plain', 'buffer': b'Draft agenda',
        })
        expect(page.locator('#attachment-list')).to_contain_text('planning.txt')
        second_tab = context.new_page()
        second_tab.goto(url)
        second_tab.wait_for_function('id=>state.ready&&state.history?.conversation.id===id', arg=first)
        second_tab.evaluate('clearTimeout(pollTimer)')
        page.locator('#new-chat').click()
        page.wait_for_function('id=>state.history?.conversation.id&&state.history.conversation.id!==id', arg=first)
        expect(page.locator('#message-input')).to_have_value('')
        expect(page.locator('#attachment-list')).to_be_hidden()
        second_tab.locator('#message-input').fill('Stale draft from a second tab')
        second_tab.locator('#send').click()
        expect(second_tab.locator('#notice')).to_contain_text('Chat changed')
        expect(page.locator('#messages')).not_to_contain_text('Stale draft')
        page.locator('#chat-list-button').click()
        original = page.locator(f'#chat-list [data-chat="{first}"]')
        expect(original).to_be_visible()
        expect(page.locator('#office-settings')).to_be_hidden()
        original.locator('.chat-pin').click()
        expect(original.locator('.chat-pin-mark')).to_be_visible()
        original.locator('.chat-rename').click()
        page.locator('#editor-fields [name=title]').fill('May planning')
        page.locator('#editor .primary').click()
        expect(original).to_contain_text('May planning')
        page.locator('#chat-search').fill('May planning')
        expect(page.locator('#chat-list .chat-item')).to_have_count(1)
        original.locator('.chat-open').click()
        expect(page.locator('#message-input')).to_have_value('Draft for the May offsite')
        expect(page.locator('#attachment-list')).to_contain_text('planning.txt')
        page.locator('#chat-list-button').click()
        original.locator('.chat-delete').click()
        expect(original).to_have_count(0)
        expect(page.locator('#chat-sidebar')).to_be_hidden()
        choose_project(page, 'SYSadmin')
        page.locator('#chat-list-button').click()
        expect(page.locator('#chat-list')).not_to_contain_text('May planning')
        page.locator('#chat-list-button').click()
        page.evaluate('()=>openProject(null)')  # Existing global history remains usable internally.
        send(page, 'A cross-project note')
        page.locator('#new-chat').click()
        page.wait_for_function('()=>state.history?.messages.length===0')
        page.evaluate("()=>showView('search')")
        page.locator('#history-search').fill('cross-project')
        expect(page.locator('#history-results button')).to_have_count(1)
        page.locator('#history-results button').click()
        expect(page.locator('#history-detail-messages')).to_contain_text('A cross-project note')
        page.evaluate("()=>showView('chat')")
        page.locator('#chat-list-button').click()
        all_chat = page.locator('#chat-list .chat-item').filter(has_text='ACME invoice draft')
        all_chat.locator('.chat-rename').click()
        page.locator('#editor-fields [name=title]').fill('Cross-project work')
        page.locator('#editor .primary').click()
        all_chat = page.locator('#chat-list .chat-item').filter(has_text='Cross-project work')
        all_chat.locator('.chat-pin').click()
        expect(all_chat.locator('.chat-pin-mark')).to_be_visible()
        all_chat.locator('.chat-open').click()
        expect(page.locator('#messages')).to_contain_text('A cross-project note')
        page.locator('#chat-list-button').click()
        all_chat.locator('.chat-delete').click()
        expect(all_chat).to_have_count(0)
        page.evaluate("()=>showView('settings')")
        expect(page.locator('#chat-memory-leave')).to_be_visible()
        for suffix, value in [('messages', '10'), ('min', '2'), ('minutes', '15')]:
            expect(page.locator('#chat-memory-leave-' + suffix)).to_have_value(value)
        assert errors == []


def test_main_georgian_header_fits_at_320_px(tmp_path):
    with served(tmp_path, office=False) as (browser, url):
        page = browser.new_page(viewport={'width': 320, 'height': 800})
        sign_in(page, url, tmp_path)
        choose_project(page, 'ძალიან გრძელი ქართული პროექტის სახელი')
        page.evaluate("()=>{showView('settings');localStorage.setItem(LANGUAGE_KEY,'ka');applyLanguage();showView('chat');}")
        expect(page.locator('#new-chat')).to_have_text('+ ახალი')
        buttons = ['#chat-list-button', '#new-chat', '#machine-back-button', '#project-menu-button', '#model-settings-button']
        assert all(on_top(page, selector) for selector in buttons)
        assert page.locator('#current-project').evaluate('n=>n.scrollWidth>n.clientWidth&&n.clientWidth>0')
        assert page.locator('.project-row').evaluate('n=>n.scrollWidth===n.clientWidth')


def test_main_running_reply_marks_a_parked_chat_unread(tmp_path):
    with served(tmp_path, office=False) as (browser, url):
        page = browser.new_page(viewport={'width': 1200, 'height': 800})
        sign_in(page, url, tmp_path)
        choose_project(page, 'Bot Boss')
        first = page.evaluate('state.history.conversation.id')
        page.locator('#message-input').fill('Leave while replying')
        page.locator('#send').click()
        page.wait_for_function('()=>!!state.execution&&!state.pending.has(state.project)')
        page.locator('#new-chat').click()
        page.wait_for_function('id=>state.history?.conversation.id&&state.history.conversation.id!==id', arg=first)
        page.locator('#chat-list-button').click()
        chat = page.locator(f'#chat-list [data-chat="{first}"]')
        expect(chat.locator('.chat-unread')).to_be_visible(timeout=20000)
        expect(page.locator('#messages .message')).to_have_count(0)
        chat.locator('.chat-open').click()
        expect(chat.locator('.chat-unread')).to_have_count(0)
        expect(page.locator('#messages')).to_contain_text('Saved streamed answer')
