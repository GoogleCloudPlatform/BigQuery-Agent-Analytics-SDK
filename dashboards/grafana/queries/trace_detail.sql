-- Panel: Trace detail for the selected session (Sessions & Traces row).
-- Queries the raw table so every event type appears in one timeline.
-- - Filter variables are interpolated with the json formatter below: each value
--   becomes a double-quoted JSON string, which is also a valid BigQuery string
--   literal, so quotes and backslashes in a value stay data.
-- - session_id is selected explicitly: when the session filter is left on All,
--   or several sessions are picked, the timeline interleaves events from
--   different sessions and the column is the only way to tell them apart.
-- - trace_id, and otel_trace_id when the producer writes attributes.otel,
--   lead from a session to a specific trace.
-- - Columns run from what a reader scans first (event, agent, status, model,
--   tool, latency, error) to the identifiers, which are long and often empty
--   (otel_trace_id), so the readable ones stay in view when the table is
--   wider than the panel.
-- - COALESCE(model, model_version): `model` exists on LLM_REQUEST attributes,
--   `model_version` on LLM_RESPONSE attributes — one column covers both.
-- - ORDER BY ... DESC decides *which* 500 rows survive the LIMIT, and that is
--   the part a user cannot recover from. With the session filter on All the
--   ascending order returned the oldest 500 events in the range, so a busy
--   window showed the first few minutes and nothing since. Reading one pinned
--   session as a chronological timeline is still available: the panel is a
--   Grafana table, so clicking the `timestamp` header re-sorts the returned
--   rows client-side.
SELECT
  timestamp,
  session_id,
  event_type,
  agent,
  status,
  COALESCE(
    JSON_VALUE(attributes, '$.model'),
    JSON_VALUE(attributes, '$.model_version')
  ) AS model,
  JSON_VALUE(content, '$.tool') AS tool_name,
  SAFE_CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms,
  IF(COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE), error_message, NULL) AS error_message,
  trace_id,
  span_id,
  parent_span_id,
  invocation_id,
  JSON_VALUE(attributes, '$.otel.trace_id') AS otel_trace_id
FROM `${project}.${dataset}.${table}`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${event_type:json}) OR event_type IN UNNEST(ARRAY<STRING>${event_type:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
ORDER BY timestamp DESC
LIMIT 500
