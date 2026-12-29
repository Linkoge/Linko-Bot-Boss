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

A worker starts the provider of its recorded model. New assignments use the effective
global or project worker selection. When the owner changes that provider, or asks in chat
to move one task, the request is saved in `tasks.move` in the same transaction as the
setting or chat step. `dispatch_route` in `model_settings.py` applies it when the task's
next run starts: it starts the new provider, then in one transaction records the new pair
in `task.model_selected`, clears the request and drops the other provider's native thread.
A restart before that transaction finds the request, and a restart after it finds the new
pair. The `handoff` note is derived from events until the new provider's first turn has
started. A provider that is not ready leaves the request and the old pair in place, and the
task stops with the reason until it is continued. Recovery
uses the same startup and account checks as the first attempt. There is no
manager-side cross-provider network or credential probe. The worker's connection
and launch errors remain in task history.

## Host repair

The host repair timer and its privileges are independent of ordinary workers.
The provider is the worker provider: pinned at acceptance for app requests, and read
from `DATA/repair/worker-provider.json` for watchdog and terminal requests. There is no
fallback to the other provider. Root provider processes emit their final answer through
the already-open JSONL stream and never open a result pathname in the application-owned
spool. Receipts and logs stay owned by the application account. Recovery can read an old
result under the spool identity if it is a regular file, and a completed attempt whose
result is unreadable requires review before retrying. Provider login failures
are evaluated before legacy output retrieval.

Privileged repair uses a pinned executable per provider, `/usr/local/lib/linko/host-codex/codex`
and `/usr/local/lib/linko/host-claude/claude`. Their SHA-256 digests and an explicit enable flag
live in root-owned mode 0600 `/etc/linko/host-repair.json`. Each provider is validated on its
own, so either can be installed alone and a Codex-only file from an earlier release stays valid.
The launcher checks ownership and write permissions on every path component, checks the binary
digest, and starts in `/var/lib/linko-host-repair/work` with a fixed environment and the
provider's own root-only login directory. The root launcher keeps app configuration for spool
and request context. It never takes its privileged executable, PATH, working directory, or
credential home from that configuration, and it refuses receipt values that are not plain
model, effort or session identifiers. That working directory is trusted input (a root CLI reads
instruction and project files from it), so it must be a real `root:root` 0700 directory. Before each
launcher tick and each launch, an entry that fails this (a job ran a recursive `chown` in it, say) is
moved unread to `work.untrusted-NANOSECONDS` beside it and an empty one is created; nothing is
replaced when a parent is untrusted. Files a job hands to another user go to `DATA/repair/files`
(`LINKO_REPAIR_FILES`), which belongs to the service user. App access to the spool continues to be a trust
assumption. Repository commands and Git run under the application user's
identity when the agent follows the repair instructions.

Codex runs with hooks and plugins disabled. The Claude CLI rejects bypass permissions as root,
so root Claude runs in `dontAsk` mode with `--tools` and `--allowedTools` set to the same fixed
list, plus `--safe-mode`, empty `--setting-sources`, `--strict-mcp-config` and
`--disable-slash-commands`. Its environment disables self-updates, memory files and background
commands. The CLI still denies writes to protected paths (`.git`, `.claude`, shell startup files) and removal of
critical directories; the agent reports such a denial instead of working around it. Administrator
policy in `/etc/claude-code` still applies and is trusted because only root can write it.

A runtime that is disabled, unverified, unsigned-in or missing fails closed with its reason. The
launcher publishes the state of both providers in `DATA/repair/heartbeat.json` on every tick. The
digest itself is checked at launch and by `runtime-check`, which makes no model request.
Installation, sign-in, the live check, rollback and the temporary Codex bootstrap for an outdated
launcher are in [INSTALL.md](INSTALL.md#root-host-agent-runtimes). Privileged authentication and
enabling execution require owner approval. On Main, Codex must stay signed in until the Claude run
has passed.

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
| Chat memory and Office | Manual and automatic compaction, Office memory updates and the settings effective pair use the same resolver. Compaction defaults to the smallest tier of the configured instance provider, or of the scoped manager's provider for legacy settings, at low effort. An explicitly selected tier overrides it. Both use the newest installed release. The Wiki update uses the top worker tier of the same provider. Office titles use the scoped manager pair. |
| Other background calls | Project brief review starts the scoped manager provider and exposes its scoped source tool. Autopilot uses the manager model for its decisions and the project’s worker settings for delegation. Private host incident notices use the global manager pair. |
| Coding | Automatic delegation resolves a tier or versioned ID to the newest installed release and records the exact pair in `task.model_selected`. `Core.work` starts that provider under isolation, then sends the recorded model and effort. |
| Zero worker | Same assignment, launcher and dispatch. The harness changes the prompt and tools. |
| Visual | Same assignment and launcher on Main. The existing built-in Full-control VM case can use the owner’s display and identity. |
| Office, Humanizer and custom worker harnesses | Same worker route. File-delivery harnesses change the delivery stage. Claude Haiku can be upgraded within Claude for untrusted tasks. |
| Moved tasks | An owner's settings change or chat request, applied at the next run by `dispatch_route` on the comparable tier of the new provider. A running turn finishes first. Workspace, branch, instructions and repair rounds stay. |
| Host administration | The project's effective worker provider. The manager passes tier or model, effort and rationale; the app pins the resolved pair on acceptance and refuses an unavailable provider, runtime or launcher before submission. Watchdog and terminal requests use the global worker provider from its durable copy. |
| Interrupted work | Workers re-enter their recorded route. Manager reconciliation uses the provider that owns the retained thread and resumes with the recorded model and harness. Host recovery reads the retained receipt and attempt stream under the spool identity. |
| Automatic retries | Native worker interruptions follow autonomy and retry limits. Other transient worker connection failures back off within a 24-hour window. Subscription exhaustion honors a known reset or waits one hour. Throttling honors Retry-After or waits five minutes. Manager and worker waits survive restart. A worker's limit wait ends when the owner moves its task to the other provider. |
| Provider fallback | None. A limit or an unready provider never switches a task; only the owner does. App model calls and host repairs retain their provider, including at a usage limit. Pinned and trusted-root repairs recover a verifiable completed result and send uncertain side effects to review. The only exception is the owner-typed launcher update bootstrap, which is reported as such. |
| Existing tasks | The recorded selection or an older execution's model is used until the owner changes the worker provider or moves the task. Legacy tasks with neither resolve from the current scope. |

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
