"""Read-only status of the host agent (emergency repair): one compact state, plus a bounded summary for the manager.

Reads the launcher's files under DATA/repair (installed.json, heartbeat.json, monitor.json,
requests/*.json, runs/<id>/<attempt>.jsonl) and never writes. Tolerates missing or half-written files."""
import json
import re
import time
from pathlib import Path

from .emergency_repair import SELECTION_PROTOCOL, UPDATE_LAUNCHER
from .repair_progress import trim
from .usage_session import size
from .usage_summary import repair_attempts

HEARTBEAT_STALE_SECONDS = 600  # the launcher ticks every minute; none for this long means it is not running
ACTIVITY_STALE_SECONDS = 1200  # a running job whose log and receipt are silent this long is stuck
SUMMARY_JOBS = 5
RESULT_CHARS = 100
ERROR_CHARS = 160
AUTH_MESSAGE = 'Agent login expired - run `claude /login` (or `codex login`) as the host agent user'
AUTH_PATTERN = re.compile(
    r'(?i)(oauth token has expired|token (?:has )?expired|login (?:has )?expired|not logged in|please run /login|'
    r'run\s+`?(?:claude|codex)\s+/?login|authentication[_ ]error|invalid[ _]api[ _]key|failed to authenticate|'
    r'invalid authentication credentials|\b401\b.{0,40}unauthori[sz]ed|unauthori[sz]ed.{0,40}\b401\b)')


def looks_expired(text):
    return bool(text) and bool(AUTH_PATTERN.search(str(text)))


def _json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _mtime(path):
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return 0


def _title(row):
    text = ' '.join(str(row.get('instructions') or row.get('id') or '').split())
    return trim(text, 80)


def _stopped(row):
    return row.get('status') == 'failed' and isinstance(row.get('stop'), dict) and row['stop'].get('state') == 'stopped'


def _error(row):
    if row.get('auth_expired') or looks_expired(row.get('error')):
        return AUTH_MESSAGE
    return trim(row['error'], ERROR_CHARS) if row.get('error') else ''


def _models(row):
    details = {}
    if selection := row.get('selection'):
        details['selection'] = {k: trim(selection[k], 240 if k == 'rationale' else 128)
                                for k in ('provider', 'model', 'effort', 'rationale')}
    if attempts := row.get('execution_attempts'):
        records = []
        own = {id(attempt): usage for _, attempt, usage, _ in repair_attempts(row)}
        for attempt in attempts[-5:]:
            record = {k: trim(v, 128) if isinstance(v, str) else v for k, v in attempt.items()
                      if k in {'attempt', 'provider', 'model', 'effort', 'status', 'reported_model',
                               'usage_source', 'failure_kind', 'reset_at'}}
            if isinstance(usage := attempt.get('usage'), dict):  # only this attempt's part of a resumed session
                fresh, read, write, output = size(own.get(id(attempt)) or {})
                counts = {'input_tokens': fresh + read + write, 'uncached_input_tokens': fresh, 'cached_input_tokens': read,
                          'cache_creation_input_tokens': write, 'output_tokens': output}
                record['usage'] = {k: counts[k] for k, v in usage.items() if k in counts and type(v) is int and v >= 0}
            records.append(record)
        details['last_execution'] = records[-1]
        details['execution_attempts'] = records
    for key in ('retry_at', 'reset_at'):
        if type(row.get(key)) in (int, float) and row[key] > 0:
            details[key] = row[key]
    return details


def agent_status(data_dir, now=None):
    """{'installed', 'state', 'job', 'started_at', 'heartbeat', 'last_error', 'auth_expired', 'recent'}.
    state: idle | running | waiting | stuck | login_expired | not_installed."""
    now = time.time() if now is None else now
    root = Path(data_dir) / 'repair'
    config = _json(root / 'installed.json')
    out = {'installed': bool(config), 'state': 'not_installed', 'job': None, 'started_at': None, 'heartbeat': None,
           'last_error': '', 'auth_expired': False, 'recent': []}
    if not config:
        return out
    rows = []
    for path in sorted((root / 'requests').glob('*.json')) if (root / 'requests').is_dir() else []:
        row = _json(path)
        if row and isinstance(row.get('id'), str):
            rows.append(row)
    rows.sort(key=lambda r: (r.get('created_at') or 0, r['id']))
    heartbeat = _json(root / 'heartbeat.json') or {}
    protocol, beat = heartbeat.get('selection_protocol'), heartbeat.get('at')
    if type(protocol) is int and protocol < SELECTION_PROTOCOL:
        out['launcher_update'] = UPDATE_LAUNCHER
    beat = beat if isinstance(beat, (int, float)) else 0
    active = next((r for r in rows if r.get('status') not in {'succeeded', 'failed'}), None)
    finished = [r for r in rows if r.get('status') in {'succeeded', 'failed'}]
    out['heartbeat'] = beat or None
    out['launcher_live'] = bool(beat and now - beat <= HEARTBEAT_STALE_SECONDS)
    out['recent'] = [{'id': r['id'], 'status': 'stopped by owner' if _stopped(r) else r['status'], 'title': _title(r),
                      'result': trim(r.get('result') or r.get('error') or '', RESULT_CHARS),
                      'at': r.get('updated_at'), **_models(r)} for r in reversed(finished[-SUMMARY_JOBS:])]
    failed = [r for r in finished if r['status'] == 'failed' and not _stopped(r)]
    if active:
        out['job'] = {'id': active['id'], 'title': _title(active), 'status': active.get('status'),
                      'attempt': active.get('attempts') or 0, 'provider': active.get('provider'), **_models(active)}
        out['started_at'] = active.get('started_at') or active.get('created_at')
        log = root / 'runs' / active['id'] / f"{active.get('attempts') or 0}.jsonl"
        activity = max(_mtime(log), active.get('updated_at') or 0)
        out['last_progress'] = activity or None
        out['last_error'] = _error(active)
        if active.get('status') == 'running':
            deadline = active.get('deadline')
            out['progress_stale'] = now - activity > ACTIVITY_STALE_SECONDS
            overdue = now >= deadline if type(deadline) in (int, float) else out['progress_stale']
            out['state'] = 'stuck' if overdue else 'running'
        else:
            out['state'] = 'waiting'
        if not out['launcher_live']:
            out['state'] = 'stuck'
            out['last_error'] = out['last_error'] or 'Host agent launcher has not ticked for ' \
                f'{int((now - beat) // 60) if beat else "many"} min (is the repair timer running?)'
    else:
        out['state'] = 'idle'
    last_failed = failed[-1] if failed else None
    if not out['last_error'] and last_failed:
        out['last_error'] = _error(last_failed)
    if not active and out['last_error'] != AUTH_MESSAGE and (blocked := (_json(root / 'monitor.json') or {}).get('blocked')):
        out['last_error'] = 'Watchdog could not request a repair: ' + trim(str(blocked), ERROR_CHARS)
    out['auth_expired'] = out['last_error'] == AUTH_MESSAGE
    if out['auth_expired'] and not (active and active.get('status') == 'running' and out['state'] == 'running'):
        out['state'] = 'login_expired'
    return out


def compact_summary(data_dir, now=None):
    """Bounded text-friendly summary for the manager's repair_status: state, current job, last 5 jobs, last error."""
    status = agent_status(data_dir, now)
    job = status['job']
    metadata = ('selection', 'last_execution', 'execution_attempts', 'retry_at', 'reset_at')
    return {'state': status['state'], 'current_job': ({k: job[k] for k in ('id', 'title', 'status', 'attempt', *metadata) if k in job}
                                                       if job else None),
            'started_at': status['started_at'], 'last_heartbeat': status['heartbeat'],
            'launcher_live': status.get('launcher_live', False), 'last_progress': status.get('last_progress'),
            'progress_stale': status.get('progress_stale', False),
            'last_error': status['last_error'],
            **({'launcher_update': status['launcher_update']} if 'launcher_update' in status else {}),
            'last_jobs': [{k: r[k] for k in ('id', 'status', 'title', 'result', *metadata) if k in r} for r in status['recent']]}
