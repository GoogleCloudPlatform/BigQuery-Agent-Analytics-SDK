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

"""Grader composition pipeline for combining multiple evaluators.

Composes ``SystemEvaluator``, ``PerformanceEvaluator``, and custom graders
into a single verdict using configurable scoring strategies (weighted average,
binary all-pass, or majority vote).

Example usage::

    from bigquery_agent_analytics import SystemEvaluator, AggregateGrader
    from bigquery_agent_analytics.aggregate_grader import WeightedStrategy

    pipeline = (
        AggregateGrader(WeightedStrategy(threshold=0.5))
        .add_system_grader(SystemEvaluator.latency(), weight=0.3)
    )

    # Or specify weights centrally by grader name:
    # WeightedStrategy(weights={"latency_evaluator": 0.3, "correctness_judge": 0.7})

    verdict = await pipeline.evaluate(
        session_summary={"session_id": "s1", "avg_latency_ms": 2000},
        trace_text="User: hello\\nAgent: hi",
        final_response="hi",
    )
"""

from __future__ import annotations

import abc
from collections.abc import Mapping, Sequence
import logging
import math
from typing import Any, Callable

from pydantic import BaseModel
from pydantic import Field

from .evaluators import LLMAsJudge
from .performance_evaluator import EvalStatus
from .performance_evaluator import PerformanceEvaluator
from .system_evaluator import SystemEvaluator

logger = logging.getLogger("bigquery_agent_analytics." + __name__)


def _validate_finite_float(value: Any, name: str) -> float:
  """Returns *value* as a finite float, rejecting booleans and non-finite inputs."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    raise ValueError(f"{name} must be a finite number, got {value!r}")
  result = float(value)
  if not math.isfinite(result):
    raise ValueError(f"{name} must be a finite number, got {value!r}")
  return result


def _validate_weight(value: Any, name: str = "weight") -> float:
  """Returns *value* as a finite non-negative float."""
  weight = _validate_finite_float(value, name)
  if weight < 0.0:
    raise ValueError(f"{name} must be >= 0, got {value!r}")
  return weight


def _has_valid_scores(scores: Mapping[str, Any]) -> bool:
  """Returns True when every score is a finite non-boolean number."""
  return all(
      not isinstance(value, bool)
      and isinstance(value, (int, float))
      and math.isfinite(value)
      for value in scores.values()
  )


def _finite_result_scores(result: GraderResult) -> tuple[bool, list[float]]:
  """Returns ``(scores_valid, finite_scores)`` for a ``GraderResult``."""
  if not result.scores:
    return True, []
  if not _has_valid_scores(result.scores):
    return False, []
  return True, [float(value) for value in result.scores.values()]


# ------------------------------------------------------------------ #
# Data Models                                                          #
# ------------------------------------------------------------------ #


class GraderResult(BaseModel):
  """Result from a single grader."""

  grader_name: str = Field(description="Name of the grader.")
  scores: dict[str, float] = Field(
      default_factory=dict,
      description="Metric scores from this grader.",
  )
  passed: bool = Field(
      default=True,
      description="Whether this grader passed.",
  )


class AggregateVerdict(BaseModel):
  """Aggregated verdict from all graders in the pipeline."""

  grader_results: list[GraderResult] = Field(
      default_factory=list,
      description="Individual grader results.",
  )
  final_score: float = Field(
      default=0.0,
      description="Final aggregated score.",
  )
  passed: bool = Field(
      default=False,
      description="Whether the overall evaluation passed.",
  )
  strategy_name: str = Field(
      default="",
      description="Name of the scoring strategy used.",
  )


# ------------------------------------------------------------------ #
# Scoring Strategies                                                   #
# ------------------------------------------------------------------ #


class ScoringStrategy(abc.ABC):
  """Abstract base class for scoring strategies."""

  @abc.abstractmethod
  def aggregate(
      self,
      grader_results: list[GraderResult],
  ) -> AggregateVerdict:
    """Aggregates grader results into a single verdict.

    Args:
        grader_results: List of individual grader results.

    Returns:
        AggregateVerdict with final score and pass/fail.
    """


class WeightedStrategy(ScoringStrategy):
  """Weighted average of grader scores; pass if >= threshold."""

  def __init__(
      self,
      weights: dict[str, float] | None = None,
      threshold: float = 0.5,
  ) -> None:
    """Initializes the weighted strategy.

    Args:
        weights: Mapping of grader name to weight. When a grader name appears
          here, its strategy weight takes precedence over the ``weight=``
          argument passed to ``AggregateGrader.add_*_grader(...)``; otherwise
          the per-grader ``weight=`` (default ``1.0``) is used.
        threshold: Minimum weighted score to pass.

    Raises:
        ValueError: If any weight is negative, boolean, or non-finite, or if
          ``threshold`` is boolean or non-finite.
    """
    if weights is None:
      self.weights: dict[str, float] = {}
    else:
      if not isinstance(weights, Mapping):
        raise ValueError(
            f"weights must be a mapping of grader name to weight, got {weights!r}"
        )
      self.weights = {
          name: _validate_weight(weight, f"weights[{name!r}]")
          for name, weight in weights.items()
      }
    self.threshold = _validate_finite_float(threshold, "threshold")

  def aggregate(
      self,
      grader_results: list[GraderResult],
  ) -> AggregateVerdict:
    return self._aggregate_with_weights(grader_results, entry_weights=None)

  def _aggregate_with_weights(
      self,
      grader_results: list[GraderResult],
      entry_weights: Sequence[float] | None = None,
  ) -> AggregateVerdict:
    if not grader_results:
      return AggregateVerdict(strategy_name="weighted")

    if entry_weights is not None and len(entry_weights) != len(grader_results):
      raise ValueError("entry_weights length must match grader_results length")

    threshold = _validate_finite_float(self.threshold, "threshold")
    total_weight = 0.0
    weighted_sum = 0.0

    for idx, result in enumerate(grader_results):
      if result.grader_name in self.weights:
        raw_weight = self.weights[result.grader_name]
      elif entry_weights is not None:
        raw_weight = entry_weights[idx]
      else:
        raw_weight = 1.0
      weight = _validate_weight(
          raw_weight, f"weight for grader {result.grader_name!r}"
      )
      # Average the grader's metric scores; fail closed on non-finite values.
      scores_valid, finite_scores = _finite_result_scores(result)
      if not scores_valid:
        avg_score = 0.0
      elif finite_scores:
        avg_score = sum(finite_scores) / len(finite_scores)
        if not math.isfinite(avg_score):
          avg_score = 0.0
      else:
        avg_score = 1.0 if result.passed else 0.0
      weighted_sum += avg_score * weight
      total_weight += weight

    score_valid = (
        total_weight > 0
        and math.isfinite(weighted_sum)
        and math.isfinite(total_weight)
    )
    if score_valid:
      final_score = weighted_sum / total_weight
      if not math.isfinite(final_score):
        score_valid = False
        final_score = 0.0
    else:
      final_score = 0.0

    return AggregateVerdict(
        grader_results=grader_results,
        final_score=final_score,
        passed=score_valid and final_score >= threshold,
        strategy_name="weighted",
    )


class BinaryStrategy(ScoringStrategy):
  """All graders must pass independently."""

  def aggregate(
      self,
      grader_results: list[GraderResult],
  ) -> AggregateVerdict:
    if not grader_results:
      return AggregateVerdict(strategy_name="binary")

    all_passed = True
    all_scores: list[float] = []
    for r in grader_results:
      scores_valid, finite_scores = _finite_result_scores(r)
      if not scores_valid or not r.passed:
        all_passed = False
      all_scores.extend(finite_scores)

    final_score = (
        sum(all_scores) / len(all_scores)
        if all_scores
        else (1.0 if all_passed else 0.0)
    )
    if not math.isfinite(final_score):
      all_passed = False
      final_score = 0.0

    return AggregateVerdict(
        grader_results=grader_results,
        final_score=final_score,
        passed=all_passed,
        strategy_name="binary",
    )


class MajorityStrategy(ScoringStrategy):
  """Majority of graders must pass."""

  def aggregate(
      self,
      grader_results: list[GraderResult],
  ) -> AggregateVerdict:
    if not grader_results:
      return AggregateVerdict(strategy_name="majority")

    num_passed = 0
    all_scores: list[float] = []
    for r in grader_results:
      scores_valid, finite_scores = _finite_result_scores(r)
      if scores_valid and r.passed:
        num_passed += 1
      all_scores.extend(finite_scores)

    majority = num_passed > len(grader_results) / 2
    final_score = (
        sum(all_scores) / len(all_scores)
        if all_scores
        else (1.0 if majority else 0.0)
    )
    if not math.isfinite(final_score):
      majority = False
      final_score = 0.0

    return AggregateVerdict(
        grader_results=grader_results,
        final_score=final_score,
        passed=majority,
        strategy_name="majority",
    )


# ------------------------------------------------------------------ #
# Grader Pipeline                                                      #
# ------------------------------------------------------------------ #


class _GraderEntry:
  """Internal wrapper for a grader in the pipeline."""

  def __init__(
      self,
      name: str,
      evaluate_fn: Any,
      weight: float = 1.0,
      is_async: bool = False,
  ) -> None:
    self.name = name
    self.evaluate_fn = evaluate_fn
    self.weight = _validate_weight(weight, "weight")
    self.is_async = is_async


class AggregateGrader:
  """Composes multiple graders into a single evaluation pipeline.

  Supports ``SystemEvaluator``, ``PerformanceEvaluator``, and arbitrary custom
  grader functions combined via a configurable ``ScoringStrategy``.

  Example::

      pipeline = (
          AggregateGrader(WeightedStrategy(threshold=0.6))
          .add_system_grader(SystemEvaluator.latency())
      )
      verdict = await pipeline.evaluate(
          session_summary={...},
          trace_text="...",
          final_response="...",
      )
  """

  def __init__(self, strategy: ScoringStrategy) -> None:
    """Initializes the grader pipeline with a scoring strategy.

    Args:
        strategy: The strategy used to aggregate grader results.
    """
    self.strategy = strategy
    self._graders: list[_GraderEntry] = []

  def add_system_grader(
      self,
      evaluator: SystemEvaluator,
      weight: float = 1.0,
  ) -> AggregateGrader:
    """Adds a SystemEvaluator grader to the pipeline.

    Args:
        evaluator: A SystemEvaluator instance.
        weight: Weight for weighted strategies.

    Returns:
        Self for chaining.
    """
    self._graders.append(
        _GraderEntry(
            name=evaluator.name,
            evaluate_fn=evaluator,
            weight=weight,
            is_async=False,
        )
    )
    return self

  def add_code_grader(
      self,
      evaluator: SystemEvaluator,
      weight: float = 1.0,
  ) -> AggregateGrader:
    """Adds a code grader to the pipeline.

    Note this grader is preserved for backwards compatibility, but isn't
    recommended for use.
    """
    return self.add_system_grader(evaluator, weight=weight)

  def add_llm_grader(
      self,
      judge: LLMAsJudge,
      weight: float = 1.0,
  ) -> AggregateGrader:
    """Adds an LLMAsJudge grader to the pipeline.

    Note this grader is preserved for backwards compatibility, but isn't
    recommended for use.

    Args:
        judge: An LLMAsJudge instance.
        weight: Weight for weighted strategies.

    Returns:
        Self for chaining.
    """
    self._graders.append(
        _GraderEntry(
            name=judge.name,
            evaluate_fn=judge,
            weight=weight,
            is_async=True,
        )
    )
    return self

  def add_performance_grader(
      self,
      evaluator: PerformanceEvaluator,
      weight: float = 1.0,
  ) -> AggregateGrader:
    """Adds a PerformanceEvaluator grader to the pipeline.

    Args:
        evaluator: A PerformanceEvaluator instance.
        weight: Weight for weighted strategies.

    Returns:
        Self for chaining.
    """
    self._graders.append(
        _GraderEntry(
            name=evaluator.name,
            evaluate_fn=evaluator,
            weight=weight,
            is_async=True,
        )
    )
    return self

  def add_custom_grader(
      self,
      name: str,
      fn: Callable[[dict[str, Any]], GraderResult],
      weight: float = 1.0,
  ) -> AggregateGrader:
    """Adds a custom grader function to the pipeline.

    The function receives a dict with ``session_summary``,
    ``trace_text``, and ``final_response`` keys.

    Args:
        name: Name for the grader.
        fn: Function returning a GraderResult.
        weight: Weight for weighted strategies.

    Returns:
        Self for chaining.
    """
    self._graders.append(
        _GraderEntry(
            name=name,
            evaluate_fn=fn,
            weight=weight,
            is_async=False,
        )
    )
    return self

  async def evaluate(
      self,
      session_summary: dict[str, Any] | None = None,
      trace_text: str = "",
      final_response: str = "",
      session_id: str | None = None,
  ) -> AggregateVerdict:
    """Evaluates using all graders and aggregates results.

    Args:
        session_summary: Dict with session metrics (for SystemEvaluator
          graders).
        trace_text: Formatted trace text (for LLMAsJudge graders).
        final_response: Final agent response.
        session_id: Optional session ID for PerformanceEvaluator.

    Returns:
        AggregateVerdict with combined results.
    """
    session_summary = session_summary or {}
    grader_results: list[GraderResult] = []

    for entry in self._graders:
      try:
        result = await self._run_grader(
            entry, session_summary, trace_text, final_response, session_id
        )
        grader_results.append(result)
      except Exception as e:
        logger.warning("Grader %s failed: %s", entry.name, e)
        grader_results.append(
            GraderResult(
                grader_name=entry.name,
                scores={},
                passed=False,
            )
        )

    if (
        isinstance(self.strategy, WeightedStrategy)
        and type(self.strategy).aggregate is WeightedStrategy.aggregate
        and "aggregate" not in self.strategy.__dict__
    ):
      return self.strategy._aggregate_with_weights(
          grader_results,
          entry_weights=[entry.weight for entry in self._graders],
      )
    return self.strategy.aggregate(grader_results)

  async def _run_grader(
      self,
      entry: _GraderEntry,
      session_summary: dict[str, Any],
      trace_text: str,
      final_response: str,
      session_id: str | None = None,
  ) -> GraderResult:
    """Runs a single grader and returns its result."""
    evaluator = entry.evaluate_fn

    if isinstance(evaluator, SystemEvaluator):
      score = evaluator.evaluate_session(session_summary)
      if not _has_valid_scores(score.scores):
        logger.warning(
            "Grader %s returned non-finite score(s); marking failed.",
            entry.name,
        )
        return GraderResult(
            grader_name=entry.name,
            scores={},
            passed=False,
        )
      return GraderResult(
          grader_name=entry.name,
          scores=score.scores,
          passed=score.passed,
      )

    if isinstance(evaluator, PerformanceEvaluator):
      sid = session_id or session_summary.get("session_id")
      if not sid:
        raise ValueError(
            "session_id is required for PerformanceEvaluator in grader"
            f" {entry.name}"
        )
      score = await evaluator.evaluate_session(
          session_id=sid,
          golden_response=final_response,
      )
      # Performance grading needs measured scores, not just a PASSED flag.
      # Invalid or incomplete evaluations must contribute zero evidence to
      # weighted aggregation even if another metric happened to succeed.
      valid = (
          bool(score.scores)
          and score.eval_status != EvalStatus.NOT_EVALUATED
          and not score.details.get("errors")
          and _has_valid_scores(score.scores)
      )
      return GraderResult(
          grader_name=entry.name,
          scores=score.scores if valid else {},
          passed=valid and score.eval_status == EvalStatus.PASSED,
      )

    if isinstance(evaluator, LLMAsJudge):
      score = await evaluator.evaluate_session(
          trace_text=trace_text,
          final_response=final_response,
      )
      if not _has_valid_scores(score.scores):
        logger.warning(
            "Grader %s returned non-finite score(s); marking failed.",
            entry.name,
        )
        return GraderResult(
            grader_name=entry.name,
            scores={},
            passed=False,
        )
      return GraderResult(
          grader_name=entry.name,
          scores=score.scores,
          passed=score.passed,
      )

    # Custom grader function
    context = {
        "session_summary": session_summary,
        "trace_text": trace_text,
        "final_response": final_response,
        "session_id": session_id,
    }
    result = evaluator(context)
    if not isinstance(result, GraderResult):
      raise TypeError(
          f"Custom grader {entry.name!r} must return a GraderResult, got"
          f" {type(result).__name__}"
      )
    if not _has_valid_scores(result.scores):
      logger.warning(
          "Custom grader %s returned non-finite score(s); marking failed.",
          entry.name,
      )
      return GraderResult(
          grader_name=result.grader_name,
          scores={},
          passed=False,
      )
    return result


# Keep aliases for backward compatibility
GraderPipeline = AggregateGrader
