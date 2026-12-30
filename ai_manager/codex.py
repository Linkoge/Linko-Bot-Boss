"""JSON-RPC stdio transport. Only processes created here are supervised."""

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import signal
import time
import tomllib
from pathlib import Path

from . import safe_env, scratch
from .config import Settings, provider_binary
from .tool_content import ImageResult
from .usage_base import context_band
from .usage_summary import counts
from .usage_transport import UsageTransport

_RULES_SOURCE = (Path(__file__).resolve().parents[1] / "RULES.md").read_text()
_MANAGER_START, _MANAGER_END = "<!-- manager-only:start -->", "<!-- manager-only:end -->"
_WORKER_START, _WORKER_END = "<!-- worker-only:start -->", "<!-- worker-only:end -->"
RULES = re.sub(re.escape(_WORKER_START) + r".*?" + re.escape(_WORKER_END), "",
               _RULES_SOURCE, flags=re.S).replace(_MANAGER_START, "").replace(_MANAGER_END, "")
WORKER_RULES = re.sub(re.escape(_MANAGER_START) + r".*?" + re.escape(_MANAGER_END), "",
                      _RULES_SOURCE, flags=re.S).replace(_WORKER_START, "").replace(_WORKER_END, "")
# Keep the owner-facing guide and manager advice in one place; omit the rest of the README from the prompt.
_GUIDE_HEADING = "## Architecture design principles\n"
ARCHITECTURE_GUIDE = (_GUIDE_HEADING + (
    (Path(__file__).resolve().parents[1] / "README.md").read_text()
    .split(_GUIDE_HEADING, 1)[1].split("\n## ", 1)[0]
)).strip()


TOOL_HANDLER_WAIT = 5  # seconds a tool call waits for its thread's handler


class CodexError(RuntimeError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


class TurnUsage:
    """Keep native thread totals, and sum distinct request reports for this execution."""

    def __init__(self):
        self.seen = set()
        self.turn = {}
        self.requests = {}  # by model and prompt size, as claude_host.request_details: a sum hides how large each one was

    def record(self, usage):
        if usage.get("final"):  # the provider's authoritative total for this run replaces the running sum
            self.turn = {k: v for k, v in usage.get("last", {}).items() if isinstance(v, int)}
            self.seen.add(json.dumps(usage.get("total", {}), sort_keys=True))
            return {**usage, "turn": self.turn.copy(), "usageReports": len(self.seen)}
        signature = json.dumps(usage.get("total", {}), sort_keys=True)
        if signature not in self.seen:
            self.seen.add(signature)
            for key, value in usage.get("last", {}).items():
                if isinstance(value, int):
                    self.turn[key] = self.turn.get(key, 0) + value
            if usage.get("accountingModel") and not usage.get("runCumulative") and (last := counts(usage.get("last"))):
                found = self.requests.setdefault(usage["accountingModel"], {}).setdefault(str(context_band(sum(last[:3]))), [0] * 6)
                found[:] = [a + b for a, b in zip(found, (*last[:3], 0, 0, last[3]))]
        return {**({"requests": self.requests} if self.requests else {}), **usage, "turn": self.turn.copy(), "usageReports": len(self.seen)}


def process_start(pid: int) -> str | None:
    try:
        # comm can contain spaces and parentheses; starttime is field 22.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else None
    except (OSError, IndexError):
        return None


def safe_config(native=False) -> dict:
    config = {
        "features.shell_tool": False,
        "features.unified_exec": False,
        "features.shell_snapshot": False,
        "features.code_mode": False,
        "features.multi_agent": False,
        "features.apps": False,
        "features.plugins": False,
        "features.apply_patch_freeform": False,
        "web_search": "disabled",
        "forced_login_method": "chatgpt",
        "model_auto_compact_token_limit": 100000,
    }
    if native:
        return {
            "forced_login_method": "chatgpt",
            "features.shell_tool": True,
            "features.unified_exec": True,
            "features.apply_patch_freeform": True,
            "approvals_reviewer": "user",
        }
    # Read server names only; never expose loaded config or credentials.
    path = Path.home() / ".codex" / "config.toml"
    try:
        existing = tomllib.loads(path.read_text())
        for name in existing.get("mcp_servers", {}):
            config[f"mcp_servers.{json.dumps(name)}.enabled"] = False
    except (OSError, ValueError):
        pass
    return config


class AppServer:
    provider = "codex"
    account_required = "chatgpt"
    canonical_dynamic_tools = True

    def command(self):
        args = [self.settings.codex_bin if self.isolation else self.local_binary(), "app-server", "--listen", "stdio://"]
        for key, value in self.config.items():
            args += ["-c", f"{key}={json.dumps(value)}"]
        # Isolated worker: the whole App Server (and every command it runs) belongs to the worker user.
        return self.isolation.wrap("codex", args[1:], self.worker_tag) if self.isolation else args

    def isolate(self, isolation, tag):
        """Run this worker's provider processes as the unprivileged worker user (ai_manager/isolation.py)."""
        self.isolation, self.worker_tag = isolation, tag

    def __init__(self, settings: Settings, native=False):
        self.settings = settings
        self.process = None
        self.process_identity = None
        self.pending = {}
        self.queues = {}
        self.usage_transport = UsageTransport(getattr(settings, "data_dir", None), self.provider)
        self.usage_requests = {}
        self.serial = 0
        self.reader = None
        self.stderr_reader = None
        self.start_lock = asyncio.Lock()
        self.startup_failure = None
        self.initializing = False
        self.write_lock = asyncio.Lock()
        self.native = native
        self.config = safe_config(native)
        self.question_handlers = {}
        self.catalog = []
        self.catalog_at = 0.0
        self.catalog_retry_at = 0.0
        self.catalog_error = ""
        self.account_type = None
        self.tool_handlers = {}
        # Set by ProviderServer: queues are shared across providers, so a dying process may only signal its own threads.
        self.owns_thread = None
        self.tool_jobs = set()
        self.rate_limits = {}
        self.isolation, self.worker_tag = None, None

    def environment(self):
        """A worker (native) process never inherits API tokens or keys (RULES.md rule 18, safe_env.scrub); a manager process
        never the administration keys. Claude's host (claude_host.py) starts with this too and passes it on."""
        base = safe_env.scrub() if self.native else safe_env.without_admin_keys()
        run = getattr(self, "scratch", None)
        # The run's tag proves which processes belong to it when it is stopped (stops.py); an isolated worker gets the same.
        return {**base, **scratch.env(run), **({"LINKO_WORKER_TAG": run} if run and self.native else {})}

    def unavailable(self, message, info="launchFailed"):
        self.catalog_error = message
        self.catalog.clear()
        self.catalog_at = 0.0
        return CodexError(message, {"codexErrorInfo": info})

    def local_binary(self):
        configured = getattr(self.settings, self.provider + "_bin")
        binary = provider_binary(self.provider, configured, Path.home(), os.environ.get("PATH", os.defpath))
        if not binary:
            raise self.executable_error(configured)
        return binary

    def executable_error(self, binary):
        name = self.provider.title()
        key = f"AI_MANAGER_{self.provider.upper()}"
        if binary == "off":
            return self.unavailable(f"{name} is disabled. Remove {key}=off from this instance's service configuration "
                                    "and restart to enable it.")
        plain_path = Path(binary).is_absolute() and re.fullmatch(r"[/\w.+-]+", binary)
        location = binary if binary == self.provider or plain_path else "the configured executable"
        fix = ("restore the worker executable or run scripts/install_worker_user.py install with --codex"
               if self.isolation else f"restore it or set {key} to a stable executable for the instance user")
        return self.unavailable(f"{name} unavailable: cannot execute {location}. Check the runtime and {fix}.")

    def login_error(self):
        if self.provider == "claude":
            fix = "A Claude login is required. Run claude auth login as the instance user."
        else:
            user = "isolated worker user" if self.isolation else "instance user"
            fix = f"A Codex ChatGPT login is required. Run codex login as the {user}. API-key providers are disabled."
        return self.unavailable(fix, "unauthorized")

    async def start(self):
        async with self.start_lock:
            if self.process and self.process.returncode is None and self.reader and not self.reader.done():
                await self.refresh_catalog()
                return
            await self.close()
            self.catalog_error = ""
            if getattr(self.settings, self.provider + "_bin") == "off":
                raise self.executable_error("off")
            args = self.command()
            codex = self.account_required == "chatgpt"
            isolated_binary = getattr(self.isolation, "codex_bin", None)
            if codex and isolated_binary and os.path.isabs(isolated_binary):
                try:
                    os.stat(isolated_binary)
                except (FileNotFoundError, NotADirectoryError):
                    raise self.executable_error(isolated_binary) from None
                except OSError:
                    pass  # The isolated user may have access to paths the service user cannot see.
            try:
                self.process = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self.environment(),
                    start_new_session=True,
                    limit=8 * 1024 * 1024,
                )
            except OSError as error:
                if codex and not self.isolation and error.errno in (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.ENOEXEC):
                    raise self.executable_error(args[0]) from None
                raise
            self.process_identity = process_start(self.process.pid)
            self.startup_failure = None
            self.initializing = True
            self.stderr_reader = asyncio.create_task(self._drain(self.process.stderr))
            self.reader = asyncio.create_task(self._read(self.process))
            try:
                await self.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "linko_bot_manager", "title": "Linko Bot Boss", "version": "0.1.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                await self.send({"method": "initialized", "params": {}})
                account = await self.read_account()
                self.account_type = (account.get("account") or {}).get("type")
                if self.account_type != self.account_required:
                    raise self.login_error()
                await self.refresh_catalog(force=True)
            except BaseException as error:
                await self.close()
                if isinstance(error, Exception) and not self.catalog_error:
                    if self.startup_failure and self.startup_failure[0] == "unauthorized":
                        self.login_error()  # Store the Settings hint and preserve the process error below.
                    else:
                        name = self.provider.title()
                        self.unavailable(f"{name} could not start. Check the CLI and its dependencies as the "
                                         "service user, then retry.")
                raise
            finally:
                self.initializing = False

    async def read_account(self):
        return await self.request("account/read", {"refreshToken": False})

    async def account_identity(self):
        """Whose allowance this runtime reads: a digest, '' when signed out, None when that cannot be told."""
        found = await self.request("account/read", {"refreshToken": False}, timeout=10)
        if "account" not in found:
            return None
        account = found["account"]
        if not account:
            return ""
        if not (account.get("email") or account.get("orgId")):
            return None
        parts = [self.provider, *(account.get(k) for k in ("email", "orgId", "workspaceName", "planType"))]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    async def refresh_catalog(self, force=False):
        """Metadata only; atomic complete snapshots and bounded stale-cache use."""
        now = time.time()
        if not force and now < max(self.catalog_at + 3600, self.catalog_retry_at):
            if not self.catalog or now - self.catalog_at > 86400:
                raise ValueError('Provider model catalog is unavailable or too stale; retry later')
            return
        try:
            catalog, cursor, seen = [], None, set()
            while True:
                page = await self.request('model/list', {'limit': 100, 'cursor': cursor})
                catalog.extend(m for m in page['data'] if not m.get('hidden'))
                cursor = page.get('nextCursor')
                if not cursor:
                    break
                if cursor in seen:
                    raise ValueError('Provider catalog pagination repeated')
                seen.add(cursor)
            if not catalog:
                raise ValueError('Provider model catalog is empty')
            self.catalog, self.catalog_at, self.catalog_retry_at, self.catalog_error = catalog, now, 0.0, ''
        except Exception:
            self.catalog_retry_at, self.catalog_error = now + 300, 'Provider catalog refresh failed'
            if force or not self.catalog or now - self.catalog_at > 86400:
                raise

    async def _drain(self, stream):
        # Match known startup errors and retain only fixed text. Never persist raw stderr.
        tail = b""
        while chunk := await stream.read(8192):
            if not self.initializing:
                continue
            seen = tail + chunk.lower()
            if b"no new privileges" in seen:
                self.startup_failure = ("permissionDenied", "sudo is blocked by NoNewPrivileges")
            elif b"permission denied" in seen and not self.startup_failure:
                self.startup_failure = ("permissionDenied", "the CLI or launcher reported permission denied")
            elif any(marker in seen for marker in (b"not logged in", b"authentication failed", b"401 unauthorized")):
                if not self.startup_failure:
                    self.startup_failure = ("unauthorized", "the provider login is missing or invalid")
            elif any(marker in seen for marker in (b"no such file or directory", b"command not found")):
                if not self.startup_failure:
                    self.startup_failure = ("launchFailed", "the CLI or launcher executable could not be found")
            tail = seen[-128:]

    async def send(self, message):
        async with self.write_lock:
            if not self.process or self.process.returncode is not None:
                raise CodexError("The Codex process is not running", {"codexErrorInfo": "transportLost"})
            self.process.stdin.write((json.dumps(message) + "\n").encode())
            await self.process.stdin.drain()

    async def request(self, method, params, timeout=30):
        self.serial += 1
        request_id = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        if method == "turn/start":
            try:
                self.usage_requests[request_id] = self.usage_transport.start(params)
                if self.provider == "claude" and self.usage_requests[request_id].diagnostics:
                    params = {**params, "_tokenDiagnostics": True}
            except (OSError, ValueError, KeyError, TypeError):
                logging.getLogger(__name__).warning("Local usage counter could not start a turn")
        try:
            await self.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(request_id, None)
            self.usage_requests.pop(request_id, None)

    async def _read(self, process):
        try:
            while True:
                try:
                    line = await process.stdout.readline()
                except ValueError:
                    # A line over the stream limit (e.g. a huge thread/read) is dropped, not fatal: the process is
                    # alive and every in-flight turn would otherwise be reported as "stopped unexpectedly".
                    self.dropped_lines = getattr(self, "dropped_lines", 0) + 1
                    continue
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    self.dropped_lines = getattr(self, "dropped_lines", 0) + 1
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    params = message.get("params", {})
                    queue = self.queues.get(params.get("threadId"))
                    if queue is not None:
                        queue.put_nowait({"method": message["method"], "params": params})
                    if message["method"] == "item/tool/call":
                        job = asyncio.create_task(self._tool_call(message))
                        self.tool_jobs.add(job)
                        job.add_done_callback(self.tool_jobs.discard)
                        continue
                    job = asyncio.create_task(self._interaction(message))
                    self.tool_jobs.add(job)
                    job.add_done_callback(self.tool_jobs.discard)
                    continue
                if "id" in message:
                    future = self.pending.get(message["id"])
                    if future and not future.done():
                        if "error" in message:
                            future.set_exception(
                                CodexError(str(message["error"].get("message", "RPC failed")), message["error"])
                            )
                        else:
                            result = message.get("result", {})
                            if isinstance(result, dict) and (observation := self.usage_requests.get(message["id"])):
                                observation.turn_id = (result.get("turn") or {}).get("id")
                            future.set_result(result)
                else:
                    params = message.get("params", {})
                    if message.get("method") == "account/rateLimits/updated":
                        self.rate_limits = params
                        if listener := getattr(self, "usage_listener", None):
                            listener(params)
                    if message.get("method") == "account/updated":
                        self.rate_limits = {}
                        self.catalog_at, self.catalog_retry_at = 0.0, 0.0
                        if invalidate := getattr(self, "usage_invalidate", None):
                            invalidate()
                    diagnostics = params.pop("_tokenDiagnostics", None)
                    if message.get("method") in {"turn/started", "turn/completed", "model/rerouted",
                                                  "thread/tokenUsage/updated", "usage/attemptFinished"}:
                        try:
                            self.usage_transport.observe(message["method"], params, diagnostics)
                        except (OSError, ValueError, KeyError, TypeError):
                            logging.getLogger(__name__).warning("Local usage observation could not be recorded")
                    thread_id = params.get("threadId") or params.get("thread_id")
                    if thread_id in self.queues:
                        self.queues[thread_id].put_nowait(message)
        except Exception as error:
            reason = type(error).__name__
        else:
            reason = "connection closed"
        self.usage_transport.reset()
        if self.initializing:
            try:
                await asyncio.wait_for(process.wait(), 1)
            except TimeoutError:
                pass
            if self.stderr_reader and self.stderr_reader.done():
                await asyncio.gather(self.stderr_reader, return_exceptions=True)
        provider = "Claude" if self.account_required == "claude" else "Codex"
        message = f"The {provider} process stopped unexpectedly ({reason})"
        details = {"codexErrorInfo": "transportLost"}
        exit_status = getattr(process, "returncode", None)
        if exit_status is not None:
            details["exitStatus"] = exit_status
            message += f"; exit status {exit_status}"
        if self.initializing and self.startup_failure:
            code, diagnostic = self.startup_failure
            details["codexErrorInfo"] = code
            message += f"; {diagnostic}"
        elif self.initializing and self.native:
            details["codexErrorInfo"] = "launchFailed"
        for future in list(self.pending.values()):
            if not future.done():
                future.set_exception(CodexError(message, details))
        for thread_id, queue in list(self.queues.items()):
            # Another provider's turn is unaffected (an idle Codex that fails its login check on every start
            # used to break each running Claude manager turn here).
            if self.owns_thread is None or self.owns_thread(thread_id):
                queue.put_nowait({"method": "transport/lost", "params": {"reason": reason}})

    def route(self, model=None, effort=None):
        candidate = (
            next((m for m in self.catalog if m["model"] == model and not m.get("hidden")), None)
            if model
            else next((m for m in self.catalog if m.get("isDefault")), self.catalog[0] if self.catalog else None)
        )
        if not candidate:
            raise ValueError(self.catalog_error or "Model is not in the installed Codex catalog")
        efforts = [e["reasoningEffort"] for e in candidate["supportedReasoningEfforts"]]
        effort = effort or candidate["defaultReasoningEffort"]
        if effort not in efforts:
            raise ValueError(f"Reasoning effort {effort} is not supported by {candidate['model']}")
        return {"model": candidate["model"], "effort": effort}

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        await self.start()
        params = {
            "cwd": str(cwd),
            "model": model,
            "modelProvider": "openai",
            "sandbox": "danger-full-access" if self.native else "read-only",
            "approvalPolicy": "on-request" if self.native else "never",
            "approvalsReviewer": "user",
            "developerInstructions": instructions,
            "config": self.config,
        }
        if thread_id:
            result = await self.request("thread/resume", {**params, "threadId": thread_id, "excludeTurns": True})
        else:
            if self.canonical_dynamic_tools and dynamic_tools is not None:
                # Codex requires one format per request. Copy the specs to preserve manager thread fingerprints.
                dynamic_tools = [{"type": "function", **tool} for tool in dynamic_tools]
            result = await self.request("thread/start", {**params, "ephemeral": False, "dynamicTools": dynamic_tools})
        actual_thread = result["thread"]["id"]
        self.usage_transport.routes[actual_thread] = (model, result.get("model"))
        return actual_thread

    async def _tool_call(self, message):
        params = message.get("params", {})
        transport = getattr(self, "usage_transport", None)
        diagnostics = transport.tool_diagnostics(params) if transport else None
        handler = self.tool_handlers.get(params.get("threadId"))
        # During startup/recovery the runner registers its handler just after the thread is loaded: wait briefly.
        for _ in range(0 if handler else TOOL_HANDLER_WAIT * 10):
            await asyncio.sleep(0.1)
            handler = self.tool_handlers.get(params.get("threadId"))
            if handler:
                break
        try:
            if not handler:
                raise ValueError("No enabled capabilities for this thread")
            content = await handler(params)
            response = {"success": True, "contentItems": (content.content_items() if isinstance(content, ImageResult)
                        else [{"type": "inputText", "text": json.dumps(content)}])}
        except Exception as error:
            response = {"success": False, "contentItems": [{"type": "inputText", "text": str(error)[:2000]}]}
        if diagnostics:
            diagnostics.tool_reply(response["contentItems"])
        await self.send({"id": message["id"], "result": response})

    async def _interaction(self, message):
        params = message.get("params", {})
        handler = self.question_handlers.get(params.get("threadId"))
        try:
            if not handler or message["method"] not in {
                "item/tool/requestUserInput",
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
            }:
                raise ValueError("Unsupported Codex request")
            result = await handler(message["method"], params)
            await self.send({"id": message["id"], "result": result})
        except Exception as error:
            await self.send({"id": message["id"], "error": {"code": -32601, "message": str(error)[:1000]}})

    async def interrupt(self, thread_id, turn_id):
        return await self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    def terminate(self):
        """Immediately interrupt this instance's owned process group, retaining disk state."""
        if not self.process or not self.process_identity:
            return
        current = process_start(self.process.pid)
        if current and current != self.process_identity:
            return
        self._signal(signal.SIGKILL, wait=False)

    def _signal(self, sig, wait=True):
        """Signal the dedicated process group; an isolated worker's processes belong to another user, so they are
        signalled by run tag through the fixed launcher."""
        try:
            os.killpg(self.process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        if self.isolation:
            self.isolation.signal(self.worker_tag, sig, wait)

    async def _signal_async(self, sig):
        if self.isolation:
            await asyncio.to_thread(self._signal, sig)  # waits for the launcher's kill helper
        else:
            self._signal(sig)

    async def close(self):
        for job in list(self.tool_jobs):
            job.cancel()
        await asyncio.gather(*list(self.tool_jobs), return_exceptions=True)
        if self.process and self.process_identity:
            current = process_start(self.process.pid)
            if current and current != self.process_identity:
                return  # Never signal a recycled PID's unrelated group.
        if self.process and self.process.returncode is None:
            # Terminate only the dedicated process group this instance created.
            await self._signal_async(signal.SIGTERM)
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                await self._signal_async(signal.SIGKILL)
                await self.process.wait()
        if self.process and self.process.returncode is not None:
            # The parent can exit before its command children. Clear the dedicated
            # group before the caller releases the project claim, even after EOF.
            await self._signal_async(signal.SIGKILL)
        if self.reader and self.reader is not asyncio.current_task():
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.stderr_reader:
            await asyncio.gather(self.stderr_reader, return_exceptions=True)


RESTRICTED_NOTE = """
This is a restricted work instance with exactly one fixed project: its folder is the only place you work in. There is no
All Projects view, no project add/remove, no deploy, deployment_status, save_deploy_setup, emergency_repair or
repair_status (ignore every earlier mention of them; the application rejects them), and the application's own code is
not editable here. Passing work only merges into the project's main branch. Documents, forms, essays, email drafts and
browsing are normal work here.
"""
# The manager prompt lives in harnesses/zero/prompt.md (the one manager harness, Zero; ai_manager/harness.py).
from .harness import builtin  # noqa: E402 -- needs RULES, ARCHITECTURE_GUIDE and RESTRICTED_NOTE above

MANAGER_INSTRUCTIONS = builtin("zero").instructions()
RESTRICTED_INSTRUCTIONS = builtin("zero").instructions(restricted=True)
