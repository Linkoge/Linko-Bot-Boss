"""Permanently delete one project's folder from this computer and remove the project from Bot Boss, on the owner's
confirmation in the dialog only. Contract: README.md ("Delete a project from this computer"). GitHub is never contacted to
change anything, and there is no trash or backup.

Registered projects inside the folder go with it: the selected project and those are the members of one deletion, and
every step below covers all of them. A project that contains the folder is not a member; it only has to be idle.

Order: refuse -> mark (status 'removed' plus the DELETING marker, in one transaction with the "nothing is running" check,
under the exclusive checkout fence) -> wait for background Git work -> delete the task workspaces and the folder -> forget
settings that describe the old folders. The marker means every other part of the application already treats the projects as
gone, so nothing can start in the folder. A failure or a restart brings every member back, paused.
"""
import errno
import json
import os
import pwd
import shutil
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import fence, local_only
from .chat import HELD
from .config import CODE_ROOT
from .local_only import plural
from .pipeline import RESTRICTED, read
from .registry import DELETING, git

FAILED = 'project_delete_failed:'  # the last incomplete attempt: {'at', 'message'}
SETTLE_SECONDS = 30
LISTED = 8
# Settings that describe the deleted folder or its GitHub link. A project added again at this path starts without them.
FOLDER_SETTINGS = ('deploy_setup:', 'deploy_none:', 'deploy_seeded:', 'github_backup:', 'github_sync:', 'github_bypass:', 'first_commit:',
                   'github_stuck:', 'github_visibility:', 'github_tier:', 'project_visible:', 'cloud_access:', FAILED, DELETING)
CANCELLED = 'Project was deleted'


def overlaps(one, other):
    return one == other or one in other.parents or other in one.parents


def within(path, root):
    """Whether a project's path is a folder or inside it, as written or once symbolic links are followed."""
    return any(place.is_relative_to(root) for place in (Path(path), Path(path).resolve()))


def mount_points():
    """Mounted directories of this process, or None when they cannot be read."""
    try:
        lines = Path('/proc/self/mountinfo').read_text().splitlines()
    except OSError:
        return None
    # The kernel escapes space, tab, newline and backslash as octal.
    return [Path(line.split()[4].encode().decode('unicode_escape').encode('latin-1').decode(errors='surrogateescape'))
            for line in lines]


def homes():
    found = {Path.home()}
    for entry in pwd.getpwall():
        if entry.pw_dir.startswith('/') and entry.pw_dir != '/':
            found.add(Path(entry.pw_dir))
    return {path.resolve() for path in found}


def unlock(root):
    """Give the service user back write access to its own read-only folders (module caches ship them so). Folders of
    other users are left alone, and no symbolic link is followed."""
    uid = os.geteuid()

    def open_up(name, parent=None):
        try:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
        except OSError:
            return
        try:
            info = os.fstat(fd)
            if info.st_uid == uid and info.st_mode & 0o700 != 0o700:
                os.chmod(f'/proc/self/fd/{fd}', stat.S_IMODE(info.st_mode) | 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)

    open_up(root)
    for _, folders, _, fd in os.fwalk(root, follow_symlinks=False):
        for name in folders:
            open_up(name, fd)


def reason(path, error):
    text = getattr(error, 'strerror', None) or type(error).__name__
    if isinstance(error, PermissionError):
        try:
            owner = os.lstat(os.path.dirname(path)).st_uid
            if owner != os.geteuid():
                text += f'; the folder belongs to {pwd.getpwuid(owner).pw_name}'
        except (OSError, KeyError):
            pass
    return text


def remove_tree(path):
    """Delete a folder without following symbolic links (shutil.rmtree works on directory descriptors here).
    Returns what is left as [(path, reason)]; it continues past a file it cannot delete."""
    for attempt in range(2):
        errors = []
        if not os.path.lexists(path):
            return []
        shutil.rmtree(path, onexc=lambda _, name, error: errors.append((os.fspath(name), error)))
        if not os.path.lexists(path):
            return []
        if not attempt:
            unlock(path)
    left = [(name, reason(name, error)) for name, error in errors
            if os.path.lexists(name) and getattr(error, 'errno', None) != errno.ENOTEMPTY]
    return left or [(os.fspath(path), 'new files appeared in it')]


class ProjectDeletion:
    def __init__(self, db, registry, settings, pipeline, core, chat):
        self.db, self.registry, self.settings = db, registry, settings
        self.pipeline, self.core, self.chat = pipeline, core, chat
        self.data = settings.data_dir.expanduser().resolve()
        self.workspaces = self.data / 'assignment-workspaces'  # Core.workspace: one folder per task id

    @staticmethod
    def label(project):
        """The name the owner sees."""
        return (project['display_name'] or project['name']).strip()

    def family(self, project, conn=None):
        """(registered projects inside this project's folder, registered projects whose folder contains it)."""
        sql, root = "SELECT * FROM projects WHERE status!='removed' AND id!=? ORDER BY path", Path(project['path'])
        others = conn.execute(sql, (project['id'],)).fetchall() if conn else self.db.all(sql, (project['id'],))
        inside = [other for other in others if within(other['path'], root)]
        taken = {other['id'] for other in inside}
        return inside, [other for other in others if other['id'] not in taken and any(
            within(root, place) for place in (Path(other['path']), Path(other['path']).resolve()))]

    # -- refusals ----------------------------------------------------------------------------------------------------
    def protected(self, project):
        """Why this folder may never be deleted here, or None."""
        path = Path(project['path'])
        if not path.is_absolute() or '..' in path.parts or path.resolve() != path:
            return 'The project folder is reached through a symbolic link, so it is not deleted.'
        installed = read(self.pipeline.root / 'installed.json') or {}
        code = [CODE_ROOT, Path(sys.prefix), *(Path(p) for p in (
            installed.get('repo'), git(CODE_ROOT, 'rev-parse', '--path-format=absolute', '--git-common-dir')) if p)]
        if any(overlaps(path, place.resolve()) for place in code):
            return "This is Bot Boss's own folder. It cannot be deleted here."
        if overlaps(path, self.data):
            return "The folder overlaps Bot Boss's own data folder, so it is not deleted."
        own_files = (self.settings.env_file, self.settings.onboarding_config, self.settings.github_token_file,
                     self.settings.github_company_token_file)
        if any(file and file.expanduser().resolve().is_relative_to(path) for file in own_files):
            return "The folder holds Bot Boss's own settings, so it is not deleted."
        if any(root.is_relative_to(path) for root in self.registry.roots):
            return 'The folder is, or contains, the projects folder, so it is not deleted.'
        if not any(path.is_relative_to(root) for root in self.registry.roots):
            return 'The folder is outside the projects folder, so it is not deleted.'
        if any(home.is_relative_to(path) for home in homes()):
            return 'The folder is, or contains, a home folder, so it is not deleted.'
        if os.path.lexists(path) and not path.is_dir():
            return 'The project path is not a folder, so it is not deleted.'
        mounts = mount_points()
        if mounts is None or any(place.is_relative_to(path) for place in mounts):
            return 'Another disk or folder is mounted inside the project folder. Unmount it first.'
        return None

    def protected_member(self, members):
        for number, project in enumerate(members):
            if refusal := self.protected(project):
                return f'{self.label(project)}, a project inside this folder: {refusal}' if number else refusal
        return None

    def busy(self, members, outer=(), conn=None):
        """Why running work blocks a deletion, or None. Only stored state: see settle() for the rest. Work in a project
        that contains the folder counts too: its worker or manager may be using the folder."""
        def one(sql, *params):
            return conn.execute(sql, params).fetchone() if conn else self.db.one(sql, params)

        places = [(project, f'{self.label(project)}, a project inside this folder') for project in members]
        places[0] = members[0], None
        places += [(project, f'{self.label(project)}, the project that contains this folder') for project in outer]
        for project, where in places:
            if one("SELECT 1 FROM tasks WHERE project_id=? AND state='running'", project['id']):
                return f"A worker is running in {where or 'this project'}. Wait until it finishes or cancel it first."
            if (project['id'] in self.chat.office.memory_jobs
                    or one('SELECT 1 FROM executions WHERE project_id=? AND finished_at IS NULL', project['id'])
                    or one("SELECT 1 FROM settings WHERE key LIKE ? AND json_extract(value,'$.project_id')=?",
                           HELD + '%', project['id'])):
                chat = f'the chat of {where}' if where else "this project's chat"
                return f'The manager is still working in {chat}. Wait until it finishes or stop it first.'
        if self.pipeline.pending():
            return 'A deploy is pending or running. Try again when it has finished.'
        return None

    def in_use(self, project_id):
        """Finished runs still closing down, and Git jobs, that may touch the folder without a row saying so."""
        for jobs in (self.core.jobs, self.chat.jobs):
            for execution_id in list(jobs):
                row = self.db.one('SELECT project_id FROM executions WHERE id=?', (execution_id,))
                if row and row['project_id'] == project_id:
                    return True
        sync, backups = self.pipeline.sync.jobs.get(project_id), self.pipeline.backups
        return bool((sync and not sync.done()) or project_id in backups.manual
                    or (backups.job and not backups.job.done() and backups.job_project == project_id))

    def settle(self, project_ids):
        """Every job checks the project's status after it is registered, so nothing new starts once it is marked."""
        deadline = time.monotonic() + SETTLE_SECONDS
        while any(self.in_use(project_id) for project_id in project_ids):
            if time.monotonic() >= deadline:
                raise ValueError('A GitHub update or a finishing task is still using the folder. Nothing was deleted; '
                                 'try again in a minute.')
            time.sleep(0.1)

    # -- what the dialog shows ---------------------------------------------------------------------------------------
    def check(self, project_id):
        project = self.available(project_id)
        inside, outer = self.family(project)
        members = [project, *(self.registry.get(other['id']) for other in inside)]
        with ThreadPoolExecutor(8) as pool:  # each may wait for GitHub
            found = list(pool.map(lambda member: self.inspect(member, project['path']), members))
        items, problems = found[0]
        for member, (more, unchecked) in zip(members[1:], found[1:], strict=True):
            items += [{**entry, 'project': self.label(member)} for entry in more]
            problems += [f'{self.label(member)}: {problem}' for problem in unchecked]
        return {'project_id': project_id, 'name': self.label(project), 'path': project['path'],
                'exists': os.path.lexists(project['path']),
                'inside': [{'id': other['id'], 'name': self.label(other), 'path': other['path']} for other in inside],
                'blocked': self.protected_member(members) or self.busy(members, outer),
                'items': items, 'problems': problems, 'complete': not problems,
                'previous_failure': (self.db.setting(FAILED + project_id) or {}).get('message')}

    def inspect(self, project, deleted):
        """(items, problems) of one member; `deleted` is the folder that goes away as a whole."""
        project_id, path, found = project['id'], Path(project['path']), {'items': [], 'problems': []}
        if path.is_dir() and not path.is_symlink():
            found = local_only.inspect(project, self.pipeline.backups.credentials, self.workspaces, Path(deleted))
        items = found['items']
        if count := len(self.task_folders(project_id)):
            items.append(local_only.item('workspaces', plural(count, 'task workspace')
                                         + ' of this project, with any unfinished work inside', count))
        waiting = self.db.all("SELECT description FROM tasks WHERE project_id=? AND state='queued'", (project_id,))
        if waiting:
            items.append(local_only.item('queued', plural(len(waiting), 'waiting task') + ' will be cancelled', len(waiting),
                                         (row['description'].strip().split('\n', 1)[0][:100] for row in waiting)))
        if self.db.setting('deploy_setup:' + project_id):
            items.append(local_only.item('deploy', 'This project has a deploy setup. An app that runs from this folder '
                                                   'will stop working', 1))
        return items, found['problems']

    def available(self, project_id):
        if self.settings.restricted:
            raise ValueError(RESTRICTED)
        project = self.registry.get(project_id)
        if self.registry.deleting(project_id):
            raise ValueError('This project is already being deleted')
        if project['status'] == 'removed':
            raise ValueError('This project was already removed')
        return project

    def task_folders(self, project_id):
        """This project's task workspaces, named by its own task ids and never by a stored path."""
        return [folder for row in self.db.all('SELECT id FROM tasks WHERE project_id=?', (project_id,))
                if os.path.lexists(folder := self.workspaces / row['id'])]

    # -- the deletion ------------------------------------------------------------------------------------------------
    def delete(self, project_id, path, inside):
        """`path` is the folder and `inside` the ids of the projects inside it that the dialog showed; both must still
        match."""
        project = self.available(project_id)
        if path != project['path']:
            raise ValueError('The project folder changed. Reopen the dialog; nothing was deleted')
        try:
            with fence.hold(self.db.path.parent, exclusive=True, wait=5) as lock:
                found, outer = self.family(project)
                members = [project, *found]
                if refusal := self.protected_member(members):
                    raise ValueError(refusal)
                previous = self.begin(members, inside)
                try:
                    # Shared from here on: other projects keep working, while no merge, rename or deploy can start.
                    # A project around this folder is not marked, so there the fence itself keeps new work out.
                    if not outer:
                        fence.share(lock)
                    self.settle([other['id'] for other in (*members, *outer)])
                except Exception:
                    self.restore(previous)
                    raise
                return self.remove(members, previous)
        except fence.Busy:
            raise ValueError('A merge or deploy is using the project folders. Nothing was deleted; try again shortly.'
                             ) from None

    def begin(self, members, inside=()):
        """Mark every member at once, if they are still exactly what the owner confirmed. Returns {id: old status}."""
        now, previous = time.time(), {}
        with self.db.transaction() as conn:
            for project in members:
                current = conn.execute('SELECT status,path FROM projects WHERE id=?', (project['id'],)).fetchone()
                if current['status'] == 'removed' or current['path'] != project['path']:
                    raise ValueError('The project changed. Reopen the dialog; nothing was deleted')
                previous[project['id']] = current['status']
            found, outer = self.family(members[0], conn)
            if not {other['id'] for other in found} == set(inside) == set(previous) - {members[0]['id']}:
                raise ValueError('The projects inside this folder changed. Reopen the dialog; nothing was deleted')
            if waiting := self.busy(members, outer, conn):
                raise ValueError(waiting)
            for project in members:
                conn.execute('INSERT INTO settings(key,value) VALUES(?,?)',
                             (DELETING + project['id'], json.dumps({'status': previous[project['id']], 'at': now})))
                self.set_status(conn, project['id'], 'removed')
                self.db.event(conn, 'project.delete_started', {'path': project['path']}, project['id'])
        return previous

    @staticmethod
    def set_status(conn, project_id, status):
        conn.execute('UPDATE projects SET status=?,revision=revision+1,updated_at=? WHERE id=?',
                     (status, time.time(), project_id))

    def restore(self, previous, failure=None):
        """Every member is visible again. After a partial deletion they are paused: nothing may run in what is left."""
        with self.db.transaction() as conn:
            for project_id, status in previous.items():
                conn.execute('DELETE FROM settings WHERE key=?', (DELETING + project_id,))
                if failure:
                    status = 'archived' if status == 'archived' else 'paused'
                    for key, value in ((FAILED, {'at': time.time(), 'message': failure}), ('project_visible:', True)):
                        conn.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                                     (key + project_id, json.dumps(value)))
                self.set_status(conn, project_id, status)
                self.db.event(conn, 'project.delete_failed', {'reason': failure or 'nothing was deleted'}, project_id)

    def cancel_waiting(self, conn, project_id):
        """Queued and held tasks end here, and no old task keeps pointing at a workspace that is gone."""
        for task in conn.execute("SELECT * FROM tasks WHERE project_id=? AND state='queued'", (project_id,)).fetchall():
            self.core.tasks.fail_queued(conn, task, CANCELLED)
            conn.execute('UPDATE tasks SET held=0 WHERE id=?', (task['id'],))
        for task in conn.execute('SELECT id FROM tasks WHERE project_id=? AND workspace IS NOT NULL', (project_id,)).fetchall():
            if not os.path.lexists(self.workspaces / task['id']):
                conn.execute("UPDATE tasks SET workspace=NULL,workspace_branch=NULL,workspace_base=NULL,native_thread=NULL,"
                             "stage='work' WHERE id=?", (task['id'],))

    def remove(self, members, previous):
        root, left, many = members[0]['path'], [], len(members) > 1
        paused = f'All {len(members)} projects are paused' if many else 'The project is paused'
        try:
            with self.db.transaction() as conn:
                for project in members:
                    self.cancel_waiting(conn, project['id'])
            for folder in (folder for project in members for folder in self.task_folders(project['id'])):
                if folder.is_symlink():
                    folder.unlink()
                else:
                    left += remove_tree(folder)
            left += remove_tree(Path(root))
            if not left:
                self.finish(members)
        except Exception as error:
            message = (f'The deletion stopped before it finished ({type(error).__name__}). Part of the folder may be gone. '
                       f'{paused}; you can try again.')
            self.restore(previous, message)
            raise ValueError(message) from error
        if left:
            with self.db.transaction() as conn:
                for project in members:
                    self.cancel_waiting(conn, project['id'])
            base = os.path.dirname(root) + '/'
            shown = '; '.join(f'{local_only.shorten(name.removeprefix(base), 240)} ({why})' for name, why in left[:LISTED])
            more = f'; and {len(left) - LISTED:,} more' if len(left) > LISTED else ''
            stays = f'All {len(members)} projects stay' if many else 'The project stays'
            message = (f'The project was only partly deleted. {plural(len(left), "item")} could not be deleted: {shown}{more}. '
                       f'{stays} in Bot Boss, paused. Remove these by hand or fix their permissions, then try again.')
            self.restore(previous, message)
            raise ValueError(message)
        names = self.label(members[0]) + (f' and {plural(len(members) - 1, "project")} inside it were' if many else ' was')
        return {'result': 'deleted', 'project_id': members[0]['id'], 'path': root,
                'deleted': [project['id'] for project in members],
                'message': f'{names} deleted from this computer. GitHub was not changed.'}

    def finish(self, members):
        now = time.time()
        with self.db.transaction() as conn:
            for project in members:
                project_id = project['id']
                self.cancel_waiting(conn, project_id)
                conn.execute("UPDATE executions SET delivery='discarded' WHERE project_id=? AND delivery='pending'",
                             (project_id,))
                conn.execute("UPDATE autopilot_goals SET status='stopped',next_wake=NULL,pause_reason=?,updated_at=? "
                             "WHERE project_id=? AND status NOT IN ('stopped','done')", (CANCELLED, now, project_id))
                # An unfinished note publication names inodes of the deleted folder and could never be settled.
                conn.execute('DELETE FROM wiki_file_pending WHERE project_id=?', (project_id,))
                conn.executemany('DELETE FROM settings WHERE key=?', [(key + project_id,) for key in FOLDER_SETTINGS])
                self.db.event(conn, 'project.deleted', {'path': project['path'], 'name': self.label(project)}, project_id)

    def recover(self):
        """At startup: a deletion interrupted by a stop or restart shows its projects again, paused, for another try."""
        rows = self.db.all('SELECT key,value FROM settings WHERE key LIKE ?', (DELETING + '%',))
        if rows:
            self.restore({row['key'].removeprefix(DELETING): json.loads(row['value']).get('status') for row in rows},
                         'The deletion was interrupted by a restart. Part of the folder may be gone. The project is '
                         'paused; you can try again.')
