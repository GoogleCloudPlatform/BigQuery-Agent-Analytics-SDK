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
"""Session memory counts a streamed model call once before LIMIT.

With streaming on, the ADK plugin logs one ``LLM_RESPONSE`` per chunk, all
sharing the call's ``(session_id, trace_id, span_id)``.
``BigQuerySessionMemory.get_recent_context`` and
``BigQueryMemoryService.get_session_context`` run their full SQL verbatim
against SQLite here so the CTEs, deduplication and ``LIMIT @max_events`` are
tested end to end.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.memory_service import BigQueryMemoryService
from bigquery_agent_analytics.memory_service import BigQuerySessionMemory

_START = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _json_extract_scalar(document, path):
  if document is None:
    return None
  value = json.loads(document)
  for key in path.removeprefix("$.").split("."):
    if not isinstance(value, dict) or key not in value:
      return None
    value = value[key]
  if value is None or isinstance(value, (dict, list)):
    return None
  if isinstance(value, bool):
    return "true" if value else "false"
  return str(value)


class _SQLiteBigQuery:
  """Runs ``_RECENT_CONTEXT_QUERY`` verbatim over ``p.d.agent_events``."""

  def __init__(self, rows):
    self._db = sqlite3.connect(":memory:", check_same_thread=False)
    self._db.row_factory = sqlite3.Row
    self._db.create_function("JSON_EXTRACT_SCALAR", 2, _json_extract_scalar)
    self._db.execute(
        "CREATE TABLE `p.d.agent_events` (session_id, user_id, event_type,"
        " timestamp, trace_id, span_id, content, agent)"
    )
    self._db.executemany(
        "INSERT INTO `p.d.agent_events` VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    self.last_rows = []

  def query(self, sql, job_config=None):
    parameters = {p.name: p.value for p in job_config.query_parameters}
    rows = []
    for raw in self._db.execute(sql, parameters):
      row = dict(raw)
      if isinstance(row.get("timestamp"), str):
        row["timestamp"] = datetime.fromisoformat(row["timestamp"])
      rows.append(row)
    self.last_rows = rows
    job = MagicMock()
    job.result.return_value = rows
    return job


def _ts(seconds):
  return (_START + timedelta(seconds=seconds)).isoformat(
      timespec="microseconds"
  )


def _row(
    seconds,
    event_type,
    *,
    session_id="s1",
    user_id="u1",
    trace_id="t1",
    span_id="sp1",
    content=None,
    agent="agent",
):
  return (
      session_id,
      user_id,
      event_type,
      None if seconds is None else _ts(seconds),
      trace_id,
      span_id,
      None if content is None else json.dumps(content),
      agent,
  )


def _user(seconds, text, *, session_id="s1", user_id="u1", span_id="u-sp"):
  return _row(
      seconds,
      "USER_MESSAGE_RECEIVED",
      session_id=session_id,
      user_id=user_id,
      span_id=span_id,
      content={"text_summary": text},
  )


def _reply(
    seconds,
    response,
    *,
    session_id="s1",
    user_id="u1",
    trace_id="t1",
    span_id="sp1",
    text_summary=None,
):
  content = {}
  if response is not None:
    content["response"] = response
  if text_summary is not None:
    content["text_summary"] = text_summary
  return _row(
      seconds,
      "LLM_RESPONSE",
      session_id=session_id,
      user_id=user_id,
      trace_id=trace_id,
      span_id=span_id,
      content=content,
  )


def _episodes_map(episodes):
  return {
      ep.session_id: (ep.user_message, ep.agent_response) for ep in episodes
  }


def _streamed_sessions(chunks_per_call, num_sessions=5):
  """Builds past sessions where each reply streams ``chunks_per_call`` rows."""
  rows = []
  t = 0
  for i in range(1, num_sessions + 1):
    sid = f"s{i}"
    rows.append(_user(t, f"Question {i}", session_id=sid))
    t += 1
    for c in range(1, chunks_per_call + 1):
      text = (
          f"Final answer {i}" if c == chunks_per_call else f"chunk {c} of {i}"
      )
      rows.append(
          _reply(t, text, session_id=sid, trace_id=f"t{i}", span_id="a")
      )
      t += 1
  # Current session and another user's session must still be excluded.
  rows.append(_user(t, "Current question", session_id="current"))
  rows.append(_reply(t + 1, "Current answer", session_id="current"))
  rows.append(
      _user(t + 2, "Other user question", session_id="s-other", user_id="u2")
  )
  rows.append(
      _reply(t + 3, "Other user answer", session_id="s-other", user_id="u2")
  )
  return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks_per_call", [20, 60])
@pytest.mark.parametrize("via_service", [False, True])
async def test_streamed_sessions_keep_all_episodes_and_questions(
    chunks_per_call, via_service
):
  streamed_rows = _streamed_sessions(chunks_per_call, num_sessions=5)
  non_streamed_rows = _streamed_sessions(1, num_sessions=5)

  async def fetch(rows):
    client = _SQLiteBigQuery(rows)
    if via_service:
      service = BigQueryMemoryService("p", "d", client=client)
      return await service.get_session_context(
          user_id="u1", current_session_id="current", lookback_sessions=5
      )
    memory = BigQuerySessionMemory("p", "d", client=client)
    return await memory.get_recent_context(
        user_id="u1", current_session_id="current", lookback_sessions=5
    )

  expected = {
      f"s{i}": (f"Question {i}", f"Final answer {i}") for i in range(1, 6)
  }
  streamed = await fetch(streamed_rows)
  non_streamed = await fetch(non_streamed_rows)

  assert _episodes_map(streamed) == expected
  assert _episodes_map(non_streamed) == expected
  assert [ep.session_id for ep in streamed] == [
      ep.session_id for ep in non_streamed
  ]


@pytest.mark.asyncio
async def test_trailing_empty_chunks_keep_latest_text_and_collapse():
  rows = [
      _user(0, "Old question", session_id="s1"),
      _reply(1, "Old answer", session_id="s1", trace_id="t1", span_id="a"),
      _user(10, "New question", session_id="s2"),
      _reply(
          11,
          "earlier chunk that is longer than the later summary",
          session_id="s2",
          trace_id="t2",
          span_id="b",
      ),
      _reply(
          12,
          "",
          text_summary="Complete summary answer",
          session_id="s2",
          trace_id="t2",
          span_id="b",
      ),
      # Trailing usage-only / empty chunks on the same span.
      *(
          _row(
              13 + i,
              "LLM_RESPONSE",
              session_id="s2",
              trace_id="t2",
              span_id="b",
              content={"response": "", "text_summary": ""},
          )
          for i in range(30)
      ),
      *(
          _row(
              50 + i,
              "LLM_RESPONSE",
              session_id="s2",
              trace_id="t2",
              span_id="b",
              content={"usage": {"total": 100 + i}},
          )
          for i in range(30)
      ),
  ]

  memory = BigQuerySessionMemory("p", "d", client=_SQLiteBigQuery(rows))
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  assert _episodes_map(episodes) == {
      "s2": ("New question", "Complete summary answer"),
      "s1": ("Old question", "Old answer"),
  }


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_order", [False, True])
async def test_chunks_with_one_timestamp_pick_full_reply(reverse_order):
  chunks = [
      _reply(5, "text: 'Hel'", session_id="s2", trace_id="t2", span_id="b"),
      _reply(
          5, "text: 'Hello world'", session_id="s2", trace_id="t2", span_id="b"
      ),
      # Shorter than the full reply but lexicographically greater ('w' > 'H'),
      # so picking the full reply pins LENGTH(...) DESC directly.
      _reply(5, "text: 'world'", session_id="s2", trace_id="t2", span_id="b"),
      _row(
          5,
          "LLM_RESPONSE",
          session_id="s2",
          trace_id="t2",
          span_id="b",
          content={},
      ),
  ]
  if reverse_order:
    chunks.reverse()
  rows = [
      _user(0, "Old question", session_id="s1"),
      _reply(1, "Old answer", session_id="s1", trace_id="t1", span_id="a"),
      _user(4, "Greeting", session_id="s2"),
      *chunks,
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1",
      current_session_id="current",
      lookback_sessions=5,
      max_events=4,
  )

  assert len(client.last_rows) == 4
  assert _episodes_map(episodes) == {
      "s2": ("Greeting", "text: 'Hello world'"),
      "s1": ("Old question", "Old answer"),
  }


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("winner_in_summary", [False, True])
async def test_equal_timestamp_and_length_chunks_break_ties_deterministically(
    reverse_order, winner_in_summary
):
  winner = (
      _reply(
          5,
          "",
          text_summary="bravo",
          session_id="s1",
          trace_id="t1",
          span_id="a",
      )
      if winner_in_summary
      else _reply(5, "bravo", session_id="s1", trace_id="t1", span_id="a")
  )
  chunks = [
      _reply(5, "alpha", session_id="s1", trace_id="t1", span_id="a"),
      winner,
  ]
  if reverse_order:
    chunks.reverse()
  rows = [
      _user(0, "Question", session_id="s1"),
      *chunks,
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  # Equal timestamp and length: final COALESCE(...) DESC tie-breaker picks
  # "bravo" regardless of input row order or response vs text_summary fallback.
  assert len(client.last_rows) == 2
  assert _episodes_map(episodes) == {"s1": ("Question", "bravo")}


@pytest.mark.asyncio
async def test_multiple_streamed_calls_and_unanswered_turn():
  rows = [
      _user(0, "Older Q", session_id="s1"),
      _reply(1, "Older A", session_id="s1", trace_id="t1", span_id="a"),
      _user(10, "First Q", session_id="s2"),
      *(
          _reply(
              11 + i,
              f"first chunk {i}",
              session_id="s2",
              trace_id="t2",
              span_id="sp-turn1",
          )
          for i in range(60)
      ),
      # Unanswered follow-up in s2 must stay unanswered and not drop s1.
      _user(80, "Second Q", session_id="s2"),
  ]

  memory = BigQuerySessionMemory("p", "d", client=_SQLiteBigQuery(rows))
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  assert _episodes_map(episodes) == {
      "s2": ("Second Q", None),
      "s1": ("Older Q", "Older A"),
  }


@pytest.mark.asyncio
async def test_distinct_traces_and_sessions_with_same_span_stay_separate():
  rows = [
      _user(0, "Q1", session_id="s1"),
      _reply(1, "A1", session_id="s1", trace_id="t1", span_id="shared"),
      _user(10, "Q2-first", session_id="s2"),
      _reply(11, "A2-first", session_id="s2", trace_id="t1", span_id="shared"),
      _user(20, "Q2-second", session_id="s2"),
      _reply(21, "A2-second", session_id="s2", trace_id="t2", span_id="shared"),
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  # All three calls share span_id='shared' across distinct (session, trace).
  assert len(client.last_rows) == 6
  assert _episodes_map(episodes) == {
      "s2": ("Q2-second", "A2-second"),
      "s1": ("Q1", "A1"),
  }


@pytest.mark.asyncio
async def test_distinct_spans_in_same_trace_stay_separate():
  rows = [
      _user(0, "Look up weather", session_id="s1"),
      _reply(1, "Calling", session_id="s1", trace_id="t1", span_id="sp-tool"),
      _reply(
          2,
          "Calling weather tool",
          session_id="s1",
          trace_id="t1",
          span_id="sp-tool",
      ),
      _reply(3, "It is", session_id="s1", trace_id="t1", span_id="sp-final"),
      _reply(
          4,
          "It is sunny",
          session_id="s1",
          trace_id="t1",
          span_id="sp-final",
      ),
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  # Two LLM_RESPONSE calls sharing (session_id, trace_id) with distinct
  # span_ids collapse independently, pinning span_id in PARTITION BY.
  assert [(row["event_type"], row["response"]) for row in client.last_rows] == [
      ("LLM_RESPONSE", "It is sunny"),
      ("LLM_RESPONSE", "Calling weather tool"),
      ("USER_MESSAGE_RECEIVED", None),
  ]
  assert _episodes_map(episodes) == {"s1": ("Look up weather", "It is sunny")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trace_id, span_id",
    [(None, "a"), ("", "a"), ("t", None), ("t", ""), (None, None)],
)
async def test_replies_without_trace_or_span_id_count_separately(
    trace_id, span_id
):
  rows = [
      _user(0, "Q1", session_id="s1"),
      _reply(
          1,
          "earlier reply",
          session_id="s1",
          trace_id=trace_id,
          span_id=span_id,
      ),
      # Identical rows missing an ID must all survive (pins UNION ALL).
      *(
          _reply(
              2,
              "same reply",
              session_id="s1",
              trace_id=trace_id,
              span_id=span_id,
          )
          for _ in range(3)
      ),
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1",
      current_session_id="current",
      lookback_sessions=5,
      max_events=3,
  )

  # Without both IDs, all 4 LLM_RESPONSE rows (including the 3 identical ones)
  # stay separate, so max_events=3 returns only the 3 newest replies and never
  # reaches Q1.
  assert [(row["event_type"], row["response"]) for row in client.last_rows] == [
      ("LLM_RESPONSE", "same reply")
  ] * 3
  assert _episodes_map(episodes) == {"s1": ("", "same reply")}


@pytest.mark.asyncio
async def test_other_event_types_sharing_span_are_not_collapsed():
  rows = [
      _user(0, "Question", session_id="s1", span_id="shared"),
      _reply(1, "chunk 1", session_id="s1", trace_id="t1", span_id="shared"),
      _reply(2, "final llm", session_id="s1", trace_id="t1", span_id="shared"),
      _row(
          3,
          "AGENT_COMPLETED",
          session_id="s1",
          trace_id="t1",
          span_id="shared",
          content={"response": "agent done"},
      ),
  ]

  client = _SQLiteBigQuery(rows)
  memory = BigQuerySessionMemory("p", "d", client=client)
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current", lookback_sessions=5
  )

  # 1 user message + 1 collapsed LLM_RESPONSE + 1 AGENT_COMPLETED.
  assert len(client.last_rows) == 3
  assert [row["event_type"] for row in client.last_rows] == [
      "AGENT_COMPLETED",
      "LLM_RESPONSE",
      "USER_MESSAGE_RECEIVED",
  ]
  assert client.last_rows[1]["response"] == "final llm"
  assert _episodes_map(episodes) == {"s1": ("Question", "agent done")}


@pytest.mark.asyncio
async def test_empty_table_empty_chunks_and_max_events_defaults():
  empty_memory = BigQuerySessionMemory("p", "d", client=_SQLiteBigQuery([]))
  assert (
      await empty_memory.get_recent_context(
          user_id="u1", current_session_id="current"
      )
      == []
  )

  # 60 empty LLM_RESPONSE chunks on one span collapse to 1, keeping the prompt.
  empty_chunks = [
      _user(0, "Only empty replies", session_id="s1"),
      *(
          _row(
              1 + i,
              "LLM_RESPONSE",
              session_id="s1",
              trace_id="t1",
              span_id="a",
              content=None,
          )
          for i in range(60)
      ),
  ]
  memory = BigQuerySessionMemory("p", "d", client=_SQLiteBigQuery(empty_chunks))
  episodes = await memory.get_recent_context(
      user_id="u1", current_session_id="current"
  )
  assert _episodes_map(episodes) == {"s1": ("Only empty replies", None)}

  # max_events still caps the number of distinct collapsed events returned.
  plain_rows = _streamed_sessions(1, num_sessions=5)
  client = _SQLiteBigQuery(plain_rows)
  capped = await BigQuerySessionMemory(
      "p", "d", client=client
  ).get_recent_context(
      user_id="u1",
      current_session_id="current",
      lookback_sessions=5,
      max_events=4,
  )
  assert len(client.last_rows) == 4
  assert _episodes_map(capped) == {
      "s5": ("Question 5", "Final answer 5"),
      "s4": ("Question 4", "Final answer 4"),
  }
