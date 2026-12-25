# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline tests for the retained-history error lookup."""

from dataclasses import FrozenInstanceError
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from datetime import tzinfo
import json
import random
import re
import sqlite3
import time
from types import SimpleNamespace

from google.api_core import exceptions as gcp_exceptions
from google.auth import exceptions as auth_exceptions
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
from google.cloud.bigquery.job.base import _error_result_to_exception
import pytest

import bigquery_agent_analytics
from bigquery_agent_analytics.client import Client
import bigquery_agent_analytics.client as client_module
from bigquery_agent_analytics.seed_events import build_retail_returns_corpus

_START = datetime(2026, 3, 1, tzinfo=timezone.utc)
_END = datetime(2026, 4, 1, tzinfo=timezone.utc)
_OLDEST = datetime(2026, 3, 2, tzinfo=timezone.utc)
_FIRST = datetime(2026, 3, 3, tzinfo=timezone.utc)
_LAST = datetime(2026, 3, 4, tzinfo=timezone.utc)
_MINIMUM_BILLED = 10_485_760
_MIB = 1_048_576
_REAL_QUERY_JOB_CONFIG = bigquery.QueryJobConfig
_REAL_SCALAR_QUERY_PARAMETER = bigquery.ScalarQueryParameter


class _Config:

  def __init__(self, **kwargs):
    self.labels = kwargs.pop("labels", None)
    self.maximum_bytes_billed = kwargs.pop("maximum_bytes_billed", None)
    self.dry_run = kwargs.pop("dry_run", None)
    for name, value in kwargs.items():
      setattr(self, name, value)


class _Job:

  def __init__(self, *, estimate=0, rows=(), error=None):
    self.total_bytes_processed = estimate
    self._rows = rows
    self._error = error

  def result(self):
    if self._error is not None:
      raise self._error
    return list(self._rows)


class _FakeBigQueryClient:

  def __init__(
      self,
      *,
      estimate=100,
      rows=(),
      dry_error=None,
      real_error=None,
      default_limit=None,
      default_dry_run=False,
  ):
    self.estimate = estimate
    self.rows = rows
    self.dry_error = dry_error
    self.real_error = real_error
    self.calls = []
    self.default_query_job_config = _Config(
        maximum_bytes_billed=default_limit,
        dry_run=default_dry_run,
    )

  def query(self, sql, job_config):
    self.calls.append((sql, job_config))
    dry_run = job_config.dry_run
    if dry_run is None:
      dry_run = self.default_query_job_config.dry_run
    if dry_run:
      if self.dry_error is not None:
        raise self.dry_error
      return _Job(estimate=self.estimate)
    return _Job(rows=self.rows, error=self.real_error)


@pytest.fixture(autouse=True)
def _plain_query_config(monkeypatch):
  """Keep parameter assertions independent of BigQuery client versions."""

  def parameter(name, type_, value):
    return SimpleNamespace(name=name, type_=type_, value=value)

  monkeypatch.setattr(client_module.bigquery, "QueryJobConfig", _Config)
  monkeypatch.setattr(client_module.bigquery, "ScalarQueryParameter", parameter)


def _aggregate_row(**overrides):
  row = {
      "oldest_event_time": _OLDEST,
      "first_seen": _FIRST,
      "last_seen": _LAST,
      "session_count": 1,
      "example_sessions": [
          json.dumps(
              {
                  "session_id": "session-1",
                  "user_id": "user-1",
                  "root_agent_name": json.dumps("root-1"),
                  "experiment": json.dumps("experiment-1"),
              }
          )
      ],
  }
  row.update(overrides)
  return row


def _client(fake, **kwargs):
  return Client(
      project_id="project",
      dataset_id="dataset",
      verify_schema=False,
      bq_client=fake,
      **kwargs,
  )


def _parameters(config):
  return {parameter.name: parameter for parameter in config.query_parameters}


def test_error_history_types_are_exported_at_package_root():
  assert (
      bigquery_agent_analytics.ErrorHistoryResult
      is client_module.ErrorHistoryResult
  )
  assert (
      bigquery_agent_analytics.ErrorHistoryStatus
      is client_module.ErrorHistoryStatus
  )
  assert (
      bigquery_agent_analytics.ErrorHistorySession
      is client_module.ErrorHistorySession
  )


def _sqlite_error_history_query():
  """Mechanically translate the shipped GoogleSQL for SQLite execution.

  Each exact replacement is counted so a query edit fails loudly instead of
  allowing this executable test to drift into a hand-written SQL copy. A
  registered aggregate implements BigQuery's distinct, non-null, limited
  example array.
  """

  query = client_module._ERROR_HISTORY_QUERY.format(
      project="", dataset="", table="events"
  )

  def replace(old, new, expected=1):
    nonlocal query
    assert query.count(old) == expected, old
    query = query.replace(old, new)

  replace(
      "NULLIF(\n"
      "        TO_JSON_STRING(JSON_QUERY(attributes, "
      "'$.root_agent_name')), 'null'\n"
      "    )",
      "NULLIF(json_quote(json_extract("
      "attributes, '$.root_agent_name')), 'null')",
  )
  replace(
      "NULLIF(\n"
      "        TO_JSON_STRING(JSON_QUERY(attributes, "
      "'$.experiment_id')), 'null'\n"
      "    )",
      "NULLIF(json_quote(json_extract("
      "attributes, '$.experiment_id')), 'null')",
  )
  replace("STRPOS(error_message, @text)", "instr(error_message, @text)")
  replace("JSON_VALUE(content, '$.tool')", "json_extract(content, '$.tool')")
  replace(
      "MIN(IF(is_match, timestamp, NULL))",
      "MIN(CASE WHEN is_match THEN timestamp END)",
  )
  replace(
      "MAX(IF(is_match, timestamp, NULL))",
      "MAX(CASE WHEN is_match THEN timestamp END)",
  )
  replace(
      "IF(\n"
      "      is_match,\n"
      "      TO_JSON_STRING(\n"
      "        STRUCT(\n"
      "          session_id,\n"
      "          user_id,\n"
      "          root_agent_name,\n"
      "          experiment\n"
      "        )\n"
      "      ),\n"
      "      NULL\n"
      "    ) AS identity_json",
      "CASE WHEN is_match THEN json_object(\n"
      "      'session_id', session_id,\n"
      "      'user_id', user_id,\n"
      "      'root_agent_name', root_agent_name,\n"
      "      'experiment', experiment\n"
      "    ) END AS identity_json",
  )
  replace(
      "  ARRAY_AGG(\n"
      "    DISTINCT identity_json IGNORE NULLS\n"
      "    ORDER BY identity_json\n"
      "    LIMIT 3\n"
      "  ) AS example_sessions",
      "  array_agg_3(identity_json) AS example_sessions",
  )
  replace("`..events`", "events")
  for name, expected in (("text", 1), ("tool", 2), ("start", 1), ("end", 1)):
    replace(f"@{name}", f":{name}", expected)
  return query


def _execute_error_history(rows, text, tool, start, end):
  """Execute the mechanically translated shipped query over seed rows."""

  class ArrayAgg3:

    def __init__(self):
      self.values = []
      self.seen = set()

    def step(self, value):
      if value is None or value in self.seen:
        return
      self.seen.add(value)
      self.values.append(value)

    def finalize(self):
      return json.dumps(sorted(self.values)[:3])

  def timestamp(row):
    value = row["timestamp"]
    if isinstance(value, str):
      return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value

  connection = sqlite3.connect(":memory:")
  connection.create_aggregate("array_agg_3", 1, ArrayAgg3)
  connection.execute(
      """
      CREATE TABLE events (
        timestamp TEXT,
        session_id TEXT,
        user_id TEXT,
        content TEXT,
        attributes TEXT,
        error_message TEXT
      )
      """
  )
  connection.executemany(
      "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
      [
          (
              timestamp(row).isoformat(),
              row["session_id"],
              row["user_id"],
              row["content"],
              row["attributes"],
              row["error_message"],
          )
          for row in rows
      ],
  )
  connection.row_factory = sqlite3.Row
  aggregate = connection.execute(
      _sqlite_error_history_query(),
      {
          "text": text,
          "tool": tool,
          "start": start.isoformat(),
          "end": end.isoformat(),
      },
  ).fetchone()
  result = dict(aggregate)
  result["example_sessions"] = json.loads(result["example_sessions"])
  connection.close()
  return result


class _SQLiteBigQueryClient(_FakeBigQueryClient):

  def __init__(self, rows):
    super().__init__()
    self._event_rows = rows

  def query(self, sql, job_config):
    self.calls.append((sql, job_config))
    if job_config.dry_run:
      return _Job(estimate=self.estimate)
    params = _parameters(job_config)
    aggregate = _execute_error_history(
        self._event_rows,
        params["text"].value,
        params["tool"].value,
        params["start"].value,
        params["end"].value,
    )
    for name in ("oldest_event_time", "first_seen", "last_seen"):
      if aggregate[name] is not None:
        aggregate[name] = datetime.fromisoformat(aggregate[name])
    return _Job(rows=[aggregate])


def test_literal_search_is_parameterized_and_keeps_wildcards_literal():
  text = "legacy_crm_db%\\'private"
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  result = _client(fake).error_history(text, start=_START, end=_END)

  sql, config = fake.calls[1]
  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  assert "STRPOS(error_message, @text) > 0" in sql
  assert "LIKE" not in sql
  assert text not in sql
  parameters = _parameters(config)
  assert parameters["text"].value == text
  assert parameters["text"].type_ == "STRING"
  assert parameters["tool"].type_ == "STRING"
  assert parameters["start"].type_ == "TIMESTAMP"
  assert parameters["end"].type_ == "TIMESTAMP"


@pytest.mark.parametrize("text", ["O'Reilly", "雪☃", "x" * 10_000])
def test_quotes_unicode_and_long_text_stay_in_parameters(text):
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  _client(fake).error_history(text, start=_START, end=_END)

  sql, config = fake.calls[1]
  assert text not in sql
  assert _parameters(config)["text"].value == text


def test_retail_returns_runs_shipped_sql_end_to_end_through_client():
  now = datetime(2026, 3, 20, tzinfo=timezone.utc)
  rows, _ = build_retail_returns_corpus(random.Random(99), now, 100)
  carrier = next(
      row
      for row in rows
      if row["error_message"] and "legacy_crm_db" in row["error_message"]
  )
  wildcard_only = dict(carrier)
  wildcard_only["error_message"] = "legacyXcrm_db should not match"
  wildcard_only["session_id"] = "wildcard-only"
  all_rows = [wildcard_only, *rows]
  with sqlite3.connect(":memory:") as connection:
    old_like_would_match = connection.execute(
        "SELECT ? LIKE ?",
        (wildcard_only["error_message"], "%legacy_crm_db%"),
    ).fetchone()[0]
  assert old_like_would_match == 1
  timestamps = [
      datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
      for row in all_rows
  ]
  start = min(timestamps) - timedelta(seconds=1)
  end = now + timedelta(seconds=1)

  matching_rows = [
      row for row in rows if "legacy_crm_db" in (row["error_message"] or "")
  ]
  expected_sessions = {
      (
          row["session_id"],
          row["user_id"],
          json.dumps(
              json.loads(row["attributes"]).get("root_agent_name"),
              separators=(",", ":"),
          ),
          json.dumps(
              json.loads(row["attributes"]).get("experiment_id"),
              separators=(",", ":"),
          ),
      )
      for row in matching_rows
  }

  result = _client(_SQLiteBigQueryClient(all_rows)).error_history(
      "legacy_crm_db", start=start, end=end
  )

  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  assert result.session_count == len(expected_sessions)
  assert result.first_seen == min(
      datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
      for row in matching_rows
  )
  assert result.last_seen == max(
      datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
      for row in matching_rows
  )
  assert result.oldest_event_time == min(timestamps)
  assert len(result.example_sessions) == min(3, len(expected_sessions))
  assert all(
      isinstance(example, client_module.ErrorHistorySession)
      for example in result.example_sessions
  )


def test_oldest_event_is_aggregated_before_text_and_tool_filters():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  _client(fake).error_history(
      "needle", tool="inventory%_tool", start=_START, end=_END
  )

  sql = fake.calls[1][0]
  decoded_rows = sql.split("WITH decoded_period_rows AS (", 1)[1]
  decoded_rows = decoded_rows.split("\n),\nperiod_rows AS", 1)[0]
  period_where = decoded_rows.split("WHERE", 1)[1]
  assert sql.count("FROM `project.dataset.agent_events`") == 1
  assert "timestamp >= @start" in period_where
  assert "timestamp < @end" in period_where
  assert "STRPOS" not in period_where
  assert "@tool" not in period_where
  assert "MIN(timestamp) AS oldest_event_time" in sql


def test_distinct_aggregates_do_not_take_struct_arguments():
  query = client_module._ERROR_HISTORY_QUERY
  compact_query = re.sub(r"\s+", "", query)
  aggregate_starts = re.finditer(r"\b(?:COUNT|ARRAY_AGG)\s*\(", query)
  arguments = []
  for match in aggregate_starts:
    depth = 1
    position = match.end()
    while depth:
      if query[position] == "(":
        depth += 1
      elif query[position] == ")":
        depth -= 1
      position += 1
    arguments.append(query[match.end() : position - 1])

  assert len(arguments) == 2
  direct_distinct_struct = re.compile(
      r"DISTINCT\s+IF\s*\(\s*is_match\s*,\s*STRUCT\s*\(",
      re.DOTALL,
  )
  assert all(not direct_distinct_struct.search(value) for value in arguments)
  guarded_identity = (
      "IF(is_match,TO_JSON_STRING(STRUCT(session_id,user_id,"
      "root_agent_name,experiment)),NULL)ASidentity_json"
  )
  assert compact_query.count("TO_JSON_STRING(STRUCT(") == 1
  assert compact_query.count(guarded_identity) == 1
  assert "COUNT(DISTINCTidentity_json)" in compact_query
  assert "ARRAY_AGG(DISTINCTidentity_jsonIGNORENULLS" in compact_query
  assert "DISTINCTIF(is_match,identity_json,NULL)" not in compact_query


def test_executable_translation_counts_full_null_safe_session_identity():
  def row(
      timestamp,
      user_id,
      root_agent=None,
      experiment=None,
      error_message="needle",
      session_id="shared-session",
  ):
    return {
        "timestamp": timestamp,
        "session_id": session_id,
        "user_id": user_id,
        "content": "{}",
        "attributes": json.dumps(
            {
                "root_agent_name": root_agent,
                "experiment_id": experiment,
            }
        ),
        "error_message": error_message,
    }

  rows = [
      row(_FIRST, "user-1"),
      row(_FIRST + timedelta(seconds=1), "user-1"),
      row(_LAST, "user-2"),
      row(_LAST + timedelta(seconds=1), "user-1", "root-2"),
      row(
          _LAST + timedelta(seconds=2),
          "user-1",
          None,
          "experiment-2",
      ),
      {
          "timestamp": _LAST + timedelta(seconds=3),
          "session_id": None,
          "user_id": None,
          "content": "{}",
          "attributes": "{}",
          "error_message": "needle",
      },
      row(
          _LAST + timedelta(seconds=4),
          "non-match-user",
          error_message="haystack",
          session_id="non-match-session",
      ),
  ]

  result = _execute_error_history(rows, "needle", None, _START, _END)

  assert result["session_count"] == 5
  assert len(result["example_sessions"]) == 3
  assert all(
      json.loads(value)["session_id"] != "non-match-session"
      for value in result["example_sessions"]
  )


def test_all_null_identity_is_counted_and_returned_as_an_example():
  rows = [
      {
          "timestamp": _FIRST + timedelta(seconds=index),
          "session_id": None,
          "user_id": None,
          "content": "{}",
          "attributes": "{}",
          "error_message": "needle",
      }
      for index in range(2)
  ]

  result = _execute_error_history(rows, "needle", None, _START, _END)

  assert result["session_count"] == 1
  assert len(result["example_sessions"]) == 1
  assert json.loads(result["example_sessions"][0]) == {
      "session_id": None,
      "user_id": None,
      "root_agent_name": None,
      "experiment": None,
  }


def test_example_sessions_are_ordered_by_canonical_identity():
  rows = [
      {
          "timestamp": _FIRST + timedelta(seconds=index),
          "session_id": session_id,
          "user_id": "user",
          "content": "{}",
          "attributes": "{}",
          "error_message": "needle",
      }
      for index, session_id in enumerate(("z", "a", "m", "b"))
  ]

  result = _execute_error_history(rows, "needle", None, _START, _END)

  assert [
      json.loads(value)["session_id"] for value in result["example_sessions"]
  ] == ["a", "b", "m"]


def test_executable_translation_uses_half_open_period():
  rows = [
      {
          "timestamp": timestamp,
          "session_id": session_id,
          "user_id": "user",
          "content": "{}",
          "attributes": "{}",
          "error_message": "needle",
      }
      for timestamp, session_id in (
          (_START - timedelta(microseconds=1), "before"),
          (_START, "at-start"),
          (_FIRST, "inside"),
          (_END, "at-end"),
      )
  ]

  result = _execute_error_history(rows, "needle", None, _START, _END)

  assert result["oldest_event_time"] == _START.isoformat()
  assert result["first_seen"] == _START.isoformat()
  assert result["last_seen"] == _FIRST.isoformat()
  assert result["session_count"] == 2


def test_shipped_sql_keeps_json_typed_experiments_distinct():
  rows = [
      {
          "timestamp": _FIRST + timedelta(seconds=index),
          "session_id": "shared",
          "user_id": "user",
          "content": "{}",
          "attributes": json.dumps({"experiment_id": experiment}),
          "error_message": "needle",
      }
      for index, experiment in enumerate((1, "1", {"id": 1}, {"id": 2}))
  ]

  result = _execute_error_history(rows, "needle", None, _START, _END)

  assert result["session_count"] == 4


def test_executable_translation_matches_tool_exactly():
  rows = [
      {
          "timestamp": _FIRST + timedelta(seconds=index),
          "session_id": f"session-{index}",
          "user_id": "user",
          "content": json.dumps({"tool": tool}),
          "attributes": "{}",
          "error_message": "needle",
      }
      for index, tool in enumerate(("inventory%_tool", "inventoryX_tool"))
  ]

  result = _execute_error_history(
      rows, "needle", "inventory%_tool", _START, _END
  )

  assert result["session_count"] == 1


def test_match_result_carries_dates_count_examples_period_and_estimate():
  examples = [
      json.dumps(
          {
              "session_id": f"session-{index}",
              "user_id": f"user-{index}",
              "root_agent_name": (json.dumps("root-0") if index == 0 else None),
              "experiment": (
                  json.dumps("experiment-0") if index == 0 else None
              ),
          }
      )
      for index in range(3)
  ]
  fake = _FakeBigQueryClient(
      estimate=321,
      rows=[_aggregate_row(session_count=3, example_sessions=examples)],
  )

  result = _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=_MINIMUM_BILLED + 500,
  )

  assert isinstance(result, client_module.ErrorHistoryResult)
  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  assert result.first_seen == _FIRST
  assert result.last_seen == _LAST
  assert result.session_count == 3
  assert len(result.example_sessions) == 3
  assert result.example_sessions[0].session_id == "session-0"
  assert result.example_sessions[0].root_agent == "root-0"
  assert result.example_sessions[0].experiment == "experiment-0"
  assert result.start == _START
  assert result.end == _END
  assert result.oldest_event_time == _OLDEST
  assert result.bytes_estimate == _MIB
  assert result.max_bytes_billed == _MINIMUM_BILLED + 500
  assert "3 sessions" in result.summary
  with pytest.raises(FrozenInstanceError):
    result.session_count = 2


def test_single_match_summary_uses_singular_session():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert "1 session," in result.summary
  assert "1 sessions" not in result.summary


def test_example_identity_json_is_decoded_without_erasing_types():
  examples = [
      json.dumps(
          {
              "session_id": f"session-{index}",
              "user_id": "user",
              "root_agent_name": json.dumps(root),
              "experiment": json.dumps(experiment),
          }
      )
      for index, (root, experiment) in enumerate(
          (("root", 1), ("root", "1"), ({"name": "root"}, {"id": 1}))
      )
  ]
  fake = _FakeBigQueryClient(
      rows=[_aggregate_row(session_count=3, example_sessions=examples)]
  )

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert [example.experiment for example in result.example_sessions] == [
      1,
      "1",
      {"id": 1},
  ]
  assert result.example_sessions[2].root_agent == {"name": "root"}


@pytest.mark.parametrize(
    "identity", ["not json", "[]", "[1]", "1", "null", 123]
)
def test_bad_or_non_object_example_identity_is_defensive(identity):
  fake = _FakeBigQueryClient(rows=[_aggregate_row(example_sessions=[identity])])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.example_sessions == (
      client_module.ErrorHistorySession(None, None, None, None),
  )


def test_malformed_inner_example_identity_values_are_defensive():
  identity = json.dumps(
      {
          "session_id": "session",
          "user_id": "user",
          "root_agent_name": "{bad",
          "experiment": 123,
      }
  )
  fake = _FakeBigQueryClient(rows=[_aggregate_row(example_sessions=[identity])])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.example_sessions == (
      client_module.ErrorHistorySession("session", "user", None, None),
  )


def test_no_match_is_distinct_and_names_oldest_event_searched():
  row = _aggregate_row(
      first_seen=None,
      last_seen=None,
      session_count=0,
      example_sessions=[],
  )
  fake = _FakeBigQueryClient(rows=[row])

  result = _client(fake).error_history("absent", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.NO_MATCH
  assert result.oldest_event_time == _OLDEST
  assert result.summary == (
      "No matching error in retained events for the searched window from "
      "2026-03-01T00:00:00+00:00 to 2026-04-01T00:00:00+00:00; the "
      "oldest event searched was 2026-03-02T00:00:00+00:00."
  )


def test_empty_period_is_distinct_from_no_match():
  row = _aggregate_row(
      oldest_event_time=None,
      first_seen=None,
      last_seen=None,
      session_count=0,
      example_sessions=None,
  )
  fake = _FakeBigQueryClient(rows=[row])

  result = _client(fake).error_history("absent", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.EMPTY_PERIOD
  assert result.oldest_event_time is None
  assert result.session_count == 0


def test_scan_over_limit_is_distinct_and_never_runs_real_query():
  fake = _FakeBigQueryClient(
      estimate=_MINIMUM_BILLED + 1, rows=[_aggregate_row()]
  )

  result = _client(fake).error_history(
      "needle", start=_START, end=_END, max_bytes_billed=_MINIMUM_BILLED
  )

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.bytes_estimate == 11 * _MIB
  assert result.max_bytes_billed == _MINIMUM_BILLED
  assert len(fake.calls) == 1
  assert fake.calls[0][1].dry_run is True


def test_minimum_bigquery_billing_is_used_for_dry_run_decision():
  fake = _FakeBigQueryClient(estimate=1, rows=[_aggregate_row()])

  result = _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=_MINIMUM_BILLED - 1,
  )

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.bytes_estimate == _MIB
  assert result.max_bytes_billed == _MINIMUM_BILLED - 1
  assert str(_MINIMUM_BILLED) in result.summary
  assert len(fake.calls) == 1


def test_estimate_is_rounded_up_to_mib_before_limit_check():
  estimate = 11 * _MIB - 1
  fake = _FakeBigQueryClient(estimate=estimate, rows=[_aggregate_row()])

  result = _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=estimate,
  )

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.bytes_estimate == 11 * _MIB
  assert len(fake.calls) == 1


def test_rounded_billed_bytes_equal_to_limit_are_allowed():
  limit = 11 * _MIB
  fake = _FakeBigQueryClient(estimate=limit, rows=[_aggregate_row()])

  result = _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=limit,
  )

  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  assert result.bytes_estimate == limit
  assert len(fake.calls) == 2


def test_real_query_failure_is_a_distinct_result():
  fake = _FakeBigQueryClient(real_error=RuntimeError("query broke"))

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.error == "query broke"
  assert result.bytes_estimate == _MIB
  assert len(fake.calls) == 2


def test_empty_real_query_result_is_a_failed_query():
  fake = _FakeBigQueryClient(rows=[])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.error == "Query returned no aggregate row."
  assert result.bytes_estimate == _MIB
  assert len(fake.calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        gcp_exceptions.BadRequest("Query exceeded bytesBilledLimitExceeded"),
        gcp_exceptions.Forbidden(
            "billing cap",
            errors=[{"reason": "bytesBilledLimitExceeded"}],
        ),
    ],
)
def test_real_job_bytes_billed_error_maps_to_scan_over_limit(error):
  fake = _FakeBigQueryClient(real_error=error)

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.error is None
  assert result.max_bytes_billed == 1_000_000_000
  assert len(fake.calls) == 2


def test_library_mapped_internal_error_maps_to_scan_over_limit():
  error = _error_result_to_exception(
      {
          "reason": "bytesBilledLimitExceeded",
          "message": "billing cap",
      }
  )
  assert isinstance(error, gcp_exceptions.InternalServerError)
  fake = _FakeBigQueryClient(real_error=error)

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.error is None


def test_unrelated_internal_error_remains_a_failed_query():
  error = gcp_exceptions.InternalServerError(
      "backend failed",
      errors=[{"reason": "backendError"}],
  )
  fake = _FakeBigQueryClient(real_error=error)

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.error == "500 backend failed"


@pytest.mark.parametrize(
    "error",
    [
        gcp_exceptions.BadRequest(
            "billing cap",
            errors=[{"reason": "bytesBilledLimitExceeded"}],
        ),
        gcp_exceptions.Forbidden(
            "billing cap",
            errors=[{"reason": "bytesBilledLimitExceeded"}],
        ),
    ],
)
def test_dry_run_client_limit_error_maps_to_scan_over_limit(error):
  fake = _FakeBigQueryClient(default_limit=20_000_000, dry_error=error)

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.error is None
  assert result.bytes_estimate is None
  assert result.max_bytes_billed == 20_000_000
  assert result.summary == (
      "BigQuery stopped the dry run because it exceeded the 20000000 byte "
      "limit."
  )
  assert len(fake.calls) == 1
  assert fake.calls[0][1].dry_run is True


def test_dry_run_failure_is_a_distinct_result_and_stops():
  fake = _FakeBigQueryClient(dry_error=RuntimeError("dry run broke"))

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.error == "dry run broke"
  assert result.bytes_estimate is None
  assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("failure_name", "expected_calls"),
    [("dry_error", 1), ("real_error", 2)],
)
def test_source_table_not_found_names_configuration(
    failure_name, expected_calls
):
  error = gcp_exceptions.NotFound(
      "Not found: Table project:dataset.agent_events was not found in "
      "location US"
  )
  fake = _FakeBigQueryClient(**{failure_name: error})

  result = _client(fake, location="US").error_history(
      "needle", start=_START, end=_END
  )

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  for message in (result.summary, result.error):
    assert "project.dataset.agent_events" in message
    assert "location=US" in message
    assert "table_id=" in message
  assert len(fake.calls) == expected_calls


@pytest.mark.parametrize(
    (
        "error_message",
        "location",
        "table_id",
        "expected_location",
        "expected_table",
        "unexpected_table",
    ),
    [
        pytest.param(
            "Not found: Dataset project:dataset was not found in location US",
            "US",
            "agent_events",
            "location=US",
            "project.dataset.agent_events",
            None,
            id="dataset",
        ),
        pytest.param(
            "Not found: Table project:dataset.agent_events was not found",
            None,
            "agent_events",
            "location=client default",
            "project.dataset.agent_events",
            None,
            id="client-default-location",
        ),
        pytest.param(
            "Not found: Table project:dataset.other_events was not found "
            "in location US",
            "US",
            "other_events",
            "location=US",
            "project.dataset.other_events",
            "agent_events",
            id="non-default-table",
        ),
    ],
)
@pytest.mark.parametrize(
    ("failure_name", "expected_calls", "expected_estimate"),
    [("dry_error", 1, None), ("real_error", 2, _MIB)],
)
def test_error_history_source_not_found_guidance(
    error_message,
    location,
    table_id,
    expected_location,
    expected_table,
    unexpected_table,
    failure_name,
    expected_calls,
    expected_estimate,
):
  error = gcp_exceptions.NotFound(error_message)
  fake = _FakeBigQueryClient(**{failure_name: error})

  result = _client(fake, location=location, table_id=table_id).error_history(
      "needle", start=_START, end=_END
  )

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.bytes_estimate == expected_estimate
  for message in (result.summary, result.error):
    assert expected_table in message
    assert expected_location in message
    assert "table_id=" in message
    assert "location=" in message
    if unexpected_table is not None:
      assert unexpected_table not in message
  assert len(fake.calls) == expected_calls


@pytest.mark.parametrize(
    ("failure_name", "expected_calls"),
    [("dry_error", 1), ("real_error", 2)],
)
def test_non_table_not_found_keeps_raw_message(failure_name, expected_calls):
  error = gcp_exceptions.NotFound("Not found: Job project:US.job123")
  fake = _FakeBigQueryClient(**{failure_name: error})

  result = _client(fake, location="US").error_history(
      "needle", start=_START, end=_END
  )

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert "Not found: Job project:US.job123" in result.error
  assert "table_id=" not in result.error
  assert "location=" not in result.error
  assert len(fake.calls) == expected_calls


def test_missing_dry_run_estimate_stops_as_a_failed_query():
  fake = _FakeBigQueryClient(estimate=None, rows=[_aggregate_row()])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.bytes_estimate is None
  assert result.error == "Dry run did not report total bytes processed."
  assert len(fake.calls) == 1


def test_wildcard_events_table_is_rejected_before_dry_run():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])
  client = Client(
      project_id="project",
      dataset_id="dataset",
      table_id="agent_events_*",
      verify_schema=False,
      bq_client=fake,
  )

  with pytest.raises(
      ValueError,
      match="events table .* must be one table name",
  ):
    client.error_history("needle", start=_START, end=_END)

  assert fake.calls == []


@pytest.mark.parametrize("text", ["", "  \t", None, 123])
def test_empty_or_non_string_text_is_rejected(text):
  fake = _FakeBigQueryClient()

  with pytest.raises(ValueError, match="non-empty string"):
    _client(fake).error_history(text)

  assert fake.calls == []


def test_tool_filter_reuses_view_expression_and_exact_parameter():
  tool = "inventory%_lookup\\v2"
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  _client(fake).error_history(tool, tool=tool, start=_START, end=_END)

  sql, config = fake.calls[1]
  assert "JSON_VALUE(content, '$.tool') = @tool" in sql
  assert tool not in sql
  assert _parameters(config)["tool"].value == tool


def test_real_query_has_same_maximum_bytes_billed_as_dry_run_guard():
  fake = _FakeBigQueryClient(estimate=499, rows=[_aggregate_row()])

  _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=_MINIMUM_BILLED + 500,
  )

  dry_config = fake.calls[0][1]
  real_config = fake.calls[1][1]
  assert dry_config.dry_run is True
  assert dry_config.use_query_cache is False
  assert dry_config.maximum_bytes_billed is None
  assert real_config.use_query_cache is False
  assert real_config.maximum_bytes_billed == _MINIMUM_BILLED + 500


def test_real_query_overrides_client_default_dry_run():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()], default_dry_run=True)

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  assert fake.calls[0][1].dry_run is True
  assert fake.calls[1][1].dry_run is False


def test_both_query_configs_have_trace_read_sdk_labels():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  _client(fake).error_history("needle", start=_START, end=_END)

  for _, config in fake.calls:
    assert config.labels["sdk_feature"] == "trace-read"


def test_client_default_byte_limit_is_used_when_stricter_than_default():
  client_limit = 20_000_000
  fake = _FakeBigQueryClient(
      rows=[_aggregate_row()], default_limit=client_limit
  )

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.max_bytes_billed == client_limit
  assert fake.calls[1][1].maximum_bytes_billed == client_limit


def test_private_real_client_default_caps_execution_and_dry_run(monkeypatch):
  client_limit = 20_000_000

  class PublicDefaultUnavailable(bigquery.Client):

    @property
    def default_query_job_config(self):
      return None

    @default_query_job_config.setter
    def default_query_job_config(self, value):
      self._default_query_job_config = value

    def query(self, query, job_config=None, **kwargs):
      self.calls.append(job_config)
      if job_config.dry_run:
        return _Job(estimate=self.estimate)
      return _Job(rows=[_aggregate_row()])

  default = _REAL_QUERY_JOB_CONFIG(maximum_bytes_billed=client_limit)
  real_client = PublicDefaultUnavailable(
      project="project",
      credentials=AnonymousCredentials(),
      default_query_job_config=default,
  )
  real_client.calls = []
  real_client.estimate = _MINIMUM_BILLED
  monkeypatch.setattr(
      client_module.bigquery, "QueryJobConfig", _REAL_QUERY_JOB_CONFIG
  )
  monkeypatch.setattr(
      client_module.bigquery,
      "ScalarQueryParameter",
      _REAL_SCALAR_QUERY_PARAMETER,
  )

  result = _client(real_client).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.MATCH_FOUND
  execution_config = real_client.calls[1]
  assert execution_config.to_api_repr()["query"]["maximumBytesBilled"] == (
      str(client_limit)
  )

  real_client.calls = []
  real_client.estimate = client_limit + 1
  result = _client(real_client).error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.SCAN_OVER_LIMIT
  assert result.max_bytes_billed == client_limit
  assert len(real_client.calls) == 1
  assert real_client.calls[0].dry_run is True


def test_caller_limit_is_capped_by_stricter_client_default():
  client_limit = 20_000_000
  fake = _FakeBigQueryClient(
      rows=[_aggregate_row()], default_limit=client_limit
  )

  result = _client(fake).error_history(
      "needle",
      start=_START,
      end=_END,
      max_bytes_billed=40_000_000,
  )

  assert result.max_bytes_billed == client_limit
  assert fake.calls[1][1].maximum_bytes_billed == client_limit


def test_no_client_default_uses_one_gigabyte_limit():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  result = _client(fake).error_history("needle", start=_START, end=_END)

  assert result.max_bytes_billed == 1_000_000_000
  assert fake.calls[1][1].maximum_bytes_billed == 1_000_000_000


def test_start_defaults_to_fixed_utc_epoch():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  result = _client(fake).error_history("needle", end=_END)

  assert result.start == datetime(1970, 1, 1, tzinfo=timezone.utc)
  config = fake.calls[0][1]
  assert _parameters(config)["start"].value == result.start


def test_end_defaults_to_current_utc_time():
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])
  before = datetime.now(timezone.utc)

  result = _client(fake).error_history("needle", start=_START)

  after = datetime.now(timezone.utc)
  assert before <= result.end <= after
  assert result.end.tzinfo is timezone.utc


def test_naive_datetimes_are_interpreted_as_utc(monkeypatch):
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  if not hasattr(time, "tzset"):
    pytest.skip("time.tzset is unavailable")
  try:
    with monkeypatch.context() as timezone_patch:
      timezone_patch.setenv("TZ", "America/Los_Angeles")
      time.tzset()
      assert time.timezone != 0
      result = _client(fake).error_history(
          "needle",
          start=datetime(2026, 3, 1),
          end=datetime(2026, 4, 1),
      )
  finally:
    time.tzset()

  assert result.start == _START
  assert result.end == _END


def test_tzinfo_with_no_utc_offset_is_interpreted_as_utc(monkeypatch):
  class NoOffset(tzinfo):

    def utcoffset(self, value):
      return None

  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  if not hasattr(time, "tzset"):
    pytest.skip("time.tzset is unavailable")
  try:
    with monkeypatch.context() as timezone_patch:
      timezone_patch.setenv("TZ", "America/Los_Angeles")
      time.tzset()
      assert time.timezone != 0
      result = _client(fake).error_history(
          "needle",
          start=datetime(2026, 3, 1, tzinfo=NoOffset()),
          end=datetime(2026, 4, 1, tzinfo=NoOffset()),
      )
  finally:
    time.tzset()

  assert result.start == _START
  assert result.end == _END


def test_offset_aware_datetimes_are_normalized_to_utc():
  offset = timezone(timedelta(hours=2))
  fake = _FakeBigQueryClient(rows=[_aggregate_row()])

  result = _client(fake).error_history(
      "needle",
      start=datetime(2026, 3, 1, 2, tzinfo=offset),
      end=datetime(2026, 4, 1, 2, tzinfo=offset),
  )

  assert result.start == _START
  assert result.end == _END


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (_START, _START),
        (_END, _START),
    ],
)
def test_invalid_period_order_is_a_failed_query(start, end):
  fake = _FakeBigQueryClient()

  result = _client(fake).error_history("needle", start=start, end=end)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.bytes_estimate is None
  assert result.error == "start must be earlier than end"
  assert fake.calls == []


def test_invalid_period_is_checked_before_lazy_client_creation(monkeypatch):
  calls = 0

  def fail_client(*args, **kwargs):
    nonlocal calls
    calls += 1
    raise auth_exceptions.DefaultCredentialsError("missing credentials")

  monkeypatch.setattr(client_module, "make_bq_client", fail_client)
  client = Client(
      project_id="project",
      dataset_id="dataset",
      verify_schema=False,
  )

  result = client.error_history("needle", start=_START, end=_START)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.bytes_estimate is None
  assert result.error == "start must be earlier than end"
  assert calls == 0


def test_lazy_client_initialization_failure_is_a_failed_query(monkeypatch):
  def fail_client(*args, **kwargs):
    raise auth_exceptions.DefaultCredentialsError("missing credentials")

  monkeypatch.setattr(client_module, "make_bq_client", fail_client)
  client = Client(
      project_id="project",
      dataset_id="dataset",
      verify_schema=False,
  )

  result = client.error_history("needle", start=_START, end=_END)

  assert result.status is client_module.ErrorHistoryStatus.QUERY_FAILED
  assert result.bytes_estimate is None
  assert result.error == "missing credentials"


@pytest.mark.parametrize("name", ["start", "end"])
def test_non_datetime_period_bound_is_rejected(name):
  fake = _FakeBigQueryClient()
  kwargs = {name: "2026-03-01"}

  with pytest.raises(ValueError, match=f"{name} must be a datetime"):
    _client(fake).error_history("needle", **kwargs)

  assert fake.calls == []


def test_non_string_tool_is_rejected():
  fake = _FakeBigQueryClient()

  with pytest.raises(ValueError, match="tool must be"):
    _client(fake).error_history("needle", tool=123)

  assert fake.calls == []


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_invalid_byte_limit_is_rejected(limit):
  fake = _FakeBigQueryClient()

  with pytest.raises(ValueError, match="positive integer"):
    _client(fake).error_history("needle", max_bytes_billed=limit)

  assert fake.calls == []
