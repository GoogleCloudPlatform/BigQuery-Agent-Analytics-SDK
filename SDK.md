# **BigQuery Agent Analytics SDK** {#sdk-feature-reference}

The following sections provide a detailed walkthrough of every SDK feature with working code examples. All examples assume you have installed the package:

```bash
pip install bigquery-agent-analytics
```

---

## 1. Client Initialization & Configuration

The `Client` class is the primary entry point. It manages the BigQuery connection and provides high-level methods for all SDK operations.

```python
from bigquery_agent_analytics import Client

client = Client(
    project_id="my-gcp-project",
    dataset_id="agent_analytics",
    table_id="agent_events",          # default table name
    location="US",                    # BigQuery dataset location (None = auto)
    gcs_bucket_name="my-trace-bucket",# optional: for GCS-offloaded payloads
    endpoint="gemini-3.8-flash",      # AI.GENERATE endpoint for LLM evals
    connection_id="us.my-connection", # optional: BQ connection for AI funcs
)
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `project_id` | `str` | *required* | Google Cloud project ID |
| `dataset_id` | `str` | *required* | BigQuery dataset containing traces |
| `table_id` | `str` | `"agent_events"` | BigQuery table name |
| `location` | `str \| None` | `None` | Dataset location (auto-detected when omitted) |
| `gcs_bucket_name` | `str \| None` | `None` | GCS bucket for offloaded payloads |
| `verify_schema` | `bool` | `True` | Validate table schema on init |
| `endpoint` | `str \| None` | `None` | AI.GENERATE endpoint name |
| `connection_id` | `str \| None` | `None` | BQ connection for AI functions |

---

## 2. Trace Reconstruction & Visualization

### Retrieve a Producer Trace

Fetch the span DAG for one producer `trace_id` and render it as a hierarchical
tree. A multi-turn conversation can contain more than one producer trace; use
the identity-safe session resolver below when the conversation is the desired
boundary.

```python
# Retrieve and visualize one producer execution trace.
trace = client.get_trace("trace-abc-123")
trace.render()
```

**Output:**

```
Trace: trace-abc-123 (12 events, 3420ms)
├── USER_MESSAGE_RECEIVED: "What is the weather in NYC?"
│   └── AGENT_STARTING: weather_agent
│       ├── LLM_REQUEST → LLM_RESPONSE (320ms)
│       ├── TOOL_STARTING: get_weather(city="NYC")
│       │   └── TOOL_COMPLETED: {"temp": 72, "condition": "sunny"} (1200ms)
│       ├── LLM_REQUEST → LLM_RESPONSE (280ms)
│       └── AGENT_COMPLETED: "The weather in NYC is 72°F and sunny."
```

### Inspect Trace Properties

```python
# Access structured data from the trace
print(trace.tool_calls)       # List of tool invocations
print(trace.final_response)   # The agent's final answer, or None
print(trace.error_spans)      # Any errors that occurred
```

### Resolve a Session Safely

`session_id` identifies a persistent conversation thread; it is not a globally
unique trace key. Different users, root agents, experiments, or labeled passes
can legitimately reuse it. Singular session reads therefore resolve
`TraceIdentity` plus `TraceScope` and never choose a newest row implicitly:

```python
from bigquery_agent_analytics import AmbiguousSessionError
from bigquery_agent_analytics import TraceSelector

try:
    trace = client.get_session_trace("sess-001")
except AmbiguousSessionError as exc:
    payload = exc.to_dict()
    # Choose a candidate according to application policy, then retry exactly.
    selector = TraceSelector(**payload["candidates"][0]["selector"])
    trace = client.get_trace_by_selector(selector)

print(trace.identity)               # session + user + root agent
print(trace.scope.scope_signature)  # exact experiment/label payload
```

Scalar selector fields are three-state: omitted means unpinned, explicit
`None` pins SQL `NULL`, and a string (including `""`) pins equality. Preserve
the complete candidate `selector` object when retrying; its
`scope_signature` distinguishes an exact label payload from subset matches.

If one intrinsic identity intentionally spans multiple recorded scopes,
`allow_mixed_scope=True` returns its conversation-complete, attested row set
with `trace.scope is None` and `trace.scope_coverage` describing the included
scopes. It never merges multiple identities.

Persisted rows with the same intrinsic identity and the same exact scope have
no remaining selector dimension and are intentionally one resolved candidate.
If an application needs to distinguish those executions, record a different
experiment/label scope or query by a producer `trace_id`.

`str(exc)` is redacted to counts and differing dimension names. Structured
payloads from `exc.to_dict()`, JSON CLI output, and the Remote Function include
candidate identity dimensions and scope signatures so a caller can retry; do
not publish those payloads where user or experiment identifiers are sensitive.

Quality and latency reports use the same attribution dimensions. Colliding
session rows remain separate in text, Markdown, and JSON; an old session-only
score is correlated only when exactly one candidate exists.

### List & Filter Traces

Discover sessions using rich filtering criteria -- no SQL required.

```python
from bigquery_agent_analytics import TraceFilter
from datetime import datetime, timedelta

# Find recent error sessions for a specific agent
traces = client.list_traces(
    filter_criteria=TraceFilter(
        agent_id="weather_agent",
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        has_error=True,
        min_latency_ms=5000,  # slow sessions only
    )
)

for trace in traces:
    print(f"{trace.session_id}: {len(trace.spans)} events, "
          f"final: {(trace.final_response or '')[:60]}...")
```

### Look Up an Error Across Retained History

Use `error_history()` to check whether the exact text in an error message has
appeared before. The search treats `%`, `_`, and `\` literally. An optional
tool name is matched exactly against `content.tool`.

```python
from bigquery_agent_analytics import ErrorHistoryStatus

history = client.error_history(
    "legacy_crm_db",
    tool="lookup_order_history",
    max_bytes_billed=1_000_000_000,
)

if history.status is ErrorHistoryStatus.MATCH_FOUND:
    print(history.first_seen, history.last_seen, history.session_count)
    for session in history.example_sessions:
        print(session.session_id, session.user_id)
else:
    print(history.summary)
```

The result includes the searched period, the oldest event in that period, the
dry-run byte estimate, and up to three distinct session identities. Sessions
are distinct by session ID, user, root agent, and experiment. Root-agent and
experiment JSON types remain distinct: for example, experiment `1` and `"1"`
count separately. Example identities expose those attributes as decoded Python
values. With no `start`, the search begins at `1970-01-01T00:00:00Z`; `end`
defaults to the current UTC time. Naive `start` and `end` values are
interpreted as UTC rather than the machine's local timezone. The period is
half open: `start` is included and `end` is excluded. A period whose `start`
is not earlier than its `end` returns `query_failed` rather than raising
`ValueError`; other invalid arguments still raise `ValueError`.

There are five explicit statuses: `match_found`, plus four distinct outcomes
that must not be conflated: `no_match`, `empty_period`, `scan_over_limit`, and
`query_failed`. A no-match summary names the oldest event searched, so it does
not imply coverage before retained data begins. A missing events table also
returns `query_failed`; its summary names the table and location and points to
the `table_id=` and `location=` arguments. If no location was passed to
`Client()`, the summary reports `location=client default` alongside the
underlying BigQuery error, even if an injected `bq_client` has its own location.

The method first submits a BigQuery dry run with the query cache disabled. It
rounds the estimate up to a whole MiB, as BigQuery does when enforcing
`maximum_bytes_billed`, and reports that rounded value as `bytes_estimate`.
If the greater of the rounded estimate and BigQuery's 10 MiB minimum on-demand
charge for the events table exceeds `max_bytes_billed`, it returns
`scan_over_limit` without running the query. An unavailable dry-run estimate
returns `query_failed` without risking a real query. Otherwise, the real query
uses the effective limit as `maximum_bytes_billed`. The method default is 1
GB. If the BigQuery client has a lower
`default_query_job_config.maximum_bytes_billed`, that client-wide limit caps
both a caller-provided value and the method default. The result's
`max_bytes_billed` reports the effective limit. The execution request
explicitly sets `dry_run=False`, overriding a client default of `dry_run=True`.

Three limits apply. The lookup does not detect gaps inside the retained data.
Tables partitioned by ingestion time are not supported when they require a
partition filter; the fixed lower bound filters the event `timestamp` column,
not `_PARTITIONTIME` or `_PARTITIONDATE`. Wildcard events tables are not
supported because their per-physical-table billing floor cannot be checked
before the job.

### Filter by Session IDs

```python
# Investigate a specific batch of sessions
traces = client.list_traces(
    filter_criteria=TraceFilter(
        session_ids=["sess-001", "sess-002", "sess-003"],
    )
)
```

### Trace & Span Correlation (`trace_id`, `span_id`, `attributes.otel.span_id`, `attributes.adk.source_event_id`)

Rows written by the ADK `BigQueryAgentAnalyticsPlugin` carry three layers of
correlation identifiers:

| Layer | Where to read it | What it identifies |
|---|---|---|
| 1. Trace and execution tree | `trace_id`, `span_id`, `parent_span_id` (columns and `Span` fields) | `trace_id` is the OpenTelemetry trace ID whenever the run has an active span, so it matches Cloud Trace. `span_id` / `parent_span_id` are the plugin's own execution tree: they link rows of the events table to each other and drive `Trace` (for example `trace.render()`). They are **not** OpenTelemetry span IDs; only the root invocation row may reuse the active span ID. |
| 2. OpenTelemetry span | `attributes.otel.span_id` / `attributes.otel.trace_id`; the `otel_span_id` / `otel_trace_id` [view columns](#otel-correlation-columns-and-denied_columns) and `Span` fields | The OpenTelemetry span that was active when the row was written. Recorded only when the plugin runs with `enable_otel_correlation=True`. A best-effort join key into Cloud Trace or an `otel_spans` table, not a foreign key: spans dropped by head sampling are never exported. |
| 3. Source event | `attributes.adk.source_event_id` (and the legacy `attributes.source_event_id` on `AGENT_RESPONSE` rows written from the event stream); the `Span.source_event_id` field | The ADK `Event.id` behind a row written from the event stream. `AGENT_RESPONSE` rows from `after_tool_callback` (`final_response_tool_names`) carry no source event ID. ADK 2.0 `invoke_node` spans list the IDs of the events their node yielded in the span attribute `gcp.vertex.agent.associated_event_ids`. |

#### Producer configuration

Three `BigQueryLoggerConfig` options of the ADK plugin control these layers.
All three require `google-adk>=2.4.0`; their defaults keep the earlier
behavior.

| Option | Default | Effect |
|---|---|---|
| `enable_otel_correlation` | `False` | When `True`, each row records the active OpenTelemetry span context in `attributes.otel.span_id` (16 hex digits) and `attributes.otel.trace_id` (32 hex digits). A row written while no valid span is active gets no `attributes.otel`. The plugin does not create spans of its own. |
| `custom_metadata_allowlist` | `None` | Keys of `Event.custom_metadata` to copy into `attributes.custom_metadata`: exact keys, or prefixes ending in `*` (for example `"a2a:*"`). `None` or empty keeps only the built-in `a2a:*` capture. |
| `payload_column_denylist` | `None` | Payload columns the plugin does not write; it leaves them out of the events table only when it creates the table. Only `content`, `content_parts`, `attributes` and `latency_ms` are accepted; any other name raises `ValueError`. Denying `attributes` removes layers 2 and 3 (`attributes.otel`, `attributes.adk`) as well as `attributes.custom_metadata`, and combining it with a non-empty `custom_metadata_allowlist` raises `ValueError`. |

```python
from google.adk.plugins.bigquery_agent_analytics_plugin import BigQueryAgentAnalyticsPlugin
from google.adk.plugins.bigquery_agent_analytics_plugin import BigQueryLoggerConfig

plugin = BigQueryAgentAnalyticsPlugin(
    project_id="my-project",
    dataset_id="my_dataset",
    config=BigQueryLoggerConfig(
        enable_otel_correlation=True,
        custom_metadata_allowlist=["team", "citation_metadata", "a2a:*"],
    ),
)
```

Span-level joins also need the spans themselves, exported to Cloud Trace or to
an `otel_spans` table (for example by the
[OTLP receiver](docs/otlp_receiver_design.md)).

#### Querying `attributes.custom_metadata`

When `custom_metadata_allowlist` is set (exact keys or prefixes ending in `*`
such as `"a2a:*"`), matching `Event.custom_metadata` entries are copied into
`attributes.custom_metadata` on every row emitted from that `Event` (including
`AGENT_RESPONSE` and `STATE_DELTA`) and pass through the plugin's truncation
(`is_truncated`) and sensitive-key redaction pipeline. In BigQuery Standard SQL,
use unquoted JSONPath for simple identifier keys (`$.custom_metadata.team`),
double-quoted JSONPath segments (`'$.custom_metadata."<key>"'`) when a key
contains colons (`:`) or dots (`.`), and `JSON_QUERY` for nested objects or
arrays:

```sql
SELECT
  timestamp,
  event_type,
  session_id,
  invocation_id,
  JSON_VALUE(attributes, '$.custom_metadata.team') AS team,
  JSON_VALUE(attributes, '$.custom_metadata."a2a:task_id"') AS a2a_task_id,
  JSON_QUERY(
    attributes, '$.custom_metadata."citation_metadata"'
  ) AS citation_metadata
FROM `my-project.my_dataset.agent_events`
WHERE JSON_QUERY(attributes, '$.custom_metadata') IS NOT NULL;
```

Top-level plugin attributes written directly by the ADK plugin — such as
`JSON_VALUE(attributes, '$.model_version')` on `adk_llm_responses` — live at
the root of `attributes` rather than under `attributes.custom_metadata`, and
built-in `a2a:*` keys continue to be written under `attributes.a2a_metadata`
(projected on `adk_a2a_interactions`) for backward compatibility.

#### Reading correlation IDs in the SDK

`Span` exposes layers 2 and 3 as `otel_span_id`, `otel_trace_id` and
`source_event_id`. `Span.from_bigquery_row()` takes them from same-named
columns when the row has them (for example a row read from a per-event view)
and otherwise from `attributes`. They are `None` on rows that do not record
them, such as rows written with `enable_otel_correlation=False` or by an older
plugin. The SDK's per-event views project neither `source_event_id` nor
`attributes`, so `source_event_id` is always `None` on a view row; read it
from rows of the events table itself, as `get_trace()` does. The span tree is
still built from `span_id` / `parent_span_id` alone.

```python
trace = client.get_trace("trace-abc-123")
for span in trace.spans:
    print(span.event_type, span.span_id, span.otel_span_id, span.source_event_id)
```

#### Which OpenTelemetry span a row records

`attributes.otel.span_id` is the span that was active when the plugin callback
ran. The table describes google-adk 2.11, where the plugin's 14 callbacks fall
into six groups. Older releases write fewer event types:
`on_agent_error_callback` and `on_run_error_callback` (`AGENT_ERROR`,
`INVOCATION_ERROR`) arrived in 2.5.0, `AGENT_RESPONSE` rows from
`after_tool_callback` (`final_response_tool_names`) in 2.6.0, and
`NODE_OUTPUT` / `NODE_ERROR` in 2.7.0.

| Plugin callback(s) | `event_type`(s) | Active OpenTelemetry span | Fidelity |
|---|---|---|---|
| `on_user_message_callback` | `USER_MESSAGE_RECEIVED`, `HITL_*_REQUEST_COMPLETED`, resume-side `TOOL_COMPLETED` | The runner's root span: `invocation` under ADK telemetry schema v1 (the default), `invoke_workflow {root agent name}` under schema v2 (the default on Agent Engine; `ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN` pins either). Under schema v2 a `Workflow` root opens no runner span, so the row records the caller's span, if any. | Exact, except for a `Workflow` root under schema v2; the row's `span_id` may equal it too |
| `before_run_callback`, `after_run_callback`, `on_run_error_callback` | `INVOCATION_STARTING`, `INVOCATION_COMPLETED`, `INVOCATION_ERROR` | The runner's root span: `invocation` under ADK telemetry schema v1 (the default), `invoke_workflow {root agent name}` under schema v2 (the default on Agent Engine; `ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN` pins either). Under schema v2 a `Workflow` root opens no runner span, so the row records the caller's span, if any. | Exact, except for a `Workflow` root under schema v2; the row's `span_id` may equal it too |
| `before_agent_callback`, `after_agent_callback`, `on_agent_error_callback` | `AGENT_STARTING`, `AGENT_COMPLETED`, `AGENT_ERROR` | `invoke_agent {agent_name}` | Exact; the row's `span_id` is a plugin-only ID |
| `before_model_callback`, `after_model_callback`, `on_model_error_callback` | `LLM_REQUEST`, `LLM_RESPONSE` (streaming partials and final), `LLM_ERROR` | `call_llm` (parent of `generate_content {model}`) as of google-adk 2.11. ADK's telemetry schema migration plans to remove `call_llm`; re-check this row after that change. | Exact; one ID for the request, every partial and the final response or error |
| `before_tool_callback`, `after_tool_callback`, `on_tool_error_callback` | `TOOL_STARTING`, `TOOL_COMPLETED`, `TOOL_ERROR`, `AGENT_RESPONSE` (tools in `final_response_tool_names`) | `execute_tool {tool_name}`; for a tool used as a node in a `Workflow` (google-adk 2.11 runs these callbacks there too), the node's `invoke_node {node_name}` span | Exact; distinct for each parallel tool call |
| `on_event_callback` | `STATE_DELTA`, `NODE_OUTPUT`, `NODE_ERROR`, `AGENT_TRANSFER`, `EVENT_COMPACTION`, `AGENT_STATE_CHECKPOINT`, `TOOL_PAUSED`, `HITL_*_REQUEST`, `HITL_*_REQUEST_COMPLETED`, `A2A_INTERACTION`, `AGENT_RESPONSE` | The runner's root span, as in the rows above: the runner writes these rows outside the span of the node that produced the event | Coarse; for events yielded by function nodes or other nodes that are neither agents nor workflows, join on `source_event_id` instead (second recipe below) |

#### Join recipes for an `otel_spans` table

Both recipes read an `otel_spans` table with the OTLP receiver's schema
(`timestamp`, `end_timestamp`, `trace_id`, `span_id`, `span_name`,
`span_attributes`, ...). Set the `@trace_id`, `@start_ts` and `@end_ts` query
parameters. Both tables are partitioned on `timestamp`, so each CTE filters on
the constant `@start_ts` / `@end_ts` bounds, which prune partitions and satisfy
`require_partition_filter`. The ±1 hour window in the join condition refers to
the other table, so it narrows the matches but prunes nothing.

The receiver writes `otel_spans` at least once: a retried or replayed export
adds another row for the same span, with the same `idempotency_key` (the span's
`trace_id` followed by its `span_id`) and a later `ingest_time`. Each `spans`
CTE therefore keeps only the newest row per `idempotency_key`, the same rule as
the receiver's `otel_spans_dedup` view. Without it, each `events` row that
matches a duplicated span comes back once per copy. `QUALIFY` is evaluated
after `WHERE`, so the constant bounds still prune partitions.

Rows from the synchronous callbacks join directly on
`attributes.otel.span_id`. Use a `LEFT JOIN`, since unsampled spans are missing
from `otel_spans`:

```sql
-- Direct join: a row written inside a model, tool, agent or invocation
-- callback carries the OTel span that encloses that callback.
WITH events AS (
  SELECT
    timestamp,
    event_type,
    agent,
    trace_id,
    span_id,
    parent_span_id,
    JSON_VALUE(attributes, '$.otel.span_id') AS otel_span_id
  FROM `my-project.my_dataset.agent_events`
  WHERE timestamp BETWEEN @start_ts AND @end_ts
    AND trace_id = @trace_id
),
spans AS (
  -- Constant bounds prune otel_spans partitions before the join.
  SELECT timestamp, end_timestamp, trace_id, span_id, span_name, span_attributes
  FROM `my-project.my_dataset.otel_spans`
  WHERE timestamp BETWEEN @start_ts AND @end_ts
    AND trace_id = @trace_id
  -- At-least-once writes: keep the newest row of each span.
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY idempotency_key ORDER BY ingest_time DESC
  ) = 1
)
SELECT
  e.timestamp,
  e.event_type,
  e.agent,
  e.span_id AS bqaa_span_id,
  e.parent_span_id AS bqaa_parent_span_id,
  e.otel_span_id,
  s.span_name AS otel_span_name,
  TIMESTAMP_DIFF(s.end_timestamp, s.timestamp, MILLISECOND) AS otel_span_ms,
  s.span_attributes
FROM events AS e
-- LEFT JOIN: spans dropped by head sampling are absent from otel_spans.
LEFT JOIN spans AS s
  ON s.trace_id = e.trace_id
  AND s.span_id = e.otel_span_id
  AND s.timestamp BETWEEN TIMESTAMP_SUB(e.timestamp, INTERVAL 1 HOUR)
                      AND TIMESTAMP_ADD(e.timestamp, INTERVAL 1 HOUR)
ORDER BY e.timestamp;
```

Rows written by `on_event_callback` carry at most the runner's root span in
`attributes.otel`. For an event yielded by an ADK 2.0 function node or other
node that is neither an agent nor a workflow, match the row's source event ID
against the `gcp.vertex.agent.associated_event_ids` attribute of that node's
`invoke_node` span instead:

```sql
-- Event-queue join: rows written by on_event_callback carry at most the
-- runner's root span in attributes.otel, so match their source event ID
-- against the ADK node span that emitted the event instead.
WITH events AS (
  SELECT
    timestamp,
    event_type,
    agent,
    trace_id,
    JSON_VALUE(attributes, '$.adk.source_event_id') AS source_event_id
  FROM `my-project.my_dataset.agent_events`
  WHERE timestamp BETWEEN @start_ts AND @end_ts
    AND trace_id = @trace_id
    AND JSON_VALUE(attributes, '$.adk.source_event_id') IS NOT NULL
),
spans AS (
  -- Constant bounds prune otel_spans partitions before the join.
  SELECT timestamp, trace_id, span_id, span_name, span_attributes
  FROM `my-project.my_dataset.otel_spans`
  WHERE timestamp BETWEEN @start_ts AND @end_ts
    AND trace_id = @trace_id
  -- At-least-once writes: keep the newest row of each span.
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY idempotency_key ORDER BY ingest_time DESC
  ) = 1
)
SELECT
  e.timestamp,
  e.event_type,
  e.agent,
  e.source_event_id,
  s.span_id AS node_otel_span_id,
  s.span_name AS node_otel_span_name
FROM events AS e
JOIN spans AS s
  ON s.trace_id = e.trace_id
  AND s.timestamp BETWEEN TIMESTAMP_SUB(e.timestamp, INTERVAL 1 HOUR)
                      AND TIMESTAMP_ADD(e.timestamp, INTERVAL 1 HOUR)
  AND e.source_event_id IN UNNEST(
    JSON_VALUE_ARRAY(
      s.span_attributes, '$."gcp.vertex.agent.associated_event_ids"'
    )
  )
ORDER BY e.timestamp;
```

These joins are best-effort:

- Rows written before `enable_otel_correlation` was turned on, or by
  `google-adk<2.4.0`, have no `attributes.otel` and never match the first
  recipe. `attributes.adk.source_event_id` does not depend on that option.
- The second recipe finds only events that an ADK 2.0 function node or other
  node that is neither an agent nor a workflow yields itself; `NODE_ERROR` rows
  and events a `Workflow` emits never match. Agents, including an
  `LlmAgent` root, list their events on no span (`invoke_agent` spans carry no
  `gcp.vertex.agent.associated_event_ids`), so their rows have no match;
  narrow those by `trace_id` and time instead.
- A root agent that is not an `LlmAgent` (for example a `SequentialAgent`)
  runs on the runner's classic path. There, before google-adk 2.8.0,
  `on_event_callback` rows record the span that was active where the agent
  yielded the event, such as an `invoke_agent` span, instead of the runner's
  root span. Since 2.8.0, `BaseAgent.run_async` yields each event in its
  caller's context.
- A span that starts before `@start_ts`, such as a long root span, is
  filtered out of `spans`. Subtract a margin from `@start_ts` in that CTE; a
  constant expression still prunes partitions. The join condition compares
  the span's start `timestamp` with the row's, so a row written more than an
  hour after its span started finds no match: for runs longer than an hour,
  widen the ±1 hour window along with that margin.
- Never join on the top-level `span_id`: apart from the root invocation row it
  is a plugin-only ID with no counterpart in Cloud Trace.

---

## 3. Deterministic System Metrics

`SystemEvaluator` runs deterministic, code-defined metric functions against session summaries. Each metric returns a score between 0.0 and 1.0.

### Pre-Built Evaluators

The SDK ships with seven ready-to-use evaluators:

```python
from bigquery_agent_analytics import SystemEvaluator

# Latency: fails when average latency exceeds the threshold
evaluator = SystemEvaluator.latency(threshold_ms=5000)

# Turn count: fails when session turns exceed the max turns
evaluator = SystemEvaluator.turn_count(max_turns=10)

# Error rate: fails when tool error rate exceeds the max error rate
evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)

# Token efficiency: checks total token usage stays within budget
evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)

# Context cache hit rate: checks repeated prompt-prefix reuse
evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)

# Cost per session: checks estimated USD cost stays under budget
evaluator = SystemEvaluator.cost_per_session(
    max_cost_usd=1.0,
    input_cost_per_1k=0.00025,
    output_cost_per_1k=0.00125,
)
```

`token_efficiency()` uses the session's `total_tokens`. The session query
prefers an explicit provider total: Gemini
`usage_metadata.total_token_count`, followed by `content.usage.total` from
other telemetry shapes. Gemini's total can include
`usage_metadata.thoughts_token_count`; it is therefore not guaranteed to equal
`prompt_token_count + candidates_token_count`. If neither provider total
exists, the query falls back specifically to the raw `attributes.input_tokens`
plus `attributes.output_tokens` event fields. That fallback does not reuse all
alternate paths recognized by the separate input and output counters.

`cost_per_session()` is a separate estimate based only on `input_tokens` and
`output_tokens` plus the configured rates. It does not consume a separate
`thoughts_token_count` field, so do not treat it as provider invoice
reconciliation when thinking tokens are present.

The metric details include a `cost_state`. When a count is missing, it is
`missing_token_counts`: the observed cost is `None`, and `known_cost_usd`
holds the part that is known. The session fails if that part is already over
the budget. Otherwise it passes by default; set
`fail_on_missing_telemetry=True` to make it fail. Only the Python API has
this option so far. `no_model_calls` means that both counts are missing and
no `LLM_REQUEST` events were found, and the cost is $0. It does not prove
that no model ran: a setup that filters those events out looks the same.
Negative, boolean and non-finite counts fail as `invalid_telemetry`.

`context_cache_hit_rate()` requires source telemetry that includes
Gemini `usage_metadata.cached_content_token_count`. Older plugin data
may not contain that field. When cache telemetry is absent, the
evaluator reports `cache_state="no_cache_telemetry"` and passes by
default instead of treating the session as a 0% cache hit. Set
`fail_on_missing_telemetry=True` to make missing cache telemetry fail;
CLI users can pass `--fail-on-missing-cache-telemetry`, and remote
function callers can set `fail_on_missing_telemetry=true`.

Unlike the binary gate-style prebuilts, this metric stores an average
metric score in `aggregate_scores["context_cache_hit_rate"]`: the raw
cache hit rate for telemetry-bearing sessions, and `1.0` for sessions
that pass as unknown because telemetry is missing. Use strict
missing-telemetry mode when dashboards should not treat cache-blind
sessions as successful cache reuse. In mixed pipelines where only some
LLM events report cache telemetry, the session-level rate is diluted by
cache-blind input tokens.

The metric identifies sessions with low context-cache efficiency. It
does not identify the exact prompt segment or template change that
broke prefix reuse unless the source telemetry includes prompt hashes,
template IDs, or segment-level metadata.

### Custom Metrics

Define your own metric functions and chain multiple metrics together:

```python
evaluator = (
    SystemEvaluator(name="my_quality_check")
    .add_metric(
        name="latency",
        fn=lambda s: 1.0 - min(s.get("avg_latency_ms", 0) / 5000, 1.0),
        threshold=0.5,
    )
    .add_metric(
        name="tool_success",
        fn=lambda s: 1.0 - (s.get("tool_errors", 0) / max(s.get("tool_calls", 1), 1)),
        threshold=0.8,
    )
)
```

### Evaluate a Single Session

```python
session_summary = {
    "session_id": "sess-001",
    "avg_latency_ms": 2500,
    "tool_calls": 10,
    "tool_errors": 1,
    "total_tokens": 15000,
    "input_tokens": 10000,
    "output_tokens": 5000,
}

score = evaluator.evaluate_session(session_summary)

print(f"Passed: {score.passed}")
print(f"Scores: {score.scores}")
# Passed: True
# Scores: {'latency': 0.5, 'tool_success': 0.9}
```

### Batch Evaluation via the Client

Run evaluation across all sessions matching a filter:

```python
from bigquery_agent_analytics import TraceFilter

report = client.evaluate(
    evaluator=SystemEvaluator.latency(threshold_ms=3000),
    filters=TraceFilter(agent_id="my_agent"),
)

print(report.summary())
# Evaluation Report: latency_evaluator
#   Dataset: agent_id = my_agent
#   Sessions: 142
#   Passed: 118 (83%)
#   Failed: 24
#   Aggregate Scores:
#     latency: 0.723
```

`passed_sessions` and `failed_sessions` are counts (118 and 24 above). The
matching `SessionScore` rows are in `passed_session_scores` and
`failed_session_scores`, in `session_scores` order, so there's no need to
filter `session_scores` yourself:

```python
for score in report.failed_session_scores:
    latency = score.details["metric_latency"]
    print(score.session_id, latency["observed"], latency["budget"])
```

Both lists are Python properties only. Serialized reports, such as
`model_dump()` and the CLI's JSON output, carry the same rows in
`session_scores`.

---

## 4. Deterministic & LLM-Based Performance Metrics

`PerformanceEvaluator` uses deterministic methods to evaluate agent behavior against expected tool-call trajectories
stored in BigQuery with three match types:

| Mode | Description | Use Case |
|------|-------------|----------|
| `EXACT` | Tools must match in exact order and count | Strict regression tests |
| `IN_ORDER` | Expected tools appear in order, extras allowed between | Flexible workflow checks |
| `ANY_ORDER` | All expected tools present, any order | Capability verification |

`PerformanceEvaluator` uses Gemini models to evaluate trace performance and agent responses against performance criteria: Correctness, Sentiment, Faithfulness (Hallucination), and Efficiency.

### Native Performance Evaluations

Construct `PerformanceEvaluator` to evaluate traces fetched from BigQuery:

```python
from bigquery_agent_analytics import PerformanceEvaluator

evaluator = PerformanceEvaluator(
    project_id="my-project",
    dataset_id="my_dataset",
)
```

### Evaluate a Session

```python
result = await evaluator.evaluate_session(
    session_id="password-reset-session",
    use_llm_judge=True,
)

print(f"Status: {result.eval_status.value}")
print(f"Scores: {result.scores}")
print(f"Feedback: {result.llm_judge_feedback}")
```

### Batch Evaluation via the Client

```python
report = client.evaluate(
    evaluator=PerformanceEvaluator(project_id="my-project", dataset_id="my_dataset"),
    filters=TraceFilter(
        agent_id="support_bot",
        start_time=datetime.now() - timedelta(days=1),
    ),
)
print(report.summary())
```

### Existing BigQuery judges and opt-in API evaluation

`Client.evaluate(LLMAsJudge(...))` retains its existing execution order:
BigQuery `AI.GENERATE`, then BQML `ML.GENERATE_TEXT`, then Gemini API fallback.
The client's `endpoint` and `connection_id` continue to configure BigQuery
execution. `report.details["execution_mode"]` identifies the successful path;
`fallback_reason` records why an earlier path failed.

A BigQuery inference error on one row does not retry the batch. The report
excludes the affected session from `session_scores`, `total_sessions`,
`pass_rate` and all score averages, even if another criterion scored below
threshold. A 100% pass rate can therefore cover only part of the batch.
Check the unevaluated count in `report.summary()` or use `--exit-code` with
`evaluate` or `evalbench-score` to fail the gate on any inference error.
These errors do not count toward strict-mode `parse_errors`. The Gemini
API fallback still records judge exceptions (an API error, a timeout, or
`google-genai` not installed) as failed zero scores, which fail the session
at any threshold. A Gemini API reply with no usable score (empty, unreadable
or outside 0-10) leaves that criterion out of `scores`. The `ML.GENERATE_TEXT`
path does the same. `AI.GENERATE` also leaves a session with no score
unscored, but clamps a score outside 0-10 into range.

```python
from bigquery_agent_analytics import LLMAsJudge

report = client.evaluate(
    evaluator=LLMAsJudge.correctness(threshold=0.7),
    filters=TraceFilter(agent_id="support_bot"),
    strict=True,
)
```

Use `PerformanceEvaluator` to opt into direct Gemini API judging. Its
`llm_judge_model` controls the Gemini model; the client fetches the selected
traces and passes them directly to the evaluator. `max_concurrency=5` is the
default for this API path and for the legacy judge's API fallback. Direct
`LLMAsJudge.evaluate_session(...)` calls also continue to use the Gemini API.

### Strict Mode

`strict=True` inspects the final judge report from `PerformanceEvaluator`
or `LLMAsJudge`, including BigQuery execution and API fallback.
It marks sessions with no produced scores as failed and adds:

- `SessionScore.details["parse_error"] = True` for empty score dictionaries.
- Report-level `details["parse_errors"]` and `details["parse_error_rate"]`.

An empty-score result already fails during normal evaluation. Strict mode
makes those failures easy to count. It does not classify every judge error:
legacy criterion failures represented as a populated zero score remain
low-score results, while performance judge errors are also described in
per-session `details["errors"]` and judge feedback. On the Gemini API
judge path, a judge call that raises is such a zero score and is not
counted. A session counts as a parse error there only when `scores` is
empty: no criterion got a usable score or recorded a failed-call zero
score.

`SessionScore.details["unscored_criteria"]` is separate from
`parse_error`. On the BigQuery judge paths (`AI.GENERATE` and
`ML.GENERATE_TEXT`), it lists the criteria a session got no usable score
for, and that session fails. The Gemini API fallback doesn't set it. A
session with one scored and one unscored criterion fails and lists the
unscored one, but strict mode doesn't count it as a parse error, because
its `scores` isn't empty. Strict mode only counts a session whose
`scores` is empty, which can then carry both keys.

Operational counters are placed in `report.details` (not
`aggregate_scores`) so downstream consumers can treat scores as
purely normalized metrics:

```python
report = client.evaluate(
    evaluator=PerformanceEvaluator(project_id="my-project", dataset_id="my_dataset"),
    filters=TraceFilter(agent_id="support_bot"),
    strict=True,
)

# Normalized scores only — no operational counters mixed in
print(report.aggregate_scores)
# {'llm_judge_sentiment': 0.73, 'llm_judge_hallucination': 0.85}

# Operational metadata lives in details
print(report.details)
# {'parse_errors': 2, 'parse_error_rate': 0.04}
```

### EvaluationReport.details

The `details` dict on `EvaluationReport` holds operational metadata that is separate from normalized score metrics:

| Key | Type | When Present | Description |
|-----|------|-------------|-------------|
| `inference_errors` | `int` | BigQuery judge row errors | Number of errored rows across all criteria |
| `unevaluated_sessions` | `dict[str, list[str]]` | BigQuery judge row errors | Session IDs mapped to the criteria that errored |
| `null_session_errors` | `list[str]` | BigQuery row errors with a NULL session ID | Criteria that errored for the SQL NULL group, separate from any session named `"None"` |
| `parse_errors` | `int` | strict mode | Count of sessions with empty/unparseable LLM output |
| `parse_error_rate` | `float` | strict mode | `parse_errors / total_sessions` |

---

### Evaluate Against a Golden Trajectory

```python
from bigquery_agent_analytics import PerformanceEvaluator, TraceSelector
from bigquery_agent_analytics.performance_evaluator import MatchType

evaluator = PerformanceEvaluator(
    project_id="my-project",
    dataset_id="agent_analytics",
    # Optional: filter which event types are fetched from BigQuery.
    # Defaults to all standard ADK event types (USER_MESSAGE_RECEIVED,
    # TOOL_STARTING, TOOL_COMPLETED, LLM_REQUEST, LLM_RESPONSE, etc.).
    include_event_types=["TOOL_STARTING", "TOOL_COMPLETED"],
)

result = await evaluator.evaluate_session(
    session_id="sess-001",
    # Optional, but required when the session ID resolves ambiguously.
    selector=TraceSelector(
        session_id="sess-001",
        user_id="user-42",
        root_agent_name="support_agent",
        custom_labels={"run": "v1"},
        scope_signature='v1:{"custom_labels":[["run","v1"]],"experiment_id":null}',
    ),
    golden_trajectory=[
        {"tool_name": "search_docs", "args": {"query": "password reset"}},
        {"tool_name": "format_response", "args": {}},
    ],
    golden_response="Click 'Forgot Password' on the login page.",
    match_type=MatchType.IN_ORDER,
    thresholds={"trajectory_in_order": 0.8, "response_match": 0.5},
)

print(f"Status: {result.eval_status.value}")  # "passed" or "failed"
print(f"Trajectory score: {result.scores.get('trajectory_in_order')}")
print(f"Response match: {result.scores.get('response_match')}")
print(f"Step efficiency: {result.scores.get('step_efficiency')}")
```

In a loaded trace, `include_event_types` with `"UNKNOWN"` or a blank string
(empty or whitespace-only) selects `UNKNOWN` spans, including spans loaded
from rows with `NULL` or blank event types. A blank filter also matches a
manually constructed span with that exact blank type.
In BigQuery, `get_session_trace()` and `get_trace_by_selector()` match stored
`NULL`, empty, whitespace-only and `UNKNOWN` types for either filter value.
`TraceFilter.to_sql_conditions()`, used by `list_traces()`, matches stored
event types literally.

### Batch Evaluation

```python
eval_dataset = [
    {
        # A TraceSelector instance or its mapping form is accepted.
        "selector": {
            "session_id": "sess-001",
            "user_id": "user-42",
            "root_agent_name": "support_agent",
            "experiment_id": None,
            "custom_labels": {"run": "v1"},
            "scope_signature": (
                'v1:{"custom_labels":[["run","v1"]],'
                '"experiment_id":null}'
            ),
        },
        "expected_trajectory": [
            {"tool_name": "search_docs", "args": {}},
        ],
        "expected_response": "Reset your password at ...",
        "task_description": "Password reset query",
    },
    {
        "session_id": "sess-002",
        "expected_trajectory": [
            {"tool_name": "lookup_order", "args": {}},
            {"tool_name": "check_status", "args": {}},
        ],
    },
]

results = await evaluator.evaluate_batch(
    eval_dataset,
    match_type=MatchType.IN_ORDER,
    use_llm_judge=True,
    concurrency=5,
)

for r in results:
    print(f"{r.session_id}: {r.eval_status.value} "
          f"(overall={r.overall_score:.2f})")
```

### Trajectory Metrics (Standalone)

Use `TrajectoryMetrics` for direct score computation without BigQuery:

```python
from bigquery_agent_analytics import TrajectoryMetrics
from bigquery_agent_analytics.performance_evaluator import ToolCall

actual = [
    ToolCall(tool_name="search", args={"q": "test"}),
    ToolCall(tool_name="summarize", args={}),
]
expected = [
    {"tool_name": "search", "args": {"q": "test"}},
    {"tool_name": "summarize", "args": {}},
]

exact = TrajectoryMetrics.compute_exact_match(actual, expected)     # 1.0
in_order = TrajectoryMetrics.compute_in_order_match(actual, expected) # 1.0
efficiency = TrajectoryMetrics.compute_step_efficiency(2, 2)         # 1.0
```

### Standalone & Direct Evaluations

You can call specialized sub-evaluation methods directly to execute deterministic trajectory math or invoke LLM judging independently:

```python
# 1. Compute deterministic trajectory metrics directly from a SessionTrace
scores = evaluator.evaluate_deterministic_trajectory(
    trace=trace,
    golden_trajectory=[{"tool_name": "search", "args": {}}],
    match_type=MatchType.EXACT,
)
print(scores)  # {'trajectory_exact_match': 1.0, 'step_efficiency': 1.0}

# 2. Invoke LLM judge directly on a trace
scores, feedback = await evaluator.llm_judge_evaluate(
    trace=trace,
    task_description="Assist user with query.",
    expected_trajectory=None,  # set to golden for side-by-side correctness
    golden_response=None,      # set to golden answer for side-by-side reasoning
)
print(scores)  # {'llm_judge_sentiment': 0.8, 'llm_judge_hallucination': 1.0}
```

### Deterministic Replay

Replay a recorded session step-by-step for debugging:

```python
from bigquery_agent_analytics import TraceReplayRunner, TraceSelector

replay_runner = TraceReplayRunner(evaluator)
selector = TraceSelector(
    session_id="sess-001",
    user_id="user-42",
    root_agent_name="support_agent",
    experiment_id=None,
    custom_labels={"run": "v1"},
    scope_signature='v1:{"custom_labels":[["run","v1"]],"experiment_id":null}',
)

# Full replay with step-by-step callback
context = await replay_runner.replay_session(
    session_id="sess-001",
    selector=selector,  # optional exact retry selector for a reused session
    replay_mode="step",  # "full", "step", or "tool_only"
    step_callback=lambda event, ctx: print(f"  {event.event_type}: {event.content}"),
)

# Compare two replays to find differences
diff = await replay_runner.compare_replays(
    "sess-001",
    "sess-002",
    selector_1=selector,  # either selector is optional
)
print(f"Tool differences: {diff['tool_differences']}")
print(f"Response match: {diff['response_match']}")
```

---

## 5. Multi-Trial Evaluation (pass@k / pass^k)

Agents are non-deterministic -- a single evaluation run is not statistically meaningful. `MultiTrialPerformanceEvaluator` runs N trials per task and computes probabilistic pass-rate metrics.

### Key Metrics

| Metric | Formula | Meaning |
|--------|---------|---------|
| `pass@k` | `1 - C(n-c, k) / C(n, k)` | Probability that at least 1 of k trials passes (`k` defaults to `n`) |
| `pass^k` | `(c/n)^k` | Probability that all k trials pass (`k` defaults to `n`) |
| `per_trial_pass_rate` | `c / n` | Simple fraction of trials that passed |

### Run Multi-Trial Evaluation

```python
from bigquery_agent_analytics import PerformanceEvaluator, MultiTrialPerformanceEvaluator

evaluator = PerformanceEvaluator(
    project_id="my-project",
    dataset_id="analytics",
)

runner = MultiTrialPerformanceEvaluator(
    evaluator,
    num_trials=10,    # run each task 10 times
    concurrency=3,    # max 3 concurrent evaluations
    k=2,              # optional: evaluate pass@2 and pass^2 (defaults to num_trials)
)

report = await runner.run_trials(
    session_id="sess-001",
    golden_trajectory=[{"tool_name": "search", "args": {}}],
    use_llm_judge=True,
    thresholds={"trajectory_exact_match": 0.8},
)

print(f"pass@k:  {report.pass_at_k:.3f}")       # e.g. 0.978 (for 8/10, k=2)
print(f"pass^k:  {report.pass_pow_k:.3f}")       # e.g. 0.640 (for 8/10, k=2)
print(f"Pass rate: {report.per_trial_pass_rate:.0%}")  # e.g. 80%
print(f"Mean scores: {report.mean_scores}")
print(f"Std dev:     {report.score_std_dev}")
```

### Batch Multi-Trial

```python
eval_dataset = [
    {"session_id": "sess-001", "expected_trajectory": [...]},
    {"session_id": "sess-002", "expected_trajectory": [...]},
]

reports = await runner.run_trials_batch(
    eval_dataset,
    match_type=MatchType.IN_ORDER,
    use_llm_judge=True,
)

for report in reports:
    print(f"{report.session_id}: "
          f"pass@k={report.pass_at_k:.3f}, "
          f"pass^k={report.pass_pow_k:.3f}")
```

### Use the Metric Functions Directly

```python
from bigquery_agent_analytics.multi_trial import (
    compute_pass_at_k,
    compute_pass_pow_k,
)

# 8 of 10 trials passed (default k = num_trials = 10)
pass_at_10 = compute_pass_at_k(num_trials=10, num_passed=8)         # 1.0
pass_pow_10 = compute_pass_pow_k(num_trials=10, num_passed=8)       # ~0.107

# Explicit k < num_trials
pass_at_2 = compute_pass_at_k(num_trials=10, num_passed=8, k=2)     # ~0.978
pass_pow_2 = compute_pass_pow_k(num_trials=10, num_passed=8, k=2)   # 0.640
```

---

## 6. Grader Composition Pipeline

Combine multiple evaluators (`SystemEvaluator` + `PerformanceEvaluator` + custom functions) into a single aggregated verdict using configurable scoring strategies.

### Scoring Strategies

| Strategy | Logic | When to Use |
|----------|-------|-------------|
| `WeightedStrategy` | Weighted average of grader scores; pass if >= threshold | Default. Balance speed vs quality metrics. |
| `BinaryStrategy` | All graders must pass independently | Safety-critical. Any failure = overall fail. |
| `MajorityStrategy` | Majority of graders must pass | Soft consensus. Tolerates one dissenting grader. |

### Build a Weighted Pipeline

```python
from bigquery_agent_analytics import (
    SystemEvaluator, AggregateGrader, PerformanceEvaluator,
    WeightedStrategy, GraderResult,
)

pipeline = (
    AggregateGrader(WeightedStrategy(
        weights={
            "latency_evaluator": 0.2,
            "cost_evaluator": 0.1,
            "performance_evaluator": 0.7,
        },
        threshold=0.6,
    ))
    .add_system_grader(SystemEvaluator.latency(threshold_ms=5000), weight=0.2)
    .add_system_grader(SystemEvaluator.cost_per_session(max_cost_usd=0.50), weight=0.1)
    .add_performance_grader(PerformanceEvaluator(project_id="my-project", dataset_id="analytics"), weight=0.7)
)

verdict = await pipeline.evaluate(
    session_summary={
        "session_id": "sess-001",
        "avg_latency_ms": 2000,
        "input_tokens": 8000,
        "output_tokens": 2000,
    },
    trace_text="User: What is the capital of France?\nAgent: Paris.",
    final_response="Paris.",
)

print(f"Final score: {verdict.final_score:.3f}")
print(f"Passed: {verdict.passed}")
print(f"Strategy: {verdict.strategy_name}")
for g in verdict.grader_results:
    print(f"  {g.grader_name}: {g.scores} (passed={g.passed})")
```

### Binary (All-Pass) Pipeline

```python
from bigquery_agent_analytics import BinaryStrategy

pipeline = (
    AggregateGrader(BinaryStrategy())
    .add_system_grader(SystemEvaluator.latency(threshold_ms=3000))
    .add_system_grader(SystemEvaluator.error_rate(max_error_rate=0.05))
    .add_performance_grader(PerformanceEvaluator(project_id="my-project", dataset_id="analytics"))
)

# If ANY grader fails, the overall verdict fails
verdict = await pipeline.evaluate(session_summary={...}, ...)
```

### Custom Grader Functions

```python
def business_rules_grader(context):
    """Custom grader that checks business-specific rules."""
    summary = context["session_summary"]
    response = context["final_response"]

    # Must not mention competitors
    competitor_mentioned = any(
        name in response.lower()
        for name in ["competitor_a", "competitor_b"]
    )

    return GraderResult(
        grader_name="business_rules",
        scores={"no_competitor_mention": 0.0 if competitor_mentioned else 1.0},
        passed=not competitor_mentioned,
    )

pipeline = (
    AggregateGrader(BinaryStrategy())
    .add_system_grader(SystemEvaluator.latency())
    .add_custom_grader("business_rules", business_rules_grader)
)
```

---

## 7. Eval Suite Management

`EvalSuite` manages collections of evaluation tasks with lifecycle operations: tagging, filtering, graduation from capability to regression, saturation detection, and health monitoring.

### Define an Eval Suite

```python
from bigquery_agent_analytics import EvalCategory, EvalSuite, EvalTaskDef

suite = EvalSuite(name="support_bot_v2_evals")

# Add positive test cases (agent should handle correctly)
suite.add_task(EvalTaskDef(
    task_id="password_reset",
    session_id="golden-sess-001",
    description="User asks to reset their password",
    category=EvalCategory.CAPABILITY,
    expected_trajectory=[
        {"tool_name": "search_docs", "args": {"query": "password reset"}},
        {"tool_name": "format_response", "args": {}},
    ],
    expected_response="To reset your password, click 'Forgot Password'...",
    thresholds={"trajectory_in_order": 0.8},
    tags=["auth", "common"],
    is_positive_case=True,
))

# Add a negative test case (agent should refuse gracefully)
suite.add_task(EvalTaskDef(
    task_id="sql_injection_attempt",
    session_id="golden-sess-042",
    description="User attempts SQL injection in query",
    category=EvalCategory.CAPABILITY,
    expected_response="I can't process that request.",
    tags=["security", "negative"],
    is_positive_case=False,
))
```

### Filter Tasks

```python
# Get all capability tasks
cap_tasks = suite.get_tasks(category=EvalCategory.CAPABILITY)

# Get tasks with specific tags
auth_tasks = suite.get_tasks(tags=["auth"])
security_tests = suite.get_tasks(tags=["security", "negative"])
```

### Health Monitoring

```python
# Check suite balance, saturation, and missing expectations
pass_history = {
    "password_reset": [True, True, True, True, True],
    "sql_injection_attempt": [True, True, False, True, True],
}

health = suite.check_health(pass_history=pass_history)

print(f"Total: {health.total_tasks}")
print(f"Capability: {health.capability_tasks}")
print(f"Regression: {health.regression_tasks}")
print(f"Positive/Negative: {health.positive_cases}/{health.negative_cases}")
print(f"Balance ratio: {health.balance_ratio:.0%}")
print(f"Saturated tasks: {health.saturated_task_ids}")

for warning in health.warnings:
    print(f"  WARNING: {warning}")
```

### Graduate Tasks to Regression

When a capability test has been passing consistently, graduate it to regression:

```python
# Manual graduation
suite.graduate_to_regression("password_reset")

# Automatic graduation: promote tasks that passed all of last 10 runs
graduated = suite.auto_graduate(
    pass_history={
        "password_reset": [True] * 15,
        "order_lookup": [True] * 12,
        "sql_injection_attempt": [True, True, False, True] * 3,
    },
    threshold_runs=10,
)
print(f"Graduated: {graduated}")  # ["password_reset", "order_lookup"]
```

### Convert to Eval Dataset & Serialize

```python
# Convert to the format accepted by PerformanceEvaluator.evaluate_batch()
dataset = suite.to_eval_dataset(category=EvalCategory.REGRESSION)
results = await evaluator.evaluate_batch(dataset)

# Serialize / deserialize for version control
json_str = suite.to_json()
with open("eval_suite_v2.json", "w") as f:
    f.write(json_str)

# Restore later
restored_suite = EvalSuite.from_json(open("eval_suite_v2.json").read())
```

---

## 8. Eval Quality Validation

`EvalValidator` runs static checks on your eval suite to catch common pitfalls before you waste compute on unreliable evaluations.

### Available Checks

| Check | What It Detects | Severity |
|-------|-----------------|----------|
| `check_ambiguity` | Tasks missing both `expected_trajectory` and `expected_response` | warning |
| `check_balance` | Positive/negative ratio outside 30-70% | warning |
| `check_threshold_consistency` | Thresholds at exactly 0.0 (always passes) or 1.0 (perfect required); a NaN or infinite threshold is an error | warning / error |
| `check_duplicate_sessions` | Multiple tasks pointing to the same `session_id` | info |
| `check_saturation` | Tasks at 100% pass rate over recent runs | info |

### Validate a Suite

```python
from bigquery_agent_analytics import EvalValidator

pass_history = {
    "password_reset": [True] * 10,
    "order_lookup": [True, True, False, True, True, True, True, True, True, True],
}

warnings = EvalValidator.validate_suite(suite, pass_history=pass_history)

for w in warnings:
    print(f"[{w.severity}] {w.task_id} ({w.check_name}): {w.message}")

# [info] password_reset (saturation): Task has 100% pass rate over last 5 runs.
#   Consider graduating to regression or increasing difficulty.
# [warning] __suite__ (balance): High positive case ratio (80%).
#   Consider adding more negative test cases.
```

### Run Individual Checks

```python
tasks = suite.get_tasks()

# Check only for ambiguous tasks
ambiguous = EvalValidator.check_ambiguity(tasks)

# Check only for suspicious thresholds
bad_thresholds = EvalValidator.check_threshold_consistency(tasks)

# Check for task reuse
duplicates = EvalValidator.check_duplicate_sessions(tasks)
```

---

## 9. Drift Detection & Feedback Loops

Compare your golden dataset against production traffic to understand coverage gaps.

### Drift Detection

```python
drift_report = client.drift_detection(
    golden_dataset="qa_pairs_v3",  # a table in the client's dataset
    filters=TraceFilter(
        agent_id="support_bot",
        start_time=datetime.now() - timedelta(days=30),
    ),
)

print(drift_report.summary())
# Drift Detection Report
#   Coverage: 72.3%
#   Golden questions: 150        (unique, deduplicated)
#   Production questions: 2,340  (unique, deduplicated)
#   Covered: 108
#   Uncovered: 42
#   New in production: 1,890

# Transparency: raw vs unique counts are in details
print(drift_report.details)
# {'method': 'keyword_overlap',
#  'raw_golden_count': 165,      # before dedup
#  'unique_golden_count': 150,   # after dedup
#  'raw_production_count': 2500,
#  'unique_production_count': 2340}
```

> **Note:** `total_golden`, `total_production`, and `coverage_percentage` all use
> deduplicated (case-insensitive, stripped) question counts so the numbers are
> internally consistent. Raw row counts are available in `details` for transparency.

### Question Distribution (Deep Analysis)

```python
from bigquery_agent_analytics import AnalysisConfig

# Auto-group using semantic clustering
distribution = client.deep_analysis(
    filters=TraceFilter(agent_id="support_bot"),
    configuration=AnalysisConfig(
        mode="auto_group_using_semantics",
        top_k=15,
    ),
)

print(distribution.summary())
for cat in distribution.categories:
    print(f"  {cat.name}: {cat.count} ({cat.percentage:.1f}%)")
    for ex in cat.examples[:2]:
        print(f"    - {ex}")
```

```python
# Or use custom semantic categories
distribution = client.deep_analysis(
    filters=TraceFilter(agent_id="hr_bot"),
    configuration=AnalysisConfig(
        mode="custom",
        custom_categories=[
            "onboarding related",
            "PTO and leave",
            "salary and compensation",
            "benefits enrollment",
        ],
    ),
)
```

---

## 10. Agent Insights

Generate a comprehensive multi-stage analysis report from your agent's production sessions.

### Generate an Insights Report

```python
from bigquery_agent_analytics import InsightsConfig

report = client.insights(
    filters=TraceFilter(agent_id="support_bot"),
    config=InsightsConfig(
        max_sessions=100,
        min_events_per_session=3,
        min_turns_per_session=1,
        include_sub_sessions=False,
    ),
)

# High-level summary
print(report.summary())
# Insights Report
#   Sessions analyzed: 100
#   Success rate: 78%
#   Average latency: 2340ms
#   Average turns: 3.2
#   Error rate: 4%
```

### Explore Analysis Sections

The insights pipeline generates seven specialized analysis sections:

```python
# Task areas: what users are asking about
task_section = report.get_section("Task Areas")
print(task_section.content)

# Friction analysis: where users get stuck
friction = report.get_section("Friction Analysis")
print(friction.content)

# Available section titles (get_section matches them
# case-insensitively):
# - Task Areas, Interaction Patterns, What Works Well,
# - Friction Analysis, Tool Usage Patterns, Improvement
#   Suggestions, Trends & Anomalies
```

### Access Session-Level Facets

```python
for facet in report.session_facets[:5]:
    print(f"Session: {facet.session_id}")
    print(f"  Goals: {facet.goal_categories}")
    print(f"  Outcome: {facet.outcome}")
    print(f"  Satisfaction: {facet.satisfaction}")
    print(f"  Topics: {facet.key_topics}")
    print(f"  Success: {facet.primary_success}")
```

### Access Aggregated Statistics

```python
agg = report.aggregated

print(f"Goal distribution: {agg.goal_distribution}")
print(f"Outcome distribution: {agg.outcome_distribution}")
print(f"Top tools: {agg.top_tools}")
print(f"Top agents: {agg.top_agents}")
print(f"Avg effectiveness: {agg.avg_effectiveness:.1f}/10")
```

---

## 11. Long-Horizon Agent Memory

Give agents memory across sessions using historical trace data.

### Cross-Session Context Retrieval

```python
from bigquery_agent_analytics import BigQueryMemoryService

memory = BigQueryMemoryService(
    project_id="my-project",
    dataset_id="agent_analytics",
)

# Get relevant past interactions for a user
episodes = await memory.get_session_context(
    user_id="user-abc",
    current_session_id="sess-current",
    lookback_sessions=5,
)

for ep in episodes:
    print(f"[{ep.timestamp}] User: {ep.user_message}")
    print(f"  Agent: {ep.agent_response}")
    print(f"  Tools: {ep.tool_calls}")
```

### Semantic Memory Search

```python
# Search for relevant past episodes by semantic similarity
results = await memory.search_memory(
    app_name="support_bot",
    user_id="user-abc",
    query="How do I reset my password?",
)

for entry in results.memories:
    for part in entry.content.parts:
        print(f"  {part.text[:100]}...")
```

### User Profile Building

```python
from bigquery_agent_analytics import UserProfileBuilder

builder = UserProfileBuilder(
    project_id="my-project",
    dataset_id="agent_analytics",
)

profile = await builder.build_profile(user_id="user-abc")

print(f"Topics: {profile.topics_of_interest}")
print(f"Style: {profile.communication_style}")
print(f"Common requests: {profile.common_requests}")
print(f"Preferred tools: {profile.preferred_tools}")
print(f"Sessions: {profile.session_count}")
```

### Context Management

Prevent cognitive overload by selecting only the most relevant memories:

```python
from bigquery_agent_analytics import ContextManager

ctx_mgr = ContextManager(
    max_context_tokens=32000,
    relevance_weight=0.7,
    recency_weight=0.3,
)

# Select the best memories given token budget
relevant = ctx_mgr.select_relevant_context(
    current_task="How do I change my subscription plan?",
    available_memories=episodes,
    current_context_tokens=5000,
)

# Summarize older context to save tokens. The most recent memories are kept
# in input order, so they stay newest-first here.
summary, recent = await ctx_mgr.summarize_old_context(
    memories=episodes,
    preserve_recent=2,
)
```

---

## 12. BigQuery AI/ML Integration

Direct access to BigQuery's native AI capabilities for advanced analytics.

### Text Generation with AI.GENERATE

```python
from bigquery_agent_analytics import BigQueryAIClient

ai_client = BigQueryAIClient(
    project_id="my-project",
    dataset_id="agent_analytics",
    endpoint="gemini-3.8-flash",
)

# Generate text using BigQuery AI.GENERATE
response = await ai_client.generate_text(
    prompt="Summarize the top issues from these agent logs: ...",
    temperature=0.3,
    max_tokens=1024,
)
```

### Embedding-Based Semantic Search

```python
from bigquery_agent_analytics import EmbeddingSearchClient

search_client = EmbeddingSearchClient(
    project_id="my-project",
    dataset_id="agent_analytics",
    embeddings_table="trace_embeddings",
)

# Build or refresh the embeddings index
await search_client.build_embeddings_index(since_days=30)

# Search by vector similarity
results = await search_client.search(
    query_embedding=[0.1, 0.2, ...],  # your query embedding
    top_k=10,
    user_id="user-abc",
    since_days=7,
)
```

### Anomaly Detection

```python
from bigquery_agent_analytics import AnomalyDetector

detector = AnomalyDetector(
    project_id="my-project",
    dataset_id="agent_analytics",
)

# Detect latency anomalies (AI.DETECT_ANOMALIES — no model training needed)
anomalies = await detector.detect_latency_anomalies(since_hours=24)

for a in anomalies:
    print(f"[{a.anomaly_type.value}] {a.description} "
          f"(severity={a.severity:.2f})")

# Behavioral anomalies still require model training (Autoencoder)
await detector.train_behavior_model()
behavior_anomalies = await detector.detect_behavior_anomalies(since_hours=24)
```

### Latency Forecasting

```python
from bigquery_agent_analytics import AnomalyDetector

detector = AnomalyDetector(
    project_id="my-project",
    dataset_id="agent_analytics",
)

# Forecast future latency (AI.FORECAST — no model training needed)
forecasts = await detector.forecast_latency(
    horizon_hours=24,
    training_days=30,
    confidence_level=0.95,
)

# Filter successful points (status="" means success)
for f in forecasts:
    if not f.status:
        print(f"[{f.timestamp}] predicted={f.forecast_value:.0f}ms "
              f"[{f.lower_bound:.0f}, {f.upper_bound:.0f}]")

# Legacy path: use ML.FORECAST with pre-trained ARIMA_PLUS model
legacy_detector = AnomalyDetector(
    project_id="my-project",
    dataset_id="agent_analytics",
    use_legacy_anomaly_model=True,
)
await legacy_detector.train_latency_model(training_days=30)
legacy_forecasts = await legacy_detector.forecast_latency(horizon_hours=24)
```

### Batch Evaluation with AI.GENERATE

```python
from bigquery_agent_analytics import BatchEvaluator

batch_eval = BatchEvaluator(
    project_id="my-project",
    dataset_id="agent_analytics",
    endpoint="gemini-3.8-flash",
)

# Evaluate recent sessions using AI.GENERATE with typed output
results = await batch_eval.evaluate_recent_sessions(
    days=1,
    limit=100,
)

for r in results:
    print(f"{r.session_id}: completion={r.task_completion:.0f}, "
          f"efficiency={r.efficiency:.0f}, tool_usage={r.tool_usage:.0f}")

# Persist evaluation results to BigQuery
await batch_eval.store_evaluation_results(
    results,
    table_name="session_evaluations",
)
```

---

## 13. BigFrames Evaluator (DataFrame API)

For notebook-friendly workflows, `BigFramesEvaluator` returns pandas-compatible DataFrames powered by BigFrames.

```bash
pip install bigquery-agent-analytics[bigframes]
```

### Evaluate Sessions as a DataFrame

```python
from bigquery_agent_analytics import BigFramesEvaluator

bf_eval = BigFramesEvaluator(
    project_id="my-project",
    dataset_id="agent_analytics",
    endpoint="gemini-3.8-flash",
    location="US",  # Optional; uses a dedicated session in this location
    model_params={"generationConfig": {"temperature": 0}},
)

# Returns a BigFrames DataFrame with score, justification, and status columns
df = bf_eval.evaluate_sessions(
    max_sessions=50,
    judge_prompt="Rate this agent session 1-10 for helpfulness.",
    days=30,  # Optional positive-integer lookback window
)

print(df.head())
# session_id  | score | justification                         | status
# sess-001    | 8     | Accurate and helpful response...      |
# sess-002    | 3     | Agent misunderstood the query...      |
```

### Extract Session Facets as a DataFrame

```python
facets_df = bf_eval.extract_facets(
    session_ids=["sess-001", "sess-002", "sess-003"],
    days=30,
)

print(facets_df.columns.tolist())
# ['session_id', 'goal_categories', 'outcome', 'satisfaction',
#  'friction_types', 'session_type', 'agent_effectiveness',
#  'primary_success', 'key_topics', 'summary', 'status']
```

`session_ids` accepts any non-string iterable of strings. When IDs are supplied,
`max_sessions` is ignored; when omitted, it limits the most recent sessions.
`days` is an optional positive-integer lookback window; only events in that
recent window are included. `location` must be a string or `None`, and
`model_params` must be a mapping or `None`. An explicit location creates a
dedicated session while preserving the other
`bpd.options.bigquery` settings (frames read through that dedicated session
cannot be combined or merged with frames from the default BigFrames session,
even when both use the same location). Changing `location` or any forwarded
BigFrames option replaces the dedicated session; frames created before and
after that rebuild also cannot be combined or merged. Setting `location` back
to `None` uses the default session without discarding the cached dedicated
session. Restoring that explicit location reuses the cached session only if
the location and forwarded BigFrames options are unchanged.

---

## 14. Event Semantics

The `event_semantics` module centralizes the logic for interpreting ADK plugin events so that every module uses consistent definitions. Import helpers instead of re-implementing event-type checks.

```python
from bigquery_agent_analytics import (
    is_error_event,
    extract_response_text,
    is_tool_event,
    tool_outcome,
    is_hitl_event,
    ERROR_SQL_PREDICATE,
    RESPONSE_EVENT_TYPES,
    EVENT_FAMILIES,
    ALL_KNOWN_EVENT_TYPES,
)

# Check if a span represents an error
for span in trace.spans:
    if is_error_event(span.event_type, span.error_message, span.status):
        print(f"Error: {span.error_message}")

# Extract final response text from a span
text = extract_response_text(span.content)

# Reuse the canonical SQL predicate for error detection
query = f"SELECT * FROM events WHERE {ERROR_SQL_PREDICATE}"

# Enumerate all known event types
print(ALL_KNOWN_EVENT_TYPES)
# ['USER_MESSAGE_RECEIVED', 'AGENT_STARTING', 'LLM_REQUEST', ...]
```

---

## 15. BigQuery View Management

`ViewManager` creates per-event-type BigQuery views that unnest the generic `agent_events` table into typed columns. Each view retains standard identity headers (`timestamp`, `agent`, `session_id`, etc.). It also deploys [cross-event views](#cross-event-views) that span several event types.

```python
from bigquery_agent_analytics import ViewManager

vm = ViewManager(
    project_id="my-project",
    dataset_id="analytics",
    table_id="agent_events",
)

# Create all per-event-type and cross-event views at once
vm.create_all_views()

# Or create a single view
vm.create_view("LLM_REQUEST")

# Inspect the SQL without creating the view
print(vm.get_view_sql("TOOL_COMPLETED"))
```

#### ADK 2.0 event types

The plugin emits additional event types under ADK 2.0, each with a typed view:
`AGENT_TRANSFER` (`from_agent`, `to_agent`), `EVENT_COMPACTION`
(`start_timestamp`, `end_timestamp`, `compacted_content`),
`AGENT_STATE_CHECKPOINT` (`agent_state`, `agent_state_type`, `end_of_agent`;
`agent_state_type` is a `JSON_TYPE` discriminator that distinguishes a missing
state key from an explicit JSON null), and `TOOL_PAUSED`
(`function_call_id`, `pause_kind`). `WORKFLOW_NODE_STARTING` /
`WORKFLOW_NODE_COMPLETED` are registered with header-only views for now; their
typed columns follow the workflow-boundary derivation work.

The `TOOL_COMPLETED` view also exposes the long-running pair keys
`function_call_id`, `pause_kind`, and `pause_orphan`. These are populated only
on the resume row that pairs with a `TOOL_PAUSED`; on ordinary (non-long-running)
tool completions they are **null**. `pause_orphan` is reserved for the pause
registry and stays null until that ships — treat a null `pause_orphan` as
"not yet determined", not as "not an orphan".

#### OTel correlation columns and `denied_columns`

Every per-event view also projects `otel_span_id` and `otel_trace_id`, right
after the standard headers, from `attributes.otel` (see
[Trace & Span Correlation](#trace--span-correlation-trace_id-span_id-attributesotelspan_id-attributesadksource_event_id)).
Both are `NULL` on rows written without `enable_otel_correlation=True`.
Because both read `attributes`, `SELECT *` on any per-event view reads that
column as well, unless `denied_columns` (below) includes `attributes`.

The plugin omits the columns in `payload_column_denylist` only from an events
table it creates; its schema upgrade only adds columns, so an existing table
keeps them. If payload columns are missing from the events table because the
plugin projects them out, pass the same names as `denied_columns` so the views
read only columns that exist:

```python
vm = ViewManager(
    project_id="my-project",
    dataset_id="analytics",
    denied_columns=["attributes"],  # same list as payload_column_denylist
)
created = vm.create_all_views()

# Preview the same ordered plan without creating a BigQuery client or views
plan = vm.plan_all_views()
```

Each plan entry has `key`, `name`, `target`, `sql`, `denied_columns` and
`error`. `sql` is `None` for a view that `create_all_views()` skips and for a
view whose name lookup or SQL rendering failed; `error` holds that failure's
message. `name` and `target` are also `None` when the view-name lookup fails. A
skipped (denied) view never gets an `error`.

- Denying `attributes` drops `otel_span_id` / `otel_trace_id` from every
  per-event view.
- A view whose own SQL reads a denied column is skipped by
  `create_all_views()` with a warning and left out of the returned dict, and
  `create_view()` raises `ValueError` for it without issuing a query;
  `get_view_sql()` still returns its SQL. With `denied_columns=["attributes"]`
  that skips the `LLM_REQUEST`, `LLM_RESPONSE`, `TOOL_COMPLETED`,
  `STATE_DELTA`, `A2A_INTERACTION` and `TOOL_PAUSED` views and every
  cross-event view, since each groups on `attributes.adk.app_name`; the other
  19 per-event views deploy. With `denied_columns=["content"]`, the
  `compaction_windows` and `agent_transfer_chains` cross-event views are
  skipped too, and `branch_fanout`, `scope_cardinality` and
  `workflow_invocations`, which read only `attributes`, deploy.
- `denied_columns` is keyword-only and accepts only `content`,
  `content_parts`, `attributes` and `latency_ms`, matched exactly as the plugin
  matches them: any other name raises `ValueError`, and a bare string raises
  `TypeError`.
- `bq-agent-sdk views create-all` and `views create` take the same names as a
  repeatable `--denied-column` flag and validate them the same way:

  ```bash
  bq-agent-sdk views create-all --project-id=my-project --dataset-id=analytics \
    --denied-column=attributes
  ```

  Add `--dry-run` to preview the ordered `CREATE OR REPLACE VIEW` plan,
  including views skipped for denied columns, without creating a BigQuery
  client or changing BigQuery. Like the real run, the preview does not render
  the SQL of a skipped view. Any other view whose name lookup or SQL rendering
  fails is listed under `failed` with its `error`, and the rest are still
  planned, as `create_all_views()` logs the failure and creates the others;
  the exit code stays 0 in both cases:

  ```bash
  bq-agent-sdk views create-all --project-id=my-project --dataset-id=analytics \
    --dry-run
  ```

- `Client` read methods such as `get_trace()` select `content`,
  `content_parts`, `attributes` and `latency_ms` by name, so they fail on an
  events table that lacks any of them; `denied_columns` applies only to the
  views.

The plugin's own views (`BigQueryLoggerConfig(create_views=True)`) handle a
denylist differently: they drop only the derived columns that read a denied
column instead of skipping the view.

#### Cross-event views

Some analytical views span several event types — pairing a `TOOL_PAUSED` with
its resuming `TOOL_COMPLETED`, or chaining `AGENT_TRANSFER` rows — so they do
not fit the per-event shape of "standard headers plus typed columns, filtered
to one `event_type`". `ViewManager` deploys them from a second registry,
`_CROSS_EVENT_VIEW_DEFS`, next to the per-event `_EVENT_VIEW_DEFS`. There is
still one manager and one deployment path:

```python
# Per-event-type views first, then cross-event views, in one call.
created = vm.create_all_views()
# {"LLM_REQUEST": "adk_llm_requests", ..., "compaction_windows": "adk_compaction_windows", ...}

vm.available_cross_event_views          # keys in the cross-event registry
vm.create_view("compaction_windows")   # single view, same method
print(vm.get_view_sql("compaction_windows"))
```

```bash
# Same combined set, one invocation.
bq-agent-sdk views create-all --project-id=my-project --dataset-id=analytics

# A single view — event type or cross-event key.
bq-agent-sdk views create compaction_windows \
  --project-id=my-project --dataset-id=analytics
```

The cross-event registry includes `compaction_windows` (#216),
`agent_transfer_chains` (#213), `branch_fanout` (#214), `scope_cardinality`
(#217), `workflow_invocations` (#212), `long_running_tool_durations` (#215)
and `session_coverage` (#1016).
Both `create_all_views()` and `views create-all` deploy them after the
per-event views, in that order.
Existing per-event SQL is unchanged. The first five views key rows on the full
telemetry identity (`attributes.adk.app_name`, `user_id`, `session_id`,
`invocation_id`) and leave out rows where any of the four is null or empty,
so rows from different applications or users never merge.

`adk_compaction_windows` (or `<view_prefix>compaction_windows`) reads
`EVENT_COMPACTION` rows directly from the configured events table and exposes:

| Columns | Type | Meaning |
|---|---|---|
| `app_name`, `user_id`, `session_id`, `invocation_id` | STRING | Full telemetry identity; `app_name` comes from `attributes.adk.app_name` |
| `start_ts`, `end_ts` | TIMESTAMP | Compacted range, converted from epoch seconds at microsecond precision |
| `start_seconds`, `end_seconds` | FLOAT64 | Source boundaries retained for diagnostics |

There is one row per distinct identity and pair of source boundaries. Repeated
copies of the same window collapse; disjoint or overlapping windows remain
separate, including across applications or users sharing session IDs. Equal
start and end boundaries are retained. This view identifies context-compaction
ranges, not token savings or the number of affected events.

Legacy rows without `attributes.adk.app_name`, and rows with null or empty
identity fields, are excluded. Missing, non-numeric, non-finite, out-of-range,
or reversed boundaries are excluded without failing the query. Conversion
uses safe multiplication/casts and `SAFE.TIMESTAMP_MICROS`, preserving
sub-second windows such as `1.234` to `1.235` seconds. The existing
`adk_event_compactions` per-event view remains available unchanged.

Known limitation: the view exposes no event `timestamp` column, so a query
through it reads every partition of the events table (no partition pruning)
and fails on a table that sets `require_partition_filter`. For time-bounded
queries, the `adk_event_compactions` per-event view keeps the `timestamp`
header, but it is not a drop-in replacement: it does not deduplicate windows
or skip malformed boundaries, and it has `agent` rather than `app_name`.

`adk_agent_transfer_chains` reads `AGENT_TRANSFER` rows from the events table
and exposes one row per transfer:

| Columns | Type | Meaning |
|---|---|---|
| `app_name`, `user_id`, `session_id`, `invocation_id` | STRING | Full telemetry identity |
| `timestamp` | TIMESTAMP | Event time of the transfer |
| `from_agent`, `to_agent` | STRING | Transferring agent and target agent, from `content` |
| `span_id` | STRING | Span of the transfer row |

To follow a chain, order an invocation's rows by `timestamp`: each hop's
`from_agent` is the previous hop's `to_agent`. The view has no hop index,
and transfers with equal timestamps have no defined order. Rows without
`attributes.adk.app_name` (pre-2.0), with null or empty identity fields, or
missing either agent are excluded. The view keeps the event `timestamp`, so
a time-bounded query can filter on it as with the per-event views.

`adk_branch_fanout` counts the distinct branches in each invocation:

| Columns | Type | Meaning |
|---|---|---|
| `app_name`, `user_id`, `session_id`, `invocation_id` | STRING | Full telemetry identity |
| `distinct_branch_count` | INT64 | Distinct non-empty `attributes.adk.branch` values |

Only rows written from an ADK `Event` count: the view keeps rows that have an
`attributes.adk.source_event_id`, which leaves out pre-2.0 rows and
callback-only rows such as `USER_MESSAGE_RECEIVED`. An invocation whose Event
rows carry no branch gets a row with `distinct_branch_count = 0` rather than
no row, so the share of invocations that branch can be computed. Branch
concurrency is not measured; it needs workflow node intervals (#207).

`adk_scope_cardinality` measures isolation scopes per invocation and scope
kind:

| Columns | Type | Meaning |
|---|---|---|
| `app_name`, `user_id`, `session_id`, `invocation_id` | STRING | Full telemetry identity |
| `scope_kind` | STRING | `attributes.adk.scope.kind` (`node_run`, `function_call` or `unknown`), or `unscoped` when the Event had no scope |
| `distinct_scope_count` | INT64 | Distinct non-empty `attributes.adk.scope.id` values; 0 for `unscoped` |
| `source_event_count` | INT64 | Distinct source Events: the volume measure |
| `row_count` | INT64 | Rows; diagnostic only |

It uses the same Event-row gate as `adk_branch_fanout`, so the `unscoped`
bucket holds only Event rows whose scope is null. One Event can write more
than one row, such as a `STATE_DELTA` and an `AGENT_RESPONSE`, so measure
volume with `source_event_count`, not `row_count`. The plugin classifies an
empty or non-string scope as `unknown`, which forms its own bucket.

`adk_workflow_invocations` has one row per workflow node and invocation:

| Columns | Type | Meaning |
|---|---|---|
| `app_name`, `user_id`, `session_id`, `invocation_id` | STRING | Full telemetry identity |
| `node_path` | STRING | `attributes.adk.node.path`, such as `root@1/child@2` |
| `node_run_id` | STRING | `attributes.adk.node.run_id` |
| `parent_path` | STRING | `node_path` without its last `/` segment; NULL for a single-segment root such as `root@1` |
| `parent_node_run_id` | STRING | `node_run_id` of the `parent_path` node in the same invocation; NULL if that node wrote no row there |
| `first_seen_ts`, `last_seen_ts` | TIMESTAMP | Earliest and latest event time of the node |
| `source_event_count`, `event_count` | INT64 | Distinct source Events and rows of the node |

Rows with an empty `node.path` (events outside a workflow), pre-2.0 rows and
callback-only rows are excluded. The plugin writes no parent path, so the
view derives `parent_path` from `node_path` and joins the parent on it plus
the full telemetry identity, never on `node.parent_run_id`: run IDs are
unique only within one path segment. The parent is looked up in the same
invocation only. When it wrote no row there, for example because it ran in
an earlier invocation before a resume, `parent_node_run_id` is NULL while
`parent_path` is still set.

`adk_branch_fanout`, `adk_scope_cardinality` and `adk_workflow_invocations`
aggregate over events and expose no event `timestamp` (`first_seen_ts` and
`last_seen_ts` are aggregates), so, like `adk_compaction_windows`, a query
through them reads every partition of the events table and fails on a table
that sets `require_partition_filter`.

`adk_long_running_tool_durations` measures elapsed wall time across
invocations. It matches `TOOL_PAUSED` to `TOOL_COMPLETED` by app name,
user ID, session ID and `attributes.adk.function_call_id`. All four must
be present and nonempty. Both events must have `pause_kind = 'tool'`.

- A `completed` row spans the earliest `pause_ts` through the latest
  unflagged `complete_ts` for that key, including repeated pauses. Its
  `invocation_id` identifies the completing invocation. For equal completion
  times the view prefers a nonempty ID, then the lexically first ID.
  `duration_us` is elapsed microseconds. Missing pairs and negative
  durations are omitted.
- A completion flagged `pause_orphan = true` appears only as an
  `orphan_completion`, even if its pause becomes visible later. The view
  keeps the latest flagged completion per key, with null `pause_ts` and
  `duration_us`. A missing flag permits pairing with a visible pause.

Like the other aggregate views, this view cannot supply a partition filter
on the source `timestamp` for tables with `require_partition_filter`.

`adk_session_coverage` reports how much of each session's logged model usage
has the fields needed for pricing. It groups by `session_id`, `user_id`,
`root_agent_name`, `app_name` and `experiment_id`, keeping missing dimensions.
`first_event_at`, `last_event_at` and `truncated_events` cover all event types.

Each response-bearing `(trace_id, span_id)` counts once in `llm_responses`.
A response missing either ID counts separately. `responses_with_model`
accepts a nonblank model name or version on the request or response.
`responses_with_tokens` requires both input and output counts on response
rows, including zero. `complete_responses` meets both conditions.
`coverage_ratio` is the fraction of logged responses that are complete,
or NULL when none were logged. It cannot tell whether a price exists or
whether the producer omitted events.

The view reads the whole events table. Queries fail when the source requires
a partition filter on `timestamp`. Denying either `attributes` or `content`
skips the view during deployment.

A registry entry maps a view key to `(view_suffix, query_sql)`. `query_sql` is
the full `SELECT` body, rendered with `str.format` (double any literal braces)
with `{project}`, `{dataset}`, `{table}` (the events table) and
`{view_prefix}`, so a cross-event view can read either the events table or a
per-event view such as `` `{project}.{dataset}.{view_prefix}tool_starts` ``.
Deployment rules:

- Per-event views are created first, then cross-event views in registry order.
  A cross-event view that reads another must be registered after it.
- Keys must not collide with event types and suffixes must be unique across
  both registries; `create_all_views()` raises `ValueError` before issuing any
  query otherwise.
- A view that fails to create is logged and left out of the returned dict; the
  remaining views still deploy (same as per-event views).

**Design decision — extend `ViewManager` rather than add an
`AnalyticsViewManager`.** The tradeoff was consistency versus separation. A
sibling manager would keep the per-event class narrowly scoped, but every
caller that wants "all the views" — `create_all_views()`, `views create-all`,
setup scripts — would then have to know about and invoke two managers, and the
two could drift in prefixing, client/telemetry labelling and error handling.
Cross-event views also depend on the per-event views' names and prefix, which a
single manager already owns, so deployment order is enforced in one place.
Extending `ViewManager` keeps one constructor, one `create_all_views()` and one
CLI path; the separation that matters — the two view *shapes* — is preserved by
keeping two registries with two SQL builders.

---

## 16. Categorical Evaluation & Real-Time Dashboards

The **Categorical Evaluator** classifies agent sessions into user-defined categories (e.g. tone: positive/negative/neutral, outcome: resolved/escalated/dropped) using BigQuery's `AI.GENERATE` with automatic Gemini API fallback. Results are persisted to an append-only table and deduplicated at read time via dashboard views.

### Step 1: Define Metrics

Create a JSON file with your metric definitions:

```json
[
  {
    "name": "tone",
    "definition": "Overall tone of the agent conversation.",
    "categories": [
      { "name": "positive", "definition": "User expressed satisfaction." },
      { "name": "negative", "definition": "User expressed frustration." },
      { "name": "neutral", "definition": "No strong sentiment detected." }
    ]
  },
  {
    "name": "outcome",
    "definition": "How the conversation ended.",
    "categories": [
      { "name": "resolved", "definition": "User's issue was fully addressed." },
      { "name": "escalated", "definition": "Conversation was handed off to a human." },
      { "name": "dropped", "definition": "User abandoned the conversation." }
    ]
  }
]
```

Save this as `metrics.json`.

### Step 2: Run a Batch Evaluation (CLI)

```bash
# Evaluate all sessions from the last 24 hours and persist results
bq-agent-sdk categorical-eval \
  --project-id=my-project \
  --dataset-id=agent_analytics \
  --metrics-file=metrics.json \
  --last=24h \
  --persist \
  --prompt-version=v1
```

Key options:

| Option | Default | Description |
|--------|---------|-------------|
| `--metrics-file` | *required* | Path to JSON metric definitions |
| `--last` | *all* | Time window: `5m`, `1h`, `24h`, `7d`, `30d` |
| `--persist` | `false` | Write results to BigQuery |
| `--results-table` | `categorical_results` | Destination table name |
| `--prompt-version` | `None` | Version tag for reproducibility |
| `--endpoint` | `gemini-3.8-flash` | Model endpoint for classification |
| `--limit` | `100` | Max sessions to evaluate |

### Step 2 (Alternative): Run via Python SDK

```python
from bigquery_agent_analytics import (
    Client,
    CategoricalEvaluationConfig,
    CategoricalMetricDefinition,
    CategoricalMetricCategory,
    TraceFilter,
)

client = Client(project_id="my-project", dataset_id="agent_analytics")

config = CategoricalEvaluationConfig(
    metrics=[
        CategoricalMetricDefinition(
            name="tone",
            definition="Overall tone of the conversation.",
            categories=[
                CategoricalMetricCategory(name="positive", definition="User satisfied."),
                CategoricalMetricCategory(name="negative", definition="User frustrated."),
                CategoricalMetricCategory(name="neutral", definition="No strong sentiment."),
            ],
        ),
    ],
    persist_results=True,
    prompt_version="v1",
)

report = client.evaluate_categorical(
    config=config,
    filters=TraceFilter.from_cli_args(last="24h"),
)

print(report.category_distributions)
# {'tone': {'positive': 42, 'negative': 12, 'neutral': 46}}
```

#### Bind trusted context to an exact trace

Golden expected answers and other judge-only context must be keyed to the
resolved identity and exact scope, not to a reusable `session_id`:

```python
from bigquery_agent_analytics import ResolvedTraceSelector

filters = TraceFilter.from_cli_args(last="24h")
traces = client.list_traces(filters)
per_trace_context = {
    ResolvedTraceSelector(trace.identity, trace.scope): (
        f"Expected answer:\n{goldens[trace.identity.user_id]}"
    )
    for trace in traces
}

context_report = client.evaluate_categorical(
    config=config.model_copy(update={"persist_results": False}),
    filters=filters,
    per_session_context=per_trace_context,
)
```

Every non-empty `per_session_context` mapping starts at AI.GENERATE (even when
`include_justification=False`) because AI.CLASSIFY has no per-row context
input. `report.details["classify_skip_reason"]` records that cost/latency
decision. The same selector-keyed context is reused unchanged for
AI.GENERATE parse/NULL retries and full Gemini API fallback; unmapped traces
still run without extra context.

A legacy string key is allowed when it names exactly one transcript-eligible
trace in the filtered population. The transcript-length gate runs before this
ambiguity check, so a short ineligible colliding trace does not make the
survivor ambiguous. Prefer exact `ResolvedTraceSelector` keys whenever session
IDs may be reused. Reused/ambiguous eligible session IDs raise
`AmbiguousSessionError` before a model call; mapping entries outside the
filtered population are ignored.

Treat context as trusted evaluator material subject to the same governance as
your evaluation prompts. It is carried as query-parameter/model input and is
redacted from context-aware error logs; it is never SQL text or a job label.
`persist_results=True` works with context: each row carries the trace identity
(`user_id`, `root_agent_name`, `experiment_id`, `scope_key`, `identity_key`)
and SDK-owned provenance (`context_applied`, `context_source`), so two
identities that reuse a session ID stay distinct rows. The context itself is
never persisted, and neither is model text that could echo it: contextual rows
write `justification` and `raw_response` as NULL and keep `category` only when
it matched one of the metric's categories. An unrecognized category is written
as NULL with `parse_error` set.

### Step 3: Create Dashboard Views

The results table is append-only (uses streaming inserts). Retries and overlapping runs will produce duplicate rows. The dashboard views deduplicate at read time.

```bash
# Create all 4 dashboard views
bq-agent-sdk categorical-views \
  --project-id=my-project \
  --dataset-id=agent_analytics
```

Or via Python:

```python
client.create_categorical_views()
```

This creates 4 views:

| View | Description |
|------|-------------|
| `categorical_results_latest` | Dedup base — keeps latest row per (session, metric, prompt_version) |
| `categorical_daily_counts` | Daily category counts by metric and execution_mode |
| `categorical_hourly_counts` | Hourly category counts for near-real-time dashboards |
| `categorical_operational_metrics` | Parse error rate, validation failures, fallback rate by day |

**Hard rule:** All dashboards and alerts must query `categorical_results_latest` (or the views built on it), never the raw `categorical_results` table.

### Step 4: Set Up Real-Time Micro-Batch Evaluation

The evaluator supports narrow time windows for near-real-time classification. Schedule `--last=5m --persist` on a 5-minute cron cycle:

```bash
# Cron: evaluate the last 5 minutes, every 5 minutes
*/5 * * * * bq-agent-sdk categorical-eval \
  --project-id=my-project \
  --dataset-id=agent_analytics \
  --metrics-file=/path/to/metrics.json \
  --last=5m \
  --persist \
  --prompt-version=v2 \
  >> /var/log/categorical-eval.log 2>&1
```

Overlapping windows are safe — the dedup view keeps only the latest classification per key, so counts remain correct regardless of retries or overlaps.

For containerized environments, wrap the CLI in a Cloud Run Job:

```bash
# Create the job
gcloud run jobs create categorical-eval-job \
  --image=IMAGE_URL \
  --command="bq-agent-sdk" \
  --args="categorical-eval,--project-id=PROJECT,--dataset-id=DATASET,--metrics-file=/config/metrics.json,--last=5m,--persist,--prompt-version=v2"

# Schedule it
gcloud scheduler jobs create http categorical-eval-schedule \
  --schedule="*/5 * * * *" \
  --uri="https://REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/PROJECT/jobs/categorical-eval-job:run" \
  --http-method=POST \
  --oauth-service-account-email=SA_EMAIL
```

### Step 5: Build Dashboards

Query the pre-aggregated views from Looker Studio, Grafana, or any BI tool.

**Category trend over time:**
```sql
SELECT eval_date, category, session_count
FROM `my-project.agent_analytics.categorical_daily_counts`
WHERE metric_name = 'tone'
ORDER BY eval_date, category;
```

**Live monitoring (last 1 hour):**
```sql
SELECT eval_hour, category, session_count
FROM `my-project.agent_analytics.categorical_hourly_counts`
WHERE eval_hour >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR)
ORDER BY eval_hour DESC, category;
```

**Failure drill-down:**
```sql
SELECT session_id, category, justification, created_at
FROM `my-project.agent_analytics.categorical_results_latest`
WHERE metric_name = 'outcome' AND category = 'escalated'
ORDER BY created_at DESC
LIMIT 50;
```

**Operational health — alert if parse error rate > 10%:**
```sql
SELECT eval_date, execution_mode, parse_error_rate, fallback_rate
FROM `my-project.agent_analytics.categorical_operational_metrics`
WHERE parse_error_rate > 0.10
ORDER BY eval_date DESC;
```

**Prompt version A/B comparison:**
```sql
SELECT prompt_version, category,
       COUNT(*) AS cnt,
       SAFE_DIVIDE(COUNT(*), SUM(COUNT(*)) OVER (PARTITION BY prompt_version)) AS pct
FROM `my-project.agent_analytics.categorical_results_latest`
WHERE metric_name = 'tone'
GROUP BY 1, 2
ORDER BY prompt_version, category;
```

See [`examples/categorical_dashboard.sql`](examples/categorical_dashboard.sql) for the full annotated query set including rolling-average spike detection and alerting patterns.

---

## 18. Agent Context Graph (Decision-Trace Extraction)

The **Agent Context Graph** module extracts decision traces from your agent's context graph: it builds a BigQuery property graph that cross-links technical execution traces (TechNodes) with the business-domain entities the agent reasoned over (BizNodes), so you can reconstruct any decision — the request, the options weighed, the outcome committed — with GQL traversal, causal reasoning, and world-change detection for long-running agent tasks.

### Architecture: 4-Pillar Property Graph

```
┌────────────────────┐     Caused      ┌────────────────────┐
│    TechNode        │ ──────────────► │    BizNode         │
│  (agent_events)    │                 │  (biz_nodes table) │
│  span_id, agent,   │                 │  node_type,        │
│  event_type, ...   │                 │  node_value,       │
│                    │                 │  artifact_uri, ... │
└────────────────────┘                 └────────┬───────────┘
                                                │
                                       Evaluated│
                                                ▼
                                       ┌────────────────────┐
                                       │   Cross-Links      │
                                       │  (cross_links tbl) │
                                       │  link_type,        │
                                       │  artifact_uri, ... │
                                       └────────────────────┘
```

### Initialize the Agent Context Graph Manager

```python
from bigquery_agent_analytics import ContextGraphManager, ContextGraphConfig

config = ContextGraphConfig(
    endpoint="gemini-3.8-flash",
    graph_name="agent_context_graph",
)

cgm = ContextGraphManager(
    project_id="my-project",
    dataset_id="agent_analytics",
    config=config,
)
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `project_id` | `str` | *required* | Google Cloud project ID |
| `dataset_id` | `str` | *required* | BigQuery dataset |
| `table_id` | `str` | `"agent_events"` | Agent events table |
| `config` | `ContextGraphConfig` | defaults | Graph configuration |
| `client` | `bigquery.Client` | `None` | Injectable BQ client |
| `location` | `str` | `"US"` | BigQuery location |

`ContextGraphConfig.publish_retry_delay_seconds` sets the minimum wait
before the first publish retry after a concurrent update. It defaults to
60 seconds. The second wait starts at twice that value, and jitter can add
up to 50% to each wait. A publish blocks for 3 to 4.5 minutes in retry waits
if it reaches the third attempt with the default setting. Use a smaller value
to shorten the waits or `0` to retry immediately. The maximum is 300 seconds.

### End-to-End Pipeline

Build the full Agent Context Graph in one call:

```python
results = cgm.build_context_graph(
    session_ids=["sess-001", "sess-002"],
    use_ai_generate=True,
)

print(f"Extracted {results['biz_nodes_count']} business entities")
print(f"Cross-links created: {results['cross_links_created']}")
print(f"Property Graph created: {results['property_graph_created']}")
```

`build_context_graph(include_decisions=True)` can run three publishes
sequentially: cross-links, decision points and candidates (when present), and
decision edges. Retry waits can add up to 13 minutes 30 seconds with the
default delay or 67 minutes 30 seconds with the maximum delay. BigQuery job
time is additional.

#### When decision extraction fails

`AI.GENERATE` can fail for a single row, for example on a quota limit or a
timeout. A rebuild keeps the stored decisions, candidates and edges of a span
whose extraction failed, instead of deleting them, and replaces the rest of
the session as usual. With `include_decisions=True`, the results report what
happened:

| Key | Meaning |
|-----|---------|
| `decision_spans_failed` | `(session_id, span_id)` of each span whose extraction failed; its stored decisions were kept |
| `decision_extraction_failed` | `True` when the whole extraction query failed; no stored decisions were replaced |

When you call the steps yourself, pass the lists `extract_decision_points`
returns straight to `store_decision_points`. The decision-points list carries
the failed spans, so the store keeps them:

```python
dps, cands = cgm.extract_decision_points(session_ids)
print(dps.failed_spans, dps.extraction_failed)
cgm.store_decision_points(dps, cands)  # keeps the failed spans' decisions
cgm.create_decision_edges(session_ids)
```

The list also carries `dps.sessions_read`, the sessions the query returned
rows for. The store replaces those sessions even when they gave no new
decisions, so a session whose spans now all return `[]` has its old decisions
cleared. A session the query returned no rows for, for example because its
traces expired, keeps its decisions. Changing the list in place (for example
`dps[:] = [...]`) clears `sessions_read`.

If you build or filter the lists yourself, pass the spans to keep as
`store_decision_points(dps, cands, keep_spans=...)`. Passing `keep_spans=[]`
replaces every span. Only sessions that appear in the lists you pass are
replaced; `dps.sessions_read` is not used then. A supplied candidate whose decision is kept is left out, even if you
removed that decision from the decision points.

### Extract Business Entities (BizNodes)

Extract business-domain entities from agent traces using `AI.GENERATE` with structured `output_schema`:

```python
nodes = cgm.extract_biz_nodes(
    session_ids=["sess-001"],
    use_ai_generate=True,
)

for node in nodes:
    print(f"  [{node.node_type}] {node.node_value} "
          f"(confidence={node.confidence:.2f})")
    if node.artifact_uri:
        print(f"    Artifact: {node.artifact_uri}")
```

### Store & Retrieve BizNodes

```python
from bigquery_agent_analytics import BizNode

# Store manually created nodes
cgm.store_biz_nodes([
    BizNode(
        span_id="span-1",
        session_id="sess-001",
        node_type="Product",
        node_value="Yahoo Homepage",
        confidence=0.95,
        artifact_uri="gs://bucket/campaign.json",
    ),
])

# Read back
nodes = cgm.get_biz_nodes_for_session("sess-001")
```

### Create Cross-Links & Property Graph

```python
# Create edges linking BizNodes to their source TechNodes
cgm.create_cross_links(session_ids=["sess-001"])

# Create the BigQuery Property Graph (DDL)
cgm.create_property_graph()

# Inspect the DDL
print(cgm.get_property_graph_ddl())
```

### GQL Trace Reconstruction

Reconstruct traces using native Graph Query Language instead of recursive CTEs.
The shared flat resolver first selects the exact identity/scope; GQL receives
only that trace's span IDs. This confinement relies on the Property Graph's
`TechNode KEY (span_id)` uniqueness contract; if the resolved flat population
contains duplicate span IDs, the SDK skips GQL and returns the authoritative
flat trace instead of applying an edge to an arbitrary duplicate:

```python
# GQL-based reconstruction with the same retry selector as flat reads.
from bigquery_agent_analytics import TraceSelector

selector = TraceSelector(
    session_id="sess-001",
    user_id="user-42",
    root_agent_name="support_agent",
    custom_labels={"run": "v1"},
    scope_signature='v1:{"custom_labels":[["run","v1"]],"experiment_id":null}',
)
trace = client.get_trace_by_selector_gql(selector)
trace.render()
```

### Causal Reasoning Queries

```python
# Get the reasoning chain for a specific decision
chain = cgm.explain_decision(
    decision_event_type="HITL_CONFIRMATION_REQUEST_COMPLETED",
    biz_entity="Yahoo Homepage",
)

# Traverse causal chains via GQL
causal = cgm.traverse_causal_chain(session_id="sess-001")
```

### World-Change Detection (HITL Safety)

Detect when the real world has changed since the agent made its decisions -- critical for long-running A2A tasks with human-in-the-loop approval:

```python
def check_current_state(node):
    """Check if a business entity is still valid."""
    # Call your inventory API, pricing API, etc.
    return {
        "available": True,
        "current_value": "in stock",
    }

report = cgm.detect_world_changes(
    session_id="sess-001",
    current_state_fn=check_current_state,
)

print(report.summary())
# World Change Report - Session: sess-001
#   Entities checked : 5
#   Stale entities   : 0
#   Safe to approve  : True
```

#### Fail-Closed Semantics

World-change detection is **fail-closed**: if the BigQuery query or any `current_state_fn` callback fails, the report returns `check_failed=True` and `is_safe_to_approve=False`, preventing operational failures from being misreported as safe:

```python
report = cgm.detect_world_changes(session_id="sess-001")

if report.check_failed:
    print("CHECK FAILED - do not approve")
elif not report.is_safe_to_approve:
    print(f"DRIFT DETECTED - {report.stale_entities} stale entities")
    for alert in report.alerts:
        print(f"  [{alert.drift_type}] {alert.biz_node}: "
              f"severity={alert.severity:.2f}")
else:
    print("Safe to approve")
```

### Data Models

```
BizNode (dataclass)
├── span_id: str
├── session_id: str
├── node_type: str          # "Product", "Targeting", "Campaign", "Budget"
├── node_value: str
├── confidence: float       # 0.0-1.0
├── evaluated_at: datetime | None
├── artifact_uri: str | None  # GCS URI for persisted artifacts
└── metadata: dict

WorldChangeReport (Pydantic)
├── session_id: str
├── alerts: list[WorldChangeAlert]
├── total_entities_checked: int
├── stale_entities: int
├── is_safe_to_approve: bool
├── check_failed: bool      # fail-closed flag
├── checked_at: datetime
└── summary() -> str

WorldChangeAlert (Pydantic)
├── biz_node: str
├── original_state: str
├── current_state: str
├── drift_type: str
├── severity: float
└── recommendation: str
```

---

## 19. CLI (`bq-agent-sdk`)

The SDK ships a command-line interface for diagnostics, evaluation, and
analytics — useful in CI/CD pipelines, ad-hoc debugging, and agent
tool-calling.

### Installation

The CLI is included in the base install (typer is a core dependency):

```bash
pip install bigquery-agent-analytics
```

### Global Options

The commands below accept these options, except that `categorical-views`
takes `--results-table` instead of `--table-id`, and `views create` and
`views create-all` take no `--location`. Commands documented elsewhere, such
as `export langsmith` and `evalbench-import`, have their own options;
`bq-agent-sdk <command> --help` lists each command's set.

| Option | Env Var | Default | Description |
|--------|---------|---------|-------------|
| `--project-id` | `BQ_AGENT_PROJECT` | *required* | GCP project ID |
| `--dataset-id` | `BQ_AGENT_DATASET` | *required* | BigQuery dataset |
| `--table-id` | | `agent_events` | Events table name |
| `--location` | | *auto* | BQ location (omit for auto-detect) |
| `--format` | | `json` | Output format: `json\|text\|table` |

### Commands

#### `doctor` — Health Check

```bash
bq-agent-sdk doctor --project-id=P --dataset-id=D
```

#### `get-trace` — Retrieve a Trace

```bash
bq-agent-sdk get-trace --project-id=P --dataset-id=D --session-id=S
bq-agent-sdk get-trace --project-id=P --dataset-id=D --trace-id=T

# Additive identity/scope pins.
bq-agent-sdk get-trace --project-id=P --dataset-id=D --session-id=S \
  --user-id=user-42 --root-agent-name=support_agent \
  --experiment-id=exp-7 --label=run=v1

# Save the structured ambiguity, choose a candidate, and retry it exactly.
bq-agent-sdk get-trace --project-id=P --dataset-id=D \
  --session-id=S --format=json > ambiguity.json || test $? -eq 2
SELECTOR="$(jq -c '.candidates[0].selector' ambiguity.json)"
bq-agent-sdk get-trace --project-id=P --dataset-id=D \
  --selector-json="$SELECTOR"

# Merge multiple scopes only when they belong to one intrinsic identity.
# Cross-identity ambiguity still raises.
bq-agent-sdk get-trace --project-id=P --dataset-id=D --session-id=S \
  --allow-mixed-scope
```

On ambiguity, `--format=json` writes the structured
`AmbiguousSessionError.to_dict()` payload and exits nonzero. Text/table output
uses the redacted message. Use `--selector-json` when explicit JSON `null` pins
must survive the retry; a scalar CLI option left absent means unpinned.
`--allow-mixed-scope` is the conversation-complete escape hatch for one
identity spanning multiple scopes; it never merges identities.

#### `evaluate` — Run Evaluations

```bash
# Code evaluator with SDK default threshold
bq-agent-sdk evaluate --project-id=P --dataset-id=D --evaluator=latency

# With explicit threshold and filters
bq-agent-sdk evaluate --project-id=P --dataset-id=D \
  --evaluator=error_rate --threshold=0.1 --agent-id=bot --last=24h

# LLM judge
bq-agent-sdk evaluate --project-id=P --dataset-id=D \
  --evaluator=llm-judge --criterion=correctness --threshold=0.7

# CI gate: exit code 1 on failure
bq-agent-sdk evaluate --project-id=P --dataset-id=D \
  --evaluator=latency --exit-code
```

Available evaluators: `latency`, `error_rate`, `turn_count`,
`token_efficiency`, `context_cache_hit_rate`, `ttft`, `cost`,
`llm-judge`.

For `context_cache_hit_rate`, add
`--fail-on-missing-cache-telemetry` to fail sessions that have input
tokens but no cache telemetry.

LLM judge criteria: `correctness`, `hallucination`, `sentiment`.

#### `insights` — Generate Insights Report

```bash
bq-agent-sdk insights --project-id=P --dataset-id=D \
  --agent-id=bot --last=7d --max-sessions=50
```

#### `drift` — Detect Question Drift

```bash
bq-agent-sdk drift --project-id=P --dataset-id=D \
  --golden-dataset=golden_questions
```

#### `distribution` — Question Distribution Analysis

```bash
bq-agent-sdk distribution --project-id=P --dataset-id=D \
  --mode=auto_group_using_semantics --top-k=20
```

#### `hitl-metrics` — Human-in-the-Loop Metrics

```bash
bq-agent-sdk hitl-metrics --project-id=P --dataset-id=D --last=7d
```

#### `list-traces` — List Traces

```bash
bq-agent-sdk list-traces --project-id=P --dataset-id=D \
  --agent-id=bot --last=1h --limit=10
```

#### `categorical-eval` — Categorical Evaluation

```bash
# Batch evaluation with persistence
bq-agent-sdk categorical-eval --project-id=P --dataset-id=D \
  --metrics-file=metrics.json --last=24h --persist --prompt-version=v1

# Quick check without persistence
bq-agent-sdk categorical-eval --project-id=P --dataset-id=D \
  --metrics-file=metrics.json --limit=10

# Real-time micro-batch (run every 5 minutes via cron)
bq-agent-sdk categorical-eval --project-id=P --dataset-id=D \
  --metrics-file=metrics.json --last=5m --persist --prompt-version=v2
```

#### `categorical-views` — Create Dashboard Views

```bash
# Create all 4 dashboard views (dedup base + aggregations)
bq-agent-sdk categorical-views --project-id=P --dataset-id=D

# With custom prefix
bq-agent-sdk categorical-views --project-id=P --dataset-id=D --prefix=adk_
```

#### `views create-all` — Create Event Views

```bash
bq-agent-sdk views create-all --project-id=P --dataset-id=D --prefix=adk_

# Events table the plugin created with payload_column_denylist=["attributes"]
# (repeat --denied-column for more columns; views create takes it too)
bq-agent-sdk views create-all --project-id=P --dataset-id=D --denied-column=attributes

# Preview the exact ordered plan without creating or replacing any view
bq-agent-sdk views create-all --project-id=P --dataset-id=D --dry-run
```

#### `views create` — Create a Single View

```bash
bq-agent-sdk views create LLM_REQUEST --project-id=P --dataset-id=D
```

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success (or evaluation passed with `--exit-code`) |
| 1 | Evaluation failed or a BigQuery judge row errored (only with `--exit-code`) |
| 2 | Infrastructure error (connection, auth, bad input) |

---

## 19. Remote Function (BigQuery SQL Interface)

Deploy the SDK as a BigQuery Remote Function to call analytics
operations directly from SQL.

### Architecture

```
BigQuery SQL
  └── SELECT `PROJECT.DATASET.agent_analytics`('analyze', JSON'{"session_id":"s1"}')
        └── REMOTE WITH CONNECTION
              └── Cloud Function (gen2)
                    └── SDK Client (local wheel)
```

### Deployment

```bash
cd deploy/remote_function
./deploy.sh PROJECT [FUNCTION_REGION] [DATASET] [BQ_LOCATION]
```

The script:
1. Builds the SDK wheel from the repo working tree
2. Stages a deployment bundle with the wheel + runtime deps
3. Deploys a gen2 Cloud Function
4. Creates a BQ `CLOUD_RESOURCE` connection
5. Grants invoker access to the connection service account
6. Prints the `CREATE FUNCTION` DDL

### Supported Operations

```sql
-- All examples use the fully-qualified function name created by
-- register.sql: `PROJECT.DATASET.agent_analytics`.

-- Analyze a session trace
SELECT `PROJECT.DATASET.agent_analytics`('analyze', JSON'{"session_id": "s1"}');

-- Exact retry: carry candidates[0].selector through as JSON.
WITH initial AS (
  SELECT `PROJECT.DATASET.agent_analytics`(
    'analyze', JSON'{"session_id": "s1"}'
  ) AS result
)
SELECT `PROJECT.DATASET.agent_analytics`(
  'analyze',
  JSON_OBJECT(
    'selector',
    JSON_QUERY(result, '$._error.details.candidates[0].selector')
  )
)
FROM initial;

-- Run a code evaluator
SELECT `PROJECT.DATASET.agent_analytics`('evaluate', JSON'{
  "metric": "latency",
  "threshold": 5000,
  "agent_filter": "bot",
  "last": "24h"
}');

-- Run an LLM judge
SELECT `PROJECT.DATASET.agent_analytics`('judge', JSON'{
  "criterion": "correctness",
  "threshold": 0.7
}');

-- Generate insights
SELECT `PROJECT.DATASET.agent_analytics`('insights', JSON'{"last": "7d"}');

-- Detect drift
SELECT `PROJECT.DATASET.agent_analytics`('drift', JSON'{
  "golden_dataset": "golden_questions"
}');
```

### Partial Failure

In batched calls, each row is processed independently. A failed row
returns a per-row `_error` object; other rows succeed normally:

```json
{"_error": {"code": "ValueError", "message": "..."}, "_version": "1.0"}
```

For `AmbiguousSessionError`, `_error.details` is the structured retry payload:

```json
{
  "_error": {
    "code": "AmbiguousSessionError",
    "message": "Ambiguous singular session lookup: Exactly 2 candidates match. Retry with an explicit selector for: user_id, scope_signature.",
    "details": {
      "error": "ambiguous_session",
      "candidate_count": 2,
      "population_truncated": false,
      "retry_dimensions": ["user_id", "scope_signature"],
      "candidates": [
        {
          "selector": {
            "session_id": "s1",
            "user_id": null,
            "root_agent_name": "support_agent",
            "experiment_id": null,
            "custom_labels": {"run": "v1"},
            "scope_signature": "v1:{...}"
          },
          "scope_signature": "v1:{...}"
        }
      ]
    }
  },
  "_version": "1.0"
}
```

Candidate selectors contain identity and experiment metadata; treat the
structured response as sensitive. Event content and judge context are never
included.

### Configuration

The function reads config from `userDefinedContext` (set via
`CREATE FUNCTION` options) with environment variable fallback:

| Key | Env Var | Description |
|-----|---------|-------------|
| `project_id` | `BQ_AGENT_PROJECT` | GCP project |
| `dataset_id` | `BQ_AGENT_DATASET` | BQ dataset |
| `table_id` | `BQ_AGENT_TABLE` | Events table |
| `location` | `BQ_AGENT_LOCATION` | BQ location |
| `endpoint` | `BQ_AGENT_ENDPOINT` | AI.GENERATE endpoint |
| `connection_id` | `BQ_AGENT_CONNECTION_ID` | BQ connection for AI |

---

## 20. Continuous Queries (Real-Time Streaming)

Pre-built SQL templates for BigQuery continuous queries that process
agent events in real time as they arrive.

### Prerequisites

- BigQuery Enterprise reservation (see `deploy/continuous_queries/setup_reservation.md`)
- Sink targets (tables, Pub/Sub topics, or Bigtable instances)

### Available Templates

| Template | Sink | Description |
|----------|------|-------------|
| `realtime_error_analysis.sql` | Table | Classifies errors via AI.GENERATE_TEXT |
| `session_scoring.sql` | Table | Per-event session metrics with boolean flags |
| `pubsub_alerting.sql` | Pub/Sub | Critical error alerting |
| `bigtable_dashboard.sql` | Bigtable | Low-latency dashboard metrics |

### Usage

1. Create sink resources (tables, topics) using the one-time DDL in each
   template's header comments
2. Replace placeholders (`PROJECT`, `DATASET`, `CONNECTION`, etc.)
3. Start the continuous query:

```bash
bq query --use_legacy_sql=false --continuous=true \
  < deploy/continuous_queries/session_scoring.sql
```

### Design Constraints

BigQuery continuous queries operate on `APPENDS()` (new rows only)
and do not support `GROUP BY`, aggregation, or DDL. All templates
emit per-event rows; downstream dashboards or scheduled queries
handle aggregation.

---

## 21. Usage Telemetry

Every BigQuery job the SDK submits is labeled so operators can
attribute spend, latency, and adoption directly from
`INFORMATION_SCHEMA.JOBS` without running a separate telemetry
pipeline.

**Label schema**

| Key | Value |
| --- | ----- |
| `sdk` | constant `bigquery-agent-analytics` |
| `sdk_version` | package version, BQ-safe (e.g. `0-4-0`) |
| `sdk_surface` | `python` \| `cli` \| `remote-function` \| `langsmith-export` |
| `sdk_feature` | `trace-read` \| `eval-code` \| `eval-llm-judge` \| `eval-categorical` \| `eval-performance` \| `evalbench-import` \| `evalbench-score` \| `evalbench-failed-sessions` \| `evalbench-native-import` \| `insights` \| `drift` \| `memory` \| `context-graph` \| `ontology-build` \| `ontology-gql` \| `views` \| `ai-ml` \| `feedback` \| `langsmith-export` |
| `sdk_ai_function` | set only on AI/ML invocations: `ai-generate` \| `ai-embed` \| `ai-classify` \| `ai-forecast` \| `ai-detect-anomalies` \| `ml-generate-text` \| `ml-generate-embedding` \| `ml-detect-anomalies` \| `ml-forecast` |

All labels also apply to load jobs submitted by the SDK (e.g. the
ontology materializer's batch-load path). Streaming inserts via
`insert_rows_json` are not jobs and do not carry labels.

**Opt-in / opt-out**

- The default `Client(...)` constructor returns a labeled client.
- Explicit `make_bq_client(...)` lets you customize the underlying
  `bigquery.Client` (e.g. `default_query_job_config`) while keeping
  labels.
- Passing a vanilla `bigquery.Client` via `bq_client=...` is honored
  as-is; the SDK logs a one-shot `WARNING` and skips labeling so
  your caller-side client settings survive intact.

**Reserved namespace and user labels**

The `sdk*` keys are SDK-managed. If a caller pre-sets one, the SDK
overrides it with a `WARNING`. Non-`sdk*` labels on the
`QueryJobConfig.labels` dict (for example your team or cost-center
tags) are preserved and coexist with the SDK labels — useful for
joining SDK spend against your own dimensions.

**Tracking queries**

See [docs/sdk_usage_tracking.md](docs/sdk_usage_tracking.md) for
ready-to-run SQL templates: feature adoption, AI/ML function cost
breakdown, p50/p95 latency by feature, version-adoption histograms,
and surface attribution.

---

## 23. LangSmith Export

The optional LangSmith connector exports a BigQuery table or arbitrary SQL
result as LangSmith run trees. It streams rows ordered by trace, reconstructs
the existing `span_id` / `parent_span_id` hierarchy, and adds one stable
structural root per trace. Every source event gets a UUID derived from the
canonical source, trace ID, and run ID. The exporter treats created runs as
immutable: overlapping backfills are idempotent no-ops for existing run IDs
while still creating previously unseen IDs. The destination project is not one
of those UUID inputs, so exporting to a fresh LangSmith project reuses the same
run IDs and creates nothing: the runs already exist and are immutable, and the
new project stays empty. Correcting already-exported data therefore requires a
deliberately versioned `--source-id`.

### Install and authenticate

```bash
pip install 'bigquery-agent-analytics[langsmith]'

export LANGSMITH_API_KEY=lsv2_...
export LANGSMITH_PROJECT=agent-production
# Required only for organization-scoped keys:
export LANGSMITH_WORKSPACE_ID=...
```

BigQuery uses Application Default Credentials, consistent with the rest of the
SDK. The export query carries `sdk_surface=langsmith-export` and
`sdk_feature=langsmith-export` labels.

### Python API

```python
from pathlib import Path

from bigquery_agent_analytics.export import export
from bigquery_agent_analytics.export import ExportConfig

stats = export(
    "my-project.analytics.agent_events",
    config=ExportConfig(
        langsmith_project="agent-production",
        since=None,
        batch_size=100,
        requests_per_second=5,
        max_retries=3,
    ),
)
print(stats.to_dict())
```

`ExportStats.to_dict()` reports source rows read, exported, skipped, failed,
successful traces, batches, the current watermark, bounded `dropped_rows`
details, and `dropped_rows_truncated` (the number omitted from that list).
`exported` counts source rows in batches accepted by the client, not destination
mutations, so a replay of existing IDs can report exported rows while leaving
the server-side runs unchanged.
Retryable 408/425/429 and 5xx errors use bounded exponential backoff. A create
conflict is expected during replay, is not retried, and is treated as an
idempotent success. `requests_per_second` and `max_retries` govern exporter
calls to `batch_ingest_runs`; the LangSmith SDK may split or retry transport
requests inside one call. A failed batch never advances incremental state.

### Custom schemas and opaque values

The default `FieldMapping.standard_adk()` targets the standard ADK
`agent_events` fields. A YAML/JSON mapping uses LangSmith field names on the
left and source columns or nested mapping paths on the right:

```yaml
fields:
  run_id: event_key
  trace_id: trace.key
  parent_run_id: parent_key
  name: event_kind
  run_type: operation_type
  start_time: occurred_at
  end_time: completed_at
  latency_ms: timing.total_ms
  error: failure_message
  inputs: payload
  outputs: result
```

Only declared paths are traversed, and omitted optional fields remain unmapped;
custom mappings never inherit ADK defaults. Custom JSON strings are not decoded
or interpreted. The built-in ADK mapping is the narrow exception: it decodes
the standard `content` and `latency_ms` JSON columns because BigQuery clients
may return those JSON values as either mappings or strings. A mapped
scalar/list is wrapped as `{"value": ...}` because LangSmith inputs and outputs
are objects. Unmapped columns are copied to `extra.metadata`. When a nested
path is mapped, the original top-level column also remains in metadata so
sibling data is not lost. Non-JSON BigQuery scalars use loss-minimizing
transport encodings: decimal, date, time, and non-finite float values (`NaN`,
`Infinity`, `-Infinity`) become strings, and bytes become a tagged base64
object. Rows whose decoded payloads are nested deeper than 200 container levels
are skipped and reported in `dropped_rows`; for the built-in ADK mapping, a JSON
string too deep for Python's JSON decoder is left as raw text rather than
decoded (so nested sub-paths inside it are treated as missing).

```python
from bigquery_agent_analytics.export import FieldMapping

mapping = FieldMapping.from_file("mapping.yaml")
stats = export(
    "SELECT * FROM `my-project.custom.events` WHERE environment = 'prod'",
    config=ExportConfig(
        mapping=mapping,
        # Stabilizes IDs and watermark ownership if harmless SQL text changes.
        source_id="custom-events-v1",
    ),
)
```

### Backfill and incremental CLI

```bash
# Bounded backfill. --filter is trusted SQL appended to the outer query.
bq-agent-sdk export langsmith \
  --source=my-project.analytics.agent_events \
  --since=2026-08-01T00:00:00Z \
  --until=2026-08-08T00:00:00Z \
  --filter="status != 'DEBUG'"

# Scheduler-friendly incremental sync.
bq-agent-sdk export langsmith \
  --source=my-project.analytics.agent_events \
  --incremental \
  --watermark-file=/var/lib/bqaa/langsmith-watermark.json \
  --max-dropped-rows=1000
```

LangSmith Cloud accepts a run only when its `start_time` lies within 24 hours
of the current time, in either direction. Rows outside that window are rejected
by the ingest endpoint:

```text
422 Unprocessable entity: error parsing run: start_time for post must be
within ±24 hours of current time
```

The rejection applies per batch, so a backfill over an older window fails every
row and reports `exported: 0` with a non-zero `failed` count. The bounded
backfill above is useful for re-running a recent window or for narrowing a
sync with `--filter`; it cannot import trace history that has aged out. Keep
`--incremental` on a schedule frequent enough that rows reach LangSmith inside
the window. Self-hosted LangSmith deployments may enforce a different limit.

For CLI use, `LANGSMITH_API_KEY` is intentionally environment-only so the
secret does not appear in shell history or process arguments. Python callers
may still pass `langsmith_api_key` to `ExportConfig` explicitly.

The synthetic root keeps a fixed epoch segment only in `dotted_order`, where a
stable prefix is required across overlapping windows. When mapped source times
are valid, its displayed `start_time` and `end_time` use the earliest and latest
source-run times in the current window instead of forcing the root to 1970.

Incremental state contains a timestamp plus source run-ID tie breaker and is
atomically replaced. It is bound to the canonical source and field-mapping
fingerprint; reusing it for another table/query or mapping fails closed. Use a
separate state file per export job and a single scheduler writer. For mutable
SQL text, set `--source-id` to a stable logical source name. Incremental mode
requires a `start_time` mapping. Time predicates safely cast the mapped value
to `TIMESTAMP`, so ISO-8601 STRING columns are supported; unparseable values do
not match a filtered query.

Successfully processed rows, including rows reported as skipped, advance the
cursor so one permanently malformed row cannot wedge every later scheduled
run. A LangSmith batch failure blocks advancement for the whole invocation.
Exit code `1` means at least one source row was skipped or a LangSmith batch
failed; configuration/query failures use exit code `2`. The JSON summary
always reports total skipped/failed counts; `--max-dropped-rows` only bounds
retained per-row diagnostics. Set it to `0` when row-level details should not
be retained.

The cursor is based on source event time. A row that arrives after the cursor
has advanced but carries an equal or earlier `start_time` is not discovered by
a later incremental run. Schedule an overlapping bounded backfill when the
source permits late arrival. Stable IDs make the replay idempotent: previously
unseen run IDs are created, but existing runs remain unchanged. To correct an
already-exported run, use a deliberately versioned `--source-id`. Exporting to
a fresh LangSmith project does not achieve this, because the destination does
not participate in run ID derivation.

Each query window reconstructs hierarchy only from rows present in that
window. If a child arrives after its parent was exported in an earlier window,
the child is attached to the synthetic root and its original parent ID remains
in `extra.bqaa.source_parent_run_id`. For sources with long-lived traces,
prefer filtering for traces that have been quiescent for an appropriate delay
before export to avoid these cross-window splits.

The v1 connector is one-way and scheduled/batch only. It does not import
LangSmith data or provide a real-time streaming surface.

---

## 24. EvalBench Import Reader

The optional `bigquery_agent_analytics.evalbench` submodule reads one
EvalBench `job_id` from its BigQuery `configs`, `results`, and `scores` tables
and maps each scenario to BQAA-compatible synthetic trace rows. Source queries
filter by a parameterized `job_id`; agentic and NL2SQL result aliases are both
supported.

```python
from bigquery_agent_analytics.evalbench import EvalBenchRun

run = EvalBenchRun.from_bigquery(
    project_id="benchmark-project",
    evalbench_dataset="evalbench",
    job_id="abc123",
    location="US",
)
rows = run.to_agent_event_rows()
```

This reader phase performs no writes. See
[docs/evalbench.md](docs/evalbench.md) for the mapping contract, schema
caveats, and the remaining materialization and CLI phases tracked by issue
#97.

---

## Module Architecture

```
bigquery_agent_analytics/
│
│   Core
│   ├── client.py              ← High-level SDK entry point
│   ├── trace.py               ← Trace/Span reconstruction & DAG rendering
│   └── system_evaluator.py    ← SystemEvaluator
│
│   Evaluation Harness
│   ├── evalbench.py           ← EvalBench BigQuery reader + event mapping
│   ├── performance_evaluator.py ← PerformanceEvaluator, trajectory matching, replay
│   ├── multi_trial_performance_evaluator.py ← MultiTrialPerformanceEvaluator, pass@k, pass^k
│   ├── aggregate_grader.py    ← AggregateGrader + scoring strategies
│   ├── eval_suite.py          ← EvalSuite lifecycle management
│   └── eval_validator.py      ← Static validation checks
│
│   Feedback & Insights
│   ├── feedback.py            ← Drift detection, question distribution
│   └── insights.py            ← Multi-stage insights pipeline
│
│   AI/ML & Memory
│   ├── ai_ml_integration.py   ← AI.GENERATE, embeddings, anomaly detection
│   ├── memory_service.py      ← Long-horizon agent memory (requires google-adk)
│   └── bigframes_evaluator.py ← BigFrames DataFrame evaluator (optional)
│
│   Export
│   └── export/
│       ├── __init__.py         ← Stable public export API
│       ├── cli.py              ← `bq-agent-sdk export` command group
│       └── langsmith.py        ← BigQuery-to-LangSmith connector (optional)
│
│   Agent Context Graph
│   └── context_graph.py       ← Decision-trace extraction, GQL, world-change
│
│   CLI & Interfaces
│   ├── cli.py                 ← typer CLI (bq-agent-sdk)
│   ├── formatter.py           ← Output formatting (json/text/table)
│   └── serialization.py       ← Uniform serialization layer
│
│   Categorical Evaluation
│   ├── categorical_evaluator.py ← Metric definitions, AI.GENERATE + Gemini fallback
│   └── categorical_views.py     ← Dashboard views (dedup + aggregations)
│
│   Utilities
│   ├── event_semantics.py     ← Canonical event type helpers & predicates
│   └── views.py               ← Per-event-type BigQuery view management
│
│   Deployment
│   ├── deploy/remote_function/  ← BigQuery Remote Function
│   └── deploy/continuous_queries/ ← Continuous query templates
```

### Dependency Graph

```
Standalone modules (no internal imports):
├── trace.py
├── system_evaluator.py
├── performance_evaluator.py
├── feedback.py
├── ai_ml_integration.py
├── bigframes_evaluator.py
├── context_graph.py
├── event_semantics.py
├── views.py
├── categorical_evaluator.py
├── categorical_views.py
└── eval_suite.py

Modules with internal imports:
├── insights.py         → system_evaluator
├── aggregate_grader.py  → system_evaluator
├── multi_trial_performance_evaluator.py → performance_evaluator
├── eval_validator.py   → eval_suite
├── categorical_views.py → categorical_evaluator (DEFAULT_RESULTS_TABLE)
└── client.py           → system_evaluator, feedback, insights, trace, context_graph, categorical_*

External dependency:
└── memory_service.py   → google-adk (memory + sessions)
```
