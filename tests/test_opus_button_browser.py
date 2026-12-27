"""Real Chromium: the office-mode O button beside Humanizer (one message, one chat, off after acceptance or a reload, on
after a failed send), the message mark, the phone layout in both languages, and Main without it."""
from contextlib import contextmanager

import pytest
import test_office_chats_browser as office_browser
from browser_sync import resized
from test_office_chats_browser import on_top, served, sign_in

ON = "()=>document.getElementById('opus-button').getAttribute('aria-pressed')==='true'"
OFF = ON.replace("'true'", "'false'")
PROGRAM = office_browser.PROGRAM.replace("uvicorn.run(", '''
from ai_manager.model_settings import KEY
from ai_manager.db import Database
from test_office_work import catalog, SAVED
server.catalog = catalog()
s.prepare()
Database(s.db_path).set_setting(KEY, SAVED)
uvicorn.run(''')


@contextmanager
def desk(tmp_path, monkeypatch, width=1200, height=800, claude=True):
    if claude:
        monkeypatch.setattr(office_browser, 'PROGRAM', PROGRAM)
    with served(tmp_path) as (browser, url):
        page = browser.new_page(viewport={'width': width, 'height': height})
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sign_in(page, url, tmp_path)
        yield page
        assert errors == []


def send(page, text):
    """Send and wait for the finished reply; returns the request body."""
    page.locator('#message-input').fill(text)
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as request:
        page.locator('#send').click()
    page.wait_for_function('''text=>{const all=state.history?.messages||[],own=all.find(m=>m.content===text);
        return !!own&&all.some(m=>m.role==='assistant'&&m.execution_id===own.execution_id&&m.status==='completed');}''', arg=text)
    return request.value.post_data_json


def test_one_message_then_off_with_a_mark_that_survives_reload(tmp_path, monkeypatch):
    with desk(tmp_path, monkeypatch) as page:
        button = page.locator('#opus-button')
        assert button.is_visible() and button.get_attribute('aria-label') == 'Use Opus for the next message'
        assert button.get_attribute('title') == 'Use Opus for the next message'
        page.wait_for_function(OFF)
        off = button.evaluate('b=>getComputedStyle(b.querySelector("circle")).fill')
        button.click()
        page.wait_for_function(ON)
        assert button.evaluate('b=>getComputedStyle(b.querySelector("circle")).fill') != off == 'none'  # filled, not only tinted
        button.click()
        page.wait_for_function(OFF)
        button.click()
        # A refused and a lost send both keep it on.
        page.route('**/api/chat', lambda route: route.fulfill(status=409, json={'detail': 'Not now'}))
        page.locator('#message-input').fill('Important letter')
        page.locator('#send').click()
        page.wait_for_function("()=>!document.getElementById('notice').hidden&&!state.pending.size")
        assert page.evaluate(ON)
        page.unroute('**/api/chat')
        page.route('**/api/chat', lambda route: route.abort())
        page.locator('#send').click()
        page.wait_for_function('()=>submissions.size===1&&!state.pending.size')
        assert page.evaluate(ON)
        page.unroute('**/api/chat')
        assert send(page, 'Important letter')['opus'] is True
        assert page.evaluate(OFF)
        assert 'opus' not in send(page, 'Ordinary letter')
        assert page.locator('#messages .message-opus').all_inner_texts() == ['Opus']
        assert page.locator('#messages .message.user .message-opus').count() == 1
        button.click()
        page.wait_for_function(ON)
        page.reload()
        page.wait_for_function('()=>state.ready&&!!state.history&&state.history.messages.length===4')
        page.wait_for_function(OFF)
        page.wait_for_function("()=>document.querySelectorAll('#messages .message-opus').length===1")


def test_it_does_not_follow_into_another_chat(tmp_path, monkeypatch):
    with desk(tmp_path, monkeypatch) as page:
        send(page, 'Plan the offsite')
        first = page.evaluate('()=>state.history.conversation.id')
        page.locator('#opus-button').click()
        page.wait_for_function(ON)
        page.locator('#new-chat').click()
        page.wait_for_function('id=>!!state.history&&state.history.conversation.id!==id', arg=first)
        page.wait_for_function(OFF)
        page.locator(f'[data-chat="{first}"] .chat-open').click()
        page.wait_for_function('id=>state.history?.conversation.id===id', arg=first)
        assert page.evaluate(OFF)  # and not back on when returning
        assert 'opus' not in send(page, 'More about the offsite')


@pytest.mark.parametrize('language', ['en', 'ka'])
def test_the_top_bar_stays_one_tidy_row(tmp_path, monkeypatch, language):
    with desk(tmp_path, monkeypatch) as page:
        page.evaluate("l=>{const s=document.getElementById('language-select');s.value=l;s.onchange();}", language)
        if language == 'ka':
            page.wait_for_function("()=>document.getElementById('opus-button').title.startsWith('Opus-ის')")
            assert page.locator('#opus-button').get_attribute('aria-label').startswith('Opus-ის')
        page.locator('#opus-button').click()
        for width in (1200, 390, 320):
            resized(page, width, 800)
            o, h = page.locator('#opus-button').bounding_box(), page.locator('#humanizer-button').bounding_box()
            assert (o['width'], o['height'], o['y']) == (h['width'], h['height'], h['y']) == (44, 44, h['y'])
            assert 0 <= h['x'] - (o['x'] + o['width']) <= 12 and h['x'] + h['width'] <= width
            new = page.locator('#new-chat').bounding_box()
            usage = page.locator('#usage-button').bounding_box()
            assert new['x'] + new['width'] <= usage['x'] and usage['x'] + usage['width'] <= o['x']
            assert usage['y'] == o['y'] and abs(new['y'] + new['height'] / 2 - o['y'] - 22) <= 2
            assert page.evaluate('()=>document.documentElement.scrollWidth<=innerWidth')
            assert width < 901 or on_top(page, '#opus-button')
        page.wait_for_function(ON)


def test_on_another_provider_it_is_off_and_says_why(tmp_path, monkeypatch):
    with desk(tmp_path, monkeypatch, claude=False) as page:
        button = page.locator('#opus-button')
        page.wait_for_function("()=>document.getElementById('opus-button').getAttribute('aria-disabled')==='true'")
        assert 'Claude' in button.get_attribute('title')
        button.click(force=True)  # Playwright itself refuses an aria-disabled button
        page.wait_for_function("()=>document.getElementById('notice-text').textContent.includes('Claude')")
        assert page.evaluate(OFF)


def test_main_has_no_such_button(tmp_path):
    with served(tmp_path, office=False) as (browser, url):
        page = browser.new_page(viewport={'width': 1200, 'height': 800})
        page.set_default_timeout(10000)
        sign_in(page, url, tmp_path)
        assert not page.locator('#opus-button').is_visible()
        page.locator('#message-input').fill('Hello')
        with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as request:
            page.locator('#send').click()
        assert 'opus' not in request.value.post_data_json
