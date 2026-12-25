## About this project
Bot Boss (ai_manager): a FastAPI + SQLite web app where an owner chats with an AI manager that queues worker jobs per project.
Core: `core.py` (queue, workers, gate, repair rounds), `chat.py`/`orchestration.py` (manager), `pipeline.py` (merge, deploy), `harness.py` (prompts; Main-only Admin and Browser harnesses, `browser_agent.py`; `risk.py` cards, one-way Admin→Browser handoff).
Workers run in git worktrees; the app runs the checks, merges and deploys. Rules in `RULES.md`; design in `README.md` and `docs/`.
Workers use focused development checks with optional light-gate reproduction. Same-execution repairs send compact diagnostics on the native thread.
Isolated assignment worktrees retain Git-ignored, untracked root pytest caches outside the workspace ACL walk.
Cross-user code-view adapters mount required Python and checkout paths. Optional provider CLIs resolve as the instance user, and queued assignments keep their saved provider when the manager's provider is unavailable.
Root cloud approver (`scripts/cloud_approver.py`, menu `cloud_operations.py`): passkey-signed Tailscale/Cloudflare changes by a root service. `cloud_approvals.py` offers it in the chat (action `cloud`: Admin, and projects switched on in Settings); its cards extend `admin_api.py`'s. It installs `scripts/linko_cloud.py` (the key tool), `risk.py` and `dns_rules.py` as root copies, so keep those free of app imports.
Cloud protocol 2 keeps grouped Cloudflare updates and the Atlas enrollment recipe on a live owner job socket (`scripts/cloud_groups.py`). Settings guides terminal-confirmed enrollment. Changes require a trusted host reinstall.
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

## Known pitfalls

### Gate user ACL after file replacement (last helped 2026-12-25)
When: a worker-owned file loses the gate user's named ACL after an edit or merge (`sed -i` replaces the file; edit in place).
Symptom: `not readable by the checks (owner/mode)` recurs after chmod adds other-read.
Do: compare `getfacl` with a readable worker-owned sibling and restore the gate user's named entry with `setfacl`.

### Smoke can pass every test and exceed the wall-clock budget (last helped 2026-12-26)
When: a smoke repair receipt reports passing tests and a nonzero exit.
Symptom: `Smoke suite exceeded its 45s budget`.
Do: rerun isolated smoke with `--durations=0`. Check repeated fixture setup and fake server shutdown polling as well as slow calls.

### Manager context must use the thread snapshot (last helped 2026-12-20)
When: a manager turn needs settings or availability that can change between messages.
Symptom: an unchanged resumed prompt gains an extra field and `test_context_updates_survive_restart_and_clear_removed_constraints` fails.
Do: add the field in Chat.prompt in `ai_manager/chat.py` before computing updates, so the same snapshot is sent and persisted.

### Browser fixtures inherit the machine role (last helped 2026-12-24)
When: a disposable browser server copies the application check's environment.
Symptom: the harness picker has unexpected `Admin` and `Browser` options under Main.
Do: set `AI_MANAGER_MACHINE_ROLE` explicitly in the subprocess, empty for the shared fixture and `main` for Main-only coverage.

### Doctor fixtures can pick up installed worker isolation (last helped 2026-12-20)
When: a doctor test supplies a temporary home and repo while running as a service user with worker isolation installed.
Symptom: `test_all_good` or `test_cli_does_not_prepare_data` fails on the launcher match or isolation probe.
Do: pass a disposable `isolation_config` to `Doctor` and test installed launchers and probes with controlled fixtures.

### Claude tool flags can move in the argument list (last helped 2026-12-19)
When: Claude CLI flags are reordered in `ai_manager/claude_host.py`.
Symptom: `test_claude_runs_a_browser_thread_with_no_built_in_tools_or_secrets` reads an empty allowlist.
Do: read `--allowedTools` values up to the next flag and assert the complete allowlist.

### Fresh SQLite tables are pinned by name (last helped 2026-12-19)
When: you add or remove a table in `ai_manager/db.py`.
Symptom: smoke fails at `test_fresh_schema_contains_only_current_storage` with extra or missing tables.
Do: update the exact expected table set in `tests/test_minimal_flow.py`.

### Manager tool text is pinned by digest (last helped 2026-12-08)
When: you edit `MANAGER_TOOL` in `ai_manager/orchestration.py` (description or schema).
Symptom: `tests/test_harness.py::test_default_harnesses_are_byte_for_byte_todays_prompts_and_tools` fails on `digest(...) == TOOL_BEFORE`.
Do: tell the manager through data it already gets (`result_notice`, manager context); change the tool and `TOOL_BEFORE` together only if it must change.

### A deploy repair round after a parallel task touched the same file (last helped 2026-12-21)
When: a deploy repair round arrives and main's last commit is "Merge task; preserve user files and save AI versions".
Symptom: the full suite fails (receipt names no test) because main kept the other task's file and saved yours as `<name> (AI version).<ext>`.
Do: `git log -1 --format=%B <base>` lists the copies; merge each into the real file (keep both tasks' tests) and delete the copy.

### Fixed sleep after core.launch hides a not-yet-started worker (last helped 2026-12-20)
When: a test launches a runner and uses a fixed sleep before acting on mid-turn state.
Symptom: `KeyError: None` reading fake native history, empty `native_thread` or missing `continuation`.
Do: wait for the persisted thread and turn IDs to match the fake history, as in `running_turn` in `tests/test_chat_reliability.py`.

### New harness-menu control breaks pinned labels and tab order (last helped 2026-12-20)
When: you add a label, switch or focusable control to `#harness-menu` (`ai_manager/static/index.html`).
Symptom: `tests/test_harness_browser.py` fails on the label list or Shift+Tab order; `tests/test_autopilot_browser.py` on the group's height.
Do: update the label list, focus steps and height bound in the same commit; run both files.

### Browser test reads a wall-clock label after a round trip (last helped 2026-12-06)
When: a Playwright test asserts a text driven by the browser clock or timers (the recording clock `00:00` in `tests/test_audio_continuity.py`).
Symptom: deploy full suite fails once with `assert '00:01' == '00:00'` on a loaded host.
Do: freeze the page clock (override its now function) before starting, as `test_starting_microphone_shows_starting_text` does.
