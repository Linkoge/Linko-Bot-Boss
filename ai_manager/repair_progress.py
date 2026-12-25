"""Read-only state of host repair requests, from the durable receipts under DATA/repair.

Standard library only. Every read tolerates missing, unreadable or half-written files, and nothing is ever written.
Only the state and a short plain failure reason leave this module, never commands or log content."""
import json
import re
import time
from pathlib import Path

from .emergency_repair import SECRET, redact, trim  # noqa: F401 (one definition of the redaction rules)

DEFAULT_TURN_SECONDS = 7200  # same default as scripts/emergency_repair.py
FAILED_SHOW_SECONDS = 600  # a failed request stays visible this long
STATES = {'pending': 'queued', 'running': 'running', 'waiting': 'waiting', 'succeeded': 'done', 'failed': 'failed'}


def _json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def failure_reason(receipt):
    """Why a request failed, in a few plain words; '' when the receipt only has technical output."""
    error = str(receipt.get('error') or receipt.get('result') or '').strip()
    if receipt.get('auth_expired'):
        return 'The host agent needs to sign in again.'
    if 'RESULT: FAILED' in error:  # the agent's own reason, with any quoted command left out
        reason = next(iter(error.rsplit('RESULT: FAILED', 1)[1].strip(' -:—').splitlines()), '')
        return trim(re.sub(r'`[^`]*`', '…', reason))
    if 'Repair timed out' in error or 'Repair turn timed out' in error:
        return 'It took too long and was stopped.'
    if receipt.get('failure_kind') == 'usage_limit':
        return 'The usage limit was reached.'
    if receipt.get('failure_kind') == 'throttled':
        return 'The AI provider refused more requests for now.'
    if error.startswith('Review retained effects'):
        return 'It stopped midway. Check what it changed before asking again.'
    return ''


def request_progress(root, receipt, config, now):
    turn = config.get('turn_seconds') or DEFAULT_TURN_SECONDS
    status = receipt.get('status')
    attempts = int(receipt.get('attempts') or 0)
    try:
        log_at = (Path(root) / 'runs' / receipt['id'] / f'{attempts}.jsonl').stat().st_mtime
    except OSError:
        log_at = 0
    started = receipt.get('started_at') or (receipt.get('deadline', 0) - turn if receipt.get('deadline') else 0) \
        or receipt.get('created_at') or 0
    state = STATES.get(status, 'queued')
    ended = (receipt.get('stop') or {}).get('state') if status == 'failed' else None
    if ended == 'could_not_stop':
        return {'id': receipt['id'], 'state': 'failed', 'conversation_id': receipt.get('conversation_id'),
                'started_at': receipt.get('created_at'), 'updated_at': receipt.get('updated_at'), 'stale': False,
                'reason': 'It could not be ended completely. Part of it is still running.'}
    if state == 'running' and attempts > 1:
        state = 'retrying'
    activity = max(log_at, receipt.get('updated_at') or 0, started)
    return {'id': receipt['id'], 'state': state, 'conversation_id': receipt.get('conversation_id'),
            'started_at': started or None, 'updated_at': receipt.get('updated_at'),
            'stale': state in {'running', 'retrying'} and now - activity > turn,
            'reason': failure_reason(receipt) if state == 'failed' else ''}


def host_requests(data_dir, now=None):
    """Active (and just-failed) host repair requests, oldest first; never raises on missing or partial files."""
    now = time.time() if now is None else now
    root = Path(data_dir) / 'repair'
    config = _json(root / 'installed.json') or {}
    rows = []
    try:
        paths = sorted((root / 'requests').glob('*.json'))
    except OSError:
        return rows
    for path in paths:
        receipt = _json(path)
        if not receipt or not isinstance(receipt.get('id'), str) or receipt.get('status') == 'succeeded':
            continue
        try:
            if receipt.get('status') == 'failed' and (receipt.get('stop') or {}).get('state') == 'stopped':
                continue  # the owner stopped it: not a failure
            if receipt.get('status') == 'failed' and now - (receipt.get('updated_at') or 0) > FAILED_SHOW_SECONDS:
                continue
            rows.append(request_progress(root, receipt, config, now))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(rows, key=lambda row: row['started_at'] or 0)
