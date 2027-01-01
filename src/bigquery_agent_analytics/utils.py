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

"""Shared utilities for the BigQuery Agent Analytics SDK."""

import json
import re
from typing import Any, Optional


def strip_markdown_fences(text: Optional[str]) -> Optional[str]:
  """Strip markdown code block fences (``\\`\\`\\`json ... \\`\\`\\```) if present.

  Models frequently wrap JSON output in fenced code blocks. This helper
  removes the opening ``\\`\\`\\`json`` (or plain ``\\`\\`\\```) and closing
  ``\\`\\`\\``` markers so the result can be passed to ``json.loads()``.

  The regex pattern matches the same fences handled server-side by
  ``REGEXP_REPLACE`` in ``ontology_graph.py`` and ``context_graph.py``.
  """
  if not text:
    return text
  text = text.strip()
  if not text.startswith("```"):
    return text
  text = re.sub(r"^```[a-zA-Z0-9]*\s*\n?", "", text)
  # Cut at the first closing fence, skipping any inside a JSON string.
  text = re.match(r'(?:"(?:\\.|[^"\\\n])*"|\\.|(?!```)[\s\S])*', text).group()
  return text.strip()


# How many "[" positions before the first "{" may fail to decode as the
# start of a JSON array before the scan gives up. Only failures count: a
# bracket that decodes moves the scan past everything it read, so those
# can't make it rescan text, but each failure can. This keeps the scan close
# to linear on replies with many unclosed brackets.
_MAX_ARRAY_STARTS = 32

# Partial tokens a reply can end with when it is cut off mid-value: a number
# that stops after "-", "." or an exponent mark, a literal that stops partway
# ("tru", "fals", "nul"), or a "\u" escape at the end of a string that never
# closes. The decoder reports these just before the end of the text rather
# than at it. For an escape it depends on the Python version: 3.13 reports a
# complete escape such as "\u0041" at the end as an unterminated string, but
# 3.10-3.12 report it as an invalid escape, so up to 4 hex digits can follow.
_PARTIAL_LITERAL_RE = re.compile(
    r"-|t(?:r(?:u)?)?|f(?:a(?:l(?:s)?)?)?|n(?:u(?:l)?)?"
)
_PARTIAL_NUMBER_END_RE = re.compile(r"\.|[eE][+-]?")
_PARTIAL_ESCAPE_RE = re.compile(r"u[0-9a-fA-F]{0,4}")
# The longest of those tails: "u" and 4 hex digits.
_MAX_PARTIAL_TAIL = 5


def _is_cut_off(text: str, error: json.JSONDecodeError) -> bool:
  """Tells whether a decode error means the text ended partway through JSON.

  True when the decoder ran out of text, or when what is left from the error
  to the end of the text is one value that was cut off partway, as in
  '[{"a": 1}, {"b": tru' or '[{"a": 1}, {"b": 0.'.
  """
  if error.pos >= len(text) or error.msg.startswith("Unterminated string"):
    return True
  if len(text) - error.pos > _MAX_PARTIAL_TAIL:
    return False
  tail = text[error.pos :]
  if error.msg == "Expecting value":
    return _PARTIAL_LITERAL_RE.fullmatch(tail) is not None
  if error.msg.startswith("Invalid \\uXXXX escape"):
    return _PARTIAL_ESCAPE_RE.fullmatch(tail) is not None
  if (
      error.msg == "Expecting ',' delimiter"
      and _PARTIAL_NUMBER_END_RE.fullmatch(tail)
  ):
    # Only a cut-off number if the number before it could go on: "1." or
    # "1e" can, but "1.5." or "1e5e" are just invalid.
    start = error.pos
    while start > 0 and text[start - 1] in "0123456789+-.eE":
      start -= 1
    number = text[start : error.pos].lower()
    if not number[-1:].isdigit():
      return False
    if tail == ".":
      return "." not in number and "e" not in number
    return "e" not in number
  return False


# Accepts raw control characters such as newlines inside strings. Those make
# the text invalid JSON, so the strict decoder stops at the first one, but a
# judge can still write them; this decoder reads on to see whether the value
# was cut off.
_LENIENT_DECODER = json.JSONDecoder(strict=False)


def _is_cut_off_at(text: str, start: int) -> bool:
  """Tells whether the JSON value starting at ``start`` is cut off.

  Raw control characters inside strings are read through, so a value that
  holds one is still checked to its end. A value that can't be decoded at
  all (an integer past Python's digit limit, or nesting too deep) counts as
  cut off too, so the caller doesn't fall back to one element of it.
  """
  try:
    _LENIENT_DECODER.raw_decode(text, start)
  except json.JSONDecodeError as e:
    return _is_cut_off(text, e)
  except (ValueError, RecursionError):
    return True
  return False


# Like the closing-fence scan in strip_markdown_fences, but a string may run
# across lines, so a fence inside a multiline string isn't taken as the end.
_MULTILINE_FENCE_BODY_RE = re.compile(
    r'(?:"(?:\\.|[^"\\])*"|\\.|(?!```)[\s\S])*'
)


def _fence_body_with_multiline_strings(
    text: str, stripped: str
) -> Optional[str]:
  """Returns the fenced JSON again when a fence inside a string cut it short.

  strip_markdown_fences reads strings only within a line, so in a reply such
  as '```json\n[{"note": "a\n```py\nx\n```\nb"}]\n```' it stops at the
  fence inside the string and the JSON looks cut off. This scans the reply
  again letting strings run across lines, and returns the longer body only
  when it is one complete JSON value (raw control characters allowed).
  Otherwise, as for a reply that really was cut off, it returns None.
  """
  text = text.strip()
  if not text.startswith("```"):
    return None
  body = re.sub(r"^```[a-zA-Z0-9]*\s*\n?", "", text)
  body = _MULTILINE_FENCE_BODY_RE.match(body).group().strip()
  if len(body) <= len(stripped):
    return None
  try:
    _, end = _LENIENT_DECODER.raw_decode(body)
  except (ValueError, RecursionError):
    return None
  return body if end == len(body) else None


def _is_cut_off_on_recheck(
    stripped: str,
    before_fence: Optional[str],
    bracket: int,
    error: json.JSONDecodeError,
) -> bool:
  """Checks again, in two cases, whether the array at ``bracket`` is cut off.

  The strict decode of ``stripped`` can stop before the real end of the
  reply: at a raw control character inside a string, or at a closing fence
  that comes after the cut. In those cases the array is decoded again,
  without the fence and reading through control characters. Any other error
  sits well before the fence, and decoding again would only repeat it.
  """
  control_character = error.msg.startswith("Invalid control character")
  if before_fence is not None:
    if control_character or error.pos >= len(before_fence) - _MAX_PARTIAL_TAIL:
      return _is_cut_off_at(before_fence, bracket)
    return False
  if control_character:
    return _is_cut_off_at(stripped, bracket)
  return False


def _parse_json_from_text(text: str) -> Optional[Any]:
  """Extracts and parses JSON from LLM response text.

  Usually returns a dict, but can return a list (or another JSON value) when
  that is what the reply holds, so callers that need an object must check
  for a dict.
  """
  if not text:
    return None

  # Strip markdown fences first
  stripped = strip_markdown_fences(text)
  try:
    return json.loads(stripped)
  except (json.JSONDecodeError, TypeError):
    stripped = _fence_body_with_multiline_strings(text, stripped) or stripped
  except (ValueError, RecursionError):
    # Decoding hit an integer longer than Python's digit limit or nesting
    # too deep to decode. The decoder raises these before it reaches the end,
    # so the text may not even be valid JSON. Either way it isn't usable, and
    # retrying from the first "{" could return just one element of it.
    return None

  # Try raw JSON extraction from surrounding prose.
  decoder = json.JSONDecoder()
  brace = stripped.find("{")
  # A JSON array before the first "{" is returned only when it holds that
  # "{", e.g. 'Here are the scores: [{...}, {...}]'. Brackets in the prose
  # that end before it, like "[1]", "tool_calls[0]" or "- [ ]", are skipped
  # so they can't hide the object that follows. With no "{" at all, the
  # first array found is returned. An array that is cut off before it
  # closes makes the reply unusable.
  end_of_scan = brace if brace != -1 else len(stripped)
  # strip_markdown_fences only removes fences that start the reply, so after
  # prose ('Here it is:\n```json\n[...]\n```') the closing fence is still
  # there. An array that was cut off before it fails on the fence rather than
  # at the end of the text, so it is checked again without the fence.
  before_fence = (
      stripped[: len(stripped) - 3].rstrip()
      if stripped.endswith("```")
      else None
  )
  bracket = stripped.find("[", 0, end_of_scan)
  failed = 0
  while bracket != -1 and failed < _MAX_ARRAY_STARTS:
    try:
      result, end = decoder.raw_decode(stripped, bracket)
    except json.JSONDecodeError as e:
      if _is_cut_off(stripped, e) or _is_cut_off_on_recheck(
          stripped, before_fence, bracket, e
      ):
        # The array was cut off before it closed, as in '[{"a": 1}, {"b":'
        # or '[{"a": 1}, {"b": tru'.
        # Everything after the "[" was read as part of it, so falling back to
        # the first "{" would return one element as if it were the whole
        # reply.
        return None
      failed += 1
      next_start = bracket + 1
    except (ValueError, RecursionError):
      # Can't be decoded (see above): falling back to the first "{" could
      # return just one element of it.
      return None
    else:
      if brace == -1 or end > brace:
        return result
      next_start = end
    bracket = stripped.find("[", next_start, end_of_scan)

  if brace == -1:
    return None
  try:
    result, _ = decoder.raw_decode(stripped, brace)
    return result
  except (ValueError, RecursionError):
    # Not JSON, or JSON that can't be decoded (see above).
    return None


def _extract_json_from_text(text: str) -> Optional[str]:
  """Extracts raw JSON string out of text block, handles braces and spaces."""
  if not text:
    return None
  text = text.strip()
  if text.startswith("```"):
    json_str = strip_markdown_fences(text)
  else:
    json_str = None
  if not json_str:
    if "{" in text:
      try:
        start = text.index("{")
        brace_count = 0
        end = start
        for i, char in enumerate(text[start:], start):
          if char == "{":
            brace_count += 1
          elif char == "}":
            brace_count -= 1
            if brace_count == 0:
              end = i + 1
              break
        json_str = text[start:end]
      except (ValueError, IndexError):
        pass
  if json_str:
    json_str = json_str.strip()
    json_str = "".join(
        char for char in json_str if char >= " " or char in "\n\r\t"
    )
  return json_str
