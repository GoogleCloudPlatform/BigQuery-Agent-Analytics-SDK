-- Panel: Event error rate stat (Overview row).
-- Public-demo build; conventions shared by every file here are in README.md.
SELECT
  SAFE_DIVIDE(
    COUNTIF(COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE) OR COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE) OR COALESCE(UPPER(status) = 'ERROR', FALSE)),
    COUNT(*)
  ) AS error_rate
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.agent_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
HAVING COUNT(*) > 0
