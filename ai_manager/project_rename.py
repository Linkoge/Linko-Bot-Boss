"""Owner-initiated repository rename. Main owns GitHub and the host owns its checkout."""
import hashlib
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import fence, machine_projects, machines
from .github_projects import NAME, OWNER, GitHubError, LocalRenameError, step

VERSION = 1
ID = re.compile(r'[a-f0-9]{32}')
PROJECT = re.compile(r'[A-Za-z0-9_-]{1,64}')
TIERS = {'personal', 'company'}
TERMINAL = ('done', 'failed')
STEPS = ('rename GitHub repository', 'rename local folder', 'update git remote', 'update project in manager')
UNDO = ('restore git remote', 'rename local folder back', 'rename GitHub repository back')
BLOCKERS = {
    'This is an offline project': 'Offline project',
    'Project removed': 'Project removed or being deleted',
    'Project folder is offline': 'Project folder is offline',
    'The project has no supported': 'No supported GitHub origin',
    'The project has an unsupported': 'Unsupported GitHub push URL',
    'This project has a running': 'Task or execution running',
    'A saved deploy setup': 'Saved deploy setup or pending deploy uses the folder path',
    'Bot Boss cannot': "Bot Boss's own checkout",
    'The folder contains': 'Contains another registered project',
    'The project already': 'The project already has that name',
    'The GitHub repository already': 'The repository already has that name',
}
OTHER_BLOCKERS = (
    'Could not check the checkout', 'The destination folder is taken', 'The project changed since validation',
    'Another rename is pending for this project', 'The checkout changed during the rename',
)


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def identity(row):
    return (matches(OWNER, row.get('owner')) and matches(NAME, row.get('repo'))
            and type(row.get('tier')) is str and row['tier'] in TIERS)


def fields(row, *keys):
    return isinstance(row, dict) and row.keys() == set(keys)


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError('Duplicate packet field')
    return row


def valid_name(name):
    return matches(NAME, name) and '..' not in name and not name.endswith('.git')


def snapshot(project, urls):
    info = Path(project['path']).stat()
    return [info.st_dev, info.st_ino], hashlib.sha256(json.dumps(
        [project['path'], info.st_dev, info.st_ino, project.get('github_tier'), urls]).encode()).hexdigest()


def blocker(error):
    message = str(error)
    if re.fullmatch(r'The folder [A-Za-z0-9._-]+ already exists', message):
        return 'The destination folder is taken'
    return next((reason for prefix, reason in BLOCKERS.items() if message.startswith(prefix)), OTHER_BLOCKERS[0])


def report(steps):
    names = {row['step'] for row in steps}
    return steps + [{'step': label, 'status': 'not run'} for label in STEPS if label not in names]


class Journal:
    def __init__(self, db, side):
        self.db, self.side = db, side

    def read(self, operation):
        row = self.db.one('SELECT * FROM project_renames WHERE side=? AND id=?', (self.side, operation))
        return self.unpack(row) if row else None

    @staticmethod
    def unpack(row):
        return {**row, 'data': json.loads(row['data'])}

    def pending(self):
        return [self.unpack(row) for row in self.db.all(
            "SELECT * FROM project_renames WHERE side=? AND phase NOT IN ('done','failed') ORDER BY rowid", (self.side,))]

    def save(self, row, phase, data=None, *, conn=None):
        details = row['data'] if data is None else data
        query = ("INSERT INTO project_renames(side,id,machine,project_id,phase,data) VALUES(?,?,?,?,?,?) "
                 "ON CONFLICT(side,id) DO UPDATE SET phase=excluded.phase,data=excluded.data")
        args = (self.side, row['id'], row['machine'], row['project_id'], phase, json.dumps(details))
        if conn is None:
            self.db.run(query, args)
        else:
            conn.execute(query, args)
        return {**row, 'phase': phase, 'data': details}


class Host:
    def __init__(self, github):
        self.github = github
        self.journal = Journal(github.db, 'host')

    def inspect(self, project_id, name=None):
        try:
            project, origin, urls = self.github.inspect_rename(project_id, name)
            _, fingerprint = snapshot(project, urls)
            return {'owner': origin['owner'], 'repo': origin['repo'], 'tier': project.get('github_tier') or 'personal',
                    'snapshot': fingerprint}
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return {'reason': blocker(error)}

    def catalog(self):
        deadline = time.monotonic() + 2.5
        projects = []
        for project in self.github.registry.list()[:machine_projects.MAX_PROJECTS]:
            facts = self.inspect(project['id']) if time.monotonic() < deadline else {'reason': OTHER_BLOCKERS[0]}
            facts.pop('snapshot', None)
            projects.append({'id': project['id'], 'name': machine_projects.clean_name(
                project['display_name'] or project['name']) or 'Project', **facts})
        return {'version': VERSION, 'projects': projects}

    def receive(self, packet):
        if not isinstance(packet, dict) or type(packet.get('version')) is not int or packet['version'] != VERSION:
            raise ValueError('Invalid rename version')
        action = packet.get('op')
        if action == 'catalog' and fields(packet, 'version', 'op'):
            return self.catalog()
        project, operation = packet.get('project'), packet.get('id')
        if not matches(PROJECT, project):
            raise ValueError('Invalid project ID')
        if action == 'validate' and fields(packet, 'version', 'op', 'project', 'name') and valid_name(packet['name']):
            return {'version': VERSION, **self.inspect(project, packet['name'])}
        if not matches(ID, operation):
            raise ValueError('Invalid operation ID')
        if action == 'status' and fields(packet, 'version', 'op', 'id', 'project'):
            return self.status(operation, project)
        if (action == 'apply' and fields(packet, 'version', 'op', 'id', 'project', 'name', 'snapshot')
                and valid_name(packet['name']) and isinstance(packet['snapshot'], str)
                and re.fullmatch(r'[a-f0-9]{64}', packet['snapshot'])):
            return self.apply(operation, project, packet['name'], packet['snapshot'])
        raise ValueError('Invalid rename request')

    def status(self, operation, project):
        row = self.journal.read(operation)
        if row is None:
            return {'version': VERSION, 'state': 'missing'}
        if row['project_id'] != project:
            raise ValueError('Rename ID belongs to another project')
        return self.reply(row)

    def reply(self, row):
        result = {'version': VERSION, 'state': row['phase'], 'steps': row['data'].get('steps', [])}
        if row['phase'] == 'done':
            result['projects'] = machine_projects.own_projects(self.github.db)
        return result

    def apply(self, operation, project_id, name, fingerprint):
        try:
            with fence.hold(self.github.db.path.parent, wait=1):
                row = self.journal.read(operation)
                if row:
                    if (row['project_id'] != project_id or row['data']['name'] != name
                            or row['data']['snapshot'] != fingerprint):
                        raise ValueError('Rename ID belongs to another operation')
                    if row['phase'] not in TERMINAL:
                        row = self.continue_local(row)
                    return self.reply(row)
                data = {'name': name, 'snapshot': fingerprint}
                row = {'id': operation, 'machine': '', 'project_id': project_id, 'data': data}
                if any(r['project_id'] == project_id for r in self.journal.pending()):
                    return self.reply(self.fail(row, OTHER_BLOCKERS[3]))
                try:
                    project, _, urls = self.github.inspect_rename(project_id, name)
                    inode, current = snapshot(project, urls)
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    return self.reply(self.fail(row, blocker(error)))
                if current != fingerprint:
                    return self.reply(self.fail(row, OTHER_BLOCKERS[2]))
                old = Path(project['path'])
                data.update(old=str(old), new=str(old.with_name(name)), inode=inode, urls=urls)
                row = self.journal.save(row, 'applying')
                return self.reply(self.continue_local(row))
        except fence.Busy:
            return {'version': VERSION, 'state': 'busy'}

    def fail(self, row, reason):
        return self.journal.save(row, 'failed', {**row['data'], 'steps': [
            {'step': STEPS[1], 'status': 'failed', 'detail': reason}]})

    def continue_local(self, row):
        data, project_id = row['data'], row['project_id']
        old, new = Path(data['old']), Path(data['new'])

        def same_folder(path):
            if path.is_symlink():
                return False
            try:
                info = path.stat()
            except FileNotFoundError:
                return False
            return [info.st_dev, info.st_ino] == data['inode']

        moved = same_folder(new)
        if not moved and not same_folder(old):
            return row
        # A retry after a restart always verifies the checkout again before touching it.
        try:
            project = self.github.registry.get(project_id)
            self.github.ensure_idle(project_id)
            if project['path'] != str(old):
                return row
            if not moved and row['phase'] == 'applying':
                checked, _, checked_urls = self.github.inspect_rename(project_id, data['name'])
                if snapshot(checked, checked_urls)[1] != data['snapshot']:
                    return self.fail(row, OTHER_BLOCKERS[2])
            elif moved:
                current = self.github.rename_urls(new)
                target = self.github.renamed_urls(data['urls'], data['name'])
                if any(not set(actual) <= set(before + after) for actual, before, after in
                       zip(current, data['urls'], target)):
                    return row
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return row if moved or row['phase'] == 'undoing' else self.fail(row, blocker(error))
        if row['phase'] == 'undoing':
            steps = [item for item in data['steps'] if item['step'] not in UNDO]
            if self.github.undo_local_rename(old, new, data['urls'], steps, moved=moved):
                return self.journal.save(row, 'failed', {**data, 'steps': steps})
            return self.journal.save(row, 'undoing', {**data, 'steps': steps})
        steps = []

        def commit(conn):
            self.journal.save(row, 'done', {**data, 'steps': [*steps, {'step': STEPS[3], 'status': 'done'}]}, conn=conn)

        def undoing(progress):
            self.journal.save(row, 'undoing', {**data, 'steps': progress})

        try:
            self.github.apply_local_rename(project, old, new, data['urls'], steps, moved=moved,
                                           commit=commit, undoing=undoing)
        except LocalRenameError as error:
            return self.journal.save(row, 'failed' if error.restored else 'undoing', {**data, 'steps': steps})
        return self.journal.read(row['id'])

    def recover(self):
        # Complete work that this host already accepted before allowing discovery or the scheduler to use the folder.
        for row in self.journal.pending():
            self.apply(row['id'], row['project_id'], row['data']['name'], row['data']['snapshot'])


class Main:
    def __init__(self, github, host, directory):
        self.github, self.host, self.directory = github, host, directory
        self.journal = Journal(github.db, 'main')
        self.lock = threading.Lock()

    def call(self, url, op, **args):
        packet = {'version': VERSION, 'op': op, **args}
        if not url:
            return 'online', self.host.receive(packet)
        state, reply = machine_projects.rename_exchange(url, packet)
        if state == 'online' and (not isinstance(reply, dict) or type(reply.get('version')) is not int
                                  or reply['version'] != VERSION):
            return 'update', None
        return state, reply

    def catalog(self, listed):
        notes = {'offline': 'Machine offline', 'update': 'Machine needs an update', 'refused': 'Machine unavailable',
                 'unavailable': 'Machine unavailable'}
        saved = {row['url']: row['projects'] for row in self.directory.snapshot()}

        def group(machine):
            url = machine['url']
            if not machines.tailnet_host(machines.host_of(url)):
                state, projects = 'unavailable', []
            else:
                state, reply = self.call(url, 'catalog')
                projects = self.catalog_projects(reply) if state == 'online' else []
                if projects is None:
                    state, projects = 'unavailable', []
            note = notes.get(state, '')
            if note:
                cached = saved.get(url)
                if state == 'update' and cached is None:
                    cached = machine_projects.fetch_projects(url)
                projects = [{**row, 'reason': note} for row in cached or []]
            return {'id': machine['id'], 'name': machine_projects.clean_name(machine['name']),
                    'projects': projects, 'reason': note}

        with ThreadPoolExecutor(max_workers=32) as pool:
            groups = list(pool.map(group, listed))
        local = {'id': 'here', 'name': 'Main', 'reason': '', 'projects': self.host.catalog()['projects']}
        groups.insert(0, local)
        for group in groups:
            for project in group['projects']:
                if not project.get('reason') and not self.github.stores[project['tier']].configured():
                    project['reason'] = f"No {project['tier'].title()} GitHub token on Main"
        by_url = {m['url']: m['id'] for m in listed}
        pending = [{**self.result(row), 'machine': by_url.get(row['machine'], 'here' if not row['machine'] else ''),
                    'project': row['project_id'], 'owner': row['data']['owner'], 'repo': row['data']['repo'],
                    'name': row['data']['name']} for row in self.journal.pending()]
        return {'groups': groups, 'pending': pending}

    @staticmethod
    def catalog_projects(reply):
        rows = reply.get('projects')
        if not isinstance(rows, list) or len(rows) > machine_projects.MAX_PROJECTS:
            return None
        projects, seen = [], set()
        for row in rows:
            if (not isinstance(row, dict) or not matches(PROJECT, row.get('id')) or row['id'] in seen
                    or not machine_projects.clean_name(row.get('name'))):
                return None
            item = {'id': row['id'], 'name': machine_projects.clean_name(row['name'])}
            if fields(row, 'id', 'name', 'reason') and row['reason'] in (*BLOCKERS.values(), *OTHER_BLOCKERS):
                item['reason'] = row['reason']
            elif fields(row, 'id', 'name', 'owner', 'repo', 'tier') and identity(row):
                item.update(owner=row['owner'], repo=row['repo'], tier=row['tier'])
            else:
                return None
            projects.append(item)
            seen.add(row['id'])
        return projects

    def submit(self, listed, packet):
        operation = packet.get('id')
        fresh = fields(packet, 'id', 'machine', 'project', 'name', 'owner', 'repo', 'tier')
        if (not matches(ID, operation) or not fresh and not fields(packet, 'id') or fresh and (
                not matches(PROJECT, packet['machine']) or not matches(PROJECT, packet['project'])
                or not valid_name(packet['name']) or not identity(packet))):
            raise GitHubError('Invalid project rename request')
        if not self.lock.acquire(blocking=False):
            raise GitHubError('A rename request is already being handled. Try again shortly')
        try:
            return self.submit_locked(listed, packet, fresh)
        finally:
            self.lock.release()

    def submit_locked(self, listed, packet, fresh):
        operation = packet['id']
        by_id = {m['id']: m['url'] for m in listed}
        by_id['here'] = ''
        row = self.journal.read(operation)
        if row:
            if fresh and (by_id.get(packet['machine']) != row['machine'] or packet['project'] != row['project_id']
                          or any(packet[key] != row['data'][key] for key in ('name', 'owner', 'repo', 'tier'))):
                raise GitHubError('Rename ID belongs to another operation')
            if row['phase'] in TERMINAL:
                if row['phase'] == 'done' and row['machine'] in by_id.values():
                    self.refresh_directory(row)
                return self.result(row)
            if row['machine'] not in by_id.values():
                return self.result(row, 'The hosting machine is no longer listed. Restore its listing to resume.')
        else:
            if not fresh or packet['machine'] not in by_id:
                raise GitHubError('Unknown rename operation or machine')
            try:
                row = self.begin(by_id[packet['machine']], packet)
            except GitHubError as error:
                raise GitHubError(str(error), report(error.steps)) from None
        return self.advance(row)

    def begin(self, url, packet):
        project, name = packet['project'], packet['name']
        keys = ('owner', 'repo', 'tier')
        for other in self.journal.pending():
            if ((url, project) == (other['machine'], other['project_id'])
                    or (packet['owner'].casefold() == other['data']['owner'].casefold()
                        and {packet['repo'].casefold(), name.casefold()} &
                        {other['data']['repo'].casefold(), other['data']['name'].casefold()})):
                raise GitHubError('Resume the pending rename for this repository first')
        state, checked = self.call(url, 'validate', project=project, name=name)
        if state != 'online':
            raise GitHubError('Machine needs an update' if state == 'update' else 'Hosting machine is unavailable')
        if checked.get('reason') in (*BLOCKERS.values(), *OTHER_BLOCKERS):
            raise GitHubError(checked['reason'])
        fingerprint = checked.get('snapshot')
        if (not identity(checked) or not isinstance(fingerprint, str) or not re.fullmatch(r'[a-f0-9]{64}', fingerprint)
                or any(checked[k] != packet[k] for k in keys)):
            raise GitHubError('The selected repository changed. Reopen the dialog to check it again')
        self.github.check_name(name)
        owner, repo, tier = (checked[k] for k in keys)
        self.github.require_token(tier)
        api = self.github.apis[tier]
        source = self.repository(api, owner, repo)
        if not self.is_repo(source, owner, repo):
            raise GitHubError('GitHub did not confirm the selected repository at its current name')
        if self.repository(api, owner, name):
            raise GitHubError('The new repository name is taken on GitHub')
        data = {'owner': owner, 'repo': repo, 'tier': tier, 'name': name, 'snapshot': fingerprint,
                'repository_id': source['id'], 'steps': []}
        return self.journal.save({'id': packet['id'], 'project_id': project, 'machine': url, 'data': data}, 'github')

    @staticmethod
    def repository(api, owner, name):
        try:
            return api.request('GET', f'/repos/{owner}/{name}')[1]
        except GitHubError as error:
            if error.status != 404:
                raise
            return None

    @staticmethod
    def is_repo(response, owner, name, repository_id=None):
        return (isinstance(response, dict) and type(response.get('id')) is int and response['id'] > 0
                and isinstance(response.get('full_name'), str)
                and response['full_name'].casefold() == f'{owner}/{name}'.casefold()
                and (repository_id is None or response['id'] == repository_id))

    def advance(self, row):
        data = row['data']
        owner, repo, name = (data[k] for k in ('owner', 'repo', 'name'))
        api = self.github.apis[data['tier']]
        if row['phase'] in ('github', 'github_pending'):
            first = row['phase'] == 'github'
            if first:
                row = self.journal.save(row, 'github_pending')
            phase = self.change_github(api, data, repo, name, first)
            if phase == 'unknown':
                return self.result(row, 'GitHub rename is unconfirmed. Retry this operation to check GitHub.')
            if phase == 'failed':
                step(data['steps'], STEPS[0], 'failed', 'GitHub refused the rename')
                return self.result(self.journal.save(row, 'failed'))
            step(data['steps'], STEPS[0], 'done', f'{owner}/{repo} → {owner}/{name}')
            row = self.journal.save(row, 'host')
        if row['phase'] == 'host':
            response = self.apply_host(row)
            if response is None:
                return self.result(row, 'GitHub was renamed. The hosting machine has not confirmed its changes. '
                                        'Retry this operation to check and finish it.')
            data['steps'] += response['steps']
            if response['state'] == 'done':
                if row['machine'] and response['projects'] is not None:
                    self.directory.record(row['machine'], 'online', response['projects'])
                return self.result(self.journal.save(row, 'done'))
            row = self.journal.save(row, 'rollback')
        if row['phase'] in ('rollback', 'rollback_pending'):
            row = self.journal.save(row, 'rollback_pending')
            phase = self.change_github(api, data, name, repo, False)
            data['steps'] = [s for s in data['steps'] if s['step'] != UNDO[2]]
            status = 'rolled back' if phase == 'done' else 'failed'
            step(data['steps'], UNDO[2], status)
            if phase != 'done':
                return self.result(self.journal.save(row, 'rollback_pending'),
                                   'The host kept the original project. GitHub rollback is unconfirmed. Retry it here.')
            row = self.journal.save(row, 'failed')
        return self.result(row)

    def change_github(self, api, data, old, new, first):
        owner, repository_id = data['owner'], data['repository_id']
        try:
            if not first:
                target = self.repository(api, owner, new)
                if self.is_repo(target, owner, new, repository_id):
                    return 'done'
                source = self.repository(api, owner, old)
                if not self.is_repo(source, owner, old, repository_id) or (target is not None and (not isinstance(target, dict) or target.get('id') != repository_id)):
                    return 'unknown'
            response = api.request('PATCH', f'/repos/{owner}/{old}', {'name': new})[1]
            if self.is_repo(response, owner, new, repository_id):
                return 'done'
        except GitHubError as error:
            if first and error.status in (400, 401, 403, 404, 409, 422):
                return 'failed'
        return 'unknown'

    def apply_host(self, row):
        url, data = row['machine'], row['data']
        args = {'id': row['id'], 'project': row['project_id']}
        state, response = self.call(url, 'status', **args)
        if state != 'online':
            return None
        if response.get('state') in ('missing', 'applying', 'undoing'):
            state, response = self.call(url, 'apply', **args, name=data['name'], snapshot=data['snapshot'])
            if state != 'online' or response.get('state') not in TERMINAL:
                state, response = self.call(url, 'status', **args)
        if state != 'online' or response.get('state') not in TERMINAL:
            return None
        steps = response.get('steps')
        if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
            return None
        cleaned = []
        for item in steps:
            if (not isinstance(item, dict) or item.get('step') not in (*STEPS[1:], *UNDO[:2])
                    or item.get('status') not in ('done', 'failed', 'rolled back')):
                return None
            detail = item.get('detail')
            allowed = (*BLOCKERS.values(), *OTHER_BLOCKERS)
            step(cleaned, item['step'], item['status'], detail if detail in allowed else '')
        return {'state': response['state'], 'steps': cleaned, 'projects': machine_projects.clean_answer(response)}

    def refresh_directory(self, row):
        url = row['machine']
        if not url:
            return
        projects = machine_projects.fetch_projects(url)
        if projects is not None:
            self.directory.record(url, 'online', projects)

    @staticmethod
    def result(row, message=None):
        phase, data = row['phase'], row['data']
        if phase == 'done':
            message = f"Renamed to {data['name']} on GitHub and the hosting machine."
        elif phase == 'failed':
            message = 'Rename stopped. See the step report.'
        elif not message:
            message = {'host': 'GitHub was renamed. Resume to confirm the hosting machine.',
                       'rollback': 'The host kept the original project. Resume to roll back GitHub.',
                       'rollback_pending': 'GitHub rollback is unconfirmed. Resume to check it.'}.get(
                           phase, 'GitHub rename is unconfirmed. Resume to check it.')
        steps = list(data['steps'])
        if phase == 'github_pending':
            step(steps, STEPS[0], 'failed', 'Could not confirm the GitHub result')
        elif phase == 'host':
            step(steps, STEPS[1], 'failed', 'Could not confirm the hosting machine’s result')
        return {'id': row['id'], 'result': phase if phase in TERMINAL else 'pending', 'message': message,
                'steps': report(steps)}
