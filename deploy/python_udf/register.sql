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

-- BigQuery Python UDF registration for Agent Analytics SDK.
--
-- This file registers Tier 1 (event semantics), Tier 2 (score kernel),
-- and Tier 4 (STRING envelope) UDFs.  Each UDF inlines its
-- kernel body so there are no
-- external dependencies — no pip install, no Cloud Function.
--
-- Prerequisites:
--   - BigQuery Python UDF support enabled (Preview)
--   - A dataset to host the UDFs
--
-- Replace PROJECT and UDF_DATASET with your values.
-- UDFs are region-scoped; create them in each region where your
-- data lives, or use dataset replication for utility datasets.
--
-- To generate this file programmatically:
--   python -c "
--     from bigquery_agent_analytics.udf_sql_templates import generate_all_udfs
--     print(generate_all_udfs('PROJECT', 'UDF_DATASET'))
--   "


-- ------------------------------------------------------------------ --
-- Tier 1: Event Semantics                                              --
-- ------------------------------------------------------------------ --


-- Returns TRUE when the event represents an error.
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_is_error_event`(
  event_type STRING, error_message STRING, status STRING
)
RETURNS BOOL
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_is_error_event',
  runtime_version = 'python-3.11',
  description = """Returns TRUE when the event represents an error."""
)
AS r"""
def bqaa_is_error_event(event_type, error_message, status):
    status_error = isinstance(status, str) and status == "ERROR"
    message_error = (
        error_message is not None
        and str(error_message).strip().lower()
        not in {"", "<na>", "nan", "none", "null", "nat"}
    )
    return (
        (isinstance(event_type, str) and event_type.endswith("_ERROR"))
        or status_error
        or message_error
    )
""";

-- Returns a canonical tool outcome: 'success', 'error', or 'in_progress'.
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_tool_outcome`(
  event_type STRING, status STRING
)
RETURNS STRING
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_tool_outcome',
  runtime_version = 'python-3.11',
  description = """Returns a canonical tool outcome: 'success', 'error', or 'in_progress'."""
)
AS r"""
def bqaa_tool_outcome(event_type, status):
    status_error = isinstance(status, str) and status == "ERROR"
    if event_type == "TOOL_ERROR" or status_error:
        return "error"
    if event_type == "TOOL_COMPLETED":
        return "success"
    return "in_progress"
""";

-- Extracts user-visible response text from a JSON content string.
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_extract_response_text`(
  content_json STRING
)
RETURNS STRING
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_extract_response_text',
  runtime_version = 'python-3.11',
  description = """Extracts user-visible response text from a JSON content string."""
)
AS r"""
import json
import math

def _has_response_value(value):
    if value is None:
        return False
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)

def bqaa_extract_response_text(content_json):
    if not content_json:
        return None
    try:
        content = json.loads(content_json)
    except (json.JSONDecodeError, TypeError):
        return str(content_json) if content_json else None
    if isinstance(content, float) and not math.isfinite(content):
        return content_json
    if not isinstance(content, dict):
        return str(content) if _has_response_value(content) else None
    for key in ("response", "text_summary", "text", "raw"):
        value = content.get(key)
        if _has_response_value(value):
            return value
    return None
""";

-- Normalize event_type to a high-level category (llm, tool, tool_error, user, agent, compaction, workflow, other).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_normalize_event_label`(
  event_type STRING
)
RETURNS STRING
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_normalize_event_label',
  runtime_version = 'python-3.11',
  description = """Normalize event_type to a high-level category (llm, tool, tool_error, user, agent, compaction, workflow, other)."""
)
AS r"""
_EVENT_LABEL_MAP = {
    "LLM_REQUEST": "llm",
    "LLM_RESPONSE": "llm",
    "TOOL_STARTING": "tool",
    "TOOL_COMPLETED": "tool",
    "TOOL_ERROR": "tool_error",
    "TOOL_PAUSED": "tool",
    "USER_MESSAGE_RECEIVED": "user",
    "AGENT_COMPLETED": "agent",
    "AGENT_TRANSFER": "agent",
    "AGENT_STATE_CHECKPOINT": "agent",
    "EVENT_COMPACTION": "compaction",
    "WORKFLOW_NODE_STARTING": "workflow",
    "WORKFLOW_NODE_COMPLETED": "workflow",
}

def bqaa_normalize_event_label(event_type):
    return _EVENT_LABEL_MAP.get(event_type, "other")
""";

-- Score average latency against a threshold (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_latency`(
  avg_latency_ms FLOAT64, threshold_ms FLOAT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_latency',
  runtime_version = 'python-3.11',
  description = """Score average latency against a threshold (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_latency(avg_latency_ms, threshold_ms):
    if avg_latency_ms is None:
        return 1.0
    if not math.isfinite(avg_latency_ms):
        return 0.0
    if avg_latency_ms <= 0:
        return 1.0
    if (
        threshold_ms is None
        or not math.isfinite(threshold_ms)
        or threshold_ms <= 0
        or avg_latency_ms >= threshold_ms
    ):
        return 0.0
    return 1.0 - (avg_latency_ms / threshold_ms)
""";

-- Score tool error rate against a threshold (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_error_rate`(
  tool_calls INT64, tool_errors INT64, max_error_rate FLOAT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_error_rate',
  runtime_version = 'python-3.11',
  description = """Score tool error rate against a threshold (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_error_rate(tool_calls, tool_errors, max_error_rate):
    if tool_calls is None or tool_errors is None:
        return 1.0
    if not math.isfinite(tool_calls) or not math.isfinite(tool_errors):
        return 0.0
    if tool_calls <= 0 or tool_errors <= 0:
        return 1.0
    if (
        max_error_rate is None
        or not math.isfinite(max_error_rate)
        or max_error_rate <= 0
    ):
        return 0.0
    rate = tool_errors / tool_calls
    if not math.isfinite(rate) or rate >= max_error_rate:
        return 0.0
    return 1.0 - (rate / max_error_rate)
""";

-- Score turn count against a maximum (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_turn_count`(
  turn_count INT64, max_turns INT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_turn_count',
  runtime_version = 'python-3.11',
  description = """Score turn count against a maximum (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_turn_count(turn_count, max_turns):
    if turn_count is None:
        return 1.0
    if not math.isfinite(turn_count):
        return 0.0
    if turn_count <= 0:
        return 1.0
    if (
        max_turns is None
        or not math.isfinite(max_turns)
        or max_turns <= 0
        or turn_count >= max_turns
    ):
        return 0.0
    return 1.0 - (turn_count / max_turns)
""";

-- Score total token usage against a maximum (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_token_efficiency`(
  total_tokens INT64, max_tokens INT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_token_efficiency',
  runtime_version = 'python-3.11',
  description = """Score total token usage against a maximum (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_token_efficiency(total_tokens, max_tokens):
    if total_tokens is None:
        return 1.0
    if not math.isfinite(total_tokens):
        return 0.0
    if total_tokens <= 0:
        return 1.0
    if (
        max_tokens is None
        or not math.isfinite(max_tokens)
        or max_tokens <= 0
        or total_tokens >= max_tokens
    ):
        return 0.0
    return 1.0 - (total_tokens / max_tokens)
""";

-- Score average time-to-first-token against a threshold (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_ttft`(
  avg_ttft_ms FLOAT64, threshold_ms FLOAT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_ttft',
  runtime_version = 'python-3.11',
  description = """Score average time-to-first-token against a threshold (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_ttft(avg_ttft_ms, threshold_ms):
    if avg_ttft_ms is None:
        return 1.0
    if not math.isfinite(avg_ttft_ms):
        return 0.0
    if avg_ttft_ms <= 0:
        return 1.0
    if (
        threshold_ms is None
        or not math.isfinite(threshold_ms)
        or threshold_ms <= 0
        or avg_ttft_ms >= threshold_ms
    ):
        return 0.0
    return 1.0 - (avg_ttft_ms / threshold_ms)
""";

-- Score estimated session cost against a maximum (0.0-1.0).
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_score_cost`(
  input_tokens INT64, output_tokens INT64, max_cost_usd FLOAT64, input_cost_per_1k FLOAT64, output_cost_per_1k FLOAT64
)
RETURNS FLOAT64
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_score_cost',
  runtime_version = 'python-3.11',
  description = """Score estimated session cost against a maximum (0.0-1.0)."""
)
AS r"""
import math

def bqaa_score_cost(input_tokens, output_tokens, max_cost_usd,
                    input_cost_per_1k, output_cost_per_1k):
    inp = 0 if input_tokens is None else input_tokens
    out = 0 if output_tokens is None else output_tokens
    if not (math.isfinite(inp) and math.isfinite(out)):
        return 0.0
    if (input_cost_per_1k is None and inp > 0) or (
        output_cost_per_1k is None and out > 0
    ):
        return 0.0
    ic = 0.0 if input_cost_per_1k is None else input_cost_per_1k
    oc = 0.0 if output_cost_per_1k is None else output_cost_per_1k
    if not (math.isfinite(ic) and math.isfinite(oc)):
        return 0.0
    cost = (inp / 1000) * ic + (out / 1000) * oc
    if not math.isfinite(cost):
        return 0.0
    if cost <= 0:
        return 1.0
    if (
        max_cost_usd is None
        or not math.isfinite(max_cost_usd)
        or max_cost_usd <= 0
        or cost >= max_cost_usd
    ):
        return 0.0
    return 1.0 - (cost / max_cost_usd)
""";

-- Compute all six scores and return a JSON STRING summary.
CREATE OR REPLACE FUNCTION `PROJECT.UDF_DATASET.bqaa_eval_summary_json`(
  avg_latency_ms FLOAT64, tool_calls INT64, tool_errors INT64, turn_count INT64, total_tokens INT64, avg_ttft_ms FLOAT64, input_tokens INT64, output_tokens INT64, threshold_ms FLOAT64, max_error_rate FLOAT64, max_turns INT64, max_tokens INT64, ttft_threshold_ms FLOAT64, max_cost_usd FLOAT64, input_cost_per_1k FLOAT64, output_cost_per_1k FLOAT64
)
RETURNS STRING
LANGUAGE python
OPTIONS (
  entry_point = 'bqaa_eval_summary_json',
  runtime_version = 'python-3.11',
  description = """Compute all six scores and return a JSON STRING summary."""
)
AS r"""
import json
import math

def _score_latency(avg, thresh):
    if avg is None:
        return 1.0
    if not math.isfinite(avg):
        return 0.0
    if avg <= 0:
        return 1.0
    if (
        thresh is None
        or not math.isfinite(thresh)
        or thresh <= 0
        or avg >= thresh
    ):
        return 0.0
    return 1.0 - (avg / thresh)

def _score_error_rate(calls, errors, max_rate):
    if calls is None or errors is None:
        return 1.0
    if not math.isfinite(calls) or not math.isfinite(errors):
        return 0.0
    if calls <= 0 or errors <= 0:
        return 1.0
    if (
        max_rate is None
        or not math.isfinite(max_rate)
        or max_rate <= 0
    ):
        return 0.0
    rate = errors / calls
    if not math.isfinite(rate) or rate >= max_rate:
        return 0.0
    return 1.0 - (rate / max_rate)

def _score_turn_count(turns, max_t):
    if turns is None:
        return 1.0
    if not math.isfinite(turns):
        return 0.0
    if turns <= 0:
        return 1.0
    if (
        max_t is None
        or not math.isfinite(max_t)
        or max_t <= 0
        or turns >= max_t
    ):
        return 0.0
    return 1.0 - (turns / max_t)

def _score_token_efficiency(tokens, max_t):
    if tokens is None:
        return 1.0
    if not math.isfinite(tokens):
        return 0.0
    if tokens <= 0:
        return 1.0
    if (
        max_t is None
        or not math.isfinite(max_t)
        or max_t <= 0
        or tokens >= max_t
    ):
        return 0.0
    return 1.0 - (tokens / max_t)

def _score_ttft(avg, thresh):
    if avg is None:
        return 1.0
    if not math.isfinite(avg):
        return 0.0
    if avg <= 0:
        return 1.0
    if (
        thresh is None
        or not math.isfinite(thresh)
        or thresh <= 0
        or avg >= thresh
    ):
        return 0.0
    return 1.0 - (avg / thresh)

def _score_cost(inp, out, max_c, ic, oc):
    inp = 0 if inp is None else inp
    out = 0 if out is None else out
    if not (math.isfinite(inp) and math.isfinite(out)):
        return 0.0
    if (ic is None and inp > 0) or (oc is None and out > 0):
        return 0.0
    ic = 0.0 if ic is None else ic
    oc = 0.0 if oc is None else oc
    if not (math.isfinite(ic) and math.isfinite(oc)):
        return 0.0
    cost = (inp / 1000) * ic + (out / 1000) * oc
    if not math.isfinite(cost):
        return 0.0
    if cost <= 0:
        return 1.0
    if (
        max_c is None
        or not math.isfinite(max_c)
        or max_c <= 0
        or cost >= max_c
    ):
        return 0.0
    return 1.0 - (cost / max_c)

def bqaa_eval_summary_json(
        avg_latency_ms, tool_calls, tool_errors,
        turn_count, total_tokens, avg_ttft_ms,
        input_tokens, output_tokens,
        threshold_ms, max_error_rate,
        max_turns, max_tokens, ttft_threshold_ms,
        max_cost_usd, input_cost_per_1k, output_cost_per_1k):
    scores = {
        "latency": _score_latency(avg_latency_ms, threshold_ms),
        "error_rate": _score_error_rate(
            tool_calls, tool_errors, max_error_rate),
        "turn_count": _score_turn_count(turn_count, max_turns),
        "token_efficiency": _score_token_efficiency(
            total_tokens, max_tokens),
        "ttft": _score_ttft(avg_ttft_ms, ttft_threshold_ms),
        "cost": _score_cost(
            input_tokens, output_tokens,
            max_cost_usd, input_cost_per_1k, output_cost_per_1k),
    }
    scores["passed"] = all(v >= 0.5 for v in scores.values())
    return json.dumps(scores, allow_nan=False)
""";
