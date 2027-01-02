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

"""Tests for the grader_pipeline module."""

import asyncio
from fractions import Fraction
import math
import numbers
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics.aggregate_grader import AggregateGrader
from bigquery_agent_analytics.aggregate_grader import AggregateVerdict
from bigquery_agent_analytics.aggregate_grader import BinaryStrategy
from bigquery_agent_analytics.aggregate_grader import GraderPipeline
from bigquery_agent_analytics.aggregate_grader import GraderResult
from bigquery_agent_analytics.aggregate_grader import MajorityStrategy
from bigquery_agent_analytics.aggregate_grader import WeightedStrategy
from bigquery_agent_analytics.evaluators import LLMAsJudge
from bigquery_agent_analytics.evaluators import SessionScore
from bigquery_agent_analytics.evaluators import SystemEvaluator
from bigquery_agent_analytics.performance_evaluator import EvalStatus
from bigquery_agent_analytics.performance_evaluator import EvaluationResult
from bigquery_agent_analytics.performance_evaluator import PerformanceEvaluator
from bigquery_agent_analytics.performance_evaluator import SessionTrace

# ------------------------------------------------------------------ #
# Tests for WeightedStrategy                                           #
# ------------------------------------------------------------------ #


class TestWeightedStrategy:
  """Tests for WeightedStrategy."""

  def test_equal_weights(self):
    strategy = WeightedStrategy(threshold=0.5)
    results = [
        GraderResult(grader_name="a", scores={"m": 0.8}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.6}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    # (0.8 + 0.6) / 2 = 0.7
    assert verdict.final_score == pytest.approx(0.7)
    assert verdict.passed is True

  def test_custom_weights(self):
    strategy = WeightedStrategy(
        weights={"a": 3.0, "b": 1.0},
        threshold=0.5,
    )
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.1}, passed=False),
    ]
    verdict = strategy.aggregate(results)
    # (0.9*3 + 0.1*1) / (3+1) = 2.8/4 = 0.7
    assert verdict.final_score == pytest.approx(0.7)
    assert verdict.passed is True

  def test_below_threshold(self):
    strategy = WeightedStrategy(threshold=0.8)
    results = [
        GraderResult(grader_name="a", scores={"m": 0.5}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.passed is False

  def test_score_equal_to_threshold_passes(self):
    """The threshold is inclusive: a score exactly on it passes."""
    strategy = WeightedStrategy(threshold=0.75)
    results = [
        GraderResult(grader_name="a", scores={"m": 1.0}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.5}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    # (1.0 + 0.5) / 2 = 0.75, exact in binary floating point.
    assert verdict.final_score == 0.75
    assert verdict.passed is True

  def test_zero_total_weight_scores_zero(self):
    """All-zero weights give a failing 0.0 instead of dividing by zero."""
    strategy = WeightedStrategy(weights={"a": 0.0, "b": 0.0}, threshold=0.5)
    results = [
        GraderResult(grader_name="a", scores={"m": 1.0}, passed=True),
        GraderResult(grader_name="b", scores={"m": 1.0}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.final_score == 0.0
    assert verdict.passed is False

  def test_metric_scores_averaged_per_grader(self):
    """A grader's metric scores are averaged, then weighted per grader."""
    strategy = WeightedStrategy(weights={"a": 3.0, "b": 1.0})
    results = [
        GraderResult(grader_name="a", scores={"x": 1.0, "y": 0.0}, passed=True),
        GraderResult(grader_name="b", scores={"z": 1.0}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    # a averages to 0.5: (0.5*3 + 1.0*1) / (3+1) = 0.625. Weighting each
    # metric on its own would give (1.0*3 + 0.0*3 + 1.0*1) / 7 = 0.571.
    assert verdict.final_score == pytest.approx(0.625)

  def test_empty_results(self):
    strategy = WeightedStrategy()
    verdict = strategy.aggregate([])
    assert verdict.strategy_name == "weighted"
    assert verdict.grader_results == []


# ------------------------------------------------------------------ #
# Tests for BinaryStrategy                                             #
# ------------------------------------------------------------------ #


class TestBinaryStrategy:
  """Tests for BinaryStrategy."""

  def test_all_pass(self):
    strategy = BinaryStrategy()
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.8}, passed=True),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.passed is True

  def test_one_fail(self):
    strategy = BinaryStrategy()
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.2}, passed=False),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.passed is False

  def test_empty_results(self):
    strategy = BinaryStrategy()
    verdict = strategy.aggregate([])
    assert verdict.strategy_name == "binary"


# ------------------------------------------------------------------ #
# Tests for MajorityStrategy                                           #
# ------------------------------------------------------------------ #


class TestMajorityStrategy:
  """Tests for MajorityStrategy."""

  def test_majority_pass(self):
    strategy = MajorityStrategy()
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.8}, passed=True),
        GraderResult(grader_name="c", scores={"m": 0.2}, passed=False),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.passed is True

  def test_majority_fail(self):
    strategy = MajorityStrategy()
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.2}, passed=False),
        GraderResult(grader_name="c", scores={"m": 0.1}, passed=False),
    ]
    verdict = strategy.aggregate(results)
    assert verdict.passed is False

  def test_tie(self):
    """With 2 graders, 1 pass 1 fail => not majority."""
    strategy = MajorityStrategy()
    results = [
        GraderResult(grader_name="a", scores={"m": 0.9}, passed=True),
        GraderResult(grader_name="b", scores={"m": 0.2}, passed=False),
    ]
    verdict = strategy.aggregate(results)
    # 1 > 2/2 = 1 is False (not strictly greater)
    assert verdict.passed is False

  def test_empty_results(self):
    strategy = MajorityStrategy()
    verdict = strategy.aggregate([])
    assert verdict.strategy_name == "majority"


class TestAggregateVerdict:
  """Tests for AggregateVerdict data model."""

  def test_verdict_properties(self):
    results = [
        GraderResult(
            grader_name="latency", scores={"latency": 0.9}, passed=True
        ),
        GraderResult(
            grader_name="correctness", scores={"correctness": 0.8}, passed=True
        ),
    ]
    verdict = AggregateVerdict(
        passed=True,
        final_score=0.85,
        grader_results=results,
        strategy_name="weighted",
    )

    assert verdict.passed is True
    assert verdict.final_score == 0.85
    assert len(verdict.grader_results) == 2
    assert verdict.strategy_name == "weighted"
    assert verdict.grader_results[0].grader_name == "latency"
    assert verdict.grader_results[1].grader_name == "correctness"


# ------------------------------------------------------------------ #
# Tests for GraderPipeline                                             #
# ------------------------------------------------------------------ #


class TestAggregateGrader:
  """Tests for AggregateGrader."""

  @pytest.mark.asyncio
  async def test_system_grader(self):
    """Test pipeline with a system grader."""
    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
    ).add_system_grader(SystemEvaluator.latency(threshold_ms=5000))

    verdict = await pipeline.evaluate(
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 2000,
        }
    )

    assert verdict.passed is True
    assert len(verdict.grader_results) == 1
    assert verdict.grader_results[0].grader_name == "latency_evaluator"

  @pytest.mark.asyncio
  async def test_performance_evaluator_mocked(self):
    """Test pipeline with a mocked PerformanceEvaluator."""
    evaluator = PerformanceEvaluator(name="mock_evaluator")
    evaluator.evaluate_session = AsyncMock(
        return_value=EvaluationResult(
            session_id="s1",
            scores={"correctness": 0.8},
            eval_status=EvalStatus.PASSED,
        )
    )

    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
    ).add_performance_grader(evaluator)

    verdict = await pipeline.evaluate(
        session_id="s1",
        trace_text="User: hi",
        final_response="hello",
    )

    assert verdict.passed is True
    assert len(verdict.grader_results) == 1

  @pytest.mark.asyncio
  async def test_custom_grader(self):
    """Test pipeline with a custom grader."""

    def my_grader(ctx):
      return GraderResult(
          grader_name="custom",
          scores={"quality": 0.7},
          passed=True,
      )

    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
    ).add_custom_grader("custom", my_grader)

    verdict = await pipeline.evaluate()

    assert verdict.passed is True
    assert verdict.grader_results[0].grader_name == "custom"

  @pytest.mark.asyncio
  async def test_mixed_graders(self):
    """Test pipeline with system and performance graders."""
    evaluator = PerformanceEvaluator(name="mock_evaluator")
    evaluator.evaluate_session = AsyncMock(
        return_value=EvaluationResult(
            session_id="s1",
            scores={"correctness": 0.9},
            eval_status=EvalStatus.PASSED,
        )
    )

    pipeline = (
        AggregateGrader(BinaryStrategy())
        .add_system_grader(SystemEvaluator.latency(threshold_ms=5000))
        .add_performance_grader(evaluator)
    )

    verdict = await pipeline.evaluate(
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 2000,
        },
        trace_text="User: hi",
        final_response="hello",
    )

    assert verdict.passed is True
    assert len(verdict.grader_results) == 2

  @pytest.mark.asyncio
  async def test_performance_evaluator_real_fake(self):
    """Test pipeline with a fake PerformanceEvaluator overriding get_session_trace."""
    from bigquery_agent_analytics.performance_evaluator import ToolCall

    trace = SessionTrace(
        session_id="s1",
        user_id="u1",
        events=[],
        tool_calls=[
            ToolCall(tool_name="search", args={"q": "weather"}),
        ],
        final_response="The weather is sunny.",
    )

    class FakePerformanceEvaluator(PerformanceEvaluator):

      async def get_session_trace(self, session_id: str) -> SessionTrace:
        return trace

    evaluator = FakePerformanceEvaluator(
        project_id="p",
        dataset_id="d",
        name="fake_evaluator",
    )

    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
    ).add_performance_grader(evaluator)

    verdict = await pipeline.evaluate(
        session_id="s1",
        final_response="The weather is sunny.",
    )

    assert verdict.passed is True
    assert len(verdict.grader_results) == 1
    assert verdict.grader_results[0].passed is True

  @pytest.mark.asyncio
  async def test_chaining_api(self):
    """Test fluent builder chaining."""
    pipeline = (
        AggregateGrader(WeightedStrategy())
        .add_system_grader(SystemEvaluator.latency())
        .add_system_grader(SystemEvaluator.error_rate())
    )
    # Verify chaining works
    assert len(pipeline._graders) == 2

  @pytest.mark.asyncio
  @pytest.mark.parametrize("threshold", [0.5, 0.0])
  async def test_grader_exception_handled(self, threshold):
    """Test that grader exceptions produce a failed result at any threshold."""

    def bad_grader(ctx):
      raise ValueError("boom")

    pipeline = AggregateGrader(
        WeightedStrategy(threshold=threshold)
    ).add_custom_grader("bad", bad_grader)

    verdict = await pipeline.evaluate()

    assert verdict.passed is False
    assert verdict.grader_results[0].passed is False

  @pytest.mark.asyncio
  async def test_code_grader_legacy_alias(self):
    """Test that the legacy add_code_grader alias still works."""
    pipeline = GraderPipeline(WeightedStrategy(threshold=0.5)).add_code_grader(
        SystemEvaluator.latency(threshold_ms=5000)
    )
    verdict = await pipeline.evaluate(
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 2000,
        }
    )
    assert verdict.passed is True
    assert len(verdict.grader_results) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strategy",
    [
        WeightedStrategy(),
        WeightedStrategy(threshold=0.0),
        BinaryStrategy(),
        MajorityStrategy(),
    ],
)
@pytest.mark.parametrize(
    "scores, status, details",
    [
        ({}, EvalStatus.PASSED, {}),
        ({"quality": float("nan")}, EvalStatus.PASSED, {}),
        ({"quality": float("inf")}, EvalStatus.PASSED, {}),
        ({"quality": 1.0}, EvalStatus.NOT_EVALUATED, {}),
        (
            {"response_match": 1.0},
            EvalStatus.FAILED,
            {"errors": ["judge failed"]},
        ),
    ],
)
async def test_performance_grader_requires_valid_measured_evidence(
    strategy, scores, status, details
):
  evaluator = PerformanceEvaluator()
  evaluator.evaluate_session = AsyncMock(
      return_value=EvaluationResult(
          session_id="s1",
          scores=scores,
          eval_status=status,
          details=details,
      )
  )
  verdict = (
      await AggregateGrader(strategy)
      .add_performance_grader(evaluator)
      .evaluate(session_id="s1", final_response="expected")
  )
  assert verdict.passed is False
  assert verdict.final_score == 0.0
  assert verdict.grader_results[0].passed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actual, expected, passed",
    [("wrong", "right", False), ("right", "right", True)],
)
async def test_performance_grader_uses_real_golden_response_metric(
    actual, expected, passed
):
  evaluator = PerformanceEvaluator()
  evaluator.get_session_trace = AsyncMock(
      return_value=SessionTrace(
          session_id="s1",
          user_id=None,
          events=[],
          final_response=actual,
      )
  )
  verdict = (
      await AggregateGrader(WeightedStrategy())
      .add_performance_grader(evaluator)
      .evaluate(session_id="s1", final_response=expected)
  )
  assert verdict.passed is passed
  assert verdict.final_score == (1.0 if passed else 0.0)
  assert verdict.grader_results[0].scores == {
      "response_match": verdict.final_score
  }


@pytest.mark.asyncio
async def test_configured_performance_name_selects_its_aggregate_weight():
  evaluator = PerformanceEvaluator(name="quality")
  evaluator.get_session_trace = AsyncMock(
      return_value=SessionTrace(
          session_id="s1", user_id=None, events=[], final_response="wrong"
      )
  )
  pipeline = (
      AggregateGrader(
          WeightedStrategy(
              weights={"quality": 9.0, "other": 1.0}, threshold=0.4
          )
      )
      .add_performance_grader(evaluator)
      .add_custom_grader(
          "other",
          lambda _: GraderResult(
              grader_name="other", scores={"other": 1.0}, passed=True
          ),
      )
  )
  verdict = await pipeline.evaluate(session_id="s1", final_response="right")
  assert [r.grader_name for r in verdict.grader_results] == ["quality", "other"]
  assert verdict.grader_results[0].scores == {"response_match": 0.0}
  assert verdict.final_score == pytest.approx(0.1)
  assert verdict.passed is False
  assert PerformanceEvaluator().name == "performance_evaluator"


class _RealScalar:
  """A ``numbers.Real`` that is neither an ``int`` nor a ``float``."""

  def __init__(self, value):
    self._value = value

  def __float__(self):
    return float(self._value)


numbers.Real.register(_RealScalar)


def _fixed(name, score):
  """Returns a custom grader that always reports *score* as grader *name*."""
  return lambda _: GraderResult(grader_name=name, scores={"m": score})


class TestAggregateGraderWeightsAndValidation:
  """Regression tests for per-grader weights, validation, and finite scores (#916)."""

  @pytest.mark.asyncio
  async def test_add_grader_weights_applied_by_weighted_strategy(self):
    """Per-grader weight= arguments must be honored by WeightedStrategy."""
    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.6))
        .add_system_grader(
            SystemEvaluator.latency(threshold_ms=30000), weight=1.0
        )
        .add_system_grader(
            SystemEvaluator.error_rate(max_error_rate=0.1), weight=1.0
        )
        .add_custom_grader(
            "correctness_judge",
            lambda _: GraderResult(
                grader_name="correctness_judge",
                scores={"correctness": 0.0},
                passed=False,
            ),
            weight=2.0,
        )
    )
    verdict = await pipeline.evaluate(
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 1000,
            "tool_calls": 2,
            "tool_errors": 0,
        }
    )
    # (1.0*1 + 1.0*1 + 0.0*2) / (1 + 1 + 2) = 0.5 < 0.6
    assert verdict.final_score == pytest.approx(0.5)
    assert verdict.passed is False

  @pytest.mark.asyncio
  async def test_add_grader_weight_zero_is_preserved(self):
    """Explicit weight=0.0 must not fall back to 1.0."""
    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.8))
        .add_custom_grader(
            "primary",
            lambda _: GraderResult(
                grader_name="primary", scores={"m": 1.0}, passed=True
            ),
            weight=1.0,
        )
        .add_custom_grader(
            "informational",
            lambda _: GraderResult(
                grader_name="informational", scores={"m": 0.0}, passed=False
            ),
            weight=0.0,
        )
    )
    verdict = await pipeline.evaluate()
    assert verdict.final_score == pytest.approx(1.0)
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_all_zero_entry_weights_fail_even_at_zero_threshold(self):
    """Zero total weight has no weighted evidence and must not pass at threshold=0."""
    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.0)
    ).add_custom_grader(
        "zero",
        lambda _: GraderResult(
            grader_name="zero", scores={"m": 1.0}, passed=True
        ),
        weight=0.0,
    )
    verdict = await pipeline.evaluate()
    assert verdict.final_score == 0.0
    assert verdict.passed is False

  @pytest.mark.asyncio
  async def test_strategy_weights_override_entry_weight_for_named_grader(self):
    """WeightedStrategy.weights takes precedence while unlisted graders use entry weight."""
    pipeline = (
        AggregateGrader(WeightedStrategy(weights={"a": 3.0}, threshold=0.5))
        .add_custom_grader(
            "a",
            lambda _: GraderResult(
                grader_name="a", scores={"m": 1.0}, passed=True
            ),
            weight=0.5,
        )
        .add_custom_grader(
            "b",
            lambda _: GraderResult(
                grader_name="b", scores={"m": 0.0}, passed=False
            ),
            weight=2.0,
        )
    )
    verdict = await pipeline.evaluate()
    # a uses 3.0 (strategy override), b uses 2.0 (entry weight): 3 / 5 = 0.6
    assert verdict.final_score == pytest.approx(0.6)
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_duplicate_grader_names_keep_distinct_entry_weights(self):
    """Graders sharing a name keep their own positional weights when not in strategy.weights."""
    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.5))
        .add_custom_grader(
            "dup",
            lambda _: GraderResult(
                grader_name="dup", scores={"m": 1.0}, passed=True
            ),
            weight=1.0,
        )
        .add_custom_grader(
            "dup",
            lambda _: GraderResult(
                grader_name="dup", scores={"m": 0.0}, passed=False
            ),
            weight=3.0,
        )
    )
    verdict = await pipeline.evaluate()
    # (1.0*1 + 0.0*3) / 4 = 0.25
    assert verdict.final_score == pytest.approx(0.25)
    assert verdict.passed is False

  @pytest.mark.asyncio
  async def test_all_builder_methods_apply_weight(self):
    """Each add_*_grader builder forwards its own non-default weight."""
    llm_judge = LLMAsJudge.correctness(threshold=0.5)
    llm_judge.evaluate_session = AsyncMock(
        return_value=SessionScore(
            session_id="s1", scores={"correctness": 0.5}, passed=True
        )
    )
    perf_eval = PerformanceEvaluator(name="perf")
    perf_eval.evaluate_session = AsyncMock(
        return_value=EvaluationResult(
            session_id="s1",
            scores={"response_match": 0.2},
            eval_status=EvalStatus.FAILED,
        )
    )
    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.4))
        .add_system_grader(
            SystemEvaluator.latency(threshold_ms=5000), weight=2.0
        )
        .add_code_grader(
            SystemEvaluator.error_rate(max_error_rate=0.1), weight=3.0
        )
        .add_llm_grader(llm_judge, weight=4.0)
        .add_performance_grader(perf_eval, weight=5.0)
        .add_custom_grader("custom", _fixed("custom", 0.8), weight=6.0)
    )
    verdict = await pipeline.evaluate(
        session_id="s1",
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 1000,
            "tool_calls": 1,
            "tool_errors": 1,
        },
        trace_text="t",
        final_response="r",
    )
    llm_judge.evaluate_session.assert_awaited_once()
    perf_eval.evaluate_session.assert_awaited_once()
    assert [r.passed for r in verdict.grader_results] == [
        True,
        False,
        True,
        False,
        True,
    ]
    # Distinct scores (1.0, 0.0, 0.5, 0.2, 0.8) and weights (2..6) make each
    # builder's weight observable: 9.8 / 20 = 0.49.
    assert verdict.final_score == pytest.approx(0.49)
    assert verdict.passed is True

  @pytest.mark.asyncio
  @pytest.mark.parametrize("threshold", [0.5, 0.0])
  async def test_failed_grader_exception_preserves_entry_weight(
      self, threshold
  ):
    """A raising grader keeps its entry weight as 0.0 and fails the verdict."""

    def boom(_):
      raise RuntimeError("boom")

    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=threshold))
        .add_custom_grader(
            "ok",
            lambda _: GraderResult(
                grader_name="ok", scores={"m": 1.0}, passed=True
            ),
            weight=1.0,
        )
        .add_custom_grader("broken", boom, weight=3.0)
    )
    verdict = await pipeline.evaluate()
    assert verdict.final_score == pytest.approx(0.25)
    assert verdict.passed is False

  @pytest.mark.asyncio
  async def test_weighted_strategy_subclass_override_is_called(self):
    """Subclasses overriding WeightedStrategy.aggregate keep working with 1-arg signature."""
    called = []

    class CustomWeighted(WeightedStrategy):

      def aggregate(self, grader_results):
        called.append(len(grader_results))
        return super().aggregate(grader_results)

    pipeline = AggregateGrader(CustomWeighted()).add_custom_grader(
        "a",
        lambda _: GraderResult(grader_name="a", scores={"m": 0.8}, passed=True),
        weight=2.0,
    )
    verdict = await pipeline.evaluate()
    assert called == [1]
    assert verdict.final_score == pytest.approx(0.8)

  @pytest.mark.parametrize(
      "bad_weight",
      [-0.1, -5, float("nan"), float("inf"), float("-inf"), True, False, "1.0"],
  )
  def test_weighted_strategy_rejects_invalid_weights(self, bad_weight):
    with pytest.raises(ValueError, match="weights"):
      WeightedStrategy(weights={"a": bad_weight})

  @pytest.mark.parametrize(
      "bad_threshold",
      [float("nan"), float("inf"), float("-inf"), True, False, "0.5"],
  )
  def test_weighted_strategy_rejects_invalid_threshold(self, bad_threshold):
    with pytest.raises(ValueError, match="threshold"):
      WeightedStrategy(threshold=bad_threshold)

  @pytest.mark.parametrize(
      "bad_weight",
      [-1.0, float("nan"), float("inf"), float("-inf"), True, "2.0"],
  )
  def test_builder_methods_reject_invalid_weight(self, bad_weight):
    pipeline = AggregateGrader(WeightedStrategy())
    with pytest.raises(ValueError, match="weight"):
      pipeline.add_system_grader(SystemEvaluator.latency(), weight=bad_weight)
    with pytest.raises(ValueError, match="weight"):
      pipeline.add_code_grader(SystemEvaluator.latency(), weight=bad_weight)
    with pytest.raises(ValueError, match="weight"):
      pipeline.add_llm_grader(LLMAsJudge.correctness(), weight=bad_weight)
    with pytest.raises(ValueError, match="weight"):
      pipeline.add_performance_grader(PerformanceEvaluator(), weight=bad_weight)
    with pytest.raises(ValueError, match="weight"):
      pipeline.add_custom_grader(
          "c", lambda _: GraderResult(grader_name="c"), weight=bad_weight
      )

  def test_post_init_mutated_negative_weight_rejected_on_aggregate(self):
    strategy = WeightedStrategy(weights={"a": 1.0})
    strategy.weights["a"] = -1.0
    with pytest.raises(ValueError, match="weight"):
      strategy.aggregate(
          [GraderResult(grader_name="a", scores={"m": 1.0}, passed=True)]
      )

  def test_post_init_mutated_non_finite_threshold_rejected_on_aggregate(self):
    strategy = WeightedStrategy()
    strategy.threshold = float("nan")
    with pytest.raises(ValueError, match="threshold"):
      strategy.aggregate(
          [GraderResult(grader_name="a", scores={"m": 1.0}, passed=True)]
      )

  @pytest.mark.parametrize(
      "strategy",
      [
          WeightedStrategy(threshold=0.5),
          WeightedStrategy(threshold=0.0),
          BinaryStrategy(),
          MajorityStrategy(),
      ],
  )
  @pytest.mark.parametrize(
      "bad_score", [float("nan"), float("inf"), float("-inf")]
  )
  def test_strategies_fail_closed_on_non_finite_scores(
      self, strategy, bad_score
  ):
    verdict = strategy.aggregate(
        [GraderResult(grader_name="bad", scores={"m": bad_score}, passed=True)]
    )
    assert verdict.passed is False
    assert verdict.final_score == 0.0
    assert math.isfinite(verdict.final_score)

  @pytest.mark.parametrize("bad_score", [float("nan"), float("inf")])
  def test_strategies_do_not_let_non_finite_grader_pass_or_poison_mix(
      self, bad_score
  ):
    results = [
        GraderResult(grader_name="good", scores={"m": 1.0}, passed=True),
        GraderResult(grader_name="bad", scores={"m": bad_score}, passed=True),
    ]

    w_verdict = WeightedStrategy(threshold=0.6).aggregate(results)
    assert w_verdict.final_score == pytest.approx(0.5)
    assert w_verdict.passed is False

    b_verdict = BinaryStrategy().aggregate(results)
    assert b_verdict.passed is False
    assert math.isfinite(b_verdict.final_score)

    m_verdict = MajorityStrategy().aggregate(results)
    # Only 1 of 2 graders is valid+passed -> not a strict majority.
    assert m_verdict.passed is False
    assert math.isfinite(m_verdict.final_score)

  @pytest.mark.parametrize(
      "strategy",
      [
          WeightedStrategy(threshold=0.5),
          WeightedStrategy(threshold=0.0),
          BinaryStrategy(),
          MajorityStrategy(),
      ],
  )
  def test_strategies_handle_score_sum_overflow(self, strategy):
    verdict = strategy.aggregate(
        [
            GraderResult(
                grader_name="a",
                scores={"x": 1e308, "y": 1e308},
                passed=True,
            )
        ]
    )
    assert verdict.passed is False
    assert verdict.final_score == 0.0
    assert math.isfinite(verdict.final_score)

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "strategy",
      [
          WeightedStrategy(threshold=0.5),
          WeightedStrategy(threshold=0.0),
          BinaryStrategy(),
          MajorityStrategy(),
      ],
  )
  @pytest.mark.parametrize(
      "bad_score", [float("nan"), float("inf"), float("-inf")]
  )
  async def test_run_grader_sanitizes_non_finite_scores_across_grader_types(
      self, strategy, bad_score
  ):
    sys_eval = SystemEvaluator(name="sys")
    sys_eval.evaluate_session = MagicMock(
        return_value=SessionScore(
            session_id="s1", scores={"m": bad_score}, passed=True
        )
    )
    llm_eval = LLMAsJudge(name="llm")
    llm_eval.evaluate_session = AsyncMock(
        return_value=SessionScore(
            session_id="s1", scores={"m": bad_score}, passed=True
        )
    )
    perf_eval = PerformanceEvaluator(name="perf")
    perf_eval.evaluate_session = AsyncMock(
        return_value=EvaluationResult(
            session_id="s1",
            scores={"m": bad_score},
            eval_status=EvalStatus.PASSED,
        )
    )

    for build in (
        lambda p: p.add_system_grader(sys_eval),
        lambda p: p.add_llm_grader(llm_eval),
        lambda p: p.add_performance_grader(perf_eval),
        lambda p: p.add_custom_grader(
            "custom",
            lambda _: GraderResult(
                grader_name="custom", scores={"m": bad_score}, passed=True
            ),
        ),
    ):
      verdict = await build(AggregateGrader(strategy)).evaluate(
          session_summary={"session_id": "s1"},
          trace_text="t",
          final_response="r",
      )
      assert verdict.passed is False
      assert verdict.final_score == 0.0
      assert verdict.grader_results[0].scores == {}
      assert verdict.grader_results[0].passed is False

  def test_weighted_overflow_fails_closed_even_at_zero_threshold(self):
    verdict = WeightedStrategy(
        weights={"a": 1e308, "b": 1e308}, threshold=0.0
    ).aggregate(
        [
            GraderResult(grader_name="a", scores={"m": 1.0}, passed=True),
            GraderResult(grader_name="b", scores={"m": 1.0}, passed=True),
        ]
    )
    assert verdict.passed is False
    assert verdict.final_score == 0.0

  @pytest.mark.asyncio
  @pytest.mark.parametrize("threshold", [0.5, 0.0])
  async def test_custom_grader_returning_non_grader_result_fails_cleanly(
      self, threshold
  ):
    pipeline = AggregateGrader(
        WeightedStrategy(threshold=threshold)
    ).add_custom_grader("bad_return", lambda _: None)
    verdict = await pipeline.evaluate()
    assert verdict.passed is False
    assert verdict.final_score == 0.0
    assert verdict.grader_results[0].grader_name == "bad_return"
    assert verdict.grader_results[0].passed is False

  @pytest.mark.parametrize(
      "strategy",
      [WeightedStrategy(threshold=0.5), BinaryStrategy(), MajorityStrategy()],
  )
  def test_scoreless_passing_result_passes(self, strategy):
    verdict = strategy.aggregate(
        [GraderResult(grader_name="a", scores={}, passed=True)]
    )
    assert verdict.final_score == 1.0
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_scoreless_failing_result_is_not_invalid_evidence(self):
    """A legitimate scoreless failure scores 0.0, so it passes threshold=0.0."""
    result = GraderResult(grader_name="a", scores={}, passed=False)
    strategy = WeightedStrategy(threshold=0.0)
    pipeline = AggregateGrader(strategy).add_custom_grader(
        "a", lambda _: result
    )
    for verdict in (strategy.aggregate([result]), await pipeline.evaluate()):
      assert verdict.final_score == 0.0
      assert verdict.passed is True

  @pytest.mark.parametrize(
      "threshold, weights, scores, expected_score, expected_passed",
      [
          # Valid negative-scale evidence can pass a negative threshold.
          (-0.6, None, [{"m": -0.5}], -0.5, True),
          # Non-finite or overflowing evidence keeps the other graders' finite
          # score but never lets the verdict pass...
          (-0.3, None, [{"m": -0.5}, {"m": float("nan")}], -0.25, False),
          (0.5, None, [{"x": -1e308, "y": -1e308}, {"m": 1.0}], 0.5, False),
          # ...unless the grader that produced it has zero weight.
          (0.5, {"g1": 0.0}, [{"m": 1.0}, {"m": float("nan")}], 1.0, True),
      ],
  )
  def test_weighted_invalid_evidence_fails_closed_at_any_threshold(
      self, threshold, weights, scores, expected_score, expected_passed
  ):
    results = [
        GraderResult(grader_name=f"g{i}", scores=s, passed=True)
        for i, s in enumerate(scores)
    ]
    verdict = WeightedStrategy(weights, threshold=threshold).aggregate(results)
    assert verdict.final_score == pytest.approx(expected_score)
    assert verdict.passed is expected_passed

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "broken",
      [_fixed("b", float("nan")), lambda _: None, lambda _: 1 / 0],
      ids=["non_finite", "not_a_grader_result", "raises"],
  )
  async def test_zero_weight_invalid_grader_is_ignored(self, broken):
    for strategy, weight in (
        (WeightedStrategy(), 0.0),
        (WeightedStrategy(weights={"b": 0.0}), 1.0),
    ):
      verdict = (
          await AggregateGrader(strategy)
          .add_custom_grader("ok", _fixed("ok", 1.0))
          .add_custom_grader("b", broken, weight=weight)
          .evaluate()
      )
      assert verdict.final_score == pytest.approx(1.0)
      assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_sanitized_custom_result_keeps_subclass_and_fields(self):

    class DiagnosticResult(GraderResult):
      evaluation_error: str = ""

    original = DiagnosticResult(
        grader_name="c",
        scores={"m": float("nan")},
        evaluation_error="judge timed out",
    )
    verdict = (
        await AggregateGrader(WeightedStrategy())
        .add_custom_grader("c", lambda _: original)
        .evaluate()
    )
    sanitized = verdict.grader_results[0]
    assert type(sanitized) is DiagnosticResult
    assert sanitized.evaluation_error == "judge timed out"
    assert sanitized.scores == {}
    assert sanitized.passed is False
    assert math.isnan(original.scores["m"])  # The grader's object is untouched.

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "half", [Fraction(1, 2), _RealScalar(0.5)], ids=["fraction", "real"]
  )
  async def test_numbers_real_values_are_accepted(self, half):
    strategy = WeightedStrategy(weights={"a": half}, threshold=half)
    assert strategy.weights == {"a": 0.5}
    assert strategy.threshold == 0.5
    raw = GraderResult.model_construct(grader_name="a", scores={"m": half})
    verdict = (
        await AggregateGrader(strategy)
        .add_custom_grader("a", lambda _: raw)
        .add_custom_grader("b", _fixed("b", 1.0), weight=half)
        .evaluate()
    )
    # (0.5 * 0.5 + 1.0 * 0.5) / (0.5 + 0.5)
    assert verdict.final_score == pytest.approx(0.75)
    assert verdict.passed is True

  @pytest.mark.parametrize(
      "huge", [10**400, Fraction(10**400)], ids=["int", "fraction"]
  )
  def test_oversized_numbers_raise_value_error_or_fail_closed(self, huge):
    with pytest.raises(ValueError, match="weights"):
      WeightedStrategy(weights={"a": huge})
    with pytest.raises(ValueError, match="threshold"):
      WeightedStrategy(threshold=huge)
    with pytest.raises(ValueError, match="weight"):
      AggregateGrader(WeightedStrategy()).add_custom_grader(
          "c", _fixed("c", 1.0), weight=huge
      )
    result = GraderResult.model_construct(grader_name="a", scores={"m": huge})
    for strategy in (
        WeightedStrategy(threshold=0.0),
        BinaryStrategy(),
        MajorityStrategy(),
    ):
      verdict = strategy.aggregate([result])
      assert verdict.passed is False
      assert verdict.final_score == 0.0

  def test_negative_weight_rounding_to_zero_is_rejected(self):
    tiny = Fraction(1, 10**400)  # Converts to 0.0 (or -0.0 when negated).
    with pytest.raises(ValueError, match="weights"):
      WeightedStrategy(weights={"a": -tiny})
    with pytest.raises(ValueError, match="weight"):
      AggregateGrader(WeightedStrategy()).add_custom_grader(
          "c", _fixed("c", 1.0), weight=-tiny
      )
    strategy = WeightedStrategy(weights={"a": 1.0})
    strategy.weights["a"] = -tiny
    with pytest.raises(ValueError, match="weight"):
      strategy.aggregate([GraderResult(grader_name="a", scores={"m": 1.0})])
    assert WeightedStrategy(weights={"a": tiny}).weights == {"a": 0.0}
    negative_zero = WeightedStrategy(weights={"a": -0.0}).weights["a"]
    assert math.copysign(1.0, negative_zero) == 1.0  # Stored as 0.0.

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "forward, expected_score",
      [
          ("super", 0.25),
          ("super_copy", 0.25),
          ("super_subset", 1.0),
          ("super_rebuilt", 0.5),
          ("super_reordered", 0.5),
          ("other_strategy", 0.5),
      ],
  )
  async def test_entry_weights_reach_only_this_strategy_and_results(
      self, forward, expected_score
  ):
    """super().aggregate() keeps entry weights; other strategies/lists do not."""

    class Forwarding(WeightedStrategy):

      def aggregate(self, grader_results):
        if forward == "super":
          return super().aggregate(grader_results)
        if forward == "super_copy":
          return super().aggregate(list(grader_results))
        if forward == "super_subset":
          return super().aggregate(grader_results[:1])
        if forward == "super_rebuilt":
          return super().aggregate([r.model_copy() for r in grader_results])
        if forward == "super_reordered":
          grader_results.reverse()
          return super().aggregate(grader_results)
        return WeightedStrategy().aggregate(grader_results)

    verdict = (
        await AggregateGrader(Forwarding())
        .add_custom_grader("a", _fixed("a", 1.0))
        .add_custom_grader("b", _fixed("b", 0.0), weight=3.0)
        .evaluate()
    )
    assert verdict.final_score == pytest.approx(expected_score)

  @pytest.mark.asyncio
  async def test_entry_weights_do_not_outlive_evaluate(self):
    strategy = WeightedStrategy()
    verdict = (
        await AggregateGrader(strategy)
        .add_custom_grader("a", _fixed("a", 1.0))
        .add_custom_grader("b", _fixed("b", 0.0), weight=3.0)
        .evaluate()
    )
    assert verdict.final_score == pytest.approx(0.25)
    # Later direct calls only know the strategy's own weights.
    assert strategy.aggregate(verdict.grader_results).final_score == 0.5

  @pytest.mark.asyncio
  async def test_class_level_aggregate_patch_is_honored(self):
    patched = AggregateVerdict(strategy_name="patched")
    pipeline = AggregateGrader(WeightedStrategy()).add_custom_grader(
        "a", _fixed("a", 1.0)
    )
    with patch.object(
        WeightedStrategy, "aggregate", return_value=patched
    ) as mock_aggregate:
      verdict = await pipeline.evaluate()
    assert verdict is patched
    mock_aggregate.assert_called_once()

  @pytest.mark.asyncio
  async def test_concurrent_pipelines_sharing_a_strategy_stay_isolated(self):
    strategy = WeightedStrategy(threshold=0.0)

    async def not_evaluated(**_):
      await asyncio.sleep(0)  # Let the other pipeline run meanwhile.
      return EvaluationResult(
          session_id="s1", scores={}, eval_status=EvalStatus.NOT_EVALUATED
      )

    perf = PerformanceEvaluator(name="perf")
    perf.evaluate_session = AsyncMock(side_effect=not_evaluated)
    first = (
        AggregateGrader(strategy)
        .add_custom_grader("a", _fixed("a", 1.0))
        .add_performance_grader(perf, weight=3.0)
    )
    second = (
        AggregateGrader(strategy)
        .add_custom_grader("a", _fixed("a", 1.0), weight=3.0)
        .add_custom_grader("b", _fixed("b", 0.0))
    )
    v1, v2 = await asyncio.gather(
        first.evaluate(session_id="s1"), second.evaluate(session_id="s1")
    )
    assert v1.final_score == pytest.approx(0.25)
    assert v1.passed is False
    assert v2.final_score == pytest.approx(0.75)
    assert v2.passed is True

  @pytest.mark.asyncio
  async def test_nested_evaluate_keeps_inner_and_outer_verdicts_separate(self):
    strategy = WeightedStrategy(threshold=0.0)
    inner = (
        AggregateGrader(strategy)
        .add_custom_grader("ok", _fixed("ok", 1.0))
        .add_custom_grader("bad", _fixed("bad", float("nan")), weight=3.0)
    )
    inner_verdicts = []

    async def judge_via_inner_pipeline(**_):
      inner_verdicts.append(await inner.evaluate())
      return SessionScore(session_id="s1", scores={"m": 1.0})

    judge = LLMAsJudge(name="judge")
    judge.evaluate_session = AsyncMock(side_effect=judge_via_inner_pipeline)
    verdict = (
        await AggregateGrader(strategy)
        .add_llm_grader(judge)
        .add_custom_grader("zero", _fixed("zero", 0.0))
        .evaluate()
    )
    assert inner_verdicts[0].final_score == pytest.approx(0.25)
    assert inner_verdicts[0].passed is False
    assert verdict.final_score == pytest.approx(0.5)
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_evaluate_snapshots_graders_before_running_them(self):
    pipeline = AggregateGrader(WeightedStrategy())

    async def add_grader_mid_run(**_):
      pipeline.add_custom_grader("late", _fixed("late", 0.0), weight=5.0)
      return SessionScore(session_id="s1", scores={"m": 1.0})

    judge = LLMAsJudge(name="judge")
    judge.evaluate_session = AsyncMock(side_effect=add_grader_mid_run)
    verdict = await pipeline.add_llm_grader(judge).evaluate()
    assert [r.grader_name for r in verdict.grader_results] == ["judge"]
    assert verdict.final_score == pytest.approx(1.0)

  @pytest.mark.asyncio
  async def test_child_task_cannot_mark_the_parent_grader_invalid(self):
    helper = AggregateGrader(WeightedStrategy()).add_custom_grader(
        "bad", _fixed("bad", float("nan"))
    )

    async def judge_with_child_task(**_):
      # The child task runs a grader that gets sanitized as invalid.
      await asyncio.create_task(
          helper._run_grader(helper._graders[0], {}, "", "")
      )
      return SessionScore(session_id="s1", scores={"m": 1.0})

    judge = LLMAsJudge(name="judge")
    judge.evaluate_session = AsyncMock(side_effect=judge_with_child_task)
    verdict = (
        await AggregateGrader(WeightedStrategy(threshold=0.0))
        .add_llm_grader(judge)
        .evaluate()
    )
    assert verdict.final_score == 1.0
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_stale_invalid_flag_does_not_leak_into_evaluate(self):
    helper = AggregateGrader(WeightedStrategy()).add_custom_grader(
        "bad", _fixed("bad", float("nan"))
    )
    # A direct _run_grader() call leaves the invalid flag set in this task.
    await helper._run_grader(helper._graders[0], {}, "", "")
    verdict = (
        await AggregateGrader(WeightedStrategy(threshold=0.0))
        .add_custom_grader("ok", _fixed("ok", 1.0))
        .evaluate()
    )
    assert verdict.passed is True

  @pytest.mark.asyncio
  async def test_sanitized_result_keeps_model_equality_and_serialization(self):
    verdict = (
        await AggregateGrader(WeightedStrategy(threshold=0.0))
        .add_custom_grader("c", _fixed("c", float("nan")))
        .evaluate()
    )
    sanitized = verdict.grader_results[0]
    lookalike = GraderResult(grader_name="c", scores={}, passed=False)
    assert verdict.passed is False
    assert sanitized == lookalike
    assert repr(sanitized) == repr(lookalike)
    assert sanitized.model_dump() == lookalike.model_dump()
    assert sanitized.model_dump_json() == lookalike.model_dump_json()
    assert verdict == AggregateVerdict(
        grader_results=[lookalike], strategy_name="weighted"
    )
    assert set(GraderResult.model_json_schema()["properties"]) == {
        "grader_name",
        "scores",
        "passed",
    }


@pytest.mark.asyncio
async def test_llm_grader_counts_an_unscored_criterion_as_zero():
  """The judge leaves an unscored criterion out of its scores; the grader
  still averages it as 0.0, so the weighted score doesn't go up."""
  judge = LLMAsJudge.correctness(threshold=0.0).add_criterion(
      "helpfulness",
      "H {trace_text} {final_response}",
      "helpfulness",
      threshold=0.0,
  )
  replies = {"H": "No score, sorry."}

  async def generate(model, contents, config):
    text = replies.get(contents.split(" ", 1)[0], '{"correctness": 9}')
    return MagicMock(text=text, candidates=[])

  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(side_effect=generate)
  with patch("google.genai.Client", return_value=client):
    verdict = (
        await AggregateGrader(WeightedStrategy(threshold=0.5))
        .add_llm_grader(judge)
        .evaluate(trace_text="trace", final_response="response")
    )

  [result] = verdict.grader_results
  assert result.scores == {"correctness": 0.9, "helpfulness": 0.0}
  assert result.passed is False
  assert verdict.final_score == pytest.approx(0.45)
  assert verdict.passed is False


@pytest.mark.asyncio
async def test_llm_grader_keeps_a_score_for_a_name_it_did_not_ask_for():
  """A score under a name that isn't one of the judge's criteria is kept
  next to the criteria's scores."""
  judge = LLMAsJudge.correctness(threshold=0.5)
  judge.evaluate_session = AsyncMock(
      return_value=SessionScore(
          session_id="",
          scores={"correctness": 0.8, "extra": 0.3},
          passed=True,
      )
  )

  verdict = (
      await AggregateGrader(WeightedStrategy(threshold=0.5))
      .add_llm_grader(judge)
      .evaluate(trace_text="trace", final_response="response")
  )

  [result] = verdict.grader_results
  assert result.scores == {"correctness": 0.8, "extra": 0.3}
  assert result.passed is True


class _OwnNamesJudge(LLMAsJudge):
  """A judge subclass that reports its own score names."""

  def __init__(self, scores, passed):
    super().__init__(name="own_names")
    self.add_criterion("quality", "{trace_text} {final_response}", "quality")
    self._result = SessionScore(session_id="", scores=scores, passed=passed)

  async def evaluate_session(self, trace_text, final_response):
    return self._result


@pytest.mark.asyncio
async def test_llm_grader_keeps_a_passing_subclass_scores_as_reported():
  """A passing session's scores are used as reported, so a subclass with
  its own score names doesn't get a 0.0 for a criterion it never scores."""
  judge = _OwnNamesJudge({"tone": 0.8, "clarity": 0.6}, passed=True)

  verdict = (
      await AggregateGrader(WeightedStrategy(threshold=0.5))
      .add_llm_grader(judge)
      .evaluate(trace_text="trace", final_response="response")
  )

  [result] = verdict.grader_results
  assert result.scores == {"tone": 0.8, "clarity": 0.6}
  assert result.passed is True
  assert verdict.final_score == pytest.approx(0.7)
  assert verdict.passed is True


@pytest.mark.asyncio
async def test_llm_grader_adds_zero_for_a_failed_subclass_criterion():
  """When the session failed, a criterion missing from the scores still
  counts as 0.0, for a subclass too."""
  judge = _OwnNamesJudge({"tone": 0.8}, passed=False)

  verdict = (
      await AggregateGrader(WeightedStrategy(threshold=0.3))
      .add_llm_grader(judge)
      .evaluate(trace_text="trace", final_response="response")
  )

  [result] = verdict.grader_results
  assert result.scores == {"quality": 0.0, "tone": 0.8}
  assert result.passed is False
  assert verdict.final_score == pytest.approx(0.4)


class _NoScoresJudge(LLMAsJudge):
  """A judge subclass that returns no scores and leaves ``passed`` as is."""

  def __init__(self):
    super().__init__(name="no_scores")
    self.add_criterion("quality", "{trace_text} {final_response}", "quality")

  async def evaluate_session(self, trace_text, final_response):
    return SessionScore(session_id="")


@pytest.mark.asyncio
async def test_llm_grader_passing_subclass_with_no_scores_averages_one():
  """A custom judge that reports no scores and keeps the default
  ``passed=True`` counts as a pass with no evidence against it, so it
  averages 1.0, the same as any other scoreless pass."""
  verdict = (
      await AggregateGrader(WeightedStrategy(threshold=0.5))
      .add_llm_grader(_NoScoresJudge())
      .evaluate(trace_text="trace", final_response="response")
  )

  [result] = verdict.grader_results
  assert result.scores == {}
  assert result.passed is True
  assert verdict.final_score == 1.0
  assert verdict.passed is True
