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
    pass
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
  # first array found is returned.
  end_of_scan = brace if brace != -1 else len(stripped)
  bracket = stripped.find("[", 0, end_of_scan)
  failed = 0
  while bracket != -1 and failed < _MAX_ARRAY_STARTS:
    try:
      result, end = decoder.raw_decode(stripped, bracket)
    except json.JSONDecodeError:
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
