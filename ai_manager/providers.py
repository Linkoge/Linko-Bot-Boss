"""Codex and Claude behind one App Server interface, routed by exact model and thread.

The owner picks the active provider for new work. Existing assignments and manager turns keep
their exact model, so a pinned Codex assignment still runs on Codex after switching to Claude.
"""

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

from .codex import AppServer, CodexError


INACTIVE_RETRY_SECONDS = 60


def provider_of(model):
    return 'claude' if str(model or '').startswith('claude-') else 'codex'


def route_provider(pair, fallback='codex'):
    model = pair.get('model')
    return provider_of(model) if model else pair.get('provider', fallback)


async def start_for(server, provider=None):
    backend = server.backend(provider) if isinstance(server, ProviderServer) else server
    await backend.start()
    return backend


async def resolve_route(server, pair):
    """Validate a pair using only its own provider. Keep default resolution on that same backend."""
    model = pair.get('model')
    backend = await start_for(server, route_provider(pair, None))
    return backend.route(model, pair.get('effort'))


class ClaudeServer(AppServer):
    provider = 'claude'
    account_required = 'claude'
    canonical_dynamic_tools = False

    def __init__(self, settings, native=False):
        super().__init__(settings, native)
        self.config = {}

    def command(self):
        # "app-server" in argv lets orphan recovery recognize this owned process group.
        host = Path(__file__).with_name('claude_host.py')  # Self-contained; independent of cwd/sys.path.
        binary = self.settings.claude_bin if self.isolation else self.local_binary()
        args = [sys.executable, '-I', str(host), 'app-server', '--data', str(self.settings.data_dir), '--claude', binary]
        if self.isolation:
            # The host keeps its thread files in the data directory; each `claude` turn runs as the worker user.
            args += ['--worker-prefix', json.dumps(self.isolation.prefix()), '--worker-tag', self.worker_tag]
            if self.isolation.socket_client:
                args += ['--worker-own-login']
        return args + ['--native'] if self.native else args

    async def read_account(self):
        try:
            return await super().read_account()
        except CodexError as error:
            if str(error).startswith('Claude login status could not be checked.'):
                self.unavailable(str(error))
            raise

    async def check_worker_login(self, tag):
        """Check Claude's real worker login without staging or copying credentials."""
        args = ['auth', 'status', '--json']
        if self.isolation:
            command = self.isolation.wrap('claude', args, tag)
            identity = f'isolated worker user {self.isolation.user}'
        else:
            command = [self.local_binary(), *args]
            identity = 'instance service user in worker mode'
        try:
            result = await asyncio.to_thread(subprocess.run, command, env=self.environment(),
                                             stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            raise ValueError(f'Cannot run Claude auth status as the {identity}. Check its CLI and dependencies.') from None
        try:
            logged_in = json.loads(result.stdout)['loggedIn']
        except (ValueError, TypeError, KeyError):
            if b'operation or provider invocation is not allowed' in result.stderr or (
                    self.isolation and self.isolation.socket_client and b'worker socket rejected' in result.stderr):
                raise ValueError('The worker socket rejected Claude auth status. Check that the installed worker '
                                 'socket supports the provider readiness probe.') from None
            raise ValueError(f'Cannot check Claude login as the {identity}. Verify the worker launcher and its '
                             'configured Claude executable.') from None
        if logged_in is False:
            raise ValueError(f'A Claude login is required. Run claude auth login as the {identity}.')
        if logged_in is not True or result.returncode:
            raise ValueError(f'Claude auth status failed as the {identity}. Check the CLI and its login.')


class ProviderServer:
    def __init__(self, settings, native=False, active=lambda: 'codex', backends=None):
        self.settings = settings
        self.backends = backends or {'codex': AppServer(settings, native), 'claude': ClaudeServer(settings, native)}
        self.active = active
        self.queues, self.question_handlers, self.tool_handlers = {}, {}, {}
        for backend in self.backends.values():
            backend.queues, backend.question_handlers = self.queues, self.question_handlers
            backend.tool_handlers = self.tool_handlers
        for key, backend in self.backends.items():
            backend.owns_thread = lambda thread_id, key=key: self.thread_provider(thread_id) == key
        self.threads = {}
        self.current = None
        self.isolation = None
        self.inactive_retry = {}  # provider -> monotonic time before which an unused, failing one is not restarted

    def isolate(self, isolation, tag):
        self.isolation = isolation
        for backend in self.backends.values():
            if hasattr(backend, 'isolate'):
                backend.isolate(isolation, tag)

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name in ('usage_listener', 'usage_invalidate'):
            # Account usage follows whichever provider is active.
            for key, backend in self.backends.items():
                setattr(backend, name, (lambda *a, key=key, f=value: f(*a) if self.active() == key else None))

    def backend(self, name=None):
        return self.backends[name or self.active()]

    def thread_provider(self, thread_id):
        if thread_id in self.threads:
            return self.threads[thread_id]
        return 'claude' if (self.settings.data_dir / 'claude-threads' / f'{thread_id}.json').is_file() else 'codex'

    @property
    def catalog(self):
        return [m for backend in self.backends.values() for m in backend.catalog]

    @property
    def account_type(self):
        return self.backend().account_type

    @property
    def catalog_at(self):
        return self.backend().catalog_at

    @property
    def catalog_error(self):
        return self.backend().catalog_error

    @property
    def rate_limits(self):
        return self.backend().rate_limits

    @property
    def process(self):
        return self.backend(self.current).process

    def owns_pid(self, pid):
        return any(b.process and b.process.pid == pid for b in self.backends.values())

    async def start(self, *, allow_partial=False):
        failures, now = {}, time.monotonic()
        retry = self.inactive_retry
        for name, backend in self.backends.items():
            if not allow_partial and name != self.active() and retry.get(name, 0) > now:
                continue  # A failing unused provider is retried at most once a minute, not on every tool call.
            try:
                await backend.start()
                retry.pop(name, None)
            except Exception as error:
                failures[name] = error  # An unused provider must not block the active one.
                retry[name] = now + INACTIVE_RETRY_SECONDS
        if self.active() in failures and (not allow_partial or len(failures) == len(self.backends)):
            raise failures[self.active()]

    async def refresh_for_settings(self):
        async def refresh(backend):
            try:
                await asyncio.wait_for(backend.start(), timeout=6)
            except Exception:
                if isinstance(backend, AppServer) and not backend.catalog_error and not backend.catalog:
                    backend.unavailable(f'{backend.provider.title()} did not respond. Check the CLI as the '
                                        'service user, then reopen Settings.')

        await asyncio.gather(*(refresh(backend) for backend in self.backends.values()))

    def route(self, model=None, effort=None):
        self.current = provider_of(model) if model else self.active()
        return self.backend(self.current).route(model, effort)

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        name = provider_of(model) if model else self.active()
        if thread_id and self.thread_provider(thread_id) != name:
            thread_id = None  # Another provider's history cannot be resumed here.
        thread_id = await self.backend(name).thread(cwd, instructions, thread_id, model, dynamic_tools)
        self.threads[thread_id], self.current = name, name
        return thread_id

    async def request(self, method, params, timeout=30):
        thread_id = (params or {}).get('threadId')
        name = self.thread_provider(thread_id) if thread_id else None
        return await self.backend(name).request(method, params, timeout=timeout)

    async def interrupt(self, thread_id, turn_id):
        return await self.backend(self.thread_provider(thread_id)).interrupt(thread_id, turn_id)

    def terminate(self):
        for backend in self.backends.values():
            backend.terminate()

    async def close(self):
        for backend in self.backends.values():
            await backend.close()


def owns_pid(server, pid):
    if hasattr(server, 'owns_pid'):
        return server.owns_pid(pid)
    return bool(server.process and server.process.pid == pid)


def thread_process(server, thread_id):
    if isinstance(server, ProviderServer):
        return server.backend(server.thread_provider(thread_id)).process
    return server.process
