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

"""Output formatting for CLI and Remote Function responses.

Supports three modes:

* ``json`` -- pretty-printed JSON via ``serialize()``.
* ``text`` -- calls ``.summary()`` or ``.render()`` if available,
  otherwise falls back to JSON.
* ``table`` -- simple columnar layout for lists of dicts.
"""

from __future__ import annotations

from collections.abc import Hashable
import contextlib
import io
import json
from typing import Any

from .serialization import serialize


def format_output(obj: Any, fmt: str = "json") -> str:
  """Format an SDK result for human or machine consumption.

  Args:
      obj: Any SDK return type.
      fmt: One of ``"json"``, ``"text"``, or ``"table"``.

  Returns:
      Formatted string.

  Raises:
      ValueError: If *fmt* is not recognised.
  """
  if fmt == "json":
    return _format_json(obj)
  if fmt == "text":
    return _format_text(obj)
  if fmt == "table":
    return _format_table(obj)
  raise ValueError(
      f"Unknown format: {fmt!r}. " f"Expected 'json', 'text', or 'table'."
  )


# ------------------------------------------------------------------ #
# Internal helpers                                                     #
# ------------------------------------------------------------------ #


def _format_json(obj: Any) -> str:
  return json.dumps(serialize(obj), indent=2)


def _format_text(obj: Any) -> str:
  """Use .summary() or .render() when available, else JSON.

  When calling ``.render()`` (e.g. on ``Trace``), stdout is
  suppressed because ``Trace.render()`` both prints and returns
  the same string.  The caller of ``format_output`` is
  responsible for printing the returned value.
  """
  if hasattr(obj, "summary") and callable(obj.summary):
    return obj.summary()
  if hasattr(obj, "render") and callable(obj.render):
    with contextlib.redirect_stdout(io.StringIO()):
      return obj.render()
  return _format_json(obj)


def _format_table(obj: Any) -> str:
  """Simple columnar format for list-like results."""
  data = serialize(obj)
  if isinstance(data, list) and data:
    if isinstance(data[0], dict):
      return _dict_list_to_table(data)
    return "\n".join(_cell(item) for item in data)
  if isinstance(data, dict):
    return _dict_to_table(data)
  return str(data)


# Line breaks and tabs in a value, column header, dict key or list item
# would split its row or shift the columns after it, so they are shown as
# spaces. The line breaks are the ones str.splitlines() splits on.
_CELL_WHITESPACE = str.maketrans(
    dict.fromkeys("\t\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029", " ")
)


def _cell(value: Any) -> str:
  return str(value).translate(_CELL_WHITESPACE)


def _key_label(key: Hashable) -> str:
  # A str key shows its string value in both table shapes, including a
  # `(str, Enum)` member, whose `str()` is `Class.NAME`. Other keys, such as
  # a plain `Enum` member, keep their `str()` form.
  return _cell(str.__str__(key) if isinstance(key, str) else key)


def _dict_list_to_table(rows: list[dict[Any, Any]]) -> str:
  """Render a list of dicts as a text table."""
  if not rows:
    return ""
  # Collect all keys across all rows to handle heterogeneous dicts.
  seen: dict[Hashable, None] = {}
  for row in rows:
    for k in row:
      seen.setdefault(k, None)
  headers = list(seen)
  labels = {h: _key_label(h) for h in headers}
  col_widths: dict[Hashable, int] = {}
  for h in headers:
    max_val = max(
        (len(_cell(r.get(h, ""))) for r in rows),
        default=0,
    )
    # Values don't widen a column past 40 characters, and each value is cut
    # to its column width. A longer header widens its column, so the
    # header, separator and rows stay aligned.
    col_widths[h] = max(len(labels[h]), min(max_val, 40))

  header_line = "  ".join(labels[h].ljust(col_widths[h]) for h in headers)
  separator = "  ".join("-" * col_widths[h] for h in headers)
  lines = [header_line, separator]
  for row in rows:
    line = "  ".join(
        _cell(row.get(h, ""))[: col_widths[h]].ljust(col_widths[h])
        for h in headers
    )
    lines.append(line)
  return "\n".join(lines)


def _dict_to_table(data: dict[Any, Any]) -> str:
  """Render a flat dict as key-value pairs."""
  if not data:
    return ""
  max_key = max(len(_key_label(k)) for k in data)
  lines = []
  for k, v in data.items():
    lines.append(f"{_key_label(k).ljust(max_key)}  {_cell(v)}")
  return "\n".join(lines)
