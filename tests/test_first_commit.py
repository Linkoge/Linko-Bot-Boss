"""Delivery while local main has no commit: disposable repositories and local bare remotes, never GitHub."""
import json
import subprocess

import pytest
from test_core import PASS, failing, git, run_next
from test_core import world as world_fixture

from ai_manager import first_commit, github_backup, github_sync, pipeline
from ai_manager.pipeline import EMPTY_TREES, Pipeline

world = world_fixture


@pytest.fixture
def empty(world, tmp_path):
    """The project folder is a repository on an unborn main, with an empty bare origin."""
    subprocess.run(['rm', '-rf', str(world.app)], check=True)
    world.app.mkdir()
    git(world.app, 'init', '-q', '-b', 'main')
    world.bare = tmp_path / 'origin.git'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(world.bare))
    git(world.app, 'remote', 'add', 'origin', str(world.bare))
    world.deployable(False)
    world.peer = tmp_path / 'peer'
    git(tmp_path, 'init', '-q', '-b', 'main', str(world.peer))
    git(world.peer, 'remote', 'add', 'origin', str(world.bare))
    return world


def commit(root, files, message='work'):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
        git(root, 'add', name)
    git(root, 'commit', '-qm', message)
    return git(root, 'rev-parse', 'HEAD')


def publish(world, files, message='someone else'):
    head = commit(world.peer, files, message)
    git(world.peer, 'push', '-q', 'origin', 'HEAD:main')
    return head


def writes(files, seen=None, then=None):
    async def action(root, prompt):
        head = commit(root, files)
        if seen is not None:
            seen.append((prompt, head))
        if then:
            then()
        return 'Did the requested work.'
    return action


def add(world, text='build it'):
    return world.tasks.add(world.project['id'], text)


def clean(world):
    return git(world.app, 'status', '--porcelain') == ''


def roots(world, ref='main'):
    return set(git(world.app, 'rev-list', '--max-parents=0', ref).split())


# ---- origin has history, local main has none -----------------------------------------------------------------------
@pytest.mark.smoke
async def test_worker_starts_from_origins_history_and_its_commit_is_delivered(empty):
    remote = publish(empty, {'app.py': 'x = 1\n', 'docs/a.md': 'a\n'})
    (empty.app / 'mine.txt').write_text('owner')
    seen = []
    empty.lab.actions.append(writes({'new.py': 'y = 2\n'}, seen))
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done' and done['merge']['state'] == 'merged', done['blocker']
    assert done['workspace_base'] == remote and 'note' not in seen[0][0]['workspace']
    assert git(empty.app, 'rev-list', 'main').split() == [seen[0][1], remote]
    assert (empty.app / 'docs/a.md').read_text() == 'a\n' and (empty.app / 'new.py').exists()
    assert git(empty.app, 'status', '--porcelain') == '?? mine.txt' and (empty.app / 'mine.txt').read_text() == 'owner'


async def test_a_stale_tracking_ref_is_not_trusted_and_an_unborn_master_takes_origins_main(empty):
    old = publish(empty, {'a': '1'})
    git(empty.app, 'fetch', '-q', 'origin', 'main:refs/remotes/origin/main')
    new = publish(empty, {'a': '2'})
    git(empty.app, 'symbolic-ref', 'HEAD', 'refs/heads/master')
    assert empty.pipeline.first.prepare(empty.project) == new != old
    assert git(empty.app, 'symbolic-ref', '--short', 'HEAD') == 'main' and clean(empty)
    assert git(empty.app, 'for-each-ref', '--format=%(refname)', 'refs/heads') == 'refs/heads/main'


async def test_origins_first_commit_during_the_work_is_kept_and_the_combination_is_checked(empty):
    remote, seen, checked = [], [], []

    def gate(root, base):
        checked.append((base, (root / 'theirs').exists()))
        return PASS

    empty.core.gate = gate
    empty.lab.actions.append(writes({'ours': '1\n'}, seen, lambda: remote.append(publish(empty, {'theirs': '2\n'}))))
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done' and done['merge']['state'] == 'merged', done['blocker']
    assert roots(empty) == {seen[0][1], remote[0]} and clean(empty)
    assert (empty.app / 'ours').exists() and (empty.app / 'theirs').exists()
    assert checked[-1] == (remote[0], True) and done['workspace_base'] == remote[0]


async def test_origins_first_commit_during_the_checks_is_seen_before_the_merge(empty):
    remote, checks = [], []

    def gate(root, base):
        checks.append(sorted(p.name for p in root.iterdir() if p.name != '.git'))
        if len(checks) == 2:  # the last check before the merge
            remote.append(publish(empty, {'theirs': '2\n'}))
        return PASS

    empty.core.gate = gate
    empty.lab.actions.append(writes({'ours': '1\n'}))
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done', done['blocker']
    assert remote[0] in roots(empty) and len(roots(empty)) == 2 and checks[-1] == ['ours', 'theirs']


async def test_conflicting_first_histories_go_back_to_the_worker(empty):
    seen = []
    empty.lab.actions.append(writes({'same': 'ours\n'}, seen, lambda: publish(empty, {'same': 'theirs\n'})))

    async def resolve(root, prompt):
        assert prompt['repair']['failed_checks'] == ['merge']
        (root / 'same').write_text('both\n')
        git(root, 'add', 'same')
        git(root, 'commit', '-qm', 'resolve')
        return 'Resolved the conflict between both versions.'

    empty.lab.actions.append(resolve)
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done' and done['rounds'] == 1, done['blocker']
    assert (empty.app / 'same').read_text() == 'both\n' and len(roots(empty)) == 2


async def test_local_files_that_differ_from_origins_history_stop_the_start_unchanged(empty):
    remote = publish(empty, {'same': 'x\n', 'differs': 'theirs\n'})
    (empty.app / 'same').write_text('x\n')
    (empty.app / 'differs').write_text('mine\n')
    add(empty)
    failed = await run_next(empty)
    assert failed['state'] == 'failed' and 'differs' in failed['blocker'] and 'same' not in failed['blocker']
    assert git(empty.app, 'for-each-ref', 'refs/heads/main', 'refs/heads/master') == '' and (empty.app / 'differs').read_text() == 'mine\n'
    (empty.app / 'differs').unlink()  # out of the way: the same task goes on
    empty.tasks.control(failed['id'], 'continue')
    assert (await run_next(empty))['state'] == 'done'
    assert git(empty.app, 'merge-base', '--is-ancestor', remote, 'main') == '' and clean(empty)


# ---- both sides empty ------------------------------------------------------------------------------------------------
@pytest.mark.smoke
@pytest.mark.parametrize('branch', ['main', 'master'])
async def test_first_checked_commit_is_exactly_the_new_branch(empty, monkeypatch, branch):
    git(empty.app, 'symbolic-ref', 'HEAD', 'refs/heads/' + branch)
    (empty.app / 'notes.txt').write_text('owner')
    (empty.app / 'staged.txt').write_text('owner staged')
    git(empty.app, 'add', 'staged.txt')
    seen = []
    empty.lab.actions.append(writes({'app.py': 'x = 1\n', 'dir/ü n.txt': 'y'}, seen))
    empty.lab.results += [failing(1), PASS]

    async def fix(root, prompt):
        assert git(empty.app, 'for-each-ref', 'refs/heads/main', 'refs/heads/master') == ''  # failed checks never start main
        git(root, 'commit', '-q', '--amend', '-m', 'fixed')
        seen.append((prompt, git(root, 'rev-parse', 'HEAD')))
        return 'Fixed the failing check.'

    empty.lab.actions.append(fix)
    task = add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done' and done['merge']['state'] == 'merged' and done['merge']['copies'] == [], done['blocker']
    assert done['workspace'] and task['id'] in done['workspace_branch'] and done['workspace_base'] == EMPTY_TREES['sha1']
    assert 'no commit yet' in seen[0][0]['workspace']['note']
    head = seen[1][1]
    assert git(empty.app, 'rev-parse', branch) == done['merge']['main'] == head
    assert git(empty.app, 'rev-list', '--count', branch) == '1' and (empty.app / 'dir/ü n.txt').read_text() == 'y'
    assert set(git(empty.app, 'status', '--porcelain').splitlines()) == {'?? notes.txt', '?? staged.txt'}
    assert (empty.app / 'staged.txt').read_text() == 'owner staged'
    # The ordinary backup publishes it, and the next task is an ordinary one.
    monkeypatch.setattr(github_backup, 'github_remote', lambda url: url == str(empty.bare))
    empty.pipeline.backups.tick()
    await empty.pipeline.backups.close()
    assert git(empty.bare, 'rev-parse', branch) == head
    assert not empty.db.setting(first_commit.PREFIX + empty.project['id'])
    add(empty, 'next')
    after = await run_next(empty)
    assert after['workspace_base'] == head and after['merge']['state'] == 'merged'


async def test_without_a_remote_the_repository_counts_as_local_only(empty):
    git(empty.app, 'remote', 'remove', 'origin')
    add(empty)
    done = await run_next(empty)
    assert done['merge']['state'] == 'merged' and git(empty.app, 'rev-list', '--count', 'main') == '1'


async def test_a_worker_that_commits_nothing_leaves_the_repository_empty(empty):
    async def nothing(root, prompt):
        return 'There was nothing to change here.'

    empty.lab.actions.append(nothing)
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done' and done['merge']['state'] == 'none'
    assert git(empty.app, 'for-each-ref', 'refs/heads/main', 'refs/heads/master') == ''


async def test_the_owners_differing_file_stays_and_the_task_version_is_saved_beside_it(empty):
    (empty.app / 'same.txt').write_text('equal')
    (empty.app / 'plan.txt').write_text('mine')
    seen = []
    empty.lab.actions.append(writes({'plan.txt': 'ai', 'same.txt': 'equal'}, seen))
    add(empty)
    done = await run_next(empty)
    assert done['merge']['copies'] == [{'path': 'plan.txt', 'copy': 'plan (AI version).txt'}]
    assert (empty.app / 'plan.txt').read_text() == 'mine' and (empty.app / 'plan (AI version).txt').read_text() == 'ai'
    assert git(empty.app, 'status', '--porcelain') == '?? plan.txt'
    assert git(empty.app, 'rev-parse', 'main^') == seen[0][1]


async def test_staged_content_that_exists_nowhere_else_is_never_dropped(empty):
    (empty.app / 'draft').write_text('one')
    git(empty.app, 'add', 'draft')
    (empty.app / 'draft').write_text('two')
    before = git(empty.app, 'ls-files', '-s')
    add(empty)
    failed = await run_next(empty)
    assert failed['state'] == 'failed' and 'staged files' in failed['blocker'] and failed['stage'] == 'merge'
    assert git(empty.app, 'ls-files', '-s') == before and git(empty.app, 'for-each-ref', 'refs/heads/main', 'refs/heads/master') == ''


def test_a_key_in_the_first_commit_is_still_found(empty):
    from ai_manager.core import fallback_summary, secret_check
    commit(empty.peer, {'config': 'ghp_' + 'x' * 36 + '\n'}, 'first words')
    base = EMPTY_TREES['sha1']
    assert secret_check(empty.peer, base)['check'] == 'secrets'
    assert 'first words' in fallback_summary(empty.peer, base) and 'config' in fallback_summary(empty.peer, base)


# ---- main is already there, or another writer is faster ----------------------------------------------------------------
async def test_an_initialized_branch_never_asks_the_remote(empty, monkeypatch):
    first = commit(empty.app, {'a': '1'})

    def refuse(*args):
        raise AssertionError('no remote check for a repository with history')

    monkeypatch.setattr(empty.pipeline.first, 'remote_main', refuse)
    add(empty)
    done = await run_next(empty)
    assert done['workspace_base'] == first and done['merge']['state'] == 'merged'
    assert git(empty.app, 'rev-list', 'main').split()[-1] == first


async def test_the_owners_first_commit_during_the_work_is_kept(empty):
    owner, seen = [], []
    empty.lab.actions.append(writes({'ours': '1'}, seen, lambda: owner.append(commit(empty.app, {'theirs': '2'}))))
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done', done['blocker']
    assert roots(empty) == {owner[0], seen[0][1]} and clean(empty)


async def test_a_first_commit_made_at_the_last_moment_wins_the_branch(empty, monkeypatch):
    owner, real = [], Pipeline._journal

    def journal(self, path):
        write = real(self, path)

        def racing(head, tree):
            write(head, tree)
            if not owner:
                owner.append(commit(empty.app, {'theirs': '2'}))
        return racing

    monkeypatch.setattr(Pipeline, '_journal', journal)
    empty.lab.actions.append(writes({'ours': '1'}))
    add(empty)
    done = await run_next(empty)
    assert done['state'] == 'done', done['blocker']
    assert owner[0] in roots(empty) and len(roots(empty)) == 2 and clean(empty)
    assert not (empty.pipeline.root / 'merge.json').exists()


async def test_unrelated_histories_stay_refused_for_ordinary_work(empty):
    commit(empty.app, {'a': '1'})
    other = commit(empty.peer, {'b': '1'})
    git(empty.app, 'fetch', '-q', str(empty.peer), 'main')
    with pytest.raises(ValueError, match='unrelated'):
        empty.pipeline.merge(empty.project['path'], other)


# ---- the remote gets its first commit just before the push --------------------------------------------------------------
@pytest.fixture
async def raced(empty, monkeypatch):
    monkeypatch.setattr(github_backup, 'github_remote', lambda url: url == str(empty.bare))
    empty.lab.actions.append(writes({'ours': '1', 'same': 'ours'}))
    add(empty)
    empty.ours = (await run_next(empty))['merge']['main']
    empty.theirs = publish(empty, {'theirs': '2', 'same': 'theirs'})
    return empty


async def push(world):
    world.db.run("UPDATE settings SET value=json_set(value,'$.retry_at',0) WHERE key LIKE 'github_backup:%'")
    world.pipeline.backups.tick()
    await world.pipeline.backups.close()
    return world.db.setting(github_backup.PREFIX + world.project['id'])


async def test_a_remote_started_before_the_push_is_joined_checked_and_then_pushed(raced):
    checked = []
    raced.core.gate = lambda root, base: checked.append((base, (root / 'theirs').exists())) or PASS
    assert (await push(raced))['state'] == 'pending'
    assert checked == [(raced.ours, True)]
    synced = await push(raced)
    head = git(raced.app, 'rev-parse', 'main')
    assert synced['state'] == 'synced' and git(raced.bare, 'rev-parse', 'main') == head
    assert roots(raced) == {raced.ours, raced.theirs} and clean(raced)
    assert (raced.app / 'same').read_text() == 'ours' and (raced.app / 'same (AI version)').read_text() == 'theirs'
    notice = raced.db.all("SELECT content FROM messages WHERE content LIKE 'GitHub got its own first commit%'")
    assert len(notice) == 1 and 'same (AI version)' in notice[0]['content']
    assert git(raced.app, 'worktree', 'list').count('first-commit-') == 0


async def test_a_combination_that_fails_its_checks_changes_neither_side_and_is_tried_a_bounded_number_of_times(raced):
    runs = []
    raced.core.gate = lambda root, base: runs.append(1) or failing(1)
    for _ in range(first_commit.JOINS + 2):
        assert (await push(raced))['state'] == 'needs-attention'
    assert len(runs) == first_commit.JOINS
    assert git(raced.app, 'rev-parse', 'main') == raced.ours and git(raced.bare, 'rev-parse', 'main') == raced.theirs


async def test_a_diverged_remote_without_a_worker_made_first_commit_is_not_joined(raced):
    raced.pipeline.first.forget(raced.project['id'])
    assert (await push(raced))['reason'] == 'remote-history-diverged'
    assert git(raced.app, 'rev-parse', 'main') == raced.ours


# ---- a remote that cannot be asked, interruption, sync ------------------------------------------------------------------
async def test_an_unreachable_remote_is_never_taken_for_empty_and_the_work_is_kept(empty):
    away = empty.bare.with_name('away.git')
    empty.lab.actions.append(writes({'ours': '1'}, then=lambda: empty.bare.rename(away)))
    task = add(empty)
    failed = await run_next(empty)
    assert failed['state'] == 'failed' and 'Could not check origin' in failed['blocker'] and failed['stage'] == 'merge'
    assert git(empty.app, 'for-each-ref', 'refs/heads/main') == ''
    kept = git(empty.app, 'rev-parse', failed['workspace_branch'])
    away.rename(empty.bare)
    turns = len(empty.lab.turns)
    empty.tasks.control(task['id'], 'continue')
    done = await run_next(empty)
    assert done['merge']['state'] == 'merged' and git(empty.app, 'rev-parse', 'main') == kept
    assert len(empty.lab.turns) == turns


async def test_an_unreachable_remote_stops_a_task_before_its_worker_starts(empty):
    git(empty.app, 'remote', 'set-url', 'origin', str(empty.bare) + '-missing')
    add(empty)
    failed = await run_next(empty)
    assert failed['state'] == 'failed' and 'Could not check origin' in failed['blocker'] and not empty.lab.turns


@pytest.mark.parametrize('created', [False, True])
async def test_an_interrupted_start_is_finished_or_retried(empty, monkeypatch, created):
    (empty.app / 'mine').write_text('owner')
    head = commit(empty.peer, {'a.txt': 'a' * 100, 'b/c.txt': 'c'})
    git(empty.app, 'fetch', '-q', str(empty.peer), 'main')

    def cut(root, branch, commit):
        (root / 'a.txt').write_text('a' * 10)  # cut while this file was written
        raise KeyboardInterrupt

    def cut_early(head, tree):
        real(head, tree)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if created:
            patch.setattr(pipeline, 'fill_folder', cut)
        else:
            real = empty.pipeline._journal(empty.project['path'])
            patch.setattr(empty.pipeline, '_journal', lambda path: cut_early)
        with pytest.raises(KeyboardInterrupt):
            empty.pipeline.merge(empty.project['path'], head)
    assert json.loads((empty.pipeline.root / 'merge.json').read_text())['head'] is None
    restarted = Pipeline(empty.db, empty.registry)
    restarted.recover_merge()
    assert not (restarted.root / 'merge.json').exists()
    assert bool(git(empty.app, 'for-each-ref', 'refs/heads/main')) == created
    assert restarted.merge(empty.project['path'], head)[:2] == (head, not created)
    assert git(empty.app, 'rev-parse', 'main') == head and (empty.app / 'a.txt').read_text() == 'a' * 100
    assert git(empty.app, 'status', '--porcelain') == '?? mine' and (empty.app / 'mine').read_text() == 'owner'


async def test_github_sync_starts_main_without_committing_staged_files(empty, monkeypatch):
    monkeypatch.setattr(github_sync, 'github_remote', lambda url: url == str(empty.bare))
    remote = publish(empty, {'a': '1'})
    (empty.app / 'staged').write_text('owner')
    git(empty.app, 'add', 'staged')
    result = await empty.pipeline.sync.attempt(empty.project['id'])
    assert result['state'] == 'updated' and result['commit'] == remote == git(empty.app, 'rev-parse', 'HEAD')
    assert git(empty.app, 'status', '--porcelain') == '?? staged'
    assert (await empty.pipeline.sync.attempt(empty.project['id']))['state'] == 'synced'


async def test_the_projects_own_token_is_used_and_never_shown(empty, monkeypatch):
    secret = 'token-' + 'z' * 20
    empty.db.set_setting('github_tier:' + empty.project['id'], 'coding')
    project = empty.registry.get(empty.project['id'])
    asked = []
    monkeypatch.setattr(first_commit, 'github_remote', lambda url: True)
    empty.pipeline.backups.credentials = lambda p: asked.append(p['github_tier']) or secret
    assert empty.pipeline.first.prepare(project) is None and asked == ['coding']
    git(empty.app, 'remote', 'set-url', 'origin', str(empty.bare) + '-missing')
    with pytest.raises(first_commit.RemoteUnknown) as error:
        empty.pipeline.first.prepare(project)
    assert secret not in str(error.value)
