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

"""A plain-text dossier of one failed session, for a blind judge (#435).

A dossier is what a human labeler or an LLM judge reads to decide why a
session failed: the task, the expected answer when there is one, how the
run ended, every tool call in order with its arguments and result, and
the final response. It holds no rule output and no existing label, so a
judge that reads it stays blind to both; ``build_session_dossier`` takes
no label argument.

Steps are numbered exactly like ``rule_taxonomy`` numbers them
(``ToolStep.index``), so "step 4" means the same call in a rule's
evidence, in a dossier and in a judge's answer. ``SessionDossier.steps``
maps each step a judge may cite to its real native ``span_id``. A step
whose rows carry no ``span_id`` is shown but cannot be cited.

Everything taken from the session is untrusted: the agent wrote the code
and the task text, and tools return arbitrary data. The dossier therefore

* takes the citable step numbers from ``SessionFacts``, never from the
  text, so a tool output that prints ``### Step 99:`` adds no step 99;
* fences code and results with more backticks than they contain;
* breaks up the ``trace_data`` tag name wherever untrusted text holds it,
  so the text cannot close the tag a judge prompt wraps the dossier in;
* puts the agent's ``purpose``, the tool name and the event type of a
  run-ending error on one line;
* cuts long values, marks every cut, and breaks up anything in untrusted
  text that looks like a cut marker;
* records where each value from the session sits in the text
  (``SessionDossier.quotable``), so a judge's quote can be checked
  against the session's text and never the dossier's own headings,
  labels or markers;
* over a total budget, drops the bodies of middle steps first. The task,
  expected answer, context, outcome and final response are cut only by
  ``max_result_chars``, so they can keep a dossier over budget.

Offline and deterministic: the same session gives the same text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import hashlib
import json
import re
from typing import Any, Optional

from .evalbench import _usable_text
from .rule_taxonomy import _CALL_LIMIT_RE
from .rule_taxonomy import _error_text
from .rule_taxonomy import _message
from .rule_taxonomy import collect_session_facts
from .rule_taxonomy import SessionFacts
from .rule_taxonomy import ToolProfile
from .rule_taxonomy import ToolStep
from .trace import _final_answer_row
from .trace import _is_missing
from .trace import _parse_model_turn
from .trace import _TRUNCATION_MARK
from .trace import _writes_verbatim
from .trace import Span

DOSSIER_FORMAT_VERSION = "1"
DOSSIER_TAG = "trace_data"

# Steps kept in full, from the start and from the end, when the dossier is
# over budget. Bodies of the steps in between are dropped first; each
# fallback keeps fewer.
_KEEP_STEPS = ((10, 20), (3, 10), (1, 3), (0, 1), (0, 0))

_TAG_RE = re.compile(re.escape(DOSSIER_TAG), re.IGNORECASE)
_BACKTICKS_RE = re.compile(r"`+")
_ZERO_WIDTH_SPACE = "​"
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


@dataclasses.dataclass(frozen=True)
class DossierStep:
  """A step a judge may cite.

  ``index`` is ``ToolStep.index``. ``start`` and ``end`` are the step's
  character range in ``SessionDossier.text``. ``in_run`` is False for a
  step of an earlier invocation (see ``SessionFacts``).
  """

  index: int
  span_id: str
  trace_id: Optional[str]
  start: int
  end: int
  in_run: bool


@dataclasses.dataclass(frozen=True)
class SessionDossier:
  """The dossier text and how its parts map back to the session.

  Attributes:
    session_id: the session the dossier describes.
    text: the dossier.
    steps: the citable steps by number. The only valid step numbers.
    gap_anchor: ``(span_id, trace_id)`` of the run's last row, the span a
      ``gap_after_span`` label anchors to (as ``SessionFacts.label`` does
      without a step); None when that row has no ``span_id``.
    sections: character ranges of the parts that are not steps: ``task``,
      ``reference``, ``context``, ``outcome`` and ``final_response``, when
      present.
    step_ranges: the character range of every step by number, including
      steps that cannot be cited.
    quotable: character ranges, in order, of the values taken from the
      session or given by the caller: the task, expected answer, context
      values, run-ending error message, each step's purpose, arguments,
      code, result and error message, and the final response. Headings,
      labels, tool and event names, fences and cut markers are outside
      them, as are the newlines or `` | `` joining the text parts of a
      message or a model turn and the producer's ``...[TRUNCATED]`` mark
      wherever a value holds it.
    cut_markers: every cut marker the text holds, in order.
    digest: a short hash of ``text``, usable as a cache key.
  """

  session_id: str
  text: str
  steps: Mapping[int, DossierStep]
  gap_anchor: Optional[tuple[str, Optional[str]]]
  sections: Mapping[str, tuple[int, int]]
  step_ranges: Mapping[int, tuple[int, int]]
  quotable: tuple[tuple[int, int], ...]
  cut_markers: tuple[str, ...]
  digest: str

  def locate(self, start: int) -> Optional[str]:
    """Where a character offset of ``text`` falls: ``"step:N"`` or a section."""
    for index, (begin, end) in self.step_ranges.items():
      if begin <= start < end:
        return f"step:{index}"
    for name, (begin, end) in self.sections.items():
      if begin <= start < end:
        return name
    return None


def dossier_from_events(
    session_events: Sequence[Mapping[str, Any]],
    *,
    profile: Optional[ToolProfile] = None,
    reference_answer: Any = None,
    task: Optional[str] = None,
    context: Optional[Mapping[str, str]] = None,
    max_result_chars: int = 8000,
    max_arg_chars: int = 4000,
    max_total_chars: int = 200_000,
) -> SessionDossier:
  """The dossier of one session's raw ``agent_events`` rows.

  Takes the rows ``label_failed_session_rules`` takes; see
  ``build_session_dossier`` for the other arguments.

  Raises:
    ValueError: no rows, or rows of several sessions.
  """
  facts = collect_session_facts(
      session_events, profile=profile, reference_answer=reference_answer
  )
  return build_session_dossier(
      facts,
      task=task,
      context=context,
      max_result_chars=max_result_chars,
      max_arg_chars=max_arg_chars,
      max_total_chars=max_total_chars,
  )


def build_session_dossier(
    facts: SessionFacts,
    *,
    task: Optional[str] = None,
    context: Optional[Mapping[str, str]] = None,
    max_result_chars: int = 8000,
    max_arg_chars: int = 4000,
    max_total_chars: int = 200_000,
) -> SessionDossier:
  """Render one session's facts as a dossier.

  Args:
    facts: from ``rule_taxonomy.collect_session_facts``. Its
      ``reference_answer``, when set, is shown as the expected answer, and
      its ``profile`` names the code and purpose arguments.
    task: the task text. Defaults to the user message of the run: its
      own first message, else the last one before it starts work.
    context: extra sections, title to text, for what only the caller
      knows (data sources, sub-answers, notes on a known-bad reference).
      Shown in the order given.
    max_result_chars: longest tool result or error message shown in full.
    max_arg_chars: longest code or argument block shown in full.
    max_total_chars: budget for the whole dossier. Over it, the bodies of
      middle steps are dropped, then more, until it fits or only headers
      remain.

  Raises:
    ValueError: a limit is not a positive integer.
  """
  for name, value in (
      ("max_result_chars", max_result_chars),
      ("max_arg_chars", max_arg_chars),
      ("max_total_chars", max_total_chars),
  ):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
      raise ValueError(f"{name} must be a positive integer, got {value!r}")
  head = _head(facts, task, context, max_result_chars)
  final = _final_section(facts, max_result_chars)

  def body(step: ToolStep) -> list[str]:
    return _step_body(step, facts, max_result_chars, max_arg_chars)

  # Only the sizes are kept: a body is built again when it is shown, so
  # the bodies the budget omits are never all held at once.
  sizes = [_size(body(s)) for s in facts.steps]
  headers = [_step_header(s, facts) for s in facts.steps]
  fixed = sum(_size(part) for _, part in head) + _size(final[1])
  fixed += sum(len(h) for h in headers) + len("\n## Steps (in order)\n")
  if not facts.steps:
    fixed += len(_NO_STEPS)

  keep = None  # None: every body is kept.
  if fixed + sum(sizes) > max_total_chars:
    for first, last in _KEEP_STEPS:
      kept = _kept(len(sizes), first, last)
      size = sum(
          n if i in kept else _shrunk_size(n) for i, n in enumerate(sizes)
      )
      keep = kept
      if fixed + size <= max_total_chars:
        break

  builder = _Builder()
  for name, part in head:
    builder.add(part, section=name)
  builder.add("\n## Steps (in order)\n")
  steps: dict[int, DossierStep] = {}
  step_ranges: dict[int, tuple[int, int]] = {}
  for i, step in enumerate(facts.steps):
    start = builder.size
    builder.add(headers[i])
    if keep is None or i in keep or _shrunk_size(sizes[i]) == sizes[i]:
      builder.add(body(step))
    else:
      builder.add(_OMITTED)
    step_ranges[step.index] = (start, builder.size)
    if step.span_id:
      steps[step.index] = DossierStep(
          index=step.index,
          span_id=step.span_id,
          trace_id=step.trace_id,
          start=start,
          end=builder.size,
          in_run=facts.in_run(step.invocation_id),
      )
  if not facts.steps:
    builder.add(_NO_STEPS)
  builder.add(final[1], section=final[0])
  text = builder.text()
  return SessionDossier(
      session_id=facts.session_id,
      text=text,
      steps=steps,
      gap_anchor=_gap_anchor(facts),
      sections=builder.sections,
      step_ranges=step_ranges,
      quotable=tuple(builder.quotable),
      cut_markers=tuple(_CUT_RE.findall(text)),
      digest=hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
  )


# ---------------------------------------------------------------- pieces

_OMITTED = "[step body omitted: dossier budget]\n"
_NO_STEPS = "\n(no tool calls)\n"
_CUT_RE = re.compile(
    r"\[(?:cut: \d+ of \d+ chars shown|step body omitted: dossier budget)\]"
)
# The start of a cut marker. Untrusted text has its brackets broken up
# here, so only the dossier's own markers match.
MARKER_START_RE = re.compile(r"\[(?=cut:|step body omitted)")
# Longest event type shown in the outcome line.
_EVENT_TYPE_CHARS = 100


class _Quoted(str):
  """A rendered value from the session, which a judge may quote.

  Parts are kept in lists, never added together, so the builder can
  record where each one lands. Adding one to a str gives a plain str,
  which is not quotable: a slip fails closed.
  """


def _size(parts: Sequence[str]) -> int:
  return sum(len(part) for part in parts)


def _shrunk_size(size: int) -> int:
  """The size of a body of ``size`` once omitted: a body no longer than
  the omission note is kept."""
  return len(_OMITTED) if size > len(_OMITTED) else size


class _Builder:
  """Concatenates parts and records named sections and quotable ranges."""

  def __init__(self) -> None:
    self._parts: list[str] = []
    self.size = 0
    self.sections: dict[str, tuple[int, int]] = {}
    self.quotable: list[tuple[int, int]] = []

  def add(self, parts: Sequence[str], *, section: Optional[str] = None) -> None:
    if isinstance(parts, str):
      parts = [parts]
    begin = self.size
    for part in parts:
      if isinstance(part, _Quoted) and part:
        self.quotable.append((self.size, self.size + len(part)))
      self._parts.append(str(part))
      self.size += len(part)
    if section is not None:
      self.sections[section] = (begin, self.size)

  def text(self) -> str:
    return "".join(self._parts)


def _kept(count: int, first: int, last: int) -> set[int]:
  return set(range(min(first, count))) | set(range(max(count - last, 0), count))


def neutralize(text: str) -> str:
  """Untrusted text with the dossier tag name and cut markers broken up,
  and lone surrogates (which cannot be encoded) replaced."""
  text = _SURROGATE_RE.sub("\ufffd", text)
  text = _TAG_RE.sub(
      lambda m: m.group(0)[:5] + _ZERO_WIDTH_SPACE + m.group(0)[5:], text
  )
  return MARKER_START_RE.sub("[" + _ZERO_WIDTH_SPACE, text)


def _one_line(text: str) -> str:
  """Untrusted text that must stay on its line (a heading or a label)."""
  return " ".join(neutralize(text).split())


def _cut(text: str, limit: int) -> str:
  if len(text) <= limit:
    return text
  return text[:limit] + _marker(limit, len(text))


def _marker(limit: int, total: int) -> str:
  return f" ...[cut: {limit} of {total} chars shown]"


def _fenced(parts: Sequence[str]) -> list[str]:
  """``parts`` in a code fence longer than any backtick run they hold."""
  body = list(parts)
  while body and not body[-1].rstrip():
    body.pop()
  if body:
    last = body[-1]
    body[-1] = type(last)(last.rstrip())
  longest = max(
      (len(m) for m in _BACKTICKS_RE.findall("".join(body))), default=0
  )
  fence = "`" * max(3, longest + 1)
  return [f"{fence}\n", *body, f"\n{fence}\n"]


def _value(value: Any) -> str:
  if value is None:
    return ""
  if isinstance(value, str):
    return value
  return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _unmarked(text: str) -> list[tuple[str, bool]]:
  """``text`` as ``(piece, quotable)`` pieces: the producer's truncation
  mark, wherever it occurs, is a piece that is not quotable."""
  pieces: list[tuple[str, bool]] = []
  for i, piece in enumerate(text.split(_TRUNCATION_MARK)):
    if i:
      pieces.append((_TRUNCATION_MARK, False))
    if piece:
      pieces.append((piece, True))
  return pieces


def _cut_pieces(pieces: Sequence[tuple[str, bool]], limit: int) -> list[str]:
  """Neutralized ``(text, quotable)`` pieces concatenated and cut at
  ``limit``: each shown piece (or what is left of it) as a part, quotable
  when its piece is, then any cut marker. Empty when the text is. A
  piece cut short stays what it was, so a cut inside the producer's
  truncation mark leaves none of it quotable."""
  total = sum(len(text) for text, _ in pieces)
  if not total:
    return []
  out: list[str] = []
  room = limit
  for text, quotable in pieces:
    shown = text[:room]
    if shown:
      out.append(_Quoted(shown) if quotable else shown)
    room -= len(shown)
    if room <= 0:
      break
  if total > limit:
    out.append(_marker(limit, total))
  return out


def _untrusted(value: Any, limit: int, *, one_line: bool = False) -> list[str]:
  """A session value, neutralized and cut: the quotable text (except for
  the producer's truncation marks), then any cut marker. Empty when the
  value is."""
  text = _value(value)
  text = _one_line(text) if one_line else neutralize(text)
  return _cut_pieces(_unmarked(text), limit)


def _block(value: Any, limit: int, placeholder: str) -> list[str]:
  """A fenced session value, or ``placeholder`` (not quotable) when empty."""
  parts = _untrusted(value, limit)
  return _fenced(parts) if parts else [placeholder + "\n"]


def _joined(texts: Sequence[str], joiner: str) -> list[tuple[str, bool]]:
  """``texts`` as ``(text, quotable)`` segments, ``joiner`` between them."""
  segments: list[tuple[str, bool]] = []
  for text in texts:
    if segments:
      segments.append((joiner, False))
    segments.append((text, True))
  return segments


def _logged(texts: Sequence[str], limit: int) -> list[str]:
  """Text the producer logged, as one value: its parts (the text parts of
  a message or a model turn) joined by newlines; see ``_logged_segments``.
  """
  return _logged_segments(_joined(texts, "\n"), limit)


def _logged_segments(
    segments: Sequence[tuple[str, bool]], limit: int
) -> list[str]:
  """Text the producer logged, as one value: ``(text, quotable)``
  segments neutralized and concatenated, then cut. Each quotable segment
  (a text part) is quotable on its own; the others (what joins the parts)
  and the producer's truncation marks are not. Empty when the text is.
  """
  pieces: list[tuple[str, bool]] = []
  for text, quotable in segments:
    text = neutralize(text)
    if quotable:
      pieces.extend(_unmarked(text))
    elif text:
      pieces.append((text, False))
  return _cut_pieces(pieces, limit)


def _logged_block(
    texts: Sequence[str], limit: int, placeholder: str
) -> list[str]:
  """``_logged`` text fenced, or ``placeholder`` (not quotable) when empty."""
  return _logged_segments_block(_joined(texts, "\n"), limit, placeholder)


def _logged_segments_block(
    segments: Sequence[tuple[str, bool]], limit: int, placeholder: str
) -> list[str]:
  """``_logged_segments`` text fenced, or ``placeholder`` (not quotable)
  when empty."""
  parts = _logged_segments(segments, limit)
  return _fenced(parts) if parts else [placeholder + "\n"]


# Rows that open a run before it does any work.
_RUN_START_EVENTS = ("INVOCATION_STARTING", "AGENT_STARTING")


def _task_messages(facts: SessionFacts) -> list[Span]:
  """The user messages that may hold the run's task, in order.

  The run's own messages, those that carry its ``invocation_id``.
  Without one, a message logged without an id belongs to the turn it
  opens: the last such message after the previous run's rows and before
  this run starts work (its first row other than INVOCATION_STARTING or
  AGENT_STARTING), else the first one logged during the run. A message
  of another run is never the task, so a run with no message in its
  turn has none. With no run id, the run is the rows after the last
  message (as for ``final_response``), so that message.
  """
  spans = facts.spans
  messages = [
      i
      for i, span in enumerate(spans)
      if span.event_type == "USER_MESSAGE_RECEIVED"
  ]
  if not messages:
    return []
  if facts.invocation_id is None:
    return [spans[messages[-1]]]
  ids = [_usable_text(span.invocation_id) for span in spans]
  own = [spans[i] for i in messages if ids[i] == facts.invocation_id]
  if own:
    return own
  run = [i for i, iid in enumerate(ids) if iid == facts.invocation_id]
  if not run:
    return []
  work = next(
      (i for i in run if spans[i].event_type not in _RUN_START_EVENTS),
      run[-1] + 1,
  )
  others = [i for i in range(work) if ids[i] not in (None, facts.invocation_id)]
  opens = others[-1] + 1 if others else 0
  unlabeled = [i for i in messages if ids[i] is None]
  before = [i for i in unlabeled if opens <= i < work]
  if before:
    return [spans[before[-1]]]
  during = [i for i in unlabeled if work < i <= run[-1]]
  return [spans[during[0]]] if during else []


def _task_segments(facts: SessionFacts) -> Optional[list[tuple[str, bool]]]:
  """The text of the run's first user message that has some, as
  ``(text, quotable)`` segments: one value, or its text parts and what
  joins them."""
  for span in _task_messages(facts):
    if isinstance(span.content, str) and span.content.strip():
      return [(span.content, True)]
    content = span.content if isinstance(span.content, Mapping) else {}
    summary = content.get("text_summary")
    for key in ("text", "text_summary", "raw"):
      value = content.get(key)
      if isinstance(value, str) and value.strip():
        if isinstance(summary, str) and value == summary:
          aligned = _summary_segments(value, span.content_parts)
          if aligned is not None:
            return aligned
        return [(value, True)]
    texts = [
        part.text
        for part in span.content_parts or ()
        if isinstance(part.text, str) and part.text.strip()
    ]
    if texts:
      return _joined(texts, "\n")
    if any(value not in (None, "") for value in content.values()):
      return [(_value(content), True)]
  return None


# What the ADK plugin puts between the parts of a message's text_summary.
_SUMMARY_JOINER = " | "

# The text the ADK plugin gives an inline blob part (an image, or a file
# such as a .txt attachment, whose mime type may be text/plain); the
# blob is not in the message's text_summary.
_BLOB_TEXTS = frozenset(
    ("[BINARY DATA]", "[UPLOAD FAILED]", "[MEDIA OFFLOADED]")
)

# The summary entry the ADK plugin writes for a function response part.
_FUNCTION_RESPONSE = "Function response: "

# More parts than this are not aligned (the search recurses per part).
_MAX_SUMMARY_PARTS = 256

_Segments = tuple[tuple[str, bool], ...]


def _summary_entries(part: Any) -> list[Optional[tuple[str, bool]]]:
  """What ``part`` may have put in its message's ``text_summary``: None
  for nothing, else a ``(text, quotable)`` entry.

  An inline text part puts its text (quotable). A part with the text of
  an inline blob may be a blob (nothing) or a text part with that very
  text. A function response puts its label (not quotable); another JSON
  part (a function call) puts nothing. Any other part (an image, a file
  or an offloaded part, all with a URI or another mime type) puts
  nothing.

  A missing value of a loaded row (None, NaN, ``pd.NA``) is no URI or no
  mime type. A part with no mime type puts nothing: it is not known
  whether its text was typed or is a label.
  """
  text = part.text
  uri = None if _is_missing(part.uri) else part.uri
  mime_type = None if _is_missing(part.mime_type) else part.mime_type
  if not isinstance(text, str) or not text or uri:
    return [None]
  if mime_type == "text/plain":
    entry = (text, True)
    return [None, entry] if text in _BLOB_TEXTS else [entry]
  if mime_type == "application/json" and text.startswith(_FUNCTION_RESPONSE):
    return [None, (text, False)]
  return [None]


def _summary_segments(
    summary: str, parts: Optional[Sequence[Any]]
) -> Optional[list[tuple[str, bool]]]:
  """``summary`` as segments of the message's parts, or None.

  The ADK plugin writes a message's ``text_summary`` as the entries of
  its parts (see ``_summary_entries``) joined by `` | ``, cut at its
  length limit and then marked ``...[TRUNCATED]``; an image, a file or
  an offloaded part is only in ``content_parts``. When the parts, in
  order, give exactly the summary in one way, each text part is a
  quotable segment, and the joiners, the labels and a cut's mark are
  not, so a quote cannot span two parts or an omitted image or file. A
  summary that shows no text part (only function responses, or cut
  before the first text) then has no quotable segment. Any other
  summary (a part kind it does not hold, such as code, a part missing
  from it, only parts that put nothing in it, two ways to read it, more
  than ``_MAX_SUMMARY_PARTS`` parts) gives None: the summary is then one
  value.
  """
  options = [_summary_entries(part) for part in parts or ()]
  if len(options) > _MAX_SUMMARY_PARTS or not any(
      entry for entries in options for entry in entries
  ):
    return None
  cut = summary.endswith(_TRUNCATION_MARK)
  aligned = _aligned(summary, options, cut=False)
  if aligned is None and cut:
    aligned = _aligned(summary[: -len(_TRUNCATION_MARK)], options, cut=True)
    if aligned is not None:
      aligned = (*aligned, (_TRUNCATION_MARK, False))
  if aligned is None:
    return None
  segments = list(aligned)
  # The segments are neutralized one by one; keep the rendered text.
  if "".join(neutralize(text) for text, _ in segments) != neutralize(summary):
    return None
  return segments


def _aligned(
    shown: str,
    options: Sequence[Sequence[Optional[tuple[str, bool]]]],
    *,
    cut: bool,
) -> Optional[_Segments]:
  """The one way the parts' entries (``options``, in order) give
  ``shown`` as segments, or None (no way, or ways that differ).

  With ``cut``, ``shown`` is what the producer kept of a longer text:
  the entries must give more than ``shown``, which may end inside an
  entry or a joiner; the segments stop where it does.
  """
  memo: dict[tuple[int, int, bool], frozenset[_Segments]] = {}

  def rest(i: int, pos: int, first: bool) -> frozenset[_Segments]:
    # The distinct segmentations of shown[pos:] by parts i onward; at
    # most two, as two already mean no single one.
    key = (i, pos, first)
    if key in memo:
      return memo[key]
    found: set[_Segments] = set()
    if pos == len(shown):
      later = options[i:]
      if cut:
        # The producer cut here only if more text followed.
        more = any(entry for entries in later for entry in entries)
      else:
        more = not all(None in entries for entries in later)
      if (cut and more) or (not cut and not more):
        found.add(())
    elif i < len(options):
      for entry in options[i]:
        if entry is None:
          found |= rest(i + 1, pos, first)
        else:
          text, quotable = entry
          pieces = ((text, quotable),)
          if not first:
            pieces = ((_SUMMARY_JOINER, False), *pieces)
          whole = "".join(piece for piece, _ in pieces)
          if shown.startswith(whole, pos):
            for tail in rest(i + 1, pos + len(whole), False):
              found.add((*pieces, *tail))
          elif cut and whole.startswith(shown[pos:]):
            room = len(shown) - pos
            kept: list[tuple[str, bool]] = []
            for piece, q in pieces:
              if room > 0:
                kept.append((piece[:room], q))
              room -= len(piece)
            found.add(tuple(kept))
        if len(found) > 1:
          break
    memo[key] = frozenset(found)
    return memo[key]

  found = rest(0, 0, True)
  return next(iter(found)) if len(found) == 1 else None


def _head(
    facts: SessionFacts,
    task: Optional[str],
    context: Optional[Mapping[str, str]],
    limit: int,
) -> list[tuple[Optional[str], list[str]]]:
  parts: list[tuple[Optional[str], list[str]]] = [
      (None, [f"# Session {_one_line(facts.session_id)}\n"])
  ]
  if task is not None:
    body = _block(task, limit, "(no task text recorded)")
  else:
    body = _logged_segments_block(
        _task_segments(facts) or [], limit, "(no task text recorded)"
    )
  parts.append(("task", ["\n## Task\n", *body]))
  if facts.reference_answer is not None:
    parts.append(
        (
            "reference",
            [
                "\n## Expected answer\n",
                *_block(facts.reference_answer, limit, "(empty)"),
            ],
        )
    )
  if context:
    body = ["\n## Context\n"]
    for title, value in context.items():
      body.append(f"\n### {_one_line(_value(title))}\n")
      body.extend(_block(value, limit, "(empty)"))
    parts.append(("context", body))
  parts.append(("outcome", _outcome(facts, limit)))
  return parts


def _outcome(facts: SessionFacts, limit: int) -> list[str]:
  run_steps = facts.run_steps
  lines = ["\n## Outcome\n"]
  if facts.completed:
    lines.append("The run completed.\n")
  elif facts.call_limit_hit:
    lines.append("The run stopped at the LLM call limit:\n")
    message = next(
        (
            span.error_message
            for span in facts.spans
            if facts.in_run(_usable_text(span.invocation_id))
            and _CALL_LIMIT_RE.search(_message(span))
        ),
        None,
    )
    lines.extend(_logged_block([_value(message)], limit, "(no message)"))
  elif facts.abort_row is not None:
    span = facts.spans[facts.abort_row]
    event = _cut(_one_line(_value(span.event_type)), _EVENT_TYPE_CHARS)
    lines.append(f"The run stopped on an error ({event or 'no event type'}):\n")
    message = span.error_message
    if _error_text(message) is None:
      # ``tool_error_pattern`` can find the error in the result itself.
      ends = (s.result for s in run_steps if s.end_row == facts.abort_row)
      message = next(ends, None)
    lines.extend(_logged_block([_value(message)], limit, "(no message)"))
  else:
    lines.append("The run did not complete.\n")
  lines.append(
      f"Tool calls: {len(facts.steps)} in the session, {len(run_steps)} in"
      " the last invocation.\n"
  )
  if len(run_steps) != len(facts.steps):
    lines.append(
        "Steps marked (earlier invocation) belong to an earlier turn of the"
        " session.\n"
    )
  return lines


def _step_header(step: ToolStep, facts: SessionFacts) -> str:
  tool = _one_line(step.tool or "") or "(unknown tool)"
  notes = []
  if not facts.in_run(step.invocation_id):
    notes.append("(earlier invocation)")
  if not step.span_id:
    notes.append("(no span id; cannot be cited)")
  suffix = (" " + " ".join(notes)) if notes else ""
  return f"\n### Step {step.index}: {tool}  [status {step.status}]{suffix}\n"


def _step_body(
    step: ToolStep, facts: SessionFacts, max_result: int, max_arg: int
) -> list[str]:
  profile = facts.profile
  out: list[str] = []
  purpose = _untrusted(step.purpose, max_arg, one_line=True)
  if purpose:
    out.extend(["purpose: ", *purpose, "\n"])
  args = dict(step.args or {})
  code = (
      args.pop(profile.code_arg, None)
      if step.tool in profile.compute_tools
      else None
  )
  if args:
    out.extend(["args:\n", *_fenced(_untrusted(args, max_arg))])
  if code is not None:
    out.extend(["code:\n", *_block(code, max_arg, "(empty)")])
  if step.status == "MISSING":
    out.append("result: (no end row was logged for this call)\n")
  else:
    out.extend(
        ["result:\n", *_logged_block([step.result], max_result, "(empty)")]
    )
  if step.is_truncated:
    out.append("[producer marked this row as clipped]\n")
  message = _logged([_value(step.error_message)], max_result)
  if message:
    out.extend(["tool error message:\n", *_fenced(message)])
  return out


def _final_section(facts: SessionFacts, limit: int) -> tuple[str, list[str]]:
  if facts.final_response is None:
    body = ["(no final response)\n"]
  else:
    body = _logged_block(_final_parts(facts), limit, "(empty)")
  return ("final_response", ["\n## Final response\n", *body])


def _final_parts(facts: SessionFacts) -> list[str]:
  """The final response as the text parts of the model turn it was read
  from, when it joins several (``Trace.final_response`` joins them with
  newlines); else the response as one part. Only the row that
  ``Trace.final_response`` reads counts, so another row with the same
  text never changes the parts. An answer stored as written, or read
  from an AGENT_RESPONSE's ``text_summary``, is one part."""
  final = facts.final_response
  span, answer = _final_answer_row(
      [s for s in facts.spans if facts.in_run(_usable_text(s.invocation_id))]
  )
  if span is None or answer != final or _writes_verbatim(span):
    return [final]
  content = span.content
  value = content
  if isinstance(content, Mapping):
    summary = content.get("text_summary")
    if (
        span.event_type == "AGENT_RESPONSE"
        and isinstance(summary, str)
        and summary.strip()
    ):
      return [final]
    value = content.get("response")
    if value is None and set(content) == {"raw"}:
      value = content["raw"]
  turn = _parse_model_turn(value) if isinstance(value, str) else None
  if turn is None or "\n".join(turn.texts) != final:
    return [final]
  return list(turn.texts)


def _gap_anchor(facts: SessionFacts) -> Optional[tuple[str, Optional[str]]]:
  last = next(
      (
          row
          for row in reversed(facts.rows)
          if facts.in_run(_usable_text(row.get("invocation_id")))
      ),
      facts.rows[-1],
  )
  span_id = _usable_text(last.get("span_id"))
  if not span_id:
    return None
  return (span_id, _usable_text(last.get("trace_id")))
