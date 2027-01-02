"""To-Do lifecycle: started -> in progress (hidden), task done -> archived (restorable), task failed -> back with a note;
grouped flaky To-Dos, fixed ones auto-archive, new auto To-Dos reach the manager context."""
import time

from test_web import sign_in

from ai_manager import flaky
from ai_manager.todos import Todos

pytest_plugins = ['test_web']


def started(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE projects SET status='paused' WHERE id=?", (project,))
    todo = browser.post('/api/todos', json={'project_id': project, 'title': 'Idea', 'details': 'Do it'}).json()
    receipt = browser.post(f"/api/todos/{todo['id']}/start").json()
    return browser, app, project, todo, receipt['task_id']


def finish(app, task_id, state, blocker=''):
    with app.state.db.transaction() as conn:
        conn.execute('UPDATE tasks SET state=?,blocker=? WHERE id=?', (state, blocker, task_id))
    Todos(app.state.db).reconcile()


def test_started_todo_is_hidden_then_archived_when_the_task_is_done_and_restorable(client):
    browser, app, project, todo, task_id = started(client)
    data = browser.get('/api/todos').json()
    assert data['entries'] == [] and [t['id'] for t in data['in_progress']] == [todo['id']]
    row = app.state.db.one('SELECT * FROM todos WHERE id=?', (todo['id'],))
    assert row['task_id'] == task_id and row['archived_at'] is None
    finish(app, task_id, 'done')
    data = browser.get('/api/todos').json()
    assert data['entries'] == [] and data['in_progress'] == [] and [t['id'] for t in data['archived']] == [todo['id']]
    assert browser.post(f"/api/todos/{todo['id']}/restore").status_code == 200
    data = browser.get('/api/todos').json()
    assert [t['id'] for t in data['entries']] == [todo['id']] and data['archived'] == []
    assert not app.state.db.setting('todo_handoff:' + todo['id'])
    assert browser.post(f"/api/todos/{todo['id']}/restore").status_code == 409  # not archived any more


def test_failed_task_returns_the_todo_with_a_note_and_it_can_start_again(client):
    browser, app, project, todo, task_id = started(client)
    finish(app, task_id, 'failed', 'Cancelled: owner stopped it')
    [entry] = browser.get('/api/todos').json()['entries']
    assert entry['id'] == todo['id'] and entry['note'].startswith('Last try failed') and 'Cancelled' in entry['note']
    assert entry['task_id'] is None and entry['archived_at'] is None
    again = browser.post(f"/api/todos/{todo['id']}/start")
    assert again.status_code == 200 and again.json()['task_id'] != task_id
    assert browser.get('/api/todos').json()['entries'] == []


def seed(app, project, journal, tests, error, now):
    for test in tests:
        flaky.append(journal, [flaky.record(test, error.format(n=i), 'flaky', f'abc123456{i}', now=now - 5 * i)
                               for i in (1, 2)])


def test_many_flaky_tests_with_one_error_signature_make_one_grouped_todo(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    journal = settings.db_path.parent / flaky.JOURNAL_NAME
    now = time.time()
    seed(app, project, journal, ['t.py::a', 't.py::b', 't.py::c'], 'TimeoutError: waited {n}00 ms', now)
    seed(app, project, journal, ['t.py::lone'], 'KeyError: other', now)
    made = flaky.sync_todos(app.state.db, Todos(app.state.db), project)
    assert len(made) == 2 and sum(t.startswith('Fix flaky tests (3)') for t in made) == 1
    assert 'Fix flaky test t.py::lone' in made
    grouped = next(t for t in Todos(app.state.db).list(project) if t['title'].startswith('Fix flaky tests (3)'))
    assert all(f'`t.py::{n}`' in grouped['details'] for n in 'abc')
    assert flaky.sync_todos(app.state.db, Todos(app.state.db), project) == []  # covered tests are not re-created
    # The manager hears about the new To-Dos exactly once.
    fresh = Todos(app.state.db).announce()
    assert len(fresh) == 2 and Todos(app.state.db).announce() == []
    # Fixed records for every test archive the grouped To-Do, but not before they all exist.
    flaky.append(journal, [{'time': time.time() + 5, 'test': 't.py::a', 'kind': 'fixed', 'fix_commit': 'x'}])
    flaky.sync_todos(app.state.db, Todos(app.state.db), project)
    assert grouped['id'] in [t['id'] for t in Todos(app.state.db).list(project)]
    flaky.append(journal, [{'time': time.time() + 5, 'test': f't.py::{n}', 'kind': 'fixed', 'fix_commit': 'x'} for n in 'bc'])
    flaky.sync_todos(app.state.db, Todos(app.state.db), project)
    assert grouped['id'] not in [t['id'] for t in Todos(app.state.db).list(project)]
    assert grouped['id'] in [t['id'] for t in Todos(app.state.db).archived(project)]


def test_new_auto_todos_are_in_the_manager_prompt_once(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    journal = settings.db_path.parent / flaky.JOURNAL_NAME
    seed(app, project, journal, ['t.py::solo'], 'boom', time.time())
    flaky.sync_todos(app.state.db, Todos(app.state.db), project)
    conversation = app.state.chat.conversation(project)
    prompt = app.state.chat.prompt(conversation, 'hello', 'exec', 'thread', None)
    assert 'Fix flaky test t.py::solo' in str(prompt)
    assert 'Fix flaky test t.py::solo' not in str(app.state.chat.prompt(conversation, 'hello', 'exec', 'thread', None))


def test_done_task_with_pending_or_failed_deploy_keeps_the_todo_open(client):
    import json
    browser, app, project, todo, task_id = started(client)
    deploy = app.state.db.path.parent / 'deploy'
    deploy.mkdir(exist_ok=True)
    (deploy / 'request.json').write_text(json.dumps({'task_id': task_id, 'project_id': project}))
    finish(app, task_id, 'done')
    data = browser.get('/api/todos').json()
    assert [t['id'] for t in data['in_progress']] == [todo['id']] and data['archived'] == []
    (deploy / 'request.json').unlink()
    with app.state.db.transaction() as conn:
        app.state.db.event(conn, 'deployment.result', {'status': 'failed'}, project, task_id)
    Todos(app.state.db).reconcile()
    [entry] = browser.get('/api/todos').json()['entries']
    assert entry['last_task_id'] == task_id and 'deploy failed' in entry['note']


def test_schema19_database_without_last_task_id_gets_the_column_and_failure_path_works(tmp_path):
    import sqlite3

    from ai_manager.db import Database

    path = tmp_path / 'manager.sqlite3'
    Database(path)
    # A live database already at schema 19 that predates last_task_id: the version guard must not hide the column.
    with sqlite3.connect(path) as conn:
        conn.execute('ALTER TABLE todos DROP COLUMN last_task_id')
        assert 19 in {r[0] for r in conn.execute('SELECT version FROM schema_version')}
    db = Database(path)
    assert 'last_task_id' in {r['name'] for r in db.all('PRAGMA table_info(todos)')}
    with db.transaction() as conn:
        conn.execute("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','p','/p','a',1,1)")
        conn.execute("INSERT INTO tasks(id,project_id,description,state,blocker,created_at,updated_at)"
                     " VALUES('t','p','work','failed','tests broke',1,1)")
        conn.execute("INSERT INTO todos(id,project_id,title,created_at,updated_at,task_id) VALUES('d','p','Idea',1,1,'t')")
    assert Todos(db).reconcile() == ['d']
    row = db.one("SELECT task_id,note,last_task_id FROM todos WHERE id='d'")
    assert row['task_id'] is None and row['last_task_id'] == 't'
    assert row['note'].startswith('Last try failed') and 'tests broke' in row['note']


def test_a_long_archive_of_one_kind_never_hides_the_other(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    todos = Todos(app.state.db)
    idea = todos.save(project, 'Old idea', kind='idea')['id']
    todos.archive([idea])
    ready = [todos.save(project, f'Ready {i}')['id'] for i in range(105)]
    todos.archive(ready)
    for scope in (project, None):
        rows = todos.archived(scope)
        assert [r['id'] for r in rows if r['kind'] == 'idea'] == [idea]
        assert len([r for r in rows if r['kind'] == 'ready']) == 100
