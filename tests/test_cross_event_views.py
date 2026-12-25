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

"""Tests for cross-event views (#210) and their shared workflow fixture (#218).

``ViewManager`` carries two registries: ``_EVENT_VIEW_DEFS`` (one view per
event type) and ``_CROSS_EVENT_VIEW_DEFS`` (analytical views spanning event
types). The plumbing tests register a fake cross-event definition to prove
the deployment path — Python and CLI — and pin the per-event SQL so the
plumbing cannot change it.

The fixture tests check that ``tests/fixtures/adk2_workflow_events.json``
covers every #218 shape the way the plugin writes it, and the view tests run
each registered view's SQL on it in SQLite.
"""

import collections
import copy
import json
import os
import pathlib
from unittest import mock

import pytest
from typer.testing import CliRunner

from bigquery_agent_analytics import views
from bigquery_agent_analytics.cli import app
from bigquery_agent_analytics.views import _CROSS_EVENT_VIEW_DEFS
from bigquery_agent_analytics.views import _EVENT_VIEW_DEFS
from bigquery_agent_analytics.views import ViewManager
from tests.cross_event_view_harness import execute_cross_event_view
from tests.cross_event_view_harness import fixture_events
from tests.cross_event_view_harness import load_adk2_workflow_fixture

PROJECT = "test-project"
DATASET = "analytics"
TABLE = "agent_events"

_GOLDEN = (
    pathlib.Path(__file__).parent
    / "fixtures"
    / "views"
    / "per_event_views.golden.sql"
)

_FAKE_NAME = "fake_session_rollup"
_FAKE_DEF = (
    "fake_session_rollups",
    """\
SELECT
  s.session_id,
  COUNT(*) AS tool_calls
FROM `{project}.{dataset}.{table}` AS s
JOIN `{project}.{dataset}.{view_prefix}tool_starts` AS t
  USING (session_id)
GROUP BY s.session_id""",
)

runner = CliRunner()


@pytest.fixture
def vm():
  return ViewManager(
      project_id=PROJECT,
      dataset_id=DATASET,
      table_id=TABLE,
      bq_client=mock.MagicMock(),
  )


@pytest.fixture
def fake_cross_event_def():
  with mock.patch.dict(_CROSS_EVENT_VIEW_DEFS, {_FAKE_NAME: _FAKE_DEF}):
    yield _FAKE_NAME


def _render_per_event_snapshot(vm):
  return "".join(f"-- {et}\n{vm.get_view_sql(et)}\n" for et in _EVENT_VIEW_DEFS)


class TestPerEventViewsUnchanged:
  """The second registry must not alter any per-event view."""

  def test_per_event_sql_matches_golden(self, vm):
    """Byte-for-byte snapshot of every per-event CREATE VIEW statement.

    Regenerate after an intentional per-event view change with::

        UPDATE_VIEW_GOLDEN=1 pytest tests/test_cross_event_views.py
    """
    rendered = _render_per_event_snapshot(vm)
    if os.environ.get("UPDATE_VIEW_GOLDEN"):
      _GOLDEN.write_text(rendered)
    assert rendered == _GOLDEN.read_text()

  def test_per_event_sql_unaffected_by_registered_cross_event_view(
      self, vm, fake_cross_event_def
  ):
    assert _render_per_event_snapshot(vm) == _GOLDEN.read_text()

  def test_available_event_types_excludes_cross_event_views(
      self, vm, fake_cross_event_def
  ):
    assert vm.available_event_types == sorted(_EVENT_VIEW_DEFS)


class TestCrossEventRegistry:

  def test_shipped_registry_has_no_key_or_name_collisions(self):
    """Both registries share one result dict and one BigQuery namespace."""
    assert not set(_CROSS_EVENT_VIEW_DEFS) & set(_EVENT_VIEW_DEFS)
    event_suffixes = {suffix for suffix, _ in _EVENT_VIEW_DEFS.values()}
    cross_suffixes = [suffix for suffix, _ in _CROSS_EVENT_VIEW_DEFS.values()]
    assert len(cross_suffixes) == len(set(cross_suffixes))
    assert not set(cross_suffixes) & event_suffixes

  def test_available_cross_event_views(self, vm, fake_cross_event_def):
    assert vm.available_cross_event_views == sorted(_CROSS_EVENT_VIEW_DEFS)
    assert _FAKE_NAME in vm.available_cross_event_views

  def test_view_name_uses_prefix(self, vm, fake_cross_event_def):
    assert vm.get_view_name(_FAKE_NAME) == "adk_fake_session_rollups"

  def test_view_sql(self, vm, fake_cross_event_def):
    assert vm.get_view_sql(_FAKE_NAME) == (
        "CREATE OR REPLACE VIEW"
        " `test-project.analytics.adk_fake_session_rollups` AS\n"
        "SELECT\n"
        "  s.session_id,\n"
        "  COUNT(*) AS tool_calls\n"
        "FROM `test-project.analytics.agent_events` AS s\n"
        "JOIN `test-project.analytics.adk_tool_starts` AS t\n"
        "  USING (session_id)\n"
        "GROUP BY s.session_id\n"
    )

  def test_view_sql_honors_custom_prefix_and_table(self, fake_cross_event_def):
    vm = ViewManager(
        project_id=PROJECT,
        dataset_id=DATASET,
        table_id="my_events",
        view_prefix="custom_",
        bq_client=mock.MagicMock(),
    )
    sql = vm.get_view_sql(_FAKE_NAME)
    assert "`test-project.analytics.custom_fake_session_rollups`" in sql
    assert "`test-project.analytics.my_events`" in sql
    assert "`test-project.analytics.custom_tool_starts`" in sql

  def test_unknown_name_lists_both_registries(self, vm, fake_cross_event_def):
    with pytest.raises(KeyError, match="Unknown event_type") as exc_info:
      vm.get_view_sql("NOT_A_VIEW")
    assert _FAKE_NAME in str(exc_info.value)
    assert "LLM_REQUEST" in str(exc_info.value)

  def test_create_view_accepts_cross_event_name(self, vm, fake_cross_event_def):
    vm.create_view(_FAKE_NAME)
    vm.bq_client.query.assert_called_once()
    sql = vm.bq_client.query.call_args[0][0]
    assert sql == vm.get_view_sql(_FAKE_NAME)

  def test_key_collision_with_event_type_is_rejected(self, vm):
    with mock.patch.dict(_CROSS_EVENT_VIEW_DEFS, {"LLM_REQUEST": _FAKE_DEF}):
      with pytest.raises(ValueError, match="LLM_REQUEST"):
        vm.create_all_views()
    vm.bq_client.query.assert_not_called()

  def test_view_name_collision_with_event_view_is_rejected(self, vm):
    clash = ("llm_requests", _FAKE_DEF[1])
    with mock.patch.dict(_CROSS_EVENT_VIEW_DEFS, {_FAKE_NAME: clash}):
      with pytest.raises(ValueError, match="llm_requests"):
        vm.create_all_views()
    vm.bq_client.query.assert_not_called()


class TestCreateAllViews:

  def test_creates_both_registries_in_one_call(self, vm, fake_cross_event_def):
    created = vm.create_all_views()

    assert created[_FAKE_NAME] == "adk_fake_session_rollups"
    for event_type in _EVENT_VIEW_DEFS:
      assert created[event_type] == vm.get_view_name(event_type)
    expected = {**_EVENT_VIEW_DEFS, **_CROSS_EVENT_VIEW_DEFS}
    assert set(created) == set(expected)
    assert vm.bq_client.query.call_count == len(expected)

  def test_cross_event_views_are_created_after_per_event_views(
      self, vm, fake_cross_event_def
  ):
    """Cross-event SQL may read per-event views, so those deploy first."""
    created = vm.create_all_views()

    expected = [*_EVENT_VIEW_DEFS, *_CROSS_EVENT_VIEW_DEFS]
    assert list(created) == expected
    issued = [call[0][0] for call in vm.bq_client.query.call_args_list]
    assert issued == [vm.get_view_sql(key) for key in expected]

  def test_cross_event_failure_does_not_drop_per_event_views(
      self, vm, fake_cross_event_def
  ):
    def _query(sql, **kwargs):
      if "fake_session_rollups" in sql:
        raise RuntimeError("BQ error")
      return mock.MagicMock()

    vm.bq_client.query.side_effect = _query
    created = vm.create_all_views()

    assert _FAKE_NAME not in created
    expected = set(_EVENT_VIEW_DEFS) | set(_CROSS_EVENT_VIEW_DEFS)
    assert set(created) == expected - {_FAKE_NAME}

  def test_empty_cross_event_registry_matches_per_event_only(self, vm):
    with mock.patch.dict(_CROSS_EVENT_VIEW_DEFS, clear=True):
      created = vm.create_all_views()
    assert list(created) == list(_EVENT_VIEW_DEFS)
    assert vm.bq_client.query.call_count == len(_EVENT_VIEW_DEFS)


class TestCli:
  """``views`` CLI deploys the combined set through the real ViewManager."""

  @pytest.fixture
  def bq_client(self):
    client = mock.MagicMock()
    with mock.patch.object(views, "make_bq_client", return_value=client):
      yield client

  def test_views_create_all_deploys_cross_event_view(
      self, bq_client, fake_cross_event_def
  ):
    result = runner.invoke(
        app,
        ["views", "create-all", "--project-id=proj", "--dataset-id=ds"],
    )

    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert parsed[_FAKE_NAME] == "adk_fake_session_rollups"
    assert parsed["LLM_REQUEST"] == "adk_llm_requests"
    expected = {**_EVENT_VIEW_DEFS, **_CROSS_EVENT_VIEW_DEFS}
    assert set(parsed) == set(expected)
    issued = [call[0][0] for call in bq_client.query.call_args_list]
    assert len(issued) == len(expected)
    assert "`proj.ds.adk_fake_session_rollups`" in issued[-1]

  def test_views_create_single_cross_event_view(
      self, bq_client, fake_cross_event_def
  ):
    result = runner.invoke(
        app,
        ["views", "create", _FAKE_NAME, "--project-id=proj", "--dataset-id=ds"],
    )

    assert result.exit_code == 0, result.output
    bq_client.query.assert_called_once()
    assert (
        "`proj.ds.adk_fake_session_rollups`" in bq_client.query.call_args[0][0]
    )


# ------------------------------------------------------------------ #
# Shared ADK 2.0 workflow fixture (#218)                               #
# ------------------------------------------------------------------ #

# Event types the plugin writes from an ADK Event (on_event_callback), so
# their rows carry the Event envelope keys. USER_MESSAGE_RECEIVED and
# TOOL_COMPLETED rows here come from callbacks with no source Event.
_EVENT_ROW_TYPES = frozenset(
    {
        "AGENT_RESPONSE",
        "AGENT_STATE_CHECKPOINT",
        "AGENT_TRANSFER",
        "EVENT_COMPACTION",
        "STATE_DELTA",
        "TOOL_PAUSED",
    }
)
_CALLBACK_ROW_TYPES = frozenset({"USER_MESSAGE_RECEIVED", "TOOL_COMPLETED"})
_EVENT_ENVELOPE_KEYS = ["source_event_id", "node", "branch", "scope"]
_IDENTITY = ("app_name", "user_id", "session_id", "invocation_id")


def _adk(event):
  return (event["attributes"] or {}).get("adk")


def _event_rows(events):
  """Rows written from an ADK Event: they carry a source_event_id."""
  return [e for e in events if "source_event_id" in (_adk(e) or {})]


def _node_run_ids(path):
  """Returns (run_id, parent_run_id) as google-adk's NodeInfo derives them."""
  segments = path.split("/") if path else []

  def leaf_run_id(segs):
    leaf = segs[-1].rsplit("@", 1) if segs else []
    return leaf[1] if len(leaf) == 2 else None

  parent_run_id = leaf_run_id(segments[:-1]) if len(segments) > 1 else None
  return leaf_run_id(segments) or "", parent_run_id


class TestWorkflowFixtureContract:
  """The fixture covers every #218 shape, laid out as the plugin writes it."""

  @pytest.fixture
  def events(self):
    return fixture_events()

  def test_row_ids_are_sequential(self, events):
    ids = [event["_fixture_id"][: len("row-NN")] for event in events]
    assert ids == [f"row-{n:02d}" for n in range(1, len(events) + 1)]

  def test_branch_fanout(self, events):
    branches = {
        _adk(e)["branch"]
        for e in _event_rows(events)
        if e["invocation_id"] == "inv-1"
    }
    assert branches - {None} == {
        "planner.researcher_a",
        "planner.researcher_b",
        "planner.critic",
    }

  def test_chain_of_three_agent_transfers(self, events):
    transfers = sorted(
        (e for e in events if e["event_type"] == "AGENT_TRANSFER"),
        key=lambda e: e["timestamp"],
    )
    assert [
        (e["content"]["from_agent"], e["content"]["to_agent"])
        for e in transfers
    ] == [
        ("coordinator", "planner"),
        ("planner", "executor"),
        ("executor", "verifier"),
    ]
    for transfer in transfers:
      # The plugin writes only these two keys; from_agent is the author.
      assert set(transfer["content"]) == {"from_agent", "to_agent"}
      assert transfer["content"]["from_agent"] == transfer["agent"]

  def test_compaction_has_fractional_second_boundaries(self, events):
    (compaction,) = [e for e in events if e["event_type"] == "EVENT_COMPACTION"]
    start = compaction["content"]["start_timestamp"]
    end = compaction["content"]["end_timestamp"]
    assert not start.is_integer() and not end.is_integer()
    assert 0 < end - start < 0.01

  def test_checkpoint_has_both_inline_shapes(self, events):
    payloads = [
        e["content"]
        for e in events
        if e["event_type"] == "AGENT_STATE_CHECKPOINT"
    ]
    assert payloads == [
        {"agent_state": {"cursor": "page_2", "step": 1}, "end_of_agent": False},
        {"agent_state": None, "end_of_agent": True},
    ]

  def test_long_running_tool_resumes_in_a_later_invocation(self, events):
    (paused,) = [e for e in events if e["event_type"] == "TOOL_PAUSED"]
    (resumed,) = [
        e
        for e in events
        if e["event_type"] == "TOOL_COMPLETED"
        and _adk(e)["function_call_id"] == _adk(paused)["function_call_id"]
    ]
    assert _adk(paused)["pause_kind"] == _adk(resumed)["pause_kind"] == "tool"
    assert resumed["session_id"] == paused["session_id"]
    assert (paused["invocation_id"], resumed["invocation_id"]) == (
        "inv-1",
        "inv-2",
    )
    assert paused["content"] == {
        "tool": "async_bigquery_export",
        "args": {"table": "events"},
    }
    assert set(resumed["content"]) == {"tool", "result"}
    # The plugin does not write pause_orphan yet.
    assert "pause_orphan" not in _adk(resumed)

  def test_synthetic_hitl_orphan_row_is_documented(self):
    fixture = load_adk2_workflow_fixture()
    (orphan,) = [
        e for e in fixture["events"] if (_adk(e) or {}).get("pause_orphan")
    ]
    assert orphan["event_type"] == "TOOL_COMPLETED"
    assert _adk(orphan)["pause_kind"] == "hitl_confirmation"
    assert _adk(orphan)["pause_orphan"] is True
    note = fixture["_synthetic_hitl_orphan_provenance"]
    assert orphan["_fixture_id"] in note
    for text in (note, orphan["_synthetic_provenance"]):
      assert "SYNTHETIC" in text
      assert "#199" in text
      assert "HITL_*_COMPLETED" in text

  def test_every_scope_shape(self, events):
    scopes = [_adk(e)["scope"] for e in _event_rows(events)]
    shapes = {(s["kind"], s["id"]) for s in scopes if s is not None}
    assert shapes == {
        ("node_run", "root@1/child@2"),
        ("node_run", "planner@1"),
        ("function_call", "adk-fc-001"),
        ("function_call", "call_abc123"),
        ("function_call", "toolu_xyz"),
    }
    assert None in scopes
    # The plugin's rule: node_run if the last path segment has "@".
    for kind, scope_id in shapes:
      leaf = scope_id.rsplit("/", 1)[-1]
      assert kind == ("node_run" if "@" in leaf else "function_call")

  def test_one_source_event_writes_two_rows(self, events):
    rows = _event_rows(events)
    counts = collections.Counter(_adk(e)["source_event_id"] for e in rows)
    assert [key for key, n in counts.items() if n > 1] == ["evt-fanout-shared"]
    fanned_out = [
        e["event_type"]
        for e in rows
        if _adk(e)["source_event_id"] == "evt-fanout-shared"
    ]
    assert fanned_out == ["STATE_DELTA", "AGENT_RESPONSE"]

  def test_workflow_node_paths(self, events):
    assert {_adk(e)["node"]["path"] for e in _event_rows(events)} == {
        "",
        "root@1",
        "planner@1",
        "root@1/child@2",
        "root@1/child@2/grandchild@3",
    }

  def test_pre20_and_callback_only_rows(self, events):
    (legacy,) = [e for e in events if not _adk(e)]
    assert legacy["attributes"] == {}
    callback_rows = [
        e["_fixture_id"][: len("row-NN")]
        for e in events
        if _adk(e) and "source_event_id" not in _adk(e)
    ]
    assert callback_rows == ["row-02", "row-15", "row-16"]

  def test_only_event_rows_carry_the_event_envelope(self, events):
    for event in events:
      adk = _adk(event)
      if adk is None:
        continue
      assert adk["schema_version"] == "1"
      assert adk["app_name"] == "team_app"
      present = [key for key in _EVENT_ENVELOPE_KEYS if key in adk]
      if event["event_type"] in _EVENT_ROW_TYPES:
        assert present == _EVENT_ENVELOPE_KEYS, event["_fixture_id"]
      else:
        assert event["event_type"] in _CALLBACK_ROW_TYPES
        assert present == [], event["_fixture_id"]

  def test_node_run_ids_derive_from_path(self, events):
    for event in _event_rows(events):
      node = _adk(event)["node"]
      assert (node["run_id"], node["parent_run_id"]) == _node_run_ids(
          node["path"]
      ), event["_fixture_id"]

  def test_state_delta_payload_is_in_attributes(self, events):
    (state_delta,) = [e for e in events if e["event_type"] == "STATE_DELTA"]
    assert state_delta["content"] is None
    assert state_delta["attributes"]["state_delta"] == {"score": 0.98}


@pytest.mark.parametrize(
    "view_key", sorted(set(_CROSS_EVENT_VIEW_DEFS) - {"session_coverage"})
)
class TestCrossEventViewsOnWorkflowFixture:
  """The workflow views require a complete ADK identity (#218, #219)."""

  def test_rows_have_full_telemetry_identity(self, vm, view_key):
    rows = execute_cross_event_view(vm, view_key, fixture_events())
    assert rows
    for row in rows:
      assert None not in [row[field] for field in _IDENTITY]
      assert row["user_id"] != "user-legacy"

  def test_pre20_and_callback_only_rows_produce_no_rows(self, vm, view_key):
    events = fixture_events("row-01", "row-02", "row-15", "row-16")
    assert execute_cross_event_view(vm, view_key, events) == []

  @pytest.mark.parametrize(
      "clear_ids", [False, True], ids=["null-app", "all-null"]
  )
  def test_null_app_name_excludes_workflow_events(
      self, vm, view_key, clear_ids
  ):
    events = fixture_events()
    # An orphan can be emitted without joining a pause on app_name.
    (orphan,) = fixture_events("row-15")
    _adk(orphan)["pause_orphan"] = True
    events.append(orphan)
    for event in events:
      if adk := _adk(event):
        adk["app_name"] = None
      if clear_ids:
        event.update(user_id=None, session_id=None, invocation_id=None)
    assert execute_cross_event_view(vm, view_key, events) == []


class TestSessionCoverage:

  def test_legacy_workflow_rows_are_retained(self, vm):
    rows = execute_cross_event_view(vm, "session_coverage", fixture_events())
    legacy = next(row for row in rows if row["user_id"] == "user-legacy")
    assert legacy["app_name"] is None
    assert legacy["llm_responses"] == 0
    assert legacy["coverage_ratio"] is None

  def test_streams_and_token_sources(self, vm):
    common = dict(session_id="s", user_id="u", trace_id="t", timestamp="12:00")
    events = []
    for span in range(10):
      event = dict(common, span_id=str(span))
      events.append(
          dict(
              event,
              event_type="LLM_REQUEST",
              attributes={
                  "model": "m",
                  "input_tokens": 99,
                  "output_tokens": 99,
              },
          )
      )
      events.append(dict(event, event_type="LLM_RESPONSE"))
    # Extra chunks supply counts, including zero and a split pair.
    for span, payload in [
        (0, {"content": {"usage": {"prompt": 0, "completion": 0}}}),
        (
            1,
            {
                "attributes": {
                    "usage_metadata": {
                        "prompt_tokens": 5,
                        "completion_tokens": 1,
                    }
                }
            },
        ),
        (
            2,
            {
                "attributes": {
                    "usage_metadata": {
                        "prompt_token_count": 6,
                        "candidates_token_count": 2,
                    }
                }
            },
        ),
        (3, {"attributes": {"input_tokens": 0}}),
        (3, {"attributes": {"output_tokens": 3}}),
        (4, {"attributes": {"input_tokens": "bad", "output_tokens": 1}}),
    ]:
      events.append(
          dict(common, event_type="LLM_RESPONSE", span_id=str(span), **payload)
      )
    events.append(
        dict(
            common,
            event_type="TOOL_COMPLETED",
            is_truncated=True,
            timestamp="12:10",
        )
    )
    (row,) = execute_cross_event_view(vm, "session_coverage", events)
    assert row["llm_responses"] == row["responses_with_model"] == 10
    assert row["responses_with_tokens"] == row["complete_responses"] == 4
    assert row["coverage_ratio"] == pytest.approx(0.4)
    assert row["truncated_events"] == 1
    assert (row["first_event_at"], row["last_event_at"]) == ("12:00", "12:10")

  def test_unkeyed_responses_stay_separate(self, vm):
    response = dict(event_type="LLM_RESPONSE", session_id="s", span_id="same")
    counts = {"input_tokens": 1, "output_tokens": 0}
    events = [
        dict(response, attributes={"model_version": "v1"}),
        dict(response, attributes=counts),
        dict(
            response,
            trace_id="t",
            span_id="",
            attributes={**counts, "model": " "},
        ),
        dict(
            response,
            trace_id="t",
            span_id="",
            attributes={**counts, "model": "m"},
        ),
        dict(response, trace_id="t", attributes=counts),
        dict(response, trace_id="other", attributes={"model": "m"}),
        dict(response, trace_id="", attributes={"model_version": " "}),
        dict(response, trace_id="", attributes=counts),
    ]
    (row,) = execute_cross_event_view(vm, "session_coverage", events)
    assert row["llm_responses"] == 8
    assert row["responses_with_model"] == 3
    assert row["responses_with_tokens"] == 5
    assert row["complete_responses"] == 1

  @pytest.mark.parametrize("tokens", ["1_000", "１２", "١٠"])
  def test_invalid_token_counts(self, vm, tokens):
    event = dict(
        session_id="s",
        event_type="LLM_RESPONSE",
        attributes={"input_tokens": tokens, "output_tokens": 3},
    )
    (row,) = execute_cross_event_view(vm, "session_coverage", [event])
    assert row["responses_with_tokens"] == 0

  def test_partial_identities_and_no_responses(self, vm):
    event = dict(
        session_id="s", event_type="LLM_REQUEST", trace_id="t", span_id="a"
    )
    events = [
        dict(event, attributes={"model": "m"}),
        dict(event, user_id="u"),
        dict(event, user_id="v"),
        dict(event, attributes={"root_agent_name": "a"}),
        dict(event, attributes={"adk": {"app_name": "app"}}),
        dict(event, attributes={"experiment_id": "trial"}),
    ]
    rows = execute_cross_event_view(vm, "session_coverage", events)
    assert len(rows) == 6
    assert all(
        row["llm_responses"] == 0
        and row["responses_with_model"] == 0
        and row["coverage_ratio"] is None
        for row in rows
    )

  @pytest.mark.parametrize("column", ["attributes", "content"])
  def test_missing_payload_skips_view(self, column):
    vm = ViewManager(
        project_id=PROJECT, dataset_id=DATASET, denied_columns=[column]
    )
    plan = next(
        p for p in vm.plan_all_views() if p["key"] == "session_coverage"
    )
    assert plan["denied_columns"] == [column]
    assert plan["sql"] is None


def _set_identity(event, field, value):
  """Returns a copy of ``event`` with one telemetry identity field set."""
  event = copy.deepcopy(event)
  if field in ("app_name", "function_call_id"):
    event["attributes"]["adk"][field] = value
  else:
    event[field] = value
  return event


def _deploys_with_denied(view_key, column):
  vm = ViewManager(
      project_id=PROJECT,
      dataset_id=DATASET,
      bq_client=mock.MagicMock(),
      denied_columns=[column],
  )
  return view_key in vm.create_all_views()


class TestAgentTransferChainsView:
  """``agent_transfer_chains``: one row per AGENT_TRANSFER (#213)."""

  _KEY = "agent_transfer_chains"

  def _run(self, vm, events):
    return execute_cross_event_view(vm, self._KEY, events)

  def test_is_registered_and_deployed(self, vm):
    assert vm.get_view_name(self._KEY) == "adk_agent_transfer_chains"
    assert self._KEY in vm.available_cross_event_views
    assert vm.create_all_views()[self._KEY] == "adk_agent_transfer_chains"
    assert "WHERE event_type = 'AGENT_TRANSFER'" in vm.get_view_sql(self._KEY)

  def test_fixture_chain_in_timestamp_order(self, vm):
    rows = sorted(
        self._run(vm, fixture_events()), key=lambda row: row["timestamp"]
    )
    identity = {
        "app_name": "team_app",
        "user_id": "user-1",
        "session_id": "sess-1",
        "invocation_id": "inv-1",
    }
    assert rows == [
        {
            **identity,
            "timestamp": "2026-06-01T10:00:01.100000Z",
            "from_agent": "coordinator",
            "to_agent": "planner",
            "span_id": "span-04",
        },
        {
            **identity,
            "timestamp": "2026-06-01T10:00:04.100000Z",
            "from_agent": "planner",
            "to_agent": "executor",
            "span_id": "span-09",
        },
        {
            **identity,
            "timestamp": "2026-06-01T10:00:05.100000Z",
            "from_agent": "executor",
            "to_agent": "verifier",
            "span_id": "span-10",
        },
    ]
    assert list(rows[0]) == [
        *_IDENTITY,
        "timestamp",
        "from_agent",
        "to_agent",
        "span_id",
    ]
    # Each hop starts where the previous one ended.
    for previous, current in zip(rows, rows[1:]):
      assert current["from_agent"] == previous["to_agent"]

  @pytest.mark.parametrize("attributes", [None, {}, {"adk": None}, {"adk": {}}])
  def test_pre20_transfers_are_excluded(self, vm, attributes):
    (transfer,) = fixture_events("row-04")
    transfer["attributes"] = attributes
    assert self._run(vm, [transfer]) == []

  @pytest.mark.parametrize("field", _IDENTITY)
  @pytest.mark.parametrize("value", [None, ""])
  def test_incomplete_identities_are_excluded(self, vm, field, value):
    (transfer,) = fixture_events("row-04")
    assert self._run(vm, [_set_identity(transfer, field, value)]) == []

  @pytest.mark.parametrize(
      "content",
      [
          None,
          {},
          {"from_agent": "coordinator"},
          {"to_agent": "planner"},
          {"from_agent": "", "to_agent": "planner"},
          {"from_agent": "coordinator", "to_agent": ""},
      ],
  )
  def test_transfers_without_both_agents_are_excluded(self, vm, content):
    (transfer,) = fixture_events("row-04")
    transfer["content"] = content
    assert self._run(vm, [transfer]) == []

  def test_transfers_without_timestamp_are_excluded(self, vm):
    (transfer,) = fixture_events("row-04")
    transfer["timestamp"] = None
    assert self._run(vm, [transfer]) == []

  def test_other_event_types_are_excluded(self, vm):
    (not_a_transfer,) = fixture_events("row-04")
    not_a_transfer["event_type"] = "AGENT_RESPONSE"
    assert self._run(vm, [not_a_transfer]) == []

  def test_same_session_in_another_app_stays_separate(self, vm):
    (transfer,) = fixture_events("row-04")
    other = _set_identity(transfer, "app_name", "other_app")
    rows = self._run(vm, [transfer, other])
    assert sorted(row["app_name"] for row in rows) == ["other_app", "team_app"]

  @pytest.mark.parametrize(
      "column, deployed",
      [
          ("attributes", False),
          ("content", False),
          ("content_parts", True),
          ("latency_ms", True),
      ],
  )
  def test_denied_columns(self, column, deployed):
    assert _deploys_with_denied(self._KEY, column) is deployed


class TestBranchFanoutView:
  """``branch_fanout``: distinct branches per invocation (#214)."""

  _KEY = "branch_fanout"

  def _run(self, vm, events):
    rows = execute_cross_event_view(vm, self._KEY, events)
    return sorted(rows, key=lambda row: [row[field] for field in _IDENTITY])

  def test_is_registered_and_deployed(self, vm):
    assert vm.get_view_name(self._KEY) == "adk_branch_fanout"
    assert self._KEY in vm.available_cross_event_views
    assert vm.create_all_views()[self._KEY] == "adk_branch_fanout"
    assert (
        "WHERE JSON_VALUE(attributes, '$.adk.source_event_id') IS NOT NULL"
        in vm.get_view_sql(self._KEY)
    )

  def test_fixture_counts_branches_and_keeps_zero_branch_invocation(self, vm):
    identity = {
        "app_name": "team_app",
        "user_id": "user-1",
        "session_id": "sess-1",
    }
    rows = self._run(vm, fixture_events())
    assert rows == [
        {**identity, "invocation_id": "inv-1", "distinct_branch_count": 3},
        {**identity, "invocation_id": "inv-2", "distinct_branch_count": 0},
    ]
    assert list(rows[0]) == [*_IDENTITY, "distinct_branch_count"]

  def test_repeated_branch_counts_once(self, vm):
    rows = self._run(vm, fixture_events("row-07", "row-08"))
    assert [row["distinct_branch_count"] for row in rows] == [1]

  @pytest.mark.parametrize("branch", [None, ""])
  def test_event_rows_without_branch_count_zero(self, vm, branch):
    (response,) = fixture_events("row-05")
    response["attributes"]["adk"]["branch"] = branch
    rows = self._run(vm, [response])
    assert [row["distinct_branch_count"] for row in rows] == [0]

  def test_rows_without_source_event_id_are_excluded_even_with_branch(self, vm):
    (callback_row,) = fixture_events("row-02")
    callback_row["attributes"]["adk"]["branch"] = "planner.researcher_a"
    (empty_id,) = fixture_events("row-05")
    empty_id["attributes"]["adk"]["source_event_id"] = ""
    assert self._run(vm, [callback_row, empty_id]) == []

  @pytest.mark.parametrize("field", _IDENTITY)
  @pytest.mark.parametrize("value", [None, ""])
  def test_incomplete_identities_are_excluded(self, vm, field, value):
    (response,) = fixture_events("row-05")
    assert self._run(vm, [_set_identity(response, field, value)]) == []

  def test_same_invocation_in_another_app_stays_separate(self, vm):
    a, b = fixture_events("row-05", "row-06")
    rows = self._run(vm, [a, _set_identity(b, "app_name", "other_app")])
    assert [
        (row["app_name"], row["distinct_branch_count"]) for row in rows
    ] == [
        ("other_app", 1),
        ("team_app", 1),
    ]

  @pytest.mark.parametrize(
      "column, deployed",
      [
          ("attributes", False),
          ("content", True),
          ("content_parts", True),
          ("latency_ms", True),
      ],
  )
  def test_denied_columns(self, column, deployed):
    assert _deploys_with_denied(self._KEY, column) is deployed


class TestScopeCardinalityView:
  """``scope_cardinality``: scopes per invocation and scope kind (#217)."""

  _KEY = "scope_cardinality"

  def _run(self, vm, events):
    rows = execute_cross_event_view(vm, self._KEY, events)
    return sorted(
        rows, key=lambda row: [row[f] for f in (*_IDENTITY, "scope_kind")]
    )

  @staticmethod
  def _counts(rows):
    return [
        (
            row["invocation_id"],
            row["scope_kind"],
            row["distinct_scope_count"],
            row["source_event_count"],
            row["row_count"],
        )
        for row in rows
    ]

  def test_is_registered_and_deployed(self, vm):
    assert vm.get_view_name(self._KEY) == "adk_scope_cardinality"
    assert self._KEY in vm.available_cross_event_views
    assert vm.create_all_views()[self._KEY] == "adk_scope_cardinality"
    sql = vm.get_view_sql(self._KEY)
    assert (
        "WHERE JSON_VALUE(attributes, '$.adk.source_event_id') IS NOT NULL"
        in sql
    )
    assert (
        "COALESCE(JSON_VALUE(attributes, '$.adk.scope.kind'), 'unscoped')"
        " AS scope_kind" in sql
    )

  def test_fixture_counts_per_scope_kind(self, vm):
    rows = self._run(vm, fixture_events())
    # (invocation, kind, distinct scopes, source Events, rows)
    assert self._counts(rows) == [
        # adk-fc-001, call_abc123 (one Event, two rows) and toolu_xyz.
        ("inv-1", "function_call", 3, 3, 4),
        # Bare planner@1 and full-path root@1/child@2.
        ("inv-1", "node_run", 2, 2, 2),
        # Event rows with scope = null only; callback-only row-02 is out.
        ("inv-1", "unscoped", 0, 6, 6),
        # row-17; callback-only TOOL_COMPLETED rows 15 and 16 are out.
        ("inv-2", "unscoped", 0, 1, 1),
    ]
    assert {
        (row["app_name"], row["user_id"], row["session_id"]) for row in rows
    } == {("team_app", "user-1", "sess-1")}
    assert list(rows[0]) == [
        *_IDENTITY,
        "scope_kind",
        "distinct_scope_count",
        "source_event_count",
        "row_count",
    ]

  def test_one_source_event_fanning_out_counts_once(self, vm):
    rows = self._run(vm, fixture_events("row-07", "row-08"))
    assert self._counts(rows) == [("inv-1", "function_call", 1, 1, 2)]

  def test_unknown_scope_kind_is_its_own_bucket(self, vm):
    # The plugin writes kind 'unknown' for an empty or non-string scope.
    empty, numeric = fixture_events("row-05", "row-06")
    empty["attributes"]["adk"]["scope"] = {"id": "", "kind": "unknown"}
    numeric["attributes"]["adk"]["scope"] = {"id": "5", "kind": "unknown"}
    rows = self._run(vm, [empty, numeric])
    assert self._counts(rows) == [("inv-1", "unknown", 1, 2, 2)]

  def test_rows_without_source_event_id_are_excluded_even_with_scope(self, vm):
    (callback_row,) = fixture_events("row-02")
    callback_row["attributes"]["adk"]["scope"] = {
        "id": "call_abc123",
        "kind": "function_call",
    }
    (empty_id,) = fixture_events("row-06")
    empty_id["attributes"]["adk"]["source_event_id"] = ""
    assert self._run(vm, [callback_row, empty_id]) == []

  @pytest.mark.parametrize("field", _IDENTITY)
  @pytest.mark.parametrize("value", [None, ""])
  def test_incomplete_identities_are_excluded(self, vm, field, value):
    (response,) = fixture_events("row-05")
    assert self._run(vm, [_set_identity(response, field, value)]) == []

  def test_same_invocation_in_another_app_stays_separate(self, vm):
    a, b = fixture_events("row-07", "row-08")
    rows = self._run(vm, [a, _set_identity(b, "app_name", "other_app")])
    assert [(row["app_name"], row["row_count"]) for row in rows] == [
        ("other_app", 1),
        ("team_app", 1),
    ]

  @pytest.mark.parametrize(
      "column, deployed",
      [
          ("attributes", False),
          ("content", True),
          ("content_parts", True),
          ("latency_ms", True),
      ],
  )
  def test_denied_columns(self, column, deployed):
    assert _deploys_with_denied(self._KEY, column) is deployed


class TestWorkflowInvocationsView:
  """``workflow_invocations``: one row per workflow node (#212)."""

  _KEY = "workflow_invocations"

  def _run(self, vm, events):
    rows = execute_cross_event_view(vm, self._KEY, events)
    return sorted(
        rows, key=lambda row: [row[f] for f in (*_IDENTITY, "node_path")]
    )

  @staticmethod
  def _dag(rows):
    return [
        (
            row["invocation_id"],
            row["node_path"],
            row["node_run_id"],
            row["parent_path"],
            row["parent_node_run_id"],
        )
        for row in rows
    ]

  @staticmethod
  def _at_path(event, path):
    """Returns ``event`` as written by the node at ``path``."""
    run_id, parent_run_id = _node_run_ids(path)
    event["attributes"]["adk"]["node"] = {
        "path": path,
        "run_id": run_id,
        "parent_run_id": parent_run_id,
    }
    return event

  def test_is_registered_and_deployed(self, vm):
    assert vm.get_view_name(self._KEY) == "adk_workflow_invocations"
    assert self._KEY in vm.available_cross_event_views
    assert vm.create_all_views()[self._KEY] == "adk_workflow_invocations"
    sql = vm.get_view_sql(self._KEY)
    assert (
        "WHERE NULLIF(JSON_VALUE(attributes, '$.adk.node.path'), '')"
        " IS NOT NULL" in sql
    )
    assert "WHEN STRPOS(node_path, '/') = 0 THEN NULL" in sql
    assert "ELSE REGEXP_REPLACE(node_path, r'/[^/]+$', '')" in sql
    # The DAG never joins on the producer's parent_run_id.
    assert "parent_run_id" not in sql

  def test_fixture_dag(self, vm):
    rows = self._run(vm, fixture_events())
    assert self._dag(rows) == [
        ("inv-1", "planner@1", "1", None, None),
        ("inv-1", "root@1", "1", None, None),
        ("inv-1", "root@1/child@2", "2", "root@1", "1"),
        ("inv-1", "root@1/child@2/grandchild@3", "3", "root@1/child@2", "2"),
    ]
    assert rows[2] == {
        "app_name": "team_app",
        "user_id": "user-1",
        "session_id": "sess-1",
        "invocation_id": "inv-1",
        "node_path": "root@1/child@2",
        "node_run_id": "2",
        "parent_path": "root@1",
        "parent_node_run_id": "1",
        "first_seen_ts": "2026-06-01T10:00:02.100000Z",
        "last_seen_ts": "2026-06-01T10:00:02.100000Z",
        "source_event_count": 1,
        "event_count": 1,
    }
    assert list(rows[2]) == [
        *_IDENTITY,
        "node_path",
        "node_run_id",
        "parent_path",
        "parent_node_run_id",
        "first_seen_ts",
        "last_seen_ts",
        "source_event_count",
        "event_count",
    ]

  @pytest.mark.parametrize(
      "path, parent_path",
      [
          ("root@1", None),
          ("root@1/child@2", "root@1"),
          ("root@1/child@2/grandchild@3", "root@1/child@2"),
          ("wf/A@1/B@1", "wf/A@1"),
      ],
  )
  def test_parent_path_strips_the_last_segment(self, vm, path, parent_path):
    (response,) = fixture_events("row-03")
    rows = self._run(vm, [self._at_path(response, path)])
    assert [(row["node_path"], row["parent_path"]) for row in rows] == [
        (path, parent_path)
    ]

  def test_non_workflow_rows_are_excluded(self, vm):
    # Event rows outside a workflow have node.path = "".
    events = fixture_events(
        "row-07",
        "row-08",
        "row-09",
        "row-10",
        "row-11",
        "row-12",
        "row-13",
        "row-14",
        "row-17",
    )
    assert {_adk(e)["node"]["path"] for e in events} == {""}
    assert self._run(vm, events) == []
    (no_node,) = fixture_events("row-03")
    del no_node["attributes"]["adk"]["node"]
    assert self._run(vm, [no_node]) == []

  def test_parent_in_an_earlier_invocation_leaves_parent_node_run_id_null(
      self, vm
  ):
    """The parent is looked up in the node's own invocation only.

    A child that runs after a resume, in a later invocation, keeps the
    derived parent_path, but its parent_node_run_id is NULL because the
    parent wrote no row in that invocation.
    """
    root, child = fixture_events("row-03", "row-05")
    child = self._at_path(child, "root@1/child@9")
    child["invocation_id"] = "inv-2"
    child["attributes"]["adk"]["source_event_id"] = "evt-resumed-child"
    assert self._dag(self._run(vm, [root, child])) == [
        ("inv-1", "root@1", "1", None, None),
        ("inv-2", "root@1/child@9", "9", "root@1", None),
    ]

  @pytest.mark.parametrize("field", _IDENTITY)
  def test_parent_is_joined_on_the_full_telemetry_identity(self, vm, field):
    root, child = fixture_events("row-03", "row-05")
    rows = self._run(vm, [root, _set_identity(child, field, "other")])
    (orphan,) = [row for row in rows if row["node_path"] == "root@1/child@2"]
    assert orphan["parent_path"] == "root@1"
    assert orphan["parent_node_run_id"] is None

  def test_rows_of_one_node_aggregate(self, vm):
    first, fanned_out, later = fixture_events("row-03", "row-03", "row-03")
    fanned_out["event_type"] = "STATE_DELTA"
    later["timestamp"] = "2026-06-01T10:00:09.000000Z"
    later["attributes"]["adk"]["source_event_id"] = "evt-root-2"
    (row,) = self._run(vm, [first, fanned_out, later])
    assert row["first_seen_ts"] == first["timestamp"]
    assert row["last_seen_ts"] == later["timestamp"]
    assert (row["source_event_count"], row["event_count"]) == (2, 3)

  @pytest.mark.parametrize("field", _IDENTITY)
  @pytest.mark.parametrize("value", [None, ""])
  def test_incomplete_identities_are_excluded(self, vm, field, value):
    (response,) = fixture_events("row-03")
    assert self._run(vm, [_set_identity(response, field, value)]) == []

  @pytest.mark.parametrize(
      "column, deployed",
      [
          ("attributes", False),
          ("content", True),
          ("content_parts", True),
          ("latency_ms", True),
      ],
  )
  def test_denied_columns(self, column, deployed):
    assert _deploys_with_denied(self._KEY, column) is deployed


class TestLongRunningToolDurations:
  _KEY = "long_running_tool_durations"

  def _run(self, vm, events):
    return execute_cross_event_view(vm, self._KEY, events)

  def test_cross_invocation_pair_excludes_hitl_orphan(self, vm):
    assert self._run(vm, fixture_events()) == [
        {
            "app_name": "team_app",
            "user_id": "user-1",
            "session_id": "sess-1",
            "invocation_id": "inv-2",
            "function_call_id": "fc-long-1",
            "pause_ts": "2026-06-01T10:00:08.000000Z",
            "complete_ts": "2026-06-01T10:00:18.500000Z",
            "duration_us": 10_500_000,
            "status": "completed",
        }
    ]

  def test_orphan_stays_unpaired_when_pause_becomes_visible(self, vm):
    pause, complete = fixture_events("row-14", "row-15")
    complete["attributes"]["adk"]["pause_orphan"] = True
    for events in ([complete], [complete, pause, complete]):
      (row,) = self._run(vm, events)
      assert row["status"] == "orphan_completion"
      assert row["pause_ts"] is None
      assert row["complete_ts"] == complete["timestamp"]
      assert row["duration_us"] is None

  def test_repeated_call_uses_first_pause_and_last_completion(self, vm):
    pause, complete, again, last = fixture_events(
        "row-14", "row-15", "row-14", "row-15"
    )
    again["timestamp"] = "2026-06-01T10:00:21.000000Z"
    last.update(timestamp="2026-06-01T10:00:25.000001Z", invocation_id="inv-3")
    last["attributes"]["adk"]["pause_orphan"] = False
    (row,) = self._run(vm, [last, again, complete, pause, last, pause])
    assert row["pause_ts"] == pause["timestamp"]
    assert row["complete_ts"] == last["timestamp"]
    assert row["invocation_id"] == "inv-3"
    assert row["duration_us"] == 17_000_001

  @pytest.mark.parametrize(
      "field", ["app_name", "user_id", "session_id", "function_call_id"]
  )
  def test_pair_requires_full_key(self, vm, field):
    pause, complete = fixture_events("row-14", "row-15")

    assert not self._run(vm, [pause, _set_identity(complete, field, "other")])
    for value in ("", None):
      assert not self._run(
          vm,
          [
              _set_identity(pause, field, value),
              _set_identity(complete, field, value),
          ],
      )

  def test_both_sides_must_be_tools(self, vm):
    for index in (0, 1):
      events = fixture_events("row-14", "row-15")
      events[index]["attributes"]["adk"]["pause_kind"] = "hitl_input"
      assert not self._run(vm, events)

  def test_clock_skew_excluded_but_zero_allowed(self, vm):
    pause, complete = fixture_events("row-14", "row-15")
    complete["timestamp"] = "2026-06-01T10:00:07.999999Z"
    assert not self._run(vm, [pause, complete])
    complete["timestamp"] = pause["timestamp"]
    (row,) = self._run(vm, [pause, complete])
    assert row["duration_us"] == 0

  def test_orphan_does_not_replace_a_healthy_completion(self, vm):
    pause, complete, orphan = fixture_events("row-14", "row-15", "row-15")
    orphan["attributes"]["adk"]["pause_orphan"] = True
    orphan["timestamp"] = "2026-06-01T10:00:30.000000Z"
    rows = self._run(vm, [pause, complete, orphan])
    assert sorted((row["status"], row["complete_ts"]) for row in rows) == [
        ("completed", complete["timestamp"]),
        ("orphan_completion", orphan["timestamp"]),
    ]

  @pytest.mark.parametrize("missing", [None, ""])
  def test_tied_completions_prefer_a_known_invocation(self, vm, missing):
    pause, complete, duplicate = fixture_events("row-14", "row-15", "row-15")
    duplicate["invocation_id"] = missing
    for orphan in (False, True):
      for event in (complete, duplicate):
        event["attributes"]["adk"]["pause_orphan"] = orphan
      (row,) = self._run(vm, [pause, duplicate, complete])
      assert row["invocation_id"] == complete["invocation_id"]
      assert row["duration_us"] == (None if orphan else 10_500_000)
