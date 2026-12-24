"""The Tasks tab's data: start order, plain waiting states, and failures that never reached the chat."""
import time

import pytest
from test_core import world  # noqa: F401
from test_execution_ui import records  # noqa: F401

from ai_manager.task_board import UNREPORTED_DAYS, board


def finish(db, task, reason, delivery='pending', at=None):
    """A failed run as Core.end() records it."""
    now = at or time.time()
    with db.transaction() as conn:
        conn.execute("INSERT INTO executions(id,project_id,task_id,agent_id,status,started_at,finished_at,error,delivery) "
                     "VALUES(?,?,?,'execution','failed',?,?,?,?)",
                     ('run-' + task['id'], task['project_id'], task['id'], now, now, reason, delivery))
        conn.execute("UPDATE tasks SET state='failed',blocker=?,updated_at=? WHERE id=?", (reason, now, task['id']))


def test_waiting_tasks_follow_the_claim_order_then_the_held_back_ones(records):  # noqa: F811
    db, tasks, (one, two) = records
    names = ('held', 'retry', 'first', 'second', 'beside', 'due')
    made = {n: tasks.add(one, n, parallel=n == 'beside')['id'] for n in names}
    made['paused'] = tasks.add(two, 'paused')['id']
    now = time.time()
    db.run("UPDATE projects SET status='paused' WHERE id=?", (two,))
    db.run('UPDATE tasks SET held=1 WHERE id=?', (made['held'],))
    db.run("UPDATE tasks SET retry_at=?,blocker='Waiting for the connection' WHERE id=?", (now + 600, made['retry']))
    db.run('UPDATE tasks SET retry_at=? WHERE id=?', (now - 1, made['due']))
    db.run('UPDATE tasks SET queued_at=5')  # a tie is broken by insertion, exactly as the queue does it
    rows = board(db)
    assert [r['title'] for r in rows] == ['first', 'second', 'beside', 'due', 'retry', 'paused', 'held']
    assert [r['waiting'] for r in rows] == ['', '', '', '', 'retry', 'project', 'held']
    assert [r['title'] for r in rows if r['next']] == ['first']
    # The queue really starts them in this order; a parallel task starts beside the running one, ahead of the line.
    assert tasks.claim()['id'] == made['first']
    assert [r['title'] for r in board(db)][:4] == ['first', 'beside', 'second', 'due']
    assert tasks.claim()['id'] == made['beside']
    assert tasks.claim() is None


def test_only_failures_the_chat_did_not_report_stay_listed(records):  # noqa: F811
    db, tasks, (one, _) = records
    reported = {'delivered': 'Checks failed', 'running': 'Checks failed', 'autopilot': 'Checks failed',
                'pending': 'Checks failed'}
    silent = {'discarded': 'Checks failed', 'blocked': 'Checks failed'}  # origin chat gone; manager reply failed
    for delivery, reason in (reported | silent).items():
        finish(db, tasks.add(one, delivery), reason, delivery)
    finish(db, tasks.add(one, 'stuck delivery'), 'Checks failed', 'pending', time.time() - 3600)
    finish(db, tasks.add(one, 'cancelled run'), 'Cancelled by owner; partial work retained on its branch', 'discarded')
    finish(db, tasks.add(one, 'long ago'), 'Checks failed', None, time.time() - (UNREPORTED_DAYS + 1) * 86400)
    cancelled = tasks.add(one, 'cancelled in the queue')
    tasks.control(cancelled['id'], 'cancel')
    # Failed before any run, and failed again after an earlier failure had been reported.
    for title, earlier in (('no run', False), ('reported, then silent', True)):
        task = tasks.add(one, title)
        if earlier:
            finish(db, task, 'Checks failed', 'delivered', time.time() - 60)
            tasks.control(task['id'], 'continue')
        with db.transaction() as conn:
            tasks.fail_queued(conn, conn.execute('SELECT * FROM tasks WHERE id=?', (task['id'],)).fetchone(), 'Project was removed')
    rows = board(db, one)
    assert {r['title'] for r in rows} == {'discarded', 'blocked', 'stuck delivery', 'no run', 'reported, then silent'}
    assert all(r['status'] == 'failed' and r['blocker'] for r in rows)
    # Continue takes it back into the queue; nothing was deleted.
    tasks.control(rows[0]['id'], 'continue')
    assert board(db, one)[0]['status'] == 'queued'
    assert db.one('SELECT count(*) AS n FROM tasks')['n'] == 12
    db.run("UPDATE projects SET status='removed' WHERE id=?", (one,))
    assert not [r for r in board(db) if r['status'] == 'failed']  # a removed project has nothing to continue


@pytest.mark.asyncio
async def test_interruption_line_names_the_task_and_counts_as_reported(world):  # noqa: F811
    db, core = world.db, world.core
    task = world.tasks.add(world.project['id'], 'Paint the fence\n\nLong brief')
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations(id,project_id,context,created_at) VALUES('chat',?,?,1)",
                     (world.project['id'], world.project['id']))
    core.resume.give_up(task, {'last': 'crash'}, 'still waiting')
    line = db.one("SELECT content FROM messages WHERE id LIKE 'resume-%'")['content']
    assert line.startswith('The task "Paint the fence" was interrupted') and 'Long brief' not in line
    assert world.tasks.get(task['id'])['state'] == 'failed' and board(db) == []
    # A lost run record has no chat line, so the task stays visible.
    lost = world.tasks.add(world.project['id'], 'Lost')
    db.run("UPDATE tasks SET state='running' WHERE id=?", (lost['id'],))
    core.runner.give_back(world.tasks.get(lost['id']), 'Worker died')
    assert [(r['title'], r['status']) for r in board(db)] == [('Lost', 'failed')]
