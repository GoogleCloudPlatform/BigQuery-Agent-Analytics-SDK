# BQAA Copilot preview (prompt-to-dashboard)

A browser-only preview of a prompt-driven dashboard for BigQuery Agent
Analytics. Type what you want to see, such as "p95 LLM latency by model for the
last 7 days" or "which tools fail most", and the page builds a dashboard page
with KPI cards, cross-filtering charts, a written summary, and the BigQuery SQL
behind it. It reads the same `agent_events` table as the
[Power BI dashboard](../README.md) and uses the same page themes: activity,
tokens, tool usage, latency, and errors.

This is an exploration of the authoring experience, not a replacement for the
PBIP dashboard. It does not need a Power BI license.

## What it is and isn't

- **Prompts are matched by keyword rules in your browser.** There is no
  language model behind the Copilot pane, and nothing is sent to a server.
  Prompts that match a theme get that theme's page; anything else gets a page
  built from the metric and dimension the prompt names.
- **It doesn't connect to BigQuery.** It starts with a synthetic sample of
  `agent_events` rows. Use **Import data** to load your own rows, and
  **BigQuery SQL** to copy the queries for a page and run them yourself. As
  on the page, the SQL window ends on the newest day with data (looking at
  recent partitions first, then the whole table), the KPI query also returns
  the previous window for the deltas, and each chart query returns the same
  members the chart shows.
- **Numbers are close to, not identical to, BigQuery.** P95 values use a
  nearest-rank percentile, while the generated SQL uses `APPROX_QUANTILES`.

## Run it

Serve the folder over HTTP from the repository root:

```bash
python3 -m http.server 8800 --directory dashboards/power_bi/copilot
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
skips those payloads; `EXCEPT` fails when the column doesn't exist. KPI deltas
compare against the previous window only when the import reaches back to its
first day, so a `--max_rows` cap that cuts the export short shows `--` rather
than a misleading change.

The importer reads `latency_ms`, `attributes.usage_metadata`, and
`content.tool` whether they arrive as JSON objects or JSON strings. Token
counts are read from the ADK fields (`total_token_count`), the SDK logger
fields (`total_tokens`), or `content.usage`. `timestamp` can be ISO 8601,
epoch seconds, or the zone-less UTC form that `bq --format=json` prints
(`2026-11-19 20:30:00`), which is read as UTC rather than local time. Rows
that are malformed or have no parseable timestamp are skipped and counted.
The data stays in the browser tab.

**Export CSV** writes the rows shown in the table view, after slicers,
cross-filters, and the search box. A spreadsheet can split a cell at `;`,
a tab, or a line break (CR or LF), so each piece between those (and the cell start) is
checked on its own: a piece that starts with `=`, `+`, `-`, or `@`, or their
full-width forms, after any mix of apostrophes, double quotes, and ECMAScript
whitespace (which includes no-break and ideographic spaces), a BOM, or U+0085,
gets one more `'` right before it. A cell that starts with a CR, an LF, or a
tab also gets a leading `'`. The export ends with a `copilot_formula_guard`
column holding the guard version (`v4`). On import, each row is reversed with
the rules of the version it was written with (`v2`, `v3`, or `v4`). `v1` was
written by three earlier preview revisions with different rules: 3f5a4cb
guarded only the cell start, 3393d9f also guarded a trigger after `;` or a
tab, and 18dd37d guarded each piece (`=`, `+`, `-`, or `@` after ASCII spaces
or line breaks, or a CR). A `v1` cell is decoded only when all three agree on
the original text and is kept as written otherwise. A row with an unknown version, and any CSV without the
guard column, keeps its text as written.

Load an exported CSV back with **Choose a .json, .jsonl, or .csv file** rather
than pasting it. The text box, like any browser text box, turns a CR inside a
cell into a line feed, while a chosen file is read as written (unless you edit
it in the box first). If a chosen file can't be read, the import dialog says
so and keeps the previously loaded text, which **Load and refresh** then
imports. Choosing a file that reads, or editing the box, clears that notice.

## Metrics

Every metric is defined once, with the SQL it compiles to. The **Schema and
metric definitions** view lists them all. The main ones:

| Metric | Definition |
| :-- | :-- |
| LLM calls | `LLM_RESPONSE` events |
| Tool calls | `TOOL_COMPLETED` and `TOOL_ERROR` events |
| Error rate | Failed calls (`LLM_ERROR`, `TOOL_ERROR`, or `LLM_RESPONSE` / `TOOL_COMPLETED` with an `ERROR` status) as a share of all LLM and tool calls |
| LLM latency, time to first token | `latency_ms.total_ms` and `latency_ms.time_to_first_token_ms` on `LLM_RESPONSE` |
| Tool latency | `latency_ms.total_ms` on `TOOL_COMPLETED` |
| Cache hit rate | Cached prompt tokens (`cached_content_token_count`, `usage_metadata.cached_tokens`, or `content.usage.cached_tokens` / `prompt_tokens_details.cached_tokens`) as a share of prompt tokens; `--` when no row reports cached tokens |

KPI cards compare the selected window with the window of the same length just
before it. When the earlier window has no data, the change shows `--`.

## Generated SQL

The SQL dialog renders one multi-statement query: a `CREATE TEMP TABLE` that
extracts the JSON columns once, then one `SELECT` for the KPI cards and one per
visual. The temp table is built with `EXECUTE IMMEDIATE` after checking
`INFORMATION_SCHEMA.COLUMNS`, so a table without `attributes`, `content`, or
`latency_ms` still runs (those fields come back empty). Days are UTC, as on the
page, whatever the project's default time zone. The table ID must match `project.dataset.table` using the same
identifier rules as the PBIP parameters. Filter values are written as escaped
string literals.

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
| `index.html` | Page layout |
| `styles.css` | Light and dark themes |
| `app.js` | Sample data, metrics, prompt rules, charts, SQL, and import |

`tests/test_power_bi_copilot.py` checks the files statically and, when Node.js
is available, runs `tests/power_bi_copilot_smoke.js` against `app.js` with a
minimal DOM stub.
