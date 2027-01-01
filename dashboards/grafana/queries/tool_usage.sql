-- Panel: Tool invocations by tool (Tools row).
-- Uses the typed tool_starts view so failed invocations are included in the
-- volume (the tool_completions view would drop them).
-- Invocations without a tool name group under "unknown" instead of a blank
-- bar. GROUP BY repeats the IFNULL rather than naming the alias because
-- engines read a bare tool_name differently: BigQuery as the SELECT alias,
-- SQLite (which the tests run) as the raw column.
-- No event_type filter: the view is already scoped to a single event type,
-- so filtering it would blank the panel for every non-tool selection.
SELECT
  IFNULL(tool_name, 'unknown') AS tool_name,
  COUNT(*) AS invocations
FROM `${project}.${dataset}.${view_prefix}tool_starts`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
GROUP BY IFNULL(tool_name, 'unknown')
ORDER BY invocations DESC
