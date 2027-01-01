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
from contextvars import ContextVar
import logging
import math
import numbers
from typing import Any, Callable

from pydantic import BaseModel
from pydantic import Field

from .evaluators import LLMAsJudge
from .performance_evaluator import EvalStatus
from .performance_evaluator import PerformanceEvaluator
from .system_evaluator import SystemEvaluator

logger = logging.getLogger("bigquery_agent_analytics." + __name__)


def _try_finite_float(value: Any) -> float | None:
  """Returns *value* as a finite float, or ``None`` if it is not one.

  Accepts any ``numbers.Real`` (``int``, ``float``, ``fractions.Fraction``,
  NumPy scalars, ...) except ``bool``.
  """
  if isinstance(value, bool) or not isinstance(value, numbers.Real):
    return None
  try:
    result = float(value)
  except (OverflowError, TypeError, ValueError):
    return None
  return result if math.isfinite(result) else None


def _validate_finite_float(value: Any, name: str) -> float:
  """Returns *value* as a finite float, rejecting booleans and non-finite inputs."""
  result = _try_finite_float(value)
  if result is None:
    raise ValueError(f"{name} must be a finite number, got {value!r}")
  return result


def _validate_weight(value: Any, name: str = "weight") -> float:
  """Returns *value* as a finite non-negative float."""
  weight = _validate_finite_float(value, name)
  # A tiny negative value such as Fraction(-1, 10**400) converts to -0.0.
  if weight < 0.0 or (weight == 0.0 and value < 0):
    raise ValueError(f"{name} must be >= 0, got {value!r}")
  return 0.0 if weight == 0.0 else weight


def _has_valid_scores(scores: Mapping[str, Any]) -> bool:
  """Returns True when every score is a finite non-boolean real number."""
  return all(_try_finite_float(value) is not None for value in scores.values())


def _finite_result_scores(result: GraderResult) -> tuple[bool, list[float]]:
  """Returns ``(scores_valid, finite_scores)`` for a ``GraderResult``."""
  if not result.scores:
    return True, []
  finite_scores = [_try_finite_float(value) for value in result.scores.values()]
  if None in finite_scores:
    return False, []
  return True, finite_scores


# Whether _run_grader() sanitized the result of the grader that
# AggregateGrader.evaluate() is running. evaluate() scopes it to each grader;
# as an immutable bool, a child task's copy cannot change the parent's value.
_RUN_INVALID: ContextVar[bool] = ContextVar("_RUN_INVALID", default=False)

# (strategy, grader_results, entry_weights, invalid_entries) for the
# WeightedStrategy.aggregate() call AggregateGrader.evaluate() is making, so
# per-grader weights and invalid flags reach it while aggregate() keeps its
# one-argument signature.
_AGGREGATE_CONTEXT: ContextVar[tuple[Any, ...] | None] = ContextVar(
    "_AGGREGATE_CONTEXT", default=None
)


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
  """Weighted average of grader scores; pass if >= threshold.

  A positively weighted grader with invalid evidence (non-finite or
  overflowing scores, or in ``AggregateGrader.evaluate()`` a grader that
  raised or whose scores were sanitized) fails the verdict at any threshold.
  """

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
    context = _AGGREGATE_CONTEXT.get()
    if context is not None:
      strategy, results, entry_weights, invalid_entries = context
      # AggregateGrader's per-grader weights and invalid flags apply only to
      # its own strategy and exact results (also via super() or a copy).
      if (
          strategy is self
          and len(grader_results) == len(results)
          and all(a is b for a, b in zip(grader_results, results))
      ):
        return self._aggregate_with_weights(
            grader_results, entry_weights, invalid_entries
        )
    return self._aggregate_with_weights(grader_results)

  def _aggregate_with_weights(
      self,
      grader_results: list[GraderResult],
      entry_weights: Sequence[float] | None = None,
      invalid_entries: Sequence[bool] | None = None,
  ) -> AggregateVerdict:
    if not grader_results:
      return AggregateVerdict(strategy_name="weighted")

    for name, values in (
        ("entry_weights", entry_weights),
        ("invalid_entries", invalid_entries),
    ):
      if values is not None and len(values) != len(grader_results):
        raise ValueError(f"{name} length must match grader_results length")

    threshold = _validate_finite_float(self.threshold, "threshold")
    total_weight = 0.0
    weighted_sum = 0.0
    has_invalid_evidence = False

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
      # Average the grader's metric scores. Invalid evidence counts as 0.0
      # and, on a positive weight, fails the verdict at any threshold.
      invalid = bool(invalid_entries and invalid_entries[idx])
      scores_valid, finite_scores = _finite_result_scores(result)
      if not scores_valid:
        invalid = True
        avg_score = 0.0
      elif finite_scores:
        avg_score = sum(finite_scores) / len(finite_scores)
        if not math.isfinite(avg_score):
          invalid = True
          avg_score = 0.0
      else:
        avg_score = 1.0 if result.passed else 0.0
      if invalid and weight > 0.0:
        has_invalid_evidence = True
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
        passed=(
            score_valid
            and not has_invalid_evidence
            and final_score >= threshold
        ),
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
    # Snapshot the graders: ones added while this call awaits join the next.
    entries = list(self._graders)
    grader_results: list[GraderResult] = []
    invalid_entries: list[bool] = []

    for entry in entries:
      run_token = _RUN_INVALID.set(False)
      try:
        result = await self._run_grader(
            entry, session_summary, trace_text, final_response, session_id
        )
        entry_invalid = _RUN_INVALID.get()
      except Exception as e:
        logger.warning("Grader %s failed: %s", entry.name, e)
        result = GraderResult(
            grader_name=entry.name,
            scores={},
            passed=False,
        )
        entry_invalid = True
      finally:
        _RUN_INVALID.reset(run_token)
      grader_results.append(result)
      invalid_entries.append(entry_invalid)

    if not isinstance(self.strategy, WeightedStrategy):
      return self.strategy.aggregate(grader_results)
    context = (
        self.strategy,
        tuple(grader_results),
        tuple(entry.weight for entry in entries),
        tuple(invalid_entries),
    )
    token = _AGGREGATE_CONTEXT.set(context)
    try:
      return self.strategy.aggregate(grader_results)
    finally:
      _AGGREGATE_CONTEXT.reset(token)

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
        _RUN_INVALID.set(True)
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
      if not valid:
        _RUN_INVALID.set(True)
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
        _RUN_INVALID.set(True)
        return GraderResult(
            grader_name=entry.name,
            scores={},
            passed=False,
        )
      # A criterion the judge couldn't score is left out of score.scores
      # and fails the session. Only then does it count here as 0.0
      # evidence, so the grader's average doesn't rise just because one
      # criterion went unscored. A passing session keeps its scores as
      # reported, including a subclass that uses its own score names.
      if score.passed:
        scores = dict(score.scores)
      else:
        scores = {
            criterion.name: score.scores.get(criterion.name, 0.0)
            for criterion in evaluator._criteria
        }
        for name, value in score.scores.items():
          scores.setdefault(name, value)
      return GraderResult(
          grader_name=entry.name,
          scores=scores,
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
      _RUN_INVALID.set(True)
      return result.model_copy(update={"scores": {}, "passed": False})
    return result


# Keep aliases for backward compatibility
GraderPipeline = AggregateGrader
