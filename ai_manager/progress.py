"""One read-only answer to "what is going on?", derived from state that already exists (README.md, "Progress indicator").

activity() is the single source of the number on the Tasks tab and of the tab's "Running now" lines. One job is one
line from its start until its result is in the chat: work, checks, repair rounds, merge, deploy and hand-off are steps
of the same line. This module only reads task cards, execution rows, events and the deploy request/state/result files;
it adds no state, gate or wait. Every step ends by itself through the existing recovery paths (lease reconciliation, the
30 minute deploy withdrawal), plus the age bounds below for the steps that have no row to expire.
"""
import os
import time

from .core import REPAIR_ROUNDS, Tasks
from .pipeline import DEPLOY_WAIT, read

REPORT_WINDOW = 300  # a finished result normally reaches the chat within a minute; later it is not "in progress"
DEPLOY_MAX_AGE = DEPLOY_WAIT + 2 * 3600  # past the backup a deploy finishes or rolls back; this bounds a dead script
DEAD_SCRIPT_GRACE = 120  # a deploy state written by a process that is gone and silent this long is stale

DEPLOY_LABELS = {None: 'Deploy requested', 'testing': 'Deploying: running tests',
                 'waiting_idle': 'Deploying: waiting for idle', 'backing_up': 'Deploying: backing up',
                 'emergency_backing_up': 'Deploying: backing up', 'restarting': 'Deploying: restarting',
                 'updating': 'Deploying: updating', 'verifying': 'Health check', 'rolling_back': 'Rolling back'}
HOST_STEPS = {'queued': 'Queued', 'running': 'Working', 'retrying': 'Working', 'waiting': 'Waiting to retry'}
REPORTING = 'Reporting result'


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, TypeError, ValueError, OverflowError):
        return True
    return True


def task_phase(db, task):
    """Phase of one running task: agent, checks, repair, merge (or a pending question)."""
    rounds = task['rounds']
    repair = f'Repair round {rounds} of {REPAIR_ROUNDS}'
    if db.one("SELECT 1 FROM questions WHERE execution_id=? AND status='pending'", (task['lease_owner'],)):
        return 'question', 'Waiting for your answer'
    if task['stage'] == 'merge':
        return 'merge', 'Merging'
    last = db.one("SELECT kind FROM events WHERE execution_id=? AND kind IN ('task.check_started','task.check') "
                  'ORDER BY seq DESC LIMIT 1', (task['lease_owner'],))
    if last and last['kind'] == 'task.check_started':
        return 'checks', 'Running checks' + (f' · repair round {rounds} of {REPAIR_ROUNDS}' if rounds else '')
    if rounds:
        return 'repair', repair
    return 'agent', 'Working' if task['turn_id'] else 'Starting'


def deploy_step(db, pipeline, now):
    """(deploy request or its receipt, step) of the one deploy in progress, until its result is in the chat; else None."""
    request, result = read(pipeline.root / 'request.json'), read(pipeline.root / 'result.json')
    if request and not (result and result.get('id') == request.get('id')):
        if now - request.get('requested_at', now) > DEPLOY_MAX_AGE:
            return None
        state = read(pipeline.root / 'state.json') or {}
        if state.get('pid') and not alive(state['pid']) and now - state.get('at', now) > DEAD_SCRIPT_GRACE:
            return None
        return request, DEPLOY_LABELS.get(state.get('phase'), 'Deploying')
    if not result or not result.get('id') or now - (result.get('finished_at') or 0) > REPORT_WINDOW:
        return None
    if not db.one('SELECT 1 FROM settings WHERE key=?', ('deploy_reported:' + result['id'],)):
        return request or result, REPORTING
    # Reported, and about to go back to its task as a repair round (the same tests as Core.repair_deploy).
    if (result.get('repairable') and result.get('status') in {'failed', 'rolled_back'}
            and result.get('source') in {'auto', 'owner'}
            and db.one("SELECT 1 FROM tasks WHERE id=? AND state='done' AND workspace_branch!='' AND fast=0", (result.get('task_id'),))
            and not db.one("SELECT 1 FROM events WHERE task_id=? AND kind='task.deploy_repair' AND payload LIKE ?",
                           (result['task_id'], f'%"{result["id"]}"%'))):
        return result, 'Starting repair round'
    return None


def handing_over(db, project_id, now, deploy_end=0):
    """Tasks whose result is on its way into the chat: waiting for the manager's reply, or being answered now."""
    def expected(row):
        if row['delivery'] == 'running':  # the reply itself: running, or held while a deploy restarts the service
            reply = row['delivery_execution']
            return bool(db.one('SELECT 1 FROM executions WHERE id=? AND finished_at IS NULL', (reply,))
                        or db.one('SELECT 1 FROM settings WHERE key=?', ('chat_held:' + str(reply),)))
        if max(row['finished_at'], deploy_end) > now - REPORT_WINDOW:
            return True
        if (row['request_key'] or '').startswith('autopilot:'):
            return False  # Autopilot takes its own steps' results; the chat never will
        # The chat answers one thing at a time, so the window starts when it becomes free.
        chat = row['origin_conversation'] or (db.one('SELECT id FROM conversations WHERE context=?', (row['project_id'],))
                                              or {}).get('id')
        free = db.one("""SELECT MAX(COALESCE(finished_at,?)) AS at FROM executions
            WHERE agent_id='manager' AND conversation_id=?""", (now, chat))['at']
        return bool(free and free > now - REPORT_WINDOW)

    rows = db.all("""SELECT e.task_id,e.project_id,e.finished_at,e.delivery,e.delivery_execution,t.request_key,
        t.origin_conversation FROM executions e JOIN tasks t ON t.id=e.task_id WHERE e.delivery IN ('pending','running')
        AND e.finished_at IS NOT NULL""" + (' AND e.project_id=?' if project_id else '') + ' ORDER BY e.finished_at',
                  (project_id,) if project_id else ())
    return [row for row in rows if expected(row)]


def job(db, task_id):
    """Title and start of a job whose card may already be gone: its latest run, timed like the running card."""
    row = db.one("""SELECT substr(description,1,300) AS description,(SELECT COALESCE((SELECT MIN(v.created_at) FROM events v
        WHERE v.execution_id=e.id AND v.kind IN ('worker.started','turn/started')),e.started_at) FROM executions e
        WHERE e.task_id=tasks.id ORDER BY e.rowid DESC LIMIT 1) AS since FROM tasks WHERE id=?""", (task_id,))
    return {'title': Tasks.card(row)['title'], 'since': row['since']} if row else None


def host_lines(db, requests, agent, project_id):
    """(ongoing, failed) lines of the host agent's requests. A request belongs to its conversation's project; with an
    unknown conversation it is shown everywhere, so it is never lost."""
    ongoing, failed = [], []
    head = (agent or {}).get('job') or {}
    for row in requests:
        chat = db.one('SELECT project_id FROM conversations WHERE id=?', (row['conversation_id'],))
        if project_id and chat and chat['project_id'] != project_id:
            continue
        line = {'key': 'host-' + row['id'], 'kind': 'host', 'title': 'Host agent', 'task_id': None,
                'project_id': chat['project_id'] if chat else None}
        if row['state'] == 'failed':
            failed.append({**line, 'step': 'Failed', 'since': row['updated_at'], 'reason': row['reason']})
            continue
        stuck = row['stale'] or (head.get('id') == row['id'] and agent['state'] == 'stuck')
        ongoing.append({**line, 'step': 'Possibly stuck' if stuck else HOST_STEPS[row['state']], 'since': row['started_at']})
    return ongoing, failed


def activity(db, pipeline, cards, requests=(), agent=None, project_id=None, now=None):
    """{'count', 'queued', 'running', 'failed'} for one project or all of them, from the tab's own task cards.

    `running` has one line per ongoing job, `queued` counts the jobs in line that start by themselves, and `count` is
    their sum. A job is in one of the two, never both. `failed` lists host requests that just failed; they do not count.
    """
    now = now or time.time()
    lines = {}

    def add(task_id, step, project):
        if task_id not in lines and (found := job(db, task_id)):
            lines[task_id] = {'key': task_id, 'kind': 'task', 'step': step, 'task_id': task_id, 'project_id': project, **found}

    deploy, deploy_end = deploy_step(db, pipeline, now), 0
    if deploy:
        source, step = deploy
        project = source.get('project_id')
        if not project_id or project == project_id:
            add(source.get('task_id'), step, project)
            if source.get('task_id') not in lines:  # requested without a task
                name = db.one('SELECT name,display_name FROM projects WHERE id=?', (project,)) or {}
                plain = step.removeprefix('Deploying: ').removeprefix('Deploy ')
                lines['deploy'] = {'key': 'deploy', 'kind': 'deploy', 'task_id': None, 'deploy_id': source.get('id'), 'project_id': project,
                                   'title': ' '.join(filter(None, ('Deploy', name.get('display_name') or name.get('name')))),
                                   'step': plain[:1].upper() + plain[1:], 'since': source.get('requested_at')}
    if (last := read(pipeline.root / 'result.json')):
        deploy_end = last.get('finished_at') or 0
    for card in cards:
        if card['state'] == 'running':
            add(card['id'], card['phase_label'], card['project_id'])
        elif card['waiting'] == 'retry':
            add(card['id'], 'Waiting to retry', card['project_id'])
    for row in handing_over(db, project_id, now, deploy_end):
        add(row['task_id'], REPORTING, row['project_id'])
    ongoing, failed = host_lines(db, requests, agent, project_id)
    running = sorted([*lines.values(), *ongoing], key=lambda line: (line['since'] or now, line['key']))
    queued = sum(c['state'] == 'queued' and not c['waiting'] and c['id'] not in lines for c in cards)
    return {'count': len(running) + queued, 'queued': queued, 'running': running, 'failed': failed}
