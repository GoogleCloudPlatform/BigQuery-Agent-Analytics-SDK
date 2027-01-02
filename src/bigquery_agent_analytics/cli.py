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

"""CLI entry point for BigQuery Agent Analytics SDK.

Usage::

    bq-agent-sdk doctor --project-id=P --dataset-id=D
    bq-agent-sdk get-trace --project-id=P --dataset-id=D --session-id=S
    bq-agent-sdk evaluate --project-id=P --dataset-id=D --evaluator=latency
    bq-agent-sdk insights --project-id=P --dataset-id=D
    bq-agent-sdk drift --project-id=P --dataset-id=D --golden-dataset=G
    bq-agent-sdk distribution --project-id=P --dataset-id=D
    bq-agent-sdk hitl-metrics --project-id=P --dataset-id=D
    bq-agent-sdk list-traces --project-id=P --dataset-id=D
    bq-agent-sdk categorical-eval --project-id=P --dataset-id=D --metrics-file=M
    bq-agent-sdk categorical-views --project-id=P --dataset-id=D
    bq-agent-sdk views create-all --project-id=P --dataset-id=D
    bq-agent-sdk views create --project-id=P --dataset-id=D EVENT_TYPE
    bq-agent-sdk evalbench-import --project-id=P --evalbench-dataset=E \
        --target-dataset=D --job-id=J
    bq-agent-sdk evalbench-failed-sessions --project-id=P --target-dataset=D \
        --job-id=J
    bq-agent-sdk evalbench-score --project-id=P --dataset-id=D --job-id=J
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any, Optional

import typer

from ._ci_log import escape_encoded_log_text
from ._ci_log import escape_log_text
from ._ci_log import escaped_log_pieces
from ._defaults import DEFAULT_ENDPOINT
from .evaluators import EvaluationReport
from .evaluators import LLMAsJudge
from .evaluators import SystemEvaluator
from .export.cli import export_app
from .formatter import format_output
from .trace import AmbiguousSessionError
from .trace import TraceFilter
from .trace import TraceSelector

app = typer.Typer(
    name="bq-agent-sdk",
    help="BigQuery Agent Analytics SDK CLI.",
    add_completion=False,
)

app.add_typer(export_app, name="export")


# Product-facing CLI surface. Wraps the same handlers that ``bq-agent-sdk``
# exposes under their implementation-shaped names, but presents them with
# product-aligned vocabulary (``context-graph`` for the materialization
# pass, etc.). New customer-facing commands should be added here.
bqaa_app = typer.Typer(
    name="bqaa",
    help=(
        "BigQuery Agent Analytics — product-facing CLI surface for building"
        " and refreshing the BigQuery context graph that traces your AI"
        " agent's decisions."
    ),
    add_completion=False,
    no_args_is_help=True,
)


@bqaa_app.callback()
def _bqaa_callback() -> None:
  """BigQuery Agent Analytics — product-facing CLI.

  The ``@callback`` keeps Typer from auto-promoting a single
  subcommand's options to the top level. Without it, ``bqaa --help``
  would show the ``context-graph`` flags directly instead of the
  subcommand list.
  """
  return None


# ------------------------------------------------------------------ #
# Shared options                                                       #
# ------------------------------------------------------------------ #

_PROJECT_HELP = "GCP project ID. [env: BQ_AGENT_PROJECT]"
_DATASET_HELP = "BigQuery dataset. [env: BQ_AGENT_DATASET]"


def _build_client(
    project_id: str,
    dataset_id: str,
    table_id: str,
    location: Optional[str] = None,
    endpoint: Optional[str] = None,
    connection_id: Optional[str] = None,
):
  """Lazily import Client and construct an instance."""
  from .client import Client  # defer heavy import

  return Client(
      project_id=project_id,
      dataset_id=dataset_id,
      table_id=table_id,
      location=location,
      verify_schema=False,
      endpoint=endpoint,
      connection_id=connection_id,
      sdk_surface="cli",
  )


def _run_binding_preflight(
    *,
    ontology_path: str | None,
    binding_path: str | None,
    project_id: str,
    location: str | None,
    strict: bool,
) -> None:
  """Run the binding-vs-BQ pre-flight validator.

  On any failure (default mode) or any failure including escalated
  warnings (strict mode), prints a structured report to stderr and
  raises ``typer.Exit(code=1)`` so extraction never starts.

  Advisory warnings in default mode print to stderr but do not flip
  the exit code — they are informational, not blocking.
  """
  if ontology_path is None or binding_path is None:
    raise typer.BadParameter(
        "Binding validation requires --ontology PATH and " "--binding PATH."
    )

  from google.cloud import bigquery

  from bigquery_ontology import load_binding
  from bigquery_ontology import load_ontology

  from .binding_validation import validate_binding_against_bigquery

  ontology = load_ontology(ontology_path)
  binding = load_binding(binding_path, ontology=ontology)
  bq_client = bigquery.Client(project=project_id, location=location)

  report = validate_binding_against_bigquery(
      ontology=ontology,
      binding=binding,
      bq_client=bq_client,
      strict=strict,
  )

  for w in report.warnings:
    typer.echo(
        f"WARN: {w.code.value} at {w.binding_path} "
        f"({w.bq_ref}): {w.detail}",
        err=True,
    )

  if not report.ok:
    typer.echo(
        f"Error: binding validation failed "
        f"({len(report.failures)} failure(s)).",
        err=True,
    )
    for f in report.failures:
      typer.echo(
          f"  {f.code.value} at {f.binding_path} ({f.bq_ref}): " f"{f.detail}",
          err=True,
      )
    raise typer.Exit(code=1)


def _load_spec_from_args(
    spec_path: str | None,
    ontology_path: str | None,
    binding_path: str | None,
    env: str | None,
) -> "ResolvedGraph":
  """Load a ResolvedGraph from either separated or combined YAML.

  Separated (--ontology + --binding) is the primary path.
  Combined (--spec-path) is a deprecated fallback.
  """
  has_any_separated = ontology_path is not None or binding_path is not None
  has_combined = spec_path is not None

  # Reject any mixing of separated and combined flags.
  if has_any_separated and has_combined:
    raise typer.BadParameter(
        "Cannot mix --ontology/--binding with --spec-path. "
        "Use --ontology PATH --binding PATH (preferred) or "
        "--spec-path PATH (deprecated), not both."
    )

  if has_any_separated:
    # Both must be present together.
    if ontology_path is None or binding_path is None:
      raise typer.BadParameter(
          "--ontology and --binding must be used together."
      )
    # --env is not supported with separated inputs.
    if env is not None:
      raise typer.BadParameter(
          "--env is only supported with --spec-path (deprecated). "
          "Separated ontology/binding YAML does not use {{ env }} "
          "placeholders."
      )
    from bigquery_ontology import load_binding
    from bigquery_ontology import load_ontology

    from .resolved_spec import resolve

    ontology = load_ontology(ontology_path)
    binding = load_binding(binding_path, ontology=ontology)
    return resolve(ontology, binding)

  if has_combined:
    import warnings

    warnings.warn(
        "--spec-path is deprecated. "
        "Use --ontology PATH --binding PATH instead.",
        DeprecationWarning,
        stacklevel=3,
    )
    from .resolved_spec import load_resolved_graph

    return load_resolved_graph(spec_path, env=env)

  raise typer.BadParameter(
      "Provide either --ontology PATH --binding PATH (preferred) "
      "or --spec-path PATH (deprecated)."
  )


# ------------------------------------------------------------------ #
# Evaluator factories                                                  #
# ------------------------------------------------------------------ #

_SYSTEM_EVALUATORS = {
    "latency": (
        lambda t: SystemEvaluator.latency(threshold_ms=t),
        lambda: SystemEvaluator.latency(),
    ),
    "error_rate": (
        lambda t: SystemEvaluator.error_rate(max_error_rate=t),
        lambda: SystemEvaluator.error_rate(),
    ),
    "turn_count": (
        lambda t: SystemEvaluator.turn_count(max_turns=int(t)),
        lambda: SystemEvaluator.turn_count(),
    ),
    "token_efficiency": (
        lambda t: SystemEvaluator.token_efficiency(max_tokens=int(t)),
        lambda: SystemEvaluator.token_efficiency(),
    ),
    "ttft": (
        lambda t: SystemEvaluator.ttft(threshold_ms=t),
        lambda: SystemEvaluator.ttft(),
    ),
    "cost": (
        lambda t: SystemEvaluator.cost_per_session(max_cost_usd=t),
        lambda: SystemEvaluator.cost_per_session(),
    ),
}

_LLM_JUDGES = {
    "correctness": (
        lambda t: LLMAsJudge.correctness(threshold=t),
        lambda: LLMAsJudge.correctness(),
    ),
    "hallucination": (
        lambda t: LLMAsJudge.hallucination(threshold=t),
        lambda: LLMAsJudge.hallucination(),
    ),
    "sentiment": (
        lambda t: LLMAsJudge.sentiment(threshold=t),
        lambda: LLMAsJudge.sentiment(),
    ),
}


def _check_judge_threshold(threshold: Optional[float]) -> None:
  """Exit 2 on an LLM-judge ``--threshold`` no 0-1 score can be held to.

  A NaN/inf or out-of-range threshold could otherwise reach the judge
  and, with ``--exit-code``, green-gate CI or fail every session.
  """
  if threshold is not None and not (
      math.isfinite(threshold) and 0.0 <= threshold <= 1.0
  ):
    typer.echo(
        "Error: --threshold must be a finite value in [0.0, 1.0], got"
        f" {threshold!r}.",
        err=True,
    )
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# Commands                                                             #
# ------------------------------------------------------------------ #


@app.command()
def doctor(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Run diagnostic health check."""
  try:
    client = _build_client(project_id, dataset_id, table_id, location)
    result = client.doctor()
    typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("get-trace")
def get_trace(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    session_id: Optional[str] = typer.Option(
        None, help="Retrieve by session ID."
    ),
    trace_id: Optional[str] = typer.Option(None, help="Retrieve by trace ID."),
    user_id: Optional[str] = typer.Option(
        None, help="Pin the session user ID."
    ),
    root_agent_name: Optional[str] = typer.Option(
        None, help="Pin the session root agent."
    ),
    experiment_id: Optional[str] = typer.Option(
        None, help="Pin the evaluation experiment."
    ),
    labels: Optional[list[str]] = typer.Option(
        None,
        "--label",
        help="Pin a custom scope label as KEY=VALUE. Repeat as needed.",
    ),
    scope_signature: Optional[str] = typer.Option(
        None, help="Pin the exact canonical scope signature."
    ),
    selector_json: Optional[str] = typer.Option(
        None,
        help=(
            "Exact TraceSelector JSON, including explicit null pins from an"
            " ambiguity candidate payload."
        ),
    ),
    allow_mixed_scope: bool = typer.Option(
        False,
        help=(
            "Return a conversation-complete trace when one intrinsic identity"
            " spans multiple scopes. Cross-identity ambiguity still raises."
        ),
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Retrieve and display a session trace."""
  selector_option_used = any(
      value is not None
      for value in (
          user_id,
          root_agent_name,
          experiment_id,
          labels,
          scope_signature,
      )
  )
  if not session_id and not trace_id and not selector_json:
    typer.echo(
        "Error: provide --session-id, --trace-id, or --selector-json.",
        err=True,
    )
    raise typer.Exit(code=2)
  if trace_id and (
      session_id or selector_json or selector_option_used or allow_mixed_scope
  ):
    typer.echo(
        "Error: --trace-id cannot be combined with session selector options.",
        err=True,
    )
    raise typer.Exit(code=2)
  if selector_json and (session_id or selector_option_used):
    typer.echo(
        "Error: --selector-json cannot be combined with other selector"
        " options.",
        err=True,
    )
    raise typer.Exit(code=2)

  try:
    selector = None
    if selector_json:
      payload = json.loads(selector_json)
      if type(payload) is not dict:
        raise ValueError("--selector-json must decode to a JSON object.")
      selector = TraceSelector(**payload)
    elif session_id and selector_option_used:
      label_pairs = []
      for item in labels or []:
        if "=" not in item:
          raise ValueError("--label must use KEY=VALUE form.")
        label_pairs.append(tuple(item.split("=", 1)))
      selector_kwargs = {
          name: value
          for name, value in (
              ("user_id", user_id),
              ("root_agent_name", root_agent_name),
              ("experiment_id", experiment_id),
          )
          if value is not None
      }
      selector = TraceSelector(
          session_id=session_id,
          **selector_kwargs,
          custom_labels=label_pairs or None,
          scope_signature=scope_signature,
      )

    client = _build_client(project_id, dataset_id, table_id, location)
    if selector is not None:
      if allow_mixed_scope:
        trace = client.get_trace_by_selector(selector, allow_mixed_scope=True)
      else:
        trace = client.get_trace_by_selector(selector)
    elif session_id:
      if allow_mixed_scope:
        trace = client.get_session_trace(session_id, allow_mixed_scope=True)
      else:
        trace = client.get_session_trace(session_id)
    else:
      trace = client.get_trace(trace_id)
    typer.echo(format_output(trace, fmt))
  except AmbiguousSessionError as exc:
    if fmt.lower() == "json":
      typer.echo(format_output(exc.to_dict(), "json"))
    else:
      typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


_STRICT_HELP = (
    "Mark empty judge scores as parse errors. BigQuery inference errors"
    " leave sessions unevaluated and are counted separately."
)


@app.command()
def evaluate(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    evaluator: str = typer.Option(
        "latency",
        help=(
            "Evaluator: latency|error_rate|turn_count|"
            "token_efficiency|context_cache_hit_rate|"
            "ttft|cost|llm-judge."
        ),
    ),
    threshold: Optional[float] = typer.Option(
        None, help="Pass/fail threshold (uses evaluator default if omitted)."
    ),
    criterion: str = typer.Option(
        "correctness",
        help=("LLM judge criterion: " "correctness|hallucination|sentiment."),
    ),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions to evaluate."),
    exit_code: bool = typer.Option(
        False,
        "--exit-code",
        help="Exit 1 on failed or unevaluated sessions.",
    ),
    fail_on_missing_cache_telemetry: bool = typer.Option(
        False,
        "--fail-on-missing-cache-telemetry",
        help=(
            "For context_cache_hit_rate, fail sessions with input tokens"
            " but no cache telemetry."
        ),
    ),
    strict: bool = typer.Option(
        False,
        help=_STRICT_HELP,
    ),
    endpoint: Optional[str] = typer.Option(
        None,
        help="AI.GENERATE endpoint for LLM judge.",
    ),
    connection_id: Optional[str] = typer.Option(
        None,
        help="BQ connection ID for AI.GENERATE.",
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Run code-based or LLM evaluation over traces."""
  try:
    if (
        fail_on_missing_cache_telemetry
        and evaluator != "context_cache_hit_rate"
    ):
      typer.echo(
          "Error: --fail-on-missing-cache-telemetry only applies to "
          "context_cache_hit_rate.",
          err=True,
      )
      raise typer.Exit(code=2)

    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )

    if evaluator == "llm-judge":
      entry = _LLM_JUDGES.get(criterion)
      if not entry:
        typer.echo(
            f"Error: unknown criterion: {criterion!r}.",
            err=True,
        )
        raise typer.Exit(code=2)
      _check_judge_threshold(threshold)
      with_t, without_t = entry
      ev = with_t(threshold) if threshold is not None else without_t()
    elif evaluator == "context_cache_hit_rate":
      kwargs = {
          "fail_on_missing_telemetry": fail_on_missing_cache_telemetry,
      }
      if threshold is not None:
        kwargs["min_hit_rate"] = threshold
      ev = SystemEvaluator.context_cache_hit_rate(**kwargs)
    else:
      entry = _SYSTEM_EVALUATORS.get(evaluator)
      if not entry:
        typer.echo(
            f"Error: unknown evaluator: {evaluator!r}.",
            err=True,
        )
        raise typer.Exit(code=2)
      with_t, without_t = entry
      ev = with_t(threshold) if threshold is not None else without_t()

    client = _build_client(
        project_id,
        dataset_id,
        table_id,
        location,
        endpoint=endpoint,
        connection_id=connection_id,
    )
    report = client.evaluate(evaluator=ev, filters=filters, strict=strict)
    _echo_report(report, fmt, exit_code, evaluator=ev)
  except typer.Exit:
    raise
  except Exception as exc:
    _echo_error(exc)
    raise typer.Exit(code=2)


def _echo_report(
    report: EvaluationReport,
    fmt: str,
    exit_code: bool,
    evaluator: Any = None,
) -> None:
  """Print a CI-safe report and apply the optional exit-code gate.

  Session IDs, judge feedback and judge-chosen metric names come from
  outside the CI job. JSON and the table's reprs already escape line
  breaks inside them, and the text summary escapes metric names, so
  ``##[`` is the one workflow command left. :func:`escape_encoded_log_text`
  writes its ``[`` as an escape that JSON and Python decode back to ``[``.
  """
  typer.echo(escape_encoded_log_text(format_output(report, fmt)))
  if exit_code and (
      report.pass_rate < 1.0 or report.details.get("inference_errors", 0) > 0
  ):
    _emit_evaluate_failures(
        report, judge_thresholds=_judge_thresholds(evaluator)
    )
    raise typer.Exit(code=1)


def _echo_error(exc: Exception) -> None:
  """Print a gate's error on one line so a CI log cannot run text from it.

  The error can quote stored data: BigQuery repeats the event value a
  failed CAST read, and the EvalBench manifest checks quote the stored
  values they reject. :func:`escape_log_text` escapes it like the FAIL
  lines.
  """
  typer.echo(f"Error: {escape_log_text(str(exc))}", err=True)


_FEEDBACK_SNIPPET_MAX = 120


def _format_feedback_snippet(
    feedback: Optional[str], max_chars: int = _FEEDBACK_SNIPPET_MAX
) -> Optional[str]:
  """Return a single-line, bounded snippet of an LLM-judge justification.

  Collapses internal whitespace runs (including newlines) to a single
  space so the snippet fits on one CI log line, then truncates to
  ``max_chars`` with a trailing ``…`` when the original was longer.
  Escapes it with :func:`escaped_log_pieces`, double quotes included,
  so the result is safe inside the emitted ``feedback="..."`` field.
  Returns ``None`` for empty / whitespace-only input so callers can
  cleanly skip the field.
  """
  if not feedback:
    return None
  collapsed = " ".join(feedback.split())
  if not collapsed:
    return None

  pieces = escaped_log_pieces(collapsed, quote=True)
  escaped = "".join(pieces)

  if len(escaped) <= max_chars:
    return escaped

  # Reserve one character for the ellipsis.
  budget = max_chars - 1
  parts = []
  length = 0

  for piece in pieces:
    if length + len(piece) > budget:
      break
    parts.append(piece)
    length += len(piece)

  return "".join(parts).rstrip() + "\u2026"


def _judge_thresholds(evaluator: Any) -> Optional[dict[str, float]]:
  """Each criterion's threshold, by name, for an LLM judge; otherwise None."""
  if not isinstance(evaluator, LLMAsJudge):
    return None
  return {c.name: c.threshold for c in evaluator._criteria}


def _unscored_criteria(
    session: Any, judge_thresholds: Optional[dict[str, float]]
) -> list[str]:
  """Names of the judge criteria a failing session has no score for.

  Uses the report's own ``details["unscored_criteria"]`` list when it has
  one, and otherwise the judge's criteria missing from ``scores``. A
  session whose evaluation raised was never judged, so it has none.
  """
  if session.details.get("evaluation_error") is not None:
    return []
  recorded = session.details.get("unscored_criteria")
  if isinstance(recorded, list):
    names = list(dict.fromkeys(str(name) for name in recorded))
  else:
    names = list(judge_thresholds or {})
  return [name for name in names if name not in session.scores]


def _usable_threshold(value: Any) -> Optional[float]:
  """*value* when it is a finite number (not a bool), otherwise None."""
  if (
      isinstance(value, (int, float))
      and not isinstance(value, bool)
      and math.isfinite(value)
  ):
    return value
  return None


def _emit_evaluate_failures(
    report: EvaluationReport,
    max_sessions: int = 10,
    judge_thresholds: Optional[dict[str, float]] = None,
) -> None:
  """Report unevaluated sessions and threshold failures before --exit-code exits.

  One line per (session_id, metric_name) that failed its threshold.
  Prefers the raw observed + budget pair (``SystemEvaluator`` prebuilts);
  falls back to score + threshold when the metric didn't declare
  observed/budget (custom ``add_metric`` users, ``LLMAsJudge``
  criteria). For LLM-judge failures the line also carries a bounded
  ``feedback="…"`` snippet drawn from ``SessionScore.llm_feedback``
  so CI logs explain *why* the judge said the session failed without
  forcing the reader to chase the JSON output. The session ID, the
  metric name and the snippet are escaped with :func:`escape_log_text`,
  so event data and judge replies cannot break a FAIL line or put a
  workflow command in it.

  A judge criterion that has no score for a failing session gets its
  own ``unscored`` FAIL line, so a judge reply with no readable score
  doesn't look like a low score or a session with no detail. The
  criteria come from the session's ``details["unscored_criteria"]``
  when the report records them, and otherwise from *judge_thresholds*
  (each LLM-judge criterion's threshold, by name), which also supplies
  the threshold shown. A scored judge criterion is checked against the
  same threshold, so one that passed gets no FAIL line.

  A failing session is guaranteed to produce at least one FAIL line —
  never just the summary header. Capped at ``max_sessions`` most-recent
  failures so CI logs stay scannable.
  """
  unevaluated = report.unevaluated_session_ids
  if unevaluated:
    typer.echo(
        f"--exit-code: {len(unevaluated)} session(s) unevaluated"
        " (judge inference error)",
        err=True,
    )
    for sid in unevaluated[:max_sessions]:
      label = (
          "(NULL session ID)"
          if sid is None
          else f"session={escape_log_text(sid)}"
      )
      typer.echo(f"  UNEVALUATED {label}", err=True)
  elif report.details.get("inference_errors", 0) > 0:
    typer.echo(
        f"--exit-code: {report.details['inference_errors']} judge inference error(s)",
        err=True,
    )

  failed = report.failed_session_scores
  if not failed:
    return
  typer.echo("", err=True)
  typer.echo(
      f"--exit-code: {len(failed)} session(s) failed (of "
      f"{report.total_sessions} evaluated)",
      err=True,
  )
  shown = failed[:max_sessions]
  for s in shown:
    session_id = escape_log_text(s.session_id)
    feedback_snippet = _format_feedback_snippet(s.llm_feedback)
    emitted_for_session = False
    for metric_name, score in s.scores.items():
      detail = s.details.get(f"metric_{metric_name}") or {}
      passed_field = detail.get("passed")
      threshold = detail.get("threshold")
      if threshold is None:
        # LLM-judge criteria keep no per-metric detail; their threshold
        # comes from the judge itself.
        threshold = _usable_threshold((judge_thresholds or {}).get(metric_name))
      # Decide pass/fail for this metric. Prefer the stashed ``passed``
      # flag; fall back to score vs threshold when the detail isn't
      # populated (older custom evaluators, LLM judges).
      if passed_field is not None:
        if passed_field:
          continue
      elif threshold is not None:
        if score >= threshold:
          continue
      else:
        # No per-metric metadata at all. Since the session is in the
        # failed bucket, we still want to name the metric; assume it
        # failed unless the score is a perfect 1.0.
        if score >= 1.0:
          continue

      observed = detail.get("observed")
      budget = detail.get("budget")
      parts = [
          f"FAIL session={session_id} metric={escape_log_text(metric_name)}"
      ]
      if observed is not None:
        if isinstance(observed, float):
          parts.append(f"observed={observed:.4g}")
        else:
          parts.append(f"observed={observed}")
      if budget is not None:
        if isinstance(budget, float):
          parts.append(f"budget={budget:.4g}")
        else:
          parts.append(f"budget={budget}")
      cache_state = detail.get("cache_state")
      if cache_state is not None:
        parts.append(f"cache_state={cache_state}")
      for key in ("cost_state", "known_cost_usd"):
        if detail.get(key) is not None:
          parts.append(f"{key}={escape_log_text(str(detail[key]))}")
      # Always include score + threshold so the reader has numeric
      # context even when observed / budget weren't declared (custom
      # metrics, LLM judges).
      parts.append(f"score={score:.4g}")
      if _usable_threshold(threshold) is not None:
        parts.append(f"threshold={threshold:.4g}")
      # LLM judges populate ``SessionScore.llm_feedback`` with the
      # judge's justification. Surface a bounded snippet on the FAIL
      # line so CI logs explain *why* without dumping the full JSON.
      # Code-based metrics leave ``llm_feedback`` empty and skip this.
      if feedback_snippet is not None:
        parts.append(f'feedback="{feedback_snippet}"')
      typer.echo("  " + " ".join(parts), err=True)
      emitted_for_session = True

    # A judge criterion with no score for this session: the judge's reply
    # had no readable score for it, which fails the session. A session
    # whose evaluation raised was never judged, so it keeps the line below.
    for metric_name in _unscored_criteria(s, judge_thresholds):
      parts = [
          f"FAIL session={session_id} metric={escape_log_text(metric_name)}",
          "unscored",
      ]
      threshold = _usable_threshold((judge_thresholds or {}).get(metric_name))
      if threshold is not None:
        parts.append(f"threshold={threshold:.4g}")
      if feedback_snippet is not None:
        parts.append(f'feedback="{feedback_snippet}"')
      typer.echo("  " + " ".join(parts), err=True)
      emitted_for_session = True

    # Safety net: a failing session must produce at least one FAIL line.
    # This triggers only if every metric's details claim passed=True
    # while the session itself is flagged failed (a bug upstream) — we
    # still point the reader at the session id.
    if not emitted_for_session:
      fallback = f"  FAIL session={session_id}"
      if feedback_snippet is not None:
        fallback += f' feedback="{feedback_snippet}"'
      else:
        fallback += " (no per-metric detail available)"
      typer.echo(fallback, err=True)
  if len(failed) > len(shown):
    typer.echo(
        f"  ... {len(failed) - len(shown)} more failing session(s) "
        f"(raise --limit or see --format=json for full list)",
        err=True,
    )


@app.command()
def insights(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions to analyze."),
    max_sessions: int = typer.Option(
        50, help="Max sessions for insights pipeline."
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Generate an insights report over recent traces."""
  try:
    from .insights import InsightsConfig

    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )
    config = InsightsConfig(max_sessions=max_sessions)
    client = _build_client(project_id, dataset_id, table_id, location)
    report = client.insights(filters=filters, config=config)
    typer.echo(format_output(report, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command()
def drift(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    golden_dataset: str = typer.Option(
        ..., help="Golden dataset name for comparison."
    ),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Detect drift between golden and production datasets."""
  try:
    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )
    client = _build_client(project_id, dataset_id, table_id, location)
    report = client.drift_detection(
        golden_dataset=golden_dataset,
        filters=filters,
    )
    typer.echo(format_output(report, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command()
def distribution(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions."),
    mode: str = typer.Option(
        "auto_group_using_semantics",
        help=(
            "Analysis mode: frequently_asked|frequently_unanswered|"
            "auto_group_using_semantics|custom."
        ),
    ),
    top_k: int = typer.Option(20, help="Top items per category."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Analyze question distribution across sessions."""
  try:
    from .feedback import AnalysisConfig

    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )
    config = AnalysisConfig(mode=mode, top_k=top_k)
    client = _build_client(project_id, dataset_id, table_id, location)
    report = client.deep_analysis(
        filters=filters,
        configuration=config,
    )
    typer.echo(format_output(report, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("hitl-metrics")
def hitl_metrics(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Display human-in-the-loop interaction metrics."""
  try:
    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )
    client = _build_client(project_id, dataset_id, table_id, location)
    result = client.hitl_metrics(filters=filters)
    typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("list-traces")
def list_traces(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    session_id: Optional[str] = typer.Option(
        None, help="Filter by session ID."
    ),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max traces to list."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """List traces matching filter criteria."""
  try:
    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        session_id=session_id,
        limit=limit,
    )
    client = _build_client(project_id, dataset_id, table_id, location)
    traces = client.list_traces(filter_criteria=filters)
    typer.echo(format_output(traces, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# categorical-eval                                                     #
# ------------------------------------------------------------------ #


@app.command("categorical-eval")
def categorical_eval(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    metrics_file: Path = typer.Option(
        ...,
        help="JSON file with metric definitions.",
        exists=True,
        readable=True,
    ),
    agent_id: Optional[str] = typer.Option(None, help="Filter by agent name."),
    last: Optional[str] = typer.Option(
        None,
        help="Time window: 30m, 1h, 24h, 7d, 30d.",
    ),
    limit: int = typer.Option(100, help="Max sessions to evaluate."),
    endpoint: Optional[str] = typer.Option(
        None,
        help="Model endpoint for classification.",
    ),
    connection_id: Optional[str] = typer.Option(
        None,
        help="BQ connection ID for AI.CLASSIFY / AI.GENERATE.",
    ),
    include_justification: bool = typer.Option(
        True,
        help="Include justification in output.",
    ),
    persist: bool = typer.Option(
        False,
        help="Write results to BigQuery.",
    ),
    results_table: Optional[str] = typer.Option(
        None,
        help="Destination table for persisted results.",
    ),
    prompt_version: Optional[str] = typer.Option(
        None,
        help="Prompt version tag for reproducibility.",
    ),
    pass_category: Optional[list[str]] = typer.Option(
        None,
        "--pass-category",
        help=(
            "Declare the pass category for a metric as"
            " METRIC=CATEGORY. Repeat for multiple metrics. Sessions"
            " whose classification for METRIC equals CATEGORY count"
            " as passing; everything else fails."
        ),
    ),
    min_pass_rate: float = typer.Option(
        1.0,
        "--min-pass-rate",
        help=(
            "Minimum per-metric pass rate required with --exit-code."
            " Applied to every metric that has a --pass-category."
            " Defaults to 1.0 (every classified session must pass)."
        ),
        min=0.0,
        max=1.0,
    ),
    exit_code: bool = typer.Option(
        False,
        "--exit-code",
        help=(
            "Return exit code 1 when any metric's pass rate falls"
            " below --min-pass-rate. Requires at least one"
            " --pass-category."
        ),
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Run categorical evaluation over agent traces."""
  try:
    from .categorical_evaluator import CategoricalEvaluationConfig
    from .categorical_evaluator import CategoricalMetricCategory
    from .categorical_evaluator import CategoricalMetricDefinition

    raw = json.loads(metrics_file.read_text())
    metrics_list = raw if isinstance(raw, list) else raw.get("metrics", [])

    metrics = []
    for m in metrics_list:
      cats = [
          CategoricalMetricCategory(
              name=c["name"],
              definition=c["definition"],
          )
          for c in m["categories"]
      ]
      metric_kwargs: dict = {
          "name": m["name"],
          "definition": m["definition"],
          "categories": cats,
      }
      if "required" in m:
        metric_kwargs["required"] = m["required"]
      metrics.append(CategoricalMetricDefinition(**metric_kwargs))

    if not metrics:
      typer.echo("Error: no metrics found in metrics file.", err=True)
      raise typer.Exit(code=2)

    config_kwargs: dict = {
        "metrics": metrics,
        "include_justification": include_justification,
        "persist_results": persist,
    }
    if endpoint is not None:
      config_kwargs["endpoint"] = endpoint
    if connection_id is not None:
      config_kwargs["connection_id"] = connection_id
    if results_table is not None:
      config_kwargs["results_table"] = results_table
    if prompt_version is not None:
      config_kwargs["prompt_version"] = prompt_version
    config = CategoricalEvaluationConfig(**config_kwargs)

    filters = TraceFilter.from_cli_args(
        last=last,
        agent_id=agent_id,
        limit=limit,
    )

    client = _build_client(
        project_id,
        dataset_id,
        table_id,
        location,
        endpoint=endpoint,
        connection_id=connection_id,
    )
    # Validate --exit-code configuration before spending any BigQuery /
    # LLM work. A missing or malformed --pass-category is a CI
    # configuration bug; it would be wasteful to run the classification
    # only to reject the flags afterwards.
    pass_map: dict[str, set[str]] = {}
    if exit_code:
      pass_map = _parse_pass_category_flags(pass_category or [])
      if not pass_map:
        typer.echo(
            "Error: --exit-code requires at least one --pass-category"
            " METRIC=CATEGORY (tells the CLI which classification"
            " counts as a pass).",
            err=True,
        )
        raise typer.Exit(code=2)

    report = client.evaluate_categorical(config=config, filters=filters)
    typer.echo(format_output(report, fmt))

    if exit_code:
      _emit_categorical_failures(report, pass_map, min_pass_rate)
      if _categorical_has_failures(report, pass_map, min_pass_rate):
        raise typer.Exit(code=1)
  except typer.Exit:
    raise
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


def _parse_pass_category_flags(flags: list[str]) -> dict[str, set[str]]:
  """Parse ``--pass-category METRIC=CATEGORY`` flags into a lookup.

  Multiple categories for the same metric are allowed (e.g. both
  ``useful`` and ``partially_useful`` pass). Invalid values raise
  ``typer.Exit(code=2)`` with a readable error.
  """
  parsed: dict[str, set[str]] = {}
  for raw in flags:
    if "=" not in raw:
      typer.echo(
          f"Error: invalid --pass-category value '{raw}'; expected"
          " METRIC=CATEGORY.",
          err=True,
      )
      raise typer.Exit(code=2)
    metric, category = raw.split("=", 1)
    metric = metric.strip()
    category = category.strip()
    if not metric or not category:
      typer.echo(
          f"Error: invalid --pass-category value '{raw}'; both"
          " METRIC and CATEGORY must be non-empty.",
          err=True,
      )
      raise typer.Exit(code=2)
    parsed.setdefault(metric, set()).add(category)
  return parsed


def _categorical_metric_pass_rate(
    report, metric_name: str, pass_categories: set[str]
) -> tuple[float, int, int, bool]:
  """Return ``(pass_rate, passing, total, metric_observed)`` for one metric.

  Walks ``report.session_results`` and counts a session as *passing*
  for ``metric_name`` iff it produced a classification with
  ``category in pass_categories``, ``not parse_error``, and
  ``passed_validation``. Sessions with a parse error, a missing
  classification, an ``out_of_bounds`` category, or no
  ``MetricResult`` entry for the metric at all count as **failing** —
  CI must not treat broken runs as passes.

  ``metric_observed`` is ``False`` iff no ``MetricResult`` for
  ``metric_name`` appeared in any session (likely a configuration
  mistake: the user declared a pass category for a metric that isn't
  in the metrics file or run window). The caller uses this to emit
  a WARN rather than a FAIL.

  The denominator is ``report.total_sessions`` when it's set; falls
  back to ``len(report.session_results)`` for older reports. Falls
  back further to summing ``report.category_distributions[metric_name]``
  when ``session_results`` is empty so the gate remains defined for
  minimal / mocked reports.

  ``total == 0`` returns ``(1.0, 0, 0, False)`` — nothing to evaluate.
  """
  session_results = getattr(report, "session_results", None) or []
  total = getattr(report, "total_sessions", 0) or len(session_results)
  metric_observed = False

  if session_results:
    passing = 0
    for sr in session_results:
      matched = False
      for mr in sr.metrics:
        if mr.metric_name != metric_name:
          continue
        metric_observed = True
        matched = True
        if (
            mr.category in pass_categories
            and not mr.parse_error
            and mr.passed_validation
        ):
          passing += 1
        # First matching MetricResult wins for this session.
        break
      # A session with no MetricResult for this metric counts as a
      # fail (parse gap, dropped response, metric missing from the
      # model output). ``matched`` is intentionally unused after the
      # loop — its only role is to document that unmatched sessions
      # don't contribute to ``passing``.
      del matched
    if total == 0:
      total = len(session_results)
    if total == 0:
      return 1.0, 0, 0, metric_observed
    return passing / total, passing, total, metric_observed

  # Fallback: no session_results (minimal mocked reports, older
  # evaluator paths). Use category_distributions but still treat an
  # empty distribution as "metric not observed" rather than a pass.
  distribution = getattr(report, "category_distributions", {}).get(
      metric_name, {}
  )
  dist_total = sum(distribution.values())
  if dist_total == 0:
    return 1.0, 0, 0, False
  metric_observed = True
  passing = sum(
      count for name, count in distribution.items() if name in pass_categories
  )
  denominator = total if total > 0 else dist_total
  return passing / denominator, passing, denominator, metric_observed


def _categorical_has_failures(
    report, pass_map: dict[str, set[str]], min_pass_rate: float
) -> bool:
  for metric_name, pass_categories in pass_map.items():
    rate, _, total, metric_observed = _categorical_metric_pass_rate(
        report, metric_name, pass_categories
    )
    # Metric that never showed up in the report is a WARN, not a FAIL
    # — that decision is handled in ``_emit_categorical_failures``. We
    # don't want a typo in the pass-category flag to turn into a
    # silent green CI.
    if not metric_observed:
      continue
    if total > 0 and rate < min_pass_rate:
      return True
  return False


def _emit_categorical_failures(
    report,
    pass_map: dict[str, set[str]],
    min_pass_rate: float,
    max_lines: int = 10,
) -> None:
  """Emit one FAIL line per metric whose pass rate is under threshold.

  Also warns (not fails) when a --pass-category references a metric
  that has no classifications in the report — a likely configuration
  mistake the reader should notice in CI logs.
  """
  failing: list[tuple[str, float, int, int]] = []
  missing_metrics: list[str] = []
  for metric_name, pass_categories in pass_map.items():
    rate, passing, total, metric_observed = _categorical_metric_pass_rate(
        report, metric_name, pass_categories
    )
    if not metric_observed:
      missing_metrics.append(metric_name)
      continue
    if total > 0 and rate < min_pass_rate:
      failing.append((metric_name, rate, passing, total))

  if not failing and not missing_metrics:
    return
  typer.echo("", err=True)
  if failing:
    typer.echo(
        f"--exit-code: {len(failing)} metric(s) under min-pass-rate"
        f" {min_pass_rate:.3g}",
        err=True,
    )
    for metric_name, rate, passing, total in failing[:max_lines]:
      passes = sorted(pass_map[metric_name])
      typer.echo(
          f"  FAIL metric={metric_name}"
          f" pass_rate={rate:.3g}"
          f" ({passing}/{total})"
          f" min={min_pass_rate:.3g}"
          f" pass_categories={','.join(passes)}",
          err=True,
      )
    if len(failing) > max_lines:
      typer.echo(
          f"  ... {len(failing) - max_lines} more failing metric(s)",
          err=True,
      )
  for metric_name in missing_metrics:
    typer.echo(
        f"  WARN --pass-category referenced metric={metric_name} but no"
        " classifications for it appeared in the report (check your"
        " metrics file and the run window)",
        err=True,
    )


# ------------------------------------------------------------------ #
# categorical-views                                                    #
# ------------------------------------------------------------------ #


@app.command("categorical-views")
def categorical_views(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    results_table: str = typer.Option(
        "categorical_results", help="Source results table name."
    ),
    location: Optional[str] = typer.Option(None, help="BQ location."),
    prefix: str = typer.Option("", help="View name prefix."),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Create dashboard views over categorical evaluation results."""
  try:
    from .categorical_views import CategoricalViewManager

    vm = CategoricalViewManager(
        project_id=project_id,
        dataset_id=dataset_id,
        results_table=results_table,
        view_prefix=prefix,
        location=location,
    )
    result = vm.create_all_views()
    typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# ontology-property-graph                                              #
# ------------------------------------------------------------------ #


@app.command("ontology-property-graph")
def ontology_property_graph(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    ontology_path: str = typer.Option(
        None,
        "--ontology",
        help="Path to ontology YAML file (use with --binding).",
    ),
    binding_path: str = typer.Option(
        None,
        "--binding",
        help="Path to binding YAML file (use with --ontology).",
    ),
    spec_path: str = typer.Option(
        None,
        "--spec-path",
        help="[Deprecated] Path to combined graph-spec YAML.",
    ),
    env: Optional[str] = typer.Option(
        None, help="Value for {{ env }} placeholder in binding.source."
    ),
    graph_name: Optional[str] = typer.Option(
        None, help="Override the property graph name."
    ),
    execute: bool = typer.Option(
        False, help="Execute the DDL against BigQuery."
    ),
    fmt: str = typer.Option(
        "sql",
        "--format",
        help="Output format: sql|json.",
    ),
) -> None:
  """Generate or create a Property Graph from an ontology YAML spec."""
  try:
    from .ontology_property_graph import OntologyPropertyGraphCompiler

    spec = _load_spec_from_args(spec_path, ontology_path, binding_path, env)
    compiler = OntologyPropertyGraphCompiler(
        project_id=project_id,
        dataset_id=dataset_id,
        spec=spec,
    )
    ddl = compiler.get_ddl(graph_name=graph_name)

    if execute:
      success = compiler.create_property_graph(graph_name=graph_name)
      result = {
          "graph_name": graph_name or spec.name,
          "graph_ref": f"{project_id}.{dataset_id}.{graph_name or spec.name}",
          "success": success,
          "ddl": ddl,
      }
      typer.echo(format_output(result, fmt if fmt != "sql" else "json"))
    else:
      if fmt == "sql":
        typer.echo(ddl)
      else:
        result = {
            "graph_name": graph_name or spec.name,
            "ddl": ddl,
        }
        typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# ontology-build (end-to-end pipeline)                                 #
# ------------------------------------------------------------------ #


@app.command("ontology-build")
def ontology_build(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    ontology_path: str = typer.Option(
        None,
        "--ontology",
        help="Path to ontology YAML file (use with --binding).",
    ),
    binding_path: str = typer.Option(
        None,
        "--binding",
        help="Path to binding YAML file (use with --ontology).",
    ),
    spec_path: str = typer.Option(
        None,
        "--spec-path",
        help="[Deprecated] Path to combined graph-spec YAML.",
    ),
    session_ids: str = typer.Option(
        ..., help="Comma-separated session IDs to extract."
    ),
    env: Optional[str] = typer.Option(
        None, help="Value for {{ env }} placeholder in binding.source."
    ),
    graph_name: Optional[str] = typer.Option(
        None, help="Override the property graph name."
    ),
    table_id: str = typer.Option(
        "agent_events", help="Source telemetry table name."
    ),
    endpoint: str = typer.Option(
        DEFAULT_ENDPOINT, help="AI.GENERATE model endpoint."
    ),
    no_ai_generate: bool = typer.Option(
        False, help="Skip AI.GENERATE; fetch raw payloads instead."
    ),
    skip_property_graph: bool = typer.Option(
        False,
        "--skip-property-graph",
        help=(
            "Skip CREATE OR REPLACE PROPERTY GRAPH. Use when the caller "
            "owns their own property-graph DDL and only wants the SDK to "
            "populate base tables. CLI exits 0 with "
            "property_graph_status='skipped:user_requested' if every table "
            "was written."
        ),
    ),
    validate_binding: bool = typer.Option(
        False,
        "--validate-binding",
        help=(
            "Pre-flight: validate the binding against live BigQuery "
            "tables before extraction. NULLABLE primary-key columns "
            "emit advisory warnings (printed to stderr). Other "
            "failures (missing tables/columns, type mismatches) "
            "short-circuit the build before any AI.GENERATE call "
            "fires. Requires --ontology + --binding."
        ),
    ),
    validate_binding_strict: bool = typer.Option(
        False,
        "--validate-binding-strict",
        help=(
            "Pre-flight: validate the binding in strict mode. Same "
            "as --validate-binding but escalates KEY_COLUMN_NULLABLE "
            "warnings into hard failures. Use in CI when you want "
            "every primary-key column to be REQUIRED. Mutually "
            "exclusive with --validate-binding."
        ),
    ),
    location: Optional[str] = typer.Option(
        None,
        "--location",
        help=(
            "BigQuery location (e.g. 'US', 'EU'). Used by the binding "
            "pre-flight validator and forwarded downstream. Required "
            "for --validate-binding[-strict] when the bound tables "
            "live outside the default location."
        ),
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Run the full ontology graph pipeline end-to-end."""
  try:
    if validate_binding and validate_binding_strict:
      raise typer.BadParameter(
          "Use --validate-binding OR --validate-binding-strict, " "not both."
      )
    if (validate_binding or validate_binding_strict) and spec_path:
      raise typer.BadParameter(
          "Binding validation requires --ontology + --binding "
          "(separated form). It is not supported with --spec-path."
      )

    from .ontology_orchestrator import build_ontology_graph

    if validate_binding or validate_binding_strict:
      _run_binding_preflight(
          ontology_path=ontology_path,
          binding_path=binding_path,
          project_id=project_id,
          location=location,
          strict=validate_binding_strict,
      )

    loaded_spec = _load_spec_from_args(
        spec_path, ontology_path, binding_path, env
    )
    sids = [s.strip() for s in session_ids.split(",") if s.strip()]
    result = build_ontology_graph(
        session_ids=sids,
        spec=loaded_spec,
        project_id=project_id,
        dataset_id=dataset_id,
        graph_name=graph_name,
        table_id=table_id,
        endpoint=endpoint,
        use_ai_generate=not no_ai_generate,
        skip_property_graph=skip_property_graph,
        location=location,
    )

    output = {
        "graph_name": result["graph_name"],
        "graph_ref": result["graph_ref"],
        "nodes_extracted": len(result["graph"].nodes),
        "edges_extracted": len(result["graph"].edges),
        "tables_created": result["tables_created"],
        "rows_materialized": result["rows_materialized"],
        "table_statuses": result.get("table_statuses", {}),
        "property_graph_created": result["property_graph_created"],
        "property_graph_status": result.get(
            "property_graph_status",
            "created" if result["property_graph_created"] else "failed",
        ),
    }
    typer.echo(format_output(output, fmt))

    failed_tables = [
        status
        for status in result.get("table_statuses", {}).values()
        if status.insert_status != "inserted"
    ]
    for status in failed_tables:
      typer.echo(
          f"Error: writing {status.rows_attempted} rows to "
          f"{status.table_ref} failed: {status.insert_error}",
          err=True,
      )

    # Distinguish "user-requested skip" (exit 0) from "creation failed"
    # (exit 1). Same property_graph_created=False, different operator
    # intent — JSON consumers read property_graph_status to tell them
    # apart without parsing stderr.
    graph_failed = (
        not result["property_graph_created"]
        and result.get("skipped_reason") != "user_requested"
    )
    if graph_failed:
      typer.echo(
          "Error: Property Graph creation failed."
          + (
              ""
              if failed_tables
              else " Tables and data were materialized but the graph object "
              "was not created."
          ),
          err=True,
      )
    if failed_tables or graph_failed:
      raise typer.Exit(code=1)
  except typer.Exit:
    raise
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# binding-validate                                                     #
# ------------------------------------------------------------------ #


@app.command("binding-validate")
def binding_validate(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    ontology_path: str = typer.Option(
        ...,
        "--ontology",
        help="Path to ontology YAML file.",
    ),
    binding_path: str = typer.Option(
        ...,
        "--binding",
        help="Path to binding YAML file.",
    ),
    location: Optional[str] = typer.Option(
        None,
        "--location",
        help="BigQuery location (e.g. 'US', 'EU').",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help=(
            "Strict mode: KEY_COLUMN_NULLABLE warnings escalate to "
            "hard failures. Use in CI when you want every primary-key "
            "column to be REQUIRED."
        ),
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Pre-flight validate a binding YAML against live BigQuery tables.

  Catches the most common authoring error (binding YAML drifted out
  of sync with physical tables) before extraction wastes
  AI.GENERATE tokens. Loads the ontology + binding, queries
  BigQuery for each referenced table's actual schema, and reports
  any drift as structured failures.

  Exit codes:
      0 — report.ok is True (no failures; warnings allowed in
          default mode and printed to stderr).
      1 — report.ok is False (failures present).
      2 — unexpected error (load failure, missing flag, etc.).

  See bq-agent-sdk binding-validate --help for all flags.
  """
  try:
    from google.cloud import bigquery

    from bigquery_ontology import load_binding
    from bigquery_ontology import load_ontology

    from .binding_validation import validate_binding_against_bigquery

    ontology = load_ontology(ontology_path)
    binding = load_binding(binding_path, ontology=ontology)
    bq_client = bigquery.Client(project=project_id, location=location)

    report = validate_binding_against_bigquery(
        ontology=ontology,
        binding=binding,
        bq_client=bq_client,
        strict=strict,
    )

    output = {
        "ok": report.ok,
        "strict": strict,
        "failures": [
            {
                "code": f.code.value,
                "binding_element": f.binding_element,
                "binding_path": f.binding_path,
                "bq_ref": f.bq_ref,
                "expected": f.expected,
                "observed": f.observed,
                "detail": f.detail,
            }
            for f in report.failures
        ],
        "warnings": [
            {
                "code": w.code.value,
                "binding_element": w.binding_element,
                "binding_path": w.binding_path,
                "bq_ref": w.bq_ref,
                "expected": w.expected,
                "observed": w.observed,
                "detail": w.detail,
            }
            for w in report.warnings
        ],
    }
    typer.echo(format_output(output, fmt))

    # Warnings always print to stderr (one line per warning) so CI
    # logs surface advisory drift even in JSON-format runs that
    # consume stdout for the report.
    for w in report.warnings:
      typer.echo(
          f"WARN: {w.code.value} at {w.binding_path} "
          f"({w.bq_ref}): {w.detail}",
          err=True,
      )

    if not report.ok:
      raise typer.Exit(code=1)
  except typer.Exit:
    raise
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# ontology-showcase-gql                                                #
# ------------------------------------------------------------------ #


@app.command("ontology-showcase-gql")
def ontology_showcase_gql(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    ontology_path: str = typer.Option(
        None,
        "--ontology",
        help="Path to ontology YAML file (use with --binding).",
    ),
    binding_path: str = typer.Option(
        None,
        "--binding",
        help="Path to binding YAML file (use with --ontology).",
    ),
    spec_path: str = typer.Option(
        None,
        "--spec-path",
        help="[Deprecated] Path to combined graph-spec YAML.",
    ),
    env: Optional[str] = typer.Option(
        None, help="Value for {{ env }} placeholder in binding.source."
    ),
    graph_name: Optional[str] = typer.Option(
        None, help="Override the property graph name."
    ),
    relationship: Optional[str] = typer.Option(
        None, help="Relationship to traverse (default: first in spec)."
    ),
    no_session_filter: bool = typer.Option(
        False, help="Omit the WHERE session_id filter."
    ),
    fmt: str = typer.Option(
        "sql",
        "--format",
        help="Output format: sql|json.",
    ),
) -> None:
  """Generate a GQL showcase query from an ontology YAML spec."""
  try:
    from .ontology_orchestrator import compile_showcase_gql

    spec = _load_spec_from_args(spec_path, ontology_path, binding_path, env)
    gql = compile_showcase_gql(
        spec,
        project_id=project_id,
        dataset_id=dataset_id,
        graph_name=graph_name,
        relationship_name=relationship,
        session_filter=not no_session_filter,
    )

    if fmt == "sql":
      typer.echo(gql)
    else:
      output = {
          "graph_name": graph_name or spec.name,
          "relationship": relationship or spec.relationships[0].name,
          "gql": gql,
      }
      typer.echo(format_output(output, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# views sub-commands                                                   #
# ------------------------------------------------------------------ #

views_app = typer.Typer(
    name="views",
    help="Manage per-event-type and cross-event BigQuery views.",
    add_completion=False,
)
app.add_typer(views_app, name="views")

_DENIED_COLUMN_HELP = (
    "Payload column missing from the events table, for tables written"
    " with BigQueryLoggerConfig(payload_column_denylist=[...]). One of"
    " content, content_parts, attributes or latency_ms (exact case)."
    " Repeat as needed. A view that reads a denied column is skipped by"
    " create-all and rejected by create; denying attributes also drops"
    " the otel_span_id / otel_trace_id columns."
)


def _build_view_manager(
    project_id: str,
    dataset_id: str,
    table_id: str,
    prefix: str,
    denied_columns: Optional[list[str]] = None,
):
  """Lazily import ViewManager and construct an instance.

  ``denied_columns`` holds the ``--denied-column`` values. ``ViewManager``
  validates them exactly as it validates its ``denied_columns`` argument;
  a rejected name is re-raised as a ``ValueError`` that names the flag.
  """
  from .views import ViewManager

  try:
    return ViewManager(
        project_id=project_id,
        dataset_id=dataset_id,
        table_id=table_id,
        view_prefix=prefix,
        denied_columns=tuple(denied_columns or ()),
    )
  except ValueError as exc:
    # The constructor raises ValueError only for a denied column name
    # it does not accept.
    raise ValueError(f"Invalid --denied-column: {exc}") from exc


@views_app.command("create-all")
def views_create_all(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    prefix: str = typer.Option("adk_", help="View name prefix."),
    denied_columns: Optional[list[str]] = typer.Option(
        None,
        "--denied-column",
        help=_DENIED_COLUMN_HELP,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview the ordered CREATE OR REPLACE VIEW plan without BigQuery.",
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Create all views, or preview the ordered plan with --dry-run."""
  try:
    vm = _build_view_manager(
        project_id, dataset_id, table_id, prefix, denied_columns
    )
    if dry_run:
      plan = vm.plan_all_views()
      if fmt == "table":
        result = [
            {
                "key": view["key"],
                "name": view.get("name") or "",
                "target": view.get("target") or "",
                "action": (
                    "skip"
                    if view["denied_columns"]
                    else "error"
                    if view.get("error") is not None
                    else "CREATE OR REPLACE VIEW"
                ),
                "denied_columns": ",".join(view["denied_columns"]),
                "error": view.get("error") or "",
            }
            for view in plan
        ]
      else:
        result = {
            "dry_run": True,
            "created": False,
            "action": "CREATE OR REPLACE VIEW",
            "views": [
                view
                for view in plan
                if not view["denied_columns"] and view.get("error") is None
            ],
            "skipped": [view for view in plan if view["denied_columns"]],
            "failed": [
                view
                for view in plan
                if not view["denied_columns"] and view.get("error") is not None
            ],
        }
    else:
      result = vm.create_all_views()
    typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@views_app.command("create")
def views_create(
    event_type: str = typer.Argument(
        help="Event type, or cross-event view key, to create a view for."
    ),
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    table_id: str = typer.Option("agent_events", help="Events table name."),
    prefix: str = typer.Option("adk_", help="View name prefix."),
    denied_columns: Optional[list[str]] = typer.Option(
        None,
        "--denied-column",
        help=_DENIED_COLUMN_HELP,
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Create a single per-event-type or cross-event view."""
  try:
    vm = _build_view_manager(
        project_id, dataset_id, table_id, prefix, denied_columns
    )
    vm.create_view(event_type)
    result = {"event_type": event_type, "status": "created"}
    typer.echo(format_output(result, fmt))
  except Exception as exc:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# ------------------------------------------------------------------ #
# materialize-window (cron-friendly graph refresh)                     #
# ------------------------------------------------------------------ #


def _validate_context_graph_input_mode(
    ontology_path: Optional[str],
    binding_path: Optional[str],
    property_graph_path: Optional[str],
    graph: Optional[str] = None,
) -> None:
  """Enforce exactly one input mode for the graph-refresh command.

  Exactly one of ``--graph``, ``--property-graph``, or (``--ontology`` +
  ``--binding``) must be supplied. Raises ``typer.BadParameter`` (rendered as
  a usage error) otherwise. Kept as a pure helper so the rule is unit-tested
  directly rather than through brittle assertions on rendered CLI output.
  """
  has_separated = ontology_path is not None or binding_path is not None
  modes_supplied = sum(
      [graph is not None, property_graph_path is not None, has_separated]
  )
  if modes_supplied > 1:
    raise typer.BadParameter(
        "Use exactly one of --graph, --property-graph, or"
        " --ontology/--binding."
    )
  if modes_supplied == 0 or (
      has_separated and (ontology_path is None or binding_path is None)
  ):
    raise typer.BadParameter(
        "Provide --graph NAME, --property-graph PATH, or both --ontology PATH"
        " and --binding PATH."
    )


@app.command("materialize-window")
def materialize_window(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help="BigQuery dataset."
    ),
    ontology_path: Optional[str] = typer.Option(
        None,
        "--ontology",
        help=(
            "Path to ontology YAML file. Use with --binding, or omit both and"
            " pass --graph to derive them from the property graph you already"
            " deployed to BigQuery."
        ),
    ),
    binding_path: Optional[str] = typer.Option(
        None,
        "--binding",
        help="Path to binding YAML file (use with --ontology).",
    ),
    property_graph_path: Optional[str] = typer.Option(
        None,
        "--property-graph",
        help=(
            "Path to a CREATE PROPERTY GRAPH .sql file. Derives the ontology"
            " and binding from the graph definition + table schemas, so no"
            " hand-written ontology.yaml/binding.yaml is needed. Mutually"
            " exclusive with --ontology/--binding."
        ),
    ),
    graph: Optional[str] = typer.Option(
        None,
        "--graph",
        help=(
            "Name of a property graph already deployed to BigQuery (bare"
            " name, dataset.graph, or project.dataset.graph; bare names"
            " resolve in --dataset-id). Reads the graph's DDL back from"
            " INFORMATION_SCHEMA.PROPERTY_GRAPHS and derives the ontology and"
            " binding from it + the live table schemas — the deployed graph"
            " is the single source of truth. Mutually exclusive with"
            " --property-graph and --ontology/--binding."
        ),
    ),
    events_table: str = typer.Option(
        "agent_events",
        "--events-table",
        help="Source telemetry table name (in --dataset-id).",
    ),
    lookback_hours: float = typer.Option(
        ...,
        "--lookback-hours",
        help=(
            "Hard upper bound on how far back to discover sessions. "
            "Combined with the state-table checkpoint and --overlap-"
            "minutes to compute the actual scan window."
        ),
    ),
    overlap_minutes: float = typer.Option(
        15.0,
        "--overlap-minutes",
        help=(
            "Re-process events newer than (last_checkpoint - "
            "overlap_minutes). Catches late-arriving rows. Session-"
            "level idempotency keeps re-runs safe."
        ),
    ),
    completion_event_type: str = typer.Option(
        "AGENT_COMPLETED",
        "--completion-event-type",
        help=(
            "Treat sessions as done when this event_type appears in "
            "--events-table. Parameterized so non-BQ-AA-plugin "
            "emitters aren't locked out."
        ),
    ),
    include_active_sessions: bool = typer.Option(
        False,
        "--include-active-sessions",
        help=(
            "Drop the completion-event filter and materialize every "
            "session seen in the window. Partial coverage; useful "
            "for debugging, not production."
        ),
    ),
    state_table: Optional[str] = typer.Option(
        None,
        "--state-table",
        help=(
            "Checkpoint table reference. Default: "
            "{project}.{dataset}._bqaa_materialization_state. Accepts "
            "table / dataset.table / project.dataset.table."
        ),
    ),
    graph_name: Optional[str] = typer.Option(
        None,
        "--graph-name",
        help="Property-graph name. Default: binding's ontology field.",
    ),
    bundles_root: Optional[str] = typer.Option(
        None,
        "--bundles-root",
        envvar="BQAA_BUNDLES_ROOT",
        help=(
            "Compiled-bundle directory. When set, the runtime "
            "registry routes events through compiled bundles with "
            "validator-gated fallback to --reference-extractors-"
            "module."
        ),
    ),
    reference_extractors_module: Optional[str] = typer.Option(
        None,
        "--reference-extractors-module",
        help=(
            "Dotted module path exposing EXTRACTORS dict. Required "
            "when --bundles-root is set."
        ),
    ),
    max_sessions: Optional[int] = typer.Option(
        None,
        "--max-sessions",
        help="Hard cap on sessions per run (cost guardrail).",
    ),
    location: Optional[str] = typer.Option(
        None, "--location", help="BigQuery location (e.g. 'US', 'EU')."
    ),
    validate_binding: bool = typer.Option(
        True,
        "--validate-binding/--no-validate-binding",
        help=(
            "Pre-flight binding-validate against live BQ tables "
            "before extraction. The 'fail before AI.GENERATE "
            "spend' contract from #161. Default on. Skipped on "
            "--dry-run regardless."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Discover sessions but don't extract, validate, or "
            "materialize. Writes no state-table row."
        ),
    ),
    backfill: bool = typer.Option(
        False,
        "--backfill",
        help=(
            "Backfill mode: re-materialize a fixed historical window "
            "given by --from / --to without reading or advancing the "
            "steady-state checkpoint. REQUIRES --state-key-suffix so "
            "the backfill's state rows occupy a distinct state_key "
            "namespace from the steady-state cron — without a suffix "
            "the backfill row would later be read as the cron's "
            "checkpoint and silently rewind the high-water mark."
        ),
    ),
    from_time: Optional[str] = typer.Option(
        None,
        "--from",
        help=(
            "Backfill window lower bound, inclusive. UTC ISO 8601 "
            "(e.g. 2026-05-01T00:00:00Z). Required when --backfill."
        ),
    ),
    to_time: Optional[str] = typer.Option(
        None,
        "--to",
        help=(
            "Backfill window upper bound, exclusive. UTC ISO 8601 "
            "(e.g. 2026-05-08T00:00:00Z). Required when --backfill."
        ),
    ),
    state_key_suffix: Optional[str] = typer.Option(
        None,
        "--state-key-suffix",
        help=(
            "Optional suffix folded into the state-key SHA. Use to "
            "isolate backfill / re-extraction runs from the steady-"
            "state cron so their state rows never advance the live "
            "checkpoint. Treat as a stable name (e.g. "
            "'backfill-may-w1') — changing it produces a new "
            "state_key and a fresh checkpoint stream."
        ),
    ),
    extraction_mode: str = typer.Option(
        "ai-fallback",
        "--extraction-mode",
        help=(
            "Extraction path for each session's events. "
            "'ai-fallback' (default) — structured extractors run "
            "and AI.GENERATE fills any gaps; existing behavior. "
            "'compiled-only' — structured extractors only; no AI "
            "call; unhandled spans surface as typed "
            "'empty_extraction' failures with sample diagnostics. "
            "Pick 'compiled-only' to drop roles/aiplatform.user "
            "from the runtime SA (no LLM calls under this mode, "
            "asserted by SDK tests)."
        ),
    ),
    max_session_age_hours: Optional[float] = typer.Option(
        None,
        "--max-session-age-hours",
        help=(
            "Enable the orphan-session watchdog (issue #180). When "
            "set, the orchestrator additionally scans for sessions "
            "whose first event is older than N hours but which "
            "never emitted the completion event. Each new orphan "
            "surfaces as a typed 'session_orphaned' failure in the "
            "JSON report; the state table records per-scan "
            "(mode='orphan_scan') and cumulative "
            "(mode='orphan_ledger') audit rows under the same "
            "state_key. Disabled by default; skipped in --backfill "
            "mode."
        ),
    ),
    endpoint: str = typer.Option(
        DEFAULT_ENDPOINT,
        "--endpoint",
        help=(
            "Vertex AI model for the AI.GENERATE extraction "
            "fallback (used in 'ai-fallback' mode). Short names "
            "resolve to a locations/global publisher URL, so "
            "Gemini 3.x models such as 'gemini-3.8-flash' work "
            "here. Ignored under --extraction-mode=compiled-only "
            "(no AI call is made)."
        ),
    ),
    fmt: str = typer.Option(
        "json",
        "--format",
        help="Output format: json|text|table.",
    ),
) -> None:
  """Time-window-driven graph refresh.

  Discover sessions whose terminal event landed in
  ``[scan_start, scan_end)``, extract each session's full history,
  and materialize. Append-only state table tracks the high-water
  mark so subsequent runs pick up where the last left off.

  Exit codes:
      0 — every discovered session materialized cleanly.
      1 — expected failure. Either at least one session failed
          (only successes strictly before the first failure can
          advance the checkpoint) OR --validate-binding detected
          schema drift against live BigQuery before extraction
          (no sessions materialized; drift recorded in the state
          table audit trail).
      2 — unexpected internal error (load failure, missing flag,
          programming bug).
  """
  # Validate the input mode before any work: exactly one of
  # --graph, --property-graph, or (--ontology + --binding).
  _validate_context_graph_input_mode(
      ontology_path, binding_path, property_graph_path, graph
  )

  try:
    from .materialize_window import _parse_backfill_timestamp
    from .materialize_window import run_materialize_window

    # Parse --from / --to at the CLI boundary. Empty strings are
    # treated as "unset" so an env-var pass-through that passes
    # the empty default through doesn't accidentally flip the
    # backfill validator. The materializer's own validator then
    # enforces the required-when-backfill contract.
    parsed_from = _parse_backfill_timestamp("--from", from_time)
    parsed_to = _parse_backfill_timestamp("--to", to_time)

    result = run_materialize_window(
        project_id=project_id,
        dataset_id=dataset_id,
        ontology_path=ontology_path,
        binding_path=binding_path,
        property_graph_path=property_graph_path,
        graph=graph,
        events_table=events_table,
        lookback_hours=lookback_hours,
        overlap_minutes=overlap_minutes,
        completion_event_type=completion_event_type,
        include_active_sessions=include_active_sessions,
        state_table=state_table,
        graph_name=graph_name,
        bundles_root=bundles_root,
        reference_extractors_module=reference_extractors_module,
        max_sessions=max_sessions,
        location=location,
        validate_binding=validate_binding,
        dry_run=dry_run,
        backfill=backfill,
        from_time=parsed_from,
        to_time=parsed_to,
        extraction_mode=extraction_mode,
        state_key_suffix=state_key_suffix,
        max_session_age_hours=max_session_age_hours,
        endpoint=endpoint,
    )
    typer.echo(format_output(result.to_json(), fmt))
    if not result.ok:
      raise typer.Exit(code=1)
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


# Register the same ``materialize_window`` callback as the
# ``context-graph`` subcommand on the product-facing ``bqaa`` app.
# Both ``bq-agent-sdk materialize-window`` and ``bqaa context-graph``
# now reach the identical implementation. The latter is the
# product-facing name; the former is preserved for backward
# compatibility with the internal developer workflow.
bqaa_app.command(
    "context-graph",
    help=(
        "Build or refresh the BigQuery context graph from agent events."
        " Scans the configured event window, extracts entities and"
        " relationships per session, and materializes the graph tables."
    ),
)(materialize_window)


_MIN_SCORE_HELP = (
    "COMPARATOR=MIN_SCORE score gate (repeatable): a session fails when the"
    " comparator scores below MIN_SCORE, or has no score."
)
_MISSING_SCORE_PASSES_HELP = (
    "Treat a missing or NULL score for a --min-score comparator as passing"
    " instead of failing."
)


def _evalbench_score_policy(
    min_scores: Optional[list[str]], missing_score_passes: bool
) -> Optional[Any]:
  """Build the ``EvalScorePolicy`` behind ``--min-score`` options."""
  from .evalbench import EvalScorePolicy

  thresholds: dict[str, float] = {}
  for item in min_scores or []:
    comparator, separator, value = item.rpartition("=")
    if not separator or not comparator:
      raise ValueError(
          f"--min-score must be COMPARATOR=MIN_SCORE, got {item!r}"
      )
    try:
      thresholds[comparator] = float(value)
    except ValueError:
      raise ValueError(
          f"--min-score {item!r}: MIN_SCORE must be a number"
      ) from None
  if not thresholds:
    return None
  return EvalScorePolicy(
      thresholds, missing_score_fails=not missing_score_passes
  )


@app.command("evalbench-import")
def evalbench_import(
    project_id: str = typer.Option(
        ...,
        envvar="BQ_AGENT_PROJECT",
        help="Project containing the EvalBench source tables.",
    ),
    evalbench_dataset: str = typer.Option(
        ...,
        "--evalbench-dataset",
        help="Dataset containing EvalBench configs, results, and scores.",
    ),
    job_id: str = typer.Option(
        ..., "--job-id", help="EvalBench job_id to import."
    ),
    target_dataset: str = typer.Option(
        ...,
        "--target-dataset",
        help="BQAA-owned dataset that receives the mirror tables.",
    ),
    target_project: Optional[str] = typer.Option(
        None,
        "--target-project",
        help="Target project (defaults to --project-id).",
    ),
    events_table: str = typer.Option(
        "evalbench_agent_events",
        "--events-table",
        help="Mirror event table name in --target-dataset.",
    ),
    scores_table: str = typer.Option(
        "evalbench_scores_imported",
        "--scores-table",
        help="Imported score table name in --target-dataset.",
    ),
    import_version: Optional[str] = typer.Option(
        None,
        "--import-version",
        help=(
            "Version label for this import. Defaults to a fingerprint of the"
            " source rows so an unchanged source is a no-op."
        ),
    ),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Atomically overwrite an existing import version.",
    ),
    snapshot_at: Optional[str] = typer.Option(
        None,
        "--snapshot-at",
        help=(
            "ISO-8601 timestamp; read all three source tables FOR SYSTEM_TIME"
            " AS OF this instant so a still-running job cannot mix versions."
        ),
    ),
    failed_sessions_view: str = typer.Option(
        "evalbench_failed_sessions",
        "--failed-sessions-view",
        help=(
            "Failed-session view name in --target-dataset, kept pinned to"
            " this job's latest successful import."
        ),
    ),
    skip_failed_sessions_view: bool = typer.Option(
        False,
        "--skip-failed-sessions-view",
        help="Do not create or update the failed-session view.",
    ),
    min_score: Optional[list[str]] = typer.Option(
        None,
        "--min-score",
        help=_MIN_SCORE_HELP + " Rendered into the failed-session view.",
    ),
    missing_score_passes: bool = typer.Option(
        False, "--missing-score-passes", help=_MISSING_SCORE_PASSES_HELP
    ),
    location: Optional[str] = typer.Option(
        None, "--location", help="BigQuery location."
    ),
    fmt: str = typer.Option(
        "json", "--format", help="Output format: json|text|table."
    ),
) -> None:
  """Snapshot one EvalBench job into BQAA-owned mirror tables.

  Reads the job's configs/results/scores, maps them to synthetic agent
  events, and publishes events, scores, and a manifest row as one immutable
  import version via a single BigQuery transaction. The ADK plugin's
  production ``agent_events`` table is never written. Every successful run
  also keeps the ``--failed-sessions-view`` pinned to the job's latest
  successful import (see ``evalbench-failed-sessions``).

  Exit codes:
      0 — imported, replaced, or unchanged (see ``status`` in the output).
      2 — invalid input (including the reserved ``agent_events`` table
          name), a changed source under an explicit --import-version, a
          version already bound to other destination tables, a
          failed-session view at that name that belongs to another job, or
          a BigQuery error.
  """
  try:
    from .evalbench import _parse_timestamp
    from .evalbench import _validate_destination_table
    from .evalbench import EvalBenchRun

    # Reject the reserved ADK plugin table before any BigQuery read or write.
    _validate_destination_table("events_table", events_table)
    _validate_destination_table("scores_table", scores_table)
    if not skip_failed_sessions_view:
      _validate_destination_table("failed_sessions_view", failed_sessions_view)
    policy = _evalbench_score_policy(min_score, missing_score_passes)

    parsed_snapshot = None
    if snapshot_at is not None:
      parsed_snapshot = _parse_timestamp(snapshot_at)
      if parsed_snapshot is None:
        raise ValueError(
            f"--snapshot-at must be an ISO-8601 timestamp, got {snapshot_at!r}"
        )

    run = EvalBenchRun.from_bigquery(
        project_id=project_id,
        evalbench_dataset=evalbench_dataset,
        job_id=job_id,
        location=location,
        snapshot_at=parsed_snapshot,
    )
    result = run.materialize(
        target_project=target_project,
        target_dataset=target_dataset,
        events_table=events_table,
        scores_table=scores_table,
        import_version=import_version,
        replace=replace,
        failed_sessions_view=(
            None if skip_failed_sessions_view else failed_sessions_view
        ),
        policy=policy,
    )
    typer.echo(format_output(result.to_dict(), fmt))
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("evalbench-native-import")
def evalbench_native_import(
    source_table: str = typer.Option(
        ...,
        "--source-table",
        help=(
            "Fully-qualified project.dataset.table reference of the"
            " production ADK agent_events table to read (read-only)."
        ),
    ),
    job_id: str = typer.Option(
        ..., "--job-id", help="Native snapshot job_id (the pin's first half)."
    ),
    target_dataset: str = typer.Option(
        ...,
        "--target-dataset",
        help="BQAA-owned dataset that receives the snapshot tables.",
    ),
    target_project: Optional[str] = typer.Option(
        None,
        "--target-project",
        help="Target project (defaults to the source table's project).",
    ),
    events_table: str = typer.Option(
        "evalbench_agent_events",
        "--events-table",
        help="Snapshot event table name in --target-dataset.",
    ),
    scores_table: str = typer.Option(
        "evalbench_scores_imported",
        "--scores-table",
        help="Native score table name in --target-dataset.",
    ),
    session_id: Optional[list[str]] = typer.Option(
        None,
        "--session-id",
        help="Optional session id filter for the source read (repeatable).",
    ),
    import_version: Optional[str] = typer.Option(
        None,
        "--import-version",
        help=(
            "Version label for this snapshot. Defaults to a fingerprint of"
            " the source rows so an unchanged source is a no-op."
        ),
    ),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Atomically overwrite an existing import version.",
    ),
    snapshot_at: Optional[str] = typer.Option(
        None,
        "--snapshot-at",
        help=(
            "ISO-8601 timestamp; read agent_events FOR SYSTEM_TIME AS OF"
            " this instant so a live table cannot mix versions."
        ),
    ),
    failed_sessions_view: str = typer.Option(
        "evalbench_failed_sessions",
        "--failed-sessions-view",
        help=(
            "Failed-session view name in --target-dataset, kept pinned to"
            " this job's latest successful publication."
        ),
    ),
    skip_failed_sessions_view: bool = typer.Option(
        False,
        "--skip-failed-sessions-view",
        help="Do not create or update the failed-session view.",
    ),
    span_labels_table: Optional[str] = typer.Option(
        None,
        "--span-labels-table",
        help=(
            "Optional span-labels table name in --target-dataset (e.g."
            " evalbench_span_labels). When set, span-level G1 labels for"
            " every failed session (frozen taxonomy v0.1.0, #466) are kept"
            " as rows keyed by (job_id, import_version) plus the manifest"
            " generation they were synchronized under, and a companion"
            " view <name>_pinned is kept pinned to that exact generation"
            " (it exposes rows only while that generation is the job's"
            " latest publication, so a failed sync can never join stale"
            " labels onto a newer snapshot). The opt-in is durable per"
            " job: later native imports maintain the span snapshot even"
            " without this flag, or fail closed. The table retains every"
            " version's rows, so an eval_id-only join against it fans out"
            " across retained versions: join the failed-session view to"
            " the pinned view on eval_id, or to the table on job_id +"
            " import_version + generation_id + eval_id. Rows without a"
            " real span_id fail the publish closed; no synthetic span"
            " identifiers."
        ),
    ),
    min_score: Optional[list[str]] = typer.Option(
        None,
        "--min-score",
        help=_MIN_SCORE_HELP + " Rendered into the failed-session view.",
    ),
    missing_score_passes: bool = typer.Option(
        False, "--missing-score-passes", help=_MISSING_SCORE_PASSES_HELP
    ),
    location: Optional[str] = typer.Option(
        None, "--location", help="BigQuery location."
    ),
    fmt: str = typer.Option(
        "json", "--format", help="Output format: json|text|table."
    ),
) -> None:
  """Snapshot production agent_events natively (no EvalBench tables, #463).

  The EvalBench-adapter exit ramp: reads production ADK ``agent_events``
  rows (read-only), derives one deterministic ``goal_completion`` score per
  session (1.0 iff the session logged AGENT_COMPLETED — completed, not
  passed), and publishes events, scores, and a manifest row as one
  immutable ``(job_id, import_version)`` snapshot exactly as
  ``evalbench-import`` does, keeping the ``--failed-sessions-view`` pinned
  to the job's latest successful publication. No EvalBench ``configs`` /
  ``results`` / ``scores`` tables are read, and the production
  ``agent_events`` table is never written. ``evalbench-import`` (#97)
  stays as the optional adapter on-ramp.

  With ``--span-labels-table``, span-level G1 labels (#466/#469) for every
  failed session are additionally kept as rows of that table, keyed by the
  same ``(job_id, import_version)`` pin, derived under one effective score
  policy shared with the failed-session view (the frozen
  ``goal_completion=1.0`` gate is merged into ``--min-score``; a
  conflicting ``goal_completion`` threshold is rejected). The opt-in is
  durable: the dataset's ``evalbench_span_bindings`` registry records the
  binding, and every later native import of a bound job maintains the
  span snapshot under the same resolved policy — with or without this
  flag — or fails closed before the failed-session view advances. The
  table retains rows for every published version, so an ``eval_id``-only
  join fans out across retained versions: join through the companion
  ``<span-labels-table>_pinned`` view — pinned to the exact synchronized
  generation and empty whenever that generation is no longer the job's
  latest publication — or add ``job_id``, ``import_version``, and
  ``generation_id`` to the join keys. Session-level ``failed_sessions``
  + G1 remains the denominator; span rows only localize it.

  Exit codes:
      0 — imported, replaced, or unchanged (see ``status`` in the output).
      2 — invalid input (including the reserved ``agent_events``
          destination name), a changed source under an explicit
          --import-version, a version already bound to other destination
          tables, a failed-session view at that name that belongs to
          another job, or a BigQuery error.
  """
  try:
    from .evalbench import _parse_timestamp
    from .evalbench import _validate_destination_table
    from .native_events import NativeAgentEventsRun

    # Reject the reserved ADK plugin table before any BigQuery read or write.
    _validate_destination_table("events_table", events_table)
    _validate_destination_table("scores_table", scores_table)
    if not skip_failed_sessions_view:
      _validate_destination_table("failed_sessions_view", failed_sessions_view)
    if span_labels_table is not None:
      _validate_destination_table("span_labels_table", span_labels_table)
      if skip_failed_sessions_view:
        # Rejected before any BigQuery read: span rows localize the
        # failed-sessions denominator, so skipping its view would let the
        # pinned join boundaries diverge. materialize() enforces the same
        # rule for jobs the span-binding registry keeps bound without the
        # flag.
        raise ValueError(
            "--span-labels-table cannot be combined with"
            " --skip-failed-sessions-view: span labels require the"
            " failed-sessions view they localize"
        )
    policy = _evalbench_score_policy(min_score, missing_score_passes)

    parsed_snapshot = None
    if snapshot_at is not None:
      parsed_snapshot = _parse_timestamp(snapshot_at)
      if parsed_snapshot is None:
        raise ValueError(
            f"--snapshot-at must be an ISO-8601 timestamp, got {snapshot_at!r}"
        )

    run = NativeAgentEventsRun.from_bigquery(
        source_table=source_table,
        job_id=job_id,
        session_ids=session_id or None,
        location=location,
        snapshot_at=parsed_snapshot,
    )
    result = run.materialize(
        target_project=target_project,
        target_dataset=target_dataset,
        events_table=events_table,
        scores_table=scores_table,
        import_version=import_version,
        replace=replace,
        failed_sessions_view=(
            None if skip_failed_sessions_view else failed_sessions_view
        ),
        policy=policy,
        span_labels_table=span_labels_table,
    )
    typer.echo(format_output(result.to_dict(), fmt))
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("evalbench-failed-sessions")
def evalbench_failed_sessions(
    project_id: str = typer.Option(
        ...,
        envvar="BQ_AGENT_PROJECT",
        help="Project holding the BQAA-owned target dataset.",
    ),
    target_dataset: str = typer.Option(
        ...,
        "--target-dataset",
        help="BQAA-owned dataset the EvalBench job was imported into.",
    ),
    job_id: str = typer.Option(
        ..., "--job-id", help="EvalBench job_id whose failed sessions to list."
    ),
    import_version: Optional[str] = typer.Option(
        None,
        "--import-version",
        help=(
            "Pin one published import version. Defaults to the job's latest"
            " successful import (the version the failed-session view tracks)."
        ),
    ),
    min_score: Optional[list[str]] = typer.Option(
        None, "--min-score", help=_MIN_SCORE_HELP
    ),
    missing_score_passes: bool = typer.Option(
        False, "--missing-score-passes", help=_MISSING_SCORE_PASSES_HELP
    ),
    include_passed: bool = typer.Option(
        False,
        "--include-passed",
        help="Also list the sessions that passed (failed = false).",
    ),
    location: Optional[str] = typer.Option(
        None, "--location", help="BigQuery location."
    ),
    fmt: str = typer.Option(
        "json", "--format", help="Output format: json|text|table."
    ),
) -> None:
  """List the failed sessions of one published EvalBench import version.

  Runs the W0.4 failed-session contract (``failed_sessions_sql``) against
  exactly one ``(job_id, import_version)`` recorded in the import manifest,
  so sessions of different import versions are never mixed. Each row's
  ``session_id``/``trace_id`` is the version-specific identity that
  ``Client.get_session_trace`` drills into.

  Exit codes:
      0 — the listing was produced (possibly empty).
      2 — invalid input (including a malformed --min-score), a job or
          version with no published import, or a BigQuery error.
  """
  try:
    from .evalbench import failed_sessions

    policy = _evalbench_score_policy(min_score, missing_score_passes)
    result = failed_sessions(
        target_project=project_id,
        target_dataset=target_dataset,
        job_id=job_id,
        import_version=import_version,
        policy=policy,
        include_passed=include_passed,
        location=location,
    )
    if fmt == "table":
      typer.echo(format_output(result.sessions, fmt))
    else:
      typer.echo(format_output(result.to_dict(), fmt))
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


@app.command("evalbench-score")
def evalbench_score(
    project_id: str = typer.Option(
        ...,
        envvar="BQ_AGENT_PROJECT",
        help="Project holding the BQAA-owned dataset the job was imported into.",
    ),
    dataset_id: str = typer.Option(
        ...,
        envvar="BQ_AGENT_DATASET",
        help="BQAA-owned dataset holding the mirror tables and manifest.",
    ),
    table_id: str = typer.Option(
        "evalbench_agent_events",
        "--table-id",
        help=(
            "Mirror event table the version was published to (never the ADK"
            " plugin's agent_events)."
        ),
    ),
    job_id: str = typer.Option(
        ..., "--job-id", help="EvalBench job_id to score."
    ),
    evaluator: str = typer.Option(
        "correctness",
        "--evaluator",
        help="LLM judge: correctness|hallucination|sentiment.",
    ),
    threshold: Optional[float] = typer.Option(
        None,
        "--threshold",
        help="Pass/fail threshold 0-1 (uses the judge default if omitted).",
    ),
    import_version: Optional[str] = typer.Option(
        None,
        "--import-version",
        help=(
            "Score one published import version. Defaults to the job's"
            " latest successful import (the version the failed-session"
            " view tracks)."
        ),
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help=_STRICT_HELP,
    ),
    exit_code: bool = typer.Option(
        False,
        "--exit-code",
        help="Exit 1 on failed or unevaluated sessions.",
    ),
    endpoint: Optional[str] = typer.Option(
        None, "--endpoint", help="AI.GENERATE endpoint for the LLM judge."
    ),
    connection_id: Optional[str] = typer.Option(
        None, "--connection-id", help="BQ connection ID for AI.GENERATE."
    ),
    location: Optional[str] = typer.Option(
        None, "--location", help="BigQuery location."
    ),
    fmt: str = typer.Option(
        "json", "--format", help="Output format: json|text|table."
    ),
) -> None:
  """Score one published EvalBench import version with the LLM judge.

  A thin wrapper over ``Client.evaluate`` + ``LLMAsJudge``: the client is
  pointed at the mirror events table, the version is resolved from the
  import manifest exactly as ``evalbench-failed-sessions`` does (latest
  successful import unless ``--import-version`` pins one), and the judge
  runs over ``TraceFilter(experiment_id=job_id)`` narrowed to that version's
  session ids, so retained versions of one job are never mixed. The report
  is the ordinary ``EvaluationReport`` with ``details.evalbench`` naming the
  scored job, version, table, and pinned session count.

  Exit codes:
      0 — the scorecard was produced (failures included, without
          ``--exit-code``).
      1 — ``--exit-code`` and a session failed or could not be judged.
      2 — invalid input (unknown ``--evaluator``, a ``--threshold``
          outside ``[0.0, 1.0]`` or non-finite, the reserved
          ``agent_events`` table, a job or version with no published
          import, a ``--table-id`` the version was not published to, a
          version with no sessions), or a BigQuery error.
  """
  try:
    from .evalbench import _validate_destination_table
    from .evalbench import import_sessions

    entry = _LLM_JUDGES.get(evaluator)
    if not entry:
      typer.echo(
          f"Error: unknown evaluator: {evaluator!r}; expected"
          " correctness|hallucination|sentiment.",
          err=True,
      )
      raise typer.Exit(code=2)
    # Reject the reserved ADK plugin table before any BigQuery call.
    _validate_destination_table("table_id", table_id)
    _check_judge_threshold(threshold)
    with_t, without_t = entry
    judge = with_t(threshold) if threshold is not None else without_t()

    client = _build_client(
        project_id,
        dataset_id,
        table_id,
        location,
        endpoint=endpoint,
        connection_id=connection_id,
    )
    # ``events_table`` makes ``import_sessions`` check the manifest's
    # binding against --table-id (and re-validate the stored reference)
    # before any events-table query is submitted; the comparison below is
    # only a second line of defense on the returned pin.
    pinned = import_sessions(
        target_project=project_id,
        target_dataset=dataset_id,
        job_id=job_id,
        import_version=import_version,
        events_table=table_id,
        location=location,
        bq_client=client.bq_client,
    )
    events_ref = f"{project_id}.{dataset_id}.{table_id}"
    if pinned.events_table != events_ref:
      raise ValueError(
          f"EvalBench job {job_id!r} import_version"
          f" {pinned.import_version!r} is published in"
          f" {pinned.events_table!r}, not {events_ref!r}; pass the"
          " --table-id it was published to"
      )
    report = client.evaluate(
        evaluator=judge, filters=pinned.trace_filter(), strict=strict
    )
    report.details["evalbench"] = {
        "job_id": pinned.job_id,
        "import_version": pinned.import_version,
        "events_table": pinned.events_table,
        "pinned_sessions": pinned.session_count,
    }
    _echo_report(report, fmt, exit_code, evaluator=judge)
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    _echo_error(exc)
    raise typer.Exit(code=2)


@bqaa_app.command("seed-events")
def seed_events(
    project_id: str = typer.Option(
        ..., envvar="BQ_AGENT_PROJECT", help=_PROJECT_HELP
    ),
    dataset_id: str = typer.Option(
        ..., envvar="BQ_AGENT_DATASET", help=_DATASET_HELP
    ),
    events_table: str = typer.Option(
        "agent_events",
        "--events-table",
        help="Destination telemetry table name (in --dataset-id).",
    ),
    sessions: Optional[int] = typer.Option(
        None,
        "--sessions",
        help=(
            "Number of synthetic sessions (>= 1). Default depends on"
            " --scenario: 5 for decision, 100 for decision-realistic,"
            " 100 for retail-returns."
        ),
    ),
    seed: Optional[int] = typer.Option(
        None,
        "--seed",
        help=(
            "Seed for deterministic IDs/content. Timestamps remain anchored to"
            " run time unless using the SDK with an injected now."
        ),
    ),
    scenario: str = typer.Option(
        "decision",
        "--scenario",
        help=(
            "Synthetic scenario: decision (small, default),"
            " decision-realistic (100-session, multi-day, mixed outcomes), or"
            " retail-returns (multi-agent refund/exchange flow with LLM"
            " token/latency telemetry)."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Generate and report events without creating the table or inserting.",
    ),
    fmt: str = typer.Option(
        "json", "--format", help="Output format: json|text|table."
    ),
) -> None:
  """Seed a dataset with synthetic agent_events for the context graph.

  Generates decision telemetry (TOOL_COMPLETED + AGENT_COMPLETED) so
  ``bqaa context-graph`` has sessions to process. The ``decision`` scenario
  emits only terminal-event-closed sessions; ``decision-realistic`` also
  includes failed, truncated, and orphaned (no terminal event) sessions.
  ``retail-returns`` emits a multi-agent refund/exchange flow with
  LLM_REQUEST/LLM_RESPONSE token-usage and latency telemetry (one terminal
  AGENT_COMPLETED per session) for token/latency analytics demos.

  Exit codes:
      0 — events generated (and inserted, unless --dry-run).
      1 — BigQuery returned insert errors (reported in the JSON output).
      2 — invalid input or unexpected internal error.
  """
  try:
    from .seed_events import run_seed_events

    result = run_seed_events(
        project_id=project_id,
        dataset_id=dataset_id,
        sessions=sessions,
        seed=seed,
        scenario=scenario,
        events_table=events_table,
        dry_run=dry_run,
    )
    typer.echo(format_output(result.to_json(), fmt))
    if not result.ok:
      raise typer.Exit(code=1)
  except typer.Exit:
    raise
  except Exception as exc:  # noqa: BLE001
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=2)


def main() -> None:
  """Entry point for ``bq-agent-sdk``."""
  app()


def bqaa_main() -> None:
  """Entry point for the product-facing ``bqaa`` console script."""
  bqaa_app()


_DEPRECATION_NOTICE = (
    "DeprecationWarning: 'bqaa-materialize-window' is deprecated and will"
    " be removed in a future release. Use 'bqaa context-graph' with the"
    " same flags instead."
)


def _print_deprecation_warning() -> None:
  """Print the ``bqaa-materialize-window`` deprecation notice to stderr.

  Extracted from ``_materialize_window_entry`` for testability.
  """
  print(_DEPRECATION_NOTICE, file=sys.stderr)


def _materialize_window_entry() -> None:
  """Deprecated entry point for the standalone ``bqaa-materialize-window``
  console script.

  Prints a one-line deprecation notice to stderr, then invokes the same
  handler the ``bqaa context-graph`` subcommand uses. Behavior is
  otherwise unchanged so existing deploy scripts, Terraform modules,
  and CI pipelines that already shell out to ``bqaa-materialize-window``
  keep working through the deprecation window.

  Builds a Click command directly from the ``materialize_window``
  callback so ``--help`` renders as
  ``Usage: bqaa-materialize-window [OPTIONS]`` — collapsed, no
  nested subcommand.
  """
  from typer.main import get_command_from_info
  from typer.models import CommandInfo

  _print_deprecation_warning()
  info = CommandInfo(name=None, callback=materialize_window)
  click_cmd = get_command_from_info(
      info, pretty_exceptions_short=True, rich_markup_mode=None
  )
  click_cmd()


if __name__ == "__main__":
  main()
