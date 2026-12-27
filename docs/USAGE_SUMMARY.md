# Daily usage accounting

Each Bot Boss installation has its own usage source. An unrestricted Main collects its own source and any configured
SSH sources on startup and every 15 minutes. A collection runs in a bounded background process independent of the
project queues. Dates are Tbilisi calendar days. The owner-only local API is also available on other installations.

## Usage dashboard

Open **Account usage → Usage dashboard ↗** on any installation. The dashboard opens in a separate tab.
Unrestricted Main uses its combined cache, including configured, pending and retained archive sources.
Other installations read their own data. Account usage continues to show provider subscription limits.

The dashboard opens on all-time recorded activity with Models sorted by token share. The **Group by**
selector also offers Projects, Machines and Agents. Agents use the recorded worker type, with Manager
as its own row. Machines opens a list of installations on the selected host. Select an installation
to carry its filter into other groupings. Project labels use the aliases from daily accounting. Main shows
the owner's [display names](#display-names) for machines and installations, or `Machine N` and
`Installation N` where a name is absent. Select a row to filter the chart and breakdown, and use **Reset filters** to
clear the selection. Column headings sort the breakdown in either direction.

The chart supports percentage of recorded tokens, token counts, and API estimates in USD. Day,
Week, Month and Year select the most recent 1, 7, 30 or 365 Tbilisi calendar days including today.
Drag either range handle, or adjust it with the arrow keys. Focus the chart and use the arrow keys
to read individual time buckets. Undated activity is included in totals for every range and appears
in the coverage disclosure. The chart uses dated activity.

The breakdown includes fresh input, cached tokens, output, completed jobs, repair attempts and
elapsed run time. Summed run times can overlap and include time spent in tools. Elapsed time is
attributed to the agent, project and installation. Unknown durations are identified in the breakdown.
Open the coverage disclosure for historical gaps, stale or pending sources, and archive status.
API estimates use historical standard prices and display the known subtotal when coverage is partial.
Unknown prices remain visible and subscription charges are separate.

## Install and configure

Run the script with the Bot Boss Python environment and the host's standard `timeout` utility. Start the upgraded
app once per installation to establish its identity. The script version is available with `--version`.

```sh
python scripts/usage_sync.py --data /path/to/instance-data export --start 2026-12-01 --end 2026-12-31
python scripts/usage_sync.py pull
python scripts/usage_sync.py combine
```

`export` reads the existing SQLite database and local aggregate counter file. It accepts optional inclusive ISO
dates. The existing `python -m ai_manager.cli usage-summary` also returns the local snapshot. `pull` runs one
collection on Main. `combine` reads its cache without contacting sources, the archive, or providers. The script uses
`AI_MANAGER_DATA` when `--data` is absent. Day 0 is undated and appears in every date range.

Point `AI_MANAGER_USAGE_CONFIG` at an owner-managed JSON file on Main or pass `--config` before the script mode.
The default configuration collects only Main's local installation. An example with two independent installations
on one VM follows.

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
  under trusted control. The export parses only a fixed protocol version and a bounded numeric checkpoint from
  `SSH_ORIGINAL_COMMAND`. It reads the database in SQLite read-only mode and creates no application files.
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

Main rereads the file on every combined dashboard request, so reload the page to see an edit. Names are plain
text on one line. Main trims them, removes unprintable characters and keeps the first 60 characters. A missing,
unreadable or malformed file, or a missing or unusable name, leaves the numbered label. A file is limited to 64 KiB. Names
appear only in the owner's combined API response. They never enter VM exports, the Main cache or the archive.

Keep `manager.sqlite3` and `usage/daily-v1.json` with the installation when moving or restoring it as the same
source. The durable identity lives in the existing database and adopts a pre-upgrade counter file's installation
alias when present. Independent installations use independent data. Main pins a slot to its first accepted identity and
checks for duplicate IDs, database origins and helper-counter origins across online and cached sources. It also
checks a retained event checkpoint for a fork of an enrolled source and detects a rolled-back event or helper
counter revision. Ambiguous or regressed sources keep the previous accepted totals and are flagged. An exact copy
operating alone with the same identity and an intact accepted prefix is observationally the same source. Do
not enroll working copies of a live installation as independent sources.

## Staging, publication and restore

Main replaces one source's daily aggregate with its latest accepted capture, including corrections and older days
discovered after reconnection. Repeating a capture is idempotent. Main preserves previously captured days when a
source is offline. If previously captured days disappear, Main retains existing overlapping figures and can still
accept new days. This is a partial source until its history is available again. The protocol rejects unknown fields,
incorrect dimensions, duplicate rows, mismatched identity witnesses and values outside its integer bounds. It
accepts at most 8 MiB and 75,000 rows per capture, 32 configured sources in total, and a 64 MiB Main cache.
A source exceeding these bounds stays at its last accepted snapshot and is reported unavailable or invalid.

The private atomic cache at `DATA/usage/main-v2.json` stores the last remote view, staged changes, collection
freshness and pending publication. Keep it in a Main data backup to preserve data collected since the last
successful push. Git is authoritative for published aggregates. A commit contains changes to compact files under
`days/<slot>/<day>.json`, the anonymous source metadata, safe model catalog and price history. Archive refresh and
publication follow a daily Tbilisi cadence, with failures retried on subsequent collections.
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
`names` with the `machines` and `installations` display names.
Both support optional inclusive `start` and `end` in `YYYY-MM-DD` form. Responses include `columns` for the
positional rows, numeric worker type labels, model resolution, and per-row and overall API-equivalent values.
The separate account usage endpoint continues to expose provider subscription windows. Shared subscription
percentages never enter or contribute to these aggregates.

The numeric VM export is version 2. In addition to rows it contains the instance ID, anonymous origin and
checkpoint metadata, and `ids`, a set of identity witnesses encoded as arrays of bounded integers. Every
nonzero dimension ID has a witness. No project or host names, paths, agent IDs, raw logs, prompts, messages,
provider model strings, or per-execution records are sent by the VM. Main supplies the machine grouping and
resolves model names locally. The project alias is derived from its stored project ID. The model alias derives
from the exact provider and model pair. Public Python helpers include `daily_summary` and `model_id`
in `ai_manager.usage_summary`.

| Column | Meaning |
| --- | --- |
| `day` | Tbilisi date as `YYYYMMDD`, or 0 for undated. |
| `project_id` | Anonymous project ID. 0 is unscoped. |
| `model_id` | Provider/model ID. 0 is unknown or a turn/job-level measure. |
| `fresh_input`, `cache_read`, `cache_write`, `output` | Reported tokens by tier. Output includes provider-reported reasoning where applicable. |
| `completed_jobs`, `repair_attempts` | First job completions and increases in repair counters. |
| `missing_usage`, `unattributed_models` | Missing turn usage and contributions with incomplete model attribution. |
| `worker_type` | 0 Unknown, 1 Manager, 2 Coding, 3 Visual, 4 Office, 5 Zero, 6 Humanizer, 7 Helper, 8 Emergency repair, 9 Other worker. |
| `elapsed_ms`, `missing_elapsed` | Sum of reliable elapsed execution milliseconds and count of attempts with unknown duration. |

Pinned task harness metadata identifies worker types during backfill. Model/token rows carry their worker type.
Elapsed time goes to the category and project with model 0, once per matched runtime attempt, including repair
attempts. The date is the attempt's start date. Turn boundaries exclude job queue time, waits between attempts,
separate checks, merges and deployments. Claude's internal retry attempts use process boundaries. Retained
legacy timestamps that include unrelated work or lack a reliable pair leave an elapsed gap. Provider-reported
sub-agent tokens can appear under several model IDs and share the parent attempt's single duration.
One-shot helper and review tokens have their own category and contribute no separate runtime.

Native Codex cumulative token reports are deduplicated across retained events. Claude final per-model reports
supersede provisional message totals for that attempt. Stored usage serves as a fallback for turns, reviews and
host-repair attempts when available. Historic helpers with no retained counters and provider crashes without a
usage report can leave gaps. Tokens outside Bot Boss and non-token usage such as audio duration are outside
this accounting.

## API-equivalent pricing

Main refreshes the fixed public provider tables daily and when it sees new model IDs. The parsers check the exact
table, model, USD per million tokens, and cache-tier format. Requests use no provider credentials, proxies,
redirects, source names, model IDs, or AI calls. See [OpenAI standard pricing](https://developers.openai.com/api/docs/pricing.md)
and [Anthropic model pricing](https://platform.claude.com/docs/en/about-claude/pricing.md).

Historical rates take effect on the Tbilisi day Main first verifies a rate. For tables without dated historical
rates, usage before the first verification stays unpriced. Subsequent observed changes create a new daily price
entry. The last verified rates remain available with a stale flag after a failed or incomplete refresh, or when
verification is over two days old. Exact dated model suffixes and aliases need their own published rate.
The estimates use the standard direct API price and may show a range when cache-write TTLs or prompt lengths
change the rate. Aggregates lack per-request tier, region and plan detail. A missing applicable rate is unknown,
and a partial overall estimate has null totals. These estimates are for comparison with direct API costs.
