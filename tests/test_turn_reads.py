"""An exact repeat of a manager's repository read inside one turn answers with a short reference, never in doubt."""

import asyncio
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_codex import FakeServer
from test_claude_provider import run_turn
from test_minimal_flow import NativeFixture
from test_minimal_flow import system as system_fixture

from ai_manager import token_diagnostics, turn_reads
from ai_manager.claude_host import context_dropped
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.core import Core, Tasks
from ai_manager.orchestration import Scheduler
from ai_manager.pipeline import Pipeline
from ai_manager.providers import ClaudeServer
from ai_manager.turn_reads import NOTE, TurnEvents, TurnReads

system = system_fixture
SOURCE = ''.join(f'def price_{n:03}(item, quantity):\n    return item.price_{n:03} * quantity\n\n\n' for n in range(400))


@pytest.fixture
def desk(system):
    """One manager turn on project one: call(...) is a manager_action call as the chat hands it to the scheduler."""
    db, registry, chat, settings = system
    core = Core(db, registry, settings, Pipeline(db, registry), NativeFixture)
    scheduler = Scheduler(db, registry, settings, core, chat)
    project, other = registry.list()
    for entry in (project, other):
        fill(Path(entry['path']))
    db.run("INSERT INTO executions(id,agent_id,status,started_at) VALUES('turn','manager','running',1)")
    world = SimpleNamespace(db=db, scheduler=scheduler, core=core, chat=chat, settings=settings, project=project,
                            other=other, root=Path(project['path']), reads=TurnReads(), selected=project['id'])

    async def call(action='read_document', turn='native-1', **args):
        args = {'path': 'shop.py', **args} if action == 'read_document' else args
        return await scheduler.manager_action(world.selected, {
            'tool': 'manager_action', 'arguments': {'action': action, **args}, 'manager_execution_id': 'turn',
            'conversation_id': 'chat', 'reads': world.reads, **({'turnId': turn} if turn else {})})

    world.call = call
    return world


def fill(root):
    (root / 'shop.py').write_text(SOURCE)
    (root / 'parts').mkdir()
    for n in range(60):
        (root / 'parts' / f'a_long_component_name_{n:02}.py').write_text('')


def is_reference(result):
    return result.get('unchanged') == NOTE and not result.keys() & {'content', 'matches', 'entries'}


CALLS = [{'action': 'read_document'}, {'action': 'search_code', 'query': 'def price_'},
         {'action': 'list_files', 'path': 'parts'}]


@pytest.mark.smoke
@pytest.mark.asyncio
@pytest.mark.parametrize('call', CALLS)
async def test_a_repeat_is_a_reference_and_repeating_that_gives_the_full_text(desk, call):
    full = await desk.call(**call)
    again = await desk.call(**call)
    assert is_reference(again) and again['path'] == full['path']
    assert again['next_offset'] == full['next_offset'] and full['next_offset']  # paging can go on from the reference
    assert await desk.call(**call) == full  # the reference said so: always the whole text again
    assert is_reference(await desk.call(**call))
    assert await desk.call(**call) == full


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_changed_result_is_always_full_even_when_it_changes_back(desk):
    first = await desk.call()
    (desk.root / 'shop.py').write_text('# changed\n' + SOURCE)
    changed = await desk.call()
    assert changed['content'].startswith('# changed')
    (desk.root / 'shop.py').write_text(SOURCE)
    assert await desk.call() == first  # only the latest full result counts
    assert is_reference(await desk.call())
    (desk.root / 'shop.py').write_text('# changed\n' + SOURCE)
    assert await desk.call() == changed


@pytest.mark.asyncio
async def test_a_page_whose_next_offset_changed_is_full(desk):
    (desk.root / 'shop.py').write_text(SOURCE[:12000])
    assert (await desk.call())['next_offset'] is None
    (desk.root / 'shop.py').write_text(SOURCE[:12001])
    grown = await desk.call()
    assert grown['content'] == SOURCE[:12000] and grown['next_offset'] == 12000


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_other_pages_paths_queries_projects_tasks_and_turns_are_full(desk, monkeypatch, tmp_path):
    desk.selected = None  # the All view may read every project
    here = {'project_id': desk.project['id']}
    copy = tmp_path / 'worktree'
    copy.mkdir()
    fill(copy)
    task = Tasks(desk.db).add(desk.project['id'], 'Change the shop')
    desk.db.run("UPDATE tasks SET workspace=? WHERE id=?", (str(copy), task['id']))
    monkeypatch.setattr(desk.core, 'workspace', lambda *_: copy)
    first = await desk.call(**here)
    for args in ({**here, 'offset': 12000}, {**here, 'path': './shop.py'}, {'project_id': desk.other['id']},
                 {**here, 'task_id': task['id']}, {**here, 'turn': 'native-2'}, {**here, 'turn': None}):
        result = await desk.call(**args)
        assert len(result['content']) == 12000, args
    # The same task reads another folder once its workspace is gone.
    monkeypatch.setattr(desk.core, 'workspace', lambda *_: desk.root)
    assert (await desk.call(**here, task_id=task['id']))['content'] == first['content']
    # The first call's own result is still known, and a call without a turn is never answered by reference.
    assert is_reference(await desk.call(**here))
    assert not is_reference(await desk.call(**here, turn=None))
    assert len((await desk.call('search_code', **here, query='return'))['matches']) == 50
    assert len((await desk.call('search_code', **here, query='return '))['matches']) == 50


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_errors_and_lost_access_are_reported_and_never_hidden_by_a_reference(desk):
    first = await desk.call()
    (desk.root / 'shop.py').unlink()
    for _ in range(2):
        with pytest.raises(ValueError, match='Read a project text file'):
            await desk.call()
    (desk.root / 'shop.py').write_text(SOURCE)
    assert await desk.call() == first  # a failure in between: full again
    outside = desk.root.parent / 'outside.py'
    outside.write_text(SOURCE)
    (desk.root / 'shop.py').unlink()
    (desk.root / 'shop.py').symlink_to(outside)
    with pytest.raises(ValueError, match='inside the selected project'):
        await desk.call()
    with pytest.raises(ValueError, match='cross-project'):
        await desk.call(project_id=desk.other['id'])
    (desk.root / 'shop.py').unlink()
    (desk.root / 'shop.py').write_text(SOURCE)
    await desk.call()
    desk.db.run("UPDATE executions SET stop_requested=1 WHERE id='turn'")
    with pytest.raises(ValueError, match='has stopped'):
        await desk.call()


@pytest.mark.smoke
@pytest.mark.asyncio
@pytest.mark.parametrize('event', [
    {'method': 'thread/compacted', 'params': {'threadId': 't', 'turnId': 'native-1'}},
    {'method': 'item/started', 'params': {'item': {'type': 'contextCompaction', 'id': 'c'}}},
    {'method': 'item/completed', 'params': {'item': {'type': 'contextCompaction', 'id': 'c'}}}])
async def test_a_compaction_makes_the_next_repeat_full_before_the_chat_reads_the_event(desk, event):
    queue = TurnEvents(desk.reads)
    first = await desk.call()
    queue.put_nowait({'method': 'item/started', 'params': {'item': {'type': 'dynamicToolCall'}}})
    queue.put_nowait({'method': 'turn/started'})
    assert is_reference(await desk.call())
    await desk.call()
    queue.put_nowait(event)
    assert await desk.call() == first
    assert queue.qsize() == 3  # every event still reaches the chat


@pytest.mark.asyncio
async def test_old_oversized_and_small_results_are_full(desk, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(turn_reads, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    await desk.call()
    clock.now += turn_reads.MAX_AGE + 1
    assert not is_reference(await desk.call())
    clock.now += turn_reads.MAX_AGE
    assert is_reference(await desk.call())
    (desk.root / 'wide.md').write_text('漢' * 12000)  # six characters each in the JSON text of a reply
    (desk.root / 'small.md').write_text('A short note.\n' * 5)
    for path in ('wide.md', 'small.md'):
        for _ in range(3):
            assert not is_reference(await desk.call(path=path))


class Conversation(FakeServer):
    """Real tool replies (AppServer._tool_call) of a manager that reads the same page several times in each turn."""

    def __init__(self, settings, script):
        super().__init__(settings)
        self.script, self.replies = script, []

    async def send(self, message):
        self.replies[-1].append(json.loads(message['result']['contentItems'][0]['text']))

    async def request(self, method, params, timeout=30):
        if method == 'turn/start' and not params['threadId'].startswith('fixture-title-'):
            self.replies.append([])
            diagnostics = token_diagnostics.active.get()
            self.usage_transport = SimpleNamespace(tool_diagnostics=lambda _: diagnostics)
            for step in self.script:
                if step == 'compact':
                    self.queues[params['threadId']].put_nowait({'method': 'thread/compacted', 'params': {}})
                    continue
                await AppServer._tool_call(self, {'id': 1, 'params': {
                    'threadId': params['threadId'], 'turnId': f'turn-{len(self.replies)}', 'tool': 'manager_action',
                    'arguments': json.dumps({'action': 'read_document', 'path': 'shop.py'})}})
        return await super().request(method, params, timeout)


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_a_chat_turn_starts_afresh_on_the_same_thread(desk):
    desk.chat.action_handler = desk.scheduler.manager_action
    desk.chat.server = server = Conversation(desk.settings, ['read', 'read', 'read', 'compact', 'read'])
    try:
        for message in ('Look at the shop', 'Look again'):
            await desk.chat.submit(desk.project['id'], message)
            await asyncio.wait_for(asyncio.gather(*list(desk.chat.jobs.values())), 10)
        assert [[is_reference(reply) for reply in turn] for turn in server.replies] == [[False, True, False, False]] * 2
        assert len(desk.db.all("SELECT DISTINCT thread_id FROM executions WHERE thread_id IS NOT NULL")) == 1
        assert desk.reads.given == {}  # each turn has its own memory
    finally:
        await desk.chat.close()


@pytest.mark.asyncio
async def test_measured_reply_sizes_of_the_documented_fixtures(desk):
    """The table in docs/TOKEN_DIAGNOSTICS.md: a local estimate of the reply text, reference overhead included."""
    measured = []
    for call in CALLS:
        sizes = []
        for _ in range(3):
            text = json.dumps(await desk.call(**call))
            sizes.append((len(text), token_diagnostics.estimate(text)))
        full, reference, reread = sizes
        assert reread == full
        measured.append((call['action'], *full, *reference))
    documented = (Path(__file__).parents[1] / 'docs/TOKEN_DIAGNOSTICS.md').read_text()
    for action, chars, tokens, short_chars, short_tokens in measured:
        saved = 100 * (tokens - short_tokens) / (2 * tokens)
        row = (f'| `{action}` | {chars:,} / {tokens:,} | {short_chars:,} / {short_tokens:,} | '
               f'{2 * tokens:,} | {tokens + short_tokens:,} | {saved:.0f}% |')
        assert row in documented, row


def test_the_claude_host_recognises_dropped_context():
    edits = {'applied_edits': [{'type': 'clear_tool_uses_20250919', 'cleared_tool_uses': 3}]}
    for event in ({'type': 'system', 'subtype': 'compact_boundary'}, {'type': 'system', 'subtype': 'microcompact_boundary'},
                  {'type': 'stream_event', 'event': {'type': 'message_delta', 'context_management': edits}},
                  {'type': 'assistant', 'message': {'context_management': edits}}):
        assert context_dropped(event)
    for event in ({'type': 'system', 'subtype': 'init'}, {'type': 'assistant', 'message': {'context_management': None}},
                  {'type': 'stream_event', 'event': {'context_management': {'applied_edits': []}}},
                  {'type': 'stream_event'}, {'type': 'result', 'result': 'done'}):
        assert not context_dropped(event)


@pytest.mark.asyncio
@pytest.mark.parametrize('native', [False, True])
async def test_the_claude_host_reports_a_compaction_of_a_manager_turn_only(tmp_path, native):
    fake = tmp_path / 'claude'
    fake.write_text(f'''#!{sys.executable}
import json, sys
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({{'loggedIn': True}}))
    sys.exit(0)
sys.stdin.read()
for event in ({{'type': 'system', 'subtype': 'init'}}, {{'type': 'system', 'subtype': 'compact_boundary'}},
              {{'type': 'result', 'is_error': False, 'result': 'done'}}):
    print(json.dumps(event), flush=True)
''')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / 'data', claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=native)
    try:
        await server.start()
        thread = await server.thread(tmp_path, 'Be helpful', None, 'claude-haiku-5-5')
        turn, events = await run_turn(server, thread, 'hello')
        reported = [e['params'] for e in events if e['method'] == 'thread/compacted']
        assert reported == ([] if native else [{'threadId': thread, 'turnId': turn}])
    finally:
        await server.close()
