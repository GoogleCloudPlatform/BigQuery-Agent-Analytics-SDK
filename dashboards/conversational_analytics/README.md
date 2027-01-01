# Conversational analytics: curated view and golden questions

A BigQuery view that gives a data agent only the safe columns of `agent_events`,
and ten questions to ask of it. Each question has GoogleSQL and an expected
result. They cover errors, latency, tokens, and estimated cost.

Use the questions as example queries for a data agent, or as an
[evaluation set](#run-as-an-evaluation).

| File | Contents |
| --- | --- |
| [`sql/curated_events_v1.sql.tmpl`](sql/curated_events_v1.sql.tmpl) | The curated view, with a description of each column |
| [`golden_questions.json`](golden_questions.json) | Questions, SQL, expected results, and glossary |
| [`synthetic_events.jsonl`](synthetic_events.jsonl) | The synthetic events behind the expected results |

IAM setup, agent provisioning, and dashboard links are not included yet. They are
tracked in
[#418](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/418).

## Create the view

1. Create a dataset for the view in the same location as `agent_events`. Keep it
   separate from the raw table, so that you can share only the view.
2. In `sql/curated_events_v1.sql.tmpl`, replace `{{PROJECT}}`, `{{DATASET}}`, and
   `{{TABLE}}` with the location of `agent_events`, and `{{VIEW_DATASET}}` with
   the new dataset.
3. Run the SQL. It replaces any view that already has this name.

The view leaves out prompts, responses, tool arguments and results, user IDs,
error text, and raw session, trace, and span IDs. It returns these instead:

| Column | Meaning |
| --- | --- |
| `is_error` | `BOOL` that matches `ERROR_SQL_PREDICATE` in the SDK |
| `call_key` | Hash of `trace_id` and `span_id`, NULL if either is missing or blank |
| `session_key` | Hash of `session_id`, NULL if it is missing or blank |

- **The view alone does not protect the raw table.** People who can read
  `agent_events` can still query it. Give them access to the view only, for
  example as an
  [authorized view](https://docs.cloud.google.com/bigquery/docs/authorized-views).
- **Hashes are not anonymous.** Someone who already knows or can guess a session
  ID can hash it and find its rows.
- **Agent, tool, and model names are shown as logged.** Check that yours don't
  contain private data.

## Run a query

1. Join the lines in the question's `sql` array with newlines.
2. Replace `my-project.analytics_curated.curated_events_v1` with your view.
3. Bind `@start_time` (inclusive) and `@end_time` (exclusive) as `TIMESTAMP`.
   Bind anything listed in `extra_parameters` too.
4. Dry-run the query, check the byte estimate, and set `maximum_bytes_billed`
   on the real job.

`estimated_cost_by_model` needs a `@prices` array with at most one entry per
model. Model names must match exactly. No prices are built in. A model without a
valid price returns a NULL cost with the status `no price set`.

## Run as an evaluation

The expected results are only valid for the synthetic events, window, and prices
in this directory.

1. In a test project, create an empty `agent_events` table with the
   [standard schema](../../docs/design.md#51-bigquery-table-schema-agent_events).
   Before loading, check that `attributes`, `content`, and `latency_ms` are
   `JSON` columns. Other types, such as the `RECORD` columns that schema
   auto-detection creates, can load but make the view fail. Then load all of
   `synthetic_events.jsonl`: some rows fall outside the window on purpose.
2. [Create the view](#create-the-view) over that table.
3. Give the agent the window in `fixture`: 2026-01-01 up to, but not including,
   2026-01-04, in UTC. For `estimated_cost_by_model`, also give it the prices in
   `synthetic_value`.
4. Ask each question and compare the answer with `expected`, using
   `result_semantics` to judge differences in wording or column names.

The BigQuery sandbox deletes partitions older than 60 days, so these January
2026 rows disappear from a partitioned sandbox table. Move the event dates, the
window, and the expected `daily_errors` dates forward by the same number of days,
or use a project with billing enabled.

## How calls and tokens are counted

One streamed LLM call can log several `LLM_RESPONSE` rows. These queries group
rows by `call_key`, then take the largest token count and elapsed time for each
call. This follows
[`tokens_by_model.sql`](../../skills/bqaa-query/queries/tokens_by_model.sql).

- **Totals can be lower than on the dashboards.** Looker Studio
  ([`raw_row` policy](../looker_studio/docs/decisions/call-row-policy.md)) and
  the [MCP App](../mcp_app/README.md) add up every response row, including
  partial ones.
- **Streamed counts must be cumulative.** If a producer logs a separate count
  for each chunk, the largest one is too low.
- **Rows without a `trace_id` or `span_id` are left out** of per-call results.
  They still count in `error_event_rate`, `top_error_tools`, and `daily_errors`.
- **Thinking tokens are separate** from prompt plus completion tokens. The
  provider's total can include them, so the two totals can differ.
- **Missing counts are reported as missing**, not as 0. If a producer logs 0
  when usage is absent, the queries can't tell it from a real 0. A call that
  reports only one of its prompt and completion counts is left out of both sums.
  A tool call that took 0 ms is valid.
- **A second final response can count as a second call.** This happens when a
  producer logs it under a new `span_id`.
- **Don't add up per-call results from adjacent windows.** A call that crosses
  the boundary can be counted in both, or have its rows split between them.
- **A streamed call that fails partway is not successful**, so it is left out of
  the latency questions. Its tokens still count.
- **A resumed long-running tool counts once**, for its first run. The row logged
  when it resumes shares the invocation's span, so the per-call tool questions
  leave it out.

The cost estimate leaves out thinking tokens. If your provider bills them, the
real cost is higher; `thinking_tokens_not_priced` shows how many were left out.

## Tests

```bash
pytest tests/test_conversational_analytics_golden_questions.py
```

The tests create the view over the synthetic events and run every question
against it. They also fail if the view gains a column. They run offline by
translating the SQL to SQLite, so they check the logic but not BigQuery syntax
or cost. Percentiles use the nearest rank offline; BigQuery's
`APPROX_QUANTILES` is approximate on large tables. Dry-run any query you change.
