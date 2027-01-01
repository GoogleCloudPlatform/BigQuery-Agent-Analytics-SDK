# Golden questions for conversational analytics

Ten questions about `agent_events`, each with GoogleSQL and an expected result,
plus a short glossary. They cover errors, latency, tokens, and estimated cost.

Use them as example queries for a data agent, or as an
[evaluation set](#run-as-an-evaluation).

| File | Contents |
| --- | --- |
| [`golden_questions.json`](golden_questions.json) | Questions, SQL, expected results, and glossary |
| [`synthetic_events.jsonl`](synthetic_events.jsonl) | The synthetic events behind the expected results |

This is a starter set. It does not include the curated view, IAM setup, agent
provisioning, or dashboard links tracked in
[#418](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/418).

## Run a query

1. Join the lines in the question's `sql` array with newlines.
2. Replace `my-project.analytics.agent_events` with your table.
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
   `JSON` columns. The queries read them with `JSON_VALUE`, so some other types
   can load but make the queries fail. Then load all of
   `synthetic_events.jsonl`: some rows fall outside the window on purpose.
2. Give the agent the window in `fixture`: 2026-01-01 up to, but not including,
   2026-01-04, in UTC. For `estimated_cost_by_model`, also give it the prices in
   `synthetic_value`.
3. Ask each question and compare the answer with `expected`, using
   `result_semantics` to judge differences in wording or column names.

The BigQuery sandbox deletes partitions older than 60 days, so these January
2026 rows disappear from a partitioned sandbox table. Move the event dates, the
window, and the expected `daily_errors` dates forward by the same number of days,
or use a project with billing enabled.

## How calls and tokens are counted

One streamed LLM call can log several `LLM_RESPONSE` rows. These queries group
rows by `trace_id` and `span_id`, then take the largest token count and elapsed
time for each call. This follows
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

## Moving to the curated view

The queries read `agent_events` because the curated view does not exist yet.
They never return prompts, responses, user IDs, error text, or raw trace IDs.

`planned_view_columns` lists two expressions to replace once the view exists:

| Planned column | Meaning |
| --- | --- |
| `is_error` | `BOOL` that matches `ERROR_SQL_PREDICATE` in the SDK |
| `call_key` | Hash of `trace_id` and `span_id`, NULL if either is missing |

In each query, replace `<expression> AS <column>` with the column name. The
tests check that this gives the same answers without reading the hidden columns.

The queries also read the tool name and token counts from `content`, and model
names, token counts, and `adk.pause_kind` from `attributes`. The view must provide those values as
well, for example as separate columns.

## Tests

```bash
pytest tests/test_conversational_analytics_golden_questions.py
```

The tests run offline by translating the SQL to SQLite, so they check the logic
but not BigQuery syntax or cost. Percentiles use the nearest rank offline;
BigQuery's `APPROX_QUANTILES` is approximate on large tables. Dry-run any query
you change.
