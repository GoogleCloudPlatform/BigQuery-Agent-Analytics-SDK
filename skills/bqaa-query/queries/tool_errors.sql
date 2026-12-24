SELECT
  COALESCE(JSON_VALUE(content, '$.tool'), '(unknown)') AS tool,
  COUNT(*) AS error_events
FROM `my-project.analytics.agent_events`
WHERE timestamp >= @start_time AND timestamp < @end_time
  AND event_type IN ('TOOL_STARTING', 'TOOL_COMPLETED', 'TOOL_PAUSED', 'TOOL_ERROR')
  AND (COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE)
    OR COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE)
    OR COALESCE(status = 'ERROR', FALSE))
GROUP BY tool
ORDER BY error_events DESC, tool
