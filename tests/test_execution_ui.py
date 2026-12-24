
import pytest

from ai_manager.config import Settings
from ai_manager.core import Tasks
from ai_manager.db import Database
from ai_manager.registry import Registry
from ai_manager.task_board import board


@pytest.fixture
def records(tmp_path):
    root = tmp_path / 'projects'
    root.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,))
    db = Database(settings.db_path)
    registry = Registry(db, (root,))
    projects = []
    for name in ('one', 'two'):
        (root / name).mkdir()
        projects.append(registry.add(root / name)['id'])
    return db, Tasks(db), projects


def execution(db, project, id, status='running', task=None, queued=100):
    with db.transaction() as conn:
        conn.execute('''INSERT INTO executions(id,project_id,agent_id,task_id,status,started_at,turn_id)
            VALUES(?,?,'execution',?,?,?,?)''', (id, project, task, status, queued, 'turn' if status == 'running' else None))
        if task:
            conn.execute("UPDATE tasks SET state='running',lease_owner=? WHERE id=?", (id, task))


def test_board_scope_phases_question_and_every_unfinished_task(records):
    db, tasks, (one, two) = records
    task, other = tasks.add(one, 'Working'), tasks.add(two, 'Other')
    execution(db, one, 'worker', task=task['id'])
    execution(db, None, 'global')  # the manager's own reply is not a task
    execution(db, two, 'other', task=other['id'])
    waiting = [tasks.add(one, f'Waiting {i}')['id'] for i in range(105)]
    rows = board(db, one)
    assert [r['id'] for r in rows] == [task['id'], *waiting]  # nothing is cut off, and in start order
    assert [r['next'] for r in rows[:3]] == [False, True, False]
    assert {r['id'] for r in board(db)} == {task['id'], other['id'], *waiting}
    assert [r['id'] for r in board(db, two)] == [other['id']]

    def phase():
        return board(db, one)[0]['phase'], board(db, one)[0]['phase_label']
    assert phase() == ('agent', 'Working')
    with db.transaction() as conn:
        conn.execute("INSERT INTO questions VALUES('q','worker','{}','input',NULL,'pending',100)")
    assert phase() == ('question', 'Waiting for your answer')
    db.run("UPDATE questions SET status='answered'")
    with db.transaction() as conn:
        db.event(conn, 'task.check_started', {}, one, task['id'], 'worker')
    assert phase() == ('checks', 'Running checks')
    with db.transaction() as conn:
        db.event(conn, 'task.check', {}, one, task['id'], 'worker')
        conn.execute('UPDATE tasks SET rounds=2 WHERE id=?', (task['id'],))
    assert phase() == ('repair', 'Repair round 2 of 5')
    db.run("UPDATE tasks SET stage='merge' WHERE id=?", (task['id'],))
    assert phase() == ('merge', 'Merging')
    db.run("UPDATE tasks SET state='done' WHERE id=?", (task['id'],))
    assert [r['id'] for r in board(db, one)] == waiting


def test_work_start_uses_durable_event_not_queue_time(records):
    db, tasks, (one, two) = records
    started, starting = tasks.add(one, 'Started'), tasks.add(two, 'Starting')
    execution(db, one, 'started', task=started['id'])
    execution(db, two, 'starting', 'queued', task=starting['id'])
    with db.transaction() as conn:
        db.event(conn, 'worker.started', {}, one, execution_id='started')
        conn.execute("UPDATE events SET created_at=200 WHERE execution_id='started'")
        db.event(conn, 'worker.started', {}, one, execution_id='started')
    runs = {r['id']: r for r in board(db)}
    assert runs[started['id']]['execution']['started_at'] == 100
    assert runs[started['id']]['execution']['work_started_at'] == 200
    assert runs[starting['id']]['execution']['work_started_at'] is None
    assert runs[starting['id']]['phase_label'] == 'Starting'
    assert board(Database(db.path), now=1000) == board(db, now=1000)


def test_legacy_archive_setting_cannot_hide_unfinished_work(records):
    db, tasks, (one, two) = records
    old, new = tasks.add(one, 'Old'), tasks.add(one, 'New')
    db.set_setting('archived_tasks', {old['id']: {'at': 1}})
    assert {t['id'] for t in tasks.list()} == {old['id'], new['id']}
    assert len(db.all('SELECT * FROM tasks')) == 2
    with pytest.raises(ValueError, match='archived'):
        tasks.control(old['id'], 'hold', tasks.get(old['id'])['revision'])


def test_status_group_order_is_stable_and_history_remains(records):
    db, tasks, (one, _) = records
    ids = {status: tasks.add(one, status)['id'] for status in ('running', 'queued', 'held', 'done', 'failed')}
    with db.transaction() as conn:
        for status, id in ids.items():
            conn.execute('UPDATE tasks SET state=?,held=?,created_at=100 WHERE id=?',
                         ('queued' if status == 'held' else status, int(status == 'held'), id))
    rows = tasks.list(one)
    assert rows[0]['status'] == 'running' and {t['status'] for t in rows[1:3]} == {'queued', 'held'}
    assert {t['status'] for t in rows[3:]} == {'done', 'failed'}
    assert len(rows) == 5 and tasks.list(one) == rows
    assert {r['title'] for r in board(db, one)} == {'running', 'queued', 'held', 'failed'}  # done is history only
    assert len(db.all('SELECT * FROM tasks')) == 5
