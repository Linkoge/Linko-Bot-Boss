"""Real Chromium: the Tasks tab. Running card with live output, start order, controls, badge, failures and the empty state."""
import json
import os
import time

import pytest
from browser_sync import refreshed
from playwright.sync_api import expect
from test_card_listing import seed
from test_model_picker_browser import PROGRAM, browser_context, page, serving  # noqa: F401

from ai_manager.core import Tasks
from ai_manager.db import Database
from ai_manager.history import maintain
from ai_manager.registry import Registry
from ai_manager.todos import Todos

TABS = ['Conversation', 'To-Do', 'Ideas', 'Tasks', 'Memory', 'Settings', 'Search in chat']


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    # The watchdog would requeue these fixtures' running tasks: they have no worker process behind them.
    quiet = PROGRAM.replace('uvicorn.run(', 'from ai_manager.runner import Runner\n\n\nasync def quiet(self):\n    pass\n'
                            'Runner.watchdog = quiet\nuvicorn.run(')
    with serving(tmp_path_factory.mktemp('task-tab'), quiet) as running:
        yield running


@pytest.fixture
def database(browser_context):  # noqa: F811
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    yield db
    db.run("UPDATE tasks SET state='done',lease_owner=NULL")  # each test starts from an empty tab


def project_of(db, root, name):
    path = root / 'projects' / name
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))  # nothing is dispatched
    return project


def run(db, task, output='', started=None):
    with db.transaction() as conn:
        conn.execute("INSERT INTO executions(id,project_id,task_id,agent_id,status,started_at,turn_id,output) "
                     "VALUES(?,?,?,'execution','running',?,'turn',?)",
                     ('run-' + task['id'], task['project_id'], task['id'], started or time.time() - 125, output))
        conn.execute("UPDATE tasks SET state='running',lease_owner=? WHERE id=?", ('run-' + task['id'], task['id']))


def cards(page):  # noqa: F811
    return page.locator('#task-list [data-task-id]').evaluate_all('nodes=>nodes.map(n=>n.dataset.taskId)')


def open_tasks(page, project):  # noqa: F811
    refreshed(page, 'refresh(false)')
    page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.project===id&&!!state.history', arg=project)
    page.locator('.tabs [data-view=tasks]').click()
    refreshed(page, 'refresh(false)')


@pytest.mark.parametrize('width,height,native_move', [(1200, 900, True), (390, 844, False)])
def test_running_card_live_output_survives_refreshes_and_order_changes(  # noqa: F811
        page, browser_context, database, width, height, native_move):  # noqa: F811
    db, root = database, browser_context[2]
    project = project_of(db, root, f'live-{width}')
    tasks = Tasks(db)
    brief = 'Repair the gate\n\n' + 'Agreed detail that belongs to the full brief. ' * 40 + 'LAST WORDS'
    first = tasks.add(project, brief, acceptance='The gate closes.')
    second = tasks.add(project, 'Paint the fence', parallel=True)
    text = '\n'.join(f'Line {i}: live' for i in range(120))
    run(db, first, text)
    page.set_viewport_size({'width': width, 'height': height})
    if not native_move:
        page.evaluate("()=>{$('task-list').moveBefore=undefined;}")  # the fallback must keep the same state
    open_tasks(page, project)
    assert [t.strip().split('\n')[0].rstrip('0123456789 ') for t in page.locator('.tabs button').all_inner_texts()] == TABS
    assert page.locator('[data-view=agents], #view-agents, #tasks-older, #execution-history').count() == 0
    expect(page.locator('#task-list > .task-section')).to_have_text(['Running tasks', 'Up next'])
    expect(page.locator('#activity-lines li')).to_have_text('Repair the gate · Working · 2 min')
    expect(page.locator('#task-count')).to_have_text('1')  # the project is paused: its queued task waits
    card = page.locator(f'[data-task-id="{first["id"]}"]')
    expect(card.locator('.task-chip')).to_have_text('Running')
    expect(card.locator('.task-phase')).to_have_text('Working')
    expect(card.locator('.task-time')).to_contain_text('Started')
    expect(card.locator('.task-elapsed')).to_have_text(' · 2 min')
    expect(card.locator('h3')).to_have_text('Repair the gate')
    assert card.locator('.task-controls button').all_inner_texts() == ['Stop', 'History']
    # Highlighted by more than colour, and different from a waiting card.
    look = 'n=>{const s=getComputedStyle(n);return [s.borderLeftWidth,s.backgroundColor]}'
    waiting = page.locator(f'[data-task-id="{second["id"]}"]')
    assert card.evaluate(look)[0] == '6px' and card.evaluate(look)[1] != waiting.evaluate(look)[1]
    expect(waiting.locator('.task-agent')).to_be_hidden()
    # The long brief stays closed until asked for, then shows all of it and the acceptance criteria.
    expect(card.locator('.task-brief p')).to_be_hidden()
    card.locator('.task-brief summary').click()
    expect(card.locator('.task-brief p')).to_contain_text('LAST WORDS')
    expect(card.locator('.task-brief p')).to_contain_text('The gate closes.')
    # Live output: closed by default; open, scroll, selection and focus outlive refreshes and new output.
    output = card.locator('pre')
    expect(output).to_be_hidden()
    card.locator('.task-agent summary').click()
    expect(output).to_contain_text('Line 119: live')
    page.evaluate("""id=>{window.card=document.querySelector(`[data-task-id="${id}"]`);window.output=card.querySelector('pre');
      window.cancel=[...card.querySelectorAll('button')].find(b=>b.textContent==='Stop');output.scrollTop=60;cancel.focus();}""", first['id'])
    top = page.evaluate('output.scrollTop')
    assert top > 0
    db.run('UPDATE executions SET output=? WHERE id=?', (text + '\nUpdate one', 'run-' + first['id']))
    refreshed(page, 'refresh(false)')
    expect(output).to_contain_text('Update one')
    same = "()=>card.isConnected&&output.isConnected&&output.closest('details').open&&card.querySelector('.task-brief').open"
    assert page.evaluate(same) and page.evaluate('output.scrollTop') == top
    assert page.evaluate('document.activeElement===cancel')
    page.evaluate("""()=>{const r=document.createRange();r.setStart(output.firstChild,0);r.setEnd(output.firstChild,12);
      getSelection().removeAllRanges();getSelection().addRange(r);}""")
    selected = page.evaluate('getSelection().toString()')
    db.run('UPDATE executions SET output=? WHERE id=?', (text + '\nUpdate two', 'run-' + first['id']))
    # An earlier running task appears above it at the same time, so the open card moves.
    earlier = tasks.add(project, 'Started earlier')
    db.run('UPDATE tasks SET queued_at=1 WHERE id=?', (earlier['id'],))
    run(db, earlier)
    refreshed(page, 'refresh(false)')
    assert cards(page) == [earlier['id'], first['id'], second['id']]
    assert selected and page.evaluate('getSelection().toString()') == selected
    assert page.evaluate(same) and page.evaluate('output.scrollTop') == top
    assert 'Update two' not in output.text_content()  # selected text is never pulled away
    page.evaluate('()=>getSelection().removeAllRanges()')
    expect(output).to_contain_text('Update two')
    # The app's own poll, not only the explicit refresh.
    db.run('UPDATE executions SET output=? WHERE id=?', (text + '\nUpdate three', 'run-' + first['id']))
    expect(output).to_contain_text('Update three')
    assert page.evaluate(same) and page.evaluate('output.scrollTop') == top
    # Leaving the tab and coming back keeps it open too.
    page.locator('.tabs [data-view=chat]').click()
    refreshed(page, 'refresh(false)')
    page.locator('.tabs [data-view=tasks]').click()
    expect(output).to_be_visible()
    assert page.evaluate(same)
    db.run("UPDATE tasks SET stage='merge',rounds=2 WHERE id=?", (first['id'],))
    refreshed(page, 'refresh(false)')
    expect(card.locator('.task-phase')).to_have_text('Merging')
    expect(card).to_contain_text('Repair rounds 2 of 5')
    assert page.evaluate(same)
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    # Finished: it leaves the tab, its record stays.
    db.run("UPDATE tasks SET state='done',lease_owner=NULL WHERE id=?", (first['id'],))
    refreshed(page, 'refresh(false)')
    assert first['id'] not in cards(page) and db.one('SELECT 1 FROM tasks WHERE id=?', (first['id'],))


@pytest.mark.parametrize('width,height', [(1200, 900), (390, 844)])
def test_one_running_and_two_in_line_read_tasks_3(page, browser_context, database, width, height):  # noqa: F811
    db, root = database, browser_context[2]
    project, tasks = project_of(db, root, f'three-{width}'), Tasks(db)
    first = tasks.add(project, 'Fix login page')
    run(db, first, started=time.time() - 365)
    later = [tasks.add(project, name)['id'] for name in ('Add dark icons', 'Update the docs')]
    db.run("UPDATE projects SET status='active' WHERE id=?", (project,))  # one runs already, so nothing is dispatched
    page.set_viewport_size({'width': width, 'height': height})
    open_tasks(page, project)
    try:
        assert page.locator('.tabs [data-view=tasks]').evaluate('n=>n.innerText') == 'Tasks 3'
        expect(page.locator('#activity-lines li')).to_have_text('Fix login page · Working · 6 min')
        assert cards(page) == [first['id'], *later]
        page.locator(f'[data-task-id="{first["id"]}"] .task-brief summary').click()  # the cards still open
        expect(page.locator(f'[data-task-id="{first["id"]}"] .task-brief p')).to_be_visible()
        page.locator(f'[data-task-id="{first["id"]}"] .task-brief summary').click()
        if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
            page.screenshot(path=f'{folder}/tasks-three-{width}.png')
    finally:
        db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))


def test_every_waiting_task_in_order_with_reasons_controls_badge_and_empty_state(page, browser_context, database):  # noqa: F811
    db, root = database, browser_context[2]
    one, two = project_of(db, root, 'one'), project_of(db, root, 'two')
    page.set_viewport_size({'width': 390, 'height': 844})
    seed(db, one, 'one')  # 26 finished; one queued, one held, one running, one waiting for its retry
    maintain(db)
    # The scheduler skips paused projects; make this one active for the reasons, with every task fixed in place.
    db.run("UPDATE projects SET status='active' WHERE id=?", (one,))
    tasks = Tasks(db)
    late = [tasks.add(one, f'Line-up {i}')['id'] for i in range(15)]
    other = tasks.add(two, 'Other project')['id']
    open_tasks(page, one)
    expected = ['one-active-2', 'one-active-0', *late, 'one-active-3', 'one-active-1']
    assert cards(page) == expected  # more than any page size, in start order, nothing finished
    badge = page.locator('#task-count')
    # 15 late ones, the queued one, the running one and the one waiting for its retry; the held one is only listed.
    expect(badge).to_have_text('18')
    expect(page.locator('#activity-lines li')).to_have_count(2)
    assert badge.get_attribute('title') == '2 ongoing, 16 in line, 1 held or paused · one'
    chip = lambda task: page.locator(f'[data-task-id="{task}"] .task-chip')  # noqa: E731
    expect(chip('one-active-0')).to_have_text('Next')
    expect(chip(late[0])).to_have_text('Queued')
    expect(chip('one-active-3')).to_have_text('Waiting')
    expect(page.locator('[data-task-id=one-active-3] .task-reason')).to_contain_text('Next attempt')
    held = page.locator('[data-task-id=one-active-1]')
    expect(held.locator('.task-chip')).to_have_text('Held')
    expect(held.locator('.task-reason')).to_have_text('Skipped until you release it.')
    held.get_by_role('button', name='Release', exact=True).click()
    held.get_by_role('button', name='Hold', exact=True).wait_for()
    assert cards(page)[2] == 'one-active-1'  # back at its own place in the line
    expect(badge).to_have_text('19')
    held.get_by_role('button', name='Hold', exact=True).click()
    held.get_by_role('button', name='Release', exact=True).wait_for()
    held.get_by_role('button', name='Stop', exact=True).click()
    expect(held.locator('.task-chip')).to_have_text('Stopped')
    page.locator('#stop-keep').click()
    page.evaluate('()=>{stops.tracked.clear();renderTasks();}')  # its minute on the tab is over
    expect(held).to_have_count(0)
    expect(badge).to_have_text('18')
    assert tasks.get('one-active-1')['status'] == 'failed'  # the record stays
    page.locator('[data-task-id=one-active-0]').get_by_role('button', name='History', exact=True).click()
    page.locator('#history-reader').wait_for(state='visible')
    assert json.loads(page.locator('#reader-content pre').first.inner_text())['task']['id'] == 'one-active-0'
    page.locator('#reader-close').click()
    # Scope: another project, then every project; a fast switch never mixes them.
    page.evaluate('([a,b])=>Promise.all([selectProject(a),selectProject(b)])', [one, two])
    page.wait_for_function('()=>state.portfolio.tasks.length===1')
    assert cards(page) == [other]
    expect(page.locator(f'[data-task-id="{other}"] .task-reason')).to_contain_text('The project is paused')
    expect(badge).to_be_hidden()  # a paused project's task does not start by itself
    page.evaluate('()=>selectProject(null)')
    page.wait_for_function('()=>state.portfolio.tasks.length===19')
    assert set(cards(page)) == {*expected, other} - {'one-active-1'}
    # A failure the chat never reported stays, with its reason and Continue, and is not counted.
    db.run("UPDATE projects SET status='paused'")
    db.run("UPDATE tasks SET state='done',lease_owner=NULL")
    with db.transaction() as conn:
        conn.execute("UPDATE tasks SET state='queued' WHERE id=?", (other,))
        tasks.fail_queued(conn, conn.execute('SELECT * FROM tasks WHERE id=?', (other,)).fetchone(), 'Run record lost')
    refreshed(page, 'refresh(false)')
    assert cards(page) == [other]
    expect(page.locator('.task-section')).to_have_text('Failed, not reported in the chat')
    expect(page.locator('.task-reason')).to_have_text('Run record lost')
    expect(badge).to_be_hidden()
    page.get_by_role('button', name='Continue', exact=True).click()
    page.get_by_role('button', name='Hold', exact=True).wait_for()
    expect(page.locator('.task-section')).to_have_text('Up next')
    page.get_by_role('button', name='Stop', exact=True).click()
    expect(page.locator('#stop-title')).to_have_text('Stopped')
    page.locator('#stop-keep').click()
    page.evaluate('()=>{stops.tracked.clear();renderTasks();}')
    expect(page.locator('#task-list')).to_have_text('Nothing running or scheduled.')
    expect(badge).to_be_hidden()
    assert db.one('SELECT count(*) AS n FROM tasks WHERE project_id=?', (one,))['n'] == 26 + 4 + 15


def test_ready_count_and_parallel_routes(page, browser_context, database):  # noqa: F811
    db = database
    project = project_of(db, browser_context[2], 'Garden')
    todos = Todos(db)
    entry = todos.save(project, 'Plan planting')
    tasks = Tasks(db)
    first = tasks.add(project, 'Repair the gate')
    second = tasks.add(project, 'Paint the fence', parallel=True)
    for task, model, effort in [(first, 'claude-opus-5-6', 'medium'), (second, 'gpt-6.1-terra', 'high')]:
        run(db, task)
        db.run('UPDATE executions SET model=?,effort=? WHERE task_id=?', (model, effort, task['id']))
    open_tasks(page, project)
    tab = page.locator('.tabs [data-view=todo]')
    expect(tab).to_have_accessible_name('To-Do 1')
    expect(page.locator(f'[data-task-id="{first["id"]}"] .task-harness').last).to_have_text('Opus 5.6 · medium')
    expect(page.locator(f'[data-task-id="{second["id"]}"] .task-harness').last).to_have_text('Terra 6.1 · high')
    for width, height in [(1200, 900), (393, 851), (320, 740)]:
        page.set_viewport_size({'width': width, 'height': height})
        if width == 320:
            page.evaluate("()=>{localStorage.setItem('linko-language','ka');setupInstanceUi(true);}")
            expect(tab).to_contain_text('გასაკეთებელი')
        tab.scroll_into_view_if_needed()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
            page.screenshot(path=f'{folder}/tasks-{width}.png')
    todos.archive([entry['id']])
    refreshed(page)
    expect(page.locator('#todo-count')).to_be_hidden()
    todos.restore(entry['id'])
    refreshed(page)
    expect(page.locator('#todo-count')).to_have_text('1')
