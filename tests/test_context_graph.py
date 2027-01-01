# Copyright 2025 Google LLC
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

"""Tests for the context_graph module."""

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import logging
import re
import sqlite3
from unittest.mock import call
from unittest.mock import MagicMock
from unittest.mock import patch

from google.api_core.exceptions import Conflict
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
from pydantic import ValidationError
import pytest

from bigquery_agent_analytics._telemetry import LabeledBigQueryClient
from bigquery_agent_analytics.context_graph import _ExtractedDecisionPoints
from bigquery_agent_analytics.context_graph import BizNode
from bigquery_agent_analytics.context_graph import Candidate
from bigquery_agent_analytics.context_graph import ContextGraphConfig
from bigquery_agent_analytics.context_graph import ContextGraphManager
from bigquery_agent_analytics.context_graph import DecisionPoint
from bigquery_agent_analytics.context_graph import WorldChangeAlert
from bigquery_agent_analytics.context_graph import WorldChangeReport
from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT


def _load_job_with_count(output_rows):
  job = MagicMock(output_rows=None)

  def finish_load():
    job.output_rows = output_rows

  job.result.side_effect = finish_load
  return job


class _SqliteDecisionTables:
  """Runs the decision tables' publish SQL against sqlite.

  A stand-in for BigQuery that applies the real DELETE and INSERT
  statements, so a test can check which stored rows survive a rebuild.
  *replies* maps span_id to what AI.GENERATE returns for it: the
  decisions_json text, or a dict of row fields such as ``status`` (or
  ``session_id``, which is ``sess-1`` otherwise). A list of
  ``(span_id, reply)`` pairs gives several rows for one span. *payloads*
  are the rows the client-side extraction query returns.
  """

  _TABLES = {
      "decision_points": (
          "decision_id, session_id, span_id, decision_type, description"
      ),
      "candidates": (
          "candidate_id, decision_id, session_id, name, score, status,"
          " rejection_rationale"
      ),
      "made_decision_edges": "edge_id, span_id, decision_id, created_at",
      "candidate_edges": (
          "edge_id, decision_id, candidate_id, edge_type,"
          " rejection_rationale, created_at"
      ),
  }

  def __init__(self):
    self.db = sqlite3.connect(":memory:")
    # SQLite before 3.44, as on the CI runners, has no built-in CONCAT.
    if sqlite3.sqlite_version_info < (3, 44, 0):
      self.db.create_function(
          "CONCAT",
          -1,
          lambda *parts: "".join(str(p) for p in parts if p is not None),
      )
    for table, columns in self._TABLES.items():
      self.db.execute(f"CREATE TABLE {table} ({columns})")
    self.replies = {}
    self.payloads = []
    # Raised by the extraction query when set, as for a timeout.
    self.extraction_error = None
    self.client = MagicMock()
    self.client.query.side_effect = self._query
    self.client.load_table_from_json.side_effect = self._load

  def rows(self, table, column):
    return sorted(
        r[0] for r in self.db.execute(f"SELECT {column} FROM {table}")
    )

  def _load(self, rows, staging_ref, job_config):
    name = staging_ref.split(".")[-1]
    columns = [f.name for f in job_config.schema]
    self.db.execute(f"CREATE TABLE {name} ({', '.join(columns)})")
    self.db.executemany(
        f"INSERT INTO {name} VALUES ({', '.join('?' * len(columns))})",
        [[row[c] for c in columns] for row in rows],
    )
    return _load_job_with_count(len(rows))

  def _query(self, sql, job_config=None):
    job = MagicMock()
    job.result.return_value = []
    is_extraction = "decisions_json" in sql or (
        "AS payload_text" in sql and "HITL_CONFIRMATION_REQUEST" in sql
    )
    if self.extraction_error is not None and is_extraction:
      raise self.extraction_error
    if "decisions_json" in sql:
      replies = self.replies
      if isinstance(replies, dict):
        replies = list(replies.items())
      job.result.return_value = [
          {
              "span_id": span,
              "session_id": "sess-1",
              **(raw if isinstance(raw, dict) else {"decisions_json": raw}),
          }
          for span, raw in replies
      ]
    elif is_extraction:
      job.result.return_value = list(self.payloads)
    elif sql.startswith("BEGIN TRANSACTION") and "decision" in sql:
      params = {}
      for p in job_config.query_parameters:
        if p.name == "keep_spans":
          params[p.name] = json.dumps(
              [
                  [v.struct_values["session_id"], v.struct_values["span_id"]]
                  for v in p.values
              ]
          )
        else:
          params[p.name] = json.dumps(p.values)
      body = sql.split("BEGIN\n", 1)[1].split("\n  COMMIT TRANSACTION;")[0]
      for statement in body.split(";\n  "):
        self.db.execute(self._to_sqlite(statement.rstrip(";")), params)
    return job

  @staticmethod
  def _to_sqlite(sql):
    sql = re.sub(r"`[^`]*\.([^`.]+)`", r"\1", sql)
    sql = re.sub(r"(DELETE FROM \w+) (\w+)\n", r"\1 AS \2\n", sql)
    sql = sql.replace(
        "UNNEST(@keep_spans) k",
        "(SELECT json_extract(value, '$[0]') AS session_id,"
        " json_extract(value, '$[1]') AS span_id"
        " FROM json_each(:keep_spans)) k",
    )
    sql = sql.replace(
        "UNNEST(@session_ids)", "(SELECT value FROM json_each(:session_ids))"
    )
    # Older SQLite versions lack IS NOT DISTINCT FROM.
    # SQLite IS is the equivalent null-safe comparison.
    sql = sql.replace("IS NOT DISTINCT FROM", "IS")
    return sql.replace("CURRENT_TIMESTAMP()", "CURRENT_TIMESTAMP")


def _assert_staging_dropped(client):
  staging_refs = [
      str(c.args[0].reference) for c in client.create_table.call_args_list
  ]
  assert staging_refs
  assert staging_refs == [
      c.args[1] for c in client.load_table_from_json.call_args_list
  ]
  assert len(set(staging_refs)) == len(staging_refs)
  assert client.delete_table.call_args_list == [
      call(ref, not_found_ok=True) for ref in staging_refs
  ]


def _assert_no_publish(client):
  assert not [
      c.args[0]
      for c in client.query.call_args_list
      if "DELETE FROM" in c.args[0] or "INSERT INTO" in c.args[0]
  ], "a staging failure must leave all target rows alone"


@pytest.mark.parametrize(
    "client_type", [bigquery.Client, LabeledBigQueryClient]
)
def test_staging_load_overrides_tolerant_client_defaults(client_type):
  client = client_type(
      project="p",
      credentials=AnonymousCredentials(),
      default_load_job_config=bigquery.LoadJobConfig(
          max_bad_records=5, ignore_unknown_values=True, autodetect=True
      ),
  )
  manager = ContextGraphManager("p", "d", client=client)
  job = _load_job_with_count(1)
  with (
      patch.object(client, "create_table") as create,
      patch.object(client, "query") as query,
      patch.object(client, "delete_table"),
      patch.object(client, "get_table"),
      patch.object(client, "load_table_from_file", return_value=job) as load,
  ):
    assert manager.store_biz_nodes([BizNode("s1", "sess-1", "Product", "A")])

  config = load.call_args.kwargs["job_config"].to_api_repr()["load"]
  assert config["maxBadRecords"] == 0
  assert config["ignoreUnknownValues"] is False
  assert config["autodetect"] is False
  job.result.assert_called_once()
  assert "BEGIN TRANSACTION" in query.call_args.args[0]
  table = create.call_args.args[0]
  assert config["schema"]["fields"] == [f.to_api_repr() for f in table.schema]
  assert config["writeDisposition"] == "WRITE_EMPTY"
  assert config["createDisposition"] == "CREATE_NEVER"
  assert (
      timedelta(hours=5, minutes=59)
      < (table.expires - datetime.now(timezone.utc))
      <= timedelta(hours=6)
  )


def test_staging_schemas_match_target_ddl():
  client = MagicMock()
  client.load_table_from_json.side_effect = [
      _load_job_with_count(1) for _ in range(3)
  ]
  mgr = ContextGraphManager("p", "d", client=client)
  assert mgr.store_biz_nodes([BizNode("s1", "sess-1", "Product", "A")])
  assert mgr.store_decision_points(
      [DecisionPoint("dp-1", "sess-1", "s1", "test")],
      [Candidate("c-1", "dp-1", "sess-1", "A")],
  )

  ddls = {
      table: [tuple(column.split()) for column in columns.split(",")]
      for query in client.query.call_args_list
      for table, columns in re.findall(
          r"CREATE TABLE IF NOT EXISTS\s+`([^`]+)`\s*\(([^)]+)\)",
          query.args[0],
      )
  }
  targets = [
      mgr.config.biz_nodes_table,
      mgr.config.decision_points_table,
      mgr.config.candidates_table,
  ]
  assert client.create_table.call_count == len(targets)
  assert client.load_table_from_json.call_count == len(targets)
  for target, create, load in zip(
      targets,
      client.create_table.call_args_list,
      client.load_table_from_json.call_args_list,
  ):
    expected = ddls[f"p.d.{target}"]
    assert [(f.name, f.field_type) for f in create.args[0].schema] == expected
    assert [
        (f.name, f.field_type) for f in load.kwargs["job_config"].schema
    ] == expected


@pytest.mark.parametrize(
    ("method", "args", "ddl_count"),
    [
        ("store_biz_nodes", ([BizNode("s1", "sess-1", "Product", "A")],), 1),
        (
            "store_decision_points",
            ([DecisionPoint("dp-1", "sess-1", "s1", "test")], []),
            4,
        ),
        ("create_cross_links", (["sess-1"],), 1),
        ("create_decision_edges", (["sess-1"],), 4),
    ],
)
@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        ("Transaction is aborted due to Concurrent update against table", True),
        pytest.param(
            "400 Concurrent conflicting update to DML transaction conflict",
            True,
            id="dml-conflict",
        ),
        pytest.param(
            "Concurrent conflicting DML statements exceed the queue limit",
            False,
            id="dml-queue-limit",
        ),
        ("Not found: source table", False),
        (
            "Exceeded rate limits: too many table update operations for this table",
            False,
        ),
        ("Exceeded rate limits: too many concurrent queries", False),
    ],
)
def test_publish_failure_after_ddl(
    method, args, ddl_count, error, retryable, caplog
):
  client = MagicMock()
  client.load_table_from_json.return_value = _load_job_with_count(1)
  ddl_jobs = []
  failed_jobs = []
  caplog.set_level("INFO")

  def run_query(sql, *, job_config):
    if sql.startswith("CREATE TABLE"):
      job = MagicMock()
      ddl_jobs.append(job)
      return job
    if "INSERT INTO" in sql:
      assert len(ddl_jobs) == ddl_count
      for job in ddl_jobs:
        job.result.assert_called_once()
      job = MagicMock()
      job.result.side_effect = RuntimeError(error)
      failed_jobs.append(job)
      return job
    return MagicMock()

  client.query.side_effect = run_query
  mgr = ContextGraphManager("p", "d", client=client)
  with (
      patch("bigquery_agent_analytics.context_graph.time.sleep") as sleep,
      patch(
          "bigquery_agent_analytics.context_graph.random.uniform",
          side_effect=[75.0, 150.0],
      ) as uniform,
  ):
    assert getattr(mgr, method)(*args) is False

  attempts = 3 if retryable else 1
  assert len(failed_jobs) == attempts
  for job in failed_jobs:
    job.result.assert_called_once()
  if retryable:
    assert uniform.call_args_list == [call(60.0, 90.0), call(120.0, 180.0)]
    assert sleep.call_args_list == [call(75.0), call(150.0)]
  else:
    uniform.assert_not_called()
    sleep.assert_not_called()
  queries = [query.args[0] for query in client.query.call_args_list]
  assert all(sql.startswith("CREATE TABLE") for sql in queries[:ddl_count])
  assert len(queries) == ddl_count + attempts
  sql = queries[-1]
  assert sql.startswith("BEGIN TRANSACTION;\nBEGIN\n")
  assert sql.index("BEGIN TRANSACTION;") < sql.index("DELETE FROM")
  assert sql.index("DELETE FROM") < sql.index("INSERT INTO")
  assert sql.index("INSERT INTO") < sql.index("COMMIT TRANSACTION;")
  assert "ROLLBACK TRANSACTION;\n  RAISE;" in sql
  assert error in caplog.text
  retry_levels = [
      record.levelno
      for record in caplog.records
      if record.getMessage().startswith("Retrying ")
  ]
  assert retry_levels == [logging.WARNING] * (attempts - 1)
  assert ("concurrent call changed the same table" in caplog.text) is retryable
  assert ("This call changed no rows" in caplog.text) is retryable
  assert ("retried with backoff" in caplog.text) is retryable
  assert ("Gave up after 3 attempts" in caplog.text) is retryable


@pytest.mark.parametrize(
    ("jitter_bound", "expected_delays"),
    [(min, [2.5, 5.0]), (max, [3.75, 7.5])],
)
def test_publish_uses_configured_retry_delay(jitter_bound, expected_delays):
  client = MagicMock()
  client.query.return_value.result.side_effect = [
      None,
      RuntimeError("Concurrent update against table"),
      RuntimeError("Concurrent update against table"),
      None,
  ]
  config = ContextGraphConfig(publish_retry_delay_seconds=2.5)
  mgr = ContextGraphManager("p", "d", config=config, client=client)
  with (
      patch("bigquery_agent_analytics.context_graph.time.sleep") as sleep,
      patch(
          "bigquery_agent_analytics.context_graph.random.uniform",
          side_effect=jitter_bound,
      ),
  ):
    assert mgr.create_cross_links(["sess-1"])

  assert sleep.call_args_list == [call(delay) for delay in expected_delays]


def test_publish_retry_reuses_staging_until_success():
  client = MagicMock()
  load = _load_job_with_count(1)
  client.load_table_from_json.return_value = load
  first_job = MagicMock()
  first_job.result.side_effect = RuntimeError(
      "Transaction is aborted due to concurrent update against table"
  )
  second_job = MagicMock()

  def finish_publish():
    load.result.assert_called_once()
    client.delete_table.assert_not_called()

  second_job.result.side_effect = finish_publish
  jobs = iter([MagicMock(), first_job, second_job])
  sent_configs = []

  def run_query(sql, *, job_config):
    # Copied at dispatch time, so a later change to the config is not hidden.
    sent_configs.append(job_config.to_api_repr())
    return next(jobs)

  client.query.side_effect = run_query
  mgr = ContextGraphManager("p", "d", client=client)
  with (
      patch("bigquery_agent_analytics.context_graph.time.sleep") as sleep,
      patch(
          "bigquery_agent_analytics.context_graph.random.uniform",
          return_value=75.0,
      ) as uniform,
  ):
    assert (
        mgr.store_biz_nodes([BizNode("s1", "sess-1", "Product", "A")]) is True
    )

  uniform.assert_called_once_with(60.0, 90.0)
  sleep.assert_called_once_with(75.0)
  first_job.result.assert_called_once()
  second_job.result.assert_called_once()
  client.load_table_from_json.assert_called_once()
  _assert_staging_dropped(client)
  ddl, first_publish, second_publish = client.query.call_args_list
  assert ddl.args[0].startswith("CREATE TABLE")
  assert first_publish.args == second_publish.args
  assert sent_configs[1] == sent_configs[2]
  (param,) = sent_configs[2]["query"]["queryParameters"]
  assert param["parameterValue"] == {"arrayValues": [{"value": "sess-1"}]}


def test_publish_retry_preserves_sdk_labels_and_parameters(caplog):
  client = LabeledBigQueryClient(
      project="p", credentials=AnonymousCredentials()
  )
  first_job = MagicMock()
  first_job.result.side_effect = RuntimeError("Concurrent update against table")
  config = ContextGraphConfig(publish_retry_delay_seconds=0)
  mgr = ContextGraphManager("p", "d", config=config, client=client)
  with (
      patch("bigquery_agent_analytics.context_graph.time.sleep") as sleep,
      patch.object(
          bigquery.Client,
          "query",
          side_effect=[MagicMock(), first_job, MagicMock()],
      ) as query,
  ):
    assert mgr.create_cross_links(["sess-1"])

  sleep.assert_called_once_with(0)
  assert "reserved SDK label keys" not in caplog.text
  _, first_publish, second_publish = query.call_args_list
  assert first_publish.args == second_publish.args
  first_config = first_publish.kwargs["job_config"]
  second_config = second_publish.kwargs["job_config"]
  assert first_config is not second_config
  assert first_config.labels == second_config.labels
  assert first_config.labels["sdk_feature"] == "context-graph"
  assert first_config.labels["sdk_surface"] == "python"
  assert "sdk_version" in first_config.labels
  expected = bigquery.ArrayQueryParameter("session_ids", "STRING", ["sess-1"])
  for job_config in (first_config, second_config):
    assert [p.to_api_repr() for p in job_config.query_parameters] == [
        expected.to_api_repr()
    ]


@pytest.mark.parametrize(
    ("method", "edge_attrs"),
    [
        ("create_cross_links", ["cross_links_table"]),
        (
            "create_decision_edges",
            ["made_decision_edges_table", "candidate_edges_table"],
        ),
    ],
)
@pytest.mark.parametrize("session_ids", [[], ["sess-1", "sess-2"]])
def test_edge_rebuild_publishes_one_ordered_script(
    method, edge_attrs, session_ids
):
  client = MagicMock()
  mgr = ContextGraphManager("p", "d", client=client)
  assert getattr(mgr, method)(session_ids) is True

  queries = [
      query
      for query in client.query.call_args_list
      if "DELETE FROM" in query.args[0] or "INSERT INTO" in query.args[0]
  ]
  assert len(queries) == 1
  sql = queries[0].args[0]
  tables = [f"p.d.{getattr(mgr.config, attr)}" for attr in edge_attrs]
  offsets = [sql.index("BEGIN TRANSACTION;")]
  offsets.extend(sql.index(f"DELETE FROM `{table}`") for table in tables)
  offsets.extend(sql.index(f"INSERT INTO `{table}`") for table in tables)
  offsets.append(sql.index("COMMIT TRANSACTION;"))
  assert offsets == sorted(offsets)
  assert sql.count("IN UNNEST(@session_ids)") == 2 * len(tables)
  (param,) = queries[0].kwargs["job_config"].query_parameters
  assert param.name == "session_ids"
  assert param.array_type == "STRING"
  assert param.values == session_ids


@pytest.mark.parametrize("staged", [1, 0, None, 3, True])
def test_store_biz_nodes_stage_count_mismatch_preserves_target(staged, caplog):
  client = MagicMock()
  job = _load_job_with_count(staged)
  client.load_table_from_json.return_value = job
  manager = ContextGraphManager("p", "d", client=client)
  nodes = [BizNode("s1", "sess-1", "Product", "A")]
  if staged is not True:
    nodes.append(BizNode("s2", "sess-1", "Product", "B"))

  assert manager.store_biz_nodes(nodes) is False
  _assert_no_publish(client)
  _assert_staging_dropped(client)
  job.result.assert_called_once()
  assert f"staged {staged} of {len(nodes)} rows" in caplog.text
  assert f"for p.d.{manager.config.biz_nodes_table}" in caplog.text


def test_staging_create_conflict_leaves_the_existing_table(caplog):
  client = MagicMock()
  client.create_table.side_effect = Conflict("Already Exists")
  manager = ContextGraphManager("p", "d", client=client)

  assert not manager.store_biz_nodes([BizNode("s1", "sess-1", "Product", "A")])

  assert client.create_table.call_args.kwargs.get("exists_ok", False) is False
  client.load_table_from_json.assert_not_called()
  client.delete_table.assert_not_called()
  _assert_no_publish(client)
  assert "Already Exists" in caplog.text


def test_staging_name_fits_a_target_at_the_name_limit():
  client = MagicMock()
  client.load_table_from_json.return_value = _load_job_with_count(1)
  config = ContextGraphConfig(biz_nodes_table="n" * 1024)
  manager = ContextGraphManager("p", "d", client=client, config=config)

  assert manager.store_biz_nodes([BizNode("s1", "sess-1", "Product", "A")])

  assert len(client.create_table.call_args.args[0].table_id.encode()) <= 1024
  _assert_staging_dropped(client)


# ------------------------------------------------------------------ #
# Data Model Tests                                                     #
# ------------------------------------------------------------------ #


class TestBizNode:
  """Tests for BizNode dataclass."""

  def test_creation(self):
    node = BizNode(
        span_id="span-1",
        session_id="sess-1",
        node_type="Product",
        node_value="Yahoo Homepage",
    )
    assert node.node_type == "Product"
    assert node.node_value == "Yahoo Homepage"
    assert node.confidence == 1.0
    assert node.metadata == {}

  def test_with_confidence(self):
    node = BizNode(
        span_id="span-1",
        session_id="sess-1",
        node_type="Targeting",
        node_value="Millennials",
        confidence=0.92,
        metadata={"source": "brief"},
    )
    assert node.confidence == 0.92
    assert node.metadata["source"] == "brief"


class TestWorldChangeAlert:
  """Tests for WorldChangeAlert model."""

  def test_creation(self):
    alert = WorldChangeAlert(
        biz_node="Yahoo Homepage",
        original_state="Product: Yahoo Homepage",
        current_state="unavailable",
        drift_type="inventory_depleted",
        severity=0.9,
    )
    assert alert.biz_node == "Yahoo Homepage"
    assert alert.drift_type == "inventory_depleted"
    assert alert.severity == 0.9
    assert alert.recommendation == "Review before approving."


class TestWorldChangeReport:
  """Tests for WorldChangeReport model."""

  def test_safe_report(self):
    report = WorldChangeReport(
        session_id="sess-1",
        total_entities_checked=5,
        stale_entities=0,
        is_safe_to_approve=True,
    )
    assert report.is_safe_to_approve
    assert report.stale_entities == 0
    assert "Safe to approve  : True" in report.summary()

  def test_unsafe_report(self):
    alert = WorldChangeAlert(
        biz_node="Yahoo Homepage",
        original_state="Product: Yahoo Homepage",
        current_state="sold_out",
        drift_type="inventory_depleted",
        severity=0.95,
    )
    report = WorldChangeReport(
        session_id="sess-1",
        alerts=[alert],
        total_entities_checked=3,
        stale_entities=1,
        is_safe_to_approve=False,
    )
    assert not report.is_safe_to_approve
    assert report.stale_entities == 1
    summary = report.summary()
    assert "inventory_depleted" in summary
    assert "Yahoo Homepage" in summary

  def test_summary_format(self):
    report = WorldChangeReport(
        session_id="sess-42",
        total_entities_checked=10,
        stale_entities=2,
        is_safe_to_approve=False,
        alerts=[
            WorldChangeAlert(
                biz_node="Product A",
                original_state="available",
                current_state="depleted",
                drift_type="unavailable",
                severity=0.8,
            ),
            WorldChangeAlert(
                biz_node="Product B",
                original_state="$50",
                current_state="$75",
                drift_type="price_changed",
                severity=0.6,
            ),
        ],
    )
    summary = report.summary()
    assert "sess-42" in summary
    assert "Entities checked : 10" in summary
    assert "Stale entities   : 2" in summary
    assert "Product A" in summary
    assert "Product B" in summary


class TestContextGraphConfig:
  """Tests for ContextGraphConfig model."""

  def test_defaults(self):
    config = ContextGraphConfig()
    assert config.biz_nodes_table == "extracted_biz_nodes"
    assert config.cross_links_table == "context_cross_links"
    assert config.graph_name == "agent_context_graph"
    assert config.max_hops == 20
    assert config.publish_retry_delay_seconds == 60.0
    assert "Product" in config.entity_types

  def test_accepts_maximum_publish_retry_delay(self):
    config = ContextGraphConfig(publish_retry_delay_seconds=300)
    assert config.publish_retry_delay_seconds == 300.0

  @pytest.mark.parametrize(
      "delay", [-1, 300.01, 301, float("nan"), float("inf"), True, False]
  )
  def test_rejects_invalid_publish_retry_delay(self, delay):
    with pytest.raises(ValidationError, match="publish_retry_delay_seconds"):
      ContextGraphConfig(publish_retry_delay_seconds=delay)

  def test_custom_config(self):
    config = ContextGraphConfig(
        graph_name="adcp_graph",
        entity_types=["Ad", "Inventory"],
        max_hops=10,
    )
    assert config.graph_name == "adcp_graph"
    assert config.entity_types == ["Ad", "Inventory"]
    assert config.max_hops == 10


# ------------------------------------------------------------------ #
# ContextGraphManager Tests                                            #
# ------------------------------------------------------------------ #


class TestContextGraphManager:
  """Tests for ContextGraphManager."""

  def _make_manager(self, mock_client=None):
    return ContextGraphManager(
        project_id="test-project",
        dataset_id="test_dataset",
        table_id="agent_events",
        client=mock_client or MagicMock(),
    )

  def test_resolve_endpoint_short_name(self):
    mgr = self._make_manager()
    ep = mgr._resolve_endpoint()
    assert ep == (
        "https://aiplatform.googleapis.com/v1/projects/"
        "test-project/locations/global/publishers/google/"
        f"models/{DEFAULT_ENDPOINT}"
    )

  def test_resolve_endpoint_full_url(self):
    mgr = self._make_manager()
    mgr.config = ContextGraphConfig(
        endpoint="https://aiplatform.googleapis.com/v1/projects/p/locations/global/publishers/google/models/gemini-3-flash-preview"
    )
    ep = mgr._resolve_endpoint()
    assert ep.startswith("https://")
    assert "gemini-3-flash-preview" in ep

  def test_resolve_endpoint_rejects_legacy_ref(self):
    mgr = self._make_manager()
    mgr.config = ContextGraphConfig(endpoint="my-project.my_dataset.my_model")
    with pytest.raises(ValueError, match="Legacy BQ ML"):
      mgr._resolve_endpoint()

  def test_get_property_graph_ddl(self):
    mgr = self._make_manager()
    ddl = mgr.get_property_graph_ddl()
    assert "CREATE OR REPLACE PROPERTY GRAPH" in ddl
    assert "test-project" in ddl
    assert "test_dataset" in ddl
    assert "agent_events" in ddl
    assert "TechNode" in ddl
    assert "BizNode" in ddl
    assert "Caused" in ddl
    assert "Evaluated" in ddl
    # P1: composite keys
    assert "KEY (biz_node_id)" in ddl
    assert "KEY (link_id)" in ddl

  def test_get_property_graph_ddl_custom_name(self):
    mgr = self._make_manager()
    ddl = mgr.get_property_graph_ddl(graph_name="my_graph")
    assert "my_graph" in ddl

  def test_get_reasoning_chain_gql(self):
    mgr = self._make_manager()
    gql = mgr.get_reasoning_chain_gql(
        decision_event_type="HITL_CONFIRMATION_REQUEST_COMPLETED",
        biz_entity="Yahoo Homepage",
    )
    assert "GRAPH" in gql
    assert "MATCH" in gql
    assert "Caused" in gql
    assert "Evaluated" in gql
    # P2: biz_entity is parameterized, not interpolated
    assert "@biz_entity" in gql
    assert "Yahoo Homepage" not in gql

  def test_get_reasoning_chain_gql_no_entity(self):
    mgr = self._make_manager()
    gql = mgr.get_reasoning_chain_gql(
        decision_event_type="AGENT_COMPLETED",
    )
    assert "GRAPH" in gql
    assert "@biz_entity" not in gql

  def test_get_causal_chain_gql(self):
    mgr = self._make_manager()
    gql = mgr.get_causal_chain_gql(session_id="sess-1")
    assert "GRAPH" in gql
    assert "MATCH" in gql
    assert "USER_MESSAGE_RECEIVED" in gql

  def test_create_property_graph_success(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    result = mgr.create_property_graph()
    assert result is True
    mock_client.query.assert_called_once()
    mock_job.result.assert_called_once()

  def test_create_property_graph_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BigQuery error")
    mgr = self._make_manager(mock_client)

    result = mgr.create_property_graph()
    assert result is False

  def test_store_biz_nodes_empty(self):
    client = MagicMock()
    mgr = self._make_manager(client)
    client.reset_mock()
    assert mgr.store_biz_nodes([]) is True
    assert client.mock_calls == []

  def test_store_biz_nodes_success(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_load_job = MagicMock(output_rows=1)
    mock_client.load_table_from_json.return_value = mock_load_job
    mgr = self._make_manager(mock_client)

    nodes = [
        BizNode(
            span_id="s1",
            session_id="sess-1",
            node_type="Product",
            node_value="Homepage",
        ),
    ]
    result = mgr.store_biz_nodes(nodes)
    assert result is True
    mock_client.load_table_from_json.assert_called_once()
    # Streaming insert path must NOT be used — that's the buffered
    # write path that breaks rerun idempotency.
    mock_client.insert_rows_json.assert_not_called()

  def test_store_biz_nodes_load_failure_preserves_target(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_client.load_table_from_json.return_value.result.side_effect = (
        RuntimeError("load failed")
    )
    mgr = self._make_manager(mock_client)

    nodes = [
        BizNode(
            span_id="s1",
            session_id="sess-1",
            node_type="Product",
            node_value="Homepage",
        ),
    ]
    result = mgr.store_biz_nodes(nodes)
    assert result is False
    _assert_no_publish(mock_client)
    _assert_staging_dropped(mock_client)

  def test_store_biz_nodes_dedupes_by_biz_node_id_and_uses_load_job(self):
    """The BizNode KEY in the property graph is biz_node_id, so the
    backing table must have at most one row per id. ``store_biz_nodes``
    dedupes (last-wins) before insert AND writes via a load job, not
    via the streaming-insert API.

    Loading to staging makes the rows available to the publish
    transaction immediately.
    """
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_load_job = MagicMock(output_rows=2)
    mock_client.load_table_from_json.return_value = mock_load_job
    mgr = self._make_manager(mock_client)

    nodes = [
        BizNode(
            span_id="s1",
            session_id="sess-1",
            node_type="Product",
            node_value="Homepage",
            confidence=0.5,
        ),
        BizNode(
            span_id="s1",
            session_id="sess-1",
            node_type="Product",
            node_value="Homepage",
            confidence=0.9,  # later — should win
        ),
        BizNode(
            span_id="s2",
            session_id="sess-1",
            node_type="Product",
            node_value="Other",
        ),
    ]
    assert mgr.store_biz_nodes(nodes) is True
    mock_client.insert_rows_json.assert_not_called()
    args, _ = mock_client.load_table_from_json.call_args
    loaded_rows = args[0]
    biz_ids = [r["biz_node_id"] for r in loaded_rows]
    assert len(biz_ids) == len(
        set(biz_ids)
    ), f"load_table_from_json received duplicate biz_node_id keys: {biz_ids}"
    dup_row = next(
        r for r in loaded_rows if r["biz_node_id"] == "s1:Product:Homepage"
    )
    assert dup_row["confidence"] == 0.9

  def test_store_biz_nodes_deletes_sessions_before_deduplication(self):
    client = MagicMock()
    client.load_table_from_json.return_value = _load_job_with_count(1)
    mgr = self._make_manager(client)
    assert mgr.store_biz_nodes(
        [
            BizNode("s1", "sess-1", "Product", "A"),
            BizNode("s1", "sess-2", "Product", "A"),
        ]
    )

    rows = client.load_table_from_json.call_args.args[0]
    assert len(rows) == 1
    assert rows[0]["session_id"] == "sess-2"
    publish = client.query.call_args
    assert "DELETE FROM" in publish.args[0]
    assert publish.kwargs["job_config"].query_parameters[0].values == [
        "sess-1",
        "sess-2",
    ]

  @pytest.mark.parametrize("session_id", ["", "sess-1"])
  def test_store_biz_nodes_publishes_atomically_on_each_run(self, session_id):
    client = MagicMock()
    mgr = self._make_manager(client)
    target = f"{mgr.project_id}.{mgr.dataset_id}.{mgr.config.biz_nodes_table}"
    nodes = [BizNode("s1", session_id, "Product", "Homepage")]
    client.delete_table.side_effect = [RuntimeError("cleanup denied"), None]
    for _ in range(2):
      load = _load_job_with_count(1)
      client.load_table_from_json.return_value = load
      client.query.reset_mock()

      def run_query(sql, *, job_config):
        if "INSERT INTO" in sql:
          load.result.assert_called_once()
        return MagicMock()

      client.query.side_effect = run_query
      assert mgr.store_biz_nodes(nodes) is True

      queries = [
          c
          for c in client.query.call_args_list
          if "DELETE FROM" in c.args[0] or "INSERT INTO" in c.args[0]
      ]
      assert len(queries) == 1 and "BEGIN TRANSACTION;" in queries[0].args[0]
      sql = " ".join(queries[0].args[0].split())
      parameters = queries[0].kwargs["job_config"].query_parameters
      columns = (
          "biz_node_id, span_id, session_id, node_type, node_value, "
          "confidence, artifact_uri"
      )
      staging = client.load_table_from_json.call_args.args[1]
      assert staging != target
      assert (
          f"INSERT INTO `{target}` ({columns}) SELECT {columns} FROM `{staging}`;"
          in sql
      )
      if session_id:
        assert sql.index(f"DELETE FROM `{target}`") < sql.index("INSERT INTO")
        assert parameters[0].values == [session_id]
      else:
        assert "DELETE FROM" not in sql
        assert parameters == []
      assert "COMMIT TRANSACTION;" in sql
      assert "EXCEPTION WHEN ERROR THEN ROLLBACK TRANSACTION; RAISE;" in sql

    _assert_staging_dropped(client)

  def test_detect_world_changes_no_drift(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    report = mgr.detect_world_changes(session_id="sess-1")
    assert report.is_safe_to_approve
    assert report.stale_entities == 0
    assert len(report.alerts) == 0

  def test_detect_world_changes_with_drift(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    # Simulate returned biz nodes with evaluated_at timestamps
    mock_job.result.return_value = [
        {
            "span_id": "s1",
            "node_type": "Product",
            "node_value": "Yahoo Homepage",
            "confidence": 0.95,
            "evaluated_at": datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
        },
        {
            "span_id": "s2",
            "node_type": "Targeting",
            "node_value": "Millennials",
            "confidence": 0.90,
            "evaluated_at": datetime(2025, 6, 1, 12, 1, tzinfo=timezone.utc),
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    def check_state(node):
      # Verify evaluated_at timestamp is passed through
      assert node.evaluated_at is not None
      if node.node_value == "Yahoo Homepage":
        return {
            "available": False,
            "current_value": "sold_out",
            "drift_type": "inventory_depleted",
            "severity": 0.95,
        }
      return {"available": True, "current_value": node.node_value}

    report = mgr.detect_world_changes(
        session_id="sess-1",
        current_state_fn=check_state,
    )
    assert not report.is_safe_to_approve
    assert report.stale_entities == 1
    assert len(report.alerts) == 1
    assert report.alerts[0].biz_node == "Yahoo Homepage"
    assert report.alerts[0].drift_type == "inventory_depleted"

  def test_detect_world_changes_fn_exception(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s1",
            "node_type": "Product",
            "node_value": "Test",
            "confidence": 1.0,
            "evaluated_at": datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    def bad_fn(node):
      raise RuntimeError("API failure")

    report = mgr.detect_world_changes(
        session_id="sess-1",
        current_state_fn=bad_fn,
    )
    # Fail-closed: callback failure → not safe to approve
    assert not report.is_safe_to_approve
    assert report.check_failed is True

  def test_detect_world_changes_query_failure_is_fail_closed(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BigQuery unavailable")
    mgr = self._make_manager(mock_client)

    report = mgr.detect_world_changes(session_id="sess-1")
    assert not report.is_safe_to_approve
    assert report.check_failed is True
    assert "CHECK FAILED" in report.summary()

  def test_create_cross_links_success(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    result = mgr.create_cross_links(["sess-1"])
    assert result is True
    # One table create and one publish job.
    assert mock_client.query.call_count == 2

  def test_create_cross_links_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("fail")
    mgr = self._make_manager(mock_client)

    result = mgr.create_cross_links(["sess-1"])
    assert result is False

  def test_build_context_graph(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    results = mgr.build_context_graph(
        session_ids=["sess-1"],
        use_ai_generate=False,
    )
    assert "biz_nodes_count" in results
    assert "cross_links_created" in results
    assert "property_graph_created" in results

  def test_explain_decision_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("GQL error")
    mgr = self._make_manager(mock_client)

    result = mgr.explain_decision(
        biz_entity="Yahoo Homepage",
    )
    assert result == []

  def test_traverse_causal_chain_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("GQL error")
    mgr = self._make_manager(mock_client)

    result = mgr.traverse_causal_chain(session_id="sess-1")
    assert result == []

  def test_extract_query_uses_prompt_only_extraction(self):
    """Biz-node extraction relies on prompt-shaped JSON output, not on
    AI.GENERATE's ``output_schema`` parameter.

    Background: the current BigQuery AI.GENERATE parser rejects the
    JSON-Schema strings the SDK previously passed via ``output_schema``
    (it now expects a SQL-style column list like ``'foo STRING'``).
    The SDK instead asks the model in-prompt to return a JSON array
    and parses the response with markdown-fence stripping +
    ``JSON_EXTRACT_ARRAY``.
    """
    self._make_manager()
    from bigquery_agent_analytics.context_graph import _EXTRACT_BIZ_NODES_QUERY

    # No output_schema kwarg in the AI.GENERATE call.
    assert "output_schema =>" not in _EXTRACT_BIZ_NODES_QUERY
    # Prompt enumerates the field contract.
    assert "entity_type" in _EXTRACT_BIZ_NODES_QUERY
    assert "entity_value" in _EXTRACT_BIZ_NODES_QUERY
    assert "confidence" in _EXTRACT_BIZ_NODES_QUERY
    # Markdown-fence stripping + JSON_EXTRACT_ARRAY parse pipeline.
    assert "JSON_EXTRACT_ARRAY" in _EXTRACT_BIZ_NODES_QUERY
    assert "REGEXP_REPLACE" in _EXTRACT_BIZ_NODES_QUERY

  def test_property_graph_ddl_has_artifact_uri(self):
    mgr = self._make_manager()
    ddl = mgr.get_property_graph_ddl()
    assert "artifact_uri" in ddl

  def test_property_graph_ddl_evaluated_has_properties(self):
    mgr = self._make_manager()
    ddl = mgr.get_property_graph_ddl()
    assert "link_type" in ddl
    assert "created_at" in ddl

  def test_reconstruct_trace_gql_success(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "parent_span_id": "s1",
            "parent_event_type": "USER_MESSAGE_RECEIVED",
            "parent_agent": "root",
            "parent_timestamp": datetime(
                2025, 6, 1, 12, 0, tzinfo=timezone.utc
            ),
            "session_id": "sess-1",
            "parent_invocation_id": "inv-1",
            "parent_content": {},
            "parent_latency_ms": None,
            "parent_status": "OK",
            "parent_error_message": None,
            "child_span_id": "s2",
            "child_event_type": "LLM_REQUEST",
            "child_agent": "root",
            "child_timestamp": datetime(2025, 6, 1, 12, 1, tzinfo=timezone.utc),
            "child_invocation_id": "inv-1",
            "child_content": {},
            "child_latency_ms": 500,
            "child_status": "OK",
            "child_error_message": None,
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    rows = mgr.reconstruct_trace_gql(session_id="sess-1", span_ids={"s1", "s2"})
    assert len(rows) == 1
    assert rows[0]["parent_span_id"] == "s1"
    assert rows[0]["child_span_id"] == "s2"

  def test_reconstruct_trace_gql_restricts_query_to_resolved_span_ids(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    mgr.reconstruct_trace_gql(session_id="sess-1", span_ids={"child", "parent"})

    query = mock_client.query.call_args.args[0]
    job_config = mock_client.query.call_args.kwargs["job_config"]
    assert "parent.session_id = @session_id" in query
    assert "child.session_id = @session_id" in query
    assert "parent.span_id IN UNNEST(@span_ids)" in query
    assert "child.span_id IN UNNEST(@span_ids)" in query
    assert " OR child.session_id" not in query
    span_ids_param = next(
        param
        for param in job_config.query_parameters
        if param.name == "span_ids"
    )
    assert set(span_ids_param.values) == {"parent", "child"}

  def test_reconstruct_trace_gql_preserves_positional_graph_arguments(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    mgr.reconstruct_trace_gql(
        "sess-1",
        "custom_graph",
        17,
        span_ids={"s1", "s2"},
    )

    query = mock_client.query.call_args.args[0]
    assert "GRAPH `test-project.test_dataset.custom_graph`" in query
    limit_param = next(
        param
        for param in mock_client.query.call_args.kwargs[
            "job_config"
        ].query_parameters
        if param.name == "result_limit"
    )
    assert limit_param.value == 17

  def test_reconstruct_trace_gql_session_only_resolves_safe_population(self):
    from bigquery_agent_analytics.client import Client
    from bigquery_agent_analytics.trace import Span
    from bigquery_agent_analytics.trace import Trace

    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)
    resolved = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=[
            Span(
                event_type="USER_MESSAGE_RECEIVED",
                agent="root",
                timestamp=datetime.now(timezone.utc),
                span_id="s1",
            )
        ],
    )

    with patch.object(
        Client, "get_session_trace", return_value=resolved
    ) as get:
      assert mgr.reconstruct_trace_gql(session_id="sess-1") == []

    get.assert_called_once_with("sess-1")
    span_ids_param = next(
        param
        for param in mock_client.query.call_args.kwargs[
            "job_config"
        ].query_parameters
        if param.name == "span_ids"
    )
    assert span_ids_param.values == ["s1"]

  def test_reconstruct_trace_gql_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("GQL error")
    mgr = self._make_manager(mock_client)

    result = mgr.reconstruct_trace_gql(
        session_id="sess-1", span_ids={"s1", "s2"}
    )
    assert result == []

  def test_biz_node_has_evaluated_at_and_artifact_uri(self):
    node = BizNode(
        span_id="s1",
        session_id="sess-1",
        node_type="Product",
        node_value="Yahoo Homepage",
        evaluated_at=datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
        artifact_uri="gs://bucket/path/file.json",
    )
    assert node.evaluated_at is not None
    assert node.artifact_uri == "gs://bucket/path/file.json"

  def test_detect_world_changes_passes_evaluated_at(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    eval_time = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
    mock_job.result.return_value = [
        {
            "span_id": "s1",
            "node_type": "Product",
            "node_value": "Test",
            "confidence": 1.0,
            "evaluated_at": eval_time,
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    received_timestamps = []

    def check_fn(node):
      received_timestamps.append(node.evaluated_at)
      return {"available": True, "current_value": node.node_value}

    mgr.detect_world_changes(
        session_id="sess-1",
        current_state_fn=check_fn,
    )
    assert len(received_timestamps) == 1
    assert received_timestamps[0] == eval_time

  def test_get_biz_nodes_returns_artifact_uri(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "biz_node_id": "s1:Product:Yahoo",
            "span_id": "s1",
            "session_id": "sess-1",
            "node_type": "Product",
            "node_value": "Yahoo",
            "confidence": 0.95,
            "artifact_uri": "gs://bucket/output.json",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    nodes = mgr.get_biz_nodes_for_session("sess-1")
    assert len(nodes) == 1
    assert nodes[0].artifact_uri == "gs://bucket/output.json"

  def test_read_biz_nodes_returns_artifact_uri(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s1",
            "session_id": "sess-1",
            "node_type": "Product",
            "node_value": "Yahoo",
            "confidence": 0.95,
            "artifact_uri": "gs://bucket/file.pdf",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    nodes = mgr._read_biz_nodes(["sess-1"])
    assert len(nodes) == 1
    assert nodes[0].artifact_uri == "gs://bucket/file.pdf"

  def test_cross_link_id_uses_biz_node_id(self):
    from bigquery_agent_analytics.context_graph import _INSERT_CROSS_LINKS_QUERY

    assert "b.biz_node_id AS link_id" in _INSERT_CROSS_LINKS_QUERY

  def test_merge_deletes_stale_biz_nodes(self):
    from bigquery_agent_analytics.context_graph import _EXTRACT_BIZ_NODES_QUERY

    assert "WHEN NOT MATCHED BY SOURCE" in _EXTRACT_BIZ_NODES_QUERY
    assert "DELETE" in _EXTRACT_BIZ_NODES_QUERY

  def test_store_biz_nodes_persists_artifact_uri(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_load_job = MagicMock(output_rows=1)
    mock_client.load_table_from_json.return_value = mock_load_job
    mgr = self._make_manager(mock_client)

    nodes = [
        BizNode(
            span_id="s1",
            session_id="sess-1",
            node_type="Product",
            node_value="Homepage",
            artifact_uri="gs://bucket/artifact.json",
        ),
    ]
    result = mgr.store_biz_nodes(nodes)
    assert result is True
    call_args = mock_client.load_table_from_json.call_args
    loaded_rows = call_args[0][0]
    assert loaded_rows[0]["artifact_uri"] == "gs://bucket/artifact.json"

  def test_create_cross_links_fails_on_real_delete_error(self):
    mock_client = MagicMock()
    # The table create succeeds and the publish fails.
    mock_job_ok = MagicMock()
    mock_job_ok.result.return_value = None
    call_count = {"n": 0}

    def side_effect(*args, **kwargs):
      call_count["n"] += 1
      if call_count["n"] == 2:
        raise Exception("Permission denied")
      return mock_job_ok

    mock_client.query.side_effect = side_effect
    mgr = self._make_manager(mock_client)

    result = mgr.create_cross_links(["sess-1"])
    assert result is False

  def test_create_cross_links_fails_on_not_found_delete(self):
    mock_client = MagicMock()
    mock_job_ok = MagicMock()
    mock_job_ok.result.return_value = None
    call_count = {"n": 0}

    def side_effect(*args, **kwargs):
      call_count["n"] += 1
      if call_count["n"] == 2:
        raise Exception("Table not found: cross_links")
      return mock_job_ok

    mock_client.query.side_effect = side_effect
    mgr = self._make_manager(mock_client)

    result = mgr.create_cross_links(["sess-1"])
    assert result is False


# ------------------------------------------------------------------ #
# Decision Semantics Data Model Tests                                  #
# ------------------------------------------------------------------ #


class TestDecisionPoint:
  """Tests for DecisionPoint dataclass."""

  def test_creation(self):
    dp = DecisionPoint(
        decision_id="dp-1",
        session_id="sess-1",
        span_id="span-5",
        decision_type="audience_selection",
        description="Select target audience for Nike campaign",
    )
    assert dp.decision_id == "dp-1"
    assert dp.decision_type == "audience_selection"
    assert dp.description == "Select target audience for Nike campaign"
    assert dp.metadata == {}

  def test_defaults(self):
    dp = DecisionPoint(
        decision_id="dp-1",
        session_id="sess-1",
        span_id="span-1",
        decision_type="placement",
    )
    assert dp.description == ""
    assert dp.timestamp is None
    assert dp.metadata == {}


class TestCandidate:
  """Tests for Candidate dataclass."""

  def test_selected_candidate(self):
    c = Candidate(
        candidate_id="c-1",
        decision_id="dp-1",
        session_id="sess-1",
        name="Athletes 18-35",
        score=0.91,
        status="SELECTED",
    )
    assert c.name == "Athletes 18-35"
    assert c.score == 0.91
    assert c.status == "SELECTED"
    assert c.rejection_rationale is None

  def test_dropped_candidate(self):
    c = Candidate(
        candidate_id="c-2",
        decision_id="dp-1",
        session_id="sess-1",
        name="Fitness Enthusiasts",
        score=0.78,
        status="DROPPED",
        rejection_rationale="Budget constraint: $50K insufficient for reach",
    )
    assert c.status == "DROPPED"
    assert "Budget constraint" in c.rejection_rationale

  def test_defaults(self):
    c = Candidate(
        candidate_id="c-1",
        decision_id="dp-1",
        session_id="sess-1",
        name="Test",
    )
    assert c.score == 0.0
    assert c.status == "SELECTED"
    assert c.rejection_rationale is None
    assert c.properties == {}


# ------------------------------------------------------------------ #
# Decision Semantics Manager Tests                                     #
# ------------------------------------------------------------------ #


class TestDecisionSemantics:
  """Tests for Decision Semantics extension methods."""

  def _make_manager(self, mock_client=None):
    return ContextGraphManager(
        project_id="test-project",
        dataset_id="test_dataset",
        table_id="agent_events",
        client=mock_client or MagicMock(),
    )

  def test_config_has_decision_tables(self):
    config = ContextGraphConfig()
    assert config.decision_points_table == "decision_points"
    assert config.candidates_table == "candidates"
    assert config.made_decision_edges_table == "made_decision_edges"
    assert config.candidate_edges_table == "candidate_edges"

  def test_config_custom_decision_tables(self):
    config = ContextGraphConfig(
        decision_points_table="my_decisions",
        candidates_table="my_candidates",
        made_decision_edges_table="my_md_edges",
        candidate_edges_table="my_cand_edges",
    )
    assert config.decision_points_table == "my_decisions"
    assert config.candidates_table == "my_candidates"
    assert config.made_decision_edges_table == "my_md_edges"
    assert config.candidate_edges_table == "my_cand_edges"

  def test_store_decision_points_empty(self):
    client = MagicMock()
    mgr = self._make_manager(client)
    client.reset_mock()
    assert mgr.store_decision_points([], []) is True
    assert client.mock_calls == []

  def test_store_decision_points_success(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_client.load_table_from_json.side_effect = [
        MagicMock(output_rows=1),
        MagicMock(output_rows=2),
    ]
    mgr = self._make_manager(mock_client)

    dps = [
        DecisionPoint(
            decision_id="dp-1",
            session_id="sess-1",
            span_id="s5",
            decision_type="audience_selection",
            description="Select audience",
        ),
    ]
    candidates = [
        Candidate(
            candidate_id="c-1",
            decision_id="dp-1",
            session_id="sess-1",
            name="Athletes 18-35",
            score=0.91,
            status="SELECTED",
        ),
        Candidate(
            candidate_id="c-2",
            decision_id="dp-1",
            session_id="sess-1",
            name="Fitness Enthusiasts",
            score=0.78,
            status="DROPPED",
            rejection_rationale="Budget constraint",
        ),
    ]
    result = mgr.store_decision_points(dps, candidates)
    assert result is True
    # Two load jobs (one for decision_points, one for candidates).
    assert mock_client.load_table_from_json.call_count == 2
    # Streaming insert path must not be used.
    mock_client.insert_rows_json.assert_not_called()

  def test_store_decision_points_dedupes_by_id_and_uses_load_job(self):
    """The DecisionPoint and CandidateNode KEYs in the property
    graph are decision_id and candidate_id; the backing tables must
    have at most one row per id. ``store_decision_points`` dedupes
    (last-wins) before insert AND writes via load jobs, not via the
    streaming-insert API.

    Deduping handles overlapping extraction results within the batch.
    Loading to staging makes the rows available to the publish
    transaction immediately.
    """
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_client.load_table_from_json.side_effect = [
        MagicMock(output_rows=2),
        MagicMock(output_rows=1),
    ]
    mgr = self._make_manager(mock_client)

    dps = [
        DecisionPoint(
            decision_id="dp-1",
            session_id="sess-1",
            span_id="s5",
            decision_type="audience_selection",
            description="first",
        ),
        DecisionPoint(
            decision_id="dp-1",  # duplicate id — last wins
            session_id="sess-1",
            span_id="s5",
            decision_type="audience_selection",
            description="second",
        ),
        DecisionPoint(
            decision_id="dp-2",
            session_id="sess-1",
            span_id="s6",
            decision_type="budget_allocation",
        ),
    ]
    candidates = [
        Candidate(
            candidate_id="c-1",
            decision_id="dp-1",
            session_id="sess-1",
            name="A",
            score=0.5,
            status="SELECTED",
        ),
        Candidate(
            candidate_id="c-1",  # duplicate id — last wins
            decision_id="dp-1",
            session_id="sess-1",
            name="A",
            score=0.95,
            status="SELECTED",
        ),
    ]
    assert mgr.store_decision_points(dps, candidates) is True
    # No streaming insert path.
    mock_client.insert_rows_json.assert_not_called()
    # Two load-job calls: first DPs, second candidates.
    dp_args, _ = mock_client.load_table_from_json.call_args_list[0]
    cand_args, _ = mock_client.load_table_from_json.call_args_list[1]
    dp_rows = dp_args[0]
    cand_rows = cand_args[0]
    dp_ids = [r["decision_id"] for r in dp_rows]
    cand_ids = [r["candidate_id"] for r in cand_rows]
    assert len(dp_ids) == len(
        set(dp_ids)
    ), f"load_table_from_json received duplicate decision_id keys: {dp_ids}"
    assert len(cand_ids) == len(
        set(cand_ids)
    ), f"load_table_from_json received duplicate candidate_id keys: {cand_ids}"
    dp_dup = next(r for r in dp_rows if r["decision_id"] == "dp-1")
    cand_dup = next(r for r in cand_rows if r["candidate_id"] == "c-1")
    assert dp_dup["description"] == "second"
    assert cand_dup["score"] == 0.95

  def test_store_decision_points_first_stage_failure_preserves_targets(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_client.query.return_value = mock_query_job
    mock_client.load_table_from_json.side_effect = Exception("load failed")
    mgr = self._make_manager(mock_client)

    dps = [
        DecisionPoint(
            decision_id="dp-1",
            session_id="sess-1",
            span_id="s5",
            decision_type="test",
        ),
    ]
    result = mgr.store_decision_points(dps, [])
    assert result is False
    _assert_no_publish(mock_client)
    _assert_staging_dropped(mock_client)

  def test_store_decision_points_table_create_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("Permission denied")
    mock_client.load_table_from_json.return_value = _load_job_with_count(1)
    mgr = self._make_manager(mock_client)

    dps = [
        DecisionPoint(
            decision_id="dp-1",
            session_id="sess-1",
            span_id="s5",
            decision_type="test",
        ),
    ]
    result = mgr.store_decision_points(dps, [])
    assert result is False
    mock_client.load_table_from_json.assert_called_once()
    mock_client.query.assert_called_once()
    _assert_staging_dropped(mock_client)

  def test_create_decision_edges_success(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    result = mgr.create_decision_edges(["sess-1"])
    assert result is True
    # Four table creates and one publish job.
    assert mock_client.query.call_count == 5

  def test_create_decision_edges_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BQ error")
    mgr = self._make_manager(mock_client)

    result = mgr.create_decision_edges(["sess-1"])
    assert result is False

  def test_get_decision_property_graph_ddl(self):
    mgr = self._make_manager()
    ddl = mgr.get_decision_property_graph_ddl()
    assert "CREATE OR REPLACE PROPERTY GRAPH" in ddl
    assert "DecisionPoint" in ddl
    assert "CandidateNode" in ddl
    assert "MadeDecision" in ddl
    assert "CandidateEdge" in ddl
    assert "decision_type" in ddl
    assert "rejection_rationale" in ddl
    assert "test-project" in ddl
    assert "test_dataset" in ddl

  def test_get_decision_property_graph_ddl_custom_name(self):
    mgr = self._make_manager()
    ddl = mgr.get_decision_property_graph_ddl(graph_name="my_graph")
    assert "my_graph" in ddl

  def test_get_eu_audit_gql(self):
    mgr = self._make_manager()
    gql = mgr.get_eu_audit_gql()
    assert "GRAPH" in gql
    assert "MATCH" in gql
    assert "DecisionPoint" in gql
    assert "CandidateNode" in gql
    assert "MadeDecision" in gql
    assert "CandidateEdge" in gql
    assert "candidate_score" in gql
    assert "rejection_rationale" in gql

  def test_get_eu_audit_gql_with_decision_type(self):
    mgr = self._make_manager()
    gql = mgr.get_eu_audit_gql(decision_type="audience_selection")
    assert "@decision_type" in gql

  def test_get_dropped_candidates_gql(self):
    mgr = self._make_manager()
    gql = mgr.get_dropped_candidates_gql()
    assert "GRAPH" in gql
    assert "DROPPED_CANDIDATE" in gql
    assert "CandidateEdge" in gql
    assert "rejection_rationale" in gql
    assert "DecisionPoint" in gql

  def test_get_decision_points_for_session(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "span_id": "s5",
            "decision_type": "audience_selection",
            "description": "Select audience",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps = mgr.get_decision_points_for_session("sess-1")
    assert len(dps) == 1
    assert dps[0].decision_id == "dp-1"
    assert dps[0].decision_type == "audience_selection"

  def test_get_decision_points_for_session_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BQ error")
    mgr = self._make_manager(mock_client)

    dps = mgr.get_decision_points_for_session("sess-1")
    assert dps == []

  def test_get_candidates_for_decision(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes 18-35",
            "score": 0.91,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
        {
            "candidate_id": "c-2",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Fitness Enthusiasts",
            "score": 0.78,
            "status": "DROPPED",
            "rejection_rationale": "Budget constraint",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    candidates = mgr.get_candidates_for_decision("dp-1")
    assert len(candidates) == 2
    assert candidates[0].name == "Athletes 18-35"
    assert candidates[0].status == "SELECTED"
    assert candidates[1].status == "DROPPED"
    assert candidates[1].rejection_rationale == "Budget constraint"

  def test_get_candidates_for_decision_null_score(self):
    """A null score (a nullable FLOAT64 column) doesn't lose every row."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes 18-35",
            "score": None,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
        {
            "candidate_id": "c-2",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Fitness Enthusiasts",
            "score": 0.78,
            "status": "DROPPED",
            "rejection_rationale": "Budget constraint",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    candidates = mgr.get_candidates_for_decision("dp-1")
    assert [(c.candidate_id, c.score) for c in candidates] == [
        ("c-1", 0.0),
        ("c-2", 0.78),
    ]

  def test_get_candidates_for_decision_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BQ error")
    mgr = self._make_manager(mock_client)

    candidates = mgr.get_candidates_for_decision("dp-1")
    assert candidates == []

  def test_export_audit_trail(self):
    mock_client = MagicMock()
    mock_job_dp = MagicMock()
    mock_job_dp.result.return_value = [
        {
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "span_id": "s5",
            "decision_type": "audience_selection",
            "description": "Select audience",
        },
    ]
    mock_job_cand = MagicMock()
    mock_job_cand.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes 18-35",
            "score": 0.91,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
        {
            "candidate_id": "c-2",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Fitness Enthusiasts",
            "score": 0.78,
            "status": "DROPPED",
            "rejection_rationale": "Budget constraint",
        },
    ]
    # First query returns DPs, second returns candidates
    mock_client.query.side_effect = [mock_job_dp, mock_job_cand]
    mgr = self._make_manager(mock_client)

    trail = mgr.export_audit_trail("sess-1")
    assert len(trail) == 1
    assert trail[0]["decision_type"] == "audience_selection"
    assert len(trail[0]["candidates"]) == 2
    assert trail[0]["candidates"][0]["name"] == "Athletes 18-35"
    assert trail[0]["candidates"][1]["rejection_rationale"] == (
        "Budget constraint"
    )

  def test_export_audit_trail_exclude_dropped(self):
    mock_client = MagicMock()
    mock_job_dp = MagicMock()
    mock_job_dp.result.return_value = [
        {
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "span_id": "s5",
            "decision_type": "audience_selection",
            "description": "Select audience",
        },
    ]
    mock_job_cand = MagicMock()
    mock_job_cand.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes 18-35",
            "score": 0.91,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
        {
            "candidate_id": "c-2",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Fitness Enthusiasts",
            "score": 0.78,
            "status": "DROPPED",
            "rejection_rationale": "Budget constraint",
        },
    ]
    mock_client.query.side_effect = [mock_job_dp, mock_job_cand]
    mgr = self._make_manager(mock_client)

    trail = mgr.export_audit_trail("sess-1", include_dropped=False)
    assert len(trail) == 1
    assert len(trail[0]["candidates"]) == 1
    assert trail[0]["candidates"][0]["status"] == "SELECTED"

  def test_decision_extraction_uses_typed_ai_generate_output(self):
    """Decision extraction uses SQL-style AI.GENERATE output_schema.

    BigQuery rejects the old JSON-Schema string shape, but current
    AI.GENERATE accepts SQL-style output_schema declarations. The
    decision extractor uses that typed output for the high-variance
    nested decision/candidate shape, then converts ``.decisions`` to
    JSON so the Python parser keeps the same row contract.
    """
    from bigquery_agent_analytics.context_graph import _EXTRACT_DECISION_POINTS_AI_QUERY

    assert "output_schema =>" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert "decisions ARRAY<STRUCT<" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert "candidates ARRAY<STRUCT<" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert "TO_JSON_STRING(" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert "TO_JSON_STRING(gen.decisions) AS decisions_json" in (
        _EXTRACT_DECISION_POINTS_AI_QUERY
    )
    # A failed row comes back with `status` set and empty `decisions`.
    assert "gen.status AS status" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert "model_params => JSON" in _EXTRACT_DECISION_POINTS_AI_QUERY
    assert '"temperature": 0.0' in _EXTRACT_DECISION_POINTS_AI_QUERY
    for field in (
        "decision_type",
        "description",
        "candidates",
        "name",
        "score",
        "status",
        "rejection_rationale",
    ):
      assert (
          field in _EXTRACT_DECISION_POINTS_AI_QUERY
      ), f"prompt must enumerate {field!r}"

  def test_decision_property_graph_ddl_includes_base_pillars(self):
    """Decision DDL still includes TechNode, BizNode, Caused, Evaluated."""
    mgr = self._make_manager()
    ddl = mgr.get_decision_property_graph_ddl()
    assert "TechNode" in ddl
    assert "BizNode" in ddl
    assert "Caused" in ddl
    assert "Evaluated" in ddl

  def test_extract_decision_points_empty_rows(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(["sess-1"])
    assert dps == []
    assert cands == []
    assert dps.extraction_failed is False

  def test_extract_decision_points_client_path_returns_stubs(self):
    """use_ai_generate=False returns raw_payload stubs, no candidates."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s5",
            "session_id": "sess-1",
            "event_type": "LLM_RESPONSE",
            "payload_text": "Selected Athletes 18-35 audience",
        },
        {
            "span_id": "s8",
            "session_id": "sess-1",
            "event_type": "TOOL_COMPLETED",
            "payload_text": "Placement decision made",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(
        ["sess-1"],
        use_ai_generate=False,
    )
    assert len(dps) == 2
    assert dps[0].span_id == "s5"
    assert dps[0].session_id == "sess-1"
    assert dps[0].decision_type == "raw_payload"
    assert dps[1].span_id == "s8"
    assert cands == []

  def test_extract_decision_points_ai_generate_parses_json(self):
    """AI.GENERATE path parses JSON into DecisionPoints + Candidates."""
    import json

    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s5",
            "session_id": "sess-1",
            "decisions_json": json.dumps(
                [
                    {
                        "decision_type": "audience_selection",
                        "description": "Select target audience",
                        "candidates": [
                            {
                                "name": "Athletes 18-35",
                                "score": 0.91,
                                "status": "SELECTED",
                                "rejection_rationale": None,
                            },
                            {
                                "name": "Fitness Enthusiasts",
                                "score": 0.78,
                                "status": "DROPPED",
                                "rejection_rationale": "Lower engagement",
                            },
                        ],
                    },
                ]
            ),
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(
        ["sess-1"],
        use_ai_generate=True,
    )
    assert len(dps) == 1
    assert dps[0].decision_type == "audience_selection"
    assert dps[0].description == "Select target audience"
    assert dps[0].span_id == "s5"
    assert dps[0].session_id == "sess-1"

    assert len(cands) == 2
    assert cands[0].name == "Athletes 18-35"
    assert cands[0].score == 0.91
    assert cands[0].status == "SELECTED"
    assert cands[0].rejection_rationale is None
    assert cands[1].name == "Fitness Enthusiasts"
    assert cands[1].status == "DROPPED"
    assert cands[1].rejection_rationale == "Lower engagement"

  def test_extract_decision_points_ai_generate_bad_json(self):
    """AI.GENERATE path skips rows with unparseable JSON."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s5",
            "session_id": "sess-1",
            "decisions_json": "not valid json {{{",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(
        ["sess-1"],
        use_ai_generate=True,
    )
    assert dps == []
    assert cands == []

  def test_extract_decision_points_ai_generate_empty_json(self):
    """AI.GENERATE path skips rows with empty decisions_json."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "span_id": "s5",
            "session_id": "sess-1",
            "decisions_json": "",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(
        ["sess-1"],
        use_ai_generate=True,
    )
    assert dps == []
    assert cands == []

  @staticmethod
  def _ai_generate_rows(*decisions_json):
    """One AI.GENERATE result row per decisions_json, spans s1, s2, ..."""
    return [
        {
            "span_id": f"s{i}",
            "session_id": "sess-1",
            "decisions_json": raw,
        }
        for i, raw in enumerate(decisions_json, start=1)
    ]

  @pytest.mark.parametrize(
      "decisions_json, s2_decision_ids, s2_candidate_ids, s2_failed",
      [
          # AI.GENERATE failed for the row: the typed `decisions` is NULL.
          ("null", [], [], True),
          ("", [], [], True),
          (None, [], [], True),
          # Not a list of decision objects.
          ("1", [], [], True),
          ("true", [], [], True),
          ('"text"', [], [], True),
          # A list that holds no decision is still a reply.
          ("[]", [], [], False),
          ("[null]", [], [], False),
          ("[1]", [], [], False),
          # One decision object on its own is read as a list of one.
          ('{"candidates": [{"name": "B"}]}', ["s2:0"], ["s2:0:c:0"], False),
          # A bad decision doesn't stop the ones after it, which keep their
          # position in the id.
          (
              '[null, {"candidates": [{"name": "B"}]}]',
              ["s2:1"],
              ["s2:1:c:0"],
              False,
          ),
          (
              '[1, {"candidates": [{"name": "B"}]}]',
              ["s2:1"],
              ["s2:1:c:0"],
              False,
          ),
          # A decision with no readable candidates list keeps the decision.
          ('[{"candidates": null}]', ["s2:0"], [], False),
          ('[{"candidates": 1}]', ["s2:0"], [], False),
          ('[{"candidates": "ab"}]', ["s2:0"], [], False),
          ('[{"candidates": {"name": "B"}}]', ["s2:0"], [], False),
          # A bad candidate doesn't stop the ones after it either.
          ('[{"candidates": [null]}]', ["s2:0"], [], False),
          ('[{"candidates": [1]}]', ["s2:0"], [], False),
          (
              '[{"candidates": [null, {"name": "B"}]}]',
              ["s2:0"],
              ["s2:0:c:1"],
              False,
          ),
          (
              '[{"candidates": [1, {"name": "B"}]}]',
              ["s2:0"],
              ["s2:0:c:1"],
              False,
          ),
          # Text json.loads can't parse.
          ("not valid json {{{", [], [], True),
          pytest.param(
              '[{"candidates": [{"score": 1%s}]}]' % ("0" * 5000),
              [],
              [],
              True,
              id="int_over_digit_limit",
          ),
          # Python 3.14's parser goes far deeper than the recursion limit
          # before it raises, so this needs more than a few thousand levels.
          pytest.param(
              "[" * 1_000_000 + "]" * 1_000_000,
              [],
              [],
              True,
              id="deep_nesting",
          ),
      ],
  )
  def test_extract_decision_points_ai_generate_skips_bad_values(
      self, decisions_json, s2_decision_ids, s2_candidate_ids, s2_failed
  ):
    """A bad value in one row's output doesn't fail the other rows."""
    import json

    good = json.dumps(
        [
            {
                "decision_type": "audience_selection",
                "description": "Select target audience",
                "candidates": [
                    {
                        "name": "Athletes 18-35",
                        "score": 0.91,
                        "status": "SELECTED",
                        "rejection_rationale": None,
                    }
                ],
            }
        ]
    )
    mock_client = MagicMock()
    mock_job = MagicMock()
    # The good row comes after the bad one too, so skipping the bad row
    # can't stop the loop.
    mock_job.result.return_value = self._ai_generate_rows(
        good, decisions_json, good.replace("Athletes", "Runners")
    )
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr._extract_decisions_via_ai_generate(["sess-1"])

    assert dps.failed_spans == ([("sess-1", "s2")] if s2_failed else [])
    assert (dps, cands) == mgr.extract_decision_points(
        ["sess-1"], use_ai_generate=True
    )
    prefix = "sess-1:dp:"
    assert [dp.decision_id for dp in dps] == [
        prefix + "s1:0",
        *(prefix + i for i in s2_decision_ids),
        prefix + "s3:0",
    ]
    assert [c.candidate_id for c in cands] == [
        prefix + "s1:0:c:0",
        *(prefix + i for i in s2_candidate_ids),
        prefix + "s3:0:c:0",
    ]
    assert cands[0].name == "Athletes 18-35"
    assert cands[-1].name == "Runners 18-35"

  def test_extract_decision_points_ai_generate_bad_fields(self):
    """A null or wrong-typed field gets the same default as a missing one."""
    candidates = [
        # (score, status, name, rejection_rationale) as the model gave them.
        ("null", "null", "null", "null"),
        ('"high"', "123", "5", "5"),
        ("[]", '"dropped"', '"A"', '"Lower engagement"'),
        # Not finite, so the NDJSON load of the candidates can't take it.
        ('"NaN"', "true", '"B"', "null"),
        ('"Infinity"', "[]", '"C"', "null"),
        ("NaN", '"selected"', '"D"', "null"),
        ("1e400", "null", '"E"', "null"),
        ("-1e400", "null", '"F"', "null"),
        # float() of an int this big raises OverflowError.
        ("1" + "0" * 400, "null", '"G"', "null"),
        # A bool is not a score.
        ("true", "null", '"H"', "null"),
        # Readable scores are kept.
        ("0.7", "null", '"I"', "null"),
        ('"0.5"', "null", '"J"', "null"),
        ("1", "null", '"K"', "null"),
    ]
    decisions_json = (
        '[{"decision_type": null, "description": 7, "candidates": [%s]},'
        ' {"decision_type": 9, "description": null},'
        ' {"decision_type": "budget", "description": "Split budget"}]'
        % ", ".join(
            '{"score": %s, "status": %s, "name": %s,'
            ' "rejection_rationale": %s}' % c
            for c in candidates
        )
    )
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = self._ai_generate_rows(decisions_json)
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(["sess-1"], use_ai_generate=True)

    assert [(dp.decision_type, dp.description) for dp in dps] == [
        ("unknown", ""),
        ("unknown", ""),
        ("budget", "Split budget"),
    ]
    assert [
        (c.name, c.score, c.status, c.rejection_rationale) for c in cands
    ] == [
        ("", 0.0, "SELECTED", None),
        ("", 0.0, "SELECTED", None),
        ("A", 0.0, "DROPPED", "Lower engagement"),
        ("B", 0.0, "SELECTED", None),
        ("C", 0.0, "SELECTED", None),
        ("D", 0.0, "SELECTED", None),
        ("E", 0.0, "SELECTED", None),
        ("F", 0.0, "SELECTED", None),
        ("G", 0.0, "SELECTED", None),
        ("H", 0.0, "SELECTED", None),
        ("I", 0.7, "SELECTED", None),
        ("J", 0.5, "SELECTED", None),
        ("K", 1.0, "SELECTED", None),
    ]

  @pytest.mark.parametrize(
      "second_reply, kept",
      [
          # The generation failed, so span A's earlier records stay.
          ("null", True),
          ("", True),
          ("not valid json {{{", True),
          # A per-row AI.GENERATE failure: `status` is set and the typed
          # `decisions` array comes back empty.
          (
              {
                  "decisions_json": "[]",
                  "status": "RESOURCE_EXHAUSTED: quota exceeded",
              },
              True,
          ),
          # A reply with no decisions replaces them.
          ("[]", False),
          ({"decisions_json": "[]", "status": ""}, False),
          ({"decisions_json": "[]", "status": None}, False),
          ({"decisions_json": "[]", "status": "  "}, False),
      ],
  )
  def test_rebuild_keeps_decisions_of_a_span_that_failed(
      self, second_reply, kept, caplog
  ):
    """A failed AI.GENERATE row doesn't delete that span's stored rows."""

    def reply(name, status="SELECTED"):
      return json.dumps(
          [
              {
                  "decision_type": "audience",
                  "description": name,
                  "candidates": [
                      {"name": name, "score": 0.9, "status": status}
                  ],
              }
          ]
      )

    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)

    fake.replies = {"sA": reply("A"), "sB": reply("B")}
    first = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert first["decision_spans_failed"] == []
    a_rows = {
        "decision_points": ["sess-1:dp:sA:0"],
        "candidates": ["sess-1:dp:sA:0:c:0"],
        "made_decision_edges": ["sA:MADE_DECISION:sess-1:dp:sA:0"],
        "candidate_edges": ["sess-1:dp:sA:0:SELECTED:sess-1:dp:sA:0:c:0"],
    }
    ids = {
        "decision_points": "decision_id",
        "candidates": "candidate_id",
        "made_decision_edges": "edge_id",
        "candidate_edges": "edge_id",
    }
    for table, rows in a_rows.items():
      assert set(rows) <= set(fake.rows(table, ids[table]))

    # Span B's decision is replaced by a new one in both cases.
    fake.replies = {"sA": second_reply, "sB": reply("B2", "DROPPED")}
    with caplog.at_level(logging.WARNING):
      second = mgr.build_context_graph(["sess-1"], include_decisions=True)

    assert second["decision_points_stored"] is True
    assert second["decision_edges_created"] is True
    assert second["decision_spans_failed"] == (
        [("sess-1", "sA")] if kept else []
    )
    assert ("failed for 1 of 2 rows" in caplog.text) is kept
    for table, rows in a_rows.items():
      b_rows = [r.replace("sA", "sB") for r in rows]
      if table == "candidate_edges":
        b_rows = [r.replace("SELECTED", "DROPPED") for r in b_rows]
      assert fake.rows(table, ids[table]) == sorted(
          (rows if kept else []) + b_rows
      )
    assert fake.rows("decision_points", "description") == sorted(
        (["A"] if kept else []) + ["B2"]
    )

  def test_store_decision_points_keeps_the_edges_of_kept_spans(self):
    """Called on its own, the store keeps a kept span's edges too."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    points = [
        DecisionPoint("dp-a", "sess-1", "sA", "test"),
        DecisionPoint("dp-b", "sess-1", "sB", "test"),
        DecisionPoint("dp-c", "sess-2", "sA", "test"),
    ]
    candidates = [
        Candidate("c-a", "dp-a", "sess-1", "A"),
        Candidate("c-b", "dp-b", "sess-1", "B"),
        Candidate("c-c", "dp-c", "sess-2", "C"),
    ]
    assert mgr.store_decision_points(points, candidates)
    assert mgr.create_decision_edges(["sess-1", "sess-2"])

    # Span sA failed in sess-1 only; the same span id in sess-2 is replaced.
    assert mgr.store_decision_points(
        [
            DecisionPoint("dp-b2", "sess-1", "sB", "test"),
            DecisionPoint("dp-c2", "sess-2", "sA", "test"),
        ],
        [],
        keep_spans=[("sess-1", "sA")],
    )

    assert fake.rows("decision_points", "decision_id") == [
        "dp-a",
        "dp-b2",
        "dp-c2",
    ]
    assert fake.rows("candidates", "candidate_id") == ["c-a"]
    assert fake.rows("made_decision_edges", "decision_id") == ["dp-a"]
    assert fake.rows("candidate_edges", "candidate_id") == ["c-a"]

  @staticmethod
  def _one_decision(name, status="SELECTED"):
    return json.dumps(
        [
            {
                "decision_type": "audience",
                "description": name,
                "candidates": [{"name": name, "score": 0.9, "status": status}],
            }
        ]
    )

  _ID_COLUMNS = {
      "decision_points": "decision_id",
      "candidates": "candidate_id",
      "made_decision_edges": "edge_id",
      "candidate_edges": "edge_id",
  }

  def _snapshot(self, fake):
    return {
        table: fake.rows(table, column)
        for table, column in self._ID_COLUMNS.items()
    }

  @pytest.mark.parametrize("failure_first", [False, True])
  def test_rebuild_keeps_a_span_whose_other_row_failed(self, failure_first):
    """One failed row of a span keeps the span whole, without duplicates.

    Several events can share a span id. If one of them fails while another
    succeeds, the span's stored rows are kept and the new partial result is
    dropped, so the same ids aren't stored twice.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {
        "sA": self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    mgr.build_context_graph(["sess-1"], include_decisions=True)
    before = self._snapshot(fake)

    a_rows = [
        ("sA", "null"),
        ("sA", {"decisions_json": "[]", "status": "DEADLINE_EXCEEDED"}),
    ]
    if not failure_first:
      a_rows.reverse()
    a_rows.insert(
        0 if not failure_first else 2, ("sA", self._one_decision("A2"))
    )
    fake.replies = [*a_rows, ("sB", self._one_decision("B2"))]

    dps, cands = mgr.extract_decision_points(["sess-1"])
    assert dps.failed_spans == [("sess-1", "sA")]
    assert [dp.decision_id for dp in dps] == ["sess-1:dp:sB:0"]
    assert [c.candidate_id for c in cands] == ["sess-1:dp:sB:0:c:0"]

    result = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert result["decision_spans_failed"] == [("sess-1", "sA")]
    assert self._snapshot(fake) == before
    assert fake.rows("decision_points", "description") == ["A", "B2"]
    assert fake.rows("candidates", "name") == ["A", "B2"]

  def test_store_decision_points_leaves_out_rows_of_kept_spans(self):
    """A caller passing rows for a kept span can't duplicate its ids."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    assert mgr.store_decision_points(
        [
            DecisionPoint("dp-a", "sess-1", "sA", "test", "old"),
            DecisionPoint("dp-b", "sess-1", "sB", "test", "old"),
        ],
        [
            Candidate("c-a", "dp-a", "sess-1", "A"),
            Candidate("c-b", "dp-b", "sess-1", "B"),
        ],
    )
    assert mgr.create_decision_edges(["sess-1"])
    before = self._snapshot(fake)

    assert mgr.store_decision_points(
        [
            DecisionPoint("dp-a", "sess-1", "sA", "test", "new"),
            DecisionPoint("dp-a2", "sess-1", "sA", "test", "new"),
            DecisionPoint("dp-b", "sess-1", "sB", "test", "new"),
        ],
        [
            Candidate("c-a", "dp-a", "sess-1", "A"),
            Candidate("c-a2", "dp-a2", "sess-1", "A2"),
            Candidate("c-b", "dp-b", "sess-1", "B"),
        ],
        keep_spans=[("sess-1", "sA")],
    )
    assert mgr.create_decision_edges(["sess-1"])

    assert self._snapshot(fake) == before
    assert sorted(
        fake.db.execute(
            "SELECT decision_id, description FROM decision_points"
        ).fetchall()
    ) == [("dp-a", "old"), ("dp-b", "new")]

  def test_rebuild_keeps_a_failed_span_with_no_span_id(self):
    """A failed row whose span_id is NULL keeps that span's rows too."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {
        None: self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    mgr.build_context_graph(["sess-1"], include_decisions=True)
    before = self._snapshot(fake)
    null_span = {
        table: [r for r in rows if "dp:None:" in r]
        for table, rows in before.items()
    }
    assert null_span["decision_points"] == ["sess-1:dp:None:0"]
    assert null_span["candidates"] == ["sess-1:dp:None:0:c:0"]

    fake.replies = {None: "null", "sB": self._one_decision("B2")}
    result = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert result["decision_spans_failed"] == [("sess-1", None)]
    assert self._snapshot(fake) == before
    assert fake.rows("decision_points", "description") == ["A", "B2"]

    # A reply with no decisions clears them.
    fake.replies = {None: "[]", "sB": self._one_decision("B3")}
    mgr.build_context_graph(["sess-1"], include_decisions=True)
    after = self._snapshot(fake)
    for table, rows in after.items():
      assert not [r for r in rows if "dp:None:" in r], table
    assert fake.rows("decision_points", "description") == ["B3"]

  def test_store_decision_points_without_failed_spans_is_unchanged(self):
    """No failed span: the same deletes and parameters as before."""
    client = MagicMock()
    client.load_table_from_json.side_effect = [
        _load_job_with_count(1) for _ in range(4)
    ]
    mgr = self._make_manager(client)
    points = [DecisionPoint("dp-1", "sess-1", "s1", "test")]

    # A failed span in a session this call doesn't store changes nothing.
    assert mgr.store_decision_points(points, [])
    assert mgr.store_decision_points(points, [], keep_spans=[("sess-2", "s1")])

    plain, other_session = [
        c for c in client.query.call_args_list if "DELETE" in c.args[0]
    ]

    def without_staging(sql):
      return re.sub(r"_staging_\w+", "_staging_", sql)

    assert without_staging(plain.args[0]) == without_staging(
        other_session.args[0]
    )
    assert "keep_spans" not in plain.args[0]
    for c in (plain, other_session):
      assert [p.name for p in c.kwargs["job_config"].query_parameters] == [
          "session_ids"
      ]

  def _extract_and_store(self, mgr, keep_spans=None):
    """The separate public calls, as in the context graph v3 workflow."""
    dps, cands = mgr.extract_decision_points(["sess-1"])
    if keep_spans is None:
      assert mgr.store_decision_points(dps, cands)
    else:
      assert mgr.store_decision_points(dps, cands, keep_spans=keep_spans)
    assert mgr.create_decision_edges(["sess-1"])
    return dps

  @pytest.mark.parametrize(
      "second_reply, kept",
      [
          ("null", True),
          ({"decisions_json": "[]", "status": "RESOURCE_EXHAUSTED"}, True),
          ("not json", True),
          ("[]", False),
      ],
  )
  def test_extract_then_store_keeps_a_failed_span(self, second_reply, kept):
    """Extract, then store the result as is: a failed span keeps its rows.

    The decision-points list carries the failed spans, so
    ``store_decision_points`` keeps them without being told.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {
        "sA": self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    self._extract_and_store(mgr)
    before = self._snapshot(fake)

    fake.replies = {"sA": second_reply, "sB": self._one_decision("B2")}
    dps = self._extract_and_store(mgr)

    assert dps.failed_spans == ([("sess-1", "sA")] if kept else [])
    assert dps.extraction_failed is False
    after = self._snapshot(fake)
    for table, rows in after.items():
      a_rows = [r for r in before[table] if "sA" in r]
      assert [r for r in rows if "sA" in r] == (a_rows if kept else []), table
    assert fake.rows("decision_points", "description") == (
        ["A", "B2"] if kept else ["B2"]
    )

  def test_failed_spans_belong_to_the_list_they_came_with(self):
    """Each extraction's list carries only its own failures.

    A later successful extraction replaces the span, an explicit
    ``keep_spans`` overrides the list's, and a list built by the caller
    keeps nothing.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {
        "sA": self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    self._extract_and_store(mgr)

    fake.replies = {"sA": "null", "sB": self._one_decision("B2")}
    failed = self._extract_and_store(mgr)
    assert fake.rows("decision_points", "description") == ["A", "B2"]

    # The next extraction succeeds for sA, so its list keeps nothing.
    fake.replies = {
        "sA": self._one_decision("A3"),
        "sB": self._one_decision("B3"),
    }
    self._extract_and_store(mgr)
    assert fake.rows("decision_points", "description") == ["A3", "B3"]

    # The earlier list still carries only its own failure.
    assert failed.failed_spans == [("sess-1", "sA")]

    # keep_spans=[] overrides the failed spans the list carries.
    fake.replies = {"sA": "null", "sB": self._one_decision("B4")}
    self._extract_and_store(mgr, keep_spans=[])
    assert fake.rows("decision_points", "description") == ["B4"]

    # A list the caller builds carries no failed spans.
    assert mgr.store_decision_points(
        [DecisionPoint("dp-x", "sess-1", "sB", "test", "X")], []
    )
    assert fake.rows("decision_points", "description") == ["X"]

  @pytest.mark.parametrize("use_ai_generate", [True, False])
  def test_a_failed_extraction_query_replaces_nothing(self, use_ai_generate):
    """If the whole query fails, nothing is deleted, and the build says so."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {
        "sA": self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    first = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert first["decision_extraction_failed"] is False
    before = self._snapshot(fake)

    fake.extraction_error = RuntimeError("Timeout")
    dps, cands = mgr.extract_decision_points(
        ["sess-1"], use_ai_generate=use_ai_generate
    )
    assert (dps, cands) == ([], [])
    assert dps.extraction_failed is True
    assert mgr.store_decision_points(dps, cands)

    second = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert second["decision_extraction_failed"] is True
    assert second["decision_spans_failed"] == []
    assert "decision_points_stored" not in second
    assert self._snapshot(fake) == before

  def test_build_works_with_overrides_that_use_the_original_signatures(self):
    """A subclass with the original two-argument methods still builds.

    ``build_context_graph`` reads the failed spans from the returned list
    rather than passing extra arguments, so an override written against
    the earlier signatures neither breaks nor loses a failed span's rows.
    """
    calls = []

    class _Manager(ContextGraphManager):

      def extract_decision_points(self, session_ids, use_ai_generate=True):
        calls.append("extract")
        return super().extract_decision_points(session_ids, use_ai_generate)

      def store_decision_points(self, decision_points, candidates):
        calls.append("store")
        return super().store_decision_points(decision_points, candidates)

    fake = _SqliteDecisionTables()
    mgr = _Manager(
        project_id="test-project",
        dataset_id="test_dataset",
        table_id="agent_events",
        client=fake.client,
    )
    fake.replies = {
        "sA": self._one_decision("A"),
        "sB": self._one_decision("B"),
    }
    first = mgr.build_context_graph(["sess-1"], include_decisions=True)
    assert first["decision_points_stored"] is True

    fake.replies = {"sA": "null", "sB": self._one_decision("B2")}
    second = mgr.build_context_graph(["sess-1"], include_decisions=True)

    assert calls == ["extract", "store", "extract", "store"]
    assert second["decision_spans_failed"] == [("sess-1", "sA")]
    assert second["decision_points_stored"] is True
    assert fake.rows("decision_points", "description") == ["A", "B2"]

  @staticmethod
  def _in_session(session_id, reply):
    return {"session_id": session_id, "decisions_json": reply}

  @pytest.mark.parametrize(
      "second_replies, kept_spans",
      [
          # The session's only span now returns no decisions.
          ([("sA", "[]")], []),
          # Another session in the same build still has decisions.
          (
              [
                  ("sA", "[]"),
                  ("sX", {"session_id": "sess-2", "decisions_json": "B2"}),
              ],
              [],
          ),
          # A failed span in the same session keeps its rows.
          ([("sA", "[]"), ("sB", "null")], ["sB"]),
      ],
      ids=["alone", "with_another_session", "with_a_failed_span"],
  )
  def test_rebuild_clears_a_session_that_now_has_no_decisions(
      self, second_replies, kept_spans
  ):
    """A session whose rows now give no decisions loses its old ones.

    The build stores even when there's nothing new, and replaces every
    session the extraction read rows for, not only those with new rows.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    sessions = ["sess-1", "sess-2"]
    fake.replies = [
        ("sA", self._one_decision("A")),
        ("sB", self._one_decision("B")),
        ("sX", self._in_session("sess-2", self._one_decision("X"))),
    ]
    mgr.build_context_graph(sessions, include_decisions=True)
    before = self._snapshot(fake)

    fake.replies = [
        (
            span,
            dict(raw, decisions_json=self._one_decision(raw["decisions_json"]))
            if isinstance(raw, dict)
            else raw,
        )
        for span, raw in second_replies
    ]
    result = mgr.build_context_graph(sessions, include_decisions=True)

    assert result["decision_points_stored"] is True
    assert result["decision_spans_failed"] == [
        ("sess-1", span) for span in kept_spans
    ]
    after = self._snapshot(fake)
    for table, rows in after.items():
      sess1 = [r for r in rows if "sess-1" in r]
      assert sess1 == [
          r
          for r in before[table]
          if "sess-1" in r
          and any(f":{s}:" in r or r.startswith(f"{s}:") for s in kept_spans)
      ], table
    sess2_descriptions = [
        d
        for d, s in fake.db.execute(
            "SELECT description, session_id FROM decision_points"
        )
        if s == "sess-2"
    ]
    if any(span == "sX" for span, _ in second_replies):
      assert sess2_descriptions == ["B2"]
    else:
      # sess-2 returned no rows this time, so it keeps what it had.
      assert sess2_descriptions == ["X"]

  @pytest.mark.parametrize("use_ai_generate", [True, False])
  def test_rebuild_keeps_a_session_that_returned_no_rows(self, use_ai_generate):
    """A session the query returned no rows for keeps its decisions.

    Its traces may have expired, so there's nothing to replace them with.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    sessions = ["sess-1", "sess-2"]
    fake.replies = [
        ("sA", self._one_decision("A")),
        ("sX", self._in_session("sess-2", self._one_decision("X"))),
    ]
    fake.payloads = [
        {"span_id": "sA", "session_id": "sess-1", "payload_text": "A"},
        {"span_id": "sX", "session_id": "sess-2", "payload_text": "X"},
    ]
    mgr.build_context_graph(
        sessions, include_decisions=True, use_ai_generate=use_ai_generate
    )
    before = fake.rows("decision_points", "decision_id")
    assert len(before) == 2

    # Only sess-2 still has rows.
    fake.replies = [
        ("sX", self._in_session("sess-2", self._one_decision("X2"))),
    ]
    fake.payloads = [
        {"span_id": "sX", "session_id": "sess-2", "payload_text": "X2"},
    ]
    dps, cands = mgr.extract_decision_points(
        sessions, use_ai_generate=use_ai_generate
    )
    assert dps.sessions_read == ["sess-2"]
    assert mgr.store_decision_points(dps, cands)
    assert mgr.create_decision_edges(sessions)

    assert [
        r for r in fake.rows("decision_points", "decision_id") if "sess-1" in r
    ] == [r for r in before if "sess-1" in r]
    assert sorted(
        d
        for d, s in fake.db.execute(
            "SELECT description, session_id FROM decision_points"
        )
        if s == "sess-2"
    ) == ["X2"]

  def test_extract_then_store_clears_a_session_with_no_decisions(self):
    """The separate public calls clear an emptied session too."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {"sA": self._one_decision("A")}
    self._extract_and_store(mgr)
    assert fake.rows("decision_points", "description") == ["A"]

    fake.replies = {"sA": "[]"}
    dps = self._extract_and_store(mgr)

    assert dps == [] and dps.sessions_read == ["sess-1"]
    assert self._snapshot(fake) == {table: [] for table in self._ID_COLUMNS}

  def test_store_with_nothing_read_runs_nothing(self):
    """An empty plain list, or an empty extraction, publishes nothing."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    assert mgr.store_decision_points([], [])
    fake.replies = {}
    dps, cands = mgr.extract_decision_points(["sess-1"])
    assert dps.sessions_read == []
    assert mgr.store_decision_points(dps, cands)
    assert not [
        c
        for c in fake.client.query.call_args_list
        if c.args[0].startswith("BEGIN TRANSACTION")
    ]

  @pytest.mark.parametrize("parent_supplied", [False, True])
  def test_kept_span_candidate_is_not_stored_twice(self, parent_supplied):
    """A kept decision's candidate stays unique over two refreshes.

    The caller keeps span sA but filters only the decision points, so the
    candidates still include sA's. Whether or not sA's decision is among
    the supplied points, its candidate and edge aren't inserted again.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    points = [
        DecisionPoint("dp-a", "sess-1", "sA", "test", "A"),
        DecisionPoint("dp-b", "sess-1", "sB", "test", "B"),
    ]
    candidates = [
        Candidate("c-a", "dp-a", "sess-1", "A"),
        Candidate("c-b", "dp-b", "sess-1", "B"),
    ]
    assert mgr.store_decision_points(points, candidates)
    assert mgr.create_decision_edges(["sess-1"])

    for refresh in ("B2", "B3"):
      new_points = [DecisionPoint("dp-b", "sess-1", "sB", "test", refresh)]
      if parent_supplied:
        new_points.insert(0, points[0])
      assert mgr.store_decision_points(
          new_points, candidates, keep_spans=[("sess-1", "sA")]
      )
      assert mgr.create_decision_edges(["sess-1"])

      assert fake.rows("candidates", "candidate_id") == ["c-a", "c-b"]
      assert fake.rows("decision_points", "description") == ["A", refresh]
      assert fake.rows("candidate_edges", "edge_id") == [
          "dp-a:SELECTED:c-a",
          "dp-b:SELECTED:c-b",
      ]
      assert fake.rows("made_decision_edges", "edge_id") == [
          "sA:MADE_DECISION:dp-a",
          "sB:MADE_DECISION:dp-b",
      ]

  @pytest.mark.parametrize(
      "mutate",
      [
          lambda dps: dps.__setitem__(
              slice(None), [p for p in dps if p.session_id == "sess-2"]
          ),
          lambda dps: dps.__delitem__(
              [p.session_id for p in dps].index("sess-1")
          ),
          lambda dps: dps.pop([p.session_id for p in dps].index("sess-1")),
          lambda dps: dps.remove(
              next(p for p in dps if p.session_id == "sess-1")
          ),
      ],
      ids=["slice_assign", "del", "pop", "remove"],
  )
  @pytest.mark.parametrize("keep_spans", [None, []], ids=["implicit", "empty"])
  def test_store_after_filtering_in_place_keeps_excluded_sessions(
      self, mutate, keep_spans
  ):
    """Filtering the extracted list in place doesn't replace other sessions.

    The list keeps ``sessions_read`` only while it is unchanged, so a
    session the caller filtered out keeps its stored decisions.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    sessions = ["sess-1", "sess-2"]
    fake.replies = [
        ("sA", self._one_decision("A")),
        ("sX", self._in_session("sess-2", self._one_decision("X"))),
    ]
    mgr.build_context_graph(sessions, include_decisions=True)
    before = self._snapshot(fake)

    fake.replies = [
        ("sA", self._one_decision("A2")),
        ("sX", self._in_session("sess-2", self._one_decision("X2"))),
    ]
    dps, cands = mgr.extract_decision_points(sessions)
    assert dps.sessions_read == ["sess-1", "sess-2"]
    mutate(dps)
    assert [p.session_id for p in dps] == ["sess-2"]
    assert dps.sessions_read == []
    cands = [c for c in cands if c.session_id == "sess-2"]
    if keep_spans is None:
      assert mgr.store_decision_points(dps, cands)
    else:
      assert mgr.store_decision_points(dps, cands, keep_spans=keep_spans)
    assert mgr.create_decision_edges(["sess-2"])

    after = self._snapshot(fake)
    for table, rows in after.items():
      assert [r for r in rows if "sess-1" in r] == [
          r for r in before[table] if "sess-1" in r
      ], table
    assert sorted(
        (s, d)
        for d, s in fake.db.execute(
            "SELECT description, session_id FROM decision_points"
        )
    ) == [("sess-1", "A"), ("sess-2", "X2")]

  def test_explicit_keep_spans_ignores_sessions_read(self):
    """With keep_spans given, only sessions in the lists are replaced."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    fake.replies = {"sA": self._one_decision("A")}
    self._extract_and_store(mgr)

    fake.replies = {"sA": "[]"}
    dps = self._extract_and_store(mgr, keep_spans=[])

    assert dps.sessions_read == ["sess-1"]
    assert fake.rows("decision_points", "description") == ["A"]

  def test_appending_keeps_sessions_read(self):
    """Adding points can't drop a session, so sessions_read stays."""
    dps = _ExtractedDecisionPoints([], sessions_read=["sess-1"])
    point = DecisionPoint("dp-b", "sess-2", "sB", "test", "B")
    dps.append(point)
    dps.extend([point])
    dps.insert(0, point)
    dps += [point]
    dps.sort(key=lambda p: p.decision_id)
    dps.reverse()
    assert dps.sessions_read == ["sess-1"]
    dps.clear()
    assert dps.sessions_read == []

  def test_kept_span_filter_matches_the_kept_session_only(self):
    """A kept span doesn't hide candidates of the same span in another session.

    sess-1 and sess-2 both have a span ``sA``. Keeping sess-2's leaves
    sess-1's refreshed candidate to be inserted.
    """
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    points = [
        DecisionPoint("dp-1", "sess-1", "sA", "test", "A1"),
        DecisionPoint("dp-2", "sess-2", "sA", "test", "A2"),
    ]
    candidates = [
        Candidate("c-1", "dp-1", "sess-1", "A1"),
        Candidate("c-2", "dp-2", "sess-2", "A2"),
    ]
    assert mgr.store_decision_points(points, candidates)

    # Both sessions are in the store, so both are being replaced.
    assert mgr.store_decision_points(
        [
            DecisionPoint("dp-1", "sess-1", "sA", "test", "A1b"),
            DecisionPoint("dp-3", "sess-2", "sB", "test", "B"),
        ],
        [
            Candidate("c-1", "dp-1", "sess-1", "A1b"),
            Candidate("c-3", "dp-3", "sess-2", "B"),
        ],
        keep_spans=[("sess-2", "sA")],
    )

    assert fake.rows("candidates", "candidate_id") == ["c-1", "c-2", "c-3"]
    assert fake.rows("decision_points", "description") == ["A1b", "A2", "B"]

  @pytest.mark.parametrize(
      "kept_span, expected",
      [
          # A kept NULL span matches the stored NULL span, so the candidate
          # isn't inserted a second time.
          (None, ["c-n", "c-s"]),
          # A kept named span doesn't match the NULL span, so that one is
          # replaced and its supplied candidate is inserted once.
          ("sA", ["c-n", "c-s"]),
      ],
      ids=["null_span_kept", "named_span_kept"],
  )
  def test_kept_span_filter_matches_null_span_ids(self, kept_span, expected):
    """A kept span with no span_id matches only stored rows with none."""
    fake = _SqliteDecisionTables()
    mgr = self._make_manager(fake.client)
    points = [
        DecisionPoint("dp-n", "sess-1", None, "test", "N"),
        DecisionPoint("dp-s", "sess-1", "sA", "test", "S"),
    ]
    candidates = [
        Candidate("c-n", "dp-n", "sess-1", "N"),
        Candidate("c-s", "dp-s", "sess-1", "S"),
    ]
    assert mgr.store_decision_points(points, candidates)

    # Only the points are filtered; both candidates are supplied again.
    other = [p for p in points if p.span_id != kept_span]
    assert mgr.store_decision_points(
        other, candidates, keep_spans=[("sess-1", kept_span)]
    )

    assert fake.rows("candidates", "candidate_id") == expected
    assert fake.rows("decision_points", "decision_id") == ["dp-n", "dp-s"]

  def test_extract_decision_points_failure(self):
    mock_client = MagicMock()
    mock_client.query.side_effect = Exception("BQ error")
    mgr = self._make_manager(mock_client)

    dps, cands = mgr.extract_decision_points(["sess-1"])
    assert dps == []
    assert cands == []
    assert dps.extraction_failed is True

  @pytest.mark.parametrize("short_load", [False, True])
  def test_store_decision_points_second_stage_failure_preserves_targets(
      self, short_load
  ):
    client = MagicMock()
    first = _load_job_with_count(1)
    second = _load_job_with_count(0)
    if not short_load:
      second.result.side_effect = RuntimeError("candidates load failed")
    client.load_table_from_json.side_effect = [first, second]
    mgr = self._make_manager(client)
    points = [DecisionPoint("dp-1", "points-session", "s5", "test")]
    candidates = [Candidate("c-1", "dp-1", "candidate-session", "Test", 0.5)]

    assert mgr.store_decision_points(points, candidates) is False
    _assert_no_publish(client)
    client.query.assert_not_called()
    first.result.assert_called_once()
    second.result.assert_called_once()
    _assert_staging_dropped(client)

  def test_store_decision_points_publish_failure_drops_both_stages(
      self, caplog
  ):
    client = MagicMock()
    client.load_table_from_json.side_effect = [
        _load_job_with_count(1),
        _load_job_with_count(1),
    ]
    client.delete_table.side_effect = [RuntimeError("cleanup denied"), None]
    mgr = self._make_manager(client)

    def run_query(sql, *, job_config):
      job = MagicMock()
      if "DELETE FROM" in sql:
        job.result.side_effect = RuntimeError("publish denied")
      return job

    client.query.side_effect = run_query
    points = [DecisionPoint("dp-1", "sess-1", "s5", "test")]
    candidates = [Candidate("c-1", "dp-1", "sess-1", "Test", 0.5)]

    assert mgr.store_decision_points(points, candidates) is False
    _assert_staging_dropped(client)
    assert "publish denied" in caplog.text
    assert "cleanup denied" in caplog.text

  def test_create_property_graph_with_decisions(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    result = mgr.create_property_graph(include_decisions=True)
    assert result is True
    sql = mock_client.query.call_args[0][0]
    assert "DecisionPoint" in sql
    assert "CandidateNode" in sql
    assert "MadeDecision" in sql

  def test_create_property_graph_without_decisions(self):
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    result = mgr.create_property_graph(include_decisions=False)
    assert result is True
    sql = mock_client.query.call_args[0][0]
    assert "DecisionPoint" not in sql

  def test_explain_decision_audit_path_includes_all(self):
    """session_id triggers EU audit GQL path, include_dropped=True."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "decision_id": "dp-1",
            "decision_type": "audience",
            "decision_description": "test",
            "candidate_name": "Athletes",
            "candidate_score": 0.91,
            "candidate_status": "SELECTED",
            "rejection_rationale": None,
            "edge_type": "SELECTED_CANDIDATE",
            "span_id": "s5",
            "event_type": "LLM_RESPONSE",
            "agent": "root",
        },
        {
            "decision_id": "dp-1",
            "decision_type": "audience",
            "decision_description": "test",
            "candidate_name": "Fitness",
            "candidate_score": 0.78,
            "candidate_status": "DROPPED",
            "rejection_rationale": "Budget",
            "edge_type": "DROPPED_CANDIDATE",
            "span_id": "s5",
            "event_type": "LLM_RESPONSE",
            "agent": "root",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    results = mgr.explain_decision(
        session_id="sess-1",
        include_dropped=True,
    )
    assert len(results) == 2
    assert results[0]["candidate_name"] == "Athletes"
    assert results[1]["candidate_name"] == "Fitness"
    assert results[1]["candidate_status"] == "DROPPED"

  def test_explain_decision_audit_path_filters_dropped(self):
    """include_dropped=False filters out DROPPED candidates."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "decision_id": "dp-1",
            "decision_type": "audience",
            "candidate_name": "Athletes",
            "candidate_score": 0.91,
            "candidate_status": "SELECTED",
            "rejection_rationale": None,
        },
        {
            "decision_id": "dp-1",
            "decision_type": "audience",
            "candidate_name": "Fitness",
            "candidate_score": 0.78,
            "candidate_status": "DROPPED",
            "rejection_rationale": "Budget",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    results = mgr.explain_decision(
        session_id="sess-1",
        include_dropped=False,
    )
    assert len(results) == 1
    assert results[0]["candidate_name"] == "Athletes"

  def test_explain_decision_audit_with_decision_type(self):
    """decision_type filter is passed to EU audit GQL."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "decision_id": "dp-1",
            "decision_type": "audience_selection",
            "candidate_name": "Athletes",
            "candidate_score": 0.91,
            "candidate_status": "SELECTED",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    results = mgr.explain_decision(
        session_id="sess-1",
        decision_type="audience_selection",
    )
    assert len(results) == 1
    # Verify the query includes the decision_type parameter
    call_args = mock_client.query.call_args
    job_config = call_args[1].get("job_config") or call_args[0][1]
    param_names = [p.name for p in job_config.query_parameters]
    assert "decision_type" in param_names

  def test_explain_decision_audit_fallback_on_gql_error(self):
    """EU audit GQL failure falls back to export_audit_trail."""
    mock_client = MagicMock()
    # First call (EU audit GQL) fails
    mock_job_fail = MagicMock()
    mock_job_fail.result.side_effect = Exception("GQL not available")
    # Fallback: export_audit_trail calls get_decision_points + get_candidates
    mock_job_dp = MagicMock()
    mock_job_dp.result.return_value = [
        {
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "span_id": "s5",
            "decision_type": "audience",
            "description": "test",
        },
    ]
    mock_job_cand = MagicMock()
    mock_job_cand.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes",
            "score": 0.91,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
    ]
    mock_client.query.side_effect = [
        mock_job_fail,
        mock_job_dp,
        mock_job_cand,
    ]
    mgr = self._make_manager(mock_client)

    results = mgr.explain_decision(
        session_id="sess-1",
        include_dropped=True,
    )
    # Falls back to export_audit_trail format
    assert len(results) == 1
    assert results[0]["decision_type"] == "audience"

  def test_explain_decision_reasoning_chain_fallback(self):
    """No session_id triggers old BizNode reasoning chain path."""
    mock_client = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "decision_span_id": "s1",
            "entity_value": "Nike",
            "entity_type": "Product",
        },
    ]
    mock_client.query.return_value = mock_job
    mgr = self._make_manager(mock_client)

    results = mgr.explain_decision(
        biz_entity="Nike",
    )
    assert len(results) == 1
    assert results[0]["entity_value"] == "Nike"

  def test_build_context_graph_with_decisions(self):
    mock_client = MagicMock()
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = []
    mock_client.query.return_value = mock_query_job
    mock_load_job = MagicMock()
    mock_client.load_table_from_json.return_value = mock_load_job
    mgr = self._make_manager(mock_client)

    results = mgr.build_context_graph(
        session_ids=["sess-1"],
        use_ai_generate=False,
        include_decisions=True,
    )
    assert "decision_points_count" in results
    assert "decision_edges_created" in results
    assert results["property_graph_created"] is True

  def test_export_audit_trail_json_format(self):
    mock_client = MagicMock()
    mock_job_dp = MagicMock()
    mock_job_dp.result.return_value = [
        {
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "span_id": "s5",
            "decision_type": "audience",
            "description": "test",
        },
    ]
    mock_job_cand = MagicMock()
    mock_job_cand.result.return_value = [
        {
            "candidate_id": "c-1",
            "decision_id": "dp-1",
            "session_id": "sess-1",
            "name": "Athletes",
            "score": 0.91,
            "status": "SELECTED",
            "rejection_rationale": None,
        },
    ]
    mock_client.query.side_effect = [mock_job_dp, mock_job_cand]
    mgr = self._make_manager(mock_client)

    result = mgr.export_audit_trail("sess-1", format="json")
    assert isinstance(result, str)
    import json

    parsed = json.loads(result)
    assert len(parsed) == 1
    assert parsed[0]["decision_type"] == "audience"

  @pytest.mark.parametrize(
      ("has_points", "has_candidates"),
      [(True, True), (True, False), (False, True)],
  )
  def test_store_decision_points_publishes_one_ordered_script(
      self, has_points, has_candidates
  ):
    client = MagicMock()
    mgr = self._make_manager(client)
    points = (
        [DecisionPoint("dp-1", "points-session", "s5", "test")]
        if has_points
        else []
    )
    candidates = (
        [Candidate("c-1", "dp-1", "", "Test", 0.5)] if has_candidates else []
    )
    jobs = [_load_job_with_count(1) for _ in points + candidates]
    client.load_table_from_json.side_effect = jobs

    def run_query(sql, *, job_config):
      if "INSERT INTO" in sql:
        for job in jobs:
          job.result.assert_called_once()
      return MagicMock()

    client.query.side_effect = run_query
    assert mgr.store_decision_points(points, candidates) is True

    queries = [
        c
        for c in client.query.call_args_list
        if "DELETE FROM" in c.args[0] or "INSERT INTO" in c.args[0]
    ]
    assert len(queries) == 1, "all target changes must use one query job"
    sql = " ".join(queries[0].args[0].split())
    prefix = f"{mgr.project_id}.{mgr.dataset_id}."
    decision_table = prefix + mgr.config.decision_points_table
    candidate_table = prefix + mgr.config.candidates_table
    delete_order = [
        prefix + mgr.config.made_decision_edges_table,
        prefix + mgr.config.candidate_edges_table,
        candidate_table,
        decision_table,
    ]
    offsets = [sql.index("BEGIN TRANSACTION;")]
    offsets.extend(
        sql.index(f"DELETE FROM `{table}`") for table in delete_order
    )
    inserts = []
    if has_points:
      inserts.append(
          (
              decision_table,
              "decision_id, session_id, span_id, decision_type, description",
          )
      )
    if has_candidates:
      inserts.append(
          (
              candidate_table,
              "candidate_id, decision_id, session_id, name, score, status, rejection_rationale",
          )
      )
    for (table, columns), loaded in zip(
        inserts, client.load_table_from_json.call_args_list, strict=True
    ):
      staging = loaded.args[1]
      assert staging != table
      offsets.append(
          sql.index(
              f"INSERT INTO `{table}` ({columns}) SELECT {columns} FROM `{staging}`;"
          )
      )
    assert sql.count("INSERT INTO") == len(inserts)
    offsets.append(sql.index("COMMIT TRANSACTION;"))
    assert offsets == sorted(offsets)
    assert "EXCEPTION WHEN ERROR THEN ROLLBACK TRANSACTION; RAISE;" in sql
    parameters = queries[0].kwargs["job_config"].query_parameters
    assert set(parameters[0].values) == {
        row.session_id for row in points + candidates
    }
    _assert_staging_dropped(client)

  def test_decision_ddl_edge_source_dest_types(self):
    """MadeDecision: TechNode->DecisionPoint,
    CandidateEdge: DecisionPoint->CandidateNode."""
    mgr = self._make_manager()
    ddl = mgr.get_decision_property_graph_ddl()
    # MadeDecision edge: source=TechNode, dest=DecisionPoint
    assert "SOURCE KEY (span_id) REFERENCES TechNode" in ddl
    assert "DESTINATION KEY (decision_id) REFERENCES DecisionPoint" in ddl
    # CandidateEdge: source=DecisionPoint, dest=CandidateNode
    assert "SOURCE KEY (decision_id) REFERENCES DecisionPoint" in ddl
    assert "DESTINATION KEY (candidate_id) REFERENCES CandidateNode" in ddl

  def test_eu_audit_gql_edge_direction(self):
    """EU audit GQL traverses forward: TechNode->DP->Candidate."""
    mgr = self._make_manager()
    gql = mgr.get_eu_audit_gql()
    # Should go forward, not backward
    assert "-[md:MadeDecision]->" in gql
    assert "-[ce:CandidateEdge]->" in gql
    assert "<-" not in gql


# ------------------------------------------------------------------ #
# Client integration test                                              #
# ------------------------------------------------------------------ #


class TestClientContextGraph:
  """Tests for Client.context_graph() factory method."""

  def test_context_graph_returns_manager(self):
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client

      # Patch schema verification
      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        mgr = client.context_graph()
        assert isinstance(mgr, ContextGraphManager)
        assert mgr.project_id == "p"
        assert mgr.dataset_id == "d"

  def test_context_graph_with_config(self):
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client

      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        cfg = ContextGraphConfig(graph_name="custom_graph")
        mgr = client.context_graph(config=cfg)
        assert mgr.config.graph_name == "custom_graph"

  def test_get_session_trace_gql_fallback_on_empty(self):
    """A unique session resolves once and returns the flat trace unchanged."""
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client
      from bigquery_agent_analytics.trace import Span
      from bigquery_agent_analytics.trace import Trace
      from bigquery_agent_analytics.trace import TraceSelector

      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        # GQL returns empty
        with patch.object(
            ContextGraphManager,
            "reconstruct_trace_gql",
            return_value=[],
        ):
          mock_trace = Trace(
              trace_id="t1",
              session_id="sess-1",
              spans=[
                  Span(
                      event_type="USER_MESSAGE_RECEIVED",
                      agent="root",
                      timestamp=datetime.now(timezone.utc),
                      span_id="s1",
                  )
              ],
          )
          with patch.object(
              Client,
              "get_trace_by_selector",
              return_value=mock_trace,
          ) as mock_resolve:
            result = client.get_session_trace_gql(session_id="sess-1")
            mock_resolve.assert_called_once_with(
                TraceSelector(session_id="sess-1"),
                allow_mixed_scope=False,
            )
            ContextGraphManager.reconstruct_trace_gql.assert_called_once_with(
                session_id="sess-1",
                span_ids=("s1",),
            )
            assert result is mock_trace

  def test_get_session_trace_gql_propagates_exact_selector_pins(self):
    from bigquery_agent_analytics.client import Client
    from bigquery_agent_analytics.trace import Trace
    from bigquery_agent_analytics.trace import TraceScope
    from bigquery_agent_analytics.trace import TraceSelector

    client = Client(
        project_id="p",
        dataset_id="d",
        verify_schema=False,
        bq_client=MagicMock(),
    )
    scope = TraceScope(experiment_id="exp-1", custom_labels={"run": "v1"})
    flat_trace = Trace(trace_id="t1", session_id="sess-1", spans=[])
    with patch.object(
        Client, "get_trace_by_selector", return_value=flat_trace
    ) as resolve:
      result = client.get_session_trace_gql(
          "sess-1",
          user_id="alice",
          root_agent_name="root",
          experiment_id="exp-1",
          custom_labels={"run": "v1"},
          scope_signature=scope.scope_signature,
          allow_mixed_scope=True,
      )

    resolve.assert_called_once_with(
        TraceSelector(
            session_id="sess-1",
            user_id="alice",
            root_agent_name="root",
            experiment_id="exp-1",
            custom_labels={"run": "v1"},
            scope_signature=scope.scope_signature,
        ),
        allow_mixed_scope=True,
    )
    assert result is flat_trace

  def test_get_trace_by_selector_gql_preserves_authoritative_metadata(self):
    from bigquery_agent_analytics.client import Client
    from bigquery_agent_analytics.trace import ContentPart
    from bigquery_agent_analytics.trace import Span
    from bigquery_agent_analytics.trace import Trace
    from bigquery_agent_analytics.trace import TraceIdentity
    from bigquery_agent_analytics.trace import TraceScope
    from bigquery_agent_analytics.trace import TraceSelector

    client = Client(
        project_id="p",
        dataset_id="d",
        verify_schema=False,
        bq_client=MagicMock(),
    )
    ts1 = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
    ts2 = datetime(2025, 6, 1, 12, 1, tzinfo=timezone.utc)
    identity = TraceIdentity(
        session_id="sess-1", user_id="alice", root_agent_name="root"
    )
    scope = TraceScope(experiment_id="exp-1", custom_labels={"run": "v1"})
    flat_trace = Trace(
        trace_id="trace-authoritative",
        session_id="sess-1",
        spans=[
            Span(
                event_type="LLM_REQUEST",
                agent="root",
                timestamp=ts2,
                content={"request": {"text": "hello"}},
                attributes={"custom_tags": {"run": "v1"}},
                span_id="s2",
                latency_ms=27,
                status="OK",
                content_parts=[
                    ContentPart(mime_type="text/plain", text="hello")
                ],
                session_id="sess-1",
                invocation_id="inv-1",
                user_id="alice",
                trace_id="trace-authoritative",
                time_to_first_token_ms=4,
            ),
            Span(
                event_type="USER_MESSAGE_RECEIVED",
                agent="root",
                timestamp=ts1,
                content={"text": "hello"},
                attributes={"custom_tags": {"run": "v1"}},
                span_id="s1",
                session_id="sess-1",
                invocation_id="inv-1",
                user_id="alice",
                trace_id="trace-authoritative",
            ),
        ],
        user_id="alice",
        start_time=ts1,
        end_time=ts2,
        total_latency_ms=999,
        identity=identity,
        scope=scope,
        scope_coverage=(scope.scope_signature,),
    )
    selector = TraceSelector(
        session_id="sess-1",
        user_id="alice",
        root_agent_name="root",
        scope_signature=scope.scope_signature,
    )
    gql_rows = [
        {
            "parent_span_id": "s1",
            "child_span_id": "s2",
            "session_id": "sess-1",
        }
    ]

    with patch.object(
        Client, "get_trace_by_selector", return_value=flat_trace
    ) as resolve:
      with patch.object(
          ContextGraphManager,
          "reconstruct_trace_gql",
          return_value=gql_rows,
      ) as reconstruct:
        result = client.get_trace_by_selector_gql(selector)

    resolve.assert_called_once_with(selector, allow_mixed_scope=False)
    reconstruct.assert_called_once_with(
        session_id="sess-1", span_ids=("s1", "s2")
    )
    assert result.trace_id == flat_trace.trace_id
    assert result.session_id == flat_trace.session_id
    assert result.user_id == flat_trace.user_id
    assert result.start_time == flat_trace.start_time
    assert result.end_time == flat_trace.end_time
    assert result.total_latency_ms == flat_trace.total_latency_ms
    assert result.identity == flat_trace.identity
    assert result.scope == flat_trace.scope
    assert result.scope_coverage == flat_trace.scope_coverage
    assert [span.span_id for span in result.spans] == ["s1", "s2"]
    by_id = {span.span_id: span for span in result.spans}
    assert by_id["s2"].parent_span_id == "s1"
    assert by_id["s2"].content == {"request": {"text": "hello"}}
    assert by_id["s2"].attributes == {"custom_tags": {"run": "v1"}}
    assert by_id["s2"].content_parts[0].text == "hello"
    assert by_id["s2"].invocation_id == "inv-1"
    assert by_id["s2"].user_id == "alice"
    assert by_id["s2"].trace_id == "trace-authoritative"
    assert by_id["s2"].time_to_first_token_ms == 4

  def test_get_trace_by_selector_gql_skips_non_unique_span_ids(self):
    from bigquery_agent_analytics.client import Client
    from bigquery_agent_analytics.trace import Span
    from bigquery_agent_analytics.trace import Trace
    from bigquery_agent_analytics.trace import TraceSelector

    client = Client(
        project_id="p",
        dataset_id="d",
        verify_schema=False,
        bq_client=MagicMock(),
    )
    flat_trace = Trace(
        trace_id="t1",
        session_id="sess-1",
        spans=[
            Span(
                event_type="TOOL_STARTING",
                agent="root",
                timestamp=None,
                span_id="dup",
            ),
            Span(
                event_type="TOOL_COMPLETED",
                agent="root",
                timestamp=None,
                span_id="dup",
            ),
        ],
    )
    selector = TraceSelector(session_id="sess-1")

    with patch.object(Client, "get_trace_by_selector", return_value=flat_trace):
      with patch.object(
          ContextGraphManager, "reconstruct_trace_gql"
      ) as reconstruct:
        result = client.get_trace_by_selector_gql(selector)

    assert result is flat_trace
    reconstruct.assert_not_called()

  def test_get_trace_by_selector_gql_propagates_resolver_ambiguity(self):
    from bigquery_agent_analytics.client import Client
    from bigquery_agent_analytics.trace import AmbiguousSessionError
    from bigquery_agent_analytics.trace import ResolvedTraceSelector
    from bigquery_agent_analytics.trace import TraceIdentity
    from bigquery_agent_analytics.trace import TraceScope
    from bigquery_agent_analytics.trace import TraceSelector

    client = Client(
        project_id="p",
        dataset_id="d",
        verify_schema=False,
        bq_client=MagicMock(),
    )
    identity = TraceIdentity(session_id="sess-1", user_id="alice")
    ambiguity = AmbiguousSessionError(
        candidates=[
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"run": "v1"}),
            ),
            ResolvedTraceSelector(
                identity=identity,
                scope=TraceScope(custom_labels={"run": "v2"}),
            ),
        ]
    )
    selector = TraceSelector(session_id="sess-1")
    with patch.object(
        Client, "get_trace_by_selector", side_effect=ambiguity
    ) as resolve:
      with patch.object(
          ContextGraphManager, "reconstruct_trace_gql"
      ) as reconstruct:
        with pytest.raises(AmbiguousSessionError) as exc_info:
          client.get_trace_by_selector_gql(selector)

    assert exc_info.value is ambiguity
    resolve.assert_called_once_with(selector, allow_mixed_scope=False)
    reconstruct.assert_not_called()

  def test_get_session_trace_gql_merges_isolated_events(self):
    """GQL edges + flat SQL merge captures isolated events."""
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client
      from bigquery_agent_analytics.trace import Span
      from bigquery_agent_analytics.trace import Trace

      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        ts = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
        # GQL returns one edge pair (s1 -> s2)
        gql_rows = [
            {
                "parent_span_id": "s1",
                "parent_event_type": "USER_MESSAGE_RECEIVED",
                "parent_agent": "root",
                "parent_timestamp": ts,
                "session_id": "sess-1",
                "parent_invocation_id": "inv-1",
                "parent_content": {},
                "parent_latency_ms": None,
                "parent_status": "OK",
                "parent_error_message": None,
                "child_span_id": "s2",
                "child_event_type": "LLM_REQUEST",
                "child_agent": "root",
                "child_timestamp": ts,
                "child_invocation_id": "inv-1",
                "child_content": {},
                "child_latency_ms": 500,
                "child_status": "OK",
                "child_error_message": None,
            },
        ]
        # Flat trace has s1, s2, and an isolated s3
        flat_spans = [
            Span(
                event_type="USER_MESSAGE_RECEIVED",
                agent="root",
                timestamp=ts,
                span_id="s1",
            ),
            Span(
                event_type="LLM_REQUEST",
                agent="root",
                timestamp=ts,
                span_id="s2",
            ),
            Span(
                event_type="STATE_DELTA",
                agent="root",
                timestamp=ts,
                span_id="s3",
            ),
        ]
        flat_trace = Trace(
            trace_id="t1",
            session_id="sess-1",
            spans=flat_spans,
        )
        with patch.object(
            ContextGraphManager,
            "reconstruct_trace_gql",
            return_value=gql_rows,
        ):
          with patch.object(
              Client,
              "get_trace_by_selector",
              return_value=flat_trace,
          ):
            result = client.get_session_trace_gql(session_id="sess-1")
            span_ids = {s.span_id for s in result.spans}
            # All three spans present: s1, s2 from GQL + s3 from flat
            assert "s1" in span_ids
            assert "s2" in span_ids
            assert "s3" in span_ids
            assert len(result.spans) == 3

  def test_get_session_trace_gql_backfills_parent_link(self):
    """Span first seen as parent_ gets parent_span_id backfilled."""
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client
      from bigquery_agent_analytics.trace import Span
      from bigquery_agent_analytics.trace import Trace

      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        ts1 = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
        ts2 = datetime(2025, 6, 1, 12, 1, tzinfo=timezone.utc)
        ts3 = datetime(2025, 6, 1, 12, 2, tzinfo=timezone.utc)
        # Row 1: s2 is parent of s3
        # Row 2: s1 is parent of s2
        # So s2 is seen first as parent_ (no parent link),
        # then as child_ of s1 — must backfill.
        gql_rows = [
            {
                "parent_span_id": "s2",
                "parent_event_type": "LLM_REQUEST",
                "parent_agent": "root",
                "parent_timestamp": ts2,
                "session_id": "sess-1",
                "parent_invocation_id": "inv-1",
                "parent_content": {},
                "parent_latency_ms": None,
                "parent_status": "OK",
                "parent_error_message": None,
                "child_span_id": "s3",
                "child_event_type": "TOOL_COMPLETED",
                "child_agent": "root",
                "child_timestamp": ts3,
                "child_invocation_id": "inv-1",
                "child_content": {},
                "child_latency_ms": 100,
                "child_status": "OK",
                "child_error_message": None,
            },
            {
                "parent_span_id": "s1",
                "parent_event_type": "USER_MESSAGE_RECEIVED",
                "parent_agent": "root",
                "parent_timestamp": ts1,
                "session_id": "sess-1",
                "parent_invocation_id": "inv-1",
                "parent_content": {},
                "parent_latency_ms": None,
                "parent_status": "OK",
                "parent_error_message": None,
                "child_span_id": "s2",
                "child_event_type": "LLM_REQUEST",
                "child_agent": "root",
                "child_timestamp": ts2,
                "child_invocation_id": "inv-1",
                "child_content": {},
                "child_latency_ms": 200,
                "child_status": "OK",
                "child_error_message": None,
            },
        ]
        flat_trace = Trace(
            trace_id="t1",
            session_id="sess-1",
            spans=[
                Span(
                    event_type="USER_MESSAGE_RECEIVED",
                    agent="root",
                    timestamp=ts1,
                    span_id="s1",
                ),
                Span(
                    event_type="LLM_REQUEST",
                    agent="root",
                    timestamp=ts2,
                    span_id="s2",
                ),
                Span(
                    event_type="TOOL_COMPLETED",
                    agent="root",
                    timestamp=ts3,
                    span_id="s3",
                ),
            ],
        )
        with patch.object(
            ContextGraphManager,
            "reconstruct_trace_gql",
            return_value=gql_rows,
        ):
          with patch.object(
              Client,
              "get_trace_by_selector",
              return_value=flat_trace,
          ):
            result = client.get_session_trace_gql(session_id="sess-1")
            by_id = {s.span_id: s for s in result.spans}
            # s2 should have s1 as parent (backfilled)
            assert by_id["s2"].parent_span_id == "s1"
            # s3 should have s2 as parent
            assert by_id["s3"].parent_span_id == "s2"
            # s1 has no parent
            assert by_id["s1"].parent_span_id is None

  def test_get_session_trace_gql_chronological_order(self):
    """Spans are returned in chronological order."""
    with patch("bigquery_agent_analytics.client.make_bq_client"):
      from bigquery_agent_analytics.client import Client
      from bigquery_agent_analytics.trace import Span
      from bigquery_agent_analytics.trace import Trace

      with patch.object(Client, "_verify_schema"):
        client = Client(
            project_id="p",
            dataset_id="d",
        )
        ts1 = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
        ts2 = datetime(2025, 6, 1, 12, 1, tzinfo=timezone.utc)
        ts3 = datetime(2025, 6, 1, 12, 2, tzinfo=timezone.utc)
        # GQL rows in reverse order
        gql_rows = [
            {
                "parent_span_id": "s2",
                "parent_event_type": "LLM_REQUEST",
                "parent_agent": "root",
                "parent_timestamp": ts2,
                "session_id": "sess-1",
                "parent_invocation_id": "inv-1",
                "parent_content": {},
                "parent_latency_ms": None,
                "parent_status": "OK",
                "parent_error_message": None,
                "child_span_id": "s3",
                "child_event_type": "TOOL_COMPLETED",
                "child_agent": "root",
                "child_timestamp": ts3,
                "child_invocation_id": "inv-1",
                "child_content": {},
                "child_latency_ms": 100,
                "child_status": "OK",
                "child_error_message": None,
            },
            {
                "parent_span_id": "s1",
                "parent_event_type": "USER_MESSAGE_RECEIVED",
                "parent_agent": "root",
                "parent_timestamp": ts1,
                "session_id": "sess-1",
                "parent_invocation_id": "inv-1",
                "parent_content": {},
                "parent_latency_ms": None,
                "parent_status": "OK",
                "parent_error_message": None,
                "child_span_id": "s2",
                "child_event_type": "LLM_REQUEST",
                "child_agent": "root",
                "child_timestamp": ts2,
                "child_invocation_id": "inv-1",
                "child_content": {},
                "child_latency_ms": 200,
                "child_status": "OK",
                "child_error_message": None,
            },
        ]
        flat_trace = Trace(
            trace_id="t1",
            session_id="sess-1",
            spans=[
                Span(
                    event_type="TOOL_COMPLETED",
                    agent="root",
                    timestamp=ts3,
                    span_id="s3",
                ),
                Span(
                    event_type="LLM_REQUEST",
                    agent="root",
                    timestamp=ts2,
                    span_id="s2",
                ),
                Span(
                    event_type="USER_MESSAGE_RECEIVED",
                    agent="root",
                    timestamp=ts1,
                    span_id="s1",
                ),
            ],
        )
        with patch.object(
            ContextGraphManager,
            "reconstruct_trace_gql",
            return_value=gql_rows,
        ):
          with patch.object(
              Client,
              "get_trace_by_selector",
              return_value=flat_trace,
          ):
            result = client.get_session_trace_gql(session_id="sess-1")
            ids = [s.span_id for s in result.spans]
            assert ids == ["s1", "s2", "s3"]
