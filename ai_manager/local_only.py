"""What exists only on this computer in one project folder: shown to the owner before the folder is deleted
(ai_manager/project_delete.py). Reads only: nothing is fetched into, written to or pushed from the repository.

`inspect()` returns {'items': [...], 'problems': [...]}. An item is {'kind', 'title', 'count', 'examples'} with at most
EXAMPLES examples. `problems` names every part that could not be checked: a non-empty list means "not known to be safe".
"""
import os
import subprocess
from contextlib import nullcontext
from pathlib import Path

from .git_commands import GitError, git_bytes
from .github_backup import github_remote, https_remote, token_auth
from .registry import OFFLINE

EXAMPLES = 5
LOCAL_SECONDS, NETWORK_SECONDS = 30, 20
# Listed last among ignored files, so a bounded list still shows what cannot be rebuilt (.env, Wiki/).
REBUILDABLE = {'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache', '.ruff_cache', '.mypy_cache', 'dist',
               'build', 'target', '.next', '.cache', '.DS_Store'}
ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_LAZY_FETCH': '1',
       'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}


class Unchecked(Exception):
    """One part of the check did not finish; the message says which, in plain words."""


def plural(count, one, many=None):
    return f'{count:,} {one if count == 1 else many or one + "s"}'


def shorten(text, limit=160):
    text = ''.join(c if c.isprintable() else '?' for c in text)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def item(kind, title, count, examples=()):
    return {'kind': kind, 'title': title, 'count': count, 'examples': [shorten(e) for e in list(examples)[:EXAMPLES]]}


def git(root, what, *args, input=None, check=True):
    try:
        result = subprocess.run(['git', '-C', str(root), '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', *args],
                                capture_output=True, timeout=LOCAL_SECONDS, env=ENV,
                                input=None if input is None else input.encode())
    except subprocess.TimeoutExpired:
        raise Unchecked(f'{what} could not be checked: Git took too long') from None
    except OSError:
        raise Unchecked(f'{what} could not be checked: Git did not start') from None
    if result.returncode and check:
        raise Unchecked(f'{what} could not be checked: Git reported an error')
    return '' if result.returncode else result.stdout.decode(errors='replace').strip('\n')


def everything(root, title):
    """A folder without its own Git history: every entry in it is local only."""
    names = sorted((entry.name + ('/' if entry.is_dir(follow_symlinks=False) else '') for entry in os.scandir(root)),
                   key=lambda name: name.rstrip('/') in REBUILDABLE)
    return item('files', title, len(names), names)


def live_refs(root, project, origin, credentials):
    """{ref: object id} of the branches and tags GitHub has right now."""
    token = credentials(project) if project.get('github_tier') and credentials else None
    destination = https_remote(origin) if token else origin
    with (token_auth(token) if token else nullcontext(None)) as env:
        listing = git_bytes(root, 'ls-remote', '--heads', '--tags', destination, env=env, timeout=NETWORK_SECONDS)
    pairs = (line.split('\t', 1) for line in listing.decode(errors='replace').splitlines() if '\t' in line)
    return {ref: oid for oid, ref in pairs}


def on_github(root, project, origin, credentials, problems):
    """Object ids known to be on GitHub that also exist here; adds a problem when that is not certain."""
    what = 'Commits on GitHub'
    fetched = dict(line.split(' ', 1) for line in git(
        root, what, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/remotes/origin').splitlines())
    try:
        live = live_refs(root, project, origin, credentials)
    except (GitError, ValueError):
        problems.append('GitHub could not be reached, so commits were compared with the last copy fetched from it. '
                        'That copy may be out of date')
        return sorted(set(fetched.values()))
    if not live:
        return []
    known = {line.split()[0] for line in git(root, what, 'cat-file', '--batch-check', input='\n'.join(set(live.values())) + '\n'
                                             ).splitlines() if not line.endswith(' missing')}
    unseen = [ref for ref, oid in live.items() if ref.startswith('refs/heads/') and oid not in known]
    if unseen:
        problems.append('GitHub has newer commits that were not fetched to this computer, so the commit list below may '
                        'not be exact')
        known |= {fetched[name] for ref in unseen
                  if (name := 'refs/remotes/origin/' + ref.removeprefix('refs/heads/')) in fetched}
    return sorted(known)


def commits(root, known):
    """Commits of any branch, tag or detached HEAD that GitHub does not have."""
    what = 'Unpushed commits'
    refs = [ref for ref in git(root, what, 'for-each-ref', '--format=%(refname)',
                               *('--no-merged=' + oid for oid in known)).splitlines()
            if not ref.startswith('refs/remotes/') and ref != 'refs/stash']
    if not git(root, what, 'symbolic-ref', '-q', 'HEAD', check=False) and git(
            root, what, 'rev-parse', '-q', '--verify', 'HEAD', check=False):
        refs.append('HEAD')
    excluded = '\n'.join('^' + oid for oid in known) + '\n'

    def count(*names):
        return int(git(root, what, 'rev-list', '--count', '--stdin', *names, '--', input=excluded) or 0)

    if not refs or not (total := count(*refs)):
        return None
    examples = []
    for ref in refs[:EXAMPLES]:
        if number := count(ref):
            name = ref.removeprefix('refs/heads/').removeprefix('refs/')
            examples.append(('detached HEAD' if ref == 'HEAD' else name) + ': ' + plural(number, 'commit'))
    found = item('commits', f'{plural(total, "commit")} not on GitHub', len(refs), examples)
    return found


def changed_files(root):
    fields = iter(git(root, 'Uncommitted files', 'status', '--porcelain=v1', '-z', '--untracked-files=normal',
                      '--ignored=traditional').split('\0'))
    groups = {'changes': [], 'untracked': [], 'ignored': []}
    for entry in fields:
        if len(entry) < 4:
            continue
        state, path = entry[:2], entry[3:]
        if 'R' in state or 'C' in state:
            next(fields, None)  # the old name of a rename
        groups['untracked' if state == '??' else 'ignored' if state == '!!' else 'changes'].append(path)
    groups['ignored'].sort(key=lambda path: path.rstrip('/').rsplit('/', 1)[-1] in REBUILDABLE)
    titles = {'changes': ('uncommitted change',), 'untracked': ('untracked file or folder', 'untracked files or folders'),
              'ignored': ('ignored file or folder', 'ignored files or folders')}
    return [item(kind, plural(len(paths), *titles[kind]), len(paths), paths) for kind, paths in groups.items() if paths]


def inspect(project, credentials=None, own_worktrees=None, deleted=None):
    """`deleted` is the folder that goes away as a whole when it is larger than this project's own folder."""
    root, items, problems = Path(project['path']), [], []
    deleted = Path(deleted or root)

    def part(function, *args):
        try:
            return function(*args)
        except Unchecked as error:
            problems.append(str(error))
        except (OSError, ValueError):
            problems.append('Part of the folder could not be read')
        return None

    top = part(lambda: git(root, 'Git', 'rev-parse', '--show-toplevel', check=False))
    if not top or Path(top).resolve() != root.resolve():
        if os.path.lexists(root / '.git'):
            problems.append('Git could not read this repository, so its commits were not checked')
        if found := part(everything, root, 'This is not a readable Git repository. Everything in it exists only here'):
            items.append(found)
        return {'items': items, 'problems': problems}

    common = part(lambda: git(root, 'Git', 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    outside = bool(common) and not Path(common).resolve().is_relative_to(deleted.resolve())
    origin = part(lambda: git(root, 'Git', 'remote', 'get-url', 'origin', check=False))
    if outside:
        items.append(item('history', 'The Git history is stored outside this folder and is not deleted', 1, [common]))
    else:
        known = []
        if project.get('github_tier') == OFFLINE or not origin:
            items.append(item('no-github', 'There is no GitHub copy. Everything in this folder exists only here', 1))
        elif not github_remote(origin):
            items.append(item('no-github', 'There is no GitHub copy. The repository has another remote, which was not '
                                           'checked', 1))
        else:
            known = part(on_github, root, project, origin, credentials, problems)
        if known is not None and (found := part(commits, root, known)):
            items.append(found)
        if stashes := part(lambda: git(root, 'Stashes', 'stash', 'list', '--format=%gs')):
            lines = stashes.splitlines()
            items.append(item('stashes', plural(len(lines), 'stash', 'stashes'), len(lines), lines))
        if listing := part(lambda: git(root, 'Other working folders', 'worktree', 'list', '--porcelain')):
            others = [path for line in listing.splitlines() if line.startswith('worktree ')
                      and not (path := Path(line[9:])).is_relative_to(deleted)
                      and not (own_worktrees and path.is_relative_to(own_worktrees))]
            if others:
                items.append(item('worktrees', plural(len(others), 'other working folder uses', 'other working folders use')
                                  + ' this Git history and will stop working', len(others), map(str, others)))
        modules = Path(common) / 'modules' if common else None
        if modules and modules.is_dir():
            problems.append('Submodules have their own commits, which were not checked')
    items += part(changed_files, root) or []
    return {'items': items, 'problems': problems}
