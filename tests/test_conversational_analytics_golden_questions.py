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

"""Run the curated view and golden questions offline, using SQLite."""

import contextlib
import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

import pytest

from bigquery_agent_analytics.event_semantics import ERROR_SQL_PREDICATE

_ROOT = Path(__file__).resolve().parents[1]
_ASSET_DIR = _ROOT / "dashboards/conversational_analytics"
_ASSET = json.loads(
    (_ASSET_DIR / "golden_questions.json").read_text(encoding="utf-8")
)
_VIEW_SQL = (_ASSET_DIR / "sql/curated_events_v1.sql.tmpl").read_text(
    encoding="utf-8"
)
_VIEW_HEADER, _VIEW_QUERY = _VIEW_SQL.split("\nAS\n")
# Adding a column here exposes it to everyone who can query the data agent.
_VIEW_COLUMNS = [
    "timestamp",
    "event_type",
    "agent",
    "session_key",
    "call_key",
    "is_error",
    "tool",
    "pause_kind",
    "model",
    "model_version",
    "prompt_tokens",
    "completion_tokens",
    "thinking_tokens",
    "provider_total_tokens",
    "total_ms",
    "time_to_first_token_ms",
]
# The only event types on which the view shows a tool name, a pause kind, or
# a model name.
_TOOL_EVENTS = ("TOOL_STARTING", "TOOL_COMPLETED", "TOOL_PAUSED", "TOOL_ERROR")
_PAUSE_EVENTS = ("TOOL_PAUSED", "TOOL_COMPLETED")
_LLM_EVENTS = ("LLM_REQUEST", "LLM_RESPONSE", "LLM_ERROR")
_QUESTIONS = {q["id"]: q for q in _ASSET["questions"]}
_WINDOW = {k: _ASSET["fixture"][k] for k in ("start_time", "end_time")}
_EVENTS = [
    json.loads(line)
    for line in (_ASSET_DIR / _ASSET["fixture"]["path"])
    .read_text(encoding="utf-8")
    .splitlines()
]
_COLUMNS = (
    "timestamp",
    "event_type",
    "agent",
    "session_id",
    "user_id",
    "trace_id",
    "span_id",
    "status",
    "error_message",
    "attributes",
    "content",
    "latency_ms",
)
_JSON_COLUMNS = ("attributes", "content", "latency_ms")


def _json_value(document, path):
  """Returns a JSON scalar as text, or None, as GoogleSQL JSON_VALUE does."""
  value = json.loads(document) if document is not None else None
  for key in path.removeprefix("$.").split("."):
    value = value.get(key) if isinstance(value, dict) else None
  if value is None or isinstance(value, (dict, list)):
    return None
  return value if isinstance(value, str) else json.dumps(value)


def _safe_cast(convert):
  def cast(value):
    try:
      return convert(value)
    except (TypeError, ValueError):
      return None

  return cast


def _utc(timestamp):
  """Returns fixed-width UTC text, so that text order is time order."""
  parsed = datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
  return parsed.astimezone(datetime.timezone.utc).strftime(
      "%Y-%m-%dT%H:%M:%S.%fZ"
  )


def _null_safe(function):
  """Returns NULL when any argument is NULL, as GoogleSQL functions do."""

  def call(*args):
    return None if None in args else function(*args)

  return call


def _date_array(start, end):
  # The end is the day of end_time minus one microsecond.
  first = datetime.datetime.fromisoformat(start.replace("Z", "+00:00"))
  last = datetime.datetime.fromisoformat(end.replace("Z", "+00:00"))
  last -= datetime.timedelta(microseconds=1)
  days = (last.date() - first.date()).days + 1
  return json.dumps(
      [str(first.date() + datetime.timedelta(days=n)) for n in range(days)]
  )


class _Percentile:
  """Nearest-rank percentile that ignores NULLs."""

  def __init__(self):
    self.values = []
    self.percent = 0

  def step(self, value, percent):
    self.percent = percent
    if value is not None:
      self.values.append(value)

  def finalize(self):
    if not self.values:
      return None
    rank = max(1, math.ceil(len(self.values) * self.percent / 100))
    return sorted(self.values)[rank - 1]


def _to_sqlite(sql):
  """Rewrites only the GoogleSQL syntax that SQLite cannot parse."""
  sql = sql.replace(f"`{_ASSET['source_view']}`", "curated_events")
  sql = sql.replace("`{{PROJECT}}.{{DATASET}}.{{TABLE}}`", "agent_events")
  sql = re.sub(
      r"SAFE_CAST\((JSON_VALUE\([^()]*\)) AS (INT64|FLOAT64)\)",
      r"SAFE_\2(\1)",
      sql,
  )
  sql = re.sub(
      r"APPROX_QUANTILES\((\w+), 100\)\[SAFE_OFFSET\((\d+)\)\]",
      r"PERCENTILE_NR(\1, \2)",
      sql,
  )
  sql = sql.replace(
      "UNNEST(GENERATE_DATE_ARRAY(DATE(@start_time, 'UTC'), "
      "DATE(TIMESTAMP_SUB(@end_time, INTERVAL 1 MICROSECOND), 'UTC'))) AS day",
      "(SELECT value AS day FROM json_each(DATE_ARRAY(@start_time, @end_time)))",
  )
  sql = sql.replace("DATE(timestamp, 'UTC')", "DATE(timestamp)")
  sql = re.sub(r"COUNTIF\(([^()]*)\)", r"COUNT(CASE WHEN \1 THEN 1 END)", sql)
  # SQLite before 3.48 only knows this function as IIF.
  sql = re.sub(r"\bIF\(", "IIF(", sql)
  return sql.replace("UNNEST(@prices)", "prices")


def _run(question, events=None, prices=None, sql=None, window=None):
  if prices is None:
    prices = [
        price
        for parameter in question["extra_parameters"]
        for price in parameter["synthetic_value"]
    ]
  with contextlib.closing(sqlite3.connect(":memory:")) as db:
    db.create_function(
        "ENDS_WITH",
        2,
        _null_safe(str.endswith),
    )
    db.create_function("JSON_VALUE", 2, _json_value)
    db.create_function("SAFE_INT64", 1, _safe_cast(int))
    db.create_function("SAFE_FLOAT64", 1, _safe_cast(float))
    db.create_function(
        "SAFE_DIVIDE", 2, _null_safe(lambda a, b: a / b if b else None)
    )
    db.create_function("CONCAT", -1, _null_safe(lambda *parts: "".join(parts)))
    db.create_function(
        "SHA256", 1, _null_safe(lambda s: hashlib.sha256(s.encode()).digest())
    )
    db.create_function("TO_HEX", 1, _null_safe(bytes.hex))
    db.create_function("IS_INF", 1, _null_safe(math.isinf))
    db.create_function("DATE_ARRAY", 2, _date_array)
    db.create_aggregate("PERCENTILE_NR", 2, _Percentile)
    db.execute(f"CREATE TABLE agent_events ({', '.join(_COLUMNS)})")
    for event in _EVENTS if events is None else events:
      event = {**event, "timestamp": _utc(event["timestamp"])}
      row = [
          json.dumps(event[c])
          if c in _JSON_COLUMNS and event.get(c) is not None
          else event.get(c)
          for c in _COLUMNS
      ]
      db.execute(
          f"INSERT INTO agent_events VALUES ({','.join('?' * len(row))})", row
      )
    db.execute(f"CREATE VIEW curated_events AS {_to_sqlite(_VIEW_QUERY)}")
    db.execute(
        "CREATE TABLE prices "
        "(model, input_usd_per_million, output_usd_per_million)"
    )
    db.executemany(
        "INSERT INTO prices VALUES "
        "(:model, :input_usd_per_million, :output_usd_per_million)",
        prices,
    )
    bounds = {k: _utc(v) for k, v in (window or _WINDOW).items()}
    cursor = db.execute(_to_sqlite(sql or "\n".join(question["sql"])), bounds)
    columns = [column[0] for column in cursor.description]
    return columns, [list(row) for row in cursor.fetchall()]


def _rows(question_id, **kwargs):
  columns, rows = _run(_QUESTIONS[question_id], **kwargs)
  return [dict(zip(columns, row)) for row in rows]


def _view_rows(events=None):
  columns, rows = _run(
      {"extra_parameters": []},
      events=events,
      sql="SELECT * FROM curated_events",
  )
  return [dict(zip(columns, row)) for row in rows]


def _response(at="2026-01-01T00:00:00Z", span="a", **fields):
  return {
      "timestamp": at,
      "event_type": "LLM_RESPONSE",
      "trace_id": "t",
      "span_id": span,
      **fields,
  }


@pytest.fixture(params=_QUESTIONS.values(), ids=lambda q: q["id"])
def question(request):
  return request.param


def test_asset_covers_ten_unique_questions():
  assert len(_ASSET["questions"]) == len(_QUESTIONS) == 10
  assert {q["category"] for q in _ASSET["questions"]} == {
      "errors",
      "latency",
      "tokens",
      "cost",
  }


def test_expected_result(question):
  columns, rows = _run(question)
  assert columns == question["expected"]["columns"]
  assert rows == question["expected"]["rows"]


def test_empty_window_returns_no_false_values(question):
  _, rows = _run(question, events=[])
  if question["id"] == "error_event_rate":
    assert rows == [[0, 0, None]]
  elif question["id"] == "daily_errors":
    assert [row[1:] for row in rows] == [[0, 0]] * 3
  else:
    assert rows == []


def test_query_is_bounded_and_uses_declared_parameters(question):
  sql = "\n".join(question["sql"])
  # Every read of the view needs its own partition filter.
  assert sql.count(f"FROM `{_ASSET['source_view']}`") == 1
  assert sql.count(_ASSET["source_view"]) == 1
  assert "timestamp >= @start_time AND timestamp < @end_time" in sql
  declared = _ASSET["parameters"] + question["extra_parameters"]
  assert set(re.findall(r"@(\w+)", sql)) == {p["name"] for p in declared}
  # bq query "$(cat ...)" can interpret a leading SQL comment as a flag.
  assert not sql.startswith("--")


def test_glossary_terms_exist_and_are_all_used():
  used = {t for q in _ASSET["questions"] for t in q["glossary_terms"]}
  assert used == set(_ASSET["glossary"])


def test_view_exposes_only_the_allowed_columns():
  declared = re.findall(r"^  (\w+) OPTIONS \(", _VIEW_HEADER, re.MULTILINE)
  # BigQuery matches the two lists by position, so the order matters too.
  assert declared == _VIEW_COLUMNS
  assert list(_view_rows()[0]) == _VIEW_COLUMNS


def test_view_statement_has_the_expected_structure():
  # bq query "$(cat ...)" can interpret a leading SQL comment as a flag.
  assert not _VIEW_SQL.startswith("--")
  statement = re.sub(r"\A/\*.*?\*/\n", "", _VIEW_HEADER, flags=re.DOTALL)
  first, *columns, last = statement.split("\n")
  # The view goes in its own dataset, so that it can be shared without the
  # raw table.
  assert first == (
      "CREATE OR REPLACE VIEW"
      " `{{PROJECT}}.{{VIEW_DATASET}}.curated_events_v1` ("
  )
  assert last == ")"
  # Every column has a description, and a comma unless it is the last one.
  assert len(columns) == len(_VIEW_COLUMNS)
  commas = [","] * (len(_VIEW_COLUMNS) - 1) + [""]
  for line, name, comma in zip(columns, _VIEW_COLUMNS, commas):
    assert re.fullmatch(
        rf'  {name} OPTIONS \(description = "[^"]+"\){comma}', line
    )
  assert _VIEW_QUERY.startswith("SELECT\n")
  assert _VIEW_QUERY.endswith("\nFROM `{{PROJECT}}.{{DATASET}}.{{TABLE}}`\n")
  assert set(re.findall(r"\{\{(\w+)\}\}", _VIEW_SQL)) == {
      "PROJECT",
      "VIEW_DATASET",
      "DATASET",
      "TABLE",
  }


@pytest.mark.parametrize(
    "event_type",
    [
        "USER_MESSAGE_RECEIVED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "LLM_ERROR",
        "TOOL_STARTING",
        "TOOL_COMPLETED",
        "TOOL_PAUSED",
        "TOOL_ERROR",
        "CUSTOM_EVENT",
        None,
    ],
)
def test_view_does_not_leak_private_values(event_type):
  secret = "PRIVATE"
  content = {k: secret for k in ("text", "prompt", "response", "args")}
  content["usage"] = {k: secret for k in ("prompt", "completion", "total")}
  adk = {"function_call_id": secret}
  attributes = {"custom_tags": secret, "input_tokens": secret, "adk": adk}
  if event_type not in _TOOL_EVENTS:
    content["tool"] = secret
  if event_type not in _PAUSE_EVENTS:
    adk["pause_kind"] = secret
  if event_type not in _LLM_EVENTS:
    attributes.update(model=secret, model_version=secret)
  event = {
      "timestamp": "2026-01-01T00:00:00Z",
      "event_type": event_type,
      "agent": "planner",
      "content": content,
      "attributes": attributes,
      "latency_ms": {"total_ms": secret, "note": secret},
  }
  for column in (
      "session_id",
      "user_id",
      "trace_id",
      "span_id",
      "status",
      "error_message",
  ):
    event[column] = secret
  (row,) = _view_rows([event])
  assert secret not in json.dumps(row)


@pytest.mark.parametrize(
    "event_type",
    [*_TOOL_EVENTS, *_LLM_EVENTS, "USER_MESSAGE_RECEIVED", None],
)
def test_view_shows_names_only_on_their_event_types(event_type):
  event = {
      "timestamp": "2026-01-01T00:00:00Z",
      "event_type": event_type,
      "content": {"tool": " search "},
      "attributes": {
          "adk": {"pause_kind": " tool "},
          "model": " m ",
          "model_version": " v ",
      },
  }
  (row,) = _view_rows([event])
  assert row["tool"] == ("search" if event_type in _TOOL_EVENTS else None)
  assert row["pause_kind"] == ("tool" if event_type in _PAUSE_EVENTS else None)
  assert row["model"] == ("m" if event_type in _LLM_EVENTS else None)
  assert row["model_version"] == ("v" if event_type in _LLM_EVENTS else None)


@pytest.mark.parametrize("blank", ["", " "])
def test_view_shows_blank_names_as_null(blank):
  names = ("tool", "pause_kind", "model", "model_version")
  event = {
      "timestamp": "2026-01-01T00:00:00Z",
      "content": {"tool": blank},
      "attributes": {
          "adk": {"pause_kind": blank},
          "model": blank,
          "model_version": blank,
      },
  }
  for event_type in ("TOOL_PAUSED", "LLM_RESPONSE"):
    (row,) = _view_rows([{**event, "event_type": event_type}])
    assert {row[name] for name in names} == {None}


@pytest.mark.parametrize(
    "logged,shown", [(" planner ", "planner"), ("", None), (" ", None)]
)
def test_view_trims_agent_names(logged, shown):
  (row,) = _view_rows([_response(agent=logged)])
  assert row["agent"] == shown


def test_view_error_flag_matches_the_sdk():
  assert f"  {ERROR_SQL_PREDICATE} AS is_error,\n" in _VIEW_QUERY


def test_view_keys_are_hashes_or_null():
  def keys(**ids):
    (row,) = _view_rows([_response(**ids)])
    return row["session_key"], row["call_key"]

  def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()

  # Each ID is hashed before the two are joined.
  call_key = sha256(sha256("t") + ":" + sha256("a"))
  assert keys(session_id=" s ") == (sha256("s"), call_key)
  for missing in (None, "", " "):
    assert keys(session_id=missing)[0] is None
  assert keys(trace_id="")[1] is None
  assert keys(span="")[1] is None
  for missing in (None, " "):
    assert keys(trace_id=missing)[1] is None
    assert keys(span=missing)[1] is None
  assert keys(trace_id=" t ", span=" a ")[1] == call_key
  # IDs that would join to the same text must still get different keys.
  for separator in ("|", ":"):
    left = keys(trace_id=f"a{separator}b", span="c")[1]
    right = keys(trace_id="a", span=f"b{separator}c")[1]
    assert left != right


def test_view_reads_every_token_count_format():
  names = ("prompt_tokens", "completion_tokens", "provider_total_tokens")
  for event in (
      {
          "attributes": {
              "usage_metadata": {
                  "prompt_token_count": 3,
                  "candidates_token_count": 2,
                  "total_token_count": 5,
              }
          }
      },
      {"content": {"usage": {"prompt": 3, "completion": 2, "total": 5}}},
      {
          "attributes": {
              "usage_metadata": {
                  "prompt_tokens": 3,
                  "completion_tokens": 2,
                  "total_tokens": 5,
              }
          }
      },
  ):
    (row,) = _view_rows([_response(**event)])
    assert [row[name] for name in names] == [3, 2, 5]
  attributes = {"input_tokens": 3, "output_tokens": 2}
  (row,) = _view_rows([_response(attributes=attributes)])
  assert [row[name] for name in names] == [3, 2, None]


@pytest.mark.parametrize(
    "at,events",
    [
        ("2025-12-31T23:59:59.999999Z", 0),
        ("2026-01-01T00:00:00Z", 1),
        ("2026-01-01T00:00:00.000000Z", 1),
        ("2026-01-01T00:00:00+00:00", 1),
        ("2026-01-03T23:59:59.999999Z", 1),
        ("2026-01-04T00:00:00.000000Z", 0),
        ("2026-01-04T00:00:00.500000+00:00", 0),
    ],
)
def test_window_includes_its_start_and_excludes_its_end(at, events):
  rows = _rows("error_event_rate", events=[_response(at=at)])
  assert rows[0]["events"] == events


def test_daily_errors_has_no_days_for_an_empty_window():
  noon = "2026-01-02T12:00:00Z"
  window = {"start_time": noon, "end_time": noon}
  assert _rows("daily_errors", window=window) == []


@pytest.mark.parametrize(
    "failure",
    [
        {"event_type": "LLM_ERROR"},
        {"status": "ERROR"},
        {"error_message": "synthetic timeout"},
    ],
)
@pytest.mark.parametrize(
    "name", ["llm_latency_by_model", "time_to_first_token"]
)
def test_stream_that_fails_partway_is_not_a_successful_call(name, failure):
  latency = {"total_ms": 44, "time_to_first_token_ms": 22}
  chunk = _response(latency_ms=latency)
  assert _rows(name, events=[chunk])[0]["successful_calls"] == 1
  assert _rows(name, events=[chunk, {**_response(), **failure}]) == []


def test_streamed_call_uses_its_first_token_time_and_its_full_elapsed_time():
  chunks = [
      _response(latency_ms={"total_ms": 40, "time_to_first_token_ms": 22}),
      _response(latency_ms={"total_ms": 90, "time_to_first_token_ms": 70}),
  ]
  assert _rows("time_to_first_token", events=chunks)[0]["p50_ms"] == 22
  assert _rows("llm_latency_by_model", events=chunks)[0]["p50_ms"] == 90


def test_request_latency_is_ignored():
  latency = {"total_ms": 999, "time_to_first_token_ms": 1}
  request = {**_response(latency_ms=latency), "event_type": "LLM_REQUEST"}
  (view_row,) = _view_rows([request])
  # The view keeps total_ms on every row, because tool events need it too.
  assert view_row["total_ms"] == 999
  assert view_row["time_to_first_token_ms"] is None
  latency = {"total_ms": 44, "time_to_first_token_ms": 22}
  events = [request, _response(latency_ms=latency)]
  assert _rows("llm_latency_by_model", events=events)[0]["p50_ms"] == 44
  assert _rows("time_to_first_token", events=events)[0]["p50_ms"] == 22


@pytest.mark.parametrize(
    "usage", [{"prompt_token_count": 7}, {"candidates_token_count": 7}]
)
def test_token_sums_leave_out_calls_with_only_one_count(usage):
  full = {"prompt_token_count": 3, "candidates_token_count": 2}
  events = [
      _response(attributes={"usage_metadata": full}),
      _response(span="b", attributes={"usage_metadata": usage}),
  ]
  row = _rows("tokens_by_model", events=events)[0]
  assert row["calls_missing_tokens"] == 1
  assert row["prompt_tokens"] == 3
  assert row["completion_tokens"] == 2
  assert row["prompt_completion_tokens"] == 5
  price = {
      "model": "m",
      "input_usd_per_million": 1_000_000.0,
      "output_usd_per_million": 1_000_000.0,
  }
  for event in events:
    event["attributes"]["model"] = "m"
  row = _rows("estimated_cost_by_model", events=events, prices=[price])[0]
  assert row["estimated_cost_usd"] == 5
  assert row["cost_status"].startswith("partial")


@pytest.mark.parametrize(
    "name",
    [
        "llm_latency_by_model",
        "time_to_first_token",
        "tokens_by_model",
        "top_token_agents",
        "estimated_cost_by_model",
    ],
)
def test_request_without_a_response_is_not_a_call(name):
  request = {**_response(), "event_type": "LLM_REQUEST"}
  assert _rows(name, events=[request]) == []


def test_tool_name_is_taken_from_any_row_of_the_call():
  events = [
      {**_response(), "event_type": "TOOL_ERROR"},
      {**_response(content={"tool": "$x"}), "event_type": "TOOL_COMPLETED"},
  ]
  for name in ("tool_failure_rate", "slowest_tools"):
    assert [r["tool"] for r in _rows(name, events=events)] == ["$x"]
    assert _rows(name, events=events[:1])[0]["tool"] == "(unknown)"


@pytest.mark.parametrize("blank", ["", " "])
def test_blank_names_are_reported_as_unknown(blank):
  attributes = {"model": blank, "model_version": blank}
  call = _response(agent=blank, attributes=attributes, content={"tool": blank})
  for name in (
      "llm_latency_by_model",
      "time_to_first_token",
      "tokens_by_model",
  ):
    assert [r["model"] for r in _rows(name, events=[call])] == ["(unknown)"]
  rows = _rows("top_token_agents", events=[call])
  assert [r["agent"] for r in rows] == ["(unknown)"]
  call["event_type"] = "TOOL_ERROR"
  for name in ("top_error_tools", "tool_failure_rate", "slowest_tools"):
    assert [r["tool"] for r in _rows(name, events=[call])] == ["(unknown)"]


@pytest.mark.parametrize(
    "ids",
    [
        {"trace_id": None},
        {"trace_id": ""},
        {"span_id": ""},
        {"trace_id": " "},
        {"span_id": " "},
        {"trace_id": " ", "span_id": " "},
    ],
)
def test_rows_without_a_call_key_are_not_counted_as_calls(ids):
  events = [{**_response(), **ids}]
  assert _rows("error_event_rate", events=events)[0]["events"] == 1
  for name in ("tokens_by_model", "llm_latency_by_model", "top_token_agents"):
    assert _rows(name, events=events) == []
  events = [{**events[0], "event_type": "TOOL_COMPLETED"}]
  for name in ("tool_failure_rate", "slowest_tools"):
    assert _rows(name, events=events) == []


def test_padded_ids_belong_to_the_same_call():
  events = [_response(), _response(trace_id=" t ", span=" a ")]
  rows = _rows("tokens_by_model", events=events)
  assert [row["calls"] for row in rows] == [1]


@pytest.mark.parametrize("separator", ["|", ":"])
def test_calls_whose_ids_join_to_the_same_text_stay_separate(separator):
  healthy = _response(trace_id=f"a{separator}b", span="c")
  failed = _response(trace_id="a", span=f"b{separator}c")
  failed["event_type"] = "LLM_ERROR"
  rows = _rows("llm_latency_by_model", events=[healthy, failed])
  assert [row["successful_calls"] for row in rows] == [1]


@pytest.mark.parametrize(
    "fields,failed",
    [
        ({"status": "ERROR"}, 1),
        ({"error_message": "synthetic failure"}, 1),
        ({"event_type": "TOOL_ERROR"}, 1),
        ({"status": "OK", "error_message": " NaN "}, 0),
    ],
)
def test_each_error_signal_marks_a_tool_call_as_failed(fields, failed):
  events = [{**_response(), "event_type": "TOOL_COMPLETED", **fields}]
  assert _rows("tool_failure_rate", events=events)[0]["failed_calls"] == failed


def test_zero_tokens_differ_from_missing_tokens():
  usage = {"prompt_token_count": 0, "candidates_token_count": 0}
  zero = _response(attributes={"model": "m", "usage_metadata": usage})
  missing = _response(attributes={"model": "m"})
  row = _rows("tokens_by_model", events=[zero])[0]
  assert (row["calls_missing_tokens"], row["prompt_completion_tokens"]) == (
      0,
      0,
  )
  row = _rows("tokens_by_model", events=[missing])[0]
  assert (row["calls_missing_tokens"], row["prompt_completion_tokens"]) == (
      1,
      None,
  )


def test_cost_needs_both_token_counts_and_both_prices():
  def cost(usage, input_price=1.0, output_price=2.0, model="m"):
    event = _response(attributes={"model": model, "usage_metadata": usage})
    price = {
        "model": model or "(unknown)",
        "input_usd_per_million": input_price,
        "output_usd_per_million": output_price,
    }
    row = _rows("estimated_cost_by_model", events=[event], prices=[price])[0]
    return row["estimated_cost_usd"], row["cost_status"]

  full = {"prompt_token_count": 1_000_000, "candidates_token_count": 500_000}
  assert cost(full) == (2.0, "complete")
  for one_count in ({"prompt_token_count": 5}, {"candidates_token_count": 5}):
    assert cost(one_count) == (None, "no token counts")
  assert cost(full, input_price=0, output_price=0) == (0, "complete")
  for bad in (None, -1.0, math.inf):
    assert cost(full, input_price=bad) == (None, "no price set")
    assert cost(full, output_price=bad) == (None, "no price set")
  assert cost(full, model="") == (None, "no price set")


def test_request_usage_is_ignored():
  request = _response(
      attributes={
          "model": "m",
          "usage_metadata": {
              "prompt_token_count": 9,
              "candidates_token_count": 9,
              "thoughts_token_count": 9,
              "total_token_count": 9,
          },
      }
  )
  request["event_type"] = "LLM_REQUEST"
  (view_row,) = _view_rows([request])
  assert {v for k, v in view_row.items() if k.endswith("_tokens")} == {None}
  row = _rows("tokens_by_model", events=[request, _response()])[0]
  assert row["model"] == "m"
  assert row["prompt_completion_tokens"] is None
