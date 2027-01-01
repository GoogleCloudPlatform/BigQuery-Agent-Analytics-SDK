-- Panel: Tool latency by tool (Tools row).
-- Latency stays NULL when missing (no IFNULL) so averages aren't skewed.
-- Completions without a tool name group under "unknown"; tool_usage.sql
-- says why GROUP BY repeats the IFNULL.
-- No event_type filter: the view is already scoped to a single event type,
-- so filtering it would blank the panel for every non-tool selection.
SELECT
  IFNULL(tool_name, 'unknown') AS tool_name,
  COUNT(*) AS completions,
  AVG(total_ms) AS avg_ms,
  APPROX_QUANTILES(total_ms, 100)[OFFSET(50)] AS p50_ms,
  APPROX_QUANTILES(total_ms, 100)[OFFSET(95)] AS p95_ms
FROM `${project}.${dataset}.${view_prefix}tool_completions`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
GROUP BY IFNULL(tool_name, 'unknown')
ORDER BY p95_ms DESC
