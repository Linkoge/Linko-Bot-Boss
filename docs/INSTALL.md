# Fresh-machine installation and recovery

This is the one authoritative install guide. An AI agent given only the repository URL
should follow **Quick path for agents** top to bottom. Every step has a `Verify:` command.
Steps marked **HUMAN STEP** need the human owner (Tailscale login/approval, AI provider
CLI login, sudo password): **stop there, tell the human exactly what to do, and wait.**
Never guess, bypass or fake those steps, never use `tailscale funnel`, never expose the
app publicly, never put secrets in the checkout.

Run everything as the Linux user that will run the service, **not root** (each user has
its own provider logins, systemd units and data). Keep repository and home paths free of
spaces. Replace uppercase placeholders (`HOSTNAME`, `USER`, ...) before running commands.

## Quick path for agents

The goal: clone, get the owner's encrypted secrets file, run one helper with `--secrets`, give the owner the address.
Everything the helper cannot do is listed under **What is NOT portable** below; stop at a `HUMAN STEP:` line, tell
the human exactly what it says and re-run the helper afterwards (it is idempotent).

1. **HUMAN STEP (sudo password)** - OS packages (Debian/Ubuntu/Mint):
   ```bash
   sudo apt update && sudo apt install -y git python3 python3-venv ffmpeg curl openssl
   curl -LsSf https://astral.sh/uv/install.sh | sh        # uv, into ~/.local/bin
   export PATH="$HOME/.local/bin:$PATH"
   ```
   Verify: `command -v git python3 uv ffmpeg ffprobe openssl` prints five-plus paths.
   If `apt update` cannot reach Ubuntu's archive, use a working mirror for this one install only, without editing
   the system's sources: `sudo apt -o Acquire::Retries=3 -o Dir::Etc::sourcelist=/tmp/mirror.list -o Dir::Etc::sourceparts=/dev/null update`
   (put one `deb http://MIRROR/ubuntu CODENAME main universe` line per suite - release, `-updates`, `-security` - in `/tmp/mirror.list`),
   then run the same `-o` options on `apt install`. Delete `/tmp/mirror.list` afterwards.
2. **HUMAN STEP (Tailscale)** - install Tailscale (`curl -fsSL https://tailscale.com/install.sh | sh`, needs sudo),
   then have the human run `sudo tailscale up` and approve the machine in the admin console. If the backup holds a
   Tailscale auth key the helper prints the exact `--auth-key=file:...` form after restoring; the device approval is
   still the owner's. Verify: `tailscale status --json | grep -c '"BackendState": "Running"'` prints `1`.
3. **Provider CLI** - install Claude Code or Codex (or both) for the users who will run turns. The app and Settings
   can open without either CLI. If a restored login is device-bound, **HUMAN STEP**: the human runs
   `claude auth login` and/or `codex login` as the instance user.
4. Clone (location `~/projects/Linko-Bot-Boss`; the default project root is `~/projects`):
   ```bash
   mkdir -p ~/projects && cd ~/projects
   git clone https://github.com/Linkoge/Linko-Bot-Boss.git
   cd Linko-Bot-Boss
   ```
   Verify: `git -C ~/projects/Linko-Bot-Boss rev-parse --short HEAD`.
5. **Get the encrypted secrets file** from the owner's private backup repo (section 9; the owner gives you access,
   e.g. a deploy key or `gh auth login`) and ask the owner for the passphrase:
   ```bash
   git clone git@github.com:OWNER/linko-secrets.git ~/linko-secrets      # holds only secrets-backup.age
   ```
6. Preview, then run the helper (idempotent, re-run after any stop). The passphrase goes in the environment of this one
   command, or leave it unset and type it at the prompt; it is **never an argument** and never printed or logged:
   ```bash
   python3 scripts/install_machine.py --dry-run --secrets ~/linko-secrets   # checks the passphrase, lists files, writes nothing
   LINKO_SECRETS_PASSPHRASE='...' python3 scripts/install_machine.py --secrets ~/linko-secrets
   ```
   `--secrets` takes the `.age` file or the directory containing `secrets-backup.age`. Before anything starts the helper
   restores the manager env files (`~/.config/linko-bot-manager.env` with `XAI_API_KEY` and the other keys, the
   onboarding env), provider logins (`~/.claude/.credentials.json`, `~/.codex/auth.json`, also placed in `linko-worker`'s
   and root's homes when those accounts exist and passwordless sudo works; an existing login there is kept), the Tailscale
   auth key, the GitHub token and the SSH deploy key, all mode 600 and owned by this user. An existing file is copied to
   `NAME.bak` first. The restored env file's `AI_MANAGER_ALLOWED_HOSTS` gets this machine's address added; check `PATH`
   and `AI_MANAGER_CLAUDE`/`AI_MANAGER_CODEX` in it still match this machine. A wrong passphrase stops with exit 1
   and nothing is written.
   Without `--secrets` the helper creates a fresh env file as before (add keys by hand, section 2).
   Then it runs `uv sync --locked` and `uv run playwright install chromium`, creates the data dir
   (`~/.local/share/linko-bot-manager`, mode 700), creates the owner `owner` with a **generated password printed once as
   `INITIAL_PASSWORD=...`**, installs and starts the systemd user service (`scripts/install_service.py`, linger), waits
   for the health check, publishes it with `tailscale serve --bg --https=8787 http://127.0.0.1:8787` (tailnet only), and
   prints the final address. `tailscale serve` needs root: **HUMAN STEP (sudo)** - the helper prints the exact
   `sudo tailscale serve ...` command; have the human run it (or run it yourself if sudo is passwordless), then re-run.
   **Report the username and `INITIAL_PASSWORD` to the human in chat, once; do not save it to a file or the repo,**
   and tell them to change it after first login if it was ever pasted anywhere (chat, logs, shell history).
   Options: `--hostname`, `--port`, `--username`. Playwright missing OS libraries: install the packages it lists
   (sudo, HUMAN STEP).
7. **HUMAN STEP (first sign-in)** - the owner opens the printed address, signs in as `owner` with
   `INITIAL_PASSWORD` and creates/selects a chat for repair results; note its `CHAT_ID` (Chat menu). Verify: the app shows that chat.
8. **Worker user (recommended whenever the service user has passwordless sudo, i.e. `sudo -n true` succeeds;
   otherwise HUMAN STEP, sudo password)** - without it, queue workers run as your own user with your files,
   logins and SSH keys; a separate `linko-worker` account keeps them away from those, with no sudo. Do this
   before any work runs, then **re-run the helper's restore** (`python3 scripts/secrets_backup.py restore ~/linko-secrets/secrets-backup.age`)
   so the Claude/Codex logins are also placed for `linko-worker` and root; existing files are `.bak`-saved:
   ```bash
   sudo python3 scripts/install_worker_user.py install --dry-run   # plan only
   sudo python3 scripts/install_worker_user.py install
   sudo python3 scripts/install_worker_user.py status
   ```
   Verify: `status` reports the worker user installed. The worker's Claude login needs no step of its own: before
   every worker turn the app hands the worker this user's current Claude login (a restored copy alone goes stale
   once this user's login refreshes; README "How work runs"). If the Codex login could not be restored there
   (`sudo -u linko-worker -H codex login --device-auth`) it is a HUMAN STEP. The root host agent's login is another one: section 5, "Root host agent runtimes".
9. **Repair agent** (needs `CHAT_ID` from step 7; not optional - it restores the app after an outage):
   ```bash
   python3 scripts/install_repair.py install --conversation CHAT_ID --auto-detect
   python3 scripts/install_repair.py status
   ```
   Verify: `status` shows the timer active.
10. Verify the service, health and exposure:
    ```bash
    systemctl --user is-active linko-bot-manager.service        # active
    curl -fsS -H 'Host: localhost' http://127.0.0.1:8787/api/auth-status   # JSON with "release_commit"
    uv run python -m ai_manager.cli doctor                       # no FAIL
    tailscale serve status            # https://HOSTNAME:8787 -> http://127.0.0.1:8787, no "Funnel on"
    ```
    If Funnel is on: `tailscale funnel --https=8787 off`.
11. Give the owner the address the helper printed (`https://HOSTNAME:8787/`) and tell them: **"In each Bot Boss, open the
    menu > Machines > Add machine and add the others' addresses."**

### What is NOT portable (still needs a human)

- **Tailscale device approval**: a new device must be approved in the admin console (or use a pre-authorized auth key);
  the helper never does it. The login itself needs `sudo tailscale up`.
- **Provider logins bound to the device**: Claude/Codex credential files are restored, but a provider that ties the
  login to the machine, expires or revokes it rejects it: run `claude auth login` / `codex login` (also as
  `linko-worker` and root) by hand. Provider accounts that live in a keyring or browser session are not in the backup.
- **sudo password steps**: apt packages, `tailscale serve`, the worker user, placing logins for other accounts without
  passwordless sudo.
- **Owner password and first sign-in**: a new owner password is generated per machine.
- Per-machine paths in the env file (`PATH`, Claude/Codex/node locations) may differ; check them.

## 1. Install prerequisites and clone (manual)

On Linux Mint / Ubuntu / Debian, install Git, host Python and audio tools:

```bash
sudo apt update
sudo apt install git python3 python3-venv ffmpeg
```

Install `uv` using your trusted package source or the upstream installer at
[docs.astral.sh/uv/getting-started/installation](https://docs.astral.sh/uv/getting-started/installation/).
`uv sync` supplies the Python >=3.12 environment required by `pyproject.toml`;
the independent repair launcher also needs the host's `python3`.
Install the providers you plan to use under the service user. For npm/nvm Codex,
provide stable launch paths for both Codex and Node. Systemd does not initialize nvm
from shell startup files.

Verify in this user's terminal:

```bash
command -v git python3 uv ffmpeg ffprobe node codex claude
codex --version
claude --version
mkdir -p ~/projects
cd ~/projects
git clone https://github.com/Linkoge/Linko-Bot-Boss.git
cd Linko-Bot-Boss
uv sync --locked
uv run playwright install chromium
```

Chromium is used for manager screenshots and browser tests. If Playwright reports
missing OS libraries, install the packages it lists using your normal administrator
account. Authenticate Git access first if the repository is private.

## 2. Create the service environment

On any machine other than Main (a VM) set `AI_MANAGER_MACHINE_ROLE=vm` in this env file, or run
`python3 scripts/install_service.py --role vm`; without it the machine counts as Main and its Update button only checks. Main
sets `AI_MANAGER_MACHINE_ROLE=main`.

The main unit reads `~/.config/linko-bot-manager.env`. Its `EnvironmentFile=-…`
prefix makes a missing file **silently optional** to systemd, so create it yourself.
Use `command -v codex`, `command -v node` and `command -v claude` to find absolute
paths. A working shell PATH does not prove the service can find these programs.

```bash
mkdir -p ~/.config
(umask 077; touch ~/.config/linko-bot-manager.env)
chmod 600 ~/.config/linko-bot-manager.env
${EDITOR:-nano} ~/.config/linko-bot-manager.env
```

Example contents (placeholders only; replace them, including the API key):

```ini
PATH=/home/USER/.local/bin:/usr/local/bin:/usr/bin:/bin
XAI_API_KEY=REPLACE_WITH_YOUR_XAI_KEY
AI_MANAGER_ALLOWED_HOSTS=localhost,127.0.0.1,HOSTNAME
AI_MANAGER_DATA=/home/USER/.local/share/linko-bot-manager
AI_MANAGER_PORT=8787
AI_MANAGER_PROJECT_ROOTS=/home/USER/projects
AI_MANAGER_SECURE_COOKIE=1
```

Each provider launch looks in the service user's `~/.local/bin` and then its
service PATH. Use `AI_MANAGER_CODEX` or `AI_MANAGER_CLAUDE` in that instance's
env file to set an explicit stable executable path. When upgrading a versioned
installation, update its stable launcher or symlink. For npm/nvm Codex, also
keep a working `node` reachable on the service PATH. Reopen Settings to retry
an unavailable provider, or restart the unit to reload an already running CLI.
Set either provider variable to `off` and restart to disable that provider for
the instance. Manager and worker selections stay saved. The model picker shows
the provider's startup or login diagnostic when it cannot load its options.

Use plain `KEY=VALUE`, one assignment per line, absolute paths, no `export`, `$HOME`,
`~`, shell substitutions or references to other variables: systemd does not expand
them. Quote a whole value if it contains spaces. Doctor accepts this format and
backslash line continuations; it reports unsupported multiline quoting as an env
file error. The file should belong to the service user, mode 600. Never paste it
into logs, issue reports or chat.

Existing optional configuration (no need to set these unless used):

| Variable | Purpose / default |
| --- | --- |
| `AI_MANAGER_CLAUDE_MODELS` | Comma-separated Claude picker IDs; default `claude-haiku-5-5,claude-sonnet-5-6,claude-opus-5-6` |
| `AI_MANAGER_PUBLIC_HOSTS` | Additional accepted public hostnames; empty by default |
| `AI_MANAGER_TRUSTED_PROXIES` | Trusted direct proxy IPs/CIDRs; default `127.0.0.1,::1`; scope to your proxy |
| `AI_MANAGER_SECURE_COOKIE` | `1` for HTTPS; `0` only for local HTTP development |
| `AI_MANAGER_SESSION_SECONDS` | Owner session lifetime; default `2592000` |
| `AI_MANAGER_AUDIO_PROVIDER` | Audio transcription provider; default `grok` |
| `AI_MANAGER_AUDIO_MODEL` | Default `grok-voice-transcribe-2.0` |
| `AI_MANAGER_TTS_VOICE` | xAI voice for the message read-aloud button (`POST /api/audio/speak`, same `XAI_API_KEY`). Default `eve`; any xAI voice id (`eve`, `ara`, `rex`, `sal`, `leo`, ...; case-insensitive). English only. Playback uses a `blob:` URL, which the CSP allows via `media-src 'self' blob:` |
| `AI_MANAGER_TMPDIR` | Scratch folder on the normal disk for every process the app starts (manager and worker sessions, gate, `scripts/full_suite.py`, host-repair agent): they get `TMPDIR`, `TMP`, `TEMP` and `CLAUDE_CODE_TMPDIR` here instead of the RAM-backed `/tmp`. Default `~/.cache/linko-tmp` (created `0700`); each worker run gets its own subfolder. Hourly and at start the scheduler deletes entries older than 2 days that belong to no running execution (never outside this folder). The worker-user launcher uses `tmpdir` in `/etc/linko/worker.json` or the worker's `~/.cache/linko-tmp` (reinstall the launcher to pick this up) |
| `AI_MANAGER_AUDIO_PROBE` | ffprobe executable; default `ffprobe` |
| `AI_MANAGER_GITHUB_TOKEN_FILE` | Optional Personal GitHub token file, outside repositories |
| `AI_MANAGER_GITHUB_COMPANY_TOKEN_FILE` | Optional Company GitHub token file, outside repositories |
| `AI_MANAGER_GITHUB_SYNC_SECONDS` | GitHub update polling interval; default `300` |
| `AI_MANAGER_RESTRICTED` | `1` for a restricted extra instance; default `0` |
| `AI_MANAGER_PROJECT` | Existing fixed project directory, required in restricted mode |
| `AI_MANAGER_REPO` | Live-checkout override used by tests; leave unset on an ordinary install |

`AI_MANAGER_DATA` defaults to `~/.local/share/linko-bot-manager`, port to `8787`,
project roots to `~/projects` (multiple roots separated by `:`). Allowed hosts must
include the actual hostname used in the browser, without scheme or port. Retain
`localhost` for deploy and doctor health probes. For external access configure
HTTPS, DNS and a proxy/tunnel separately; see [public access](../README.md#public-access-through-a-tunnel).
A phone microphone requires HTTPS; localhost HTTP works for local development.
Audio needs a real `XAI_API_KEY` and ffmpeg/ffprobe on the server.

## 3. Log in to providers and create the owner

Log in as this same Linux service user, with its normal HOME. Provider accounts
belong to that user; root's or another user's login will not authenticate the service.
Load only the env file you just wrote and trust (sourcing a shell file executes it):

```bash
set -a
. ~/.config/linko-bot-manager.env
set +a
codex login
claude auth login
uv run python -m ai_manager.cli setup-owner
```

Use the installed provider's interactive login command if its CLI version differs.
`setup-owner` prompts for the private application's username and a password of at
least 12 characters; web signup is disabled. Load the same `AI_MANAGER_DATA` for
setup and service startup, or you will create a login in the wrong database.
Provider login is separate from this owner login. Doctor checks executable startup,
not provider authorization, billing or a full model request.

## 4. Install and start the user service

From the checkout, with that environment loaded:

```bash
python3 scripts/install_service.py --hostname HOSTNAME
loginctl enable-linger "$USER"
systemctl --user enable --now linko-bot-manager.service
systemctl --user status linko-bot-manager.service
```

The installer writes `~/.config/systemd/user/linko-bot-manager.service` from
`deploy/linko-bot-manager.service.in`, using the checkout's `.venv/bin/python`,
and working directory. It also enables the daily backup timer.
Supplying `--hostname` avoids requiring Tailscale auto-detection. If a unit already
differs, review it before using the installer's `--replace-manager-unit` option.
Linger keeps the user manager alive after logout and starts it at boot; if local
policy requires admin authorization, have the administrator enable it for this user.
No system-wide root application service is required.

The app listens on `127.0.0.1:8787` by default. Open it through your configured
HTTPS proxy/tunnel. For local HTTP only, set `AI_MANAGER_SECURE_COOKIE=0` and restart.
If you edit a unit, run `systemctl --user daemon-reload` before restart. Editing
an env file only needs a service restart. Inspect failures using:

```bash
journalctl --user -u linko-bot-manager.service -n 80 --no-pager
```

Review journal output for sensitive information before sharing it.

## 5. Install the independent host repair agent

Sign in to the app and create/select a chat for repair results. Open
`/api/chat-history` on the app's origin while signed in; its `conversations` array
contains chat `title` and `id`. For a project chat use
`/api/chat-history?project_id=PROJECT_ID`. Copy the chosen existing chat's exact `id`;
it is not shown in the normal chat URL.

From the checkout, as the same user, with the main env loaded:

```bash
python3 scripts/install_repair.py install --conversation CHAT_ID --auto-detect
python3 scripts/install_repair.py status
```

Omit `--auto-detect` for owner requests only; with it the independent timer can
request repair after a prolonged outage. The installer snapshots the launcher
outside the checkout into `DATA/repair/launcher.py`, installs the repair user timer,
and tries enabling linger. Confirm installed/enabled/active and the conversation
in `status`. Re-run `install` after updates to refresh the snapshot; subsequent
runs can omit `--conversation`.

The host agent has no provider setting. It always uses the worker provider: an app request uses the one of its chat's
project, and watchdog and terminal requests use the global one. The app keeps that global choice in
`DATA/repair/worker-provider.json` (written at startup and on every change), so it also works while the app is down.
`status` shows it as `worker_provider`. Start the app once before relying on the watchdog. `--provider` and `--model`
are gone from the installer, and old values in `installed.json` are ignored.

Updating the checkout alone leaves the installed launcher copies on their previous protocol. Refresh the same-user
snapshot with `python3 scripts/install_repair.py install`, and the root-owned copy as described in
[Root host agent runtimes](#root-host-agent-runtimes). Keep prior installation options and review any in-flight
receipts first. Until then the manager and `repair_status` say that the launcher needs updating.

Until the worker user below is installed, this host agent runs as the service user
and **has no root privileges**. Never add blanket passwordless sudo
(`NOPASSWD: ALL`) as a workaround: every worker would get root too. It cannot repair
a dead host, broken storage, systemd itself or unavailable provider authorization. See
[Emergency host repair](../README.md#emergency-host-repair) for runtime behavior and
manual recovery commands. Restricted instances must not install their own repair agent.

### Separate worker user and root for the host agent

Run this once per machine, with root, from the checkout. It is idempotent: re-run it
after updating `scripts/worker_launcher.py`, `scripts/worker_socket.py` or `scripts/emergency_repair.py`.
A running admin job can be [stopped](../README.md#stopping-a-job) only after this update; until then the app refuses with the
exact command, and starting admin jobs keeps working.

Default-provider readiness checks use the running instance's CLI configuration and login for the manager. The
worker check uses the native worker environment and the installed isolation launcher when present. For Claude,
it runs the read-only `claude auth status --json` through that launcher using the worker's own login. Socket
installations need the worker socket revision that accepts this exact command. An older socket reports a rejected
probe and the instance keeps its saved default. The installer refresh should use the existing installation options.
The readiness check makes no model turn, so provider quotas and remote service availability still need verification
on real work. Controlled tests cover instance isolation and dispatch. Live Main and KAXA identities, installed socket
versions, logins and subscription entitlements require separate verification on their hosts.

```bash
sudo python3 scripts/install_worker_user.py install --dry-run   # print the plan only
sudo python3 scripts/install_worker_user.py install
python3 scripts/install_repair.py install                     # as the service user: timer now uses sudo
sudo -u linko-worker -H codex login --device-auth              # worker's own logins
sudo -u linko-worker -H claude                                 # then /login
# root host agent: install its runtime and sign in as described under "Root host agent runtimes" below
sudo python3 scripts/install_worker_user.py status
uv run python -m ai_manager.cli doctor
```

The installer creates `assignment-workspaces/` and `repair/` in the data directory itself if they do not exist yet (owner-only, `0700`, owned by the service user), so it works on a fresh install before the app has run. Re-running it is safe.

Queue workers then run as `linko-worker` with no sudo and no privileged groups. They
cannot read the service env file, `~/.ssh`, the database or other projects, and cannot
write the repair spool. Workspace grants apply only to service-owned entries. Existing worker-owned Git
entries must already give the service user effective access through inherited ACLs. Missing required
access stops the task before the provider starts. At the root of an assignment worktree, a Git-ignored,
untracked `.pytest_cache/` is kept in place and excluded from permission grants on every open. Pytest can
mask inherited service ACLs while creating this cache, and the manager's checks run with caching disabled.
Only the root-owned repair launcher runs as root, through one
sudoers rule. `--worker-user NAME` picks another name at the first install. If the provider
executables are not found, pass `--codex PATH` / `--claude PATH`. Pass `--toolchain DIR`
for any other directory under your home that workers must read. After that, remove any
temporary blanket `NOPASSWD` rule
([how](../README.md#emergency-host-repair)). `uninstall` (with `--remove-user` to delete
the account), then `python3 scripts/install_repair.py install`, restores same-user mode.
Without the installation the app keeps working and shows "Workers run with your user's
rights". Details: [How work runs](../README.md#how-work-runs).

### Root host agent runtimes

The root host agent runs only a pinned provider binary with its own root-only login. Codex and Claude are checked
separately, so one of them is enough. Install the one your workers use (both, if you switch workers between them).

| | Codex | Claude |
| --- | --- | --- |
| Binary (root:root, 0755) | `/usr/local/lib/linko/host-codex/codex` | `/usr/local/lib/linko/host-claude/claude` |
| Digest key in `/etc/linko/host-repair.json` | `codex_sha256` | `claude_sha256` |
| Login directory (root:root, 0700) | `/var/lib/linko-host-repair/.codex` | `/var/lib/linko-host-repair/.claude` |

`/etc/linko/host-repair.json` is root:root 0600: `{"enabled": true, "codex_sha256": "...", "claude_sha256": "..."}`
with either digest or both. An existing file with only `enabled` and `codex_sha256` stays valid.

**On Main, Codex must stay installed and signed in until step 7 has passed on Claude.** It is the only way the
installed Codex-only launcher can still run, and the way back. Steps 1 to 4 can be done by the owner in a terminal,
or by the host agent itself: ask for the launcher update in chat (see *Bootstrap* below). Step 5 is always the owner.

1. Make sure no other host request is running, then back up (run everything from the updated checkout):

   ```bash
   sudo install -d -m 0700 /root/linko-repair-backup
   sudo cp -a /usr/local/lib/linko/repair-launcher.py /etc/linko/host-repair.json /root/linko-repair-backup/
   ```

2. Install the launcher copies. Use the options of your existing worker-user installation:

   ```bash
   sudo python3 scripts/install_worker_user.py install    # root-owned launcher (also refreshes the worker launcher)
   python3 scripts/install_repair.py install              # as the service user; repeat --auto-detect if you use it
   cmp scripts/emergency_repair.py /usr/local/lib/linko/repair-launcher.py && echo launcher current
   ```

   To replace only the repair launcher:
   `sudo install -o root -g root -m 0755 scripts/emergency_repair.py /usr/local/lib/linko/repair-launcher.py`.

3. Download Claude Code for this machine (`linux-x64` or `linux-arm64`) and verify it against the signed manifest.
   The key fingerprint must be `31DD DE24 DDFA B679 F42D 7BD2 BAA9 29FF 1A7E CACE`:

   ```bash
   VERSION=2.1.347 PLATFORM=linux-x64 REPO=https://downloads.claude.ai/claude-code-releases
   cd "$(mktemp -d)"
   curl -fsSLO "$REPO/$VERSION/manifest.json" && curl -fsSLO "$REPO/$VERSION/manifest.json.sig"
   curl -fsSLO "$REPO/$VERSION/$PLATFORM/claude"
   curl -fsSL https://downloads.claude.ai/keys/claude-code.asc | gpg --import
   gpg --with-fingerprint --verify manifest.json.sig manifest.json
   python3 -c 'import json,sys; print(json.load(open("manifest.json"))["platforms"][sys.argv[1]]["checksum"] + "  claude")' \
     "$PLATFORM" | sha256sum -c
   ```

4. Install it, create the private directories and add the digest. The Codex digest and the enable flag are kept:

   ```bash
   sudo install -d -o root -g root -m 0755 /usr/local/lib/linko/host-claude
   sudo install -o root -g root -m 0755 claude /usr/local/lib/linko/host-claude/claude
   for d in "" /work /tmp /.claude; do sudo install -d -o root -g root -m 0700 "/var/lib/linko-host-repair$d"; done
   sudo python3 -I - <<'EOF'
   import hashlib, json, os, pathlib
   path = pathlib.Path('/etc/linko/host-repair.json')
   config = json.loads(path.read_text()) if path.exists() else {'enabled': True}
   binary = pathlib.Path('/usr/local/lib/linko/host-claude/claude')
   config['claude_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
   new = path.with_suffix('.new')
   new.touch(mode=0o600)
   new.write_text(json.dumps(config))
   os.replace(new, path)
   EOF
   ```

   For Codex use the official standalone binary, `host-codex`, `.codex` and `codex_sha256` in the same way.

5. The owner signs in once. The session is separate from every other login on the host; never copy credentials into it:

   ```bash
   sudo env -i TERM=xterm HOME=/var/lib/linko-host-repair PATH=/usr/sbin:/usr/bin:/sbin:/bin \
     CLAUDE_CONFIG_DIR=/var/lib/linko-host-repair/.claude /usr/local/lib/linko/host-claude/claude auth login
   # Codex instead:
   sudo env -i TERM=xterm HOME=/var/lib/linko-host-repair PATH=/usr/sbin:/usr/bin:/sbin:/bin \
     CODEX_HOME=/var/lib/linko-host-repair/.codex /usr/local/lib/linko/host-codex/codex login --device-auth
   ```

6. Check the installation. This makes no model request:

   ```bash
   sudo python3 -I /usr/local/lib/linko/repair-launcher.py runtime-check
   sudo python3 -I /usr/local/lib/linko/repair-launcher.py runtime-check --provider claude
   ```

   Each provider is reported as verified, INVALID with the reason, or not installed, plus signed in and enabled. The
   exit code is nonzero if nothing is verified, a configured runtime is invalid, or the named provider is not
   verified and signed in.

7. Harmless live verification. Set workers to Claude, wait a minute for a launcher tick, then type in a chat:
   *"Use the host agent: report `id -u`, the output of `uptime` and whether `/etc/hostname` is readable. Change
   nothing."* The receipt must show provider Claude, status succeeded and uid 0 (`repair_status`, or
   `python3 DATA/repair/launcher.py --data DATA status`). Only after this may the Codex runtime be signed out or removed.

**Rollback.** Wait until no host request is running, then restore both files and leave the Claude files in place unused:

```bash
sudo install -o root -g root -m 0755 /root/linko-repair-backup/repair-launcher.py /usr/local/lib/linko/repair-launcher.py
sudo install -o root -g root -m 0600 /root/linko-repair-backup/host-repair.json /etc/linko/host-repair.json
```

A launcher from before `STOP_PROTOCOL` ignores stop requests, so running admin jobs can then no longer be stopped; receipts stay
readable. A launcher from before protocol 3 runs only Codex, so set workers to Codex as well, otherwise requests are refused. If the application
itself is rolled back to a release before this change, restore the launcher too: that release accepts only its own
launcher protocol. A new launcher keeps working with the old one's receipts.

**Bootstrap (temporary).** While workers use Claude and the installed root launcher still runs only Codex, every
normal emergency request is refused with "launcher needs updating". One kind of request is still accepted: the owner
asks in chat to update the host launcher, and the manager sends it with a Codex model. The app marks it as a bootstrap
in the receipt and the chat, and limits its instructions to steps 1 to 4. It is never used for worker results, the
owner API, or anything else. Remove this path (`CODEX_ONLY_ROOT_PROTOCOL` in `scripts/emergency_repair.py`,
`BOOTSTRAP_NOTE` in `ai_manager/model_settings.py`) once every installed launcher reports protocol 3 in
`DATA/repair/heartbeat.json` and step 7 has passed on Main. An old launcher's own watchdog and terminal requests cannot
be controlled by the app and keep using the provider it was installed with, so do not postpone the update.

### 5.1 Optional: root host helper

Lets the chat run fixed host checks and owner-approved repairs (leaked instance overlays on `.git`/`.data`, `.git`
ownership, instance restarts, re-applying an instance adapter) instead of pasting shell commands. Run once, as root,
from the checkout; re-run it whenever the chat says "Host helper outdated":

```bash
sudo python3 scripts/host_helper.py install
```

It prints the installed file's sha256 and starts `linko-host-helper.service`. `sudo python3 scripts/host_helper.py
uninstall` removes it. Details: [Root host helper](../README.md#root-host-helper).

### 5.2 Optional: root cloud approver

Main only. Lets the owner approve Tailscale and Cloudflare changes on cards in the chat, without any AI process getting the keys
([Root cloud approver](../README.md#root-cloud-approver)). The keys themselves are entered once with `cloud-keys`, before or after this.
**HUMAN STEP**, or the owner's host agent on the owner's request: these are root commands, and the first one runs the checkout's code as root.

```bash
# the exact address of Bot Boss in the browser; later installs keep it
sudo python3 scripts/cloud_approver.py install --origin https://HOSTNAME.TAILNET.ts.net:8787
sudo linko-cloud-approver status                       # service, versions, Require passkey, passkeys, targets
```

Verify: `status` says `Service: active`, no file is marked `CHANGED`, and `Require passkey is off` (or `on`, see below). Reload Bot Boss: Settings →
Tailscale and Cloudflare names no problem. Nothing else is needed to approve: pressing Approve in the signed-in chat is enough.

The installer needs `/usr/bin/openssl` 3 and stops before changing anything if that cannot check a
signature. It is safe to repeat and is also the upgrade: deploying the app leaves the privileged copies unchanged, so repeat it (without `--origin`) from
the merged checkout after an update that changes one of its files; until then the chat and Settings say the service is outdated. It keeps passkeys, targets and
**Require passkey**; an installation from before that setting that has enrolled passkeys keeps requiring them. It also installs the key tool from
`scripts/linko_cloud.py`; every file it replaces is first copied to `/root/linko-cloud-approver-backup/TIME/`.

Rollback: `sudo linko-cloud-approver uninstall` stops and removes the service (keys, key tool, passkeys, the setting, undo states and the log stay). To go back
to an earlier version, run `install` from a checkout of that version, together with the matching app; a version without the setting requires a passkey for every
approval. Look at the audit log and the saved state before asking for more changes.

Optional passkeys, and VMs that may be joined to the tailnet (the list is empty at first; needs `python3-libvirt`, and in the VM the QEMU guest agent and Tailscale):

```bash
sudo linko-cloud-approver enrol --label "my phone"     # in a real terminal; compare the fingerprint, then type yes
sudo linko-cloud-approver passkeys
sudo linko-cloud-approver passkey-remove FINGERPRINT
sudo linko-cloud-approver passkey-off                  # switch Require passkey off when all passkeys are lost or the saved value is damaged
sudo linko-cloud-approver targets
sudo linko-cloud-approver target-add NAME VM           # VM: its name in `virsh list --all`
sudo linko-cloud-approver target-remove NAME
sudo linko-cloud-approver uninstall                    # keeps the keys and the key tool; --purge also removes passkeys, the setting, undo states and the log
```

Then, in Bot Boss (reload the page after the update):

1. **Switch**: open the project that looks after your machines, Settings → **Tailscale and Cloudflare** → on. It is off everywhere by default.
   The Admin harness needs no switch.
2. **Passkey** (optional, for every approval in every project): while `enrol` waits in the terminal, open Settings → Tailscale and Cloudflare, switch on
   **Require passkey** to see the steps, and press **Add passkey**, on the phone or the computer that should hold it. Never confirm a fingerprint offered by someone else. Compare the fingerprint shown there with the terminal, then type `yes`. A passkey on the phone can also approve on the
   computer: choose the phone when the browser asks. In the installed phone app this works too, because it is the same address.
   Then switch **Require passkey** on. Switching it off again needs a passkey.
3. **Old keys**: remove `AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID`, `AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET` and `AI_MANAGER_CLOUDFLARE_API_TOKEN` from
   Main's env file. The app ignores them; only `AI_MANAGER_GITHUB_ADMIN_TOKEN` is still read there.

Verify: ask that project "Which devices are in my tailnet?". Settings and the chat name what is missing, with the next command.

For **Connect Atlas to Tailscale**, the owner must first identify the correct guest and register it as
`atlas` using `sudo linko-cloud-approver target-add atlas VM-NAME` on Main. Verify its pinned UUID with
`sudo linko-cloud-approver targets`. The guest must be running with a working agent and signed-out Tailscale.
Check that the saved Tailscale client can read devices, validate, read and write policy, and issue and revoke scoped
keys. Main must be signed in as the owner, not tagged: the card lets every device signed in with that login open Atlas on
TCP 8787. It lists existing rules that already include Atlas. If it is refused or stops, the message names the rule, device or
value that differs; see the [accepted policies](../README.md#root-cloud-approver). If it stopped after saving the policy, ask for
a new card without editing the policy: the card goes straight to joining Atlas. Never reuse an earlier link.

A changed address (another host name) needs `install --origin ...` again and, if passkeys are used, new ones: they belong to the host name.

## 6. Optional extra instances

For another instance of the same checkout, each instance needs a separate data
directory, port, env file and owner account. For another Linux user, perform
provider login, linger and service setup as that user too.

1. Copy `deploy/instance.env.example` to `~/.config/linko-bot-manager-NAME.env`,
   chmod 600 it, and set its project, data directory, free port and hostnames.
   Add the provider paths, PATH and audio settings from step 2. Restricted mode
   requires an existing project outside the app's code and data directories.
2. Load that env file using `set -a`, dot-source, `set +a`, then run
   `uv run python -m ai_manager.cli setup-owner` for its own database.
3. Run `python3 scripts/install_service.py --instance NAME --start`.
4. Return to a fresh terminal, load the **main** env file, then run
   `python3 scripts/install_deploy.py --instance NAME` (repeat for every instance).
   It registers each instance for coordinated restart and health verification.

For a new restricted user with Windows sync and Cloudflare Access, the automated path is
[ONBOARDING.md](ONBOARDING.md).

Back up each instance database with its environment loaded using
`scripts/backup_daily.py`. Restore only to a fresh path with the service stopped;
provider native thread storage and project files need separate backups.
[Multiple instances](../README.md#multiple-instances-and-the-restricted-work-instance)
describes restrictions and cross-user deploy control. Cross-user service commands
require explicit host setup; doctor never executes those command arrays. It checks
registered HTTP releases and warns to run doctor as the other service user for
that user's unit/environment checks.

**Instances as other users (code view).** An instance running as another Linux user
(for example `kaxa`) does not read this checkout directly. Its root-owned host adapter,
`/usr/local/libexec/linko-NAME-instance`, runs as the unit's `ExecStartPre=+… pre` and
mounts the code read-only at the instance's code directory. Manage it with
`scripts/instance_adapter.py` (standard library only):

```bash
python3 scripts/instance_adapter.py plan kaxa         # what apply would change; writes nothing, no root
sudo python3 scripts/instance_adapter.py apply kaxa   # migrate (or re-apply) an existing instance
sudo python3 scripts/instance_adapter.py add anna --port 24567 [--like kaxa]   # a new profile
python3 scripts/instance_adapter.py check             # what the deploy checks; --repair re-grants owned files
```

Every bind the adapter makes is `mount --make-private` at once, so the masks below the code view (the `.git` stub, the
`.data` tmpfs) never propagate onto the host checkout. `apply` also unmounts such an overlay left on
`CHECKOUT/.git` or `CHECKOUT/.data` by an older adapter (only when its source is this instance's stub or the empty tmpfs).

Layout (“whole-checkout”, adapter template `deploy/instance-adapter.py`):

- **One mount.** The WHOLE checkout is bind-mounted read-only (`ro,nosuid,nodev`) at the
  code directory, so a new top-level runtime path needs no host change. The instance
  writes only in its own data directory (`AI_MANAGER_DATA`); the adapter keeps giving
  Main's user its narrow ACLs on that database for deploys.
- **Masked.** `.git` is replaced by a per-instance fake git dir holding only `HEAD` (the
  release commit; the app reads it with `safe.directory` for its own code directory).
  `.env`, any `*.env`/`.env*` file, `.data/`, `secrets/` and `.linko-runtime/` get
  `/dev/null` (files) or an empty read-only tmpfs (directories). Symlinks are never
  mounted over. The Python interpreter and venv packages
  keep their separate read-only mounts.
- **Read access that survives git rewrites.** Instance users are in the system group
  `linko-code` (`usermod -aG` plus a `SupplementaryGroups=` drop-in). The checkout's
  directories are group `linko-code` with setgid and carry `g:linko-code:rX` plus the
  default ACL `d:g:linko-code:rX`, so files git, uv or a deploy create inherit it; no
  per-file or per-user ACL is written at start. A tool that rewrites a tracked file with
  mode 600 drops the ACL mask: the deploy re-grants `g:linko-code:rX` on such files (it
  owns them) before any restart. The instance database's chmod (`fsmode.private`) only
  touches the data directory, never the checkout.
- **apply** checks the required runtime sources before changing groups, mounts or ACLs.
  It keeps the first legacy adapter as `linko-NAME-instance.legacy` and restarts a running
  instance when its adapter or drop-in changes. On failure it stops the failed start,
  restores the immediately previous adapter and drop-in, clears the start counter, and
  attempts to start the restored instance. It prints the local journal command for
  diagnostics. A repeated apply with the same configuration only refreshes ACLs and
  leaves the service running. The adapter uses a fixed system PATH that includes `runuser`.
- **Provider runtimes.** Configure the executable and login for each instance user.
  The adapter mounts the code and required Python runtime. An existing unit's
  `AI_MANAGER_CODEX=/opt/linko-codex/bin/codex` resolves through the instance
  user's `~/.local/bin` and service PATH after migration. Install a stable
  launcher for that user, or set an executable path in its own env file.
  Applying the adapter once drops the legacy versioned bind from its startup
  configuration. Subsequent upgrades use the same executable entry point.
  **add** needs the Linux user to exist and a port. It writes the adapter and, when
  missing, a system unit. Then finish steps 1–4 above.

**Recover an already failing unit.** On the host, review the plan, then apply the
updated adapter. If the unit is down, the owner can inspect
`journalctl -u linko-bot-manager@NAME.service -n 30`, run
`sudo systemctl reset-failed linko-bot-manager@NAME.service`, and start it with
`sudo systemctl start linko-bot-manager@NAME.service`. Generated app units and the
adapter drop-in cap rapid startup attempts at three in five minutes. The root host
helper runs an installed snapshot. Reinstall that helper from the reviewed
checkout before using its approved adapter action, or apply directly on the host.
Existing user units receive the restart limits when reinstalled from the updated
templates. Review an existing Main user unit before using
`install_service.py --replace-manager-unit`.

Before anything stops, the deploy checks every registered instance's adapter
(`code_view.inspect`). A whole-checkout adapter must mount this checkout, its user must
be in the group, and every tracked file must be group-readable. Otherwise it fails with
“instance NAME …” and the fix, instead of restarting into a broken instance and rolling
back. A stale Codex bind on an adapter that still requires it blocks deploy
preflight until the administrator applies the updated adapter. Doctor reports the
same code-view findings and warns when an optional provider is missing or disabled. Until an adapter is migrated, its old per-path `mounts`
list must still contain every path in `RUNTIME_PATHS` (`ai_manager/code_view.py`). The
deploy and doctor name the `apply` command for it. `tests/test_code_view.py` keeps
`RUNTIME_PATHS` complete. `tests/test_instance_adapter.py` covers the script, the
adapter and the check with fake root commands. An optional `adapter` key in an
instance's entry in `DATA/deploy/installed.json` overrides the adapter path.

## 7. Optional KVM/libvirt access

If this machine will host VMs, install your distribution's QEMU/KVM/libvirt tools.
Have an administrator grant this service user the narrowly scoped device/service
groups, for example on Mint/Ubuntu:

```bash
sudo apt install qemu-kvm libvirt-daemon-system libvirt-clients
sudo usermod -aG libvirt,kvm USER
```

Log out and back in to refresh group membership. A lingering systemd user manager
may retain its old groups until reboot; reboot before testing VM access from the
service. Check `id`, `/dev/kvm` access and `virsh -c qemu:///system list` as the
service user. Group membership is not root access and does not require passwordless sudo.

## 8. Verify and update

From the installed checkout, as the service user:

```bash
uv run python -m ai_manager.cli doctor
```

**After a reboot, run doctor.** It prints PASS/WARN/FAIL and a one-line fix for each
failed check, never key values. Any FAIL returns nonzero. It makes no configuration,
database, service or host changes; subprocess and HTTP probes have three-second
timeouts. It checks the service environment rather than trusting your interactive
shell, including differences between the saved env file and the running process.
Codex `--version` checks executable/runtime startup without making a model request.
The service's `/api/auth-status` checks scheduler health and its startup
`release_commit` against this checkout's HEAD. Instances are discovered from local
env files, systemd template units and the main deploy registry. Doctor does not
prove provider login or that your browser hostname/DNS/proxy works; test those by
signing in and sending a request through each provider you intend to use.

The deploy mechanism is installed automatically: `scripts/install_service.py` runs it, and a manager started as the
checkout's owner installs it itself if it is missing (logged as `deploy.self_heal`; skipped for instances, other users'
checkouts and tests). If it is still missing, Settings > Version and the Update button show "Deploy not installed" with an
Install button, and `doctor` warns. Manual fallback (idempotent, no sudo):

```bash
python3 scripts/install_deploy.py
```

Register all extra instances using `--instance NAME`. The installed deploy path
runs tests, backs up, restarts and verifies every registered instance, and rolls
back failures. See [Deploy](../README.md#deploy). An owner-triggered manual deploy
uses `python3 scripts/deploy.py --now`.

For a manual Git update, wait for work to finish first, then:

```bash
git pull --ff-only
uv sync --locked
systemctl --user restart linko-bot-manager.service
# Repeat for EVERY extra instance of this checkout:
systemctl --user restart linko-bot-manager@NAME.service
python3 scripts/install_repair.py install
sudo python3 scripts/install_worker_user.py install   # only if the worker user is installed
uv run python -m ai_manager.cli doctor
```

Pulling code alone does not update a running Python process. A second instance
(such as `kaxa`) can keep serving the old commit until restarted. Check the service
user's stable launchers after upgrading a provider. The deploy path is preferred for coordinated
checks/backups/rollback; a manual pull and restart does not provide those safeguards.

## 9. Encrypted secrets backup and restore

`scripts/secrets_backup.py` keeps an encrypted copy of the server's credential files so a lost VM can be rebuilt.
It bundles the secret files into one archive, encrypts it with the system `openssl` command
(AES-256-CBC, PBKDF2-SHA256, 600000 iterations) and writes a single file, `secrets-backup.age`.
Prerequisite: the `openssl` command-line tool (`command -v openssl`; on Debian/Ubuntu `sudo apt install openssl`).
The script fails with a clear message if it is missing. An HMAC-SHA256 tag over the file is checked before
decryption, so a wrong passphrase is reported as such and nothing is restored.
Plain keys never go to git. Only the encrypted file is committed.

By default it backs up, for each that exists: `~/.config/linko-onboarding.env`, `~/.config/linko-bot-manager.env`,
the provider logins `~/.claude/.credentials.json` and `~/.codex/auth.json` (restore also places them for `linko-worker`
and root), the Tailscale auth key `~/.config/linko-tailscale-authkey`, the GitHub token `~/.config/linko-github-token`
(plus any file named by `AI_MANAGER_GITHUB_TOKEN_FILE` / `AI_MANAGER_GITHUB_COMPANY_TOKEN_FILE` in the env file) and the
SSH deploy key for backup pushes `~/.ssh/linko-deploy-key` (+ `.pub`). Save a key under those names to have it included.
Add more paths
with `--file PATH` (repeatable) or a list file at `~/.config/linko-secrets-backup.txt` (one path per line, `#` comments).
Per-instance env files such as `~/.config/linko-bot-manager-NAME.env` belong in that list. Requested paths
that do not exist are an error; default paths that are absent are skipped with a note.

**Passphrase.** Keep it in your password manager; the script never writes it to disk, logs it or echoes it. Interactive
runs prompt for it (twice on backup, minimum 12 characters). For unattended use, set `LINKO_SECRETS_PASSPHRASE` in
the environment of that one command only.

### 9.1 Make a backup

1. Create a **private** GitHub repository that will hold only the backup (for example `linko-secrets`), and clone it
   outside the checkout, e.g. `~/linko-secrets`. Add a `.gitignore` so that only the encrypted file is tracked:

   ```bash
   cd ~/linko-secrets
   printf '*\n!.gitignore\n!secrets-backup.age\n' > .gitignore
   ```

2. From the checkout, write the encrypted file into the clone:

   ```bash
   cd ~/projects/Linko-Bot-Manager          # your checkout
   uv run python scripts/secrets_backup.py backup ~/linko-secrets
   ```

3. Commit and push **only** the encrypted file (the target repo must contain nothing else secret):

   ```bash
   cd ~/linko-secrets
   git add .gitignore secrets-backup.age
   git commit -m "Encrypted secrets backup"
   git push
   ```

**Refresh the backup whenever a key changes** (one command, then commit and push the one file):

```bash
cd ~/projects/Linko-Bot-Boss && uv run python scripts/secrets_backup.py backup ~/linko-secrets && git -C ~/linko-secrets commit -am "Refresh secrets backup" && git -C ~/linko-secrets push
```

The owner should re-run it after adding any new key (`XAI_API_KEY`, a provider login, a Tailscale or GitHub key, a new
instance); a key added after the last backup is not on a rebuilt machine. The backup is only as current as its last run. Check `git status` before pushing: a plaintext file in that repo would be a leak, so stop and fix it.

### 9.2 Restore on a fresh VM

The normal path is `python3 scripts/install_machine.py --secrets ~/linko-secrets` (Quick path, step 6), which does
the restore for you. The manual restore below is for re-running it alone.

1. Install the checkout and its dependencies as in sections 1 and 2 (stop before "Create the service environment";
   the restore supplies the env files). `uv sync --locked` must have run, since the restore uses its dependencies.
2. Clone the private backup repo (you need GitHub access to it) and check what would be written:

   ```bash
   git clone git@github.com:YOUR-USER/linko-secrets.git ~/linko-secrets
   cd ~/projects/Linko-Bot-Manager
   uv run python scripts/secrets_backup.py restore ~/linko-secrets/secrets-backup.age --dry-run
   ```

3. Restore for real. Enter the passphrase when prompted:

   ```bash
   uv run python scripts/secrets_backup.py restore ~/linko-secrets/secrets-backup.age
   ```

   Each file returns to its original path under this user's home (`~/.config/...`), mode 600, owned by this user.
   An existing file is never overwritten silently: it is first copied to `NAME.bak` (or `NAME.bak.1`, ...).
   A wrong passphrase stops with "wrong passphrase" and changes nothing.
4. Continue at section 2 for the rest of setup, skipping the env-file creation step because the restored files are
   in place. Then run `uv run python -m ai_manager.cli doctor`.

Once restored, delete the clone of the backup repo if you do not need it on this machine. Keeping it adds nothing secret,
but the passphrase is still required to read the backup.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| No env file, unset provider/audio settings | Main unit's optional `EnvironmentFile=-…` silently ignored a missing file | Create `~/.config/linko-bot-manager.env`, owner-only mode 600; fill it and restart |
| Claude missing in model picker | CLI is unavailable or the instance user is signed out | Check the provider message in Settings. Install the CLI for the service user and run `claude auth login` as that user if prompted |
| Codex “App Server transport lost” under systemd | npm/nvm Codex starts without node on the service PATH | Put a working Node executable on the service PATH and reopen Settings |
| Codex unavailable after an upgrade | Configured executable or versioned bind source disappeared | Update the instance user’s stable launcher or `AI_MANAGER_CODEX`. Apply the updated adapter once if the unit still uses a legacy bind. For an isolated worker, check its separately installed executable path |
| Main's queue waits during an instance deploy | A pending deploy holds new work while registered instances become idle | Check Settings > Version and `DATA/deploy/deploy.log` for the current phase and instance-labelled blockers. Resolve the named startup issue before retrying the deploy |
| Provider executable works but requests fail | Wrong Linux user's login, expired authorization or provider limit | Authenticate provider as service user; inspect provider's actual error; doctor startup is not a login check |
| Audio unavailable | Missing `XAI_API_KEY` or ffprobe/ffmpeg | Put key in protected service env, install ffmpeg, restart; use HTTPS on phones |
| Invalid host / request rejected | Browser hostname absent from allowed hosts | Add it to `AI_MANAGER_ALLOWED_HOSTS` without scheme/port; retain localhost; restart |
| Login doesn't stick over local HTTP | Secure cookies require HTTPS | Use HTTPS, or `AI_MANAGER_SECURE_COOKIE=0` for local development only |
| Changes after pull do not appear | Running process still has old imported code | Sync dependencies and restart; use doctor to compare startup release with HEAD |
| Another instance (e.g. kaxa) stays old | Instance omitted from restart/deploy registry | Register it with `install_deploy.py --instance NAME`, deploy or restart it; rerun doctor |
| Tasks view says "Workers run with your user's rights" | Worker user not installed (or `AI_MANAGER_WORKER_ISOLATION=off`) | `sudo python3 scripts/install_worker_user.py install`; see the worker user section above |
| Isolated worker fails with a login/authorization error | The worker user has no provider login of its own | `sudo -u linko-worker -H codex login --device-auth` / `sudo -u linko-worker -H claude` |
| Isolated worker cannot find codex/claude/node or a toolchain file | That directory was not opened to the worker | Re-run the installer with `--codex`, `--claude` or `--toolchain DIR`; check `status` |
| Service/repair stops after logout or reboot | Linger not enabled, or unit/timer not enabled | `loginctl enable-linger "$USER"`; enable main service and repair timer |
| Repair missing / inactive | Independent launcher/timer not installed | Load main env and run `install_repair.py install --conversation CHAT_ID`; confirm status |
| Repair cannot sudo / VM access denied | Agent has no root; user's groups not refreshed | Use administrator for privileged setup; grant libvirt,kvm membership for VMs and reboot; keep passwordless sudo off |
| Doctor reports env permissions or stale environment | Env file is exposed or edits were not loaded | Set owner and chmod 600, restart affected service, rerun doctor |
