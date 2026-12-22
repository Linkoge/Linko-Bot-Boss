# Worker execution on a hardened Main host

The web service keeps `NoNewPrivileges=yes`. The ordinary worker keeps its existing
Linux account, project ACLs, provider home, and environment scrubbing. A systemd
system socket at `/run/linko-worker/launcher.sock` replaces sudo in the worker
launch path when installed. The root-owned directory is mode 0755. The Unix
socket is mode 0600 and belongs to the web service account.

Systemd starts a separate socket service instance for each connection. The
instance and all of its children run with the worker UID and GID and
`NoNewPrivileges=yes`. The service checks the kernel-reported peer UID against
the service UID in `/etc/linko/worker.json` before reading the request. Only the
registered Codex stdio App Server, Claude stream turn, tagged signal, and fixed
isolation probe are accepted. A request carries the three stdio descriptors.
The launcher uses the existing installed worker programs and clean environment.
Closing the client connection stops its child. Systemd clears the instance
cgroup on exit. The socket protocol has no TCP listener.

The socket path accepts no credential hand-off arguments. Claude uses its own
worker login on this path. The existing sudo worker transport remains available
on other installations. When this service has `NoNewPrivileges` and only that
transport is available, it reports the launch configuration error.

A worker with a recorded model starts that provider even after Settings change.
New assignments use the effective global or project worker selection. Recovery
uses the same startup and account checks as the first attempt. There is no
manager-side cross-provider network or credential probe. The worker's connection
and launch errors remain in task history.

## Host repair

The host repair timer and its privileges are independent of ordinary workers.
Privileged Codex emits its final answer through the already-open JSONL stream.
It no longer opens a result pathname in the application-owned spool. Receipts
and logs stay owned by the application account. Recovery can read an old result
under the spool identity if it is a regular file, and a completed attempt whose
result is unreadable requires review before retrying. Provider login failures
are evaluated before legacy output retrieval.

Privileged repair uses the pinned standalone Codex executable at
`/usr/local/lib/linko/host-codex/codex`. Its SHA-256 and an explicit enable flag
live in root-owned mode 0600 `/etc/linko/host-repair.json`. The launcher checks
ownership and write permissions on every path component, checks the binary
digest, and starts in `/var/lib/linko-host-repair/work` with a restricted
environment. Codex uses the runtime's own home and disables hooks and plugins.
The root launcher keeps app configuration for spool and request context. It
never takes its privileged executable, PATH, working directory, or credential
home from that configuration. App access to the spool continues to be a trust
assumption. Repository commands and Git run under the application user's
identity when the agent follows the repair instructions.

The privileged runtime fails closed if disabled or unverified. Install the
official standalone Codex asset for the host architecture after verifying its
published digest. Set the runtime JSON to `{"enabled": false, "codex_sha256":
"<sha256 of installed executable>"}`. Create the root-owned `0700` runtime
home and its `work`, `.codex`, and `tmp` directories. Run the installed
launcher with the `runtime-check` command as root to validate the trust path
without logging in or making a model request. Privileged authentication and
enabling execution require owner approval. Keep the original launcher backup
and restore it only with privileged authentication disabled.

Claude remains available for the manager, ordinary workers, and unprivileged
repair. Privileged Claude would need a separate permissions design because
the Claude CLI rejects bypass permissions when run as root.

## Activation and rollback

Activation and authentication require a separate owner approval. Before
activation, verify the service and worker account names against
`/etc/linko/worker.json`. Confirm that the worker has no privileged groups.
Review pending assignments and host receipts. Hold the queued host-repair
assignment through the app until its owner reviews whether it is still needed.
Take the normal Bot Boss release and SQLite backups, plus copies and hashes of
the installed worker and repair launchers, repair configuration, and systemd
units. Keep the existing package versions for rollback.

Render the unit templates with the existing service and worker account names.
Install the rendered files as root-owned 0644 files in `/etc/systemd/system`,
and install `scripts/worker_socket.py` as a root-owned 0755 file at
`/usr/local/lib/linko/worker-socket.py`. Run `systemd-analyze verify` before
enabling `linko-worker-launch.socket`. Retain the existing worker script and ACLs.
Deploy the app through its normal test, backup, restart, and release health
checks. Refresh both repair launcher copies separately through the documented
repair installation procedure, preserving the installed options and checking
their hashes against the deployed source. Use the existing service unit
settings throughout.

After approved authentication, check account and model availability under each
execution identity. Verify the socket owner and mode, effective process IDs
and `NoNewPrivs`, a denied caller, the isolation probe, and a harmless PONG from
both Coding and Zero worker. Send one new read-only host request and inspect its
receipt after the app restarts. Avoid replaying old host requests. Confirm
normal dispatch and both providers with the configured accounts or the local
provider mocks.

For rollback, hold the affected queued tasks and let active tests finish.
Stop and disable only `linko-worker-launch.socket` and stop its remaining
connection instances. Restore the backed-up units and launcher files and
reload systemd. Follow the normal release rollback and verify the service's
running commit. Keep task and receipt history. Restore a SQLite backup only
if the deployment rollback requires it, after preserving current writes.
The earlier release still has the documented sudo versus `NoNewPrivileges`
conflict on this host.

## Authentication plan

Provision fresh sessions interactively only after approval. The worker uses
the `linko-worker` home. The privileged host agent uses a separate provider
identity in its approved host-agent home. The manager retains its existing
session. Check login status and model availability for each identity separately.
Do not stage or copy Main credentials. The worker account's own provider state
belongs to that isolated account.

Codex is included in ChatGPT plans that include Free. A separate paid subscription
is not inherently required for separate logins. Different accounts have their
own entitlements and limits. Confirm access to the selected models and adequate
quota before paying for anything. If using a Business workspace, check the seat
and role entitlements for each identity. The app requires a ChatGPT account for
ordinary Codex workers. API-key usage is billed separately and is outside this
plan.

[OpenAI Codex plan and usage details](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)

## Provider routing audit

| Entry point | Resolution and dispatch |
| --- | --- |
| Manager chat | Project or global manager pair through `Chat._run` into the selected App Server. Admin and Browser retain the Opus requirement because they depend on the Claude bridge's restricted tools and environment. Manager account and model catalog maintenance can query both providers independently. |
| Chat memory and Office | Manual and automatic compaction, Office memory updates and the settings effective pair use the same resolver. Compaction inherits a configured instance default, with scoped manager inheritance for legacy settings and the newest installed release of an explicitly selected tier for overrides. Office titles use the scoped manager pair. |
| Other background calls | Project brief review starts the scoped manager provider and exposes its scoped source tool. Autopilot uses the manager model for its decisions and the project’s worker settings for delegation. Private host incident notices use the global manager pair. |
| Coding | Automatic delegation resolves a tier or versioned ID to the newest installed release and records the exact pair in `task.model_selected`. `Core.work` starts that provider under isolation, then sends the recorded model and effort. |
| Zero worker | Same assignment, launcher and dispatch. The harness changes the prompt and tools. |
| Visual | Same assignment and launcher on Main. The existing built-in Full-control VM case can use the owner’s display and identity. |
| Office, Humanizer and custom worker harnesses | Same worker route. File-delivery harnesses change the delivery stage. Claude Haiku can be upgraded within Claude for untrusted tasks. |
| Host administration | The app resolves the global Privileged Administration tier and pins the exact pair and its selection rationale on acceptance. An unavailable Automatic pool fails before submission. The unattended repair timer uses its independently configured default. |
| Interrupted work | Workers re-enter their recorded route. Manager reconciliation uses the provider that owns the retained thread and resumes with the recorded model and harness. Host recovery reads the retained receipt and attempt stream under the spool identity. |
| Automatic retries | Native worker interruptions follow autonomy and retry limits. Other transient worker connection failures back off within a 24-hour window. Subscription exhaustion honors a known reset or waits one hour. Throttling honors Retry-After or waits five minutes. Manager and worker waits survive restart. |
| Provider fallback | App model calls retain their selected provider. Legacy same-user repairs may switch providers once on subscription exhaustion. Pinned and trusted-root repairs recover a verifiable completed result and send uncertain side effects to review. The trusted root runtime uses Codex. |
| Existing tasks | The recorded selection or an older execution's model takes precedence over current Settings. Legacy tasks with neither resolve from the current scope. |

Codex startup checks its own ChatGPT account via the stdio App Server. Claude's
bridge handles its own stream and login errors. The Claude usage endpoint is
Anthropic-specific and is used by Claude account usage, outside the worker
recovery gate. Provider network access follows the provider CLI in its assigned
identity. The worker socket introduces no provider domain or network rule.

## Atlas incident evidence

The incident report identified host job `0b089cfba19994155e4fe946b5df34ea` on Sol High, a usage-limit failure
at attempt 5, and an earlier launcher status about 20 minutes stale. The assignment workspace and
repository history contain no incident database snapshot, manager transcript, worker usage export or host
attempt log for that ID. Those facts consequently come from the supplied incident report.

- Manager recovery always retained the execution and passed its owner input again with a recovery
  instruction. The code records the sent payload in `model.context`; its `recovery.scheduled` and
  `recovery.resuming` events join through the execution ID. Repeated payloads establish retry activity
  when those records are available. The prompt records cannot establish provider acceptance, token counts
  or whether those retries shared the host login.
- Workers can correlate `task.model_selected`, the execution's `usage`, native turn events and
  `worker.retry_scheduled`. A workspace, a repair round or a model name alone cannot identify who
  consumed account allowance. The unrelated Visual sample in the harness audit mixes cached inputs and
  fixture work and cannot be apportioned to Atlas.
- Host receipts record provider, selection, attempts and outcomes. The old launcher did not capture
  per-attempt token totals in the receipt. Five attempts establish retry volume in the supplied report
  and leave the number of accepted inference requests and the cost of each unknown. The old heartbeat
  was written before a synchronous tick. A stale timestamp could occur during a live, long provider
  operation, so it cannot establish that the launcher was dead.
- Provider allowance accounting, reset at the time of the incident, and which manager, worker or host
  runs shared an account remain unknown. The new numeric usage records and separate liveness and
  progress timestamps apply to future launcher runs.
