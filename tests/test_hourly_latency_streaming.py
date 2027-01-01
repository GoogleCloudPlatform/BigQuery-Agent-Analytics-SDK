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
"""``AnomalyDetector`` counts a streamed model call once in hourly latency.

With streaming on, the ADK plugin logs one ``LLM_RESPONSE`` per chunk. The
rows share the call's span, and each has the latency so far. The ``AI.*`` and
``ML.*`` functions only run in BigQuery, so these tests run the queries that
feed them on SQLite and check the hourly averages that they would get.
"""

from __future__ import annotations

import json
import re
import sqlite3
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.ai_ml_integration import AnomalyDetector

# Timestamps are in minutes. It is half past the hour.
_HOUR = 60
_DAY = 24 * _HOUR
_NOW = 1000 * _DAY + 30
_UNITS = {"HOUR": _HOUR, "DAY": _DAY}

# The detector looks at 24 hours, after 30 days of history.
_CUTOFF = 999 * _DAY
_RECENT = _NOW - 30 - 2 * _HOUR
_PAST = _CUTOFF - 2 * _HOUR


def _detect(detector):
  return detector.detect_latency_anomalies(since_hours=24, training_days=30)


def _forecast(detector):
  return detector.forecast_latency(training_days=30)


def _train(detector):
  return detector.train_latency_model(training_days=30)


# Every input: the call, whether it is the legacy path, the position of the
# input in the query, and an hour that the input covers.
_every_input = pytest.mark.parametrize(
    "call, legacy, position, hour",
    [
        pytest.param(_detect, False, 0, _PAST, id="detect-history"),
        pytest.param(_detect, False, 1, _RECENT, id="detect-recent"),
        pytest.param(_detect, True, 0, _RECENT, id="legacy-detect"),
        pytest.param(_forecast, False, 0, _RECENT, id="forecast"),
        pytest.param(_train, True, 0, _RECENT, id="legacy-train"),
    ],
)


def _json_value(document, path):
  if document is None:
    return None
  return json.loads(document).get(path.removeprefix("$."))


def _reply(timestamp, total_ms, span_id="a", trace_id="t", session_id="s"):
  latency = json.dumps({} if total_ms is None else {"total_ms": total_ms})
  return (session_id, timestamp, "LLM_RESPONSE", trace_id, span_id, latency)


async def _inputs(rows, call, legacy=False):
  """Returns the average latency by hour, for each input of the query."""
  client = MagicMock()
  client.query.return_value.result.return_value = []
  await call(
      AnomalyDetector("p", "d", client=client, use_legacy_anomaly_model=legacy)
  )
  sql = client.query.call_args.args[0]
  job_config = client.query.call_args.kwargs["job_config"]
  parameters = {p.name: p.value for p in job_config.query_parameters}

  db = sqlite3.connect(":memory:")
  db.create_function("JSON_EXTRACT_SCALAR", 2, _json_value)
  db.create_function("TIMESTAMP_TRUNC", 2, lambda t, unit: t - t % _UNITS[unit])
  db.create_function(
      "TIMESTAMP_SUB", 3, lambda t, n, unit: t - n * _UNITS[unit]
  )
  db.execute(
      "CREATE TABLE `p.d.agent_events` (session_id, timestamp, event_type,"
      " trace_id, span_id, latency_ms)"
  )
  db.executemany(
      "INSERT INTO `p.d.agent_events` VALUES (?, ?, ?, ?, ?, ?)", rows
  )
  sql = sql.replace("CURRENT_TIMESTAMP()", str(_NOW))
  sql = re.sub(r"INTERVAL (@\w+) (\w+)", r"\1, '\2'", sql)
  sql = sql.replace(", HOUR)", ", 'HOUR')")
  inputs = re.findall(
      r"(?:WITH|SELECT\s+TIMESTAMP_TRUNC).*?HAVING avg_latency IS NOT NULL",
      sql,
      re.DOTALL,
  )
  return [dict(db.execute(query, parameters).fetchall()) for query in inputs]


@_every_input
@pytest.mark.asyncio
async def test_streamed_call_counts_once(call, legacy, position, hour):
  plain = _reply(hour, 1000, "a")
  chunks = [_reply(hour + n, 400 * n, "b") for n in (1, 2, 3)]

  inputs = await _inputs([plain, *chunks], call, legacy)
  assert inputs[position] == {hour: 1100}
  # The same calls without streaming log only the last row.
  assert await _inputs([plain, chunks[-1]], call, legacy) == inputs


@_every_input
@pytest.mark.parametrize(
    "trace_id, span_id", [(None, "a"), ("", "a"), ("t", None), ("t", "")]
)
@pytest.mark.asyncio
async def test_replies_without_a_span_all_count(
    call, legacy, position, hour, trace_id, span_id
):
  rows = [_reply(hour, ms, span_id, trace_id) for ms in (100, 100, 400)]
  inputs = await _inputs(rows, call, legacy)
  assert inputs[position] == {hour: 200}


@_every_input
@pytest.mark.asyncio
async def test_calls_in_other_sessions_and_traces_count(
    call, legacy, position, hour
):
  rows = [
      _reply(hour, 100),
      _reply(hour, 200, session_id="s2"),
      _reply(hour, 300, trace_id="t2"),
      _reply(hour, 600, span_id="b"),
  ]
  assert (await _inputs(rows, call, legacy))[position] == {hour: 300}


@_every_input
@pytest.mark.parametrize("last", [300, None])
@pytest.mark.parametrize("final_first", [True, False])
@pytest.mark.asyncio
async def test_chunks_with_one_timestamp(
    call, legacy, position, hour, last, final_first
):
  rows = [_reply(hour, 900), _reply(hour, last)]
  if not final_first:
    rows.reverse()
  assert (await _inputs(rows, call, legacy))[position] == {hour: 900}


@_every_input
@pytest.mark.asyncio
async def test_call_counts_in_the_hour_it_finishes(
    call, legacy, position, hour
):
  rows = [_reply(hour + 59, 300), _reply(hour + 61, 5000)]
  inputs = await _inputs(rows, call, legacy)
  assert inputs[position] == {hour + _HOUR: 5000}


@_every_input
@pytest.mark.asyncio
async def test_only_replies_with_a_latency_count(call, legacy, position, hour):
  rows = [
      _reply(hour, 900),
      ("s", hour, "TOOL_COMPLETED", "t", "a", '{"total_ms": 9000}'),
      ("s", hour, "TOOL_COMPLETED", "t", None, '{"total_ms": 9000}'),
      ("s", hour + _HOUR, "LLM_RESPONSE", "t", "a", None),
      _reply(hour + _HOUR, None, "b"),
  ]
  assert (await _inputs(rows, call, legacy))[position] == {hour: 900}


@_every_input
@pytest.mark.asyncio
async def test_call_of_zero_ms_counts(call, legacy, position, hour):
  rows = [_reply(hour, 0, "a"), _reply(hour, 1000, "b")]
  assert (await _inputs(rows, call, legacy))[position] == {hour: 500}


@pytest.mark.asyncio
async def test_call_that_streams_across_the_cutoff_is_recent():
  rows = [
      _reply(_CUTOFF - 2, 700, "finished"),
      _reply(_CUTOFF - 1, 300, "a"),
      _reply(_CUTOFF + 1, 5000, "a"),
  ]
  history, recent = await _inputs(rows, _detect)
  assert history == {_CUTOFF - _HOUR: 700}
  assert recent == {_CUTOFF: 5000}


@pytest.mark.asyncio
async def test_last_chunk_without_a_latency_does_not_move_the_call():
  rows = [_reply(_CUTOFF - 1, 700), _reply(_CUTOFF + 1, None)]
  history, recent = await _inputs(rows, _detect)
  assert history == {_CUTOFF - _HOUR: 700}
  assert recent == {}


@pytest.mark.asyncio
async def test_call_at_the_cutoff_is_recent():
  history, recent = await _inputs([_reply(_CUTOFF, 700)], _detect)
  assert history == {}
  assert recent == {_CUTOFF: 700}


@pytest.mark.parametrize(
    "call, legacy, start",
    [
        pytest.param(_detect, False, _NOW - 30 * _DAY, id="detect"),
        pytest.param(_detect, True, _NOW - _DAY, id="legacy-detect"),
        pytest.param(_forecast, False, _NOW - 30 * _DAY, id="forecast"),
        pytest.param(_train, True, _NOW - 30 * _DAY, id="legacy-train"),
    ],
)
@pytest.mark.asyncio
async def test_calls_before_the_window_are_not_read(call, legacy, start):
  rows = [
      _reply(start, 700, "before"),
      _reply(start, 300, "a"),
      _reply(start + 1, 900, "a"),
  ]
  inputs = await _inputs(rows, call, legacy)
  assert inputs[0] == {start - 30: 900}
