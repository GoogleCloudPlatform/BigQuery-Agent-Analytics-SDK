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

"""Tests for trace-based evaluation harness."""

import asyncio
from datetime import datetime
from datetime import timezone
from decimal import Decimal
import json
import math
import threading
from unittest.mock import AsyncMock
from unittest.mock import call
from unittest.mock import MagicMock
from unittest.mock import patch

from google.cloud.bigquery.table import Row
import pytest

from bigquery_agent_analytics import trace as trace_module
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.performance_evaluator import PerformanceEvaluator
from bigquery_agent_analytics.trace import AmbiguousSessionError
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope
from bigquery_agent_analytics.trace import TraceSelector
from bigquery_agent_analytics.trace_evaluator import BigQueryTraceEvaluator
from bigquery_agent_analytics.trace_evaluator import EvalStatus
from bigquery_agent_analytics.trace_evaluator import MatchType
from bigquery_agent_analytics.trace_evaluator import ReplayContext
from bigquery_agent_analytics.trace_evaluator import SessionTrace
from bigquery_agent_analytics.trace_evaluator import ToolCall
from bigquery_agent_analytics.trace_evaluator import TraceEvent
from bigquery_agent_analytics.trace_evaluator import TraceReplayRunner
from bigquery_agent_analytics.trace_evaluator import TrajectoryMetrics


class _AmbiguousEq:

  def __eq__(self, other):
    del other
    return self

  def __bool__(self):
    raise TypeError("ambiguous truth value")


_AMBIGUOUS_EQ = _AmbiguousEq()


def _bigquery_row(**values):
  return Row(tuple(values.values()), {key: i for i, key in enumerate(values)})


class TestTraceEvent:
  """Tests for TraceEvent class."""

  def test_from_bigquery_row_basic(self):
    """Test creating TraceEvent from basic BigQuery row."""
    row = {
        "event_type": "TOOL_STARTING",
        "agent": "test_agent",
        "timestamp": datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        "content": '{"tool": "search", "args": {"query": "test"}}',
        "attributes": '{"key": "value"}',
        "span_id": "span-123",
        "parent_span_id": "parent-456",
        "status": "OK",
        "error_message": None,
    }

    event = TraceEvent.from_bigquery_row(row)

    assert event.event_type == "TOOL_STARTING"
    assert event.agent == "test_agent"
    assert event.content == {"tool": "search", "args": {"query": "test"}}
    assert event.attributes == {"key": "value"}
    assert event.span_id == "span-123"
    assert event.status == "OK"

  def test_from_bigquery_row_with_latency(self):
    """Test creating TraceEvent with latency data."""
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "test_agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": '{"total_ms": 500, "time_to_first_token_ms": 100}',
        "status": "OK",
    }

    event = TraceEvent.from_bigquery_row(row)

    assert event.latency_ms == 500

  def test_from_bigquery_row_with_dict_latency(self):
    """Test creating TraceEvent with dict latency data."""
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "test_agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": {"total_ms": 300},
        "status": "OK",
    }

    event = TraceEvent.from_bigquery_row(row)

    assert event.latency_ms == 300

  @pytest.mark.parametrize("value", [None, float("nan")])
  def test_from_bigquery_row_normalizes_non_string_values(self, value):
    event = TraceEvent.from_bigquery_row(
        {
            "event_type": value,
            "content": value,
            "attributes": value,
            "span_id": value,
            "parent_span_id": value,
            "invocation_id": value,
        }
    )

    assert event.event_type == "UNKNOWN"
    assert event.content == {}
    assert event.attributes == {}
    assert event.span_id is None
    assert event.parent_span_id is None
    assert event.invocation_id is None

  @pytest.mark.parametrize(
      ("value", "expected"),
      [
          ("", "UNKNOWN"),
          ("  ", "UNKNOWN"),
          ("\n", "UNKNOWN"),
          (" TOOL_STARTING ", " TOOL_STARTING "),
      ],
  )
  def test_from_bigquery_row_normalizes_blank_event_type(self, value, expected):
    event = TraceEvent.from_bigquery_row({"event_type": value})

    assert event.event_type == expected

  def test_blank_name_selects_blank_and_unknown_rows(self):
    rows = [
        {"event_type": "", "span_id": "empty"},
        {"event_type": "  ", "span_id": "spaces"},
        {"event_type": None, "span_id": "missing"},
        {"event_type": "UNKNOWN", "span_id": "unknown"},
        {"event_type": "LLM_RESPONSE", "span_id": "response"},
    ]
    trace = Trace(
        trace_id="trace-1",
        session_id="session-1",
        spans=[
            *(Span.from_bigquery_row(row) for row in rows),
            Span(
                event_type="",
                agent=None,
                timestamp=datetime.now(timezone.utc),
                span_id="direct-empty",
            ),
        ],
    )

    def selected(names):
      converted = PerformanceEvaluator._to_session_trace(trace, names)
      return [event.span_id for event in converted.events]

    normalized = ["empty", "spaces", "missing", "unknown"]
    assert selected(["  "]) == normalized
    assert selected([""]) == [*normalized, "direct-empty"]
    assert selected(["LLM_RESPONSE"]) == ["response"]

  @pytest.mark.parametrize(
      ("names", "expected"),
      [
          pytest.param(iter(["  "]), ["UNKNOWN"], id="one-pass-iterator"),
          pytest.param([None], [], id="non-string"),
      ],
  )
  def test_unknown_event_type_filter(self, names, expected):
    trace = Trace(
        trace_id="trace-1",
        session_id="session-1",
        spans=[Span.from_bigquery_row({"event_type": "UNKNOWN"})],
    )

    converted = PerformanceEvaluator._to_session_trace(trace, names)

    assert [event.event_type for event in converted.events] == expected

  @staticmethod
  def _read_with_both(field, value):
    """Reads a one-column row with ``TraceEvent`` and with ``Span``."""
    row = {field: value}
    event = getattr(TraceEvent.from_bigquery_row(row), field)
    span = getattr(Span.from_bigquery_row(row), field)
    assert type(event) is type(span)
    assert event == span
    return event

  @pytest.mark.parametrize("field", ["agent", "status"])
  @pytest.mark.parametrize(
      "value, expected",
      [
          (None, None),
          ("", ""),
          (float("nan"), None),
          (7, None),
          (b"x", None),
          ({"a": 1}, None),
      ],
  )
  def test_from_bigquery_row_reads_text_like_span(self, field, value, expected):
    assert self._read_with_both(field, value) == expected

  @pytest.mark.parametrize(
      "value, expected",
      [
          (None, None),
          (float("nan"), None),
          ("", ""),
          ("boom", "boom"),
          (b"boom", "boom"),
          (7, "7"),
          ({"code": 7}, '{"code":7}'),
          ({"code": float("nan")}, '{"code":NaN}'),
          ([1, "x"], '[1,"x"]'),
      ],
  )
  def test_from_bigquery_row_reads_error_message_like_span(
      self, value, expected
  ):
    assert self._read_with_both("error_message", value) == expected

  @pytest.mark.parametrize(
      "value, expected",
      [
          (None, None),
          (5, 5),
          (5.5, 5.5),
          ("5", 5),
          ("not json", None),
          ("NaN", None),
          (float("nan"), None),
          (Decimal("5.5"), 5.5),
          (True, None),
          (b"5", None),
          ([1], None),
          ({}, None),
          ('{"total_ms": 5}', 5),
          ('{"total_ms": NaN}', None),
          ('{"total_ms": "5"}', None),
          ({"total_ms": 5.5}, 5.5),
          ({"total_ms": float("nan")}, None),
          ({"total_ms": float("inf")}, None),
          ({"total_ms": "5"}, None),
          ({"total_ms": True}, None),
          ({"total_ms": [1]}, None),
      ],
  )
  def test_from_bigquery_row_reads_latency_like_span(self, value, expected):
    latency_ms = self._read_with_both("latency_ms", value)
    assert type(latency_ms) is type(expected)
    assert latency_ms == expected

  def test_from_bigquery_row_reads_numpy_values_like_span(self):
    np = pytest.importorskip("numpy")
    for field, value, expected in (
        ("status", np.float32("nan"), None),
        ("error_message", np.float32("nan"), None),
        ("error_message", np.ma.masked, None),
        ("latency_ms", np.int64(5), 5),
        ("latency_ms", np.array('{"total_ms": 5}'), 5),
        ("latency_ms", {"total_ms": np.float32("nan")}, None),
    ):
      assert self._read_with_both(field, value) == expected

  def test_from_bigquery_row_reads_pandas_missing_values_like_span(self):
    pd = pytest.importorskip("pandas")
    for field in ("agent", "status", "error_message", "latency_ms"):
      for value in (pd.NA, pd.NaT):
        assert self._read_with_both(field, value) is None
    assert self._read_with_both("latency_ms", {"total_ms": pd.NA}) is None

  def test_from_bigquery_row_without_a_status_is_ok_like_span(self):
    assert TraceEvent.from_bigquery_row({}).status == "OK"
    assert Span.from_bigquery_row({}).status == "OK"

  @pytest.mark.parametrize("attributes", [["invalid"], False])
  def test_from_bigquery_row_normalizes_non_dict_attributes(self, attributes):
    event = TraceEvent.from_bigquery_row({"attributes": attributes})

    assert event.attributes == {}

  @pytest.mark.parametrize(
      "attributes",
      ["[]", "false", "null", "0", '""', "[1]", "true", "1", '"text"'],
  )
  def test_from_bigquery_row_normalizes_serialized_non_dict_attributes(
      self, attributes
  ):
    event = TraceEvent.from_bigquery_row({"attributes": attributes})

    assert event.attributes == {}

  @pytest.mark.parametrize(
      "value, expected",
      [
          (False, "false"),
          (0, "0"),
          ([], "[]"),
          (["sku-1", "sku-2"], '["sku-1","sku-2"]'),
      ],
  )
  def test_from_bigquery_row_keeps_decoded_json_answers(self, value, expected):
    for content in (value, json.dumps(value)):
      event = TraceEvent.from_bigquery_row(
          _bigquery_row(
              event_type="AGENT_RESPONSE", content=content, attributes={}
          )
      )

      assert event.content == value
      trace = SessionTrace(session_id="session", user_id="user", events=[event])
      assert trace.extract_final_response() == expected

  @pytest.mark.parametrize(
      "content, expected_content, expected_response",
      [
          ("NaN", {"raw": "NaN"}, "NaN"),
          ("Infinity", {"raw": "Infinity"}, "Infinity"),
          ("-Infinity", {"raw": "-Infinity"}, "-Infinity"),
          ('"NaN"', "NaN", "NaN"),
          ("1.5", 1.5, "1.5"),
      ],
  )
  def test_from_bigquery_row_keeps_nonstandard_constants_as_text(
      self, content, expected_content, expected_response
  ):
    event = TraceEvent.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=content, attributes={}
        )
    )

    assert event.content == expected_content
    trace = SessionTrace(session_id="session", user_id="user", events=[event])
    assert trace.extract_final_response() == expected_response

  def test_from_bigquery_row_keeps_nested_nonstandard_constant(self):
    content = '{"response": "hi", "score": NaN}'

    event = TraceEvent.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=content, attributes={}
        )
    )

    assert event.content["response"] == "hi"
    assert math.isnan(event.content["score"])
    trace = SessionTrace(session_id="session", user_id="user", events=[event])
    assert trace.extract_final_response() == "hi"

  @pytest.mark.parametrize(
      ("kind", "expected"),
      [
          ("object", ["sku-1", "sku-2"]),
          ("nested_dict", {"response": [1, 2]}),
          ("nested_object", [{"ids": ["a", "b"]}, 1]),
          (
              "datetime",
              ["2024-01-01T00:00:00.000000000", None],
          ),
      ],
  )
  def test_from_bigquery_row_normalizes_numpy_array_content(
      self, kind, expected
  ):
    np = pytest.importorskip("numpy")
    content = {
        "object": np.array(["sku-1", "sku-2"], dtype=object),
        "nested_dict": {"response": np.array([1, 2])},
        "nested_object": np.array(
            [{"ids": np.array(["a", "b"])}, np.int64(1)], dtype=object
        ),
        "datetime": np.array(["2024-01-01", "NaT"], dtype="datetime64[ns]"),
    }[kind]

    event = TraceEvent.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content=content,
            attributes={},
        )
    )
    python_event = TraceEvent.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=expected, attributes={}
        )
    )

    assert event.content == expected
    if kind == "nested_dict":
      assert type(event.content["response"][0]) is int
    elif kind == "nested_object":
      assert type(event.content[0]["ids"][0]) is str
      assert type(event.content[1]) is int
    trace = SessionTrace(session_id="session", user_id="user", events=[event])
    python_trace = SessionTrace(
        session_id="session", user_id="user", events=[python_event]
    )
    assert (
        trace.extract_final_response() == python_trace.extract_final_response()
    )
    if kind == "object":
      assert trace.extract_final_response() == '["sku-1","sku-2"]'

  @pytest.mark.parametrize(
      ("kind", "expected", "expected_type"),
      [
          ("bool", False, bool),
          ("int", 0, int),
          (
              "datetime",
              "2024-01-01T00:00:00.000000000",
              str,
          ),
          ("str_json", {"response": "ok"}, dict),
          ("nan", {}, dict),
          ("nat", {}, dict),
      ],
  )
  def test_from_bigquery_row_normalizes_numpy_scalar_content(
      self, kind, expected, expected_type
  ):
    np = pytest.importorskip("numpy")
    values = {
        "bool": np.bool_(False),
        "int": np.int64(0),
        "datetime": np.datetime64("2024-01-01T00:00:00", "ns"),
        "nan": np.float32("nan"),
        "nat": np.datetime64("NaT"),
        "str_json": np.str_('{"response": "ok"}'),
    }

    event = TraceEvent.from_bigquery_row({"content": values[kind]})

    assert event.content == expected
    assert type(event.content) is expected_type

  def test_from_bigquery_row_normalizes_nested_numpy_nan_content(self):
    np = pytest.importorskip("numpy")
    event = TraceEvent.from_bigquery_row(
        {"content": {"response": {"score": np.float32("nan")}}}
    )

    assert event.content == {"response": {"score": None}}
    assert json.loads(json.dumps(event.content, allow_nan=False)) == {
        "response": {"score": None}
    }

  def test_from_bigquery_row_normalizes_numpy_dict_keys(self):
    np = pytest.importorskip("numpy")

    event = TraceEvent.from_bigquery_row(
        {"content": {np.str_("outer"): {np.int64(1): "value"}}}
    )

    assert event.content == {"outer": {1: "value"}}
    assert type(next(iter(event.content))) is str
    assert type(next(iter(event.content["outer"]))) is int

  @pytest.mark.parametrize(
      ("text", "expected"),
      [
          ('{"text": "hi"}', {"text": "hi"}),
          ("not JSON", {"raw": "not JSON"}),
      ],
      ids=("json-object", "non-json-text"),
  )
  def test_from_bigquery_row_decodes_zero_dimensional_numpy_content(
      self, text, expected
  ):
    np = pytest.importorskip("numpy")

    event = TraceEvent.from_bigquery_row({"content": np.array(text)})

    assert event.content == expected

  def test_from_bigquery_row_decodes_zero_dimensional_numpy_json_number(self):
    np = pytest.importorskip("numpy")

    array_content = TraceEvent.from_bigquery_row({"content": np.array("5")})
    string_content = TraceEvent.from_bigquery_row({"content": "5"})

    assert array_content.content == string_content.content == 5

  def test_from_bigquery_row_keeps_zero_dimensional_numpy_datetime_content(
      self,
  ):
    np = pytest.importorskip("numpy")

    event = TraceEvent.from_bigquery_row(
        {"content": np.array("2024-01-01", dtype="datetime64[D]")}
    )

    assert event.content == "2024-01-01"

  def test_from_bigquery_row_decodes_zero_dimensional_numpy_attributes(self):
    np = pytest.importorskip("numpy")

    event = TraceEvent.from_bigquery_row(
        {"attributes": np.array('{"source": "numpy"}')}
    )

    assert event.attributes == {"source": "numpy"}

  @pytest.mark.parametrize("kind", ("matrix", "recursive"))
  def test_from_bigquery_row_keeps_numpy_attributes(self, kind):
    np = pytest.importorskip("numpy")
    if kind == "matrix":
      value = np.array([[1, 2]]).view(np.matrix)
      key = "m"
    else:
      value = []
      value.append(value)
      key = "recursive"
    row_attributes = {key: value}
    expected_attributes = row_attributes
    expected_value = value

    event = TraceEvent.from_bigquery_row({"attributes": row_attributes})

    assert event.attributes is expected_attributes
    assert event.attributes[key] is expected_value
    row_attributes["after_load"] = True
    assert event.attributes["after_load"]
    if kind == "recursive":
      assert event.attributes[key][0] is expected_value

  def test_from_bigquery_row_rejects_non_text_numpy_attributes(self):
    np = pytest.importorskip("numpy")
    recursive = np.empty((), dtype=object)
    recursive[()] = recursive
    values = [
        np.ma.masked,
        np.ma.array('{"masked": true}', mask=True),
        recursive,
        np.array(7),
        np.array(True),
        np.array(b'{"a": 1}'),
        np.array([[1, 2]]),
    ]

    for value in values:
      event = TraceEvent.from_bigquery_row({"attributes": value})

      assert event.attributes == {}

  def test_from_bigquery_row_rejects_object_wrapped_attribute_dict(self):
    np = pytest.importorskip("numpy")
    attributes = np.array({"source_event_id": "leaked"}, dtype=object)

    event = TraceEvent.from_bigquery_row({"attributes": attributes})

    assert event.attributes == {}

  def test_from_bigquery_row_handles_recursive_attribute_json(
      self, monkeypatch
  ):
    np = pytest.importorskip("numpy")

    def raise_recursion_error(text):
      del text
      raise RecursionError("forced recursive JSON failure")

    monkeypatch.setattr(trace_module.json, "loads", raise_recursion_error)

    for attributes in ('{"nested": null}', np.array('{"nested": null}')):
      event = TraceEvent.from_bigquery_row({"attributes": attributes})

      assert event.attributes == {}

  def test_from_bigquery_row_decodes_attribute_json(self):
    np = pytest.importorskip("numpy")

    for attributes in ('{"source": "text"}', np.array('{"source": "text"}')):
      event = TraceEvent.from_bigquery_row({"attributes": attributes})

      assert event.attributes == {"source": "text"}

  @pytest.mark.parametrize("text", ("[]", "1", "null"))
  def test_from_bigquery_row_rejects_non_object_json_attributes(self, text):
    np = pytest.importorskip("numpy")

    assert TraceEvent.from_bigquery_row({"attributes": text}).attributes == {}
    assert (
        TraceEvent.from_bigquery_row({"attributes": np.array(text)}).attributes
        == {}
    )

  def test_from_bigquery_row_normalizes_guarded_numpy_content(self):
    np = pytest.importorskip("numpy")
    zero_dimensional = np.empty((), dtype=object)
    zero_dimensional[()] = zero_dimensional
    one_dimensional = np.empty(1, dtype=object)
    one_dimensional[0] = one_dimensional
    cyclic = {}
    cyclic["self"] = cyclic
    matrix = np.array([[1, 2]]).view(np.matrix)

    assert TraceEvent.from_bigquery_row({"content": np.ma.masked}).content == {}
    assert (
        TraceEvent.from_bigquery_row({"content": zero_dimensional}).content
        == {}
    )
    assert TraceEvent.from_bigquery_row(
        {"content": one_dimensional}
    ).content == [None]
    assert TraceEvent.from_bigquery_row({"content": cyclic}).content == {
        "self": None
    }
    assert TraceEvent.from_bigquery_row({"content": matrix}).content == [[1, 2]]

  @pytest.mark.parametrize(
      ("zero_dimensional", "partial", "expected"),
      [
          (False, False, [(1, 2.0), (3, 4.0)]),
          (False, True, [(1, None), (None, 4.0)]),
          (True, False, (1, 2.0)),
          (True, True, (1, None)),
      ],
  )
  def test_from_bigquery_row_normalizes_structured_masked_content(
      self, zero_dimensional, partial, expected
  ):
    np = pytest.importorskip("numpy")
    dtype = [("a", "i8"), ("b", "f8")]
    if zero_dimensional:
      data = (1, 2.0)
      mask = (False, partial)
    else:
      data = [(1, 2.0), (3, 4.0)]
      mask = (
          [(False, True), (True, False)]
          if partial
          else [(False, False), (False, False)]
      )
    content = np.ma.array(data, mask=mask, dtype=dtype)

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == expected

  def test_from_bigquery_row_keeps_nested_masked_array_objects(self):
    np = pytest.importorskip("numpy")
    data = np.empty((), dtype=[("objects", "O", (2,))])
    data["objects"][0] = np.ma.array([[1, 2]])
    data["objects"][1] = np.ma.array([[3, 4]])
    mask = np.zeros((), dtype=[("objects", "?", (2,))])
    content = np.ma.array(data, mask=mask)

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == ([[[1, 2]], [[3, 4]]],)

  @pytest.mark.parametrize("zero_dimensional", [False, True])
  def test_from_bigquery_row_checks_mask_before_object_cell(
      self, zero_dimensional
  ):
    np = pytest.importorskip("numpy")
    if zero_dimensional:
      data = np.empty((), dtype=object)
      data[()] = np.array([1, 2])
      content = np.ma.array(data, mask=True)
      expected = {}
    else:
      data = np.empty(2, dtype=object)
      data[0] = np.array([1, 2])
      data[1] = np.array([3, 4])
      content = np.ma.array(data, mask=[True, False])
      expected = [None, [3, 4]]

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == expected

  def test_from_bigquery_row_does_not_read_masked_self_reference(self):
    np = pytest.importorskip("numpy")
    data = np.empty(1, dtype=object)
    data[0] = data
    content = np.ma.array(data, mask=[True])

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == [None]

  def test_from_bigquery_row_normalizes_nested_structured_masks(self):
    np = pytest.importorskip("numpy")
    dtype = [
        ("inner", [("x", "f8"), ("y", "f8")]),
        ("z", "f8"),
    ]
    partially_masked = np.ma.array(
        [((1.0, 2.0), 3.0)],
        mask=[((True, False), False)],
        dtype=dtype,
    )
    with_nan = np.ma.array(
        [((1.0, np.nan), 3.0), ((4.0, 5.0), 6.0)],
        mask=[((False, False), False), ((False, False), True)],
        dtype=dtype,
    )

    assert TraceEvent.from_bigquery_row(
        {"content": partially_masked}
    ).content == [((None, 2.0), 3.0)]
    assert TraceEvent.from_bigquery_row({"content": with_nan}).content == [
        ((1.0, None), 3.0),
        ((4.0, 5.0), None),
    ]

  def test_from_bigquery_row_normalizes_structured_scalar_fields(self):
    np = pytest.importorskip("numpy")
    content = np.array(
        [(np.nan, np.datetime64("2026-01-01"), np.timedelta64(5, "s"))],
        dtype=[("score", "f8"), ("date", "M8[D]"), ("duration", "m8[s]")],
    )

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == [(None, "2026-01-01", "5 seconds")]

  def test_from_bigquery_row_normalizes_cyclic_structured_object_field(self):
    np = pytest.importorskip("numpy")
    content = np.ma.array(
        np.zeros(1, dtype=[("number", "i8"), ("object", "O")]),
        mask=[(False, False)],
    )
    content.data["object"][0] = content.data

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == [(0, [(0, None)])]

  def test_from_bigquery_row_normalizes_single_genfromtxt_row(self):
    np = pytest.importorskip("numpy")
    content = np.genfromtxt(
        ["1,2"],
        delimiter=",",
        dtype=[("a", "f8"), ("b", "f8")],
        usemask=True,
    )

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == (1.0, 2.0)

  @pytest.mark.parametrize(
      ("array", "expected"),
      [
          ("float32", [[0.5, None]]),
          ("datetime64", [["2026-01-01"]]),
          ("timedelta64", [["5 seconds"]]),
      ],
  )
  def test_from_bigquery_row_normalizes_matrix_like_array(
      self, array, expected
  ):
    np = pytest.importorskip("numpy")
    if array == "float32":
      base = np.array([[0.5, np.nan]], dtype=np.float32)
    elif array == "datetime64":
      base = np.array([[np.datetime64("2026-01-01")]])
    else:
      base = np.array([[np.timedelta64(5, "s")]])

    array_content = TraceEvent.from_bigquery_row({"content": base}).content
    matrix_content = TraceEvent.from_bigquery_row(
        {"content": base.view(np.matrix)}
    ).content

    assert matrix_content == array_content == expected

  def test_from_bigquery_row_normalizes_masked_matrix(self):
    np = pytest.importorskip("numpy")
    content = np.ma.array(np.array([[1, 2]]).view(np.matrix))

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == [[1, 2]]

  def test_from_bigquery_row_handles_matrix_iteration_error(self, monkeypatch):
    np = pytest.importorskip("numpy")

    class RaisingArray(np.ndarray):

      def __iter__(self):
        raise RuntimeError("iteration failed")

    content = np.array([[1, 2]]).view(np.matrix)
    uniterable = np.asarray(content).view(RaisingArray)
    monkeypatch.setattr(np, "asarray", lambda value: uniterable)

    event = TraceEvent.from_bigquery_row({"content": content})

    assert event.content == {}

  def test_from_bigquery_row_handles_json_integer_limit(self):
    import sys

    np = pytest.importorskip("numpy")
    get_limit = getattr(sys, "get_int_max_str_digits", lambda: 0)
    limit = get_limit()
    if not limit:
      pytest.skip("Python integer string conversion limit is disabled")
    text = "1" * (limit + 1)

    for attributes in (text, np.array(text)):
      event = TraceEvent.from_bigquery_row(
          {"content": text, "attributes": attributes}
      )

      assert event.content == {"raw": text}
      assert event.attributes == {}

  def test_from_bigquery_row_handles_recursive_content_json(self, monkeypatch):
    text = '{"nested": null}'

    def raise_recursion_error(value):
      del value
      raise RecursionError("forced recursive JSON failure")

    monkeypatch.setattr(trace_module.json, "loads", raise_recursion_error)

    event = TraceEvent.from_bigquery_row({"content": text, "attributes": {}})

    assert event.content == {"raw": text}

  @pytest.mark.parametrize(
      ("earlier_response", "expected"),
      [(None, None), ("first answer", "first answer")],
      ids=("no-earlier-response", "earlier-response"),
  )
  @pytest.mark.parametrize("dtype", ("float32", "float64"), ids=str)
  def test_from_bigquery_row_numpy_nan_response_is_empty(
      self, earlier_response, expected, dtype
  ):
    np = pytest.importorskip("numpy")
    events = []
    if earlier_response is not None:
      events.append(
          TraceEvent.from_bigquery_row(
              _bigquery_row(
                  event_type="AGENT_RESPONSE",
                  content={"response": earlier_response},
                  attributes={},
              )
          )
      )
    event = TraceEvent.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content={"response": getattr(np, dtype)("nan")},
            attributes={},
        )
    )

    assert event.content == {"response": None}
    trace = SessionTrace(
        session_id="session", user_id="user", events=[*events, event]
    )
    assert trace.extract_final_response() == expected

  def test_from_bigquery_row_keeps_plain_python_content_object(self):
    row_content = {"text": "hello"}
    row_attributes = {"model": "test"}
    expected_content = row_content
    expected_attributes = row_attributes

    event = TraceEvent.from_bigquery_row(
        {"content": row_content, "attributes": row_attributes}
    )

    assert event.content is expected_content
    assert event.attributes is expected_attributes
    row_content["after_load"] = True
    row_attributes["after_load"] = True
    assert event.content["after_load"]
    assert event.attributes["after_load"]

  def test_from_bigquery_row_normalizes_nullable_values(self):
    pd = pytest.importorskip("pandas")

    event = TraceEvent.from_bigquery_row(
        {
            "event_type": pd.NA,
            "content": pd.NA,
            "attributes": pd.NA,
            "span_id": pd.NA,
            "parent_span_id": pd.NA,
            "invocation_id": pd.NA,
        }
    )

    assert event.event_type == "UNKNOWN"
    assert event.content == {}
    assert event.attributes == {}
    assert event.span_id is None
    assert event.parent_span_id is None
    assert event.invocation_id is None

  @pytest.mark.parametrize("value", [None, float("nan")])
  def test_from_bigquery_row_missing_content_has_no_final_response(self, value):
    event = TraceEvent.from_bigquery_row(
        _bigquery_row(event_type="AGENT_RESPONSE", content=value, attributes={})
    )

    assert event.content == {}
    trace = SessionTrace(session_id="session", user_id="user", events=[event])
    assert trace.extract_final_response() is None

  def test_from_bigquery_row_nullable_content_has_no_final_response(self):
    pd = pytest.importorskip("pandas")
    event = TraceEvent.from_bigquery_row(
        _bigquery_row(event_type="AGENT_RESPONSE", content=pd.NA, attributes={})
    )

    assert event.content == {}
    trace = SessionTrace(session_id="session", user_id="user", events=[event])
    assert trace.extract_final_response() is None


class TestSessionTrace:
  """Tests for SessionTrace class."""

  def test_extract_tool_trajectory(self):
    """Test extracting tool trajectory from events."""
    events = [
        TraceEvent(
            event_type="TOOL_STARTING",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "search", "args": {"query": "weather"}},
            attributes={},
            span_id="span-1",
        ),
        TraceEvent(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "search", "result": {"data": "sunny"}},
            attributes={},
            span_id="span-1",
        ),
        TraceEvent(
            event_type="TOOL_STARTING",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "format", "args": {}},
            attributes={},
            span_id="span-2",
        ),
        TraceEvent(
            event_type="TOOL_ERROR",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "format"},
            attributes={},
            span_id="span-2",
            status="ERROR",
            error_message="Format failed",
        ),
    ]

    trace = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=events,
    )

    tool_calls = trace.extract_tool_trajectory()

    assert len(tool_calls) == 2
    assert tool_calls[0].tool_name == "search"
    assert tool_calls[0].args == {"query": "weather"}
    assert tool_calls[0].status == "OK"
    assert tool_calls[1].tool_name == "format"
    assert tool_calls[1].status == "ERROR"

  def test_extract_tool_trajectory_ignores_nullable_row_values(self):
    pd = pytest.importorskip("pandas")
    timestamp = datetime.now(timezone.utc)
    events = [
        TraceEvent.from_bigquery_row(
            {
                "event_type": pd.NA,
                "timestamp": timestamp,
                "content": pd.NA,
                "attributes": pd.NA,
                "span_id": pd.NA,
            }
        ),
        TraceEvent.from_bigquery_row(
            {
                "event_type": "TOOL_STARTING",
                "timestamp": timestamp,
                "content": {"tool": "search", "args": {"q": "weather"}},
                "attributes": {},
                "span_id": "span-1",
            }
        ),
        TraceEvent.from_bigquery_row(
            {
                "event_type": "TOOL_COMPLETED",
                "timestamp": timestamp,
                "content": {"tool": "search", "result": {"sunny": True}},
                "attributes": {},
                "span_id": "span-1",
            }
        ),
    ]
    trace = SessionTrace(session_id="sess-1", user_id=None, events=events)

    tool_calls = trace.extract_tool_trajectory()

    assert len(tool_calls) == 1
    assert tool_calls[0].tool_name == "search"
    assert tool_calls[0].args == {"q": "weather"}
    assert tool_calls[0].result == {"sunny": True}

  @pytest.mark.parametrize(
      "event_type_factory",
      [
          pytest.param(lambda: None, id="none"),
          pytest.param(lambda: float("nan"), id="nan"),
          pytest.param(lambda: 7, id="int"),
          pytest.param(lambda: _AMBIGUOUS_EQ, id="ambiguous-eq"),
          pytest.param(
              lambda: pytest.importorskip("pandas").NA, id="pandas-na"
          ),
      ],
  )
  def test_extract_tool_trajectory_ignores_non_string_event_type(
      self, event_type_factory
  ):
    timestamp = datetime.now(timezone.utc)

    def event(event_type, content, *, offset=0):
      return TraceEvent(
          event_type=event_type,
          agent="agent",
          timestamp=timestamp.replace(microsecond=offset),
          content=content,
          attributes={},
          span_id="span-1",
      )

    bad_event_type = event_type_factory()
    trace = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=[
            event(bad_event_type, {}, offset=0),
            event(
                "TOOL_STARTING",
                {"tool": "search", "args": {"q": "weather"}},
            ),
            event(bad_event_type, {}, offset=1),
            event(
                "TOOL_COMPLETED",
                {"tool": "search", "result": {"sunny": True}},
                offset=2,
            ),
            event(bad_event_type, {}, offset=3),
        ],
    )

    assert trace.extract_tool_trajectory() == [
        ToolCall(
            tool_name="search",
            args={"q": "weather"},
            result={"sunny": True},
        )
    ]

  @pytest.mark.parametrize("terminal_type", ["TOOL_COMPLETED", "TOOL_ERROR"])
  def test_extract_tool_trajectory_pairs_tied_terminal_before_start(
      self, terminal_type
  ):
    """Shared resolver tie-breaks must not erase the tool arguments."""
    timestamp = datetime.now(timezone.utc)
    events = [
        TraceEvent(
            event_type=terminal_type,
            agent="agent",
            timestamp=timestamp,
            content={"tool": "search", "result": {"data": "sunny"}},
            attributes={},
            span_id="span-1",
            error_message=(
                "search failed" if terminal_type == "TOOL_ERROR" else None
            ),
        ),
        TraceEvent(
            event_type="TOOL_STARTING",
            agent="agent",
            timestamp=timestamp,
            content={"tool": "search", "args": {"query": "weather"}},
            attributes={},
            span_id="span-1",
        ),
    ]

    trace = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=events,
    )

    tool_calls = trace.extract_tool_trajectory()

    assert len(tool_calls) == 1
    assert tool_calls[0].args == {"query": "weather"}

  def test_extract_final_response_from_agent_completed(self):
    """Test extracting final response from AGENT_COMPLETED event."""
    events = [
        TraceEvent(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"response": "The weather is sunny."},
            attributes={},
        ),
    ]

    trace = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=events,
    )

    response = trace.extract_final_response()

    assert response == "The weather is sunny."

  def test_extract_final_response_fallback_to_llm(self):
    """Test fallback to LLM_RESPONSE for final response."""
    events = [
        TraceEvent(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"response": "LLM says hello."},
            attributes={},
        ),
    ]

    trace = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=events,
    )

    response = trace.extract_final_response()

    assert response == "LLM says hello."

  @pytest.mark.parametrize(
      "event_type",
      [None, pytest.param("pandas_na", id="pd.NA"), float("nan"), 5],
  )
  def test_extract_final_response_ignores_non_string_event_type(
      self, event_type
  ):
    if event_type == "pandas_na":
      event_type = pytest.importorskip("pandas").NA
    timestamp = datetime.now(timezone.utc)
    events = [
        TraceEvent(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=timestamp,
            content={"response": "answer"},
            attributes={},
        ),
        TraceEvent(
            event_type=event_type,
            agent="agent",
            timestamp=timestamp,
            content={"response": "not an answer"},
            attributes={},
        ),
    ]
    trace = SessionTrace(session_id="sess-1", user_id="user-1", events=events)

    assert trace.extract_final_response() == "answer"

  @staticmethod
  def _llm_turns(*contents):
    ts = datetime.now(timezone.utc)
    return [
        TraceEvent(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content=c,
            attributes={},
        )
        for c in contents
    ]

  @pytest.mark.parametrize(
      "last_turn",
      [
          {"response": "call: run_python"},
          {"response": "text: 'Let me check the file.' | call: preview_file"},
          "call: run_python",
      ],
  )
  def test_extract_final_response_skips_tool_call_turn(self, last_turn):
    """A run that stops on a tool call has no answer to match.

    The earlier text turn was the model thinking aloud, not its answer.
    """
    events = self._llm_turns({"response": "I will load the data."}, last_turn)
    trace = SessionTrace(session_id="sess-1", user_id="user-1", events=events)

    assert trace.extract_final_response() is None

  @pytest.mark.parametrize(
      "turns, expected",
      [
          (("call: run_python", "None"), None),
          (("text: 'Done.'", "None"), "Done."),
      ],
  )
  def test_extract_final_response_skips_empty_turns(self, turns, expected):
    """The plugin logs a model turn with no content parts as "None"."""
    events = self._llm_turns(*({"response": t} for t in turns))
    trace = SessionTrace(session_id="sess-1", user_id="user-1", events=events)

    assert trace.extract_final_response() == expected

  def test_extract_final_response_tool_call_turn_uses_agent_completed(self):
    ts = datetime.now(timezone.utc)
    events = [
        TraceEvent(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": "call: exit_loop"},
            attributes={},
        ),
        TraceEvent(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"response": "Loop finished."},
            attributes={},
        ),
    ]
    trace = SessionTrace(session_id="sess-1", user_id="user-1", events=events)

    assert trace.extract_final_response() == "Loop finished."


class TestTrajectoryMetrics:
  """Tests for TrajectoryMetrics class."""

  def test_exact_match_perfect(self):
    """Test exact match with perfect trajectory."""
    actual = [
        ToolCall(tool_name="search", args={"query": "test"}),
        ToolCall(tool_name="format", args={}),
    ]
    expected = [
        {"tool_name": "search", "args": {"query": "test"}},
        {"tool_name": "format"},
    ]

    score = TrajectoryMetrics.compute_exact_match(actual, expected)

    assert score == 1.0

  def test_exact_match_wrong_order(self):
    """Test exact match with wrong order."""
    actual = [
        ToolCall(tool_name="format", args={}),
        ToolCall(tool_name="search", args={"query": "test"}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
    ]

    score = TrajectoryMetrics.compute_exact_match(actual, expected)

    assert score == 0.0

  def test_exact_match_different_length(self):
    """Test exact match with different lengths."""
    actual = [
        ToolCall(tool_name="search", args={}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
    ]

    score = TrajectoryMetrics.compute_exact_match(actual, expected)

    assert score == 0.0

  def test_exact_match_empty(self):
    """Test exact match with empty trajectories."""
    assert TrajectoryMetrics.compute_exact_match([], []) == 1.0
    assert (
        TrajectoryMetrics.compute_exact_match(
            [ToolCall(tool_name="t", args={})], []
        )
        == 0.0
    )

  def test_in_order_match_with_extras(self):
    """Test in-order match allows extra tools."""
    actual = [
        ToolCall(tool_name="search", args={}),
        ToolCall(tool_name="extra1", args={}),
        ToolCall(tool_name="format", args={}),
        ToolCall(tool_name="extra2", args={}),
        ToolCall(tool_name="send", args={}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
        {"tool_name": "send"},
    ]

    score = TrajectoryMetrics.compute_in_order_match(actual, expected)

    assert score == 1.0

  def test_in_order_match_missing_tool(self):
    """Test in-order match with missing tool."""
    actual = [
        ToolCall(tool_name="search", args={}),
        ToolCall(tool_name="format", args={}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
        {"tool_name": "send"},
    ]

    score = TrajectoryMetrics.compute_in_order_match(actual, expected)

    assert score == pytest.approx(2 / 3)

  def test_any_order_match_all_present(self):
    """Test any-order match with all tools present."""
    actual = [
        ToolCall(tool_name="format", args={}),
        ToolCall(tool_name="send", args={}),
        ToolCall(tool_name="search", args={}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
        {"tool_name": "send"},
    ]

    score = TrajectoryMetrics.compute_any_order_match(actual, expected)

    assert score == 1.0

  def test_any_order_match_missing_tool(self):
    """Test any-order match with missing tool."""
    actual = [
        ToolCall(tool_name="format", args={}),
        ToolCall(tool_name="search", args={}),
    ]
    expected = [
        {"tool_name": "search"},
        {"tool_name": "format"},
        {"tool_name": "send"},
    ]

    score = TrajectoryMetrics.compute_any_order_match(actual, expected)

    assert score == pytest.approx(2 / 3)

  def test_step_efficiency_optimal(self):
    """Test step efficiency when optimal."""
    score = TrajectoryMetrics.compute_step_efficiency(3, 3)
    assert score == 1.0

  def test_step_efficiency_fewer_steps(self):
    """Test step efficiency with fewer steps than optimal."""
    score = TrajectoryMetrics.compute_step_efficiency(2, 3)
    assert score == 1.0

  def test_step_efficiency_more_steps(self):
    """Test step efficiency with more steps than optimal."""
    score = TrajectoryMetrics.compute_step_efficiency(6, 3)
    assert score == 0.5


class TestBigQueryTraceEvaluator:
  """Tests for BigQueryTraceEvaluator class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def evaluator(self, mock_client):
    """Create evaluator with mock client."""
    return BigQueryTraceEvaluator(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  def test_nullable_span_ids_survive_session_trace_conversion(self):
    pd = pytest.importorskip("pandas")
    now = datetime.now(timezone.utc)
    spans = [
        Span.from_bigquery_row(
            {
                "event_type": "TOOL_STARTING",
                "timestamp": now,
                "content": {"tool": "search", "args": {"q": "weather"}},
                "span_id": pd.NA,
                "parent_span_id": pd.NA,
                "invocation_id": pd.NA,
            }
        ),
        Span.from_bigquery_row(
            {
                "event_type": "TOOL_COMPLETED",
                "timestamp": now,
                "content": {"tool": "search", "result": "sunny"},
                "span_id": pd.NA,
                "parent_span_id": pd.NA,
                "invocation_id": pd.NA,
            }
        ),
    ]
    trace = Trace(trace_id="trace-1", session_id="sess-1", spans=spans)

    converted = PerformanceEvaluator._to_session_trace(
        trace, ["TOOL_STARTING", "TOOL_COMPLETED"]
    )
    tool_calls = converted.extract_tool_trajectory()

    assert [event.span_id for event in converted.events] == [None, None]
    assert [event.parent_span_id for event in converted.events] == [None, None]
    assert [event.invocation_id for event in converted.events] == [None, None]
    assert len(tool_calls) == 1
    assert tool_calls[0].tool_name == "search"

  @pytest.mark.asyncio
  async def test_get_session_trace(self, evaluator, mock_client):
    """The async facade delegates one exact selector off the event loop."""
    now = datetime.now(timezone.utc)
    identity = TraceIdentity(
        session_id="sess-123",
        user_id="user-123",
        root_agent_name="root",
    )
    scope = TraceScope(custom_labels={"run": "v1"})
    sdk_trace = Trace(
        trace_id="trace-1",
        session_id="sess-123",
        user_id="user-123",
        identity=identity,
        scope=scope,
        scope_coverage=(scope.scope_signature,),
        spans=[
            Span(
                event_type="USER_MESSAGE_RECEIVED",
                agent="agent",
                timestamp=now,
                content={"text_summary": "Hello"},
                attributes={},
                span_id="span-1",
                user_id="user-123",
            ),
            Span(
                event_type="TOOL_STARTING",
                agent="agent",
                timestamp=now,
                content={"tool": "greet", "args": {}},
                attributes={},
                span_id="span-2",
                parent_span_id="span-1",
                user_id="user-123",
            ),
            Span(
                event_type="TOOL_COMPLETED",
                agent="agent",
                timestamp=now,
                content={"tool": "greet", "result": "Hi!"},
                attributes={},
                span_id="span-2",
                parent_span_id="span-1",
                latency_ms=100.75,
                user_id="user-123",
            ),
            Span(
                event_type="IGNORED_EVENT",
                agent="agent",
                timestamp=now,
                content={},
                attributes={},
                span_id="span-ignored",
                user_id="user-123",
            ),
        ],
    )
    evaluator.include_event_types = [
        "USER_MESSAGE_RECEIVED",
        "TOOL_STARTING",
        "TOOL_COMPLETED",
    ]
    main_thread = threading.get_ident()
    fetch_threads = []

    def fetch(
        _client,
        selector,
        *,
        allow_mixed_scope=False,
        event_types=None,
    ):
      fetch_threads.append(threading.get_ident())
      assert selector == TraceSelector(
          session_id="sess-123",
          user_id="user-123",
          root_agent_name="root",
          experiment_id=None,
          custom_labels={"run": "v1"},
          scope_signature=scope.scope_signature,
      )
      assert allow_mixed_scope is True
      assert event_types == evaluator.include_event_types
      return sdk_trace

    with patch.object(Client, "get_trace_by_selector", autospec=True) as get:
      get.side_effect = fetch
      trace = await evaluator.get_session_trace(
          "sess-123",
          user_id="user-123",
          root_agent_name="root",
          experiment_id=None,
          custom_labels={"run": "v1"},
          scope_signature=scope.scope_signature,
          allow_mixed_scope=True,
      )

    assert trace.session_id == "sess-123"
    assert trace.user_id == "user-123"
    assert len(trace.events) == 3
    assert len(trace.tool_calls) == 1
    assert trace.tool_calls[0].tool_name == "greet"
    assert trace.tool_calls[0].latency_ms == 100.75
    assert trace.identity == identity
    assert trace.scope == scope
    assert trace.scope_coverage == (scope.scope_signature,)
    assert fetch_threads and fetch_threads[0] != main_thread

  @pytest.mark.asyncio
  async def test_get_trace_by_selector_propagates_ambiguity(self, evaluator):
    identity = TraceIdentity(session_id="sess-123", user_id="user-123")
    ambiguity = AmbiguousSessionError(
        [
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"run": "v0"}),
            ),
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"run": "v1"}),
            ),
        ]
    )
    selector = TraceSelector(session_id="sess-123")

    with patch.object(
        Client,
        "get_trace_by_selector",
        autospec=True,
        side_effect=ambiguity,
    ):
      with pytest.raises(AmbiguousSessionError) as exc_info:
        await evaluator.get_trace_by_selector(selector)

    assert exc_info.value is ambiguity

  def test_vanilla_client_emits_warn_once(self, caplog):
    # PR #25 review: mirror Phase 1 warn-once behavior on the evaluator's
    # `client` property so vanilla bigquery.Client injections are
    # discoverable in logs and not silently missing from telemetry.
    import logging

    from google.auth.credentials import AnonymousCredentials
    from google.cloud import bigquery

    vanilla = bigquery.Client(
        project="test-project", credentials=AnonymousCredentials()
    )
    evaluator = BigQueryTraceEvaluator(
        project_id="test-project",
        dataset_id="test-dataset",
        client=vanilla,
    )
    with caplog.at_level(logging.WARNING):
      _ = evaluator.client
      _ = evaluator.client
    warnings = [
        r
        for r in caplog.records
        if "SDK telemetry labels will not be applied" in r.message
    ]
    assert len(warnings) == 1

  @pytest.mark.asyncio
  async def test_evaluate_session_with_trajectory(self, evaluator, mock_client):
    """Test evaluating session with golden trajectory."""
    now = datetime.now(timezone.utc)
    trace = SessionTrace(
        session_id="sess-123",
        user_id=None,
        events=[
            TraceEvent(
                event_type="TOOL_STARTING",
                agent="agent",
                timestamp=now,
                content={"tool": "search", "args": {"q": "weather"}},
                attributes={},
                span_id="span-1",
            ),
            TraceEvent(
                event_type="TOOL_COMPLETED",
                agent="agent",
                timestamp=now,
                content={"tool": "search", "result": "sunny"},
                attributes={},
                span_id="span-1",
            ),
            TraceEvent(
                event_type="AGENT_COMPLETED",
                agent="agent",
                timestamp=now,
                content={"response": "The weather is sunny."},
                attributes={},
                span_id="span-2",
            ),
        ],
    )
    trace.extract_tool_trajectory()
    trace.final_response = trace.extract_final_response()
    evaluator.get_session_trace = AsyncMock(return_value=trace)

    golden_trajectory = [{"tool_name": "search", "args": {"q": "weather"}}]
    golden_response = "The weather is sunny."

    result = await evaluator.evaluate_session(
        session_id="sess-123",
        golden_trajectory=golden_trajectory,
        golden_response=golden_response,
        match_type=MatchType.EXACT,
    )

    assert result.session_id == "sess-123"
    assert result.eval_status == EvalStatus.PASSED
    assert "trajectory_exact_match" in result.scores
    assert result.scores["trajectory_exact_match"] == 1.0
    assert "response_match" in result.scores
    assert result.scores["response_match"] == 1.0

  @pytest.mark.asyncio
  async def test_evaluate_session_uses_exact_selector_and_attribution(
      self, evaluator
  ):
    identity = TraceIdentity(
        session_id="sess-123",
        user_id="alice",
        root_agent_name="root",
    )
    scope = TraceScope(experiment_id="exp-1", custom_labels={"run": "v1"})
    selector = ResolvedTraceSelector(
        identity=identity, scope=scope
    ).to_selector()
    trace = SessionTrace(
        session_id="sess-123",
        user_id="alice",
        events=[],
        identity=identity,
        scope=scope,
    )
    evaluator.get_trace_by_selector = AsyncMock(return_value=trace)

    result = await evaluator.evaluate_session(
        session_id="sess-123",
        selector=selector,
    )

    evaluator.get_trace_by_selector.assert_awaited_once_with(selector)
    assert result.details["user_id"] == "alice"
    assert result.details["root_agent_name"] == "root"
    assert result.details["experiment_id"] == "exp-1"
    assert result.details["scope_signature"] == scope.scope_signature

  @pytest.mark.asyncio
  async def test_evaluate_session_rejects_mismatched_selector(self, evaluator):
    with pytest.raises(ValueError, match="session_id"):
      await evaluator.evaluate_session(
          session_id="sess-a",
          selector=TraceSelector(session_id="sess-b"),
      )

  @pytest.mark.asyncio
  async def test_evaluate_batch_accepts_selector_mapping(self, evaluator):
    evaluator.evaluate_session = AsyncMock(return_value=MagicMock())
    scope = TraceScope(custom_labels={"run": "v1"})
    selector_payload = {
        "session_id": "sess-123",
        "user_id": None,
        "root_agent_name": "root",
        "experiment_id": None,
        "custom_labels": {"run": "v1"},
        "scope_signature": scope.scope_signature,
    }

    await evaluator.evaluate_batch([{"selector": selector_payload}])

    call = evaluator.evaluate_session.await_args.kwargs
    assert call["session_id"] == "sess-123"
    assert call["selector"] == TraceSelector(**selector_payload)

  @pytest.mark.asyncio
  async def test_evaluate_batch_accepts_selector_object(self, evaluator):
    evaluator.evaluate_session = AsyncMock(return_value=MagicMock())
    selector = TraceSelector(session_id="sess-123", user_id="alice")

    await evaluator.evaluate_batch([{"selector": selector}])

    call = evaluator.evaluate_session.await_args.kwargs
    assert call["session_id"] == "sess-123"
    assert call["selector"] is selector

  def test_compute_response_match_exact(self, evaluator):
    """Test exact response matching."""
    score = evaluator._compute_response_match(
        "Hello world",
        "Hello world",
    )
    assert score == 1.0

  def test_compute_response_match_partial(self, evaluator):
    """Test partial response matching."""
    score = evaluator._compute_response_match(
        "Hello world today",
        "Hello world",
    )
    assert score == 1.0  # All expected words present

  def test_compute_response_match_different(self, evaluator):
    """Test different responses."""
    score = evaluator._compute_response_match(
        "Goodbye moon",
        "Hello world",
    )
    assert score == 0.0


class TestReplayContext:
  """Tests for ReplayContext class."""

  def test_inject_llm_response(self):
    """Test injecting LLM responses."""
    ctx = ReplayContext()

    ctx.inject_llm_response("Response 1")
    ctx.inject_llm_response("Response 2")

    assert ctx.get_llm_response(0) == "Response 1"
    assert ctx.get_llm_response(1) == "Response 2"
    assert ctx.get_llm_response(2) is None

  def test_inject_tool_response(self):
    """Test injecting tool responses."""
    ctx = ReplayContext()

    ctx.inject_tool_response("search", {"result": "data"})

    assert ctx.get_tool_response("search") == {"result": "data"}
    assert ctx.get_tool_response("other") is None


class TestTraceReplayRunner:
  """Tests for TraceReplayRunner class."""

  @pytest.fixture
  def mock_evaluator(self):
    """Create mock evaluator."""
    evaluator = MagicMock(spec=BigQueryTraceEvaluator)
    return evaluator

  @pytest.fixture
  def replay_runner(self, mock_evaluator):
    """Create replay runner with mock evaluator."""
    return TraceReplayRunner(mock_evaluator)

  @pytest.mark.asyncio
  async def test_replay_session_full(self, replay_runner, mock_evaluator):
    """Test full session replay."""
    events = [
        TraceEvent(
            event_type="USER_MESSAGE_RECEIVED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"text": "Hello"},
            attributes={},
        ),
        TraceEvent(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"response": "Hi there!"},
            attributes={},
        ),
        TraceEvent(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "greet", "result": {"message": "Hello!"}},
            attributes={},
        ),
    ]

    mock_trace = SessionTrace(
        session_id="sess-123",
        user_id="user-1",
        events=events,
    )

    mock_evaluator.get_session_trace = AsyncMock(return_value=mock_trace)

    ctx = await replay_runner.replay_session("sess-123", replay_mode="full")

    assert ctx.get_llm_response(0) == "Hi there!"
    assert ctx.get_tool_response("greet") == {"message": "Hello!"}

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      ("value", "expected"),
      [
          (False, "false"),
          (0, "0"),
          ([], "[]"),
          (["sku-1", "sku-2"], '["sku-1","sku-2"]'),
          ([-math.inf, math.nan], '["-Infinity",null]'),
          (math.inf, "Infinity"),
      ],
  )
  async def test_replay_session_keeps_decoded_llm_answers(
      self, replay_runner, mock_evaluator, value, expected
  ):
    """A decoded non-object LLM answer replays as its answer text (#631)."""
    event = TraceEvent.from_bigquery_row(
        {
            "event_type": "LLM_RESPONSE",
            "timestamp": datetime.now(timezone.utc),
            "content": value,
            "attributes": {},
        }
    )
    mock_evaluator.get_session_trace = AsyncMock(
        return_value=SessionTrace(
            session_id="sess-631", user_id="user-1", events=[event]
        )
    )

    ctx = await replay_runner.replay_session("sess-631", replay_mode="full")

    assert ctx.get_llm_response(0) == expected

  @pytest.mark.asyncio
  async def test_replay_session_keeps_numpy_array_llm_answer(
      self, replay_runner, mock_evaluator
  ):
    """A multi-element array answer replays instead of raising (#631)."""
    np = pytest.importorskip("numpy")
    event = TraceEvent.from_bigquery_row(
        {
            "event_type": "LLM_RESPONSE",
            "timestamp": datetime.now(timezone.utc),
            "content": np.array(["sku-1", "sku-2"]),
            "attributes": {},
        }
    )
    mock_evaluator.get_session_trace = AsyncMock(
        return_value=SessionTrace(
            session_id="sess-631", user_id="user-1", events=[event]
        )
    )

    ctx = await replay_runner.replay_session("sess-631", replay_mode="full")

    assert ctx.get_llm_response(0) == '["sku-1","sku-2"]'

  @pytest.mark.asyncio
  async def test_replay_session_tool_only(self, replay_runner, mock_evaluator):
    """Test tool-only replay mode."""
    events = [
        TraceEvent(
            event_type="USER_MESSAGE_RECEIVED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"text": "Hello"},
            attributes={},
        ),
        TraceEvent(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"tool": "greet", "result": {"message": "Hello!"}},
            attributes={},
        ),
    ]

    mock_trace = SessionTrace(
        session_id="sess-123",
        user_id="user-1",
        events=events,
    )

    mock_evaluator.get_session_trace = AsyncMock(return_value=mock_trace)

    callback_events = []

    def callback(event, ctx):
      callback_events.append(event.event_type)

    ctx = await replay_runner.replay_session(
        "sess-123",
        replay_mode="tool_only",
        step_callback=callback,
    )

    # Only TOOL_COMPLETED should have triggered callback
    assert callback_events == ["TOOL_COMPLETED"]

  @pytest.mark.asyncio
  @pytest.mark.parametrize("replay_mode", ["full", "step", "tool_only"])
  @pytest.mark.parametrize(
      "event_type_factory",
      [
          pytest.param(lambda: None, id="none"),
          pytest.param(lambda: float("nan"), id="nan"),
          pytest.param(lambda: 7, id="int"),
          pytest.param(lambda: _AMBIGUOUS_EQ, id="ambiguous-eq"),
          pytest.param(
              lambda: pytest.importorskip("pandas").NA, id="pandas-na"
          ),
      ],
  )
  async def test_replay_session_ignores_non_string_event_type(
      self, replay_runner, mock_evaluator, replay_mode, event_type_factory
  ):
    timestamp = datetime.now(timezone.utc)

    def event(event_type, content):
      return TraceEvent(
          event_type=event_type,
          agent="agent",
          timestamp=timestamp,
          content=content,
          attributes={},
      )

    llm_response = event("LLM_RESPONSE", {"response": "Hello!"})
    tool_starting = event(
        "TOOL_STARTING", {"tool": "search", "args": {"q": "weather"}}
    )
    tool_completed = event(
        "TOOL_COMPLETED",
        {"tool": "search", "result": {"sunny": True}},
    )
    valid_events = [llm_response, tool_starting, tool_completed]
    bad_event_type = event_type_factory()
    malformed_events = [event(bad_event_type, {}) for _ in range(4)]
    events = [
        malformed_events[0],
        llm_response,
        malformed_events[1],
        tool_starting,
        malformed_events[2],
        tool_completed,
        malformed_events[3],
    ]
    original_events = list(events)
    callback_trace = SessionTrace("with-bad-types", "user-1", events)
    no_callback_trace = SessionTrace("with-bad-types", "user-1", events)
    mock_evaluator.get_session_trace = AsyncMock(
        side_effect=[
            SessionTrace("baseline", "user-1", valid_events),
            callback_trace,
            no_callback_trace,
        ]
    )

    baseline = await replay_runner.replay_session(
        "baseline", replay_mode=replay_mode
    )
    callback_events = []
    replay = await replay_runner.replay_session(
        "with-bad-types",
        replay_mode=replay_mode,
        step_callback=lambda current, context: callback_events.append(
            (current, current.event_type)
        ),
    )
    assert len(callback_trace.events) == len(original_events)
    assert all(
        stored is original
        for stored, original in zip(callback_trace.events, original_events)
    )
    replay_without_callback = await replay_runner.replay_session(
        "with-bad-types", replay_mode=replay_mode
    )
    assert len(no_callback_trace.events) == len(original_events)
    assert all(
        stored is original
        for stored, original in zip(no_callback_trace.events, original_events)
    )

    assert replay.llm_responses == baseline.llm_responses
    assert replay.tool_responses == baseline.tool_responses
    assert replay_without_callback.llm_responses == baseline.llm_responses
    assert replay_without_callback.tool_responses == baseline.tool_responses
    assert len(events) == len(original_events)
    assert all(
        stored is original for stored, original in zip(events, original_events)
    )
    expected_events = (
        original_events if replay_mode in ["full", "step"] else valid_events[1:]
    )
    assert len(callback_events) == len(expected_events)
    for (actual, recorded_type), expected in zip(
        callback_events, expected_events
    ):
      assert actual is expected
      if any(expected is malformed for malformed in malformed_events):
        assert recorded_type is bad_event_type
    assert all(
        malformed.event_type is bad_event_type for malformed in malformed_events
    )

  @pytest.mark.asyncio
  async def test_replay_session_accepts_exact_selector(
      self, replay_runner, mock_evaluator
  ):
    selector = TraceSelector(session_id="sess-123", user_id="alice")
    mock_evaluator.get_trace_by_selector = AsyncMock(
        return_value=SessionTrace(
            session_id="sess-123", user_id="alice", events=[]
        )
    )
    mock_evaluator.get_session_trace = AsyncMock()

    await replay_runner.replay_session("sess-123", selector=selector)

    mock_evaluator.get_trace_by_selector.assert_awaited_once_with(selector)
    mock_evaluator.get_session_trace.assert_not_awaited()

  @pytest.mark.asyncio
  async def test_replay_session_rejects_mismatched_selector(
      self, replay_runner
  ):
    with pytest.raises(ValueError, match="session_id"):
      await replay_runner.replay_session(
          "sess-a", selector=TraceSelector(session_id="sess-b")
      )

  @pytest.mark.asyncio
  async def test_compare_replays(self, replay_runner, mock_evaluator):
    """Test comparing two session replays."""
    trace1 = SessionTrace(
        session_id="sess-1",
        user_id="user-1",
        events=[],
        tool_calls=[
            ToolCall(tool_name="search", args={"q": "test"}),
            ToolCall(tool_name="format", args={}),
        ],
        final_response="Result A",
    )

    trace2 = SessionTrace(
        session_id="sess-2",
        user_id="user-1",
        events=[],
        tool_calls=[
            ToolCall(tool_name="search", args={"q": "different"}),
            ToolCall(tool_name="send", args={}),
        ],
        final_response="Result B",
    )

    mock_evaluator.get_session_trace = AsyncMock(side_effect=[trace1, trace2])

    diff = await replay_runner.compare_replays("sess-1", "sess-2")

    assert diff["event_count_diff"] == 0
    assert diff["tool_count_diff"] == 0
    assert len(diff["tool_differences"]) == 2  # Both tools differ
    assert diff["response_match"] is False

  @pytest.mark.asyncio
  async def test_compare_replays_accepts_exact_selectors(
      self, replay_runner, mock_evaluator
  ):
    selector_1 = TraceSelector(session_id="sess-1", user_id="alice")
    selector_2 = TraceSelector(session_id="sess-2", user_id="bob")
    mock_evaluator.get_trace_by_selector = AsyncMock(
        side_effect=[
            SessionTrace(session_id="sess-1", user_id="alice", events=[]),
            SessionTrace(session_id="sess-2", user_id="bob", events=[]),
        ]
    )
    mock_evaluator.get_session_trace = AsyncMock()

    await replay_runner.compare_replays(
        "sess-1",
        "sess-2",
        selector_1=selector_1,
        selector_2=selector_2,
    )

    assert mock_evaluator.get_trace_by_selector.await_args_list == [
        call(selector_1),
        call(selector_2),
    ]
    mock_evaluator.get_session_trace.assert_not_awaited()


class TestPerformanceEvaluatorAdditions:

  @pytest.fixture
  def mock_client(self):
    return MagicMock()

  @pytest.fixture
  def evaluator(self, mock_client):
    """Create evaluator with mock client."""
    return PerformanceEvaluator(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  def test_evaluate_deterministic_trajectory(self, evaluator):
    """Test evaluate_deterministic_trajectory directly."""
    actual = [
        ToolCall(tool_name="search", args={"q": "weather"}),
    ]
    trace = SessionTrace(
        session_id="sess-123",
        user_id=None,
        events=[],
        tool_calls=actual,
    )
    golden = [{"tool_name": "search", "args": {"q": "weather"}}]
    scores = evaluator.evaluate_deterministic_trajectory(
        trace=trace,
        golden_trajectory=golden,
        match_type=MatchType.EXACT,
    )

    assert scores["trajectory_exact_match"] == 1.0
    assert scores["step_efficiency"] == 1.0

  @pytest.mark.asyncio
  async def test_custom_metric_cannot_replace_response_match(self, evaluator):
    trace = SessionTrace(
        session_id="s1", user_id=None, events=[], final_response="no"
    )
    result = await evaluator.evaluate_session(
        "s1",
        trace=trace,
        golden_response="yes",
        custom_metrics={"response_match": lambda *_: 1.0},
    )

    assert result.eval_status is EvalStatus.FAILED
    assert result.scores == {"response_match": 0.0}
    assert "response_match" in result.details["errors"][0]

  def test_add_rubric_rejects_duplicate_name(self, evaluator):
    evaluator.add_rubric("quality", "{trace_text}", "score")
    with pytest.raises(ValueError, match="Duplicate rubric name: 'quality'"):
      evaluator.add_rubric("quality", "{final_response}", "other_score")

  @pytest.mark.asyncio
  async def test_rubric_cannot_replace_judge_score(self, evaluator):
    evaluator.add_rubric("llm_judge_sentiment", "{trace_text}", "score")
    evaluator.llm_judge_evaluate = AsyncMock(
        return_value=(
            {"llm_judge_sentiment": 1.0, "llm_judge_hallucination": 1.0},
            None,
        )
    )
    evaluator._evaluate_custom_rubric = AsyncMock(
        return_value=(0.25, "ignored")
    )

    result = await evaluator.evaluate_session(
        "s1",
        trace=SessionTrace(session_id="s1", user_id=None, events=[]),
        use_llm_judge=True,
    )

    assert result.eval_status is EvalStatus.FAILED
    assert result.scores["llm_judge_sentiment"] == 1.0
    assert "llm_judge_sentiment" in result.details["errors"][0]
    evaluator._evaluate_custom_rubric.assert_not_awaited()

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "failure",
      [(None, "No score"), (float("nan"), ""), RuntimeError("timeout")],
  )
  async def test_failed_rubric_reserves_metric_name(self, evaluator, failure):
    evaluator.add_rubric("quality", "{trace_text}", "score")
    evaluator.llm_judge_evaluate = AsyncMock(
        return_value=(
            {"llm_judge_sentiment": 1.0, "llm_judge_hallucination": 1.0},
            None,
        )
    )
    evaluator._evaluate_custom_rubric = AsyncMock(side_effect=[failure])
    metric = MagicMock(return_value=1.0)

    result = await evaluator.evaluate_session(
        "s1",
        trace=SessionTrace(session_id="s1", user_id=None, events=[]),
        use_llm_judge=True,
        custom_metrics={"quality": metric},
    )

    assert result.eval_status is EvalStatus.FAILED
    assert "quality" not in result.scores
    assert "Duplicate metric name: 'quality'" in result.details["errors"]
    metric.assert_not_called()

  @pytest.mark.asyncio
  async def test_inactive_rubric_does_not_set_metric_threshold(self, evaluator):
    evaluator.add_rubric("quality", "{trace_text}", "score", threshold=0.0)
    result = await evaluator.evaluate_session(
        "s1",
        trace=SessionTrace(session_id="s1", user_id=None, events=[]),
        custom_metrics={"quality": lambda *_: 0.25},
        use_llm_judge=False,
    )

    assert result.eval_status is EvalStatus.FAILED
    assert result.details["quality_threshold"] == 0.5

  @pytest.mark.asyncio
  async def test_custom_rubric_serializes_numpy_scalar_content(self, evaluator):
    np = pytest.importorskip("numpy")
    trace = SessionTrace(
        session_id="sess-123",
        user_id=None,
        events=[
            TraceEvent(
                event_type="AGENT_RESPONSE",
                agent=None,
                timestamp=datetime.now(timezone.utc),
                content=np.int64(3),
                attributes={},
            )
        ],
    )
    evaluator.add_rubric(
        name="numeric_answer",
        prompt_template="{trace_text}",
        score_key="score",
    )
    evaluator.llm_judge_evaluate = AsyncMock(
        return_value=(
            {
                "llm_judge_sentiment": 1.0,
                "llm_judge_hallucination": 1.0,
            },
            None,
        )
    )
    evaluator._evaluate_custom_rubric = AsyncMock(
        return_value=(1.0, "numeric content accepted")
    )

    result = await evaluator.evaluate_session(
        session_id="sess-123", trace=trace, use_llm_judge=True
    )

    assert result.eval_status == EvalStatus.PASSED
    assert result.scores["numeric_answer"] == 1.0
    trace_text = evaluator._evaluate_custom_rubric.await_args.args[1]
    assert trace_text == 'AGENT_RESPONSE: "3"'

  @pytest.mark.asyncio
  async def test_llm_judge_evaluate_one_sided(self, evaluator):
    """Test llm_judge_evaluate directly for one-sided evaluation."""
    trace = SessionTrace(
        session_id="sess-123",
        user_id=None,
        events=[],
        tool_calls=[],
        final_response="Hello Seattle!",
    )

    # Mock genai.Client and generate_content
    mock_response = MagicMock()
    mock_response.text = (
        '{"sentiment": 8, "hallucination": 10, "justification": "Sunny tone"}'
    )

    mock_client_instance = MagicMock()
    mock_client_instance.aio.models.generate_content = AsyncMock(
        return_value=mock_response
    )

    with patch("google.genai.Client", return_value=mock_client_instance):
      scores, feedback = await evaluator.llm_judge_evaluate(
          trace=trace,
          task_description="Support weather greeting.",
          expected_trajectory=None,
          golden_response=None,
      )

      assert scores["llm_judge_sentiment"] == 0.8
      assert scores["llm_judge_hallucination"] == 1.0
      assert "Sunny tone" in feedback

  @pytest.mark.asyncio
  @pytest.mark.parametrize("golden_response", [None, "Hello Seattle!"])
  async def test_llm_judge_default_model_request(self, golden_response):
    evaluator = PerformanceEvaluator(project_id="proj", dataset_id="ds")
    trace = SessionTrace(
        session_id="sess-123",
        user_id=None,
        events=[],
        tool_calls=[],
        final_response="Hello Seattle!",
    )
    mock_client_instance = MagicMock()
    mock_client_instance.aio.models.generate_content = AsyncMock(
        return_value=MagicMock(text="{}")
    )

    with patch("google.genai.Client", return_value=mock_client_instance):
      await evaluator.llm_judge_evaluate(
          trace=trace,
          task_description="Support weather greeting.",
          expected_trajectory=None,
          golden_response=golden_response,
      )

    calls = mock_client_instance.aio.models.generate_content.await_args_list
    assert calls
    for request in calls:
      assert request.kwargs["model"] == "gemini-3.8-flash"
      assert request.kwargs["config"].max_output_tokens == 2048


class TestPerformanceEvaluatorIssue983:
  """Regression tests for PerformanceEvaluator validation and JSON handling."""

  @pytest.fixture
  def evaluator(self):
    return PerformanceEvaluator(
        project_id="proj", dataset_id="ds", client=MagicMock()
    )

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "concurrency",
      [0, -1, False, True, 1.5, float("nan"), float("inf"), "2", None],
  )
  @pytest.mark.parametrize("dataset", [[], [{"session_id": "s1"}]])
  async def test_evaluate_batch_rejects_invalid_concurrency(
      self, evaluator, concurrency, dataset
  ):
    evaluator.get_session_trace = AsyncMock(
        side_effect=AssertionError("must not fetch trace")
    )
    with pytest.raises(ValueError, match="concurrency"):
      await asyncio.wait_for(
          evaluator.evaluate_batch(dataset, concurrency=concurrency),
          timeout=0.2,
      )
    evaluator.get_session_trace.assert_not_awaited()

  @pytest.mark.asyncio
  async def test_evaluate_batch_forwards_custom_metrics_and_trace(
      self, evaluator
  ):
    evaluator.get_session_trace = AsyncMock(
        side_effect=AssertionError("must not fetch trace")
    )
    trace_ok = SessionTrace(
        session_id="s-ok", user_id="u1", events=[], final_response="done"
    )
    trace_fail = SessionTrace(
        session_id="s-fail", user_id="u1", events=[], final_response="nope"
    )
    results = await evaluator.evaluate_batch(
        [
            {
                "session_id": "s-ok",
                "trace": trace_ok,
                "custom_metrics": {
                    "has_done": lambda t, _gt, _gr: (
                        1.0 if t.final_response == "done" else 0.0
                    )
                },
            },
            {
                "session_id": "s-fail",
                "trace": trace_fail,
                "custom_metrics": {
                    "has_done": lambda t, _gt, _gr: (
                        1.0 if t.final_response == "done" else 0.0
                    )
                },
            },
        ],
        concurrency=1,
    )
    evaluator.get_session_trace.assert_not_awaited()
    assert [r.session_id for r in results] == ["s-ok", "s-fail"]
    assert results[0].eval_status is EvalStatus.PASSED
    assert results[0].scores == {"has_done": 1.0}
    assert results[1].eval_status is EvalStatus.FAILED
    assert results[1].scores == {"has_done": 0.0}

  @pytest.mark.parametrize(
      "threshold",
      [
          float("nan"),
          float("inf"),
          float("-inf"),
          -0.01,
          1.01,
          True,
          False,
          "0.5",
          None,
          10**400,
          -(10**400),
          Decimal("0.5"),
      ],
  )
  def test_add_rubric_rejects_invalid_threshold(self, evaluator, threshold):
    with pytest.raises(ValueError, match="threshold"):
      evaluator.add_rubric(
          "quality", "Score {final_response}", "quality", threshold=threshold
      )

  @pytest.mark.parametrize("threshold", [0, 0.5, 1])
  def test_add_rubric_accepts_unit_interval_threshold(
      self, evaluator, threshold
  ):
    evaluator.add_rubric(
        "quality", "Score {final_response}", "quality", threshold=threshold
    )
    assert evaluator._custom_rubrics[-1]["threshold"] == float(threshold)

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "threshold",
      [
          float("nan"),
          float("inf"),
          float("-inf"),
          True,
          False,
          "0.5",
          None,
          10**400,
          -(10**400),
          Decimal("0.5"),
      ],
  )
  async def test_evaluate_session_rejects_invalid_thresholds_before_fetch(
      self, evaluator, threshold
  ):
    evaluator.get_session_trace = AsyncMock(
        side_effect=AssertionError("must not fetch trace")
    )
    with pytest.raises(ValueError, match="threshold"):
      await evaluator.evaluate_session(
          "s1",
          golden_response="right",
          thresholds={"response_match": threshold},
      )
    evaluator.get_session_trace.assert_not_awaited()

  @pytest.mark.asyncio
  async def test_evaluate_session_rejects_non_mapping_thresholds_before_fetch(
      self, evaluator
  ):
    evaluator.get_session_trace = AsyncMock(
        side_effect=AssertionError("must not fetch trace")
    )
    with pytest.raises(TypeError, match="thresholds"):
      await evaluator.evaluate_session(
          "s1", thresholds=[("response_match", 0.5)]
      )
    evaluator.get_session_trace.assert_not_awaited()

  @pytest.mark.asyncio
  async def test_evaluate_session_allows_unbounded_finite_custom_thresholds(
      self, evaluator
  ):
    trace = SessionTrace(session_id="s1", user_id="u1", events=[])
    result = await evaluator.evaluate_session(
        "s1",
        trace=trace,
        custom_metrics={"count": lambda *_: 42, "delta": lambda *_: -1.5},
        thresholds={"count": 10.0, "delta": -2.0},
    )
    assert result.eval_status is EvalStatus.PASSED
    assert result.scores == {"count": 42.0, "delta": -1.5}

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "value, expected_msg",
      [
          (True, "numeric"),
          (False, "numeric"),
          ("1.0", "numeric"),
          (Decimal("0.9"), "numeric"),
          (10**400, "finite"),
          (-(10**400), "finite"),
          (float("-inf"), "finite"),
      ],
  )
  async def test_evaluate_session_rejects_invalid_custom_metric_return(
      self, evaluator, value, expected_msg
  ):
    trace = SessionTrace(session_id="s1", user_id="u1", events=[])
    result = await evaluator.evaluate_session(
        "s1",
        trace=trace,
        custom_metrics={"custom": lambda *_: value},
        thresholds={"custom": 0.0},
    )
    assert result.eval_status is EvalStatus.FAILED
    assert result.scores == {}
    assert expected_msg in result.details["errors"][0]

  @pytest.mark.parametrize(
      "raw_latency, expected",
      [
          ("null", None),
          ("42", 42),
          ("12.5", 12.5),
          ("true", None),
          ('"fast"', None),
          ("[1, 2]", None),
          ("[" * 2000 + "]" * 2000, None),
      ],
  )
  def test_trace_event_non_dict_or_deep_latency_ms_json(
      self, raw_latency, expected
  ):
    event = TraceEvent.from_bigquery_row(
        {"event_type": "LLM_RESPONSE", "latency_ms": raw_latency}
    )
    assert event.latency_ms == expected

  def test_trace_event_zero_latency_ms_json_preserved(self):
    event = TraceEvent.from_bigquery_row(
        {"event_type": "LLM_RESPONSE", "latency_ms": '{"total_ms": 0}'}
    )
    assert event.latency_ms == 0

  @pytest.mark.asyncio
  async def test_llm_judge_serializes_non_json_trajectory_values(
      self, evaluator
  ):
    recorded_at = datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc)
    trace = SessionTrace(
        session_id="s1",
        user_id="u1",
        events=[],
        tool_calls=[
            ToolCall(tool_name="lookup", args={"at": recorded_at}),
        ],
        final_response="ok",
    )
    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=[
            MagicMock(text='{"sentiment": 9, "hallucination": 10}'),
            MagicMock(
                text=(
                    '{"final_answer_correct": 1, "tool_usage_correct": 1,'
                    ' "sound_reasoning": 1, "efficiency": 1}'
                )
            ),
        ]
    )
    with patch("google.genai.Client", return_value=mock_client):
      scores, _ = await evaluator.llm_judge_evaluate(
          trace=trace,
          task_description="Check order",
          expected_trajectory=[
              {"tool_name": "lookup", "args": {"amount": Decimal("12.34")}}
          ],
          golden_response="ok",
      )
    assert scores["llm_judge_sentiment"] == 0.9
    assert scores["llm_judge_correctness"] == 1.0
    prompts = [
        req.kwargs["contents"]
        for req in mock_client.aio.models.generate_content.await_args_list
    ]
    assert len(prompts) == 2
    assert str(recorded_at) in prompts[0]
    assert str(recorded_at) in prompts[1]
    assert "12.34" in prompts[1]
