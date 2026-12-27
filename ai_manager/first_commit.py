"""Delivery while local main has no commit. Contract: README.md, "Repositories without a commit".

prepare() gives an empty local main the history of the remote, or reports that both are empty; the first worker commit
that passes its checks then becomes main itself (pipeline.start_main). Another writer can publish a first commit to the
remote before the backup push: join() combines the two histories. The remote is always asked itself, never judged from an
old tracking ref, and one that cannot be asked is an error, never "empty". Nothing is forced.
"""
import logging
import subprocess
import tempfile
from contextlib import nullcontext
from pathlib import Path

from . import fence, permissions
from .git_commands import GitError, git_bytes
from .github_backup import github_remote, https_remote, token_auth
from .push_diagnosis import diagnose_incoming, redact

PREFIX = 'first_commit:'  # per project: the worker commit that started main, until a push is verified
ATTEMPTS = 2
JOINS = 3  # combinations tried for one first commit
NAMES = ('main', 'master')
WAIT = 30

log = logging.getLogger(__name__)


class RemoteUnknown(ValueError):
    """The remote could not be asked, so it must not be taken for empty."""


class FirstCommit:
    def __init__(self, pipeline):
        self.pipeline, self.db, self.registry = pipeline, pipeline.db, pipeline.registry
        self.check = None  # check(root, base), set by Core

    def remote_main(self, project, names=NAMES):
        """Fetch the remote's main (else master) now. Returns its commit, or None when there is no such history."""
        root = self.registry.allowed_path(project['path'])
        if self.pipeline.backups.offline(project['id']):
            return None
        origin = git_bytes(root, 'remote', 'get-url', 'origin', check=False)
        if origin.returncode:
            return None
        url, token = origin.stdout.decode().strip(), None
        try:
            if project.get('github_tier') and github_remote(url):
                if self.pipeline.backups.credentials is None:
                    raise ValueError('GitHub settings unavailable')
                token = self.pipeline.backups.credentials(project)
        except ValueError as error:
            raise RemoteUnknown('Could not check origin for existing history: ' + redact(str(error))[:200]) from None
        address = https_remote(url) if token else url
        with (token_auth(token) if token else nullcontext(None)) as env:
            for attempt in range(1, ATTEMPTS + 1):
                try:
                    listing = git_bytes(root, 'ls-remote', address, *('refs/heads/' + n for n in names), env=env)
                    found = {line.split('\t', 1)[1] for line in listing.decode().splitlines() if '\t' in line}
                    ref = next((r for n in names if (r := 'refs/heads/' + n) in found), None)
                    if not ref:
                        return None
                    tracking = 'refs/remotes/origin/' + ref.removeprefix('refs/heads/')
                    git_bytes(root, 'fetch', '--quiet', '--no-tags', '--recurse-submodules=no', address,
                              '+' + ref + ':' + tracking, env=env)
                    return git_bytes(root, 'rev-parse', '--verify', tracking + '^{commit}').decode().strip()
                except GitError as error:
                    if attempt == ATTEMPTS:
                        cause = diagnose_incoming('fetch', error.output, [token], attempt)['message']
                        raise RemoteUnknown('Could not check origin for existing history, so main was not started. '
                                            'Finished work is kept on its branch; retry when origin can be reached. '
                                            + cause) from None

    def prepare(self, project):
        """Local main's commit, first taken from the remote when only that has one. None: neither side has a commit."""
        from .pipeline import git  # imported late: pipeline imports this module
        root = Path(self.registry.allowed_path(project['path']))
        while fence.unborn_branch(root):
            target = self.remote_main(project)
            if not target:
                return None
            with fence.hold(self.db.path.parent, exclusive=True, wait=WAIT):
                if self.pipeline.pending():
                    raise fence.Busy('a deploy is pending')
                if fence.unborn_branch(root):
                    self.start(root, target)
        return git(root, 'rev-parse', 'refs/heads/' + fence.main_branch(root))

    def start(self, root, target):
        """Start local main at the fetched remote commit; the caller holds the checkout fence."""
        from .pipeline import start_main
        ref = git_bytes(root, 'for-each-ref', '--format=%(refname)', '--points-at', target, 'refs/remotes/origin/main')
        self.pipeline._recover_merge(root)
        with permissions.git_lock(root):
            start_main(root, 'main' if ref.strip() else 'master', target, self.pipeline._journal(root))
            (self.pipeline.root / 'merge.json').unlink(missing_ok=True)
            permissions.normalize(root)

    def project(self, path):
        row = self.db.one('SELECT id FROM projects WHERE path=?', (str(path),))
        return self.registry.get(row['id']) if row else None

    def recheck(self, path):
        """Right before a first commit is merged: the remote may have got one while the checks ran."""
        if fence.unborn_branch(path) and (project := self.project(path)) and self.remote_main(project):
            from .pipeline import MainMoved
            raise MainMoved('origin got its first commit since the task was tested')

    def remember(self, path, commit):
        if project := self.project(path):
            self.db.set_setting(PREFIX + project['id'], {'commit': commit, 'joins': 0})

    def forget(self, project_id):
        if self.db.setting(PREFIX + project_id):
            self.db.run('DELETE FROM settings WHERE key=?', (PREFIX + project_id,))

    def join(self, project):
        """The remote got an unrelated first commit just before ours was pushed: combine both, check, merge normally.

        True: main now contains both and the next push can go; None: busy, try again later; False: not this case, or
        the combination failed, and the owner is told as for any diverged remote."""
        from .pipeline import MainMoved, bring_in, git
        saved = self.db.setting(PREFIX + project['id'])
        if not saved or not self.check:
            return False
        root = Path(self.registry.allowed_path(project['path']))
        try:
            branch = fence.main_branch(root)
            head = git(root, 'rev-parse', 'refs/heads/' + branch)
            target = self.remote_main(project, (branch,))
            if (not target or git(root, 'merge-base', '--is-ancestor', saved['commit'], head, check=False).returncode
                    or git(root, 'merge-base', head, target, check=False).returncode != 1):  # 1: no common history
                return False
            if saved['joins'] >= JOINS:
                return False
            if self.pipeline.pending():
                return None
            self.db.set_setting(PREFIX + project['id'], {**saved, 'joins': saved['joins'] + 1})
            with tempfile.TemporaryDirectory(prefix='first-commit-', dir=self.db.path.parent) as folder:
                work = Path(folder) / 'work'
                git(root, 'worktree', 'add', '--quiet', '--detach', str(work), head)
                try:
                    combined, _, copies = bring_in(work, head, target, unrelated=True)
                    result = self.check(work, head)
                finally:
                    git(root, 'worktree', 'remove', '--force', str(work), check=False)
            if not result['ok']:
                log.warning('%s: the combination with the first commit on GitHub fails its checks: %s',
                            project['id'], result['failures'][:3])
                return False
            _, _, details = self.pipeline.merge(
                project['path'], combined, (project['id'], 'github-sync', None, None, "Joined GitHub's first commit"),
                fast_forward=True)
            copies += (details or {}).get('copies', [])
        except (fence.Busy, MainMoved):
            return None
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            log.warning('%s: could not join the first commit on GitHub: %s', project['id'], error)
            return False
        self.pipeline.backups.notice(project['id'], 'joined-' + target, (
            "GitHub got its own first commit before this project's first one was pushed. Both histories are kept on main."
            + ''.join(f" {c['path']}: this project's version is kept" + (f", GitHub's is saved as {c['copy']}." if c['copy'] else '.')
                      for c in copies)))
        return True
