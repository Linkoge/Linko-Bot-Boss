"""Existing tasks move between Codex and Claude: after a settings change, or one by one when the owner asks in chat.

Real Git repositories and the real queue; both providers are scripted, and each refuses a native thread it did not make."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_codex import FakeServer
from test_core import PASS, failing, git, world  # noqa: F401

from ai_manager import claude_host, confirm, harness, taint
from ai_manager import model_settings as models
from ai_manager.chat import Chat
from ai_manager.codex import CodexError
from ai_manager.core import Core
from ai_manager.orchestration import Scheduler
from ai_manager.project_messaging import TURN
from ai_manager.providers import ProviderServer, provider_of
from ai_manager.task_board import board
from ai_manager.usage_cost import task_line

BOTH = pytest.mark.parametrize('old,new', [('codex', 'claude'), ('claude', 'codex')])
CATALOG = {'codex': [('gpt-6-luna', 5), ('gpt-6.1-terra', 5), ('gpt-6-sol', 5), ('gpt-6.1-sol', 5), ('gpt-6-astra', 5)],
           'claude': [('claude-haiku-5-5', 3), ('claude-sonnet-5-5', 3), ('claude-sonnet-5-6', 3), ('claude-opus-5-6', 3)]}
LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
PAIR = {'codex': {'model': 'gpt-6.1-terra', 'effort': 'high'}, 'claude': {'model': 'claude-sonnet-5-6', 'effort': 'high'}}
MANAGER = {'codex': {'model': 'gpt-6.1-sol', 'effort': 'low'}, 'claude': {'model': 'claude-opus-5-6', 'effort': 'low'}}


class Backend(FakeServer):
    def __init__(self, settings, lab, name):
        super().__init__(settings)
        self.lab, self.name, self.process = lab, name, SimpleNamespace(pid=-1)
        self.account_type = self.account_required = 'claude' if name == 'claude' else 'chatgpt'
        self.catalog = [{'model': model, 'displayName': model, 'isDefault': index == 1, 'defaultReasoningEffort': 'medium',
                         'supportedReasoningEfforts': [{'reasoningEffort': e} for e in LEVELS[:count]]}
                        for index, (model, count) in enumerate(CATALOG[name])]

    async def start(self):
        if error := self.lab.down.get(self.name):
            raise error

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.cwd = Path(cwd)
        if thread_id is None:
            self.lab.made += 1
            thread_id = f'{self.name}-{self.lab.made}'
            if self.name == 'claude':
                folder = self.settings.data_dir / 'claude-threads'
                folder.mkdir(exist_ok=True)
                (folder / f'{thread_id}.json').write_text('{}')
        assert thread_id.startswith(self.name)
        return thread_id

    async def request(self, method, params, timeout=30):
        if method != 'turn/start':
            return {}
        prompt = json.loads(params['input'][0]['text'])
        turn = SimpleNamespace(provider=self.name, model=params['model'], effort=params['effort'],
                               thread=params['threadId'], cwd=self.cwd, prompt=prompt)
        self.lab.ran.append(turn)
        number, queue = len(self.lab.ran), self.queues[params['threadId']]
        action = self.lab.actions.pop(0) if self.lab.actions else self.lab.default
        result = action(turn)
        if asyncio.iscoroutine(result):
            result = await result
        done = {'id': f'turn-{number}', 'status': 'completed'}
        if isinstance(result, dict):
            done |= {'status': 'failed', 'error': result}
        else:
            queue.put_nowait({'method': 'item/agentMessage/delta', 'params': {'turnId': done['id'], 'delta': result}})
            queue.put_nowait({'method': 'thread/tokenUsage/updated', 'params': {'turnId': done['id'], 'tokenUsage': {
                'last': {'inputTokens': 10, 'outputTokens': 5, 'cachedInputTokens': 0},
                'total': {'inputTokens': 10, 'outputTokens': 5, 'cachedInputTokens': 0}}}})
        queue.put_nowait({'method': 'turn/completed', 'params': {'turn': done}})
        return {'turn': {'id': done['id']}}


class Both(ProviderServer):
    """Records every thread the core asks for, before the router could drop a wrong one."""
    def __init__(self, settings, lab):
        self.lab = lab
        super().__init__(settings, backends={name: Backend(settings, lab, name) for name in ('codex', 'claude')})

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.lab.asked.append((provider_of(model), thread_id))
        assert thread_id is None or thread_id.startswith(provider_of(model)), 'a native thread of the other provider'
        return await super().thread(cwd, instructions, thread_id, model, dynamic_tools)


@pytest.fixture
def lab(world, monkeypatch):  # noqa: F811
    world.deployable(False)

    def default(turn):
        name = f'change-{len(world.ran)}.txt'
        (turn.cwd / name).write_text('work\n')
        git(turn.cwd, 'add', '-A')
        git(turn.cwd, 'commit', '-qm', f'{turn.provider} {name}')
        return f'Added {name} for the task.'

    world.ran, world.asked, world.actions, world.down, world.made, world.default = [], [], [], {}, 0, default
    world.pid = world.project['id']
    world.view = Both(world.settings, world)
    restart(world)
    return world


def restart(world):  # noqa: F811
    world.core = Core(world.db, world.registry, world.settings, world.pipeline, lambda s, native=False: Both(s, world),
                      gate=world.lab.gate)
    world.tasks = world.core.tasks


def manager(lab, provider, project=None, **changes):
    """The owner saves another manager in the picker, which submits both displayed roles."""
    return models.save(lab.db, lab.view, {**models.current(lab.db, lab.view, project), 'manager': MANAGER[provider], **changes},
                       project)


def workers(lab, provider, project=None):
    return models.save(lab.db, lab.view, {**models.current(lab.db, lab.view, project),
                                          'worker': models.automatic_worker(provider)}, project)


def task_on(lab, provider, text='Build the thing', **options):
    return lab.tasks.add(lab.pid, text, model_route=options.pop('route', PAIR[provider]), **options)


async def run(lab, task):
    claimed = lab.tasks.claim()
    assert claimed and claimed['id'] == task['id']
    lab.core.launch(claimed)
    await asyncio.gather(*list(lab.core.jobs.values()))
    return lab.tasks.get(task['id'])


def runs(lab, task):
    return lab.db.all('SELECT id,model,effort,usage,status,thread_id FROM executions WHERE task_id=? ORDER BY rowid', (task['id'],))


def pair(row):
    return {k: row[k] for k in ('model', 'effort')}


def act(lab):
    chat = Chat(lab.db, lab.registry, lab.view)
    scheduler = Scheduler(lab.db, lab.registry, lab.settings, lab.core, chat)
    conversation = chat.conversation(lab.pid)['id']
    calls = iter(range(1000))

    async def call(action, turn=None, internal=False, **arguments):
        number = next(calls)
        return await scheduler.manager_action(lab.pid, {
            'tool': 'manager_action', 'callId': f'c{number}', 'internal': internal, 'conversation_id': conversation,
            'manager_execution_id': turn or f'owner-{number}', 'arguments': {'action': action, **arguments}})
    return call


# ---- settings ----------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@BOTH
def test_workers_follow_a_manager_provider_change_and_can_be_overridden(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    assert manager(lab, new)['worker']['provider'] == new
    assert workers(lab, old)['worker']['provider'] == old  # chosen afterwards
    same = models.save(lab.db, lab.view, {**models.current(lab.db, lab.view), 'manager': {**MANAGER[new], 'effort': 'high'}})
    assert same['worker']['provider'] == old  # only the manager's effort changed
    assert manager(lab, old)['worker']['provider'] == old and manager(lab, new)['worker']['provider'] == new


@BOTH
def test_a_locked_project_and_its_tasks_are_unaffected(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    folder = lab.app.parent / 'locked'
    folder.mkdir()
    locked = lab.registry.add(folder)['id']
    models.set_lock(lab.db, locked, {'revision': models.saved(lab.db, locked)['revision'], 'locked': True}, lab.view)
    inside, outside = lab.tasks.add(locked, 'inside', model_route=PAIR[old]), task_on(lab, old)
    manager(lab, new)
    assert models.effective_worker_provider(lab.db, locked) == old
    assert lab.tasks.get(inside['id'])['next_worker_route'] is None
    assert lab.tasks.get(outside['id'])['next_worker_route'] == {'provider': new}
    # Its own change moves only its own tasks; unlocking puts it on the global provider again.
    workers(lab, old)
    manager(lab, new, locked)
    assert lab.tasks.get(inside['id'])['next_worker_route'] == {'provider': new}
    assert lab.tasks.get(outside['id'])['next_worker_route'] is None
    models.set_lock(lab.db, locked, {'revision': models.saved(lab.db, locked)['revision'], 'locked': False}, lab.view)
    assert lab.tasks.get(inside['id'])['next_worker_route'] is None


def test_a_refused_save_moves_nothing(lab, monkeypatch):
    manager(lab, 'codex')
    workers(lab, 'codex')
    task = task_on(lab, 'codex')

    def broken(*args, **kwargs):
        raise RuntimeError('disk full')
    monkeypatch.setattr(models, 'request_move', broken)
    with pytest.raises(RuntimeError):
        manager(lab, 'claude')
    assert models.effective_worker_provider(lab.db, lab.pid) == 'codex' and lab.tasks.get(task['id'])['move'] is None


def test_an_instance_database_without_the_new_column_still_saves_its_settings(lab):
    """Main edits an instance's database, which gets new columns only when that instance starts."""
    manager(lab, 'codex')
    lab.db.run('ALTER TABLE tasks DROP COLUMN move')
    assert manager(lab, 'claude')['worker']['provider'] == 'claude'


def test_the_default_catalog_offers_the_release_the_opus_only_harnesses_run_on():
    assert harness.OPUS in claude_host.MODELS


@pytest.mark.parametrize('model,effort,target,expected', [
    ('claude-haiku-5-5', 'low', 'codex', ('gpt-6-luna', 'low')), ('claude-sonnet-5-5', 'medium', 'codex', ('gpt-6.1-terra', 'medium')),
    ('claude-opus-5-6', 'high', 'codex', ('gpt-6.1-sol', 'high')), ('gpt-6-luna', 'low', 'claude', ('claude-haiku-5-5', 'low')),
    ('gpt-6.1-terra', 'xhigh', 'claude', ('claude-sonnet-5-6', 'high')), ('gpt-6-sol', 'max', 'claude', ('claude-opus-5-6', 'high')),
    ('gpt-6-astra', 'medium', 'claude', ('claude-opus-5-6', 'medium'))])
def test_comparable_tiers_use_the_newest_installed_version_and_nearest_effort(lab, model, effort, target, expected):
    found = models.moved_pair(lab.view, {'model': model, 'effort': effort}, {'provider': target})
    assert (found['model'], found['effort']) == expected
    lab.view.backends[target].catalog.append({**lab.view.backends[target].catalog[0], 'model': {
        'codex': 'gpt-9-', 'claude': 'claude-'}[target] + models._family(expected[0])[0].lower() + ('-9-1' if target == 'claude' else '')})
    newer = models.moved_pair(lab.view, {'model': model, 'effort': effort}, {'provider': target})['model']
    assert newer == lab.view.backends[target].catalog[-1]['model']


# ---- waiting tasks -----------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.asyncio
@BOTH
async def test_queued_and_held_tasks_move_when_they_start(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    queued, held = task_on(lab, old, 'queued'), task_on(lab, old, 'held')
    lab.tasks.control(held['id'], 'hold')
    manager(lab, new)
    shown = lab.tasks.context(lab.tasks.get(queued['id']))
    assert shown['worker_route'] == PAIR[old] and shown['next_worker_route'] == {'provider': new}
    assert lab.tasks.get(held['id'])['status'] == 'held'
    done = await run(lab, queued)
    assert done['state'] == 'done' and done['worker_route'] == PAIR[new] and done['next_worker_route'] is None
    lab.tasks.control(held['id'], 'release')
    assert (await run(lab, held))['worker_route'] == PAIR[new]
    assert [pair(row) for task in (queued, held) for row in runs(lab, task)] == [PAIR[new]] * 2
    assert all('handoff' not in turn.prompt for turn in lab.ran)  # nobody worked on them before


@pytest.mark.asyncio
@BOTH
async def test_a_limit_wait_of_the_old_provider_does_not_delay_a_moved_task(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)
    lab.actions = [lambda turn: {'codexErrorInfo': 'usageLimitExceeded', 'message': 'limit', 'resetsAt': int(time.time()) + 7200}]
    waiting = await run(lab, task)
    assert waiting['state'] == 'queued' and waiting['retry_at'] > time.time() + 7000 and lab.tasks.claim() is None
    assert waiting['next_worker_route'] is None  # a limit never moves a task by itself
    thread = waiting['native_thread']
    manager(lab, new)
    ready = lab.tasks.get(task['id'])
    assert ready['retry_at'] is None and ready['blocker'] == ''
    done = await run(lab, task)
    assert done['state'] == 'done' and done['native_thread'] != thread
    assert lab.asked == [(old, None), (new, None)]
    assert 'last_failure' not in lab.ran[-1].prompt['handoff']


@pytest.mark.asyncio
@BOTH
async def test_a_limit_reached_after_the_change_does_not_wait_and_the_new_ones_limit_does(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)

    def limited(turn):
        if turn.provider == old:
            manager(lab, new)  # the owner switches while this turn is still running
        return {'codexErrorInfo': 'usageLimitExceeded', 'message': 'limit', 'resetsAt': int(time.time()) + 7200}
    lab.actions = [limited, limited]
    moving = await run(lab, task)
    assert moving['state'] == 'queued' and moving['retry_at'] is None and 'Moving to' in moving['blocker']
    waiting = await run(lab, task)
    assert waiting['worker_route'] == PAIR[new] and waiting['retry_at'] > time.time() + 7000
    # A limit hit while the new provider starts belongs to the new one too.
    other = task_on(lab, new, 'other')
    workers(lab, old)
    lab.down[old] = CodexError('limit', {'codexErrorInfo': 'usageLimitExceeded', 'resetsAt': int(time.time()) + 7200})
    lab.tasks.control(task['id'], 'hold')
    blocked = await run(lab, other)
    assert blocked['state'] == 'queued' and blocked['retry_at'] and blocked['next_worker_route'] == {'provider': old}
    workers(lab, new)
    assert lab.tasks.get(other['id'])['retry_at'] is None


@pytest.mark.asyncio
async def test_other_waits_stay(lab):
    manager(lab, 'codex')
    workers(lab, 'codex')
    task, at = task_on(lab, 'codex'), time.time() + 600
    lab.db.run("UPDATE tasks SET retry_at=?,blocker='Waiting to merge' WHERE id=?", (at, task['id']))
    manager(lab, 'claude')
    assert lab.tasks.get(task['id'])['retry_at'] == at


# ---- running and failed tasks --------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.asyncio
@BOTH
async def test_a_running_task_finishes_its_turn_and_moves_at_the_next_round(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old, 'Build it', acceptance='It works', chain_root='owner-request')
    lab.lab.results = [failing(2), failing(1), PASS]

    def switch(turn):
        text = lab.default(turn)
        manager(lab, new)
        return text

    def moved(turn):
        card = next(row for row in board(lab.db) if row["id"] == task["id"])
        assert pair(card["execution"]) == PAIR[new]
        assert card["model_line"] == {"claude": "Sonnet 5.6 · high", "codex": "Terra 6.1 · high"}[new]
        return lab.default(turn)

    lab.actions = [lab.default, switch, moved]
    between = await run(lab, task)
    assert between['state'] == 'queued' and between['rounds'] == 2 and between['retry_at'] is None
    assert [turn.provider for turn in lab.ran] == [old, old]  # the turn in progress ended on its own provider
    first = runs(lab, task)
    done = await run(lab, task)
    assert done['state'] == 'done' and done['rounds'] == 2 and done['chain_root'] == 'owner-request'
    assert (done['workspace'], done['workspace_branch']) == (between['workspace'], between['workspace_branch'])
    log = git(lab.app, 'log', '--format=%s').splitlines()
    assert [f'{old} change-1.txt' in log, f'{old} change-2.txt' in log, f'{new} change-3.txt' in log] == [True] * 3
    turn = lab.ran[-1]
    assert (turn.provider, turn.model, turn.effort) == (new, *PAIR[new].values())
    assert lab.asked == [(old, None), (new, None)] and done['native_thread'].startswith(new)
    # The new worker has the whole brief, the failure in full and a short handoff.
    assert turn.prompt['objective'] == 'Build it' and turn.prompt['acceptance_criteria'] == 'It works'
    assert turn.prompt['workspace']['branch'] == done['workspace_branch']
    assert turn.prompt['repair']['round'] == 2 and turn.prompt['repair']['failures']
    assert 'Another agent' in turn.prompt['handoff']['instruction'] and 'continuation' not in turn.prompt
    after = runs(lab, task)
    assert after[:1] == first and pair(first[0]) == PAIR[old] and pair(after[1]) == PAIR[new]
    assert PAIR[old]['model'] in task_line(lab.db, task['id']) and PAIR[new]['model'] in task_line(lab.db, task['id'])


@pytest.mark.asyncio
@BOTH
async def test_a_continued_failed_task_moves_with_its_failure_and_spent_rounds(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)
    lab.lab.results = [failing(1)] * 6
    failed = await run(lab, task)
    assert failed['state'] == 'failed' and failed['rounds'] == 5
    manager(lab, new)
    assert lab.tasks.get(task['id'])['state'] == 'failed' and lab.tasks.claim() is None  # only the owner continues it
    await lab.core.control(task['id'], 'continue', None, 'Also keep the log short')
    lab.lab.results = [failing(1)]
    again = await run(lab, task)
    assert again['state'] == 'failed' and again['rounds'] == 5 and len(lab.ran) == 7  # the limit was not reset
    turn = lab.ran[-1]
    assert turn.provider == new and 'Also keep the log short' in turn.prompt['objective']
    assert 'Stopped after 5 repair rounds' in turn.prompt['handoff']['last_failure']['reason']
    assert turn.prompt['handoff']['last_failure']['failures'] and turn.prompt['handoff']['last_failure']['output_tail']
    assert again['workspace'] == failed['workspace'] and lab.asked[-1] == (new, None)
    await lab.core.control(task['id'], 'continue')
    await run(lab, task)
    assert lab.asked[-1] == (new, again['native_thread'])  # its own thread is resumed as before
    assert 'handoff' not in lab.ran[-1].prompt


@pytest.mark.asyncio
@BOTH
async def test_an_unready_provider_is_reported_and_the_task_recovers(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)
    lab.lab.results = [failing(1)]
    lab.actions = [lambda turn: lab.default(turn) + '\nRESULT: FAILED - needs a decision']
    before = await run(lab, task)
    manager(lab, new)
    await lab.core.control(task['id'], 'continue')
    lab.down[new] = CodexError('A login is required.', {'codexErrorInfo': 'unauthorized'})
    failed = await run(lab, task)
    title = models.TITLES[new]
    assert failed['state'] == 'failed' and f'{title} is not ready' in failed['blocker'] and 'login is required' in failed['blocker']
    assert len(lab.ran) == 1 and failed['worker_route'] == PAIR[old] and failed['next_worker_route'] == {'provider': new}
    assert (failed['native_thread'], failed['workspace']) == (before['native_thread'], before['workspace'])
    lab.down.clear()
    lab.lab.results = []
    await lab.core.control(task['id'], 'continue')
    done = await run(lab, task)
    assert done['state'] == 'done' and lab.ran[-1].provider == new
    assert 'needs a decision' in lab.ran[-1].prompt['handoff']['last_failure']['reason']  # the real failure, not the sign-in


@pytest.mark.asyncio
@BOTH
async def test_a_task_moved_back_before_it_starts_keeps_its_own_thread(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)
    lab.lab.results = [failing(1)] * 6
    failed = await run(lab, task)
    manager(lab, new)
    manager(lab, old)
    await lab.core.control(task['id'], 'continue')
    await run(lab, task)
    assert lab.asked[-1] == (old, failed['native_thread'])


# ---- restart ------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize('moment', ['starting', 'moved', 'thread', 'turn'])
async def test_a_restart_in_the_middle_of_a_switch_neither_repeats_nor_loses_work(lab, monkeypatch, old, new, moment):
    manager(lab, old)
    workers(lab, old)
    task = task_on(lab, old)
    lab.lab.results = [failing(1)] * 6
    failed = await run(lab, task)
    manager(lab, new)
    await lab.core.control(task['id'], 'continue')
    lab.lab.results = []
    reached, never = asyncio.Event(), asyncio.Event()

    async def stop(*args, **kwargs):
        reached.set()
        await never.wait()
    with monkeypatch.context() as patched:
        if moment == 'starting':
            patched.setattr(Backend, 'start', stop)
        elif moment == 'moved':
            patched.setattr(Both, 'thread', stop)
        elif moment == 'thread':
            patched.setattr(Backend, 'request', stop)
        else:
            lab.actions = [stop]
        lab.core.launch(lab.tasks.claim())
        await asyncio.wait_for(reached.wait(), 10)
        jobs = list(lab.core.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    restart(lab)
    lab.core.runner.startup()
    kept = lab.tasks.get(task['id'])
    assert kept['state'] == 'queued' and kept['rounds'] == 5 and kept['workspace'] == failed['workspace']
    done = await run(lab, task)
    assert done['state'] == 'done' and done['worker_route'] == PAIR[new] and done['native_thread'].startswith(new)
    moved = lab.db.all("SELECT 1 FROM events WHERE task_id=? AND kind='task.provider_moved'", (task['id'],))
    assert len(moved) == 1 and 'last_failure' in lab.ran[-1].prompt['handoff']
    assert [thread for provider, thread in lab.asked if provider == new and thread] == ([done['native_thread']] if moment in ('thread', 'turn') else [])
    log = git(lab.app, 'log', '--format=%s').splitlines()
    assert len([line for line in log if line.startswith(old)]) == 6


# ---- one task, asked in chat ------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.asyncio
@BOTH
async def test_the_owner_moves_one_task_in_chat(lab, old, new):
    manager(lab, old)
    workers(lab, old)
    call, tier = act(lab), {'codex': 'Sol', 'claude': 'Opus'}[new]
    wanted = {'model': MANAGER[new]['model'], 'effort': 'high'}
    queued, held, other = task_on(lab, old, 'queued'), task_on(lab, old, 'held'), task_on(lab, old, 'other')
    lab.tasks.control(held['id'], 'hold')
    shown = await call('continue', task_id=queued['id'], model=tier, effort='high')
    assert shown['next_worker_route'] == {'provider': new, **wanted} and shown['status'] == 'queued'
    assert (await call('continue', task_id=held['id'], model=tier))['status'] == 'held'  # it moves, the hold stays
    assert lab.tasks.get(other['id'])['next_worker_route'] is None
    assert models.effective_worker_provider(lab.db, lab.pid) == old
    assert (await run(lab, queued))['worker_route'] == wanted
    # A running task from its next round, a failed one at once.
    lab.lab.results = [failing(1)]

    async def ask(turn):
        text = lab.default(turn)
        with pytest.raises(ValueError, match='no new instructions'):
            await call('continue', task_id=other['id'], model=tier, objective='and more')
        assert (await call('continue', task_id=other['id'], model=tier, effort='high'))['status'] == 'running'
        return text
    lab.actions = [ask]
    assert (await run(lab, other))['state'] == 'queued'
    done = await run(lab, other)
    assert done['state'] == 'done' and done['worker_route'] == wanted and done['rounds'] == 1
    broken = task_on(lab, old, 'broken')
    lab.actions = [lambda turn: 'RESULT: FAILED - stuck']
    assert (await run(lab, broken))['state'] == 'failed'
    assert (await call('continue', task_id=broken['id'], model=tier, effort='high'))['status'] == 'queued'
    assert (await run(lab, broken))['worker_route'] == wanted
    # The next provider change of the settings takes every unfinished task along again.
    manager(lab, new)
    manager(lab, old)
    assert lab.tasks.get(held['id'])['next_worker_route'] is None and lab.tasks.get(held['id'])['worker_route'] == PAIR[old]


@pytest.mark.asyncio
async def test_a_chat_move_that_cannot_run_is_refused_and_changes_nothing(lab):
    call, task = act(lab), task_on(lab, 'codex')
    lab.down['claude'] = CodexError('A login is required.', {'codexErrorInfo': 'unauthorized'})
    with pytest.raises(ValueError, match='Claude is not ready.*not changed.*login'):
        await call('continue', task_id=task['id'], model='Opus')
    lab.down.clear()
    for arguments, why in (({'model': 'claude-unknown-1'}, 'not available'), ({'model': 'Opus', 'effort': 'max'}, 'supports'),
                           ({'model': ''}, 'Name a tier')):
        with pytest.raises(ValueError, match=why):
            await call('continue', task_id=task['id'], **arguments)
    with lab.db.transaction() as conn:
        taint.mark(lab.db, conn, lab.pid, task['id'], 'browsed the web')
    with pytest.raises(ValueError, match='never runs on Haiku'):
        await call('continue', task_id=task['id'], model='Haiku')
    assert lab.tasks.get(task['id'])['move'] is None


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_only_an_owner_typed_turn_moves_a_task(lab):
    call, task = act(lab), task_on(lab, 'codex')
    lab.db.set_setting(TURN + 'peer', {'kind': 'receive'})
    lab.db.set_setting(confirm.TYPED + 'page', False)
    lab.db.set_setting(taint.TURN_KEY + 'outside', 'read a page')
    lab.db.set_setting(taint.HANDOFF_KEY + 'handoff', True)
    for options in ({'turn': 'page'}, {'turn': 'outside'}, {'turn': 'handoff'}, {'turn': 'peer'}, {'internal': True},
                    {'internal': True, 'followup_trigger': 'auto', 'reason': 'worth it'},
                    {'internal': True, 'followup_trigger': 'incomplete', 'reason': 'part two'}):
        for wish in ({'model': 'Opus'}, {'effort': 'low'}):
            with pytest.raises(ValueError, match='typed message|Project messages'):
                await call('continue', task_id=task['id'], **wish, **options)
    assert lab.tasks.get(task['id'])['move'] is None


@pytest.mark.asyncio
async def test_untrusted_work_skips_haiku_and_an_opus_only_task_keeps_its_pair(lab):
    manager(lab, 'codex')
    workers(lab, 'codex')
    luna = {'model': 'gpt-6-luna', 'effort': 'low'}
    outside = task_on(lab, 'codex', 'Read https://example.com/page and summarise it', route=luna)
    opus = {'model': 'claude-opus-5-6', 'effort': 'low', 'opus_only': True}
    marked = task_on(lab, 'codex', 'marked', route=opus)
    manager(lab, 'claude')
    assert (await run(lab, outside))['worker_route'] == {'model': 'claude-sonnet-5-6', 'effort': 'low'}
    workers(lab, 'codex')
    assert lab.tasks.get(marked['id'])['next_worker_route'] is None
    with pytest.raises(ValueError, match='only on Opus'):
        await act(lab)('continue', task_id=marked['id'], model='Sol')
    assert (await run(lab, marked))['worker_route'] == opus and lab.ran[-1].provider == 'claude'
