"""Bounded, fast-forward-only incoming GitHub updates through the existing deploy queue."""
import asyncio
import re
import time
from contextlib import nullcontext

from . import fence
from .git_commands import GitError, git_bytes
from .github_backup import github_remote, https_remote, token_auth
from .push_diagnosis import OPERATIONS, diagnose_incoming, redact

PREFIX = 'github_sync:'
SAVE_MESSAGE = 'Save local changes in project folder before merging task'
FETCH_ATTEMPTS = 2
BUSY_NOTE_SECONDS = 1800  # a transient busy skip is only surfaced after this long


def failure(operation, error, secrets=(), attempts=1):
    """One persisted shape for every failed incoming step: which operation failed and the redacted cause."""
    if isinstance(error, GitError):
        found = diagnose_incoming(operation, error.output, secrets, attempts)
    else:
        text = redact(str(error), secrets)[:200]
        found = {'cause': 'unexpected-error', 'excerpt': [],
                 'message': f'GitHub {OPERATIONS.get(operation, operation)} failed unexpectedly ({type(error).__name__})' + (f': {text}' if text else '.')}
    return {'state': 'warning', 'operation': operation, 'cause': found['cause'], 'reason': found['message'],
            'excerpt': found['excerpt']}


class GitHubSync:
    def __init__(self, pipeline, interval=300):
        self.pipeline = pipeline
        self.db, self.registry = pipeline.db, pipeline.registry
        self.interval = max(10, interval)
        self.jobs, self.prepared, self.due = {}, {}, {}

    def status(self, project_id):
        return self.statuses([project_id])[project_id]

    def statuses(self, project_ids):
        """The saved sync status of each project, read over one connection."""
        saved = self.db.settings(PREFIX + project_id for project_id in project_ids)
        return {project_id: self.noted(saved.get(PREFIX + project_id, {})) for project_id in project_ids}

    @staticmethod
    def noted(saved):
        since = saved.get('busy_since')
        if since and saved.get('state') != 'busy' and time.time() - since > BUSY_NOTE_SECONDS:
            return {**saved, 'busy_note': saved.get('busy_reason') or 'Update deferred.'}
        return saved

    def ready(self, project_id, ticket):
        """Called before claiming work; the fetch runs off the scheduler thread."""
        if self.pipeline.pending():
            return False
        project = self.registry.get(project_id)
        if self.pipeline.restricted or self.pipeline.backups.offline(project_id):
            return True
        try:
            remote = git_bytes(project['path'], 'remote', 'get-url', 'origin').decode().strip()
        except GitError:
            return True
        if not github_remote(remote):
            return True
        job = self.jobs.get(project_id)
        if job and not job.done():
            return False
        if self.prepared.get(project_id) == ticket:
            return True
        self.start(project_id, preparing=ticket)
        return False

    def consumed(self, project_id):
        self.prepared.pop(project_id, None)

    def start(self, project_id, preparing=None):
        job = self.jobs.get(project_id)
        if job and not job.done():
            return job
        self.jobs[project_id] = asyncio.create_task(self.attempt(project_id, preparing))
        return self.jobs[project_id]

    def tick(self):
        if self.pipeline.restricted or self.pipeline.pending():
            return
        for project in self.registry.list():
            pid = project['id']
            if (project.get('github_tier') != 'offline' and time.time() >= self.due.get(pid, 0)
                    and not self.db.one("SELECT 1 FROM tasks WHERE project_id=? AND state='running'", (pid,))):
                self.start(pid)

    async def attempt(self, project_id, preparing=None):
        try:
            result = await asyncio.to_thread(self.pull, project_id)
        except Exception as error:
            result = failure('update', error)
        now = time.time()
        previous = self.db.setting(PREFIX + project_id, {})
        if result.get('state') == 'busy':
            if previous.get('state') and previous['state'] != 'busy':
                # Keep the last real status; record the busy attempt separately.
                saved = {**previous, 'busy_since': previous.get('busy_since') or now, 'busy_reason': result.get('reason'),
                         'attempted_at': now}
            else:
                saved = {**result, 'busy_since': previous.get('busy_since') or now, 'attempted_at': now}
        else:
            saved = {**result, 'attempted_at': now}
        self.db.set_setting(PREFIX + project_id, saved)
        self.due[project_id] = time.time() + self.interval
        if preparing is not None and result.get('state') != 'busy':
            self.prepared[project_id] = preparing
        return result

    def pull(self, project_id):
        project = self.registry.get(project_id)
        if self.pipeline.restricted or self.pipeline.backups.offline(project_id):
            return {'state': 'excluded', 'reason': 'Offline or restricted project; no GitHub sync.'}
        if project['status'] == 'removed':  # read after the job was registered: see project_delete.py settle()
            return {'state': 'excluded', 'reason': 'Project was removed.'}
        root = self.registry.allowed_path(project['path'])
        def git(*args, **kwargs):
            return git_bytes(root, *args, **kwargs).decode().strip()
        try:
            remote = git('remote', 'get-url', 'origin')
        except GitError:
            return {'state': 'excluded', 'reason': 'No GitHub origin.'}
        if not github_remote(remote):
            return {'state': 'excluded', 'reason': 'No GitHub origin.'}
        step, token, attempts = 'inspect', None, 1
        try:
            state = self.status(project_id)
            # Preserve the divergence latch even while work is active or the checkout is dirty.
            if state.get('state') == 'diverged':
                local = git('rev-parse', 'main')
                remote_head = git('rev-parse', 'refs/remotes/origin/main')
                if (git_bytes(root, 'merge-base', '--is-ancestor', local, remote_head, check=False).returncode
                        and git_bytes(root, 'merge-base', '--is-ancestor', remote_head, local, check=False).returncode):
                    return state
            if self.pipeline.pending() or self.db.one(
                    "SELECT 1 FROM tasks WHERE project_id=? AND state='running'", (project_id,)):
                return {'state': 'busy', 'reason': 'Work or deploy is active; update deferred.'}
            token = self.pipeline.backups.credentials(project) if project.get('github_tier') else None
            # Fetch off the checkout fence: an unreachable host cannot hold other projects' queues.
            destination = https_remote(remote) if token else remote
            step = 'fetch'
            with (token_auth(token) if token else nullcontext(None)) as env:
                for attempt in range(FETCH_ATTEMPTS):
                    attempts = attempt + 1
                    try:
                        git('fetch', '--quiet', '--no-tags', '--recurse-submodules=no', destination,
                            'refs/heads/main:refs/remotes/origin/main', env=env)
                        break
                    except GitError as error:
                        if diagnose_incoming('fetch', error.output, [token], attempts)['cause'] == 'missing-main':
                            return self.without_main(root, destination, env)
                        if attempts == FETCH_ATTEMPTS:
                            raise
                step, attempts = 'refs', 1
            with fence.hold(self.db.path.parent, exclusive=True):
                if self.pipeline.pending() or self.db.one(
                        "SELECT 1 FROM tasks WHERE project_id=? AND state='running'", (project_id,)):
                    return {'state': 'busy', 'reason': 'Work or deploy is active; update deferred.'}
                self.pipeline._recover_merge(root)  # never save a half-written merge as local changes
                if fence.unborn_branch(root):  # nothing local to merge or save: main starts at GitHub's history
                    step = 'merge'
                    self.pipeline.first.start(root, git('rev-parse', 'refs/remotes/origin/main'))
                    step = 'deploy'
                    deployment = self.pipeline._request(project_id, 'github-sync', None, None, 'Pulled GitHub updates')
                    return {'state': 'updated', 'commit': git('rev-parse', 'refs/heads/main'),
                            'reason': "Started local main from GitHub's history; " +
                            ('deploy queued.' if deployment.get('id') else 'no deploy setup.')}
                branch = git_bytes(root, 'symbolic-ref', '--short', 'HEAD', check=False)
                if branch.stdout.decode().strip() != 'main':
                    current = redact(branch.stdout.decode().strip(), generic=False)[:80]
                    return {'state': 'warning', 'cause': 'not-on-main',
                            'reason': (f"Checkout is on '{current}', not main; update skipped." if current
                                       else 'Checkout has a detached HEAD, not main; update skipped.')}
                saved = False
                if git('status', '--porcelain', '--untracked-files=no'):
                    # Tracked edits, deletions and renames are committed on main (the task-merge path); untracked
                    # and ignored files are never touched.
                    step = 'save'
                    from .pipeline import IDENTITY  # imported late: pipeline imports this module
                    git('add', '-u')
                    git(*IDENTITY, 'commit', '-m', SAVE_MESSAGE)
                    saved, step = True, 'refs'
                local, target = git('rev-parse', 'main'), git('rev-parse', 'refs/remotes/origin/main')
                if local == target:
                    return {'state': 'synced', 'reason': 'Up to date with GitHub.'}
                if git_bytes(root, 'merge-base', '--is-ancestor', target, local, check=False).returncode == 0:
                    return {'state': 'ahead', 'reason': 'Local main is ahead; waiting for verified GitHub push.'}
                if git_bytes(root, 'merge-base', '--is-ancestor', local, target, check=False).returncode and saved:
                    step = 'merge'
                    from .pipeline import merge_into_main  # imported late: pipeline imports this module
                    _, _, copies = merge_into_main(root, target)
                    step = 'deploy'
                    deployment = self.pipeline._request(project_id, 'github-sync', None, None, 'Pulled GitHub updates')
                    note = f' {len(copies)} conflicting file(s) kept, incoming saved as "(AI version)" copies.' if copies else ''
                    return {'state': 'updated', 'commit': git('rev-parse', 'HEAD'), 'copies': copies,
                            'reason': 'Saved local changes and pulled GitHub updates.' + note + (
                                ' Deploy queued.' if deployment.get('id') else ' No deploy setup.')}
                if git_bytes(root, 'merge-base', '--is-ancestor', local, target, check=False).returncode:
                    return {'state': 'diverged', 'local': local, 'remote': target,
                            'reason': 'Out of sync with GitHub, needs attention: both main branches have moved.'}
                step = 'merge'
                try:
                    git('merge', '--ff-only', '--no-overwrite-ignore', target)
                except GitError as error:
                    if not re.search(r'(?i)untracked working tree files|ignored', error.output):
                        raise
                    # An untracked/ignored file is in the way: keep it, save the incoming file as an AI version.
                    from .pipeline import merge_into_main
                    merge_into_main(root, target)
                step = 'deploy'
                deployment = self.pipeline._request(project_id, 'github-sync', None, None, 'Pulled GitHub updates')
                return {'state': 'updated', 'commit': target, 'reason': 'Pulled GitHub updates; ' +
                        ('deploy queued.' if deployment.get('id') else 'no deploy setup.')}
        except fence.Busy:
            return {'state': 'busy', 'reason': 'Checkout is busy; update deferred.'}
        except Exception as error:
            return failure(step, error, [token], attempts)

    def without_main(self, root, destination, env):
        """The remote has no main: an empty remote needs nothing (the backup push creates main); another default
        branch gets one plain line. Never renames or deletes remote branches."""
        listing = git_bytes(root, 'ls-remote', '--symref', destination, env=env).decode()
        heads = [line.split('\t', 1)[1] for line in listing.splitlines() if line.split('\t', 1)[-1].startswith('refs/heads/')]
        if not heads:
            return {'state': 'synced', 'reason': 'GitHub repository is empty; the first backup push creates main.'}
        default = re.search(r'^ref: refs/heads/(\S+)\tHEAD$', listing, re.M)
        name = redact(default[1] if default else heads[0].removeprefix('refs/heads/'), generic=False)[:80]
        return {'state': 'warning', 'cause': 'remote-default-branch',
                'reason': f"GitHub's default branch is '{name}', not main; nothing to pull."}

    async def close(self):
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)
