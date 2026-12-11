-- Panel: LLM calls (LLM & FinOps row). The same result also drives the
-- "Estimated cost" and "Total tokens" stats through the Dashboard data source.
-- One scan of llm_responses answers all three single-row stats: they read the
-- same view under the same filters and the same no-data contract, so separate
-- queries only re-read the same rows as separate BigQuery jobs.
-- llm_calls is the number of distinct LLM calls in the window: the call
-- volume the token, latency and cost panels in this row are averaging and
-- summing over.
-- Counted per span, not per row: a streaming installation records one
-- LLM_RESPONSE per chunk, so COUNT(*) would report chunks as calls. This is the
-- same distinct-span definition the Looker Studio build uses for "LLM calls".
-- trace_id and span_id are nullable, and CONCAT of a NULL is NULL, so rows that
-- carry no span key are added back one-per-row rather than silently dropped.
-- estimated_cost_usd is DERIVED, not telemetry: the SDK records token counts
-- only. The rates come from the price_per_1m_input_tokens /
-- price_per_1m_output_tokens dashboard variables, whose defaults are
-- placeholders — edit them in Dashboard settings > Variables to match the
-- pricing of the model(s) you actually run, rather than editing this file. Both
-- variables are read as USD per 1,000,000 tokens, which is the unit model price
-- lists publish. The panel is intentionally labeled "Estimated Cost" for this
-- reason; token counts are the primary FinOps signal.
-- The two variables are `constant`s with skipUrlSync, so a crafted dashboard
-- URL cannot substitute arbitrary text into the arithmetic below.
-- total_tokens is the provider-reported total, read by "Total tokens".
-- Token counts come from content.usage (usage_*_tokens). A row without it
-- falls back to attributes.usage_metadata, first under the direct logger's
-- key names (prompt_tokens, completion_tokens, total_tokens), then under the
-- Gemini API's (prompt_token_count, candidates_token_count,
-- total_token_count). COALESCE takes the first value present per field, so
-- a row that carries more than one shape is counted once.
-- No event_type filter: the llm_responses view is already scoped to a single
-- event type, so every row here is an LLM_RESPONSE by construction and adding
-- the filter would blank these stats for every non-LLM selection.
-- HAVING COUNT(*) > 0 keeps the no-data contract: an unaggregated SELECT over
-- aggregates always emits one row, so an empty filter intersection would
-- otherwise report a confident "0 calls" / zero cost / zero tokens instead of
-- letting the stat panels fall back to their "No matching data" text.
SELECT
  COUNT(DISTINCT CONCAT(trace_id, '|', span_id))
    + COUNTIF(trace_id IS NULL OR span_id IS NULL) AS llm_calls,
  IFNULL(SUM(COALESCE(usage_prompt_tokens,
      SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(usage_metadata, '$.prompt_token_count') AS INT64))), 0)
      / 1e6 * ${price_per_1m_input_tokens}    -- $ / 1M input tokens
    + IFNULL(SUM(COALESCE(usage_completion_tokens,
      SAFE_CAST(JSON_VALUE(usage_metadata, '$.completion_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(usage_metadata, '$.candidates_token_count') AS INT64))), 0)
      / 1e6 * ${price_per_1m_output_tokens}  -- $ / 1M output tokens
    AS estimated_cost_usd,
  IFNULL(SUM(COALESCE(usage_total_tokens,
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_tokens') AS INT64),
    SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_token_count') AS INT64))), 0)
    AS total_tokens
FROM `${project}.${dataset}.${view_prefix}llm_responses`
WHERE $__timeFilter(timestamp)
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${agent:json}) OR agent IN UNNEST(ARRAY<STRING>${agent:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${user_id:json}) OR user_id IN UNNEST(ARRAY<STRING>${user_id:json}))
  AND ('___ALL___' IN UNNEST(ARRAY<STRING>${session_id:json}) OR session_id IN UNNEST(ARRAY<STRING>${session_id:json}))
HAVING COUNT(*) > 0
