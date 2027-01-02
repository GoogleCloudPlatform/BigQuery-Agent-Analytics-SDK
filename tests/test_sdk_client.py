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

"""Tests for the SDK Client class."""

import asyncio
from datetime import datetime
from datetime import timezone
import json
import logging
import re
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from google.api_core import exceptions as gcp_exceptions
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
import pytest

from bigquery_agent_analytics import make_bq_client
from bigquery_agent_analytics.categorical_evaluator import _resolved_selector_key
from bigquery_agent_analytics.categorical_evaluator import CATEGORICAL_RESULTS_MIGRATIONS
from bigquery_agent_analytics.categorical_evaluator import CategoricalContextSource
from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationConfig
from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricCategory
from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricDefinition
from bigquery_agent_analytics.categorical_evaluator import resolve_ai_generate_endpoint
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.client import EventsTableNotFoundError
from bigquery_agent_analytics.evaluators import EvaluationReport
from bigquery_agent_analytics.evaluators import LLMAsJudge
from bigquery_agent_analytics.evaluators import SystemEvaluator
from bigquery_agent_analytics.failure_judge import BigQueryJudgeBackend
from bigquery_agent_analytics.failure_judge import JudgeRequest
from bigquery_agent_analytics.feedback import AnalysisConfig
from bigquery_agent_analytics.performance_evaluator import PerformanceEvaluator
from bigquery_agent_analytics.trace import AmbiguousSessionError
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceFilter
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope


def _mock_bq_client():
  """Creates a mock BigQuery client."""
  return MagicMock()


def _make_event_rows(n=3, session_id="sess-1"):
  """Creates mock BigQuery result rows for events."""
  ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
  events = [
      {
          "event_type": "USER_MESSAGE_RECEIVED",
          "agent": None,
          "timestamp": ts,
          "session_id": session_id,
          "invocation_id": "inv-1",
          "user_id": "user-1",
          "trace_id": "trace-1",
          "span_id": "s1",
          "parent_span_id": None,
          "content": '{"text_summary": "Hello"}',
          "content_parts": [],
          "attributes": "{}",
          "latency_ms": None,
          "status": "OK",
          "error_message": None,
          "is_truncated": False,
      },
      {
          "event_type": "TOOL_STARTING",
          "agent": "my_agent",
          "timestamp": ts,
          "session_id": session_id,
          "invocation_id": "inv-1",
          "user_id": "user-1",
          "trace_id": "trace-1",
          "span_id": "s2",
          "parent_span_id": "s1",
          "content": '{"tool": "search", "args": {"q": "hi"}}',
          "content_parts": [],
          "attributes": "{}",
          "latency_ms": None,
          "status": "OK",
          "error_message": None,
          "is_truncated": False,
      },
      {
          "event_type": "AGENT_COMPLETED",
          "agent": "my_agent",
          "timestamp": ts,
          "session_id": session_id,
          "invocation_id": "inv-1",
          "user_id": "user-1",
          "trace_id": "trace-1",
          "span_id": "s3",
          "parent_span_id": "s1",
          "content": '{"response": "Hello!"}',
          "content_parts": [],
          "attributes": "{}",
          "latency_ms": '{"total_ms": 250}',
          "status": "OK",
          "error_message": None,
          "is_truncated": False,
      },
  ]
  return events[:n]


def _make_mock_row(data):
  """Creates a mock BQ row that supports dict(row) and row.get()."""
  mock = MagicMock()
  mock.__iter__ = MagicMock(return_value=iter(data.items()))
  mock.get = data.get
  mock.keys = data.keys
  mock.values = data.values
  mock.items = data.items
  # Support dict() conversion
  mock.__getitem__ = lambda self, k: data[k]
  return mock


class TestClientInit:
  """Tests for Client initialization."""

  def test_init_skip_verify(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    assert client.project_id == "proj"
    assert client.dataset_id == "ds"
    assert client.table_id == "events"
    mock_bq.query.assert_not_called()

  def test_init_with_verify(self):
    mock_bq = _mock_bq_client()
    # Mock schema query result
    mock_rows = [
        _make_mock_row(
            {
                "column_name": "timestamp",
                "data_type": "TIMESTAMP",
            }
        ),
        _make_mock_row(
            {
                "column_name": "event_type",
                "data_type": "STRING",
            }
        ),
        _make_mock_row(
            {
                "column_name": "session_id",
                "data_type": "STRING",
            }
        ),
        _make_mock_row(
            {
                "column_name": "content",
                "data_type": "JSON",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=True,
        bq_client=mock_bq,
    )
    mock_bq.query.assert_called_once()


class TestClientGetTrace:
  """Tests for Client.get_trace()."""

  def test_get_trace_success(self):
    mock_bq = _mock_bq_client()
    rows = [_make_mock_row(r) for r in _make_event_rows()]
    mock_job = MagicMock()
    mock_job.result.return_value = rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    trace = client.get_trace("trace-1")

    assert trace.trace_id == "trace-1"
    assert trace.session_id == "sess-1"
    assert len(trace.spans) == 3
    assert trace.user_id == "user-1"

  def test_get_trace_not_found(self):
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with pytest.raises(ValueError, match="No events found"):
      client.get_trace("nonexistent")


class TestClientListTraces:
  """Tests for Client.list_traces()."""

  def test_list_traces_groups_by_session(self):
    mock_bq = _mock_bq_client()
    rows_s1 = [_make_mock_row(r) for r in _make_event_rows(2, "s1")]
    rows_s2 = [_make_mock_row(r) for r in _make_event_rows(2, "s2")]
    mock_job = MagicMock()
    mock_job.result.return_value = rows_s1 + rows_s2
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    traces = client.list_traces()

    assert len(traces) == 2
    session_ids = {t.session_id for t in traces}
    assert "s1" in session_ids
    assert "s2" in session_ids

  def test_list_traces_with_filter(self):
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    filt = TraceFilter(agent_id="my_agent", has_error=True)
    traces = client.list_traces(filter_criteria=filt)

    assert traces == []
    # Verify query was called
    mock_bq.query.assert_called_once()


class TestClientEvaluate:
  """Tests for Client.evaluate()."""

  def test_evaluate_code_evaluator(self):
    mock_bq = _mock_bq_client()
    # Mock session summary results
    summary_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "total_events": 10,
                "tool_calls": 3,
                "tool_errors": 0,
                "llm_calls": 2,
                "avg_latency_ms": 1500.0,
                "max_latency_ms": 3000.0,
                "total_latency_ms": 5000.0,
                "turn_count": 2,
                "has_error": False,
            }
        ),
        _make_mock_row(
            {
                "session_id": "s2",
                "total_events": 20,
                "tool_calls": 5,
                "tool_errors": 3,
                "llm_calls": 4,
                "avg_latency_ms": 8000.0,
                "max_latency_ms": 15000.0,
                "total_latency_ms": 40000.0,
                "turn_count": 6,
                "has_error": True,
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = summary_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    report = client.evaluate(evaluator=evaluator)

    assert isinstance(report, EvaluationReport)
    assert report.total_sessions == 2
    assert report.evaluator_name == "latency_evaluator"
    # s1 should pass (1500ms < 5000ms), s2 should fail
    assert report.passed_sessions >= 1

  def test_evaluate_lists_failed_and_passed_session_scores(self):
    """Issue #576: evaluate() hands back the failed rows, not just a count."""
    mock_bq = _mock_bq_client()
    summary_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "total_events": 10,
                "tool_calls": 3,
                "tool_errors": 0,
                "llm_calls": 2,
                "avg_latency_ms": 1500.0,
                "max_latency_ms": 3000.0,
                "total_latency_ms": 5000.0,
                "turn_count": 2,
                "has_error": False,
            }
        ),
        _make_mock_row(
            {
                "session_id": "s2",
                "total_events": 20,
                "tool_calls": 5,
                "tool_errors": 3,
                "llm_calls": 4,
                "avg_latency_ms": 8000.0,
                "max_latency_ms": 15000.0,
                "total_latency_ms": 40000.0,
                "turn_count": 6,
                "has_error": True,
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = summary_rows
    mock_bq.query.return_value = mock_job
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client.evaluate(
        evaluator=SystemEvaluator.latency(threshold_ms=5000)
    )

    assert [s.session_id for s in report.failed_session_scores] == ["s2"]
    assert [s.session_id for s in report.passed_session_scores] == ["s1"]
    latency = report.failed_session_scores[0].details["metric_latency"]
    assert latency["observed"] == 8000.0
    assert latency["budget"] == 5000
    assert report.failed_sessions == len(report.failed_session_scores) == 1
    assert report.passed_sessions == len(report.passed_session_scores) == 1

  def test_evaluate_invalid_evaluator(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with pytest.raises(TypeError, match="Unsupported"):
      client.evaluate(evaluator="not_an_evaluator")

  def test_evaluate_code_evaluator_stamps_custom_dataset_table(self):
    """Issue #961: report.dataset reflects the evaluated table, not _table_ref."""
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        _make_mock_row(
            {
                "session_id": "s1",
                "avg_latency_ms": 1200.0,
            }
        )
    ]
    mock_bq.query.return_value = mock_job
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client.evaluate(
        dataset="staging_events",
        evaluator=SystemEvaluator.latency(threshold_ms=5000),
    )

    sql = mock_bq.query.call_args[0][0]
    assert "`proj.ds.staging_events`" in sql
    assert report.dataset.startswith("proj.ds.staging_events WHERE ")

  def test_build_report_skips_non_finite_scores_in_aggregate(self):
    """Issue #961: non-finite scores do not poison aggregate_scores."""
    from bigquery_agent_analytics.client import _build_report
    from bigquery_agent_analytics.evaluators import SessionScore

    report = _build_report(
        evaluator_name="test_eval",
        dataset="proj.ds.agent_events WHERE TRUE",
        session_scores=[
            SessionScore(
                session_id="s1",
                scores={"m": 1.0, "only_nan": float("nan")},
                passed=True,
            ),
            SessionScore(
                session_id="s2",
                scores={"m": float("nan")},
                passed=False,
            ),
            SessionScore(
                session_id="s3",
                scores={"m": float("inf")},
                passed=False,
            ),
            SessionScore(
                session_id="s4",
                scores={"m": 0.5},
                passed=True,
            ),
        ],
    )

    assert report.aggregate_scores == {"m": pytest.approx(0.75)}
    assert "only_nan" not in report.aggregate_scores

  @patch("google.genai.Client")
  def test_llm_judge_tries_ai_generate_with_vertex_endpoint_url(
      self, mock_genai
  ):
    mock_bq = _mock_bq_client()
    event_rows = [_make_mock_row(r) for r in _make_event_rows(3, "sess-1")]
    mock_job = MagicMock()
    mock_job.result.return_value = event_rows
    mock_bq.query.side_effect = [
        RuntimeError("AI.GENERATE unavailable"),
        RuntimeError("BQML unavailable"),
        mock_job,
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint=_VERTEX_ENDPOINT_URL,
    )
    mock_response = MagicMock()
    mock_response.text = '{"correctness": 8, "justification": "Good"}'
    mock_genai.return_value.aio.models.generate_content = AsyncMock(
        return_value=mock_response
    )

    from bigquery_agent_analytics.evaluators import LLMAsJudge

    client.evaluate(evaluator=LLMAsJudge.correctness(threshold=0.7))

    first_sql = mock_bq.query.call_args_list[0][0][0]
    assert "AI.GENERATE" in first_sql
    assert _VERTEX_ENDPOINT_URL in first_sql

  @patch("google.genai.Client")
  def test_evaluate_legacy_llm_judge(self, mock_genai):
    mock_bq = _mock_bq_client()

    # Mock trace events query results
    event_rows = [_make_mock_row(r) for r in _make_event_rows(3, "sess-1")]
    mock_job = MagicMock()
    mock_job.result.return_value = event_rows
    mock_bq.query.return_value = mock_job
    mock_bq.query.side_effect = [
        RuntimeError("AI.GENERATE unavailable"),
        RuntimeError("BQML unavailable"),
        mock_job,
    ]

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    # Mock LLM response
    mock_response = MagicMock()
    mock_response.text = '{"correctness": 8, "justification": "Good"}'
    mock_client_instance = MagicMock()
    mock_client_instance.aio.models.generate_content = AsyncMock(
        return_value=mock_response
    )
    mock_genai.return_value = mock_client_instance

    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.7)

    report = client.evaluate(evaluator=evaluator)

    assert isinstance(report, EvaluationReport)
    assert report.total_sessions == 1
    assert report.passed_sessions == 1
    assert report.evaluator_name == "correctness_judge"

    # The legacy route retains BQ tiers before fetching traces for the API.
    assert mock_bq.query.call_count == 3
    sql = mock_bq.query.call_args[0][0]
    assert "FROM `proj.ds.agent_events`" in sql
    assert report.details["execution_mode"] == "api_fallback"
    assert "AI.GENERATE unavailable" in report.details["fallback_reason"]
    assert "BQML unavailable" in report.details["fallback_reason"]


class TestClientEndpointInit:
  """Tests for Client endpoint and connection_id params."""

  def test_default_endpoint(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    assert client.endpoint == "gemini-3.8-flash"
    assert client.connection_id is None

  def test_default_endpoint_resolves_in_global_only_region(self):
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=_mock_bq_client(),
    )
    endpoint = resolve_ai_generate_endpoint(
        "proj", client.endpoint, "asia-south1"
    )
    assert endpoint == (
        "https://aiplatform.googleapis.com/v1/projects/proj/"
        "locations/global/publishers/google/models/gemini-3.8-flash"
    )

  def test_custom_endpoint(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint="gemini-2.5-pro",
    )
    assert client.endpoint == "gemini-2.5-pro"

  def test_custom_connection_id(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        connection_id="us.my-connection",
    )
    assert client.connection_id == "us.my-connection"

  def test_legacy_model_ref(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint="proj.ds.my_model",
    )
    assert client.endpoint == "proj.ds.my_model"
    assert client._is_legacy_model_ref(client.endpoint)


_VERTEX_ENDPOINT_URL = (
    "https://aiplatform.googleapis.com/v1/projects/proj/locations/global"
    "/publishers/google/models/gemini-3.8-flash"
)


class TestIsLegacyModelRef:
  """Tests for Client._is_legacy_model_ref()."""

  def test_endpoint_name(self):
    assert not Client._is_legacy_model_ref("gemini-2.5-flash")

  def test_endpoint_with_one_dot(self):
    assert not Client._is_legacy_model_ref("gemini-2.5-pro")

  def test_legacy_model_two_dots(self):
    assert Client._is_legacy_model_ref("p.d.model_name")

  def test_legacy_model_three_dots(self):
    assert Client._is_legacy_model_ref("a.b.c.d")

  def test_vertex_endpoint_url_is_not_legacy(self):
    # Same rule as feedback._is_legacy_model_ref: the URL's host has
    # dots, but it is an AI.GENERATE endpoint, not a BQML model.
    assert not Client._is_legacy_model_ref(_VERTEX_ENDPOINT_URL)


class TestAIGenerateJudge:
  """Tests for Client._ai_generate_judge()."""

  def test_ai_generate_judge_typed_columns(self):
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "gen_status": "",
                "justification": "Good response",
            }
        ),
        _make_mock_row(
            {
                "session_id": "s2",
                "trace_text": "USER: bye",
                "final_response": "goodbye",
                "score": 3,
                "gen_status": None,
                "justification": "Incomplete",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    from bigquery_agent_analytics.evaluators import _JudgeCriterion
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.5)
    criterion = evaluator._criteria[0]

    report = client._ai_generate_judge(
        evaluator,
        criterion,
        "agent_events_v2",
        "TRUE",
        [],
    )
    assert report.total_sessions == 2
    assert report.session_scores[0].scores["correctness"] == 0.8
    assert report.session_scores[1].scores["correctness"] == 0.3
    assert report.session_scores[0].passed is True
    assert report.session_scores[1].passed is False

  def test_fallback_chain_tries_ai_generate_first(self):
    """Verify _evaluate_llm_judge tries AI.GENERATE first."""
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 7,
                "justification": "OK",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness()
    report = client._evaluate_llm_judge(
        evaluator,
        "agent_events",
        "TRUE",
        [],
    )
    # Should have gotten a result from AI.GENERATE path
    assert report.total_sessions == 1
    # Verify AI.GENERATE query was used (contains endpoint)
    call_args = mock_bq.query.call_args
    query_str = call_args[0][0]
    assert "AI.GENERATE" in query_str

  def test_ai_generate_passes_full_prompt_template(self):
    """AI.GENERATE judge passes the full Python template, not a truncated split.

    Regression guard for the prompt-parity bug — earlier versions
    sent only ``prompt_template.split('{trace_text}')[0]`` to AI.GENERATE,
    silently dropping the per-criterion output-format spec that
    follows the placeholders. This test asserts the BQ query receives
    three parameters (prefix/middle/suffix) and that, concatenated
    with the SQL trace_text/final_response columns, they reproduce
    the exact Python template.
    """
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "justification": "ok",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.5)
    criterion = evaluator._criteria[0]
    client._ai_generate_judge(evaluator, criterion, "agent_events", "TRUE", [])

    # Inspect the QueryJobConfig.query_parameters that landed on the
    # BigQuery client.
    call_kwargs = mock_bq.query.call_args.kwargs
    job_config = call_kwargs["job_config"]
    by_name = {p.name: p.value for p in job_config.query_parameters}
    assert "judge_prompt_prefix" in by_name
    assert "judge_prompt_middle" in by_name
    assert "judge_prompt_suffix" in by_name
    # ``judge_prompt`` (the old single-segment param) must no longer
    # appear — its presence would mean a caller is still on the
    # truncated-split path.
    assert "judge_prompt" not in by_name
    # Concatenation reproduces the full template when the
    # placeholders are filled in.
    reconstructed = (
        by_name["judge_prompt_prefix"]
        + "TRACE_HERE"
        + by_name["judge_prompt_middle"]
        + "RESPONSE_HERE"
        + by_name["judge_prompt_suffix"]
    )
    expected = criterion.prompt_template.format(
        trace_text="TRACE_HERE", final_response="RESPONSE_HERE"
    )
    assert reconstructed == expected
    # The Python template's per-criterion output-format spec must
    # survive the round trip — that's the whole point of the fix.
    assert "JSON object" in by_name["judge_prompt_suffix"]

  def test_bqml_judge_passes_full_prompt_template(self):
    """ML.GENERATE_TEXT path uses the same prefix/middle/suffix params."""
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "evaluation": '{"correctness": 8, "justification": "ok"}',
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.5)
    criterion = evaluator._criteria[0]
    client._bqml_judge(
        evaluator,
        criterion,
        "agent_events",
        "TRUE",
        [],
        text_model="proj.ds.gemini_text_model",
    )

    job_config = mock_bq.query.call_args.kwargs["job_config"]
    names = {p.name for p in job_config.query_parameters}
    assert {
        "judge_prompt_prefix",
        "judge_prompt_middle",
        "judge_prompt_suffix",
    }.issubset(names)
    assert "judge_prompt" not in names

  def test_ai_generate_judge_stamps_custom_dataset_table(self):
    """Issue #961: report.dataset names the judged table, not _table_ref."""
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "justification": "ok",
            }
        ),
    ]
    mock_bq.query.return_value = mock_job
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    evaluator = LLMAsJudge.correctness(threshold=0.5)

    report = client._ai_generate_judge(
        evaluator,
        evaluator._criteria[0],
        "staging_events",
        "TRUE",
        [],
    )

    sql = mock_bq.query.call_args[0][0]
    assert "`proj.ds.staging_events`" in sql
    assert report.total_sessions == 1
    assert report.dataset == "proj.ds.staging_events WHERE TRUE"

  def test_bqml_judge_stamps_custom_dataset_table(self):
    """Issue #961: report.dataset names the judged table, not _table_ref."""
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "evaluation": '{"correctness": 8, "justification": "ok"}',
            }
        ),
    ]
    mock_bq.query.return_value = mock_job
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    evaluator = LLMAsJudge.correctness(threshold=0.5)

    report = client._bqml_judge(
        evaluator,
        evaluator._criteria[0],
        "staging_events",
        "TRUE",
        [],
        text_model="proj.ds.judge_model",
    )

    sql = mock_bq.query.call_args[0][0]
    assert "`proj.ds.staging_events`" in sql
    assert report.total_sessions == 1
    assert report.dataset == "proj.ds.staging_events WHERE TRUE"

  def test_ai_generate_success_sets_execution_mode(self):
    """When AI.GENERATE succeeds, report.details says so explicitly."""
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "justification": "ok",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    report = client._evaluate_llm_judge(
        LLMAsJudge.correctness(), "agent_events", "TRUE", []
    )
    assert report.details["execution_mode"] == "ai_generate"
    # No fallback fired -> no fallback_reason on the report.
    assert "fallback_reason" not in report.details

  def test_ai_generate_failure_falls_back_to_ml_generate_text(self):
    """AI.GENERATE failure -> BQML path takes over, mode reflects it."""
    mock_bq = _mock_bq_client()

    # First query call raises (AI.GENERATE), subsequent calls return
    # a BQML-shaped row.
    bqml_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "evaluation": '{"correctness": 8, "justification": "ok"}',
            }
        ),
    ]
    bqml_job = MagicMock()
    bqml_job.result.return_value = bqml_rows
    mock_bq.query.side_effect = [
        Exception("AI.GENERATE not available in this region"),
        bqml_job,
    ]

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    report = client._evaluate_llm_judge(
        LLMAsJudge.correctness(), "agent_events", "TRUE", []
    )
    assert report.details["execution_mode"] == "ml_generate_text"
    assert "ai_generate" in report.details["fallback_reason"]
    assert "AI.GENERATE not available" in report.details["fallback_reason"]

  @pytest.mark.parametrize("position", [0, 5, 9])
  def test_judge_row_error_preserves_scored_sessions(self, position):
    rows = [{"session_id": str(i), "score": 9} for i in range(9)]
    rows.insert(
        position,
        {"session_id": "bad", "score": 10, "gen_status": "quota exceeded"},
    )
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = rows
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client.evaluate(LLMAsJudge.correctness())

    assert mock_bq.query.call_count == 1
    assert report.details["execution_mode"] == "ai_generate"
    assert "fallback_reason" not in report.details
    assert report.details["unevaluated_sessions"] == {"bad": ["correctness"]}
    assert report.details["inference_errors"] == 1
    assert "quota exceeded" not in str(report)
    assert report.passed_sessions == report.total_sessions == 9
    assert report.failed_sessions == 0
    assert report.aggregate_scores == {"correctness": pytest.approx(0.9)}
    assert [s.session_id for s in report.session_scores] == [
        str(i) for i in range(9)
    ]

  def test_judge_error_in_one_criterion_excludes_incomplete_session(self):
    judge = LLMAsJudge.correctness().add_criterion(
        "helpfulness", "Rate {trace_text} and {final_response}", "helpfulness"
    )
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.side_effect = [
        [
            {"session_id": "a", "score": 9},
            {"session_id": "b", "score": 1},
            {"session_id": "c", "gen_status": "unavailable"},
        ],
        [
            {"session_id": "c", "gen_status": "quota"},
            {"session_id": "b", "score": None, "gen_status": "unavailable"},
            {"session_id": "a", "score": 8},
        ],
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client.evaluate(judge, strict=True)

    assert mock_bq.query.call_count == 2
    assert report.details["unevaluated_sessions"] == {
        "b": ["helpfulness"],
        "c": ["correctness", "helpfulness"],
    }
    assert report.details["inference_errors"] == 3
    assert report.details["parse_errors"] == 0
    assert "Unevaluated (judge error): 2" in report.summary()
    assert report.passed_sessions == report.total_sessions == 1
    assert report.aggregate_scores == {"correctness": 0.9, "helpfulness": 0.8}

  def test_legacy_judge_excludes_row_errors(self):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": "invalid", "gen_status": "quota"},
        {
            "session_id": "s2",
            "evaluation": '{"correctness": 9}',
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client.evaluate(LLMAsJudge.correctness())

    assert (
        "ml_generate_text_status AS gen_status" in mock_bq.query.call_args[0][0]
    )
    assert report.details["execution_mode"] == "ml_generate_text"
    assert report.details["unevaluated_sessions"] == {"s1": ["correctness"]}
    assert report.total_sessions == report.passed_sessions == 1
    assert report.aggregate_scores == {"correctness": 0.9}

  @pytest.mark.parametrize(
      "evaluation",
      [
          '{"correctness": %s}' % ("9" * 400),
          # Longer than Python's int digit limit, so the reply can't be parsed.
          '{"correctness": %s}' % ("9" * 5000),
          '{"correctness": "nine"}',
          '{"correctness": NaN}',
          '{"correctness": true}',
          '{"correctness": null}',
          '{"correctness": Infinity}',
          '{"other": %s}' % ("9" * 400),
          '{"other": true}',
          # The score key is there, so other keys are not read instead.
          '{"correctness": "nine", "other": 9}',
      ],
  )
  def test_legacy_judge_leaves_an_unreadable_score_unscored(self, evaluation):
    # One reply with a score that isn't a finite number must not fail the
    # whole batch, or be scored.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
        {
            "session_id": "s2",
            "evaluation": '{"correctness": 9}',
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    # Stub the Gemini API fallback so the test stays offline if the BigQuery
    # path ever errors out.
    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    by_session = {s.session_id: s for s in report.session_scores}
    assert by_session["s1"].scores == {}
    assert by_session["s1"].passed is False
    assert by_session["s2"].scores == {"correctness": 0.9}
    assert report.aggregate_scores == {"correctness": 0.9}

  @pytest.mark.parametrize(
      "evaluation, expected",
      [
          ('{"correctness": "9"}', 0.9),
          ('{"correctness": " 8.5 "}', 0.85),
          ('{"correctness": "1e1"}', 1.0),
      ],
  )
  def test_legacy_judge_scores_a_numeric_string(self, evaluation, expected):
    # A score sent as a string that float() can read is still scored.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    assert report.session_scores[0].scores == {
        "correctness": pytest.approx(expected)
    }

  @pytest.mark.parametrize(
      "evaluation",
      [
          # Valid JSON that is not an object.
          "[9]",
          "9",
          "true",
          # Scores outside 0-10, which the Gemini API judge rejects too.
          '{"correctness": 11}',
          '{"correctness": -1}',
          '{"other": 11}',
          # Without the score key, a numeric justification is not a score.
          '{"justification": 9}',
          '{"verdict": "fail", "justification": 8.5}',
      ],
  )
  def test_legacy_judge_leaves_a_reply_without_a_0_to_10_score_unscored(
      self, evaluation
  ):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
        {
            "session_id": "s2",
            "evaluation": '{"correctness": 9}',
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    by_session = {s.session_id: s for s in report.session_scores}
    assert by_session["s1"].scores == {}
    assert by_session["s1"].passed is False
    assert by_session["s2"].scores == {"correctness": 0.9}

  @pytest.mark.parametrize("raw, score", [(0, 0.0), (10, 1.0)])
  def test_legacy_judge_keeps_the_0_and_10_endpoints(self, raw, score):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {
            "session_id": "s1",
            "evaluation": json.dumps({"correctness": raw}),
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    assert report.session_scores[0].scores == {"correctness": score}
    # 0 is a real score, not a missing one.
    assert "unscored_criteria" not in report.session_scores[0].details

  @pytest.mark.parametrize(
      "justification, feedback",
      [
          (9, "9"),
          # A list or object is written as JSON, not as a Python repr.
          (["short", "answer"], '["short", "answer"]'),
          ({"tone": "terse"}, '{"tone": "terse"}'),
          # Non-ASCII text stays readable instead of becoming \u escapes.
          (["très", "bien"], '["très", "bien"]'),
          ({"tone": "簡潔"}, '{"tone": "簡潔"}'),
          (True, "true"),
          (None, None),
      ],
  )
  def test_legacy_judge_reads_a_non_string_justification(
      self, justification, feedback
  ):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {
            "session_id": "s1",
            "evaluation": json.dumps(
                {"correctness": 9, "justification": justification}
            ),
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    assert report.session_scores[0].scores == {"correctness": 0.9}
    assert report.session_scores[0].llm_feedback == feedback

  @pytest.mark.parametrize(
      "first, second, aggregate",
      [
          # helpfulness's own reply is unreadable, so the helpfulness field
          # in correctness's reply must not stand in for it.
          (
              '{"correctness": 9, "helpfulness": 8}',
              '{"score": -1}',
              {"correctness": 0.9},
          ),
          # Reverse: helpfulness's reply names a high correctness that
          # must not overwrite correctness's own low score.
          (
              '{"score": 1}',
              '{"helpfulness": 9, "correctness": 9}',
              {"correctness": 0.1, "helpfulness": 0.9},
          ),
          (
              '{"correctness": 1}',
              '{"helpfulness": 9, "correctness": 9}',
              {"correctness": 0.1, "helpfulness": 0.9},
          ),
      ],
  )
  def test_legacy_judge_keeps_each_criterion_to_its_own_reply(
      self, first, second, aggregate
  ):
    # Each criterion is judged by its own query. A field in one criterion's
    # reply that names another criterion must not fill in or overwrite that
    # criterion's score.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.side_effect = [
        [{"session_id": "s1", "evaluation": first, "gen_status": ""}],
        [{"session_id": "s1", "evaluation": second, "gen_status": ""}],
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )
    judge = (
        LLMAsJudge(name="custom")
        .add_criterion("correctness", "{trace_text}", score_key="score")
        .add_criterion("helpfulness", "{trace_text}", score_key="score")
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(judge)

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    assert report.session_scores[0].scores == aggregate
    assert report.session_scores[0].passed is False
    assert report.passed_sessions == 0
    assert report.aggregate_scores == aggregate

  def test_legacy_judge_leaves_a_non_object_reply_unscored(self):
    # A reply that parses to a list or a scalar holds no scores. It is left unscored
    # instead of raising and sending the whole batch to the API fallback.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {
            "session_id": "s1",
            "evaluation": 'Here are the scores: [{"correctness": 1}]',
            "gen_status": "",
        },
        {
            "session_id": "s2",
            "evaluation": "I cannot score this session, see step [2].",
            "gen_status": "",
        },
        {"session_id": "s3", "evaluation": '["correctness"]', "gen_status": ""},
        {"session_id": "s4", "evaluation": "1", "gen_status": ""},
        {"session_id": "s5", "evaluation": "true", "gen_status": ""},
        {
            "session_id": "s6",
            "evaluation": '"correctness"',
            "gen_status": "",
        },
        {
            "session_id": "s7",
            "evaluation": '{"correctness": 9}',
            "gen_status": "",
        },
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(
        client, "_api_judge", side_effect=AssertionError("API fallback")
    ):
      report = client.evaluate(LLMAsJudge.correctness())

    assert report.details["execution_mode"] == "ml_generate_text"
    by_id = {s.session_id: s for s in report.session_scores}
    for sid in ("s1", "s2", "s3", "s4", "s5", "s6"):
      assert by_id[sid].scores == {}
      assert by_id[sid].passed is False
    assert by_id["s7"].scores == {"correctness": 0.9}
    assert report.aggregate_scores == {"correctness": 0.9}

  @pytest.mark.parametrize(
      "evaluation, feedback",
      [
          (
              '{"correctness": -1, "justification": "Bad answer."}',
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got -1. Bad answer.",
          ),
          (
              '{"correctness": 11}',
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got 11.",
          ),
          (
              '{"correctness": "nine", "justification": ""}',
              "Invalid judge score for correctness: expected a number from 0"
              ' to 10, got "nine".',
          ),
          (
              '{"correctness": true}',
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got true.",
          ),
          (
              '{"correctness": null}',
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got null.",
          ),
          (
              '{"correctness": %s}' % ("9" * 400),
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got %s...." % ("9" * 40),
          ),
          # A blank justification adds nothing after the reason.
          (
              '{"correctness": 11, "justification": "   "}',
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got 11.",
          ),
          (
              '{"correctness": [9], "justification": ["too", "short"]}',
              "Invalid judge score for correctness: expected a number from 0"
              ' to 10, got [9]. ["too", "short"]',
          ),
          # Non-ASCII values are shown as written, and the cut can't land
          # inside a \u escape.
          (
              '{"correctness": "neuf ✓", "justification": ["trop", "court"]}',
              "Invalid judge score for correctness: expected a number from 0"
              ' to 10, got "neuf ✓". ["trop", "court"]',
          ),
          (
              '{"correctness": "%s"}' % ("é" * 60),
              "Invalid judge score for correctness: expected a number from 0"
              ' to 10, got "%s....' % ("é" * 39),
          ),
      ],
  )
  def test_legacy_judge_says_why_a_score_was_rejected(
      self, evaluation, feedback
  ):
    # A rejected score leaves the session unscored, and the feedback says
    # why, with the value the judge sent.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    assert report.details["execution_mode"] == "ml_generate_text"
    session = report.session_scores[0]
    assert session.scores == {}
    assert session.passed is False
    assert session.llm_feedback == feedback

  @pytest.mark.parametrize(
      "evaluation",
      [
          "[9]",
          '[{"correctness": 9}]',
          'Here are the scores: [{"correctness": 9}]',
          "I cannot score this session.",
          '"correctness"',
      ],
  )
  def test_legacy_judge_keeps_a_non_object_reply_as_feedback(self, evaluation):
    # A reply that isn't a JSON object, including a list around a score
    # object, is left unscored like the Gemini API judge leaves it, and the
    # reply itself is the feedback.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(LLMAsJudge.correctness())

    api_judge.assert_not_called()
    session = report.session_scores[0]
    assert session.scores == {}
    assert session.passed is False
    assert session.llm_feedback == evaluation
    assert session.details["unscored_criteria"] == ["correctness"]

  def test_legacy_judge_fails_a_single_criterion_scored_under_another_key(
      self,
  ):
    # With one criterion at threshold 0 and its score key missing, a number
    # under another key is kept in the scores but doesn't count as this
    # criterion's score, so the session fails.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": '{"other": 9}', "gen_status": ""},
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )
    judge = LLMAsJudge(name="custom").add_criterion(
        "correctness", "{trace_text}", score_key="score", threshold=0.0
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(judge)

    api_judge.assert_not_called()
    session = report.session_scores[0]
    assert "correctness" not in session.scores
    assert session.passed is False
    assert session.details["unscored_criteria"] == ["correctness"]
    assert report.passed_sessions == 0

  @pytest.mark.parametrize(
      "evaluation, scores, feedback",
      [
          # A number under the criterion's own name is read when it's a
          # usable score, as before.
          (
              '{"correctness": 9, "justification": "Fine."}',
              {"correctness": 0.9},
              "Fine.",
          ),
          # An out-of-range number there gets the same reason as one under
          # the score key.
          (
              '{"correctness": 11, "justification": "Too generous."}',
              {},
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got 11. Too generous.",
          ),
          (
              '{"correctness": -2.5}',
              {},
              "Invalid judge score for correctness: expected a number from 0"
              " to 10, got -2.5.",
          ),
          # This fallback doesn't read strings or booleans, so they get no
          # reason: it would say "got \"9\"" for a score it never tried.
          ('{"correctness": "9", "justification": "Fine."}', {}, "Fine."),
          ('{"correctness": true, "justification": "Fine."}', {}, "Fine."),
          # An out-of-range number under some other key isn't this
          # criterion's score, so it isn't named.
          ('{"other": 11, "justification": "Fine."}', {}, "Fine."),
      ],
  )
  def test_legacy_judge_explains_a_score_under_the_criterion_name(
      self, evaluation, scores, feedback
  ):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "evaluation": evaluation, "gen_status": ""},
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )
    judge = LLMAsJudge(name="custom").add_criterion(
        "correctness", "{trace_text}", score_key="score", threshold=0.5
    )

    with patch.object(client, "_api_judge") as api_judge:
      report = client.evaluate(judge)

    api_judge.assert_not_called()
    session = report.session_scores[0]
    assert session.scores == scores
    assert session.passed is bool(scores)
    assert session.llm_feedback == feedback

  def test_legacy_judge_names_the_unscored_criteria(self, caplog):
    # The merged report and the debug log name the criterion left without
    # a score, after the replies are merged, so a session that has every
    # score isn't listed.
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.side_effect = [
        [
            {
                "session_id": "s1",
                "evaluation": '{"score": 9}',
                "gen_status": "",
            },
            {
                "session_id": "s2",
                "evaluation": '{"score": 8}',
                "gen_status": "",
            },
        ],
        [
            {
                "session_id": "s1",
                "evaluation": '{"score": 7}',
                "gen_status": "",
            },
            {
                "session_id": "s2",
                "evaluation": '{"score": -1, "correctness": 9}',
                "gen_status": "",
            },
        ],
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )
    judge = (
        LLMAsJudge(name="custom")
        .add_criterion("correctness", "{trace_text}", score_key="score")
        .add_criterion("helpfulness", "{trace_text}", score_key="score")
    )

    with caplog.at_level(logging.DEBUG, logger="bigquery_agent_analytics"):
      with patch.object(client, "_api_judge") as api_judge:
        report = client.evaluate(judge)

    api_judge.assert_not_called()
    by_id = {s.session_id: s for s in report.session_scores}
    assert "unscored_criteria" not in by_id["s1"].details
    assert by_id["s2"].details["unscored_criteria"] == ["helpfulness"]
    assert by_id["s2"].passed is False
    assert "Invalid judge score for helpfulness" in by_id["s2"].llm_feedback
    unscored_logs = [
        r.getMessage()
        for r in caplog.records
        if "no readable 0-10 score" in r.getMessage()
    ]
    assert unscored_logs == [
        "LLM judge: session s2 has no readable 0-10 score for helpfulness."
    ]

  def test_legacy_judge_names_two_unscored_criteria_in_one_log_line(
      self, caplog
  ):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.side_effect = [
        [{"session_id": "s1", "evaluation": '{"score": 11}', "gen_status": ""}],
        [{"session_id": "s1", "evaluation": "no score", "gen_status": ""}],
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        endpoint="proj.ds.gemini_text_model",
        verify_schema=False,
        bq_client=mock_bq,
    )
    judge = (
        LLMAsJudge(name="custom")
        .add_criterion("correctness", "{trace_text}", score_key="score")
        .add_criterion("helpfulness", "{trace_text}", score_key="score")
    )

    with caplog.at_level(logging.DEBUG, logger="bigquery_agent_analytics"):
      with patch.object(client, "_api_judge") as api_judge:
        report = client.evaluate(judge)

    api_judge.assert_not_called()
    session = report.session_scores[0]
    assert session.scores == {}
    assert session.passed is False
    assert session.details["unscored_criteria"] == [
        "correctness",
        "helpfulness",
    ]
    unscored_logs = [
        r.getMessage()
        for r in caplog.records
        if "no readable 0-10 score" in r.getMessage()
    ]
    assert unscored_logs == [
        "LLM judge: session s1 has no readable 0-10 score for"
        " correctness, helpfulness."
    ]

  def test_ai_generate_judge_names_a_null_score_as_unscored(self):
    # AI.GENERATE returns score=None when the model gives no score. That
    # session is listed as unscored; a session scored 0 is not.
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        _make_mock_row(
            {
                "session_id": "s1",
                "score": None,
                "gen_status": "",
                "justification": "no score",
            }
        ),
        _make_mock_row(
            {
                "session_id": "s2",
                "score": 0,
                "gen_status": "",
                "justification": "wrong",
            }
        ),
    ]
    mock_bq.query.return_value = mock_job
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    report = client._evaluate_llm_judge(
        LLMAsJudge.correctness(threshold=0.0), "agent_events", "TRUE", []
    )

    assert report.details["execution_mode"] == "ai_generate"
    by_id = {s.session_id: s for s in report.session_scores}
    assert by_id["s1"].scores == {}
    assert by_id["s1"].passed is False
    assert by_id["s1"].details["unscored_criteria"] == ["correctness"]
    assert by_id["s2"].scores == {"correctness": 0.0}
    assert by_id["s2"].passed is True
    assert "unscored_criteria" not in by_id["s2"].details

  def test_both_bq_paths_fail_falls_back_to_api(self):
    """AI.GENERATE + ML.GENERATE_TEXT both fail -> Gemini API fallback."""
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = Exception("connection missing")

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    # Stub _api_judge to avoid an actual google-genai call. The
    # method exists on the client; we just want execution_mode set.
    from bigquery_agent_analytics.evaluators import EvaluationReport
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    stub_report = EvaluationReport(
        dataset="proj.ds.agent_events WHERE TRUE",
        evaluator_name="correctness_judge",
        total_sessions=0,
    )
    with patch.object(client, "_api_judge", return_value=stub_report):
      report = client._evaluate_llm_judge(
          LLMAsJudge.correctness(), "agent_events", "TRUE", []
      )
    assert report.details["execution_mode"] == "api_fallback"
    # Both upstream tiers should be named in the fallback chain.
    assert "ai_generate" in report.details["fallback_reason"]
    assert "ml_generate_text" in report.details["fallback_reason"]


class TestSplitJudgePromptTemplate:
  """Tests for evaluators.split_judge_prompt_template."""

  def test_full_template_round_trips(self):
    from bigquery_agent_analytics.evaluators import split_judge_prompt_template

    tmpl = (
        "You are a judge.\n## Trace\n{trace_text}\n## Response\n"
        "{final_response}\n## Score\nReturn JSON."
    )
    prefix, middle, suffix = split_judge_prompt_template(tmpl)
    rebuilt = prefix + "TT" + middle + "FR" + suffix
    assert rebuilt == tmpl.format(trace_text="TT", final_response="FR")

  def test_missing_final_response_keeps_label_next_to_response(self):
    """Custom template with {trace_text} only — Response: label must
    precede the appended response value.

    The SQL CONCAT runs prefix ++ trace_text ++ middle ++
    final_response ++ suffix, so a synthesized label for the
    missing placeholder belongs *immediately before* the value it
    labels — not on the far side of it.
    """
    from bigquery_agent_analytics.evaluators import split_judge_prompt_template

    tmpl = "Prefix\n{trace_text}\nThen something."
    prefix, middle, suffix = split_judge_prompt_template(tmpl)
    rebuilt = prefix + "TRACE" + middle + "RESPONSE" + suffix
    assert "Response:\nRESPONSE" in rebuilt
    # Whatever followed {trace_text} in the original template
    # appears before the synthesized response label.
    assert "Then something." in rebuilt
    assert rebuilt.index("Then something.") < rebuilt.index(
        "Response:\nRESPONSE"
    )

  def test_missing_trace_text_keeps_label_next_to_trace(self):
    """Custom template with {final_response} only — Trace: label must
    precede the appended trace value.

    Regression guard for the reviewer-flagged bug: earlier versions
    returned ``("", "\\nTrace:\\n" + before_response, suffix)`` which
    injected ``<TRACE>\\nTrace:\\n<original prompt>...`` — trace
    landed on the wrong side of the label, and the user's prompt
    text appeared after the trace instead of before it.
    """
    from bigquery_agent_analytics.evaluators import split_judge_prompt_template

    tmpl = "Custom rules.\n{final_response}\nDone."
    prefix, middle, suffix = split_judge_prompt_template(tmpl)
    rebuilt = prefix + "TRACE" + middle + "RESPONSE" + suffix
    # User's "Custom rules." prose appears before the synthesized
    # Trace: label, and the trace value sits right after the label.
    assert "Custom rules.\n" in rebuilt
    assert "Trace:\nTRACE" in rebuilt
    assert rebuilt.index("Custom rules.") < rebuilt.index("Trace:\nTRACE")
    # Response follows the trace, and the user's "Done." tail
    # appears after the response.
    assert rebuilt.index("Trace:\nTRACE") < rebuilt.index("RESPONSE")
    assert rebuilt.index("RESPONSE") < rebuilt.index("Done.")

  def test_no_placeholders_appends_labeled_trace_then_response(self):
    """Template with neither placeholder — labels precede their values.

    Original instructions stay first; trace block comes next with
    its label; response block comes last with its label.
    """
    from bigquery_agent_analytics.evaluators import split_judge_prompt_template

    tmpl = "Just instructions, no placeholders."
    prefix, middle, suffix = split_judge_prompt_template(tmpl)
    rebuilt = prefix + "TRACE" + middle + "RESPONSE" + suffix
    assert rebuilt.startswith(tmpl)
    assert "Trace:\nTRACE" in rebuilt
    assert "Response:\nRESPONSE" in rebuilt
    assert rebuilt.index("Trace:\nTRACE") < rebuilt.index("Response:\nRESPONSE")


class TestMultiCriterionJudge:
  """Tests for multi-criterion LLM judge (Fix #1)."""

  def test_all_criteria_evaluated(self):
    """Verify all criteria are evaluated, not just the first."""
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "justification": "Good",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    from bigquery_agent_analytics.evaluators import LLMAsJudge

    # Build evaluator with TWO criteria
    judge = LLMAsJudge(name="multi_judge")
    judge.add_criterion(
        name="correctness",
        prompt_template="Score correctness.\n{trace_text}\n{final_response}",
        score_key="correctness",
        threshold=0.5,
    )
    judge.add_criterion(
        name="helpfulness",
        prompt_template="Score helpfulness.\n{trace_text}\n{final_response}",
        score_key="helpfulness",
        threshold=0.5,
    )

    report = client._evaluate_llm_judge(
        judge,
        "agent_events",
        "TRUE",
        [],
    )

    # AI.GENERATE should be called twice (once per criterion)
    assert mock_bq.query.call_count == 2
    # Session should have scores from both criteria
    assert report.total_sessions == 1
    ss = report.session_scores[0]
    assert "correctness" in ss.scores or "helpfulness" in ss.scores

  def test_empty_criteria_returns_empty_report(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    judge = LLMAsJudge(name="empty")
    report = client._evaluate_llm_judge(
        judge,
        "agent_events",
        "TRUE",
        [],
    )
    assert report.total_sessions == 0


class TestFalsePassFix:
  """Tests for empty scores false pass fix (Fix #2)."""

  def test_empty_score_fails(self):
    """Session with no parseable score should NOT pass."""
    mock_bq = _mock_bq_client()
    # Return row with score=None (unparseable)
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": None,
                "justification": "",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    from bigquery_agent_analytics.evaluators import _JudgeCriterion
    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.5)
    criterion = evaluator._criteria[0]

    report = client._ai_generate_judge(
        evaluator,
        criterion,
        "agent_events",
        "TRUE",
        [],
    )
    # Empty scores should mean FAILED, not passed
    assert report.session_scores[0].passed is False
    assert report.session_scores[0].scores == {}

  def test_valid_score_passes(self):
    """Session with valid score above threshold should pass."""
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "s1",
                "trace_text": "USER: hi",
                "final_response": "hello",
                "score": 8,
                "justification": "Good",
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness(threshold=0.5)
    criterion = evaluator._criteria[0]

    report = client._ai_generate_judge(
        evaluator,
        criterion,
        "agent_events",
        "TRUE",
        [],
    )
    assert report.session_scores[0].passed is True
    assert report.session_scores[0].scores["correctness"] == 0.8


class TestApiJudgeUsesTableParams:
  """Tests for API judge using correct table/filter (Fix #3)."""

  def test_api_judge_uses_table_and_where(self):
    """_api_judge should query the specified table with WHERE."""
    mock_bq = _mock_bq_client()
    # Return empty results (no traces)
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    from bigquery_agent_analytics.evaluators import LLMAsJudge

    evaluator = LLMAsJudge.correctness()
    report = client._api_judge(
        evaluator,
        "custom_table",
        "agent = 'my_agent'",
        [],
    )

    # Verify the query used the custom table
    call_args = mock_bq.query.call_args
    query_str = call_args[0][0]
    assert "custom_table" in query_str
    assert "my_agent" in query_str
    assert report.total_sessions == 0


class TestStrictMode:
  """Strict mode is exercised through the public API evaluator dispatch."""

  def test_strict_mode_marks_empty_as_failed(self):
    from bigquery_agent_analytics.evaluators import LLMAsJudge
    from bigquery_agent_analytics.system_evaluator import SessionScore

    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        _make_mock_row(row)
        for sid in ("s1", "s2")
        for row in _make_event_rows(session_id=sid)
    ]
    mock_bq.query.side_effect = [
        RuntimeError("AI.GENERATE unavailable"),
        RuntimeError("BQML unavailable"),
        mock_bq.query.return_value,
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    evaluator = LLMAsJudge.correctness(threshold=0.5)
    scores = [
        SessionScore(session_id="s1", scores={"correctness": 0.8}, passed=True),
        SessionScore(session_id="s2", scores={}, passed=True),
    ]
    with patch.object(
        evaluator, "evaluate_session", new=AsyncMock(side_effect=scores)
    ):
      report = client.evaluate(evaluator=evaluator, strict=True)

    assert report.passed_sessions == 1
    assert report.failed_sessions == 1
    failed = next(
        score for score in report.session_scores if score.session_id == "s2"
    )
    assert failed.passed is False
    assert failed.details["parse_error"] is True
    assert report.details["parse_errors"] == 1
    assert report.details["parse_error_rate"] == 0.5
    assert report.aggregate_scores == {"correctness": 0.8}

  def test_strict_mode_failed_session_scores_include_parse_errors(self):
    """Issue #576: rows strict mode marks failed are in the failed list."""
    from bigquery_agent_analytics.evaluators import LLMAsJudge
    from bigquery_agent_analytics.system_evaluator import SessionScore

    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = [
        _make_mock_row(row)
        for sid in ("s1", "s2")
        for row in _make_event_rows(session_id=sid)
    ]
    mock_bq.query.side_effect = [
        RuntimeError("AI.GENERATE unavailable"),
        RuntimeError("BQML unavailable"),
        mock_bq.query.return_value,
    ]
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    evaluator = LLMAsJudge.correctness(threshold=0.5)
    scores = [
        SessionScore(session_id="s1", scores={"correctness": 0.8}, passed=True),
        SessionScore(session_id="s2", scores={}, passed=True),
    ]
    with patch.object(
        evaluator, "evaluate_session", new=AsyncMock(side_effect=scores)
    ):
      report = client.evaluate(evaluator=evaluator, strict=True)

    assert [s.session_id for s in report.failed_session_scores] == ["s2"]
    assert report.failed_session_scores[0].details["parse_error"] is True
    assert [s.session_id for s in report.passed_session_scores] == ["s1"]


class TestAutoDetectTable:
  """Tests for table auto-detection (Feature #1)."""

  def test_auto_detects_agent_events(self):
    mock_bq = _mock_bq_client()
    # Mock table exists query
    mock_rows = [
        _make_mock_row({"table_name": "agent_events"}),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="auto",
        verify_schema=False,
        bq_client=mock_bq,
    )
    assert client.table_id == "agent_events"

  def test_auto_falls_back_to_v2(self):
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row({"table_name": "agent_events_v2"}),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="auto",
        verify_schema=False,
        bq_client=mock_bq,
    )
    assert client.table_id == "agent_events_v2"

  def test_auto_raises_when_no_table(self):
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq.query.return_value = mock_job

    with pytest.raises(ValueError, match="No events table"):
      Client(
          project_id="proj",
          dataset_id="ds",
          table_id="auto",
          verify_schema=False,
          bq_client=mock_bq,
      )


class TestDoctor:
  """Tests for Client.doctor() (Feature #5)."""

  def test_doctor_returns_report(self):
    mock_bq = _mock_bq_client()
    # Schema query returns all columns
    schema_rows = [
        _make_mock_row({"column_name": col, "data_type": "STRING"})
        for col in [
            "timestamp",
            "event_type",
            "session_id",
            "content",
            "agent",
            "invocation_id",
            "user_id",
            "trace_id",
            "span_id",
            "parent_span_id",
            "attributes",
            "latency_ms",
            "status",
            "error_message",
            "content_parts",
            "is_truncated",
        ]
    ]
    # Event coverage query
    event_rows = [
        _make_mock_row(
            {"event_type": "USER_MESSAGE_RECEIVED", "event_count": 10}
        ),
        _make_mock_row({"event_type": "LLM_RESPONSE", "event_count": 5}),
    ]

    call_count = [0]

    def mock_query(*args, **kwargs):
      call_count[0] += 1
      job = MagicMock()
      if call_count[0] == 1:
        job.result.return_value = schema_rows
      else:
        job.result.return_value = event_rows
      return job

    mock_bq.query = mock_query

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    report = client.doctor()

    assert report["table"] == "proj.ds.agent_events"
    assert report["schema"]["status"] == "ok"
    assert "event_coverage" in report
    assert isinstance(report["warnings"], list)
    assert "ai_generate" in report

  def test_doctor_reports_current_table_after_reassignment(self):
    client = Client(
        "proj", "ds", verify_schema=False, bq_client=_mock_bq_client()
    )
    client.project_id = "new-proj"
    client.dataset_id = "new_ds"
    client.table_id = "new_events"

    assert client.doctor()["table"] == "new-proj.new_ds.new_events"

  def test_doctor_does_not_flag_vertex_endpoint_url_as_legacy(self):
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = []
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint=_VERTEX_ENDPOINT_URL,
    )
    report = client.doctor()

    assert report["ai_generate"]["is_legacy"] is False
    assert not any("ML.GENERATE_TEXT" in w for w in report["warnings"])


class TestHitlMetrics:
  """Tests for Client.hitl_metrics() (Feature #4)."""

  def test_hitl_metrics_empty(self):
    mock_bq = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    metrics = client.hitl_metrics()

    assert metrics["total_hitl_events"] == 0
    assert metrics["events"] == []
    assert metrics["completion_rates"] == {
        "confirmation": 0.0,
        "credential": 0.0,
        "input": 0.0,
    }

  def test_hitl_metrics_with_data(self):
    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "event_type": "HITL_CONFIRMATION_REQUEST",
                "event_count": 10,
                "session_count": 5,
                "completed_count": 0,
                "avg_latency_ms": 200.0,
            }
        ),
        _make_mock_row(
            {
                "event_type": "HITL_CONFIRMATION_REQUEST_COMPLETED",
                "event_count": 8,
                "session_count": 5,
                "completed_count": 8,
                "avg_latency_ms": 100.0,
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    metrics = client.hitl_metrics()

    assert metrics["total_hitl_events"] == 18
    assert len(metrics["events"]) == 2
    assert metrics["completion_rates"]["confirmation"] == 0.8


class TestFetchSessionMetadata:
  """Tests that _fetch_session_metadata correctly maps BQ rows."""

  @pytest.mark.asyncio
  async def test_maps_hitl_and_state_changes(self):
    from bigquery_agent_analytics.insights import InsightsConfig

    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "sess-1",
                "event_count": 30,
                "tool_calls": 5,
                "tool_errors": 1,
                "llm_calls": 8,
                "turn_count": 4,
                "total_latency_ms": 6000.0,
                "avg_latency_ms": 200.0,
                "agents_used": ["agent_a", "agent_b"],
                "tools_used": ["search", "calc"],
                "has_error": True,
                "hitl_events": 3,
                "state_changes": 7,
                "start_time": datetime(2024, 6, 1, tzinfo=timezone.utc),
                "end_time": datetime(2024, 6, 1, 0, 10, tzinfo=timezone.utc),
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    result = await client._fetch_session_metadata(
        table="agent_events",
        where="TRUE",
        params=[],
        config=InsightsConfig(),
    )

    assert len(result) == 1
    meta = result[0]
    assert meta.session_id == "sess-1"
    assert meta.hitl_events == 3
    assert meta.state_changes == 7
    assert meta.event_count == 30
    assert meta.has_error is True

  @pytest.mark.asyncio
  async def test_missing_hitl_fields_default_zero(self):
    """Rows from older schemas omit hitl_events/state_changes."""
    from bigquery_agent_analytics.insights import InsightsConfig

    mock_bq = _mock_bq_client()
    mock_rows = [
        _make_mock_row(
            {
                "session_id": "sess-2",
                "event_count": 10,
                "tool_calls": 2,
                "tool_errors": 0,
                "llm_calls": 3,
                "turn_count": 1,
                "total_latency_ms": 1000.0,
                "avg_latency_ms": 100.0,
                "agents_used": [],
                "tools_used": [],
                "has_error": False,
                "start_time": None,
                "end_time": None,
            }
        ),
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    result = await client._fetch_session_metadata(
        table="agent_events",
        where="TRUE",
        params=[],
        config=InsightsConfig(),
    )

    assert len(result) == 1
    meta = result[0]
    assert meta.hitl_events == 0
    assert meta.state_changes == 0


# ------------------------------------------------------------------ #
# Categorical Evaluation                                               #
# ------------------------------------------------------------------ #


def _make_categorical_config(**overrides):
  """Builds a minimal CategoricalEvaluationConfig for testing."""
  defaults = dict(
      metrics=[
          CategoricalMetricDefinition(
              name="tone",
              definition="Tone.",
              categories=[
                  CategoricalMetricCategory(
                      name="positive", definition="Good."
                  ),
                  CategoricalMetricCategory(name="negative", definition="Bad."),
              ],
          ),
      ],
  )
  defaults.update(overrides)
  return CategoricalEvaluationConfig(**defaults)


class TestEvaluateCategoricalEndpoint:
  """Tests for endpoint resolution in evaluate_categorical()."""

  def test_legacy_model_ref_on_client_falls_back_to_default(self):
    """Client with a legacy BQML endpoint should NOT pass it to
    AI.GENERATE — it should fall back to the default endpoint."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint="proj.ds.my_model",
    )
    config = _make_categorical_config()
    report = client.evaluate_categorical(config=config)

    # The SQL sent to BigQuery should contain the default Gemini
    # endpoint, not the legacy model ref.
    sql = mock_bq.query.call_args[0][0]
    assert "gemini-3.8-flash" in sql
    assert "proj.ds.my_model" not in sql

  def test_config_endpoint_overrides_client(self):
    """Explicit config.endpoint should take precedence over client."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint="gemini-2.5-pro",
    )
    config = _make_categorical_config(endpoint="gemini-2.0-flash")
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "gemini-2.0-flash" in sql

  def test_config_default_uses_client_endpoint(self):
    """When config.endpoint is omitted, client.endpoint should be
    used (if it is not a legacy ref)."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint="gemini-2.5-pro",
    )
    config = _make_categorical_config()  # default endpoint
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "gemini-2.5-pro" in sql

  def test_vertex_endpoint_url_on_client_is_kept(self):
    """A full Vertex AI endpoint URL is not a BQML model ref, so it is
    sent to AI.GENERATE instead of being swapped for the default."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint=_VERTEX_ENDPOINT_URL,
    )
    config = _make_categorical_config()  # default endpoint
    client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert _VERTEX_ENDPOINT_URL in sql

  @pytest.mark.parametrize(
      "client_endpoint",
      [
          "proj.ds.my_model",
          "gemini-2.5-pro",
          _VERTEX_ENDPOINT_URL.rsplit("/", 1)[0] + "/gemini-3.8-pro",
      ],
  )
  def test_explicit_default_overrides_client(self, client_endpoint):
    """An explicit endpoint wins even when it equals the config default."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint=client_endpoint,
    )
    default_endpoint = _make_categorical_config().endpoint
    config = _make_categorical_config(endpoint=default_endpoint)
    client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert default_endpoint in sql
    assert client_endpoint not in sql


class TestEvaluateCategoricalDataset:
  """Tests for dataset metadata in evaluate_categorical()."""

  def test_report_reflects_table_override(self):
    """When dataset= is passed, the report should reference it."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()
    report = client.evaluate_categorical(
        config=config,
        dataset="custom_events",
    )
    assert "custom_events" in report.dataset

  def test_report_uses_default_table(self):
    """Without dataset= override, report should use default table."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()
    report = client.evaluate_categorical(config=config)
    assert "agent_events" in report.dataset


class TestEvaluateCategoricalFallback:
  """Tests for AI.GENERATE → Gemini API fallback in evaluate_categorical."""

  def test_ai_generate_success_sets_execution_mode(self):
    """When AI.GENERATE succeeds, execution_mode should be 'ai_generate'."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()
    report = client.evaluate_categorical(config=config)
    assert report.details["execution_mode"] == "ai_generate"

  def test_ai_generate_failure_triggers_api_fallback(self):
    """When AI.GENERATE raises, should fall back to Gemini API."""
    mock_bq = _mock_bq_client()

    # First call (AI.GENERATE) raises; second call (transcript fetch)
    # returns one session.
    transcript_row = MagicMock()
    transcript_row.__iter__ = lambda self: iter(
        [("session_id", "s1"), ("transcript", "USER: Hello")]
    )
    transcript_row.keys = lambda: ["session_id", "transcript"]

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        # AI.GENERATE query fails.
        result.result.side_effect = Exception("AI.GENERATE not available")
      else:
        # Transcript query succeeds.
        result.result.return_value = iter(
            [
                {"session_id": "s1", "transcript": "USER: Hello"},
            ]
        )
      return result

    mock_bq.query.side_effect = query_side_effect

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()

    with patch(
        "bigquery_agent_analytics.client.classify_sessions_via_api",
    ) as mock_api:
      import asyncio

      from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
      from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

      async def fake_api(transcripts, config, endpoint):
        return [
            CategoricalSessionResult(
                session_id="s1",
                metrics=[
                    CategoricalMetricResult(
                        metric_name=m.name,
                        category=m.categories[0].name,
                    )
                    for m in config.metrics
                ],
            )
        ]

      mock_api.side_effect = fake_api
      report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "api_fallback"
    assert "AI.GENERATE not available" in report.details["fallback_reason"]
    assert report.total_sessions == 1

  def test_api_fallback_gets_model_name_for_vertex_endpoint_url(self):
    """The Gemini API takes a model name, so a client built with a full
    Vertex AI endpoint URL sends the URL's model, not the URL."""
    url = _VERTEX_ENDPOINT_URL.replace("gemini-3.8-flash", "gemini-3.8-pro")
    mock_bq = _mock_bq_client()
    calls = [0]

    def query_side_effect(*args, **kwargs):
      calls[0] += 1
      result = MagicMock()
      if calls[0] == 1:
        result.result.side_effect = Exception("AI.GENERATE not available")
      else:
        result.result.return_value = iter(
            [{"session_id": "s1", "transcript": "USER: Hello"}]
        )
      return result

    mock_bq.query.side_effect = query_side_effect
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        endpoint=url,
    )
    config = _make_categorical_config()
    seen = []

    async def fake_api(transcripts, config, endpoint):
      seen.append(endpoint)
      return []

    with patch(
        "bigquery_agent_analytics.client.classify_sessions_via_api",
        side_effect=fake_api,
    ):
      report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "api_fallback"
    assert url in mock_bq.query.call_args_list[0][0][0]
    assert seen == ["gemini-3.8-pro"]

  def test_fallback_reason_absent_on_success(self):
    """On AI.GENERATE success, there should be no fallback_reason."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()
    report = client.evaluate_categorical(config=config)
    assert "fallback_reason" not in report.details

  def test_api_unavailable_when_genai_not_installed(self):
    """When AI.GENERATE fails and google-genai is missing, report
    should have execution_mode='api_unavailable'."""
    mock_bq = _mock_bq_client()

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        result.result.side_effect = Exception("AI.GENERATE not available")
      else:
        result.result.return_value = iter(
            [
                {"session_id": "s1", "transcript": "USER: Hello"},
            ]
        )
      return result

    mock_bq.query.side_effect = query_side_effect

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config()

    with patch(
        "bigquery_agent_analytics.client.classify_sessions_via_api",
        side_effect=ImportError("No module named 'google.genai'"),
    ):
      report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "api_unavailable"
    assert report.details["api_error"] == "google-genai not installed"
    assert "AI.GENERATE not available" in report.details["fallback_reason"]
    assert report.total_sessions == 0


class TestEvaluateCategoricalIdentityBoundContext:
  """U4 selector-safe per-trace judge context integration."""

  @staticmethod
  def _selector(user_id="alice"):
    return ResolvedTraceSelector(
        identity=TraceIdentity(
            session_id="shared-session",
            user_id=user_id,
            root_agent_name="root",
        ),
        scope=TraceScope(
            experiment_id="exp",
            custom_labels={"run": user_id},
        ),
    )

  @staticmethod
  def _trace(selector):
    return Trace(
        trace_id=f"trace-{selector.identity.user_id}",
        session_id=selector.identity.session_id,
        user_id=selector.identity.user_id,
        identity=selector.identity,
        scope=selector.scope,
        spans=[
            Span(
                event_type="USER_MESSAGE",
                agent="user",
                timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                content={"text_summary": "A transcript long enough to judge."},
            )
        ],
    )

  def _client(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    return client, mock_bq

  def test_context_path_uses_typed_selector_inputs_and_skips_classify(self):
    client, mock_bq = self._client()
    alice = self._selector()
    valid = (
        '[{"metric_name":"tone","category":"positive",'
        '"justification":"matched"}]'
    )
    mock_bq.query.return_value.result.return_value = [
        {
            "evaluation_key": _resolved_selector_key(alice),
            "session_id": "shared-session",
            "transcript": "A transcript long enough to judge.",
            "classifications": valid,
        }
    ]

    with patch.object(
        client, "_fetch_filtered_traces", return_value=[self._trace(alice)]
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(include_justification=False),
          per_session_context={alice: "Expected answer: Alice"},
      )

    sql = mock_bq.query.call_args.args[0]
    job_config = mock_bq.query.call_args.kwargs["job_config"]
    inputs_param = next(
        p for p in job_config.query_parameters if p.name == "evaluation_inputs"
    )
    encoded = inputs_param.to_api_repr()
    context = encoded["parameterValue"]["arrayValues"][0]["structValues"][
        "judge_context"
    ]["value"]
    assert "AI.GENERATE" in sql
    assert "AI.CLASSIFY" not in sql
    assert "Expected answer: Alice" not in sql
    assert context == "Expected answer: Alice"
    assert "Expected answer: Alice" not in repr(job_config.labels)
    assert report.details["execution_mode"] == "ai_generate"
    result = report.session_results[0]
    assert result.identity == alice.identity
    assert result.scope == alice.scope
    assert result.context_applied is True
    assert (
        result.context_source is CategoricalContextSource.TRUSTED_JUDGE_CONTEXT
    )
    assert result.execution_mode == "ai_generate"
    assert (
        "identity-bound judge context" in report.details["classify_skip_reason"]
    )

  def test_legacy_context_ambiguity_raises_before_model_call(self):
    client, mock_bq = self._client()
    alice = self._selector("alice")
    bob = self._selector("bob")

    with (
        patch.object(
            client,
            "_fetch_filtered_traces",
            return_value=[self._trace(alice), self._trace(bob)],
        ),
        pytest.raises(AmbiguousSessionError),
    ):
      client.evaluate_categorical(
          config=_make_categorical_config(),
          per_session_context={"shared-session": "unsafe shared context"},
      )

    mock_bq.query.assert_not_called()

  def test_invalid_context_mapping_fails_before_population_fetch(self):
    client, mock_bq = self._client()

    with (
        patch.object(client, "_fetch_filtered_traces") as mock_fetch,
        pytest.raises(TypeError, match="Judge context keys"),
    ):
      client.evaluate_categorical(
          config=_make_categorical_config(),
          per_session_context={1: "invalid"},
      )

    mock_fetch.assert_not_called()
    mock_bq.query.assert_not_called()

  def test_context_persistence_migrates_then_writes_identity_provenance(self):
    client, mock_bq = self._client()
    selector = self._selector()
    secret = "Expected answer secret 991"
    valid = '[{"metric_name":"tone","category":"positive"}]'
    timeline = []

    def query_side_effect(sql, **kwargs):
      timeline.append(("query", sql))
      result = MagicMock()
      if "AI.GENERATE" in sql:
        result.result.return_value = [
            {
                "evaluation_key": _resolved_selector_key(selector),
                "session_id": "shared-session",
                "transcript": "A transcript long enough to judge.",
                "classifications": valid,
            }
        ]
      else:
        result.result.return_value = None
      return result

    def insert_side_effect(table, rows):
      timeline.append(("insert", table))
      return []

    mock_bq.query.side_effect = query_side_effect
    mock_bq.insert_rows_json.side_effect = insert_side_effect

    with patch.object(
        client, "_fetch_filtered_traces", return_value=[self._trace(selector)]
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(persist_results=True),
          per_session_context={selector: secret},
      )

    schema_steps = [
        sql
        for kind, sql in timeline
        if kind == "query" and "AI.GENERATE" not in sql
    ]
    assert len(schema_steps) == 1 + len(CATEGORICAL_RESULTS_MIGRATIONS)
    assert "CREATE TABLE IF NOT EXISTS" in schema_steps[0]
    assert all("ADD COLUMN IF NOT EXISTS" in sql for sql in schema_steps[1:])
    assert timeline[-1][0] == "insert"
    row = mock_bq.insert_rows_json.call_args.args[1][0]
    assert row["user_id"] == "alice"
    assert row["root_agent_name"] == "root"
    assert row["experiment_id"] == "exp"
    assert row["scope_key"] == selector.scope_signature
    assert row["identity_key"].startswith("v1:")
    assert row["context_applied"] is True
    assert row["context_source"] == "trusted_judge_context"
    assert secret not in repr(row)
    assert report.details["persisted"] is True

  def test_context_persistence_drops_echoed_category_after_failed_retries(
      self,
  ):
    client, mock_bq = self._client()
    selector = self._selector()
    context = "Expected answer: 991"
    echo = (
        '[{"metric_name":"tone","category":"Expected answer: 991",'
        '"justification":"Expected answer: 991"}]'
    )

    def query_side_effect(sql, **kwargs):
      result = MagicMock()
      if "AI.GENERATE" in sql:
        result.result.return_value = [
            {
                "evaluation_key": _resolved_selector_key(selector),
                "session_id": "shared-session",
                "transcript": "A transcript long enough to judge.",
                "classifications": echo,
            }
        ]
      else:
        result.result.return_value = None
      return result

    mock_bq.query.side_effect = query_side_effect
    mock_bq.insert_rows_json.return_value = []

    with (
        patch.object(
            client,
            "_fetch_filtered_traces",
            return_value=[self._trace(selector)],
        ),
        patch(
            "bigquery_agent_analytics.client.classify_sessions_via_api",
            new=AsyncMock(side_effect=RuntimeError("API unavailable")),
        ),
        patch("bigquery_agent_analytics.client.time"),
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(persist_results=True),
          per_session_context={selector: context},
      )

    # Every retry failed, so the echoed AI.GENERATE result is the one written.
    assert report.details["retry"]["retry_unresolved"] == 1
    row = mock_bq.insert_rows_json.call_args.args[1][0]
    assert row["context_applied"] is True
    assert row["parse_error"] is True
    assert row["passed_validation"] is False
    assert row["category"] is None
    assert context not in repr(row)
    assert report.details["persisted"] is True

  def test_context_persistence_migration_failure_skips_insert_and_redacts_error(
      self,
  ):
    client, mock_bq = self._client()
    selector = self._selector()
    secret = "golden-answer-secret-migration-882"
    valid = '[{"metric_name":"tone","category":"positive"}]'

    def query_side_effect(sql, **kwargs):
      result = MagicMock()
      if "AI.GENERATE" in sql:
        result.result.return_value = [
            {
                "evaluation_key": _resolved_selector_key(selector),
                "session_id": "shared-session",
                "transcript": "A transcript long enough to judge.",
                "classifications": valid,
            }
        ]
      elif "ADD COLUMN IF NOT EXISTS" in sql:
        result.result.side_effect = RuntimeError(
            f"migration failed while processing {secret}"
        )
      else:
        result.result.return_value = None
      return result

    mock_bq.query.side_effect = query_side_effect

    with (
        patch.object(
            client,
            "_fetch_filtered_traces",
            return_value=[self._trace(selector)],
        ),
        patch("bigquery_agent_analytics.client.logger") as mock_logger,
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(persist_results=True),
          per_session_context={selector: secret},
      )

    mock_bq.insert_rows_json.assert_not_called()
    assert report.details["persisted"] is False
    assert secret not in repr(report.details)
    assert secret not in repr(mock_logger.warning.call_args_list)

  def test_empty_resolved_population_makes_no_model_call(self):
    client, mock_bq = self._client()
    selector = self._selector()

    with patch.object(client, "_fetch_filtered_traces", return_value=[]):
      report = client.evaluate_categorical(
          config=_make_categorical_config(include_justification=False),
          per_session_context={selector: "Expected answer"},
      )

    mock_bq.query.assert_not_called()
    assert report.total_sessions == 0
    assert report.details["execution_mode"] == "ai_generate"
    assert report.details["empty_population"] is True
    assert (
        "identity-bound judge context" in report.details["classify_skip_reason"]
    )

  def test_short_newest_trace_does_not_starve_older_judgeable_trace(self):
    """The context path refills after transcript-length rejection."""
    client, mock_bq = self._client()
    selector = self._selector()
    short = self._trace(selector)
    short.spans[0].content = {"text_summary": ""}
    long = self._trace(selector)
    rows = [
        [
            {
                "session_id": "new",
                "anchor_user_id": "u",
                "anchor_root_agent_name": "r",
            }
        ],
        [
            {
                "session_id": "new",
                "anchor_user_id": "u",
                "anchor_root_agent_name": "r",
            },
            {
                "session_id": "old",
                "anchor_user_id": "u",
                "anchor_root_agent_name": "r",
            },
        ],
    ]
    mock_bq.query.side_effect = [
        MagicMock(result=MagicMock(return_value=page)) for page in rows
    ]
    filt = TraceFilter(limit=1)
    where, row_where, params = filt.to_query_fragments()
    page_traces = iter([[short], [short, long]])

    def fake_build(_rows, *, max_traces, span_predicate, **kwargs):
      eligible = [
          trace for trace in next(page_traces) if span_predicate(trace.spans)
      ]
      return eligible[:max_traces]

    with patch(
        "bigquery_agent_analytics.client._build_traces_from_rows",
        side_effect=fake_build,
    ):
      traces = client._fetch_filtered_traces(
          table="agent_events",
          where=where,
          row_where=row_where,
          params=params,
          limit=1,
          scope_predicate=None,
          span_predicate=lambda spans: len(
              spans[0].content.get("text_summary", "")
          )
          > 10,
          feature="eval-categorical",
      )

    assert traces == [long]
    assert mock_bq.query.call_count == 2

  def test_full_api_fallback_reuses_resolved_transcripts_and_contexts(self):
    client, mock_bq = self._client()
    alice = self._selector("alice")
    bob = self._selector("bob")
    traces = [self._trace(alice), self._trace(bob)]
    mock_bq.query.return_value.result.side_effect = RuntimeError(
        "AI.GENERATE unavailable"
    )
    captured = {}

    async def fake_api(
        transcripts,
        config,
        endpoint,
        per_session_context=None,
        resolved_selectors=None,
    ):
      captured["transcripts"] = transcripts
      captured["contexts"] = per_session_context
      captured["selectors"] = resolved_selectors
      from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
      from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

      return [
          CategoricalSessionResult(
              session_id=selector.identity.session_id,
              metrics=[
                  CategoricalMetricResult(
                      metric_name="tone", category="positive"
                  )
              ],
              details={
                  "user_id": selector.identity.user_id,
                  "root_agent_name": selector.identity.root_agent_name,
                  "scope_signature": selector.scope_signature,
              },
          )
          for selector in resolved_selectors.values()
      ]

    with (
        patch.object(
            client,
            "_fetch_filtered_traces",
            return_value=traces,
        ),
        patch(
            "bigquery_agent_analytics.client.classify_sessions_via_api",
            side_effect=fake_api,
        ),
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(),
          per_session_context={
              alice: "Alice expected",
              bob: "Bob expected",
          },
      )

    # Exactly one BigQuery model query: fallback reuses the already
    # resolved transcripts instead of running the legacy session query.
    assert mock_bq.query.call_count == 1
    assert report.details["execution_mode"] == "api_fallback"
    assert list(captured["contexts"].values()) == [
        "Alice expected",
        "Bob expected",
    ]
    assert list(captured["selectors"].values()) == [alice, bob]
    assert [result.details["user_id"] for result in report.session_results] == [
        "alice",
        "bob",
    ]

  def test_context_path_redacts_bigquery_failure_from_logs_and_report(self):
    client, mock_bq = self._client()
    selector = self._selector()
    secret = "golden-answer-secret-bq-7721"
    mock_bq.query.return_value.result.side_effect = RuntimeError(secret)

    with (
        patch.object(
            client,
            "_fetch_filtered_traces",
            return_value=[self._trace(selector)],
        ),
        patch(
            "bigquery_agent_analytics.client.classify_sessions_via_api",
            side_effect=ImportError("genai unavailable"),
        ),
        patch("bigquery_agent_analytics.client.logger") as mock_logger,
    ):
      report = client.evaluate_categorical(
          config=_make_categorical_config(),
          per_session_context={selector: "trusted context"},
      )

    assert report.details["execution_mode"] == "api_unavailable"
    assert secret not in repr(report.details)
    assert secret not in repr(mock_logger.debug.call_args_list)
    assert (
        "identity-bound judge context" in report.details["classify_skip_reason"]
    )


class TestEvaluateCategoricalPersistence:
  """Tests for persist_results flow in evaluate_categorical."""

  def _make_client_with_results(self):
    """Returns a (client, mock_bq) pair where AI.GENERATE returns
    one session with valid classifications."""
    import json

    mock_bq = _mock_bq_client()
    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classifications": json.dumps(
            [
                {"metric_name": "tone", "category": "positive"},
            ]
        ),
    }
    mock_bq.query.return_value.result.return_value = iter([row])
    mock_bq.insert_rows_json.return_value = []  # no errors

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    return client, mock_bq

  def test_persist_disabled_by_default(self):
    """When persist_results=False (default), no DDL or insert calls."""
    client, mock_bq = self._make_client_with_results()
    config = _make_categorical_config()
    report = client.evaluate_categorical(config=config)

    # Only one query call: the AI.GENERATE query.
    assert mock_bq.query.call_count == 1
    mock_bq.insert_rows_json.assert_not_called()
    assert "persisted" not in report.details

  def test_persist_creates_table_and_inserts(self):
    """When persist_results=True, DDL and insert_rows_json are called."""
    client, mock_bq = self._make_client_with_results()
    # DDL query returns immediately.
    ddl_result = MagicMock()
    ai_result = MagicMock()
    ai_result.result.return_value = (
        mock_bq.query.return_value.result.return_value
    )

    import json

    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classifications": json.dumps(
            [
                {"metric_name": "tone", "category": "positive"},
            ]
        ),
    }

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        # AI.GENERATE query.
        result.result.return_value = iter([row])
      else:
        # DDL query.
        result.result.return_value = None
      return result

    mock_bq.query.side_effect = query_side_effect

    client.endpoint = "gemini-2.5-pro"
    config = _make_categorical_config(
        endpoint=_make_categorical_config().endpoint,
        persist_results=True,
        results_table="my_results",
    )
    report = client.evaluate_categorical(config=config)

    # AI.GENERATE, CREATE TABLE, then every idempotent additive migration.
    assert mock_bq.query.call_count == 2 + len(CATEGORICAL_RESULTS_MIGRATIONS)
    ddl_sql = mock_bq.query.call_args_list[1][0][0]
    assert "CREATE TABLE IF NOT EXISTS" in ddl_sql
    assert "my_results" in ddl_sql
    assert all(
        "ADD COLUMN IF NOT EXISTS" in call.args[0]
        for call in mock_bq.query.call_args_list[2:]
    )

    # insert_rows_json called with flattened rows.
    mock_bq.insert_rows_json.assert_called_once()
    table_ref = mock_bq.insert_rows_json.call_args[0][0]
    assert "my_results" in table_ref
    rows = mock_bq.insert_rows_json.call_args[0][1]
    assert len(rows) == 1
    assert rows[0]["session_id"] == "s1"
    assert rows[0]["metric_name"] == "tone"
    assert rows[0]["category"] == "positive"
    assert rows[0]["endpoint"] == config.endpoint

    assert report.details["persisted"] is True
    assert report.details["persisted_rows"] == 1

  def test_persist_uses_default_table_name(self):
    """When results_table is None, uses the default table name."""
    client, mock_bq = self._make_client_with_results()

    import json

    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classifications": json.dumps(
            [
                {"metric_name": "tone", "category": "positive"},
            ]
        ),
    }

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        result.result.return_value = iter([row])
      else:
        result.result.return_value = None
      return result

    mock_bq.query.side_effect = query_side_effect

    config = _make_categorical_config(persist_results=True)
    report = client.evaluate_categorical(config=config)

    table_ref = mock_bq.insert_rows_json.call_args[0][0]
    assert "categorical_results" in table_ref

  def test_persist_failure_sets_error_details(self):
    """When insert fails, report should have persisted=False."""
    client, mock_bq = self._make_client_with_results()

    import json

    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classifications": json.dumps(
            [
                {"metric_name": "tone", "category": "positive"},
            ]
        ),
    }

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        result.result.return_value = iter([row])
      else:
        result.result.return_value = None
      return result

    mock_bq.query.side_effect = query_side_effect
    mock_bq.insert_rows_json.return_value = [{"errors": "some error"}]

    config = _make_categorical_config(
        persist_results=True,
        results_table="my_results",
    )
    report = client.evaluate_categorical(config=config)

    assert report.details["persisted"] is False
    assert "persist_error" in report.details

  def test_persist_ddl_failure_sets_error_details(self):
    """When DDL fails, report should have persisted=False."""
    client, mock_bq = self._make_client_with_results()

    import json

    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classifications": json.dumps(
            [
                {"metric_name": "tone", "category": "positive"},
            ]
        ),
    }

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        result.result.return_value = iter([row])
      else:
        result.result.side_effect = Exception("Permission denied")
      return result

    mock_bq.query.side_effect = query_side_effect

    config = _make_categorical_config(
        persist_results=True,
        results_table="my_results",
    )
    report = client.evaluate_categorical(config=config)

    assert report.details["persisted"] is False
    assert "Permission denied" in report.details["persist_error"]

  def test_persist_skipped_on_empty_results(self):
    """When no sessions to persist, skip with a note."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(
        persist_results=True,
        results_table="my_results",
    )
    report = client.evaluate_categorical(config=config)

    assert report.details["persisted"] is False
    assert report.details["persist_note"] == "no sessions to persist"
    mock_bq.insert_rows_json.assert_not_called()


# ------------------------------------------------------------------ #
# AI.CLASSIFY in evaluate_categorical                                  #
# ------------------------------------------------------------------ #


class TestEvaluateCategoricalAiClassify:
  """Tests for AI.CLASSIFY integration in evaluate_categorical."""

  def test_ai_classify_used_when_no_justification(self):
    """When include_justification=False, SQL should use AI.CLASSIFY."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=False)
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "AI.CLASSIFY" in sql
    assert report.details["execution_mode"] == "ai_classify"

  def test_ai_classify_skipped_when_justification_true(self):
    """When include_justification=True, SQL should use AI.GENERATE."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=True)
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "AI.GENERATE" in sql
    assert "AI.CLASSIFY" not in sql
    assert report.details["execution_mode"] == "ai_generate"

  def test_ai_classify_failure_falls_back_to_ai_generate(self):
    """When AI.CLASSIFY fails, should fall back to AI.GENERATE."""
    mock_bq = _mock_bq_client()

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] == 1:
        # AI.CLASSIFY fails.
        result.result.side_effect = Exception("AI.CLASSIFY not available")
      else:
        # AI.GENERATE succeeds.
        result.result.return_value = iter([])
      return result

    mock_bq.query.side_effect = query_side_effect

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=False)
    report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "ai_generate"
    assert (
        "AI.CLASSIFY not available"
        in report.details["classify_fallback_reason"]
    )

  def test_ai_classify_and_generate_both_fail_falls_back_to_api(self):
    """When both AI.CLASSIFY and AI.GENERATE fail, falls back to API."""
    mock_bq = _mock_bq_client()

    call_count = [0]

    def query_side_effect(*args, **kwargs):
      call_count[0] += 1
      result = MagicMock()
      if call_count[0] <= 2:
        # AI.CLASSIFY and AI.GENERATE both fail.
        result.result.side_effect = Exception(f"step {call_count[0]} failed")
      else:
        # Transcript fetch for API fallback succeeds.
        result.result.return_value = iter(
            [{"session_id": "s1", "transcript": "USER: Hello"}]
        )
      return result

    mock_bq.query.side_effect = query_side_effect

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=False)

    with patch(
        "bigquery_agent_analytics.client.classify_sessions_via_api",
    ) as mock_api:
      from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
      from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

      async def fake_api(transcripts, config, endpoint):
        return [
            CategoricalSessionResult(
                session_id="s1",
                metrics=[
                    CategoricalMetricResult(
                        metric_name=m.name,
                        category=m.categories[0].name,
                    )
                    for m in config.metrics
                ],
            )
        ]

      mock_api.side_effect = fake_api
      report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "api_fallback"

  def test_ai_classify_persists_correct_execution_mode(self):
    """execution_mode should be 'ai_classify' when AI.CLASSIFY succeeds."""
    mock_bq = _mock_bq_client()
    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classify_0": "positive",
    }
    mock_bq.query.return_value.result.return_value = iter([row])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=False)
    report = client.evaluate_categorical(config=config)

    assert report.details["execution_mode"] == "ai_classify"
    assert report.total_sessions == 1

  def test_ai_classify_null_tracked_separately_from_parse_errors(self):
    """NULL results from AI.CLASSIFY should be tracked as
    classify_null_count, not as parse_errors."""
    mock_bq = _mock_bq_client()
    row = {
        "session_id": "s1",
        "transcript": "USER: Hello",
        "classify_0": None,
    }
    mock_bq.query.return_value.result.return_value = iter([row])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    config = _make_categorical_config(include_justification=False)
    report = client.evaluate_categorical(config=config)

    assert report.details["classify_null_count"] == 1
    # NULL is not a parse error — it's an execution failure.
    assert report.details["parse_errors"] == 0

  def test_ai_generate_fallback_uses_connection_id(self):
    """connection_id should appear in AI.GENERATE SQL when set."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        connection_id="proj.us.conn",
    )
    config = _make_categorical_config(include_justification=True)
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "connection_id => 'proj.us.conn'" in sql

  def test_config_connection_id_overrides_client(self):
    """config.connection_id should take precedence over client."""
    mock_bq = _mock_bq_client()
    mock_bq.query.return_value.result.return_value = iter([])
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        connection_id="proj.us.client_conn",
    )
    config = _make_categorical_config(
        include_justification=False,
        connection_id="proj.us.config_conn",
    )
    report = client.evaluate_categorical(config=config)

    sql = mock_bq.query.call_args[0][0]
    assert "proj.us.config_conn" in sql
    assert "proj.us.client_conn" not in sql


# ------------------------------------------------------------------ #
# create_categorical_views                                             #
# ------------------------------------------------------------------ #


class TestCreateCategoricalViews:

  def test_delegates_to_view_manager(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with patch(
        "bigquery_agent_analytics.categorical_views.CategoricalViewManager"
    ) as mock_cls:
      vm = MagicMock()
      vm.create_all_views.return_value = {
          "categorical_results_latest": "categorical_results_latest",
      }
      mock_cls.return_value = vm

      result = client.create_categorical_views()

      mock_cls.assert_called_once_with(
          project_id="proj",
          dataset_id="ds",
          results_table="categorical_results",
          view_prefix="",
          location=None,
          bq_client=mock_bq,
      )
      assert "categorical_results_latest" in result

  def test_custom_table_and_prefix(self):
    mock_bq = _mock_bq_client()
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with patch(
        "bigquery_agent_analytics.categorical_views.CategoricalViewManager"
    ) as mock_cls:
      vm = MagicMock()
      vm.create_all_views.return_value = {}
      mock_cls.return_value = vm

      client.create_categorical_views(
          results_table="my_results",
          view_prefix="adk_",
      )

      call_kwargs = mock_cls.call_args[1]
      assert call_kwargs["results_table"] == "my_results"
      assert call_kwargs["view_prefix"] == "adk_"


# ------------------------------------------------------------------ #
# PerformanceEvaluator Integration                                     #
# ------------------------------------------------------------------ #


class TestPerformanceEvaluatorClient:
  """Integration tests for Client evaluate with PerformanceEvaluator."""

  @patch(
      "bigquery_agent_analytics.performance_evaluator.PerformanceEvaluator.evaluate_session"
  )
  def test_evaluate_with_performance_evaluator(self, mock_eval):
    from bigquery_agent_analytics.performance_evaluator import EvalStatus
    from bigquery_agent_analytics.performance_evaluator import EvaluationResult
    from bigquery_agent_analytics.performance_evaluator import PerformanceEvaluator

    mock_bq = _mock_bq_client()
    # Evaluation receives the scoped event population, not bare session IDs.
    mock_rows = [
        _make_mock_row(row)
        for sid in ("sess-1", "sess-2")
        for row in _make_event_rows(session_id=sid)
    ]
    mock_job = MagicMock()
    mock_job.result.return_value = mock_rows
    mock_bq.query.return_value = mock_job

    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )

    mock_eval.return_value = EvaluationResult(
        session_id="sess-1",
        eval_status=EvalStatus.PASSED,
        scores={"trajectory_exact_match": 1.0},
        llm_judge_feedback="Perfect",
    )

    evaluator = PerformanceEvaluator(project_id="proj", dataset_id="ds")
    report = client.evaluate(evaluator=evaluator)

    assert report.total_sessions == 2
    assert report.passed_sessions == 2
    assert report.details["execution_mode"] == "performance_evaluator"
    assert report.aggregate_scores == {"trajectory_exact_match": 1.0}
    assert mock_eval.await_count == 2
    assert all(
        isinstance(call.kwargs["trace"], Trace)
        for call in mock_eval.await_args_list
    )


class TestEventsTableNotFound:
  """Issue #485: a wrong table_id or location must say so.

  BigQuery answers a read against a table that does not exist as
  configured with a bare NotFound. Before this, the only earlier signal
  was the swallowed schema-verification warning, which reads like an
  auth problem. The typed error names the table and the location and
  says which constructor arguments to check.
  """

  @staticmethod
  def _client_whose_queries_are_not_found(**kwargs):
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.agent_events was not found in location US"
    )
    return Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
        **kwargs,
    )

  def test_get_trace_names_table_and_location(self):
    client = self._client_whose_queries_are_not_found(location="US")
    with pytest.raises(EventsTableNotFoundError) as excinfo:
      client.get_trace("trace-1")
    message = str(excinfo.value)
    assert "proj.ds.agent_events" in message
    assert "location=US" in message
    assert "table_id=" in message and "location=" in message

  def test_list_traces_names_table_and_location(self):
    client = self._client_whose_queries_are_not_found()
    with pytest.raises(EventsTableNotFoundError) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    message = str(excinfo.value)
    assert "proj.ds.agent_events" in message
    assert "client default" in message

  def test_typed_error_is_still_a_not_found(self):
    """Callers already catching NotFound keep working."""
    client = self._client_whose_queries_are_not_found()
    with pytest.raises(gcp_exceptions.NotFound):
      client.get_trace("trace-1")

  def test_other_errors_pass_through_unchanged(self):
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = gcp_exceptions.Forbidden("no access")
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.Forbidden):
      client.get_trace("trace-1")

  def test_override_table_is_the_one_named(self):
    """Evaluation paths may read a different table than the constructor's.

    The diagnostic must name the table that was actually queried, or it
    sends the user to change a constructor argument that is not the
    problem.
    """
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.golden_events was not found in location US"
    )
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(EventsTableNotFoundError) as excinfo:
      client.evaluate(PerformanceEvaluator(), dataset="golden_events")
    message = str(excinfo.value)
    assert "proj.ds.golden_events" in message
    assert "proj.ds.agent_events" not in message
    assert excinfo.value.table_ref == "proj.ds.golden_events"

  def test_job_not_found_is_not_translated(self):
    """BigQuery also answers NotFound for a missing job or a job-location
    mismatch; those are not a missing events table and must pass through
    as the original exception."""
    mock_bq = _mock_bq_client()
    original = gcp_exceptions.NotFound("Not found: Job proj:US.query_job_123")
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.NotFound) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    assert excinfo.value is original
    assert not isinstance(excinfo.value, EventsTableNotFoundError)

  def test_missing_dataset_is_translated(self):
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = gcp_exceptions.NotFound(
        "Not found: Dataset proj:ds was not found in location US"
    )
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(EventsTableNotFoundError):
      client.get_trace("trace-1")

  def test_structured_metadata_is_preserved(self):
    """Handlers that read NotFound.errors/details/response keep their data."""
    mock_bq = _mock_bq_client()
    response = MagicMock(name="http_response")
    original = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.agent_events was not found in location US",
        errors=[{"reason": "notFound", "message": "Not found: Table"}],
        details=["detail-1"],
        response=response,
    )
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(EventsTableNotFoundError) as excinfo:
      client.get_trace("trace-1")
    wrapped = excinfo.value
    assert wrapped.errors == original.errors
    assert wrapped.details == original.details
    assert wrapped.response is response
    assert wrapped.code == original.code
    assert wrapped.__cause__ is original

  def test_schema_warning_names_the_table_and_the_fix(self, caplog):
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = RuntimeError("metadata server unreachable")
    with caplog.at_level("WARNING", logger="bigquery_agent_analytics"):
      Client(project_id="proj", dataset_id="ds", bq_client=mock_bq)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "proj.ds.agent_events" in text
    assert "RuntimeError" in text
    assert "table_id=" in text and "location=" in text

  def test_table_prefix_collision_is_not_translated(self):
    """A longer table name that shares a prefix must not be treated as
    the configured source (e.g. agent_events_archive vs agent_events)."""
    mock_bq = _mock_bq_client()
    original = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.agent_events_archive was not found"
        " in location US"
    )
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.NotFound) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    assert excinfo.value is original
    assert not isinstance(excinfo.value, EventsTableNotFoundError)

  def test_dataset_prefix_collision_is_not_translated(self):
    """A longer dataset name that shares a prefix must not be treated
    as the configured dataset (e.g. ds_archive vs ds)."""
    mock_bq = _mock_bq_client()
    original = gcp_exceptions.NotFound(
        "Not found: Dataset proj:ds_archive was not found in location US"
    )
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.NotFound) as excinfo:
      client.get_trace("trace-1")
    assert excinfo.value is original
    assert not isinstance(excinfo.value, EventsTableNotFoundError)

  def test_case_distinct_table_name_is_not_translated(self):
    """Case-sensitive datasets can hold both agent_events and
    AGENT_EVENTS; lowercasing must not conflate them."""
    mock_bq = _mock_bq_client()
    original = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.AGENT_EVENTS was not found in location US"
    )
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.NotFound) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    assert excinfo.value is original
    assert not isinstance(excinfo.value, EventsTableNotFoundError)

  def test_table_name_with_spaces_suffix_is_not_translated(self):
    """A table name that shares a prefix then a space must not be
    treated as the configured source (e.g. 'agent_events archive'
    vs agent_events). BigQuery permits spaces in table names."""
    mock_bq = _mock_bq_client()
    original = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.agent_events archive was not found"
        " in location US"
    )
    mock_bq.query.side_effect = original
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(gcp_exceptions.NotFound) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    assert excinfo.value is original
    assert not isinstance(excinfo.value, EventsTableNotFoundError)

  def test_table_name_with_spaces_exact_is_translated(self):
    """When the configured table_id itself contains spaces, an exact
    missing-table NotFound must still become EventsTableNotFoundError."""
    mock_bq = _mock_bq_client()
    mock_bq.query.side_effect = gcp_exceptions.NotFound(
        "Not found: Table proj:ds.agent_events archive was not found"
        " in location US"
    )
    client = Client(
        project_id="proj",
        dataset_id="ds",
        table_id="agent_events archive",
        verify_schema=False,
        bq_client=mock_bq,
    )
    with pytest.raises(EventsTableNotFoundError) as excinfo:
      client.list_traces(TraceFilter(limit=1))
    message = str(excinfo.value)
    assert "proj.ds.agent_events archive" in message
    assert "table_id=" in message


_GLOBAL_URL = (
    "https://aiplatform.googleapis.com/v1/projects/test-project/"
    "locations/global/publishers/google/models/gemini-3.8-flash"
)

# `analytics` as a whole name next to a qualifier dot on either side,
# quoted or not (hyphens count as part of a name, as in project IDs): a
# dataset reference in the SQL would tie the job to the dataset location.
_ANALYTICS_DATASET_QUALIFIER_RE = re.compile(
    r"(?:\.\s*`?analytics(?![A-Za-z0-9_-])|"
    r"(?<![A-Za-z0-9_-])`?analytics`?\s*\.)",
    re.IGNORECASE,
)


class TestDefaultEndpointInSql:
  """The endpoint each AI.GENERATE caller puts in its SQL, by location."""

  @staticmethod
  def _client(location, dataset_location=None, bq_location=None):
    bq_client = MagicMock()
    bq_client.query.return_value.result.return_value = []
    bq_client.get_dataset.return_value.location = dataset_location
    if bq_location is not None:
      bq_client.location = bq_location
    return Client(
        project_id="test-project",
        dataset_id="analytics",
        verify_schema=False,
        location=location,
        bq_client=bq_client,
    )

  @staticmethod
  def _judge(client):
    judge = LLMAsJudge.correctness()
    client._ai_generate_judge(
        judge, judge._criteria[0], "agent_events", "TRUE", []
    )
    return client.bq_client.query.call_args.args[0]

  @staticmethod
  def _facets(client):
    asyncio.run(
        client._extract_facets_ai_generate(
            "agent_events", ["s1"], client.endpoint
        )
    )
    return client.bq_client.query.call_args.args[0]

  @staticmethod
  def _failure_judge(client):
    return BigQueryJudgeBackend.from_client(client).query()

  @staticmethod
  def _question_distribution(client):
    client.deep_analysis(
        configuration=AnalysisConfig(mode="auto_group_using_semantics")
    )
    return client.bq_client.query.call_args_list[0].args[0]

  @pytest.mark.parametrize(
      "path",
      ["_judge", "_facets", "_failure_judge", "_question_distribution"],
  )
  @pytest.mark.parametrize(
      "location, dataset_location, expected",
      [
          ("asia-south1", None, _GLOBAL_URL),
          ("us-central1", None, "gemini-3.8-flash"),
          (None, "asia-south1", _GLOBAL_URL),
          (None, "US", "gemini-3.8-flash"),
      ],
  )
  def test_sql_endpoint(self, path, location, dataset_location, expected):
    client = self._client(location, dataset_location)

    sql = getattr(self, path)(client)

    assert f"endpoint => '{expected}'" in sql

  @pytest.mark.parametrize(
      "path",
      ["_judge", "_facets", "_failure_judge", "_question_distribution"],
  )
  @pytest.mark.parametrize(
      "location, bq_location, expected",
      [
          (None, "asia-south1", _GLOBAL_URL),
          ("US", "asia-south1", _GLOBAL_URL),
          ("asia-south1", "US", "gemini-3.8-flash"),
          ("EU", "asia-south1", _GLOBAL_URL),
          ("asia-south1", "EU", "gemini-3.8-flash"),
      ],
  )
  def test_sql_endpoint_follows_bq_client_location(
      self, path, location, bq_location, expected
  ):
    """The job runs where the injected client says, on every SQL path."""
    client = self._client(location, bq_location=bq_location)

    sql = getattr(self, path)(client)

    assert f"endpoint => '{expected}'" in sql
    client.bq_client.get_dataset.assert_not_called()

  def test_judge_output_cap_leaves_room_for_thinking(self):
    assert '"maxOutputTokens": 2048' in self._judge(self._client("US"))

  @pytest.mark.parametrize(
      "sql, expected_match",
      [
          pytest.param(
              "FROM test-project.analytics",
              True,
              id="dataset_only_unquoted",
          ),
          pytest.param(
              "FROM `test-project.analytics`",
              True,
              id="dataset_only_quoted_path",
          ),
          pytest.param(
              "FROM `test-project`.`analytics`",
              True,
              id="dataset_only_separate_quotes",
          ),
          pytest.param(
              "FROM test-project.analytics .agent_events",
              True,
              id="spaced_dot_unquoted",
          ),
          pytest.param(
              "FROM `test-project.analytics` .`agent_events`",
              True,
              id="spaced_dot_quoted_path",
          ),
          pytest.param(
              "FROM analytics .agent_events",
              True,
              id="spaced_dot_two_part",
          ),
          pytest.param(
              "FROM test-project.analytics.agent_events",
              True,
              id="three_part_unquoted",
          ),
          pytest.param(
              "FROM `test-project`.`analytics`.agent_events",
              True,
              id="three_part_separate_quotes",
          ),
          pytest.param(
              "FROM analytics.agent_events",
              True,
              id="two_part_unquoted",
          ),
          pytest.param(
              "FROM `analytics`.agent_events",
              True,
              id="two_part_quoted_dataset",
          ),
          pytest.param(
              "FROM ANALYTICS.AGENT_EVENTS",
              True,
              id="uppercase",
          ),
          pytest.param(
              "FROM UNNEST(@judge_inputs)",
              False,
              id="judge_unnest",
          ),
          pytest.param(
              "FROM my_analytics.agent_events",
              False,
              id="dataset_suffix",
          ),
          pytest.param(
              "FROM analytics_v2.agent_events",
              False,
              id="dataset_version_suffix",
          ),
          pytest.param(
              "FROM `analytics-v2`.t",
              False,
              id="hyphenated_quoted_dataset",
          ),
          pytest.param(
              "FROM `test-project.analytics-v2`",
              False,
              id="hyphenated_dataset_after_dot",
          ),
          pytest.param(
              "FROM acme-analytics.ds.t",
              False,
              id="hyphenated_project_suffix",
          ),
          pytest.param("SELECT 'analytics'", False, id="bare_string_literal"),
          pytest.param("SELECT analytics_score", False, id="column_name"),
          pytest.param(
              "The analytics output has no dataset reference",
              False,
              id="prose_without_dot",
          ),
      ],
  )
  def test_analytics_dataset_qualifier_pattern(self, sql, expected_match):
    assert bool(_ANALYTICS_DATASET_QUALIFIER_RE.search(sql)) is expected_match

  def test_dataset_free_failure_judge_keeps_default_job_location(self):
    """No client location: global endpoint, no job location.

    Pins what the _ai_endpoint_location docstring describes for a query
    with no dataset reference. Explicit per-job location (#775) should
    update this test on purpose.
    """
    bq_client = make_bq_client(
        "test-project", location=None, credentials=AnonymousCredentials()
    )
    bq_client.get_dataset = MagicMock()
    bq_client.get_dataset.return_value.location = "asia-south1"
    client = Client(
        project_id="test-project",
        dataset_id="analytics",
        verify_schema=False,
        location=None,
        bq_client=bq_client,
    )
    request = JudgeRequest(
        key="one", system="system", prompt="prompt", output_schema={}
    )

    # Patch the base class so the SDK's labeled query() wrapper still runs.
    with patch.object(bigquery.Client, "query") as query:
      query.return_value.result.return_value = []
      BigQueryJudgeBackend.from_client(client).complete([request])

    sql = query.call_args.args[0]
    assert "FROM UNNEST(@judge_inputs)" in sql
    assert not _ANALYTICS_DATASET_QUALIFIER_RE.search(sql)
    assert f"endpoint => '{_GLOBAL_URL}'" in sql
    assert "location" not in query.call_args.kwargs
    assert bq_client.location is None
    bq_client.get_dataset.assert_called_once_with("test-project.analytics")


_SHORT_NAME = "gemini-3.8-flash"

# evaluate_categorical() runs AI.CLASSIFY without a justification and
# AI.GENERATE with one; both name the endpoint in their SQL.
_BOTH_CATEGORICAL_PATHS = pytest.mark.parametrize(
    "include_justification",
    [
        pytest.param(False, id="ai_classify"),
        pytest.param(True, id="ai_generate"),
    ],
)


class TestCategoricalEndpointLocation:
  """evaluate_categorical() names the endpoint for where its job runs.

  ``Client`` submits queries without a per-job location, so BigQuery runs
  them in the BigQuery client's own ``location`` when it has one, ahead of
  ``Client(location=...)`` and of the dataset's location (#755).
  """

  @staticmethod
  def _labeled_bq_client(location):
    """A ``make_bq_client`` client whose calls never leave the process."""
    bq_client = make_bq_client(
        "test-project", location=location, credentials=AnonymousCredentials()
    )
    bq_client.query = MagicMock()
    bq_client.query.return_value.result.return_value = []
    # A caller may lack bigquery.datasets.get, so the lookup has to be
    # unnecessary, not merely survivable.
    bq_client.get_dataset = MagicMock(
        side_effect=gcp_exceptions.Forbidden("bigquery.datasets.get denied")
    )
    return bq_client

  @staticmethod
  def _mock_bq_client(dataset_location=None, **attributes):
    """A mock client; ``location=...`` gives it one, else it is a mock."""
    bq_client = MagicMock(**attributes)
    bq_client.query.return_value.result.return_value = []
    bq_client.get_dataset.return_value.location = dataset_location
    return bq_client

  @staticmethod
  def _client(bq_client, location=None):
    return Client(
        project_id="test-project",
        dataset_id="analytics",
        verify_schema=False,
        location=location,
        bq_client=bq_client,
    )

  @staticmethod
  def _sql(client, include_justification, **config):
    """The statement evaluate_categorical() sent on the expected path."""
    report = client.evaluate_categorical(
        config=_make_categorical_config(
            include_justification=include_justification, **config
        )
    )
    sql = client.bq_client.query.call_args.args[0]
    # A failed statement falls back silently, so pin the path that ran.
    if include_justification:
      assert report.details["execution_mode"] == "ai_generate"
      assert "AI.GENERATE" in sql
      assert "AI.CLASSIFY" not in sql
    else:
      assert report.details["execution_mode"] == "ai_classify"
      assert "AI.CLASSIFY" in sql
    return sql

  @_BOTH_CATEGORICAL_PATHS
  @pytest.mark.parametrize(
      "bq_location, expected",
      [("asia-south1", _GLOBAL_URL), ("US", _SHORT_NAME)],
  )
  def test_make_bq_client_location_decides_endpoint(
      self, bq_location, expected, include_justification
  ):
    """The documented setup: a location only on the make_bq_client client."""
    bq_client = self._labeled_bq_client(bq_location)
    client = self._client(bq_client)

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{expected}'" in sql
    bq_client.get_dataset.assert_not_called()

  @_BOTH_CATEGORICAL_PATHS
  @pytest.mark.parametrize(
      "location, bq_location, expected",
      [
          ("US", "asia-south1", _GLOBAL_URL),
          ("asia-south1", "US", _SHORT_NAME),
          ("EU", "asia-south1", _GLOBAL_URL),
          ("asia-south1", "EU", _SHORT_NAME),
      ],
  )
  def test_categorical_endpoint_location_disagreement(
      self, location, bq_location, expected, include_justification
  ):
    """The job runs where the injected client says, not Client.location."""
    bq_client = self._labeled_bq_client(bq_location)
    client = self._client(bq_client, location=location)

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{expected}'" in sql
    assert ("locations/global" in sql) is (expected == _GLOBAL_URL)
    bq_client.get_dataset.assert_not_called()

  @_BOTH_CATEGORICAL_PATHS
  def test_bq_client_without_location_uses_client_location(
      self, include_justification
  ):
    bq_client = self._labeled_bq_client(None)
    assert bq_client.location is None
    client = self._client(bq_client, location="asia-south1")

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{_GLOBAL_URL}'" in sql
    bq_client.get_dataset.assert_not_called()

  @_BOTH_CATEGORICAL_PATHS
  @pytest.mark.parametrize(
      "location, bq_attributes, expected",
      [
          # MagicMock().location is itself a mock, not a location.
          pytest.param("asia-south1", {}, _GLOBAL_URL, id="mock-mumbai"),
          pytest.param("us-central1", {}, _SHORT_NAME, id="mock-us-central1"),
          pytest.param(
              "asia-south1", {"location": None}, _GLOBAL_URL, id="none"
          ),
          pytest.param(
              "asia-south1", {"location": ""}, _GLOBAL_URL, id="empty"
          ),
          pytest.param(
              "asia-south1", {"location": "   "}, _GLOBAL_URL, id="blank"
          ),
      ],
  )
  def test_bq_client_location_that_names_no_location_is_skipped(
      self, location, bq_attributes, expected, include_justification
  ):
    bq_client = self._mock_bq_client(**bq_attributes)
    client = self._client(bq_client, location=location)

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{expected}'" in sql
    bq_client.get_dataset.assert_not_called()

  @_BOTH_CATEGORICAL_PATHS
  def test_padded_mixed_case_bq_client_location_is_recognized(
      self, include_justification
  ):
    bq_client = self._mock_bq_client(location=" ASIA-SOUTH1 ")
    client = self._client(bq_client)

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{_GLOBAL_URL}'" in sql
    assert client._ai_endpoint_location(_SHORT_NAME) == "ASIA-SOUTH1"
    bq_client.get_dataset.assert_not_called()

  @_BOTH_CATEGORICAL_PATHS
  @pytest.mark.parametrize(
      "location, bq_attributes, dataset_location, expected",
      [
          pytest.param(
              None, {"location": None}, "asia-south1", _GLOBAL_URL, id="mumbai"
          ),
          pytest.param(None, {}, "US", _SHORT_NAME, id="us"),
          pytest.param(
              "   ",
              {"location": None},
              "asia-south1",
              _GLOBAL_URL,
              id="blank-client-location",
          ),
          pytest.param(
              None,
              {"location": None},
              " asia-south1 ",
              _GLOBAL_URL,
              id="padded-dataset-location",
          ),
      ],
  )
  def test_dataset_location_is_the_last_resort_and_looked_up_once(
      self,
      location,
      bq_attributes,
      dataset_location,
      expected,
      include_justification,
  ):
    bq_client = self._mock_bq_client(
        dataset_location=dataset_location, **bq_attributes
    )
    client = self._client(bq_client, location=location)

    first = self._sql(client, include_justification)
    second = self._sql(client, include_justification)

    assert f"endpoint => '{expected}'" in first
    assert f"endpoint => '{expected}'" in second
    bq_client.get_dataset.assert_called_once_with("test-project.analytics")

  @_BOTH_CATEGORICAL_PATHS
  def test_failed_dataset_lookup_keeps_the_short_name(
      self, include_justification
  ):
    bq_client = self._mock_bq_client(location=None)
    bq_client.get_dataset.side_effect = gcp_exceptions.Forbidden("denied")
    client = self._client(bq_client)

    sql = self._sql(client, include_justification)

    assert f"endpoint => '{_SHORT_NAME}'" in sql
    bq_client.get_dataset.assert_called_once_with("test-project.analytics")

  @_BOTH_CATEGORICAL_PATHS
  @pytest.mark.parametrize("endpoint", ["gemini-2.5-flash", _GLOBAL_URL])
  def test_endpoint_with_one_form_skips_the_dataset_lookup(
      self, endpoint, include_justification
  ):
    bq_client = self._mock_bq_client(
        dataset_location="asia-south1", location=None
    )
    client = self._client(bq_client)

    sql = self._sql(client, include_justification, endpoint=endpoint)

    assert f"endpoint => '{endpoint}'" in sql
    assert client._ai_endpoint_location(endpoint) is None
    bq_client.get_dataset.assert_not_called()

  def test_resolving_does_not_build_the_lazy_bq_client(self):
    client = Client(
        project_id="test-project",
        dataset_id="analytics",
        verify_schema=False,
        location="asia-south1",
    )

    assert client._resolve_ai_endpoint(_SHORT_NAME) == _GLOBAL_URL
    assert client._bq_client is None

  def test_bq_client_location_is_read_on_every_call(self):
    """A location the client gets later wins over the cached dataset's."""
    bq_client = self._mock_bq_client(dataset_location="US", location=None)
    client = self._client(bq_client)
    assert client._resolve_ai_endpoint(_SHORT_NAME) == _SHORT_NAME

    bq_client.location = "asia-south1"

    assert client._resolve_ai_endpoint(_SHORT_NAME) == _GLOBAL_URL
    bq_client.get_dataset.assert_called_once_with("test-project.analytics")
