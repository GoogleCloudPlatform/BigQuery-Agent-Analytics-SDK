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
"""The code evaluators count a streamed model call once.

With streaming on, the ADK plugin logs one ``LLM_RESPONSE`` per chunk. The
rows share the call's span, and each has the token counts and latency so far.
``Client.evaluate`` runs here against SQLite, with the BigQuery functions that
the session summary query calls registered as Python functions.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.evaluators import SystemEvaluator


def _json_value(document, path):
  value = json.loads(document) if document else None
  for key in path.removeprefix("$.").split("."):
    value = value.get(key) if isinstance(value, dict) else None
  return value


class _CountIf:

  def __init__(self):
    self._count = 0

  def step(self, condition):
    self._count += bool(condition)

  def finalize(self):
    return self._count


class _SQLiteBigQuery:
  """Runs the client's queries over one ``p.d.agent_events`` table."""

  location = "US"

  def __init__(self, rows):
    self._db = sqlite3.connect(":memory:", check_same_thread=False)
    self._db.row_factory = sqlite3.Row
    self._db.create_function("JSON_VALUE", 2, _json_value)
    self._db.create_function(
        "ENDS_WITH", 2, lambda s, end: s.endswith(end) if s else None
    )
    self._db.create_function("TIMESTAMP_DIFF", 3, lambda a, b, _: a - b)
    self._db.create_aggregate("COUNTIF", 1, _CountIf)
    self._db.execute(
        "CREATE TABLE `p.d.agent_events` (session_id, timestamp, event_type,"
        " trace_id, span_id, content, attributes, latency_ms, status,"
        " error_message)"
    )
    self._db.executemany(
        "INSERT INTO `p.d.agent_events`"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OK', ?)",
        rows,
    )

  def query(self, sql, job_config=None):
    sql = sql.replace("SAFE_CAST", "CAST").replace(
        "MILLISECOND", "'MILLISECOND'"
    )
    parameters = {p.name: p.value for p in job_config.query_parameters}
    rows = [dict(row) for row in self._db.execute(sql, parameters)]
    job = MagicMock()
    job.result.return_value = rows
    return job


def _row(
    timestamp,
    event_type,
    span_id="a",
    trace_id="t",
    session_id="s",
    content=None,
    attributes=None,
    latency=None,
    error=None,
):
  return (
      session_id,
      timestamp,
      event_type,
      trace_id,
      span_id,
      json.dumps(content or {}),
      json.dumps(attributes or {}),
      json.dumps(latency or {}),
      error,
  )


def _reply(timestamp, span_id, output_tokens, total_ms, ttft=100, **fields):
  """One LLM_RESPONSE row of a call that read 1,000 tokens."""
  usage = {
      "prompt": 1000,
      "completion": output_tokens,
      "total": 1000 + output_tokens,
  }
  return _row(
      timestamp,
      "LLM_RESPONSE",
      span_id,
      content={"response": "text: '...'", "usage": usage},
      latency={"total_ms": total_ms, "time_to_first_token_ms": ttft},
      **fields,
  )


def _scores(rows, metric, evaluator):
  client = Client(
      project_id="p",
      dataset_id="d",
      verify_schema=False,
      bq_client=_SQLiteBigQuery(rows),
  )
  return {
      score.session_id: score.details[f"metric_{metric}"]["observed"]
      for score in client.evaluate(evaluator=evaluator).session_scores
  }


def _observed(rows, metric, evaluator):
  return _scores(rows, metric, evaluator)["s"]


def _total(key):
  """An evaluator that reports one column of the session summary."""
  return SystemEvaluator().add_metric(key, lambda s: 1.0, observed_key=key)


_EVALUATORS = [
    ("token_efficiency", SystemEvaluator.token_efficiency(), 2060),
    (
        "cost",
        SystemEvaluator.cost_per_session(
            input_cost_per_1k=1.0, output_cost_per_1k=10.0
        ),
        pytest.approx(2.6),
    ),
    ("latency", SystemEvaluator.latency(), 550.0),
    ("ttft", SystemEvaluator.ttft(), 250.0),
]


@pytest.mark.parametrize("metric, evaluator, expected", _EVALUATORS)
def test_streamed_call_counts_once(metric, evaluator, expected):
  first_call = _reply(1, "a", 20, 200, ttft=200)
  streamed = [
      _reply(2, "b", 10, 300, ttft=300),
      _reply(3, "b", 20, 600, ttft=300),
      _reply(4, "b", 40, 880, ttft=300),
      _reply(5, "b", 40, 900, ttft=300),
  ]

  assert _observed([first_call, *streamed], metric, evaluator) == expected
  # The same session without streaming logs only the last row.
  assert _observed([first_call, streamed[-1]], metric, evaluator) == expected


@pytest.mark.parametrize(
    "trace_id, span_id", [(None, "a"), ("", "a"), ("t", None), ("t", "")]
)
def test_replies_without_a_span_all_count(trace_id, span_id):
  rows = [_reply(n, span_id, 50, 200, trace_id=trace_id) for n in range(3)]
  evaluator = SystemEvaluator.token_efficiency()
  assert _observed(rows, "token_efficiency", evaluator) == 3150


@pytest.mark.parametrize("metric, evaluator, expected", _EVALUATORS)
@pytest.mark.parametrize("final_first", [True, False])
def test_chunks_with_one_timestamp(metric, evaluator, expected, final_first):
  chunks = [
      _reply(2, "b", 10, 300, ttft=300),
      _reply(2, "b", 40, 900, ttft=300),
  ]
  if final_first:
    chunks.reverse()
  rows = [_reply(1, "a", 20, 200, ttft=200), *chunks]
  assert _observed(rows, metric, evaluator) == expected


def test_last_chunk_without_usage_keeps_the_counts():
  last = _row(3, "LLM_RESPONSE", latency={"total_ms": 900}, error="MAX_TOKENS")
  rows = [_reply(2, "a", 40, 300), last]
  assert _observed(rows, "total_tokens", _total("total_tokens")) == 1040
  assert _observed(rows, "latency", SystemEvaluator.latency()) == 900.0
  assert _observed(rows, "has_error", _total("has_error"))


@pytest.mark.parametrize(
    "counts, expected",
    [
        ({}, 0),
        ({"input_tokens": 7}, 7),
        ({"output_tokens": 5}, 5),
        ({"input_tokens": 7, "output_tokens": 5}, 12),
        # A chunk without counts must not hide a corrupt one.
        ({"input_tokens": -7}, -7),
    ],
)
def test_total_tokens_ignores_a_chunk_without_counts(counts, expected):
  rows = [
      _row(1, "LLM_RESPONSE", attributes=counts),
      _row(2, "LLM_RESPONSE"),
  ]
  assert _observed(rows, "total_tokens", _total("total_tokens")) == expected


@pytest.mark.parametrize("partial", [(1000, None), (500, 300)])
def test_cache_hit_rate_of_a_streamed_call(partial):
  def chunk(prompt, cached):
    usage = {"prompt_token_count": prompt, "cached_content_token_count": cached}
    return _row(2, "LLM_RESPONSE", attributes={"usage_metadata": usage})

  rows = [chunk(*partial), chunk(1000, 800)]
  evaluator = SystemEvaluator.context_cache_hit_rate()
  assert _observed(rows, "context_cache_hit_rate", evaluator) == 0.8
  key = "cache_telemetry_events"
  assert _observed(rows, key, _total(key)) == 1


def test_calls_in_other_sessions_and_traces_count():
  rows = [
      _reply(1, "a", 10, 200),
      _reply(1, "a", 20, 200, trace_id="t2"),
      _reply(1, "a", 30, 200, session_id="s2"),
  ]
  evaluator = SystemEvaluator.token_efficiency()
  observed = _scores(rows, "token_efficiency", evaluator)
  assert observed == {"s": 2030, "s2": 1030}


def test_session_latency_spans_every_chunk():
  rows = [_reply(n, "a", 40, 200) for n in (10, 20, 50)]
  key = "total_latency_ms"
  assert _observed(rows, key, _total(key)) == 40


def test_other_events_on_one_span_all_count():
  # A resumed tool is logged on the invocation's span.
  types = ["TOOL_STARTING", "TOOL_ERROR", "TOOL_STARTING", "TOOL_ERROR"]
  rows = [_row(n, event_type) for n, event_type in enumerate(types)]
  evaluator = SystemEvaluator.error_rate()
  assert _observed(rows, "error_rate", evaluator) == 1.0
  rows += [
      _row(4, None),
      _row(5, None),
      _row(6, "LLM_REQUEST"),
      _reply(7, "a", 10, 200),
      _reply(8, "a", 40, 900),
      _row(8, "AGENT_COMPLETED"),
  ]
  assert _observed(rows, "total_events", _total("total_events")) == 9
  assert _observed(rows, "total_tokens", _total("total_tokens")) == 1040
