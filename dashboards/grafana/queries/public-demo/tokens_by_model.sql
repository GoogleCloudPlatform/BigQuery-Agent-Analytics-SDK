-- Panel: Tokens by model (LLM & FinOps row).
-- Public-demo build; conventions shared by every file here are in README.md.
SELECT
  IFNULL(model_version, 'unknown') AS model,
  IFNULL(SUM(COALESCE(usage_prompt_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_token_count') AS INT64))), 0) AS prompt_tokens,
  IFNULL(SUM(COALESCE(usage_completion_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.completion_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.candidates_token_count') AS INT64))), 0) AS completion_tokens,
  IFNULL(SUM(COALESCE(usage_total_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_token_count') AS INT64))), 0) AS total_tokens,
  COUNT(*) AS responses
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_llm_responses`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
GROUP BY model
ORDER BY total_tokens DESC
