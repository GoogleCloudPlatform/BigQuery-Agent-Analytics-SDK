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

"""Compatibility exports and legacy LLM judge API and SQL helpers."""

from __future__ import annotations

from dataclasses import dataclass
import decimal
import logging
import math
import numbers
import re
from typing import Any, Iterable, Optional
import warnings

from ._ci_log import escape_log_text
from ._defaults import DEFAULT_ENDPOINT
from .performance_evaluator import BigQueryTraceEvaluator
from .performance_evaluator import PerformanceEvaluator
from .system_evaluator import CodeEvaluator
from .system_evaluator import EvaluationReport
from .system_evaluator import SESSION_SUMMARY_QUERY
from .system_evaluator import SessionScore
from .system_evaluator import SystemEvaluator
from .trace import _final_response_sql
from .utils import _parse_json_from_text
from .utils import strip_markdown_fences

__all__ = [
    "SystemEvaluator",
    "CodeEvaluator",
    "PerformanceEvaluator",
    "BigQueryTraceEvaluator",
    "LLMAsJudge",
    "EvaluationReport",
    "SessionScore",
    "SESSION_SUMMARY_QUERY",
    "DEFAULT_ENDPOINT",
    "strip_markdown_fences",
    "render_ai_generate_judge_query",
    "AI_GENERATE_JUDGE_BATCH_QUERY",
    "LLM_JUDGE_BATCH_QUERY",
    "split_judge_prompt_template",
]

logger = logging.getLogger("bigquery_agent_analytics." + __name__)

_CORRECTNESS_PROMPT = """\
You are evaluating an AI agent's response for correctness.

## Conversation Trace
{trace_text}

## Final Agent Response
{final_response}

## Instructions
Score the response on a scale of 1 to 10 for correctness: Did the \
agent provide an accurate, factual response that addresses the \
user's request?

Respond with ONLY a valid JSON object:
{{"correctness": <score>, "justification": "<brief reason>"}}
"""

_HALLUCINATION_PROMPT = """\
You are evaluating an AI agent's response for hallucination.

## Conversation Trace
{trace_text}

## Final Agent Response
{final_response}

## Instructions
Score the response on a scale of 1 to 10 for faithfulness (where \
10 means NO hallucination). Does the response contain claims not \
supported by the tool results or conversation context?

Respond with ONLY a valid JSON object:
{{"faithfulness": <score>, "justification": "<brief reason>"}}
"""

_SENTIMENT_PROMPT = """\
You are evaluating the sentiment of an AI agent's conversation.

## Conversation Trace
{trace_text}

## Final Agent Response
{final_response}

## Instructions
Score the overall sentiment and helpfulness of the interaction \
on a scale of 1 to 10 (10 = very positive and helpful).

Respond with ONLY a valid JSON object:
{{"sentiment": <score>, "justification": "<brief reason>"}}
"""


@dataclass
class _JudgeCriterion:
  """A single LLM-as-judge criterion."""

  name: str
  prompt_template: str
  score_key: str
  threshold: float = 0.5


def _empty_reply_reason(response) -> str:
  """Why a Gemini API reply has no text: block or finish reason.

  With no candidates at all, the prompt itself was usually blocked;
  otherwise the finish reason says why the reply stopped (for example
  ``MAX_TOKENS`` when thinking used up the output cap).
  """
  candidates = getattr(response, "candidates", None)
  if not candidates:
    block_reason = getattr(
        getattr(response, "prompt_feedback", None), "block_reason", None
    )
    if block_reason is not None:
      return f"block_reason={block_reason}"
  try:
    finish_reason = candidates[0].finish_reason
  except (AttributeError, IndexError, TypeError):
    finish_reason = None
  return f"finish_reason={finish_reason}"


class _FailedCallScore(float):
  """The 0.0 that ``LLMAsJudge._judge_criterion`` returns when the call raises.

  It fails the criterion at any threshold. A float subclass keeps the
  method's two-value ``(score, feedback)`` result, which existing
  wrappers of the method return.
  """


class LLMAsJudge:
  """Legacy criterion-based evaluator using the Gemini API per session.

  Direct ``evaluate_session`` calls use the Gemini API. Through
  ``Client.evaluate``, existing BigQuery AI.GENERATE/BQML execution and
  Gemini API fallback remain supported, including the client's endpoint
  and connection settings. This adapter preserves the existing factories
  and custom criteria API. New one-sided and side-by-side evaluations use
  :class:`PerformanceEvaluator`.
  """

  def __init__(
      self,
      name: str = "llm_judge",
      criteria: Optional[Iterable[_JudgeCriterion]] = None,
      model: Optional[str] = None,
  ) -> None:
    """Creates a judge.

    Args:
        name: Evaluator name.
        criteria: Criteria to judge. Each needs a different name. The
            judge keeps its own copy.
        model: LLM model to use for judging.

    Raises:
        ValueError: If two criteria have the same name.
    """
    # Copy so a generator is read only once and later changes to the
    # caller's list (or add_criterion here) don't reach the other side.
    criteria_list = list(criteria) if criteria is not None else []
    seen: set[str] = set()
    for criterion in criteria_list:
      if criterion.name in seen:
        raise ValueError(f"Duplicate criterion name {criterion.name!r}.")
      seen.add(criterion.name)
    self.name = name
    self._criteria: list[_JudgeCriterion] = criteria_list
    self.model = model or DEFAULT_ENDPOINT

  @property
  def llm_judge_model(self) -> str:
    """Model alias shared with the performance evaluator configuration."""
    return self.model

  @llm_judge_model.setter
  def llm_judge_model(self, model: str) -> None:
    self.model = model

  def add_criterion(
      self,
      name: str,
      prompt_template: str,
      score_key: str,
      threshold: float = 0.5,
  ) -> LLMAsJudge:
    """Adds a custom evaluation criterion.

    The judge's reply should give the score under ``score_key`` as a
    number from 0 to 10. It is divided by 10 before it is compared with
    ``threshold``, so a threshold of 0.7 needs a score of at least 7.

    Args:
        name: Criterion name. It must differ from the names of the
            criteria already added, since scores are reported by name.
        prompt_template: Prompt with {trace_text} and
            {final_response} placeholders.
        score_key: JSON key in LLM response containing the score
            (0-10 scale).
        threshold: Pass/fail threshold (0-1 scale).

    Returns:
        Self for chaining.

    Raises:
        ValueError: If threshold is not a finite number in [0.0, 1.0],
            or a criterion with this name was already added.
    """
    if any(c.name == name for c in self._criteria):
      raise ValueError(f"Duplicate criterion name {name!r}.")
    validated_threshold = PerformanceEvaluator._validated_threshold(
        threshold, "threshold", unit_interval=True
    )
    self._criteria.append(
        _JudgeCriterion(
            name=name,
            prompt_template=prompt_template,
            score_key=score_key,
            threshold=validated_threshold,
        )
    )
    return self

  async def evaluate_session(
      self,
      trace_text: str,
      final_response: str,
  ) -> SessionScore:
    """Evaluates a session using the LLM judge.

    Args:
        trace_text: Formatted trace text.
        final_response: Final agent response.

    Returns:
        SessionScore with LLM-judged scores. A criterion whose reply has
        no usable score (empty, unreadable or out of range) is left out
        of ``scores`` and fails the session at any threshold, as on the
        ``ML.GENERATE_TEXT`` judge path (``AI.GENERATE`` clamps an
        out-of-range score into 0-10 instead). A judge call that raises
        (an API error, a timeout, or ``google-genai`` not installed) is
        recorded as a failed ``0.0`` score, and also fails at any
        threshold.
    """
    scores: dict[str, float] = {}
    feedback_parts: list[str] = []
    passed = bool(self._criteria)

    for criterion in self._criteria:
      score, feedback = await self._judge_criterion(
          criterion,
          trace_text,
          final_response,
      )
      if feedback:
        feedback_parts.append(f"{criterion.name}: {feedback}")
      if score is None:
        passed = False
        continue
      call_failed = isinstance(score, _FailedCallScore)
      scores[criterion.name] = 0.0 if call_failed else score
      if call_failed or score < criterion.threshold:
        passed = False

    return SessionScore(
        session_id="",
        scores=scores,
        passed=passed,
        llm_feedback="\n".join(feedback_parts) or None,
    )

  async def _judge_criterion(
      self,
      criterion: _JudgeCriterion,
      trace_text: str,
      final_response: str,
  ) -> tuple[Optional[float], str]:
    """Evaluates one criterion via LLM call.

    Returns ``(score, feedback)``, the same two values as before, so code
    that wraps this method keeps working. The score is ``None`` when the
    reply has no usable score, so the caller can tell it apart from a
    real 0. When the call itself raises, the score is a
    ``_FailedCallScore`` of ``0.0``, so the criterion fails at any
    threshold.
    """
    prompt = criterion.prompt_template.format(
        trace_text=trace_text,
        final_response=final_response or "No response.",
    )

    try:
      from google import genai
      from google.genai import types

      client = genai.Client()
      response = await client.aio.models.generate_content(
          model=self.model,
          contents=prompt,
          config=types.GenerateContentConfig(
              temperature=0.1,
              max_output_tokens=2048,
          ),
      )

      text = (response.text or "").strip()
      if not text:
        reason = _empty_reply_reason(response)
        logger.warning(
            "LLM judge: the model returned no text (%s).",
            escape_log_text(reason),
        )
        return None, f"The judge model returned no text ({reason})."
      result = _parse_json_from_text(text)

      if isinstance(result, dict) and criterion.score_key in result:
        invalid = "Invalid judge score: expected a number from 0 to 10"
        value = result[criterion.score_key]
        if isinstance(value, bool):
          return None, invalid
        try:
          raw = float(value)
        except (TypeError, ValueError, OverflowError) as e:
          # A score that isn't a number is a bad reply, not a failed call:
          # leave the criterion unscored. The error quotes the reply, so
          # escape it for the CLI's stderr as below.
          logger.warning("LLM judge failed: %s", escape_log_text(str(e)))
          return None, str(e)
        if not math.isfinite(raw) or not 0 <= raw <= 10:
          return None, invalid
        score = raw / 10.0  # Normalize 0-10 to 0-1
        justification = result.get("justification", "")
        return score, justification

      return None, text

    except ImportError:
      logger.warning("google-genai not installed, skipping LLM judge.")
      return _FailedCallScore(0.0), "google-genai not installed"
    except Exception as e:
      # The error can quote the judge's reply, and the CLI prints SDK
      # warnings to stderr, which a CI runner parses for commands.
      message = str(e) or type(e).__name__
      logger.warning("LLM judge failed: %s", escape_log_text(message))
      return _FailedCallScore(0.0), message

  # ---- Pre-built evaluators ---- #

  @staticmethod
  def correctness(
      threshold: float = 0.5,
      model: Optional[str] = None,
  ) -> LLMAsJudge:
    """Pre-built correctness evaluator.

    Args:
        threshold: Minimum score to pass (0-1).
        model: LLM model to use for judging.

    Returns:
        LLMAsJudge configured for correctness.
    """
    judge = LLMAsJudge(
        name="correctness_judge",
        model=model,
    )
    judge.add_criterion(
        name="correctness",
        prompt_template=_CORRECTNESS_PROMPT,
        score_key="correctness",
        threshold=threshold,
    )
    return judge

  @staticmethod
  def hallucination(
      threshold: float = 0.5,
      model: Optional[str] = None,
  ) -> LLMAsJudge:
    """Pre-built hallucination (faithfulness) evaluator.

    Args:
        threshold: Minimum faithfulness score to pass (0-1).
        model: LLM model to use for judging.

    Returns:
        LLMAsJudge configured for hallucination detection.
    """
    judge = LLMAsJudge(
        name="hallucination_judge",
        model=model,
    )
    judge.add_criterion(
        name="faithfulness",
        prompt_template=_HALLUCINATION_PROMPT,
        score_key="faithfulness",
        threshold=threshold,
    )
    return judge

  @staticmethod
  def sentiment(
      threshold: float = 0.5,
      model: Optional[str] = None,
  ) -> LLMAsJudge:
    """Pre-built sentiment evaluator.

    Args:
        threshold: Minimum sentiment score to pass (0-1).
        model: LLM model to use for judging.

    Returns:
        LLMAsJudge configured for sentiment analysis.
    """
    judge = LLMAsJudge(
        name="sentiment_judge",
        model=model,
    )
    judge.add_criterion(
        name="sentiment",
        prompt_template=_SENTIMENT_PROMPT,
        score_key="sentiment",
        threshold=threshold,
    )
    return judge


# Each session's final answer, picked with the rules of
# ``Trace.final_response`` (#595).
_JUDGE_FINAL_RESPONSES = _final_response_sql(
    "`{project}.{dataset}.{table}`", "{where}"
)

# Limits on the judge's transcript, the same as ``dossier_from_events`` uses for
# one tool result and for the whole text.
_JUDGE_MAX_JSON_CHARS = 8000
_JUDGE_MAX_TRACE_CHARS = 200_000
_JUDGE_CUT_MARKER = " ... [truncated]"

# A request for credentials can hold tokens or authorization codes, so the judge
# only gets the name of the tool that asked. ADK also logs the request as a
# TOOL_PAUSED row with the same content, which the pause kind and ADK's own tool
# name identify.
_JUDGE_CREDENTIAL_EVENTS = (
    "HITL_CREDENTIAL_REQUEST",
    "HITL_CREDENTIAL_REQUEST_COMPLETED",
)
_JUDGE_CREDENTIAL_PAUSE_KIND = "hitl_credential"
_JUDGE_CREDENTIAL_TOOL = "adk_request_credential"
_JUDGE_CREDENTIAL_PAUSE_SQL = f"""\
JSON_VALUE(attributes, '$.adk.pause_kind')
              = '{_JUDGE_CREDENTIAL_PAUSE_KIND}'"""
_JUDGE_TOOL_EVENTS = (
    "TOOL_STARTING",
    "TOOL_COMPLETED",
    "TOOL_ERROR",
    "TOOL_PAUSED",
)


def _judge_cut_sql(expression: str, limit: int) -> str:
  """SQL for *expression*, cut to *limit* characters with a marker."""
  return (
      f"CASE WHEN LENGTH({expression}) > {limit}"
      f" THEN CONCAT(SUBSTR({expression}, 1, {limit}), '{_JUDGE_CUT_MARKER}')"
      f" ELSE {expression} END"
  )


# One event's text in the judge's transcript: the message, the model's or a
# remote agent's reply, or a tool event's name, arguments and result as JSON,
# then the error if there is one. ``client._judge_event_text`` is the same rule
# in Python for the Gemini API judge.
_JUDGE_EVENT_TEXT_SQL = f"""\
CASE
          WHEN event_type IN {_JUDGE_CREDENTIAL_EVENTS}
            OR {_JUDGE_CREDENTIAL_PAUSE_SQL}
            OR JSON_VALUE(content, '$.tool') = '{_JUDGE_CREDENTIAL_TOOL}'
            THEN COALESCE(JSON_VALUE(content, '$.tool'), '')
          ELSE LTRIM(CONCAT(
            COALESCE(
              NULLIF(JSON_VALUE(content, '$.text_summary'), ''),
              NULLIF(JSON_VALUE(content, '$.response'), ''),
              CASE
                WHEN JSON_TYPE(JSON_QUERY(content, '$.response'))
                  IN ('object', 'array')
                  THEN {_judge_cut_sql(
                      "TO_JSON_STRING(JSON_QUERY(content, '$.response'))",
                      _JUDGE_MAX_JSON_CHARS,
                  )}
              END,
              NULLIF(JSON_VALUE(content, '$.artifacts[0].parts[0].text'), ''),
              CASE
                WHEN NULLIF(JSON_VALUE(content, '$.tool'), '') IS NOT NULL
                  THEN {_judge_cut_sql(
                      "TO_JSON_STRING(content)", _JUDGE_MAX_JSON_CHARS
                  )}
              END,
              ''
            ),
            COALESCE(CONCAT(' error: ', NULLIF(error_message, '')), '')
          ), ' ')
        END"""

# The same text for an events table without the ``attributes`` column. The pause
# kind is unknown there, so any tool event could be a credential request and
# shows only the tool's name.
_JUDGE_EVENT_TEXT_NO_ATTRIBUTES_SQL = _JUDGE_EVENT_TEXT_SQL.replace(
    _JUDGE_CREDENTIAL_PAUSE_SQL, f"event_type IN {_JUDGE_TOOL_EVENTS}"
)


def _is_missing_attributes_error(error: Exception) -> bool:
  """Whether BigQuery rejected a query for lack of an ``attributes`` column."""
  return bool(
      re.search(
          r"Unrecognized name:\s*(?:`attributes`|attributes\b)",
          str(error),
          re.IGNORECASE,
      )
  )


# The sessions that the judge scores, with each transcript cut to its limit.
_JUDGE_SESSION_TRACES_SQL = (
    """\
full_traces AS (
  SELECT
    session_id,
    STRING_AGG(
      CONCAT(
        event_type, ': ',
        """
    + _JUDGE_EVENT_TEXT_SQL
    + """
      ),
      '\\n' ORDER BY timestamp
    ) AS trace_text,
    -- The final answer, chosen like Trace.final_response.
    ANY_VALUE(final_responses.final_response) AS final_response
  FROM `{project}.{dataset}.{table}`
  LEFT JOIN final_responses USING (session_id)
  WHERE {where}
  GROUP BY session_id
  HAVING LENGTH(trace_text) > 10
  ORDER BY MAX(timestamp) DESC, session_id
  LIMIT @trace_limit
),
session_traces AS (
  SELECT
    session_id,
    """
    + _judge_cut_sql("trace_text", _JUDGE_MAX_TRACE_CHARS)
    + """ AS trace_text,
    final_response
  FROM full_traces
)"""
)

_AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE = (
    """\
WITH """
    + _JUDGE_FINAL_RESPONSES
    + ",\n"
    + _JUDGE_SESSION_TRACES_SQL
    + """
SELECT
  session_id,
  trace_text,
  final_response,
  gen.score AS score,
  gen.justification AS justification,
  gen.status AS gen_status
FROM (
  SELECT
    session_id,
    trace_text,
    final_response,
    AI.GENERATE(
      -- The Python prompt template is rebuilt at SQL time:
      --   prefix ++ trace_text ++ middle ++ final_response ++ suffix
      -- Each segment is a separate query parameter so AI.GENERATE
      -- sees the exact full Python template (including the
      -- per-criterion output-format spec) the API-fallback path uses.
      prompt => CONCAT(
        @judge_prompt_prefix, trace_text,
        @judge_prompt_middle, COALESCE(final_response, 'N/A'),
        @judge_prompt_suffix
      ),
      endpoint => '{endpoint}',{connection_arg}
      model_params => JSON '{{"generationConfig": {{"temperature": 0.1, "maxOutputTokens": 2048}}}}',
      output_schema => 'score INT64, justification STRING'
    ) AS gen
  FROM session_traces
)
"""
)


def render_ai_generate_judge_query(
    *,
    project: str,
    dataset: str,
    table: str,
    where: str,
    endpoint: str,
    connection_id: Optional[str] = None,
) -> str:
  """Render the AI.GENERATE judge batch query for a given config.

  .. deprecated:: 0.3.0
      Use ``Client.evaluate(LLMAsJudge(...))`` for BigQuery judging or
      :class:`PerformanceEvaluator` for direct Gemini API judging.

  ``AI.GENERATE`` is BigQuery's scalar generative function.
  """
  warnings.warn(
      (
          "render_ai_generate_judge_query is deprecated and will be removed in"
          " a future version. Use Client.evaluate(LLMAsJudge(...)) for"
          " BigQuery judging or PerformanceEvaluator for Gemini API judging."
      ),
      DeprecationWarning,
      stacklevel=2,
  )
  return _render_ai_generate_judge_query(
      project=project,
      dataset=dataset,
      table=table,
      where=where,
      endpoint=endpoint,
      connection_id=connection_id,
  )


# Named C-style escapes GoogleSQL accepts inside quoted strings and
# identifiers. Any other character in the 0x00-0x1F + 0x7F range goes
# through ``\xHH``.
_NAMED_CONTROL_ESCAPES = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\b": "\\b",
    "\f": "\\f",
}

_CONTROL_CHARACTER = re.compile(r"[\x00-\x1F\x7F]")


def _escape_sql_quoted(value: str, quote: str = "'") -> str:
  """Escapes *value* to sit between two *quote* characters in GoogleSQL.

  GoogleSQL string literals and backtick-quoted identifiers use C-style
  escapes, not ANSI quote doubling. Backslashes are escaped first, so the
  escapes added after them are not escaped again, then *quote*, then
  control characters. The result can't end the quoted token early, and it
  decodes back to *value*.
  """
  escaped = value.replace("\\", "\\\\").replace(quote, "\\" + quote)
  return _CONTROL_CHARACTER.sub(
      lambda match: _NAMED_CONTROL_ESCAPES.get(
          match.group(0), f"\\x{ord(match.group(0)):02x}"
      ),
      escaped,
  )


def _finite_float(value: Any, name: str) -> float:
  """Returns *value* as a plain finite ``float`` to format into SQL.

  Raises ``ValueError`` naming *name* unless *value* is a real number or
  a ``Decimal``, and finite: a string, ``None``, ``bool`` (although it
  subclasses ``int``), NaN or an infinity is refused.
  """
  if isinstance(value, bool) or not isinstance(
      value, (numbers.Real, decimal.Decimal)
  ):
    raise ValueError(f"{name} must be a number; got {value!r}")
  try:
    number = float(value)
  except (OverflowError, ValueError):
    # An int too large for a float, or a signaling-NaN Decimal.
    number = math.nan
  if not math.isfinite(number):
    raise ValueError(f"{name} must be finite; got {value!r}")
  return number


def _whole_int(value: Any, name: str) -> int:
  """Returns *value* as a plain ``int`` to format into SQL.

  Raises ``ValueError`` naming *name* unless *value* is an integer, or a
  finite real number or ``Decimal`` without a fractional part; ``bool``
  is refused. The fraction check is exact, not after rounding to float.
  """
  if isinstance(value, numbers.Integral) and not isinstance(value, bool):
    return int(value)
  _finite_float(value, name)
  whole = int(value)
  if whole != value:
    raise ValueError(f"{name} must be a whole number; got {value!r}")
  return whole


def _render_ai_generate_judge_query(
    *,
    project: str,
    dataset: str,
    table: str,
    where: str,
    endpoint: str,
    connection_id: Optional[str] = None,
) -> str:
  """Internal implementation used by the supported BigQuery judge path.

  *endpoint* and *connection_id* are client configuration, which the
  BigQuery Remote Function takes from the request's
  ``userDefinedContext``, so both are escaped for their single-quoted
  literals: a quote or backslash can't end them and add SQL.
  """
  if connection_id:
    escaped_connection_id = _escape_sql_quoted(connection_id)
    connection_arg = f"\n      connection_id => '{escaped_connection_id}',"
  else:
    connection_arg = ""
  return _AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE.format(
      project=project,
      dataset=dataset,
      table=table,
      where=where,
      endpoint=_escape_sql_quoted(endpoint),
      connection_arg=connection_arg,
  )


# Legacy template kept for backward compatibility with pre-created
# BQ ML models.
_LEGACY_LLM_JUDGE_BATCH_QUERY = (
    """\
WITH """
    + _JUDGE_FINAL_RESPONSES
    + ",\n"
    + _JUDGE_SESSION_TRACES_SQL
    + """
SELECT
  session_id,
  trace_text,
  final_response,
  ml_generate_text_llm_result AS evaluation,
  ml_generate_text_status AS gen_status
FROM ML.GENERATE_TEXT(
  MODEL `{model}`,
  (
    SELECT
      session_id,
      trace_text,
      final_response,
      -- Same prefix/middle/suffix substitution as the AI.GENERATE
      -- path; preserves the full Python prompt_template.
      CONCAT(
        @judge_prompt_prefix, trace_text,
        @judge_prompt_middle, COALESCE(final_response, 'N/A'),
        @judge_prompt_suffix
      ) AS prompt
    FROM session_traces
  ),
  STRUCT(
    0.1 AS temperature,
    500 AS max_output_tokens,
    TRUE AS flatten_json_output
  )
)
"""
)


_TRACE_SENTINEL = "\x00__BQAA_JUDGE_TRACE__\x00"
_RESPONSE_SENTINEL = "\x00__BQAA_JUDGE_RESPONSE__\x00"


def split_judge_prompt_template(prompt_template: str) -> tuple[str, str, str]:
  """Split a Python judge prompt into ``(prefix, middle, suffix)``.

  The Python ``LLMAsJudge`` prompt template uses ``{trace_text}`` and
  ``{final_response}`` placeholders (in that order) to interpolate
  per-session inputs. The BigQuery-native ``AI.GENERATE`` and
  ``ML.GENERATE_TEXT`` paths can't use Python ``str.format`` — they
  build the prompt at SQL time. This helper returns the three
  literal segments those SQL paths need to ``CONCAT`` together with
  the SQL-side ``trace_text`` and ``final_response`` columns,
  preserving the exact full template (including the per-criterion
  output-format spec that follows the placeholders).

  Internally the helper format()s the template once with sentinel
  values, so any literal ``{{...}}`` braces in the source template
  (e.g. the JSON output spec ``{{"correctness": <score>, ...}}``)
  are correctly un-escaped before splitting. The SQL paths see the
  same string the API-fallback path's ``str.format(...)`` would
  produce.

  Args:
      prompt_template: The Python prompt template, expected to
          contain both ``{trace_text}`` and ``{final_response}``
          placeholders in that order.

  Returns:
      ``(prefix, middle, suffix)`` such that
      ``prefix + trace_text + middle + final_response + suffix``
      reproduces ``prompt_template.format(trace_text=..., final_response=...)``
      for any inputs. When a placeholder is missing, the helper
      synthesizes a labeled section for the missing input and
      places the label *immediately before* the injected value
      (label first, then value), so the model reads
      ``...Trace:\n<TRACE>\nResponse:\n<RESPONSE>...`` rather than
      the value followed by an orphan label.
  """
  warnings.warn(
      "split_judge_prompt_template is deprecated and will be removed in a future version.",
      DeprecationWarning,
      stacklevel=2,
  )
  return _split_judge_prompt_template(prompt_template)


def _split_judge_prompt_template(prompt_template: str) -> tuple[str, str, str]:
  """Internal implementation used by the supported BigQuery judge path."""
  has_trace = "{trace_text}" in prompt_template
  has_response = "{final_response}" in prompt_template

  # Reminder for the fallback branches below: the SQL CONCAT runs
  #   prefix ++ trace_text ++ middle ++ final_response ++ suffix
  # so any label we synthesize for an absent placeholder must end
  # up *next to* the value it labels (label first, then value),
  # not on the far side of it. Earlier versions appended labels
  # *after* the values, which produced ``<TRACE>\nTrace:\n...``.

  if not has_trace and not has_response:
    # No placeholders at all. Append a labeled trace + response
    # block after the user's instructions. The labels precede the
    # values so the model reads them in order.
    return (
        prompt_template + "\nTrace:\n",
        "\nResponse:\n",
        "",
    )

  if not has_trace:
    # final_response placeholder only. Honor the user's structure
    # and inject a labeled trace block right before the response,
    # so the trace label sits next to the trace.
    formatted = prompt_template.format(final_response=_RESPONSE_SENTINEL)
    before_response, _, after_response = formatted.partition(_RESPONSE_SENTINEL)
    return (
        before_response + "\nTrace:\n",
        "\n",
        after_response,
    )

  if not has_response:
    # trace_text placeholder only. Append a labeled response block
    # after the original template's tail, so the response label
    # sits next to the response value (not after it).
    formatted = prompt_template.format(trace_text=_TRACE_SENTINEL)
    prefix, _, after_trace = formatted.partition(_TRACE_SENTINEL)
    return (
        prefix,
        after_trace + "\nResponse:\n",
        "",
    )

  formatted = prompt_template.format(
      trace_text=_TRACE_SENTINEL,
      final_response=_RESPONSE_SENTINEL,
  )
  prefix, _, rest = formatted.partition(_TRACE_SENTINEL)
  middle, _, suffix = rest.partition(_RESPONSE_SENTINEL)
  return prefix, middle, suffix


def __getattr__(name: str) -> Any:
  if name in ("AI_GENERATE_JUDGE_BATCH_QUERY", "LLM_JUDGE_BATCH_QUERY"):
    warnings.warn(
        (
            f"{name} is deprecated and will be removed in a future version. "
            "Use Client.evaluate(LLMAsJudge(...)) for BigQuery judging or "
            "PerformanceEvaluator for Gemini API judging."
        ),
        DeprecationWarning,
        stacklevel=2,
    )
    if name == "AI_GENERATE_JUDGE_BATCH_QUERY":
      return _AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE
    if name == "LLM_JUDGE_BATCH_QUERY":
      return _LEGACY_LLM_JUDGE_BATCH_QUERY
  raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
