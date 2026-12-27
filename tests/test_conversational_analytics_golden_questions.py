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

"""Run the golden questions offline on their synthetic events, using SQLite."""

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
  sql = sql.replace(f"`{_ASSET['source_table']}`", "agent_events")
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
      "UNNEST(GENERATE_DATE_ARRAY(DATE(@start_time), "
      "DATE(TIMESTAMP_SUB(@end_time, INTERVAL 1 MICROSECOND)))) AS day",
      "(SELECT value AS day FROM json_each(DATE_ARRAY(@start_time, @end_time)))",
  )
  sql = re.sub(r"COUNTIF\(([^()]*)\)", r"COUNT(CASE WHEN \1 THEN 1 END)", sql)
  # SQLite before 3.48 only knows this function as IIF.
  sql = re.sub(r"\bIF\(", "IIF(", sql)
  return sql.replace("UNNEST(@prices)", "prices")


def _run(question, events=None, prices=None, sql=None, table_sql=None):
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
        lambda s, suffix: None if s is None else s.endswith(suffix),
    )
    db.create_function("JSON_VALUE", 2, _json_value)
    db.create_function("SAFE_INT64", 1, _safe_cast(int))
    db.create_function("SAFE_FLOAT64", 1, _safe_cast(float))
    db.create_function("SAFE_DIVIDE", 2, lambda a, b: a / b if b else None)
    db.create_function("CONCAT", -1, lambda *parts: "".join(parts))
    db.create_function(
        "SHA256", 1, lambda s: hashlib.sha256(s.encode()).digest()
    )
    db.create_function("TO_HEX", 1, bytes.hex)
    db.create_function("DATE_ARRAY", 2, _date_array)
    db.create_aggregate("PERCENTILE_NR", 2, _Percentile)
    db.execute(f"CREATE TABLE raw_events ({', '.join(_COLUMNS)})")
    for event in _EVENTS if events is None else events:
      row = [
          json.dumps(event[c])
          if c in _JSON_COLUMNS and event.get(c) is not None
          else event.get(c)
          for c in _COLUMNS
      ]
      db.execute(
          f"INSERT INTO raw_events VALUES ({','.join('?' * len(row))})", row
      )
    source = table_sql or "SELECT * FROM raw_events"
    db.execute(f"CREATE VIEW agent_events AS {_to_sqlite(source)}")
    db.execute(
        "CREATE TABLE prices "
        "(model, input_usd_per_million, output_usd_per_million)"
    )
    db.executemany(
        "INSERT INTO prices VALUES "
        "(:model, :input_usd_per_million, :output_usd_per_million)",
        prices,
    )
    cursor = db.execute(_to_sqlite(sql or "\n".join(question["sql"])), _WINDOW)
    columns = [column[0] for column in cursor.description]
    return columns, [list(row) for row in cursor.fetchall()]


def _rows(question_id, **kwargs):
  columns, rows = _run(_QUESTIONS[question_id], **kwargs)
  return [dict(zip(columns, row)) for row in rows]


def _response(at="2026-01-01T00:00:00Z", span="a", **fields):
  return {
      "timestamp": at,
      "event_type": "LLM_RESPONSE",
      "trace_id": "t",
      "span_id": span,
      **fields,
  }


def _on_planned_view(sql):
  for name, column in _ASSET["planned_view_columns"].items():
    sql = sql.replace(f"{column['replaces']} AS {name}", name)
  return sql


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
  # Every read of the table needs its own partition filter.
  assert sql.count(f"FROM `{_ASSET['source_table']}`") == 1
  assert sql.count(_ASSET["source_table"]) == 1
  assert "timestamp >= @start_time AND timestamp < @end_time" in sql
  declared = _ASSET["parameters"] + question["extra_parameters"]
  assert set(re.findall(r"@(\w+)", sql)) == {p["name"] for p in declared}
  # bq query "$(cat ...)" can interpret a leading SQL comment as a flag.
  assert not sql.startswith("--")


def test_glossary_terms_exist_and_are_all_used():
  used = {t for q in _ASSET["questions"] for t in q["glossary_terms"]}
  assert used == set(_ASSET["glossary"])


def test_error_definition_matches_the_sdk():
  replaces = _ASSET["planned_view_columns"]["is_error"]["replaces"]
  assert replaces == ERROR_SQL_PREDICATE


def test_query_reads_only_safe_fields_after_the_planned_swap(question):
  sql = _on_planned_view("\n".join(question["sql"]))
  for column in (
      "trace_id",
      "span_id",
      "error_message",
      "user_id",
      "session_id",
  ):
    assert column not in sql
  # `content` holds prompts and responses; only these scalars may be read.
  assert set(re.findall(r"JSON_VALUE\(content, '([^']+)'\)", sql)) <= {
      "$.tool",
      "$.usage.prompt",
      "$.usage.completion",
      "$.usage.total",
  }


def test_planned_view_gives_the_same_answer(question):
  view = ", ".join(
      f"{column['replaces']} AS {name}"
      for name, column in _ASSET["planned_view_columns"].items()
  )
  safe = "timestamp, event_type, agent, status, attributes, content, latency_ms"
  _, rows = _run(
      question,
      sql=_on_planned_view("\n".join(question["sql"])),
      table_sql=f"SELECT {safe}, {view} FROM raw_events",
  )
  assert rows == question["expected"]["rows"]


def test_window_includes_its_start_and_excludes_its_end():
  events = [_response(), _response(at=_WINDOW["end_time"], span="b")]
  assert _rows("error_event_rate", events=events)[0]["events"] == 1


@pytest.mark.parametrize(
    "ids", [{"trace_id": None}, {"trace_id": ""}, {"span_id": ""}]
)
def test_rows_without_a_call_key_are_not_counted_as_calls(ids):
  events = [{**_response(), **ids}]
  assert _rows("error_event_rate", events=events)[0]["events"] == 1
  for name in ("tokens_by_model", "llm_latency_by_model", "top_token_agents"):
    assert _rows(name, events=events) == []
  events = [{**events[0], "event_type": "TOOL_COMPLETED"}]
  for name in ("tool_failure_rate", "slowest_tools"):
    assert _rows(name, events=events) == []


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
  def cost(usage, output_price=2.0):
    event = _response(attributes={"model": "m", "usage_metadata": usage})
    price = {
        "model": "m",
        "input_usd_per_million": 1.0,
        "output_usd_per_million": output_price,
    }
    row = _rows("estimated_cost_by_model", events=[event], prices=[price])[0]
    return row["estimated_cost_usd"], row["cost_status"]

  full = {"prompt_token_count": 1_000_000, "candidates_token_count": 500_000}
  assert cost(full) == (2.0, "complete")
  assert cost({"prompt_token_count": 5}) == (None, "no token counts")
  assert cost(full, output_price=None) == (None, "no price set")


def test_request_usage_is_ignored():
  request = _response(
      attributes={
          "model": "m",
          "usage_metadata": {
              "prompt_token_count": 9,
              "candidates_token_count": 9,
          },
      }
  )
  request["event_type"] = "LLM_REQUEST"
  row = _rows("tokens_by_model", events=[request, _response()])[0]
  assert row["model"] == "m"
  assert row["prompt_completion_tokens"] is None
