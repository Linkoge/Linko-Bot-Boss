# Linko Bot Boss

Security: what protects what, and the known gaps, is in [docs/SECURITY.md](docs/SECURITY.md).

A private, single-owner conversational manager for software projects: **you → manager → one worker → merge → deploy**.
FastAPI + SQLite + plain JavaScript; Codex or Claude does the thinking and coding. The package is
`ai_manager`, settings are `AI_MANAGER_*` variables, and the service and data directory are named `linko-bot-manager`. Main's
private address is `https://coding.tail5ebb9d.ts.net:8787/`. Repository: `Linkoge/Linko-Bot-Boss`.

New here? Start with the short overview in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.
See the [living harness audit](docs/HARNESS_AUDIT.md) for design evidence, Bot Boss guidance and the worker efficiency baseline.

## Install on a new machine (for AI agents)

Told only "read the README and install it"? Follow **[docs/INSTALL.md](docs/INSTALL.md)** (the single authoritative
guide), section *Quick path for agents*: clone this repository to `~/projects/Linko-Bot-Boss`, then run
`python3 scripts/install_machine.py --dry-run` and `python3 scripts/install_machine.py`. The result is a systemd user
service reachable **only on the tailnet** (`tailscale serve`, never Funnel); the helper prints the address. Stop and ask
the human for the steps the guide marks **HUMAN STEP** (Tailscale login/approval, AI provider CLI login, sudo password),
and report the generated initial owner password to them once, in chat.

## How work runs

One queue per project: one running task per project, in strict queue order, unless work is independent (Parallel work, below),
while tasks of different projects run in parallel (no global cap). A deploy repair (see **Repair rounds** below) is its
project's next task, because every later deploy would fail on the same `main`. States: **queued → running → done | failed**. A
**held** task is a queued task with the hold flag set; it is skipped until released. A task may also
wait for other tasks (Stages of one request, below). The code is `ai_manager/core.py`.

**Stages of one request** (`ai_manager/stages.py`). When the owner asks for work with several stages, the manager queues every
known stage in that same turn: ordinary tasks with complete briefs that share the turn's `chain_root`. The owner's message
authorized them all, so starting one is no follow-up and no auto task, and needs no further turn.
- `dependencies` on `delegate` names tasks of the same project (stored in `tasks.prerequisites`). The queue starts the task only
  when each of them is done and its work is in `main` (or it had nothing to merge, or delivered files). Unknown, foreign, self
  and circular ones are refused. `continue` with `dependencies` replaces the list, `[]` clears it, only in an owner-typed turn.
- Until then the queue skips the task, so later and independent work goes on under the usual rules (one at a time,
  parallel work, One by one). Its card says "Waiting" and what for. It is never a queue stall.
- A prerequisite that failed, was stopped, taken back or sent back by its deploy keeps its dependents waiting. They start after
  that same task is continued and succeeds; a new task does not release them. Each can be cancelled.
- `hold` on `delegate` queues a stage held in one step, for a visible design question the owner has not answered. Only the owner's
  turn releases it. There is no default after a time.
- Workers get the owner's typed request and the stages with their states as context (`owner_request`); result turns get them as
  `owner_task_request` and `request_stages`. They hold titles and states, never a worker's words, so an untrusted result changes
  neither a stage nor its brief, and the authorized stages still start.
- Under autonomy Ask `dependencies` is refused on `delegate`: each result waits for the owner.

Coverage: `tests/test_stages.py`.

**Scheduling.** The owner picks when a ready To-Do or a waiting task (queued, held or already scheduled) starts. Both use one
dialog (`static/schedule.js`) and one column, `tasks.start_at` (epoch seconds, empty = no schedule). The dialog offers
**Start in** (hours and minutes, with 1 h, 3 h and 5 h) and **Start at** (a time, with a date that defaults to today, in the
time zone of the device). A time without a chosen date that has already passed today means tomorrow; a past moment with a
chosen date is refused, and so is anything more than 366 days ahead. The dialog shows the resulting time ("Starts today
at 16:00"), and exactly that minute is stored.
- The time means **not before**. Until then the queue skips the task like a held one, so later tasks of the project run.
  When due it is an ordinary queued task at its own place in the line: it never interrupts and never runs beside other
  work, so scheduling a parallel-sent task drops its `parallel` flag (a fast-lane task stays fast). If Bot Boss was off or a deploy was running, it starts
  soon afterwards. A paused project keeps it waiting, and the card says so.
- `POST /api/todos/{id}/start` accepts an optional `{"start_at": …}` and creates the task at once, so the To-Do is in
  progress and cannot start twice; a cancelled task returns it to the list. `PATCH /api/tasks/{id}` accepts `schedule`
  (with `start_at`; it also reschedules and releases a hold) and `start_now` (removes the schedule), both with the revision
  check. A task that has started or finished is refused. Both need the owner's session and reject the Browser harness;
  the manager has no action for it but sees `start_at` in `list_tasks` and `read_task`.
- A task whose time has not come is not active work: it does not delay deploys, restarts or updates, shows no progress
  label, is not in the tab badge and is never a queue stall. Deleting the project lists and cancels it.
- `retry_at` is separate: usage-limit and network recovery owns it, and a task with both waits for the later one. The
  24-hour recovery limits count from the scheduled start. Worker model and harness are chosen when the task is created,
  as for Start; if that model is unavailable when due, the normal recovery applies.

Coverage: `tests/test_schedule.py`, `tests/test_schedule_browser.py`.

**Parallel send (Main only).** While a worker task of the current project is running or queued, a double-arrow button (⇈)
shows beside Send. A message sent with it carries a `parallel` flag (settings record `execution_parallel:<manager execution>`,
a "parallel" badge), and a task delegated for that message is flagged too (`tasks.parallel`). A flagged task may start beside
the project's running tasks, at most **3** running per project (`MAX_PARALLEL`), without waiting behind queued normal tasks; an
unflagged task still waits for the project to be idle in strict order. Merges stay one at a time under the checkout fence: work
that ran beside a parallel task is re-tested on the current main and merged fast-forward only (if another task merged first it
brings the new main in and is tested again). A conflict with main goes back to its worker as a merge repair round to redo the
change on top of main, never as "(AI version)" copies. Instances never render the button; their server rejects the flag (403)
and their queue ignores it.

**One by one (Main only).** Select a project and open Tasks. Turn on **One by one** to let current workers finish
and start remaining ready tasks in queue order, one at a time, including fast and paired work. Turn it off to restore
the saved parallel choices and fast priority. The setting follows the project across devices and restarts. It turns
off automatically when no work is running or waiting. A delayed retry counts as waiting. Held and future tasks do not.

**Parallel work (Main only).** The manager sets the same flag by its own judgement, without asking: `parallel` on `delegate`, or on
`release` for a task that is already queued (`Tasks.run_beside`; a task with a future start time is refused). It compares the job
with every running and waiting task. If only some fit, pass `parallel_with` with their IDs, partner first. Choose a running partner when all running work fits, otherwise the earliest compatible waiting one. The job keeps its queue position but can start early once that partner runs and every running ID is approved. A held, cancelled, failed or finished partner leaves the job in normal order. Unless One by one is on, independent work starts at once; a likely collision (same files or feature, database
or schema changes, a need for unfinished work, which goes in `dependencies`) or an unknown one queues normally, with one sentence why. The owner's explicit
order wins either way. For a running task `read_task` returns `changed_files`: up to 100 paths changed so far against its base,
uncommitted ones included, or `status: unknown` when its workspace cannot be read. The judgement is guidance; the limits are code:
- It works in an owner-typed turn and in a turn started by a trusted worker result. The result turn may flag only a queued task
  of its own project (`Followups.authorize_release`): never a held or scheduled one, in a paused or offline project, after the
  owner's Stop, under autonomy Ask or from an untrusted result. A task is flagged once, repeated calls change nothing, and it does
  not count as an automatic follow-up. An allowed follow-up `delegate` may carry the flag too.
- A flagged task that had to wait (all slots full, a retry time, or continued work) does not start beside a task that joined the
  queue after the flag was set, unless that one was flagged itself while this one was unfinished: nobody compared the two
  (`Tasks.uncompared`). It then waits for that task to end, or until `release` with `parallel` confirms a new comparison.

Coverage: `tests/test_parallel_send.py`, `tests/test_parallel_judgement.py`, `tests/test_manager_chat_control.py`.

**Fast lane (Main only).** For small, low-stakes work where speed matters more than quality (`ai_manager/fast_lane.py`, the
flag `tasks.fast`). There are two ways in:
- **Hold Send** (`static/fast-lane.js`). For 0.5 s nothing shows, then the button fills for 1 s and becomes ⚡; releasing on it
  sends to the fast lane. An earlier release sends normally; sliding off, Escape or a cancelled touch sends nothing. The two
  durations are `FAST_HOLD_DELAY_MS` and `FAST_HOLD_FILL_MS`. The owner's exact words become the task without a manager turn
  (`POST /api/chat` with `fast`), with the attachments and up to 6 recent chat messages marked as reference only.
- **Ask the manager.** It delegates with `fast`; code refuses that in turns started by a result, a notice or auto mode.

A fast task runs on the Zero worker with the provider's quick tier at low effort (`FAST_TIER`). It starts beside running work
within the limit of 3 and ahead of queued tasks. It skips the smoke, related, browser and full suites, the visual proof and
repair rounds. File permissions, the conflict check, the check for committed keys, worker isolation, approvals and the fenced
strict merge stay; only a merge conflict goes back to its worker. The normal deploy follows with its backup, health check and
rollback; Bot Boss's own deploy also keeps its full suite. If the deploy fails, the merge is reverted on main with a new commit,
or the result says plainly that it could not be. The application writes the one result message itself: what changed, that it was
not tested, whether it is live, and **Undo** (`POST /api/tasks/{id}/undo`, the owner's session only). Undo works once, is a
`git revert` commit plus the same deploy, and refuses when later changes conflict. Without Git there is no Undo. The task's
receipt lists `skipped_checks`, and a later normal task's repair prompt names recent untested changes. Continuing a failed fast
task makes it a normal, checked one. Coverage: `tests/test_fast_lane.py`, `tests/test_fast_lane_browser.py`.

**Rules.** [RULES.md](RULES.md) is the single source of rules: the manager and worker each omit sections marked only for the
other role (manager-only: rules 8–9, 16 and 19–21; worker-only: rule 11). The prompts themselves live in harness files (see
[Harnesses](#harnesses)).

**The path of a task**

1. **Worker.** The oldest eligible queued task gets an isolated Git worktree and branch
   (`linko/assignment-<id>`, kept on disk until the owner [deletes the project](#delete-a-project-from-this-computer)). The worker implements, adds the permanent tests for its change
   and commits. Projects that are not Git repositories run in place, with no checks and no merge. A Git project whose main
   has no commit is covered in [Repositories without a commit](#repositories-without-a-commit).
   Workers read the repo-root `AGENTS.md` at the start: `## About this project` (a map of at most 5 short lines, which the
   manager also sees for the selected project; a worker replaces a line only when it is wrong) and `## Known pitfalls`
   (lessons of at most 3 lines, each dated `(last helped YYYY-MM-DD)`). Reusable lessons from repair
   rounds or non-obvious repo pitfalls go there in the same commit as the work, unless a code fix removes the need.
   The application keeps both small in code (`ai_manager/lessons.py`, run after a job's checks pass and committed on
   the branch): About lines after the fifth move verbatim to `AGENTS-archive.md` under a dated heading; a lesson gets
   today's date when a failing check of the job matches its test name / backticked symptom or the worker's report names its
   title; a lesson not helped for 90 days, or the one that helped longest ago while the section is over 2000 tokens / 12
   lessons, moves to `AGENTS-archive.md` (committed, never put in prompts, never deleted). Lessons merge only with passing
   work; managers do not write them, and failed or cancelled tasks add none.
2. **Checks.** After every worker turn the application runs the permanent checks: the one fixed smoke suite
   (`python -m pytest -q -m smoke`, 180 s) plus the test files the branch added or changed and tests named `test_<module>*` for each changed module (600 s).
   Check policy, per project (setting `check_policy:<project id>`): `light` (default) runs only that fast tier per turn and
   the project's full suite once, on the exact combination about to merge (1800 s; `scripts/full_suite.py` when the
   project has one, keeping its flaky rerun/journal, else plain pytest); a failure goes back as a normal repair round.
   `full` runs the full suite every turn; `light-only` never does. **Browser tests** (Playwright/Selenium: files named
   `*_browser.py` or importing them, marked `browser` by `tests/conftest.py`, detection in `ai_manager/browser_tests.py`)
   never run in either tier unless the branch changed front-end files (HTML/CSS/JS/TS/templates, e.g. `ai_manager/static/**`),
   and then only the *related* browser files in a separate `browser` check: those named for a changed file
   (`static/office-chats.js` -> `test_office_chats*_browser.py`), those that mention it, and those the project lists
   for it in `tests/browser_map.json` (`{"glob": ["tests/test_x_browser.py"]}`), at most 8; a browser test file the branch
   itself edited always runs. A project whose saved deploy setup declares `"runs_full_suite": true` (the manager's own runtime
   setup counts) skips the pre-merge full run: its deploy runs the full suite, and a failing deploy returns to the task as a
   repair round. A branch whose changed files are all documentation/text (`*.md`, `*.txt`, `*.rst`, `docs/**`) runs only the
   secret check and the merge-state check; any other file restores the normal path. Only permanent
   repository suites can block delivery; one-off probes are informational. Probes run under a 60 s timeout. Checks run
   with disposable `AI_MANAGER_DATA`, `PYTHONPATH` set to the worktree and `AI_MANAGER_SECURE_COOKIE=0`, using
   the project shared checkout's `.venv/bin/python` when available. A smoke run over 60 s (`SMOKE_BUDGET_SECONDS` in `tests/conftest.py`) with every test
   passing still passes: it prints a warning, which the application adds to the task's result and check record. Only failing
   tests or the timeout block. To keep the suite fast,
   `tests/conftest.py` sets `AI_MANAGER_SQLITE_SYNCHRONOUS=OFF` (the app honours it only for a database in the system temp
   directory and uses `synchronous=FULL` everywhere else) and `AI_MANAGER_TEST_WEAK_PASSWORD_HASH=1` (minimal argon2
   parameters for test passwords; the app itself always uses argon2's defaults), makes `os.fsync` inside the test process a
   no-op, and lets `-m smoke` import only the files that contain `mark.smoke`, so write the marker exactly like that.
   A code worker's opening prompt includes an optional self-check command using the manager installation's interpreter
   and absolute script path, so it also works from other projects. Use focused tests during development and use the
   command to reproduce the light gate when needed:

   ```sh
   /absolute/manager/.venv/bin/python /absolute/manager/scripts/worker_check.py --root /absolute/project/worktree --base ASSIGNMENT_BASE_COMMIT
   ```

   The command reuses `run_gate`, prints the same failure lines and output tail as
   JSON, and exits 0 for success or 1 for check failures. Its advisory `stale_pitfalls` list includes Known pitfalls
   entries with missing backticked repo-relative paths (containing a slash or extension); it never affects checks or
   exit status. Tests include modified and untracked test files. It does not commit, merge or modify queue
   state. The application runs its own checks after worker turns and again after syncing main if needed.
   **File permissions** (`ai_manager/permissions.py`): before the checks the application makes every file it owns in the
   worktree (and the git objects/refs it wrote) readable by the gate. With worker isolation, a file the worker replaced
   (`sed -i`) can lack the service user's named ACL entry, which only its owner can restore: the application runs the
   fixed `ai_manager/acl_repair.py` as the worker user, through the installed launcher and the Codex App Server's
   `command/exec` (no model or login; needs the `codex` program configured), for at most 30 seconds. It changes only ACL
   entries of worker-owned files and directories in that worktree and follows no symlink. The same repair runs when a task
   workspace is opened again (see [What a worker can reach](#how-work-runs)). The application never chowns
   and names any changed file or directory still unreadable, with the `setfacl` command that reopens it (a `permissions`
   failure that costs no repair round, at most 3 times per task). Merges also hold
   a `linko-write.lock` in the shared `.git`, and git runs with `core.sharedRepository=group`.
3. **Repair rounds** (a counter on the task row, never reset by retry, restart or continue). A failing check goes back to
   the same worker as a repair round, at most 5 times; the task then stops with a plain reason and the manager reports it.
   Within one execution, the repair prompt uses the existing native thread for the brief and sends the failure names,
   count and any additional diagnostic output. A restarted execution receives the objective and current check command.
   A task that [moved to the other provider](#moving-a-task-to-the-other-provider) receives the whole brief again.
   The same counter covers deploy failures: when the deploy of a task's own merge (request with `task_id`) ends `failed` or
   `rolled_back` because the full test suite or the health check failed (the receipt's `repairable` flag), the application
   itself re-queues that task as a repair round (`Core.repair_deploy`, run when the receipt is reported). The failure text
   is the deploy reason (failing test summary), the branch is brought up to current `main`, and the fix merges and
   auto-deploys as usual. The repair takes its place ahead of all of its project's ordinary queued tasks
   (`Core.repair_turn`), behind earlier deploy repairs still waiting. It interrupts nothing that runs and leaves the order
   of other projects alone. After 5 rounds the task stops as failed ("Deploy failed and could not be fixed: ...") with a
   normal result notice. Only the application's own receipt triggers this, never worker or notice text. Withdrawal, a busy
   or dirty checkout, lock/idle timeouts, backup or setup problems and deploys without a task are reported, not re-queued.
4. **Merge and deploy.** A passing branch always merges into `main` under the checkout fence (one merge at a time across projects, the
   deploy request is made under the same fence hold). Only a task of a file-delivery worker harness (Office, Humanizer) never
   merges or deploys, see [File delivery](#harnesses). Clean merges of main into the
   branch are checked again before delivery. Before merging into the project folder, tracked local edits, deletions
   and renames are saved on main with the bot identity and the commit message
   `Save local changes in project folder before merging task`.
   Conflicts complete automatically for every project, including code: the folder's version stays at its original
   path and the task's version is saved beside it as `<name> (AI version).<ext>` (or `<name> (AI version)` without
   an extension). Existing names get ` 2`, ` 3`, etc. before the extension.
   If the task deleted a file the user changed, the user's file is kept without a copy. The merge commit lists the
   copies, and one short plain message in the originating chat reports the preserved paths and copies, including
   across retries. Untracked files (including ignored Syncthing files and stray documents) stay untouched and
   untracked; a task file that collides with one is saved under the same AI version naming rule.
   Nothing is forced or discarded.
   Every project with a saved deploy setup, the manager itself included, then requests the same deploy script automatically.
   Without a setup the application queues a **Create deploy setup** task (see "Automatic deploy setup" in [Deploy](#deploy))
   and nothing waits for the owner. The manager's `deploy` action
   (optionally with a `task_id` of a finished, never-merged task) uses the same path on request.
   The GitHub backup follows a successful deploy, or the merge when the project has no deploy setup, independently
   of the queue; workers never push. See [GitHub backups](#github-backups).
5. **Queue runner** (`ai_manager/runner.py`; independent of any open chat or owner message). A tick every second starts
   the oldest eligible queued task of every project that has nothing running, so a project runs one task at a time and
   different projects run in parallel. Not eligible: held, project paused, waiting for its retry time or scheduled start, or a
   deploy request pending (for at most 30 minutes, see Deploy). On service start, interrupted work resumes
   without penalty using its retained branch and worker thread. Queued retry deadlines survive restart.
   Network errors and HTTP 408/5xx retry after 2 seconds, doubling up to 30 seconds for up to 24 hours for
   workers. Subscription exhaustion honors a provider-reported reset. When the reset is unavailable,
   the affected work retries after an hour. Transient throttling honors Retry-After and otherwise waits
   five minutes. The manager reply or task shows the retry time, including the UTC date. A worker wait
   preserves its workspace, assigned model and repair budget and allows other eligible tasks to run. It ends early only
   when the owner moves the task to the other provider.
   Manager messages in the same conversation wait in order and Stop cancels a waiting reply.
   Permission, authentication and CLI configuration failures are shown immediately. A reply cut off by
   service shutdown resumes immediately after restart from retained history. The app registers tools before
   loading a resumed thread so its manager actions remain available.
   Local failures are not a connection loss and fail the reply (or task) at once with a short reason: the CLI crashing or
   exiting without a result (`transportLost`, broken pipe), a missing binary, permission errors, a full disk or quota
   (ENOSPC/EDQUOT). A tool call without an enabled capability is returned to the model as a tool error.
   Exception for the manager chat: when its Codex process dies mid-turn the reply is retried up to 3 times (resuming
   the thread); if it keeps dying, any reply text already produced is kept and shown as the reply (with a short note)
   instead of "failed". <a id="busy-database"></a>A manager turn's write that finds the database locked is tried again
   for up to a minute. A failed attempt saves nothing, so nothing is saved twice. If it stays locked, the provider's turn
   is stopped and the reply ends as failed with a plain message, as soon as the database takes writes again; a turn the
   provider had already finished keeps its reply. The App Server reader drops an oversized or non-JSON output line instead of ending. Codex and Claude
   share one queue map, so a provider's ending process signals "transport lost" only to its own threads, and a failing
   unused provider is retried at most once a minute.
   A recovery that resumes quickly is not shown: while the current recovery is under 30 seconds old and its next attempt
   is due within 30 seconds (and it is outside a provider limit wait), the reply keeps showing as in progress;
   "Waiting for connection" / "Recovering interrupted execution" appears only after that, or on failure.
   Other permanent errors still fail the reply. The watchdog (every
   minute) requeues a dead or hung worker (30 min without activity) once, then fails it; fails queued tasks of a removed
   project; withdraws a deploy request that is still waiting after 30 min; and reports an idle-queue stall: eligible work
   (not held, project active, retry time and scheduled start passed, no deploy pending) that nothing has started for 5 minutes gets a
   `queue.stalled` event and a visible reason on the task (for example a deploy or merge holding the live checkout), once per
   stall. Held, paused, scheduled, retry-waiting and deploy-waiting work is never a stall. Nothing stays blocked without a visible reason.
5b. **Interrupted tasks resume on their own** (`ai_manager/resume.py`). An
   interruption is not a failed job: the worker connection was lost, or the worker process crashed or stalled without a
   result (`transportLost`; a second dead-worker finding by the watchdog). A provider usage limit never fails a task: it
   stays queued and is retried as above. With the scope's Autonomy on Finish request, or the machine on Full (never Ask;
   Main too, it only continues requested work), the same task goes back in the queue after about 3 minutes and continues in
   its workspace and thread; the worker is told to inspect the workspace and git log first, run tests in the foreground and
   not wait idle on background jobs. The queue checks autonomy and known usage-limit reset times. The selected
   provider starts through the normal worker launcher, using that worker's environment and login. A persistent
   interruption before the turn starts stops after 24 hours. Only an attempt whose
   worker began a turn counts: at most 2 resumes per task (state in setting `resume:<task id>`, one `task.auto_resumed` event
   each, which counts toward the autonomy jobs per 24 hours; when that limit is reached nothing resumes and the owner is
   told), and the same interruption twice in a row from started attempts stops with one chat line. The result notice carries
   `interruption` (interrupted, auto-resumed N times, or why not).
6. **Automatic follow-ups** (`ai_manager/followups.py`; enforced by the application, not only the prompt). A worker
   result notice grants nothing of its own; the owner's original request does. When a notice shows that request is
   unfinished, the manager's turn may `delegate` (or `continue` a task of the same request) with `followup_trigger`:
   `repair_exhausted` (the task failed with all 5 repair rounds used), `incomplete` (the worker reported part of the
   objective as not done; `reason` says what) or `deploy_failed` (the task's deploy failed or rolled back for a code reason,
   per the deploy receipt). The application checks the trigger against the task and receipt. It may only finish or fix the
   request; suggestions go to To-Dos as kind `idea`. Limits: at most 3 per owner-typed request. The chain root is
   stored once on the task (`chain_root`; `chain_parent` is the task whose notice caused it) and every follow-up counts in
   `task.auto_followup` events keyed by it, so follow-ups of follow-ups share the count and continue, retry or restart never
   reset it. A follow-up whose failure cause (normalized blocker, deploy reason or `incomplete` reason, per trigger) equals
   the previous follow-up's in the chain is refused, and so are paused, offline, archived or removed projects, tasks
   without an owner-typed root (for example Create deploy setup tasks), stale results, `continue` of a held task and every
   follow-up of a request the owner stopped as a whole. From a notice turn the
   application rejects every other state-changing action (save_deploy_setup, hold, release, cancel, pause/resume project,
   To-Do Start, saving `ready` To-Dos), except the `release` with `parallel` under **Parallel work** above; it may archive a `ready` To-Do only with the id of a done task of the same
   project. Owner-typed messages are unaffected. A follow-up is a normal queued
   task (visible, cancellable, normal checks, 5 repair rounds, merge, deploy with rollback) and the originating chat gets one
   line, `Auto follow-up N/3: ...`, with the request it belongs to. When refused or at the limit the manager starts nothing
   and summarizes what is open.
   **Routine recovery** (`ai_manager/routine_recovery.py`). The same request also covers a `deploy` that retries its own
   failed deploy and an `emergency_repair` when the cause is on the host. Both count in the same 3, obey the loop stop
   and show the same chat line with their reason. Because host repair runs as root, the application checks more: the
   root message was typed on the owner's own page and does not look pasted; the step stays in that project, which is
   active, online and not on Ask; no task of the request is untrusted, stopped by the owner, running or ready to run (a held stage or one that waits for an
   earlier stage does not count), and no deploy is pending. `deploy` needs the project's latest deploy receipt to be a failure of this request that is not a
   code reason (that goes back to a worker) and a restored service. `emergency_repair` needs a `reason`, one of the four
   always-ask things in it is refused so that the owner is asked, and so are outside addresses and passages copied from
   a worker's report. The host agent gets the objective with the owner's own words and is told to leave deploying to the
   normal path. Such a deploy failure (also a request that expired) and a finished automatic host repair each come back
   to the manager as one more result of the task, so it can take the next step; after a successful repair one deploy
   retry or follow-up for the same failure is not counted as a repeat. A deploy that the owner asked for without a task
   has no task chain, so its failure is only reported in the chat.
   **Auto mode** (`ai_manager/auto_mode.py`) widens this, under the owner's control. It is one global switch (setting
   `auto_mode`, off by default; the project menu shows its state and today's count). The owner types "auto mode on/off" and
   the manager calls `set_auto_mode` (`enabled`), which the application accepts only in owner-typed turns. While on, a notice
   turn may `delegate` a NEW normal task with `followup_trigger`
   `auto` and a `reason`, in any active, online project the turn's context allows (a project chat stays in its project).
   Limits: at most the owner's jobs/day per rolling 24 hours across all projects (the Autonomy select's field, per
   machine, default 10; see "Autonomy" in [Harnesses](#harnesses)); never two for the same normalized
   cause (the `reason`, normalized like follow-up causes); after 3 auto tasks in a row (since it was last turned on) end
   failed, the scheduler switches auto mode off (`paused`) and posts one plain message to the owner. `continue`, To-Do
   Start and every action listed above stay rejected in notice turns. Auto tasks are ordinary queued tasks without an
   owner-typed root, so their own notices get no bounded follow-ups (only further auto tasks). Each one is a
   `task.auto_started` event and a chat line `Auto task started: ...`. Morning summary: the first owner-typed turn after
   auto activity carries `auto_summary` (each auto task, its reason and outcome; finished ones are then marked reported,
   running ones are listed again next time) and the manager opens its reply with it; `auto_summary` reads it any time.
   **Loop stop** (always on): each follow-up and auto task records the failure signature it was started to fix (the
   failing test ids, else the normalized error line; `followups.failure_signature`). When it fails again the same way,
   automatic follow-ups for the whole task chain stop (`autonomy.loop_stopped`), the chat gets one plain line, and every
   later follow-up or auto task from that chain is refused until the owner types.

**Workers run as a separate unprivileged Linux user** (`ai_manager/isolation.py`), so "workers have no system rights"
is enforced by Linux, not only by the rules. Workers read untrusted text (dependencies, install scripts, web pages,
error output); injected instructions must not reach root, keys or the host agent.

- **Who runs what.** The manager app and the repair spool belong to the service user (for example `codex` or `mint1`).
  Every queue worker's provider process runs as the worker user (default `linko-worker`): the whole Codex App Server,
  or each `claude -p` turn (the Claude host process stays the service user's, because it keeps thread files in the
  data directory). The worker user has no sudo rights, no login shell and no membership in sudo/adm/libvirt/kvm/docker
  groups. Only the host repair agent reaches root (see [Emergency host repair](#emergency-host-repair)).
- **How it starts.** The app runs exactly one fixed command through sudo, never a shell:
  `sudo -n -u linko-worker /usr/bin/python3 -I /usr/local/lib/linko/worker-launcher.py run --tag EXECUTION_ID codex -- ARGS`.
  The root-owned launcher (a copy of `scripts/worker_launcher.py`) runs only the Codex or Claude executable configured in
  root-owned `/etc/linko/worker.json`. It gives the program a clean environment: the worker's home, the installed PATH
  and a run tag, with no service env file values such as `XAI_API_KEY`. The service user cannot signal another user's
  processes, so cancel, stall and shutdown use `worker-launcher.py kill --tag EXECUTION_ID`. It signals every
  worker-user process carrying that run's tag, including ones started after restart recovery.
- **What a worker can reach.** Its own task workspace (read/write), its project's checkout (read) and Git directory
  (read/write, for commits on its branch), the toolchain directories the installer opened (provider CLIs, node, uv
  Pythons, the manager checkout used by the self-check command), its own home with its own provider logins and uv
  cache, and the network (installs and downloads keep working). It cannot read `~/.config/linko-bot-manager*.env`,
  `~/.ssh`, the service user's provider login files (its current Claude login is handed over per turn, see below), the database, the repair spool, deploy files, backups or other
  projects' checkouts. The app opens a task's workspace and project checkout with ACLs on its own files when the run
  starts (`setfacl`; no root needed) and closes them (`u:linko-worker:---`) when it ends; tasks running beside each other share the
  checkout, so the last of them closes it, and Git files that disappear while it is opened are ignored. Default ACLs keep files
  created by either user usable by both, so checks and merges as the service user work unchanged. When a workspace is
  opened again (resume, Continue, restart), worker-owned entries in it that lost these ACLs, for example a file replaced
  by `sed -i`, are first repaired by the worker user (`acl_repair.py`, at most 30 seconds per attempt, repeated only
  while it helps and for at most 10 minutes); then the same strict check runs. What is still missing, and anything in
  `.git`, in the shared checkout or owned by another user, stops the task with the path named. Attached images of
  a task are made readable to the worker individually. The manager retains assignment worktrees for retries. Its
  permission walk skips a Git-ignored, untracked `.pytest_cache/` at the worktree root, leaving the cache in place for
  its creator. The manager's pytest checks disable the cache provider.
- **Provider logins for workers.** The worker user keeps its provider logins in its own home (`/var/lib/linko-worker`)
  and cannot read the service user's files. Claude rotates OAuth refresh tokens, so a one-time copy of the service user's
  login would go stale at the first refresh. So before every worker `claude` turn the Claude host copies the service user's current
  `~/.claude/.credentials.json` to a per-turn file in `DATA/worker-login/` (0600, readable only by the worker user
  through an ACL, deleted when the turn ends) and passes it with `--claude-login`; the launcher, as the worker user,
  installs it atomically (0600) in the worker's home unless the login there expires later (newest `expiresAt` wins,
  so a login the worker refreshed itself is kept). Nothing the worker writes ever reaches the service user's file, and
  no token is logged. A worker turn that still fails with a stale login (expired OAuth session, refresh refused, HTTP
  401) is re-synced and run once more; then the task fails with "Worker Claude login is stale on this machine; re-sync
  failed" (no repair round is used). Log in again as the service user (`claude`, then `/login`) and the next turn picks
  it up. Codex logins are not synced: log in, or again after expiry, as an administrator:
  `sudo -u linko-worker -H codex login --device-auth`. Use the executables listed in `/etc/linko/worker.json` if they
  are not on root's PATH. Never commit credential files.
  **Long-lived token (recommended, never expires mid-run):** 1. As the service user run `claude setup-token` and copy
  the token. 2. Add `CLAUDE_CODE_OAUTH_TOKEN=<token>` to `~/.config/linko-bot-manager.env` (0600) and restart the app.
  The app hands that one variable to each worker turn through a per-turn 0600 file (like the login above; never argv, logs,
  task records or the UI), the copied login is then skipped, and a rejected token fails the turn naming
  `CLAUDE_CODE_OAUTH_TOKEN`. `doctor` prints "Worker login: long-lived token" or "copied login (expires ...)", and reports a
  stale launcher: re-run `sudo python3 scripts/install_worker_user.py install` then.
- **Install, check, remove.** `sudo python3 scripts/install_worker_user.py install` (once per machine, by the owner or
  the host agent; `--dry-run` prints the plan, re-running is idempotent and refreshes the launcher copies after
  updates). `status` prints a read-only report, including a probe of what the worker user can reach.
  `uninstall` restores same-user mode: it removes the sudoers drop-in, config and launchers, removes the worker's ACL
  entries and gives files the worker created back to the service user. Add `--remove-user` to delete the account.
  Options: `--worker-user`, `--data`, `--projects`, `--codex`, `--claude`, `--toolchain DIR` (repeatable). Defaults come
  from the service env file. The installer creates the user and the root-owned launchers, `/etc/linko/worker.json`
  and `/etc/sudoers.d/linko-worker` (checked with `visudo -cf` before it is put in place). It also sets the directory
  ACLs: search-only on the way to workspaces, project roots and toolchain, and an explicit no-access entry for every
  other entry there, including the repair spool.
- **Hardened service.** A service with `NoNewPrivileges=yes` uses the dedicated
  [local worker socket](docs/WORKER-EXECUTION-RECOVERY.md) to start the same isolated worker.
  The socket service runs as the worker and uses the worker's own provider login.
- **Fallback.** Without the installation (or with `AI_MANAGER_WORKER_ISOLATION=off`), workers run as the service user.
  The queue never stalls, but the Tasks view shows "Workers run with your user's rights" and every
  run records a `worker.isolation` event with that warning (an isolated run records the worker user). Activate it when
  no task is running: a native thread started before the switch belongs to the other user's provider history.
- **Checks.** `doctor` reports the worker user, the launchers matching this checkout, a live isolation probe (env file,
  `~/.ssh`, database and spool unreachable), the repair timer using the root launcher, and no blanket `NOPASSWD: ALL`
  for the service user. Permanent coverage: `tests/test_worker_isolation.py` (mocked sudo/setfacl, no real users)
  and `tests/test_permissions.py` (restoring lost access, with a stand-in launcher and one real user).
  Its opt-in probe `LINKO_ISOLATION_PROBE=1 python -m pytest tests/test_worker_isolation.py -k installed` checks a real
  installation.

Owner controls on a task: **Hold / Release** (queued), **Schedule** (waiting; see Scheduling above), **Stop** (queued or
running; see [Stopping a job](#stopping-a-job)),
**Continue** appends instructions to queued/held tasks and releases a hold; failed/done tasks re-queue at the end,
with counters preserved. Manager `continue` accepts added instructions in `objective`, `details`, or both;
distinct text from both fields is appended to the original objective and reaches the worker's execution input,
including when resuming the retained thread. `acceptance` appends criteria without replacing earlier requirements.
A worker may ask the owner a question; the task stays running and says so.
Finished results return to the originating chat automatically.

If a finished task did not merge, use **Continue** to retry its merge. Project folders do not need to be clean for merges:
tracked local edits are committed first, untracked files are left alone, and conflicting AI files are saved with an
`(AI version)` suffix. The manager should not ask owners to clean, move or rename files or locate hidden workspaces.

**Progress indicator.** What is going on is shown in the Tasks tab, never in the chat composer. `activity()` in
`ai_manager/progress.py` derives it from existing state (the tab's task cards, execution rows, `task.check_started`/
`task.check` events, the deploy `request.json`/`state.json`/`result.json`, host agent receipts; no new state, gate or wait)
and `/api/portfolio` returns it as `activity`, scoped to the selected project or all projects: `running` (one line per
ongoing job: `title`, `step`, `since`), `queued` (jobs in line), `count` (their sum) and `failed` (host requests that
just failed, not counted). The tab reads "Tasks 3", or just "Tasks" at zero, and the panel **Running now** at its top
shows each line as title · step · elapsed time.
- **One job is one line from start to finish**: "Starting", "Working", "Running checks", "Repair round N of 5", "Waiting for
  your answer", "Merging", "Waiting to retry", then the deploy it caused ("Deploy requested", "Deploying: running tests /
  waiting for idle / backing up / restarting / updating", "Health check", "Rolling back") and "Reporting result" until the
  manager's reply has delivered it. A failed deploy keeps its line until the repair round is queued. A deploy requested
  without a task is its own line ("Deploy NAME · Running tests").
- **In line**: every queued job that starts by itself. Not counted: held tasks, tasks in a paused project, scheduled tasks
  before their time, failed or finished work, and ordinary manager replies. They stay listed below.
- **Host agent**: an active request is one line ("Host agent · Working · 2 min", "Possibly stuck") in the project of
  its conversation and in the All view, or everywhere when that conversation is unknown.
- **Bounds**: lease reconciliation and the 30-minute deploy withdrawal end their steps; a deploy request older than 3.5 hours,
  or whose script process is gone and silent for 2 minutes, is not shown; a result that is not picked up within 5 minutes of
  the chat being free is no longer ongoing. After 90 seconds without a successful poll the page hides the number and the panel
  and says that what it shows may be out of date.

Permanent coverage: `tests/test_progress.py`, `tests/test_progress_browser.py`.

Project manager chats receive the registered repository's real `project.path` and use that directory as their
working directory, including projects other than Linko Bot Boss. The All view includes each repository path and
requires `project_id` for code inspection. Questions and advice are answered directly after reading the relevant code;
only changes, tests or other execution work are delegated to the worker queue.

Both providers use the same read-only `manager_action` file actions: `list_files` lists one directory,
`search_code` searches literal, case-sensitive text with file/line references, and `read_document` reads source or docs
in 12,000-character pages (including files over 100KB). Paths may be relative or absolute inside the selected
repository; traversal and symlinks escaping it are rejected. Listing/search pages have 50 entries. Search skips binary
files and generated/dependency directories (`.git`, `.venv`, `venv`, `node_modules`, `__pycache__`, `vendor`, `build`,
`dist`) and has a five-second budget; narrow `path` when needed. Explicit reads/listings can still inspect these
directories. These repository actions provide read access. Codex uses its read-only sandbox with
shell and patch tools disabled; Claude exposes only Read (also used for attachments) and the application tools.
The scratch directory is used only for the All view and
attachment storage. Permanent coverage: `tests/test_manager_repository.py` and `tests/test_claude_provider.py`.

When one of these three actions repeats an exact call within a turn and its fresh result is identical, the reply is a short
reference to the earlier result (`path`, `query`, `next_offset` and an `unchanged` note) instead of the same text
(`ai_manager/turn_reads.py`). Every call still passes all access checks and reads the files again. The call after a
reference always returns the full text, so repeating the call is the way to reread; no option or prompt text is involved.
The full text also goes out when anything is in doubt:

- the turn, project, task, folder, path spelling, query or offset differs, or the result changed (also when it changed back);
- the call failed in between, or the provider names no turn;
- the provider reported that it compacted or cleared its context, or the earlier full result is older than 5 minutes;
- the reply is over 40,000 characters as JSON, or a reference would save under about 200 estimated tokens.

The record of a turn is a digest and a time per call, in memory only; a new turn or a restarted one begins without it. Other
tools and actions, among them Claude's own `Read`, memory, history, task results and connected projects' files, always reply in
full. Sizes: [Token diagnostics](docs/TOKEN_DIAGNOSTICS.md#repeated-repository-reads). Coverage: `tests/test_turn_reads.py`.

### Repositories without a commit

When `HEAD` names a `main` or `master` and neither branch has a commit, `ai_manager/first_commit.py` looks for history
before the first worktree is made and again right before the merge. It asks `origin` itself (with the project's own token,
60 seconds per Git command, two attempts), never an old tracking ref. No `origin`, or an offline project, counts as local only.

- **Origin has a `main` (else `master`):** the local branch starts at exactly that commit and the task continues as usual.
- **Neither side has a commit:** the worker gets a worktree whose branch has no parent (Git 2.42 or newer). Its first
  commit that passes the checks becomes the branch itself, under the name in `HEAD`; no other commit is made. Until then
  the branch does not exist. A fast-lane first commit has nothing before it, so Undo is not offered.
- **Somebody else is faster,** in the folder or on origin: the branch is created only if it still does not exist, otherwise
  the normal merge path applies. The worker's branch merges the other history in (the only case where unrelated histories
  are allowed) and the combination is checked again; conflicts go back to the worker as a repair round.
- **Origin gets its first commit after the merge, before the backup push:** nothing is overwritten. The app combines both
  histories in a temporary worktree (this project's version of a file stays, GitHub's is saved as an AI version), runs the
  light checks, merges, tells the chat and pushes again, at most 3 times (`first_commit:<project-id>`, removed by the first
  verified push). If the combination fails its checks it is reported like any diverged remote.
- **Origin cannot be asked:** it is never taken for empty. The task fails with the reason; finished work stays on its
  branch and **Continue** retries the merge.
- **The owner's files:** untracked files stay as they are, and staged files stay in the folder as untracked files; neither is
  committed. If a file differs from the worker's, the worker's is saved as an AI version. If files differ from
  origin's history, or staged content exists only in the index, the task stops, changes nothing and names the problem.

A start cut by a crash is completed at the next start or merge (`DATA/deploy/merge.json`). File-delivery tasks (Office,
Humanizer) work in the project folder while main has no commit. Coverage: `tests/test_first_commit.py`.

## Menu and window names

Look immediately left of × for the name. When a title includes a page, project or action, use the title shown.

| Name | Where it opens |
| --- | --- |
| Chat menu | ▾ beside ☼. Includes Clear, Archive, Compact, Context, Add to Wiki and AI messages |
| Harness menu | ☼ beside the workspace tabs |
| Manage projects | Project row ▾ |
| Projects | Machine button in the project row |
| Chats, + New | Top left of the project row |
| Connections, Connect projects, Choose access, Change access, Delete connection? | Projects → Connections, then + Connect or an existing connection |
| Model picker | ⚙ in the project row |
| Account usage, Usage dashboard | Usage indicator, then Usage dashboard |
| Humanizer | H on an instance |
| Chats | Chat list button on an instance |
| Add user, Import from GitHub | Manage projects |
| Create project, Create offline project, Project settings, Rename project, Delete project | Project actions |
| Rename chat | Chats |
| Clear this chat?, Archive all?, Archive earlier messages?, Empty Trash?, Delete this message? | Chat confirmations |
| Stop which job?, No longer running, Stopping this job, Stop anyway?, Stopped, This job finished first, Could not be stopped, This job cannot be stopped now | Stop and its progress window |
| Schedule | Schedule a To-Do |
| Add or Edit followed by To-Do, idea or project idea | Editors in To-Do, Ideas and Project ideas |
| Edit memory, Wiki page title | Memory or a link to a Wiki page |
| Task history, Worker history | History reader |
| Screenshot viewer | Open a chat image |
| Disable access to …? | Harness menu → instance access |

**This chat** in the Chat menu estimates how many input tokens the manager read on the last model call of
the latest completed turn, including cached input. Earlier calls and output tokens are excluded. It uses
saved usage without calling a model. **Unknown** means no usable reading yet, including after Clear or
Compact, even when messages were kept. The next completed reply supplies a new reading.

## Stopping a job

One operation stops worker tasks, admin jobs (host agent) and deploys: `Stops.stop()` in `ai_manager/stops.py`. The page's
**Stop**, `POST /api/stop` and the manager's `cancel` action all use it. The request is saved before anything is ended, so an
app, launcher or computer restart in the middle still ends in stopped.

| State | Meaning |
| --- | --- |
| `waiting`, `running` | Not asked to stop. |
| `stopping` | Asked to quit; whatever is left after 10 seconds is force-ended. |
| `stopping_after_step` | A protected step, a merge or a deploy finishes first; nothing starts after it. |
| `stopped` | Checked: nothing of the job runs any more. |
| `could_not_stop` | Part of it still runs; `remains` names it. Both lines continue, and it is checked again every minute. |
| `finished` | The job reached its own end first. |

- **Final.** A stopped job is never retried, repaired, resumed, followed up, merged or deployed, and Autopilot pauses the goal
  of a stopped step. Stopping twice returns the same state. The branch and workspace stay; the owner may **Continue** a task.
- **Stages.** Stopping one stage keeps the stages that wait for it from starting; the report names them, and they go on only after
  the owner continues it. Independent stages go on. `cancel` with `whole_request` stops every unfinished task of the owner's
  request, the waiting stages and its pending deploy in one step (`Stops.stop_request`), and no follow-up of it starts.
- **What is ended.** Only processes that are provably the job's: descendants of its process, holders of its inherited run tag
  (`LINKO_REPAIR_RUN`, `LINKO_WORKER_TAG`) and, for the root launcher, members of its own cgroup, each checked by PID and start
  time. This includes children in other sessions. Without a writable cgroup the launcher uses the other two. Work handed to
  Docker or systemd may live on; the report says so.
- **Merge.** A merge being written completes, is reported as merged and is not deployed. One cut by a crash is undone at the
  next start (`DATA/deploy/merge.json`); files the owner edited meanwhile stay.
- **Deploy.** Before its backup it is withdrawn, also during its tests. Afterwards it always finishes or rolls back by its own rules.
- **Report.** The chat that started the job gets one message built from the log, without a model call: done, not done, possibly
  half-finished. Nothing is undone and no manager turn starts. Events `stop.requested`, `stop.anyway` and `stop.finished`
  record who, when, route (`page`, `chat`, `autopilot`) and outcome; an admin receipt has the same in `stop`.

**Protected steps** are never cut in the middle: changes to disks, partitions, file systems and VM disks; database changes and
restores; firewall and network changes; system package installs and updates; deploys after their backup started. Reading with the
same tools is not protected. The step is recognized from the command itself, also behind `sudo`, `env`, `timeout`,
`bash -c`, pipes and `&&` (`classify` in `ai_manager/emergency_repair.py`). The host agent marks other risky steps, also inside a
script, with `protect "LABEL" -- COMMAND`; the mark ends with that process. After 10 minutes of waiting **Stop anyway** is offered,
only on the owner's page and never for a deploy. An admin job's turn deadline stays the upper bound of the wait.

**In chat.** Only the owner's own message can stop a job, and it stops at once; result notices, untrusted turns and Browser handoffs are
refused. A waiting (queued or held) task of the chat's project is cancelled directly when the manager passes its exact `task_id`,
unless the message looks pasted or the manager is answering its own question in the same turn. For running tasks, admin jobs and
deploys the owner's words must identify the job: without an id the action means the jobs this chat started, several matches return
`candidates` and nothing stops until the owner names one, and a job of another chat needs its id or a distinctive word of its title
in the owner's message. `whole_request` follows the same rule: this chat has only that request, or the owner's words name one of its jobs.

**On the page** (`static/stop-jobs.js`). **Stop** in the ▾ chat menu lists the selected project's jobs, or every job in All
Projects, and choosing one stops it; **Stop** on a task card stops that task. The same dialog then shows what happens. (**Stop
reply** in the composer only ends the manager's answer.)
- The dialog names the job and shows its state, live, until it is closed. An older launcher's `cannot_stop` reason is shown and
  nothing is sent.
- The end is only ever the server's answer: when a job leaves `stoppable`, the page repeats the stop, which just returns the
  state. A final state stays for a minute and is not counted in the tab's number; the chat has the report.
- **Stop anyway** appears in that dialog only while the server offers it, with a red warning and a second press; never for a deploy.

**API.** `GET /api/portfolio` (optional `project_id`) returns `stoppable`, built from the same lines as `activity`:

| Field | Content |
| --- | --- |
| `kind`, `id` | `task`, `host` or `deploy`, and its id. A deploy requested by a task is that task's entry. |
| `project_id`, `title` | The project (or null) and a short title. |
| `step` | The current step in plain words ("Installing packages"), never a command. |
| `since`, `elapsed` | Start (epoch) and seconds so far; `elapsed` is null while waiting. |
| `state` | See above. |
| `protected`, `stop_anyway` | The current step is protected; Stop anyway may be shown. |
| `remains` | With `could_not_stop`: what still runs. |
| `cannot_stop` | Only when the installed launcher is too old: the reason with the update command. |

`POST /api/stop` with `{kind, id}` stops and `{kind, id, anyway: true}` is Stop anyway. It needs the owner's session
and CSRF token, refuses the Browser harness's origin, and on a restricted instance accepts tasks only. It answers within a few seconds with `{kind, id, state, step, protected, stop_anyway, remains}`; keep reading `stoppable`
while the state is `stopping` or `stopping_after_step`. Refusals are 409 with a plain `detail`.

**Limits.** A risky command hidden in a script without a mark can be missed and cut. Without a cgroup, a process that both clears its
environment and detaches from its parents is not found. An admin job whose launcher died is ended at the timer's next run, within a
minute. A running admin job can be stopped only when the installed launcher supports it (`STOP_PROTOCOL`); with an older one the
app says so and names the update command, a waiting admin job can be removed only while no other one runs, and starting admin
jobs keeps working ([update](docs/INSTALL.md#root-host-agent-runtimes)).

Permanent coverage: `tests/test_stops.py`, `tests/test_repair_stop.py`, `tests/test_deploy_script.py`, `tests/test_stop_jobs_browser.py`.

## Wiki knowledge editing

The first owner chat or `/wiki` command provisions the project's local `Wiki/` directory. This works
with Codex and Claude for existing, newly registered, offline and fixed-project instances.

The manager sees a compact topic index and can search for articles or read relevant headings and line ranges.
Ask “What does our Wiki say about interviewing?” for an answer from the articles, or “Show me handbook.md”
to see the literal note. Wiki refreshes the index from disk for owner turns, including after compaction.
It writes `Wiki/README.md` when available and uses a separate `README Wiki.md` or numbered variant if the preferred
name is occupied. The generated index lists relative article paths, short descriptions from headings or summary
lines, and line counts. The index skips its own files. On large or slow stores, context and search can be partial
or temporarily busy or unavailable when the bounded refresh cannot finish. A turn waits a fraction of a second for
the refresh, including one an earlier turn or save still has running. The manager can use the Wiki tools
to search and read articles. The refresh uses local files and no model calls. If notes cannot be saved, for example
because the folder is not writable, the manager's Wiki context carries a `write_problem` with the cause.

Ask in your own words, in any language, to save or change something: “yes, save it” is enough. The manager judges
the request from the conversation, picks a fitting note when you name none, saves directly and reports the path. The
application checks where and how files are written, never the wording. This works in every project chat turn you
send yourself, including under the Admin harness and with attachments. One turn can edit several notes, or the same
note several times. If the manager's identical call is retried within a turn, the first save is reported again.
The Browser harness, worker results, handed-over jobs and turns marked untrusted have no Wiki access.

**Update the Wiki from a chat.** The chat menu (▾) has two ways to start the same background job
(`ai_manager/wiki_update.py`):

- **Add to Wiki** updates the project's Wiki from the current chat and leaves the chat as it is.
- The **Wiki** tick beside **Compact** does it together with a compaction, also an automatic one. The tick is one
  saved setting, on by default. Tapping it only changes the setting. Office instances follow Main's Wiki and
  Compact ticks, and a memory update on leaving an office chat never starts a Wiki update.

The job works from the messages captured at the click, so a compaction beside it changes nothing for it, and neither
waits for or fails because of the other. Browser harness turns, earlier compaction summaries and replies that quoted the
Wiki are left out. A long chat is read in parts, oldest first, for at most 45 minutes per run. The model has no tools:
it returns proposed edits, and the application saves them only in that project's `Wiki/`, under the rules above for
secrets, read-only notes, paths and history. If a page changed since the model read it, the edit is redone on the new
text, up to three times. The job uses the newest top worker tier (Opus, or Sol on ChatGPT) of the provider in use for
compaction, at the effort in `EFFORT`.

One update runs per project at a time. Newer messages from a second request wait as one follow-up run. The result is one
line in the chat, such as "Wiki: 2 pages updated: hiring, servers · Undo". A page name opens that page in a read-only
window. **Undo** restores the previous versions and archives pages the job created, and leaves and names a page
that was edited afterwards. A failed line gives the reason and **Retry**, which continues from the original chat copy
without repeating saved edits. A restart shows an unfinished update as failed. The All view has no Wiki, so the
controls are unavailable there and under the Browser harness.

API: `POST /api/wiki/updates`, `POST /api/wiki/updates/{id}/retry` or `/undo`, `PUT /api/chat/compact/wiki`,
`GET /api/wiki/page`. Coverage: `tests/test_wiki_updates.py` and `tests/test_wiki_updates_browser.py`.

Every edit, including replacement, archive and restore, applies immediately, both in chat and through `/wiki`. Earlier
versions stay in history, so you can restore any of them. Each edit names the version it is based on. If the note
changed since, the edit is refused until the note is read again.

Markdown files hold the active notes. SQLite keeps version history and records a durable intent before an
atomic file change. External edits observed by Wiki become revisions. If a change races with publication,
Wiki reports the conflict and retains the displaced inode in the private `.wiki/` recovery directory.
An interrupted edit is resolved on the next access without replaying its file operation. If a directory with a
pending edit was moved, put it back before accessing the note.

Wiki also imports eligible Markdown and retained versions from a project's `WikiLinko/` directory and from the directories
named in the environment variables `AI_MANAGER_WIKILINKO_DIRECTORIES` and `AI_MANAGER_WIKILINKO_WRITABLE_DIRECTORIES`.
Notes from a directory that is not listed as writable stay read-only. Existing files in `Wiki/` take precedence in
collisions, the source files stay in place, and incomplete imports are retried.

Wiki creates local ignore rules inside `Wiki/` and requires write targets and recovery files to be
ignored and untracked in Git projects. Existing ignore files are kept. Back up `Wiki/`, including its
recovery directory, along with the application database. Include the folder in the persistent data of any
custom deployment that replaces the project checkout.

The literal commands remain available. Quote paths or search phrases that contain spaces. Use the current
version returned by `read`.

| Command | Result |
| --- | --- |
| `/wiki search "staff handbook"` | Find active notes by filename or Markdown text |
| `/wiki read handbook.md [VERSION]` | Read the current note or one retained version |
| `/wiki create handbook.md` | Create a note with the Markdown supplied on the following lines |
| `/wiki append handbook.md CURRENT_VERSION` | Append the Markdown supplied on the following lines |
| `/wiki update handbook.md CURRENT_VERSION` | Replace the note with the Markdown supplied on the following lines |
| `/wiki archive handbook.md CURRENT_VERSION` | Archive the note |
| `/wiki history handbook.md [BEFORE_GENERATION]` | List retained versions, including archived versions |
| `/wiki restore handbook.md CURRENT_VERSION SAVED_VERSION` | Save a retained version as the active note |

Wiki accepts UTF-8 `.md` and `.markdown` files up to 48 KiB. It requires Linux with `openat2` on x86-64 or
ARM64 and a filesystem with atomic `renameat2` support for file writes. Hidden, linked, mounted and
non-regular entries are excluded, as are file names that coding tools load as instructions (such as `AGENTS.md`,
`CLAUDE.md` and `SKILL.md`) and the generated index names. Ordinary names such as `security-plan.md` are fine. Paths support letters, digits,
spaces, hyphens and underscores with up to eight components. Search is bounded and warns when results may be
incomplete. Every existing note opens, lists, searches and can be edited, whatever its lines contain. Notes can discuss
credentials freely: `token: short-lived` or `PasswordAuthentication yes` saves normally. Only confident secrets count:
private key blocks, known token shapes, URLs with embedded credentials, and generated-looking values assigned to a
credential name. Saves refuse a new one with its line number. In an existing note, the manager sees
`[masked secret ...]` in its place, while the file and the literal display to you keep the value. An update that repeats
the marker keeps the original value. The check cannot recognize every secret, so keep credentials and other private
material out of the note folder.

A refused save names the folder or step, the cause and the fix. The app restores its own `Wiki/.wiki/` folder to private
when a later permission change opened it. These states need a repair on the host: `.wiki/` owned by another user
(`chown` it to the app's user), `Wiki/` or `.wiki/` without write access, a read-only or full filesystem, and a file,
link or mount in place of either folder. [Wiki security boundaries](docs/SECURITY.md#6-prompt-injection-and-models)

## Worker token economy

- **Counting.** A Claude worker's usage is the CLI's own run total (`result` event: every step and sub-agent, from
  `modelUsage`), which takes precedence over the per-message sum. A task's result notice and
  the usage line sum every run of the task; a merge-only retry (after "Waiting to merge") runs no turn, so it keeps the
  earlier run's report instead of recording an empty one (`Core.earlier_report`).
- **Lean prompt.** `harnesses/coding/prompt.md` tells the Coding worker to batch reads, skip progress narration, run only
  targeted tests and `scripts/worker_check.py` (never the whole suite), send long output to a file and read the tail, and
  never wait idle.
- **Claude worker launch** (`claude_host.Host.turn_args`, native workers only): `--agents` defines an `explorer`
  sub-agent (Haiku, Sonnet for untrusted or outside-content work; read-only tools plus Bash) the worker may use for broad
  searches and long test runs (optional; it reports tool errors first); `--settings` sets `ENABLE_PROMPT_CACHING_1H=1` so the cache outlives long test runs;
  `--disable-slash-commands` drops the skills listing (about 6k tokens a step). The manager never gets these.
- **Automatic model picks** (`model_settings.task_delegation`, `job_size`, `size_order`): when a task is queued on
  Claude and no model is named (manager delegation, a To-Do started from the page, an Autopilot step, a task the app
  queues itself), its text decides: small routine edits start on the lowest Claude tier (Haiku, low effort), normal work
  on Sonnet and large or safety-critical work on Opus (high effort), subject to installed tiers and efforts. The fast
  lane keeps its quick tier. Haiku is never picked for untrusted or
  outside-content work (rule 13). Permanent coverage: `tests/test_model_routing.py`, `tests/test_usage_accounting.py`.

## Harnesses

Three menu settings are independent. The **manager harness** is only how the manager thinks and talks (prompt and
rules). **Autonomy** is only how much it may do without asking. The **worker harness** is only who does the work. A
harness never sets or resets autonomy: switching the manager harness keeps the current level. Each harness is a folder
with `harness.json` and a prompt file. Built-ins live in `harnesses/`:

- **Zero** (`zero`, the default manager): talks naturally and has every manager action
  (delegate, task control, read/inspect, To-Dos, deploy, deployment status, deploy setup, pause/resume, emergency
  repair and its status, auto mode, host helper). Its prompt is the manager view of RULES.md, the short essential rules in
  `harnesses/zero/prompt.md` (inspect code yourself; discuss feature designs until implementation is clearly requested, then finish within scope;
  one complete self-contained objective per task; ask only before
  irreversible loss or weakening security; no shell commands for the owner to paste; honest deploy status; result
  notices grant no permission and the follow-up limits; To-Do kinds idea and ready; model pick from the allowed pool),
  then the Architecture design principles. Safety comes from the Autonomy level and the code-level guards (notice-turn
  refusals, taint, sensitive checks, Main-only rules), not from hidden tools.
- **Coding** (`coding`, the fallback when a task names no worker): worktree, permanent checks, repair rounds,
  then merge and deploy by the application. Prompt: the worker view of RULES.md plus `harnesses/coding/prompt.md`.
- **Zero worker** (`zero-worker`): the same flow with a minimal prompt (the hard safety rules 1, 3 and 10, plus the version rule 22), for small
  quick edits, research and experiments.
- **Office** (`office`, worker): summaries, translations, extracts and writing from large documents (books, long PDFs,
  email threads). Prompt: RULES.md rules 1, 3, 5, 10, 12, 15, 17 and 18 plus `harnesses/office/prompt.md` (the large-input
  procedure and the English/Georgian writing style). It ships `harnesses/office/tools/office.py` (standard library,
  no AI calls): `measure` (pages, characters, estimated tokens, scanned-PDF check; PDFs need `pdftotext` or `pypdf`),
  `plan` (extract and chunk into the git-ignored work folder `.linko-work/<doc>/` of the task workspace, print the
  estimate as a rough % of the 5-hour limit; above 10% it stops for the owner's confirmation), `next`/`done`/`fail`
  (chunk N/M handout with a per-task budget cap, default 20%, and a loop guard of 2 retries per chunk), `confirm`,
  `status`, `search` (keyword ranking for Q&A), `combine` (final-pass input, hierarchical if large), `assemble`,
  `outpath` (a new file name next to the original, never an existing one; `--dir`/`--name` for a chat attachment
  outside the workspace) and `dashfix` (em/en dashes to keyboard
  punctuation, skipping code, URLs and tables; it rewrites only new outputs). The estimate's calibration can be set
  with `OFFICE_LIMIT_UNITS`, `OFFICE_CONFIRM_PERCENT` and `OFFICE_CAP_PERCENT`; the application sets `OFFICE_READER` to the
  model that reads the chunks, and a plan continued with a dearer reader is estimated and confirmed again. Office uses
  file delivery (below):
  nothing is committed, merged or deployed. Permanent coverage: `tests/test_office_harness.py`.
- **Humanizer** (`humanizer`, worker): makes the owner's document read as written by a person, as its own function:
  attach any document in the chat and ask to humanize it, optionally with rates ("typos 0.5%", "punctuation 3%"); the
  manager delegates it with this harness. Level 1 is the AI rewrite in the owner's style (the Writing samples below),
  level 2 the script `harnesses/humanizer/tools/humanize.py` (also `python -m ai_manager.humanize humanize FILE
  --typos 0.2 --punct 2 [--seed N] [--out NEW]`): standard library only, no AI, deterministic for a seed, reads .txt,
  .md and .docx (the text runs of `word/document.xml`; tables untouched) and always writes a NEW file
  (`<name> humanized.<ext>`). Two separate rates: typos in that % of eligible words (at most one per word, mostly
  neighbouring keys by the real English QWERTY or Georgian keyboard geometry; the kinds and shares are at the top of the
  script) and deletion of that % of eligible `, ; : . ! ?` (never insertion; the last mark of a line or paragraph is
  kept). Never touched: tokens with a digit, words of 1-2 letters, capitalised words (names, and sentence-initial
  words too), URLs, emails, paths and identifiers, inline and fenced code, text inside quotes, markdown table rows.
  `humanize.py measure FILE` prints a sample's statistics. "Humanize" runs both levels; "only typos" just the script.
  Humanizer uses file delivery (below). On an instance the **Humanizer** button also offers **Humanize a
  file**: the script alone on an uploaded .txt, .md or .docx of at most 20 MB (`ai_manager/humanize_files.py`; the latest 10
  results are kept, for at most 7 days).
  Permanent coverage: `tests/test_humanizer.py`, `tests/test_writing_browser.py`, `tests/test_instance_humanizer_browser.py`.
- **Visual** (`visual`, worker): Coding (same prompt, composed in once by `harness.builtins`, rules, worktree, checks, merge and deploy) plus a visual check
  before finishing: screenshots of only what changed (Playwright element or clip shots; for a Linux desktop
  `harnesses/visual/tools/visual.py capture` crops one window found with xdotool/wmctrl, or a fixed strip, using
  import/maim/scrot), one language and at most 3 shots by default (12 for a full check), crop-to-crop against attached
  references, at most 2 visual fix rounds. The final shots are put in the git-ignored `.linko-work/evidence/`
  (`visual.py evidence add`); after the merge `delivery.collect_evidence` stores them as chat attachments in the task's
  merge record (`evidence`), and `delivery.references` shows them on the result reply. Never committed.
  Only for jobs that change how something looks (its description tells the manager to use Coding or Zero worker for
  tests, scripts and server work).
  **Real screen on any VM, private display on Main.** On a machine whose own `AI_MANAGER_MACHINE_ROLE` is set and not
  `main` (and not a restricted instance), `visual.py real-capture --out FILE [--window NAME | --id WID | --strip
  X,Y,W,H]` gives ANY running worker task (any harness) a screenshot of the real X screen. The worker never gets the
  display: the app (the owner's account) takes the shot with `visual.py`'s own capture code and returns only PNG bytes
  (`ai_manager/real_capture.py`, `POST /api/real-capture`). When a task run starts in its worktree the app writes
  `.linko-work/capture.json` (git-ignored: loopback URL + random token); the token is valid only while that execution
  runs (revoked when it ends or the service stops), loopback-only, at most 40 captures and 8 MB per image, each
  recorded as a `worker.real_capture` event (target, size; never the image). Neither the Autopilot locks nor Machine
  access Full control are needed. Main (role `main` or unset) and restricted instances are refused with a plain STOP
  line and keep the private Xvfb and fresh-profile browser. When the process itself passes the VM locks (Full control:
  a Visual task then runs as the service user, `Core.real_display`), `real-capture` still captures directly. For
  desktop work the project's own install script goes on the real desktop and its revert script if it breaks.
  `visual.py shrink IN OUT` makes a PNG copy with the long side at most 1200 px (Pillow only if already installed,
  else ImageMagick `convert`/`magick`, else a "skipped" note) for the model to look at; the original goes to evidence.
  `visual.py pair REF SHOT OUT` puts the reference left and the screenshot right at the same height.
  **Proof is enforced** (`delivery.visual_proof_missing`): before the merge the task needs an image in
  `.linko-work/evidence/` or a final-summary line `Visual check: none needed - reason`; otherwise the worker gets
  one more turn (a repair round, same limit).
  Permanent coverage: `tests/test_visual_harness.py`, `tests/test_visual_gate.py`, `tests/test_real_capture.py`.
- **Every job writes a report**: a worker with an empty final summary gets one short follow-up turn
  (`Core.ensure_summary`); still empty, the result is recorded as `[auto-generated summary]`, and the result notice
  (`finished_without_report`) and task card show "Finished without a report" instead of a plain done.
- **Cost estimate**: the result notice (`cost_estimate`) and task card show one line "Estimated cost ~$X
  (API-equivalent)" from the counted usage (`usage_cost.PRICES`: Opus 5.5 confirmed; Sonnet and Haiku rows are editable
  defaults; cache writes priced at the 1-hour rate the workers use). Models without a price add nothing.
- **Admin** (`admin`, manager, **Main only**): manages the owner's GitHub repository access, and Tailscale and
  Cloudflare through the root cloud approver. Always runs on Opus. See "Admin harness" below.
- **Browser** (`browser`, manager, **Main only**): browses the owner's whitelisted sites with one box folder for files,
  asks before anything that pays, sends or changes something. Always runs on Opus. See "Browser harness" below.

**File delivery** (`"delivery": "files"` in a worker's `harness.json`; Office and Humanizer; default `"merge"`). The
task still runs in its own worktree with repair rounds, but after the worker's turn the application skips the code
checks, the merge and the deploy (a merge request for it is refused). It runs the file checks instead, which fail like
a check and go back to the worker as a repair round: no original (a file present at the task's base) changed or
deleted, outputs are regular files (no symlinks), at most 20 files of at most 50 MiB, and no key-shaped literal in any
output (.docx scanned as text). Outputs are the files the task added since its base, committed or not; the git-ignored
work folder `.linko-work/` never counts. Each output is stored in the chat attachment store and attached, downloadable,
to the manager's reply that reports the result. An output next to a project document it is named after (`Book
summary.md` beside `Book.pdf`) is also copied to the same place in the project folder as an untracked file, never
overwriting: a taken name becomes `Book summary 2.md`. A retried delivery reuses the same attachment and copy. The task
ends `done` with “Delivered N files” (task card and result) and a `merge` record of state `delivered` with the files.
The opening prompt carries `delivery` instead of `self_check`, and the Office and Humanizer prompts tell the worker to leave
outputs uncommitted. Code: `ai_manager/delivery.py`, `ai_manager/core.py`. Permanent coverage:
`tests/test_file_delivery.py`.

**Writing settings.** Settings > Writing on Main, the **Humanizer** button's sheet on an instance (per profile, since each
instance keeps its own in its database and Main does not push it). They hold an English and a Georgian style sample (2-3 paragraphs of the
owner's own writing, at most 6000 characters each), the default typo rate (0.2%) and the default punctuation rate
(2%), via owner-only `GET`/`PUT /api/writing/settings` (`ai_manager/writing.py`). Saving measures each sample with the
Humanizer script (average sentence length, commas per sentence, paragraph length, frequency of ! ? : -) and stores the
statistics. Every Office and Humanizer task prompt carries them as `writing_style` (`ai_manager/core.py`): the samples
with their statistics per language, the punctuation habits (periods and question marks normal, fewer commas than
typical AI, exclamation marks rare, hyphens moderate, colons occasional, no semicolons, no em or en dashes) and the
Humanizer's default rates.

**Choosing.** The round ☼ button left of the chat menu (▾) opens the Harness menu for the current chat. It has the
manager harness, its autonomy (a separate setting) and, for a project, the **Default worker**, each with a short
description. Every
change saves at once (`GET`/`PUT /api/harnesses?project_id=`). The All view has its own manager choice. A manager change
applies from the next manager turn and posts a short notice in that chat. A new prompt or tool starts a fresh native
thread, which still gets the recent chat history.

**Default worker.** **Automatic** is the first entry and the default: the manager picks the worker that fits each task,
and a task it names no worker for runs Coding. Automatic is stored as no saved worker, so it is never a harness on a
task: the card always shows the real worker. Choosing Coding, Visual, Office or another worker instead forces it: tasks
use it unless the owner names another one in chat. The manager context says which case applies
(`harness.worker_choice`); in the All view it also lists the projects with a forced worker. The id `automatic` is
reserved, so an external harness cannot use it.

**Environments (Main only).** When the deploy registry (`DATA/deploy/installed.json` `instances`, the list deploy and
doctor use) has instances, an **Environment** selector sits at the top of the picker: **Main** (the default, the panel
as above) plus every registered instance by name (for example kaxa), so a new instance appears by itself. For another
environment the panel looks and works the same as for Main: manager harness, autonomy and, when the instance has a
project, the default worker. It has no model controls; models are chosen only in the model picker (⚙), which
has the same Environment selector (“Owner-selected user models”). Main reads and writes the instance's own existing
`manager.sqlite3`. No HTTP call or restart is needed: the instance reads them at its next manager turn. Manager and
autonomy are written to its All-view scope and to each live project's scope (a restricted instance's chat is its one
fixed project); the worker harness to each live project. If the database cannot be opened, the panel shows “NAME is
unreachable” with the reason and changes nothing. API (owner, Main only): `GET /api/environments`; `GET`/`PUT
/api/instance-harness?name=` with `manager`, `autonomy` and/or `worker`. Code: `ai_manager/instance_models.py`.
Permanent coverage: `tests/test_environments.py` and `tests/test_harness_browser.py`.

**Access switch (Main only).** With another environment selected, the panel shows its access state and a red
**Disable access** button. It asks “Disable access to NAME? Everyone signed in will be signed out.” and flips only after
confirming. Main then writes `access_disabled` into that instance's own `settings` table and deletes its sessions. The
instance's per-request check reads the flag (cached for at most 2 seconds): while it is set, *every* request (login
page, static files, PWA manifest, API) gets a plain-text `Error 69` with HTTP 503 and nothing else, and a watcher stops
the instance's running chat replies. The password, chats, memory and files are untouched. **Enable access** works at
once without confirmation: the flag is cleared and the same login works again (old sessions stay signed out). Main has no
switch and ignores the flag. If the instance database cannot be opened, the panel says it is unreachable and why, and
the button is disabled. The deploy health check accepts a disabled instance that answers `Error 69` (its release
cannot be checked from outside), so a disabled instance never rolls a deploy back. API: `PUT
/api/instance-access?name=` with `{"disabled": true|false}`; `GET /api/instance-harness` reports `access`. Code:
`ai_manager/access.py`. Permanent coverage: `tests/test_access.py`, `tests/test_harness_browser.py`,
`tests/test_deploy_instances.py`.

**Per task.** `delegate` accepts an optional `harness` (a worker harness id from the manager context
`harness.worker_options`). Without it the project's forced worker is used, or Coding under Automatic. Every task records its
harness once (`tasks.harness` column plus event `task.harness`), and every turn, repair round and continue of that task runs
it. A later default change does not move it, just like the task's model pair. If a task's harness becomes
invalid, the task fails with the reason. A broken manager choice also fails the turn with the reason. Neither ever
switches silently.

**Autonomy** (one select in the harness menu): `ask` means notice turns cannot start follow-ups or auto tasks; they
report and wait for the owner. `finish_request` allows the bounded follow-ups (at most 3 per owner request) plus auto
mode when on, with an editable **Jobs/day** field right under the select (auto tasks per 24 hours, default 10, a number
only). Both are per chat scope and come only from the owner's saved choice, else the one app default
(`finish_request`, `DEFAULT_AUTONOMY`); no harness sets it. **Full** is for the whole machine and only
on a dedicated VM (`ai_manager/autonomy_level.py`): `AI_MANAGER_MACHINE_ROLE` is not `main` and both Autopilot locks
hold; elsewhere it is disabled as “Full (VM only)” or “Full (not set up)” with a Set up link. Full runs the Autopilot
goal loop, lets notice turns start auto tasks for bugs found on their own (without the auto-mode switch) and turns
Machine access (full control) on as its sub-option; its fields are Jobs/day and Tokens/day, each a number or
“no limit” (stored per machine in `autonomy_limits`, never synced; on Main every limit must be a number). A job is an
auto task or an Autopilot step; tokens are those jobs' worker usage (`usage_cost`). While Full is on every scope shows
it; choosing Ask or Finish request turns it off for the machine. Only the owner changes limits (`PUT
/api/autonomy/limits`); the manager has no action for them and Autopilot's never-list keeps them for the owner.
**Autonomy report**: once a day (from 07:00 local) and at once when autonomous work stops (a limit reached, a loop
stopped, auto mode paused, Full turned off, a goal paused/stopped/done), each project chat with autonomous activity since
its last report gets one short plain message: the jobs done on its own, tokens spent, and what is left or blocked.

**Extra harnesses.** Put folders in `AI_MANAGER_HARNESS_DIR` (default `<data>/harnesses`). Each folder needs
`harness.json` with `id` (lowercase, unique, not a built-in id), `name`, `role` (`manager` or `worker`), `description`
and `prompt` (a file name inside the folder; no symlinks or paths). In the prompt, `{{HARNESS_DIR}}` is replaced by the harness folder's
absolute path, so a harness can name the tools it ships. Optional `rules` is `"all"` or a list of RULES.md
rule numbers. Rules 1, 3 and 10 are always added. A manager also needs `actions` (`"all"` or a subset of the
manager tool's actions; a harness cannot add any), and may set `architecture_guide`. An `autonomy` field in a manager
manifest is accepted but ignored. Enabling `deploy`,
`save_deploy_setup` or `emergency_repair` (or `"all"`) requires `rules: "all"`. A worker harness may not set `deploy`,
`push`, `merge`, `actions`, `autonomy`, `tools`, `checks` or `gate`; it may set `delivery` (`"merge"` or
`"files"`, see File delivery). The picker lists invalid folders with the reason,
and they are never used.

**What no harness can change.** The checks happen in code no matter what the prompt says. Actions outside a harness's
list are rejected. Restricted-instance rejections still apply. Notice turns cannot do anything that needs an owner-typed
message, and a harness cannot widen what an owner request covers. Follow-up and auto-mode limits stay in place. The host
agent keeps its own confirmation rules for the four things that always ask (`scripts/emergency_repair.py`). Workers keep
the fixed flow: the application runs the checks, merges and deploys (or, for file delivery, runs the file checks and
delivers the files), and workers never push or deploy (RULES.md rule 3). Code:
`ai_manager/harness.py`, `ai_manager/static/harness.js`. `harnesses/` is a runtime path: an instance's code view must
include it (see [Multiple instances](#multiple-instances-and-the-restricted-work-instance)).
Permanent coverage: `tests/test_harness.py`, `tests/test_harness_browser.py`.

## Manager screenshots

Before giving UI/design advice, the manager reads the relevant project code and takes screenshots of the actual
page with `manager_action` action `screenshot`. Both Codex and Claude receive native image blocks, not image paths
or base64 embedded in text. Select a project (`project_id` is required in the All view) and provide an HTTP(S) `url`.
Only pages reachable from the server can be captured, including localhost previews and Tailscale sites when the
host has access. Login-protected pages, session/cookie import and automated login are out of scope.

The engine is `ai_manager/screenshots.py`: real viewport scrolling, lazy-content preparation and image/font readiness. It
is shared by the manager and the Dev Panel launcher (below). No server-side
project code or shell command supplied by the model runs; Chromium renders the requested page in a fresh context.

| Request fields (plus `action: "screenshot"` and `url`) | Result |
| --- | --- |
| Omit `tiles` and `selector` | One small whole-page layout thumbnail (at most 320×900), CSS-pixel `page_height`, `screen_count`, and viewport size/scale |
| `tiles: "1-3,8,last"` | One viewport image for each selected one-based index; inclusive ranges and comma-separated indexes; `last` always reaches the end |
| `selector: "#product-grid"` or `selector: "product grid"` | One viewport centered on a unique visible CSS match, accessible landmark/heading/control name, common id/class name or exact text |
| `selector: "footer"` | The footer's centered viewport, clamped at the page end |
| `device: "mobile"` | 390×845 CSS pixels at 2×, producing 780×1690 images |

Desktop defaults to **1920×1080**, one screen per tile. The last tile clamps to the page end and can overlap the
previous tile. Named elements must be unique; use a specific CSS selector for ambiguity. Sticky headers may repeat.
The model downscales images to about 1500 pixels on the long side, so taller multi-screen tiles would lose detail.
At most **8 tiles per call**, with no eight-tile limit on the page: a 15-screen review uses `1-8` then `9-15`.
Each call renders the current page again; repeat the overview if content/layout changed between requests.

Approximate image cost is **1.5–2k tokens per tile**. A quick check is the overview plus 1–2 relevant tiles;
a full review reads all tiles (about 22.5–30k tokens for 15). The small overview is for layout only, not text/detail
judgment. Select middle and end tiles as needed, rather than judging only the first screen.

Every call has a **60-second hard wall-clock timeout**, including browser startup, navigation, preparation and
capture. Timeout/cancellation kills the owned browser process group and discards temporary files. The manager
receives a clear failure; a page that keeps growing or exceeds the finite 100-screen preparation walk fails explicitly.
Failures do not enqueue work or block the project queues. Images are returned to the model and temporary
capture files are removed; they are not saved as project files or login sessions.

Install the runtime dependencies with `uv sync --locked` and Chromium with `uv run playwright install chromium`.
The `LINKO_PANEL_CHROME` environment variable selects an existing Chrome executable instead.
The Dev Panel uses the **same** engine when its screenshot executable setting is the absolute path of
`scripts/dev_panel_capture.py`, for example in its service environment:

```ini
Environment=LINKO_PANEL_NODE=/path/to/Linko-Bot-Boss/scripts/dev_panel_capture.py
```

The launcher accepts the panel's `node capture.mjs` invocation and stdin/stdout JSON contract without executing
`capture.mjs`, selects Boss's `.venv/bin/python` and enforces the same hard timeout. The panel keeps its own pages, saved
sessions, duplicate filtering and downloads; do not maintain a second capture implementation there. Permanent coverage:
`tests/test_screenshots.py`.

## Architecture design principles

This section is included verbatim in the manager prompt. It is advisory only: briefly evaluate each new feature
against it and warn of concrete complexity or reliability risks (extra states, conflicting settings, hidden routing,
unbounded waits). Advice never blocks answering, delegation or delivery, requires no approval or review receipt,
and adds no model or routing restrictions. Proceed with the owner's requested work.

Prefer deletion and one clear path. Add no new gate without a concrete incident it prevents; speculative safeguards
create their own failure modes. Keep one source per setting and **shown = saved = dispatched** across reload and execution.
No feature should stall a project queue; keep waits visible, bounded and recoverable.

**Design for rapid model improvement.** Plan for major capability gains every few months. Use stable goals,
general tools, clear outcomes and model discretion so stronger models benefit immediately without recurring
architecture edits. Keep workarounds for demonstrated current limits narrow, replaceable and documented with
removal criteria. Preserve code-enforced safety, permissions, isolation, mandatory tests, visual verification
and rollback. Keep guidance concise within the existing prompt.

Deliberately removed machinery and its replacements:

- **Model restrictions / permitted pairs; Pin/Global:** hidden pair policies and overlapping controls could reject or
  misrepresent a saved choice. Workers follow a manager provider change and can be set apart.
  One global manager/worker record remains. A repo lock owns a complete copy; unlocked repos follow global.
  Codex and Claude workers use Automatic with a savings preference. A task keeps
  its pair until an owner's provider change or chat request moves it at its next run.
- **Auto-deploy toggle:** a second delivery policy could strand passing work. Passing Git branches always merge;
  every project with one saved deploy setup requests deployment automatically. Without a setup the application
  queues a Create deploy setup task; the owner is never asked to approve a deploy. Explicit deploy uses the same backup, mandatory health check and rollback path, including this manager.
  Never improvise a normal deploy through emergency repair.
- **Repair checkpoints:** extra stop/resume states obscured progress. Permanent checks return failures to the same
  worker for at most five durable repair rounds; retry, restart and Continue never reset that counter.
- **Delivery/brief bookkeeping:** manager-written delivery receipts and brief-upkeep actions duplicated application
  state. The application records results and returns them to the originating chat. The project brief remains read-only
  navigation for the manager, with owner-run review; it is not assignment authority or a delivery prerequisite.
- **Chat modes; tiered/review machinery:** mode switches, helper/reviewer tiers and integration/follow-up paths
  multiplied handoffs and waiting states. The manager answers, inspects or delegates as asked to the project's worker queue;
  permanent checks remain, with no separate architecture approval stage.
- **Deploy blocking the queue:** checkout safety still pauses new tasks and merges while a deploy is pending.
  Before backup, a 30-minute deadline withdraws a stuck request and releases the queue; after backup, deployment finishes
  or rolls back. Queued, held and retry-delayed tasks do not block restart; active work does. Preserve this bounded behavior.

Ship small rollouts: replace one path at a time and delete the old path in the same change, updating its tests and docs
in place. Give a one-line before/after summary, for example: "Before: two worker selectors could disagree; after:
one saved selection drives display and dispatch."

## GitHub backups

The owner has authorized automatic application pushes, including existing backlog. Every Git project uses its
single `origin` push URL on `github.com` (SSH or HTTPS). Projects registered with a Personal or Company tier use that
tier's saved token over HTTPS. Projects without a tier use the service user's Git credentials. The application pushes to
remote `main` (`master` where that is the project's main branch). It never forces,
resets local commits or rewrites history, and the backup itself never creates repositories or changes remote
configuration (only the owner's menu actions below do). Non-Git projects keep
their in-place workflow. Missing/unsupported origins or authentication failures need attention, without holding work.

`ai_manager/github_backup.py` runs network work in a background thread without the checkout fence. For projects with
a saved deploy setup, backup waits for deploy; only a successful deploy receipt requests an attempt, pinned to exactly its commit even if main later advances. Failed, cancelled or rolled-back deploys never
request a push; a successful repair deploy requests the next backup. Projects without a setup request an
attempt after merge. Startup schedules repositories without a receipt using the same deploy gate. Offline projects never push. Failures retry the same target every
five minutes without holding the queue.
Durable per-project receipts in SQLite settings (`github_backup:<project-id>`) preserve pending work and retry times
across restarts. A project's top-row button shows only its name; its tooltip has the last backed-up commit and the
waiting-for-deploy or failure details, and the ▾ project menu shows why a failed backup needs attention. Project
API/manager records include the reason and retry timestamp. Backup failures do not fail tasks, consume repair rounds, or prevent merge/deploy.
Stuck pushes are never silent: the receipt keeps `waiting_since` (when main first got ahead of GitHub without a
successful push). When a project has waited for a deploy, or a failed attempt waits for its retry, for over an hour while
local main still has commits GitHub lacks, the app posts one plain notice in the project's chat with the reason (latest
deploy failed/rolled back, or the failure message) per episode (`github_stuck:<project-id>` stores only episode keys). A
remote that has commits main lacks (`remote-history-diverged`/`rejected-non-fast-forward`) is reported once the same way and
never forced or resolved by the app, except for [two first commits](#repositories-without-a-commit). The next successful deploy pushes the whole backlog up to its commit.
A later successful push includes all retained commits. Each Git command has a 60-second timeout and no interactive
credential prompt. Raw Git/SSH/hook output is never stored: `ai_manager/push_diagnosis.py` keeps the last 8 KB of
a failed command's output, masks key-shaped values (GitHub/`sk-`/`xai-`/AWS keys, PEM blocks, `KEY=value`, URL
credentials, the auth token) and parses it into a safe reason: `github-push-protection` (rule GH013, secret type,
commit, `path:line`, and GitHub's unblock URL), `rejected-non-fast-forward`, `auth-denied`, `repository-not-found`,
`network`, `hook-declined` or the generic `git-push-or-verification-failed`. The receipt, the `github_backup.result`
event and the project API carry `reason`, a readable `message`, `detail` and at most three redacted `excerpt` lines.
Authentication failures distinguish reading the push destination from sending the commit and record the credential
source label. The project menu and tab tooltip show the message. Before pushing, a cheap local scan of the commits being pushed
adds `warnings` (secret type, `path:line`, commit; never the value) when it sees literal key-shaped strings. It is
advisory: it never blocks the push and GitHub's verdict wins.
Push-protection recovery (`GitHubBackup.recover_push_protection`): when the push result is `github-push-protection`
and every flagged location is under a test path (`tests/`, `fixtures/`, `test_*`, `*_test.*`, `*.spec.*`), the app
calls GitHub's `POST /repos/{owner}/{repo}/secret-scanning/push-protection-bypasses` with reason `used_in_tests` and the
`placeholder_id` from each unblock URL, using the project's tier token, then retries the push once. The receipt and
`github_backup.result` event carry `bypass` (file, line, type, commit; never values). If any hit is outside test paths,
the project has no tier token or the API call fails, nothing is bypassed: the receipt stays needs-attention with the
exact message and one short chat notice is posted in the project's chat. At most one bypass attempt and one notice per
blocked commit set (`github_bypass:<project-id>` setting stores only hashed keys), so there are no loops.
**Push to GitHub now** (project menu, next to **Pull updates now**; GitHub-origin projects only, never offline ones, and
the server refuses offline projects) is the owner's manual override of the deploy gate: `POST /api/projects/<id>/push` (owner session and
CSRF token required; manager/worker turns and automatic notices never call it) pushes exactly the current local main
HEAD through the same `GitHubBackup.push` code, credentials and redacted failure diagnosis as the background backup
(`unverified=True` flag), never forcing. The menu shows the result: success, or the parsed reason (for example the
secret-scanning message with file and line). A successful manual push is recorded in the receipt as
`unverified` (commit, `unverified_at`) and shown as "pushed before verification"; it also ends the waiting gate, so the
background job does not push again. A later successful deploy of the same commit makes the receipt normal/verified
(its attempt finds the remote already there, so nothing is pushed twice); a deploy of an older commit is not pushed over
the newer main. A failed manual push leaves the receipt and the gate untouched. A newer failing deploy changes nothing on
GitHub; the existing auto-repair handles it.
An untouched repository with an unborn `main` or `master` and an empty GitHub remote is synced with reason
`empty-repository`; no artificial commit is created. Existing remote history, other local refs or uncommitted files
still require attention when the local main branch is missing.

Before the first push, and every subsequent attempt, the application queries the actual remote branch and verifies
that it is an ancestor of the local branch. Shallow history, unavailable history or a diverged remote refuses only the
backup. The verified commit ID is pushed explicitly, so changes arriving during a push stay pending for another attempt.
Local and remote commits remain intact on rejection. No content scan blocks a backup or project creation; key-shaped
literals are stopped earlier, by the worker check.

Never commit real credentials (RULES.md rule 10): use environment variables or ignored files. Tests needing
key-shaped values build them at runtime. The worker check (`scripts/worker_check.py` / `run_gate` in
`ai_manager/core.py`, run after every worker turn) scans the task's commits (`base..HEAD`) with
`push_diagnosis.precheck` and fails with `file:line` and "build key-shaped test values at runtime (rule 10)", so the
literal goes back to the same worker as a repair round instead of reaching main and GitHub.

Enable GitHub's server-side protection as well: repository **Settings → Advanced Security** (under Security and quality)
→ enable **Secret Protection**, then enable **Push protection** in that section. Availability depends on repository and
plan; an organization may manage this setting. Follow the current
[GitHub setup instructions](https://docs.github.com/en/code-security/how-tos/secure-your-secrets/prevent-future-leaks/enable-push-protection).
Provision the service user's normal write access to each origin separately. A protected push rejection stays
needs-attention and retries, except the test-path-only automatic bypass described above; no secret value is ever stored.

Permanent coverage: `tests/test_github_backup.py`, `tests/test_manual_push.py`, `tests/test_push_diagnosis.py`,
`tests/test_push_protection_recovery.py`.

### Offline projects and visibility badges

A project whose `github_tier` setting (`github_tier:<project-id>`, the single source of truth) is `offline` is
local-only. **Create offline project** in the project menu asks for a name, creates the folder next to GitHub-created
projects, runs `git init -b main` with an initial commit and registers it as offline (`POST /api/projects/offline`);
nothing contacts GitHub. Offline projects are never uploaded: `ai_manager/github_backup.py` skips them completely (no
network or git calls, no receipt, no needs-attention state, no retry), rename and token-based push are rejected by the
backend with a clear error, their GitHub buttons and warnings are hidden, and no code fetches or pushes to any remote
that happens to be configured. Tasks, worktrees, local merges, tests and deploys work as for other projects.

Each project in the menu shows a badge: **Public** (green), **Private** (red) or **Offline** (gray); none when the
visibility is unknown. Public/private is cached in `github_visibility:<project-id>` when a repository is created and is
refreshed by `POST /api/github/visibility/refresh` (stale after 24 hours, at most 5 read-only `GET /repos/{owner}/{repo}`
calls per request, offline projects excluded). Rendering never calls GitHub. Tests: `tests/test_offline_projects.py`.

### Create and rename a project on GitHub

Git projects under `AI_MANAGER_PROJECT_ROOTS` are discovered at startup. On Main, the machine button opens **Projects**,
where you can choose a project on any machine. The selected project's name follows **☰**
and **+ New** in the top row. **Manage projects** (▾ left of the model picker) holds project actions and **Machines**. Choosing, creating or importing a project opens its **Conversation** view. Refreshes keep the
current view.

Each browser remembers the open project in `localStorage`, and reopening, reloading or signing in
again opens it. Open windows keep their own project; a new window opens the one selected last. With nothing saved, or a
project that is hidden or gone, or a saved All selection, the most recently used visible project opens.

**Change display name** only edits the label; its editor also offers copy buttons for the repository's SSH and HTTPS links.
**Import from GitHub** opens a small sheet: a search box over your repositories
(`GET /api/github/repos`, from the saved Personal token; without one the list says so and points to Settings → GitHub) and an
"Or paste a link" field that takes any github.com https or ssh address. **Import** (`POST /api/github/import`) clones into
the first project root with `git clone` (argv, no shell, 5-minute timeout; the token goes only through the environment, never
into argv, logs or responses), registers the project, selects it and shows `Imported to <path>`. A fresh clone in the
machine's configured Company organization is registered as Company. Other fresh clones are registered as Personal.
An HTTPS clone uses the selected tier's token if available. An SSH clone uses the machine's SSH identity to read the
repository. Subsequent pushes use the saved project's tier and require that tier's token on this machine. A matching
checkout is reused with its existing registration, if any.

The repository actions are create, import, rename, Pull updates now (see [Incoming GitHub updates](#incoming-github-updates))
and Push to GitHub now; **no code or route deletes a repository on GitHub**
([Delete project…](#delete-a-project-from-this-computer) removes the local folder only). The project API client
(`ai_manager/github_projects.py`) refuses every request except `GET /user`, `GET /user/repos` (the import list),
`GET /repos/{owner}/{repo}` (visibility), `GET /user/memberships/orgs/{configured-org}`, `GET /orgs/{configured-org}`,
`POST /user/repos`, `POST /orgs/{configured-org}/repos` (exactly the saved organization only), and
`PATCH /repos/{owner}/{repo}`. The push-protection bypass described above is the backup's own single request.

*Credentials.* **GitHub Settings** has separate **Personal token** and **Company token** password fields, each with
**Save**, **Validate**, **Replace** and **Remove**. Save validates a new token; Replace validates and replaces the saved
token only on success. Validate checks the saved token again without returning it to the browser. Remove deletes only
that tier's local credential file; it does not revoke the token on GitHub or delete a repository. Pasted values are
cleared after an operation and never stored in browser local/session storage.

Both tokens must be GitHub **classic** personal access tokens with **only the `repo` scope**, leaving `delete_repo`
unticked. The server checks `GET /user`, rejects fine-grained tokens and rejects every scope other than `repo`.
`repo` is broad (read/write access to repositories). Personal uses `~/.config/linko-bot-manager/github-token`
(override `AI_MANAGER_GITHUB_TOKEN_FILE`); Company uses the sibling `github-company-token`
(override `AI_MANAGER_GITHUB_COMPANY_TOKEN_FILE`). Files have mode 0600 in a private 0700 directory, outside Git.
No token is put in SQLite, events, logs,
API responses, tasks, prompts or Git configuration. Token request validation errors also omit submitted inputs.

Company validation checks membership and public repository creation policy for the configured organization when
GitHub exposes them with `repo` scope. Known inactive membership or a policy denial blocks validation. If GitHub does
not expose membership/policy, the UI says permission could not be fully checked; actual creation remains authoritative.
No extra token scope is requested. Revalidate after changing the organization.
The [organization membership API](https://docs.github.com/en/rest/orgs/members#get-an-organization-membership-for-the-authenticated-user)
and [organization details API](https://docs.github.com/en/rest/orgs/orgs#get-an-organization) document these permission
checks and their scope limitations. See the
[GitHub organization repository API](https://docs.github.com/en/rest/repos/repos#create-an-organization-repository).

Each tier uses its own token for **create, rename, application backup push and incoming fetch**. A missing token disables its create
option, hides its menu rename action, and blocks rename/push and warns on incoming fetch; there is no fallback to the other
token or SSH. Stored remotes keep the SSH URL style; for tiered projects, backup and incoming sync use the equivalent HTTPS URL
and an ephemeral askpass helper: the credential is passed only in the network subprocess environment, never in command
arguments or a remote URL. The helper contains no credential and is removed after the operation. Projects
without a saved tier use the service user's Git credentials.

*Destinations.* The single **Company organization** is saved in **Settings → GitHub**.
Use its GitHub name (1–39 letters/digits with single hyphens between them), not a URL. Company needs both the Company token
and the organization; leave it blank to make Company unavailable.

*Create project*: choose a name and **Personal** or **Company**. Personal always creates a **private** repository in
the token owner's account via `POST /user/repos`. Company always creates a **public** repository directly in the
configured organization via `POST /orgs/{configured-org}/repos`. The dialog requires an explicit “will be public”
confirmation. For Company, the manager prepares `<first project root>/<name>` with `git init -b main` and one initial
`README.md` commit before creating the public GitHub repository. A preparation failure removes the prepared folder.
On success it sets `origin` and registers the project so the existing backup can push. Personal creates on GitHub before
initializing and registering the local project. No transfer, copy, mirror, publication or destination-change action exists.
The saved tier survives rename and organization changes.

**Rename project** in **Manage projects** on Main lists projects by machine whenever either GitHub tier is
configured. It selects the current project if eligible and displays the chosen repository's GitHub owner and name.
Unavailable projects remain listed with a reason. Main uses its Personal or Company credential for the selected
project. The hosting machine validates the project and destination before Main renames the GitHub repository.
The host then rechecks the checkout under its fence, moves the folder, updates `origin` and its push URLs, repairs
retained worktrees, and updates the project registry, Wiki history and chat working directories together. Project
identity, open and parked chats, custom display names, visibility, and project settings and records are preserved.
GitHub redirects the old name, and Main refreshes the Projects switcher after confirmation.

Remote rename requires this feature on Main and each VM that hosts a project to be renamed. A VM can use its existing
local rename dialog with its own token. Offline projects, missing GitHub origins, running tasks or executions, the
Bot Boss checkout, and saved deploy setups or pending deployments are blocked. Deploy settings and services embed
the folder path.

If the host confirms a failure and restores the checkout, Main rolls the GitHub name back. Main checks the
operation's durable record after a lost reply. If the outcome remains uncertain, the dialog shows the confirmed
steps and lets the owner retry. The same operation can be resumed after closing the dialog or restarting either
machine.

The rename report shows each step as `done`, `failed`, `rolled back`, or `not run`. If project creation fails,
the app removes a newly created empty local folder where possible. A GitHub repository left by a failed creation
can be deleted or reused on GitHub. Restricted instances reject the GitHub routes and the peer rename operation.

Permanent coverage: `tests/test_github_projects.py`, `tests/test_github_projects_browser.py`, `tests/test_project_rename.py`,
`tests/test_project_rename_browser.py`, and `tests/test_restricted_browser.py`.

### Delete a project from this computer

**Delete project…** (main instance only), in **Settings → Projects** or at the end of the project menu's actions,
permanently deletes the selected project's folder and
removes the project from Bot Boss. There is no trash or backup, and nothing on GitHub is deleted, pushed or changed.
The dialog shows the exact folder, and its **Delete forever** button is the one confirmation. The button works once the check
has finished and no refusal below applies; local-only work and an incomplete check only warn. While a refusal applies it stays
disabled, with the reason and a **Check again** button.

Projects can lie inside each other. Deleting an inner project deletes only its own folder; the project around it stays
registered and is otherwise untouched. Deleting an outer project also deletes every registered project inside its folder:
the dialog names each one, the lists below cover them too, and the request carries their ids. If that set has changed
since, the server refuses and asks to reopen the dialog. The whole set is one deletion: it starts, finishes, or comes
back paused together, and every refusal below applies to each member.

The dialog lists what exists
only here (`GET /api/projects/<id>/delete-check`, `ai_manager/local_only.py`): commits of any branch, tag or detached
HEAD that GitHub lacks (asked live with `git ls-remote`, else compared with the last fetched copy), stashes,
uncommitted, untracked and ignored files, or no GitHub copy at all, plus task workspaces and waiting tasks. Each list
shows at most 5 entries and a count. Any part that could not be checked is named; the dialog never calls it safe.

`POST /api/projects/<id>/delete` (`path`, `inside`; owner session and CSRF; `ai_manager/project_delete.py`) verifies the
shown folder and the projects inside it again. No manager or worker tool can call it. It refuses with a plain reason while
- a worker, a manager turn, a held message, a merge or any deploy is pending or running, or a GitHub update of the
  project does not finish within 30 seconds; work in a project that contains the folder blocks too, and the reason names it;
- the path is reached through a symbolic link, is outside the projects folder, is or contains that folder or a home
  folder, overlaps Bot Boss's checkout, installation, data or settings, or has something mounted inside.

The check and the change to status `removed` are one transaction under the checkout fence, with a
`project_deleting:<id>` marker, so no task, chat, sync, push, merge or deploy can start in the folder afterwards; other
projects keep working. Only a project around the folder cannot start work until the deletion ends, so then the fence stays
exclusive: workers of every project start a little later, and new chat messages wait. No project can be added inside a
folder that is being deleted. Waiting and held tasks are cancelled, the projects' own `assignment-workspaces/` folders go
first, then the project folder. Symbolic links are removed, never followed. If something cannot be deleted (for example
files of the worker user), the rest is still deleted, the message names what remains, and the project stays visible and
**paused** for another try; there is no sudo or host-helper step. A restart during a deletion ends the same way.

Chats, task history and saved Wiki versions stay in the database. Settings of the old folder (deploy setup, GitHub
receipts, tier) are cleared and Autopilot goals are stopped. Discovery leaves a removed project alone; importing the
repository again, creating a project with that name or adding the path (`Registry.add`) brings the same project back.
Tests: `tests/test_project_delete.py`, `tests/test_project_delete_browser.py`.

## Deploy

`scripts/deploy.py` is the only deploy mechanism for every project with a saved setup: wait for idle under the checkout
fence, back up, deploy `main`, check health, and automatically roll back on failure after changes begin. The installed manager runtime adapter also runs its full backend suite once, backs up SQLite,
restarts its service and checks scheduler/authentication health; failures restore code and database. When the commit changes a file of the
installed cloud approval service, that root copy is updated in the same deploy and goes back with the app ([Root cloud approver](#root-cloud-approver)). The suite is
`scripts/full_suite.py` from a disposable worktree at the commit being deployed (`test_cmd`; see [Run and develop](#run-and-develop)).
**The deploy gate does not run browser tests** (they flake under load and only a UI change can
break them; the worker checks cover them, see [How work runs](#how-work-runs)). Rollback, database, deploy and safety unit tests stay in the gate.
`test_seconds` in `DATA/deploy/installed.json` (default 3600) bounds the whole run.
The suite runs before `uv sync` (which waits for the stopped service), so a venv without pytest-xdist
runs the parallel phase in one process instead of failing. External command
and user-systemd service setups use the same consumer, lock, queue deadline, backup/health/rollback phases and receipts.
A test or health failure of a task's own deploy goes back to that task as a repair round (see Repair rounds in
[How work runs](#how-work-runs)); the receipt carries `repairable` for it. The short
result is `DATA/deploy/last-deploy.txt`.

While a request is pending no new work starts and nothing merges, in any project (the
checkout fence, `ai_manager/fence.py`; running tasks of other projects finish or wait to merge, and the deploy waits for idle across all of them), but never for more than 30 minutes: the watchdog withdraws a request that has not
reached its backup by then (the wait for idle is bounded the same way), tells the originating chat, and the queue runs on.
A request past its backup finishes or rolls back by itself.
An active manager chat turn is running work too (an unfinished execution), so the restart waits for it to finish; it is
never cut off by a deploy. An owner message sent while the fence is held (the restart itself, or a brief merge) is
accepted and shown as `queued`: it is kept as a `chat_held:` setting with no execution, so the
deploy's idle check does not see it, and the first scheduler tick with the fence free (normally the restarted service's)
starts it, oldest first, as an ordinary turn. Worker-result deliveries are refused then and retried later.

The deploy mechanism installs itself (`scripts/install_service.py`; the manager at startup when run by the checkout's owner; the
Update screen's Install button, `POST /api/self-update/install-deploy`). Manual fallback, no sudo:
`python3 scripts/install_deploy.py`. Manual deploy: `python3 scripts/deploy.py --now`; it
targets the installed runtime's registered project and respects its saved setup, including
replacement or removal; before registration it uses the bootstrap installation. Other project deploys use the manager's `deploy` action.
Additional instances of the same code are restarted and health-checked by the same deploy; see
[Deploys cover every instance](#deploys-and-models-across-instances).

Each project has one setup in SQLite (`deploy_setup:<project-id>`), read through `deployment_status` and replaced with
`manager_action` action `save_deploy_setup`, `project_id` and `setup`. The owner API has the same contract:
`GET /api/projects/{id}/deploy-setup` and `PUT /api/projects/{id}/deploy-setup` with `{"setup": {...}}` (or `null` to remove).
The installed runtime's own project is the exception: its row is only the marker `{"runtime": true}`, and the setup
is always the current `DATA/deploy/installed.json`, read at use time by status, the deploy request, `scripts/deploy.py`
(health checks and rollback). Edit that file to move a port or service; a missing or unreadable file is reported as an
error, never replaced by an old copy.
Replacement/removal is rejected while any deployment is pending. A request freezes that setup and project path;
another project's request cannot be mistaken for it. A project without a setup creates no request until one is saved.

**Automatic deploy setup.** The saved setup stays the one source of truth; the repo file `.linko-deploy.json` only seeds
it once. After a passing merge in a project with no saved setup (and no verdict below), the application queues one
worker task titled **Create deploy setup** (deduplicated while one is queued or running; the task that creates the
setup never queues another). Its built-in objective tells the worker to inspect how the project runs, add
backup/deploy/health/rollback scripts with permanent tests on disposable directories and fake `systemctl` shims, write no
credential values, and commit `.linko-deploy.json`: the four argv arrays (`deploy_command` or `service`,
`backup_command`, `health_command` or `health_url`, `rollback_command`) in the schema `save_deploy_setup` accepts.
When a merge brings in a valid file and the project has no saved setup, the application validates it with the same
setup validation (backup, health and rollback mandatory), saves it and requests the normal deploy through the bounded
backup/health/rollback path in the same fence hold. A saved setup is never overwritten by the file, and a setup removed
after it was seeded is not recreated from the same file. An invalid file is recorded as the reason on the task's merge
result (`invalid .linko-deploy.json: ...`) and queues nothing further. A project with nothing deployable (library,
docs-only, empty) gets `{"none": true, "reason": "..."}`; the application records it, stops auto-queuing for that
project and reports `not deployable: <reason>`.

Example setup (commands are argument arrays, executed without a shell from the project's checkout):

```json
{
  "deploy_command": ["/srv/example/ops", "deploy"],
  "backup_command": ["/srv/example/ops", "backup"],
  "health_url": "http://127.0.0.1:9000/health",
  "rollback_command": ["/srv/example/ops", "rollback"]
}
```

Use `service: "example.service"` instead of `deploy_command` for a user systemd service, and `health_command: ["...", "..."]`
instead of `health_url` for a command that exits zero only when healthy. Backup, health and rollback are mandatory;
an incomplete setup is rejected. Health URLs must return 2xx. Each command is bounded to 120 seconds, HTTP probes to
five seconds, and health retries to the configured health window. Commands receive `DEPLOY_REPO`, `DEPLOY_COMMIT`,
`DEPLOY_PREVIOUS` (empty before the first receipt) and `DEPLOY_BACKUP_DIR`. The consumer saves a Git bundle and release
metadata there before invoking `backup_command`; that command must capture the live release and app data needed by
`rollback_command`. Rollback must restore/restart that release and data, including on the first deploy; its health is
checked again. Keep backup/rollback operations outside versioned code that a deploy could replace. A failed backup
prevents deployment; failed recovery is reported as `rollback_failed`. Receipts of healthy commits are per repository.

Permanent coverage: `tests/test_project_deploy.py`, `tests/test_core_deploy.py`, `tests/test_deploy_script.py` and
the merge-only cases in `tests/test_core.py`.

Concurrent consumers wait on the deployment lock and re-read the request after it is released; a systemd consumer can
resume a request abandoned by a manual caller. During the idle wait, `DATA/deploy/state.json` records the deploy PID,
blocker counts and bounded record identities, refreshed at least every 30 seconds (also in `deploy.log`). Queued,
held and retry-delayed tasks remain durable and do not block restart; unfinished executions, task leases, running
tasks, streaming messages and running deliveries do. Stale leases are reconciled by the queue runner only after
both the runner and its recorded process are gone, preserving workspaces and limiting recovery retries.

**Main and Coding source workflow.** The canonical history is `main` in
`Linkoge/Linko-Bot-Boss`. Start development on Coding from the current
`origin/main`, work on a task or integration branch, and publish reviewed
changes through the normal gates. Refresh `origin/main` before integration
and again before publishing. Merge independent history on an integration
branch after saving both checkout tips and reviewing any local changes.
Both live checkouts advance by fast-forward to the same validated commit
and deploy through their own health checks, backups, and rollback.
Record the running commit from each health endpoint. Keep runtime databases,
secrets, systemd configuration, and installed privileged launchers local to
each host. Before updating a root-owned launcher, review and verify the
installed copy separately.

## Public access through a tunnel

The service listens on `127.0.0.1` only (uvicorn runs with `proxy_headers=False`); a tunnel such as cloudflared
forwards its public hostname to it. Single owner, username/password login (Argon2 hash,
one-time setup token, revocable sessions); there is no Google sign-in.

- **Hosts**: `AI_MANAGER_ALLOWED_HOSTS` (localhost and the Tailscale name) is always extended by
  `AI_MANAGER_PUBLIC_HOSTS` (comma-separated; no built-in default, so the main app accepts only what is configured;
  a restricted instance lists its own hostname in `AI_MANAGER_ALLOWED_HOSTS` or `AI_MANAGER_PUBLIC_HOSTS`). Other `Host` headers get 400; a cross-site `Origin` on a write gets 403.
- **Short login name**: `AI_MANAGER_LOGIN_ALIASES=HOST:NAME[,HOST:NAME]` lets the owner type NAME instead of the account's own login name, at that
  hostname only. It is the same account, password and attempt limit; the own name keeps working everywhere. A malformed value stops the start.
  There is no CORS: the API sends no CORS headers.
- **Client IP**: `CF-Connecting-IP`, then the right-most untrusted `X-Forwarded-For` hop, are believed only when the
  direct peer is in `AI_MANAGER_TRUSTED_PROXIES` (default `127.0.0.1,::1`; IPs or CIDRs). Otherwise the peer address is
  used. Login and setup-token attempts are throttled on that real address (10 per IP and 100 in total per 15 minutes),
  so one visitor cannot lock out the owner behind the shared tunnel address.
- **Client allow-list**: with `AI_MANAGER_ALLOWED_CLIENTS` set (IPs or CIDRs; Add User writes the joined PC's Tailscale IP
  there), every request from another address gets 403 before the host check and login; loopback health checks pass. Only
  `X-Forwarded-For` from a trusted peer counts (right-most hop; `CF-Connecting-IP` is ignored). Unset: no restriction.
  See [docs/ONBOARDING.md](docs/ONBOARDING.md#32-isolation).
- **Cookie**: `ai_manager_session` is `HttpOnly`, `SameSite=Strict`, `Path=/`, and `Secure` when
  `AI_MANAGER_SECURE_COOKIE=1` (default) or the request is https (including `X-Forwarded-Proto: https` from a trusted
  proxy). Sessions last 30 days by default (`session_seconds`, overridden by `AI_MANAGER_SESSION_SECONDS` in seconds).
  Active sessions refresh their database expiry and cookie together at most once per hour (half the lifetime for
  lifetimes under two hours). This applies to the main and per-user/restricted instances; idle sessions past expiry
  are rejected. Logout immediately deletes the session and expires the cookie with the same attributes.
- **Setup**: `POST /api/setup` answers 409 as soon as an owner exists, without using a throttle slot.
- **Headers** on every response: CSP (`frame-ancestors 'none'`), `X-Frame-Options: DENY` (only `/usage` may
  be framed, by the app itself), `X-Content-Type-Options`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy`/`Cross-Origin-Resource-Policy: same-origin`,
  `Permissions-Policy` (microphone for this origin only), `Cache-Control: no-store`, and
  `Strict-Transport-Security` over https.

Permanent coverage: `tests/test_public_access.py` and `tests/test_sessions.py` (disposable data; cookie security,
sliding renewal, expiration and revocation in both instance modes).

## Incoming GitHub updates

Machines used in turns automatically fetch GitHub origins every five minutes and immediately before dispatching
work for that project. Set `AI_MANAGER_GITHUB_SYNC_SECONDS` to change this interval (seconds, minimum 10).
Offline projects and projects without a GitHub origin never fetch. Restricted instances do not sync their checkout.
The top-corner project menu includes **Pull updates now** and reports the result; project rows show sync warnings.

Only a checkout on `main` syncs; a local main without a commit starts at `origin/main`
([Repositories without a commit](#repositories-without-a-commit)). Tracked local edits, deletions and renames are first committed on `main` as the bot
identity (`Save local changes in project folder before merging task`, the same step task merges use), then `origin/main`
comes in; on a conflict the folder's file stays at its path and the incoming one is saved as `<name> (AI version).<ext>`.
Untracked and ignored files are never touched or counted as dirty, and nothing is discarded or forced. The sync runs
under the checkout fence. Active project tasks or deploys defer the update. An empty GitHub repository is not a warning
(the backup push creates `main`); a remote whose default branch has another name shows one plain line, and remote
branches are never renamed or deleted. A saved deploy setup uses the existing bounded deploy request queue, backup, full tests, restart, mandatory
health check and rollback; self-updates use the same installed self-deploy adapter and restart all instances together.
Task dispatch waits for this check and any requested deploy. A failed fetch retries once (each Git command has a
60-second timeout), warns, and allows work to proceed. Other projects continue while the fetch runs.

Diverged branches show “Out of sync with GitHub, needs attention” in the ▾ project menu and the button tooltip, and stop automatic fetch/update attempts until the
owner reconciles local main and its origin tracking ref. Tasks can still run with the warning. No automatic merge,
rebase, reset or force operation resolves divergence. A failed incoming step records its **operation** (`fetch`, `refs`,
`merge`, `deploy`, or `update` for an unexpected error) and a **cause** (`auth-denied`, `repository-not-found`,
`missing-main`, `network`, `missing-ref`, `local-changes`, `local-lock`, `not-fast-forward`, or `unknown` with up to
three redacted excerpt lines) in the same `github_sync:<project-id>` status, reusing `ai_manager/push_diagnosis.py`
redaction (`diagnose_incoming`). Only the fetch is retried (two attempts), and only fetch messages say so. The next
successful sync replaces the status, clearing the warning. Busy/deferred results are informational (muted text, not a
sync warning) and never replace the last real status (synced, ahead, updated, warning, diverged, excluded): the busy
attempt is recorded as `busy_since`/`busy_reason`/`attempted_at`, retry timing is unchanged, a later real result clears
`busy_since`, and the UI shows a `busy_note` only after more than 30 minutes of continuous busy (with no prior status the
busy result itself is stored); the project menu shows every reason as wrapped text beneath the project name row.
GitHub receives verified changes about **15 minutes after merge**, once deployment succeeds; the other machine then
receives them on its next idle check or before its next task. This is intended for machines used in turns, not
simultaneous editing.

Permanent coverage: `tests/test_github_sync.py`, `tests/test_github_sync_diagnosis.py`.

## Multiple instances and the restricted work instance

One shared copy of the code can serve several instances. Each instance is only settings: its own data directory (database,
login, workspaces, setup token), port, systemd unit and env file. There is no per-user routing inside the app, so each
instance has one owner login (`python -m ai_manager.cli setup-owner` with that instance's env). A registered instance appears
in Main's usage dashboard by itself; one of another Linux user first needs
[read access](docs/USAGE_SUMMARY.md#read-access-to-an-instance). The main instance
uses the defaults: `AI_MANAGER_DATA` `~/.local/share/linko-bot-manager`, `AI_MANAGER_PORT` 8787,
`AI_MANAGER_PROJECT_ROOTS` `~/projects`.

An instance that runs as another Linux user sees the code through its root host adapter. The permanent layout
(`scripts/instance_adapter.py plan|apply|add NAME`, `check`) bind-mounts the whole checkout read-only with `.git` and
secrets masked. Read access comes from the shared group `linko-code` with setgid directories and a default ACL that
git rewrites inherit. The deploy and doctor check every adapter before a restart (`code_view.inspect`). An adapter that
mounts single paths instead must list every top-level runtime path (`RUNTIME_PATHS` in `ai_manager/code_view.py`). See
[INSTALL.md](docs/INSTALL.md#6-optional-extra-instances), “Instances as other users”. Permanent coverage:
`tests/test_code_view.py`, `tests/test_instance_adapter.py`.

### Projects switcher

Manage projects → **Machines** (owner only; hidden on a restricted instance) lists saved machines (name + URL) of
your other Bot Boss instances. Clicking one navigates the same window/PWA to that URL. **Add machine** takes a name and an
http/https URL (a bare `100.x.y.z:8787` or MagicDNS name gets `http://`).
The list is the union of two sources, served by the owner-only `GET`/`PUT /api/machines` (`ai_manager/machines.py`; local
entries: http/https only, no credentials, query or fragment, unique names/URLs, at most 50):

- **Shared list**, `ai_manager/machines.json` (committed: only `name`, `url`, optional tailscale `hostname`, and `main` on
  Main's own entry; no secrets). On read only tailnet addresses are kept (100.64.0.0/10, `*.ts.net`, a bare MagicDNS name); anything else is dropped with a log
  line, so a repo change cannot add outside links. Every machine shows it, in its order: Main's entry comes first (Main moves
  it there, whatever it is named). Main also keeps `"main": true` on its own entry and on no other. The other machines
  recognise Main only by that mark and the entry's Tailscale address: names, local entries and request headers never
  count, and with no mark or several they refuse Main's project messaging and menu directory exchange.
- **Local entries** in this instance's settings (`machines`, plus `machines_hidden` for shared entries removed here). A local
  entry with the same url (or hostname and port) overrides the shared one (rename, hide).

The entry whose host is one of this machine's own Tailscale names/addresses (`tailscale status --json` Self) or the request host
is marked "This machine". **Find machines** (Main only, `AI_MANAGER_MACHINE_ROLE=main` or the Main fallback; `POST
/api/machines/discover`, also hourly from the runner loop) runs `tailscale status --json`, probes each online peer's
`/api/version` on port 8787, this server's port and `AI_MANAGER_DISCOVERY_PORTS` (2 s timeout), and adds responders to
`machines.json` (`ai_manager/machine_discovery.py`; skipped cleanly without tailscale; a VM refuses with 409). Only Main
writes and commits the file. Once a Main entry is marked, shared edits, syncing and discovery also require that entry
to match this machine's Tailscale identity. The normal backup after a deploy carries the list to GitHub and VMs get it
with their auto-update. A saved list never holds two entries with the same name or address (the first wins). Each
instance keeps its own login.

While a deploy is pending, the saved list remains readable and machine-list writes wait for the deploy to finish. When
upgrading an older release that rewrites the list during a deploy, the deploy preserves that commit in history and
restores the tested tree before starting the service. This applies only when the older release removed or moved the
Main marker, possibly moving one row to the front. Other checkout changes stop the deploy.

**Machine button** (left of ▾ in the top row; not on a restricted instance). A tap (or Enter or Space) opens the menu
below. A hold of half a second (or a right-click, the ContextMenu key or Shift+F10) goes back to the project viewed just
before this one, on this machine or another; the project left becomes the one the next hold returns to. With none saved,
or one that is no longer shown, it opens the menu, and so it does, with a short note, when that machine does not answer.
For a project on another machine the button shows that machine's first letter (two letters when another listed machine
starts with the same one), otherwise ▦. It is named "All machines and projects. Hold to go to <machine or project>".
Each machine keeps its current and previous project in browser storage. On a switch the machine and project being left
travel in the URL fragment (`#from=`); the destination accepts them only when the machine matches an entry of its own
list, removes the fragment and always opens its own entry's URL.

**Reopening.** The app reopens the project open when it was closed. The installed app always starts on its own machine,
so when it was last left for another one, a new launch of it goes on to that machine (`#resume`), which opens the project
last open there. Only a new app window on the plain start page does this: not a browser tab, a reload, Back, a link with
its own destination or the share screen. A machine that does not answer is not followed; the app stays where it started
and says so.

**Projects.** A full screen with every listed machine and its visible projects. The order is the same
on every machine and never depends on use: machines as in the list (Main first), projects by when they were added. The current machine and project are highlighted. One tap opens a project, here or on its own machine; a machine's title switches to it. ×, Escape
and Back close the menu. Its header also has **Connections**
([Project messaging and Connections](#project-messaging-and-connections)); on another machine that button opens Main's screen.

- For another machine the project id travels in the same fragment. The destination uses it only to select one of its own
  shown projects, also when you must sign in there first, and ignores anything else.
- Main collects visible projects during its regular project messaging polls, including from machines that answer the
  project list but do not support messaging. The list carries project id, display name and order. Hidden, archived and
  removed projects are excluded. Main includes its own projects and sends the directory to compatible VMs in the same
  exchange. VMs match rows by exact URL against their own list and use their local names and destinations. The directory
  is display data for the switcher and is never included in an AI prompt.
- The owner-only `GET /api/machines/projects` reads the local directory without contacting peers. After about 90 seconds
  without a directory, or before one arrives, a VM shows `unknown` and keeps previously saved projects enabled.
  `unknown` also covers a poll with no HTTP response. `offline` means an HTTP 502, 503 or 504 and disables that machine's
  projects while keeping its title tappable. A machine without the project list endpoint says `needs update`. One that
  refuses the project list or sends an invalid answer says `project list unavailable`.
- The bridge's `GET /api/peer/projects` still answers only listed machines matched by their real Tailscale address.
  `AI_MANAGER_ALLOWED_CLIENTS` still applies first. A restricted instance can return its one project under the existing
  access check and cannot participate in the directory exchange.
- Main also reads each machine's usage from `GET /api/peer/usage`: numbers, and the names of its registered instances and
  projects. The same check applies, but only the entry marked `main` is answered. See
  [automatic collection](docs/USAGE_SUMMARY.md#automatic-collection).

Each saved machine shows its version next to its name: green **latest** (same or newer commit count than this machine),
orange **behind by N** (commits on main), or in gray **unknown** (no HTTP answer reached this server), **offline** (an HTTP
502, 503 or 504) or **unavailable** (any other answer that is not a Bot Boss version). This server fetches every
saved address's `GET /api/version` over the tailnet in parallel with a 3-second timeout (owner-only
`GET /api/machines/versions`), so the page's CSP and CORS stay unchanged.

### Remote access (Main → VM over SSH)

Settings → **Remote access** (Main only; the panel is hidden on a VM or instance and every `/api/remote*` call is refused
there with 403) lets Main fix its VMs without the owner relaying prompts. The direction is Main → VM only: VMs never get
a key or a path into Main.

- **Key.** On first use Main creates one dedicated ed25519 key in `<data>/remote/` (`id_ed25519` mode 0600, never
  committed, never returned by an API; only the public key is shown). The panel shows the public key and a one-line
  command in code boxes with Copy buttons; the owner pastes it once on each VM:
  `mkdir -p ~/.ssh && echo '<pubkey> linko-main' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys`.
  Host keys are kept in `<data>/remote/known_hosts` (`StrictHostKeyChecking=accept-new`).
- **Per machine** (saved in `<data>/remote/config.json`): SSH user (default `mint`), host (its Tailscale address or
  MagicDNS name from the machines list; only 100.64.0.0/10 and tailnet names are accepted) and repo path (default
  `~/projects/Linko-Bot-Boss`). All three are validated with strict regexes; nothing else is interpolated into a shell.
- **Actions** (`ai_manager/remote.py`, `POST /api/remote/{machine}/{action}`, owner + CSRF), each a fixed command run with
  `ssh -i KEY -o BatchMode=yes` and a timeout: *Test*, *Status* (git log -1, service state, `last-deploy.txt` tail,
  `doctor`), *Update now* (`git pull --ff-only`, `uv sync --locked`, `scripts/install_deploy.py`, restart the user service,
  health check), *Restart*, *Logs* (`journalctl --user -u linko-bot-manager -n 200`). Output appears in a collapsible box.
- **Send task to this machine** runs the VM's own Claude CLI non-interactively in its repo
  (`claude -p --permission-mode acceptEdits`); the text goes over **stdin**, never argv. It runs in the background (up to
  30 minutes) and the output is posted into Main's chat as an *untrusted report* (data, not instructions).
- **The manager.** The manager context carries `remote_machines` (names of
  the reachable VMs plus how to call them), and the manager delegates a worker task that runs
  `python scripts/remote_machine.py ACTION MACHINE` (`task` reads the objective from stdin; exit 0 ok, 1 remote failure,
  2 refused, e.g. no key because this is not Main). The worker reads `<data>/remote/` (`AI_MANAGER_DATA`), so the worker
  user needs read access to that directory.
- **Worker network.** The worker sandbox's egress allowlist (Claude/PyPI/npm) is root-level host configuration outside this
  repository. For workers to use SSH it must also allow **outbound TCP 22 to tailnet addresses
  only** (100.64.0.0/10 and `*.ts.net`) and nothing else; the owner adds that rule once on Main. Until then
  `remote_machine.py` fails with an SSH connection error and the UI buttons (run by the app, not a worker) still work.

### Version and auto-update

The version is derived from git at startup, never bumped by hand: `YYYY.MM.DD.N (hash)`, e.g. `2026.11.28.1873
(c4fe69b)`, where the date is the HEAD commit's date (UTC), N is `git rev-list --count HEAD` and the hash is the short
commit (`ai_manager/self_update.py`). It appears in the project menu,
Settings → **Version** (also on restricted instances) and in `/api/auth-status` (`version`). `GET /api/version` is
unauthenticated and read-only and returns only `{version, commit, commit_count}`.

**Auto-update from GitHub** (Settings → Version, owner's switch, saved as the `self_update` setting) is on by default on
machines other than Main and off on Main, where task merges already deploy. Main is `AI_MANAGER_MACHINE_ROLE=main`, or,
with no role set, a machine where this checkout is a registered project (it merges and deploys Bot Boss itself); any
other role value is a non-Main machine. **VMs and every other non-Main machine must set `AI_MANAGER_MACHINE_ROLE=vm`**
(`python3 scripts/install_service.py --role vm` writes it into `~/.config/linko-bot-manager.env`); the unset fallback keeps
Main behaviour for safety, so Update only checks, and the page says so (`This machine counts as Main (role not set)…`; `doctor.py`
warns). Restricted instances never update (they share Main's checkout).

Every 30 minutes
(first check 2 minutes after start) it fetches `origin`'s main (any remote URL, e.g. an SSH deploy key
`git@github.com:...`; 60-second timeout, no prompts) into `refs/remotes/origin/main`. When main moved ahead, the
installed deploy (`<data>/deploy/installed.json`) runs this checkout, the checkout is on `main` with no tracked local
changes, and nothing runs (no unfinished execution, running/leased task, streaming reply or pending deploy), it
fast-forwards under the checkout fence and queues the existing deploy (gate, backup, restart, health check,
rollback). It never force-pushes or commits: local changes, another branch or a diverged main are skipped and the
reason is shown (a diverged main names the files its local commits change); busy work defers to the next check. One
exception: when every local-only commit touches only `ai_manager/machines.json` (only Main edits that list), those commits
are dropped (`git reset --keep origin/main`) and the update proceeds. The Settings panel shows last checked / last
updated, `Testing…` while a deploy runs, `Update failed: <reason>` from the last failed deploy, and an update button (a
manual check that runs even while the switch is off).

**Light gate:** on a non-Main machine whose deployed commit equals `refs/remotes/origin/main` (already verified on
Main) the deploy runs **no tests**: only an import check (`import ai_manager.web` with the deploy venv, after `uv sync --locked` when the
dependencies changed), then backup, restart, health check and automatic rollback (a failed import or health check leaves or
restores the old release and the Update line shows the short reason). Main, an unset role or an
unverified commit run the full suite; Node-based tests skip when `node` is not on `PATH`. Permanent coverage:
`tests/test_self_update.py` and `tests/test_version_browser.py`.

### Onboarding

Project menu → **Add user** (owner only, main instance only) onboards a restricted user: fill name, email and Windows folder,
review the dry-run plan, paste the one generated PowerShell line on the new PC (as Administrator), and click Apply. The PC reports
its device ID once over the tailnet with a single-use token; provisioning then creates the Linux user, instance, scoped ACLs,
a tailnet-only Tailscale Serve URL (no Cloudflare), Syncthing share and deploy registration, and shows the initial login once. The web app never runs
as root: it spools requests to a root-owned launcher (`scripts/install_onboarding.py`). Setup, credentials, CLI fallback,
troubleshooting and removal: [docs/ONBOARDING.md](docs/ONBOARDING.md).

### Restricted instances

A **restricted** instance (`AI_MANAGER_RESTRICTED=1`, the single mode setting) is for work that is not coding: Word
documents, essays, forms, email, browsing. It requires `AI_MANAGER_PROJECT`, one existing folder, and refuses to start if
that folder contains or sits inside the application code or the instance's data directory (no self-edit). Workers still
run in their usual branch/worktree flow on that one project (a Git repository). The application, not the prompt, enforces:

- **One project.** `POST /api/projects`, `POST /api/github/import` and a status change to `archived`/`removed` are
  rejected; startup registers only the fixed project and hides any other project left in an older database. There is no
  All view: every project-scoped request (portfolio, chat, history, To-Dos, attachments, project routes) is
  the fixed project when `project_id` is omitted and a 403 for any other id.
- **No deploy.** Deployment status/cancel, deploy-setup read/save, and the manager actions `deploy`,
  `deployment_status`, `save_deploy_setup` are rejected; a stored setup is ignored, so merges are merges only and no
  Create deploy setup task is queued.
- **No host agent.** `GET/POST /api/repair` and the manager actions `emergency_repair`/`repair_status` are rejected; no
  host-repair spool is written. Do not install `scripts/install_repair.py` for such an instance.
- The manager is offered a tool without those actions and gets a short restricted note
  (`RESTRICTED_NOTE` in `ai_manager/codex.py`). `/api/auth-status` reports `restricted`, and the UI hides what does not
  apply (CSS only, `body.restricted`, so no script breaks; the server-side rejections are the real protection). Settings
  shows Version, Instructions, Language and Session. Word editing and browsing tools stay
  allowed. Rejections use `Not available on a restricted instance` (HTTP 403, or a rejected manager action).
- **Office mode.** Every instance except Main is a restricted instance, and `/api/auth-status` reports `office` for it.
  The UI is then one clean chat screen, without the project row, view tabs, chat menu, harness button and usage display
  (`body.office` CSS only, no server-side refusal). Chat, voice, attachments, login and automatic background compaction
  work. Its harness, autonomy and worker harness are set from Main's harness Environment picker
  ([Harnesses](#harnesses)), its models from the model picker's Environment selector. It has
  several chats in its one project: see [Office chats](#office-chats).

For the GitHub backup, the synced folder is
a Git repository: put `.git` in the folder's Syncthing ignore list (a `.stignore` file in the folder root
containing `.git`) so Syncthing never syncs repository internals, and add large binaries to `.gitignore` so they are
neither committed nor pushed.

For the setup procedure, see [optional extra instances](docs/INSTALL.md#6-optional-extra-instances). Permanent coverage:
`tests/test_restricted.py`, `tests/test_restricted_browser.py`.

### Office chats

Every Main project has its own chat list. The existing global chat and its history remain stored but are not offered in project menus. On startup the last selected visible project opens; if it is unavailable or was All, the most recently used visible project opens. With no visible projects the app uses the empty global context. Office instances use the same list inside their fixed project.

- **List.** The ☰ button opens the chat list, and **+ New** starts a
  fresh empty chat. Office reuses an open chat that is still empty. Most recently active first
  (newest owner/assistant message), pinned chats at the top; per chat pin, rename and delete. Delete moves the
  chat to the chat archive
  (`archive:<id>` + `chat_archives`, titled with the chat's name), never a hard delete; deleting the open chat opens the
  most recently active other chat, or a fresh one. The search box filters by title and message text on the server.
  Office omits empty parked chats and includes a **Settings** button in the sidebar.
- **Storage.** Each context has one open chat. Its conversation keeps the project id as its context, or `global` for
  **All**. The first chat is the original conversation with its messages and thread. Other chats are parked as
  `chat:<id>`. Opening one swaps the two contexts in one transaction. Drafts, uploads, context choice, compaction
  and Trash follow the chat. **Search in chat** and the manager's history tools can find parked chats and archives.
- **Replies and notices.** A running reply stays with its original chat. Worker results start their manager turn there,
  and background notices with a chat of origin follow it. On Main, a dot marks new activity in a parked chat until
  you open it.
- **Titles.** After the first owner message of a chat, one background call with the project's saved manager model and effort
  writes a short title (about 6 words) from that message. It is
  set once: a later message never retitles, a failed call is not retried, and an owner rename made while the call runs
  wins. Until then (and after a failure) the list shows the first words of the message. The call never blocks the chat.
- **Files.** Uploads stay bound to their chat. The history shows a card with the name and type. The model gets a
  reference with the message. Office managers also get `chat_files`: name, type, path (`text_path` for DOCX) and measured size of every file sent in this chat, with a note to
  open one only when a question needs it. The context is sent in full on a new thread and as changes after that, so the
  list is not repeated every turn, and reopening the chat later keeps the files available.
- **Memory on leaving a chat.** Memory is shared by the chats in each project or All, alongside the project’s Wiki, instructions, tasks, To-Dos, models and harnesses.
  every chat, including a new one, gets the active chat memory as context. When the owner leaves a chat
  (opens another one, presses + New or switches projects), one background memory update runs for it if it has at least `leave_messages`
  (10) new owner/assistant messages since its `memory_mark`, **or** at least `leave_min_messages` (2) new messages and
  `leave_minutes` (15) have passed since its last memory update (since the chat was created, if never). It uses the
  compaction model/effort and the existing new/update/keep/drop pipeline on **only** the messages after the mark,
  merges the result into chat memory, then advances the mark. It never archives, compacts or otherwise changes the chat.
  Main queues overlapping memory updates for the same project and runs them in order. A new thread waits for its
  project’s pending memory. Office uses its single-project schedule. A failed update leaves the mark, so the same messages are read next time (event
  `chat_memory.update_failed`). Automatic compaction checks the open chats against the token threshold. A compaction that finishes after you
  leave still applies to the chat it started in.
- **API** (owner): `GET /api/office/chats?search=`, `POST /api/office/chats` (+ New),
  `POST /api/office/chats/{id}/open`, `PATCH /api/office/chats/{id}` (`title` and/or `pinned`),
  `POST /api/office/chats/{id}/delete`. Opening and + New report the memory-on-leave decision as
  `memory_update`. Main sends `project_id` as a query parameter and omits it for All. Office defaults to its fixed project.

Permanent coverage: `tests/test_office_chats.py` and `tests/test_office_chats_browser.py`.

### Office work: who does it, and the O button

Office mode only; Main's prompts, tools, history and workers carry nothing of it. Code: `ai_manager/office_work.py`.

- **Light** work (letters, rewrites, translation or analysis of short text whose result is a chat reply) is done by the
  manager in the chat. Its context (`office_work`) carries the writing section of `harnesses/office/prompt.md`, read from
  that file so there is one source, and the owner's saved Writing samples.
- **Heavy** work goes to the Office worker: about 20,000 tokens of source or more, or 4 or more documents. So does every
  finished file, however small, since the manager cannot write files.
- **Measured size.** The estimator, the file readers and the threshold (`SMALL_TOKENS`) are those of
  `harnesses/office/tools/office.py`; Georgian counts about 1.6 characters a token, English about 4. Each owner message
  reaches the manager with `request_size` (tokens of the text and of each file, the total, and `handling`: `light`,
  `heavy` or `not_measured`), and `chat_files` has the size of earlier files. A file is measured once, before the first
  turn that may use it, in a child process with time and memory limits (`attachment_size:<id>`). A scan, an unreadable
  format or a failed extraction is `not_measured` with the reason, and never light. Files in the project folder are not
  measured. The size is the application's; the manager acts on it.
- **Models.** An Office task that names no model runs on the newest Opus at low effort and writes the final text. On
  Claude it gets a `reader` sub-agent on Sonnet that works through the chunks (`helpers` in `ai_manager/claude_host.py`).
  Normal chat messages always use the saved manager choice.
- **The O button**, left of Humanizer, marks the next message as important. It turns off when the server accepts that
  message, in another chat and after a reload, and stays on after a failed send. The message shows a small **Opus** mark.
- A marked manager turn, the tasks it delegates or continues, their sub-agents and the turn that reports their result all
  run on the newest installed Opus at low effort, whatever model the manager names. The mark is saved with the message
  (`execution_opus:<execution>`) and with the task's pinned model (`opus_only` in `task.model_selected`), so it holds
  through queueing, a deploy hold, restarts, limit waits and repair rounds. In the worker session every model alias
  resolves to that Opus, so a sub-agent cannot run on another model.
- There is no fallback: at the usage limit the turn or task waits as usual, and without an installed Opus it fails with
  the reason. When the chat or its workers use another provider the button is dimmed and says why. Saved settings never
  change, and the Office cost estimate and its `STOP:` stay in force, priced for Opus. `POST /api/chat` takes `opus: true`;
  Main answers 403.

Permanent coverage: `tests/test_office_work.py` and `tests/test_opus_button_browser.py`.

### Deploys and models across instances

**Deploys cover every instance.** `DATA/deploy/installed.json` (the saved runtime setup of the main instance) gets an
`instances` list: `{"name", "service", "data", "url"}` for each, written by `install_deploy.py --instance NAME` from that
instance's env file, and kept on re-runs (edit the file to remove one). One deploy request then: waits for idle in
every instance database (blockers are labelled `NAME:`); holds every instance's checkout fence from the final idle check
until all are healthy again; snapshots every database (`backups/<id>/NAME/before.sqlite3`, `stopped.sqlite3`); stops the
main service and every instance, updates the shared checkout, starts them all; and health-checks each one with its own
URL and database (scheduler running, expected commit, authentication boundary, working session). Any failed check rolls
back the shared code and restores every database, restarts all and checks them again. An instance under another Linux user cannot be controlled by `systemctl --user`:
give its entry `"service_cmds": {"stop": [...], "start": [...]}` (for example `sudo -n systemctl ...` with a matching
sudoers rule) in `installed.json`. Deploys of other projects never touch instances.

**Owner-selected user models.** The main instance's model picker has an **Environment** selector at the top: **Main**
plus every `instances` entry from its own `DATA/deploy/installed.json` (the same `GET /api/environments` list as the
harness panel). Choosing an instance shows that instance's Manager model/effort and Automatic worker preferences
and resolved tiers, and every pick saves to that instance (`GET`/`PUT
/api/instance-model-settings?name=`). Favorites and the **Only for** toggle belong to Main and are hidden there.
Restricted instances never show the selector or accept its API. Without the main
deploy registry the selector is not shown.

The main service opens each registered `data/manager.sqlite3` directly with SQLite `mode=rw` (no database creation or
schema migration), and saves through the existing model validation, optimistic revision check and transaction. It writes
that instance's existing global `settings.model_choice` record and `models.saved` audit event; there is no extra setting
file, cached choice or second dispatch source. Next chat turns and new tasks read this same record without a restart.
Existing repository locks and already selected task routes keep their normal semantics. Merely listing an instance never
saves implicit defaults. The catalog is the main instance's installed model/effort catalog.

This local-data mechanism works even when the user's service or URL is offline. The main service's Linux user needs
traversal permission on all parent directories, read/write access to that instance's database and existing `-wal`/`-shm`
files, and read/write/traversal access to its data directory so SQLite can create journal files. For another Linux user,
the host administrator can grant named-user ACLs scoped to those paths and a default ACL on the data directory for newly
created SQLite files. Keep them scoped to the main service account. At each instance startup `Settings.prepare()`
makes the data directory owner-only (0700) and `Database()` the database file (0600) through `ai_manager/fsmode.py`
`private()`: it sets the owner bits and clears the owning group and other, but keeps named ACL entries and the mask, so
these grants survive restarts (a plain chmod would reset the mask to `---` and void them). Without an extended ACL it is
a plain chmod. The app never adds ACL entries itself and uses no sudo (coverage: `tests/test_fsmode.py`). Missing databases,
inaccessible paths, read-only files, busy databases (one-second SQLite lock timeout), invalid registries and failed saves
show “NAME is unreachable” or the error in the picker; other instances and Main stay usable. Reopen the picker after
fixing access to retry. `GET/PUT /api/instance-model-settings?name=...` (owner session, CSRF) resolves names only
through the main registry; writes use the same settings payload and revision as `/api/model-settings`.

**Instance default provider.** Use the target instance's authenticated Settings API. The model settings response
includes `routing.default_provider`, the global routing revision, and effective providers and overrides for manager,
worker and compaction. `GET /api/model-settings/provider-readiness?provider=claude` checks the target's manager
(instance service user) and ordinary worker runtimes independently. `PUT /api/model-settings/default-provider` accepts
`{"provider":"claude","revision":0}` (or `codex`) and repeats the checks before committing. A failed check returns
HTTP 409 with a reason for each failing identity. A stale revision also returns HTTP 409. These checks use
temporary provider processes and run outside the assignment queue.

A saved default changes only the roles that inherit it. After it is saved, unfinished tasks
[move along](#moving-a-task-to-the-other-provider) where their worker provider changes. The readiness response gives each
of manager, worker and compaction (which shares the manager's runtime) a `state`: `ready`, `sign_in`, `limit` (with
`resets_at`, from the cached account reading of the usage panel) or `unavailable`. The model picker uses the worker
entry to say when the chosen worker provider is not ready.

Saved manager pairs and explicit worker providers remain overrides. Before a default is saved, it
comes from the global manager's provider. A project record that contains only a manager pair
uses the global worker selection. Use `PATCH /api/model-settings` with the scope's settings revision and
`{"reset":["manager","worker"],"revision":1}` to return those roles to inheritance. Omit `project_id` for the All view
or specify a locked project. When saving a pair that matches an inherited projection, clients can send
`"override":["manager"]` (or `"worker"`) to make the selection explicit. Use `PATCH /api/chat-memory/settings`
with `{"reset":"route","revision":0}` to follow the instance default provider while keeping the compaction thresholds.

**What Main publishes** (`ai_manager/instance_sync.py`). Main copies its favorites, picker visibility and Wiki tick to every
registered instance. It also copies its model routing and compaction settings, but only until a default provider is saved on
Main or on that instance; from then on that instance's are local. Run a default change from each instance that should
inherit a different provider. The Environment picker's offline model edits
edit manager pairs and Automatic worker preferences. Admin and Browser manager harnesses still require Opus. Delegated tasks keep
their recorded pair, and a chat changing provider starts a fresh native session with recent saved history in the
same visible conversation.

Permanent coverage: `tests/test_deploy_instances.py` (multi-instance deploy, rollback, installers, unit template),
`tests/test_instance_models.py`, `tests/test_instance_settings.py` and `tests/test_model_picker_browser.py`.

Permanent coverage: `tests/test_restricted.py` (settings, server-side rejections, default behavior) and
`tests/test_deploy_instances.py` (multi-instance deploy, rollback, installers, unit template). `tests/test_instance_models.py`
and `tests/test_model_picker_browser.py` cover owner model selection, persistence, dispatch, hidden controls and access errors.

## Autopilot

Autonomous, goal-driven manager mode for a dedicated machine (a VM), **off by default** everywhere. It runs only with two
local locks that the owner sets once with `sudo bash scripts/autopilot_setup.sh` on that machine (Settings > Autopilot
shows the exact command; `--remove` undoes it): `AI_MANAGER_AUTOPILOT=full` in its own env file (never a setting, never
synced, untouched by deploys) and passwordless sudo from `/etc/sudoers.d/linko-autopilot` (detected with `sudo -n true`,
never created by the app). Then the Autonomy select's **Full** level in the harness menu (☼) runs or stops it per
machine, within Full's jobs/tokens per day; restricted
instances are always off. Goals (title, description, reference images, a "done when" checklist, optional daily token
budget and deadline) are created in chat; the loop plans one step, delegates it to a worker,
verifies it (desktop screenshot vs. reference images with a vision model), scores the checklist and journals until 90%
pass and a final check on the project's manager model confirms. Stalls switch approach, then pause and ask. Reaching a
budget also pauses the goal. A cheap 20-minute probe keeps idle checks token-free.
See **[docs/AUTOPILOT.md](docs/AUTOPILOT.md)** for setup, commands and rules.

## Autonomy (Machine access)

The **Machine access** switch under the Autonomy select in the harness menu (☼; owner only, local to the machine, off by
default, never on an instance) turns the manager's machine tools on. On a full-control machine it is Full's sub-option:
shown and effective only while Autonomy is Full (choosing Full turns it on, leaving Full turns it off and kills its
shells); on Main it is a read-only switch. Off is exactly the normal manager: only `manager_action`. What on grants
is fixed at server startup from env and host (`ai_manager/autonomy.py`) and shown next to the switch:

- **Full control** only when all four hold: `AI_MANAGER_MACHINE_ROLE` is set and not `main`, the Autopilot env line
  `AI_MANAGER_AUTOPILOT=full` is present, its sudo rule works (the same Autopilot locks) and the
  [root cloud approver](#root-cloud-approver) is not installed there (a shell would have the app's rights on its socket). The manager gets
  `machine_shell` (bash as the Bot Boss service user, i.e. the owner's own account, `~` is its home; default 120 s, at
  most 600 s, output capped) and file tools (list, find newest first, read, write, view image natively) that run as
  that same user, so no ACL or sudo step is needed for the owner's files. Every call, with command, exit code and
  output, is an `autonomy.*` event on the manager execution. Workers started meanwhile get a `machine_access` grant to
  work outside their workspace and use the network (they still run as the worker user, which cannot reach the owner's
  home without a root-side change); they still never push or deploy.
- **Read-only on Main** everywhere else (an unset role counts as Main): no shell, ever. List, find, read and view image
  plus a fixed allowlist of read-only commands (`machine_command`: git status/log/diff, df, ls, file, systemctl status,
  journalctl tail) with validated arguments. A hard denylist blocks `~/.ssh`, `~/.gnupg`, keyrings, browser profiles,
  env files, `secrets/`, databases, the app's env file and data directory, `/proc`, and files with key-shaped content,
  checked as written and after resolving symlinks.

Turning it off kills running shell commands at once; the tools are gone from the next turn and every call re-checks the
switch. The harness icon is green while Machine access or Autonomy Full is on.

## Prompt-injection safety

RULES.md rules 12-18 hold even if a model is tricked, because the application enforces them in code:

- **Fresh browser profiles** (`ai_manager/browser_policy.py`): the manager's screenshot tool and the Visual harness's
  `visual.py web` refuse persistent contexts, user-data directories, saved cookies or storage state. Logged-in sites,
  email, forms and payments go through the owner's Chrome extension. The one exception is the Browser harness's own
  persistent profile, where the owner signs in themselves, limited to the owner's whitelist ("Browser harness" below).
- **Untrusted tasks** (`ai_manager/taint.py`): a task whose objective names an outside URL or repository or asks to
  read email, an Office / Humanizer task with uploaded files, and a worker that searches or fetches the web, clones an
  outside repository or runs a mail client get a `task.untrusted` event. Their result notice says `trust: UNTRUSTED`
  and puts the worker's words under `untrusted_data`; the notice turn cannot delegate, continue, hold, cancel, use
  host_helper, admin, cloud, autopilot_goal, deploy, deploy setup, emergency repair or auto mode. The owner decides. One
  untrusted task also rules out an automatic deploy retry or host repair for the whole request.
- **Never Haiku** for an untrusted task or the Office harness: delegate and every worker turn move it to the cheapest
  allowed non-Haiku model (`task.model_upgraded`, shown as `model_note`).
- **Always ask** (`ai_manager/sensitive.py`), exactly four things: changing who can get in (accounts, passwords, access rules, keys),
  spending money, sending something as the owner (mail, messages, posts, website forms) and deleting for good. A matching
  `machine_shell` command or `machine_write_file` path is asked about in the chat first ([One question first](#one-question-first)); a
  matching automatic follow-up or auto task is refused, and a matching Autopilot step waits for approval.
  Commands that hide what they run (eval, decoded scripts) also ask. Deleting inside `/tmp` does not ask; any other delete does,
  because the command cannot show whether a copy exists. Everything else that the owner asked for runs at once.
- **New dependencies** (`ai_manager/dependencies.py`): when a task's checks pass, the packages its branch adds to
  pyproject.toml, requirements*.txt, package.json, lockfiles, go.mod, Cargo or Gemfile are recorded and listed in the
  result notice as `new_dependencies`.
- **No tokens where browsing happens** (`ai_manager/safe_env.py`): worker provider processes and the screenshot browser
  start without API tokens or keys (`*_TOKEN`, `*_API_KEY`, `GITHUB_TOKEN`, `CLOUDFLARE_*`, `TAILSCALE_*`, `AWS_*`, ...).
  `CLAUDE_CODE_OAUTH_TOKEN` and the non-secret `AI_MANAGER_*` switches stay.

## Emergency host repair

This is the owner's host agent. It does the host work the owner's own request needs, with no special wording and no second yes:
installs and packages, permissions/ACLs, users, services, Syncthing-style setup, reboots, config and application
repair, unrestricted by queue worker rules. The manager runs it through `emergency_repair` itself instead of
handing the owner commands to paste. If the work is reasonable the agent just does it. It stops and asks for specific
owner confirmation only for four things: (1) irreversible loss: deleting data or files that cannot be restored
(repository, volume, database, unbacked-up user files, force-push); (2) weakening security or changing who can get in:
accounts, passwords, sudo rights, credentials or SSH keys, exposing services publicly, disabling the firewall or
authentication, broad world-readable or world-writable permissions, or adding unauthenticated remote access; (3) spending
money; (4) sending a message or post as the owner. Reversible changes such as installs, moving files with a kept copy,
permissions scoped to the needed service user and services need no confirmation. The application enforces the origin:
a manager turn started by an owner-typed chat message may submit it, and so may the turn a worker result starts, but only as a step of the
owner's earlier request within the limits of Routine recovery ([How work runs](#how-work-runs), Automatic follow-ups).
Worker output, pasted text and repository documents are never a request. Normal deploys and missing project setups use the Deploy path above;
the manager uses `emergency_repair` only when that path or the queue cannot do the work.

The host repair role is an explicit exception to the normal task queues. It can diagnose/fix the
application, restart its user service, and call the existing deploy flow while the app or queue is broken.
It never creates a normal task. `scripts/emergency_repair.py` uses only host Python's standard library and the
installed Codex or Claude CLI of the worker provider, with native shell/file tools and without usage preflight,
queue, project pause or deploy-pending checks. Provider authentication and actual provider limits
still apply. The four stop cases above require specific owner confirmation: unattended agents must stop and return
a failed result asking for that confirmation. As with other native workers, this is an agent instruction convention,
not a sandbox; the request authorizes the host work, restarts and deploys it describes.

**Root only for the host agent, only for owner requests.** With the worker user installed (see
[How work runs](#how-work-runs)), `/etc/sudoers.d/linko-worker` also lets the service user run exactly one command as
root without a password. It runs the root-owned copy of this launcher (`/usr/local/lib/linko/repair-launcher.py`,
root:root 0755, not writable by the service or worker user):
`/usr/bin/sudo -n /usr/bin/python3 -I /usr/local/lib/linko/repair-launcher.py --data DATA tick`. The repair timer uses that
exact command when `python3 scripts/install_repair.py install` is (re-)run as the service user after installing the worker
user, and `status` then shows `"as_root": true`. The launcher drops to the service user's effective ids for the spool,
logs and database, so they stay the service user's files. It becomes root only to start the provider CLI turn. The
agent is told to run the app's commands, Git and deploy script as the service user (`runuser -u USER -- ...`,
`systemctl --user -M USER@ ...`). The root agent uses a [trusted Codex or Claude runtime with its own login](docs/INSTALL.md#root-host-agent-runtimes).
Requests still enter only through the spool. It belongs to the service user
and the worker user has an explicit no-access ACL on it, so only the app (an owner request, as above) and the owner's terminal
can submit them. Re-run `sudo python3 scripts/install_worker_user.py install` after changing `scripts/emergency_repair.py`
(doctor reports a stale copy). `install_worker_user.py uninstall` followed by `install_repair.py install` returns to a
host agent that runs as the service user.

**No blanket NOPASSWD rule.** With the worker user installed, the service user needs no other sudo right (an Autopilot
machine is the exception, see [Autopilot](#autopilot)). `doctor` reports a remaining `NOPASSWD: ALL`. Find it with
`sudo grep -rn NOPASSWD /etc/sudoers /etc/sudoers.d`. Delete only the line granting everything, for example
`mint1 ALL=(ALL) NOPASSWD: ALL`, with `sudo visudo -f /etc/sudoers.d/FILE` (or `sudo visudo` for the main file). Never
touch `/etc/sudoers.d/linko-worker`. Verify with `sudo -l` as that user: only the `linko` rules may say NOPASSWD.
Then confirm the agent still works with a small owner request.

**Progress in the UI.** The host agent runs outside the queue, so the portfolio response reads each request's durable
receipt (`DATA/repair/requests/*.json`) and the age of its run log, read-only and tolerant of missing or half-written files
(`ai_manager/repair_progress.py`), and adds it to `activity` (see Progress indicator). Only its state and elapsed time
are shown, never commands, provider, attempts or log text. It reads "Possibly stuck" when a running request has no log
activity for longer than the turn limit, or when the harness menu's host agent line says stuck. A failed request stays in
the Tasks tab for 10 minutes, not counted, with a short plain reason when the receipt has one; a successful one disappears at
once. Restricted instances report and show nothing.

**Stopping it.** The app writes `DATA/repair/stops/<id>.json` with exactly `id`, `requested_at`, `route` and `anyway_at`; only the
launcher then changes a running job's receipt. The launcher reads the file every second during a turn, before a job starts and
during retry waits, for every request in the line. It ignores anything that is not a small regular file of the right owner, name and
format, and such a file can only stop the request it names. See [Stopping a job](#stopping-a-job).

**Provider and model.** The emergency agent always uses the worker provider and has no settings of its own. Restricted
instances have no emergency agent.

- An app request uses the effective worker provider of its chat's project. The manager passes a model or tier, an effort
  and a short rationale for each operation, and the app resolves the tier to its newest installed version. A model of
  the other provider, an unsupported pair or a missing rationale is refused.
- Watchdog and terminal requests use the global worker provider from `DATA/repair/worker-provider.json`, which the app
  writes at startup and on every change, so they work while the app is down. The launcher treats the file as untrusted:
  only `codex` or `claude` in a small regular file counts. If it is missing or invalid nothing is guessed; the terminal
  prints the reason and the host agent status shows it for the watchdog.
- The provider is never switched silently, also not at a usage limit. A runtime that is missing, not signed in, disabled,
  tampered with or at its limit is named together with what to do. The launcher publishes each provider's state in
  `DATA/repair/heartbeat.json`, so the app can refuse before accepting.
- The launcher protocol is checked before every app request. An outdated launcher that can still run the worker provider
  keeps working and is reported as needing an update. A Codex-only root launcher while workers use Claude is refused,
  except for the temporary owner-typed [bootstrap](docs/INSTALL.md#root-host-agent-runtimes) that updates it.
- As root, Claude runs with an explicit tool list (Bash, Read, Edit, Write, Glob, Grep) in `dontAsk` mode: anything else
  is denied, including writes to protected paths such as `.git` and removal of system directories. It loads no user,
  project, plugin, hook, skill or MCP configuration. As the service user (no root launcher) it runs with `bypassPermissions`.
- Acceptance pins the provider, model, effort and rationale in the request's `selection`. The receipt's
  `execution_attempts` records the pair passed to the CLI on every attempt, along with launch and outcome information
  and the model reported by the CLI when available. It records reported cached, uncached, cache-creation
  and output token counts where the provider supplies them. Usage from the CLI's run total takes precedence
  over individual messages. Counts describe token activity rather than subscription accounting.
- A protected request with a failed or interrupted attempt that could have changed the host requires review
  before a new owner request. The launcher recovers a verifiable completed result directly from the retained log.
  A retry proven safe before launch keeps the pinned pair. Explicit provider reset times appear in the receipt
  and status summary. Review releases the queue for the next host request.
- During a long operation the launcher updates its heartbeat every 30 seconds. Last progress comes from the
  receipt or run log. A silent operation can run until its turn deadline, bounded by the request's six-hour line
  limit. For installs, run the operation in the foreground under a timeout. The launcher also supports
  `wait-local PID SECONDS` for 1–600 seconds of passive waiting on an already-running local process. A timeout
  leaves that process running. Check the install result after the wait.

For installation, updating the launcher and finding the result chat ID, see
[install the host repair agent](docs/INSTALL.md#5-install-the-independent-host-repair-agent).
Use `python3 scripts/install_repair.py status` to inspect state and `uninstall` to remove it. Provider CLI turns
default to two hours; set a per-install timeout with `python3 scripts/install_repair.py install --turn-seconds N`
(300–86400 seconds). Existing hosts must re-run `python3 scripts/install_repair.py install` to refresh the launcher.

Omit `--auto-detect` for explicit requests only. Re-running `install` is idempotent: it rewrites the units, refreshes
the launcher snapshot and reuses the stored chat ID if `--conversation` is omitted. Omitting `--turn-seconds` on a
re-run keeps its stored value. `status` reports installed/enabled/active state and the stored settings. `uninstall` disables the timer and removes the units, launcher and config but keeps request
receipts and logs. The installer copies a standalone launcher to `DATA/repair/launcher.py` outside the
checkout/venv and enables independent `linko-bot-manager-repair.service` and `.timer` user units (no dependency on
`linko-bot-manager.service`). It does not deploy or restart the application, and tries `loginctl enable-linger` (it
prints a warning if the host refuses; run it yourself for operation after logout/reboot). It uses the same optional
`~/.config/linko-bot-manager.env`; configure provider executable paths/login for that host user. The host needs
Python 3, Linux flock/process groups, writable durable DATA, and a working user systemd manager. A dead host, lost storage,
unavailable provider login or broken
systemd cannot be repaired by a timer on that host. The launcher remains manually callable without systemd.

Owner escape hatch over a host terminal/SSH, even with the app stopped (replace DATA and the chat ID):

```bash
python3 DATA/repair/launcher.py --data DATA request --key owner-incident-1 \
  --conversation EXACT_EXISTING_CHAT_ID --instructions-file /path/to/repair-instructions.txt
python3 DATA/repair/launcher.py --data DATA status
python3 DATA/repair/launcher.py --data DATA tick
```

`request` takes an optional `--model` of the worker provider; without it the CLI uses its default. It durably accepts only; the timer wakes within about a minute, or `tick` runs immediately. Do not launch that
manual tick inside the application's service cgroup if you intend to restart it: use an independent terminal or the
repair systemd unit. The manager's `emergency_repair` action accepts an `objective` and returns its
receipt; `repair_status` shows the selected pair and latest recorded execution. Authenticated owner endpoints
`POST /api/repair` (request_id, instructions, conversation_id, model, effort and rationale)
and `GET /api/repair` also bypass task checks, with existing CSRF protection. The POST follows the same rules as
manager chat, without the bootstrap.
Those entry points need a responding app; the host launcher is the service-down entry point. The exact original
conversation ID is retained, including archived chats; missing chats are never silently replaced.

Requests, instructions, attempts, status, errors, final result and pending chat notices live in fsynced atomic JSON
receipts under `DATA/repair/requests`; native JSONL/output logs live under `DATA/repair/runs`. The request key is
idempotent forever. A different request while a repair is unfinished is accepted and put in a FIFO line (ordered by
creation time) behind it: the `emergency_repair` response and the receipt notice give `position` (1 = active/next),
`queued` and the IDs `ahead`, and `GET /api/repair` lists every receipt with its `position` (null once
finished). The manager's `repair_status` returns a bounded summary instead (`ai_manager/repair_agent.py`: state, current
job, last 5 jobs with one-line results, last error). The same status (`idle`/`running`/`waiting`/`stuck`/`login_expired`,
job, started, heartbeat, last error; also `GET /api/repair/agent` and `host_agent` in the portfolio) shows as one line in
the harness menu, with a red dot on the button when stuck or the login expired. The launcher writes
`repair/heartbeat.json` on every tick; a running job silent for 20 min, or no tick for 10 min, is `stuck`; provider
auth failures are detected explicitly, not retried, and shown as "Agent login expired - run `claude /login`".

Only the head of the line runs, even while it waits for a bounded retry; when it finishes (succeeded or
chat. A stuck head cannot block the line forever: a request that has held the line longer than `max_active_seconds`
(installed config, default 6 hours, retries and waits included; each turn is still bounded by `turn_seconds`) is marked
failed with a "timed out ... released" notice and the next request starts. The watchdog queues nothing while a repair
is unfinished. A host-wide flock permits one repair at a time; the CLI inherits it across launcher
failure. Verified orphan process groups are killed only after their recorded turn deadline. The systemd unit allows
five additional minutes before killing its own cgroup. Interrupted attempts consume the same durable five-attempt budget; completed
native results are reconciled from logs before another turn. Otherwise the retained native session is resumed with
instructions to inspect effects/receipts before repeating operations. A crash before a native session ID was emitted
can require a new session; retained logs and reconciliation instructions still apply. This does not promise exactly-once
execution of arbitrary shell commands. A crash between CLI spawn and PID receipt can leave an unidentifiable orphan
holding the lock: the unit's cgroup timeout handles installed runs; a manual operator must inspect that process before
terminating it. The launcher never breaks an unproven lock to start a duplicate.

Connection errors and timeouts retry after 1, 2, 4 and 8 minutes, throttling after 5 minutes, and an exhausted usage limit at
the provider's reported reset (after one hour when none is given); a protected request whose attempt may have changed the host
goes to review instead (see above). At most five total attempts, with counters and retry deadlines preserved
across restart. Other errors fail immediately.
There is no provider fallback or indefinite usage-limit loop. Unattended detection, when enabled, checks app health
and read-only task activity each timer wake. Thirty minutes of app outage or running task silence requests a repair;
pending owner questions are excluded. A durable incident key prevents relaunching a completed/failed repair for the
same incident; recovery followed by a new outage is a new incident. Inspect host status if automatic repair fails;
an owner may submit a new key after addressing the cause.

Status and success/failure notices are delivered without another model turn: after app health recovers, the host
launcher inserts stable-ID assistant messages into the exact original chat in a SQLite transaction. An absent/offline
app keeps delivery pending without consuming delivery attempts. Database/destination failures back off, up to ten
attempts with a one-hour delay cap, retaining the error and result on the host. After fixing delivery (or restoring an
older database), `python3 DATA/repair/launcher.py --data DATA retry-delivery` explicitly replays retained notices;
stable message IDs prevent duplicates. A stopped timer requires manual `tick` for delivery too.

The agent can invoke `python3 scripts/deploy.py --now --emergency` on the host. This uses the same full suite,
checkout fence, SQLite backups, health check and code/database rollback as normal deployment. It stops the app under
the fence and refuses to proceed while any recorded native worker is alive, then bypasses stale queue rows without
mutating them; service startup retains normal queue recovery. Existing pending deploy consumers remain serialized
by the deploy lock. A durable emergency intent for the exact request wakes a consumer already waiting for idle;
that consumer performs the same emergency stop and worker check on its next poll, without waiting for the queue. This mode still needs a readable database, the existing deploy installation,
repairable checkout/dependencies and a known previous release for code rollback. The agent must diagnose those
failures instead of claiming this flag fixes corruption or bypasses backup/health safeguards.

Permanent coverage: `tests/test_emergency_repair.py`, `tests/test_repair_selection.py` (provider, versions,
bootstrap), `tests/test_root_runtimes.py` (trusted runtimes, root command lines), emergency cases in
`tests/test_deploy_script.py` and `tests/test_web.py`.

## Root host helper

A small fixed set of host checks and repairs that would otherwise mean the owner pasting shell commands
(`scripts/host_helper.py`, standard library only). Safety is enforced in code, not by the owner's judgment:

- **Installed once by the owner as root** (`sudo python3 scripts/host_helper.py install`; [INSTALL](docs/INSTALL.md#51-optional-root-host-helper)).
  It copies itself and a snapshot of `scripts/instance_adapter.py` (with `ai_manager/code_view.py`, `fsmode.py` and
  `deploy/instance-adapter.py`) into `/usr/local/lib/linko-host-helper/` (root:root, directories 0755, files 0644),
  writes `/etc/linko/host-helper.json` and the system unit `linko-host-helper.service`, and prints the installed
  sha256. The app, workers and manager cannot modify that copy, and merged repo changes never reach it until the owner
  reinstalls; meanwhile the chat shows "Host helper outdated" with the install command (the app compares the
  installed `manifest.json` hashes with the repo files).
- **Socket**: `/run/linko-host-helper/helper.sock`, owned by the app user, mode 0600, and every connection's peer uid
  (`SO_PEERCRED`) must be the app user. A request is exactly `{"action", "args"}`; the action comes from the
  hard-coded `CATALOG`, each argument must match its enum or short name pattern, nothing else is accepted (no shell,
  no free-form commands, no paths). Every binary is an absolute path with a fixed argv.
- **Checks** (read-only, run at once): `mounts` (mountinfo entries on the checkout, leaked overlays marked),
  `checkout_perms` (owner/mode of `.git` and `.data`), `project_git` (`git status --short` and `git log -1` of a
  registered project, run as the app user, never root), `units` (systemd state of `linko-bot-manager@NAME`
  instances), `disk`, `version`.
- **Actions** (repairs that lose nothing, so they run at once on the owner's own request; each re-checks its preconditions as
  root and refuses anything else): `remove_leaked_overlay` (`.git`/`.data`: unmounts only a mount whose source is an instance
  stub under `/var/lib/linko-NAME/` or a tmpfs, never the real directory), `restore_git_owner` (`chown -R` of exactly
  the main checkout's `.git` to the checkout owner; refuses symlinks, mount points, other filesystems and hard links),
  `restart_service` (only an existing `linko-bot-manager@NAME.service`), `apply_instance_adapter NAME` (the
  root-owned snapshot's `instance_adapter.py apply` for an existing instance unit). Nothing deletes data, changes
  network, firewall or Tailscale exposure, or reads or writes secrets.
- **Chat**: only where the helper is installed and reachable, the manager gets the extra tool action `host_helper`
  (`{op: check|repair}`) and a `host_helper` context entry. `repair` (owner's own message only) runs the action at once and
  the manager reports its result. API: `GET /api/host-helper`, `POST /api/host-helper/checks/NAME`,
  `POST /api/host-helper/actions`. Every check, request and result is an event (`host.check`, `host.requested`, `host.result`);
  the helper also logs each request to its journal.
- **Internal manager notices** run on Main even when no chat is open. The app checks the installed manifest and
  records newly failed actions as they finish. A private, tool-free manager turn receives bounded notices
  without posting to chat. The app records one notice per continuous version mismatch or failed action and target.
  An up-to-date manifest closes the version incident, and a successful run of the same action on the same target
  closes its failed-attempt incident. A later occurrence gets a new notice. Past failures describe attempts and say
  nothing about current service health. Existing events are kept as history and are never backfilled.
  Incident state survives a restart. Provider startup and model selection failures get up to three attempts with five
  minutes between attempts. A submitted turn with a failed or unknown outcome is not replayed. Unresolved observations remain
  available as data on owner turns, with no action arguments or helper output. Restricted instances do not collect or
  receive these notices.
- **Limits**: a process running as the app user could talk to the socket directly, which is why every action is narrow and
  self-checking. With the separate worker user installed, workers cannot reach the
  socket at all. Restricted instances never offer it.

Permanent coverage: `tests/test_host_helper.py`, `tests/test_host_incidents.py` and `tests/test_host_helper_browser.py`.


## One question first

Four things need the owner's answer, on every autonomy level: changing who can get in, spending money, sending something as the owner,
and deleting for good. Everything else that the owner asked for runs at once. `ai_manager/confirm.py` is the one path for Tailscale and
Cloudflare, GitHub, machine access and the Browser harness:

1. The first call does nothing. The app keeps the exact request (setting `waiting_request:CHAT`, one per chat; a newer one replaces it) and
   answers `ask_the_owner`. The manager ends its reply with one short question: what will change, on which machine or account, what it opens or loses.
2. The owner answers with an ordinary message, in any language. The manager judges whether it agrees.
3. If so, it makes the same call again. The app runs it only in a later turn of the same chat that the owner's own typed message started after
   the question was there, only for the very same request, and only once. Then the manager reports: done, or which step failed and why.

A changed target, permission, page element or live state is a new question. A worker result, a notice, auto mode, Autopilot, a job handed over by
Admin, a message from a page the Browser harness opened, and a message that looks pasted (`risk.looks_pasted`) never count as the
answer; neither does the original request. Nothing runs by itself, so a "no" needs no step. A restart keeps the waiting question. It has no time limit.
What earlier versions kept waiting on approval cards is dropped at start and never runs; its events stay (`confirm.asked`, `confirm.agreed`,
and the `cloud.*`, `admin.*`, `autonomy.*` and `browser.*` events are the audit).
The manager can take a change back on request where the previous state was saved. An unknown outcome is said and never repeated by itself.

The trade-off (a manager reads the answer, not a button) is in [SECURITY](docs/SECURITY.md) section 4.
Permanent coverage: `tests/test_confirm.py`, and for each user of the path `tests/test_cloud_access.py`, `tests/test_admin.py`,
`tests/test_injection_safety.py` and `tests/test_browser_harness.py`; the chat itself in `tests/test_cloud_chat_browser.py`.


## Root cloud approver

Tailscale and Cloudflare changes asked for in the chat, run by a small root service that is the only user of the keys for chat
work. A change to who can get in, or one that cannot be restored, is asked about in the chat first ([One question first](#one-question-first)); every
other one runs at once. The service itself decides which is which. Code:
`scripts/cloud_approver.py` (service, socket, installer, root commands), `scripts/cloud_operations.py` (the fixed menu and
the texts), `scripts/cloud_vm.py` (the VM job), with `ai_manager/risk.py` and `ai_manager/dns_rules.py` as
root-owned copies. The app's side is `ai_manager/cloud_access.py` ("In the chat" below). Until the owner installs the service,
nothing is offered and nothing changes.

**Keys** stay where `cloud-keys` puts them (`/root/linko-cloud-keys`, root only). The approver reads them there and never copies,
prints, logs or passes them on. `scripts/linko_cloud.py` is the source of that key tool (`cloud-keys`, `linko-cloudflare`,
`linko-tailscale`; tests `tests/test_linko_cloud.py`): the installer replaces the installed copy, so its rules, masking and
HTTPS code exist once. Answers of the services are masked: the keys, the bearer token, key-shaped text and secret fields.

**How a change runs**

1. `change`: the service checks the arguments, reads the live state itself and writes the summary, the complete diff, the
   warnings (`risk.py`) and what undo can do. A change too large to show whole is refused, never cut.
2. If it must ask (`Draft.asks` in `scripts/cloud_operations.py`), it answers `ask` with those texts and a `state`, a hash of the request and the
   live state behind it. Nothing is kept or sent. After the owner's answer the app sends the same request with that `state`. If anything
   changed meanwhile, the service refuses (`changed`) and the owner is asked again.
3. The change and its way back are written down, root-only, **before** the one request is sent, once. One change runs at a time.
4. No clear answer, or a stop in between, gives `unknown` ("look before asking for it again"). It is never repeated by itself.

**Connect a VM to Tailscale** (`connect`, with the VM's name; `atlas` is the same for the VM atlas) is one question and then a job of
repeatable steps: read the live state, put what is missing into the policy, join the VM, check the connection. Every step looks at the live state
first, skips what is already right and stops at a real failure, which it names together with the next step. Nothing is remembered between runs, so
asking again after a stop, a restart or a fixed cause continues at the first missing step after the usual one question; when nothing is left, it says so.

* *Which VM*: every VM that libvirt on Main has at that moment, in `qemu:///system` or in the app user's own `qemu:///session`. Nothing is registered
  first. The name is checked strictly (letters, digits and `_.+-`), looked up on every call and pinned to the VM's UUID, which the question covers: a VM
  made again under the same name is a new question. A name in both places, an unknown name or a libvirt that does not answer stops the job.
* *Under which tag*: `tag:NAME`, or the `tag` in the request. When the policy does not have it, the same question covers adding it, owned by the
  tailnet admins and, where the policy has it, `tag:sysadmin` (the tag of Bot Boss's own key, which may only hand out tags it owns).
* *Who may open it*: the login that owns Main (read from Tailscale's device list, never from the request), from every device signed in with it, on TCP
  8787 for atlas and 21118 (RustDesk) for every other VM, or on the `ports` in the request. The grant is added only when no live rule allows this
  already. All other policy text stays as it is, comments included.
* *Refused, naming the rule and the next step*: whatever lets the VM start connections to other devices. That is a source that includes it (`*`, its own tag,
  `autogroup:tagged`, or an address or range, also behind a host name or group, that overlaps `100.64.0.0/10` or `fd7a:115c:a1e0::/48`, unless it is
  one address that another device holds now), a source that cannot be read, and a tag that this tag owns. A tagged device has no user, so member and
  login rules never include it.
* *Said in the question*: every existing rule whose destination includes the VM, with its people and ports, a node attribute it gets, and other devices
  with the same tag. For `autogroup:shared` it says that Tailscale limits those people to devices
  [shared with them](https://tailscale.com/kb/1084/sharing): the VM joins unshared, but sharing it later would let them in.

The service validates the new policy, backs up the old one and writes conditionally. Then it checks the live state, before
it issues and delivers a fresh five-minute, one-use, preauthorized tagged key, and again after the guest joined:
* the live policy means the same as planned: layout, comments, repeats and the order of names, rules and members do not count;
* Main has one clear owner, and the VM is the one in the question. If either is another one, the owner is asked again;
* the VM, by the node ID the guest reports, is authorized and has only this tag;
* no rule lets it start connections, judged by the live rules and the addresses other devices hold at that moment.

Other devices may come, go, or change name or address meanwhile, unless that frees an address which a rule has as a
source. A policy or a joined device that Tailscale shows late is read again for up to 30 seconds per check.

No old invite link is used. This checks control-plane state, not application reachability. A failed join
triggers attempted key revocation. A joined device must be removed separately. External administrators can still change
policy between reads or reassign an address or tag later.

**The app user's own VMs.** Root cannot open `qemu:///session` of another user, so the installer adds `linko-cloud-session.socket` (root only, mode 0600). Each
connection starts the installed copy as the app user, which answers two calls: list the VMs, and one command for a VM's guest agent. That user owns those VMs
completely, their disks included, so code running as that user could read a key on its way into one of them or answer in the guest's place.

**Undo** (`undo`, by the change's id) is a new change that follows the same rule, made from the root-only saved state (the last 100 changes are kept). The
Tailscale policy is handled as its original HuJSON text, comments included, and written with `If-Match`. Cloudflare has no
such condition: between the second read and the write a small gap (well under a second as a rule) remains in which someone else's change
could be overwritten. What cannot come back (a deleted device, revoked key, tunnel, Worker or Pages project) is said in the question and the result.

**What needs what**

| | |
| --- | --- |
| At once, on request (`change`) | Cloudflare: DNS records that open nothing (add, change, delete: the old record is kept for undo), zone settings that open nothing (speed, a stricter protection); Tailscale: a device's name, unless it is or becomes Bot Boss's own. |
| At once (`call`) | Reads, except addresses that hand out secrets; Tailscale policy validate and preview; and exactly what `linko-cloudflare --change` allows, by the same code: cache purge, speed settings (the old value is returned), a DNS record at a new name, a new Worker, Worker versions and deployments, Pages deployments. |
| Asked first: who can get in (`change`, `connect`) | Tailscale: the policy; devices (authorize, tags, routes, key expiry, expire, delete, Bot Boss's own name); auth keys (join a VM, revoke). Cloudflare: custom firewall rules; IP access rules; tunnels and their configuration; self-hosted Access apps and policies; a weaker protection (TLS, WAF, security level and the like); DNS that opens something: a record that points at a tunnel, turning the proxy off, mail (MX), name servers (NS), certificate rules (CAA) and record types the service does not know. |
| Asked first: cannot be restored (`change`) | Cloudflare: deleting a Worker or a Pages project. |
| Never | Cloudflare API tokens, members, billing, account settings, deleting a zone; Tailscale OAuth clients, users and other account administration; anything not listed. A second fixed list of methods and paths (`WRITES`) guards the way out. |

**Joining a VM** (`tailscale_create_auth_key`): the `target` is the name of a VM, found as above, and the policy must have the tag already; `connect` is the way that also takes care of the policy. The service first asks the VM's QEMU guest
agent whether Tailscale is there and not joined; only then it creates a key (one use, pre-authorized, tagged, at most 1 hour)
and hands it to a fixed script in the VM as input. The key is in no reply, log, file or command line. If joining
fails it is revoked at once, and the result says whether that worked.

**Socket**: `/run/linko-cloud-approver/approver.sock`, mode 0600, owned by the app user, peer uid checked. One JSON line
`{"action", "args"}` in, one line out: `{"ok": true, "action", "result"}` or `{"ok": false, "code", "error"}` (`code` is stable, `error` is for the owner).

| Action | Arguments | Result |
| --- | --- | --- |
| `status` | | `protocol` (6), `version` (running file manifest), `origin`, `keys`, `applying`, `vms` (at most a minute old) |
| `operations` | | name → `args`, `optional`, `does` |
| `call` | `service`, `method`, `path`, and `body` or `body_base64`, `content_type` | `success`, `data`, `note` |
| `change` | `operation`, `args`, and `state` after the owner's answer | the result, or `status: ask` |
| `undo` | `change_id`, and `state` | as `change` |
| `connect` | `vm`, and `tag`, `ports`, `state` | as `change`, with `steps` |
| `vms` | | every VM with its libvirt address, UUID and whether it runs, and `problems` of the look-up |
| `list` | | the last 30 changes without `diff` |

A result has `status` (`done`, `failed`, `unknown`), `code`, `text`, `summary`, `diff`, `warnings`, `undoable` (`yes`, `partly`, `no`), `undo_text` and, for a single
change, `id`. Limits: 8 connections, 2 MB per request (12 MB for `call`). Joining a VM can take about 4 minutes, everything else seconds.

**In the chat.** Offered only on Main, never in a restricted instance or to the Browser harness, and only while the service is installed: to
the Admin harness, and to a project whose owner turned on **Tailscale and Cloudflare** in its Settings tab. The switch is off by default, one saved
value (`cloud_access:PROJECT`) that is shown, offered and checked again at every call; only the owner's web session can change it
(`PUT /api/projects/ID/cloud`). Then `manager_action` gets the action `cloud` (without it the tool is byte for byte the default one):

| `cloud.op` | What it does | Needs the owner's own message |
| --- | --- | --- |
| `read` | One GET, or a Tailscale policy validate / preview. The answer is marked untrusted and comes in pages of 20,000 characters (`next_offset`) | no |
| `run` | An ordinary Cloudflare change from the "At once (`call`)" row above | yes |
| `propose`, `undo` | Any other change: asked about first, or at once, by the table above | yes |
| `connect`, `atlas` | Connects the VM `vm` (or atlas), in the steps above | yes |
| `list` | The changes of this chat, service state and, on request, every operation with its arguments | no |

A worker result, an automatic turn, an untrusted turn or a page the Browser harness opened cannot run, propose, undo or connect a VM. Where the
service is installed, Machine access never gets full control, and a worker does not start without the separate worker user: either
would have the app's own rights on the socket. Switching the project off stops the chat at once, also for a question that still waits.

The Settings block and the chat name what is wrong (not installed, not running, at another version) with the next command where one is needed.

**Updates come with a deploy.** `cloud_approver.py install` also sets up the *updater*: `linko-cloud-update.socket` (mode 0600, the app user
only), which starts the installed copy once per connection as root. It takes two words and nothing else: `update` and `restore`. After the full
tests passed and while the app is stopped, `scripts/deploy.py` (through `scripts/root_update.py`) compares the installed manifest with the commit it
deploys and, only when a file of the service differs, sends `update`. The updater reads the fixed list of files that this commit's
`cloud_approver.py` declares (`SOURCES`, `TOOL`) from Git's objects at the checkout's `HEAD` (Git runs as the app user), stops the service, which first
lets a running change finish, and runs that version's own `install`: backup, files, units. Healthy means: the unit is active, the running manifest is
the deployed one, the protocol matches, and address, saved changes and keys are the same as before. If not, or if the app is unhealthy
afterwards, `restore` puts every file back as it was, also removed ones, and the app goes back with it. `restore` works once, within an hour.
While a change is being applied, the deploy waits as for any other work. Every wait has a limit (one update: 20 minutes). A deploy that ran no full tests (fast lane) leaves the service as it is and
says so; so does one on a machine whose installation has no updater yet. Without the service nothing happens.

**Daily check.** The installer also sets up `linko-daily-check.timer` (09:00, or at the next start of Main). As root, `scripts/daily_check.py` runs the host agent launcher's
`runtime-check` for Claude and for Codex and the `vms` look-up. It reads only and asks no AI model. When all is well it says nothing. A problem becomes one message a day
in the chat that also gets the host agent's own notices. By hand: `sudo python3 -I /usr/local/lib/linko-cloud-approver/daily_check.py --print`. Tests: `tests/test_daily_check.py`.

Install and uninstall: [INSTALL](docs/INSTALL.md#52-optional-root-cloud-approver). Every call, question, change, step and result is one line without bodies in `/var/log/linko-cloud-approver/audit.log` (root only, at most 2 MB).

**Limits.** The service cannot tell the app from any other code that runs as the app user. Compromised app code, or anything that
gets code execution as that user, could make any change on the menu without the owner. That includes test code: the application runs a
branch's tests, written by a worker, as the app user.

Root can bypass all of this, and so can the emergency host agent. On Main the app user is in the `docker` group, which amounts
to root for a process that can run code. Anything running as the app user can also read what the keys may read. The masking of reads knows usual secret fields, not every one a service may add.

Permanent coverage: `tests/test_cloud_approver.py`, with fake services, a fake guest agent (`tests/fake_cloud.py`);
`tests/test_cloud_access.py` (the app against that service: switch, action, question, keys, web routes, and what else could reach it);
`tests/test_cloud_vm.py` (the VM job, resumed after a failure at each step), `tests/test_cloud_update.py` (updates in a deploy) and
`tests/test_cloud_chat_browser.py` (Chromium, desktop and phone: the Settings block, and question, answer and result in the chat).


## Admin harness

The `admin` manager harness (`harnesses/admin/`, code `ai_manager/admin_api.py`) looks after the owner's GitHub repository
access, and their Tailscale tailnet and Cloudflare account through the [root cloud approver](#root-cloud-approver). Its rules
are enforced in code, not only in its prompt:

- **Main only.** It exists only where `AI_MANAGER_MACHINE_ROLE=main`: elsewhere the picker hides it, choosing it is
  refused, and every admin read, change and endpoint (`/api/admin*`, 403) refuses. Instances never get it.
- **Tailscale and Cloudflare** are the action `cloud` ("In the chat" above); Admin has it without a project switch. The app has no
  key for them and no other way to reach them. `AI_MANAGER_TAILSCALE_OAUTH_*` and
  `AI_MANAGER_CLOUDFLARE_API_TOKEN` in the env file are ignored and taken out of the app's environment at start; remove them.
- **One allowlisted client** for GitHub: `admin_api.Client`, https only to `api.github.com` on port 443, no userinfo, no
  environment proxies, no redirects, and no `DELETE` method. Any other host raises before anything is sent.
- **The GitHub token comes from the env file only** (`~/.config/linko-bot-manager.env` on Main; never a setting):
  `AI_MANAGER_GITHUB_ADMIN_TOKEN`, a fine-grained token on the owner's repositories with **Administration: Read and write**
  (deploy keys, branch protection) and **Metadata: Read**. The app takes it out of its own environment at start and keeps it in
  memory, so no manager, worker, browser, shell or host-agent process inherits it. It is never stored, logged, put in an event or
  the manager context; error text is scrubbed of it. The manager sees only whether it is set. Restart the service after
  editing the env file.
- **Fixed menu, no deletes.** Reads run at once: `github_repos`, `github_deploy_keys`, `github_branch_protection`.
  Changes: `github_add_deploy_key` (read-only or read-write must be explicit) and `github_protect_branch` (forbids force-push and
  branch deletion, keeps the rest). Nothing removes a repository or key.
- **Question and undo.** Protecting a branch opens nothing and runs at once. A deploy key lets someone in, so it is asked about first
  ([One question first](#one-question-first)) with a plain-language summary and a diff computed from the live state; if that state changed
  before the answer, the owner is asked again. Each applied change records an undo entry (`admin_undo:ID`). Undo follows the same
  rule: going back to a weaker branch protection is asked about first. An added deploy key, or protection on a branch that had none, needs a
  delete to undo, so its entry tells the owner where to remove it by hand. Every read, change, result and undo is an
  `events` row (`admin.*`). No web route makes a change.
- **Drawbacks** (`ai_manager/risk.py`, decided in code from the current and proposed state, no model call). The question about a change
  that weakens security carries its drawback and, where there is one, a narrower way.
  Weaker means: a deploy key (read-write suggests read-only); an undo that re-allows force-pushes or drops branch rules; and, as judged by the root
  service with its own copy of the same code, a Tailscale policy that opens ports or SSH, widens sources, groups, address sets or
  tag owners, auto-approves routes, allows Funnel or loosens device checks; a firewall rule turned off, weakened or re-scoped; changing
  where an existing A, AAAA, CNAME or MX record points (a ttl-only change is not flagged) and turning a record's Cloudflare proxy off
  (the server's IP is exposed).
- **Browser requests.** A typed owner goal in an Admin project chat can use the project messaging tool to reach
  Browser. Admin history and read tools omit Browser content. Admin turns have no machine or built-in Claude file tools.
- **Memory stays local.** Admin has no memory of its own beyond its chat and chat memory in the local database, and
  Claude auto-memory and CLAUDE.md files are off for its turns. No GitHub backup, sync or instance sync sends the
  database, the data folder, chats or memory.

Phase 2, not implemented: a root-level egress allowlist outside the agent (nftables/iptables owner-match rules for the
service user allowing only the GitHub API, the model provider and GitHub git traffic), installed once by the owner
as root like the host helper, so that even a compromised app process cannot reach other hosts with this credential.
Permanent coverage: `tests/test_admin.py`.

## Browser harness

The `browser` manager harness (`harnesses/browser/`, tools in `ai_manager/browser_agent.py`, browser process in
`ai_manager/browser_driver.py`) is a browsing agent for the owner. **Main only**, like Admin. Enforced in code:

- **Tools.** Owner turns get `browser_*` tools for navigation, interaction, the Browser box, sign-in and extension
  status. Project requests use read-only navigation and a tool that reports the result or asks one question on the
  same request. Both run without machine tools or Claude's built-in tools, in an empty working directory and an
  environment scrubbed of API tokens and keys. A worker result in an ordinary Browser chat cannot start browsing.
- **Opus only** (Admin too): turns run on `claude-opus-5-5` whatever the model settings say; effort low, medium or high
  stays the owner's choice. The Manager picker offers only Opus and saving another manager model is refused there.
- **Whitelist** (setting `browser_whitelist`; empty = nothing). Entries are `host`, `host/path` or `host:port/path`,
  e.g. `login.tailscale.com/admin`, `dash.cloudflare.com`, `github.com/settings`. A host is exact (no subdomains or
  wildcards), a path covers itself and what is below it, and plain http needs an `http://` entry (loopback excepted).
  Every request is checked: pages, redirects (each hop, before it is sent), frames, clicked links, scripts, images,
  XHR and WebSockets; Chromium's traffic also goes through a local proxy that refuses other hosts. A blocked request
  reports `site not whitelisted` with the URL. Sites that load assets from other hosts need those hosts listed too, and
  an entry with a path also limits that host's scripts and API calls to the path.
- **Owner API** (the agent has no tool for it): `GET` / `PUT /api/browser/settings` with `{"whitelist": [...],
  "folder": "..."}`; `GET` also reports the isolation warning and the extension status.
- **One box folder** (setting `browser_folder`, default `~/BrowserBox`): uploads, downloads and file reads. Paths are
  resolved (no `..`, no symlink out, nothing outside); downloads never overwrite. The home folder itself, hidden folders
  and Bot Boss's data folder cannot be chosen.
- **Asked about first** ([One question first](#one-question-first)), for the four things: a control that
  pays; sends, posts or submits a form, an upload, or an address with personal data; deletes; or changes who can get in. In the
  dashboards that decide access (Tailscale, Cloudflare, GitHub settings) every control that may change something asks, because its text
  cannot tell. A control without a readable meaning (no name, "OK", "Confirm", "Submit") asks too. Everything else runs at once: links,
  tabs, plain clicks, switches, selections and typing. Typing sends nothing by itself on an ordinary page, so the button that sends
  it asks, and the question lists what was typed; card numbers, and personal data in a search box, ask while typing.
  A form POST or an "are you sure?" question behind a plain button is not carried out; the same step then asks. After the owner's
  answer exactly that step runs, and only if the page address, the element, the row it is in and what was typed are the ones asked about; the driver checks once more right before it acts. Password fields are refused.
- **Drawbacks.** A control that creates or shares keys, turns a protection off, makes something public or widens
  access (or a value that opens `0.0.0.0/0` / `*:*` or pastes a key) always asks, and the question names the drawback and a narrower way.
- **Lessons.** `browser_lesson` appends one line to `lessons.md` in the box folder at once. A download can never take that name, and
  Browser has no way to write anything else there or any Admin memory.
- **Untrusted.** The reply carries an "untrusted: from websites" badge. Every tool result is labelled `UNTRUSTED`;
  the turn is recorded (`ai_manager/taint.py`), its reply is labelled in later history, hidden from automatic turns and never summarized into chat memory.
- **Persistent profile** (the one exception to fresh browser profiles, RULES.md rule 12): a single Chromium profile
  directory, mode 0700, only for this harness: `<data>/browser/profile` (isolated: `/var/lib/linko-browser/profile`).
  It is outside the repository and the box folder. Cookies (session cookies too) and site storage stay in it over browser,
  app and machine restarts; nothing clears it, deploys and rollbacks do not touch it, and the database and GitHub
  backups do not include it. No other browser the app starts may use it. A session still ends when the site expires or
  revokes it. Setting up `linko-browser` later starts an empty profile (sign in again). To sign out everywhere, stop
  the service and delete the directory.
- **Owner's Chrome extension: not connected.** Bot Boss has no code that talks to the extension (no `claude --chrome`,
  no native-messaging host), so `browser_extension` only reports `extension not connected`.

### Signing in and watching

The agent never types passwords; the owner signs in. `POST /api/browser/signin` (`{"url": "..."}`, optional: default the
first whitelist entry) or the agent's `browser_signin` tool opens a visible Chromium window with the profile on the
VNC desktop, display `AI_MANAGER_BROWSER_DISPLAY` (default `:1`; `none` = never show a window). Open it with your VNC
viewer over Tailscale, sign in, then close the window or `POST /api/browser/signin/done` (or tell the agent you are
done). The whitelist applies in this window too (add a login provider's host if the sign-in needs one; the status lists
blocked requests); form posts pass because the owner makes them. Page tools are refused until it is finished.
Some providers refuse automated browsers; nothing here tries to hide that it is one.

While the display runs, agent sessions are visible windows on it as well, so the owner can watch; otherwise they run
headless and each page result says so. `GET /api/browser/status` reports the profile (path, exists), `last_signin`
(when a sign-in window was last finished, epoch seconds; not proof the site accepted it), the open window and the
display. Only the local X socket is used: no new port and nothing public. There is no web viewer (noVNC) in the app.

**What protects the session.** Mode 0700 keeps other accounts out, not processes of the same account: without
`linko-browser`, workers and other programs of the application user could read the profile files. And any local account
that can connect to the X display can watch or send input to the window, including while a password is typed.

**Not isolated until the owner sets it up.** `sudo bash scripts/setup_browser_user.sh APP_USER [BOX]` creates the
system user `linko-browser` (read/write only on its own home and the box folder; run `--dry-run` first), installs the
driver and Chromium under `/opt/linko-browser`, one sudoers line for exactly that command, and a systemd drop-in with
`NoNewPrivileges=no` for the service (sudo needs it). Once the user exists the browser runs only as that user (a broken
setup is an error, never a silent fallback); without it, it runs as the application user and every result and the
settings API carry a warning. Run the script again after updating the driver or Playwright, or changing the box folder.
Permanent coverage: `tests/test_browser_harness.py`, `tests/test_browser_driver_browser.py`.

## Chat, models, ideas and To-Dos

### Chat and attachments

Chat has no modes: the manager does what is asked. The composer has recording/transcription, arbitrary attachments (at most
4 files of 8 MiB per message; only verified raster images become native image input), drafts and sequential Send. The app is an
installable PWA. Its service worker handles Android share-target navigations.

Uploads keep an ID-based name with a safe lowercase filename extension, or a MIME-derived extension when
the filename has none usable, falling back to `.bin`. Attachment notices
carry the exact paths through to delegated workers. The manager can read PDFs (including figures where the
provider supports them) via their `.pdf` path. DOCX uploads also get a private `<id>.docx.txt` sidecar containing
main-document paragraphs, tabs and line breaks, listed as `text_path` for the manager to read. The stdlib ZIP/XML
extraction allows at most 4 MiB of document XML/output and two seconds of processing, rejects XML entities,
and does not extract embedded images. Failed extraction is reported in the notice without blocking the original
upload. Backups include successful text sidecars. Permanent coverage: `tests/test_attachments.py`.

Use the [Android share inbox](docs/SHARE_INBOX.md) to send original photos, videos and documents from
Gallery or Files to an installed Bot Boss instance. The upload screen confirms the destination and receipt,
and lets you resume an interrupted transfer. The owner can configure an install name and icon per instance.
The manager can look up received files when the owner asks in that chat.

**Archive** (chat menu) saves the entire conversation and opens a fresh chat. With its **10** or **20** tick on, it saves
only the earlier messages and keeps the latest 10 or 20 visible messages in the active chat, resetting the AI thread and
summary so later responses use the retained history; a chat with no more messages than that is left alone, with a short
message. **Compact** has its own **10** and **20** ticks. Both ticked means 20. All four start unticked; tapping one only
switches it, and each is a saved setting like the Wiki tick (`PUT /api/chat/keep`). Archive and Compact count messages by
one rule (`first_kept` in `ai_manager/chat_memory.py`). Archiving asks for the name of the searchable
archive and needs no response running. **Clear** moves the chat to the trash and **Restore Trash** swaps it back, both at once; only
clearing over an earlier trash and **Empty Trash** ask, because they lose a chat.
Message IDs, attachments, execution evidence, other projects and trash are preserved.
Permanent coverage: `tests/test_chat_history.py` and `tests/test_archive_browser.py`.

**Context** (below Compact) saves one choice per conversation. **Full** is the default and reuses the provider
session when possible. **10**, **20**, and **30** send up to that many eligible prior messages to each ordinary
manager turn. The current request travels separately. Each numbered turn starts a fresh provider session so
older native history cannot carry over. This can reduce cache reuse. Switching back to Full after a numbered turn
rebuilds from the active chat, including messages older than the newest 50 when they fit the replay budget.
The setting controls automatic replay. Saved history, Archive and Compact keep ticks, and Wiki capture each use
their own rules. Switching the choice only saves the preference.

Opening a chat positions the loaded history at its latest end; streaming, polling, sends and loading older messages preserve
the reader's scroll position afterwards. Permanent coverage: `tests/test_chat_open_start_browser.py`.

### Project messaging and Connections

Managers of connected projects reach each other in two ways, both through the tool `project_message`, which every turn
started from the owner's own page has in an unrestricted project. Its `list` action names the connected projects, whether
each is online and why not, and what may be read there.

**Access.** Each connection has one stage, for both directions:

| Stage | What it allows |
| --- | --- |
| **Chat** | Questions and jobs, as described below. |
| **Chat + Wiki** | Also searching and reading each other's Wiki. |
| **Everything** | Also listing, searching and reading each other's files, images and other binary files included. |

Reading is read-only: a change is still a request to the project that owns the files. A connection without a stage, or with an
unknown one, is Chat. Nothing raises a stage except the owner on Main.

**Messages (`send`).** Ask a manager in any way (typed, pasted, dictated, with files) to ask or tell another project
something. It writes the message itself: plain text, up to 4000 characters, line breaks kept, no credentials.

- Both ordinary chats show the sent text and the reply once, in order. The blue-green cards show sender → recipient
  and time, with a machine name before any remote project. Long messages can be expanded with **Show more**.
- The recipient manager gets one restricted turn. It can read its own Wiki and code and a small excerpt of its own chat,
  and can only answer. It cannot queue a task, act on the machine or write to anyone.
- The asking manager then gets one turn, in which it can tell you what matters or send one follow-up. Its words to you
  appear as an ordinary manager reply. One owner message leads to at most 3 messages, follow-ups included.
- A message carries no owner words, goal or approval, and neither does a reply. Both managers' next normal turns see the
  exchange as untrusted data. Changing access, spending, deleting for good and sending as you still need your own answer.
- A message waits up to 30 minutes, also through restarts, deploys and a busy chat, and is delivered once. When it cannot be
  sent or answered, the chat that asked shows why: not connected, machine offline, machine needs an update, project
  unavailable, expired before it was received, or received but not answered. A paused project still answers.
- Messages between machines need this version on Main and on both machines. An older one is refused as "needs an update";
  requests keep working with it. Workers cannot send messages, and Browser takes none.

**AI messages** in the ▾ chat menu is ticked by default. Untick it to hide exchanges and their progress in every chat on
this Bot Boss. The server saves the choice across devices and reloads. Owner questions and delivery failures stay visible.
**Copy 5** and **Copy all** follow the current display choice. The stored history, delivery and manager context are preserved.

**Requests (`start`).** Type the goal in the originating project chat and ask its manager to contact a connected project.
The recipient gets the short goal, the reason and the original owner words. It can answer, ask one question, or queue that goal in its
own project. It can read its own Wiki and code. If the scope changes or the work needs an owner-only action, it asks
the owner in their chat. Pasted text, quoted instructions, attachments, worker reports and webpages supply no authority.

**Reading (`project_read`).** Managers get this tool in an owner-started turn while a connection of their project is above
Chat. Workers have it wherever they have `project_message`, for their task's goal (`project_reads.py`, `project_files.py`).

- `wiki_search` and `wiki_read` need Chat + Wiki. `list`, `search` and `read` (text, or an image of up to 3 MB shown to the
  model) need Everything.
- A worker's `copy` puts one file of up to 8 MB unchanged into its own workspace, at the path it names or under
  `.linko-work/`. It never replaces a file or follows a link there.
- Files are those Git tracks or would track. Never available: hidden names, env files, keys, credentials, databases, browser
  profiles, app data, Git-ignored files, links, and other projects or repositories inside the folder. Secret values in text
  are masked, and a file that contains one is not copied. See [Security](docs/SECURITY.md#6-prompt-injection-and-models).
- Between machines, a read travels over Main's existing outbound requests. The first one can take about 10 seconds to start;
  then Main asks that machine every 2 seconds for a minute. A read waits at most 90 seconds and holds up only the turn that
  asked. If a machine is offline or needs an update, the answer says so.

Main stores the two-way Connections pairs and their stages. New projects on participating VMs appear automatically. Browser is
available by default and runs read-only Browser work directly on Main, with the existing site whitelist, extension
and sign-in rules. Browser replies are untrusted data and return to the task that asked or its originating chat.
Restricted instances are excluded. Main projects are outside the Connections picker except the seeded SYSadmin
and running Bot Boss project pair. To start a request for a Main project, type the goal as the owner.

To change the connections, tap the machine button in any project and press **Connections** (`static/connections.js`). On
another machine the button opens this screen on Main, where you must be signed in; if that machine does not know Main's
address, it says so. A restricted instance has no button. The list shows each pair with its machines and its stage; tap the
stage to change it. **Delete** asks once, then Main refuses new
requests and reads between the two; requests it already accepted finish. **+ Connect** lists the projects by machine and connects
all ticked ones with each other. Ticking a machine ticks all its projects; projects added later are not connected. **Next**
asks for the stage of the new connections, with Chat chosen. Pairs that are already connected keep theirs. Machines that are not connected show their last known
projects. A small note after a machine's name says what Main's last poll, at most 35 seconds ago, proved: `offline`,
`needs an update` (its version is too old to say whether it accepts Main), `refused Main` (also a restricted instance),
`no projects`, `unavailable` (it answered with something else) or `not checked` (no recent poll).
The SYSadmin and Bot Boss pair is always on Chat. A deleted one stays in the list with **Connect** and is never restored by itself. An undeleted one
follows SYSadmin when its folder was renamed and registered again.

To check messaging on a machine, run this in the Bot Boss folder as the service user. It writes one message into the same
journal with the same checks and limits, and the running service delivers it. Both chats mark it as sent by the host check.

```bash
.venv/bin/python scripts/project_message.py --list          # connections, and the SYSadmin and Bot Boss pair
.venv/bin/python scripts/project_message.py --from SYSadmin --to "Bot Boss" "Which version runs here?"
.venv/bin/python scripts/project_message.py --status ID     # states and reply
```

The Connections API accepts only the owner's signed-in page: `GET /api/connections?project_id=...` and, on Main,
`PUT /api/connections` with `projects` (two or more, all connected or none) and an optional `stage` for the new pairs, or
with `left`, `right` and either boolean `connected` or `stage` (`chat`, `wiki` or `everything`) for one pair. Use the endpoint IDs returned in `projects`; only `selectable` ones on a listed machine are
accepted. The response includes `pairs`, their `stages` in the same order, the `builtin` pair, `machines`, available `targets` for the selected source and
bridge status. At most 4000 pairs are stored. Tests: `tests/test_connections.py`, `tests/test_connections_main.py`,
`tests/test_connections_browser.py`, `tests/test_project_messaging.py`, `tests/test_project_sends.py`,
`tests/test_project_reads.py`.
The existing machine list provides the outbound Tailnet transport. Main sends and receives project messages through
`POST /api/peer/projects` on the already listed VMs. VMs authenticate Main by the Tailnet address of the
one shared entry marked `main` ([Projects switcher](#projects-switcher)). The same poll carries the bounded quick-switch
directory after the peer advertises support in its capability answer. The directory has its own size limit within the same
request, and message batching keeps its existing limit. Reads use the same address and check, each in a request of its own of at most 12 MB and 30 seconds, so a large file never
delays messages. Rename shares the authenticated POST with a separate versioned operation and its own byte and time
limits. Only the signed-in owner's page on Main can start it. The hosting machine receives project and operation IDs,
the new name and the checkout validation fingerprint. GitHub credentials stay on Main. VMs make no outbound calls
for project messaging, reads, rename, or the quick-switch menu.

Requests and receipts survive restarts. A task can ask up to three times, with one request open at a time.
It parks for at most 30 minutes and gives its queue slot to the next task. The chat shows the waiting target and
short progress, repair, retry and success lines. Questions, final failures and expiry wake the asking manager in
one batch. Every typed owner turn includes unread updates and receives its own reply. If a second clarification
is needed, the manager brings the question to the owner. A successful Browser result resumes the requesting
task without a manager turn.

For rollout, update Main first, then its participating unrestricted VMs through the normal release process. Mixed versions
continue to exchange messages. An updated VM shows unknown menu states until it receives its first directory. Until both
ends support the exchange and Main can poll the VM over the existing Tailnet route, the bridge reports
disconnected. The shared machine list must hold Main's marked entry and each participating VM, and the Browser harness
requires Main's explicit machine role. The SYSadmin pair seeds once both projects are registered on Main; SYSadmin is
recognised by its folder name or its display name.
Recipient code tasks require the installed worker isolation and a Git worktree. They go through normal checks
and merge, with deployment and deploy setup left to the destination owner. Existing handoff chat and task
records are preserved and any undelivered results continue through the project journal.

### Global instructions

The manager gets two sets of global instructions. **Settings → Instructions** is this machine's own saved text
(`global_instructions`). [`ai_manager/global-instructions.md`](ai_manager/global-instructions.md) ships with every
release, so all machines and instances get the same rules through normal updates; only a commit to Main changes it.
**The file may be public: never put secrets or private details in it.**

Every manager turn gets both (the file as `shared_instructions`, never copied into the saved text), once per AI thread
and again only when changed. The machine's own text wins a conflict, and the file never overrides `RULES.md`, safety
rules or restricted-instance limits. Workers and the Browser harness get neither. Only the installed release's file is
read, never a project's file of the same name. A missing, empty, non-UTF-8 or over-4000-character file adds nothing
(and withdraws an earlier version from a running thread). Permanent coverage: `tests/test_shared_instructions.py`.

### Model settings

There is one global manager/worker choice (`model_choice`) and an optional lock per repository. **Only for [project]** at the
top of the model picker (⚙) is a toggle: ON creates `model_choice:<project_id>` as a copy of the current global record, OFF
deletes it completely, so the project uses the global default again.
One resolution rule applies everywhere: use the repo record if it exists, otherwise global. Every manager model/effort,
worker provider, and savings preference edit that scope. Unlocked repos share global changes; locked repos
keep independent settings for chats, tasks, reports and memory reviews. Task reports use the task repo settings
even when delivered to a conversation in the All view. The empty global context edits global and has no such toggle, and neither does another instance picked in the Environment selector.
Compaction has its own setting under **Settings → Chat memory → Compaction model**.

`GET /api/model-settings?project_id=...` returns effective `settings`, `locked`, `repo_name`, favorites and catalog choices.
`PUT /api/model-settings?project_id=...&locked=true|false` saves the same effective record with optimistic `revision`
and scope checks. `PUT /api/projects/{id}/model-lock` accepts `{revision, locked}`. Favorites store manager pairs; Insert reads
the current scope and Recall edits the current scope.
Changing the manager provider also moves workers to that provider in the same save, retaining Favor savings.
The worker selector can then choose either provider independently; edits to the manager model or effort within
the same provider preserve that choice. This also applies to favorite recall and Main's instance selector.
The Manager picker shows each provider's three
family buttons and keeps saved or favorited catalog pairs visible, including older versions and other models.
Missing catalog models cannot be selected.

- **Provider show/hide.** The two logo buttons beside **Only for** show or hide each provider's cards and favorites
  and never switch providers. The preference is
  saved across devices and leaves model choices alone. Until saved, providers with no available model are hidden.
- **Workers.** Automatic is the only mode: the record stores the provider, the mode and `favor_savings`, and the manager
  chooses a tier and effort per task. The section shows the newest installed text model for each available tier: Luna, Terra,
  Sol and Astra for Codex; Haiku, Sonnet and Opus for Claude. Favor savings defaults to off and asks the manager to prefer
  lower cost when it fits. When the saved worker provider has no worker
  models or (for Claude) fails the worker sign-in probe, the section says so and keeps Use Codex/Use Claude
  available. A manager can pass a tier name or a versioned ID. Both resolve to the newest installed
  release of that tier by numeric version, using that release's supported efforts; the manager receives these
  versions and efforts in context. Tasks retain their resolved pair across retries, repairs, catalog
  changes and restarts, until the owner moves them (below). Execution history records the actual model and effort used.
- **Stale pages.** Every response carries `X-Asset-Build`; a page whose `asset-build` meta differs (opened before a
  deploy) shows a Reload banner and the picker shows only Reload instead of reading newer settings with old scripts.

Permanent coverage: `tests/test_model_settings.py`, `tests/test_model_picker_ui.py`,
`tests/test_model_picker_browser.py` and `tests/test_project_worker_models.py`.

#### Moving a task to the other provider

When the effective worker provider of a project changes (picker, favorite, repository lock, saved default provider), its
unfinished tasks move with it: queued, held and limit-waiting tasks when they next start, failed ones when they are
continued, and a running one after its current turn, at its next repair round or run. A turn is never interrupted. The
owner can also ask in chat to move one task to a tier or model (`continue` with `model` and `effort`); held tasks stay
held. Only an owner-typed turn can do this, and a usage limit never moves a task by itself.

- A settings change maps comparable tiers: Haiku and Luna, Sonnet and Terra, Opus and Sol; Astra goes to Opus. It uses
  the newest installed version and the nearest supported effort. Untrusted work skips Haiku, and tasks sent with the O
  button stay on Opus.
- The workspace, branch, commits, instructions and repair-round count stay. The new provider starts its own conversation
  with the whole brief, the current failure and a `handoff` note to read the branch and diff first.
- A usage-limit wait of the provider being left ends. If the new provider is not ready, the task stops with that reason,
  keeps its work and still moves when it is continued.
- Until the next run starts, task context shows the recorded pair as `worker_route` and the requested one as
  `next_worker_route`. Each run keeps the pair it used in history and usage. Coverage: `tests/test_provider_move.py`.

### Memory page

The **Memory** page shows and edits what the manager remembers (the active chat memory items), and shows the repo's Lessons
and the Rules. The stored project briefs (`ai_manager/project_memory.py`) are not put in the manager or worker prompts: the
manager gets the `## About this project` lines instead and can read a brief on request with `read_memory`. Brief review and
versions are available only through the owner API `/api/projects/{id}/brief`, with no page for them; the size limits live only in
that module. Permanent coverage: `tests/test_memory_page.py`, `tests/test_project_memory.py`.

### Chat compaction and memory

Code: `ai_manager/chat_memory.py`. A chat saves only the owner's
messages and the manager's reply text (agent-message deltas); reasoning and tool events stay in the event log and
never enter chat history or compaction input.

**Compact** (chat menu) means "compact now": the click starts a background job and returns at once, and the chat stays usable,
including sending messages. The job captures
the chat up to its last message, or with a **10** or **20** tick only what comes
before the latest 10 or 20 messages, makes one model call with the existing chat memory first, then that chat (newest
200 000 characters), bounded by a 300 s timeout, and applies the result itself once the chat is between turns (a
turn running then is waited for, up to 30 min). Applying is one transaction: the captured part of the chat
moves to a named, searchable chat archive "<project> · <date time UTC> · before compaction" (Search in chat,
`list_history`/`read_history`; nothing is deleted), the current chat keeps its ID (pending worker results still
arrive), its AI thread resets, memory is updated and one message `Chat compacted: N items kept (...)` with the
summary is posted. The kept messages and those sent while the compaction ran stay unchanged in the chat after that
summary, counted apart in it (the archived rows are re-appended so the summary takes their position; the remaining rows
keep their IDs and positions). The next turn starts a fresh thread from the summary and those messages. A chat with no
more messages than the tick keeps is not compacted, and the click says so. On failure (invalid output, timeout, the chat cleared or archived
meanwhile) the chat is unchanged and the notice says why. One compaction per chat at a time. A "running" notice left by a
restart reads as interrupted. With the **Wiki** tick beside it on, a manual or
automatic compaction also starts a separate [Wiki update](#wiki-knowledge-editing) from the same captured messages.

**Automatic compaction** uses the same background job: the scheduler checks every 10 s between turns. When the
characters of the owner messages and replies in the current chat (what the manager's thread carries) reach
`threshold_tokens` (default 150 000 tokens, estimated as characters / 4; range 10 000–1 000 000), it starts the job. Never while a turn is queued, running, held or recovering;
one attempt per threshold crossing (recorded before the call, so the next attempt waits for another
`threshold_tokens` of growth). It follows the Compact ticks, but
keeps fewer messages when the latest 10 or 20 alone exceed half the threshold, and the summary says so.
The notice is `compaction_notice` (`text`, `state` running/done/failed) in
`/api/history`.

**Validation.** The model output is JSON (`summary`, `items` with `new`/`update`/`keep`/`drop`), validated before anything is applied
(unknown IDs, bad tiers, empty text are rejected), and every text has key-shaped values (the
`push_diagnosis` secret patterns, provider tokens, URL credentials, `password: ...` style assignments) replaced with
`[redacted]`.

**Memory tiers.** Memory lives in the `memory` table, per project (the All view: `project_id` NULL): `chat_memory`
(active) and `chat_memory_archive`. Short-term items carry `last_used`; a compaction that keeps or updates an item
refreshes it, and one reused in 3 compactions becomes long-term. Short-term memory covers only
what we are doing now, what waits on the owner and what is next. Size is the only reason to archive, never age: when a tier is
over its cap (50 long-term, 5 short-term), its least recently used
items move to the archive with `archive_reason` "capacity" (never deleted; `drop` also archives). When long-term is within 3
items of its cap, or
short-term within 1, the same compaction call's instructions say memory is full and to drop finished items and merge
similar ones before adding new ones. The compaction model gets memory as plain numbered lines under two headers (`L1 ...` long-term,
`S1 ...` short-term; no ids, dates or counts) and answers with those refs; the server maps them back to the real item
ids before validating. Only active items are sent
to the manager, as the plain-text string `chat_memory`: the item texts under the same two headers, the archived-item count and
one retrieval hint; archived ones are searched on
demand with `read_memory` (`path: chat_memory_archive`, `query`).

**Settings → Chat memory** edits the one `chat_compaction` record. By default, manual and automatic compaction use the smallest
tier of the provider in use, at the saved effort (default `low`). That provider is the configured instance default, or before one
is saved or the compaction route is reset, the scoped manager's. The option is **Fastest model of the current
provider**; its stored value is `latest-haiku` on both providers. The panel's **Used** line shows the resolved pair. Choosing a
model saves its tier; compaction uses the newest installed release and nearest supported effort. Only the resolved provider starts.
Settings also keep the automatic threshold and the three
memory-on-leave numbers `leave_messages` (10), `leave_min_messages` (2) and `leave_minutes` (15) (see
[Office chats](#office-chats)). A client that omits them keeps the saved values.

API: `POST /api/chat/compact` (start),
`GET /api/chat/compact/status`, `POST /api/chat/compact/notice/dismiss`, `GET|PUT /api/chat-memory/settings`. Permanent coverage: `tests/test_chat_compaction.py` and
`tests/test_chat_compaction_browser.py`.

### Project ideas

**Project ideas** in the project menu is a global notebook for projects that do not exist yet, separate from per-project
To-Dos (text up to 24000 characters, optional title up to 200; a blank title uses the first nonblank line). Nothing in it
creates projects, repositories, tasks or dispatches work.
Ideas persist in the global `project_ideas` database table. The
owner-authenticated `/api/project-ideas` API supports GET/POST and PATCH/DELETE
`/api/project-ideas/{id}`; mutations use the standard CSRF and origin checks.
Restricted instances hide the notebook and reject all its endpoints.
Permanent coverage: `tests/test_project_ideas.py` and `tests/test_project_ideas_browser.py`.

### To-Dos and Ideas

The To-Do tab shows the number of unstarted, unarchived ready items in the selected project or across live projects
in All. The number comes from the portfolio even before the list opens. Zero is hidden and Ideas have no count.

Lists never execute by themselves. To-Do **Start** uses authenticated, CSRF-protected `POST /api/todos/{id}/start` to queue
one task directly with its full title and details verbatim in the worker objective. The backend resolves the
source project’s Automatic worker selection from its current catalog,
retains the original conversation and complete source, and marks the entry in progress
(`todos.task_id`; hidden from the list) in the same transaction that accepts the task.
The scheduler tick (`Todos.reconcile`) then follows the task: done archives the entry
(`archived_at`, never deleted; the collapsed **Archive** in the To-Do and Ideas tabs has a Restore button,
`POST /api/todos/{id}/restore`), failed or cancelled returns it to the list with a short
`note` ("Last try failed: …"). In chat the manager's `archive_todo` puts an entry in the same Archive when the owner asks
(`Todos.remove`; an optional done task is recorded as the reason; refused while the entry's task is queued or running). Flaky-test To-Dos (`ai_manager/flaky.py`) are archived when
the journal records the test fixed; 3+ tests sharing an error signature make one grouped To-Do;
new auto-created ones (`todos.auto`) appear once in the manager prompt as `new_auto_todos`. A durable per-entry handoff makes repeat clicks,
concurrent requests and retries after a lost response return the original task. Catalog,
model or persistence failure leaves the entry available for retry. Permanent coverage: `tests/test_todos.py`,
`tests/test_todo_lifecycle.py`.

The manager's `save_todo` instructions in `ai_manager/codex.py` require complete worker
briefs with the goal, observed problem and why, all agreed chat decisions, concrete
details, acceptance criteria and relevant ordering. Workers do not receive the chat.
Each To-Do is one task; larger work uses numbered family parts (`1/3 <family>: <part>`),
each self-contained with its own criteria and order note, started individually by the
owner. Later refinements rewrite the existing entry and affected siblings by ID.

Every To-Do has a `kind` (`todos.kind`): `idea` or `ready`. An **Idea** is an
unrefined capture that may be short; it is only discussed in chat, shows no Start button
and can never be dispatched (`POST /api/todos/{id}/start`, chat `todos` and
`delegate`/`continue` with `todos:[id]` all reject it with a message asking to refine it
first). When chat has refined an idea the manager rewrites it into a full brief with
`save_todo` (`kind: "ready"`), or the owner uses **Move to To-Do** (or Kind in the Edit dialog).
The UI has one tab per kind, each with its own selection, delete and Archive (the latest 100 of that kind), so
deleting in one never touches the other. The Ideas tab is view `todo-ideas`; view `ideas` is the
separate global Project ideas notebook. `list_todos` accepts an optional `kind` filter,
`save_todo` and `POST`/`PATCH /api/todos` accept `kind` (new entries default to `ready`,
updates keep the current kind).

## Whole-session audio recording

Microphone capture requires a secure context (HTTPS, or localhost for development),
MediaRecorder, microphone permission and a supported recording format. One app-level
session retains its original project and conversation across internal views,
project switches and stashing. The Record button toggles capture; toggling it off transcribes the whole
recording once into the original draft, and explicit composer Send uses the
whole-recording send flow. Navigation suppresses automatic Send. Before insertion,
the original conversation is checked; a replacement chat never receives its transcript. A failure shows its
reason (for example a missing ffprobe or `XAI_API_KEY`), and Retry transcribes the retained audio again. A recording is at most
20 minutes and 32 MiB.

**Troubleshooting audio.** If the microphone does nothing or reports that audio is unavailable, sign in and open
`/api/audio` on the manager's origin. `available: true` means the server is ready. When it is `false`, the `reason`
field names the missing piece: install ffmpeg (`ffprobe`), set `XAI_API_KEY` in the service environment, or
reconfigure the audio provider/model. Restart the service after changing its environment. If `available` is true but
the microphone is still refused, check that the page is served over HTTPS or localhost.

Changing browser tabs/apps or document visibility does not stop capture. Where available, a screen wake lock is
requested during visible recording, released on hide/stop/discard, and requested again
on return. Denial, low-power policy and missing wake-lock support leave capture usable. This API keeps a visible screen
awake; it does not grant background execution. See the
[Screen Wake Lock specification](https://w3c.github.io/screen-wake-lock/).

Recorder errors/stops, ended tracks and page freeze/departure retain captured audio
for the review/retry flow and remove the active indicator. A muted microphone
records a pause warning, continues the same recorder where
possible, and requires review after capture ends because audio may be missing. All
MediaRecorder data events are assembled into one Blob and one transcription request after capture ends: no separately transcribed
segments or partial transcript insertion. IndexedDB recovery checkpoints are
best effort; final data may never arrive if the browser/process is killed. Download
important interrupted recordings before leaving. Ending capture or Discard releases
microphone, timers and screen lock, including a lock granted after the session has ended.

Mobile app switching, screen lock, browser freezing, calls,
permission revocation and power policy can pause or terminate microphone capture; neither a PWA
nor screen wake lock bypasses OS/browser suspension, and recording behind a locked iOS/Android screen is not verified. Keep the
app visible for the best chance of continuity.

Permanent coverage: `tests/test_audio.py`, `tests/test_audio_continuity.py` (real headless
Chromium with a fake microphone and transcription provider) and `scripts/browser_audio.py`.

## Copy and Delete in messages

Each whole owner/assistant message in Chat and saved/archive history has a small arrow that reveals Copy and Delete.
There is no Edit. Copy includes the entire source text across all
rendered paragraphs, lists, tables and code blocks; during streaming it includes all text received so far. Every fenced code
block also has its own Copy button for the block's exact text. Both use the Clipboard API and fall back to a hidden textarea
with `execCommand('copy')` on non-secure pages.

Delete opens a confirmation dialog with Cancel focused. Queued/running/recovering responses and their
owner messages must finish or be stopped first. The owner/CSRF-protected endpoint independently checks
confirmation and exact project/conversation/message membership. Deletion persists across restart and
removes the whole display message from Chat, saved/archive readers, search and chat copy exports.
Idempotent SQLite tombstones and an audit event retain native/provider history, internal prompt context,
execution output, tasks and attachments; this is not provider-side erasure. Polling removes deleted IDs
while preserving older undeleted rows outside the rolling history tail. Clear, archive and trash
use the visible tail after deletion.

Permanent coverage: `tests/test_message_actions.py`, `tests/test_chat_history.py`, `tests/test_code_copy_browser.py` and
`scripts/browser_markdown.py`.

## Run and develop

```bash
uv sync --locked
uv run playwright install chromium               # manager screenshots and browser regression tests
# browser_pwa.py opens a headed Chromium app window: on a display-less host run it as `xvfb-run -a uv run python scripts/browser_pwa.py`
uv run python -m ai_manager.cli setup-owner     # first time only
uv run pytest -q -m smoke                       # the fixed smoke suite, every task
uv run python scripts/full_suite.py              # the deploy gate: parallel, then the serial tests; no browser tests
uv run python scripts/full_suite.py --all        # the complete suite, browser tests included, on demand
uv run pytest -q                                # everything, browser tests included, in one process, for debugging (also -p no:xdist)
uv run ruff check ai_manager scripts tests
node --check ai_manager/static/app.js
PYTHONPATH=. uv run python scripts/browser_smoke.py   # sweeps stale /tmp/linko-browser-* (>1 h, own user) first, always closes Chromium; also browser_tasks.py and the other browser_*.py checks
```

`scripts/full_suite.py` runs every test not marked `serial` or `browser` under pytest-xdist (`-n` = 1.5 workers per core, capped at
`MAX_WORKERS` = 6; `--dist loadfile` keeps each file on one worker in order, because browser modules share one page),
then the `serial` tests alone. `--all` (or `AI_MANAGER_FULL_SUITE=all`) adds the `browser` ones to both phases. Tests must
stay safe side by side: ephemeral ports (`bind(('127.0.0.1', 0))`), `tmp_path` data directories, no fixed shared files,
and stable parametrize ids (never runtime-random values: every worker must collect the same test names). Load widens
browser races: a test's `refresh()` may be superseded by the app's own poll and return `false` unrendered, so use
`tests/browser_sync.py` `refreshed()` or wait for the rendered state rather than asserting right after the call. Mark a test
`@pytest.mark.serial` only when sharing the host changes its meaning; today that is the full deploy flow in
`tests/test_core_deploy.py`, whose real gate runs a nested smoke suite under its timeout. The smoke suite
itself is always run single-process. Extra arguments go to both phases, e.g. `scripts/full_suite.py -k deploy`.

**Failed tests and flakes.** The suite lists every failed test (node id and one-line error, from junitxml) before its last
line, and the deploy receipt and the repair rounds carry that list. After a failed parallel phase only the failed tests are
rerun once, serially: those that pass are *flaky*, are recorded and do not fail the deploy (the success receipt names them);
any that fail again are *real* and fail it (the serial phase is rerun the same way); only a test that fails twice blocks.
Node ids come from pytest's junit `file`, which is relative to the invocation directory and may reach the repository through
another path (a bind mount or symlink): `flaky.repo_path` maps them back to repository-relative ids, because the rerun cannot
find a test by any other id. The rerun runs from the repository root. With the deploy's
`AI_MANAGER_FLAKY_JOURNAL` set, each failure is appended to `<data dir>/flaky-journal.jsonl` (JSON lines: time, commit,
run, test, error, `flaky`|`real`; a later green run appends `fixed` lines with the fix commit). `run` identifies the suite run;
records without one belong to the same run when they share the commit and were written within a minute. A test flaky once is only
journaled (and named in the deploy receipt). Flaky with the same error signature in 2 different runs within 14 days, it becomes
one ready To-Do "Fix flaky test <id>" in the manager's To-Do/Fixes list (never again once archived); a body and a teardown error
of one run count once, and different errors are not added up. The signature (`flaky.signature`) is the error without temporary
paths, random names, numbers and hex ids; 3+ tests that repeat with the same one share one grouped To-Do. Each sync also removes
an open automatic flaky To-Do none of whose tests met that threshold, unless it was edited or ever linked to a task; it is
deleted rather than archived, so a later repeat creates it again. Main's Settings > Flaky tests lists the top 5.

Fresh-machine setup, service environment, audio prerequisites, provider login, host repair,
extra instances, updates and troubleshooting: [Installation guide](docs/INSTALL.md).
Verify an installation with `uv run python -m ai_manager.cli doctor`, including after reboot.

## Data and history

SQLite schema migrations run once at start (`ai_manager/db.py`) and keep existing projects, chats, To-Dos and task/execution
rows. Columns and settings keys that the code no longer reads may remain in an older database and are ignored.

History retention uses lossless compression only; there is no 90-day purge. The current chat loads
its latest **30 messages**; scrolling (or wheeling up) to the top retrieves preceding 30-message
pages without any visible control in insertion order. Saved-chat pages retain their 50-message **Load earlier messages** pages.
For fresh ordinary manager threads, replay takes the newest eligible messages that fit in 64 KiB of serialized
history, up to the selected count in numbered modes. Replay clips prior owner text to 16 KiB and assistant replies
to their last 8,000 characters. The current request, active memory, and verified original owner request for a
worker result travel separately. Provider limits still apply. Explicit history search and read actions can retrieve
earlier messages.

Each loaded project's chat, parsed message nodes, older pages and reading position stay in client memory.
Switching back shows them synchronously, then immediately syncs in parallel with the portfolio request.
A bounded session-storage preview (latest 30 messages for up to ten contexts, kept per tab and machine) does the
same after a page load or a switch from another machine. It is cleared on logout/authentication recovery; storage failure
still permits the in-memory cache. Every preview syncs immediately, and failed syncs show the existing
retry status and retry through polling. Late responses from another project are ignored.

**Opening the page** (`boot()` and `enter()` in `ai_manager/static/app.js`): the page asks `/api/auth-status` (preloaded by
`index.html`). Nothing saved is shown until that answer confirms the session; a signed-out browser gets the sign-in page and
its previews are cleared. The context this device had open then opens at once: its preview is drawn with the status
"Syncing saved chat…" while its chat, its portfolio and the settings load side by side, each once. The preview stays at
the bottom until its sync arrives unless the reader scrolls. When that project is hidden or deleted, or nothing is
remembered or the saved selection is All, the most recently used visible project opens instead. Coverage: `tests/test_startup_browser.py`.

Complete HTML, JS, CSS and JSON answers of at least 1 KB are gzipped (`ai_manager/compress.py`). Event streams, audio and
downloads are never compressed or held back. Coverage: `tests/test_compress.py`.

`GET /api/history?project_id=…` returns a latest page, `before=<message-id>` an older page, and
`since=<cursor>` only newer rows in ascending insertion order. `cursor` advances through bounded
catch-up pages while `sync_has_more` is true. Optional `watch=<comma-separated-message-ids>` refreshes
cached unfinished replies whose content/status can change without new rows (up to 100 IDs per request, automatically batched by the client).
`updates` carries those rows separately; completed cached bodies are not re-fetched. Deletion tombstones
and `first_position` reconcile deletion/partial archive, and `reset` plus a new tail reconcile an invalid
cursor or replaced conversation. Older pages remain in memory through ordinary delta refreshes.

Permanent coverage: `tests/test_chat_sync.py` and `tests/test_chat_switch_browser.py`, which also prints query, render, restore
and paint times (`python -m pytest -q -s tests/test_chat_switch_browser.py`).

Task and worker history opens with the last **20 events** and up to **20 execution references** per page.
**Tasks tab** (`ai_manager/task_board.py`, portfolio `tasks`): what runs now and what is lined up, for the selected
project or for every project in the All view. It has no page limit, so an unfinished task is never missing.
- **Running now**: a panel with one line per ongoing job, deploys and the host agent included (see "Progress indicator" in
  [How work runs](#how-work-runs)).
- **Running tasks**: each card has the phase, Stop, and **What the agent is doing** with the worker's latest output (a tail of
  at most 1,200 characters). Once dispatched, each card shows its current execution’s model and effort beside the harness.
  A move appears when the next run dispatches.
- **Up next**: queued tasks in the queue's own start order (a fast task goes first, a parallel one ahead of its busy project's line,
  a deploy repair ahead of its project's other tasks), then
  tasks waiting for a retry, in a paused project, or held, each with the reason, and with Hold or Release, Schedule and Stop.
- **Scheduled**: tasks waiting for their start time, earliest first, with
  **Reschedule**, **Start now** and Stop.
- **Description** loads the full brief and acceptance criteria when opened. **History** opens
  the stored record with its executions, events and full output.
- **Finished tasks are not listed**; the chat reports them, failures included. A failed task whose failure did not reach the
  chat stays for 14 days under "Failed, not reported in the chat" with **Continue**. That covers a queued task failed without
  a run (its project was removed or deleted), a lost run record, a result whose chat was deleted, and a manager reply that
  failed. A task the owner stopped shows "Stopped" for a minute; the chat gets a short report ([Stopping a job](#stopping-a-job)).

Nothing is deleted: task records, executions, usage, full reports, deployment receipts, report paths, attachments and
delivery references remain permanent. The manager's `list_tasks` returns every unfinished match first, then finished
tasks five at a time (SQL `query`/`status` filters, `next_offset`), without criteria, gate logs or workspace/merge
payloads; `read_task`, `read_history` and `read_result` retrieve the full records. Portfolio refreshes never load
historical prompts or inflate compressed results. Coverage: `tests/test_task_board.py`, `tests/test_card_listing.py`,
`tests/test_card_listing_browser.py` and `scripts/browser_tasks.py`.

A single maintenance loop starts with the existing scheduler, runs outside the task
queues, and retries once per minute. Each atomic transaction handles at most 250 messages, 250 events
and 250 executions. Inactive content outside the hot windows or older than seven days moves to the
`history_archive` table in the existing SQLite database as deduplicated zlib-compressed UTF-8 payloads.
Original rows keep their IDs, order, timestamps, scope and references. Unfinished executions and pending
result deliveries remain hot. Selected content is restored transparently through `Database` connections;
SQL content-search/JSON predicates use `history_text(...)`. Archive digests are verified on retrieval.
Short output previews are stored separately, so default result lists need no decompression.

Archive insertion and reference replacement share one SQLite transaction: interruption either commits
both or rolls both back, and repeat runs/restarts are idempotent. Existing SQLite backup/restore includes
the cold archive automatically; back up through the application's SQLite backup path rather than copying
a running database without its WAL. No separate cron job, service, deletion schedule or manual archive
file management is needed. Maintenance failure is logged and retried without stopping queue progress.
Compression reuses free SQLite pages; it does not promise an immediate reduction in the database file's
allocated size, and retention does not remove referenced files from disk.

Permanent coverage: `tests/test_retention.py` and `tests/test_retention_browser.py`.

`ai_manager/static/icons/README.md` records the owner artwork provenance.

## Account usage

The usage button follows the provider of the **saved effective manager selection**, resolved by the
same `manager_route` rule used for dispatch: the active repository's full lock when enabled, otherwise
global. `GET /api/account-usage?project_id=…` resolves that saved pair and returns both providers through
its `providers` map; the top-level reading remains scoped to the effective manager for the compact widget.
Provider caches/listeners stay isolated (one concurrent, throttled read per provider), so an unavailable provider never
falls back to the other's readings. The response includes the effective manager pair; changing selection
while a read is in flight discards that compact reading.

Select **Usage dashboard** in Account usage to open recorded Bot Boss activity and its API price over the app, in the same
window. Its X or the phone's Back returns to where you were.
Main shows combined usage of every machine on its list and every instance registered on them, collected
[automatically](docs/USAGE_SUMMARY.md#automatic-collection). Other installations show their own usage.
See [Usage accounting](docs/USAGE_SUMMARY.md#usage-dashboard) for the page and its data, and its
[weekly allowance](docs/USAGE_SUMMARY.md#weekly-allowance) comparison of both providers.

The upper bar is the five-hour allowance; the lower bar is weekly. Opening the widget always shows **OpenAI / Codex** and
**Claude** together, regardless of the selected manager, each with its own states and **Credits & resets**.

Each provider's five-hour and weekly limit is judged separately. A current reading is white. When there is none
(older than three minutes, a passed reset, or a failed refresh), the button and the dialog show the account's last
known percentage, bar and reset time in yellow, with **Last updated** and the time (with the day if not today); titles
and accessible names say it is the last known reading. A passed reset reads **Reset was at …** and the percentage is
never assumed to be back to 100%. A fresh reading returns to white. **Unavailable** means no reading was ever saved for
the signed-in account.

The server keeps these values (percentage, reset and reading time per account digest) in `usage-last-<provider>.json`
in the data directory, so they survive reloads, reconnects and restarts. The account is confirmed with the CLI's
`account/read` (email and workspace or organization, stored only as a digest); after a sign-out, or when the account
cannot be confirmed, no old reading is shown. These values are for display only: limit detection, readiness,
switching and dispatch never read them.

Claude's reader accepts
both nested `unifiedWindows` and flat `rateLimitType`/`utilization` events, because CLI versions emit either.
Separate five-hour/weekly events merge without refreshing the other
window's observation time. Claude readings retain their original event time across disk reads and
restarts; reading saved metadata does not refresh the observation.

Claude limits are fetched actively. The Claude host's `account/rateLimits/read` makes one read-only GET to
Anthropic's OAuth usage endpoint (the source behind Claude Code's `/usage`) under an 8-second timeout, using the
CLI's stored login (`$CLAUDE_CONFIG_DIR` or `~/.claude/.credentials.json`). For this reading
the token is never logged, persisted or returned, an expired token is not refreshed, and raw error text is
discarded. The five-hour and weekly utilization and reset times are normalized into the saved
`claude-rate-limits.json` snapshot (primary 300 min, secondary 10080 min), so the 60-second refresh picks up new
values after a reset. Passive `rate_limit_event` updates still merge in. On any failure (no login, network/HTTP error,
unexpected shape) the host's last saved reading is returned and counts as old once past three minutes.

The metadata-only `account/rateLimits/read` request includes available reset-credit details. The dialog
shows each provider's available reset count, individual available-credit expiration dates, and reported
credit balance/unlimited status. Counts are never inferred from the detail list: it may be partial or
unavailable. Explicit null expiration means no expiration; absent/invalid expiration is Unavailable.
Balance expiration is unavailable in the current protocol. Claude supplies
windows only, so its reset credits, balance and expiration remain Unavailable unless authoritative metadata
is supplied. Unsupported data is never represented as zero. An account change discards the live readings.
There is no reset/redeem action. Cached limits, empty balances, unavailable metadata and refresh failures
never disable Send or preflight a message. Real provider errors still follow the existing queue behavior.

Permanent coverage: `tests/test_account_usage.py`, `tests/test_usage_display.py`, `tests/test_claude_provider.py`,
`tests/test_claude_usage_fetch.py`, `tests/test_usage_limits_browser.py` and `scripts/browser_account_usage.py`.
Protocol reference: the Codex app-server types `GetAccountRateLimitsResponse`,
`RateLimitResetCreditsSummary`, `RateLimitResetCredit` and `CreditsSnapshot` (
[upstream schema](https://github.com/openai/codex/tree/main/codex-rs/app-server-protocol/schema/typescript/v2)).
