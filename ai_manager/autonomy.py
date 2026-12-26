"""The autonomy switch: a local, owner-only privilege switch for the manager (and workers). README "Autonomy".

Off (the default): nothing changes; the manager has only manager_action.
On, the grant depends on this machine, decided once at server startup from env and host, never from chat or DB:
- full ("Full control"): AI_MANAGER_MACHINE_ROLE is set and not main, the Autopilot config lock
  (AI_MANAGER_AUTOPILOT=full) is set and the owner's sudo rule works (autopilot.Locks, the same checks Autopilot uses).
  The manager gets machine_shell (bash as the worker user, timeout, capped output, every command logged) and file tools
  (list, find, read, write, view image) that run as that user; workers get a prompt grant to work outside their
  workspace and use the network (they already run with full sandbox access as the worker user); still no push/deploy.
- read ("Read-only on Main"): every other machine (unset role counts as Main). No shell ever: list, find, read and
  view image in-process behind a hard denylist (deny(), checked as written and after resolving symlinks), plus a fixed
  allowlist of read-only commands (machine_command) whose arguments are validated, never executed.
In the harness menu it is a sub-option of the one Autonomy select: on a full-grant machine it shows (and works) only
while Autonomy is Full (autonomy_level.py; choosing Full turns it on, leaving Full turns it off); on Main it stays the
same read-only switch as before. Turning it off kills every running shell command at once; the tools disappear from the next turn and every call
re-checks the switch, so a call made mid-turn is refused. Full control is never on where the root cloud approver is
installed (a shell with this user's rights could approve a change there). Tools are separate dynamic tools: MANAGER_TOOL is unchanged.
"""
import asyncio
import fnmatch
import json
import os
import pwd
import re
import signal
import subprocess
import time
from pathlib import Path

from . import autonomy_fs, cloud_approvals, sensitive
from .cards import UNCLEAR
from .push_diagnosis import PEM_BLOCK, SECRET_PATTERNS, redact
from .safe_env import without_admin_keys
from .tool_content import ImageResult

SETTING = "autonomy"  # local DB, never synced (instance_sync.KEYS does not list it)
FULL, READ = "full", "read"
LABELS = {FULL: "Full control", READ: "Read-only on Main"}
ROLE_ENV = "AI_MANAGER_MACHINE_ROLE"
SHELL_DEFAULT, SHELL_MAX = 120, 600
HEAD, TAIL = 24 * 1024, 8 * 1024  # bytes of shell output kept (head and tail)
COMMAND_SECONDS = 30
WORKER_GRANT = ("Autonomy is on on this dedicated machine: you may work outside your workspace (anywhere the worker "
                "user and its sudo rule reach) and use the network. Still never push, merge or deploy: the "
                "application does that.")

# Hard denylist for the read-only grant. Path parts (any depth), base-name globs and whole trees.
DENY_PARTS = {".ssh", ".gnupg", "keyrings", ".password-store", ".aws", ".kube", ".docker", "gcloud", "secrets",
              ".data", ".mozilla", "firefox", "google-chrome", "chromium", "bravesoftware", "microsoft-edge",
              "vivaldi", "opera", ".pki"}
DENY_NAMES = ("*.env", ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.p12",
              "*.pfx", "*.kdbx", ".netrc", ".pgpass", ".git-credentials", "credentials*", "*secret*", "*.sqlite",
              "*.sqlite3", "*.sqlite3-*", "*.db", "*.db-*")
DENY_TREES = ("/proc", "/sys", "/root", "/etc/shadow", "/etc/gshadow", "/etc/sudoers", "/etc/sudoers.d")
RISKY_GIT = re.compile(r"^(filter\..*\.(clean|smudge|process)|diff\..*\.(textconv|command)|core\.fsmonitor|"
                       r"diff\.external|core\.sshcommand|core\.pager|include\.path|includeif\..*)$", re.I)
UNIT = re.compile(r"^[A-Za-z0-9@._:-]{1,200}$")
COMMANDS = ("git_status", "git_log", "git_diff", "df", "ls", "file", "systemctl_status", "journalctl_tail")


def machine_grant(settings, locks, env=None):
    """full only when all three hold (role set and not main, config lock, sudo rule); read elsewhere; None on an
    instance. The sudo probe runs only when the first two already hold."""
    env = os.environ if env is None else env
    if settings.restricted:
        return None
    role = env.get(ROLE_ENV, "").strip().lower()
    return FULL if role and role != "main" and locks.config() and locks.os_lock() else READ


def make_deny(settings):
    specials = []
    for path in (settings.env_file, settings.data_dir, getattr(settings, "onboarding_config", None)):
        if path:
            specials += {os.path.abspath(os.path.expanduser(str(path))), os.path.realpath(os.path.expanduser(str(path)))}
    trees = [*DENY_TREES, *specials]

    def deny(path):
        path = os.path.normpath(path)
        for tree in trees:
            if path == tree or path.startswith(tree.rstrip("/") + "/"):
                return f"{path} is private"
        parts = [p.lower() for p in path.split("/") if p]
        for part in parts:
            if part in DENY_PARTS:
                return f"{part} is private"
            if any(fnmatch.fnmatch(part, pattern) for pattern in DENY_NAMES):
                return f"{part} looks like a secret or database"
        return None
    return deny


def secret_shaped(text):
    return bool(PEM_BLOCK.search(text)) or any(p.search(text) for _, p in SECRET_PATTERNS)


# Shell ----------------------------------------------------------------------------------------------------------------

def descendants(root, proc=Path("/proc")):
    children = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    found, queue = [], [root]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def service_env():
    """The server's environment with HOME and USER of the account it runs as (so `~` is the owner's home)."""
    try:
        entry = pwd.getpwuid(os.getuid())
        return {**without_admin_keys(), "HOME": entry.pw_dir, "USER": entry.pw_name, "LOGNAME": entry.pw_name}
    except KeyError:
        return without_admin_keys()


class Shell:
    """bash commands as the service user (the owner's own account), with HOME set to that user's home."""

    def __init__(self):
        self.running = {}  # id -> (process, state dict)

    def _kill(self, process):
        pids = descendants(process.pid)
        for target in (lambda: os.killpg(process.pid, signal.SIGKILL), *(
                (lambda pid=pid: os.kill(pid, signal.SIGKILL)) for pid in [*pids, process.pid])):
            try:
                target()
            except (OSError, ProcessLookupError):
                pass

    def kill_all(self):
        killed = 0
        for process, state in list(self.running.values()):
            state["killed"] = True
            self._kill(process)
            killed += 1
        return killed

    async def run(self, command, timeout=SHELL_DEFAULT, cwd=None):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command is required")
        timeout = SHELL_DEFAULT if timeout in (None, "") else int(timeout)
        if not 1 <= timeout <= SHELL_MAX:
            raise ValueError(f"timeout must be 1..{SHELL_MAX} seconds")
        script = f"cd -- {json.dumps(str(cwd))} && {command}" if cwd else command
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            "/bin/bash", "-c", script, stdin=asyncio.subprocess.DEVNULL, env=service_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True, cwd="/")
        state, key = {"killed": False}, object()
        self.running[key] = (process, state)
        head, tail, total = bytearray(), bytearray(), 0

        async def pump():
            nonlocal tail, total
            while chunk := await process.stdout.read(65536):
                total += len(chunk)
                room = HEAD - len(head)
                head.extend(chunk[:room])
                if len(chunk) > room:
                    tail = (tail + chunk[room:])[-TAIL:]
        reader = asyncio.create_task(pump())
        timed_out = False
        try:
            await asyncio.wait_for(process.wait(), timeout)
        except asyncio.TimeoutError:
            timed_out = True
            self._kill(process)
            await process.wait()
        finally:
            self.running.pop(key, None)
        try:
            await asyncio.wait_for(reader, 5)  # a backgrounded child may hold the pipe; never wait on it for long
        except asyncio.TimeoutError:
            reader.cancel()
        output = head.decode("utf-8", "replace")
        if total > HEAD:
            output += f"\n[... {total - HEAD - len(tail)} bytes omitted ...]\n" + bytes(tail).decode("utf-8", "replace")
        status = "killed" if state["killed"] else "timeout" if timed_out else "exited"
        return {"command": command, "cwd": cwd, "status": status, "exit_code": process.returncode,
                "seconds": round(time.monotonic() - started, 2), "output": output, "output_bytes": total}


# Read-only commands (Main) --------------------------------------------------------------------------------------------

def readonly_argv(name, args, deny):
    """argv for one allowlisted read-only command, or ValueError. Paths go through deny; nothing is ever executed."""
    def path(key="path", directory=False):
        value = autonomy_fs.check(autonomy_fs.absolute(args.get(key) or ""), deny)
        if directory and not os.path.isdir(value):
            raise ValueError(f"{value} is not a directory")
        return value

    def lines(default=50, high=500):
        value = int(args.get("lines") or default)
        if not 1 <= value <= high:
            raise ValueError(f"lines must be 1..{high}")
        return str(value)

    def unit():
        value = args.get("unit") or ""
        if not UNIT.match(value) or value.startswith("-"):
            raise ValueError("unit must be a plain systemd unit name")
        return value
    scope = ["--user"] if args.get("user") else []
    if name in ("git_status", "git_log", "git_diff"):
        repo = path(directory=True)
        base = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", repo]
        sub = {"git_status": ["status", "--short", "--branch"],
               "git_log": ["log", "--no-decorate", "--oneline", "-n", lines(20, 200)],
               "git_diff": ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat", "--patch",
                            *(["--cached"] if args.get("staged") else [])]}[name]
        return base + sub, repo
    if name == "df":
        return ["df", "-h"], None
    if name == "ls":
        return ["ls", "-la", "--", path()], None
    if name == "file":
        return ["file", "-b", "--", path()], None
    if name == "systemctl_status":
        return ["systemctl", *scope, "status", "--no-pager", "--lines", lines(20, 200), "--", unit()], None
    if name == "journalctl_tail":
        return ["journalctl", *scope, "--no-pager", "-n", lines(50, 500), "-u", unit()], None
    raise ValueError(f"unknown command; allowed: {', '.join(COMMANDS)}")


GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_PAGER": "cat"}


def run_readonly(name, args, deny):
    argv, repo = readonly_argv(name, args, deny)
    env = {**without_admin_keys(), **GIT_ENV, "SYSTEMD_PAGER": "", "PAGER": "cat", "LC_ALL": "C"}
    env.pop("GIT_EXTERNAL_DIFF", None)
    if repo:  # a repository config that names a program would make git run it: refuse those repositories
        gitdir = subprocess.run(["git", "-C", repo, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True,
                                timeout=COMMAND_SECONDS, env=env, stdin=subprocess.DEVNULL)
        if gitdir.returncode:
            raise ValueError(f"{repo} is not a Git repository")
        names = subprocess.run(["git", "config", "--file", os.path.join(gitdir.stdout.strip(), "config"), "--name-only",
                                "--list"], capture_output=True, text=True, timeout=COMMAND_SECONDS, env=env,
                               stdin=subprocess.DEVNULL).stdout.split()
        if risky := [n for n in names if RISKY_GIT.match(n)]:
            raise PermissionError(f"blocked: the repository config runs programs ({', '.join(risky[:3])})")
    try:
        done = subprocess.run(argv, capture_output=True, timeout=COMMAND_SECONDS, env=env, stdin=subprocess.DEVNULL)
        code, raw = done.returncode, done.stdout + done.stderr
    except subprocess.TimeoutExpired as error:
        code, raw = None, (error.stdout or b"") + b"\n[timed out]"
    except FileNotFoundError:
        raise ValueError(f"{argv[0]} is not installed") from None
    text = raw[:HEAD].decode("utf-8", "replace") + ("\n[... output cut ...]" if len(raw) > HEAD else "")
    return {"command": name, "argv": argv, "exit_code": code, "output": redact(text, generic=False)}


# Tools ----------------------------------------------------------------------------------------------------------------

def _tool(name, description, properties, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                            "additionalProperties": False}}


PATH = {"type": "string", "description": "Absolute path (~ allowed)."}
FILE_TOOLS = {
    "machine_list_dir": _tool("machine_list_dir", "List a directory on this machine (autonomy).",
                              {"path": PATH, "limit": {"type": "integer"}}, ["path"]),
    "machine_find_files": _tool("machine_find_files", "Find files under a directory by glob (on the name, or on the "
                                "relative path when it contains /), newest first (autonomy).",
                                {"path": PATH, "pattern": {"type": "string"}, "limit": {"type": "integer"}},
                                ["path", "pattern"]),
    "machine_read_file": _tool("machine_read_file", "Read a text file (200 KB per call; continue with next_offset).",
                               {"path": PATH, "offset": {"type": "integer"}}, ["path"]),
    "machine_view_image": _tool("machine_view_image", "Look at an image file (PNG, JPEG, GIF, WebP).",
                                {"path": PATH}, ["path"]),
}
WRITE_TOOL = _tool("machine_write_file", "Write (or append to) a text file as the worker user (autonomy, full control).",
                   {"path": PATH, "content": {"type": "string"}, "append": {"type": "boolean"}}, ["path", "content"])
SHELL_TOOL = _tool("machine_shell", f"Run a bash command on this machine as the worker user (autonomy, full control). "
                   f"Timeout {SHELL_DEFAULT} s by default, at most {SHELL_MAX} s; output is capped and every command "
                   f"is logged for the owner. Never push or deploy: the application does that.",
                   {"command": {"type": "string"}, "timeout": {"type": "integer"},
                    "cwd": {"type": "string", "description": "Directory to run in."}}, ["command"])
COMMAND_TOOL = _tool("machine_command", "Run one allowlisted read-only command (no shell): git_status, git_log, git_diff "
                     "(path = repository), df, ls, file (path), systemctl_status, journalctl_tail (unit, lines, user).",
                     {"command": {"type": "string", "enum": list(COMMANDS)}, "path": PATH,
                      "unit": {"type": "string"}, "lines": {"type": "integer"}, "user": {"type": "boolean"},
                      "staged": {"type": "boolean"}}, ["command"])
NAMES = {*FILE_TOOLS, WRITE_TOOL["name"], SHELL_TOOL["name"], COMMAND_TOOL["name"]}


class Autonomy:
    def __init__(self, db, settings, grant):
        self.db, self.settings, self.grant = db, settings, grant
        self.shell = Shell()
        self.deny = make_deny(settings)
        self.level = None  # autonomy_level.Level: full control needs Autonomy Full on this machine

    def full_level(self):
        return self.level is None or self.level.full()

    @classmethod
    def for_machine(cls, db, settings, locks):
        return cls(db, settings, machine_grant(settings, locks))

    def possible(self):
        """Never full control beside the root cloud approver: a shell with this user's rights could approve a change there."""
        return self.grant != FULL or not cloud_approvals.present()

    def on(self):
        return (bool(self.grant) and bool((self.db.setting(SETTING) or {}).get("on"))
                and (self.grant != FULL or self.full_level() and self.possible()))

    def full(self):
        return self.grant == FULL and self.on()

    def state(self):
        return {"on": self.on(), "grant": self.grant, "label": LABELS.get(self.grant, "")}

    def set(self, on):
        if not isinstance(on, bool):
            raise ValueError("on must be true or false")
        if not self.grant:
            raise ValueError("Autonomy is not available on an instance")
        if on and self.grant == FULL and not self.full_level():
            raise ValueError("Machine access with full control is part of Autonomy: Full; choose Full first")
        if on and not self.possible():
            raise ValueError("Machine access with full control is not possible beside the root cloud approver: a shell with "
                             "your user's rights could approve Tailscale and Cloudflare changes itself")
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (SETTING, json.dumps({"on": on, "changed_at": time.time()})))
            self.db.event(conn, "autonomy.changed", {"on": on, "grant": self.grant})
        killed = 0 if on else self.shell.kill_all()  # the kill switch: running commands stop now
        if killed:
            with self.db.transaction() as conn:
                self.db.event(conn, "autonomy.killed", {"commands": killed})
        return self.state()

    def tools(self):
        """The extra manager tools for the next turn: none while off."""
        if not self.on():
            return []
        extra = [SHELL_TOOL, *FILE_TOOLS.values(), WRITE_TOOL] if self.grant == FULL else [*FILE_TOOLS.values(),
                                                                                           COMMAND_TOOL]
        return [json.loads(json.dumps(t)) for t in extra]

    def worker_grant(self):
        return WORKER_GRANT if self.full() else None

    async def _fs(self, op, args):
        deny = self.deny if self.grant == READ else autonomy_fs._never
        reply = await asyncio.to_thread(autonomy_fs.run, op, args, deny)
        if not reply.get("ok"):
            raise ValueError(reply.get("error", f"{op} failed"))
        return reply["result"]

    def _log(self, kind, payload, ctx):
        with self.db.transaction() as conn:
            self.db.event(conn, kind, {**payload, "conversation_id": ctx.get("conversation_id"), "grant": self.grant},
                          ctx.get("project_id"), execution_id=ctx.get("execution_id"))

    async def call(self, name, args, ctx):
        """One autonomy tool call. Re-checks the switch every time (the kill switch works mid-turn)."""
        if isinstance(args, str):
            args = json.loads(args or "{}")
        args = args or {}
        allowed = {t["name"] for t in self.tools()}
        if name not in allowed:
            raise ValueError("Autonomy is off on this machine" if not self.on() else f"{name} is not granted here")
        # The always-ask list (sensitive.py, RULES.md rule 14): never run automatically, even on Full control.
        categories = (sensitive.classify_command(args.get("command")) if name == SHELL_TOOL["name"]
                      else sensitive.classify_path(args.get("path")) if name == WRITE_TOOL["name"] else [])
        if categories:
            card = sensitive.MachineActions(self.db).propose(name, args, categories, ctx.get("conversation_id"))
            self._log("autonomy.asked", {"tool": name, "card": card["id"], "categories": categories}, ctx)
            return {"status": "waiting_for_owner", "ran": False, "card_id": card["id"],
                    "note": "Not run: " + sensitive.refusal(categories) + ". It is shown to the owner as an Approve "
                            "card and runs only if they approve."}
        if name == SHELL_TOOL["name"]:
            result = await self.shell.run(args.get("command"), args.get("timeout"), args.get("cwd"))
            self._log("autonomy.shell", result, ctx)
            return result
        if name == COMMAND_TOOL["name"]:
            try:
                result = await asyncio.to_thread(run_readonly, args.get("command"), args, self.deny)
            except (ValueError, PermissionError) as error:
                self._log("autonomy.tool", {"tool": name, "args": args, "error": str(error)[:500]}, ctx)
                raise ValueError(str(error)) from None
            self._log("autonomy.command", result, ctx)
            return result
        op = name.removeprefix("machine_")
        brief = {k: v for k, v in args.items() if k != "content"}
        try:
            result = await self._fs(op, args)
            if op == "read_file" and self.grant == READ and secret_shaped(result["text"]):
                raise PermissionError("blocked: the file contains a key-shaped value")
        except (ValueError, PermissionError, OSError) as error:
            self._log("autonomy.tool", {"tool": name, "args": brief, "error": str(error)[:500]}, ctx)
            raise ValueError(str(error)) from None
        self._log("autonomy.tool", {"tool": name, "args": brief, "ok": True}, ctx)
        if op == "view_image":
            import base64
            return ImageResult({"path": result["path"], "mime": result["mime"], "bytes": result["bytes"]},
                               [base64.b64decode(result["data"])], result["mime"])
        return result

    async def decide(self, card_id, approve):
        """The owner's Approve / No on a machine-access card (sensitive.MachineActions). Approve runs it now, through
        the same switch: with Machine access off (or no longer full control) it is refused and nothing runs."""
        actions = sensitive.MachineActions(self.db)
        card = next((c for c in actions.list() if c["id"] == card_id), None)
        if card and approve is True and card["tool"] not in {t["name"] for t in self.tools()}:
            raise ValueError("Machine access is off on this machine; turn it on before approving")
        card = actions.claim(card_id, approve)
        if not approve:
            return card
        args, ctx = card["args"], {"conversation_id": card["conversation_id"]}
        try:
            if card["tool"] == SHELL_TOOL["name"]:
                result = await self.shell.run(args.get("command"), args.get("timeout"), args.get("cwd"))
                self._log("autonomy.shell", {**result, "approved": card["id"]}, ctx)
                return actions.finish(card, result["status"] == "exited" and result["exit_code"] == 0,
                                      {k: result[k] for k in ("exit_code", "status", "output")},
                                      "" if result["exit_code"] == 0 else result["output"][-1000:])
            result = await self._fs(card["tool"].removeprefix("machine_"), args)
            self._log("autonomy.tool", {"tool": card["tool"], "args": {"path": args.get("path")}, "ok": True,
                                        "approved": card["id"]}, ctx)
            return actions.finish(card, True, result)
        except (ValueError, PermissionError, OSError) as error:
            return actions.finish(card, False, None, str(error))
        except Exception as error:  # never leave an approved card running
            return actions.finish(card, False, None, UNCLEAR + str(error)[:500], unclear=True)
