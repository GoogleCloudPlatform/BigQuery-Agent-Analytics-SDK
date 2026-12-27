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
import json
import re
import sqlite3
from types import SimpleNamespace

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
from bigquery_agent_analytics.issue_store import create_issue
from bigquery_agent_analytics.issue_store import DiagnosedSession
from bigquery_agent_analytics.issue_store import MatchingFields
from bigquery_agent_analytics.issue_store import record_diagnoses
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


class FakeBigQuery:
  """The two BigQuery client methods the store uses, over SQLite."""

  def __init__(self):
    self.db = sqlite3.connect(":memory:")
    self.db.row_factory = sqlite3.Row
    self.queries = []
    self.inserts = []
    self.insert_errors = []

  def query(self, sql, job_config=None):
    self.queries.append((sql, job_config))
    parameters = {
        p.name: _micros(p.value) if p.type_ == "TIMESTAMP" else p.value
        for p in job_config.query_parameters
    }
    if sql.startswith("CREATE TABLE"):
      for name, stored in (
          ("STRING", "TEXT"),
          ("TIMESTAMP", "INTEGER"),
          ("BOOL", "INTEGER"),
      ):
        sql = re.sub(rf"\b{name}\b", stored, sql)
    cursor = self.db.execute(sql, parameters)
    return SimpleNamespace(
        result=lambda: None, num_dml_affected_rows=cursor.rowcount
    )

  def insert_rows_json(self, table, rows, row_ids=None):
    self.inserts.append((table, rows, row_ids))
    if self.insert_errors:
      return self.insert_errors
    times = ("failure_time", "diagnosed_at", "created_at")
    for row in rows:
      row = {k: _micros(v) if k in times else v for k, v in row.items()}
      names = ", ".join(row)
      marks = ", ".join(f":{name}" for name in row)
      self.db.execute(f"INSERT INTO `{table}` ({names}) VALUES ({marks})", row)
    return []

  def rows(self, name):
    found = self.db.execute(f"SELECT * FROM `test-project.analytics.{name}`")
    return [dict(row) for row in found]


@pytest.fixture
def bq():
  return FakeBigQuery()


@pytest.fixture
def client(bq):
  return Client("test-project", "analytics", verify_schema=False, bq_client=bq)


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
