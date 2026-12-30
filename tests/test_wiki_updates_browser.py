"""Real Chromium, desktop and phone: the Wiki tick beside Compact, Add to Wiki, the result line with Undo or Retry, and the
read-only page window. Disposable server and data; the model is a fixture that reads its answer from the chat."""
# ruff: noqa: F811 -- pytest fixtures imported by name
import json
import os
import time
import uuid
from pathlib import Path

import pytest
from test_model_picker_browser import browser_context, page, serving  # noqa: F401

from ai_manager.db import Database
from ai_manager.registry import Registry

PROGRAM = '''
import json
import sys
sys.path.insert(0, 'tests')
import uvicorn
from test_wiki_updates import WikiModel
from ai_manager.config import Settings
from ai_manager.web import create_app


def reply(prompt):
    (settings.data_dir / 'wiki-dispatch.json').write_text(json.dumps(prompt))
    text = prompt['chat'][-1]['text']
    failing = settings.data_dir / 'offline'
    if failing.exists():
        failing.unlink()
        return ConnectionError('Usage limit reached')
    if 'nothing' in text:
        return {'edits': []}
    note = '# Hiring\\n\\n- Interview in **pairs**\\n- See [servers](servers.md)\\n\\n<img src=x onerror="window.hacked=1">'
    paths = [p['path'] for p in prompt['pages']]
    return {'edits': [{'operation': 'update' if path in paths else 'create', 'path': path, 'content': content + text}
                      for path, content in (('hiring.md', note), ('servers.md', '# Servers'))]}


settings = Settings()


class RecordingManager(WikiModel):
    async def request(self, method, params, timeout=30):
        thread = (params or {}).get('threadId', '')
        if method == 'turn/start' and thread.startswith('thread-'):
            with (settings.data_dir / 'manager-dispatch.jsonl').open('a') as log:
                print(json.dumps([thread, json.loads(params['input'][0]['text'])]), file=log)
        return await super().request(method, params, timeout)


server = RecordingManager(settings)
server.wiki_reply = reply
uvicorn.run(create_app(settings, server, WikiModel), host='127.0.0.1', port=PORT, log_level='error')
'''
SIZES = pytest.mark.parametrize('width,height', [(1200, 850), (393, 851)], ids=['desktop', 'phone'])


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    with serving(tmp_path_factory.mktemp('wiki-updates-browser'), PROGRAM) as running:
        yield running


def open_project(page, root, *texts):
    """A new project whose chat holds these owner messages, opened in the page. Returns (project id, folder, database)."""
    db = Database(root / 'data/manager.sqlite3')
    folder = root / 'projects' / f'team-{uuid.uuid4().hex[:6]}'
    folder.mkdir()
    project = Registry(db, [root / 'projects']).add(folder)['id']
    reopen(page, project)
    conversation = page.evaluate('state.history.conversation.id')
    with db.transaction() as conn:
        for text in texts:
            conn.execute("INSERT INTO messages VALUES(?,?,'user',?,'completed',NULL,?)", (uuid.uuid4().hex, conversation, text, time.time()))
    reopen(page, project)
    page.wait_for_function('n=>state.history.messages.length===n', arg=min(len(texts), 30))
    return project, folder, db


def reopen(page, project):
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    if page.evaluate('state.project') != project:
        page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.history?.conversation.project_id===id', arg=project)


def checked(page):
    return page.locator('#compact-wiki').get_attribute('aria-checked')


def wiki_line(page, start):
    page.wait_for_function("t=>[...document.querySelectorAll('#messages .message.wiki .message-content')].at(-1)?.textContent.startsWith(t)", arg=start)
    return page.locator('#messages .message.wiki .message-content').last


@SIZES
def test_the_tick_only_toggles_persists_and_works_by_keyboard(page, browser_context, width, height):
    _, url, root = browser_context
    page.set_viewport_size({'width': width, 'height': height})
    project, _, db = open_project(page, root, *(f'We hire in pairs {n}' for n in range(12)))
    page.locator('#chat-menu-button').click()
    labels = page.evaluate("()=>chatMenuButtons().map(b=>b.textContent.trim()||b.getAttribute('aria-label'))")
    assert labels[:16] == ['Clear', 'Archive', '10', '20', 'Compact', 'Wiki', '10', '20',
                           'Full', '10', '20', '30', 'Add to Wiki', 'AI messages', 'Copy 5', 'Copy all']
    tick = page.get_by_role('menuitemcheckbox', name='Wiki')
    assert checked(page) == 'true' and tick.get_attribute('aria-checked') == 'true'
    boxes = page.evaluate("""()=>['archive-chat','compact-chat','compact-wiki','add-to-wiki','archive-keep-10','archive-keep-20','compact-keep-10','compact-keep-20'].map(id=>{
        const r=document.getElementById(id).getBoundingClientRect();return [r.left,r.top,r.right,r.bottom,r.height,r.width]})""")
    archive, compact, wiki, add, *ticks = boxes
    assert all(box[4] == add[4] >= 44 for box in boxes)  # the same row height
    assert all(box[5] >= 44 for box in (wiki, *ticks))  # and touch size
    archive10, archive20, compact10, compact20 = ticks
    assert compact[1] == wiki[1] and compact[2] <= wiki[0] and wiki[2] <= compact10[0] and compact10[2] <= compact20[0]
    assert archive[2] <= archive10[0] and archive[1] == archive10[1] == archive20[1] and add[1] >= compact[3]
    assert abs(compact20[2] - add[2]) <= 1 and abs(archive20[2] - add[2]) <= 1  # the 10 and 20 columns line up
    assert abs(archive10[0] - compact10[0]) <= 1 and abs(archive20[0] - compact20[0]) <= 1
    menu = page.locator('#chat-menu').bounding_box()
    assert menu['x'] >= 0 and menu['x'] + menu['width'] <= width and menu['y'] + menu['height'] <= height
    tick.click()
    assert checked(page) == 'false' and page.locator('#chat-menu').is_visible()
    page.wait_for_function('()=>!wikiUpdates.saving')
    assert db.setting('compact_updates_wiki') is False
    # Nothing started: no Wiki job and no compaction of this project.
    assert not db.all("SELECT 1 FROM settings WHERE instr(key||value,?) AND (key LIKE 'wiki_update:%' OR key LIKE "
                      "'chat_compaction_notice:%')", (project,))
    reopen(page, project)
    page.locator('#chat-menu-button').focus()
    page.keyboard.press('ArrowDown')
    for _ in range(5):
        page.keyboard.press('ArrowDown')
    assert page.evaluate('document.activeElement.id') == 'compact-wiki' and checked(page) == 'false'
    page.keyboard.press('Space')
    assert checked(page) == 'true' and page.evaluate('document.activeElement.id') == 'compact-wiki'
    for _ in range(7):
        page.keyboard.press('ArrowDown')
    assert page.evaluate('document.activeElement.id') == 'add-to-wiki'
    page.keyboard.press('ArrowDown')
    assert page.evaluate('document.activeElement.id') == 'show-ai-messages'
    page.keyboard.press('ArrowDown')
    assert page.evaluate('document.activeElement.id') == 'copy-five'
    page.keyboard.press('ArrowUp')
    page.keyboard.press('ArrowUp')
    for _ in range(8):
        page.keyboard.press('ArrowUp')
    assert page.evaluate('document.activeElement.id') == 'compact-chat'
    page.wait_for_function('()=>!wikiUpdates.saving')
    assert db.setting('compact_updates_wiki') is True and page.evaluate('state.history.messages.length') == 12


@SIZES
def test_rolling_context_persists_and_dispatches_without_changing_wiki_capture(page, browser_context, width, height):
    _, _, root = browser_context
    page.set_viewport_size({'width': width, 'height': height})
    history = [f'History row {n}' for n in range(65)]
    project, _, db = open_project(page, root, *history)
    db.set_setting('compact_updates_wiki', True)
    reopen(page, project)
    conversation = page.evaluate('state.history.conversation.id')

    def send(message):
        page.locator('#message-input').fill(message)
        page.locator('#send').click()
        page.wait_for_function("""message=>state.history.messages.some(m=>m.content===message&&m.status==='completed')
                                 &&!state.pending.size&&!state.execution""", arg=message)
        return json.loads((root / 'data/manager-dispatch.jsonl').read_text().splitlines()[-1])

    full_thread, prompt = send('Initial Full request')
    assert [row['content'] for row in prompt['conversation_history']] == history
    menu = page.locator('#chat-menu')
    context = menu.get_by_role('group', name='Conversation context')
    page.locator('#chat-menu-button').click()
    assert context.get_by_role('menuitemradio', checked=True).inner_text() == 'Full'
    page.locator('#compact-wiki').focus()
    for _ in range(4):
        page.keyboard.press('ArrowDown')
    assert page.evaluate('document.activeElement.dataset.contextChoice') == '10'
    page.keyboard.press('Space')
    page.wait_for_function('()=>state.history.context_choice===10')
    assert menu.is_visible() and context.get_by_role('menuitemradio', checked=True).inner_text() == '10'
    assert checked(page) == 'true'
    assert not db.all("SELECT 1 FROM settings WHERE key LIKE 'wiki_update:%' AND instr(value,?)", (conversation,))
    assert not db.all('SELECT 1 FROM chat_archives WHERE conversation_id=?', (conversation,))
    reopen(page, project)
    page.locator('#chat-menu-button').click()
    assert context.get_by_role('menuitemradio', checked=True).inner_text() == '10'
    assert context.evaluate('''row=>row.scrollWidth<=row.clientWidth&&
      Math.abs(row.previousElementSibling.getBoundingClientRect().bottom-row.getBoundingClientRect().top)<1&&
      [...row.querySelectorAll('button')].every(b=>b.offsetWidth>=44&&b.offsetTop===row.querySelector('button').offsetTop)''')
    if capture := os.environ.get('ROLLING_CONTEXT_SCREENSHOTS'):
        menu.screenshot(path=str(Path(capture) / f'context-{width}.png'), animations='disabled')
    page.keyboard.press('Escape')

    limited_thread, prompt = send('Numbered context request')
    assert limited_thread != full_thread
    assert prompt['message'] == 'Numbered context request'
    assert [row['content'] for row in prompt['conversation_history']] == [
        *history[-8:], 'Initial Full request', 'Saved streamed answer'
    ]
    next_thread, prompt = send('Another numbered context request')
    assert next_thread != limited_thread and len(prompt['conversation_history']) == 10

    page.locator('#chat-menu-button').click()
    page.locator('#add-to-wiki').click()
    wiki_line(page, 'Wiki: 2 pages')
    wiki = json.loads((root / 'data/wiki-dispatch.json').read_text())
    assert wiki['chat'][0]['text'] == history[0]
    assert len(wiki['chat']) == len(history) + 6

    page.locator('#chat-menu-button').click()
    context.get_by_role('menuitemradio', name='Full conversation context').click()
    page.wait_for_function("()=>state.history.context_choice==='full'")
    page.keyboard.press('Escape')
    restored_thread, prompt = send('Restored Full request')
    assert restored_thread != next_thread
    assert [row['content'] for row in prompt['conversation_history'][:65]] == history
    assert prompt['conversation_history'][-2]['content'] == 'Another numbered context request'

    page.locator('#chat-menu-button').click()
    context.get_by_role('menuitemradio', name='Context: last 10 messages').click()
    page.wait_for_function('()=>state.history.context_choice===10')
    keep = page.locator('#compact-keep-20')
    keep.click()
    page.wait_for_function('()=>!keepTicks.saving')
    assert keep.get_attribute('aria-checked') == 'true'
    page.locator('#compact-chat').click()
    page.wait_for_function("()=>state.history.messages.some(m=>m.content.startsWith('Chat compacted:'))")
    assert page.evaluate('state.history.context_choice') == 10
    assert page.evaluate("state.history.messages.filter(m=>['user','assistant'].includes(m.role)).length") >= 20
    page.locator('#chat-menu-button').click()
    keep.click()
    page.wait_for_function('()=>!keepTicks.saving')

    if width == 393:
        page.set_viewport_size({'width': 320, 'height': height})
        page.evaluate("""()=>{localStorage.setItem('linko-language','ka');setupInstanceUi(true);}""")
        context = menu.get_by_role('group', name='საუბრის კონტექსტი')
        assert context.is_visible()
        assert context.get_by_role('menuitemradio', name='კონტექსტი: ბოლო 10 შეტყობინება', checked=True).is_visible()
        assert context.evaluate('row=>row.scrollWidth<=row.clientWidth')
        page.evaluate("localStorage.removeItem('linko-language')")


def test_the_controls_are_disabled_for_an_empty_chat_and_unavailable_in_all_projects(page, browser_context):
    _, _, root = browser_context
    open_project(page, root)
    page.locator('#chat-menu-button').click()
    for control in ('#compact-chat', '#compact-wiki', '#add-to-wiki'):
        assert page.locator(control).is_disabled()
    page.keyboard.press('Escape')
    page.evaluate('selectProject(null)')
    page.wait_for_function('()=>state.history?.conversation.project_id===null')
    db = Database(root / 'data/manager.sqlite3')
    with db.transaction() as conn:
        conn.execute("INSERT INTO messages VALUES(?,?,'user','Hello','completed',NULL,?)",
                     (uuid.uuid4().hex, page.evaluate('state.history.conversation.id'), time.time()))
    reopen(page, None)
    page.wait_for_function('()=>state.history.messages.length>0')
    page.locator('#chat-menu-button').click()
    assert page.locator('#compact-chat').is_enabled() and checked(page) == 'false'
    for control in ('#compact-wiki', '#add-to-wiki'):
        assert page.locator(control).is_disabled() and 'Open a project chat' in page.locator(control).get_attribute('title')


@SIZES
def test_result_line_page_window_and_undo(page, browser_context, width, height):
    _, _, root = browser_context
    page.set_viewport_size({'width': width, 'height': height})
    project, folder, _ = open_project(page, root, 'We hire in pairs')
    page.locator('#chat-menu-button').click()
    page.locator('#add-to-wiki').click()
    assert page.locator('#chat-menu').is_hidden()
    line = wiki_line(page, 'Wiki: 2 pages')
    assert line.inner_text() == 'Wiki: 2 pages updated: hiring, servers · Undo'
    assert page.evaluate('state.history.messages[0].content') == 'We hire in pairs'
    reopen(page, project)
    line = wiki_line(page, 'Wiki: 2 pages')
    line.get_by_role('button', name='hiring').click()
    window = page.locator('#wiki-page')
    window.wait_for(state='visible')
    assert page.locator('#wiki-page-title').inner_text() == 'hiring'
    assert page.locator('#wiki-page-content strong').inner_text() == 'pairs'
    assert page.locator('#wiki-page-content img').count() == 0 and page.evaluate('window.hacked') is None
    assert page.locator('#wiki-page-content a[href]').count() == 0
    assert window.locator('input,textarea,[contenteditable]').count() == 0
    box = window.bounding_box()
    assert box['x'] >= 0 and box['x'] + box['width'] <= width and box['y'] >= 0 and box['y'] + box['height'] <= height
    page.locator('#wiki-page-close').click()
    assert window.is_hidden()
    (folder / 'Wiki/servers.md').write_text('Edited by the owner')
    line.get_by_role('button', name='Undo').click()
    line = wiki_line(page, 'Wiki: 1 page undone')
    assert line.inner_text() == 'Wiki: 1 page undone: hiring. Edited later, so left as it is: servers'
    assert not (folder / 'Wiki/hiring.md').exists() and (folder / 'Wiki/servers.md').read_text() == 'Edited by the owner'
    reopen(page, project)
    assert wiki_line(page, 'Wiki: 1 page undone').get_by_role('button', name='Undo').count() == 0


@SIZES
def test_a_failure_beside_compact_shows_its_reason_and_retry_in_its_own_project(page, browser_context, width, height):
    _, _, root = browser_context
    page.set_viewport_size({'width': width, 'height': height})
    (root / 'data/offline').touch()
    project, folder, _ = open_project(page, root, 'We hire in pairs')
    page.locator('#chat-menu-button').click()
    page.locator('#compact-chat').click()
    page.evaluate('selectProject(null)')
    page.wait_for_function('()=>state.history?.conversation.project_id===null')
    assert page.locator('#messages .message.wiki').count() == 0
    page.evaluate('id=>selectProject(id)', project)
    line = wiki_line(page, 'Wiki update failed')
    assert line.inner_text() == 'Wiki update failed: The model turn did not complete: Usage limit reached · Retry'
    page.wait_for_function("()=>state.history.messages.some(m=>m.content.startsWith('Chat compacted'))")
    assert line.evaluate('n=>n.scrollWidth<=n.clientWidth')
    line.get_by_role('button', name='Retry').click()
    assert wiki_line(page, 'Wiki: 2 pages').inner_text() == 'Wiki: 2 pages updated: hiring, servers · Undo'
    assert (folder / 'Wiki/servers.md').read_text() == '# ServersWe hire in pairs'  # the original chat, not its summary
