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

"""Hermetic tests for examples/agent_memory/export_memory.py.

The export turns the memory layers into the JSON the web view reads. These
tests build it from the committed synthetic fixture through the offline
BigQuery stand-in; expected values are written out from the fixture rows.
"""

from __future__ import annotations

import copy
import dataclasses
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import random
import sys
import time
from types import SimpleNamespace

import pytest

from bigquery_agent_analytics import Client

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "examples" / "agent_memory"
sys.path.insert(0, str(EXAMPLE_DIR))

import export_memory  # noqa: E402
import memory_layers  # noqa: E402
import offline_bigquery  # noqa: E402

TRIP_ENTITY_ARGS = {
    "origin": "LOCATION",
    "destination": "LOCATION",
    "city": "LOCATION",
    "near": "LOCATION",
}
HOTEL_TIMEOUT = (
    "TimeoutError: hotel inventory API did not respond within 5000 ms"
)


@pytest.fixture(scope="module")
def fixture() -> offline_bigquery.Fixture:
  return offline_bigquery.load_fixture()


def _memory(rows, user_id="u-ana") -> memory_layers.UserMemory:
  client = Client(
      project_id="offline-demo",
      dataset_id="agent_analytics",
      verify_schema=False,
      bq_client=offline_bigquery.OfflineBigQueryClient(rows),
  )
  return memory_layers.load_user_memory(
      client, user_id, entity_args=TRIP_ENTITY_ARGS
  )


@pytest.fixture(scope="module")
def ana(fixture) -> dict:
  return export_memory.build_user_export(_memory(fixture.rows))


def test_user_export_lists_sessions_oldest_first_with_messages(ana):
  assert ana["user_id"] == "u-ana"
  assert ana["current_session_id"] == "s-104"
  assert [
      (s["session_id"], s["row_count"], len(s["messages"]))
      for s in ana["sessions"]
  ] == [("s-101", 18, 3), ("s-102", 16, 2), ("s-103", 14, 2), ("s-104", 3, 1)]
  first = ana["sessions"][0]["messages"][0]
  assert first == {
      "role": "user",
      "content": (
          "I'm vegetarian and I prefer window seats. Find me a flight from"
          " SFO to Tokyo on Oct 12."
      ),
      "timestamp": "2026-09-28T17:00:00.100Z",
      "span_id": "sp-101-inv",
      "complete": True,
  }


def test_user_export_keeps_preference_versions_and_entities(ana):
  assert ana["preferences"] == [
      {
          "category": "diet",
          "preference": "vegetarian",
          "valid_from": "2026-09-28T17:00:01.600Z",
          "valid_until": "2026-10-04T18:00:01.445Z",
          "session_id": "s-101",
          "span_id": "sp-101-agent",
      },
      {
          "category": "seat",
          "preference": "window",
          "valid_from": "2026-09-28T17:00:01.600Z",
          "valid_until": None,
          "session_id": "s-101",
          "span_id": "sp-101-agent",
      },
      {
          "category": "diet",
          "preference": "pescatarian",
          "valid_from": "2026-10-04T18:00:01.445Z",
          "valid_until": None,
          "session_id": "s-103",
          "span_id": "sp-103-agent",
      },
  ]
  assert [(e["name"], len(e["mentions"])) for e in ana["entities"]] == [
      ("Kyoto", 3),
      ("Kyoto Station", 2),
      ("SFO", 1),
      ("Tokyo", 1),
  ]
  assert ana["entities"][0]["mentions"][2] == {
      "tool_name": "find_restaurants",
      "argument": "city",
      "session_id": "s-103",
      "span_id": "sp-103-tool-2",
      "timestamp": "2026-10-04T18:00:01.475Z",
      "source": "tool",
  }


@pytest.mark.parametrize(
    "content",
    [False, 0, '"done"', ["sku-1", "sku-2"]],
    ids=["false", "zero", "string", "list"],
)
def test_trace_timeline_reads_non_object_tool_content_as_empty(
    fixture, content
):
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["span_id"] == "sp-102-tool-2":
      row["content"] = content
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-102")

  assert [
      (row["kind"], row["label"], row["status"], row["detail"])
      for row in trace["timeline"]
      if row["kind"] == "tool"
  ][1] == ("tool", "unknown", "success", None)


@pytest.mark.parametrize(
    "content",
    [False, 0, '"done"', ["sku-1", "sku-2"], {}],
    ids=["false", "zero", "string", "list", "empty"],
)
def test_trace_timeline_takes_the_tool_name_from_the_completion(
    fixture, content
):
  # As the reasoning trace does, when the start row doesn't name the tool.
  rows = copy.deepcopy(fixture.rows)
  _row(rows, "sp-102-tool-2", "TOOL_STARTING")["content"] = content
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-102")

  assert [
      (row["label"], row["status"])
      for row in trace["timeline"]
      if row["kind"] == "tool"
  ] == [("search_hotels", "error"), ("search_hotels", "success")]


@pytest.mark.parametrize(
    "content",
    [False, 0, '"done"', ["sku-1", "sku-2"]],
    ids=["false", "zero", "string", "list"],
)
def test_trace_timeline_pairs_rows_without_a_span_id_or_an_object(
    fixture, content
):
  # Without a span id the rows pair by tool name, as the reasoning steps
  # do, so a start and completion that both lack one are still one call.
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["span_id"] == "sp-102-tool-2":
      row["span_id"] = None
      row["content"] = content
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-102")

  assert [
      (row["label"], row["status"])
      for row in trace["timeline"]
      if row["kind"] == "tool"
  ] == [("search_hotels", "error"), ("unknown", "success")]


def _overlapping_saves(fixture):
  """inv-101's two save_preference calls, overlapping and without span ids."""
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["span_id"] in ("sp-101-tool-1", "sp-101-tool-2"):
      if row["span_id"] == "sp-101-tool-2" and (
          row["event_type"] == "TOOL_STARTING"
      ):
        row["timestamp"] = _at(2026, 9, 28, 17, 0, 1, 510000)
      row["span_id"] = None
  return rows


def test_overlapping_calls_of_one_tool_without_span_ids_pair_in_order(
    fixture,
):
  # Two save_preference calls of one model turn run side by side and their
  # rows carry no span id, so both pair by tool name. Each completion goes
  # to the earliest start still open: neither start is overwritten, left
  # pending, or shown again as a call of its own.
  rows = _overlapping_saves(fixture)
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  first = trace["steps"][0]
  assert [
      (call["arguments"].get("key"), call["status"], call["result"])
      for call in first["tool_calls"]
  ] == [
      ("diet", "success", '{"status": "saved", "key": "diet"}'),
      ("seat", "success", '{"status": "saved", "key": "seat"}'),
  ]
  # Each timeline row keeps its own start with the completion it paired
  # with: the earliest start takes the first completion.
  assert [
      (row["label"], row["start_ms"], row["end_ms"], row["detail"])
      for row in trace["timeline"]
      if row["kind"] == "tool"
  ][:2] == [
      ("save_preference", 1500.0, 1530.0, '{"status": "saved", "key": "diet"}'),
      ("save_preference", 1510.0, 1580.0, '{"status": "saved", "key": "seat"}'),
  ]


def test_an_overlapping_call_that_fails_first_keeps_its_own_failure(fixture):
  # The second save_preference call fails before the first one finishes.
  # The error row repeats the failed call's arguments, so it closes that
  # call, not the oldest one, and the later completion goes to the first.
  rows = _overlapping_saves(fixture)
  first_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "diet")
  second_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "seat")
  second_done.update(
      event_type="TOOL_ERROR",
      timestamp=_at(2026, 9, 28, 17, 0, 1, 520000),
      status="ERROR",
      error_message="ValueError: seat",
      content={
          "tool": "save_preference",
          "args": {"key": "seat", "value": "window"},
          "tool_origin": "LOCAL",
      },
  )
  rows.remove(second_done)
  rows.insert(rows.index(first_done), second_done)
  memory = _memory(rows)
  export = export_memory.build_user_export(memory)
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  assert [
      (call["arguments"].get("key"), call["status"], call["error"])
      for call in trace["steps"][0]["tool_calls"]
  ] == [("diet", "success", None), ("seat", "error", "ValueError: seat")]
  assert [
      (row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [(1500.0, 1530.0, "success"), (1510.0, 1520.0, "error")]
  (stats,) = memory.reasoning.get_tool_stats("save_preference")
  assert stats.last_failure.arguments == {"key": "seat", "value": "window"}


def test_a_slow_call_that_fails_after_a_faster_one_keeps_its_own_failure(
    fixture,
):
  # The second save_preference call completes first, without arguments,
  # and then the first call fails with its own arguments. The completion
  # must not take the first call's start: the error names that call, so
  # the completion goes to the second one.
  rows = _overlapping_saves(fixture)
  first_start = _row_where(rows, "save_preference", "TOOL_STARTING", "diet")
  first_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "diet")
  second_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "seat")
  diet_args = dict(first_start["content"]["args"])
  second_done["timestamp"] = _at(2026, 9, 28, 17, 0, 1, 520000)
  first_done.update(
      event_type="TOOL_ERROR",
      timestamp=_at(2026, 9, 28, 17, 0, 1, 580000),
      status="ERROR",
      error_message="ValueError: diet",
      content={
          "tool": "save_preference",
          "args": diet_args,
          "tool_origin": "LOCAL",
      },
  )
  rows.remove(first_done)
  rows.insert(rows.index(second_done) + 1, first_done)
  memory = _memory(rows)
  export = export_memory.build_user_export(memory)
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  assert [
      (call["arguments"].get("key"), call["status"], call["error"])
      for call in trace["steps"][0]["tool_calls"]
  ] == [("diet", "error", "ValueError: diet"), ("seat", "success", None)]
  assert trace["steps"][0]["tool_calls"][1]["result"] == (
      '{"status": "saved", "key": "seat"}'
  )
  assert [
      (row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [(1500.0, 1580.0, "error"), (1510.0, 1520.0, "success")]
  (stats,) = memory.reasoning.get_tool_stats("save_preference")
  assert stats.last_failure.arguments == diet_args


def test_an_error_closes_the_first_of_several_calls_with_its_arguments(
    fixture,
):
  # Two of three open calls share arguments. An error with those arguments
  # closes the first of the two, not the unrelated oldest call.
  rows = _overlapping_saves(fixture)
  second_start = _row_where(rows, "save_preference", "TOOL_STARTING", "seat")
  first_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "diet")
  third_start = copy.deepcopy(second_start)
  third_start["timestamp"] = _at(2026, 9, 28, 17, 0, 1, 515000)
  rows.insert(rows.index(second_start) + 1, third_start)
  error = copy.deepcopy(first_done)
  error.update(
      event_type="TOOL_ERROR",
      timestamp=_at(2026, 9, 28, 17, 0, 1, 520000),
      status="ERROR",
      error_message="ValueError: seat",
      content={
          "tool": "save_preference",
          "args": dict(second_start["content"]["args"]),
          "tool_origin": "LOCAL",
      },
  )
  rows.insert(rows.index(first_done), error)
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  assert [
      (row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [
      (1500.0, 1530.0, "success"),
      (1510.0, 1520.0, "error"),
      (1515.0, 1580.0, "success"),
  ]


def test_an_error_with_empty_arguments_closes_the_call_without_any(fixture):
  # An explicit empty argument object still names a call: the one started
  # with no arguments, not the oldest open call.
  rows = _overlapping_saves(fixture)
  second_start = _row_where(rows, "save_preference", "TOOL_STARTING", "seat")
  first_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "diet")
  second_done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "seat")
  second_start["content"]["args"] = {}
  second_done.update(
      event_type="TOOL_ERROR",
      timestamp=_at(2026, 9, 28, 17, 0, 1, 520000),
      status="ERROR",
      error_message="ValueError: no key",
      content={"tool": "save_preference", "args": {}, "tool_origin": "LOCAL"},
  )
  rows.remove(second_done)
  rows.insert(rows.index(first_done), second_done)
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  assert [
      (row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [(1500.0, 1530.0, "success"), (1510.0, 1520.0, "error")]


def test_a_completion_after_the_open_calls_are_drained_stands_alone(fixture):
  # A second completion for a tool whose one open call already closed has
  # nothing left to pair with: it is shown as a call of its own.
  rows = _overlapping_saves(fixture)
  start = _row_where(rows, "save_preference", "TOOL_STARTING", "seat")
  rows.remove(start)
  export = export_memory.build_user_export(_memory(rows))
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")

  assert [
      (row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [(1500.0, 1530.0, "success"), (1580.0, 1580.0, "success")]
  assert [
      call["arguments"].get("key") for call in trace["steps"][0]["tool_calls"]
  ] == ["diet", None]


def _tool_rows(*rows):
  """Tool rows without span ids for ``pair_tool_rows``.

  Each row is ``(event_type, args)`` or ``(event_type, args, tool)``; an
  ``args`` of ``None`` leaves the key out of the content.
  """
  spans = []
  for event_type, args, *tool in rows:
    content = {"tool": tool[0] if tool else "save_preference"}
    if args is not None:
      content["args"] = args
    spans.append(
        SimpleNamespace(event_type=event_type, span_id=None, content=content)
    )
  return spans


A, B, C = {"k": "A"}, {"k": "B"}, {"k": "C"}


def test_an_error_match_never_starves_an_earlier_completion():
  # Call 0 completes (row 2) while call 1 is still open, so the group stays
  # open. The error naming A must take the later A start (row 3), not row
  # 0, or the completion is left with no start and row 3 looks pending.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", B),
          ("TOOL_COMPLETED", None),
          ("TOOL_STARTING", A),
          ("TOOL_ERROR", A),
          ("TOOL_ERROR", B),
      )
  )
  assert pairs == {2: 0, 4: 3, 5: 1}


def test_completions_close_the_calls_an_early_error_leaves_in_order():
  # C fails first and names itself; the two plain completions then close
  # A and B in order, not swapped.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", B),
          ("TOOL_STARTING", C),
          ("TOOL_ERROR", C),
          ("TOOL_COMPLETED", None),
          ("TOOL_COMPLETED", None),
      )
  )
  assert pairs == {3: 2, 4: 0, 5: 1}


def test_completions_close_the_calls_a_late_error_leaves_in_order():
  # A fails last and names itself; the earlier completions close B and C.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", B),
          ("TOOL_STARTING", C),
          ("TOOL_COMPLETED", None),
          ("TOOL_COMPLETED", None),
          ("TOOL_ERROR", A),
      )
  )
  assert pairs == {3: 1, 4: 2, 5: 0}


def test_a_cut_off_group_closes_the_oldest_call_left():
  # The rows stop after C's error and one completion: that completion
  # closes A, and B is the call still pending.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", B),
          ("TOOL_STARTING", C),
          ("TOOL_ERROR", C),
          ("TOOL_COMPLETED", None),
      )
  )
  assert pairs == {3: 2, 4: 0}


def test_overlapping_calls_of_two_tools_pair_by_tool_name():
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A, "search"),
          ("TOOL_STARTING", B, "save"),
          ("TOOL_COMPLETED", None, "save"),
          ("TOOL_COMPLETED", None, "search"),
      )
  )
  assert pairs == {2: 1, 3: 0}


def test_a_retry_that_fails_with_the_same_arguments_closes_the_retry():
  # The first call ends before the retry starts, so each closes its own.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_COMPLETED", None),
          ("TOOL_STARTING", A),
          ("TOOL_ERROR", A),
      )
  )
  assert pairs == {1: 0, 3: 2}


def test_a_call_still_running_at_the_end_stays_pending():
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", B),
          ("TOOL_COMPLETED", None),
      )
  )
  # The oldest call takes the completion; row 1 is left pending.
  assert pairs == {2: 0}


def test_an_error_never_closes_a_call_that_starts_after_it():
  # The error names B, but B only starts after it, so it closes an earlier
  # call and B's start goes to a later completion.
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", A),
          ("TOOL_STARTING", A),
          ("TOOL_ERROR", B),
          ("TOOL_STARTING", B),
          ("TOOL_COMPLETED", None),
          ("TOOL_COMPLETED", None),
      )
  )
  assert pairs == {2: 0, 4: 1, 5: 3}


def _best_pairing_score(spans):
  """(pairs, argument matches) of the best pairing, by trying them all."""
  starts = [i for i, s in enumerate(spans) if s.event_type == "TOOL_STARTING"]
  ends = [i for i, s in enumerate(spans) if s.event_type != "TOOL_STARTING"]

  def search(j, used):
    if j == len(ends):
      return (0, 0)
    end = ends[j]
    best = search(j + 1, used)
    for start in starts:
      if start < end and start not in used:
        pairs, matches = search(j + 1, used | {start})
        same = memory_layers._same_args(
            spans[end].content.get("args"), spans[start]
        )
        best = max(best, (pairs + 1, matches + same))
    return best

  return search(0, frozenset())


def _one_overlapping_group(spans):
  """Whether every end row but the last arrives with more calls open."""
  open_calls = 0
  for index, span in enumerate(spans):
    if span.event_type == "TOOL_STARTING":
      open_calls += 1
      continue
    open_calls -= 1
    if open_calls < 0 or (open_calls == 0 and index < len(spans) - 1):
      return False
  return True


def test_tool_rows_pair_as_well_as_any_pairing_could():
  # Random overlapping calls of one tool without span ids: pair_tool_rows
  # must close only earlier calls, each at most once, and reach the most
  # pairs and then the most argument matches that any pairing reaches.
  rng = random.Random(1027)
  choices = [
      ("TOOL_STARTING", A),
      ("TOOL_STARTING", B),
      ("TOOL_STARTING", {}),
      ("TOOL_STARTING", None),
      ("TOOL_COMPLETED", None),
      ("TOOL_ERROR", A),
      ("TOOL_ERROR", B),
      ("TOOL_ERROR", {}),
  ]
  checked = 0
  while checked < 2000:
    spans = _tool_rows(*(rng.choice(choices) for _ in range(rng.randint(1, 9))))
    if not _one_overlapping_group(spans):
      continue
    checked += 1
    pairs = memory_layers.pair_tool_rows(spans)
    ends = [i for i, s in enumerate(spans) if s.event_type != "TOOL_STARTING"]
    assert sorted(pairs) == ends
    closed = [start for start in pairs.values() if start is not None]
    assert len(closed) == len(set(closed))
    assert all(start < end for end, start in pairs.items() if start is not None)
    matches = sum(
        memory_layers._same_args(spans[end].content.get("args"), spans[start])
        for end, start in pairs.items()
        if start is not None
    )
    assert (len(closed), matches) == _best_pairing_score(spans), spans
    # Completions without arguments close starts in the order they arrive.
    plain = [
        start
        for end, start in sorted(pairs.items())
        if start is not None and "args" not in spans[end].content
    ]
    assert plain == sorted(plain), spans


def _turns(*turns, tie=(), latency=False):
  """Rows of model turns, each a model response then its tool rows.

  Every turn is a list of ``(event_type, key)`` tool rows of
  save_preference without span ids, 10 ms apart. A row index in ``tie``
  gets the next row's timestamp and swaps places with it, the way
  BigQuery orders an end row before a start logged at the same instant.
  With ``latency``, each end row logs the time since its own call began.
  """
  spans, began, clock = [], {}, 0
  for turn in turns:
    clock += 100
    spans.append(
        SimpleNamespace(
            event_type="LLM_RESPONSE",
            span_id="llm",
            agent="planner",
            content={},
            timestamp=_at(2026, 1, 1) + timedelta(milliseconds=clock),
            latency_ms=None,
        )
    )
    for event_type, key in turn:
      clock += 10
      at = _at(2026, 1, 1) + timedelta(milliseconds=clock)
      content = {"tool": "save_preference"}
      if event_type != "TOOL_COMPLETED":
        content["args"] = {"key": key}
      if event_type == "TOOL_STARTING":
        began[key] = at
      spans.append(
          SimpleNamespace(
              event_type=event_type,
              span_id=None,
              agent="planner",
              content=content,
              timestamp=at,
              latency_ms=(
                  (at - began[key]).total_seconds() * 1000
                  if latency and event_type != "TOOL_STARTING"
                  else None
              ),
          )
      )
  for index in tie:
    spans[index].timestamp = spans[index + 1].timestamp
    spans[index], spans[index + 1] = spans[index + 1], spans[index]
  return spans


def _three_sequential_saves(fixture):
  """inv-101 with save_preference rows that carry no span id.

  diet and seat run one after the other in the first turn; a third call,
  home, runs in the second turn before search_flights.
  """
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["span_id"] in ("sp-101-tool-1", "sp-101-tool-2"):
      row["span_id"] = None
  for event_type, at, content in (
      (
          "TOOL_STARTING",
          _at(2026, 9, 28, 17, 0, 2, 500000),
          {"tool": "save_preference", "args": {"key": "home", "value": "SFO"}},
      ),
      (
          "TOOL_COMPLETED",
          _at(2026, 9, 28, 17, 0, 2, 530000),
          {
              "tool": "save_preference",
              "result": {"status": "saved", "key": "home"},
          },
      ),
  ):
    row = copy.deepcopy(_row_where(rows, "save_preference", event_type, "seat"))
    row.update(timestamp=at, content=content)
    rows.append(row)
  return rows


def _saves(export):
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")
  return [
      (call["arguments"].get("key"), call["status"], call["result"])
      for step in trace["steps"]
      for call in step["tool_calls"]
      if call["tool_name"] == "save_preference"
  ]


def _saved(key):
  return json.dumps({"status": "saved", "key": key})


def test_an_end_row_sorted_before_its_tied_start_still_pairs(fixture):
  # diet's start and end share a timestamp, so BigQuery's ordering puts
  # the end row first. It still closes diet, and seat and home pair as
  # they would without the tie.
  rows = _three_sequential_saves(fixture)
  start = _row_where(rows, "save_preference", "TOOL_STARTING", "diet")
  done = _row_where(rows, "save_preference", "TOOL_COMPLETED", "diet")
  done["timestamp"] = start["timestamp"]
  export = export_memory.build_user_export(_memory(rows))
  assert _saves(export) == [
      ("diet", "success", _saved("diet")),
      ("seat", "success", _saved("seat")),
      ("home", "success", _saved("home")),
  ]
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")
  assert [
      (row["start_ms"], row["end_ms"], row["status"], row["detail"])
      for row in trace["timeline"]
      if row["label"] == "save_preference"
  ] == [
      (1500.0, 1500.0, "success", _saved("diet")),
      (1550.0, 1580.0, "success", _saved("seat")),
      (2500.0, 2530.0, "success", _saved("home")),
  ]


def test_a_call_missing_its_end_row_does_not_shift_later_calls(fixture):
  # diet's end row was never logged: diet stays pending, and seat (same
  # turn, found by its latency) and home (next turn) keep their own
  # results.
  rows = _three_sequential_saves(fixture)
  rows.remove(_row_where(rows, "save_preference", "TOOL_COMPLETED", "diet"))
  assert _saves(export_memory.build_user_export(_memory(rows))) == [
      ("diet", "pending", None),
      ("seat", "success", _saved("seat")),
      ("home", "success", _saved("home")),
  ]


def test_different_tools_on_one_span_never_pair_with_each_other():
  def rows(*events):
    return [
        SimpleNamespace(
            event_type=event_type,
            span_id="ambient",
            content={"tool": tool},
        )
        for event_type, tool in events
    ]

  started = [
      ("TOOL_STARTING", "find_restaurants"),
      ("TOOL_STARTING", "save_preference"),
      ("TOOL_COMPLETED", "save_preference"),
  ]
  # Cut off while find_restaurants runs: it stays pending.
  assert memory_layers.pair_tool_rows(rows(*started)) == {2: 1}
  # Once it completes, each tool keeps its own call.
  assert memory_layers.pair_tool_rows(
      rows(*started, ("TOOL_COMPLETED", "find_restaurants"))
  ) == {2: 1, 3: 0}


def test_a_row_without_a_tool_name_pairs_by_span_id_alone():
  spans = [
      SimpleNamespace(event_type="TOOL_STARTING", span_id="s1", content={}),
      SimpleNamespace(
          event_type="TOOL_COMPLETED", span_id="s1", content={"tool": "x"}
      ),
  ]
  assert memory_layers.pair_tool_rows(spans) == {1: 0}


def test_arguments_match_as_json_so_true_is_not_one():
  pairs = memory_layers.pair_tool_rows(
      _tool_rows(
          ("TOOL_STARTING", {"k": 1}),
          ("TOOL_STARTING", {"k": True}),
          ("TOOL_ERROR", {"k": True}),
          ("TOOL_COMPLETED", None),
      )
  )
  assert pairs == {2: 1, 3: 0}


def test_a_start_tied_with_an_earlier_end_row_still_pairs_with_it():
  # k1's end row sorts before its start (same timestamp), then k2 and k3
  # run one after another.
  spans = _turns(
      [
          ("TOOL_STARTING", "k1"),
          ("TOOL_COMPLETED", "k1"),
          ("TOOL_STARTING", "k2"),
          ("TOOL_COMPLETED", "k2"),
          ("TOOL_STARTING", "k3"),
          ("TOOL_COMPLETED", "k3"),
      ],
      tie=[1],
  )
  assert [s.event_type for s in spans[1:3]] == [
      "TOOL_COMPLETED",
      "TOOL_STARTING",
  ]
  assert memory_layers.pair_tool_rows(spans) == {1: 2, 4: 3, 6: 5}


def test_a_lost_end_row_does_not_shift_the_calls_of_later_turns():
  # k1's end row was never logged. Later calls are in
  # later model turns and pair as if k1 were not there.
  spans = _turns(
      [("TOOL_STARTING", "k1")],
      [("TOOL_STARTING", "k2"), ("TOOL_COMPLETED", "k2")],
      [("TOOL_STARTING", "k3"), ("TOOL_COMPLETED", "k3")],
  )
  assert memory_layers.pair_tool_rows(spans) == {4: 3, 7: 6}


def test_a_lost_end_row_inside_one_turn_uses_latency_when_logged():
  # Two calls of one turn, the first never ends. With latency_ms the end
  # row finds its own start; without it, the end row can't be told from
  # a completion of the first call, so the earliest start takes it.
  turn = [
      ("TOOL_STARTING", "k1"),
      ("TOOL_STARTING", "k2"),
      ("TOOL_COMPLETED", "k2"),
  ]
  assert memory_layers.pair_tool_rows(_turns(turn, latency=True)) == {3: 2}
  assert memory_layers.pair_tool_rows(_turns(turn)) == {3: 1}


@pytest.mark.serial
def test_a_long_run_after_a_lost_end_row_stays_fast():
  # 600 calls of one tool, one after another in one turn, after a call
  # whose end row is missing: one open group the whole way. It must not
  # run the cubic solver, and latency keeps each pair right.
  calls = [("TOOL_STARTING", "lost")]
  for n in range(600):
    calls += [("TOOL_STARTING", n), ("TOOL_COMPLETED", n)]
  spans = _turns(calls, latency=True)
  began = time.perf_counter()
  pairs = memory_layers.pair_tool_rows(spans)
  assert time.perf_counter() - began < 5
  assert pairs == {2 + 2 * n + 1: 2 + 2 * n for n in range(600)}


def test_turns_pair_on_their_own_with_lost_end_rows_and_ties():
  # Random turns of up to three save_preference calls without span ids,
  # run one after another or overlapping, some end rows lost and some
  # tied with the next start. Every end row closes a call of its own
  # turn, and a turn with every end row logged pairs exactly as it does
  # alone.
  rng = random.Random(16)
  total_ties = 0
  for _ in range(500):
    turns, complete = [], []
    for t in range(rng.randint(1, 4)):
      keys = [f"t{t}c{c}" for c in range(rng.randint(1, 3))]
      ends = {k for k in keys if rng.random() > 0.2}
      rows, waiting, started = [], list(keys), []
      while waiting or started:
        ready = waiting[:1] + started
        key = rng.choice(ready)
        if key in waiting:
          waiting.remove(key)
          rows.append(("TOOL_STARTING", key))
          if key in ends:
            started.append(key)
        else:
          started.remove(key)
          rows.append((rng.choice(["TOOL_COMPLETED", "TOOL_ERROR"]), key))
      turns.append(rows)
      complete.append(len(ends) == len(keys))
    ties = []
    spans = _turns(*turns)
    for index in range(len(spans) - 1):
      # _turns swaps the pair, so the end row sorts before the start
      # logged at the same instant, the way BigQuery orders a tie.
      if (
          spans[index].event_type == "TOOL_STARTING"
          and spans[index + 1].event_type in ("TOOL_COMPLETED", "TOOL_ERROR")
          and rng.random() < 0.5
          and (not ties or ties[-1] < index - 1)
      ):
        ties.append(index)
    total_ties += len(ties)
    spans = _turns(*turns, tie=ties)
    pairs = memory_layers.pair_tool_rows(spans)
    turn_of, t = {}, -1
    for index, span in enumerate(spans):
      if span.event_type == "LLM_RESPONSE":
        t += 1
      turn_of[index] = t
    for end, start in pairs.items():
      assert start is not None, spans
      assert turn_of[start] == turn_of[end], spans
    for t, rows in enumerate(turns):
      if not complete[t]:
        continue
      first = next(i for i in turn_of if turn_of[i] == t)
      ours = {
          end - first: (start - first if start is not None else None)
          for end, start in pairs.items()
          if turn_of[end] == t
      }
      tied_here = [i - first for i in ties if turn_of[i] == t]
      alone = memory_layers.pair_tool_rows(_turns(rows, tie=tied_here))
      assert ours == alone, spans
  assert total_ties > 0


def _timed(*rows):
  """Tool rows for ``pair_tool_rows`` with a timestamp in milliseconds.

  Each row is ``(event_type, ms)`` plus keyword-style extras in a dict:
  ``args``, ``latency`` (logged ``latency_ms``), ``agent`` (default
  planner), ``tool`` (default save_preference) and ``span`` (span id).
  """
  spans = []
  for event_type, ms, *extra in rows:
    extra = extra[0] if extra else {}
    content = {"tool": extra.get("tool", "save_preference")}
    if "args" in extra:
      content["args"] = extra["args"]
    spans.append(
        SimpleNamespace(
            event_type=event_type,
            span_id=extra.get("span"),
            agent=extra.get("agent", "planner"),
            content=content,
            timestamp=_at(2026, 1, 1) + timedelta(microseconds=ms * 1000),
            latency_ms=extra.get("latency"),
        )
    )
  return spans


def test_whole_millisecond_latency_finds_starts_under_a_millisecond_apart():
  # Two calls start 0.6 ms apart. Each end row logs its latency rounded
  # down to a whole millisecond, so the start time it implies lands a
  # little late: the first end row's is nearer the second start.
  spans = _timed(
      ("LLM_RESPONSE", 0),
      ("TOOL_STARTING", 1.0, {"args": {"k": 1}}),
      ("TOOL_STARTING", 1.6, {"args": {"k": 2}}),
      ("TOOL_COMPLETED", 11.9, {"latency": 10}),
      ("TOOL_COMPLETED", 22.0, {"latency": 20}),
  )
  assert memory_layers.pair_tool_rows(spans) == {3: 1, 4: 2}


def test_whole_millisecond_latencies_pair_every_call_within_its_window():
  # Random overlapping calls of one tool, some starting under a
  # millisecond apart, each end row logging its latency rounded down.
  # Every call pairs, and every pair fits the latency its end row logged.
  rng = random.Random(7)
  for _ in range(500):
    events, clock = [], 1.0
    for call in range(rng.randint(2, 5)):
      clock += rng.choice([0.3, 0.5, 0.6, 2, 10])
      ended = clock + rng.uniform(1, 40)
      events.append((clock, 0, call, None))
      events.append((ended, 1, call, int(ended - clock)))
    events.sort()
    spans = _timed(
        ("LLM_RESPONSE", 0),
        *(
            (
                ("TOOL_STARTING", at)
                if latency is None
                else ("TOOL_COMPLETED", at, {"latency": latency})
            )
            for at, _, _, latency in events
        ),
    )
    pairs = memory_layers.pair_tool_rows(spans)
    assert None not in pairs.values(), events
    for end, start in pairs.items():
      began = spans[end].timestamp - timedelta(
          milliseconds=spans[end].latency_ms
      )
      gap = (began - spans[start].timestamp).total_seconds() * 1000
      assert -0.1 <= gap <= 1.25, events


@pytest.mark.parametrize(
    "latency",
    [float("nan"), float("inf"), -1, 10**400],
    ids=["nan", "inf", "negative", "huge"],
)
def test_an_unusable_latency_is_ignored(latency):
  # A NaN latency among valid ones leaves the valid rows paired by theirs.
  spans = _timed(
      ("TOOL_STARTING", 10.0),
      ("TOOL_STARTING", 10.8),
      ("TOOL_STARTING", 15.0),
      ("TOOL_COMPLETED", 21.0, {"latency": 10}),
      ("TOOL_COMPLETED", 22.0, {"latency": latency}),
      ("TOOL_COMPLETED", 25.1, {"latency": 15}),
  )
  assert memory_layers.pair_tool_rows(spans) == {3: 1, 4: 2, 5: 0}
  # Alone, such a row pairs as if it logged no latency: in order.
  spans = _timed(
      ("TOOL_STARTING", 1),
      ("TOOL_STARTING", 2),
      ("TOOL_COMPLETED", 10, {"latency": latency}),
      ("TOOL_COMPLETED", 11),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 0, 3: 1}


def test_an_error_leaves_the_start_a_sibling_latency_fits():
  # Two calls with the same arguments; the second fails. The error's
  # latency fits both starts, the completion's only the first.
  spans = _timed(
      ("TOOL_STARTING", 1.1, {"args": {"k": 1}}),
      ("TOOL_STARTING", 1.6, {"args": {"k": 1}}),
      ("TOOL_ERROR", 7.9, {"args": {"k": 1}, "latency": 6}),
      ("TOOL_COMPLETED", 27.4, {"latency": 26}),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 1, 3: 0}
  # Same when the error logs no latency.
  spans = _timed(
      ("TOOL_STARTING", 1, {"args": {"k": 1}}),
      ("TOOL_STARTING", 11, {"args": {"k": 1}}),
      ("TOOL_ERROR", 20, {"args": {"k": 1}}),
      ("TOOL_COMPLETED", 31, {"latency": 30}),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 1, 3: 0}


def test_another_agents_model_call_leaves_a_group_open():
  # agent_a's two calls overlap and end after agent_b's model call; they
  # still pair as one group, so the error keeps its own arguments.
  a, b = {"agent": "agent_a"}, {"agent": "agent_b"}
  spans = _timed(
      ("TOOL_STARTING", 1, {**a, "args": A}),
      ("TOOL_STARTING", 2, {**a, "args": B}),
      ("LLM_REQUEST", 3, b),
      ("TOOL_COMPLETED", 4, a),
      ("TOOL_ERROR", 5, {**a, "args": A}),
  )
  assert memory_layers.pair_tool_rows(spans) == {3: 1, 4: 0}


def test_a_latency_claim_never_leaves_an_earlier_completion_without_a_call():
  # A large group: an untimed completion can only take the first two
  # starts, and two later end rows' latencies point at those same two.
  # One latency claim gives way so every end row still pairs.
  pad = memory_layers._SOLVER_LIMIT - 1
  spans = _timed(
      ("TOOL_STARTING", 1),
      ("TOOL_STARTING", 2),
      ("TOOL_COMPLETED", 3),
      *(("TOOL_STARTING", 4 + n) for n in range(pad)),
      ("TOOL_STARTING", 4 + pad),
      ("TOOL_COMPLETED", 20, {"latency": 19}),
      ("TOOL_COMPLETED", 21, {"latency": 19}),
      *(("TOOL_COMPLETED", 30 + n) for n in range(pad)),
  )
  pairs = memory_layers.pair_tool_rows(spans)
  assert None not in pairs.values()
  assert pairs[2] == 1 and pairs[3 + pad + 1] == 0


def test_shifting_every_timestamp_keeps_the_pairs():
  # Two calls start 0.3 ms apart; their whole-millisecond latencies imply
  # the same start time. The pairs keep the order of the rows however
  # far every timestamp is shifted.
  for shift in range(0, 5000, 7):
    at = shift / 100
    spans = _timed(
        ("TOOL_STARTING", 1.0 + at, {"tool": "run_sql"}),
        ("TOOL_STARTING", 1.3 + at, {"tool": "run_sql"}),
        ("TOOL_COMPLETED", 31.5 + at, {"tool": "run_sql", "latency": 30}),
        ("TOOL_COMPLETED", 46.5 + at, {"tool": "run_sql", "latency": 45}),
    )
    assert memory_layers.pair_tool_rows(spans) == {2: 0, 3: 1}, shift


def test_a_tie_never_reaches_past_the_agents_next_model_call():
  # The last end row of a turn, the next model call and the next turn's
  # start share a timestamp. The start belongs to the next turn.
  spans = _timed(
      ("TOOL_STARTING", 1),
      ("TOOL_STARTING", 2),
      ("TOOL_COMPLETED", 5),
      ("LLM_REQUEST", 5),
      ("TOOL_STARTING", 5),
      ("TOOL_COMPLETED", 6),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 0, 5: 4}


@pytest.mark.parametrize("latency", [1e306, 10**400], ids=["float", "int"])
def test_a_latency_too_large_to_convert_is_ignored(latency):
  span = SimpleNamespace(latency_ms=latency, timestamp=_at(2026, 1, 1))
  assert memory_layers._began(span) is None


def test_a_tie_stops_at_a_model_call_when_the_end_row_has_no_agent():
  # The last end row of a turn, the next model call and the next turn's
  # start share a timestamp; the end row logs no agent.
  a = {"agent": "agent_a"}
  spans = _timed(
      ("TOOL_STARTING", 1, a),
      ("TOOL_STARTING", 2, a),
      ("TOOL_COMPLETED", 5, {"agent": None}),
      ("LLM_REQUEST", 5, a),
      ("TOOL_STARTING", 5, a),
      ("TOOL_COMPLETED", 6, a),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 0, 5: 4}


def test_a_tie_stops_at_a_model_call_without_an_agent():
  # Same, but the model call (and the calls around it) log no agent while
  # the end row does.
  none = {"agent": None}
  spans = _timed(
      ("TOOL_STARTING", 1, none),
      ("TOOL_STARTING", 2, none),
      ("TOOL_COMPLETED", 5, {"agent": "agent_a"}),
      ("LLM_REQUEST", 5, none),
      ("TOOL_STARTING", 5, none),
      ("TOOL_COMPLETED", 6, none),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 0, 5: 4}


def test_a_tie_reaches_past_another_agents_model_call():
  # agent_a's end row sorts before its own start, with agent_b's model
  # call logged at the same instant between them. They still pair.
  a = {"agent": "agent_a"}
  spans = _timed(
      ("TOOL_COMPLETED", 5, a),
      ("LLM_REQUEST", 5, {"agent": "agent_b"}),
      ("TOOL_STARTING", 5, a),
  )
  assert memory_layers.pair_tool_rows(spans) == {0: 2}


def test_a_row_without_an_agent_pairs_with_one_that_has_it():
  spans = _timed(
      ("TOOL_STARTING", 1, {"agent": "agent_a"}),
      ("TOOL_COMPLETED", 2, {"agent": None}),
  )
  assert memory_layers.pair_tool_rows(spans) == {1: 0}


def test_an_end_row_without_latency_leaves_the_start_another_row_logs():
  # The second call ends first and logs no latency; the first call's end
  # row logs a latency that points at the first start, so it keeps it.
  spans = _timed(
      ("LLM_RESPONSE", 0),
      ("TOOL_STARTING", 1),
      ("TOOL_STARTING", 5),
      ("TOOL_COMPLETED", 10),
      ("TOOL_COMPLETED", 30, {"latency": 29}),
  )
  assert memory_layers.pair_tool_rows(spans) == {3: 2, 4: 1}


def test_an_error_with_repeated_arguments_follows_its_latency():
  # Three overlapping calls, the first and last with the same arguments;
  # the last one fails. Its latency names the last start, not the first.
  spans = _timed(
      ("LLM_RESPONSE", 0),
      ("TOOL_STARTING", 10, {"args": {"k": 0}}),
      ("TOOL_STARTING", 20, {"args": {"k": 1}}),
      ("TOOL_STARTING", 30, {"args": {"k": 0}}),
      ("TOOL_COMPLETED", 40, {"latency": 30}),
      ("TOOL_COMPLETED", 50, {"latency": 30}),
      ("TOOL_ERROR", 60, {"args": {"k": 0}, "latency": 30}),
  )
  assert memory_layers.pair_tool_rows(spans) == {4: 1, 5: 2, 6: 3}


def test_agents_calling_one_tool_without_span_ids_keep_their_own_calls():
  a, b = {"agent": "agent_a"}, {"agent": "agent_b"}
  # agent_a's call never ends; agent_b runs two calls in two turns.
  spans = _timed(
      ("TOOL_STARTING", 1, a),
      ("TOOL_STARTING", 2, b),
      ("TOOL_COMPLETED", 3, b),
      ("LLM_REQUEST", 4, b),
      ("TOOL_STARTING", 5, b),
      ("TOOL_COMPLETED", 6, b),
  )
  assert memory_layers.pair_tool_rows(spans) == {2: 1, 5: 4}
  # Both agents run the tool at once; agent_b's end row closes its own.
  both = _timed(
      ("TOOL_STARTING", 1, a),
      ("TOOL_STARTING", 2, b),
      ("TOOL_COMPLETED", 3, b),
  )
  assert memory_layers.pair_tool_rows(both) == {2: 1}
  both += _timed(("TOOL_COMPLETED", 4, a))
  assert memory_layers.pair_tool_rows(both) == {2: 1, 3: 0}


def test_a_tied_start_naming_the_tool_pairs_with_an_unnamed_end_row():
  spans = _timed(
      ("TOOL_COMPLETED", 1, {"span": "s1", "tool": None}),
      ("TOOL_STARTING", 1, {"span": "s1", "tool": "search"}),
  )
  assert memory_layers.pair_tool_rows(spans) == {0: 1}


def test_an_empty_tool_name_counts_as_no_tool_name():
  spans = _timed(
      ("TOOL_STARTING", 1, {"span": "s1", "tool": ""}),
      ("TOOL_COMPLETED", 2, {"span": "s1", "tool": "search"}),
  )
  assert memory_layers.pair_tool_rows(spans) == {1: 0}


def test_a_late_end_row_takes_a_start_an_earlier_turn_left():
  # Both calls of the first turn lose their end rows there; they arrive
  # in the next turn. The error finds its call by its arguments, and the
  # completion takes the call left.
  spans = _turns(
      [("TOOL_STARTING", "k1"), ("TOOL_STARTING", "k2")],
      [("TOOL_ERROR", "k2"), ("TOOL_COMPLETED", "k1")],
  )
  assert memory_layers.pair_tool_rows(spans) == {4: 2, 5: 1}


def test_a_late_end_row_prefers_a_start_of_its_own_tool():
  # On one span, an unnamed call and a search call are both left open at
  # the turn's end. A late search end row takes the search call.
  spans = _timed(
      ("TOOL_STARTING", 1, {"span": "s1", "tool": None}),
      ("TOOL_STARTING", 2, {"span": "s1", "tool": "search"}),
      ("LLM_RESPONSE", 3),
      ("TOOL_COMPLETED", 4, {"span": "s1", "tool": "search"}),
  )
  assert memory_layers.pair_tool_rows(spans) == {3: 1}


def test_a_large_group_still_pairs_an_error_by_its_only_matching_arguments():
  # More overlapping calls than the solver takes: the error row still
  # closes the one call with its arguments, the rest pair in order.
  size = memory_layers._SOLVER_LIMIT + 2
  rows = [("TOOL_STARTING", {"k": n}) for n in range(size)]
  rows += [("TOOL_ERROR", {"k": 5})]
  rows += [("TOOL_COMPLETED", None)] * (size - 1)
  pairs = memory_layers.pair_tool_rows(_tool_rows(*rows))
  assert pairs[size] == 5
  assert [pairs[size + 1 + n] for n in range(size - 1)] == [
      n for n in range(size) if n != 5
  ]


def test_trace_timeline_places_model_turns_and_tool_calls(ana):
  trace = next(t for t in ana["traces"] if t["trace_id"] == "inv-102")

  assert [
      (row["kind"], row["label"], row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
  ] == [
      ("model", "call: search_hotels", 300.0, 1200.0, "success"),
      ("tool", "search_hotels", 1300.0, 6303.0, "error"),
      ("model", "call: search_hotels", 6403.0, 7103.0, "success"),
      ("tool", "search_hotels", 7203.0, 8023.0, "success"),
      ("model", "answer", 8123.0, 9123.0, "success"),
  ]
  assert trace["timeline"][1]["detail"] == HOTEL_TIMEOUT
  assert trace["timeline"][1]["span_id"] == "sp-102-tool-1"
  assert trace["outcome_status"] == "answered_with_errors"
  assert trace["latency_ms"] == pytest.approx(9323.0)
  assert trace["errors"] == [HOTEL_TIMEOUT]


def test_a_tool_reported_error_is_a_failed_bar_and_a_trace_error(fixture):
  # The timeline, the tool call and the trace use the same failure rule.
  rows = copy.deepcopy(fixture.rows)
  _row(rows, "sp-103-tool-2", "TOOL_COMPLETED")["content"]["result"] = {
      "status": "error",
      "message": "Unrecognized name: cuisine",
  }

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-103")
  (bar,) = [r for r in trace["timeline"] if r["span_id"] == "sp-103-tool-2"]
  (call,) = [
      c
      for step in trace["steps"]
      for c in step["tool_calls"]
      if c["span_id"] == "sp-103-tool-2"
  ]
  assert (bar["kind"], bar["status"], bar["detail"]) == (
      "tool",
      "error",
      "Unrecognized name: cuisine",
  )
  assert (call["status"], call["error"]) == (
      "error",
      "Unrecognized name: cuisine",
  )
  assert (trace["outcome_status"], trace["errors"]) == (
      "answered_with_errors",
      ["Unrecognized name: cuisine"],
  )


def test_trace_steps_carry_tool_calls_with_short_results(ana):
  trace = next(t for t in ana["traces"] if t["trace_id"] == "inv-101")

  first, second = trace["steps"]
  assert first["action"] == "call: save_preference, save_preference"
  assert first["tool_calls"][0] == {
      "tool_name": "save_preference",
      "arguments": {"key": "diet", "value": "vegetarian"},
      "result": '{"status": "saved", "key": "diet"}',
      "status": "success",
      "duration_ms": 30,
      "error": None,
      "span_id": "sp-101-tool-1",
      "started_at": "2026-09-28T17:00:01.500Z",
  }
  assert second["tool_calls"][0]["result"].startswith('{"flights": [')


def test_long_tool_results_are_shortened_for_the_page(fixture):
  rows = copy.deepcopy(fixture.rows)
  completion = next(
      r
      for r in rows
      if r["span_id"] == "sp-101-tool-3" and r["event_type"] == "TOOL_COMPLETED"
  )
  completion["content"]["result"] = {"notes": "x" * 1000}

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")
  result = trace["steps"][1]["tool_calls"][0]["result"]
  assert len(result) == export_memory.RESULT_PREVIEW_CHARS
  assert result.endswith("...")


def test_trace_errors_are_listed_once(fixture):
  rows = copy.deepcopy(fixture.rows)
  error = next(r for r in rows if r["event_type"] == "TOOL_ERROR")
  for event_type in ("AGENT_ERROR", "INVOCATION_ERROR"):
    extra = copy.deepcopy(error)
    extra.update(event_type=event_type, content=None, span_id="sp-102-agent")
    rows.append(extra)

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-102")
  assert trace["errors"] == [HOTEL_TIMEOUT]


def test_export_is_plain_json_with_a_context_block(fixture, ana):
  export = export_memory.build_export(
      [ana],
      label="Offline synthetic fixture",
      source="synthetic fixture agent_events.json",
      exported_at="2026-10-06T16:00:00Z",
  )

  assert json.loads(json.dumps(export)) == export
  assert export["schema"] == "bqaa-agent-memory-viz/2"
  assert (export["run"], export["comparisons"]) == (None, [])
  assert ana["context"].startswith("# Memory for user u-ana")
  assert "- diet = pescatarian (since 2026-10-04T18:00:01Z" in ana["context"]


def test_cli_offline_writes_every_requested_user(tmp_path):
  out = tmp_path / "memory_export.json"

  assert (
      export_memory.main(
          ["--user-id", "u-ana", "--user-id", "u-ben", "--out", str(out)]
      )
      == 0
  )

  export = json.loads(out.read_text("utf-8"))
  assert [u["user_id"] for u in export["users"]] == ["u-ana", "u-ben"]
  assert export["label"] == "Offline synthetic fixture"
  ben = export["users"][1]
  assert [p["preference"] for p in ben["preferences"]] == ["vegan"]
  assert "pescatarian" not in json.dumps(ben)


@pytest.mark.parametrize(
    "extra,expected_source",
    [
        ([], "<project>.my_dataset.agent_events"),
        (["--show-project"], "my-project.my_dataset.agent_events"),
    ],
)
def test_cli_live_mode_labels_the_table(
    fixture, tmp_path, extra, expected_source
):
  out = tmp_path / "memory_export.json"
  argv = [
      "--project-id",
      "my-project",
      "--dataset-id",
      "my_dataset",
      "--user-id",
      "u-ana",
      "--now",
      "2026-10-06T16:00:00Z",
      "--out",
      str(out),
      *extra,
  ]

  assert (
      export_memory.main(
          argv, bq_client=offline_bigquery.OfflineBigQueryClient(fixture.rows)
      )
      == 0
  )

  export = json.loads(out.read_text("utf-8"))
  assert export["source"] == expected_source
  assert export["label"] == "BigQuery read"
  assert [s["session_id"] for s in export["users"][0]["sessions"]] == [
      "s-101",
      "s-102",
      "s-103",
      "s-104",
  ]


# ---- streamed model calls ----------------------------------------------------

# google-adk 2.11 writes these only on a terminal (non-partial) LLM_RESPONSE.
TERMINAL_MARKERS = ("cache_type", "finish_reason")


def _row(rows, span_id, event_type):
  return next(
      r
      for r in rows
      if r["span_id"] == span_id and r["event_type"] == event_type
  )


def _fragment(row, text, at):
  """A streaming chunk of ``row``'s model call: same span, no terminal marker."""
  chunk = copy.deepcopy(row)
  chunk["timestamp"] = at
  chunk["content"] = {"response": f"text: '{text}'"}
  for key in TERMINAL_MARKERS:
    chunk["attributes"].pop(key)
  return chunk


def _row_where(rows, tool, event_type, key):
  """The inv-101 row of a tool call, found by the key it saves."""
  return next(
      r
      for r in rows
      if r["invocation_id"] == "inv-101"
      and r["event_type"] == event_type
      and r["content"].get("tool") == tool
      and key
      in (
          r["content"].get("args", {}).get("key"),
          (r["content"].get("result") or {}).get("key"),
      )
  )


def _at(*args):
  return datetime(*args, tzinfo=timezone.utc)


def test_timeline_has_one_row_per_streamed_model_call(fixture):
  rows = copy.deepcopy(fixture.rows)
  final = _row(rows, "sp-101-llm-3", "LLM_RESPONSE")
  rows += [
      _fragment(
          final, "Saved: vegetarian, ", _at(2026, 9, 28, 17, 0, 3, 900000)
      ),
      _fragment(
          final, "window seat. DM101", _at(2026, 9, 28, 17, 0, 4, 200000)
      ),
  ]

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-101")
  assert [
      (row["label"], row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
      if row["kind"] == "model"
  ] == [
      ("call: save_preference, save_preference", 300.0, 1400.0, "success"),
      ("call: search_flights", 1680.0, 2480.0, "success"),
      ("answer", 3280.0, 4480.0, "success"),
  ]
  assert trace["llm_calls"] == 3


def test_an_interrupted_stream_exports_as_incomplete(fixture):
  rows = copy.deepcopy(fixture.rows)
  request = copy.deepcopy(_row(rows, "sp-103-llm-1", "LLM_REQUEST"))
  chunk = _fragment(
      _row(rows, "sp-103-llm-2", "LLM_RESPONSE"),
      "Dotonbori",
      _at(2026, 10, 6, 15, 59, 51),
  )
  for row, at in (
      (request, _at(2026, 10, 6, 15, 59, 50, 300000)),
      (chunk, None),
  ):
    row.update(
        session_id="s-104",
        invocation_id="inv-104",
        trace_id="t-104",
        span_id="sp-104-llm-1",
        parent_span_id="sp-104-agent",
    )
    if at is not None:
      row["timestamp"] = at
  rows += [request, chunk]

  export = export_memory.build_user_export(_memory(rows))

  session = next(s for s in export["sessions"] if s["session_id"] == "s-104")
  assert [
      (m["role"], m["content"], m["complete"]) for m in session["messages"]
  ] == [
      (
          "user",
          "Find a restaurant in Osaka for dinner that fits my diet.",
          True,
      ),
      ("assistant", "Dotonbori", False),
  ]
  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-104")
  assert [
      (row["label"], row["start_ms"], row["end_ms"], row["status"])
      for row in trace["timeline"]
  ] == [("reply", 300.0, 1000.0, "incomplete")]
  assert (trace["outcome_status"], trace["outcome_span_id"]) == (
      "unanswered",
      None,
  )


def test_answered_traces_name_the_span_of_their_answer(ana):
  assert [(t["trace_id"], t["outcome_span_id"]) for t in ana["traces"]] == [
      ("inv-101", "sp-101-llm-3"),
      ("inv-102", "sp-102-llm-3"),
      ("inv-103", "sp-103-llm-2"),
      ("inv-104", None),
  ]


# ---- recalled memory, session state, facts, comparisons and run totals -----


def _with_recall(fixture):
  """s-103's restaurant search, renamed into a recall that cites s-101/2."""
  rows = copy.deepcopy(fixture.rows)
  memory_text = (
      "# Memory for user u-ana\n"
      "- diet = vegetarian [s-101/sp-101-agent]\n"
      "- Kyoto (LOCATION): 2 tool calls [+1 earlier, s-102/sp-102-tool-2]\n"
      "- dinner on 2026/10/15 [unknown/x]"
  )
  for row in rows:
    if row["span_id"] == "sp-103-tool-2":
      row["content"]["tool"] = "recall_memory"
      row["content"]["args"] = {"request": "dinner in Kyoto"}
      if row["event_type"] == "TOOL_COMPLETED":
        row["content"]["result"] = {"memory": memory_text}
  return rows, memory_text


def test_traces_carry_the_memory_their_recall_returned(fixture):
  rows, memory_text = _with_recall(fixture)

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-103")
  session = next(s for s in export["sessions"] if s["session_id"] == "s-103")
  assert trace["recall"] == {
      "text": memory_text,
      "sessions": ["s-101", "s-102"],
  }
  assert session["recalled_sessions"] == ["s-101", "s-102"]
  assert all(
      t["recall"] is None
      for t in export["traces"]
      if t["trace_id"] != "inv-103"
  )


def test_recalled_sessions_keeps_known_earlier_sessions_in_order():
  text = (
      "[s-2/sp-1] [+3 earlier, s-1/sp-9, s-2/sp-4] 10/20 [s-3/sp-2]"
      " [elsewhere/sp-5]"
  )

  assert export_memory.recalled_sessions(
      text, {"s-1", "s-2", "s-3"}, current="s-3"
  ) == ["s-2", "s-1"]


def test_traces_count_their_sql_queries_and_failures(fixture):
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["span_id"] in ("sp-102-tool-1", "sp-102-tool-2"):
      row["content"]["tool"] = "run_sql"

  export = export_memory.build_user_export(_memory(rows))

  trace = next(t for t in export["traces"] if t["trace_id"] == "inv-102")
  assert (
      trace["tool_call_count"],
      trace["sql_queries"],
      trace["sql_errors"],
  ) == (
      2,
      2,
      1,
  )


def test_sessions_export_their_logged_state_and_the_analyst_name(fixture):
  rows = copy.deepcopy(fixture.rows)
  for row in rows:
    if row["session_id"] == "s-102":
      row["attributes"]["session_metadata"] = {
          "state": {"sim_day": 2, "analyst_name": "Ana Lima", "user:x": "y"}
      }

  export = export_memory.build_user_export(_memory(rows))

  states = {s["session_id"]: s["state"] for s in export["sessions"]}
  assert states["s-102"] == {"sim_day": 2, "analyst_name": "Ana Lima"}
  assert states["s-101"] == {}
  assert export["name"] == "Ana Lima"


def test_facts_are_exported_with_the_row_they_came_from(fixture):
  client = Client(
      project_id="offline-demo",
      dataset_id="agent_analytics",
      verify_schema=False,
      bq_client=offline_bigquery.OfflineBigQueryClient(fixture.rows),
  )
  fact = memory_layers.Fact(
      "Ana",
      "PERSON",
      "follows_diet",
      "pescatarian",
      "VALUE",
      "Ana is pescatarian.",
      "s-103",
      "sp-103-inv",
      _at(2026, 10, 4, 18, 0, 0, 100000),
  )
  memory = memory_layers.load_user_memory(client, "u-ana", facts=[fact])

  export = export_memory.build_user_export(memory)

  assert export["facts"] == [
      {
          "subject": "Ana",
          "subject_type": "PERSON",
          "predicate": "follows_diet",
          "object": "pescatarian",
          "object_type": "VALUE",
          "statement": "Ana is pescatarian.",
          "session_id": "s-103",
          "span_id": "sp-103-inv",
          "observed_at": "2026-10-04T18:00:00.100Z",
      }
  ]


RECORD = {
    "label": "Recorded live run: TheLook analyst week",
    "model": "gemini-x",
    "run_tag": "t",
    "days": [{"number": 1, "date": "2026-10-01", "weekday": "Thursday"}],
    "analysts": [
        {"user_id": "u-ana", "name": "Ana Lima", "role": "r"},
        {"user_id": "u-ben", "name": "Ben", "role": "r"},
    ],
    "sessions": [
        {
            "session_id": "s-103",
            "user_id": "u-ana",
            "memory": "on",
            "turns": [{}],
        },
        {
            "session_id": "s-101",
            "user_id": "u-ana",
            "memory": "on",
            "turns": [{}, {}],
        },
        {
            "session_id": "s-201",
            "user_id": "u-ben",
            "memory": "off",
            "turns": [{}],
        },
    ],
    "comparisons": [
        {
            "user_id": "u-ana",
            "day": 1,
            "question": "Dinner that fits my diet?",
            "with_memory": "s-103",
            "without_memory": "s-201",
        }
    ],
    "consolidation": [{"day": 1, "extraction": {"messages": 3, "facts": 2}}],
    "row_counts": [{"row_count": 20}, {"row_count": 5}],
    "usage": [{"model_calls": 7}, {"model_calls": 2}],
}


def test_comparisons_summarize_the_first_turn_of_both_sessions(fixture):
  memories = {
      "u-ana": _memory(fixture.rows, "u-ana"),
      "u-ben": _memory(fixture.rows, "u-ben"),
  }

  (pair,) = export_memory.build_comparisons(
      RECORD, memories, {"u-ana": "Ana Lima"}
  )

  assert (pair["name"], pair["day"], pair["question"]) == (
      "Ana Lima",
      1,
      "Dinner that fits my diet?",
  )
  assert pair["with_memory"]["session_id"] == "s-103"
  assert pair["with_memory"]["tool_calls"] == [
      "save_preference",
      "find_restaurants",
  ]
  assert pair["with_memory"]["answer"].startswith(
      "Updated your diet to pescatarian."
  )
  assert pair["without_memory"]["session_id"] == "s-201"
  assert pair["without_memory"]["outcome_status"] == "answered"
  assert (
      pair["without_memory"]["sql_queries"],
      pair["with_memory"]["recalled_sessions"],
  ) == (0, [])
  assert pair["without_memory"]["memory_table_reads"] == []
  assert pair["control_read_memory"] is False


def test_comparisons_skip_pairs_whose_memory_was_not_loaded(fixture):
  memories = {"u-ana": _memory(fixture.rows, "u-ana")}

  assert export_memory.build_comparisons(RECORD, memories, {}) == []


def _sql_call(sql, purpose):
  return memory_layers.ToolCall(
      tool_name="run_sql",
      arguments={"purpose": purpose, "sql": sql},
      result=None,
      status="success",
      duration_ms=None,
      error=None,
      session_id="s-ctl",
      span_id=f"span-{purpose}",
      started_at=datetime(2026, 10, 7, tzinfo=timezone.utc),
  )


REFUSED = (
    "Only tables in bigquery-public-data.thelook_ecommerce can be read here,"
    " not p.d.analyst_memory_items."
)


def test_memory_table_reads_are_the_sql_calls_that_name_the_memory_dataset():
  dataset = "bqaa_agent_memory_demo"
  refused = dataclasses.replace(
      _sql_call(f"SELECT * FROM `{dataset}.analyst_memory_items`", "refused"),
      status="error",
      error=REFUSED,
  )
  calls = [
      refused,
      _sql_call(f"SELECT * FROM `{dataset}.analyst_memory_items`", "items"),
      _sql_call(
          f"SELECT * FROM `p.{dataset}.INFORMATION_SCHEMA.TABLES`", "tables"
      ),
      _sql_call(
          "SELECT 1 FROM `bigquery-public-data.thelook_ecommerce.orders`",
          "orders",
      ),
      _sql_call(f"SELECT * FROM `{dataset}_backup.t`", "another dataset"),
      dataclasses.replace(
          _sql_call(dataset, "not sql"), tool_name="describe_table"
      ),
  ]

  reads = export_memory.memory_table_reads(calls, dataset)

  assert [(r["purpose"], r["span_id"]) for r in reads] == [
      ("items", "span-items"),
      ("tables", "span-tables"),
  ]
  assert reads[0]["sql"] == f"SELECT * FROM `{dataset}.analyst_memory_items`"
  assert export_memory.memory_table_reads(calls, None) == []
  # A query the guard refused named the dataset but read nothing.
  assert export_memory.memory_table_attempts(calls, dataset) == [
      {
          "purpose": "refused",
          "sql": f"SELECT * FROM `{dataset}.analyst_memory_items`",
          "span_id": "span-refused",
          "error": REFUSED,
      }
  ]


def _control_queries_memory(rows, result):
  """The control's restaurant search becomes a query of the memory dataset."""
  _row(rows, "sp-201-llm-1", "LLM_RESPONSE")["content"][
      "response"
  ] = "call: save_preference | call: run_sql"
  _row(rows, "sp-201-tool-2", "TOOL_STARTING")["content"] = {
      "tool": "run_sql",
      "args": {
          "purpose": "Look for what is known about this user",
          "sql": "SELECT * FROM `p.d.analyst_memory_items`",
      },
  }
  _row(rows, "sp-201-tool-2", "TOOL_COMPLETED")["content"] = {
      "tool": "run_sql",
      "result": result,
  }


@pytest.mark.parametrize(
    "result, read",
    [
        ({"status": "ok", "rows": [{"statement": "Ana is vegetarian."}]}, True),
        ({"status": "error", "message": REFUSED}, False),
    ],
    ids=["returned-rows", "refused"],
)
def test_a_control_is_flawed_only_if_its_memory_query_returned_rows(
    fixture, result, read
):
  rows = copy.deepcopy(fixture.rows)
  _control_queries_memory(rows, result)
  memories = {
      "u-ana": _memory(rows, "u-ana"),
      "u-ben": _memory(rows, "u-ben"),
  }

  (pair,) = export_memory.build_comparisons(
      RECORD, memories, {}, memory_dataset="d"
  )

  side = pair["without_memory"]
  assert side["tool_calls"] == ["save_preference", "run_sql"]
  assert pair["control_read_memory"] is read
  assert [q["purpose"] for q in side["memory_table_reads"]] == (
      ["Look for what is known about this user"] if read else []
  )
  assert [q.get("error") for q in side["memory_table_attempts"]] == (
      [] if read else [REFUSED]
  )


def test_hide_project_rewrites_only_the_project_in_memory_table_reads():
  sql = "SELECT p.x FROM `my-proj.d.items` p JOIN `my-proj-2.d.t` USING (x)"
  pairs = [
      {
          "with_memory": None,
          "without_memory": {
              "memory_table_reads": [{"sql": sql}, {"sql": None}]
          },
      }
  ]

  export_memory.hide_project(pairs, "my-proj")

  assert pairs[0]["without_memory"]["memory_table_reads"] == [
      {
          "sql": (
              "SELECT p.x FROM `<project>.d.items` p JOIN `my-proj-2.d.t`"
              " USING (x)"
          )
      },
      {"sql": None},
  ]


def test_run_totals_come_from_the_record_and_the_export(fixture, ana):
  run = export_memory.build_run(RECORD, [ana])

  assert (run["model"], run["days"], run["consolidation"]) == (
      "gemini-x",
      RECORD["days"],
      [{"day": 1, "messages": 3, "facts": 2}],
  )
  assert run["totals"] == {
      "analysts": 2,
      "sessions": 2,
      "control_sessions": 1,
      "turns": 3,
      "rows": 25,
      "model_calls": 9,
      "tool_calls": sum(t["tool_call_count"] for t in ana["traces"]),
      "sql_queries": 0,
      "sql_errors": 0,
      "recalls": 0,
      "facts": 0,
      "entities": len(ana["entities"]),
      "preference_versions": len(ana["preferences"]),
  }


class _LiveFake:
  """list_traces from the fixture; consolidation reads from canned rows."""

  def __init__(self, rows, items):
    self._traces = offline_bigquery.OfflineBigQueryClient(rows)
    self._items = items
    self.item_queries = []

  def query(self, sql, job_config=None, **kwargs):
    if "_memory_items`" in sql:
      self.item_queries.append([p.value for p in job_config.query_parameters])
      return SimpleNamespace(result=lambda: self._items)
    return self._traces.query(sql, job_config=job_config, **kwargs)


def test_cli_live_reads_extracted_items_and_the_run_record(fixture, tmp_path):
  record = tmp_path / "live_run.json"
  record.write_text(json.dumps(RECORD), encoding="utf-8")
  items = [
      {
          "kind": "fact",
          "session_id": "s-101",
          "span_id": "sp-101-inv",
          "observed_at": "2026-09-28T17:00:00Z",
          "subject": "Ana",
          "subject_type": "PERSON",
          "predicate": "follows_diet",
          "object": "vegetarian",
          "object_type": "VALUE",
          "statement": "Ana is vegetarian.",
      }
  ]
  fake = _LiveFake(fixture.rows, items)
  out = tmp_path / "export.json"

  code = export_memory.main(
      [
          "--project-id",
          "p",
          "--dataset-id",
          "d",
          "--memory-tables",
          "analyst_",
          "--run-record",
          str(record),
          "--now",
          "2026-10-06T16:00:00Z",
          "--out",
          str(out),
      ],
      bq_client=fake,
  )

  export = json.loads(out.read_text())
  assert code == 0
  assert export["label"] == "Recorded live run: TheLook analyst week"
  assert [u["user_id"] for u in export["users"]] == ["u-ana", "u-ben"]
  assert [f["statement"] for f in export["users"][0]["facts"]] == [
      "Ana is vegetarian."
  ]
  assert fake.item_queries == [["u-ana"], ["u-ben"], ["u-ben"]]
  assert len(export["comparisons"]) == 1
  assert export["run"]["totals"]["facts"] == 2


def test_cli_rejects_memory_tables_offline(capsys):
  with pytest.raises(SystemExit):
    export_memory.main(["--memory-tables", "analyst_"])

  assert "need --project-id" in capsys.readouterr().err


class _Ancestors(HTMLParser):
  """Records the open elements around the element with a given id."""

  VOID = {"meta", "link", "br", "img", "input", "hr", "source", "wbr"}

  def __init__(self, element_id):
    super().__init__()
    self._id = element_id
    self._open = []
    self.ancestors = None

  def handle_starttag(self, tag, attrs):
    attrs = dict(attrs)
    if attrs.get("id") == self._id:
      self.ancestors = list(self._open)
    if tag not in self.VOID:
      self._open.append(attrs)

  def handle_endtag(self, tag):
    if tag not in self.VOID:
      self._open.pop()


def test_the_tooltip_takes_the_theme_and_survives_a_load_error():
  # The theme's colors are custom properties on .viz-root, and the notice
  # for a failed load replaces the children of #app.
  parser = _Ancestors("tooltip")
  parser.feed((EXAMPLE_DIR / "viz" / "index.html").read_text("utf-8"))

  classes = [a.get("class", "") for a in parser.ancestors]
  ids = [a.get("id") for a in parser.ancestors]
  assert "viz-root" in " ".join(classes).split()
  assert "app" not in ids


def test_the_committed_export_matches_the_committed_run_record():
  export = json.loads(
      (EXAMPLE_DIR / "viz" / "data" / "memory_export.json").read_text("utf-8")
  )
  record = json.loads(
      (EXAMPLE_DIR / "recorded_run" / "live_run.json").read_text("utf-8")
  )
  memory_sessions = [s for s in record["sessions"] if s["memory"] == "on"]

  assert export["schema"] == export_memory.SCHEMA
  assert "test-project" not in json.dumps(export)  # shown as <project>
  assert [u["user_id"] for u in export["users"]] == [
      a["user_id"] for a in record["analysts"]
  ]
  assert sorted(
      s["session_id"] for u in export["users"] for s in u["sessions"]
  ) == sorted(s["session_id"] for s in memory_sessions)
  assert [
      (c["with_memory"]["session_id"], c["without_memory"]["session_id"])
      for c in export["comparisons"]
  ] == [(c["with_memory"], c["without_memory"]) for c in record["comparisons"]]
  assert export["run"]["totals"]["sessions"] == len(memory_sessions)
  assert export["run"]["totals"]["rows"] == sum(
      r["row_count"] for r in record["row_counts"]
  )
  # Each tool bar has its call's status, and an answered trace with a
  # failed call is "answered with errors".
  for user in export["users"]:
    for trace in user["traces"]:
      calls = [c for step in trace["steps"] for c in step["tool_calls"]]
      bars = {r["span_id"]: r for r in trace["timeline"] if r["kind"] == "tool"}
      assert {c["span_id"]: c["status"] for c in calls} == {
          span: bar["status"] for span, bar in bars.items()
      }
      failed = [c["error"] for c in calls if c["status"] == "error"]
      assert all(error in trace["errors"] for error in failed)
      if failed and trace["outcome_status"] != "unanswered":
        assert trace["outcome_status"] == "answered_with_errors"
  # Flagged exactly when the run without memory read the memory dataset:
  # a query of it that returned rows. Failed queries are only listed.
  for pair in export["comparisons"]:
    assert pair["control_read_memory"] == bool(
        pair["without_memory"]["memory_table_reads"]
    )
    assert all(
        "error" not in q for q in pair["without_memory"]["memory_table_reads"]
    )
    assert all(
        q.get("error") for q in pair["without_memory"]["memory_table_attempts"]
    )
    assert pair["with_memory"]["memory_table_reads"] == []
    assert pair["with_memory"]["memory_table_attempts"] == []
