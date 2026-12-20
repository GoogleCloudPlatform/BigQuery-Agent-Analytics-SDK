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

"""SQL template generation for BigQuery Python UDFs.

Generates ``CREATE OR REPLACE FUNCTION`` DDL for registering SDK
analytical kernels as BigQuery Python UDFs.  Each UDF inlines the
kernel body from :mod:`udf_kernels` so that the deployed function
has zero runtime dependencies — no ``pip install`` required.

Usage::

    from bigquery_agent_analytics.udf_sql_templates import (
        generate_all_udfs,
        generate_udf,
    )

    # All UDFs for a dataset
    sql = generate_all_udfs("my-project", "analytics")

    # Single UDF
    sql = generate_udf("bqaa_score_latency", "my-project", "analytics")
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import textwrap
from typing import Any

_DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_PROJECT_ID_PATTERN = re.compile(
    rf"(?:{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*:)?[a-z](?:[a-z0-9-]*[a-z0-9])?"
)
_DATASET_ID_PATTERN = re.compile(r"[A-Za-z0-9_]+")
_PROJECT_PLACEHOLDER = "PROJECT"


def _validate_project_id(project: Any) -> None:
  """Raises ``ValueError`` unless *project* is a valid GCP project ID or placeholder."""
  if not isinstance(project, str) or (
      project != _PROJECT_PLACEHOLDER
      and not _PROJECT_ID_PATTERN.fullmatch(project)
  ):
    raise ValueError(
        "project must be a valid Google Cloud project ID (e.g. 'my-project'"
        " or 'example.com:my-project') or the 'PROJECT' placeholder;"
        f" got {project!r}"
    )


def _validate_dataset_id(dataset: Any) -> None:
  """Raises ``ValueError`` unless *dataset* is a valid BigQuery dataset ID."""
  if not isinstance(dataset, str) or not _DATASET_ID_PATTERN.fullmatch(dataset):
    raise ValueError(
        "dataset must be a valid BigQuery dataset ID using only ASCII"
        f" letters, digits, or '_'; got {dataset!r}"
    )


@dataclass(frozen=True)
class _UdfSpec:
  """Specification for a single Python UDF."""

  name: str
  params: str
  return_type: str
  body: str
  description: str


# ------------------------------------------------------------------ #
# Tier 1: Event Semantics UDFs                                        #
# ------------------------------------------------------------------ #

_IS_ERROR_EVENT = _UdfSpec(
    name="bqaa_is_error_event",
    params="event_type STRING, error_message STRING, status STRING",
    return_type="BOOL",
    description="Returns TRUE when the event represents an error.",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_TOOL_OUTCOME = _UdfSpec(
    name="bqaa_tool_outcome",
    params="event_type STRING, status STRING",
    return_type="STRING",
    description=(
        "Returns a canonical tool outcome: "
        "'success', 'error', or 'in_progress'."
    ),
    body=textwrap.dedent(
        """\
        def bqaa_tool_outcome(event_type, status):
            status_error = isinstance(status, str) and status == "ERROR"
            if event_type == "TOOL_ERROR" or status_error:
                return "error"
            if event_type == "TOOL_COMPLETED":
                return "success"
            return "in_progress"
    """
    ),
)

_EXTRACT_RESPONSE_TEXT = _UdfSpec(
    name="bqaa_extract_response_text",
    params="content_json STRING",
    return_type="STRING",
    description=(
        "Extracts user-visible response text from a JSON content string."
    ),
    body=textwrap.dedent(
        """\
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
    """
    ),
)

# ------------------------------------------------------------------ #
# Tier 2: Score Kernel UDFs                                            #
# ------------------------------------------------------------------ #

_SCORE_LATENCY = _UdfSpec(
    name="bqaa_score_latency",
    params="avg_latency_ms FLOAT64, threshold_ms FLOAT64",
    return_type="FLOAT64",
    description="Score average latency against a threshold (0.0-1.0).",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_SCORE_ERROR_RATE = _UdfSpec(
    name="bqaa_score_error_rate",
    params="tool_calls INT64, tool_errors INT64, max_error_rate FLOAT64",
    return_type="FLOAT64",
    description="Score tool error rate against a threshold (0.0-1.0).",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_SCORE_TURN_COUNT = _UdfSpec(
    name="bqaa_score_turn_count",
    params="turn_count INT64, max_turns INT64",
    return_type="FLOAT64",
    description="Score turn count against a maximum (0.0-1.0).",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_SCORE_TOKEN_EFFICIENCY = _UdfSpec(
    name="bqaa_score_token_efficiency",
    params="total_tokens INT64, max_tokens INT64",
    return_type="FLOAT64",
    description="Score total token usage against a maximum (0.0-1.0).",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_SCORE_TTFT = _UdfSpec(
    name="bqaa_score_ttft",
    params="avg_ttft_ms FLOAT64, threshold_ms FLOAT64",
    return_type="FLOAT64",
    description=(
        "Score average time-to-first-token against a threshold (0.0-1.0)."
    ),
    body=textwrap.dedent(
        """\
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
    """
    ),
)

_SCORE_COST = _UdfSpec(
    name="bqaa_score_cost",
    params=(
        "input_tokens INT64, output_tokens INT64,"
        " max_cost_usd FLOAT64,"
        " input_cost_per_1k FLOAT64, output_cost_per_1k FLOAT64"
    ),
    return_type="FLOAT64",
    description="Score estimated session cost against a maximum (0.0-1.0).",
    body=textwrap.dedent(
        """\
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
    """
    ),
)

# ------------------------------------------------------------------ #
# Tier 1b: Event Label Normalization                                   #
# ------------------------------------------------------------------ #

_NORMALIZE_EVENT_LABEL = _UdfSpec(
    name="bqaa_normalize_event_label",
    params="event_type STRING",
    return_type="STRING",
    description=(
        "Normalize event_type to a high-level category "
        "(llm, tool, tool_error, user, agent, compaction, workflow, other)."
    ),
    body=textwrap.dedent(
        """\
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
    """
    ),
)

# ------------------------------------------------------------------ #
# Tier 4: STRING Envelope UDFs                                         #
# ------------------------------------------------------------------ #

_EVAL_SUMMARY_JSON = _UdfSpec(
    name="bqaa_eval_summary_json",
    params=(
        "avg_latency_ms FLOAT64,"
        " tool_calls INT64, tool_errors INT64,"
        " turn_count INT64, total_tokens INT64,"
        " avg_ttft_ms FLOAT64,"
        " input_tokens INT64, output_tokens INT64,"
        " threshold_ms FLOAT64,"
        " max_error_rate FLOAT64,"
        " max_turns INT64, max_tokens INT64,"
        " ttft_threshold_ms FLOAT64,"
        " max_cost_usd FLOAT64,"
        " input_cost_per_1k FLOAT64,"
        " output_cost_per_1k FLOAT64"
    ),
    return_type="STRING",
    description=("Compute all six scores and return a JSON STRING summary."),
    body=textwrap.dedent(
        """\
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
    """
    ),
)

# ------------------------------------------------------------------ #
# Registry                                                             #
# ------------------------------------------------------------------ #

ALL_UDFS: list[_UdfSpec] = [
    # Tier 1: event semantics
    _IS_ERROR_EVENT,
    _TOOL_OUTCOME,
    _EXTRACT_RESPONSE_TEXT,
    _NORMALIZE_EVENT_LABEL,
    # Tier 2: score kernels
    _SCORE_LATENCY,
    _SCORE_ERROR_RATE,
    _SCORE_TURN_COUNT,
    _SCORE_TOKEN_EFFICIENCY,
    _SCORE_TTFT,
    _SCORE_COST,
    # Tier 4: STRING envelope
    _EVAL_SUMMARY_JSON,
]

UDF_NAMES: list[str] = [u.name for u in ALL_UDFS]


def _render_udf(
    spec: _UdfSpec,
    project: str,
    dataset: str,
) -> str:
  """Render CREATE OR REPLACE FUNCTION DDL for a single UDF."""
  _validate_project_id(project)
  _validate_dataset_id(dataset)
  body = spec.body.rstrip()
  return (
      f"-- {spec.description}\n"
      f"CREATE OR REPLACE FUNCTION"
      f" `{project}.{dataset}.{spec.name}`(\n"
      f"  {spec.params}\n"
      f")\n"
      f"RETURNS {spec.return_type}\n"
      f"LANGUAGE python\n"
      f"OPTIONS (\n"
      f"  entry_point = '{spec.name}',\n"
      f"  runtime_version = 'python-3.11',\n"
      f'  description = """{spec.description}"""\n'
      f")\n"
      f'AS r"""\n'
      f"{body}\n"
      f'""";'
  )


def generate_udf(
    name: str,
    project: str,
    dataset: str,
) -> str:
  """Generate CREATE FUNCTION DDL for a single UDF by name.

  Args:
      name: UDF name (e.g. ``"bqaa_score_latency"``).
      project: GCP project ID.
      dataset: BigQuery dataset for the UDF.

  Returns:
      SQL DDL string.

  Raises:
      ValueError: If the name is not a known UDF.
  """
  for spec in ALL_UDFS:
    if spec.name == name:
      return _render_udf(spec, project, dataset)
  raise ValueError(f"Unknown UDF: {name!r}. Known UDFs: {UDF_NAMES}")


def generate_all_udfs(
    project: str,
    dataset: str,
    separator: str = "\n\n",
) -> str:
  """Generate CREATE FUNCTION DDL for all UDFs.

  Args:
      project: GCP project ID.
      dataset: BigQuery dataset for the UDFs.
      separator: String between DDL statements.

  Returns:
      Concatenated SQL DDL for all UDFs.
  """
  parts = [_render_udf(spec, project, dataset) for spec in ALL_UDFS]
  return separator.join(parts)


def list_udfs() -> list[dict[str, str]]:
  """Return metadata for all available UDFs.

  Returns:
      List of dicts with ``name``, ``params``, ``return_type``,
      and ``description`` keys.
  """
  return [
      {
          "name": spec.name,
          "params": spec.params,
          "return_type": spec.return_type,
          "description": spec.description,
      }
      for spec in ALL_UDFS
  ]
