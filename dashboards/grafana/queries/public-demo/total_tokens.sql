-- Panel: Total tokens stat (LLM & FinOps row).
-- Public-demo build; see README.md. Reports the provider's usage.total, so it
-- can exceed prompt + completion when cached or reasoning tokens are billed.
SELECT
  IFNULL(SUM(COALESCE(usage_total_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_token_count') AS INT64))), 0) AS total_tokens
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_llm_responses`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
HAVING COUNT(*) > 0
