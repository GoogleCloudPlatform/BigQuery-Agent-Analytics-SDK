-- Panel: Tool errors (Tools row).
-- Combines the dedicated TOOL_ERROR view with any error-status completions.
-- UNION ALL intentionally preserves both telemetry records when one logical
-- failure emits a TOOL_ERROR and an error-status TOOL_COMPLETED event.
-- No event_type filter: both views are already scoped to a single event
-- type each, so filtering them would blank the panel for every non-tool
-- selection.
-- tool_name and error_message follow the timestamp so a narrow panel shows
-- them before agent and session_id.
SELECT
  timestamp,
  tool_name,
  IF(COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE), error_message, NULL) AS error_message,
  agent,
  session_id
FROM `${project}.${dataset}.${view_prefix}tool_errors`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))

UNION ALL

SELECT
  timestamp,
  tool_name,
  IF(COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE), error_message, NULL) AS error_message,
  agent,
  session_id
FROM `${project}.${dataset}.${view_prefix}tool_completions`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND (COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE) OR COALESCE(UPPER(status) = 'ERROR', FALSE))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
ORDER BY timestamp DESC
LIMIT 100
