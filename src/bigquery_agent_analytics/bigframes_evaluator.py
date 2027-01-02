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

"""BigFrames-based evaluation for BigQuery Agent Analytics.

Provides a Pythonic DataFrame API for evaluating agent traces using
BigFrames (``bigframes.pandas``) and BigQuery's ``AI.GENERATE``
operator.  This is useful in notebook environments where users
prefer working with DataFrames over raw SQL.

Example usage::

    from bigquery_agent_analytics import (
        BigFramesEvaluator,
    )

    evaluator = BigFramesEvaluator(
        project_id="my-project",
        dataset_id="analytics",
        table_id="agent_events",
    )

    scores_df = evaluator.evaluate_sessions(max_sessions=50)
    print(scores_df[["session_id", "score", "justification"]])

Requires the optional ``bigframes`` dependency::

    pip install bigframes
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
from typing import Any, Optional

from google.api_core.exceptions import BadRequest

from ._defaults import DEFAULT_ENDPOINT
from ._defaults import resolve_ai_generate_endpoint
from .client import _CheckedProjectAndDataset
from .client import _CheckedTableId
from .evaluators import _escape_sql_quoted
from .evaluators import _is_missing_attributes_error
from .evaluators import _judge_cut_sql
from .evaluators import _JUDGE_EVENT_TEXT_NO_ATTRIBUTES_SQL
from .evaluators import _JUDGE_EVENT_TEXT_SQL
from .evaluators import _JUDGE_MAX_TRACE_CHARS
from .evaluators import _whole_int

_JUDGE_PROMPT = (
    "You are evaluating an AI agent session. "
    "Score the session on a scale of 1 to 10 for overall "
    "quality, considering task completion, efficiency, and "
    "correctness.\\n"
    "Session trace:\\n"
)

_FACET_PROMPT = (
    "Analyze this agent conversation transcript and extract "
    "structured facets.\\n\\nTranscript:\\n"
)


def _copy_model_params(value: Any) -> Any:
  """Copies model parameters while normalizing nested mappings."""
  if isinstance(value, Mapping):
    return {key: _copy_model_params(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_copy_model_params(item) for item in value]
  if isinstance(value, tuple):
    return tuple(_copy_model_params(item) for item in value)
  return copy.deepcopy(value)


def _snapshot_option(value: Any) -> Any:
  """Returns a comparison snapshot for a potentially mutable option."""
  if isinstance(value, Mapping):
    return dict(value)
  if isinstance(value, (list, tuple)):
    return tuple(
        tuple(item) if isinstance(item, list) else item for item in value
    )
  return value


def _resolve_endpoint_for_dataframe(
    project_id: str,
    endpoint: str,
    dataframe: Any,
    bpd: Any,
    location: Optional[str] = None,
) -> str:
  """Resolves an endpoint using the DataFrame's effective BQ location."""
  if not isinstance(location, str) or not location.strip():
    bqclient = getattr(dataframe, "bqclient", None)
    location = getattr(bqclient, "location", None)
  if not isinstance(location, str) or not location.strip():
    options = getattr(bpd, "options", None)
    bigquery_options = getattr(options, "bigquery", None)
    location = getattr(bigquery_options, "location", None)
  if not isinstance(location, str) or not location.strip():
    location = None
  else:
    location = location.strip()
  return resolve_ai_generate_endpoint(project_id, endpoint, location)


class BigFramesEvaluator(_CheckedProjectAndDataset, _CheckedTableId):
  """Evaluate agent sessions using BigFrames + AI.GENERATE.

  In ``asia-south1``, short Gemini 3 and later names use the global
  publisher URL.

  Wraps ``bigframes.pandas.read_gbq`` for data loading and
  ``bigframes.bigquery.ai.generate`` for LLM evaluation with
  typed ``output_schema``.

  Args:
      project_id: Google Cloud project ID.
      dataset_id: BigQuery dataset ID.
      table_id: Events table name.
      endpoint: AI.GENERATE endpoint (default
          ``gemini-3.8-flash``).
      connection_id: Optional BigQuery connection resource ID.
      model_params: Optional mapping of AI.GENERATE model parameters.
      location: Optional BigQuery processing location.  When set, reads use a
          dedicated BigFrames session that preserves the caller's other
          ``bpd.options.bigquery`` settings.  Frames read through that
          dedicated session cannot be combined or merged with frames from the
          default BigFrames session, even when both use the same location.
          Changing ``location`` or a forwarded option replaces the dedicated
          session, so frames created before and after a rebuild also cannot be
          combined or merged.
  """

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      table_id: str = "agent_events",
      endpoint: Optional[str] = None,
      connection_id: Optional[str] = None,
      model_params: Optional[Mapping[str, Any]] = None,
      location: Optional[str] = None,
  ) -> None:
    if model_params is not None and not isinstance(model_params, Mapping):
      raise TypeError("model_params must be a mapping or None")
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.table_id = table_id
    self.endpoint = endpoint or DEFAULT_ENDPOINT
    self.connection_id = (connection_id or "").strip() or None
    self.model_params = _copy_model_params(model_params)
    self._session = None
    self._session_location = None
    self._session_forwarded_options = None
    self.location = location

  @property
  def location(self) -> Optional[str]:
    """The normalized BigQuery processing location."""
    return self._location

  @location.setter
  def location(self, value: Optional[str]) -> None:
    if value is not None and not isinstance(value, str):
      raise TypeError("location must be a string or None")
    self._location = (value or "").strip() or None

  def _read_gbq(self, query: str, bigframes: Any, bpd: Any):
    """Reads a query without changing the caller's global BigFrames options."""
    if self.location is None:
      return bpd.read_gbq(query)

    caller_options = bpd.options.bigquery
    forwarded_options = dict(
        credentials=caller_options.credentials,
        project=caller_options.project,
        bq_connection=caller_options.bq_connection,
        use_regional_endpoints=caller_options.use_regional_endpoints,
        application_name=caller_options.application_name,
        kms_key_name=caller_options.kms_key_name,
        skip_bq_connection_check=caller_options.skip_bq_connection_check,
        ordering_mode=caller_options.ordering_mode,
        client_endpoints_override=caller_options.client_endpoints_override,
        requests_transport_adapters=(
            caller_options.requests_transport_adapters
        ),
        enable_polars_execution=caller_options.enable_polars_execution,
    )
    if hasattr(caller_options, "allow_large_results"):
      forwarded_options["allow_large_results"] = (
          caller_options.allow_large_results
      )

    forwarded_snapshot = dict(forwarded_options)
    for name in (
        "client_endpoints_override",
        "requests_transport_adapters",
    ):
      forwarded_snapshot[name] = _snapshot_option(forwarded_options[name])

    if (
        self._session is None
        or self._session_location != self.location
        or self._session_forwarded_options != forwarded_snapshot
    ):
      options_values = dict(forwarded_options)
      client_endpoints_override = options_values["client_endpoints_override"]
      if isinstance(client_endpoints_override, Mapping):
        options_values["client_endpoints_override"] = dict(
            client_endpoints_override
        )
      requests_transport_adapters = options_values[
          "requests_transport_adapters"
      ]
      if isinstance(requests_transport_adapters, list):
        options_values["requests_transport_adapters"] = tuple(
            requests_transport_adapters
        )
      options = bigframes.BigQueryOptions(
          **options_values,
          location=self.location,
      )
      self._session = bigframes.Session(context=options)
      self._session_location = self.location
      self._session_forwarded_options = forwarded_snapshot
    return self._session.read_gbq(query)

  def _read_transcripts(self, query: str, bigframes: Any, bpd: Any):
    """Reads a transcript query, also if the table has no ``attributes``.

    The ADK plugin leaves that column out of a table that it creates with
    ``payload_column_denylist=["attributes"]``.
    """
    try:
      return self._read_gbq(query, bigframes, bpd)
    except BadRequest as e:
      if not _is_missing_attributes_error(e):
        raise
    query = query.replace(
        _JUDGE_EVENT_TEXT_SQL, _JUDGE_EVENT_TEXT_NO_ATTRIBUTES_SQL
    )
    return self._read_gbq(query, bigframes, bpd)

  def evaluate_sessions(
      self,
      max_sessions: int = 50,
      judge_prompt: Optional[str] = None,
      days: Optional[int] = None,
  ):
    """Evaluates sessions and returns a DataFrame with scores.

    The model reads the same transcript lines as ``LLMAsJudge``: messages,
    replies, errors, and each tool call's arguments and result.

    Reads traces via ``bigframes.pandas.read_gbq``, constructs
    prompts, and calls ``bigframes.bigquery.ai.generate`` with
    ``output_schema`` for typed ``score`` and ``justification``
    columns.  A two-column frame holding ``session_id`` and the
    generated struct is materialized via ``.cache()`` (creating a
    temporary BigQuery table) before ``.struct.explode()`` so
    ``AI.GENERATE`` runs once per session rather than once per
    projected column.

    Args:
        max_sessions: Maximum sessions to evaluate.
        judge_prompt: Custom judge prompt prefix.  Defaults to
            a built-in quality evaluation prompt.
        days: Optional positive integer lookback in days.  Only events in that
            recent window are included.

    Returns:
        A ``bigframes.dataframe.DataFrame`` with columns
        ``session_id``, ``score``, ``justification``, and ``status``.
    """
    import bigframes
    import bigframes.bigquery as bbq
    import bigframes.pandas as bpd

    max_sessions = _whole_int(max_sessions, "max_sessions")
    if max_sessions < 1:
      raise ValueError("max_sessions must be a positive integer")
    if days is not None:
      days = _whole_int(days, "days")
      if days < 1:
        raise ValueError("days must be a positive integer")

    prompt_prefix = judge_prompt or _JUDGE_PROMPT
    where = ""
    if days is not None:
      where = (
          "WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), "
          f"INTERVAL {days} DAY) "
      )

    query = (
        "WITH full_traces AS ("
        "SELECT session_id, STRING_AGG("
        f"CONCAT(event_type, ': ', {_JUDGE_EVENT_TEXT_SQL}), "
        "'\\n' ORDER BY timestamp) AS trace_text, "
        "MAX(timestamp) AS last_timestamp "
        f"FROM `{self.project_id}.{self.dataset_id}"
        f".{self.table_id}` "
        f"{where}"
        "GROUP BY session_id "
        "HAVING LENGTH(trace_text) > 10) "
        "SELECT session_id, "
        f"{_judge_cut_sql('trace_text', _JUDGE_MAX_TRACE_CHARS)} AS trace_text "
        "FROM full_traces "
        "ORDER BY last_timestamp DESC, session_id "
        f"LIMIT {max_sessions}"
    )

    df = self._read_transcripts(query, bigframes, bpd)
    endpoint = _resolve_endpoint_for_dataframe(
        self.project_id, self.endpoint, df, bpd, self.location
    )
    df["prompt"] = prompt_prefix + df["trace_text"]

    df["_gen"] = bbq.ai.generate(
        df["prompt"],
        endpoint=endpoint,
        connection_id=self.connection_id,
        model_params=_copy_model_params(self.model_params),
        output_schema={
            "score": "INT64",
            "justification": "STRING",
        },
    )

    cached = df[["session_id", "_gen"]].cache()
    exploded = cached["_gen"].struct.explode()
    exploded["session_id"] = cached["session_id"]
    return exploded[["session_id", "score", "justification", "status"]]

  def extract_facets(
      self,
      session_ids: Optional[Iterable[str]] = None,
      max_sessions: int = 50,
      days: Optional[int] = None,
  ):
    """Extracts structured facets for sessions.

    The model reads the transcript lines of ``evaluate_sessions``, each with
    the name of its agent.

    Uses ``output_schema`` with AI.GENERATE to produce typed
    facet columns directly in the returned DataFrame.  A
    two-column frame holding ``session_id`` and the generated
    struct is materialized via ``.cache()`` (creating a temporary
    BigQuery table) before ``.struct.explode()`` so ``AI.GENERATE``
    runs once per session rather than once per facet column.

    Args:
        session_ids: Optional iterable of session IDs.  If ``None``, the most
            recent *max_sessions* are used.  An empty iterable selects no
            sessions.
        max_sessions: Maximum sessions when *session_ids* is
            ``None``.
        days: Optional positive integer lookback in days.  Only events in that
            recent window are included.

    Returns:
        A ``bigframes.dataframe.DataFrame`` with columns
        ``session_id``, ``goal_categories``, ``outcome``,
        ``satisfaction``, ``friction_types``, ``session_type``,
        ``agent_effectiveness``, ``primary_success``,
        ``key_topics``, ``summary``, and ``status``.
    """
    import bigframes
    import bigframes.bigquery as bbq
    import bigframes.pandas as bpd

    if session_ids is None:
      max_sessions = _whole_int(max_sessions, "max_sessions")
      if max_sessions < 1:
        raise ValueError("max_sessions must be a positive integer")
    if days is not None:
      days = _whole_int(days, "days")
      if days < 1:
        raise ValueError("days must be a positive integer")

    conditions = []
    if session_ids is not None:
      if isinstance(session_ids, (str, bytes, bytearray)):
        raise ValueError("session_ids must be a non-string iterable of strings")
      session_ids = list(session_ids)
      if not session_ids:
        conditions.append("FALSE")
      else:
        if not all(isinstance(sid, str) for sid in session_ids):
          raise ValueError("session_ids must contain only strings")
        ids_str = ", ".join(
            f"'{_escape_sql_quoted(sid)}'" for sid in session_ids
        )
        conditions.append(f"session_id IN ({ids_str})")
    if days is not None:
      conditions.append(
          "timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), "
          f"INTERVAL {days} DAY)"
      )
    where = " AND ".join(conditions) or "TRUE"

    query = (
        "WITH full_traces AS ("
        "SELECT session_id, STRING_AGG("
        "CONCAT(event_type, "
        "COALESCE(CONCAT(' [', agent, ']'), ''), "
        f"': ', {_JUDGE_EVENT_TEXT_SQL}), "
        "'\\n' ORDER BY timestamp) AS transcript, "
        "MAX(timestamp) AS last_timestamp "
        f"FROM `{self.project_id}.{self.dataset_id}"
        f".{self.table_id}` "
        f"WHERE {where} "
        "GROUP BY session_id) "
        "SELECT session_id, "
        f"{_judge_cut_sql('transcript', _JUDGE_MAX_TRACE_CHARS)} AS transcript "
        "FROM full_traces "
        "ORDER BY last_timestamp DESC, session_id "
    )
    if session_ids is None:
      query += f"LIMIT {max_sessions}"

    df = self._read_transcripts(query, bigframes, bpd)
    endpoint = _resolve_endpoint_for_dataframe(
        self.project_id, self.endpoint, df, bpd, self.location
    )
    df["prompt"] = _FACET_PROMPT + df["transcript"]

    facet_schema = {
        "goal_categories": "ARRAY<STRING>",
        "outcome": "STRING",
        "satisfaction": "STRING",
        "friction_types": "ARRAY<STRING>",
        "session_type": "STRING",
        "agent_effectiveness": "INT64",
        "primary_success": "BOOL",
        "key_topics": "ARRAY<STRING>",
        "summary": "STRING",
    }
    df["_gen"] = bbq.ai.generate(
        df["prompt"],
        endpoint=endpoint,
        connection_id=self.connection_id,
        model_params=_copy_model_params(self.model_params),
        output_schema=facet_schema,
    )

    cached = df[["session_id", "_gen"]].cache()
    exploded = cached["_gen"].struct.explode()
    exploded["session_id"] = cached["session_id"]
    return exploded[["session_id", *facet_schema, "status"]]
