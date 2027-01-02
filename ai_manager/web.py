import asyncio
import fcntl
import hashlib
import hmac
import json
import logging
import os
import shutil
import time
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import access
from .account_usage import AccountUsage
from .attachments import Attachments
from . import pwa, share_inbox
from .audio import Audio
from .auth import Auth
from . import task_board, usage_cli, usage_cost, usage_peer, usage_sync
from .auto_mode import AutoMode
from .autonomy import Autonomy
from . import autopilot
from . import chat_memory, memory_page, provider_settings, writing
from . import harness as harnesses
from .chat import Chat
from .chat_memory import NOTICE as COMPACTION_NOTICE
from .codex import CodexError
from .compress import Compress
from .config import CODE_ROOT, Settings
from .core import Core, Tasks
from .db import Database
from .execution_ui import event_page, execution_page
from .humanize_files import HumanizedFiles
from .github_projects import GitHubError, GitHubProjects
from .pc_join import in_tailnet
from .onboarding import NeedsAuthKey, Onboarding, Unknown
from .orchestration import Scheduler
from .pipeline import RESTRICTED, Pipeline
from .pipeline import read as read_receipt
from .repair_agent import agent_status
from .repair_progress import host_requests
from .project_delete import ProjectDeletion
from .project_ideas import ProjectIdeas
from .provision import DEVICE_RE, ProvisionError
from .project_memory import MemoryReviews, ProjectMemory
from .proxy import client_allowed, client_ip, report_address, is_https, parse_clients, parse_trusted
from .registry import Registry, release_head
from . import deploy_health, deploy_install, fence, real_capture, self_update, project_messaging
from . import machine_projects, project_rename
from . import machines as machine_list
from .machine_discovery import Discovery
from .self_update import SelfUpdate
from . import admin_api, browser_agent, browser_driver, cloud_access, confirm, fast_lane, flaky, host_helper, host_incidents
from .wiki import INDEX_CHANGES, PREFIX as WIKI_PREFIX, Wiki
from .usage_price_reader import PriceReader
from .wiki_update import WikiUpdates
from .todos import Todos


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class SetupBody(LoginBody):
    token: str = Field(min_length=20, max_length=100)


class PasswordBody(BaseModel):
    password: str  # the length rule is auth.valid_password


class CloudSwitch(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = Field(strict=True)


class ProjectBody(BaseModel):
    path: str = Field(max_length=4096)
    name: str | None = Field(default=None, max_length=200)


class GitHubToken(BaseModel):
    token: str = Field(max_length=300, repr=False)


class GitHubCreate(BaseModel):
    name: str = Field(max_length=200)
    tier: str = 'personal'
    public_confirmed: bool = Field(default=False, strict=True)


class GitHubImport(BaseModel):
    url: str = Field(max_length=400)


class GitHubOrganization(BaseModel):
    company_org: str = Field(max_length=200)


class OfflineCreate(BaseModel):
    name: str = Field(max_length=200)


class GitHubRename(BaseModel):
    name: str = Field(max_length=200)


class ProjectDelete(BaseModel):
    model_config = {"extra": "forbid"}
    path: str = Field(max_length=4096)  # the folder the dialog showed
    inside: list[str] = Field(max_length=10000)  # ids of the projects inside it that the dialog named


class ProjectVisibility(BaseModel):
    visible: bool = Field(strict=True)


class ProjectUpdate(BaseModel):
    revision: int
    display_name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=5000)
    objective: str | None = Field(default=None, max_length=5000)
    success_criteria: str | None = Field(default=None, max_length=5000)
    instructions: str | None = Field(default=None, max_length=10000)
    priority: int | None = Field(default=None, ge=0, le=100)
    status: str | None = None


class OnboardingBody(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(max_length=40)
    email: str = Field(max_length=200)
    windows_folder: str = Field(max_length=300)
    domain: str = Field(default="", max_length=200)
    memory_max: str = Field(default="", max_length=10)
    device_id: str = Field(default="", max_length=80)
    auto_apply: bool = Field(default=False, strict=True)


class OnboardingUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str | None = Field(default=None, max_length=80)
    auto_apply: bool | None = Field(default=None, strict=True)


class JoinBody(BaseModel):
    model_config = {"extra": "forbid"}
    auth_key: str | None = Field(default=None, max_length=300, repr=False)


class JoinReport(BaseModel):
    """The only thing the joined PC may send; nothing else is read."""
    model_config = {"extra": "forbid"}
    token: str = Field(min_length=20, max_length=100, pattern=r"^[A-Za-z0-9_-]+$", repr=False)
    hostname: str = Field(min_length=1, max_length=63, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")
    tailscale_ip: str = Field(min_length=7, max_length=15)
    device_id: str = Field(pattern=DEVICE_RE.pattern)


class MessageBody(BaseModel):
    request_id: str | None = Field(default=None, min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    project_id: str | None = None
    content: str = Field(default='', max_length=64000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=4)
    todos: list[str] = Field(default_factory=list, max_length=200)
    conversation_id: str | None = None
    fast: bool = False  # fast lane (Main only): the words become a task directly, without a manager turn (fast_lane.py)
    parallel: bool = False  # parallel send (Main only): the delegated task may run beside the project's running one
    opus: bool = False  # the O button (office mode only): this message and its tasks run on Opus at low effort
    composed: bool = Field(default=False, strict=True)


class ChatResetBody(BaseModel):
    project_id: str | None = None
    conversation_id: str = Field(min_length=1, max_length=100)
    last_message_id: str = Field(min_length=1, max_length=100)
    confirmed: bool = False
    title: str = Field(default="", max_length=120)


class ChatArchiveBody(ChatResetBody):
    keep_last: int = Field(default=0, strict=True, ge=0, le=20)


class ChatKeepTick(BaseModel):
    action: Literal["archive", "compact"]
    keep: Literal[10, 20]
    enabled: bool = Field(strict=True)


class ChatContextChoice(BaseModel):
    project_id: str | None = None
    conversation_id: str = Field(min_length=1, max_length=100)
    choice: Literal["full", 10, 20, 30]


class ChatMessageDeleteBody(BaseModel):
    project_id: str | None = None
    conversation_id: str = Field(min_length=1, max_length=100)
    message_id: str = Field(min_length=1, max_length=100)
    confirmed: bool = Field(default=False, strict=True)


class ChatTrashBody(BaseModel):
    project_id: str | None = None
    conversation_id: str = Field(min_length=1, max_length=100)
    last_message_id: str | None = Field(default=None, max_length=100)
    trash_id: str = Field(min_length=1, max_length=100)
    confirmed: bool = False


class InstructionsBody(BaseModel):
    content: str = Field(max_length=10000)


class WritingSamples(BaseModel):
    en: str | None = Field(default=None, max_length=writing.SAMPLE_LIMIT)
    ka: str | None = Field(default=None, max_length=writing.SAMPLE_LIMIT)


class WritingBody(BaseModel):
    samples: WritingSamples | None = None
    typo_rate: float | None = None
    punct_rate: float | None = None


class ProjectIdeaBody(BaseModel):
    model_config = {"extra": "forbid"}
    title: str = Field(default="", max_length=200)
    details: str = Field(min_length=1, max_length=24000)


class TodoBody(BaseModel):
    project_id: str
    title: str = Field(min_length=1, max_length=200)
    details: str = Field(default="", max_length=24000)
    kind: Literal["idea", "ready"] | None = None


class TodoArchive(BaseModel):
    project_id: str | None = None
    selected: list[str] = Field(min_length=1, max_length=200)


class ChatCompactStart(BaseModel):
    project_id: str | None = None
    conversation_id: str | None = None


class CompactWikiTick(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = Field(strict=True)


class ChatMemorySettingsBody(BaseModel):
    revision: int
    model: str | None = Field(default=None, max_length=200)
    effort: str | None = Field(default=None, max_length=40)
    threshold_tokens: int
    leave_messages: int | None = None
    leave_min_messages: int | None = None
    leave_minutes: int | None = None


class OfficeChatChange(BaseModel):
    model_config = {"extra": "forbid"}
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None


class MemoryApply(BaseModel):
    review: str
    revision: int
    resolutions: list[dict] = Field(default_factory=list)


class MemoryRollback(BaseModel):
    version: str
    revision: int


class MemoryItemBody(BaseModel):
    text: str = Field(max_length=2000)


class MemoryCancel(BaseModel):
    review: str


class TaskControl(BaseModel):
    revision: int
    action: Literal["hold", "release", "continue", "cancel", "schedule", "start_now"]
    start_at: float | None = None  # with "schedule": epoch seconds, not before this time


class StopBody(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Literal["task", "host", "deploy"]
    id: str = Field(min_length=1, max_length=80)
    anyway: bool = Field(default=False, strict=True)  # only where the job's entry offers it


class TodoStart(BaseModel):
    model_config = {"extra": "forbid"}
    start_at: float | None = None  # epoch seconds; none starts it as soon as the queue allows


class AnswerBody(BaseModel):
    answers: dict


class GoalBody(BaseModel):
    model_config = {"extra": "forbid"}
    project_id: str = Field(min_length=1, max_length=100)
    title: str = Field(max_length=200)
    description: str = Field(default="", max_length=8000)
    done_when: list[str] = Field(min_length=1, max_length=30)
    daily_budget: int | None = Field(default=None, strict=True)
    deadline: str | None = Field(default=None, max_length=10)


class AutopilotSwitch(BaseModel):
    model_config = {"extra": "forbid"}  # the soft on/off switch only: no field can set a lock or a limit
    on: bool = Field(strict=True)


def create_app(settings: Settings | None = None, server=None, worker_factory=None, github_fetch=None):
    settings = settings or Settings()
    settings.prepare()
    db = Database(settings.db_path)
    restricted = settings.restricted
    if ignored := admin_api.hold_credentials():
        logging.getLogger(__name__).warning("admin.ignored_env %s: no longer used, remove them from the env file (the root cloud "
                                            "approver holds these keys)", ", ".join(ignored))
    confirm.start(db)
    registry = Registry(db, settings.project_roots, settings.fixed_project)
    tasks, auth = Tasks(db), Auth(db, settings)
    from .model_settings import active
    from .providers import ProviderServer

    def provider_factory(settings, native=False):
        return ProviderServer(settings, native, active=lambda: active(db))

    worker_factory = worker_factory or provider_factory
    chat = Chat(db, registry, server or provider_factory(settings))
    wiki = Wiki(db, chat, settings)
    chat.wiki = wiki
    wiki_updates = chat.wiki_updates = WikiUpdates(chat, wiki)
    # Send the exclusion through the existing protocol, including to an older installed Browser driver.
    chat.browser.excluded_hosts = tuple(host.lower().rstrip(".") for host in settings.allowed_hosts)
    usage_backends = getattr(chat.server, 'backends', {'codex': chat.server})
    account_usage = {name: AccountUsage(backend, provider=name, path=settings.data_dir / f'usage-last-{name}.json')
                     for name, backend in usage_backends.items()}

    def invalidate_usage():
        for reader in account_usage.values():
            reader.invalidate()
    audio = Audio(settings)
    attachments = Attachments(db, settings)
    chat.attachments = attachments
    inbox = chat.share_inbox = share_inbox.Inbox(db)
    pipeline = Pipeline(db, registry, restricted)
    pipeline.sync.interval = max(10, settings.github_sync_seconds)
    core = Core(db, registry, settings, pipeline, worker_factory)
    scheduler = Scheduler(db, registry, settings, core, chat, pipeline)
    chat.action_handler = scheduler.manager_action
    chat.restricted = restricted
    # Autopilot (autopilot.py): both locks live outside the app (env line, owner-installed sudoers); off by default.
    autopilot_locks = autopilot.Locks(settings)
    chat.autopilot = autopilot_locks
    # Autonomy (autonomy.py): the machine's grant is fixed here at startup from env and host; the switch is local.
    autonomy_switch = Autonomy.for_machine(db, settings, autopilot_locks)
    chat.autonomy = core.autonomy = autonomy_switch
    scheduler.autopilot = autopilot.Engine(db, registry, settings, chat.server, pipeline, core, autopilot_locks,
                                           workspace=chat.compactor.workspace)
    # The one Autonomy select (autonomy_level.py): Full (VM only) and the per-machine job/token limits.
    from .autonomy_level import Level
    autonomy_level = Level(db, settings, autopilot_locks, autonomy_switch)
    autonomy_switch.level = scheduler.autopilot.level = scheduler.level = chat.autonomy_level = autonomy_level
    scheduler.followups.auto.level = core.resume.level = autonomy_level
    github = GitHubProjects(db, registry, settings, pipeline, fetch=github_fetch)
    onboarding = Onboarding(db, settings, settings.onboarding_config)
    pipeline.backups.credentials = github.push_credentials
    deletion = ProjectDeletion(db, registry, settings, pipeline, core, chat)
    memory = ProjectMemory(db, registry)
    reviews = MemoryReviews(memory, settings)
    release_commit = release_head(Path(__file__).resolve().parents[1])
    health_secret = deploy_health.issue(db)  # the deploy's health session is created by this app (deploy_health.py)
    # Bot Boss's own version (self_update.py): derived from git once at startup, like release_commit.
    updater = SelfUpdate(db, registry, pipeline, restricted)
    pipeline.self_update = updater
    incidents = None if restricted else host_incidents.HostIncidents(chat, updater.main)
    chat.host_incidents = incidents

    @contextmanager
    def machine_list_write(identity, wait=5):
        # The queue takes the fence for a moment every second; only a deploy or merge holds it longer than the wait.
        with fence.hold(settings.data_dir, wait=wait):
            if pipeline.pending():
                raise fence.Busy('A deploy is pending. Try again after it finishes.')
            if not machine_list.is_shared_writer(identity, settings.port):
                raise machine_list.ReadOnly('The shared machine list is managed by its marked Main.')
            yield

    def update_machine_list(identity, change, *args, wait=5):
        with machine_list_write(identity, wait):
            return change(*args)

    discovery = Discovery(updater.main, settings.port, write_guard=machine_list_write)
    pipeline.discovery = discovery

    def listed_machines():
        return machine_list.read(db, main=updater.main())

    machine_access = machine_projects.Access(discovery, listed_machines, settings.port)

    def directory_machines():
        return machine_list.mark_self(listed_machines(), discovery.identity(), "", settings.port)

    directory = machine_projects.Directory(db, directory_machines)
    rename_host = project_rename.Host(github)
    rename_main = project_rename.Main(github, rename_host, directory)
    messaging = None if restricted else project_messaging.Messaging(db, chat, core.tasks, updater.main, updater.root)
    if messaging:
        def other_machines(identity):
            return [dict(row, id=machine_list.shared_id(row["url"])) for row in
                    machine_list.mark_self(listed_machines(), identity, "", settings.port)
                    if not row.get("self") and not row.get("main")
                    and machine_list.tailnet_host(machine_list.host_of(row["url"]))]

        def outbound_peers():
            identity = discovery.identity()
            return other_machines(identity) if identity else []

        messaging.listed = lambda: [{"id": row["id"], "name": machine_projects.clean_name(row["name"]) or "Machine"}
                                    for row in other_machines(discovery.identity())]
        def exchange_with_peer(url, packet):
            return machine_projects.exchange(url, packet, directory=directory)

        messaging.bridge = project_messaging.Bridge(messaging, outbound_peers, exchange_with_peer)
        messaging.reads.private = tuple(path for path in (
            settings.data_dir, settings.env_file, settings.onboarding_config, settings.github_token_file,
            settings.github_company_token_file) if path)
        core.messaging = chat.messaging = messaging
    if not restricted:
        from . import remote as remote_access
        chat.remote_note = lambda: remote_access.manager_note(settings.data_dir) if updater.main() else {}
    # The access switch (access.py) applies to instances only; Main ignores the flag.
    gate = access.Gate(db, access.TTL) if restricted else None
    stopped = set()

    async def lock_out():
        """While disabled: no session survives and every running chat reply is stopped (chats themselves stay)."""
        if await asyncio.to_thread(db.one, "SELECT 1 FROM sessions LIMIT 1"):
            await asyncio.to_thread(db.run, "DELETE FROM sessions")
        rows = await asyncio.to_thread(
            db.all, "SELECT id FROM executions WHERE agent_id='manager' AND finished_at IS NULL")
        for row in rows:
            if row["id"] in stopped:
                continue
            stopped.add(row["id"])
            try:
                await chat.interrupt(row["id"])
            except Exception as error:  # already finished or its backend is gone; the stop request stays durable
                logging.getLogger(__name__).info("access.stop_failed execution=%s reason=%s", row["id"], error)

    async def watch_access():
        while True:
            try:
                if await asyncio.to_thread(gate.disabled):
                    await lock_out()
                else:
                    stopped.clear()
            except Exception as error:
                logging.getLogger(__name__).warning("access.watch_failed reason=%s", error)
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app):
        lock_file, watcher = (settings.data_dir / "manager.lock").open("a"), None
        incident_watcher = usage_watcher = price_watcher = inbox_watcher = None
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            auth.bootstrap()
            await asyncio.to_thread(inbox.clean)
            inbox_watcher = asyncio.create_task(inbox.maintain())
            deletion.recover()
            if not restricted:
                await asyncio.to_thread(rename_host.recover)
            registry.discover()
            reviews.recover()
            wiki_updates.recover()
            if messaging:
                await asyncio.to_thread(messaging.maintain)
            scheduler.start()
            if not restricted:
                from .model_settings import save_worker_provider
                try:
                    await asyncio.to_thread(save_worker_provider, db)
                except OSError as error:
                    logging.getLogger(__name__).error("repair.worker_provider_not_saved reason=%s", error)
            await asyncio.to_thread(deploy_install.self_heal, settings.data_dir, Path(__file__).resolve().parents[1],
                                    restricted)
            await asyncio.to_thread(publish)
            watcher = asyncio.create_task(watch_access()) if gate else None
            if incidents:
                incident_watcher = asyncio.create_task(incidents.run())
            if not restricted and admin_api.on_main():
                usage_watcher = asyncio.create_task(usage_cli.schedule(settings.data_dir, os.getenv(usage_sync.CONFIG_ENV)))
            else:
                usage_watcher = asyncio.create_task(usage_cli.schedule(settings.data_dir, None, mode="refresh",
                                                                       delay=usage_cli.REFRESH_DELAY))
            price_watcher = asyncio.create_task(PriceReader(db, chat.server, settings.data_dir, chat.compactor.workspace).run())
            yield
        finally:
            if inbox_watcher:
                inbox_watcher.cancel()
                await asyncio.gather(inbox_watcher, return_exceptions=True)
            if price_watcher:
                price_watcher.cancel()
                await asyncio.gather(price_watcher, return_exceptions=True)
            if usage_watcher:
                usage_watcher.cancel()
                await asyncio.gather(usage_watcher, return_exceptions=True)
            if watcher:
                watcher.cancel()
            if incident_watcher:
                incident_watcher.cancel()
                await asyncio.gather(incident_watcher, return_exceptions=True)
            await reviews.close()
            await scheduler.close()
            if messaging:
                await messaging.bridge.close()
            await core.close()
            await chat.close()
            lock_file.close()
            db.close()  # last: what stops above still reads

    app = FastAPI(title="Linko Bot Boss", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.machine_discovery, app.state.machine_directory = discovery, directory
    app.state.db, app.state.registry, app.state.chat, app.state.auth = db, registry, chat, auth
    app.state.core, app.state.scheduler = core, scheduler
    app.state.github_projects = github
    app.state.project_deletion = deletion
    app.state.onboarding = onboarding
    app.state.audio = audio
    app.state.attachments = attachments
    app.state.share_inbox = inbox
    app.state.memory, app.state.memory_reviews = memory, reviews
    app.add_middleware(Compress)  # innermost: security headers and cookies are added to its answer
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    trusted_proxies = parse_trusted(settings.trusted_proxies)
    allowed_clients = parse_clients(settings.allowed_clients)  # empty = no client restriction (the main instance)

    def set_session_cookie(response, token, request):
        response.set_cookie(
            "ai_manager_session",
            token,
            httponly=True,
            secure=settings.secure_cookie or is_https(request, trusted_proxies),
            samesite="strict",
            max_age=settings.session_seconds,
            path="/",
        )

    @app.middleware("http")
    async def browser_security(request: Request, call_next):
        # A disabled instance answers every request, the login page and static files included, with only "Error 69".
        if gate and await asyncio.to_thread(gate.disabled):
            return access.blocked()
        # Outermost check, before the host check, the session and every route: only the joined PC (and local health checks).
        if allowed_clients and not client_allowed(request, trusted_proxies, allowed_clients):
            return JSONResponse({"detail": "Forbidden"}, status_code=403, headers={"Cache-Control": "no-store"})
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "Origin rejected"}, status_code=403)
            # /api/join/report authenticates with its own single-use token (see join_report) instead of a session.
            # The deploy health routes authenticate with their own secret and loopback-only rule (deploy_health.py).
            # The share-target fallback only redirects. The worker stages files locally, and the inbox API checks CSRF.
            # An authenticated Main poll can exchange messages without an owner session.
            main_exchange = bool(messaging and request.method == "POST" and request.url.path == machine_projects.PATH
                                 and not origin and not updater.main() and await asyncio.to_thread(
                                     machine_access.allowed, request, trusted_proxies, main_only=True))
            if main_exchange:
                request.state.main_project_exchange = True
            elif request.url.path not in {"/api/login", "/api/setup", "/api/join/report", pwa.SHARE_TARGET,
                                          deploy_health.PATH, deploy_health.PATH + "/close", real_capture.PATH}:
                session = auth.session(request.cookies.get("ai_manager_session"))
                if not session:
                    return JSONResponse({"detail": "Login required"}, status_code=401)
                if not hmac.compare_digest(session["csrf"], request.headers.get("x-csrf-token", "")):
                    return JSONResponse({"detail": "CSRF token required"}, status_code=403)
        response = await call_next(request)
        # Login/logout already issue their own cookie. Session checks (including
        # inside event streams) stay read-only: DB and browser renew together here.
        if request.url.path not in {"/api/login", "/api/logout"} and response.status_code < 400:
            token = request.cookies.get("ai_manager_session")
            if auth.renew_session(token):
                set_session_cookie(response, token, request)
        # Only the usage dashboard may be framed, and only by this app, which shows it over the open chat.
        ancestors, frame_options = ("'self'", "SAMEORIGIN") if request.url.path == "/usage" else ("'none'", "DENY")
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; media-src 'self' blob:; base-uri 'none'; form-action 'self'; "
            f"frame-ancestors {ancestors}"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = frame_options
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=(), payment=(), usb=()"
        if is_https(request, trusted_proxies):
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("Cache-Control", "no-store")
        # A page loaded before a deploy keeps its old scripts; this lets it notice newer payload shapes and reload.
        response.headers["X-Asset-Build"] = asset_build
        return response

    def unrestricted():
        if restricted:
            raise HTTPException(403, RESTRICTED)

    def owner_wiki_request(request: Request):
        if browser_driver.BROWSER_ORIGIN_HEADER in request.headers:
            raise HTTPException(403, "Wiki commands require the owner's own chat")

    def owner_stop(request: Request):
        """Only the owner's own page stops a job; a page the Browser harness opened is not the owner."""
        if browser_driver.BROWSER_ORIGIN_HEADER in request.headers:
            raise HTTPException(403, "Only the owner can stop a job")

    def owner_schedule(request):
        if browser_driver.BROWSER_ORIGIN_HEADER in request.headers:
            raise HTTPException(403, "Only the owner can schedule work")

    def publish():
        """Publish Main's shared picker preferences and legacy settings."""
        if not restricted:
            from .instance_sync import push
            push(db, settings.data_dir)

    def scope(project_id):
        """Restricted instance: every project-scoped request is the one fixed project (no All Projects, no other id)."""
        if not restricted:
            return project_id
        fixed_id = registry.add(settings.project_path)["id"]
        if project_id not in (None, "", fixed_id):
            raise HTTPException(403, RESTRICTED)
        return fixed_id

    def require_owner(request: Request):
        session = auth.session(request.cookies.get("ai_manager_session"))
        if not session:
            raise HTTPException(401, "Login required")
        return session

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        logging.getLogger(__name__).warning("action.rejected path=%s reason=%s", request.url.path, str(error))
        return JSONResponse({"result": "rejected", "detail": str(error), "message": str(error)}, status_code=409)

    @app.exception_handler(GitHubError)
    async def github_failed(request, error):
        logging.getLogger(__name__).warning("action.rejected path=%s reason=%s", request.url.path, str(error))
        return JSONResponse({"result": "rejected", "detail": str(error), "message": str(error), "steps": error.steps},
                            status_code=409)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request, error):
        if request.url.path == '/api/github/rename':
            return JSONResponse({'detail': 'Invalid project rename request'}, status_code=422)
        if request.url.path == '/api/github/token' or request.url.path.startswith('/api/github/tokens/'):
            # FastAPI's default 422 response includes the submitted input, including credentials.
            return JSONResponse({'detail': 'Invalid GitHub token request'}, status_code=422)
        if request.url.path == '/api/password':
            return JSONResponse({'detail': 'Invalid password request'}, status_code=422)
        if request.url.path == '/api/join/report' or request.url.path.endswith('/join'):
            return JSONResponse({'detail': 'Invalid join request'}, status_code=422)
        from fastapi.exception_handlers import request_validation_exception_handler
        return await request_validation_exception_handler(request, error)

    @app.exception_handler(ProvisionError)
    async def provision_failed(request, error):
        logging.getLogger(__name__).warning("action.rejected path=%s reason=%s", request.url.path, str(error))
        return JSONResponse({"result": "rejected", "detail": str(error), "message": str(error)}, status_code=409)

    @app.exception_handler(Unknown)
    async def unknown_record(request, error):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(CodexError)
    async def unavailable(request, error):
        logging.getLogger(__name__).error("action.failed path=%s reason=%s", request.url.path, str(error))
        return JSONResponse({"result": "failed", "detail": str(error), "message": str(error)}, status_code=503)

    @app.get("/api/auth-status")
    def auth_status(request: Request):
        session = auth.session(request.cookies.get("ai_manager_session"))
        return {
            "setup_required": not bool(db.one("SELECT id FROM owner")),
            "authenticated": bool(session),
            "csrf": session["csrf"] if session else None,
            "release_commit": release_commit,
            "version": self_update.label(updater.version),
            "restricted": restricted,
            "show_ai_messages": db.setting(project_messaging.SHOW_IN_CHAT, True) if session and messaging else None,
            "office": restricted,  # every instance but Main is restricted: office mode shows only the chat
            "scheduler_running": bool(scheduler.job and not scheduler.job.done()),
            # The harness menu's Autopilot switch; only for the signed-in owner. A restricted instance is always off
            # (no sudo probe). autopilot_on is the local soft switch, meaningful only on full.
            "autopilot": (autopilot_locks.level() if session else None),
            "autopilot_on": (autopilot.on(db) if session and not restricted else None),
            "autonomy": (autonomy_switch.state() if session and not restricted else None),
            "autonomy_full": (autonomy_level.full() if session and not restricted else None),
        }

    @app.post(deploy_health.PATH)
    async def deploy_health_session(request: Request):
        """scripts/deploy.py's logged-in check: a 60-second session made here, so the deploy never writes to the database."""
        if not deploy_health.allowed(request, health_secret):
            raise HTTPException(404, "Not found")
        return {"token": await asyncio.to_thread(deploy_health.open_session, db)}

    @app.post(real_capture.PATH)
    async def real_capture_request(request: Request):
        """A running worker's real-screen shot, taken by the app (ai_manager/real_capture.py). Loopback only; the bearer
        token is that execution's own credential; refused on Main and on restricted instances."""
        if not deploy_health.is_local(request):
            raise HTTPException(404, "Not found")
        try:
            body = await request.json()
        except ValueError:
            body = None
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        status, result = await core.captures.handle(token, body if body is not None else {})
        if isinstance(result, bytes):
            return Response(result, media_type="image/png")
        return JSONResponse({"detail": result}, status_code=status)

    @app.post(deploy_health.PATH + "/close")
    async def deploy_health_close(request: Request):
        if not deploy_health.allowed(request, health_secret):
            raise HTTPException(404, "Not found")
        await asyncio.to_thread(deploy_health.close_session, db, request.headers.get(deploy_health.TOKEN_HEADER, ""))
        return {"closed": True}

    local_usage_lock = asyncio.Lock()

    async def usage_report(reader, start, end, begin, stop, bucket):
        """Run one bounded usage reading. `chosen` ranges are checked first, so their mistakes are explained."""
        chosen = {"begin": begin, "stop": stop, "bucket": bucket}
        try:
            usage_sync.Range(start, end, **chosen, now=time.time())
        except usage_sync.RangeError as error:
            raise HTTPException(422, str(error)) from None
        try:
            config = usage_sync.read_config(os.getenv(usage_sync.CONFIG_ENV))
            return await asyncio.to_thread(reader, settings.data_dir, config, start, end, **chosen)
        except usage_sync.ERRORS:
            raise HTTPException(503, "Usage is unavailable") from None

    @app.get("/api/usage/local", dependencies=[Depends(require_owner)])
    async def local_usage(start: str | None = None, end: str | None = None, begin: str | None = Query(None, alias="from"),
                          to: str | None = None, bucket: int | None = None):
        async with local_usage_lock:
            return await usage_report(usage_sync.local_view, start, end, begin, to, bucket)

    @app.get("/api/usage/combined", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def combined_usage(start: str | None = None, end: str | None = None,
                             begin: str | None = Query(None, alias="from"), to: str | None = None,
                             bucket: int | None = None):
        if not admin_api.on_main():
            raise HTTPException(403, "Combined usage is available on Main")
        names = await asyncio.to_thread(usage_sync.read_names, os.getenv(usage_sync.CONFIG_ENV))
        return await usage_report(partial(usage_sync.combined_view, names=names), start, end, begin, to, bucket)

    peer_usage_limit = asyncio.Semaphore(4)

    @app.get(usage_peer.PATH)
    async def usage_for_main(request: Request, instance: str = "", checkpoint: int | None = None, days: str = ""):
        """No session: only for Main, by its real Tailscale address and its mark in the shared machine list."""
        if updater.main() or not await asyncio.to_thread(machine_access.allowed, request, trusted_proxies, main_only=True):
            raise HTTPException(403, "Only for this list's Main")
        async with peer_usage_limit:
            try:
                raw = await asyncio.to_thread(usage_peer.reply, settings.data_dir, instance, checkpoint, days)
            except ValueError:
                raise HTTPException(400, "Unknown usage request") from None
            except usage_sync.ERRORS:
                raise HTTPException(503, "Usage is unavailable") from None
        return Response(raw, media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.get("/api/usage/weekly", dependencies=[Depends(require_owner)])
    async def weekly_usage():
        """Both providers' weekly allowance beside the usage recorded in it. Reads account metadata only."""
        names = [name for name in ("codex", "claude") if name in account_usage]
        views = dict(zip(names, await asyncio.gather(*(account_usage[name].read() for name in names))))
        combined = not restricted and admin_api.on_main()
        try:
            config = usage_sync.read_config(os.getenv(usage_sync.CONFIG_ENV))
            async with local_usage_lock:
                return await asyncio.to_thread(usage_sync.weekly, settings.data_dir, config, views, combined=combined)
        except usage_sync.ERRORS:
            raise HTTPException(503, "Usage is unavailable") from None

    @app.get("/api/flaky", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def flaky_tests():
        """Main's Settings > Flaky tests panel: the five most often flaky deploy-suite tests (journal in the data directory)."""
        return {"top": flaky.top(flaky.read(settings.data_dir / flaky.JOURNAL_NAME))}

    @app.get("/api/version")
    def version():
        """Unauthenticated and read-only: other machines' Machines lists compare against it. Only these three fields."""
        return {k: updater.version[k] for k in ("version", "commit", "commit_count")}

    @app.get("/api/self-update", dependencies=[Depends(require_owner)])
    def self_update_status():
        return updater.status()

    @app.put("/api/self-update", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_self_update(body: dict):
        return updater.set_enabled(body.get("enabled"))

    @app.post("/api/self-update/install-deploy", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def self_update_install_deploy():
        try:
            return await asyncio.to_thread(updater.install_deploy)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error))

    @app.post("/api/self-update/check", dependencies=[Depends(require_owner)])
    async def self_update_now():
        return await updater.run_now()

    @app.get('/api/machines/versions', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def machine_versions():
        from .machines import read
        return {'version': updater.version, 'machines': await asyncio.to_thread(self_update.peers, updater.version, read(db, main=updater.main()))}

    @app.get(machine_projects.PATH)
    async def projects_for_a_listed_machine(request: Request):
        """No session: only for another Bot Boss machine on this instance's own list, by its real Tailscale address."""
        if not await asyncio.to_thread(machine_access.allowed, request, trusted_proxies):
            raise HTTPException(403, 'Only for the Bot Boss machines on this list')
        projects = await asyncio.to_thread(machine_projects.own_projects, db, settings.fixed_project)
        response = {"projects": projects}
        if request.headers.get("x-linko-project-messaging") == "1":  # 0 tells the caller that it is refused
            response["project_messaging"] = int(bool(messaging) and not updater.main() and await asyncio.to_thread(
                machine_access.allowed, request, trusted_proxies, main_only=True))
            if response["project_messaging"]:
                response[machine_projects.DIRECTORY] = 1
        return response

    @app.post(machine_projects.PATH)
    async def project_message_exchange(request: Request):
        if not getattr(request.state, "main_project_exchange", False):
            raise HTTPException(403, "Project messaging accepts only Main's outbound bridge")
        reading = request.headers.get(machine_projects.READ_HEADER) == "1"
        renaming = machine_projects.RENAME_HEADER in request.headers
        if renaming and (machine_projects.READ_HEADER in request.headers
                         or request.headers.getlist(machine_projects.RENAME_HEADER) != ["1"]):
            raise HTTPException(400, "Invalid rename operation header")
        limit = (machine_projects.RENAME_REQUEST_BYTES if renaming else
                 machine_projects.READ_BYTES if reading else machine_projects.EXCHANGE_BYTES)
        body = bytearray()
        try:
            async with asyncio.timeout(machine_projects.FETCH_SECONDS if renaming else None):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        raise HTTPException(413, "Project exchange is too large")
                    body.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "Project exchange timed out") from None

        def answer():
            if renaming:
                return rename_host.receive(json.loads(body, object_pairs_hook=project_rename.unique_fields))
            packet = json.loads(body)
            if not isinstance(packet, dict):
                raise ValueError
            if reading:
                return messaging.reads.receive(packet)
            rows = None
            message_size = len(body)
            if machine_projects.DIRECTORY in packet:
                rows = machine_projects.validate_directory(packet.pop(machine_projects.DIRECTORY))
                message_size = len(json.dumps(packet, ensure_ascii=False).encode())
            if message_size > machine_projects.MESSAGE_BYTES:
                raise HTTPException(413, "Project messaging batch is too large")
            reply = messaging.exchange(packet)
            if rows is not None:
                directory.receive(rows)
            return reply

        try:
            return await asyncio.to_thread(answer)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise HTTPException(400, "Invalid project rename request" if renaming else "Invalid project messaging batch") from None

    @app.get("/api/connections", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def connections_view(request: Request, project_id: str | None = None):
        owner_cloud(request)
        return await asyncio.to_thread(messaging.view, project_id)

    @app.put("/api/connections", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def connections_set(request: Request, body: dict):
        owner_cloud(request)
        if "projects" in body and body.keys() <= {"projects", "stage"}:
            return await asyncio.to_thread(messaging.connect_all, body["projects"], body.get("stage", project_messaging.CHAT))
        if set(body) == {"left", "right", "stage"}:
            return await asyncio.to_thread(messaging.set_stage, body["left"], body["right"], body["stage"])
        if set(body) != {"left", "right", "connected"} or type(body["connected"]) is not bool:
            raise ValueError("Send the projects to connect, or two project endpoints with a connected flag or a stage")
        return await asyncio.to_thread(messaging.connect, body["left"], body["right"], body["connected"])

    @app.get('/api/machines/projects', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def all_machine_projects(request: Request):
        """Read the local directory without making any requests to peers."""
        def answer():
            listed = machine_list.mark_self(listed_machines(), discovery.identity(), request.headers.get('host', ''), settings.port)
            return {'machines': directory.view(listed, main=updater.main())}
        return await asyncio.to_thread(answer)

    # Root host helper (scripts/host_helper.py): checks and the fixed repairs run at once.
    @app.get('/api/host-helper', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def host_helper_status():
        return host_helper.status()

    @app.post('/api/host-helper/checks/{name}', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def host_helper_check(name: str, body: dict | None = None):
        return await asyncio.to_thread(host_helper.HostHelper(db).check, name, (body or {}).get('args'), 'owner')

    @app.post('/api/host-helper/actions', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def host_helper_repair(request: Request, body: dict):
        owner_cloud(request)
        record = incidents.record_action if incidents and incidents.enabled() else None
        return await asyncio.to_thread(host_helper.HostHelper(db, record_result=record).run, body.get('action', ''), body.get('args'),
                                       body.get('conversation_id'), 'owner')

    # Browser harness (ai_manager/browser_agent.py), Main only: only the owner edits the whitelist and the box folder.
    def require_browser():
        if not admin_api.on_main():
            raise HTTPException(403, 'The Browser harness works only on Main (AI_MANAGER_MACHINE_ROLE=main)')

    @app.get('/api/browser/settings', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def browser_settings():
        require_browser()
        return browser_agent.settings_view(db)

    @app.put('/api/browser/settings', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_browser_settings(body: dict):
        require_browser()
        try:
            return browser_agent.save_settings(db, body)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    # The owner's own sign-in, in a window on the VNC display, and what the harness's profile and display look like.
    async def browser_call(function, *args):
        require_browser()
        try:
            return await function(*args)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    @app.get('/api/browser/status', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def browser_status():
        return await browser_call(chat.browser.status)

    @app.post('/api/browser/signin', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def browser_signin(body: dict):
        url = body.get('url')
        if body.keys() - {'url'} or url is not None and (not isinstance(url, str) or len(url) > 2000):
            raise HTTPException(400, 'Send url (optional) only')
        return await browser_call(chat.browser.signin, url)

    @app.post('/api/browser/signin/done', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def browser_signin_done():
        return await browser_call(chat.browser.signin_done)

    def owners_page(request: Request):
        return not (browser_driver.BROWSER_ORIGIN_HEADER in request.headers or require_owner(request)["csrf"].startswith(deploy_health.CSRF_PREFIX))

    def owner_cloud(request: Request):
        """The owner's own login only: not a page the Browser harness opened, nor the deploy check's short session."""
        if not owners_page(request):
            raise HTTPException(403, 'Only the owner can change this')

    # Admin harness (ai_manager/admin_api.py), Main only. Changes are made in the chat; no route makes one.
    def admin_call(function, *args):
        try:
            return function(*args)
        except admin_api.Refused as error:
            raise HTTPException(403 if str(error) == admin_api.MAIN_ONLY else 400, str(error)) from None
        except admin_api.ApiError as error:
            raise HTTPException(502, str(error)) from None

    @app.get('/api/admin', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def admin_status():
        return admin_api.status(db)

    @app.post('/api/admin/reads/{name}', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def admin_read(name: str, body: dict | None = None):
        return await asyncio.to_thread(admin_call, admin_api.Admin(db).read, name, (body or {}).get('args'), 'owner')

    # The root cloud approver (ai_manager/cloud_access.py), Main only: the owner's switch per project. This
    # route is the only way to it.
    def cloud_harness(project_id):
        from .harness import manager_turn
        try:
            return manager_turn(db, project_id)[0].id
        except ValueError:
            return None

    @app.get('/api/cloud', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def cloud_status(project_id: str | None = None):
        admin_call(admin_api.require_main)
        cloud_access.state(fresh=True)
        return cloud_access.summary(db, project_id, cloud_harness(project_id))

    @app.put('/api/projects/{project_id}/cloud', dependencies=[Depends(require_owner), Depends(unrestricted), Depends(owner_cloud)])
    def cloud_switch(project_id: str, body: CloudSwitch):
        if registry.get(project_id)['status'] == 'removed':
            raise ValueError('This project was removed')
        return {'enabled': admin_call(cloud_access.set_enabled, db, project_id, body.enabled)}

    @app.get('/api/repair', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def repair_status():
        from scripts.emergency_repair import Repair
        return Repair(settings.data_dir).status()

    @app.get('/api/repair/agent', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def repair_agent():
        from .repair_agent import agent_status
        return agent_status(settings.data_dir)

    @app.post('/api/repair', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def request_repair(body: dict):
        from scripts.emergency_repair import Repair

        from .model_settings import submit_repair
        conversation = db.one('SELECT id,project_id FROM conversations WHERE id=?', (body.get('conversation_id'),))
        if not conversation:
            raise HTTPException(400, 'Select an existing originating conversation')
        return await submit_repair(db, chat.server, Repair(settings.data_dir), body.get('request_id'),
                                   body.get('instructions', ''), conversation['id'], body, conversation['project_id'])

    @app.get('/api/deployment', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def deployment_status():
        return scheduler.pipeline.status()

    @app.post('/api/deployment/cancel', dependencies=[Depends(require_owner), Depends(unrestricted), Depends(owner_stop)])
    async def cancel_deployment():
        """The earlier Cancel button: the pending deploy, through the one stop operation."""
        request = read_receipt(scheduler.pipeline.root / 'request.json') or {}
        if not request.get('id'):
            return {'cancelled': False}
        state = (await core.stops.stop('deploy', request['id']))['state']
        if state == 'stopping_after_step':
            raise ValueError('Deploy already started; it finishes or rolls back automatically')
        return {'cancelled': state == 'stopped', 'state': state}

    @app.get('/api/projects/{project_id}/deploy-setup', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def project_deploy_setup(project_id: str):
        return scheduler.pipeline.status(project_id)

    @app.put('/api/projects/{project_id}/deploy-setup', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_project_deploy_setup(project_id: str, body: dict):
        if 'setup' not in body:
            raise ValueError('Provide setup (or null to remove)')
        return scheduler.pipeline.save_setup(project_id, body['setup'])

    @app.post("/api/setup")
    async def setup(body: SetupBody, request: Request):
        # Closed for good once the owner exists: no remote signup, and no throttle slot used. A signed-in
        # device changes the password with /api/password; there is no reset without a session.
        if db.one("SELECT id FROM owner"):
            raise HTTPException(409, "Owner account already exists")
        # Bootstrap token checks are throttled per real client IP.
        try:
            auth.throttle(client_ip(request, trusted_proxies))
        except ValueError as error:
            raise HTTPException(429, "Too many setup attempts") from error
        await asyncio.to_thread(auth.setup, body.username, body.password, body.token)
        return {"created": True}

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request):
        try:
            token, csrf = await asyncio.to_thread(
                auth.login, body.username, body.password, client_ip(request, trusted_proxies), request.url.hostname
            )
        except ValueError as error:
            raise HTTPException(429 if "Too many" in str(error) else 401, str(error)) from error
        response = JSONResponse({"csrf": csrf})
        set_session_cookie(response, token, request)
        return response

    @app.post("/api/logout", dependencies=[Depends(require_owner)])
    def logout(request: Request):
        auth.logout(request.cookies.get("ai_manager_session"))
        response = JSONResponse({"logged_out": True})
        response.delete_cookie(
            "ai_manager_session", path="/", httponly=True, samesite="strict",
            secure=settings.secure_cookie or is_https(request, trusted_proxies),
        )
        return response

    @app.post("/api/sessions/revoke", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def revoke_sessions():
        with db.transaction() as conn:
            conn.execute("DELETE FROM sessions")
            db.event(conn, "owner.sessions_revoked", {})
        return {"revoked": True}

    # owner_cloud: also not a page the Browser harness opened, nor the deploy check's short session.
    @app.post("/api/password", dependencies=[Depends(require_owner), Depends(unrestricted), Depends(owner_cloud)])
    def change_password(body: PasswordBody, request: Request):
        """The new password for the owner's account; this browser stays signed in and every other one is signed out."""
        if not auth.change_password(request.cookies.get("ai_manager_session"), body.password):
            raise HTTPException(401, "Login required")
        return {"changed": True}

    owner_only = [Depends(require_owner), Depends(unrestricted)]

    @app.get("/api/onboarding", dependencies=owner_only)
    def onboarding_list():
        return {"entries": onboarding.list(), "installed": onboarding.installed(),
                "tailscale_api": bool(onboarding.config().get("TAILSCALE_API_KEY"))}

    @app.post("/api/onboarding", dependencies=owner_only)
    def onboarding_create(body: OnboardingBody):
        return onboarding.create(body.model_dump(exclude={"auto_apply"}), body.auto_apply)

    @app.get("/api/onboarding/{record_id}", dependencies=owner_only)
    def onboarding_get(record_id: str):
        return onboarding.get(record_id)

    @app.patch("/api/onboarding/{record_id}", dependencies=owner_only)
    def onboarding_update(record_id: str, body: OnboardingUpdate):
        return onboarding.settings_update(record_id, body.device_id, body.auto_apply)

    @app.post("/api/onboarding/{record_id}/preview", dependencies=owner_only)
    def onboarding_preview(record_id: str):
        return onboarding.preview(record_id)

    @app.post("/api/onboarding/{record_id}/apply", dependencies=owner_only)
    def onboarding_apply(record_id: str):
        return onboarding.apply(record_id)

    @app.post("/api/onboarding/{record_id}/join", dependencies=owner_only)
    async def onboarding_join(record_id: str, body: JoinBody):
        try:
            return await asyncio.to_thread(onboarding.join_command, record_id, body.auth_key)
        except NeedsAuthKey as error:
            return JSONResponse({"result": "rejected", "detail": str(error), "message": str(error), "needs_auth_key": True},
                                status_code=409)

    @app.post("/api/onboarding/{record_id}/login", dependencies=owner_only)
    def onboarding_login(record_id: str):
        return onboarding.reveal_login(record_id)

    @app.post("/api/join/report")
    async def join_report(body: JoinReport, request: Request):
        """The joined PC's single report. Not reachable through the public tunnel or from outside the tailnet; the
        join token (random, single use, two hours, stored hashed) is the credential. It records nothing else."""
        if restricted:
            raise HTTPException(404, "Not found")
        address = report_address(request, trusted_proxies, settings.port)
        if address is None or not in_tailnet(address):
            raise HTTPException(403, "Only reachable from the tailnet")
        if not in_tailnet(body.tailscale_ip):
            raise HTTPException(422, "Invalid join request")
        try:
            auth.throttle(address)
            return await asyncio.to_thread(onboarding.report, body.token, body.hostname, body.tailscale_ip, body.device_id)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(429, str(error)) from error

    @app.get("/api/history", dependencies=[Depends(require_owner)])
    def history(project_id: str | None = None, search: str = "", before: str | None = None,
                since: str | None = None, watch: str = ""):
        result = chat.history(scope(project_id), search, before, since, watch.split(',') if watch else ())
        if messaging:
            messaging.decorate_history(result["messages"] + result["updates"])
            result["show_ai_messages"] = db.setting(project_messaging.SHOW_IN_CHAT, True)
        return wiki.owner_display(result)

    @app.get("/api/chat-history", dependencies=[Depends(require_owner)])
    def search_history(
        project_id: str | None = None,
        search: str = Query(default="", max_length=500),
        offset: int = Query(default=0, ge=0),
    ):
        return chat.search_history(scope(project_id), search, offset)

    @app.get("/api/chat-history/{conversation_id}", dependencies=[Depends(require_owner)])
    def saved_history(
        conversation_id: str,
        project_id: str | None = None,
        before: str | None = None,
        search: str = Query(default="", max_length=500),
    ):
        result = chat.saved_history(conversation_id, scope(project_id), before, search)
        if messaging:
            messaging.decorate_history(result["messages"])
        return wiki.owner_display(result)

    @app.post("/api/chat/message/delete", dependencies=[Depends(require_owner)])
    def delete_chat_message(body: ChatMessageDeleteBody):
        body.project_id = scope(body.project_id)
        return chat.delete_message(**body.model_dump())

    @app.put("/api/chat/context", dependencies=[Depends(require_owner)])
    def save_chat_context(body: ChatContextChoice, request: Request):
        if not owners_page(request):
            raise HTTPException(403, "Only the owner can change conversation context")
        return chat.set_context_choice(scope(body.project_id), body.conversation_id, body.choice)

    @app.post("/api/chat/clear", dependencies=[Depends(require_owner)])
    def clear_chat(body: ChatResetBody):
        body.project_id = scope(body.project_id)
        return chat.reset(body.project_id, body.conversation_id, body.last_message_id, body.confirmed)

    @app.post("/api/chat/trash/restore", dependencies=[Depends(require_owner)])
    def restore_trash(body: ChatTrashBody):
        body.project_id = scope(body.project_id)
        return chat.change_trash(**body.model_dump(), restore=True)

    @app.post("/api/chat/trash/empty", dependencies=[Depends(require_owner)])
    def empty_trash(body: ChatTrashBody):
        body.project_id = scope(body.project_id)
        return chat.change_trash(**body.model_dump())

    @app.post("/api/chat/archive", dependencies=[Depends(require_owner)])
    def archive_chat(body: ChatArchiveBody):
        body.project_id = scope(body.project_id)
        return chat.reset(
            body.project_id, body.conversation_id, body.last_message_id, body.confirmed, archive=True, title=body.title, keep_last=body.keep_last
        )

    @app.get("/api/office/chats", dependencies=[Depends(require_owner)])
    async def office_chats(search: str = "", project_id: str | None = None):
        return chat.office.list(scope(project_id), search)

    @app.post("/api/office/chats", dependencies=[Depends(require_owner)])
    async def office_new_chat(project_id: str | None = None, conversation_id: str | None = None):
        return chat.office.new(scope(project_id), conversation_id)

    @app.post("/api/office/chats/{conversation_id}/open", dependencies=[Depends(require_owner)])
    async def office_open_chat(conversation_id: str, project_id: str | None = None):
        return chat.office.open(scope(project_id), conversation_id)

    @app.post("/api/office/chats/{conversation_id}/leave", dependencies=[Depends(require_owner)])
    async def office_leave_chat(conversation_id: str, project_id: str | None = None):
        project_id = scope(project_id)
        if chat.conversation(project_id)["id"] != conversation_id:
            raise ValueError("Chat changed. Refresh before leaving")
        return chat.office.left(project_id, conversation_id)

    @app.patch("/api/office/chats/{conversation_id}", dependencies=[Depends(require_owner)])
    async def office_change_chat(conversation_id: str, body: OfficeChatChange, project_id: str | None = None):
        project_id, result = scope(project_id), {}
        if body.title is not None:
            result = chat.office.rename(project_id, conversation_id, body.title)
        if body.pinned is not None:
            result = {**result, **chat.office.pin(project_id, conversation_id, body.pinned)}
        if not result:
            raise HTTPException(422, "Send a title or pinned")
        return result

    @app.post("/api/office/chats/{conversation_id}/delete", dependencies=[Depends(require_owner)])
    async def office_delete_chat(conversation_id: str, project_id: str | None = None):
        return chat.office.delete(scope(project_id), conversation_id)

    @app.post("/api/chat/compact", dependencies=[Depends(require_owner)])
    async def compact_chat(body: ChatCompactStart, request: Request):
        """Compact click: starts the background compaction and returns at once; it applies itself when ready. The saved
        tick also starts a Wiki update, only for the owner's own click."""
        return chat.compactor.start(scope(body.project_id),
                                    wiki=browser_driver.BROWSER_ORIGIN_HEADER not in request.headers,
                                    conversation_id=body.conversation_id)

    @app.put("/api/chat/compact/wiki", dependencies=[Depends(require_owner), Depends(unrestricted), Depends(owner_wiki_request)])
    def save_compact_wiki(body: CompactWikiTick):
        """The tick beside Compact: one setting for this instance; office instances follow Main's."""
        wiki_updates.set_tick(body.enabled)
        publish()
        return {"enabled": wiki_updates.ticked()}

    @app.put("/api/chat/ai-messages", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_ai_messages(body: CompactWikiTick):
        db.set_setting(project_messaging.SHOW_IN_CHAT, body.enabled)
        return {"enabled": body.enabled}

    @app.put("/api/chat/keep", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_keep_tick(body: ChatKeepTick):
        """The 10 and 20 ticks beside Archive and Compact; office instances follow Main's Compact ticks."""
        chat_memory.set_keep_tick(db, body.action, body.keep, body.enabled)
        publish()
        return {"keep_ticks": chat_memory.keep_ticks(db)}

    @app.post("/api/wiki/updates", dependencies=[Depends(require_owner), Depends(owner_wiki_request)])
    async def start_wiki_update(body: ChatCompactStart):
        """Add to Wiki click: update the Wiki from a copy of the current chat; the chat stays as it is."""
        return wiki_updates.add(scope(body.project_id), body.conversation_id)

    @app.post("/api/wiki/updates/{update_id}/{action}", dependencies=[Depends(require_owner), Depends(owner_wiki_request)])
    async def change_wiki_update(update_id: str, action: Literal["retry", "undo"], body: ChatCompactStart):
        project_id = scope(body.project_id)
        return wiki_updates.retry(project_id, update_id) if action == "retry" else await wiki_updates.undo(project_id, update_id)

    @app.get("/api/wiki/page", dependencies=[Depends(require_owner), Depends(owner_wiki_request)])
    def wiki_page(path: str = Query(max_length=320), project_id: str | None = None):
        return wiki.owner_page(scope(project_id), path)

    @app.get("/api/chat/compact/status", dependencies=[Depends(require_owner)])
    def compact_status(project_id: str | None = None):
        return chat.compactor.status(scope(project_id))

    @app.post("/api/chat/compact/notice/dismiss", dependencies=[Depends(require_owner)])
    def compact_notice_dismiss(body: ChatCompactStart):
        conversation_id = chat.conversation(scope(body.project_id))["id"]
        if body.conversation_id and body.conversation_id != conversation_id:
            raise ValueError("Chat changed. Refresh before dismissing")
        db.run("DELETE FROM settings WHERE key=?", (COMPACTION_NOTICE + conversation_id,))
        return {"result": "accepted"}

    async def chat_memory_settings_view(project_id=None, saved=None):
        if saved is None:
            saved = chat_memory.load_settings(db)
        try:
            effective, error = await chat_memory.route(db, chat.server, project_id, saved=saved), ""
        except Exception as failure:
            effective, error = None, str(failure)[:300]
        from .model_settings import FAMILIES, newest, tier_id
        models = sorted({m["model"] for p in FAMILIES for m in newest(chat.server, p).values()} |
                        {m["model"] for m in (getattr(chat.server, "catalog", None) or [])
                         if not m.get("hidden") and tier_id(m["model"]) == m["model"]})
        if effective and saved["model"] != chat_memory.MANAGER_DEFAULT:
            saved = {**saved, **effective}
        return {"settings": saved, "effective": effective, "error": error, "models": models,
                "defaults": chat_memory.DEFAULTS, "latest_haiku": chat_memory.MANAGER_DEFAULT,
                "threshold_range": chat_memory.THRESHOLD_RANGE, "promote_after": chat_memory.PROMOTE_AFTER,
                "leave_ranges": chat_memory.LEAVE_RANGES,
                "caps": chat_memory.CAPS,
                "timeout_seconds": chat.compactor.timeout}

    @app.get("/api/chat-memory/settings", dependencies=[Depends(require_owner)])
    async def chat_memory_settings(project_id: str | None = None):
        return await chat_memory_settings_view(scope(project_id))

    @app.put("/api/chat-memory/settings", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_chat_memory_settings(body: ChatMemorySettingsBody, project_id: str | None = None):
        project_id = scope(project_id)
        saved = await chat_memory.save_settings(db, chat.server, body.model_dump(), project_id)
        await asyncio.to_thread(publish)
        return await chat_memory_settings_view(project_id, saved)

    @app.patch("/api/chat-memory/settings", dependencies=[Depends(require_owner)])
    async def reset_chat_memory_route(body: dict, project_id: str | None = None):
        project_id = scope(project_id)
        if set(body) != {"revision", "reset"} or type(body["revision"]) is not int or body["reset"] != "route":
            raise ValueError("Send revision and reset: route")
        saved = chat_memory.reset_route(db, body["revision"])
        return await chat_memory_settings_view(project_id, saved)

    @app.get("/api/executions/{execution_id}/events", dependencies=[Depends(require_owner)])
    async def execution_events(execution_id: str, request: Request, after: int = 0):
        if not db.one("SELECT id FROM executions WHERE id=?", (execution_id,)):
            raise HTTPException(404, "Unknown execution")
        header = request.headers.get("last-event-id", "0")
        cursor = max(after, int(header) if header.isdecimal() else 0)

        async def stream():
            nonlocal cursor
            while not await request.is_disconnected():
                if not auth.session(request.cookies.get("ai_manager_session")):
                    yield "event: stream.auth_expired\ndata: {}\n\n"
                    return
                rows = db.all(
                    "SELECT * FROM events WHERE execution_id=? AND seq>? ORDER BY seq LIMIT 100", (execution_id, cursor)
                )
                for row in rows:
                    cursor = row["seq"]
                    yield f"id: {cursor}\nevent: {row['kind']}\ndata: {row['payload']}\n\n"
                execution = db.one("SELECT finished_at FROM executions WHERE id=?", (execution_id,))
                if execution["finished_at"] and len(rows) < 100:
                    yield "event: stream.end\ndata: {}\n\n"
                    return
                yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.get("/api/account-usage", dependencies=[Depends(require_owner)])
    async def usage(project_id: str | None = None):
        from .model_settings import manager_route
        from .providers import route_provider
        selection = manager_route(db, project_id)
        provider = route_provider(selection)
        # Both views come from the existing provider caches/listeners. Concurrent
        # reads keep an unavailable backend from serially delaying the other.
        names = ('codex', 'claude')
        readings = await asyncio.gather(*(account_usage[name].read() for name in names if name in account_usage))
        providers = dict(zip((name for name in names if name in account_usage), readings))
        for name in names:
            providers.setdefault(name, {'scope': 'account', 'provider': name, 'buckets': [], 'status': 'unavailable'})
        result = providers[provider]
        # A saved selection can change while metadata is in flight.
        current = manager_route(db, project_id)
        if current != selection:
            provider, result = route_provider(current), None
        return {**(result or {'scope': 'account', 'buckets': [], 'status': 'unavailable'}),
                'providers': providers, 'provider': provider, 'manager': current,
                'project_id': project_id, 'server_time': time.time()}

    @app.get("/api/audio", dependencies=[Depends(require_owner)])
    def audio_status():
        return audio.status()

    def require_share_owner(request: Request):
        if not owners_page(request):
            raise HTTPException(403, 'Sharing requires the owner page')
        scheme = 'https' if is_https(request, trusted_proxies) else 'http'
        expected = f"{scheme}://{request.headers.get('host')}"
        if (request.headers.get('origin', expected) != expected
                or request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}):
            raise HTTPException(403, 'Share inbox requires same-origin requests')

    share_inbox.register_routes(app, inbox, require_share_owner, scope)

    @app.post('/api/attachments', dependencies=[Depends(require_owner)])
    async def upload_attachment(request: Request, name: str, conversation_id: str, project_id: str | None = None):
        return await attachments.upload(request, name, scope(project_id), conversation_id)

    @app.get('/api/attachments/{identifier}', dependencies=[Depends(require_owner)])
    def download_attachment(identifier: str):
        item = attachments.get(identifier)
        return FileResponse(attachments.root / item['stored_name'], media_type='application/octet-stream',
                            filename=item['name'], headers={'X-Content-Type-Options': 'nosniff'})

    @app.post("/api/audio/transcribe", dependencies=[Depends(require_owner)])
    async def transcribe_audio(request: Request):
        return await audio.transcribe(request)

    @app.post("/api/audio/speak", dependencies=[Depends(require_owner)])
    async def speak_audio(payload: dict = Body(...)):
        text = payload.get('text')
        if not isinstance(text, str) or len(text) > 200000:
            raise HTTPException(422, 'Message text is required.')
        return Response(await audio.speak(text), media_type='audio/mpeg', headers={'Cache-Control': 'no-store'})

    async def refresh_settings_catalogs():
        if isinstance(chat.server, ProviderServer):
            await chat.server.refresh_for_settings()
        else:
            try:
                await chat.server.start()
            except Exception:
                pass  # Saved choices remain readable without a provider.

    @app.get("/api/model-settings", dependencies=[Depends(require_owner)])
    async def model_settings(project_id: str | None = None):
        from .model_settings import (
            active,
            current,
            default_provider,
            favorites,
            global_choice,
            inherits_role,
            locked,
            manager_lock,
            picker_providers,
            provider_visibility,
            selection_models,
            saved as raw_choice,
            worker_provider,
        )
        from .providers import route_provider
        await refresh_settings_catalogs()
        saved, marked = current(db, chat.server, project_id), favorites(db, chat.server)
        keep = selection_models(saved) | {f['pair']['model'] for f in marked if f}
        providers = picker_providers(chat.server, keep)
        lock = manager_lock(db, chat.server, project_id)
        global_settings = global_choice(db.setting)
        raw = raw_choice(db, project_id)
        compaction = chat_memory.load_settings(db)
        manager = "claude" if lock else active(db, project_id)
        panel = {"provider": manager, "settings": saved, "favorites": marked,
                "manager_lock": lock,
                "project_id": project_id, "locked": locked(db, project_id),
                "repo_name": (db.one("SELECT COALESCE(display_name,name) AS name FROM projects WHERE id=?", (project_id,))["name"]
                              if project_id else "All"),
                "providers": providers, "provider_visibility": provider_visibility(db, providers)}
        panel["routing"] = {
            "default_provider": default_provider(global_settings), "revision": global_settings["revision"],
            "effective": {"manager": manager, "worker": worker_provider(raw) or active(db),
                          "compaction": route_provider(chat_memory.selection(db, compaction, project_id))},
            "overrides": {"manager": bool(lock or not inherits_role(raw, "manager")),
                          "worker": not inherits_role(raw, "worker"),
                          "compaction": compaction["model"] != chat_memory.MANAGER_DEFAULT},
        }
        return panel

    async def probe_provider(provider):
        provider_settings.validate_provider(provider)
        checks, usage = await asyncio.gather(
            provider_settings.readiness(settings, provider_factory, worker_factory, provider),
            provider_settings.usage_reading(account_usage.get(provider)))
        return provider_settings.parts(checks, provider_settings.usage_limit(usage, provider))

    @app.get("/api/model-settings/provider-readiness", dependencies=[Depends(require_owner)])
    async def provider_readiness(provider: str):
        return {"provider": provider, "readiness": await probe_provider(provider)}

    @app.put("/api/model-settings/default-provider", dependencies=[Depends(require_owner)])
    async def save_default_provider(body: dict):
        from .model_settings import global_choice, update_default
        if set(body) != {"provider", "revision"} or type(body["revision"]) is not int:
            raise ValueError("Send provider and revision")
        if global_choice(db.setting)["revision"] != body["revision"]:
            raise ValueError("Settings changed; reopen the panel before editing")
        readiness = await probe_provider(body["provider"])
        blocked = {part: readiness[part] for part in provider_settings.SWITCHED if not readiness[part]["ready"]}
        if blocked:
            return JSONResponse(status_code=409, content={
                "detail": " ".join(f'{part.title()}: {check["reason"]}' for part, check in blocked.items()),
                "readiness": readiness,
            })
        update_default(db, body["revision"], body["provider"])
        invalidate_usage()
        return {"default_provider": body["provider"], "revision": body["revision"] + 1, "readiness": readiness}

    @app.patch("/api/model-settings", dependencies=[Depends(require_owner)])
    async def reset_model_roles(body: dict, project_id: str | None = None):
        from .model_settings import DEFAULT, update_default
        roles = body.get("reset")
        if (set(body) != {"revision", "reset"} or type(body["revision"]) is not int or not isinstance(roles, list)
                or not roles or any(role not in tuple(DEFAULT) for role in roles) or len(set(roles)) != len(roles)):
            raise ValueError("Send revision and a list of roles to reset (manager, worker)")
        if project_id is not None:
            project_id = scope(project_id)
        update_default(db, body["revision"], reset=roles, project_id=project_id)
        invalidate_usage()
        return await model_settings(project_id)

    @app.put("/api/model-picker/providers", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_picker_providers(body: dict):
        from .model_settings import save_provider_visibility
        result = save_provider_visibility(db, body)
        publish()
        return result

    @app.put("/api/projects/{project_id}/model-lock", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_repo_lock(project_id: str, body: dict):
        scope(project_id)
        from .model_settings import set_lock
        set_lock(db, project_id, body, chat.server)
        return await model_settings(project_id)

    @app.put("/api/model-settings", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_model_settings(body: dict, project_id: str | None = None, locked: bool | None = None):
        from .model_settings import save
        await refresh_settings_catalogs()
        result = save(db, chat.server, body, project_id, locked)
        await asyncio.to_thread(publish)
        invalidate_usage()
        return result

    @app.get('/api/machines', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def read_machines(request: Request):
        from .machines import mark_self, read, sync_main
        identity = await asyncio.to_thread(discovery.identity)
        if updater.main():
            try:
                await asyncio.to_thread(update_machine_list, identity, sync_main, db, identity, settings.port, wait=0)
            except (fence.Busy, machine_list.ReadOnly):
                pass  # The saved list is readable even when this request cannot update it.
        return {'main': updater.main(),
                'machines': mark_self(read(db, main=updater.main()), identity, request.headers.get('host', ''), settings.port)}

    @app.post('/api/machines/discover', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def discover_machines(request: Request):
        """Main only: probe the tailnet's online peers for Bot Boss and add responders to the shared list file."""
        from .machines import mark_self, read
        try:
            found = await asyncio.to_thread(discovery.find)
        except machine_list.ReadOnly as error:
            raise HTTPException(403, str(error)) from None
        except (ValueError, fence.Busy) as error:
            raise HTTPException(409, str(error)) from None
        identity = await asyncio.to_thread(discovery.identity)
        return {**found, 'machines': mark_self(read(db, main=True), identity, request.headers.get('host', ''), settings.port)}

    @app.get("/api/harnesses", dependencies=[Depends(require_owner)])
    def read_harnesses(project_id: str | None = None):
        from . import harness
        project_id = scope(project_id) or None
        if project_id:
            registry.get(project_id)
        return harness_view(project_id)

    def harness_view(project_id):
        from . import harness
        machine = autonomy_level.view() | {"access": autonomy_switch.state()}
        return harness.state(db, project_id, machine)

    @app.put("/api/harnesses", dependencies=[Depends(require_owner)])
    def save_harnesses(body: dict, project_id: str | None = None):
        from . import harness
        project_id = scope(project_id) or None
        if project_id:
            registry.get(project_id)
        body = dict(body) if isinstance(body, dict) else body
        full_before = autonomy_level.full()
        level_text = None
        if isinstance(body, dict) and "autonomy" in body:
            wanted = body["autonomy"] == "full"
            if wanted or full_before:
                autonomy_level.set_full(wanted)  # Full is the machine's; Ask/Finish request leave it
            if wanted:
                body.pop("autonomy")
            if wanted != full_before:
                level_text = ("Autonomy: Full on this machine (goals, own bug fixes, machine access), within its "
                              "limits." if wanted else "Autonomy: Full is off on this machine.")
        text = harness.save(db, project_id, body) if body else None
        text = " ".join(t for t in (level_text, text) if t) or None
        if text:  # applies from the next manager turn; say so in that chat
            harness.notice(db, chat.conversation(project_id)["id"], text)
        return {**harness_view(project_id), "notice": text}

    @app.put("/api/autonomy/limits", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_autonomy_limits(body: dict):
        """The owner's per-machine limits (never the manager's: no action changes them)."""
        return autonomy_level.set_limits(body)

    @app.put('/api/machines', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_machines(body: dict, request: Request):
        from .machines import mark_self, save_main
        if not updater.main():
            raise HTTPException(403, 'Add machines on Main')
        try:
            identity = await asyncio.to_thread(discovery.identity)
            saved = await asyncio.to_thread(
                update_machine_list, identity, save_main, db, body.get('machines'), None, identity, settings.port)
            return {'machines': mark_self(saved, identity, request.headers.get('host', ''), settings.port)}
        except machine_list.ReadOnly as error:
            raise HTTPException(403, str(error)) from None
        except fence.Busy as error:
            raise HTTPException(409, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    def remote_main():
        if restricted or not updater.main():
            raise HTTPException(403, 'Remote access is available on Main only; a VM never connects to Main')

    async def remote_rows(overrides=None):
        from . import remote
        listed = machine_list.mark_self(listed_machines(), await asyncio.to_thread(discovery.identity), '', settings.port)
        return await asyncio.to_thread(remote.sync, settings.data_dir, listed, overrides)

    remote_jobs = {}

    @app.get('/api/remote', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def read_remote():
        """Main only: the PUBLIC key, the one-line authorize command and each machine's ssh settings. Never the private key."""
        from . import remote
        remote_main()
        pub = await asyncio.to_thread(remote.public_key, settings.data_dir)
        return {'public_key': pub, 'authorize': remote.authorize_command(pub), 'actions': list(remote.ACTIONS),
                'machines': await remote_rows(), 'jobs': remote_jobs}

    @app.put('/api/remote/{machine_id}', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_remote(machine_id: str, body: dict):
        from . import remote
        remote_main()
        mine = {k: body.get(k) for k in ('user', 'host', 'path') if isinstance(body.get(k), str) and body.get(k).strip()}
        rows = await remote_rows({machine_id: mine})
        row = next((r for r in rows if r['id'] == machine_id), None)
        if not row:
            raise HTTPException(404, 'Unknown machine')
        if row.get('error'):
            raise HTTPException(422, row['error'])
        return {'machine': row}

    @app.post('/api/remote/{machine_id}/{action}', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def run_remote(machine_id: str, action: str, body: dict):
        """Main only: one fixed SSH action. A task runs in the background and posts its output to the chat as an untrusted report."""
        from . import remote
        remote_main()
        if action not in remote.ACTIONS:
            raise HTTPException(404, 'Unknown remote action')
        await remote_rows()
        entry = remote.find(settings.data_dir, machine_id)
        if action != 'task':
            return await asyncio.to_thread(remote.run, settings.data_dir, entry, action)
        text = str(body.get('text') or '')
        project_id = scope(body.get('project_id') or None)
        if remote_jobs.get(machine_id, {}).get('running'):
            raise HTTPException(409, f"A remote task is already running on {entry['name']}")
        if not text.strip() or len(text.strip()) > remote.TASK_LIMIT:
            raise HTTPException(422, f'A remote task needs text of 1-{remote.TASK_LIMIT} characters')
        remote_jobs[machine_id] = {'running': True, 'started': time.time()}

        def work():
            try:
                result = remote.run(settings.data_dir, entry, 'task', text)
            except Exception as error:  # the owner sees the reason in the chat
                result = {'ok': False, 'code': 1, 'output': str(error), 'seconds': 0}
            from . import harness
            harness.notice(db, chat.conversation(project_id)['id'], remote.report(entry['name'], result, text))
            remote_jobs[machine_id] = {'running': False, 'ok': result['ok'], 'finished': time.time()}
        asyncio.get_running_loop().run_in_executor(None, work)
        return {'started': True, 'machine': entry['name']}

    @app.get('/api/instance-model-settings', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def read_instance_models(name: str):
        from .instance_models import read
        await refresh_settings_catalogs()
        return await asyncio.to_thread(read, settings.data_dir, chat.server, name)

    @app.put('/api/instance-model-settings', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_instance_models(name: str, body: dict):
        from .instance_models import save
        await refresh_settings_catalogs()
        return await asyncio.to_thread(save, settings.data_dir, chat.server, name, body)

    @app.get('/api/environments', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def read_environments():
        from .instance_models import environments
        try:
            return {'environments': environments(settings.data_dir)}
        except ValueError as error:
            return {'environments': [{'name': 'Main', 'main': True}], 'error': str(error)}

    @app.get('/api/instance-harness', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def read_instance_harness(name: str):
        from .instance_models import read_harness
        return await asyncio.to_thread(read_harness, settings.data_dir, chat.server, name)

    @app.put('/api/instance-harness', dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def save_instance_harness(name: str, body: dict):
        from .instance_models import save_harness
        return await asyncio.to_thread(save_harness, settings.data_dir, chat.server, name, body)

    @app.put('/api/instance-access', dependencies=[Depends(require_owner), Depends(unrestricted)])
    def save_instance_access(name: str, body: dict):
        from .instance_models import set_access
        return set_access(settings.data_dir, chat.server, name, body)

    @app.put("/api/manager-favorites/{slot}", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def insert_manager_favorite(slot: int, project_id: str | None = None):
        from .model_settings import insert_favorite
        await refresh_settings_catalogs()
        result = insert_favorite(db, chat.server, slot, project_id)
        await asyncio.to_thread(publish)
        return result

    @app.post("/api/manager-favorites/{slot}/recall", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def recall_manager_favorite(slot: int, project_id: str | None = None, locked: bool | None = None):
        from .model_settings import recall_favorite
        await refresh_settings_catalogs()
        recall_favorite(db, chat.server, slot, project_id, locked)
        await asyncio.to_thread(publish)
        invalidate_usage()
        return await model_settings(project_id)

    @app.put("/api/settings/instructions", dependencies=[Depends(require_owner)])
    def global_instructions(body: InstructionsBody):
        db.set_setting("global_instructions", body.content)
        return {"updated": True}

    # Writing (Humanizer and Office style): per profile, so an instance saves its own (not Main's global settings).
    @app.get("/api/writing/settings", dependencies=[Depends(require_owner)])
    def writing_settings():
        return writing.view(db)

    @app.put("/api/writing/settings", dependencies=[Depends(require_owner)])
    def save_writing_settings(body: WritingBody):
        value = body.model_dump(exclude_none=True)
        if "samples" in value and not value["samples"]:
            value.pop("samples")
        writing.save(db, value)
        return writing.view(db)

    humanized = HumanizedFiles(settings.data_dir)

    @app.post("/api/humanize/file", dependencies=[Depends(require_owner)])
    async def humanize_upload(request: Request, name: str, typos: float, punct: float):
        # The raw file is the request body (like /api/attachments): no multipart dependency.
        return await humanized.run(request, name, typos, punct)

    @app.get("/api/humanize/files", dependencies=[Depends(require_owner)])
    def humanize_results():
        return {"results": humanized.list()}

    @app.get("/api/humanize/files/{identifier}", dependencies=[Depends(require_owner)])
    def humanize_download(identifier: str):
        meta, path = humanized.get(identifier)
        if not path.is_file():
            raise HTTPException(404, "This result is no longer available.")
        return FileResponse(path, media_type="application/octet-stream", filename=meta["name"],
                            headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/")
    def index():
        return HTMLResponse(index_html)

    @app.get("/usage")
    def usage_dashboard(request: Request):
        if not auth.session(request.cookies.get("ai_manager_session")):
            return RedirectResponse("/", status_code=303)
        scope = "combined" if admin_api.available(restricted) else "local"
        return HTMLResponse(pages["usage-dashboard.html"].replace('data-scope="local"', f'data-scope="{scope}"'))

    @app.get("/api/project-ideas", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def project_idea_list():
        return {"entries": ProjectIdeas(db).list()}

    @app.post("/api/project-ideas", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def project_idea_add(body: ProjectIdeaBody):
        return ProjectIdeas(db).save(body.title, body.details)

    @app.patch("/api/project-ideas/{entry_id}", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def project_idea_update(entry_id: str, body: ProjectIdeaBody):
        return ProjectIdeas(db).save(body.title, body.details, entry_id)

    @app.delete("/api/project-ideas/{entry_id}", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def project_idea_delete(entry_id: str):
        return ProjectIdeas(db).delete(entry_id)

    @app.get("/api/todos", dependencies=[Depends(require_owner)])
    def todo_list(project_id: str | None = None):
        project_id = scope(project_id)
        if project_id:
            registry.get(project_id)
        todos = Todos(db)
        return {"entries": todos.list(project_id), "in_progress": todos.in_progress(project_id),
                "archived": todos.archived(project_id)}

    @app.post("/api/todos/{entry_id}/restore", dependencies=[Depends(require_owner)])
    def todo_restore(entry_id: str, project_id: str | None = None):
        return Todos(db).restore(entry_id, scope(project_id))

    @app.post("/api/todos", dependencies=[Depends(require_owner)])
    def todo_add(body: TodoBody):
        body.project_id = scope(body.project_id)
        return Todos(db).save(body.project_id, body.title, body.details, kind=body.kind)

    @app.patch("/api/todos/{entry_id}", dependencies=[Depends(require_owner)])
    def todo_update(entry_id: str, body: TodoBody):
        body.project_id = scope(body.project_id)
        return Todos(db).save(body.project_id, body.title, body.details, entry_id, body.kind)

    @app.post("/api/todos/archive", dependencies=[Depends(require_owner)])
    def todo_archive(body: TodoArchive):
        body.project_id = scope(body.project_id)
        return Todos(db).archive(body.selected, body.project_id)

    @app.post("/api/todos/{entry_id}/start", dependencies=[Depends(require_owner)])
    async def todo_start(entry_id: str, request: Request, body: TodoStart | None = None):
        # Only Ready To-Dos start; an Idea is refined in chat first. Replay the durable handoff even after a lost reply.
        def receipt():
            handoff = db.setting("todo_handoff:" + entry_id)
            return tasks.get(handoff["task_id"]) if handoff else None

        start_at = body.start_at if body else None
        if start_at is not None:
            owner_schedule(request)
        task = receipt()
        if not task:
            if start_at is not None:
                start_at = Tasks.start_time(start_at)
            from .model_settings import start_worker, task_delegation

            entry = db.one("SELECT * FROM todos WHERE id=? AND archived_at IS NULL", (entry_id,))
            if not entry:
                raise ValueError("To-Do not found (it may be archived); refresh before starting")
            await start_worker(db, chat.server, entry["project_id"])
            task = receipt()
            if not task:
                entry = db.one("SELECT * FROM todos WHERE id=? AND archived_at IS NULL", (entry_id,))
                if not entry:
                    raise ValueError("To-Do not found (it may be archived); refresh before starting")
                project_id = entry["project_id"]
                if registry.get(project_id)["status"] == "removed":
                    raise ValueError("Restore this To-Do's project before starting")
                Todos.require_ready(entry)
                details = entry["details"]
                objective = entry["title"] + ("\n\n" + details if details else "")
                route = task_delegation(db, chat.server, project_id, objective,
                                        harness_id=harnesses.default_worker(db, project_id))
                task = tasks.add(project_id, objective, chat.conversation(project_id)["id"],
                                 request_key="todo-start:" + entry_id + (f":{tries}" if (tries := db.setting("todo_tries:" + entry_id, 0)) else ""), model_route=route, todos=[entry_id],
                                 selected={"selected_context": "To-Do " + entry_id + ": " + entry["title"]},
                                 reuse_objective=False, start_at=start_at)
        if task["start_at"] != start_at and (start_at is not None or task["state"] == "queued"):
            raise ValueError("This To-Do is already " + ("scheduled" if task["start_at"] else "started")
                             + ". Open the Tasks tab to change it")
        return {"result": "accepted", "task_id": task["id"], "status": task["status"], "start_at": task["start_at"]}

    @app.get("/api/portfolio", dependencies=[Depends(require_owner)])
    def portfolio(project_id: str | None = None):
        project_id = scope(project_id)
        if project_id:
            registry.get(project_id)
        agent = None if restricted else agent_status(settings.data_dir)
        requests = [] if restricted else host_requests(settings.data_dir)
        cards, activity = task_board.overview(db, scheduler.pipeline, project_id, requests, agent)
        for card in cards:
            card['usage_line'] = usage_cost.task_line(db, card['id'])
            card['cost_line'] = usage_cost.task_cost(db, card['id'])
        projects = registry.list()
        synced = pipeline.sync.statuses([p["id"] for p in projects])
        return {
            "scope_project_id": project_id,
            "one_by_one": [] if restricted else db.one_by_one_projects(),
            "projects": [{**p, "github_sync": synced[p["id"]]} for p in projects],
            "global_last_used_at": db.setting("global_last_used_at", 0),
            "tasks": cards,
            "todo_count": Todos(db).ready_count(project_id),
            "executions": [],  # a page opened before the Agents tab was removed reads it until it is reloaded
            "activity": activity,
            "stoppable": core.stops.jobs(cards, activity, project_id, restricted),
            "host_agent": agent,
            "host_helper": None if restricted else host_helper.status(),
            "cloud": cloud_access.summary(db, project_id, None if restricted else cloud_harness(project_id), restricted),
            "questions": db.all(
                "SELECT q.*,e.project_id,e.task_id FROM questions q JOIN executions e ON e.id=q.execution_id WHERE q.status='pending'"
                + (" AND e.project_id=?" if project_id else ""),
                (project_id,) if project_id else (),
            ),
            "capacity": 1,
            "auto_mode": AutoMode(db, level=autonomy_level).state() | {"usage_24h": usage_cost.day_total(db)},
            "queue_error": scheduler.error,
            "storage_free": shutil.disk_usage(settings.data_dir).free,
        }

    @app.post("/api/projects", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def add_project(body: ProjectBody):
        return registry.add(body.path, body.name)

    # GitHub actions and incoming updates. There is intentionally no code that deletes anything on GitHub.
    @app.post("/api/projects/{project_id}/pull", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def github_pull(project_id: str):
        registry.get(project_id)
        return await asyncio.shield(pipeline.sync.start(project_id))

    @app.post("/api/projects/{project_id}/push", dependencies=[Depends(require_owner), Depends(unrestricted)])
    async def github_push(project_id: str):
        return await asyncio.shield(pipeline.backups.push_now(project_id))

    @app.get("/api/github", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_status():
        return github.status()

    @app.put("/api/github/token", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_token(body: GitHubToken):
        return github.save_token(body.token)

    @app.put("/api/github/tokens/{tier}", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_tier_token(tier: str, body: GitHubToken):
        return github.save_token(body.token, tier)

    @app.post("/api/github/tokens/{tier}/validate", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_validate_token(tier: str):
        return github.validate_token(tier)

    @app.post("/api/github/tokens/{tier}/remove", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_remove_token(tier: str):
        return github.remove_token(tier)

    @app.put("/api/github/organization", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_organization(body: GitHubOrganization):
        return github.save_company_org(body.company_org)

    @app.get("/api/github/repos", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_repos():
        return github.list_repos()

    @app.post("/api/github/import", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_import(body: GitHubImport):
        return github.import_repo(body.url)

    @app.post("/api/github/projects", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_create(body: GitHubCreate):
        return github.create(body.name, body.tier, body.public_confirmed)

    @app.post("/api/projects/offline", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def offline_create(body: OfflineCreate):
        return github.create_offline(body.name)

    @app.post("/api/github/visibility/refresh", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_visibility_refresh():
        return github.refresh_visibility()

    def require_main_rename(request: Request):
        owner_cloud(request)
        if not updater.main():
            raise HTTPException(403, 'Only Main can rename a project on another machine')
        if not any(store.configured() for store in github.stores.values()):
            raise HTTPException(409, 'Set up GitHub on Main to rename projects')

    def rename_machines():
        return [m for m in directory_machines() if not m.get('self') and not m.get('main')]

    @app.get("/api/github/rename", dependencies=owner_only)
    def rename_choices(request: Request):
        require_main_rename(request)
        return rename_main.catalog(rename_machines())

    @app.post("/api/github/rename", dependencies=owner_only)
    def rename_from_main(request: Request, body: dict):
        require_main_rename(request)
        return rename_main.submit(rename_machines(), body)

    @app.post("/api/github/projects/{project_id}/rename", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def github_rename(project_id: str, body: GitHubRename, request: Request):
        owner_cloud(request)
        if updater.main():
            raise HTTPException(409, 'Open Rename project in Manage projects on Main')
        return github.rename(project_id, body.name)

    @app.patch("/api/projects/{project_id}", dependencies=[Depends(require_owner)])
    def update_project(project_id: str, body: ProjectUpdate):
        scope(project_id)
        return registry.update(project_id, body.revision, body.model_dump(exclude={"revision"}, exclude_none=True))

    # Deletes the local folder only (project_delete.py). The owner's page is the one caller: no manager or worker tool.
    @app.get("/api/projects/{project_id}/delete-check", dependencies=owner_only)
    def project_delete_check(project_id: str):
        return deletion.check(project_id)

    @app.post("/api/projects/{project_id}/delete", dependencies=owner_only)
    def project_delete(project_id: str, body: ProjectDelete, request: Request):
        if browser_driver.BROWSER_ORIGIN_HEADER in request.headers:
            raise HTTPException(403, "Only the owner can delete a project")
        return deletion.delete(project_id, body.path, body.inside)

    @app.put("/api/projects/{project_id}/one-by-one", dependencies=[Depends(require_owner), Depends(unrestricted)])
    def one_by_one(project_id: str, enabled: bool = Body(embed=True)):
        registry.get(project_id)
        tasks.set_one_by_one(project_id, enabled)
        return {"enabled": db.setting("one_by_one:" + project_id, False)}

    @app.put("/api/projects/{project_id}/visibility", dependencies=[Depends(require_owner)])
    def project_visibility(project_id: str, body: ProjectVisibility):
        scope(project_id)
        return registry.set_visibility(project_id, body.visible)

    @app.get("/api/projects/{project_id}", dependencies=[Depends(require_owner)])
    def detail(project_id: str):
        scope(project_id)
        return {
            "project": registry.get(project_id),
            "memory": registry.memory(project_id),
            "tasks": tasks.list(project_id),
        }

    @app.get("/api/projects/{project_id}/memory-page", dependencies=[Depends(require_owner)])
    def memory_page_view(project_id: str):
        scope(project_id)
        return memory_page.page(db, project_id, registry.get(project_id)["path"])

    @app.put("/api/projects/{project_id}/memory-items/{item_id}", dependencies=[Depends(require_owner)])
    def memory_item_edit(project_id: str, item_id: str, body: MemoryItemBody):
        scope(project_id)
        memory_page.edit(db, project_id, item_id, body.text)
        return memory_page.chat_items(db, project_id)

    @app.delete("/api/projects/{project_id}/memory-items/{item_id}", dependencies=[Depends(require_owner)])
    def memory_item_archive(project_id: str, item_id: str):
        scope(project_id)
        memory_page.archive(db, project_id, item_id)
        return memory_page.chat_items(db, project_id)

    @app.get("/api/projects/{project_id}/brief", dependencies=[Depends(require_owner)])
    def memory_brief(project_id: str):
        scope(project_id)
        snapshot = memory.snapshot(project_id)
        return {**snapshot, "review_records": [
            {"reference": ref, **memory.get(project_id, ref)} for ref in reversed(snapshot["reviews"])
        ]}

    @app.get("/api/projects/{project_id}/brief/version", dependencies=[Depends(require_owner)])
    def memory_version(project_id: str, reference: str):
        scope(project_id)
        snapshot = memory.snapshot(project_id)
        if reference not in snapshot["versions"]:
            raise ValueError("Unknown version in this project")
        return memory.get(project_id, reference)

    @app.post("/api/projects/{project_id}/brief/review", dependencies=[Depends(require_owner)])
    async def memory_review(project_id: str):
        scope(project_id)
        return reviews.start(project_id)

    @app.post("/api/projects/{project_id}/brief/cancel", dependencies=[Depends(require_owner)])
    async def memory_cancel(project_id: str, body: MemoryCancel):
        scope(project_id)
        return await reviews.cancel(project_id, body.review)

    @app.post("/api/projects/{project_id}/brief/apply", dependencies=[Depends(require_owner)])
    def memory_apply(project_id: str, body: MemoryApply):
        scope(project_id)
        return memory.apply(project_id, body.review, body.revision, body.resolutions)

    @app.post("/api/projects/{project_id}/brief/rollback", dependencies=[Depends(require_owner)])
    def memory_rollback(project_id: str, body: MemoryRollback):
        scope(project_id)
        return memory.rollback(project_id, body.version, body.revision)

    @app.post("/api/chat", dependencies=[Depends(require_owner)])
    async def submit(body: MessageBody, request: Request):
        if body.fast:
            unrestricted()
            owner_cloud(request)
        if body.parallel and restricted:
            raise HTTPException(403, RESTRICTED)  # parallel send exists on Main only
        if body.opus and not restricted:
            raise HTTPException(403, "The Opus button exists only in office mode")
        body.project_id = scope(body.project_id)
        if WIKI_PREFIX.match(body.content):
            owner_wiki_request(request)
            if body.attachment_ids or body.todos or body.parallel or body.fast or body.opus:
                raise ValueError("Send Wiki commands on their own")
            result = await asyncio.to_thread(wiki.submit, body.project_id, body.conversation_id, body.request_id,
                                             body.content)
            if INDEX_CHANGES.match(body.content):
                await wiki.context(body.project_id, chat.conversation(body.project_id)["id"])
            return result
        if body.fast:
            if body.todos or body.parallel:
                raise ValueError("The fast lane takes one plain message")
            return fast_lane.order(chat, core.tasks, body.project_id, body.content, body.conversation_id, body.request_id,
                                   body.attachment_ids)
        return await chat.submit(
            body.project_id, body.content, body.conversation_id, request_id=body.request_id,
            attachment_ids=body.attachment_ids, todos=body.todos, parallel=body.parallel, opus=body.opus,
            typed=owners_page(request), composed=body.composed and not (body.attachment_ids or body.todos),
            wiki_owner=(browser_driver.BROWSER_ORIGIN_HEADER not in request.headers
                        and wiki.accept_chat_grant(body.project_id))
        )

    @app.patch("/api/tasks/{task_id}", dependencies=[Depends(require_owner)])
    async def task_control(task_id: str, body: TaskControl, request: Request):
        if body.action in {"schedule", "start_now"}:
            owner_schedule(request)
        elif body.start_at is not None:
            raise ValueError("A start time belongs to the schedule action only")
        if body.action == "cancel":
            owner_stop(request)
        return await core.control(task_id, body.action, body.revision, start_at=body.start_at)

    @app.post("/api/tasks/{task_id}/undo", dependencies=[Depends(unrestricted), Depends(owner_cloud)])
    def undo_fast(task_id: str):
        return scheduler.fast_lane.undo(task_id)

    @app.post("/api/stop", dependencies=[Depends(require_owner), Depends(owner_stop)])
    async def stop_job(body: StopBody):
        """Stop and Stop anyway for every kind of job (README.md, "Stopping a job")."""
        if body.kind != "task":
            unrestricted()
        return await core.stops.stop(body.kind, body.id, anyway=body.anyway, wait=3)

    @app.get("/api/tasks/{task_id}/execution-records", dependencies=[Depends(require_owner)])
    def records(task_id: str, offset: int = 0, before_event: int | None = None, before_execution: str | None = None):
        # Tables and events from earlier eras stay readable; nothing writes them any more.
        historical = {
            "historical_" + label: db.all(f"SELECT * FROM {table} WHERE task_id=?", (task_id,))
            if db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
            else []
            for label, table in (("verification", "verification_results"), ("integration", "integration_results"))
        }
        return {
            "task": tasks.get(task_id),
            "checks": db.all(
                "SELECT payload,created_at FROM events WHERE task_id=? AND kind IN ('task.check','task.round') ORDER BY seq DESC LIMIT 20",
                (task_id,),
            ),
            "evidence": db.all(
                "SELECT payload,created_at FROM events WHERE task_id=? AND kind='task.evidence' ORDER BY seq DESC LIMIT 5",
                (task_id,),
            ),
            **execution_page(db, task_id=task_id, offset=offset, before=before_execution),
            **event_page(db, task_id=task_id, before=before_event),
            **historical,
        }

    @app.get('/api/executions/{execution_id}/history', dependencies=[Depends(require_owner)])
    def worker_history(execution_id: str, before_event: int | None = None, output_offset: int | None = None):
        row = db.one('SELECT id,history_preview(output) AS result_summary FROM executions WHERE id=?', (execution_id,))
        if not row:
            raise ValueError('Unknown execution')
        result = {**row, **event_page(db, execution_id=execution_id, before=before_event)}
        if output_offset is not None:
            if output_offset < 0:
                raise ValueError('Offset must be nonnegative')
            full = db.one('SELECT output FROM executions WHERE id=?', (execution_id,))['output']
            result.update(output=full[output_offset:output_offset + 12000],
                          next_output_offset=output_offset + 12000 if len(full) > output_offset + 12000 else None)
        return result

    @app.post("/api/executions/{execution_id}/interrupt", dependencies=[Depends(require_owner)])
    async def interrupt(execution_id: str, request: Request):
        execution = db.one("SELECT task_id FROM executions WHERE id=?", (execution_id,))
        if execution and execution["task_id"]:
            owner_stop(request)
            await core.cancel(execution_id)
        else:
            await chat.interrupt(execution_id)
        return {"result": "accepted"}

    @app.post("/api/questions/{question_id}/answer", dependencies=[Depends(require_owner)])
    def answer(question_id: str, body: AnswerBody):
        with db.transaction() as conn:
            question = conn.execute(
                "SELECT q.* FROM questions q JOIN executions e ON e.id=q.execution_id WHERE q.id=? AND q.status='pending' AND e.finished_at IS NULL AND e.stop_requested=0",
                (question_id,),
            ).fetchone()
            if not question:
                raise ValueError("Question is no longer pending")
            if question["kind"] == "item/tool/requestUserInput":
                required = {x["id"] for x in json.loads(question["request"])["questions"]}
                if set(body.answers) != required or not all(
                    isinstance(x, str) and x.strip() and len(x) <= 10000 for x in body.answers.values()
                ):
                    raise ValueError("Provide an answer to each question")
            elif set(body.answers) != {"approve"} or not isinstance(body.answers["approve"], bool):
                raise ValueError("Choose approve or decline for the exact action")
            conn.execute(
                "UPDATE questions SET answer=?,status='answered' WHERE id=?", (json.dumps(body.answers), question_id)
            )
            db.event(conn, "question.answered", {"question_id": question_id}, execution_id=question["execution_id"])
        return {"result": "accepted"}

    # Autopilot: read the locks, the one setup command, the soft on/off switch, goals. There is deliberately no route
    # that sets a lock: both come from scripts/autopilot_setup.sh, which the owner runs with sudo on this machine.
    autopilot_only = [Depends(require_owner), Depends(unrestricted)]
    goals = scheduler.autopilot.goals

    def autopilot_view():
        return {"status": autopilot_locks.status(), **autopilot.setup_view(settings, autopilot_locks, db),
                "goals": goals.list()}

    def configured():
        if not autopilot_locks.config():
            raise ValueError("Autopilot is not set up on this machine: run the setup command in Settings > Autopilot "
                             f"(it adds {autopilot.ENV}={autopilot.ENV_VALUE} to {settings.env_file})")

    @app.get("/api/autopilot", dependencies=autopilot_only)
    def autopilot_status():
        return autopilot_view()

    @app.get("/api/autopilot/docs", dependencies=autopilot_only)
    def autopilot_docs():  # Settings > Autopilot "Details": docs/AUTOPILOT.md, read on demand
        return Response((CODE_ROOT / "docs" / "AUTOPILOT.md").read_text(), media_type="text/plain; charset=utf-8")

    @app.post("/api/autopilot/switch", dependencies=autopilot_only)
    def autopilot_switch(body: AutopilotSwitch):
        if body.on and autopilot_locks.level() != "full":
            raise ValueError("Autopilot is not set up on this machine: run the setup command in Settings > Autopilot")
        if autonomy_level.available()[0]:
            autonomy_level.set_full(body.on)  # the same switch as Autonomy: Full
        else:
            db.set_setting(autopilot.PAUSED, not body.on)
        return autopilot_view()

    @app.post("/api/autonomy", dependencies=autopilot_only)
    def autonomy_set(body: AutopilotSwitch):  # the owner's switch; off also kills running shell commands
        return autonomy_switch.set(body.on)

    @app.post("/api/autopilot/goals", dependencies=autopilot_only)
    def autopilot_goal_create(body: GoalBody):
        configured()
        return goals.create(body.project_id, body.title, body.description, body.done_when, body.daily_budget,
                            body.deadline)

    @app.post("/api/autopilot/goals/{goal_id}/images", dependencies=autopilot_only)
    async def autopilot_goal_image(goal_id: str, request: Request, name: str = Query("image", max_length=200)):
        configured()
        data = b""
        async for chunk in request.stream():
            data += chunk
            if len(data) > autopilot.IMAGE_BYTES:
                raise ValueError("A reference image must be at most 8 MB")
        return await asyncio.to_thread(goals.add_image, goal_id, name, data)

    @app.post("/api/autopilot/goals/{goal_id}/{op}", dependencies=autopilot_only)
    def autopilot_goal_control(goal_id: str, op: Literal["pause", "resume", "stop"]):
        return goals.control(goal_id, op)

    @app.get("/api/autopilot/goals/{goal_id}/journal", dependencies=autopilot_only)
    def autopilot_journal(goal_id: str, limit: int = Query(20, ge=1, le=200)):
        return {"goal": goals.view(goal_id), "journal": goals.journal(goal_id, limit)}

    @app.get("/api/settings", dependencies=[Depends(require_owner)])
    def get_settings():
        from .model_settings import active
        from .isolation import status as worker_isolation
        owner = None if restricted else db.one("SELECT username FROM owner")
        return {"global_instructions": db.setting("global_instructions", ""),
                "username": owner["username"] if owner else None,
                "model_provider": active(db), "worker_isolation": worker_isolation()}

    static = Path(__file__).parent / "static"
    # Pin content and URLs to this process/release; never cache mutable aliases.
    assets = {}
    pages = {name: (static / name).read_text() for name in ("index.html", "usage-dashboard.html", "share.html")}
    for path in static.rglob("*"):
        if path.suffix not in {".js", ".css"}:
            continue
        name = path.relative_to(static).as_posix()
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        assets[(digest, name)] = content
        for page, html in pages.items():
            pages[page] = html.replace(f'"/static/{name}"', f'"/static/assets/{digest}/{name}"')
    asset_build = hashlib.sha256("\n".join(sorted(f"{name}:{digest}" for digest, name in assets)).encode()).hexdigest()[:16]
    index_html = pages["index.html"].replace("<head>", f'<head><meta name="asset-build" content="{asset_build}">', 1)

    pwa.register(app, settings, static, pages, assets)

    @app.get("/static/assets/{digest}/{name:path}")
    def versioned_asset(digest: str, name: str):
        content = assets.get((digest, name))
        if content is None:
            raise HTTPException(404, "Unknown asset version")
        return Response(content, media_type="text/css" if name.endswith(".css") else "text/javascript",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

    app.mount("/static", StaticFiles(directory=static), name="static")
    return app
