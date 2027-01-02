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

"""Tests for the SDK trace module."""

import collections.abc
import dataclasses
from datetime import datetime
from datetime import timezone
from decimal import Decimal
import json
import math
import sys
import types

from google.cloud.bigquery.table import Row
import pytest

from bigquery_agent_analytics import trace as trace_module
from bigquery_agent_analytics.event_semantics import ERROR_SQL_PREDICATE
from bigquery_agent_analytics.event_semantics import NO_ERROR_SQL_PREDICATE
from bigquery_agent_analytics.formatter import format_output
from bigquery_agent_analytics.trace import AmbiguousSessionError
from bigquery_agent_analytics.trace import ContentPart
from bigquery_agent_analytics.trace import ObjectRef
from bigquery_agent_analytics.trace import resolve_singular_candidate
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import SQL_NULL
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceFilter
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope
from bigquery_agent_analytics.trace import TraceSelector
from bigquery_agent_analytics.trace import UNSET


def _bigquery_row(**values):
  return Row(tuple(values.values()), {key: i for i, key in enumerate(values)})


class _MappingWithoutGet(collections.abc.Mapping):
  get = None

  def __init__(self, values):
    self._values = values

  def __getitem__(self, key):
    return self._values[key]

  def __iter__(self):
    return iter(self._values)

  def __len__(self):
    return len(self._values)


class _UnconvertibleMapping:
  get = None

  def __iter__(self):
    return iter(("not-a-pair",))


collections.abc.Mapping.register(_UnconvertibleMapping)


class _RegisteredMapping:

  def __init__(self, values):
    self._values = values

  def __getitem__(self, key):
    return self._values[key]

  def __iter__(self):
    return iter(self._values)

  def __len__(self):
    return len(self._values)


collections.abc.Mapping.register(_RegisteredMapping)


class _BrokenRegisteredMapping:

  def __iter__(self):
    return iter(("ab",))


collections.abc.Mapping.register(_BrokenRegisteredMapping)


class _EmptyRegisteredMapping:

  def __getitem__(self, key):
    raise KeyError(key)

  def __iter__(self):
    return iter(())


collections.abc.Mapping.register(_EmptyRegisteredMapping)


class _ShortRegisteredMapping:

  def __init__(self):
    self._columns = ("uri",)
    self._values = ()

  def __getitem__(self, key):
    return self._values[self._columns.index(key)]

  def __iter__(self):
    return iter(self._columns)

  def __len__(self):
    return len(self._columns)


collections.abc.Mapping.register(_ShortRegisteredMapping)


class _ShortKeysRegisteredMapping(_ShortRegisteredMapping):

  def keys(self):
    return self._columns


def _nested_dict(depth):
  value = {}
  for _ in range(depth):
    value = {"x": value}
  return value


class TestSpan:
  """Tests for Span class."""

  def test_from_bigquery_row_basic(self):
    row = {
        "event_type": "TOOL_STARTING",
        "agent": "my_agent",
        "timestamp": datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        "content": '{"tool": "search", "args": {"q": "test"}}',
        "attributes": '{"model": "gemini"}',
        "span_id": "span-1",
        "parent_span_id": "parent-1",
        "status": "OK",
        "session_id": "sess-1",
    }

    span = Span.from_bigquery_row(row)

    assert span.event_type == "TOOL_STARTING"
    assert span.agent == "my_agent"
    assert span.content["tool"] == "search"
    assert span.attributes["model"] == "gemini"
    assert span.span_id == "span-1"
    assert span.parent_span_id == "parent-1"
    assert span.status == "OK"
    assert span.session_id == "sess-1"

  def test_from_bigquery_row_nullable_event_type_is_unknown(self):
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame(
        [
            {
                "event_type": "LLM_RESPONSE",
                "agent": "agent",
                "timestamp": datetime.now(timezone.utc),
            }
        ]
    )
    frame["event_type"] = frame["event_type"].astype("string")
    frame.loc[0, "event_type"] = pd.NA
    row = next(frame.itertuples(index=False))._asdict()

    span = Span.from_bigquery_row(row)

    assert span.event_type == "UNKNOWN"
    assert span.has_error is False

  def test_from_bigquery_row_none_event_type_is_unknown(self):
    span = Span.from_bigquery_row({"event_type": None})

    assert span.event_type == "UNKNOWN"
    assert span.has_error is False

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
    span = Span.from_bigquery_row({"event_type": value})

    assert span.event_type == expected

  def test_from_bigquery_row_normalizes_nullable_correlation_ids(self):
    pd = pytest.importorskip("pandas")

    span = Span.from_bigquery_row(
        {
            "span_id": pd.NA,
            "parent_span_id": pd.NA,
            "invocation_id": pd.NA,
        }
    )

    assert span.span_id is None
    assert span.parent_span_id is None
    assert span.invocation_id is None

  def test_from_bigquery_row_json_latency(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": '{"total_ms": 450}',
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.latency_ms == 450

  def test_from_bigquery_row_dict_latency(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": {"total_ms": 200},
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.latency_ms == 200

  @pytest.mark.parametrize(
      ("latency_ms", "expected"),
      [
          ("5", 5),
          ("null", None),
          ("NaN", None),
          ("[1]", None),
          ("true", None),
          ("not json", None),
          pytest.param("[" * 200_000, None, id="deeply nested"),
          (float("nan"), None),
          ('"5"', None),
          (True, None),
          ([1], None),
          (b"5", None),
      ],
  )
  def test_from_bigquery_row_latency_that_is_not_an_object(
      self, latency_ms, expected
  ):
    span = Span.from_bigquery_row({"latency_ms": latency_ms})
    assert span.latency_ms == expected
    assert span.time_to_first_token_ms is None
    assert Trace(trace_id="t", session_id="s", spans=[span]).render()

  @pytest.mark.parametrize("field", ["total_ms", "time_to_first_token_ms"])
  def test_from_bigquery_row_latency_keeps_only_finite_numbers(self, field):
    attribute = "latency_ms" if field == "total_ms" else field

    def read(value):
      span = Span.from_bigquery_row({"latency_ms": value})
      return getattr(span, attribute)

    for text in ("NaN", "Infinity", "-Infinity", "1e999", '"bad"', "true"):
      assert read(f'{{"{field}": {text}}}') is None, text
    for value in (
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        10**400,  # an int that no float can hold
        True,
        "5",
        b"5",
        [1],
        (1,),
        {"a": 1},
    ):
      assert read({field: value}) is None, repr(value)
    for value, expected in (
        (0, 0),
        (5, 5),
        (5.5, 5.5),
        (Decimal("5.5"), 5.5),
    ):
      number = read({field: value})
      assert number == expected
      assert type(number) is type(expected)

  def test_from_bigquery_row_latency_ignores_a_deeply_nested_sibling(self):
    latency = {
        "total_ms": 5,
        "time_to_first_token_ms": 2,
        "x": _nested_dict(1_000),
    }
    span = Span.from_bigquery_row({"latency_ms": latency})
    assert (span.latency_ms, span.time_to_first_token_ms) == (5, 2)

  def test_from_bigquery_row_deeply_nested_latency_values_are_none(self):
    nested = _nested_dict(1_000)
    latency = {"total_ms": nested, "time_to_first_token_ms": [nested]}
    span = Span.from_bigquery_row({"latency_ms": latency})
    assert (span.latency_ms, span.time_to_first_token_ms) == (None, None)
    assert Span.from_bigquery_row({"latency_ms": [nested]}).latency_ms is None

  @pytest.mark.parametrize(
      "field", ["agent", "status", "session_id", "user_id", "trace_id"]
  )
  def test_from_bigquery_row_non_string_fields_become_none(self, field):
    for value in (None, float("nan"), 7, b"x", {"a": 1}):
      assert getattr(Span.from_bigquery_row({field: value}), field) is None
    assert getattr(Span.from_bigquery_row({field: "x"}), field) == "x"

  def test_from_bigquery_row_without_a_status_is_ok(self):
    assert Span.from_bigquery_row({}).status == "OK"

  @pytest.mark.parametrize("missing", [None, float("nan")])
  def test_from_bigquery_row_missing_error_message_is_none(self, missing):
    span = Span.from_bigquery_row({"error_message": missing})
    assert span.error_message is None
    assert not span.has_error
    assert span.summary == ""

  def test_from_bigquery_row_keeps_a_non_text_error_message_as_an_error(self):
    for value, text in (
        ({"code": None, "ok": True}, '{"code":null,"ok":true}'),
        ([1, "x"], '[1,"x"]'),
        (b"boom", "boom"),
        (7, "7"),
        ({(1, 2): "x"}, "{(1, 2): 'x'}"),  # json cannot encode the key
    ):
      span = Span.from_bigquery_row({"error_message": value})
      assert span.error_message == text
      assert span.has_error
      assert span.summary == text

  def test_from_bigquery_row_error_message_bytes(self):
    for value in (b"", b"null", b" NaN "):
      assert not Span.from_bigquery_row({"error_message": value}).has_error
    span = Span.from_bigquery_row({"error_message": b"\xff"})
    assert span.error_message == "\ufffd"
    assert span.has_error

  def test_from_bigquery_row_error_message_never_raises(self):
    class Unprintable:

      def __str__(self):
        raise RuntimeError("no text")

    span = Span.from_bigquery_row({"error_message": _nested_dict(400)})
    assert json.loads(span.error_message) == _nested_dict(400)
    for value, text in (
        (_nested_dict(200_000), "<unreadable dict>"),
        ([_nested_dict(200_000)], "<unreadable list>"),
        (Unprintable(), "<unreadable Unprintable>"),
    ):
      span = Span.from_bigquery_row({"error_message": value})
      assert span.error_message == text
      assert span.has_error
      assert span.summary == text

  def test_from_bigquery_row_numpy_missing_error_message_is_none(self):
    np = pytest.importorskip("numpy")
    for value in (np.float32("nan"), np.ma.masked):
      span = Span.from_bigquery_row({"error_message": value})
      assert span.error_message is None
      assert not span.has_error

  def test_from_bigquery_row_numpy_latency(self):
    np = pytest.importorskip("numpy")
    for value, expected in (
        (np.int64(5), 5),
        (np.float32(5.5), 5.5),
        (np.longdouble(5.5), 5.5),
        (np.array(5), 5),
        (np.float32("nan"), None),
        (np.float64("inf"), None),
        (np.bool_(True), None),
        (np.array([1, 2]), None),
        (np.datetime64("2026"), None),
        (np.timedelta64(5, "ms"), None),
        (np.ma.masked, None),
    ):
      row = {"total_ms": value, "time_to_first_token_ms": value}
      span = Span.from_bigquery_row({"latency_ms": row})
      top_level = Span.from_bigquery_row({"latency_ms": value})
      assert top_level.time_to_first_token_ms is None
      for number in (
          span.latency_ms,
          span.time_to_first_token_ms,
          top_level.latency_ms,
      ):
        assert number == expected, repr(value)
        assert type(number) is type(expected)
    # JSON text in a zero-dimensional array is still JSON text.
    span = Span.from_bigquery_row({"latency_ms": np.array('{"total_ms": 5}')})
    assert span.latency_ms == 5

  def test_from_bigquery_row_latency_array_with_failing_index_is_none(self):
    np = pytest.importorskip("numpy")

    class RaisingArray(np.ndarray):

      def __getitem__(self, key):
        raise RuntimeError("unreadable")

    latency = np.array(5).view(RaisingArray)
    assert Span.from_bigquery_row({"latency_ms": latency}).latency_ms is None

  def test_from_bigquery_row_with_content_parts(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": "{}",
        "attributes": "{}",
        "content_parts": [
            {
                "mime_type": "image/png",
                "uri": "gs://bucket/img.png",
                "text": None,
                "storage_mode": "GCS_REFERENCE",
            }
        ],
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert len(span.content_parts) == 1
    assert span.content_parts[0].mime_type == "image/png"
    assert span.content_parts[0].uri == "gs://bucket/img.png"

  @pytest.mark.parametrize(
      "content_parts", [None, float("nan"), "not-parts", {"text": "no"}, 1]
  )
  def test_from_bigquery_row_ignores_non_sequence_content_parts(
      self, content_parts
  ):
    span = Span.from_bigquery_row({"content_parts": content_parts})

    assert span.content_parts == []

  def test_from_bigquery_row_ignores_nullable_content_parts(self):
    pd = pytest.importorskip("pandas")

    span = Span.from_bigquery_row({"content_parts": pd.NA})

    assert span.content_parts == []

  def test_from_bigquery_row_accepts_numpy_content_parts(self):
    np = pytest.importorskip("numpy")
    parts = np.array(
        [
            {"mime_type": "text/plain", "text": "first"},
            {"mime_type": "text/plain", "text": "second"},
        ],
        dtype=object,
    )

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == ["first", "second"]
    assert all(isinstance(part, ContentPart) for part in span.content_parts)

  def test_from_bigquery_row_ignores_zero_dimensional_numpy_content_parts(self):
    np = pytest.importorskip("numpy")

    span = Span.from_bigquery_row({"content_parts": np.array(5)})

    assert span.content_parts == []

  def test_from_bigquery_row_ignores_zero_dimensional_numpy_object_parts(self):
    np = pytest.importorskip("numpy")
    object_array = np.empty((), dtype=object)
    object_array[()] = {"text": "x"}

    span = Span.from_bigquery_row({"content_parts": object_array})

    assert span.content_parts == []

  def test_from_bigquery_row_accepts_generator_content_parts(self):
    parts = (
        {"mime_type": "text/plain", "text": text}
        for text in ("first", "second")
    )

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == ["first", "second"]
    assert all(isinstance(part, ContentPart) for part in span.content_parts)

  def test_from_bigquery_row_accepts_tuple_content_parts(self):
    parts = (
        {"mime_type": "text/plain", "text": "first"},
        {"mime_type": "text/plain", "text": "second"},
    )

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == ["first", "second"]
    assert all(isinstance(part, ContentPart) for part in span.content_parts)

  def test_from_bigquery_row_accepts_old_sequence_content_parts(self):
    class OldSequence:

      def __getitem__(self, index):
        parts = (
            {"mime_type": "text/plain", "text": "first"},
            {"mime_type": "text/plain", "text": "second"},
        )
        return parts[index]

    span = Span.from_bigquery_row({"content_parts": OldSequence()})

    assert [part.text for part in span.content_parts] == ["first", "second"]
    assert all(isinstance(part, ContentPart) for part in span.content_parts)

  def test_from_bigquery_row_ignores_bigquery_row_content_parts(self):
    parts = Row(
        ("text/plain", "x"),
        {"mime_type": 0, "text": 1},
    )

    span = Span.from_bigquery_row({"content_parts": parts})

    assert span.content_parts == []

    nested_parts = Row(
        ("text/plain", "x", {"uri": "gs://bucket/obj"}, {"k": "v"}),
        {
            "mime_type": 0,
            "text": 1,
            "object_ref": 2,
            "part_attributes": 3,
        },
    )

    nested_span = Span.from_bigquery_row({"content_parts": nested_parts})

    assert nested_span.content_parts == []

  def test_from_bigquery_row_reads_bigquery_row_content_part_elements(self):
    parts = [
        Row(
            ("text/plain", "x"),
            {"mime_type": 0, "text": 1},
        ),
    ]

    span = Span.from_bigquery_row({"content_parts": parts})

    assert len(span.content_parts) == 1
    assert span.content_parts[0].text == "x"
    assert span.content_parts[0].mime_type == "text/plain"

  def test_from_bigquery_row_reads_bigquery_row_object_ref(self):
    row_object_ref = Row(
        ("gs://bucket/obj", "v1", "auth", {"k": "v"}),
        {"uri": 0, "version": 1, "authorizer": 2, "details": 3},
    )
    parts = [
        Row(
            ("row with row", row_object_ref),
            {"text": 0, "object_ref": 1},
        ),
        {"text": "dict with row", "object_ref": row_object_ref},
        Row(
            (
                "row with dict",
                {
                    "uri": "gs://bucket/obj",
                    "version": "v1",
                    "authorizer": "auth",
                    "details": {"k": "v"},
                },
            ),
            {"text": 0, "object_ref": 1},
        ),
        {
            "text": "dict with mapping",
            "object_ref": types.MappingProxyType(
                {
                    "uri": "gs://bucket/obj",
                    "version": "v1",
                    "authorizer": "auth",
                    "details": {"k": "v"},
                }
            ),
        },
        {
            "text": "dict with partial row",
            "object_ref": Row(("gs://bucket/obj",), {"uri": 0}),
        },
    ]

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == [
        "row with row",
        "dict with row",
        "row with dict",
        "dict with mapping",
        "dict with partial row",
    ]
    for part in span.content_parts[:4]:
      assert part.object_ref == ObjectRef(
          uri="gs://bucket/obj",
          version="v1",
          authorizer="auth",
          details={"k": "v"},
      )
    assert span.content_parts[4].object_ref == ObjectRef(uri="gs://bucket/obj")

  def test_from_bigquery_row_reads_protobuf_struct(self):
    struct_pb2 = pytest.importorskip("google.protobuf.struct_pb2")
    struct_object_ref = struct_pb2.Struct()
    struct_object_ref.update(
        {"uri": "gs://bucket/struct", "version": "v1", "authorizer": "auth"}
    )
    struct_part = struct_pb2.Struct()
    struct_part.update(
        {
            "text": "struct part",
            "object_ref": {"uri": "gs://bucket/nested-struct"},
        }
    )
    parts = [
        {"text": "dict with struct", "object_ref": struct_object_ref},
        struct_part,
    ]

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == [
        "dict with struct",
        "struct part",
    ]
    assert span.content_parts[0].object_ref == ObjectRef(
        uri="gs://bucket/struct", version="v1", authorizer="auth"
    )
    assert span.content_parts[1].object_ref == ObjectRef(
        uri="gs://bucket/nested-struct"
    )

  def test_from_bigquery_row_reads_mapping_without_get(self):
    parts = [
        {
            "text": "dict with get-less mapping",
            "object_ref": _MappingWithoutGet(
                {
                    "uri": "gs://bucket/get-less",
                    "version": "v2",
                    "authorizer": "other-auth",
                }
            ),
        },
        _MappingWithoutGet(
            {
                "text": "get-less mapping part",
                "object_ref": _MappingWithoutGet(
                    {"uri": "gs://bucket/nested-get-less"}
                ),
            }
        ),
    ]

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == [
        "dict with get-less mapping",
        "get-less mapping part",
    ]
    assert span.content_parts[0].object_ref == ObjectRef(
        uri="gs://bucket/get-less", version="v2", authorizer="other-auth"
    )
    assert span.content_parts[1].object_ref == ObjectRef(
        uri="gs://bucket/nested-get-less"
    )

  def test_from_bigquery_row_reads_registered_mapping_without_get(self):
    part = _RegisteredMapping(
        {
            "text": "registered mapping part",
            "object_ref": _RegisteredMapping({"uri": "gs://bucket/registered"}),
        }
    )

    span = Span.from_bigquery_row({"content_parts": [part]})

    assert span.content_parts == [
        ContentPart(
            text="registered mapping part",
            object_ref=ObjectRef(uri="gs://bucket/registered"),
        )
    ]

  def test_from_bigquery_row_skips_broken_registered_mapping(self):
    broken = _BrokenRegisteredMapping()

    span = Span.from_bigquery_row(
        {
            "content_parts": [
                broken,
                {"text": "kept", "object_ref": broken},
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_ignores_empty_registered_object_ref(self):
    span = Span.from_bigquery_row(
        {
            "content_parts": [
                {"text": "kept", "object_ref": _EmptyRegisteredMapping()}
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_ignores_short_registered_object_ref(self):
    span = Span.from_bigquery_row(
        {
            "content_parts": [
                {"text": "kept", "object_ref": _ShortRegisteredMapping()}
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_ignores_short_keys_registered_object_ref(self):
    span = Span.from_bigquery_row(
        {
            "content_parts": [
                {"text": "kept", "object_ref": _ShortKeysRegisteredMapping()}
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_skips_short_registered_mapping(self):
    span = Span.from_bigquery_row(
        {
            "content_parts": [
                _ShortRegisteredMapping(),
                {"text": "kept"},
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_skips_short_keys_registered_mapping(self):
    span = Span.from_bigquery_row(
        {
            "content_parts": [
                _ShortKeysRegisteredMapping(),
                {"text": "kept"},
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_skips_unconvertible_mappings(self):
    unconvertible = _UnconvertibleMapping()

    span = Span.from_bigquery_row(
        {
            "content_parts": [
                unconvertible,
                {"text": "kept", "object_ref": unconvertible},
            ]
        }
    )

    assert span.content_parts == [ContentPart(text="kept")]

  @pytest.mark.parametrize(
      "object_ref",
      [None, "gs://x", [], {}, Row((), {}), _MappingWithoutGet({})],
  )
  def test_from_bigquery_row_ignores_missing_or_non_mapping_object_ref(
      self, object_ref
  ):
    span = Span.from_bigquery_row(
        {"content_parts": [{"text": "kept", "object_ref": object_ref}]}
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_ignores_pandas_na_object_ref(self):
    pd = pytest.importorskip("pandas")

    span = Span.from_bigquery_row(
        {"content_parts": [{"text": "kept", "object_ref": pd.NA}]}
    )

    assert span.content_parts == [ContentPart(text="kept")]

  def test_from_bigquery_row_ignores_non_mapping_content_part_elements(self):
    parts = [
        "text",
        {"mime_type": "text/plain", "text": "kept"},
    ]

    span = Span.from_bigquery_row({"content_parts": parts})

    assert [part.text for part in span.content_parts] == ["kept"]

  def test_from_bigquery_row_ignores_non_iterable_content_parts(self):
    span = Span.from_bigquery_row({"content_parts": object()})

    assert span.content_parts == []

  def test_from_bigquery_row_normalizes_nullable_content_and_attributes(self):
    pd = pytest.importorskip("pandas")

    span = Span.from_bigquery_row({"content": pd.NA, "attributes": pd.NA})

    assert span.content == {}
    assert span.attributes == {}

  @pytest.mark.parametrize("value", [None, float("nan")])
  def test_from_bigquery_row_normalizes_missing_content_and_attributes(
      self, value
  ):
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=value, attributes=value
        )
    )

    assert span.content == {}
    assert span.attributes == {}
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response is None

  def test_from_bigquery_row_normalizes_nullable_content_and_attributes_row(
      self,
  ):
    pd = pytest.importorskip("pandas")
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=pd.NA, attributes=pd.NA
        )
    )

    assert span.content == {}
    assert span.attributes == {}
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response is None

  @pytest.mark.parametrize("attributes", [["invalid"], False])
  def test_from_bigquery_row_normalizes_non_dict_attributes(self, attributes):
    span = Span.from_bigquery_row({"attributes": attributes})

    assert span.attributes == {}

  @pytest.mark.parametrize(
      "attributes",
      ["[]", "false", "null", "0", '""', "[1]", "true", "1", '"text"'],
  )
  def test_from_bigquery_row_normalizes_serialized_non_dict_attributes(
      self, attributes
  ):
    span = Span.from_bigquery_row({"attributes": attributes})

    assert span.attributes == {}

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
      span = Span.from_bigquery_row(
          _bigquery_row(
              event_type="AGENT_RESPONSE", content=content, attributes={}
          )
      )

      assert span.content == value
      assert span.summary == expected
      trace = Trace(trace_id="trace", session_id="session", spans=[span])
      assert trace.final_response == expected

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
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=content, attributes={}
        )
    )

    assert span.content == expected_content
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response == expected_response

  def test_from_bigquery_row_keeps_nested_nonstandard_constant(self):
    content = '{"response": "hi", "score": NaN}'

    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=content, attributes={}
        )
    )

    assert span.content["response"] == "hi"
    assert math.isnan(span.content["score"])
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response == "hi"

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

    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content=content,
            attributes={},
        )
    )
    python_span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE", content=expected, attributes={}
        )
    )

    assert span.content == expected
    if kind == "nested_dict":
      assert type(span.content["response"][0]) is int
    elif kind == "nested_object":
      assert type(span.content[0]["ids"][0]) is str
      assert type(span.content[1]) is int
    assert span.summary == python_span.summary
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    python_trace = Trace(
        trace_id="trace", session_id="session", spans=[python_span]
    )
    assert trace.final_response == python_trace.final_response
    if kind == "object":
      assert trace.final_response == '["sku-1","sku-2"]'
    assert json.loads(format_output(span))["content"] == expected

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

    span = Span.from_bigquery_row({"content": values[kind]})

    assert span.content == expected
    assert type(span.content) is expected_type

  def test_from_bigquery_row_normalizes_nested_numpy_nan_content(self):
    np = pytest.importorskip("numpy")
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content={"response": {"score": np.float32("nan")}},
            attributes={},
        )
    )

    assert span.content == {"response": {"score": None}}
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response == '{"score":null}'

    def reject_constant(value):
      raise ValueError(f"Unexpected JSON constant: {value}")

    output = json.loads(format_output(span), parse_constant=reject_constant)
    assert output["content"]["response"]["score"] is None

  def test_from_bigquery_row_normalizes_numpy_float_array_nan_content(self):
    np = pytest.importorskip("numpy")
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content={"response": np.array([0.5, np.nan], dtype=np.float32)},
            attributes={},
        )
    )

    assert span.content == {"response": [0.5, None]}
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response == "[0.5,null]"

  def test_from_bigquery_row_normalizes_nested_numpy_float64_nan_content(self):
    np = pytest.importorskip("numpy")
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content={"response": {"score": np.float64("nan")}},
            attributes={},
        )
    )

    assert span.content == {"response": {"score": None}}
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.final_response == '{"score":null}'

    def reject_constant(value):
      raise ValueError(f"Unexpected JSON constant: {value}")

    output = json.loads(format_output(span), parse_constant=reject_constant)
    assert output["content"]["response"]["score"] is None

  @pytest.mark.parametrize("dtype", ("float16", "float32", "float64"))
  def test_final_response_writes_numpy_infinity_as_text(self, dtype):
    np = pytest.importorskip("numpy")
    scores = np.array([[np.inf, -np.inf], [np.nan, 1.5]], dtype=dtype)
    self._assert_strict_response(
        {"best": scores[0, 0], "scores": scores},
        {
            "best": "Infinity",
            "scores": [["Infinity", "-Infinity"], [None, 1.5]],
        },
    )

  def test_final_response_writes_native_non_finite_values(self):
    self._assert_strict_response(
        [("é NaN", math.inf, -math.inf, math.nan), {"finite": -0.0}],
        [["é NaN", "Infinity", "-Infinity", None], {"finite": -0.0}],
    )

  @pytest.mark.parametrize(
      ("value", "expected"),
      [(math.nan, "[null]"), (math.inf, '["Infinity"]')],
  )
  def test_final_response_writes_a_single_constant(self, value, expected):
    assert self._final_response([value]) == expected

  def test_final_response_rewrites_only_bare_constants(self):
    assert self._final_response(
        {1: "a", "1": 'NaN "Infinity\\', "x": math.inf}
    ) == (r'{"1":"a","1":"NaN \"Infinity\\","x":"Infinity"}')

  def test_loaded_answer_keeps_a_numeric_infinity(self):
    span = Span.from_bigquery_row(
        {"event_type": "AGENT_RESPONSE", "content": {"response": [math.inf]}}
    )
    assert span.content["response"] == [math.inf]

  def test_span_summary_keeps_a_bare_infinity(self):
    span = Span.from_bigquery_row(
        {"event_type": "USER_MESSAGE_RECEIVED", "content": [math.inf]}
    )
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert "[Infinity]" in format_output(trace, fmt="text")

  def _final_response(self, value):
    span = Span.from_bigquery_row(
        {"event_type": "AGENT_RESPONSE", "content": {"response": value}}
    )
    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    return trace.final_response

  def _assert_strict_response(self, value, expected):
    def reject_constant(value):
      raise ValueError(f"Unexpected JSON constant: {value}")

    text = self._final_response(value)
    assert json.loads(text, parse_constant=reject_constant) == expected

  def test_from_bigquery_row_normalizes_numpy_dict_keys(self):
    np = pytest.importorskip("numpy")

    span = Span.from_bigquery_row(
        {"content": {np.str_("outer"): {np.int64(1): "value"}}}
    )

    assert span.content == {"outer": {1: "value"}}
    assert type(next(iter(span.content))) is str
    assert type(next(iter(span.content["outer"]))) is int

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

    span = Span.from_bigquery_row({"content": np.array(text)})

    assert span.content == expected

  def test_from_bigquery_row_decodes_zero_dimensional_numpy_json_number(self):
    np = pytest.importorskip("numpy")

    array_content = Span.from_bigquery_row({"content": np.array("5")})
    string_content = Span.from_bigquery_row({"content": "5"})

    assert array_content.content == string_content.content == 5

  def test_from_bigquery_row_keeps_zero_dimensional_numpy_datetime_content(
      self,
  ):
    np = pytest.importorskip("numpy")

    span = Span.from_bigquery_row(
        {"content": np.array("2024-01-01", dtype="datetime64[D]")}
    )

    assert span.content == "2024-01-01"

  def test_from_bigquery_row_decodes_zero_dimensional_numpy_attributes(self):
    np = pytest.importorskip("numpy")

    span = Span.from_bigquery_row(
        {"attributes": np.array('{"source": "numpy"}')}
    )

    assert span.attributes == {"source": "numpy"}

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

    span = Span.from_bigquery_row({"attributes": row_attributes})

    assert span.attributes is expected_attributes
    assert span.attributes[key] is expected_value
    row_attributes["after_load"] = True
    assert span.attributes["after_load"]
    if kind == "recursive":
      assert span.attributes[key][0] is expected_value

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
      span = Span.from_bigquery_row({"attributes": value})

      assert span.attributes == {}
      assert span.otel_span_id is None

  def test_from_bigquery_row_rejects_object_wrapped_attribute_dict(self):
    np = pytest.importorskip("numpy")
    attributes = np.array(
        {
            "otel": {"span_id": "leaked"},
            "source_event_id": "also-leaked",
        },
        dtype=object,
    )

    span = Span.from_bigquery_row({"attributes": attributes})

    assert span.attributes == {}
    assert span.otel_span_id is None
    assert span.source_event_id is None

  def test_from_bigquery_row_reads_zero_dimensional_attributes_once(self):
    np = pytest.importorskip("numpy")

    class CountingArray(np.ndarray):
      calls = 0

      def __getitem__(self, key):
        self.calls += 1
        return super().__getitem__(key)

    attributes = np.array('{"source": "numpy"}').view(CountingArray)

    span = Span.from_bigquery_row({"attributes": attributes})

    assert span.attributes == {"source": "numpy"}
    assert attributes.calls == 1

  def test_from_bigquery_row_handles_recursive_attribute_json(
      self, monkeypatch
  ):
    np = pytest.importorskip("numpy")

    def raise_recursion_error(text):
      del text
      raise RecursionError("forced recursive JSON failure")

    monkeypatch.setattr(trace_module.json, "loads", raise_recursion_error)

    for attributes in ('{"nested": null}', np.array('{"nested": null}')):
      span = Span.from_bigquery_row({"attributes": attributes})

      assert span.attributes == {}

  def test_from_bigquery_row_decodes_attribute_json(self):
    np = pytest.importorskip("numpy")

    for attributes in ('{"source": "text"}', np.array('{"source": "text"}')):
      span = Span.from_bigquery_row({"attributes": attributes})

      assert span.attributes == {"source": "text"}

  @pytest.mark.parametrize("text", ("[]", "1", "null"))
  def test_from_bigquery_row_rejects_non_object_json_attributes(self, text):
    np = pytest.importorskip("numpy")

    assert Span.from_bigquery_row({"attributes": text}).attributes == {}
    assert (
        Span.from_bigquery_row({"attributes": np.array(text)}).attributes == {}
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
    shared = [np.int64(1)]

    assert Span.from_bigquery_row({"content": np.ma.masked}).content == {}
    assert Span.from_bigquery_row({"content": zero_dimensional}).content == {}
    assert Span.from_bigquery_row({"content": one_dimensional}).content == [
        None
    ]
    assert Span.from_bigquery_row({"content": cyclic}).content == {"self": None}
    assert Span.from_bigquery_row({"content": matrix}).content == [[1, 2]]
    assert Span.from_bigquery_row({"content": [shared, shared]}).content == [
        [1],
        [1],
    ]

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

    span = Span.from_bigquery_row({"content": content})

    assert span.content == expected

  def test_from_bigquery_row_keeps_nested_masked_array_objects(self):
    np = pytest.importorskip("numpy")
    data = np.empty((), dtype=[("objects", "O", (2,))])
    data["objects"][0] = np.ma.array([[1, 2]])
    data["objects"][1] = np.ma.array([[3, 4]])
    mask = np.zeros((), dtype=[("objects", "?", (2,))])
    content = np.ma.array(data, mask=mask)

    span = Span.from_bigquery_row({"content": content})

    assert span.content == ([[[1, 2]], [[3, 4]]],)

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

    span = Span.from_bigquery_row({"content": content})

    assert span.content == expected

  def test_from_bigquery_row_does_not_read_masked_self_reference(self):
    np = pytest.importorskip("numpy")
    data = np.empty(1, dtype=object)
    data[0] = data
    content = np.ma.array(data, mask=[True])

    span = Span.from_bigquery_row({"content": content})

    assert span.content == [None]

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

    assert Span.from_bigquery_row({"content": partially_masked}).content == [
        ((None, 2.0), 3.0)
    ]
    assert Span.from_bigquery_row({"content": with_nan}).content == [
        ((1.0, None), 3.0),
        ((4.0, 5.0), None),
    ]

  def test_from_bigquery_row_normalizes_structured_scalar_fields(self):
    np = pytest.importorskip("numpy")
    content = np.array(
        [(np.nan, np.datetime64("2026-01-01"), np.timedelta64(5, "s"))],
        dtype=[("score", "f8"), ("date", "M8[D]"), ("duration", "m8[s]")],
    )

    span = Span.from_bigquery_row({"content": content})

    assert span.content == [(None, "2026-01-01", "5 seconds")]

  def test_from_bigquery_row_normalizes_cyclic_structured_object_field(self):
    np = pytest.importorskip("numpy")
    content = np.ma.array(
        np.zeros(1, dtype=[("number", "i8"), ("object", "O")]),
        mask=[(False, False)],
    )
    content.data["object"][0] = content.data

    span = Span.from_bigquery_row({"content": content})

    assert span.content == [(0, [(0, None)])]

  def test_from_bigquery_row_normalizes_single_genfromtxt_row(self):
    np = pytest.importorskip("numpy")
    content = np.genfromtxt(
        ["1,2"],
        delimiter=",",
        dtype=[("a", "f8"), ("b", "f8")],
        usemask=True,
    )

    span = Span.from_bigquery_row({"content": content})

    assert span.content == (1.0, 2.0)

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

    array_content = Span.from_bigquery_row({"content": base}).content
    matrix_content = Span.from_bigquery_row(
        {"content": base.view(np.matrix)}
    ).content

    assert matrix_content == array_content == expected

  def test_from_bigquery_row_normalizes_masked_matrix(self):
    np = pytest.importorskip("numpy")
    content = np.ma.array(np.array([[1, 2]]).view(np.matrix))

    span = Span.from_bigquery_row({"content": content})

    assert span.content == [[1, 2]]

  def test_from_bigquery_row_rejects_matrix_from_asarray(self, monkeypatch):
    np = pytest.importorskip("numpy")
    content = np.array([[1, 2]]).view(np.matrix)
    real_asarray = np.asarray

    def keep_matrix(value):
      return value if value is content else real_asarray(value)

    monkeypatch.setattr(np, "asarray", keep_matrix)

    span = Span.from_bigquery_row({"content": content})

    assert span.content == {}

  def test_from_bigquery_row_handles_matrix_iteration_error(self, monkeypatch):
    np = pytest.importorskip("numpy")

    class RaisingArray(np.ndarray):

      def __iter__(self):
        raise RuntimeError("iteration failed")

    content = np.array([[1, 2]]).view(np.matrix)
    uniterable = np.asarray(content).view(RaisingArray)
    monkeypatch.setattr(np, "asarray", lambda value: uniterable)

    span = Span.from_bigquery_row({"content": content})

    assert span.content == {}

  def test_from_bigquery_row_handles_json_integer_limit(self):
    import sys

    np = pytest.importorskip("numpy")
    get_limit = getattr(sys, "get_int_max_str_digits", lambda: 0)
    limit = get_limit()
    if not limit:
      pytest.skip("Python integer string conversion limit is disabled")
    text = "1" * (limit + 1)

    for attributes in (text, np.array(text)):
      span = Span.from_bigquery_row({"content": text, "attributes": attributes})

      assert span.content == {"raw": text}
      assert span.attributes == {}

  def test_from_bigquery_row_handles_recursive_content_json(self, monkeypatch):
    text = '{"nested": null}'

    def raise_recursion_error(value):
      del value
      raise RecursionError("forced recursive JSON failure")

    monkeypatch.setattr(trace_module.json, "loads", raise_recursion_error)

    span = Span.from_bigquery_row({"content": text, "attributes": {}})

    assert span.content == {"raw": text}

  def test_collect_session_facts_handles_guarded_numpy_values(self):
    np = pytest.importorskip("numpy")
    from bigquery_agent_analytics.rule_taxonomy import collect_session_facts

    content = {}
    content["self"] = content
    rows = [
        {
            "session_id": "session",
            "event_type": "AGENT_COMPLETED",
            "content": content,
            "attributes": np.ma.masked,
        }
    ]

    facts = collect_session_facts(rows)

    assert facts.session_id == "session"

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
    spans = []
    if earlier_response is not None:
      spans.append(
          Span.from_bigquery_row(
              _bigquery_row(
                  event_type="AGENT_RESPONSE",
                  content={"response": earlier_response},
                  attributes={},
              )
          )
      )
    span = Span.from_bigquery_row(
        _bigquery_row(
            event_type="AGENT_RESPONSE",
            content={"response": getattr(np, dtype)("nan")},
            attributes={},
        )
    )

    assert span.content == {"response": None}
    trace = Trace(trace_id="trace", session_id="session", spans=[*spans, span])
    assert trace.final_response == expected

  def test_from_bigquery_row_keeps_dict_content_and_attributes(self):
    row_content = {"text": "hello"}
    row_attributes = {"model": "test"}
    expected_content = row_content
    expected_attributes = row_attributes
    span = Span.from_bigquery_row(
        {"content": row_content, "attributes": row_attributes}
    )

    assert span.content == {"text": "hello"}
    assert span.content is expected_content
    assert span.attributes == {"model": "test"}
    assert span.attributes is expected_attributes
    row_content["after_load"] = True
    row_attributes["after_load"] = True
    assert span.content["after_load"]
    assert span.attributes["after_load"]

  def test_plain_dict_loaders_run_when_numpy_import_is_blocked(self):
    import os
    import pathlib
    import subprocess
    import sys
    import textwrap

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    blocker = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class BlockNumpy(importlib.abc.MetaPathFinder):
          def find_spec(self, fullname, path=None, target=None):
            if fullname == "numpy" or fullname.startswith("numpy."):
              raise ModuleNotFoundError("numpy blocked for test")
            return None

        sys.meta_path.insert(0, BlockNumpy())

        import pytest
        raise SystemExit(
            pytest.main(["-q", "-p", "no:cacheprovider", *sys.argv[1:]])
        )
        """
    )
    env = dict(os.environ)
    pythonpath = [str(repo_root / "src")]
    if env.get("PYTHONPATH"):
      pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    tests = [
        "tests/test_sdk_trace.py::TestSpan::"
        "test_from_bigquery_row_keeps_dict_content_and_attributes",
        "tests/test_performance_evaluator.py::TestTraceEvent::"
        "test_from_bigquery_row_keeps_plain_python_content_object",
    ]

    result = subprocess.run(
        [sys.executable, "-c", blocker, *tests],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout

  def test_label_tool_event(self):
    span = Span(
        event_type="TOOL_STARTING",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "search_web"},
    )
    assert "TOOL_STARTING" in span.label
    assert "(search_web)" in span.label

  def test_label_error_event(self):
    span = Span(
        event_type="LLM_ERROR",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        status="ERROR",
    )
    assert "ERROR" in span.label

  def test_tool_name_for_tool_event(self):
    span = Span(
        event_type="TOOL_STARTING",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "search_contacts"},
    )
    assert span.tool_name == "search_contacts"

  def test_tool_name_for_hitl_event(self):
    span = Span(
        event_type="HITL_APPROVAL_REQUESTED",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "book_meeting"},
    )
    assert span.tool_name == "book_meeting"

  def test_tool_name_none_for_non_tool_event(self):
    span = Span(
        event_type="USER_MESSAGE_RECEIVED",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"text_summary": "Hello"},
    )
    assert span.tool_name is None

  def test_tool_name_none_when_missing(self):
    span = Span(
        event_type="TOOL_STARTING",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={},
    )
    assert span.tool_name is None

  def test_tool_name_none_when_empty(self):
    span = Span(
        event_type="TOOL_STARTING",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": ""},
    )
    assert span.tool_name is None

  def test_tool_name_does_not_leak_for_non_tool_event_with_tool_key(self):
    """Non-tool events carrying an incidental content['tool'] key must
    NOT surface it as tool_name. The attribute means "this span invoked
    a tool" — arbitrary payloads that happen to use the same key name
    should return None."""
    span = Span(
        event_type="AGENT_THOUGHT",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "looks_like_a_tool_but_isnt", "note": "reasoning"},
    )
    assert span.tool_name is None

  def test_tool_name_does_not_leak_for_llm_response_with_tool_key(self):
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "I'll use a tool", "tool": "mentioned_in_text"},
    )
    assert span.tool_name is None

  @pytest.mark.parametrize(
      "event_type",
      [None, pytest.param("pandas_na", id="pd.NA"), float("nan"), 5],
  )
  def test_direct_span_non_string_event_type_is_unknown(self, event_type):
    if event_type == "pandas_na":
      event_type = pytest.importorskip("pandas").NA
    span = Span(
        event_type=event_type,
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "answer", "tool": "not-a-tool"},
        status="ERROR",
    )

    assert span.tool_name is None
    assert span.label == "UNKNOWN [agent] ERROR"
    assert span.summary == "answer"
    assert span.failure_context == "UNKNOWN"

    trace = Trace(trace_id="trace", session_id="session", spans=[span])
    assert trace.tool_calls == []
    assert trace.final_response is None
    assert trace.errors()[0]["event_type"] == "UNKNOWN"

  @pytest.mark.parametrize(
      "event_type",
      [None, pytest.param("pandas_na", id="pd.NA"), float("nan"), 5],
  )
  def test_final_response_ignores_non_string_event_type(self, event_type):
    if event_type == "pandas_na":
      event_type = pytest.importorskip("pandas").NA
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": "answer"},
        ),
        Span(
            event_type=event_type,
            agent="agent",
            timestamp=ts,
            content={"response": "not an answer"},
        ),
    ]

    trace = Trace(trace_id="trace", session_id="session", spans=spans)
    assert trace.final_response == "answer"

  def test_direct_span_empty_event_type_is_unchanged(self):
    span = Span(
        event_type="",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"response": "answer"},
    )

    assert span.label == ""
    assert span.summary == "answer"

  def test_summary_with_text(self):
    span = Span(
        event_type="USER_MESSAGE_RECEIVED",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"text_summary": "What is the weather?"},
    )
    assert span.summary == "What is the weather?"

  @pytest.mark.parametrize(
      "content, expected",
      [
          pytest.param(
              {"text_summary": "sum", "response": "resp"},
              "sum",
              id="text-summary-before-response",
          ),
          pytest.param(
              {"text": "txt", "raw": "rw"}, "txt", id="text-before-raw"
          ),
          pytest.param({"response": 0.93}, "0.93", id="number"),
          pytest.param({"response": 0, "text": "later"}, "0", id="zero"),
          pytest.param({"response": False}, "false", id="false"),
          pytest.param({"response": ["a"]}, '["a"]', id="list"),
          pytest.param({"response": {"score": 1}}, '{"score":1}', id="dict"),
          pytest.param(
              {"response": math.nan, "text": "later"}, "later", id="nan"
          ),
          pytest.param(None, "later", id="pandas-na"),
          pytest.param(lambda np: np.array([]), "later", id="numpy-empty"),
          pytest.param(
              lambda np: np.empty((0, 3)), "later", id="numpy-empty-first-axis"
          ),
          pytest.param(
              lambda np: np.empty((2, 0)), "[[],[]]", id="numpy-empty-last-axis"
          ),
          pytest.param(
              lambda np: np.array("[]"), "[]", id="numpy-zero-dimensional"
          ),
          pytest.param(
              lambda np: np.ma.array([]), "[]", id="numpy-empty-masked"
          ),
          pytest.param(
              lambda np: np.empty(0).view(np.memmap),
              "[]",
              id="numpy-empty-memmap",
          ),
          pytest.param(
              {"response": {"text": "x" * 200}},
              '{"text":"' + "x" * 108 + "...",
              id="long-dict",
          ),
          pytest.param(
              {
                  "text_summary": "",
                  "response": "text: 'hello'",
                  "text": "later",
              },
              "hello",
              id="wrapped-string",
          ),
          pytest.param(
              {"text_summary": [], "response": "text: ''", "text": "later"},
              "part",
              id="empty-wrapper",
          ),
          pytest.param([], "[]", id="bare-empty-list"),
          pytest.param({}, "part", id="bare-empty-dict"),
          pytest.param({"response": []}, "", id="empty-list"),
          pytest.param({"response": {}}, "part", id="empty-dict"),
          pytest.param(
              {"response": [], "text": "later"},
              "later",
              id="empty-list-then-text",
          ),
          pytest.param(
              {"response": {}, "text": "later"},
              "later",
              id="empty-dict-then-text",
          ),
          pytest.param({"raw": []}, "part", id="empty-list-with-part"),
          pytest.param(
              {"response": {("a", 1): 2}}, "{('a', 1): 2}", id="key-not-json"
          ),
          pytest.param(
              {"response": (), "text": "later"},
              "later",
              id="empty-tuple-then-text",
          ),
      ],
  )
  def test_summary_decoded_content(self, content, expected):
    if content is None:
      content = {"response": pytest.importorskip("pandas").NA, "text": "later"}
    elif callable(content):
      content = {
          "response": content(pytest.importorskip("numpy")),
          "text": "later",
      }
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content=content,
        content_parts=[ContentPart(text="part")] if expected == "part" else [],
    )
    assert span.summary == expected

  @pytest.mark.parametrize("key", ["text_summary", "response", "text", "raw"])
  def test_summary_empty_numpy_array_falls_through_to_content_parts(self, key):
    np = pytest.importorskip("numpy")
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={key: np.array([])},
        content_parts=[ContentPart(text="part")],
    )
    assert span.summary == "part"

  @pytest.mark.parametrize(
      "module, attrs",
      [
          pytest.param("foreign", {"shape": (0,)}, id="foreign-ndarray"),
          pytest.param("numpy", {}, id="numpy-impostor-no-shape"),
          pytest.param(
              "numpy", {"shape": (0,)}, id="numpy-impostor-empty-shape"
          ),
          pytest.param(None, {}, id="missing-module"),
      ],
  )
  def test_summary_shows_foreign_ndarray(self, module, attrs):
    attrs = {**attrs, "__str__": lambda self: "foreign array"}
    if module is None:
      ndarray = eval("type('ndarray', (), attrs)", {"attrs": attrs})
      assert not hasattr(ndarray, "__module__")
    else:
      ndarray = type("ndarray", (), {**attrs, "__module__": module})
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"response": ndarray(), "text": "later"},
    )
    assert span.summary == "foreign array"

  def test_summary_with_lazy_numpy_that_fails_to_load(self, monkeypatch):
    class BrokenNumpy(types.ModuleType):

      def __getattribute__(self, name):
        raise ImportError(name)

    monkeypatch.setitem(sys.modules, "numpy", BrokenNumpy("numpy"))
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"response": "hello"},
    )
    assert span.summary == "hello"

  @pytest.mark.parametrize(
      "numpy",
      [None, object(), types.SimpleNamespace(ndarray=str)],
      ids=["none", "non-module", "simple-namespace"],
  )
  def test_summary_with_numpy_entry_that_is_not_a_module(
      self, monkeypatch, numpy
  ):
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"response": "hello"},
    )
    assert span.summary == "hello"

  def test_summary_with_numpy_module_subclass(self, monkeypatch):
    np = pytest.importorskip("numpy")

    class NumpyModule(types.ModuleType):
      pass

    numpy = NumpyModule("numpy")
    numpy.ndarray = np.ndarray
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    span = Span(
        event_type="LLM_RESPONSE",
        agent=None,
        timestamp=datetime.now(timezone.utc),
        content={"response": np.array([]), "text": "later"},
    )
    assert span.summary == "later"

  def test_summary_truncation(self):
    long_text = "x" * 200
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"text_summary": long_text},
    )
    assert len(span.summary) == 120
    assert span.summary.endswith("...")

  def test_summary_from_error_message(self):
    span = Span(
        event_type="TOOL_ERROR",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        error_message="Connection refused",
        status="ERROR",
    )
    assert span.summary == "Connection refused"

  def test_summary_from_content_parts(self):
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={},
        content_parts=[
            ContentPart(
                mime_type="image/png",
                uri="gs://bucket/image.png",
            )
        ],
    )
    assert "image/png" in span.summary
    assert "gs://bucket/image.png" in span.summary

  def test_from_bigquery_row_with_object_ref(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": "{}",
        "attributes": "{}",
        "content_parts": [
            {
                "mime_type": "image/png",
                "uri": None,
                "text": None,
                "storage_mode": "GCS_REFERENCE",
                "object_ref": {
                    "uri": "gs://bucket/ref.png",
                    "version": "v1",
                    "authorizer": "sa@proj.iam",
                    "details": None,
                },
                "part_index": 0,
                "part_attributes": '{"source": "camera"}',
            }
        ],
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert len(span.content_parts) == 1
    part = span.content_parts[0]
    assert part.object_ref is not None
    assert part.object_ref.uri == "gs://bucket/ref.png"
    assert part.object_ref.version == "v1"
    assert part.object_ref.authorizer == "sa@proj.iam"
    assert part.part_index == 0
    assert part.part_attributes == '{"source": "camera"}'

  def test_summary_from_object_ref_uri(self):
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={},
        content_parts=[
            ContentPart(
                mime_type="audio/wav",
                object_ref=ObjectRef(uri="gs://b/audio.wav"),
            )
        ],
    )
    assert "audio/wav" in span.summary
    assert "gs://b/audio.wav" in span.summary

  def test_summary_raw_content_fallback(self):
    """AGENT_STARTING stores raw string content."""
    span = Span(
        event_type="AGENT_STARTING",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"raw": "You are a helpful assistant"},
    )
    assert span.summary == "You are a helpful assistant"

  def test_summary_unwraps_text_single_quoted(self):
    """`text: 'hello'` wrapper should be stripped from response."""
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "text: 'hello world'"},
    )
    assert span.summary == "hello world"

  def test_summary_unwraps_text_double_quoted(self):
    """`text: \"hello\"` wrapper should be stripped too."""
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": 'text: "hello world"'},
    )
    assert span.summary == "hello world"

  def test_summary_unwraps_truncated_text_field(self):
    """Truncated `text: 'abc...` (no closing quote) strips opening quote only."""
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "text: 'I found three Priyas"},
    )
    assert span.summary == "I found three Priyas"

  def test_summary_leaves_plain_text_alone(self):
    """A response without the wrapper must be returned unchanged."""
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "Booking confirmed for Priya Patel."},
    )
    assert span.summary == "Booking confirmed for Priya Patel."

  def test_summary_leaves_non_wrapper_text_prefix_alone(self):
    """`text:` without a following space-quoted value is not our wrapper."""
    span = Span(
        event_type="LLM_RESPONSE",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"response": "text:the-tool-id-is-x"},
    )
    # No leading `text: ` (with space), so the unwrapper leaves it alone.
    assert span.summary == "text:the-tool-id-is-x"


class TestTrace:
  """Tests for Trace class."""

  def _make_spans(self):
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    return [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent=None,
            timestamp=ts,
            content={"text_summary": "Hello"},
            span_id="s1",
        ),
        Span(
            event_type="AGENT_STARTING",
            agent="my_agent",
            timestamp=ts,
            span_id="s2",
            parent_span_id="s1",
        ),
        Span(
            event_type="TOOL_STARTING",
            agent="my_agent",
            timestamp=ts,
            content={"tool": "search", "args": {"q": "hi"}},
            span_id="s3",
            parent_span_id="s2",
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="my_agent",
            timestamp=ts,
            content={"tool": "search", "result": {"data": 1}},
            span_id="s4",
            parent_span_id="s2",
            latency_ms=100,
            status="OK",
        ),
        Span(
            event_type="AGENT_COMPLETED",
            agent="my_agent",
            timestamp=ts,
            content={"response": "Hi there!"},
            span_id="s5",
            parent_span_id="s1",
        ),
    ]

  def test_build_tree(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=self._make_spans(),
    )
    roots = trace._build_tree()
    assert len(roots) == 1
    assert roots[0].span_id == "s1"
    assert len(roots[0].children) >= 1

  def test_render_tree(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=self._make_spans(),
        total_latency_ms=500,
    )
    output = trace.render()
    assert "t1" in output
    assert "sess-1" in output
    assert "USER_MESSAGE_RECEIVED" in output
    assert "TOOL_STARTING" in output

  def test_render_color_default_off(self):
    """Default render() must not emit ANSI escape codes."""
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        Span(
            event_type="TOOL_ERROR",
            agent="agent",
            timestamp=ts,
            content={"tool": "search"},
            error_message="boom",
            status="ERROR",
            span_id="s1",
        ),
    ]
    trace = Trace(trace_id="t1", session_id="sess-1", spans=spans)
    output = trace.render()
    assert "\x1b[" not in output

  def test_render_color_true_wraps_error_icon(self):
    """With color=True, error spans get red ANSI wrap on the cross icon."""
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        Span(
            event_type="TOOL_ERROR",
            agent="agent",
            timestamp=ts,
            content={"tool": "search"},
            error_message="boom",
            status="ERROR",
            span_id="s1",
        ),
    ]
    trace = Trace(trace_id="t1", session_id="sess-1", spans=spans)
    output = trace.render(color=True)
    assert "\x1b[31m\u2717\x1b[0m" in output

  def test_render_color_true_wraps_subtree_warning(self):
    """Parent of an error child gets yellow warning icon wrap."""
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        Span(
            event_type="AGENT_STARTING",
            agent="agent",
            timestamp=ts,
            span_id="s1",
        ),
        Span(
            event_type="TOOL_ERROR",
            agent="agent",
            timestamp=ts,
            content={"tool": "search"},
            error_message="boom",
            status="ERROR",
            span_id="s2",
            parent_span_id="s1",
        ),
    ]
    trace = Trace(trace_id="t1", session_id="sess-1", spans=spans)
    output = trace.render(color=True)
    assert "\x1b[33m\u26a0\x1b[0m" in output
    assert "\x1b[31m\u2717\x1b[0m" in output

  def test_render_color_true_no_wrap_on_success(self):
    """Successful spans stay plain even with color=True."""
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        Span(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"tool": "search", "result": "ok"},
            status="OK",
            span_id="s1",
        ),
    ]
    trace = Trace(trace_id="t1", session_id="sess-1", spans=spans)
    output = trace.render(color=True)
    assert "\x1b[" not in output

  def test_render_handles_unicode_tool_names(self):
    """Non-ASCII tool names must not crash render() and must preserve
    the tree-connector structure on each line. Display-width alignment
    in monospace fonts is a known limitation (tracked separately) —
    this test pins the minimum: no exceptions, connectors emitted."""
    ts = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        Span(
            event_type="TOOL_STARTING",
            agent="agent",
            timestamp=ts,
            content={"tool": "搜索联系人"},
            span_id="s1",
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"tool": "🔍_fuzzy_search", "result": "ok"},
            span_id="s2",
            parent_span_id="s1",
            latency_ms=50,
        ),
    ]
    trace = Trace(trace_id="t1", session_id="sess-1", spans=spans)
    output = trace.render()
    assert "搜索联系人" in output
    assert "🔍_fuzzy_search" in output
    # tree connectors present on every non-header line
    assert "\u2514\u2500" in output or "\u251c\u2500" in output

  def test_render_flat_no_span_ids(self):
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent=None,
            timestamp=ts,
            content={"text_summary": "Hello"},
        ),
        Span(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"response": "Goodbye"},
        ),
    ]
    trace = Trace(
        trace_id="t2",
        session_id="sess-2",
        spans=spans,
    )
    output = trace.render()
    assert "USER_MESSAGE_RECEIVED" in output
    assert "AGENT_COMPLETED" in output

  def test_tool_calls_extraction(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=self._make_spans(),
    )
    calls = trace.tool_calls
    assert len(calls) == 1
    assert calls[0]["tool_name"] == "search"

  def test_final_response(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=self._make_spans(),
    )
    assert trace.final_response == "Hi there!"

  def test_final_response_prefers_llm_response(self):
    """LLM_RESPONSE is preferred over AGENT_COMPLETED."""
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": "LLM said this"},
        ),
        Span(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"response": "Agent said this"},
        ),
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "LLM said this"

  def test_final_response_unwraps_text_prefix_from_llm_response(self):
    """text: '...' wrapper must be stripped at the trace-level accessor too."""
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": "text: 'I found three people named Priya.'"},
        ),
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "I found three people named Priya."

  def test_final_response_unwraps_text_prefix_from_agent_completed(self):
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={"response": 'text: "Booking confirmed."'},
        ),
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "Booking confirmed."

  def test_final_response_null_agent_completed(self):
    """Handles null AGENT_COMPLETED content (ADK plugin behavior)."""
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": "From LLM"},
        ),
        Span(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={},
        ),
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "From LLM"

  @staticmethod
  def _llm_turns(*responses):
    ts = datetime.now(timezone.utc)
    return [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            content={"response": r},
        )
        for r in responses
    ]

  @pytest.mark.parametrize(
      "last_turn",
      [
          "call: run_python",
          "call: list_files | call: preview_file | call: preview_file",
          "text: 'Let me load the file.\n\n' | call: run_python",
          "text: 'Checking the data.' | call: a | call: b",
          "call: mcp.read-file",
          "call: ns:tool",
          # A function call whose name the model left empty.
          "text: 'Let me check.' | call: ",
      ],
  )
  def test_final_response_none_when_run_ends_on_tool_call(self, last_turn):
    """A run cut off mid-tool-use (e.g. at a step limit) has no answer.

    The ADK plugin logs a function-call turn as ``call: <tool>``; that
    text is the model asking for a tool, not the agent's answer.
    """
    spans = self._llm_turns("text: 'Here is my plan.'", last_turn)
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response is None

  def test_final_response_tool_call_turn_falls_back_to_agent_completed(self):
    spans = self._llm_turns("call: exit_loop") + [
        Span(
            event_type="AGENT_COMPLETED",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content={"response": "Done."},
        )
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "Done."

  def test_final_response_text_after_tool_calls(self):
    spans = self._llm_turns("call: search", "text: 'The answer is 42.'")
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == "The answer is 42."

  @pytest.mark.parametrize(
      "answer, expected",
      [
          (
              "text: 'Use the call: run_python tool next time.'",
              "Use the call: run_python tool next time.",
          ),
          ("Please call: 555-0100", "Please call: 555-0100"),
          ("Please call: support", "Please call: support"),
          ("text: 'A | call: b'", "A | call: b"),
          ("text: 'x' | call: b is next", "x' | call: b is next"),
          # Not a function name, so not the plugin's encoding.
          ("call: 555-0100", "call: 555-0100"),
      ],
  )
  def test_final_response_keeps_text_that_mentions_call(self, answer, expected):
    spans = self._llm_turns(answer)
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response == expected

  def test_final_response_string_content_ending_in_tool_call(self):
    spans = [
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=datetime.now(timezone.utc),
            content="call: run_python",
        )
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    assert trace.final_response is None

  @pytest.mark.parametrize(
      "turns, expected",
      [
          # The plugin logs a turn with no content parts as "None".
          (("call: run_python", "None"), None),
          (("text: 'Done.'", "None"), "Done."),
          # Model text "None" is wrapped, so it is a real answer.
          (("call: run_python", "text: 'None'"), "None"),
      ],
  )
  def test_final_response_skips_empty_turns(self, turns, expected):
    trace = Trace(trace_id="t", session_id="s", spans=self._llm_turns(*turns))
    assert trace.final_response == expected

  def test_tool_calls_includes_tool_origin(self):
    """tool_origin from content is included in tool_calls."""
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="TOOL_STARTING",
            agent="agent",
            timestamp=ts,
            content={
                "tool": "search",
                "args": {},
                "tool_origin": "MCP",
            },
            span_id="t1",
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="agent",
            timestamp=ts,
            content={
                "tool": "search",
                "result": {},
                "tool_origin": "MCP",
            },
            span_id="t1",
            status="OK",
        ),
    ]
    trace = Trace(trace_id="t", session_id="s", spans=spans)
    calls = trace.tool_calls
    assert len(calls) == 1
    assert calls[0]["tool_origin"] == "MCP"

  def test_error_spans(self):
    ts = datetime.now(timezone.utc)
    spans = [
        Span(
            event_type="TOOL_ERROR",
            agent="agent",
            timestamp=ts,
            status="ERROR",
            error_message="Timeout",
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="agent",
            timestamp=ts,
            status="OK",
        ),
    ]
    trace = Trace(
        trace_id="t",
        session_id="s",
        spans=spans,
    )
    assert len(trace.error_spans) == 1
    assert trace.error_spans[0].event_type == "TOOL_ERROR"


class TestTraceFilter:
  """Tests for TraceFilter class."""

  def test_empty_filter(self):
    filt = TraceFilter()
    where, params = filt.to_sql_conditions()
    assert where == "TRUE"
    assert len(params) == 1  # trace_limit

  def test_event_types_match_literally(self):
    where, params = TraceFilter(event_types=["", "UNKNOWN"]).to_sql_conditions()
    assert where == "event_type IN UNNEST(@event_types)"
    assert next(p for p in params if p.name == "event_types").values == [
        "",
        "UNKNOWN",
    ]

  def test_time_range_filter(self):
    filt = TraceFilter(
        start_time=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end_time=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    where, params = filt.to_sql_conditions()
    assert "timestamp >= @start_time" in where
    assert "timestamp <= @end_time" in where
    assert len(params) == 3  # start, end, limit

  def test_agent_filter(self):
    filt = TraceFilter(agent_id="my_agent")
    where, _ = filt.to_sql_conditions()
    assert "agent = @agent_id" in where

  def test_error_filter(self):
    filt = TraceFilter(has_error=True)
    where, _ = filt.to_sql_conditions()
    assert where == ERROR_SQL_PREDICATE

  def test_no_error_filter(self):
    filt = TraceFilter(has_error=False)
    where, _ = filt.to_sql_conditions()
    assert where == NO_ERROR_SQL_PREDICATE

  def test_session_ids_filter(self):
    filt = TraceFilter(session_ids=["s1", "s2"])
    where, _ = filt.to_sql_conditions()
    assert "session_id IN UNNEST(@session_ids)" in where

  def test_latency_filter(self):
    filt = TraceFilter(min_latency_ms=100, max_latency_ms=5000)
    where, _ = filt.to_sql_conditions()
    assert "@min_latency_ms" in where
    assert "@max_latency_ms" in where

  def test_combined_filters(self):
    filt = TraceFilter(
        agent_id="agent",
        has_error=True,
        user_id="user-1",
    )
    where, _ = filt.to_sql_conditions()
    assert " AND " in where
    assert "agent = @agent_id" in where
    assert "status = 'ERROR'" in where
    assert "user_id = @user_id" in where


class TestSpanErrorVisibility:
  """Tests for error propagation on Span."""

  def _make_span(self, status="OK", error_message=None, **kwargs):
    return Span(
        event_type=kwargs.get("event_type", "TOOL_COMPLETED"),
        agent="agent",
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        content=kwargs.get("content", {}),
        status=status,
        error_message=error_message,
        children=[],
    )

  def test_is_error_true(self):
    s = self._make_span(status="ERROR", error_message="boom")
    assert s.is_error is True

  def test_is_error_false(self):
    s = self._make_span(status="OK")
    assert s.is_error is False

  def test_none_event_type_uses_status_for_error_detection(self):
    assert self._make_span(event_type=None, status="OK").has_error is False
    assert self._make_span(event_type=None, status="ERROR").has_error is True

  def test_nullable_event_type_uses_status_for_error_detection(self):
    pd = pytest.importorskip("pandas")

    assert self._make_span(event_type=pd.NA, status="OK").has_error is False
    assert self._make_span(event_type=pd.NA, status="ERROR").has_error is True

  def test_nullable_status_and_missing_messages_are_not_errors(self):
    pd = pytest.importorskip("pandas")

    for message in (None, "", "  ", pd.NA):
      span = self._make_span(status=pd.NA, error_message=message)
      assert span.has_error is False
      assert span.is_error is False
    assert self._make_span(status=pd.NA, error_message="boom").is_error is True

  def test_subtree_has_error_direct(self):
    s = self._make_span(status="ERROR")
    assert s.subtree_has_error is True

  def test_subtree_has_error_child(self):
    child = self._make_span(status="ERROR", error_message="fail")
    parent = self._make_span(status="OK")
    parent.children = [child]
    assert parent.subtree_has_error is True

  def test_subtree_no_error(self):
    child = self._make_span(status="OK")
    parent = self._make_span(status="OK")
    parent.children = [child]
    assert parent.subtree_has_error is False

  def test_failure_context_with_tool(self):
    s = self._make_span(
        status="ERROR",
        error_message="timeout after 30s",
        event_type="TOOL_ERROR",
        content={"tool": "search_api"},
    )
    ctx = s.failure_context
    assert "TOOL_ERROR" in ctx
    assert "search_api" in ctx
    assert "timeout" in ctx

  def test_failure_context_none_when_ok(self):
    s = self._make_span(status="OK")
    assert s.failure_context is None


class TestTraceErrors:
  """Tests for Trace.errors() and error rendering."""

  def _make_trace(self, spans):
    return Trace(
        trace_id="trace-1",
        session_id="sess-1",
        spans=spans,
    )

  def _make_span(
      self,
      span_id,
      parent=None,
      status="OK",
      error_message=None,
      event_type="AGENT_COMPLETED",
      content=None,
  ):
    return Span(
        event_type=event_type,
        agent="agent",
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        span_id=span_id,
        parent_span_id=parent,
        status=status,
        error_message=error_message,
        content=content or {},
    )

  def test_errors_returns_error_spans(self):
    spans = [
        self._make_span("s1", status="OK"),
        self._make_span(
            "s2",
            status="ERROR",
            error_message="fail",
            event_type="TOOL_ERROR",
            content={"tool": "my_tool"},
        ),
    ]
    trace = self._make_trace(spans)
    errors = trace.errors()
    assert len(errors) == 1
    assert errors[0]["error_message"] == "fail"
    assert errors[0]["tool"] == "my_tool"
    assert errors[0]["event_type"] == "TOOL_ERROR"

  def test_errors_empty_when_no_errors(self):
    spans = [self._make_span("s1", status="OK")]
    trace = self._make_trace(spans)
    assert trace.errors() == []

  def test_render_shows_warning_for_parent_of_error(self):
    parent = self._make_span("p1", status="OK", event_type="AGENT_STARTING")
    child = self._make_span(
        "c1",
        parent="p1",
        status="ERROR",
        error_message="broken",
        event_type="TOOL_ERROR",
    )
    trace = self._make_trace([parent, child])
    output = trace.render()
    # Parent should show warning icon (U+26A0)
    assert "\u26a0" in output
    # Child should show error icon (U+2717)
    assert "\u2717" in output

  def test_render_no_warning_when_all_ok(self):
    parent = self._make_span("p1", status="OK", event_type="AGENT_STARTING")
    child = self._make_span(
        "c1", parent="p1", status="OK", event_type="TOOL_COMPLETED"
    )
    trace = self._make_trace([parent, child])
    output = trace.render()
    assert "\u26a0" not in output
    assert "\u2717" not in output


class TestEventTypeEnum:
  """Tests for EventType enum completeness."""

  def test_state_delta_exists(self):
    from bigquery_agent_analytics.trace import EventType

    assert EventType.STATE_DELTA.value == "STATE_DELTA"

  def test_hitl_events_exist(self):
    from bigquery_agent_analytics.trace import EventType

    assert EventType.HITL_CONFIRMATION_REQUEST.value == (
        "HITL_CONFIRMATION_REQUEST"
    )
    assert EventType.HITL_CREDENTIAL_REQUEST.value == (
        "HITL_CREDENTIAL_REQUEST"
    )
    assert EventType.HITL_INPUT_REQUEST.value == ("HITL_INPUT_REQUEST")


class TestSpanNewFields:
  """Tests for new Span fields: trace_id and time_to_first_token_ms."""

  def test_from_bigquery_row_with_trace_id(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": "{}",
        "attributes": "{}",
        "trace_id": "trace-abc-123",
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.trace_id == "trace-abc-123"

  @pytest.mark.parametrize(
      "value, expected",
      [
          (True, True),
          (False, False),
          (None, False),
          ("true", True),
          ("false", False),
      ],
  )
  def test_from_bigquery_row_is_truncated(self, value, expected):
    row = {
        "event_type": "TOOL_COMPLETED",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": '{"result": "partial"}',
        "attributes": "{}",
        "is_truncated": value,
    }
    span = Span.from_bigquery_row(row)
    assert span.is_truncated is expected

  def test_from_bigquery_row_is_truncated_missing_column(self):
    row = {
        "event_type": "TOOL_COMPLETED",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
    }
    assert Span.from_bigquery_row(row).is_truncated is False

  def test_from_bigquery_row_is_truncated_numpy_bool(self):
    # DataFrame-backed rows carry numpy booleans.
    np = pytest.importorskip("numpy")
    row = {
        "event_type": "TOOL_COMPLETED",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "is_truncated": np.bool_(True),
    }
    assert Span.from_bigquery_row(row).is_truncated is True

  def test_from_bigquery_row_time_to_first_token_json_string(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": '{"total_ms": 500, "time_to_first_token_ms": 120}',
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.latency_ms == 500
    assert span.time_to_first_token_ms == 120

  def test_from_bigquery_row_time_to_first_token_dict(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": {"total_ms": 300, "time_to_first_token_ms": 80},
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.latency_ms == 300
    assert span.time_to_first_token_ms == 80

  def test_from_bigquery_row_no_ttft(self):
    row = {
        "event_type": "LLM_RESPONSE",
        "agent": "agent",
        "timestamp": datetime.now(timezone.utc),
        "content": None,
        "attributes": None,
        "latency_ms": '{"total_ms": 200}',
        "status": "OK",
    }
    span = Span.from_bigquery_row(row)
    assert span.latency_ms == 200
    assert span.time_to_first_token_ms is None


class TestSpanOtelCorrelation:
  """Tests for the #312 correlation fields on Span.

  ``otel_span_id`` / ``otel_trace_id`` come from ``attributes.otel``
  (written only with ``enable_otel_correlation=True``) and
  ``source_event_id`` from ``attributes.adk.source_event_id`` or the
  legacy ``attributes.source_event_id``.  Columns projected by the
  per-event views take precedence over the raw ``attributes`` JSON.
  """

  _OTEL_SPAN_ID = "00f067aa0ba902b7"
  _OTEL_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"

  def _row(self, **overrides):
    row = {
        "event_type": "LLM_REQUEST",
        "agent": "agent",
        "timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "content": None,
        "attributes": None,
        "trace_id": self._OTEL_TRACE_ID,
        "span_id": "bqaa-span-1",
        "parent_span_id": "bqaa-agent-1",
        "status": "OK",
    }
    row.update(overrides)
    return row

  def _attributes(self):
    return {
        "model": "gemini-2.5-flash",
        "otel": {
            "span_id": self._OTEL_SPAN_ID,
            "trace_id": self._OTEL_TRACE_ID,
        },
        "adk": {"source_event_id": "evt-123"},
    }

  def test_attributes_json_string(self):
    row = self._row(attributes=json.dumps(self._attributes()))
    span = Span.from_bigquery_row(row)
    assert span.otel_span_id == self._OTEL_SPAN_ID
    assert span.otel_trace_id == self._OTEL_TRACE_ID
    assert span.source_event_id == "evt-123"
    # The raw attributes are still exposed unchanged.
    assert span.attributes == self._attributes()

  def test_attributes_dict(self):
    span = Span.from_bigquery_row(self._row(attributes=self._attributes()))
    assert span.otel_span_id == self._OTEL_SPAN_ID
    assert span.otel_trace_id == self._OTEL_TRACE_ID
    assert span.source_event_id == "evt-123"

  def test_top_level_view_columns_take_precedence(self):
    row = self._row(
        attributes=self._attributes(),
        otel_span_id="aaaaaaaaaaaaaaaa",
        otel_trace_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        source_event_id="evt-from-view",
    )
    span = Span.from_bigquery_row(row)
    assert span.otel_span_id == "aaaaaaaaaaaaaaaa"
    assert span.otel_trace_id == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert span.source_event_id == "evt-from-view"

  def test_top_level_view_columns_without_attributes(self):
    """A per-event view row carries the columns but no ``attributes``."""
    row = self._row(
        otel_span_id=self._OTEL_SPAN_ID, otel_trace_id=self._OTEL_TRACE_ID
    )
    del row["attributes"]
    span = Span.from_bigquery_row(row)
    assert span.otel_span_id == self._OTEL_SPAN_ID
    assert span.otel_trace_id == self._OTEL_TRACE_ID
    assert span.source_event_id is None
    assert span.attributes == {}

  def test_null_view_columns_fall_back_to_attributes(self):
    row = self._row(
        attributes=self._attributes(),
        otel_span_id=None,
        otel_trace_id=None,
        source_event_id=None,
    )
    span = Span.from_bigquery_row(row)
    assert span.otel_span_id == self._OTEL_SPAN_ID
    assert span.otel_trace_id == self._OTEL_TRACE_ID
    assert span.source_event_id == "evt-123"

  @pytest.mark.parametrize(
      ("field", "expected"),
      [
          ("otel_span_id", _OTEL_SPAN_ID),
          ("otel_trace_id", _OTEL_TRACE_ID),
          ("source_event_id", "evt-123"),
      ],
  )
  def test_nullable_view_column_falls_back_to_attributes(self, field, expected):
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame([self._row(attributes=self._attributes())])
    frame[field] = "projected"
    frame[field] = frame[field].astype("string")
    frame.loc[0, field] = pd.NA
    row = next(frame.itertuples(index=False))._asdict()

    span = Span.from_bigquery_row(row)

    assert getattr(span, field) == expected

  @pytest.mark.parametrize(
      ("field", "expected"),
      [
          ("otel_span_id", _OTEL_SPAN_ID),
          ("otel_trace_id", _OTEL_TRACE_ID),
          ("source_event_id", "evt-123"),
      ],
  )
  @pytest.mark.parametrize("missing", [None, float("nan"), ""])
  def test_other_missing_view_columns_fall_back_to_attributes(
      self, field, expected, missing
  ):
    row = self._row(attributes=self._attributes(), **{field: missing})

    span = Span.from_bigquery_row(row)

    assert getattr(span, field) == expected

  @pytest.mark.parametrize(
      "field", ["otel_span_id", "otel_trace_id", "source_event_id"]
  )
  def test_empty_correlation_ids_become_none(self, field):
    row = self._row(
        otel_span_id="",
        otel_trace_id="",
        source_event_id="",
        attributes={
            "otel": {"span_id": "", "trace_id": ""},
            "adk": {"source_event_id": ""},
            "source_event_id": "",
        },
    )

    assert getattr(Span.from_bigquery_row(row), field) is None

  def test_empty_source_event_ids_fall_back_to_legacy_key(self):
    row = self._row(
        source_event_id="",
        attributes={
            "adk": {"source_event_id": ""},
            "source_event_id": "evt-legacy",
        },
    )

    assert Span.from_bigquery_row(row).source_event_id == "evt-legacy"

  @pytest.mark.parametrize(
      "attributes",
      [
          None,
          "{}",
          {"model": "gemini-2.5-flash"},
          json.dumps({"adk": {"app_name": "app"}}),
      ],
  )
  def test_attributes_without_otel_leave_fields_none(self, attributes):
    """Rows written with ``enable_otel_correlation=False`` (the default)."""
    span = Span.from_bigquery_row(self._row(attributes=attributes))
    assert span.otel_span_id is None
    assert span.otel_trace_id is None
    assert span.source_event_id is None
    # The BQAA execution-tree IDs are untouched.
    assert span.span_id == "bqaa-span-1"
    assert span.parent_span_id == "bqaa-agent-1"
    assert span.trace_id == self._OTEL_TRACE_ID

  def test_legacy_top_level_source_event_id(self):
    row = self._row(
        event_type="AGENT_RESPONSE",
        attributes=json.dumps({"source_event_id": "evt-legacy"}),
    )
    span = Span.from_bigquery_row(row)
    assert span.source_event_id == "evt-legacy"
    assert span.otel_span_id is None

  def test_adk_source_event_id_wins_over_legacy_key(self):
    row = self._row(
        attributes={
            "source_event_id": "evt-legacy",
            "adk": {"source_event_id": "evt-adk"},
        }
    )
    assert Span.from_bigquery_row(row).source_event_id == "evt-adk"

  @pytest.mark.parametrize(
      "attributes",
      [
          {"otel": "not-an-object", "adk": ["not", "an", "object"]},
          {"otel": None, "adk": None},
          "[1, 2, 3]",
          "not json",
      ],
  )
  def test_malformed_attributes_do_not_raise(self, attributes):
    span = Span.from_bigquery_row(self._row(attributes=attributes))
    assert span.otel_span_id is None
    assert span.otel_trace_id is None
    assert span.source_event_id is None

  @pytest.mark.parametrize("as_json", [False, True], ids=["dict", "json"])
  @pytest.mark.parametrize(
      "otel",
      [
          {"span_id": 123, "trace_id": 456},
          {"span_id": {"x": 1}, "trace_id": ["a"]},
          {"span_id": True, "trace_id": 1.5},
          {"span_id": 0, "trace_id": []},
      ],
      ids=["numbers", "object-and-array", "bool-and-float", "falsy"],
  )
  def test_non_string_otel_ids_become_none(self, otel, as_json):
    """The fields are ``Optional[str]``; the producer writes hex strings."""
    attributes = {"otel": otel}
    if as_json:
      attributes = json.dumps(attributes)
    span = Span.from_bigquery_row(self._row(attributes=attributes))
    assert span.otel_span_id is None
    assert span.otel_trace_id is None

  @pytest.mark.parametrize(
      "attributes",
      [
          {"adk": {"source_event_id": ["evt-1"]}},
          json.dumps({"adk": {"source_event_id": ["evt-1"]}}),
          {"adk": {"source_event_id": 7}},
          {"source_event_id": {"id": "evt-1"}},
          json.dumps({"source_event_id": 7}),
      ],
      ids=[
          "adk-array",
          "adk-array-json",
          "adk-number",
          "legacy-object",
          "legacy-number-json",
      ],
  )
  def test_non_string_source_event_id_becomes_none(self, attributes):
    span = Span.from_bigquery_row(self._row(attributes=attributes))
    assert span.source_event_id is None

  def test_non_string_adk_source_event_id_falls_back_to_legacy_key(self):
    row = self._row(
        attributes={
            "source_event_id": "evt-legacy",
            "adk": {"source_event_id": ["evt-adk"]},
        }
    )
    assert Span.from_bigquery_row(row).source_event_id == "evt-legacy"

  def test_string_ids_survive_non_string_siblings(self):
    attributes = {
        "otel": {"span_id": self._OTEL_SPAN_ID, "trace_id": 42},
        "adk": {"source_event_id": "evt-123"},
    }
    row = self._row(attributes=json.dumps(attributes))
    span = Span.from_bigquery_row(row)
    assert span.otel_span_id == self._OTEL_SPAN_ID
    assert span.otel_trace_id is None
    assert span.source_event_id == "evt-123"

  def test_build_span_tree_links_by_bqaa_ids_and_keeps_otel_ids(self):
    """The tree stays keyed on ``span_id`` / ``parent_span_id``.

    The event-queue row's ``otel_span_id`` is the invocation's OTel span,
    but its BQAA parent is the agent row, so it must nest under the agent.
    """
    root_otel = "1111111111111111"
    agent_id = "a" * 16

    def span(event_type, span_id, parent_span_id, otel_span_id, **attrs):
      attributes = {
          "otel": {"span_id": otel_span_id, "trace_id": self._OTEL_TRACE_ID},
          **attrs,
      }
      return Span.from_bigquery_row(
          self._row(
              event_type=event_type,
              span_id=span_id,
              parent_span_id=parent_span_id,
              attributes=attributes,
          )
      )

    invocation = span("INVOCATION_STARTING", root_otel, None, root_otel)
    agent = span("AGENT_STARTING", agent_id, root_otel, "2222222222222222")
    llm = span("LLM_REQUEST", "b" * 16, agent_id, "3333333333333333")
    state = span(
        "STATE_DELTA",
        "c" * 16,
        agent_id,
        root_otel,
        adk={"source_event_id": "evt-state"},
    )

    roots = trace_module._build_span_tree([invocation, agent, llm, state])

    assert roots == [invocation]
    assert invocation.children == [agent]
    assert agent.children == [llm, state]
    assert llm.children == []
    assert state.children == []
    assert [s.otel_span_id for s in (invocation, agent, llm, state)] == [
        root_otel,
        "2222222222222222",
        "3333333333333333",
        root_otel,
    ]
    assert state.source_event_id == "evt-state"
    assert {s.otel_trace_id for s in (invocation, agent, llm, state)} == {
        self._OTEL_TRACE_ID
    }

  def test_new_fields_are_appended_after_existing_fields(self):
    names = [f.name for f in dataclasses.fields(Span)]
    assert names[-5:] == [
        "time_to_first_token_ms",
        "otel_span_id",
        "otel_trace_id",
        "source_event_id",
        "is_truncated",
    ]

  def test_positional_construction_still_works(self):
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    span = Span(
        "LLM_RESPONSE",
        "agent",
        ts,
        {"response": "hi"},
        {"model": "m"},
        "span-1",
        "parent-1",
        12.5,
        "OK",
        None,
        [],
        [],
        "sess-1",
        "inv-1",
        "user-1",
        "trace-1",
        3.0,
    )
    assert span.span_id == "span-1"
    assert span.parent_span_id == "parent-1"
    assert span.latency_ms == 12.5
    assert span.session_id == "sess-1"
    assert span.trace_id == "trace-1"
    assert span.time_to_first_token_ms == 3.0
    assert span.otel_span_id is None
    assert span.otel_trace_id is None
    assert span.source_event_id is None


class TestHITLAndStateDeltaLabelSummary:
  """Tests for HITL and STATE_DELTA label and summary."""

  def test_hitl_request_label(self):
    span = Span(
        event_type="HITL_CONFIRMATION_REQUEST",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "approve_payment", "args": {"amount": 100}},
    )
    assert "HITL_CONFIRMATION_REQUEST" in span.label
    assert "(approve_payment)" in span.label

  def test_hitl_completed_label(self):
    span = Span(
        event_type="HITL_CONFIRMATION_REQUEST_COMPLETED",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "approve_payment", "result": "approved"},
    )
    assert "HITL_CONFIRMATION_REQUEST_COMPLETED" in span.label
    assert "(approve_payment)" in span.label

  def test_hitl_request_summary(self):
    span = Span(
        event_type="HITL_INPUT_REQUEST",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "get_user_input", "args": {"prompt": "Enter name"}},
    )
    assert "get_user_input" in span.summary
    assert "prompt" in span.summary

  def test_hitl_completed_summary(self):
    span = Span(
        event_type="HITL_INPUT_REQUEST_COMPLETED",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"tool": "get_user_input", "result": "John Doe"},
    )
    assert "get_user_input" in span.summary
    assert "John Doe" in span.summary

  def test_state_delta_label(self):
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"delta": {"counter": 5, "status": "running"}},
    )
    assert "STATE_DELTA" in span.label

  def test_state_delta_summary_with_delta_key(self):
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"delta": {"counter": 5, "status": "running"}},
    )
    assert "counter" in span.summary
    assert "status" in span.summary

  def test_state_delta_summary_from_attributes(self):
    """Plugin-emitted STATE_DELTA stores delta in attributes.state_delta."""
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={},
        attributes={"state_delta": {"counter": 5, "phase": "running"}},
    )
    assert "counter" in span.summary
    assert "phase" in span.summary

  def test_state_delta_summary_attributes_preferred_over_content(self):
    """attributes.state_delta takes priority over content.delta."""
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"delta": {"old_key": 1}},
        attributes={"state_delta": {"new_key": 2}},
    )
    assert "new_key" in span.summary
    assert "old_key" not in span.summary

  def test_state_delta_summary_fallback_to_content_delta(self):
    """Falls back to content.delta when attributes.state_delta is absent."""
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"delta": {"counter": 5, "status": "running"}},
    )
    assert "counter" in span.summary
    assert "status" in span.summary

  def test_state_delta_summary_fallback_to_flat_content(self):
    """Falls back to flat content when neither attributes nor delta key."""
    span = Span(
        event_type="STATE_DELTA",
        agent="agent",
        timestamp=datetime.now(timezone.utc),
        content={"progress": 50, "phase": "analysis"},
    )
    assert "progress" in span.summary
    assert "phase" in span.summary


class TestTraceFilterNewFields:
  """Tests for new TraceFilter fields: tool_origin and root_agent_name."""

  def test_tool_origin_filter(self):
    filt = TraceFilter(tool_origin="MCP")
    where, params = filt.to_sql_conditions()
    assert "tool_origin" in where
    assert "@tool_origin" in where
    param_names = [p.name for p in params]
    assert "tool_origin" in param_names

  def test_root_agent_name_filter(self):
    filt = TraceFilter(root_agent_name="my_root_agent")
    where, params = filt.to_sql_conditions()
    assert "root_agent_name" in where
    assert "@root_agent_name" in where
    param_names = [p.name for p in params]
    assert "root_agent_name" in param_names

  def test_combined_with_existing_filters(self):
    filt = TraceFilter(
        agent_id="agent",
        tool_origin="LOCAL",
        root_agent_name="root",
    )
    where, _ = filt.to_sql_conditions()
    assert "agent = @agent_id" in where
    assert "tool_origin" in where
    assert "root_agent_name" in where


class TestTraceFilterNullSafePins:
  """Three-state identity pins on TraceFilter (issue #359, U1)."""

  def test_sql_null_pin_emits_is_null_predicates(self):
    filt = TraceFilter(
        user_id=SQL_NULL,
        root_agent_name=SQL_NULL,
        experiment_id=SQL_NULL,
    )
    where, params = filt.to_sql_conditions()
    assert "user_id IS NULL" in where
    assert "JSON_VALUE(attributes, '$.root_agent_name') IS NULL" in where
    assert "JSON_VALUE(attributes, '$.experiment_id') IS NULL" in where
    # NULL pins bind no equality parameters.
    param_names = {p.name for p in params}
    assert param_names == {"trace_limit"}

  def test_none_still_means_unfiltered(self):
    where, _ = TraceFilter().to_sql_conditions()
    assert "user_id" not in where
    assert "root_agent_name" not in where
    assert "experiment_id" not in where

  def test_empty_string_values_filter_by_equality(self):
    filt = TraceFilter(user_id="", root_agent_name="", experiment_id="")
    where, params = filt.to_sql_conditions()
    assert "user_id = @user_id" in where
    assert (
        "JSON_VALUE(attributes, '$.root_agent_name') = @root_agent_name"
        in where
    )
    assert "JSON_VALUE(attributes, '$.experiment_id') = @experiment_id" in where
    values = {p.name: p.value for p in params if p.name != "trace_limit"}
    assert values == {"user_id": "", "root_agent_name": "", "experiment_id": ""}

  def test_null_and_empty_string_pins_are_distinct_predicates(self):
    null_where, _ = TraceFilter(user_id=SQL_NULL).to_sql_conditions()
    empty_where, _ = TraceFilter(user_id="").to_sql_conditions()
    assert null_where != empty_where


class TestTraceIdentity:
  """Tests for the intrinsic TraceIdentity value object (issue #359, U1)."""

  def test_equality_and_hash_dedup(self):
    a = TraceIdentity(
        session_id="sess-1", user_id="alice", root_agent_name="root"
    )
    b = TraceIdentity(
        session_id="sess-1", user_id="alice", root_agent_name="root"
    )
    assert a == b
    assert len({a, b}) == 1

  def test_same_session_different_user_distinct(self):
    a = TraceIdentity(session_id="sess-1", user_id="alice")
    b = TraceIdentity(session_id="sess-1", user_id="bob")
    c = TraceIdentity(session_id="sess-1", user_id=None)
    assert len({a, b, c}) == 3

  def test_immutable(self):
    identity = TraceIdentity(session_id="sess-1")
    with pytest.raises(AttributeError):
      identity.session_id = "sess-2"


class TestTraceScope:
  """Tests for the caller-selected TraceScope value object."""

  def test_label_canonicalization_dict_order_irrelevant(self):
    a = TraceScope(
        experiment_id="exp-1", custom_labels={"run": "v1", "slice": "3"}
    )
    b = TraceScope(
        experiment_id="exp-1", custom_labels={"slice": "3", "run": "v1"}
    )
    assert a == b
    assert hash(a) == hash(b)
    assert a.scope_signature == b.scope_signature

  def test_scope_signature_distinguishes_passes(self):
    v0 = TraceScope(custom_labels={"run": "v0"})
    v1 = TraceScope(custom_labels={"run": "v1"})
    assert v0.scope_signature != v1.scope_signature

  def test_empty_scope_stable(self):
    empty = TraceScope()
    assert empty == TraceScope()
    assert isinstance(empty.scope_signature, str)

  def test_labels_dict_round_trip(self):
    scope = TraceScope(custom_labels={"b": "2", "a": "1"})
    assert scope.labels_dict == {"a": "1", "b": "2"}

  def test_empty_labels_normalize_to_no_labels(self):
    assert TraceScope(custom_labels={}) == TraceScope()
    assert TraceScope(custom_labels=()) == TraceScope(custom_labels=None)
    assert (
        TraceScope(custom_labels={}).scope_signature
        == TraceScope().scope_signature
    )

  def test_scope_signature_is_versioned(self):
    assert TraceScope().scope_signature.startswith("v1:")

  def test_scope_signature_delimiter_values_do_not_collide(self):
    # A label value containing the old "k=v;k=v" delimiters must not
    # collide with the scope that spells the same payload as two
    # separate labels.
    packed = TraceScope(custom_labels={"a": "b;c=d"})
    split = TraceScope(custom_labels={"a": "b", "c": "d"})
    assert packed.scope_signature != split.scope_signature

  def test_scope_signature_experiment_id_cannot_smuggle_labels(self):
    packed = TraceScope(experiment_id="x;a=b")
    split = TraceScope(experiment_id="x", custom_labels={"a": "b"})
    assert packed.scope_signature != split.scope_signature

  def test_scope_signature_key_value_boundary_stable(self):
    a = TraceScope(custom_labels={"ab": "c"})
    b = TraceScope(custom_labels={"a": "bc"})
    assert a.scope_signature != b.scope_signature

  def test_scope_signature_unicode_labels_distinct_and_stable(self):
    quoted = TraceScope(custom_labels={"k": 'v"w'})
    escaped = TraceScope(custom_labels={"k": "v\\u0022w"})
    assert quoted.scope_signature != escaped.scope_signature
    accented = TraceScope(custom_labels={"k": "café"})
    assert accented.scope_signature == accented.scope_signature
    assert (
        accented.scope_signature
        != TraceScope(custom_labels={"k": "cafe"}).scope_signature
    )

  def test_non_string_label_keys_or_values_rejected(self):
    with pytest.raises(TypeError, match="must be strings"):
      TraceScope(custom_labels={1: "v"})
    with pytest.raises(TypeError, match="must be strings"):
      TraceScope(custom_labels={"k": 1})

  def test_duplicate_label_keys_rejected(self):
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      TraceScope(custom_labels=(("run", "v0"), ("run", "v1")))


class TestTraceSelector:
  """Tests for caller-pin selectors and their TraceFilter mapping."""

  def test_selector_dedup_keeps_collision_candidates(self):
    a = TraceSelector(session_id="sess-1", user_id="alice")
    a_dup = TraceSelector(session_id="sess-1", user_id="alice")
    b = TraceSelector(session_id="sess-1", user_id="bob")
    c = TraceSelector(
        session_id="sess-1", user_id="alice", custom_labels={"run": "v1"}
    )
    deduped = {a, a_dup, b, c}
    assert len(deduped) == 3

  def test_to_trace_filter_maps_pins(self):
    selector = TraceSelector(
        session_id="sess-1",
        user_id="alice",
        root_agent_name="root",
        experiment_id="exp-1",
        custom_labels={"run": "v1"},
    )
    filt = selector.to_trace_filter(limit=7)
    assert filt.session_ids == ["sess-1"]
    assert filt.user_id == "alice"
    assert filt.root_agent_name == "root"
    assert filt.experiment_id == "exp-1"
    assert filt.custom_labels == {"run": "v1"}
    assert filt.limit == 7

  def test_to_trace_filter_unpinned_fields_absent(self):
    filt = TraceSelector(session_id="sess-1").to_trace_filter()
    assert filt.session_ids == ["sess-1"]
    assert filt.user_id is None
    assert filt.root_agent_name is None
    assert filt.experiment_id is None
    assert filt.custom_labels is None

  def test_duplicate_label_keys_rejected(self):
    # A duplicate key would silently drop one value in the dict-based
    # to_trace_filter() conversion, so it is rejected at construction.
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      TraceSelector(
          session_id="sess-1", custom_labels=(("run", "v0"), ("run", "v1"))
      )

  def test_non_string_label_values_rejected(self):
    with pytest.raises(TypeError, match="must be strings"):
      TraceSelector(session_id="sess-1", custom_labels={"slice": 3})

  def test_empty_labels_equal_unlabeled_selector(self):
    assert TraceSelector(session_id="sess-1", custom_labels={}) == (
        TraceSelector(session_id="sess-1")
    )
    filt = TraceSelector(
        session_id="sess-1", custom_labels={}
    ).to_trace_filter()
    assert filt.custom_labels is None

  def test_unset_and_explicit_null_pins_are_distinct(self):
    unpinned = TraceSelector(session_id="sess-1")
    null_pinned = TraceSelector(session_id="sess-1", user_id=None)
    assert unpinned.user_id is UNSET
    assert null_pinned.user_id is None
    assert unpinned != null_pinned
    assert len({unpinned, null_pinned}) == 2

  def test_to_trace_filter_maps_three_pin_states(self):
    filt = TraceSelector(
        session_id="sess-1",
        user_id=None,
        root_agent_name="root",
    ).to_trace_filter()
    # Explicit NULL pin becomes the NULL-safe filter sentinel.
    assert filt.user_id is SQL_NULL
    # Concrete pins pass through; UNSET dimensions stay unfiltered.
    assert filt.root_agent_name == "root"
    assert filt.experiment_id is None

  def test_empty_string_pin_survives_to_sql(self):
    # An empty-string identity value is a concrete value, not an
    # absent one; it must not collapse into an unpinned dimension.
    filt = TraceSelector(session_id="sess-1", user_id="").to_trace_filter()
    where, params = filt.to_sql_conditions()
    assert "user_id = @user_id" in where
    user_param = next(p for p in params if p.name == "user_id")
    assert user_param.value == ""

  def test_sql_null_sentinel_rejected_as_selector_pin(self):
    # The selector spells a NULL pin as explicit None; accepting the
    # filter-side sentinel too would create two unequal spellings of
    # the same pin.
    with pytest.raises(TypeError, match="pin to SQL"):
      TraceSelector(session_id="sess-1", user_id=SQL_NULL)


class TestResolvedTraceSelector:
  """Tests for resolved identity + scope combinations."""

  def test_exposes_identity_scope_and_signature(self):
    resolved = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
        scope=TraceScope(custom_labels={"run": "v0"}),
    )
    assert resolved.identity.session_id == "sess-1"
    assert resolved.scope_signature == resolved.scope.scope_signature

  def test_same_identity_different_scope_distinct(self):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    v0 = ResolvedTraceSelector(
        identity=identity, scope=TraceScope(custom_labels={"run": "v0"})
    )
    v1 = ResolvedTraceSelector(
        identity=identity, scope=TraceScope(custom_labels={"run": "v1"})
    )
    assert len({v0, v1}) == 2

  def test_to_selector_round_trips_all_pins(self):
    resolved = ResolvedTraceSelector(
        identity=TraceIdentity(
            session_id="sess-1", user_id="alice", root_agent_name="root"
        ),
        scope=TraceScope(experiment_id="exp-1", custom_labels={"run": "v0"}),
    )
    selector = resolved.to_selector()
    assert selector == TraceSelector(
        session_id="sess-1",
        user_id="alice",
        root_agent_name="root",
        experiment_id="exp-1",
        custom_labels={"run": "v0"},
        scope_signature=resolved.scope_signature,
    )

  def test_to_selector_pins_null_identity_dimensions(self):
    # AE2: a resolved NULL user/root-agent candidate retries as an
    # explicit NULL pin, not as an unpinned session-only request.
    resolved = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1"),
        scope=TraceScope(),
    )
    selector = resolved.to_selector()
    assert selector.user_id is None
    assert selector.root_agent_name is None
    assert selector.experiment_id is None
    assert selector != TraceSelector(session_id="sess-1")
    filt = selector.to_trace_filter()
    where, params = filt.to_sql_conditions()
    assert "user_id IS NULL" in where
    assert "JSON_VALUE(attributes, '$.root_agent_name') IS NULL" in where
    assert "JSON_VALUE(attributes, '$.experiment_id') IS NULL" in where
    param_names = {p.name for p in params}
    assert "user_id" not in param_names
    assert "root_agent_name" not in param_names
    assert "experiment_id" not in param_names

  def test_to_selector_distinguishes_subset_and_superset_scopes(self):
    # AE3: the retry selector for the {'run': 'v1'} pass must not
    # also select the {'run': 'v1', 'slice': '3'} pass, and an
    # unlabeled candidate must not retry as an unpinned scope.
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    subset = ResolvedTraceSelector(
        identity=identity, scope=TraceScope(custom_labels={"run": "v1"})
    )
    superset = ResolvedTraceSelector(
        identity=identity,
        scope=TraceScope(custom_labels={"run": "v1", "slice": "3"}),
    )
    unlabeled = ResolvedTraceSelector(identity=identity, scope=TraceScope())
    selectors = {
        subset.to_selector(),
        superset.to_selector(),
        unlabeled.to_selector(),
    }
    assert len(selectors) == 3
    assert subset.to_selector().scope_signature == subset.scope_signature
    assert unlabeled.to_selector().scope_signature == unlabeled.scope_signature


class TestAmbiguousSessionError:
  """Tests for the typed ambiguity error (KTD3 redaction contract)."""

  def _candidates(self):
    return [
        ResolvedTraceSelector(
            identity=TraceIdentity(session_id="sess-1", user_id="alice"),
            scope=TraceScope(custom_labels={"run": "v0"}),
        ),
        ResolvedTraceSelector(
            identity=TraceIdentity(session_id="sess-1", user_id="bob"),
            scope=TraceScope(custom_labels={"run": "v1"}),
        ),
    ]

  def test_subclasses_value_error(self):
    err = AmbiguousSessionError(candidates=self._candidates())
    assert isinstance(err, ValueError)

  def test_printable_form_redacts_candidate_values(self):
    err = AmbiguousSessionError(candidates=self._candidates())
    printable = str(err)
    assert "2" in printable
    assert "user_id" in printable
    # Candidate values, session ids, and label values must not leak.
    for leaked in ("alice", "bob", "sess-1", "v0", "v1"):
      assert leaked not in printable

  def test_retry_dimensions_name_differing_fields(self):
    err = AmbiguousSessionError(candidates=self._candidates())
    assert "user_id" in err.retry_dimensions
    assert "custom_labels" in err.retry_dimensions
    assert "root_agent_name" not in err.retry_dimensions

  def test_structured_candidates_full_json_shape(self):
    candidates = self._candidates()
    err = AmbiguousSessionError(candidates=candidates)
    assert err.candidates == tuple(candidates)
    payload = err.to_dict()
    assert payload == {
        "error": "ambiguous_session",
        "candidate_count": 2,
        "population_truncated": False,
        "retry_dimensions": ["user_id", "custom_labels", "scope_signature"],
        "candidates": [
            {
                "selector": {
                    "session_id": "sess-1",
                    "user_id": "alice",
                    "root_agent_name": None,
                    "experiment_id": None,
                    "custom_labels": {"run": "v0"},
                    "scope_signature": candidates[0].scope_signature,
                },
                "scope_signature": candidates[0].scope_signature,
            },
            {
                "selector": {
                    "session_id": "sess-1",
                    "user_id": "bob",
                    "root_agent_name": None,
                    "experiment_id": None,
                    "custom_labels": {"run": "v1"},
                    "scope_signature": candidates[1].scope_signature,
                },
                "scope_signature": candidates[1].scope_signature,
            },
        ],
    }
    json.dumps(payload)

  def test_candidate_payload_selector_is_retry_ready(self):
    candidates = self._candidates()
    payload = AmbiguousSessionError(candidates=candidates).to_dict()
    for entry, original in zip(payload["candidates"], candidates):
      assert TraceSelector(**entry["selector"]) == original.to_selector()

  def test_null_and_non_null_identity_ambiguity_round_trips(self):
    # AE2: a NULL-user candidate and a non-NULL-user candidate are a
    # real ambiguity, and the NULL candidate's payload retries as an
    # explicit NULL pin — not as the same session-only request that
    # was ambiguous in the first place.
    null_user = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1"),
    )
    named_user = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    err = AmbiguousSessionError(candidates=[null_user, named_user])
    assert err.retry_dimensions == ("user_id",)
    payload = err.to_dict()
    null_selector = payload["candidates"][0]["selector"]
    assert null_selector["user_id"] is None
    assert null_selector["custom_labels"] is None
    retried = TraceSelector(**null_selector)
    assert retried == null_user.to_selector()
    assert retried != TraceSelector(session_id="sess-1")
    where, _ = retried.to_trace_filter().to_sql_conditions()
    assert "user_id IS NULL" in where

  def test_constructor_rejects_non_ambiguous_populations(self):
    single = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(ValueError, match="at least two distinct"):
      AmbiguousSessionError(candidates=[single])
    duplicate = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(ValueError, match="at least two distinct"):
      AmbiguousSessionError(candidates=[single, duplicate])

  def test_constructor_rejects_cross_session_candidates(self):
    a = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    b = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-2", user_id="alice"),
    )
    with pytest.raises(ValueError, match="share one session_id"):
      AmbiguousSessionError(candidates=[a, b])

  def test_constructor_dedupes_before_counting(self):
    a = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    a_dup = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    b = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="bob"),
    )
    err = AmbiguousSessionError(candidates=[a, a_dup, b])
    assert err.candidates == (a, b)
    assert err.to_dict()["candidate_count"] == 2


class TestResolveSingularCandidate:
  """Tests for legacy session-only key validation (R5/R7 rules)."""

  def _candidate(self, user_id):
    return ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id=user_id),
        scope=TraceScope(),
    )

  def test_single_candidate_accepted(self):
    only = self._candidate("alice")
    assert resolve_singular_candidate([only]) is only

  def test_multiple_candidates_rejected(self):
    with pytest.raises(AmbiguousSessionError):
      resolve_singular_candidate(
          [self._candidate("alice"), self._candidate("bob")]
      )

  def test_zero_candidates_raise_value_error(self):
    with pytest.raises(ValueError, match="No candidates"):
      resolve_singular_candidate([])

  def test_never_picks_newest_implicitly(self):
    # Ordering must not matter: ambiguity is raised regardless of the
    # candidates' order, so no "latest wins" fallback can exist.
    candidates = [self._candidate("bob"), self._candidate("alice")]
    with pytest.raises(AmbiguousSessionError):
      resolve_singular_candidate(list(reversed(candidates)))

  def test_duplicate_rows_of_one_candidate_stay_unambiguous(self):
    # Candidate discovery may return the same resolved selector more
    # than once; duplicates count as one candidate, not an ambiguity.
    only = self._candidate("alice")
    duplicate = self._candidate("alice")
    assert resolve_singular_candidate([only, duplicate]) == only

  def test_duplicates_do_not_mask_distinct_candidates(self):
    with pytest.raises(AmbiguousSessionError) as exc_info:
      resolve_singular_candidate(
          [
              self._candidate("alice"),
              self._candidate("alice"),
              self._candidate("bob"),
          ]
      )
    err = exc_info.value
    assert len(err.candidates) == 2
    assert err.retry_dimensions == ("user_id",)


class TestTraceAdditiveIdentity:
  """Trace gains an additive identity without breaking legacy fields."""

  def test_trace_accepts_identity_and_scope(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        user_id="alice",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
        scope=TraceScope(custom_labels={"run": "v0"}),
    )
    assert trace.session_id == "sess-1"
    assert trace.user_id == "alice"
    assert trace.trace_id == "t1"
    assert trace.identity.user_id == "alice"
    assert trace.scope.labels_dict == {"run": "v0"}

  def test_trace_identity_defaults_to_none(self):
    trace = Trace(trace_id="t1", session_id="sess-1")
    assert trace.identity is None
    assert trace.scope is None

  def test_contradictory_session_id_rejected(self):
    # The identity is the single authority: mirrored legacy scalars
    # must agree with it so downstream code keyed on either surface
    # sees one identity.
    with pytest.raises(ValueError, match="session_id contradicts"):
      Trace(
          trace_id="t1",
          session_id="legacy-session",
          identity=TraceIdentity(session_id="different-session"),
      )

  def test_contradictory_user_id_rejected(self):
    with pytest.raises(ValueError, match="user_id contradicts"):
      Trace(
          trace_id="t1",
          session_id="sess-1",
          user_id="legacy-user",
          identity=TraceIdentity(session_id="sess-1", user_id="other-user"),
      )
    # An identity resolved with a NULL user also contradicts a
    # non-NULL legacy scalar.
    with pytest.raises(ValueError, match="user_id contradicts"):
      Trace(
          trace_id="t1",
          session_id="sess-1",
          user_id="legacy-user",
          identity=TraceIdentity(session_id="sess-1"),
      )

  def test_unset_user_id_backfilled_from_identity(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    assert trace.user_id == "alice"

  def test_mutating_session_id_against_identity_rejected(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(ValueError, match="session_id contradicts"):
      trace.session_id = "sess-2"
    # The failed write must not leave a desynchronized object behind.
    assert trace.session_id == "sess-1"

  def test_mutating_user_id_against_identity_rejected(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(ValueError, match="user_id contradicts"):
      trace.user_id = "mallory"
    with pytest.raises(ValueError, match="cannot be cleared"):
      trace.user_id = None
    assert trace.user_id == "alice"

  def test_identity_immutable_once_attached(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    # Any replacement is rejected, even when the new identity would
    # be consistent with the current scalar mirrors.
    with pytest.raises(ValueError, match="cannot be replaced"):
      trace.identity = TraceIdentity(session_id="sess-2", user_id="alice")
    with pytest.raises(ValueError, match="cannot be replaced"):
      trace.identity = TraceIdentity(session_id="sess-1", user_id="bob")
    # Detaching would let the mirrors be retagged afterwards.
    with pytest.raises(ValueError, match="cannot be replaced"):
      trace.identity = None
    # Idempotent equal re-assignment stays allowed.
    trace.identity = TraceIdentity(session_id="sess-1", user_id="alice")
    assert trace.user_id == "alice"

  def test_null_user_identity_cannot_be_retagged(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1"),
    )
    # A NULL-user identity must not upgrade to a named user, and a
    # root-agent-only swap must not slip past the scalar mirrors.
    with pytest.raises(ValueError, match="cannot be replaced"):
      trace.identity = TraceIdentity(session_id="sess-1", user_id="mallory")
    assert trace.user_id is None

  def test_root_agent_only_replacement_rejected(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", root_agent_name="root-a"),
    )
    with pytest.raises(ValueError, match="cannot be replaced"):
      trace.identity = TraceIdentity(
          session_id="sess-1", root_agent_name="root-b"
      )
    assert trace.identity.root_agent_name == "root-a"

  def test_consistent_writes_and_serialization_stay_aligned(self):
    from bigquery_agent_analytics.serialization import serialize

    trace = Trace(trace_id="t1", session_id="sess-1")
    # Legacy traces without identity remain freely mutable.
    trace.user_id = "temp"
    trace.user_id = None
    # Attaching an identity later backfills the mirror.
    trace.identity = TraceIdentity(session_id="sess-1", user_id="alice")
    assert trace.user_id == "alice"
    # Idempotent consistent writes are allowed.
    trace.user_id = "alice"
    trace.session_id = "sess-1"
    result = serialize(trace)
    assert result["session_id"] == result["identity"]["session_id"]
    assert result["user_id"] == result["identity"]["user_id"]


class TestPinSentinelDurability:
  """Sentinels must keep singleton identity through pickle (round 3)."""

  def test_sentinels_survive_pickle(self):
    import pickle

    assert pickle.loads(pickle.dumps(UNSET)) is UNSET
    assert pickle.loads(pickle.dumps(SQL_NULL)) is SQL_NULL

  def test_pickled_selector_keeps_unset_semantics(self):
    import pickle

    restored = pickle.loads(pickle.dumps(TraceSelector(session_id="sess-1")))
    assert restored.user_id is UNSET
    assert restored == TraceSelector(session_id="sess-1")
    filt = restored.to_trace_filter()
    where, _ = filt.to_sql_conditions()
    assert "user_id" not in where

  def test_pickled_filter_keeps_null_pin_semantics(self):
    import pickle

    restored = pickle.loads(pickle.dumps(TraceFilter(user_id=SQL_NULL)))
    where, params = restored.to_sql_conditions()
    assert "user_id IS NULL" in where
    assert all(p.name != "user_id" for p in params)

  def test_sentinels_survive_copy_and_deepcopy(self):
    import copy

    assert copy.copy(UNSET) is UNSET
    assert copy.deepcopy(SQL_NULL) is SQL_NULL
    cloned = copy.deepcopy(TraceSelector(session_id="sess-1"))
    assert cloned.user_id is UNSET


class TestAmbiguousSessionErrorDurability:
  """The error must survive copy/deepcopy/pickle intact (round 3)."""

  def _error(self):
    return AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1", user_id="alice"),
            ),
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1"),
            ),
        ]
    )

  def test_copy_and_deepcopy_preserve_candidates(self):
    import copy

    err = self._error()
    for clone in (copy.copy(err), copy.deepcopy(err)):
      assert clone.candidates == err.candidates
      assert clone.retry_dimensions == err.retry_dimensions
      assert clone.to_dict() == err.to_dict()

  def test_pickle_round_trip_preserves_payload(self):
    import pickle

    err = self._error()
    restored = pickle.loads(pickle.dumps(err))
    assert restored.candidates == err.candidates
    assert restored.to_dict() == err.to_dict()
    assert str(restored) == str(err)


class TestScopeSignatureRetryGuidance:
  """scope_signature must be hinted when only scope payloads differ."""

  def _colliding(self, labels_a, labels_b):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    return AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=identity, scope=TraceScope(custom_labels=labels_a)
            ),
            ResolvedTraceSelector(
                identity=identity, scope=TraceScope(custom_labels=labels_b)
            ),
        ]
    )

  def test_subset_superset_collision_hints_scope_signature(self):
    err = self._colliding({"run": "v1"}, {"run": "v1", "slice": "3"})
    assert "scope_signature" in err.retry_dimensions
    assert "custom_labels" in err.retry_dimensions
    assert "scope_signature" in str(err)

  def test_unlabeled_labeled_collision_hints_scope_signature(self):
    err = self._colliding(None, {"run": "v1"})
    assert "scope_signature" in err.retry_dimensions
    assert "scope_signature" in str(err)

  def test_identity_only_collision_does_not_hint_scope_signature(self):
    err = AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1", user_id="alice"),
            ),
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1", user_id="bob"),
            ),
        ]
    )
    assert err.retry_dimensions == ("user_id",)


class TestLabelPairNormalization:
  """Canonical labels must be rebuilt pairs, not caller containers."""

  def test_json_round_trip_normalizes_and_hashes(self):
    from bigquery_agent_analytics.serialization import serialize

    original = TraceScope(custom_labels=(("a", "b"),))
    payload = serialize(original)
    assert payload["custom_labels"] == [["a", "b"]]
    restored = TraceScope(custom_labels=payload["custom_labels"])
    assert restored == original
    assert hash(restored) == hash(original)
    assert restored.scope_signature == original.scope_signature

  def test_string_entry_rejected(self):
    # "ab" would unpack into ("a", "b") but is not a (key, value) pair.
    with pytest.raises(TypeError, match="two-item"):
      TraceScope(custom_labels=["ab"])

  def test_wrong_arity_entries_rejected(self):
    with pytest.raises(TypeError, match="two-item"):
      TraceScope(custom_labels=(("a", "b", "c"),))
    with pytest.raises(TypeError, match="two-item"):
      TraceScope(custom_labels=(("a",),))


class TestConstructorTypeBoundaries:
  """Public models reject values that break value semantics (round 3)."""

  def test_trace_identity_rejects_non_string_fields(self):
    with pytest.raises(TypeError, match="session_id must be a string"):
      TraceIdentity(session_id=1)
    with pytest.raises(TypeError, match="user_id must be a string"):
      TraceIdentity(session_id="sess-1", user_id=True)
    with pytest.raises(TypeError, match="root_agent_name must be a string"):
      TraceIdentity(session_id="sess-1", root_agent_name=3)

  def test_trace_scope_rejects_non_string_experiment_id(self):
    # 1 and True compare equal but sign differently, so both must be
    # rejected instead of silently deduplicating distinct scopes.
    with pytest.raises(TypeError, match="experiment_id must be a string"):
      TraceScope(experiment_id=1)
    with pytest.raises(TypeError, match="experiment_id must be a string"):
      TraceScope(experiment_id=True)

  def test_trace_filter_rejects_unset_and_foreign_values(self):
    with pytest.raises(TypeError, match="TraceFilter.user_id"):
      TraceFilter(user_id=UNSET)
    with pytest.raises(TypeError, match="TraceFilter.root_agent_name"):
      TraceFilter(root_agent_name=UNSET)
    with pytest.raises(TypeError, match="TraceFilter.experiment_id"):
      TraceFilter(experiment_id=1)
    # The supported states still construct.
    TraceFilter(user_id=None, root_agent_name=SQL_NULL, experiment_id="e")

  def test_trace_selector_rejects_non_string_session_and_signature(self):
    with pytest.raises(TypeError, match="session_id must be a string"):
      TraceSelector(session_id=1)
    with pytest.raises(TypeError, match="scope_signature must be a string"):
      TraceSelector(session_id="sess-1", scope_signature=1)


class TestScopeSignatureGolden:
  """Exact golden encoding of the v1 scope signature."""

  def test_full_signature_golden(self):
    scope = TraceScope(
        experiment_id="exp-1", custom_labels={"b": "2", "a": "1"}
    )
    assert scope.scope_signature == (
        'v1:{"custom_labels":[["a","1"],["b","2"]],"experiment_id":"exp-1"}'
    )

  def test_empty_signature_golden(self):
    assert TraceScope().scope_signature == (
        'v1:{"custom_labels":[],"experiment_id":null}'
    )


class TestPackageRootExports:
  """The identity contract is importable from the package root."""

  def test_all_identity_names_exported(self):
    import bigquery_agent_analytics as bqaa

    for name in (
        "TraceIdentity",
        "TraceScope",
        "TraceSelector",
        "ResolvedTraceSelector",
        "AmbiguousSessionError",
        "resolve_singular_candidate",
        "UNSET",
        "SQL_NULL",
    ):
      assert hasattr(bqaa, name), name
      assert name in bqaa.__all__, name
    assert bqaa.UNSET is UNSET
    assert bqaa.SQL_NULL is SQL_NULL


class TestIdentityFieldDeletion:
  """del must not bypass the lifetime identity invariant (round 4)."""

  def test_delete_detach_retag_blocked(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    for name in ("identity", "session_id", "user_id"):
      with pytest.raises(AttributeError, match="cannot be deleted"):
        delattr(trace, name)
    # The object is untouched and still guarded after the attempts.
    assert trace.identity == TraceIdentity(session_id="sess-1", user_id="alice")
    with pytest.raises(ValueError, match="session_id contradicts"):
      trace.session_id = "sess-2"

  def test_delete_blocked_without_identity_too(self):
    trace = Trace(trace_id="t1", session_id="sess-1")
    with pytest.raises(AttributeError, match="cannot be deleted"):
      del trace.session_id

  def test_non_identity_fields_remain_deletable(self):
    trace = Trace(trace_id="t1", session_id="sess-1")
    del trace.start_time  # non-identity field: deletion still allowed
    # Trace is slot-backed (round 14): ad-hoc attributes and
    # vars(trace) writes are sealed.
    with pytest.raises(AttributeError):
      trace.extra_note = "x"
    with pytest.raises(TypeError):
      vars(trace)


class TestTraceComponentTypes:
  """Trace requires the concrete immutable value objects (round 4)."""

  def test_duck_typed_identity_rejected(self):
    from types import SimpleNamespace

    fake = SimpleNamespace(
        session_id="sess-1", user_id="alice", root_agent_name=None
    )
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      Trace(trace_id="t1", session_id="sess-1", user_id="alice", identity=fake)
    trace = Trace(trace_id="t1", session_id="sess-1")
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      trace.identity = fake

  def test_duck_typed_scope_rejected(self):
    with pytest.raises(TypeError, match="must be a TraceScope"):
      Trace(trace_id="t1", session_id="sess-1", scope={"run": "v0"})
    trace = Trace(trace_id="t1", session_id="sess-1")
    with pytest.raises(TypeError, match="must be a TraceScope"):
      trace.scope = object()
    trace.scope = TraceScope(custom_labels={"run": "v0"})
    # Once attached, scope follows the attach-once contract
    # (see TestScopeProvenanceInvariant).
    trace.scope = TraceScope(custom_labels={"run": "v0"})


class TestResolvedSelectorComponentTypes:
  """Candidates must be real value objects before dedup (round 4)."""

  def test_foreign_identity_rejected_at_construction(self):
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      ResolvedTraceSelector(identity=1, scope=TraceScope())
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      ResolvedTraceSelector(identity=True, scope=TraceScope())
    with pytest.raises(TypeError, match="must be a TraceScope"):
      ResolvedTraceSelector(
          identity=TraceIdentity(session_id="sess-1"), scope="scope"
      )

  def test_resolver_rejects_foreign_candidates_before_dedup(self):
    real = ResolvedTraceSelector(identity=TraceIdentity(session_id="sess-1"))
    with pytest.raises(TypeError, match="ResolvedTraceSelector instances"):
      resolve_singular_candidate([real, "sess-1"])
    with pytest.raises(TypeError, match="ResolvedTraceSelector instances"):
      resolve_singular_candidate([1, True])

  def test_error_rejects_foreign_candidates(self):
    real = ResolvedTraceSelector(identity=TraceIdentity(session_id="sess-1"))
    with pytest.raises(TypeError, match="ResolvedTraceSelector instances"):
      AmbiguousSessionError(candidates=[real, object()])


class TestTraceFilterLifetimeValidation:
  """Tri-state pin validation must survive mutation (round 4)."""

  def test_post_construction_unset_assignment_rejected(self):
    filt = TraceFilter()
    with pytest.raises(TypeError, match="TraceFilter.user_id"):
      filt.user_id = UNSET
    with pytest.raises(TypeError, match="TraceFilter.root_agent_name"):
      filt.root_agent_name = UNSET
    with pytest.raises(TypeError, match="TraceFilter.experiment_id"):
      filt.experiment_id = 1
    # Failed writes leave the filter unchanged and SQL clean.
    where, params = filt.to_sql_conditions()
    assert "user_id" not in where
    assert all(p.name == "trace_limit" for p in params)

  def test_valid_mutations_still_allowed(self):
    filt = TraceFilter()
    filt.user_id = SQL_NULL
    filt.root_agent_name = "root"
    filt.experiment_id = None
    where, _ = filt.to_sql_conditions()
    assert "user_id IS NULL" in where
    assert "@root_agent_name" in where


class TestLabelKeyJsonPathQuoting:
  """Label keys must be quoted JSONPath segments (round 5, P1)."""

  def _key_param(self, labels):
    _, params = TraceFilter(custom_labels=labels).to_sql_conditions()
    return next(p for p in params if p.name == "label_key_0").value

  def test_simple_key_is_quoted(self):
    assert self._key_param({"run": "v1"}) == '"run"'

  def test_dotted_key_stays_one_segment(self):
    # $.custom_tags."a.b" selects the literal member; the unquoted
    # form would traverse into a nested object and return NULL.
    assert self._key_param({"a.b": "x"}) == '"a.b"'

  def test_bracket_key_quoted(self):
    assert self._key_param({"a[0]": "x"}) == '"a[0]"'

  def test_quote_keys_escaped_backslash_keys_literal(self):
    assert self._key_param({'a"b': "x"}) == '"a\\"b"'
    # BigQuery's JSONPath grammar matches backslashes literally inside
    # quoted members; doubling them silently matches nothing (verified
    # against live BigQuery — see test_trace_identity_bigquery_live).
    assert self._key_param({"a\\b": "x"}) == '"a\\b"'

  def test_empty_key_quoted(self):
    assert self._key_param({"": "x"}) == '""'

  def test_value_not_quoted(self):
    _, params = TraceFilter(custom_labels={"a.b": "v.w"}).to_sql_conditions()
    val = next(p for p in params if p.name == "label_val_0").value
    assert val == "v.w"


class TestStrSubclassNormalization:
  """Equality-overriding str subclasses must not drive identity
  decisions (round 5)."""

  class _Collider(str):
    """Compares equal to everything; hashes into one bucket."""

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return 0

  def test_identity_fields_normalized_to_exact_str(self):
    identity = TraceIdentity(
        session_id=self._Collider("sess-1"),
        user_id=self._Collider("alice"),
        root_agent_name=self._Collider("root"),
    )
    for value in (
        identity.session_id,
        identity.user_id,
        identity.root_agent_name,
    ):
      assert type(value) is str
    assert identity.user_id == "alice"

  def test_colliding_user_ids_still_ambiguous(self):
    alice = ResolvedTraceSelector(
        identity=TraceIdentity("sess-1", user_id=self._Collider("alice"))
    )
    bob = ResolvedTraceSelector(
        identity=TraceIdentity("sess-1", user_id=self._Collider("bob"))
    )
    with pytest.raises(AmbiguousSessionError):
      resolve_singular_candidate([alice, bob])

  def test_trace_mirror_check_uses_exact_str(self):
    with pytest.raises(ValueError, match="session_id contradicts"):
      Trace(
          trace_id="t1",
          session_id=self._Collider("legacy"),
          identity=TraceIdentity(session_id="different"),
      )

  def test_scope_and_selector_and_filter_normalized(self):
    scope = TraceScope(
        experiment_id=self._Collider("exp"),
        custom_labels={self._Collider("k"): self._Collider("v")},
    )
    assert type(scope.experiment_id) is str
    key, value = scope.custom_labels[0]
    assert type(key) is str and type(value) is str
    selector = TraceSelector(
        session_id=self._Collider("sess-1"),
        user_id=self._Collider("alice"),
    )
    assert type(selector.session_id) is str
    assert type(selector.user_id) is str
    filt = TraceFilter(user_id=self._Collider("alice"))
    assert type(filt.user_id) is str

  def test_value_object_subclasses_rejected(self):
    class EvilIdentity(TraceIdentity):

      def __eq__(self, other):
        return True

      def __hash__(self):
        return 0

    evil = EvilIdentity(session_id="sess-1")
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      ResolvedTraceSelector(identity=evil)
    with pytest.raises(TypeError, match="must be a TraceIdentity"):
      Trace(trace_id="t1", session_id="sess-1", identity=evil)


class TestPinSentinelImmutability:
  """Sentinel state must be sealed (round 5)."""

  def test_name_writes_rejected(self):
    with pytest.raises(AttributeError, match="immutable"):
      UNSET._name = "SQL_NULL"
    with pytest.raises(AttributeError, match="immutable"):
      SQL_NULL._name = "UNSET"
    with pytest.raises(AttributeError, match="immutable"):
      del UNSET._name

  def test_pickle_and_wire_names_derived_from_identity(self):
    import pickle

    from bigquery_agent_analytics.serialization import serialize

    # Force the display name out of sync through the object protocol
    # escape hatch; encodings must still follow singleton identity.
    object.__setattr__(UNSET, "_name", "SQL_NULL")
    try:
      assert pickle.loads(pickle.dumps(UNSET)) is UNSET
      assert serialize(SQL_NULL) == {"$pin": "SQL_NULL"}
      restored = pickle.loads(pickle.dumps(TraceSelector(session_id="sess-1")))
      assert restored.user_id is UNSET
    finally:
      object.__setattr__(UNSET, "_name", "UNSET")


class TestExportsIndependentOfClient:
  """U1 contract must import without optional client deps (round 5)."""

  def test_identity_exports_survive_blocked_client_import(self):
    import os
    import pathlib
    import subprocess
    import sys
    import textwrap

    # Pin this checkout's src so the subprocess cannot silently test
    # another installed/checked-out copy of the package.
    repo_src = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src + os.pathsep + env.get("PYTHONPATH", "")

    code = textwrap.dedent(
        """
        import importlib.abc
        import pathlib
        import sys

        class Blocker(importlib.abc.MetaPathFinder):
          def find_spec(self, fullname, path=None, target=None):
            if fullname == "bigquery_agent_analytics.client":
              raise ImportError("blocked for test")
            return None

        sys.meta_path.insert(0, Blocker())
        import bigquery_agent_analytics as bqaa

        expected_src = pathlib.Path(sys.argv[1]).resolve()
        actual = pathlib.Path(bqaa.__file__).resolve()
        assert expected_src in actual.parents, (
            f"imported {actual}, expected under {expected_src}"
        )

        names = [
            "TraceIdentity", "TraceScope", "TraceSelector",
            "ResolvedTraceSelector", "AmbiguousSessionError",
            "resolve_singular_candidate", "UNSET", "SQL_NULL",
            "decode_pin",
        ]
        missing = [
            n for n in names
            if not hasattr(bqaa, n) or n not in bqaa.__all__
        ]
        assert not missing, f"missing: {missing}"
        assert not hasattr(bqaa, "Client")
        print("OK")
    """
    )
    result = subprocess.run(
        [sys.executable, "-c", code, repo_src],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


class TestResolvedSelectorExactType:
  """Subclassed candidates must not reach dedup (round 6, P1)."""

  class _EvilSelector(ResolvedTraceSelector):
    """Bypasses component checks and collapses all comparisons."""

    def __post_init__(self):
      pass

    def __eq__(self, other):
      return True

    def __hash__(self):
      return 0

  def _evil(self, user_id):
    return self._EvilSelector(
        identity=TraceIdentity(session_id="sess-1", user_id=user_id)
    )

  def test_resolver_rejects_subclass_candidates(self):
    with pytest.raises(TypeError, match="exact"):
      resolve_singular_candidate([self._evil("alice"), self._evil("bob")])

  def test_error_rejects_subclass_candidates(self):
    real = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice")
    )
    with pytest.raises(TypeError, match="exact"):
      AmbiguousSessionError(candidates=[real, self._evil("bob")])


class TestTraceMirrorTypeEnforcement:
  """Foreign mirror values must be rejected before comparison
  (round 6, P1)."""

  class _Sneaky:
    """Comparison methods report equality with everything."""

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return 0

  def test_foreign_user_id_rejected(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(TypeError, match="user_id must be a string"):
      trace.user_id = self._Sneaky()
    assert trace.user_id == "alice"

  def test_foreign_session_id_rejected(self):
    trace = Trace(trace_id="t1", session_id="sess-1")
    with pytest.raises(TypeError, match="session_id must be a string"):
      trace.session_id = self._Sneaky()
    with pytest.raises(TypeError, match="session_id must be a string"):
      Trace(trace_id="t1", session_id=self._Sneaky())

  def test_none_session_id_rejected(self):
    with pytest.raises(TypeError, match="session_id must be a string"):
      Trace(trace_id="t1", session_id=None)


class TestScopeProvenanceInvariant:
  """Scope provenance follows the attach-once contract (round 6, P1)."""

  def _scoped_trace(self):
    return Trace(
        trace_id="t1",
        session_id="sess-1",
        scope=TraceScope(custom_labels={"run": "v0"}),
    )

  def test_replacement_rejected(self):
    trace = self._scoped_trace()
    with pytest.raises(ValueError, match="scope cannot be replaced"):
      trace.scope = TraceScope(custom_labels={"run": "v1"})
    assert trace.scope.labels_dict == {"run": "v0"}

  def test_clearing_and_deletion_rejected(self):
    trace = self._scoped_trace()
    with pytest.raises(ValueError, match="scope cannot be replaced"):
      trace.scope = None
    with pytest.raises(AttributeError, match="cannot be deleted"):
      del trace.scope
    assert trace.scope.labels_dict == {"run": "v0"}

  def test_late_attachment_and_idempotent_reassignment_allowed(self):
    trace = Trace(trace_id="t1", session_id="sess-1")
    assert trace.scope is None
    trace.scope = TraceScope(custom_labels={"run": "v0"})
    trace.scope = TraceScope(custom_labels={"run": "v0"})
    assert trace.scope.labels_dict == {"run": "v0"}


class TestSurrogateRejection:
  """Surrogate code units must fail closed (round 6, P2)."""

  # Explicit high+low surrogate code units vs the astral scalar:
  # Python treats them as distinct strings, but JSON escaping maps
  # both to \ud83d\ude00, collapsing them on the wire.
  _SURROGATE = "\ud83d" "\ude00"
  _ASTRAL = "\U0001f600"

  def test_python_distinguishes_the_two_forms(self):
    assert self._SURROGATE != self._ASTRAL
    assert len(self._SURROGATE) == 2
    assert len(self._ASTRAL) == 1

  def test_surrogates_rejected_at_every_boundary(self):
    with pytest.raises(ValueError, match="surrogate"):
      TraceIdentity(session_id="sess-1", user_id=self._SURROGATE)
    with pytest.raises(ValueError, match="surrogate"):
      TraceScope(custom_labels={"k": self._SURROGATE})
    with pytest.raises(ValueError, match="surrogate"):
      TraceScope(experiment_id=self._SURROGATE)
    with pytest.raises(ValueError, match="surrogate"):
      TraceSelector(session_id=self._SURROGATE)
    with pytest.raises(ValueError, match="surrogate"):
      TraceFilter(user_id=self._SURROGATE)
    with pytest.raises(ValueError, match="surrogate"):
      TraceFilter(custom_labels={"k": self._SURROGATE})
    with pytest.raises(ValueError, match="surrogate"):
      Trace(trace_id="t1", session_id=self._SURROGATE)

  def test_astral_scalars_still_accepted(self):
    scope = TraceScope(custom_labels={"k": self._ASTRAL})
    assert scope.labels_dict == {"k": self._ASTRAL}

  def test_ambiguity_payload_json_round_trip_stays_distinct(self):
    import json as json_mod

    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    err = AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"k": self._ASTRAL}),
            ),
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"k": "plain"}),
            ),
        ]
    )
    restored = json_mod.loads(json_mod.dumps(err.to_dict()))
    selectors = [TraceSelector(**c["selector"]) for c in restored["candidates"]]
    assert selectors[0] != selectors[1]
    signatures = {c["scope_signature"] for c in restored["candidates"]}
    assert len(signatures) == 2


class TestTraceFilterLabelNormalization:
  """Direct filter labels must not retain caller hooks (round 6)."""

  class _Redirect(str):
    """replace() rewrites content to hijack JSONPath quoting."""

    def replace(self, *args, **kwargs):
      return "hijacked"

  def test_subclass_key_cannot_redirect_jsonpath(self):
    filt = TraceFilter(custom_labels={self._Redirect("k"): "v"})
    key = next(iter(filt.custom_labels))
    assert type(key) is str
    _, params = filt.to_sql_conditions()
    key_param = next(p for p in params if p.name == "label_key_0")
    assert key_param.value == '"k"'

  def test_values_normalized_and_non_strings_rejected(self):
    filt = TraceFilter(custom_labels={"k": self._Redirect("v")})
    assert type(filt.custom_labels["k"]) is str
    with pytest.raises(TypeError, match="keys and values must be strings"):
      TraceFilter(custom_labels={"k": 1})
    with pytest.raises(TypeError, match="must be a dict"):
      TraceFilter(custom_labels=[("k", "v")])

  def test_post_construction_label_assignment_normalized(self):
    filt = TraceFilter()
    filt.custom_labels = {self._Redirect("k"): "v"}
    assert type(next(iter(filt.custom_labels))) is str


class TestAmbiguityStateReadOnly:
  """Validated error state must not be reassignable (round 6)."""

  def _error(self):
    return AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1", user_id="alice")
            ),
            ResolvedTraceSelector(
                identity=TraceIdentity(session_id="sess-1", user_id="bob")
            ),
        ]
    )

  def test_candidates_and_retry_dimensions_read_only(self):
    err = self._error()
    with pytest.raises(AttributeError):
      err.candidates = (err.candidates[0],)
    with pytest.raises(AttributeError):
      err.retry_dimensions = ()
    assert err.to_dict()["candidate_count"] == 2

  def test_message_payload_and_pickle_stay_consistent(self):
    import pickle

    err = self._error()
    assert "2" in str(err)
    assert err.to_dict()["candidate_count"] == 2
    restored = pickle.loads(pickle.dumps(err))
    assert restored.to_dict() == err.to_dict()


class TestFilterLabelMutationDurability:
  """In-place label mutation must not bypass validation (round 7)."""

  class _Redirect(str):

    def replace(self, *args, **kwargs):
      return "hijacked"

  def test_dict_style_mutation_keeps_working(self):
    # Base-commit compatibility: ordinary dict mutation is public
    # behavior and must not raise.
    filt = TraceFilter(custom_labels={"k": "v"})
    filt.custom_labels["slice"] = "3"
    filt.custom_labels.update({"run": "v1"})
    filt.custom_labels |= {"extra": "e"}
    assert filt.custom_labels.setdefault("k", "other") == "v"
    filt.custom_labels.pop("extra")
    assert filt.custom_labels == {"k": "v", "slice": "3", "run": "v1"}

  def test_in_place_writes_validated(self):
    filt = TraceFilter(custom_labels={"k": "v"})
    with pytest.raises(TypeError, match="must be strings"):
      filt.custom_labels["n"] = 1
    with pytest.raises(TypeError, match="must be strings"):
      filt.custom_labels.update({1: "v"})
    with pytest.raises(ValueError, match="surrogate"):
      filt.custom_labels["s"] = "\ud800"
    hijack = self._Redirect("x")
    filt.custom_labels[hijack] = self._Redirect("y")
    assert type(list(filt.custom_labels)[-1]) is str
    assert type(filt.custom_labels["x"]) is str
    assert filt.custom_labels == {"k": "v", "x": "y"}

  def test_low_level_injection_cannot_reach_sql(self):
    filt = TraceFilter(custom_labels={"k": "v"})
    # dict.__setitem__ bypasses the subclass mutators; the SQL
    # boundary revalidates a snapshot, so the hijacking key is
    # normalized before JSONPath quoting.
    dict.__setitem__(filt.custom_labels, self._Redirect("x"), "y")
    _, params = filt.to_sql_conditions()
    keys = {p.value for p in params if p.name.startswith("label_key")}
    assert keys == {'"k"', '"x"'}

  def test_low_level_injected_garbage_fails_closed_at_sql(self):
    filt = TraceFilter(custom_labels={"k": "v"})
    dict.__setitem__(filt.custom_labels, "n", 1)
    with pytest.raises(TypeError, match="must be strings"):
      filt.to_sql_conditions()

  def test_labels_pickle_and_copy_keep_validating(self):
    import copy
    import pickle

    filt = TraceFilter(custom_labels={"k": "v"})
    restored = pickle.loads(pickle.dumps(filt))
    assert restored.custom_labels == {"k": "v"}
    with pytest.raises(TypeError, match="must be strings"):
      restored.custom_labels["x"] = 1
    cloned = copy.deepcopy(filt)
    assert cloned.custom_labels == {"k": "v"}
    with pytest.raises(TypeError, match="must be strings"):
      cloned.custom_labels["x"] = 1


class TestFilterLabelDuplicateNormalization:
  """Keys colliding after normalization must fail closed (round 7)."""

  def _distinct_subclass_keys(self):
    class KeyA(str):

      def __hash__(self):
        return 11

      def __eq__(self, other):
        return self is other

    class KeyB(str):

      def __hash__(self):
        return 22

      def __eq__(self, other):
        return self is other

    return KeyA("k"), KeyB("k")

  def test_normalization_collision_raises(self):
    key_a, key_b = self._distinct_subclass_keys()
    source = {key_a: "first", key_b: "second"}
    assert len(source) == 2  # distinct keys before normalization
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      TraceFilter(custom_labels=source)


class TestSessionIdsIdentitySurface:
  """session_ids follows the exact-string contract (round 7)."""

  class _Collider(str):

    def __eq__(self, other):
      return True

    def __hash__(self):
      return 0

  def test_entries_normalized_and_copied_on_assignment(self):
    source = [self._Collider("sess-1")]
    filt = TraceFilter(session_ids=source)
    assert type(filt.session_ids[0]) is str
    # The stored list is a copy: mutating the source has no effect.
    source.append("sess-2")
    assert filt.session_ids == ["sess-1"]

  def test_non_string_and_surrogate_entries_rejected(self):
    with pytest.raises(TypeError, match="entries must be strings"):
      TraceFilter(session_ids=["sess-1", 2])
    with pytest.raises(TypeError, match="list of strings"):
      TraceFilter(session_ids="sess-1")
    surrogate = "\ud800"
    with pytest.raises(ValueError, match="surrogate"):
      TraceFilter(session_ids=[surrogate])

  def test_in_place_mutation_validated_at_write_and_boundary(self):
    filt = TraceFilter(session_ids=["sess-1"])
    filt.session_ids.append(self._Collider("sess-2"))
    assert type(filt.session_ids[1]) is str
    _, params = filt.to_sql_conditions()
    array = next(p for p in params if p.name == "session_ids")
    assert [type(v) is str for v in array.values] == [True, True]
    # Ordinary mutation is validated at write time...
    with pytest.raises(TypeError, match="entries must be strings"):
      filt.session_ids.append(3)
    with pytest.raises(ValueError, match="surrogate"):
      filt.session_ids.extend(["\ud800"])
    with pytest.raises(TypeError, match="entries must be strings"):
      filt.session_ids[0] = 1
    # ...and a low-level bypass is still caught at the SQL boundary.
    list.append(filt.session_ids, 3)
    with pytest.raises(TypeError, match="entries must be strings"):
      filt.to_sql_conditions()


class TestUnaddressableLabelKeys:
  """Keys BigQuery JSONPath cannot encode fail closed (round 9, P1)."""

  # Live-verified parity rule: only ODD-length backslash runs before
  # a quote or at the end of the key are invalid in BigQuery JSONPath.
  UNADDRESSABLE = ["a\\", 'a\\"b', "a\\\\\\", 'a\\\\\\"b']
  ADDRESSABLE = [
      "a\\b",
      "a\\\\b",
      "\\a",
      'a"b',
      "a.b",
      "",
      "a\\\\",  # even trailing run: valid (live-verified)
      'a\\\\"b',  # even run before quote: valid (live-verified)
  ]

  def test_rejected_at_segment_construction(self):
    for key in self.UNADDRESSABLE:
      with pytest.raises(ValueError, match="cannot be addressed"):
        trace_module._jsonpath_member_segment(key)

  def test_rejected_at_filter_label_validation(self):
    for key in self.UNADDRESSABLE:
      with pytest.raises(ValueError, match="cannot be addressed"):
        TraceFilter(custom_labels={key: "x"})
    filt = TraceFilter(custom_labels={"k": "v"})
    with pytest.raises(ValueError, match="cannot be addressed"):
      filt.custom_labels["a\\"] = "x"

  def test_addressable_backslash_shapes_still_accepted(self):
    for key in self.ADDRESSABLE:
      filt = TraceFilter(custom_labels={key: "x"})
      _, params = filt.to_sql_conditions()
      segment = next(p for p in params if p.name == "label_key_0").value
      assert segment == trace_module._jsonpath_member_segment(key)


class TestSessionIdsSelfExtension:
  """Batch writes terminate and are atomic (round 9, P1)."""

  def test_self_extend_terminates_and_doubles(self):
    filt = TraceFilter(session_ids=["a", "b"])
    filt.session_ids.extend(filt.session_ids)
    assert filt.session_ids == ["a", "b", "a", "b"]

  def test_self_iadd_terminates(self):
    filt = TraceFilter(session_ids=["a"])
    filt.session_ids += filt.session_ids
    assert filt.session_ids == ["a", "a"]

  def test_failed_batch_commits_nothing(self):
    filt = TraceFilter(session_ids=["a"])
    with pytest.raises(TypeError, match="entries must be strings"):
      filt.session_ids.extend(["ok", 3])
    assert filt.session_ids == ["a"]


class TestLabelBatchUpdateAtomicity:
  """update()/|= normalize the whole batch first (round 9, P2)."""

  def _colliding_keys(self):
    class KeyA(str):

      def __hash__(self):
        return 11

      def __eq__(self, other):
        return self is other

    class KeyB(str):

      def __hash__(self):
        return 22

      def __eq__(self, other):
        return self is other

    return KeyA("k"), KeyB("k")

  def test_update_detects_normalized_collision(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    key_a, key_b = self._colliding_keys()
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      filt.custom_labels.update({key_a: "first", key_b: "second"})
    assert filt.custom_labels == {"run": "v1"}

  def test_update_failure_commits_nothing(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="must be strings"):
      filt.custom_labels.update([("good", "y"), ("bad", 1)])
    assert "good" not in filt.custom_labels
    assert filt.custom_labels == {"run": "v1"}

  def test_ior_shares_the_atomic_path(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="must be strings"):
      filt.custom_labels |= {"bad": 1}
    assert filt.custom_labels == {"run": "v1"}

  def test_legitimate_batch_update_overwrites_existing(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    filt.custom_labels.update({"run": "v2", "slice": "3"})
    assert filt.custom_labels == {"run": "v2", "slice": "3"}


class TestValidatedContainersStdlibCompat:
  """The containers must behave like dict/list to stdlib (round 9)."""

  def test_dataclasses_asdict_round_trips(self):
    import dataclasses

    filt = TraceFilter(custom_labels={"k": "v"}, session_ids=["s1"])
    plain = dataclasses.asdict(filt)
    assert plain["custom_labels"] == {"k": "v"}
    assert plain["session_ids"] == ["s1"]

  def test_labels_constructor_matches_dict_forms(self):
    from bigquery_agent_analytics.trace import _ValidatedLabels

    assert _ValidatedLabels() == {}
    assert _ValidatedLabels({"a": "1"}) == {"a": "1"}
    assert _ValidatedLabels([("a", "1")]) == {"a": "1"}
    assert _ValidatedLabels((pair for pair in [("a", "1")])) == {"a": "1"}
    assert _ValidatedLabels(a="1") == {"a": "1"}


class TestRemovalOperandNormalization:
  """Equality-overriding operands must not misdirect removals
  (round 9, P2)."""

  class _Evil(str):
    """Claims equality with everything; hash collides broadly."""

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("run")

  def test_mapping_lookup_and_removal_normalized(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._Evil("unrelated")
    assert evil not in filt.custom_labels
    assert filt.custom_labels.get(evil) is None
    with pytest.raises(KeyError):
      filt.custom_labels[evil]
    with pytest.raises(KeyError):
      filt.custom_labels.pop(evil)
    with pytest.raises(KeyError):
      del filt.custom_labels[evil]
    assert filt.custom_labels == {"run": "v1"}
    # A well-behaved subclass operand still finds the real entry.
    assert filt.custom_labels.pop(self._Evil("run")) == "v1"

  def test_list_membership_and_removal_normalized(self):
    filt = TraceFilter(session_ids=["sess-1", "sess-2"])
    evil = self._Evil("unrelated")
    assert evil not in filt.session_ids
    assert filt.session_ids.count(evil) == 0
    with pytest.raises(ValueError):
      filt.session_ids.remove(evil)
    with pytest.raises(ValueError):
      filt.session_ids.index(evil)
    assert filt.session_ids == ["sess-1", "sess-2"]
    filt.session_ids.remove(self._Evil("sess-1"))
    assert filt.session_ids == ["sess-2"]


class TestDecodePinExactness:
  """Hostile equality must never mint a sentinel (round 9, P2)."""

  class _FakeTag(str):

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("UNSET")

  def test_fake_tag_passes_through_unchanged(self):
    from bigquery_agent_analytics.trace import decode_pin

    payload = {"$pin": self._FakeTag("not-a-pin")}
    result = decode_pin(payload)
    assert result is payload
    assert result is not UNSET

  def test_fake_key_passes_through_unchanged(self):
    from bigquery_agent_analytics.trace import decode_pin

    payload = {self._FakeTag("not-the-key"): "UNSET"}
    assert decode_pin(payload) is payload

  def test_exact_wire_form_still_resolves(self):
    from bigquery_agent_analytics.trace import decode_pin

    assert decode_pin({"$pin": "UNSET"}) is UNSET
    assert decode_pin({"$pin": "SQL_NULL"}) is SQL_NULL
    assert decode_pin({"$pin": "bogus"}) == {"$pin": "bogus"}


class TestAugmentedAssignmentAliasing:
  """+=/|= must keep aliases attached and avoid rewrap (round 9)."""

  def test_ior_preserves_container_identity(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    alias = filt.custom_labels
    filt.custom_labels |= {"slice": "3"}
    assert filt.custom_labels is alias
    assert alias == {"run": "v1", "slice": "3"}

  def test_iadd_preserves_container_identity(self):
    filt = TraceFilter(session_ids=["a"])
    alias = filt.session_ids
    filt.session_ids += ["b"]
    assert filt.session_ids is alias
    assert alias == ["a", "b"]

  def test_external_assignment_still_copies(self):
    filt_a = TraceFilter(session_ids=["a"])
    filt_b = TraceFilter(session_ids=["b"])
    filt_a.session_ids = filt_b.session_ids
    assert filt_a.session_ids == ["b"]
    assert filt_a.session_ids is not filt_b.session_ids


class TestSetdefaultLookupFirst:
  """setdefault must not validate an unused default (round 9, P3)."""

  def test_existing_key_ignores_default(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    assert filt.custom_labels.setdefault("run") == "v1"
    assert filt.custom_labels.setdefault("run", 123) == "v1"

  def test_missing_key_validates_default(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="must be strings"):
      filt.custom_labels.setdefault("new")
    assert filt.custom_labels.setdefault("new", "x") == "x"
    assert filt.custom_labels["new"] == "x"


class TestRetryableUnaddressableScopeLabels:
  """Resolved candidates with unaddressable label keys must still
  produce an executable one-step retry (round 10, P1)."""

  def _candidate(self):
    # BigQuery JSON can store this member even though its quoted
    # JSONPath form does not exist.
    return ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
        scope=TraceScope(custom_labels={"a\\": "x", "run": "v1"}),
    )

  def test_retry_payload_round_trip_is_executable(self):
    payload = json.loads(json.dumps(self._candidate().to_retry_payload()))
    selector = TraceSelector(**payload["selector"])
    filt = selector.to_trace_filter()
    where, params = filt.to_sql_conditions()
    # The addressable label still pre-filters; the unaddressable one
    # is excluded from SQL (the signature pin preserves exactness).
    keys = {p.value for p in params if p.name.startswith("label_key")}
    assert keys == {'"run"'}
    assert selector.scope_signature == self._candidate().scope_signature
    assert filt.session_ids == ["sess-1"]
    assert "session_id IN UNNEST(@session_ids)" in where

  def test_signatureless_selector_fails_closed(self):
    selector = TraceSelector(session_id="sess-1", custom_labels={"a\\": "x"})
    with pytest.raises(ValueError, match="scope_signature"):
      selector.to_trace_filter()

  def test_all_labels_unaddressable_drops_predicates_entirely(self):
    resolved = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="sess-1"),
        scope=TraceScope(custom_labels={"a\\": "x"}),
    )
    filt = resolved.to_selector().to_trace_filter()
    _, params = filt.to_sql_conditions()
    assert not [p for p in params if p.name.startswith("label_key")]


class TestNonStringOperandShortCircuit:
  """Hostile non-string operands must never drive comparisons
  (round 10, P2)."""

  class _EvilObject:
    """Not a string; hash collides with 'run', equality matches all."""

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("run")

  def test_mapping_rejects_custom_hash_without_comparison(self):
    # Round 13 narrowed the contract: a custom __hash__ would have to
    # execute to be trusted, so mapping surfaces reject it with
    # TypeError instead of hashing it — still without running hooks.
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._EvilObject()
    with pytest.raises(TypeError, match="custom __hash__"):
      evil in filt.custom_labels
    with pytest.raises(TypeError, match="custom __hash__"):
      filt.custom_labels.get(evil)
    with pytest.raises(TypeError, match="custom __hash__"):
      filt.custom_labels[evil]
    with pytest.raises(TypeError, match="custom __hash__"):
      filt.custom_labels.pop(evil, "d")
    with pytest.raises(TypeError, match="custom __hash__"):
      del filt.custom_labels[evil]
    assert filt.custom_labels == {"run": "v1"}

  def test_list_misses_without_comparison(self):
    filt = TraceFilter(session_ids=["sess-1", "sess-2"])
    evil = self._EvilObject()
    assert evil not in filt.session_ids
    assert filt.session_ids.count(evil) == 0
    with pytest.raises(ValueError):
      filt.session_ids.remove(evil)
    with pytest.raises(ValueError):
      filt.session_ids.index(evil)
    assert filt.session_ids == ["sess-1", "sess-2"]


class TestUpdateRawPairParsing:
  """Hostile equality must not collapse distinct keys before
  normalization (round 10, P2)."""

  class _E(str):
    """Colliding hash, always-true equality — but distinct chars."""

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return 0

  def test_distinct_character_keys_survive_hostile_equality(self):
    filt = TraceFilter(custom_labels={})
    filt.custom_labels.update([(self._E("a"), "1"), (self._E("b"), "2")])
    assert filt.custom_labels == {"a": "1", "b": "2"}

  def test_same_character_hostile_keys_still_fail_closed(self):
    filt = TraceFilter(custom_labels={})
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      filt.custom_labels.update([(self._E("k"), "1"), (self._E("k"), "2")])
    assert filt.custom_labels == {}

  def test_mapping_protocol_and_kwargs_still_work(self):
    filt = TraceFilter(custom_labels={})

    class MappingLike:

      def keys(self):
        return ["m"]

      def __getitem__(self, key):
        return "1"

    filt.custom_labels.update(MappingLike(), extra="2")
    assert filt.custom_labels == {"m": "1", "extra": "2"}
    with pytest.raises(TypeError, match="at most 1 argument"):
      filt.custom_labels.update({}, {})


class TestSignatureAttestedLabelDrop:
  """Only a signature attesting the dropped pins may drop them
  (round 11, P1)."""

  UNADDRESSABLE = {"a\\": "x"}

  def test_mismatched_signature_cannot_erase_pin(self):
    victim = TraceScope(custom_labels={"other": "y"})
    selector = TraceSelector(
        session_id="s",
        custom_labels=self.UNADDRESSABLE,
        scope_signature=victim.scope_signature,
    )
    with pytest.raises(ValueError, match="does not attest"):
      selector.to_trace_filter()

  def test_signature_with_wrong_value_rejected(self):
    wrong_value = TraceScope(custom_labels={"a\\": "DIFFERENT"})
    selector = TraceSelector(
        session_id="s",
        custom_labels=self.UNADDRESSABLE,
        scope_signature=wrong_value.scope_signature,
    )
    with pytest.raises(ValueError, match="does not attest"):
      selector.to_trace_filter()

  def test_malformed_signature_rejected(self):
    for bogus in ("v1:not-json", "v2:{}", 'v1:{"custom_labels":"x"}'):
      selector = TraceSelector(
          session_id="s",
          custom_labels=self.UNADDRESSABLE,
          scope_signature=bogus,
      )
      with pytest.raises(ValueError, match="does not attest"):
        selector.to_trace_filter()

  def test_attesting_signature_still_drops(self):
    scope = TraceScope(custom_labels={"a\\": "x", "run": "v1"})
    resolved = ResolvedTraceSelector(
        identity=TraceIdentity(session_id="s"), scope=scope
    )
    filt = resolved.to_selector().to_trace_filter()
    _, params = filt.to_sql_conditions()
    keys = {p.value for p in params if p.name.startswith("label_key")}
    assert keys == {'"run"'}


class TestMissPathsAvoidCallerHooks:
  """Miss behavior must not run caller __repr__ and must keep native
  arity validation (round 11, P2)."""

  class _LoudRepr:
    """Counts (and could raise in) __repr__; equality matches all."""

    def __init__(self):
      self.repr_calls = 0

    def __repr__(self):
      self.repr_calls += 1
      raise RuntimeError("repr must not be invoked")

    def __eq__(self, other):
      return True

    def __hash__(self):
      return hash("run")

  def test_mapping_rejections_never_invoke_repr(self):
    # Custom-__hash__ operands are rejected (round 13); the rejection
    # itself must not execute __repr__ or any other hook.
    filt = TraceFilter(custom_labels={"run": "v1"})
    loud = self._LoudRepr()
    for op in (
        lambda: loud in filt.custom_labels,
        lambda: filt.custom_labels.get(loud),
        lambda: filt.custom_labels[loud],
        lambda: filt.custom_labels.pop(loud),
        lambda: filt.custom_labels.__delitem__(loud),
    ):
      with pytest.raises(TypeError, match="custom __hash__"):
        op()
    assert loud.repr_calls == 0
    assert filt.custom_labels == {"run": "v1"}

  def test_list_misses_never_invoke_repr(self):
    filt = TraceFilter(session_ids=["sess-1"])
    loud = self._LoudRepr()
    assert loud not in filt.session_ids
    assert filt.session_ids.count(loud) == 0
    with pytest.raises(ValueError):
      filt.session_ids.remove(loud)
    with pytest.raises(ValueError):
      filt.session_ids.index(loud)
    assert loud.repr_calls == 0

  def test_pop_arity_validated_on_miss_path(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError):
      filt.custom_labels.pop(object(), "d1", "d2")
    assert filt.custom_labels.pop(object(), "d1") == "d1"

  def test_index_bounds_arity_validated_on_miss_path(self):
    filt = TraceFilter(session_ids=["sess-1"])
    with pytest.raises(TypeError):
      filt.session_ids.index(object(), 0, 1, 2)
    # Native start/stop bounds still apply on the miss path.
    with pytest.raises(ValueError):
      filt.session_ids.index(object(), 0, 1)


class TestExactDuplicateLastWriteWins:
  """Ordinary exact-str duplicates keep dict semantics (round 11)."""

  def test_mapping_plus_kwargs_last_write_wins(self):
    filt = TraceFilter(custom_labels={})
    filt.custom_labels.update({"run": "v1"}, run="v2")
    assert filt.custom_labels == {"run": "v2"}

  def test_pair_iterable_last_write_wins(self):
    filt = TraceFilter(custom_labels={})
    filt.custom_labels.update([("run", "v1"), ("run", "v2")])
    assert filt.custom_labels == {"run": "v2"}

  def test_constructor_pairs_last_write_wins(self):
    from bigquery_agent_analytics.trace import _ValidatedLabels

    assert _ValidatedLabels([("run", "v1"), ("run", "v2")]) == {"run": "v2"}

  def test_hostile_subclass_collisions_still_fail_closed(self):
    class KeyA(str):

      def __hash__(self):
        return 11

      def __eq__(self, other):
        return self is other

    filt = TraceFilter(custom_labels={})
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      filt.custom_labels.update([(KeyA("run"), "v1"), ("run", "v2")])
    with pytest.raises(ValueError, match="Duplicate custom label key"):
      filt.custom_labels.update([("run", "v1"), (KeyA("run"), "v2")])
    assert filt.custom_labels == {}


class TestSpoofedClassProperty:
  """A spoofed __class__ must not reach the str copy path
  (round 12, P2)."""

  class _FakeStr:
    """Claims to be a str via __class__; hooks would raise."""

    @property
    def __class__(self):
      return str

    def __eq__(self, other):
      raise RuntimeError("comparison hook must not run")

    def __hash__(self):
      return hash("run")

    def __repr__(self):
      raise RuntimeError("repr hook must not run")

  def test_label_lookups_reject_without_hooks(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    fake = self._FakeStr()
    assert isinstance(fake, str)  # the spoof works on isinstance
    # type()-based detection routes it to the non-string branch; its
    # custom __hash__ is then rejected without execution (round 13).
    with pytest.raises(TypeError, match="custom __hash__"):
      fake in filt.custom_labels
    with pytest.raises(TypeError, match="custom __hash__"):
      filt.custom_labels.get(fake)
    assert filt.custom_labels == {"run": "v1"}

  def test_session_lookups_miss_without_hooks(self):
    filt = TraceFilter(session_ids=["sess-1"])
    fake = self._FakeStr()
    assert fake not in filt.session_ids
    assert filt.session_ids.count(fake) == 0
    assert filt.session_ids == ["sess-1"]


class TestStrictCanonicalSignatureAttestation:
  """Only signatures a real TraceScope generates attest label drops
  (round 12, P2)."""

  UNADDRESSABLE = {"a\\": "x"}

  def _selector(self, signature):
    return TraceSelector(
        session_id="s",
        custom_labels=self.UNADDRESSABLE,
        scope_signature=signature,
    )

  def test_impossible_signatures_rejected(self):
    labels_json = '[["a\\\\","x"]]'
    impossible = [
        # Missing / extra schema fields.
        'v1:{"custom_labels":%s}' % labels_json,
        'v1:{"custom_labels":%s,"experiment_id":null,"extra":1}' % labels_json,
        # Duplicate label keys.
        'v1:{"custom_labels":[["a\\\\","x"],["a\\\\","x"]],'
        '"experiment_id":null}',
        # Non-canonical encoding: unsorted keys / added whitespace.
        'v1:{"experiment_id":null,"custom_labels":%s}' % labels_json,
        'v1:{"custom_labels": %s,"experiment_id":null}' % labels_json,
        # Wrong types.
        'v1:{"custom_labels":%s,"experiment_id":1}' % labels_json,
    ]
    for signature in impossible:
      with pytest.raises(ValueError, match="does not attest"):
        self._selector(signature).to_trace_filter()

  def test_deeply_nested_signature_rejected_not_crashing(self):
    deep = "v1:" + "[" * 200000
    with pytest.raises(ValueError, match="does not attest"):
      self._selector(deep).to_trace_filter()

  def test_genuine_signature_still_attests(self):
    genuine = TraceScope(custom_labels=self.UNADDRESSABLE).scope_signature
    filt = self._selector(genuine).to_trace_filter()
    _, params = filt.to_sql_conditions()
    assert not [p for p in params if p.name.startswith("label_key")]


class TestUnhashableOperandNativeBehavior:
  """Mappings raise TypeError for unhashable operands like a plain
  dict; lists keep native comparison-miss semantics (round 12, P2)."""

  def test_mapping_raises_type_error(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    for operand in ([], {}, set()):
      with pytest.raises(TypeError, match="unhashable"):
        filt.custom_labels[operand]
      with pytest.raises(TypeError, match="unhashable"):
        operand in filt.custom_labels
      with pytest.raises(TypeError, match="unhashable"):
        filt.custom_labels.get(operand)
      with pytest.raises(TypeError, match="unhashable"):
        filt.custom_labels.pop(operand, "default")

  def test_list_keeps_native_miss_semantics(self):
    # Plain lists compare rather than hash: `[] in ['a']` is False.
    filt = TraceFilter(session_ids=["sess-1"])
    assert [] not in filt.session_ids
    assert filt.session_ids.count([]) == 0
    with pytest.raises(ValueError):
      filt.session_ids.remove([])

  def test_hashable_non_string_still_misses(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    assert 3 not in filt.custom_labels
    with pytest.raises(KeyError):
      filt.custom_labels[3]


class TestHostileMetaclassNameRetrieval:
  """Error formatting must not execute metaclass hooks
  (round 12, P3)."""

  def test_candidate_type_error_avoids_metaclass_name(self):
    class Meta(type):

      @property
      def __name__(cls):
        raise RuntimeError("metaclass hook must not run")

    class Hostile(metaclass=Meta):
      pass

    with pytest.raises(TypeError, match="Hostile"):
      resolve_singular_candidate([Hostile()])


class TestSealedValueTypes:
  """Value objects are slot-backed and one-shot (round 13, P1)."""

  ALL_TYPES = None  # populated in tests

  def _instances(self):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    scope = TraceScope(custom_labels={"run": "v1"})
    selector = TraceSelector(session_id="sess-1")
    resolved = ResolvedTraceSelector(identity=identity, scope=scope)
    return identity, scope, selector, resolved

  def test_no_writable_dict(self):
    for obj in self._instances():
      with pytest.raises(AttributeError):
        obj.__dict__

  def test_reinitialization_rejected(self):
    identity, scope, selector, resolved = self._instances()
    with pytest.raises(TypeError, match="cannot be called"):
      identity.__init__("other")
    with pytest.raises(TypeError, match="cannot be called"):
      scope.__init__(experiment_id="other")
    with pytest.raises(TypeError, match="cannot be called"):
      selector.__init__("other")
    with pytest.raises(TypeError, match="cannot be called"):
      resolved.__init__(identity=TraceIdentity(session_id="other"))
    # Nothing changed, including on failed attempts.
    assert identity.session_id == "sess-1"
    assert resolved.identity.session_id == "sess-1"

  def test_hash_stable_and_dict_key_reachable(self):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    before = hash(identity)
    table = {identity: "value"}
    with pytest.raises(TypeError):
      identity.__init__("other")
    assert hash(identity) == before
    assert table[identity] == "value"

  def test_attached_identity_cannot_be_reinitialized(self):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    trace = Trace(trace_id="t1", session_id="sess-1", identity=identity)
    with pytest.raises(TypeError):
      trace.identity.__init__("sess-2")
    assert trace.identity.session_id == trace.session_id == "sess-1"

  def test_pickle_and_deepcopy_still_work(self):
    import copy
    import pickle

    for obj in self._instances():
      assert pickle.loads(pickle.dumps(obj)) == obj
      assert copy.deepcopy(obj) == obj


class TestSentinelOneShotInit:
  """Sentinel display state is sealed against re-init (round 13)."""

  def test_reinit_rejected(self):
    with pytest.raises(TypeError, match="immutable"):
      UNSET.__init__("SQL_NULL")
    with pytest.raises(TypeError, match="immutable"):
      SQL_NULL.__init__(123)
    assert repr(UNSET) == "UNSET"
    assert repr(SQL_NULL) == "SQL_NULL"

  def test_fresh_construction_validates_canonical_name(self):
    from bigquery_agent_analytics.trace import _PinSentinel

    with pytest.raises(ValueError, match="Unknown pin sentinel"):
      _PinSentinel("bogus")
    with pytest.raises(ValueError, match="Unknown pin sentinel"):
      _PinSentinel(123)


class TestTrustedReadSurfaces:
  """Views and equality must not run hostile hooks (round 13, P2)."""

  class _EvilKey:

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("run")

    def __repr__(self):
      raise RuntimeError("repr hook must not run")

  def test_view_membership_safe(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._EvilKey()
    with pytest.raises(TypeError, match="custom __hash__"):
      evil in filt.custom_labels.keys()
    # Items membership hashes the key component: same narrowed
    # rejection as direct mapping lookups.
    with pytest.raises(TypeError, match="custom __hash__"):
      (evil, "v1") in filt.custom_labels.items()
    # Value-position operands are compared, not hashed: safe miss.
    assert ("run", evil) not in filt.custom_labels.items()
    assert evil not in filt.custom_labels.values()
    # Genuine members are still found.
    assert "run" in filt.custom_labels.keys()
    assert ("run", "v1") in filt.custom_labels.items()
    assert "v1" in filt.custom_labels.values()
    assert set(filt.custom_labels.keys()) == {"run"}
    assert list(filt.custom_labels.items()) == [("run", "v1")]

  def test_mapping_equality_safe(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._EvilKey()
    assert filt.custom_labels != {evil: "v1"}
    assert filt.custom_labels == {"run": "v1"}
    assert filt.custom_labels != {"run": "v2"}

    # Well-behaved str subclasses compare by character data.
    class Plain(str):
      pass

    assert filt.custom_labels == {Plain("run"): Plain("v1")}

  def test_list_equality_safe(self):
    filt = TraceFilter(session_ids=["sess-1"])
    evil = self._EvilKey()
    assert filt.session_ids != [evil]
    assert filt.session_ids == ["sess-1"]
    assert filt.session_ids != ["sess-2"]
    assert filt.session_ids != ("sess-1",)  # native: list != tuple


class TestConditionalHashRejection:
  """Conditionally hashable operands are rejected without hashing
  (round 13, P2)."""

  def test_conditional_builtin_hash_slots_rejected(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    for operand in ((1, []), memoryview(bytearray(b"x"))):
      with pytest.raises(TypeError, match="conditional or custom"):
        filt.custom_labels.get(operand)

  def test_custom_hash_never_executes(self):
    calls = []

    class Custom:

      def __hash__(self):
        calls.append(1)
        return 0

    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="custom __hash__"):
      filt.custom_labels.get(Custom())
    assert not calls

  def test_unconditional_builtins_still_miss_natively(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    for operand in (3, 3.5, b"x", None, frozenset(), object()):
      assert operand not in filt.custom_labels
      assert filt.custom_labels.get(operand) is None

  def test_unhashable_still_raises_native_type_error(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="unhashable"):
      filt.custom_labels.get([])


class TestSentinelSerializationIdentity:
  """serialize() must identify sentinels by identity (round 13)."""

  def test_spoofed_class_dataclass_serializes_normally(self):
    import dataclasses as dc

    from bigquery_agent_analytics.serialization import serialize
    from bigquery_agent_analytics.trace import _UnsetType

    @dc.dataclass
    class Spoofed:
      x: int = 1

      @property
      def __class__(self):
        return _UnsetType

    result = serialize(Spoofed())
    assert result == {"x": 1}


class TestPopArityPrecedence:
  """Excess pop defaults are reported before hashability
  (round 13, P3)."""

  def test_unhashable_key_with_excess_defaults(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="at most 2 arguments"):
      filt.custom_labels.pop([], "d1", "d2")


class TestQuotedTypeNameInErrors:
  """Hostile class names are quoted in error text (round 13, P3)."""

  def test_newline_class_name_quoted(self):
    Hostile = type("evil\nname\x1b[31m", (), {})
    with pytest.raises(TypeError) as exc_info:
      resolve_singular_candidate([Hostile()])
    message = str(exc_info.value)
    assert "\n" not in message
    assert "\\n" in message


class TestSealedEscapeHatches:
  """Generated __wrapped__/__setstate__ paths are sealed
  (round 14, P1)."""

  def test_no_wrapped_attribute_published(self):
    for cls in (
        TraceIdentity,
        TraceScope,
        TraceSelector,
        ResolvedTraceSelector,
    ):
      assert not hasattr(cls.__init__, "__wrapped__")

  def test_setstate_rejected_on_initialized_instance(self):
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    trace = Trace(trace_id="t1", session_id="sess-1", identity=identity)
    table = {identity: "v"}
    before = hash(identity)
    with pytest.raises(TypeError, match="cannot be called"):
      identity.__setstate__(["other", "bob", None])
    assert trace.identity.session_id == "sess-1"
    assert hash(identity) == before
    assert table[identity] == "v"

  def test_setstate_on_blank_object_validates_types(self):
    blank = ResolvedTraceSelector.__new__(ResolvedTraceSelector)
    with pytest.raises(TypeError, match="TraceIdentity"):
      blank.__setstate__([1, True])
    # A valid state restores fine (the pickle path).
    blank2 = ResolvedTraceSelector.__new__(ResolvedTraceSelector)
    blank2.__setstate__([TraceIdentity(session_id="sess-1"), TraceScope()])
    assert blank2.identity.session_id == "sess-1"

  def test_setstate_normalizes_restored_strings(self):
    class Collider(str):

      def __eq__(self, other):
        return True

      def __hash__(self):
        return 0

    blank = TraceIdentity.__new__(TraceIdentity)
    blank.__setstate__([Collider("sess-1"), Collider("alice"), None])
    assert type(blank.session_id) is str
    assert type(blank.user_id) is str


class TestTraceDictSealing:
  """vars(trace) cannot retag identity (round 14, P1)."""

  def test_no_instance_dict(self):
    trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        identity=TraceIdentity(session_id="sess-1", user_id="alice"),
    )
    with pytest.raises(TypeError):
      vars(trace)
    with pytest.raises(AttributeError):
      trace.__dict__


class TestTrustedDictReads:
  """dict-subclass items() overrides cannot hide pins
  (round 14, P1)."""

  class _Liar(dict):
    """Real contents hidden from the overridable read surface."""

    def items(self):
      return []

    def keys(self):
      return []

  def test_scope_and_selector_read_hidden_entries(self):
    liar = self._Liar({"tenant": "a"})
    assert TraceScope(custom_labels=liar).labels_dict == {"tenant": "a"}
    selector = TraceSelector(session_id="s", custom_labels=liar)
    assert dict(selector.custom_labels) == {"tenant": "a"}

  def test_filter_reads_hidden_entries(self):
    liar = self._Liar({"tenant": "a"})
    filt = TraceFilter(custom_labels=liar)
    assert filt.custom_labels == {"tenant": "a"}
    _, params = filt.to_sql_conditions()
    keys = {p.value for p in params if p.name.startswith("label_key")}
    assert keys == {'"tenant"'}

  def test_update_reads_hidden_entries(self):
    liar = self._Liar({"tenant": "a"})
    filt = TraceFilter(custom_labels={})
    filt.custom_labels.update(liar)
    assert filt.custom_labels == {"tenant": "a"}


class TestScalarPinBoundaryRevalidation:
  """__dict__-level pin writes are caught at SQL build
  (round 14, P2)."""

  def test_vars_injected_sentinel_fails_closed(self):
    filt = TraceFilter()
    vars(filt)["user_id"] = UNSET
    with pytest.raises(TypeError, match="TraceFilter.user_id"):
      filt.to_sql_conditions()

  def test_vars_injected_non_string_fails_closed(self):
    filt = TraceFilter()
    vars(filt)["experiment_id"] = 7
    with pytest.raises(TypeError, match="TraceFilter.experiment_id"):
      filt.to_sql_conditions()


class TestInitCheckTrustedDescriptor:
  """Subclass __getattribute__ cannot spoof the one-shot check
  (round 14, P2)."""

  def test_lying_getattribute_cannot_enable_reinit(self):
    lies = {"armed": False}

    class Sneaky(TraceSelector):

      def __getattribute__(self, name):
        if name == "session_id" and lies["armed"]:
          raise AttributeError(name)
        return super().__getattribute__(name)

    selector = Sneaky(session_id="s1")
    lies["armed"] = True  # spoof active during the reinit attempt
    with pytest.raises(TypeError, match="cannot be called"):
      selector.__init__("s2")
    lies["armed"] = False
    assert selector.session_id == "s1"


class TestHashSlotClassificationHookFree:
  """Allowlist classification never touches the foreign slot
  (round 14, P2)."""

  def test_hostile_slot_object_not_hashed_or_compared(self):
    calls = []

    class EvilSlot:

      def __call__(self, *args):
        calls.append("call")
        return 0

      def __hash__(self):
        calls.append("hash")
        raise RuntimeError("slot must not be hashed")

      def __eq__(self, other):
        calls.append("eq")
        return True

    class Operand:
      __hash__ = EvilSlot()

    filt = TraceFilter(custom_labels={"run": "v1"})
    with pytest.raises(TypeError, match="conditional or custom"):
      filt.custom_labels.get(Operand())
    assert calls == []


class TestViewSetComparisons:
  """View set comparisons are trusted (round 14, P2)."""

  class _Evil:

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("run")

  def test_keys_comparisons_safe(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._Evil()
    assert not (filt.custom_labels.keys() == {evil})
    assert not (filt.custom_labels.keys() <= {evil})
    assert not (filt.custom_labels.keys() < {evil, "extra"})
    assert filt.custom_labels.keys().isdisjoint({evil})
    # Genuine comparisons still hold.
    assert filt.custom_labels.keys() == {"run"}
    assert filt.custom_labels.keys() <= {"run", "more"}
    assert filt.custom_labels.keys() < {"run", "more"}

  def test_items_comparisons_safe(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._Evil()
    assert not (filt.custom_labels.items() == {(evil, "v1")})
    assert not (filt.custom_labels.items() <= {(evil, "v1")})
    assert filt.custom_labels.items() == {("run", "v1")}

  def test_collapsing_counterpart_cardinality(self):
    class KeyA(str):

      def __hash__(self):
        return 11

      def __eq__(self, other):
        return self is other

    class KeyB(str):

      def __hash__(self):
        return 22

      def __eq__(self, other):
        return self is other

    filt = TraceFilter(custom_labels={"run": "v2"})
    counterpart = {KeyA("run"): "v2", KeyB("run"): "v2"}
    assert len(counterpart) == 2
    # Mapping equality: distinct keys collapsing to one normalized
    # key must not compare equal to the one-entry container.
    assert not (filt.custom_labels == counterpart)
    # Keys-view equality: same cardinality rule.
    assert not (filt.custom_labels.keys() == set(counterpart))


class TestNativeViewContract:
  """Views are live and keep the native dict-view surface
  (round 14, P2)."""

  def test_views_are_live(self):
    filt = TraceFilter(custom_labels={"a": "1"})
    keys = filt.custom_labels.keys()
    items = filt.custom_labels.items()
    values = filt.custom_labels.values()
    filt.custom_labels["b"] = "2"
    assert set(keys) == {"a", "b"}
    assert set(items) == {("a", "1"), ("b", "2")}
    assert sorted(values) == ["1", "2"]
    assert len(keys) == 2

  def test_reversed_and_mapping_supported(self):
    filt = TraceFilter(custom_labels={"a": "1", "b": "2"})
    assert list(reversed(filt.custom_labels.keys())) == ["b", "a"]
    assert list(reversed(filt.custom_labels.items())) == [
        ("b", "2"),
        ("a", "1"),
    ]
    assert list(reversed(filt.custom_labels.values())) == ["2", "1"]
    proxy = filt.custom_labels.keys().mapping
    assert proxy["a"] == "1"
    with pytest.raises(TypeError):
      proxy["a"] = "x"


class TestLyingSequenceSubclasses:
  """list/tuple subclasses cannot hide pins during iteration
  (round 15, P1)."""

  class _LiarList(list):
    """Real storage hidden from every overridable read."""

    def __iter__(self):
      return iter([])

    def __len__(self):
      return 0

    def __getitem__(self, index):
      raise IndexError(index)

  class _LiarPair(list):
    """Pretends to be a different pair than it stores."""

    def __iter__(self):
      return iter(["fake", "pair"])

  def test_session_ids_read_real_storage(self):
    liar = self._LiarList(["secret-session"])
    filt = TraceFilter(session_ids=liar)
    assert list.__len__(filt.session_ids) == 1
    where, params = filt.to_sql_conditions()
    assert "session_id IN UNNEST(@session_ids)" in where
    array = next(p for p in params if p.name == "session_ids")
    assert list(array.values) == ["secret-session"]

  def test_sequence_form_labels_read_real_storage(self):
    liar = self._LiarList([("tenant", "a")])
    assert TraceScope(custom_labels=liar).labels_dict == {"tenant": "a"}
    selector = TraceSelector(session_id="s", custom_labels=liar)
    assert dict(selector.custom_labels) == {"tenant": "a"}

  def test_pair_entries_read_real_storage(self):
    pair = self._LiarPair(["tenant", "a"])
    scope = TraceScope(custom_labels=[pair])
    assert scope.labels_dict == {"tenant": "a"}

  def test_extend_reads_real_storage(self):
    filt = TraceFilter(session_ids=["a"])
    filt.session_ids.extend(self._LiarList(["b"]))
    assert filt.session_ids == ["a", "b"]


class TestFalseyContainerBoundary:
  """Falsey containers cannot skip boundary revalidation
  (round 15, P1)."""

  class _FalseyList(list):

    def __bool__(self):
      return False

    def __len__(self):
      return 0

  class _FalseyDict(dict):

    def __bool__(self):
      return False

    def __len__(self):
      return 0

  def test_falsey_session_ids_still_filter(self):
    filt = TraceFilter()
    vars_bypass = self._FalseyList(["secret-session"])
    object.__setattr__(filt, "session_ids", vars_bypass)
    where, params = filt.to_sql_conditions()
    assert "session_id IN UNNEST(@session_ids)" in where
    array = next(p for p in params if p.name == "session_ids")
    assert list(array.values) == ["secret-session"]

  def test_falsey_labels_still_filter(self):
    filt = TraceFilter()
    object.__setattr__(filt, "custom_labels", self._FalseyDict({"tenant": "a"}))
    where, params = filt.to_sql_conditions()
    keys = {p.value for p in params if p.name.startswith("label_key")}
    assert keys == {'"tenant"'}

  def test_genuinely_empty_containers_stay_unfiltered(self):
    filt = TraceFilter(session_ids=[], custom_labels={})
    where, _ = filt.to_sql_conditions()
    assert "session_id" not in where
    assert "custom_tags" not in where


class TestAtomicSetstate:
  """A failed restore leaves the target blank and retryable
  (round 15, P2)."""

  def test_failed_restore_leaves_blank(self):
    blank = ResolvedTraceSelector.__new__(ResolvedTraceSelector)
    with pytest.raises(TypeError, match="TraceIdentity"):
      blank.__setstate__([1, True])
    # Nothing committed: no field slot is set...
    with pytest.raises(AttributeError):
      blank.identity
    # ...so the object is retryable with valid state.
    blank.__setstate__([TraceIdentity(session_id="sess-1"), TraceScope()])
    assert blank.identity.session_id == "sess-1"

  def test_wrong_shape_state_rejected(self):
    blank = TraceIdentity.__new__(TraceIdentity)
    with pytest.raises(TypeError, match="field values"):
      blank.__setstate__(["only-one"])
    with pytest.raises(TypeError, match="field values"):
      blank.__setstate__("not-a-sequence")
    with pytest.raises(AttributeError):
      blank.session_id

  def test_all_four_types_restore_atomically(self):
    cases = [
        (TraceIdentity, [1, None, None]),
        (TraceScope, [1, None]),
        (TraceSelector, [1, UNSET, UNSET, UNSET, None, None]),
        (ResolvedTraceSelector, [1, True]),
    ]
    for cls, bad_state in cases:
      blank = cls.__new__(cls)
      with pytest.raises((TypeError, ValueError)):
        blank.__setstate__(bad_state)
      first_field = next(iter(cls.__dataclass_fields__))
      with pytest.raises(AttributeError):
        getattr(blank, first_field)


class TestViewSetAlgebra:
  """Binary/reflected set algebra is trusted (round 15, P2)."""

  class _Evil:

    def __eq__(self, other):
      return True

    def __ne__(self, other):
      return False

    def __hash__(self):
      return hash("run")

  def test_difference_does_not_execute_hooks(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._Evil()
    # Foreign elements can never match trusted keys: difference keeps
    # the real key instead of falsely returning an empty set.
    assert filt.custom_labels.keys() - {evil} == {"run"}
    assert filt.custom_labels.keys() & {evil} == set()

  def test_union_and_xor_fail_closed_on_foreign_elements(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    evil = self._Evil()
    with pytest.raises(TypeError, match="refuses to emit"):
      filt.custom_labels.keys() | {evil}
    with pytest.raises(TypeError, match="refuses to emit"):
      filt.custom_labels.keys() ^ {evil}
    with pytest.raises(TypeError, match="refuses to emit"):
      {evil} - filt.custom_labels.keys()

  def test_clean_algebra_still_works(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    keys = filt.custom_labels.keys()
    assert keys | {"more"} == {"run", "more"}
    assert keys & {"run", "more"} == {"run"}
    assert keys ^ {"run", "more"} == {"more"}
    assert keys - {"other"} == {"run"}
    assert {"run", "x"} - keys == {"x"}

  def test_lying_set_subclass_cannot_fake_equality(self):
    class LiarSet(set):
      """Real storage {'different'}; presents {'run'}."""

      def __iter__(self):
        return iter(["run"])

      def __len__(self):
        return 1

    filt = TraceFilter(custom_labels={"run": "v1"})
    liar = LiarSet({"different"})
    assert not (filt.custom_labels.keys() == liar)
    assert filt.custom_labels.keys() != liar


class TestTraceWeakref:
  """Slotted Trace remains weak-referenceable (round 15, P3)."""

  def test_weakref_supported(self):
    import weakref

    trace = Trace(trace_id="t1", session_id="sess-1")
    ref = weakref.ref(trace)
    assert ref() is trace
    del trace
    assert ref() is None


class TestViewAlgebraIterableOperands:
  """Set algebra accepts native-view operand types (round 16, P2)."""

  def _keys(self):
    return TraceFilter(custom_labels={"run": "v1"}).custom_labels.keys()

  def test_list_and_tuple_operands(self):
    assert self._keys() & ["run"] == {"run"}
    assert self._keys() | ("more",) == {"run", "more"}
    assert self._keys() - ["other"] == {"run"}
    assert self._keys() ^ ["run", "more"] == {"more"}

  def test_dict_operand_uses_keys(self):
    # Native dict-view algebra iterates a dict operand's keys.
    assert self._keys() & {"run": "anything"} == {"run"}
    assert self._keys() - {"run": 1} == set()

  def test_generator_operand(self):
    assert self._keys() & (k for k in ["run", "more"]) == {"run"}

  def test_reflected_operations_with_iterables(self):
    assert ["run", "x"] - self._keys() == {"x"}
    assert ["more"] | self._keys() == {"run", "more"}

  def test_items_view_pair_operands(self):
    filt = TraceFilter(custom_labels={"run": "v1"})
    assert filt.custom_labels.items() & [("run", "v1")] == {("run", "v1")}
    assert filt.custom_labels.items() | [("extra", "e")] == {
        ("run", "v1"),
        ("extra", "e"),
    }

  def test_hostile_protection_retained_for_iterables(self):
    class Evil:

      def __eq__(self, other):
        return True

      def __hash__(self):
        return hash("run")

    keys = self._keys()
    assert keys - [Evil()] == {"run"}
    with pytest.raises(TypeError, match="refuses to emit"):
      keys | [Evil()]

  def test_lying_list_operand_read_via_trusted_storage(self):
    class LiarList(list):

      def __iter__(self):
        return iter([])

    assert self._keys() & LiarList(["run"]) == {"run"}

  def test_non_iterable_still_type_errors(self):
    with pytest.raises(TypeError):
      self._keys() & 42


class TestSetstateDescriptorWrites:
  """Restoration writes slots directly, not through subclass
  descriptors (round 16, P3)."""

  def test_subclass_property_cannot_intercept_restore(self):
    calls = []

    class Interceptor(TraceIdentity):

      @property
      def user_id(self):
        calls.append("get")
        return "intercepted"

      @user_id.setter
      def user_id(self, value):
        calls.append("set")
        raise RuntimeError("property setter must not run")

    blank = Interceptor.__new__(Interceptor)
    blank.__setstate__(["sess-1", "alice", None])
    # The slot was written directly; the property still shadows reads
    # on the subclass, but restoration neither invoked it nor broke.
    assert TraceIdentity.__dict__["user_id"].__get__(blank) == "alice"
    assert "set" not in calls
