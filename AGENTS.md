## About this project
Bot Boss (ai_manager): a FastAPI + SQLite web app where an owner chats with an AI manager that queues worker jobs per project.
Core: `core.py` (queue, workers, gate, repair rounds), `chat.py`/`orchestration.py` (manager), `pipeline.py` (merge, deploy), `harness.py` (prompts; Main-only Admin and Browser harnesses, `browser_agent.py`; `risk.py` cards, one-way Admin→Browser handoff).
Workers run in git worktrees; the app runs the checks, merges and deploys. Rules in `RULES.md`; design in `README.md` and `docs/`.
Cross-user instances use root-installed code-view adapters. Their Codex bind is optional, and queued assignments route to their saved provider even when the manager's provider is unavailable.
Main uses a local worker socket with NoNewPrivileges and a separate root-owned emergency runtime.
Privileged Administration has a global Manual pair or Automatic pool, pinned per host repair with a selection rationale and attempt records.
Main watches host-helper version mismatches and failed approved actions, delivering private manager notices from durable incident state (`host_incidents.py`).
Chat compaction defaults to the scoped manager pair and can override it with an exact model and effort. Background calls start only their selected provider.
Wikilinko serves owner chat knowledge notes with read-only seeds by default and separately opt-in Markdown publication with SQLite history (`wikilinko.py`, `wiki_files.py`).
UI is plain JS/CSS under `ai_manager/static/`; `tests/` holds pytest suites plus Playwright browser tests.
Memory: lessons below (`ai_manager/lessons.py` keeps them small, old ones go to `AGENTS-archive.md`).

## Known pitfalls

### Browser fixtures inherit the machine role (last helped 2026-12-20)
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

### A deploy repair round after a parallel task touched the same file (last helped 2026-12-13)
When: a deploy repair round arrives and main's last commit is "Merge task; preserve user files and save AI versions".
Symptom: the full suite fails (receipt names no test) because main kept the other task's file and saved yours as `<name> (AI version).<ext>`.
Do: `git log -1 --format=%B <base>` lists the copies; merge each into the real file (keep both tasks' tests) and delete the copy.

### Composer CSS breaks the recording row far from the change (last helped 2026-12-06)
When: you position something in `.composer-footer` / `.composer-input` in `ai_manager/static/style.css`.
Symptom: `tests/test_audio_continuity.py` fails (`.composer-input` intercepts pointer events); `.composer-audio .audio-panel` is absolute against `.composer`.
Do: lay the element out in flow (see `#send-parallel`); never make a composer ancestor positioned.

### Fixed sleep after core.launch hides a not-yet-started worker (last helped 2026-12-20)
When: a test launches a runner and uses a fixed sleep before acting on mid-turn state.
Symptom: `KeyError: None` reading fake native history, empty `native_thread` or missing `continuation`.
Do: wait for the persisted thread and turn IDs to match the fake history, as in `running_turn` in `tests/test_chat_reliability.py`.

### New harness-menu control breaks pinned labels and tab order (last helped 2026-11-30)
When: you add a label, switch or focusable control to `#harness-menu` (`ai_manager/static/index.html`).
Symptom: `tests/test_harness_browser.py` fails on the label list or Shift+Tab order; `tests/test_autopilot_browser.py` on the group's height.
Do: update the label list, focus steps and height bound in the same commit; run both files.

### Editing an old test file makes it a targeted gate suite (last helped 2026-12-01)
When: you touch a large existing test file (e.g. `tests/test_core.py`) to adjust one test.
Symptom: self-check fails on an unrelated old test (`'NoneType' object is not subscriptable` after `git merge`); the gate runs with a throwaway HOME.
Do: give git calls `-c user.name=... -c user.email=...`; with the default autonomy "Finish request", failure tests set `harness_selection:<project>` to `{"autonomy": "ask"}`.

### Machine-list tests need Main role and a temp shared file (last helped 2026-12-02)
When: a test edits or syncs the machine list (`PUT /api/machines`, `save_main`, `sync_main`) or reads `/api/machines` as Main.
Symptom: 403 `Add machines on Main`, or the test rewrites/commits the real `ai_manager/machines.json`.
Do: set `AI_MANAGER_MACHINE_ROLE=main` and point `AI_MANAGER_MACHINES_FILE` at a temp file (`shared` fixture in `tests/test_machines_shared.py`).

### A commit made by the running app fails the deploy health check (last helped 2026-12-06)
When: app code at runtime commits in its own checkout (like `commit_shared` from `sync_main` in `ai_manager/machines.py`).
Symptom: deploy rolls back with `service runs X, expected Y` (X is the app's own commit, `release_commit` = HEAD at startup).
Do: never commit within minutes of startup (`COMMIT_GRACE` in `ai_manager/machines.py`); tests expecting a sync commit set `STARTED` there back, tests expecting none set it to now (a full suite outlasts the grace).

### Browser test reads a wall-clock label after a round trip (last helped 2026-12-06)
When: a Playwright test asserts a text driven by the browser clock or timers (the recording clock `00:00` in `tests/test_audio_continuity.py`).
Symptom: deploy full suite fails once with `assert '00:01' == '00:00'` on a loaded host.
Do: freeze the page clock (override its now function) before starting, as `test_starting_microphone_shows_starting_text` does.
