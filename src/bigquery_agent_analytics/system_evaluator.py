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

"""Evaluation engine for BigQuery Agent Analytics SDK.

Provides ``SystemEvaluator`` for deterministic, code-based metrics.

Example usage::

    from bigquery_agent_analytics.evaluators import (
        SystemEvaluator,
    )

    # Deterministic evaluation
    evaluator = SystemEvaluator.latency(threshold_ms=5000)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
import decimal
import logging
import math
import numbers
from typing import Any, Callable, Optional

from pydantic import BaseModel
from pydantic import Field

from ._ci_log import escape_log_text
from .event_semantics import ERROR_SQL_PREDICATE

logger = logging.getLogger("bigquery_agent_analytics." + __name__)


# ------------------------------------------------------------------ #
# Evaluation Report                                                    #
# ------------------------------------------------------------------ #


class SessionScore(BaseModel):
  """Scores for a single evaluated session."""

  session_id: str = Field(description="The session ID evaluated.")
  scores: dict[str, float] = Field(
      default_factory=dict,
      description="Metric name to score (0.0 - 1.0).",
  )
  passed: bool = Field(
      default=True,
      description="Whether the session passed all thresholds.",
  )
  details: dict[str, Any] = Field(
      default_factory=dict,
      description=(
          "Additional per-session details. The SDK reserves user_id,"
          " root_agent_name, and scope_signature for authoritative"
          " attribution when one session expands into multiple"
          " evaluated trace identities/scopes."
      ),
  )
  llm_feedback: Optional[str] = Field(
      default=None,
      description="LLM judge feedback if applicable.",
  )


class EvaluationReport(BaseModel):
  """Aggregate report from an evaluation run."""

  dataset: str = Field(description="Dataset or filter description.")
  evaluator_name: str = Field(description="Name of evaluator used.")
  total_sessions: int = Field(default=0)
  passed_sessions: int = Field(default=0)
  failed_sessions: int = Field(default=0)
  aggregate_scores: dict[str, float] = Field(
      default_factory=dict,
      description=(
          "Average score per metric across sessions. Non-finite scores"
          " are left out of the average, and a metric with no finite"
          " score is omitted."
      ),
  )
  details: dict[str, Any] = Field(
      default_factory=dict,
      description=(
          "Operational metadata (parse_errors, fallback_mode, etc.)."
          " Separated from aggregate_scores so downstream consumers"
          " can treat scores as purely normalized metrics."
      ),
  )
  session_scores: list[SessionScore] = Field(
      default_factory=list,
  )
  created_at: datetime = Field(
      default_factory=lambda: datetime.now(timezone.utc),
  )

  @property
  def pass_rate(self) -> float:
    """Fraction of sessions that passed."""
    if self.total_sessions == 0:
      return 0.0
    return self.passed_sessions / self.total_sessions

  @property
  def passed_session_scores(self) -> list[SessionScore]:
    """The ``session_scores`` rows that passed, in report order.

    ``passed_sessions`` is the matching count. The elements are the
    ``SessionScore`` objects in ``session_scores``, not copies, so they
    filter the same way. Each access builds a new list from the current
    ``session_scores``; if a caller edits the rows or the counts, the
    list follows the rows. Like ``pass_rate``, it is not part of
    ``model_dump()`` or the serialized report.
    """
    return [s for s in self.session_scores if s.passed]

  @property
  def failed_session_scores(self) -> list[SessionScore]:
    """The ``session_scores`` rows that failed, in report order.

    ``failed_sessions`` is the matching count. The elements are the
    ``SessionScore`` objects in ``session_scores``, not copies, so they
    filter the same way and keep ``scores``, ``llm_feedback`` and
    ``details``: for example ``SystemEvaluator``'s per-metric results, or
    ``parse_error`` on rows that ``strict=True`` marked failed. Each
    access builds a new list from the current ``session_scores``; if a
    caller edits the rows or the counts, the list follows the rows. Like
    ``pass_rate``, it is not part of ``model_dump()`` or the serialized
    report.
    """
    return [s for s in self.session_scores if not s.passed]

  @property
  def unevaluated_session_ids(self) -> list[str | None]:
    """Sessions excluded by the BigQuery judge, including the NULL group."""
    ids: list[str | None] = list(self.details.get("unevaluated_sessions", {}))
    if self.details.get("null_session_errors"):
      ids.append(None)
    return ids

  def summary(self) -> str:
    """Returns a human-readable summary.

    Metric names are escaped with ``escape_log_text``: an LLM judge can
    choose them, and the summary is printed into CI logs.
    """
    lines = [
        f"Evaluation Report: {self.evaluator_name}",
        f"  Dataset: {self.dataset}",
        f"  Sessions: {self.total_sessions}",
        f"  Passed: {self.passed_sessions} ({self.pass_rate:.0%})",
        f"  Failed: {self.failed_sessions}",
    ]
    unevaluated = self.unevaluated_session_ids
    if unevaluated:
      lines.append(f"  Unevaluated (judge error): {len(unevaluated)}")
    elif self.details.get("inference_errors", 0) > 0:
      lines.append(
          f"  Judge inference errors: {self.details['inference_errors']}"
      )
    if self.aggregate_scores:
      lines.append("  Aggregate Scores:")
      for name, score in sorted(self.aggregate_scores.items()):
        lines.append(f"    {escape_log_text(name)}: {score:.3f}")
    return "\n".join(lines)


# ------------------------------------------------------------------ #
# Code-Based Evaluator                                                 #
# ------------------------------------------------------------------ #


@dataclass
class _MetricDef:
  """Internal definition of a code metric.

  ``observed_key``, ``observed_fn``, ``detail_fn``, and ``budget`` are optional
  reporting metadata used by the prebuilt evaluators (latency,
  error_rate, turn_count, …) to surface the raw observed value and
  the user-supplied budget in ``SessionScore.details``. They don't
  affect pass/fail computation — that still goes through ``fn`` +
  ``threshold`` — but they let downstream consumers (CLI
  ``--exit-code`` output, dashboards) emit readable failure lines
  without having to re-run the scorer.

  When ``observed_fn`` is set it takes precedence over
  ``observed_key``; use it for metrics whose observed value is
  computed from multiple summary fields (e.g. ``tool_errors /
  tool_calls`` for error rate).

  When ``detail_fn`` is set, its returned key/value pairs are merged
  into the metric's detail payload after the common observed/budget/
  threshold/score/passed fields are populated.
  """

  name: str
  fn: Callable[[dict[str, Any]], float]
  threshold: float = 0.5
  observed_key: Optional[str] = None
  budget: Optional[float] = None
  observed_fn: Optional[Callable[[dict[str, Any]], Any]] = None
  detail_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None


def _validate_finite_number(value: Any, name: str) -> float:
  """Validates that *value* is a non-boolean finite real number."""
  if isinstance(value, bool) or not isinstance(
      value, (numbers.Real, decimal.Decimal)
  ):
    raise ValueError(f"{name} must be a finite number, got {value!r}")
  try:
    num = float(value)
  except (OverflowError, ValueError) as exc:
    raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
  if not math.isfinite(num):
    raise ValueError(f"{name} must be a finite number, got {value!r}")
  return num


def _validate_unit_interval(
    value: Any,
    name: str,
    *,
    allow_str: bool = False,
) -> float:
  """Validates that *value* is a finite non-boolean number in ``[0.0, 1.0]``."""
  if isinstance(value, bool):
    raise ValueError(f"{name} must be a number, got {value!r}")
  if allow_str and isinstance(value, str):
    try:
      num = float(value)
    except ValueError as exc:
      raise ValueError(f"{name} must be a number, got {value!r}") from exc
  elif isinstance(value, (numbers.Real, decimal.Decimal)):
    try:
      num = float(value)
    except (OverflowError, ValueError) as exc:
      raise ValueError(f"{name} must be a number, got {value!r}") from exc
  else:
    raise ValueError(f"{name} must be a number, got {value!r}")
  if not math.isfinite(num) or not 0.0 <= num <= 1.0:
    raise ValueError(f"{name} must satisfy 0 <= {name} <= 1, got {value!r}")
  return num


def _validate_non_negative_number(value: Any, name: str) -> float:
  """Validates that *value* is a finite non-boolean number >= 0."""
  num = _validate_finite_number(value, name)
  if num < 0.0:
    raise ValueError(f"{name} must be >= 0, got {value!r}")
  return num


def _validate_non_negative_int(value: Any, name: str) -> int:
  """Validates that *value* is a non-boolean integer >= 0."""
  if isinstance(value, bool) or not isinstance(value, numbers.Integral):
    raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
  num = int(value)
  if num < 0:
    raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
  # add_metric() needs a budget that fits in a float. Reject an oversized
  # integer here so the error names the caller's argument.
  _validate_finite_number(num, name)
  return num


def _finite_observed_number(value: Any) -> Optional[float]:
  """Parses a session summary metric value, returning None if non-finite.

  Missing values (``None``) default to ``0.0`` to preserve existing summary
  semantics; booleans, non-numeric values, and ``NaN``/``±inf`` return
  ``None`` so prebuilt gates fail closed instead of passing ``-inf`` or
  corrupted values.
  """
  if value is None:
    return 0.0
  if isinstance(value, bool) or not isinstance(
      value, (numbers.Real, decimal.Decimal)
  ):
    return None
  try:
    num = float(value)
  except (OverflowError, ValueError):
    return None
  return num if math.isfinite(num) else None


def _within_integer_budget(value: Any, budget: int) -> bool:
  """Returns whether a session summary count is usable and within *budget*.

  ``_finite_observed_number`` decides whether the count is usable. The
  count is then compared as given rather than as a float, so a count a
  float cannot hold exactly, such as ``2**53 + 1`` or a ``Decimal`` with
  more digits than a float keeps, is not rounded onto the budget.
  """
  if _finite_observed_number(value) is None:
    return False
  return (0 if value is None else value) <= budget


class SystemEvaluator:
  """Deterministic evaluator using code-based metric functions.

  Metrics operate on a session summary dict containing::

      {
        "session_id": str,
        "total_events": int,
        "tool_calls": int,
        "tool_errors": int,
        "llm_calls": int,
        "avg_latency_ms": float,
        "max_latency_ms": float,
        "total_latency_ms": float,
        "turn_count": int,
        "has_error": bool,
      }

  Each metric function returns a score between 0.0 and 1.0.
  """

  def __init__(
      self,
      name: str = "system_evaluator",
      metrics: Optional[list[_MetricDef]] = None,
  ) -> None:
    self.name = name
    self._metrics: list[_MetricDef] = metrics or []

  def add_metric(
      self,
      name: str,
      fn: Callable[[dict[str, Any]], float],
      threshold: float = 0.5,
      observed_key: Optional[str] = None,
      budget: Optional[float] = None,
      observed_fn: Optional[Callable[[dict[str, Any]], Any]] = None,
      detail_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
  ) -> SystemEvaluator:
    """Adds a custom metric function.

    Args:
        name: Metric name.
        fn: Function taking session summary, returning 0-1 score.
            The score is compared to ``threshold``; a session passes
            the metric when ``score >= threshold``.
        threshold: Pass/fail threshold applied to ``fn``'s score.
        observed_key: Optional session-summary key whose value is the
            raw observed metric (e.g. ``"avg_latency_ms"``). When set,
            ``evaluate_session`` stashes the observed value + ``budget``
            under ``SessionScore.details`` for downstream reporting.
        budget: Optional raw-budget value corresponding to the metric
            (e.g. the latency-ms threshold the user supplied). Reported
            alongside ``observed_key``; not used for pass/fail.
        observed_fn: Optional callable that derives the observed value
            from the session summary. Used when the observed metric is
            computed (e.g. ``tool_errors/tool_calls``) rather than
            stored directly. Takes precedence over ``observed_key``.
        detail_fn: Optional callable that derives additional
            JSON-serializable detail fields from the session summary.

    Returns:
        Self for chaining.

    Raises:
        ValueError: If *threshold* is not a finite number in ``[0.0, 1.0]``
            or *budget* is provided and not a finite number.
    """
    validated_threshold = _validate_unit_interval(threshold, "threshold")
    if budget is not None:
      _validate_finite_number(budget, "budget")
    self._metrics.append(
        _MetricDef(
            name=name,
            fn=fn,
            threshold=validated_threshold,
            observed_key=observed_key,
            budget=budget,
            observed_fn=observed_fn,
            detail_fn=detail_fn,
        )
    )
    return self

  def evaluate_session(self, session_summary: dict[str, Any]) -> SessionScore:
    """Evaluates a single session summary.

    Args:
        session_summary: Dict with session metrics.

    Returns:
        SessionScore with computed scores.
    """
    scores: dict[str, float] = {}
    details: dict[str, Any] = {}
    passed = True

    for metric in self._metrics:
      try:
        raw_score = metric.fn(session_summary)
        if isinstance(raw_score, bool) or not isinstance(
            raw_score, (numbers.Real, decimal.Decimal)
        ):
          raise ValueError(
              f"Metric {metric.name!r} returned non-numeric score:"
              f" {raw_score!r}"
          )
        score = float(raw_score)
        if not math.isfinite(score):
          raise ValueError(
              f"Metric {metric.name!r} returned non-finite score: {raw_score!r}"
          )
        score = max(0.0, min(1.0, score))
        scores[metric.name] = score
        metric_passed = score >= metric.threshold
        if not metric_passed:
          passed = False
      except Exception as e:
        logger.warning("Metric %s failed: %s", metric.name, e)
        scores[metric.name] = 0.0
        metric_passed = False
        passed = False

      # Stash per-metric reporting detail for *every* metric so the CLI
      # ``--exit-code`` failure output always has a threshold / score /
      # passed triple to emit, even for custom metrics that didn't
      # declare observed_key / observed_fn. Observed / budget are only
      # included when the metric supplied them. Keys are prefixed with
      # ``metric_`` to avoid colliding with other details callers.
      observed_value: Optional[Any] = None
      if metric.observed_fn is not None:
        try:
          observed_value = metric.observed_fn(session_summary)
        except Exception:  # pylint: disable=broad-except
          logger.debug(
              "Metric %s observed_fn failed", metric.name, exc_info=True
          )
          observed_value = None
      elif metric.observed_key is not None:
        observed_value = session_summary.get(metric.observed_key)
      if isinstance(
          observed_value, (numbers.Real, decimal.Decimal)
      ) and not isinstance(observed_value, bool):
        try:
          if not math.isfinite(float(observed_value)):
            observed_value = None
        except (OverflowError, ValueError):
          observed_value = None
      metric_details = {
          "observed": observed_value,
          "budget": metric.budget,
          "threshold": metric.threshold,
          "score": scores[metric.name],
          "passed": metric_passed,
      }
      if metric.detail_fn is not None:
        try:
          metric_details.update(metric.detail_fn(session_summary))
        except Exception:  # pylint: disable=broad-except
          logger.debug("Metric %s detail_fn failed", metric.name, exc_info=True)
      details[f"metric_{metric.name}"] = metric_details

    return SessionScore(
        session_id=session_summary.get("session_id", "unknown"),
        scores=scores,
        passed=passed,
        details=details,
    )

  # ---- Pre-built evaluators ---- #

  # The prebuilt evaluators below use raw-budget gates: they fail iff
  # the observed metric exceeds the user-supplied budget. Historically
  # these ran the normalized ``udf_kernels.score_*`` functions under a
  # 0.5 score cutoff, which caused ``--threshold=5000`` on latency to
  # fail near 2500ms — the gate was at half the budget the user typed.
  # See CHANGELOG and the related blog-post-#2 plan (#77) for context.
  # ``udf_kernels.score_*`` is unchanged; it still powers the SQL-native
  # UDF path in ``udf_sql_templates.py``, which has its own semantics.

  @staticmethod
  def latency(
      threshold_ms: float = 5000.0,
  ) -> SystemEvaluator:
    """Pre-built evaluator that fails when average latency exceeds the budget.

    Pass/fail is a raw comparison: ``avg_latency_ms <= threshold_ms``
    passes, strictly greater fails. The returned evaluator's score for
    a session is ``1.0`` on pass and ``0.0`` on fail.

    Args:
        threshold_ms: Maximum acceptable average latency in ms.

    Returns:
        SystemEvaluator configured for latency checking.
    """

    threshold_ms_val = _validate_non_negative_number(
        threshold_ms, "threshold_ms"
    )

    def _score(s: dict[str, Any]) -> float:
      observed = _finite_observed_number(s.get("avg_latency_ms"))
      if observed is None:
        return 0.0
      return 1.0 if observed <= threshold_ms_val else 0.0

    evaluator = SystemEvaluator(name="latency_evaluator")
    evaluator.add_metric(
        "latency",
        _score,
        threshold=1.0,
        observed_key="avg_latency_ms",
        budget=threshold_ms_val,
    )
    return evaluator

  @staticmethod
  def turn_count(max_turns: int = 10) -> SystemEvaluator:
    """Pre-built evaluator that fails when turn count exceeds the budget.

    Pass/fail is a raw comparison: ``turn_count <= max_turns`` passes,
    strictly greater fails.

    Args:
        max_turns: Maximum acceptable number of turns.

    Returns:
        SystemEvaluator configured for turn count checking.
    """
    max_turns_val = _validate_non_negative_int(max_turns, "max_turns")

    def _score(s: dict[str, Any]) -> float:
      within = _within_integer_budget(s.get("turn_count"), max_turns_val)
      return 1.0 if within else 0.0

    evaluator = SystemEvaluator(name="turn_count_evaluator")
    evaluator.add_metric(
        "turn_count",
        _score,
        threshold=1.0,
        observed_key="turn_count",
        budget=max_turns_val,
    )
    return evaluator

  @staticmethod
  def error_rate(
      max_error_rate: float = 0.1,
  ) -> SystemEvaluator:
    """Pre-built evaluator that fails when tool error rate exceeds the budget.

    Pass/fail is a raw comparison: ``(tool_errors / tool_calls) <= max_error_rate``
    passes, strictly greater fails. Sessions with zero tool calls pass
    trivially (nothing to fail).

    Args:
        max_error_rate: Maximum acceptable tool error fraction.

    Returns:
        SystemEvaluator configured for error rate checking.
    """
    max_error_rate_val = _validate_unit_interval(
        max_error_rate, "max_error_rate"
    )

    def _observed(s: dict[str, Any]) -> Optional[float]:
      calls = _finite_observed_number(s.get("tool_calls"))
      errors = _finite_observed_number(s.get("tool_errors"))
      if calls is None or errors is None:
        return None
      if calls <= 0:
        return 0.0
      rate = errors / calls
      return rate if math.isfinite(rate) else None

    def _score(s: dict[str, Any]) -> float:
      rate = _observed(s)
      if rate is None:
        return 0.0
      return 1.0 if rate <= max_error_rate_val else 0.0

    evaluator = SystemEvaluator(name="error_rate_evaluator")
    evaluator.add_metric(
        "error_rate",
        _score,
        threshold=1.0,
        observed_fn=_observed,
        budget=max_error_rate_val,
    )
    return evaluator

  @staticmethod
  def token_efficiency(
      max_tokens: int = 50000,
  ) -> SystemEvaluator:
    """Pre-built evaluator that fails when total tokens exceed the budget.

    Pass/fail is a raw comparison: ``total_tokens <= max_tokens``
    passes, strictly greater fails.

    Args:
        max_tokens: Maximum acceptable total token count.

    Returns:
        SystemEvaluator configured for token efficiency.
    """
    max_tokens_val = _validate_non_negative_int(max_tokens, "max_tokens")

    def _score(s: dict[str, Any]) -> float:
      within = _within_integer_budget(s.get("total_tokens"), max_tokens_val)
      return 1.0 if within else 0.0

    evaluator = SystemEvaluator(name="token_efficiency_evaluator")
    evaluator.add_metric(
        "token_efficiency",
        _score,
        threshold=1.0,
        observed_key="total_tokens",
        budget=max_tokens_val,
    )
    return evaluator

  @staticmethod
  def ttft(
      threshold_ms: float = 1000.0,
  ) -> SystemEvaluator:
    """Pre-built evaluator that fails when TTFT exceeds the budget.

    Pass/fail is a raw comparison: ``avg_ttft_ms <= threshold_ms``
    passes, strictly greater fails.

    Args:
        threshold_ms: Maximum acceptable average TTFT in ms.

    Returns:
        SystemEvaluator configured for TTFT checking.
    """
    threshold_ms_val = _validate_non_negative_number(
        threshold_ms, "threshold_ms"
    )

    def _score(s: dict[str, Any]) -> float:
      observed = _finite_observed_number(s.get("avg_ttft_ms"))
      if observed is None:
        return 0.0
      return 1.0 if observed <= threshold_ms_val else 0.0

    evaluator = SystemEvaluator(name="ttft_evaluator")
    evaluator.add_metric(
        "ttft",
        _score,
        threshold=1.0,
        observed_key="avg_ttft_ms",
        budget=threshold_ms_val,
    )
    return evaluator

  @staticmethod
  def cost_per_session(
      max_cost_usd: float = 1.0,
      input_cost_per_1k: float = 0.00025,
      output_cost_per_1k: float = 0.00125,
      fail_on_missing_telemetry: bool = False,
  ) -> SystemEvaluator:
    """Pre-built evaluator that fails when per-session cost exceeds the budget.

    With both counts present, ``cost_state`` is ``estimated``. Missing counts
    leave the observed cost unknown and report the unrounded subtotal as
    ``known_cost_usd``. A subtotal over budget always fails. If both counts
    are absent and the session explicitly records zero model requests,
    ``cost_state`` is ``no_model_calls`` and the observed cost is zero.

    Args:
        max_cost_usd: Maximum acceptable cost in USD.
        input_cost_per_1k: Cost per 1K input tokens.
        output_cost_per_1k: Cost per 1K output tokens.
        fail_on_missing_telemetry: Fail sessions with ``missing_token_counts``
            even when the known subtotal is within budget.

    Returns:
        SystemEvaluator configured for cost checking.
    """
    max_cost_val = _validate_non_negative_number(max_cost_usd, "max_cost_usd")
    input_rate = _validate_non_negative_number(
        input_cost_per_1k, "input_cost_per_1k"
    )
    output_rate = _validate_non_negative_number(
        output_cost_per_1k, "output_cost_per_1k"
    )

    def _cost(s: dict[str, Any]) -> tuple[str, Optional[float]]:
      """Return the state and unrounded cost of the counts we have."""
      input_tokens = _finite_observed_number(s.get("input_tokens"))
      output_tokens = _finite_observed_number(s.get("output_tokens"))
      calls = _finite_observed_number(s.get("llm_calls"))
      if (
          input_tokens is None
          or output_tokens is None
          or calls is None
          or min(input_tokens, output_tokens, calls) < 0
      ):
        return "invalid_telemetry", None
      cost = (input_tokens / 1000.0) * input_rate + (
          output_tokens / 1000.0
      ) * output_rate
      if not math.isfinite(cost):
        return "invalid_telemetry", None
      # Requests and token counts come from different events. A zero
      # request count cannot erase usage reported on a response.
      if s.get("input_tokens") is None and s.get("output_tokens") is None:
        if s.get("llm_calls") is not None and calls == 0:
          return "no_model_calls", 0.0
      if s.get("input_tokens") is None or s.get("output_tokens") is None:
        return "missing_token_counts", cost
      return "estimated", cost

    def _score(s: dict[str, Any]) -> float:
      state, cost = _cost(s)
      if cost is None or cost > max_cost_val:
        return 0.0
      if state == "missing_token_counts" and fail_on_missing_telemetry:
        return 0.0
      return 1.0

    def _observed(s: dict[str, Any]) -> Optional[float]:
      state, cost = _cost(s)
      return None if state == "missing_token_counts" else cost

    def _details(s: dict[str, Any]) -> dict[str, Any]:
      state, cost = _cost(s)
      if state == "missing_token_counts":
        return {
            "cost_state": state,
            "known_cost_usd": cost,
            "missing_token_counts": [
                k for k in ("input_tokens", "output_tokens") if s.get(k) is None
            ],
        }
      return {"cost_state": state}

    evaluator = SystemEvaluator(name="cost_evaluator")
    evaluator.add_metric(
        "cost",
        _score,
        threshold=1.0,
        observed_fn=_observed,
        budget=max_cost_val,
        detail_fn=_details,
    )
    return evaluator

  @staticmethod
  def context_cache_hit_rate(
      min_hit_rate: float = 0.5,
      fail_on_missing_telemetry: bool = False,
      cold_start_rate: float = 0.1,
      warm_rate: float = 0.9,
  ) -> SystemEvaluator:
    """Pre-built evaluator for Gemini context cache prefix hit rate.

    The observed rate is ``cached_tokens / input_tokens``. The session
    summary should include ``input_tokens``, ``cached_tokens``, and
    ideally ``cache_telemetry_events`` from ``SESSION_SUMMARY_QUERY``.
    Missing cache telemetry is reported separately from a true 0-token
    cache hit so older plugin data does not become a false failure by
    default.

    A count that is a boolean, ``NaN``, infinite, or too large for a
    float is corrupt, not ``0``: the session fails with score ``0.0``,
    also at ``min_hit_rate=0.0``, and so does one whose ratio
    overflows. ``cached_tokens`` and ``cache_telemetry_events`` are only
    read for a session with input tokens, and ``cached_tokens`` only
    when cache telemetry is present. Cache telemetry is missing, not
    corrupt, when ``cache_telemetry_events`` is ``0`` or ``None``, or
    when that key is absent and ``cached_tokens`` is absent or ``None``.
    A legacy summary that has ``cached_tokens`` but no
    ``cache_telemetry_events`` key is read as having telemetry.

    Args:
        min_hit_rate: Minimum acceptable cached-token fraction.
        fail_on_missing_telemetry: If ``True``, sessions with input
            tokens but no cache telemetry fail. If ``False`` (default),
            they pass with ``cache_state='no_cache_telemetry'``.
        cold_start_rate: Rate below which detail marks the session as
            ``"cold_start"``.
        warm_rate: Rate at or above which detail marks the session as
            ``"warm"``.

    Returns:
        SystemEvaluator configured for context cache efficiency.
    """
    min_hit_rate = _validate_unit_interval(
        min_hit_rate, "min_hit_rate", allow_str=True
    )
    cold_start_rate = _validate_unit_interval(
        cold_start_rate, "cold_start_rate", allow_str=True
    )
    warm_rate = _validate_unit_interval(warm_rate, "warm_rate", allow_str=True)
    if not cold_start_rate < warm_rate:
      raise ValueError(
          "cold_start_rate and warm_rate must satisfy "
          "0 <= cold_start_rate < warm_rate <= 1"
      )

    def _is_invalid_token_value(value: Any) -> bool:
      if value is None:
        return False
      if isinstance(value, bool):
        return True
      if isinstance(value, decimal.Decimal) and not value.is_finite():
        # float() raises ValueError for a signaling NaN, which would
        # otherwise read as a non-numeric value below.
        return True
      try:
        return not math.isfinite(float(value))
      except OverflowError:
        return True
      except (TypeError, ValueError):
        return False

    def _number(value: Any, default: float = 0.0) -> float:
      if value is None or isinstance(value, bool):
        return default
      try:
        num = float(value)
      except (OverflowError, TypeError, ValueError):
        return default
      return num if math.isfinite(num) else default

    def _has_cache_telemetry(s: dict[str, Any]) -> bool:
      if "cache_telemetry_events" in s:
        return _number(s.get("cache_telemetry_events")) > 0
      return s.get("cached_tokens") is not None

    def _rate(s: dict[str, Any]) -> Optional[float]:
      raw_input = s.get("input_tokens")
      if _is_invalid_token_value(raw_input):
        return None
      input_tokens = _number(raw_input)
      if input_tokens <= 0:
        return 1.0
      if _is_invalid_token_value(s.get("cache_telemetry_events")):
        return None
      if not _has_cache_telemetry(s):
        return None
      raw_cached = s.get("cached_tokens")
      if _is_invalid_token_value(raw_cached):
        return None
      cached_tokens = _number(raw_cached)
      ratio = cached_tokens / input_tokens
      if not math.isfinite(ratio):
        return None
      return max(0.0, min(1.0, ratio))

    def _score(s: dict[str, Any]) -> float:
      raw_input = s.get("input_tokens")
      if _is_invalid_token_value(raw_input):
        raise ValueError(f"Invalid input_tokens value: {raw_input!r}")
      input_tokens = _number(raw_input)
      if input_tokens <= 0:
        return 1.0
      # A corrupt event count is not missing telemetry: check it before
      # the missing-telemetry branch can pass the session.
      raw_events = s.get("cache_telemetry_events")
      if _is_invalid_token_value(raw_events):
        raise ValueError(
            f"Invalid cache_telemetry_events value: {raw_events!r}"
        )
      if not _has_cache_telemetry(s):
        return 0.0 if fail_on_missing_telemetry else 1.0
      raw_cached = s.get("cached_tokens")
      if _is_invalid_token_value(raw_cached):
        raise ValueError(f"Invalid cached_tokens value: {raw_cached!r}")
      rate = _rate(s)
      if rate is None:
        raise ValueError("Computed context cache hit rate is non-finite")
      return rate

    def _details(s: dict[str, Any]) -> dict[str, Any]:
      raw_input = s.get("input_tokens")
      raw_cached = s.get("cached_tokens")
      raw_events = s.get("cache_telemetry_events")
      invalid_input = _is_invalid_token_value(raw_input)
      invalid_events = _is_invalid_token_value(raw_events)
      input_tokens = _number(raw_input)
      cached_tokens = _number(raw_cached)
      telemetry_events = int(_number(raw_events))
      rate = _rate(s)
      # Corrupt telemetry is reported as "cold_start", never as missing:
      # an invalid count, or cache telemetry with no usable rate (an
      # invalid cached_tokens or an overflowing ratio).
      if invalid_input or (
          input_tokens > 0
          and (invalid_events or (_has_cache_telemetry(s) and rate is None))
      ):
        cache_state = "cold_start"
      elif input_tokens <= 0:
        cache_state = "no_llm_input"
      elif rate is None:
        cache_state = "no_cache_telemetry"
      elif rate < cold_start_rate:
        cache_state = "cold_start"
      elif rate >= warm_rate:
        cache_state = "warm"
      else:
        cache_state = "partial"
      return {
          "cached_tokens": int(cached_tokens),
          "input_tokens": int(input_tokens),
          "cache_telemetry_events": telemetry_events,
          "cache_state": cache_state,
          "cold_start_rate": cold_start_rate,
          "warm_rate": warm_rate,
          "fail_on_missing_telemetry": fail_on_missing_telemetry,
      }

    evaluator = SystemEvaluator(name="context_cache_hit_rate_evaluator")
    evaluator.add_metric(
        "context_cache_hit_rate",
        _score,
        threshold=min_hit_rate,
        observed_fn=_rate,
        budget=min_hit_rate,
        detail_fn=_details,
    )
    return evaluator


# Keep alias for backward compatibility
CodeEvaluator = SystemEvaluator


# ------------------------------------------------------------------ #
# SQL Templates for BigQuery-native evaluation                         #
# ------------------------------------------------------------------ #

SESSION_SUMMARY_QUERY = (
    """\
WITH events AS (
  SELECT
    session_id, timestamp, event_type,
    NULLIF(trace_id, '') AS trace_id, NULLIF(span_id, '') AS span_id,
    CAST(JSON_VALUE(latency_ms, '$.total_ms') AS FLOAT64) AS total_ms,
    CAST(
      JSON_VALUE(latency_ms, '$.time_to_first_token_ms') AS FLOAT64
    ) AS ttft_ms,
    """
    + ERROR_SQL_PREDICATE
    + """ AS is_error,
    COALESCE(
      CAST(JSON_VALUE(
        attributes, '$.usage_metadata.prompt_token_count'
      ) AS INT64),
      CAST(JSON_VALUE(
        content, '$.usage.prompt'
      ) AS INT64),
      CAST(JSON_VALUE(
        attributes, '$.input_tokens'
      ) AS INT64)
    ) AS input_tokens,
    COALESCE(
      CAST(JSON_VALUE(
        attributes, '$.usage_metadata.candidates_token_count'
      ) AS INT64),
      CAST(JSON_VALUE(
        content, '$.usage.completion'
      ) AS INT64),
      CAST(JSON_VALUE(
        attributes, '$.output_tokens'
      ) AS INT64)
    ) AS output_tokens,
    COALESCE(
      SAFE_CAST(JSON_VALUE(
        attributes, '$.usage_metadata.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.context_cache_metadata.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.context_cache_metadata.cached_tokens'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.cache_metadata.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.cache_metadata.cached_tokens'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        attributes, '$.cached_tokens'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        content, '$.usage_metadata.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        content, '$.context_cache_metadata.cached_content_token_count'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        content, '$.context_cache_metadata.cached_tokens'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        content, '$.usage.cached_tokens'
      ) AS INT64),
      SAFE_CAST(JSON_VALUE(
        content, '$.usage.prompt_tokens_details.cached_tokens'
      ) AS INT64)
    ) AS cached_tokens,
    COALESCE(
      JSON_VALUE(
        attributes, '$.usage_metadata.cached_content_token_count'
      ),
      JSON_VALUE(
        attributes, '$.context_cache_metadata.cached_content_token_count'
      ),
      JSON_VALUE(
        attributes, '$.context_cache_metadata.cached_tokens'
      ),
      JSON_VALUE(
        attributes, '$.cache_metadata.cached_content_token_count'
      ),
      JSON_VALUE(
        attributes, '$.cache_metadata.cached_tokens'
      ),
      JSON_VALUE(
        attributes, '$.cached_content_token_count'
      ),
      JSON_VALUE(
        attributes, '$.cached_tokens'
      ),
      JSON_VALUE(
        content, '$.usage_metadata.cached_content_token_count'
      ),
      JSON_VALUE(
        content, '$.context_cache_metadata.cached_content_token_count'
      ),
      JSON_VALUE(
        content, '$.context_cache_metadata.cached_tokens'
      ),
      JSON_VALUE(
        content, '$.usage.cached_tokens'
      ),
      JSON_VALUE(
        content, '$.usage.prompt_tokens_details.cached_tokens'
      )
    ) IS NOT NULL AS has_cache_telemetry,
    COALESCE(
      CAST(JSON_VALUE(
        attributes, '$.usage_metadata.total_token_count'
      ) AS INT64),
      CAST(JSON_VALUE(
        content, '$.usage.total'
      ) AS INT64),
      CAST(JSON_VALUE(
        attributes, '$.input_tokens'
      ) AS INT64) + COALESCE(
        CAST(JSON_VALUE(
          attributes, '$.output_tokens'
        ) AS INT64), 0
      ),
      CAST(JSON_VALUE(
        attributes, '$.output_tokens'
      ) AS INT64)
    ) AS total_tokens
  FROM `{project}.{dataset}.{table}`
  WHERE {where}
), calls AS (
  -- A streamed call logs one LLM_RESPONSE per chunk, all on the call's span.
  -- Token counts and latency only grow, so the largest are the call's totals.
  SELECT
    session_id, event_type,
    MIN(timestamp) AS first_timestamp, MAX(timestamp) AS timestamp,
    MAX(total_ms) AS total_ms, MAX(ttft_ms) AS ttft_ms,
    MAX(is_error) AS is_error,
    MAX(input_tokens) AS input_tokens, MAX(output_tokens) AS output_tokens,
    MAX(cached_tokens) AS cached_tokens,
    MAX(has_cache_telemetry) AS has_cache_telemetry,
    MAX(total_tokens) AS total_tokens
  FROM events
  WHERE event_type = 'LLM_RESPONSE'
    AND trace_id IS NOT NULL AND span_id IS NOT NULL
  GROUP BY session_id, event_type, trace_id, span_id
  UNION ALL
  -- Without both IDs, even identical rows may be separate calls.
  SELECT
    session_id, event_type, timestamp, timestamp, total_ms, ttft_ms, is_error,
    input_tokens, output_tokens, cached_tokens, has_cache_telemetry,
    total_tokens
  FROM events
  WHERE COALESCE(event_type, '') != 'LLM_RESPONSE'
    OR trace_id IS NULL OR span_id IS NULL
)
SELECT
  session_id,
  COUNT(*) AS total_events,
  COUNTIF(event_type = 'TOOL_STARTING') AS tool_calls,
  COUNTIF(event_type = 'TOOL_ERROR') AS tool_errors,
  COUNTIF(event_type = 'LLM_REQUEST') AS llm_calls,
  AVG(total_ms) AS avg_latency_ms,
  MAX(total_ms) AS max_latency_ms,
  TIMESTAMP_DIFF(
    MAX(timestamp), MIN(first_timestamp), MILLISECOND
  ) AS total_latency_ms,
  COUNTIF(event_type = 'USER_MESSAGE_RECEIVED') AS turn_count,
  AVG(ttft_ms) AS avg_ttft_ms,
  COUNTIF(event_type LIKE 'HITL_%') AS hitl_events,
  COUNTIF(is_error) > 0 AS has_error,
  SUM(input_tokens) AS input_tokens,
  SUM(output_tokens) AS output_tokens,
  SUM(COALESCE(cached_tokens, 0)) AS cached_tokens,
  COUNTIF(has_cache_telemetry) AS cache_telemetry_events,
  SUM(COALESCE(total_tokens, 0)) AS total_tokens
FROM calls
GROUP BY session_id
ORDER BY MAX(timestamp) DESC, session_id
LIMIT @trace_limit
"""
)
