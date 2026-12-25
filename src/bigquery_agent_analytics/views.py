# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Event-specific BigQuery views for agent analytics.

Creates standard (non-materialized) BigQuery views that unnest the
generic ``agent_events`` table into per-event-type views with typed
columns.  Every view retains the standard identity headers:
``timestamp``, ``event_type``, ``agent``, ``session_id``,
``invocation_id``.

Per-event views also expose ``otel_span_id`` and ``otel_trace_id``,
read from the ``attributes.otel`` object the producer writes when
OpenTelemetry correlation is enabled (#312).  For an events table whose
producer projects payload columns out (``payload_column_denylist``,
#321), pass the same names as ``ViewManager(denied_columns=...)``: views
that read a denied column are skipped, and denying ``attributes`` also
drops the OpenTelemetry columns.

``ViewManager`` also deploys cross-event analytical views — views that
span several event types — from a second registry,
``_CROSS_EVENT_VIEW_DEFS``.  Both registries share one manager, one
``create_all_views()`` call and one ``views`` CLI path (#210).

Example usage::

    from bigquery_agent_analytics.views import ViewManager

    vm = ViewManager(
        project_id="my-project",
        dataset_id="analytics",
        table_id="agent_events",
    )
    vm.create_all_views()              # per-event + cross-event views
    vm.create_view("LLM_REQUEST")      # create a single view
    print(vm.get_view_sql("TOOL_STARTING"))  # inspect SQL without creating
"""

from __future__ import annotations

from collections.abc import Collection
import logging
import re
from typing import Any, Optional

from google.cloud import bigquery

from ._telemetry import LabeledBigQueryClient
from ._telemetry import make_bq_client
from ._telemetry import with_sdk_labels

logger = logging.getLogger("bigquery_agent_analytics." + __name__)

# ------------------------------------------------------------------ #
# Standard header columns included in every view                       #
# ------------------------------------------------------------------ #

_STANDARD_HEADERS = """\
  timestamp,
  event_type,
  agent,
  session_id,
  invocation_id,
  user_id,
  trace_id,
  span_id,
  parent_span_id,
  status,
  error_message,
  is_truncated"""

# ------------------------------------------------------------------ #
# OpenTelemetry correlation columns (#312)                             #
# ------------------------------------------------------------------ #
# Projected into every per-event view right after the standard
# headers.  The producer writes ``attributes.otel`` only when
# ``BigQueryLoggerConfig(enable_otel_correlation=True)``, so both
# columns are NULL otherwise.  They read ``attributes`` and are kept
# out of ``_STANDARD_HEADERS`` so that denying that column drops them.

_OTEL_CORRELATION_COLUMNS = """\
  JSON_VALUE(attributes, '$.otel.span_id') AS otel_span_id,
  JSON_VALUE(attributes, '$.otel.trace_id') AS otel_trace_id"""

# Payload columns the producer can project out of the events table
# (``BigQueryLoggerConfig.payload_column_denylist``, #321).  The
# producer rejects any other column name in that list.
_PROJECTABLE_PAYLOAD_COLUMNS = frozenset(
    {"content", "content_parts", "attributes", "latency_ms"}
)

# ------------------------------------------------------------------ #
# Per-event-type column definitions                                    #
# ------------------------------------------------------------------ #
# Each entry maps an event_type string to a tuple of
# (view_suffix, extra_columns_sql).  ``extra_columns_sql`` extracts
# event-specific fields from the ``content`` and ``attributes`` JSON
# columns into typed top-level columns.  An empty string means the
# view has only the standard headers.

_EVENT_VIEW_DEFS: dict[str, tuple[str, str]] = {
    "USER_MESSAGE_RECEIVED": (
        "user_messages",
        "",
    ),
    "LLM_REQUEST": (
        "llm_requests",
        """\
  JSON_VALUE(attributes, '$.model') AS model,
  content AS request_content,
  JSON_QUERY(attributes, '$.llm_config') AS llm_config,
  JSON_QUERY(attributes, '$.tools') AS tools""",
    ),
    "LLM_RESPONSE": (
        "llm_responses",
        """\
  JSON_QUERY(content, '$.response') AS response,
  CAST(JSON_VALUE(content, '$.usage.prompt') AS INT64) AS usage_prompt_tokens,
  CAST(JSON_VALUE(content, '$.usage.completion') AS INT64) AS usage_completion_tokens,
  CAST(JSON_VALUE(content, '$.usage.total') AS INT64) AS usage_total_tokens,
  CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms,
  CAST(JSON_VALUE(
    latency_ms, '$.time_to_first_token_ms'
  ) AS INT64) AS ttft_ms,
  JSON_VALUE(attributes, '$.model_version') AS model_version,
  JSON_QUERY(attributes, '$.usage_metadata') AS usage_metadata""",
    ),
    "LLM_ERROR": (
        "llm_errors",
        """\
  CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms""",
    ),
    "TOOL_STARTING": (
        "tool_starts",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args,
  JSON_VALUE(content, '$.tool_origin') AS tool_origin""",
    ),
    "TOOL_COMPLETED": (
        "tool_completions",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.result') AS tool_result,
  JSON_VALUE(content, '$.tool_origin') AS tool_origin,
  CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms,
  -- ADK 2.0 long-running pair keys (#199/#293). Null on ordinary
  -- (non-long-running) completions; set on the resume row that pairs
  -- with a TOOL_PAUSED. `pause_orphan` is reserved for the pause
  -- registry (#206) — the producer emits it null until that lands.
  JSON_VALUE(attributes, '$.adk.function_call_id') AS function_call_id,
  JSON_VALUE(attributes, '$.adk.pause_kind') AS pause_kind,
  CAST(JSON_VALUE(attributes, '$.adk.pause_orphan') AS BOOL) AS pause_orphan""",
    ),
    "TOOL_ERROR": (
        "tool_errors",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args,
  JSON_VALUE(content, '$.tool_origin') AS tool_origin,
  CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms""",
    ),
    "AGENT_STARTING": (
        "agent_starts",
        """\
  JSON_VALUE(content, '$.text_summary') AS agent_instruction""",
    ),
    "AGENT_COMPLETED": (
        "agent_completions",
        """\
  CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS total_ms""",
    ),
    "INVOCATION_STARTING": (
        "invocation_starts",
        "",
    ),
    "INVOCATION_COMPLETED": (
        "invocation_completions",
        "",
    ),
    "STATE_DELTA": (
        "state_deltas",
        """\
  JSON_QUERY(attributes, '$.state_delta') AS state_delta""",
    ),
    "HITL_CREDENTIAL_REQUEST": (
        "hitl_credential_requests",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args""",
    ),
    "HITL_CONFIRMATION_REQUEST": (
        "hitl_confirmation_requests",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args""",
    ),
    "HITL_INPUT_REQUEST": (
        "hitl_input_requests",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args""",
    ),
    "HITL_CREDENTIAL_REQUEST_COMPLETED": (
        "hitl_credential_completions",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.result') AS tool_result""",
    ),
    "HITL_CONFIRMATION_REQUEST_COMPLETED": (
        "hitl_confirmation_completions",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.result') AS tool_result""",
    ),
    "HITL_INPUT_REQUEST_COMPLETED": (
        "hitl_input_completions",
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.result') AS tool_result""",
    ),
    # A2A_INTERACTION is emitted by the BQ AA Plugin whenever a
    # supervisor agent invokes a `RemoteA2aAgent` sub-agent. The
    # ADK plugin populates these fields under
    # `attributes.a2a_metadata` when `event.custom_metadata`
    # carries `a2a:request` / `a2a:response`. The SDK side surfaces
    # the lineage IDs (task_id / context_id) plus the full
    # request / response payloads as typed top-level columns so
    # downstream consumers can join without re-extracting JSON.
    #
    # `receiver_session_id` is the receiver-side ADK session id
    # echoed back to the caller via response metadata. The COALESCE
    # handles both A2A response shapes:
    #   - Task-shaped responses: the executor populates
    #     `task.metadata.adk_session_id` and the BQ AA Plugin
    #     stores the full task object as `a2a:response`. The plugin
    #     also uses that task object as the row's `content` column,
    #     so the same value is reachable via either path.
    #   - `A2AMessage`-shaped responses: when populated, the value
    #     is at the same nested path; when not populated, the
    #     COALESCE returns NULL and downstream consumers should
    #     treat the receiver_session_id as diagnostic only and
    #     fall back to the context-level join
    #     (caller.a2a_context_id == receiver.session_id) for the
    #     primary stitch.
    "A2A_INTERACTION": (
        "a2a_interactions",
        """\
  JSON_VALUE(
    attributes, '$.a2a_metadata."a2a:task_id"'
  ) AS a2a_task_id,
  JSON_VALUE(
    attributes, '$.a2a_metadata."a2a:context_id"'
  ) AS a2a_context_id,
  JSON_QUERY(
    attributes, '$.a2a_metadata."a2a:request"'
  ) AS a2a_request,
  JSON_QUERY(
    attributes, '$.a2a_metadata."a2a:response"'
  ) AS a2a_response,
  COALESCE(
    JSON_VALUE(content, '$.metadata.adk_session_id'),
    JSON_VALUE(
      attributes,
      '$.a2a_metadata."a2a:response".metadata.adk_session_id'
    )
  ) AS receiver_session_id""",
    ),
    # ---------------------------------------------------------------- #
    # ADK 2.0 event types (producer: BQ AA Plugin minimum cut, #293).   #
    # Column SQL mirrors the keys the producer actually emits.          #
    # ---------------------------------------------------------------- #
    "AGENT_TRANSFER": (
        "agent_transfers",
        """\
  JSON_VALUE(content, '$.from_agent') AS from_agent,
  JSON_VALUE(content, '$.to_agent') AS to_agent""",
    ),
    "EVENT_COMPACTION": (
        "event_compactions",
        # start/end are float epoch seconds; preserve sub-second
        # precision via micros rather than CAST(... AS TIMESTAMP).
        """\
  TIMESTAMP_MICROS(CAST(
    CAST(JSON_VALUE(content, '$.start_timestamp') AS FLOAT64) * 1000000 AS INT64
  )) AS start_timestamp,
  TIMESTAMP_MICROS(CAST(
    CAST(JSON_VALUE(content, '$.end_timestamp') AS FLOAT64) * 1000000 AS INT64
  )) AS end_timestamp,
  JSON_VALUE(content, '$.compacted_content') AS compacted_content""",
    ),
    "AGENT_STATE_CHECKPOINT": (
        "agent_state_checkpoints",
        # Inline payload only; offload columns (agent_state_uri,
        # agent_state_sha256) are a #208 follow-up.
        #
        # agent_state_type is the presence discriminator (mirrors the
        # producer's own view). JSON_QUERY on an explicit JSON null
        # returns JSON null, not SQL NULL, so consumers read JSON_TYPE
        # to tell apart: SQL NULL = key absent, 'null' = the explicit
        # {agent_state: null, end_of_agent: true} shape, anything else
        # = a real state object.
        """\
  JSON_QUERY(content, '$.agent_state') AS agent_state,
  JSON_TYPE(JSON_QUERY(content, '$.agent_state')) AS agent_state_type,
  CAST(JSON_VALUE(content, '$.end_of_agent') AS BOOL) AS end_of_agent""",
    ),
    "TOOL_PAUSED": (
        "tool_pauses",
        # pause_orphan is NOT a TOOL_PAUSED field — it lives on the
        # long-running TOOL_COMPLETED row (see that view + #206/#215).
        """\
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_QUERY(content, '$.args') AS tool_args,
  JSON_VALUE(attributes, '$.adk.function_call_id') AS function_call_id,
  JSON_VALUE(attributes, '$.adk.pause_kind') AS pause_kind""",
    ),
    # Workflow-node boundaries: base-header-only views for now. Typed
    # columns are blocked on the producer's boundary-derivation choice
    # in #207 (event-observation vs OTel-span) and land in a follow-up.
    # TODO(#207): add typed extra columns once the boundary shape is set.
    "WORKFLOW_NODE_STARTING": (
        "workflow_node_starts",
        "",
    ),
    "WORKFLOW_NODE_COMPLETED": (
        "workflow_node_completions",
        "",
    ),
}

# ------------------------------------------------------------------ #
# Cross-event view definitions                                         #
# ------------------------------------------------------------------ #
# Analytical views that span several event types, so they cannot be
# expressed as "standard headers + extra columns WHERE event_type = X".
# Each entry maps a view key to a tuple of (view_suffix, query_sql).
# ``query_sql`` is the full SELECT body and is rendered with
# ``str.format``, so literal braces must be doubled.  Placeholders:
#
#   {project}, {dataset}  the manager's project and dataset
#   {table}               the source events table
#   {view_prefix}         the manager's view prefix, for reading a
#                         per-event view, e.g.
#                         `{project}.{dataset}.{view_prefix}tool_starts`
#
# Keys share ``create_all_views()``'s result dict with the event types
# above and suffixes share their BigQuery namespace, so neither may
# collide with ``_EVENT_VIEW_DEFS``.  Entries deploy in insertion order,
# after every per-event view; a view that reads another cross-event
# view must come after it.
#
# ADK 2.0 consumer views (#212-#217).

_CROSS_EVENT_VIEW_DEFS: dict[str, tuple[str, str]] = {
    "compaction_windows": (
        "compaction_windows",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(invocation_id, '') AS invocation_id,
    SAFE_CAST(JSON_VALUE(content, '$.start_timestamp') AS FLOAT64) AS start_seconds,
    SAFE_CAST(JSON_VALUE(content, '$.end_timestamp') AS FLOAT64) AS end_seconds
  FROM `{project}.{dataset}.{table}`
  WHERE event_type = 'EVENT_COMPACTION'
), converted AS (
  SELECT
    *,
    SAFE.TIMESTAMP_MICROS(
      SAFE_CAST(SAFE_MULTIPLY(start_seconds, 1000000) AS INT64)
    ) AS start_ts,
    SAFE.TIMESTAMP_MICROS(
      SAFE_CAST(SAFE_MULTIPLY(end_seconds, 1000000) AS INT64)
    ) AS end_ts
  FROM parsed
)
SELECT DISTINCT
  app_name,
  user_id,
  session_id,
  invocation_id,
  start_ts,
  end_ts,
  start_seconds,
  end_seconds
FROM converted
WHERE app_name IS NOT NULL
  AND user_id IS NOT NULL
  AND session_id IS NOT NULL
  AND invocation_id IS NOT NULL
  AND start_ts IS NOT NULL
  AND end_ts IS NOT NULL
  AND end_seconds >= start_seconds
""",
    ),
    # One row per AGENT_TRANSFER (#213). A chain is ordered by timestamp
    # within an invocation; equal timestamps have no defined order.
    "agent_transfer_chains": (
        "agent_transfer_chains",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(invocation_id, '') AS invocation_id,
    timestamp,
    span_id,
    NULLIF(JSON_VALUE(content, '$.from_agent'), '') AS from_agent,
    NULLIF(JSON_VALUE(content, '$.to_agent'), '') AS to_agent
  FROM `{project}.{dataset}.{table}`
  WHERE event_type = 'AGENT_TRANSFER'
)
SELECT
  app_name,
  user_id,
  session_id,
  invocation_id,
  timestamp,
  from_agent,
  to_agent,
  span_id
FROM parsed
WHERE app_name IS NOT NULL
  AND user_id IS NOT NULL
  AND session_id IS NOT NULL
  AND invocation_id IS NOT NULL
  AND timestamp IS NOT NULL
  AND from_agent IS NOT NULL
  AND to_agent IS NOT NULL
""",
    ),
    # Distinct branches per invocation (#214). Only rows written from an
    # ADK Event carry a branch, so rows without a source_event_id are left
    # out. An invocation whose Event rows have no branch keeps its row, with
    # distinct_branch_count = 0.
    "branch_fanout": (
        "branch_fanout",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(invocation_id, '') AS invocation_id,
    NULLIF(
      JSON_VALUE(attributes, '$.adk.source_event_id'), ''
    ) AS source_event_id,
    NULLIF(JSON_VALUE(attributes, '$.adk.branch'), '') AS branch
  FROM `{project}.{dataset}.{table}`
  WHERE JSON_VALUE(attributes, '$.adk.source_event_id') IS NOT NULL
)
SELECT
  app_name,
  user_id,
  session_id,
  invocation_id,
  COUNT(DISTINCT branch) AS distinct_branch_count
FROM parsed
WHERE app_name IS NOT NULL
  AND user_id IS NOT NULL
  AND session_id IS NOT NULL
  AND invocation_id IS NOT NULL
  AND source_event_id IS NOT NULL
GROUP BY
  app_name,
  user_id,
  session_id,
  invocation_id
""",
    ),
    # Scopes per invocation and scope kind (#217), behind the same
    # source_event_id gate as branch_fanout. One ADK Event can write several
    # rows, so source_event_count, not row_count, measures volume.
    "scope_cardinality": (
        "scope_cardinality",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(invocation_id, '') AS invocation_id,
    NULLIF(
      JSON_VALUE(attributes, '$.adk.source_event_id'), ''
    ) AS source_event_id,
    COALESCE(JSON_VALUE(attributes, '$.adk.scope.kind'), 'unscoped') AS scope_kind,
    NULLIF(JSON_VALUE(attributes, '$.adk.scope.id'), '') AS scope_id
  FROM `{project}.{dataset}.{table}`
  WHERE JSON_VALUE(attributes, '$.adk.source_event_id') IS NOT NULL
)
SELECT
  app_name,
  user_id,
  session_id,
  invocation_id,
  scope_kind,
  COUNT(DISTINCT scope_id) AS distinct_scope_count,
  COUNT(DISTINCT source_event_id) AS source_event_count,
  COUNT(*) AS row_count
FROM parsed
WHERE app_name IS NOT NULL
  AND user_id IS NOT NULL
  AND session_id IS NOT NULL
  AND invocation_id IS NOT NULL
  AND source_event_id IS NOT NULL
GROUP BY
  app_name,
  user_id,
  session_id,
  invocation_id,
  scope_kind
""",
    ),
    # One row per workflow node and invocation (#212). The producer writes
    # node.path and node.parent_run_id but no parent path, so parent_path is
    # derived from node_path (NULL for a single-segment root). The parent is
    # joined on parent_path plus the full telemetry identity, never on
    # parent_run_id: run IDs are unique only within one path segment. A
    # parent with no row in the same invocation, such as one that ran
    # before a resume, leaves parent_node_run_id NULL.
    "workflow_invocations": (
        "workflow_invocations",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(invocation_id, '') AS invocation_id,
    NULLIF(JSON_VALUE(attributes, '$.adk.node.path'), '') AS node_path,
    NULLIF(JSON_VALUE(attributes, '$.adk.node.run_id'), '') AS node_run_id,
    NULLIF(
      JSON_VALUE(attributes, '$.adk.source_event_id'), ''
    ) AS source_event_id,
    timestamp
  FROM `{project}.{dataset}.{table}`
  WHERE NULLIF(JSON_VALUE(attributes, '$.adk.node.path'), '') IS NOT NULL
), nodes AS (
  SELECT
    app_name,
    user_id,
    session_id,
    invocation_id,
    node_path,
    MIN(node_run_id) AS node_run_id,
    CASE
      WHEN STRPOS(node_path, '/') = 0 THEN NULL
      ELSE REGEXP_REPLACE(node_path, r'/[^/]+$', '')
    END AS parent_path,
    MIN(timestamp) AS first_seen_ts,
    MAX(timestamp) AS last_seen_ts,
    COUNT(DISTINCT source_event_id) AS source_event_count,
    COUNT(*) AS event_count
  FROM parsed
  WHERE app_name IS NOT NULL
    AND user_id IS NOT NULL
    AND session_id IS NOT NULL
    AND invocation_id IS NOT NULL
  GROUP BY
    app_name,
    user_id,
    session_id,
    invocation_id,
    node_path
)
SELECT
  nodes.app_name,
  nodes.user_id,
  nodes.session_id,
  nodes.invocation_id,
  nodes.node_path,
  nodes.node_run_id,
  nodes.parent_path,
  parent.node_run_id AS parent_node_run_id,
  nodes.first_seen_ts,
  nodes.last_seen_ts,
  nodes.source_event_count,
  nodes.event_count
FROM nodes
LEFT JOIN nodes AS parent
  ON nodes.app_name = parent.app_name
  AND nodes.user_id = parent.user_id
  AND nodes.session_id = parent.session_id
  AND nodes.invocation_id = parent.invocation_id
  AND nodes.parent_path = parent.node_path
""",
    ),
    # A tool can finish in a different invocation. Keep orphan completions
    # separate even when their pause arrives later (#215).
    "long_running_tool_durations": (
        "long_running_tool_durations",
        """\
WITH parsed AS (
  SELECT
    NULLIF(JSON_VALUE(attributes, '$.adk.app_name'), '') AS app_name,
    NULLIF(user_id, '') AS user_id,
    NULLIF(session_id, '') AS session_id,
    NULLIF(JSON_VALUE(attributes, '$.adk.function_call_id'), '') AS function_call_id,
    NULLIF(invocation_id, '') AS invocation_id,
    event_type,
    timestamp,
    COALESCE(LOWER(JSON_VALUE(attributes, '$.adk.pause_orphan')) = 'true',
             FALSE) AS is_orphan
  FROM `{project}.{dataset}.{table}`
  WHERE event_type IN ('TOOL_PAUSED', 'TOOL_COMPLETED')
    AND JSON_VALUE(attributes, '$.adk.pause_kind') = 'tool'
    AND timestamp IS NOT NULL
), identified AS (
  SELECT * FROM parsed
  WHERE app_name IS NOT NULL AND user_id IS NOT NULL
    AND session_id IS NOT NULL AND function_call_id IS NOT NULL
), pauses AS (
  SELECT
    app_name, user_id, session_id, function_call_id,
    MIN(timestamp) AS pause_ts
  FROM identified
  WHERE event_type = 'TOOL_PAUSED'
  GROUP BY app_name, user_id, session_id, function_call_id
), completions AS (
  SELECT
    *,
    ROW_NUMBER() OVER (
      PARTITION BY app_name, user_id, session_id, function_call_id, is_orphan
      ORDER BY timestamp DESC, invocation_id IS NULL, invocation_id
    ) AS rn
  FROM identified
  WHERE event_type = 'TOOL_COMPLETED'
)
SELECT
  c.app_name,
  c.user_id,
  c.session_id,
  c.invocation_id,
  c.function_call_id,
  p.pause_ts,
  c.timestamp AS complete_ts,
  UNIX_MICROS(c.timestamp) - UNIX_MICROS(p.pause_ts) AS duration_us,
  CASE WHEN c.is_orphan THEN 'orphan_completion' ELSE 'completed' END AS status
FROM completions AS c
LEFT JOIN pauses AS p
  ON NOT c.is_orphan
  AND c.app_name = p.app_name
  AND c.user_id = p.user_id
  AND c.session_id = p.session_id
  AND c.function_call_id = p.function_call_id
WHERE c.rn = 1 AND (c.is_orphan OR c.timestamp >= p.pause_ts)
""",
    ),
    "session_coverage": (
        "session_coverage",
        """\
WITH events AS (
  SELECT
    session_id, user_id,
    JSON_VALUE(attributes, '$.root_agent_name') AS root_agent_name,
    JSON_VALUE(attributes, '$.adk.app_name') AS app_name,
    JSON_VALUE(attributes, '$.experiment_id') AS experiment_id,
    NULLIF(trace_id, '') AS trace_id, NULLIF(span_id, '') AS span_id,
    timestamp,
    CASE WHEN is_truncated THEN 1 ELSE 0 END AS truncated,
    event_type = 'LLM_RESPONSE' AS is_response,
    event_type IN ('LLM_REQUEST', 'LLM_RESPONSE') AND COALESCE(
      NULLIF(TRIM(JSON_VALUE(attributes, '$.model_version')), ''),
      NULLIF(TRIM(JSON_VALUE(attributes, '$.model')), '')
    ) IS NOT NULL AS has_model,
    event_type = 'LLM_RESPONSE' AND COALESCE(
      SAFE_CAST(JSON_VALUE(content, '$.usage.prompt') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.prompt_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.prompt_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.input_tokens') AS INT64)
    ) IS NOT NULL AS has_input,
    event_type = 'LLM_RESPONSE' AND COALESCE(
      SAFE_CAST(JSON_VALUE(content, '$.usage.completion') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.completion_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.candidates_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(attributes, '$.output_tokens') AS INT64)
    ) IS NOT NULL AS has_output
  FROM `{project}.{dataset}.{table}`
), spans AS (
  -- Fold chunks and their request only within the same session and span.
  SELECT
    session_id, user_id, root_agent_name, app_name, experiment_id,
    MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts,
    SUM(truncated) AS truncated_events, MAX(is_response) AS is_response,
    MAX(has_model) AS has_model, MAX(has_input) AS has_input, MAX(has_output) AS has_output
  FROM events
  WHERE trace_id IS NOT NULL AND span_id IS NOT NULL
  GROUP BY session_id, user_id, root_agent_name, app_name, experiment_id, trace_id, span_id
  UNION ALL
  -- Without both IDs, even identical rows may represent distinct calls.
  SELECT
    session_id, user_id, root_agent_name, app_name, experiment_id,
    timestamp, timestamp, truncated, is_response, has_model, has_input, has_output
  FROM events
  WHERE trace_id IS NULL OR span_id IS NULL
), sessions AS (
  SELECT
    session_id, user_id, root_agent_name, app_name, experiment_id,
    MIN(first_ts) AS first_event_at, MAX(last_ts) AS last_event_at,
    SUM(truncated_events) AS truncated_events,
    COUNT(CASE WHEN is_response THEN 1 END) AS llm_responses,
    COUNT(CASE WHEN is_response AND has_model THEN 1 END) AS responses_with_model,
    COUNT(CASE WHEN has_input AND has_output THEN 1 END) AS responses_with_tokens,
    COUNT(CASE WHEN has_model AND has_input AND has_output THEN 1 END) AS complete_responses
  FROM spans
  GROUP BY session_id, user_id, root_agent_name, app_name, experiment_id
)
SELECT *, 1.0 * complete_responses / NULLIF(llm_responses, 0) AS coverage_ratio
FROM sessions
""",
    ),
}

# ------------------------------------------------------------------ #
# View Template                                                        #
# ------------------------------------------------------------------ #

_VIEW_SQL_TEMPLATE = """\
CREATE OR REPLACE VIEW `{project}.{dataset}.{view_name}` AS
SELECT
{select_clause}
FROM `{project}.{dataset}.{table}`
WHERE event_type = '{event_type}'
"""


def _build_view_sql(
    project: str,
    dataset: str,
    table: str,
    event_type: str,
    view_name: str,
    extra_columns: str,
    denied_columns: Collection[str] = (),
) -> str:
  """Builds the CREATE OR REPLACE VIEW SQL for one event type.

  The select list is the standard headers, then the OpenTelemetry
  correlation columns (omitted when ``attributes`` is in
  ``denied_columns``), then the event-specific ``extra_columns``.
  """
  columns = [_STANDARD_HEADERS]
  if "attributes" not in denied_columns:
    columns.append(_OTEL_CORRELATION_COLUMNS)
  if extra_columns:
    columns.append(extra_columns)
  return _VIEW_SQL_TEMPLATE.format(
      project=project,
      dataset=dataset,
      table=table,
      view_name=view_name,
      event_type=event_type,
      select_clause=",\n".join(columns),
  )


def _validate_denied_columns(
    denied_columns: Optional[Collection[str]],
) -> frozenset[str]:
  """Returns ``denied_columns`` as a frozenset after validating it.

  Mirrors the producer's ``payload_column_denylist`` check: only the
  projectable payload columns may be named.

  Raises:
      TypeError: If ``denied_columns`` is a single string.
      ValueError: If it names any other column.
  """
  if denied_columns is None:
    return frozenset()
  if isinstance(denied_columns, str):
    raise TypeError(
        "denied_columns must be a collection of column names, not a"
        f" string; did you mean ({denied_columns!r},)?"
    )
  denied = frozenset(denied_columns)
  invalid = denied - _PROJECTABLE_PAYLOAD_COLUMNS
  if invalid:
    raise ValueError(
        "denied_columns may only contain projectable payload columns"
        f" {sorted(_PROJECTABLE_PAYLOAD_COLUMNS)}; got"
        f" {sorted(invalid, key=repr)}."
    )
  return denied


def _referenced_columns(sql: str, columns: Collection[str]) -> list[str]:
  """Returns the sorted names in ``columns`` that ``sql`` references.

  A column counts as referenced when it appears as a bare identifier
  (``\\b<column>\\b``), the same rule the producer uses to drop view
  columns that read a denied column.
  """
  return sorted(
      column
      for column in columns
      if re.search(rf"\b{re.escape(column)}\b", sql)
  )


_CROSS_EVENT_VIEW_SQL_TEMPLATE = """\
CREATE OR REPLACE VIEW `{project}.{dataset}.{view_name}` AS
{query}
"""


def _build_cross_event_view_sql(
    project: str,
    dataset: str,
    table: str,
    view_prefix: str,
    view_name: str,
    query_sql: str,
) -> str:
  """Builds the CREATE OR REPLACE VIEW SQL for one cross-event view."""
  query = query_sql.format(
      project=project,
      dataset=dataset,
      table=table,
      view_prefix=view_prefix,
  )
  return _CROSS_EVENT_VIEW_SQL_TEMPLATE.format(
      project=project,
      dataset=dataset,
      view_name=view_name,
      query=query,
  )


def _check_view_registries() -> None:
  """Raises ValueError if the two registries collide.

  A shared key would overwrite an entry in ``create_all_views()``'s
  result; a shared suffix would make one view replace the other.
  """
  shared_keys = sorted(set(_CROSS_EVENT_VIEW_DEFS) & set(_EVENT_VIEW_DEFS))
  if shared_keys:
    raise ValueError(
        f"Cross-event view keys collide with event types: {shared_keys}"
    )
  suffixes = [suffix for suffix, _ in _EVENT_VIEW_DEFS.values()]
  suffixes += [suffix for suffix, _ in _CROSS_EVENT_VIEW_DEFS.values()]
  shared_suffixes = sorted({s for s in suffixes if suffixes.count(s) > 1})
  if shared_suffixes:
    raise ValueError(f"View suffixes are not unique: {shared_suffixes}")


# ------------------------------------------------------------------ #
# ViewManager                                                          #
# ------------------------------------------------------------------ #


class ViewManager:
  """Manages BigQuery views over the agent events table.

  Deploys the per-event-type views (``_EVENT_VIEW_DEFS``) and the
  cross-event analytical views (``_CROSS_EVENT_VIEW_DEFS``).  Methods
  that take an ``event_type`` accept a key from either registry.

  Args:
      project_id: Google Cloud project ID.
      dataset_id: BigQuery dataset containing agent events.
      table_id: Source table name (default ``agent_events``).
      view_prefix: Optional prefix for view names (e.g. ``"adk_"``).
      bq_client: Optional pre-configured BigQuery client.
      denied_columns: Payload columns missing from the events table
          because the producer projects them out
          (``BigQueryLoggerConfig.payload_column_denylist``).  Only
          ``content``, ``content_parts``, ``attributes`` and
          ``latency_ms`` are accepted.  A view whose SQL reads a denied
          column is skipped by ``create_all_views()`` and rejected by
          ``create_view()``.  Denying ``attributes`` also drops the
          ``otel_span_id`` / ``otel_trace_id`` columns from every
          per-event view.  ``None`` or empty (the default) denies
          nothing.

  Raises:
      TypeError: If ``denied_columns`` is a single string.
      ValueError: If ``denied_columns`` names any other column.
  """

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      table_id: str = "agent_events",
      view_prefix: str = "adk_",
      bq_client: Optional[bigquery.Client] = None,
      *,
      denied_columns: Optional[Collection[str]] = (),
  ) -> None:
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.table_id = table_id
    self.view_prefix = view_prefix
    self.denied_columns = _validate_denied_columns(denied_columns)
    self._bq_client = bq_client
    self._warned_unlabeled_client = False

  @property
  def bq_client(self) -> bigquery.Client:
    if self._bq_client is None:
      self._bq_client = make_bq_client(self.project_id)
    elif isinstance(self._bq_client, bigquery.Client) and not isinstance(
        self._bq_client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    return self._bq_client

  @property
  def available_event_types(self) -> list[str]:
    """Returns the list of event types with view definitions."""
    return sorted(_EVENT_VIEW_DEFS.keys())

  @property
  def available_cross_event_views(self) -> list[str]:
    """Returns the list of cross-event view keys."""
    return sorted(_CROSS_EVENT_VIEW_DEFS.keys())

  def get_view_name(self, event_type: str) -> str:
    """Returns the prefixed view name for an event type or cross-event key."""
    if event_type in _CROSS_EVENT_VIEW_DEFS:
      suffix = _CROSS_EVENT_VIEW_DEFS[event_type][0]
    else:
      suffix = _EVENT_VIEW_DEFS[event_type][0]
    return f"{self.view_prefix}{suffix}"

  def get_view_sql(self, event_type: str) -> str:
    """Returns the SQL for a single view.

    When ``attributes`` is in ``denied_columns``, per-event views omit
    the ``otel_span_id`` / ``otel_trace_id`` columns.  The SQL of a view
    that reads a denied column is still returned for inspection, but
    ``create_view()`` refuses to run it.

    Args:
        event_type: One of the supported event type strings, or a
            cross-event view key.

    Returns:
        The CREATE OR REPLACE VIEW SQL statement.

    Raises:
        KeyError: If the event_type is not recognized.
    """
    if event_type in _CROSS_EVENT_VIEW_DEFS:
      suffix, query_sql = _CROSS_EVENT_VIEW_DEFS[event_type]
      return _build_cross_event_view_sql(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.table_id,
          view_prefix=self.view_prefix,
          view_name=f"{self.view_prefix}{suffix}",
          query_sql=query_sql,
      )
    if event_type not in _EVENT_VIEW_DEFS:
      raise KeyError(
          f"Unknown event_type '{event_type}'. "
          f"Available: {self.available_event_types}. "
          f"Cross-event views: {self.available_cross_event_views}"
      )
    suffix, extra_columns = _EVENT_VIEW_DEFS[event_type]
    view_name = f"{self.view_prefix}{suffix}"
    return _build_view_sql(
        project=self.project_id,
        dataset=self.dataset_id,
        table=self.table_id,
        event_type=event_type,
        view_name=view_name,
        extra_columns=extra_columns,
        denied_columns=self.denied_columns,
    )

  def _denied_columns_read_by(self, event_type: str) -> list[str]:
    """Returns the sorted denied columns that a view's own SQL reads.

    Checks the registry SQL (per-event ``extra_columns`` or cross-event
    ``query_sql``), not the rendered statement: the OpenTelemetry
    columns are already dropped when ``attributes`` is denied, and
    rendered project, dataset or table names must not count.
    """
    if not self.denied_columns:
      return []
    if event_type in _CROSS_EVENT_VIEW_DEFS:
      sql = _CROSS_EVENT_VIEW_DEFS[event_type][1]
    else:
      sql = _EVENT_VIEW_DEFS[event_type][1]
    return _referenced_columns(sql, self.denied_columns)

  def create_view(self, event_type: str) -> None:
    """Creates (or replaces) one view.

    Args:
        event_type: The event type, or cross-event view key, to create
            a view for.

    Raises:
        KeyError: If the event_type is not recognized.
        ValueError: If the view reads a column in ``denied_columns``.
            No query is issued.
    """
    sql = self.get_view_sql(event_type)
    denied = self._denied_columns_read_by(event_type)
    if denied:
      raise ValueError(
          f"The view for {event_type!r} reads denied column(s) {denied},"
          " so it cannot be created over this events table."
      )
    view_name = self.get_view_name(event_type)
    logger.info(
        "Creating view %s.%s.%s", self.project_id, self.dataset_id, view_name
    )
    job_config = with_sdk_labels(bigquery.QueryJobConfig(), feature="views")
    self.bq_client.query(sql, job_config=job_config).result()
    logger.info("View %s created successfully.", view_name)

  def _view_plan(self) -> list[tuple[str, list[str]]]:
    """Returns ordered view keys and their denied columns without rendering."""
    _check_view_registries()
    return [
        (key, self._denied_columns_read_by(key))
        for key in [*_EVENT_VIEW_DEFS, *_CROSS_EVENT_VIEW_DEFS]
    ]

  def plan_all_views(self) -> list[dict[str, Any]]:
    """Returns the ordered plan for all views without creating a client.

    Per-event views come first in registry order, followed by cross-event
    views in registry order. A non-empty ``denied_columns`` list marks a
    view that ``create_all_views()`` will skip; like the real run, the plan
    does not render its SQL, so its ``sql`` is ``None`` (``get_view_sql()``
    still returns it for inspection). Denied views never get an error. For
    other views, if the name lookup or SQL rendering fails, the failure is
    logged, the entry keeps ``sql`` as ``None`` with the message in ``error``,
    and the remaining views are still planned, as ``create_all_views()`` logs
    the failure and creates the rest. A failed name lookup also leaves ``name``
    and ``target`` as ``None``.

    Returns:
        JSON-friendly plan entries containing the registry key, view name,
        fully-qualified target, rendered SQL (``None`` for a skipped view or
        one whose name lookup or rendering failed), denied columns read and
        the error (``None`` unless the name lookup or rendering failed). The
        name and target are ``None`` only when the view name lookup fails.

    Raises:
        ValueError: If the two view registries collide.
    """
    plan = []
    for key, denied in self._view_plan():
      view_name = None
      target = None
      sql = None
      error = None
      try:
        view_name = self.get_view_name(key)
        target = f"{self.project_id}.{self.dataset_id}.{view_name}"
      except Exception as e:
        if denied:
          logger.debug(
              "Could not look up view name for skipped view %s: %s",
              key,
              e,
              exc_info=True,
          )
        else:
          logger.error(
              "Failed to look up view name for %s: %s", key, e, exc_info=True
          )
          error = str(e) or repr(e)
      if not denied and error is None:
        try:
          sql = self.get_view_sql(key)
        except Exception as e:
          logger.error(
              "Failed to render view for %s: %s", key, e, exc_info=True
          )
          error = str(e) or repr(e)
      plan.append(
          {
              "key": key,
              "name": view_name,
              "target": target,
              "sql": sql,
              "denied_columns": denied,
              "error": error,
          }
      )
    return plan

  def create_all_views(self) -> dict[str, str]:
    """Creates all per-event-type views, then all cross-event views.

    Per-event views go first because cross-event views may read them.
    Views that read a column in ``denied_columns`` are skipped with a
    warning and left out of the result.

    Returns:
        A dict mapping event_type (or cross-event view key) to view
        name for each created view.

    Raises:
        ValueError: If the two view registries collide.
    """
    created = {}
    for key, denied in self._view_plan():
      if denied:
        logger.warning(
            "Skipping view for %s: it reads denied column(s) %s.",
            key,
            denied,
        )
        continue
      try:
        self.create_view(key)
        created[key] = self.get_view_name(key)
      except Exception as e:
        logger.error(
            "Failed to create view for %s: %s",
            key,
            e,
            exc_info=True,
        )
    return created
