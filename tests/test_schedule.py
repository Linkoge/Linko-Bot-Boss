"""Owner scheduling: one absolute "not before" time per queued task, for a To-Do and for a waiting task alike."""
# ruff: noqa: F811 -- pytest fixtures imported by name
import asyncio
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest
from test_core import run_next, world  # noqa: F401
from test_project_delete import items, lab  # noqa: F401
from test_web import client, sign_in  # noqa: F401

from ai_manager import resume, self_update
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.core import MAX_SCHEDULE_DAYS, Core, Tasks
from ai_manager.db import Database
from ai_manager.progress import IDLE, progress
from ai_manager.task_board import board
from ai_manager.todos import Todos

HOUR = 3600
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def clock(monkeypatch):
    """The wall clock everywhere, moved by hand."""
    class Clock:
        now = float(int(time.time()))

        def forward(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(time, 'time', lambda: clock.now)
    return clock


def add(world, title, start_at=None, **fields):
    return world.tasks.add(world.project['id'], title, start_at=start_at, **fields)['id']


def order(world, task_id, action, start_at=None, revision=None):
    revision = world.tasks.get(task_id)['revision'] if revision is None else revision
    return asyncio.run(world.core.control(task_id, action, revision, start_at=start_at))


def finish(world, task_id):
    world.core.end(world.tasks.get(task_id)['lease_owner'], 'done', '')


def test_nothing_starts_early_later_tasks_pass_and_it_starts_when_due(world, clock):
    planned, later = add(world, 'planned', clock.now + HOUR), add(world, 'later')
    assert world.tasks.claim()['id'] == later  # an earlier scheduled task never blocks the line
    finish(world, later)
    clock.forward(HOUR - 1)
    assert world.tasks.claim() is None
    clock.forward(1)
    assert board(world.db)[0]['waiting'] == '' and board(world.db)[0]['next']  # an ordinary queued task now
    claimed = world.tasks.claim()
    assert claimed['id'] == planned and claimed['start_at'] is None  # a later retry is not held back by an old plan


def test_due_while_another_runs_waits_its_turn_and_never_runs_beside_it(world, clock):
    planned, running, last = add(world, 'planned', parallel=True), add(world, 'running'), add(world, 'last')
    order(world, planned, 'schedule', clock.now + HOUR)
    assert world.tasks.claim()['id'] == running
    clock.forward(HOUR)
    assert world.tasks.claim() is None and world.tasks.get(running)['state'] == 'running'
    finish(world, running)
    assert world.tasks.claim()['id'] == planned  # its normal place: ahead of what was added after it
    finish(world, planned)
    assert world.tasks.claim()['id'] == last


@pytest.mark.asyncio
async def test_it_survives_a_restart_and_starts_soon_after_a_missed_time(world, clock):
    world.deployable(False)
    planned = add(world, 'planned', clock.now + HOUR)

    def restarted():
        db = Database(world.settings.db_path)
        return Core(db, world.registry, world.settings, world.pipeline, world.lab.factory, gate=world.lab.gate)

    core = restarted()
    await core.runner.tick()
    assert not core.jobs and core.tasks.get(planned)['start_at'] == clock.now + HOUR
    clock.forward(5 * HOUR)  # Bot Boss was off at the time
    core = restarted()
    await core.runner.tick()
    assert core.tasks.get(planned)['state'] == 'running'
    await asyncio.gather(*list(core.jobs.values()))
    assert core.tasks.get(planned)['state'] == 'done'


@pytest.mark.asyncio
async def test_due_during_a_deploy_starts_when_the_deploy_is_over(world, clock, monkeypatch):
    planned = add(world, 'planned', clock.now + HOUR)
    clock.forward(HOUR)
    monkeypatch.setattr(world.pipeline, 'pending', lambda: True)
    await world.core.runner.tick()
    assert world.tasks.get(planned)['state'] == 'queued'
    monkeypatch.setattr(world.pipeline, 'pending', lambda: False)
    await world.core.runner.tick()
    assert world.tasks.get(planned)['state'] == 'running'
    await asyncio.gather(*list(world.core.jobs.values()))


def test_reschedule_start_now_hold_release_cancel_and_continue(world, clock):
    task = add(world, 'task')
    order(world, task, 'hold')
    row = order(world, task, 'schedule', clock.now + HOUR)
    assert (row['status'], row['start_at']) == ('queued', clock.now + HOUR)  # scheduling releases the hold
    assert order(world, task, 'schedule', clock.now + 2 * HOUR)['start_at'] == clock.now + 2 * HOUR
    clock.forward(HOUR)
    assert world.tasks.claim() is None  # only the new time counts
    order(world, task, 'hold')
    clock.forward(2 * HOUR)
    assert world.tasks.claim() is None and board(world.db)[0]['waiting'] == 'held'
    order(world, task, 'release')
    order(world, task, 'schedule', clock.now + HOUR)
    order(world, task, 'hold')
    assert order(world, task, 'release')['start_at'] == clock.now + HOUR  # a release alone keeps the time
    assert order(world, task, 'start_now')['start_at'] is None
    with pytest.raises(ValueError, match='not scheduled'):
        order(world, task, 'start_now')
    order(world, task, 'schedule', clock.now + HOUR)
    row = order(world, task, 'cancel')
    assert (row['state'], row['blocker'], row['start_at']) == ('failed', 'Cancelled by owner', None)
    order(world, task, 'continue')
    assert world.tasks.claim()['id'] == task


def test_stale_running_finished_and_unusable_times_are_refused_plainly(world, clock):
    task = add(world, 'task')
    old = world.tasks.get(task)['revision']
    order(world, task, 'hold')
    with pytest.raises(ValueError, match='changed meanwhile'):
        order(world, task, 'schedule', clock.now + HOUR, revision=old)
    for value, reason in ((clock.now, 'already passed'), (clock.now - 1, 'already passed'), (None, 'Choose a start'),
                          (float('nan'), 'Choose a start'), (float('inf'), 'Choose a start'), (True, 'Choose a start'),
                          (clock.now + (MAX_SCHEDULE_DAYS + 1) * 86400, 'within the next')):
        with pytest.raises(ValueError, match=reason):
            order(world, task, 'schedule', value)
    assert world.tasks.get(task)['status'] == 'held'  # a refusal changes nothing
    order(world, task, 'release')
    shown = world.tasks.get(task)['revision']
    world.tasks.claim()  # it starts while the dialog is open
    for action in ('schedule', 'start_now'):
        with pytest.raises(ValueError, match='already started'):
            order(world, task, action, clock.now + HOUR, revision=shown)
    finish(world, task)
    with pytest.raises(ValueError, match='already finished'):
        order(world, task, 'schedule', clock.now + HOUR)


def test_paused_project_keeps_it_waiting_and_the_board_orders_by_start_time(world, clock):
    late, soon, plain = add(world, 'late', clock.now + 2 * HOUR), add(world, 'soon', clock.now + HOUR), add(world, 'plain')
    order(world, plain, 'hold')
    rows = board(world.db)
    assert [(r['id'], r['waiting']) for r in rows] == [(plain, 'held'), (soon, 'scheduled'), (late, 'scheduled')]
    assert not any(r['next'] for r in rows) and rows[1]['start_at'] == clock.now + HOUR
    world.db.run("UPDATE projects SET status='paused'")
    assert [(r['waiting'], r['project_status']) for r in board(world.db)][1] == ('scheduled', 'paused')
    clock.forward(3 * HOUR)
    assert world.tasks.claim() is None and board(world.db)[0]['waiting'] == 'project'
    world.db.run("UPDATE projects SET status='active'")
    assert world.tasks.claim()['id'] == late  # both are due: plain queue order


def test_a_future_task_is_no_active_work_and_delays_no_deploy(world, clock):
    task = add(world, 'planned', clock.now + HOUR)
    spec = importlib.util.spec_from_file_location('deploy_script_schedule', ROOT / 'scripts/deploy.py')
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)
    assert all(world.db.one(sql.replace('count(*)', 'count(*) AS n'))['n'] == 0 for sql in deploy.IDLE.values())
    assert world.db.one(self_update.BUSY) is None
    assert progress(world.db, world.pipeline) == IDLE
    assert world.core.runner.starved() is None  # never reported as a stuck queue
    behind = add(world, 'behind')
    assert progress(world.db, world.pipeline)['task_id'] == behind
    order(world, behind, 'cancel')
    clock.forward(HOUR)
    assert progress(world.db, world.pipeline)['task_id'] == task and world.core.runner.starved()['id'] == task


@pytest.mark.asyncio
async def test_recovery_waits_neither_start_nor_use_up_a_scheduled_task(world, clock):
    """A task that waits for a limit or a resume keeps its own wait; planned time never counts toward the 24-hour limits."""
    task = add(world, 'task')
    world.db.run('UPDATE tasks SET retry_at=?,connection_waits=4 WHERE id=?', (clock.now + 3 * HOUR, task))
    world.db.set_setting(resume.SETTING + task, {'pending': True, 'waiting_since': clock.now})
    row = await world.core.control(task, 'schedule', world.tasks.get(task)['revision'], start_at=clock.now + 48 * HOUR)
    assert row['retry_at'] == clock.now + 3 * HOUR and row['connection_waits'] == 0
    checks = []
    world.core.resume.active = lambda project: True
    world.core.resume.over = lambda: ''
    world.core.resume.check = lambda: checks.append(1) or (False, 'connection')
    clock.forward(47 * HOUR)
    await world.core.resume.gate()
    assert not checks and world.tasks.get(task)['state'] == 'queued'
    clock.forward(HOUR)
    await world.core.resume.gate()
    row = world.tasks.get(task)
    assert checks and row['state'] == 'queued' and row['retry_at'] > clock.now  # existing recovery takes over


def test_project_deletion_lists_and_cancels_it(lab, clock):
    task = add(lab, 'planned for tonight', clock.now + HOUR)
    assert items(lab.deletion.check(lab.pid))['queued']['examples'] == ['planned for tonight']
    with lab.db.transaction() as conn:
        lab.deletion.cancel_waiting(conn, lab.pid)
    row = lab.tasks.get(task)
    assert row['state'] == 'failed' and row['start_at'] is None


def test_an_existing_database_gets_the_column_and_keeps_its_tasks(tmp_path):
    path = tmp_path / 'manager.sqlite3'
    db = Database(path)
    db.run("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','p','/p','a',1,1)")
    db.run("INSERT INTO tasks(id,project_id,description,state,held,retry_at,created_at,updated_at) VALUES('t','p','work','queued',1,7,1,1)")
    with sqlite3.connect(path) as conn:
        conn.execute('ALTER TABLE tasks DROP COLUMN start_at')
    for _ in range(2):  # and again: the migration is idempotent
        row = Tasks(Database(path)).get('t')
        assert row['start_at'] is None and (row['status'], row['retry_at']) == ('held', 7)


@pytest.fixture
def web(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    browser.portal.call(app.state.scheduler.close)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    todo = Todos(app.state.db).save(project, 'Paint the fence', 'Green')
    return browser, app, todo, f"/api/todos/{todo['id']}/start"


def test_a_scheduled_todo_starts_once_and_returns_when_cancelled(web):
    browser, app, todo, path = web
    db, at = app.state.db, time.time() + HOUR
    assert 'already passed' in browser.post(path, json={'start_at': time.time() - 60}).json()['detail']
    assert browser.post(path, json={'start_at': at}, headers={BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
    assert browser.post(path, json={'start_at': at}, headers={'X-CSRF-Token': 'wrong'}).status_code == 403
    assert not db.all('SELECT 1 FROM tasks') and len(browser.get('/api/todos').json()['entries']) == 1
    receipt = browser.post(path, json={'start_at': at}).json()
    assert receipt['result'] == 'accepted' and receipt['start_at'] == at
    assert browser.post(path, json={'start_at': at}).json() == receipt  # a lost reply is replayed
    for body in (None, {'start_at': at + 60}):  # another page: never a second task, never a silent change
        refused = browser.post(path, json=body)
        assert refused.status_code == 409 and 'already scheduled' in refused.json()['detail']
    assert len(db.all('SELECT 1 FROM tasks')) == 1
    data = browser.get('/api/todos').json()
    assert data['entries'] == [] and data['in_progress'][0]['start_at'] == at
    [card] = browser.get('/api/portfolio').json()['tasks']
    assert (card['waiting'], card['start_at']) == ('scheduled', at)
    task = app.state.scheduler.tasks.get(receipt['task_id'])
    assert task['worker_route']['model'] == 'test-model' and task['harness'] and app.state.scheduler.tasks.claim() is None
    assert Tasks.context(task)['start_at'] == at  # what the manager's task tools return
    assert browser.patch(f"/api/tasks/{task['id']}", json={'action': 'cancel', 'revision': task['revision']}).status_code == 200
    Todos(db).reconcile()
    [entry] = browser.get('/api/todos').json()['entries']
    assert entry['id'] == todo['id'] and entry['task_id'] is None
    assert browser.post(path).json()['task_id'] != task['id']  # free to start again


def test_only_the_owners_page_changes_a_start_time(web):
    browser, app, todo, path = web
    task_id = browser.post(path).json()['task_id']
    at, endpoint = time.time() + HOUR, f'/api/tasks/{task_id}'
    revision = lambda: app.state.scheduler.tasks.get(task_id)['revision']  # noqa: E731
    body = {'action': 'schedule', 'revision': revision(), 'start_at': at}
    assert browser.patch(endpoint, json=body, headers={BROWSER_ORIGIN_HEADER: '1'}).status_code == 403
    assert browser.patch(endpoint, json={**body, 'action': 'hold'}).status_code == 409  # a time belongs to schedule only
    assert browser.patch(endpoint, json=body).json()['start_at'] == at
    assert browser.patch(endpoint, json=body).json()['detail'].startswith('This task changed meanwhile')
    assert browser.patch(endpoint, json={'action': 'start_now', 'revision': revision()}).json()['start_at'] is None
    # A To-Do that already started is not scheduled behind the owner's back.
    assert 'already started' in browser.post(path, json={'start_at': at}).json()['detail']
    browser.cookies.clear()
    assert browser.patch(endpoint, json=body).status_code == 401
