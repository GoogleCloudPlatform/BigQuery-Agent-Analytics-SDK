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
"""Tests for the native ``agent_events`` snapshot writer (#463, parent #435).

Everything is offline: the acceptance widget-stock session is an in-memory
fixture shaped like production ADK ``agent_events`` rows, and publishing
runs against the fake BigQuery client of ``test_evalbench_importer``.
Nothing here reaches BigQuery, and nothing starts the six-week clock.
"""

from __future__ import annotations

import copy
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
from pathlib import Path
import sys
import types

import pytest

from bigquery_agent_analytics import failure_taxonomy
from bigquery_agent_analytics import native_events
from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.evalbench import _fingerprint_rows
from bigquery_agent_analytics.evalbench import classify_sessions
from bigquery_agent_analytics.evalbench import EvalBenchImportSessions
from bigquery_agent_analytics.evalbench import EvalScorePolicy
from bigquery_agent_analytics.evalbench import failed_sessions
from bigquery_agent_analytics.native_events import native_next_action
from bigquery_agent_analytics.native_events import NativeAgentEventsRun
from bigquery_agent_analytics.span_taxonomy import label_native_run
from tests.test_evalbench_importer import _FakeQueryJob
from tests.test_evalbench_importer import _FakeWriteClient

_FIXTURE_DIR = Path(__file__).resolve().parents[1] / "examples" / "fixtures"

_T0 = datetime(2026, 7, 27, 20, 30, 39, tzinfo=timezone.utc)
_IMPORTED_AT = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)

# The acceptance corpus (#463): production project/dataset the widget-stock
# evidence lives in, read-only.
_SOURCE_PROJECT = "test-project-0728-467323"
_SOURCE_TABLE = f"{_SOURCE_PROJECT}.bqaa_e2e_real.agent_events"
_JOB_ID = "mvp-e2e-real-traces"
_SESSION_STUCK = "7e352c34-4c1c-4395-acd5-fb3c8f215346"
# Only the first eight characters of the gold sibling are frozen evidence
# (``examples/fixtures/week0_real_rubric.json``); the suffix is fixture.
_SESSION_GOLD = "ab7535a5-1111-4111-8111-111111111111"
_PROMPT = "How many widgets are in stock?"
_GOLD_ANSWER = "There are 0 widgets in stock."

# The frozen Week 0 rubric gate: goal_completion >= 1.0, missing fails.
_POLICY = EvalScorePolicy({"goal_completion": 1.0}, missing_score_fails=True)


class _CountingSizedIterator:

  def __init__(self, values):
    self._values = tuple(values)
    self._index = 0
    self.reads = 0

  def __iter__(self):
    return self

  def __len__(self):
    return len(self._values)

  def __next__(self):
    if self._index >= len(self._values):
      raise StopIteration
    value = self._values[self._index]
    self._index += 1
    self.reads += 1
    return value


def _single_pass_parts(kind):
  if kind == "numpy_flat":
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    return np.array([{"text": pd.NA}, {"text": "tail"}], dtype=object).flat
  if kind == "broadcast":
    np = pytest.importorskip("numpy")
    return np.broadcast(
        np.array([{"text": "repeated"}], dtype=object), np.zeros(3)
    ).iters[0]
  return _CountingSizedIterator([{"text": "first"}, {"text": "tail"}])


def _assert_parts_unread(parts, kind):
  if kind == "counted":
    assert parts.reads == 0
  else:
    assert parts.index == 0


def _assert_parts_after_retry(run, parts, kind):
  published = run.to_agent_event_rows(import_version="v1")
  if kind == "numpy_flat":
    assert parts.index == 0
    assert published[1]["content_parts"] == [
        {"text": None},
        {"text": "tail"},
    ]
  elif kind == "broadcast":
    assert published[1]["content_parts"] == [{"text": "repeated"}] * 3
  else:
    assert parts.reads == 2
    assert published[1]["content_parts"] == [
        {"text": "first"},
        {"text": "tail"},
    ]


def _event(session_id, event_type, content, *, offset=0, status="OK", **extra):
  row = {
      "timestamp": _T0 + timedelta(seconds=offset),
      "event_type": event_type,
      "agent": "support_agent",
      "session_id": session_id,
      "user_id": "real-user-0",
      "content": content,
      "attributes": {
          "adk": {"app_name": "bqaa-e2e", "schema_version": "1"},
          "root_agent_name": "support_agent",
      },
      "status": status,
      "error_message": None,
  }
  row.update(extra)
  return row


def _stuck_events():
  # USER_MESSAGE_RECEIVED -> INVOCATION_STARTING -> AGENT_STARTING, then
  # silence: no check_inventory, no LLM_RESPONSE, no AGENT_COMPLETED.
  return [
      _event(
          _SESSION_STUCK,
          "USER_MESSAGE_RECEIVED",
          {"text_summary": _PROMPT},
      ),
      _event(_SESSION_STUCK, "INVOCATION_STARTING", None, offset=1),
      _event(
          _SESSION_STUCK,
          "AGENT_STARTING",
          "You are a support agent.",
          offset=2,
      ),
  ]


def _gold_events():
  # The completed sibling: asked the same question and answered it.
  return [
      _event(_SESSION_GOLD, "USER_MESSAGE_RECEIVED", {"text_summary": _PROMPT}),
      _event(
          _SESSION_GOLD,
          "TOOL_STARTING",
          {"tool": "check_inventory", "args": {"item": "widget"}},
          offset=1,
      ),
      _event(
          _SESSION_GOLD,
          "TOOL_COMPLETED",
          {"tool": "check_inventory", "result": {"in_stock": 0}},
          offset=2,
      ),
      _event(
          _SESSION_GOLD,
          "LLM_RESPONSE",
          {"response": _GOLD_ANSWER},
          offset=3,
      ),
      # content as a JSON string, as TO_JSON_STRING(content) returns it.
      _event(_SESSION_GOLD, "AGENT_COMPLETED", "null", offset=4),
  ]


def _acceptance_run(extra_events=()):
  return NativeAgentEventsRun.from_agent_events(
      _stuck_events() + _gold_events() + list(extra_events),
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )


def _materialize(run, fake, *, import_version="v1", imported_at=_IMPORTED_AT):
  return run.materialize(
      target_dataset="bqaa_native",
      import_version=import_version,
      imported_at=imported_at,
      policy=_POLICY,
      bq_client=fake,
  )


def _published(**extra):
  content = extra.pop("content", None)
  events = [
      _stuck_events()[0],
      _event(
          _SESSION_STUCK,
          "AGENT_COMPLETED",
          content,
          offset=1,
          **extra,
      ),
  ]
  return NativeAgentEventsRun.from_agent_events(
      events,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  ).to_agent_event_rows(import_version="v1")[1]


# --- acceptance: widget-stock silence, no EvalBench tables anywhere -------


def test_widget_stock_session_fails_with_all_three_g1_names() -> None:
  fake = _FakeWriteClient()
  result = _materialize(_acceptance_run(), fake)
  assert result.status == "imported"

  listing = failed_sessions(
      target_project=_SOURCE_PROJECT,
      target_dataset="bqaa_native",
      job_id=_JOB_ID,
      policy=_POLICY,
      bq_client=fake,
  )
  assert listing.import_version == "v1"
  assert listing.session_count == 2
  assert listing.failed_count == 1
  (session,) = listing.sessions
  # The same object with or without the adapter: the real ADK session id
  # and the joinable first-8 identity.
  assert session.session_id == _SESSION_STUCK
  assert session.scenario_id == "7e352c34"
  assert session.process_failed is True
  assert session.missing_completion is True
  assert session.score_failed is True
  assert session.failed is True
  assert session.failing_scores == {"goal_completion": 0.0}
  # G1-frozen names (taxonomy v0.1.0), in frozen order, never flag order.
  assert failure_taxonomy.TAXONOMY_VERSION == "0.1.0"
  assert session.taxonomy_categories == (
      "task/planning",
      "finalization",
      "tool blockers",
  )


def test_punchline_next_action_names_the_missing_answer_and_tool() -> None:
  text = native_next_action(_stuck_events(), gold_events=_gold_events())
  assert "never answered" in text
  assert "never called check_inventory" in text
  # A completed session gets no failure punchline.
  done = native_next_action(_gold_events())
  assert "never answered" not in done
  assert "score policy" in done


def test_classify_sessions_agrees_without_a_publish() -> None:
  # The in-memory reference implementation sees the same three flags the
  # published view reports, straight from the mapped rows.
  run = _acceptance_run()
  verdicts = classify_sessions(
      run.to_agent_event_rows(import_version="v1"),
      run.to_score_rows(import_version="v1"),
      _POLICY,
  )
  by_session = {verdict.session_id: verdict for verdict in verdicts}
  stuck = by_session[_SESSION_STUCK]
  assert (
      stuck.process_failed,
      stuck.missing_completion,
      stuck.score_failed,
      stuck.failed,
  ) == (True, True, True, True)
  assert failure_taxonomy.categorize_failed_session(stuck) == (
      "task/planning",
      "finalization",
      "tool blockers",
  )
  gold = by_session[_SESSION_GOLD]
  assert gold.failed is False
  assert gold.scenario_id == "ab7535a5"


# --- pin identity ---------------------------------------------------------


def test_events_scores_and_manifest_all_carry_the_pin() -> None:
  fake = _FakeWriteClient()
  result = _materialize(_acceptance_run(), fake)
  pin = (_JOB_ID, "v1")
  assert result.event_row_count == len(fake.store.events) == 8
  assert result.score_row_count == len(fake.store.scores) == 2
  for row in fake.store.events + fake.store.scores:
    assert (row["job_id"], row["import_version"]) == pin
  (manifest,) = fake.store.rows
  assert (manifest["job_id"], manifest["import_version"]) == pin
  assert manifest["generation_id"]
  assert manifest["source_project"] == _SOURCE_PROJECT
  assert manifest["source_dataset"] == "bqaa_e2e_real"
  # Real ADK identities, not the adapter's versioned namespace: the pin
  # lives in the (job_id, import_version) columns.
  assert {row["session_id"] for row in fake.store.events} == {
      _SESSION_STUCK,
      _SESSION_GOLD,
  }


def test_view_is_pinned_to_the_latest_successful_native_publication() -> None:
  fake = _FakeWriteClient()
  _materialize(_acceptance_run(), fake)
  view_ref = f"{_SOURCE_PROJECT}.bqaa_native.evalbench_failed_sessions"
  body_v1 = fake.store.views[view_ref]
  assert body_v1.startswith("-- evalbench_failed_sessions pin: ")
  assert f'"{_JOB_ID}"' in body_v1
  assert '"v1"' in body_v1
  assert "@job_id" not in body_v1 and "@import_version" not in body_v1

  # A later successful publication (changed source, new version) moves the
  # view; the pin follows the newest committed manifest row.
  extra = [_event("99999999-aaaa", "USER_MESSAGE_RECEIVED", {"text": "hi"})]
  _materialize(
      _acceptance_run(extra),
      fake,
      import_version="v2",
      imported_at=_IMPORTED_AT + timedelta(hours=1),
  )
  body_v2 = fake.store.views[view_ref]
  assert '"v2"' in body_v2
  assert '"v1"' not in body_v2


def test_view_policy_pin_matches_the_frozen_week0_rubric() -> None:
  rubric = json.loads((_FIXTURE_DIR / "week0_real_rubric.json").read_text())
  assert rubric["clock_started"] is False
  assert rubric["session_id"] == _SESSION_STUCK
  assert rubric["eval_id"] == "7e352c34"
  assert rubric["gold"]["sibling_session"] == "ab7535a5"
  policy = EvalScorePolicy(
      {rubric["score"]["metric"]: float(rubric["score"]["threshold"])},
      missing_score_fails=True,
  )
  assert policy == _POLICY

  fake = _FakeWriteClient()
  _materialize(_acceptance_run(), fake)
  (manifest,) = fake.store.rows
  assert manifest["view_policy"] == json.dumps(
      {"min_scores": {"goal_completion": 1.0}, "missing_score_fails": True},
      sort_keys=True,
  )


# --- deterministic native scores ------------------------------------------


def test_scores_are_deterministic_from_the_session_no_judge() -> None:
  rows = _acceptance_run().to_score_rows(import_version="v1")
  assert [
      (row["session_id"], row["scenario_id"], row["comparator"], row["score"])
      for row in rows
  ] == [
      (_SESSION_STUCK, "7e352c34", "goal_completion", 0.0),
      (_SESSION_GOLD, "ab7535a5", "goal_completion", 1.0),
  ]
  stuck_row, gold_row = rows
  assert stuck_row["source_row"]["completed"] is False
  assert stuck_row["source_row"]["prompt"] == _PROMPT
  assert stuck_row["source_row"]["derived_from"] == _SOURCE_TABLE
  assert "score policy decides passed" in stuck_row["source_row"]["rule"]
  assert gold_row["source_row"]["completed"] is True


def test_never_completed_session_publishes_the_process_failure_marker() -> None:
  rows = _acceptance_run().to_agent_event_rows(import_version="v1")
  stuck_rows = [row for row in rows if row["session_id"] == _SESSION_STUCK]
  assert [row["event_type"] for row in stuck_rows] == [
      "USER_MESSAGE_RECEIVED",
      "INVOCATION_STARTING",
      "AGENT_STARTING",
  ]
  prompt_row = stuck_rows[0]
  # Same marker the adapter publishes for a failed returncode: the prompt
  # row goes out as ERROR, with the original status kept for provenance.
  assert prompt_row["status"] == "ERROR"
  assert "never logged AGENT_COMPLETED" in prompt_row["error_message"]
  assert prompt_row["attributes"]["bqaa_native_source_status"] == "OK"
  assert prompt_row["user_id"] == "real-user-0"
  assert prompt_row["agent"] == "support_agent"
  assert prompt_row["content"]["text_summary"] == _PROMPT
  assert prompt_row["attributes"]["evalbench_scenario_id"] == "7e352c34"
  assert prompt_row["attributes"]["experiment_id"] == _JOB_ID
  assert prompt_row["attributes"]["bqaa_native_source_table"] == _SOURCE_TABLE
  # The rest of the stuck session and the completed sibling stay verbatim.
  for row in stuck_rows[1:]:
    assert row["status"] == "OK"
    assert "bqaa_native_source_status" not in row["attributes"]
  for row in rows:
    if row["session_id"] == _SESSION_GOLD:
      assert row["status"] == "OK"
      assert row["error_message"] is None


@pytest.mark.parametrize(
    "missing_name",
    [
        "None",
        "empty",
        "<NA>",
        "pd.NA",
        "pd.NaT",
        "NaN",
        pytest.param("none", id="none-string"),
        pytest.param("null", id="null-string"),
        pytest.param("nan", id="nan-string"),
        pytest.param("NULL", id="uppercase-null-string"),
        pytest.param("Null", id="mixed-case-null-string"),
        pytest.param("whitespace", id="whitespace-only"),
    ],
)
def test_native_event_row_normalizes_missing_text(missing_name) -> None:
  if missing_name in ("pd.NA", "pd.NaT"):
    pd = pytest.importorskip("pandas")
    missing = {"pd.NA": pd.NA, "pd.NaT": pd.NaT}[missing_name]
  elif missing_name == "NaN":
    missing = float("nan")
  else:
    missing = {
        "None": None,
        "empty": "",
        "<NA>": "<NA>",
        "none": "none",
        "null": "null",
        "nan": "nan",
        "NULL": "NULL",
        "Null": "Null",
        "whitespace": "   ",
    }[missing_name]
  fields = (
      "event_type",
      "agent",
      "invocation_id",
      "user_id",
      "trace_id",
      "span_id",
      "parent_span_id",
      "status",
      "error_message",
  )
  nullable = _event(_SESSION_STUCK, "AGENT_STARTING", None, offset=1)
  nullable.update({field: missing for field in fields})
  rows = NativeAgentEventsRun.from_agent_events(
      [_stuck_events()[0], nullable],
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  ).to_agent_event_rows(import_version="v1")

  assert all(rows[1][field] is None for field in fields)


def test_native_event_row_normalizes_missing_content_values() -> None:
  pd = pytest.importorskip("pandas")

  row = _published(
      content={"text": pd.NA, "n": 1, "timestamp": pd.NaT},
      content_parts=[{"text": pd.NA}],
  )

  assert row["content"] == {"text": None, "n": 1, "timestamp": None}
  assert row["content_parts"] == [{"text": None}]


def test_native_event_row_normalizes_deep_missing_content_value() -> None:
  pd = pytest.importorskip("pandas")

  row = _published(content={"a": {"b": [pd.NA]}})

  assert row["content"] == {"a": {"b": [None]}}


def test_native_event_row_keeps_literal_nat_content_text() -> None:
  assert _published(content={"text": "NaT"})["content"] == {"text": "NaT"}


def test_native_event_row_rejects_nat_timestamp() -> None:
  pd = pytest.importorskip("pandas")
  source = _stuck_events()[0]
  source["timestamp"] = pd.NaT

  run = NativeAgentEventsRun.from_agent_events(
      [source], source_table=_SOURCE_TABLE, job_id=_JOB_ID
  )

  with pytest.raises(ValueError, match="row 0.*has no parseable timestamp"):
    run.to_agent_event_rows(import_version="v1")


def test_native_event_row_rejects_nat_session_id() -> None:
  pd = pytest.importorskip("pandas")
  source = _stuck_events()[0]
  source["session_id"] = pd.NaT

  run = NativeAgentEventsRun.from_agent_events(
      [source], source_table=_SOURCE_TABLE, job_id=_JOB_ID
  )

  with pytest.raises(ValueError, match="row 0 is missing session_id"):
    run.to_agent_event_rows(import_version="v1")


def test_native_event_row_keeps_numeric_text_fallback() -> None:
  source = _event(
      _SESSION_STUCK,
      "AGENT_COMPLETED",
      None,
      offset=1,
      agent=7,
  )
  rows = NativeAgentEventsRun.from_agent_events(
      [_stuck_events()[0], source],
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  ).to_agent_event_rows(import_version="v1")

  assert rows[1]["agent"] == "7"


@pytest.mark.parametrize("missing_name", ["None", "pd.NA", "NaN"])
def test_native_event_row_missing_content_parts_are_empty(missing_name) -> None:
  if missing_name == "pd.NA":
    pd = pytest.importorskip("pandas")
    missing = pd.NA
  else:
    missing = {"None": None, "NaN": float("nan")}[missing_name]

  assert _published(content_parts=missing)["content_parts"] == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            '[{"text":"hi","part_index":0}]',
            [{"text": "hi", "part_index": 0}],
        ),
        (
            "[{'text': 'first'}, 'not an object']",
            [{"text": "first"}],
        ),
        (
            ({"text": "first"}, "not an object", {"text": "second"}),
            [{"text": "first"}, {"text": "second"}],
        ),
        (
            [{"text": "first"}, None, {"text": "second"}],
            [{"text": "first"}, {"text": "second"}],
        ),
    ],
    ids=("json-text", "python-literal-text", "tuple", "list"),
)
def test_native_event_row_keeps_object_content_parts(value, expected) -> None:
  assert _published(content_parts=value)["content_parts"] == expected


def test_native_event_row_materializes_numpy_content_parts() -> None:
  np = pytest.importorskip("numpy")
  parts = np.array([{"text": "first"}, None, {"text": "second"}], dtype=object)

  assert _published(content_parts=parts)["content_parts"] == [
      {"text": "first"},
      {"text": "second"},
  ]


def test_numpy_content_parts_with_na_changes_legacy_fingerprint() -> None:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  parts = np.array([{"text": pd.NA}], dtype=object)
  run = _acceptance_run(
      [_event("parts-na", "AGENT_COMPLETED", None, content_parts=parts)]
  )

  assert run.fingerprints()["results_fingerprint"] != _fingerprint_rows(
      run.source_events
  )


def test_nested_nat_in_numpy_content_parts_changes_legacy_fingerprint() -> None:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  parts = np.array([{"inline_data": {"mime": pd.NaT}}], dtype=object)
  run = _acceptance_run(
      [_event("parts-nat", "AGENT_COMPLETED", None, content_parts=parts)]
  )

  assert run.fingerprints()["results_fingerprint"] != _fingerprint_rows(
      run.source_events
  )


def _run_with_flat_numpy_content_parts() -> NativeAgentEventsRun:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  parts = np.array([{"text": pd.NA}], dtype=object).flat
  return NativeAgentEventsRun.from_agent_events(
      [
          _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
          _event(
              "parts-flat",
              "AGENT_COMPLETED",
              None,
              offset=1,
              content_parts=parts,
          ),
      ],
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )


def test_equal_flat_numpy_content_parts_have_equal_fingerprints() -> None:
  left = _run_with_flat_numpy_content_parts()
  right = _run_with_flat_numpy_content_parts()

  assert (
      left.fingerprints()["results_fingerprint"]
      == right.fingerprints()["results_fingerprint"]
  )


def test_flat_numpy_content_parts_survive_every_reader() -> None:
  run = _run_with_flat_numpy_content_parts()

  run.fingerprints()
  label_native_run(run)
  for _ in range(2):
    published = run.to_agent_event_rows(import_version="v1")
    row = next(
        row
        for row in published
        if row["session_id"] == "parts-flat"
        and row["event_type"] == "AGENT_COMPLETED"
    )
    assert row["content_parts"] == [{"text": None}]


def test_direct_constructor_materializes_flat_numpy_content_parts() -> None:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  events = [
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=np.array([{"text": pd.NA}], dtype=object).flat,
      ),
  ]
  run = NativeAgentEventsRun(
      project_id=_SOURCE_PROJECT,
      evalbench_dataset="bqaa_e2e_real",
      job_id=_JOB_ID,
      source_table=_SOURCE_TABLE,
      source_events=tuple(dict(event) for event in events),
  )

  run.fingerprints()
  rows = run.to_agent_event_rows(import_version="v1")

  assert rows[1]["content_parts"] == [{"text": None}]


def test_flat_numpy_content_parts_do_not_mutate_callers_row() -> None:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  parts = np.array([{"text": pd.NA}], dtype=object).flat
  event = _event(
      "parts-flat",
      "AGENT_COMPLETED",
      None,
      content_parts=parts,
  )

  run = _acceptance_run([event])

  assert event["content_parts"] is parts
  assert run.source_events[-1]["content_parts"] is not parts
  (stored_part,) = run.source_events[-1]["content_parts"]
  assert stored_part["text"] is pd.NA


def test_reused_numpy_content_parts_buffer_is_snapshotted_per_row() -> None:
  np = pytest.importorskip("numpy")

  def events():
    parts = np.empty(1, dtype=object)
    for text in ("alice", "bob"):
      parts[:] = [{"text": text}]
      yield _event(
          text,
          "USER_MESSAGE_RECEIVED",
          {"text": text},
          content_parts=parts.flat,
      )

  run = NativeAgentEventsRun.from_agent_events(
      events(),
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert [
      (row["session_id"], row["content_parts"][0]["text"])
      for row in run.to_agent_event_rows(import_version="v1")
  ] == [("alice", "alice"), ("bob", "bob")]


def test_successful_construction_does_not_advance_flat_content_parts() -> None:
  np = pytest.importorskip("numpy")
  parts = np.array([{"text": "first"}, {"text": "tail"}], dtype=object).flat
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )

  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert parts.index == 0
  assert run.source_events[1]["content_parts"] == [
      {"text": "first"},
      {"text": "tail"},
  ]


def test_partly_advanced_flat_content_parts_snapshots_only_remaining() -> None:
  np = pytest.importorskip("numpy")
  parts = np.array([{"text": "first"}, {"text": "tail"}], dtype=object).flat
  next(parts)
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )

  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert parts.index == 1
  assert run.source_events[1]["content_parts"] == [{"text": "tail"}]


def test_broadcast_to_flat_content_parts_snapshot_without_advancing() -> None:
  np = pytest.importorskip("numpy")
  parts = np.broadcast_to(
      np.array([{"text": "repeated"}], dtype=object), (3,)
  ).flat
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )

  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert parts.index == 0
  assert run.source_events[1]["content_parts"] == [
      {"text": "repeated"},
      {"text": "repeated"},
      {"text": "repeated"},
  ]


@pytest.mark.parametrize("consumed, expected_count", [(0, 3), (1, 2)])
def test_broadcast_iterator_keeps_remaining_repeated_parts(
    consumed,
    expected_count,
) -> None:
  np = pytest.importorskip("numpy")
  parts = np.broadcast(
      np.array([{"text": "repeated"}], dtype=object), np.zeros(3)
  ).iters[0]
  for _ in range(consumed):
    next(parts)
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )

  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert (
      run.source_events[1]["content_parts"]
      == [{"text": "repeated"}] * expected_count
  )


def test_reused_broadcast_buffers_preserve_per_operand_read_time() -> None:
  np = pytest.importorskip("numpy")
  matching_iters = []
  expanded_iters = []

  def events():
    matching_buffer = np.empty(2, dtype=object)
    expanded_buffer = np.empty(1, dtype=object)
    for name in ("alice", "bob"):
      matching_buffer[:] = [
          {"text": f"{name}-0"},
          {"text": f"{name}-1"},
      ]
      expanded_buffer[:] = [{"text": name}]
      # New iterators per refill share the same two reused backing buffers.
      matching, expanded = np.broadcast(matching_buffer, expanded_buffer).iters
      matching_iters.append(matching)
      expanded_iters.append(expanded)
      yield _event(
          f"{name}-matching",
          "USER_MESSAGE_RECEIVED",
          {"text": name},
          content_parts=matching,
      )
      yield _event(
          f"{name}-expanded",
          "USER_MESSAGE_RECEIVED",
          {"text": name},
          content_parts=expanded,
      )

  run = NativeAgentEventsRun.from_agent_events(
      events(),
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )
  parts_by_session = {
      row["session_id"]: [part["text"] for part in row["content_parts"]]
      for row in run.to_agent_event_rows(import_version="v1")
  }

  assert parts_by_session == {
      "alice-expanded": ["bob", "bob"],
      "alice-matching": ["alice-0", "alice-1"],
      "bob-expanded": ["bob", "bob"],
      "bob-matching": ["bob-0", "bob-1"],
  }
  assert [parts.index for parts in matching_iters] == [0, 0]
  assert [parts.index for parts in expanded_iters] == [2, 2]


@pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")
def test_numpy_matrix_flat_content_parts_snapshot_each_element() -> None:
  np = pytest.importorskip("numpy")
  matrix = np.empty((1, 2), dtype=object).view(np.matrix)
  matrix[0, 0] = {"text": "first"}
  matrix[0, 1] = {"text": "tail"}
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=matrix.flat,
      ),
  )

  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert run.source_events[1]["content_parts"] == [
      {"text": "first"},
      {"text": "tail"},
  ]


def test_copy_source_event_ignores_numpy_stub_without_flatiter(
    monkeypatch,
) -> None:
  monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace())
  row = {"content_parts": _CountingSizedIterator([{"text": "kept"}])}

  assert native_events._copy_source_event(row) == row


@pytest.mark.parametrize(
    "invalid_kwargs",
    [
        {"project_id": "wrong-project"},
        {"evalbench_dataset": "wrong_dataset"},
        {"results": ({"x": 1},)},
    ],
)
@pytest.mark.parametrize("parts_kind", ["numpy_flat", "counted"])
def test_rejected_constructor_leaves_single_pass_content_parts_unread(
    invalid_kwargs,
    parts_kind,
) -> None:
  parts = _single_pass_parts(parts_kind)
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )
  valid_kwargs = {
      "project_id": _SOURCE_PROJECT,
      "evalbench_dataset": "bqaa_e2e_real",
      "job_id": _JOB_ID,
      "source_table": _SOURCE_TABLE,
      "source_events": rows,
  }
  rejected_kwargs = {**valid_kwargs, **invalid_kwargs}

  with pytest.raises(ValueError):
    NativeAgentEventsRun(**rejected_kwargs)

  _assert_parts_unread(parts, parts_kind)
  run = NativeAgentEventsRun(**valid_kwargs)

  _assert_parts_after_retry(run, parts, parts_kind)


@pytest.mark.parametrize(
    ("failure", "parts_kind"),
    [
        ("page_timeout", "numpy_flat"),
        ("malformed_row", "numpy_flat"),
        ("page_timeout", "counted"),
        ("malformed_row", "counted"),
        ("page_timeout", "broadcast"),
    ],
)
def test_failed_construction_leaves_single_pass_content_parts_unread(
    failure,
    parts_kind,
) -> None:
  parts = _single_pass_parts(parts_kind)
  rows = (
      _event("parts-flat", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
      _event(
          "parts-flat",
          "AGENT_COMPLETED",
          None,
          offset=1,
          content_parts=parts,
      ),
  )
  if failure == "page_timeout":

    def failed_rows():
      yield from rows
      raise RuntimeError("page timeout")

    events = failed_rows()
    expected_error = RuntimeError
  else:
    events = [*rows, ("one",)]
    expected_error = ValueError

  with pytest.raises(expected_error):
    NativeAgentEventsRun.from_agent_events(
        events,
        source_table=_SOURCE_TABLE,
        job_id=_JOB_ID,
    )

  _assert_parts_unread(parts, parts_kind)
  run = NativeAgentEventsRun.from_agent_events(
      rows,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  _assert_parts_after_retry(run, parts, parts_kind)


def test_from_agent_events_copies_each_row_once(monkeypatch) -> None:
  events = _stuck_events() + _gold_events()
  copied_inputs = []
  original = native_events._copy_source_event

  def recording_copy(event):
    copied_inputs.append(event)
    return original(event)

  monkeypatch.setattr(native_events, "_copy_source_event", recording_copy)

  run = NativeAgentEventsRun.from_agent_events(
      events,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert len(copied_inputs) == len(events)
  for copied_input, event in zip(copied_inputs, events):
    assert copied_input is event
  for stored, event in zip(run.source_events, events):
    assert stored is not event


def test_from_agent_events_copies_reused_row_buffer_before_advancing() -> None:
  def gen():
    row = {}
    for event in (
        _event("reused-row", "USER_MESSAGE_RECEIVED", {"text": "hi"}),
        _event("reused-row", "AGENT_COMPLETED", None, offset=1),
    ):
      row.clear()
      row.update(event)
      yield row

  run = NativeAgentEventsRun.from_agent_events(
      gen(), source_table=_SOURCE_TABLE, job_id=_JOB_ID
  )

  assert [row["event_type"] for row in run.source_events] == [
      "USER_MESSAGE_RECEIVED",
      "AGENT_COMPLETED",
  ]
  published = run.to_agent_event_rows(import_version="v1")
  assert [row["event_type"] for row in published] == [
      "USER_MESSAGE_RECEIVED",
      "AGENT_COMPLETED",
  ]


def test_abbreviated_numpy_parts_hash_the_complete_normalized_values() -> None:
  np = pytest.importorskip("numpy")
  pd = pytest.importorskip("pandas")
  left_parts = np.array(
      [{"text": pd.NA}] + [{"text": "same"} for _ in range(1000)],
      dtype=object,
  )
  right_parts = left_parts.copy()
  left_parts[500] = {"text": "left"}
  right_parts[500] = {"text": "right"}
  left = _acceptance_run(
      [_event("parts-long", "AGENT_COMPLETED", None, content_parts=left_parts)]
  )
  right = _acceptance_run(
      [_event("parts-long", "AGENT_COMPLETED", None, content_parts=right_parts)]
  )

  with np.printoptions(threshold=1000, edgeitems=3):
    assert repr(left_parts) == repr(right_parts)
    left_fingerprint = left.fingerprints()["results_fingerprint"]
    right_fingerprint = right.fingerprints()["results_fingerprint"]
  assert left_fingerprint != right_fingerprint


@pytest.mark.parametrize("parts_kind", ["numpy", "list"])
def test_sentinel_free_content_parts_keep_legacy_fingerprint(
    parts_kind,
) -> None:
  parts = [{"text": "first"}]
  if parts_kind == "numpy":
    np = pytest.importorskip("numpy")
    parts = np.array(parts, dtype=object)
  events = (
      _stuck_events()
      + _gold_events()
      + [_event("parts-clean", "AGENT_COMPLETED", None, content_parts=parts)]
  )
  expected = _fingerprint_rows(
      tuple(dict(event) for event in copy.deepcopy(events))
  )
  run = NativeAgentEventsRun.from_agent_events(
      events,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )

  assert run.fingerprints()["results_fingerprint"] == expected


def test_native_event_row_ignores_zero_dimensional_numpy_content_parts() -> (
    None
):
  np = pytest.importorskip("numpy")
  parts = np.array({"text": "not a sequence"}, dtype=object)

  assert _published(content_parts=parts)["content_parts"] == []


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b'[{"text":"hi"}]', id="bytes"),
        pytest.param(bytearray(b'[{"text":"hi"}]'), id="bytearray"),
        pytest.param({"text": "x"}, id="single-mapping"),
        pytest.param('{"text":"hi"}', id="json-object-text"),
        pytest.param("hello", id="plain-text"),
        pytest.param("[1 2]", id="malformed-bracket-text"),
    ],
)
def test_native_event_row_ignores_unsupported_content_parts(value) -> None:
  assert _published(content_parts=value)["content_parts"] == []


def test_native_event_row_ignores_deeply_nested_content_parts() -> None:
  assert (
      _published(content_parts="[" * 2000 + "]" * 2000)["content_parts"] == []
  )


def test_native_event_row_ignores_generator_content_parts() -> None:
  parts = ({"text": text} for text in ("first", "second"))

  assert _published(content_parts=parts)["content_parts"] == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("None", False),
        ("NaN", False),
        ("true", True),
        ("true text", True),
        ("TRUE text", True),
        ("False", False),
        ("1 text", False),
        ("yes text", False),
        ("pd.NA", False),
    ],
)
def test_native_event_row_normalizes_is_truncated(case, expected) -> None:
  if case == "pd.NA":
    pd = pytest.importorskip("pandas")
    value = pd.NA
  else:
    value = {
        "None": None,
        "NaN": float("nan"),
        "true": True,
        "true text": "true",
        "TRUE text": "TRUE",
        "False": False,
        "1 text": "1",
        "yes text": "yes",
    }[case]

  assert _published(is_truncated=value)["is_truncated"] is expected


def test_sessions_without_a_prompt_are_skipped_not_invented() -> None:
  promptless = [
      _event("dddddddd-0000", "AGENT_STARTING", "You are a support agent."),
      _event("dddddddd-0000", "AGENT_COMPLETED", None, offset=1),
  ]
  run = _acceptance_run(promptless)
  assert run.skipped_session_ids() == ("dddddddd-0000",)
  rows = run.to_agent_event_rows(import_version="v1")
  assert {row["session_id"] for row in rows} == {_SESSION_STUCK, _SESSION_GOLD}
  scores = run.to_score_rows(import_version="v1")
  assert {row["session_id"] for row in scores} == {
      _SESSION_STUCK,
      _SESSION_GOLD,
  }


# --- identity -------------------------------------------------------------


def test_identity_is_first_8_with_collision_fallback_to_full_id() -> None:
  colliding = [
      _event("29ae300e-aaaa", "USER_MESSAGE_RECEIVED", {"text_summary": "a"}),
      _event("29ae300e-bbbb", "USER_MESSAGE_RECEIVED", {"text_summary": "b"}),
  ]
  run = NativeAgentEventsRun.from_agent_events(
      _stuck_events() + colliding,
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
  )
  scores = run.to_score_rows(import_version="v1")
  assert {row["session_id"]: row["scenario_id"] for row in scores} == {
      _SESSION_STUCK: "7e352c34",
      "29ae300e-aaaa": "29ae300e-aaaa",
      "29ae300e-bbbb": "29ae300e-bbbb",
  }


# --- no EvalBench source tables on the native path ------------------------


def test_native_run_refuses_evalbench_source_rows() -> None:
  with pytest.raises(ValueError, match="no EvalBench source tables"):
    NativeAgentEventsRun(
        project_id=_SOURCE_PROJECT,
        evalbench_dataset="bqaa_e2e_real",
        job_id=_JOB_ID,
        results=({"eval_id": "x", "prompt": "y"},),
        source_table=_SOURCE_TABLE,
    )


class _FakeReadClient:
  """Read-only fake: records queries, returns the fixture rows once."""

  def __init__(self, rows) -> None:
    self.rows = list(rows)
    self.calls: list[tuple[str, dict]] = []

  def query(self, query: str, **kwargs) -> _FakeQueryJob:
    self.calls.append((query, kwargs))
    return _FakeQueryJob(self.rows)


def test_evalbench_source_basenames_fail_closed_with_zero_queries() -> None:
  # configs/results/scores are refused by name BEFORE any query is built
  # or any client is touched, on both the read path and the offline path.
  for basename in ("configs", "results", "scores"):
    source = f"{_SOURCE_PROJECT}.bqaa_e2e_real.{basename}"
    fake = _FakeWriteClient()
    with pytest.raises(ValueError, match="names the EvalBench source table"):
      NativeAgentEventsRun.from_bigquery(
          source_table=source, job_id=_JOB_ID, bq_client=fake
      )
    with pytest.raises(ValueError, match="names the EvalBench source table"):
      NativeAgentEventsRun.from_agent_events(
          [], source_table=source, job_id=_JOB_ID
      )
    assert fake.queries == []
    assert fake.loads == []
    assert fake.created == []
    assert fake.store.events == []
    assert fake.store.scores == []
    assert fake.store.rows == []


def test_source_basename_must_be_agent_events_with_zero_queries() -> None:
  # A non-reserved basename such as the default mirror table would resolve
  # to the inherited default destination and self-feed; refused at parse.
  source = f"{_SOURCE_PROJECT}.bqaa_e2e_real.evalbench_agent_events"
  fake = _FakeWriteClient()
  with pytest.raises(ValueError, match="must reference a production"):
    NativeAgentEventsRun.from_bigquery(
        source_table=source, job_id=_JOB_ID, bq_client=fake
    )
  with pytest.raises(ValueError, match="must reference a production"):
    NativeAgentEventsRun.from_agent_events(
        [], source_table=source, job_id=_JOB_ID
    )
  assert fake.queries == [] and fake.loads == []


def test_destination_equal_to_source_fails_closed_with_zero_writes() -> None:
  # Defense in depth: a destination that IS the read-only source table is
  # rejected before any BigQuery call, ahead of the reserved-name check.
  fake = _FakeWriteClient()
  with pytest.raises(ValueError, match="read-only native source table"):
    _acceptance_run().materialize(
        target_dataset="bqaa_e2e_real",
        events_table="agent_events",
        bq_client=fake,
    )
  assert fake.queries == []
  assert fake.loads == []
  assert fake.created == []
  assert fake.store.events == []
  assert fake.store.scores == []
  assert fake.store.rows == []


def test_from_bigquery_reads_only_the_agent_events_table() -> None:
  fake = _FakeReadClient(_stuck_events() + _gold_events())
  run = NativeAgentEventsRun.from_bigquery(
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
      session_ids=[_SESSION_STUCK, _SESSION_GOLD],
      bq_client=fake,
  )
  ((query, kwargs),) = fake.calls
  assert query.startswith("SELECT")
  assert f"`{_SOURCE_TABLE}`" in query
  assert "session_id IN UNNEST(@session_ids)" in query
  for evalbench_source in (".configs`", ".results`", ".scores`"):
    assert evalbench_source not in query
  assert kwargs["job_config"].labels["sdk_feature"] == (
      "evalbench-native-import"
  )
  assert len(run.source_events) == 8
  assert run.results == () and run.scores == () and run.config_rows == ()


@pytest.mark.parametrize("session_ids", [[], ()])
def test_from_bigquery_empty_session_ids_returns_empty_run_without_querying(
    session_ids: Any,
) -> None:
  fake = _FakeReadClient(_stuck_events() + _gold_events())
  run = NativeAgentEventsRun.from_bigquery(
      source_table=_SOURCE_TABLE,
      job_id=_JOB_ID,
      session_ids=session_ids,
      bq_client=fake,
  )
  assert fake.calls == []
  assert run.source_events == ()
  assert run.results == () and run.scores == () and run.config_rows == ()


def test_publish_never_touches_the_source_dataset() -> None:
  fake = _FakeWriteClient()
  _materialize(_acceptance_run(), fake)
  for query, _ in fake.queries:
    assert "bqaa_e2e_real" not in query
  for destination, _, _ in fake.loads:
    assert "bqaa_e2e_real" not in destination


# --- production agent_events is never written -----------------------------


def test_reserved_agent_events_destination_is_rejected() -> None:
  run = _acceptance_run()
  with pytest.raises(ValueError, match="reserved ADK plugin table"):
    run.materialize(
        target_dataset="bqaa_native",
        events_table="agent_events",
        bq_client=_FakeWriteClient(),
    )


def test_nothing_is_written_into_an_agent_events_table() -> None:
  fake = _FakeWriteClient()
  _materialize(_acceptance_run(), fake)
  written = (
      [ref for ref, _, _ in fake.loads]
      + fake.created
      + [query for query, _ in fake.queries if not query.startswith("SELECT")]
  )
  for target in written:
    assert _SOURCE_TABLE not in target
    for segment in target.replace("`", " ").replace("\n", " ").split():
      assert not segment.endswith(".agent_events")


# --- retained versions stay isolated for trace consumers (#464) -----------


def _mirror_event_row(import_version, *, span_id):
  """One published mirror row: the REAL session id, versioned by column."""
  return {
      "event_type": "USER_MESSAGE_RECEIVED",
      "agent": "support_agent",
      "timestamp": _T0,
      "session_id": _SESSION_STUCK,
      "invocation_id": "inv-1",
      "user_id": "real-user-0",
      "trace_id": _SESSION_STUCK,
      "span_id": span_id,
      "parent_span_id": None,
      "content": "{}",
      "content_parts": [],
      "attributes": json.dumps({"experiment_id": _JOB_ID}),
      "latency_ms": None,
      "status": "OK",
      "error_message": None,
      "is_truncated": False,
      "import_version": import_version,
  }


class _VersionPredicateFake:
  """Mirror-table fake honoring only the SQL predicates actually emitted.

  Holds retained v1+v2 rows of ONE real session id. If a discovery or
  fetch statement omits the ``import_version`` predicate, both versions'
  rows come back — exactly the pre-#464 replay hole — so asserting on the
  returned spans proves the pin is honored, not merely forwarded.
  """

  def __init__(self, rows) -> None:
    self.rows = list(rows)
    self.calls: list[tuple[str, dict]] = []

  def query(self, sql, job_config=None, **kwargs):
    params = {p.name: p.value for p in job_config.query_parameters}
    self.calls.append((sql, params))
    selected = [
        row for row in self.rows if row["session_id"] == params["session_id"]
    ]
    if "@pin_import_version" in sql:
      selected = [
          row
          for row in selected
          if row["import_version"] == params["pin_import_version"]
      ]
    if "GROUP BY" in sql:  # candidate discovery over the selected rows
      if not selected:
        return _FakeQueryJob([])
      return _FakeQueryJob(
          [
              {
                  "session_id": _SESSION_STUCK,
                  "user_id": "real-user-0",
                  "root_agent_name": None,
                  "experiment_id": json.dumps(_JOB_ID),
                  "tag_payload": None,
                  "attributes_valid": True,
                  "scope_trace_id": None,
                  "row_count": len(selected),
              }
          ]
      )
    return _FakeQueryJob(selected)


def _publish_v1_and_v2():
  """Publish the same real sessions as v1 then v2; v1 rows stay retained."""
  fake = _FakeWriteClient()
  _materialize(_acceptance_run(), fake)
  changed = [
      _event(_SESSION_STUCK, "AGENT_STARTING", "retry the plan", offset=3)
  ]
  _materialize(
      _acceptance_run(changed),
      fake,
      import_version="v2",
      imported_at=_IMPORTED_AT + timedelta(hours=1),
  )
  return fake


def test_two_publications_v2_trace_selector_returns_no_v1_rows() -> None:
  fake = _publish_v1_and_v2()
  versions_by_session: dict[str, set] = {}
  for row in fake.store.events:
    versions_by_session.setdefault(row["session_id"], set()).add(
        row["import_version"]
    )
  # The native hazard: retained versions share the real ADK session id
  # (and the job-scoped experiment_id), so only import_version splits them.
  assert versions_by_session[_SESSION_STUCK] == {"v1", "v2"}

  listing = failed_sessions(
      target_project=_SOURCE_PROJECT,
      target_dataset="bqaa_native",
      job_id=_JOB_ID,
      policy=_POLICY,
      bq_client=fake,
  )
  assert listing.import_version == "v2"
  (session,) = listing.sessions
  selector = session.trace_selector()
  assert selector == {
      "session_id": _SESSION_STUCK,
      "experiment_id": _JOB_ID,
      "import_version": "v2",
  }

  # The real reader honors the pin in SQL: with retained v1+v2 rows behind
  # the mirror table, v2's selector materializes only the v2 span.
  bq = _VersionPredicateFake(
      [
          _mirror_event_row("v1", span_id="v1-span"),
          _mirror_event_row("v2", span_id="v2-span"),
      ]
  )
  client = Client(
      project_id=_SOURCE_PROJECT,
      dataset_id="bqaa_native",
      table_id="evalbench_agent_events",
      verify_schema=False,
      bq_client=bq,
  )
  trace = client.get_session_trace(**selector)
  assert {span.span_id for span in trace.spans} == {"v2-span"}
  resolve_sql, resolve_params = bq.calls[0]
  fetch_sql, fetch_params = bq.calls[-1]
  assert "import_version = @pin_import_version" in resolve_sql
  assert "e.import_version = @pin_import_version" in fetch_sql
  assert resolve_params["pin_import_version"] == "v2"
  assert fetch_params["pin_import_version"] == "v2"


def test_two_publications_v2_trace_filter_cannot_widen_to_v1() -> None:
  fake = _publish_v1_and_v2()
  listing = EvalBenchImportSessions(
      job_id=_JOB_ID,
      import_version="v2",
      events_table=f"{_SOURCE_PROJECT}.bqaa_native.evalbench_agent_events",
      scores_table=f"{_SOURCE_PROJECT}.bqaa_native.evalbench_scores_imported",
      session_ids=(_SESSION_GOLD, _SESSION_STUCK),
  )
  trace_filter = listing.trace_filter()
  assert trace_filter.import_version == "v2"
  where, params = trace_filter.to_sql_conditions()
  assert "import_version = @import_version" in where
  (version_param,) = [p for p in params if p.name == "import_version"]
  assert version_param.value == "v2"
  # The row-scope fragment re-applies the pin, so the anchored row fetch
  # cannot merge retained versions back into a listed trace.
  assert "e.import_version = @import_version" in trace_filter.row_scope_where()

  # session_ids alone (the pre-#464 predicate) match BOTH retained
  # versions of the published rows; the version pin is what isolates v2.
  in_listing = [
      row
      for row in fake.store.events
      if row["session_id"] in trace_filter.session_ids
  ]
  assert {row["import_version"] for row in in_listing} == {"v1", "v2"}
  pinned = [
      row
      for row in in_listing
      if row["import_version"] == trace_filter.import_version
  ]
  assert pinned and {row["import_version"] for row in pinned} == {"v2"}


# --- the six-week clock does not start ------------------------------------


def test_native_publication_does_not_start_the_clock() -> None:
  fake = _FakeWriteClient()
  result = _materialize(_acceptance_run(), fake)
  payload = json.dumps(result.to_dict()).lower()
  assert "clock" not in payload
  rubric = json.loads((_FIXTURE_DIR / "week0_real_rubric.json").read_text())
  assert rubric["clock_started"] is False
