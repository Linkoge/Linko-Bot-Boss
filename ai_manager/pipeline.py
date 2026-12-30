"""Merge into main and the deploy request/result protocol. Contract: README.md.

The worker (core.py) merges a passed branch into main (one merge at a time across projects), then asks the single
deploy script (scripts/deploy.py) to deploy main when the project has a saved setup. The script itself waits for idle, backs up,
restarts, health-checks and rolls back; this module only writes its request file and reports its short result. A pending
request holds new work and merges for at most DEPLOY_WAIT seconds. No AI call decides anything here.
"""
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from . import fence, permissions
from .db import new_id
from .deploy_auto import SETUP_FILE, read_proposal
from .deploy_setup import validate_setup
from .fence import Busy, main_branch, unborn_branch
from .first_commit import FirstCommit
from .github_backup import GitHubBackup
from .github_sync import GitHubSync

RESTRICTED = 'Not available on a restricted instance'
NO_SETUP = 'no deploy setup; a Create deploy setup task is queued automatically'
MERGE_WAIT = 30  # seconds a merge waits for another project's merge to leave the checkout fence
DEPLOY_WAIT = 1800  # a pending deploy request holds the queue at most this long, then it is withdrawn
IDENTITY = ['-c', 'user.name=Linko Bot Boss', '-c', 'user.email=bot-boss@linko.invalid']

log = logging.getLogger(__name__)


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(value, indent=2))
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def git(root, *args, check=True, env=None, input=None):
    result = subprocess.run(['git', '-C', str(root), '-c', 'core.sharedRepository=group', *args], capture_output=True, text=True, timeout=120,
                            env={**os.environ, 'LC_ALL': 'C', **(env or {})}, input=input)
    if check and result.returncode:
        raise ValueError('git ' + args[0] + ' failed: ' + (result.stderr or result.stdout).strip()[:300])
    return result.stdout.strip() if check else result


# Git knows the empty tree without storing it. It is the workspace base of a task that began before any commit existed.
EMPTY_TREES = {'sha1': '4b825dc642cb6eb9a060e54bf8d69288fbee4904',
               'sha256': '6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321'}


def empty_tree(root):
    return EMPTY_TREES[git(root, 'rev-parse', '--show-object-format')]


def from_nothing(base):
    return base in EMPTY_TREES.values()


def since(base):
    """The revision range of a branch's own commits: every commit when it began without one."""
    return 'HEAD' if from_nothing(base) else base + '..HEAD'


def merge_tree(root, head, commit, base=None, unrelated=False):
    """Preview without changing either checkout; names are NUL-delimited, including Unicode."""
    result = git(root, 'merge-tree', '--write-tree', '--name-only', '-z', *(['--merge-base=' + base] if base else []),
                 *(['--allow-unrelated-histories'] if unrelated else []), head, commit, check=False)
    if result.returncode not in {0, 1}:
        raise ValueError('Could not preview merge: ' + (result.stderr or result.stdout).strip()[:300])
    tree, *fields = result.stdout.split('\0')
    paths = []
    for path in fields:
        if not path:
            break
        paths.append(path)
    return tree, paths


def tree_files(root, tree):
    entries = git(root, 'ls-tree', '-r', '-z', '--full-tree', tree, check=False)
    if entries.returncode:
        raise ValueError('Could not read merge tree')
    files = {}
    for entry in entries.stdout.split('\0'):
        if entry:
            metadata, path = entry.split('\t', 1)
            mode, _, oid = metadata.split()
            files[path] = (mode, oid)
    return files


def overlaps(left, right):
    return left == right or left.startswith(right + '/') or right.startswith(left + '/')


def saved_copies(root, head, commit):
    """Recover the report after a retry/restart between the Git merge and the chat transaction."""
    message = git(root, 'log', '-1', '--format=%B', '--fixed-strings',
                  '--grep=AI task commit: ' + commit, head)
    for line in message.splitlines():
        if line.startswith('AI conflict copies: '):
            return json.loads(line.removeprefix('AI conflict copies: '))
    return []


class MainMoved(ValueError):
    """fast_forward merge: main moved past the commit's tested base (another parallel task merged first)."""


def on_main(root):
    """Put the project folder on its main branch, with local edits of tracked files saved as a commit. Returns main's head."""
    branch = main_branch(root)
    if git(root, 'symbolic-ref', '-q', '--short', 'HEAD', check=False).stdout.strip() != branch:
        git(root, 'checkout', '--quiet', '--no-overwrite-ignore', branch)
    if git(root, 'status', '--porcelain', '--untracked-files=no'):
        git(root, 'add', '-u')
        git(root, *IDENTITY, 'commit', '-m', 'Save local changes in project folder before merging task')
    return git(root, 'rev-parse', 'HEAD')


class RevertConflict(ValueError):
    """A merge cannot be taken back cleanly; nothing was changed."""


def merge_commit(root, commit, head):
    """The merge commit on main that brought in `commit`, or None."""
    for line in git(root, 'rev-list', '--first-parent', '--merges', '--parents', '-n', '500', head).splitlines():
        merged, *parents = line.split()
        if commit in parents[1:]:
            return merged
    return None


def revert_merge(root, merged, journal=lambda head, tree: None):
    """Take merge commit `merged` back with one new `git revert` commit; history is never rewritten.

    Returns (head, changed); changed is False when main no longer has the merge (a deploy rollback removed it, or it was
    already reverted). RevertConflict when later changes overlap: checked on a preview, so the folder is not touched."""
    root = Path(root)
    head = on_main(root)
    if git(root, 'merge-base', '--is-ancestor', merged, head, check=False).returncode or git(
            root, 'log', '-1', '--format=%H', '--fixed-strings', '--grep=This reverts commit ' + merged, merged + '..' + head):
        return head, False
    tree, conflicts = merge_tree(root, head, merged + '^1', base=merged)
    if conflicts:
        raise RevertConflict('later changes touch the same lines in ' + ', '.join(conflicts[:5])
                             + (f' and {len(conflicts) - 5} more' if len(conflicts) > 5 else ''))
    old, new = tree_files(root, head), tree_files(root, tree)
    if old == new:
        return head, False
    if blocked := [p for p in new if p not in old and os.path.lexists(root / p)]:
        raise RevertConflict('a local file is in the way: ' + ', '.join(sorted(blocked)[:5]))
    journal(head, tree)
    done = git(root, *IDENTITY, 'revert', '--no-edit', '-m', '1', merged, check=False)
    if done.returncode:
        git(root, 'revert', '--abort', check=False)
        raise RevertConflict((done.stderr or done.stdout).strip()[:300])
    return git(root, 'rev-parse', 'HEAD'), True


def merge_into_main(root, commit, fast_forward=False, journal=lambda head, tree: None, own_commit=False):
    """Return (head, changed, copies), keeping the folder's conflicting files untouched. Never forces.

    fast_forward: only a commit that already contains main merges (it was tested on exactly this main); otherwise
    MainMoved is raised and nothing changes, so the task brings the new main in and is tested again.
    journal(head, tree) is called right before Git writes the folder (Pipeline.recover_merge).
    own_commit: always write a merge commit, so exactly this merge can be reverted later (revert_merge).
    A main without any commit starts at `commit` itself (start_main)."""
    root = Path(root)
    commit = git(root, 'rev-parse', '--verify', commit + '^{commit}')
    if (branch := unborn_branch(root)) and (started := start_main(root, branch, commit, journal, copy_collisions=True)):
        return started[0], True, started[1]
    head = on_main(root)
    if git(root, 'merge-base', '--is-ancestor', commit, head, check=False).returncode == 0:
        return head, False, saved_copies(root, head, commit)
    if fast_forward and git(root, 'merge-base', '--is-ancestor', head, commit, check=False).returncode:
        raise MainMoved('main moved since the task was tested')
    return bring_in(root, head, commit, journal, own_commit)


def bring_in(root, head, commit, journal=lambda head, tree: None, own_commit=False, unrelated=False):
    """Merge `commit` into the checkout at `head`; see merge_into_main. unrelated: the two share no history
    (FirstCommit.join only)."""
    tree, conflicts = merge_tree(root, head, commit, unrelated=unrelated)
    main, task, merged = (tree_files(root, ref) for ref in (head, commit, tree))
    # Include ignored paths: Git's ort strategy can overwrite them even with --no-overwrite-ignore.
    local_files = git(root, 'ls-files', '--others', '-z', check=False)
    if local_files.returncode:
        raise ValueError('Could not list local untracked files')
    untracked = [p for p in local_files.stdout.split('\0') if p]
    collisions = {path for path in merged if any(overlaps(path, local) for local in untracked)
                  or (path not in main and os.path.lexists(root / path))}
    conflicts = sorted(set(conflicts) | collisions)
    if not conflicts:
        journal(head, tree)
        git(root, *IDENTITY, 'merge', '--no-edit', '--no-overwrite-ignore', *(['--no-ff'] if own_commit else []),
            *(['--allow-unrelated-histories'] if unrelated else []), commit)
        return git(root, 'rev-parse', 'HEAD'), True, []

    resolved, copies = keep_both(root, main, task, merged, conflicts, untracked, commit, [head, commit])
    journal(head, tree_of(root, resolved))
    git(root, *IDENTITY, 'merge', '--ff-only', '--no-overwrite-ignore', resolved)
    return git(root, 'rev-parse', 'HEAD'), True, copies


def tree_of(root, commit):
    return git(root, 'rev-parse', commit + '^{tree}')


def keep_both(root, main, task, merged, conflicts, untracked, commit, parents):
    """A commit whose conflicting paths keep main's (or the folder's) version, with the task's saved as an AI version
    beside it. Written without touching the folder. Returns (commit, copies)."""
    merged = dict(merged)
    reserved = set(main) | set(task) | set(merged) | set(untracked)
    copies = []
    for path in conflicts:
        merged.pop(path, None)
        if path in main:
            merged[path] = main[path]
        copy = None
        if path in task:
            original = Path(path)
            number = 1
            while True:
                suffix = ' (AI version)' + (f' {number}' if number > 1 else '')
                candidate = str(original.with_name(original.stem + suffix + original.suffix))
                if not any(overlaps(candidate, name) for name in reserved) and not os.path.lexists(root / candidate):
                    break
                number += 1
            # A file obstructing a parent directory has no adjacent child path. Fail before touching the checkout.
            if any(os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir())
                   for parent in (root / candidate).parents if parent != root and root in parent.parents):
                raise ValueError('Cannot save AI copy below a local file: ' + path)
            copy = candidate
            reserved.add(copy)
            merged[copy] = task[path]
        copies.append({'path': path, 'copy': copy})

    # Resolve in a disposable index. No conflict markers, untracked files or task deletions touch the folder.
    with tempfile.TemporaryDirectory(prefix='linko-merge-') as temp:
        env = {'GIT_INDEX_FILE': str(Path(temp) / 'index')}
        git(root, 'read-tree', '--empty', env=env)
        entries = ''.join(f'{mode} {oid}\t{path}\0' for path, (mode, oid) in sorted(merged.items()))
        git(root, 'update-index', '-z', '--index-info', env=env, input=entries)
        tree = git(root, 'write-tree', env=env)
    listing = '\n'.join(f"- {item['path']} -> {item['copy'] or '(user version kept; AI deleted)'}" for item in copies)
    message = ('Merge task; preserve user files and save AI versions\n\n' + listing +
               '\n\nAI task commit: ' + commit + '\nAI conflict copies: ' + json.dumps(copies, ensure_ascii=False))
    parents = [part for parent in parents for part in ('-p', parent)]
    return git(root, *IDENTITY, 'commit-tree', tree, *parents, input=message + '\n'), copies


def in_the_way(root, path, mode, oid):
    """True when the folder already has something else where a commit's file belongs; the same content is not."""
    file = root / path
    if any(os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir())
           for parent in file.parents if parent != root and root in parent.parents):
        return True
    if not os.path.lexists(file):
        return False
    if mode == '160000':
        return file.is_symlink() or not file.is_dir()
    if mode == '120000' or file.is_symlink():
        return not (mode == '120000' and file.is_symlink()
                    and git(root, 'hash-object', '--stdin', input=os.readlink(file)) == oid)
    return (not file.is_file() or bool(file.stat().st_mode & 0o100) != (mode == '100755')
            or git(root, 'hash-object', '--path=' + path, '--', str(file)) != oid)


def start_main(root, branch, commit, journal=lambda head, tree: None, copy_collisions=False):
    """Create `branch`, which has no commit yet, at exactly `commit` and fill the project folder with its files.

    Returns (head, copies), or None when another writer gave the repository its first commit meanwhile. Files of the
    owner are never overwritten or committed: staged ones become ordinary untracked files, and one that differs from the
    commit's file is kept, with the commit's version saved as an AI version by a commit on top (copy_collisions), or stops
    the start before anything is written. journal(None, commit) is called right before the branch is created."""
    root, copies, files = Path(root), [], tree_files(root, commit)
    if git(root, 'diff', '--quiet', check=False).returncode:
        raise ValueError('Cannot start ' + branch + ': staged files differ from the project folder. '
                         'Commit or unstage them, then retry; nothing was changed')
    blocked = sorted(path for path, entry in files.items() if in_the_way(root, path, *entry))
    if blocked and not copy_collisions:
        raise ValueError(f'Cannot start {branch} from the existing history: local uncommitted files differ from it: '
                         + ', '.join(blocked[:5]) + (f' and {len(blocked) - 5} more' if len(blocked) > 5 else '')
                         + '. Move or rename them, then retry; nothing was changed')
    if blocked:
        local = git(root, 'ls-files', '--cached', '--others', '-z').split('\0')
        commit, copies = keep_both(root, {}, files, files, blocked, [p for p in local if p], commit, [commit])
    journal(None, commit)
    # The all-zero old value makes Git itself refuse when the branch exists by now.
    created = git(root, 'update-ref', '-m', 'first commit', 'refs/heads/' + branch, commit, '0' * len(commit), check=False)
    if created.returncode:
        if unborn_branch(root):
            raise ValueError('Could not create ' + branch + ': ' + created.stderr.strip()[:300])
        return None
    fill_folder(root, branch, commit)
    return commit, copies


def fill_folder(root, branch, commit):
    """Put a just started branch's files in the project folder. Existing files stay as they are; safe to repeat."""
    git(root, 'symbolic-ref', 'HEAD', 'refs/heads/' + branch)
    git(root, 'read-tree', commit)
    git(root, 'checkout-index', '--all', '--quiet', check=False)  # never replaces a file; fails only to say it kept one
    git(root, 'update-index', '-q', '--refresh', check=False)
    if missing := git(root, 'ls-files', '--deleted'):
        raise ValueError('Could not write the files of ' + branch + ': ' + missing.splitlines()[0])


def finish_start(root, commit):
    """Complete a start_main that was cut after it created the branch; one cut earlier changed nothing."""
    try:
        branch = main_branch(root)
    except ValueError:
        return
    if git(root, 'rev-parse', 'refs/heads/' + branch) != commit:
        return
    if git(root, 'rev-parse', '-q', '--verify', 'HEAD', check=False).stdout.strip() not in {'', commit}:
        return
    for path, (mode, oid) in tree_files(root, commit).items():  # a file cut while it was written
        file = root / path
        if mode != '160000' and file.is_file() and not file.is_symlink():
            written = subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', oid], capture_output=True, timeout=120,
                                     check=True).stdout
            current = file.read_bytes()
            if current != written and written.startswith(current):
                file.unlink()
    fill_folder(root, branch, commit)


def restore_half_merge(root, head, tree):
    """Undo a merge that was cut while Git wrote it: only paths the merge changes, and only where the file is still the old
    version, the new one or the beginning of it. Anything the owner edited meanwhile stays as it is."""
    old, new = tree_files(root, head), tree_files(root, tree)

    def blob(entry):
        return None if entry is None else subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', entry[1]],
                                                         capture_output=True, timeout=120, check=True).stdout

    restore = []
    for path in sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p)):
        file = root / path
        try:
            current = os.readlink(file).encode() if file.is_symlink() else file.read_bytes() if file.is_file() else None
        except OSError:
            continue
        written = blob(new.get(path))
        if path in old:
            if current is None or written is not None and written.startswith(current):
                restore.append(path)
        elif current is not None and written.startswith(current):
            file.unlink()
    git(root, 'reset', '--quiet')  # the index and any merge state; files stay
    for start in range(0, len(restore), 100):
        git(root, 'checkout', '--quiet', head, '--', *(':(literal)' + p for p in restore[start:start + 100]))


class Pipeline:
    STOPPED_TEXT = 'Stopped: the deploy was withdrawn before its backup. Nothing changed; merged work stays on main.'

    def __init__(self, db, registry, restricted=False):
        self.db, self.registry, self.job, self.restricted = db, registry, None, restricted
        self.stopping = lambda task_id: False  # stops.Stops: the owner asked to stop this task
        self.self_update = None  # self_update.SelfUpdate, set by the app
        self.discovery = None  # machine_discovery.Discovery, set by the app
        self.root = db.path.parent / 'deploy'
        self.backups = GitHubBackup(db, registry, self.deployable)
        self.sync = GitHubSync(self)
        self.first = FirstCommit(self)
        self.backups.join = self.first.join

    def setup(self, project_id, *, migrate=True):
        project = self.registry.get(project_id)
        if self.restricted:
            return None  # restricted instances merge only; they never deploy
        key = 'deploy_setup:' + project_id
        saved = self.db.setting(key, 'unmigrated')
        if saved != 'unmigrated':
            return self.live_runtime(key, saved, migrate=migrate)
        # Migrate the existing installation once, without inventing a setup for other repositories.
        installed = read(self.root / 'installed.json') or {}
        if installed.get('repo') and Path(installed['repo']).resolve() == Path(project['path']).resolve():
            if not migrate:
                return {'runtime': installed}
            self.db.run('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', (key, json.dumps({'runtime': True})))
            return self.live_runtime(key, self.db.setting(key))
        return None

    def live_runtime(self, key, saved, *, migrate=True):
        """The one reader of the runtime setup: a {'runtime': ...} row is only a marker; the installation itself is
        always the current <data>/deploy/installed.json, so a moved port or service is never read from a stale copy."""
        if not isinstance(saved, dict) or 'runtime' not in saved:
            return saved
        live = read(self.root / 'installed.json')
        if not isinstance(live, dict) or not live.get('repo'):
            raise ValueError('The runtime deploy setup needs a readable ' + str(self.root / 'installed.json')
                             + '; repair or reinstall it (no stale copy is used)')
        if migrate and saved['runtime'] is not True:  # legacy frozen copy: keep only the marker
            self.db.set_setting(key, {'runtime': True})
        return {'runtime': live}

    def save_setup(self, project_id, setup):
        self.registry.get(project_id)
        if self.restricted:
            raise ValueError(RESTRICTED)
        setup = validate_setup(setup) if setup is not None else None
        with fence.hold(self.db.path.parent, exclusive=True):
            if self.pending():
                raise ValueError('Finish or cancel the pending deploy before changing a setup')
            self.db.set_setting('deploy_setup:' + project_id, setup)
            with self.db.transaction() as conn:
                self.db.event(conn, 'deployment.setup_saved', {'configured': setup is not None}, project_id)
        return self.status(project_id)

    def no_setup(self, project_id):
        if self.restricted:
            return 'no deploy setup; merges only'
        none = self.db.setting('deploy_none:' + project_id)
        return 'not deployable: ' + none['reason'] if none else NO_SETUP

    def adopt(self, project_id, root):
        """Seed the project's one saved setup from the merged `.linko-deploy.json`; never overwrites a saved setup.

        Returns None when nothing applies, else {'state': seeded | none | invalid | missing | declined, 'reason': ...}.
        'missing' means the application should queue a Create deploy setup task. The file seeds once: a setup the owner
        removed later is not recreated from the same file.
        """
        if self.restricted or self.deployable(project_id):
            return None
        state, value, digest = read_proposal(root)
        none = self.db.setting('deploy_none:' + project_id)
        seeded = self.db.setting('deploy_seeded:' + project_id)
        if state == 'invalid':
            with self.db.transaction() as conn:
                self.db.event(conn, 'deployment.setup_file_invalid', {'reason': value}, project_id)
            return {'state': 'invalid', 'reason': value}
        if state == 'none':
            if not none or none.get('digest') != digest:
                self.db.set_setting('deploy_none:' + project_id, {'reason': value, 'digest': digest})
            return {'state': 'none', 'reason': value}
        if state == 'setup' and seeded != digest:
            self.db.set_setting('deploy_seeded:' + project_id, digest)
            self.db.set_setting('deploy_none:' + project_id, None)
            self.db.set_setting('deploy_setup:' + project_id, value)
            with self.db.transaction() as conn:
                self.db.event(conn, 'deployment.setup_saved', {'configured': True, 'source': SETUP_FILE}, project_id)
            return {'state': 'seeded', 'reason': 'deploy setup seeded from ' + SETUP_FILE}
        if none:
            return {'state': 'none', 'reason': none['reason']}
        if seeded:
            return {'state': 'declined', 'reason': 'the saved setup was removed after it was seeded from ' + SETUP_FILE}
        return {'state': 'missing', 'reason': NO_SETUP}

    def deployable(self, project_id):
        try:
            return self.setup(project_id) is not None
        except ValueError:
            return True  # the runtime marker exists; an unreadable installed.json is reported by status/request

    # ---- deploy protocol (files shared with scripts/deploy.py) ---------------------------------------------
    def installed(self):
        return (self.root / 'installed.json').is_file()

    def pending(self):
        return (self.root / 'request.json').is_file()

    def status(self, project_id=None):
        last = read(self.root / 'result.json')
        if project_id:
            key = hashlib.sha256(project_id.encode()).hexdigest()
            last = read(self.root / 'project-results' / (key + '.json')) or (
                last if last and last.get('project_id') == project_id else None)
        setup, error = None, None
        if project_id:
            try:
                setup = self.setup(project_id)
            except ValueError as exc:
                error = str(exc)
        return {'installed': self.installed(), 'request': read(self.root / 'request.json'),
                'state': read(self.root / 'state.json') if self.pending() else None,
                'last_result': last,
                **({'setup': setup, 'deployment': 'deploy setup saved' if setup is not None
                    else self.no_setup(project_id)} if project_id else {}),
                **({'setup_error': error, 'deployment': 'deploy setup unusable: ' + error} if error else {})}

    def summary(self, project_id=None):
        """Short fact for the manager prompt."""
        value = self.status(project_id)
        if value.get('setup_error'):
            return value['deployment'][:200]
        if project_id and not value['setup']:
            return self.no_setup(project_id)
        if value['request']:
            if project_id and value['request'].get('project_id') != project_id:
                return "another project's deploy holds the queue"
            return 'deploy requested; ' + ((value['state'] or {}).get('phase') or 'queued')
        last = value['last_result']
        return (last['status'] + ': ' + last['reason'])[:200] if last else 'no deploy yet'

    def request(self, project_id, source='auto', task_id=None, conversation_id=None, reason='', reserve=None):
        """`reserve(conn)` records an automatic retry in the transaction that spans the request; its refusal prevents it."""
        with fence.hold(self.db.path.parent, exclusive=True, wait=5):
            if not reserve:
                return self._request(project_id, source, task_id, conversation_id, reason)
            with self.db.transaction() as conn:
                reserve(conn)
                return self._request(project_id, source, task_id, conversation_id, reason)

    def _request(self, project_id, source, task_id, conversation_id, reason):
        project = self.registry.get(project_id)
        setup = self.setup(project_id)
        if setup is None:
            return {'status': 'no deploy setup', 'reason': self.no_setup(project_id), 'project_id': project_id}
        if self.pending():
            pending = read(self.root / 'request.json')
            if pending.get('project_id') != project_id:
                raise ValueError('Another project has a pending deploy; retry after it finishes')
            return pending
        value = {'id': hashlib.sha256(os.urandom(16)).hexdigest()[:16], 'project_id': project_id, 'source': source,
                 'task_id': task_id, 'conversation_id': conversation_id, 'reason': reason[:300],
                 'requested_at': time.time(), 'repo': str(self.registry.allowed_path(project['path'])), 'setup': setup}
        atomic(self.root / 'request.json', value)
        return value

    def request_runtime(self, source, reason=''):
        """Deploy this application's own checkout (self_update.py); the caller holds the checkout fence. A registered
        project for the checkout uses its saved setup; otherwise scripts/deploy.py uses the installed runtime."""
        installed = read(self.root / 'installed.json') or {}
        repo = Path(installed.get('repo') or '.').resolve()
        for project in self.registry.list():
            if Path(project['path']).resolve() == repo:
                return self._request(project['id'], source, None, None, reason)
        if self.pending():
            raise ValueError('Another deploy is pending; retry after it finishes')
        value = {'id': hashlib.sha256(os.urandom(16)).hexdigest()[:16], 'project_id': None, 'source': source,
                 'task_id': None, 'conversation_id': None, 'reason': reason[:300], 'requested_at': time.time(),
                 'repo': str(repo), 'setup': None}
        atomic(self.root / 'request.json', value)
        return value

    def cancel(self, project_id=None):
        """Withdraw a request that has not yet reached backup/restart; the script re-checks before it stops anything."""
        try:
            with fence.hold(self.db.path.parent, exclusive=True):
                return self._cancel(project_id)
        except Busy:
            raise ValueError('Deploy holds the checkout; it finishes or rolls back automatically') from None

    def withdraw(self, request_id):
        """cancel() for exactly this request. Busy while the checkout is fenced, ValueError once its backup has started."""
        with fence.hold(self.db.path.parent, exclusive=True):
            return self._cancel(None, request_id)

    def _cancel(self, project_id, request_id=None):
        request = read(self.root / 'request.json')
        if (not request or (project_id and request.get('project_id') != project_id)
                or (request_id and request.get('id') != request_id)):
            return False
        phase = (read(self.root / 'state.json') or {}).get('phase')
        if phase not in {None, 'testing', 'waiting_idle'}:
            raise ValueError('Deploy already started; it finishes or rolls back automatically')
        (self.root / 'request.json').unlink(missing_ok=True)
        return True

    def post(self, conn, conversation_id, key, text):
        if conversation_id and conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone():
            conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                         "VALUES(?,?,'assistant',?,'completed',?)",
                         ('pipeline-' + hashlib.sha256(key.encode()).hexdigest()[:24], conversation_id, text, time.time()))

    def report(self):
        """Tell the originating conversation about a finished deploy exactly once; returns the receipt when it was new."""
        result = read(self.root / 'result.json')
        if not result or self.pending():
            return None
        with self.db.transaction() as conn:
            key = 'deploy_reported:' + result['id']
            if conn.execute('SELECT 1 FROM settings WHERE key=?', (key,)).fetchone():
                return None
            task = conn.execute('SELECT fast,origin_conversation FROM tasks WHERE id=?', (result.get('task_id'),)).fetchone()
            payload = {k: result.get(k) for k in ('id', 'status', 'reason', 'commit', 'previous', 'repairable', 'source')}
            self.db.event(conn, 'deployment.result', payload, result.get('project_id'), result.get('task_id'))
            text = {'success': 'Deploy succeeded', 'failed': 'Deploy failed; nothing changed',
                    'rolled_back': 'Deploy failed and was rolled back',
                    'rollback_failed': 'Deploy failed and could not be rolled back; the service needs attention',
                    'cancelled': 'Deploy cancelled'}.get(result['status'], 'Deploy ' + result['status'])
            text = f"{text}: {result['reason']}"[:1600]
            if result['status'] == 'cancelled' and conn.execute(
                    'SELECT 1 FROM settings WHERE key=?', ('stop:deploy:' + result['id'],)).fetchone():
                text = self.STOPPED_TEXT
            undo = conn.execute("SELECT 1 FROM tasks WHERE fast=1 AND json_valid(merge) "
                                "AND json_extract(merge,'$.undone.deploy_id')=?", (result['id'],)).fetchone()
            if not (undo or task and task['fast']):  # a fast task's one result message says it, also its Undo (fast_lane.py)
                conversation_id = result.get('conversation_id') or (task and task['origin_conversation'])
                if not conversation_id:
                    context = result.get('project_id') or 'global'
                    conn.execute('INSERT OR IGNORE INTO conversations(id,context,project_id,created_at) VALUES(?,?,?,?)',
                                 (new_id(), context, result.get('project_id'), time.time()))
                    conversation_id = conn.execute('SELECT id FROM conversations WHERE context=?', (context,)).fetchone()['id']
                self.post(conn, conversation_id, key, text)
            if result['status'] == 'success' and result.get('commit') and result.get('project_id'):
                self.backups.request(result['project_id'], result['commit'], conn=conn)
            conn.execute('INSERT INTO settings VALUES(?,?)', (key, json.dumps(payload)))
        return result

    # ---- merge to main ----------------------------------------------------------------------------------------
    def report_merge_copies(self, commit, copies, deploy):
        """Use the normal chat transaction, with one stable message key per task commit."""
        if not copies or not deploy or not deploy[2]:
            return
        project_id, _, task_id, conversation_id, _ = deploy
        key = 'merge-copies:' + task_id + ':' + commit
        message_id = 'pipeline-' + hashlib.sha256(key.encode()).hexdigest()[:24]
        text = '\n'.join(
            f"Both you and the AI changed {item['path']}; your version is kept, " +
            (f"the AI's is saved as {item['copy']}." if item['copy'] else 'the AI deleted it, so no copy is needed.')
            for item in copies)
        with self.db.transaction() as conn:
            if conn.execute('SELECT 1 FROM messages WHERE id=?', (message_id,)).fetchone():
                return
            self.db.event(conn, 'task.merge_copies', {'commit': commit, 'copies': copies}, project_id, task_id)
            self.post(conn, conversation_id, key, text)

    def _journal(self, project_path):
        return lambda head, tree: atomic(self.root / 'merge.json', {
            'repo': str(project_path), 'head': head, 'tree': tree, 'at': time.time()})

    def revert(self, project_path, merged, deploy=None):
        """Take one merge back under the same fence, lock and journal as merge(); `deploy` (the arguments of request())
        requests the ordinary deploy of the result. Returns (head, changed, deployment or None)."""
        with fence.hold(self.db.path.parent, exclusive=True, wait=5):
            if self.pending():
                raise Busy('a deploy is pending')
            self._recover_merge(project_path)
            with permissions.git_lock(project_path):
                head, changed = revert_merge(project_path, merged, self._journal(project_path))
                (self.root / 'merge.json').unlink(missing_ok=True)
                permissions.normalize(project_path)
            if changed and (project := self.db.one('SELECT id FROM projects WHERE path=?', (str(project_path),))):
                self.backups.request(project['id'])
            if not deploy or not changed:
                return head, changed, None
            try:
                return head, changed, self._request(*deploy)
            except (ValueError, OSError) as error:  # the revert stands; the caller says why it is not live
                return head, changed, {'status': 'failed', 'reason': str(error)[:300]}

    def merge(self, project_path, commit, deploy=None, fast_forward=False, own_commit=False, *, peer_request=False):
        """The only path into main: exclusive checkout fence, re-checked pending deploy, then the merge.

        Tasks of different projects run in parallel and share this one fence, so a merge waits briefly for another's.
        When the merge changed main and `deploy` (the arguments of request()) is given, the deploy is requested under
        the same fence hold: no other project can take the single deploy request between merge and request.
        A merge that brings in a valid `.linko-deploy.json` first seeds the project's missing setup (adopt()), so the same
        hold requests its first deploy. Returns (head, changed, details); details carries the deployment response,
        'copies' for preserved conflict versions and 'setup_file' for the adopt() result, or is None when none apply.
        While main has no commit, `commit` becomes its first one, unless origin has history: then MainMoved.
        """
        self.first.recheck(project_path)
        with fence.hold(self.db.path.parent, exclusive=True, wait=MERGE_WAIT):
            if self.pending():
                raise Busy('a deploy is pending')
            commit = git(project_path, 'rev-parse', '--verify', commit + '^{commit}')
            self._recover_merge(project_path)
            if deploy and self.stopping(deploy[2]):  # stopped while it waited: nothing is written
                raise ValueError('Stopped before the merge')
            if unborn_branch(project_path):
                self.first.remember(project_path, commit)
            with permissions.git_lock(project_path):  # also against other processes writing the same .git
                head, changed, copies = merge_into_main(project_path, commit, fast_forward, self._journal(project_path), own_commit)
                (self.root / 'merge.json').unlink(missing_ok=True)
                permissions.normalize(project_path)
            self.report_merge_copies(commit, copies, deploy)
            project = self.db.one('SELECT id FROM projects WHERE path=?', (str(project_path),))
            note = None
            if project and not peer_request:
                note = self.adopt(project['id'], project_path)
                self.backups.request(project['id'])
            seeded = bool(note) and note['state'] == 'seeded'
            if deploy and self.stopping(deploy[2]):  # stopped while Git wrote the merge: it is complete, but never deployed
                deploy = None
            deployment = self._request(*deploy) if deploy and not peer_request and (changed or seeded) else None
            details = dict(deployment or {})
            if note:
                details['setup_file'] = note
            if copies:
                details['copies'] = copies
            return head, changed, details or None

    def recover_merge(self):
        """After a restart: a merge that was cut while it was written is completed (its commit exists) or cleanly undone."""
        if not (self.root / 'merge.json').is_file():
            return
        try:
            with fence.hold(self.db.path.parent, exclusive=True, wait=5):
                self._recover_merge()
        except Busy:
            pass  # the next merge does it first

    def _recover_merge(self, project_path=None):
        """An error stops only a merge into the same repository; it never blocks another project or the start."""
        journal = read(self.root / 'merge.json')
        if not journal:
            return
        root = Path(journal['repo'])
        try:
            with permissions.git_lock(root):
                lock = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'index.lock'))
                deadline = time.monotonic() + 5
                while lock.exists() and time.monotonic() < deadline:  # in case that Git process still runs
                    time.sleep(0.1)
                starting = journal['head'] is None  # start_main: 'tree' is the first commit itself
                if starting or git(root, 'rev-parse', 'HEAD') == journal['head']:
                    if lock.exists() and lock.stat().st_mtime >= journal['at'] - 1:
                        lock.unlink()  # left by the Git process that was cut
                    if starting:
                        finish_start(root, journal['tree'])
                    else:
                        restore_half_merge(root, journal['head'], journal['tree'])
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            log.warning('could not check the interrupted merge in %s: %s', root, error)
            if project_path and Path(project_path) == root:
                raise ValueError(f'An interrupted merge could not be cleaned up: {error}') from error
            if root.exists():
                return
        (self.root / 'merge.json').unlink(missing_ok=True)

    def expire(self, max_age=DEPLOY_WAIT):
        """A deploy request that has not finished in time (script not installed, stuck unit, endless idle wait) must not
        hold the queue: withdraw it while that is still safe. Past the backup it finishes or rolls back by itself."""
        try:
            with fence.hold(self.db.path.parent, exclusive=True):
                return self._expire(max_age)
        except Busy:
            return False

    def _expire(self, max_age):
        request = read(self.root / 'request.json')
        if not request or time.time() - request.get('requested_at', time.time()) <= max_age:
            return False
        if (read(self.root / 'state.json') or {}).get('phase') not in {None, 'testing', 'waiting_idle'}:
            return False
        (self.root / 'request.json').unlink(missing_ok=True)
        (self.root / 'state.json').unlink(missing_ok=True)
        with self.db.transaction() as conn:
            self.db.event(conn, 'deployment.expired', {'id': request.get('id')}, request.get('project_id'))
        # The receipt scripts/deploy.py would have written: report() tells the chat, and the request's own turn may retry.
        result = {**{k: request.get(k) for k in ('id', 'requested_at', 'project_id', 'task_id', 'source', 'conversation_id')},
                  'status': 'cancelled', 'finished_at': time.time(), 'reason': f'deploy request expired after {max_age // 60} '
                  'minutes without finishing, so it cannot hold the queue (is the deploy unit installed?); merged work stays on main'}
        atomic(self.root / 'result.json', result)
        if request.get('project_id'):
            key = hashlib.sha256(request['project_id'].encode()).hexdigest()
            atomic(self.root / 'project-results' / (key + '.json'), result)
        return True
