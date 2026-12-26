"""Risk cards (ai_manager/risk.py), the one-way Admin → Browser handoff and where Admin memory and Browser lessons go."""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from test_admin import BRANCH, KEY, OPEN_BRANCH, ZONE, apis  # noqa: F401  (apis is a fixture: the fake GitHub)
from test_browser_harness import facts, with_opus
from test_followups import World
from test_harness import Threads

from ai_manager import admin_api, browser_agent, browser_driver, harness, instance_sync, risk, sensitive, taint
from ai_manager.claude_host import Host, scrubbed_env
from ai_manager.db import Database

ROOT = Path(__file__).resolve().parents[1]
CLOSED = {'acls': [{'action': 'accept', 'src': ['tag:ci'], 'dst': ['tag:server:22']}],
          'hosts': {'adminx': '100.64.0.9'}}
OPENED = {**CLOSED, 'acls': [*CLOSED['acls'], {'action': 'accept', 'src': ['*'], 'dst': ['tag:server:5432']}]}


@pytest.fixture(autouse=True)
def main_machine(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'main')
    (tmp_path / 'home').mkdir()
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(browser_agent, 'user_exists', lambda *a: False)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'data' / 'risk.sqlite3')
    database.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','global',1)")
    return database


def say(db, number, content, role='user', conversation='c1'):
    db.run('INSERT INTO messages VALUES(?,?,?,?,?,?,?)',
           (f'm{number}', conversation, role, content, 'completed', f'e{number}', number))


# ---- the risk card ----------------------------------------------------------------------------------------------------
def test_a_weakening_change_gets_a_risk_card_with_a_narrower_way_and_a_read_gets_none(db, apis):
    admin = admin_api.Admin(db)
    args = {'owner': 'acme', 'repo': 'site', 'title': 'ci', 'key': KEY}
    admin.read('github_deploy_keys', {'owner': 'acme', 'repo': 'site'})
    assert admin.list() == []
    card = admin.propose('github_add_deploy_key', {**args, 'read_only': False}, 'c1')
    assert card['status'] == 'pending' and apis.keys == [] and 'narrower' not in card
    assert 'PUSH' in card['risk']['drawback'] and card['risk']['can_narrow'] and 'read-only' in card['risk']['alternative']
    narrowed = admin.narrow(card['id'])
    assert admin.list()[0]['status'] == 'declined' and apis.keys == []
    assert narrowed['args']['read_only'] is True and not narrowed['risk']['can_narrow']
    assert admin.decide(narrowed['id'], True)['status'] == 'done' and apis.keys[0]['read_only'] is True
    with pytest.raises(admin_api.Refused, match='no narrower'):
        admin.narrow(narrowed['id'])


def test_a_port_opening_policy_names_the_port_and_a_narrower_source():
    found = risk.admin('tailscale_set_acl', {'policy': OPENED}, {'policy': CLOSED})
    assert 'port 5432' in found['drawback'] and 'only from adminx' in found['alternative']
    assert found['narrower']['policy']['acls'][-1]['src'] == ['adminx']
    assert risk.admin('tailscale_set_acl', found['narrower'], {'policy': CLOSED})['narrower'] is None


@pytest.mark.parametrize('new', [
    {'acls': [{'action': 'accept', 'src': ['*'], 'dst': ['tag:server:22']}]},
    {'acls': [{'action': 'accept', 'src': ['tag:ci'], 'dst': ['tag:server:*']}]},
    {},  # no acls section at all: Tailscale allows everything
    {**CLOSED, 'nodeAttrs': [{'target': ['autogroup:member'], 'attr': ['funnel']}]},
    {**CLOSED, 'grants': [{'src': ['autogroup:member'], 'dst': ['tag:db'], 'ip': ['tcp:5432']}]},
    {**CLOSED, 'ssh': [{'action': 'accept', 'src': ['autogroup:member'], 'dst': ['tag:server'], 'users': ['root']}]},
    {**CLOSED, 'hosts': {'adminx': '100.64.0.0/10'}},
])
def test_weaker_policies_are_flagged(new):
    assert risk.admin('tailscale_set_acl', {'policy': new}, {'policy': CLOSED})


@pytest.mark.parametrize('new', [
    {**CLOSED, 'acls': []},
    {**CLOSED, 'tagOwners': {'tag:new': []}},
    {**CLOSED, 'tests': [{'src': 'tag:ci', 'accept': ['tag:server:22']}]},
])
def test_tightening_or_harmless_policy_changes_are_not(new):
    assert risk.admin('tailscale_set_acl', {'policy': new}, {'policy': CLOSED}) is None


def test_other_admin_changes_are_classified_from_the_concrete_action(db, apis):
    admin = admin_api.Admin(db)
    assert admin.propose('github_protect_branch', {'owner': 'acme', 'repo': 'site', 'branch': 'main'},
                         'c1')['risk'] is None
    rule = {'zone_id': ZONE, 'description': 'old', 'expression': 'ip.src eq 1.2.3.4', 'action': 'block',
            'enabled': True}
    assert risk.admin('cloudflare_add_rule', rule, {}) is None
    off = risk.admin('cloudflare_update_rule', {**rule, 'enabled': False}, {'rule': rule})
    assert 'Weakens your firewall' in off['drawback'] and off['narrower']['action'] == 'managed_challenge'


def test_first_unrelated_and_pasted_requests_are_called_out(db, apis):
    say(db, 1, 'Open the database port on the server for everyone')
    assert risk.request_warnings(db, 'e1') == [risk.FIRST]
    say(db, 2, 'The server database needs a port for backups', 'assistant')
    say(db, 3, 'Then open that database port')
    say(db, 4, 'yes do it')
    assert risk.request_warnings(db, 'e3') == [] == risk.request_warnings(db, 'e4')
    say(db, 5, 'Publish my holiday photos gallery somewhere')
    assert risk.request_warnings(db, 'e5') == [risk.UNRELATED]
    say(db, 6, '## Fix the server database\n\n1. Open the port\n2. Allow all sources\n3. Restart\n' + 'detail ' * 80)
    assert risk.request_warnings(db, 'e6') == [risk.PASTED]
    request = {'admin': {'op': 'propose', 'name': 'github_add_deploy_key', 'args': {
        'owner': 'acme', 'repo': 'site', 'title': 'ci', 'key': KEY, 'read_only': False}}}
    card = asyncio.run(admin_api.manager_action(db, request, 'c1', False, 'e6'))
    assert card['risk']['warnings'] == [risk.PASTED]


def test_browser_controls_that_weaken_security_always_ask_and_ordinary_ones_never_do():
    for name in ('Generate new token', 'Disable two-factor authentication', 'Make public', 'Invite member'):
        assert risk.browser('click', facts(name=name)), name
    assert risk.browser('fill', facts(tag='textarea'), value='allow 0.0.0.0/0')
    for name in ('Next', 'SSH keys', 'Show details', 'Save draft', 'Delete photo', 'Search'):
        assert risk.browser('click', facts(name=name)) is None, name
    assert risk.browser('fill', facts(tag='input'), value='weekly report') is None


async def test_a_risky_browser_click_waits_with_its_drawback(tmp_path, db):
    browser, sent = browser_agent.Browser(db), []
    say(db, 1, 'Make a token for the backup job')

    async def send(op, **values):
        sent.append(op)
        return {'url': 'https://a.test/x', 'facts': facts(tag='a', href='https://a.test/new', name='New API token')}

    browser.send = send
    waiting = await browser.call('browser_click', {'ref': 'e1'},
                                 {'conversation_id': 'c1', 'execution_id': 'e1', 'internal': False})
    assert waiting['untrusted_data']['status'] == 'waiting_for_owner' and sent == ['inspect']
    card = sensitive.MachineActions(db).list('c1')[0]
    assert 'key or token' in card['risk']['drawback'] and card['risk']['warnings'] == [risk.FIRST]


# ---- Admin → Browser, one way ----------------------------------------------------------------------------------------
async def test_admin_hands_a_job_to_browser_and_never_receives_anything_of_it(tmp_path, apis):
    world = World(tmp_path)
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.action_handler = world.scheduler.manager_action
    harness.save(world.db, world.project, {'manager': 'admin'})

    async def settle():
        while world.chat.jobs:
            await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)

    admin_chat = world.chat.conversation(world.project)['id']
    handover = {'op': 'browser', 'job': 'Read the device list on login.tailscale.com'}
    params = {'tool': 'manager_action', 'arguments': {'action': 'admin', 'admin': handover},
              'conversation_id': admin_chat, 'harness': 'admin', 'autonomy': 'ask'}
    with pytest.raises(ValueError, match='No Browser chat'):
        await world.scheduler.manager_action(world.project, params)
    with pytest.raises(ValueError, match="owner's own message"):
        await world.scheduler.manager_action(world.project, {**params, 'internal': True})
    harness.save(world.db, None, {'manager': 'browser'})
    sent = await world.scheduler.manager_action(world.project, params)
    # The owner switches that chat away before the turn runs: the job still runs only as Browser.
    harness.save(world.db, None, {'manager': 'zero'})
    assert sent['sent'] and set(sent) == {'sent', 'chat', 'note'}
    await settle()
    instructions, tools, _ = server.threads[-1]
    assert tools == browser_agent.tools()
    row = world.db.one("SELECT * FROM executions WHERE agent_id='manager' ORDER BY rowid DESC LIMIT 1")
    assert row['status'] == 'completed' and row['conversation_id'] != admin_chat and taint.turn_untrusted(
        world.db, row['id'])
    secret = 'BROWSER-SAW-this-device'
    world.db.run("UPDATE messages SET content=? WHERE execution_id=? AND role='assistant'", (secret, row['id']))
    shown = world.chat.history(None)['messages']
    assert shown[-1]['content'] == secret and shown[-1]['untrusted'] and 'handed over by Admin' in shown[0]['content']
    assert world.chat.compactor.transcript(row['conversation_id']) == []

    # Another manager in that chat sees the job as not the owner's words and the reply as untrusted.
    await world.chat.submit(None, 'What was that?')
    await settle()
    history = json.loads(server.prompts[-1])['conversation_history']
    assert history[0]['content'] == taint.HANDOFF_OMITTED and history[0]['trust'] == 'UNTRUSTED'

    # Admin: not in its prompt, its history search or its history reads, even from the Browser chat itself.
    for scope in (world.project, None):
        harness.save(world.db, scope, {'manager': 'admin'})
        await world.chat.submit(scope, 'Anything new?')
        await settle()
        assert secret not in server.prompts[-1] and 'handed over' not in server.prompts[-1]
    base = {'tool': 'manager_action', 'conversation_id': admin_chat, 'harness': 'admin', 'autonomy': 'ask'}
    reply = world.db.one("SELECT id FROM messages WHERE content=?", (secret,))['id']

    async def read(action, **args):
        return await world.scheduler.manager_action(None, {**base, 'arguments': {'action': action, **args}})

    listed = await read('list_history', query=secret)
    assert listed['conversations'] == []
    page = await read('read_history', conversation_id=row['conversation_id'])
    assert secret not in json.dumps(page) and 'handed over' not in json.dumps(page)
    with pytest.raises(ValueError, match='Unknown message'):
        await read('read_history', conversation_id=row['conversation_id'], message_id=reply)
    harness.save(world.db, world.project, {'manager': 'browser'})
    for action in ('read_memory', 'list_memory'):  # nor the memory of a chat that is a Browser chat
        with pytest.raises(ValueError, match='Admin never reads it'):
            await read(action, project_id=world.project, path='chat_memory')
    for action in ('read_result', 'read_task', 'list_tasks', 'delegate'):
        with pytest.raises(ValueError, match='not enabled by the Admin harness'):
            await read(action)


async def test_an_admin_turn_gets_no_machine_tools_or_file_reading(tmp_path, apis):
    class Machine:
        def tools(self):
            return [{'name': 'machine_shell', 'inputSchema': {}}]

    world = World(tmp_path)
    world.chat.server = server = with_opus(Threads(world.settings))
    world.chat.autonomy = Machine()
    harness.save(world.db, world.project, {'manager': 'admin'})
    await world.chat.submit(world.project, 'Show my tailnet')
    await asyncio.wait_for(asyncio.gather(*list(world.chat.jobs.values())), 5)
    tools = server.threads[-1][1]
    assert [t['name'] for t in tools] == ['manager_action']
    thread = {'id': 't', 'session': False, 'instructions': 'x', 'model': harness.OPUS, 'native': False, 'tools': tools}
    args = Host(tmp_path, 'claude', native=False).turn_args(thread, {})
    assert args[args.index('--tools') + 1] == '' and 'Read' not in args and '--setting-sources=' in args
    assert scrubbed_env()['CLAUDE_CODE_DISABLE_AUTO_MEMORY'] == '1'


# ---- memory and lessons ----------------------------------------------------------------------------------------------
async def test_a_browser_lesson_is_saved_at_once(tmp_path, db):
    box = tmp_path / 'box'
    browser_agent.save_settings(db, {'folder': str(box)})
    browser = browser_agent.Browser(db)
    ctx = {'conversation_id': 'c1', 'internal': False}
    saved = await browser.call('browser_lesson', {'text': 'The keys page\nis under Settings'}, ctx)
    assert saved['untrusted_data'] == {'saved': 'lessons.md'} and not sensitive.MachineActions(db).list()
    assert db.one("SELECT count(*) AS n FROM events WHERE kind='browser.tool'")['n'] == 1
    with pytest.raises(browser_driver.Refused, match="owner's own message"):
        await browser.call('browser_lesson', {'text': 'x'}, {**ctx, 'internal': True})
    assert (box / 'lessons.md').read_text().endswith(': The keys page is under Settings\n')
    # No download takes the name, and a link in its place is not followed.
    (box / 'lessons.md').unlink()
    assert browser_driver.free_name(str(box), 'Lessons.MD').name == 'downloaded-Lessons.MD'
    (box / 'lessons.md').symlink_to(tmp_path / 'elsewhere')
    with pytest.raises(browser_driver.Refused):
        browser_agent.save_lesson(box, 'x')
    assert not (tmp_path / 'elsewhere').exists()


def test_browser_cannot_write_admin_memory(db):
    assert not any('memory' in name or 'admin' in name for name in browser_agent.TOOL_NAMES)
    for folder in (str(db.path.parent), '~/.claude/projects/x/memory'):
        with pytest.raises(browser_driver.Refused):
            browser_agent.save_settings(db, {'folder': folder})


def test_admin_memory_and_cards_are_in_no_sync_or_github_path(tmp_path, db, apis):
    apis.protection = json.loads(json.dumps(OPEN_BRANCH))
    admin_api.Admin(db).propose('github_protect_branch', BRANCH, 'c1')
    say(db, 1, 'ADMIN-ONLY-NOTE')
    db.run("INSERT INTO memory(project_id,name,content,updated_at) VALUES(NULL,'chat_memory','ADMIN-ONLY-NOTE',1)")
    other = Database(tmp_path / 'instance' / 'manager.sqlite3')
    instance_sync.apply(other, instance_sync.values(db))
    dump = '\n'.join(other.connect().iterdump())
    assert 'ADMIN-ONLY-NOTE' not in dump and 'admin_action' not in dump
    # The checkout never tracks the data folder or a database, and GitHub backup pushes commits only.
    tracked = subprocess.run(['git', '-c', 'safe.directory=*', 'ls-files'], cwd=ROOT, capture_output=True, text=True, check=True,
                             timeout=60).stdout.splitlines()
    assert not [p for p in tracked if p.startswith('.data') or p.endswith(('.sqlite3', '.db'))]
    assert subprocess.run(['git', '-c', 'safe.directory=*', 'check-ignore', '-q', '.data/manager.sqlite3'], cwd=ROOT, timeout=60).returncode == 0
    # Admin cannot start work that would write project lessons or memory into a repository.
    assert not {'delegate', 'continue'} & set(harness.builtin('admin').actions)
