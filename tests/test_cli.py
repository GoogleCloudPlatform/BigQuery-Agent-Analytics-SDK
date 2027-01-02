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

"""Tests for the bq-agent-sdk CLI."""

from datetime import datetime
from datetime import timezone
import json
import os
import re
from unittest.mock import MagicMock
from unittest.mock import patch

from google.api_core.exceptions import BadRequest
from google.api_core.exceptions import Forbidden
import pytest
from typer.testing import CliRunner

from bigquery_agent_analytics.cli import _emit_evaluate_failures
from bigquery_agent_analytics.cli import app
from bigquery_agent_analytics.evaluators import EvaluationReport
from bigquery_agent_analytics.evaluators import LLMAsJudge
from bigquery_agent_analytics.evaluators import SessionScore
from bigquery_agent_analytics.feedback import DriftReport
from bigquery_agent_analytics.feedback import QuestionDistribution
from bigquery_agent_analytics.insights import AggregatedInsights
from bigquery_agent_analytics.insights import InsightsReport
from bigquery_agent_analytics.insights import SessionMetadata
from bigquery_agent_analytics.system_evaluator import SystemEvaluator
from bigquery_agent_analytics.trace import AmbiguousSessionError
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope
from bigquery_agent_analytics.trace import TraceSelector

runner = CliRunner()

_NOW = datetime(2026, 3, 12, 10, 0, 0, tzinfo=timezone.utc)


def _mock_trace():
  return Trace(
      trace_id="t1",
      session_id="s1",
      spans=[
          Span(
              event_type="LLM_REQUEST",
              agent="bot",
              timestamp=_NOW,
              content={},
              attributes={},
          )
      ],
      start_time=_NOW,
      end_time=_NOW,
      total_latency_ms=200.0,
  )


def _mock_ambiguity():
  identity = TraceIdentity(
      session_id="s1", user_id="private-user", root_agent_name="root"
  )
  return AmbiguousSessionError(
      [
          ResolvedTraceSelector(
              identity=identity,
              scope=TraceScope(custom_labels={"run": "private-v0"}),
          ),
          ResolvedTraceSelector(
              identity=identity,
              scope=TraceScope(custom_labels={"run": "private-v1"}),
          ),
      ]
  )


def _mock_report(passed, total):
  return EvaluationReport(
      dataset="test",
      evaluator_name="latency",
      total_sessions=total,
      passed_sessions=passed,
      failed_sessions=total - passed,
      created_at=_NOW,
      session_scores=[
          SessionScore(
              session_id=f"s{i}",
              scores={"latency": 0.9 if i < passed else 0.3},
              passed=i < passed,
          )
          for i in range(total)
      ],
  )


# ------------------------------------------------------------------ #
# doctor                                                               #
# ------------------------------------------------------------------ #


class TestDoctor:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_doctor_json(self, mock_build):
    client = MagicMock()
    client.doctor.return_value = {
        "status": "OK",
        "event_count": 100,
    }
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "doctor",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["status"] == "OK"
    assert parsed["event_count"] == 100

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_doctor_error_exit_2(self, mock_build):
    mock_build.side_effect = RuntimeError("connection failed")
    result = runner.invoke(
        app,
        [
            "doctor",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# get-trace                                                            #
# ------------------------------------------------------------------ #


class TestGetTrace:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_by_session_id(self, mock_build):
    client = MagicMock()
    client.get_session_trace.return_value = _mock_trace()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["trace_id"] == "t1"
    assert parsed["session_id"] == "s1"
    client.get_session_trace.assert_called_once_with("s1")

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_by_trace_id(self, mock_build):
    client = MagicMock()
    client.get_trace.return_value = _mock_trace()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--trace-id=t1",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["trace_id"] == "t1"
    client.get_trace.assert_called_once_with("t1")

  def test_get_trace_missing_id_exit_2(self):
    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_text_format(self, mock_build):
    client = MagicMock()
    client.get_session_trace.return_value = _mock_trace()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--format=text",
        ],
    )
    assert result.exit_code == 0
    # Text format for Trace uses render() which includes trace_id
    assert "t1" in result.output

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_with_scalar_selector_pins(self, mock_build):
    client = MagicMock()
    client.get_trace_by_selector.return_value = _mock_trace()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--user-id=alice",
            "--root-agent-name=root",
            "--experiment-id=exp-1",
            "--label=run=v1",
            "--label=slice=3",
            "--scope-signature=v1:signature",
        ],
    )

    assert result.exit_code == 0
    client.get_trace_by_selector.assert_called_once_with(
        TraceSelector(
            session_id="s1",
            user_id="alice",
            root_agent_name="root",
            experiment_id="exp-1",
            custom_labels=[("run", "v1"), ("slice", "3")],
            scope_signature="v1:signature",
        )
    )

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_selector_json_preserves_explicit_null(self, mock_build):
    client = MagicMock()
    client.get_trace_by_selector.return_value = _mock_trace()
    mock_build.return_value = client
    selector_payload = {
        "session_id": "s1",
        "user_id": None,
        "root_agent_name": "root",
        "experiment_id": None,
        "custom_labels": {"run": "v1"},
        "scope_signature": TraceScope(
            custom_labels={"run": "v1"}
        ).scope_signature,
    }

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--selector-json={json.dumps(selector_payload)}",
        ],
    )

    assert result.exit_code == 0
    client.get_trace_by_selector.assert_called_once_with(
        TraceSelector(**selector_payload)
    )

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_allows_conversation_complete_mixed_scope(self, mock_build):
    client = MagicMock()
    client.get_session_trace.return_value = _mock_trace()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--allow-mixed-scope",
        ],
    )

    assert result.exit_code == 0
    client.get_session_trace.assert_called_once_with(
        "s1", allow_mixed_scope=True
    )

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_json_ambiguity_is_actionable(self, mock_build):
    client = MagicMock()
    client.get_session_trace.side_effect = _mock_ambiguity()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--format=json",
        ],
    )

    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["error"] == "ambiguous_session"
    assert payload["candidate_count"] == 2
    assert payload["candidates"][0]["selector"]["session_id"] == "s1"
    assert payload["candidates"][0]["selector"]["user_id"] == "private-user"

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_get_trace_text_ambiguity_stays_redacted(self, mock_build):
    client = MagicMock()
    client.get_session_trace.side_effect = _mock_ambiguity()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--format=text",
        ],
    )

    assert result.exit_code == 2
    assert "Exactly 2 candidates" in result.output
    assert "private-user" not in result.output
    assert "private-v0" not in result.output

  def test_get_trace_rejects_malformed_label(self):
    result = runner.invoke(
        app,
        [
            "get-trace",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--label=missing-separator",
        ],
    )

    assert result.exit_code == 2
    assert "KEY=VALUE" in result.output


# ------------------------------------------------------------------ #
# evaluate                                                             #
# ------------------------------------------------------------------ #


class TestEvaluate:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_latency_pass(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--threshold=5000",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["total_sessions"] == 10
    assert parsed["passed_sessions"] == 10

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_on_failure(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(7, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_emits_failure_lines(self, mock_build):
    """--exit-code failure path emits one FAIL line per failing session.

    Regression guard: prior output did not point the reader at which
    threshold regressed and by how much. The new path stashes the raw
    observed value + budget in ``SessionScore.details`` and prints
    them on stderr before raising Exit(code=1).
    """
    report = EvaluationReport(
        dataset="test",
        evaluator_name="latency_evaluator",
        total_sessions=2,
        passed_sessions=1,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="good",
                scores={"latency": 1.0},
                passed=True,
                details={
                    "metric_latency": {
                        "observed": 1200,
                        "budget": 5000,
                        "threshold": 1.0,
                        "score": 1.0,
                        "passed": True,
                    }
                },
            ),
            SessionScore(
                session_id="bad",
                scores={"latency": 0.0},
                passed=False,
                details={
                    "metric_latency": {
                        "observed": 7500,
                        "budget": 5000,
                        "threshold": 1.0,
                        "score": 0.0,
                        "passed": False,
                    }
                },
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "--exit-code" in combined
    assert "1 session(s) failed" in combined
    assert "FAIL session=bad" in combined
    assert "metric=latency" in combined
    assert "observed=7500" in combined
    assert "budget=5000" in combined
    # Passing sessions must not emit a FAIL line.
    assert "session=good" not in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_emits_fallback_for_custom_metric(
      self, mock_build
  ):
    """Custom metric without observed/budget still gets a FAIL line.

    Regression guard: previously the emitter only printed a line when
    the score was exactly 0.0, so a custom ``add_metric(threshold=0.7)``
    or LLM judge scoring 0.6 for a failing session silently produced
    only the summary header. That left CI logs unhelpful.
    """
    report = EvaluationReport(
        dataset="test",
        evaluator_name="custom_eval",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"helpfulness": 0.6},
                passed=False,
                details={
                    "metric_helpfulness": {
                        "observed": None,
                        "budget": None,
                        "threshold": 0.7,
                        "score": 0.6,
                        "passed": False,
                    }
                },
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL session=bad" in combined
    assert "metric=helpfulness" in combined
    assert "score=0.6" in combined
    assert "threshold=0.7" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_emits_fallback_with_no_details(self, mock_build):
    """Failing session with empty details still emits a FAIL line.

    Safety-net guard: if an upstream evaluator doesn't populate
    per-metric details, we still name the session and metric rather
    than printing only the summary header.
    """
    report = EvaluationReport(
        dataset="test",
        evaluator_name="legacy_eval",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"legacy_metric": 0.3},
                passed=False,
                details={},
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL session=bad" in combined
    assert "metric=legacy_metric" in combined
    assert "score=0.3" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_llm_judge_emits_feedback_snippet(
      self, mock_build
  ):
    """LLM-judge failures expose ``SessionScore.llm_feedback`` in the
    FAIL line as a bounded ``feedback="..."`` snippet.

    Without this, post #2's deterministic FAIL output story carries
    over to LLM-judge, but the differentiator vs. a hand-rolled judge
    ("the score is *explained*") has nothing visible in CI logs.
    """
    report = EvaluationReport(
        dataset="test",
        evaluator_name="correctness_judge",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"correctness": 0.3},
                passed=False,
                details={},
                llm_feedback=(
                    'The agent added "(Design)" to Jordan Lee\'s name, '
                    "which was not present in the user's request or any provided context."
                ),
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--criterion=correctness",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    # Existing fields still present.
    assert "FAIL session=bad" in combined
    assert "metric=correctness" in combined
    assert "score=0.3" in combined
    # Feedback snippet appears, quoted, with the actual justification.
    assert 'feedback="' in combined
    assert "(Design)" in combined
    assert '\\"(Design)\\"' in combined
    assert "Jordan Lee's name" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_llm_judge_truncates_long_feedback(
      self, mock_build
  ):
    """Justifications longer than the snippet bound are truncated with U+2026."""
    long_feedback = "word " * 200  # ~1000 chars
    report = EvaluationReport(
        dataset="test",
        evaluator_name="correctness_judge",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"correctness": 0.0},
                passed=False,
                details={},
                llm_feedback=long_feedback,
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    # Look at the FAIL line itself: feedback="...". The snippet stays
    # under the configured cap (120 chars between the quotes).
    fail_line = next(
        line for line in combined.splitlines() if line.startswith("  FAIL")
    )
    assert 'feedback="' in fail_line
    quoted = fail_line.split('feedback="', 1)[1].rsplit('"', 1)[0]
    assert len(quoted) <= 120
    assert quoted.endswith("\u2026")

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_collapses_newlines_in_feedback(self, mock_build):
    """Multi-line judge feedback collapses to a single CI log line."""
    report = EvaluationReport(
        dataset="test",
        evaluator_name="correctness_judge",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"correctness": 0.2},
                passed=False,
                details={},
                llm_feedback="Line one.\nLine two.\n\nLine three.",
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    fail_line = next(
        line for line in combined.splitlines() if line.startswith("  FAIL")
    )
    quoted = fail_line.split('feedback="', 1)[1].rsplit('"', 1)[0]
    assert "Line one. Line two. Line three." == quoted

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_code_metric_omits_feedback(self, mock_build):
    """Code-based metrics leave llm_feedback empty -> no feedback field."""
    report = EvaluationReport(
        dataset="test",
        evaluator_name="latency_evaluator",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores={"latency": 0.0},
                passed=False,
                details={
                    "metric_latency": {
                        "observed": 7000,
                        "budget": 5000,
                        "threshold": 1.0,
                        "score": 0.0,
                        "passed": False,
                    }
                },
                llm_feedback=None,
            ),
        ],
    )
    client = MagicMock()
    client.evaluate.return_value = report
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "observed=7000" in combined
    assert "budget=5000" in combined
    # No feedback field should be emitted for code-based metrics.
    assert "feedback=" not in combined

  @pytest.mark.parametrize(
      "strict, summary, state, known",
      [
          (False, {"output_tokens": 1_000_000}, "missing_token_counts", "1.25"),
          (True, {}, "missing_token_counts", "0.0"),
          (False, {"input_tokens": -1}, "invalid_telemetry", None),
      ],
  )
  def test_emit_evaluate_failures_includes_cost_state(
      self, capsys, strict, summary, state, known
  ):
    evaluator = SystemEvaluator.cost_per_session(
        fail_on_missing_telemetry=strict
    )
    score = evaluator.evaluate_session({"session_id": "s1", **summary})
    report = EvaluationReport(
        dataset="test",
        evaluator_name="cost_evaluator",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[score],
    )
    _emit_evaluate_failures(report)
    err = capsys.readouterr().err
    assert f"cost_state={state} " in err
    assert "observed=" not in err
    if known is None:
      assert "known_cost_usd=" not in err
    else:
      assert f"known_cost_usd={known} " in err

  def test_emit_evaluate_failures_includes_cache_state(self, capsys):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="context_cache_hit_rate_evaluator",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="cold",
                scores={"context_cache_hit_rate": 0.05},
                passed=False,
                details={
                    "metric_context_cache_hit_rate": {
                        "observed": 0.05,
                        "budget": 0.5,
                        "threshold": 0.5,
                        "score": 0.05,
                        "passed": False,
                        "cache_state": "cold_start",
                    }
                },
            ),
        ],
    )

    _emit_evaluate_failures(report)

    captured = capsys.readouterr()
    assert "metric=context_cache_hit_rate" in captured.err
    assert "cache_state=cold_start" in captured.err

  @staticmethod
  def _unscored_judge_report(scores, feedback="No score in the reply."):
    return EvaluationReport(
        dataset="test",
        evaluator_name="correctness_judge",
        total_sessions=1,
        passed_sessions=0,
        failed_sessions=1,
        created_at=_NOW,
        session_scores=[
            SessionScore(
                session_id="bad",
                scores=scores,
                passed=False,
                details={},
                llm_feedback=feedback,
            ),
        ],
    )

  @pytest.mark.parametrize(
      "threshold_args, threshold_text",
      [([], "threshold=0.5"), (["--threshold=0"], "threshold=0")],
  )
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_names_an_unscored_judge_criterion(
      self, mock_build, threshold_args, threshold_text
  ):
    """A judge criterion with no score gets its own ``unscored`` FAIL line.

    Without it, the session only gets the bare safety-net line, which
    names neither the criterion nor why it failed.
    """
    client = MagicMock()
    client.evaluate.return_value = self._unscored_judge_report({})
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--criterion=correctness",
            "--exit-code",
            *threshold_args,
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert (
        f"  FAIL session=bad metric=correctness unscored {threshold_text}"
        ' feedback="No score in the reply."'
    ) in combined
    assert "no per-metric detail available" not in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_scored_judge_criterion_is_not_unscored(
      self, mock_build
  ):
    client = MagicMock()
    client.evaluate.return_value = self._unscored_judge_report(
        {"correctness": 0.2}, feedback="Wrong answer."
    )
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--criterion=correctness",
            "--exit-code",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL session=bad metric=correctness score=0.2" in combined
    assert "unscored" not in combined

  def test_emit_evaluate_failures_names_each_unscored_criterion(self, capsys):
    report = self._unscored_judge_report(
        {"correctness": 0.2, "helpfulness": 0.9}, feedback=None
    )

    _emit_evaluate_failures(
        report,
        judge_thresholds={
            "correctness": 0.5,
            "helpfulness": 0.5,
            "safety": 0.7,
        },
    )

    fail_lines = self._fail_lines(capsys.readouterr().err)
    # helpfulness scored 0.9 against 0.5, so it passed and gets no line.
    assert fail_lines == [
        "  FAIL session=bad metric=correctness score=0.2 threshold=0.5",
        "  FAIL session=bad metric=safety unscored threshold=0.7",
    ]

  def test_emit_evaluate_failures_unjudged_session_keeps_the_fallback(
      self, capsys
  ):
    report = self._unscored_judge_report({}, feedback=None)
    report.session_scores[0].details = {"evaluation_error": "trace failed"}

    _emit_evaluate_failures(report, judge_thresholds={"correctness": 0.5})

    err = capsys.readouterr().err
    assert "  FAIL session=bad (no per-metric detail available)" in err
    assert "unscored" not in err

  def test_emit_evaluate_failures_reads_recorded_unscored_criteria(
      self, capsys
  ):
    report = self._unscored_judge_report({"correctness": 0.9}, feedback=None)
    report.session_scores[0].details = {"unscored_criteria": ["helpfulness"]}

    _emit_evaluate_failures(report)
    assert self._fail_lines(capsys.readouterr().err) == [
        # Without the judge's thresholds, 0.9 still reads as a possible
        # failure, as it does for any metric with no threshold.
        "  FAIL session=bad metric=correctness score=0.9",
        "  FAIL session=bad metric=helpfulness unscored",
    ]

    _emit_evaluate_failures(
        report, judge_thresholds={"correctness": 0.5, "helpfulness": 0.7}
    )
    assert self._fail_lines(capsys.readouterr().err) == [
        "  FAIL session=bad metric=helpfulness unscored threshold=0.7",
    ]

  @staticmethod
  def _fail_lines(err):
    return [line for line in err.splitlines() if "FAIL" in line]

  @pytest.mark.parametrize(
      "scores, thresholds, expected",
      [
          # A passing criterion at, or above, its threshold gets no line.
          (
              {"correctness": 0.0, "helpfulness": 0.2},
              {"correctness": 0.0, "helpfulness": 0.5},
              ["  FAIL session=bad metric=helpfulness score=0.2 threshold=0.5"],
          ),
          (
              {"correctness": 0.5, "helpfulness": 0.49},
              {"correctness": 0.5, "helpfulness": 0.5},
              [
                  "  FAIL session=bad metric=helpfulness score=0.49"
                  " threshold=0.5"
              ],
          ),
          # A criterion the judge doesn't know keeps the old 1.0 rule.
          (
              {"correctness": 0.2, "extra": 0.9},
              {"correctness": 0.5},
              [
                  "  FAIL session=bad metric=correctness score=0.2"
                  " threshold=0.5",
                  "  FAIL session=bad metric=extra score=0.9",
              ],
          ),
          # A threshold that isn't a finite number isn't used.
          (
              {"correctness": 0.9},
              {"correctness": float("nan")},
              ["  FAIL session=bad metric=correctness score=0.9"],
          ),
          (
              {"correctness": 0.9},
              {"correctness": True},
              ["  FAIL session=bad metric=correctness score=0.9"],
          ),
      ],
      ids=["zero-threshold", "boundary", "unknown-metric", "nan", "bool"],
  )
  def test_emit_evaluate_failures_checks_scored_judge_criteria_against_thresholds(
      self, capsys, scores, thresholds, expected
  ):
    report = self._unscored_judge_report(scores, feedback=None)

    _emit_evaluate_failures(report, judge_thresholds=thresholds)

    assert self._fail_lines(capsys.readouterr().err) == expected

  @pytest.mark.parametrize(
      "threshold",
      [float("nan"), float("inf"), True],
      ids=["nan", "inf", "bool"],
  )
  def test_emit_evaluate_failures_unscored_line_skips_an_unusable_threshold(
      self, capsys, threshold
  ):
    report = self._unscored_judge_report({}, feedback=None)

    _emit_evaluate_failures(report, judge_thresholds={"correctness": threshold})

    assert self._fail_lines(capsys.readouterr().err) == [
        "  FAIL session=bad metric=correctness unscored",
    ]

  def test_emit_evaluate_failures_unscored_only_session_has_no_fallback(
      self, capsys
  ):
    report = self._unscored_judge_report({}, feedback="No score.")

    _emit_evaluate_failures(report, judge_thresholds={"correctness": 0.5})

    assert capsys.readouterr().err.splitlines() == [
        "",
        "--exit-code: 1 session(s) failed (of 1 evaluated)",
        "  FAIL session=bad metric=correctness unscored threshold=0.5"
        ' feedback="No score."',
    ]

  def test_emit_evaluate_failures_recorded_unscored_names_are_deduplicated(
      self, capsys
  ):
    report = self._unscored_judge_report({}, feedback=None)
    report.session_scores[0].details = {
        "unscored_criteria": ["helpfulness", "correctness", "helpfulness"],
        "evaluation_error": None,
    }

    _emit_evaluate_failures(report)

    assert self._fail_lines(capsys.readouterr().err) == [
        "  FAIL session=bad metric=helpfulness unscored",
        "  FAIL session=bad metric=correctness unscored",
    ]

  def test_emit_evaluate_failures_without_judge_keeps_the_fallback(
      self, capsys
  ):
    report = self._unscored_judge_report({}, feedback=None)

    _emit_evaluate_failures(report)

    err = capsys.readouterr().err
    assert "  FAIL session=bad (no per-metric detail available)" in err
    assert "unscored" not in err

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_exit_code_on_pass(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--exit-code",
        ],
    )
    assert result.exit_code == 0

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_with_filter_args(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(5, 5)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=error_rate",
            "--threshold=0.1",
            "--agent-id=bot",
            "--last=1h",
            "--limit=50",
        ],
    )
    assert result.exit_code == 0
    # Verify the filter was passed
    call_kwargs = client.evaluate.call_args
    filters = call_kwargs.kwargs.get("filters") or call_kwargs[1].get("filters")
    assert filters.agent_id == "bot"
    assert filters.limit == 50
    assert filters.start_time is not None

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_llm_judge(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(8, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--criterion=correctness",
            "--threshold=0.7",
        ],
    )
    assert result.exit_code == 0
    call_args = client.evaluate.call_args
    ev = call_args.kwargs.get("evaluator") or call_args[1].get("evaluator")
    assert isinstance(ev, LLMAsJudge)

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_text_format(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--format=text",
        ],
    )
    assert result.exit_code == 0
    # Text format uses .summary() which mentions evaluator name
    assert "latency" in result.output

  def test_evaluate_unknown_evaluator(self):
    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=bogus",
        ],
    )
    assert result.exit_code == 2

  def test_evaluate_unknown_criterion(self):
    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            "--criterion=bogus",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_strict_flag(self, mock_build):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--strict",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate.call_args
    assert call_kwargs.kwargs.get("strict") is True

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_evaluate_infra_error_exit_2(self, mock_build):
    client = MagicMock()
    client.evaluate.side_effect = RuntimeError("BQ timeout")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


class TestFormatFeedbackSnippet:
  """Direct unit tests for _format_feedback_snippet."""

  def test_none_input_returns_none(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    assert _format_feedback_snippet(None) is None

  def test_empty_input_returns_none(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    assert _format_feedback_snippet("") is None
    assert _format_feedback_snippet("   \n\t  ") is None

  def test_short_input_passes_through_unchanged(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    assert _format_feedback_snippet("Short and useful.") == "Short and useful."

  def test_collapses_internal_whitespace_runs(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    out = _format_feedback_snippet("First.\n\n  Second.\tThird.")
    assert out == "First. Second. Third."

  def test_truncates_with_ellipsis_at_max_chars(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    text = "x" * 500
    out = _format_feedback_snippet(text, max_chars=120)
    assert len(out) == 120
    assert out.endswith("\u2026")

  def test_max_chars_param_respected(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    out = _format_feedback_snippet("y" * 200, max_chars=50)
    assert len(out) == 50
    assert out.endswith("\u2026")

  def test_escapes_quotes_and_backslashes(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    out = _format_feedback_snippet(
        'The agent added "(Design)" and used path\\to\\file.'
    )
    assert out == 'The agent added \\"(Design)\\" and used path\\\\to\\\\file.'

  def test_quote_only_feedback_respects_max_chars_after_escaping(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    out = _format_feedback_snippet('"' * 120, max_chars=120)

    assert len(out) <= 120
    assert out.endswith("\u2026")

  def test_backslash_only_feedback_respects_max_chars_after_escaping(self):
    from bigquery_agent_analytics.cli import _format_feedback_snippet

    out = _format_feedback_snippet("\\" * 120, max_chars=120)

    assert len(out) <= 120
    assert out.endswith("\u2026")


# ------------------------------------------------------------------ #
# env var fallback                                                     #
# ------------------------------------------------------------------ #


class TestEnvVars:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_env_var_project_and_dataset(self, mock_build):
    client = MagicMock()
    client.doctor.return_value = {"status": "OK"}
    mock_build.return_value = client

    result = runner.invoke(
        app,
        ["doctor"],
        env={
            "BQ_AGENT_PROJECT": "env-proj",
            "BQ_AGENT_DATASET": "env-ds",
        },
    )
    assert result.exit_code == 0
    mock_build.assert_called_once()
    call_args = mock_build.call_args
    assert call_args[1].get("project_id") or call_args[0][0] in ("env-proj",)


# ------------------------------------------------------------------ #
# all evaluator types                                                  #
# ------------------------------------------------------------------ #


class TestAllEvaluators:

  @pytest.mark.parametrize(
      "name",
      [
          "latency",
          "error_rate",
          "turn_count",
          "token_efficiency",
          "context_cache_hit_rate",
          "ttft",
          "cost",
      ],
  )
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_code_evaluator(self, mock_build, name):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client
    threshold = (
        "0.5" if name in ("context_cache_hit_rate", "error_rate") else "100"
    )

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--evaluator={name}",
            f"--threshold={threshold}",
        ],
    )
    assert result.exit_code == 0

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_context_cache_hit_rate_strict_missing_telemetry_flag(
      self, mock_build
  ):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=context_cache_hit_rate",
            "--fail-on-missing-cache-telemetry",
        ],
    )
    assert result.exit_code == 0

    evaluator = client.evaluate.call_args[1]["evaluator"]
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_telemetry_events": 0,
        }
    )
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["fail_on_missing_telemetry"] is True

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_cache_telemetry_flag_rejected_for_other_evaluators(self, mock_build):
    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=latency",
            "--fail-on-missing-cache-telemetry",
        ],
    )
    assert result.exit_code == 2
    mock_build.assert_not_called()

  @pytest.mark.parametrize(
      "criterion",
      ["correctness", "hallucination", "sentiment"],
  )
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_llm_judge_criteria(self, mock_build, criterion):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            f"--criterion={criterion}",
            "--threshold=0.5",
        ],
    )
    assert result.exit_code == 0

  @pytest.mark.parametrize("value", ["-1", "1.1", "7", "nan", "inf", "-inf"])
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_llm_judge_rejects_invalid_threshold(self, mock_build, value):
    """A threshold outside 0-1 must not decide the --exit-code gate."""
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            f"--threshold={value}",
            "--exit-code",
        ],
    )
    assert result.exit_code == 2
    assert "Error: --threshold must be a finite value in [0.0, 1.0]" in (
        result.output
    )
    mock_build.assert_not_called()

  @pytest.mark.parametrize("value", ["0.0", "1.0"])
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_llm_judge_accepts_boundary_thresholds(self, mock_build, value):
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            f"--threshold={value}",
        ],
    )
    assert result.exit_code == 0
    judge = client.evaluate.call_args.kwargs["evaluator"]
    assert [c.threshold for c in judge._criteria] == [float(value)]


# ------------------------------------------------------------------ #
# default thresholds                                                   #
# ------------------------------------------------------------------ #


class TestDefaultThresholds:

  @pytest.mark.parametrize(
      "name",
      [
          "latency",
          "error_rate",
          "turn_count",
          "token_efficiency",
          "context_cache_hit_rate",
          "ttft",
          "cost",
      ],
  )
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_code_evaluator_uses_sdk_default(self, mock_build, name):
    """Omitting --threshold should use the SDK's built-in default."""
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--evaluator={name}",
        ],
    )
    assert result.exit_code == 0

  @pytest.mark.parametrize(
      "criterion",
      ["correctness", "hallucination", "sentiment"],
  )
  @patch("bigquery_agent_analytics.cli._build_client")
  def test_llm_judge_uses_sdk_default(self, mock_build, criterion):
    """Omitting --threshold for llm-judge should use 0.5, not 5000."""
    client = MagicMock()
    client.evaluate.return_value = _mock_report(10, 10)
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--project-id=proj",
            "--dataset-id=ds",
            "--evaluator=llm-judge",
            f"--criterion={criterion}",
        ],
    )
    assert result.exit_code == 0


# ------------------------------------------------------------------ #
# Helpers for v1.1 commands                                            #
# ------------------------------------------------------------------ #


def _mock_insights():
  meta = SessionMetadata(
      session_id="s1",
      event_count=10,
      tool_calls=3,
      tool_errors=0,
      llm_calls=5,
      turn_count=2,
      total_latency_ms=1200.0,
      avg_latency_ms=600.0,
      agents_used=["bot"],
      tools_used=["search"],
      has_error=False,
      hitl_events=0,
      state_changes=0,
      start_time=_NOW,
      end_time=_NOW,
  )
  return InsightsReport(
      created_at=_NOW,
      session_metadata=[meta],
      aggregated=AggregatedInsights(
          total_sessions=1,
          success_rate=1.0,
          avg_effectiveness=0.9,
          avg_latency_ms=1200.0,
          avg_turns=2.0,
          error_rate=0.0,
      ),
      executive_summary="All good.",
  )


def _mock_drift():
  return DriftReport(
      coverage_percentage=0.85,
      total_golden=100,
      total_production=200,
  )


def _mock_distribution():
  return QuestionDistribution(total_questions=50)


# ------------------------------------------------------------------ #
# insights                                                             #
# ------------------------------------------------------------------ #


class TestInsights:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_insights_json(self, mock_build):
    client = MagicMock()
    client.insights.return_value = _mock_insights()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "insights",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert "aggregated" in parsed

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_insights_with_filters(self, mock_build):
    client = MagicMock()
    client.insights.return_value = _mock_insights()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "insights",
            "--project-id=proj",
            "--dataset-id=ds",
            "--agent-id=bot",
            "--last=1h",
            "--max-sessions=25",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.insights.call_args[1]
    assert call_kwargs["filters"].agent_id == "bot"
    assert call_kwargs["config"].max_sessions == 25

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_insights_error_exit_2(self, mock_build):
    client = MagicMock()
    client.insights.side_effect = RuntimeError("fail")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "insights",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# drift                                                                #
# ------------------------------------------------------------------ #


class TestDrift:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_drift_json(self, mock_build):
    client = MagicMock()
    client.drift_detection.return_value = _mock_drift()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "drift",
            "--project-id=proj",
            "--dataset-id=ds",
            "--golden-dataset=golden",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["coverage_percentage"] == 0.85

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_drift_with_filters(self, mock_build):
    client = MagicMock()
    client.drift_detection.return_value = _mock_drift()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "drift",
            "--project-id=proj",
            "--dataset-id=ds",
            "--golden-dataset=golden",
            "--agent-id=bot",
            "--last=24h",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.drift_detection.call_args[1]
    assert call_kwargs["golden_dataset"] == "golden"
    assert call_kwargs["filters"].agent_id == "bot"

  def test_drift_missing_golden_dataset_exit_2(self):
    result = runner.invoke(
        app,
        [
            "drift",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_drift_error_exit_2(self, mock_build):
    client = MagicMock()
    client.drift_detection.side_effect = RuntimeError("fail")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "drift",
            "--project-id=proj",
            "--dataset-id=ds",
            "--golden-dataset=golden",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# distribution                                                         #
# ------------------------------------------------------------------ #


class TestDistribution:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_distribution_json(self, mock_build):
    client = MagicMock()
    client.deep_analysis.return_value = _mock_distribution()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "distribution",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["total_questions"] == 50

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_distribution_with_options(self, mock_build):
    client = MagicMock()
    client.deep_analysis.return_value = _mock_distribution()
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "distribution",
            "--project-id=proj",
            "--dataset-id=ds",
            "--mode=frequently_asked",
            "--top-k=10",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.deep_analysis.call_args[1]
    assert call_kwargs["configuration"].mode == "frequently_asked"
    assert call_kwargs["configuration"].top_k == 10

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_distribution_error_exit_2(self, mock_build):
    client = MagicMock()
    client.deep_analysis.side_effect = RuntimeError("fail")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "distribution",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# hitl-metrics                                                         #
# ------------------------------------------------------------------ #


class TestHitlMetrics:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_hitl_metrics_json(self, mock_build):
    client = MagicMock()
    client.hitl_metrics.return_value = {
        "total_hitl_events": 15,
        "sessions_with_hitl": 3,
    }
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "hitl-metrics",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["total_hitl_events"] == 15

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_hitl_metrics_with_filters(self, mock_build):
    client = MagicMock()
    client.hitl_metrics.return_value = {"total_hitl_events": 5}
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "hitl-metrics",
            "--project-id=proj",
            "--dataset-id=ds",
            "--agent-id=bot",
            "--last=7d",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.hitl_metrics.call_args[1]
    assert call_kwargs["filters"].agent_id == "bot"

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_hitl_metrics_error_exit_2(self, mock_build):
    client = MagicMock()
    client.hitl_metrics.side_effect = RuntimeError("fail")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "hitl-metrics",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# list-traces                                                          #
# ------------------------------------------------------------------ #


class TestListTraces:

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_list_traces_json(self, mock_build):
    client = MagicMock()
    client.list_traces.return_value = [_mock_trace(), _mock_trace()]
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "list-traces",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert isinstance(parsed, list)
    assert len(parsed) == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_list_traces_with_filters(self, mock_build):
    client = MagicMock()
    client.list_traces.return_value = [_mock_trace()]
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "list-traces",
            "--project-id=proj",
            "--dataset-id=ds",
            "--session-id=s1",
            "--agent-id=bot",
            "--last=1h",
            "--limit=10",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.list_traces.call_args[1]
    filters = call_kwargs["filter_criteria"]
    assert filters.agent_id == "bot"
    assert filters.limit == 10
    assert filters.session_ids == ["s1"]

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_list_traces_error_exit_2(self, mock_build):
    client = MagicMock()
    client.list_traces.side_effect = RuntimeError("fail")
    mock_build.return_value = client

    result = runner.invoke(
        app,
        [
            "list-traces",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


# ------------------------------------------------------------------ #
# views create-all / views create                                      #
# ------------------------------------------------------------------ #


class TestViews:

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_all(self, mock_build_vm):
    vm = MagicMock()
    vm.create_all_views.return_value = {
        "LLM_REQUEST": "adk_llm_request",
        "TOOL_CALL": "adk_tool_call",
    }
    mock_build_vm.return_value = vm

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["LLM_REQUEST"] == "adk_llm_request"

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_all_with_prefix(self, mock_build_vm):
    vm = MagicMock()
    vm.create_all_views.return_value = {}
    mock_build_vm.return_value = vm

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--prefix=custom_",
        ],
    )
    assert result.exit_code == 0
    mock_build_vm.assert_called_once()
    call_args = mock_build_vm.call_args
    assert (
        call_args[0][3] == "custom_" or call_args[1].get("prefix") == "custom_"
    )

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_single(self, mock_build_vm):
    vm = MagicMock()
    mock_build_vm.return_value = vm

    result = runner.invoke(
        app,
        [
            "views",
            "create",
            "LLM_REQUEST",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    vm.create_view.assert_called_once_with("LLM_REQUEST")
    parsed = json.loads(result.output)
    assert parsed["event_type"] == "LLM_REQUEST"
    assert parsed["status"] == "created"

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_all_error_exit_2(self, mock_build_vm):
    vm = MagicMock()
    vm.create_all_views.side_effect = RuntimeError("fail")
    mock_build_vm.return_value = vm

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_never_creates_client(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import _CROSS_EVENT_VIEW_DEFS
    from bigquery_agent_analytics.views import _EVENT_VIEW_DEFS

    mock_make_client.side_effect = AssertionError("must not create client")
    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["dry_run"] is True
    assert output["created"] is False
    assert output["action"] == "CREATE OR REPLACE VIEW"
    assert [view["key"] for view in output["views"]] == [
        *_EVENT_VIEW_DEFS,
        *_CROSS_EVENT_VIEW_DEFS,
    ]
    expected_names = [
        f"adk_{suffix}"
        for suffix, _ in [
            *_EVENT_VIEW_DEFS.values(),
            *_CROSS_EVENT_VIEW_DEFS.values(),
        ]
    ]
    assert [view["name"] for view in output["views"]] == expected_names
    assert all(
        view["sql"].startswith("CREATE OR REPLACE VIEW")
        for view in output["views"]
    )
    assert output["skipped"] == []
    assert output["failed"] == []
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_lists_views_that_fail_to_render(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import _CROSS_EVENT_VIEW_DEFS
    from bigquery_agent_analytics.views import _EVENT_VIEW_DEFS
    from bigquery_agent_analytics.views import ViewManager

    failed_key = "LLM_REQUEST"
    get_view_sql = ViewManager.get_view_sql

    def render(self, key):
      if key == failed_key:
        raise ValueError("cannot render")
      return get_view_sql(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_sql", render):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
          ],
      )

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["failed"] == [
        {
            "key": failed_key,
            "name": "adk_llm_requests",
            "target": "proj.ds.adk_llm_requests",
            "sql": None,
            "denied_columns": [],
            "error": "cannot render",
        }
    ]
    assert [view["key"] for view in output["views"]] == [
        key
        for key in [*_EVENT_VIEW_DEFS, *_CROSS_EVENT_VIEW_DEFS]
        if key != failed_key
    ]
    assert output["skipped"] == []
    mock_make_client.assert_not_called()

  @pytest.mark.parametrize("fmt", ["json", "table"])
  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_lists_failures_with_empty_messages(
      self, mock_make_client, fmt
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_sql = ViewManager.get_view_sql

    def render(self, key):
      if key == "LLM_REQUEST":
        raise ValueError()
      return get_view_sql(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_sql", render):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              f"--format={fmt}",
          ],
      )

    assert result.exit_code == 0, result.output
    if fmt == "json":
      output = json.loads(result.stdout)
      assert [view["key"] for view in output["failed"]] == ["LLM_REQUEST"]
      assert output["failed"][0]["error"] == "ValueError()"
      assert "LLM_REQUEST" not in [view["key"] for view in output["views"]]
    else:
      row = next(
          line
          for line in result.stdout.splitlines()[2:]
          if line.split()[0] == "LLM_REQUEST"
      )
      assert "error" in row.split()
      assert "ValueError()" in row
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_table_marks_render_errors(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_sql = ViewManager.get_view_sql

    def render(self, key):
      if key == "LLM_REQUEST":
        raise ValueError("cannot render")
      return get_view_sql(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_sql", render):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              "--format=table",
          ],
      )

    assert result.exit_code == 0, result.output
    llm_request_row = next(
        line
        for line in result.stdout.splitlines()[2:]
        if line.split()[0] == "LLM_REQUEST"
    )
    assert "error" in llm_request_row.split()
    assert "cannot render" in llm_request_row
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_table_blanks_failed_name_lookup(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_name = ViewManager.get_view_name

    def name_lookup(self, key):
      if key == "LLM_REQUEST":
        raise ValueError("cannot look up name")
      return get_view_name(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_name", name_lookup):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              "--format=table",
          ],
      )

    assert result.exit_code == 0, result.output
    llm_request_row = next(
        line
        for line in result.stdout.splitlines()[2:]
        if line.split()[0] == "LLM_REQUEST"
    )
    assert "None" not in llm_request_row
    assert "error" in llm_request_row.split()
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_json_reports_failed_name_lookup(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_name = ViewManager.get_view_name

    def name_lookup(self, key):
      if key == "LLM_REQUEST":
        raise ValueError("cannot look up name")
      return get_view_name(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_name", name_lookup):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              "--format=json",
          ],
      )

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    failed = next(
        view for view in output["failed"] if view["key"] == "LLM_REQUEST"
    )
    assert failed["name"] is None
    assert failed["target"] is None
    assert failed["sql"] is None
    assert failed["error"] == "cannot look up name"
    assert "LLM_REQUEST" not in [view["key"] for view in output["views"]]
    assert "LLM_REQUEST" not in [view["key"] for view in output["skipped"]]
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_json_skips_denied_name_lookup_failure(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_name = ViewManager.get_view_name

    def name_lookup(self, key):
      if key == "LLM_REQUEST":
        raise ValueError("cannot look up name")
      return get_view_name(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_name", name_lookup):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              "--denied-column=attributes",
              "--format=json",
          ],
      )

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    skipped = next(
        view for view in output["skipped"] if view["key"] == "LLM_REQUEST"
    )
    assert skipped["name"] is None
    assert skipped["target"] is None
    assert skipped["error"] is None
    assert "LLM_REQUEST" not in [view["key"] for view in output["failed"]]
    mock_make_client.assert_not_called()

  @pytest.mark.parametrize("fmt", ["json", "table"])
  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_does_not_render_denied_views(
      self, mock_make_client, fmt
  ):
    from bigquery_agent_analytics.views import ViewManager

    get_view_sql = ViewManager.get_view_sql
    rendered = []

    def render(self, key):
      rendered.append(key)
      if key == "LLM_REQUEST":
        raise ValueError("cannot render")
      return get_view_sql(self, key)

    mock_make_client.side_effect = AssertionError("must not create client")
    with patch.object(ViewManager, "get_view_sql", render):
      result = runner.invoke(
          app,
          [
              "views",
              "create-all",
              "--project-id=proj",
              "--dataset-id=ds",
              "--dry-run",
              "--denied-column=attributes",
              f"--format={fmt}",
          ],
      )

    assert result.exit_code == 0, result.output
    if fmt == "json":
      output = json.loads(result.stdout)
      skipped = {view["key"]: view for view in output["skipped"]}
      assert skipped["LLM_REQUEST"]["sql"] is None
      assert skipped["LLM_REQUEST"]["error"] is None
      assert skipped["LLM_REQUEST"]["denied_columns"] == ["attributes"]
      assert output["failed"] == []
    else:
      row = next(
          line
          for line in result.stdout.splitlines()[2:]
          if line.split()[0] == "LLM_REQUEST"
      )
      assert "skip" in row.split()
      assert "cannot render" not in row
    assert "LLM_REQUEST" not in rendered
    mock_make_client.assert_not_called()

  @pytest.mark.parametrize("fmt", ["json", "table"])
  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_all_dry_run_accepts_legacy_and_denied_error_entries(
      self, mock_build_view_manager, fmt
  ):
    legacy = {
        "key": "LEGACY",
        "name": "adk_legacy",
        "target": "proj.ds.adk_legacy",
        "sql": "SELECT 1",
        "denied_columns": [],
    }
    denied = {
        "key": "DENIED",
        "name": "adk_denied",
        "target": "proj.ds.adk_denied",
        "sql": None,
        "denied_columns": ["attributes"],
        "error": "cannot render",
    }
    mock_build_view_manager.return_value.plan_all_views.return_value = [
        legacy,
        denied,
    ]

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
            f"--format={fmt}",
        ],
    )

    assert result.exit_code == 0, result.output
    if fmt == "json":
      output = json.loads(result.stdout)
      assert output["views"] == [legacy]
      assert output["skipped"] == [denied]
      assert output["failed"] == []
    else:
      rows = result.stdout.splitlines()[2:]
      legacy_row = next(row for row in rows if row.split()[0] == "LEGACY")
      denied_row = next(row for row in rows if row.split()[0] == "DENIED")
      assert "CREATE OR REPLACE VIEW" in legacy_row
      assert "None" not in legacy_row
      assert "skip" in denied_row.split()
      assert "cannot render" in denied_row

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_all_dry_run_table_blanks_missing_name_and_target(
      self, mock_build_view_manager
  ):
    mock_build_view_manager.return_value.plan_all_views.return_value = [
        {
            "key": "MISSING",
            "sql": None,
            "denied_columns": [],
            "error": "cannot look up name",
        }
    ]

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
            "--format=table",
        ],
    )

    assert result.exit_code == 0, result.output
    header = result.stdout.splitlines()[0]
    row = next(
        line
        for line in result.stdout.splitlines()[2:]
        if line.split()[0] == "MISSING"
    )
    name_start = header.index("name")
    target_start = header.index("target")
    action_start = header.index("action")
    assert not row[name_start:target_start].strip()
    assert not row[target_start:action_start].strip()
    assert "None" not in row
    assert "error" in row.split()
    assert "cannot look up name" in row

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_table_is_one_row_per_view(
      self, mock_make_client
  ):
    from bigquery_agent_analytics.views import _CROSS_EVENT_VIEW_DEFS
    from bigquery_agent_analytics.views import _EVENT_VIEW_DEFS

    mock_make_client.side_effect = AssertionError("must not create client")
    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
            "--format=table",
        ],
    )

    assert result.exit_code == 0, result.output
    lines = result.stdout.rstrip().splitlines()
    assert all(column in lines[0] for column in ("key", "name", "action"))
    assert len(lines[2:]) == len(_EVENT_VIEW_DEFS) + len(_CROSS_EVENT_VIEW_DEFS)
    assert [line.split()[0] for line in lines[2:]] == [
        *_EVENT_VIEW_DEFS,
        *_CROSS_EVENT_VIEW_DEFS,
    ]
    assert "CREATE OR REPLACE VIEW `" not in result.stdout
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_rejects_invalid_denied_column(
      self, mock_make_client
  ):
    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
            "--denied-column=bogus",
        ],
    )

    assert result.exit_code == 2
    assert "Invalid --denied-column" in result.output
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_dry_run_reports_skipped_views(
      self, mock_make_client
  ):
    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--dry-run",
            "--denied-column=attributes",
        ],
    )

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    skipped = {view["key"]: view for view in output["skipped"]}
    assert "LLM_REQUEST" in skipped
    assert skipped["LLM_REQUEST"]["denied_columns"] == ["attributes"]
    assert skipped["LLM_REQUEST"]["name"] == "adk_llm_requests"
    assert skipped["LLM_REQUEST"]["target"] == "proj.ds.adk_llm_requests"
    assert "TOOL_STARTING" not in skipped
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.cli._build_view_manager")
  def test_views_create_error_exit_2(self, mock_build_vm):
    vm = MagicMock()
    vm.create_view.side_effect = RuntimeError("fail")
    mock_build_vm.return_value = vm

    result = runner.invoke(
        app,
        [
            "views",
            "create",
            "BOGUS",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.views.ViewManager")
  def test_views_create_all_passes_denied_columns(self, mock_vm_cls):
    mock_vm_cls.return_value.create_all_views.return_value = {}

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--denied-column=attributes",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_vm_cls.assert_called_once()
    assert mock_vm_cls.call_args.kwargs["denied_columns"] == ("attributes",)

  @patch("bigquery_agent_analytics.views.ViewManager")
  def test_views_create_passes_repeated_denied_columns(self, mock_vm_cls):
    result = runner.invoke(
        app,
        [
            "views",
            "create",
            "TOOL_STARTING",
            "--project-id=proj",
            "--dataset-id=ds",
            "--denied-column=attributes",
            "--denied-column=content",
        ],
    )
    assert result.exit_code == 0, result.output
    assert mock_vm_cls.call_args.kwargs["denied_columns"] == (
        "attributes",
        "content",
    )
    mock_vm_cls.return_value.create_view.assert_called_once_with(
        "TOOL_STARTING"
    )

  @pytest.mark.parametrize(
      "args",
      [
          ["views", "create-all"],
          ["views", "create", "LLM_REQUEST"],
      ],
  )
  @patch("bigquery_agent_analytics.views.ViewManager")
  def test_views_denied_columns_default_empty(self, mock_vm_cls, args):
    mock_vm_cls.return_value.create_all_views.return_value = {}

    result = runner.invoke(app, [*args, "--project-id=proj", "--dataset-id=ds"])
    assert result.exit_code == 0, result.output
    assert mock_vm_cls.call_args.kwargs["denied_columns"] == ()

  @pytest.mark.parametrize("column", ["bogus", "Attributes", "trace_id"])
  @pytest.mark.parametrize(
      "args",
      [
          ["views", "create-all"],
          ["views", "create", "TOOL_STARTING"],
      ],
  )
  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_reject_invalid_denied_column(
      self, mock_make_client, args, column
  ):
    """Same rule as ViewManager(denied_columns=...): exact projectable names."""
    result = runner.invoke(
        app,
        [
            *args,
            "--project-id=proj",
            "--dataset-id=ds",
            f"--denied-column={column}",
        ],
    )
    assert result.exit_code == 2
    combined = (result.stderr or "") + (result.output or "")
    assert "Invalid --denied-column" in combined
    assert repr(column) in combined
    # The error lists the accepted names.
    for accepted in ("attributes", "content", "content_parts", "latency_ms"):
      assert repr(accepted) in combined
    mock_make_client.assert_not_called()

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_all_denied_attributes_end_to_end(
      self, mock_make_client
  ):
    """With the real ViewManager, no issued statement reads attributes."""
    from bigquery_agent_analytics.views import _EVENT_VIEW_DEFS

    client = MagicMock()
    mock_make_client.return_value = client

    result = runner.invoke(
        app,
        [
            "views",
            "create-all",
            "--project-id=proj",
            "--dataset-id=ds",
            "--denied-column=attributes",
        ],
    )
    assert result.exit_code == 0, result.output
    created = json.loads(result.stdout)
    assert len([key for key in created if key in _EVENT_VIEW_DEFS]) == 19
    assert "TOOL_STARTING" in created
    for skipped in ("LLM_REQUEST", "STATE_DELTA", "compaction_windows"):
      assert skipped not in created
    statements = [c.args[0] for c in client.query.call_args_list]
    assert len(statements) == len(created)
    for sql in statements:
      assert not re.search(r"\battributes\b", sql)

  @patch("bigquery_agent_analytics.views.make_bq_client")
  def test_views_create_rejects_view_reading_denied_column(
      self, mock_make_client
  ):
    result = runner.invoke(
        app,
        [
            "views",
            "create",
            "LLM_REQUEST",
            "--project-id=proj",
            "--dataset-id=ds",
            "--denied-column=attributes",
        ],
    )
    assert result.exit_code == 2
    combined = (result.stderr or "") + (result.output or "")
    assert "reads denied column(s) ['attributes']" in combined
    mock_make_client.assert_not_called()

  def test_views_denied_column_help_names_the_plugin_option(self):
    from typer.main import get_command

    views_group = get_command(app).commands["views"]
    for name in ("create-all", "create"):
      (param,) = [
          p
          for p in views_group.commands[name].params
          if p.name == "denied_columns"
      ]
      assert param.opts == ["--denied-column"]
      assert param.multiple
      assert (
          "for tables written with"
          " BigQueryLoggerConfig(payload_column_denylist=[...])" in param.help
      )


# ------------------------------------------------------------------ #
# categorical-eval                                                     #
# ------------------------------------------------------------------ #

_METRICS_JSON = [
    {
        "name": "tone",
        "definition": "Overall tone of the conversation.",
        "categories": [
            {"name": "positive", "definition": "User is satisfied."},
            {"name": "negative", "definition": "User is frustrated."},
            {"name": "neutral", "definition": "No strong sentiment."},
        ],
    },
]


def _mock_categorical_report():
  from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport
  from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
  from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

  return CategoricalEvaluationReport(
      dataset="test",
      total_sessions=2,
      session_results=[
          CategoricalSessionResult(
              session_id="s1",
              metrics=[
                  CategoricalMetricResult(
                      metric_name="tone",
                      category="positive",
                      passed_validation=True,
                  ),
              ],
          ),
          CategoricalSessionResult(
              session_id="s2",
              metrics=[
                  CategoricalMetricResult(
                      metric_name="tone",
                      category="negative",
                      passed_validation=True,
                  ),
              ],
          ),
      ],
      category_distributions={"tone": {"positive": 1, "negative": 1}},
      details={"execution_mode": "ai_generate"},
  )


class TestCategoricalEval:

  def _write_metrics(self, tmp_path):
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps(_METRICS_JSON))
    return str(metrics_path)

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_json(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
        ],
    )
    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert parsed["total_sessions"] == 2
    assert "tone" in parsed["category_distributions"]

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_text_format(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--format=text",
        ],
    )
    assert result.exit_code == 0
    assert "categorical_evaluator" in result.output

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_with_filters(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--agent-id=bot",
            "--last=7d",
            "--limit=50",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate_categorical.call_args[1]
    assert call_kwargs["filters"].agent_id == "bot"
    assert call_kwargs["filters"].limit == 50

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_persist_flags(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--persist",
            "--results-table=my_results",
            "--prompt-version=v1",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate_categorical.call_args[1]
    config = call_kwargs["config"]
    assert config.persist_results is True
    assert config.results_table == "my_results"
    assert config.prompt_version == "v1"

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_endpoint_override(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--endpoint=gemini-2.0-flash",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate_categorical.call_args[1]
    assert call_kwargs["config"].endpoint == "gemini-2.0-flash"
    # Also passed to _build_client
    build_kwargs = mock_build.call_args
    assert (
        build_kwargs[1].get("endpoint") == "gemini-2.0-flash"
        or build_kwargs[0][4] == "gemini-2.0-flash"
    )

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_no_justification(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--no-include-justification",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate_categorical.call_args[1]
    assert call_kwargs["config"].include_justification is False

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_metrics_dict_format(self, mock_build, tmp_path):
    """Metrics file can be a dict with a 'metrics' key."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client

    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps({"metrics": _METRICS_JSON}))

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={str(metrics_path)}",
        ],
    )
    assert result.exit_code == 0

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_error_exit_2(self, mock_build, tmp_path):
    client = MagicMock()
    client.evaluate_categorical.side_effect = RuntimeError("BQ fail")
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
        ],
    )
    assert result.exit_code == 2

  def test_categorical_eval_missing_metrics_file_exit_2(self):
    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            "--metrics-file=/nonexistent/file.json",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_required_false_passthrough(
      self, mock_build, tmp_path
  ):
    """Metrics with required=false in JSON should preserve the field."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client

    metrics_with_optional = [
        {
            "name": "tone",
            "definition": "Overall tone.",
            "required": False,
            "categories": [
                {"name": "positive", "definition": "User is satisfied."},
                {"name": "negative", "definition": "User is frustrated."},
            ],
        },
    ]
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps(metrics_with_optional))

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={str(metrics_path)}",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = client.evaluate_categorical.call_args[1]
    config = call_kwargs["config"]
    assert config.metrics[0].required is False

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_empty_metrics_exit_2(self, mock_build, tmp_path):
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text("[]")

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={str(metrics_path)}",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_connection_id_passthrough(
      self, mock_build, tmp_path
  ):
    """--connection-id should be passed to _build_client() and config."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--connection-id=proj.us.conn",
        ],
    )
    assert result.exit_code == 0, result.output

    # Verify passed to _build_client.
    build_kwargs = mock_build.call_args
    assert build_kwargs[1].get("connection_id") == "proj.us.conn"

    # Verify passed to config.
    call_kwargs = client.evaluate_categorical.call_args[1]
    assert call_kwargs["config"].connection_id == "proj.us.conn"

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_passes(self, mock_build, tmp_path):
    """All sessions match the declared pass category -> exit 0."""
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=3,
        category_distributions={"tone": {"positive": 3}},
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
        ],
    )
    assert result.exit_code == 0

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_fails_below_min(
      self, mock_build, tmp_path
  ):
    """Pass rate below --min-pass-rate -> exit 1 with a FAIL line."""
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=4,
        category_distributions={"tone": {"positive": 2, "negative": 2}},
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
            "--min-pass-rate=0.9",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL metric=tone" in combined
    assert "pass_rate=0.5" in combined
    assert "(2/4)" in combined
    assert "min=0.9" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_requires_pass_category(
      self, mock_build, tmp_path
  ):
    """--exit-code without any --pass-category exits 2 with guidance."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
        ],
    )
    assert result.exit_code == 2
    combined = (result.stderr or "") + (result.output or "")
    assert "--pass-category" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_pass_category_invalid_format(
      self, mock_build, tmp_path
  ):
    """Malformed --pass-category value exits 2 with a readable error."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=not_a_key_value_pair",
        ],
    )
    assert result.exit_code == 2
    combined = (result.stderr or "") + (result.output or "")
    assert "--pass-category" in combined
    assert "METRIC=CATEGORY" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_missing_metric_warns(
      self, mock_build, tmp_path
  ):
    """--pass-category for an absent metric warns but doesn't fail the run."""
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=2,
        category_distributions={"tone": {"positive": 2}},
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
            "--pass-category=not_a_metric=whatever",
        ],
    )
    assert result.exit_code == 0
    combined = (result.stderr or "") + (result.output or "")
    assert "WARN" in combined
    assert "not_a_metric" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_counts_parse_errors_as_fail(
      self, mock_build, tmp_path
  ):
    """Parse errors and missing classifications count as failing, not unknown.

    Regression guard: if ``build_categorical_report`` drops broken
    classifications from ``category_distributions`` (it does), the
    gate must still treat them as failures for the declared metric.
    Otherwise a totally broken classification run silently passes CI.
    """
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport
    from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
    from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=4,
        category_distributions={"tone": {"positive": 1}},
        session_results=[
            CategoricalSessionResult(
                session_id="good",
                metrics=[
                    CategoricalMetricResult(
                        metric_name="tone",
                        category="positive",
                        passed_validation=True,
                    )
                ],
            ),
            CategoricalSessionResult(
                session_id="parse_err",
                metrics=[
                    CategoricalMetricResult(
                        metric_name="tone",
                        category=None,
                        parse_error=True,
                        passed_validation=False,
                    )
                ],
            ),
            CategoricalSessionResult(
                session_id="invalid_cat",
                metrics=[
                    CategoricalMetricResult(
                        metric_name="tone",
                        category="unexpected",
                        passed_validation=False,
                    )
                ],
            ),
            CategoricalSessionResult(
                session_id="no_classification",
                metrics=[],
            ),
        ],
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
            "--min-pass-rate=0.9",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL metric=tone" in combined
    # 1 passing / 4 total, not 1/1 (which would have been a silent pass).
    assert "(1/4)" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_all_parse_errors_fails(
      self, mock_build, tmp_path
  ):
    """Every session parse-errored -> gate fails (0/N), not silent pass."""
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport
    from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
    from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=3,
        category_distributions={"tone": {}},
        session_results=[
            CategoricalSessionResult(
                session_id=f"s{i}",
                metrics=[
                    CategoricalMetricResult(
                        metric_name="tone",
                        category=None,
                        parse_error=True,
                        passed_validation=False,
                    )
                ],
            )
            for i in range(3)
        ],
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
        ],
    )
    assert result.exit_code == 1
    combined = (result.stderr or "") + (result.output or "")
    assert "FAIL metric=tone" in combined
    assert "(0/3)" in combined

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_exit_code_validates_flags_before_run(
      self, mock_build, tmp_path
  ):
    """Missing --pass-category under --exit-code rejects BEFORE BQ work.

    Regression guard: invalid CI configuration should exit 2 without
    spending BigQuery / LLM credits on the classification run.
    """
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
        ],
    )
    assert result.exit_code == 2
    client.evaluate_categorical.assert_not_called()

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_malformed_flag_validates_before_run(
      self, mock_build, tmp_path
  ):
    """Malformed --pass-category under --exit-code rejects BEFORE BQ work."""
    client = MagicMock()
    client.evaluate_categorical.return_value = _mock_categorical_report()
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=not_a_pair",
        ],
    )
    assert result.exit_code == 2
    client.evaluate_categorical.assert_not_called()

  @patch("bigquery_agent_analytics.cli._build_client")
  def test_categorical_eval_multiple_pass_categories_per_metric(
      self, mock_build, tmp_path
  ):
    """Multiple --pass-category flags for one metric OR together."""
    from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport

    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=10,
        category_distributions={
            "tone": {"positive": 7, "neutral": 2, "negative": 1}
        },
    )
    client = MagicMock()
    client.evaluate_categorical.return_value = report
    mock_build.return_value = client
    metrics_path = self._write_metrics(tmp_path)

    result = runner.invoke(
        app,
        [
            "categorical-eval",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--metrics-file={metrics_path}",
            "--exit-code",
            "--pass-category=tone=positive",
            "--pass-category=tone=neutral",
            "--min-pass-rate=0.85",
        ],
    )
    # 9/10 pass >= 0.85 -> exit 0
    assert result.exit_code == 0


# ------------------------------------------------------------------ #
# categorical-views                                                    #
# ------------------------------------------------------------------ #


class TestCategoricalViews:

  @patch("bigquery_agent_analytics.categorical_views.CategoricalViewManager")
  def test_categorical_views_json(self, mock_cls):
    vm = MagicMock()
    vm.create_all_views.return_value = {
        "categorical_results_latest": "categorical_results_latest",
        "categorical_daily_counts": "categorical_daily_counts",
    }
    mock_cls.return_value = vm

    result = runner.invoke(
        app,
        [
            "categorical-views",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert "categorical_results_latest" in parsed

  @patch("bigquery_agent_analytics.categorical_views.CategoricalViewManager")
  def test_categorical_views_with_prefix(self, mock_cls):
    vm = MagicMock()
    vm.create_all_views.return_value = {
        "categorical_results_latest": "adk_categorical_results_latest",
    }
    mock_cls.return_value = vm

    result = runner.invoke(
        app,
        [
            "categorical-views",
            "--project-id=proj",
            "--dataset-id=ds",
            "--prefix=adk_",
        ],
    )
    assert result.exit_code == 0
    mock_cls.assert_called_once()
    call_kwargs = mock_cls.call_args[1]
    assert call_kwargs["view_prefix"] == "adk_"
    assert call_kwargs["location"] is None

  @patch("bigquery_agent_analytics.categorical_views.CategoricalViewManager")
  def test_categorical_views_custom_table(self, mock_cls):
    vm = MagicMock()
    vm.create_all_views.return_value = {}
    mock_cls.return_value = vm

    result = runner.invoke(
        app,
        [
            "categorical-views",
            "--project-id=proj",
            "--dataset-id=ds",
            "--results-table=my_results",
        ],
    )
    assert result.exit_code == 0
    call_kwargs = mock_cls.call_args[1]
    assert call_kwargs["results_table"] == "my_results"

  @patch("bigquery_agent_analytics.categorical_views.CategoricalViewManager")
  def test_categorical_views_error_exit_2(self, mock_cls):
    vm = MagicMock()
    vm.create_all_views.side_effect = RuntimeError("BQ fail")
    mock_cls.return_value = vm

    result = runner.invoke(
        app,
        [
            "categorical-views",
            "--project-id=proj",
            "--dataset-id=ds",
        ],
    )
    assert result.exit_code == 2


class TestOntologyPropertyGraph:

  _SPEC_PATH = os.path.join(
      os.path.dirname(__file__),
      "..",
      "examples",
      "ymgo_graph_spec.yaml",
  )

  def test_sql_output(self):
    result = runner.invoke(
        app,
        [
            "ontology-property-graph",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 0
    assert "CREATE OR REPLACE PROPERTY GRAPH" in result.output
    assert "NODE TABLES" in result.output
    assert "EDGE TABLES" in result.output

  def test_custom_graph_name(self):
    result = runner.invoke(
        app,
        [
            "ontology-property-graph",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
            "--graph-name=my_custom_graph",
        ],
    )
    assert result.exit_code == 0
    assert "my_custom_graph" in result.output

  def test_json_output(self):
    result = runner.invoke(
        app,
        [
            "ontology-property-graph",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
            "--format=json",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert "ddl" in parsed
    assert "graph_name" in parsed

  @patch(
      "bigquery_agent_analytics.ontology_property_graph"
      ".OntologyPropertyGraphCompiler.create_property_graph"
  )
  def test_execute_flag(self, mock_create):
    mock_create.return_value = True

    result = runner.invoke(
        app,
        [
            "ontology-property-graph",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
            "--execute",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["success"] is True
    mock_create.assert_called_once()

  def test_bad_spec_path_exit_2(self):
    result = runner.invoke(
        app,
        [
            "ontology-property-graph",
            "--project-id=proj",
            "--dataset-id=ds",
            "--spec-path=/nonexistent/path.yaml",
        ],
    )
    assert result.exit_code == 2


class TestOntologyShowcaseGql:

  _SPEC_PATH = os.path.join(
      os.path.dirname(__file__),
      "..",
      "examples",
      "ymgo_graph_spec.yaml",
  )

  def test_sql_output(self):
    result = runner.invoke(
        app,
        [
            "ontology-showcase-gql",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 0
    assert "GRAPH" in result.output
    assert "MATCH" in result.output
    assert "mako_DecisionPoint" in result.output

  def test_json_output(self):
    result = runner.invoke(
        app,
        [
            "ontology-showcase-gql",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
            "--format=json",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert "gql" in parsed
    assert "graph_name" in parsed

  def test_specific_relationship(self):
    result = runner.invoke(
        app,
        [
            "ontology-showcase-gql",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--env=p.d",
            "--relationship=ForCandidate",
        ],
    )
    assert result.exit_code == 0
    assert "ForCandidate" in result.output

  def test_bad_spec_path_exit_2(self):
    result = runner.invoke(
        app,
        [
            "ontology-showcase-gql",
            "--project-id=proj",
            "--dataset-id=ds",
            "--spec-path=/nonexistent/path.yaml",
        ],
    )
    assert result.exit_code == 2


class TestOntologyBuild:

  _SPEC_PATH = os.path.join(
      os.path.dirname(__file__),
      "..",
      "examples",
      "ymgo_graph_spec.yaml",
  )

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_build_command(self, mock_build):
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "YMGO_Context_Graph_V3",
        "graph_ref": "proj.ds.YMGO_Context_Graph_V3",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {"mako_DecisionPoint": "p.d.decision_points"},
        "rows_materialized": {"mako_DecisionPoint": 2},
        "property_graph_created": True,
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1,sess2",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["graph_name"] == "YMGO_Context_Graph_V3"
    assert parsed["property_graph_created"] is True
    mock_build.assert_called_once()

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_property_graph_failure_exit_1(self, mock_build):
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": False,
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 1

  def test_bad_spec_path_exit_2(self):
    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            "--spec-path=/nonexistent/path.yaml",
            "--session-ids=sess1",
        ],
    )
    assert result.exit_code == 2

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_skip_property_graph_exits_zero_with_status(self, mock_build):
    """--skip-property-graph: exit 0, status='skipped:user_requested'."""
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {"mako_DecisionPoint": "p.d.decision_points"},
        "rows_materialized": {"mako_DecisionPoint": 2},
        "property_graph_created": False,
        "skipped_reason": "user_requested",
        "property_graph_status": "skipped:user_requested",
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
            "--skip-property-graph",
        ],
    )
    assert result.exit_code == 0
    # Skip path must NOT print the "Property Graph creation failed" stderr.
    assert "Property Graph creation failed" not in result.output
    parsed = json.loads(result.output)
    assert parsed["property_graph_created"] is False
    assert parsed["property_graph_status"] == "skipped:user_requested"

    # Flag is threaded through to the orchestrator.
    _, kwargs = mock_build.call_args
    assert kwargs["skip_property_graph"] is True

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_default_invocation_omits_skip_flag(self, mock_build):
    """Default invocation passes skip_property_graph=False."""
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": True,
        "property_graph_status": "created",
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["property_graph_status"] == "created"

    _, kwargs = mock_build.call_args
    assert kwargs["skip_property_graph"] is False

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_skip_property_graph_status_visible_in_text_format(self, mock_build):
    """--format=text exposes property_graph_status to non-JSON consumers.

    Pins the contract that property_graph_status is not JSON-only:
    --format=table renders dict keys; --format=text falls back to a
    readable representation. The status string must appear in either.
    """
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": False,
        "skipped_reason": "user_requested",
        "property_graph_status": "skipped:user_requested",
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
            "--skip-property-graph",
            "--format=text",
        ],
    )
    assert result.exit_code == 0
    # The status string must appear in the text-format output so non-
    # JSON consumers can see why the graph was not created.
    assert "skipped:user_requested" in result.output

  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_property_graph_failure_status_failed(self, mock_build):
    """When the orchestrator reports failure, exit 1 with status='failed'.

    Distinguishes the failure path from the user-requested-skip path by
    asserting the status field, not just the exit code.
    """
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": False,
        "property_graph_status": "failed",
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
        ],
    )
    assert result.exit_code == 1
    assert "Property Graph creation failed" in result.output

  # ------------------------------------------------------------------ #
  # binding-validate (issue #105 PR 2b)                                  #
  # ------------------------------------------------------------------ #

  @pytest.mark.parametrize("graph", ["created", "failed", "skipped"])
  @pytest.mark.parametrize(
      "delete_error, insert_errors",
      [
          (None, [{"index": 0, "errors": [{"message": "no such field"}]}]),
          (Forbidden("Access Denied: Table p.d.rejection_reasons"), []),
      ],
  )
  def test_table_not_written_exit_1(self, delete_error, insert_errors, graph):
    """A table whose rows weren't written fails the build and is named."""
    reason = str(delete_error) if delete_error else "no such field"
    result = self._build(
        graph, {"p.d.rejection_reasons": (delete_error, insert_errors)}
    )

    assert result.exit_code == 1
    assert "writing 1 rows to p.d.rejection_reasons failed" in result.stderr
    assert reason in result.stderr
    assert "p.d.decision_points" not in result.stderr
    assert ("Property Graph creation failed" in result.stderr) == (
        graph == "failed"
    )
    assert "were materialized" not in result.stderr
    parsed = json.loads(result.stdout)
    assert parsed["rows_materialized"] == {"mako_DecisionPoint": 1}
    assert {
        ref: status["insert_status"]
        for ref, status in parsed["table_statuses"].items()
    } == {
        "p.d.decision_points": "inserted",
        "p.d.rejection_reasons": "insert_failed",
    }

  @pytest.mark.parametrize("graph", ["created", "skipped"])
  @pytest.mark.parametrize(
      "delete_error", [None, BadRequest("rows are in the streaming buffer")]
  )
  def test_every_table_written_exit_0(self, delete_error, graph):
    """A failed DELETE alone doesn't fail the build: the rows were written."""
    result = self._build(graph, {"p.d.rejection_reasons": (delete_error, [])})

    assert result.exit_code == 0
    assert result.stderr == ""
    assert json.loads(result.stdout)["rows_materialized"] == {
        "mako_DecisionPoint": 1,
        "mako_RejectionReason": 1,
    }

  def _build(self, graph, table_errors):
    """Run the command with one node in each of two tables.

    ``table_errors`` maps a table to its DELETE error and insert errors.
    """
    from bigquery_agent_analytics.extracted_models import ExtractedGraph
    from bigquery_agent_analytics.extracted_models import ExtractedNode

    def query(sql, **_):
      job = MagicMock()
      for table_ref, (delete_error, _) in table_errors.items():
        if "DELETE" in sql and table_ref in sql:
          job.result.side_effect = delete_error
      if "PROPERTY GRAPH" in sql and graph == "failed":
        job.result.side_effect = BadRequest("graph")
      return job

    client = MagicMock()
    client.query.side_effect = query
    client.insert_rows_json.side_effect = lambda ref, rows: table_errors.get(
        ref, (None, [])
    )[1]
    nodes = [
        ExtractedNode(node_id=f"sess1:{name}:id=1", entity_name=name)
        for name in ("mako_DecisionPoint", "mako_RejectionReason")
    ]
    package = "bigquery_agent_analytics"
    with (
        patch(
            f"{package}.ontology_graph.OntologyGraphManager.extract_graph",
            return_value=ExtractedGraph(name="test", nodes=nodes),
        ),
        patch(
            f"{package}.ontology_materializer.make_bq_client",
            return_value=client,
        ),
        patch(
            f"{package}.ontology_property_graph.make_bq_client",
            return_value=client,
        ),
    ):
      return runner.invoke(
          app,
          [
              "ontology-build",
              "--project-id=proj",
              "--dataset-id=ds",
              f"--spec-path={self._SPEC_PATH}",
              "--session-ids=sess1",
              "--env=p.d",
          ]
          + (["--skip-property-graph"] if graph == "skipped" else []),
      )


class TestBindingValidate:
  """CLI behavior for `bq-agent-sdk binding-validate`."""

  _ONT_YAML = (
      "ontology: TestGraph\n"
      "entities:\n"
      "  - name: Decision\n"
      "    keys:\n"
      "      primary: [decision_id]\n"
      "    properties:\n"
      "      - name: decision_id\n"
      "        type: string\n"
      "relationships: []\n"
  )
  _BND_YAML = (
      "binding: test_bind\n"
      "ontology: TestGraph\n"
      "target:\n"
      "  backend: bigquery\n"
      "  project: p\n"
      "  dataset: d\n"
      "entities:\n"
      "  - name: Decision\n"
      "    source: decisions\n"
      "    properties:\n"
      "      - name: decision_id\n"
      "        column: decision_id\n"
      "relationships: []\n"
  )

  def _write_specs(self, tmp_path):
    ont = tmp_path / "ontology.yaml"
    bnd = tmp_path / "binding.yaml"
    ont.write_text(self._ONT_YAML, encoding="utf-8")
    bnd.write_text(self._BND_YAML, encoding="utf-8")
    return ont, bnd

  def _patched_validator_returning(self, ok=True, failures=(), warnings=()):
    """Build a context-manager patch chain.

    The CLI imports ``validate_binding_against_bigquery`` at call
    time from ``bigquery_agent_analytics.binding_validation``. We
    patch that symbol so the test never touches BQ.
    """
    from bigquery_agent_analytics.binding_validation import BindingValidationReport

    return patch(
        "bigquery_agent_analytics.binding_validation"
        ".validate_binding_against_bigquery",
        return_value=BindingValidationReport(
            failures=tuple(failures), warnings=tuple(warnings)
        ),
    )

  @patch("google.cloud.bigquery.Client")
  def test_clean_validation_exits_zero(self, _mock_client, tmp_path):
    ont, bnd = self._write_specs(tmp_path)

    with self._patched_validator_returning(ok=True):
      result = runner.invoke(
          app,
          [
              "binding-validate",
              "--project-id=proj",
              f"--ontology={ont}",
              f"--binding={bnd}",
          ],
      )

    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert parsed["ok"] is True
    assert parsed["failures"] == []
    assert parsed["warnings"] == []
    assert parsed["strict"] is False

  @patch("google.cloud.bigquery.Client")
  def test_failures_exit_one_with_payload(self, _mock_client, tmp_path):
    from bigquery_agent_analytics.binding_validation import BindingValidationFailure
    from bigquery_agent_analytics.binding_validation import FailureCode

    ont, bnd = self._write_specs(tmp_path)
    fail = BindingValidationFailure(
        code=FailureCode.MISSING_TABLE,
        binding_element="Decision",
        binding_path="binding.entities[0].source",
        bq_ref="p.d.decisions",
        detail="404 Not found",
    )

    with self._patched_validator_returning(failures=[fail]):
      result = runner.invoke(
          app,
          [
              "binding-validate",
              "--project-id=proj",
              f"--ontology={ont}",
              f"--binding={bnd}",
          ],
      )

    assert result.exit_code == 1
    parsed = json.loads(result.output)
    assert parsed["ok"] is False
    assert len(parsed["failures"]) == 1
    assert parsed["failures"][0]["code"] == "missing_table"
    assert parsed["failures"][0]["bq_ref"] == "p.d.decisions"
    assert parsed["failures"][0]["binding_path"] == (
        "binding.entities[0].source"
    )

  @patch("google.cloud.bigquery.Client")
  def test_warnings_print_to_stderr_but_do_not_flip_exit(
      self, _mock_client, tmp_path
  ):
    """Default mode: warnings go to stderr, exit code stays 0."""
    from bigquery_agent_analytics.binding_validation import BindingValidationWarning
    from bigquery_agent_analytics.binding_validation import FailureCode

    ont, bnd = self._write_specs(tmp_path)
    warn = BindingValidationWarning(
        code=FailureCode.KEY_COLUMN_NULLABLE,
        binding_element="Decision",
        binding_path="binding.entities[0].properties[0].column",
        bq_ref="p.d.decisions.decision_id",
        detail="primary-key column 'decision_id' is NULLABLE",
    )

    with self._patched_validator_returning(warnings=[warn]):
      result = runner.invoke(
          app,
          [
              "binding-validate",
              "--project-id=proj",
              f"--ontology={ont}",
              f"--binding={bnd}",
          ],
      )

    assert result.exit_code == 0
    # The CliRunner mixes stderr into result.output by default, so
    # the WARN line shows up alongside the JSON payload. Split on
    # the WARN sentinel before parsing the JSON.
    json_part = result.output.split("WARN:", 1)[0]
    parsed = json.loads(json_part)
    assert parsed["ok"] is True
    assert len(parsed["warnings"]) == 1
    # Warning is printed (stderr) so CI logs surface it.
    assert "WARN: key_column_nullable" in result.output

  @patch("google.cloud.bigquery.Client")
  def test_strict_flag_threaded_through(self, _mock_client, tmp_path):
    ont, bnd = self._write_specs(tmp_path)

    with self._patched_validator_returning(ok=True) as mock_validate:
      result = runner.invoke(
          app,
          [
              "binding-validate",
              "--project-id=proj",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--strict",
          ],
      )

    assert result.exit_code == 0
    _, kwargs = mock_validate.call_args
    assert kwargs["strict"] is True
    parsed = json.loads(result.output)
    assert parsed["strict"] is True

  def test_missing_required_flags_exit_2(self):
    """typer enforces required --ontology / --binding."""
    result = runner.invoke(
        app,
        [
            "binding-validate",
            "--project-id=proj",
        ],
    )
    assert result.exit_code == 2

  @patch("google.cloud.bigquery.Client")
  def test_load_failure_exits_two(self, _mock_client, tmp_path):
    """Missing ontology file → exit 2 (loader raises)."""
    bnd = tmp_path / "binding.yaml"
    bnd.write_text(self._BND_YAML, encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "binding-validate",
            "--project-id=proj",
            "--ontology=/nonexistent/ontology.yaml",
            f"--binding={bnd}",
        ],
    )
    assert result.exit_code == 2

  @patch("google.cloud.bigquery.Client")
  def test_location_threaded_to_bigquery_client(
      self, mock_client_cls, tmp_path
  ):
    """binding-validate --location=EU constructs the BQ client with
    location='EU' so the validator uses that client (and its
    location) to fetch each bound table's metadata."""
    ont, bnd = self._write_specs(tmp_path)

    with self._patched_validator_returning(ok=True):
      result = runner.invoke(
          app,
          [
              "binding-validate",
              "--project-id=proj",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--location=EU",
          ],
      )

    assert result.exit_code == 0
    # Confirm bigquery.Client was constructed with location="EU".
    _, kwargs = mock_client_cls.call_args
    assert kwargs.get("location") == "EU"
    assert kwargs.get("project") == "proj"


# ------------------------------------------------------------------ #
# ontology-build --validate-binding[-strict]                           #
# ------------------------------------------------------------------ #


class TestOntologyBuildValidateBindingFlag:
  """CLI behavior for ontology-build's pre-flight binding validation.

  Verifies that --validate-binding[-strict] short-circuits before
  any AI.GENERATE call (i.e., before build_ontology_graph is
  invoked) when the validator reports failures.
  """

  _SPEC_PATH = os.path.join(
      os.path.dirname(__file__),
      "..",
      "examples",
      "ymgo_graph_spec.yaml",
  )

  def _write_specs(self, tmp_path):
    ont_yaml = (
        "ontology: TestGraph\n"
        "entities:\n"
        "  - name: Decision\n"
        "    keys:\n"
        "      primary: [decision_id]\n"
        "    properties:\n"
        "      - name: decision_id\n"
        "        type: string\n"
        "relationships: []\n"
    )
    bnd_yaml = (
        "binding: test_bind\n"
        "ontology: TestGraph\n"
        "target:\n"
        "  backend: bigquery\n"
        "  project: p\n"
        "  dataset: d\n"
        "entities:\n"
        "  - name: Decision\n"
        "    source: decisions\n"
        "    properties:\n"
        "      - name: decision_id\n"
        "        column: decision_id\n"
        "relationships: []\n"
    )
    ont = tmp_path / "ontology.yaml"
    bnd = tmp_path / "binding.yaml"
    ont.write_text(ont_yaml, encoding="utf-8")
    bnd.write_text(bnd_yaml, encoding="utf-8")
    return ont, bnd

  @patch("google.cloud.bigquery.Client")
  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_validate_binding_short_circuits_on_failure_before_build(
      self, mock_build, _mock_client, tmp_path
  ):
    """When the validator reports a failure, build_ontology_graph
    must NOT be called — extraction never starts and AI.GENERATE
    tokens are not spent."""
    from bigquery_agent_analytics.binding_validation import BindingValidationFailure
    from bigquery_agent_analytics.binding_validation import BindingValidationReport
    from bigquery_agent_analytics.binding_validation import FailureCode

    ont, bnd = self._write_specs(tmp_path)

    with patch(
        "bigquery_agent_analytics.binding_validation"
        ".validate_binding_against_bigquery",
        return_value=BindingValidationReport(
            failures=(
                BindingValidationFailure(
                    code=FailureCode.MISSING_TABLE,
                    binding_element="Decision",
                    binding_path="binding.entities[0].source",
                    bq_ref="p.d.decisions",
                    detail="404 Not found",
                ),
            ),
        ),
    ):
      result = runner.invoke(
          app,
          [
              "ontology-build",
              "--project-id=proj",
              "--dataset-id=ds",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--session-ids=sess1",
              "--validate-binding",
          ],
      )

    assert result.exit_code == 1
    # The orchestrator must not have been invoked — extraction
    # would have spent AI.GENERATE tokens.
    mock_build.assert_not_called()
    assert "binding validation failed" in result.output

  @patch("google.cloud.bigquery.Client")
  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_validate_binding_strict_short_circuits_on_nullable_keys(
      self, mock_build, _mock_client, tmp_path
  ):
    """--validate-binding-strict: a NULLABLE primary-key column
    should escalate from advisory warning to hard failure and
    short-circuit before extraction."""
    from bigquery_agent_analytics.binding_validation import BindingValidationFailure
    from bigquery_agent_analytics.binding_validation import BindingValidationReport
    from bigquery_agent_analytics.binding_validation import FailureCode

    ont, bnd = self._write_specs(tmp_path)

    with patch(
        "bigquery_agent_analytics.binding_validation"
        ".validate_binding_against_bigquery",
        return_value=BindingValidationReport(
            failures=(
                BindingValidationFailure(
                    code=FailureCode.KEY_COLUMN_NULLABLE,
                    binding_element="Decision",
                    binding_path="binding.entities[0].properties[0].column",
                    bq_ref="p.d.decisions.decision_id",
                    detail="primary-key column is NULLABLE",
                ),
            ),
        ),
    ) as mock_validate:
      result = runner.invoke(
          app,
          [
              "ontology-build",
              "--project-id=proj",
              "--dataset-id=ds",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--session-ids=sess1",
              "--validate-binding-strict",
          ],
      )

    assert result.exit_code == 1
    mock_build.assert_not_called()
    _, kwargs = mock_validate.call_args
    assert kwargs["strict"] is True

  @patch("google.cloud.bigquery.Client")
  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_validate_binding_clean_proceeds_to_build(
      self, mock_build, _mock_client, tmp_path
  ):
    """Clean validation lets the build proceed normally."""
    from bigquery_agent_analytics.binding_validation import BindingValidationReport
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    ont, bnd = self._write_specs(tmp_path)
    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": True,
        "property_graph_status": "created",
        "spec": MagicMock(),
    }

    with patch(
        "bigquery_agent_analytics.binding_validation"
        ".validate_binding_against_bigquery",
        return_value=BindingValidationReport(),  # ok=True
    ):
      result = runner.invoke(
          app,
          [
              "ontology-build",
              "--project-id=proj",
              "--dataset-id=ds",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--session-ids=sess1",
              "--validate-binding",
          ],
      )

    assert result.exit_code == 0
    mock_build.assert_called_once()

  def test_validate_binding_with_spec_path_rejected(self, tmp_path):
    """--validate-binding requires --ontology/--binding (separated
    form). Combined --spec-path is incompatible because the
    validator needs the unresolved Ontology+Binding pair."""
    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--spec-path={self._SPEC_PATH}",
            "--session-ids=sess1",
            "--env=p.d",
            "--validate-binding",
        ],
    )
    assert result.exit_code == 2

  def test_both_flags_rejected(self, tmp_path):
    """--validate-binding and --validate-binding-strict are
    mutually exclusive."""
    ont, bnd = self._write_specs(tmp_path)
    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--ontology={ont}",
            f"--binding={bnd}",
            "--session-ids=sess1",
            "--validate-binding",
            "--validate-binding-strict",
        ],
    )
    assert result.exit_code == 2

  @patch("google.cloud.bigquery.Client")
  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_validate_binding_warnings_only_proceeds_to_build(
      self, mock_build, _mock_client, tmp_path
  ):
    """Warning-only validation path: --validate-binding emits the
    warning to stderr (so it shows up in CI logs) but still allows
    the build to proceed. Covers _run_binding_preflight()'s default-
    mode advisory branch — failures short-circuit, warnings don't.
    """
    from bigquery_agent_analytics.binding_validation import BindingValidationReport
    from bigquery_agent_analytics.binding_validation import BindingValidationWarning
    from bigquery_agent_analytics.binding_validation import FailureCode
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    ont, bnd = self._write_specs(tmp_path)
    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": True,
        "property_graph_status": "created",
        "spec": MagicMock(),
    }

    warning = BindingValidationWarning(
        code=FailureCode.KEY_COLUMN_NULLABLE,
        binding_element="Decision",
        binding_path="binding.entities[0].properties[0].column",
        bq_ref="p.d.decisions.decision_id",
        detail="primary-key column 'decision_id' is NULLABLE",
    )

    with patch(
        "bigquery_agent_analytics.binding_validation"
        ".validate_binding_against_bigquery",
        return_value=BindingValidationReport(warnings=(warning,)),
    ):
      result = runner.invoke(
          app,
          [
              "ontology-build",
              "--project-id=proj",
              "--dataset-id=ds",
              f"--ontology={ont}",
              f"--binding={bnd}",
              "--session-ids=sess1",
              "--validate-binding",
          ],
      )

    assert result.exit_code == 0
    # Build proceeded — the warning did not block extraction.
    mock_build.assert_called_once()
    # Warning is visible in CLI output (stderr is mixed into
    # result.output by default).
    assert "WARN: key_column_nullable" in result.output

  @patch("google.cloud.bigquery.Client")
  @patch("bigquery_agent_analytics.ontology_orchestrator.build_ontology_graph")
  def test_location_threaded_through_orchestrator(
      self, mock_build, _mock_client, tmp_path
  ):
    """ontology-build --location=EU forwards to build_ontology_graph
    so the orchestrator's BQ client targets the EU multi-region.
    Catches the regression where the CLI built without forwarding
    location."""
    from bigquery_agent_analytics.ontology_models import ExtractedGraph

    ont, bnd = self._write_specs(tmp_path)
    mock_build.return_value = {
        "graph_name": "g",
        "graph_ref": "proj.ds.g",
        "graph": ExtractedGraph(name="test"),
        "tables_created": {},
        "rows_materialized": {},
        "property_graph_created": True,
        "property_graph_status": "created",
        "spec": MagicMock(),
    }

    result = runner.invoke(
        app,
        [
            "ontology-build",
            "--project-id=proj",
            "--dataset-id=ds",
            f"--ontology={ont}",
            f"--binding={bnd}",
            "--session-ids=sess1",
            "--location=EU",
        ],
    )

    assert result.exit_code == 0
    _, kwargs = mock_build.call_args
    assert kwargs["location"] == "EU"
