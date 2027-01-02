# Usage accounting

Each Bot Boss installation has its own usage source. On startup and every 15 minutes an unrestricted Main collects its own
source, every machine on its machine list, every instance registered on any of them ([automatic
collection](#automatic-collection)) and any configured SSH sources. Every other installation maintains its own data and price
list on the same schedule. This runs in a bounded background process independent of the project queues. All dates and times
are Asia/Tbilisi. The owner-only local API is available on every installation.

**Statistics begin on 27 December 2026 at 00:00.** The one constant is `START_DAY` in `ai_manager/usage_base.py`. Earlier
and undated usage is never counted, exported, cached or published. Main also discards it when an installation that is not
yet updated sends it. Chats, tasks, executions and events stay as they are; accounting ignores their older token counts.
A growing token counter that crosses the start counts only what was reported after it, and a run counts only the
minutes after it.

## Usage dashboard

Open **Account usage → Usage dashboard** on any installation. It opens over the app in the same window (`usage-page.js` shows
`/usage` in a frame that only the app itself may use), so an installed phone app shows no browser bar. The X in the corner, the
phone's Back and Escape return to Bot Boss exactly as it was left. Opened by its address, the X leads to the app. Account usage
continues to show provider subscription limits.

From top to bottom:

1. **More**, closed at first. What is chosen in it applies to every chart and list. While something differs from the default,
   More names it, also when it is closed.
   - **Show**: Dollars (default) or Tokens. Prices are whole dollars, summed exactly and rounded only for display.
   - **Provider**: All (default), OpenAI or Anthropic. Usage whose provider is unknown counts only under All. It is never
     guessed, and a note says how much is left out.
   - **Cumulative**: the chart over time adds up over the period and ends at its total. Usage without a known time then counts
     at the end of its day.
   - The date slider, a custom range and [since weekly reset](#weekly-allowance).
2. **Day, Week, Month, Year, All time**: the last 1, 7, 30 or 365 Tbilisi calendar days including today, or everything. Day is
   drawn by the hour. Notes that explain incomplete figures appear below.
3. **Everything**, headed Price or Tokens: all machines and instances over time, with the total of the period at the right.
   As many dates as fit stand below. The month is named once at the left and again where a new one begins.
4. **Machines**: one bar per machine, only for its own Bot Boss. Instances hosted on it are never in it.
5. **Instances**: one bar per instance, and last, in another colour, **Everything else**: the sum of all bars of the Machines
   chart. The bars of this chart therefore add up to the total of Everything. See [what is counted](#what-is-counted-and-why).
6. **Projects, Models, Agents**: a ranked list, largest first. 15 are shown and **Show more** opens the rest. Projects have
   their current names, with the installation when two are named alike, and the deleted projects of an installation are one
   line. Agents use the recorded worker type, with Manager as its own row. Usage without any price says "unknown".
7. **Technical details**, closed at first: every installation with its state, historical gaps, unknown, assumed and
   approximate prices with their [range](#one-figure), the archive, price checks and history, and the version. If part of a
   price is unknown, the known amount is shown above and explained here.

Select a bar to filter the rest of the page to that machine or instance, and **Everything else** to filter to all machines.
Both bar charts keep all their bars. Select it again, or **Show all**, to go back. Rows of the list filter the whole page in the
same way. An installation without data keeps its name and says "no data yet" or its [state](#installations), never $0. One
whose figures may be behind is named below its chart. Bars stay in the order in which the installations joined; those that do
not fit beside each other go to another row.

An installation that is not Main reads only its own data and has the same page without the two bar charts.

Focus the chart over time and use the arrow keys, Home and End, or touch it, to read one part of it.

**Custom range.** Type `From` and `To` as `DD/MM/YYYY HH:MM` in Tbilisi time and select **Apply**. `From` is included and
`To` is not. Both boxes start with the current Tbilisi time, whatever the browser's zone, and also take digits without
separators. The range filters the whole page and combines with the other filters. A period button or the slider leaves it. A
short note says when whole days had to be counted, how many tokens are left out because their time of day is unknown, and
when the range begins before the statistics. The chart uses buckets of 1, 5, 15 or 60 minutes, or a day.

**Since weekly reset** opens OpenAI and Claude side by side, each from its own weekly reset: used percentage with the age of the
reading, window start and next reset, recorded tokens and API value, and the estimated full week. Reasons are shown when an
estimate is rough or unavailable. The rest of the page keeps its range. Choosing any range, or the button again, closes it.

An open page reads new figures every five minutes while it is visible. Every choice, and text being typed, stays as it is. A
failed load or refresh says so at the top and offers **Try again**.

## What is counted, and why

An **installation** is one Bot Boss with its own database. Each records only its own usage, so a machine's figures never
contain those of the instances on it, and nothing has to be subtracted. Main collects every installation and puts each in
exactly one of two groups (`group` in the API):

| Group | Holds | Shown as |
| --- | --- | --- |
| `instances` | Every registered instance, and every installation that Main ever knew as one. | Its own bar in Instances. |
| `machines` | Everything else: Main, each machine's own Bot Boss, and any installation nothing identifies as an instance. | Its own bar in Machines, and together **Everything else**. |

- **The rule is in one place:** `instance_name()` in `ai_manager/usage_fleet.py`, on Main. The page only follows it.
- **Everything else is what remains**, never a list of names. A new or unknown installation therefore cannot be dropped: it
  counts there until Main knows it as an instance.
- **An instance stays an instance.** Where it runs will change, from the Coding machine to VMs of its own, but the comparison
  between instances and everything else must not. Main saves its name as an instance (`instance`) with its durable identity, so
  it keeps its slot, history and bar on any machine, also as the own Bot Boss of a VM.
- **Counted once:** two copies with the same identity are one installation, and only the one furthest ahead is read.

### Add a VM

1. Install Bot Boss on it and start it once.
2. Put it on Main's [machine list](../README.md#machines-switcher), and mark Main in the list the VM has (`"main": true`).
3. Within 15 minutes it has a bar in Machines. Until it can be collected, the bar says why.

### Add an instance

1. Register it on its machine with `python3 scripts/install_deploy.py --instance NAME`, or Add User, and start it once.
2. If it runs as another Linux user, grant [read access](#read-access-to-an-instance).
3. Within 15 minutes it has a bar in Instances. That machine must be on Main's machine list.

**An instance set up from scratch as the only Bot Boss of its own VM** has a new identity and no registration, so nothing tells
it from a machine. Add the VM's name on the machine list to `INSTANCE_MACHINES` in `ai_manager/usage_fleet.py` (empty by
default; upper and lower case do not matter). After the next collection that is saved with its identity, like for any other
instance: it stays one if the VM is renamed or the entry removed. So add only names that are meant to stay.

### Move an instance to its own VM

1. Check that Main has collected it at least once: its bar shows figures.
2. Stop it, and move its whole data directory. `manager.sqlite3` holds the durable identity and `usage/ledger-v3.sqlite3`
   belongs to it. Do not start with an empty database: that would be a new installation.
3. Start it on the VM, as the VM's own Bot Boss or registered there as an instance, and add the VM as above. The old copy must
   not run again. Two copies that both go on are `ambiguous`, and neither is counted further.
4. Remove the old registration, or it stays listed beside the moved one as an instance that cannot be read. Remove its SSH
   source from the usage configuration, if it has one.
5. After the next collection the same bar goes on with the same name and history. Technical details names the new machine, and
   the VM has no second bar in Machines.

### Check that nothing is missing

1. Under **All time** and **All** providers, the bars of Instances add up to the total of Everything, and the bars of Machines
   to **Everything else**. Small differences come from rounding.
2. Every entry of Main's machine list has a bar in Machines or, when an instance is its own Bot Boss, in Instances. Every
   registered instance has one in Instances.
3. Open **Technical details → Sources**. Each installation is listed with its machine, state and last reading, and the reason
   when it is not collected. That includes those beyond the limit of 32, which stay visible as `limit`, and machines whose
   address Main does not ask.
4. `partial` is true in the [API](#api-and-format) while figures may be missing.

## Minutes and days

The last 30 days can be filtered to the minute. Only minutes with activity are stored, per project, model, worker type and
context band. Older minutes are pruned automatically and their daily totals are kept forever. A daily total is always
the sum of its minutes plus usage whose time of day is unknown, each counted once.

- **Tokens** belong to the minute in which the provider reported them. A long job reports as it goes, so a turn across a
  chosen time is split at its reports, but a provider that reports late puts the tokens in that late minute. When a final
  total is smaller than the running one, the newest minutes give way first. When only the split between models or tiers
  changes, the minutes stay.
- **Usage reported only as a whole**, by an emergency repair or by a run of which just the stored total remains, is
  divided over the minutes of its requests, in their proportions. The repair launcher notes them in its receipt
  (`request_minutes`); otherwise they come from the [session log](#missing-details-and-lost-repairs). Without either, it
  belongs to the minute the run started. Tokens no request explains stay there too. Totals are the same either way. A day
  folded into the ledger is never divided anew, also when its log becomes readable later.
- **Elapsed time** is divided over the minutes the run covers. A short range therefore shows only the time spent in it. A
  run of unknown duration counts as one gap in its first minute.
- **Completed jobs and repairs** belong to the minute of their event.
- **Helper usage** (compaction, Wiki updates and other one-shot work) is counted in the minute of its reports, and a later
  report replaces the earlier one minute by minute. Helper usage recorded before minutes existed has only a day. It stays in
  whole-day totals, is left out of ranges that cover part of its day, and is returned as `unknown_time`.
- Everything else is rebuilt from the timestamps of retained records, so minutes exist from the first day of statistics.

Every installation keeps a small ledger at `DATA/usage/ledger-v3.sqlite3`: helper usage, and the finished days already
reduced from application records. A day is folded in after two further full days, once nothing that started on it still
runs. Later reads then only reduce recent records. Late facts, such as a replay or another repair round, are still judged
against the full history of their turn or task. The first run imports the counter file of an earlier version
(`usage/daily-v1.json`), drops its pre-start and undated rows and removes it. The installation keeps its identity.

## Automatic collection

Main asks each machine on its [machine list](../README.md#machines-switcher) over Tailscale. That machine's Bot Boss answers for
itself and for every instance in its registry (`DATA/deploy/installed.json`). Main reads the instances registered on itself
in the same way. Nothing is configured per installation. For a new one to appear:

1. **A machine** runs a current Bot Boss, is on Main's machine list, and its shared list marks this Main (`"main": true`).
2. **An instance** is registered on its machine (`python3 scripts/install_deploy.py --instance NAME`, or Add User) and has been
   started once, which gives it its identity. It then appears at the next collection.
3. **An instance of another Linux user** also needs [read access](#read-access-to-an-instance) for its machine's Bot Boss user.

**The request.** `GET /api/peer/usage` returns the list: kind, registered name, state, numeric identity, the end of the event
history and current project names. With `instance`, `checkpoint` and `days` it returns that installation's
[numeric export](#api-and-format), made by a separate process of at most 15 seconds. It has no login and answers only Main:
the caller's real Tailscale address must belong to the one entry marked `main` in the shared list. It refuses everyone else,
anything through Cloudflare and forged headers, and Main itself never answers it. Main always initiates, follows no
redirects, and checks every reply as untrusted input. Chats, files, paths, prompts and credentials are never sent. Failures
are sent as fixed codes. An older machine has no such page and is shown as `needs_update`; an older Main never asks.

**One installation, one slot.** An installation is recognised by the durable identity in its database, never by its name or
address. One that already has a slot, from SSH or from the archive, keeps the slot and its history. The others get a slot
and each new machine a number, from 1001 up. They are saved on Main and never reused.

- When an installation can be reached in several ways, only the copy whose history goes furthest is read. That follows one
  that moved to another machine, also when an old copy is left behind. SSH is preferred while it is up to date, and the
  machine takes over when SSH fails.
- Copies whose histories went separate ways are `ambiguous`: neither is counted further and the accepted figures stay. A newly
  found copy never blocks Main itself or an established installation that has a different identity.
- An SSH source added later for an installation that already has an automatic slot is collected under that slot.
- Up to 32 installations are collected, configured ones first, then those already enrolled. Any further one is listed as
  `limit` with a plain reason. An automatic source also stops, as `storage_full`, before Main's cache reaches its bound.
- One that is no longer registered, or whose machine left the list, becomes `archived` and keeps its figures, name, group and bar.

**Failures.** All machines are asked side by side, three requests per machine at a time, and no request starts later than 170
seconds into a collection. A machine or installation that is offline, too old, refusing, unreadable or malformed keeps its
last figures and gets a [state](#installations). While figures may be missing the response is `partial`; missing data is
never shown as zero.

**Groups.** Each installation is a machine or an instance, by [one rule](#what-is-counted-and-why). An SSH source that no machine has
identified yet is matched by its display name or SSH alias, or the last word of it (`usage-vm-kaxa` is `kaxa`), to a registered
instance or listed machine. Without a match it counts with the machines.

**Names.** Main keeps the last known project and installation names, for machines that are offline, only in its private
`DATA/usage/installations-v1.json`, with the name of each instance. A rename shows after the next collection, on Main's own projects at once. The names never
enter the usage cache, the numeric export or the archive. If the file is lost, slots are found again by identity. An instance
that is the own Bot Boss of a VM then needs its name in `INSTANCE_MACHINES`.

### Read access to an instance

An instance that runs as another Linux user is listed as `unreadable` until its machine's Bot Boss user can read its data.
Nothing in the application changes permissions. For Bot Boss user `BOSS` and instance data `DATA`, after the instance ran for
a minute, these read-only grants are enough:

```sh
sudo setfacl -m u:BOSS:rx,d:u:BOSS:r DATA DATA/usage
sudo setfacl -m u:BOSS:r DATA/manager.sqlite3 DATA/manager.sqlite3-wal DATA/manager.sqlite3-shm DATA/usage/ledger-v3.sqlite3
```

Every parent directory of `DATA` also needs traversal (`u:BOSS:x`), and `DATA/repair/requests`, if it exists, `u:BOSS:rx`
with its files `u:BOSS:r`. The [host adapter](INSTALL.md#6-optional-extra-instances) already grants its owner the database
and `DATA`, so only `DATA/usage` and its ledger remain. If the adapter's owner is `BOSS`, do not repeat the grants on `DATA`
and the database, because they would replace its wider ones. The default entry (`d:`) is needed because SQLite creates the
WAL files anew at every start; it also covers files created directly in these two folders later. With read access alone, an
instance that is stopped cannot be read (`closed`); its last figures stay.

## Install and configure

Run the script with the Bot Boss Python environment and the host's standard `timeout` utility. Start the upgraded
app once per installation to establish its identity. The script version is available with `--version`.

```sh
python scripts/usage_sync.py --data /path/to/instance-data export --start 2026-12-27 --end 2026-12-31
python scripts/usage_sync.py pull
python scripts/usage_sync.py refresh
python scripts/usage_sync.py combine --from 2026-12-27T10:00 --to 2026-12-27T18:30
python scripts/usage_sync.py extract --logs /path/to/.claude | python scripts/usage_sync.py --data DATA import
```

`export` reads this installation's daily totals with optional inclusive ISO dates. The existing
`python -m ai_manager.cli usage-summary` returns the same. `pull` runs one collection on Main. `refresh` maintains the
ledger and price list of an installation that collects from nobody. `combine` reads Main's cache without contacting
sources, the archive or providers. `extract` and `import` [complete missing details](#missing-details-and-lost-repairs). The script uses `AI_MANAGER_DATA` when `--data` is absent.

### Updating installations

Update Main first and the others in any order later. Keys, forced commands, SSH and usage configuration stay as they are.
Main asks for the current protocol. An installation that does not know it refuses, and is then asked for daily totals in
its own protocol. It is shown as `daily only, needs update` and ranges take its days whole. After its update, the next
collections fill in its minutes from 27 December 2026 without counting anything twice. Emergency repairs keep prompt
sizes, cache lifetimes, request minutes and the usage of failed and stopped runs once the
[installed launcher](../README.md#emergency-host-repair) is refreshed; until then `extract` can complete them.

Starting the updated application [corrects resumed sessions](#resumed-sessions) once. Its next collection run corrects
folded days, and Main then replaces its figures with the lower ones. Nothing has to be configured or repeated.

### Resumed sessions

Claude Code restores its counter when it resumes a session, so the `modelUsage` of a result covers the whole session so far.
A turn counts only the increase per model since the session's previous total. That keeps what appears in results alone, such
as Claude Code's own compaction. `claude_host.py` stores the earlier totals with the thread, so they survive a restart, and
reports the counter itself as `sessionUsage` beside the turn's usage. `usage_session.py` holds the one rule:

| Situation | The turn counts |
| --- | --- |
| First turn of a session | The whole result. |
| The result continues the previous total | The increase, per model. A model without an increase is left out. |
| The counter restarted, or the result covers one run only | The whole result. This is recognised by the run's own messages. |
| The counter went on from an earlier total that fits the messages exactly | The increase since that total. |
| A run before it used nothing, such as a refused login or a limit | As if that run had not been. |
| The start is uncertain: no previous total, or a run before it ended without a result | The increase or the result when it equals the run's own messages, otherwise those messages. |
| The increase holds less than the run's own messages | Those messages. |

Notices, task cost estimates, autonomy totals and the dashboard all read this figure. Each attempt of an emergency repair is
reduced in the same way when its receipt is read. Codex's `turn.completed` also reports the whole session, including runs
that were stopped.

Versions before this rule took the whole counter as the last turn's usage. The first start of the updated application
corrects the retained reports of every Claude session used since the statistics began, and the usage stored with their
executions. The next maintenance corrects days that are already folded into the ledger. `usage_correction.py` reads a whole
session at once, so it knows more than the host did at the time:

- After a run that was stopped, a turn counts the increase less what the stopped run's messages already count. Old reports
  hold too few output tokens per message, so the messages alone would lose most of the output. The messages still decide when
  they fit exactly, when the stopped run began before the statistics, or when the increase does not hold them. The same rule
  reads the attempts of a Claude emergency repair.
- Reports that `claude_host.py` already reduced are only raised, when the recorded session explains more than it knew.
- Reports without counts per model stay as they are: those of Codex, which are per turn, and those of old Claude hosts,
  whose sum serves as the previous total of a session with one model.

The original figures stay in each corrected report, and every correction starts from them. Both parts happen once and are
marked as done; a repetition changes nothing. A session that cannot be read keeps its reports and does not hold up the
others. The log names its ID and the type of the error. It is tried three times, once per start, and then stays as recorded
and listed under `skipped` in the setting `usage_sessions_corrected_v2`. A database that the first version of this correction
finished is corrected again, because that version lost usage after refused and stopped runs. A turn whose own usage cannot be
told from any report becomes a gap in `missing_usage`.

What stays inexact: a stopped run whose counter was not saved can make the next turn too low by at most what the stopped
run's messages count, and its own output is only what its messages told.

### Missing details and lost repairs

The price of a token can depend on the prompt size of its request and on the lifetime of a cache write. Every path records
both when the provider reports them. When they do not fit a total, every part that is still certain is kept.
Claude Code's own session logs (`projects/**/*.jsonl` in a Claude directory) hold both for each request, so they can
complete older usage and reports that lost them. Codex's logs (`sessions/**/*.jsonl` in a Codex directory) hold the counts of
each request of an emergency repair. Each installation does this in its regular run for the logs its own user can read:
`CLAUDE_CONFIG_DIR` or `~/.claude` and `CODEX_HOME` or `~/.codex`, or the directories in `AI_MANAGER_USAGE_LOGS`, separated
by `:`.

Logs of isolated workers and of root's emergency repairs belong to other users. Run this once per installation as an
administrator, with the installation's Python and data directory. The part after the pipe runs as the service user.

```sh
sudo PYTHON scripts/usage_sync.py extract --logs /var/lib/linko-worker/.claude --logs /var/lib/linko-host-repair/.claude \
    --logs /var/lib/linko-host-repair/.codex \
  | PYTHON scripts/usage_sync.py --data DATA import
```

`extract` prints session and message IDs, model names, times and token counts, never text or paths, and changes nothing.
`import` prints how much is still unknown, and how many repair attempts have no usage, before and after. Both steps can be
repeated without effect.

- Only sessions this installation started are used, and only turns that lack a detail. A request is matched by session,
  model and the time its turn ran. Lines that repeat a message count once, with the largest counts.
- Recorded token totals never change, except in the two cases below. What no log explains stays unknown.
- An emergency repair attempt without any usage takes the requests its own session logged between its launch and the next
  one's. An attempt that has usage never does. Folded days take them once.
- A manager turn that was stopped because its usage [could not be saved](../README.md#busy-database) takes what its session
  logged, from its start until the next turn of that session, beyond the saved reports. Both count the same requests, so
  the turn holds the larger of the two however often it is read. Until a log is read, the turn counts as missing usage.
  A day folded before its log was readable stays as recorded.
- Days already folded into the ledger are completed as long as they have minute detail. Main collects the changed days as
  usual. The recovered counts stay in the installation's own ledger, are never exported, and are dropped when their day is
  settled.
- The ledger keeps no session of a helper. Its requests are used an hour later at the earliest, and only when exactly one
  recorded helper row of that model and minute can hold them.
- Not recoverable: requests Claude Code does not log, such as its own compaction inside a session, and deleted logs.

The repair launcher itself reads the counts of a finished, failed or stopped Codex run from that run's own session log, for
at most 20 seconds, and marks them `session_log`. Without a readable log it keeps the total that Codex reported.

The optional `AI_MANAGER_USAGE_CONFIG` names an owner-managed JSON file on Main (or pass `--config` before the script mode).
It is needed only for the archive, model catalog, fixed numbers, and sources that Main can reach over SSH alone. An
example with two independent installations on one VM follows.

```json
{
  "local": {"slot": 1, "machine": 10},
  "sources": [
    {"slot": 2, "machine": 20, "ssh": "usage-vm-personal"},
    {"slot": 3, "machine": 20, "ssh": "usage-vm-work"}
  ],
  "archive": {"repo": "OWNER/REPOSITORY", "publish": false},
  "catalog": [["openai", "gpt-5.4-mini"], ["anthropic", "claude-opus-5-5"]]
}
```

- Give each installation its own stable numeric `slot`. Keep it when renaming the SSH alias or moving the
  installation. Give installations on the same host the same opaque numeric `machine` alias. Aliases are
  positive JSON-safe integers up to 2⁵². Main keeps archived sources when they are removed from the configuration.
  Add additional sources by editing the file. Main rereads it on each collection.
- Configure each SSH alias on Main with a pinned host key and a dedicated identity for a forced read-only command.
  An authorized key restricted to the command can use the OpenSSH `restrict,command="..."` options. The forced
  command should be an absolute invocation of the instance's Python and repo script, for example
  `/path/to/python /path/to/scripts/usage_sync.py --data /path/to/instance-data export-ssh`.
  Give the export command the same read access to the instance's database, WAL and usage files that it needs
  for an ordinary local export. Pin the paths in the forced command and keep the command and its code
  under trusted control. The export parses only a fixed protocol version, a bounded numeric checkpoint and a bounded list
  of days from `SSH_ORIGINAL_COMMAND`. It reads the databases in SQLite read-only mode and creates no application files.
  Main initiates every connection. The remote needs no credentials or route into Main.
- For archival, supply a dedicated **private** GitHub repository, initially empty or containing only an existing
  usage archive on `main`. Configure existing GitHub CLI authentication for the service user so Main can verify
  private visibility, and Git-over-SSH access with a pinned GitHub host key. Use read access for archive reads.
  Set `archive.publish` to `true` and grant the configured SSH identity write access to opt into daily publishing.
  An empty repository gets its `main` branch from the first successful publication. Main never creates repos or
  changes account, key, network, or repository settings.
- Optional `catalog` entries are exact, trusted first-party provider and API model identifiers. Use them to
  resolve known IDs whose names are absent from a price source. Every seen numeric model ID appears immediately,
  including an ID Main cannot name yet.

### Display names

Main can show readable machine and installation names from an optional owner-managed file beside the usage
configuration. For a configuration at `/path/NAME.json`, create `/path/NAME-names.json`. Keys are the `machine`
alias and the `slot`.

```json
{"machines": {"10": "Main", "20": "Coding"}, "installations": {"1": "Main", "2": "Personal", "3": "Work"}}
```

Main rereads the file on every combined dashboard request, so reload the page to see an edit. Names are plain text on one
line. Main trims them, removes unprintable characters and keeps the first 60 characters. A missing, unreadable or malformed
file, or a missing or unusable name, leaves the automatic name or the numbered label. A name given here comes before the
automatic one. A file is limited to 64 KiB. These names appear only in the owner's combined API response. They never enter VM
exports, the Main cache or the archive.

Keep `manager.sqlite3` and `usage/ledger-v3.sqlite3` with the installation when moving or restoring it as the same
source. The durable identity lives in the existing database and adopts a pre-upgrade counter file's installation
alias when present. Independent installations use independent data. Main pins a slot to its first accepted identity and
checks for duplicate IDs, database origins and helper-counter origins across online and cached sources. It also
checks a retained event checkpoint for a fork of an enrolled source and detects a rolled-back event or helper
counter revision. Ambiguous or regressed sources keep the previous accepted totals and are flagged. An exact copy
operating alone with the same identity and an intact accepted prefix is observationally the same source. Do
not enroll working copies of a live installation as independent sources.

## Collection, publication and restore

A snapshot holds all daily totals, one digest per day of minute detail, and the minutes of the days Main asks for. Main
always asks for today, compares the digests with what it holds, and then asks only for days that differ, newest first.
The first collection therefore transfers the month once, later ones transfer today, and a correction of an older day
transfers that day again. A slow source is continued on the next collection; its daily totals are complete meanwhile.

Main replaces one source's daily aggregate with its latest accepted capture, including corrections and older days
discovered after reconnection. Repeating a capture is idempotent. Main preserves previously captured days when a
source is offline. If previously captured days disappear, Main retains existing overlapping figures and can still
accept new days. This is a partial source until its history is available again. The protocol rejects unknown fields,
incorrect dimensions, duplicate rows, mismatched identity witnesses, minutes that do not match their day, and values
outside its integer bounds. A source exceeding a bound stays at its last accepted snapshot and is reported unavailable
or invalid.

| Limit | Value |
| --- | --- |
| One reply | 8 MiB, of which up to 4 MiB of minutes, within 17 s |
| Daily rows, and minute rows of one day | 75,000 and 60,000 |
| One source per collection | up to 9 replies; none is started after 60 s |
| Main's cache of days, metadata and prices | 64 MiB |
| One machine's list of installations | 2 MiB, 64 registered instances, 500 project names each, within 15 s |
| Start of the last request of a collection | 170 s |
| Configured and automatic installations | 32 |

Measured with a synthetic load of 31 days with three workers running around the clock, 150 manager turns and 300 helper
reports a day (434,000 minute rows per installation): the ledger takes 19 MB. An export of today takes 3 s and
0.6 MB, the largest reply 4.3 MB (about a tenth of that on the wire). Five such installations take 111 MB of minutes and
0.6 MB of daily totals on Main. The first collection of all of them completes within two runs of 71 s and 39 s, later
ones take 9 s. A dashboard request takes 0.2 s for a day or a month, and 1.1 s for a week by the hour.

Main keeps minutes in `DATA/usage/main-minutes-v3.sqlite3`. They are never published, and a missing or damaged file is
filled again from the sources. Until then ranges take whole days and say so.

The private atomic cache at `DATA/usage/state-v3.json` stores the last remote view, staged changes, collection
freshness, pending publication and the price history. The first run imports an earlier version's cache without its
pre-start and undated days and removes it. Keep it in a Main data backup to preserve data collected since the last
successful push. Git is authoritative for published aggregates. A commit contains changes to compact files under
`days/<slot>/<day>.json`, the anonymous source metadata, safe model catalog and price history with its corrections. It
never contains minutes. Archive refresh and publication follow a daily Tbilisi cadence, with failures retried on
subsequent collections.
A compare with the last seen remote version detects conflicting changes to the same file. Git rejects a concurrent
non-fast-forward push. A conflict shows the archive view and retains the staged data for reconciliation.

To recover the published history, use an existing fresh clone of the private archive and run the following with
the intended Main configuration. The script uses committed data from the clone and validates the archive.

```sh
python scripts/usage_sync.py --data /path/to/recovered-data restore /path/to/fresh-clone
python scripts/usage_sync.py --data /path/to/recovered-data combine
```

Restore recreates combined totals, source associations, model names and historical prices from the clone without a
Bot Boss database or live sources. Source freshness remains cached until the next successful capture. If Main's
original Bot Boss data is lost, use a new slot for its replacement so the archived Main installation remains
distinct. Keep the original Main cache when resolving an archive conflict so the staged version is still available.

## API and format

`GET /api/usage/local` reads the current installation. `GET /api/usage/combined` reads Main's staged or archived
view, with per-source availability and freshness, last collection and archive dates, and staged document count.
The combined response also reports whether an archive is configured and publication is enabled, and includes
`names` with the `machines` and `installations` display names by number: the owner's, completed with the automatic names of
installations that a machine has listed. Both responses have `installations`.

### Installations

`installations` is the complete list for the page: every slot in `sources`, and every known machine or instance without data.
Join `rows` to it by `instance_id`, and `unknown_time.days` and `range.whole_days` by `slot`. Summing `rows` by the `group` of
their installation gives two totals that add up to the full total. It does not depend on the chosen range.

| Field | Meaning |
| --- | --- |
| `key` | A unique string for this entry, stable while the installation keeps its slot. |
| `own` | True for the installation that answers. |
| `slot`, `instance_id` | The numbers in `sources` and `rows`. `slot` is null for one that was never enrolled, `instance_id` is null without data. |
| `name` | Readable name: the owner's display name, else the name as an instance or the machine's name, else the SSH alias, else `Installation N`. |
| `kind` | How it is installed now: `machine` (a machine's own Bot Boss) or `instance` (registered). Null in the local response. |
| `group` | What it [counts as](#what-is-counted-and-why): `machines` or `instances`. Null in the local response, because only Main knows it. |
| `machine_id`, `machine` | The machine's number and readable name. `machine` is null in the local response. |
| `state` | See below. |
| `reason` | One plain sentence for the owner, or null when nothing is wrong. |
| `has_data` | False when nothing was ever collected. Show "no data", never zero. |
| `last_ok`, `stale` | Time of the last complete collection (epoch seconds, or null), and whether its figures may be behind. |
| `needs_update` | True when its Bot Boss is too old for the peer request, or hands over daily totals only. |
| `projects` | `{project_id as a string: current display name}` of all its projects, plus `Deleted project` for collected usage whose project no longer exists. Null when no names are known, such as for an SSH source without a machine. An ID that is absent has no known name; show its number. ID 0 is unscoped and never listed. |

| `state` | Meaning |
| --- | --- |
| `ok` | Collected. With `stale` true, the last collection is old. |
| `pending`, `cached` | Not collected yet; or only restored figures are known. |
| `offline`, `refused`, `invalid` | No answer; the machine did not accept this Main; the answer was malformed. |
| `needs_update` | The machine's Bot Boss is too old to answer. |
| `unreadable` | Its machine's Bot Boss cannot read its data. `reason` says why. |
| `no_data` | Registered, but never started with a version that records usage. |
| `ambiguous`, `regressed`, `retained_gap`, `archive_conflict` | The protections above and below. Accepted figures are kept. |
| `limit`, `storage_full` | Not collected because a bound was reached. |
| `unsupported` | On the machine list with an address outside Tailscale, which Main never asks. |
| `archived` | No longer listed or configured. Its figures still count. |

### Ranges and fields

Choose either whole days with optional inclusive `start` and `end` (`YYYY-MM-DD`), or minutes with optional `from`
(included) and `to` (not included) as Tbilisi time `YYYY-MM-DDTHH:MM`, for example `from=2026-12-27T10:00`. `bucket` sets
the size of time buckets of a minute range to 1, 5, 15, 60 or 1440 minutes, up to 400 buckets; by default the finest size
that gives at most 200. A reversed, mixed or malformed range is answered with 422 and a plain reason in `detail`.

| Response field | Meaning |
| --- | --- |
| `range` | What was applied: `requested`, `timezone`, `precision` (`minute` or `day`), `from`, `to` (null when open, `to_is_exclusive`), `statistics_start`, `minute_detail_from`, `bucket_minutes`. |
| `range.exact`, `range.whole_days` | `exact` is false when days had to be taken whole. Each entry has `slot`, `first`, `last` and `reason`: `older_than_minute_detail`, `daily_only_source` or `minute_detail_not_collected`. |
| `unknown_time` | `tokens` left out of this range because their time of day is unknown, and `days` with `slot`, `day`, `included`, token columns and USD. `included` is true for days taken whole. |
| `columns`, `rows` | Positional rows. `bucket_minute` is the first minute of the day of the bucket, or null for a day. `api_equivalent` has `usd` (null for a range), `usd_low`, `usd_high`, `usd_best`, `best_assumed`, `stale`, `assumed`. |
| `sources` | Per installation also `slot`, `status`, `stale`, `last_ok`, `protocol`, `detail` (`minute` or `daily`), `needs_update` and `note`. |
| `models` | Per model ID `provider`, `model`, `resolved`, `priced_as`, `price_verified_at` and `price_history`, whose entries have `origin`: `script`, `ai` or `owner`. |
| `api_equivalent` | Overall `usd`, `usd_low`, `usd_high`, `usd_best`, `best_assumed`, `known_usd_low`, `known_usd_high`, `known_usd_best`, `unpriced_rows`, `stale`, `assumed`, `partial`. |
| `pricing` | Per provider `source`, `last_success_at`, `last_attempt_at`, `error`, `skipped_models`, and `held_prices` while a price is held. |
| `unpriced_models` | `model_id`, `provider`, `model`, `reason`: `fetch failed`, `not on the price page`, `row not understood`, `unknown name` or `not checked yet`. |

The numeric VM export is version 3. In addition to rows it contains the instance ID, anonymous origin and
checkpoint metadata, day digests and requested minutes, and `ids`, a set of identity witnesses encoded as arrays of
bounded integers. Every nonzero dimension ID has a witness. No project or host names, paths, agent IDs, raw logs, prompts,
messages, provider model strings, or per-execution records are sent by the VM. Main supplies the machine grouping and
resolves model names locally. The project alias is derived from its stored project ID. The model alias derives
from the exact provider and model pair. `daily_summary` in `ai_manager.usage_summary` and `model_id` in
`ai_manager.usage_base` are public Python helpers.

| Column | Meaning |
| --- | --- |
| `day` | Tbilisi date as `YYYYMMDD`. |
| `project_id` | Anonymous project ID. 0 is unscoped. |
| `model_id` | Provider/model ID. 0 is unknown or a turn/job-level measure. |
| `fresh_input`, `cache_read`, `cache_write`, `output` | Reported tokens by tier. Output includes provider-reported reasoning where applicable. |
| `completed_jobs`, `repair_attempts` | First job completions and increases in repair counters. |
| `missing_usage`, `unattributed_models` | Missing turn usage and contributions with incomplete model attribution. |
| `worker_type` | 0 Unknown, 1 Manager, 2 Coding, 3 Visual, 4 Office, 5 Zero, 6 Humanizer, 7 Helper, 8 Emergency repair, 9 Other worker. |
| `elapsed_ms`, `missing_elapsed` | Sum of reliable elapsed execution milliseconds and count of attempts with unknown duration. |
| `context_band` | Prompt size of the requests: 1 below 100,000 tokens, 2 up to 200,000, 3 up to 272,000, 4 above, 0 unknown. Export only. |
| `cache_write_short`, `cache_write_long` | The parts of `cache_write` whose lifetime was reported: 5 minutes (short) and 1 hour (long). |

Pinned task harness metadata identifies worker types during backfill. Model/token rows carry their worker type.
Elapsed time goes to the category and project with model 0, once per matched runtime attempt, including repair
attempts. Turn boundaries exclude job queue time, waits between attempts,
separate checks, merges and deployments. Claude's internal retry attempts use process boundaries. Retained
legacy timestamps that include unrelated work or lack a reliable pair leave an elapsed gap. Provider-reported
sub-agent tokens can appear under several model IDs and share the parent attempt's single duration.
One-shot helper and review tokens have their own category and contribute no separate runtime.

Native Codex cumulative token reports are deduplicated across retained events. Claude final per-model reports
supersede provisional message totals for that attempt, reduced to [that turn](#resumed-sessions). A run that is stopped or crashes before its total counts every
message up to its last report. Stored usage serves as a fallback for turns, reviews and
host-repair attempts when available. Historic helpers with no retained counters and provider crashes without a
usage report can leave gaps. A compaction in the turn directly after a run that ended without a result is not counted.
Sub-agents of a Codex repair, which log to sessions of their own, are not counted. Codex cache writes are counted as fresh
input. Tokens outside Bot Boss and non-token usage such as audio duration are outside
this accounting.

## Weekly allowance

`GET /api/usage/weekly` compares the weekly allowance of OpenAI and Claude. It reads both signed-in providers through the
existing read-only account reading and its refresh limits, whichever is active. It never submits inference or switches a
provider. Main counts the usage of all installations (`scope` is `combined`), others only their own (`local`).

For each of `providers.openai` and `providers.anthropic`:

| Field | Meaning |
| --- | --- |
| `state` | `available`, `stale`, `last_known` (not readable now, the last reading is shown) or `unavailable`. |
| `used_percent`, `observed_at`, `age_seconds` | The latest reading and its age. |
| `resets_at`, `window_start`, `window_minutes` | The window starts one window length before its reset. |
| `recorded` | `from`, `to`, `tokens`, the token columns, `usd`, `usd_low`, `usd_high`, `usd_best`, `best_assumed`, `assumed`: usage from the window start up to the reading that is used, never later usage. |
| `estimate` | The full weekly allowance = recorded amount / used percent: `status` (`ok`, `rough`, `unavailable`), `tokens`, `usd`, `usd_low`, `usd_high`, `usd_best`, `best_assumed`, `reading_at`, `reading_percent` and `reasons` with `code` and `text`. |

Main collects other installations every 15 minutes, so the estimate uses the newest reading that collection has already
reached. The estimate is unavailable when the window began before the statistics, the percentage is below 1, nothing was
recorded or no reading exists. It is rough below 5 percent, for an old reading or a finished window, when days
had to be taken whole, or when a source is behind. Usage outside Bot Boss and machines signed in to a different account
make it wrong; the response says so in `notice`. `DATA/usage/weekly-v1.json` keeps up to eight recent readings per
provider: percentage, reset and observation time, and no account detail.

## API-equivalent pricing

Every installation refreshes the fixed public provider tables daily and when it sees new model IDs, for its own dashboard.
Main's list also covers what it collects. The parsers need the standard price section, its statement of USD per million
tokens and a table with every expected column. Columns are found by name, so their order, additional columns, letter
case, spacing, `&`, links and footnote marks do not matter.
A page with an unknown structure or unit is rejected. One unreadable row skips only its model and is reported. A failed
provider is retried alone after 30 minutes, and every provider is read again at the first collection after an update.
Requests identify themselves as `usage-price-check`, because Anthropic's site refuses Python's default client name with
status 403. They use no provider credentials, proxies, redirects, source names or model IDs. The script is the reader of
prices; an [AI helps only](#when-the-script-cannot-read-a-page) with a page it cannot read.

Each check hashes the pricing section with the statements before it about currency, unit and prompt sizes. An unchanged
section only refreshes the verified time. A readable change is saved by the script. Neither uses AI.

A failed check gives its reason in `pricing.<provider>.error` and in one log line, never with text from the page:
`could not connect` (also with `: time limit reached`), `HTTP status N`, `wrong content type`, `page too large`, or
`table not recognised:` with the check that failed. A redirect is reported as its HTTP status. When AI was needed for this
page content and did not help, the reason goes on with `; AI call failed`, `; AI read was interrupted`, `; no AI model
available`, `; pricing section too long for AI`, `; AI answer malformed` or `; AI answer had no price that the page confirms`.
The same is added to the reason of a skipped row.

See [OpenAI standard pricing](https://developers.openai.com/api/docs/pricing.md)
and [Anthropic model pricing](https://platform.claude.com/docs/en/about-claude/pricing.md).

Tokens and prices are stored apart, and every estimate is calculated when it is read.

- Every observed change is kept with its time, source URL and rates, also several on one day. Usage takes the price in
  effect in its minute. Usage before the first observed price of a model takes that price and is marked `assumed`.
- A day without minutes takes the price in effect at the end of that day.
- A dated model ID takes the price of its official undated model when the base name matches exactly and the dated ID has
  no price of its own. `priced_as` names the model used. No other alias or family price is applied.
- The last verified rates remain available with a stale flag after a failed refresh, or when verification is over two
  days old. A missing applicable rate is unknown, and a partial overall estimate has null totals.
- An estimate is exact when the size of the prompt and the lifetime of cache writes are known, and has a range only
  when they are not. Claude's own requests report both. Codex reports the prompt size of each request. A turn below
  100,000 prompt tokens cannot contain a larger request.
- The prompt size at which OpenAI's Long rates begin comes from the model's label in the table, or else from the page's one
  sentence for all models with Long rates: prompts of up to 272,000 input tokens, that number included, take Short rates. If
  that sentence is missing, reworded or accompanied by another one about Short or Long token counts, the limit is unknown and
  the estimate a range. Learning the limit of an unchanged price completes its entry and is not a price change.

### When the script cannot read a page

If the script cannot read the table, or the row of a model that has recorded usage, the check leaves the pricing section for
the application (`usage_price_reader.py`). It works beside collection and every queue, and nothing waits for it.

- **One attempt per content.** Each provider's section, known by its hash, is given to AI at most once, whatever comes of it.
  The attempt is spent before the call starts. Only when no permitted model could be asked is it kept for a later check.
- **The call** has no tools, files, network tools, memory or project context. It receives the instruction, the provider and
  the section, at most 48,000 characters, and ends after 3 minutes. It uses the cheapest tier of the worker provider at low
  effort, never Haiku (rule 13). Its tokens count as helper usage.
- **The answer** is a strict JSON list of model, tier and prices. Code accepts a model only when its name has the provider's
  known form and appears on the page, and every number stands in that model's own row, column or paragraph. Everything else is
  dropped. The next check downloads the page again and applies the answer if the section is still the same.
- **Failure** keeps the last prices, marked stale, with the reason above.

AI prices fill only what the script could not read, and later checks of the same content reuse them. An AI price never ends
an owner's correction, not even an open one.

### Held prices and notices

A price that differs from the last one by 10 times or more, in either direction, is not applied, whoever read it. The last
price stays, marked stale, and `pricing.<provider>.held_prices` shows the held one. To accept it, enter it with
[`correct-price`](#one-figure). The page price is then recorded at the next check.

The application posts one short message per check in the chat of its own project, on the installation that has that project,
when a used model's price changes, a price is held, AI had to read a page, or a new model appears on a price page. Other
installations write the same line to the service log. The message holds only checked model names and numbers. It starts no
manager turn, and a new model changes no model selection. The first table is a silent baseline, and the same held value is
told once.

### One figure

`usd_best` is the figure to show. It equals `usd` when that is known. Otherwise it lies between `usd_low` and `usd_high`,
and `best_assumed` is true. It is null when a price is unknown. `assumed` is separate: it marks usage from before the first
observed price, and does not make a figure approximate. Every unknown part is priced by the first rule that applies:

| Unknown | Assumed |
| --- | --- |
| Lifetime of a cache write | 1. One hour for Claude workers, whose turns are started with that setting. 2. The share of 5-minute and 1-hour writes recorded for the same model and worker type. 3. The short (5-minute) lifetime, the providers' standard. |
| Prompt size, for a model with two prices | 1. The share of tokens recorded for the same model on each side of the limit, separately for input, cache reads, cache writes and output. 2. The price of prompts below the limit. |

Recorded shares are taken from everything the installation or Main holds, not from the chosen range, so parts of a range
always add up.

To correct a wrong price, append a correction on the installation that shows it. Main and each installation have their
own list.

```sh
python scripts/usage_sync.py --data /path/to/instance-data correct-price openai gpt-5.4-mini \
  --rates 0.75 0.075 - - 4.5 --from 2026-12-27T00:00 --until 2026-12-28T12:00 --reason "Page showed the batch price"
```

`--rates` are USD per million tokens: input, cache read, 5-minute (short) cache write, 1-hour (long) cache write, output,
with `-` for a price that does not exist. `--long-rates` and `--long-over TOKENS` add the prices of prompts above that
size. Without `--until` the correction holds until the script reads a different price on the page. Nothing recorded is changed: the
original entry and the correction with its reason appear in `price_history` as `observed` and `correction`, and the
newest correction of a minute applies. A later check that sees the same page price does not undo it. Corrections are
published with the price history, so write a reason that may be read in the archive.

These estimates use the standard direct API price and are for comparison with direct API costs.
