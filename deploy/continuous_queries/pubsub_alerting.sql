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

-- Continuous Query: Critical Error → Pub/Sub Alerting
--
-- Publishes error events to a Pub/Sub topic for real-time alerting
-- (PagerDuty, Slack, etc.).  Each qualifying row is published
-- independently — no aggregation.
--
-- Prerequisites:
--   1. Enterprise reservation (see setup_reservation.md)
--   2. Pub/Sub topic: projects/PROJECT/topics/agent-alerts
--      For the export URI, see the Placeholders section below.
--   3. BQ connection with Pub/Sub write access
--
-- Placeholders:
--   PROJECT — GCP project ID
--   DATASET — BigQuery dataset
--   TOPIC   — full Pub/Sub topic URI, e.g.
-- https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts
--
-- Start the continuous query:
--   bq query --use_legacy_sql=false --continuous=true \
--     < pubsub_alerting.sql

EXPORT DATA
OPTIONS (
  format = 'CLOUD_PUBSUB',
  uri = 'TOPIC'
)
AS
SELECT
  TO_JSON_STRING(
    STRUCT(
      -- Add your schema's stable per-event key here if subscribers need to
      -- deduplicate replayed alerts by event ID.
      session_id,
      event_type,
      agent,
      error_message,
      status,
      timestamp,
      'critical' AS severity
    )
  ) AS message
FROM
  APPENDS(
    TABLE `PROJECT.DATASET.agent_events`,
    -- To resume, replace only this APPENDS start-timestamp argument.
    CURRENT_TIMESTAMP() - INTERVAL 1 SECOND
  )
WHERE
  ENDS_WITH(event_type, '_ERROR')
  OR LOWER(TRIM(error_message)) NOT IN
     ('', '<na>', 'nan', 'nat', 'none', 'null')
  OR status = 'ERROR';
