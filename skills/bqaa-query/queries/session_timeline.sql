SELECT timestamp, event_type, agent, status
FROM `my-project.analytics.agent_events`
-- A named experiment includes all its labels and excludes shared NULL rows.
-- get_trace_by_selector() resolves labels without this time window.
-- For reused labels, add a trace_id filter here to isolate a single run.
WHERE timestamp >= @start_time AND timestamp < @end_time
  AND session_id = @session_id
  AND user_id IS NOT DISTINCT FROM @user_id
  AND JSON_VALUE(attributes, '$.root_agent_name') IS NOT DISTINCT FROM @root_agent_name
  AND JSON_VALUE(attributes, '$.experiment_id') IS NOT DISTINCT FROM @experiment_id
ORDER BY timestamp, trace_id, span_id, event_type
