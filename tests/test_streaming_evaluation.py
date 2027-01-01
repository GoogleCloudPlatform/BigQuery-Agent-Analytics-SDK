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

"""Tests for the scheduled streaming evaluation deployment path."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics._deploy_runtime import resolve_client_options
from bigquery_agent_analytics._streaming_evaluation import _is_missing
from bigquery_agent_analytics._streaming_evaluation import DEFAULT_INITIAL_LOOKBACK_MINUTES
from bigquery_agent_analytics._streaming_evaluation import DEFAULT_OVERLAP_MINUTES
from bigquery_agent_analytics._streaming_evaluation import build_streaming_observability_evaluator
from bigquery_agent_analytics._streaming_evaluation import build_trigger_dedupe_key
from bigquery_agent_analytics._streaming_evaluation import classify_trigger_kind
from bigquery_agent_analytics._streaming_evaluation import compute_scan_start
from bigquery_agent_analytics._streaming_evaluation import parse_trigger_payload
from bigquery_agent_analytics._streaming_evaluation import parse_trigger_row
from bigquery_agent_analytics._streaming_evaluation import serialize_streaming_result_row
from bigquery_agent_analytics._streaming_evaluation import STREAMING_EVALUATOR_PROFILE
from bigquery_agent_analytics.evaluators import EvaluationReport
from bigquery_agent_analytics.evaluators import SessionScore

_ROOT = Path(__file__).resolve().parents[1]
_NOW = datetime(2026, 3, 28, 18, 30, 0, tzinfo=timezone.utc)


class _NumpyExtBool:
  __module__ = "numpy_ext"
  ndim = 0

  def item(self):
    return True


class _NumpyExtUnequal:

  def __ne__(self, other):
    del other
    return _NumpyExtBool()


class _NumpySubmoduleBool(_NumpyExtBool):
  __module__ = "numpy.ma.core"


class _NumpySubmoduleUnequal:

  def __ne__(self, other):
    del other
    return _NumpySubmoduleBool()


class _ForeignBoolWithRaisingItem:
  ndim = 0

  @property
  def item(self):
    raise RuntimeError("item must not be read")


class _ForeignUnequalWithRaisingItem:

  def __ne__(self, other):
    del other
    return _ForeignBoolWithRaisingItem()


class _NumpyBoolWithoutItem:
  __module__ = "numpy"
  ndim = 0
  item = None


class _NumpyUnequalWithoutItem:

  def __ne__(self, other):
    del other
    return _NumpyBoolWithoutItem()


class _NumpyBoolMissingItemAttr:
  __module__ = "numpy"
  ndim = 0


class _NumpyUnequalMissingItemAttr:

  def __ne__(self, other):
    del other
    return _NumpyBoolMissingItemAttr()


class _NonStringModuleBool:
  __module__ = None
  ndim = 0


class _NonStringModuleUnequal:

  def __ne__(self, other):
    del other
    return _NonStringModuleBool()


class _NumpyTruthyNonBool:
  __module__ = "numpy"
  ndim = 0

  def item(self):
    return 1


class _NumpyUnequalTruthyNonBool:

  def __ne__(self, other):
    del other
    return _NumpyTruthyNonBool()


def _trigger_payload(**overrides):
  payload = {
      "session_id": "sess-1",
      "trace_id": "trace-1",
      "span_id": "span-1",
      "event_type": "AGENT_COMPLETED",
      "trigger_kind": "session_terminal",
      "trigger_timestamp": "2026-03-28T18:30:00Z",
  }
  payload.update(overrides)
  return payload


def _import_module(name: str, relative_path: str):
  spec = importlib.util.spec_from_file_location(
      name,
      _ROOT / relative_path,
  )
  mod = importlib.util.module_from_spec(spec)
  sys.modules[name] = mod
  spec.loader.exec_module(mod)
  return mod


def _normalize_sql(sql_text: str) -> str:
  lines = [
      line.strip()
      for line in sql_text.splitlines()
      if line.strip() and not line.strip().startswith("--")
  ]
  return " ".join(lines).rstrip(";")


def _extract_trigger_where_clause(sql_text: str) -> str:
  normalized = _normalize_sql(sql_text)
  assert normalized.count(" WHERE ") == 1
  _, where_marker, after_where = normalized.partition(" WHERE ")
  where_clause, order_marker, _ = after_where.partition(" ORDER BY ")
  assert where_marker, "Could not find the trigger query WHERE clause"
  assert order_marker, "Could not find the trigger query ORDER BY clause"
  return (
      where_clause.replace("@scan_start", "0")
      .replace("@scan_end", "2")
      .replace("SCAN_START", "0")
      .replace("SCAN_END", "2")
  )


def _report() -> EvaluationReport:
  return EvaluationReport(
      dataset="test",
      evaluator_name=STREAMING_EVALUATOR_PROFILE,
      total_sessions=1,
      passed_sessions=1,
      failed_sessions=0,
      aggregate_scores={
          "latency": 0.9,
          "error_rate": 1.0,
          "turn_count": 0.8,
      },
      details={"source": "unit-test"},
      created_at=_NOW,
      session_scores=[
          SessionScore(
              session_id="sess-1",
              scores={
                  "latency": 0.9,
                  "error_rate": 1.0,
                  "turn_count": 0.8,
              },
              passed=True,
              details={"checked": True},
          )
      ],
  )


def _empty_report() -> EvaluationReport:
  return EvaluationReport(
      dataset="test",
      evaluator_name=STREAMING_EVALUATOR_PROFILE,
      total_sessions=0,
      passed_sessions=0,
      failed_sessions=0,
      aggregate_scores={},
      details={"source": "unit-test"},
      created_at=_NOW,
      session_scores=[],
  )


class _FakeSelectJob:

  def __init__(self, rows):
    self._rows = rows

  def result(self):
    return self._rows


class _FakeDmlJob:

  def __init__(self, affected_rows: int | None = 1):
    self.num_dml_affected_rows = affected_rows

  def result(self):
    return None


class _FakeBigQueryClient:

  def __init__(
      self,
      *,
      checkpoint_rows=None,
      trigger_rows=None,
      merge_affected_rows=None,
      error_on: str | None = None,
  ):
    self.checkpoint_rows = checkpoint_rows or []
    self.trigger_rows = trigger_rows or []
    self.merge_affected_rows = list(merge_affected_rows or [])
    self.error_on = error_on
    self.queries = []
    self.job_configs = []

  def query(self, query, job_config=None):
    self.queries.append(query)
    self.job_configs.append(job_config)
    if self.error_on and self.error_on in query:
      raise RuntimeError("transient failure")
    compact = query.lstrip()
    if compact.startswith("SELECT checkpoint_timestamp"):
      return _FakeSelectJob(self.checkpoint_rows)
    if compact.startswith("SELECT\n  session_id,"):
      return _FakeSelectJob(self.trigger_rows)
    if "streaming_evaluation_results" in query:
      affected_rows = (
          self.merge_affected_rows.pop(0) if self.merge_affected_rows else 1
      )
      return _FakeDmlJob(affected_rows)
    if compact.startswith("MERGE") or compact.startswith("INSERT INTO"):
      return _FakeDmlJob(1)
    raise AssertionError(f"Unexpected query: {query}")


@pytest.fixture(scope="module")
def rf_dispatch():
  return _import_module("rf_dispatch", "deploy/remote_function/dispatch.py")


@pytest.fixture(scope="module")
def streaming_worker():
  return _import_module(
      "streaming_worker",
      "deploy/streaming_evaluation/worker.py",
  )


class TestSharedRuntime:

  def test_resolve_client_options_from_env(self, monkeypatch):
    monkeypatch.setenv("BQ_AGENT_PROJECT", "env-project")
    monkeypatch.setenv("BQ_AGENT_DATASET", "env-dataset")
    monkeypatch.setenv("BQ_AGENT_TABLE", "env-table")
    monkeypatch.setenv("BQ_AGENT_LOCATION", "US")

    options = resolve_client_options({})
    assert options["project_id"] == "env-project"
    assert options["dataset_id"] == "env-dataset"
    assert options["table_id"] == "env-table"
    assert options["location"] == "US"
    assert options["verify_schema"] is False

  def test_resolve_client_options_leaves_location_unset_by_default(
      self,
      monkeypatch,
  ):
    monkeypatch.setenv("BQ_AGENT_PROJECT", "env-project")
    monkeypatch.setenv("BQ_AGENT_DATASET", "env-dataset")
    monkeypatch.delenv("BQ_AGENT_LOCATION", raising=False)

    options = resolve_client_options({})

    assert options["location"] is None

  def test_remote_and_streaming_import_same_resolver(
      self,
      rf_dispatch,
      streaming_worker,
  ):
    assert rf_dispatch.resolve_client_options is resolve_client_options
    assert streaming_worker.resolve_client_options is resolve_client_options


class TestHelpers:

  def test_is_missing_ignores_non_numpy_namespace(self):
    assert _is_missing(_NumpyExtUnequal()) is False

  def test_is_missing_accepts_numpy_submodule_result(self):
    assert _is_missing(_NumpySubmoduleUnequal()) is True

  def test_is_missing_skips_item_on_non_numpy_result(self):
    assert _is_missing(_ForeignUnequalWithRaisingItem()) is False

  def test_is_missing_ignores_numpy_result_without_callable_item(self):
    assert _is_missing(_NumpyUnequalWithoutItem()) is False

  def test_is_missing_ignores_numpy_result_missing_item_attribute(self):
    assert _is_missing(_NumpyUnequalMissingItemAttr()) is False

  def test_is_missing_ignores_non_string_result_module(self):
    assert _is_missing(_NonStringModuleUnequal()) is False

  def test_is_missing_rejects_truthy_non_bool_item_result(self):
    assert _is_missing(_NumpyUnequalTruthyNonBool()) is False

  def test_is_missing_recognizes_numpy_zero_dimensional_missing_values(self):
    np = pytest.importorskip("numpy")

    for missing_value in (np.array(float("nan")), np.datetime64("NaT", "ns")):
      assert _is_missing(missing_value) is True

  def test_streaming_profile_contains_fixed_metrics(self):
    evaluator = build_streaming_observability_evaluator()
    metric_names = [metric.name for metric in evaluator._metrics]

    assert evaluator.name == STREAMING_EVALUATOR_PROFILE
    assert metric_names == ["latency", "error_rate", "turn_count"]

  def test_dedupe_key_is_stable(self):
    first = build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id="trace-1",
        span_id="span-1",
        event_type="AGENT_COMPLETED",
        trigger_timestamp=_NOW,
    )
    second = build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id="trace-1",
        span_id="span-1",
        event_type="AGENT_COMPLETED",
        trigger_timestamp="2026-03-28T18:30:00Z",
    )

    assert first == second

  @pytest.mark.parametrize("missing_value", [None, float("nan")])
  def test_parse_trigger_payload_normalizes_missing_optional_values(
      self, missing_value
  ):
    trigger = parse_trigger_payload(
        _trigger_payload(
            trace_id=missing_value,
            span_id=missing_value,
            dedupe_key=missing_value,
        )
    )

    assert trigger.trace_id is None
    assert trigger.span_id is None
    assert trigger.dedupe_key == build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id=None,
        span_id=None,
        event_type="AGENT_COMPLETED",
        trigger_timestamp=_NOW,
    )

  def test_parse_trigger_payload_preserves_empty_optional_ids(self):
    trigger = parse_trigger_payload(_trigger_payload(trace_id="", span_id=""))
    none_key = build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id=None,
        span_id=None,
        event_type="AGENT_COMPLETED",
        trigger_timestamp=_NOW,
    )

    assert trigger.trace_id == ""
    assert trigger.span_id == ""
    assert trigger.dedupe_key == none_key

  def test_parse_trigger_payload_normalizes_numpy_floating_values(self):
    np = pytest.importorskip("numpy")

    trigger = parse_trigger_payload(
        _trigger_payload(
            trace_id=np.float32("nan"),
            span_id=np.float64("nan"),
            dedupe_key=np.float32("nan"),
        )
    )

    assert trigger.trace_id is None
    assert trigger.span_id is None
    assert trigger.dedupe_key == build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id=None,
        span_id=None,
        event_type="AGENT_COMPLETED",
        trigger_timestamp=_NOW,
    )

  def test_parse_trigger_payload_preserves_numpy_array_truth_error(self):
    np = pytest.importorskip("numpy")

    with pytest.raises(ValueError, match="truth value of an array.*ambiguous"):
      parse_trigger_payload(_trigger_payload(trace_id=np.array([1, 2])))

  def test_parse_trigger_payload_normalizes_pandas_optional_values(self):
    pd = pytest.importorskip("pandas")

    trigger = parse_trigger_payload(
        _trigger_payload(trace_id=pd.NA, span_id=pd.NaT, dedupe_key=pd.NA)
    )

    assert trigger.trace_id is None
    assert trigger.span_id is None
    assert trigger.dedupe_key == build_trigger_dedupe_key(
        session_id="sess-1",
        trace_id=None,
        span_id=None,
        event_type="AGENT_COMPLETED",
        trigger_timestamp=_NOW,
    )

  def test_build_trigger_dedupe_key_treats_pandas_ids_as_none(self):
    pd = pytest.importorskip("pandas")

    pandas_key = build_trigger_dedupe_key(
        "sess-1", pd.NA, pd.NA, "AGENT_COMPLETED", _NOW
    )
    none_key = build_trigger_dedupe_key(
        "sess-1", None, None, "AGENT_COMPLETED", _NOW
    )

    assert pandas_key == none_key

  @pytest.mark.parametrize("missing_value", [None, "", float("nan")])
  def test_parse_trigger_payload_reports_missing_required_field(
      self, missing_value
  ):
    with pytest.raises(
        ValueError, match="Missing required trigger fields: session_id"
    ):
      parse_trigger_payload(_trigger_payload(session_id=missing_value))

  def test_parse_trigger_payload_reports_pandas_required_field_as_missing(
      self,
  ):
    pd = pytest.importorskip("pandas")

    with pytest.raises(
        ValueError, match="Missing required trigger fields: event_type"
    ):
      parse_trigger_payload(_trigger_payload(event_type=pd.NA))

  def test_parse_trigger_payload_reports_numpy_falsey_required_fields(self):
    np = pytest.importorskip("numpy")

    for missing_value in (np.int64(0), np.bool_(False)):
      with pytest.raises(
          ValueError, match="Missing required trigger fields: session_id"
      ):
        parse_trigger_payload(_trigger_payload(session_id=missing_value))

  def test_parse_trigger_payload_reports_bytes_required_field_as_missing(self):
    with pytest.raises(
        ValueError, match="Missing required trigger fields: session_id"
    ):
      parse_trigger_payload(_trigger_payload(session_id=b""))

  # The empty-ID check above and the message-only, None-message, and NumPy
  # ignore cases below are behavior checks that pass on base. Blank/placeholder
  # strings and pandas status are the regression cases from #794.

  def test_classify_trigger_kind_ignores_message_without_error_status(self):
    assert (
        classify_trigger_kind(
            "AGENT_STEP",
            status=None,
            error_message="boom",
        )
        is None
    )

  def test_classify_trigger_kind_ignores_pandas_status(self):
    pd = pytest.importorskip("pandas")

    assert classify_trigger_kind("AGENT_STEP", pd.NA, "boom") is None

  def test_classify_trigger_kind_ignores_numpy_status(self):
    np = pytest.importorskip("numpy")

    assert classify_trigger_kind("AGENT_STEP", np.nan, "boom") is None

  @pytest.mark.parametrize(
      "error_message",
      [
          "",
          "   ",
          "\t\n",
          "<NA>",
          "NaT",
          "None",
          "null",
      ],
  )
  def test_classify_trigger_kind_accepts_every_string_error_message(
      self, error_message
  ):
    assert (
        classify_trigger_kind("AGENT_STEP", "ERROR", error_message)
        == "error_event"
    )

  @pytest.mark.parametrize("error_message", [None, 0, False])
  def test_classify_trigger_kind_requires_string_error_message(
      self, error_message
  ):
    assert classify_trigger_kind("AGENT_STEP", "ERROR", error_message) is None

  def test_classify_trigger_kind_ignores_pandas_message(self):
    pd = pytest.importorskip("pandas")

    for error_message in (pd.NA, pd.NaT):
      assert classify_trigger_kind("AGENT_STEP", "ERROR", error_message) is None

  def test_classify_trigger_kind_ignores_numpy_message(self):
    np = pytest.importorskip("numpy")

    assert classify_trigger_kind("AGENT_STEP", "ERROR", np.nan) is None

  def test_classify_trigger_kind_ignores_pandas_event_type(self):
    pd = pytest.importorskip("pandas")

    assert classify_trigger_kind(pd.NA, None, "boom") is None
    assert classify_trigger_kind(pd.NA, "ERROR", "boom") == "error_event"

  def test_classify_trigger_kind_ignores_numpy_event_type(self):
    np = pytest.importorskip("numpy")

    assert classify_trigger_kind(np.nan, None, "boom") is None
    assert classify_trigger_kind(np.nan, "ERROR", "boom") == "error_event"

  def test_classify_trigger_kind_prefers_terminal_then_error(self):
    assert classify_trigger_kind("AGENT_COMPLETED") == "session_terminal"
    assert classify_trigger_kind("TOOL_ERROR") == "error_event"

  def test_classify_trigger_kind_prefers_event_type_with_pandas_values(self):
    pd = pytest.importorskip("pandas")

    assert (
        classify_trigger_kind("AGENT_COMPLETED", pd.NA, pd.NA)
        == "session_terminal"
    )
    assert classify_trigger_kind("TOOL_ERROR", pd.NA) == "error_event"

  def test_classify_trigger_kind_uses_status_and_message(self):
    assert (
        classify_trigger_kind(
            "AGENT_STEP",
            status="ERROR",
            error_message="boom",
        )
        == "error_event"
    )
    assert classify_trigger_kind("AGENT_ERROR", status="ERROR") is None
    assert classify_trigger_kind("AGENT_STEP", status="ERROR") is None
    assert classify_trigger_kind("AGENT_STEP", error_message="boom") is None
    assert classify_trigger_kind("AGENT_STEP") is None

  def test_parse_trigger_row_classifies_from_overlap_scan_fields(self):
    trigger = parse_trigger_row(
        {
            "session_id": "sess-1",
            "trace_id": "trace-1",
            "span_id": "span-1",
            "event_type": "TOOL_ERROR",
            "status": "ERROR",
            "error_message": "boom",
            "trigger_timestamp": "2026-03-28T18:30:00Z",
        }
    )

    assert trigger.trigger_kind == "error_event"
    assert trigger.is_final is False

  @pytest.mark.parametrize("missing_value", [None, float("nan")])
  def test_parse_trigger_row_falls_back_for_missing_trigger_fields(
      self, missing_value
  ):
    trigger = parse_trigger_row(
        {
            "session_id": "sess-1",
            "event_type": "TOOL_ERROR",
            "trigger_kind": missing_value,
            "trigger_timestamp": missing_value,
            "timestamp": "2026-03-28T18:30:00Z",
        }
    )

    assert trigger.trigger_kind == "error_event"
    assert trigger.trigger_timestamp == _NOW

  def test_parse_trigger_row_handles_pandas_missing_values(self):
    pd = pytest.importorskip("pandas")

    trigger = parse_trigger_row(
        {
            "session_id": "sess-1",
            "trace_id": pd.NA,
            "span_id": pd.NA,
            "dedupe_key": pd.NA,
            "event_type": "TOOL_ERROR",
            "trigger_kind": pd.NA,
            "trigger_timestamp": pd.NaT,
            "timestamp": "2026-03-28T18:30:00Z",
        }
    )

    assert trigger.trace_id is None
    assert trigger.span_id is None
    assert trigger.trigger_kind == "error_event"
    assert trigger.trigger_timestamp == _NOW
    assert trigger.dedupe_key == build_trigger_dedupe_key(
        "sess-1", None, None, "TOOL_ERROR", _NOW
    )

  def test_compute_scan_start_uses_checkpoint_overlap(self):
    scan_start = compute_scan_start(
        run_started_at=_NOW,
        checkpoint_timestamp=_NOW,
        overlap=timedelta(minutes=15),
        initial_lookback=timedelta(minutes=30),
    )
    assert scan_start == _NOW - timedelta(minutes=15)

  def test_compute_scan_start_bootstraps_with_initial_lookback(self):
    scan_start = compute_scan_start(
        run_started_at=_NOW,
        checkpoint_timestamp=None,
        overlap=timedelta(minutes=15),
        initial_lookback=timedelta(minutes=30),
    )
    assert scan_start == _NOW - timedelta(minutes=30)

  def test_compute_scan_start_honors_zero_overlap(self):
    checkpoint = _NOW - timedelta(minutes=5)
    scan_start = compute_scan_start(
        run_started_at=_NOW,
        checkpoint_timestamp=checkpoint,
        overlap=timedelta(0),
    )
    assert scan_start == checkpoint

  def test_compute_scan_start_honors_zero_initial_lookback(self):
    scan_start = compute_scan_start(
        run_started_at=_NOW,
        checkpoint_timestamp=None,
        initial_lookback=timedelta(0),
    )
    assert scan_start == _NOW

  def test_compute_scan_start_none_uses_defaults(self):
    assert compute_scan_start(
        run_started_at=_NOW, checkpoint_timestamp=_NOW
    ) == _NOW - timedelta(minutes=DEFAULT_OVERLAP_MINUTES)
    assert compute_scan_start(
        run_started_at=_NOW
    ) == _NOW - timedelta(minutes=DEFAULT_INITIAL_LOOKBACK_MINUTES)

  def test_serialize_result_row_uses_session_scores(self):
    trigger = parse_trigger_payload(
        {
            "session_id": "sess-1",
            "trace_id": "trace-1",
            "span_id": "span-1",
            "event_type": "AGENT_COMPLETED",
            "trigger_kind": "session_terminal",
            "trigger_timestamp": "2026-03-28T18:30:00Z",
        }
    )

    row = serialize_streaming_result_row(trigger, _report(), processed_at=_NOW)

    assert row["session_id"] == "sess-1"
    assert row["trigger_kind"] == "session_terminal"
    assert row["is_final"] is True
    assert row["evaluator_profile"] == STREAMING_EVALUATOR_PROFILE
    assert row["passed"] is True
    assert json.loads(row["aggregate_scores_json"]) == {
        "error_rate": 1.0,
        "latency": 0.9,
        "turn_count": 0.8,
    }
    assert json.loads(row["details_json"]) == {
        "report": {"source": "unit-test"},
        "session": {"checked": True},
    }


class TestWorker:

  def test_valid_run_processes_and_persists(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["status"] == "processed"
    assert response["processed_rows"] == 1
    assert response["duplicate_rows"] == 0
    assert response["ignored_rows"] == 0
    client.evaluate.assert_called_once()

    trigger_scan_config = fake_bq.job_configs[1]
    scan_params = {
        param.name: param.value
        for param in trigger_scan_config.query_parameters
    }
    assert scan_params["scan_start"] == _NOW - timedelta(minutes=30)
    assert scan_params["scan_end"] == _NOW

    result_params = None
    for query, job_config in zip(fake_bq.queries, fake_bq.job_configs):
      if "streaming_evaluation_results" in query:
        result_params = {
            param.name: param.value for param in job_config.query_parameters
        }
        break

    assert result_params is not None
    assert result_params["session_id"] == "sess-1"
    assert result_params["trigger_kind"] == "session_terminal"
    assert result_params["is_final"] is True
    assert result_params["evaluator_profile"] == STREAMING_EVALUATOR_PROFILE

  def test_duplicate_trigger_returns_200(self, streaming_worker, monkeypatch):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "TOOL_ERROR",
                "status": "ERROR",
                "error_message": "boom",
                "trigger_timestamp": _NOW,
                "trigger_kind": "error_event",
            }
        ],
        merge_affected_rows=[0],
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["status"] == "processed"
    assert response["processed_rows"] == 0
    assert response["duplicate_rows"] == 1

  def test_missing_session_id_is_ignored(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["ignored_rows"] == 1
    client.evaluate.assert_not_called()

  def test_malformed_row_is_counted_once(
      self,
      streaming_worker,
      monkeypatch,
      caplog,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
            }
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["ignored_rows"] == 1
    assert caplog.messages == [
        "Ignoring malformed trigger row: Missing required trigger fields: event_type, trigger_kind"
    ]
    client.evaluate.assert_not_called()

  def test_bigquery_or_evaluation_failure_retries(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.side_effect = RuntimeError("transient failure")
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 500
    assert response["status"] == "retry"
    assert response["reason"] == "internal error"

  def test_zero_session_report_is_skipped_not_retried(
      self,
      streaming_worker,
      monkeypatch,
      caplog,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _empty_report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["processed_rows"] == 0
    assert response["ignored_rows"] == 1
    assert caplog.messages[-1] == (
        "No events found for session_id=sess-1; skipping trigger"
    )

  def test_checkpoint_does_not_advance_if_success_history_write_fails(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ],
        error_on="_streaming_eval_runs",
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 500
    assert response["status"] == "retry"
    state_queries = [
        query for query in fake_bq.queries if "_streaming_eval_state" in query
    ]
    assert len(state_queries) == 1

  def test_checkpoint_failure_rewrites_success_run_history_to_failed(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ],
        error_on="checkpoint_timestamp = S.checkpoint_timestamp",
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 500
    assert response["reason"] == "internal error"
    runs_writes = []
    for query, job_config in zip(fake_bq.queries, fake_bq.job_configs):
      if "_streaming_eval_runs" in query:
        runs_writes.append(
            {param.name: param.value for param in job_config.query_parameters}
        )

    assert [write["status"] for write in runs_writes] == ["success", "failed"]
    assert runs_writes[-1]["error_message"] == "transient failure"

  def test_missing_dml_stats_are_treated_as_processed(
      self,
      streaming_worker,
      monkeypatch,
      caplog,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-1",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW,
                "trigger_kind": "session_terminal",
            }
        ],
        merge_affected_rows=[None],
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["processed_rows"] == 1
    assert response["duplicate_rows"] == 0
    assert any(
        "BigQuery DML stats were unavailable" in message
        for message in caplog.messages
    )

  def test_same_session_can_emit_error_and_terminal_rows(
      self,
      streaming_worker,
      monkeypatch,
  ):
    fake_bq = _FakeBigQueryClient(
        trigger_rows=[
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-error",
                "event_type": "TOOL_ERROR",
                "status": "ERROR",
                "error_message": "boom",
                "trigger_timestamp": _NOW,
                "trigger_kind": "error_event",
            },
            {
                "session_id": "sess-1",
                "trace_id": "trace-1",
                "span_id": "span-final",
                "event_type": "AGENT_COMPLETED",
                "status": "OK",
                "error_message": None,
                "trigger_timestamp": _NOW + timedelta(minutes=1),
                "trigger_kind": "session_terminal",
            },
        ]
    )
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    client.bq_client = fake_bq
    client.evaluate.return_value = _report()
    monkeypatch.setattr(
        streaming_worker,
        "build_client_from_context",
        MagicMock(return_value=client),
    )

    response, status = streaming_worker.handle_scheduled_run({}, now=_NOW)

    assert status == 200
    assert response["processed_rows"] == 2
    persisted = []
    for query, job_config in zip(fake_bq.queries, fake_bq.job_configs):
      if "streaming_evaluation_results" in query:
        persisted.append(
            {param.name: param.value for param in job_config.query_parameters}
        )
    assert [row["trigger_kind"] for row in persisted] == [
        "error_event",
        "session_terminal",
    ]

  def test_invalid_overlap_env_uses_default(
      self,
      streaming_worker,
      monkeypatch,
      caplog,
  ):
    client = MagicMock()
    client.project_id = "proj"
    client.dataset_id = "agent_trace"
    client.table_id = "agent_events"
    monkeypatch.setenv("BQ_AGENT_OVERLAP_MINUTES", "fifteen")

    config = streaming_worker.load_runtime_config(client)

    assert config.overlap == timedelta(minutes=15)
    assert caplog.messages == [
        "Invalid integer value for BQ_AGENT_OVERLAP_MINUTES='fifteen'; using default 15"
    ]


class TestDeployAssets:

  def test_trigger_query_where_clauses_match_trigger_classifier(
      self,
      streaming_worker,
  ):
    file_sql = (
        _ROOT / "deploy/streaming_evaluation/trigger_query.sql"
    ).read_text()
    rows = (
        (1, "ERROR", "", "AGENT_STEP"),
        (2, "ERROR", "boom", "AGENT_STEP"),
        (3, "ERROR", None, "AGENT_STEP"),
        (4, "OK", "boom", "AGENT_STEP"),
        (5, None, "boom", "AGENT_STEP"),
        (6, "ERROR", "   ", "AGENT_STEP"),
        (7, "ERROR", "null", None),
        (8, None, None, "TOOL_ERROR"),
        (9, None, None, "AGENT_COMPLETED"),
    )
    expected = {
        row_id
        for row_id, status, error_message, event_type in rows
        if classify_trigger_kind(event_type, status, error_message) is not None
    }
    assert expected == {1, 2, 6, 7, 8, 9}

    for sql in (file_sql, streaming_worker._TRIGGER_SCAN_QUERY):
      connection = sqlite3.connect(":memory:")
      connection.execute(
          """CREATE TABLE trigger_rows (
            row_id INTEGER PRIMARY KEY,
            status TEXT,
            error_message TEXT,
            event_type TEXT,
            timestamp INTEGER,
            session_id TEXT
          )"""
      )
      connection.executemany(
          "INSERT INTO trigger_rows VALUES (?, ?, ?, ?, 1, 'session')",
          rows,
      )
      where_clause = _extract_trigger_where_clause(sql)
      selected = {
          row[0]
          for row in connection.execute(
              f"SELECT row_id FROM trigger_rows WHERE {where_clause}"
          )
      }

      assert selected == expected

  def test_trigger_query_matches_worker_scan_query(self, streaming_worker):
    sql = (_ROOT / "deploy/streaming_evaluation/trigger_query.sql").read_text()
    normalized_file = (
        _normalize_sql(sql)
        .replace(
            "`PROJECT.DATASET.SOURCE_TABLE`",
            "`{project}.{dataset}.{table}`",
        )
        .replace(
            "SCAN_START",
            "@scan_start",
        )
        .replace(
            "SCAN_END",
            "@scan_end",
        )
    )

    assert normalized_file == _normalize_sql(
        streaming_worker._TRIGGER_SCAN_QUERY
    )

  def test_trigger_query_contains_expected_scan_fields(self):
    sql = (_ROOT / "deploy/streaming_evaluation/trigger_query.sql").read_text()

    for field in (
        "session_id",
        "trace_id",
        "span_id",
        "event_type",
        "trigger_timestamp",
        "trigger_kind",
    ):
      assert field in sql

  def test_setup_assets_point_to_scheduler_and_state_tables(self):
    setup_sh = (_ROOT / "deploy/streaming_evaluation/setup.sh").read_text()
    readme = (_ROOT / "deploy/streaming_evaluation/README.md").read_text()
    requirements = (
        _ROOT / "deploy/streaming_evaluation/requirements.txt"
    ).read_text()

    assert ".streaming_evaluation_state.json" in setup_sh
    assert "streaming_evaluation_results" in setup_sh
    assert "_streaming_eval_state" in setup_sh
    assert "_streaming_eval_runs" in setup_sh
    assert 'PROJECT and DATASET are required for "up"' in setup_sh
    assert 'cp "$SCRIPT_DIR/requirements.txt" "$staging/"' in setup_sh
    assert "wait_for_service_account" in setup_sh
    assert "scheduler jobs create http" in setup_sh
    assert "cloudscheduler.googleapis.com" in setup_sh
    assert "roles/iam.serviceAccountOpenIdTokenCreator" in setup_sh
    assert "--timeout 300" in setup_sh
    assert "trap 'rm -rf \"$staging\"' RETURN" in setup_sh
    assert "Cloud Scheduler" in readme
    assert "No special BigQuery reservation is required" in readme
    assert "enable the required Cloud Run" in readme
    assert "BigQuery tables were preserved intentionally" in setup_sh
    assert "intentionally preserves the BigQuery tables" in readme
    assert "pyyaml>=6.0" in requirements
    assert "google-adk" not in requirements
    assert setup_sh.index(
        'ensure_scheduler_job "$scheduler_sa_email" "$url"'
    ) < (setup_sh.index('write_state "$bq_location" "$scheduler_sa_email"'))

  def test_streaming_worker_import_does_not_require_google_adk(self):
    script = f"""
import builtins
import importlib.util
import pathlib
import sys

root = pathlib.Path({str(_ROOT)!r})
orig_import = builtins.__import__

def blocked(name, globals=None, locals=None, fromlist=(), level=0):
  if name == "google.adk" or name.startswith("google.adk."):
    raise ImportError("blocked google.adk")
  return orig_import(name, globals, locals, fromlist, level)

builtins.__import__ = blocked
sys.path.insert(0, str(root / "src"))
spec = importlib.util.spec_from_file_location(
    "streaming_worker_no_adk",
    root / "deploy/streaming_evaluation/worker.py",
)
module = importlib.util.module_from_spec(spec)
sys.modules["streaming_worker_no_adk"] = module
spec.loader.exec_module(module)
print("ok")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        cwd=_ROOT,
        text=True,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
