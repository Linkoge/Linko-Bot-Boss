"""Which approval cards the chat page gets, closing them, and that an approved card never stays `running`."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from ai_manager import admin_api, cards, host_helper, sensitive
from ai_manager.browser_agent import Browser
from ai_manager.db import Database


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / 'test.db')


def put(db, prefix, card_id, status, ended=None, **extra):
    card = {'id': card_id, 'status': status, 'created_at': ended or time.time(), 'conversation_id': 'c', **extra}
    if ended:
        card['finished_at'] = ended
    db.run('INSERT INTO settings(key,value) VALUES(?,?)', (prefix + card_id, json.dumps(card)))
    return card


def test_failures_stay_until_closed_and_old_ones_do_not_come_back(db):
    now = time.time()
    cards.start(db)
    shown = [put(db, 'host_action:', *row) for row in (
        ('waiting', 'pending', now - 9e6), ('fresh', 'done', now - 60), ('declined', 'declined', now - 60))]
    gone = [put(db, 'host_action:', 'ancient', 'failed', now - 9e6)]
    assert [c['id'] for c in cards.on_page(db, gone + shown)] == ['waiting', 'fresh', 'declined']
    assert [c['id'] for c in cards.on_page(db, shown + [{**shown[1], 'id': n} for n in range(20)])] == ['waiting', *range(20)]
    db.set_setting(cards.SINCE, now - 90000)  # the update was a day ago
    cards.start(db)  # a later start keeps that moment
    kept = [put(db, 'host_action:', status, status, now - 80000) for status in cards.ATTENTION]
    assert cards.on_page(db, gone + kept) == kept
    assert cards.hide(db, 'failed', 'failed') == {'id': 'failed', 'hidden': True}
    assert [c['id'] for c in cards.on_page(db, kept)] == ['refused', 'partial', 'unknown']
    assert db.one("SELECT 1 FROM settings WHERE key='host_action:failed'")  # only hidden
    for status in ('pending', 'running', None):
        with pytest.raises(ValueError):
            cards.hide(db, 'waiting', status)


def test_trimming_drops_finished_business_first(db):
    rows = [{'id': n, 'status': s} for n, s in enumerate(('failed', 'pending', 'done', 'declined', 'done'))]
    assert [c['id'] for c in cards.surplus(rows, 3)] == [2, 3]
    assert [c['id'] for c in cards.surplus(rows, 0)] == [2, 3, 4, 0]
    assert cards.surplus(rows, 9) == []


def test_a_restart_ends_cards_left_running_but_not_those_of_the_root_service(db):
    for prefix in cards.PREFIXES:
        put(db, prefix, prefix + 'cut', 'running')
        put(db, prefix, prefix + 'waits', 'pending')
    put(db, 'machine_action:', 'note', 'pending', categories=['lesson'])
    put(db, 'admin_action:', 'plan', 'running', plan_id='p1')
    cards.start(db)
    found = {c['id']: c for prefix in cards.PREFIXES for c in admin_api.Admin(db)._rows(prefix)}
    for prefix in cards.PREFIXES:
        assert found[prefix + 'cut']['status'] == 'unknown' and 'Look before repeating' in found[prefix + 'cut']['error']
        # a repair of the host needs no approval, so an old card for one is over
        assert found[prefix + 'waits']['status'] == ('expired' if prefix == 'host_action:' else 'pending')
    assert found['note']['status'] == 'expired' and 'Ask for it in the chat' in found['note']['error']
    assert found['plan']['status'] == 'running'


def test_an_unexpected_error_never_leaves_an_approved_card_running(db, monkeypatch):
    def broken(*args):
        raise RuntimeError('odd answer')
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c','all',1)")
    for caller in (broken, lambda *a: None):
        assert host_helper.HostHelper(db, caller).run('restore_git_owner', {}, 'c')['status'] == 'unknown'
    monkeypatch.setattr(admin_api, 'require_main', lambda: None)
    put(db, 'admin_action:', 'a', 'pending', op='github_protect_branch', args={})
    admin = admin_api.Admin(db, SimpleNamespace(env={}))
    monkeypatch.setattr(admin, '_apply', broken)
    assert admin.decide('a', True)['status'] == 'unknown'
    put(db, 'machine_action:', 'b', 'pending', tool='browser_open', args={'url': 'https://example.com'})
    browser = Browser(db)

    async def send(*args, **kwargs):
        broken()
    monkeypatch.setattr(browser, 'send', send)
    assert asyncio.run(browser.decide('b', True))['status'] == 'unknown'
    assert [c['status'] for c in sensitive.MachineActions(db).list()] == ['unknown']
