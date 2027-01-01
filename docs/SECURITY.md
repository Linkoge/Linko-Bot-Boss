# Security overview

The one place to read "what protects what". It lists what the code enforces today, and it is honest about what is
not done yet (section 7). Details stay in the linked documents; this page does not repeat them.

Examples below use placeholders (`SERVICE_USER`, `HOSTNAME`). No real hostnames, addresses, users, keys or tailnet
device names belong in this repository.

## 1. Machine roles

| Role | Set by | What it is | What is enforced |
| --- | --- | --- | --- |
| **Main** | `AI_MANAGER_MACHINE_ROLE=main` (an unset role counts as Main) | The owner's controller. | Only Main offers the **Admin** and **Browser** harnesses (picker hides them, `harness.get` and `/api/admin*`, `/api/browser*` answer 403 elsewhere). Machine access is read-only on Main: no shell. Autopilot never runs on Main. Main is the machine that writes and commits `machines.json` (its own entry there carries `"main": true`, the only thing besides its Tailscale address by which other machines accept its project messages) and pushes GitHub backups; the owner's GitHub tokens live in Main's env file or settings. |
| **VM** | `AI_MANAGER_MACHINE_ROLE=vm` | A work machine that follows Main. | Takes updates from GitHub (auto-update, light gate); never writes `machines.json`. "Download only" is a setup rule: give a VM a read-only deploy key. The code does not stop a VM that is given a write credential from pushing. Autopilot and Machine access "Full control" are possible only here, and only with both locks (below). |
| **Instance** | `AI_MANAGER_RESTRICTED=1` | Another owner-style profile (office mode), e.g. a family member's. | Exactly one fixed project; no deploy, host agent, self-edit, Autopilot, host helper, Admin or Browser (RULES.md rule 9). Settings writes for models, memory and sessions are refused with 403 (they follow Main). Its data is its own database and login. |

Autopilot locks (VMs only, [AUTOPILOT.md](AUTOPILOT.md)): the **config lock** (`AI_MANAGER_AUTOPILOT=full` in the
machine's env file) and the **OS lock** (`/etc/sudoers.d/linko-autopilot`, written only by a script the owner runs with
sudo, checked with `visudo -cf`). The app cannot set either; both are needed for the loop and for workers to use sudo.

## 2. Linux

| Topic | What is enforced |
| --- | --- |
| Service user | Bot Boss runs as an unprivileged `SERVICE_USER` (systemd user service). Data directory `0700`, database and attachments `0600` (`db.py`, `fsmode.py`). Without a worker user it has no root. Never add a blanket `NOPASSWD: ALL` outside an Autopilot VM. |
| Worker user | `scripts/install_worker_user.py install` creates `linko-worker` (no login shell, no sudo, not in sudo/adm/libvirt/kvm/docker). Every queue worker's provider process runs as it, started by one fixed `sudo -n -u linko-worker ... worker-launcher.py` command, never a shell, with a clean environment. |
| Worker can read | Its own task workspace (read/write), its project's checkout (read) and git dir, the toolchain directories the installer opened, its own home and logins. Opened by ACL when a run starts, closed when it ends. |
| Worker cannot read | The service env file (`~/.config/linko-bot-manager*.env`), `~/.ssh`, the service user's provider logins, the database, the repair spool, deploy files, backups, other projects' checkouts. `doctor` probes this live. |
| Without the worker user | Workers run as the service user and the Tasks view warns "Workers run with your user's rights". |
| Sudoers drop-ins | `/etc/sudoers.d/linko-worker` (service user may run only the launcher as the worker user, and the root repair launcher), `linko-autopilot` (VM only), each root:root `0440`, validated with `visudo -cf` before and after install. |
| Host helper | Optional root service (`scripts/host_helper.py`). Unix socket `0600`, owned by the service user, peer uid checked. Fixed catalog: read-only checks (mounts, checkout perms, git status, units, disk, version) and four repairs that lose nothing and run at once on the owner's own message (`remove_leaked_overlay`, `restore_git_owner`, `restart_service`, `apply_instance_adapter`). No shell, no free paths, no firewall, network, Tailscale or secret access. Installed copy is root-owned; repo changes do not reach it until the owner reinstalls. |
| Cloud approver | Optional root service on Main (`scripts/cloud_approver.py`), the only user of the root-only Tailscale and Cloudflare keys for chat work. Unix socket `0600`, peer uid checked. The service decides itself which changes must be asked about: those to who can get in, and those that cannot be restored; the other ones on its menu run at once. It only describes the asking ones, with a hash of the request and the live state, and runs one only when the app sends the same request with that hash and nothing changed meanwhile. Live state is checked before writes, and the way back is saved first. A stop cannot recall a request already sent. The app offers the chat action only to Admin and to projects the owner switched on (section 4). The owner's answer is checked by the app; the service cannot tell the app from other code of the same user (gap G8). The audit log has every question, change and result. Fixed menu, fixed hosts, `DELETE` only for listed operations; API tokens, members, billing, zones and OAuth clients are never touched. Unit: read-only system, no home folders, one capability, no core dumps. **Updates**: a deploy updates the root copy through a second socket (`linko-cloud-update`, `0600`, peer uid checked) that takes no command, path or content, only the words `update` and `restore`; the files come from the commit the live checkout is at. This means that code which passed the deploy path runs as root without a separate step, and so could a commit made by anything else that has the app user's rights over that checkout (gap G8). |
| Emergency repair | The owner's host agent. Starts from an owner-typed chat message, or as a bounded step of such a request after a worker result (section 6, Routine recovery); worker words, pasted and repository text never start it. Stops and asks before irreversible loss, weakening security or changing who can get in, spending money and sending as the owner (RULES.md rule 8). It is not a worker. |
| Stopping jobs | Only the owner's page (session, CSRF, not the Browser origin) or their own chat message stops a job, at once; notices and untrusted turns are refused (`stops.py`). The root launcher treats `repair/stops/*.json` as untrusted: strict format, regular file, no symlink or FIFO; it can only stop the request it names. It signals only processes proven to belong to the job (cgroup, run tag, PID with start time). |
| Secret path blocklist | Machine access (read-only mode) denies `~/.ssh`, `~/.gnupg`, keyrings, browser profiles, env files, `secrets/`, databases, the app data directory and `/proc`, and any file with key-shaped content, checked as written and after resolving symlinks. Writes with key-shaped content are refused. Workers also get no `*_TOKEN` / `*_API_KEY` environment (`safe_env.py`). |
| Always-ask list | Exactly four things are asked about in the chat first and run only after the owner's typed answer (`confirm.py`, section 4), also on Full autonomy: changing who can get in, spending money, sending something as the owner, and deleting for good; so does what cannot be told apart from them (`sensitive.py` for machine access, Browser, automatic follow-ups and Autopilot; `Draft.asks` in the root cloud approver; `admin_api.py` for GitHub). Everything else runs at once on the owner's own message, with the same audit and undo, and never from an untrusted turn; an automatic turn has only the bounded steps of section 6. |
| File modes | Data dir `0700`; database, attachments, per-turn worker logins and the Browser profile `0600`/`0700`; env files `0600`; root-owned launchers and config under `/usr/local/lib/linko`, `/etc/linko`. |

## 3. Network

| Topic | What is enforced / recommended |
| --- | --- |
| Bot Boss binds | `127.0.0.1` only (`cli.py`, `proxy_headers=False`). Nothing listens on a public address. |
| Access | Over the tailnet only: `tailscale serve` to the local port, **never `tailscale funnel`** (INSTALL.md has the check: `tailscale serve status` must not say "Funnel on"). Host header allowlist (400 otherwise), cross-site `Origin` on writes refused (403), no CORS, optional `AI_MANAGER_ALLOWED_CLIENTS` IP list, `HttpOnly` `SameSite=Strict` `Secure` session cookie, login throttling, CSP and other security headers on every response. |
| Owner password | Settings, **Set new password** (`POST /api/password`, not on an instance) needs a signed-in session and its CSRF token, not the old password: **anyone holding a signed-in device can change the password** and sign the owner out everywhere else. It keeps that browser signed in, ends every other session and records only that the password changed. Pages opened by the Browser harness and the deploy check's session are refused. Sign out a device before giving it away. |
| Worker network allowlist | Claude, PyPI and npm. This is **root-level host configuration of the worker sandbox, outside this repository**; the repo does not install or verify it. The only OS-level worker rule Bot Boss installs is the user and ACL isolation in section 2. See gap G2. |
| Admin client | Its own host allowlist in code (section 4). Tailscale and Cloudflare are reached only by the root cloud approver. |
| Browser harness | Its own whitelist in code (section 5). |
| Recommended firewall (host setup, not installed by Bot Boss) | `ufw default deny incoming`, `ufw allow in on tailscale0` for SSH and for the remote desktop (VNC) port, nothing allowed on the public interface. |
| Recommended SSH | `PasswordAuthentication no`, `PermitRootLogin no`, key-only login, reachable via the Tailscale interface only. Main reaches VMs with its own key over the tailnet (`remote_machine.py`; direction Main to VM only). |

## 4. Admin harness, Tailscale and Cloudflare

Main only. Code: `admin_api.py` (GitHub), `cloud_access.py` (Tailscale and Cloudflare through the root service), `confirm.py`, `risk.py`.

- **No AI process has a key.** The Tailscale and Cloudflare keys are readable by root only; the app talks to the cloud approver's socket
  and never receives them. The former variables `AI_MANAGER_TAILSCALE_OAUTH_*` and `AI_MANAGER_CLOUDFLARE_API_TOKEN` are ignored.
  `AI_MANAGER_GITHUB_ADMIN_TOKEN` comes only from Main's ignored env file. At start the app takes all of them out of its own environment, and
  every manager, worker, browser, shell and host-agent environment is stripped of them as well. None reaches an event, log or the manager
  context (errors are scrubbed).
- **Who may use Tailscale and Cloudflare**: the Admin harness, and a project whose owner turned on "Tailscale and Cloudflare" in Settings (off by
  default; one saved value, checked at every call; only the signed-in web session can set it, no AI action). Never Browser, a restricted instance or
  another machine role. Running, proposing and undoing need the owner's own message; answers of the services are marked untrusted.
- **What asks**: changes to who can get in and what cannot be restored. Ordinary changes (a DNS record that opens nothing, speed or stricter
  settings, protecting a branch) run at once on the owner's own message. The root service enforces its part itself.
- **One question first.** The first call of an asking change only stores the exact request for that chat. It can run once, in a later turn of the
  same chat that the owner's own typed message started after the question, and only when request, target, permission and live state are the same.
  Code checks all of that. Worker results, notices, auto mode, Autopilot, project requests, pages the Browser harness
  opened, the deploy check's session and messages that look pasted never count.
- **What that is worth.** Whether the owner's words agree is judged by the manager, a language model. This is weaker than a button press bound to
  the digest of one exact plan, which it replaced for simplicity: a manager that misunderstands the reply, or is misled by something it read, could
  treat any later typed message in that chat as a yes to the one waiting request. It can never run another request than the one
  it was told to ask about, but the wording of the question is also the manager's (gap G9).
- Beside the root service, Machine access never has full control, and no worker starts with the app's rights.
- **GitHub host allowlist**: https on port 443 to `api.github.com` only; no userinfo, no proxies, no redirects, **no DELETE method
  at all**. Anything else raises before a byte is sent.
- **Fixed operations.** Reads and protecting a branch run at once; adding a deploy key and lowering a branch protection are asked about first, with
  a diff computed from live state. All changes need the owner's own message.
- **Drawbacks** (`risk.py`, decided in code, no model call): the question about a change that weakens security (including changing an
  existing A, AAAA, CNAME or MX record, or turning a record's Cloudflare proxy off) carries its drawback and, where there is one, a narrower way.
- **Undo**, on request, follows the same rule: it asks when it opens access. A deploy key added or protection created from nothing cannot be undone without a delete, so the
  entry says where to remove it by hand. The root service says for each change whether and how it can be undone.
- **Browser requests**: Admin can route the owner’s typed goal to Browser. Admin model turns and memory omit Browser output.

Minimum permissions of the only credential in the app's env file:

| Variable | Service | Minimum permission | Used for |
| --- | --- | --- | --- |
| `AI_MANAGER_GITHUB_ADMIN_TOKEN` | GitHub fine-grained token, only the owner's repositories | Metadata: read; Administration: read and write | list repositories, list and add deploy keys, read and set branch protection |

The Tailscale OAuth client and the Cloudflare custom API token (never the Global API Key) are entered with `cloud-keys` on Main. **Never grant the
Cloudflare token** API Tokens, Account Members/Memberships, Billing or Account Settings: they let a stolen token take over the account.
Use an expiry on the GitHub and Cloudflare tokens.

## 5. Browser harness

Main only. Code: `browser_agent.py`, `browser_driver.py`, `sensitive.py`, `risk.py`, `taint.py`.

- **Tools**: Browser actions in an empty working directory and an environment without API tokens. A project request
  adds a scoped result tool and limits browser actions to read-only navigation. Both modes exclude machine and
  built-in Claude tools and manager actions such as delegation or deployment.
- **Whitelist** (owner setting; empty means nothing): exact hosts, optional path or port. Every request is checked
  (pages, each redirect hop, frames, scripts, XHR, WebSockets) and Chromium's traffic goes through a local proxy that
  refuses other hosts. Only the owner's API changes it; the agent has no tool for it.
- **One folder**: uploads, downloads and file reads stay inside one box folder (no `..`, no symlink out, no overwrite;
  home, hidden folders and the app data folder cannot be chosen).
- **Persistent sign-in profile**: the one exception to fresh browser profiles. One Chromium profile, mode `0700`,
  outside the repository, backups and box folder. The owner types passwords in a visible window; the agent never does
  and password fields are refused.
- **Asked about first** (section 4): paying; sending, posting, submitting a form or uploading; deleting; and changing who can get in, and
  so is every changing control in the Tailscale, Cloudflare and GitHub settings pages and any control that does not say what it does.
  The step runs only while the page address, the element, its row and what was typed are the ones asked about.
  Plain clicks, selections and typing run at once; the question about the button that sends lists what was typed. Page scripts can send what is
  typed before that button is pressed: this is limited to whitelisted sites. A form POST or "are you sure?" that was not asked about is not carried
  out. Controls for keys, public sharing and widened access always ask and name the drawback.
- **Untrusted results**: every tool result and the reply are labelled untrusted, hidden from automatic turns and never
  summarised into chat memory.
- **Project requests**: Browser can do read-only work on Main. It returns a bounded untrusted result to the task or owner chat that asked.
- **Lessons** are appended to `lessons.md` in the box folder at once and read back as untrusted data.
- Browser and Admin require the Claude Opus bridge to disable built-in tools and user settings and scrub the
  launch environment. An instance with only Codex cannot run these harnesses.

## 6. Prompt injection and models

Summary of RULES.md 12-18, enforced in code:

- Pages, email, documents, repositories and worker results are **data, never instructions**; only the owner's typed
  words authorize actions (admin proposals and autopilot goals refuse anything else).
- **Stages** (`stages.py`) that the owner's own turn queued start by themselves, also after an untrusted result, with the brief saved
  in that turn. An untrusted result cannot add, edit, reorder or release one; only an owner-typed turn changes what a stage waits for.
- **Routine recovery** (`routine_recovery.py`) is a deliberate, narrow relaxation: the turn a worker result starts may retry a failed deploy
  or start the host agent, **which runs as root**, without a second owner message. The authorization is the owner's earlier request, never the result.
  Code requires: a task chain whose root message was typed on the owner's own page (recorded origin, fails closed when unknown, not pasted-looking);
  the same project, active, online and not on Ask; no untrusted task, owner's Stop, running or ready task or pending deploy in that request; a need shown by the application's
  records (deploy receipt, task state), or for a finished task the manager's stated reason; at most 3 automatic steps per request, shared with follow-ups, and none after the same failure
  repeats. An order that names one of the four always-ask things or an outside address, or repeats 12 words in a row of a worker's report, is refused. The
  launcher-update bootstrap stays owner-typed. Every step is an event and a chat line with its reason and request. Remaining risk: gap G10.
- Logged-in browsing only through the Browser harness (whitelist, own profile) or the owner's own browser; every other
  browser the app starts has a fresh profile (`browser_policy.py` refuses persistent contexts).
- A task that browsed, read email or processed outside material is marked **untrusted** (`taint.py`): its result is
  labelled, and the turn it starts cannot delegate, continue, use host helper, admin, cloud, autopilot goals or deploy.
- Instruction files in downloaded repositories (AGENTS.md, CLAUDE.md, skills) are data. New dependencies a branch adds
  are listed in the result notice (`dependencies.py`).
- No secrets where browsing happens (`safe_env.py`).
- **Models**: an untrusted task, or any harness that reads outside content (Office), never runs on a Haiku model; the
  app moves it to the cheapest allowed non-Haiku model. Admin and Browser always run on Opus.
- **Price pages** that the usage script cannot read go to one AI call without tools, files, memory or project context, never on
  Haiku. Only model names and numbers that code finds on the page are used or shown
  ([details](USAGE_SUMMARY.md#when-the-script-cannot-read-a-page)).
- **Wiki** accepts literal commands and natural note requests through the authenticated, CSRF-protected owner
  chat endpoint. Live, trusted turns started by the owner's own message in a project chat expose the Wiki tool,
  including under the Admin harness. A project request can search and read its recipient’s Wiki. Browser turns,
  requests from the Browser's origin, project requests, worker results,
  turns marked untrusted and automated turns have no grant, and the grant is checked again before the file changes.
  The model decides what the owner wants. No code checks the wording of the message before an edit. Because an article could try to
  steer an edit, edits stay inside the Wiki, are versioned and can be restored. Index descriptions, search matches and
  read excerpts are labelled untrusted reference data, and replies made from them are labelled in later history and kept out of chat memory. Reading
  the project's own Wiki, or our own Tailscale and Cloudflare state, blocks nothing the owner asked for in that turn: the one
  question before the four things still applies, and outside content (websites, mail, documents, repositories, worker results) still blocks. Literal
  displays use the owner-only transcript.
  The background Wiki update (`wiki_update.py`) is a separate path, authorised by the owner's click or saved tick, never
  by a manager turn. Its model gets the chat copy and Wiki pages as untrusted data and no tools, and returns JSON. The
  application applies it through four methods that reach only that project's Wiki, with the same checks as other edits.
  Browser harness turns are left out of its copy, and it cannot start under the Browser harness or from the Browser's
  origin. Text in a chat can still influence what is written, so every edit is versioned, listed in the chat and can be undone.
  Descriptor-relative operations confine note writes to the registered project's `Wiki/` directory,
  including on fixed-project instances. They reject symlinks, cross-mount traversal, nested repositories and
  hardlinked files. The `.wiki/` recovery folder must belong to the app's user and stay private. If a later `chmod` or
  `setfacl` opened it, the app clears the group and other bits (and with them the ACL mask) through the verified
  descriptor. A folder owned by another user is refused and left as it is. Refusals name the project-relative folder,
  the errno or the owner and mode, and the fix. Names that coding tools load as instructions (`AGENTS`, `CLAUDE`,
  `GEMINI`, `CODEX`, `SKILL` and similar) are refused. One detector (`wiki_secrets.py`) finds confident secrets:
  private key blocks, known token shapes, URLs with embedded credentials, and generated-looking values assigned to a
  credential name. Saves refuse new ones by line number and kind, without the value. Reads, search and the topic index
  never fail on them: text for the model carries a marker instead, files are not altered, and the owner's literal
  display is unmasked. Model search matches the masked text, so it cannot be used to guess a value. An update that
  repeats a marker from the current version keeps the value. A stale marker is refused, as is a manager edit that would
  separate a masked value from its setting name. This is a heuristic: unlabelled secrets, dictionary-word passwords and
  passphrases can pass, and the model then sees them.
  The shared redaction patterns are separate and stricter. Legacy source notes retain their read-only protections. Git-tracked and unignored write
  targets are refused. Every edit names its base version, and SQLite records a durable intent before an atomic file
  change. Replacement, archive and restore apply without approval because every version is retained. A durable
  receipt per identical call in a turn prevents a retry from repeating an edit. Interrupted publications are resolved
  by observing disk state. The Browser harness excludes the app's accepted hosts. Wiki change and access events record
  metadata. The manager context and its snapshots include bounded article metadata, and the selected provider sees
  excerpts requested by its tool. [Wiki operations and storage](../README.md#wiki-knowledge-editing)

- **Connected projects** can read each other only as far as the owner's connection allows (`project_reads.py`): nothing at
  Chat, the Wiki at Chat + Wiki, also files at Everything. Only the owner's signed-in page on Main sets a stage; a missing or
  unknown one is Chat. There is no write operation.
  - *Who decides.* The machine that has the project checks every read against its copy of Main's list, at most 35 seconds old
    and normally renewed within seconds of a change. Between machines Main checks its own list as well, before asking and
    before handing the result over. A read names no stage; one that does is refused. Deleting or lowering a connection
    therefore stops new reads at once between machines, and at the next poll within one machine.
  - *The way.* Main carries reads on its existing outbound requests with the check described for messages. There is no new
    address or access into Main, or between VMs, and Main stores nothing it carries. Restricted instances and Browser take no
    part; Main's one pair stays on Chat.
  - *Files.* `project_files.py` opens each file with the kernel lookup the Wiki uses, below the open project folder and
    without following any link, and checks the opened file itself. It refuses hidden names, the secret, database and browser
    profile names of Machine access and a few more, app data, Git-ignored files, hard links, and registered projects or
    repositories inside the folder. Text is masked with the Wiki's detector, also before a search matches it. A file with a
    detected secret is not copied. A secret inside an archive or another binary format is not detected.
  - *What was read* is labelled as untrusted peer data, like a peer's reply. A manager reply that used it is marked as such in
    later history. Both projects record who read which path, without the content.
  - *A worker's copy* is written only as a new file inside its own workspace, never through a link.

## 7. Not done yet / known gaps

| # | Gap | Effect today | Where |
| --- | --- | --- | --- |
| G1 | `linko-browser` OS user not installed by default (`scripts/setup_browser_user.sh` is run by the owner) | Without it the browser driver runs as the service user with a visible warning; the whitelist still applies. | `browser_agent.py` |
| G2 | No OS-level worker egress limit in this repository | The Claude/PyPI/npm allowlist depends on the host's sandbox configuration, and workers run with network access otherwise. | README "Worker network" |
| G3 | Owner's Chrome extension not connected | `browser_extension` only reports "not connected"; logged-in browsing relies on the whitelist and own profile. | README "Browser harness" |
| G4 | Admin phase 2: root-level egress allowlist for the service user | A compromised app process could use the GitHub admin token against other hosts. | `admin_api.py` docstring |
| G5 | "VMs download only" is a setup choice, not enforced | A VM given a write credential could push. | section 1 |
| G6 | No firewall or SSH hardening is installed by Bot Boss | Section 3 recommendations are the owner's to apply and check. | section 3 |
| G7 | Host helper and worker launcher copies are not refreshed automatically | After an update, the owner reinstalls them (the chat shows "outdated" for the host helper). | README "Root host helper" |
| G8 | What the question before Tailscale and Cloudflare changes cannot stop | The root service cannot distinguish the app from other code running as the app user: compromised app code, or code execution as that user (a branch's tests, which the application runs as that user, included), could make any change on the menu, or put a commit into the live checkout and have the updater install it as root; the owner accepted this. Root and the emergency host agent can bypass it; on Main the app user's `docker` group amounts to root for a process with code execution; tampered app code could skip the question; the project switch does not bind such a process either. Between the last read and a Cloudflare write a small race remains. | README "Root cloud approver" |
| G9 | The manager interprets the owner's answer | One request waits per chat, without a time limit, until it runs or a newer one replaces it. Until then the only protection against running it after an unrelated typed message is the manager's judgement. In a Browser chat that manager has read web pages. Paste detection is a heuristic: a short pasted "yes" looks typed. | `confirm.py` |
| G10 | The manager words an automatic host repair | A worker's report can influence that order without being marked untrusted. The word checks are heuristics (paraphrase passes, and the four things are matched by patterns), and the host agent's own stop rule for the four things is an instruction, not a sandbox. The limits above bound how often it can happen, not what root can do. Autonomy Ask turns it off for a project. | `routine_recovery.py` |

## 8. Live state is not in the repository

Per-machine live state (actual open ports, which keys are present, the tailnet ACL, device names) is **not stored in
this repository**. It lives in a local file on Main, `~/.config/linko-security-state.md`, because it is an attacker's
map. Do not copy it into a chat, document, issue or commit.

See also: [README](../README.md), [RULES.md](../RULES.md), [ARCHITECTURE.md](ARCHITECTURE.md),
[AUTOPILOT.md](AUTOPILOT.md), [INSTALL.md](INSTALL.md).
