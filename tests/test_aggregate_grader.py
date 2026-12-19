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

import math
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
  async def test_grader_exception_handled(self):
    """Test that grader exceptions produce a failed result."""

    def bad_grader(ctx):
      raise ValueError("boom")

    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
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
    "strategy", [WeightedStrategy(), BinaryStrategy(), MajorityStrategy()]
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
    """add_system_grader, add_code_grader, add_llm_grader, add_performance_grader, add_custom_grader."""
    llm_judge = LLMAsJudge.correctness(threshold=0.5)
    llm_judge.evaluate_session = AsyncMock(
        return_value=SessionScore(
            session_id="s1", scores={"correctness": 0.0}, passed=False
        )
    )
    perf_eval = PerformanceEvaluator(name="perf")
    perf_eval.evaluate_session = AsyncMock(
        return_value=EvaluationResult(
            session_id="s1",
            scores={"response_match": 0.0},
            eval_status=EvalStatus.FAILED,
        )
    )
    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.5))
        .add_system_grader(
            SystemEvaluator.latency(threshold_ms=5000), weight=1.0
        )
        .add_code_grader(
            SystemEvaluator.error_rate(max_error_rate=0.1), weight=1.0
        )
        .add_llm_grader(llm_judge, weight=4.0)
        .add_performance_grader(perf_eval, weight=3.0)
        .add_custom_grader(
            "custom",
            lambda _: GraderResult(
                grader_name="custom", scores={"m": 1.0}, passed=True
            ),
            weight=1.0,
        )
    )
    verdict = await pipeline.evaluate(
        session_id="s1",
        session_summary={
            "session_id": "s1",
            "avg_latency_ms": 1000,
            "tool_calls": 1,
            "tool_errors": 0,
        },
        trace_text="t",
        final_response="r",
    )
    # Passing weights: 1 + 1 + 1 = 3; total weights: 1 + 1 + 4 + 3 + 1 = 10
    assert verdict.final_score == pytest.approx(0.3)
    assert verdict.passed is False

  @pytest.mark.asyncio
  async def test_failed_grader_exception_preserves_entry_weight(self):
    """A raising grader still contributes its configured entry weight as 0.0."""

    def boom(_):
      raise RuntimeError("boom")

    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.5))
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

  @pytest.mark.parametrize(
      "strategy",
      [WeightedStrategy(threshold=0.5), BinaryStrategy(), MajorityStrategy()],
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
      [WeightedStrategy(threshold=0.5), BinaryStrategy(), MajorityStrategy()],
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
      [WeightedStrategy(threshold=0.5), BinaryStrategy(), MajorityStrategy()],
  )
  @pytest.mark.parametrize("bad_score", [float("nan"), float("inf")])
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

    for build in (
        lambda p: p.add_system_grader(sys_eval),
        lambda p: p.add_llm_grader(llm_eval),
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
  async def test_custom_grader_returning_non_grader_result_fails_cleanly(self):
    pipeline = AggregateGrader(
        WeightedStrategy(threshold=0.5)
    ).add_custom_grader("bad_return", lambda _: None)
    verdict = await pipeline.evaluate()
    assert verdict.passed is False
    assert verdict.final_score == 0.0
    assert verdict.grader_results[0].grader_name == "bad_return"
    assert verdict.grader_results[0].passed is False
