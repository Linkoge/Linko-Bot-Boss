"""The Tasks tab: what runs now, what starts next and why anything waits. Read-only.

Every unfinished task is listed; there is no page limit. Finished tasks are left out because the chat reports them.
The one exception is a failed task whose failure never reached the chat (see UNREPORTED): it stays listed, so nothing
fails silently. Older tasks stay in the database and are read through the manager's list_tasks, read_task and read_result.
"""
import time

from . import stages
from .core import Tasks
from .model_settings import model_display_name
from .progress import REPORT_WINDOW, activity, task_phase

UNREPORTED_DAYS = 14  # long enough to be noticed; also keeps failures from earlier releases out of the list

# A failure is reported when a manager reply delivered that very run, when Autopilot took its own step's result, or when
# ai_manager/resume.py wrote its chat line. Not reported: a queued task failed without a run (its project was removed or
# deleted), a run whose record was lost, a result whose chat no longer exists, or one whose manager reply failed.
# The owner's own cancellation needs no report.
UNREPORTED = """state='failed' AND updated_at>? AND blocker NOT LIKE 'Cancelled%'
    AND EXISTS(SELECT 1 FROM projects p WHERE p.id=tasks.project_id AND p.status!='removed')
    AND NOT EXISTS(SELECT 1 FROM executions e WHERE e.task_id=tasks.id AND e.finished_at>=tasks.updated_at
        AND (e.delivery IN ('running','delivered','autopilot') OR (e.delivery='pending' AND e.finished_at>?)))
    AND NOT EXISTS(SELECT 1 FROM events v WHERE v.task_id=tasks.id AND v.kind='task.resume_stopped'
        AND v.created_at>=tasks.updated_at)"""


def live(db, execution_id):
    """The running worker's own state; its output is the bounded tail, never the whole report."""
    return db.one("""SELECT e.id,e.model,e.effort,e.turn_id,e.started_at,history_preview(e.output) AS output,history_preview(e.error) AS error,
        (SELECT MIN(v.created_at) FROM events v WHERE v.execution_id=e.id AND v.kind IN ('worker.started','turn/started'))
        AS work_started_at FROM executions e WHERE e.id=?""", (execution_id,))


def waits_for(task, now):
    """Why the queue skips this task for now; '' when it only waits its turn (the same tests as Tasks._claim)."""
    if task['held']:
        return 'held'
    if task['start_at'] and task['start_at'] > now:
        return 'scheduled'  # in a paused project too: the card then says both
    if task['project_status'] != 'active':
        return 'project'
    if task.get('waiting_on_project') or task.get('waiting_on_stage'):
        return 'help'  # the card shows "Waiting" and the reason from `blocker`
    return 'retry' if task['retry_at'] and task['retry_at'] > now else ''


def board(db, project_id=None, now=None):
    """Task cards in display order: running, then queued in start order, then waiting ones, then scheduled ones by start
    time, then unreported failures."""
    now = now or time.time()
    rows = db.all(f"""SELECT {Tasks.CARD},stage,held,queued_at,rowid AS position,
        CASE WHEN state='queued' THEN (SELECT substr(p.description,1,70) FROM tasks p
            WHERE p.id=json_extract(tasks.parallel_with,'$[0]')) END AS partner_title,
        (SELECT status FROM projects p WHERE p.id=tasks.project_id) AS project_status,
        EXISTS(SELECT 1 FROM project_requests r WHERE (r.origin_task=tasks.id
            AND r.state NOT IN ('answer','success','failure','expired')) OR
            (r.target_task=tasks.id AND r.state='question')) AS waiting_on_project FROM tasks
        WHERE (state IN ('queued','running') OR ({UNREPORTED}))""" + (' AND project_id=?' if project_id else ''),
                  (now - UNREPORTED_DAYS * 86400, now - REPORT_WINDOW, *((project_id,) if project_id else ())))
    serial = set(db.one_by_one_projects())
    busy = {row['project_id'] for row in rows if row['state'] == 'running'}

    def order(row):
        turn = (row['queued_at'], row['position'])
        if row['state'] == 'running':
            return (0, *turn)
        if row['state'] == 'failed':
            return (7, *turn)
        if row['waiting'] == 'scheduled':
            return (6, row['start_at'], *turn)
        if not row['waiting']:  # a fast task goes first; a parallel one starts beside its project's running one
            if row['project_id'] in serial:
                return (2, *turn)
            return (1 if row['fast'] or row['parallel'] and not row['partner_title'] and row['project_id'] in busy else 2, *turn)
        return ({'retry': 3, 'help': 3, 'project': 4, 'held': 5}[row['waiting']], row['retry_at'] or 0, *turn)

    for row in rows:
        row['waiting_on_stage'] = stages.explain(db, row)
        row['waiting'] = waits_for(row, now) if row['state'] == 'queued' else ''
    rows.sort(key=order)
    lined_up = set()
    for row in rows:
        Tasks.card(row)
        row['next'] = row['state'] == 'queued' and not row['waiting'] and row['project_id'] not in lined_up
        if row['next']:
            lined_up.add(row['project_id'])
        run = live(db, row['lease_owner']) if row['state'] == 'running' and row['lease_owner'] else None
        row['execution'] = run
        if run and run['model']:
            row['model_line'] = ' · '.join(filter(None, (model_display_name(run['model']), run['effort'])))
        if row['state'] == 'running':
            row['phase'], row['phase_label'] = (
                task_phase(db, {**row, 'turn_id': run['turn_id']}) if run else ('agent', 'Starting'))
        for internal in ('stage', 'held', 'queued_at', 'position', 'waiting_on_project', 'waiting_on_stage', 'prerequisites'):
            del row[internal]
    return rows


def overview(db, pipeline, project_id=None, requests=(), agent=None, now=None):
    """(cards, activity) of the tab from one reading, so its number, lines and cards agree."""
    now = now or time.time()
    cards = board(db, project_id, now)
    current = activity(db, pipeline, cards, requests, agent, project_id, now)
    ongoing = {line['task_id'] for line in current['running']}
    # A failure still on its way into the chat is ongoing, not unreported.
    return [c for c in cards if c['state'] != 'failed' or c['id'] not in ongoing], current
