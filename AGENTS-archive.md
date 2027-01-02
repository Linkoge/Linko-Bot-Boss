# Archived lessons

Text moved out of AGENTS.md by the application: Known pitfalls not helped for 90 days or over the size limit, and About lines over its limit. Never loaded into prompts; search here when an old error looks familiar, and move a lesson back to AGENTS.md if it helps again.

### New static asset breaks only the full suite (last helped 2026-10-25; archived 2026-12-02)
When: you add a `.js`/`.css` file under `ai_manager/static/` (and its `<script>`/`<link>` in `ai_manager/static/index.html`).
Symptom: smoke and your own tests pass, but the post-merge full suite fails `tests/test_pwa.py::test_manifest_assets_and_cache_boundaries` (`assert len(urls) == N`).
Cause: that test counts the versioned asset URLs the page serves.
Do: raise the expected count in `tests/test_pwa.py` in the same commit, and run `pytest -q tests/test_pwa.py` before finishing.

### Fake keys must be built at runtime (last helped 2026-10-25; archived 2026-12-02)
When: a test or fixture needs a key-, token- or PEM-shaped value.
Symptom: `scripts/worker_check.py` fails with `secrets: file:line ... (rule 10)`, or GitHub push protection (GH013) blocks the backup push.
Cause: a literal matching SECRET_PATTERNS (`ai_manager/push_diagnosis.py`) was committed; the check scans every commit from base to HEAD, so a later fix commit does not clear it.
Do: build it at runtime, e.g. `'ghp_' + 'Q' * 36`; if it is already committed, squash or amend so no commit contains it.

### New dependency fails the gate until the shared venv is synced (last helped 2026-11-19; archived 2026-12-02)
When: a change adds a package to `pyproject.toml` / `uv.lock`. (`scripts/secrets_backup.py` avoids this by calling the system `openssl` CLI and using only the standard library.)
Symptom: the self-check and the application's gate fail at collection with `ModuleNotFoundError` for the new package, even though `uv run pytest` passes in the worktree.
Cause: `ai_manager/core.py:interpreter()` runs the gate with the shared checkout's `.venv`, which is only synced (`uv sync --locked`) by deploy after merge, so it cannot have a dependency added on this branch.
Do: lock it (`uv lock`, a minimal diff), verify with `uv run python -m pytest` in the worktree, and report that the shared venv needs `uv sync --locked` before the gate can pass. Do not run that sync from the worker.

### New top-level runtime dir breaks other-user instances (last helped 2026-11-21; archived 2026-12-02)
When: the app starts reading a new top-level checkout path at runtime (like `harnesses/`).
Symptom: every test passes, but the deploy stops ("instance NAME cannot see …") or, before that check, rolled back.
Cause: an instance whose root adapter is still the old per-path `mounts` bind list only sees the listed paths.
Do: add the path to `RUNTIME_PATHS` in `ai_manager/code_view.py` (`tests/test_code_view.py` fails until you do). Adapters migrated with `scripts/instance_adapter.py apply NAME` (whole-checkout mount) need nothing more; for a legacy one, report the owner must run that apply once (as root).

### New schema version breaks two migration tests (last helped 2026-11-21; archived 2026-12-02)
When: you add a `schema_version` step in `ai_manager/db.py`.
Symptom: only the full suite fails: `tests/test_core.py::test_migration_closes_old_nonfinal_tasks...` and `tests/test_chat_reliability.py::test_schema10_additive_migration...` (`assert 18 == 17`).
Cause: both assert the exact highest schema version after migrating.
Do: raise the expected version in both tests in the same commit.

### Browser asserts on async UI state flake only in the deploy's suite (last helped 2026-11-21; archived 2026-12-02)
When: a Playwright test clicks a control whose handler awaits a promise (clipboard, `api(...)`) and then reads the result.
Symptom: the test passes alone and under plain `pytest -n auto`, but `scripts/full_suite.py` (6 loaded workers) intermittently reports `1 failed`.
Cause: `inner_text()` / `page.evaluate()` right after `click()` runs before the awaited handler finishes.
Do: `page.wait_for_function(...)` for the expected state before asserting; reproduce with `python scripts/full_suite.py`, not just the single file.

### Fake unfinished executions race the app's scheduler (last helped 2026-11-21; archived 2026-12-02)
When: a test on a live `create_app` app (`client`/`pair` fixtures) inserts an `executions` row with `finished_at IS NULL`, or edits a task it just queued.
Symptom: passes alone, fails only in the parallel full suite (`scripts/full_suite.py`), e.g. a guard expected 409 but got 200.
Do: insert a state `Chat.recover()` leaves alone (status `recovering`, `retry_at` an hour ahead); for a queued task pause its project first.

### New built-in harness breaks exact-list tests (last helped 2026-11-27; archived 2026-12-02)
When: you add a folder to `BUILTIN_FOLDERS` in `ai_manager/harness.py`.
Symptom: `tests/test_harness.py`, `tests/test_harness_browser.py`, `tests/test_code_view.py` fail on exact built-in id/option lists; the manager context may pass the 4000-byte ceiling.
Do: update all three in the same commit; shrink the brief filler in `tests/test_project_memory.py` if the context test overflows.

### Stripping AI_MANAGER_* env silently re-slows smoke (last helped 2026-11-27; archived 2026-12-06)
When: a test or fixture deletes every `AI_MANAGER_*` variable to isolate itself from the host.
Symptom: passes but is slow again (fsync, argon2 per password); smoke drifts past its 45 s budget under load.
Do: keep `SYNCHRONOUS_ENV` (`ai_manager/db.py`) and `WEAK_HASH_ENV` (`ai_manager/auth.py`), as `tests/test_public_access.py` `clean_env` does.

### Stripping AI_MANAGER_* env silently re-slows smoke (last helped 2026-11-27; archived 2026-12-06)
When: a test or fixture deletes every `AI_MANAGER_*` variable to isolate itself from the host.
Symptom: passes but is slow again (fsync, argon2 per password); smoke drifts past its 45 s budget under load.
Do: keep `SYNCHRONOUS_ENV` (`ai_manager/db.py`) and `WEAK_HASH_ENV` (`ai_manager/auth.py`), as `tests/test_public_access.py` `clean_env` does.

### New Settings panel is invisible on instances (last helped 2026-11-27; archived 2026-12-19)
When: you add an `<article class="panel">` to `#view-settings` that instances (office mode) must show.
Symptom: works on Main, invisible on an instance; only `tests/test_restricted_browser.py` notices.
Do: add the panel's id to the `:not(...)` whitelist in `ai_manager/static/style.css` and its heading to that test's list.

### Project-menu browser tests flake on late async re-renders (last helped 2026-11-28; archived 2026-12-19)
When: a Playwright test opens `#project-menu` on a fresh page and reads or clicks its entries (`tests/test_github_projects_browser.py`).
Symptom: "Element is not attached to the DOM" / `nextElementSibling` null, about half the runs.
Do: preload `/api/machines`, `loadVersion()` and `loadMachineVersions(true)` in the `page` fixture; any new async fetch that re-renders the menu needs the same.

### Typing into a settings field races its status reload (last helped 2026-11-28; archived 2026-12-20)
When: a Playwright test opens a Settings panel (`openGithubSettings`) and `fill()`s a field loaded from the server.
Symptom: the saved value is the OLD one (`Actual value: acme`) under load.
Do: wait for the status response (`page.expect_response(...)`) and for the field to equal it before filling.

### Editing an old test file makes it a targeted gate suite (last helped 2026-12-01; archived 2026-12-20)
When: you touch a large existing test file (e.g. `tests/test_core.py`) to adjust one test.
Symptom: self-check fails on an unrelated old test (`'NoneType' object is not subscriptable` after `git merge`); the gate runs with a throwaway HOME.
Do: give git calls `-c user.name=... -c user.email=...`; with the default autonomy "Finish request", failure tests set `harness_selection:<project>` to `{"autonomy": "ask"}`.

### Machine-list tests need Main role and a temp shared file (last helped 2026-12-02; archived 2026-12-20)
When: a test edits or syncs the machine list (`PUT /api/machines`, `save_main`, `sync_main`) or reads `/api/machines` as Main.
Symptom: 403 `Add machines on Main`, or the test rewrites/commits the real `ai_manager/machines.json`.
Do: set `AI_MANAGER_MACHINE_ROLE=main` and point `AI_MANAGER_MACHINES_FILE` at a temp file (`shared` fixture in `tests/test_machines_shared.py`).

### Composer CSS breaks the recording row far from the change (last helped 2026-12-06; archived 2026-12-20)
When: you position something in `.composer-footer` / `.composer-input` in `ai_manager/static/style.css`.
Symptom: `tests/test_audio_continuity.py` fails (`.composer-input` intercepts pointer events); `.composer-audio .audio-panel` is absolute against `.composer`.
Do: lay the element out in flow (see `#send-parallel`); never make a composer ancestor positioned.

### A commit made by the running app fails the deploy health check (last helped 2026-12-06; archived 2026-12-21)
When: app code at runtime commits in its own checkout (like `commit_shared` from `sync_main` in `ai_manager/machines.py`).
Symptom: deploy rolls back with `service runs X, expected Y` (X is the app's own commit, `release_commit` = HEAD at startup).
Do: never commit within minutes of startup (`COMMIT_GRACE` in `ai_manager/machines.py`); tests expecting a sync commit set `STARTED` there back, tests expecting none set it to now (a full suite outlasts the grace).

### About overflow (archived 2026-12-26)
Cross-user code-view adapters mount required Python and checkout paths. Optional provider CLIs resolve as the instance user, and queued assignments keep their saved provider when the manager's provider is unavailable.
Root cloud approver (`scripts/cloud_approver.py`, menu `cloud_operations.py`): Tailscale/Cloudflare changes the owner approves, made by a root service. `cloud_approvals.py` offers it in the chat (action `cloud`: Admin, and projects switched on in Settings); its cards extend `admin_api.py`'s. It installs `scripts/linko_cloud.py` (the key tool), `risk.py` and `dns_rules.py` as root copies, so keep those free of app imports.
Main uses a local worker socket with NoNewPrivileges and a separate root-owned emergency runtime.
Automatic Codex and Claude workers use the newest installed version of the manager’s chosen tier, with optional savings. Tasks pin the resolved pair.
One stop operation (`stops.py`; the launcher's half is in `emergency_repair.py`) ends worker tasks, admin jobs and deploys, waits for protected steps and verifies that nothing is left; `/api/stop`, the page's Stop (`static/stop-jobs.js`: chat menu and task cards, one dialog) and the manager's `cancel` use it.
The emergency host agent always uses the worker provider (app requests pin the chat project's; unattended ones read `DATA/repair/worker-provider.json`), with no fallback and per-provider trusted root runtimes. Its separate launcher tracks liveness, progress and usage, publishes runtime state and protocol, and sends uncertain privileged outcomes to review.
Manager and worker recovery preserve provider reset waits across restart and distinguish subscription exhaustion from transient throttling.
Main watches host-helper version mismatches and failed approved actions, delivering private manager notices from durable incident state (`host_incidents.py`).
Each instance can validate and save a default provider for manager, worker and compaction. The model window's “Use for everything” switch saves it and clears overrides on the other provider in one transaction (`model_settings.update_default(everything=True)`); `provider_settings.parts` names each part's readiness. Managers keep exact versions. Explicit compaction preferences track tiers. Compaction defaults to the smallest tier of the provider in use at low effort (`model_settings.tier_route`).
The ☼ menu's Default worker is Automatic (the manager picks per task; Coding if it names none) unless the owner forces one.
The owner can schedule a To-Do or waiting task: `tasks.start_at` is a "not before" time, separate from the recovery wait `retry_at`.
The Tasks tab's number and “Running now” lines come from one source (`progress.activity`): one line per job from start to delivered result, deploys and host agent included; the chat composer shows no progress.
The Tasks tab lists only running and waiting tasks plus failures the chat never reported (`task_board.py`); finished ones stay in history. To-Dos have a tab per `kind`.
Wiki gives each project a local `Wiki/` directory, bounded native manager references, immediate edits in owner-typed turns (Admin included) and SQLite history. `wiki_migration.py` imports legacy notes and preserves read-only protections.
“Add to Wiki” and the saved tick beside Compact start `wiki_update.py`: one tool-less background job per project that reads the captured chat (without Browser turns), edits only that Wiki and leaves a `wiki` line in the chat with Undo or Retry.
Wiki notes always open; `wiki_secrets.py` masks confident secrets for the model and refuses new ones on save.
Wiki refusals name the step and cause (`wiki_errors.py`), and a folder that cannot be written reaches the manager context as `write_problem`.
The owner can delete a project's local folder with the registered projects inside it (`project_delete.py`, warnings from `local_only.py`); GitHub is untouched, and an explicit add or import revives the `removed` project.
UI is plain JS/CSS under `ai_manager/static/`; pages opened before a deploy detect the newer `X-Asset-Build` and offer Reload; `tests/` holds pytest suites plus Playwright browser tests.
Memory: lessons below (`ai_manager/lessons.py` keeps them small, old ones go to `AGENTS-archive.md`).

### Browser test reads a wall-clock label after a round trip (last helped 2026-12-06; archived 2026-12-28)
When: a Playwright test asserts a text driven by the browser clock or timers (the recording clock `00:00` in `tests/test_audio_continuity.py`).
Symptom: deploy full suite fails once with `assert '00:01' == '00:00'` on a loaded host.
Do: freeze the page clock (override its now function) before starting, as `test_starting_microphone_shows_starting_text` does.

### Claude tool flags can move in the argument list (last helped 2026-12-19; archived 2026-12-28)
When: Claude CLI flags are reordered in `ai_manager/claude_host.py`.
Symptom: `test_claude_runs_a_browser_thread_with_no_built_in_tools_or_secrets` reads an empty allowlist.
Do: read `--allowedTools` values up to the next flag and assert the complete allowlist.

### Manager context must use the thread snapshot (last helped 2026-12-20; archived 2026-12-29)
When: a manager turn needs settings or availability that can change between messages.
Symptom: an unchanged resumed prompt gains an extra field and `test_context_updates_survive_restart_and_clear_removed_constraints` fails.
Do: add the field in Chat.prompt in `ai_manager/chat.py` before computing updates, so the same snapshot is sent and persisted.

### Fixed sleep after core.launch hides a not-yet-started worker (last helped 2026-12-20; archived 2026-12-30)
When: a test launches a runner and uses a fixed sleep before acting on mid-turn state.
Symptom: `KeyError: None` reading fake native history, empty `native_thread` or missing `continuation`.
Do: wait for the persisted thread and turn IDs to match the fake history, as in `running_turn` in `tests/test_chat_reliability.py`.

### New harness-menu control breaks pinned labels and tab order (last helped 2026-12-20; archived 2026-12-30)
When: you add a label, switch or focusable control to `#harness-menu` (`ai_manager/static/index.html`).
Symptom: `tests/test_harness_browser.py` fails on the label list or Shift+Tab order; `tests/test_autopilot_browser.py` on the group's height.
Do: update the label list, focus steps and height bound in the same commit; run both files.

### A deploy repair round after a parallel task touched the same file (last helped 2026-12-21; archived 2026-12-30)
When: a deploy repair round arrives and main's last commit is "Merge task; preserve user files and save AI versions".
Symptom: the full suite fails (receipt names no test) because main kept the other task's file and saved yours as `<name> (AI version).<ext>`.
Do: `git log -1 --format=%B <base>` lists the copies; merge each into the real file (keep both tasks' tests) and delete the copy.

### app.js also runs without its companion scripts (last helped 2026-12-26; archived 2027-01-02)
When: `ai_manager/static/app.js` calls a function defined in another static script.
Symptom: `test_provider_usage_display_and_send_independence` fails with `CalledProcessError` from `node -e`; browser tests pass.
Do: guard the call with `typeof name==='function'` and run the non-browser tests that start `node`.
