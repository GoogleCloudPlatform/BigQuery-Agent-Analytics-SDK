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

"""Short-term, long-term and reasoning memory read from BQAA traces.

``neo4j-agent-memory`` splits agent memory into three layers that the
application writes explicitly (``add_message``, ``add_preference``,
``start_trace`` / ``record_tool_call`` / ``complete_trace``). Here the ADK
``BigQueryAgentAnalyticsPlugin`` is the only writer: it already logs each
user message, model response, tool call and state change to
``agent_events``. This module reads those rows back with one
``Client.list_traces`` call and derives each layer:

* short-term: the conversation of each session, from
  ``USER_MESSAGE_RECEIVED`` rows and the text parts of ``LLM_RESPONSE`` rows;
* long-term: ADK ``user:``-scoped session state, read from ``STATE_DELTA``
  rows and kept as a version history, plus the entities the agent passed to
  its tools. Facts and entities extracted from the conversations by a
  separate job (``memory_consolidation.py`` runs ``AI.GENERATE`` over the
  same rows) can be passed in as well;
* reasoning: one trace per ADK invocation, with a step per model turn, the
  tool calls that turn made, and a derived outcome.

Every item keeps the ``session_id`` and ``span_id`` of the row it came from.
"""

from __future__ import annotations

import bisect
import dataclasses
from datetime import datetime
from datetime import timezone
import json
import math
import re
from typing import Any, Iterable, Mapping, Optional, Sequence

from bigquery_agent_analytics import Client
from bigquery_agent_analytics import Span
from bigquery_agent_analytics import Trace
from bigquery_agent_analytics import TraceFilter

ANSWERED = "answered"
ANSWERED_WITH_ERRORS = "answered_with_errors"
UNANSWERED = "unanswered"

# ADK ``State.USER_PREFIX``: keys shared by every session of one user.
USER_STATE_PREFIX = "user:"

# The plugin writes an LLM_RESPONSE as parts joined by " | ": "text: '...'",
# "call: <tool>", "resp: <tool>" or "other". Text is not escaped, so a text
# part can itself contain " | call: ..."; see response_parts().
_PART_SEPARATOR = " | "
_TEXT_PREFIX = "text: '"
# A quote can close a text part only where a separator or the end follows.
_TEXT_END = re.compile(r"'(?= \| |\Z)")
# The plugin cuts an over-long payload and appends this marker, so the last
# text part of a truncated response has no closing quote.
_TRUNCATED = "...[TRUNCATED]"
_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
# Bounds on the search for readings, so crafted text cannot stall it.
_MAX_READINGS = 256
_MAX_STEPS = 8192

# google-adk 2.11 writes these attributes only on a terminal (non-partial)
# LLM_RESPONSE; streaming fragments carry neither.
_TERMINAL_MARKERS = ("cache_type", "finish_reason")

# Long outcomes and tool arguments are shortened in get_context().
_OUTCOME_LIMIT = 400
_REUSE_LIMIT = 1500

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "for",
        "from",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "now",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "this",
        "to",
        "with",
        "you",
        "your",
    }
)


# ------------------------------------------------------------------ #
# Records                                                              #
# ------------------------------------------------------------------ #


@dataclasses.dataclass(frozen=True)
class Message:
  """One user or assistant turn of a conversation.

  An assistant message is one model call. ``complete`` is False when only
  streaming fragments of it were recorded (the stream never finished).
  """

  role: str
  content: str
  timestamp: datetime
  session_id: str
  span_id: Optional[str]
  complete: bool = True


@dataclasses.dataclass(frozen=True)
class SessionInfo:
  """A session with its time range and message count.

  ``state`` is the session-scoped state the plugin logged with the
  session's first row (``attributes.session_metadata.state``), without the
  ``user:``, ``app:`` and ``temp:`` keys.
  """

  session_id: str
  created_at: datetime
  updated_at: datetime
  message_count: int
  first_message_preview: Optional[str]
  state: Mapping[str, Any] = dataclasses.field(default_factory=dict, hash=False)


@dataclasses.dataclass(frozen=True)
class Preference:
  """One version of a ``user:`` state key.

  ``category`` is the state key without the ``user:`` prefix and
  ``preference`` its value. A version is valid from the ``STATE_DELTA``
  row that wrote it until the next write of the same key.
  """

  category: str
  preference: Any
  valid_from: datetime
  valid_until: Optional[datetime]
  session_id: str
  span_id: Optional[str]


@dataclasses.dataclass(frozen=True)
class EntityMention:
  """Where an entity appeared.

  ``source`` is ``"tool"`` for a tool call that received the entity as an
  argument (``tool_name`` and ``argument`` say which), or ``"extracted"``
  for a message it was extracted from.
  """

  tool_name: Optional[str]
  argument: Optional[str]
  session_id: str
  span_id: Optional[str]
  timestamp: datetime
  source: str = "tool"


@dataclasses.dataclass(frozen=True)
class Entity:
  """An entity the agent acted on, with every tool call that named it."""

  name: str
  entity_type: str
  mentions: tuple[EntityMention, ...]

  @property
  def sessions(self) -> tuple[str, ...]:
    return tuple(sorted({m.session_id for m in self.mentions}))

  @property
  def last_seen(self) -> datetime:
    return max(m.timestamp for m in self.mentions)


@dataclasses.dataclass(frozen=True)
class Fact:
  """A fact extracted from a message, with the row it came from.

  ``subject``, ``predicate`` and ``object`` hold the relation (for example
  "Maya Chen", "owns_category", "Jeans"), and ``statement`` the same fact
  as a sentence.
  """

  subject: str
  subject_type: str
  predicate: str
  object: str
  object_type: str
  statement: str
  session_id: str
  span_id: Optional[str]
  observed_at: datetime


@dataclasses.dataclass(frozen=True)
class ExtractedEntity:
  """An entity named in a message, as extracted from it."""

  name: str
  entity_type: str
  session_id: str
  span_id: Optional[str]
  observed_at: datetime


@dataclasses.dataclass(frozen=True)
class ToolCall:
  """A tool call: ``TOOL_STARTING`` paired with its completion or error.

  Its status follows ``row_error``: a completion whose result is a dict
  with ``"status": "error"`` (a tool that reports a failure instead of
  raising) counts as an error too.
  """

  tool_name: str
  arguments: dict[str, Any]
  result: Any
  status: str  # "success", "error", or "pending" (no completion row yet)
  duration_ms: Optional[float]
  error: Optional[str]
  session_id: str
  span_id: Optional[str]
  started_at: datetime


@dataclasses.dataclass(frozen=True)
class ModelCall:
  """One model call: its ``LLM_REQUEST`` and every response row of its span.

  A streamed call writes several ``LLM_RESPONSE`` rows on one span. The
  call is ``complete`` when a terminal response row was recorded, or (for
  producers that write no terminal marker) when a non-error row follows its
  last response row. Only a complete call's text counts as an answer.
  """

  span_id: Optional[str]
  started_at: datetime
  ended_at: datetime
  texts: tuple[str, ...]
  calls: tuple[str, ...]
  complete: bool
  failed: bool
  error: Optional[str]
  total_tokens: int
  last_index: int  # position of its last row in the invocation's rows


@dataclasses.dataclass(frozen=True)
class ReasoningStep:
  """One model turn and the tool calls it requested."""

  step_number: int
  thought: Optional[str]
  action: str
  observation: Optional[str]
  tool_calls: tuple[ToolCall, ...]


@dataclasses.dataclass(frozen=True)
class ReasoningTrace:
  """What the agent did for one task (one ADK invocation).

  The outcome is the text of the invocation's last model call, and only
  when that call completed (a terminal response row was recorded) with text
  and no tool calls. The status is derived from the logged rows, not
  declared by the application: ``answered`` means such a final answer and
  no failed row, ``answered_with_errors`` a final answer after at least one
  failed row, and ``unanswered`` no recorded final answer (still running, an
  interrupted stream, or a failure). A row fails as ``row_error`` says: an
  error row, or a tool result that reports ``{"status": "error"}``.
  ``errors`` lists their messages. ``outcome_span_id`` is the span of the
  model call that produced the answer.
  """

  trace_id: str
  session_id: str
  user_id: Optional[str]
  task: Optional[str]
  steps: tuple[ReasoningStep, ...]
  outcome: Optional[str]
  outcome_status: str
  started_at: datetime
  completed_at: Optional[datetime]
  latency_ms: float
  llm_calls: int
  total_tokens: int
  errors: tuple[str, ...]
  outcome_span_id: Optional[str] = None

  @property
  def success(self) -> bool:
    return self.outcome_status == ANSWERED

  @property
  def tool_calls(self) -> tuple[ToolCall, ...]:
    return tuple(call for step in self.steps for call in step.tool_calls)

  @property
  def metrics(self) -> dict[str, Any]:
    return {
        "latency_ms": self.latency_ms,
        "llm_calls": self.llm_calls,
        "tool_calls": len(self.tool_calls),
        "tool_errors": sum(c.status == "error" for c in self.tool_calls),
        "total_tokens": self.total_tokens,
    }


@dataclasses.dataclass(frozen=True)
class SimilarTrace:
  trace: ReasoningTrace
  similarity: float


@dataclasses.dataclass(frozen=True)
class ToolStats:
  """Per-tool usage aggregated over the loaded traces."""

  name: str
  total_calls: int
  successful_calls: int
  failed_calls: int
  success_rate: float
  avg_duration_ms: Optional[float]
  last_used_at: datetime
  last_failure: Optional[ToolCall]


# ------------------------------------------------------------------ #
# Row parsing                                                          #
# ------------------------------------------------------------------ #


def _ordered_spans(trace: Trace) -> list[Span]:
  return sorted(trace.spans, key=lambda span: span.timestamp)


def span_content(span: Optional[Span]) -> Mapping[str, Any]:
  """A row's content if it is a JSON object, else an empty mapping.

  The loader keeps a decoded JSON answer as it is, so ``content`` can be a
  boolean, number, string or list (a ``TOOL_COMPLETED`` of ``false`` or
  ``["sku-1"]``). The readers here look up keys, so any other value reads
  as having none of them.
  """
  content = span.content if span is not None else None
  return content if isinstance(content, Mapping) else {}


def _user_text(span: Span) -> Optional[str]:
  text = span_content(span).get("text_summary") or span_content(span).get(
      "text"
  )
  return text if isinstance(text, str) and text else None


def tool_result_error(result: Any) -> Optional[str]:
  """The message of a tool result that reports a failure, else None.

  A tool can return ``{"status": "error", "message": ...}`` instead of
  raising; the analyst agent's ``run_sql`` does this for bad SQL, so the
  model can fix the query and try again.
  """
  if isinstance(result, dict) and result.get("status") == "error":
    return str(result.get("message") or "the tool reported an error")
  return None


def row_error(span: Span) -> Optional[str]:
  """Why a row records a failure, or None if it does not.

  The one failure rule for tool calls, trace errors and outcomes, and the
  export's timeline. An error row (``Span.is_error``: an ``*_ERROR`` event,
  an error message or status ``ERROR``) fails with its error message, and a
  ``TOOL_COMPLETED`` row fails when its result reports an error
  (``tool_result_error``).
  """
  if span.is_error:
    return span.error_message or span.event_type
  if span.event_type == "TOOL_COMPLETED":
    return tool_result_error(span_content(span).get("result"))
  return None


def _parts_at(
    response: str,
    pos: int,
    text_ends: list[int],
    truncated: bool,
    longest_first: bool,
):
  """Yields ``(end, (kind, value))`` for each part that can start at pos.

  ``text_ends`` are the quotes that can close a text part. Quotes inside
  the text are not escaped, so each one after ``pos`` is a candidate end.
  """
  if response.startswith(_TEXT_PREFIX, pos):
    start = pos + len(_TEXT_PREFIX)
    closes = range(bisect.bisect_left(text_ends, start), len(text_ends))
    if longest_first:
      if truncated:
        yield len(response), ("text", response[start:])
      closes = reversed(closes)
    for i in closes:
      yield text_ends[i] + 1, ("text", response[start : text_ends[i]])
    if truncated and not longest_first:
      yield len(response), ("text", response[start:])
  for prefix, kind in (("call: ", "call"), ("resp: ", "resp")):
    if response.startswith(prefix, pos):
      end = response.find(_PART_SEPARATOR, pos)
      end = len(response) if end == -1 else end
      name = response[pos + len(prefix) : end]
      if _TOOL_NAME.fullmatch(name):
        yield end, (kind, name)
  if response.startswith("other", pos):
    end = pos + len("other")
    if end == len(response) or response.startswith(_PART_SEPARATOR, end):
      yield end, ("other", "")


def _readings(
    response: str, longest_first: bool = True
) -> list[list[tuple[str, str]]]:
  """Ways to read ``response`` as plugin parts joined by `` | ``.

  A depth-first search. Trying longer text parts first finds the readings
  that keep text whole before the bounds can cut the search short; trying
  shorter ones first finds the most finely split readings. A position that
  cannot reach the end is not searched twice.
  """
  text_ends = [match.start() for match in _TEXT_END.finditer(response)]
  truncated = response.endswith(_TRUNCATED)

  def parts_at(pos: int):
    return _parts_at(response, pos, text_ends, truncated, longest_first)

  readings: list[list[tuple[str, str]]] = []
  dead: set[int] = set()
  # Frames: (start, parts before it, its candidate parts, readings on entry).
  stack = [(0, [], parts_at(0), 0)]
  steps = 0
  while stack and len(readings) < _MAX_READINGS and steps < _MAX_STEPS:
    pos, parts, candidates, found = stack[-1]
    candidate = next(candidates, None)
    if candidate is None:
      stack.pop()
      if len(readings) == found:
        dead.add(pos)
      continue
    steps += 1
    end, part = candidate
    if end == len(response):
      readings.append(parts + [part])
    elif end + len(_PART_SEPARATOR) not in dead:
      start = end + len(_PART_SEPARATOR)
      stack.append((start, parts + [part], parts_at(start), len(readings)))
  return readings


def _evidence_score(
    reading: list[tuple[str, str]], executed_tools: list[str]
) -> int:
  """Calls confirmed by recorded tool calls, minus calls with no record."""
  available = list(executed_tools)
  score = 0
  for kind, value in reading:
    if kind != "call":
      continue
    if value in available:
      available.remove(value)
      score += 1
    else:
      score -= 1
  return score


def response_parts(
    response: Any, executed_tools: Optional[list[str]] = None
) -> tuple[list[str], list[str]]:
  """Reads an ``LLM_RESPONSE`` ``response`` into text parts and tool calls.

  The plugin joins ``text: '...'``, ``call: <tool>``, ``resp: <tool>`` and
  ``other`` parts with `` | `` and does not escape the text, so text that
  itself contains `` | call: x`` can be read more than one way. The
  structurally valid readings are compared. When several fit, the tools the
  model call actually ran (``executed_tools``, from the ``TOOL_STARTING``
  rows that follow it) pick the reading; without that evidence the reading
  with the fewest parts wins, keeping the text whole and inventing no call.
  A truncated response keeps the plugin's marker on its last text part. A
  response that is not in the part format at all is returned as text.
  """
  if not isinstance(response, str) or not response or response == "None":
    # "None" is the plugin's placeholder for a response without parts.
    return [], []
  readings = _readings(response)
  if not readings:
    text = response
    if text.startswith(_TEXT_PREFIX):
      text = text[len(_TEXT_PREFIX) :]
      text = text[:-1] if text.endswith("'") else text
    return ([text] if text else []), []
  if len(readings) > 1 and executed_tools is not None:
    # Evidence can favour a finely split reading that the search for
    # whole-text readings did not reach in a long response.
    readings += _readings(response, longest_first=False)
    best = max(
        readings, key=lambda r: (_evidence_score(r, executed_tools), -len(r))
    )
  else:
    best = min(readings, key=len)
  texts = [value for kind, value in best if kind == "text" and value]
  calls = [value for kind, value in best if kind == "call"]
  return texts, calls


def _usage_total(span: Span) -> int:
  usage = span_content(span).get("usage")
  if isinstance(usage, dict) and isinstance(usage.get("total"), int):
    return usage["total"]
  return 0


def _is_terminal_response(span: Span) -> bool:
  return span.event_type == "LLM_RESPONSE" and any(
      key in span.attributes for key in _TERMINAL_MARKERS
  )


def model_calls(spans: list[Span]) -> list[ModelCall]:
  """The model calls of one invocation, in the order they finished.

  ``spans`` are one invocation's rows in time order. Response rows are
  grouped by span id, so the fragments of a streamed call form one call.
  """
  groups: dict[str, list[tuple[int, Span]]] = {}
  requests: dict[str, Span] = {}
  for index, span in enumerate(spans):
    if span.event_type == "LLM_REQUEST" and span.span_id:
      requests.setdefault(span.span_id, span)
    elif span.event_type in ("LLM_RESPONSE", "LLM_ERROR"):
      groups.setdefault(span.span_id or f"row-{index}", []).append(
          (index, span)
      )
  firsts = sorted(rows[0][0] for rows in groups.values())
  calls = []
  for rows in sorted(groups.values(), key=lambda rows: rows[-1][0]):
    last = rows[-1][0]
    responses = [span for _, span in rows if span.event_type == "LLM_RESPONSE"]
    failed = any(
        span.event_type == "LLM_ERROR" or span.is_error for _, span in rows
    )
    terminal = [span for span in responses if _is_terminal_response(span)]
    following = spans[last + 1] if last + 1 < len(spans) else None
    if failed:
      complete = False
    elif terminal:
      complete = True
    else:
      complete = following is not None and not following.is_error
    # Tools it asked for: TOOL_STARTING rows before the next model call.
    upto = next((i for i in firsts if i > last), len(spans))
    executed = [
        span_content(span).get("tool") or "unknown"
        for span in spans[last + 1 : upto]
        if span.event_type == "TOOL_STARTING"
    ]
    texts: list[str] = []
    called: list[str] = []
    if complete:
      sources = terminal or responses[-1:]
      for span in sources:
        found, asked = response_parts(
            span_content(span).get("response"),
            executed if len(sources) == 1 else None,
        )
        texts += [text for text in found if text not in texts]
        called += asked
    else:
      # Fragments are deltas: join them, but do not call them an answer.
      fragments = []
      for span in responses:
        found, asked = response_parts(span_content(span).get("response"))
        fragments += found
        called += asked
      texts = ["".join(fragments)] if fragments else []
    first = rows[0][1]
    request = requests.get(first.span_id) if first.span_id else None
    started = (
        request.timestamp
        if request is not None and request.timestamp <= first.timestamp
        else first.timestamp
    )
    calls.append(
        ModelCall(
            span_id=rows[-1][1].span_id,
            started_at=started,
            ended_at=rows[-1][1].timestamp,
            texts=tuple(texts),
            calls=tuple(called),
            complete=complete,
            failed=failed,
            error=next(
                (span.error_message for _, span in rows if span.error_message),
                None,
            ),
            # Streamed usage is cumulative, so take the largest, not the sum.
            total_tokens=max((_usage_total(s) for s in responses), default=0),
            last_index=last,
        )
    )
  return calls


def _compact(value: Any, limit: int = 120) -> str:
  text = (
      value
      if isinstance(value, str)
      else json.dumps(value, ensure_ascii=False, default=str)
  )
  return text if len(text) <= limit else text[: limit - 3] + "..."


def _conversation(trace: Trace) -> list[Message]:
  messages = []
  for spans in spans_by_invocation(trace).values():
    for span in spans:
      if span.event_type == "USER_MESSAGE_RECEIVED":
        text = _user_text(span)
        if text:
          messages.append(
              Message(
                  "user", text, span.timestamp, trace.session_id, span.span_id
              )
          )
    for call in model_calls(spans):
      if call.texts:
        messages.append(
            Message(
                "assistant",
                " ".join(call.texts),
                call.ended_at,
                trace.session_id,
                call.span_id,
                complete=call.complete,
            )
        )
  messages.sort(key=lambda message: message.timestamp)
  return messages


def _session_trace(traces: list[Trace], session_id: str) -> Trace:
  matches = [t for t in traces if t.session_id == session_id]
  if not matches:
    raise KeyError(f"unknown session {session_id}")
  if len(matches) > 1:
    raise ValueError(
        f"session {session_id} maps to {len(matches)} traces (different root"
        " agents or evaluation scopes); load memory with a narrower filter."
    )
  return matches[0]


def _call_args(content: Mapping[str, Any]) -> dict[str, Any]:
  """A tool row's ``args`` if they are a JSON object, else none."""
  args = content.get("args")
  return dict(args) if isinstance(args, Mapping) else {}


_Key = tuple[Optional[str], Optional[str], Optional[str]]


def _tool_key(span: Span) -> _Key:
  """Tool rows pair by span id and tool name; either can be missing.

  A row without a span id also keys on its agent, so two agents calling
  one tool never close each other's calls.
  """
  tool = span_content(span).get("tool")
  span_id = span.span_id or None
  return (
      span_id,
      tool if isinstance(tool, str) and tool else None,
      None if span_id else getattr(span, "agent", None),
  )


def _same_args(args: Any, start: Span) -> bool:
  """Whether an end row's ``args`` object repeats a start's arguments.

  Compared as JSON, so ``1`` and ``True`` are different values.
  """
  if not isinstance(args, Mapping):
    return False
  started = _call_args(span_content(start))
  return json.dumps(dict(args), sort_keys=True, default=str) == json.dumps(
      started, sort_keys=True, default=str
  )


def _micros(at: datetime) -> int:
  """A timestamp in whole microseconds, so equal times compare equal."""
  return round(at.timestamp() * 1_000_000)


def _began(span: Span) -> Optional[int]:
  """When an end row's call began (microseconds), from its ``latency_ms``.

  ``None`` when the row logs no latency, or one that is NaN, infinite,
  negative or too large to convert.
  """
  latency = getattr(span, "latency_ms", None)
  ended = getattr(span, "timestamp", None)
  if (
      not isinstance(latency, (int, float))
      or isinstance(latency, bool)
      or ended is None
      or not 0 <= latency < math.inf
  ):
    return None
  try:
    micros = latency * 1000.0
  except OverflowError:
    return None
  if not math.isfinite(micros):
    return None
  return _micros(ended) - round(micros)


# Above this many overlapping calls of one tool, pairing skips the argument
# solver and only keeps argument matches that are the only one of their row.
_SOLVER_LIMIT = 12
# latency_ms is logged in whole milliseconds, so the start time it implies
# can land up to 1 ms after the real one (microseconds, with some slack).
_LATENCY_WINDOW = (-100, 1250)
_MODEL_EVENTS = ("LLM_REQUEST", "LLM_RESPONSE", "LLM_ERROR")


@dataclasses.dataclass
class _OpenGroup:
  """Overlapping calls under one tool key that are not paired yet."""

  agent: Optional[str]
  starts: list[int] = dataclasses.field(default_factory=list)
  ends: list[int] = dataclasses.field(default_factory=list)


def _best_assignment(weight: list[list[int]]) -> list[Optional[int]]:
  """Column for each row that maximizes the total weight (Hungarian method).

  ``weight`` has one row per end row and one column per start row, with no
  more rows than columns; every row gets a distinct column.
  """
  rows, cols = len(weight), len(weight[0]) if weight else 0
  if rows > cols:
    raise ValueError(f"{rows} end rows for {cols} start rows")
  top = max((w for line in weight for w in line), default=0)
  cost = [[top - w for w in line] for line in weight]
  # e-maxx's O(rows^2 * cols) form, 1-based, column 0 as the free slot.
  u, v = [0] * (rows + 1), [0] * (cols + 1)
  owner, way = [0] * (cols + 1), [0] * (cols + 1)
  for row in range(1, rows + 1):
    owner[0], col0 = row, 0
    low, used = [float("inf")] * (cols + 1), [False] * (cols + 1)
    while owner[col0]:
      used[col0] = True
      r, delta, col1 = owner[col0], float("inf"), 0
      for col in range(1, cols + 1):
        if not used[col]:
          gap = cost[r - 1][col - 1] - u[r] - v[col]
          if gap < low[col]:
            low[col], way[col] = gap, col0
          if low[col] < delta:
            delta, col1 = low[col], col
      for col in range(cols + 1):
        if used[col]:
          u[owner[col]] += delta
          v[col] -= delta
        else:
          low[col] -= delta
      col0 = col1
    while col0:
      col1 = way[col0]
      owner[col0] = owner[col1]
      col0 = col1
  chosen: list[Optional[int]] = [None] * rows
  for col in range(1, cols + 1):
    if owner[col]:
      chosen[owner[col] - 1] = col - 1
  return chosen


def pair_tool_rows(spans: Sequence[Span]) -> dict[int, Optional[int]]:
  """Which ``TOOL_STARTING`` row each tool end row closes.

  Returns end row index -> start row index, or ``None`` for an end row with
  no open call; starts that no end row closes are still pending.

  Rows pair under a key of span id and tool name, plus the agent when the
  row has no span id. Rows of different tools on one span id never pair
  with each other; an end row or a start with no tool name pairs by span
  id alone. A start logged at the same instant as an end row counts as
  before it, since BigQuery's ordering can put the end row first on a tie.

  Calls under one key that run one after another pair as they arrive.
  Only calls that overlap form a group, which is paired once all of them
  have ended, or when the same agent's next model call begins (every
  result of a turn comes before the next model call), or when the rows run
  out. Within a group:

  - an end row only closes a call that started before it;
  - pair as many calls as possible;
  - then let as many end rows carrying an ``args`` object (a
    ``TOOL_ERROR`` does, even ``{}``) as possible close a call with the
    same arguments;
  - then let as many end rows logging ``latency_ms`` as possible close a
    start it fits; each row takes the earliest start (or, for an argument
    match, the one its ``latency_ms`` fits) that still allows the goals
    above. Above 12 overlapping calls, only argument matches that are the
    only one for their row count, and latency fits are taken greedily by
    implied start time;
  - then the other end rows, in order, close the earliest start left that
    fits their ``latency_ms`` (the nearest if none fits), or without it the
    earliest start left.

  ``latency_ms`` is logged in whole milliseconds, so a start fits when the
  time it implies is within about 1 ms after the start's timestamp.

  A call whose end row was never logged stays pending at its turn's end
  and only takes a later end row that finds no open call of its own, so
  later calls pair as they would without it. Inside one turn, without
  ``latency_ms``, a missing end row can't be told apart from a call still
  running: the end rows close the earliest starts and the last call is
  left pending.
  """
  pairs: dict[int, Optional[int]] = {}
  # Row -> its position in pairing order (a tied start moves up).
  order: dict[int, int] = {}
  groups: dict[_Key, _OpenGroup] = {}
  # Starts left unpaired when their group closed, per key.
  left: dict[_Key, list[int]] = {}

  def register(index: int) -> None:
    order[index] = len(order)
    span = spans[index]
    groups.setdefault(
        _tool_key(span), _OpenGroup(getattr(span, "agent", None))
    ).starts.append(index)

  def is_open(group: _OpenGroup) -> bool:
    return len(group.starts) > len(group.ends)

  def fitting(end: int, starts: list[int]) -> Optional[list[int]]:
    """The starts the end row's ``latency_ms`` fits, earliest first.

    ``None`` when the row logs no usable latency.
    """
    began = _began(spans[end])
    stamps = [getattr(spans[s], "timestamp", None) for s in starts]
    if began is None or None in stamps:
      return None
    low, high = _LATENCY_WINDOW
    return [
        s for s, at in zip(starts, stamps) if low <= began - _micros(at) <= high
    ]

  def preferred(end: int, starts: list[int]) -> list[int]:
    """``starts`` in the order the end row's ``latency_ms`` ranks them."""
    fits = fitting(end, starts)
    if fits is None:
      return starts
    began = _began(spans[end])
    rest = sorted(
        (s for s in starts if s not in fits),
        key=lambda s: abs(_micros(spans[s].timestamp) - began),
    )
    return fits + rest

  def settle(starts: list[int], ends: list[int]) -> None:
    rows = sorted(starts + ends, key=order.__getitem__)
    is_start = set(starts)
    fixed: dict[int, int] = {}  # end row -> start

    def most_pairs(extra: dict[int, int]) -> int:
      """Pairs reachable with ``fixed`` and ``extra`` kept.

      Every start before an end row can take it, so the other end rows
      pair greedily in order.
      """
      chosen = {**fixed, **extra}
      taken = set(chosen.values())
      free, count = 0, len(chosen)
      for row in rows:
        if row in is_start:
          free += row not in taken
        elif row not in chosen and free:
          free -= 1
          count += 1
      return count

    def best(extra: dict[int, int]) -> int:
      # Tiers: one more pair outweighs every argument match, and one more
      # argument match outweighs every latency fit the group can have.
      arg_weight = len(ends) + 1
      pair_weight = arg_weight * arg_weight

      def edge(end: int, start: int) -> int:
        if order[start] > order[end]:
          return 0
        args = span_content(spans[end]).get("args")
        return (
            pair_weight
            + arg_weight * _same_args(args, spans[start])
            + bool(fitting(end, [start]))
        )

      chosen = {**fixed, **extra}
      rest_starts = [s for s in starts if s not in chosen.values()]
      weight = [
          [edge(end, start) for start in rest_starts]
          for end in ends
          if end not in chosen
      ]
      score = sum(edge(end, start) for end, start in chosen.items())
      for j, i in enumerate(_best_assignment(weight)):
        if i is not None:
          score += weight[j][i]
      return score

    def earlier(end: int) -> list[int]:
      taken = set(fixed.values())
      return [s for s in starts if order[s] < order[end] and s not in taken]

    def reserve(choices: dict[int, int], target: int) -> None:
      """Keep ``choices`` (end row -> start) that keep ``target`` pairs."""
      if most_pairs(choices) == target:
        fixed.update(choices)
        return
      for end, start in choices.items():
        if most_pairs({end: start}) == target:
          fixed[end] = start

    def unique(pick) -> dict[int, int]:
      """End rows that ``pick`` gives exactly one free start, first wins."""
      choices: dict[int, int] = {}
      taken = set(fixed.values())
      for end in ends:
        if end in fixed:
          continue
        found = pick(end, [s for s in earlier(end) if s not in taken])
        if found is not None and len(found) == 1:
          choices[end] = found[0]
          taken.add(found[0])
      return choices

    def same_args(end: int, free: list[int]) -> Optional[list[int]]:
      args = span_content(spans[end]).get("args")
      if not isinstance(args, Mapping):
        return None
      return [s for s in free if _same_args(args, spans[s])]

    # End rows with a usable latency_ms, by the start time each implies
    # (whole microseconds, so equal times tie and keep the rows' order).
    timed = sorted(
        (e for e in ends if _began(spans[e]) is not None),
        key=lambda e: _began(spans[e]),
    )
    target = most_pairs({})
    if len(starts) <= _SOLVER_LIMIT:
      top = best({})
      for end in ends:
        matches = same_args(end, earlier(end)) or []
        start = next(
            (s for s in preferred(end, matches) if best({end: s}) == top),
            None,
        )
        if start is not None:
          fixed[end] = start
      # Then each takes the earliest start its latency fits that keeps the
      # most pairs, argument matches and latency fits.
      for end in timed:
        if end not in fixed:
          fits = fitting(end, earlier(end)) or []
          start = next((s for s in fits if best({end: s}) == top), None)
          if start is not None:
            fixed[end] = start
    else:
      reserve(unique(same_args), target)
      # Each takes the earliest free start in its window: the most rows get
      # a start, and implied start times keep the order of the starts
      # (rounding can only blur that order by 1 ms).
      taken, claims = set(fixed.values()), {}
      for end in timed:
        if end not in fixed:
          fits = fitting(end, [s for s in earlier(end) if s not in taken])
          if fits:
            claims[end] = fits[0]
            taken.add(fits[0])
      reserve(claims, target)
    for end in ends:
      if end not in fixed:
        start = (preferred(end, earlier(end)) or [None])[0]
        if start is not None:
          fixed[end] = start
      pairs[end] = fixed.get(end)

  def close(key: _Key) -> None:
    group = groups.pop(key)
    settle(group.starts, group.ends)
    closed = {pairs[end] for end in group.ends}
    left.setdefault(key, []).extend(s for s in group.starts if s not in closed)

  def shares_span(key: _Key, other: _Key) -> bool:
    """Rows that may pair though their keys differ.

    Same span id and one of the two rows names no tool, or no span id,
    the same tool and one of the two rows names no agent.
    """
    if key[0] is not None:
      return other[0] == key[0] and (key[1] is None or other[1] is None)
    return (
        other[0] is None
        and other[1] == key[1]
        and (key[2] is None or other[2] is None)
    )

  for index, span in enumerate(spans):
    if span.event_type in _MODEL_EVENTS:
      agent = getattr(span, "agent", None)
      for key in [k for k, g in groups.items() if g.agent == agent]:
        close(key)
    elif span.event_type == "TOOL_STARTING":
      if index not in order:
        register(index)
    elif span.event_type in ("TOOL_COMPLETED", "TOOL_ERROR"):
      key = _tool_key(span)
      stamp = getattr(span, "timestamp", None)
      later = index + 1
      while (
          stamp is not None
          and later < len(spans)
          and getattr(spans[later], "timestamp", None) == stamp
      ):
        tied = spans[later]
        # Stop at the agent's next model call; a row without an agent
        # could be any agent's.
        if tied.event_type in _MODEL_EVENTS:
          tied_agent = getattr(tied, "agent", None)
          span_agent = getattr(span, "agent", None)
          if None in (tied_agent, span_agent) or tied_agent == span_agent:
            break
        tied_key = _tool_key(tied)
        if (
            tied.event_type == "TOOL_STARTING"
            and later not in order
            and (tied_key == key or shares_span(key, tied_key))
        ):
          register(later)
        later += 1
      order[index] = len(order)
      target = key if key in groups and is_open(groups[key]) else None
      if target is None:
        target = next(
            (
                k
                for k, g in groups.items()
                if shares_span(key, k) and is_open(g)
            ),
            None,
        )
      if target is not None:
        group = groups[target]
        group.ends.append(index)
        if not is_open(group):
          close(target)
        continue
      # No open call: a start its group left unpaired, if any.
      pool = key if left.get(key) else None
      if pool is None:
        pool = next(
            (k for k, starts in left.items() if starts and shares_span(key, k)),
            None,
        )
      if pool is None:
        pairs[index] = None
        continue
      args = span_content(span).get("args")
      starts = left[pool]
      matches = [s for s in starts if _same_args(args, spans[s])]
      start = preferred(index, matches or starts)[0]
      starts.remove(start)
      pairs[index] = start
  for key in list(groups):
    close(key)
  return pairs


def _tool_call(session_id: str, start: Optional[Span], end: Span) -> ToolCall:
  start_content = span_content(start)
  end_content = span_content(end)
  tool = end_content.get("tool") or start_content.get("tool") or "unknown"
  arguments = _call_args(start_content) or _call_args(end_content)
  error = row_error(end)
  # An error row has no result; a result that reports an error is kept.
  result = None if end.is_error else end_content.get("result")
  return ToolCall(
      tool_name=tool,
      arguments=arguments,
      result=result,
      status="error" if error is not None else "success",
      duration_ms=end.latency_ms,
      error=error,
      session_id=session_id,
      span_id=end.span_id or (start.span_id if start is not None else None),
      started_at=start.timestamp if start is not None else end.timestamp,
  )


def _pending_call(session_id: str, start: Span) -> ToolCall:
  return ToolCall(
      tool_name=span_content(start).get("tool") or "unknown",
      arguments=_call_args(span_content(start)),
      result=None,
      status="pending",
      duration_ms=None,
      error=None,
      session_id=session_id,
      span_id=start.span_id,
      started_at=start.timestamp,
  )


def _observation(calls: list[ToolCall]) -> Optional[str]:
  parts = []
  for call in calls:
    if call.status == "error":
      parts.append(f"{call.tool_name} -> error: {call.error}")
    elif call.status == "pending":
      parts.append(f"{call.tool_name} -> pending")
    else:
      parts.append(f"{call.tool_name} -> {_compact(call.result)}")
  return "; ".join(parts) or None


@dataclasses.dataclass
class _StepDraft:
  thought: Optional[str]
  action: str
  calls: list[ToolCall] = dataclasses.field(default_factory=list)


def _reasoning_trace(
    trace: Trace, trace_id: str, spans: list[Span]
) -> ReasoningTrace:
  model = model_calls(spans)
  by_last_row = {call.last_index: call for call in model}
  final = model[-1] if model else None
  outcome = None
  if final is not None and final.complete and final.texts and not final.calls:
    outcome = " ".join(final.texts)

  task = None
  drafts: list[_StepDraft] = []
  pairs = pair_tool_rows(spans)
  # A start tied with an earlier end row is closed when it is reached.
  late = {s: e for e, s in pairs.items() if s is not None and s > e}
  # TOOL_STARTING row -> (step index, call index) of its pending call.
  slots: dict[int, tuple[int, int]] = {}
  for index, span in enumerate(spans):
    if span.event_type == "USER_MESSAGE_RECEIVED" and task is None:
      task = _user_text(span)
    elif index in by_last_row:
      call = by_last_row[index]
      if call is final and outcome is not None:
        continue
      if call.failed:
        action = "model call failed"
      elif call.calls:
        action = "call: " + ", ".join(call.calls)
      else:
        action = "respond" if call.complete else "respond (incomplete)"
      drafts.append(_StepDraft(" ".join(call.texts) or None, action))
    elif span.event_type == "TOOL_STARTING":
      if not drafts:
        tool = span_content(span).get("tool") or "unknown"
        drafts.append(_StepDraft(None, f"call: {tool}"))
      slots[index] = (len(drafts) - 1, len(drafts[-1].calls))
      drafts[-1].calls.append(
          _tool_call(trace.session_id, span, spans[late[index]])
          if index in late
          else _pending_call(trace.session_id, span)
      )
    elif span.event_type in ("TOOL_COMPLETED", "TOOL_ERROR"):
      start = pairs[index]
      if start is not None and start > index:
        continue
      if start is not None:
        step_index, call_index = slots[start]
        drafts[step_index].calls[call_index] = _tool_call(
            trace.session_id, spans[start], span
        )
      else:
        call = _tool_call(trace.session_id, None, span)
        if not drafts:
          drafts.append(_StepDraft(None, f"call: {call.tool_name}"))
        drafts[-1].calls.append(call)

  steps = tuple(
      ReasoningStep(
          step_number=i,
          thought=draft.thought,
          action=draft.action,
          observation=_observation(draft.calls),
          tool_calls=tuple(draft.calls),
      )
      for i, draft in enumerate(drafts, start=1)
  )
  errors = tuple(e for e in map(row_error, spans) if e is not None)
  if outcome is None:
    status = UNANSWERED
  elif errors:
    status = ANSWERED_WITH_ERRORS
  else:
    status = ANSWERED
  completed = [s for s in spans if s.event_type == "INVOCATION_COMPLETED"]
  return ReasoningTrace(
      trace_id=trace_id,
      session_id=trace.session_id,
      user_id=trace.user_id,
      task=task,
      steps=steps,
      outcome=outcome,
      outcome_status=status,
      started_at=spans[0].timestamp,
      completed_at=completed[-1].timestamp if completed else None,
      latency_ms=(spans[-1].timestamp - spans[0].timestamp).total_seconds()
      * 1000,
      llm_calls=len(model),
      total_tokens=sum(call.total_tokens for call in model),
      errors=errors,
      outcome_span_id=final.span_id if outcome is not None else None,
  )


def spans_by_invocation(trace: Trace) -> dict[str, list[Span]]:
  """A session's spans grouped by ADK invocation, in time order."""
  groups: dict[str, list[Span]] = {}
  for span in _ordered_spans(trace):
    groups.setdefault(span.invocation_id or trace.session_id, []).append(span)
  return groups


def _invocation_traces(trace: Trace) -> list[ReasoningTrace]:
  return [
      _reasoning_trace(trace, trace_id, spans)
      for trace_id, spans in spans_by_invocation(trace).items()
  ]


def _tokens(text: Optional[str]) -> frozenset[str]:
  words = set()
  for word in re.findall(r"[a-z0-9]+", (text or "").lower()):
    if len(word) < 2 or word in _STOP_WORDS:
      continue
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
      word = word[:-1]
    words.add(word)
  return frozenset(words)


def lexical_similarity(a: Optional[str], b: Optional[str]) -> float:
  """Jaccard overlap of the two texts' content words (no embeddings)."""
  left, right = _tokens(a), _tokens(b)
  if not left or not right:
    return 0.0
  return len(left & right) / len(left | right)


def _session_state(spans: list[Span]) -> dict[str, Any]:
  """Session-scoped state from the first row that logged session metadata."""
  for span in spans:
    metadata = span.attributes.get("session_metadata")
    state = metadata.get("state") if isinstance(metadata, dict) else None
    if isinstance(state, dict):
      return {
          key: value
          for key, value in state.items()
          if not key.startswith((USER_STATE_PREFIX, "app:", "temp:"))
      }
  return {}


def _entity_key(name: str, entity_type: str) -> tuple[str, str]:
  return (" ".join(name.split()).casefold(), entity_type.strip().upper())


def _utc(value: datetime) -> str:
  return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _preview(text: Optional[str], limit: int = 80) -> Optional[str]:
  if text is None or len(text) <= limit:
    return text
  return text[: limit - 3] + "..."


# ------------------------------------------------------------------ #
# Memory layers                                                        #
# ------------------------------------------------------------------ #


class ShortTermMemory:
  """Conversations, one per session."""

  def __init__(self, traces: list[Trace]) -> None:
    self._traces = traces

  def get_conversation(self, session_id: str) -> list[Message]:
    return _conversation(_session_trace(self._traces, session_id))

  def list_sessions(self) -> list[SessionInfo]:
    """Sessions, most recently active first."""
    sessions = []
    for trace in self._traces:
      spans = _ordered_spans(trace)
      if not spans:
        continue
      messages = _conversation(trace)
      first = next((m.content for m in messages if m.role == "user"), None)
      sessions.append(
          SessionInfo(
              session_id=trace.session_id,
              created_at=spans[0].timestamp,
              updated_at=spans[-1].timestamp,
              message_count=len(messages),
              first_message_preview=_preview(first),
              state=_session_state(spans),
          )
      )
    sessions.sort(key=lambda s: s.updated_at, reverse=True)
    return sessions


class LongTermMemory:
  """User-scoped state with history, entities, and extracted facts."""

  def __init__(
      self,
      traces: list[Trace],
      entity_args: Mapping[str, str],
      facts: Iterable[Fact] = (),
      extracted_entities: Iterable[ExtractedEntity] = (),
  ) -> None:
    self._traces = traces
    self._entity_args = dict(entity_args)
    self._facts = sorted(facts, key=lambda f: f.observed_at)
    self._extracted = list(extracted_entities)

  def get_facts(self) -> list[Fact]:
    """Extracted facts, oldest first."""
    return list(self._facts)

  def get_preference_history(self) -> list[Preference]:
    """Every version of every ``user:`` key, oldest first."""
    writes = []
    for trace in self._traces:
      for span in trace.spans:
        if span.event_type != "STATE_DELTA":
          continue
        delta = span.attributes.get("state_delta")
        if not isinstance(delta, dict):
          continue
        for key, value in delta.items():
          if isinstance(key, str) and key.startswith(USER_STATE_PREFIX):
            category = key[len(USER_STATE_PREFIX) :]
            writes.append(
                (
                    span.timestamp,
                    category,
                    value,
                    trace.session_id,
                    span.span_id,
                )
            )
    writes.sort(key=lambda write: (write[0], write[1]))
    history: list[Preference] = []
    latest: dict[str, int] = {}
    for timestamp, category, value, session_id, span_id in writes:
      if category in latest:
        index = latest[category]
        history[index] = dataclasses.replace(
            history[index], valid_until=timestamp
        )
      latest[category] = len(history)
      history.append(
          Preference(category, value, timestamp, None, session_id, span_id)
      )
    return history

  def get_preferences(
      self, as_of: Optional[datetime] = None
  ) -> dict[str, Preference]:
    """The version of each key valid at ``as_of`` (default: the latest)."""
    current = {}
    for pref in self.get_preference_history():
      if as_of is None:
        valid = pref.valid_until is None
      else:
        valid = pref.valid_from <= as_of and (
            pref.valid_until is None or as_of < pref.valid_until
        )
      if valid and pref.preference is not None:
        current[pref.category] = pref
    return current

  def get_entities(self) -> list[Entity]:
    """Entities from tool arguments and extraction, most mentioned first.

    The application declares which tool arguments hold entities and their
    type, e.g. ``{"city": "LOCATION"}``; only string values are used.
    Extracted entities are added with ``source="extracted"``. Names that
    differ only in case or spacing are one entity, shown as first seen.
    """
    mentions: dict[tuple[str, str], list[EntityMention]] = {}
    names: dict[tuple[str, str], tuple[str, str]] = {}
    for trace in self._traces:
      for span in _ordered_spans(trace):
        if span.event_type != "TOOL_STARTING":
          continue
        args = span_content(span).get("args")
        if not isinstance(args, dict):
          continue
        for argument, entity_type in self._entity_args.items():
          value = args.get(argument)
          if isinstance(value, str) and value.strip():
            key = _entity_key(value, entity_type)
            names.setdefault(key, (value.strip(), entity_type))
            mentions.setdefault(key, []).append(
                EntityMention(
                    tool_name=span_content(span).get("tool") or "unknown",
                    argument=argument,
                    session_id=trace.session_id,
                    span_id=span.span_id,
                    timestamp=span.timestamp,
                )
            )
    for item in sorted(self._extracted, key=lambda e: e.observed_at):
      if not item.name.strip():
        continue
      key = _entity_key(item.name, item.entity_type)
      names.setdefault(key, (item.name.strip(), item.entity_type.strip()))
      mentions.setdefault(key, []).append(
          EntityMention(
              tool_name=None,
              argument=None,
              session_id=item.session_id,
              span_id=item.span_id,
              timestamp=item.observed_at,
              source="extracted",
          )
      )
    entities = [
        Entity(*names[key], tuple(sorted(found, key=lambda m: m.timestamp)))
        for key, found in mentions.items()
    ]
    entities.sort(key=lambda e: e.name)
    entities.sort(key=lambda e: e.last_seen, reverse=True)
    entities.sort(key=lambda e: len(e.mentions), reverse=True)
    return entities


class ReasoningMemory:
  """One reasoning trace per ADK invocation."""

  def __init__(self, traces: list[Trace]) -> None:
    self._traces = traces
    self._all = [rt for trace in traces for rt in _invocation_traces(trace)]

  def get_session_traces(self, session_id: str) -> list[ReasoningTrace]:
    """The traces of one session, oldest first."""
    return _invocation_traces(_session_trace(self._traces, session_id))

  def get_trace_with_steps(self, trace_id: str) -> ReasoningTrace:
    matches = [rt for rt in self._all if rt.trace_id == trace_id]
    if not matches:
      raise KeyError(f"unknown trace {trace_id}")
    if len(matches) > 1:
      raise ValueError(f"trace {trace_id} appears in {len(matches)} sessions")
    return matches[0]

  def list_traces(
      self,
      *,
      success_only: Optional[bool] = None,
      since: Optional[datetime] = None,
      until: Optional[datetime] = None,
  ) -> list[ReasoningTrace]:
    """Traces started in ``[since, until]``, newest first.

    ``success_only=True`` keeps ``answered`` traces, ``False`` keeps the
    rest, and ``None`` keeps all. The outcome is derived after the fetch:
    ``TraceFilter(has_error=False)`` does not exclude sessions with error
    rows (it only requires one non-error row).
    """
    traces = [
        rt
        for rt in self._all
        if (success_only is None or rt.success == success_only)
        and (since is None or rt.started_at >= since)
        and (until is None or rt.started_at <= until)
    ]
    traces.sort(key=lambda rt: rt.started_at, reverse=True)
    return traces

  def get_similar_traces(
      self,
      task: str,
      *,
      limit: int = 3,
      success_only: bool = True,
      threshold: float = 0.2,
      exclude_session_id: Optional[str] = None,
      scores: Optional[Mapping[str, float]] = None,
  ) -> list[SimilarTrace]:
    """Past traces similar to ``task``, best first.

    By default similarity is the word overlap of the two tasks. Pass
    ``scores`` (trace id to similarity, for example from an embedding
    search) to rank by those instead; traces without a score are skipped.
    """
    scored = []
    for rt in self.list_traces(success_only=True if success_only else None):
      if exclude_session_id is not None and rt.session_id == exclude_session_id:
        continue
      if scores is None:
        score = lexical_similarity(task, rt.task)
      elif rt.trace_id in scores:
        score = scores[rt.trace_id]
      else:
        continue
      if score >= threshold:
        scored.append(SimilarTrace(rt, score))
    scored.sort(key=lambda s: s.similarity, reverse=True)
    return scored[:limit]

  def get_tool_stats(self, tool_name: Optional[str] = None) -> list[ToolStats]:
    """Per-tool call counts, success rate and latency, most used first."""
    calls: dict[str, list[ToolCall]] = {}
    for rt in self._all:
      for call in rt.tool_calls:
        if tool_name is None or call.tool_name == tool_name:
          calls.setdefault(call.tool_name, []).append(call)
    stats = []
    for name, found in calls.items():
      durations = [c.duration_ms for c in found if c.duration_ms is not None]
      failures = [c for c in found if c.status == "error"]
      successes = sum(c.status == "success" for c in found)
      stats.append(
          ToolStats(
              name=name,
              total_calls=len(found),
              successful_calls=successes,
              failed_calls=len(failures),
              success_rate=successes / len(found),
              avg_duration_ms=(
                  sum(durations) / len(durations) if durations else None
              ),
              last_used_at=max(c.started_at for c in found),
              last_failure=(
                  max(failures, key=lambda c: c.started_at)
                  if failures
                  else None
              ),
          )
      )
    stats.sort(key=lambda s: s.name)
    stats.sort(key=lambda s: s.total_calls, reverse=True)
    return stats


class UserMemory:
  """All three memory layers for one user."""

  def __init__(
      self,
      user_id: str,
      traces: list[Trace],
      *,
      entity_args: Optional[Mapping[str, str]] = None,
      facts: Iterable[Fact] = (),
      extracted_entities: Iterable[ExtractedEntity] = (),
  ) -> None:
    self.user_id = user_id
    self.traces = list(traces)
    self.short_term = ShortTermMemory(self.traces)
    self.long_term = LongTermMemory(
        self.traces, entity_args or {}, facts, extracted_entities
    )
    self.reasoning = ReasoningMemory(self.traces)

  def get_context(
      self,
      query: str,
      *,
      session_id: str,
      max_items: int = 5,
      scores: Optional[Mapping[str, float]] = None,
      threshold: Optional[float] = None,
      reuse_tools: Iterable[str] = (),
  ) -> str:
    """A prompt-ready block combining the three layers.

    Every line ends with ``[session/span]`` source references (several for
    an entity, the newest ``max_items`` of them) so each fact in the model's
    context can be traced back to the rows it came from. ``scores`` and
    ``threshold`` go to ``get_similar_traces``. For tools named in
    ``reuse_tools``, a similar past task also shows its last successful
    call of such a tool, with the arguments (the SQL that answered, say),
    so the model can adapt it instead of starting over.
    """
    lines = [f"# Memory for user {self.user_id}", ""]

    lines.append(f"## Short-term: current conversation (session {session_id})")
    try:
      conversation = self.short_term.get_conversation(session_id)
    except KeyError:
      conversation = []
    lines += [
        f"- {m.role}{'' if m.complete else ' (incomplete)'}: {m.content}"
        f" [{m.session_id}/{m.span_id}]"
        for m in conversation[-max_items:]
    ] or ["- (none)"]

    lines += ["", "## Long-term: user preferences (ADK user: state)"]
    history = self.long_term.get_preference_history()
    current = self.long_term.get_preferences()
    entries = []
    for category in sorted(current)[:max_items]:
      pref = current[category]
      replaced = [
          h.preference
          for h in history
          if h.category == category and h.valid_until == pref.valid_from
      ]
      note = f"; replaced {replaced[-1]}" if replaced else ""
      entries.append(
          f"- {category} = {pref.preference} (since"
          f" {_utc(pref.valid_from)}{note}) [{pref.session_id}/{pref.span_id}]"
      )
    lines += entries or ["- (none)"]

    facts = self.long_term.get_facts()
    if facts:
      # One line per distinct relation, from its newest source.
      newest: dict[tuple[str, str, str], Fact] = {}
      for fact in facts:
        relation = (fact.subject, fact.predicate, fact.object)
        newest[tuple(part.casefold() for part in relation)] = fact
      shown_facts = sorted(newest.values(), key=lambda f: f.observed_at)
      lines += ["", "## Long-term: facts from earlier conversations"]
      lines += [
          f"- {f.statement or f'{f.subject} {f.predicate} {f.object}'}"
          f" [{f.session_id}/{f.span_id}]"
          for f in shown_facts[-2 * max_items :]
      ]

    entities = self.long_term.get_entities()
    from_tools = all(m.source == "tool" for e in entities for m in e.mentions)
    lines.append("")
    lines.append(
        "## Long-term: entities the agent acted on"
        if from_tools
        else "## Long-term: entities from conversations and tool calls"
    )
    entries = []
    for entity in entities[:max_items]:
      shown = entity.mentions[-max_items:]
      older = len(entity.mentions) - len(shown)
      sources = [f"{m.session_id}/{m.span_id}" for m in shown]
      if older:
        sources.insert(0, f"+{older} earlier")
      count = len(entity.mentions)
      if all(m.source == "tool" for m in entity.mentions):
        noun = f"tool call{'s' if count != 1 else ''}"
      else:
        noun = f"mention{'s' if count != 1 else ''}"
      entries.append(
          f"- {entity.name} ({entity.entity_type}): {count} {noun}"
          f" [{', '.join(sources)}]"
      )
    lines += entries or ["- (none)"]

    lines += ["", "## Reasoning: similar past tasks that succeeded"]
    similar = self.reasoning.get_similar_traces(
        query,
        limit=max_items,
        exclude_session_id=session_id,
        scores=scores,
        **({} if threshold is None else {"threshold": threshold}),
    )
    reuse = frozenset(reuse_tools)
    entries = []
    for match in similar:
      rt = match.trace
      tools = ", ".join(dict.fromkeys(c.tool_name for c in rt.tool_calls))
      entries.append(
          f'- {match.similarity:.2f} trace {rt.trace_id}: "{rt.task}" ->'
          f' {tools or "no tools"} -> "{_preview(rt.outcome, _OUTCOME_LIMIT)}"'
          f" [{rt.session_id}/{rt.outcome_span_id}]"
      )
      call = next(
          (
              c
              for c in reversed(rt.tool_calls)
              if c.tool_name in reuse and c.status == "success"
          ),
          None,
      )
      if call is not None:
        args = json.dumps(call.arguments, ensure_ascii=False, sort_keys=True)
        entries.append(
            f"  reuse: {call.tool_name}({_preview(args, _REUSE_LIMIT)})"
            f" [{call.session_id}/{call.span_id}]"
        )
    lines += entries or ["- (none)"]

    lines += ["", "## Reasoning: tools that failed before"]
    failing = [
        s for s in self.reasoning.get_tool_stats() if s.last_failure is not None
    ]
    lines += [
        f"- {s.name} failed {s.failed_calls} of {s.total_calls} calls; last"
        f" error: {s.last_failure.error}"
        f" [{s.last_failure.session_id}/{s.last_failure.span_id}]"
        for s in failing[:max_items]
    ] or ["- (none)"]
    return "\n".join(lines)


def load_user_memory(
    client: Client,
    user_id: str,
    *,
    since: Optional[datetime] = None,
    limit: int = 100,
    entity_args: Optional[Mapping[str, str]] = None,
    facts: Iterable[Fact] = (),
    extracted_entities: Iterable[ExtractedEntity] = (),
) -> UserMemory:
  """Reads one user's traces with a single ``Client.list_traces`` call.

  The ``user_id`` pin is applied in SQL, so other users' rows are never
  fetched. It is a filter, not an access control: restrict who can read
  the table with BigQuery IAM or row-level security. Extracted ``facts``
  and ``extracted_entities`` are not read here; pass this user's, as loaded
  by ``memory_consolidation.load_memory_items``.
  """
  traces = client.list_traces(
      TraceFilter(user_id=user_id, start_time=since, limit=limit)
  )
  return UserMemory(
      user_id,
      traces,
      entity_args=entity_args,
      facts=facts,
      extracted_entities=extracted_entities,
  )
