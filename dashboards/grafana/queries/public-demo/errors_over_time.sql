-- Panel: Errors over time, one series per event_type (Overview row).
-- Public-demo build; conventions shared by every file here are in README.md.
SELECT
  TIMESTAMP_TRUNC(timestamp, HOUR) AS time,
  event_type,
  COUNT(*) AS errors
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.agent_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
  AND (COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE) OR COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE) OR COALESCE(UPPER(status) = 'ERROR', FALSE))
GROUP BY time, event_type
ORDER BY time
