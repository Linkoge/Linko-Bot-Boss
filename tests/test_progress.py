"""What the Tasks tab counts and shows as running: one line per job, whatever its step, and nothing counted twice."""
import os
import time
import uuid

import pytest

from ai_manager.config import Settings
from ai_manager.core import REPAIR_ROUNDS, Tasks
from ai_manager.db import Database
from ai_manager.pipeline import DEPLOY_WAIT, Pipeline, atomic
from ai_manager.progress import DEPLOY_MAX_AGE
from ai_manager.registry import Registry
from ai_manager.task_board import board, overview


@pytest.fixture
def world(tmp_path):
    root = tmp_path / 'projects'
    root.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,))
    db = Database(settings.db_path)
    registry = Registry(db, (root,))
    ids = []
    for name in ('one', 'two'):
        (root / name).mkdir()
        ids.append(registry.add(root / name)['id'])
    return db, Tasks(db), Pipeline(db, registry), ids


IDLE = {'count': 0, 'queued': 0, 'running': [], 'failed': []}


def run(db, tasks, project, **fields):
    """A running task with its live execution; fields set task columns (stage, rounds)."""
    task = tasks.add(project, 'Work')
    eid = 'exec-' + task['id'][:8]
    with db.transaction() as conn:
        conn.execute("INSERT INTO executions(id,task_id,project_id,agent_id,status,started_at,turn_id) "
                     "VALUES(?,?,?,'execution','running',?,'turn')", (eid, task['id'], project, time.time()))
        conn.execute("UPDATE tasks SET state='running',lease_owner=? WHERE id=?", (eid, task['id']))
        for key, value in fields.items():
            conn.execute(f'UPDATE tasks SET {key}=? WHERE id=?', (value, task['id']))
    return task['id'], eid


def event(db, eid, kind):
    with db.transaction() as conn:
        conn.execute("INSERT INTO events(kind,execution_id,payload,created_at) VALUES(?,?,'{}',?)", (kind, eid, time.time()))


def activity(world_or_db, pipeline, project=None, **kw):
    """The tab's data, with the rule that always holds: number = panel lines + jobs in line, one line per job."""
    value = overview(world_or_db, pipeline, project, **kw)[1]
    assert value['count'] == len(value['running']) + value['queued']
    assert len({line['key'] for line in value['running']}) == len(value['running'])
    return value


def step(db, pipeline, project=None, **kw):
    """The step of the one job there is."""
    value = activity(db, pipeline, project, **kw)
    assert value['count'] == 1 and value['queued'] == 0, value
    return value['running'][0]['step']


def request(pipeline, project, **extra):
    atomic(pipeline.root / 'request.json', {'id': 'r1', 'project_id': project, 'task_id': None, 'requested_at': time.time(), **extra})


def finished(pipeline, project, **extra):
    """The deploy script's receipt; the request is gone."""
    atomic(pipeline.root / 'result.json', {'id': 'r1', 'status': 'success', 'reason': 'ok', 'finished_at': time.time(),
                                           'project_id': project, 'task_id': None, 'source': 'auto', **extra})
    for name in ('request.json', 'state.json'):
        (pipeline.root / name).unlink(missing_ok=True)


def end(db, task, eid, state='done', delivery='pending', at=None):
    with db.transaction() as conn:
        conn.execute("UPDATE tasks SET state=?,lease_owner=NULL,updated_at=? WHERE id=?", (state, at or time.time(), task))
        conn.execute("UPDATE executions SET status='completed',finished_at=?,delivery=? WHERE id=?", (at or time.time(), delivery, eid))


def reply(db, project, eid='reply', finished_at=None, conversation=None):
    with db.transaction() as conn:
        conn.execute("INSERT INTO executions(id,project_id,agent_id,status,started_at,turn_id,finished_at,conversation_id) "
                     "VALUES(?,?,'manager','running',?,'turn',?,?)", (eid, project, time.time(), finished_at, conversation))


def conversation(db, project, cid):
    with db.transaction() as conn:
        conn.execute('INSERT INTO conversations(id,context,project_id,created_at) VALUES(?,?,?,1)', (cid, project or 'global', project))


def test_idle_when_nothing_is_running(world):
    db, tasks, pipeline, (one, _) = world
    assert activity(db, pipeline) == IDLE and activity(db, pipeline, one) == IDLE


def test_every_step_of_one_job_counts_as_one_up_to_the_answer_in_the_chat(world):
    db, tasks, pipeline, (one, _) = world
    task, eid = run(db, tasks, one)

    def now_is(text):
        assert step(db, pipeline, one) == step(db, pipeline) == text
        [line] = activity(db, pipeline)['running']
        assert (line['key'], line['title'], line['project_id'], line['since']) == (task, 'Work', one, started)

    started = db.one('SELECT started_at FROM executions')['started_at']
    db.run('UPDATE executions SET turn_id=NULL')
    now_is('Starting')
    db.run("UPDATE executions SET turn_id='turn'")
    now_is('Working')
    db.run("INSERT INTO questions VALUES('q',?,'{}','input',NULL,'pending',100)", (eid,))
    now_is('Waiting for your answer')
    db.run("UPDATE questions SET status='answered'")
    event(db, eid, 'task.check_started')
    now_is('Running checks')
    event(db, eid, 'task.check')  # failed: the repair round starts
    db.run('UPDATE tasks SET rounds=2')
    now_is(f'Repair round 2 of {REPAIR_ROUNDS}')
    event(db, eid, 'task.check_started')
    now_is(f'Running checks · repair round 2 of {REPAIR_ROUNDS}')
    event(db, eid, 'task.check')
    db.run("UPDATE tasks SET stage='merge'")
    now_is('Merging')
    request(pipeline, one, task_id=task)  # the merge requests the deploy just before the task itself ends
    now_is('Deploy requested')
    end(db, task, eid)
    now_is('Deploy requested')
    for phase, text in (('testing', 'Deploying: running tests'), ('waiting_idle', 'Deploying: waiting for idle'),
                        ('backing_up', 'Deploying: backing up'), ('restarting', 'Deploying: restarting'),
                        ('verifying', 'Health check')):
        atomic(pipeline.root / 'state.json', {'id': 'r1', 'phase': phase, 'at': time.time(), 'pid': os.getpid()})
        now_is(text)
    receipt = {'finished_at': time.time(), 'id': 'r1'}
    atomic(pipeline.root / 'result.json', receipt)  # written before the request is removed
    now_is('Reporting result')
    finished(pipeline, one, task_id=task)
    now_is('Reporting result')
    assert pipeline.report()
    now_is('Reporting result')  # the task's own result still waits for the chat
    db.run("UPDATE executions SET delivery='running',delivery_execution='reply' WHERE id=?", (eid,))
    db.set_setting('chat_held:reply', {})  # the reply is held while the service restarts
    now_is('Reporting result')
    db.run("DELETE FROM settings WHERE key='chat_held:reply'")
    reply(db, one)
    now_is('Reporting result')
    db.run("UPDATE executions SET finished_at=? WHERE id='reply'", (time.time(),))
    db.run("UPDATE executions SET delivery='delivered' WHERE id=?", (eid,))
    assert activity(db, pipeline) == IDLE


def test_a_failed_deploy_stays_one_job_until_its_repair_round_is_queued(world):
    db, tasks, pipeline, (one, _) = world
    task, eid = run(db, tasks, one)
    end(db, task, eid, delivery='delivered')  # the merge was already reported
    db.run("UPDATE tasks SET workspace_branch='b'")
    finished(pipeline, one, task_id=task, status='failed', repairable=True)
    assert step(db, pipeline) == 'Reporting result'
    assert pipeline.report()
    assert step(db, pipeline) == 'Starting repair round'
    with db.transaction() as conn:
        db.event(conn, 'task.deploy_repair', {'deploy': 'r1'}, one, task)
        conn.execute("UPDATE tasks SET state='queued' WHERE id=?", (task,))
    assert activity(db, pipeline)['queued'] == activity(db, pipeline)['count'] == 1
    db.run("UPDATE tasks SET state='done'")
    assert activity(db, pipeline) == IDLE


def test_scope_by_project(world):
    db, tasks, pipeline, (one, two) = world
    run(db, tasks, one)
    tasks.add(two, 'Next')
    assert activity(db, pipeline, two)['queued'] == activity(db, pipeline, two)['count'] == 1
    assert step(db, pipeline, one) == 'Working' and activity(db, pipeline)['count'] == 2


def test_one_running_and_two_in_line_is_three_and_waiting_kinds_do_not_count(world):
    db, tasks, pipeline, (one, two) = world
    run(db, tasks, one)
    waiting, last = tasks.add(one, 'Queued')['id'], tasks.add(one, 'Queued too')['id']
    value = activity(db, pipeline, one)
    assert (value['count'], value['queued'], len(value['running'])) == (3, 2, 1)
    db.run("UPDATE tasks SET stage='merge' WHERE id=?", (last,))  # back in line for its merge: still one
    assert activity(db, pipeline, one)['count'] == 3
    db.run('UPDATE tasks SET retry_at=? WHERE id=?', (time.time() + 600, waiting))
    value = activity(db, pipeline, one)  # a retry wait is ongoing and leaves the line
    assert (value['count'], value['queued']) == (3, 1)
    assert [line['step'] for line in value['running'] if line['key'] == waiting] == ['Waiting to retry']
    db.run('UPDATE tasks SET held=1 WHERE id=?', (waiting,))
    db.run('UPDATE tasks SET start_at=? WHERE id=?', (time.time() + 600, last))
    assert step(db, pipeline, one) == 'Working'
    paused = tasks.add(two, 'Paused')['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (two,))
    assert activity(db, pipeline, two) == IDLE
    assert {waiting, last, paused} <= {card['id'] for card in board(db)}  # all still listed


@pytest.mark.parametrize('phase,text', [
    (None, 'Requested'), ('testing', 'Running tests'), ('waiting_idle', 'Waiting for idle'), ('backing_up', 'Backing up'),
    ('restarting', 'Restarting'), ('updating', 'Updating'), ('verifying', 'Health check'), ('rolling_back', 'Rolling back')])
def test_a_deploy_without_a_task_counts_once_in_its_own_project(world, phase, text):
    db, tasks, pipeline, (one, two) = world
    request(pipeline, one)
    if phase:
        atomic(pipeline.root / 'state.json', {'id': 'r1', 'phase': phase, 'at': time.time(), 'pid': os.getpid()})
    assert step(db, pipeline, one) == step(db, pipeline) == text
    assert activity(db, pipeline)['running'][0]['title'] == 'Deploy one'
    assert activity(db, pipeline, two) == IDLE
    tasks.add(one, 'Another job')  # held back by the deploy, still in line
    assert activity(db, pipeline, one)['count'] == 2
    db.run("UPDATE tasks SET state='done'")
    finished(pipeline, one)
    assert step(db, pipeline, one) == 'Reporting result'
    assert pipeline.report() and activity(db, pipeline) == IDLE


def test_stale_deploy_never_spins_forever(world):
    db, tasks, pipeline, (one, _) = world
    request(pipeline, one, requested_at=time.time() - DEPLOY_MAX_AGE - 1)
    assert activity(db, pipeline, one) == IDLE
    request(pipeline, one)
    gone = os.fork() if hasattr(os, 'fork') else None
    if gone == 0:
        os._exit(0)
    os.waitpid(gone, 0)
    atomic(pipeline.root / 'state.json', {'id': 'r1', 'phase': 'verifying', 'at': time.time() - 600, 'pid': gone})
    assert activity(db, pipeline, one) == IDLE  # the script died and went silent
    atomic(pipeline.root / 'state.json', {'id': 'r1', 'phase': 'verifying', 'at': time.time(), 'pid': gone})
    assert step(db, pipeline, one) == 'Health check'  # just written: still within the grace period
    assert DEPLOY_MAX_AGE > DEPLOY_WAIT


def test_deploy_withdrawal_by_the_existing_expiry_clears_it(world):
    db, tasks, pipeline, (one, _) = world
    request(pipeline, one, requested_at=time.time() - DEPLOY_WAIT - 5)
    assert step(db, pipeline, one) == 'Requested'
    assert pipeline.expire() and pipeline.report()
    assert activity(db, pipeline, one) == IDLE


def test_a_hand_off_waits_for_a_busy_chat_but_never_forever(world):
    db, tasks, pipeline, (one, _) = world
    task, eid = run(db, tasks, one)
    now = time.time()
    end(db, task, eid, 'failed', at=now)
    conversation(db, one, 'chat')
    assert step(db, pipeline, one) == 'Reporting result' and overview(db, pipeline, one)[0] == []
    later = {'now': now + 400}
    assert activity(db, pipeline, one, **later) == IDLE  # a result that never delivers is not progress
    assert [c['id'] for c in overview(db, pipeline, one, **later)[0]] == [task]  # it is listed as unreported instead
    reply(db, one, conversation='chat')  # the chat is answering something else, so the result waits its turn
    assert step(db, pipeline, one, **later) == 'Reporting result' and overview(db, pipeline, one, **later)[0] == []
    db.run("UPDATE executions SET finished_at=? WHERE id='reply'", (now + 390,))
    assert step(db, pipeline, one, **later) == 'Reporting result'
    db.run("UPDATE tasks SET request_key='autopilot:1'")  # Autopilot's own steps never wait for the chat
    assert activity(db, pipeline, one, **later) == IDLE


def test_a_task_continued_while_its_result_is_answered_counts_once(world):
    db, tasks, pipeline, (one, _) = world
    task, eid = run(db, tasks, one)
    end(db, task, eid, delivery='running')
    db.run("UPDATE executions SET delivery_execution='reply' WHERE id=?", (eid,))
    reply(db, one)
    db.run("UPDATE tasks SET state='queued'")
    assert step(db, pipeline, one) == 'Reporting result'


@pytest.mark.parametrize('state', ['done', 'failed'])
def test_failed_and_done_tasks_show_nothing(world, state):
    db, tasks, pipeline, (one, _) = world
    task, eid = run(db, tasks, one)
    with db.transaction() as conn:
        conn.execute('UPDATE tasks SET state=?,lease_owner=NULL WHERE id=?', (state, task))
        conn.execute("UPDATE executions SET status='failed',finished_at=?,delivery='discarded' WHERE id=?", (time.time(), eid))
    assert activity(db, pipeline, one) == IDLE


def test_a_manager_chat_reply_is_not_counted(world):
    db, _, pipeline, (one, _) = world
    reply(db, one)
    assert activity(db, pipeline, one) == IDLE


def host(state='running', chat='chat', **extra):
    return {'id': 'h1', 'state': state, 'conversation_id': chat, 'started_at': 100.0, 'updated_at': 200.0, 'stale': False,
            'reason': '', **extra}


@pytest.mark.parametrize('state,text', [('queued', 'Queued'), ('running', 'Working'), ('retrying', 'Working'),
                                        ('waiting', 'Waiting to retry')])
def test_an_active_host_request_counts_in_its_project_or_everywhere_when_unknown(world, state, text):
    db, _, pipeline, (one, two) = world
    conversation(db, one, 'chat')
    conversation(db, None, 'all')
    assert step(db, pipeline, one, requests=[host(state)]) == step(db, pipeline, requests=[host(state)]) == text
    assert activity(db, pipeline, two, requests=[host(state)]) == IDLE
    for project in (None, one, two):
        assert step(db, pipeline, project, requests=[host(state, 'gone')]) == text
    assert step(db, pipeline, requests=[host(state, 'all')]) == text
    assert activity(db, pipeline, one, requests=[host(state, 'all')]) == IDLE


def test_a_stuck_host_request_says_so_and_a_failed_one_is_shown_but_not_counted(world):
    db, _, pipeline, (one, two) = world
    conversation(db, one, 'chat')
    assert step(db, pipeline, requests=[host(stale=True)]) == 'Possibly stuck'
    agent = {'state': 'stuck', 'job': {'id': 'h1'}}  # its launcher stopped ticking
    assert step(db, pipeline, requests=[host('queued')], agent=agent) == 'Possibly stuck'
    value = activity(db, pipeline, one, requests=[host('failed', reason='The disk is full')])
    assert value['count'] == 0 and value['running'] == []
    assert [(f['title'], f['step'], f['reason'], f['since']) for f in value['failed']] == [
        ('Host agent', 'Failed', 'The disk is full', 200.0)]
    assert activity(db, pipeline, two, requests=[host('failed')]) == IDLE


def test_portfolio_exposes_activity_per_scope_and_clears(tmp_path):
    from fake_codex import FakeServer
    from fastapi.testclient import TestClient

    from ai_manager.web import create_app
    root = tmp_path / 'projects'
    root.mkdir()
    for name in ('one', 'two'):
        (root / name).mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost') as browser:
        token = (settings.data_dir / 'setup-token').read_text()
        owner = {'username': 'owner', 'password': uuid.uuid4().hex}
        assert browser.post('/api/setup', json={**owner, 'token': token}).status_code == 200
        browser.headers['X-CSRF-Token'] = browser.post('/api/login', json=owner).json()['csrf']
        one = app.state.registry.add(root / 'one')['id']
        two = app.state.registry.add(root / 'two')['id']
        assert browser.get('/api/portfolio').json()['activity'] == IDLE
        request(app.state.scheduler.pipeline, one)
        atomic(app.state.scheduler.pipeline.root / 'state.json', {'id': 'r1', 'phase': 'verifying', 'at': time.time()})
        assert browser.get('/api/portfolio', params={'project_id': one}).json()['activity']['running'][0]['step'] == 'Health check'
        assert browser.get('/api/portfolio', params={'project_id': two}).json()['activity'] == IDLE
        (app.state.scheduler.pipeline.root / 'request.json').unlink()
        assert browser.get('/api/portfolio', params={'project_id': one}).json()['activity'] == IDLE
