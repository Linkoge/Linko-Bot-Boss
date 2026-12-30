# Internal token diagnostics

Run the read-only command from the Bot Boss checkout with its Python environment. Use an account that already has read access to the installation's SQLite database.

```sh
python -m ai_manager.token_diagnostics --db /path/to/data/manager.sqlite3 --role manager --limit 5
python -m ai_manager.token_diagnostics --db /path/to/data/manager.sqlite3 --role worker --execution EXECUTION_ID
```

The data directory is the installation's `AI_MANAGER_DATA` directory. Each JSON record describes one observed native turn. Use the execution ID to find multiple native turns in the same worker execution, such as repair and summary turns. Records are ordered by insertion, most recent first. Collection begins with this version and covers the main manager chat and task worker paths. The installation retains the most recent 512 records across both roles. Provider-side helpers launched outside those paths have their own existing accounting.

## What the fields cover

| Field | Meaning |
| --- | --- |
| `latest_request` | The newest Codex `last` report or Claude main-agent message with the scope of one provider request. |
| `native_total` | The latest Codex cumulative thread report or the Claude attempt's reported `modelUsage` sum. Claude's value can include earlier turns of a resumed session and child agents. |
| Codex `observed_turn_total` | Growth from the first report's implied baseline (first thread total minus first request). Later cumulative reports can cover unobserved intermediate requests. A field needs both baseline values and a current cumulative value. `usage_updates` counts accepted reports, so it can differ from the number of provider requests. |
| Claude `observed_request_total` | Sum across observed stable message IDs and attempts, including child-agent messages when the CLI surfaces them. Repeated events for a message merge. An input or output field requires reports for every counted message. An attempt with unavailable counts leaves those fields unknown in the sum. |
| Claude `attempts` | The latest request, observed sum, native total, and directly reported `result.usage` for each observed CLI attempt. `main_run_result` is the CLI's main-run rollup. It can have different coverage from the message sum and the session rollup. `session_reused` reflects the CLI launch mode. |

For both providers, input includes cached input when the total is known. Claude's `uncached` includes cache writes, and `fresh` is its reported base input before writes. When all fields are present, Claude input equals cached plus cache writes plus fresh. Codex uncached is input minus cached. Its transport supplies no write counter or separate base-input measure, so those fields are null. Output is the reported output count, which can include reasoning. A null field means the value is unavailable. Zero means zero was reported, derived from available counts, or that no application component of that kind was sent.

The `application` fields describe what Bot Boss could observe at the submission boundary.

- `native_thread_reused` records whether Bot Boss kept a native thread. Cache reuse comes from the provider counters. `context_selection` is `"full"` or the rolling message limit for ordinary manager chat. `replayed_messages` counts the messages actually included, after the app's selection and byte limits. The retained thread can carry additional history.
- `text_estimate` covers the submitted turn text. The estimates for replayed history, prompt instructions, chat memory and the Wiki topic index are components of that text, including when sent as context updates. They overlap with the overall text estimate. Harness instructions and dynamic tool schemas are estimated separately at thread configuration. A reused thread can carry tool schemas without resending them.
- Tool-response estimates cover text in Bot Boss dynamic-tool replies that cross its RPC bridge during the turn. The bridge counts image items without tokenizing image data. Native CLI tool results, provider-rendered framing, automatically loaded repo instructions, skills, hidden prompts, retained/compacted context and image encodings have no attributable token counts here.

Estimates use a bounded local lexical tokenizer with UTF-8 subword sizing. It approximates text and JSON without a model vocabulary. The serialized component estimates are useful for relative size comparisons. Tokenization boundaries, provider formatting and retained context prevent subtracting them from the provider total to infer overhead. `provider_overhead_tokens` is therefore null.

The SQLite diagnostics table stores only opaque execution and turn IDs, role and provider, fixed labels, and counts. It stores no prompt, tool result, Wiki entry, image, or message identifier from the provider stream. It has no external endpoint or billing role. Collection never waits for diagnostic disk I/O on the request path. A full write queue, contested SQLite write, abrupt stop, or missing provider report can leave gaps. Text above the measurement cap and incomplete tool-response sampling yield null estimates. Claude's observed message aggregate is unavailable if the bounded per-attempt message window overflows. Historical rows and active turns may have no diagnostic record.

## Repeated repository reads

An exact repeat of a manager's `read_document`, `search_code` or `list_files` call with an identical result answers with a
short reference inside one turn ([rules](../README.md#how-work-runs), `ai_manager/turn_reads.py`). The tool-response
estimates above count the reference as sent, so they fall by the difference.

Measured offline on the generated project of `tests/test_turn_reads.py`, which checks this table. Each cell is characters of
the JSON reply / estimated tokens, or estimated tokens alone.

| Action | Full reply | Reference | Two full replies | Full reply and reference | Less reply text |
| --- | --- | --- | --- | --- | --- |
| `read_document` | 12,740 / 5,510 | 169 / 77 | 11,020 | 5,587 | 49% |
| `search_code` | 3,840 / 1,831 | 183 / 84 | 3,662 | 1,915 | 48% |
| `list_files` | 1,599 / 572 | 164 / 75 | 1,144 | 647 | 43% |

These are estimates of reply text by the local tokenizer. They are not provider savings:

- Only exact repeats shrink. How often managers make them, and so the effect on a whole turn, is not measured here.
- A reply stays in the context of the turn's later requests, mostly as cached input at a lower price. Provider totals and cost
  move by an amount that this estimate does not show; the usage ledger holds what the provider reported.
- When the model does want the text again, the reference costs its own 75 to 84 tokens and one more tool call.
- A provider that drops old tool results without reporting it, within 5 minutes, leaves a reference to text the model no longer
  has. The next identical call returns it in full.

## Disposable fixture examples

These values come from the read-only command against the test databases in `tests/test_token_diagnostics.py`. Tuple order is input, cached, uncached, output.

| Fixture | Latest request | Observed turn or message sum | Native total |
| --- | --- | --- | --- |
| Codex manager with rolling context | 80 / 52 / 28 / 11 | 240 / 150 / 90 / 36 | 430 / 290 / 140 / 96 |
| Codex worker repair on a reused thread | 80 / 52 / 28 / 11 | 240 / 150 / 90 / 36 | 430 / 290 / 140 / 96 |
| Claude manager with resumed session | 150,420 / 150,000 / 420 / 500 | 240,630 / 240,000 / 630 / 800 | 240,630 / 240,000 / 630 / 800 |

The rolling manager fixture selected four messages and replayed two. Its history, memory, Wiki index and application tool reply estimated 112, 13, 12 and 15 tokens, respectively. The worker repair recorded zero application-replayed messages. Claude's latest request reported 400 cache-write tokens and 20 fresh tokens. Its main-run result reported 800 output tokens and left the input fields unavailable.
