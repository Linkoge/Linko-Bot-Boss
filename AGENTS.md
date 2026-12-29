## About this project
Bot Boss (`ai_manager/`): a FastAPI + SQLite web app where an owner chats with an AI manager that queues worker jobs, one queue per project.
Core: `core.py` (queue, workers, checks, repair rounds), `chat.py`/`orchestration.py` (manager), `pipeline.py` (merge, deploy), `harness.py` (prompts, harnesses), `scripts/` (root services).
Flow: a worker commits in its own Git worktree; the app runs the checks, merges to main and deploys; workers never do. Lessons upkeep: `lessons.py`.
Rules: `RULES.md`. How things work: `README.md`; map: `docs/ARCHITECTURE.md`; also `docs/` for install, security, recovery and autopilot.
UI: plain JS/CSS in `ai_manager/static/`. Tests: `tests/` (pytest, plus Playwright `*_browser.py`).

## Known pitfalls

### Browser fixtures inherit the machine role (last helped 2026-12-27)
When: a disposable browser server copies the application check's environment.
Symptom: the harness picker has unexpected `Admin` and `Browser` options under Main.
Do: set `AI_MANAGER_MACHINE_ROLE` explicitly in the subprocess, empty for the shared fixture and `main` for Main-only coverage.

### Tests can pick up the installed worker isolation (last helped 2026-12-28)
When: a test fails only in the deploy suite: it runs as the service user, where `ai_manager/isolation.py` detects the real installation (Doctor, and every `FakeServer` task run); a worker's own run has none.
Symptom: `test_all_good` or `test_cli_does_not_prepare_data` fails on the launcher match, or a fake task ends `failed` with a `setfacl` or lock file error.
Do: pass a disposable `isolation_config` to `Doctor`; reproduce task runs with its detect function patched to return an `Isolation` for another existing user (`tests/test_worker_isolation.py`).

### Tables and static files are pinned by name (last helped 2026-12-29)
When: you add or remove a table in `ai_manager/db.py`, or add, remove or share a `.js` or `.css` file in `ai_manager/static/`.
Symptom: `test_fresh_schema_contains_only_current_storage` fails in smoke, or `test_manifest_assets_and_cache_boundaries` only in the full suite.
Do: update the exact table set in `tests/test_minimal_flow.py`; load each file once and name a deliberately shared one in `tests/test_pwa.py`.

### Manager tool text is pinned by digest (last helped 2026-12-27)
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

### Test fakes pin internal signatures outside the targeted files (last helped 2026-12-27)
When: you change the parameters of a module function that tests monkeypatch (such as `suite` or `execute` in `ai_manager/core.py`).
Symptom: turn checks pass, then the full suite fails with `positional arguments but`.
Do: grep all of `tests/` for `setattr(<module>, '<name>'` (either quote style) and run those files too.

### app.js also runs without its companion scripts (last helped 2026-12-26)
When: `ai_manager/static/app.js` calls a function defined in another static script.
Symptom: `test_provider_usage_display_and_send_independence` fails with `CalledProcessError` from `node -e`; browser tests pass.
Do: guard the call with `typeof name==='function'` and run the non-browser tests that start `node`.

### A test server with the Main role probes the real tailnet (last helped 2026-12-28)
When: a disposable server runs with `AI_MANAGER_MACHINE_ROLE=main`.
Symptom: the machine list gains this host's real peers, e.g. `Actual value: Ma` where a one-letter label was expected.
Do: put a fake `tailscale` first on its `PATH`, as `tests/test_machine_back_browser.py` does.

### Screenshots registered from another folder are lost (last helped 2026-12-28)
When: you run `visual.py evidence add` after a `cd` out of the workspace.
Symptom: the `visual` check fails with `there is no image in .linko-work/evidence/` although the command listed the files.
Do: run it from the workspace root with absolute image paths, then check `ls .linko-work/evidence`.

### Deploy-install tests need an owned checkout (last helped 2026-12-29)
When: a worker runs `tests/test_self_update.py` or `tests/test_version_browser.py` in its own worktree.
Symptom: `This user does not own the checkout; install deploy as its owner`, or a wait on `deploy_installed===true` times out.
Do: copy the tracked files into a fresh `mktemp -d` Git repo and run those files there; do not change the tests.

### Eleventh sign-in of a shared browser server is refused (last helped 2026-12-30)
When: you add tests to a browser file whose module-scoped server is signed in to once per test; parallel runs (`-n`) hide it.
Symptom: the later tests end as `ERROR` in the fixture with `Page.wait_for_function: Timeout 10000ms exceeded` after the login.
Do: delete the disposable server's `login_attempts` rows before each sign-in, as `tests/test_connections_browser.py` does; run the file without `-n`.
