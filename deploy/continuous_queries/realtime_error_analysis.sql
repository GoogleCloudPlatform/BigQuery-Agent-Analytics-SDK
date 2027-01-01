-- Copyright 2026 Google LLC
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--     http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

-- Continuous Query: Real-time Error Classification
--
-- Routes each error event through AI.GENERATE_TEXT for classification,
-- then writes to a sink table.  No GROUP BY or aggregation — each row
-- is processed independently, which is the continuous-query requirement.
--
-- NOTE: AI.GENERATE_TEXT is a table-valued function. Continuous queries
-- call it in FROM over a remote model and a query that projects `prompt`.
-- A connection id is not a model: create the remote model with that
-- connection first (see the setup below).
--
-- Prerequisites:
--   1. Enterprise reservation (see setup_reservation.md)
--   2. A remote model over Gemini in the same region as the dataset
--   3. Sink table created separately (see CREATE TABLE below — run once,
--      NOT as part of the continuous query)
--
-- Placeholders:
--   PROJECT       — GCP project ID
--   DATASET       — BigQuery dataset
--   REGION        — the dataset's location (for example us or asia-south1)
--   CONNECTION_ID — Cloud resource connection in REGION; its service
--                   account needs roles/aiplatform.user
--   REMOTE_MODEL  — remote model name in that dataset
--
-- One-time setup (run before starting the continuous query):
--
--   CREATE OR REPLACE MODEL `PROJECT.DATASET.REMOTE_MODEL`
--   REMOTE WITH CONNECTION `PROJECT.REGION.CONNECTION_ID`
--   OPTIONS (endpoint = 'gemini-3.8-flash');
--
--   The connection, the model and the dataset must be in the same
--   location. In a region where the Gemini model isn't served directly
--   (such as asia-south1), use the fully qualified global endpoint, e.g.
--   'https://aiplatform.googleapis.com/v1/projects/PROJECT/locations/global/publishers/google/models/gemini-3.8-flash'.
--   The global endpoint may process the error text outside the dataset's
--   region, so check your data-residency requirements before using it.
--
--   CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.error_analysis` (
--     session_id STRING,
--     event_timestamp TIMESTAMP,
--     error_message STRING,
--     error_category STRING,
--     severity STRING,
--     suggested_action STRING,
--     analyzed_at TIMESTAMP
--   );
--
-- Start the continuous query:
--   By default, APPENDS starts one second before CURRENT_TIMESTAMP(), so only
--   rows appended as the query starts are classified. To resume after a
--   stopped query, replace only the
--   APPENDS(..., CURRENT_TIMESTAMP() - INTERVAL 1 SECOND) start-timestamp
--   argument below with a TIMESTAMP literal at or before the last successfully
--   processed append (for example from
--   INFORMATION_SCHEMA.JOBS.continuous_query_info.output_watermark). Do not
--   replace CURRENT_TIMESTAMP() AS analyzed_at. For example, use
--   TIMESTAMP '2026-12-21 20:00:00+00'. The timestamp must remain inside the
--   source table's time travel window. An overlap can reprocess rows, so use
--   an idempotent sink or deduplicate after resuming from an earlier time.
--
--   bq query --use_legacy_sql=false --continuous=true \
--     < realtime_error_analysis.sql

INSERT INTO `PROJECT.DATASET.error_analysis`
SELECT
  classified.session_id,
  classified.timestamp AS event_timestamp,
  classified.error_message,
  JSON_VALUE(classified.result, '$.category') AS error_category,
  JSON_VALUE(classified.result, '$.severity') AS severity,
  JSON_VALUE(classified.result, '$.action') AS suggested_action,
  CURRENT_TIMESTAMP() AS analyzed_at
FROM
  AI.GENERATE_TEXT(
    MODEL `PROJECT.DATASET.REMOTE_MODEL`,
    (
      SELECT
        e.session_id,
        e.timestamp,
        e.error_message,
        CONCAT(
          'Classify this agent error into exactly one category ',
          '(configuration, authentication, rate_limit, data_quality, ',
          'timeout, internal, unknown) and severity (critical, high, ',
          'medium, low). Return JSON only: {"category": "...", ',
          '"severity": "...", "action": "..."}\n\nError: ',
          -- Placeholder messages count as missing, as in the filter below.
          COALESCE(
            CASE
              WHEN LOWER(TRIM(e.error_message)) IN
                ('', '<na>', 'nan', 'nat', 'none', 'null')
                THEN NULL
              ELSE e.error_message
            END,
            NULLIF(TRIM(e.event_type), ''),
            e.status
          )
        ) AS prompt
      FROM APPENDS(
        TABLE `PROJECT.DATASET.agent_events`,
        -- To resume, replace only this APPENDS start-timestamp argument.
        CURRENT_TIMESTAMP() - INTERVAL 1 SECOND
      ) AS e
      WHERE
        ENDS_WITH(e.event_type, '_ERROR')
        OR LOWER(TRIM(e.error_message)) NOT IN
           ('', '<na>', 'nan', 'nat', 'none', 'null')
        OR e.status = 'ERROR'
    ),
    -- Ask for JSON that matches the schema. Keep thinking_level LOW and
    -- 8192 output tokens so thinking tokens do not truncate the JSON reply.
    STRUCT(
      '''{
        "generation_config": {
          "response_mime_type": "application/json",
          "response_schema": {
            "type": "OBJECT",
            "properties": {
              "category": {
                "type": "STRING",
                "enum": ["configuration", "authentication", "rate_limit",
                         "data_quality", "timeout", "internal", "unknown"]
              },
              "severity": {
                "type": "STRING",
                "enum": ["critical", "high", "medium", "low"]
              },
              "action": {"type": "STRING"}
            },
            "required": ["category", "severity", "action"]
          },
          "max_output_tokens": 8192,
          "thinking_config": {"thinking_level": "LOW"}
        }
      }''' AS model_params
    )
  ) AS classified
-- A failed call returns an error in status and no result. Skip NULL, blank,
-- invalid/non-JSON, non-object, or incomplete replies instead of storing NULL
-- category, severity, or action fields. JSON_TYPE returns 'null' for JSON null
-- and NULL for a parse failure. TRIM also drops SQL NULL results.
-- Skipped errors stay in agent_events, which remains the system of record.
WHERE
  classified.status = ''
  AND TRIM(classified.result) <> ''
  AND JSON_TYPE(SAFE.PARSE_JSON(classified.result)) = 'object'
  AND JSON_VALUE(classified.result, '$.category') IS NOT NULL
  AND JSON_VALUE(classified.result, '$.severity') IS NOT NULL
  AND JSON_VALUE(classified.result, '$.action') IS NOT NULL;
