"""Real Chromium regressions for opening scroll and explicit To-Do dispatch."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json
import time
import uuid

import pytest
from playwright.sync_api import expect
from test_model_picker_browser import browser_context, page, server  # noqa: F401

from ai_manager.db import Database
from ai_manager.registry import Registry


def record_context_usage(browser_context, conversation, usage):
    db = Database(browser_context[2] / 'data/manager.sqlite3')
    now = time.time()
    db.run("""INSERT INTO executions(id,agent_id,conversation_id,status,started_at,finished_at,usage)
        VALUES(?,'manager',?,'completed',?,?,?)""", (uuid.uuid4().hex, conversation, now, now, json.dumps(usage)))


def seed_history(browser_context):
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    conversation = db.one("SELECT id FROM conversations WHERE context='global'")['id']
    with db.transaction() as conn:
        conn.execute('DELETE FROM messages WHERE conversation_id=?', (conversation,))
        for i in range(155):
            conn.execute("INSERT INTO messages VALUES(?,?,'assistant',?,'completed',NULL,?)",
                         (uuid.uuid4().hex, conversation, f'Message {i}\n\n' + ('Long history paragraph.\n\n' * 18), time.time()))


def bottom(page):
    return page.locator('#messages').evaluate('n=>Math.abs(n.scrollHeight-n.clientHeight-n.scrollTop)<=1')


def wheel_up_and_wait(page, pixels):
    messages = page.locator('#messages')
    messages.hover()
    messages.evaluate("""list=>{
        const top=list.scrollTop;
        let wheelDispatched=false;
        window.chatWheelFinished=false;
        function scrolled(){
            if(!wheelDispatched||list.scrollTop>=top)return;
            list.removeEventListener('scrollend',scrolled);
            window.chatWheelFinished=true;
        }
        list.addEventListener('wheel',()=>{wheelDispatched=true;},{once:true,passive:true});
        list.addEventListener('scrollend',scrolled);
    }""")
    page.mouse.wheel(0, -pixels)
    # Wheel dispatch can return before Chromium applies the scroll.
    page.wait_for_function('()=>window.chatWheelFinished&&!initialChatPosition')


@pytest.mark.parametrize('width,height', [(1200, 900), (393, 851), (320, 640)])
def test_long_history_reload_reopen_and_recovery_settle_at_bottom(page, browser_context, width, height):
    seed_history(browser_context)
    page.set_viewport_size({'width': width, 'height': height})
    page.add_init_script("""
      window.fontGate=new Promise(resolve=>window.releaseFonts=resolve);
      Object.defineProperty(document.fonts,'ready',{value:fontGate});
    """)
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===30')
    # Exercise a layout change after content arrives and before fonts settle.
    page.locator('#message-input').fill('Retained draft changing composer height')
    page.evaluate('releaseFonts()')
    page.wait_for_function('()=>state.ready&&!initialChatPosition')
    assert page.locator('#messages').evaluate('n=>n.scrollHeight>n.clientHeight*10')
    assert bottom(page)
    page.locator('#messages').evaluate('n=>n.scrollTop=400')
    page.locator('[data-view=tasks]').click()
    page.locator('[data-view=chat]').click()
    page.wait_for_function('()=>!initialChatPosition')
    assert bottom(page)
    # Authentication recovery runs enter() again without a document reload.
    page.evaluate('()=>{showAuth();return enter();}')
    page.wait_for_function('()=>state.ready&&!initialChatPosition')
    assert bottom(page)


def test_manual_gesture_during_open_and_load_older_preserve_reading(page, browser_context):
    seed_history(browser_context)
    page.add_init_script("""
      window.fontGate=new Promise(resolve=>window.releaseFonts=resolve);
      Object.defineProperty(document.fonts,'ready',{value:fontGate});
    """)
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===30')
    wheel_up_and_wait(page, 500)
    page.locator('#messages').evaluate('n=>n.scrollTop=600')
    page.evaluate('releaseFonts()')
    page.wait_for_function('()=>state.ready')
    assert page.locator('#messages').evaluate('n=>n.scrollTop') == 600
    page.evaluate('()=>refresh()')
    assert page.locator('#messages').evaluate('n=>n.scrollTop') == 600
    # Scrolling near the top loads the older page automatically; no control is needed.
    # Scroll and measure the anchor in one synchronous step: the older page may arrive before a separate measurement.
    anchor = page.locator('#messages').evaluate("""n=>{n.scrollTop=50;const m=n.querySelector('[data-message]');
      return {id:m.dataset.message,y:m.getBoundingClientRect().y}}""")
    page.wait_for_function("()=>document.querySelectorAll('#messages [data-message]').length===60")
    # The same message remains at the same viewport coordinate after prepend.
    moved = page.locator('#messages').evaluate(
        "(n,id)=>[...n.querySelectorAll('[data-message]')].findIndex(m=>m.dataset.message===id)", anchor['id'])
    assert moved == 30
    assert abs(page.locator('#messages [data-message]').nth(30).bounding_box()['y'] - anchor['y']) <= 1
    before = page.locator('#messages').evaluate('n=>n.scrollTop')
    page.evaluate('()=>refresh()')
    assert page.locator('#messages').evaluate('n=>n.scrollTop') == before
    # A normal send and streamed reply also retain a deliberate reading position.
    page.locator('#message-input').fill('Stay at this reading position')
    page.locator('#messages').evaluate('n=>n.scrollTop=800')
    page.locator('#send').click()
    page.wait_for_function("()=>!state.pending.size&&!state.execution")
    assert page.locator('#messages').evaluate('n=>n.scrollTop') == 800


def test_start_failure_duplicate_clicks_and_lost_response_keep_one_task(page, browser_context):
    _, _, root = browser_context
    project_path = root / 'projects' / uuid.uuid4().hex
    project_path.mkdir()
    db = Database(root / 'data/manager.sqlite3')
    project = Registry(db, (root / 'projects',)).add(project_path)['id']
    # Pause this disposable project's runner so assertions observe the queued task.
    with db.transaction() as conn:
        conn.execute("UPDATE projects SET status='paused' WHERE id=?", (project,))
    details = ('\n\nPreserve every agreed decision and acceptance criterion.\n' * 500)[:23980] + '\nFinal criterion.\n  '
    todo = page.evaluate("({project,details})=>api('/api/todos',{method:'POST',body:JSON.stringify({project_id:project,title:'Explicit start',details})})", {'project': project, 'details': details})
    page.evaluate('()=>refresh()')
    page.locator('[data-view=todo]').click()
    button = page.locator('[data-todo-start="' + todo['id'] + '"]')
    button.wait_for()
    path = '**/api/todos/' + todo['id'] + '/start'
    page.route(path, lambda route: route.fulfill(status=503, content_type='application/json', body='{"detail":"Dispatch unavailable"}'))
    button.click()
    page.wait_for_function("()=>$('notice-text').textContent.includes('Dispatch unavailable')")
    assert button.is_enabled()
    assert db.one('SELECT archived_at FROM todos WHERE id=?', (todo['id'],))['archived_at'] is None
    assert not db.all('SELECT * FROM tasks WHERE project_id=?', (project,))
    page.unroute(path)
    held = []
    page.route(path, lambda route: held.append(route))
    button.click()
    page.wait_for_function('()=>todoStarts.size===1')
    page.wait_for_timeout(100)
    assert len(held) == 1 and button.is_disabled()
    page.evaluate("()=>{const entry=state.todos.find(t=>todoStarts.has(t.id));void startTodo(entry).catch(()=>{});$('todo-list').dataset.signature='';renderTodos();}")
    assert button.is_disabled() and len(held) == 1
    # Accept on the real backend but drop its response, simulating connection loss.
    response = held[0].fetch()
    assert response.status == 200
    task_id = response.json()['task_id']
    held[0].abort('connectionfailed')
    page.wait_for_function("()=>$('notice-text').textContent.includes('Connection interrupted')")
    page.unroute(path)
    assert button.is_enabled()
    button.click()
    page.wait_for_function("()=>!todoStarts.size&&$('notice-text').textContent.includes('To-Do started')")
    assert task_id in page.locator('#notice-text').inner_text()
    assert button.count() == 0
    tasks = db.all('SELECT * FROM tasks WHERE project_id=?', (project,))
    assert len(tasks) == 1 and tasks[0]['id'] == task_id and tasks[0]['state'] == 'queued'
    assert tasks[0]['description'] == 'Explicit start\n\n' + details
    assert db.setting('todo_handoff:' + todo['id'])['source'] == todo
    assert len(db.all("SELECT * FROM events WHERE kind='todo.consumed' AND task_id=?", (task_id,))) == 1
    assert json.loads(db.one("SELECT payload FROM events WHERE kind='task.model_selected' AND task_id=?", (task_id,))['payload'])['model']


def test_ideas_have_their_own_tab_without_start_and_can_be_moved(page, browser_context):
    _, _, root = browser_context
    project_path = root / 'projects' / uuid.uuid4().hex
    project_path.mkdir()
    db = Database(root / 'data/manager.sqlite3')
    project = Registry(db, (root / 'projects',)).add(project_path)['id']
    save = "body=>api('/api/todos',{method:'POST',body:JSON.stringify(body)})"
    idea = page.evaluate(save, {'project_id': project, 'title': 'Rough thought', 'details': 'Needs chat', 'kind': 'idea'})
    ready = page.evaluate(save, {'project_id': project, 'title': 'Complete brief', 'details': 'Full', 'kind': 'ready'})
    page.evaluate('()=>refresh()')
    page.evaluate('project=>selectProject(project)', project)
    page.locator('.tabs [data-view=todo]').click()
    todos, ideas = page.locator('#todo-list article'), page.locator('#todo-ideas-list article')
    expect(todos).to_have_count(1)
    expect(todos).to_contain_text('Complete brief')
    assert todos.locator('button').all_inner_texts() == ['Start', 'Schedule', 'Edit', 'Move to Ideas']
    page.locator('.tabs [data-view=todo-ideas]').click()
    expect(page.locator('#view-todo')).to_be_hidden()
    expect(ideas).to_have_count(1)
    expect(ideas).to_contain_text('Rough thought')
    assert ideas.locator('button').all_inner_texts() == ['Edit', 'Move to To-Do']  # no Start
    # One tap moves the idea, keeping its text; the reverse works too.
    ideas.get_by_role('button', name='Move to To-Do').click()
    expect(ideas).to_have_count(0)
    expect(page.locator('#todo-ideas-list > *')).to_have_count(0)
    assert db.one('SELECT title,details,kind FROM todos WHERE id=?', (idea['id'],)) == {
        'title': 'Rough thought', 'details': 'Needs chat', 'kind': 'ready'}
    page.locator('.tabs [data-view=todo]').click()
    expect(todos).to_have_count(2)
    page.locator(f'[data-todo-move="{idea["id"]}"]').click()
    expect(todos).to_have_count(1)
    assert db.one('SELECT kind FROM todos WHERE id=?', (idea['id'],))['kind'] == 'idea'
    # The Edit dialog can still change the kind; Start then appears.
    page.locator('.tabs [data-view=todo-ideas]').click()
    ideas.get_by_role('button', name='Edit').click()
    page.locator('#editor-fields select[name=kind]').select_option('ready')
    page.locator('#editor-form .primary').click()
    expect(ideas).to_have_count(0)
    page.locator('.tabs [data-view=todo]').click()
    expect(page.locator('[data-todo-start="' + idea['id'] + '"]')).to_be_visible()
    page.locator('[data-todo-start="' + ready['id'] + '"]').click()
    page.wait_for_function("()=>!todoStarts.size&&$('notice-text').textContent.includes('To-Do started')")
    assert db.one('SELECT archived_at,task_id FROM todos WHERE id=?', (ready['id'],))['task_id']
    assert db.one('SELECT kind,archived_at FROM todos WHERE id=?', (idea['id'],)) == {'kind': 'ready', 'archived_at': None}


def test_selection_add_delete_and_archive_stay_in_their_own_tab(page, browser_context):
    _, _, root = browser_context
    project_path = root / 'projects' / uuid.uuid4().hex
    project_path.mkdir()
    db = Database(root / 'data/manager.sqlite3')
    project = Registry(db, (root / 'projects',)).add(project_path)['id']
    page.evaluate('()=>refresh()')
    page.evaluate('project=>selectProject(project)', project)
    page.wait_for_function('p=>state.project===p&&!!state.history', arg=project)
    for view, title, kind in (('todo', 'Agreed work', 'ready'), ('todo-ideas', 'Loose thought', 'idea')):
        page.locator(f'.tabs [data-view={view}]').click()
        page.locator(f'#{view}-add').click()
        page.locator('#editor input[name=title]').fill(title)
        page.locator('#editor-form .primary').click()
        expect(page.locator(f'#{view}-list article')).to_have_count(1)
        assert db.one('SELECT kind FROM todos WHERE project_id=? AND title=?', (project, title))['kind'] == kind
        expect(page.locator(f'#{view}-delete')).to_be_disabled()
        page.locator(f'#{view}-list input').check()
        expect(page.locator(f'#{view}-delete')).to_be_enabled()
    # Both are ticked; deleting ideas leaves the To-Do and its tick alone.
    # They go to the archive below the list, so nothing asks.
    page.locator('#todo-ideas-delete').click()
    expect(page.locator('#todo-ideas-list article')).to_have_count(0)
    page.locator('.tabs [data-view=todo]').click()
    expect(page.locator('#todo-list article')).to_have_count(1)
    expect(page.locator('#todo-list input')).to_be_checked()
    expect(page.locator('#todo-extra details')).to_have_count(0)  # the archived idea is not offered here
    page.locator('#todo-delete').click()
    expect(page.locator('#todo-extra summary')).to_have_text('Archive (1)')
    page.locator('.tabs [data-view=todo-ideas]').click()
    page.locator('#todo-ideas-extra summary').click()
    expect(page.locator('#todo-ideas-extra .todo-archived')).to_contain_text('Loose thought')
    page.locator('#todo-ideas-extra [data-todo-restore]').click()
    expect(page.locator('#todo-ideas-list article')).to_contain_text('Loose thought')
    # The global notebook is a different view with its own data.
    page.evaluate("()=>showView('ideas')")
    expect(page.locator('#view-ideas')).to_be_visible()
    expect(page.locator('#view-todo-ideas')).to_be_hidden()
    expect(page.locator('#project-idea-list')).not_to_contain_text('Loose thought')


def test_started_todo_moves_to_in_progress_then_archive_and_restore(page, browser_context):
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    project_path = root / 'projects' / uuid.uuid4().hex
    project_path.mkdir()
    project = Registry(db, (root / 'projects',)).add(project_path)['id']
    with db.transaction() as conn:
        conn.execute("UPDATE projects SET status='paused' WHERE id=?", (project,))
    page.evaluate('()=>refresh()')
    page.wait_for_function("p=>state.portfolio?.projects.some(x=>x.id===p)", arg=project)
    page.evaluate('p=>selectProject(p)', project)  # list this project, not an earlier test's
    todo = page.evaluate("p=>api('/api/todos',{method:'POST',body:JSON.stringify({project_id:p,title:'Lifecycle',details:'x'})})", project)
    page.evaluate('()=>refresh()')
    page.locator('[data-view=todo]').click()
    page.wait_for_function("()=>state.ready&&!state.pending.size")
    page.evaluate('()=>loadTodos()')  # a refresh in flight may have dropped the view's own load
    page.wait_for_function("id=>document.querySelector('[data-todo-start=\"'+id+'\"]')", arg=todo['id'])
    page.locator('[data-todo-start="' + todo['id'] + '"]').click()
    page.wait_for_function("()=>!todoStarts.size&&$('notice-text').textContent.includes('To-Do started')")
    page.wait_for_function("id=>!document.querySelector('[data-todo-start=\"'+id+'\"]')", arg=todo['id'])
    task_id = db.one('SELECT task_id FROM todos WHERE id=?', (todo['id'],))['task_id']
    with db.transaction() as conn:
        conn.execute("UPDATE tasks SET state='done' WHERE id=?", (task_id,))
    from ai_manager.todos import Todos
    Todos(db).reconcile()
    page.evaluate('()=>loadTodos()')
    page.wait_for_function("()=>document.querySelector('#todo-extra details summary')?.textContent.includes('Archive (1)')")
    page.locator('#todo-extra summary').click()
    page.locator('[data-todo-restore="' + todo['id'] + '"]').click()
    page.wait_for_function("id=>document.querySelector('[data-todo-start=\"'+id+'\"]')&&!document.querySelector('#todo-extra details')", arg=todo['id'])
