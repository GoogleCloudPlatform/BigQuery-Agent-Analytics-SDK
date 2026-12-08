# BQAA Looker Studio Copilot preview (prompt-to-dashboard)

A browser-only preview of a prompt-driven Looker Studio (Data Studio) authoring
experience for BigQuery Agent Analytics. Type what you want to see, such as
"p95 LLM latency and time to first token by model" or "which tools fail most",
and the page builds a Looker Studio-styled report page with scorecards,
cross-filtering charts, a written summary, and the BigQuery SQL behind it. It
reads the same `agent_events` table as the
[Looker Studio dashboard](../README.md) and maps prompts to its 8 report pages:
Token Consumption, Agent & Sessions, Tool Usage, LLM Interactions, User
Analytics, Latency, Errors, and Trace Inspector.

This is a standalone preview of the prompt-to-report experience, not a
replacement for the published Looker Studio template. It has no Looker Studio
integration (no Linking API calls, no connectors, and no network requests).

## What it is and isn't

- **Prompts are matched by keyword rules in your browser.** There is no
  language model behind the Copilot pane, and nothing is sent to a server.
  Prompts that match one of the 8 Looker Studio page themes get that theme's
  page; anything else gets a page built from the metric and dimension the
  prompt names. Time words such as "over time" or "daily" don't turn a page's
  per-agent or per-model charts into lines (each page already has a per-day
  chart); asking for a line or area chart does. A latency prompt that names a
  percentile gets that percentile's scorecards and chart, for what it names:
  "p99 LLM latency" charts LLM latency by model, "p99 tool latency" charts
  tool latency by tool, and "p99 time to first token" (or "ttft p99", in either
  order) charts time to first token by model. Otherwise the Latency page shows
  P95. The grouping is the words right after "by", so "LLM calls by agent for
  model m1" groups by agent and filters to model m1, and "events by day over
  time" groups by date.
- **Chart types change on request.** "Switch to table", "change to bar", or
  "make it a pie" changes the charts on the current page. "Make a bar chart of
  tool usage" builds a new page instead.
- **It doesn't connect to BigQuery or Looker Studio.** It starts with a
  synthetic sample of `agent_events` rows. Use **Import data** to load your own
  rows, and **BigQuery SQL** to copy the queries for a page and run them
  yourself. As on the page, the SQL window ends on the newest day with data
  (looking at recent partitions first, then the whole table), the scorecard
  query also returns the previous window for the deltas, and each chart query
  returns the same members the chart shows. A "Top 5" chart shows 5 members
  as any chart type, with no "Other" slice. Other pie charts show up to 6
  slices: a pie of a count, distinct count, or sum folds the rest into
  "Other", and a pie of an average or percentile shows the top 6 without one.
  The "Other" slice of a distinct count (LLM calls, tool invocations) counts
  its members together, so a tool invocation that used two folded tools
  counts once. Slice shares are shares of the slices drawn. The centre of a
  distinct-count pie is labelled "Distinct total": the distinct count over the
  rows of the slices drawn (every member when the tail folds into "Other",
  only the drawn members of a top-N pie, and never rows with no value for the
  grouping), which can be less than the sum of the slices because slices can
  share members.
- **Numbers are close to, not identical to, BigQuery.** Percentile values
  (P50, P75, P90, P95, P99) use a nearest-rank percentile, while the generated
  SQL uses `APPROX_QUANTILES`.

## Run it

Serve the folder over HTTP from the repository root:

```bash
python3 -m http.server 8800 --directory dashboards/looker_studio/copilot
```

Then open <http://localhost:8800/>.

## Load your own data

Export rows from your `agent_events` table and paste or upload them in
**Import data**. JSON arrays, JSON Lines, and CSV all work, including the
output of:

```bash
bq query --use_legacy_sql=false --format=json --max_rows=5000 \
  'SELECT *
   FROM `your-project.your_dataset.agent_events`
   WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
   ORDER BY timestamp DESC'
```

If your table has a `content_parts` column, `SELECT * EXCEPT(content_parts)`
skips those payloads; `EXCEPT` fails when the column doesn't exist. Scorecard
deltas compare against the previous window only when the import includes data
from before the previous window's first day, so a `--max_rows` cap that cuts
the export short shows `--` rather than a misleading change.

The importer reads `latency_ms`, `attributes.usage_metadata`, and
`content.tool` whether they arrive as JSON objects or JSON strings. Token
counts are read from the ADK fields (`total_token_count`), the SDK logger
fields (`total_tokens`), or `content.usage`; an empty top-level column (as a
CSV writes it) doesn't hide a nested value. `timestamp` can be ISO 8601, epoch
seconds, milliseconds, microseconds, or nanoseconds, or the zone-less UTC form
that `bq --format=json` prints (`2026-11-19 20:30:00`), which is read as UTC
rather than local time. Rows that are malformed, have no parseable timestamp,
or fall outside the years 0000 to 9999 are skipped and counted.
The data stays in the browser tab.

**Export CSV** writes the rows shown in the Data explorer view, after report
controls, cross-filters, and the search box. A spreadsheet can split a cell at
`;` or a tab, so each piece between those (and the cell start) is checked on
its own: a piece that starts with `=`, `+`, `-`, or `@`, or their full-width
forms, after any apostrophes or double quotes and any ECMAScript whitespace
(which includes no-break and ideographic spaces), a BOM, or U+0085, gets one
more `'` right before it. A cell that starts with a CR, an LF, or a tab also
gets a leading `'`; a CR later in the cell, such as CRLF text after a `;`,
doesn't. The export ends with a `copilot_formula_guard` column holding the
guard version (`v3`). On import, each row is reversed with the rules of the
version it was written with (`v1`, `v2`, or `v3`), so files exported by earlier
revisions decode correctly; a row with an unknown version, and any CSV without
that column, keeps its text as written.

## Metrics

Every metric is defined once, with the SQL it compiles to. The **Schema and
metric definitions** view lists them all. The main ones:

| Metric | Definition |
| :-- | :-- |
| LLM calls | Distinct trace and span pairs among `LLM_RESPONSE` events, as in the published report, so a streamed response logged as several rows counts once. Unlike the published query (which drops rows missing an ID), a row without a span ID counts on its own, and a missing trace ID is read as empty |
| Tool invocations | Distinct invocation IDs among `TOOL_COMPLETED` events that name a tool, as in the published report; empty IDs aren't counted |
| Tool calls | `TOOL_COMPLETED` and `TOOL_ERROR` events |
| Tool completions | `TOOL_COMPLETED` events (the Tool Completions by Agent chart) |
| Error rate | Failed calls (`LLM_ERROR`, `TOOL_ERROR`, or `LLM_RESPONSE` / `TOOL_COMPLETED` with an `ERROR` status) as a share of all LLM and tool calls |
| LLM latency, time to first token | `latency_ms.total_ms` and `latency_ms.time_to_first_token_ms` on `LLM_RESPONSE` (avg and P50/P75/P90/P95/P99) |
| Tool latency | `latency_ms.total_ms` on `TOOL_COMPLETED` (avg and P50/P75/P90/P95/P99) |
| Cache hit rate | Cached prompt tokens (`cached_content_token_count`, `usage_metadata.cached_tokens`, or `content.usage.cached_tokens` / `prompt_tokens_details.cached_tokens`) as a share of prompt tokens; `--` when no row reports cached tokens |

Scorecards compare the selected window with the window of the same length just
before it. The change shows `--` unless the data reaches back before the
earlier window's first day, because data that starts on that day may be cut
mid-day (as a row-capped export is). The generated SQL returns
`previous_window_covered` for the same check.

## Generated SQL

The BigQuery SQL dialog renders one multi-statement query: a `CREATE TEMP TABLE`
that extracts the JSON columns once, then one `SELECT` for the scorecards and
one per chart. The temp table is built with `EXECUTE IMMEDIATE` after checking
`INFORMATION_SCHEMA.COLUMNS`, so a table without `attributes`, `content`, or
`latency_ms` still runs (those fields come back empty). Days are UTC, as on the
page, whatever the project's default time zone. The table ID must match
`project.dataset.table`. Filter values are written as escaped string literals.

Both the page and the SQL end the window on the newest day with data, so they
cover the same days even when that day is in the past. The SQL looks for it in
the last two windows' worth of partitions first, and scans the whole table's
`timestamp` column only when those are empty.

A call counts as failed when it is logged as `LLM_ERROR` or `TOOL_ERROR`, or
as `LLM_RESPONSE` or `TOOL_COMPLETED` with an `ERROR` status (compared
case-insensitively). Token totals, traces, and the cache hit rate stay empty
when the rows don't carry them, as `SUM`, `COUNT(DISTINCT ...)`, and
`SAFE_DIVIDE` do in SQL; an explicit zero cached-token count is a real 0%.

## Files

| File | Purpose |
| :-- | :-- |
| `index.html` | Looker Studio-styled report shell and modals |
| `styles.css` | Light and dark themes with canvas grid |
| `app.js` | Sample data, metrics, prompt rules, charts, SQL, and import/export |

`tests/test_looker_studio_copilot.py` checks the files statically and, when
Node.js is available, runs `tests/looker_studio_copilot_smoke.js` against
`app.js` with a minimal DOM stub.
