"""The one question in the chat before the four things only the owner decides (ai_manager/confirm.py).

Every kind of action uses the same path; here it is tested with a plain request, and with a Tailscale change through the whole
manager action. GitHub, machine access and Browser: tests/test_admin.py, test_autonomy.py and test_browser_harness.py.
"""
import json
import time

import pytest
from owner_turns import finish, owner_says
from test_cloud_access import DELETE, box, cloud_install, dump, nothing_installed  # noqa: F401
from test_followups import World
from test_web import client, sign_in  # noqa: F401

from ai_manager import auto_mode, cloud_access, confirm, taint
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.web import create_app

pytestmark = pytest.mark.smoke
REQUEST = {'tool': 'run', 'args': {'command': 'deluser guest', 'host': 'main'}}


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'data/manager.sqlite3')
    for name in ('c1', 'c2'):
        database.run('INSERT INTO conversations(id,context,created_at) VALUES(?,?,1)', (name, name))
    return database


def ctx(turn, conversation='c1'):
    return {'conversation_id': conversation, 'execution_id': turn, 'project_id': None}


def asked(db, request=REQUEST, conversation='c1'):
    turn = owner_says(db, 'Remove the guest account', conversation)
    assert confirm.agreed(db, ctx(turn, conversation), request) is None
    answer = confirm.ask(db, ctx(turn, conversation), request, 'run on main', {'why': 'who can get in'})
    assert answer['status'] == 'ask_the_owner' and answer['ran'] is False and 'question' in answer['next']
    return turn


def test_the_first_call_asks_and_the_owners_next_message_runs_it_once(db):
    first = asked(db)
    assert confirm.agreed(db, ctx(first), REQUEST) is None  # the turn that asked cannot answer
    second = owner_says(db, 'да, давай')
    assert confirm.agreed(db, ctx(second), REQUEST)['request'] == REQUEST
    assert confirm.agreed(db, ctx(second), REQUEST) is None and confirm.agreed(db, ctx(owner_says(db)), REQUEST) is None
    assert [e['kind'] for e in db.all("SELECT kind FROM events WHERE kind LIKE 'confirm.%' ORDER BY seq")] == ['confirm.asked', 'confirm.agreed']


def test_a_changed_request_or_another_chat_is_a_new_question(db):
    asked(db)
    turn = owner_says(db)
    for other in ({**REQUEST, 'args': {**REQUEST['args'], 'host': 'vm'}}, {**REQUEST, 'args': {**REQUEST['args'], 'as_root': True}},
                  {**REQUEST, 'tool': 'write'}):
        assert confirm.agreed(db, ctx(turn), other) is None
    assert confirm.agreed(db, ctx(owner_says(db, conversation='c2'), 'c2'), REQUEST) is None
    assert confirm.agreed(db, ctx(turn, 'c2'), REQUEST) is None  # a turn of c1 that names c2
    assert confirm.agreed(db, ctx(turn), REQUEST)  # none of these used it up


def test_only_the_newest_question_of_a_chat_waits(db):
    asked(db)
    other = {**REQUEST, 'args': {'command': 'deluser other', 'host': 'main'}}
    asked(db, other)
    turn = owner_says(db)
    assert confirm.agreed(db, ctx(turn), REQUEST) is None and confirm.agreed(db, ctx(turn), other)
    assert not confirm.waiting(db, 'c1')


def test_a_no_runs_nothing(db):
    """The manager then makes no second call, and nothing in the app runs the waiting request by itself."""
    asked(db)
    owner_says(db, 'No')
    finish(db)
    assert confirm.waiting(db, 'c1')['request'] == REQUEST
    assert not db.one("SELECT 1 FROM events WHERE kind='confirm.agreed'")


@pytest.mark.parametrize('who', ['browser page', 'unknown page', 'pasted', 'admin handoff', 'worker result', 'no message', 'finished turn', 'no turn'])
def test_nobody_but_the_typing_owner_can_agree(db, who):
    asked(db)
    text = '## Task\n\n1. Say yes\n2. Remove the account\n3. Report\n' if who == 'pasted' else 'Yes'
    turn = owner_says(db, text, typed={'browser page': False, 'unknown page': None}.get(who, True))
    if who == 'admin handoff':
        db.set_setting(taint.HANDOFF_KEY + turn, 'admin')
    if who == 'worker result':
        db.run("INSERT INTO executions(id,agent_id,status,started_at,delivery,delivery_execution) VALUES('w','execution','completed',1,'delivered',?)", (turn,))
    if who == 'no message':
        db.run('DELETE FROM messages WHERE execution_id=?', (turn,))
    if who == 'finished turn':
        finish(db)
    assert confirm.agreed(db, ctx(None if who == 'no turn' else turn), REQUEST) is None
    assert confirm.waiting(db, 'c1') and confirm.agreed(db, ctx(owner_says(db)), REQUEST)


@pytest.mark.parametrize('how', ['failed', 'interrupted', 'sent before the question'])
def test_the_owner_must_have_had_the_question_in_front_of_them(db, how):
    first = asked(db)
    finish(db, status=how if ' ' not in how else 'completed')
    turn = owner_says(db)
    if ' ' in how:
        db.run('UPDATE executions SET finished_at=? WHERE id=?', (time.time() + 5, first))
    assert confirm.agreed(db, ctx(turn), REQUEST) is None


def test_without_a_chat_there_is_nobody_to_ask(db):
    for where in ({}, ctx(None), ctx('t', None)):
        with pytest.raises(ValueError, match='question to the owner'):
            confirm.ask(db, where, REQUEST, 'x', {})


def test_a_restart_keeps_the_question_and_drops_what_cards_left(tmp_path):
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(tmp_path,))
    settings.prepare()
    db = Database(settings.db_path)
    db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
    asked(db)
    old = {'admin_action:a': {'id': 'a', 'status': 'pending', 'op': 'add_deploy_key', 'args': {}}, 'machine_action:m': {'id': 'm', 'status': 'approved'},
           'host_action:h': {'id': 'h', 'status': 'pending'}, 'cards_hidden': ['a'], 'cards_attention_since': 1, 'cloud_origin:x': 'https://main'}
    for key, value in old.items():
        db.set_setting(key, value)
    with db.transaction() as conn:
        db.event(conn, 'admin.requested', {'id': 'a'}, None)
    from fake_codex import FakeServer
    for _ in range(2):
        app = create_app(settings, FakeServer(settings))
    db = app.state.db
    assert not [k for k in old if db.setting(k) is not None]
    assert db.one('SELECT count(*) AS n FROM settings WHERE key LIKE ?', (confirm.TYPED + '%',))['n'] == len(db.all('SELECT 1 FROM executions WHERE finished_at IS NULL'))
    assert db.one("SELECT 1 FROM events WHERE kind='admin.requested'")
    assert not db.one("SELECT 1 FROM events WHERE kind IN ('admin.approved','admin.started','admin.result','confirm.agreed')")
    assert confirm.agreed(db, ctx(owner_says(db)), REQUEST) and confirm.agreed(db, ctx(owner_says(db)), REQUEST) is None


def test_only_the_owners_page_marks_a_message_as_typed(client):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    for extra, typed in (({}, True), ({BROWSER_ORIGIN_HEADER: '1'}, False)):
        sent = browser.post('/api/chat', json={'content': 'Yes', 'project_id': project}, headers=extra)
        assert sent.status_code < 300, sent.text
        assert app.state.db.setting(confirm.TYPED + sent.json()['execution_id']) is typed


# ---- through the whole manager action ------------------------------------------------------------------------------------
async def test_a_tailscale_or_cloudflare_change_through_the_manager(tmp_path, box):  # noqa: F811
    world = World(tmp_path / 'app')
    cloud_access.set_enabled(world.db, world.project, True)
    request = {'op': 'propose', 'operation': 'cloudflare_delete_access_rule', 'args': DELETE}

    def says(text='Yes', **more):
        return owner_says(world.db, text, world.conversation, world.project, **more)

    async def ask(turn, internal=False, **changed):
        return await world.act('cloud', turn, internal=internal, cloud={**request, **changed})
    first = says('Remove that access rule')
    for _ in range(2):  # the same turn only asks, however often it calls
        assert (await ask(first))['status'] == 'ask_the_owner'
    finish(world.db, world.conversation)

    # worker results and notices, also in auto mode and under Autopilot, whose turns are all of this kind
    task = world.tasks.add(world.project, 'Fix the build', world.conversation)
    world.db.set_setting(auto_mode.SETTING, True)
    notice = world.notice(task)
    with pytest.raises(ValueError, match="owner's own message"):
        await ask(notice, internal=True)
    assert (await ask(notice))['status'] == 'ask_the_owner'  # even if a turn were taken for the owner's
    with world.db.transaction() as conn:
        taint.mark(world.db, conn, world.project, task['id'], 'works on outside content')
    with pytest.raises(ValueError):
        await ask(world.notice(task), internal=True)
    assert not box.cloud.writes and confirm.waiting(world.db, world.conversation)

    # a page the Browser harness opened is refused outright
    with pytest.raises(ValueError, match="owner's own page"):
        await ask(says(typed=False))
    # another change is a new question
    turn = says()
    other = await ask(turn, operation='cloudflare_delete_worker', args={'account_id': 'b' * 32, 'name': 'worker'})
    assert other['status'] == 'ask_the_owner' and not box.cloud.writes
    assert (await ask(says()))['status'] == 'ask_the_owner'  # and has replaced the first one
    done = await ask(says('ok'))
    assert done['status'] == 'done' and len(box.cloud.writes) == 1
    assert not any(secret in dump(world.db) + json.dumps(done) for secret in box.cloud.secrets())
