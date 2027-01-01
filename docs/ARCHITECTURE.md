# Architecture overview

A short, plain-language map of how the application works, for the owner and for new agents. [README.md](../README.md)
stays the detailed reference; this page links to its sections instead of copying them. It describes the code as it is
now. For what protects what, see [SECURITY.md](SECURITY.md).

## 1. Big picture

```
owner ──chat──▶ manager ──delegate──▶ worker queue ──▶ checks ──▶ merge ──▶ deploy ──▶ GitHub backup
```

1. **Owner** talks to the **manager** in a chat (a web page/PWA, `ai_manager/static/`).
2. The **manager** is an AI turn (Codex or Claude) that reads project state and acts through a fixed set of actions
   (delegate a task, read history, To-Dos, deploy, ...). Code: `ai_manager/chat.py`, `codex.py`, `providers.py`.
   At thread start, the Codex transport serializes dynamic tools, including `wiki_note` for direct project owner
   turns (Admin included) and optional autonomy tools, in canonical format with an explicit `type`. The manager
   fingerprints the declarations for thread reuse. The Claude transport passes the same declarations to its MCP bridge.
   Wiki refresh runs off the chat loop with a bounded wait. A bounded topic index enters the persisted manager
   context snapshot and its deltas, with a `write_problem` when saves would fail. Existing notes always open.
   Confident secrets in them are masked in text for the model (`wiki_secrets.py`), and only new ones are refused on save. Full context after
   compaction includes the refreshed index.
3. A delegated job becomes a **task** in that project's **queue**: one running task per project, strict order, different
   projects in parallel; on Main the manager starts independent work beside its project's running task by its own judgement, and so does the **parallel send** button
   (at most 3, merged one at a time, conflicts redone on main; README [How work runs](../README.md#how-work-runs)). Holding
   Send uses the **fast lane** (`fast_lane.py`): a plain order without a manager turn, suites or repair rounds, with Undo.
   On Main, Tasks → One by one saves `one_by_one:<project_id>` in settings. The portfolio and manager context
   expose the active projects. The board and `Tasks._claim` ignore fast priority and parallel starts for those projects
   without changing saved flags or pairs. `Database.transaction` clears the setting at commit when no running or
   unheld, due queued work remains. Retry delays count as queued work.
   On Main, `tasks.parallel_with` optionally narrows the parallel flag to a JSON list of approved IDs. `Tasks._claim` requires the first partner to be running and checks every other running ID before an early start. The queue keeps its original timestamps.
   `tasks.prerequisites` is a JSON list of task IDs. `Tasks._claim` skips a task until all of them are done and merged
   (`stages.py`), so the manager can queue every stage of an owner's request at once. Nothing else is stored: a card's
   reason and the release after a continued prerequisite follow from those tasks' own rows.
   The **worker** gets its own Git worktree and branch, edits, adds permanent tests and commits.
   Code: `ai_manager/core.py`, `orchestration.py`, `runner.py`, `pipeline.py`, `first_commit.py` (main without a commit).
4. The application independently runs the **checks**, including the project's permanent tests and fixed smoke suite.
   Workers use focused development tests and can reproduce the light gate with `scripts/worker_check.py`. A failure
   goes back to the existing worker thread as a **repair round**, at most 5, then the task stops and reports.
5. Passing work is **merged** to `main`, then **deployed** (full tests, health check, rollback on failure). Code:
   `deploy_auto.py`, `deploy_setup.py`, `git_commands.py`.
   **Database safety in a deploy** (`scripts/deploy.py`, `ai_manager/deploy_health.py`, `ai_manager/db.py`): the deploy
   never writes to a live database. Its logged-in health check asks the running app (Main and every instance) for a
   60-second session through `POST /api/deploy/health-session`, which answers only a direct loopback caller without proxy
   headers that presents the secret the app stored in its own `settings` table at startup (the deploy reads it read-only);
   the app deletes that session again (`.../close`). The deploy's test run gets a disposable `AI_MANAGER_DATA`, never the
   live one. `synchronous=OFF` (the suite's `AI_MANAGER_SQLITE_SYNCHRONOUS`) is honoured only for a database under the
   system temp directory; a live service always runs `FULL`. If the first backup fails the integrity check and every
   `PRAGMA integrity_check` line concerns `sessions` or its index, the deploy goes on; once the service is stopped it keeps
   the damaged file (`backups/<id>/damaged.sqlite3`, `<instance>/damaged.sqlite3`), recreates `sessions` empty with the
   same schema in place, re-checks, and logs `sessions table rebuilt; everyone must log in again`. Any other damage
   stops the deploy as before.
6. Each project is **backed up to GitHub** by the application. Code: `github_backup.py`, `github_sync.py`,
   `github_projects.py`.

Rules for agents live in [RULES.md](../RULES.md). Details: README
[How work runs](../README.md#how-work-runs), [GitHub backups](../README.md#github-backups),
[Deploy](../README.md#deploy).

Other components worth knowing:

| Part | Files |
| --- | --- |
| Web server and API (FastAPI) | `ai_manager/web.py`, `auth.py`, `compress.py` |
| Database and migrations | `ai_manager/db.py`, `history.py` |
| Settings and paths | `ai_manager/config.py`, `model_settings.py` |
| Worker isolation (separate Linux user) | `ai_manager/isolation.py`, `acl_repair.py`, `fence.py` |
| Auto mode and follow-ups; deploy retry and host repair within an owner request | `auto_mode.py`, `followups.py`, `routine_recovery.py` |
| Stages of one owner request: prerequisites, their reasons, the request as context | `stages.py` |
| Autopilot (goal loop on a dedicated machine; off by default) | `autopilot.py`, [AUTOPILOT.md](AUTOPILOT.md) |
| Chat memory and compaction | `chat_memory.py` |
| Wiki reference context, owner-directed editing, history and publication | `wiki.py`, `wiki_index.py`, `wiki_source.py`, `wiki_files.py`, `wiki_secrets.py`, `wiki_errors.py`, `wiki_migration.py` |
| Wiki update from a saved chat copy (Add to Wiki, the tick beside Compact) | `wiki_update.py`, `static/wiki-updates.js` |
| Harnesses | `harness.py`, `harnesses/` |
| Browser harness (whitelisted browsing, owner sign-in and persistent profile, box folder) | `browser_agent.py`, `browser_driver.py` |
| Admin harness: GitHub access | `admin_api.py` |
| Project Connections, owner provenance, journal of requests (`start`, the owner's goal) and manager messages (`send`, rows with a `thread`, no authority), Main outbound exchange, task waits | `project_messaging.py`, `static/connections.js`, `machine_projects.py`, `chat.py`, `core.py`, `scripts/project_message.py` (live check on the host) |
| Tailscale and Cloudflare in the chat (project switch) through the root service | `cloud_access.py`, `scripts/cloud_approver.py`, `scripts/cloud_vm.py` (the job that connects a VM), `scripts/daily_check.py` (Main's daily check), `scripts/root_update.py` (a deploy updates the installed service) |
| The one question in the chat before the four always-ask things: what waits, and who can answer | `confirm.py` |
| What a connection's stage lets a project read: checks, tool and Main's relay; safe read-only file access and a worker's copy | `project_reads.py`, `project_files.py`, `project_messaging.py` (`Bridge.relay`) |
| Quick-switch directory collected and distributed by Main's project messaging poll, read locally on each machine | `machine_projects.py`, `project_messaging.py`, `machines.py`, `static/machine-menu.js` |
| Owner-only project rename. Main performs the GitHub change, and the hosting machine applies the checkout and path changes. Both sides journal the operation for safe retries. | `project_rename.py`, `github_projects.py`, `machine_projects.py`, `db.py` |
| Setup notices above the chat | `static/host-helper.js` |
| Drawbacks of security-weakening Admin and Browser actions, pasted messages | `risk.py`, `browser_agent.py` |
| Instances registry and per-instance settings | `registry.py`, `instance_models.py`, `code_view.py` |
| Usage by minute and day, prices, weekly allowance and Main archive | `usage_base.py` (start date, stamps), `usage_summary.py` (from records), `usage_ledger.py`, `usage_protocol.py`, `usage_sync.py` (collection), `usage_peer.py` (what a machine hands to Main), `usage_fleet.py` (Main's directory of installations: slots, groups, names), `usage_session.py` and `usage_correction.py` (resumed sessions), `usage_logs.py` and `usage_recovery.py` (details from session logs), `usage_detail.py` (Main's minutes), `usage_view.py`, `usage_weekly.py`, `usage_prices.py` (reads the pages), `usage_price_reader.py` (AI help and notices), `usage_archive.py`, [Usage accounting](USAGE_SUMMARY.md) |
| Manager repository reads; a short reference for an exact repeat within a turn | `repository.py`, `turn_reads.py` |
| Internal per-turn token diagnostics | `token_diagnostics.py`, [Token diagnostics](TOKEN_DIAGNOSTICS.md) |
| Health, doctor, emergency repair | `doctor.py`, `recovery.py`, `scripts/emergency_repair.py` |

## 2. Environments

One copy of the code can serve several **instances**. Each instance is only settings: its own data directory (database,
login, workspaces), port, systemd unit and env file. There is no per-user routing inside the app; each instance has
one owner login. See README
[Multiple instances](../README.md#multiple-instances-and-the-restricted-work-instance).

- **Main**: the owner's instance, reached over Tailscale, with the full UI (projects, tabs, harness panel, usage,
  deploy, GitHub, Compact/Archive).
- **Other instances** (for example **kaxa**): each is a *restricted instance* with its own database and its own login
  on a website address. They run in **office mode**: `/api/auth-status` reports `office` and the UI is one clean chat
  screen (project row, tabs, harness button, usage display and the Compact/Archive menu items are hidden by CSS only;
  server-side restrictions are the real protection). Chat, voice, attachments and automatic background compaction keep
  working. Office mode has **multiple chats** inside its one project (see [Office chats](#6-office-chats)).
- **Environment picker.** In Main's harness panel (the ☼ button), an *Environment* selector lists Main plus every
  instance in the deploy registry (`DATA/deploy/installed.json`, `instances`). For an instance it sets that
  instance's manager harness, autonomy and manager model/effort by writing into the instance's own
  `manager.sqlite3`; the instance reads them at its next manager turn, with no restart. If the database cannot be
  opened the panel says so and changes nothing. Code: `ai_manager/instance_models.py`; see
  [Harnesses](../README.md#harnesses), "Environments (Main only)".
- **Access switch.** For an instance (never Main) the same panel has **Disable access** (after a confirmation
  dialog) and **Enable access** (at once). Main writes the `access_disabled` flag into the instance's own `settings`
  table and deletes its sessions; the instance's request middleware reads it (cached ≤ 2 s) and then answers every
  request with only `Error 69` (HTTP 503), and a watcher stops its running chat replies. Data and password are
  untouched. The deploy health check accepts that answer for a disabled instance. Code: `ai_manager/access.py`.
- **Settings publication.** Main publishes shared favorites and picker visibility to registered instances. Legacy
  model and compaction settings continue syncing until local provider routing is configured on Main or the target.
  The target service handles default changes and resets through its authenticated Settings endpoints. The
  `model_choice` record holds the provider default alongside exact manager choices and Automatic worker preferences.
  Legacy worker pairs and pools retain their provider. An authenticated readiness check uses the service user's
  manager runtime and the ordinary worker launcher detected in that instance.
- **Main's access to instance databases.** The instance's own startup chmods (data dir 0700, database 0600) go through
  `ai_manager/fsmode.py` `private()`, which keeps named ACL entries and the mask, so Main's `u:codex:rw-` grant on an
  instance database survives instance restarts.
- **Registration and isolation.** Instances are registered in the deploy registry (created by the install/provision
  scripts, see [INSTALL.md](INSTALL.md#6-optional-extra-instances)). An instance running as another Linux user sees the
  code only through a root **host adapter**'s bind-mount list (outside the repo). Every top-level path the app reads
  at runtime must be in that list and in `RUNTIME_PATHS` (`ai_manager/code_view.py`); deploy and doctor check it before
  a restart. A new top-level runtime directory therefore needs the host adapter updated too.

## 3. Harnesses

A **harness** is a folder (`harness.json` + a prompt file) that decides the prompt and the allowed manager actions (never the
autonomy). Built-ins live in `harnesses/`; the owner can add more in `AI_MANAGER_HARNESS_DIR`.

- **Manager harness**: **Zero** (`zero`, the only built-in manager and the default): natural tone, a short essential
  prompt on top of RULES.md, and every manager action. Feature brainstorming, comparison and design decisions stay
  discussion until implementation is clearly requested; authorized work proceeds within scope without redundant permission
  requests, subject to the one question before four things (who can get in, money, sending as the owner, deleting for good) and the safety, visual and autonomy rules. Safety is the autonomy level plus
  the code-level guards. The
  old Linko manager is archived in `harnesses/archive/linko-manager` and a saved `linko` selection falls back to Zero.
- **Worker harness**: **Coding** (the only one so far): worktree, permanent checks, repair rounds, then merge and deploy
  by the application. Each task records its harness once, when it is created.
- **Autonomy** (independent of both harnesses; the owner's saved choice, else `finish_request`): `ask` (report and wait) or `finish_request` (bounded follow-ups plus auto mode, jobs/day limit) per
  scope; `full` for the whole machine, VM only (Autopilot loop, own bug fixes, machine access, jobs/tokens per day;
  `ai_manager/autonomy_level.py`).

No harness can change what the code enforces (checks, merge/deploy by the application, restricted-instance
rejections). Details: README [Harnesses](../README.md#harnesses). Code: `ai_manager/harness.py`,
`ai_manager/static/harness.js`.

Audit of the prompts, rules and harness code against Anthropic's harness guidance (report only): [HARNESS_AUDIT.md](HARNESS_AUDIT.md).

## 4. Chat memory

Ordinary manager dispatch in `ai_manager/chat.py` reads the conversation's `chat_context_choice:<id>` setting at
dispatch. Full reuses a compatible native thread. A numbered choice starts a fresh thread for each turn and
tags its schema so a later Full turn rebuilds from active history. Replay applies the existing scope and trust
filters, the selected message count, and a 64 KiB history budget. Outstanding tasks are still available through
the task tools, with references to unfinished work in rebuilt prompts. A worker result carries its verified owner
request separately so an automatic turn can follow the right task even after compaction. Browser and scoped
project-message turns use their own dispatch paths.

**Compaction** in `ai_manager/chat_memory.py` turns an old chat into a summary and a few memory items.
It reads its own transcript independently of the rolling context selection.

**When it runs.** One click on **Compact** in the chat menu, or automatically once the chat passes the token threshold
(default 150,000 tokens, estimated as characters / 4; allowed 10,000 to 1,000,000). It runs as a **background job**,
one per chat, never during a running manager turn; the chat stays usable and shows "Compacting chat in the
background...". Messages sent meanwhile stay after the summary.

**What happens.**

1. The **full chat is archived first** as a normal named chat archive (nothing is deleted; it stays searchable with
   Search in chat, `list_history`, `read_history`).
2. The compaction model reads the newest chat text (up to 200,000 characters) and the current memory, and returns JSON:
   a summary and a list of memory items.
3. The server validates the result, applies it, and the chat **continues from the summary message**.

**Wiki update.** With the saved tick beside Compact on (the default), a manual or automatic compaction in a project chat
also starts a separate background job from the same captured message ids (`wiki_update.py`). It has no tools and reaches
only that project's Wiki. Its record is the settings row `wiki_update:<id>`, and its result line is a `messages` row with
the role `wiki`, which no manager or compaction reads.
README: [Wiki knowledge editing](../README.md#wiki-knowledge-editing).

**Compaction model setting.** By default compaction uses the smallest tier of the provider in use, at the saved effort
(`low` unless changed): the instance's default provider once configured or after a route reset, until then the scoped
manager's. The stored value `latest-haiku` and legacy unset models mean this default. A concrete model
keeps its saved compaction effort. The settings view, manual compaction, automatic compaction and Office memory
updates share the same resolver and start only the provider for the chosen pair. A failed call leaves history
and memory intact. Thresholds are in tokens.

**Memory items.** Two tiers, per chat scope (one project, or All Projects):

- **Long-term**: lasting facts (decisions, preferences, how things work).
- **Short-term**: what we are doing now, what waits on the owner and what is next.

For every item the compaction model answers with one action: **new**, **update**, **keep** or **drop**. Each compaction
that keeps or updates an item counts as a reuse and refreshes its last-used time; a short-term item reused **3 times**
is **promoted** to long-term (`PROMOTE_AFTER`).

**Capacity, not age.** There is no time-based expiry. Each tier has a cap (**50** long-term, **5** short-term); when a
tier is over its cap, its **least recently used** items move to the memory archive with reason `capacity`. Items the
model drops go there too (reason `dropped`). When a tier is nearly full the compaction model is told, so it can merge
items.

**Searchable archive.** Archived items are not deleted. The manager sees only a count and can search them with
`read_memory` (path `chat_memory_archive` plus a query). Archived chats are searched with the history actions.

**Who receives what.**

- *Compaction model*: memory as plain numbered lines (`L1..` long-term, `S1..` short-term), the newest chat text and the
  tier-fullness note. It answers with those refs; the server maps them back to real item ids. It never calls tools.
- *Chat (manager) model*: the item texts only, as plain lines under the two tier headers, plus the archived-item count and
  how to search it. No ids, refs or bookkeeping.

Secrets are masked before text reaches either model. README: [Data and history](../README.md#data-and-history).

## 5. Data

- **Data directory**: `AI_MANAGER_DATA`, default `~/.local/share/linko-bot-manager` (per instance). It holds the SQLite
  database, task workspaces (`assignment-workspaces/`), the deploy registry (`deploy/`), harnesses added by the owner
  and temporary working folders (for example `chat-compaction-workspace`).
- **SQLite database**: `manager.sqlite3` in that directory (`ai_manager/db.py`, schema migrations run once at start).
  Projects, chat messages, tasks, task events, To-Dos, conversations and chat archives, and the `memory` and
  `settings` tables live there, along with Wiki note versions, file publication intents and owner-only chat display
  text. History is kept with lossless compression only.
- **Settings records**: key/value JSON rows in `settings` (for example `chat_compaction`, `model_choice`, `machines`,
  `machine_projects`, harness choices, `chat_compaction_notice:<chat>`, `chat_autocompact:<conversation>` and `wiki_update:<id>` state, and in office mode
  `office_chat:<conversation>` with a chat's title, pin and memory mark).
- **Chat memory**: the `memory` table, two rows per chat scope: `chat_memory` (active items, sent to the manager) and
  `chat_memory_archive` (archived and dropped items).
- **Chat archives**: `conversations` plus `chat_archives` rows; the compaction archive is one of them.
- Git worktrees and branches (`linko/assignment-<id>`) are kept on disk beside the project, not in the database.

README: [Data and history](../README.md#data-and-history).

## 6. Office chats

Each project and All on Main has its own list, and Office instances have a list for their fixed project. Code
lives in `ai_manager/office_chats.py`, `ai_manager/static/office-chats.js` and the owner-only `/api/office/chats` routes.
Main passes `project_id` in the query string. All uses a null project id.

- **Layout.** A round ☰ button (top left) opens a **left sidebar** with the chat list; **+ New** next to it starts a
  fresh empty chat in one click. On a wide screen the list can stay open beside the chat; on a phone it slides in over
  the chat and closes after you pick one. Both buttons stay on top.
- **List.** Flat, most recently active first, **pinned** chats at the top; per chat pin/unpin, rename and delete (it
  moves the chat to the chat **archive**, nothing is hard-deleted). The search box filters by title and
  message text on the server. The current chat is highlighted.
- **Storage.** The open chat uses the project id as its context, or `global` for All. Its existing messages stay
  in place on upgrade. Opening a parked chat swaps the two contexts in a transaction. Parked chats use `chat:<id>`,
  and history search includes them and named archives. Messages, executions and drafts follow the conversation id.
  Per-chat metadata uses `office_chat:<conversation>` for the title, pin, activity and memory tracking.
- **Delivery.** Running replies, worker results and notices with a chat of origin use that conversation's id.
  Main shows an unread dot for parked activity since the last time the chat was open.
- Short office work is answered by the manager and heavy work or files go to the Office worker, by measured size; the O
  button runs one message and its tasks on Opus (`ai_manager/office_work.py`, README:
  [Office work](../README.md#office-work-who-does-it-and-the-o-button)).
- **Titles.** After the first owner message, one background call on the project's manager model and effort
  writes a short title (about 6 words), **once**. Until then, and if the call fails, the list shows the message's first
  words. The owner can rename.
- **Files.** Files stay with the chat they were sent in. The history shows the name and type. In Office the model gets
  a short reference (name, type, path, measured size; `text_path` for DOCX) in the chat context, never the content, and opens a file
  only when a question needs it. Reopening the chat later keeps them.
- **Memory on leaving a chat.** Each project and All has shared memory for its chats.
  every chat, including a new one, gets the active chat memory as context. When the owner leaves a chat (opens another
  or presses + New), one background memory update runs if the chat has at least **10** new owner/assistant messages
  since its last memory update, **or** at least **2** new messages and **15 minutes** have passed since that update (since
  the chat started, if never). The three numbers are settings in Settings → Chat memory. The update uses the compaction
  model/effort and the same new/update/keep/drop pipeline, reads **only** the messages after the chat's mark, then
  advances the mark. Main serializes pending updates by project and resumes them after a restart. Office uses its
  single-project schedule. Automatic compaction keeps working per chat.
