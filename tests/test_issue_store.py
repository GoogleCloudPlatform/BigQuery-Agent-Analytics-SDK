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

"""Tests for the issue store. No credentials and no network.

``FakeBigQuery`` runs the module's own statements in SQLite, the view
included. Only the column types are rewritten, so the join, the ranking and
the counts run as SQL, not as a Python copy of them.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from importlib import metadata
import inspect
import json
import logging
import math
import pathlib
import re
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from google.api_core.exceptions import Forbidden
from google.api_core.exceptions import NotFound
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery
import pytest

from bigquery_agent_analytics import Client
from bigquery_agent_analytics import issue_store
from bigquery_agent_analytics.categorical_evaluator import build_categorical_report
from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult
from bigquery_agent_analytics.categorical_evaluator import flatten_results_to_rows
from bigquery_agent_analytics.failure_diagnosis import combine_diagnosis
from bigquery_agent_analytics.failure_diagnosis import diagnose_failed_session
from bigquery_agent_analytics.failure_judge import CallableJudgeBackend
from bigquery_agent_analytics.issue_store import check_issue
from bigquery_agent_analytics.issue_store import CheckedSession
from bigquery_agent_analytics.issue_store import create_issue
from bigquery_agent_analytics.issue_store import DiagnosedSession
from bigquery_agent_analytics.issue_store import IssueFix
from bigquery_agent_analytics.issue_store import IssueOutcome
from bigquery_agent_analytics.issue_store import IssuePeriod
from bigquery_agent_analytics.issue_store import issues_after_fix
from bigquery_agent_analytics.issue_store import list_issues
from bigquery_agent_analytics.issue_store import MatchingFields
from bigquery_agent_analytics.issue_store import rank_issues_by_outcome
from bigquery_agent_analytics.issue_store import record_checked_sessions
from bigquery_agent_analytics.issue_store import record_diagnoses
from bigquery_agent_analytics.issue_store import record_fix
from bigquery_agent_analytics.issue_store import set_issue_status
from bigquery_agent_analytics.issue_store import update_issue_from_check
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope

from .test_categorical_evaluator import _make_config
from .test_session_dossier import Session

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY_1 = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
ERROR = "HTTP 503 from upstream"
ANSWER = "Sorry, I could not fetch the page."
FETCH = MatchingFields("support", "tool blockers", "TB-UNRECOVERED", "fetch")
NO_TOOL = dataclasses.replace(FETCH, tool=None)
GAP = "gap_after_span"


def _micros(value):
  """A timestamp as BigQuery keeps it. One without an offset is refused."""
  if value is None:
    return None
  if isinstance(value, str):
    value = datetime.fromisoformat(value)
  assert value.tzinfo is not None
  return (value - _EPOCH) // timedelta(microseconds=1)


def _with_times(row):
  """The row with the times that BigQuery would return as datetimes."""
  row = dict(row)
  for name in (
      "created_at",
      "first_seen",
      "last_seen",
      "deployed_at",
      "decided_at",
  ):
    if row.get(name) is not None:
      row[name] = _EPOCH + timedelta(microseconds=row[name])
  return row


def _not_found(table):
  """The message of a query's NotFound, with what the client adds to it."""
  return (
      f"Not found: Table {table} was not found in location US"
      "\n\nLocation: US\nJob ID: 216488b2\n"
  )


class FakeBigQuery:
  """The three BigQuery client methods the store uses, over SQLite."""

  def __init__(self):
    self.db = sqlite3.connect(":memory:")
    self.db.row_factory = sqlite3.Row
    self.queries = []
    self.inserts = []
    self.insert_errors = []
    # Called with each statement before it runs, as another writer would be.
    self.before = lambda sql: None
    # What the dataset gives its new tables: "und:ci" is NOCASE in SQLite.
    self.default_collation = ""

  def query(self, sql, job_config=None):
    self.before(sql)
    self.queries.append((sql, job_config))
    parameters = {
        p.name: _micros(p.value) if p.type_ == "TIMESTAMP" else p.value
        for p in job_config.query_parameters
    }
    sql = re.sub(r"COLLATE\((\w+), ''\)", r"(\1 COLLATE BINARY)", sql)
    if sql.startswith("CREATE TABLE"):
      for name, stored in (
          ("STRING", f"TEXT {self.default_collation}"),
          ("TIMESTAMP", "INTEGER"),
          ("BOOL", "INTEGER"),
      ):
        sql = re.sub(rf"\b{name}\b", stored, sql)
    try:
      cursor = self.db.execute(sql, parameters)
    except sqlite3.OperationalError as error:
      if "no such table" in str(error):
        raise NotFound(self._not_found(sql)) from error
      raise
    # The store asks for no order, so it must not rely on SQLite's.
    found = [_bigquery_row(_with_times(row)) for row in cursor][::-1]
    return SimpleNamespace(
        result=lambda: iter(found), num_dml_affected_rows=cursor.rowcount
    )

  def tables(self):
    found = self.db.execute("SELECT name FROM sqlite_master ORDER BY name")
    return [row["name"].rsplit(".", 1)[1] for row in found]

  def _not_found(self, sql):
    """BigQuery's words for the first missing table by name, not by place."""
    paths = set(re.findall(r"`([^`]+)`", sql))
    known = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master")}
    dataset, table = min(paths - known).rsplit(".", 1)
    return _not_found(f"{dataset.replace('.', ':')}.{table}")

  def insert_rows_json(self, table, rows, row_ids=None):
    self.inserts.append((table, rows, row_ids))
    if self.insert_errors:
      return self.insert_errors
    times = (
        "failure_time",
        "diagnosed_at",
        "session_time",
        "checked_at",
        "created_at",
    )
    for row in rows:
      row = {k: _micros(v) if k in times else v for k, v in row.items()}
      names = ", ".join(row)
      marks = ", ".join(f":{name}" for name in row)
      self.db.execute(f"INSERT INTO `{table}` ({names}) VALUES ({marks})", row)
    return []

  def get_table(self, path):
    found = self.db.execute(f"SELECT * FROM `{path}` LIMIT 0")
    return SimpleNamespace(
        schema=[SimpleNamespace(name=c[0]) for c in found.description]
    )

  def rows(self, name):
    found = self.db.execute(f"SELECT * FROM `test-project.analytics.{name}`")
    return [dict(row) for row in found]


@pytest.fixture
def bq():
  return FakeBigQuery()


@pytest.fixture
def client(bq):
  return Client("test-project", "analytics", verify_schema=False, bq_client=bq)


def _stop_clock(monkeypatch, now):
  """Makes ``now`` the time of every call to the store."""

  class AnyDatetime(type):

    def __instancecheck__(cls, value):
      return isinstance(value, datetime)

  class Clock(datetime, metaclass=AnyDatetime):

    @classmethod
    def now(cls, tz=None):
      return now

  monkeypatch.setattr(issue_store, "datetime", Clock)


def _summary(bq):
  rows = bq.rows("agent_issues_summary")
  for row in rows:
    for name in ("first_seen", "last_seen"):
      if row[name] is not None:
        row[name] = _EPOCH + timedelta(microseconds=row[name])
  return rows


def _evidence(bq):
  return bq.rows("agent_issue_evidence")


def _failed_call(session_id="s1", tool="fetch", **fields):
  """A run whose last tool call failed; the failure is on span ``tool-5``."""
  session = Session(session_id).start()
  session.tool(tool, {"url": "x"}, ERROR, error=True).answer(ANSWER)
  for row in session.rows:
    row.update(fields)
  return session.rows


def _bigquery_row(row):
  return bigquery.table.Row(
      tuple(row.values()), {name: i for i, name in enumerate(row)}
  )


def _judge(**reply):
  reply = {
      "excluded": "",
      "primary_category": "tool blockers",
      "first_error_step": 1,
      "target_kind": "span",
      "confidence": "clear",
      "runner_up": "",
      "evidence_quote": ERROR,
      "rationale": "The page was never read.",
      **reply,
  }
  return CallableJudgeBackend(
      lambda system, prompt, schema: json.dumps(reply), model_id="fake"
  )


def _shift(rows, ended):
  """Moves the rows so that the failing row is logged at ``ended``."""
  failing = next(r for r in rows if r["event_type"] == "TOOL_ERROR")
  delta = ended - failing["timestamp"]
  return [{**r, "timestamp": r["timestamp"] + delta} for r in rows]


def _session(
    session_id="s1",
    *,
    user="alice",
    root="support",
    scope=TraceScope(),
    failed_at=DAY_1,
    tool="fetch",
    rows=None,
    diagnosis=None,
    judge=None,
    context_applied=False,
    diagnosed_at=None,
):
  """A diagnosed session. By default the rules and the judge agree."""
  if rows is None:
    rows = _shift(_failed_call(session_id, tool), failed_at)
  if diagnosis is None:
    diagnosis = diagnose_failed_session(rows, judge or _judge())
  return DiagnosedSession(
      diagnosis,
      rows,
      TraceIdentity(session_id, user, root),
      scope,
      context_applied,
      diagnosed_at,
  )


def _long_evidence(session_id, length):
  """A diagnosed session whose rule gave ``length`` accented letters."""
  session = _session(session_id)
  engine = dataclasses.replace(session.diagnosis.engine, evidence="é" * length)
  diagnosis = combine_diagnosis([engine], session.diagnosis.judge)
  return dataclasses.replace(session, diagnosis=diagnosis)


def _change(session, **label):
  """The session with other values on the judge's label and the diagnosis."""
  judge = session.diagnosis.judge
  judge = dataclasses.replace(
      judge, label=dataclasses.replace(judge.label, **label)
  )
  diagnosis = combine_diagnosis([session.diagnosis.engine], judge)
  return dataclasses.replace(session, diagnosis=diagnosis)


class TestAcceptanceCriteria:
  """The issue's criteria, in its order. The last is this file: no network."""

  def test_three_sessions_over_two_runs_and_a_repeat_count_three(
      self, bq, client
  ):
    record_diagnoses(client, [_session("s1"), _session("s2")])
    third = _session("s3", failed_at=DAY_1 + timedelta(days=7))
    record_diagnoses(client, [third])
    (recorded,) = record_diagnoses(client, [third])
    assert len(_evidence(bq)) == 4

    issue_id = create_issue(client, recorded.fields)

    (issue,) = _summary(bq)
    assert issue["issue_id"] == issue_id
    assert issue["session_count"] == 3
    assert issue["first_seen"] == DAY_1
    assert issue["last_seen"] == DAY_1 + timedelta(days=7)

  def test_an_older_failure_moves_first_seen_back_to_its_time(self, bq, client):
    record_diagnoses(client, [_session("s1")])
    create_issue(client, FETCH)
    older = DAY_1 - timedelta(days=30)
    record_diagnoses(client, [_session("s2", failed_at=older)])
    (issue,) = _summary(bq)
    assert (issue["first_seen"], issue["last_seen"]) == (older, DAY_1)
    assert issue["session_count"] == 2

  def test_two_users_with_one_session_id_are_two_sessions(self, bq, client):
    record_diagnoses(
        client, [_session("s1", user="alice"), _session("s1", user="bob")]
    )
    create_issue(client, FETCH)
    assert _summary(bq)[0]["session_count"] == 2

  def test_a_run_without_an_experiment_cannot_replace_another_runs(
      self, bq, client
  ):
    named = TraceScope("exp-a", {"run": "v1"})
    unnamed = TraceScope(None, {"run": "v1"})
    ours = _session(scope=named, diagnosed_at=DAY_1)
    record_diagnoses(client, [ours])
    rows = [
        {
            **r,
            "attributes": {
                "root_agent_name": "support",
                "custom_tags": {"run": "v1"},
            },
        }
        for r in _failed_call(tool="search")
    ]
    later = DAY_1 + timedelta(hours=1)
    theirs = _session(
        rows=list(ours.session_events) + _shift(rows, later),
        diagnosis=diagnose_failed_session(_shift(rows, later), _judge()),
        scope=named,
        diagnosed_at=later,
    )
    with pytest.raises(ValueError, match="another experiment_id"):
      record_diagnoses(client, [theirs])
    record_diagnoses(
        client,
        [
            dataclasses.replace(
                theirs, session_events=_shift(rows, later), scope=unnamed
            )
        ],
    )
    create_issue(client, FETCH)
    create_issue(client, dataclasses.replace(FETCH, tool="search"))
    counts = {i["tool"]: i["session_count"] for i in _summary(bq)}
    assert counts == {"fetch": 1, "search": 1}

  def test_anchors_that_disagree_stay_waiting(self, bq, client):
    rows = _shift(
        Session("s1")
        .start()
        .tool("search", {"q": "a"}, "nothing was found")
        .tool("fetch", {"url": "x"}, ERROR, error=True)
        .answer(ANSWER)
        .rows,
        DAY_1,
    )
    session = _session(rows=rows, judge=_judge())
    assert session.diagnosis.accepted
    assert session.diagnosis.anchors_agree is False
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.match_status == "waiting"
    assert recorded.match_reason == "anchors_disagree"
    assert recorded.fields is None
    create_issue(client, FETCH)
    create_issue(client, dataclasses.replace(FETCH, tool="search"))
    assert [i["session_count"] for i in _summary(bq)] == [0, 0]

  def test_none_and_unknown_tools_never_share_an_issue(self, bq, client):
    base = _session("on-no-tool")
    # The same rule and category on a row that is not a tool call, and on a
    # span that no row has.
    span = base.session_events[-1]["span_id"]
    engine = dataclasses.replace(base.diagnosis.engine, span_id=span)
    label = dataclasses.replace(base.diagnosis.judge.label, span_id=span)
    judge = dataclasses.replace(base.diagnosis.judge, label=label)
    none = dataclasses.replace(
        base, diagnosis=combine_diagnosis([engine], judge)
    )
    rows = _shift(_failed_call("lost"), DAY_1)
    lost = _session("lost", rows=rows)
    lost = dataclasses.replace(
        lost, session_events=[r for r in rows if r["span_id"] != "tool-5"]
    )
    recorded = record_diagnoses(client, [none, lost])
    assert [r["tool_status"] for r in _evidence(bq)] == ["none", "unknown"]
    assert [r["tool"] for r in _evidence(bq)] == [None, None]
    assert recorded[0].fields == NO_TOOL
    assert recorded[1].fields is None
    assert recorded[1].match_reason == "tool_unknown"

    create_issue(client, NO_TOOL)
    create_issue(client, dataclasses.replace(NO_TOOL, tool="unknown"))
    counts = {i["tool"]: i["session_count"] for i in _summary(bq)}
    assert counts == {None: 1, "unknown": 0}

  def test_creating_an_issue_twice_gives_one_row(self, bq, client):
    record_diagnoses(client, [_session()])
    first = create_issue(client, FETCH, title="Fetch fails")
    second = create_issue(client, FETCH, title="A new title")
    assert first == second
    assert len(bq.rows("agent_issues")) == 1
    (issue,) = _summary(bq)
    assert (issue["title"], issue["session_count"]) == ("Fetch fails", 1)


class TestSummaryView:

  def test_two_writers_at_once_still_give_one_row(self, bq, client):
    record_diagnoses(client, [_session("s1"), _session("s2")])
    create_issue(client, FETCH, title="First")
    # Both inserts can pass NOT EXISTS, so the table can hold the ID twice.
    table = "`test-project.analytics.agent_issues`"
    bq.db.execute(f"INSERT INTO {table} SELECT * FROM {table}")
    bq.db.execute(
        f"UPDATE {table} SET title = 'Second', created_at = created_at + 1"
        " WHERE rowid = 2"
    )
    (issue,) = _summary(bq)
    assert (issue["title"], issue["session_count"]) == ("First", 2)

  def test_a_new_title_in_the_table_keeps_the_id(self, bq, client):
    issue_id = create_issue(client, FETCH)
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issues` SET title = 'x'"
    )
    (issue,) = _summary(bq)
    assert (issue["issue_id"], issue["title"]) == (issue_id, "x")

  def test_an_issue_id_is_pinned(self, client):
    # The SHA-256 of ["support","tool blockers","TB-UNRECOVERED","fetch"].
    assert create_issue(client, FETCH) == (
        "v1:9d4625d9835edd5e05521179a6fdda8c547c4c5c80afdf12b150cb75315779dd"
    )

  def test_the_newest_diagnosis_counts_even_when_it_cannot_match(
      self, bq, client
  ):
    old = _session(diagnosed_at=DAY_1)
    record_diagnoses(client, [old])
    create_issue(client, FETCH)
    assert _summary(bq)[0]["session_count"] == 1

    unsure = combine_diagnosis([old.diagnosis.engine], None)
    newer = DAY_1 + timedelta(hours=1)
    record_diagnoses(
        client,
        [dataclasses.replace(old, diagnosis=unsure, diagnosed_at=newer)],
    )
    (issue,) = _summary(bq)
    assert (issue["session_count"], issue["first_seen"]) == (0, None)

  def test_recording_an_old_diagnosis_late_does_not_replace_the_newest(
      self, bq, client
  ):
    current = _session(diagnosed_at=DAY_1)
    record_diagnoses(client, [current])
    unsure = combine_diagnosis([current.diagnosis.engine], None)
    older = DAY_1 - timedelta(hours=1)
    record_diagnoses(
        client,
        [dataclasses.replace(current, diagnosis=unsure, diagnosed_at=older)],
    )
    create_issue(client, FETCH)
    assert _summary(bq)[0]["session_count"] == 1

  @pytest.mark.parametrize("waiting_first", [True, False])
  def test_on_equal_times_the_row_stored_last_counts(
      self, bq, client, monkeypatch, waiting_first
  ):
    clock = [DAY_1]

    class Clock(datetime):

      @classmethod
      def now(cls, tz=None):
        clock[0] += timedelta(seconds=1)
        return clock[0]

    monkeypatch.setattr(issue_store, "datetime", Clock)
    matching = _session(diagnosed_at=Clock.fromisoformat(DAY_1.isoformat()))
    waiting = dataclasses.replace(
        matching, diagnosis=combine_diagnosis([matching.diagnosis.engine], None)
    )
    pair = [waiting, matching] if waiting_first else [matching, waiting]
    for session in pair:
      record_diagnoses(client, [session])
    create_issue(client, FETCH)
    assert _summary(bq)[0]["session_count"] == (1 if waiting_first else 0)

  @pytest.mark.parametrize(
      "other",
      [
          {"root_agent_name": "billing"},
          {"failure_category": "finalization"},
          {"rule_id": "TB-ABORT"},
          {"tool": "search"},
          {"tool": "Fetch"},
          {"tool": None},
      ],
  )
  def test_every_field_must_be_equal(self, bq, client, other):
    record_diagnoses(client, [_session()])
    create_issue(client, dataclasses.replace(FETCH, **other))
    assert _summary(bq)[0]["session_count"] == 0

  def test_an_issue_can_come_before_any_evidence(self, bq, client):
    create_issue(client, FETCH)
    (issue,) = _summary(bq)
    assert (issue["session_count"], issue["last_seen"]) == (0, None)


class TestWhatMatches:

  def test_a_failure_after_the_last_step_is_on_no_tool(self, bq, client):
    session = Session("s1").start().tool("fetch", {"url": "x"}, "a page")
    session.add("AGENT_COMPLETED").add("INVOCATION_COMPLETED")
    rows = [r for r in session.rows if r["event_type"] != "LLM_RESPONSE"]
    judge = _judge(
        primary_category="finalization",
        first_error_step=None,
        target_kind="gap_after_span",
        evidence_quote="What is the mean rainfall?",
    )
    (recorded,) = record_diagnoses(client, [_session(rows=rows, judge=judge)])
    assert recorded.fields == MatchingFields(
        "support", "finalization", "FIN-NO-ANSWER", None
    )
    (row,) = _evidence(bq)
    assert row["failure_time"] == _micros(rows[-1]["timestamp"])

  def test_the_judges_target_kind_does_not_split_a_failed_call(
      self, bq, client
  ):
    # The rule blames the call. One judge puts the failure in the gap after it.
    sessions = [_session("s1"), _session("s2", judge=_judge(target_kind=GAP))]
    kinds = [session.diagnosis.target_kind for session in sessions]
    assert kinds == ["span", GAP]
    assert {s.diagnosis.engine.target_kind for s in sessions} == {"span"}
    recorded = record_diagnoses(client, sessions)
    assert [r.fields for r in recorded] == [FETCH, FETCH]
    create_issue(client, FETCH)
    (issue,) = _summary(bq)
    assert issue["session_count"] == 2
    # Both failed when the call ended, not when the run did.
    assert issue["first_seen"] == issue["last_seen"] == DAY_1

  def test_the_judges_target_kind_does_not_split_a_missing_answer(
      self, bq, client
  ):
    # The rule blames the gap after the call, which itself went well.
    sessions = []
    for session_id, kind in (("s1", "span"), ("s2", GAP)):
      run = Session(session_id).start().tool("fetch", {"url": "x"}, "a page")
      run.add("AGENT_COMPLETED").add("INVOCATION_COMPLETED")
      rows = [r for r in run.rows if r["event_type"] != "LLM_RESPONSE"]
      judge = _judge(
          primary_category="finalization",
          target_kind=kind,
          evidence_quote="What is the mean rainfall?",
      )
      sessions.append(_session(session_id, rows=rows, judge=judge))
    assert {s.diagnosis.engine.target_kind for s in sessions} == {GAP}
    assert len({s.diagnosis.span_id for s in sessions}) == 1
    recorded = record_diagnoses(client, sessions)
    expected = MatchingFields("support", "finalization", "FIN-NO-ANSWER", None)
    assert [r.fields for r in recorded] == [expected, expected]
    ended = _micros(sessions[0].session_events[-1]["timestamp"])
    assert {row["failure_time"] for row in _evidence(bq)} == {ended}

  def test_calls_that_share_a_span_leave_the_tool_unknown(self, client):
    rows = _shift(
        Session("s1")
        .start()
        .tool("search", {"q": "a"}, "nothing was found", span_id="shared")
        .tool("fetch", {"url": "x"}, ERROR, error=True, span_id="shared")
        .answer(ANSWER)
        .rows,
        DAY_1,
    )
    session = _session(rows=rows, judge=_judge(first_error_step=2))
    assert session.diagnosis.anchors_agree is True
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.match_reason == "tool_unknown"

  def test_a_step_the_rows_do_not_have_is_unknown(self, client):
    session = _change(_session(), step_index=7)
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.match_reason == "tool_unknown"

  def test_a_span_of_another_trace_is_not_the_step(self, client):
    session = _session()
    rows = [{**r, "trace_id": "trace-2"} for r in session.session_events]
    session = dataclasses.replace(session, session_events=rows)
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.match_reason == "tool_unknown"

  @pytest.mark.parametrize("tool", [None, "", "none"])
  def test_a_call_without_a_tool_name_is_unknown(self, client, tool):
    (recorded,) = record_diagnoses(client, [_session(tool=tool)])
    assert recorded.match_reason == "tool_unknown"

  @pytest.mark.parametrize("root", [None, "", " "])
  def test_a_missing_root_agent_waits(self, client, root):
    (recorded,) = record_diagnoses(client, [_session(root=root)])
    assert recorded.match_status == "waiting"
    assert recorded.match_reason == "root_agent_unknown"

  def test_unaccepted_diagnoses_wait_with_their_outcome(self, bq, client):
    base = _session("s1")
    engine, judge = base.diagnosis.engine, base.diagnosis.judge
    label = dataclasses.replace(judge.label, failure_category="finalization")
    other = dataclasses.replace(judge, label=label)
    for i, diagnosis in enumerate(
        [
            combine_diagnosis([engine], other),
            combine_diagnosis([engine], None),
            combine_diagnosis([], judge),
            combine_diagnosis([], None, session_id="s1"),
        ]
    ):
      record_diagnoses(
          client,
          [
              dataclasses.replace(
                  base,
                  diagnosis=diagnosis,
                  identity=TraceIdentity("s1", str(i), "support"),
              )
          ],
      )
    rows = _evidence(bq)
    assert {r["match_status"] for r in rows} == {"waiting"}
    assert [r["match_reason"] for r in rows] == [
        "disagreed",
        "engine_only",
        "judge_only",
        "none",
    ]
    assert {r["tool_status"] for r in rows} == {None}

  def test_an_agent_or_rule_called_none_is_a_name(self, bq, client):
    base = _session(root="none")
    engine = dataclasses.replace(base.diagnosis.engine, rule_id="null")
    session = dataclasses.replace(
        base, diagnosis=combine_diagnosis([engine], base.diagnosis.judge)
    )
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.fields == MatchingFields(
        "none", "tool blockers", "null", "fetch"
    )
    create_issue(client, recorded.fields)
    assert _summary(bq)[0]["session_count"] == 1

  def test_a_blank_rule_id_waits_and_the_batch_goes_on(self, bq, client):
    base = _session("s1")
    engine = dataclasses.replace(base.diagnosis.engine, rule_id="   ")
    blank = dataclasses.replace(
        base, diagnosis=combine_diagnosis([engine], base.diagnosis.judge)
    )
    recorded = record_diagnoses(client, [blank, _session("s2")])
    assert [r.match_status for r in recorded] == ["waiting", "matchable"]
    assert recorded[0].match_reason == "rule_unknown"
    assert len(_evidence(bq)) == 2

  @pytest.mark.parametrize("kind", ["span", GAP])
  def test_an_accepted_diagnosis_without_a_rule_waits(self, bq, client, kind):
    # Only a diagnosis built by hand can be like this.
    base = _session("s1")
    by_hand = dataclasses.replace(base.diagnosis, engine=None, target_kind=kind)
    assert by_hand.accepted and by_hand.anchors_agree
    recorded = record_diagnoses(
        client,
        [dataclasses.replace(base, diagnosis=by_hand), _session("s2")],
    )
    assert [r.match_status for r in recorded] == ["waiting", "matchable"]
    assert recorded[0].match_reason == "rule_unknown"
    assert recorded[0].fields is None
    assert _evidence(bq)[0]["rule_id"] is None

  def test_an_excluded_session_is_not_waiting(self, client):
    rows = _shift(_failed_call(), DAY_1)
    diagnosis = diagnose_failed_session(
        rows, _judge(excluded="gold_wrong"), exclusions=["gold_wrong"]
    )
    (recorded,) = record_diagnoses(
        client, [_session(rows=rows, diagnosis=diagnosis)]
    )
    assert recorded.match_status == "excluded"
    assert recorded.match_reason == "gold_wrong"


class TestEvidenceRow:

  def test_identity_key_is_the_categorical_results_one(self, bq, client):
    identity = TraceIdentity("s1", "alice", "support")
    scopes = [TraceScope(), TraceScope("exp", {"run": "v1"})]
    record_diagnoses(client, [_session(scope=scope) for scope in scopes])
    keys = []
    for scope in scopes:
      result = CategoricalSessionResult(
          session_id="s1",
          identity=identity,
          scope=scope,
          metrics=[CategoricalMetricResult(metric_name="tone")],
      )
      config = _make_config()
      report = build_categorical_report("d", [result], config)
      (row,) = flatten_results_to_rows(report, config, "endpoint")
      keys.append((row["identity_key"], row["scope_key"]))
    stored = [(r["identity_key"], r["scope_key"]) for r in _evidence(bq)]
    assert stored == keys
    assert len(set(stored)) == 2

  def test_evidence_text_is_stored_without_private_input(self, bq, client):
    record_diagnoses(client, [_session()])
    (row,) = _evidence(bq)
    assert ERROR in row["rule_evidence"]
    assert row["rationale"] == "The page was never read."
    assert row["quote"] == ERROR
    assert not row["context_applied"]

  def test_private_input_leaves_all_text_out(self, bq, client):
    session = _session(context_applied=True)
    (recorded,) = record_diagnoses(client, [session])
    create_issue(client, recorded.fields)
    (row,) = _evidence(bq)
    assert row["context_applied"]
    assert row["rule_evidence"] is row["rationale"] is row["quote"] is None
    for text in (ERROR, "never read", ANSWER):
      assert text not in json.dumps([_evidence(bq), bq.rows("agent_issues")])

  def test_a_diagnosis_that_shows_private_input_overrides_the_caller(
      self, bq, client
  ):
    base = _session()
    quoted = _change(base, quote_location="context")
    ruled = dataclasses.replace(
        base,
        identity=TraceIdentity("s1", "bob", "support"),
        diagnosis=combine_diagnosis(
            [
                dataclasses.replace(
                    base.diagnosis.engine, rule_id="FIN-IN-ANSWER"
                )
            ],
            base.diagnosis.judge,
        ),
    )
    record_diagnoses(client, [quoted, ruled])
    for row in _evidence(bq):
      assert row["context_applied"]
      assert row["rule_evidence"] is row["rationale"] is row["quote"] is None

  @pytest.mark.parametrize(
      "given", [{"reference_answer": "42.5"}, {"context": {"rubric": "42.5"}}]
  )
  def test_text_is_left_out_when_the_diagnosis_used_private_input(
      self, bq, client, given
  ):
    # The rule that fired and the quote show nothing; the rationale does.
    rows = _shift(_failed_call(), DAY_1)
    judge = _judge(rationale="It should have answered 42.5.")
    diagnosis = diagnose_failed_session(rows, judge, **given)
    assert diagnosis.engine.rule_id == "TB-UNRECOVERED"
    assert diagnosis.judge.label.quote_location not in ("reference", "context")
    record_diagnoses(client, [_session(rows=rows, diagnosis=diagnosis)])
    (row,) = _evidence(bq)
    assert row["match_status"] == "matchable"
    assert row["context_applied"]
    assert "42.5" not in json.dumps(row)

  def test_a_secondary_reference_rule_leaves_the_text_out(self, bq, client):
    base = _session()
    second = dataclasses.replace(
        base.diagnosis.engine,
        rule_id="FIN-SEEN-NOT-REPORTED",
        failure_category="finalization",
    )
    diagnosis = combine_diagnosis(
        [base.diagnosis.engine, second], base.diagnosis.judge
    )
    assert diagnosis.engine.rule_id == "TB-UNRECOVERED"
    record_diagnoses(client, [dataclasses.replace(base, diagnosis=diagnosis)])
    (row,) = _evidence(bq)
    assert row["context_applied"] and row["rationale"] is None

  @pytest.mark.parametrize(
      "logged",
      [
          "2026-03-01T14:00:00+02:00",
          "2026-03-01T12:00:00Z",
          datetime(2026, 3, 1, 12),
          datetime(2026, 3, 1, 7, tzinfo=timezone(timedelta(hours=-5))),
      ],
  )
  def test_failure_time_is_utc(self, client, bq, logged):
    session = _session()
    rows = [
        {**r, "timestamp": logged} if r["event_type"] == "TOOL_ERROR" else r
        for r in session.session_events
    ]
    record_diagnoses(
        client, [dataclasses.replace(session, session_events=rows)]
    )
    assert bq.inserts[0][1][0]["failure_time"] == "2026-03-01T12:00:00+00:00"

  def test_app_name_is_kept(self, bq, client):
    rows = _shift(
        _failed_call(
            attributes=json.dumps(
                {"root_agent_name": "support", "adk": {"app_name": "shop"}}
            )
        ),
        DAY_1,
    )
    record_diagnoses(client, [_session(rows=rows), _session("s2")])
    assert [r["app_name"] for r in _evidence(bq)] == ["shop", None]


class TestRefusals:

  @pytest.mark.parametrize(
      "fields",
      [
          {"user_id": "bob"},
          {"attributes": {"root_agent_name": "billing"}},
          {
              "attributes": {
                  "root_agent_name": "support",
                  "experiment_id": "exp-2",
              }
          },
          {
              "attributes": {
                  "root_agent_name": "support",
                  "experiment_id": "exp-1",
                  "custom_tags": {"run": "v2"},
              }
          },
      ],
  )
  def test_rows_of_another_identity_or_run(self, bq, client, fields):
    session = _session(scope=TraceScope("exp-1", {"run": "v1"}))
    rows = [{**r, **fields} for r in session.session_events]
    with pytest.raises(ValueError, match="values redacted"):
      record_diagnoses(
          client,
          [_session("s0"), dataclasses.replace(session, session_events=rows)],
      )
    assert not bq.queries and not bq.inserts

  @pytest.mark.parametrize("as_text", [False, True])
  @pytest.mark.parametrize(
      "row, attributes",
      [
          ({"user_id": None}, {}),
          ({"user_id": ""}, {}),
          ({"user_id": "none"}, {}),
          ({"user_id": 7}, {}),
          ({"session_id": None}, {}),
          ({}, {"root_agent_name": None}),
          ({}, {"root_agent_name": ""}),
          ({}, {"root_agent_name": "none"}),
          ({}, {"experiment_id": ""}),
          ({}, {"experiment_id": "none"}),
          ({}, {"experiment_id": 1}),
          # Tags without an experiment are a scope of their own.
          ({}, {"custom_tags": {"run": "v1"}}),
          ({}, {"experiment_id": None, "custom_tags": {"run": "v1"}}),
          ({}, {"experiment_id": "exp-1", "custom_tags": []}),
          ({}, {"experiment_id": "exp-1", "custom_tags": ""}),
          ({}, {"experiment_id": "exp-1", "custom_tags": 0}),
          ({}, {"experiment_id": "exp-1", "custom_tags": False}),
      ],
  )
  def test_one_row_of_another_trace(self, bq, client, row, attributes, as_text):
    attributes = {"root_agent_name": "support", **attributes}
    session = _session(scope=TraceScope("exp-1", {"run": "v1"}))
    rows = list(session.session_events)
    rows[1] = {
        **rows[1],
        **row,
        "attributes": json.dumps(attributes) if as_text else attributes,
    }
    with pytest.raises(ValueError) as refused:
      record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )
    assert "v1" not in str(refused.value)
    assert not bq.queries and not bq.inserts

  @pytest.mark.parametrize(
      "fields",
      [
          {"attributes": {}},
          {"attributes": None},
          {"attributes": "null"},
          {"attributes_type": None},
          {
              "attributes": {
                  "experiment_id": "exp-1",
                  "custom_tags": {"run": "v1"},
              }
          },
      ],
  )
  def test_a_row_without_a_root_agent_belongs_to_no_named_agent(
      self, bq, client, fields
  ):
    session = _session(scope=TraceScope("exp-1", {"run": "v1"}))
    rows = list(session.session_events)
    rows[1] = {**rows[1], **fields}
    with pytest.raises(ValueError, match="another root_agent_name"):
      record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )
    assert not bq.queries and not bq.inserts

  def test_columns_that_were_not_selected_are_not_compared(self, client):
    session = _session(scope=TraceScope("exp-1", {"run": "v1"}))
    for row in session.session_events:
      assert not {"user_id", "attributes", "attributes_type"} & set(row)
    (recorded,) = record_diagnoses(client, [session])
    assert recorded.match_status == "matchable"

  @pytest.mark.parametrize(
      "name, fields",
      [
          ("session_id", {"session_id": "s2"}),
          ("user_id", {"user_id": "bob"}),
          ("root_agent_name", {"attributes": {"root_agent_name": "billing"}}),
          ("root_agent_name", {"attributes": {}}),
          ("root_agent_name", {"attributes_type": None}),
      ],
  )
  def test_bigquery_rows_of_another_identity(self, bq, client, name, fields):
    session = _session()
    rows = [_bigquery_row(r) for r in session.session_events]
    rows[1] = _bigquery_row({**session.session_events[1], **fields})
    with pytest.raises(ValueError, match=f"another {name}"):
      record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )
    assert not bq.queries and not bq.inserts

  @pytest.mark.parametrize(
      "fields",
      [
          {},
          {
              "user_id": "alice",
              "attributes": {"root_agent_name": "support"},
              "attributes_type": "object",
          },
      ],
  )
  def test_bigquery_rows_of_the_same_identity_pass(self, client, fields):
    session = _session()
    rows = [_bigquery_row({**r, **fields}) for r in session.session_events]
    (recorded,) = record_diagnoses(
        client, [dataclasses.replace(session, session_events=rows)]
    )
    assert recorded.match_status == "matchable"

  def test_a_row_without_a_session_id_is_refused(self, bq, client):
    session = _session()
    rows = list(session.session_events)
    rows[1] = {k: v for k, v in rows[1].items() if k != "session_id"}
    with pytest.raises(ValueError, match="another session_id"):
      record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )
    assert not bq.queries and not bq.inserts

  @pytest.mark.parametrize("attributes", ["[1, 2]", '"text"', "{", [1]])
  def test_attributes_that_are_not_an_object(self, client, attributes):
    rows = list(_session().session_events)
    rows[0] = {**rows[0], "attributes": attributes}
    with pytest.raises(ValueError, match="must be a JSON object"):
      record_diagnoses(
          client, [_session(rows=rows, diagnosis=_session().diagnosis)]
      )

  def test_a_json_string_bigquery_reports_as_a_string(self, client):
    rows = list(_session().session_events)
    rows[0] = {**rows[0], "attributes": "{}", "attributes_type": "string"}
    with pytest.raises(ValueError, match="must be a JSON object"):
      record_diagnoses(client, [_session(rows=rows)])

  @pytest.mark.parametrize("last", [True, False])
  def test_a_foreign_row_with_a_repeated_event_id(self, client, last):
    session = _session()
    rows = [
        {**r, "event_id": f"e{i}"} for i, r in enumerate(session.session_events)
    ]
    foreign = {**rows[1], "user_id": "bob"}
    rows = rows + [foreign] if last else [foreign] + rows
    with pytest.raises(ValueError, match="another user_id"):
      record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )

  def test_rows_shared_by_every_run_pass(self, client):
    session = _session(scope=TraceScope("exp-1", {"run": "v1"}))
    shared = [
        {},
        {"experiment_id": None},
        {"experiment_id": None, "custom_tags": None},
        {"custom_tags": {}},
        {"experiment_id": "exp-1"},
    ]
    for attributes in shared:
      rows = [
          {
              **r,
              "user_id": "alice",
              "attributes": {"root_agent_name": "support", **attributes},
          }
          for r in session.session_events
      ]
      (recorded,) = record_diagnoses(
          client, [dataclasses.replace(session, session_events=rows)]
      )
      assert recorded.match_status == "matchable"

  @pytest.mark.parametrize("attributes", [{"root_agent_name": None}, {}, None])
  def test_a_trace_without_a_user_or_agent_takes_its_own_rows(
      self, client, attributes
  ):
    rows = [
        {**r, "user_id": None, "attributes": attributes}
        for r in _session().session_events
    ]
    (recorded,) = record_diagnoses(
        client, [_session(rows=rows, user=None, root=None)]
    )
    assert recorded.match_reason == "root_agent_unknown"

  def test_rows_of_the_same_identity_and_run_pass(self, client):
    attributes = {
        "root_agent_name": "support",
        "experiment_id": "exp-1",
        "custom_tags": {"run": "v1"},
    }
    rows = _shift(_failed_call(user_id="alice", attributes=attributes), DAY_1)
    scope = TraceScope("exp-1", {"run": "v1"})
    (recorded,) = record_diagnoses(client, [_session(rows=rows, scope=scope)])
    assert recorded.match_status == "matchable"

  def test_another_session(self, client):
    session = dataclasses.replace(
        _session("s1"), identity=TraceIdentity("s2", "alice", "support")
    )
    with pytest.raises(ValueError, match="must name one session"):
      record_diagnoses(client, [session])

  @pytest.mark.parametrize(
      "change",
      [{"scope": None}, {"identity": None}, {"context_applied": None}],
  )
  def test_missing_provenance(self, client, change):
    with pytest.raises(TypeError):
      record_diagnoses(client, [dataclasses.replace(_session(), **change)])

  def test_times_that_cannot_be_ordered(self, client):
    for value in (0, "", "2026-03-01"):
      with pytest.raises(TypeError, match="diagnosed_at"):
        record_diagnoses(client, [_session(diagnosed_at=value)])
    with pytest.raises(ValueError, match="time zone"):
      record_diagnoses(client, [_session(diagnosed_at=datetime(2026, 3, 1))])
    with pytest.raises(ValueError, match="same time"):
      record_diagnoses(client, [_session(), _session()])
    untimed = [{**r, "timestamp": None} for r in _session().session_events]
    with pytest.raises(ValueError, match="timestamp"):
      record_diagnoses(client, [_session(rows=untimed)])

  @pytest.mark.parametrize(
      "change",
      [
          {"tool": " "},
          {"tool": "none"},
          {"rule_id": None},
          {"root_agent_name": ""},
          {"failure_category": "unknown"},
      ],
  )
  def test_fields_that_no_diagnosis_can_match(self, change):
    with pytest.raises(ValueError):
      dataclasses.replace(FETCH, **change)

  @pytest.mark.parametrize("text", [{"title": " "}, {"definition": ""}])
  def test_blank_issue_text(self, bq, client, text):
    with pytest.raises(ValueError):
      create_issue(client, FETCH, **text)
    assert not bq.queries


class TestStatements:

  def test_values_are_parameters_and_never_sql(self, bq, client):
    nasty = "x'; DROP TABLE `t`; -- {project} \\"
    fields = dataclasses.replace(FETCH, root_agent_name=nasty, tool=nasty)
    record_diagnoses(client, [_session(root=nasty, tool=nasty)])
    create_issue(client, fields, title=nasty, definition=nasty)
    assert all("DROP" not in sql for sql, _ in bq.queries)
    (issue,) = _summary(bq)
    assert issue["title"] == issue["definition"] == issue["tool"] == nasty
    assert issue["session_count"] == 1

  def test_rows_are_only_ever_added(self, bq, client):
    record_diagnoses(client, [_session()])
    before = _evidence(bq)
    create_issue(client, FETCH)
    record_diagnoses(client, [_session()])
    assert _evidence(bq)[0] == before[0]
    for sql, _ in bq.queries:
      assert not re.search(r"\b(UPDATE|DELETE|MERGE|TRUNCATE|DROP)\b", sql)
      assert sql.startswith(
          (
              "CREATE TABLE IF NOT EXISTS `test-project.analytics.",
              "CREATE VIEW IF NOT EXISTS `test-project.analytics.agent_issues_",
              "INSERT INTO `test-project.analytics.agent_issues` ",
          )
      )

  def test_a_retry_of_one_diagnosis_has_the_same_insert_id(self, bq, client):
    session = _session(diagnosed_at=DAY_1)
    record_diagnoses(client, [session])
    record_diagnoses(client, [session])
    record_diagnoses(
        client,
        [dataclasses.replace(session, diagnosed_at=DAY_1 + timedelta(hours=1))],
    )
    ids = [row_ids for _, _, row_ids in bq.inserts]
    assert ids[0] == ids[1] != ids[2]
    assert ids[0] == [bq.inserts[0][1][0]["evidence_id"]]
    # BigQuery drops the repeat at best effort. Stored twice, it counts once.
    create_issue(client, FETCH)
    assert _summary(bq)[0]["session_count"] == 1

  def test_recording_creates_the_view_too(self, bq, client):
    record_diagnoses(client, [_session()])
    assert _summary(bq) == []

  def test_names_that_are_not_ids_are_never_sent(self, bq):
    for names in ({"project_id": "p`; x"}, {"dataset_id": "d.t` --"}):
      wrapper = SimpleNamespace(
          **{"project_id": "test-project", "dataset_id": "analytics", **names},
          bq_client=bq,
      )
      with pytest.raises(ValueError, match="_id must be one"):
        create_issue(wrapper, FETCH)
      with pytest.raises(ValueError, match="_id must be one"):
        record_diagnoses(wrapper, [_session()])
    assert not bq.queries and not bq.inserts

  def test_jobs_carry_the_sdk_label(self, bq, client):
    create_issue(client, FETCH)
    assert {c.labels["sdk_feature"] for _, c in bq.queries} == {"issue-store"}

  def test_large_batches_are_split_and_errors_raise(
      self, bq, client, monkeypatch
  ):
    monkeypatch.setattr(issue_store, "_INSERT_BATCH_ROWS", 2)
    record_diagnoses(client, [_session(f"s{i}") for i in range(5)])
    assert [len(rows) for _, rows, _ in bq.inserts] == [2, 2, 1]
    bq.insert_errors = [{"index": 0, "errors": [{"reason": "invalid"}]}]
    with pytest.raises(RuntimeError, match="after 0 of 1 rows.*invalid"):
      record_diagnoses(client, [_session("s9")])

  def test_a_batch_stays_under_the_request_size(self, bq, client, monkeypatch):
    """The sizes are those of the request the real client would send."""
    sizes = []

    def call_api(retry, **request):
      sizes.append(len(json.dumps(request["data"])))
      return {}

    real = bigquery.Client("test-project", credentials=AnonymousCredentials())
    monkeypatch.setattr(real, "_call_api", call_api)
    # An accent takes six bytes in the request.
    sessions = [
        _long_evidence(f"s{i}", length)
        for i, length in enumerate([900, 900, 6000, 10, 10, 900, 900, 900])
    ]
    record_diagnoses(client, sessions)
    ((_, rows, ids),) = bq.inserts
    real.insert_rows_json(
        "test-project.analytics.t", rows[3:7], row_ids=ids[3:7]
    )
    # The four rows, each with a separator, without the text around them.
    fits = sizes[0] - len('{"rows": []}') + len(", ")
    # The third row is over the limit by itself and is still sent.
    for limit, expected in ((fits, [2, 1, 4, 1]), (fits - 1, [2, 1, 3, 2])):
      monkeypatch.setattr(issue_store, "_INSERT_BATCH_BYTES", limit)
      bq.inserts.clear()
      record_diagnoses(client, sessions)
      assert [len(rows) for _, rows, _ in bq.inserts] == expected
      sent = [row["session_id"] for _, rows, _ in bq.inserts for row in rows]
      assert sent == [f"s{i}" for i in range(8)]
      for _, rows, row_ids in bq.inserts:
        assert row_ids == [row["evidence_id"] for row in rows]

  def test_an_error_counts_the_rows_of_uneven_batches(
      self, bq, client, monkeypatch
  ):
    monkeypatch.setattr(issue_store, "_INSERT_BATCH_BYTES", 12_000)
    insert = bq.insert_rows_json

    def refuse_the_third(table, rows, row_ids=None):
      if len(bq.inserts) == 2:
        bq.insert_errors = [{"index": 0, "errors": [{"reason": "invalid"}]}]
      return insert(table, rows, row_ids)

    monkeypatch.setattr(bq, "insert_rows_json", refuse_the_third)
    sessions = [
        _long_evidence(f"s{i}", length)
        for i, length in enumerate([6000, 10, 10, 10, 6000, 10])
    ]
    with pytest.raises(RuntimeError, match="after 4 of 6 rows.*invalid"):
      record_diagnoses(client, sessions)
    assert [len(rows) for _, rows, _ in bq.inserts] == [1, 3, 1]

  def test_500_long_diagnoses_fit_the_limit_of_bigquery(self, bq, client):
    # 24 KB of evidence each: 12 MB as one request, over the limit of 10 MB.
    record_diagnoses(
        client, [_long_evidence(f"s{i}", 4000) for i in range(500)]
    )
    sizes = [
        len(
            json.dumps(
                {
                    "rows": [
                        {"json": row, "insertId": row_id}
                        for row, row_id in zip(rows, row_ids)
                    ]
                }
            )
        )
        for _, rows, row_ids in bq.inserts
    ]
    assert len(sizes) == 2
    assert max(sizes) < 10_000_000 < sum(sizes)
    assert len(_evidence(bq)) == 500

  def test_nothing_to_record_sends_nothing(self, bq, client):
    assert record_diagnoses(client, []) == ()
    assert not bq.queries and not bq.inserts


def _outage(system, prompt, schema):
  raise TimeoutError("the judge is down, prompt: " + prompt)


# A judge for each result a failed session can have.
JUDGES = {
    "failed_clear": _judge(),
    "failed_unclear": _judge(primary_category="finalization"),
    "excluded": _judge(excluded="gold_wrong"),
    "not_finished": CallableJudgeBackend(_outage, model_id="fake"),
}


def _end_at(rows, ended):
  """Moves the rows so that the last one is logged at ``ended``."""
  delta = ended - rows[-1]["timestamp"]
  return [{**r, "timestamp": r["timestamp"] + delta} for r in rows]


def _check(
    session_id="s1",
    result="passed",
    *,
    ended=DAY_1,
    user="alice",
    scope=TraceScope(),
    checked_at=None,
    judge=None,
    tool="fetch",
    **fields,
):
  """A checked session. The judge that gives ``result`` really runs."""
  run = Session(session_id).start()
  if result == "passed":
    rows = run.tool(tool, {"url": "x"}, "a page").answer("42").rows
  else:
    rows = run.tool(tool, {"url": "x"}, ERROR, error=True).answer(ANSWER)
    rows = rows.rows
  rows = _end_at(rows, ended)
  diagnosis = None
  if result != "passed":
    diagnosis = diagnose_failed_session(
        rows, judge or JUDGES[result], exclusions=["gold_wrong"]
    )
  return CheckedSession(
      **{
          "session_events": rows,
          "identity": TraceIdentity(session_id, user, "support"),
          "scope": scope,
          "failed": result != "passed",
          "diagnosis": diagnosis,
          "checked_at": checked_at,
          **fields,
      }
  )


def _checked(bq):
  return bq.rows("agent_checked_sessions")


def _count(bq, where="1 = 1", **times):
  """The number of sessions with each result."""
  found = bq.db.execute(
      "SELECT result, COUNT(*) FROM"
      " `test-project.analytics.agent_checked_sessions`"
      f" WHERE {where} GROUP BY result",
      {name: _micros(value) for name, value in times.items()},
  )
  return {row[0]: row[1] for row in found}


class TestCheckedSessionsAcceptanceCriteria:
  """The criteria of #1004, in its order. The last is this file."""

  def test_two_overlapping_runs_count_each_session_once(self, bq, client):
    # s0 to s29, then s15 to s44: 15 sessions are in both runs.
    for first, day in ((0, 1), (15, 2)):
      record_checked_sessions(
          client,
          [
              _check(f"s{i}", checked_at=DAY_1 + timedelta(days=day))
              for i in range(first, first + 30)
          ],
      )
    assert len(bq.rows("agent_session_checks")) == 60
    assert len({row["session_id"] for row in _checked(bq)}) == 45
    assert _count(bq) == {"passed": 45}

  def test_sessions_are_counted_before_and_after_a_point_in_time(
      self, bq, client
  ):
    # The fix goes live at noon on 1 March. All were checked a week later.
    deployed, second = DAY_1, timedelta(seconds=1)
    checked_at = DAY_1 + timedelta(days=7)
    record_checked_sessions(
        client,
        [
            _check(
                "s1",
                "failed_clear",
                ended=deployed - 60 * second,
                checked_at=checked_at,
            ),
            _check(
                "s2",
                "failed_clear",
                ended=deployed - second,
                checked_at=checked_at,
            ),
            _check("s3", ended=deployed - second, checked_at=checked_at),
            _check("s4", ended=deployed, checked_at=checked_at),
            _check(
                "s5",
                "failed_clear",
                ended=deployed + second,
                checked_at=checked_at,
            ),
            _check("s6", ended=deployed + 60 * second, checked_at=checked_at),
            _check("s7", ended=deployed + 60 * second, checked_at=checked_at),
        ],
    )
    before = _count(bq, "session_time < :t", t=deployed)
    after = _count(bq, "session_time >= :t", t=deployed)
    assert before == {"failed_clear": 2, "passed": 1}
    assert after == {"failed_clear": 1, "passed": 3}

  def test_a_diagnosis_without_a_judge_is_not_finished(self, bq, client):
    base = _check("s1", "failed_clear")
    by_rule = combine_diagnosis([base.diagnosis.engine], None)
    nothing = combine_diagnosis([], None, session_id="s2")
    recorded = record_checked_sessions(
        client,
        [
            dataclasses.replace(base, diagnosis=by_rule),
            _check("s2", "failed_clear", diagnosis=nothing),
            _check("s3", "failed_clear", diagnosis=None),
        ],
    )
    assert [r.result for r in recorded] == ["not_finished"] * 3
    assert _count(bq) == {"not_finished": 3}
    assert {row["judge_status"] for row in _checked(bq)} == {None}

  def test_a_diagnosis_that_waits_is_failed_unclear(self, bq, client):
    """Each reason to wait, with a judge that finished."""
    base = _check("s1", "failed_clear")
    engine, judge = base.diagnosis.engine, base.diagnosis.judge
    label = dataclasses.replace(judge.label, span_id="span-1")
    other_step = dataclasses.replace(judge, label=label)
    blank_rule = dataclasses.replace(engine, rule_id=" ")
    unknown = _judge(primary_category="unknown", first_error_step=None)
    cases = {
        "disagreed": _check("s1", "failed_unclear"),
        "judge_only": dataclasses.replace(
            base, diagnosis=combine_diagnosis([], judge)
        ),
        "engine_only": _check("s1", "failed_clear", judge=unknown),
        "none": dataclasses.replace(
            base,
            diagnosis=combine_diagnosis(
                [],
                _check("s1", "failed_clear", judge=unknown).diagnosis.judge,
            ),
        ),
        "anchors_disagree": dataclasses.replace(
            base, diagnosis=combine_diagnosis([engine], other_step)
        ),
        "rule_unknown": dataclasses.replace(
            base, diagnosis=combine_diagnosis([blank_rule], judge)
        ),
        "tool_unknown": dataclasses.replace(
            base,
            session_events=[
                r for r in base.session_events if r["span_id"] != "tool-5"
            ],
        ),
        "root_agent_unknown": dataclasses.replace(
            base, identity=TraceIdentity("s1", "alice", None)
        ),
    }
    for reason, session in cases.items():
      (issue,) = record_diagnoses(
          client,
          [
              DiagnosedSession(
                  session.diagnosis,
                  session.session_events,
                  session.identity,
                  session.scope,
                  False,
              )
          ],
      )
      assert (issue.match_status, issue.match_reason) == ("waiting", reason)
      (recorded,) = record_checked_sessions(client, [session])
      assert recorded.result == "failed_unclear", reason

  @pytest.mark.parametrize("later", ["passed", "failed_clear", "excluded"])
  def test_a_later_check_replaces_a_judge_error(self, bq, client, later):
    record_checked_sessions(
        client, [_check("s1", "not_finished", checked_at=DAY_1)]
    )
    (row,) = _checked(bq)
    assert (row["result"], row["judge_status"]) == ("not_finished", "error")
    again = _check("s1", later, checked_at=DAY_1 + timedelta(hours=1))
    record_checked_sessions(client, [again])
    assert _count(bq) == {later: 1}
    assert len(bq.rows("agent_session_checks")) == 2

  def test_two_users_with_one_session_id_are_two_sessions(self, bq, client):
    record_checked_sessions(
        client,
        [
            _check("s1", user="alice"),
            _check("s1", "failed_clear", user="bob"),
        ],
    )
    assert _count(bq) == {"passed": 1, "failed_clear": 1}


class TestCheckedSessions:

  def test_each_judge_status_and_its_result(self, bq, client):
    invalid = CallableJudgeBackend(lambda *_: "not JSON", model_id="fake")
    unknown = _judge(primary_category="unknown", first_error_step=None)
    sessions = [
        _check("s1", "failed_clear"),
        _check("s2", "failed_clear", judge=unknown),
        _check("s3", "excluded"),
        _check("s4", "failed_clear", judge=invalid),
        _check("s5", "not_finished"),
        _check("s6"),
    ]
    recorded = record_checked_sessions(client, sessions)
    rows = sorted(_checked(bq), key=lambda row: row["session_id"])
    assert [(r["judge_status"], r["result"]) for r in rows] == [
        ("labeled", "failed_clear"),
        ("unknown", "failed_unclear"),
        ("excluded", "excluded"),
        ("invalid", "not_finished"),
        ("error", "not_finished"),
        (None, "passed"),
    ]
    assert [r.result for r in recorded] == [r["result"] for r in rows]
    assert [r.identity_key for r in recorded] == [
        r["identity_key"] for r in rows
    ]

  def test_a_judge_status_the_store_does_not_know_is_not_finished(self, client):
    base = _check("s1", "failed_clear")
    judge = dataclasses.replace(base.diagnosis.judge, status="timed_out")
    diagnosis = dataclasses.replace(base.diagnosis, judge=judge)
    (recorded,) = record_checked_sessions(
        client, [dataclasses.replace(base, diagnosis=diagnosis)]
    )
    assert recorded.result == "not_finished"

  def test_an_outage_of_a_whole_run_does_not_look_clean(self, bq, client):
    hour = timedelta(hours=1)
    names = ["s1", "s2", "s3"]
    record_checked_sessions(
        client, [_check(n, "not_finished", checked_at=DAY_1) for n in names]
    )
    assert _count(bq) == {"not_finished": 3}
    # Recording an older run now does not hide the outage.
    record_checked_sessions(
        client, [_check(n, checked_at=DAY_1 - hour) for n in names]
    )
    assert _count(bq) == {"not_finished": 3}
    # Running the check again repairs the record.
    results = ["failed_clear", "failed_unclear", "passed"]
    record_checked_sessions(
        client,
        [
            _check(name, result, checked_at=DAY_1 + hour)
            for name, result in zip(names, results)
        ],
    )
    assert _count(bq) == dict.fromkeys(results, 1)

  def test_an_older_check_does_not_replace_a_newer_result(self, bq, client):
    newer = _check("s1", "failed_clear", checked_at=DAY_1)
    older = _check("s1", checked_at=DAY_1 - timedelta(hours=1))
    record_checked_sessions(client, [newer])
    record_checked_sessions(client, [older])
    assert _count(bq) == {"failed_clear": 1}

  @pytest.mark.parametrize("passed_first", [True, False])
  def test_on_equal_times_the_later_call_counts(
      self, bq, client, monkeypatch, passed_first
  ):
    pair = [
        _check("s1", "passed", checked_at=DAY_1),
        _check("s1", "failed_clear", checked_at=DAY_1),
    ]
    if not passed_first:
      pair.reverse()
    for hours, session in enumerate(pair, 1):
      _stop_clock(monkeypatch, DAY_1 + timedelta(hours=hours))
      record_checked_sessions(client, [session])
    (row,) = _checked(bq)
    assert row["result"] == ("failed_clear" if passed_first else "passed")

  def test_two_calls_in_one_instant_have_one_order(self, monkeypatch):
    """Whichever is stored first, the same one counts."""
    _stop_clock(monkeypatch, DAY_1)
    pair = [_check("s1"), _check("s1", "failed_clear")]
    kept = []
    for sessions in (pair, pair[::-1]):
      bq = FakeBigQuery()
      client = Client(
          "test-project", "analytics", verify_schema=False, bq_client=bq
      )
      for session in sessions:
        record_checked_sessions(client, [session])
      rows = bq.rows("agent_session_checks")
      assert len({(r["checked_at"], r["created_at"]) for r in rows}) == 1
      (row,) = _checked(bq)
      assert row["result"] == max(rows, key=lambda r: r["check_id"])["result"]
      kept.append(row)
    assert kept[0] == kept[1]

  def test_a_session_without_a_time_has_an_unknown_one(self, bq, client):
    sessions = [_check("s1"), _check("s2", "failed_clear")]
    for i, session in enumerate(sessions):
      rows = [{**r, "timestamp": None} for r in session.session_events]
      sessions[i] = dataclasses.replace(session, session_events=rows)
    record_checked_sessions(client, sessions + [_check("s3")])
    assert [r["session_time"] for r in bq.rows("agent_session_checks")] == [
        None,
        None,
        _micros(DAY_1),
    ]
    # They are in the total, but on neither side of any date.
    assert _count(bq) == {"passed": 2, "failed_clear": 1}
    for t in (_EPOCH, DAY_1, DAY_1 + timedelta(days=9999)):
      before = _count(bq, "session_time < :t", t=t)
      after = _count(bq, "session_time >= :t", t=t)
      assert sum(before.values()) + sum(after.values()) == 1

  def test_the_session_time_is_that_of_the_last_row_with_a_time(
      self, bq, client
  ):
    # The call fails at 12:00:00, and three more rows follow it.
    failed = _session("s1", failed_at=DAY_1)
    # A second turn a day later. Its last row has no time.
    rows = list(_check("s2", ended=DAY_1).session_events)
    turns = [{**r, "invocation_id": "turn-1"} for r in rows]
    for i, row in enumerate(_end_at(rows, DAY_1 + timedelta(days=1))):
      turns.append(
          {**row, "invocation_id": "turn-2", "event_id": f"second-{i}"}
      )
    turns[-1]["timestamp"] = None
    record_checked_sessions(
        client,
        [
            CheckedSession(
                failed.session_events,
                failed.identity,
                failed.scope,
                failed=True,
                diagnosis=failed.diagnosis,
            ),
            _check("s2", session_events=turns),
        ],
    )
    second = timedelta(seconds=1)
    assert [r["session_time"] for r in bq.rows("agent_session_checks")] == [
        _micros(DAY_1 + 3 * second),
        _micros(DAY_1 + timedelta(days=1) - second),
    ]

  def test_a_row_has_the_session_and_the_versions(self, bq, client):
    scope = TraceScope("exp-1", {"run": "v1"})
    versions = {"agent_version": "2.1", "rules_version": "shop-checks-3"}
    attributes = {
        "root_agent_name": "support",
        "experiment_id": "exp-1",
        "custom_tags": {"run": "v1"},
        "adk": {"app_name": "shop"},
    }
    sessions = []
    for session_id, result in (("s1", "failed_clear"), ("s2", "passed")):
      session = _check(session_id, result, scope=scope, **versions)
      rows = [{**r, "attributes": attributes} for r in session.session_events]
      sessions.append(dataclasses.replace(session, session_events=rows))
    diagnosed = sessions[0]
    record_checked_sessions(client, sessions)
    record_diagnoses(
        client,
        [
            DiagnosedSession(
                diagnosed.diagnosis,
                diagnosed.session_events,
                diagnosed.identity,
                scope,
                False,
            )
        ],
    )
    failed, passed = bq.rows("agent_session_checks")
    (evidence,) = _evidence(bq)
    for name in (
        "identity_key",
        "session_id",
        "user_id",
        "root_agent_name",
        "app_name",
        "experiment_id",
        "scope_key",
        "judge_id",
        "taxonomy_version",
    ):
      assert failed[name] == evidence[name] is not None
    for row in (failed, passed):
      assert (row["agent_version"], row["rules_version"]) == (
          "2.1",
          "shop-checks-3",
      )
      assert row["sdk_version"] == issue_store._read_sdk_version()
    # No judge ran and no category was used on the session that passed.
    assert passed["judge_id"] is passed["taxonomy_version"] is None
    assert passed["identity_key"] != failed["identity_key"]

  def test_the_sdk_version_is_the_release_or_unknown(self, monkeypatch):
    def missing(name):
      raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", lambda name: "1.2.3rc4")
    assert issue_store._read_sdk_version() == "1.2.3rc4"
    monkeypatch.setattr(metadata, "version", missing)
    assert issue_store._read_sdk_version() is None

  def test_versions_that_are_not_given_are_unknown(self, bq, client):
    record_checked_sessions(client, [_check()])
    (row,) = _checked(bq)
    assert row["agent_version"] is row["rules_version"] is None

  def test_no_text_of_the_session_is_stored(self, bq, client):
    record_checked_sessions(
        client, [_check(f"s{i}", result) for i, result in enumerate(JUDGES)]
    )
    stored = json.dumps(bq.rows("agent_session_checks"))
    for text in (ERROR, ANSWER, "never read", "the judge is down", "rainfall"):
      assert text not in stored

  def test_the_query_in_the_guide(self, bq, client):
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    (sql,) = [
        block
        for block in re.findall(r"```sql\n(.*?)```", guide.read_text(), re.S)
        if "agent_checked_sessions" in block
    ]
    sql = sql.replace("my-project.agent_analytics", "test-project.analytics")
    record_checked_sessions(
        client,
        [
            _check("s1", ended=DAY_1 - timedelta(seconds=1)),
            _check("s2", ended=DAY_1),
            _check("s3", "not_finished", ended=DAY_1),
        ],
    )
    found = bq.db.execute(sql, {"deployed_at": _micros(DAY_1)})
    assert {tuple(row) for row in found} == {("passed", 1), ("not_finished", 1)}


class TestCheckedSessionsAndIssues:

  def test_checks_leave_the_issues_alone(self, bq, client):
    record_diagnoses(client, [_session("s1", diagnosed_at=DAY_1)])
    create_issue(client, FETCH)
    before = _summary(bq)
    assert before[0]["session_count"] == 1
    record_checked_sessions(client, [_check("s1"), _check("s2", "excluded")])
    assert _summary(bq) == before

  def test_each_function_creates_only_its_own_objects(self, bq, client):
    def created():
      names = [
          re.match(r"CREATE \w+ IF NOT EXISTS `[\w-]+\.\w+\.(\w+)`", sql)[1]
          for sql, _ in bq.queries
      ]
      bq.queries.clear()
      return names

    record_checked_sessions(client, [_check()])
    assert created() == ["agent_session_checks", "agent_checked_sessions"]
    record_diagnoses(client, [_session()])
    assert created() == [
        "agent_issue_evidence",
        "agent_issues",
        "agent_issue_events",
        "agent_issues_summary",
    ]


class TestCheckedSessionsInserts:

  def test_rows_are_sent_in_batches_with_their_ids(
      self, bq, client, monkeypatch
  ):
    monkeypatch.setattr(issue_store, "_INSERT_BATCH_ROWS", 2)
    sessions = [_check(f"s{i}", checked_at=DAY_1) for i in range(5)]
    record_checked_sessions(client, sessions)
    assert [len(rows) for _, rows, _ in bq.inserts] == [2, 2, 1]
    for table, rows, row_ids in bq.inserts:
      assert table == "test-project.analytics.agent_session_checks"
      assert row_ids == [row["check_id"] for row in rows]
    ids = [row_id for _, _, row_ids in bq.inserts for row_id in row_ids]
    assert len(set(ids)) == 5
    # The same check again has the same IDs, so a retry can be dropped.
    bq.inserts.clear()
    record_checked_sessions(client, sessions)
    assert [i for _, _, row_ids in bq.inserts for i in row_ids] == ids
    assert _count(bq) == {"passed": 5}

  def test_rows_are_split_by_size_too(self, bq, client, monkeypatch):
    monkeypatch.setattr(issue_store, "_INSERT_BATCH_BYTES", 1)
    record_checked_sessions(client, [_check("s1"), _check("s2")])
    assert [len(rows) for _, rows, _ in bq.inserts] == [1, 1]

  def test_refused_rows_raise(self, bq, client):
    bq.insert_errors = [{"index": 0, "errors": [{"reason": "invalid"}]}]
    with pytest.raises(RuntimeError, match="after 0 of 1 rows.*invalid"):
      record_checked_sessions(client, [_check()])

  def test_nothing_to_record_sends_nothing(self, bq, client):
    assert record_checked_sessions(client, []) == ()
    assert not bq.queries and not bq.inserts


class TestCheckedSessionsRefusals:

  @pytest.mark.parametrize(
      "error, match, change",
      [
          (TypeError, "failed", {"failed": None}),
          (TypeError, "failed", {"failed": 0}),
          (TypeError, "identity", {"identity": None}),
          (TypeError, "scope", {"scope": None}),
          (TypeError, "checked_at", {"checked_at": "2026-03-01"}),
          (ValueError, "time zone", {"checked_at": datetime(2026, 3, 1)}),
          (ValueError, "agent_version", {"agent_version": " "}),
          (ValueError, "rules_version", {"rules_version": 3}),
          (ValueError, "no agent_events rows", {"session_events": []}),
          (
              ValueError,
              "another session_id",
              {"identity": TraceIdentity("s2", "alice", "support")},
          ),
      ],
  )
  def test_input_that_is_not_a_check(self, bq, client, error, match, change):
    session = dataclasses.replace(_check(), **change)
    with pytest.raises(error, match=match):
      record_checked_sessions(client, [_check("s0"), session])
    assert not bq.queries and not bq.inserts

  def test_a_session_that_passed_with_a_diagnosis(self, bq, client):
    session = dataclasses.replace(_check("s1", "not_finished"), failed=False)
    with pytest.raises(ValueError, match="did not fail"):
      record_checked_sessions(client, [session])
    assert not bq.queries and not bq.inserts

  def test_a_diagnosis_of_another_session(self, bq, client):
    diagnosis = _check("s2", "failed_clear").diagnosis
    session = _check("s1", "failed_clear", diagnosis=diagnosis)
    with pytest.raises(ValueError, match="must name one session"):
      record_checked_sessions(client, [session])
    assert not bq.queries and not bq.inserts

  @pytest.mark.parametrize(
      "name, fields",
      [
          ("user_id", {"user_id": "bob"}),
          ("root_agent_name", {"attributes": {}}),
          ("root_agent_name", {"attributes": {"root_agent_name": "billing"}}),
      ],
  )
  def test_bigquery_rows_of_another_identity(self, bq, client, name, fields):
    session = _check()
    own = {
        "user_id": "alice",
        "attributes": {"root_agent_name": "support"},
    }
    rows = [{**r, **own} for r in session.session_events]
    good = [_bigquery_row(r) for r in rows]
    bad = [_bigquery_row({**rows[0], **fields}), *good[1:]]
    with pytest.raises(ValueError, match=f"another {name}"):
      record_checked_sessions(
          client, [dataclasses.replace(session, session_events=bad)]
      )
    assert not bq.queries and not bq.inserts
    record_checked_sessions(
        client, [dataclasses.replace(session, session_events=good)]
    )
    assert _count(bq) == {"passed": 1}

  def test_one_session_twice_at_one_time(self, bq, client):
    with pytest.raises(ValueError, match="same time; set checked_at"):
      record_checked_sessions(client, [_check(), _check("s1", "failed_clear")])
    assert not bq.queries and not bq.inserts


SEARCH = dataclasses.replace(FETCH, tool="search")
MARCH = (
    datetime(2026, 3, 1, tzinfo=timezone.utc),
    datetime(2026, 4, 1, tzinfo=timezone.utc),
)


def _new_york(hour, minute, fold):
  """A time on the day New York's clocks go back from 2:00 to 1:00."""
  zone = ZoneInfo("America/New_York")
  return datetime(2026, 11, 1, hour, minute, tzinfo=zone, fold=fold)


def _outcome(session_id="s1", happened=True, basis="observed", **fields):
  """One row of the customer's table. By default an order was lost."""
  return {
      "session_id": session_id,
      "user_id": "alice",
      "root_agent_name": "support",
      "outcome": "order_lost",
      "happened": happened,
      "occurred_at": DAY_1 if happened else None,
      "outcome_id": None,
      "basis": basis,
      **fields,
  }


def _rank(
    bq,
    client,
    *outcomes,
    period=MARCH,
    table="session_outcomes",
    collation="",
):
  """The ranking for a table that holds exactly these rows."""
  path = "`test-project.analytics.session_outcomes`"
  bq.db.execute(f"DROP TABLE IF EXISTS {path}")
  bq.db.execute(
      f"CREATE TABLE {path} (session_id TEXT {collation}, user_id TEXT"
      f" {collation}, root_agent_name TEXT {collation}, outcome TEXT"
      f" {collation}, happened INTEGER, occurred_at INTEGER, outcome_id TEXT"
      f" {collation}, basis TEXT {collation})"
  )
  for row in outcomes:
    marks = ", ".join(f":{name}" for name in row)
    bq.db.execute(
        f"INSERT INTO {path} ({', '.join(row)}) VALUES ({marks})",
        {**row, "occurred_at": _micros(row["occurred_at"])},
    )
  return rank_issues_by_outcome(client, table, "order_lost", *period)


def _figures(ranking):
  """Affected, known, observed and projected sessions by issue title."""
  return {
      issue.title: (
          issue.affected_sessions,
          issue.known_sessions,
          issue.observed_sessions,
          issue.projected_sessions,
      )
      for issue in ranking.issues
  }


@pytest.fixture
def two_issues(client):
  """Fetch fails in f1 and f2, search in s1, s2 and s3."""
  record_diagnoses(client, [_session("f1"), _session("f2")])
  record_diagnoses(
      client, [_session(name, tool="search") for name in ("s1", "s2", "s3")]
  )
  create_issue(client, FETCH, title="Fetch")
  create_issue(client, SEARCH, title="Search")


class TestOutcomeAcceptanceCriteria:
  """The criteria of #1009, in its order."""

  def test_a_repeated_outcome_id_and_two_orders_count_one_session(
      self, bq, client, two_issues
  ):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("f1", outcome_id="order-1"),
        _outcome("f1", outcome_id="order-2"),
    )
    assert _figures(ranking)["Fetch"] == (2, 1, 1, None)
    assert (ranking.rejected_rows, ranking.unclear_rows) == (0, 0)

  def test_one_outcome_id_in_two_sessions_is_never_counted_twice(
      self, bq, client, two_issues
  ):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("s1", outcome_id="order-1"),
        _outcome("s2", outcome_id="order-2"),
    )
    assert _figures(ranking) == {
        "Fetch": (2, 0, None, None),
        "Search": (3, 1, 1, None),
    }
    assert ranking.unclear_rows == 2

  def test_two_users_with_one_session_id_are_not_mixed_up(self, bq, client):
    record_diagnoses(
        client,
        [
            _session("s1", user="alice"),
            _session("s1", user="bob", tool="search"),
        ],
    )
    create_issue(client, FETCH, title="Alice's")
    create_issue(client, SEARCH, title="Bob's")
    ranking = _rank(
        bq,
        client,
        _outcome("s1", user_id="bob"),
        _outcome("s1", False),
        # Someone whose session was never diagnosed.
        _outcome("s1", user_id="carol"),
    )
    assert _figures(ranking) == {
        "Bob's": (1, 1, 1, None),
        "Alice's": (1, 1, 0, None),
    }
    assert ranking.unclear_rows == 0

  def test_a_row_that_fits_two_runs_is_reported(self, bq, client):
    record_diagnoses(
        client,
        [
            _session("s1", scope=TraceScope("exp-a")),
            _session("s1", scope=TraceScope("exp-b"), tool="search"),
            _session("s2"),
        ],
    )
    create_issue(client, FETCH, title="Fetch")
    ranking = _rank(bq, client, _outcome("s1"), _outcome("s2", False))
    assert _figures(ranking) == {"Fetch": (2, 1, 0, None)}
    assert ranking.unclear_rows == 1

  @pytest.mark.parametrize("missing", ["user_id", "root_agent_name"])
  def test_a_row_without_a_user_or_agent_is_reported(
      self, bq, client, two_issues, missing
  ):
    ranking = _rank(bq, client, _outcome("f1", **{missing: None}))
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)
    assert ranking.unclear_rows == 1

  def test_0_needs_a_session_that_was_checked(self, bq, client, two_issues):
    ranking = _rank(bq, client, _outcome("f1", False))
    assert _figures(ranking) == {
        "Fetch": (2, 1, 0, None),
        "Search": (3, 0, None, None),
    }
    # The issue that was checked comes first, whatever the IDs are.
    assert [issue.title for issue in ranking.issues] == ["Fetch", "Search"]
    text = ranking.summary()
    assert "1. Fetch: observed 0 of 1 known (2 affected)" in text
    assert "- Search: observed no data (3 affected), projected no data" in text

  @pytest.mark.parametrize(
      "basis", [None, "", "guess", "Observed", " observed", "OBSERVED"]
  )
  def test_a_bad_basis_is_rejected(self, bq, client, two_issues, basis):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", basis=basis),
        _outcome("f2", False, basis=basis),
        _outcome("s1"),
    )
    assert _figures(ranking) == {
        "Search": (3, 1, 1, None),
        "Fetch": (2, 0, None, None),
    }
    assert (ranking.rejected_rows, ranking.unclear_rows) == (2, 0)
    assert {issue.unclear_rows for issue in ranking.issues} == {0}
    assert "Rows left out: 2 rejected, 0 unclear" in ranking.summary()

  def test_projected_outcomes_never_change_the_ranking(
      self, bq, client, two_issues
  ):
    observed = [
        _outcome("f1", outcome_id="order-1"),
        _outcome("s1", False, outcome_id="order-2"),
    ]
    before = _rank(bq, client, *observed)
    # Among them the order that was observed in f1, forecast for two others.
    projected = [
        _outcome(name, basis="projected", outcome_id=order)
        for name, order in (
            ("s1", "order-1"),
            ("s2", "order-1"),
            ("s3", "order-3"),
        )
    ]
    after = _rank(bq, client, *observed, *projected)
    assert _figures(before) == {
        "Fetch": (2, 1, 1, None),
        "Search": (3, 1, 0, None),
    }
    assert _figures(after) == {
        "Fetch": (2, 1, 1, None),
        "Search": (3, 1, 0, 1),
    }
    assert (before.unclear_rows, after.unclear_rows) == (0, 2)
    assert (
        list(_figures(after))
        == list(_figures(before))
        == [
            "Fetch",
            "Search",
        ]
    )

  def test_the_result_shows_its_period(self, bq, client):
    record_diagnoses(client, [_session("s1", failed_at=MARCH[1])])
    create_issue(client, FETCH)
    ranking = _rank(bq, client, _outcome("s1"), _outcome("s1", basis=None))
    assert (ranking.rejected_rows, ranking.unclear_rows) == (0, 0)
    assert (ranking.start, ranking.end) == MARCH
    assert ranking.issues == ()
    text = ranking.summary()
    assert "2026-03-01T00:00:00+00:00 until before 2026-04-01" in text
    assert "No issue has a failed session in this period." in text

  def test_the_worked_example_of_the_guide(self, bq, client):
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    section = guide.read_text(encoding="utf-8").split(
        "## Rank issues by business result"
    )[1]
    section = section.split("\n## ")[0]
    _, failed, known = [
        [[cell.strip(" `") for cell in line.split("|")[1:-1]] for line in table]
        for table in (
            block.splitlines()
            for block in section.split("\n\n")
            if block.startswith("| ")
        )
    ]
    tools = {
        "Search finds nothing": "search",
        "Order tool times out": "order",
        "Fetch gives up": "fetch",
    }
    record_diagnoses(
        client,
        [
            _session(session_id, user=user, tool=tools[title])
            for session_id, user, title in failed[2:]
        ],
    )
    for title, tool in tools.items():
      create_issue(client, dataclasses.replace(FETCH, tool=tool), title=title)
    outcomes = [
        _outcome(
            row["session_id"],
            row["happened"] == "true",
            row["basis"],
            user_id=row["user_id"],
            outcome_id=row["outcome_id"],
        )
        for row in (dict(zip(known[0], cells)) for cells in known[2:])
    ]
    assert (len(failed[2:]), len(outcomes)) == (7, 7)
    ranking = _rank(bq, client, *outcomes)
    (printed,) = re.findall(r"```text\n(.*?)\n```", section, re.S)
    assert ranking.summary() == printed
    # Worked out by hand from the two tables.
    assert _figures(ranking) == {
        "Order tool times out": (2, 2, 2, None),
        "Search finds nothing": (4, 2, 0, 1),
        "Fetch gives up": (1, 0, None, None),
    }


def _unclear_rows(ranking):
  return {issue.title: issue.unclear_rows for issue in ranking.issues}


class TestSessionsWithAnUnclearLoss:
  """A loss that can't be placed is never shown as 0."""

  def test_a_shared_id_beside_a_row_that_says_no(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("f2", outcome_id="order-1"),
        _outcome("f1", False, outcome_id="order-2"),
        _outcome("f2", False, outcome_id="order-3"),
        _outcome("s1", False),
    )
    assert _figures(ranking) == {
        "Search": (3, 1, 0, None),
        "Fetch": (2, 0, None, None),
    }
    assert ranking.unclear_rows == 2
    assert _unclear_rows(ranking) == {"Search": 0, "Fetch": 2}
    lines = ranking.summary().splitlines()
    assert lines[2:5] == [
        "1. Search: observed 0 of 1 known (3 affected), projected no data",
        (
            "- Fetch: observed no data (2 affected), projected no data,"
            " 2 unclear"
        ),
        "Rows left out: 0 rejected, 2 unclear",
    ]

  def test_a_shared_id_of_a_clean_session(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("clean", outcome_id="order-1"),
        _outcome("f1", False),
    )
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)

  @pytest.mark.parametrize("missing", ["user_id", "root_agent_name"])
  def test_a_row_without_a_user_or_agent(self, bq, client, two_issues, missing):
    lost = _outcome("f1", **{missing: None})
    ranking = _rank(bq, client, lost, _outcome("f1", False))
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)

  def test_every_session_that_the_row_fits_is_unknown(self, bq, client):
    record_diagnoses(
        client,
        [
            _session("s1", user=user, tool=tool)
            for user, tool in (("alice", "fetch"), ("bob", "search"))
        ],
    )
    create_issue(client, FETCH, title="Fetch")
    create_issue(client, SEARCH, title="Search")
    said_no = [_outcome("s1", False, user_id=u) for u in ("alice", "bob")]
    lost = _outcome("s1", user_id=None)
    ranking = _rank(bq, client, lost, lost, *said_no)
    assert _figures(ranking) == {
        "Fetch": (1, 0, None, None),
        "Search": (1, 0, None, None),
    }
    # Two copies, which fit both issues.
    assert _unclear_rows(ranking) == {"Fetch": 2, "Search": 2}
    assert ranking.unclear_rows == 2

  def test_a_row_that_fits_two_sessions_of_an_issue_is_counted_once(
      self, bq, client
  ):
    record_diagnoses(
        client, [_session("s1", user=user) for user in ("alice", "bob")]
    )
    create_issue(client, FETCH, title="Fetch")
    ranking = _rank(bq, client, _outcome("s1", user_id=None))
    assert _unclear_rows(ranking) == {"Fetch": 1}

  def test_a_clear_loss_still_counts(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("f2", outcome_id="order-1"),
        _outcome("f1", outcome_id="order-2"),
        _outcome("f1", False),
    )
    assert _figures(ranking)["Fetch"] == (2, 1, 1, None)

  def test_an_unclear_no_takes_nothing_back(self, bq, client, two_issues):
    unclear = _outcome("f1", False, user_id=None)
    ranking = _rank(bq, client, unclear, _outcome("f1", False))
    assert _figures(ranking)["Fetch"] == (2, 1, 0, None)
    assert _unclear_rows(ranking) == {"Fetch": 1, "Search": 0}

  def test_projected_rows_follow_the_same_rule_on_their_own(
      self, bq, client, two_issues
  ):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", user_id=None, basis="projected"),
        _outcome("f1", False, basis="projected"),
        _outcome("f1", False),
        _outcome("s1", user_id=None),
        _outcome("s1", False, basis="projected"),
    )
    assert _figures(ranking) == {
        "Fetch": (2, 1, 0, None),
        "Search": (3, 0, None, 0),
    }

  def test_an_incomplete_copy_makes_the_complete_row_unclear(
      self, bq, client, two_issues
  ):
    row = _outcome("f1", outcome_id="order-1")
    ranking = _rank(bq, client, row, {**row, "user_id": None})
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)
    assert _unclear_rows(ranking)["Fetch"] == 2
    # Without a session ID the copy fits no session, so it is not reported.
    ranking = _rank(bq, client, row, {**row, "session_id": None})
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)
    assert _unclear_rows(ranking)["Fetch"] == 1


def _check_collation(ddl, sql):
  """Every text column of ``ddl`` that ``sql`` reads has it cleared."""
  text = set(re.findall(r"(\w+) STRING", ddl))
  cleared = r"COLLATE\((\w+), ''\)( AS \1\b)?"
  names = set(m[0] for m in re.findall(cleared, sql))
  assert names and names <= text
  assert not text & set(re.findall(r"\w+", re.sub(cleared, "", sql)))


class TestCaseInsensitiveColumns:
  """BigQuery columns with the collation ``und:ci``."""

  @pytest.mark.parametrize("dataset", ["", "COLLATE NOCASE"])
  @pytest.mark.parametrize("table", ["", "COLLATE NOCASE"])
  def test_case_is_never_ignored(self, bq, client, dataset, table):
    bq.default_collation = dataset
    record_diagnoses(client, [_session("f1"), _session("f2"), _session("f3")])
    create_issue(client, FETCH, title="Fetch")

    def fetch(*rows):
      ranking = _rank(bq, client, *rows, collation=table)
      left_out = (ranking.rejected_rows, ranking.unclear_rows)
      return _figures(ranking)["Fetch"][1:3], left_out

    assert fetch(_outcome("f1")) == ((1, 1), (0, 0))
    assert fetch(_outcome("f1", basis="OBSERVED")) == ((0, None), (1, 0))
    # A bad row takes no good one with it.
    pair = [_outcome("f1"), _outcome("f1", basis="Observed")]
    assert fetch(*pair) == fetch(*pair[::-1]) == ((1, 1), (1, 0))
    for other in (
        {"session_id": "F1"},
        {"user_id": "Alice"},
        {"root_agent_name": "SUPPORT"},
        {"outcome": "ORDER_LOST"},
    ):
      assert fetch({**_outcome("f1"), **other}) == ((0, None), (0, 0)), other
    # One order in two sessions whose names differ by case only.
    lost = _outcome("f1", outcome_id="a1")
    for other in (
        {"session_id": "F1"},
        {"user_id": "Alice"},
        {"root_agent_name": "SUPPORT"},
    ):
      assert fetch(lost, {**lost, **other}) == ((0, None), (0, 1)), other
    # Two orders, not one that was lost in two sessions.
    orders = [_outcome("f1", outcome_id="a1"), _outcome("f2", outcome_id="A1")]
    assert fetch(*orders) == ((2, 2), (0, 0))

  @pytest.mark.parametrize("name", ["root_agent_name", "rule_id", "tool"])
  def test_issues_that_differ_by_case_only_stay_apart(self, bq, client, name):
    bq.default_collation = "COLLATE NOCASE"
    swapped = getattr(FETCH, name).swapcase()
    other = dataclasses.replace(FETCH, **{name: swapped})
    record_diagnoses(client, [_session("f1"), _session("f2")])
    # The second session is one of the other issue.
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET {name} = ? WHERE session_id = 'f2'", (swapped,)
    )
    create_issue(client, FETCH, title="Ours")
    create_issue(client, other, title="Other case")
    ranking = _rank(bq, client, _outcome("f1"), collation="COLLATE NOCASE")
    assert _figures(ranking) == {
        "Ours": (1, 1, 1, None),
        "Other case": (1, 0, None, None),
    }
    summary = {row["title"]: row["session_count"] for row in _summary(bq)}
    assert summary == {"Ours": 1, "Other case": 1}

  def test_no_text_column_of_a_table_keeps_its_collation(self):
    """SQLite drops a collation where BigQuery keeps it, as in COALESCE."""
    ddl = issue_store._EVIDENCE_DDL + issue_store._ISSUES_DDL
    _check_collation(ddl, issue_store._RANKED_CTES)

  def test_no_text_column_of_a_check_keeps_its_collation(self):
    sql = issue_store._CHECK_ISSUE_SQL
    checks = sql[sql.index("ranked_checks AS") : sql.index("diagnoses AS")]
    _check_collation(issue_store._CHECKS_DDL, checks)

  def test_no_text_column_of_an_event_keeps_its_collation(self):
    listed = issue_store._LIST_ISSUES_SQL
    fixes = listed[
        listed.index("ranked_fixes AS") : listed.index("reopenings AS")
    ]
    insert = issue_store._INSERT_EVENT_SQL
    ddl = issue_store._EVENTS_DDL
    for sql in (
        issue_store._RANKED_STATUSES_CTE,
        fixes,
        insert[insert.index("WHERE EXISTS") :],
        issue_store._STORED_SQL,
    ):
      # A quoted value, a parameter and a table are not columns.
      _check_collation(ddl, re.sub(r"'\w+'|@\w+|`[^`]+`", "", sql))


class TestOutcomeRanking:

  def test_a_row_of_another_root_agent_is_not_counted(
      self, bq, client, two_issues
  ):
    ranking = _rank(bq, client, _outcome("f1", root_agent_name="billing"))
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)
    assert (ranking.rejected_rows, ranking.unclear_rows) == (0, 0)

  def test_the_order_is_by_count_not_by_rate(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1"),
        _outcome("s1"),
        _outcome("s2"),
        _outcome("s3", False),
    )
    assert list(_figures(ranking).items()) == [
        ("Search", (3, 3, 2, None)),
        ("Fetch", (2, 1, 1, None)),
    ]

  def test_affected_and_known_sessions_do_not_break_a_tie(self, bq, client):
    tools = ["a", "b"]
    first, second = sorted(
        tools,
        key=lambda tool: create_issue(
            client, dataclasses.replace(FETCH, tool=tool), title=tool
        ),
    )
    for few, many in ((first, second), (second, first)):
      record_diagnoses(
          client,
          [
              _session("one", tool=few),
              *[_session(name, tool=many) for name in ("two", "three")],
          ],
      )
      ranking = _rank(
          bq, client, _outcome("one"), _outcome("two"), _outcome("three", False)
      )
      assert _figures(ranking) == {few: (1, 1, 1, None), many: (2, 2, 1, None)}
      assert [issue.title for issue in ranking.issues] == [first, second]

  def test_an_hour_that_the_clock_shows_twice_is_a_period(self, bq, client):
    period = _new_york(1, 30, fold=0), _new_york(1, 30, fold=1)
    inside = datetime(2026, 11, 1, 6, tzinfo=timezone.utc)
    record_diagnoses(
        client,
        [
            _session("s1", failed_at=inside),
            _session("s2", failed_at=inside + timedelta(minutes=30)),
        ],
    )
    create_issue(client, FETCH, title="Fetch")
    ranking = _rank(bq, client, _outcome("s1"), period=period)
    assert _figures(ranking) == {"Fetch": (1, 1, 1, None)}

  def test_equal_counts_are_sorted_by_issue_id(self, bq, client):
    tools = ["a", "b", "c", "d"]
    record_diagnoses(client, [_session(tool, tool=tool) for tool in tools])
    ids = [
        create_issue(client, dataclasses.replace(FETCH, tool=tool))
        for tool in tools
    ]
    assert ids != sorted(ids)
    lost = _rank(bq, client, *[_outcome(tool) for tool in tools])
    assert [issue.issue_id for issue in lost.issues] == sorted(ids)
    unknown = _rank(bq, client)
    assert (unknown.rejected_rows, unknown.unclear_rows) == (0, 0)
    assert [issue.issue_id for issue in unknown.issues] == sorted(ids)
    # A projection for the last one does not break the tie.
    last = tools[ids.index(max(ids))]
    projected = _outcome(last, basis="projected")
    for rows in ([], [_outcome(tool) for tool in tools]):
      ranking = _rank(bq, client, projected, *rows)
      assert ranking.issues[-1].projected_sessions == 1
      assert [issue.issue_id for issue in ranking.issues] == sorted(ids)

  def test_more_affected_sessions_do_not_win(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1"),
        _outcome("f2"),
        _outcome("s1"),
        _outcome("s2", False),
        _outcome("s3", False),
    )
    assert ranking.issues[0] == IssueOutcome(
        issue_id=create_issue(client, FETCH),
        title="Fetch",
        affected_sessions=2,
        known_sessions=2,
        observed_sessions=2,
        projected_sessions=None,
        unclear_rows=0,
    )
    assert _figures(ranking)["Search"] == (3, 3, 1, None)

  def test_the_period_is_that_of_the_failure(self, bq, client):
    start, end = MARCH
    tick = timedelta(microseconds=1)
    times = {"before": start - tick, "first": start, "last": end - tick}
    times["after"] = end
    record_diagnoses(
        client, [_session(name, failed_at=t) for name, t in times.items()]
    )
    create_issue(client, FETCH, title="Fetch")
    # The order of ``last`` is lost after the period, which still counts.
    late = _outcome("last", occurred_at=end + timedelta(days=9))
    ranking = _rank(
        bq,
        client,
        _outcome("before"),
        _outcome("first", False),
        late,
        _outcome("after"),
        _outcome("after", basis=None),
    )
    assert _figures(ranking) == {"Fetch": (2, 2, 1, None)}
    assert ranking.rejected_rows == 0

  def test_a_period_over_everything_has_the_sessions_of_the_summary(
      self, bq, client, two_issues
  ):
    record_diagnoses(client, [_session("f1", tool="search")])
    ranking = _rank(bq, client)
    summary = {row["title"]: row["session_count"] for row in _summary(bq)}
    assert summary == {"Fetch": 1, "Search": 4}
    assert {k: v[0] for k, v in _figures(ranking).items()} == summary

  def test_a_session_counts_for_the_issue_of_its_newest_diagnosis(
      self, bq, client, two_issues
  ):
    record_diagnoses(client, [_session("f1", tool="search")])
    ranking = _rank(bq, client, _outcome("f1"))
    assert _figures(ranking) == {
        "Search": (4, 1, 1, None),
        "Fetch": (1, 0, None, None),
    }

  def test_an_issue_stored_twice_counts_its_sessions_once(
      self, bq, client, two_issues
  ):
    table = "`test-project.analytics.agent_issues`"
    bq.db.execute(f"INSERT INTO {table} SELECT * FROM {table}")
    ranking = _rank(bq, client, _outcome("f1"))
    assert _figures(ranking)["Fetch"] == (2, 1, 1, None)

  def test_an_observed_loss_counts_beside_a_row_that_says_no(
      self, bq, client, two_issues
  ):
    ranking = _rank(bq, client, _outcome("f1"), _outcome("f1", False))
    assert _figures(ranking)["Fetch"] == (2, 1, 1, None)

  def test_only_projected_rows_leave_the_outcome_unknown(
      self, bq, client, two_issues
  ):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", False, "projected"),
        _outcome("s1", True, "projected"),
        _outcome("s2", False, "projected"),
    )
    assert _figures(ranking) == {
        "Fetch": (2, 0, None, 0),
        "Search": (3, 0, None, 1),
    }

  def test_a_row_that_does_not_say_what_happened_is_rejected(
      self, bq, client, two_issues
  ):
    ranking = _rank(bq, client, _outcome("f1", None))
    assert _figures(ranking)["Fetch"] == (2, 0, None, None)
    assert ranking.rejected_rows == 1

  def test_other_outcomes_are_not_counted(self, bq, client, two_issues):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome="ticket_reopened", outcome_id="7"),
        _outcome("f1", outcome="ticket_reopened", basis="guess"),
        _outcome("s1", outcome_id="7"),
    )
    assert _figures(ranking) == {
        "Search": (3, 1, 1, None),
        "Fetch": (2, 0, None, None),
    }
    assert (ranking.rejected_rows, ranking.unclear_rows) == (0, 0)

  def test_an_outcome_shared_with_a_clean_session_is_unclear(
      self, bq, client, two_issues
  ):
    ranking = _rank(
        bq,
        client,
        _outcome("f1", outcome_id="order-1"),
        _outcome("clean", outcome_id="order-1"),
        # What did not happen in a session is clear whatever the ID says.
        _outcome("s2", False, outcome_id="order-1"),
        _outcome("f2", False, outcome_id="order-2"),
        _outcome("s1", outcome_id="order-2"),
    )
    assert _figures(ranking) == {
        "Search": (3, 2, 1, None),
        "Fetch": (2, 1, 0, None),
    }
    # Only the row of f1 fits a session of the ranking.
    assert ranking.unclear_rows == 1

  def test_a_run_outside_the_ranking_still_makes_a_row_unclear(
      self, bq, client
  ):
    old = DAY_1 - timedelta(days=60)
    record_diagnoses(
        client,
        [
            _session("s1", scope=TraceScope("exp-a")),
            _session("s1", scope=TraceScope("exp-b"), failed_at=old),
        ],
    )
    create_issue(client, FETCH, title="Fetch")
    ranking = _rank(bq, client, _outcome("s1"), _outcome("s1"))
    assert _figures(ranking) == {"Fetch": (1, 0, None, None)}
    assert ranking.unclear_rows == 2

  def test_a_null_user_is_the_user_of_a_session_that_has_none(self, bq, client):
    record_diagnoses(client, [_session("s1", user=None)])
    create_issue(client, FETCH, title="Fetch")
    ranking = _rank(bq, client, _outcome("s1", user_id=None))
    assert _figures(ranking) == {"Fetch": (1, 1, 1, None)}
    # An empty user is another value than a null one.
    ranking = _rank(bq, client, _outcome("s1", user_id=""))
    assert _figures(ranking) == {"Fetch": (1, 0, None, None)}

  def test_one_query_that_only_reads(self, bq, client, two_issues):
    bq.queries.clear()
    bq.inserts.clear()
    _rank(bq, client, _outcome("f1"))
    ((sql, config),) = bq.queries
    assert sql.startswith("WITH ")
    assert not re.search(r"\b(CREATE|INSERT|UPDATE|DELETE|MERGE|DROP)\b", sql)
    assert bq.inserts == []
    assert {p.name: p.value for p in config.query_parameters} == {
        "outcome": "order_lost",
        "period_start": MARCH[0],
        "period_end": MARCH[1],
    }

  @pytest.mark.parametrize(
      ("table", "path"),
      [
          ("results", "test-project.analytics.results"),
          ("crm.results", "test-project.crm.results"),
          ("other-project.crm.results", "other-project.crm.results"),
          ("example.com:shop.crm.results", "example.com:shop.crm.results"),
      ],
  )
  def test_the_table_can_be_in_another_dataset(self, client, table, path):
    assert issue_store._outcomes_path(client, table) == path

  @pytest.mark.parametrize(
      "table", ["", "a`b", "a.b.c.d", "crm.", ".results", "x; DROP", None, 3]
  )
  def test_a_table_name_that_is_not_one_is_never_sent(self, bq, client, table):
    with pytest.raises(ValueError):
      rank_issues_by_outcome(client, table, "order_lost", *MARCH)
    assert bq.queries == []

  @pytest.mark.parametrize(
      ("error", "match", "outcome", "period"),
      [
          (ValueError, "outcome must", " ", MARCH),
          (ValueError, "outcome must", None, MARCH),
          (ValueError, "before end", "order_lost", MARCH[::-1]),
          (ValueError, "before end", "order_lost", (DAY_1, DAY_1)),
          # 01:15 in winter time is half an hour after 01:45 in summer time.
          (
              ValueError,
              "before end",
              "order_lost",
              (_new_york(1, 15, fold=1), _new_york(1, 45, fold=0)),
          ),
          (TypeError, "start must", "order_lost", ("2026-03-01", DAY_1)),
          (
              ValueError,
              "end must have a time zone",
              "order_lost",
              (DAY_1, datetime(2026, 4, 1)),
          ),
      ],
  )
  def test_input_that_is_refused(
      self, bq, client, error, match, outcome, period
  ):
    with pytest.raises(error, match=match):
      rank_issues_by_outcome(client, "results", outcome, *period)
    assert bq.queries == []


PULL = "https://github.com/acme/agent/pull/"
HOUR = timedelta(hours=1)


def _events(bq):
  return bq.rows("agent_issue_events")


def _status(bq):
  """The status of the only issue, in the view and in the list."""
  (row,) = _summary(bq)
  return row["status"]


def _fix(client, issue_id, **changes):
  values = {
      "url": f"{PULL}7",
      "deployment": "march-2",
      "deployed_at": DAY_1,
      **changes,
  }
  record_fix(client, issue_id, **values)


@pytest.fixture
def fetch(client):
  """The ID of an issue without any session."""
  return create_issue(client, FETCH, title="Fetch gives up")


class TestIssueEventsAcceptanceCriteria:
  """The criteria of #1003, in its order."""

  def test_an_issue_without_events_is_open(self, bq, client, fetch):
    assert _events(bq) == []
    assert _status(bq) == "open"
    (issue,) = list_issues(client)
    assert (issue.issue_id, issue.status, issue.fixes) == (fetch, "open", ())

  def test_not_an_issue_stays_out_of_the_list_and_keeps_its_count(
      self, bq, client
  ):
    record_diagnoses(client, [_session(f"s{i}") for i in range(5)])
    fetch = create_issue(client, FETCH)
    record_diagnoses(client, [_session("other", tool="search")])
    search = create_issue(client, SEARCH)
    # Three events of one issue must not multiply its sessions.
    set_issue_status(
        client, fetch, "in_progress", reason="Looking.", decided_at=DAY_1
    )
    _fix(client, fetch)
    set_issue_status(client, fetch, "not_an_issue", reason="A test site.")
    assert [i.issue_id for i in list_issues(client)] == [search]

    record_diagnoses(client, [_session(f"new{i}") for i in range(3)])

    assert [i.issue_id for i in list_issues(client)] == [search]
    summary = {
        row["issue_id"]: (row["status"], row["session_count"])
        for row in _summary(bq)
    }
    assert summary == {fetch: ("not_an_issue", 8), search: ("open", 1)}
    everything = list_issues(client, include_not_an_issue=True)
    assert [(i.issue_id, i.session_count) for i in everything] == [
        (fetch, 8),
        (search, 1),
    ]

  def test_the_same_event_twice_counts_once(self, bq, client, fetch):
    for _ in range(2):
      set_issue_status(
          client,
          fetch,
          "resolved",
          reason="Retries added.",
          decided_by="person",
          decided_at=DAY_1,
      )
      _fix(client, fetch)
    assert [e["event_type"] for e in _events(bq)] == ["status", "fix"]
    # Two writers at once can both pass NOT EXISTS.
    table = "`test-project.analytics.agent_issue_events`"
    bq.db.execute(f"INSERT INTO {table} SELECT * FROM {table}")
    assert len(_events(bq)) == 4
    (issue,) = list_issues(client)
    assert issue.status == _status(bq) == "resolved"
    assert issue.fixes == (IssueFix(f"{PULL}7", "march-2", DAY_1, None),)

  @pytest.mark.parametrize(
      ("one", "other", "expected"),
      [
          ("open", "not_an_issue", "open"),
          ("open", "in_progress", "open"),
          ("in_progress", "resolved", "in_progress"),
          ("resolved", "not_an_issue", "resolved"),
      ],
  )
  @pytest.mark.parametrize("swapped", [False, True])
  def test_equal_times_have_one_result_in_either_order(
      self, bq, client, fetch, one, other, expected, swapped
  ):
    pair = [other, one] if swapped else [one, other]
    # The first call is repeated, as after a lost reply.
    for status in (*pair, pair[0]):
      set_issue_status(
          client,
          fetch,
          status,
          reason="Decided in one meeting.",
          decided_by="person" if status == "resolved" else None,
          decided_at=DAY_1,
      )
    assert len(_events(bq)) == 2
    assert _status(bq) == expected
    (issue,) = list_issues(client)
    assert issue.status == expected

  @pytest.mark.parametrize("given", [{}, {"deployed_at": None}])
  def test_a_fix_needs_the_time_it_was_deployed(self, bq, client, fetch, given):
    bq.queries.clear()
    with pytest.raises(
        ValueError, match="deployed_at is required.*production, not.*merged"
    ):
      record_fix(client, fetch, url=f"{PULL}7", deployment="march-2", **given)
    assert bq.queries == [] and _events(bq) == []
    # Nor is there another time that a caller could give instead.
    times = [n for n in inspect.signature(record_fix).parameters if "_at" in n]
    assert times == ["deployed_at"]

  def test_each_fix_is_selected_by_its_deployment(self, client, fetch):
    second = DAY_1 + timedelta(days=9)
    _fix(
        client,
        fetch,
        url=f"{PULL}9",
        deployment="march-11",
        deployed_at=second,
        agent_version="2.1",
    )
    _fix(client, fetch)
    (issue,) = list_issues(client)
    first_fix = IssueFix(f"{PULL}7", "march-2", DAY_1, None)
    second_fix = IssueFix(f"{PULL}9", "march-11", second, "2.1")
    assert issue.fixes == (first_fix, second_fix)
    by_name = {fix.deployment: fix for fix in issue.fixes}
    assert by_name["march-11"] == second_fix
    assert by_name["march-2"] == first_fix

  def test_a_name_is_stored_only_if_it_is_passed(
      self, bq, client, fetch, monkeypatch
  ):
    who = "robot@acme.example"
    bq._credentials = SimpleNamespace(
        service_account_email=who, signer_email=who, account=who
    )
    bq.get_service_account_email = lambda project=None: who
    for name in ("USER", "LOGNAME", "LNAME", "USERNAME"):
      monkeypatch.setenv(name, who)
    set_issue_status(client, fetch, "in_progress", reason="Looking.")
    _fix(client, fetch)
    assert [e["person_name"] for e in _events(bq)] == [None, None]
    assert who not in repr(_events(bq))
    assert not any("SESSION_USER" in sql for sql, _ in bq.queries)

    set_issue_status(
        client, fetch, "open", reason="Not mine.", person_name="Ana"
    )
    assert [e["person_name"] for e in _events(bq)] == [None, None, "Ana"]


class TestIssueStatus:

  def test_the_latest_decision_counts_even_when_stored_first(
      self, bq, client, fetch
  ):
    set_issue_status(
        client, fetch, "in_progress", reason="b", decided_at=DAY_1 + HOUR
    )
    set_issue_status(
        client, fetch, "not_an_issue", reason="a", decided_at=DAY_1
    )
    assert _status(bq) == "in_progress"

  def test_an_issue_can_be_reopened(self, bq, client, fetch):
    for hours, status in enumerate(("not_an_issue", "open", "not_an_issue")):
      set_issue_status(
          client,
          fetch,
          status,
          reason="We changed our mind.",
          decided_at=DAY_1 + hours * HOUR,
      )
      assert _status(bq) == status
    assert len(_events(bq)) == 3

  @pytest.mark.parametrize("decider", ["person", "production_check"])
  def test_an_event_has_what_was_given(self, bq, client, fetch, decider):
    berlin = datetime(2026, 3, 1, 13, tzinfo=ZoneInfo("Europe/Berlin"))
    set_issue_status(
        client,
        fetch,
        "resolved",
        reason="No failure in a week.",
        decided_by=decider,
        decided_at=berlin,
    )
    (event,) = _events(bq)
    assert re.fullmatch("v1:[0-9a-f]{64}", event.pop("event_id"))
    assert event.pop("created_at") is not None
    assert event == {
        "issue_id": fetch,
        "event_type": "status",
        "status": "resolved",
        "reason": "No failure in a week.",
        "decided_by": decider,
        "person_name": None,
        "decided_at": _micros(DAY_1),
        "change_url": None,
        "deployment": None,
        "deployed_at": None,
        "agent_version": None,
    }
    # The same moment in another zone is the same event.
    set_issue_status(
        client,
        fetch,
        "resolved",
        reason="No failure in a week.",
        decided_by=decider,
        decided_at=DAY_1,
    )
    assert len(_events(bq)) == 1

  def test_another_reason_or_person_is_another_event(self, bq, client, fetch):
    for change in ({}, {"reason": "b"}, {"person_name": "Ana"}):
      values = {"reason": "a", "decided_at": DAY_1, **change}
      set_issue_status(client, fetch, "open", **values)
    assert len(_events(bq)) == 3

  def test_without_a_time_the_time_of_the_call_counts(
      self, bq, client, fetch, monkeypatch
  ):
    for hours in range(2):
      _stop_clock(monkeypatch, DAY_1 + hours * HOUR)
      set_issue_status(client, fetch, "open", reason="a")
    times = [e["decided_at"] for e in _events(bq)]
    assert times == [_micros(DAY_1), _micros(DAY_1 + HOUR)]

  def test_the_ranking_keeps_an_issue_that_is_not_one(self, bq, client):
    record_diagnoses(client, [_session("f1")])
    fetch = create_issue(client, FETCH, title="Fetch")
    set_issue_status(client, fetch, "not_an_issue", reason="A test site.")
    ranking = _rank(bq, client, _outcome("f1"))
    assert [issue.issue_id for issue in ranking.issues] == [fetch]

  def test_events_of_another_issue_are_not_counted(self, bq, client, fetch):
    search = create_issue(client, SEARCH)
    set_issue_status(client, search, "not_an_issue", reason="a")
    _fix(client, search)
    statuses = {row["issue_id"]: row["status"] for row in _summary(bq)}
    assert statuses == {fetch: "open", search: "not_an_issue"}
    (issue,) = list_issues(client)
    assert (issue.issue_id, issue.fixes) == (fetch, ())

  @pytest.mark.parametrize(
      ("error", "match", "change"),
      [
          (ValueError, "status 'closed' is not one", {"status": "closed"}),
          (ValueError, "status 'Open' is not one", {"status": "Open"}),
          (ValueError, "status None is not one", {"status": None}),
          (ValueError, "reason must", {"reason": ""}),
          (ValueError, "reason must", {"reason": " \n"}),
          (ValueError, "reason must", {"reason": None}),
          (ValueError, "issue_id must", {"issue_id": " "}),
          (ValueError, "issue_id must", {"issue_id": None}),
          (ValueError, "needs decided_by", {"status": "resolved"}),
          (
              ValueError,
              "needs decided_by",
              {"status": "resolved", "decided_by": "ana"},
          ),
          (ValueError, "only for", {"decided_by": "person"}),
          (ValueError, "person_name must", {"person_name": " "}),
          (
              ValueError,
              "check has no person_name",
              {
                  "status": "resolved",
                  "decided_by": "production_check",
                  "person_name": "Ana",
              },
          ),
          (TypeError, "decided_at must", {"decided_at": "2026-03-01"}),
          (ValueError, "time zone", {"decided_at": datetime(2026, 3, 1)}),
          (
              ValueError,
              "decided_at must not be in the future",
              {"decided_at": DAY_1 + timedelta(microseconds=1)},
          ),
      ],
  )
  def test_input_that_is_refused(
      self, bq, client, fetch, monkeypatch, error, match, change
  ):
    _stop_clock(monkeypatch, DAY_1)
    bq.queries.clear()
    values = {"issue_id": fetch, "status": "open", "reason": "a", **change}
    with pytest.raises(error, match=match):
      set_issue_status(client, values.pop("issue_id"), **values)
    assert bq.queries == [] and _events(bq) == []

  def test_an_issue_that_does_not_exist(self, bq, client, fetch):
    for call in (
        lambda: set_issue_status(client, "v1:0", "open", reason="a"),
        lambda: _fix(client, "v1:0"),
    ):
      with pytest.raises(ValueError, match="issue 'v1:0' does not exist"):
        call()
    assert _events(bq) == []


class TestFixes:

  def test_a_fix_does_not_change_the_status(self, bq, client, fetch):
    _fix(client, fetch)
    assert _status(bq) == "open"

  @pytest.mark.parametrize(
      "change",
      [
          {"url": f"{PULL}8"},
          {"deployed_at": DAY_1 + HOUR},
          {"agent_version": "2.1"},
      ],
  )
  def test_a_deployment_names_one_fix_of_an_issue(
      self, bq, client, fetch, change
  ):
    _fix(client, fetch)
    with pytest.raises(ValueError, match="another fix.*'march-2'"):
      _fix(client, fetch, **change)
    assert len(_events(bq)) == 1
    # It can have fixed another issue as well.
    search = create_issue(client, SEARCH)
    _fix(client, search, **change)
    assert [len(i.fixes) for i in list_issues(client)] == [1, 1]

  def test_a_fix_with_nanoseconds_can_be_recorded_as_it_was_read(
      self, bq, client, fetch
  ):
    pd = pytest.importorskip("pandas")
    deployed_at = pd.Timestamp("2026-03-01T12:00:00.123456789Z")
    _fix(client, fetch, deployed_at=deployed_at)
    # The client gets the time that was hashed, not one it has to cut itself.
    (sent,) = [
        p.value
        for sql, config in bq.queries
        if _is_event_insert(sql)
        for p in config.query_parameters
        if p.name == "deployed_at"
    ]
    assert type(sent) is datetime
    assert sent == DAY_1 + timedelta(microseconds=123456)
    # Diagnoses and checks hash their times through this one.
    assert issue_store._utc(deployed_at) == sent.isoformat()
    (issue,) = list_issues(client)
    (fix,) = issue.fixes
    assert fix.deployed_at == sent
    _fix(client, fetch, deployed_at=fix.deployed_at)
    _fix(client, fetch, deployed_at=deployed_at)
    assert len(_events(bq)) == 1

  def test_a_time_without_nanoseconds_keeps_its_event_id(
      self, bq, client, fetch
  ):
    # These IDs are stored already, so they must not change.
    _fix(client, fetch)
    _fix(
        client,
        fetch,
        deployment="march-3",
        deployed_at=DAY_1 + timedelta(microseconds=5),
    )
    assert {e["deployment"]: e["event_id"] for e in _events(bq)} == {
        "march-2": "v1:7ff4f8d251771dea6dcef976751ce3c4633b72a00053531cd23aa2d0eaf9f759",
        "march-3": "v1:cad20207eb09449e30b7bfa4c4b10885083fd4fe91f05038735a8f4043e4d9a4",
    }

  @pytest.mark.parametrize(
      "url",
      ["http://git.acme.example/7", "http://git/7", "https://[::1]:8443/7"],
  )
  def test_a_link_can_be_http_and_have_any_host(self, client, fetch, url):
    _fix(client, fetch, url=url)
    (issue,) = list_issues(client)
    assert [fix.url for fix in issue.fixes] == [url]

  @pytest.mark.parametrize("swapped", [False, True])
  def test_of_two_fixes_at_one_time_the_lower_event_id_counts(
      self, bq, client, fetch, swapped
  ):
    numbers = (8, 7) if swapped else (7, 8)
    for number in numbers:
      _fix(client, fetch, url=f"{PULL}{number}", deployment=f"d{number}")
    # Both calls passed NOT EXISTS, with one time on their clocks.
    table = "`test-project.analytics.agent_issue_events`"
    bq.db.execute(
        f"UPDATE {table} SET deployment = 'march-2', created_at = 0,"
        " event_id = CASE change_url WHEN ? THEN 'v1:b' ELSE 'v1:a' END",
        (f"{PULL}7",),
    )
    (issue,) = list_issues(client)
    assert [fix.url for fix in issue.fixes] == [f"{PULL}8"]

  @pytest.mark.parametrize("swapped", [False, True])
  def test_of_two_writers_at_once_the_first_counts(
      self, bq, client, fetch, swapped
  ):
    _fix(client, fetch)
    _fix(client, fetch, url=f"{PULL}8", deployment="other")
    # Both rows get one name, as when both calls passed NOT EXISTS.
    first, second = (8, 7) if swapped else (7, 8)
    table = "`test-project.analytics.agent_issue_events`"
    bq.db.execute(f"UPDATE {table} SET deployment = 'march-2'")
    for created_at, number in enumerate((first, second)):
      bq.db.execute(
          f"UPDATE {table} SET created_at = ? WHERE change_url = ?",
          (created_at, f"{PULL}{number}"),
      )
    (issue,) = list_issues(client)
    assert [fix.url for fix in issue.fixes] == [f"{PULL}{first}"]

  @pytest.mark.parametrize(
      ("error", "match", "change"),
      [
          (ValueError, "url must", {"url": "#7"}),
          (ValueError, "url must", {"url": "javascript:alert(1)"}),
          (ValueError, "url must", {"url": None}),
          (ValueError, "url must", {"url": "https://"}),
          (ValueError, "url must", {"url": "http://   "}),
          (ValueError, "url must", {"url": "https:///acme/pull/7"}),
          (ValueError, "url must", {"url": "https://:443/pull/7"}),
          (ValueError, "url must", {"url": "https://?pull=7"}),
          (ValueError, "url must", {"url": "https://git hub.com/pull/7"}),
          (ValueError, "url must", {"url": "https://git\thub.com/pull/7"}),
          (ValueError, "url must", {"url": "https://github.com\n/pull/7"}),
          (ValueError, "url must", {"url": "https://[::1/pull/7"}),
          (ValueError, "url must", {"url": "ftp://acme.example/7"}),
          (ValueError, "deployment must", {"deployment": " "}),
          (ValueError, "deployment must", {"deployment": None}),
          (ValueError, "agent_version must", {"agent_version": ""}),
          (ValueError, "issue_id must", {"issue_id": ""}),
          (TypeError, "deployed_at must", {"deployed_at": DAY_1.date()}),
          (ValueError, "time zone", {"deployed_at": datetime(2026, 3, 1)}),
          (
              ValueError,
              "deployed_at must not be in the future",
              {"deployed_at": DAY_1 + HOUR},
          ),
      ],
  )
  def test_input_that_is_refused(
      self, bq, client, fetch, monkeypatch, error, match, change
  ):
    _stop_clock(monkeypatch, DAY_1)
    bq.queries.clear()
    values = {"issue_id": fetch, **change}
    with pytest.raises(error, match=match):
      _fix(client, values.pop("issue_id"), **values)
    assert bq.queries == [] and _events(bq) == []


class TestListIssues:

  def test_an_issue_has_the_values_of_the_summary(self, bq, client):
    later = DAY_1 + timedelta(days=7)
    record_diagnoses(client, [_session("s1"), _session("s2", failed_at=later)])
    issue_id = create_issue(client, FETCH, title="Fetch", definition="Gives up")
    (issue,) = list_issues(client)
    assert dataclasses.asdict(issue) == {
        "issue_id": issue_id,
        "title": "Fetch",
        "definition": "Gives up",
        "root_agent_name": "support",
        "failure_category": "tool blockers",
        "rule_id": "TB-UNRECOVERED",
        "tool": "fetch",
        "status": "open",
        "first_seen": DAY_1,
        "last_seen": later,
        "session_count": 2,
        "fixes": (),
        "resolved_by": None,
        "reopened_count": 0,
    }
    (row,) = _summary(bq)
    for name in ("status", "session_count", "first_seen", "last_seen"):
      assert getattr(issue, name) == row[name]

  def test_most_sessions_first_then_by_id(self, bq, client):
    record_diagnoses(client, [_session("s1", tool="b"), _session("s2")])
    record_diagnoses(client, [_session("s3")])
    ids = {
        tool: create_issue(client, dataclasses.replace(FETCH, tool=tool))
        for tool in ("fetch", "a", "b", "c", "d")
    }
    none = sorted(ids[tool] for tool in ("a", "c", "d"))
    listed = [issue.issue_id for issue in list_issues(client)]
    assert listed == [ids["fetch"], ids["b"], *none]

  def test_one_query_that_only_reads(self, bq, client, fetch):
    bq.queries.clear()
    list_issues(client)
    ((sql, _),) = bq.queries
    assert sql.startswith("WITH ")
    assert not re.search(r"\b(CREATE|INSERT|UPDATE|DELETE|MERGE|DROP)\b", sql)

  @pytest.mark.parametrize("value", [None, 1, "yes"])
  def test_the_filter_is_true_or_false(self, bq, client, value):
    with pytest.raises(TypeError, match="include_not_an_issue"):
      list_issues(client, include_not_an_issue=value)
    assert bq.queries == []

  @pytest.mark.parametrize(
      "present",
      [
          (),
          ("_EVIDENCE_DDL",),
          ("_ISSUES_DDL",),
          ("_EVENTS_DDL",),
          ("_EVENTS_DDL", "_EVIDENCE_DDL"),
          ("_EVENTS_DDL", "_ISSUES_DDL"),
      ],
  )
  def test_another_missing_table_is_an_error(self, bq, client, present):
    """With or without the events table, which BigQuery can name first."""
    for name in present:
      issue_store._run(client, getattr(issue_store, name))
    before = bq.tables()
    bq.queries.clear()
    with pytest.raises(NotFound, match="agent_issue(s|_evidence) was not"):
      list_issues(client)
    assert bq.tables() == before
    assert all(sql.startswith("WITH ") for sql, _ in bq.queries)
    assert len(bq.queries) == (1 if "_EVENTS_DDL" in present else 2)

  @pytest.mark.parametrize(
      ("project", "dataset"),
      [
          ("test-project", "analytics"),
          ("example.com:test-project", "analytics"),
          ("agent-issue-events", "agent_issue_events"),
      ],
  )
  @pytest.mark.parametrize("separator", [":", "."])
  @pytest.mark.parametrize("wrap", ["{}", "404 {} in location US", "{}\n\nx"])
  def test_only_the_missing_events_table_is_done_without(
      self, bq, project, dataset, separator, wrap
  ):
    store = SimpleNamespace(
        project_id=project, dataset_id=dataset, bq_client=bq
    )
    path = f"{project}{separator}{dataset}."
    message = wrap.format(f"Not found: Table {path}%s was not found")
    # Some versions of the client add the query, which names all the tables.
    query = issue_store._LIST_ISSUES_SQL.format(
        project=project, dataset=dataset
    )

    def answer(table):
      calls = []

      def fail(sql, job_config=None):
        calls.append(sql)
        if len(calls) == 1:
          raise NotFound(f"{message % table}\n{query}")
        return SimpleNamespace(result=lambda: iter(()))

      bq.query = fail
      return calls

    calls = answer("agent_issue_events")
    assert list_issues(store) == ()
    assert len(calls) == 2
    assert f"`{project}.{dataset}.agent_issue_events`" not in calls[1]
    for other in (
        "agent_issues",
        "agent_issue_evidence",
        "agent_issue_events2",
    ):
      calls = answer(other)
      with pytest.raises(NotFound, match=other):
        list_issues(store)
      assert len(calls) == 1

  @pytest.mark.parametrize(
      "message",
      [
          "Not found: Dataset test-project:agent_issue_events was not found",
          "Not found: Table other:analytics.agent_issue_events was not found",
          "Not found: Table test-project:b.agent_issue_events was not found",
          "Not found: Job test-project:US.agent_issue_events",
      ],
  )
  def test_another_resource_of_that_name_is_an_error(self, bq, client, message):
    calls = []

    def fail(sql, job_config=None):
      calls.append(sql)
      raise NotFound(message)

    bq.query = fail
    with pytest.raises(NotFound):
      list_issues(client)
    assert len(calls) == 1

  def test_a_dot_in_the_project_is_only_a_dot(self, bq):
    store = SimpleNamespace(
        project_id="example.com:p", dataset_id="analytics", bq_client=bq
    )
    calls = []

    def fail(sql, job_config=None):
      calls.append(sql)
      raise NotFound(_not_found("exampleXcom:p:analytics.agent_issue_events"))

    bq.query = fail
    with pytest.raises(NotFound, match="exampleXcom"):
      list_issues(store)
    assert len(calls) == 1

  def test_both_queries_have_the_same_columns(self, bq, client, fetch):
    """The parts without the table have its columns, in order and by type."""
    names = []
    for sql in (
        issue_store._LIST_ISSUES_SQL,
        issue_store._LIST_WITHOUT_EVENTS_SQL,
    ):
      parameter = bigquery.ScalarQueryParameter(
          "include_not_an_issue", "BOOL", True
      )
      (row,) = issue_store._run(client, sql, [parameter]).result()
      assert (row["status"], row["deployment"]) == ("open", None)
      names.append(list(row.keys()))
    assert names[0] == names[1]
    assert names[0][-7:] == [
        "status",
        "resolved_by",
        "reopened_count",
        "change_url",
        "deployment",
        "deployed_at",
        "agent_version",
    ]
    # SQLite has no types to compare, so they are read from the statements.
    types = dict(
        re.findall(r"(\w+) (STRING|TIMESTAMP)", issue_store._EVENTS_DDL)
    )
    parts = issue_store._NO_EVENTS_CTES.split("ranked_fixes AS")
    real = (issue_store._RANKED_STATUSES_CTE, issue_store._RANKED_FIXES_CTE)
    for part, cte in zip(parts, real):
      casts = re.findall(r"CAST\(NULL AS (\w+)\) AS (\w+)", part)
      assert casts and all(types[name] == kind for kind, name in casts)
      wanted = re.findall(r"^    (?:.* AS )?(\w+),?$", cte, re.M)
      given = re.findall(r"^    .* AS (\w+),?$", part, re.M)
      assert given == wanted


def _old_view():
  """The view as versions before #1003 created it."""
  sql = issue_store._SUMMARY_VIEW_SQL
  for added in (
      ",\n" + issue_store._RANKED_STATUSES_CTE,
      ",\n" + issue_store._REOPENINGS_CTE,
      ",\n  COALESCE(statuses.status, 'open') AS status",
      ",\n  CASE WHEN statuses.status = 'resolved' THEN statuses.decided_by END"
      "\n    AS resolved_by",
      ",\n  COALESCE(reopenings.reopened_count, 0) AS reopened_count",
      "LEFT JOIN ranked_statuses AS statuses\n"
      "  ON statuses.issue_id = issues.issue_id\n"
      "  AND statuses.status_rank = 1\n",
      "LEFT JOIN reopenings\n  ON reopenings.issue_id = issues.issue_id\n",
      ",\n  statuses.status,\n  statuses.decided_by,\n"
      "  reopenings.reopened_count",
  ):
    assert sql.count(added) == 1
    sql = sql.replace(added, "")
  return sql


class TestUpgrade:
  """A dataset in which an earlier version created an issue."""

  @pytest.fixture
  def issue_id(self, bq, client, monkeypatch):
    old = (
        issue_store._EVIDENCE_DDL,
        issue_store._ISSUES_DDL,
        _old_view(),
    )
    with monkeypatch.context() as patch:
      patch.setattr(issue_store, "_ISSUE_OBJECTS", old)
      record_diagnoses(client, [_session()])
      return create_issue(client, FETCH)

  @pytest.mark.parametrize(
      "failed_at, diagnosed_at, replaced",
      [
          (DAY_1 - HOUR, DAY_1 + 2 * HOUR, False),
          (DAY_1, DAY_1 - HOUR, True),
          (DAY_1 + HOUR, DAY_1 - HOUR, True),
      ],
      ids=["an earlier failure", "the same failure", "a later failure"],
  )
  def test_a_table_from_before_session_time(
      self, bq, client, monkeypatch, failed_at, diagnosed_at, replaced
  ):
    """It is upgraded as the guide says, and its rows keep their place."""
    column = "  session_time TIMESTAMP,\n"
    assert issue_store._EVIDENCE_DDL.count(column) == 1
    table = "test-project.analytics.agent_issue_evidence"
    insert = bq.insert_rows_json

    def without_the_column(path, rows, row_ids=None):
      rows = [
          {k: v for k, v in row.items() if k != "session_time"} for row in rows
      ]
      return insert(path, rows, row_ids)

    with monkeypatch.context() as patch:
      old = (issue_store._EVIDENCE_DDL.replace(column, ""),)
      patch.setattr(issue_store, "_ISSUE_OBJECTS", old)
      patch.setattr(bq, "insert_rows_json", without_the_column)
      record_diagnoses(client, [_session(diagnosed_at=DAY_1 + HOUR)])
    assert "session_time" not in _evidence(bq)[0]

    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    (sql,) = re.findall(r"`(ALTER TABLE [^`]+)`", guide.read_text())
    # SQLite adds a column without IF NOT EXISTS only.
    sql = sql.replace("...", f"`{table}`").replace("IF NOT EXISTS ", "")
    bq.db.execute(sql)
    create_issue(client, FETCH)
    assert [i.session_count for i in list_issues(client)] == [1]
    assert _evidence(bq)[0]["session_time"] is None

    newer = _session(
        tool="search", failed_at=failed_at, diagnosed_at=diagnosed_at
    )
    record_diagnoses(client, [newer])
    assert _evidence(bq)[1]["session_time"] is not None
    counts = [i.session_count for i in list_issues(client)]
    assert counts == [0 if replaced else 1]

  def test_the_list_works_before_the_first_event(self, bq, client, issue_id):
    bq.queries.clear()
    for _ in range(2):
      (issue,) = list_issues(client)
      assert (issue.status, issue.session_count) == ("open", 1)
    # It asks again without the table, and creates nothing.
    assert [sql.split()[0] for sql, _ in bq.queries] == ["WITH"] * 4
    assert "agent_issue_events" not in bq.tables()

  def test_the_list_is_the_same_once_the_table_exists(
      self, bq, client, issue_id
  ):
    before = list_issues(client)
    assert [i.issue_id for i in before] == [issue_id]
    assert before == list_issues(client, include_not_an_issue=True)
    issue_store._run(client, issue_store._EVENTS_DDL)
    assert list_issues(client) == before

  def test_an_old_view_is_reported_and_left_alone(
      self, bq, client, issue_id, caplog
  ):
    before = _summary(bq)
    assert "status" not in before[0]
    with caplog.at_level(logging.WARNING):
      set_issue_status(client, issue_id, "not_an_issue", reason="a")
      _fix(client, issue_id)
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
    assert "agent_issues_summary was created by an earlier" in caplog.text
    assert "Drop it" in caplog.text
    # The status is stored, and the list has it.
    assert _summary(bq) == before
    assert list_issues(client) == ()
    (issue,) = list_issues(client, include_not_an_issue=True)
    assert (issue.status, len(issue.fixes)) == ("not_an_issue", 1)

    caplog.clear()
    bq.db.execute("DROP VIEW `test-project.analytics.agent_issues_summary`")
    set_issue_status(client, issue_id, "in_progress", reason="b")
    assert _status(bq) == "in_progress"
    assert caplog.records == []

  def test_a_view_with_only_a_status_is_reported_too(
      self, bq, client, issue_id, caplog
  ):
    view = "test-project.analytics.agent_issues_summary"
    bq.db.execute(f"DROP VIEW `{view}`")
    bq.db.execute(f"CREATE VIEW `{view}` AS SELECT 'open' AS status")
    with caplog.at_level(logging.WARNING):
      _fix(client, issue_id)
    assert "does not have: resolved_by, reopened_count." in caplog.text

  def test_a_failed_look_at_the_view_does_not_lose_the_event(
      self, bq, client, issue_id, caplog, monkeypatch
  ):
    def refused(path):
      raise Forbidden("no bigquery.tables.get")

    monkeypatch.setattr(bq, "get_table", refused)
    with caplog.at_level(logging.WARNING):
      _fix(client, issue_id)
    assert "no bigquery.tables.get" in caplog.text
    assert len(_events(bq)) == 1


def _affected(bq, *counts):
  """Makes the client report these numbers for the next event inserts."""
  query, counts = bq.query, list(counts)

  def reported(sql, job_config=None):
    job = query(sql, job_config)
    if _is_event_insert(sql) and counts:
      job.num_dml_affected_rows = counts.pop(0)
    return job

  bq.query = reported


def _is_event_insert(sql):
  return sql.startswith("INSERT") and "agent_issue_events` (" in sql


def _sent(bq):
  """The kinds of statement sent after the tables were created."""
  return [
      "insert" if _is_event_insert(sql) else "ask"
      for sql, _ in bq.queries
      if not sql.startswith("CREATE")
  ]


_WRITES = [
    lambda client, issue_id: set_issue_status(
        client, issue_id, "in_progress", reason="a", decided_at=DAY_1
    ),
    _fix,
]


@pytest.mark.parametrize("write", _WRITES, ids=["status", "fix"])
class TestWritersAtOnce:

  def test_an_event_that_is_new_takes_one_insert(
      self, bq, client, fetch, write
  ):
    bq.queries.clear()
    write(client, fetch)
    assert _sent(bq) == ["insert"]
    bq.queries.clear()
    write(client, fetch)
    assert _sent(bq) == ["insert", "ask"]
    assert len(_events(bq)) == 1

  def test_an_issue_created_after_the_insert(self, bq, client, write):
    """The insert finds no issue, and the next statement finds one."""
    issue_id = issue_store._issue_id(FETCH)

    def create_first(sql):
      if sql.startswith("SELECT"):
        bq.before = lambda sql: None
        sent = list(bq.queries)
        create_issue(client, FETCH)
        bq.queries[:] = sent

    bq.before = create_first
    write(client, issue_id)
    assert _sent(bq) == ["insert", "ask", "insert"]
    (event,) = _events(bq)
    assert event["issue_id"] == issue_id

  def test_a_row_that_is_never_stored_is_an_error(
      self, bq, client, fetch, write
  ):
    query = bq.query

    def lose(sql, job_config=None):
      job = query(sql, job_config)
      if _is_event_insert(sql):
        bq.db.execute("DELETE FROM `test-project.analytics.agent_issue_events`")
        job.num_dml_affected_rows = 0
      return job

    bq.query = lose
    bq.queries.clear()
    with pytest.raises(RuntimeError, match="did not store.*repeat the call"):
      write(client, fetch)
    assert _sent(bq) == ["insert", "ask"] * 2

  def test_no_count_is_not_taken_for_a_row(self, bq, client, fetch, write):
    _affected(bq, None, None)
    bq.queries.clear()
    with pytest.raises(ValueError, match="'v1:0' does not exist"):
      write(client, "v1:0")
    assert _sent(bq) == ["insert", "ask"]
    # Here the row was stored, so it is not added again.
    bq.queries.clear()
    write(client, fetch)
    assert _sent(bq) == ["insert", "ask"]
    assert len(_events(bq)) == 1


class TestIssueEventStatements:

  def test_the_question_has_its_own_parameters(self, bq, client, fetch):
    _fix(client, fetch)
    _fix(client, fetch)
    sql, config = bq.queries[-1]
    given = {p.name: (p.type_, p.value) for p in config.query_parameters}
    assert given == {
        "event_id": ("STRING", _events(bq)[0]["event_id"]),
        "issue_id": ("STRING", fetch),
        "deployment": ("STRING", "march-2"),
    }
    assert set(re.findall(r"@(\w+)", sql)) == set(given)

  def test_values_are_parameters_and_never_sql(self, bq, client, fetch):
    nasty = "x'; DROP TABLE `t`; -- {project} \\"
    set_issue_status(client, fetch, "open", reason=nasty, person_name=nasty)
    _fix(
        client,
        fetch,
        url=f"{PULL}{nasty}",
        deployment=nasty,
        agent_version=nasty,
    )
    with pytest.raises(ValueError, match="does not exist"):
      set_issue_status(client, nasty, "open", reason="a")
    assert all("DROP" not in sql for sql, _ in bq.queries)
    (issue,) = list_issues(client)
    assert issue.fixes == (IssueFix(f"{PULL}{nasty}", nasty, DAY_1, nasty),)
    assert _events(bq)[0]["reason"] == nasty

  def test_rows_are_only_ever_added(self, bq, client, fetch):
    _fix(client, fetch)
    before = _events(bq)
    set_issue_status(client, fetch, "open", reason="a")
    assert _events(bq)[0] == before[0]
    for sql, _ in bq.queries:
      assert not re.search(r"\b(UPDATE|DELETE|MERGE|TRUNCATE|DROP)\b", sql)

  def test_names_that_are_not_ids_are_never_sent(self, bq):
    wrapper = SimpleNamespace(
        project_id="p`; x", dataset_id="analytics", bq_client=bq
    )
    for call in (
        lambda: set_issue_status(wrapper, "v1:0", "open", reason="a"),
        lambda: _fix(wrapper, "v1:0"),
        lambda: list_issues(wrapper),
    ):
      with pytest.raises(ValueError, match="project_id must be one"):
        call()
    assert bq.queries == []

  def test_jobs_carry_the_sdk_label(self, bq, client, fetch):
    bq.queries.clear()
    _fix(client, fetch)
    list_issues(client)
    assert {c.labels["sdk_feature"] for _, c in bq.queries} == {"issue-store"}

  def test_case_is_never_ignored(self, bq, client):
    bq.default_collation = "COLLATE NOCASE"
    fetch = create_issue(client, FETCH)
    _fix(client, fetch, deployment="A")
    _fix(client, fetch, deployment="a", url=f"{PULL}8")
    (issue,) = list_issues(client)
    assert [fix.deployment for fix in issue.fixes] == ["A", "a"]
    # Two issues whose IDs differ by case only, which a table can hold.
    with pytest.raises(ValueError, match="does not exist"):
      set_issue_status(client, fetch.upper(), "not_an_issue", reason="a")
    table = "`test-project.analytics.agent_issue_events`"
    set_issue_status(client, fetch, "not_an_issue", reason="a")
    bq.db.execute(f"UPDATE {table} SET issue_id = upper(issue_id)")
    assert _status(bq) == "open"
    (issue,) = list_issues(client)
    assert (issue.status, issue.fixes) == ("open", ())

  def test_the_guide(self, bq, client, fetch):
    """Its example runs, and its table has the columns of the real one."""
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    text = guide.read_text(encoding="utf-8")
    section = text.split("## Record what you decided\n")[1].split("\n## ")[0]
    (code,) = re.findall(r"```python\n(.*?)```", section, re.S)
    names = {"client": client, "issue_id": fetch}
    exec(code, names)
    (issue,) = list_issues(client)
    assert issue.status == "in_progress"
    assert names["fixes"] == {"support-2026-03-02": issue.fixes[0]}

    table = section.split("has one row per event:")[1]
    listed = re.findall(r"^\| ((?:`\w+`(?:, )?)+) \|", table, re.M)
    columns = re.findall(r"(\w+) (?:STRING|TIMESTAMP)", issue_store._EVENTS_DDL)
    assert re.findall(r"`(\w+)`", " ".join(listed)) == columns


def _finish(client, name, ended, *, passed=0, unclear=0, **tools):
  """Records sessions that ended at ``ended``, with their diagnoses.

  ``tools`` has the number of sessions in which each tool failed.
  """
  checked = [_check(f"{name}-ok{i}", ended=ended) for i in range(passed)]
  checked += [
      _check(f"{name}-unclear{i}", "failed_unclear", ended=ended)
      for i in range(unclear)
  ]
  failed = []
  for tool, count in tools.items():
    for i in range(count):
      session_id = f"{name}-{tool}{i}"
      rows = _end_at(_failed_call(session_id, tool), ended)
      # The exclusions are part of the judge's ID, so they are those of _check.
      diagnosis = diagnose_failed_session(
          rows, _judge(), exclusions=["gold_wrong"]
      )
      failed.append(_session(session_id, rows=rows, diagnosis=diagnosis))
      checked.append(
          _check(
              session_id,
              "failed_clear",
              session_events=rows,
              diagnosis=diagnosis,
          )
      )
  record_diagnoses(client, failed)
  record_checked_sessions(client, checked)


def _issue(client, tool, **fields):
  fields = dataclasses.replace(FETCH, tool=tool, **fields)
  return create_issue(client, fields, title=tool)


def _marks(result):
  return {issue.title: issue.mark for issue in result.others}


# One day before and after the deployment at DAY_1.
BEFORE = DAY_1 - timedelta(days=1)
AFTER = DAY_1 + timedelta(days=1)


@pytest.fixture
def fixed(client, fetch):
  """The ID of the issue that the deployment "march-2" fixed at DAY_1."""
  _fix(client, fetch)
  return fetch


class TestAfterFixAcceptanceCriteria:
  """The criteria of #1007, in its order."""

  def test_a_busier_week_is_not_a_regression(self, client, fixed):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=19, search=1)
    _finish(client, "b", AFTER, passed=57, search=3)
    # A second check of a session adds no session.
    _finish(client, "b", AFTER, passed=57)
    result = issues_after_fix(client, fixed, "march-2")
    assert result.after.checked_sessions == 60
    (search,) = result.others
    assert (search.affected_before, search.affected_after) == (1, 3)
    assert (search.rate_before, search.rate_after) == (5, 5)
    assert (search.change, search.mark) == (0, "not_worse")

  @pytest.mark.parametrize(
      "name", ["rules_version", "judge_id", "taxonomy_version", "sdk_version"]
  )
  def test_a_changed_check_can_not_be_compared(self, bq, client, fixed, name):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=19, search=1)
    _finish(client, "b", AFTER, passed=10, search=10)
    table = "`test-project.analytics.agent_session_checks`"
    bq.db.execute(
        f"UPDATE {table} SET {name} = 'other'"
        " WHERE session_id LIKE 'b-search%'"
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.changed_versions == (name,)
    assert _marks(result) == {"search": None}
    assert result.others[0].change == 45
    assert (
        f"can't be compared. Not the same for all checks and diagnoses: {name}"
        in result.summary()
    )

  def test_a_later_issue_leaves_the_unclear_number_alone(self, client, fixed):
    _finish(client, "a", BEFORE, passed=19, unclear=2, search=1)
    _finish(client, "b", AFTER, passed=18, unclear=5, search=2)
    first = issues_after_fix(client, fixed, "march-2")
    _issue(client, "search")
    second = issues_after_fix(client, fixed, "march-2")
    assert (first.others, _marks(second)) == ((), {"search": "worse"})
    for result in (first, second):
      assert result.before.unclear_sessions == 2
      assert result.after.unclear_sessions == 5
      # They are in no rate.
      assert result.before.checked_sessions == 20
      assert result.after.checked_sessions == 20

  def test_a_lower_total_does_not_hide_an_issue_that_grew(self, client, fixed):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=9, fetch=10, search=1)
    _finish(client, "b", AFTER, passed=16, search=4)
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.fixed.issue_id, result.fixed.mark) == (fixed, None)
    assert (result.fixed.rate_before, result.fixed.rate_after) == (50, 0)
    assert result.fixed.change == -50
    assert "fewer than" not in result.summary()
    (search,) = result.others
    assert (search.rate_before, search.rate_after) == (5, 20)
    assert (search.change, search.mark) == (15, "worse")

  def test_equal_changes_are_sorted_by_issue_id(self, client, fixed):
    # One more of 30 each. In floats, no two of these changes are equal.
    before = {"a": 1, "b": 2, "c": 3, "d": 5, "e": 7}
    ids = [_issue(client, tool) for tool in before]
    _finish(client, "a", BEFORE, passed=12, **before)
    _finish(
        client, "b", AFTER, passed=7, **{t: n + 1 for t, n in before.items()}
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert [issue.issue_id for issue in result.others] == sorted(ids)


class TestIssuesAfterFix:

  def test_the_first_mark_that_applies_counts(self, client, fixed):
    for tool in ("old", "new", "worse", "same", "gone"):
      _issue(client, tool)
    # Seen before both periods, so its return is not new.
    _finish(client, "x", DAY_1 - timedelta(days=30), old=1)
    _finish(client, "a", BEFORE, passed=95, worse=2, same=2, gone=1)
    _finish(client, "b", AFTER, passed=93, old=1, new=1, worse=3, same=2)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {
        "old": "worse",
        "new": "new",
        "worse": "worse",  # From 2% to 3% is exactly one point.
        "same": "not_worse",
        "gone": "not_worse",
    }
    assert [issue.title for issue in result.others][3:] == ["same", "gone"]
    stricter = issues_after_fix(client, fixed, "march-2", min_increase=1.5)
    assert _marks(stricter)["worse"] == "not_worse"
    assert _marks(stricter)["new"] == "new"
    few = issues_after_fix(client, fixed, "march-2", min_sessions=101)
    assert set(_marks(few).values()) == {"not_enough_data"}
    assert "fewer than 101 checked sessions" in few.summary()

  def test_an_increase_of_exactly_the_limit_is_worse(self, client, fixed):
    # From 4 to 7 of 30 is a little less than 10 points in floats.
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=26, search=4)
    _finish(client, "b", AFTER, passed=23, search=7)
    result = issues_after_fix(client, fixed, "march-2", min_increase=10)
    assert _marks(result) == {"search": "worse"}

  def test_a_limit_with_decimals_is_met_exactly(self, client, fixed):
    # 1 of 125 is 0.8%, and the float 0.8 is a little more than that.
    _issue(client, "search")
    _finish(client, "x", DAY_1 - timedelta(days=30), search=1)
    _finish(client, "a", BEFORE, passed=20)
    _finish(client, "b", AFTER, passed=124, search=1)
    result = issues_after_fix(client, fixed, "march-2", min_increase=0.8)
    assert _marks(result) == {"search": "worse"}

  @pytest.mark.parametrize("before, after", [(19, 20), (20, 19), (0, 20)])
  def test_too_few_sessions_on_either_side(self, client, fixed, before, after):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=before)
    _finish(client, "b", AFTER, passed=after - 5, search=5)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "not_enough_data"}
    lines = result.summary().splitlines()
    (line,) = [line for line in lines if "fewer than 20 checked" in line]
    assert line.startswith("fixed: ")
    if not before:
      (search,) = result.others
      assert (search.rate_before, search.rate_after) == (None, 25)
      assert search.change is None
      assert "search: 0 of 0 -> 5 of 20 (25.0%)\n" in result.summary()

  def test_a_session_is_on_the_side_on_which_it_ended(self, client, fixed):
    tick = timedelta(microseconds=1)
    week = timedelta(days=7)
    _finish(client, "early", DAY_1 - week - tick, passed=1)
    _finish(client, "first", DAY_1 - week, passed=1)
    _finish(client, "last", DAY_1 - tick, fetch=1)
    # It failed before the deployment and its last row is at that moment.
    _finish(client, "across", DAY_1, fetch=1)
    _finish(client, "end", DAY_1 + week - tick, passed=1)
    _finish(client, "late", DAY_1 + week, passed=1)
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.before.start, result.before.end) == (DAY_1 - week, DAY_1)
    assert (result.after.start, result.after.end) == (DAY_1, DAY_1 + week)
    assert result.before.checked_sessions == 2
    assert result.after.checked_sessions == 2
    assert (result.fixed.affected_before, result.fixed.affected_after) == (1, 1)

  def test_sessions_that_failed_before_the_deployment_are_shown(
      self, client, fixed
  ):
    _issue(client, "search")
    tick = timedelta(microseconds=1)
    # The failure is logged before the last row, here by ``gap``.
    rows = _failed_call("s1")
    failed = next(r for r in rows if r["event_type"] == "TOOL_ERROR")
    gap = rows[-1]["timestamp"] - failed["timestamp"]
    _finish(client, "x", DAY_1 - timedelta(days=30), search=1)
    _finish(client, "a", BEFORE, passed=19, fetch=1)
    _finish(client, "across", DAY_1 + gap - tick, search=2)
    _finish(client, "at", DAY_1 + gap, search=1)
    _finish(client, "b", AFTER, passed=16, fetch=1)
    result = issues_after_fix(client, fixed, "march-2")
    (search,) = result.others
    assert result.fixed.prior_failure_sessions == 0
    assert (search.affected_after, search.prior_failure_sessions) == (3, 2)
    # They stay in the rate and in the mark.
    assert (search.rate_after, search.mark) == (15, "worse")
    lines = result.summary().splitlines()
    (line,) = [line for line in lines if "search" in line]
    assert line.endswith(
        ", 2 of the sessions after it had already failed before the deployment"
    )
    assert sum("failed before" in line for line in lines) == 1

  @pytest.mark.parametrize("window_days", [7, 1e12])
  def test_both_periods_are_shortened(
      self, monkeypatch, client, fixed, window_days
  ):
    _finish(client, "a", DAY_1 - timedelta(days=3), passed=1)
    _finish(client, "b", BEFORE, passed=1)
    now = DAY_1 + timedelta(days=2)
    _stop_clock(monkeypatch, now)
    result = issues_after_fix(client, fixed, "march-2", window_days)
    assert result.before.start == DAY_1 - timedelta(days=2)
    assert result.after.end == now
    assert result.before.checked_sessions == 1

  def test_a_deployment_ahead_of_this_clock_has_empty_periods(
      self, monkeypatch, client, fixed
  ):
    _finish(client, "a", BEFORE, passed=1)
    _stop_clock(monkeypatch, DAY_1 - timedelta(seconds=2))
    result = issues_after_fix(client, fixed, "march-2")
    for period in (result.before, result.after):
      assert (period.start, period.end) == (DAY_1, DAY_1)
      assert period.checked_sessions == 0

  def test_only_sessions_and_issues_of_the_same_agent(self, client, fixed):
    _issue(client, "search", root_agent_name="sales")
    rows = _failed_call("s1", attributes={"root_agent_name": "sales"})
    identity = TraceIdentity("s1", "alice", "sales")
    other = _check(session_events=_end_at(rows, AFTER), identity=identity)
    record_checked_sessions(client, [other, _check("s2", ended=AFTER)])
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.others, result.after.checked_sessions) == ((), 1)

  def test_only_the_newest_check_counts(self, client, fixed):
    """A session that a later check passed keeps its diagnosis."""
    _finish(client, "b", AFTER, fetch=2)
    passed = _check("b-fetch0", ended=AFTER)
    record_checked_sessions(client, [passed])
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.fixed.affected_after, result.after.checked_sessions) == (
        1,
        2,
    )

  def test_unfinished_and_excluded_checks_are_in_no_rate(self, client, fixed):
    record_checked_sessions(
        client,
        [
            _check("s1", ended=AFTER),
            _check("s2", "excluded", ended=AFTER),
            _check("s5", "excluded", ended=AFTER),
            _check("s6", "excluded", ended=BEFORE),
            # Not finished, so its other rules change nothing.
            _check("s3", "not_finished", ended=AFTER, rules_version="2"),
            _check("s4", "not_finished", ended=AFTER, rules_version="2"),
        ],
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.after.checked_sessions == 1
    assert result.before.not_finished_sessions == 0
    assert result.after.not_finished_sessions == 2
    assert result.before.excluded_sessions == 1
    assert result.after.excluded_sessions == 2
    assert ", 1 excluded, 0 not finished" in result.summary()
    assert result.after.unclear_sessions == 0
    assert result.changed_versions == ()

  def test_an_issue_only_in_sessions_across_the_deployment_is_new(
      self, client, fixed
  ):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=20)
    _finish(client, "across", DAY_1, passed=19, search=1)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "new"}
    assert result.others[0].prior_failure_sessions == 1

  def test_a_session_that_ended_after_both_periods_is_no_earlier_one(
      self, client, fixed
  ):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=20)
    _finish(client, "b", AFTER, passed=19, search=1)
    # It failed before the deployment and ended 30 days after it.
    rows = _end_at(_failed_call("long", "search"), DAY_1)
    rows[-1]["timestamp"] += timedelta(days=30)
    session = _session("long", rows=rows)
    record_diagnoses(client, [session])
    record_checked_sessions(
        client,
        [
            _check(
                "long",
                "failed_clear",
                session_events=rows,
                diagnosis=session.diagnosis,
            )
        ],
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "new"}

  def test_an_older_diagnosis_without_a_check_is_an_earlier_session(
      self, client, fixed
  ):
    _issue(client, "search")
    rows = _end_at(_failed_call("old", "search"), BEFORE)
    record_diagnoses(client, [_session("old", rows=rows)])
    _finish(client, "a", BEFORE, passed=20)
    _finish(client, "b", AFTER, passed=19, search=1)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "worse"}

  @pytest.mark.parametrize("newest", ["passed", "excluded"])
  def test_a_session_that_is_no_longer_a_clear_failure_is_no_earlier_one(
      self, client, fixed, newest
  ):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=20, search=1)
    checked_again = _check("a-search0", newest, ended=BEFORE)
    record_checked_sessions(client, [checked_again])
    # Half a point, so only ``new`` can show it.
    _finish(client, "b", AFTER, passed=199, search=1)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "new"}

  def test_an_issue_first_seen_after_both_periods_is_not_new(
      self, client, fixed
  ):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=20)
    _finish(client, "b", AFTER, passed=20)
    _finish(client, "c", DAY_1 + timedelta(days=30), search=1)
    result = issues_after_fix(client, fixed, "march-2")
    assert _marks(result) == {"search": "not_worse"}

  def test_issues_marked_not_an_issue_are_compared(self, client, fixed):
    search = _issue(client, "search")
    _finish(client, "b", AFTER, passed=1)
    for issue_id in (fixed, search):
      set_issue_status(client, issue_id, "not_an_issue", reason="a")
    result = issues_after_fix(client, fixed, "march-2")
    assert [issue.issue_id for issue in result.others] == [search]

  def test_an_issue_stored_twice_counts_once(self, bq, client, fixed):
    _finish(client, "b", AFTER, fetch=1)
    table = "`test-project.analytics.agent_issues`"
    bq.db.execute(f"INSERT INTO {table} SELECT * FROM {table}")
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.fixed.affected_after, result.others) == (1, ())

  def test_a_diagnosed_session_without_a_check_is_not_counted(
      self, client, fixed
  ):
    _finish(client, "b", AFTER, passed=1)
    rows = _end_at(_failed_call("s1"), AFTER)
    record_diagnoses(client, [_session("s1", rows=rows)])
    assert issues_after_fix(client, fixed, "march-2").fixed.affected_after == 0

  def test_a_view_with_the_old_order_changes_nothing(self, bq, client, fixed):
    """The queries read the checks, so nobody has to drop the view first."""
    _finish(client, "a", BEFORE, passed=10, fetch=10)
    _finish(client, "b", AFTER, passed=20)
    seen = AFTER + timedelta(days=1)
    more = _check("s1", "passed", ended=AFTER, checked_at=seen)
    less = _check("s1", "excluded", ended=AFTER - HOUR, checked_at=seen + HOUR)
    record_checked_sessions(client, [more, less])
    result = issues_after_fix(client, fixed, "march-2")
    assert (result.after.checked_sessions, result.after.excluded_sessions) == (
        21,
        0,
    )

    name = "`test-project.analytics.agent_checked_sessions`"
    (sql,) = bq.db.execute(
        "SELECT sql FROM sqlite_master"
        " WHERE name = 'test-project.analytics.agent_checked_sessions'"
    ).fetchone()
    newest = "ORDER BY checked_at DESC"
    assert sql.count("ORDER BY session_time DESC, checked_at DESC") == 1
    bq.db.execute(f"DROP VIEW {name}")
    bq.db.execute(
        sql.replace("ORDER BY session_time DESC, checked_at DESC", newest)
    )
    rows = bq.db.execute(f"SELECT result FROM {name} WHERE session_id = 's1'")
    assert [tuple(row) for row in rows] == [("excluded",)]
    assert issues_after_fix(client, fixed, "march-2") == result

  def test_periods_without_a_failure_or_a_name_are_compared(
      self, client, fixed
  ):
    """Passed sessions have no judge, which is not another judge."""
    _finish(client, "a", BEFORE, passed=10, fetch=10)
    _finish(client, "b", AFTER, passed=20)
    result = issues_after_fix(client, fixed, "march-2")
    assert result.changed_versions == ()

  @pytest.mark.parametrize("name", ["rules_version", "sdk_version"])
  def test_a_named_version_differs_from_an_unnamed_one(
      self, bq, client, fixed, name
  ):
    _finish(client, "a", BEFORE, passed=1)
    _finish(client, "b", AFTER, passed=1)
    table = "`test-project.analytics.agent_session_checks`"
    for value, session_id in ((None, "a-ok0"), ("2", "b-ok0")):
      bq.db.execute(
          f"UPDATE {table} SET {name} = ? WHERE session_id = ?",
          (value, session_id),
      )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.changed_versions == (name,)

  def test_another_judge_is_noticed_on_an_excluded_session(
      self, bq, client, fixed
  ):
    """It may be why the failures are gone."""
    _finish(client, "a", BEFORE, fetch=1)
    record_checked_sessions(client, [_check("s1", "excluded", ended=AFTER)])
    table = "`test-project.analytics.agent_session_checks`"
    bq.db.execute(
        f"UPDATE {table} SET judge_id = 'other' WHERE session_id = 's1'"
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.changed_versions == ("judge_id",)

  @pytest.mark.parametrize("name", ["judge_id", "taxonomy_version"])
  def test_a_diagnosis_recorded_again_without_a_check_is_noticed(
      self, bq, client, fixed, name
  ):
    _issue(client, "search")
    _finish(client, "a", BEFORE, passed=19, search=1)
    _finish(client, "b", AFTER, passed=10, search=10)
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET {name} = 'other' WHERE session_id = 'b-search0'"
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.changed_versions == (name,)
    assert _marks(result) == {"search": None}

  def test_a_diagnosis_that_leaves_an_issue_is_noticed(self, bq, client, fixed):
    """Another judge may be why the session is in no issue now."""
    _finish(client, "b", AFTER, fetch=2)
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET judge_id = 'other', match_status = 'waiting'"
        " WHERE session_id = 'b-fetch0'"
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.fixed.affected_after == 1
    assert result.changed_versions == ("judge_id",)

  def test_a_diagnosis_that_decides_nothing_can_have_another_judge(
      self, bq, client, fixed
  ):
    _finish(client, "b", AFTER, fetch=3)
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET judge_id = 'other', diagnosed_at = 0"
        " WHERE session_id != 'b-fetch0'"
    )
    # b-fetch1 has a newer diagnosis, and b-fetch2 has passed since.
    _finish(client, "b", AFTER, fetch=2)
    record_checked_sessions(client, [_check("b-fetch2", ended=AFTER)])
    # Diagnoses have no rules_version, which is not another version.
    table = "`test-project.analytics.agent_session_checks`"
    bq.db.execute(f"UPDATE {table} SET rules_version = '2'")
    result = issues_after_fix(client, fixed, "march-2")
    assert result.fixed.affected_after == 2
    assert result.changed_versions == ()

  def test_clear_failures_in_no_issue_are_shown(self, bq, client, fixed):
    _finish(client, "a", BEFORE, passed=1, unclear=1, fetch=2, search=1)
    _finish(client, "b", AFTER, passed=1, unclear=1, fetch=2, search=1)
    record_checked_sessions(
        client, [_check("undiagnosed", "failed_clear", ended=AFTER)]
    )
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET match_status = 'waiting'"
        " WHERE session_id = 'b-fetch0'"
    )
    result = issues_after_fix(client, fixed, "march-2")
    assert result.before.unmatched_sessions == 1
    assert result.after.unmatched_sessions == 3
    assert "5 checked (3 failed without a matching issue)," in result.summary()
    _issue(client, "search")
    result = issues_after_fix(client, fixed, "march-2")
    assert result.before.unmatched_sessions == 0
    assert result.after.unmatched_sessions == 2

  def test_the_deployment_selects_the_fix(self, client, fixed):
    _fix(client, fixed, deployment="march-9", deployed_at=AFTER)
    _finish(client, "b", AFTER - timedelta(hours=1), passed=1)
    first = issues_after_fix(client, fixed, "march-2")
    second = issues_after_fix(client, fixed, "march-9")
    assert first.after.checked_sessions == second.before.checked_sessions == 1

  def test_what_is_refused(self, client, fixed):
    other = _issue(client, "search")
    with pytest.raises(ValueError, match="does not exist"):
      issues_after_fix(client, "v1:0", "march-2")
    for issue_id, deployment in ((fixed, "March-2"), (other, "march-2")):
      with pytest.raises(ValueError, match="has no fix with the deployment"):
        issues_after_fix(client, issue_id, deployment)

  def test_bad_input_is_refused_before_any_query(self, bq, client, fixed):
    bq.queries.clear()
    for bad in (" ", None, []):
      with pytest.raises(ValueError, match="issue_id must be"):
        issues_after_fix(client, bad, "march-2")
      with pytest.raises(ValueError, match="deployment must be"):
        issues_after_fix(client, fixed, bad)
    for name in ("window_days", "min_sessions", "min_increase"):
      for bad in (0, -1, True, "1", None, math.inf, math.nan):
        with pytest.raises(ValueError, match=f"{name} must be a"):
          issues_after_fix(client, fixed, "march-2", **{name: bad})
    with pytest.raises(ValueError, match="min_sessions must be a whole"):
      issues_after_fix(client, fixed, "march-2", min_sessions=1.5)
    assert bq.queries == []

  def test_it_only_reads(self, bq, client, fixed):
    _finish(client, "b", AFTER, passed=1)
    bq.queries.clear()
    bq.inserts.clear()
    issues_after_fix(client, fixed, "march-2")
    assert [sql.split()[0] for sql, _ in bq.queries] == ["WITH", "WITH"]
    assert bq.inserts == []
    sql, config = bq.queries[-1]
    given = {p.name for p in config.query_parameters}
    assert set(re.findall(r"@(\w+)", sql)) == given

  def test_no_text_column_of_a_check_keeps_its_collation(self):
    sql = issue_store._AFTER_FIX_SQL
    checks = sql[sql.index("ranked_checks AS (") : sql.index("agent_checks AS")]
    _check_collation(
        issue_store._CHECKS_DDL, re.sub(r"@\w+|`[^`]+`", "", checks)
    )
    assert "agent_checked_sessions" not in sql

  def test_the_guide(self, client, fetch, capsys):
    """Its example runs on the sessions it describes and prints its text."""
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    text = guide.read_text(encoding="utf-8")
    section = text.split("## Compare issues before and after a fix\n")[1]
    section = section.split("\n## ")[0]
    deployed_at = datetime(2026, 3, 2, 9, 30, tzinfo=timezone.utc)
    _fix(
        client,
        fetch,
        deployment="support-2026-03-02",
        deployed_at=deployed_at,
    )
    for tool, title in (
        ("search", "Search finds nothing"),
        ("order", "Order tool times out"),
    ):
      fields = dataclasses.replace(FETCH, tool=tool)
      create_issue(client, fields, title=title)
    day = timedelta(days=1)
    _finish(
        client,
        "a",
        deployed_at - day,
        passed=37,
        unclear=2,
        fetch=10,
        search=1,
        order=2,
    )
    _finish(
        client, "b", deployed_at + day, passed=90, unclear=3, search=6, order=4
    )
    (code,) = re.findall(r"```python\n(.*?)```", section, re.S)
    exec(code, {"client": client, "issue_id": fetch})
    (printed,) = re.findall(r"```text\n(.*?)```", section, re.S)
    assert capsys.readouterr().out == printed


DEPLOYED = DAY_1 + timedelta(days=30)


def _run_of(prefix, count, result="passed", *, after=False, **fields):
  """Checked sessions an hour before or after the deployment."""
  ended = DEPLOYED + (HOUR if after else -HOUR)
  return [
      _check(f"{prefix}{i}", result, ended=ended, **fields)
      for i in range(count)
  ]


def _diagnosed(sessions):
  return [
      DiagnosedSession(
          s.diagnosis,
          s.session_events,
          s.identity,
          s.scope,
          False,
          s.checked_at,
      )
      for s in sessions
  ]


def _record(client, *groups, diagnose=True):
  """Records the checks, and the diagnosis of every clear failure."""
  sessions = [session for group in groups for session in group]
  recorded = record_checked_sessions(client, sessions)
  clear = [s for s, r in zip(sessions, recorded) if r.result == "failed_clear"]
  if diagnose and clear:
    record_diagnoses(client, _diagnosed(clear))


def _baseline(affected=5, clean=15):
  return [
      *_run_of("bad", affected, "failed_clear"),
      *_run_of("good", clean),
  ]


@pytest.fixture
def april(client, fetch):
  """The ID of an issue with one fix, deployed at ``DEPLOYED``."""
  _fix(client, fetch, deployment="april", deployed_at=DEPLOYED)
  return fetch


def _period(checked=0, affected=0, **others):
  numbers = {field.name: 0 for field in dataclasses.fields(IssuePeriod)} | {
      "checked_sessions": checked,
      "affected_sessions": affected,
  }
  return IssuePeriod(**(numbers | others))


class TestCheckIssueAcceptanceCriteria:
  """The criteria of #1006, in its order."""

  def test_only_unfinished_checks_since(self, client, april):
    _record(client, _baseline(), _run_of("new", 30, "not_finished", after=True))
    found = check_issue(client, april, "april")
    assert found.answer == "not_enough_data"
    assert found.reasons == ("too_few_sessions", "checks_not_finished")
    assert found.after == _period(unfinished_sessions=30)
    assert found.after.rate is None

  def test_without_a_baseline_the_earlier_rate_is_empty(self, client, april):
    _record(client, _run_of("new", 400, after=True))
    found = check_issue(client, april, "april")
    assert found.answer == "not_enough_data"
    assert found.reasons == ("no_baseline",)
    assert (found.before.rate, found.sessions_needed) == (None, None)

  def test_a_baseline_without_the_issue_is_none(self, client, april):
    _record(client, _run_of("old", 30), _run_of("new", 400, after=True))
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons) == (
        "not_enough_data",
        ("no_baseline",),
    )
    # Here a rate was measured, and it is 0.
    assert (found.before.rate, found.sessions_needed) == (0, None)

  def test_the_result_shows_its_numbers(self, client, april):
    _record(
        client,
        _baseline(affected=5, clean=15),
        _run_of("hazy", 2, "failed_unclear"),
        _run_of("new", 20, after=True),
        _run_of("newhazy", 3, "failed_unclear", after=True),
    )
    found = check_issue(client, april, "april")
    assert found.answer == "stopped"
    assert found.before == _period(20, 5, unclear_sessions=2)
    assert found.after == _period(20, 0, unclear_sessions=3)
    assert (found.before.rate, found.after.rate) == (0.25, 0)
    assert found.sessions_needed == 20
    assert found.summary().splitlines() == [
        "stopped",
        "Fix 'april', deployed 2026-03-31T12:00:00+00:00",
        (
            "Before: 5 of 20 checked sessions (25.0%); left out: 2 with an"
            " unclear cause"
        ),
        (
            "After: 0 of 20 checked sessions (0.0%); left out: 3 with an"
            " unclear cause"
        ),
        "Sessions needed after the fix: 20",
        "Stopped after a fix does not mean stopped by it.",
    ]

  def test_overlapping_runs_and_reused_ids(self, client, april):
    sessions = [
        *_baseline(),
        *_run_of("new", 10, after=True),
        *_run_of("new", 10, after=True, user="bob"),
    ]
    for day in (1, 2):
      again = [
          dataclasses.replace(s, checked_at=DEPLOYED + timedelta(days=day))
          for s in sessions
      ]
      _record(client, again)
    found = check_issue(client, april, "april")
    assert (found.before, found.after) == (_period(20, 5), _period(20))
    assert found.answer == "stopped"

  def test_either_of_two_deployments_can_be_checked(self, client, april):
    second = DEPLOYED + timedelta(days=5)
    _fix(client, april, deployment="may", deployed_at=second)
    _record(
        client,
        _baseline(),
        _run_of("still", 2, "failed_clear", after=True),
        [_check(f"late{i}", ended=second + HOUR) for i in range(60)],
    )
    first, last = (check_issue(client, april, d) for d in ("april", "may"))
    assert first.answer == "still_happening"
    assert last.answer == "stopped"
    # 7 of 22 sessions had it before the second fix.
    assert last.before == _period(22, 7)
    assert last.fix.deployed_at == second

  def test_nothing_is_written(self, bq, client, april):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    before = [bq.rows(table) for table in bq.tables()]
    bq.queries.clear()
    inserts = len(bq.inserts)
    check_issue(client, april, "april")
    assert [sql.split()[0] for sql, _ in bq.queries] == ["WITH", "WITH"]
    assert len(bq.inserts) == inserts
    assert [bq.rows(table) for table in bq.tables()] == before


class TestCheckIssue:

  def test_one_failure_since_is_enough(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("new", 500, after=True),
        _run_of("still", 1, "failed_clear", after=True),
        _run_of("open", 1, "not_finished", after=True),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons) == ("still_happening", ())
    assert found.after == _period(501, 1, unfinished_sessions=1)

  def test_a_failure_whose_check_was_not_recorded(self, client, april):
    _record(client, _baseline(), _run_of("new", 30, after=True))
    late = _run_of("still", 1, "failed_clear", after=True)
    record_diagnoses(client, _diagnosed(late))
    found = check_issue(client, april, "april")
    assert found.answer == "still_happening"
    assert found.after == _period(30, 0, unchecked_sessions=1)

  def test_unchecked_failures_do_not_raise_the_earlier_rate(
      self, client, april
  ):
    """Clean sessions were not recorded with them, so they'd look frequent."""
    _record(
        client,
        _baseline(affected=1, clean=99),
        _run_of("new", 50, after=True),
    )
    record_diagnoses(client, _diagnosed(_run_of("lone", 50, "failed_clear")))
    found = check_issue(client, april, "april")
    assert found.before == _period(100, 1, unchecked_sessions=50)
    assert (found.sessions_needed, found.reasons) == (
        299,
        ("too_few_sessions",),
    )

  def test_a_clear_failure_without_a_stored_diagnosis(self, client, april):
    """It could be this issue, so it is no session without it."""
    _record(client, _baseline(), _run_of("new", 30, after=True))
    late = _run_of("late", 1, "failed_clear", after=True)
    _record(client, late, diagnose=False)
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons) == (
        "not_enough_data",
        ("diagnoses_not_recorded",),
    )
    assert found.after == _period(30, 0, undiagnosed_sessions=1)
    record_diagnoses(client, _diagnosed(late))
    assert check_issue(client, april, "april").answer == "still_happening"

  def test_checking_again_clears_an_unfinished_check(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("new", 30, after=True),
        _run_of("late", 1, "not_finished", after=True, checked_at=DEPLOYED),
    )
    found = check_issue(client, april, "april")
    assert found.reasons == ("checks_not_finished",)
    later = DEPLOYED + HOUR
    _record(client, _run_of("late", 1, after=True, checked_at=later))
    found = check_issue(client, april, "april")
    assert (found.answer, found.after) == ("stopped", _period(31))

  @pytest.mark.parametrize(
      ("affected", "clean", "needed"),
      [
          (1, 19, 59),
          (1, 4, 20),
          (1, 99, 299),
          (1, 0, 20),
          (1, 6, 20),
          (1, 7, 23),
      ],
  )
  def test_the_number_of_sessions_needed(
      self, client, april, affected, clean, needed
  ):
    _record(
        client,
        _baseline(affected, clean),
        _run_of("new", needed - 1, after=True),
    )
    found = check_issue(client, april, "april")
    assert found.sessions_needed == needed
    assert (found.answer, found.reasons) == (
        "not_enough_data",
        ("too_few_sessions",),
    )
    _record(client, _run_of("one more", 1, after=True))
    assert check_issue(client, april, "april").answer == "stopped"

  def test_the_number_is_the_smallest(self):
    for thousandths in range(1, 1000):
      rate = thousandths / 1000
      needed = issue_store._sessions_needed(rate)
      assert (1 - rate) ** needed < 0.05
      assert needed == 20 or (1 - rate) ** (needed - 1) >= 0.05

  def test_other_failures_are_sessions_without_the_issue(self, client, april):
    other = [
        _check(f"other{i}", "excluded", ended=DEPLOYED + HOUR) for i in range(2)
    ]
    _record(client, _baseline(), _run_of("new", 20, after=True), other)
    # A clear failure of another tool.
    rows = _shift(_failed_call("s-search", "search"), DEPLOYED + HOUR)
    diagnosis = diagnose_failed_session(
        rows, JUDGES["failed_clear"], exclusions=["gold_wrong"]
    )
    session = CheckedSession(
        rows,
        TraceIdentity("s-search", "alice", "support"),
        TraceScope(),
        True,
        diagnosis,
    )
    _record(client, [session])
    found = check_issue(client, april, "april")
    assert found.after == _period(21, 0, excluded_sessions=2)
    assert found.answer == "stopped"

  def test_other_agents_are_not_counted(self, bq, client, april):
    _record(client, _baseline(), _run_of("new", 5, after=True))
    _record(client, _run_of("elsewhere", 100, after=True))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET root_agent_name = 'billing' WHERE session_id LIKE 'elsewhere%'"
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.after) == ("not_enough_data", _period(5))

  def test_the_periods(self, client, april):
    start, second = DEPLOYED - timedelta(days=28), timedelta(seconds=1)
    ends = [start - second, start, DEPLOYED - second, DEPLOYED]
    _record(client, [_check(f"s{i}", ended=e) for i, e in enumerate(ends)])
    found = check_issue(client, april, "april")
    assert found.baseline_start == start
    assert (found.before, found.after) == (_period(2), _period(1))
    found = check_issue(client, april, "april", baseline_days=29)
    assert found.before == _period(3)

  def test_a_run_over_the_deployment_counts_when_it_failed(
      self, bq, client, april
  ):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    # It failed before the deployment and logged its last row after it.
    for table in ("agent_session_checks", "agent_issue_evidence"):
      bq.db.execute(
          f"UPDATE `test-project.analytics.{table}`"
          " SET session_time = ? WHERE session_id = 'bad0'",
          (_micros(DEPLOYED + HOUR),),
      )
    found = check_issue(client, april, "april")
    assert (found.before, found.after) == (_period(20, 5), _period(20))

  def test_a_session_without_a_time_is_in_neither_period(
      self, bq, client, april
  ):
    _record(client, _baseline(), _run_of("new", 21, after=True))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET session_time = NULL WHERE session_id = 'new0'"
    )
    assert check_issue(client, april, "april").after == _period(20)

  @pytest.mark.parametrize(
      ("column", "value"),
      [
          ("rules_version", "2"),
          ("sdk_version", "9.9"),
          ("taxonomy_version", "other"),
          ("judge_id", "other"),
      ],
  )
  def test_checks_that_changed(self, bq, client, april, column, value):
    _record(
        client,
        _baseline(),
        _run_of("new", 20, after=True),
        _run_of("newhazy", 1, "failed_unclear", after=True),
    )
    assert check_issue(client, april, "april").answer == "stopped"
    bq.db.execute(
        f"UPDATE `test-project.analytics.agent_session_checks`"
        f" SET {column} = ? WHERE session_id = 'newhazy0'",
        (value,),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == (
        "not_enough_data",
        ("checks_changed",),
        (column,),
    )
    assert found.summary().startswith(
        f"not_enough_data (checks_changed: {column})"
    )

  @pytest.mark.parametrize(
      ("result", "expected"),
      [
          ("passed", {"checked": 1}),
          ("not_finished", {"unfinished_sessions": 1}),
          ("failed_unclear", {"unclear_sessions": 1}),
          ("excluded", {"excluded_sessions": 1}),
      ],
  )
  @pytest.mark.parametrize("after", [False, True])
  def test_a_newer_check_replaces_an_older_diagnosis(
      self, client, april, result, expected, after
  ):
    now = DEPLOYED + timedelta(days=1)
    again = {"after": after, "checked_at": now + HOUR, "rules_version": "2"}
    _record(
        client, _run_of("s", 1, "failed_clear", after=after, checked_at=now)
    )
    _record(client, _run_of("s", 1, result, **again))
    found = check_issue(client, april, "april")
    period = _period(**expected)
    assert (found.before, found.after) == (
        (_period(), period) if after else (period, _period())
    )
    assert found.answer == "not_enough_data"
    # Only the newest check has versions, and there is one.
    assert found.changed == ()

  def test_sessions_that_pass_now_do_not_raise_the_earlier_rate(
      self, client, april
  ):
    now = DEPLOYED + timedelta(days=1)
    first = _baseline(affected=20, clean=80)
    _record(client, [dataclasses.replace(s, checked_at=now) for s in first])
    second = {"checked_at": now + HOUR, "rules_version": "2"}
    _record(
        client,
        _run_of("bad", 19, **second),
        _run_of("good", 80, **second),
        _run_of("new", 20, after=True, **second),
    )
    bad = _run_of("bad", 20, "failed_clear", **second)[19:]
    _record(client, bad)
    found = check_issue(client, april, "april")
    assert (found.before, found.sessions_needed) == (_period(100, 1), 299)
    assert found.reasons == ("too_few_sessions",)

  def test_an_older_diagnosis_does_not_cover_a_later_failure(
      self, bq, client, april
  ):
    """The session went on and failed again, and that diagnosis was lost."""
    _record(client, _baseline(), _run_of("new", 20, after=True))
    seen = DEPLOYED + HOUR
    _record(
        client,
        _run_of("on", 1, "failed_clear", after=True, checked_at=seen),
    )
    table = "`test-project.analytics.agent_issue_evidence`"
    where = "WHERE session_id = 'on0'"
    # The first failure was another issue.
    bq.db.execute(f"UPDATE {table} SET tool = 'search' {where}")
    assert check_issue(client, april, "april").after == _period(21)
    later = {"ended": seen + HOUR, "checked_at": seen + HOUR}
    again = [_check("on0", "failed_clear", **later)]
    _record(client, again, diagnose=False)
    found = check_issue(client, april, "april")
    assert found.after == _period(20, undiagnosed_sessions=1)
    assert found.reasons == ("diagnoses_not_recorded",)
    record_diagnoses(client, _diagnosed(again))
    assert check_issue(client, april, "april").answer == "still_happening"

  @pytest.mark.parametrize("first_ends_last", [False, True])
  @pytest.mark.parametrize("after", [False, True])
  def test_overlapping_batches_each_diagnose_what_they_saw(
      self, bq, client, april, after, first_ends_last
  ):
    """One batch saw a session's first failure, the other one both."""
    _record(client, _baseline(), _run_of("new", 20, after=True))
    clean = check_issue(client, april, "april")
    ended = DEPLOYED + (HOUR if after else -3 * HOUR)
    seen = DEPLOYED + timedelta(days=1)
    minute = timedelta(minutes=1)
    [first] = [_check("on0", "failed_clear", ended=ended, checked_at=seen)]
    [both] = [
        _check(
            "on0",
            "failed_clear",
            ended=ended + HOUR,
            checked_at=seen + (-minute if first_ends_last else minute),
        )
    ]
    _record(client, [first, both], diagnose=False)
    pending = check_issue(client, april, "april")
    late = dataclasses.replace(first, checked_at=seen + 2 * minute)
    record_diagnoses(client, _diagnosed([late]))
    # The first failure was another issue.
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET tool = 'search' WHERE session_id = 'on0'"
    )
    found = check_issue(client, april, "april")
    assert found == pending
    counted = found.after if after else found.before
    assert counted.undiagnosed_sessions == 1
    if after:
      assert (found.answer, found.reasons) == (
          "not_enough_data",
          ("diagnoses_not_recorded",),
      )

    # Whichever diagnosis is newer, the one that saw both failures counts.
    made = seen + (minute if first_ends_last else 3 * minute)
    later = dataclasses.replace(both, checked_at=made)
    record_diagnoses(client, _diagnosed([later]))
    found = check_issue(client, april, "april")
    assert found.answer == ("still_happening" if after else clean.answer)
    counted = found.after if after else found.before
    assert counted == (_period(21, 1) if after else _period(21, 6))

  @pytest.mark.parametrize(
      "result", ["passed", "not_finished", "failed_unclear", "excluded"]
  )
  @pytest.mark.parametrize("after", [False, True])
  def test_a_shorter_batch_that_ends_last_changes_nothing(
      self, client, april, result, after
  ):
    """The other batch saw more of the session, and no clear failure."""
    _record(client, _baseline(), _run_of("new", 20, after=True))
    ended = DEPLOYED + (HOUR if after else -3 * HOUR)
    seen = DEPLOYED + timedelta(days=1)
    more = _check("on0", result, ended=ended + HOUR, checked_at=seen)
    _record(client, [more], diagnose=False)
    alone = check_issue(client, april, "april")
    less = _check("on0", "failed_clear", ended=ended, checked_at=seen + HOUR)
    _record(client, [less])
    assert check_issue(client, april, "april") == alone

  @pytest.mark.parametrize(
      "result", ["passed", "not_finished", "failed_unclear", "excluded"]
  )
  def test_a_shorter_check_that_ends_last_does_not_hide_the_issue(
      self, client, april, result
  ):
    """Only the diagnosis of the batch that saw more was recorded."""
    clean = 19 if result == "passed" else 20
    _record(client, _baseline(), _run_of("new", clean, after=True))
    seen = DEPLOYED + timedelta(days=1)
    more = _check("on0", "failed_clear", ended=DEPLOYED + HOUR, checked_at=seen)
    # The session went on for an hour after the step that failed.
    last = {**more.session_events[-1], "event_id": "later", "content": {}}
    last["timestamp"] = DEPLOYED + 2 * HOUR
    more = dataclasses.replace(
        more, session_events=[*more.session_events, last]
    )
    record_diagnoses(client, _diagnosed([more]))
    less = _check(
        "on0",
        result,
        ended=DEPLOYED + HOUR + timedelta(seconds=10),
        checked_at=seen + HOUR,
    )
    _record(client, [less], diagnose=False)
    found = check_issue(client, april, "april")
    assert found.answer == "still_happening"
    assert found.after == _period(clean, unchecked_sessions=1)

  def test_the_view_takes_the_check_that_saw_more(self, bq, client, april):
    seen = DEPLOYED + timedelta(days=1)
    more = _check("on0", "passed", ended=DEPLOYED + HOUR, checked_at=seen)
    less = _check("on0", "excluded", ended=DEPLOYED, checked_at=seen + HOUR)
    _record(client, [more, less], diagnose=False)
    rows = bq.db.execute(
        "SELECT result FROM `test-project.analytics.agent_checked_sessions`"
        " WHERE session_id = 'on0'"
    )
    assert [tuple(row) for row in rows] == [("passed",)]

  def test_a_diagnosis_from_before_the_column_belongs_to_no_check(
      self, bq, client, april
  ):
    _record(
        client, _baseline(), _run_of("still", 1, "failed_clear", after=True)
    )
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET session_time = NULL WHERE session_id = 'still0'"
    )
    found = check_issue(client, april, "april")
    assert found.after == _period(undiagnosed_sessions=1)
    assert (found.answer, found.reasons) == (
        "not_enough_data",
        ("too_few_sessions", "diagnoses_not_recorded"),
    )

  def test_a_later_diagnosis_from_before_the_column_still_counts(
      self, bq, client, april
  ):
    """It does not say how much it saw, so a passed check does not outweigh it."""
    seen = DEPLOYED + timedelta(days=1)
    ended = DEPLOYED + HOUR
    passed = _check("on0", "passed", ended=ended + HOUR, checked_at=seen)
    _record(client, _baseline(), [passed])
    failed = _check("on0", "failed_clear", ended=ended, checked_at=seen + HOUR)
    record_diagnoses(client, _diagnosed([failed]))
    assert check_issue(client, april, "april").after == _period(1)
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET session_time = NULL WHERE session_id = 'on0'"
    )
    found = check_issue(client, april, "april")
    assert found.answer == "still_happening"
    assert found.after == _period(unchecked_sessions=1)

  @pytest.mark.parametrize("column", ["judge_id", "taxonomy_version"])
  def test_a_diagnosis_of_another_judge_is_not_that_of_the_check(
      self, bq, client, april, column
  ):
    _record(
        client,
        _baseline(),
        _run_of("still", 1, "failed_clear", after=True),
    )
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        f" SET {column} = 'other' WHERE session_id = 'still0'"
    )
    found = check_issue(client, april, "april")
    assert found.after == _period(undiagnosed_sessions=1)
    assert "diagnoses_not_recorded" in found.reasons

  @pytest.mark.parametrize("result", ["passed", "failed_clear"])
  def test_a_failure_after_the_last_row_that_was_checked(
      self, client, april, result
  ):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("on", 1, result, after=True))
    late = [_check("on0", "failed_clear", ended=DEPLOYED + 2 * HOUR)]
    record_diagnoses(client, _diagnosed(late))
    found = check_issue(client, april, "april")
    assert found.answer == "still_happening"
    assert found.after == _period(20, unchecked_sessions=1)

  def test_a_later_diagnosis_of_another_issue_does_not_cover_the_check(
      self, bq, client, april
  ):
    """The session failed with the issue, went on and failed another way."""
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("on", 1, "failed_clear", after=True))
    assert check_issue(client, april, "april").answer == "still_happening"
    late = [_check("on0", "failed_clear", ended=DEPLOYED + 2 * HOUR)]
    record_diagnoses(client, _diagnosed(late))
    table = "`test-project.analytics.agent_issue_evidence`"
    bq.db.execute(
        f"UPDATE {table} SET tool = 'search' WHERE session_id = 'on0'"
        f" AND failure_time = (SELECT MAX(failure_time) FROM {table})"
    )
    found = check_issue(client, april, "april")
    assert found.after == _period(20, undiagnosed_sessions=1)
    assert (found.answer, found.reasons) == (
        "not_enough_data",
        ("diagnoses_not_recorded",),
    )

  @pytest.mark.parametrize(
      "result",
      ["passed", "not_finished", "failed_unclear", "excluded", "failed_clear"],
  )
  def test_a_check_without_a_time_covers_no_failure(
      self, bq, client, april, result
  ):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("on", 1, result, after=True))
    late = _run_of("on", 1, "failed_clear", after=True)
    record_diagnoses(client, _diagnosed(late))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET session_time = NULL WHERE session_id = 'on0'"
    )
    found = check_issue(client, april, "april")
    assert found.answer == "still_happening"
    assert found.after == _period(20, unchecked_sessions=1)

  def test_another_issue_and_a_check_without_a_time(self, bq, client, april):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("on", 1, "failed_clear", after=True))
    for change in (
        "agent_issue_evidence` SET tool = 'search'",
        "agent_session_checks` SET session_time = NULL",
    ):
      bq.db.execute(
          f"UPDATE `test-project.analytics.{change} WHERE session_id = 'on0'"
      )
    found = check_issue(client, april, "april")
    assert (found.answer, found.after) == ("stopped", _period(20))

  @pytest.mark.parametrize(
      "result", ["passed", "not_finished", "failed_unclear", "excluded"]
  )
  @pytest.mark.parametrize("after", [False, True])
  def test_a_diagnosis_newer_than_a_check_that_found_nothing(
      self, client, april, result, after
  ):
    """The session was looked at again, and only the diagnosis was stored."""
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, result, after=after, checked_at=now)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    second = _run_of(
        "again", 1, "failed_clear", after=after, checked_at=now + HOUR
    )
    record_diagnoses(client, _diagnosed(second))
    found = check_issue(client, april, "april")
    if after:
      assert found.answer == "still_happening"
      assert found.after == _period(20, unchecked_sessions=1)
    else:
      assert found.before == _period(20, 5, unchecked_sessions=1)
      assert found.after == _period(20)
    # A later check that passes takes the place of that diagnosis.
    third = {"after": after, "checked_at": now + 2 * HOUR}
    _record(client, _run_of("again", 1, **third))
    found = check_issue(client, april, "april")
    assert found.answer != "still_happening"
    assert found.before == _period(20 if after else 21, 5)
    assert found.after == _period(21 if after else 20)

  @pytest.mark.parametrize("result", ["passed", "failed_unclear", "excluded"])
  @pytest.mark.parametrize("column", ["rules_version", "judge_id"])
  def test_a_newer_diagnosis_does_not_hide_a_changed_check(
      self, bq, client, april, column, result
  ):
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, result, checked_at=now)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    bq.db.execute(
        f"UPDATE `test-project.analytics.agent_session_checks`"
        f" SET {column} = 'older' WHERE session_id = 'again0'"
    )
    expected = ("not_enough_data", ("checks_changed",), (column,))
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == expected
    second = _run_of("again", 1, "failed_clear", checked_at=now + HOUR)
    record_diagnoses(client, _diagnosed(second))
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == expected
    assert found.before == _period(20, 5, unchecked_sessions=1)

  def test_a_newer_diagnosis_does_not_finish_a_check(self, bq, client, april):
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, "not_finished", checked_at=now)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET rules_version = 'older' WHERE session_id = 'again0'"
    )
    second = _run_of("again", 1, "failed_clear", checked_at=now + HOUR)
    record_diagnoses(client, _diagnosed(second))
    found = check_issue(client, april, "april")
    assert (found.answer, found.before) == (
        "stopped",
        _period(20, 5, unchecked_sessions=1),
    )

  @pytest.mark.parametrize(
      ("after", "failed"),
      [
          (True, DEPLOYED - HOUR),
          (True, DEPLOYED - timedelta(days=60)),
          (False, DEPLOYED - timedelta(days=60)),
      ],
  )
  def test_an_earlier_failure_does_not_hide_an_unfinished_check(
      self, bq, client, april, after, failed
  ):
    """The session failed twice, and the first failure is diagnosed first."""
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, "not_finished", after=after, checked_at=now)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    pending = check_issue(client, april, "april")
    unfinished = pending.after if after else pending.before
    assert unfinished.unfinished_sessions == 1
    assert pending.reasons == (("checks_not_finished",) if after else ())

    second = _run_of(
        "again", 1, "failed_clear", after=after, checked_at=now + HOUR
    )
    record_diagnoses(client, _diagnosed(second))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET failure_time = ? WHERE session_id = 'again0'",
        (_micros(failed),),
    )
    assert check_issue(client, april, "april") == pending

    # The later failure is diagnosed too.
    third = _run_of(
        "again", 1, "failed_clear", after=after, checked_at=now + 2 * HOUR
    )
    record_diagnoses(client, _diagnosed(third))
    found = check_issue(client, april, "april")
    counted = found.after if after else found.before
    assert (counted.unfinished_sessions, counted.unchecked_sessions) == (0, 1)
    assert found.answer == ("still_happening" if after else "stopped")

  @pytest.mark.parametrize("after", [False, True])
  def test_a_failure_before_the_baseline_does_not_hide_a_changed_check(
      self, bq, client, april, after
  ):
    """The session ended in a period, so its check still counts."""
    now = DEPLOYED + timedelta(days=1)
    when = {"after": after, "checked_at": now}
    first = _run_of("again", 1, "failed_unclear", **when)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET rules_version = 'older' WHERE session_id = 'again0'"
    )
    expected = ("not_enough_data", ("checks_changed",), ("rules_version",))
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == expected
    second = _run_of(
        "again", 1, "failed_clear", after=after, checked_at=now + HOUR
    )
    record_diagnoses(client, _diagnosed(second))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET failure_time = ? WHERE session_id = 'again0'",
        (_micros(DEPLOYED - timedelta(days=60)),),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == expected
    # Its failure is in neither period, so neither counts the session.
    assert (found.before, found.after) == (_period(20, 5), _period(20))

  @pytest.mark.parametrize("ended", [DEPLOYED - timedelta(days=60), None])
  def test_a_check_in_neither_period_is_not_compared(
      self, bq, client, april, ended
  ):
    """Not even when a later failure of its session is diagnosed."""
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, checked_at=now)
    _record(client, _baseline(), _run_of("new", 20, after=True), first)
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET rules_version = 'older', session_time = ?"
        " WHERE session_id = 'again0'",
        (ended and _micros(ended),),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.before) == ("stopped", _period(20, 5))
    second = _run_of("again", 1, "failed_clear", checked_at=now + HOUR)
    record_diagnoses(client, _diagnosed(second))
    found = check_issue(client, april, "april")
    assert (found.answer, found.changed) == ("stopped", ())
    assert found.before == _period(20, 5, unchecked_sessions=1)

  def test_a_failure_without_a_check_has_no_versions_to_compare(
      self, client, april
  ):
    """Also beside a finished check that a newer diagnosis replaced."""
    now = DEPLOYED + timedelta(days=1)
    named = {"rules_version": "r1"}
    _record(
        client,
        _run_of("bad", 5, "failed_clear", **named),
        _run_of("good", 15, **named),
        _run_of("new", 20, after=True, **named),
        _run_of("again", 1, "failed_unclear", checked_at=now, **named),
    )
    again = _run_of("again", 1, "failed_clear", checked_at=now + HOUR)
    record_diagnoses(client, _diagnosed(again))
    record_diagnoses(client, _diagnosed(_run_of("lone", 1, "failed_clear")))
    found = check_issue(client, april, "april")
    assert (found.answer, found.changed) == ("stopped", ())
    assert found.before == _period(20, 5, unchecked_sessions=2)

  def test_a_failure_without_a_check_does_not_hide_a_finished_check(
      self, bq, client, april
  ):
    """Both have no versions, but only the check is one to compare."""
    now = DEPLOYED + timedelta(days=1)
    named = {"rules_version": "r1"}
    _record(
        client,
        _run_of("bad", 5, "failed_clear", **named),
        _run_of("good", 15, **named),
        _run_of("new", 20, after=True, **named),
        _run_of("again", 1, checked_at=now),
    )
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET sdk_version = NULL"
    )
    again = _run_of("again", 1, "failed_clear", checked_at=now + HOUR)
    record_diagnoses(client, _diagnosed(again))
    record_diagnoses(client, _diagnosed(_run_of("lone", 1, "failed_clear")))
    found = check_issue(client, april, "april")
    assert (found.reasons, found.changed) == (
        ("checks_changed",),
        ("rules_version",),
    )
    assert found.before == _period(20, 5, unchecked_sessions=2)

  def test_of_a_check_and_a_diagnosis_made_at_once_the_check_counts(
      self, client, april
  ):
    now = DEPLOYED + timedelta(days=1)
    when = {"after": True, "checked_at": now}
    _record(client, _baseline(), _run_of("again", 1, "failed_unclear", **when))
    failed = _run_of("again", 1, "failed_clear", **when)
    record_diagnoses(client, _diagnosed(failed))
    found = check_issue(client, april, "april")
    assert found.after == _period(unclear_sessions=1)

  def test_a_newer_diagnosis_of_another_issue_changes_nothing(
      self, bq, client, april
  ):
    now = DEPLOYED + timedelta(days=1)
    first = _run_of("again", 1, "failed_unclear", after=True, checked_at=now)
    _record(client, _baseline(), first)
    second = _run_of(
        "again", 1, "failed_clear", after=True, checked_at=now + HOUR
    )
    record_diagnoses(client, _diagnosed(second))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET tool = 'search' WHERE session_id = 'again0'"
    )
    found = check_issue(client, april, "april")
    assert found.after == _period(unclear_sessions=1)

  def test_a_diagnosis_newer_than_a_check_that_found_the_failure(
      self, client, april
  ):
    now = DEPLOYED + timedelta(days=1)
    failed = _run_of("again", 1, "failed_clear", after=True, checked_at=now)
    _record(client, _baseline(), failed, diagnose=False)
    later = [dataclasses.replace(s, checked_at=now + HOUR) for s in failed]
    record_diagnoses(client, _diagnosed(later))
    assert check_issue(client, april, "april").after == _period(1, 1)

  def test_a_failure_in_the_last_row_was_checked(self, bq, client, april):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("on", 1, "failed_clear", after=True))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET session_time = (SELECT failure_time"
        " FROM `test-project.analytics.agent_issue_evidence`"
        " WHERE session_id = 'on0') WHERE session_id = 'on0'"
    )
    assert check_issue(client, april, "april").after == _period(21, 1)

  @pytest.mark.parametrize("status", ["waiting", "excluded"])
  def test_a_diagnosis_that_is_not_matchable_names_no_issue(
      self, bq, client, april, status
  ):
    _record(client, _run_of("still", 1, "failed_clear", after=True))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_evidence`"
        " SET match_status = ?",
        (status,),
    )
    found = check_issue(client, april, "april")
    assert found.after == _period(undiagnosed_sessions=1)

  def test_a_missing_older_diagnosis_is_only_shown(self, client, april):
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("lost", 1, "failed_clear"), diagnose=False)
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons) == ("stopped", ())
    assert found.before == _period(20, 5, undiagnosed_sessions=1)

  def test_the_newest_check_is_the_one_made_last(self, bq, client, april):
    """Not the one stored last."""
    now = DEPLOYED + timedelta(days=1)
    _record(client, _run_of("s", 1, after=True, checked_at=now + HOUR))
    _record(client, _run_of("s", 1, "not_finished", after=True, checked_at=now))
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_session_checks`"
        " SET created_at = created_at + 1 WHERE result = 'not_finished'"
    )
    assert check_issue(client, april, "april").after == _period(1)

  @pytest.mark.parametrize("newer", ["passed", "not_finished"])
  @pytest.mark.parametrize("column", ["created_at", "check_id"])
  def test_of_two_checks_made_at_once_one_always_counts(
      self, bq, client, april, column, newer
  ):
    now = DEPLOYED + timedelta(days=1)
    for result in ("passed", "not_finished"):
      _record(client, _run_of("s", 1, result, after=True, checked_at=now))
    table = "`test-project.analytics.agent_session_checks`"
    bq.db.execute(f"UPDATE {table} SET created_at = 1, check_id = 'c'")
    value = "2" if column == "created_at" else "'d'"
    bq.db.execute(
        f"UPDATE {table} SET {column} = {value} WHERE result = ?", (newer,)
    )
    assert check_issue(client, april, "april").after == (
        _period(1) if newer == "passed" else _period(unfinished_sessions=1)
    )

  def test_a_fix_of_another_issue_with_the_same_name(self, client, april):
    other = create_issue(client, dataclasses.replace(FETCH, tool="search"))
    _record(client, _baseline())
    late = DEPLOYED + timedelta(days=9)
    _fix(client, other, deployment="april", deployed_at=late)
    assert check_issue(client, april, "april").fix.deployed_at == DEPLOYED
    assert check_issue(client, other, "april").fix.deployed_at == late

  def test_a_failure_since_is_the_answer_whatever_changed(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("still", 1, "failed_clear", after=True, rules_version="2"),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.reasons, found.changed) == (
        "still_happening",
        (),
        (),
    )

  def test_the_summary_names_every_reason_and_number(self, client, april):
    _record(
        client,
        _run_of("a", 1, "not_finished", after=True),
        _run_of("b", 2, "excluded", after=True),
        _run_of("c", 3, "failed_unclear", after=True),
    )
    _record(client, _run_of("d", 4, "failed_clear", after=True), diagnose=False)
    record_diagnoses(client, _diagnosed(_run_of("e", 5, "failed_clear")))
    lines = check_issue(client, april, "april").summary().splitlines()
    assert lines[0] == (
        "not_enough_data (no_baseline; checks_not_finished;"
        " diagnoses_not_recorded)"
    )
    assert lines[2:5] == [
        (
            "Before: 0 of 0 checked sessions (no rate); left out: 5 with the"
            " issue but no check"
        ),
        (
            "After: 0 of 0 checked sessions (no rate); left out: 3 with an"
            " unclear cause, 1 not finished, 4 without a stored diagnosis, 2"
            " excluded"
        ),
        "Sessions needed after the fix: unknown without an earlier rate",
    ]

  def test_a_second_check_name_is_a_change(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("new", 20, after=True, rules_version="2"),
    )
    assert check_issue(client, april, "april").changed == ("rules_version",)

  def test_an_unfinished_older_check_is_no_change(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("lost", 1, "not_finished", rules_version="1"),
        _run_of("new", 20, after=True),
    )
    found = check_issue(client, april, "april")
    assert (found.answer, found.before) == (
        "stopped",
        _period(20, 5, unfinished_sessions=1),
    )

  def test_of_two_fixes_stored_at_once_the_first_counts(
      self, bq, client, april
  ):
    _record(client, _baseline())
    table = "`test-project.analytics.agent_issue_events`"
    names = ", ".join(_events(bq)[0])
    later = names.replace("change_url", "'https://other/8'").replace(
        "created_at", "created_at + 1"
    )
    bq.db.execute(f"INSERT INTO {table} ({names}) SELECT {later} FROM {table}")
    assert check_issue(client, april, "april").fix.url == f"{PULL}7"

  def test_a_new_agent_version_is_no_change(self, client, april):
    _record(
        client,
        _baseline(),
        _run_of("new", 20, after=True, agent_version="2.1"),
    )
    assert check_issue(client, april, "april").answer == "stopped"

  def test_the_guide(self, client, fetch, capsys):
    """Its example gives the text that it shows."""
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    text = guide.read_text(encoding="utf-8")
    section = text.split("## Check whether a fix worked")[1].split("\n## ")[0]
    code, shown = (
        re.search(rf"```{kind}\n(.*?)```", section, re.S)[1]
        for kind in ("python", "text")
    )
    deployed = datetime(2026, 3, 2, 9, 30, tzinfo=timezone.utc)
    _fix(client, fetch, deployment="support-2026-03-02", deployed_at=deployed)
    groups = (
        ("bad", 5, "failed_clear", -HOUR),
        ("good", 95, "passed", -HOUR),
        ("new", 40, "passed", HOUR),
        ("hazy", 2, "failed_unclear", HOUR),
    )
    _record(
        client,
        [
            _check(f"{name}{i}", result, ended=deployed + shift)
            for name, count, result, shift in groups
            for i in range(count)
        ],
    )
    given = {"client": client, "issue_id": fetch}
    exec(code, given)
    assert capsys.readouterr().out == shown
    for reason in given["found"].reasons:
      assert f"| `{reason}` |" in section

  def test_what_is_refused(self, bq, client, april):
    bq.queries.clear()
    for error, call in (
        (ValueError, lambda: check_issue(client, " ", "april")),
        (ValueError, lambda: check_issue(client, april, None)),
        (TypeError, lambda: check_issue(client, april, "a", baseline_days=1.5)),
        (
            TypeError,
            lambda: check_issue(client, april, "a", baseline_days=True),
        ),
        (ValueError, lambda: check_issue(client, april, "a", baseline_days=0)),
    ):
      with pytest.raises(error):
        call()
    assert bq.queries == []
    with pytest.raises(ValueError, match="has no fix.*'march'"):
      check_issue(client, april, "march")
    with pytest.raises(ValueError, match="too large"):
      check_issue(client, april, "april", baseline_days=10**6)

  def test_without_checks_the_error_is_the_clients(self, bq, client, april):
    with pytest.raises(NotFound, match="agent_session_checks"):
      check_issue(client, april, "april")
    assert "agent_session_checks" not in bq.tables()

  def test_case_is_never_ignored(self, bq, client):
    bq.default_collation = "COLLATE NOCASE"
    fetch = create_issue(client, FETCH)
    _fix(client, fetch, deployment="A", deployed_at=DEPLOYED)
    _record(client, _baseline(), _run_of("new", 20, after=True))
    _record(client, _run_of("NEW", 20, after=True))
    with pytest.raises(ValueError, match="has no fix"):
      check_issue(client, fetch, "a")
    assert check_issue(client, fetch, "A").after == _period(40)
    _record(client, _run_of("x", 1, after=True, rules_version="a"))
    _record(client, _run_of("y", 1, after=True, rules_version="A"))
    bq.db.execute(
        "DELETE FROM `test-project.analytics.agent_session_checks`"
        " WHERE rules_version IS NULL"
    )
    assert check_issue(client, fetch, "A").changed == ("rules_version",)

  def test_every_value_is_a_parameter(self, bq, client, april):
    _record(client, _baseline())
    bq.queries.clear()
    check_issue(client, april, "april")
    for sql, config in bq.queries:
      given = {p.name for p in config.query_parameters}
      assert set(re.findall(r"@(\w+)", sql)) == given
      assert config.labels["sdk_feature"] == "issue-store"


def _stopped(client):
  """Records 5 of 20 sessions with the issue before, and 20 clean ones since."""
  _record(client, _baseline(), _run_of("new", 20, after=True))


def _fails(client, *names, failed_at=DEPLOYED + timedelta(hours=2)):
  """Records sessions whose call to the issue's tool failed at that time."""
  sessions = [_check(name, "failed_clear") for name in names]
  _record(
      client,
      [
          dataclasses.replace(
              s, session_events=_shift(s.session_events, failed_at)
          )
          for s in sessions
      ],
  )


def _update(client, issue_id, deployment="april", *, apply=True):
  return update_issue_from_check(client, issue_id, deployment, apply=apply)


def _statuses(bq):
  """The status events as written, in the order of their time."""
  found = [e for e in _events(bq) if e["event_type"] == "status"]
  found.sort(key=lambda event: event["decided_at"])
  return [(e["status"], e["decided_by"], e["deployment"]) for e in found]


CLOSED = ("resolved", "production_check", "april")
MAY = DEPLOYED + timedelta(days=5)


class TestUpdateIssueAcceptanceCriteria:
  """The criteria of #1010, in its order."""

  @pytest.mark.parametrize("action", ["close", "reopen", "none"])
  def test_a_preview_writes_nothing(self, bq, client, april, action):
    _stopped(client)
    status = "open"
    if action != "close":
      _update(client, april)
      status = "resolved"
    if action == "reopen":
      _fails(client, "back")
    before = [bq.rows(table) for table in bq.tables()]
    bq.queries.clear()
    found = update_issue_from_check(client, april, "april")
    assert (found.action, found.status) == (action, status)
    assert found.applied is False
    assert {sql.split()[0] for sql, _ in bq.queries} == {"WITH"}
    assert [bq.rows(table) for table in bq.tables()] == before

  def test_the_same_check_twice_writes_one_event(self, bq, client, april):
    _stopped(client)
    first, second = _update(client, april), _update(client, april)
    assert (first.action, first.applied) == ("close", True)
    assert (second.action, second.applied) == ("none", False)
    assert (second.status, second.reason) == ("resolved", "no_new_failure")
    assert _statuses(bq) == [CLOSED]
    assert _status(bq) == "resolved"

  def test_a_late_failure_from_before_the_deployment(self, bq, client, april):
    _stopped(client)
    _update(client, april)
    _fails(client, "late", failed_at=DEPLOYED - timedelta(microseconds=1))
    assert _update(client, april).action == "none"
    assert _statuses(bq) == [CLOSED]
    # The first moment of the deployment is no longer before it.
    _fails(client, "first", failed_at=DEPLOYED)
    assert _update(client, april).action == "reopen"

  def test_new_failures_reopen_the_same_issue_once(self, bq, client, april):
    _stopped(client)
    _update(client, april)
    _fails(client, "back1", "back2", "back3")
    found = _update(client, april)
    assert (found.action, found.applied) == ("reopen", True)
    assert found.reason == (
        "Sessions that failed with the issue since deployment 'april': 3"
    )
    _fails(client, "back4", failed_at=DEPLOYED + timedelta(hours=3))
    again = _update(client, april)
    assert (again.action, again.reason) == ("none", "not_stopped")
    assert _statuses(bq) == [CLOSED, ("open", None, None)]
    (issue,) = list_issues(client)
    assert (issue.issue_id, issue.status) == (april, "open")
    assert issue.reopened_count == 1

  def test_it_closes_again_after_a_second_fix(self, bq, client, april):
    _stopped(client)
    _update(client, april)
    _fails(client, "back")
    _update(client, april)
    second = DEPLOYED + timedelta(days=5)
    _fix(client, april, deployment="may", deployed_at=second)
    _record(client, [_check(f"l{i}", ended=second + HOUR) for i in range(80)])
    found = _update(client, april, "may")
    assert (found.action, found.applied) == ("close", True)
    assert _statuses(bq) == [
        CLOSED,
        ("open", None, None),
        ("resolved", "production_check", "may"),
    ]
    (row,) = _summary(bq)
    assert (row["status"], row["reopened_count"]) == ("resolved", 1)
    # The failure between the two fixes is not newer than the second one, for
    # the first deployment either.
    for deployment in ("april", "may"):
      assert _update(client, april, deployment).action == "none"

  def test_closed_by_a_check_or_by_a_person(self, bq, client, april):
    search = create_issue(client, SEARCH)
    create_issue(client, dataclasses.replace(FETCH, tool="open"))
    _stopped(client)
    _update(client, april)
    set_issue_status(
        client, search, "resolved", reason="Gone.", decided_by="person"
    )
    listed = {i.issue_id: i.resolved_by for i in list_issues(client)}
    assert listed.pop(april) == "production_check"
    assert listed.pop(search) == "person"
    assert list(listed.values()) == [None]
    found = bq.db.execute(
        "SELECT resolved_by, COUNT(*) FROM"
        " `test-project.analytics.agent_issues_summary`"
        " WHERE status = 'resolved' GROUP BY resolved_by ORDER BY resolved_by"
    )
    assert [tuple(row) for row in found] == [
        ("person", 1),
        ("production_check", 1),
    ]


class TestUpdateIssue:

  def test_the_event_holds_the_check(self, bq, client, april):
    _stopped(client)
    found = _update(client, april)
    (event,) = [e for e in _events(bq) if e["event_type"] == "status"]
    assert event["reason"] == found.reason
    assert event["reason"].splitlines() == [
        "stopped",
        "Fix 'april', deployed 2026-03-31T12:00:00+00:00",
        "Before: 5 of 20 checked sessions (25.0%)",
        "After: 0 of 20 checked sessions (0.0%)",
        "Sessions needed after the fix: 20",
        "Stopped after a fix does not mean stopped by it.",
        "Compared with the sessions since 2026-03-03T12:00:00+00:00",
    ]
    # It is no second fix, and the fix is still the one that was recorded.
    assert event["deployed_at"] is None
    assert check_issue(client, april, "april").fix.deployment == "april"
    _fix(client, april, deployment="april", deployed_at=DEPLOYED)
    assert len(_events(bq)) == 2

  @pytest.mark.parametrize("status", ["open", "in_progress"])
  def test_what_it_closes(self, client, april, status):
    _stopped(client)
    set_issue_status(client, april, status, reason="a", decided_at=DAY_1)
    found = _update(client, april)
    assert (found.status, found.action) == (status, "close")

  @pytest.mark.parametrize("failed", [0, 1])
  def test_not_an_issue_is_never_changed(self, bq, client, april, failed):
    _stopped(client)
    _fails(client, *["back"][:failed])
    set_issue_status(client, april, "not_an_issue", reason="a")
    found = _update(client, april)
    assert (found.action, found.reason) == ("none", "not_an_issue")
    assert _statuses(bq) == [("not_an_issue", None, None)]

  @pytest.mark.parametrize("count", [0, 19])
  def test_without_enough_data_it_stays_open(self, bq, client, april, count):
    _record(client, _baseline(), _run_of("new", count, after=True))
    found = _update(client, april)
    assert found.check.answer == "not_enough_data"
    assert (found.action, found.reason) == ("none", "not_stopped")
    assert _statuses(bq) == []

  @pytest.mark.parametrize(
      "late, action", [(0, "none"), (1, "reopen")], ids=["at it", "after it"]
  )
  def test_closed_by_a_person(self, bq, client, april, late, action):
    """Failures between the deployment and the decision were known to them."""
    _stopped(client)
    _fails(client, "known")
    closed = DEPLOYED + timedelta(days=3)
    set_issue_status(
        client,
        april,
        "resolved",
        reason="Gone.",
        decided_by="person",
        decided_at=closed,
    )
    _fails(client, "back", failed_at=closed + timedelta(microseconds=late))
    found = _update(client, april)
    assert found.action == action
    if late:
      assert found.reason == (
          "Sessions that failed with the issue since the issue was resolved: 1"
      )
      assert _status(bq) == "open"

  def test_a_check_recorded_by_hand_names_no_deployment(self, client, april):
    """Then only its time is known, as for a person."""
    _stopped(client)
    _fails(client, "known")
    set_issue_status(
        client,
        april,
        "resolved",
        reason="Our own check.",
        decided_by="production_check",
        decided_at=DEPLOYED + timedelta(days=3),
    )
    assert _update(client, april).action == "none"
    _fails(client, "back", failed_at=DEPLOYED + timedelta(days=4))
    assert _update(client, april).action == "reopen"

  def test_a_person_who_opens_it_again_is_not_overruled(
      self, bq, client, april
  ):
    _stopped(client)
    _update(client, april)
    set_issue_status(client, april, "in_progress", reason="Seen it again.")
    found = _update(client, april)
    assert found.check.answer == "stopped"
    assert (found.action, found.reason) == ("none", "closed_before")
    assert _status(bq) == "in_progress"
    assert _summary(bq)[0]["reopened_count"] == 1
    # A fix of its own can close it.
    _fix(client, april, deployment="may", deployed_at=DEPLOYED)
    assert _update(client, april, "may").action == "close"

  def test_a_failure_whose_check_was_not_recorded(self, client, april):
    _stopped(client)
    _update(client, april)
    record_diagnoses(
        client, _diagnosed(_run_of("back", 1, "failed_clear", after=True))
    )
    assert _update(client, april).action == "reopen"

  @pytest.mark.parametrize(
      "kind", ["passed", "failed_unclear", "excluded", "not_finished"]
  )
  def test_what_is_no_confirmed_failure(self, client, april, kind):
    _stopped(client)
    _update(client, april)
    _record(client, _run_of("more", 3, kind, after=True))
    assert _update(client, april).action == "none"

  @pytest.fixture(params=["person", "april"])
  def stopped_by_may(self, request, bq, client, april):
    """It failed after it was closed, and a newer fix stopped it since."""
    if request.param == "person":
      _record(client, _baseline())
      set_issue_status(
          client,
          april,
          "resolved",
          reason="Gone.",
          decided_by="person",
          decided_at=DEPLOYED - timedelta(days=10),
      )
    else:
      _stopped(client)
      _update(client, april)
      _fails(client, "back")
    _fix(client, april, deployment="may", deployed_at=MAY)
    # Too few sessions yet, so nothing says that it stopped.
    early = update_issue_from_check(client, april, "may")
    assert (early.check.answer, early.action) == ("not_enough_data", "reopen")
    _record(client, [_check(f"l{i}", ended=MAY + HOUR) for i in range(80)])
    return april

  def test_a_later_fix_stopped_it(self, bq, client, stopped_by_may):
    written = _statuses(bq)
    planned = update_issue_from_check(client, stopped_by_may, "may")
    assert planned.summary().startswith(
        "Would keep the status resolved, now closed by deployment 'may'\n"
        "stopped\n"
    )
    found = _update(client, stopped_by_may, "may")
    assert (found.status, found.action, found.applied) == (
        "resolved",
        "close",
        True,
    )
    assert found.summary().startswith("Kept the status resolved, now closed")
    assert "Compared with the sessions since" in found.reason
    again = _update(client, stopped_by_may, "may")
    assert (again.action, again.reason) == ("none", "no_new_failure")
    written += [("resolved", "production_check", "may")]
    assert _statuses(bq) == written
    (row,) = _summary(bq)
    assert (row["status"], row["resolved_by"], row["reopened_count"]) == (
        "resolved",
        "production_check",
        0,
    )
    # A failure since the second fix opens it, once, and is counted from there.
    _fails(client, "again", failed_at=MAY + timedelta(hours=2))
    found = _update(client, stopped_by_may, "may")
    assert found.action == "reopen"
    assert found.reason.endswith("since deployment 'may': 1")
    assert _update(client, stopped_by_may, "may").action == "none"
    assert _statuses(bq) == written + [("open", None, None)]

  @pytest.mark.parametrize(
      "later", ["not_finished", "no_diagnosis", "new_rules", "june"]
  )
  def test_what_failed_before_a_later_fix_stays_closed(
      self, bq, client, stopped_by_may, later
  ):
    """Also when the answer is no longer ``stopped``."""
    _update(client, stopped_by_may, "may")
    written = _statuses(bq)
    ended = MAY + 2 * HOUR
    deployment = "may"
    if later == "not_finished":
      _record(client, [_check("x", "not_finished", ended=ended)])
    elif later == "no_diagnosis":
      sessions = [_check("x", "failed_clear", ended=ended)]
      _record(client, sessions, diagnose=False)
    elif later == "new_rules":
      _record(client, [_check("x", ended=ended, rules_version="new")])
    else:
      deployment = "june"
      june = MAY + timedelta(days=5)
      _fix(client, stopped_by_may, deployment=deployment, deployed_at=june)
    found = _update(client, stopped_by_may, deployment)
    assert found.check.answer == "not_enough_data"
    assert (found.action, found.reason) == ("none", "no_new_failure")
    assert _statuses(bq) == written

  def test_a_later_fix_that_was_overruled(self, bq, client, april):
    """It closed the issue before, so it can't keep it closed either."""
    _stopped(client)
    _fix(client, april, deployment="may", deployed_at=MAY)
    _record(client, [_check(f"l{i}", ended=MAY + HOUR) for i in range(80)])
    assert _update(client, april, "may").action == "close"
    set_issue_status(client, april, "open", reason="Seen it again.")
    assert _update(client, april).action == "close"
    _fails(client, "late", failed_at=DEPLOYED + timedelta(days=2))
    found = _update(client, april, "may")
    assert found.check.answer == "stopped"
    assert found.action == "reopen"
    assert found.reason.endswith("since deployment 'april': 1")
    found = _update(client, april, "may")
    assert (found.action, found.reason) == ("none", "closed_before")
    assert _status(bq) == "open"

  def test_a_failure_stored_during_the_check(self, bq, client, april):
    """The check didn't see it, and it is not from before the fix."""
    _stopped(client)
    _update(client, april)
    _fix(client, april, deployment="same", deployed_at=DEPLOYED)
    counted = []

    def fail_first(sql):
      if "@baseline_start" in sql:
        counted.append(sql)
        if len(counted) == 2:
          bq.before = lambda sql: None
          _fails(client, "back")

    bq.before = fail_first
    found = _update(client, april, "same")
    assert len(counted) == 2
    assert (found.check.answer, found.action) == ("stopped", "reopen")

  def test_only_a_closed_issue_has_a_closer(self, bq, client, april):
    set_issue_status(
        client, april, "resolved", reason="Gone.", decided_by="person"
    )
    bq.db.execute(
        "UPDATE `test-project.analytics.agent_issue_events`"
        " SET status = 'open' WHERE event_type = 'status'"
    )
    (row,) = _summary(bq)
    assert (row["status"], row["resolved_by"]) == ("open", None)

  def test_other_issues_are_left_alone(self, client, april):
    other = create_issue(client, SEARCH)
    _fix(client, other, deployment="april", deployed_at=DEPLOYED)
    _stopped(client)
    _update(client, april)
    search = _session("s", tool="search", failed_at=DEPLOYED + HOUR)
    record_diagnoses(client, [search])
    assert _update(client, april).action == "none"
    statuses = {i.issue_id: i.status for i in list_issues(client)}
    assert statuses == {april: "resolved", other: "open"}

  def test_one_deployment_can_close_two_issues(self, client, april):
    other = create_issue(client, SEARCH)
    _fix(client, other, deployment="april", deployed_at=DEPLOYED)
    _stopped(client)
    ended = DEPLOYED - HOUR
    _record(client, [_check("s", "failed_clear", tool="search", ended=ended)])
    _record(client, _run_of("more", 80, after=True))
    assert _update(client, april).action == "close"
    assert _update(client, other).action == "close"

  @pytest.mark.parametrize("closed", [False, True], ids=["close", "reopen"])
  def test_a_decision_made_during_the_check(self, bq, client, april, closed):
    _stopped(client)
    if closed:
      _update(client, april)
      _fails(client, "back")
    count = len(_events(bq))

    def decide_first(sql):
      if _is_event_insert(sql):
        bq.before = lambda sql: None
        set_issue_status(client, april, "not_an_issue", reason="A test site.")

    bq.before = decide_first
    with pytest.raises(RuntimeError, match="changed while it was checked"):
      _update(client, april)
    assert len(_events(bq)) == count + 1
    assert _status(bq) == "not_an_issue"

  def test_no_count_is_not_taken_for_a_change(self, bq, client, april):
    _stopped(client)
    _affected(bq, None)
    assert _update(client, april).applied
    assert _statuses(bq) == [CLOSED]

  def test_two_calls_at_once_count_as_one(self, bq, client, april):
    """Both can store a row, and then each event is there twice."""
    table = "`test-project.analytics.agent_issue_events`"
    _stopped(client)
    for step in range(2):
      _update(client, april)
      bq.db.execute(
          f"INSERT INTO {table} SELECT 'x' || event_id, issue_id, event_type,"
          " status, reason, decided_by, person_name, decided_at + 1,"
          " change_url, deployment, deployed_at, agent_version, created_at"
          f" FROM {table} WHERE event_type = 'status'"
          " ORDER BY decided_at DESC LIMIT 1"
      )
      _fails(client, "back")
    assert [s for s, _, _ in _statuses(bq)] == ["resolved"] * 2 + ["open"] * 2
    (issue,) = list_issues(client)
    assert (issue.status, issue.reopened_count) == ("open", 1)
    assert _update(client, april).action == "none"

  def test_a_clock_that_is_behind(self, bq, client, april, monkeypatch):
    """The event must still be the latest, or every call would write one."""
    _stopped(client)
    ahead = datetime.now(timezone.utc)
    set_issue_status(client, april, "in_progress", reason="a", decided_at=ahead)
    _stop_clock(monkeypatch, ahead - timedelta(minutes=5))
    _update(client, april)
    assert _status(bq) == "resolved"
    assert _update(client, april).action == "none"
    assert len(_statuses(bq)) == 2

  def test_the_baseline_days_reach_the_check(self, client, april):
    _stopped(client)
    found = update_issue_from_check(client, april, "april", baseline_days=3)
    assert found.check.baseline_start == DEPLOYED - timedelta(days=3)

  def test_the_summary_says_what_changes(self, client, april):
    _stopped(client)
    would = update_issue_from_check(client, april, "april")
    did = _update(client, april)
    nothing = _update(client, april)
    assert [f.summary().splitlines()[0] for f in (would, did, nothing)] == [
        "Would change the status from open to resolved",
        "Changed the status from open to resolved",
        "Nothing to do: the issue is resolved (no_new_failure)",
    ]
    assert did.summary().endswith("\n" + did.check.summary())
    _fails(client, "back")
    assert (
        _update(client, april)
        .summary()
        .startswith(
            "Changed the status from resolved to open\nSessions that failed"
            " with the issue since deployment 'april': 1\nstill_happening\n"
        )
    )

  @pytest.mark.parametrize(
      "changes, error, message",
      [
          ({"apply": 1}, TypeError, "apply must be"),
          ({"issue_id": " "}, ValueError, "issue_id must be"),
          ({"deployment": ""}, ValueError, "deployment must be"),
          ({"deployment": "june"}, ValueError, "has no fix"),
          ({"baseline_days": 0}, ValueError, "baseline_days"),
          ({"baseline_days": True}, TypeError, "baseline_days"),
          ({"baseline_days": 1.5}, TypeError, "baseline_days"),
      ],
  )
  def test_what_is_refused(self, bq, client, april, changes, error, message):
    _stopped(client)
    given = {"issue_id": april, "deployment": "april", "apply": True}
    bq.queries.clear()
    with pytest.raises(error, match=message):
      update_issue_from_check(client, **(given | changes))
    # Only an unknown fix needs a query to be found out.
    assert bool(bq.queries) == (changes == {"deployment": "june"})
    assert _statuses(bq) == []

  def test_what_counts_as_a_reopening(self, bq, client, april):
    """From ``resolved`` to open, and nothing else."""
    for day, status in enumerate(("resolved", "not_an_issue", "open")):
      set_issue_status(
          client,
          april,
          status,
          reason="a",
          decided_by="person" if status == "resolved" else None,
          decided_at=DAY_1 + timedelta(days=day),
      )
    assert _summary(bq)[0]["reopened_count"] == 0

  @pytest.mark.parametrize("first, second", [("a", "b"), ("b", "a")])
  def test_two_equal_events_at_one_time(self, bq, client, april, first, second):
    """The smaller ID counts, whichever was stored first."""
    set_issue_status(
        client,
        april,
        "resolved",
        reason="a",
        decided_by="production_check",
        decided_at=DAY_1,
    )
    table = "`test-project.analytics.agent_issue_events`"
    for event_id, deployment in ((first, first), (second, second)):
      bq.db.execute(
          f"INSERT INTO {table} SELECT ?, issue_id, event_type, status, reason,"
          " decided_by, person_name, decided_at + 1, change_url, ?,"
          f" deployed_at, agent_version, created_at FROM {table}"
          " WHERE event_type = 'status' ORDER BY decided_at LIMIT 1",
          (event_id, deployment),
      )
      _fix(client, april, deployment=deployment, deployed_at=DEPLOYED)
    _stopped(client)
    _fails(client, "back")
    assert "since deployment 'a'" in _update(client, april).reason

  def test_case_is_never_ignored(self, bq, client):
    bq.default_collation = "COLLATE NOCASE"
    fetch = create_issue(client, FETCH)
    for name in ("april", "APRIL"):
      _fix(client, fetch, deployment=name, deployed_at=DEPLOYED)
    _stopped(client)
    _update(client, fetch)
    set_issue_status(client, fetch, "open", reason="a")
    assert _update(client, fetch).reason == "closed_before"
    assert _update(client, fetch, "APRIL").action == "close"

  def test_the_guide(self, bq, client, april, capsys):
    """Its example only looks first, and then closes the issue."""
    guide = pathlib.Path(__file__).parents[1] / "docs/failure_diagnosis.md"
    text = guide.read_text(encoding="utf-8")
    section = text.split("## Close and reopen an issue from a check\n")[1]
    section = section.split("\n## ")[0]
    (code,) = re.findall(r"```python\n(.*?)```", section, re.S)
    name = "support-2026-03-02"
    _fix(client, april, deployment=name, deployed_at=DEPLOYED)
    _stopped(client)
    look, close = code.split("  # this has written nothing\n")
    given = {"client": client, "issue_id": april}
    exec(look, given)
    printed = capsys.readouterr().out
    assert printed.startswith("Would change the status from open to resolved")
    assert _statuses(bq) == []
    exec(close, given)
    assert _statuses(bq) == [("resolved", "production_check", name)]
