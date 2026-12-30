"""Chromium: opening Bot Boss shows the last chat before the slower start-up requests, once the session is confirmed."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json
import time
import uuid

import pytest
from test_model_picker_browser import browser_context, page, server  # noqa: F401
from test_chat_open_start_browser import wheel_up_and_wait
from test_chat_switch_browser import make_project
from test_remembered_project_browser import two_projects

CACHE = 'linko-chat-cache-v2'


def open_with_cache(page, project):
    """Open the project and wait until its reload preview is saved in this tab."""
    page.evaluate('()=>refresh(false)')
    page.evaluate('p=>openProject(p)', project)
    page.wait_for_function('()=>!initialChatPosition')
    page.evaluate('()=>persistChatCache()')
    assert project in page.evaluate('k=>sessionStorage.getItem(k)', CACHE)


class Hold(list):
    """Requests matching a pattern wait here until release()."""
    released = False

    def __init__(self, page, pattern):
        page.route(pattern, lambda route: route.continue_() if self.released else self.append(route))

    def release(self):
        self.released = True
        while self:
            self.pop(0).continue_()


def ready(page):
    page.wait_for_function('()=>state.ready&&!!state.history')


def requests(page):
    seen = []
    page.on('request', lambda request: seen.append(request.url.partition('/api/')[2]))
    return seen


def at_bottom(page):
    return page.evaluate("()=>{const n=$('messages');return n.scrollHeight-n.clientHeight-n.scrollTop<=1;}")


def add_message(chat, project, content):
    identifier = uuid.uuid4().hex
    chat.db.run("INSERT INTO messages VALUES(?,?,'assistant',?,'completed',NULL,?)",
                (identifier, chat.conversation(project)['id'], content, time.time()))
    return identifier


def test_start_loads_each_thing_once_and_side_by_side(page, browser_context):
    project, _ = make_project(browser_context, count=2)
    open_with_cache(page, project)
    seen = requests(page)
    held = [Hold(page, pattern) for pattern in ('**/api/settings', '**/api/portfolio*', '**/api/history*')]
    page.reload()
    # Each is requested while the others are still unanswered.
    page.wait_for_function('()=>state.history')
    for _ in range(100):
        if all(held):
            break
        page.wait_for_timeout(20)
    assert [len(routes) for routes in held] == [1, 1, 1]
    for routes in held:
        routes.release()
    ready(page)
    started = [path for path in seen if path.startswith('portfolio')]
    assert started == [f'portfolio?project_id={project}']
    assert seen.count('auth-status') == 1


def test_first_visit_prefers_visible_project_over_global_recency(page, browser_context):
    _, _, root = browser_context
    project, chat = make_project(browser_context, count=1)
    last_used = chat.db.one('SELECT last_used_at FROM projects WHERE id=?', (project,))['last_used_at']
    chat.db.run('UPDATE projects SET last_used_at=? WHERE id=?', (time.time() + 10000, project))
    chat.db.set_setting('global_last_used_at', time.time() + 20000)
    try:
        page.evaluate("()=>localStorage.removeItem('linko-open-project')")
        seen = requests(page)
        page.reload()
        ready(page)
        assert page.evaluate('state.project') == project
        assert [path for path in seen if path.startswith('portfolio')] == ['portfolio', f'portfolio?project_id={project}']
    finally:
        chat.db.run('UPDATE projects SET last_used_at=? WHERE id=?', (last_used, project))
        chat.db.set_setting('global_last_used_at', 0)


def test_cached_chat_draft_and_scroll_are_there_before_slow_requests(page, browser_context):
    project, chat = make_project(browser_context, count=12)
    open_with_cache(page, project)
    page.locator('#message-input').fill('Half written')
    new = add_message(chat, project, 'Arrived while away')
    patterns = ('**/api/settings', '**/api/portfolio*', '**/api/history*', '**/api/account-usage*')
    held = {pattern: Hold(page, pattern) for pattern in patterns}
    page.reload()
    page.locator('#messages [data-message]').first.wait_for()
    assert page.locator('#messages [data-message]').count() == 12
    assert page.locator('#messages').is_visible()
    # Shown as a saved chat that is still syncing, never as current.
    assert page.locator('#status-label').inner_text() == 'Syncing saved chat…'
    assert page.evaluate('state.ready') is False
    assert page.locator('#message-input').input_value() == 'Half written'
    page.wait_for_timeout(500)  # fonts and layout settled long ago
    assert at_bottom(page)
    held['**/api/history*'].release()
    page.locator(f'[data-message="{new}"]').wait_for()
    page.wait_for_function("()=>$('status-label').textContent==='Ready to help'")
    page.wait_for_function("()=>{const n=$('messages');return n.scrollHeight-n.clientHeight-n.scrollTop<=1;}")
    for pattern in patterns:
        if pattern != '**/api/history*':
            held[pattern].release()
    ready(page)
    assert at_bottom(page)
    assert page.locator('#message-input').input_value() == 'Half written'
    page.locator('#message-input').fill('')


def test_reading_position_in_the_cached_chat_survives_its_sync(page, browser_context):
    project, chat = make_project(browser_context, count=12)
    open_with_cache(page, project)
    new = add_message(chat, project, 'Arrived while away')
    held = Hold(page, '**/api/history*')
    page.reload()
    page.locator('#messages [data-message]').first.wait_for()
    wheel_up_and_wait(page, 300)
    page.locator('#messages').evaluate('n=>n.scrollTop=700')
    held.release()
    page.locator(f'[data-message="{new}"]').wait_for()
    ready(page)
    assert page.locator('#messages').evaluate('n=>n.scrollTop') == 700


def test_pending_submission_is_sent_once_after_start(page, browser_context):
    project, chat = make_project(browser_context, count=2)
    open_with_cache(page, project)
    pending = {'request_id': str(uuid.uuid4()), 'project_id': project, 'content': 'Sent before the switch',
               'conversation_id': chat.conversation(project)['id'], 'attachment_ids': []}
    page.evaluate('([k,v])=>sessionStorage.setItem(k,v)', ['linko-chat-submissions-v1', json.dumps([[project, pending]])])
    sent = []
    page.on('request', lambda r: sent.append(r.post_data_json) if r.url.endswith('/api/chat') else None)
    held = Hold(page, '**/api/history*')
    page.reload()
    page.locator('#messages [data-message]').first.wait_for()
    assert page.locator('#message-input').input_value() == 'Sent before the switch'
    assert sent == []  # not before the chat is synced
    held.release()
    page.wait_for_function('()=>state.ready&&!submissions.size&&!state.pending.size')
    assert [body['request_id'] for body in sent] == [pending['request_id']]
    assert len(chat.db.all("SELECT 1 FROM messages WHERE role='user' AND content=?", (pending['content'],))) == 1
    assert page.locator('#message-input').input_value() == ''


def test_signed_out_browser_never_shows_the_cached_chat(page, browser_context):
    context, _, _ = browser_context
    project, _ = make_project(browser_context, count=3)
    open_with_cache(page, project)
    cookies = context.cookies()
    context.clear_cookies()
    try:
        seen = requests(page)
        held = Hold(page, '**/api/auth-status')
        page.reload(wait_until='commit')
        page.wait_for_function("()=>document.readyState==='complete'&&typeof boot==='function'")
        page.wait_for_timeout(200)
        # Not even while the answer is outstanding.
        assert held and page.locator('#app').is_hidden()
        assert page.locator('#messages > *').count() == 0
        held.release()
        page.wait_for_function('k=>sessionStorage.getItem(k)===null', arg=CACHE)
        assert page.locator('#auth-screen').is_visible() and page.locator('#app').is_hidden()
        assert page.locator('#messages > *').count() == 0
        assert {path for path in seen if path} == {'auth-status'}
    finally:
        context.add_cookies(cookies)


def test_unreachable_server_keeps_the_connection_message(page, browser_context):
    project, _ = make_project(browser_context, count=3)
    open_with_cache(page, project)
    page.route('**/api/auth-status', lambda route: route.abort('connectionfailed'))
    page.reload()
    page.wait_for_function("()=>$('notice-text').textContent.includes('Connection interrupted')")
    assert page.locator('#app').is_hidden() and page.locator('#messages > *').count() == 0
    # Lost right after the session was confirmed: the saved chat says it is not updated, and polling recovers.
    page.unroute('**/api/auth-status')
    for pattern in ('**/api/history*', '**/api/portfolio*'):
        page.route(pattern, lambda route: route.abort('connectionfailed'))
    page.reload()
    page.locator('#connection-status').wait_for()
    assert 'Updates unavailable' in page.locator('#connection-status').inner_text()
    assert page.locator('#status-label').inner_text() == 'Syncing saved chat…'
    page.unroute_all()
    page.wait_for_function("()=>$('status-label').textContent==='Ready to help'&&$('connection-status').hidden", timeout=20000)


@pytest.mark.parametrize('how', ['hidden', 'deleted'])
def test_cached_project_that_is_gone_falls_back_to_the_recent_one(page, browser_context, how):
    one, two, chat = two_projects(page, browser_context)
    open_with_cache(page, one)
    page.locator('#message-input').fill('Draft of the first')
    if how == 'hidden':
        chat.registry.set_visibility(one, False)
    else:
        with chat.db.transaction() as conn:
            conn.execute('PRAGMA defer_foreign_keys=ON')
            conn.execute('DELETE FROM messages WHERE conversation_id IN (SELECT id FROM conversations WHERE project_id=?)', (one,))
            conn.execute('DELETE FROM conversations WHERE project_id=?', (one,))
            conn.execute('DELETE FROM projects WHERE id=?', (one,))
    page.reload()
    ready(page)
    assert page.evaluate('state.project') == two
    assert page.evaluate("()=>localStorage.getItem('linko-open-project')") == two
    assert page.evaluate('state.history.conversation.id') == chat.conversation(two)['id']
    assert page.locator('#messages [data-message]').count() == 1
    assert page.locator('#message-input').input_value() == ''
    assert page.locator('#connection-status').is_hidden() and page.locator('#notice').is_hidden()
    if how == 'deleted':
        page.evaluate('()=>persistChatCache()')
        assert one not in page.evaluate('k=>sessionStorage.getItem(k)', CACHE)
