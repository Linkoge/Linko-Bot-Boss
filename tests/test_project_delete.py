"""Delete a project's local folder (ai_manager/project_delete.py). Disposable folders and bare local origins only."""
# ruff: noqa: F811 -- pytest fixtures imported by name
import asyncio
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import git, run_next
from test_core import world as world  # noqa: F401
from test_restricted import work as work  # noqa: F401
from test_web import client as client  # noqa: F401
from test_web import sign_in

from ai_manager import fence, github_projects, github_sync, local_only, project_delete
from ai_manager.autopilot import Goals
from ai_manager.chat import HELD, Chat
from ai_manager.harness import MANAGER_ACTIONS
from ai_manager.registry import DELETING


@pytest.fixture
def lab(world, monkeypatch):
    """The core lab plus a chat, the deletion, and a bare origin that counts as GitHub."""
    from fake_codex import FakeServer
    world.chat = Chat(world.db, world.registry, FakeServer(world.settings))
    world.deletion = project_delete.ProjectDeletion(world.db, world.registry, world.settings, world.pipeline, world.core,
                                                    world.chat)
    world.bare = world.app.parent.parent / 'origin.git'
    git(world.app.parent, 'init', '--bare', '-q', '-b', 'main', str(world.bare))
    for module in (local_only, github_sync):
        monkeypatch.setattr(module, 'github_remote', lambda url: url == str(world.bare))
    monkeypatch.setattr(project_delete, 'SETTLE_SECONDS', 0.3)
    world.pid = world.project['id']
    return world


def publish(lab):
    git(lab.app, 'remote', 'add', 'origin', str(lab.bare))
    git(lab.app, 'push', '-q', 'origin', 'main')


def delete(lab, project=None, inside=()):
    project = project or lab.registry.get(lab.pid)
    return lab.deletion.delete(project['id'], project['path'], [other['id'] for other in inside])


def refs(bare):
    return git(bare, 'for-each-ref')


def items(check):
    return {entry['kind']: entry for entry in check['items']}


def repository(path):
    path.mkdir(parents=True)
    git(path, 'init', '-q', '-b', 'main')
    (path / 'a.txt').write_text('a')
    git(path, 'add', '-A')
    git(path, 'commit', '-qm', 'first')
    return path


# ---- success ---------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_delete_removes_folder_and_project_and_leaves_github_and_other_projects(lab):
    publish(lab)
    (lab.app / '.env').write_text('local')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'never pushed')
    other = lab.registry.add(repository(lab.app.parent / 'other'))
    before, others_task = refs(lab.bare), lab.tasks.add(other['id'], 'keeps waiting')
    waiting, held = lab.tasks.add(lab.pid, 'waiting'), lab.tasks.add(lab.pid, 'held')
    lab.tasks.control(held['id'], 'hold')
    result = delete(lab)
    assert result['result'] == 'deleted' and 'GitHub was not changed' in result['message']
    assert not lab.app.exists() and refs(lab.bare) == before
    assert lab.registry.get(lab.pid)['status'] == 'removed' and not lab.registry.deleting(lab.pid)
    assert [p['id'] for p in lab.registry.list()] == [other['id']]
    for task in (waiting, held):
        row = lab.tasks.get(task['id'])
        assert (row['state'], row['held'], row['blocker']) == ('failed', 0, 'Project was deleted')
    assert (lab.app.parent / 'other' / 'a.txt').read_text() == 'a'
    assert lab.tasks.claim()['id'] == others_task['id'] and lab.tasks.claim() is None
    assert lab.db.setting('deploy_setup:' + lab.pid, 'gone') == 'gone'
    with pytest.raises(ValueError, match='already removed'):
        delete(lab)


async def test_task_workspaces_of_this_project_go_and_others_stay(lab):
    other = lab.registry.add(repository(lab.app.parent / 'other'))
    lab.db.set_setting('deploy_none:' + other['id'], {'reason': 'test', 'digest': None})
    mine, theirs = lab.tasks.add(lab.pid, 'mine'), lab.tasks.add(other['id'], 'theirs')
    await run_next(lab)
    await run_next(lab)
    lab.pipeline.cancel()
    folders = {t['id']: lab.deletion.workspaces / t['id'] for t in (mine, theirs)}
    assert all(folder.is_dir() for folder in folders.values())
    assert items(lab.deletion.check(lab.pid))['workspaces']['count'] == 1
    delete(lab)
    assert not folders[mine['id']].exists() and (folders[theirs['id']] / 'a.txt').exists()
    assert lab.tasks.get(mine['id'])['workspace'] is None
    assert lab.tasks.get(theirs['id'])['workspace'] == str(folders[theirs['id']])
    # The undelivered result would open a chat of the removed project; it must not stop the scheduler either.
    await lab.chat.deliver_results()
    assert lab.db.one("SELECT count(*) AS n FROM executions WHERE project_id=? AND delivery='pending'", (lab.pid,))['n'] == 0


def test_a_changed_folder_deletes_nothing(lab):
    with pytest.raises(ValueError, match='folder changed'):
        lab.deletion.delete(lab.pid, str(lab.app.parent), [])
    assert (lab.app / 'shared.txt').exists() and lab.registry.get(lab.pid)['status'] == 'active'


# ---- refusals --------------------------------------------------------------------------------------------------
def running_task(lab):
    lab.tasks.add(lab.pid, 'busy')
    assert lab.tasks.claim()


def manager_turn(lab):
    lab.db.run("INSERT INTO executions(id,project_id,agent_id,status,started_at) VALUES('m',?,'manager','running',1)", (lab.pid,))


def held_message(lab):
    lab.db.set_setting(HELD + 'e1', {'project_id': lab.pid, 'at': 1})


def deploy(lab):
    lab.pipeline.request(lab.pid)


@pytest.mark.parametrize('start,message', [(running_task, 'worker is running'), (manager_turn, 'manager is still working'),
                                           (held_message, 'manager is still working'), (deploy, 'deploy is pending')])
def test_running_work_refuses(lab, start, message):
    queued = lab.tasks.add(lab.pid, 'later') if start is not running_task else None
    start(lab)
    assert message in lab.deletion.check(lab.pid)['blocked']
    with pytest.raises(ValueError, match=message):
        delete(lab)
    assert (lab.app / 'shared.txt').exists() and lab.registry.get(lab.pid)['status'] == 'active'
    assert not lab.registry.deleting(lab.pid)
    assert queued is None or lab.tasks.get(queued['id'])['state'] == 'queued'


def test_a_merge_or_deploy_holding_the_checkout_refuses(lab, monkeypatch):
    real = fence.hold
    monkeypatch.setattr(project_delete.fence, 'hold', lambda data, exclusive=True, wait=0: real(data, exclusive, 0))
    with real(lab.db.path.parent, exclusive=True), pytest.raises(ValueError, match='merge or deploy'):
        delete(lab)
    assert lab.app.exists()


def test_a_background_git_job_is_waited_for_then_refused_without_losing_the_queue(lab):
    queued = lab.tasks.add(lab.pid, 'later')
    lab.pipeline.sync.jobs[lab.pid] = SimpleNamespace(done=lambda: False)
    with pytest.raises(ValueError, match='still using the folder'):
        delete(lab)
    assert lab.registry.get(lab.pid)['status'] == 'active' and lab.tasks.get(queued['id'])['state'] == 'queued'
    lab.pipeline.sync.jobs[lab.pid] = SimpleNamespace(done=lambda: True)
    delete(lab)
    assert not lab.app.exists()


def test_protected_folders_are_refused(lab, monkeypatch, tmp_path):
    projects = lab.app.parent
    project = lab.registry.get(lab.pid)

    def refusal(path=lab.app):
        return lab.deletion.protected({**project, 'path': str(path)})

    assert refusal() is None
    assert 'projects folder' in refusal(projects) and refusal(tmp_path)
    assert 'outside the projects folder' in refusal(tmp_path / 'elsewhere')
    (projects / 'link').symlink_to(lab.app)
    assert 'symbolic link' in refusal(projects / 'link') and 'symbolic link' in refusal(projects / 'link' / 'sub')
    assert 'symbolic link' in refusal(projects / 'x' / '..' / 'app')
    (projects / 'file').write_text('x')
    assert 'not a folder' in refusal(projects / 'file')

    for place in (lab.app, lab.app / 'inside', projects):  # is, contains, is inside
        with monkeypatch.context() as patch:
            patch.setattr(project_delete, 'CODE_ROOT', place)
            assert "Bot Boss's own folder" in refusal()
        with monkeypatch.context() as patch:
            patch.setattr(lab.deletion, 'data', place)
            assert 'data folder' in refusal()
    for home in (lab.app, lab.app / 'home'):
        with monkeypatch.context() as patch:
            patch.setattr(project_delete, 'homes', lambda home=home: {home})
            assert 'home folder' in refusal()
    with monkeypatch.context() as patch:
        patch.setattr(project_delete, 'mount_points', lambda: [Path('/'), lab.app / 'disk'])
        assert 'mounted inside' in refusal()
    with monkeypatch.context() as patch:
        patch.setattr(lab.settings, 'env_file', lab.app / 'bot.env')
        assert 'own settings' in refusal()
    (lab.pipeline.root).mkdir(parents=True, exist_ok=True)
    (lab.pipeline.root / 'installed.json').write_text(json.dumps({'repo': str(lab.app)}))
    assert "Bot Boss's own folder" in refusal()


# ---- projects inside each other --------------------------------------------------------------------------------
@pytest.fixture
def nest(lab):
    """app contains tools (its own repository) and tools/deep (a plain folder); app-two only shares the prefix."""
    lab.tools = lab.registry.add(repository(lab.app / 'tools'))
    (lab.app / 'tools' / 'deep').mkdir()
    (lab.app / 'tools' / 'deep' / 'note.txt').write_text('x')
    lab.deep = lab.registry.add(lab.app / 'tools' / 'deep')
    lab.two = lab.registry.add(repository(lab.app.parent / 'app-two'))
    return lab


def statuses(lab):
    return [lab.registry.get(p)['status'] for p in (lab.pid, lab.tools['id'], lab.deep['id'], lab.two['id'])]


def markers(lab):
    return lab.db.all('SELECT key FROM settings WHERE key LIKE ?', (DELETING + '%',))


@pytest.mark.smoke
def test_an_inner_project_goes_and_the_outer_one_stays(nest):
    before, task = nest.registry.get(nest.pid), nest.tasks.add(nest.pid, 'keeps waiting')
    assert nest.deletion.check(nest.deep['id'])['inside'] == []
    result = delete(nest, nest.deep)
    assert result['deleted'] == [nest.deep['id']] and not (nest.app / 'tools' / 'deep').exists()
    assert (nest.app / 'tools' / 'a.txt').exists() and (nest.app / 'shared.txt').exists()
    assert statuses(nest) == ['active', 'active', 'removed', 'active']
    assert nest.registry.get(nest.pid)['revision'] == before['revision']
    assert nest.tasks.claim()['id'] == task['id']


@pytest.mark.smoke
def test_an_outer_project_takes_the_projects_inside_it_along(nest):
    git(nest.app / 'tools', 'commit', '--allow-empty', '-qm', 'second')
    (nest.app / 'tools' / 'draft.txt').write_text('x')
    waiting = nest.tasks.add(nest.tools['id'], 'inner work')
    workspace = nest.deletion.workspaces / waiting['id']
    workspace.mkdir(parents=True)
    check = nest.deletion.check(nest.pid)
    assert check['inside'] == [{'id': p['id'], 'name': p['name'], 'path': p['path']} for p in (nest.tools, nest.deep)]
    assert check['blocked'] is None
    inner = {entry['kind']: entry for entry in check['items'] if entry.get('project') == 'tools'}
    assert inner['commits']['title'] == '2 commits not on GitHub' and 'draft.txt' in inner['untracked']['examples']
    assert inner['queued']['examples'] == ['inner work'] and inner['workspaces']['count'] == 1
    assert [e['examples'] for e in check['items'] if e.get('project') == 'deep' and e['kind'] == 'files'] == [['note.txt']]
    result = delete(nest, inside=(nest.deep, nest.tools))
    assert 'app and 2 projects inside it were deleted' in result['message']
    assert set(result['deleted']) == {nest.pid, nest.tools['id'], nest.deep['id']}
    assert statuses(nest) == ['removed'] * 3 + ['active'] and not markers(nest)
    assert not nest.app.exists() and not workspace.exists() and (nest.app.parent / 'app-two' / 'a.txt').exists()
    assert nest.tasks.get(waiting['id'])['blocker'] == 'Project was deleted'


def test_the_set_of_inner_projects_must_be_the_one_shown(nest, monkeypatch):
    for shown in ((), (nest.tools,), (nest.tools, nest.deep, nest.two)):
        with pytest.raises(ValueError, match='projects inside this folder changed. Reopen'):
            delete(nest, inside=shown)
    # One more appears after the first look, before everything is marked.
    late, real = repository(nest.app / 'late'), nest.deletion.protected_member
    monkeypatch.setattr(nest.deletion, 'protected_member', lambda members: (real(members), nest.registry.add(late))[0])
    with pytest.raises(ValueError, match='projects inside this folder changed'):
        delete(nest, inside=(nest.tools, nest.deep))
    assert statuses(nest) == ['active'] * 4 and not markers(nest) and (nest.app / 'shared.txt').exists()


@pytest.mark.parametrize('start,message', [(running_task, 'worker is running'), (manager_turn, 'still working in the chat of'),
                                           (held_message, 'still working in the chat of')])
def test_work_in_an_inner_or_outer_project_refuses_and_is_named(nest, start, message):
    start(SimpleNamespace(db=nest.db, tasks=nest.tasks, pid=nest.tools['id']))
    for project, inside, where in ((None, (nest.tools, nest.deep), 'tools, a project inside this folder'),
                                   (nest.deep, (), 'tools, the project that contains this folder')):
        blocked = nest.deletion.check((project or nest.registry.get(nest.pid))['id'])['blocked']
        assert message in blocked and where in blocked
        with pytest.raises(ValueError, match=where):
            delete(nest, project, inside)
    assert statuses(nest) == ['active'] * 4 and not markers(nest) and (nest.app / 'tools' / 'deep').is_dir()
    delete(nest, nest.two)  # a project beside it is not held up


def test_a_git_job_of_any_member_or_outer_project_is_waited_for(nest):
    nest.registry.update(nest.deep['id'], 0, {'status': 'archived'})
    nest.pipeline.sync.jobs[nest.tools['id']] = SimpleNamespace(done=lambda: False)
    for project, inside in ((None, (nest.tools, nest.deep)), (nest.deep, ())):
        with pytest.raises(ValueError, match='still using the folder'):
            delete(nest, project, inside)
        assert statuses(nest) == ['active', 'active', 'archived', 'active'] and not markers(nest)


def test_every_member_is_checked_for_protection(nest, tmp_path):
    outside = tmp_path / 'outside'
    (nest.app / 'tools' / 'deep').rename(outside)
    (nest.app / 'tools' / 'deep').symlink_to(outside)
    assert 'deep, a project inside this folder: The project folder is reached through' in nest.deletion.check(nest.pid)['blocked']
    with pytest.raises(ValueError, match='deep, a project inside .* symbolic link'):
        delete(nest, inside=(nest.tools, nest.deep))
    assert (outside / 'note.txt').exists() and statuses(nest) == ['active'] * 4


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
def test_a_partial_failure_brings_every_member_back_paused(nest, monkeypatch):
    monkeypatch.setattr(project_delete, 'unlock', lambda root: None)
    nest.registry.update(nest.deep['id'], 0, {'status': 'archived'})
    (nest.app / 'tools').chmod(0o500)
    members = nest.tools, nest.deep
    with pytest.raises(ValueError, match='only partly deleted.*All 3 projects stay in Bot Boss, paused'):
        delete(nest, inside=members)
    assert statuses(nest) == ['paused', 'paused', 'archived', 'active'] and not markers(nest)
    assert 'only partly' in nest.deletion.check(nest.tools['id'])['previous_failure']
    (nest.app / 'tools').chmod(0o700)
    delete(nest, inside=members)
    assert statuses(nest) == ['removed'] * 3 + ['active'] and not nest.app.exists()


def test_a_restart_and_an_unexpected_error_bring_every_member_back(nest, monkeypatch):
    members = [nest.registry.get(p) for p in (nest.pid, nest.tools['id'], nest.deep['id'])]
    nest.deletion.begin(members, [nest.tools['id'], nest.deep['id']])  # the service stops here
    assert statuses(nest) == ['removed'] * 3 + ['active'] and len(markers(nest)) == 3
    nest.deletion.recover()
    assert statuses(nest) == ['paused'] * 3 + ['active'] and not markers(nest)
    for project in members:
        assert 'interrupted by a restart' in nest.deletion.check(project['id'])['previous_failure']
    real = nest.deletion.cancel_waiting

    def broken(conn, project_id):
        if project_id == nest.deep['id'] and not nest.app.exists():
            raise RuntimeError('boom')
        real(conn, project_id)

    monkeypatch.setattr(nest.deletion, 'cancel_waiting', broken)  # the last member fails while finishing
    with pytest.raises(ValueError, match='All 3 projects are paused'):
        delete(nest, inside=(nest.tools, nest.deep))
    assert statuses(nest) == ['paused'] * 3 + ['active'] and not markers(nest)


def test_nothing_starts_or_is_added_around_a_deletion(nest, monkeypatch):
    """Tried from inside the deletion: work of the outer project, and a project registered inside the folder."""
    task, real, seen = nest.tasks.add(nest.pid, 'outer work'), project_delete.remove_tree, []
    new = repository(nest.app / 'tools' / 'deep' / 'new')

    def during(path):
        seen.append(nest.tasks.claim())
        with pytest.raises(ValueError, match='being deleted'):
            nest.registry.add(new)
        assert new not in [Path(p['path']) for p in nest.registry.discover()]
        return real(path)

    monkeypatch.setattr(project_delete, 'remove_tree', during)
    delete(nest, nest.deep)
    assert seen == [None] and nest.tasks.claim()['id'] == task['id']


def test_an_inner_working_folder_of_the_outer_repository_loses_its_history(lab):
    git(lab.app, 'worktree', 'add', '-q', '-b', 'side', str(lab.app / 'side'))
    side = lab.registry.add(lab.app / 'side')
    assert {'history'} <= set(items(lab.deletion.check(side['id'])))
    kinds = {entry['kind'] for entry in lab.deletion.check(lab.pid)['items'] if entry.get('project') == 'side'}
    assert 'commits' in kinds and not kinds & {'history', 'worktrees'}


def test_mount_points_and_homes_are_read_from_the_system():
    assert Path('/') in project_delete.mount_points()
    assert Path.home().resolve() in project_delete.homes() and Path('/') not in project_delete.homes()


# ---- races -----------------------------------------------------------------------------------------------------
async def test_nothing_starts_in_the_project_while_it_is_being_deleted(lab, monkeypatch):
    """Everything that could begin work is tried from inside the deletion, after the checks passed."""
    other = lab.registry.add(repository(lab.app.parent / 'other'))
    queued = lab.tasks.add(lab.pid, 'later')
    conversation, seen, real = lab.chat.conversation(lab.pid), {}, project_delete.remove_tree
    entered, resume = threading.Event(), threading.Event()

    def paused(path):
        entered.set()
        assert resume.wait(20)
        return real(path)

    monkeypatch.setattr(project_delete, 'remove_tree', paused)
    job = asyncio.create_task(asyncio.to_thread(delete, lab))
    assert await asyncio.to_thread(entered.wait, 20)
    try:
        assert lab.tasks.claim() is None
        for name, call in {
            'task': lambda: lab.tasks.add(lab.pid, 'new'), 'retry': lambda: lab.tasks.control(queued['id'], 'continue', None, 'x'),
            'again': lambda: delete(lab), 'status': lambda: lab.registry.update(
                lab.pid, lab.registry.get(lab.pid)['revision'], {'status': 'active'}),
            'add': lambda: lab.registry.add(lab.app), 'deploy': lambda: lab.pipeline.merge(str(lab.app), 'HEAD'),
        }.items():
            monkeypatch.setattr('ai_manager.pipeline.MERGE_WAIT', 0)
            with pytest.raises((ValueError, fence.Busy)) as error:
                call()
            seen[name] = str(error.value)
        with pytest.raises(ValueError, match='removed'):
            await lab.chat.submit(lab.pid, 'hello', conversation['id'])
        assert (await lab.pipeline.sync.attempt(lab.pid))['state'] == 'excluded'
        await lab.core.runner.watchdog()
        # Another project is not held up.
        started = lab.tasks.add(other['id'], 'elsewhere')
        assert lab.tasks.claim()['id'] == started['id']
    finally:
        resume.set()
    await job
    assert seen['add'].startswith('The project at this path is being deleted') and 'being deleted' in seen['status']
    assert not lab.app.exists() and lab.registry.get(lab.pid)['status'] == 'removed'


# ---- symbolic links and partial failures -----------------------------------------------------------------------
def test_symbolic_links_are_removed_and_never_followed(lab, tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep.txt').write_text('keep')
    (lab.app / 'dir-link').symlink_to(outside)
    (lab.app / 'file-link').symlink_to(outside / 'keep.txt')
    (lab.app / 'sub').mkdir()
    (lab.app / 'sub' / 'up').symlink_to('../../..')
    task = lab.tasks.add(lab.pid, 'old')
    lab.deletion.workspaces.mkdir()
    (lab.deletion.workspaces / task['id']).symlink_to(outside)
    delete(lab)
    assert not lab.app.exists() and (outside / 'keep.txt').read_text() == 'keep'
    assert not os.path.lexists(lab.deletion.workspaces / task['id'])


def test_the_project_folder_replaced_by_a_link_is_refused(lab, tmp_path):
    moved = tmp_path / 'moved'
    lab.app.rename(moved)
    lab.app.symlink_to(moved)
    with pytest.raises(ValueError, match='symbolic link'):
        delete(lab)
    assert (moved / 'shared.txt').exists()


def test_own_read_only_folders_are_deleted(lab):
    cache = lab.app / 'pkg' / 'mod'
    cache.mkdir(parents=True)
    (cache / 'file').write_text('x')
    cache.chmod(0o500)
    cache.parent.chmod(0o000)
    delete(lab)
    assert not lab.app.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
def test_partial_failure_reports_the_rest_and_can_be_retried(lab, monkeypatch):
    # A read-only folder this process may not reopen stands in for one that belongs to the worker user.
    monkeypatch.setattr(project_delete, 'unlock', lambda root: None)
    stuck = lab.app / 'stuck'
    stuck.mkdir()
    (stuck / 'kept.txt').write_text('x')
    stuck.chmod(0o500)
    waiting = lab.tasks.add(lab.pid, 'waiting')
    with pytest.raises(ValueError, match='only partly deleted') as error:
        delete(lab)
    assert 'app/stuck/kept.txt (Permission denied' in str(error.value)
    assert (stuck / 'kept.txt').exists() and not (lab.app / 'shared.txt').exists()
    project = next(p for p in lab.registry.list() if p['id'] == lab.pid)
    assert project['status'] == 'paused' and project['visible'] and not lab.registry.deleting(lab.pid)
    assert lab.tasks.get(waiting['id'])['state'] == 'failed'
    check = lab.deletion.check(lab.pid)
    assert 'only partly deleted' in check['previous_failure'] and items(check)['files']['examples'] == ['stuck/']
    stuck.chmod(0o700)
    delete(lab)
    assert not lab.app.exists() and lab.registry.get(lab.pid)['status'] == 'removed'


def test_an_unexpected_error_and_a_restart_bring_the_project_back_paused(lab, monkeypatch):
    def broken(path):
        raise RuntimeError('boom')

    monkeypatch.setattr(project_delete, 'remove_tree', broken)
    with pytest.raises(ValueError, match='stopped before it finished'):
        delete(lab)
    assert lab.registry.get(lab.pid)['status'] == 'paused' and not lab.registry.deleting(lab.pid)
    lab.deletion.begin([lab.registry.get(lab.pid)])  # the service stops here
    assert lab.registry.list() == []
    lab.deletion.recover()
    assert lab.registry.get(lab.pid)['status'] == 'paused'
    assert 'interrupted by a restart' in lab.deletion.check(lab.pid)['previous_failure']


def test_a_folder_that_is_already_gone_only_removes_the_entry(lab):
    subprocess.run(['rm', '-rf', str(lab.app)], check=True, timeout=30)
    check = lab.deletion.check(lab.pid)
    assert not check['exists'] and check['blocked'] is None
    delete(lab)
    assert lab.registry.list() == []


# ---- afterwards ------------------------------------------------------------------------------------------------
async def test_background_jobs_skip_the_deleted_project(lab):
    publish(lab)
    goals = Goals(lab.db, lab.registry, lab.settings.data_dir)
    goal = goals.create(lab.pid, 'Goal', 'text', ['done'])
    lab.db.run("INSERT INTO todos(id,project_id,title,created_at,updated_at) VALUES('t',?,'Later',1,1)", (lab.pid,))
    delete(lab)
    assert goals.get(goal['id'])['status'] == 'stopped'
    lab.core.runner.watchdog_at = 0
    await lab.core.runner.tick()
    await lab.chat.recover()
    await lab.chat.deliver_results()
    assert not lab.pipeline.sync.jobs and lab.pipeline.backups.job is None
    assert lab.registry.discover() == []
    with pytest.raises(ValueError, match='no longer exists'):  # also the manager's resume_project
        lab.registry.update(lab.pid, lab.registry.get(lab.pid)['revision'], {'status': 'active'})
    with pytest.raises(ValueError, match='removed'):
        await lab.pipeline.backups.push_now(lab.pid)
    from ai_manager.todos import Todos
    assert Todos(lab.db).list() == [] and len(Todos(lab.db).list(lab.pid)) == 1


async def test_same_path_can_be_added_again_and_works(lab):
    publish(lab)
    lab.db.set_setting('github_tier:' + lab.pid, 'offline')
    conversation = lab.chat.conversation(lab.pid)
    failed = lab.tasks.add(lab.pid, 'old')
    await run_next(lab)
    lab.pipeline.cancel()
    delete(lab)
    git(lab.app.parent, 'clone', '-q', '-b', 'main', str(lab.bare), str(lab.app))
    assert lab.registry.discover() == [] and lab.registry.list() == []  # only the owner brings it back
    project = lab.registry.add(lab.app)
    assert (project['id'], project['status'], project['visible']) == (lab.pid, 'active', True)
    assert project['repository'] == str(lab.bare) and project['github_tier'] is None
    assert lab.chat.conversation(lab.pid)['id'] == conversation['id']
    lab.db.set_setting('deploy_none:' + lab.pid, {'reason': 'test', 'digest': None})
    lab.tasks.control(failed['id'], 'continue', None, 'again')  # an old task gets a new workspace
    done = await run_next(lab)
    assert done['id'] == failed['id'] and done['state'] == 'done', done['blocker']


def test_wiki_works_again_after_the_folder_was_recreated(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    folder = settings.project_roots[0] / 'one'
    project = app.state.registry.add(folder)
    app.state.chat.conversation(project['id'])

    def wiki(command):
        response = browser.post('/api/chat', json={'project_id': project['id'], 'content': command})
        assert response.status_code == 200, response.text
        return browser.get('/api/history', params={'project_id': project['id']}).json()['messages'][-1]['content']

    assert 'saved' in wiki('/wiki create note.md\n# Old')
    assert browser.post(f"/api/projects/{project['id']}/delete", json={'path': str(folder), 'inside': []}).status_code == 200
    assert browser.post('/api/chat', json={'project_id': project['id'], 'content': '/wiki search Old'}).status_code == 409
    assert not folder.exists()
    folder.mkdir()
    assert browser.post('/api/projects', json={'path': str(folder)}).json()['status'] == 'active'
    assert 'saved' in wiki('/wiki create new.md\n# New')
    assert (folder / 'Wiki' / 'new.md').read_text().startswith('# New') and not (folder / 'Wiki' / 'note.md').exists()


def test_the_same_repository_can_be_imported_again(client, monkeypatch):
    browser, app, settings = client
    sign_in(browser, app, settings)
    real = subprocess.run

    def clone(argv, *args, **kwargs):
        if 'clone' in argv:
            folder = repository(Path(argv[-1]))
            git(folder, 'remote', 'add', 'origin', argv[-2])
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(github_projects.subprocess, 'run', clone)
    app.state.github_projects.pipeline.sync.tick = lambda: None
    app.state.github_projects.pipeline.backups.tick = lambda: None
    first = browser.post('/api/github/import', json={'url': 'https://github.com/octo/gamma'}).json()
    pid, folder = first['project']['id'], Path(first['path'])
    monkeypatch.setattr(app.state.project_deletion.pipeline.backups, 'credentials', None)
    assert browser.post(f'/api/projects/{pid}/delete', json={'path': str(folder), 'inside': []}).status_code == 200
    assert not folder.exists()
    second = browser.post('/api/github/import', json={'url': 'https://github.com/octo/gamma'}).json()
    assert second['cloned'] and second['project']['id'] == pid and second['project']['status'] == 'active'
    assert second['project']['github_tier'] == 'personal'
    # An offline project can take over the path of a deleted one as well.
    assert browser.post(f'/api/projects/{pid}/delete', json={'path': str(folder), 'inside': []}).status_code == 200
    offline = browser.post('/api/projects/offline', json={'name': 'gamma'}).json()
    assert offline['project']['status'] == 'active' and offline['project']['github_tier'] == 'offline'


# ---- what exists only here -------------------------------------------------------------------------------------
def test_everything_on_github_reports_nothing_and_is_complete(lab):
    publish(lab)
    check = lab.deletion.check(lab.pid)
    assert check['complete'] and set(items(check)) == {'deploy'}
    assert check['path'] == str(lab.app) and check['name'] == 'app' and check['blocked'] is None


def test_local_only_work_is_listed_and_bounded(lab):
    publish(lab)
    git(lab.app, 'checkout', '-qb', 'feature')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'one')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'two')
    git(lab.app, 'checkout', '-q', 'main')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'three')
    (lab.app / 'shared.txt').write_text('stashed')
    git(lab.app, 'stash')
    (lab.app / 'shared.txt').write_text('edited')
    (lab.app / '.gitignore').write_text('.env\nnode_modules/\nWiki/\n')
    for name in ('node_modules', 'Wiki'):
        (lab.app / name).mkdir()
        (lab.app / name / 'x.md').write_text('x')
    (lab.app / '.env').write_text('x')
    for number in range(30):
        (lab.app / f'new-{number:02}.txt').write_text('x')
    lab.tasks.add(lab.pid, 'waiting work')
    before = refs(lab.app), refs(lab.bare)
    check = lab.deletion.check(lab.pid)
    found = items(check)
    assert check['complete'], check['problems']
    assert found['commits']['title'] == '3 commits not on GitHub'
    assert sorted(found['commits']['examples']) == ['feature: 2 commits', 'main: 1 commit']
    assert found['stashes']['title'] == '1 stash' and found['changes']['examples'] == ['shared.txt']
    assert found['untracked']['count'] == 31 and len(found['untracked']['examples']) == local_only.EXAMPLES
    assert found['ignored']['examples'] == ['.env', 'Wiki/', 'node_modules/']
    assert found['queued']['examples'] == ['waiting work']
    assert (refs(lab.app), refs(lab.bare)) == before


def test_github_is_asked_and_not_an_old_tracking_copy(lab):
    publish(lab)
    git(lab.app, 'checkout', '-qb', 'feature')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'one')
    git(lab.app, 'push', '-q', 'origin', 'feature')
    assert 'commits' not in items(lab.deletion.check(lab.pid))
    git(lab.bare, 'branch', '-D', 'feature')  # deleted on GitHub; refs/remotes/origin/feature still says otherwise
    assert items(lab.deletion.check(lab.pid))['commits']['examples'] == ['feature: 1 commit']


def test_detached_commits_and_commits_only_github_has(lab, tmp_path):
    publish(lab)
    peer = tmp_path / 'peer'
    git(tmp_path, 'clone', '-q', '-b', 'main', str(lab.bare), str(peer))
    git(peer, 'commit', '--allow-empty', '-qm', 'remote only')
    git(peer, 'push', '-q', 'origin', 'main')
    git(lab.app, 'checkout', '-q', '--detach')
    git(lab.app, 'commit', '--allow-empty', '-qm', 'detached')
    check = lab.deletion.check(lab.pid)
    assert not check['complete'] and 'newer commits' in check['problems'][0]
    assert items(check)['commits']['examples'] == ['detached HEAD: 1 commit']


@pytest.mark.parametrize('case', ['none', 'elsewhere', 'offline'])
def test_no_github_copy_says_everything_is_local(lab, case):
    if case == 'elsewhere':
        git(lab.app, 'remote', 'add', 'origin', 'https://example.invalid/x.git')
    if case == 'offline':
        publish(lab)
        lab.db.set_setting('github_tier:' + lab.pid, 'offline')
    found = items(lab.deletion.check(lab.pid))
    assert 'no GitHub copy' in found['no-github']['title'] and found['commits']['title'] == '1 commit not on GitHub'


def test_a_check_that_cannot_finish_says_so(lab, monkeypatch):
    publish(lab)
    lab.bare.rename(lab.bare.with_name('gone.git'))
    check = lab.deletion.check(lab.pid)
    assert not check['complete'] and 'could not be reached' in check['problems'][0]
    lab.db.set_setting('github_tier:' + lab.pid, 'personal')  # no token saved: not reached either
    assert not lab.deletion.check(lab.pid)['complete']
    monkeypatch.setattr(local_only, 'LOCAL_SECONDS', 0.000001)
    check = lab.deletion.check(lab.pid)
    assert not check['complete'] and any('too long' in problem for problem in check['problems'])


def test_plain_folder_broken_repository_and_linked_working_folders(lab, tmp_path):
    plain = lab.app.parent / 'plain'
    plain.mkdir()
    (plain / 'notes.txt').write_text('x')
    check = lab.deletion.check(lab.registry.add(plain)['id'])
    assert check['complete'] and items(check)['files']['examples'] == ['notes.txt']
    git(lab.app, 'worktree', 'add', '-q', str(tmp_path / 'linked'))
    found = items(lab.deletion.check(lab.pid))
    assert found['worktrees']['examples'] == [str(tmp_path / 'linked')]
    (lab.app / '.git' / 'HEAD').write_text('broken')
    check = lab.deletion.check(lab.pid)
    assert not check['complete'] and 'could not read this repository' in check['problems'][0]


# ---- the endpoint ----------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_the_endpoint_needs_the_owner_csrf_and_what_the_dialog_showed(client):
    browser, app, settings = client
    folder = settings.project_roots[0] / 'one'
    pid = app.state.registry.add(folder)['id']
    url, body = f'/api/projects/{pid}/delete', {'path': str(folder), 'inside': []}
    assert browser.post(url, json=body).status_code == 401 and browser.get(url + '-check').status_code == 401
    sign_in(browser, app, settings)
    assert browser.post(url, json=body, headers={'X-CSRF-Token': 'bad'}).status_code == 403
    assert browser.post(url, json=body, headers={'X-Linko-Browser-Harness': '1'}).status_code == 403
    assert browser.post(url, json={'path': str(folder)}).status_code == 422
    wrong = browser.post(url, json={**body, 'inside': ['unknown']})
    assert wrong.status_code == 409 and 'Reopen the dialog' in wrong.json()['detail'] and folder.exists()
    check = browser.get(url + '-check').json()
    assert check['name'] == 'one' and check['path'] == str(folder)
    assert browser.post(url, json=body).json()['result'] == 'deleted' and not folder.exists()
    assert pid not in {p['id'] for p in browser.get('/api/portfolio').json()['projects']}


def test_restricted_instances_have_no_deletion(work):
    browser, app, settings = work
    project = browser.get('/api/portfolio').json()['projects'][0]
    url = f"/api/projects/{project['id']}/delete"
    assert browser.get(url + '-check').status_code == 403
    assert browser.post(url, json={'path': project['path'], 'inside': []}).status_code == 403
    with pytest.raises(ValueError, match='restricted instance'):
        app.state.project_deletion.delete(project['id'], project['path'], [])
    assert Path(project['path']).is_dir()


def test_a_restart_recovers_before_discovery(client):
    browser, app, settings = client
    from fake_codex import FakeServer
    from fastapi.testclient import TestClient

    from ai_manager.web import create_app
    pid = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    browser.__exit__(None, None, None)
    app.state.project_deletion.begin([app.state.registry.get(pid)])
    assert app.state.db.setting(DELETING + pid)['at'] <= time.time()
    restarted = create_app(settings, FakeServer(settings))
    with TestClient(restarted, base_url='http://localhost'):
        assert restarted.state.registry.get(pid)['status'] == 'paused'
    browser.__enter__()


def test_no_manager_action_can_delete_a_project():
    assert not [action for action in MANAGER_ACTIONS if 'delete' in action or 'remove' in action]
    for name in ('orchestration', 'admin_api', 'browser_agent', 'autonomy', 'core'):
        source = (Path(project_delete.__file__).parent / f'{name}.py').read_text()
        assert 'ProjectDeletion' not in source and 'import project_delete' not in source
