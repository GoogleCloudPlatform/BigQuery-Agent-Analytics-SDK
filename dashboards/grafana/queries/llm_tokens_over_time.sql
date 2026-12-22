-- Panel: Token usage over time (LLM & FinOps row).
-- Uses the typed llm_responses view. Missing usage telemetry
-- degrades to 0 for sums (IFNULL) rather than dropping the bucket.
-- Token counts come from content.usage (usage_*_tokens). A row without it
-- falls back to attributes.usage_metadata, first under the direct logger's
-- key names (prompt_tokens, completion_tokens, total_tokens), then under the
-- Gemini API's (prompt_token_count, candidates_token_count,
-- total_token_count). COALESCE takes the first value present per field, so
-- a row that carries more than one shape is counted once.
-- No event_type filter: the view is already scoped to a single event type,
-- so filtering it would blank the panel for every non-LLM selection.
SELECT
  $__timeGroup(timestamp, $__interval) AS time,
  IFNULL(SUM(COALESCE(usage_prompt_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_token_count') AS INT64))), 0) AS prompt_tokens,
  IFNULL(SUM(COALESCE(usage_completion_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.completion_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.candidates_token_count') AS INT64))), 0) AS completion_tokens,
  IFNULL(SUM(COALESCE(usage_total_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_token_count') AS INT64))), 0) AS total_tokens
FROM `${project}.${dataset}.${view_prefix}llm_responses`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
GROUP BY time
ORDER BY time
