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

-- Continuous Query: Event Metrics → Bigtable Dashboard
--
-- Streams per-event metrics to Bigtable for low-latency dashboard
-- reads (e.g. Grafana, Looker real-time panels).  Each event is
-- written as a separate Bigtable row — no GROUP BY (continuous
-- queries do not allow aggregation).
--
-- Row key format: session_id#timestamp to enable range scans per
-- session.  Bigtable column family "metrics" stores the event data.
--
-- Prerequisites:
--   1. Enterprise reservation (see setup_reservation.md)
--   2. Bigtable instance + table with column family "metrics"
--   3. Bigtable write access (e.g. roles/bigtable.user) for the principal
--      running the query; no BigQuery connection is needed
--
-- Placeholders:
--   PROJECT      — GCP project ID
--   DATASET      — BigQuery dataset
--   BT_PROJECT   — Bigtable project (often same as PROJECT)
--   BT_INSTANCE  — Bigtable instance ID
--   BT_TABLE     — Bigtable table name
--   BT_APP_PROFILE — Bigtable app profile ID (use single-cluster
--                    routing and low request priority, with the
--                    cluster in the dataset's region)
--
-- Start the continuous query:
--   bq query --use_legacy_sql=false --continuous=true \
--     < bigtable_dashboard.sql

EXPORT DATA
OPTIONS (
  format = 'CLOUD_BIGTABLE',
  overwrite = true,
  uri = 'https://bigtable.googleapis.com/projects/BT_PROJECT/instances/BT_INSTANCE/appProfiles/BT_APP_PROFILE/tables/BT_TABLE',
  bigtable_options = """{
    "columnFamilies": [{
      "familyId": "metrics"
    }]
  }"""
)
AS
SELECT
  CONCAT(session_id, '#', CAST(timestamp AS STRING)) AS rowkey,
  STRUCT(
    session_id,
    event_type,
    agent,
    CAST(
      JSON_VALUE(latency_ms, '$.total_ms') AS FLOAT64
    ) AS latency_total_ms,
    event_type = 'TOOL_STARTING' AS is_tool_call,
    event_type = 'TOOL_ERROR' AS is_tool_error,
    event_type = 'LLM_REQUEST' AS is_llm_call,
    event_type = 'USER_MESSAGE_RECEIVED' AS is_user_turn,
    (COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE)
     OR COALESCE(LOWER(TRIM(error_message)) NOT IN
                 ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE)
     OR COALESCE(status = 'ERROR', FALSE)) AS is_error,
    CAST(timestamp AS STRING) AS event_timestamp
  ) AS metrics
FROM
  APPENDS(
    TABLE `PROJECT.DATASET.agent_events`,
    -- To resume, replace only this APPENDS start-timestamp argument.
    CURRENT_TIMESTAMP() - INTERVAL 1 SECOND
  );
