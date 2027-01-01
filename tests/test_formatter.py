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

"""Tests for the output formatter."""

from datetime import datetime
from datetime import timezone
import enum
import io
import json
import sys

import pytest

from bigquery_agent_analytics.eval_suite import EvalCategory
from bigquery_agent_analytics.evaluators import EvaluationReport
from bigquery_agent_analytics.formatter import format_output
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace

_NOW = datetime(2026, 3, 12, 10, 0, 0, tzinfo=timezone.utc)


class TestFormatJson:

  def test_dict(self):
    out = format_output({"key": "val"}, "json")
    parsed = json.loads(out)
    assert parsed == {"key": "val"}

  def test_trace(self):
    trace = Trace(
        trace_id="t1",
        session_id="s1",
        spans=[
            Span(
                event_type="LLM_REQUEST",
                agent=None,
                timestamp=_NOW,
                content={},
                attributes={},
            )
        ],
        start_time=_NOW,
    )
    out = format_output(trace, "json")
    parsed = json.loads(out)
    assert parsed["trace_id"] == "t1"
    assert isinstance(parsed["start_time"], str)

  def test_datetime_in_dict(self):
    out = format_output({"ts": _NOW}, "json")
    parsed = json.loads(out)
    assert "2026-03-12" in parsed["ts"]

  def test_indented(self):
    out = format_output({"a": 1}, "json")
    assert "\n" in out  # indent=2 produces multiline


class TestFormatText:

  def test_uses_summary(self):
    report = EvaluationReport(
        dataset="test",
        evaluator_name="latency",
        total_sessions=10,
        passed_sessions=8,
        created_at=_NOW,
    )
    out = format_output(report, "text")
    # .summary() includes the evaluator name
    assert "latency" in out

  def test_trace_render_no_double_print(self):
    trace = Trace(
        trace_id="t1",
        session_id="s1",
        spans=[
            Span(
                event_type="LLM_REQUEST",
                agent=None,
                timestamp=_NOW,
                content={},
                attributes={},
            )
        ],
    )
    captured = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = captured
    try:
      out = format_output(trace, "text")
    finally:
      sys.stdout = old_stdout
    # render() should NOT leak to stdout
    assert captured.getvalue() == ""
    # but the returned string should have the trace content
    assert "t1" in out

  def test_fallback_to_json(self):
    out = format_output({"plain": "dict"}, "text")
    parsed = json.loads(out)
    assert parsed["plain"] == "dict"


class TestFormatTable:

  def test_list_of_dicts(self):
    data = [
        {"name": "alice", "score": 0.9},
        {"name": "bob", "score": 0.7},
    ]
    out = format_output(data, "table")
    lines = out.strip().split("\n")
    assert len(lines) == 4  # header + separator + 2 rows
    assert "name" in lines[0]
    assert "score" in lines[0]
    assert "---" in lines[1]
    assert "alice" in lines[2]

  def test_flat_dict(self):
    out = format_output({"key": "val", "num": 42}, "table")
    assert "key" in out
    assert "val" in out

  def test_heterogeneous_rows_include_all_columns(self):
    data = [
        {"a": 1},
        {"a": 2, "b": 3},
    ]
    out = format_output(data, "table")
    lines = out.strip().split("\n")
    # Header must include both "a" and "b"
    assert "a" in lines[0]
    assert "b" in lines[0]
    # Second data row should show value for "b"
    assert "3" in lines[3]

  def test_header_longer_than_value_cap_keeps_columns_aligned(self):
    long_key = "average_latency_ms_for_successful_tool_calls"  # 44 chars
    data = [{long_key: 12.5, "agent": "planner"}]
    lines = format_output(data, "table").split("\n")
    header, separator, row = lines
    assert header.startswith(long_key + "  ")
    assert len(header) == len(separator) == len(row)
    assert header.index("agent") == row.index("planner")

  def test_long_value_under_a_long_header_is_cut_to_the_header_width(self):
    long_key = "average_latency_ms_for_successful_tool_calls"  # 44 chars
    lines = format_output([{long_key: "x" * 60}], "table").split("\n")
    assert lines[0] == long_key
    assert lines[1] == "-" * len(long_key)
    assert lines[2] == "x" * len(long_key)

  def test_long_values_are_still_cut_at_40_characters(self):
    lines = format_output([{"v": "x" * 60}], "table").split("\n")
    assert lines[2] == "x" * 40

  def test_line_breaks_in_a_value_stay_on_its_row(self):
    data = [
        {"error": "line one\nline two", "tool": "search"},
        {"error": "tab\there\r\nend", "tool": "fetch"},
    ]
    lines = format_output(data, "table").split("\n")
    assert len(lines) == 4  # header + separator + 2 rows
    assert lines[2].startswith("line one line two")
    assert lines[3].startswith("tab here  end")
    assert lines[0].index("tool") == lines[2].index("search")
    assert lines[0].index("tool") == lines[3].index("fetch")

  def test_line_breaks_in_a_flat_dict_value_stay_on_its_line(self):
    out = format_output({"error": "line one\nline two", "n": 1}, "table")
    assert out.split("\n") == ["error  line one line two", "n      1"]

  @pytest.mark.parametrize(
      "brk",
      ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
  )
  def test_other_line_breaks_in_a_value_stay_on_its_row(self, brk):
    data = [{"error": f"one{brk}two", "tool": "search"}]
    lines = format_output(data, "table").splitlines()
    assert len(lines) == 3  # header + separator + 1 row
    assert lines[2].startswith("one two")
    assert lines[0].index("tool") == lines[2].index("search")
    flat = format_output({"error": f"one{brk}two"}, "table")
    assert flat.splitlines() == ["error  one two"]

  def test_line_breaks_in_keys_stay_on_the_header_line(self):
    lines = format_output([{"a\nb": 1, "c": 2}], "table").split("\n")
    assert len(lines) == 3
    assert lines[0] == "a b  c"
    assert lines[2].index("2") == lines[0].index("c")
    flat = format_output({"a\nb": 1, "c": 2}, "table")
    assert flat.split("\n") == ["a b  1", "c    2"]

  def test_keys_with_the_same_label_keep_their_own_columns(self):
    # "a\nb" and "a b" both display as "a b"; each column keeps its own
    # values even when the keys come in a different order in a later row.
    rows = [{"a\nb": 1, "a b": 2}, {"a b": 3, "a\nb": 4}]
    lines = format_output(rows, "table").split("\n")
    assert lines[0] == "a b  a b"
    assert lines[2].split() == ["1", "2"]
    assert lines[3].split() == ["4", "3"]

  def test_line_breaks_in_scalar_list_items_stay_on_one_line(self):
    out = format_output(["one\ntwo", "three\u2028four"], "table")
    assert out.splitlines() == ["one two", "three four"]

  def test_str_enum_key_header_shows_its_value(self):
    lines = format_output([{EvalCategory.CAPABILITY: 3}], "table").split("\n")
    assert lines[0] == "capability"

  def test_str_enum_key_in_a_flat_dict_shows_its_value(self):
    # Same label as the list-of-dicts header above.
    out = format_output({EvalCategory.CAPABILITY: 3, "x": 1}, "table")
    assert out.split("\n") == ["capability  3", "x           1"]

  def test_str_enum_key_with_a_line_break_in_a_flat_dict(self):
    class Label(str, enum.Enum):
      TWO_LINES = "a\nb"

    assert format_output({Label.TWO_LINES: 1}, "table") == "a b  1"

  def test_plain_enum_key_in_a_flat_dict_keeps_its_name(self):
    class Kind(enum.Enum):
      TOOL = "tool"

    assert format_output({Kind.TOOL: 1}, "table") == "Kind.TOOL  1"

  def test_non_string_keys_in_a_flat_dict(self):
    out = format_output({1: 2, None: 3}, "table")
    assert out.split("\n") == ["1     2", "None  3"]

  def test_non_string_keys_in_a_list_of_dicts(self):
    lines = format_output([{1: 2}], "table").split("\n")
    assert lines == ["1", "-", "2"]

  def test_empty_list(self):
    out = format_output([], "table")
    assert out == "[]"


class TestFormatUnknown:

  def test_raises_on_bad_format(self):
    with pytest.raises(ValueError, match="Unknown format"):
      format_output({}, "csv")
