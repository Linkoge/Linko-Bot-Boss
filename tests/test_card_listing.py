"""Permanent task listing contracts: the manager's bounded pages and the Tasks tab; fixtures never touch live data."""

import pytest
from test_execution_ui import records  # noqa: F401
from test_web import client, sign_in  # noqa: F401

from ai_manager.history import maintain
from ai_manager.orchestration import Scheduler
from ai_manager.task_board import board


def seed(db, project, prefix, count=26):
    with db.transaction() as conn:
        for i in range(count):
            task, execution = f'{prefix}-task-{i}', f'{prefix}-agent-{i}'
            conn.execute('''INSERT INTO tasks(id,project_id,description,acceptance,state,created_at,updated_at,
                gate_history,workspace,"merge") VALUES(?,?,?,?,'done',1,?,'[{"output":"long gate log"}]',
                '/kept/workspace','{"state":"merged","main":"receipt"}')''',
                         (task, project, f'Derived task title {prefix} {i}\n' + 'Full objective ' * 100,
                          'Full acceptance criteria', 100 + i // 2))
            conn.execute('''INSERT INTO executions(id,project_id,task_id,agent_id,status,started_at,finished_at,
                output,input,thread_id,turn_id,commit_ref) VALUES(?,?,?,?,'completed',1,?,?,?,?,'turn','commit')''',
                         (execution, project, task, f'worker-{i}', 100 + i // 2,
                          f'Final result /reports/{task}.md\n' + 'Full report ' * 2000,
                          'Historical prompt', f'thread-{i}'))
        # All work is older than the terminal history. Retry waits are existing
        # queued/running states with timers, never a new queue/archive state.
        for i, (state, held, retry) in enumerate((('queued', 0, None), ('queued', 1, None),
                                                ('running', 0, None), ('queued', 0, 9999999999))):
            task, execution = f'{prefix}-active-{i}', f'{prefix}-waiting-{i}'
            conn.execute('''INSERT INTO tasks(id,project_id,description,state,held,retry_at,created_at,updated_at,
                lease_owner) VALUES(?,?,?,?,?,?,0,0,?)''',
                         (task, project, f'Old active {i}', state, held, retry, execution if state == 'running' else None))
            conn.execute('''INSERT INTO executions(id,project_id,task_id,agent_id,status,started_at,retry_at)
                VALUES(?,?,?,'worker','queued',0,?)''', (execution, project, task, retry))


def terminal_tasks(page):
    return [row['id'] for row in page['tasks'] if row['status'] in ('done', 'failed')]


def test_sql_window_all_active_tied_keys_offset_pages_and_board(records):  # noqa: F811
    db, tasks, (one, two) = records
    seed(db, one, 'one')
    # Finish the first fixture's running task to allow a second project's old work.
    db.run("UPDATE tasks SET state='queued' WHERE state='running'")
    seed(db, two, 'two')
    for project, expected_active in ((one, 4), (two, 4), (None, 8)):
        page = tasks.page(project)
        assert len(page['tasks']) == expected_active + 10
        assert len(terminal_tasks(page)) == 10
        if project:
            assert all(row['project_id'] == project for row in page['tasks'])
        found, offset = terminal_tasks(page), page['next_offset']
        while offset is not None:
            page = tasks.page(project, offset=offset)
            assert len(page['tasks']) == len(terminal_tasks(page))  # unfinished work is on the first page only
            found, offset = found + terminal_tasks(page), page['next_offset']
        assert len(found) == len(set(found)) == (26 if project else 52)
        # The Tasks tab has no page: every unfinished task, no finished one.
        cards = board(db, project)
        assert len(cards) == expected_active and not terminal_tasks({'tasks': cards})
    # A task finished just now leads the first page and leaves the tab.
    db.run("UPDATE tasks SET state='done',updated_at=1000 WHERE id='one-active-0'")
    assert terminal_tasks(tasks.page(one))[0] == 'one-active-0'
    assert 'one-active-0' not in {r['id'] for r in board(db, one)}


@pytest.mark.asyncio
async def test_manager_default_five_compact_sql_filters_offset_and_full_read(records):  # noqa: F811
    db, tasks, (one, two) = records
    seed(db, one, 'one')
    other = tasks.add(two, 'Other project active')
    # manager_action read paths only need these two dependencies.
    scheduler = object.__new__(Scheduler)
    scheduler.db, scheduler.tasks = db, tasks
    from ai_manager.registry import Registry
    scheduler.registry = Registry(db, ())

    async def read(selected=one, **args):
        return await scheduler.manager_action(selected, {'tool': 'manager_action', 'arguments': args})

    listed = await read(action='list_tasks')
    rows = listed['assignments']
    assert len(rows) == 9 and listed['next_offset'] == 5
    assert len([r for r in rows if r['status'] == 'done']) == 5
    assert {r['id'] for r in rows if r['status'] != 'done'} == {f'one-active-{i}' for i in range(4)}
    compact = {'id', 'project_id', 'description', 'description_truncated', 'title', 'state', 'status',
               'blocker', 'lease_owner', 'revision', 'rounds', 'repair_limit', 'created_at', 'updated_at',
               'retry_at', 'start_at', 'result_summary', 'harness', 'parallel', 'fast'}
    assert all(set(row) == compact for row in rows)
    assert all(len(row['description']) <= 300 for row in rows)
    collected = [r['id'] for r in rows if r['status'] == 'done']
    while listed['next_offset'] is not None:
        listed = await read(action='list_tasks', offset=listed['next_offset'])
        assert all(r['status'] == 'done' for r in listed['assignments'])
        collected.extend(r['id'] for r in listed['assignments'])
    assert len(collected) == len(set(collected)) == 26
    db.run("UPDATE tasks SET description=description || ' searchable-tail-only' WHERE id='one-task-0'")
    tail = await read(action='list_tasks', query='searchable-tail-only')
    assert [r['id'] for r in tail['assignments']] == ['one-task-0']
    match = await read(action='list_tasks', query='one 12', status='done')
    assert [r['id'] for r in match['assignments']] == ['one-task-12']
    assert (await read(action='list_tasks', status='held'))['assignments'][0]['id'] == 'one-active-1'
    assert not (await read(action='list_tasks', status='failed'))['assignments']
    global_rows = (await read(None, action='list_tasks'))['assignments']
    assert len(global_rows) == 10 and other['id'] in {r['id'] for r in global_rows}
    with pytest.raises(ValueError, match='another project'):
        await read(action='list_tasks', project_id=two)
    with pytest.raises(ValueError, match='status'):
        await read(action='list_tasks', status='archive')
    maintain(db)
    full = await read(action='read_task', task_id='one-task-0')
    assert len(full['description']) > 1000 and full['acceptance'] == 'Full acceptance criteria'
    assert full['workspace'] == '/kept/workspace' and full['merge']['main'] == 'receipt'
    assert full['result']['output'].startswith('Final result /reports/one-task-0.md')
    assert full['result']['next_offset'] == 12000
    assert db.one("SELECT thread_id FROM executions WHERE id='one-agent-0'")['thread_id'] == 'thread-0'


def test_portfolio_lists_exactly_the_unfinished_tasks_of_the_scope(client):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    one = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    two = app.state.registry.add(settings.project_roots[0] / 'two')['id']
    app.state.db.run("UPDATE projects SET status='paused'")
    seed(app.state.db, one, 'one')
    app.state.db.run("UPDATE tasks SET state='queued',held=1 WHERE state IN ('queued','running')")
    seed(app.state.db, two, 'two')
    app.state.db.run("UPDATE tasks SET state='queued',held=1 WHERE state='running'")
    for scope, prefixes in ((one, ['one']), (two, ['two']), (None, ['one', 'two'])):
        listed = browser.get('/api/portfolio', params={'project_id': scope} if scope else {}).json()['tasks']
        assert {t['id'] for t in listed} == {f'{p}-active-{i}' for p in prefixes for i in range(4)}
        assert not {'description_full', 'acceptance', 'merge', 'workspace'} & set(listed[0])
    assert app.state.db.one("SELECT count(*) AS n FROM tasks WHERE state='done'")['n'] == 52
