"""Read-only host repair progress: receipts + run logs under a temp DATA dir."""
import json
import os
import time

import pytest

from ai_manager.repair_progress import host_requests, redact, trim

NOW = 1_000_000.0


def setup(tmp_path, receipt, log=None, config=None):
    root = tmp_path / 'repair'
    (root / 'requests').mkdir(parents=True)
    if config is not None:
        (root / 'installed.json').write_text(json.dumps(config))
    receipt = {'id': 'r1', 'status': 'running', 'attempts': 1, 'provider': 'codex', 'conversation_id': 'c1',
               'created_at': NOW - 800, 'started_at': NOW - 720, 'deadline': NOW + 6000, 'updated_at': NOW - 700,
               **receipt}
    (root / 'requests' / 'r1.json').write_text(json.dumps(receipt))
    if log is not None:
        run = root / 'runs' / 'r1'
        run.mkdir(parents=True)
        path = run / f"{receipt['attempts']}.jsonl"
        path.write_text(log)
        os.utime(path, (NOW - 30, NOW - 30))
    return tmp_path


def one(tmp_path, now=NOW):
    rows = host_requests(tmp_path, now)
    assert len(rows) == 1
    return rows[0]


def test_running_state_never_carries_commands_or_attempts(tmp_path):
    setup(tmp_path, {'instructions': 'apt-get install qemu', 'attempts': 1, 'model': 'gpt'}, 'command: rm -rf /srv\n')
    assert one(tmp_path) == {'id': 'r1', 'state': 'running', 'conversation_id': 'c1', 'started_at': NOW - 720,
                             'updated_at': NOW - 700, 'stale': False, 'reason': ''}


def test_retrying_waiting_queued_failed_and_a_success_is_gone_at_once(tmp_path):
    for status, attempts, state in [('running', 2, 'retrying'), ('waiting', 1, 'waiting'), ('pending', 0, 'queued'),
                                    ('failed', 1, 'failed')]:
        directory = tmp_path / status
        setup(directory, {'status': status, 'attempts': attempts, 'updated_at': NOW - 5}, 'log')
        assert one(directory)['state'] == state
    setup(tmp_path, {'status': 'succeeded', 'updated_at': NOW})
    assert host_requests(tmp_path, NOW) == []


def test_failed_requests_disappear_after_ten_minutes(tmp_path):
    setup(tmp_path, {'status': 'failed', 'updated_at': NOW - 599})
    assert one(tmp_path)['state'] == 'failed'
    assert host_requests(tmp_path, NOW + 2) == []


@pytest.mark.parametrize('receipt,reason', [
    ({'error': 'Ran it.\nRESULT: FAILED - the disk is full\nmore'}, 'the disk is full'),
    ({'error': 'RESULT: FAILED - could not run `sudo rm -rf /srv/x`'}, 'could not run …'),
    ({'error': 'Agent login expired - run: sudo claude', 'auth_expired': True}, 'The host agent needs to sign in again.'),
    ({'error': 'Claude usage limit reached', 'failure_kind': 'usage_limit'}, 'The usage limit was reached.'),
    ({'error': 'Repair turn timed out', 'failure_kind': 'other'}, 'It took too long and was stopped.'),
    ({'error': 'Review retained effects before submitting a new host request. x'},
     'It stopped midway. Check what it changed before asking again.'),
    ({'error': "Command '['sudo', 'rm']' returned non-zero exit status 1"}, ''), ({}, '')])
def test_a_failure_has_a_short_plain_reason_or_none(tmp_path, receipt, reason):
    setup(tmp_path, {'status': 'failed', 'updated_at': NOW, **receipt})
    assert one(tmp_path)['reason'] == reason


def test_redaction_of_env_and_key_shaped_values(tmp_path):
    key = 'sk-' + 'ab12' * 8
    token = 'ghp_' + 'Zx9' * 8
    assert key not in redact(f'curl with {key}') and token not in redact(token)
    long = ''.join(['a1'] * 20)
    assert redact(f'export API_TOKEN={key} && run') == 'export API_TOKEN=*** && run'
    assert long not in redact('id ' + long) and 'Bearer abcdefghij1234' not in redact('Bearer abcdefghij1234')
    setup(tmp_path, {'status': 'failed', 'updated_at': NOW,
                     'error': f'RESULT: FAILED - OPENAI_API_KEY={key} codex login --token {token} ' + 'y ' * 500})
    reason = one(tmp_path)['reason']
    assert key not in reason and token not in reason and 'OPENAI_API_KEY=***' in reason and len(reason) <= 120


def test_missing_and_partial_files_are_tolerated(tmp_path):
    assert host_requests(tmp_path / 'nothing', NOW) == []
    setup(tmp_path, {}, '{"type": "ite')
    (tmp_path / 'repair/requests/bad.json').write_text('{"id": "x", "stat')
    (tmp_path / 'repair/requests/list.json').write_text('[1]')
    (tmp_path / 'repair/installed.json').write_text('{broken')
    assert [r['id'] for r in host_requests(tmp_path, NOW)] == ['r1']
    (tmp_path / 'repair/runs/r1/1.jsonl').unlink()
    assert one(tmp_path)['state'] == 'running'


def test_stale_request_is_flagged(tmp_path):
    setup(tmp_path, {'updated_at': NOW - 400}, 'log', {'turn_seconds': 600})
    assert not one(tmp_path)['stale']
    row = one(tmp_path, NOW + 700)
    assert row['stale'] and row['state'] == 'running'
    waiting = tmp_path / 'w'
    setup(waiting, {'status': 'waiting', 'updated_at': NOW - 4000}, config={'turn_seconds': 600})
    assert not one(waiting)['stale']


def test_portfolio_reports_host_requests_and_restricted_hides_them(tmp_path):
    from test_restricted import instance, sign_in

    from fastapi.testclient import TestClient
    for restricted in (False, True):
        settings, app = instance(tmp_path, 'r' if restricted else 'm', restricted)
        now = time.time()
        setup(settings.data_dir, {'started_at': now - 60, 'updated_at': now, 'created_at': now - 60,
                                  'deadline': now + 600}, 'command: ls')
        with TestClient(app, base_url='http://localhost') as browser:
            sign_in(browser, settings)
            page = browser.get('/api/portfolio').json()
        rows = page['activity']['running']
        assert page['activity']['count'] == len(rows) == (0 if restricted else 1) and 'command: ls' not in json.dumps(page)
        if not restricted:
            assert (rows[0]['title'], rows[0]['step'], rows[0]['since']) == ('Host agent', 'Working', now - 60)
