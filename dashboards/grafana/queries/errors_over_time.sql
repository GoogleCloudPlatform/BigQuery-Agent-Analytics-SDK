-- Panel: Errors over time, one series per event_type (Overview row).
-- The event_type filter is intentionally NOT applied here. Errors arrive as
-- their own event types (LLM_ERROR, TOOL_ERROR, ...), so filtering on a
-- selection like LLM_RESPONSE would exclude every error row and make the panel
-- report zero errors when errors did occur.
SELECT
  $__timeGroup(timestamp, $__interval) AS time,
  event_type,
  COUNT(*) AS errors
FROM `${project}.${dataset}.${table}`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND (COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE) OR COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE) OR COALESCE(UPPER(status) = 'ERROR', FALSE))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
GROUP BY time, event_type
ORDER BY time
