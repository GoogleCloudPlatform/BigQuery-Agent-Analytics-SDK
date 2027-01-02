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
"""The LLM judge's transcript keeps what the agent's tools were given and said.

The rows below have the shapes the ADK plugin writes. The BigQuery judges
build one transcript line per event in SQL, so these tests run that
expression in SQLite with the BigQuery functions it calls registered as
Python functions. The Gemini API judge builds its lines in Python.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import re
import sqlite3
import sys
import threading
from types import MappingProxyType
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

from google.api_core.exceptions import BadRequest
from google.api_core.exceptions import Forbidden
from google.api_core.exceptions import ServiceUnavailable
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
import pytest

from bigquery_agent_analytics import ai_ml_integration
from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics._telemetry import LabeledBigQueryClient
from bigquery_agent_analytics._telemetry import with_sdk_labels
from bigquery_agent_analytics.ai_ml_integration import BatchEvaluator
from bigquery_agent_analytics.bigframes_evaluator import BigFramesEvaluator
from bigquery_agent_analytics.client import _judge_event_text
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.system_evaluator import SessionScore
from bigquery_agent_analytics.trace import EventType
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
_QUESTION = "What does order 1042 cost, and when will it arrive? " * 4
_LONG = "x" * 9000


def _cut(text, limit=8000):
  return text[:limit] + " ... [truncated]"


# (event type, content, error message) and the transcript line for it.
_CASES = [
    (
        ("USER_MESSAGE_RECEIVED", {"text_summary": _QUESTION}, None),
        f"USER_MESSAGE_RECEIVED: {_QUESTION}",
    ),
    (
        ("LLM_RESPONSE", {"response": "call: get_order"}, None),
        "LLM_RESPONSE: call: get_order",
    ),
    (
        ("TOOL_STARTING", {"tool": "get_order", "args": {"id": 1042}}, None),
        'TOOL_STARTING: {"tool":"get_order","args":{"id":1042}}',
    ),
    (
        (
            "TOOL_COMPLETED",
            {"tool": "get_order", "result": {"total": "$87.50"}},
            None,
        ),
        'TOOL_COMPLETED: {"tool":"get_order","result":{"total":"$87.50"}}',
    ),
    (
        (
            "A2A_INTERACTION",
            {"artifacts": [{"parts": [{"kind": "text", "text": "Ships."}]}]},
            None,
        ),
        "A2A_INTERACTION: Ships.",
    ),
    # The ADK plugin's format for a turn with text and a tool call.
    (
        (
            "LLM_RESPONSE",
            {"response": "text: 'Let me check.' | call: get_order"},
            None,
        ),
        "LLM_RESPONSE: text: 'Let me check.' | call: get_order",
    ),
    (("INVOCATION_COMPLETED", None, None), "INVOCATION_COMPLETED: "),
    # An error keeps the call that failed.
    (
        (
            "TOOL_ERROR",
            {"tool": "get_order", "args": {"id": 7}},
            "Order not found",
        ),
        (
            'TOOL_ERROR: {"tool":"get_order","args":{"id":7}}'
            " error: Order not found"
        ),
    ),
    (("LLM_ERROR", None, "Quota exceeded"), "LLM_ERROR: error: Quota exceeded"),
    # A final answer given through a tool is an object or an array.
    (
        ("AGENT_RESPONSE", {"response": {"total": "$87.50"}}, None),
        'AGENT_RESPONSE: {"total":"$87.50"}',
    ),
    (
        ("AGENT_RESPONSE", {"response": list(range(130))}, None),
        "AGENT_RESPONSE: "
        + json.dumps(list(range(130)), separators=(",", ":")),
    ),
    # An empty text field does not hide the tool event.
    (
        ("TOOL_COMPLETED", {"text_summary": "", "tool": "ping"}, None),
        'TOOL_COMPLETED: {"text_summary":"","tool":"ping"}',
    ),
    # Credentials never reach the judge.
    (
        (
            "HITL_CREDENTIAL_REQUEST",
            {"tool": "login", "args": {"client_secret": "s3cret"}},
            None,
        ),
        "HITL_CREDENTIAL_REQUEST: login",
    ),
    (
        (
            "HITL_CREDENTIAL_REQUEST_COMPLETED",
            {"tool": "login", "result": {"auth_code": "s3cret"}},
            "s3cret",
        ),
        "HITL_CREDENTIAL_REQUEST_COMPLETED: login",
    ),
    (
        ("HITL_CREDENTIAL_REQUEST", {"args": {"client_secret": "s"}}, None),
        "HITL_CREDENTIAL_REQUEST: ",
    ),
    # ADK logs the same request again as a paused tool, then its result.
    (
        (
            "TOOL_PAUSED",
            {
                "tool": "adk_request_credential",
                "args": {"authConfig": {"rawAuthCredential": "s3cret"}},
            },
            None,
        ),
        "TOOL_PAUSED: adk_request_credential",
    ),
    (
        (
            "TOOL_COMPLETED",
            {"tool": "adk_request_credential", "result": {"code": "s3cret"}},
            "s3cret",
        ),
        "TOOL_COMPLETED: adk_request_credential",
    ),
    (
        (
            "TOOL_PAUSED",
            {"tool": "login", "args": {"client_secret": "s3cret"}},
            None,
            {"adk": {"pause_kind": "hitl_credential"}},
        ),
        "TOOL_PAUSED: login",
    ),
    # Any other pause keeps its arguments.
    (
        (
            "TOOL_PAUSED",
            {"tool": "approve", "args": {"amount": 5}},
            None,
            {"adk": {"pause_kind": "hitl_confirmation"}},
        ),
        'TOOL_PAUSED: {"tool":"approve","args":{"amount":5}}',
    ),
    # Empty fields, and text that is not ASCII or starts with a newline.
    (("TOOL_COMPLETED", {"tool": "", "result": 1}, None), "TOOL_COMPLETED: "),
    (("LLM_RESPONSE", {"response": ""}, ""), "LLM_RESPONSE: "),
    (
        ("LLM_RESPONSE", {"response": "\n  Hi"}, None),
        "LLM_RESPONSE: \n  Hi",
    ),
    (
        ("TOOL_COMPLETED", {"tool": "t", "result": "café"}, None),
        'TOOL_COMPLETED: {"tool":"t","result":"café"}',
    ),
    # A large tool result or structured answer is cut, one at the limit is not.
    (
        ("TOOL_COMPLETED", {"tool": "search", "result": _LONG}, None),
        "TOOL_COMPLETED: " + _cut(f'{{"tool":"search","result":"{_LONG}"}}'),
    ),
    (
        ("AGENT_RESPONSE", {"response": [_LONG]}, None),
        "AGENT_RESPONSE: " + _cut(f'["{_LONG}"]'),
    ),
    (
        ("AGENT_RESPONSE", {"response": ["x" * 7996]}, None),
        'AGENT_RESPONSE: ["' + "x" * 7996 + '"]',
    ),
]
# An event without a fourth item has no attributes.
_EVENTS = [(*event, None)[:4] for event, _ in _CASES]
_LINES = [line for _, line in _CASES]


def _json_query(document, path):
  """JSON_QUERY: the value at *path* as JSON text, else NULL."""
  value = json.loads(document) if document is not None else None
  for key, index in re.findall(r"\.(\w+)|\[(\d+)\]", path):
    try:
      value = value[key] if key else value[int(index)]
    except (KeyError, IndexError, TypeError):
      return None
  return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_value(document, path):
  """JSON_VALUE: the scalar at *path* as text, else NULL."""
  text = _json_query(document, path)
  value = json.loads(text) if text is not None else None
  if value is None or isinstance(value, (dict, list)):
    return None
  return value if isinstance(value, str) else json.dumps(value)


def _json_type(document):
  if document is None:
    return None
  value = json.loads(document)
  return {dict: "object", list: "array"}.get(type(value), "other")


def _to_json_string(document):
  if document is None:
    return None
  return json.dumps(
      json.loads(document), ensure_ascii=False, separators=(",", ":")
  )


def _ltrim(value, characters=None):
  """LTRIM: without *characters* it removes all whitespace, unlike SQLite's."""
  return None if value is None else value.lstrip(characters)


def _concat(*parts):
  return None if None in parts else "".join(parts)


class _StringAgg:
  """STRING_AGG(value, separator ORDER BY key), called with three arguments.

  SQLite before 3.44 can't order the rows inside an aggregate.
  """

  def __init__(self):
    self.values = {}

  def step(self, value, separator, key):
    self.values[key] = value
    self.separator = separator.replace("\\n", "\n")

  def finalize(self):
    return self.separator.join(self.values[key] for key in sorted(self.values))


@pytest.fixture
def connection():
  """SQLite with the BigQuery functions that the judge queries call."""
  db = sqlite3.connect(":memory:")
  db.create_function("JSON_QUERY", 2, _json_query)
  db.create_function("JSON_VALUE", 2, _json_value)
  # The legacy name of JSON_VALUE.
  db.create_function("JSON_EXTRACT_SCALAR", 2, _json_value)
  db.create_function("JSON_TYPE", 1, _json_type)
  db.create_function("TO_JSON_STRING", 1, _to_json_string)
  db.create_function("CONCAT", -1, _concat)
  db.create_function("LTRIM", 1, _ltrim)
  db.create_function("LTRIM", 2, _ltrim)
  db.create_aggregate("STRING_AGG", 3, _StringAgg)
  yield db
  db.close()


_TEMPLATES = pytest.mark.parametrize(
    "template",
    [
        evaluators._AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE,
        evaluators._LEGACY_LLM_JUDGE_BATCH_QUERY,
    ],
    ids=["ai_generate", "ml_generate_text"],
)


def _transcript_lines(
    connection, template, events, where="TRUE", has_attributes=True
):
  """The lines that *template* writes for the *events* that match *where*."""
  line_sql = re.search(
      r"STRING_AGG\((.*?),\s*'\\n' ORDER BY timestamp", template, re.DOTALL
  )[1]
  connection.execute(
      "CREATE TABLE agent_events"
      " (event_type, content, error_message, attributes, agent)"
  )
  connection.executemany(
      "INSERT INTO agent_events VALUES (?, ?, ?, ?, 'shop')",
      [
          (
              event_type,
              None if content is None else json.dumps(content),
              error,
              None if attributes is None else json.dumps(attributes),
          )
          for event_type, content, error, attributes in events
      ],
  )
  if not has_attributes:
    connection.execute("ALTER TABLE agent_events DROP COLUMN attributes")
  rows = connection.execute(
      f"SELECT {line_sql} FROM agent_events WHERE {where} ORDER BY rowid"
  )
  return [line for (line,) in rows]


@_TEMPLATES
def test_bigquery_judge_transcript_lines(connection, template):
  assert _transcript_lines(connection, template, _EVENTS) == _LINES


def _batch_evaluation_query():
  """The query that ``BatchEvaluator`` sends to BigQuery."""
  client = MagicMock(location="US")
  client.query.return_value.result.return_value = []
  evaluator = BatchEvaluator("proj", "ds", client=client)
  asyncio.run(evaluator.evaluate_recent_sessions())
  return client.query.call_args.args[0]


def test_batch_evaluator_transcript_lines(connection):
  lines = _transcript_lines(connection, _batch_evaluation_query(), _EVENTS)
  assert lines == _LINES


def test_batch_evaluator_reads_tools_errors_and_replies(connection):
  query = _batch_evaluation_query()
  where = re.search(r"AND (event_type IN \(.*?\))\s*GROUP BY", query, re.DOTALL)
  events = [
      ("USER_MESSAGE_RECEIVED", {"text_summary": "Price?"}, None, None),
      ("LLM_REQUEST", {"prompt": "Price?"}, None, None),
      ("LLM_RESPONSE", {"response": "call: get_order"}, None, None),
      ("TOOL_STARTING", {"tool": "get_order", "args": {"id": 7}}, None, None),
      ("TOOL_ERROR", {"tool": "get_order"}, "Not found", None),
      ("TOOL_COMPLETED", {"tool": "find", "result": {"id": 8}}, None, None),
      (
          "A2A_INTERACTION",
          {"artifacts": [{"parts": [{"text": "Ships."}]}]},
          None,
          None,
      ),
      ("AGENT_RESPONSE", {"response": {"total": "$87.50"}}, None, None),
      ("AGENT_COMPLETED", {"text_summary": "Done."}, None, None),
      ("INVOCATION_COMPLETED", None, None, None),
  ]
  assert _transcript_lines(connection, query, events, where[1]) == [
      "USER_MESSAGE_RECEIVED: Price?",
      "LLM_RESPONSE: call: get_order",
      'TOOL_STARTING: {"tool":"get_order","args":{"id":7}}',
      'TOOL_ERROR: {"tool":"get_order"} error: Not found',
      'TOOL_COMPLETED: {"tool":"find","result":{"id":8}}',
      "A2A_INTERACTION: Ships.",
      'AGENT_RESPONSE: {"total":"$87.50"}',
      "AGENT_COMPLETED: Done.",
  ]


@pytest.mark.parametrize(
    "event_type",
    ["LLM_RESPONSE", "AGENT_RESPONSE", "A2A_INTERACTION", "TOOL_ERROR"],
)
def test_batch_evaluator_skips_events_without_a_session(connection, event_type):
  # The filter has to run before the query groups, limits and scores.
  where = re.search(
      r"INTERVAL @days DAY\s*\)\s*AND (.*?)\s*GROUP BY session_id",
      _batch_evaluation_query(),
      re.DOTALL,
  )
  connection.execute("CREATE TABLE agent_events (session_id, event_type)")
  connection.executemany(
      "INSERT INTO agent_events VALUES (?, ?)",
      [("s1", event_type), (None, event_type)],
  )
  sessions = connection.execute(
      "SELECT session_id FROM agent_events"
      f" WHERE {where[1]} GROUP BY session_id"
  )
  client = MagicMock(location="US")
  client.query.return_value.result.return_value = [
      {
          "session_id": session_id,
          "task_completion": 9,
          "efficiency": 8,
          "tool_usage": 7,
      }
      for (session_id,) in sessions
  ]
  evaluator = BatchEvaluator("proj", "ds", client=client)
  results = asyncio.run(evaluator.evaluate_recent_sessions())
  assert [result.session_id for result in results] == ["s1"]


def _events_table_client(columns, denied=()):
  """A client that checks a query, or a dry run, against the table's columns.

  It rejects one for ``attributes`` if the table lacks it, and one that reads a
  *denied* column, as BigQuery does for a policy tag the caller has no access
  to. Column names are case-insensitive.
  """
  names = {name.lower() for name in columns}

  def query(sql, job_config):
    read = {name.lower() for name in re.findall(r"\w+", sql)}
    if "SELECT *" in sql:
      read |= names
    if "attributes" in read - names:
      raise BadRequest("Unrecognized name: attributes at [8:28]")
    for name in read.intersection(denied):
      raise Forbidden(f"Access Denied: no permission on column {name}")
    if job_config.dry_run:
      return SimpleNamespace(
          schema=[bigquery.SchemaField(name, "STRING") for name in columns]
      )
    scores = {"task_completion": 9, "efficiency": 8, "tool_usage": 7}
    return MagicMock(result=lambda: [{"session_id": "s1", **scores}])

  client = MagicMock(location="US")
  client.query.side_effect = query
  return client


_COLUMNS = ["timestamp", "session_id", "event_type", "content", "error_message"]


def _expected_lines(has_attributes):
  """The transcript of ``_EVENTS`` with or without the ``attributes`` column."""
  # Without the column any tool event could be a credential request.
  return [
      f"{event_type}: {content['tool']}"
      if event_type.startswith("TOOL_") and not has_attributes
      else line
      for (event_type, content, _, _), line in zip(_EVENTS, _LINES)
  ]


@pytest.mark.parametrize("has_attributes", [True, False])
def test_batch_evaluator_reads_a_table_with_or_without_attributes(
    connection, has_attributes
):
  client = _events_table_client(
      _COLUMNS + ["attributes"] if has_attributes else _COLUMNS
  )
  evaluator = BatchEvaluator("proj", "ds", client=client)
  results = asyncio.run(evaluator.evaluate_recent_sessions())
  assert [result.session_id for result in results] == ["s1"]

  query = client.query.call_args.args[0]
  lines = _transcript_lines(
      connection, query, _EVENTS, has_attributes=has_attributes
  )
  assert lines == _expected_lines(has_attributes)
  assert "s3cret" not in "".join(lines)


def _run_rejected_evaluation(client, dry_run):
  """Runs a batch whose query BigQuery rejects, and returns its query count.

  *dry_run* answers the query that checks for the ``attributes`` column.
  """

  def query(sql, job_config):
    if not job_config.dry_run:
      raise BadRequest("Invalid endpoint")
    return dry_run(sql, job_config)

  client.query.side_effect = query
  evaluator = BatchEvaluator("proj", "ds", client=client)
  assert asyncio.run(evaluator.evaluate_recent_sessions()) == []
  return sum(
      not call.kwargs["job_config"].dry_run
      for call in client.query.call_args_list
  )


@pytest.mark.parametrize("name", ["attributes", "ATTRIBUTES"])
def test_batch_evaluator_does_not_retry_another_bad_request(caplog, name):
  client = _events_table_client(_COLUMNS + [name])
  assert _run_rejected_evaluation(client, client.query.side_effect) == 1
  assert "Batch evaluation failed: 400 Invalid endpoint" in caplog.text


@pytest.mark.parametrize(
    "answer",
    [
        [SimpleNamespace(schema=None)],
        Forbidden("Access Denied"),
        ServiceUnavailable("Try again"),
        BadRequest("Unrecognized name: timestamp at [1:62]"),
        BadRequest("Unrecognized name: attributes_extra at [1:8]"),
        BadRequest("Unrecognized name: my_attributes at [1:8]"),
    ],
    ids=repr,
)
def test_batch_evaluator_reports_the_error_of_its_own_query(caplog, answer):
  # What the dry run answers must not replace the error the user has to see.
  dry_run = MagicMock(side_effect=answer)
  assert _run_rejected_evaluation(MagicMock(location="US"), dry_run) == 1
  dry_run.assert_called_once()
  assert "Batch evaluation failed: 400 Invalid endpoint" in caplog.text


@pytest.mark.parametrize(
    "message",
    [
        "POST https://bigquery.googleapis.com/bigquery/v2/projects/proj/jobs:"
        " Unrecognized name: attributes at [1:8]",
        "Unrecognized name: attributes; Did you mean attribute? at [1:8]",
        "Unrecognized name: `attributes` at [1:8]",
        "Unrecognized name: ATTRIBUTES at [1:8]",
    ],
)
def test_batch_evaluator_recognizes_the_missing_column_error(message):
  client = _events_table_client(_COLUMNS)
  answer = client.query.side_effect

  def query(sql, job_config):
    if job_config.dry_run:
      raise BadRequest(message)
    return answer(sql, job_config)

  client.query.side_effect = query
  evaluator = BatchEvaluator("proj", "ds", client=client)
  results = asyncio.run(evaluator.evaluate_recent_sessions())
  assert [result.session_id for result in results] == ["s1"]


@pytest.mark.parametrize("denied", ["user_id", "content_parts"])
def test_batch_evaluator_needs_no_access_to_columns_it_does_not_read(denied):
  client = _events_table_client(_COLUMNS + [denied], denied=[denied])
  evaluator = BatchEvaluator("proj", "ds", client=client)
  results = asyncio.run(evaluator.evaluate_recent_sessions())
  assert [result.session_id for result in results] == ["s1"]


def test_batch_evaluator_checks_for_attributes_with_a_labeled_dry_run():
  client = _events_table_client(_COLUMNS)
  evaluator = BatchEvaluator("proj", "ds", client=client)
  asyncio.run(evaluator.evaluate_recent_sessions())
  _, dry_run, _ = client.query.call_args_list
  # Without the filter, a table that requires one would reject the dry run.
  assert dry_run.args[0] == (
      "SELECT attributes FROM `proj.ds.agent_events`"
      " WHERE timestamp > CURRENT_TIMESTAMP()"
  )
  job_config = dry_run.kwargs["job_config"]
  assert job_config.dry_run
  assert job_config.labels["sdk_feature"] == "ai-ml"


def test_batch_evaluator_labels_every_query_before_it_changes_threads(
    monkeypatch,
):
  threads = []

  def label(job_config, **labels):
    threads.append(threading.current_thread())
    return with_sdk_labels(job_config, **labels)

  monkeypatch.setattr(ai_ml_integration, "with_sdk_labels", label)
  client = _events_table_client(_COLUMNS)
  evaluator = BatchEvaluator("proj", "ds", client=client)
  asyncio.run(evaluator.evaluate_recent_sessions())
  assert threads == [threading.current_thread()] * 3


def test_batch_evaluator_gives_each_query_its_own_job_config(
    caplog, monkeypatch
):
  table = _events_table_client(_COLUMNS)
  job_configs = []

  def query(self, sql, job_config):
    job_configs.append(job_config)
    return table.query(sql, job_config=job_config)

  monkeypatch.setattr(bigquery.Client, "query", query)
  client = LabeledBigQueryClient(
      project="proj", credentials=AnonymousCredentials(), location="US"
  )
  evaluator = BatchEvaluator("proj", "ds", client=client)
  results = asyncio.run(evaluator.evaluate_recent_sessions(days=3, limit=7))
  assert [result.session_id for result in results] == ["s1"]
  # The client adds its labels to the config, and warns if it finds them there.
  assert "reserved SDK label keys" not in caplog.text
  first, _, second = job_configs
  assert first is not second
  assert first.to_api_repr() == second.to_api_repr()
  parameters = {p.name: p.value for p in second.query_parameters}
  assert parameters == {"days": 3, "limit": 7}


def _total_limit_sql(query):
  """The SQL that cuts the whole transcript, which the model has to read."""
  cte = re.search(
      r"session_traces AS \(\s*(SELECT.*?FROM full_traces)\s*\)",
      query,
      re.DOTALL,
  )
  # Reading ``full_traces`` after the cut would skip the limit.
  assert re.findall(r"FROM (\w+_traces)", query[cte.end() :]) == [
      "session_traces"
  ]
  return cte[1]


def test_batch_evaluator_transcript_has_a_total_limit(connection):
  cut_sql = _total_limit_sql(_batch_evaluation_query())
  connection.execute("CREATE TABLE full_traces (session_id, trace_text)")
  connection.executemany(
      "INSERT INTO full_traces VALUES (?, ?)",
      [("long", "y" * 200_001), ("short", "y" * 200_000)],
  )
  assert connection.execute(cut_sql).fetchall() == [
      ("long", _cut("y" * 200_001, 200_000)),
      ("short", "y" * 200_000),
  ]


@_TEMPLATES
def test_bigquery_judge_transcript_has_a_total_limit(connection, template):
  cut_sql = _total_limit_sql(template)
  connection.execute(
      "CREATE TABLE full_traces (session_id, trace_text, final_response)"
  )
  connection.executemany(
      "INSERT INTO full_traces VALUES (?, ?, ?)",
      [("long", "y" * 200_001, "a"), ("short", "y" * 200_000, "b")],
  )
  assert connection.execute(cut_sql).fetchall() == [
      ("long", _cut("y" * 200_001, 200_000), "a"),
      ("short", "y" * 200_000, "b"),
  ]


def _bigframes_queries(method, read=lambda query: None):
  """The queries that a ``BigFramesEvaluator`` method sends to BigQuery.

  *read* gets each one and can raise the error that BigQuery answers with.
  """
  text = MagicMock()
  text.__radd__ = MagicMock()
  frame = MagicMock()
  frame.__getitem__.return_value = text
  queries = []

  def read_gbq(query):
    queries.append(query)
    read(query)
    return frame

  pandas = MagicMock(read_gbq=read_gbq)
  modules = {
      "bigframes": MagicMock(pandas=pandas),
      "bigframes.pandas": pandas,
      "bigframes.bigquery": MagicMock(),
  }
  with patch.dict(sys.modules, modules):
    getattr(BigFramesEvaluator("proj", "ds"), method)(max_sessions=2)
  return queries


_BIGFRAMES_METHODS = pytest.mark.parametrize(
    "method", ["evaluate_sessions", "extract_facets"]
)


def _run_bigframes_query(connection, query, events, has_attributes=True):
  """The rows that the whole *query* returns.

  Each of the *events* is a session ID, a timestamp and an item like the ones
  in ``_EVENTS``.
  """
  connection.execute(
      "CREATE TABLE `proj.ds.agent_events` (session_id, timestamp, event_type,"
      " content, error_message, attributes, agent)"
  )
  connection.executemany(
      "INSERT INTO `proj.ds.agent_events` VALUES (?, ?, ?, ?, ?, ?, 'shop')",
      [
          (
              session_id,
              timestamp,
              event_type,
              None if content is None else json.dumps(content),
              error,
              None if attributes is None else json.dumps(attributes),
          )
          for session_id, timestamp, (
              event_type,
              content,
              error,
              attributes,
          ) in events
      ],
  )
  if not has_attributes:
    connection.execute(
        "ALTER TABLE `proj.ds.agent_events` DROP COLUMN attributes"
    )
  query, count = re.subn(r" ORDER BY timestamp\)", ", timestamp)", query)
  assert count == 1
  return connection.execute(query).fetchall()


@_BIGFRAMES_METHODS
@pytest.mark.parametrize("has_attributes", [True, False])
def test_bigframes_evaluator_transcript_lines(
    connection, method, has_attributes
):
  def read(query):
    if "attributes" in query and not has_attributes:
      raise BadRequest("Unrecognized name: attributes at [1:99]")

  queries = _bigframes_queries(method, read)
  ((session_id, transcript),) = _run_bigframes_query(
      connection,
      queries[-1],
      [("s1", n, event) for n, event in enumerate(_EVENTS)],
      has_attributes=has_attributes,
  )
  expected = _expected_lines(has_attributes)
  if method == "extract_facets":
    expected = [line.replace(":", " [shop]:", 1) for line in expected]
  assert session_id == "s1"
  assert transcript == "\n".join(expected)
  assert "s3cret" not in transcript
  assert len(queries) == (1 if has_attributes else 2)


@_BIGFRAMES_METHODS
@pytest.mark.parametrize(
    "error",
    [
        BadRequest("Syntax error: Unexpected end of script at [1:9]"),
        BadRequest("Unrecognized name: attributes_extra at [1:9]"),
        Forbidden("Access Denied: no permission on column attributes"),
        Forbidden("Unrecognized name: attributes at [1:9]"),
    ],
    ids=["syntax", "other_column", "denied", "not_a_bad_request"],
)
def test_bigframes_evaluator_raises_another_error(method, error):
  read = MagicMock(side_effect=error)
  with pytest.raises(type(error)) as raised:
    _bigframes_queries(method, read)
  assert raised.value is error
  read.assert_called_once()


def _reply(text, event_type="LLM_RESPONSE"):
  return (event_type, {"response": text}, None, None)


@_BIGFRAMES_METHODS
def test_bigframes_evaluator_transcript_has_a_total_limit(connection, method):
  """The sessions that ended last come first, each cut to the limit."""
  (query,) = _bigframes_queries(method)
  label = "LLM_RESPONSE: "
  if method == "extract_facets":
    label = "LLM_RESPONSE [shop]: "
  text = "y" * (200_000 - len(label))
  rows = _run_bigframes_query(
      connection,
      query,
      [
          ("old", 2, _reply("Ships today.")),
          ("short", 3, _reply(text)),
          # The first session to start is the last one to end.
          ("long", 4, _reply("Ships today.")),
          ("long", 1, _reply(text)),
      ],
  )
  assert rows == [
      ("long", f"{label}{text} ... [truncated]"),
      ("short", f"{label}{text}"),
  ]


def test_bigframes_evaluator_skips_a_session_with_almost_no_text(connection):
  (query,) = _bigframes_queries("evaluate_sessions")
  rows = _run_bigframes_query(
      connection,
      query,
      [
          ("ten", 2, _reply("12345", event_type="LOG")),
          ("eleven", 1, _reply("123456", event_type="LOG")),
      ],
  )
  assert rows == [("eleven", "LOG: 123456")]


def _api_transcript(events):
  """The transcript the Gemini API judge gets for *events*."""
  spans = [
      Span(
          event_type=event_type,
          agent="orders",
          timestamp=_T0 + timedelta(seconds=n),
          content=content,
          error_message=error_message,
          attributes=attributes or {},
      )
      for n, (event_type, content, error_message, attributes) in enumerate(
          events
      )
  ]
  seen = []

  class _Judge:

    async def evaluate_session(self, trace_text, final_response):
      seen.append(trace_text)
      return SessionScore(session_id="", scores={}, passed=True)

  client = Client(
      project_id="proj",
      dataset_id="ds",
      verify_schema=False,
      bq_client=MagicMock(),
  )
  trace = Trace(trace_id="t1", session_id="s1", spans=spans)
  asyncio.run(client._run_api_judge(_Judge(), [trace]))
  return seen[0]


@pytest.mark.parametrize("event, line", list(zip(_EVENTS, _LINES)))
def test_api_judge_transcript_matches_the_bigquery_judges(event, line):
  assert _api_transcript([event]) == line


def test_api_judge_transcript_has_one_line_per_event():
  events, lines = _EVENTS[:5], _LINES[:5]
  assert _api_transcript(events) == "\n".join(lines)


@pytest.mark.parametrize("extra", [0, 1])
def test_api_judge_transcript_has_a_total_limit(extra):
  text = "y" * (200_000 - len("LLM_RESPONSE: ") + extra)
  full = f"LLM_RESPONSE: {text}"
  transcript = _api_transcript(
      [("LLM_RESPONSE", {"response": text}, None, None)]
  )
  assert transcript == (_cut(full, 200_000) if extra else full)


def test_api_judge_transcript_reads_any_mapping():
  args = MappingProxyType({"a": MappingProxyType({"b": 1})})
  content = MappingProxyType({"tool": "t", "args": args})
  part = MappingProxyType({"text": "Ships."})
  artifacts = (MappingProxyType({"parts": (part,)}),)
  assert (
      _api_transcript(
          [
              ("TOOL_STARTING", content, None, None),
              ("A2A_INTERACTION", {"artifacts": artifacts}, None, None),
          ]
      )
      == 'TOOL_STARTING: {"tool":"t","args":{"a":{"b":1}}}\nA2A_INTERACTION: Ships.'
  )


@pytest.mark.parametrize(
    "event_type",
    [
        EventType.HITL_CREDENTIAL_REQUEST,
        EventType.HITL_CREDENTIAL_REQUEST_COMPLETED,
    ],
)
def test_api_judge_hides_credentials_for_an_enum_event_type(event_type):
  content = {"tool": "login", "args": {"client_secret": "s3cret"}}
  transcript = _api_transcript([(event_type, content, None, None)])
  assert transcript == f"{event_type.value}: login"


def test_api_judge_hides_a_paused_credential_request_in_any_mapping():
  content = {"tool": "login", "args": {"client_secret": "s3cret"}}
  adk = MappingProxyType({"pause_kind": "hitl_credential"})
  attributes = MappingProxyType({"adk": adk})
  event = (EventType.TOOL_PAUSED, content, None, attributes)
  assert _api_transcript([event]) == "TOOL_PAUSED: login"


def test_api_judge_accepts_a_state_delta_without_attributes():
  span = Span(
      event_type="STATE_DELTA",
      agent="orders",
      timestamp=_T0,
      content={"a": 1},
      attributes=None,
  )
  assert _judge_event_text(span) == "keys: a"
