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
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.system_evaluator import SessionScore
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
    # A large tool result is cut.
    (
        ("TOOL_COMPLETED", {"tool": "search", "result": _LONG}, None),
        "TOOL_COMPLETED: " + _cut(f'{{"tool":"search","result":"{_LONG}"}}'),
    ),
]
_EVENTS = [event for event, _ in _CASES]
_LINES = [line for _, line in _CASES]


def _json_query(document, path):
  """JSON_QUERY: the value at *path* as JSON text, else NULL."""
  value = json.loads(document) if document is not None else None
  for key, index in re.findall(r"\.(\w+)|\[(\d+)\]", path):
    try:
      value = value[key] if key else value[int(index)]
    except (KeyError, IndexError, TypeError):
      return None
  return json.dumps(value, separators=(",", ":"))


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
  return json.dumps(json.loads(document), separators=(",", ":"))


def _concat(*parts):
  return None if None in parts else "".join(parts)


@pytest.fixture
def connection():
  """SQLite with the BigQuery functions that the judge queries call."""
  db = sqlite3.connect(":memory:")
  db.create_function("JSON_QUERY", 2, _json_query)
  db.create_function("JSON_VALUE", 2, _json_value)
  db.create_function("JSON_TYPE", 1, _json_type)
  db.create_function("TO_JSON_STRING", 1, _to_json_string)
  db.create_function("CONCAT", -1, _concat)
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


@_TEMPLATES
def test_bigquery_judge_transcript_lines(connection, template):
  line_sql = re.search(
      r"STRING_AGG\((.*?),\s*'\\n' ORDER BY timestamp", template, re.DOTALL
  )[1]
  connection.execute(
      "CREATE TABLE agent_events (event_type, content, error_message)"
  )
  connection.executemany(
      "INSERT INTO agent_events VALUES (?, ?, ?)",
      [
          (event_type, None if content is None else json.dumps(content), error)
          for event_type, content, error in _EVENTS
      ],
  )
  rows = connection.execute(
      f"SELECT {line_sql} FROM agent_events ORDER BY rowid"
  )
  assert [line for (line,) in rows] == _LINES


@_TEMPLATES
def test_bigquery_judge_transcript_has_a_total_limit(connection, template):
  cut_sql = re.search(
      r"session_traces AS \(\s*(SELECT.*?FROM full_traces)", template, re.DOTALL
  )[1]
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


def _api_transcript(events):
  """The transcript the Gemini API judge gets for *events*."""
  spans = [
      Span(
          event_type=event_type,
          agent="orders",
          timestamp=_T0 + timedelta(seconds=n),
          content=content,
          error_message=error_message,
      )
      for n, (event_type, content, error_message) in enumerate(events)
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


@pytest.mark.parametrize("event, line", _CASES)
def test_api_judge_transcript_matches_the_bigquery_judges(event, line):
  assert _api_transcript([event]) == line


def test_api_judge_transcript_has_a_total_limit():
  events = [("USER_MESSAGE_RECEIVED", {"text_summary": "y" * 300_000}, None)]
  transcript = _api_transcript(events)
  assert transcript == _cut("USER_MESSAGE_RECEIVED: " + "y" * 300_000, 200_000)


def test_api_judge_transcript_reads_any_mapping():
  content = MappingProxyType({"tool": "t", "args": MappingProxyType({"a": 1})})
  assert _api_transcript([("TOOL_STARTING", content, None)]) == (
      'TOOL_STARTING: {"tool":"t","args":{"a":1}}'
  )
