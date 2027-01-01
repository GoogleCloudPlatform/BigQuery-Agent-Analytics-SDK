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

"""Tests for the SDK evaluators module."""

from decimal import Decimal
from fractions import Fraction
import json
import sys
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics.evaluators import _parse_json_from_text
from bigquery_agent_analytics.evaluators import AI_GENERATE_JUDGE_BATCH_QUERY
from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT
from bigquery_agent_analytics.evaluators import EvaluationReport
from bigquery_agent_analytics.evaluators import LLM_JUDGE_BATCH_QUERY
from bigquery_agent_analytics.evaluators import LLMAsJudge
from bigquery_agent_analytics.evaluators import SESSION_SUMMARY_QUERY
from bigquery_agent_analytics.evaluators import SessionScore
from bigquery_agent_analytics.serialization import serialize
from bigquery_agent_analytics.system_evaluator import CodeEvaluator
from bigquery_agent_analytics.system_evaluator import SystemEvaluator


class TestSystemEvaluator:
  """Tests for SystemEvaluator class."""

  def test_custom_metric(self):
    evaluator = SystemEvaluator(name="test")
    evaluator.add_metric(
        name="custom",
        fn=lambda s: 0.8,
        threshold=0.5,
    )

    summary = {"session_id": "s1", "tool_calls": 5}
    score = evaluator.evaluate_session(summary)

    assert score.session_id == "s1"
    assert score.scores["custom"] == 0.8
    assert score.passed is True

  def test_custom_metric_fail(self):
    evaluator = SystemEvaluator(name="test")
    evaluator.add_metric(
        name="custom",
        fn=lambda s: 0.2,
        threshold=0.5,
    )

    score = evaluator.evaluate_session({"session_id": "s1"})

    assert score.scores["custom"] == 0.2
    assert score.passed is False

  def test_metric_exception_handled(self):
    evaluator = SystemEvaluator(name="test")
    evaluator.add_metric(
        name="broken",
        fn=lambda s: 1 / 0,
        threshold=0.5,
    )

    score = evaluator.evaluate_session({"session_id": "s1"})

    assert score.scores["broken"] == 0.0
    assert score.passed is False

  def test_metric_clamping(self):
    evaluator = SystemEvaluator(name="test")
    evaluator.add_metric(
        name="over",
        fn=lambda s: 1.5,
        threshold=0.5,
    )
    evaluator.add_metric(
        name="under",
        fn=lambda s: -0.5,
        threshold=0.0,
    )

    score = evaluator.evaluate_session({"session_id": "s1"})

    assert score.scores["over"] == 1.0
    assert score.scores["under"] == 0.0

  def test_chaining(self):
    evaluator = (
        SystemEvaluator(name="chain")
        .add_metric("a", lambda s: 0.9)
        .add_metric("b", lambda s: 0.7)
    )
    score = evaluator.evaluate_session({"session_id": "s1"})
    assert "a" in score.scores
    assert "b" in score.scores


class TestSystemEvaluatorPrebuilt:
  """Tests for pre-built SystemEvaluator factories."""

  def test_latency_pass(self):
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_latency_ms": 2000,
        }
    )
    assert score.passed is True
    assert score.scores["latency"] == 1.0

  def test_latency_fail(self):
    evaluator = SystemEvaluator.latency(threshold_ms=1000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_latency_ms": 2000,
        }
    )
    assert score.passed is False
    assert score.scores["latency"] == 0.0

  def test_latency_zero(self):
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_latency_ms": 0,
        }
    )
    assert score.scores["latency"] == 1.0

  def test_turn_count_pass(self):
    evaluator = SystemEvaluator.turn_count(max_turns=10)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "turn_count": 3,
        }
    )
    assert score.passed is True
    assert score.scores["turn_count"] == 1.0

  def test_turn_count_fail(self):
    evaluator = SystemEvaluator.turn_count(max_turns=5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "turn_count": 8,
        }
    )
    assert score.passed is False

  def test_error_rate_pass(self):
    evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "tool_calls": 20,
            "tool_errors": 1,
        }
    )
    assert score.passed is True

  def test_error_rate_fail(self):
    evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "tool_calls": 10,
            "tool_errors": 5,
        }
    )
    assert score.passed is False

  def test_error_rate_no_calls(self):
    evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "tool_calls": 0,
            "tool_errors": 0,
        }
    )
    assert score.scores["error_rate"] == 1.0


class TestPrebuiltRawBudgetBoundaries:
  """Regression tests: prebuilt gates compare raw observed <= budget.

  Prior implementation used normalized scores with a 0.5 pass cutoff,
  which caused every gate to effectively fire at ``budget / 2`` (e.g.
  ``SystemEvaluator.latency(threshold_ms=5000)`` failed at observed >
  2500 ms). These tests lock in the new raw-budget semantics and
  guard against regressions.
  """

  def test_latency_boundary_inclusive(self):
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "avg_latency_ms": 5000}
    )
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "avg_latency_ms": 5001}
    )
    # Observed == budget must PASS (regression: old impl failed here at
    # any value strictly above budget/2 = 2500).
    assert at_budget.passed is True
    assert at_budget.scores["latency"] == 1.0
    assert just_over.passed is False
    assert just_over.scores["latency"] == 0.0

  def test_latency_old_midpoint_now_passes(self):
    # The old normalized impl failed at 2501ms with threshold=5000; under
    # the new impl this is nowhere near the budget and must pass.
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    score = evaluator.evaluate_session(
        {"session_id": "s1", "avg_latency_ms": 2501}
    )
    assert score.passed is True
    assert score.scores["latency"] == 1.0

  def test_turn_count_boundary_inclusive(self):
    evaluator = SystemEvaluator.turn_count(max_turns=10)
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "turn_count": 10}
    )
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "turn_count": 11}
    )
    assert at_budget.passed is True
    assert just_over.passed is False

  def test_turn_count_old_midpoint_now_passes(self):
    evaluator = SystemEvaluator.turn_count(max_turns=10)
    score = evaluator.evaluate_session({"session_id": "s1", "turn_count": 6})
    # Old impl: 1.0 - 6/10 = 0.4 -> fail. New: 6 <= 10 -> pass.
    assert score.passed is True

  def test_error_rate_boundary_inclusive(self):
    evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "tool_calls": 10, "tool_errors": 1}
    )
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "tool_calls": 10, "tool_errors": 2}
    )
    assert at_budget.passed is True
    assert just_over.passed is False

  def test_token_efficiency_boundary_inclusive(self):
    evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "total_tokens": 50000}
    )
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "total_tokens": 50001}
    )
    assert at_budget.passed is True
    assert just_over.passed is False

  def test_ttft_boundary_inclusive(self):
    evaluator = SystemEvaluator.ttft(threshold_ms=1000)
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "avg_ttft_ms": 1000}
    )
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "avg_ttft_ms": 1001}
    )
    assert at_budget.passed is True
    assert just_over.passed is False

  def test_cost_per_session_boundary_inclusive(self):
    evaluator = SystemEvaluator.cost_per_session(
        max_cost_usd=0.01,
        input_cost_per_1k=0.001,
        output_cost_per_1k=0.001,
    )
    # Cost at budget: (5000/1000 + 5000/1000) * 0.001 = 0.01 exactly.
    at_budget = evaluator.evaluate_session(
        {"session_id": "s1", "input_tokens": 5000, "output_tokens": 5000}
    )
    # Cost just over: 10001 input tokens at 0.001/1K -> 0.010001.
    just_over = evaluator.evaluate_session(
        {"session_id": "s2", "input_tokens": 10001, "output_tokens": 0}
    )
    assert at_budget.passed is True
    assert just_over.passed is False

  def test_observed_key_and_budget_in_details(self):
    """Per-metric detail must expose observed/budget for CLI output."""
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
    score = evaluator.evaluate_session(
        {"session_id": "s1", "avg_latency_ms": 6000}
    )
    detail = score.details.get("metric_latency")
    assert detail is not None
    assert detail["observed"] == 6000
    assert detail["budget"] == 5000
    assert detail["passed"] is False

  def test_error_rate_observed_fn_in_details(self):
    """Computed observed (errors/calls) surfaces in details via observed_fn."""
    evaluator = SystemEvaluator.error_rate(max_error_rate=0.1)
    score = evaluator.evaluate_session(
        {"session_id": "s1", "tool_calls": 10, "tool_errors": 5}
    )
    detail = score.details.get("metric_error_rate")
    assert detail is not None
    assert detail["observed"] == pytest.approx(0.5)
    assert detail["budget"] == pytest.approx(0.1)
    assert detail["passed"] is False

  def test_cost_observed_fn_in_details(self):
    """Computed cost surfaces in details via observed_fn."""
    evaluator = SystemEvaluator.cost_per_session(
        max_cost_usd=0.01,
        input_cost_per_1k=0.001,
        output_cost_per_1k=0.001,
    )
    score = evaluator.evaluate_session(
        {"session_id": "s1", "input_tokens": 20000, "output_tokens": 0}
    )
    detail = score.details.get("metric_cost")
    assert detail is not None
    # 20000 / 1000 * 0.001 = 0.02
    assert detail["observed"] == pytest.approx(0.02)
    assert detail["budget"] == pytest.approx(0.01)
    assert detail["passed"] is False


class TestLLMAsJudgePrebuilt:
  """Tests for pre-built LLMAsJudge factories."""

  def test_correctness_factory(self):
    judge = LLMAsJudge.correctness(threshold=0.7)
    assert judge.name == "correctness_judge"
    assert len(judge._criteria) == 1
    assert judge._criteria[0].name == "correctness"
    assert judge._criteria[0].threshold == 0.7

  def test_hallucination_factory(self):
    judge = LLMAsJudge.hallucination()
    assert judge.name == "hallucination_judge"
    assert judge._criteria[0].name == "faithfulness"

  def test_sentiment_factory(self):
    judge = LLMAsJudge.sentiment()
    assert judge.name == "sentiment_judge"
    assert judge._criteria[0].name == "sentiment"

  def test_custom_criterion(self):
    judge = LLMAsJudge(name="custom")
    judge.add_criterion(
        name="helpfulness",
        prompt_template="Rate helpfulness: {trace_text} {final_response}",
        score_key="helpfulness",
        threshold=0.6,
    )
    assert len(judge._criteria) == 1
    assert judge._criteria[0].name == "helpfulness"

  def test_chaining(self):
    judge = (
        LLMAsJudge(name="multi")
        .add_criterion("a", "p1 {trace_text} {final_response}", "a")
        .add_criterion("b", "p2 {trace_text} {final_response}", "b")
    )
    assert len(judge._criteria) == 2


class TestEvaluationReport:
  """Tests for EvaluationReport class."""

  def test_pass_rate(self):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="test_eval",
        total_sessions=10,
        passed_sessions=7,
        failed_sessions=3,
    )
    assert report.pass_rate == 0.7

  def test_pass_rate_zero(self):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="test_eval",
        total_sessions=0,
        passed_sessions=0,
        failed_sessions=0,
    )
    assert report.pass_rate == 0.0

  def test_summary(self):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="latency_evaluator",
        total_sessions=5,
        passed_sessions=3,
        failed_sessions=2,
        aggregate_scores={"latency": 0.65},
    )
    text = report.summary()
    assert "latency_evaluator" in text
    assert "5" in text
    assert "60%" in text
    assert "0.650" in text


class TestEvaluationReportSessionLists:
  """failed/passed_session_scores return the matching rows (issue #576)."""

  @staticmethod
  def _report():
    # Ids are deliberately out of sorted order, so an implementation that
    # reorders rows fails the order assertions.
    return EvaluationReport(
        dataset="test",
        evaluator_name="latency_evaluator",
        total_sessions=5,
        passed_sessions=3,
        failed_sessions=2,
        session_scores=[
            SessionScore(session_id="sess-5", scores={"latency": 1.0}),
            SessionScore(
                session_id="sess-9",
                scores={"latency": 0.0},
                passed=False,
                details={
                    "metric_latency": {"observed": 8000.0, "budget": 5000.0}
                },
                llm_feedback="slow tool call",
            ),
            SessionScore(session_id="sess-1", scores={"latency": 1.0}),
            SessionScore(
                session_id="sess-2",
                passed=False,
                details={"parse_error": True},
            ),
            SessionScore(session_id="sess-7", scores={"latency": 1.0}),
        ],
    )

  def test_failed_session_scores_lists_failed_rows_in_order(self):
    report = self._report()
    assert [s.session_id for s in report.failed_session_scores] == [
        "sess-9",
        "sess-2",
    ]

  def test_passed_session_scores_lists_passed_rows_in_order(self):
    report = self._report()
    assert [s.session_id for s in report.passed_session_scores] == [
        "sess-5",
        "sess-1",
        "sess-7",
    ]

  def test_session_lists_hold_the_report_rows(self):
    report = self._report()
    failed = report.failed_session_scores
    assert failed[0] is report.session_scores[1]
    assert failed[1] is report.session_scores[3]
    # The rows filter like session_scores rows, with every field intact.
    assert [s.session_id for s in failed if s.details.get("parse_error")] == [
        "sess-2"
    ]
    assert failed[0].llm_feedback == "slow tool call"
    assert failed[0].details["metric_latency"]["observed"] == 8000.0

  def test_session_lists_follow_later_changes_to_session_scores(self):
    report = self._report()
    # Read both lists first, so a cached result would go stale below.
    assert len(report.failed_session_scores) == 2
    assert len(report.passed_session_scores) == 3

    report.session_scores[0].passed = False
    report.session_scores.append(
        SessionScore(session_id="sess-3", passed=False)
    )

    assert [s.session_id for s in report.failed_session_scores] == [
        "sess-5",
        "sess-9",
        "sess-2",
        "sess-3",
    ]
    assert [s.session_id for s in report.passed_session_scores] == [
        "sess-1",
        "sess-7",
    ]

  def test_count_only_report_has_empty_session_lists(self):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="test_eval",
        total_sessions=10,
        passed_sessions=7,
        failed_sessions=3,
    )
    assert report.failed_session_scores == []
    assert report.passed_session_scores == []

  def test_session_lists_stay_out_of_serialized_report(self):
    report = self._report()
    payload = serialize(report)
    assert "failed_session_scores" not in payload
    assert "passed_session_scores" not in payload
    # The counts stay JSON numbers.
    assert payload["failed_sessions"] == 2
    assert payload["passed_sessions"] == 3
    # session_scores is serialized, so a consumer that rebuilds the
    # report from JSON gets the same lists back.
    rebuilt = EvaluationReport.model_validate(json.loads(json.dumps(payload)))
    assert [s.session_id for s in rebuilt.failed_session_scores] == [
        "sess-9",
        "sess-2",
    ]

  @pytest.mark.parametrize("mode", ["validation", "serialization"])
  def test_session_lists_leave_json_schema_unchanged(self, mode):
    # Pydantic copies the class docstring into the schema's top-level
    # description, and a computed_field would show up in the
    # serialization schema. Both must match the report before #576.
    schema = EvaluationReport.model_json_schema(mode=mode)
    assert schema["description"] == "Aggregate report from an evaluation run."
    assert "failed_session_scores" not in schema["properties"]
    assert "passed_session_scores" not in schema["properties"]
    assert schema["properties"]["failed_sessions"]["type"] == "integer"
    assert schema["properties"]["passed_sessions"]["type"] == "integer"


class TestParseJson:
  """Tests for JSON parsing helper."""

  def test_plain_json(self):
    result = _parse_json_from_text('{"score": 8, "justification": "good"}')
    assert result["score"] == 8

  def test_json_in_code_block(self):
    result = _parse_json_from_text('```json\n{"score": 7}\n```')
    assert result["score"] == 7

  def test_json_with_surrounding_text(self):
    result = _parse_json_from_text(
        'Here is my analysis: {"score": 9} That is all.'
    )
    assert result["score"] == 9

  @pytest.mark.parametrize("justification", ["unexpected }", "expected {"])
  def test_json_with_brace_in_string_and_surrounding_text(self, justification):
    text = (
        'Here is my analysis: {"score": 9, "justification": '
        f"{json.dumps(justification)}}} That is all."
    )
    result = _parse_json_from_text(text)
    assert result == {"score": 9, "justification": justification}

  def test_array_after_prose_comes_back_whole(self):
    text = 'Here are the scores: [{"score": 1}, {"score": 2}] Done.'
    assert _parse_json_from_text(text) == [{"score": 1}, {"score": 2}]

  def test_object_after_a_bracket_that_is_not_json(self):
    text = 'Scores [see below]: {"score": 9} Done.'
    assert _parse_json_from_text(text) == {"score": 9}

  @pytest.mark.parametrize(
      "text",
      [
          'Note [1]: {"score": 9}',
          'The agent called tool_calls[0] correctly. {"score": 9}',
          'Scale [1, 10]: {"score": 9}',
          '- [ ] facts checked\n{"score": 9}',
          'Step [1]:\n```json\n{"score": 9}\n```',
          'Required ["score"]: {"score": 9}',
          '[1] [2] [3] {"score": 9}',
          'Empty [] list: {"score": 9}',
          # The bracket ends right where the object starts.
          '[1]{"score": 9}',
      ],
  )
  def test_brackets_in_prose_before_an_object_are_skipped(self, text):
    # A JSON-looking bracket that ends before the object can't hide it.
    assert _parse_json_from_text(text) == {"score": 9}

  def test_array_after_a_bracket_that_is_not_json_comes_back_whole(self):
    text = 'Scores [see below]: [{"score": 1}, {"score": 2}]'
    assert _parse_json_from_text(text) == [{"score": 1}, {"score": 2}]

  def test_array_after_a_closed_bracket_comes_back_whole(self):
    # The scan goes on past "[1]" to the array that holds the first "{".
    text = 'Per [1]: [{"score": 1}, {"score": 2}]'
    assert _parse_json_from_text(text) == [{"score": 1}, {"score": 2}]

  @pytest.mark.parametrize("bracket", ["[1] ", "- [ ] checked\n"])
  def test_array_after_many_closed_brackets_comes_back_whole(self, bracket):
    # Brackets that decode don't count toward the limit on tries.
    text = bracket * 40 + '[{"a": 1}, {"a": 2}]'
    assert _parse_json_from_text(text) == [{"a": 1}, {"a": 2}]

  def test_array_nested_too_deeply_after_prose_returns_none(self):
    depth = 1_000_000
    text = "Here: " + "[" * depth + "]" * depth
    assert _parse_json_from_text(text) is None

  def test_array_after_a_brace_that_is_not_json_returns_none(self):
    # Unchanged: nothing after a "{" that doesn't parse is tried, since in
    # a cut-off reply that would return just a piece of it.
    text = 'Note {format}: [{"score": 1}, {"score": 2}]'
    assert _parse_json_from_text(text) is None

  def test_object_with_a_nested_array_after_prose(self):
    text = 'Analysis: {"tags": ["a"], "score": 9}'
    assert _parse_json_from_text(text) == {"tags": ["a"], "score": 9}

  def test_array_after_prose_without_objects(self):
    assert _parse_json_from_text("Scores: [1, 2, 3]") == [1, 2, 3]

  def test_many_brackets_before_an_object(self):
    # Only the first _MAX_ARRAY_STARTS failed "[" are tried, so this stays
    # fast, and the object is still found.
    from bigquery_agent_analytics import utils

    starts = []
    real_raw_decode = json.JSONDecoder.raw_decode

    def counting_raw_decode(decoder, s, idx=0):
      starts.append(s[idx])
      return real_raw_decode(decoder, s, idx)

    text = "Notes: " + "[x] " * 5000 + '{"score": 9}'
    with patch.object(json.JSONDecoder, "raw_decode", counting_raw_decode):
      assert _parse_json_from_text(text) == {"score": 9}
    assert starts.count("[") == utils._MAX_ARRAY_STARTS
    assert starts.count("{") == 1

  def test_scan_skips_past_an_array_that_decodes(self):
    # An array that decodes but ends before the "{" is skipped as a whole,
    # so the "[" inside it are not tried one by one.
    starts = []
    real_raw_decode = json.JSONDecoder.raw_decode

    def counting_raw_decode(decoder, s, idx=0):
      starts.append(s[idx])
      return real_raw_decode(decoder, s, idx)

    text = 'Refs: [1, [2], [3, [4]]] {"score": 9}'
    with patch.object(json.JSONDecoder, "raw_decode", counting_raw_decode):
      assert _parse_json_from_text(text) == {"score": 9}
    assert starts.count("[") == 1
    assert starts.count("{") == 1

  def test_array_after_prose_with_an_undecodable_element_returns_none(self):
    # Not just the first object of the array.
    text = (
        'Here are the scores: [{"score": 1}, '
        f'{{"score": {self._over_digit_limit()}}}]'
    )
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize(
      "text",
      [
          '[{"score": 9}, {"score":',
          '[{"score": 9}',
          '[{"score": 9},',
          '[{"score": 9}, {"score": 8',
          '[{"score": 9}, {"justification": "cut',
          'Here are the scores: [{"score": 9}, {"score":',
          'Scores:\n[\n  {"score": 9},\n  {"score":',
          '```json\n[{"score": 9}, {"score":\n```',
          '[[{"score": 9}, {"score":',
          '[1, {"score": 9}, {"score":',
          'Notes [1]: [{"score": 9}, {"score":',
          # Prose before the fence leaves the closing fence in place.
          'Here is my answer:\n```json\n[{"score": 9}, {"score":\n```',
          'Here is my answer:\n```json\n[{"score": 9}, "cut off...\n```',
          'Here is my answer:\n```\n[{"score": 9}, {"score": 8```',
          'Scores: [{"score": 9}, {"score":\n```',
      ],
  )
  def test_array_cut_off_before_it_closes_returns_none(self, text):
    # Not the first object, as if it were the whole reply.
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize(
      "text",
      [
          # The decoder reports these just before the end of the text, at
          # the start of the value that was cut off.
          '[{"score": 9}, {"score": 0.',
          '[{"score": 9}, {"score": -0.',
          '[{"score": 9}, {"exp": 1e',
          '[{"score": 9}, {"exp": 1e+',
          '[{"score": 9}, {"exp": 1.5E-',
          '[{"score": 9}, {"delta": -',
          '[{"score": 9}, {"passed": t',
          '[{"score": 9}, {"passed": tru',
          '[{"score": 9}, {"passed": fals',
          '[{"score": 9}, {"err": nul',
          '[{"score": 9}, {"flags": [true, f',
          '[{"score": 9}, {"note": "ok \\u',
          '[{"score": 9}, {"note": "ok \\u20',
          '[{"score": 9}, {"note": "\\ud83d\\ude0',
          'Scores: [{"score": 9}, {"score": 7.',
          '```json\n[{"score": 9}, {"passed": fal\n```',
          'Here is my answer:\n```json\n[{"score": 9}, {"passed": tru\n```',
          # A complete escape at the end: Python 3.10-3.12 report it as an
          # invalid escape just before the end, 3.13 as an unterminated string.
          '[{"score": 9}, {"note": "ok \\u0041',
          '[{"score": 9}, {"note": "fine \\u20ac',
          '[{"score": 9}, {"note": "fine \\u20ac ',
          '[{"score": 9}, {"note": "\\uD83D',
          '[{"score": 9}, {"note": "\\uD83D\\uDE00',
          '[{"score": 9}, {"\\u0041',
          '```json\n[{"score": 9}, {"note": "ok \\u0041\n```',
          'Here is my answer:\n```json\n[{"score": 9}, {"note": "\\u0041\n```',
      ],
  )
  def test_array_cut_off_partway_through_a_value_returns_none(self, text):
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize(
      "text",
      [
          # Invalid rather than cut off: something follows the first object
          # that can't start or continue a value, so it is still returned.
          '[{"score": 9},]',
          '[{"score": 9}x',
          '[{"score": 9}, {"v": 1.5.',
          '[{"score": 9}, {"v": 1e5e',
          '[{"score": 9}, {"v": 1e5.',
          '[{"score": 9}.',
          '[{"score": 9}, {"v": true.',
          '[{"score": 9}, {"v": .',
          '[{"score": 9}, {"v": trux',
          '[{"score": 9}, {"v": --',
          '[{"score": 9}, {"note": "\\uZZ',
          '[{"score": 9}, {"note": "\\u004Z',
          '[{"score": 9}, {"v": 1E5.',
          '[{"score": 9}, {"v": 1E5e',
          'Here is my answer:\n```json\n[{"score": 9},]\n```',
          'Here is my answer:\n```json\n[{"score": 9}x\n```',
      ],
  )
  def test_invalid_array_that_is_not_cut_off(self, text):
    assert _parse_json_from_text(text) == {"score": 9}

  @pytest.mark.parametrize(
      "text",
      [
          # A raw newline or tab inside a string is invalid JSON, so the
          # strict decoder stops there, before the end of the text.
          '[{"score": 9}, {"note": "line one\nline two',
          '[{"score": 9}, {"note": "a\tb", "score":',
          '[{"score": 9}, {"note": "a\nb", "passed": tru',
          'Scores: [{"score": 9}, {"note": "x\ny"}, {"score":',
          '```json\n[{"score": 9}, {"note": "a\nb", "score": 0.\n```',
          'Here is my answer:\n```json\n[{"score": 9}, {"note": "a\nb",'
          ' "score":\n```',
      ],
  )
  def test_array_cut_off_after_a_raw_control_character_returns_none(self, text):
    assert _parse_json_from_text(text) is None

  def test_complete_array_with_a_raw_control_character(self):
    # Not cut off, just invalid JSON, so the first object is still
    # returned, as it was before.
    text = 'Scores: [{"score": 9}, {"note": "a\nb"}]'
    assert _parse_json_from_text(text) == {"score": 9}

  @pytest.mark.parametrize(
      "prefix, suffix",
      [
          ("Scores: ", ""),
          ("```json\n", "\n```"),
          ("Here is my answer:\n```json\n", "\n```"),
      ],
  )
  @pytest.mark.parametrize(
      "rest",
      [
          # Cut off, then the same array closed.
          '"big": {big}',
          '"big": {big}}]',
          '"deep": ' + "[" * 50_000,
      ],
      ids=["big-cut", "big-closed", "deep-nesting"],
  )
  def test_raw_control_character_then_undecodable_value_returns_none(
      self, prefix, suffix, rest
  ):
    # Reading through the raw newline reaches an integer past Python's digit
    # limit or nesting too deep to decode. The array still can't be used, so
    # the first object isn't returned on its own, as without the newline.
    if "{big}" in rest:
      rest = rest.replace("{big}", self._over_digit_limit())
    text = prefix + '[{"score": 9}, {"note": "a\nb", ' + rest + suffix
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize(
      "note",
      [
          "a\n```py\nx\n```\nb",
          "ends with a fence\n```",
          'quotes \\"```\\" then a line\n',
      ],
      ids=["code-block", "fence-at-end", "escaped-quotes"],
  )
  @pytest.mark.parametrize(
      "prefix, suffix",
      [
          ("```json\n", "\n```"),
          ("```\n", "```"),
          ("```json\n", "\n```\nNote:\n```py\nx\n```"),
          ("```json\n", ""),
      ],
      ids=["fenced", "fenced-no-newline", "note-after", "no-closing-fence"],
  )
  def test_fence_inside_multiline_string_of_complete_fenced_array(
      self, prefix, suffix, note
  ):
    # A fence inside a string that spans lines isn't the closing fence. The
    # array is complete, so it is read as it is without the fences: invalid
    # JSON because of the raw newline, so the first object is returned.
    array = '[{"score": 9}, {"note": "' + note + '"}]'
    assert _parse_json_from_text(array) == {"score": 9}
    assert _parse_json_from_text(prefix + array + suffix) == {"score": 9}

  @pytest.mark.parametrize(
      "after",
      [
          'Hope "this" helps',
          'See "x" and ```py\ncode\n```',
          'See "x" and "```"\n```',
      ],
  )
  def test_cut_off_fenced_array_then_prose_with_quotes_returns_none(
      self, after
  ):
    # The reply is cut off inside a string, then the fence closes and prose
    # with quotes follows. Letting strings run across lines would pair those
    # quotes with the cut-off string, so the longer reading is used only
    # when it is one complete JSON value.
    text = '```json\n[{"score": 9}, {"note": "abc\n```\n' + after
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize(
      "prefix, suffix",
      [
          ("Scores: ", ""),
          ("```json\n", "\n```"),
          ("Here is my answer:\n```json\n", "\n```"),
      ],
  )
  def test_every_cut_through_raw_control_characters_returns_none(
      self, prefix, suffix
  ):
    array = (
        '[{"score": 9}, {"note": "line one\nline two\tend",'
        ' "score": 0.5, "why": "a\n\n", "ok": true}]'
    )
    cuts = [prefix + array[:end] + suffix for end in range(1, len(array))]
    assert [c for c in cuts if _parse_json_from_text(c) is not None] == []

  def test_fence_after_prose_does_not_decode_brackets_twice(self):
    # An array that fails well before the closing fence would fail the same
    # way without it, so it is decoded only once.
    starts = []
    real_raw_decode = json.JSONDecoder.raw_decode

    def counting_raw_decode(decoder, s, idx=0):
      starts.append(s[idx])
      return real_raw_decode(decoder, s, idx)

    text = 'Notes: [a [b [c\n```json\n{"score": 9}\n```'
    with patch.object(json.JSONDecoder, "raw_decode", counting_raw_decode):
      assert _parse_json_from_text(text) == {"score": 9}
    assert starts.count("[") == 3
    assert starts.count("{") == 1

  @pytest.mark.parametrize(
      "prefix, suffix",
      [
          ("Scores: ", ""),
          ("```json\n", "\n```"),
          ("Here is my answer:\n```json\n", "\n```"),
      ],
  )
  def test_every_cut_inside_an_array_returns_none(self, prefix, suffix):
    # A complete object comes first, so every cut inside the second one
    # would otherwise fall back to returning the first.
    array = (
        '[{"score": 9}, {"score": 0.5, "passed": true, "err": null,'
        ' "ok": false, "delta": -1.5e+10, "ratio": 2E-3, "big": 1E5,'
        ' "note": "fine \\u20ac \\uD83D\\uDE00 \\ud83d\\ude00 \\"q\\"",'
        ' "\\u0041": [1, -0, 0.25]}]'
    )
    cuts = [prefix + array[:end] + suffix for end in range(1, len(array))]
    assert [c for c in cuts if _parse_json_from_text(c) is not None] == []
    assert _parse_json_from_text(prefix + array + suffix)[1]["score"] == 0.5

  @pytest.mark.parametrize(
      "text",
      [
          # The "[" doesn't run to the end of the text, so it is prose.
          'He said ["hi] {"score": 9}',
          'a [ b [ c {"score": 9}',
          '[1, 2 {"score": 9}',
          '[{"score": 9} and more text',
          # Prose that ends like a cut-off value is still prose when an
          # object follows it.
          'Refer to [1. {"score": 9}',
          'Value [tru {"score": 9}',
          'Value [\\u0041 {"score": 9}',
          # Brackets in prose before a fenced object.
          'Step [1]:\n```json\n{"score": 9}\n```',
          'Step [1:\n```json\n{"score": 9}\n```',
      ],
  )
  def test_unclosed_bracket_in_prose_before_an_object(self, text):
    assert _parse_json_from_text(text) == {"score": 9}

  def test_empty_input(self):
    assert _parse_json_from_text("") is None
    assert _parse_json_from_text(None) is None

  def test_no_json(self):
    assert _parse_json_from_text("no json here") is None

  @staticmethod
  def _over_digit_limit():
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
      pytest.skip("Python integer string conversion limit is disabled")
    return "9" * (limit + 1)

  @pytest.mark.parametrize("prefix", ["", "Here is my analysis: "])
  def test_integer_over_digit_limit_returns_none(self, prefix):
    digits = self._over_digit_limit()
    assert _parse_json_from_text(f'{prefix}{{"score": {digits}}}') is None

  def test_array_with_an_undecodable_element_returns_none(self):
    # Not just the first object of the array.
    text = f'[{{"score": 1}}, {{"score": {self._over_digit_limit()}}}]'
    assert _parse_json_from_text(text) is None

  @pytest.mark.parametrize("prefix", ["", "Here is my analysis: "])
  def test_json_nested_too_deeply_returns_none(self, prefix):
    depth = 1_000_000
    text = prefix + '{"a": ' * depth + "1" + "}" * depth
    assert _parse_json_from_text(text) is None


class TestDefaultEndpoint:
  """Tests for DEFAULT_ENDPOINT constant."""

  def test_default_endpoint_value(self):
    assert DEFAULT_ENDPOINT == "gemini-3.8-flash"


class TestAIGenerateJudgeBatchQuery:
  """Tests for the AI.GENERATE judge batch query template."""

  def test_contains_ai_generate(self):
    assert "AI.GENERATE" in AI_GENERATE_JUDGE_BATCH_QUERY

  def test_contains_output_schema(self):
    assert "output_schema" in AI_GENERATE_JUDGE_BATCH_QUERY

  def test_contains_endpoint_placeholder(self):
    assert "{endpoint}" in AI_GENERATE_JUDGE_BATCH_QUERY

  def test_contains_score_and_justification(self):
    assert "score INT64" in AI_GENERATE_JUDGE_BATCH_QUERY
    assert "justification STRING" in AI_GENERATE_JUDGE_BATCH_QUERY

  def test_does_not_contain_ml_generate_text(self):
    assert "ML.GENERATE_TEXT" not in AI_GENERATE_JUDGE_BATCH_QUERY

  def test_legacy_template_uses_ml_generate_text(self):
    assert "ML.GENERATE_TEXT" in LLM_JUDGE_BATCH_QUERY
    assert "ml_generate_text_llm_result" in LLM_JUDGE_BATCH_QUERY


class TestEvaluateOrdersSessionsBeforeLimit:
  """``limit`` keeps the most recent sessions, the same ones on every run."""

  @pytest.mark.parametrize(
      "query",
      [
          SESSION_SUMMARY_QUERY,
          AI_GENERATE_JUDGE_BATCH_QUERY,
          LLM_JUDGE_BATCH_QUERY,
      ],
      ids=["session_summary", "ai_generate_judge", "ml_generate_text_judge"],
  )
  def test_latest_sessions_first_with_session_id_tiebreaker(self, query):
    before_limit = query[: query.index("LIMIT @trace_limit")].rstrip()
    assert before_limit.endswith("ORDER BY MAX(timestamp) DESC, session_id")


class TestSessionSummaryQuery:
  """Tests for SESSION_SUMMARY_QUERY token fields."""

  def test_contains_input_tokens(self):
    assert "input_tokens" in SESSION_SUMMARY_QUERY

  def test_contains_output_tokens(self):
    assert "output_tokens" in SESSION_SUMMARY_QUERY

  def test_contains_total_tokens(self):
    assert "total_tokens" in SESSION_SUMMARY_QUERY

  def test_contains_cached_tokens(self):
    assert "cached_tokens" in SESSION_SUMMARY_QUERY
    assert "cached_content_token_count" in SESSION_SUMMARY_QUERY

  def test_contains_cache_telemetry_events(self):
    assert "cache_telemetry_events" in SESSION_SUMMARY_QUERY


class TestTokenEfficiencyPrebuilt:
  """Tests for SystemEvaluator.token_efficiency() preset."""

  def test_zero_tokens(self):
    evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "total_tokens": 0,
        }
    )
    assert score.scores["token_efficiency"] == 1.0
    assert score.passed is True

  def test_under_budget(self):
    evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "total_tokens": 10000,
        }
    )
    # Binary gate: observed <= budget -> 1.0
    assert score.scores["token_efficiency"] == 1.0
    assert score.passed is True

  def test_over_budget(self):
    evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "total_tokens": 60000,
        }
    )
    assert score.scores["token_efficiency"] == 0.0
    assert score.passed is False

  def test_exactly_at_budget(self):
    evaluator = SystemEvaluator.token_efficiency(max_tokens=50000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "total_tokens": 50000,
        }
    )
    # Boundary is inclusive (observed <= budget).
    assert score.scores["token_efficiency"] == 1.0
    assert score.passed is True


class TestContextCacheHitRatePrebuilt:
  """Tests for SystemEvaluator.context_cache_hit_rate() preset."""

  def test_warm_cache_passes(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 950,
            "cache_telemetry_events": 2,
        }
    )
    assert score.scores["context_cache_hit_rate"] == pytest.approx(0.95)
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == pytest.approx(0.95)
    assert detail["budget"] == pytest.approx(0.5)
    assert detail["cached_tokens"] == 950
    assert detail["input_tokens"] == 1000
    assert detail["cache_telemetry_events"] == 2
    assert detail["cache_state"] == "warm"

  def test_cold_cache_fails(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 50,
            "cache_telemetry_events": 1,
        }
    )
    assert score.scores["context_cache_hit_rate"] == pytest.approx(0.05)
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == pytest.approx(0.05)
    assert detail["cache_state"] == "cold_start"

  def test_partial_cache_at_threshold_passes(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 500,
            "cache_telemetry_events": 1,
        }
    )
    assert score.scores["context_cache_hit_rate"] == pytest.approx(0.5)
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["cache_state"] == "partial"

  def test_missing_cache_telemetry_passes_by_default(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_telemetry_events": 0,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 1.0
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] is None
    assert detail["cache_state"] == "no_cache_telemetry"

  def test_missing_cache_telemetry_can_fail(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(
        min_hit_rate=0.5,
        fail_on_missing_telemetry=True,
    )
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_telemetry_events": 0,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 0.0
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] is None
    assert detail["cache_state"] == "no_cache_telemetry"

  def test_true_zero_cached_tokens_is_cold_start(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_telemetry_events": 1,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 0.0
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == 0.0
    assert detail["cache_state"] == "cold_start"

  def test_no_llm_input_passes(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_telemetry_events": 0,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 1.0
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == 1.0
    assert detail["cache_state"] == "no_llm_input"

  def test_cached_tokens_clamps_above_input_tokens(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 1200,
            "cache_telemetry_events": 1,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 1.0
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == 1.0
    assert detail["cache_state"] == "warm"

  def test_non_numeric_cached_tokens_fall_back_to_zero(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": {"bad": "shape"},
            "cache_telemetry_events": 1,
        }
    )
    assert score.scores["context_cache_hit_rate"] == 0.0
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == 0.0
    assert detail["cache_state"] == "cold_start"

  def test_legacy_cached_tokens_without_telemetry_count_is_observed(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 600,
        }
    )
    assert score.scores["context_cache_hit_rate"] == pytest.approx(0.6)
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] == pytest.approx(0.6)
    assert detail["cache_telemetry_events"] == 0

  def test_invalid_cache_state_thresholds_raise(self):
    with pytest.raises(ValueError, match="cold_start_rate"):
      SystemEvaluator.context_cache_hit_rate(
          cold_start_rate=0.9,
          warm_rate=0.1,
      )

  def test_invalid_min_hit_rate_negative_raises(self):
    with pytest.raises(ValueError, match="min_hit_rate"):
      SystemEvaluator.context_cache_hit_rate(min_hit_rate=-0.1)

  def test_invalid_min_hit_rate_above_one_raises(self):
    with pytest.raises(ValueError, match="min_hit_rate"):
      SystemEvaluator.context_cache_hit_rate(min_hit_rate=1.1)

  def test_string_min_hit_rate_is_coerced(self):
    evaluator = SystemEvaluator.context_cache_hit_rate(min_hit_rate="0.5")
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 950,
            "cache_telemetry_events": 1,
        }
    )
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["budget"] == pytest.approx(0.5)
    assert detail["threshold"] == pytest.approx(0.5)


class TestCostPerSessionPrebuilt:
  """Tests for SystemEvaluator.cost_per_session() preset."""

  def test_zero_tokens(self):
    evaluator = SystemEvaluator.cost_per_session(max_cost_usd=1.0)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 0,
            "output_tokens": 0,
        }
    )
    assert score.scores["cost"] == 1.0
    assert score.passed is True

  def test_under_budget(self):
    evaluator = SystemEvaluator.cost_per_session(
        max_cost_usd=1.0,
        input_cost_per_1k=0.001,
        output_cost_per_1k=0.002,
    )
    # Estimated cost = 0.02 USD, well under 1.0 USD budget -> 1.0
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 10000,
            "output_tokens": 5000,
        }
    )
    assert score.scores["cost"] == 1.0
    assert score.passed is True

  def test_over_budget(self):
    evaluator = SystemEvaluator.cost_per_session(
        max_cost_usd=0.01,
        input_cost_per_1k=1.0,
        output_cost_per_1k=1.0,
    )
    # Cost = (1000/1000)*1.0 + (1000/1000)*1.0 = 2.0
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "output_tokens": 1000,
        }
    )
    assert score.scores["cost"] == 0.0
    assert score.passed is False

  @pytest.mark.parametrize("strict", [False, True])
  @pytest.mark.parametrize(
      "summary", [{}, {"llm_calls": None}, {"llm_calls": 1}]
  )
  def test_missing_counts_have_no_observed_cost(self, strict, summary):
    evaluator = SystemEvaluator.cost_per_session(
        fail_on_missing_telemetry=strict
    )
    score = evaluator.evaluate_session({"session_id": "s1", **summary})
    detail = score.details["metric_cost"]
    assert score.passed is (not strict)
    assert detail["observed"] is None
    assert detail["cost_state"] == "missing_token_counts"
    assert detail["missing_token_counts"] == ["input_tokens", "output_tokens"]
    assert detail["known_cost_usd"] == 0.0

  @pytest.mark.parametrize(
      "summary, state",
      [
          ({"input_tokens": 0, "output_tokens": 0}, "estimated"),
          ({"llm_calls": 0, "input_tokens": None}, "no_model_calls"),
      ],
  )
  def test_zero_cost_is_known_even_in_strict_mode(self, summary, state):
    evaluator = SystemEvaluator.cost_per_session(fail_on_missing_telemetry=True)
    score = evaluator.evaluate_session({"session_id": "s1", **summary})
    assert score.passed
    assert score.details["metric_cost"]["observed"] == 0.0
    assert score.details["metric_cost"]["cost_state"] == state

  @pytest.mark.parametrize(
      "field, count, missing, expected, passed",
      [
          ("output_tokens", 1_000_000, "input_tokens", 1.25, False),
          ("output_tokens", 800_000, "input_tokens", 1.0, True),
          ("output_tokens", 800_001, "input_tokens", 1.00000125, False),
          ("input_tokens", 4_000_000, "output_tokens", 1.0, True),
          ("input_tokens", 4_000_001, "output_tokens", 1.00000025, False),
      ],
  )
  def test_known_subtotal_uses_raw_budget(
      self, field, count, missing, expected, passed
  ):
    summary = {"session_id": "s1", "llm_calls": 0, field: count, missing: None}
    score = SystemEvaluator.cost_per_session().evaluate_session(summary)
    detail = score.details["metric_cost"]
    assert score.passed is passed
    assert detail["observed"] is None
    assert detail["cost_state"] == "missing_token_counts"
    assert detail["known_cost_usd"] == pytest.approx(expected, abs=1e-12)
    assert detail["missing_token_counts"] == [missing]
    strict = SystemEvaluator.cost_per_session(fail_on_missing_telemetry=True)
    assert not strict.evaluate_session(summary).passed

  @pytest.mark.parametrize(
      "field", ["input_tokens", "output_tokens", "llm_calls"]
  )
  @pytest.mark.parametrize(
      "bad", [False, -1, float("inf"), float("nan"), "bad"]
  )
  def test_invalid_count_takes_priority_over_missing_data(self, field, bad):
    score = SystemEvaluator.cost_per_session().evaluate_session(
        {"session_id": "s1", field: bad}
    )
    assert not score.passed
    assert score.details["metric_cost"]["observed"] is None
    assert score.details["metric_cost"]["cost_state"] == "invalid_telemetry"


class TestTTFTPrebuilt:
  """Tests for SystemEvaluator.ttft() preset."""

  def test_zero_ttft(self):
    evaluator = SystemEvaluator.ttft(threshold_ms=1000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_ttft_ms": 0,
        }
    )
    assert score.scores["ttft"] == 1.0
    assert score.passed is True

  def test_under_threshold(self):
    evaluator = SystemEvaluator.ttft(threshold_ms=1000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_ttft_ms": 400,
        }
    )
    assert score.scores["ttft"] == 1.0
    assert score.passed is True

  def test_over_threshold(self):
    evaluator = SystemEvaluator.ttft(threshold_ms=500)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_ttft_ms": 800,
        }
    )
    assert score.scores["ttft"] == 0.0
    assert score.passed is False

  def test_none_ttft_defaults_to_zero(self):
    evaluator = SystemEvaluator.ttft(threshold_ms=1000)
    score = evaluator.evaluate_session(
        {
            "session_id": "s1",
            "avg_ttft_ms": None,
        }
    )
    assert score.scores["ttft"] == 1.0

  def test_evaluator_name(self):
    evaluator = SystemEvaluator.ttft()
    assert evaluator.name == "ttft_evaluator"


class TestSessionSummaryQueryTTFT:
  """Tests for avg_ttft_ms and hitl_events in SESSION_SUMMARY_QUERY."""

  def test_contains_avg_ttft_ms(self):
    assert "avg_ttft_ms" in SESSION_SUMMARY_QUERY

  def test_contains_hitl_events(self):
    assert "hitl_events" in SESSION_SUMMARY_QUERY

  def test_contains_time_to_first_token(self):
    assert "time_to_first_token_ms" in SESSION_SUMMARY_QUERY


class TestCodeEvaluatorAlias:
  """Regression tests for CodeEvaluator alias behavior."""

  def test_alias_identity(self):
    assert CodeEvaluator is SystemEvaluator

  def test_default_name(self):
    assert CodeEvaluator().name == "system_evaluator"
    assert SystemEvaluator().name == "system_evaluator"

  def test_prebuilt_isinstance(self):
    evaluator = CodeEvaluator.latency()
    assert isinstance(evaluator, CodeEvaluator)


_INTEGER_GATES = pytest.mark.parametrize(
    "factory,budget_arg,summary_key,metric",
    [
        pytest.param(
            SystemEvaluator.turn_count,
            "max_turns",
            "turn_count",
            "turn_count",
            id="turn_count",
        ),
        pytest.param(
            SystemEvaluator.token_efficiency,
            "max_tokens",
            "total_tokens",
            "token_efficiency",
            id="token_efficiency",
        ),
    ],
)


class TestSystemEvaluatorHardening:
  """Regression tests for issue #961 (non-finite scores, validation, telemetry)."""

  @pytest.mark.parametrize(
      "bad_score",
      [float("nan"), float("inf"), float("-inf"), True, False, "bad", None],
  )
  def test_non_finite_and_invalid_metric_scores_fail_closed(self, bad_score):
    evaluator = SystemEvaluator(name="hardening").add_metric(
        "m", lambda _s: bad_score, threshold=0.5
    )
    score = evaluator.evaluate_session({"session_id": "s1"})
    assert score.scores["m"] == 0.0
    assert score.passed is False
    assert score.details["metric_m"]["passed"] is False

  @pytest.mark.parametrize(
      "bad_score",
      [float("nan"), float("inf"), float("-inf"), True],
  )
  def test_non_finite_score_fails_even_at_zero_threshold(self, bad_score):
    evaluator = SystemEvaluator(name="zero_thresh").add_metric(
        "m", lambda _s: bad_score, threshold=0.0
    )
    score = evaluator.evaluate_session({"session_id": "s1"})
    assert score.scores["m"] == 0.0
    assert score.passed is False

  @pytest.mark.parametrize(
      "bad_threshold",
      [
          -0.1,
          1.1,
          float("nan"),
          float("inf"),
          float("-inf"),
          True,
          False,
          "0.5",
      ],
  )
  def test_add_metric_rejects_invalid_threshold(self, bad_threshold):
    evaluator = SystemEvaluator(name="test")
    with pytest.raises(ValueError, match="threshold"):
      evaluator.add_metric("m", lambda _s: 0.5, threshold=bad_threshold)

  @pytest.mark.parametrize(
      "bad_budget",
      [float("nan"), float("inf"), float("-inf"), True, "100"],
  )
  def test_add_metric_rejects_invalid_budget(self, bad_budget):
    evaluator = SystemEvaluator(name="test")
    with pytest.raises(ValueError, match="budget"):
      evaluator.add_metric("m", lambda _s: 0.5, budget=bad_budget)

  @pytest.mark.parametrize(
      "bad_value",
      [-1, -0.01, float("nan"), float("inf"), float("-inf"), True, "5000"],
  )
  def test_prebuilt_non_negative_float_budgets_reject_invalid(self, bad_value):
    with pytest.raises(ValueError, match="threshold_ms"):
      SystemEvaluator.latency(threshold_ms=bad_value)
    with pytest.raises(ValueError, match="threshold_ms"):
      SystemEvaluator.ttft(threshold_ms=bad_value)
    with pytest.raises(ValueError, match="max_cost_usd"):
      SystemEvaluator.cost_per_session(max_cost_usd=bad_value)
    with pytest.raises(ValueError, match="input_cost_per_1k"):
      SystemEvaluator.cost_per_session(input_cost_per_1k=bad_value)
    with pytest.raises(ValueError, match="output_cost_per_1k"):
      SystemEvaluator.cost_per_session(output_cost_per_1k=bad_value)

  @pytest.mark.parametrize(
      "bad_int",
      [
          -1,
          1.5,
          float("nan"),
          float("inf"),
          True,
          False,
          "10",
          pytest.param(10**400, id="10**400"),
      ],
  )
  def test_prebuilt_integer_budgets_reject_invalid(self, bad_int):
    with pytest.raises(ValueError, match="max_turns"):
      SystemEvaluator.turn_count(max_turns=bad_int)
    with pytest.raises(ValueError, match="max_tokens"):
      SystemEvaluator.token_efficiency(max_tokens=bad_int)

  @pytest.mark.parametrize(
      "bad_rate",
      [-0.1, 1.1, 100, float("nan"), float("inf"), True, False, "0.1"],
  )
  def test_error_rate_rejects_invalid_max_error_rate(self, bad_rate):
    with pytest.raises(ValueError, match="max_error_rate"):
      SystemEvaluator.error_rate(max_error_rate=bad_rate)

  @pytest.mark.parametrize(
      "kwargs,match",
      [
          ({"min_hit_rate": True}, "min_hit_rate"),
          ({"min_hit_rate": float("nan")}, "min_hit_rate"),
          ({"min_hit_rate": "nan"}, "min_hit_rate"),
          ({"min_hit_rate": float("inf")}, "min_hit_rate"),
          ({"cold_start_rate": False}, "cold_start_rate"),
          ({"cold_start_rate": float("nan")}, "cold_start_rate"),
          ({"cold_start_rate": "bad"}, "cold_start_rate"),
          ({"warm_rate": True}, "warm_rate"),
          ({"warm_rate": float("inf")}, "warm_rate"),
      ],
  )
  def test_context_cache_hit_rate_rejects_invalid_params(self, kwargs, match):
    with pytest.raises(ValueError, match=match):
      SystemEvaluator.context_cache_hit_rate(**kwargs)

  @pytest.mark.parametrize(
      "bad_obs",
      [float("nan"), float("inf"), float("-inf"), True],
  )
  def test_prebuilt_gates_fail_closed_on_non_finite_observations(self, bad_obs):
    lat = SystemEvaluator.latency(threshold_ms=5000).evaluate_session(
        {"session_id": "s1", "avg_latency_ms": bad_obs}
    )
    assert lat.scores["latency"] == 0.0
    assert lat.passed is False
    if not isinstance(bad_obs, bool):
      assert lat.details["metric_latency"]["observed"] is None

    turns = SystemEvaluator.turn_count(max_turns=10).evaluate_session(
        {"session_id": "s1", "turn_count": bad_obs}
    )
    assert turns.scores["turn_count"] == 0.0
    assert turns.passed is False

    toks = SystemEvaluator.token_efficiency(max_tokens=50000).evaluate_session(
        {"session_id": "s1", "total_tokens": bad_obs}
    )
    assert toks.scores["token_efficiency"] == 0.0
    assert toks.passed is False

    ttft = SystemEvaluator.ttft(threshold_ms=1000).evaluate_session(
        {"session_id": "s1", "avg_ttft_ms": bad_obs}
    )
    assert ttft.scores["ttft"] == 0.0
    assert ttft.passed is False

    err1 = SystemEvaluator.error_rate(max_error_rate=0.1).evaluate_session(
        {"session_id": "s1", "tool_calls": 10, "tool_errors": bad_obs}
    )
    assert err1.scores["error_rate"] == 0.0
    assert err1.passed is False
    assert err1.details["metric_error_rate"]["observed"] is None

    err2 = SystemEvaluator.error_rate(max_error_rate=0.1).evaluate_session(
        {"session_id": "s1", "tool_calls": bad_obs, "tool_errors": 5}
    )
    assert err2.scores["error_rate"] == 0.0
    assert err2.passed is False
    assert err2.details["metric_error_rate"]["observed"] is None

    cost = SystemEvaluator.cost_per_session(max_cost_usd=1.0).evaluate_session(
        {"session_id": "s1", "input_tokens": bad_obs, "output_tokens": 0}
    )
    assert cost.scores["cost"] == 0.0
    assert cost.passed is False
    assert cost.details["metric_cost"]["observed"] is None

  @_INTEGER_GATES
  @pytest.mark.parametrize(
      "budget,observed,expected_pass",
      [
          pytest.param(2**53, 2**53 + 1, False, id="int-one-over"),
          pytest.param(2**53 + 3, 2**53 + 3, True, id="int-at-budget"),
          pytest.param(
              10, Decimal("10.0000000000000001"), False, id="decimal-just-over"
          ),
          pytest.param(10, Decimal("10"), True, id="decimal-at-budget"),
          pytest.param(
              2**53, Fraction(2**53 + 1), False, id="fraction-one-over"
          ),
          pytest.param(10, None, True, id="none-counts-as-zero"),
      ],
  )
  def test_prebuilt_integer_gates_compare_the_count_exactly(
      self,
      factory,
      budget_arg,
      summary_key,
      metric,
      budget,
      observed,
      expected_pass,
  ):
    """A count a float can't hold exactly is not rounded onto the budget."""
    score = factory(**{budget_arg: budget}).evaluate_session(
        {"session_id": "s1", summary_key: observed}
    )
    assert score.scores[metric] == (1.0 if expected_pass else 0.0)
    assert score.passed is expected_pass
    detail = score.details[f"metric_{metric}"]
    assert detail["observed"] == observed
    assert detail["budget"] == budget

  @_INTEGER_GATES
  @pytest.mark.parametrize(
      "bad_obs",
      [
          pytest.param(10**400, id="10**400"),
          pytest.param(Decimal("1e400"), id="Decimal-1e400"),
          pytest.param(Decimal("sNaN"), id="Decimal-sNaN"),
          pytest.param(Decimal("NaN"), id="Decimal-NaN"),
          pytest.param(Decimal("-Infinity"), id="Decimal-neg-Infinity"),
          pytest.param(float("nan"), id="nan"),
          pytest.param(float("-inf"), id="-inf"),
          pytest.param(True, id="True"),
          pytest.param(False, id="False"),
          pytest.param("5", id="str"),
      ],
  )
  def test_prebuilt_integer_gates_fail_closed_before_comparing(
      self, factory, budget_arg, summary_key, metric, bad_obs
  ):
    """A count that is not a usable number fails, whatever it compares as."""
    score = factory(**{budget_arg: 10}).evaluate_session(
        {"session_id": "s1", summary_key: bad_obs}
    )
    assert score.scores[metric] == 0.0
    assert score.passed is False

  @pytest.mark.parametrize(
      "summary",
      [
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": float("nan"),
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": "nan",
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": float("nan"),
              "cached_tokens": 0,
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": float("inf"),
              "cached_tokens": float("inf"),
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": float("inf"),
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 10**400,
              "cached_tokens": 0,
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": 10**400,
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": 10**400,
          },
          {
              "session_id": "s1",
              "input_tokens": True,
              "cached_tokens": 0,
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": Decimal("sNaN"),
              "cached_tokens": 0,
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": Decimal("sNaN"),
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": Decimal("Infinity"),
              "cache_telemetry_events": 1,
          },
          {
              "session_id": "s1",
              "input_tokens": 1000,
              "cached_tokens": Decimal("1e400"),
              "cache_telemetry_events": 1,
          },
      ],
  )
  def test_context_cache_hit_rate_fails_closed_on_non_finite_telemetry(
      self, summary
  ):
    for min_rate in (0.5, 0.0):
      ev = SystemEvaluator.context_cache_hit_rate(min_hit_rate=min_rate)
      score = ev.evaluate_session(summary)
      assert score.scores["context_cache_hit_rate"] == 0.0
      assert score.passed is False
      detail = score.details["metric_context_cache_hit_rate"]
      assert detail["observed"] is None
      assert detail["cache_state"] == "cold_start"
      assert isinstance(detail["cached_tokens"], int)
      assert isinstance(detail["input_tokens"], int)
      assert isinstance(detail["cache_telemetry_events"], int)

  @pytest.mark.parametrize(
      "bad_events",
      [
          pytest.param(float("inf"), id="inf"),
          pytest.param(float("-inf"), id="-inf"),
          pytest.param(float("nan"), id="nan"),
          pytest.param(True, id="True"),
          pytest.param(False, id="False"),
          pytest.param(Decimal("Infinity"), id="Decimal-Infinity"),
          pytest.param(Decimal("-Infinity"), id="Decimal-neg-Infinity"),
          pytest.param(Decimal("NaN"), id="Decimal-NaN"),
          pytest.param(Decimal("sNaN"), id="Decimal-sNaN"),
          pytest.param(Decimal("1e400"), id="Decimal-1e400"),
          pytest.param(10**400, id="10**400"),
          pytest.param("inf", id="str-inf"),
          pytest.param("nan", id="str-nan"),
      ],
  )
  @pytest.mark.parametrize("cached_tokens", [0, 950])
  def test_context_cache_hit_rate_fails_closed_on_corrupt_telemetry_events(
      self, bad_events, cached_tokens
  ):
    summary = {
        "session_id": "s1",
        "input_tokens": 1000,
        "cached_tokens": cached_tokens,
        "cache_telemetry_events": bad_events,
    }
    for min_rate in (0.5, 0.0):
      for fail_on_missing in (False, True):
        ev = SystemEvaluator.context_cache_hit_rate(
            min_hit_rate=min_rate,
            fail_on_missing_telemetry=fail_on_missing,
        )
        score = ev.evaluate_session(summary)
        assert score.scores["context_cache_hit_rate"] == 0.0
        assert score.passed is False
        detail = score.details["metric_context_cache_hit_rate"]
        assert detail["passed"] is False
        assert detail["observed"] is None
        assert detail["cache_state"] == "cold_start"
        assert detail["cache_telemetry_events"] == 0
        assert detail["cached_tokens"] == cached_tokens
        assert detail["input_tokens"] == 1000

  @pytest.mark.parametrize(
      "missing",
      [
          {"cached_tokens": 0, "cache_telemetry_events": 0},
          {"cached_tokens": 0, "cache_telemetry_events": None},
          {"cached_tokens": None, "cache_telemetry_events": None},
          {"cached_tokens": None},
          {},
      ],
  )
  def test_context_cache_hit_rate_keeps_missing_telemetry_events_as_missing(
      self, missing
  ):
    """An event count of 0 or ``None`` is missing telemetry, not corrupt.

    So is an absent one when ``cached_tokens`` is absent or ``None``.
    """
    summary = {"session_id": "s1", "input_tokens": 1000, **missing}
    for fail_on_missing in (False, True):
      ev = SystemEvaluator.context_cache_hit_rate(
          min_hit_rate=0.5,
          fail_on_missing_telemetry=fail_on_missing,
      )
      score = ev.evaluate_session(summary)
      expected = 0.0 if fail_on_missing else 1.0
      assert score.scores["context_cache_hit_rate"] == expected
      assert score.passed is (not fail_on_missing)
      detail = score.details["metric_context_cache_hit_rate"]
      assert detail["observed"] is None
      assert detail["cache_state"] == "no_cache_telemetry"
      assert detail["cache_telemetry_events"] == 0

  def test_context_cache_hit_rate_nan_telemetry_events_keeps_details(self):
    ev = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = ev.evaluate_session(
        {
            "session_id": "s1",
            "input_tokens": 1000,
            "cached_tokens": 950,
            "cache_telemetry_events": float("nan"),
        }
    )
    assert score.scores["context_cache_hit_rate"] == 0.0
    assert score.passed is False
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["observed"] is None
    assert detail["cached_tokens"] == 950
    assert detail["input_tokens"] == 1000
    assert detail["cache_telemetry_events"] == 0
    assert detail["cache_state"] == "cold_start"

  @pytest.mark.parametrize("with_event_count", [True, False])
  def test_context_cache_hit_rate_overflowing_ratio_is_not_missing_telemetry(
      self, with_event_count
  ):
    """Finite counts whose ratio overflows are corrupt, not missing."""
    summary = {
        "session_id": "s1",
        "input_tokens": 1e-308,
        "cached_tokens": 1e308,
    }
    if with_event_count:
      summary["cache_telemetry_events"] = 1
    for min_rate in (0.5, 0.0):
      ev = SystemEvaluator.context_cache_hit_rate(min_hit_rate=min_rate)
      score = ev.evaluate_session(summary)
      assert score.scores["context_cache_hit_rate"] == 0.0
      assert score.passed is False
      detail = score.details["metric_context_cache_hit_rate"]
      assert detail["observed"] is None
      assert detail["cache_state"] == "cold_start"

  @pytest.mark.parametrize(
      "cache_fields",
      [
          {"cached_tokens": 0, "cache_telemetry_events": float("inf")},
          {"cached_tokens": 0, "cache_telemetry_events": True},
          {"cached_tokens": float("nan"), "cache_telemetry_events": 1},
      ],
  )
  def test_context_cache_hit_rate_without_llm_input_ignores_cache_fields(
      self, cache_fields
  ):
    """Cache fields are only read for a session that has LLM input."""
    ev = SystemEvaluator.context_cache_hit_rate(min_hit_rate=0.5)
    score = ev.evaluate_session(
        {"session_id": "s1", "input_tokens": 0, **cache_fields}
    )
    assert score.scores["context_cache_hit_rate"] == 1.0
    assert score.passed is True
    detail = score.details["metric_context_cache_hit_rate"]
    assert detail["cache_state"] == "no_llm_input"
