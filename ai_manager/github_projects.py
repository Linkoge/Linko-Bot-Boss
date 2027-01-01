"""Create and rename a GitHub repository together with its local project. There is deliberately no delete action.

Each tier uses its own classic token with only `repo` scope, in a private file outside repositories.
Tokens are never stored in SQLite, events, logs, API responses, tasks, prompts or Git configuration.
"""
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import fence
from .config import CODE_ROOT
from .pipeline import RESTRICTED
from .registry import OFFLINE, git, git_result, safe_remote

API = 'https://api.github.com'
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
ORG = re.compile(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*')
COMPANY_ORG = 'github_company_org'
REMOTE = re.compile(r'^(?P<prefix>.*?github\.com[:/])(?P<owner>[^/:]+)/(?P<repo>[^/]+?)(?P<suffix>\.git)?/?$')
# Fixed allow-list; organization creation below also requires an exact match to the saved, validated org.
# Anything else (in particular DELETE) is refused locally.
ALLOWED = (('GET', re.compile(r'^/user$')), ('GET', re.compile(r'^/repos/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')), ('POST', re.compile(r'^/user/repos$')),
           ('PATCH', re.compile(r'^/repos/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')),
           ('GET', re.compile(r'^/user/repos\?per_page=100&sort=updated&page=[1-5]$')))
OWNER = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$')
IMPORT_URL = re.compile(r'^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)(?P<owner>[^/:\s]+)/(?P<repo>[^/\s]+?)(?:\.git)?/?$')
CLONE_TIMEOUT = 300
OFFLINE_ERROR = 'This is an offline project: it is local-only and GitHub actions are not available'
VISIBILITY_TTL = 24 * 3600
VISIBILITY_BATCH = 5
log = logging.getLogger(__name__)


class GitHubError(ValueError):
    """A rejected or failed action. `steps` states exactly what was and was not done."""

    def __init__(self, message, steps=None, *, status=None):
        super().__init__(message)
        self.steps = steps or []
        self.status = status


class LocalRenameError(Exception):
    def __init__(self, restored):
        self.restored = restored


def default_token_file():
    return Path(os.getenv('AI_MANAGER_GITHUB_TOKEN_FILE') or Path.home() / '.config' / 'linko-bot-manager' / 'github-token')


class TokenStore:
    def __init__(self, path):
        self.path = Path(path).expanduser()

    def configured(self):
        return self.path.is_file()

    def check_location(self):
        if any((parent / '.git').exists() for parent in self.path.resolve().parents):
            raise GitHubError('GitHub token files must be outside repositories')

    def read(self):
        self.check_location()
        try:
            if self.path.stat().st_mode & 0o077:
                raise GitHubError('The GitHub token file must be readable only by the service user (chmod 600)')
            token = self.path.read_text().strip()
        except FileNotFoundError:
            token = ''
        if not token:
            raise GitHubError('No GitHub token is saved. Enter one in Settings first')
        return token

    def write(self, token):
        self.check_location()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix='.token-')
        try:
            with os.fdopen(descriptor, 'w') as stream:
                stream.write(token + '\n')
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def remove(self):
        self.path.unlink(missing_ok=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def urllib_fetch(method, url, headers, body, timeout):
    """(status, headers, parsed JSON). HTTP error statuses are returned, not raised."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        open_request = urllib.request.build_opener(NoRedirect()).open if method == 'PATCH' else urllib.request.urlopen
        with open_request(request, timeout=timeout) as response:
            status, received, raw = response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        status, received, raw = error.code, error.headers, error.read()
    try:
        data = json.loads(raw or b'null')
    except ValueError:
        data = None
    return status, {k.lower(): v for k, v in received.items()}, data


def valid_org(name):
    return isinstance(name, str) and 1 <= len(name) <= 39 and ORG.fullmatch(name) is not None


class GitHubApi:
    def __init__(self, store, fetch=None, company_org=None):
        self.store, self.fetch = store, fetch or urllib_fetch
        self.company_org = company_org or (lambda: '')

    def request(self, method, path, payload=None, token=None):
        org = self.company_org()
        org_creation = method == 'POST' and valid_org(org) and path == f'/orgs/{org}/repos'
        org_check = method == 'GET' and valid_org(org) and path in {f'/user/memberships/orgs/{org}', f'/orgs/{org}'}
        if not (org_creation or org_check) and not any(m == method and rule.fullmatch(path) for m, rule in ALLOWED):
            raise GitHubError('This GitHub action is not available')
        token = token or self.store.read()
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'linko-bot-boss',
                   'Content-Type': 'application/json'}
        try:
            status, received, data = self.fetch(method, API + path, headers,
                                                json.dumps(payload).encode() if payload is not None else None, 20)
        except Exception:
            # Transport errors can echo request details. Never keep their text.
            raise GitHubError('GitHub could not be reached') from None
        if status >= 300:
            if org_creation and status in (401, 403, 404):
                raise GitHubError(f"GitHub refused organization creation ({status}). The token's account needs "
                                  f'permission to create repositories in the organization {org}')
            raise GitHubError(self.explain(status, data, token), status=status)
        return received, data or {}

    @staticmethod
    def explain(status, data, token):
        text = ''
        if isinstance(data, dict):
            text = str(data.get('message') or '')
            errors = data.get('errors')
            if isinstance(errors, list):
                text += ' ' + ' '.join(str(e.get('message', '')) for e in errors if isinstance(e, dict))
        text = text.replace(token, '***').strip()[:200]
        if status in (401, 403) and not text:
            text = 'token rejected or not permitted'
        return f'GitHub refused the request ({status}){": " + text if text else ""}'


def step(steps, name, status, detail=''):
    steps.append({'step': name, 'status': status, **({'detail': detail} if detail else {})})


class GitHubProjects:
    def __init__(self, db, registry, settings, pipeline, store=None, fetch=None):
        self.db, self.registry, self.settings, self.pipeline = db, registry, settings, pipeline
        self.store = store or TokenStore(settings.github_token_file or default_token_file())
        # In-place migration: the existing github-token file is Personal, never copied to Company.
        company_path = settings.github_company_token_file or self.store.path.with_name('github-company-token')
        if Path(company_path).expanduser().resolve() == self.store.path.resolve():
            raise ValueError('Personal and Company token files must be separate')
        self.stores = {'personal': self.store, 'company': TokenStore(company_path)}
        self.api = GitHubApi(self.store, fetch, self.company_org)
        self.apis = {'personal': self.api, 'company': GitHubApi(self.stores['company'], fetch, self.company_org)}

    def tier(self, tier):
        self.guard()
        if tier not in self.stores:
            raise GitHubError('Choose Personal or Company')
        return tier

    def require_token(self, tier):
        self.tier(tier)
        if not self.stores[tier].configured():
            raise GitHubError(f'No GitHub token is saved for {tier.title()}. Open GitHub settings first')
        return self.stores[tier].read()

    def push_credentials(self, project):
        tier = project.get('github_tier')
        if tier == OFFLINE:
            raise GitHubError(OFFLINE_ERROR)
        return self.require_token(tier)

    def company_org(self):
        return self.db.setting(COMPANY_ORG, '')

    def save_company_org(self, org):
        self.guard()
        org = org.strip()
        if org and not valid_org(org):
            raise GitHubError('Use a GitHub organization name: 1-39 letters or digits with single hyphens '
                              'between them (no spaces, underscores or URL)')
        if org != self.company_org():
            previous = self.token_status('company')
            self.db.set_setting('github_validation:company', {'login': previous['login'], 'validation': 'unvalidated'})
        self.db.set_setting(COMPANY_ORG, org)
        return self.status()

    def guard(self):
        if self.settings.restricted:
            raise ValueError(RESTRICTED)

    @staticmethod
    def check_name(name):
        if not isinstance(name, str) or not NAME.fullmatch(name) or name.endswith('.git') or '..' in name:
            raise GitHubError('Use 1-100 letters, digits, dots, hyphens or underscores, starting with a letter or digit')
        return name

    def status(self):
        self.guard()
        return {'configured': self.store.configured(), 'company_org': self.company_org(),
                **{tier: self.token_status(tier) for tier in self.stores}}

    def token_status(self, tier):
        self.tier(tier)
        configured = self.stores[tier].configured()
        return {'configured': configured, 'login': '', 'validation': 'unvalidated' if configured else 'missing',
                **(self.db.setting('github_validation:' + tier, {}) if configured else {})}

    def save_token(self, token, tier='personal'):
        """Accept only a classic token with `repo` and without `delete_repo`, then store it."""
        self.tier(tier)
        token = (token or '').strip()
        if not 20 <= len(token) <= 255 or re.search(r'\s', token):
            raise GitHubError('That does not look like a GitHub personal access token')
        result = self.check_token(token, tier)
        self.stores[tier].write(token)
        self.db.set_setting('github_validation:' + tier, result)
        return self.token_status(tier)

    def check_token(self, token, tier):
        api = self.apis[tier]
        received, data = api.request('GET', '/user', token=token)
        scopes = {s.strip() for s in received.get('x-oauth-scopes', '').split(',') if s.strip()}
        if 'x-oauth-scopes' not in received:
            raise GitHubError('Use a classic personal access token, not a fine-grained one')
        if 'repo' not in scopes:
            raise GitHubError('The token needs the repo scope')
        if scopes - {'repo'}:
            raise GitHubError('The token must have only the repo scope; remove every other scope, delete_repo especially')
        login = data.get('login', '')
        if not valid_org(login) or token in login:
            raise GitHubError('GitHub returned an invalid account name')
        result = {'login': login, 'validation': 'valid'}
        if tier == 'company':
            result['org_permission'] = self.check_company_permission(api, token)
        return result

    def check_company_permission(self, api, token):
        org = self.company_org()
        if not valid_org(org):
            return 'Configure the company organization, then Validate again.'
        try:
            _, membership = api.request('GET', f'/user/memberships/orgs/{org}', token=token)
            _, organization = api.request('GET', f'/orgs/{org}', token=token)
        except GitHubError:
            # repo-only tokens may not expose membership/policy. Never ask for read:org scope.
            return 'GitHub did not expose organization permissions with repo-only scope; creation will verify access.'
        if membership.get('state') != 'active':
            raise GitHubError('The Company account is not an active member of the configured organization')
        if membership.get('role') == 'admin':
            return f'Organization owner: can create public repositories in {org}.'
        allowed = organization.get('members_can_create_public_repositories')
        if allowed is None:
            allowed = organization.get('members_can_create_repositories')
        if allowed is False:
            raise GitHubError('The organization does not allow this Company account to create public repositories')
        return (f'Organization policy allows public repository creation in {org}.' if allowed is True else
                'Active organization member; GitHub did not expose creation policy. Creation will verify access.')

    def validate_token(self, tier='personal'):
        self.tier(tier)
        try:
            result = self.check_token(self.require_token(tier), tier)
        except GitHubError:
            previous = self.token_status(tier)
            self.db.set_setting('github_validation:' + tier, {'login': previous['login'], 'validation': 'invalid'})
            raise
        self.db.set_setting('github_validation:' + tier, result)
        return self.token_status(tier)

    def remove_token(self, tier='personal'):
        self.tier(tier)
        self.stores[tier].remove()
        self.db.set_setting('github_validation:' + tier, {})
        return self.token_status(tier)

    def registered(self, folder):
        """A removed or deleted project does not reserve its path: Registry.add brings it back."""
        return self.db.one("SELECT 1 FROM projects WHERE path=? AND status!='removed'", (str(folder),))

    # ---- create -----------------------------------------------------------------------------------------------

    def create(self, name, tier='personal', public_confirmed=False):
        self.guard()
        self.check_name(name)
        if tier not in {'personal', 'company'}:
            raise GitHubError('Choose Personal or Company')
        company = tier == 'company'
        org = self.company_org()
        if company and not valid_org(org):
            raise GitHubError('Company is unavailable. Configure the company organization in Settings → GitHub')
        if company and public_confirmed is not True:
            raise GitHubError('Confirm that the Company repository will be public before creating it')
        private = not company
        root = self.settings.project_roots[0]
        folder = root / name
        if folder.exists() or folder.is_symlink() or self.registered(folder):
            raise GitHubError(f'The folder {name} already exists; nothing was created')
        steps = []
        self.require_token(tier)
        if company:
            # Prepare the initial project before creating the confirmed public repository.
            folder.mkdir(parents=True)
            try:
                self.initialize(folder, name, None)
                step(steps, 'create local folder and git init', 'done', str(folder))
            except Exception as error:
                message = str(error) if isinstance(error, GitHubError) else 'Could not prepare the project'
                step(steps, 'prepare project', 'failed', message)
                self.remove_new_folder(folder, steps)
                raise GitHubError(message + '. No GitHub repository was created', steps) from None
        try:
            _, repo = self.apis[tier].request('POST', f'/orgs/{org}/repos' if company else '/user/repos',
                                       {'name': name, 'private': private})
        except GitHubError as error:
            step(steps, 'create GitHub repository', 'failed', str(error))
            if company:
                self.remove_new_folder(folder, steps)
            raise GitHubError(f'{error}. Nothing was created', steps) from None
        remote = repo.get('ssh_url') or ''
        step(steps, 'create GitHub repository', 'done', repo.get('full_name', name))
        try:
            if not REMOTE.match(remote):
                raise ValueError('GitHub returned no usable repository address')
            if company:
                self.set_remote(folder, remote)
            else:
                folder.mkdir(parents=True)
                self.initialize(folder, name, remote)
                step(steps, 'create local folder and git init', 'done', str(folder))
        except Exception as error:
            step(steps, 'create local folder and git init', 'failed', self.safe_text(error))
            self.remove_new_folder(folder, steps)
            step(steps, 'register in manager', 'not run')
            raise GitHubError(self.leftover(repo, steps), steps) from None
        try:
            project = self.registry.add(folder, github_tier=tier)
            step(steps, 'register in manager', 'done')
        except Exception as error:
            step(steps, 'register in manager', 'failed', self.safe_text(error))
            self.remove_new_folder(folder, steps)
            raise GitHubError(self.leftover(repo, steps), steps) from None
        self.db.run('DELETE FROM settings WHERE key=?', ('github_backup:' + project['id'],))  # fresh backup receipt
        self.registry.cache_repo_visibility(project['id'], 'private' if private else 'public')
        return {'result': 'done', 'message': f'Created {repo.get("full_name", name)} and registered the project',
                'project': self.registry.get(project['id']), 'repository': repo.get('full_name', name),
                'private': bool(repo.get('private', private)), 'tier': tier, 'steps': steps}

    def list_repos(self):
        """The owner's repositories (Personal token). Without a saved token: no list, the paste field still works."""
        self.guard()
        if not self.store.configured():
            return {'configured': False, 'repos': []}
        repos = []
        for page in range(1, 6):
            _, data = self.api.request('GET', f'/user/repos?per_page=100&sort=updated&page={page}')
            batch = data if isinstance(data, list) else []
            repos += [{'full_name': r['full_name'], 'private': bool(r.get('private'))} for r in batch
                      if isinstance(r, dict) and isinstance(r.get('full_name'), str) and r['full_name'].count('/') == 1]
            if len(batch) < 100:
                break
        return {'configured': True, 'repos': repos}

    @staticmethod
    def parse_import_url(url):
        """(owner, repo, form) for a github.com repository address, or a GitHubError. Nothing else is accepted."""
        match = IMPORT_URL.match(url.strip()) if isinstance(url, str) and len(url) <= 300 else None
        if not match or not OWNER.match(match['owner']) or not NAME.match(match['repo']) or '..' in match['repo']:
            raise GitHubError('Enter a github.com repository address such as https://github.com/owner/name')
        return match['owner'], match['repo'], 'https' if url.strip().startswith('https') else 'ssh'

    def existing_checkout(self, owner, repo):
        wanted = (owner.lower(), repo.lower())

        def matches(path):
            found = REMOTE.match(git(Path(path), 'remote', 'get-url', 'origin')) if Path(path).is_dir() else None
            return bool(found) and (found['owner'].lower(), found['repo'].lower()) == wanted
        for project in self.registry.list():
            if matches(project['path']):
                return Path(project['path'])
        for root in self.settings.project_roots:
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    if not child.is_symlink() and (child / '.git').exists() and matches(child):
                        return child
        return None

    def import_repo(self, url):
        """Clone a GitHub repository into the projects folder and register it; reuse a checkout that already exists."""
        self.guard()
        owner, repo, form = self.parse_import_url(url)
        existing = self.existing_checkout(owner, repo)
        if existing:
            project = self.registry.add(existing)
            return {'project': project, 'path': str(existing), 'cloned': False, 'message': f'Imported to {existing}'}
        # Match the same namespace that create() uses for Company. Read access (public HTTPS or SSH)
        # says nothing about which token has write access. Save the tier even if its token is missing.
        tier = 'company' if owner.casefold() == self.company_org().casefold() else 'personal'
        store = self.stores[tier]
        folder = self.settings.project_roots[0] / repo
        if folder.exists() or folder.is_symlink() or self.registered(folder):
            raise GitHubError(f'The folder {repo} already exists and is a different repository')
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_GLOBAL': os.devnull,
               'GIT_SSH_COMMAND': 'ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new'}
        for key in [k for k in env if k.startswith('GIT_CONFIG_') and k != 'GIT_CONFIG_GLOBAL']:
            del env[key]
        address = f'https://github.com/{owner}/{repo}.git' if form == 'https' else f'git@github.com:{owner}/{repo}.git'
        if form == 'https':
            env.update(GIT_ASKPASS='/bin/false', GIT_CONFIG_COUNT='1',
                       GIT_CONFIG_KEY_0='credential.helper', GIT_CONFIG_VALUE_0='')
            if store.configured():
                # The token travels in the environment, never in argv, a URL or git configuration files.
                basic = base64.b64encode(b'x-access-token:' + store.read().encode()).decode()
                env.update(GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_1='http.https://github.com/.extraheader',
                           GIT_CONFIG_VALUE_1='Authorization: Basic ' + basic)
        try:
            result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull, 'clone', '--quiet', '--', address, str(folder)],
                                    capture_output=True, timeout=CLONE_TIMEOUT, env=env, stdin=subprocess.DEVNULL)
            failed = result.returncode != 0
        except subprocess.TimeoutExpired:
            failed, result = True, None
        if failed:
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            raise GitHubError('Cloning took too long and was stopped' if result is None else
                              'Repository not found, or this machine has no GitHub access to it')
        try:
            project = self.registry.add(folder, github_tier=tier)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise GitHubError('The repository was cloned but could not be registered; nothing was kept') from None
        return {'project': project, 'path': str(folder), 'cloned': True, 'message': f'Imported to {folder}'}

    def create_offline(self, name):
        """Local-only project: folder + git init on main, registered as offline. Nothing contacts GitHub."""
        self.guard()
        self.check_name(name)
        folder = self.settings.project_roots[0] / name
        if folder.exists() or folder.is_symlink() or self.registered(folder):
            raise GitHubError(f'The folder {name} already exists; nothing was created')
        steps = []
        folder.mkdir(parents=True)
        try:
            self.initialize(folder, name, None)
            step(steps, 'create local folder and git init', 'done', str(folder))
            project = self.registry.add(folder, github_tier=OFFLINE)
            step(steps, 'register in manager', 'done')
        except Exception as error:
            step(steps, 'create offline project', 'failed', self.safe_text(error))
            self.remove_new_folder(folder, steps)
            raise GitHubError('Could not create the offline project. Nothing was kept', steps) from None
        return {'result': 'done', 'message': f'Created offline project {name}', 'project': project,
                'tier': OFFLINE, 'steps': steps}

    def refresh_visibility(self):
        """Bounded refresh of cached repository visibility: stale entries only, a few per call, never offline."""
        self.guard()
        now, checked = time.time(), 0
        for project in self.registry.list():
            tier = project.get('github_tier') or 'personal'
            if tier == OFFLINE or checked >= VISIBILITY_BATCH:
                continue
            cached = self.db.setting('github_visibility:' + project['id']) or {}
            if now - cached.get('checked_at', 0) < VISIBILITY_TTL:
                continue
            match = REMOTE.match(git(Path(project['path']), 'remote', 'get-url', 'origin')) if Path(project['path']).is_dir() else None
            if not match or not self.stores[tier].configured():
                continue
            checked += 1
            try:
                _, repo = self.apis[tier].request('GET', f'/repos/{match["owner"]}/{match["repo"]}')
            except GitHubError:
                continue
            if isinstance(repo.get('private'), bool):
                self.registry.cache_repo_visibility(project['id'], 'private' if repo['private'] else 'public')
        return {'refreshed': checked, 'projects': self.registry.list()}

    @staticmethod
    def initialize(folder, name, remote):
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_GLOBAL': os.devnull}
        identity = ['-c', 'user.name=Linko Bot Boss', '-c', 'user.email=linko-bot-boss@localhost',
                    '-c', 'core.hooksPath=' + os.devnull, '-c', 'commit.gpgsign=false']
        (folder / 'README.md').write_text(f'# {name}\n')
        for args in (['init', '-q', '-b', 'main'], *([['remote', 'add', 'origin', remote]] if remote else []), ['add', 'README.md'],
                     [*identity, 'commit', '-q', '-m', 'Initial commit']):
            subprocess.run(['git', '-C', str(folder), *args], check=True, capture_output=True, timeout=60, env=env)

    @staticmethod
    def remove_new_folder(folder, steps):
        """Only ever the folder this very action created."""
        try:
            shutil.rmtree(folder)
            step(steps, 'remove the new local folder', 'rolled back')
        except OSError:
            step(steps, 'remove the new local folder', 'failed', f'{folder} must be removed manually')

    @staticmethod
    def leftover(repo, steps):
        return (f'Stopped. The GitHub repository {repo.get("full_name", "")} WAS created and was not deleted: '
                'this application cannot delete repositories. Delete or reuse it on GitHub. '
                + '; '.join(f'{s["step"]}: {s["status"]}' for s in steps))

    # ---- rename -----------------------------------------------------------------------------------------------

    def inspect_rename(self, project_id, new_name=None):
        """Read the checkout and its blockers without changing the filesystem or database."""
        self.guard()
        project = self.registry.get(project_id)
        if project.get('github_tier') == OFFLINE:
            raise GitHubError(OFFLINE_ERROR)
        if project['status'] == 'removed' or self.registry.deleting(project_id):
            raise GitHubError('Project removed or being deleted')
        old_path = Path(project['path'])
        if CODE_ROOT.is_relative_to(old_path.resolve()):
            raise GitHubError("Bot Boss cannot rename its own live checkout")
        if not old_path.is_dir() or old_path.is_symlink():
            raise GitHubError('Project folder is offline')
        if new_name is not None:
            self.check_name(new_name)
            if old_path.name == new_name:
                raise GitHubError('The project already has that name')
            self.check_rename_destination(old_path.with_name(new_name))
        if self.db.one("SELECT 1 FROM projects WHERE status!='removed' AND substr(path,1,?)=?",
                       (len(str(old_path)) + 1, str(old_path) + '/')):
            raise GitHubError('The folder contains another registered project')
        top = git_result(old_path, 'rev-parse', '--show-toplevel', timeout=3)
        if top.returncode or top.stdout.rstrip('\n') != str(old_path):
            raise GitHubError('The project has no supported github.com origin')
        urls = self.rename_urls(old_path)
        origin = self.rename_origin(urls[0][0]) if len(urls[0]) == 1 else None
        if not origin:
            raise GitHubError('The project has no supported github.com origin')
        if len(urls[1]) > 4 or any(not self.rename_origin(url) for url in urls[1]):
            raise GitHubError('The project has an unsupported GitHub push URL')
        if new_name is not None and origin['repo'].casefold() == new_name.casefold():
            raise GitHubError('The GitHub repository already has that name')
        self.ensure_idle(project_id)
        return project, origin, urls

    @staticmethod
    def rename_origin(url):
        if not IMPORT_URL.fullmatch(url):
            return None
        match = REMOTE.fullmatch(url)
        if match and OWNER.fullmatch(match['owner']) and NAME.fullmatch(match['repo']):
            return match
        return None

    @staticmethod
    def rename_urls(path):
        urls = []
        for key in ('url', 'pushurl'):
            result = git_result(path, 'config', '--null', '--local', '--get-all', f'remote.origin.{key}', timeout=3)
            if result.returncode not in (0, 1):
                raise GitHubError('Git origin could not be read')
            urls.append(result.stdout.split('\0')[:-1])
        return urls

    def check_rename_destination(self, path):
        if os.path.lexists(path) or self.db.one('SELECT 1 FROM projects WHERE path=?', (str(path),)):
            raise GitHubError(f'The folder {path.name} already exists')

    def ensure_idle(self, project_id):
        if self.db.one("SELECT 1 FROM tasks WHERE project_id=? AND state='running'", (project_id,)) or self.db.one(
                'SELECT 1 FROM executions WHERE project_id=? AND finished_at IS NULL', (project_id,)):
            raise GitHubError('This project has a running task or execution. Rename after it finishes')
        try:
            setup = self.pipeline.setup(project_id, migrate=False)
        except ValueError:
            setup = True
        if setup is not None or self.pipeline.pending():
            raise GitHubError('A saved deploy setup or pending deployment uses the project folder path')

    def rename(self, project_id, new_name):
        self.guard()
        self.check_name(new_name)
        try:
            with fence.hold(self.db.path.parent, exclusive=True, wait=5):
                project, origin, urls = self.inspect_rename(project_id, new_name)
                self.require_token(project.get('github_tier') or 'personal')
                return self.rename_locked(project, new_name, origin, urls)
        except fence.Busy:
            raise GitHubError('A merge or deploy is using the checkout. Try again shortly') from None

    def rename_locked(self, project, new_name, origin, urls):
        steps, owner, old_repo = [], origin['owner'], origin['repo']
        api = self.apis[project.get('github_tier') or 'personal']
        try:
            api.request('PATCH', f'/repos/{owner}/{old_repo}', {'name': new_name})
            step(steps, 'rename GitHub repository', 'done', f'{owner}/{old_repo} -> {owner}/{new_name}')
        except GitHubError as error:
            step(steps, 'rename GitHub repository', 'failed', str(error))
            raise GitHubError(f'{error}. Nothing was changed', steps) from None
        old_path = Path(project['path'])
        try:
            self.apply_local_rename(project, old_path, old_path.with_name(new_name), urls, steps)
        except LocalRenameError as error:
            if error.restored:
                try:
                    api.request('PATCH', f'/repos/{owner}/{new_name}', {'name': old_repo})
                    step(steps, 'rename GitHub repository back', 'rolled back')
                except GitHubError:
                    step(steps, 'rename GitHub repository back', 'failed')
            raise GitHubError('Rename stopped. See the step report.', steps) from None
        return {'result': 'done', 'message': f'Renamed to {new_name} (GitHub, folder, remote and manager)',
                'project': self.registry.get(project['id']), 'steps': steps}

    def apply_local_rename(self, project, old_path, new_path, urls, steps, *, moved=False, commit=None, undoing=None):
        target = self.renamed_urls(urls, new_path.name)
        stage = 'rename local folder'
        try:
            if not moved:
                self.check_rename_destination(new_path)
                fence.rename_checkout(old_path, new_path)
                moved = True
            fence.sync_checkout_parent(new_path)
            step(steps, stage, 'done', f'{old_path.name} -> {new_path.name}')
            stage = 'update git remote'
            self.write_rename_urls(new_path, target)
            step(steps, stage, 'done')
            stage = 'update project in manager'
            self.repair_worktrees(new_path, old_path)
            self.update_project(project, new_path, new_path.name, old_path.name, target[0][0], commit=commit)
            step(steps, stage, 'done')
        except Exception as error:
            step(steps, stage, 'failed', self.safe_text(error))
            if undoing:
                undoing(steps)
            restored = not moved or self.undo_local_rename(old_path, new_path, urls, steps)
            raise LocalRenameError(restored) from None

    @classmethod
    def renamed_urls(cls, urls, name):
        owner = cls.rename_origin(urls[0][0])['owner']

        def replace(url):
            match = cls.rename_origin(url)
            return f'{match["prefix"]}{owner}/{name}{match["suffix"] or ""}'

        return [[replace(url) for url in entries] for entries in urls]

    @staticmethod
    def write_rename_urls(path, urls):
        for key, values in zip(('remote.origin.url', 'remote.origin.pushurl'), urls):
            if not values:
                continue
            git_result(path, 'config', '--local', '--replace-all', key, values[0], timeout=3).check_returncode()
            for value in values[1:]:
                git_result(path, 'config', '--local', '--add', key, value, timeout=3).check_returncode()

    def undo_local_rename(self, old_path, new_path, urls, steps, *, moved=True):
        label = 'restore git remote'
        try:
            path = new_path if moved else old_path
            if self.rename_urls(path) != urls:
                self.write_rename_urls(path, urls)
            if any(row['step'] == 'update git remote' for row in steps):
                step(steps, label, 'rolled back')
            label = 'rename local folder back'
            if path == new_path:
                if os.path.lexists(old_path):
                    raise GitHubError('Original folder is occupied')
                fence.rename_checkout(new_path, old_path)
            fence.sync_checkout_parent(old_path)
            self.repair_worktrees(old_path, new_path)
            step(steps, label, 'rolled back')
            return True
        except Exception as error:
            step(steps, label, 'failed', self.safe_text(error))
            return False

    @staticmethod
    def set_remote(path, url):
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}

        def run(*args, check=True):
            return subprocess.run(['git', '-C', str(path), *args], check=check, capture_output=True, timeout=30, env=env)

        if run('remote', 'get-url', 'origin', check=False).returncode:
            run('remote', 'add', 'origin', url)
        else:
            run('remote', 'set-url', 'origin', url)
        if run('config', '--get', 'remote.origin.pushurl', check=False).returncode == 0:
            run('remote', 'set-url', '--push', 'origin', url)

    @staticmethod
    def repair_worktrees(path, previous):
        """Repair retained task workspaces before committing the project row."""
        listing = git_result(path, 'worktree', 'list', '--porcelain', '-z', timeout=5)
        listing.check_returncode()
        others = [part[9:] for part in listing.stdout.split('\0') if part.startswith('worktree ')][1:]
        retained = [path / candidate.relative_to(previous) if candidate.is_relative_to(previous) else candidate
                    for candidate in map(Path, others)]
        if retained:
            git_result(path, 'worktree', 'repair', *map(str, retained), timeout=10).check_returncode()

    def update_project(self, project, new_path, new_name, old_name, new_remote, *, commit=None):
        project_id, old_path = project['id'], project['path']
        with self.db.transaction() as conn:
            display = conn.execute('SELECT display_name FROM projects WHERE id=?', (project_id,)).fetchone()[0]
            conn.execute(
                'UPDATE projects SET name=?,path=?,repository=?,display_name=?,revision=revision+1,updated_at=? WHERE id=?',
                (new_name, str(new_path), safe_remote(new_remote), None if display == old_name else display,
                 time.time(), project_id))
            self.move_project_paths(conn, project_id, old_path, str(new_path))
            self.db.event(conn, 'project.renamed', {'from': old_name, 'to': new_name}, project_id)
            if commit:
                commit(conn)

    @staticmethod
    def move_project_paths(conn, project_id, old, new):
        def moved(path):
            if isinstance(path, str) and (path == old or path.startswith(old + '/')):
                return new + path[len(old):]
            return path

        # Wiki note paths are relative to their absolute root. Defer the roots' foreign keys until both sides move.
        conn.execute('PRAGMA defer_foreign_keys=ON')
        prefix = (project_id, old, len(old) + 1, old + '/')
        for table in ('wiki_versions', 'wiki_file_roots', 'wiki_file_heads', 'wiki_file_pending'):
            conn.execute(f'UPDATE {table} SET root=? || substr(root,?) WHERE project_id=? '
                         'AND (root=? OR substr(root,1,?)=?)', (new, len(old) + 1, *prefix))
        for table, column in (('executions', 'worktree'), ('tasks', 'workspace'), ('conversations', 'session_cwd')):
            conn.execute(f'UPDATE {table} SET {column}=? || substr({column},?) WHERE project_id=? '
                         f'AND ({column}=? OR substr({column},1,?)=?)', (new, len(old) + 1, *prefix))
        # Older project chats did not persist their launch directory separately from the project row.
        conn.execute('UPDATE conversations SET session_cwd=? WHERE project_id=? AND thread_id IS NOT NULL '
                     'AND session_cwd IS NULL', (new, project_id))
        key = 'wiki_migration:' + project_id
        if row := conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone():
            state = json.loads(row[0])
            if 'root' in state:
                state['root'] = moved(state['root'])
            if 'sources' in state:
                state['sources'] = {moved(root): value for root, value in state['sources'].items()}
            conn.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(state), key))

    def safe_text(self, error):
        # Git and OS errors may carry paths or URLs; the type alone is enough for the owner.
        return type(error).__name__
