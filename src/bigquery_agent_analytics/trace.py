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

"""Trace reconstruction and visualization for BigQuery Agent Analytics SDK.

This module provides the Trace and Span objects that allow developers
to reconstruct and visualize agent conversation traces stored in
BigQuery. The key feature is ``trace.render()`` which generates a
hierarchical DAG view of the agent's reasoning steps.

Example usage::

    client = Client(project_id="my-project", dataset_id="analytics")
    trace = client.get_trace("trace-123")
    trace.render()  # Prints hierarchical DAG in notebook/terminal
"""

from __future__ import annotations

import bisect
import collections
import collections.abc
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from enum import Enum
import functools
import json
import math
import numbers
import re
import sys
from types import MappingProxyType
from types import ModuleType
from typing import Any, Optional, Sequence, Union

from .event_semantics import ERROR_SQL_PREDICATE
from .event_semantics import NO_ERROR_SQL_PREDICATE
from .udf_kernels import has_error_signal

_ANSI_RED = "\x1b[31m"
_ANSI_YELLOW = "\x1b[33m"
_ANSI_RESET = "\x1b[0m"


def _colorize(text: str, ansi_code: str, enabled: bool) -> str:
  """Wraps text in an ANSI color code when enabled, else returns unchanged."""
  if not enabled:
    return text
  return f"{ansi_code}{text}{_ANSI_RESET}"


_TEXT_WRAPPER_PREFIX = "text: "


def _unwrap_text_field(value: str) -> str:
  """Strip a leading ``text: '...'`` wrapper if present.

  Some ADK plugin versions serialize an LLM response with a literal
  ``text: '...'`` Python-repr-style prefix in ``content.response``.
  Strip it so ``Span.summary`` and ``Trace.render`` surface a clean
  human-readable string.
  """
  if not value.startswith(_TEXT_WRAPPER_PREFIX):
    return value
  inner = value[len(_TEXT_WRAPPER_PREFIX) :]
  if not inner or inner[0] not in ("'", '"'):
    return inner
  quote = inner[0]
  # Match trailing quote only if the string is not truncated.
  if len(inner) >= 2 and inner.endswith(quote):
    return inner[1:-1]
  # Truncated — drop the opening quote and leave the rest.
  return inner[1:]


# The ADK plugin logs a model turn as its parts joined by " | " (see its
# ``_format_content``): ``text: '<text>'``, ``call: <tool name>``,
# ``resp: <tool name>``, ``Executable code (<language>): <code>``,
# ``Code execution result (<outcome>): <output>`` or ``other``. A turn
# with no parts is the bare string "None". Text is not escaped, and a
# payload over the size limit is cut anywhere and ends in
# ``...[TRUNCATED]``. Other producers (the bundled tracing writer, which
# names itself in ``attributes.writer``) store the answer verbatim.
_EMPTY_TURN = "None"
_TRUNCATION_MARK = "...[TRUNCATED]"
_TEXT_PART = "text: '"
_CALL_PART = "call: "
_PART_PREFIXES = (
    _TEXT_PART,
    _CALL_PART,
    "resp: ",
    "Executable code (",
    "Code execution result (",
    "other",
)
_SEPARATOR = " | "
# A function name. Gemini names start with a letter or "_"; other model
# APIs also allow a leading digit, so a name needs a letter or "_"
# somewhere ("call: 555-0100" is prose). Some formatters add arguments.
_TOOL_NAME_RE = re.compile(
    r"(?:[0-9][0-9.:\-]*)?[A-Za-z_][A-Za-z0-9_.:\-]*"
    r"(?:\s*[(\x7B].*[)\x7D])?"
)
_TOOL_NAME_PREFIX_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-]*")
_CODE_PART_RE = re.compile(
    r"(?:Executable code|Code execution result) \([^()]*\):(?: |\Z)"
)
_CUT_CODE_HEADER_RE = re.compile(
    r"(?:Executable code|Code execution result) \([^()]*(?:\):?)?"
)


@dataclass(frozen=True)
class _ModelTurn:
  """A model turn in the plugin's part encoding: its text and its calls."""

  texts: tuple[str, ...]
  has_call: bool


class _TurnParser:
  """Parses the plugin's part encoding of one model turn.

  Model text is not escaped, so a separator `` | `` may also be text. A
  text part ends at the first ``' | `` after which the rest still parses
  as parts, and a code part at the first `` | `` after which it does. A
  last part cut by truncation never ends a text part, since the cut may
  as well have landed in the text. Text that itself spells out a whole
  valid turn (``x' | call: f | text: 'y``) reads as those parts; nothing
  in the encoding tells the two apart. Separators are visited from the
  right, once each, so parsing takes O(n log n) time.
  """

  def __init__(self, text: str):
    self.text = text
    self.clipped = text.endswith(_TRUNCATION_MARK)
    self.valid: dict[int, bool] = {}
    # Starts of a last part that runs into the cut ("...' | c...[TRUNCATED]").
    # Such a tail may as well be the end of the text, so it never closes one.
    self._clipped_tail: set[int] = set()
    # Negated positions of separators followed by a valid part, ascending
    # (all, and those right after a closing quote).
    self._after_part: list[int] = []
    self._after_quote: list[int] = []
    # Separators may overlap ("2 | | text: ..."), so match them by lookahead.
    separators = [m.start() for m in re.finditer(r"(?= \| )", text)]
    for separator in reversed(separators):
      start = separator + len(_SEPARATOR)
      if self._valid_from(start):
        self._after_part.append(-separator)
        closes_text = start not in self._clipped_tail
        if closes_text and separator and text[separator - 1] == "'":
          self._after_quote.append(-separator)

  def _first(self, separators: list[int], position: int) -> Optional[int]:
    """The first separator at or after ``position`` in ``separators``."""
    index = bisect.bisect_right(separators, -position) - 1
    return -separators[index] if index >= 0 else None

  def _kind(self, start: int) -> Optional[str]:
    text = self.text
    if text.startswith(_TEXT_PART, start):
      return "text"
    if text.startswith("call:", start):
      return "call"
    if text.startswith("resp:", start):
      return "resp"
    if _CODE_PART_RE.match(text, start):
      return "code"
    if text.startswith("other", start):
      end = start + len("other")
      if end == len(text) or text.startswith(_SEPARATOR, end):
        return "other"
    longest = max(len(p) for p in _PART_PREFIXES) + 64  # a cut code header
    if self.clipped and len(text) - start <= longest + len(_TRUNCATION_MARK):
      # The cut landed inside the part's prefix, or right at its start.
      visible = text[start : len(text) - len(_TRUNCATION_MARK)]
      if any(p.startswith(visible) for p in _PART_PREFIXES):
        return "cut"
      if _CUT_CODE_HEADER_RE.fullmatch(visible):
        return "cut"
    return None

  def _extent(self, start: int) -> Optional[tuple[str, int, int]]:
    """The kind of the part at ``start``, its body and its end, if valid."""
    kind, text = self._kind(start), self.text
    if kind == "text":
      body = start + len(_TEXT_PART)
      # The closing quote comes after the opening one.
      separator = self._first(self._after_quote, body + 1)
      if separator is not None:
        return kind, body, separator - 1
      if text.endswith("'") and len(text) > body:
        return kind, body, len(text) - 1
      if self.clipped:
        return kind, body, len(text)
      return None
    if kind == "code":
      separator = self._first(self._after_part, start)
      return kind, start, len(text) if separator is None else separator
    if kind is None:
      return None
    end = text.find(_SEPARATOR, start)
    end = len(text) if end == -1 else end
    if kind in ("call", "resp"):
      # A function name, or the start of one where the payload was cut.
      name = text[start + len(kind) + 1 : end].lstrip(" ")
      if end == len(text) and self.clipped:
        # The cut may also land in the separator after the name.
        name = name[: -len(_TRUNCATION_MARK)].rstrip(" |")
        if name and not _TOOL_NAME_PREFIX_RE.fullmatch(name):
          return None
      elif name and not _TOOL_NAME_RE.fullmatch(name):
        return None
    if kind == "cut" and end != len(text):
      return None
    if end != len(text) and not self.valid.get(end + len(_SEPARATOR)):
      return None
    if end == len(text) and self.clipped and kind != "text":
      self._clipped_tail.add(start)
    return kind, start, end

  def _valid_from(self, start: int) -> bool:
    self.valid[start] = self._extent(start) is not None
    return self.valid[start]

  def parse(self) -> Optional[_ModelTurn]:
    if not self._valid_from(0):
      return None
    texts: list[str] = []
    has_call = False
    position = 0
    while position < len(self.text):
      kind, body, end = self._extent(position)
      if kind == "text":
        texts.append(self.text[body:end])
        end += 1 if end < len(self.text) else 0  # the closing quote
      elif kind == "call":
        has_call = True
      elif kind == "cut":
        visible = self.text[position : len(self.text) - len(_TRUNCATION_MARK)]
        has_call = has_call or bool(visible) and _CALL_PART.startswith(visible)
      if end >= len(self.text):
        break
      position = end + len(_SEPARATOR)
    return _ModelTurn(tuple(texts), has_call)


@functools.lru_cache(maxsize=256)
def _parse_model_turn(value: str) -> Optional[_ModelTurn]:
  """Parses an LLM_RESPONSE ``response`` in the ADK plugin's encoding.

  Returns None when ``value`` is not in that encoding. Cached, because
  ``Trace.final_response`` is a property that callers read repeatedly.
  """
  text = value.rstrip()
  if text == _EMPTY_TURN:
    return _ModelTurn((), False)
  return _TurnParser(text).parse()


def _row_event_type(value: Any) -> str:
  """Returns a non-blank event type or the unknown-type default."""
  return value if isinstance(value, str) and value.strip() else "UNKNOWN"


def _event_type_of(event: Any) -> str:
  """Returns an event's type text, or the loader's unknown-type default."""
  event_type = getattr(event, "event_type", None)
  return event_type if isinstance(event_type, str) else "UNKNOWN"


def _writes_verbatim(event: Any) -> bool:
  """Is this row's answer stored as written, not in the plugin's encoding?

  The bundled tracing writer names itself in ``attributes.writer`` and
  stores answers verbatim. The ADK plugin writes ``attributes.adk`` (older
  versions write neither) and never fills AGENT_COMPLETED, so an
  AGENT_COMPLETED answer without ``attributes.adk`` comes from another
  producer (for example an EvalBench import) and is verbatim too.
  """
  attributes = getattr(event, "attributes", None)
  if not isinstance(attributes, collections.abc.Mapping):
    attributes = {}
  if isinstance(attributes.get("writer"), collections.abc.Mapping):
    return True
  return _event_type_of(event) == "AGENT_COMPLETED" and (
      not isinstance(attributes.get("adk"), collections.abc.Mapping)
  )


def _value_text(value: Any) -> str:
  """A non-string value as text (compact JSON, as BigQuery prints it)."""
  if isinstance(value, (bool, int, float, dict, list)):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=str
    )
  return str(value)


# What the scan below needs: escapes, quotes, and the numbers that json.dumps
# writes but strict JSON lacks.
_JSON_SCAN_TOKEN = re.compile(r'\\.|"|-?Infinity|NaN')


def _answer_text(value: Any) -> str:
  """A non-string answer value as text (compact JSON, as BigQuery prints it).

  Inside a dict or list, infinities become "Infinity" or "-Infinity" and NaN
  becomes null, so that strict JSON readers accept the text.
  """
  text = _value_text(value)
  if not isinstance(value, (dict, list)) or (
      "NaN" not in text and "Infinity" not in text
  ):
    return text
  pieces = []
  start = 0
  in_string = False
  for match in _JSON_SCAN_TOKEN.finditer(text):
    token = match.group()
    if token == '"':
      in_string = not in_string
    elif not in_string:  # Escapes only occur inside strings.
      pieces.append(text[start : match.start()])
      pieces.append("null" if token == "NaN" else f'"{token}"')
      start = match.end()
  pieces.append(text[start:])
  return "".join(pieces)


def _from_numpy(value: Any, _seen: Optional[dict[int, Any]] = None) -> Any:
  """Recursively converts NumPy values, preserving unchanged containers.

  Arrays become lists, scalars use ``item()``, NumPy floating NaNs become
  ``None``, and NumPy dates and durations become text (or ``None`` for NaT).
  Nested dict keys and values, list values, and tuple values follow the same
  rules without copying an all-Python container. Converted key collisions use
  last-wins semantics. Masked values and recursive edges become ``None``.
  """
  numpy = sys.modules.get("numpy")
  ndarray = getattr(numpy, "ndarray", ()) if numpy is not None else ()
  generic = getattr(numpy, "generic", ()) if numpy is not None else ()
  matrix = getattr(numpy, "matrix", ()) if numpy is not None else ()
  ma = getattr(numpy, "ma", None) if numpy is not None else None
  masked_array = getattr(ma, "MaskedArray", ())
  recursive = isinstance(value, (ndarray, dict, list, tuple))
  if recursive:
    if _seen is None:
      _seen = {}
    identity = id(value)
    if identity in _seen:
      return None
    _seen[identity] = value
  try:
    if isinstance(value, ndarray):
      names = getattr(getattr(value, "dtype", None), "names", None)
      if names and value.ndim == 0:
        record = value
        if isinstance(value, masked_array):
          try:
            record = ma.masked_array(
                numpy.asarray(value),
                mask=numpy.asarray(ma.getmaskarray(value)),
                copy=False,
            )
          except Exception:
            return None
        return tuple(_from_numpy(record[name], _seen) for name in names)
      if value.ndim == 0:
        if isinstance(value, masked_array):
          try:
            if bool(ma.getmaskarray(value)[()]):
              return None
          except Exception:
            return None
        try:
          scalar = value[()]
        except Exception:  # NumPy subclasses can define arbitrary indexing.
          return None
        if scalar is value:
          return None
        return _from_numpy(scalar, _seen)
      if isinstance(value, matrix):
        try:
          base = numpy.asarray(value)
          if isinstance(base, matrix):
            return None
          return [_from_numpy(item, _seen) for item in base]
        except Exception:  # NumPy subclasses can define arbitrary conversion.
          return None
      try:
        items = list(value)
      except Exception:  # NumPy subclasses can define arbitrary iteration.
        return None
      if isinstance(value, masked_array) and any(
          isinstance(item, ndarray) and item.ndim >= value.ndim
          for item in items
      ):
        try:
          base = numpy.asarray(value)
          if isinstance(base, matrix):
            return None
          value = ma.array(
              base, mask=ma.getmaskarray(value), copy=False, subok=False
          )
          items = list(value)
        except Exception:
          return None
      if isinstance(value, masked_array) and not names:
        try:
          masks = list(ma.getmaskarray(value))
        except Exception:
          return None
        converted = []
        for item, item_mask in zip(items, masks):
          if getattr(item_mask, "ndim", 0) == 0:
            try:
              if bool(item_mask):
                converted.append(None)
                continue
            except Exception:
              return None
          converted.append(_from_numpy(item, _seen))
        return converted
      return [_from_numpy(item, _seen) for item in items]
    if isinstance(value, generic):
      names = getattr(getattr(value, "dtype", None), "names", None)
      void = getattr(numpy, "void", ())
      if names and isinstance(value, void):
        return tuple(_from_numpy(value[name], _seen) for name in names)
      if isinstance(value, (numpy.datetime64, numpy.timedelta64)):
        return None if numpy.isnat(value) else str(value)
      if isinstance(value, numpy.floating) and numpy.isnan(value):
        return None
      try:
        scalar = value.item()
      except Exception:
        return None
      return None if scalar is value else scalar
    if isinstance(value, dict):
      converted = [
          (_from_numpy(key, _seen), _from_numpy(item, _seen))
          for key, item in value.items()
      ]
      if any(
          new_key is not key or new_item is not item
          for (key, item), (new_key, new_item) in zip(value.items(), converted)
      ):
        return dict(converted)
    elif isinstance(value, list):
      converted = [_from_numpy(item, _seen) for item in value]
      if any(new is not old for new, old in zip(converted, value)):
        return converted
    elif isinstance(value, tuple):
      converted = tuple(_from_numpy(item, _seen) for item in value)
      if any(new is not old for new, old in zip(converted, value)):
        return converted
    return value
  finally:
    if recursive:
      _seen.pop(identity)


def _decode_row_attributes(raw: Any) -> dict[str, Any]:
  """Returns a row's shallowly decoded attribute object or an empty dict."""
  if isinstance(raw, dict):
    return raw
  if isinstance(raw, str):
    try:
      decoded = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
      return {}
    return decoded if isinstance(decoded, dict) else {}
  if not _is_zero_dimensional_numpy_array(raw):
    return {}
  try:
    scalar = raw[()]
  except Exception:  # NumPy subclasses can define arbitrary indexing.
    return {}
  if scalar is raw or not isinstance(scalar, str):
    return {}
  try:
    decoded = json.loads(scalar)
  except (ValueError, TypeError, RecursionError):
    return {}
  return decoded if isinstance(decoded, dict) else {}


def _loads_row_content(text: str) -> Any:
  """Decodes JSON unless its top-level value is a non-finite number."""
  decoded = json.loads(text)
  if isinstance(decoded, float) and not math.isfinite(decoded):
    raise ValueError("Top-level JSON number is not finite")
  return decoded


def _is_zero_dimensional_numpy_array(value: Any) -> bool:
  """Returns whether value is a zero-dimensional NumPy array."""
  numpy = sys.modules.get("numpy")
  ndarray = getattr(numpy, "ndarray", ()) if numpy is not None else ()
  return isinstance(value, ndarray) and value.ndim == 0


def _is_plain_empty_numpy_array(value: Any) -> bool:
  """Returns whether value is a NumPy array of length 0, not a subclass."""
  numpy = sys.modules.get("numpy")
  if not isinstance(numpy, ModuleType):
    return False
  # Read the module's dict, so that a lazy NumPy that fails to load can't raise.
  ndarray = object.__getattribute__(numpy, "__dict__").get("ndarray")
  return type(value) is ndarray and value.shape[:1] == (0,)


def _is_json_text(value: Any, converted: Any) -> bool:
  """Returns whether converted row input should use JSON text decoding."""
  if not isinstance(converted, str):
    return False
  if isinstance(value, str):
    return True
  return _is_zero_dimensional_numpy_array(value) and isinstance(value[()], str)


def _is_missing(value: Any) -> bool:
  """Returns whether a loaded row scalar is missing.

  Unlike ``_streaming_evaluation._is_missing``, this keeps ``""`` present and
  recognizes only ``None``, float NaN, ``pd.NA``, and ``pd.NaT``. Loaded trace
  rows do not use the trigger parser's broader absent-value rules.
  """
  if value is None:
    return True
  if isinstance(value, float):
    return math.isnan(value)
  pandas = sys.modules.get("pandas")
  if pandas is None:
    return False
  return value is getattr(pandas, "NA", None) or value is getattr(
      pandas, "NaT", None
  )


def _turn_answer(event: Any) -> tuple[str, Optional[str]]:
  """Classifies an LLM_RESPONSE or AGENT_COMPLETED row.

  Returns ``("answer", text)``, ``("call", None)`` for a turn that calls
  a tool, or ``("empty", None)`` for a row with no answer text.
  """
  content = getattr(event, "content", None)
  summary = None
  if isinstance(content, collections.abc.Mapping):
    value = content.get("response")
    if value is None and set(content) == {"raw"}:
      value = content["raw"]  # a scalar JSON string, as the loader wraps it
    summary = content.get("text_summary")
    summary = summary if isinstance(summary, str) and summary.strip() else None
  else:
    value = content
  if summary and _event_type_of(event) == "AGENT_RESPONSE":
    # The plugin's response_text_key fills it with the answer's text, and
    # its own eval views read it first.
    return "answer", summary
  if isinstance(value, (bool, int, float)):
    value = json.dumps(value)  # a JSON scalar reads as its text, as in SQL
  if isinstance(value, str) and not value.strip():
    value = None
  if value is None:
    return ("answer", summary) if summary else ("empty", None)
  if not isinstance(value, str):
    return "answer", summary or _answer_text(value)
  if _writes_verbatim(event):
    answer = _unwrap_text_field(value)
  elif (turn := _parse_model_turn(value)) is None:
    answer = _unwrap_text_field(value.rstrip())
  elif turn.has_call:
    return "call", None
  else:
    answer = "\n".join(turn.texts)
  return ("answer", answer) if answer.strip() else ("empty", None)


def _invocation_of(event: Any) -> Optional[str]:
  return _str_or_none(getattr(event, "invocation_id", None)) or None


def _parent_invocation(event: Any) -> Optional[str]:
  attributes = getattr(event, "attributes", None)
  adk = (
      attributes.get("adk")
      if isinstance(attributes, collections.abc.Mapping)
      else None
  )
  if isinstance(adk, collections.abc.Mapping):
    return _str_or_none(adk.get("parent_invocation_id")) or None
  return None


def _is_adk_row(event: Any) -> bool:
  attributes = getattr(event, "attributes", None)
  return isinstance(attributes, collections.abc.Mapping) and isinstance(
      attributes.get("adk"), collections.abc.Mapping
  )


def _current_invocation(events: Sequence[Any]) -> list[Any]:
  """The rows of the session's latest invocation.

  A nested invocation (an agent called as a tool) belongs to its parent.
  The ADK plugin (rows with ``attributes.adk``) stamps every row with its
  invocation, so the latest row's invocation is the one, even when an
  event-type filter left one row of it. Other producers may give rows
  ids that do not group them (one per row, or a fresh one on a stray
  row), so there ids count only when some id is shared by two rows, and
  the invocation is the latest id that is shared, or that a response row
  carries. Otherwise, the rows after the last USER_MESSAGE_RECEIVED are
  the invocation.
  """
  parents = {}
  for event in events:
    invocation, parent = _invocation_of(event), _parent_invocation(event)
    if invocation and parent and parent != invocation:
      parents[invocation] = parent

  def root(invocation: str) -> str:
    seen = {invocation}
    while invocation in parents and parents[invocation] not in seen:
      invocation = parents[invocation]
      seen.add(invocation)
    return invocation

  roots = [
      root(invocation) if (invocation := _invocation_of(event)) else None
      for event in events
  ]
  counts = collections.Counter(r for r in roots if r)
  adk = any(_is_adk_row(event) for event in events)
  last = None
  if adk or any(count >= 2 for count in counts.values()):
    last = next(
        (
            r
            for event, r in zip(reversed(events), reversed(roots))
            if r
            and (
                adk or counts[r] >= 2 or _event_type_of(event) in _RESPONSE_ROWS
            )
        ),
        None,
    )
  if last is not None:
    first = roots.index(last)
    return [
        event
        for index, (event, r) in enumerate(zip(events, roots))
        if r == last or (r is None and index > first)
    ]
  start = 0
  for index, event in enumerate(events):
    if _event_type_of(event) == "USER_MESSAGE_RECEIVED":
      start = index + 1
  return list(events[start:])


# Rows that hold a model turn. The ADK plugin writes AGENT_RESPONSE for a
# final response (its visible text, or the arguments of a tool named in
# ``final_response_tool_names``); compatibility views over other logs use
# it for the answer too.
_ANSWER_TURNS = ("LLM_RESPONSE", "AGENT_RESPONSE")
_RESPONSE_ROWS = _ANSWER_TURNS + ("AGENT_COMPLETED",)


def _final_answer(events: Sequence[Any]) -> Optional[str]:
  """The answer of the session's latest invocation, or None."""
  return _final_answer_row(events)[1]


def _final_answer_row(
    events: Sequence[Any],
) -> tuple[Optional[Any], Optional[str]]:
  """The row that holds ``_final_answer`` and its answer, or two Nones.

  Reads the invocation's last LLM_RESPONSE or AGENT_RESPONSE with answer
  text, skipping turns with none. If the last turn with content calls a
  tool, the model never answered, so only AGENT_COMPLETED rows are read.
  """
  # A nested invocation (an agent called as a tool) belongs to the run,
  # but its turns are not the run's answer, when the run's own rows are
  # here. AgentTool runs in a session of its own, read alone it is the run.
  run = _current_invocation(events)
  present = {_invocation_of(event) for event in run}
  rows = [
      event
      for event in run
      if _parent_invocation(event) in (None, _invocation_of(event))
      or _parent_invocation(event) not in present
  ]
  for event in reversed(rows):
    if _event_type_of(event) not in _ANSWER_TURNS:
      continue
    kind, text = _turn_answer(event)
    if kind == "answer":
      return event, text
    if kind == "call":
      break
  for event in reversed(rows):
    if _event_type_of(event) == "AGENT_COMPLETED":
      kind, text = _turn_answer(event)
      if kind == "answer":
        return event, text
  return None, None


# The SQL judge queries pick each session's final answer
# with the rules ``_final_answer`` applies in Python. RE2 has no
# lookahead, so the part encoding is matched with regexes that agree with
# ``_parse_model_turn`` on the shapes the producers write (see
# tests/test_final_response_sql.py). CHR(123) is "{", spelled so the SQL
# can go through str.format.
# The parts of the encoding, as RE2 patterns that mirror _TurnParser.
_SQL_CODE_PART = (
    r"(?:Executable code|Code execution result) \([^()]*\):(?: (?s:.*?))?"
)
_SQL_TOOL_NAME = (
    r"(?:[0-9][0-9.:-]*)?[A-Za-z_][A-Za-z0-9_.:-]*" r"(?:\s*[(\x7B].*[)\x7D])?"
)
_SQL_NON_TEXT_PART = (
    r"(?:resp: *(?:" + _SQL_TOOL_NAME + r")?|other|" + _SQL_CODE_PART + ")"
)
_SQL_CALL_PART = r"call: *(?:" + _SQL_TOOL_NAME + ")?"
_SQL_CHAIN = r"(?:" + _SQL_CALL_PART + "|" + _SQL_NON_TEXT_PART + r") \| "
# The start of a well-formed next part (one part ahead: RE2 cannot check
# the rest of the turn the way _TurnParser does).
_SQL_PART_START = (
    r"(?:text: '|(?:call|resp): *(?:" + _SQL_TOOL_NAME + r")?(?: \| |$)"
    r"|other(?: \| |$)|(?:Executable code|Code execution result) \()"
)
# A payload cut inside a part's prefix ("te...[TRUNCATED]"), inside a
# code part's header or a function name, or right where a part starts.
_SQL_CUT_PREFIX = (
    "(?:"
    + "|".join(
        sorted(
            {
                prefix[:length].replace("(", r"\(")
                for prefix in _PART_PREFIXES
                for length in range(1, len(prefix) + 1)
                if prefix[:length] != _TEXT_PART
            },
            key=lambda text: (-len(text), text),
        )
    )
    + r"|(?:Executable code|Code execution result) \([^()|]*(?:\):?)?"
    + r"|resp: *[A-Za-z0-9_][A-Za-z0-9_.:-]*[ |]*)?"
    + r"\.\.\.\[TRUNCATED\]$"
)
# A call part, or a cut one. A cut part right after a text part may as
# well be text (see _TurnParser), so it needs another part in between.
_SQL_CALL_RE = (
    r"(?:^|' \| )(?:"
    + _SQL_CHAIN
    + r")*"
    + _SQL_CALL_PART
    + r"(?: \| (?:"
    + _SQL_PART_START
    + "|"
    + _SQL_CUT_PREFIX
    + ")|$)"
    + r"|(?:^(?:"
    + _SQL_CHAIN
    + r")*|' \| (?:"
    + _SQL_CHAIN
    + r")+)"
    + r"(?:call: *(?:[A-Za-z0-9_][A-Za-z0-9_.:-]*)?[ |]*"
    + r"|c(?:a(?:l(?:l(?::(?: )?)?)?)?)?)\.\.\.\[TRUNCATED\]$"
)
_SQL_NO_TEXT_RE = (
    r"^(?:" + _SQL_NON_TEXT_PART + "|" + _SQL_CUT_PREFIX + r")"
    r"(?: \| (?:" + _SQL_NON_TEXT_PART + "|" + _SQL_CUT_PREFIX + r"))*$"
)
# Non-text parts before the first text part, or right after a text
# part's closing quote. What follows them is captured and put back (RE2
# has no lookahead), so the replacement is \1\2\3.
_SQL_DROP_NON_TEXT_RE = (
    "^(?:"
    + _SQL_NON_TEXT_PART
    + r" \| )+(text: ')"
    + r"|(')(?: \| "
    + _SQL_NON_TEXT_PART
    + r")+(?: \| "
    + _SQL_CUT_PREFIX
    + r"|( \| "
    + _SQL_PART_START
    + r"|$))"
)


def _sql_unwrap_text_field(expression: str) -> str:
  """SQL for ``_unwrap_text_field``; CHR(39) and CHR(34) are the quotes."""
  e = expression
  return f"""CASE
        WHEN NOT STARTS_WITH({e}, 'text: ') THEN {e}
        WHEN SUBSTR({e}, 7, 1) NOT IN (CHR(39), CHR(34)) THEN SUBSTR({e}, 7)
        WHEN LENGTH({e}) >= 8 AND SUBSTR({e}, LENGTH({e}), 1) = SUBSTR({e}, 7, 1)
          THEN SUBSTR({e}, 8, LENGTH({e}) - 8)
        ELSE SUBSTR({e}, 8)
      END"""


def _final_response_sql(source: str, where: str) -> str:
  """CTEs ending in ``final_responses(session_id, final_response)``.

  ``source`` is the events table and ``where`` filters its rows. The text
  is meant to sit inside a ``WITH`` clause, followed by a comma.
  """
  return f"""\
fr_rows AS (
  SELECT
    session_id,
    timestamp,
    event_type,
    COALESCE(
      NULLIF(JSON_VALUE(attributes, '$.adk.parent_invocation_id'), ''),
      NULLIF(invocation_id, '')
    ) AS invocation,
    NULLIF(invocation_id, '') AS own_invocation,
    NULLIF(JSON_VALUE(attributes, '$.adk.parent_invocation_id'), '')
      AS parent_invocation,
    COALESCE(
      SUBSTR(TO_JSON_STRING(JSON_QUERY(attributes, '$.writer')), 1, 1) = CHR(123),
      FALSE
    ) AS writer,
    COALESCE(
      SUBSTR(TO_JSON_STRING(JSON_QUERY(attributes, '$.adk')), 1, 1) = CHR(123),
      FALSE
    ) AS adk,
    COALESCE(
      JSON_VALUE(content, '$.response'), JSON_VALUE(content, '$')
    ) AS response,
    TO_JSON_STRING(JSON_QUERY(content, '$.response')) AS response_json,
    JSON_VALUE(content, '$.text_summary') AS summary
  FROM {source}
  WHERE {where}
),
fr_nested AS (
  -- A row of a nested invocation whose parent's rows are here too.
  SELECT
    fr_row.*,
    COALESCE(
      fr_row.parent_invocation != fr_row.own_invocation
        AND fr_parent.own_invocation IS NOT NULL,
      FALSE
    ) AS nested
  FROM fr_rows AS fr_row
  LEFT JOIN (
    SELECT DISTINCT session_id, own_invocation
    FROM fr_rows
    WHERE own_invocation IS NOT NULL
  ) AS fr_parent
    ON fr_parent.session_id = fr_row.session_id
      AND fr_parent.own_invocation = fr_row.parent_invocation
),
fr_text AS (
  SELECT
    *,
    CASE
      WHEN event_type = 'AGENT_RESPONSE' AND TRIM(summary) != ''
        THEN summary
      WHEN response IS NULL OR TRIM(response) = '' THEN COALESCE(
        CASE WHEN TRIM(summary) != '' THEN summary END,
        CASE
          WHEN SUBSTR(response_json, 1, 1) IN (CHR(123), '[') THEN response_json
        END
      )
      -- Verbatim producers: see _writes_verbatim.
      WHEN writer OR (NOT adk AND event_type = 'AGENT_COMPLETED')
        THEN {_sql_unwrap_text_field("response")}
      WHEN RTRIM(response) = 'None' THEN NULL
      WHEN STARTS_WITH(
        REGEXP_REPLACE(
          RTRIM(response), r"{_SQL_DROP_NON_TEXT_RE}", r"\\1\\2\\3"
        ),
        'text: '
      ) THEN REGEXP_REPLACE(
        REGEXP_REPLACE(
          REGEXP_REPLACE(
            RTRIM(response), r"{_SQL_DROP_NON_TEXT_RE}", r"\\1\\2\\3"
          ),
          r"' \\| text: '", CHR(10)
        ),
        r"^text: '|'$", ''
      )
      WHEN REGEXP_CONTAINS(RTRIM(response), r"{_SQL_NO_TEXT_RE}") THEN NULL
      ELSE RTRIM(response)
    END AS text,
    NOT writer
      AND NOT (NOT adk AND event_type = 'AGENT_COMPLETED')
      AND NOT (
        event_type = 'AGENT_RESPONSE' AND COALESCE(TRIM(summary) != '', FALSE)
      )
      AND TRIM(COALESCE(response, '')) != ''
      AND REGEXP_CONTAINS(RTRIM(response), r"{_SQL_CALL_RE}") AS is_call
  FROM fr_nested
),
fr_scoped AS (
  -- The run is the latest invocation (see _current_invocation).
  SELECT
    *,
    MAX(CASE WHEN eligible THEN 1 ELSE 0 END)
      OVER (PARTITION BY session_id) = 1 AS grouped,
    FIRST_VALUE(invocation) OVER (
      PARTITION BY session_id
      ORDER BY NOT eligible, timestamp DESC
      ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
    ) AS last_invocation,
    MAX(
      CASE WHEN event_type = 'USER_MESSAGE_RECEIVED' THEN timestamp END
    ) OVER (PARTITION BY session_id) AS last_user_message
  FROM (
    SELECT
      *,
      invocation IS NOT NULL AND ids_group AND (
        adk_session
        OR invocation_rows >= 2
        OR event_type IN ('LLM_RESPONSE', 'AGENT_RESPONSE', 'AGENT_COMPLETED')
      ) AS eligible
    FROM (
      SELECT
        *,
        adk_session
          OR MAX(invocation_rows) OVER (PARTITION BY session_id) >= 2
          AS ids_group
      FROM (
        SELECT
          *,
          MAX(CASE WHEN adk THEN 1 ELSE 0 END)
            OVER (PARTITION BY session_id) = 1 AS adk_session,
          CASE
            WHEN invocation IS NOT NULL
            THEN COUNT(*) OVER (PARTITION BY session_id, invocation)
            ELSE 0
          END AS invocation_rows
        FROM fr_text
      )
    )
  )
),
fr_run AS (
  SELECT
    *,
    CASE
      WHEN is_call THEN 'call'
      WHEN text IS NULL OR TRIM(text) = '' THEN 'empty'
      ELSE 'answer'
    END AS kind
  FROM (
    SELECT
      *,
      MIN(CASE WHEN invocation = last_invocation THEN timestamp END)
        OVER (PARTITION BY session_id) AS run_start
    FROM fr_scoped
  )
  WHERE event_type IN ('LLM_RESPONSE', 'AGENT_RESPONSE', 'AGENT_COMPLETED')
    AND CASE
      WHEN grouped THEN invocation = last_invocation
        OR (invocation IS NULL AND timestamp > run_start)
      ELSE last_user_message IS NULL OR timestamp > last_user_message
    END
),
fr_last_turn AS (
  SELECT
    session_id,
    kind,
    text,
    ROW_NUMBER() OVER (
      PARTITION BY session_id ORDER BY timestamp DESC
    ) AS recency
  FROM fr_run
  WHERE event_type IN ('LLM_RESPONSE', 'AGENT_RESPONSE')
    AND kind != 'empty'
    AND NOT nested
),
fr_last_completion AS (
  SELECT
    session_id,
    text,
    ROW_NUMBER() OVER (
      PARTITION BY session_id ORDER BY timestamp DESC
    ) AS recency
  FROM fr_run
  WHERE event_type = 'AGENT_COMPLETED' AND kind = 'answer' AND NOT nested
),
final_responses AS (
  SELECT
    sessions.session_id,
    CASE
      WHEN turn.kind = 'answer' THEN turn.text
      ELSE completion.text
    END AS final_response
  FROM (SELECT DISTINCT session_id FROM fr_rows) AS sessions
  LEFT JOIN fr_last_turn AS turn
    ON turn.session_id = sessions.session_id AND turn.recency = 1
  LEFT JOIN fr_last_completion AS completion
    ON completion.session_id = sessions.session_id
      AND completion.recency = 1
)"""


def _flag(value: Any) -> bool:
  """A BOOL column value as a bool; NULL and unreadable values are False.

  A missing value can arrive as NaN or NaT (for example from a DataFrame),
  and a value can arrive as bytes.
  """
  if value is None:
    return False
  if isinstance(value, bytes):
    value = value.decode("utf-8", "replace")
  if isinstance(value, str):
    return value.strip().lower() == "true"
  try:
    if value != value:  # NaN, NaT
      return False
    return bool(value)
  except (TypeError, ValueError):
    return False


def _str_or_none(value: Any) -> Optional[str]:
  """Returns ``value`` if it is a string, else ``None``.

  The producer writes correlation IDs as strings; any other JSON value
  comes from a malformed row and is ignored.
  """
  return value if isinstance(value, str) else None


def _error_message_or_none(value: Any) -> Optional[str]:
  """Returns an ``error_message`` as text, or ``None`` if it is missing.

  Unlike ``_str_or_none``, this keeps a malformed value (as JSON for a dict
  or list), so that its row still counts as an error. It never raises. The
  JSON is best effort: a Python NaN or infinity inside it is written as
  ``NaN`` or ``Infinity``, which strict JSON readers reject.
  """
  try:
    value = _from_numpy(value)
  except Exception:  # Such as RecursionError: go on with the value as it is.
    pass
  if _is_missing(value):
    return None
  if isinstance(value, bytes):
    return value.decode("utf-8", "replace")
  if isinstance(value, str):
    return value
  for to_text in (_value_text, str):
    try:
      return to_text(value)
    except Exception:  # Too deeply nested, or a value without usable text.
      continue
  return f"<unreadable {type(value).__name__}>"


def _finite_number_or_none(value: Any) -> Optional[float]:
  """Returns a finite number, or ``None`` for anything else, bools included.

  An ``int`` or ``float`` keeps its type and a NumPy scalar becomes the
  matching one. Other real numbers and ``Decimal`` become a ``float``.
  """
  try:
    number = _from_numpy(value)
    if isinstance(number, bool):
      return None
    if not isinstance(number, (int, float)):
      if not isinstance(number, (Decimal, numbers.Real)):
        return None
      number = float(number)
    return number if math.isfinite(number) else None
  except (ValueError, OverflowError, RecursionError):
    return None


def _latency_numbers(value: Any) -> tuple[Optional[float], Optional[float]]:
  """Returns the total and the time to first token of a ``latency_ms`` value.

  A bare number is the total. Each is ``None`` unless it is a finite number.
  """
  # Not _from_numpy: it would walk a whole dict to read two numbers.
  latency_ms = value
  if _is_zero_dimensional_numpy_array(value):
    try:
      latency_ms = value[()]
    except Exception:  # NumPy subclasses can define arbitrary indexing.
      latency_ms = None
  time_to_first_token_ms = None
  if _is_json_text(value, latency_ms):
    try:
      latency_ms = json.loads(latency_ms)
    except (ValueError, RecursionError):
      latency_ms = None
  if isinstance(latency_ms, dict):
    time_to_first_token_ms = latency_ms.get("time_to_first_token_ms")
    latency_ms = latency_ms.get("total_ms")
  return (
      _finite_number_or_none(latency_ms),
      _finite_number_or_none(time_to_first_token_ms),
  )


def _is_bigquery_row(value: Any) -> bool:
  """Returns whether value is a BigQuery Row without importing BigQuery."""
  table_module = sys.modules.get("google.cloud.bigquery.table")
  if table_module is None:
    return False
  row_type = getattr(table_module, "Row", None)
  return isinstance(row_type, type) and isinstance(value, row_type)


def _as_get_mapping(value: Any) -> Any:
  """Returns a mapping that supports ``get``."""
  if callable(getattr(value, "get", None)):
    return value
  try:
    if callable(getattr(value, "keys", None)):
      return dict(value)
    return {key: value[key] for key in value}
  except (TypeError, ValueError, LookupError):
    return None


class EventType(Enum):
  """Standard event types logged by the analytics plugin."""

  USER_MESSAGE_RECEIVED = "USER_MESSAGE_RECEIVED"
  INVOCATION_STARTING = "INVOCATION_STARTING"
  INVOCATION_COMPLETED = "INVOCATION_COMPLETED"
  AGENT_STARTING = "AGENT_STARTING"
  AGENT_COMPLETED = "AGENT_COMPLETED"
  LLM_REQUEST = "LLM_REQUEST"
  LLM_RESPONSE = "LLM_RESPONSE"
  LLM_ERROR = "LLM_ERROR"
  TOOL_STARTING = "TOOL_STARTING"
  TOOL_COMPLETED = "TOOL_COMPLETED"
  TOOL_ERROR = "TOOL_ERROR"
  STATE_DELTA = "STATE_DELTA"
  HITL_CONFIRMATION_REQUEST = "HITL_CONFIRMATION_REQUEST"
  HITL_CREDENTIAL_REQUEST = "HITL_CREDENTIAL_REQUEST"
  HITL_INPUT_REQUEST = "HITL_INPUT_REQUEST"
  HITL_CONFIRMATION_REQUEST_COMPLETED = "HITL_CONFIRMATION_REQUEST_COMPLETED"
  HITL_CREDENTIAL_REQUEST_COMPLETED = "HITL_CREDENTIAL_REQUEST_COMPLETED"
  HITL_INPUT_REQUEST_COMPLETED = "HITL_INPUT_REQUEST_COMPLETED"
  # ADK 2.0 event types (producer: BQ AA Plugin minimum cut, #293).
  AGENT_TRANSFER = "AGENT_TRANSFER"
  EVENT_COMPACTION = "EVENT_COMPACTION"
  AGENT_STATE_CHECKPOINT = "AGENT_STATE_CHECKPOINT"
  TOOL_PAUSED = "TOOL_PAUSED"
  # Workflow-node boundaries — registered now; the producer derives
  # these per #207 (typed-view columns are a #207 follow-up).
  WORKFLOW_NODE_STARTING = "WORKFLOW_NODE_STARTING"
  WORKFLOW_NODE_COMPLETED = "WORKFLOW_NODE_COMPLETED"


@dataclass
class ObjectRef:
  """Reference to an externally stored object."""

  uri: Optional[str] = None
  version: Optional[str] = None
  authorizer: Optional[str] = None
  details: Optional[dict[str, Any]] = None


@dataclass
class ContentPart:
  """A single part of multimodal content."""

  mime_type: Optional[str] = None
  text: Optional[str] = None
  uri: Optional[str] = None
  storage_mode: Optional[str] = None
  object_ref: Optional[ObjectRef] = None
  part_index: Optional[int] = None
  part_attributes: Optional[str] = None


@dataclass
class Span:
  """Represents a single span (event) in a trace.

  Spans form a tree structure via ``parent_span_id`` references.

  A span carries three layers of correlation identifiers:

  1. ``trace_id`` / ``span_id`` / ``parent_span_id``: the producer's
     execution-tree IDs. ``span_id`` and ``parent_span_id`` link rows of
     the events table to each other and drive the tree built by
     ``Trace``. ``span_id`` is not an OpenTelemetry span ID (only the
     root invocation row may reuse the ambient one).
  2. ``otel_trace_id`` / ``otel_span_id``: the ambient OpenTelemetry
     span context captured when the row was written
     (``attributes.otel``, recorded only when the producer runs with
     ``enable_otel_correlation=True``). A best-effort join key into
     Cloud Trace or an ``otel_spans`` table; spans dropped by trace
     sampling have no match.
  3. ``source_event_id``: the ADK ``Event.id`` that produced the row
     (``attributes.adk.source_event_id``, or the legacy top-level
     ``attributes.source_event_id``). It matches entries of the ADK
     span attribute ``gcp.vertex.agent.associated_event_ids``.

  When a span is loaded from a row, each field of layers 2 and 3 is
  ``None`` if none of its sources holds a non-empty string.

  ``is_truncated`` is the producer's row-level flag from the events
  table: True when the producer marked the row as clipped, for example a
  content, attribute or metadata value over its size limit. A row can be
  clipped without the content changing, and key-based redaction can
  leave it False.
  """

  event_type: str
  agent: Optional[str]
  timestamp: datetime
  content: Any = field(default_factory=dict)
  attributes: dict[str, Any] = field(default_factory=dict)
  span_id: Optional[str] = None
  parent_span_id: Optional[str] = None
  latency_ms: Optional[float] = None
  status: Optional[str] = "OK"
  error_message: Optional[str] = None
  content_parts: list[ContentPart] = field(default_factory=list)
  children: list[Span] = field(default_factory=list)
  session_id: Optional[str] = None
  invocation_id: Optional[str] = None
  user_id: Optional[str] = None
  trace_id: Optional[str] = None
  time_to_first_token_ms: Optional[float] = None
  otel_span_id: Optional[str] = None
  otel_trace_id: Optional[str] = None
  source_event_id: Optional[str] = None
  is_truncated: bool = False

  @classmethod
  def from_bigquery_row(cls, row: dict[str, Any]) -> Span:
    """Creates a Span from a BigQuery row dictionary.

    ``content_parts`` accepts an iterable such as a list, tuple, NumPy array,
    or old-style sequence with integer ``__getitem__``. A string, bytes,
    bytearray, mapping, or single BigQuery ``Row`` yields no parts. Each element
    of ``content_parts`` must be a mapping or BigQuery ``Row`` to become a part.
    Other elements, including custom records, pandas Series, and strings, are
    skipped silently. For a get-only record, build a dictionary of part fields,
    such as ``{"text": record.get("text")}``; use ``.to_dict()`` for a pandas
    Series. A part's ``object_ref`` may be a mapping or BigQuery ``Row``. An
    empty mapping or ``Row``, ``None``, NaN, or pandas ``NA`` gives
    ``object_ref=None``. A mapping without callable ``.get`` is read through
    ``dict(...)`` when its ``keys()`` is callable; otherwise, it is copied key
    by key from iteration. If that copy raises ``TypeError``, ``ValueError``, or
    a ``LookupError`` (such as ``KeyError`` or ``IndexError``), the part is
    skipped or its ``object_ref`` is set to ``None``. Other copy errors, such as
    ``StopIteration`` or ``RuntimeError`` from a per-key lookup, propagate. A
    mapping with callable ``.get`` is used as is, so errors from its ``.get``
    propagate. For an old-style ``content_parts`` sequence, ``IndexError`` or
    ``StopIteration`` from ``__getitem__`` ends iteration, while other errors
    such as ``KeyError`` propagate.
    """
    row_content = row.get("content")
    content = _from_numpy(row_content)
    if _is_json_text(row_content, content):
      try:
        content = _loads_row_content(content)
      except (ValueError, TypeError, RecursionError):
        content = {"raw": content}
    if _is_missing(content):
      content = {}

    attributes = _decode_row_attributes(row.get("attributes"))

    # Correlation IDs (#312). A column projected by a per-event view wins
    # over the raw ``attributes`` JSON written by the producer.
    attrs = attributes if isinstance(attributes, dict) else {}
    otel_dict = attrs.get("otel")
    if not isinstance(otel_dict, dict):
      otel_dict = {}
    adk_dict = attrs.get("adk")
    if not isinstance(adk_dict, dict):
      adk_dict = {}
    otel_span_id = (
        _str_or_none(row.get("otel_span_id"))
        or _str_or_none(otel_dict.get("span_id"))
        or None
    )
    otel_trace_id = (
        _str_or_none(row.get("otel_trace_id"))
        or _str_or_none(otel_dict.get("trace_id"))
        or None
    )
    source_event_id = (
        _str_or_none(row.get("source_event_id"))
        or _str_or_none(adk_dict.get("source_event_id"))
        or _str_or_none(attrs.get("source_event_id"))
        or None
    )

    latency_ms, time_to_first_token_ms = _latency_numbers(row.get("latency_ms"))

    parts_raw = row.get("content_parts", [])
    content_parts = []
    if not isinstance(
        parts_raw, (str, bytes, bytearray, collections.abc.Mapping)
    ) and not _is_bigquery_row(parts_raw):
      try:
        parts_iter = iter(parts_raw)
      except TypeError:
        parts_iter = iter(())
      for p in parts_iter:
        if not isinstance(p, collections.abc.Mapping) and not _is_bigquery_row(
            p
        ):
          continue
        p = _as_get_mapping(p)
        if p is None:
          continue
        obj_ref = None
        obj_ref_raw = p.get("object_ref")
        if (
            isinstance(obj_ref_raw, collections.abc.Mapping)
            or _is_bigquery_row(obj_ref_raw)
        ) and obj_ref_raw:
          obj_ref_mapping = _as_get_mapping(obj_ref_raw)
          if obj_ref_mapping:
            obj_ref = ObjectRef(
                uri=obj_ref_mapping.get("uri"),
                version=obj_ref_mapping.get("version"),
                authorizer=obj_ref_mapping.get("authorizer"),
                details=obj_ref_mapping.get("details"),
            )
        content_parts.append(
            ContentPart(
                mime_type=p.get("mime_type"),
                text=p.get("text"),
                uri=p.get("uri"),
                storage_mode=p.get("storage_mode"),
                object_ref=obj_ref,
                part_index=p.get("part_index"),
                part_attributes=p.get("part_attributes"),
            )
        )

    return cls(
        event_type=_row_event_type(row.get("event_type")),
        agent=_str_or_none(row.get("agent")),
        timestamp=row.get("timestamp", datetime.now(timezone.utc)),
        content=content,
        attributes=attributes,
        span_id=_str_or_none(row.get("span_id")),
        parent_span_id=_str_or_none(row.get("parent_span_id")),
        latency_ms=latency_ms,
        status=_str_or_none(row.get("status", "OK")),
        error_message=_error_message_or_none(row.get("error_message")),
        content_parts=content_parts,
        session_id=_str_or_none(row.get("session_id")),
        invocation_id=_str_or_none(row.get("invocation_id")),
        user_id=_str_or_none(row.get("user_id")),
        trace_id=_str_or_none(row.get("trace_id")),
        time_to_first_token_ms=time_to_first_token_ms,
        otel_span_id=otel_span_id,
        otel_trace_id=otel_trace_id,
        source_event_id=source_event_id,
        is_truncated=_flag(row.get("is_truncated")),
    )

  @property
  def has_error(self) -> bool:
    """Returns True if this span indicates an error.

    Uses the canonical error detection predicate: the event type
    ends with ``_ERROR``, the ``error_message`` is neither blank nor a
    missing-value placeholder, or the ``status`` column is ``'ERROR'``.
    """
    return (
        isinstance(self.event_type, str) and self.event_type.endswith("_ERROR")
    ) or has_error_signal(self.status, self.error_message)

  @property
  def _event_type_text(self) -> str:
    """Returns the event type text, or the loader's unknown-type default."""
    return _event_type_of(self)

  @property
  def is_error(self) -> bool:
    """Returns True if this span represents an error.

    Uses the canonical predicate: event type ends with ``_ERROR``,
    ``error_message`` is neither blank nor a missing-value placeholder,
    or ``status`` is ``'ERROR'``.
    """
    return self.has_error

  @property
  def subtree_has_error(self) -> bool:
    """Returns True if this span or any descendant has an error."""
    if self.has_error:
      return True
    return any(c.subtree_has_error for c in self.children)

  @property
  def failure_context(self) -> Optional[str]:
    """Returns a concise failure description if this span errored.

    Combines the event_type, tool name (if applicable), and the
    error_message into a single string for quick debugging.
    """
    if not self.is_error:
      return None
    parts = [self._event_type_text]
    if self.tool_name:
      parts.append(f"tool={self.tool_name}")
    if self.error_message:
      parts.append(self.error_message[:200])
    return " | ".join(parts)

  @property
  def tool_name(self) -> Optional[str]:
    """Returns the tool name for tool-related events.

    Populated only for ``TOOL_STARTING``, ``TOOL_COMPLETED``,
    ``TOOL_ERROR``, and ``HITL_*`` event types where the plugin
    writes the tool name into ``content.tool``. Returns ``None``
    for any other event type, even if ``content`` happens to
    carry a ``"tool"`` key — callers rely on this attribute
    meaning "this span invoked a tool."
    """
    event_type = self._event_type_text
    if event_type not in (
        "TOOL_STARTING",
        "TOOL_COMPLETED",
        "TOOL_ERROR",
    ) and not event_type.startswith("HITL_"):
      return None
    content = (
        self.content
        if isinstance(self.content, collections.abc.Mapping)
        else {}
    )
    tool = content.get("tool")
    return tool if tool else None

  @property
  def label(self) -> str:
    """Returns a human-readable label for this span."""
    event_type = self._event_type_text
    parts = [event_type]
    content = (
        self.content
        if isinstance(self.content, collections.abc.Mapping)
        else {}
    )
    if self.agent:
      parts.append(f"[{self.agent}]")

    # Add contextual detail
    if event_type in ("TOOL_STARTING", "TOOL_COMPLETED", "TOOL_ERROR"):
      tool = content.get("tool", "")
      if tool:
        parts.append(f"({tool})")
    elif event_type == "LLM_REQUEST":
      model = self.attributes.get("model", "")
      if model:
        parts.append(f"({model})")
    elif event_type.startswith("HITL_"):
      tool = content.get("tool", "")
      if tool:
        parts.append(f"({tool})")
    elif event_type == "STATE_DELTA":
      pass  # No extra detail needed in label

    if self.is_error:
      parts.append("ERROR")

    return " ".join(parts)

  @property
  def summary(self) -> str:
    """Returns a brief content summary for display."""
    content = (
        self.content
        if isinstance(self.content, collections.abc.Mapping)
        else {}
    )
    if self.error_message:
      return self.error_message[:120]
    event_type = self._event_type_text

    # HITL events: show tool name and args/result
    if event_type.startswith("HITL_"):
      tool = content.get("tool", "")
      if event_type.endswith("_COMPLETED"):
        result = content.get("result", "")
        text = f"{tool}: {result}" if tool else str(result)
      else:
        args = content.get("args", "")
        text = f"{tool}: {args}" if tool else str(args)
      if len(text) > 120:
        return text[:117] + "..."
      return text

    # STATE_DELTA: show keys changed
    # Plugin stores state delta in attributes.state_delta; fall back to
    # content.delta and then content itself for older formats.
    if event_type == "STATE_DELTA":
      delta = (self.attributes or {}).get("state_delta")
      if not delta:
        delta = content.get("delta")
      if not delta:
        delta = self.content
      if isinstance(delta, dict):
        keys = list(delta.keys())
        if keys:
          text = f"keys: {', '.join(keys)}"
          if len(text) > 120:
            return text[:117] + "..."
          return text
      return ""

    if isinstance(self.content, collections.abc.Mapping):
      text = ""
      empty_types = (str, list, tuple, collections.abc.Mapping)
      for key in ("text_summary", "response", "text", "raw"):
        value = content.get(key)
        if isinstance(value, empty_types) and not value:
          continue
        if _is_plain_empty_numpy_array(value):
          continue
        # The reader for error text also fits here: it gives None for a
        # missing value and never raises.
        text = _error_message_or_none(value) or ""
        if text:
          break
    else:
      text = _value_text(self.content) if not _is_missing(self.content) else ""
    text = _unwrap_text_field(text)
    if not text and self.content_parts:
      for p in self.content_parts:
        if p.text:
          text = p.text
          break
        p_uri = p.uri
        if not p_uri and p.object_ref:
          p_uri = p.object_ref.uri
        if p_uri:
          text = f"[{p.mime_type or 'file'}] {p_uri}"
          break

    if len(text) > 120:
      return text[:117] + "..."
    return text


def _build_span_tree(spans: Sequence[Span]) -> list[Span]:
  """Link spans by ``parent_span_id`` and return their roots."""
  by_id: dict[str, Span] = {}
  for span in spans:
    if span.span_id:
      by_id[span.span_id] = span
    span.children = []

  roots: list[Span] = []
  for span in spans:
    parent = span.parent_span_id
    if parent and parent in by_id:
      by_id[parent].children.append(span)
    else:
      roots.append(span)
  return roots


_TIME_WINDOW_RE = re.compile(r"^(\d+)([mhd])$")


def _parse_time_window(window: str) -> datetime:
  """Parse a relative time window into an absolute start time.

  Args:
      window: String like ``'30m'``, ``'1h'``, ``'7d'``.

  Returns:
      ``datetime`` representing *now - window*.

  Raises:
      ValueError: If the format is unrecognised.
  """
  match = _TIME_WINDOW_RE.match(window.strip().lower())
  if not match:
    raise ValueError(
        f"Invalid time window: {window!r}. "
        f"Expected format: Xm, Xh, or Xd "
        f"(e.g. '30m', '1h', '7d')."
    )
  value = int(match.group(1))
  unit = match.group(2)
  if unit == "m":
    delta = timedelta(minutes=value)
  elif unit == "h":
    delta = timedelta(hours=value)
  else:  # "d"
    delta = timedelta(days=value)
  return datetime.now(timezone.utc) - delta


def _validated_filter_pin(name: str, value: Any) -> Any:
  """Validate one TraceFilter scalar pin (tri-state, exact string).

  Applied on every attribute write AND again at the SQL boundary,
  because ``vars(filt)`` writes bypass ``__setattr__`` and would
  otherwise bind a non-string (e.g. the UNSET sentinel) as a STRING
  query parameter that fails at submission.
  """
  if not (value is None or value is SQL_NULL or isinstance(value, str)):
    raise TypeError(
        f"TraceFilter.{name} must be a string, None (unfiltered),"
        " or SQL_NULL."
    )
  if isinstance(value, str):
    value = _exact_str(value)
  return value


def _validated_import_version_pin(value: Any) -> Optional[str]:
  """Validate the TraceFilter ``import_version`` pin (two-state).

  Same boundary rule as ``_validated_filter_pin``: revalidated at the
  SQL boundary because ``vars(filt)`` writes bypass ``__setattr__``.
  Two-state (no SQL_NULL): the mirror column is REQUIRED, so "pinned
  to NULL" selects nothing meaningful and stays unrepresentable.
  """
  if value is None:
    return None
  if not isinstance(value, str):
    raise TypeError("TraceFilter.import_version must be a string or None.")
  return _exact_str(value)


def _is_unaddressable_label_key(key: str) -> bool:
  """True if BigQuery JSONPath cannot encode this member key.

  Live-verified grammar: a run of consecutive backslashes immediately
  before a double quote or at the end of the key is invalid only when
  the run length is odd — even runs parse and match (verified through
  length 4 in both contexts). Interior backslash runs not adjacent to
  a quote are always literal.
  """
  i, n = 0, len(key)
  while i < n:
    if key[i] == "\\":
      start = i
      while i < n and key[i] == "\\":
        i += 1
      if (i - start) % 2 == 1 and (i == n or key[i] == '"'):
        return True
    else:
      i += 1
  return False


def _jsonpath_member_segment(key: str) -> str:
  """Encode a label key as a quoted JSONPath member segment.

  Label keys are user data: dots, brackets, quotes, or an empty key
  must select the literal member instead of changing the path
  structure, so every key is wrapped in double quotes and appended to
  ``$.custom_tags.`` as one segment.

  BigQuery's JSONPath grammar is NOT JSON-string escaping (all
  verified against live BigQuery): inside a quoted member only the
  double quote is escaped (``\\"``); backslashes — single, doubled,
  or leading — are matched literally, so doubling them silently
  matches nothing.

  That grammar leaves some key shapes unrepresentable: an
  odd-length run of backslashes immediately before a double quote or
  at the end of the key merges with the following quote and BigQuery
  aborts with ``Invalid token in JSONPath`` (even-length runs parse
  and match). Those keys are rejected here — and earlier, at
  filter-label validation — instead of submitting a query that
  errors.

  Raises:
      ValueError: If the key contains an odd-length backslash run
          immediately before a double quote or at the end of the key.
  """
  if _is_unaddressable_label_key(key):
    raise ValueError(
        f"Custom label key {key!r} cannot be addressed by BigQuery"
        " JSONPath: an odd-length backslash run immediately before a"
        " double quote or at the end of the key has no valid"
        " quoted-member encoding."
    )
  escaped = key.replace('"', '\\"')
  return f'"{escaped}"'


@dataclass
class TraceFilter:
  """Filtering criteria for listing traces.

  All fields are optional. When multiple fields are set they
  are combined with AND logic.

  The identity/scope dimensions ``user_id``, ``root_agent_name``, and
  ``experiment_id`` are three-state (issue #359): ``None`` leaves the
  dimension unfiltered (legacy behavior), the :data:`SQL_NULL`
  sentinel matches only rows where the dimension is SQL ``NULL``, and
  a string — including the empty string — matches by equality.

  ``import_version`` pins the top-level ``import_version`` column that
  EvalBench ``materialize`` stamps on every published mirror row
  (#464): retained native versions share the real ADK ``session_id``
  and the job-scoped ``experiment_id``, so only this column separates
  them. Set it only against mirror tables — the production ADK
  ``agent_events`` table has no such column, and the pinned query
  fails there instead of silently widening.
  """

  start_time: Optional[datetime] = None
  end_time: Optional[datetime] = None
  agent_id: Optional[str] = None
  user_id: _FilterPin = None
  session_ids: Optional[list[str]] = None
  experiment_id: _FilterPin = None
  has_error: Optional[bool] = None
  error_type: Optional[str] = None
  custom_labels: Optional[dict[str, str]] = None
  min_latency_ms: Optional[float] = None
  max_latency_ms: Optional[float] = None
  event_types: Optional[list[str]] = None
  tool_origin: Optional[str] = None
  root_agent_name: _FilterPin = None
  limit: int = 100
  import_version: Optional[str] = None

  def __setattr__(self, name: str, value: Any) -> None:
    # Validated on every write, not just construction: the filter is
    # mutable, and a post-construction `f.user_id = UNSET` would
    # otherwise bind the sentinel object as an equality query
    # parameter. UNSET (and any foreign value) belongs to the
    # selector surface.
    if name in ("user_id", "root_agent_name", "experiment_id"):
      value = _validated_filter_pin(name, value)
    if name == "custom_labels" and value is not None:
      # Direct filter labels feed JSONPath construction; a str
      # subclass overriding replace() could redirect the selected
      # member, so keys and values are copied to exact built-in
      # strings (with post-normalization duplicate detection) and
      # stored in a validating mutable dict so ordinary in-place
      # writes stay checked while dict-style mutation keeps working.
      # Skip rewrapping when the assigned value IS this field's
      # current validating container: augmented assignment (|=)
      # stores the returned self back through here, and copying it
      # would detach existing aliases and make repeated updates
      # quadratic. Externally assigned containers are still copied.
      if value is not getattr(self, "custom_labels", None):
        value = _ValidatedLabels(_normalized_filter_labels(value))
    if name == "session_ids" and value is not None:
      # Same identity-skip as custom_labels, for += on the list.
      if value is not getattr(self, "session_ids", None):
        value = _normalized_session_ids(value)
    if name == "event_types" and value is not None:
      value = _normalized_event_types(value)
    if name == "import_version":
      value = _validated_import_version_pin(value)
    object.__setattr__(self, name, value)

  @classmethod
  def from_cli_args(
      cls,
      last: str | None = None,
      agent_id: str | None = None,
      session_id: str | None = None,
      user_id: str | None = None,
      has_error: bool | None = None,
      custom_labels: dict[str, str] | None = None,
      limit: int = 100,
  ) -> "TraceFilter":
    """Build a ``TraceFilter`` from CLI-style arguments.

    Parses ``--last`` time windows (e.g. ``'1h'`` means
    *start_time = now - 1 hour*).  Also used by the Remote
    Function dispatch layer to convert params JSON into a
    filter.

    Supported ``last`` formats: ``Xm`` (minutes), ``Xh``
    (hours), ``Xd`` (days).

    Args:
        last: Relative time window string.
        agent_id: Filter to a specific agent.
        session_id: Filter to a single session.
        user_id: Filter to a specific user.
        has_error: If set, filter by error presence.
        custom_labels: Filter by custom_tags key-value pairs
            written via ``BigQueryLoggerConfig.custom_tags``.
        limit: Maximum number of traces to return.

    Returns:
        A configured ``TraceFilter``.

    Raises:
        ValueError: If *last* has an unrecognised format.
    """
    start_time = None
    if last is not None:
      start_time = _parse_time_window(last)
    session_ids = [session_id] if session_id else None
    return cls(
        start_time=start_time,
        agent_id=agent_id,
        user_id=user_id,
        session_ids=session_ids,
        has_error=has_error,
        custom_labels=custom_labels,
        limit=limit,
    )

  def to_sql_conditions(self) -> tuple[str, list]:
    """Converts filter to SQL WHERE clauses and query parameters.

    Event types match stored values literally, including empty strings and
    ``"UNKNOWN"``.

    Returns:
        Tuple of (SQL conditions string, list of BQ query params).
    """
    from google.cloud import bigquery

    conditions = []
    params = []

    if self.start_time:
      conditions.append("timestamp >= @start_time")
      params.append(
          bigquery.ScalarQueryParameter(
              "start_time",
              "TIMESTAMP",
              self.start_time,
          )
      )
    if self.end_time:
      conditions.append("timestamp <= @end_time")
      params.append(
          bigquery.ScalarQueryParameter(
              "end_time",
              "TIMESTAMP",
              self.end_time,
          )
      )
    if self.agent_id:
      conditions.append("agent = @agent_id")
      params.append(
          bigquery.ScalarQueryParameter(
              "agent_id",
              "STRING",
              self.agent_id,
          )
      )
    # Boundary revalidation: __dict__-level writes bypass __setattr__,
    # and a foreign value must not reach parameter construction.
    user_id = _validated_filter_pin("user_id", self.user_id)
    root_agent_name = _validated_filter_pin(
        "root_agent_name", self.root_agent_name
    )
    experiment_id = _validated_filter_pin("experiment_id", self.experiment_id)
    if user_id is SQL_NULL:
      conditions.append("user_id IS NULL")
    elif user_id is not None:
      conditions.append("user_id = @user_id")
      params.append(
          bigquery.ScalarQueryParameter(
              "user_id",
              "STRING",
              user_id,
          )
      )
    # Normalize BEFORE testing truthiness: a falsey container
    # subclass injected through vars(filt) could hide real contents
    # from an `if self.session_ids` check and silently emit an
    # unfiltered predicate. The normalizers read real storage through
    # trusted descriptors, so the snapshot's truthiness is honest.
    session_ids = (
        _normalized_session_ids(self.session_ids)
        if self.session_ids is not None
        else None
    )
    if session_ids:
      conditions.append("session_id IN UNNEST(@session_ids)")
      params.append(
          bigquery.ArrayQueryParameter(
              "session_ids",
              "STRING",
              session_ids,
          )
      )
    if self.has_error is True:
      conditions.append(ERROR_SQL_PREDICATE)
    elif self.has_error is False:
      conditions.append(NO_ERROR_SQL_PREDICATE)
    if self.error_type:
      conditions.append("error_message LIKE @error_type")
      params.append(
          bigquery.ScalarQueryParameter(
              "error_type",
              "STRING",
              f"%{self.error_type}%",
          )
      )
    if self.min_latency_ms is not None:
      conditions.append(
          "CAST(JSON_VALUE(latency_ms, '$.total_ms')"
          " AS FLOAT64) >= @min_latency_ms"
      )
      params.append(
          bigquery.ScalarQueryParameter(
              "min_latency_ms",
              "FLOAT64",
              self.min_latency_ms,
          )
      )
    if self.max_latency_ms is not None:
      conditions.append(
          "CAST(JSON_VALUE(latency_ms, '$.total_ms')"
          " AS FLOAT64) <= @max_latency_ms"
      )
      params.append(
          bigquery.ScalarQueryParameter(
              "max_latency_ms",
              "FLOAT64",
              self.max_latency_ms,
          )
      )
    if experiment_id is SQL_NULL:
      conditions.append("JSON_VALUE(attributes, '$.experiment_id') IS NULL")
    elif experiment_id is not None:
      conditions.append(
          "JSON_VALUE(attributes, '$.experiment_id')" " = @experiment_id"
      )
      params.append(
          bigquery.ScalarQueryParameter(
              "experiment_id",
              "STRING",
              experiment_id,
          )
      )
    # Same normalize-before-truthiness rule as session_ids: the
    # trusted snapshot also revalidates low-level mutation (e.g.
    # dict.__setitem__ bypassing the validating subclass).
    labels = (
        _normalized_filter_labels(self.custom_labels)
        if self.custom_labels is not None
        else None
    )
    if labels:
      for i, (key, value) in enumerate(labels.items()):
        param_key = f"label_key_{i}"
        param_val = f"label_val_{i}"
        conditions.append(
            f"JSON_VALUE(attributes,"
            f" CONCAT('$.custom_tags.', @{param_key}))"
            f" = @{param_val}"
        )
        params.append(
            bigquery.ScalarQueryParameter(
                param_key, "STRING", _jsonpath_member_segment(key)
            )
        )
        params.append(bigquery.ScalarQueryParameter(param_val, "STRING", value))
    # Same normalize-before-truthiness rule as session_ids and
    # custom_labels (PR #371 review round 8, P2-5): the SQL boundary
    # re-reads real storage through trusted paths so a lying
    # container cannot erase or rewrite the predicate.
    event_types = (
        _normalized_event_types(self.event_types)
        if self.event_types is not None
        else None
    )
    if event_types:
      conditions.append("event_type IN UNNEST(@event_types)")
      params.append(
          bigquery.ArrayQueryParameter(
              "event_types",
              "STRING",
              event_types,
          )
      )
    if self.tool_origin:
      conditions.append("JSON_VALUE(content, '$.tool_origin') = @tool_origin")
      params.append(
          bigquery.ScalarQueryParameter(
              "tool_origin",
              "STRING",
              self.tool_origin,
          )
      )
    if root_agent_name is SQL_NULL:
      conditions.append("JSON_VALUE(attributes, '$.root_agent_name') IS NULL")
    elif root_agent_name is not None:
      conditions.append(
          "JSON_VALUE(attributes, '$.root_agent_name')" " = @root_agent_name"
      )
      params.append(
          bigquery.ScalarQueryParameter(
              "root_agent_name",
              "STRING",
              root_agent_name,
          )
      )
    import_version = _validated_import_version_pin(self.import_version)
    if import_version is not None:
      conditions.append("import_version = @import_version")
      params.append(
          bigquery.ScalarQueryParameter(
              "import_version",
              "STRING",
              import_version,
          )
      )

    params.append(
        bigquery.ScalarQueryParameter(
            "trace_limit",
            "INT64",
            self.limit,
        )
    )

    where = " AND ".join(conditions) if conditions else "TRUE"
    return where, params

  def snapshot(self) -> "TraceFilter":
    """Fully detached copy: later mutation of this filter (or its
    container fields) cannot affect queries built from the snapshot.

    A shallow ``dataclasses.replace`` is not enough — plain list
    fields like ``event_types`` would stay aliased, and an
    ``ArrayQueryParameter`` holds its list by reference until job
    submission (PR #371 review round 4, P1-6).
    """
    import dataclasses as _dataclasses

    # Trusted reads (PR #371 review round 5, P1-5): public
    # list()/dict() iteration would re-open the lying-container
    # bypass — a hostile subclass injected through vars(filt) could
    # present empty contents and erase filters from the snapshot.
    session_ids = self.session_ids
    if isinstance(session_ids, (list, tuple)):
      session_ids = _trusted_sequence_snapshot(session_ids)
    custom_labels = self.custom_labels
    if isinstance(custom_labels, dict):
      custom_labels = dict(dict.items(custom_labels))
    event_types = self.event_types
    if isinstance(event_types, (list, tuple)):
      event_types = _trusted_sequence_snapshot(event_types)
    elif event_types is not None:
      # __setattr__ validation only admits list/tuple; anything else
      # was injected past the guards and is rejected closed rather
      # than iterated (PR #371 review round 6, P2-9).
      raise TypeError(
          "TraceFilter.event_types must be a list of strings or None."
      )
    return _dataclasses.replace(
        self,
        session_ids=session_ids,
        custom_labels=custom_labels,
        event_types=event_types,
    )

  def to_query_fragments(self, alias: str = "e") -> tuple[str, str, list]:
    """Session WHERE, row-scope WHERE, and parameters from ONE snapshot.

    ``to_sql_conditions()`` and ``row_scope_where()`` read the mutable
    filter separately; a mutation between the two calls could leave
    the candidate CTE pinned while the outer row fetch degrades to
    ``TRUE`` and admits foreign scopes. Both fragments and the
    parameters derive from one :meth:`snapshot`.
    """
    detached = self.snapshot()
    where, params = detached.to_sql_conditions()
    row_where = detached.row_scope_where(alias=alias)
    return where, row_where, params

  def row_scope_where(self, alias: str = "e") -> str:
    """Alias-qualified row-scope predicates for the outer row fetch.

    Issue #359: ``to_sql_conditions()`` selects candidate SESSIONS;
    the composite anchor join then fetches every anchored row, so
    caller-selected scope (custom labels and experiment) must be
    re-applied to the fetched rows or a reused session id merges
    foreign evaluation passes into one trace.

    Label semantics, per the live-data characterization recorded on
    issue #361: a pinned label ``k=v`` admits rows whose ``k`` equals
    ``v`` and rows carrying NO custom-tag payload at all (fully
    untagged shared conversation rows) — preserving complete-trace
    semantics (R6) within the selected scope. A row that has OTHER
    tags but lacks ``k`` belongs to a different pass and is excluded:
    missing one key does not make a tagged row shared (PR #371
    review, P1-1). The emitted fragment reuses the query parameters
    that
    ``to_sql_conditions()`` already declares (``@experiment_id``,
    ``@label_key_N``/``@label_val_N``), so both must be rendered into
    the same query.

    Args:
        alias: Table alias of the outer event-row fetch.

    Returns:
        A SQL boolean expression (``TRUE`` when no row-scope
        dimension is pinned).
    """
    conditions = []
    untagged = (
        f"COALESCE(TO_JSON_STRING(JSON_QUERY({alias}.attributes,"
        " '$.custom_tags')), 'null') IN ('null', '{}')"
    )
    experiment_id = _validated_filter_pin("experiment_id", self.experiment_id)
    if experiment_id is SQL_NULL:
      # No row predicate (PR #371 review round 6, P1-4): restricting
      # the fetch to NULL-experiment rows would erase the non-NULL
      # context needed to classify shared untagged NULL rows, letting
      # them masquerade as a genuine empty NULL scope. The slot-level
      # scope predicate selects NULL-experiment scopes after
      # classification over the full identity context.
      pass
    elif experiment_id is not None:
      # NULL-experiment rows are shared conversation rows only when
      # they carry no tag payload; a tagged NULL-experiment row is a
      # genuine NULL-scope pass and stays out of e1 reads (symmetric
      # with _scope_subgroups).
      conditions.append(
          f"(JSON_VALUE({alias}.attributes, '$.experiment_id')"
          " = @experiment_id"
          f" OR (JSON_VALUE({alias}.attributes, '$.experiment_id')"
          f" IS NULL AND {untagged}))"
      )
    labels = (
        _normalized_filter_labels(self.custom_labels)
        if self.custom_labels is not None
        else None
    )
    if labels:
      # Untagged shared rows appear as a missing custom_tags member,
      # an explicit JSON null, or an empty object — IS NULL alone
      # misses the latter two (verified against live BigQuery).
      for i in range(len(labels)):
        conditions.append(
            f"(JSON_VALUE({alias}.attributes,"
            f" CONCAT('$.custom_tags.', @label_key_{i}))"
            f" = @label_val_{i}"
            f" OR {untagged})"
        )
    # A published mirror row carries the version pin in a REQUIRED
    # top-level column, so unlike experiment/label predicates there is
    # no shared-row escape hatch: rows of another retained version are
    # never this version's rows (#464).
    if _validated_import_version_pin(self.import_version) is not None:
      conditions.append(f"{alias}.import_version = @import_version")
    return " AND ".join(conditions) if conditions else "TRUE"


class _PinSentinel:
  """Singleton marker for selector/filter pin states (issue #359).

  ``None`` is ambiguous for identity dimensions: a resolved candidate
  can legitimately carry SQL ``NULL`` in ``user_id``,
  ``root_agent_name``, or ``experiment_id``, so "not pinned" and
  "pinned to NULL" need distinct representations. These sentinels are
  identity-compared (``is``) and survive ``copy``, ``deepcopy``, and
  ``pickle`` — a clone would silently change pin semantics (an
  ``UNSET`` clone reads as a concrete equality pin, an ``SQL_NULL``
  clone stops emitting ``IS NULL``).
  """

  __slots__ = ("_name",)

  def __init__(self, name: str) -> None:
    # One-shot: __setattr__ raises, but a direct second __init__ call
    # would rewrite process-global display state through
    # object.__setattr__; reject it, and validate the canonical name
    # so a first call can never install a foreign value either.
    try:
      object.__getattribute__(self, "_name")
    except AttributeError:
      pass
    else:
      raise TypeError("Pin sentinels are immutable.")
    if type(name) is not str or name not in ("UNSET", "SQL_NULL"):
      raise ValueError("Unknown pin sentinel name.")
    object.__setattr__(self, "_name", name)

  def __setattr__(self, name: str, value: Any) -> None:
    # Pickle restoration and wire encoding are derived from singleton
    # identity, but a writable display name would still let one write
    # confuse process-global diagnostics.
    raise AttributeError("Pin sentinels are immutable.")

  def __delattr__(self, name: str) -> None:
    raise AttributeError("Pin sentinels are immutable.")

  def __repr__(self) -> str:
    return self._name

  def __copy__(self) -> "_PinSentinel":
    return self

  def __deepcopy__(self, memo: dict) -> "_PinSentinel":
    return self

  def __reduce__(self) -> tuple[Any, tuple[str]]:
    return (_resolve_pin_sentinel, (_pin_sentinel_name(self),))


class _UnsetType(_PinSentinel):
  """Type of :data:`UNSET` — valid only on the selector surface."""


class _SqlNullType(_PinSentinel):
  """Type of :data:`SQL_NULL` — valid only on the filter surface."""


UNSET = _UnsetType("UNSET")
"""Selector pin state: this dimension is not pinned at all."""

SQL_NULL = _SqlNullType("SQL_NULL")
"""Filter pin state: match only rows where this dimension is SQL NULL."""


def _resolve_pin_sentinel(name: str) -> _PinSentinel:
  """Resolve a pickled sentinel back to its module singleton."""
  return {"UNSET": UNSET, "SQL_NULL": SQL_NULL}[name]


def _pin_sentinel_name(sentinel: _PinSentinel) -> str:
  """Canonical sentinel name derived from singleton identity.

  Pickle and wire encodings must not trust mutable display state;
  only the two module singletons have names.
  """
  if sentinel is UNSET:
    return "UNSET"
  if sentinel is SQL_NULL:
    return "SQL_NULL"
  raise ValueError("Unknown pin sentinel.")


def _exact_str(value: str) -> str:
  """Copy a ``str`` (or subclass) into an exact built-in ``str``.

  ``str`` subclasses can override ``__eq__``/``__hash__``/``__ne__``,
  and identity comparison, deduplication, and mirror validation must
  never run on caller-controlled semantics. ``str.join`` copies the
  character data through internal APIs without invoking any subclass
  hook.

  Surrogate code units are rejected: Python distinguishes an astral
  scalar from the equivalent explicit high+low surrogate string, but
  JSON escaping maps both to the same wire bytes, so two distinct
  accepted scopes would collapse into one signature and retry
  selector after a round trip. Such strings are also not
  representable in BigQuery, so no real identity can contain them.

  Raises:
      ValueError: If the string contains surrogate code units.
  """
  copied = value if type(value) is str else "".join((value,))
  try:
    copied.encode("utf-8")
  except UnicodeEncodeError as exc:
    raise ValueError(
        "Identity-contract strings must not contain surrogate code"
        " units; they cannot round-trip through JSON or BigQuery"
        " without collapsing distinct values."
    ) from exc
  return copied


def _validated_label_item(key: Any, value: Any) -> tuple[str, str]:
  """Validate and normalize one filter-label key/value pair.

  Keys that BigQuery JSONPath cannot address (trailing backslash or
  backslash-before-quote) are rejected here so the failure happens at
  assignment time instead of aborting the query at submission.
  """
  if not isinstance(key, str) or not isinstance(value, str):
    raise TypeError(
        "TraceFilter.custom_labels keys and values must be strings."
    )
  key = _exact_str(key)
  if _is_unaddressable_label_key(key):
    raise ValueError(
        f"Custom label key {key!r} cannot be addressed by BigQuery"
        " JSONPath: an odd-length backslash run immediately before a"
        " double quote or at the end of the key has no valid"
        " quoted-member encoding."
    )
  return key, _exact_str(value)


class _NonStringOperand:
  """Marker: a read/removal operand that can never match stored data.

  Hash and equality are identity-based, so delegating it to the
  native dict/list method produces the method's own miss behavior
  (False/0/KeyError/ValueError) and native arity validation without
  invoking any caller-controlled hook — including ``__repr__``, which
  this class overrides so even error formatting stays safe.
  """

  __slots__ = ()

  def __repr__(self) -> str:
    return "<non-string operand>"


_NON_STRING_OPERAND = _NonStringOperand()

# Trusted type descriptors: attribute access on a class consults its
# metaclass, so hostile metaclass properties could hijack __name__,
# __mro__, or hash-slot reads. These getset descriptors bypass the
# metaclass entirely.
_TYPE_NAME = type.__dict__["__name__"]
_TYPE_MRO = type.__dict__["__mro__"]
_TYPE_DICT = type.__dict__["__dict__"]


def _safe_type_name(obj: Any) -> str:
  """Real class name of ``obj`` without metaclass attribute hooks."""
  return _TYPE_NAME.__get__(type(obj))


def _class_hash_slot(tp: type) -> Any:
  """Resolve ``__hash__`` along the real MRO without metaclass hooks."""
  for klass in _TYPE_MRO.__get__(tp):
    class_dict = _TYPE_DICT.__get__(klass)
    if "__hash__" in class_dict:
      return class_dict["__hash__"]
  return None


# Hash slots that can never fail or run caller code when invoked by
# the native dict. A class hash slot being non-None does NOT prove an
# instance is hashable (a tuple holding a list and a writable
# memoryview both fail when actually hashed), and custom __hash__
# implementations are caller code; only these unconditional builtin
# slots may reach native hashing.
# Tuple + identity comparison: frozenset membership would hash (and
# possibly compare) the foreign slot object itself, executing caller
# code during classification.
_UNCONDITIONAL_HASH_SLOTS = tuple(
    slot
    for slot in (
        object.__dict__.get("__hash__"),
        int.__dict__.get("__hash__"),
        float.__dict__.get("__hash__"),
        complex.__dict__.get("__hash__"),
        bytes.__dict__.get("__hash__"),
        frozenset.__dict__.get("__hash__"),
        type(None).__dict__.get("__hash__"),
    )
    if slot is not None
)


def _trusted_sequence_snapshot(source: Any) -> Any:
  """Copy a real list/tuple (subclass) through trusted descriptors.

  A list or tuple subclass can override ``__iter__``/``__len__``/
  ``__getitem__`` to present contents that differ from its real
  storage, silently erasing identity or scope pins during
  normalization. ``list.copy`` and ``tuple.__iter__`` read the actual
  C-level storage without invoking any subclass hook. Non-list/tuple
  values pass through for the caller's own validation.
  """
  if isinstance(source, list):
    return list.copy(source)
  if isinstance(source, tuple):
    return list(tuple.__iter__(source))
  return source


def _exact_lookup_str(value: Any, require_hashable: bool = False) -> Any:
  """Copy a str (or subclass) read-operand into an exact ``str``.

  Removal and membership operands must not drive comparisons with
  caller-controlled ``__eq__``/``__hash__`` — an equality-overriding
  operand could delete or match a different, valid entry, which
  boundary revalidation cannot detect afterwards. Detection uses the
  real ``type()``, never ``isinstance()``, because a spoofed
  ``__class__`` property would otherwise smuggle a non-string into
  the str-subclass copy path.

  Non-string operands map to :data:`_NON_STRING_OPERAND` and are
  delegated to the native method, which yields its own miss behavior.
  With ``require_hashable`` (the mapping surfaces), unhashable
  operands raise ``TypeError`` exactly like a plain dict — detected
  through the class's real hash slot so no caller hook runs; plain
  lists compare rather than hash, so list surfaces keep miss
  semantics. Surrogates are not rejected here because a read of a
  never-storable key should simply miss.
  """
  tp = type(value)
  if tp is str:
    return value
  if issubclass(tp, str):
    return "".join((value,))
  if require_hashable:
    slot = _class_hash_slot(tp)
    if slot is None:
      raise TypeError(f"unhashable type: {_safe_type_name(value)!r}")
    if not any(slot is trusted for trusted in _UNCONDITIONAL_HASH_SLOTS):
      # Conditional (tuple/memoryview) or custom hash implementations
      # would have to actually execute to know whether they hash;
      # reject them without running caller code. This deliberately
      # narrows the native contract for exotic key types.
      raise TypeError(
          "TraceFilter.custom_labels keys are strings; non-string"
          " operands with conditional or custom __hash__"
          f" implementations are rejected: {_safe_type_name(value)!r}."
      )
  return _NON_STRING_OPERAND


class _SafeSetComparisonsMixin:
  """Trusted rich comparisons for the set-like label views.

  The inherited ``collections.abc.Set`` comparisons test membership
  inside the caller's counterpart set, whose hostile elements would
  drive hashing/equality with their own hooks and could report false
  equality. Each comparison instead normalizes the counterpart once
  (exact strings via each view's element normalizer; anything else is
  a foreign element that can never match this view's contents) and
  compares plain trusted sets. Cardinality is preserved: distinct
  counterpart elements that collapse to one normalized element make
  the counterpart strictly larger, never equal.
  """

  __slots__ = ()

  def _normalized_counterpart(self, other: Any) -> Any:
    if not isinstance(other, collections.abc.Set):
      return None
    # Trusted reads for real set/frozenset (sub)classes: overridden
    # __iter__/__len__ could present contents differing from the real
    # storage and fake equality with this view.
    if isinstance(other, frozenset):
      elements = frozenset.__iter__(other)
      size = frozenset.__len__(other)
    elif isinstance(other, set):
      elements = set.__iter__(other)
      size = set.__len__(other)
    else:
      elements = iter(other)
      size = len(other)
    exact: set = set()
    foreign = 0
    for element in elements:
      normalized = self._normalize_element(element)
      if normalized is _NON_STRING_OPERAND:
        foreign += 1
      else:
        exact.add(normalized)
    return exact, foreign, size

  def _own_elements(self) -> set:
    return set(iter(self))

  def __eq__(self, other: Any) -> Any:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return NotImplemented
    exact, foreign, size = counterpart
    return foreign == 0 and len(exact) == size and self._own_elements() == exact

  def __ne__(self, other: Any) -> Any:
    result = self.__eq__(other)
    return result if result is NotImplemented else not result

  def __le__(self, other: Any) -> Any:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return NotImplemented
    exact, _, _ = counterpart
    return self._own_elements() <= exact

  def __lt__(self, other: Any) -> Any:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return NotImplemented
    exact, foreign, _ = counterpart
    own = self._own_elements()
    return own <= exact and (foreign > 0 or own != exact)

  def __ge__(self, other: Any) -> Any:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return NotImplemented
    exact, foreign, size = counterpart
    return foreign == 0 and len(exact) == size and exact <= self._own_elements()

  def __gt__(self, other: Any) -> Any:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return NotImplemented
    exact, foreign, size = counterpart
    own = self._own_elements()
    return foreign == 0 and len(exact) == size and exact <= own and exact != own

  def isdisjoint(self, other: Any) -> bool:
    counterpart = self._normalized_counterpart(other)
    if counterpart is None:
      return not any(element in self for element in iter(other))
    exact, _, _ = counterpart
    return self._own_elements().isdisjoint(exact)

  def _algebra_counterpart(self, other: Any, keep_foreign: bool) -> Any:
    """Normalized elements for set algebra, failing closed as needed.

    Native dict views accept ANY iterable operand in set algebra
    (lists, tuples, dicts, generators), not just sets, so this
    accepts the same — reading real container (sub)classes through
    trusted descriptors. Results of ``&``/``-`` are subsets of this
    view's own trusted elements, so foreign counterpart elements
    simply cannot match and are ignored. Results of ``|``/``^`` and
    the reflected ``-`` would have to CONTAIN the foreign elements;
    emitting hostile objects in a trusted result is refused instead.
    """
    if isinstance(other, frozenset):
      elements: Any = frozenset.__iter__(other)
    elif isinstance(other, set):
      elements = set.__iter__(other)
    elif isinstance(other, dict):
      # Native view algebra iterates a dict operand's keys.
      elements = dict.keys(other)
    elif isinstance(other, (list, tuple)):
      elements = _trusted_sequence_snapshot(other)
    else:
      try:
        elements = iter(other)
      except TypeError:
        return None
    exact: set = set()
    foreign = 0
    for element in elements:
      normalized = self._normalize_element(element)
      if normalized is _NON_STRING_OPERAND:
        foreign += 1
      else:
        exact.add(normalized)
    if foreign and not keep_foreign:
      raise TypeError(
          "set operation would include non-conforming elements from"
          " the counterpart; the trusted view refuses to emit them."
      )
    return exact

  def __and__(self, other: Any) -> Any:
    exact = self._algebra_counterpart(other, keep_foreign=True)
    if exact is None:
      return NotImplemented
    return self._own_elements() & exact

  __rand__ = __and__

  def __sub__(self, other: Any) -> Any:
    exact = self._algebra_counterpart(other, keep_foreign=True)
    if exact is None:
      return NotImplemented
    return self._own_elements() - exact

  def __rsub__(self, other: Any) -> Any:
    exact = self._algebra_counterpart(other, keep_foreign=False)
    if exact is None:
      return NotImplemented
    return exact - self._own_elements()

  def __or__(self, other: Any) -> Any:
    exact = self._algebra_counterpart(other, keep_foreign=False)
    if exact is None:
      return NotImplemented
    return self._own_elements() | exact

  __ror__ = __or__

  def __xor__(self, other: Any) -> Any:
    exact = self._algebra_counterpart(other, keep_foreign=False)
    if exact is None:
      return NotImplemented
    return self._own_elements() ^ exact

  __rxor__ = __xor__

  __hash__ = None  # type: ignore[assignment]


class _SafeKeysView(_SafeSetComparisonsMixin, collections.abc.KeysView):
  """Live keys view with operand-normalized membership.

  Backed directly by the validating container — live, allocation-free
  iteration, with ``reversed()`` and ``.mapping`` supported like
  native dict views — while membership and set comparisons never run
  caller comparison hooks.
  """

  @staticmethod
  def _normalize_element(element: Any) -> Any:
    return _exact_lookup_str(element)

  def __contains__(self, key: Any) -> bool:
    lookup = _exact_lookup_str(key, require_hashable=True)
    return lookup is not _NON_STRING_OPERAND and dict.__contains__(
        self._mapping, lookup
    )

  def __reversed__(self) -> Any:
    return reversed(dict.keys(self._mapping))

  @property
  def mapping(self) -> Any:
    return MappingProxyType(self._mapping)


class _SafeItemsView(_SafeSetComparisonsMixin, collections.abc.ItemsView):
  """Live items view with operand-normalized membership."""

  @staticmethod
  def _normalize_element(element: Any) -> Any:
    if type(element) is not tuple or len(element) != 2:
      return _NON_STRING_OPERAND
    key, value = element
    lookup_key = _exact_lookup_str(key)
    lookup_value = _exact_lookup_str(value)
    if lookup_key is _NON_STRING_OPERAND or lookup_value is _NON_STRING_OPERAND:
      return _NON_STRING_OPERAND
    return (lookup_key, lookup_value)

  def __contains__(self, item: Any) -> bool:
    if type(item) is not tuple or len(item) != 2:
      return False
    key, value = item
    lookup_key = _exact_lookup_str(key, require_hashable=True)
    lookup_value = _exact_lookup_str(value)
    if lookup_key is _NON_STRING_OPERAND or lookup_value is _NON_STRING_OPERAND:
      return False
    sentinel = _NON_STRING_OPERAND
    stored = dict.get(self._mapping, lookup_key, sentinel)
    return stored is not sentinel and stored == lookup_value

  def __reversed__(self) -> Any:
    return reversed(dict.items(self._mapping))

  @property
  def mapping(self) -> Any:
    return MappingProxyType(self._mapping)


class _SafeValuesView(collections.abc.ValuesView):
  """Live values view with operand-normalized membership.

  Plain-dict values views compare rather than hash (and support
  neither set operations nor value-based equality), so non-string
  operands miss instead of raising and no comparison mixin applies.
  """

  def __contains__(self, value: Any) -> bool:
    lookup = _exact_lookup_str(value)
    if lookup is _NON_STRING_OPERAND:
      return False
    return any(stored == lookup for stored in dict.values(self._mapping))

  def __reversed__(self) -> Any:
    return reversed(dict.values(self._mapping))

  @property
  def mapping(self) -> Any:
    return MappingProxyType(self._mapping)


class _ValidatedLabels(dict):
  """Mutable ``dict[str, str]`` that validates every write.

  Ordinary dict-style mutation (``f.custom_labels["slice"] = "3"``)
  is part of the public ``TraceFilter`` contract and keeps working;
  each write normalizes hostile ``str`` subclasses to exact built-in
  strings and rejects non-strings and surrogates, so mutation cannot
  smuggle values past the assignment-time validation. Batch updates
  are normalized as a whole (with post-normalization duplicate
  detection) and applied atomically. Read/removal operands are
  normalized too, so equality-overriding subclasses cannot look up or
  delete a different entry. Low-level ``dict.__setitem__`` bypasses
  are caught by the SQL-boundary revalidation.
  """

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    # Standard dict(*args, **kwargs) construction (including the
    # iterable-of-pairs form dataclasses.asdict() uses to rebuild
    # mapping subclasses), routed through the validated batch path.
    super().__init__()
    if args or kwargs:
      self.update(*args, **kwargs)

  def __setitem__(self, key: Any, value: Any) -> None:
    key, value = _validated_label_item(key, value)
    super().__setitem__(key, value)

  def __getitem__(self, key: Any) -> str:
    return super().__getitem__(_exact_lookup_str(key, require_hashable=True))

  def __contains__(self, key: Any) -> bool:
    return super().__contains__(_exact_lookup_str(key, require_hashable=True))

  def __delitem__(self, key: Any) -> None:
    super().__delitem__(_exact_lookup_str(key, require_hashable=True))

  def get(self, key: Any, default: Any = None) -> Any:
    return super().get(_exact_lookup_str(key, require_hashable=True), default)

  def pop(self, key: Any, *args: Any) -> Any:
    # Native precedence: dict.pop reports excess defaults BEFORE
    # touching the key, so arity is validated ahead of hashability.
    # Delegation then preserves native miss errors carrying only the
    # safe-repr sentinel, never the caller object.
    if len(args) > 1:
      raise TypeError(f"pop expected at most 2 arguments, got {1 + len(args)}")
    return super().pop(_exact_lookup_str(key, require_hashable=True), *args)

  def __ior__(self, other: Any) -> "_ValidatedLabels":
    self.update(other)
    return self

  def setdefault(self, key: Any, default: Any = None) -> Any:
    # Lookup first: an existing key returns its value without
    # validating the (unused) default, matching plain-dict semantics.
    lookup = _exact_lookup_str(key, require_hashable=True)
    if super().__contains__(lookup):
      return super().__getitem__(lookup)
    key, default = _validated_label_item(key, default)
    super().__setitem__(key, default)
    return default

  def update(self, *args: Any, **kwargs: Any) -> None:
    # Normalize the whole batch first so (a) two distinct subclass
    # keys with identical character data fail closed instead of one
    # predicate silently overwriting the other, and (b) a validation
    # failure commits nothing rather than a valid prefix. The raw
    # input is parsed WITHOUT building an intermediate dict: a
    # pre-normalization dict(*args) would let a caller-controlled
    # colliding __hash__/always-true __eq__ merge distinct keys
    # before exact-string normalization ever runs.
    if len(args) > 1:
      raise TypeError(f"update expected at most 1 argument, got {len(args)}")
    raw_items: list[Any] = []
    if args:
      source = args[0]
      if isinstance(source, dict):
        # Trusted read for real dict (sub)classes; a hidden entry
        # would silently erase a pin.
        raw_items.extend(dict.items(source))
      elif hasattr(source, "keys"):
        raw_items.extend((key, source[key]) for key in source.keys())
      else:
        raw_items.extend(_trusted_sequence_snapshot(source))
    raw_items.extend(kwargs.items())
    batch: dict[str, str] = {}
    exact_raw: dict[str, bool] = {}
    for item in raw_items:
      if isinstance(item, (list, tuple)):
        item = _trusted_sequence_snapshot(item)
      raw_key, raw_value = item
      key, value = _validated_label_item(raw_key, raw_value)
      is_exact = type(raw_key) is str
      if key in batch and not (is_exact and exact_raw[key]):
        # Two DISTINCT subclass keys normalizing to one string is a
        # silent predicate drop and fails closed; ordinary exact-str
        # duplicates keep standard dict last-write-wins semantics.
        raise ValueError(f"Duplicate custom label key: {key!r}.")
      batch[key] = value
      exact_raw[key] = is_exact
    for key, value in batch.items():
      super().__setitem__(key, value)

  def keys(self) -> "_SafeKeysView":
    # Hardened LIVE views over self: they reflect later mutation and
    # support reversed()/.mapping like native dict views, while
    # membership and set comparisons normalize operands instead of
    # running caller hooks.
    return _SafeKeysView(self)

  def items(self) -> "_SafeItemsView":
    return _SafeItemsView(self)

  def values(self) -> "_SafeValuesView":
    return _SafeValuesView(self)

  def __eq__(self, other: Any) -> Any:
    # Equality is part of the trusted read surface: comparing against
    # a dict containing hostile operands must not run their hooks. A
    # counterpart containing any non-string entry can never equal
    # this container; str subclasses are copied and compared by
    # character data, matching well-behaved native semantics.
    if not issubclass(type(other), dict):
      return NotImplemented
    normalized: dict[str, str] = {}
    for key, value in dict.items(other):
      lookup_key = _exact_lookup_str(key)
      lookup_value = _exact_lookup_str(value)
      if (
          lookup_key is _NON_STRING_OPERAND
          or lookup_value is _NON_STRING_OPERAND
      ):
        return False
      normalized[lookup_key] = lookup_value
    if len(normalized) != dict.__len__(other):
      # Distinct counterpart keys that collapse to one normalized key
      # must stay unequal, matching native cardinality semantics.
      return False
    return dict.__eq__(dict(self), normalized)

  def __ne__(self, other: Any) -> Any:
    # dict.__ne__ is a C slot that would bypass the trusted __eq__.
    result = self.__eq__(other)
    return result if result is NotImplemented else not result

  __hash__ = None  # type: ignore[assignment]

  def __reduce__(self) -> tuple[Any, tuple[dict]]:
    return (self.__class__, (dict(self),))


class _ValidatedSessionIds(list):
  """Mutable ``list[str]`` that validates every write.

  ``session_ids`` is a legacy identity surface: ordinary in-place
  mutation (``append``, ``extend``, slice assignment, ``+=``) keeps
  working but every added entry is checked against the exact-string/
  surrogate contract, so a mutated list cannot collapse identities on
  the JSON wire or reach the BigQuery array parameter unchecked.
  Batch inputs are fully materialized and validated before any entry
  is committed — self-extension therefore terminates, and a failing
  batch commits nothing. Membership/removal operands are normalized
  so equality-overriding subclasses cannot remove or match a
  different, valid session ID.
  """

  def __init__(self, iterable: Any = ()) -> None:
    iterable = _trusted_sequence_snapshot(iterable)
    super().__init__([_validated_session_id_entry(v) for v in iterable])

  def append(self, value: Any) -> None:
    super().append(_validated_session_id_entry(value))

  def extend(self, iterable: Any) -> None:
    # Materialize BEFORE extending: a lazy generator over `self`
    # (f.session_ids.extend(f.session_ids)) would observe every newly
    # appended entry and never terminate; materializing also makes a
    # failed batch atomic instead of committing a valid prefix. Real
    # list/tuple inputs are snapshotted through trusted descriptors
    # so a lying __iter__ cannot hide entries.
    iterable = _trusted_sequence_snapshot(iterable)
    values = [_validated_session_id_entry(v) for v in iterable]
    super().extend(values)

  def insert(self, index: int, value: Any) -> None:
    super().insert(index, _validated_session_id_entry(value))

  def __setitem__(self, index: Any, value: Any) -> None:
    if isinstance(index, slice):
      value = [_validated_session_id_entry(v) for v in value]
    else:
      value = _validated_session_id_entry(value)
    super().__setitem__(index, value)

  def __iadd__(self, iterable: Any) -> "_ValidatedSessionIds":
    self.extend(iterable)
    return self

  def __contains__(self, value: Any) -> bool:
    return super().__contains__(_exact_lookup_str(value))

  def remove(self, value: Any) -> None:
    super().remove(_exact_lookup_str(value))

  def index(self, value: Any, *args: Any) -> int:
    # Delegation keeps native start/stop arity validation and native
    # miss errors carrying only the safe-repr sentinel.
    return super().index(_exact_lookup_str(value), *args)

  def count(self, value: Any) -> int:
    return super().count(_exact_lookup_str(value))

  def __eq__(self, other: Any) -> Any:
    # Trusted equality: hostile elements in the counterpart must not
    # drive comparisons (see _ValidatedLabels.__eq__).
    if not issubclass(type(other), list):
      return NotImplemented
    normalized = []
    for value in list.__iter__(other):
      lookup = _exact_lookup_str(value)
      if lookup is _NON_STRING_OPERAND:
        return False
      normalized.append(lookup)
    return list.__eq__(list(self), normalized)

  def __ne__(self, other: Any) -> Any:
    # list.__ne__ is a C slot that would bypass the trusted __eq__.
    result = self.__eq__(other)
    return result if result is NotImplemented else not result

  __hash__ = None  # type: ignore[assignment]

  def __reduce__(self) -> tuple[Any, tuple[list]]:
    return (self.__class__, (list(self),))


def _validated_session_id_entry(value: Any) -> str:
  """Validate and normalize one session-id entry."""
  if not isinstance(value, str):
    raise TypeError("TraceFilter.session_ids entries must be strings.")
  return _exact_str(value)


def _normalized_filter_labels(labels: Any) -> dict[str, str]:
  """Validate and copy filter labels into exact built-in strings.

  Called on every assignment and again on every consuming boundary,
  so neither post-construction rebinding nor low-level in-place
  mutation can smuggle a hostile key past JSONPath construction.

  Raises:
      TypeError: If ``labels`` is not a dict or a key/value is not a
          string.
      ValueError: If two source keys normalize to the same built-in
          string (distinct ``str``-subclass keys with identical
          character data would otherwise silently drop a predicate
          instead of failing closed), or a string contains
          surrogates.
  """
  if not isinstance(labels, dict):
    raise TypeError("TraceFilter.custom_labels must be a dict or None.")
  normalized: dict[str, str] = {}
  # Trusted read: a subclass items() override must not hide entries.
  for key, value in dict.items(labels):
    key, value = _validated_label_item(key, value)
    if key in normalized:
      raise ValueError(f"Duplicate custom label key: {key!r}.")
    normalized[key] = value
  return normalized


def _normalized_session_ids(session_ids: Any) -> list[str]:
  """Validate and copy session IDs into exact built-in strings.

  ``session_ids`` is a legacy identity surface feeding a BigQuery
  array parameter and JSON serialization, so it follows the same
  exact-string/surrogate rules as the other identity dimensions.
  Called on assignment and re-applied at the SQL boundary; the stored
  value is a validating list subclass so ordinary in-place mutation
  is checked at write time as well.
  """
  if isinstance(session_ids, str) or not isinstance(session_ids, (list, tuple)):
    raise TypeError(
        "TraceFilter.session_ids must be a list of strings or None."
    )
  return _ValidatedSessionIds(session_ids)


def _normalized_event_types(event_types: Any) -> list[str]:
  """Normalize ``event_types`` into a trusted list of exact strings.

  Trusted finite list/tuple of exact strings (PR #371 review round 6,
  P2-9): arbitrary iterables are read through their public iterator,
  which a hostile container could use to erase the filter into WHERE
  TRUE. Called on assignment AND re-applied at the SQL boundary
  (PR #371 review round 8, P2-5) — the same normalize-before-
  truthiness rule as ``session_ids`` — so a ``vars()``-injected lying
  container can neither hide real contents from the ``if`` check nor
  feed a rewriting iterator into the array parameter.
  """
  if not isinstance(event_types, (list, tuple)):
    raise TypeError(
        "TraceFilter.event_types must be a list of strings or None."
    )
  snapshot = _trusted_sequence_snapshot(event_types)
  normalized_events = []
  for entry in snapshot:
    if not isinstance(entry, str):
      raise TypeError("TraceFilter.event_types entries must be strings.")
    normalized_events.append(_exact_str(entry))
  return normalized_events


def _parse_scope_signature_labels(
    signature: str,
) -> Optional[dict[str, str]]:
  """Parse a canonical ``v1:`` scope signature into its label payload.

  Returns the ``custom_labels`` mapping the signature attests, or
  ``None`` when the signature is not one a real :class:`TraceScope`
  can generate. Used to prove that a label pin being excluded from
  SQL is actually part of the exact scope the signature will select,
  so validation is strictly canonical: exact schema (exactly the two
  known fields), exact built-in types, no duplicate label keys, and
  — the decisive check — byte-for-byte re-encoding equality against
  the signature rebuilt from the parsed payload. Parser failures on
  hostile input (including ``RecursionError`` from deep nesting) are
  normalized to a rejection.
  """
  if type(signature) is not str or not signature.startswith("v1:"):
    return None
  try:
    payload = json.loads(signature[3:])
  except (ValueError, RecursionError):
    # ValueError covers JSONDecodeError; RecursionError is raised by
    # deeply nested input and must reject, not propagate.
    return None
  if type(payload) is not dict or set(payload) != {
      "custom_labels",
      "experiment_id",
  }:
    return None
  experiment_id = payload["experiment_id"]
  if experiment_id is not None and type(experiment_id) is not str:
    return None
  raw_labels = payload["custom_labels"]
  if type(raw_labels) is not list:
    return None
  labels: dict[str, str] = {}
  for entry in raw_labels:
    if (
        type(entry) is not list
        or len(entry) != 2
        or type(entry[0]) is not str
        or type(entry[1]) is not str
    ):
      return None
    if entry[0] in labels:
      # Canonical signatures cannot contain duplicate label keys.
      return None
    labels[entry[0]] = entry[1]
  try:
    rebuilt = TraceScope(
        experiment_id=experiment_id, custom_labels=labels or None
    )
  except (TypeError, ValueError):
    return None
  if rebuilt.scope_signature != signature:
    # Non-canonical encodings (unsorted labels, whitespace, escape
    # variants) are signatures no TraceScope generates; attesting
    # them would let impossible signatures strip SQL predicates.
    return None
  return labels


_PIN_WIRE_KEY = "$pin"


def decode_pin(value: Any) -> Any:
  """Decode the tagged JSON wire encoding of a pin sentinel.

  ``serialize()`` encodes :data:`SQL_NULL` (and a bare :data:`UNSET`
  outside dataclass fields, which are omitted instead) as the tagged
  object ``{"$pin": "<name>"}``, because plain JSON ``null`` already
  means "unfiltered" on :class:`TraceFilter` and "pin to SQL NULL" on
  :class:`TraceSelector`. This helper restores the module singleton
  from that tag and returns every other value unchanged, so
  ``TraceFilter(user_id=decode_pin(payload["user_id"]))`` round-trips
  a NULL-safe filter.

  Only the exact wire shape resolves: an exact built-in ``dict`` with
  the single exact-``str`` key ``"$pin"`` and an exact-``str`` tag of
  ``"UNSET"`` or ``"SQL_NULL"`` — precisely what ``json.loads``
  produces. Near misses, including strings whose subclass equality
  claims to match, pass through unchanged; hostile comparison
  semantics must never mint a real sentinel.
  """
  if type(value) is not dict or len(value) != 1:
    return value
  key, tag = next(iter(value.items()))
  if type(key) is not str or key != _PIN_WIRE_KEY:
    return value
  if type(tag) is not str or tag not in ("UNSET", "SQL_NULL"):
    return value
  return _resolve_pin_sentinel(tag)


# Separate pin aliases per surface so the annotations match the
# runtime contract: filters reject UNSET and selectors reject
# SQL_NULL (issue #362 round 7).
_FilterPin = Union[str, "_SqlNullType", None]
_SelectorPin = Union[str, "_UnsetType", None]

# Accepted label shapes include the JSON wire form (lists of two-item
# lists) that serialization emits and the constructors normalize.
_LabelsInput = Union[
    dict[str, str],
    Sequence[tuple[str, str]],
    Sequence[list[str]],
    None,
]


def _canonicalize_labels(
    labels: _LabelsInput,
) -> Optional[tuple[tuple[str, str], ...]]:
  """Normalize custom labels into a sorted key/value tuple.

  JSON objects do not preserve key order, so scope equality and
  signatures must never depend on the order labels were supplied in.

  Empty label payloads normalize to ``None`` so ``{}``, ``()``, and
  ``None`` all mean "no labels" and compare (and sign) identically.

  Every entry is rebuilt as a fresh ``(key, value)`` tuple rather
  than kept as the caller's container element, so JSON round-tripped
  payloads (lists of two-item lists) normalize to the same hashable
  canonical form as native tuple input.

  Raises:
      TypeError: If an entry is not a two-item (key, value) pair, or
          a key or value is not a string. Values are never coerced,
          because silent coercion would let two distinct inputs
          collide in filters and scope signatures.
      ValueError: If the same key appears more than once. A duplicate
          key cannot round-trip through the dict-based
          ``TraceFilter.custom_labels`` surface without silently
          dropping one value.
  """
  if labels is None:
    return None
  # Trusted reads: a dict subclass overriding .items(), or a list/
  # tuple subclass overriding __iter__, could hide entries and
  # silently erase label pins.
  if isinstance(labels, dict):
    items = list(dict.items(labels))
  else:
    items = list(_trusted_sequence_snapshot(labels))
  if not items:
    return None
  seen: set[str] = set()
  normalized: list[tuple[str, str]] = []
  for item in items:
    if not isinstance(item, (tuple, list)):
      raise TypeError(
          "Each custom label entry must be a two-item (key, value)" " pair."
      )
    # Snapshot the pair too: unpacking would call a subclass
    # __iter__, which could yield different values than it stores.
    pair = _trusted_sequence_snapshot(item)
    if len(pair) != 2:
      raise TypeError(
          "Each custom label entry must be a two-item (key, value)" " pair."
      )
    key, value = pair
    if not isinstance(key, str) or not isinstance(value, str):
      raise TypeError("Custom label keys and values must be strings.")
    key = _exact_str(key)
    value = _exact_str(value)
    if key in seen:
      raise ValueError(f"Duplicate custom label key: {key!r}.")
    seen.add(key)
    normalized.append((key, value))
  return tuple(sorted(normalized))


def _sealed_value_type(cls: type) -> type:
  """Make a frozen slotted dataclass one-shot initializable.

  ``frozen=True`` blocks ``setattr`` but the generated ``__init__``
  and ``__setstate__`` write through ``object.__setattr__``, so
  either could rewrite a published instance (changing the hash of a
  dict key, desynchronizing attached Trace mirrors, or partially
  committing before validation raises). Both are guarded:

  * Initialized-state detection reads the first field's slot through
    its trusted member descriptor — never ``hasattr``, whose lookup a
    subclass ``__getattribute__`` could spoof.
  * The guarded ``__init__`` does not use ``functools.wraps``, so the
    generated mutating initializer is not republished as
    ``__wrapped__``.
  * ``__setstate__`` still populates a blank object (pickle/deepcopy)
    but rejects initialized instances and re-runs ``__post_init__``
    validation on the restored state, so hostile state cannot install
    invalid component types.
  """
  generated_init = cls.__init__
  generated_setstate = cls.__dict__.get("__setstate__")
  first_field = next(iter(cls.__dataclass_fields__))
  first_member = cls.__dict__[first_field]
  post_init = getattr(cls, "__post_init__", None)

  def _is_initialized(self: Any) -> bool:
    try:
      first_member.__get__(self, cls)
    except AttributeError:
      return False
    return True

  def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
    if _is_initialized(self):
      raise TypeError(
          f"{cls.__name__} is immutable; __init__ cannot be called"
          " on an initialized instance."
      )
    generated_init(self, *args, **kwargs)

  __init__.__name__ = "__init__"
  __init__.__qualname__ = f"{cls.__qualname__}.__init__"
  __init__.__doc__ = generated_init.__doc__
  __init__.__module__ = cls.__module__
  cls.__init__ = __init__

  field_names = tuple(cls.__dataclass_fields__)
  members = tuple(cls.__dict__[name] for name in field_names)

  if generated_setstate is not None:

    def __setstate__(self: Any, state: Any) -> None:
      if _is_initialized(self):
        raise TypeError(
            f"{cls.__name__} is immutable; __setstate__ cannot be"
            " called on an initialized instance."
        )
      if type(state) not in (list, tuple) or len(state) != len(field_names):
        raise TypeError(
            f"{cls.__name__}.__setstate__ expected"
            f" {len(field_names)} field values."
        )
      # Atomic restore: validate/normalize on a blank probe first so
      # a failing state leaves `self` blank and retryable instead of
      # permanently initialized with invalid contents.
      probe = cls.__new__(cls)
      generated_setstate(probe, state)
      if post_init is not None:
        # Restored state is untrusted input: re-run the same
        # validation/normalization construction applies.
        post_init(probe)
      for member in members:
        # member.__set__ writes the slot directly: object.__setattr__
        # would consult the MRO and could invoke a subclass property
        # setter, breaking restoration atomicity.
        member.__set__(self, member.__get__(probe, cls))

    __setstate__.__name__ = "__setstate__"
    __setstate__.__qualname__ = f"{cls.__qualname__}.__setstate__"
    __setstate__.__module__ = cls.__module__
    cls.__setstate__ = __setstate__

  return cls


@_sealed_value_type
@dataclass(frozen=True, slots=True)
class TraceIdentity:
  """Intrinsic identity of a scoped multi-turn session (issue #359).

  ``session_id`` is the persistent conversation-thread identifier and
  may be reused across users, root agents, and evaluation passes; the
  intrinsic dimensions here keep colliding sessions distinguishable.
  ``trace_id`` is deliberately absent — it is the producer's
  OpenTelemetry execution identifier, and one multi-turn session may
  contain more than one trace ID.
  """

  session_id: str
  user_id: Optional[str] = None
  root_agent_name: Optional[str] = None

  def __post_init__(self) -> None:
    if not isinstance(self.session_id, str):
      raise TypeError("TraceIdentity.session_id must be a string.")
    object.__setattr__(self, "session_id", _exact_str(self.session_id))
    for dim in ("user_id", "root_agent_name"):
      value = getattr(self, dim)
      if value is None:
        continue
      if not isinstance(value, str):
        # Non-string values (e.g. 1 vs True) can compare equal while
        # producing different serialized forms, silently merging or
        # splitting identities downstream.
        raise TypeError(f"TraceIdentity.{dim} must be a string or None.")
      # str subclasses may override __eq__/__hash__, which would let
      # distinct identities compare equal during fail-closed dedup.
      object.__setattr__(self, dim, _exact_str(value))


@_sealed_value_type
@dataclass(frozen=True, slots=True)
class TraceScope:
  """Caller-selected scope pinning one recorded pass of a session.

  ``custom_labels`` is canonicalized to a sorted key/value tuple so
  equality, hashing, and :attr:`scope_signature` are independent of
  the order labels were supplied in.
  """

  experiment_id: Optional[str] = None
  custom_labels: _LabelsInput = None

  def __post_init__(self) -> None:
    if self.experiment_id is not None:
      if not isinstance(self.experiment_id, str):
        # 1 and True compare and hash equal but sign differently, so a
        # non-string experiment_id could dedupe two distinct scopes.
        raise TypeError("TraceScope.experiment_id must be a string or None.")
      object.__setattr__(self, "experiment_id", _exact_str(self.experiment_id))
    object.__setattr__(
        self, "custom_labels", _canonicalize_labels(self.custom_labels)
    )

  @property
  def labels_dict(self) -> dict[str, str]:
    """Returns the canonical labels as a plain dict."""
    return dict(self.custom_labels) if self.custom_labels else {}

  @property
  def scope_signature(self) -> str:
    """Versioned canonical string signature for this scope.

    Two scopes with the same experiment and label payload always
    produce the same signature, so V0/V1 evaluation passes remain
    distinguishable even when the caller did not know their labels
    in advance.

    The encoding is a ``v1:`` prefix followed by compact JSON with
    sorted keys. JSON escaping makes the signature injective:
    delimiter characters or Unicode inside experiment IDs or label
    keys/values cannot make two distinct scopes collide, unlike a
    naive ``k=v;k=v`` concatenation.
    """
    payload = {
        "experiment_id": self.experiment_id,
        "custom_labels": (
            [[k, v] for k, v in self.custom_labels]
            if self.custom_labels
            else []
        ),
    }
    return "v1:" + json.dumps(payload, sort_keys=True, separators=(",", ":"))


@_sealed_value_type
@dataclass(frozen=True, slots=True)
class TraceSelector:
  """Optional caller pins for resolving a scoped session.

  The scalar identity/scope dimensions are three-state: the
  :data:`UNSET` default means "not pinned" (candidate resolution
  decides whether the unpinned population is unambiguous), an
  explicit ``None`` pins the dimension to SQL ``NULL``, and a string
  — including the empty string — pins it by equality. A resolved
  candidate whose ``user_id`` is NULL therefore retries as a
  different selector than a bare session-only request.

  ``custom_labels`` is a subset pin: selected traces must carry at
  least these labels. ``scope_signature`` is the exact-scope pin: it
  matches only candidates whose full resolved
  :attr:`TraceScope.scope_signature` equals it, so the selector for a
  ``{'run': 'v1'}`` pass cannot also match a
  ``{'run': 'v1', 'slice': '3'}`` pass, and an unlabeled candidate is
  distinguishable from an unpinned scope. Maps onto
  :class:`TraceFilter` via :meth:`to_trace_filter` so both surfaces
  share one predicate implementation; ``scope_signature`` has no SQL
  equivalent and is enforced during candidate resolution.
  """

  session_id: str
  user_id: _SelectorPin = UNSET
  root_agent_name: _SelectorPin = UNSET
  experiment_id: _SelectorPin = UNSET
  custom_labels: _LabelsInput = None
  scope_signature: Optional[str] = None

  def __post_init__(self) -> None:
    if not isinstance(self.session_id, str):
      raise TypeError("TraceSelector.session_id must be a string.")
    object.__setattr__(self, "session_id", _exact_str(self.session_id))
    for dim in ("user_id", "root_agent_name", "experiment_id"):
      value = getattr(self, dim)
      if value is UNSET or value is None:
        continue
      if not isinstance(value, str):
        raise TypeError(
            f"TraceSelector.{dim} must be a string, None (pin to SQL"
            " NULL), or left UNSET."
        )
      object.__setattr__(self, dim, _exact_str(value))
    if self.scope_signature is not None:
      if not isinstance(self.scope_signature, str):
        raise TypeError(
            "TraceSelector.scope_signature must be a string or None."
        )
      object.__setattr__(
          self, "scope_signature", _exact_str(self.scope_signature)
      )
    object.__setattr__(
        self, "custom_labels", _canonicalize_labels(self.custom_labels)
    )

  @staticmethod
  def _pin_to_filter_value(value: _SelectorPin) -> _FilterPin:
    """Map a selector pin onto the TraceFilter three-state encoding."""
    if value is UNSET:
      return None
    if value is None:
      return SQL_NULL
    return value

  def to_trace_filter(self, limit: int = 100) -> TraceFilter:
    """Build the equivalent list-level ``TraceFilter`` for these pins.

    Explicit ``None`` pins become NULL-safe :data:`SQL_NULL`
    predicates; :data:`UNSET` dimensions stay unfiltered. The
    ``scope_signature`` pin is not representable as a SQL predicate —
    label pins pre-filter rows to a superset and resolution applies
    the exact signature match.

    BigQuery JSON can store label keys whose quoted JSONPath form
    does not exist (odd backslash runs before a quote or at the end
    of the key), so a resolved candidate can legitimately carry such
    a label. Because label predicates are only a subset pre-filter,
    those keys are excluded from the SQL conditions when the exact
    ``scope_signature`` pin is present — the signature still selects
    exactly this candidate during resolution, keeping the one-step
    retry executable. Without a signature the exclusion would
    silently broaden the query, so the conversion fails closed
    instead.

    Raises:
        ValueError: If a label key is unaddressable in JSONPath and
            no ``scope_signature`` pin is present to preserve
            exactness.
    """
    labels = dict(self.custom_labels) if self.custom_labels else None
    if labels:
      addressable = {
          key: value
          for key, value in labels.items()
          if not _is_unaddressable_label_key(key)
      }
      if len(addressable) != len(labels):
        dropped = {key: labels[key] for key in set(labels) - set(addressable)}
        attested = (
            _parse_scope_signature_labels(self.scope_signature)
            if self.scope_signature is not None
            else None
        )
        # A signature only justifies dropping a label pin if the
        # exact scope it selects actually CONTAINS that pin — a
        # mismatched signature (which resolution will honor) would
        # otherwise silently erase the pin. Generated retry selectors
        # carry the candidate's own signature and always pass.
        if attested is None or any(
            attested.get(key) != value for key, value in dropped.items()
        ):
          raise ValueError(
              "Custom label keys"
              f" {sorted(dropped)!r} cannot be addressed by BigQuery"
              " JSONPath, and the scope_signature pin is absent or"
              " does not attest those exact label pairs; dropping"
              " them would silently broaden or misdirect the query."
              " Retry with the candidate's full selector (whose"
              " signature contains its labels) or without the"
              " unaddressable label pins."
          )
        labels = addressable or None
    return TraceFilter(
        session_ids=[self.session_id],
        user_id=self._pin_to_filter_value(self.user_id),
        root_agent_name=self._pin_to_filter_value(self.root_agent_name),
        experiment_id=self._pin_to_filter_value(self.experiment_id),
        custom_labels=labels,
        limit=limit,
    )


@_sealed_value_type
@dataclass(frozen=True, slots=True)
class ResolvedTraceSelector:
  """A fully resolved candidate: intrinsic identity plus scope."""

  identity: TraceIdentity
  scope: TraceScope = field(default_factory=TraceScope)

  def __post_init__(self) -> None:
    # Foreign component values (e.g. identity=1 vs identity=True) or
    # subclasses overriding __eq__/__hash__ can compare equal across
    # distinct candidates, silently collapsing a real ambiguity
    # during deduplication — exact trusted types only.
    if type(self.identity) is not TraceIdentity:
      raise TypeError("ResolvedTraceSelector.identity must be a TraceIdentity.")
    if type(self.scope) is not TraceScope:
      raise TypeError("ResolvedTraceSelector.scope must be a TraceScope.")

  @property
  def scope_signature(self) -> str:
    """Canonical scope signature of this candidate."""
    return self.scope.scope_signature

  def to_selector(self) -> TraceSelector:
    """Build the retry-ready :class:`TraceSelector` pinning this candidate.

    Every dimension is pinned — a resolved NULL ``user_id``,
    ``root_agent_name``, or ``experiment_id`` becomes an explicit
    ``None`` pin (matched NULL-safely), never an unpinned dimension,
    and ``scope_signature`` pins the exact resolved scope. The retry
    therefore selects only this candidate, not the original ambiguous
    population.
    """
    return TraceSelector(
        session_id=self.identity.session_id,
        user_id=self.identity.user_id,
        root_agent_name=self.identity.root_agent_name,
        experiment_id=self.scope.experiment_id,
        custom_labels=self.scope.custom_labels,
        scope_signature=self.scope_signature,
    )

  def to_retry_payload(self) -> dict[str, Any]:
    """JSON-safe candidate payload for structured error surfaces.

    ``selector`` holds exactly the :class:`TraceSelector` keyword
    arguments that pin this candidate (``TraceSelector(**selector)``
    reconstructs it); a JSON ``null`` there is an explicit
    pin-to-SQL-NULL, since resolved candidates leave no dimension
    unpinned. ``scope_signature`` is mirrored at the top level as the
    candidate's canonical scope key for correlation. Event content
    and judge context never appear here.
    """
    return {
        "selector": {
            "session_id": self.identity.session_id,
            "user_id": self.identity.user_id,
            "root_agent_name": self.identity.root_agent_name,
            "experiment_id": self.scope.experiment_id,
            "custom_labels": self.scope.labels_dict or None,
            "scope_signature": self.scope_signature,
        },
        "scope_signature": self.scope_signature,
    }


_RETRY_DIMENSIONS: tuple[str, ...] = (
    "user_id",
    "root_agent_name",
    "experiment_id",
    "custom_labels",
    # Label pins are subset matches, so custom_labels alone cannot
    # unambiguously retry an unlabeled or subset-labeled candidate;
    # scope_signature is the exact discriminator and is hinted
    # whenever candidate signatures differ.
    "scope_signature",
)


class AmbiguousSessionError(ValueError):
  """A singular session lookup matched more than one candidate.

  Subclasses ``ValueError`` so existing callers that catch the
  not-found ``ValueError`` from singular lookups degrade gracefully.

  The printable form is redacted: it carries only the candidate count
  and the names of the dimensions that would disambiguate a retry —
  never user IDs, label values, event content, or judge context. The
  full candidate selectors remain programmatically accessible via
  :attr:`candidates` and :meth:`to_dict` for structured surfaces that
  are allowed to return identity dimensions and scope signatures.
  """

  def __init__(
      self,
      candidates: Sequence[ResolvedTraceSelector],
      population_truncated: bool = False,
  ):
    deduped = tuple(dict.fromkeys(_validated_candidates(candidates)))
    if len(deduped) < 2:
      raise ValueError(
          "AmbiguousSessionError requires at least two distinct"
          " candidates; a zero- or one-candidate population is not"
          " ambiguous."
      )
    if len({c.identity.session_id for c in deduped}) > 1:
      raise ValueError(
          "AmbiguousSessionError candidates must share one session_id;"
          " candidates from different sessions are distinct lookups,"
          " not an ambiguity."
      )
    self._candidates: tuple[ResolvedTraceSelector, ...] = deduped
    self._population_truncated = bool(population_truncated)
    self._retry_dimensions: tuple[str, ...] = self._differing_dimensions(
        deduped
    )
    dims = ", ".join(self._retry_dimensions) or "scope"
    quantifier = "At least" if self._population_truncated else "Exactly"
    truncation_note = (
        " (candidate population truncated; the enumerated candidates"
        " are a lower bound)"
        if self._population_truncated
        else ""
    )
    super().__init__(
        f"Ambiguous singular session lookup: {quantifier}"
        f" {len(deduped)} candidates match{truncation_note}. Retry"
        f" with an explicit selector for: {dims}."
    )

  @property
  def candidates(self) -> tuple[ResolvedTraceSelector, ...]:
    """The distinct colliding candidates (read-only).

    Exposed as a property so the constructor-validated ambiguity
    state cannot be reassigned into a shape that contradicts the
    message, payload, or pickle behavior.
    """
    return self._candidates

  @property
  def retry_dimensions(self) -> tuple[str, ...]:
    """Dimension names that disambiguate a retry (read-only)."""
    return self._retry_dimensions

  @property
  def population_truncated(self) -> bool:
    """True when the candidate population exceeded the enumeration
    bound: the carried candidates are a lower bound, not the exact
    ambiguity set (read-only)."""
    return self._population_truncated

  def __reduce__(self) -> tuple[Any, tuple[Any, bool]]:
    # Exception.args holds the redacted message, so default
    # copy/deepcopy/pickle reconstruction would call __init__ with a
    # string instead of the candidate sequence. Rebuild from the
    # stored candidates instead.
    return (self.__class__, (self.candidates, self._population_truncated))

  @staticmethod
  def _differing_dimensions(
      candidates: Sequence[ResolvedTraceSelector],
  ) -> tuple[str, ...]:
    """Names of the dimensions whose values differ across candidates."""
    extractors = {
        "user_id": lambda c: c.identity.user_id,
        "root_agent_name": lambda c: c.identity.root_agent_name,
        "experiment_id": lambda c: c.scope.experiment_id,
        "custom_labels": lambda c: c.scope.custom_labels,
        "scope_signature": lambda c: c.scope_signature,
    }
    differing = []
    for dim in _RETRY_DIMENSIONS:
      values = {extractors[dim](c) for c in candidates}
      if len(values) > 1:
        differing.append(dim)
    return tuple(differing)

  def to_dict(self) -> dict[str, Any]:
    """Structured, JSON-safe payload for agent-facing surfaces.

    Each candidate entry is the exact shape produced by
    :meth:`ResolvedTraceSelector.to_retry_payload`: a ``selector``
    dict of :class:`TraceSelector` keyword arguments that retries the
    lookup in one step, plus the candidate's ``scope_signature``.
    When ``population_truncated`` is true, ``candidate_count`` and
    ``candidates`` describe only the enumerated lower bound; more
    matching candidates may exist beyond the discovery cap.
    Carries candidate identity dimensions and scope signatures only;
    event content and judge context never appear here.
    """
    return {
        "error": "ambiguous_session",
        "candidate_count": len(self.candidates),
        "population_truncated": self._population_truncated,
        "retry_dimensions": list(self.retry_dimensions),
        "candidates": [c.to_retry_payload() for c in self.candidates],
    }


def _validated_candidates(
    candidates: Sequence[ResolvedTraceSelector],
) -> list[ResolvedTraceSelector]:
  """Require real resolved selectors before any dedup/hash decision.

  Foreign values that happen to compare equal (or hash together)
  would otherwise collapse silently inside ``dict.fromkeys()``
  instead of failing clearly. Exact type is required — a
  ``ResolvedTraceSelector`` subclass can override ``__post_init__``,
  ``__eq__``, and ``__hash__``, so ``isinstance`` would still let
  caller-controlled semantics drive the fail-closed ambiguity
  decision.
  """
  validated = list(candidates)
  for candidate in validated:
    if type(candidate) is not ResolvedTraceSelector:
      raise TypeError(
          "Candidates must be ResolvedTraceSelector instances (exact"
          f" type); got {_safe_type_name(candidate)!r}."
      )
  return validated


def resolve_singular_candidate(
    candidates: Sequence[ResolvedTraceSelector],
) -> ResolvedTraceSelector:
  """Validate that a singular (legacy session-only) lookup is unambiguous.

  Args:
      candidates: The resolved candidates matching the caller's key.

  Returns:
      The single matching candidate. Duplicate occurrences of one
      resolved selector count as a single candidate, so a repeated
      row from candidate discovery never turns an unambiguous lookup
      into an ambiguity error.

  Raises:
      ValueError: If no candidate matches.
      AmbiguousSessionError: If more than one distinct candidate
          matches. No implicit fallback (such as newest-wins) is ever
          applied.
  """
  resolved = list(dict.fromkeys(_validated_candidates(candidates)))
  if not resolved:
    raise ValueError("No candidates match the requested session.")
  if len(resolved) > 1:
    raise AmbiguousSessionError(candidates=resolved)
  return resolved[0]


class _WeakrefableSlotted:
  """Base adding weak-reference support to slotted dataclasses.

  ``dataclass(slots=True)`` alone would drop ``__weakref__``;
  ``weakref_slot=True`` requires Python 3.11, so a slotted base
  carries the slot for the 3.10 floor.
  """

  __slots__ = ("__weakref__",)


@dataclass(slots=True)
class Trace(_WeakrefableSlotted):
  """A complete agent trace for a session.

  Contains all spans (events) for the session and provides
  visualization via the :meth:`render` method.

  ``identity`` and ``scope`` are additive (issue #359): they carry the
  resolved intrinsic identity and selected scope so two traces sharing
  a ``session_id`` stay distinguishable after serialization. The
  legacy scalar fields keep their names and meanings.

  When ``identity`` is present it is the single identity authority:
  the legacy ``session_id``/``user_id`` scalars are mirrors of it.
  The invariant holds for the object's whole lifetime, not just
  construction — assigning a contradictory ``session_id`` or
  ``user_id`` raises, and attaching an identity to a trace with an
  unset ``user_id`` backfills the mirror. An identity may be attached
  late only while none exists; once attached it cannot be replaced or
  detached (only re-assigned an equal value), so a trace can never be
  retagged to a different identity. Downstream code keyed on either
  surface therefore never sees two different identities for one
  trace. To change identity, build a new ``Trace``. The class is
  slot-backed, so there is no writable instance ``__dict__`` through
  which ``vars(trace)`` could retag the identity behind the guards
  (ad-hoc attributes are consequently not supported).
  """

  trace_id: str
  session_id: str
  spans: list[Span] = field(default_factory=list)
  user_id: Optional[str] = None
  start_time: Optional[datetime] = None
  end_time: Optional[datetime] = None
  total_latency_ms: Optional[float] = None
  identity: Optional[TraceIdentity] = None
  scope: Optional[TraceScope] = None
  # KTD4 coverage metadata for allow_mixed_scope reads: the scope
  # signatures whose rows this conversation-complete trace contains
  # (None on ordinary scoped reads, or when coverage was truncated).
  scope_coverage: Optional[tuple[str, ...]] = None

  def __setattr__(self, name: str, value: Any) -> None:
    if name == "scope":
      if value is not None and type(value) is not TraceScope:
        raise TypeError("Trace.scope must be a TraceScope or None.")
      # Scope carries the run's provenance: once attached it can only
      # be re-assigned an equal value, never replaced or cleared, or
      # serialized output would report a different pass (or none) for
      # the same spans.
      current = getattr(self, "scope", None)
      if current is not None and value != current:
        raise ValueError(
            "Trace.scope cannot be replaced or detached once attached;"
            " build a new Trace for a different scope."
        )
    if name == "session_id":
      # Enforce types before any equality check: a foreign object's
      # comparison methods must never drive the mirror validation.
      if not isinstance(value, str):
        raise TypeError("Trace.session_id must be a string.")
      value = _exact_str(value)
    elif name == "user_id" and value is not None:
      if not isinstance(value, str):
        raise TypeError("Trace.user_id must be a string or None.")
      value = _exact_str(value)
    if name in ("session_id", "user_id", "identity"):
      self._check_identity_write(name, value)
    object.__setattr__(self, name, value)
    if name == "identity" and value is not None and self.user_id is None:
      # Keep the legacy mirror in sync when an identity is attached
      # before user_id is known (dataclass __init__ assigns user_id
      # first, and client code may attach identity after construction).
      object.__setattr__(self, "user_id", value.user_id)

  def __delattr__(self, name: str) -> None:
    if name in ("session_id", "user_id", "identity", "scope"):
      # Deleting an identity- or provenance-carrying field would fall
      # back to the dataclass class-level default (None), silently
      # detaching it and reopening the retag path the write guards
      # close.
      raise AttributeError(
          f"Trace.{name} carries the identity contract and cannot be"
          " deleted."
      )
    object.__delattr__(self, name)

  def _check_identity_write(self, name: str, value: Any) -> None:
    """Reject writes that would desynchronize identity and mirrors."""
    if name == "identity":
      if value is not None and type(value) is not TraceIdentity:
        # A mutable duck-typed stand-in (e.g. SimpleNamespace) or a
        # subclass with overridden equality could bypass these guards
        # through its own alias or comparison semantics; only the
        # exact frozen, validated value object is an acceptable
        # authority.
        raise TypeError("Trace.identity must be a TraceIdentity or None.")
      current = getattr(self, "identity", None)
      if current is not None and value != current:
        # Replacement (including a NULL-user -> named-user retag or a
        # root-agent-only swap) and detachment would both let the
        # trace change identity after the fact; only an equal
        # idempotent re-assignment is allowed.
        raise ValueError(
            "Trace.identity cannot be replaced or detached once"
            " attached; build a new Trace for a different identity."
        )
    identity = value if name == "identity" else getattr(self, "identity", None)
    if identity is None:
      return
    session_id = (
        value if name == "session_id" else getattr(self, "session_id", None)
    )
    if session_id != identity.session_id:
      raise ValueError(
          "Trace.identity.session_id contradicts Trace.session_id;"
          " the identity is authoritative and mirrored fields must"
          " match it."
      )
    user_id = value if name == "user_id" else getattr(self, "user_id", None)
    if user_id is not None and user_id != identity.user_id:
      raise ValueError(
          "Trace.identity.user_id contradicts Trace.user_id; the"
          " identity is authoritative and mirrored fields must"
          " match it."
      )
    if name == "user_id" and value is None and identity.user_id is not None:
      raise ValueError(
          "Trace.user_id mirrors Trace.identity.user_id and cannot be"
          " cleared while an identity with a non-NULL user is"
          " attached."
      )

  def _build_tree(self) -> list[Span]:
    """Builds a tree of spans using parent_span_id relationships."""
    return _build_span_tree(self.spans)

  def render(self, format: str = "tree", color: bool = False) -> str:
    """Renders the trace as a hierarchical DAG view.

    This generates a tree representation of the agent's
    reasoning steps:
    ``User Input -> Agent Thought -> Tool Call -> Response``

    Multimodal content parts show their MIME type and URI.

    Args:
        format: Render format. Currently supports "tree".
        color: When ``True``, wrap error markers and warning
            markers in ANSI color codes (red and yellow
            respectively). Default ``False`` emits plain text
            suitable for any output target. Enable this in TTY
            contexts (terminal sessions) for faster visual
            scanning of failures in large traces.

    Returns:
        A string containing the rendered trace. Also printed
        to stdout for notebook/terminal use.
    """
    roots = self._build_tree()
    lines: list[str] = []

    header = f"Trace: {self.trace_id}"
    if self.session_id:
      header += f" | Session: {self.session_id}"
    if self.total_latency_ms is not None:
      header += f" | {self.total_latency_ms:.0f}ms"
    lines.append(header)
    lines.append("=" * len(header))

    if not roots:
      # Flat rendering when no span IDs exist
      for span in self.spans:
        self._render_flat_span(span, lines, color=color)
    else:
      for root in roots:
        self._render_span(root, lines, prefix="", is_last=True, color=color)

    output = "\n".join(lines)
    print(output)
    return output

  def _render_span(
      self,
      span: Span,
      lines: list[str],
      prefix: str,
      is_last: bool,
      color: bool = False,
  ) -> None:
    """Recursively renders a span and its children as a tree."""
    connector = "\u2514\u2500 " if is_last else "\u251c\u2500 "

    if span.is_error:
      status_icon = _colorize("\u2717", _ANSI_RED, color)
    elif span.subtree_has_error:
      # Propagate error visibility: mark parents whose subtree
      # contains an error so the failure is visible at every level.
      status_icon = _colorize("\u26a0", _ANSI_YELLOW, color)
    else:
      status_icon = "\u2713"

    latency_str = ""
    if span.latency_ms is not None:
      latency_str = f" ({span.latency_ms:.0f}ms)"

    line = f"{prefix}{connector}[{status_icon}] {span.label}"
    line += latency_str

    summary = span.summary
    if summary:
      line += f" - {summary}"

    lines.append(line)

    # Multimodal content parts
    child_prefix = prefix + ("   " if is_last else "\u2502  ")
    for part in span.content_parts:
      part_uri = part.uri
      if not part_uri and part.object_ref:
        part_uri = part.object_ref.uri
      if part_uri:
        lines.append(
            f"{child_prefix}   [{part.mime_type or 'file'}] {part_uri}"
        )

    for i, child in enumerate(span.children):
      self._render_span(
          child,
          lines,
          child_prefix,
          is_last=(i == len(span.children) - 1),
          color=color,
      )

  def _render_flat_span(
      self,
      span: Span,
      lines: list[str],
      color: bool = False,
  ) -> None:
    """Renders a single span without tree structure."""
    if span.is_error:
      status_icon = _colorize("\u2717", _ANSI_RED, color)
    else:
      status_icon = "\u2713"
    latency = ""
    if span.latency_ms is not None:
      latency = f" ({span.latency_ms:.0f}ms)"

    summary = span.summary
    detail = f" - {summary}" if summary else ""
    lines.append(f"  [{status_icon}] {span.label}{latency}{detail}")

  @property
  def tool_calls(self) -> list[dict[str, Any]]:
    """Extracts tool calls from the trace."""
    calls = []
    starts: dict[str, Span] = {}

    for span in self.spans:
      content = (
          span.content
          if isinstance(span.content, collections.abc.Mapping)
          else {}
      )
      event_type = span._event_type_text
      if event_type == "TOOL_STARTING":
        key = span.span_id or content.get("tool", "")
        starts[key] = span
      elif event_type in ("TOOL_COMPLETED", "TOOL_ERROR"):
        key = span.span_id or content.get("tool", "")
        start = starts.pop(key, None)
        start_content = (
            start.content
            if start and isinstance(start.content, collections.abc.Mapping)
            else {}
        )
        origin = content.get("tool_origin") or (
            start_content.get("tool_origin") if start else None
        )
        entry = {
            "tool_name": content.get("tool", "unknown"),
            "args": start_content.get("args", {}) if start else {},
            "result": content.get("result"),
            "status": span.status,
            "error": span.error_message,
            "latency_ms": span.latency_ms,
        }
        if origin:
          entry["tool_origin"] = origin
        calls.append(entry)

    return calls

  @property
  def final_response(self) -> Optional[str]:
    """The agent's answer in the trace's latest invocation, or None.

    Reads the invocation's last LLM_RESPONSE or AGENT_RESPONSE that holds
    answer text, then its AGENT_COMPLETED rows. Rows of earlier
    invocations are never read. A nested invocation (an agent called as a
    tool) is part of the run, but its turns are not the answer. Which
    invocation is latest is described in ``_current_invocation``.

    In the ADK plugin's encoding (``text: '...' | call: <tool>``), a model
    turn with no parts (``None``) or only non-text parts is skipped, and a
    turn that calls a tool holds no answer: if the last turn with content
    calls one, only AGENT_COMPLETED is read. Text parts are unwrapped and
    joined with newlines, and a text part cut by truncation keeps its
    visible text. Answers stored verbatim (the bundled tracing writer, and
    AGENT_COMPLETED rows that the plugin did not write) only lose a
    ``text: '...'`` wrapper. A non-string response is returned as its
    ``text_summary`` or as JSON text, so the result is always a string or
    None.
    """
    return _final_answer(self.spans)

  @property
  def error_spans(self) -> list[Span]:
    """Returns all spans that indicate an error."""
    return [s for s in self.spans if s.is_error]

  def errors(self) -> list[dict[str, Any]]:
    """Returns error spans with full failure context.

    Each entry contains the span's event_type, agent, tool name,
    error_message, latency, and span_id for easy debugging.

    Returns:
        List of dicts describing each error.
    """
    results = []
    for span in self.spans:
      if span.is_error:
        entry: dict[str, Any] = {
            "event_type": span._event_type_text,
            "agent": span.agent,
            "span_id": span.span_id,
            "error_message": span.error_message,
            "failure_context": span.failure_context,
            "latency_ms": span.latency_ms,
            "timestamp": span.timestamp,
        }
        content = (
            span.content
            if isinstance(span.content, collections.abc.Mapping)
            else {}
        )
        tool = content.get("tool")
        if tool:
          entry["tool"] = tool
        origin = content.get("tool_origin")
        if origin:
          entry["tool_origin"] = origin
        results.append(entry)
    return results
