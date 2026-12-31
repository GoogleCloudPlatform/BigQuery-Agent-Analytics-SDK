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
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.system_evaluator import SessionScore
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
_QUESTION = "What does order 1042 cost, and when will it arrive? " * 4
_EVENTS = [
    ("USER_MESSAGE_RECEIVED", {"text_summary": _QUESTION}),
    ("LLM_RESPONSE", {"response": "call: get_order"}),
    ("TOOL_STARTING", {"tool": "get_order", "args": {"order_id": 1042}}),
    (
        "TOOL_COMPLETED",
        {"tool": "get_order", "result": {"total": "$87.50", "eta": "May 3"}},
    ),
    (
        "A2A_INTERACTION",
        {"artifacts": [{"parts": [{"kind": "text", "text": "Ships today."}]}]},
    ),
    ("LLM_RESPONSE", {"response": "It costs $87.50 and arrives May 3."}),
    ("INVOCATION_COMPLETED", None),
]
_LINES = [
    f"USER_MESSAGE_RECEIVED: {_QUESTION}",
    "LLM_RESPONSE: call: get_order",
    'TOOL_STARTING: {"tool": "get_order", "args": {"order_id": 1042}}',
    (
        'TOOL_COMPLETED: {"tool": "get_order", "result": {"total": "$87.50",'
        ' "eta": "May 3"}}'
    ),
    "A2A_INTERACTION: Ships today.",
    "LLM_RESPONSE: It costs $87.50 and arrives May 3.",
    "INVOCATION_COMPLETED: ",
]


def _json_value(document, path):
  """JSON_VALUE: the scalar at *path* as text, else NULL."""
  value = json.loads(document) if document is not None else None
  for key, index in re.findall(r"\.(\w+)|\[(\d+)\]", path):
    try:
      value = value[key] if key else value[int(index)]
    except (KeyError, IndexError, TypeError):
      return None
  if value is None or isinstance(value, (dict, list)):
    return None
  return value if isinstance(value, str) else json.dumps(value)


@pytest.mark.parametrize(
    "template",
    [
        evaluators._AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE,
        evaluators._LEGACY_LLM_JUDGE_BATCH_QUERY,
    ],
    ids=["ai_generate", "ml_generate_text"],
)
def test_bigquery_judge_transcript_keeps_tool_arguments_and_results(template):
  line_sql = re.search(
      r"STRING_AGG\((.*?),\s*'\\n' ORDER BY timestamp", template, re.DOTALL
  )[1]
  connection = sqlite3.connect(":memory:")
  connection.create_function("JSON_VALUE", 2, _json_value)
  connection.create_function("TO_JSON_STRING", 1, lambda document: document)
  connection.create_function("CONCAT", -1, lambda *parts: "".join(parts))
  connection.execute("CREATE TABLE agent_events (event_type, content)")
  connection.executemany(
      "INSERT INTO agent_events VALUES (?, ?)",
      [
          (event_type, json.dumps(content) if content is not None else None)
          for event_type, content in _EVENTS
      ],
  )
  rows = connection.execute(
      f"SELECT {line_sql} FROM agent_events ORDER BY rowid"
  )
  assert [line for (line,) in rows] == _LINES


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


def test_api_judge_transcript_matches_the_bigquery_judges():
  events = [(event_type, content, None) for event_type, content in _EVENTS]
  assert _api_transcript(events) == "\n".join(_LINES)


def test_api_judge_transcript_keeps_error_messages():
  events = [("TOOL_ERROR", {"tool": "get_order"}, "Order not found")]
  assert _api_transcript(events) == "TOOL_ERROR: Order not found"
