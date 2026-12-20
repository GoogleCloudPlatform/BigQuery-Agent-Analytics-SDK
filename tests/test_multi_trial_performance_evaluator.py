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

"""Tests for the multi_trial module."""

import math
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.multi_trial_performance_evaluator import compute_pass_at_k
from bigquery_agent_analytics.multi_trial_performance_evaluator import compute_pass_pow_k
from bigquery_agent_analytics.multi_trial_performance_evaluator import MultiTrialPerformanceEvaluator
from bigquery_agent_analytics.multi_trial_performance_evaluator import MultiTrialReport
from bigquery_agent_analytics.multi_trial_performance_evaluator import TrialResult
from bigquery_agent_analytics.performance_evaluator import EvalStatus
from bigquery_agent_analytics.performance_evaluator import EvaluationResult
from bigquery_agent_analytics.performance_evaluator import MatchType
from bigquery_agent_analytics.performance_evaluator import PerformanceEvaluator
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceSelector

# ------------------------------------------------------------------ #
# Tests for compute_pass_at_k                                          #
# ------------------------------------------------------------------ #


class TestComputePassAtK:
  """Tests for compute_pass_at_k."""

  def test_all_pass(self):
    assert compute_pass_at_k(5, 5) == 1.0

  def test_none_pass(self):
    assert compute_pass_at_k(5, 0) == 0.0

  def test_some_pass(self):
    # P(>=1 pass in 3 trials) with 2 of 3 passing
    result = compute_pass_at_k(3, 2)
    assert 0.0 < result <= 1.0

  def test_one_of_many(self):
    result = compute_pass_at_k(10, 1)
    assert 0.0 < result <= 1.0

  def test_zero_trials(self):
    assert compute_pass_at_k(0, 0) == 0.0

  def test_more_passed_than_trials(self):
    # Edge case: should cap at 1.0
    assert compute_pass_at_k(3, 5) == 1.0

  def test_explicit_k_less_than_num_trials(self):
    assert compute_pass_at_k(10, 5, k=3) == pytest.approx(
        1.0 - math.comb(5, 3) / math.comb(10, 3)
    )
    assert compute_pass_at_k(10, 8, k=2) == pytest.approx(1.0 - 1 / 45)
    assert compute_pass_at_k(10, 1, k=1) == pytest.approx(0.1)
    assert compute_pass_at_k(10, 2, k=9) == 1.0
    assert compute_pass_at_k(1000, 1, k=1) == pytest.approx(0.001)

  @pytest.mark.parametrize(
      ("num_trials", "num_passed", "k"),
      [
          (5, 2, 0),
          (5, 2, -1),
          (5, 2, 6),
          (0, 0, 1),
          (5, 2, True),
          (5, 2, 1.5),
          (True, 1, None),
          (5, False, None),
      ],
  )
  def test_invalid_inputs_raise(self, num_trials, num_passed, k):
    with pytest.raises(ValueError):
      compute_pass_at_k(num_trials, num_passed, k=k)


# ------------------------------------------------------------------ #
# Tests for compute_pass_pow_k                                         #
# ------------------------------------------------------------------ #


class TestComputePassPowK:
  """Tests for compute_pass_pow_k."""

  def test_all_pass(self):
    assert compute_pass_pow_k(5, 5) == 1.0

  def test_none_pass(self):
    assert compute_pass_pow_k(5, 0) == 0.0

  def test_some_pass(self):
    # (2/3)^3 ≈ 0.296
    result = compute_pass_pow_k(3, 2)
    assert abs(result - (2 / 3) ** 3) < 1e-9

  def test_half_pass(self):
    # (1/2)^2 = 0.25
    result = compute_pass_pow_k(2, 1)
    assert abs(result - 0.25) < 1e-9

  def test_zero_trials(self):
    assert compute_pass_pow_k(0, 0) == 0.0

  def test_more_passed_than_trials_clamped_to_one(self):
    assert compute_pass_pow_k(3, 5) == 1.0
    assert compute_pass_pow_k(10, 12, k=3) == 1.0

  def test_explicit_k(self):
    assert compute_pass_pow_k(10, 8, k=2) == pytest.approx(0.64)
    assert compute_pass_pow_k(10, 8, k=3) == pytest.approx(0.512)

  @pytest.mark.parametrize(
      ("num_trials", "num_passed", "k"),
      [
          (5, 2, 0),
          (5, 2, -2),
          (5, 2, True),
          (5, 2, 2.5),
          (True, 1, None),
          (5, True, None),
      ],
  )
  def test_invalid_inputs_raise(self, num_trials, num_passed, k):
    with pytest.raises(ValueError):
      compute_pass_pow_k(num_trials, num_passed, k=k)


# ------------------------------------------------------------------ #
# Tests for TrialResult model                                          #
# ------------------------------------------------------------------ #


class TestTrialResult:
  """Tests for TrialResult data model."""

  def test_basic(self):
    result = TrialResult(
        trial_index=0,
        passed=True,
        scores={"accuracy": 0.9},
    )
    assert result.trial_index == 0
    assert result.passed is True
    assert result.scores["accuracy"] == 0.9

  def test_defaults(self):
    result = TrialResult(trial_index=1, passed=False)
    assert result.scores == {}
    assert result.details == {}


# ------------------------------------------------------------------ #
# Tests for MultiTrialReport model                                     #
# ------------------------------------------------------------------ #


class TestMultiTrialReport:
  """Tests for MultiTrialReport data model."""

  def test_basic(self):
    report = MultiTrialReport(
        session_id="s1",
        num_trials=3,
        pass_at_k=0.9,
        pass_pow_k=0.5,
        per_trial_pass_rate=0.67,
    )
    assert report.session_id == "s1"
    assert report.num_trials == 3

  def test_defaults(self):
    report = MultiTrialReport(
        session_id="s1",
        num_trials=0,
    )
    assert report.trial_results == []
    assert report.pass_at_k == 0.0
    assert report.mean_scores == {}


# ------------------------------------------------------------------ #
# Tests for TrialRunner                                                #
# ------------------------------------------------------------------ #


class TestMultiTrialPerformanceEvaluator:
  """Tests for MultiTrialPerformanceEvaluator class."""

  def _make_evaluator(self, results):
    """Creates a mock evaluator returning given results."""
    evaluator = MagicMock(spec=PerformanceEvaluator)
    evaluator.evaluate_session = AsyncMock(side_effect=results)
    return evaluator

  @pytest.mark.asyncio
  async def test_run_trials_mixed(self):
    """Test 3 trials with 2 pass, 1 fail."""
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"accuracy": 0.9},
        ),
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.FAILED,
            scores={"accuracy": 0.3},
        ),
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"accuracy": 0.8},
        ),
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=3, concurrency=1
    )

    report = await runner.run_trials(session_id="s1")

    assert report.session_id == "s1"
    assert report.num_trials == 3
    assert len(report.trial_results) == 3
    assert report.per_trial_pass_rate == pytest.approx(2 / 3)
    assert report.pass_at_k > 0.0
    assert report.pass_pow_k > 0.0
    assert "accuracy" in report.mean_scores
    assert "accuracy" in report.score_std_dev

  @pytest.mark.asyncio
  async def test_run_trials_all_pass(self):
    """Test all trials pass."""
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"metric": 1.0},
        )
        for _ in range(3)
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=3, concurrency=3
    )

    report = await runner.run_trials(session_id="s1")

    assert report.per_trial_pass_rate == 1.0
    assert report.pass_at_k == 1.0
    assert report.pass_pow_k == 1.0

  @pytest.mark.asyncio
  async def test_run_trials_all_fail(self):
    """Test all trials fail."""
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.FAILED,
            scores={"metric": 0.1},
        )
        for _ in range(3)
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=3, concurrency=3
    )

    report = await runner.run_trials(session_id="s1")

    assert report.per_trial_pass_rate == 0.0
    assert report.pass_at_k == 0.0
    assert report.pass_pow_k == 0.0

  @pytest.mark.asyncio
  async def test_run_trials_batch(self):
    """Test batch evaluation with 2 tasks."""
    results = [
        # Task 1 trials
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"m": 0.9},
        ),
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"m": 0.8},
        ),
        # Task 2 trials
        EvaluationResult(
            session_id="s2",
            eval_status=EvalStatus.FAILED,
            scores={"m": 0.2},
        ),
        EvaluationResult(
            session_id="s2",
            eval_status=EvalStatus.FAILED,
            scores={"m": 0.1},
        ),
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=2, concurrency=1
    )

    dataset = [
        {"session_id": "s1"},
        {"session_id": "s2"},
    ]
    reports = await runner.run_trials_batch(dataset)

    assert len(reports) == 2
    assert reports[0].session_id == "s1"
    assert reports[0].per_trial_pass_rate == 1.0
    assert reports[1].session_id == "s2"
    assert reports[1].per_trial_pass_rate == 0.0

  @pytest.mark.asyncio
  async def test_run_trials_zero_results(self):
    """Test edge case with 0 trials."""
    evaluator = MagicMock(spec=PerformanceEvaluator)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=0, concurrency=1
    )

    report = await runner.run_trials(session_id="s1")

    assert report.num_trials == 0
    assert report.trial_results == []

  @pytest.mark.parametrize(
      ("kwargs", "match"),
      [
          ({"concurrency": 0}, "concurrency"),
          ({"concurrency": -1}, "concurrency"),
          ({"concurrency": False}, "concurrency"),
          ({"concurrency": 1.5}, "concurrency"),
          ({"num_trials": -1}, "num_trials"),
          ({"num_trials": True}, "num_trials"),
          ({"num_trials": 2.5}, "num_trials"),
          ({"num_trials": 5, "k": 0}, "k"),
          ({"num_trials": 5, "k": -1}, "k"),
          ({"num_trials": 5, "k": True}, "k"),
          ({"num_trials": 5, "k": 6}, "k"),
          ({"num_trials": 0, "k": 1}, "k"),
      ],
  )
  def test_init_validates_controls(self, kwargs, match):
    evaluator = MagicMock(spec=PerformanceEvaluator)
    with pytest.raises(ValueError, match=match):
      MultiTrialPerformanceEvaluator(evaluator, **kwargs)

  @pytest.mark.asyncio
  async def test_run_trials_with_explicit_k(self):
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED if i < 2 else EvalStatus.FAILED,
            scores={"accuracy": 1.0 if i < 2 else 0.0},
        )
        for i in range(5)
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=5, concurrency=2, k=2
    )

    report = await runner.run_trials(session_id="s1")

    assert report.per_trial_pass_rate == pytest.approx(0.4)
    assert report.pass_at_k == pytest.approx(
        1.0 - math.comb(3, 2) / math.comb(5, 2)
    )
    assert report.pass_pow_k == pytest.approx(0.4**2)

  def test_build_report_skips_missing_and_non_finite_scores(self):
    evaluator = MagicMock(spec=PerformanceEvaluator)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=3, concurrency=1
    )
    trial_results = [
        TrialResult(
            trial_index=0,
            passed=True,
            scores={
                "acc": 0.9,
                "only_nan": float("nan"),
                "mixed_inf": float("inf"),
                "zero": 0.0,
            },
        ),
        TrialResult(
            trial_index=1,
            passed=False,
            scores={},
        ),
        TrialResult(
            trial_index=2,
            passed=True,
            scores={
                "acc": 0.9,
                "only_nan": float("-inf"),
                "mixed_inf": 0.7,
                "zero": 0.0,
            },
        ),
    ]
    # Simulate a bool score injected via direct mutation.
    trial_results[0].scores["bool_only"] = True  # type: ignore[assignment]

    report = runner._build_report("s1", trial_results)

    assert report.mean_scores["acc"] == pytest.approx(0.9)
    assert report.score_std_dev["acc"] == 0.0
    assert "only_nan" not in report.mean_scores
    assert "only_nan" not in report.score_std_dev
    assert "bool_only" not in report.mean_scores
    assert "bool_only" not in report.score_std_dev
    assert report.mean_scores["mixed_inf"] == pytest.approx(0.7)
    assert report.score_std_dev["mixed_inf"] == 0.0
    assert report.mean_scores["zero"] == 0.0
    assert report.score_std_dev["zero"] == 0.0

  @pytest.mark.asyncio
  async def test_run_trials_forwards_selector_trace_and_custom_metrics(self):
    selector = TraceSelector(session_id="s1", user_id="u1")
    custom_fn = lambda _t, _gt, _gr: 1.0
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"custom": 1.0},
        )
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=1, concurrency=1
    )

    await runner.run_trials(
        session_id="s1",
        selector=selector,
        custom_metrics={"custom": custom_fn},
    )

    kwargs = evaluator.evaluate_session.await_args.kwargs
    assert kwargs["selector"] is selector
    assert kwargs["custom_metrics"] == {"custom": custom_fn}
    assert "trace" not in kwargs

    trace = Trace(trace_id="t1", session_id="s1", spans=[])
    evaluator2 = self._make_evaluator(results)
    runner2 = MultiTrialPerformanceEvaluator(
        evaluator2, num_trials=1, concurrency=1
    )
    await runner2.run_trials(session_id="s1", trace=trace)
    kwargs2 = evaluator2.evaluate_session.await_args.kwargs
    assert kwargs2["trace"] is trace
    assert "selector" not in kwargs2

  @pytest.mark.asyncio
  async def test_run_trials_rejects_conflicting_or_bad_selector_and_trace(self):
    evaluator = MagicMock(spec=PerformanceEvaluator)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=1, concurrency=1
    )
    selector = TraceSelector(session_id="s1", user_id="u1")
    trace = Trace(trace_id="t1", session_id="s1", spans=[])

    with pytest.raises(ValueError, match="either trace or selector"):
      await runner.run_trials(session_id="s1", selector=selector, trace=trace)
    with pytest.raises(TypeError, match="TraceSelector"):
      await runner.run_trials(session_id="s1", selector={"session_id": "s1"})
    with pytest.raises(ValueError, match="selector.session_id"):
      await runner.run_trials(
          session_id="s2",
          selector=TraceSelector(session_id="s1", user_id="u1"),
      )
    with pytest.raises(TypeError, match="Trace or SessionTrace"):
      await runner.run_trials(session_id="s1", trace="not-a-trace")
    with pytest.raises(ValueError, match="trace.session_id"):
      await runner.run_trials(session_id="s2", trace=trace)

  @pytest.mark.asyncio
  async def test_run_trials_batch_resolves_selector_and_custom_metrics(self):
    custom_fn = lambda _t, _gt, _gr: 1.0
    results = [
        EvaluationResult(
            session_id="s1",
            eval_status=EvalStatus.PASSED,
            scores={"m": 1.0},
        ),
        EvaluationResult(
            session_id="s2",
            eval_status=EvalStatus.PASSED,
            scores={"m": 0.8},
        ),
    ]
    evaluator = self._make_evaluator(results)
    runner = MultiTrialPerformanceEvaluator(
        evaluator, num_trials=1, concurrency=1
    )
    selector_obj = TraceSelector(session_id="s1", user_id="u1")

    reports = await runner.run_trials_batch(
        [
            {"selector": selector_obj},
            {
                "selector": {"session_id": "s2", "user_id": "u2"},
                "custom_metrics": {"m": custom_fn},
            },
        ]
    )

    assert [r.session_id for r in reports] == ["s1", "s2"]
    first_kwargs = evaluator.evaluate_session.await_args_list[0].kwargs
    second_kwargs = evaluator.evaluate_session.await_args_list[1].kwargs
    assert first_kwargs["selector"] == selector_obj
    assert second_kwargs["selector"] == TraceSelector(
        session_id="s2", user_id="u2"
    )
    assert second_kwargs["custom_metrics"] == {"m": custom_fn}

    with pytest.raises(ValueError, match="session_id or selector"):
      await runner.run_trials_batch([{}])
    with pytest.raises(TypeError, match="TraceSelector or mapping"):
      await runner.run_trials_batch([{"selector": "s1"}])
