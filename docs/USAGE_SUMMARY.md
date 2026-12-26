# Local usage accounting

Run the export as the Bot Boss service user for each installation, using that installation's `AI_MANAGER_DATA`.

```sh
python -m ai_manager.cli usage-summary --start 2026-12-01 --end 2026-12-31
```

Both bounds are optional and inclusive. Python callers can use
`ai_manager.usage_summary.daily_summary(data_dir, start=None, end=None)`. ISO dates use the Tbilisi time zone
(`Asia/Tbilisi`). The export opens the initialized Bot Boss database read-only. On first use it creates its private
identity and counter file under `DATA/usage/`.

## Snapshot format

Version 1 returns `version`, `machine_id`, `rows`, and `ids`. Each row contains these integers, in order
(`ai_manager.usage_summary.COLUMNS`).

| Column | Meaning |
| --- | --- |
| `day` | Tbilisi calendar date as `YYYYMMDD`. Day 0 is undated and appears even in a bounded export. |
| `project_id` | Numeric project ID. 0 means unscoped, including All Projects or a host repair without a retained project conversation. |
| `model_id` | Numeric provider/model ID. 0 means unknown or a job-level count. A known provider with an unknown model has its own ID. |
| `fresh_input` | Reported input excluding tokens counted in the two cache columns. |
| `cache_read` | Reported cached input read. |
| `cache_write` | Reported input written to the provider cache. |
| `output` | Reported output, including any reasoning or thinking already included by the provider. |
| `completed_jobs` | Delegated jobs that first reached done and emergency requests that succeeded. |
| `repair_attempts` | Repair rounds charged by Bot Boss and emergency attempts recorded by the repair queue. |
| `missing_usage` | Observable turns or emergency attempts without a usable token report. An unreadable emergency receipt contributes one undated gap. |
| `unattributed_models` | Token contributions whose provider or model identifier is missing. One turn can contribute to several models. |

Rows are sorted by day, project, and model. Zero-only rows are omitted. Job-level counts use model 0 because a
job can run several turns or models. `ids` is sorted as pairs of numeric ID and opaque full fingerprint. Each
nonzero ID in the snapshot has a fingerprint. Callers merging installations must reject an ID if witnesses disagree.

The machine ID identifies an installation's data directory, including each restricted instance with its own data.
Keep `DATA/usage/daily-v1.json` with the installation when moving it or restoring it as the same installation.
Independent installations need their own identity. The project ID derives from the retained project row's ID and
continues to work after removal. Use `identity("project", stored_id)[0]` to join it to a known project. Model IDs derive from the exact provider and model identifier without a catalog
allowlist, so a new version gets a new ID. `model_id(provider, model)` resolves a known pair.
`local_model_catalog(data_dir, start=None, end=None)` returns the observed ID-to-`(provider, model)` mapping
available on the installation. The export itself contains no names, filesystem paths, prompts, messages, launch
keys, thread or call IDs, or agent dimension.

A collection job should replace rows by version, machine, day, project, and model for the exported range.
Fetching the same history on another day or fetching overlapping ranges is safe with replacement semantics.
Open days and historical fallback figures can change as more records arrive. Keep and compare the fingerprint
mapping when reconciling snapshots. The export writes no GitHub data and runs without a network connection.

## Sources and coverage

- Manager and worker token reports come from retained execution events, including fast jobs, repeated attempts,
  and summary turns. A stored execution usage value is a fallback when execution events supply no counts.
  Native Codex usage is cumulative across a thread. The first retained report of each turn contributes its last
  request counts, then increases to cumulative totals are counted once. Older or duplicate reports are ignored.
  An initial missing report can make the backfill incomplete.
- Claude's final per-model report supersedes its observed message totals for the same provider attempt. Running
  totals come from distinct provider message IDs. An internal login retry has a separate attempt. Sub-agent usage
  appears under the provider's reported model. Where the provider supplies only a total or fallback snapshots,
  the app uses the observed model when available and the routed model where reporting provides no finer split.
- Chat compaction, Wiki update calls, office title and memory helpers, approval asides, Autopilot calls, and
  host-incident notices contribute through their provider streams. Only aggregate daily counters and their
  identities are written locally. Each helper starts a fresh provider thread, and observed progress is written
  atomically as it arrives. Existing project-memory reviews are read from their retained usage records.
- Emergency receipts contribute one record per attempt and one completed job per successful request. New receipts
  retain provider model breakdowns where available. When the originating project conversation is retained, its project
  supplies the receipt's scope. Legacy receipts can hold only an aggregate, a requested
  model, or an attempt count. Attempts with no retained date appear on day 0.
- Worker job completion is counted on the first success, even when a deploy sends the job back for another round.
  Cumulative repair counters contribute only increases. Older jobs without events fall back to their first
  retained successful execution or task state, and older repair counters use the task timestamp.
- Streaming usage uses the first observed usage report for the turn or Claude attempt. Execution fallback and
  emergency attempt usage use their retained start timestamps. Completion and repair events use their own
  timestamps. Older successful emergency receipts without a completion timestamp use their last retained update.

The summary uses reported counts only. A provider that omits an individual token field contributes zero for
that field. Missing reports and incomplete attribution are tracked separately from tokens. Historic helpers
whose usage was discarded cannot be backfilled. A provider crash can leave usage unreported, and older records
may lack enough metadata to split an aggregate by model. CLI activity outside Bot Boss and non-token usage such
as audio duration are outside this summary.
