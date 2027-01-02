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

"""Rule-based span attribution for failed sessions (#435).

``span_taxonomy`` localizes the three categories the mechanical
three-flag verdict can emit, at full confidence. This module adds
deterministic *rules* that infer four G1-frozen categories from the event
stream of one failed session: two the mechanical verdict never emits
(``turn-waste`` and ``incomplete evidence``), and finer diagnoses for two
it does (``tool blockers`` and ``finalization``):

* ``tool blockers``: the run was aborted by an error (``TB-ABORT``), never
  called a tool (``TB-NO-TOOLS``), or ended on a tool call that failed at
  the tool level (``TB-UNRECOVERED``).
* ``finalization``: the answer contains the reference value in the wrong
  form (``FIN-IN-ANSWER``), a tool output already showed the reference
  value but the agent never reported it (``FIN-SEEN-NOT-REPORTED``), or
  the run completed without a final response (``FIN-NO-ANSWER``).
* ``turn-waste``: the run hit the LLM call limit (``TW-CALL-CAP``), or
  spent much of a completed run on failed and repeated calls
  (``TW-THRASH``, supporting evidence only).
* ``incomplete evidence``: the answer rests on previews only
  (``IE-PREVIEW-ONLY``), or the final computation used lines pasted from a
  preview instead of reading the source (``IE-PASTED-PREVIEW``).

Contracts honored:

* **A separate label type.** Rules infer; they do not observe. Their
  output is ``RuleFailureLabel``, which carries the ``rule_id`` that fired
  and a confidence in (0, 1]. ``SpanFailureLabel`` and its mechanical
  contract are unchanged.
* **Frozen names only.** Every label uses a G1-frozen name
  (``failure_taxonomy``, taxonomy v0.1.0) other than ``unknown``.
* **No synthetic span identifiers.** Every ``span_id`` is the real native
  ``span_id`` of an input row; a rule whose anchor row has none gives no
  label. ``target_kind="gap_after_span"`` marks a
  failure that is the *absence* of an action after that span (for example
  a value that was printed but never reported); the evidence says which.
* **No agent-specific names.** Tool names and output formats differ per
  agent, so rules that need them read a ``ToolProfile``. Without one, only
  the rules that rely on the event stream alone run.
* **Benchmark checks are pluggable.** ``reference_answer`` enables the
  rules that need the expected answer; anything benchmark-specific (data
  sources, sub-answers, re-running the agent's code) is a ``checks``
  callable that reads the same ``SessionFacts`` the built-in rules read.
* **At-least-once writes.** Rows that repeat an ``event_id`` are dropped
  before anything is counted.
* **Any row order.** Tool calls are paired in two passes, as in
  ``SessionTrace.extract_tool_trajectory``, so an end row that sorts
  before its start still pairs. An end row whose ``span_id`` is NULL, or
  names no start, pairs by tool name.
* **The run is the last invocation.** In a multi-turn session, the final
  response, whether the run completed, hit the call limit or stopped on
  an error, and its wasted calls come from the last invocation. Its own
  INVOCATION_COMPLETED or INVOCATION_ERROR row says whether it completed,
  not an AGENT_COMPLETED of a sub-agent or an earlier turn, nor the end of
  an earlier attempt at the same invocation. Whether the
  agent ever called a tool, computed or saw a value is read from the
  whole session.
* **Offline.** Pure and deterministic: no BigQuery, no LLM, no network.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
import dataclasses
from datetime import datetime
import decimal
from decimal import Decimal
import itertools
import json
import re
from typing import Any, Optional, Union

from .evalbench import _parse_timestamp
from .evalbench import _usable_text
from .failure_taxonomy import FROZEN_CATEGORY_NAMES
from .span_taxonomy import _ordered_single_session
from .span_taxonomy import TARGET_GAP_AFTER_SPAN
from .span_taxonomy import TARGET_SPAN
from .trace import Span
from .trace import Trace

TOOL_BLOCKERS = "tool blockers"
FINALIZATION = "finalization"
TURN_WASTE = "turn-waste"
INCOMPLETE_EVIDENCE = "incomplete evidence"

# Every frozen name except ``unknown``, which is the absence of a
# diagnosis rather than one.
RULE_CATEGORY_NAMES = tuple(
    name for name in FROZEN_CATEGORY_NAMES if name != "unknown"
)

# Thresholds and confidences come from the diagnostic engine described in
# #435, where they were set on KramaBench runs. They are module constants
# so they can be revisited in one place once more agents are labeled.
CALL_CAP_WASTE_RATIO = 0.25
THRASH_MIN_RATIO = 0.4
THRASH_MIN_WASTED = 6
NEAR_DUPLICATE_JACCARD = 0.75
NEAR_DUPLICATE_MIN_WORDS = 3
PASTED_MIN_LINES = 3
PASTED_MIN_LINE_CHARS = 8
SEEN_MIN_SIGNIFICANT_DIGITS = 3
DENSE_SERIES_MIN = 20
YEAR_RANGE = (1800, 2100)
# ToolProfile patterns are searched in this much of each end of a result.
PATTERN_SEARCH_CHARS = 4000
# A match that starts in there may be this much longer.
_PATTERN_MARGIN_CHARS = 500

_CALL_LIMIT_RE = re.compile(r"Max number of llm calls|LlmCallsLimitExceeded")
_CALL_LIMIT_SIZE_RE = re.compile(r"limit of `?(\d+)`? exceeded")
_NUMBER_PATTERN = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?"
_NUMBER_RE = re.compile(rf"(?<![\w.]){_NUMBER_PATTERN}(?![\w])")
_BARE_NUMBER_RE = re.compile(_NUMBER_PATTERN)
# "3,5": a decimal comma, or two numbers; either way not one value.
_COMMA_JOINED_RE = re.compile(r"[-+]?\d+(?:,\d+)+")
# "computed over 3 files", "from all the **3** files": a count of what the
# answer was computed from.
_COUNT_BEFORE_RE = re.compile(
    r"\b(?:over|across|from|using|among|based on)\s+\*{0,3}"
    r"(?:(?:all|an?|the|these|those)\s+){0,2}\*{0,3}\Z",
    re.IGNORECASE,
)
_WORD_AFTER_RE = re.compile(r"\*{0,3}\s+[^\W\d_]")
_SAMPLE_SIZE_RE = re.compile(r"\([^()]*\bn\s*=\s*\*{0,3}\Z", re.IGNORECASE)
_COMMA_DIGIT_RE = re.compile(r",\d")
# The gap in "812.45mm", but not in "4.6e-13".
_UNIT_GAP_RE = re.compile(r"(?<=\d)(?![eE][-+]?\d)(?=[^\W\d_])")
_LITERAL_RE = re.compile(r"[\[(][^\[\]()]{0,4000}[\])]")
_WORD_RE = re.compile(r"\w+")
_IS_TAIL_RE = re.compile(r"\bis\Z")
_MARK_RE = re.compile(r"[:=]|\bis")
_URL_RE = re.compile(r"https?://\S+")
_STOPWORD_ANSWERS = frozenset(
    {"yes", "no", "true", "false", "nan", "none", "null"}
)
_TOOL_END_EVENTS = ("TOOL_COMPLETED", "TOOL_ERROR")
_INVOCATION_ENDS = ("INVOCATION_COMPLETED", "INVOCATION_ERROR")
_TOOL_EVENTS = ("TOOL_STARTING",) + _TOOL_END_EVENTS
_MISSING_ERROR_TEXT = frozenset({"nat"})


class _NoAnchorError(ValueError):
  """The row a label would be anchored to has no ``span_id``."""


@dataclasses.dataclass(frozen=True)
class RuleFailureLabel:
  """One G1-frozen category inferred by a rule, on one real native span.

  ``as_tuple()`` is the RFC #435 Phase 2 shape ``(trace_id, span_id,
  failure_category, evidence, confidence)``, the same as
  ``SpanFailureLabel.as_tuple()``. ``rule_id`` names the rule that fired.
  ``primary`` is False for supporting evidence that should not be a
  session's diagnosis on its own (see ``primary_label``).
  """

  session_id: str
  trace_id: Optional[str]
  span_id: str
  failure_category: str
  evidence: str
  confidence: float
  target_kind: str
  rule_id: str
  primary: bool = True

  def __post_init__(self) -> None:
    if self.failure_category not in RULE_CATEGORY_NAMES:
      raise ValueError(
          f"failure_category {self.failure_category!r} is not one of the"
          f" G1-frozen names {RULE_CATEGORY_NAMES!r} (taxonomy v0.1.0)"
      )
    if self.target_kind not in (TARGET_SPAN, TARGET_GAP_AFTER_SPAN):
      raise ValueError(
          f"target_kind must be {TARGET_SPAN!r} or"
          f" {TARGET_GAP_AFTER_SPAN!r}, got {self.target_kind!r}"
      )
    if not isinstance(self.span_id, str) or not self.span_id:
      raise ValueError(
          "span_id must be a non-empty real native span id; rule labels"
          " never invent span identifiers"
      )
    if (
        isinstance(self.confidence, bool)
        or not isinstance(self.confidence, (int, float))
        or not 0.0 < self.confidence <= 1.0
    ):
      raise ValueError(
          f"confidence must be a number in (0, 1], got {self.confidence!r}"
      )
    if not isinstance(self.rule_id, str) or not self.rule_id:
      raise ValueError("rule_id must be a non-empty string")

  def as_tuple(
      self,
  ) -> tuple[Optional[str], str, str, str, float]:
    """The RFC tuple: (trace_id, span_id, failure_category, evidence, confidence)."""
    return (
        self.trace_id,
        self.span_id,
        self.failure_category,
        self.evidence,
        self.confidence,
    )


@dataclasses.dataclass(frozen=True)
class ToolProfile:
  """How one agent's tools map onto the roles the rules reason about.

  Attributes:
    compute_tools: tools that run the agent's own code or queries and
      return their output (for example ``run_python`` or ``execute_sql``).
    preview_tools: tools that return an excerpt of a data source.
    code_arg: the argument of a compute tool that holds the code.
    path_arg: the argument of a preview tool that names the source. Calls
      on different sources are never near-duplicates.
    purpose_arg: an argument in which the agent states why it makes the
      call, if the agent's tools have one. Excluded when comparing calls
      for exact repeats, and used to find near-duplicate calls.
    tool_error_pattern: regex; a tool result it matches (``re.search``)
      means the tool itself failed, like a TOOL_ERROR row.
    failed_call_pattern: regex; a compute result it matches means the
      agent's code ran but failed (for example a nonzero exit code).
      Both patterns are ``str`` and see only the first and the last
      ``PATTERN_SEARCH_CHARS`` (4,000) characters of a long result, or a few
      hundred more. So a match in its middle is missed, and ``(?!.*done)``
      does not see a "done" there.
    output_filter: maps a compute result to the part the agent's code
      printed (for example dropping an exit-code header or stderr).
  """

  compute_tools: frozenset[str] = frozenset()
  preview_tools: frozenset[str] = frozenset()
  code_arg: str = "code"
  path_arg: str = "path"
  purpose_arg: Optional[str] = None
  tool_error_pattern: Optional[str] = None
  failed_call_pattern: Optional[str] = None
  output_filter: Optional[Callable[[str], str]] = None

  def __post_init__(self) -> None:
    for name in ("compute_tools", "preview_tools"):
      value = getattr(self, name)
      if isinstance(value, str) or not isinstance(value, Iterable):
        raise TypeError(f"{name} must be a collection of tool names")
      object.__setattr__(self, name, frozenset(value))
    for name in ("tool_error_pattern", "failed_call_pattern"):
      pattern = getattr(self, name)
      if pattern is not None and not isinstance(
          re.compile(pattern).pattern, str
      ):
        raise TypeError(f"{name} must be a str pattern, not bytes")
    if self.output_filter is not None and not callable(self.output_filter):
      raise TypeError("output_filter must be callable")


@dataclasses.dataclass(frozen=True)
class ToolStep:
  """One tool call: a TOOL_STARTING row and its TOOL_COMPLETED/TOOL_ERROR.

  ``status`` is ``"OK"``, ``"ERROR"`` (an error event, status or message),
  or ``"MISSING"`` when no end row was logged. An end row with no start row
  is a call with empty ``args``. ``args`` excludes
  ``ToolProfile.purpose_arg``, which is in ``purpose``. ``row`` and
  ``end_row`` index ``SessionFacts.rows``: the TOOL_STARTING row (the end
  row when there is none), and the end row (None when none was logged).
  ``invocation_id`` is the invocation the call belongs to.
  ``is_truncated`` is True when the producer flagged either row as clipped
  or redacted. ``result`` is the logged result; the diagnostic of a failed
  call is in ``error_message``, and in ``result`` only if the writer put it
  there.
  """

  index: int
  row: int
  end_row: Optional[int]
  tool: Optional[str]
  args: Mapping[str, Any]
  purpose: Optional[str]
  result: str
  status: str
  error_message: Optional[str]
  span_id: Optional[str]
  trace_id: Optional[str]
  invocation_id: Optional[str]
  is_truncated: bool


@dataclasses.dataclass(frozen=True)
class SessionFacts:
  """What the rules know about one failed session, computed once.

  Built-in rules and ``checks`` callables read the same object. ``rows``,
  ``spans`` and ``steps`` cover the whole session; ``steps`` are 1-indexed
  in order of ``ToolStep.row``.

  The run is the session's last invocation, named by ``invocation_id``.
  It is None when no ``invocation_id`` is shared by two rows, and then the
  whole session is the run. How the run ended is read from the run alone:

  * ``final_response`` is ``Trace.final_response`` over the run's rows.
  * ``completed``: the last INVOCATION_COMPLETED/INVOCATION_ERROR row since
    the run's last INVOCATION_STARTING is not an error, or, when there is
    neither, the outermost agent of the last turn has an AGENT_COMPLETED row
    and every row from it onward is not an error. An error has ERROR status,
    an event type ending in _ERROR or a populated error message.
  * ``call_limit_row``: the first row since the run's last
    INVOCATION_STARTING that reports the LLM call limit, if the run did not
    complete; ``call_limit_hit`` says whether there is one.
  * ``abort_row``: the row of the error that stopped a run that neither
    completed nor hit the call limit. That is the first error, outside the
    tool rows, after the run's last model response, successful tool call
    or INVOCATION_STARTING, else the last tool error there (a failed tool
    row, or a result that matches ``ToolProfile.tool_error_pattern``); None
    when no error follows it.
  * ``failed_steps``, ``repeats`` and ``near_duplicates`` hold the
    ``ToolStep.index`` of steps in ``run_steps`` (look them up with
    ``step``); ``wasted`` is their union, ``waste_ratio`` its share of
    ``run_steps``, and ``top_duplicate`` the run's most repeated purpose.
    Purposes are compared between calls with the same
    ``ToolProfile.path_arg`` value or, when neither has one, the same tool.
    Repeats and near-duplicates compare a call with earlier calls of the
    run that have a TOOL_STARTING row. A call whose tool or arguments were
    not logged or were redacted (``[REDACTED]``) is never a repeat.

  ``compute_steps`` and the rules that ask whether the agent ever called a
  tool, computed or saw a value read the whole session: a follow-up turn
  may only reformat an answer computed earlier.
  """

  session_id: str
  rows: tuple[Mapping[str, Any], ...]
  spans: tuple[Span, ...]
  steps: tuple[ToolStep, ...]
  final_response: Optional[str]
  invocation_id: Optional[str]
  completed: bool
  call_limit_row: Optional[int]
  abort_row: Optional[int]
  reference_answer: Any
  profile: ToolProfile
  failed_steps: tuple[int, ...]
  repeats: tuple[int, ...]
  near_duplicates: tuple[int, ...]
  wasted: tuple[int, ...]
  top_duplicate: Optional[tuple[str, int]]

  @property
  def call_limit_hit(self) -> bool:
    return self.call_limit_row is not None

  @property
  def waste_ratio(self) -> float:
    steps = self.run_steps
    return len(self.wasted) / len(steps) if steps else 0.0

  @property
  def compute_steps(self) -> tuple[ToolStep, ...]:
    """The session's calls of ``ToolProfile.compute_tools``."""
    return tuple(s for s in self.steps if s.tool in self.profile.compute_tools)

  @property
  def run_steps(self) -> tuple[ToolStep, ...]:
    """The steps of the run (the session's last invocation)."""
    return tuple(s for s in self.steps if self.in_run(s.invocation_id))

  def in_run(self, invocation_id: Optional[str]) -> bool:
    """Whether a row or step with this ``invocation_id`` is in the run."""
    return self.invocation_id is None or invocation_id == self.invocation_id

  def step(self, index: Optional[int]) -> Optional[ToolStep]:
    """The step with this 1-based index, or None."""
    if index is None or not 1 <= index <= len(self.steps):
      return None
    return self.steps[index - 1]

  def label(
      self,
      category: str,
      rule_id: str,
      evidence: str,
      confidence: float,
      *,
      step: Optional[ToolStep] = None,
      target_kind: str = TARGET_SPAN,
      primary: bool = True,
  ) -> RuleFailureLabel:
    """A label anchored to ``step``'s span.

    Without a step, the label marks the gap after the run's last row.

    Raises:
      ValueError: the anchor row has no ``span_id``.
    """
    if step is not None:
      span_id, trace_id = step.span_id, step.trace_id
    else:
      last = next(
          (
              row
              for row in reversed(self.rows)
              if self.in_run(_usable_text(row.get("invocation_id")))
          ),
          self.rows[-1],
      )
      span_id = _usable_text(last.get("span_id"))
      trace_id = _usable_text(last.get("trace_id"))
      target_kind = TARGET_GAP_AFTER_SPAN
    if not span_id:
      raise _NoAnchorError(
          f"the anchor row of session {self.session_id!r} has no span_id;"
          " refusing to invent a synthetic span identifier"
      )
    return RuleFailureLabel(
        session_id=self.session_id,
        trace_id=trace_id,
        span_id=span_id,
        failure_category=category,
        evidence=evidence,
        confidence=confidence,
        target_kind=target_kind,
        rule_id=rule_id,
        primary=primary,
    )


RuleCheck = Callable[
    [SessionFacts], Union[None, RuleFailureLabel, Iterable[RuleFailureLabel]]
]


def label_failed_session_rules(
    session_events: Sequence[Mapping[str, Any]],
    *,
    profile: Optional[ToolProfile] = None,
    reference_answer: Any = None,
    checks: Sequence[RuleCheck] = (),
) -> tuple[RuleFailureLabel, ...]:
  """Run the failure rules over the rows of one failed session.

  ``session_events`` are the raw native ``agent_events``-shaped rows of
  exactly one session, the same rows ``label_failed_session_spans``
  reads. The caller decides that the session failed (for example with
  ``evalbench.classify_sessions``); the rules only say how.

  The rules diagnose the session's last invocation (see ``SessionFacts``).
  ``reference_answer`` is the expected answer, if the session is scored
  against one (a number, a string, a list, or their JSON text). Without
  it, ``FIN-IN-ANSWER`` and ``FIN-SEEN-NOT-REPORTED`` do not run. With
  it, the session is assumed to have been scored wrong.

  Each built-in category yields at most one label, in the precedence order
  tool blockers, finalization, turn-waste, incomplete evidence. Labels
  from ``checks`` follow, in the order given. Use ``primary_label`` to
  pick the session's diagnosis. A label from ``checks`` must be for this
  session and on one of its rows' ``span_id`` (and ``trace_id``, if set).
  A rule or check whose anchor row has no ``span_id`` gives no label; the
  others still do.

  Raises:
    ValueError: no rows, rows of several sessions, no label is left because
      the anchor rows have no ``span_id``, or a ``checks`` label is not on a
      row of this session.
    TypeError: a ``checks`` callable returned something other than
      ``RuleFailureLabel``.
  """
  facts = collect_session_facts(
      session_events, profile=profile, reference_answer=reference_answer
  )
  labels: list[RuleFailureLabel] = []
  no_anchor: Optional[_NoAnchorError] = None
  for rule in (
      _rule_tool_blockers,
      _rule_finalization,
      _rule_turn_waste,
      _rule_incomplete_evidence,
  ):
    try:
      label = rule(facts)
    except _NoAnchorError as error:
      no_anchor = no_anchor or error
      continue
    if label is not None:
      labels.append(label)
  anchors = {
      (_usable_text(row.get("span_id")), _usable_text(row.get("trace_id")))
      for row in facts.rows
  }
  span_ids = {span_id for span_id, _ in anchors}
  for check in checks:
    try:
      result = check(facts)
      if result is None:
        continue
      if isinstance(result, RuleFailureLabel):
        result = (result,)
      result = tuple(result)  # runs a generator
    except _NoAnchorError as error:
      no_anchor = no_anchor or error
      continue
    for label in result:
      if not isinstance(label, RuleFailureLabel):
        raise TypeError(
            f"check {check!r} returned {type(label).__name__}, not"
            " RuleFailureLabel"
        )
      if label.session_id != facts.session_id:
        raise ValueError(
            f"check {check!r} returned a label for session"
            f" {label.session_id!r}, not {facts.session_id!r}"
        )
      if label.span_id not in span_ids or (
          label.trace_id is not None
          and (label.span_id, label.trace_id) not in anchors
      ):
        raise ValueError(
            f"check {check!r} returned a label on span {label.span_id!r}"
            f" (trace {label.trace_id!r}), which no row of session"
            f" {facts.session_id!r} has"
        )
      labels.append(label)
  if no_anchor is not None and not labels:
    raise no_anchor
  return tuple(labels)


def primary_label(
    labels: Iterable[RuleFailureLabel],
) -> Optional[RuleFailureLabel]:
  """The first label that may stand as the diagnosis, or None."""
  return next((label for label in labels if label.primary), None)


def collect_session_facts(
    session_events: Sequence[Mapping[str, Any]],
    *,
    profile: Optional[ToolProfile] = None,
    reference_answer: Any = None,
) -> SessionFacts:
  """Pair tool calls and derive the facts the rules read.

  Raises:
    ValueError: no rows, or rows of several sessions.
  """
  profile = profile or ToolProfile()
  rows = _drop_repeated_events(_ordered_single_session(session_events))
  if not rows:
    raise ValueError("cannot diagnose a session with no agent_events rows")
  session_id = next(
      (sid for r in rows if (sid := _usable_text(r.get("session_id")))),
      None,
  )
  if not session_id:
    raise ValueError("agent_events rows carry no session_id")
  spans = tuple(Span.from_bigquery_row(dict(row)) for row in rows)
  # Span.timestamp defaults to the current time when the row has none.
  times = tuple(_parse_timestamp(row.get("timestamp")) for row in rows)
  steps = _pair_tool_calls(spans, times, profile)

  invocation_id = _last_invocation(spans, times)
  run_rows = [
      i
      for i, span in enumerate(spans)
      if invocation_id is None
      or _usable_text(span.invocation_id) == invocation_id
  ]
  run = [spans[i] for i in run_rows]
  run_steps = [
      s
      for s in steps
      if invocation_id is None or s.invocation_id == invocation_id
  ]
  trace = Trace(
      trace_id=_usable_text(rows[0].get("trace_id")) or session_id,
      session_id=session_id,
      spans=run,
  )
  final = trace.final_response
  final_response = None if final is None else str(final)
  # A result that matches tool_error_pattern is an error like a TOOL_ERROR.
  failed_rows = {s.end_row for s in run_steps if _tool_failed(s, profile)}
  worked_rows = {s.end_row for s in run_steps} - failed_rows
  # A resumed invocation starts again at its last INVOCATION_STARTING.
  attempt: list[int] = []
  for i in _run_order(run_rows, spans, times, failed_rows):
    if spans[i].event_type == "INVOCATION_STARTING":
      attempt = []
    attempt.append(i)
  completed = _run_completed([spans[i] for i in attempt])
  call_limit_row = None
  if not completed:
    call_limit_row = next(
        (i for i in attempt if _CALL_LIMIT_RE.search(_message(spans[i]))), None
    )
  abort_row = None
  if not completed and call_limit_row is None:
    # Only errors after the run's last progress (a model response or a
    # tool call that worked) stopped it; the agent got past earlier ones.
    errors = []
    for i in attempt:
      if i in worked_rows or (
          spans[i].event_type == "LLM_RESPONSE" and not _is_error(spans[i])
      ):
        errors = []
      elif _is_error(spans[i]) or i in failed_rows:
        errors.append(i)
    # Within that cluster, a tool error is what the agent was reacting to;
    # the first error outside the tool rows is what stopped it.
    non_tool = [i for i in errors if spans[i].event_type not in _TOOL_EVENTS]
    if non_tool:
      abort_row = non_tool[0]
    elif errors:
      abort_row = errors[-1]

  failed = sorted(
      s.index
      for s in run_steps
      if (s.tool in profile.compute_tools and _call_failed(s, profile))
      or _tool_failed(s, profile)
  )
  # An end row with no start has no arguments to compare.
  started = [s for s in run_steps if s.row != s.end_row]
  repeats = []
  seen_calls: set[str] = set()
  for step in started:
    key = json.dumps(
        [step.tool, step.args], sort_keys=True, ensure_ascii=False, default=str
    )
    # A call whose tool or arguments are unknown can't be known to repeat one.
    if (
        step.tool is None
        or not isinstance(_content(spans[step.row]).get("args"), Mapping)
        or _withheld(key)
    ):
      continue
    if key in seen_calls:
      repeats.append(step.index)
    seen_calls.add(key)

  near_duplicates = []
  earlier: dict[tuple[str, str], list[tuple[str, set[str]]]] = {}
  counts: Counter[tuple[tuple[str, str], str]] = Counter()
  first_purpose: dict[tuple[tuple[str, str], str], str] = {}
  for step in started:
    norm = _norm_words(step.purpose)
    # Like purposes are the same work only on the same path or, for calls
    # that name none, with the same tool.
    path = step.args.get(profile.path_arg)
    target = ("path", _text(path)) if path else ("tool", step.tool)
    if not norm or _withheld(step.purpose) or _withheld(target[1]):
      continue
    words = set(norm.split())
    counts[target, norm] += 1
    first_purpose.setdefault((target, norm), step.purpose)
    for prev_norm, prev_words in earlier.get(target, ()):
      if norm == prev_norm or (
          len(words) >= NEAR_DUPLICATE_MIN_WORDS
          and len(prev_words) >= NEAR_DUPLICATE_MIN_WORDS
          and _jaccard(words, prev_words) >= NEAR_DUPLICATE_JACCARD
      ):
        near_duplicates.append(step.index)
        break
    earlier.setdefault(target, []).append((norm, words))
  top_duplicate = None
  if counts:
    top, count = counts.most_common(1)[0]
    if count >= 2:
      top_duplicate = (first_purpose[top], count)

  return SessionFacts(
      session_id=session_id,
      rows=rows,
      spans=spans,
      steps=steps,
      final_response=final_response,
      invocation_id=invocation_id,
      completed=completed,
      call_limit_row=call_limit_row,
      abort_row=abort_row,
      reference_answer=reference_answer,
      profile=profile,
      failed_steps=tuple(failed),
      repeats=tuple(repeats),
      near_duplicates=tuple(near_duplicates),
      wasted=tuple(sorted(set(failed) | set(repeats) | set(near_duplicates))),
      top_duplicate=top_duplicate,
  )


def _is_error(span: Span) -> bool:
  return (
      isinstance(span.status, str)
      and span.status == "ERROR"
      or str(span.event_type or "").endswith("_ERROR")
      or _error_text(span.error_message) is not None
  )


def _is_transfer(span: Span) -> bool:
  return span.event_type == "AGENT_TRANSFER" or (
      span.event_type == "TOOL_COMPLETED"
      and _content(span).get("tool") == "transfer_to_agent"
      and not _is_error(span)
  )


def _transfer_target(content: Mapping[str, Any]) -> Optional[str]:
  """The agent that an AGENT_TRANSFER or ``transfer_to_agent`` row names."""
  args = content.get("args")
  return _usable_text(content.get("to_agent")) or (
      _usable_text(args.get("agent_name"))
      if isinstance(args, Mapping)
      else None
  )


def _run_order(
    rows: Sequence[int],
    spans: Sequence[Span],
    times: Sequence[Optional[datetime]],
    failed_rows: Collection[Optional[int]],
) -> list[int]:
  """``rows`` by time, and rows logged at one time by what they say.

  The session query breaks timestamp ties by ``event_type``, so an end or an
  error can sort before the start it belongs to. All rows keep their order
  when one has no timestamp. ``failed_rows`` are the ends of failed tool calls.
  """
  if any(times[i] is None for i in rows):
    return list(rows)
  order: list[int] = []
  running: set[Optional[str]] = set()  # agents
  invocation_open = False
  for _, group in itertools.groupby(
      sorted(rows, key=times.__getitem__), key=times.__getitem__
  ):
    tied = list(group)
    if len(tied) > 1:
      errors = {i for i in tied if _is_error(spans[i]) or i in failed_rows}
      rank = _tie_ranks(tied, spans, errors, running)
      if invocation_open and any(
          spans[i].event_type == "INVOCATION_STARTING" for i in tied
      ):
        last = len(order) + len(tied) == len(rows)
        rank.update(
            dict.fromkeys(_ends_of_last_attempt(tied, spans, errors, last), 0)
        )
      tied.sort(key=rank.__getitem__)
    order += tied
    for i in tied:
      event, agent = spans[i].event_type, _usable_text(spans[i].agent)
      if event in ("INVOCATION_STARTING",) + _INVOCATION_ENDS:
        running.clear()
        invocation_open = event == "INVOCATION_STARTING"
      elif _is_transfer(spans[i]):
        running.clear()  # who hands over logs no AGENT_COMPLETED
      elif event == "AGENT_STARTING":
        running.add(agent)
      elif event == "AGENT_COMPLETED":
        running.discard(agent)
  return order


def _tie_ranks(
    tied: Sequence[int],
    spans: Sequence[Span],
    errors: Collection[int],
    running: set[Optional[str]],
) -> dict[int, int]:
  """Where each row logged at one time goes; rows of one rank keep their order.

  That is as one attempt logs them: starts, a transfer before the agent it
  starts, work, errors, ends. An agent in ``running`` started earlier, so if
  one starts here too, the first end is of the earlier turn.
  """
  first: dict[tuple[Optional[str], Optional[str]], int] = {}
  for i in tied:
    first.setdefault((spans[i].event_type, _usable_text(spans[i].agent)), i)
  starts = {
      a: i for (event, a), i in first.items() if event == "AGENT_STARTING"
  }
  ends = {a: i for (event, a), i in first.items() if event == "AGENT_COMPLETED"}
  transfer = next((i for i in tied if _is_transfer(spans[i])), None)

  rank = dict.fromkeys(tied, 7)
  for i in tied:
    event = spans[i].event_type
    if event == "INVOCATION_STARTING":
      rank[i] = 1
    elif event == "AGENT_STARTING":
      rank[i] = 2 if transfer is None else 6
    elif event == "TOOL_STARTING":  # it names the agent of a transfer
      rank[i] = 3
    elif _is_transfer(spans[i]):  # two rows can log it, one without a name
      rank[i] = 5 if _transfer_target(_content(spans[i])) else 4
    elif event in _INVOCATION_ENDS:
      rank[i] = 10
    elif event == "AGENT_ERROR":  # after what led to it
      rank[i] = 9
    elif i in errors or event == "AGENT_COMPLETED":
      rank[i] = 8
  if transfer is not None and starts:
    # The agent that hands over starts before, the others after the transfer.
    sender = _usable_text(spans[transfer].agent)
    if sender in starts:
      rank[starts[sender]] = 2
    elif not running:
      rank[next(iter(starts.values()))] = 2
  if starts or any(spans[i].event_type == "INVOCATION_STARTING" for i in tied):
    for agent in running & ends.keys():
      rank[ends[agent]] = 0
  return rank


def _ends_of_last_attempt(
    tied: Sequence[int],
    spans: Sequence[Span],
    errors: Collection[int],
    last: bool,
) -> list[int]:
  """The errors and ends of an attempt that is resumed at the same time.

  The rows don't say whose they are. What comes later does: an attempt that
  logs more was not stopped here. When these are the run's ``last`` rows, an
  error stopped the new attempt, so that no error is lost.
  """
  end = next((i for i in tied if spans[i].event_type in _INVOCATION_ENDS), None)
  if end is not None and end not in errors:
    return [end]
  if not last:
    return [i for i in tied if i in errors]
  if end is None:
    return []
  # The agent's error is the invocation's error, logged twice.
  ended: dict[tuple[Optional[str], Optional[str]], int] = {}
  for i in tied:
    if i in errors and _message(spans[i]) == _message(spans[end]):
      ended.setdefault((spans[i].event_type, _usable_text(spans[i].agent)), i)
  return list(ended.values()) if len(ended) < len(errors) else []


def _run_completed(run: Sequence[Span]) -> bool:
  """Whether the run finished on its own, not on an error.

  ``run`` starts at the run's last INVOCATION_STARTING: an invocation that was
  resumed is not done until it ends again. The last INVOCATION_COMPLETED or
  INVOCATION_ERROR decides, including whether that terminal row is itself an
  error. Without either row (some writers log no invocation events), an
  AGENT_COMPLETED counts only when it and every following row are not errors,
  and only from the turn's outer agent, the first to start: the others are its
  sub-agents. After ``transfer_to_agent`` only the agent that took over logs
  AGENT_COMPLETED, so from there that one counts.
  """
  ends = [s for s in run if s.event_type in _INVOCATION_ENDS]
  if ends:
    return not _is_error(ends[-1])
  completed = False
  outer: Optional[str] = None  # also None when its row has no name
  outer_open = False  # it started and did not complete yet
  below: set[Optional[str]] = set()  # the agents that started under it
  target: Optional[str] = None  # of a transfer_to_agent call that is running
  for span in run:
    agent = _usable_text(span.agent)
    content = _content(span)
    transfer_call = content.get("tool") == "transfer_to_agent"
    named = _transfer_target(content)
    if _is_transfer(span):
      # Without a target, the first agent to start from here takes over.
      outer = named or (target if transfer_call else None)
      completed, outer_open, below = False, outer is not None, set()
    if transfer_call:
      target = named if span.event_type == "TOOL_STARTING" else None
    elif span.event_type == "AGENT_STARTING":
      if outer_open and agent != outer:
        below.add(agent)
      else:  # the first agent, or the one that opens a later turn
        completed, outer, outer_open, below = False, agent, True, set()
        target = None
    elif span.event_type == "AGENT_COMPLETED" and agent not in below:
      if outer is None or agent is None or agent == outer:
        completed, outer_open, target = True, False, None
    if _is_error(span):
      completed = False
  return completed


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def _last_invocation(
    spans: Sequence[Span], times: Sequence[Optional[datetime]]
) -> Optional[str]:
  """The ``invocation_id`` of the session's latest row, or None.

  The latest row is found by timestamp, so rows without one cannot change
  the answer. None when no ``invocation_id`` is shared by two rows: such
  ids do not group the rows into runs.
  """
  ids = [_usable_text(span.invocation_id) for span in spans]
  counts = Counter(iid for iid in ids if iid)
  if not counts or max(counts.values()) < 2:
    return None
  timed = [(time, row) for row, time in enumerate(times) if ids[row] and time]
  if timed:
    return ids[max(timed)[1]]
  return next(iid for iid in reversed(ids) if iid)


def _rule_tool_blockers(facts: SessionFacts) -> Optional[RuleFailureLabel]:
  run_steps = facts.run_steps
  if facts.abort_row is not None:
    row = facts.spans[facts.abort_row]
    abort = facts.abort_row
    before = sum(1 for s in run_steps if s.row < abort or s.end_row == abort)
    result = next((s.result for s in run_steps if s.end_row == abort), None)
    summary = (
        _summarize_error(row.error_message)
        or _summarize_error(result)
        or "no error message logged"
    )
    span_id = _usable_text(row.span_id)
    if not span_id:
      raise _NoAnchorError(
          f"the {row.event_type} row of session {facts.session_id!r} has no"
          " span_id; refusing to invent a synthetic span identifier"
      )
    if str(row.event_type or "").endswith("_ERROR"):
      evidence = (
          f"{row.event_type} aborted the run after {before} tool"
          f" call(s): {summary}; the run did not complete"
      )
    else:
      evidence = (
          f"{row.event_type} logged an error that stopped the run after"
          f" {before} tool call(s): {summary}; the run did not complete"
      )
    return RuleFailureLabel(
        session_id=facts.session_id,
        trace_id=_usable_text(row.trace_id),
        span_id=span_id,
        failure_category=TOOL_BLOCKERS,
        evidence=evidence,
        confidence=0.95,
        target_kind=TARGET_SPAN,
        rule_id="TB-ABORT",
    )
  profile = facts.profile
  if not facts.steps and (profile.compute_tools or profile.preview_tools):
    return facts.label(
        TOOL_BLOCKERS,
        "TB-NO-TOOLS",
        "the session ended without a single tool call",
        0.9,
    )
  if run_steps and facts.completed:
    final = run_steps[-1]
    if final.status == "MISSING" or _tool_failed(final, profile):
      if final.status == "MISSING":
        detail = "no TOOL_COMPLETED was logged"
      elif final.status == "ERROR" and final.error_message:
        detail = _short(final.error_message, 70)
      else:
        detail = _short(final.result or final.error_message or final.status, 70)
      return facts.label(
          TOOL_BLOCKERS,
          "TB-UNRECOVERED",
          f"the final tool call (step {final.index}, {final.tool}) failed at"
          f" the tool level ({detail}) and the run ended without a"
          " successful retry",
          0.8,
          step=final,
      )
  return None


def _rule_finalization(facts: SessionFacts) -> Optional[RuleFailureLabel]:
  run_steps = facts.run_steps
  last = run_steps[-1] if run_steps else None
  answer = facts.final_response
  reference = _parse_reference(facts.reference_answer)
  if answer is not None and reference is not None:
    how = _answer_contains_reference(answer, reference)
    if how:
      return facts.label(
          FINALIZATION,
          "FIN-IN-ANSWER",
          f"the final response contains the reference value"
          f" {_short(reference.raw, 90)} but was scored wrong: {how}",
          0.9,
          step=last,
          target_kind=TARGET_GAP_AFTER_SPAN,
      )
  if reference is not None and not _answer_holds(answer or "", reference):
    for step in facts.compute_steps:
      if _printed(step, facts.profile, reference):
        outcome = (
            "the run ended without a final response"
            if answer is None
            else f"the final response was {_short(answer, 50)!r}"
        )
        return facts.label(
            FINALIZATION,
            "FIN-SEEN-NOT-REPORTED",
            f"{step.tool} output at step {step.index} already showed the"
            f" reference value {_short(reference.raw, 90)}, but {outcome}",
            0.75,
            step=step,
            target_kind=TARGET_GAP_AFTER_SPAN,
        )
  if answer is None and facts.completed:
    return facts.label(
        FINALIZATION,
        "FIN-NO-ANSWER",
        f"the run completed after {len(run_steps)} tool call(s) without a"
        " final response",
        0.85,
        step=last,
        target_kind=TARGET_GAP_AFTER_SPAN,
    )
  return None


def _waste_summary(facts: SessionFacts) -> str:
  example = ""
  if facts.top_duplicate:
    purpose, count = facts.top_duplicate
    example = f", e.g. {_short(purpose, 60)!r} x{count}"
  return (
      f"{len(facts.wasted)} of {len(facts.run_steps)} calls were wasted"
      f" ({len(facts.failed_steps)} failed, {len(facts.repeats)} exact"
      f" repeats, {len(facts.near_duplicates)} near-duplicate"
      f" purposes{example})"
  )


def _rule_turn_waste(facts: SessionFacts) -> Optional[RuleFailureLabel]:
  steps = facts.run_steps
  if facts.call_limit_hit:
    message = _message(facts.spans[facts.call_limit_row])
    size = _CALL_LIMIT_SIZE_RE.search(message)
    cap = f"{size.group(1)}-call" if size else "LLM call"
    confidence = 0.85 if facts.waste_ratio >= CALL_CAP_WASTE_RATIO else 0.65
    if facts.wasted:
      step, target = facts.step(facts.wasted[0]), TARGET_SPAN
    else:
      step = steps[-1] if steps else None
      target = TARGET_GAP_AFTER_SPAN
    return facts.label(
        TURN_WASTE,
        "TW-CALL-CAP",
        f"hit the {cap} limit after {len(steps)} tool calls without a"
        f" final response; {_waste_summary(facts)}",
        confidence,
        step=step,
        target_kind=target,
    )
  if (
      facts.completed
      and facts.waste_ratio >= THRASH_MIN_RATIO
      and len(facts.wasted) >= THRASH_MIN_WASTED
  ):
    return facts.label(
        TURN_WASTE,
        "TW-THRASH",
        _waste_summary(facts),
        0.6,
        step=facts.step(facts.wasted[0]),
        primary=False,
    )
  return None


def _rule_incomplete_evidence(
    facts: SessionFacts,
) -> Optional[RuleFailureLabel]:
  profile = facts.profile
  if facts.final_response is None or not profile.compute_tools:
    return None
  compute = facts.compute_steps
  if not compute:
    if any(_withheld(s.tool) for s in facts.steps):
      return None  # it may have been a computation
    return facts.label(
        INCOMPLETE_EVIDENCE,
        "IE-PREVIEW-ONLY",
        f"answered after {len(facts.steps)} tool call(s) without any"
        f" computation ({', '.join(sorted(profile.compute_tools))}): the"
        " answer rests on listing and preview output only",
        0.7,
        step=facts.steps[-1] if facts.steps else None,
        target_kind=TARGET_GAP_AFTER_SPAN,
    )
  target = next(
      (
          s
          for s in reversed(compute)
          if s.status == "OK" and not _call_failed(s, profile)
      ),
      None,
  )
  if target is None or not profile.preview_tools:
    return None
  code = target.args.get(profile.code_arg)
  code = code if isinstance(code, str) else ""
  code_lines = {
      line.strip()
      for line in code.splitlines()
      if len(line.strip()) >= PASTED_MIN_LINE_CHARS
  }
  for step in facts.steps[: target.index - 1]:
    if step.tool not in profile.preview_tools or _tool_failed(step, profile):
      continue
    path = step.args.get(profile.path_arg)
    if not isinstance(path, str) or not path:
      continue
    preview_lines = [line for line in step.result.splitlines() if line.strip()]
    copied = code_lines & {
        line.strip()
        for line in preview_lines
        if len(line.strip()) >= PASTED_MIN_LINE_CHARS
    }
    name = re.split(r"[\\/]", path)[-1]
    if (
        len(copied) >= PASTED_MIN_LINES
        and name.casefold() not in code.casefold()
    ):
      return facts.label(
          INCOMPLETE_EVIDENCE,
          "IE-PASTED-PREVIEW",
          f"step {target.index} computed the answer from {len(copied)} lines"
          f" pasted from the step-{step.index} preview of {name} (a"
          f" {len(preview_lines)}-line excerpt) and never read the source"
          " itself",
          0.85,
          step=target,
      )
  return None


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------


def _content(span: Span) -> Mapping[str, Any]:
  return span.content if isinstance(span.content, Mapping) else {}


def _withheld(text: Optional[str]) -> bool:
  """Whether ``text`` was not logged, or has a part the writer redacted."""
  return text is None or "[REDACTED" in text


def _not_after(start: Optional[datetime], end: Optional[datetime]) -> bool:
  """The start is not later than the end (True when either is unknown)."""
  return start is None or end is None or start <= end


def _pair_tool_calls(
    spans: Sequence[Span],
    times: Sequence[Optional[datetime]],
    profile: ToolProfile,
) -> tuple[ToolStep, ...]:
  """Pairs each call's TOOL_STARTING row with its end row, in two passes.

  The session query breaks timestamp ties by ``event_type``, so an end row
  can sort before its start. As in ``extract_tool_trajectory``, all starts
  are collected first, then each end row (TOOL_COMPLETED or TOOL_ERROR)
  finds its start:

  1. A start with the same ``span_id``, in any row order. A writer that
     reuses one ``span_id`` for several calls gets them paired in order.
  2. Otherwise (a NULL ``span_id``, or one no start has), the earliest
     unpaired start of the same tool that is not later than the end row
     and that no end row names by ``span_id``.
  3. Otherwise none: the end row is a call of its own, with no arguments.

  Within one ``span_id``, an end row pairs with an unpaired start that is
  not later than it, preferring one of the same tool. A start row with the
  ``span_id``, tool, arguments and timestamp of an earlier start, or an end
  row on a ``span_id`` whose starts are all paired, is a row stored twice
  (the writers are at-least-once) and is ignored.

  Returns:
    The steps, ordered by ``ToolStep.row``.
  """
  calls: dict[int, dict[str, Any]] = {}
  by_span: dict[str, list[int]] = {}
  ended: set[str] = set()
  stored: set[tuple[Any, ...]] = set()
  for row, span in enumerate(spans):
    span_id = _usable_text(span.span_id)
    if span.event_type in _TOOL_END_EVENTS:
      if span_id:
        ended.add(span_id)
      continue
    if span.event_type != "TOOL_STARTING":
      continue
    content = _content(span)
    tool = _usable_text(content.get("tool"))
    args = content.get("args")
    args = dict(args) if isinstance(args, Mapping) else {}
    key = (
        span_id,
        tool,
        json.dumps(args, sort_keys=True, ensure_ascii=False, default=str),
        times[row],
    )
    if key in stored:
      continue
    stored.add(key)
    purpose = None
    if profile.purpose_arg is not None and profile.purpose_arg in args:
      value = args.pop(profile.purpose_arg)
      purpose = value if isinstance(value, str) else None
    calls[row] = {
        "row": row,
        "end_row": None,
        "tool": tool,
        "args": args,
        "purpose": purpose,
        "result": "",
        "status": "MISSING",
        "error_message": None,
        "span_id": span_id,
        "trace_id": _usable_text(span.trace_id),
        "invocation_id": _usable_text(span.invocation_id),
        "is_truncated": span.is_truncated,
    }
    if span_id:
      by_span.setdefault(span_id, []).append(row)

  by_tool: dict[str, list[int]] = {}
  for row, call in calls.items():
    if call["span_id"] is None or call["span_id"] not in ended:
      by_tool.setdefault(call["tool"] or "", []).append(row)

  paired: set[int] = set()
  for row, span in enumerate(spans):
    if span.event_type not in _TOOL_END_EVENTS:
      continue
    content = _content(span)
    span_id = _usable_text(span.span_id)
    tool = _usable_text(content.get("tool"))
    start = None
    if span_id in by_span:
      open_starts = [r for r in by_span[span_id] if r not in paired]
      if not open_starts:
        continue  # every start on this span is paired: a repeated end
      in_time = [r for r in open_starts if _not_after(times[r], times[row])]
      start = next(
          (r for r in in_time if calls[r]["tool"] == tool),
          in_time[0] if in_time else None,
      )
    if start is None:
      start = next(
          (
              candidate
              for candidate in by_tool.get(tool or "", ())
              if candidate not in paired
              and _not_after(times[candidate], times[row])
          ),
          None,
      )
    if start is None:
      call = calls[row] = {
          "row": row,
          "tool": None,
          "args": {},
          "purpose": None,
          "span_id": None,
          "trace_id": None,
          "invocation_id": None,
          "is_truncated": False,
      }
    else:
      call = calls[start]
      paired.add(start)
    call["tool"] = call["tool"] or tool
    call["result"] = _text(content.get("result"))
    call["status"] = "ERROR" if _is_error(span) else "OK"
    call["error_message"] = _error_text(span.error_message)
    call["span_id"] = call["span_id"] or span_id
    call["trace_id"] = call["trace_id"] or _usable_text(span.trace_id)
    call["invocation_id"] = call["invocation_id"] or _usable_text(
        span.invocation_id
    )
    call["is_truncated"] = call["is_truncated"] or span.is_truncated
    call["end_row"] = row

  ordered = [calls[row] for row in sorted(calls)]
  return tuple(
      ToolStep(index=i, **call) for i, call in enumerate(ordered, start=1)
  )


def _drop_repeated_events(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
  """Keeps the first row of each ``event_id``.

  The plugin writes at least once, and a retried write keeps its
  ``event_id``, so a repeated id is the same event stored twice. Rows
  without an ``event_id`` are all kept.
  """
  seen: set[str] = set()
  kept = []
  for row in rows:
    event_id = _usable_text(row.get("event_id"))
    if event_id is not None:
      if event_id in seen:
        continue
      seen.add(event_id)
    kept.append(row)
  return tuple(kept)


def _message(span: Span) -> str:
  return _error_text(span.error_message) or ""


def _error_text(value: Any) -> Optional[str]:
  return _usable_text(value, rejected=_MISSING_ERROR_TEXT)


def _text(value: Any) -> str:
  if value is None:
    return ""
  if isinstance(value, str):
    return value
  return json.dumps(value, ensure_ascii=False, default=str)


def _tool_failed(step: ToolStep, profile: ToolProfile) -> bool:
  """The tool itself failed (a TOOL_ERROR row, or its error pattern)."""
  return step.status == "ERROR" or _matches(
      profile.tool_error_pattern, step.result
  )


def _call_failed(step: ToolStep, profile: ToolProfile) -> bool:
  """A compute call that did not run to completion."""
  return _tool_failed(step, profile) or _matches(
      profile.failed_call_pattern, step.result
  )


def _matches(pattern: Optional[str], result: str) -> bool:
  """Whether a ``ToolProfile`` pattern matches ``result``.

  ``re`` has no timeout, and ``.*failed`` takes minutes on one line of 500 KB.
  So only the ends of a long result are searched, where tools put an exit
  code or an error.
  """
  if pattern is None:
    return False
  regex = re.compile(pattern)
  size = PATTERN_SEARCH_CHARS + _PATTERN_MARGIN_CHARS
  if len(result) <= 2 * size:
    return regex.search(result) is not None
  if regex.search(result, len(result) - size):
    return True
  # A match that starts in the first part can need the last one, as
  # ``(?s)\AERROR.*code 1`` does. One that the cut itself makes, as in a
  # word cut in two, is gone when the cut is elsewhere.
  text, check = _without_middle(result, size), _without_middle(result, 2 * size)
  match = regex.search(text)
  while match and match.start() < size:
    if regex.match(check, match.start()):
      return True
    match = regex.search(text, match.start() + 1)
  return False


def _without_middle(text: str, size: int) -> str:
  """The first and last ``size`` characters of ``text``.

  Each character of what is between them is there once, so that ``.*`` or
  ``[^,]*`` matches across it only if it does so in ``text``.
  """
  if len(text) <= 2 * size:
    return text
  return text[:size] + "".join(sorted(set(text[size:-size]))) + text[-size:]


def _output(step: ToolStep, profile: ToolProfile) -> str:
  if profile.output_filter is None:
    return step.result
  return profile.output_filter(step.result)


def _printed(
    step: ToolStep, profile: ToolProfile, reference: _Reference
) -> bool:
  """Did the call print the reference value?

  The diagnostic of a failed tool is not printed output, and some writers
  log it as the result too. So a failed tool's result counts only when its
  error is logged apart and does not have the value itself.
  """
  if _matches(profile.tool_error_pattern, step.result):
    return False
  if step.status == "ERROR" and (
      step.error_message is None or _answer_holds(step.error_message, reference)
  ):
    return False
  return _reference_seen_in(_output(step, profile), reference)


def _summarize_error(text: Optional[str]) -> Optional[str]:
  """A one-line, URL-free summary of an error message."""
  text = _error_text(text)
  if text is None:
    return None
  if "RESOURCE_EXHAUSTED" in text or re.search(r"\b429\b", text):
    return "429 RESOURCE_EXHAUSTED (model API rate limit)"
  first = next((line for line in text.splitlines() if line.strip()), text)
  return _short(_URL_RE.sub("<url>", first), 160)


def _short(text: Any, limit: int = 80) -> str:
  value = " ".join(str(text).split())
  return value if len(value) <= limit else value[: limit - 3] + "..."


def _norm_words(text: Optional[str]) -> str:
  return " ".join(_WORD_RE.findall((text or "").casefold()))


def _jaccard(a: set[str], b: set[str]) -> float:
  return len(a & b) / len(a | b) if a and b else 0.0


# ---------------------------------------------------------------------------
# Reference answers
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Reference:
  kind: str  # "number" | "list" | "string"
  value: Any
  decimals: int = 0
  raw: str = ""


def _parse_reference(value: Any) -> Optional[_Reference]:
  if value is None:
    return None
  if isinstance(value, str):
    text = value.strip()
  else:
    text = json.dumps(value, ensure_ascii=False, default=str)
  if not text:
    return None
  try:
    decoded = json.loads(text)
  except ValueError:
    decoded = text
  if isinstance(decoded, bool):
    return _Reference("string", str(decoded).lower(), raw=text)
  if isinstance(decoded, (int, float)):
    # Read the JSON text itself: a float would merge large integers.
    number = _decimal(text)
    if number is None:  # NaN, infinity or an exponent out of range
      return _Reference("string", text, raw=text)
    return _Reference("number", number[0], number[1], raw=text)
  if isinstance(decoded, list):
    try:
      decoded = json.loads(text, parse_float=Decimal)
    except (ValueError, decimal.DecimalException):
      pass
    return _Reference("list", tuple(decoded), raw=text)
  if isinstance(decoded, str):
    number = _as_number(decoded)
    if number is not None:
      return _Reference("number", number[0], number[1], raw=decoded.strip())
    return _Reference("string", decoded, raw=decoded)
  return _Reference("string", str(decoded), raw=text)


def _decimal(text: str) -> Optional[tuple[Decimal, int]]:
  """``text`` as (value, decimal places it is written to), exactly.

  ``4.6e-13`` is written to 14 places. NaN and infinity are not numbers.
  """
  try:
    value = Decimal(text)
  except (decimal.InvalidOperation, ValueError):
    return None
  if not value.is_finite():
    return None
  return value, max(-value.as_tuple().exponent, 0)


def _as_number(text: Any) -> Optional[tuple[Decimal, int]]:
  """A bare number (quotes, %, spaces and thousands commas allowed).

  Returns (value, decimal places), or None. A comma counts only as a
  thousands separator: ``1,234`` is 1234, and ``3,5`` is not a number.
  """
  if isinstance(text, bool) or text is None:
    return None
  if isinstance(text, (int, Decimal)):
    return _decimal(str(text))
  if isinstance(text, float):
    return _decimal(repr(text))
  candidate = str(text).strip().strip("'\"`").strip().rstrip("%").strip()
  if not _BARE_NUMBER_RE.fullmatch(candidate):
    return None
  return _decimal(candidate.replace(",", ""))


def _numbers_in(text: str) -> list[tuple[Decimal, int]]:
  """The numbers in ``text``, in order.

  ``1,234`` is one number, unless a comma joins it to more digits, as in
  a CSV row (``2001,812,450``), or it is in a list (``[812,450]``); then
  each comma separates two numbers. A bare ``812,450`` stays one number.
  """
  out = []
  for match in _NUMBER_RE.finditer(text):
    token = match.group(0)
    joined = "," in token and (
        text[match.start() - 1 : match.start()] in (",", "[")
        or _COMMA_DIGIT_RE.match(text, match.end())
    )
    for part in token.split(",") if joined else (token.replace(",", ""),):
      number = _decimal(part)
      if number is not None:
        out.append(number)
  return out


def _close_at(value: Decimal, target: Decimal, decimals: int) -> bool:
  """True when ``value`` rounds to ``target`` at ``decimals`` places."""
  try:
    with decimal.localcontext() as context:
      context.prec = 100
      return abs(value - target) <= Decimal(5).scaleb(-decimals - 1)
  except decimal.DecimalException:
    return False  # an exponent too extreme to compare


def _similar(value: Decimal, reference: Decimal) -> bool:
  """``value`` is within a factor of 2 of ``reference``."""
  if not reference:
    return False
  try:
    return Decimal("0.5") <= value / reference <= 2
  except decimal.DecimalException:
    return False


def _significant_digits(raw: str) -> int:
  digits = re.sub(r"[^0-9]", "", re.split(r"[eE]", raw)[0])
  return len(digits.lstrip("0"))


def _tokens(text: Any) -> list[str]:
  return _WORD_RE.findall(str(text).casefold())


def _scalar_equal(candidate: Any, reference: Any) -> bool:
  reference_number = _as_number(reference)
  candidate_number = _as_number(candidate)
  if reference_number is not None and candidate_number is not None:
    return _close_at(
        candidate_number[0], reference_number[0], reference_number[1]
    )
  return _tokens(candidate) == _tokens(reference) and bool(_tokens(reference))


def _lists_match(candidate: Sequence[Any], reference: Sequence[Any]) -> bool:
  """Multiset equality, numbers compared at each reference item's precision."""
  if not reference or len(candidate) != len(reference):
    return False
  remaining = list(candidate)
  for item in reference:
    for position, other in enumerate(remaining):
      if _scalar_equal(other, item):
        del remaining[position]
        break
    else:
      return False
  return True


def _list_literals(text: str) -> Iterable[tuple[Any, ...]]:
  for match in _LITERAL_RE.finditer(text):
    try:
      value = ast.literal_eval(match.group(0))
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
      continue
    if (
        isinstance(value, (list, tuple))
        and value
        and all(
            isinstance(v, (str, int, float)) and not isinstance(v, bool)
            for v in value
        )
    ):
      yield tuple(value)


def _answer_contains_reference(
    answer: str, reference: _Reference
) -> Optional[str]:
  """How a scored-wrong answer still contains the reference value."""
  if reference.kind == "list":
    for literal in _list_literals(answer):
      if _lists_match(literal, reference.value):
        prose = answer.strip()
        if prose.startswith(("[", "(")):
          return (
              "the answer is the reference list but not in the expected format"
          )
        return (
            f"the reference list is embedded in prose ({_short(prose, 50)!r})"
        )
    return None
  if reference.kind == "number":
    bare = _as_number(answer)
    if bare is not None:
      if _close_at(bare[0], reference.value, reference.decimals):
        return (
            "the answer equals the reference at its"
            f" {reference.decimals}-decimal precision but was not rounded"
            " or formatted as requested"
        )
      return None
    if _COMMA_JOINED_RE.fullmatch(answer.strip().strip("'\"`")):
      return None
    numbers = _numbers_in(answer)
    if not numbers or not _close_at(
        numbers[-1][0], reference.value, reference.decimals
    ):
      return None
    if _is_count_in_prose(answer, reference):
      return None
    return (
        "the answer states the reference value inside prose"
        f" ({_short(answer, 50)!r})"
    )
  reference_tokens = _tokens(reference.value)
  if not reference_tokens:
    return None
  answer_tokens = _tokens(answer)
  if answer_tokens == reference_tokens:
    return (
        "the answer differs from the reference only in case, quoting or"
        " punctuation"
    )
  if any(_tokens(line) == reference_tokens for line in answer.splitlines()):
    return (
        "one line of the answer is the reference value, surrounded by extra"
        " text"
    )
  if (
      len(answer_tokens) > len(reference_tokens)
      and answer_tokens[-len(reference_tokens) :] == reference_tokens
  ):
    return (
        "the answer ends with the reference value but wraps it in a sentence"
        f" ({_short(answer, 50)!r})"
    )
  return None


def _answer_holds(answer: str, reference: _Reference) -> bool:
  """Is the reference value anywhere in ``answer``?

  Wider than ``_answer_contains_reference``, which reads where an answer
  states its result: "The mean is 812.45 mm at 3 stations" holds 812.45. A
  list is held when each of its items is.
  """
  if reference.kind == "list":
    items = [_parse_reference(item) for item in reference.value]
    return all(_answer_holds(answer, item) for item in items if item)
  if reference.kind == "number":
    return any(
        _close_at(value, reference.value, reference.decimals)
        for value, _ in _numbers_in(_UNIT_GAP_RE.sub(" ", answer))
    )
  value = " ".join(_WORD_RE.findall(reference.value))
  if not value:  # only punctuation, such as "+"
    return bool(reference.value.strip()) and reference.value.strip() in answer
  # The choice "(A)" and the country "US" are common words in lower case.
  short = len(value) <= 2 and value != value.lower()
  words = _WORD_RE.findall if short else _tokens
  value = " ".join(words(reference.value))
  return f" {value} " in f" {' '.join(words(answer))} "


def _is_count_in_prose(answer: str, reference: _Reference) -> bool:
  """Is the answer's last number a small count of what it was computed from?

  As in "812.6, computed over the 3 files" or "812.6 (n=3)" for the reference
  3: a small whole number between "over", "across", "from", "using", "among"
  or "based on" and a word, or an "n=" in parentheses after another number.
  """
  if reference.decimals or reference.value.copy_abs() >= 10 ** (
      SEEN_MIN_SIGNIFICANT_DIGITS - 1
  ):
    return False
  numbers = list(_NUMBER_RE.finditer(answer))
  if not numbers:
    return False
  last = numbers[-1]
  if len(numbers) > 1 and _SAMPLE_SIZE_RE.search(answer, 0, last.start()):
    return True
  return (
      _COUNT_BEFORE_RE.search(answer, 0, last.start()) is not None
      and _WORD_AFTER_RE.match(answer, last.end()) is not None
  )


def _reported_token(line: str) -> Optional[str]:
  """The token ``line`` reports as its result, or None.

  That is the line's only token, or its last one when it directly follows
  ``:``, ``=`` or the word ``is`` (``x: 2002``, ``= 4.6``, ``mean is 3.``).
  Linear in the line length: printed lines can be very long.
  """
  text = line.strip()
  if text.endswith(".") and text[:-1].rstrip():
    text = text[:-1].rstrip()
  parts = text.rsplit(None, 1)
  if not parts:
    return None
  token = parts[-1]
  head = parts[0] if len(parts) == 2 else ""
  if not head or head.endswith((":", "=")) or _IS_TAIL_RE.search(head):
    return token
  mark = _MARK_RE.search(token)
  if mark and mark.end() < len(token):
    return token[mark.end() :]
  return None


def _reports_value(line: str, reference: _Reference) -> bool:
  """Does ``line`` state the value as a result (``x: 2002``, ``= 4.6``)?"""
  token = _reported_token(line)
  if token is None:
    return False
  number = _as_number(token)
  return number is not None and _close_at(
      number[0], reference.value, reference.decimals
  )


def _reference_seen_in(text: str, reference: _Reference) -> bool:
  """Is a *distinctive* rendering of the reference value in ``text``?"""
  if reference.kind == "list":
    return any(
        _lists_match(literal, reference.value)
        for literal in _list_literals(text)
    )
  if reference.kind == "number":
    if _significant_digits(reference.raw) < SEEN_MIN_SIGNIFICANT_DIGITS:
      return False
    numbers = _numbers_in(text)
    if not any(
        _close_at(value, reference.value, reference.decimals)
        for value, _ in numbers
    ):
      return False
    year_like = (
        reference.decimals == 0
        and YEAR_RANGE[0] <= reference.value <= YEAR_RANGE[1]
    )
    similar = sum(1 for value, _ in numbers if _similar(value, reference.value))
    if year_like or similar >= DENSE_SERIES_MIN:
      # A year is also a row label in any table over the period, and a long
      # series of similar values hits the reference by chance: count those
      # only where a line reports the value as a result.
      return any(_reports_value(line, reference) for line in text.splitlines())
    return True
  reference_tokens = _tokens(reference.value)
  if not reference_tokens or " ".join(reference_tokens) in _STOPWORD_ANSWERS:
    return False
  pattern = re.escape(" ".join(reference_tokens))
  answer_line = re.compile(rf"(?:[:=]|\bis)\s*{pattern}\s*\Z")
  for line in text.splitlines():
    if _tokens(line) == reference_tokens:
      return True
    if answer_line.search(" ".join(re.findall(r"\w+|[:=]", line.casefold()))):
      return True
  return False
