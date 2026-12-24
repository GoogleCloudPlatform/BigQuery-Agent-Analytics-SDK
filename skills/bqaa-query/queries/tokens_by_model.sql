-- One cumulative reading per response span, even when usage repeats on chunks.
WITH calls AS (
  SELECT trace_id, span_id,
    COALESCE(MAX(JSON_VALUE(attributes, '$.model_version')),
             MAX(JSON_VALUE(attributes, '$.model')), '(unknown)') AS model,
    MAX(COALESCE(
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.total_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(content, '$.usage.total') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.total_tokens') AS INT64)
    )) AS reported,
    MAX(COALESCE(
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.prompt_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(content, '$.usage.prompt') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.prompt_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.input_tokens') AS INT64)
    )) AS input_tokens,
    MAX(COALESCE(
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.candidates_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(content, '$.usage.completion') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.completion_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.output_tokens') AS INT64)
    )) AS output_tokens
  FROM `my-project.analytics.agent_events`
  WHERE timestamp >= @start_time AND timestamp < @end_time
    AND event_type = 'LLM_RESPONSE'
    AND NULLIF(trace_id, '') IS NOT NULL AND NULLIF(span_id, '') IS NOT NULL
  GROUP BY trace_id, span_id
), totals AS (
  SELECT model, COALESCE(reported, input_tokens + output_tokens) AS tokens
  FROM calls
)
SELECT model, COUNT(*) AS responses, COUNT(*) - COUNT(tokens) AS missing_counts,
  SUM(tokens) AS known_tokens
FROM totals
GROUP BY model
ORDER BY model
