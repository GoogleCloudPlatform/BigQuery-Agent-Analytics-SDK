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

"""Multi-trial evaluation runner with pass@k / pass^k metrics.

Wraps any ``PerformanceEvaluator`` to run N trials per task and
compute probabilistic pass-rate metrics that account for agent
non-determinism.

Example usage::

    from bigquery_agent_analytics import (
        PerformanceEvaluator, TrialRunner,
    )

    evaluator = PerformanceEvaluator(
        project_id="my-project",
        dataset_id="analytics",
    )
    runner = TrialRunner(evaluator, num_trials=5)

    report = await runner.run_trials(
        session_id="sess-123",
        golden_trajectory=[{"tool_name": "search", "args": {}}],
    )
    print(report.pass_at_k, report.pass_pow_k)
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
import statistics
from typing import Any, Callable, Optional

from pydantic import BaseModel
from pydantic import Field

from .performance_evaluator import EvalStatus
from .performance_evaluator import MatchType
from .performance_evaluator import PerformanceEvaluator
from .performance_evaluator import SessionTrace
from .trace import Trace
from .trace import TraceSelector

logger = logging.getLogger("bigquery_agent_analytics." + __name__)


# ------------------------------------------------------------------ #
# Data Models                                                          #
# ------------------------------------------------------------------ #


class TrialResult(BaseModel):
  """Result of a single trial."""

  trial_index: int = Field(description="Zero-based trial index.")
  passed: bool = Field(description="Whether this trial passed.")
  scores: dict[str, float] = Field(
      default_factory=dict,
      description="Metric scores for this trial.",
  )
  details: dict[str, Any] = Field(
      default_factory=dict,
      description="Additional trial details.",
  )


class MultiTrialReport(BaseModel):
  """Aggregate report across N trials of one task."""

  session_id: str = Field(description="The session ID evaluated.")
  num_trials: int = Field(description="Number of trials run.")
  trial_results: list[TrialResult] = Field(
      default_factory=list,
      description="Individual trial results.",
  )
  pass_at_k: float = Field(
      default=0.0,
      description="P(>=1 pass in k trials).",
  )
  pass_pow_k: float = Field(
      default=0.0,
      description="P(all k trials pass).",
  )
  per_trial_pass_rate: float = Field(
      default=0.0,
      description="Fraction of trials that passed.",
  )
  mean_scores: dict[str, float] = Field(
      default_factory=dict,
      description="Mean score per metric across trials.",
  )
  score_std_dev: dict[str, float] = Field(
      default_factory=dict,
      description="Standard deviation per metric across trials.",
  )


# ------------------------------------------------------------------ #
# Static Helpers                                                       #
# ------------------------------------------------------------------ #


def _require_int(value: Any, name: str) -> int:
  """Validates that *value* is a non-boolean integer."""
  if isinstance(value, bool) or not isinstance(value, numbers.Integral):
    raise ValueError(f"{name} must be an integer, got {value!r}")
  return int(value)


def compute_pass_at_k(
    num_trials: int,
    num_passed: int,
    k: Optional[int] = None,
) -> float:
  """Computes pass@k: P(>=1 pass in k trials).

  Uses the unbiased estimator ``1 - C(n - c, k) / C(n, k)`` where
  ``n = num_trials`` and ``c = min(num_passed, num_trials)``.  When
  ``k`` is omitted it defaults to ``num_trials``.

  Args:
      num_trials: Total number of trials (n).
      num_passed: Number of trials that passed (c).
      k: Sample size k (1 <= k <= num_trials). Defaults to ``num_trials``.

  Returns:
      Probability in ``[0.0, 1.0]`` that at least one of ``k`` trials passes.

  Raises:
      ValueError: If ``num_trials``, ``num_passed``, or ``k`` is not a
          non-boolean integer, or if ``k < 1`` or ``k > num_trials``.
  """
  n = _require_int(num_trials, "num_trials")
  c = _require_int(num_passed, "num_passed")
  if k is not None:
    k_val = _require_int(k, "k")
    if k_val < 1:
      raise ValueError(f"k must be >= 1, got {k_val}")
    if k_val > n:
      raise ValueError(f"k ({k_val}) cannot exceed num_trials ({n})")
  else:
    k_val = n

  if n <= 0 or c <= 0:
    return 0.0
  if c >= n or n - c < k_val:
    return 1.0

  # Use log-ratio + expm1 for numerical stability across large n and small pass
  # rates: 1 - C(n - c, k) / C(n, k) = 1 - prod_{i=0}^{k-1} (n - c - i)/(n - i).
  log_fail_prob = math.fsum(
      math.log((n - c - i) / (n - i)) for i in range(k_val)
  )
  return max(0.0, min(1.0, -math.expm1(log_fail_prob)))


def compute_pass_pow_k(
    num_trials: int,
    num_passed: int,
    k: Optional[int] = None,
) -> float:
  """Computes pass^k: P(all k trials pass).

  Uses the formula ``(min(num_passed, num_trials) / num_trials) ** k``.
  When ``k`` is omitted it defaults to ``num_trials``.

  Args:
      num_trials: Total number of trials (n).
      num_passed: Number of trials that passed (c).
      k: Number of consecutive passing trials required (>= 1). Defaults to
          ``num_trials``.

  Returns:
      Probability in ``[0.0, 1.0]`` that all ``k`` trials pass.

  Raises:
      ValueError: If ``num_trials``, ``num_passed``, or ``k`` is not a
          non-boolean integer, or if ``k < 1``.
  """
  n = _require_int(num_trials, "num_trials")
  c = _require_int(num_passed, "num_passed")
  if k is not None:
    k_val = _require_int(k, "k")
    if k_val < 1:
      raise ValueError(f"k must be >= 1, got {k_val}")
  else:
    k_val = n

  if n <= 0 or c <= 0:
    return 0.0
  if c >= n:
    return 1.0
  rate = c / n
  return rate**k_val


# ------------------------------------------------------------------ #
# TrialRunner                                                          #
# ------------------------------------------------------------------ #


class MultiTrialPerformanceEvaluator:
  """Runs multiple evaluation trials and computes aggregate performance metrics.

  Wraps a ``PerformanceEvaluator`` and runs N trials per task,
  computing pass@k and pass^k metrics that account for agent
  non-determinism (e.g. LLM judges produce different scores each
  call).

  Example::

      runner = MultiTrialPerformanceEvaluator(evaluator, num_trials=5,
      concurrency=3)
      report = await runner.run_trials(
          session_id="sess-123",
          golden_trajectory=[...],
      )
  """

  def __init__(
      self,
      evaluator: PerformanceEvaluator,
      num_trials: int = 5,
      concurrency: int = 3,
      k: Optional[int] = None,
  ) -> None:
    """Initializes the MultiTrialPerformanceEvaluator.

    Args:
        evaluator: The PerformanceEvaluator to wrap.
        num_trials: Number of trials to run per task (>= 0).
        concurrency: Maximum concurrent evaluations (>= 1).
        k: Optional k for ``pass@k`` and ``pass^k`` (1 <= k <= num_trials).
            Defaults to ``num_trials``.

    Raises:
        ValueError: If ``num_trials``, ``concurrency``, or ``k`` is invalid.
    """
    num_trials_val = _require_int(num_trials, "num_trials")
    if num_trials_val < 0:
      raise ValueError(f"num_trials must be >= 0, got {num_trials_val}")
    concurrency_val = _require_int(concurrency, "concurrency")
    if concurrency_val < 1:
      raise ValueError(f"concurrency must be >= 1, got {concurrency_val}")
    if k is not None:
      k_val = _require_int(k, "k")
      if k_val < 1:
        raise ValueError(f"k must be >= 1, got {k_val}")
      if k_val > num_trials_val:
        raise ValueError(
            f"k ({k_val}) cannot exceed num_trials ({num_trials_val})"
        )
    else:
      k_val = None

    self.evaluator = evaluator
    self.num_trials = num_trials_val
    self.concurrency = concurrency_val
    self.k = k_val

  async def run_trials(
      self,
      session_id: str,
      golden_trajectory: Optional[list[dict]] = None,
      golden_response: Optional[str] = None,
      match_type: MatchType = MatchType.EXACT,
      task_description: Optional[str] = None,
      use_llm_judge: bool = False,
      thresholds: Optional[dict[str, float]] = None,
      custom_metrics: Optional[dict[str, Callable]] = None,
      selector: Optional[TraceSelector] = None,
      *,
      trace: Trace | SessionTrace | None = None,
  ) -> MultiTrialReport:
    """Runs N trials of evaluation for a single session."""
    if trace is not None:
      if selector is not None:
        raise ValueError("Pass either trace or selector, not both.")
      if not isinstance(trace, (Trace, SessionTrace)):
        raise TypeError("trace must be a Trace or SessionTrace.")
      if trace.session_id != session_id:
        raise ValueError("trace.session_id must match session_id.")
    elif selector is not None:
      if type(selector) is not TraceSelector:
        raise TypeError("selector must be a TraceSelector.")
      if selector.session_id != session_id:
        raise ValueError("selector.session_id must match session_id.")

    eval_kwargs: dict[str, Any] = {
        "session_id": session_id,
        "golden_trajectory": golden_trajectory,
        "golden_response": golden_response,
        "match_type": match_type,
        "task_description": task_description,
        "use_llm_judge": use_llm_judge,
        "thresholds": thresholds,
    }
    if custom_metrics is not None:
      eval_kwargs["custom_metrics"] = custom_metrics
    if selector is not None:
      eval_kwargs["selector"] = selector
    if trace is not None:
      eval_kwargs["trace"] = trace

    semaphore = asyncio.Semaphore(self.concurrency)
    trial_results: list[TrialResult] = []

    async def _run_one(trial_index: int) -> TrialResult:
      async with semaphore:
        result = await self.evaluator.evaluate_session(**eval_kwargs)
        return TrialResult(
            trial_index=trial_index,
            passed=result.eval_status == EvalStatus.PASSED,
            scores=result.scores,
            details=result.details,
        )

    tasks = [_run_one(i) for i in range(self.num_trials)]
    trial_results = list(await asyncio.gather(*tasks))

    return self._build_report(session_id, trial_results)

  async def run_trials_batch(
      self,
      eval_dataset: list[dict[str, Any]],
      match_type: MatchType = MatchType.EXACT,
      use_llm_judge: bool = False,
  ) -> list[MultiTrialReport]:
    """Runs multi-trial evaluation for a batch of tasks."""
    reports = []
    for item in eval_dataset:
      raw_selector = item.get("selector")
      selector = None
      if raw_selector is not None:
        if type(raw_selector) is TraceSelector:
          selector = raw_selector
        elif type(raw_selector) is dict:
          selector = TraceSelector(**raw_selector)
        else:
          raise TypeError(
              "eval dataset selector must be a TraceSelector or mapping."
          )
      session_id = item.get("session_id")
      if session_id is None and selector is not None:
        session_id = selector.session_id
      if session_id is None:
        raise ValueError("eval dataset item requires session_id or selector.")
      report = await self.run_trials(
          session_id=session_id,
          golden_trajectory=item.get("expected_trajectory"),
          golden_response=item.get("expected_response"),
          match_type=match_type,
          task_description=item.get("task_description"),
          use_llm_judge=use_llm_judge,
          thresholds=item.get("thresholds"),
          custom_metrics=item.get("custom_metrics"),
          selector=selector,
          trace=item.get("trace"),
      )
      reports.append(report)
    return reports

  def _build_report(
      self,
      session_id: str,
      trial_results: list[TrialResult],
  ) -> MultiTrialReport:
    """Builds a MultiTrialReport from trial results."""
    num_trials = len(trial_results)
    if num_trials == 0:
      return MultiTrialReport(
          session_id=session_id,
          num_trials=0,
      )

    num_passed = sum(1 for t in trial_results if t.passed)

    # Aggregate only observed finite numeric scores per metric so failed or
    # incomplete trials do not fabricate 0.0 values or leak NaN/inf.
    all_metric_names: set[str] = set()
    for t in trial_results:
      all_metric_names.update(t.scores.keys())

    mean_scores: dict[str, float] = {}
    score_std_dev: dict[str, float] = {}

    for metric in sorted(all_metric_names):
      values: list[float] = []
      for t in trial_results:
        if metric not in t.scores:
          continue
        raw = t.scores[metric]
        if isinstance(raw, bool) or not isinstance(raw, numbers.Real):
          continue
        val = float(raw)
        if not math.isfinite(val):
          continue
        values.append(val)
      if not values:
        continue
      mean_scores[metric] = statistics.mean(values)
      if len(values) >= 2:
        score_std_dev[metric] = statistics.stdev(values)
      else:
        score_std_dev[metric] = 0.0

    return MultiTrialReport(
        session_id=session_id,
        num_trials=num_trials,
        trial_results=trial_results,
        pass_at_k=compute_pass_at_k(num_trials, num_passed, k=self.k),
        pass_pow_k=compute_pass_pow_k(num_trials, num_passed, k=self.k),
        per_trial_pass_rate=num_passed / num_trials,
        mean_scores=mean_scores,
        score_std_dev=score_std_dev,
    )


# Keep aliases for backward compatibility
TrialRunner = MultiTrialPerformanceEvaluator
