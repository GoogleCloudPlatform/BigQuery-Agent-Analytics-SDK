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
"""Tests for rule-based span attribution (parent #435).

Every session is a small synthetic ``agent_events`` fixture built in this
file, shaped like the rows the ADK BigQuery plugin writes. Nothing reaches
BigQuery.
"""

from __future__ import annotations

import copy
import dataclasses
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import re
import time

import pytest

from bigquery_agent_analytics import failure_taxonomy
from bigquery_agent_analytics import rule_taxonomy
from bigquery_agent_analytics.rule_taxonomy import _answer_contains_reference
from bigquery_agent_analytics.rule_taxonomy import _answer_holds
from bigquery_agent_analytics.rule_taxonomy import _parse_reference
from bigquery_agent_analytics.rule_taxonomy import _reference_seen_in
from bigquery_agent_analytics.rule_taxonomy import _reports_value
from bigquery_agent_analytics.rule_taxonomy import collect_session_facts
from bigquery_agent_analytics.rule_taxonomy import label_failed_session_rules
from bigquery_agent_analytics.rule_taxonomy import primary_label
from bigquery_agent_analytics.rule_taxonomy import RuleFailureLabel
from bigquery_agent_analytics.rule_taxonomy import ToolProfile

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

# A data-analysis agent: one tool runs code, one previews a file.
_PROFILE = ToolProfile(
    compute_tools={"run_code"},
    preview_tools={"preview"},
    purpose_arg="purpose",
    tool_error_pattern=r"\AERROR:",
    failed_call_pattern=r"\Aexit code [1-9]",
    output_filter=lambda text: text.split("\n", 1)[-1],
)


class _Session:
  """Builds the rows of one session in timestamp order."""

  def __init__(self, session_id="sess-1"):
    self.session_id = session_id
    self.invocation_id = None
    self.rows = []

  def add(self, event_type, content=None, *, span_id=None, **fields):
    n = len(self.rows) + 1
    row = {
        "session_id": self.session_id,
        "invocation_id": self.invocation_id,
        "trace_id": "trace-1",
        "span_id": span_id or f"span-{n}",
        "event_id": f"event-{n}",
        "event_type": event_type,
        "agent": "analyst",
        "timestamp": _T0 + timedelta(seconds=n),
        "content": json.dumps(content) if content is not None else None,
        "status": "OK",
        "error_message": None,
    }
    row.update(fields)
    self.rows.append(row)
    return self

  def start(self, prompt="What is the mean rainfall?"):
    self.add("INVOCATION_STARTING")
    self.add("USER_MESSAGE_RECEIVED", {"text": prompt})
    return self.add("AGENT_STARTING")

  def llm(self, response):
    return self.add("LLM_RESPONSE", {"response": response})

  def tool(
      self, name, args, result, *, error=False, done=True, truncated=False
  ):
    span_id = f"tool-{len(self.rows) + 1}"
    self.llm(f"call: {name}")
    self.add("TOOL_STARTING", {"tool": name, "args": args}, span_id=span_id)
    if error:
      self.add(
          "TOOL_ERROR",
          {"tool": name},
          span_id=span_id,
          status="ERROR",
          error_message=result,
      )
    elif done:
      self.add(
          "TOOL_COMPLETED",
          {"tool": name, "result": result},
          span_id=span_id,
          is_truncated=truncated,
      )
    return self

  def answer(self, text):
    self.llm(f"text: '{text}'")
    self.add("AGENT_COMPLETED")
    return self.add("INVOCATION_COMPLETED")

  def call_limit(self, limit=30):
    message = f"Max number of llm calls limit of `{limit}` exceeded"
    for event_type in ("AGENT_ERROR", "INVOCATION_ERROR"):
      self.add(event_type, status="ERROR", error_message=message)
    return self

  def last_span(self):
    return self.rows[-1]["span_id"]

  def end_first(self):
    """Ties the last call's end row with its start and sorts it first.

    The session query in ``client.py`` breaks timestamp ties by
    ``event_type``, so TOOL_COMPLETED and TOOL_ERROR come before
    TOOL_STARTING.
    """
    start, end = self.rows[-2], self.rows[-1]
    assert start["event_type"] == "TOOL_STARTING"
    end["timestamp"] = start["timestamp"]
    self.rows[-2:] = [end, start]
    return self


def _rules(session, **kwargs):
  kwargs.setdefault("profile", _PROFILE)
  return label_failed_session_rules(session.rows, **kwargs)


def _ids(labels):
  return [label.rule_id for label in labels]


def _by_rule(labels):
  return {label.rule_id: label for label in labels}


def _steps(session):
  return collect_session_facts(session.rows, profile=_PROFILE).steps


def _nullable_status_rows(session):
  pd = pytest.importorskip("pandas")
  frame = pd.DataFrame(session.rows)
  frame["status"] = frame["status"].astype("string")
  return [row._asdict() for row in frame.itertuples(index=False)]


def _label(**overrides):
  fields = dict(
      session_id="sess-1",
      trace_id="trace-1",
      span_id="span-1",
      failure_category="turn-waste",
      evidence="x",
      confidence=0.7,
      target_kind="span",
      rule_id="TEST",
  )
  fields.update(overrides)
  return RuleFailureLabel(**fields)


def _pasted_session(pasted_lines, *, after=None):
  """A preview, then code that pastes ``pasted_lines`` of it, then ``after``."""
  preview = [f"station_{i},{100 + i}.5" for i in range(5)]
  code = "data = '''\n" + "\n".join(preview[:pasted_lines]) + "\n'''"
  session = _Session().start()
  session.tool("preview", {"path": "/data/rain.csv"}, "\n".join(preview))
  session.tool("run_code", {"code": code}, "exit code 0\n102.5")
  if after:
    after(session)
  return session.answer("102.5")


class TestRuleFailureLabel:

  def test_as_tuple_is_the_rfc_shape(self):
    label = _label()
    assert label.as_tuple() == ("trace-1", "span-1", "turn-waste", "x", 0.7)

  def test_categories_are_the_frozen_names_except_unknown(self):
    assert rule_taxonomy.RULE_CATEGORY_NAMES == tuple(
        n for n in failure_taxonomy.FROZEN_CATEGORY_NAMES if n != "unknown"
    )

  @pytest.mark.parametrize("category", ["unknown", "timeout", ""])
  def test_rejects_other_categories(self, category):
    with pytest.raises(ValueError, match="G1-frozen"):
      _label(failure_category=category)

  @pytest.mark.parametrize("confidence", [0, 0.0, 1.5, -0.1, True, "0.5"])
  def test_rejects_confidence_outside_unit_interval(self, confidence):
    with pytest.raises(ValueError, match="confidence"):
      _label(confidence=confidence)

  @pytest.mark.parametrize("confidence", [1.0, 1, 0.01])
  def test_accepts_confidence_up_to_one(self, confidence):
    assert _label(confidence=confidence).confidence == confidence

  def test_rejects_missing_span_id(self):
    with pytest.raises(ValueError, match="never invent"):
      _label(span_id="")

  def test_rejects_unknown_target_kind(self):
    with pytest.raises(ValueError, match="target_kind"):
      _label(target_kind="session")

  def test_rejects_empty_rule_id(self):
    with pytest.raises(ValueError, match="rule_id"):
      _label(rule_id="")


def _tie(session, start, end):
  """Gives these rows one time, in the order the session query has them."""
  rows = session.rows[start:end]
  for row in rows:
    row["timestamp"] = rows[0]["timestamp"]
  session.rows[start:end] = sorted(rows, key=lambda row: row["event_type"])


class TestToolProfile:

  def test_tool_names_become_frozensets(self):
    profile = ToolProfile(compute_tools=["a", "a"], preview_tools=("b",))
    assert profile.compute_tools == frozenset({"a"})
    assert profile.preview_tools == frozenset({"b"})

  def test_rejects_a_bare_string(self):
    with pytest.raises(TypeError, match="compute_tools"):
      ToolProfile(compute_tools="run_code")

  def test_rejects_an_invalid_pattern(self):
    with pytest.raises(Exception):
      ToolProfile(tool_error_pattern="(")

  @pytest.mark.parametrize(
      "name", ["tool_error_pattern", "failed_call_pattern"]
  )
  @pytest.mark.parametrize("pattern", [b"ERROR", re.compile(b"ERROR")])
  def test_rejects_a_bytes_pattern(self, name, pattern):
    with pytest.raises(TypeError, match=f"{name} must be a str pattern"):
      ToolProfile(**{name: pattern})

  def test_accepts_a_compiled_str_pattern(self):
    profile = ToolProfile(tool_error_pattern=re.compile("^error", re.I))
    session = _Session().start().tool("t", {}, "Error: down").answer("1")
    assert _ids(_rules(session, profile=profile)) == ["TB-UNRECOVERED"]

  @pytest.mark.parametrize(
      "name", ["tool_error_pattern", "failed_call_pattern"]
  )
  @pytest.mark.parametrize(
      "pattern, before, after, failed",
      [
          (r"\Aexit code 1", "exit code 1\n", "", True),
          (r"KeyError: \w+\Z", "", "KeyError: x", True),
          (r"\AKeyError", "", "KeyError: x", False),
          (r"exit code 1\Z", "exit code 1\n", "", False),
          (r"(?s)\A\{.*\"error\".*\}\Z", "{", '"error": 1}', True),
          (r"exit code 1", "exit code 0\n", "done", False),
      ],
  )
  @pytest.mark.parametrize("size", [100, 50_000])
  def test_patterns_see_both_ends_of_a_result(
      self, name, pattern, before, after, failed, size
  ):
    profile = ToolProfile(compute_tools={"run_code"}, **{name: pattern})
    result = before + "y" * size + after
    session = _Session().start().tool("run_code", {"code": "x"}, result)
    facts = collect_session_facts(session.rows, profile=profile)
    assert facts.failed_steps == ((1,) if failed else ())

  def test_patterns_skip_the_middle_of_a_long_result(self):
    profile = ToolProfile(compute_tools={"t"}, failed_call_pattern="KeyError")
    session = _Session().start()
    for size in (4400, 4600):  # up to 9,000 characters are searched as they are
      session.tool("t", {}, "y" * size + "KeyError" + "y" * size)
    # The two ends don't make a match together.
    session.tool("t", {}, "y" * 4497 + "Key" + "y" * 99 + "Error" + "y" * 4495)
    facts = collect_session_facts(session.rows, profile=profile)
    assert facts.failed_steps == (1,)

  @pytest.mark.parametrize(
      "pattern, before, text, after",
      [
          (r"(?m)^ERROR:", 5000, "NO_ERROR: 0", 3992),
          (r"\bfailed\b", 3993, " failed_count", 5000),
          (r"(?m)failed$", 3994, "failed_ok", 5000),
          (r"\bfailed\b", 5000, "unfailed ", 3993),
          (r"failed\Z", 3994, "failed", 9000),
          # One word of 10,000 characters is cut in two, 4,500 from its ends.
          (r"(?m)^.*failed$", 4494, "failed_ok", 5500),
          (r".*failed\b", 4494, "failed_ok", 5500),
          (r"\bfailed", 5494, "unfailed", 4494),
          (r"(?m)^ERROR", 5498, "NO_ERROR", 4495),
          # A word at the cut is kept whole.
          (r"failed(?!_)", 3994, "failed_count ", 9000),
          (r"(?<!_)failed", 9000, " un_failed", 3994),
          (r"(?m)exit \w+$", 3996, "exit code 0 ", 9000),
          (r"failed(?!_)", 4000, f" {'x' * 493}failed_count", 9000),
          (r"(?<!_)failed", 9000, f"un_failed{'x' * 493} ", 4000),
          # The two ends are not on one line.
          (
              r"failed.*done",
              3000,
              f" failed {'x' * 4000}\n{'x' * 4000} done ",
              3000,
          ),
      ],
  )
  def test_patterns_do_not_match_where_a_long_result_is_cut(
      self, pattern, before, text, after
  ):
    result = "x" * before + text + "y" * after
    assert re.search(pattern, result) is None
    profile = ToolProfile(tool_error_pattern=pattern)
    session = _Session().start().tool("t", {}, result)
    assert _rules(session, profile=profile) == ()
    assert _rules(session.answer("1"), profile=profile) == ()

  @pytest.mark.parametrize(
      "pattern, result",
      [
          # The first part ends after 4,500 characters.
          (
              r"exit code:\s*(?!0\b)\S+",
              f"{'a' * 4489}exit code: 0 {'b' * 9000}",
          ),
          (r"exit code:\s*[^0\s]", f"{'a' * 4489}exit code: 0 {'b' * 9000}"),
          (r'"error":\s*\w+', f"""{'a' * 4491}"error": ""{'b' * 9000}"""),
          (r"stderr:\n\S+", f"{'a' * 4492}stderr:\n\n{'b' * 9000}"),
          (r"(?m)^(?!\{).+", '{"ok": true}\n' * 900),
          (r"\x00", "a b\n" * 4000),
          (r"[^\x00-\x7f]", "a b\n" * 4000),
          (r"(?a)\bfailed\b", f"{'x,' * 2247}failed_x,{'y,' * 6000}"),
          (r"failed(?!_)", f"{'x,' * 2247}failed_x,{'y,' * 6000}"),
          # What is left out still counts as a distance, and as characters.
          (
              r"(?s)ERROR.{0,20}code 1",
              f"{'x' * 4493} ERROR {'y' * 50_000} code 1 {'z' * 4492}",
          ),
          (r"(?s)ERROR[^|]*code 1", f"ERROR{'x' * 9000}|{'x' * 9000}code 1"),
          # Both ends count when the pattern looks for what is not there.
          (r"(?s)\A(?!.*exit code: 0)", f"{'a' * 30_000}exit code: 0\n"),
          (
              r"(?s)\AERROR.*\bfailed\b",
              f"ERROR_COUNT{'x' * 20_000}unfailed {'y' * 4493}",
          ),
      ],
  )
  def test_patterns_do_not_match_what_a_long_result_does_not_have(
      self, pattern, result
  ):
    assert re.search(pattern, result) is None
    profile = ToolProfile(tool_error_pattern=pattern)
    session = _Session().start().tool("t", {}, result)
    assert _rules(session, profile=profile) == ()
    assert _rules(session.answer("1"), profile=profile) == ()

  @pytest.mark.parametrize(
      "pattern, result",
      [
          (
              r"(?m)foo.*bar$|ERROR",
              "foo ERROR " + "x" * 3987 + "bar" + "z" * 9000,
          ),
          (r"(?m)^failed$", "x\n" * 2000 + "failed\n" + "x\n" * 4000),
          (r"(?m)^failed$", "x\n" * 4000 + "failed\n" + "x\n" * 1997),
          (r"(?m)^ERROR.*$", "ERROR " + "x" * 20_000),
          (r"\bfailed\b", "x" * 3994 + " failed " + "x" * 9000),
          # One that the cut makes comes before one that is there.
          (
              r"(?m)foo.*bar$|ERROR",
              f"foo ERROR {'x' * 4487}bar{'z' * 5000}\n{'z' * 5000}",
          ),
          (r"(?s)Traceback.*KeyError", f"Traceback{'y' * 50_000}KeyError: 1"),
          (
              r"(?s)\AERROR[^|]*\|[^|]*code 1\Z",
              f"ERROR{'x' * 5000}|{'x' * 5000}code 1",
          ),
          (r"(?s)\A(?!.*exit code: 0)", f"{'a' * 30_000}exit code: 1\n"),
      ],
  )
  def test_patterns_match_up_to_where_a_long_result_is_cut(
      self, pattern, result
  ):
    profile = ToolProfile(tool_error_pattern=pattern)
    session = _Session().start().tool("t", {}, result).answer("1")
    assert _ids(_rules(session, profile=profile)) == ["TB-UNRECOVERED"]

  def test_a_pattern_can_span_the_whole_of_a_long_result(self):
    profile = ToolProfile(tool_error_pattern=r"(?s)\AERROR.*code 1\Z")
    session = _Session().start()
    session.tool("t", {}, "ERROR" + "y" * 9000 + "code 1").answer("1")
    assert _ids(_rules(session, profile=profile)) == ["TB-UNRECOVERED"]

  @pytest.mark.parametrize(
      "pattern, result",
      [
          (".*failed", "y" * 500_000),
          (
              "(?m)^.*ERROR.*failed$",
              "ERROR" * 798 + "xxxxfailed" + "ERROR" * 200_000,
          ),
      ],
  )
  def test_a_slow_pattern_ends_on_a_long_line(self, pattern, result):
    # On all of these lines, one search takes minutes.
    profile = ToolProfile(tool_error_pattern=pattern)
    session = _Session().start().tool("t", {}, result).answer("1")
    started = time.perf_counter()
    assert _rules(session, profile=profile) == ()
    assert time.perf_counter() - started < 10

  def test_rejects_an_output_filter_that_is_not_callable(self):
    with pytest.raises(TypeError, match="output_filter"):
      ToolProfile(output_filter="strip")


class TestSessionFacts:

  def test_pairs_tool_calls_and_strips_purpose(self):
    session = (
        _Session()
        .start()
        .tool("preview", {"path": "a.csv", "purpose": "look"}, "x,y")
        .tool("run_code", {"code": "print(1)"}, "exit code 1\nBoom")
        .tool("run_code", {"code": "print(2)"}, "", done=False)
    )
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    first, second, third = facts.steps
    assert (first.tool, first.args, first.purpose) == (
        "preview",
        {"path": "a.csv"},
        "look",
    )
    assert first.status == "OK" and first.result == "x,y"
    assert second.status == "OK" and facts.failed_steps == (2,)
    assert third.status == "MISSING"

  def test_exposes_is_truncated_on_steps(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x,y ...", truncated=True)
    session.tool("preview", {"path": "b.csv"}, "x,y")
    assert [s.is_truncated for s in _steps(session)] == [True, False]

  def test_drops_rows_that_repeat_an_event_id(self):
    # The plugin writes at least once; a retried write keeps its event_id.
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    start = next(r for r in session.rows if r["event_type"] == "TOOL_STARTING")
    session.rows.insert(session.rows.index(start) + 1, dict(start))
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert len(facts.steps) == 1
    assert facts.steps[0].status == "OK"
    assert facts.repeats == ()

  def test_drops_a_repeated_start_after_its_call_ended(self):
    # A fast call can log its start and end with the same timestamp; the
    # retried copy of the start then sorts after the end row.
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    start, end = session.rows[-2], session.rows[-1]
    end["timestamp"] = start["timestamp"]
    session.rows.append(dict(start))
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert [s.status for s in facts.steps] == ["OK"]
    assert len(facts.rows) == len(session.rows) - 1

  def test_ignores_a_second_start_of_an_open_call(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    start = next(r for r in session.rows if r["event_type"] == "TOOL_STARTING")
    copy = dict(start, event_id="another-id")
    session.rows.insert(session.rows.index(start) + 1, copy)
    assert len(_steps(session)) == 1

  def test_ignores_a_second_end_row_of_a_call(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.rows.append(
        dict(
            session.rows[-1],
            event_id="another-id",
            content=json.dumps({"tool": "preview", "result": "y"}),
        )
    )
    assert [(s.status, s.result) for s in _steps(session)] == [("OK", "x")]

  def test_pairs_consecutive_calls_on_one_span_in_order(self):
    # A writer may stamp every row with the same ambient span id.
    session = _Session().start()
    session.tool("run_code", {"code": "a"}, "boom", error=True)
    session.tool("run_code", {"code": "b"}, "boom", error=True)
    session.tool("run_code", {"code": "c"}, "exit code 0\n42")
    session.answer("42")
    for row in session.rows:
      row["span_id"] = "ambient"
    steps = _steps(session)
    assert [(s.args["code"], s.status) for s in steps] == [
        ("a", "ERROR"),
        ("b", "ERROR"),
        ("c", "OK"),
    ]
    assert "TB-UNRECOVERED" not in _by_rule(_rules(session))

  @pytest.mark.parametrize("end_type", ["TOOL_COMPLETED", "TOOL_ERROR"])
  def test_pairs_an_end_row_sorted_before_its_start(self, end_type):
    error = end_type == "TOOL_ERROR"
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "boom", error=error).end_first()
    assert session.rows[-2]["event_type"] == end_type
    (step,) = _steps(session)
    assert step.args == {"code": "x"}
    assert step.status == ("ERROR" if error else "OK")
    assert step.row == len(session.rows) - 1  # the start row

  def test_pairs_rows_without_a_span_id_by_tool_name(self):
    session = _Session().start()
    session.tool("run_code", {"code": "a"}, "exit code 0\n1")
    session.tool("run_code", {"code": "b"}, "exit code 0\n2")
    session.answer("2")
    for row in session.rows:
      if row["event_type"].startswith("TOOL_"):
        row["span_id"] = None
    steps = _steps(session)
    assert [(s.args, s.status, s.result) for s in steps] == [
        ({"code": "a"}, "OK", "exit code 0\n1"),
        ({"code": "b"}, "OK", "exit code 0\n2"),
    ]
    # Unpaired, the last call looked unfinished, and TB-UNRECOVERED could
    # not anchor to it.
    assert _rules(session) == ()

  def test_pairs_an_end_row_without_a_span_id_with_its_start(self):
    session = _Session().start().tool("run_code", {"code": "x"}, "1")
    session.rows[-1]["span_id"] = None
    (step,) = _steps(session)
    assert (step.args, step.status, step.span_id) == (
        {"code": "x"},
        "OK",
        session.rows[-2]["span_id"],
    )

  def test_pairs_rows_with_a_new_span_id_on_every_row(self):
    # Some writers (e.g. the SDK's seed_events) give every row its own id.
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x")
    session.tool("preview", {"path": "b.csv"}, "y")
    for n, row in enumerate(session.rows):
      row["span_id"] = f"row-{n}"
    steps = _steps(session)
    assert [(s.args["path"], s.result) for s in steps] == [
        ("a.csv", "x"),
        ("b.csv", "y"),
    ]

  def test_drops_a_start_stored_twice_when_its_end_sorts_first(self):
    # The bundled writer has no event_id and writes at least once.
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n42").end_first()
    session.rows.append(dict(session.rows[-1]))
    for row in session.rows:
      row.pop("event_id")
    session.answer("42")
    assert [s.status for s in _steps(session)] == ["OK"]
    assert _rules(session) == ()

  def test_an_identical_retry_on_one_span_is_a_second_call(self):
    session = _Session().start()
    for _ in range(2):
      session.tool("run_code", {"code": "a"}, "exit code 1\nKeyError")
    session.answer("1")
    for row in session.rows:
      row["span_id"] = "ambient"
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert (len(facts.steps), facts.repeats) == (2, (2,))

  def test_parallel_calls_on_one_span_pair_by_tool_name(self):
    session = _Session().start()
    session.add("TOOL_STARTING", {"tool": "preview", "args": {"path": "a"}})
    session.add("TOOL_STARTING", {"tool": "run_code", "args": {"code": "x"}})
    session.add("TOOL_COMPLETED", {"tool": "run_code", "result": "42"})
    session.add(
        "TOOL_ERROR",
        {"tool": "preview"},
        status="ERROR",
        error_message="file not found",
    )
    for row in session.rows:
      row["span_id"] = "ambient"
    assert [(s.tool, s.status) for s in _steps(session)] == [
        ("preview", "ERROR"),
        ("run_code", "OK"),
    ]

  def test_a_span_end_skips_a_later_start(self):
    # A start-less end on the invocation span must not take the next call.
    session = _Session().start()
    session.add("TOOL_COMPLETED", {"tool": "approve", "result": "approved"})
    session.add("TOOL_STARTING", {"tool": "run_code", "args": {"code": "x"}})
    session.add(
        "TOOL_ERROR",
        {"tool": "run_code"},
        status="ERROR",
        error_message="ERROR: down",
    )
    for row in session.rows[-3:]:
      row["span_id"] = "invocation"
    steps = _steps(session)
    assert [(s.tool, s.args, s.status) for s in steps] == [
        ("approve", {}, "OK"),
        ("run_code", {"code": "x"}, "ERROR"),
    ]

  def test_pairs_a_tied_end_without_a_span_id(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n1").end_first()
    for row in session.rows[-2:]:
      row["span_id"] = None
    (step,) = _steps(session)
    assert (step.args, step.status) == ({"code": "x"}, "OK")

  def test_a_start_less_end_belongs_to_its_invocation(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().tool("preview", {"path": "a"}, "x").answer("1")
    session.invocation_id = "inv-2"
    session.start()
    session.add(
        "TOOL_COMPLETED", {"tool": "preview", "result": "y"}, span_id="inv"
    )
    session.answer("2")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert [s.result for s in facts.run_steps] == ["y"]

  def test_resumed_long_running_results_are_not_repeats(self):
    # The ADK plugin logs a long-running tool's pending result on the call
    # span, then each result the user sends back as TOOL_COMPLETED on the
    # invocation span, which no TOOL_STARTING has.
    session = _Session().start()
    for order in ("o1", "o2"):
      session.tool("approve", {"order": order}, "pending")
    for _ in range(2):
      session.add(
          "TOOL_COMPLETED",
          {"tool": "approve", "result": "approved"},
          span_id="invocation",
      )
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert [(s.args, s.result) for s in facts.steps] == [
        ({"order": "o1"}, "pending"),
        ({"order": "o2"}, "pending"),
        ({}, "approved"),
        ({}, "approved"),
    ]
    assert facts.repeats == ()

  def test_tool_name_fallback_skips_a_later_start(self):
    session = _Session().start()
    session.add("TOOL_COMPLETED", {"tool": "preview", "result": "early"})
    session.add("TOOL_STARTING", {"tool": "preview", "args": {"path": "a"}})
    for row in session.rows[-2:]:
      row["span_id"] = None
    assert [(s.result, s.status) for s in _steps(session)] == [
        ("early", "OK"),
        ("", "MISSING"),
    ]

  def test_tool_name_fallback_skips_a_start_with_its_own_end(self):
    # The NULL-span end row sorts between the call's start and its own end.
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    other = dict(
        session.rows[-1],
        span_id=None,
        event_id="other",
        content=json.dumps({"tool": "preview", "result": "other"}),
    )
    session.rows.insert(len(session.rows) - 1, other)
    assert [(s.args, s.result) for s in _steps(session)] == [
        ({"path": "a.csv"}, "x"),
        ({}, "other"),
    ]

  def test_end_rows_on_a_span_no_start_has_are_separate_calls(self):
    # The ADK plugin logs a long-running tool's resumed results on the
    # invocation span, with no TOOL_STARTING of their own.
    session = _Session().start()
    for result in ("approved", "shipped"):
      session.add(
          "TOOL_COMPLETED",
          {"tool": "ask_human", "result": result},
          span_id="invocation",
      )
    assert [s.result for s in _steps(session)] == ["approved", "shipped"]

  def test_pairs_string_timestamps_of_different_precision(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.rows[-1]["span_id"] = None  # pairs by tool name and time
    session.rows[-2]["timestamp"] = "2026-01-01T00:00:04Z"
    session.rows[-1]["timestamp"] = "2026-01-01T00:00:04.000500Z"
    for row in session.rows[:-2]:
      row["timestamp"] = row["timestamp"].isoformat()
    assert [s.status for s in _steps(session)] == ["OK"]

  def test_counts_an_end_row_without_a_start(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.answer("1")
    session.rows = [
        r for r in session.rows if r["event_type"] != "TOOL_STARTING"
    ]
    (step,) = _steps(session)
    assert (step.tool, step.args, step.status, step.result) == (
        "preview",
        {},
        "OK",
        "x",
    )
    assert "TB-NO-TOOLS" not in _by_rule(_rules(session))

  @pytest.mark.parametrize("flagged", ["TOOL_STARTING", "TOOL_COMPLETED"])
  def test_is_truncated_when_either_row_is(self, flagged):
    session = _Session().start().tool("run_code", {"code": "x"}, "1")
    next(r for r in session.rows if r["event_type"] == flagged)[
        "is_truncated"
    ] = True
    assert _steps(session)[0].is_truncated

  def test_repeats_ignore_the_purpose_argument(self):
    session = _Session().start()
    for purpose in ("first look", "second look"):
      session.tool("preview", {"path": "a.csv", "purpose": purpose}, "x")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.repeats == (2,)

  @pytest.mark.parametrize(
      "content, repeats",
      [
          ({"tool": "run_code", "args": {"code": "x"}}, (2, 3)),
          ({"tool": "run_code", "args": {}}, (2, 3)),
          ({"tool": "run_code"}, ()),
          ({"tool": "run_code", "args": None}, ()),
          ({"tool": "run_code", "args": "[REDACTED]"}, ()),
          ({"tool": "run_code", "args": {"code": "[REDACTED]"}}, ()),
          (
              {"tool": "run_code", "args": {"c": "[REDACTED_SENSITIVE_TEXT]"}},
              (),
          ),
          ({"tool": "run_code", "args": {"c": ["-H x: [REDACTED]"]}}, ()),
          ({"args": {"code": "x"}}, ()),
          ({"tool": "[REDACTED]", "args": {"code": "x"}}, ()),
          (None, ()),
      ],
  )
  def test_repeats_need_the_whole_call(self, content, repeats):
    session = _Session().start()
    for _ in range(3):
      session.add("TOOL_STARTING", content, span_id=f"c{len(session.rows)}")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.repeats == repeats

  @pytest.mark.parametrize(
      "second, duplicate",
      [
          ("Load the rain data file!", True),
          ("load the rain data file again", True),  # Jaccard 5/6
          ("load rain data file now", False),  # Jaccard 4/6
          ("load data", False),  # too few words to compare
      ],
  )
  def test_near_duplicate_purposes(self, second, duplicate):
    session = _Session().start()
    first = "load the rain data file"
    session.tool("preview", {"path": "a.csv", "purpose": first}, "x")
    args = {"path": "a.csv", "rows": 9, "purpose": second}
    session.tool("preview", args, "y")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.near_duplicates == ((2,) if duplicate else ())

  @pytest.mark.parametrize(
      "first, second, duplicate",
      [
          (
              ("preview", {"path": "a.csv"}),
              ("preview", {"path": "b.csv"}),
              False,
          ),
          (
              ("preview", {"path": "a.csv"}),
              ("describe", {"path": "a.csv"}),
              True,
          ),
          (("run_code", {"code": "a"}), ("run_code", {"code": "b"}), True),
          (("run_code", {"code": "a"}), ("run_sql", {"code": "a"}), False),
          (("preview", {"path": "a.csv"}), ("run_code", {"code": "a"}), False),
          (("preview", {"path": "a.csv"}), ("preview", {"rows": 9}), False),
          (("a.csv", {"q": 1}), ("preview", {"path": "a.csv"}), False),
          (("preview", {"path": ""}), ("run_sql", {"path": ""}), False),
          (("preview", {"path": ""}), ("preview", {"path": ""}), True),
          ((None, {"q": 1}), (None, {"q": 2}), False),
          (("[REDACTED]", {"q": 1}), ("[REDACTED]", {"q": 2}), False),
          (
              ("preview", {"path": "[REDACTED]"}),
              ("preview", {"path": "[REDACTED]"}),
              False,
          ),
      ],
  )
  def test_near_duplicates_need_one_path_or_tool(
      self, first, second, duplicate
  ):
    session = _Session().start()
    for n, (tool, args) in enumerate((first, second)):
      args = dict(args, n=n, purpose="preview the data file")
      session.tool(tool, args, "x")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.near_duplicates == ((2,) if duplicate else ())
    assert (facts.top_duplicate is not None) is duplicate

  def test_redacted_purposes_are_not_near_duplicates(self):
    session = _Session().start()
    for n in range(2):
      args = {"code": str(n), "purpose": "[REDACTED]"}
      session.tool("run_code", args, "x")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert (facts.near_duplicates, facts.top_duplicate) == ((), None)

  def test_top_duplicate_counts_identical_purposes(self):
    session = _Session().start()
    for n in range(3):
      args = {"path": "a.csv", "rows": n, "purpose": "Load it"}
      session.tool("preview", args, "x")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.top_duplicate == ("Load it", 3)

  def test_top_duplicate_keeps_the_wording_of_its_own_path(self):
    session = _Session().start()
    for n, (path, purpose) in enumerate(
        [("a.csv", "LOAD IT"), ("b.csv", "Load it"), ("b.csv", "load it")]
    ):
      args = {"path": path, "rows": n, "purpose": purpose}
      session.tool("preview", args, "x")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert facts.top_duplicate == ("Load it", 2)

  def test_rows_are_ordered_by_timestamp(self):
    session = _Session().start().answer("42")
    facts = collect_session_facts(list(reversed(session.rows)))
    assert facts.rows[0]["event_type"] == "INVOCATION_STARTING"
    assert facts.final_response == "42"

  def test_session_id_skips_unusable_values(self):
    session = _Session().start().answer("42")
    session.rows[0]["session_id"] = "null"
    assert collect_session_facts(session.rows).session_id == "sess-1"

  def test_tolerates_rows_without_an_event_type(self):
    session = _Session().start()
    session.add(None)
    session.answer("42")
    assert collect_session_facts(session.rows).completed

  def test_tolerates_a_nullable_missing_event_type(self):
    pd = pytest.importorskip("pandas")
    session = _Session().start()
    session.add(None)
    session.answer("42")
    frame = pd.DataFrame(session.rows)
    frame["event_type"] = frame["event_type"].astype("string")
    rows = [row._asdict() for row in frame.itertuples(index=False)]
    assert collect_session_facts(rows).completed

  def test_rejects_several_sessions(self):
    rows = _Session("a").start().rows + _Session("b").start().rows
    with pytest.raises(ValueError, match="per-session"):
      label_failed_session_rules(rows)

  def test_rejects_no_rows(self):
    with pytest.raises(ValueError, match="no agent_events rows"):
      label_failed_session_rules([])


class TestToolBlockers:

  def test_nullable_status_on_clean_agent_completion(self):
    session = _Session().start().add("AGENT_COMPLETED", status=None)
    session.rows = [
        row
        for row in session.rows
        if not row["event_type"].startswith("INVOCATION_")
    ]
    rows = _nullable_status_rows(session)
    facts = collect_session_facts(rows, profile=_PROFILE)
    assert facts.completed
    label = _by_rule(label_failed_session_rules(rows, profile=_PROFILE))[
        "TB-NO-TOOLS"
    ]
    assert (label.failure_category, label.target_kind) == (
        "tool blockers",
        "gap_after_span",
    )

  def test_nullable_status_on_clean_invocation_completion(self):
    session = _Session().start().add("INVOCATION_COMPLETED", status=None)
    rows = _nullable_status_rows(session)
    facts = collect_session_facts(rows, profile=_PROFILE)
    assert facts.completed
    label = _by_rule(label_failed_session_rules(rows, profile=_PROFILE))[
        "TB-NO-TOOLS"
    ]
    assert (label.failure_category, label.target_kind) == (
        "tool blockers",
        "gap_after_span",
    )

  def test_nullable_status_on_tool_error(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "backend unavailable", error=True)
    session.rows[-1]["status"] = None
    session.rows[-1]["error_message"] = None
    session.answer("unknown")
    rows = _nullable_status_rows(session)
    facts = collect_session_facts(rows, profile=_PROFILE)
    assert facts.completed
    assert facts.steps[-1].status == "ERROR"
    assert _ids(label_failed_session_rules(rows, profile=_PROFILE)) == [
        "TB-UNRECOVERED"
    ]

  def test_nullable_status_with_error_message(self):
    session = (
        _Session()
        .start()
        .add(
            "INVOCATION_COMPLETED",
            status=None,
            error_message="backend unavailable",
            span_id="terminal-error",
        )
    )
    rows = _nullable_status_rows(session)
    facts = collect_session_facts(rows, profile=_PROFILE)
    assert not facts.completed
    label = _by_rule(label_failed_session_rules(rows, profile=_PROFILE))[
        "TB-ABORT"
    ]
    assert label.span_id == "terminal-error"
    assert "backend unavailable" in label.evidence

  def test_abort_anchors_to_the_first_error_outside_tool_rows(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "sandbox busy", error=True)
    session.tool("preview", {"path": "a.csv"}, "x")
    session.add(
        "LLM_ERROR",
        status="ERROR",
        error_message="429 RESOURCE_EXHAUSTED https://example.com",
        span_id="llm-err",
    )
    session.add("AGENT_ERROR", status="ERROR", error_message="429")
    labels = _rules(session)
    assert _ids(labels) == ["TB-ABORT"]
    label = labels[0]
    assert label.failure_category == "tool blockers"
    assert (label.span_id, label.target_kind) == ("llm-err", "span")
    assert "after 2 tool call(s): 429 RESOURCE_EXHAUSTED" in label.evidence
    assert label.confidence == 0.95

  def test_abort_strips_urls_from_other_errors(self):
    session = _Session().start()
    session.add(
        "AGENT_ERROR",
        status="ERROR",
        error_message="503 from https://api.example.com/v1/x\ntraceback",
    )
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert "503 from <url>" in label.evidence
    assert (
        "https://" not in label.evidence and "traceback" not in label.evidence
    )

  def test_abort_on_tool_errors_only_anchors_to_the_last_one(self):
    session = _Session().start()
    session.tool("run_code", {"code": "a"}, "sandbox busy", error=True)
    session.tool("run_code", {"code": "b"}, "sandbox gone", error=True)
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == _steps(session)[1].span_id
    assert "sandbox gone" in label.evidence

  def test_abort_skips_an_error_the_run_got_past(self):
    session = _Session().start()
    session.add(
        "LLM_ERROR",
        status="ERROR",
        error_message="429 RESOURCE_EXHAUSTED",
        span_id="early",
    )
    session.tool("preview", {"path": "a.csv"}, "x")
    session.tool("preview", {"path": "b.csv"}, "y")
    session.add(
        "AGENT_ERROR",
        status="ERROR",
        error_message="sandbox crashed",
        span_id="late",
    )
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "late"
    assert "after 2 tool call(s): sandbox crashed" in label.evidence

  def test_a_tool_call_that_worked_is_progress(self):
    session = _Session().start()
    session.llm("call: preview")
    session.add(
        "TOOL_STARTING", {"tool": "preview", "args": {}}, span_id="call"
    )
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="early"
    )
    session.add(
        "TOOL_COMPLETED", {"tool": "preview", "result": "x"}, span_id="call"
    )
    session.add(
        "AGENT_ERROR", status="ERROR", error_message="boom", span_id="late"
    )
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "late"

  def test_a_model_response_is_progress(self):
    session = _Session().start()
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="early"
    )
    session.llm("thinking")
    session.add(
        "AGENT_ERROR", status="ERROR", error_message="boom", span_id="late"
    )
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "late"

  def test_an_errored_model_response_is_not_progress(self):
    session = _Session().start()
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="early"
    )
    session.add("LLM_RESPONSE", {"response": "x"}, status="ERROR")
    session.add("AGENT_ERROR", status="ERROR", error_message="boom")
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "early"

  def test_a_model_response_with_an_error_message_is_not_progress(self):
    session = _Session().start()
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="early"
    )
    session.add("LLM_RESPONSE", {"response": "x"}, error_message="failed")
    session.add("AGENT_ERROR", status="ERROR", error_message="boom")
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "early"

  def test_abort_prefers_the_error_after_a_tool_error(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "busy", error=True)
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="llm-err"
    )
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "llm-err"

  def test_abort_on_a_result_that_reports_a_tool_failure(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "ERROR: disk full\ntrace")
    (label,) = _rules(session)
    assert (label.rule_id, label.span_id) == (
        "TB-ABORT",
        _steps(session)[0].span_id,
    )
    assert label.evidence == (
        "TOOL_COMPLETED logged an error that stopped the run after 1 tool"
        " call(s): ERROR: disk full; the run did not complete"
    )
    # Without the pattern, or after a model response, it is no such error.
    assert label_failed_session_rules(session.rows) == ()
    assert _rules(session.llm("I will try again")) == ()

  def test_abort_prefers_the_error_after_a_result_that_reports_one(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "ERROR: disk full")
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="llm-err"
    )
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "llm-err"

  def test_code_that_failed_is_not_an_abort(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 1\nKeyError")
    assert _rules(session) == ()

  def test_abort_on_parallel_tool_errors_anchors_to_the_last(self):
    session = _Session().start()
    session.llm("call: run_code | call: run_code")
    for span in ("t1", "t2"):
      session.add(
          "TOOL_STARTING",
          {"tool": "run_code", "args": {"code": span}},
          span_id=span,
      )
    for span in ("t1", "t2"):
      session.add(
          "TOOL_ERROR",
          {"tool": "run_code"},
          span_id=span,
          status="ERROR",
          error_message=span,
      )
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "t2"

  def test_a_completed_run_is_not_aborted(self):
    session = _Session().start()
    session.llm("text: '1'")
    session.add("AGENT_ERROR", status="ERROR", error_message="callback")
    session.add("INVOCATION_COMPLETED")
    assert "TB-ABORT" not in _by_rule(_rules(session))

  def test_abort_names_the_error_of_a_resumed_invocation(self):
    session = _Session().start()
    session.add("LLM_ERROR", status="ERROR", error_message="429")
    session.add("INVOCATION_ERROR", status="ERROR", error_message="429")
    session.add("INVOCATION_STARTING")
    session.add(
        "LLM_ERROR", status="ERROR", error_message="400 bad", span_id="late"
    )
    session.add("INVOCATION_ERROR", status="ERROR", error_message="400 bad")
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "late" and "400 bad" in label.evidence

  def test_no_abort_without_an_error_after_the_last_progress(self):
    session = _Session().start()
    session.add("LLM_ERROR", status="ERROR", error_message="429")
    session.tool("preview", {"path": "a.csv"}, "x")
    assert "TB-ABORT" not in _by_rule(_rules(session))

  def test_abort_counts_only_the_calls_before_it(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="llm-err"
    )
    session.add("TOOL_STARTING", {"tool": "preview", "args": {"path": "b"}})
    session.add("AGENT_ERROR", status="ERROR", error_message="429")
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "llm-err"
    assert "after 1 tool call(s)" in label.evidence

  def test_abort_on_a_tool_error_sorted_first_counts_its_call(self):
    session = _Session().start()
    session.tool("run_code", {"code": "a"}, "sandbox gone", error=True)
    label = _by_rule(_rules(session.end_first()))["TB-ABORT"]
    assert label.span_id == _steps(session)[0].span_id
    assert "after 1 tool call(s): sandbox gone" in label.evidence

  def test_a_sub_agent_completing_is_not_the_run_completing(self):
    session = _Session().start()
    session.add("AGENT_STARTING", agent="helper")
    session.tool("preview", {"path": "a.csv"}, "x")
    session.add("AGENT_COMPLETED", agent="helper")
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="llm-err"
    )
    session.add("AGENT_ERROR", status="ERROR", error_message="429")
    assert not collect_session_facts(session.rows).completed
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "llm-err"

  def test_an_earlier_invocation_completing_is_not_the_run_completing(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().tool("preview", {"path": "a.csv"}, "x").answer("1")
    session.invocation_id = "inv-2"
    session.start()
    session.add(
        "LLM_ERROR", status="ERROR", error_message="429", span_id="llm-err"
    )
    session.add("INVOCATION_ERROR", status="ERROR", error_message="429")
    facts = collect_session_facts(session.rows)
    assert (facts.invocation_id, facts.completed) == ("inv-2", False)
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "llm-err"
    assert "after 0 tool call(s)" in label.evidence

  def test_an_earlier_invocation_hitting_the_call_limit(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().tool("preview", {"path": "a.csv"}, "x").call_limit()
    session.invocation_id = "inv-2"
    session.start().tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.answer("1")
    facts = collect_session_facts(session.rows)
    assert facts.completed and not facts.call_limit_hit
    assert _rules(session) == ()

  def test_ids_that_never_repeat_do_not_split_the_run(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.answer("1")
    for n, row in enumerate(session.rows):
      row["invocation_id"] = f"inv-{n}"
    facts = collect_session_facts(session.rows)
    assert (facts.invocation_id, facts.completed) == (None, True)
    assert len(facts.run_steps) == 1

  def test_the_run_is_the_latest_invocation_in_any_row_order(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().add("AGENT_ERROR", status="ERROR", error_message="429")
    session.invocation_id = "inv-2"
    session.start().answer("1")
    session.rows[0]["timestamp"] = None
    for rows in (session.rows, list(reversed(session.rows))):
      facts = collect_session_facts(rows)
      assert (facts.invocation_id, facts.completed) == ("inv-2", True)

  def test_rows_without_a_timestamp_key_do_not_pick_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().add("AGENT_ERROR", status="ERROR", error_message="429")
    session.invocation_id = "inv-2"
    session.start().answer("1")
    del session.rows[0]["timestamp"]
    facts = collect_session_facts(session.rows)
    assert (facts.invocation_id, facts.completed) == ("inv-2", True)

  def test_a_transfer_completes_with_the_agent_that_took_over(self):
    # After transfer_to_agent, only the specialist logs AGENT_COMPLETED.
    session = _Session().start()
    session.tool("transfer_to_agent", {"agent_name": "specialist"}, "")
    session.add("AGENT_STARTING", agent="specialist")
    session.tool("run_code", {"code": "x"}, "ERROR: disk full")
    session.llm("text: 'Sorry, I could not finish.'")
    session.add("AGENT_COMPLETED", agent="specialist")
    session.add("INVOCATION_COMPLETED")
    assert collect_session_facts(session.rows).completed
    assert "TB-UNRECOVERED" in _by_rule(_rules(session))

  def test_a_resumed_invocation_that_completes(self):
    session = _Session().start()
    session.add("INVOCATION_ERROR", status="ERROR", error_message="429")
    session.add("INVOCATION_STARTING")
    session.answer("1")
    assert collect_session_facts(session.rows).completed

  def test_a_resumed_invocation_is_not_done_until_it_ends_again(self):
    # The first attempt answered and completed; the resumed one failed.
    session = _Session().start().tool("preview", {"path": "a"}, "x")
    session.answer("40 mm").add("INVOCATION_STARTING")
    assert not collect_session_facts(session.rows).completed
    session.add(
        "LLM_ERROR", status="ERROR", error_message="400 bad", span_id="late"
    )
    for rows in (session.rows, list(reversed(session.rows))):
      (label,) = label_failed_session_rules(rows)
      assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")
      assert "400 bad" in label.evidence

  def test_a_paused_run_that_goes_silent_after_its_resume(self):
    session = _Session().start().tool("run_code", {"code": "x"}, "pending")
    session.add("INVOCATION_COMPLETED")
    assert _ids(_rules(session)) == ["FIN-NO-ANSWER"]
    assert _rules(session.add("INVOCATION_STARTING")) == ()

  def test_a_silent_parent_did_not_complete_with_its_sub_agent(self):
    session = _Session().start()
    session.add("AGENT_STARTING", agent="helper")
    session.tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    assert _rules(session) == ()
    session.add("AGENT_COMPLETED")
    assert collect_session_facts(session.rows).completed
    assert _ids(_rules(session)) == ["FIN-NO-ANSWER"]

  def test_a_silent_parent_in_a_later_turn(self):
    # Without invocation ids or rows, the whole session is the run.
    session = _Session().add("AGENT_STARTING").add("AGENT_COMPLETED")
    session.add("AGENT_STARTING").add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED")
    assert collect_session_facts(session.rows).completed

  def test_a_sub_agent_without_a_start_row_does_not_complete_its_parent(self):
    session = _Session().start().add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  def test_an_outer_agent_completes_for_its_sub_agents(self):
    # seed_events logs AGENT_COMPLETED only for the outermost agent.
    session = _Session().start().add("AGENT_STARTING", agent="helper")
    assert collect_session_facts(session.add("AGENT_COMPLETED").rows).completed

  def test_an_unnamed_parent_did_not_complete_with_its_sub_agent(self):
    session = _Session().add("AGENT_STARTING", agent=None)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent=None)
    assert collect_session_facts(session.rows).completed

  def test_a_silent_parent_in_the_turn_after_a_transfer(self):
    session = _Session().add("AGENT_STARTING", agent="root")
    session.add("AGENT_TRANSFER", {"to_agent": "specialist"}, agent="root")
    session.add("AGENT_STARTING", agent="specialist")
    session.tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed
    session.add("AGENT_STARTING", agent="root")
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    assert _rules(session) == ()
    session.add("AGENT_COMPLETED", agent="root")
    assert collect_session_facts(session.rows).completed

  def test_an_error_after_the_completion_is_not_undone_by_a_later_row(self):
    session = _Session().add("AGENT_STARTING").add("AGENT_COMPLETED")
    session.add("LLM_ERROR", status="ERROR", error_message="boom")
    session.add("USER_MESSAGE_RECEIVED", {"text": "hello?"})
    assert not collect_session_facts(session.rows).completed

  def test_an_agent_completion_without_its_start_counts(self):
    session = _Session().add("AGENT_COMPLETED")
    assert collect_session_facts(session.rows).completed

  def test_an_agent_completion_without_a_name_counts(self):
    session = _Session().start().add("AGENT_COMPLETED", agent=None)
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize(
      "event_type, content",
      [
          ("TOOL_COMPLETED", {"tool": "transfer_to_agent", "result": None}),
          ("AGENT_TRANSFER", {"to_agent": "specialist"}),
      ],
  )
  def test_a_transfer_hands_the_run_over(self, event_type, content):
    session = _Session().start().add(event_type, content)
    session.add("AGENT_STARTING", agent="specialist")
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed

  def test_a_transfer_does_not_hide_how_the_invocation_ended(self):
    session = _Session().start().add("INVOCATION_ERROR", status="ERROR")
    session.add("AGENT_TRANSFER", {"to_agent": "specialist"})
    session.add("AGENT_STARTING", agent="specialist")
    session.add("AGENT_COMPLETED", agent="specialist")
    assert not collect_session_facts(session.rows).completed

  def test_an_end_sorted_before_its_start_completes_the_run(self):
    # Rows logged at one time are fetched in the order of their event type.
    session = _Session().start().answer("1")
    for row in session.rows:
      row["timestamp"] = _T0
    session.rows.sort(key=lambda row: row["event_type"])
    assert collect_session_facts(session.rows).completed
    session.rows = [
        r for r in session.rows if not r["event_type"].startswith("INVOC")
    ]
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("event_type", ["INVOCATION_ERROR", "AGENT_ERROR"])
  def test_an_error_sorted_before_its_start_is_the_abort(self, event_type):
    session = _Session()
    session.add(event_type, status="ERROR", error_message="boom", span_id="e")
    session.add("INVOCATION_STARTING").add("AGENT_STARTING")
    for row in session.rows:
      row["timestamp"] = _T0
    facts = collect_session_facts(session.rows)
    assert (facts.completed, facts.abort_row) == (False, 0)
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "e")

  @pytest.mark.parametrize("target", ["specialist", None])
  @pytest.mark.parametrize("event_type", ["AGENT_TRANSFER", "TOOL_COMPLETED"])
  def test_a_transfer_tied_with_the_start_of_its_agent(
      self, event_type, target
  ):
    session = _Session().add("AGENT_STARTING", agent="root")
    if event_type == "AGENT_TRANSFER":
      session.add(event_type, {"to_agent": target}, agent="root")
    else:
      args = {"agent_name": target} if target else None
      session.tool("transfer_to_agent", args, None)
    session.add("AGENT_STARTING", agent="specialist")
    n = len(session.rows)
    session.add("AGENT_COMPLETED", agent="specialist")
    everything = copy.deepcopy(session)
    _tie(everything, 0, n + 1)
    assert collect_session_facts(everything.rows).completed
    # Only the transfer and the start; a helper must not complete the run.
    del session.rows[n:]
    _tie(session, n - 2, n)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed

  def test_an_attempt_that_starts_when_the_last_one_ends(self):
    session = _Session().start().answer("1").add("INVOCATION_STARTING")
    _tie(session, len(session.rows) - 2, len(session.rows))
    assert not collect_session_facts(session.rows).completed
    session.add(
        "LLM_ERROR", status="ERROR", error_message="400 bad", span_id="late"
    )
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  def test_an_attempt_that_starts_when_the_agent_of_the_last_one_ends(self):
    session = _Session().start().answer("1").add("INVOCATION_STARTING")
    _tie(session, len(session.rows) - 3, len(session.rows))
    assert not collect_session_facts(session.rows).completed

  def test_an_attempt_that_starts_and_fails_at_one_time(self):
    session = _Session().start().answer("1").add("INVOCATION_STARTING")
    session.add("INVOCATION_ERROR", error_message="boom", span_id="late")
    _tie(session, len(session.rows) - 2, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("closed", [True, False])
  def test_an_error_goes_after_the_work_of_the_last_attempt(self, closed):
    session = _Session().start().llm("text: 'x'")
    if closed:
      session.add("AGENT_COMPLETED").add("INVOCATION_COMPLETED")
    session.add("INVOCATION_STARTING")
    session.add("LLM_ERROR", error_message="boom", span_id="late")
    _tie(session, 3, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("failed", [True, False])
  def test_an_error_goes_after_a_tool_call_that_worked(self, failed):
    session = _Session().start()
    session.tool("t", {}, "ERROR: down" if failed else "1")
    session.add("LLM_ERROR", error_message="boom", span_id="late")
    session.tool("t", {}, "1")
    _tie(session, 3, len(session.rows))
    profile = ToolProfile(tool_error_pattern="^ERROR")
    (label,) = _rules(session, profile=profile)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  def test_a_failed_tool_call_goes_after_one_that_worked(self):
    session = _Session().start().tool("t", {}, "ERROR: down")
    failed = session.last_span()
    _tie(session.tool("t", {}, "1"), 3, len(session.rows))
    profile = ToolProfile(tool_error_pattern="^ERROR")
    (label,) = _rules(session, profile=profile)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", failed)

  def test_an_attempt_that_fails_when_the_last_one_never_ended(self):
    session = _Session().start().llm("x").add("INVOCATION_STARTING")
    session.add("INVOCATION_ERROR", error_message="boom", span_id="late")
    _tie(session, len(session.rows) - 2, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("resumed", [True, False])
  def test_an_attempt_that_fails_as_it_starts_when_none_is_open(self, resumed):
    session = _Session()
    if resumed:
      session.start().answer("1")
    session.add("INVOCATION_STARTING")
    session.add("LLM_ERROR", error_message="boom", span_id="late")
    _tie(session, len(session.rows) - 2, len(session.rows))
    session.add("INVOCATION_ERROR", error_message="boom")
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  def test_a_retry_that_fails_at_once_with_the_same_error(self):
    session = _Session().start()
    for event_type in ("AGENT_ERROR", "INVOCATION_ERROR"):
      session.add(event_type, error_message="429")
    session.add("INVOCATION_STARTING")
    session.add("AGENT_ERROR", error_message="429", span_id="late")
    _tie(session, len(session.rows) - 4, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("event_type", ["LLM_ERROR", "AGENT_ERROR"])
  def test_an_error_is_of_the_attempt_that_logs_no_more(self, event_type):
    session = _Session().start().call_limit(10)
    session.rows[-2]["event_type"] = event_type
    del session.rows[-1]  # no INVOCATION_ERROR
    _tie(session.add("INVOCATION_STARTING"), 3, len(session.rows))
    silent = copy.deepcopy(session).add("LLM_REQUEST")
    facts = collect_session_facts(silent.rows)
    assert (facts.abort_row, facts.call_limit_row) == (None, None)
    limited = copy.deepcopy(session).call_limit(30)
    (label,) = label_failed_session_rules(limited.rows)
    assert label.rule_id == "TW-CALL-CAP" and "30-call" in label.evidence
    session.add("LLM_ERROR", error_message="400 bad", span_id="late")
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("agent_error", [True, False])
  def test_a_call_limit_tied_with_an_attempt_that_fails(self, agent_error):
    session = _Session().start().call_limit(10)
    if not agent_error:
      session.rows[-2].update(
          event_type="LLM_REQUEST", status="OK", error_message=None
      )
    session.add("INVOCATION_STARTING")
    session.add("AGENT_ERROR", error_message="400 bad", span_id="late")
    _tie(session, 3, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  def test_rows_of_one_time_keep_an_order_that_no_start_changes(self):
    session = _Session().add("AGENT_STARTING")
    session.add("LLM_ERROR", error_message="429").add("AGENT_COMPLETED")
    session.rows[2]["timestamp"] = session.rows[1]["timestamp"]
    assert collect_session_facts(session.rows).completed

  def test_a_turn_that_starts_when_the_last_one_ends(self):
    session = _Session().add("AGENT_STARTING").add("AGENT_COMPLETED")
    _tie(session.add("AGENT_STARTING"), 1, 3)
    assert not collect_session_facts(session.rows).completed

  def test_an_attempt_whose_agent_starts_and_ends_at_one_time(self):
    # The first attempt never ended; its agent is not the one that ends here.
    session = _Session().start().start().add("AGENT_COMPLETED")
    _tie(session, len(session.rows) - 2, len(session.rows))
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("end", ["INVOCATION_COMPLETED", "INVOCATION_ERROR"])
  @pytest.mark.parametrize("agent_ended", [True, False])
  def test_an_error_of_an_attempt_that_starts_when_the_last_one_ends(
      self, end, agent_ended
  ):
    session = _Session().start()
    if agent_ended:
      session.add("AGENT_COMPLETED")
    message = "first" if end == "INVOCATION_ERROR" else None
    session.add(end, error_message=message).add("INVOCATION_STARTING")
    session.add("AGENT_ERROR", error_message="second", span_id="late")
    _tie(session, len(session.rows) - 3, len(session.rows))
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  def test_an_error_logged_twice_belongs_to_the_attempt_it_ended(self):
    session = _Session().start().call_limit().add("INVOCATION_STARTING")
    _tie(session, len(session.rows) - 3, len(session.rows))
    session.add("LLM_ERROR", error_message="400 bad", span_id="late")
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", "late")

  @pytest.mark.parametrize("event_type", ["INVOCATION_ERROR", "AGENT_ERROR"])
  def test_an_error_goes_after_what_led_to_it(self, event_type):
    session = _Session().start().llm("x").add(event_type, error_message="429")
    _tie(session, 3, 5)
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "span-5"
    session = _Session().start().add("LLM_ERROR", error_message="429")
    session.add(event_type, error_message="429")
    _tie(session, 3, 5)
    assert _by_rule(_rules(session))["TB-ABORT"].span_id == "span-4"

  def test_a_sub_agent_that_starts_and_ends_when_its_parent_ends(self):
    session = _Session().add("AGENT_STARTING").add("AGENT_STARTING", agent="a")
    session.add("AGENT_COMPLETED", agent="a").add("AGENT_COMPLETED")
    _tie(session, 1, 4)
    assert collect_session_facts(session.rows).completed

  def test_a_whole_turn_when_the_last_one_ends(self):
    session = _Session().add("AGENT_STARTING").add("AGENT_COMPLETED")
    session.add("AGENT_STARTING").add("AGENT_COMPLETED")
    _tie(session, 1, 4)
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("sender", ["root", "analyst", None])
  def test_a_turn_after_a_transfer_that_starts_and_ends_at_one_time(
      self, sender
  ):
    # The root agent never completed, but it isn't running.
    session = _Session().add("AGENT_STARTING", agent="root")
    session.add("AGENT_TRANSFER", {"to_agent": "specialist"}, agent=sender)
    session.add("AGENT_STARTING", agent="specialist")
    session.add("AGENT_COMPLETED", agent="specialist")
    session.add("AGENT_STARTING", agent="root")
    session.add("AGENT_COMPLETED", agent="root")
    _tie(session, 4, 6)
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("sender", ["root", "other", None])
  @pytest.mark.parametrize("by_tool", [True, False])
  def test_a_transfer_without_a_target_tied_with_both_starts(
      self, by_tool, sender
  ):
    session = _Session().add("AGENT_STARTING", agent="root")
    if by_tool:
      content = {"tool": "transfer_to_agent", "args": None}
      session.add("TOOL_COMPLETED", content, agent=sender)
    else:
      session.add("AGENT_TRANSFER", {"to_agent": None}, agent=sender)
    session.add("AGENT_STARTING", agent="specialist")
    _tie(session, 0, 3)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed

  def test_a_transfer_tied_with_the_starts_in_any_order(self):
    session = _Session().add("AGENT_STARTING", agent="specialist")
    session.add("AGENT_STARTING", agent="root")
    session.add("AGENT_TRANSFER", {}, agent="root")
    _tie(session, 0, 3)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed

  def test_a_transfer_call_tied_with_its_end_names_the_agent(self):
    session = _Session().add("AGENT_STARTING", agent="root").llm("x")
    args = {"agent_name": "specialist"}
    session.tool("transfer_to_agent", args, None)
    _tie(session, len(session.rows) - 2, len(session.rows))
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  @pytest.mark.parametrize(
      "end, event_type, content",
      [
          ("TOOL_COMPLETED", "AGENT_TRANSFER", {}),
          ("TOOL_ERROR", "AGENT_TRANSFER", {}),
          (None, "AGENT_TRANSFER", {}),
          ("TOOL_ERROR", "TOOL_COMPLETED", {"tool": "transfer_to_agent"}),
      ],
  )
  def test_a_transfer_without_a_target_ignores_an_earlier_call(
      self, end, event_type, content
  ):
    session = _Session().add("AGENT_STARTING")
    call = {"tool": "transfer_to_agent", "args": {"agent_name": "first"}}
    session.add("TOOL_STARTING", call, span_id="call")
    if end:  # TOOL_ERROR rows have the arguments too
      session.add(end, call, span_id="call")
    session.add(event_type, content).add("AGENT_STARTING", agent="second")
    session.add("AGENT_COMPLETED", agent="second")
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("ended", [True, False])
  def test_a_transfer_ignores_a_call_of_an_earlier_turn(self, ended):
    session = _Session().add("AGENT_STARTING")
    call = {"tool": "transfer_to_agent", "args": {"agent_name": "first"}}
    session.add("TOOL_STARTING", call, span_id="call")
    if ended:
      session.add("AGENT_COMPLETED")
    else:
      session.add("AGENT_STARTING")
    session.add("TOOL_COMPLETED", {"tool": "transfer_to_agent"})
    session.add("AGENT_STARTING", agent="second")
    session.add("AGENT_COMPLETED", agent="second")
    assert collect_session_facts(session.rows).completed

  @pytest.mark.parametrize(
      "named",
      [{"args": {"agent_name": "specialist"}}, {"to_agent": "specialist"}],
  )
  def test_the_end_of_a_transfer_call_can_name_the_agent(self, named):
    session = _Session().add("AGENT_STARTING")
    session.add("TOOL_COMPLETED", {"tool": "transfer_to_agent", **named})
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED", agent="specialist")
    assert collect_session_facts(session.rows).completed

  def test_a_transfer_logged_twice_at_one_time_keeps_its_name(self):
    session = _Session().add("AGENT_STARTING")
    session.add("AGENT_TRANSFER", {"to_agent": "specialist"})
    session.add("TOOL_COMPLETED", {"tool": "transfer_to_agent"})
    _tie(session, 1, 3)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("tied", [2, 3])
  def test_a_transfer_call_tied_with_the_start_of_its_sender(self, tied):
    session = _Session().add("AGENT_STARTING")
    call = {"tool": "transfer_to_agent", "args": {"agent_name": "specialist"}}
    session.add("TOOL_STARTING", call, span_id="call")
    session.add("TOOL_COMPLETED", {"tool": "transfer_to_agent"}, span_id="call")
    _tie(session, 0, tied)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  def test_a_transfer_names_the_agent_that_takes_over(self):
    session = _Session().add("AGENT_STARTING", agent="root")
    session.add("AGENT_TRANSFER", {"to_agent": "specialist"}, agent="root")
    session.add("AGENT_STARTING", agent="specialist")
    _tie(session, 0, 3)
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  @pytest.mark.parametrize("event_type", ["TOOL_ERROR", "TOOL_COMPLETED"])
  def test_a_failed_transfer_does_not_hand_the_run_over(self, event_type):
    session = _Session().add("AGENT_STARTING")
    args = {"agent_name": "nobody"}
    session.tool("transfer_to_agent", args, "no such agent", error=True)
    session.rows[-1]["event_type"] = event_type
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed
    session.add("AGENT_COMPLETED")
    assert collect_session_facts(session.rows).completed

  def test_a_call_limit_counts_only_for_its_own_attempt(self):
    session = _Session().start().call_limit(10)
    session.add("INVOCATION_STARTING")
    resumed = copy.deepcopy(session)
    session.add("LLM_ERROR", status="ERROR", error_message="400 bad")
    (label,) = label_failed_session_rules(session.rows)
    assert (label.rule_id, label.span_id) == ("TB-ABORT", session.last_span())
    (label,) = label_failed_session_rules(resumed.call_limit(30).rows)
    assert label.rule_id == "TW-CALL-CAP" and "30-call" in label.evidence

  def test_an_earlier_error_is_not_the_abort_of_a_resumed_run(self):
    # Only rows logged at the same time as a start move behind it.
    session = _Session().add("LLM_ERROR", status="ERROR", error_message="429")
    session.add("INVOCATION_STARTING")
    assert collect_session_facts(session.rows).abort_row is None

  def test_an_agent_start_sorted_before_its_invocation_is_the_parent(self):
    session = _Session().add("AGENT_STARTING").add("INVOCATION_STARTING")
    for row in session.rows:
      row["timestamp"] = _T0
    session.add("AGENT_STARTING", agent="helper")
    session.add("AGENT_COMPLETED", agent="helper")
    assert not collect_session_facts(session.rows).completed

  def test_without_invocation_rows_an_agent_completion_counts(self):
    session = _Session().start().answer("1")
    session.rows = [
        r for r in session.rows if not r["event_type"].startswith("INVOC")
    ]
    assert collect_session_facts(session.rows).completed

  def test_failed_terminal_agent_completion_aborts(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    session.add(
        "AGENT_COMPLETED",
        status="error",
        error_message="Timed out waiting for the agent",
        span_id="timeout",
    )
    facts = collect_session_facts(session.rows)
    assert not facts.completed
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "timeout"

  def test_failed_invocation_completion_does_not_complete(self):
    session = _Session().start()
    session.add(
        "INVOCATION_COMPLETED",
        error_message="Timed out waiting for the invocation",
        span_id="timeout",
    )
    facts = collect_session_facts(session.rows)
    assert not facts.completed
    label = _by_rule(_rules(session))["TB-ABORT"]
    assert label.span_id == "timeout"
    assert label.evidence == (
        "INVOCATION_COMPLETED logged an error that stopped the run after 0"
        " tool call(s): Timed out waiting for the invocation; the run did"
        " not complete"
    )

  def test_the_answer_of_an_earlier_invocation_is_not_the_runs(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().answer("The mean was 812.45 mm.")
    session.invocation_id = "inv-2"
    session.start()
    session.add("LLM_ERROR", status="ERROR", error_message="429")
    session.add("INVOCATION_ERROR", status="ERROR", error_message="429")
    facts = collect_session_facts(session.rows)
    assert facts.final_response is None
    labels = _rules(session, reference_answer="812.45")
    assert _ids(labels) == ["TB-ABORT"]

  def test_untimed_rows_pick_the_last_invocation(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().add("AGENT_ERROR", status="ERROR", error_message="429")
    session.invocation_id = "inv-2"
    session.start().answer("1")
    for row in session.rows:
      row["timestamp"] = None
    assert collect_session_facts(session.rows).invocation_id == "inv-2"

  def test_a_follow_up_turn_without_tools(self):
    # The last turn only restates a value computed in an earlier turn.
    session = _Session()
    session.invocation_id = "inv-1"
    session.start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.answer("812.45")
    session.invocation_id = "inv-2"
    session.start().answer("About 800 mm.")
    labels = _rules(session, reference_answer="812.45")
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

  def test_a_gap_label_anchors_on_the_runs_last_row(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().tool("preview", {"path": "a"}, "x").answer("1")
    session.invocation_id = "inv-2"
    session.start().llm("None").add("AGENT_COMPLETED")
    run_last = session.last_span()
    session.invocation_id = None
    session.add("STATE_DELTA")  # e.g. a writer's session-end row
    label = _by_rule(_rules(session))["FIN-NO-ANSWER"]
    assert (label.span_id, label.target_kind) == (run_last, "gap_after_span")

  def test_an_invocation_error_means_the_run_did_not_complete(self):
    session = _Session().start().answer("1")
    session.add("INVOCATION_ERROR", status="ERROR", error_message="boom")
    assert not collect_session_facts(session.rows).completed

  def test_unrecovered_looks_at_the_last_call_of_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start()
    session.tool("run_code", {"code": "x"}, "backend down", error=True)
    session.answer("unknown")
    session.invocation_id = "inv-2"
    session.start().answer("1")
    assert "TB-UNRECOVERED" not in _by_rule(_rules(session))

  def test_call_limit_is_not_an_abort(self):
    session = _Session().start().tool("preview", {"path": "a.csv"}, "x")
    assert _ids(_rules(session.call_limit())) == ["TW-CALL-CAP"]

  def test_call_limit_after_a_tool_error_is_turn_waste(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x")
    session.tool("run_code", {"code": "x"}, "sandbox busy", error=True)
    labels = _rules(session.call_limit())
    assert _ids(labels) == ["TW-CALL-CAP"]
    assert primary_label(labels).span_id == _steps(session)[1].span_id

  def test_no_tools_needs_a_profile_with_tools(self):
    session = _Session().start().answer("42")
    label = _by_rule(_rules(session))["TB-NO-TOOLS"]
    assert (label.span_id, label.target_kind) == (
        session.last_span(),
        "gap_after_span",
    )
    assert _rules(session, profile=ToolProfile()) == ()

  def test_unrecovered_final_tool_error(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "backend unavailable", error=True)
    session.answer("unknown")
    label = _by_rule(_rules(session))["TB-UNRECOVERED"]
    assert (label.span_id, label.target_kind) == (
        _steps(session)[0].span_id,
        "span",
    )
    assert "backend unavailable" in label.evidence

  @pytest.mark.parametrize("missing", [float("nan"), "NaT"])
  def test_unrecovered_tool_completion_with_an_error_message(self, missing):
    session = _Session().start()
    session.tool("run_code", {"code": "first"}, "usable result")
    session.rows[-1]["error_message"] = missing
    session.tool("run_code", {"code": "x"}, "partial result")
    session.rows[-1]["error_message"] = "backend unavailable"
    session.answer("unknown")
    assert [step.status for step in _steps(session)] == ["OK", "ERROR"]
    label = _by_rule(_rules(session))["TB-UNRECOVERED"]
    assert "backend unavailable" in label.evidence

  def test_unrecovered_error_status_without_message_shows_result(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "partial result")
    session.rows[-1]["status"] = "ERROR"
    session.answer("unknown")
    label = _by_rule(_rules(session))["TB-UNRECOVERED"]
    assert "partial result" in label.evidence

  @pytest.mark.parametrize("missing", [float("nan"), "NaT"])
  def test_missing_error_message_is_not_evidence(self, missing):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, missing, error=True)
    session.answer("unknown")
    label = _by_rule(_rules(session))["TB-UNRECOVERED"]
    assert str(missing).lower() not in label.evidence.lower()

  def test_unrecovered_final_call_without_an_end_row(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, None, done=False)
    session.answer("unknown")
    label = _by_rule(_rules(session))["TB-UNRECOVERED"]
    assert "no TOOL_COMPLETED was logged" in label.evidence

  def test_tool_error_pattern_counts_as_tool_failure(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "ERROR: timed out after 120s")
    session.answer("unknown")
    assert "TB-UNRECOVERED" in _by_rule(_rules(session))

  def test_a_failed_call_is_not_a_tool_failure(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 1\nKeyError")
    session.answer("unknown")
    assert "TB-UNRECOVERED" not in _by_rule(_rules(session))


class TestFinalization:

  def test_seen_not_reported(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.tool("run_code", {"code": "y"}, "exit code 0\nmean = 790.1")
    session.answer("790.1")
    labels = _rules(session, reference_answer=812.45)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]
    label = labels[0]
    assert label.failure_category == "finalization"
    assert (label.span_id, label.target_kind) == (
        _steps(session)[0].span_id,
        "gap_after_span",
    )
    assert "step 1" in label.evidence and "'790.1'" in label.evidence

  def test_seen_when_the_end_row_sorts_first(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.end_first().answer("790.1")
    labels = _rules(session, reference_answer=812.45)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

  @pytest.mark.parametrize(
      "answer, reference, printed",
      [
          ("The mean is 812.45 mm at 3 stations", 812.45, "mean = 812.45"),
          ("812.45 mm (2024 data)", 812.45, "mean = 812.45"),
          ("Mean: 812.45, from 12 files", 812.45, "mean = 812.45"),
          ("**812.45mm** at 3 stations", 812.45, "mean = 812.45"),
          ("8.1245e2 mm at 3 stations", 812.45, "mean = 812.45"),
          ("There are 1,234 rows in 3 files", 1234, "rows: 1234"),
          ("2002 was the wettest, with 900 mm", 2002, "year: 2002"),
          ("Boston is the city, population 650000", "Boston", "city: Boston"),
          ("BOSTON leads, with 3 stations", "Boston", "city: Boston"),
          ("A is right, B is not", "A", "answer: A"),
          ("The country is UK, population 67M", "uk", "country: UK"),
          (
              "Boston and Chicago, of 9",
              ["Chicago", "Boston"],
              "['Boston', 'Chicago']",
          ),
      ],
  )
  def test_seen_skips_an_answer_that_holds_the_value(
      self, answer, reference, printed
  ):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, f"exit code 0\n{printed}")
    session.answer(answer)
    assert _rules(session, reference_answer=reference) == ()

  @pytest.mark.parametrize(
      "answer, reference, printed",
      [
          ("The mean is 790.1 mm at 3 stations", 812.45, "mean = 812.45"),
          ("The mean is 1812.45 mm at 3 stations", 812.45, "mean = 812.45"),
          ("About 812 mm at 3 stations", 812.45, "mean = 812.45"),
          ("790.1, see plot_812.45.png", 812.45, "mean = 812.45"),
          ("2001 was the wettest, with 900 mm", 2002, "year: 2002"),
          ("Chicago is the city, population 2.7M", "Boston", "city: Boston"),
          ("It is in the Bostonian area, I think", "Boston", "city: Boston"),
          ("B, because a larger sample was used", "A", "answer: A"),
          ("B, because a larger sample was used", '"  A  "', "answer: A"),
          ("B, because a larger sample was used", "(A)", "answer: (A)"),
          (
              "Boston and Denver, of 9",
              ["Chicago", "Boston"],
              "['Boston', 'Chicago']",
          ),
      ],
  )
  def test_seen_keeps_an_answer_without_the_value(
      self, answer, reference, printed
  ):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, f"exit code 0\n{printed}")
    session.answer(answer)
    labels = _rules(session, reference_answer=reference)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

  @pytest.mark.parametrize(
      "result, fields",
      [
          # The ADK plugin logs a failed tool without a result.
          (None, {"event_type": "TOOL_ERROR", "error_message": "HTTP 404"}),
          # The bundled tracing writer also keeps the failed response.
          ({"error": "HTTP 404"}, {"error_message": "HTTP 404"}),
          ("HTTP 404", {"status": "ERROR"}),
          ("ERROR: HTTP 404", {}),  # tool_error_pattern
          ("ERROR: HTTP 404", {"error_message": "tool execution failed"}),
      ],
  )
  def test_seen_ignores_the_diagnostic_of_a_failed_tool(self, result, fields):
    session = _Session().start().tool("run_code", {"code": "x"}, result)
    session.rows[-1].update(fields)
    session.tool("run_code", {"code": "y"}, "no rows")
    session.answer("unknown")
    profile = dataclasses.replace(_PROFILE, output_filter=None)
    assert _rules(session, reference_answer=404, profile=profile) == ()

  @pytest.mark.parametrize(
      "message, result, reference",
      [
          ("HTTP 2002 connection reset", "code: 2002", 2002),
          ("Boston lookup timed out", "target: Boston", "Boston"),
      ],
  )
  def test_seen_ignores_a_value_that_the_error_message_has(
      self, message, result, reference
  ):
    session = _Session().start().tool("run_code", {"code": "x"}, result)
    session.rows[-1].update(event_type="TOOL_ERROR", error_message=message)
    session.tool("run_code", {"code": "y"}, "no rows").answer("unknown")
    profile = dataclasses.replace(_PROFILE, output_filter=None)
    labels = _rules(session, reference_answer=reference, profile=profile)
    assert labels == ()

  @pytest.mark.parametrize(
      "answer, reference, holds",
      [
          ("It is + here", "+", True),
          ("It is here", "+", False),
          ("", "!", False),
      ],
  )
  def test_an_answer_holds_a_reference_without_words(
      self, answer, reference, holds
  ):
    assert _answer_holds(answer, _parse_reference(reference)) is holds

  def test_seen_reads_what_a_failed_tool_printed(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.rows[-1]["error_message"] = "sandbox lost after 120 s"
    session.tool("run_code", {"code": "y"}, "exit code 0\nno rows")
    session.answer("unknown")
    labels = _rules(session, reference_answer=812.45)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

  def test_seen_reads_what_failed_code_printed(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 1\n812.45\nKeyError")
    session.answer("unknown")
    labels = _rules(session, reference_answer=812.45)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

  def test_a_tool_error_without_a_result_has_none(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "HTTP 404", error=True)
    (step,) = _steps(session)
    assert (step.result, step.error_message) == ("", "HTTP 404")

  def test_seen_needs_a_reference_answer(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.answer("790.1")
    assert "FIN-SEEN-NOT-REPORTED" not in _by_rule(_rules(session))

  def test_seen_ignores_a_short_number(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nrows: 12")
    session.answer("13")
    assert _rules(session, reference_answer=12) == ()

  def test_seen_reads_the_filtered_output(self):
    # The output filter drops the first line, so the header does not count.
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "812.45\nnothing printed")
    session.answer("790.1")
    assert _rules(session, reference_answer="812.45") == ()

  def test_in_answer_anchors_after_the_last_call(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\ndone")
    session.answer("The mean is 812.45 mm")
    label = _by_rule(_rules(session, reference_answer="812.45"))[
        "FIN-IN-ANSWER"
    ]
    assert "inside prose" in label.evidence
    assert (label.span_id, label.target_kind) == (
        _steps(session)[-1].span_id,
        "gap_after_span",
    )

  def test_no_answer_after_a_final_tool_call(self):
    # The run completed, but its last model turn was a tool call.
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.llm("call: run_code")
    session.add("AGENT_COMPLETED")
    labels = _rules(session)
    assert _ids(labels) == ["FIN-NO-ANSWER"]
    assert (labels[0].span_id, labels[0].target_kind) == (
        _steps(session)[-1].span_id,
        "gap_after_span",
    )

  def test_no_answer_after_an_empty_model_turn(self):
    # The plugin logs a turn with no content parts as "None".
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.llm("None")
    session.add("AGENT_COMPLETED")
    assert _ids(_rules(session)) == ["FIN-NO-ANSWER"]


class TestReferenceMatching:

  @pytest.mark.parametrize(
      "answer, reference, how",
      [
          ("812.45", "812.45", "2-decimal precision"),
          ("812.449", "812.45", "2-decimal precision"),
          ("812.6", "812.45", None),
          ("The mean is 812.45 mm", "812.45", "inside prose"),
          ("812.45 mm at 3 stations", "812.45", None),
          ("['B', 'A']", ["A", "B"], "not in the expected format"),
          ("The stations are ['B', 'A']", ["A", "B"], "embedded in prose"),
          ("['A']", ["A", "B"], None),
          ("['A', 'B', 'C']", ["A", "B"], None),
          ("boston.", "Boston", "only in case"),
          ("City:\nBoston", "Boston", "one line"),
          ("The city is Boston", "Boston", "ends with"),
          ("Bostonian", "Boston", None),
          ("True", True, "only in case"),
          # Large integers are compared exactly, not as floats.
          ("12345678901234567", 12345678901234567, "0-decimal precision"),
          ("12345678901234568", 12345678901234567, None),
          ("12345678901234568", "12345678901234567", None),
          # A comma is a thousands separator, never a join.
          ("1,234", 1234, "0-decimal precision"),
          ("3,5", 35, None),
          ("Total: 1,234,567 rows", 1234567, "inside prose"),
          # A short value counts only where a line reports it.
          ("812.6, computed over 3 files", 3, None),
          ("The answer is 3.", 3, "inside prose"),
          ("Answer: 3", 3, "inside prose"),
          ("The answer is 3 days.", 3, "inside prose"),
          ("**Answer:** 42", 42, "inside prose"),
          ("The mean rainfall is 4.5 mm", 4.5, "inside prose"),
          ("I checked 3 tables.\n\n**Answer:** 42", 42, "inside prose"),
          ("Based on 3 tables, the answer is **42**.", 42, "inside prose"),
          ("Across 12 samples, the mean is 4.6 ms.", "4.6", "inside prose"),
          ("Of 120 users surveyed, retention was 42%.", "42%", "inside prose"),
          ("In Q3 2023 the store had 15 orders.", 15, "inside prose"),
          ("812.6, based on 3 files", 3, None),
          # Other references
          ('{"a": 1.5}', {"a": 1.5}, "only in case"),
          ("3,5", 5, None),  # a decimal comma
          ("[1.0]", "[1.00000000000000001]", None),
      ],
  )
  def test_answer_contains_reference(self, answer, reference, how):
    found = _answer_contains_reference(answer, _parse_reference(reference))
    if how is None:
      assert found is None
    else:
      assert how in found

  @pytest.mark.parametrize(
      "text, reference, seen",
      [
          ("mean = 812.45", 812.45, True),
          ("mean = 812.46", 812.45, False),
          ("rows: 12", 12, False),  # too few significant digits
          ("2001 5\n2002 7\n2003 9", 2002, False),  # a year as a row label
          ("2001 5\nanswer: 2002", 2002, True),
          ("[2, 1]", [1, 2], True),
          ("[1, 2, 3]", [1, 2], False),
          ("city: Boston", "Boston", True),
          ("Bostonian", "Boston", False),
          ("yes", "yes", False),  # too common to count
          ("id = 12345678901234568", 12345678901234567, False),
          ("total = 1,234,567", 1234567, True),
          # In a CSV row, commas separate fields.
          ("station,812,450", 812450, False),
          ("station,812,450", 450, True),
          ("812,450,2001", 812, True),
          ("[812,450]", 450, True),
          ("[812,450]", 812450, False),
      ],
  )
  def test_reference_seen_in(self, text, reference, seen):
    assert _reference_seen_in(text, _parse_reference(reference)) is seen

  def test_dense_series_needs_a_reported_line(self):
    series = " ".join(f"{100 + i * 0.5:.1f}" for i in range(30))
    reference = _parse_reference(105.5)
    assert "105.5" in series
    assert not _reference_seen_in(series, reference)
    assert _reference_seen_in(series + "\nresult = 105.5", reference)

  @pytest.mark.parametrize(
      "line, reports",
      [
          ("2002", True),
          ("x: 2002", True),
          ("x:2002", False),
          ("x :2002", True),
          ("the year is 2002.", True),
          ("this 2002", False),
          ("2002 7", False),
      ],
  )
  def test_reports_value(self, line, reports):
    assert _reports_value(line, _parse_reference(2002)) is reports

  @pytest.mark.parametrize(
      "answer, reference, how",
      [
          ("812.6, computed over 3 files", 3, None),
          ("812.6, computed across 3 files", 3, None),
          ("812.6, computed from 3 files", 3, None),
          ("812.6, computed using 3 files", 3, None),
          ("812.6, computed among 3 files", 3, None),
          ("812.6, computed over the 3 files", 3, None),
          ("812.6 from the 3 files", 3, None),
          ("812.6, averaged over a 3 day window", 3, None),
          ("812.6, based on all the 3 files", 3, None),
          ("the total is 812.6 computed over **3** files", 3, None),
          ("812.6, computed over **the 3 files**", 3, None),
          ("812.6, computed over the **3 files**", 3, None),
          ("812.6 (n=3)", 3, None),
          ("812.6 (sample size n=3)", 3, None),
          ("812.6 (N = **3** stations)", 3, None),
          ("The answer is 3", 3, "inside prose"),
          ("n = 3", 3, "inside prose"),
          ("(n = 3)", 3, "inside prose"),
          ("There were 12 runs (mean = 3)", 3, "inside prose"),
          ("Three clusters fit best (n = 3)", 3, "inside prose"),
          ("The score peaks at 0.71, so n = 3", 3, "inside prose"),
          ("From the files, the answer is **3** days", 3, "inside prose"),
          ("Of the 12 files, 3 are empty", 3, "inside prose"),
          ("812.6, computed over the 312 files", 312, "inside prose"),
          ("812.6, computed over 3.", 3, "inside prose"),
          ("812.6, computed over 312 files", 312, "inside prose"),
          ("812.6, computed over 3.5 files", 3.5, "inside prose"),
      ],
  )
  def test_count_in_prose(self, answer, reference, how):
    found = _answer_contains_reference(answer, _parse_reference(reference))
    assert found is None if how is None else how in found

  @pytest.mark.parametrize(
      "answer",
      [
          "812.6, computed from " + "*" * 100_000 + " 3 files",
          "812.6, from " + "*" * 100_000 + "x 3 files",
          "812.6 from the " + "* " * 50_000 + "3 files",
          "812.6 (n = " + "*" * 100_000 + "3)",
          "812.6 from 3" + "*" * 100_000 + "files",
          "812.6 from " + " " * 100_000 + "x 3 files",
      ],
      ids=["stars", "stars-x", "spaced", "n", "after", "spaces"],
  )
  def test_a_long_run_of_emphasis_is_read_quickly(self, answer):
    # With two open-ended runs of ``*`` in a row, one search took a minute.
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n812.6")
    session.answer(answer)
    started = time.perf_counter()
    _rules(session, reference_answer=3)
    assert time.perf_counter() - started < 5

  def test_a_huge_reference_does_not_raise(self):
    reference = _parse_reference("1e1000000")
    assert _answer_contains_reference("the total is 1e1000000 units", reference)

  @pytest.mark.parametrize(
      "reference", ["1e-999999999", "1e-9999999999999999999"]
  )
  def test_an_extreme_exponent_does_not_raise(self, reference):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n5")
    session.answer("0.5")
    assert _rules(session, reference_answer=reference) == ()

  def test_reports_value_is_fast_on_long_lines(self):
    line = "x" * 100_000 + ":" * 20_000
    started = time.perf_counter()
    assert not _reports_value(line, _parse_reference(2002))
    assert time.perf_counter() - started < 1.5


class TestTurnWaste:

  def test_call_cap_anchors_to_the_first_wasted_call(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x")
    for i in range(3):
      session.tool("run_code", {"code": f"load({i})"}, "exit code 1\nKeyError")
    labels = _rules(session.call_limit())
    assert _ids(labels) == ["TW-CALL-CAP"]
    label = primary_label(labels)
    assert (label.span_id, label.target_kind) == (
        _steps(session)[1].span_id,
        "span",
    )
    assert label.confidence == 0.85
    assert "30-call limit" in label.evidence
    assert "3 of 4 calls were wasted (3 failed" in label.evidence

  def test_call_cap_with_little_waste_is_less_confident(self):
    session = _Session().start()
    for path in ("a.csv", "b.csv", "c.csv", "d.csv"):
      session.tool("preview", {"path": path}, "x")
    session.tool("run_code", {"code": "x"}, "exit code 1\nKeyError")
    label = _by_rule(_rules(session.call_limit()))["TW-CALL-CAP"]
    assert label.confidence == 0.65  # 1 of 5 calls wasted

  def test_call_cap_without_waste_marks_the_gap(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x")
    label = _by_rule(_rules(session.call_limit(5)))["TW-CALL-CAP"]
    assert (label.span_id, label.target_kind) == (
        _steps(session)[-1].span_id,
        "gap_after_span",
    )
    assert label.confidence == 0.65
    assert "5-call limit" in label.evidence

  def test_waste_counts_only_repeats_within_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start()
    for i in range(6):
      session.tool("run_code", {"code": f"q{i}", "purpose": f"step {i}"}, "1")
    session.answer("1")
    session.invocation_id = "inv-2"
    session.start()
    for i in range(6):
      session.tool("run_code", {"code": f"q{i}", "purpose": f"step {i}"}, "1")
    session.answer("1")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert (facts.repeats, facts.near_duplicates, facts.waste_ratio) == (
        (),
        (),
        0.0,
    )
    assert "TW-THRASH" not in _by_rule(_rules(session))

  def test_waste_ratio_reads_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start()
    for i in range(10):
      session.tool("preview", {"path": f"{i}"}, "x")
    session.answer("1")
    session.invocation_id = "inv-2"
    session.start()
    for i in range(6):
      session.tool("run_code", {"code": f"t{i}"}, "exit code 1\nKeyError")
    session.answer("2")
    assert (
        collect_session_facts(session.rows, profile=_PROFILE).waste_ratio == 1
    )

  def test_a_run_resumed_after_the_call_limit_that_completes(self):
    session = _Session().start().tool("preview", {"path": "a"}, "x")
    session.call_limit()
    session.add("INVOCATION_STARTING").answer("40 mm")
    facts = collect_session_facts(session.rows, profile=_PROFILE)
    assert (facts.completed, facts.call_limit_hit) == (True, False)
    assert "TW-CALL-CAP" not in _by_rule(_rules(session))

  def test_call_cap_message_comes_from_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().call_limit(5)
    session.invocation_id = "inv-2"
    session.start().tool("preview", {"path": "a.csv"}, "x").call_limit(30)
    label = _by_rule(_rules(session))["TW-CALL-CAP"]
    assert "30-call limit" in label.evidence

  def test_call_cap_reads_only_the_run(self):
    session = _Session()
    session.invocation_id = "inv-1"
    session.start()
    for _ in range(4):
      session.tool("preview", {"path": "a.csv"}, "x")
    session.answer("1")
    session.invocation_id = "inv-2"
    session.start().tool("run_code", {"code": "x"}, "exit code 0\n1")
    label = _by_rule(_rules(session.call_limit()))["TW-CALL-CAP"]
    assert (label.span_id, label.target_kind) == (
        _steps(session)[-1].span_id,
        "gap_after_span",
    )
    assert label.confidence == 0.65
    assert "after 1 tool calls" in label.evidence
    assert "0 of 1 calls were wasted" in label.evidence

  @pytest.mark.parametrize(
      "failed, succeeded, fires",
      [
          (5, 3, False),  # 5 wasted: fewer than 6
          (6, 9, True),  # 6 of 15: exactly 40%
          (6, 10, False),  # 6 of 16: under 40%
      ],
  )
  def test_thrash_thresholds(self, failed, succeeded, fires):
    session = _Session().start()
    for i in range(failed):
      session.tool("run_code", {"code": f"try({i})"}, "exit code 1\nKeyError")
    for i in range(succeeded):
      session.tool("run_code", {"code": f"ok({i})"}, f"exit code 0\n{i}")
    session.answer("3")
    labels = _rules(session)
    assert _ids(labels) == (["TW-THRASH"] if fires else [])
    if fires:
      assert labels[0].span_id == _steps(session)[0].span_id
      assert not labels[0].primary
      assert primary_label(labels) is None

  @pytest.mark.parametrize("same_file", [False, True])
  def test_one_purpose_is_thrash_only_on_one_file(self, same_file):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n1")
    for n in range(9):
      args = {"path": "a.csv" if same_file else f"{n}.csv", "rows": n}
      args["purpose"] = "preview the data file"
      session.tool("preview", args, "x")
    labels = _rules(session.answer("1"))
    assert _ids(labels) == (["TW-THRASH"] if same_file else [])


class TestIncompleteEvidence:

  def test_preview_only_reads_the_whole_session(self):
    # A follow-up turn may only reformat an answer computed earlier.
    session = _Session()
    session.invocation_id = "inv-1"
    session.start().tool("run_code", {"code": "x"}, "exit code 0\n1")
    session.answer("1")
    session.invocation_id = "inv-2"
    session.start().answer("1.0")
    assert _rules(session) == ()

  def test_preview_only(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x,y\n1,2")
    session.answer("2")
    labels = _rules(session)
    assert _ids(labels) == ["IE-PREVIEW-ONLY"]
    assert labels[0].failure_category == "incomplete evidence"
    assert (labels[0].span_id, labels[0].target_kind) == (
        _steps(session)[0].span_id,
        "gap_after_span",
    )

  @pytest.mark.parametrize(
      "content", [None, {"args": {}}, {"tool": "[REDACTED]", "args": {}}]
  )
  def test_preview_only_needs_the_name_of_every_tool(self, content):
    # The call may have been the computation.
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x,y\n1,2")
    session.tool("run_code", {"code": "x"}, "exit code 0\n2")
    for row in session.rows[-2:]:
      row["content"] = content and json.dumps(content)
    assert _rules(session.answer("2")) == ()

  def test_preview_only_needs_compute_tools(self):
    session = _Session().start()
    session.tool("preview", {"path": "a.csv"}, "x,y\n1,2")
    session.answer("2")
    assert _rules(session, profile=ToolProfile(preview_tools={"preview"})) == ()

  @pytest.mark.parametrize("pasted, fires", [(2, False), (3, True), (5, True)])
  def test_pasted_preview_needs_three_lines(self, pasted, fires):
    session = _pasted_session(pasted)
    labels = _by_rule(_rules(session))
    assert ("IE-PASTED-PREVIEW" in labels) is fires
    if fires:
      label = labels["IE-PASTED-PREVIEW"]
      assert label.span_id == _steps(session)[1].span_id
      assert f"{pasted} lines pasted" in label.evidence
      assert "rain.csv" in label.evidence

  @pytest.mark.parametrize(
      "after",
      [
          # A later call that failed, or that never logged an end row, is
          # not the computation the answer came from.
          lambda s: s.tool("run_code", {"code": "y"}, "exit code 1\nKeyError"),
          lambda s: s.tool("run_code", {"code": "y"}, None, done=False),
      ],
  )
  def test_pasted_preview_targets_the_last_completed_computation(self, after):
    session = _pasted_session(3, after=after)
    label = _by_rule(_rules(session))["IE-PASTED-PREVIEW"]
    assert label.span_id == _steps(session)[1].span_id

  def test_reading_the_file_is_not_pasting(self):
    preview = "\n".join(f"station_{i},{100 + i}.5" for i in range(5))
    code = "df = read('/data/rain.csv')\n" + preview
    session = _Session().start()
    session.tool("preview", {"path": "/data/rain.csv"}, preview)
    session.tool("run_code", {"code": code}, "exit code 0\n102.5")
    session.answer("102.5")
    assert "IE-PASTED-PREVIEW" not in _by_rule(_rules(session))


class TestChecksAndPrecedence:

  def test_builtin_order_then_checks(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\n812.45")
    session.call_limit()

    def wrong_file(facts):
      return facts.label(
          "wrong source",
          "BENCH-WRONG-FILE",
          "read b.csv, the task needs a.csv",
          0.7,
          step=facts.steps[0],
      )

    labels = _rules(session, reference_answer=812.45, checks=[wrong_file])
    assert _ids(labels) == [
        "FIN-SEEN-NOT-REPORTED",
        "TW-CALL-CAP",
        "BENCH-WRONG-FILE",
    ]
    assert primary_label(labels).rule_id == "FIN-SEEN-NOT-REPORTED"
    assert labels[-1].span_id == _steps(session)[0].span_id

  def test_checks_may_return_none_or_several_labels(self):
    session = _Session().start().tool("preview", {"path": "a"}, "x").answer("1")

    def two(facts):
      return [
          facts.label("wrong source", "A", "a", 0.5),
          facts.label("task/planning", "B", "b", 0.5),
      ]

    labels = _rules(session, checks=[lambda facts: None, two])
    assert _ids(labels)[-2:] == ["A", "B"]
    assert labels[-1].target_kind == "gap_after_span"
    assert labels[-1].span_id == session.last_span()

  def test_check_label_on_a_row_of_the_session(self):
    session = _Session().start().answer("1")
    labels = _rules(session, checks=[lambda facts: _label()])
    assert labels[-1] == _label()

  def test_check_label_without_a_trace_id(self):
    session = _Session().start().answer("1")
    label = _label(trace_id=None)
    assert _rules(session, checks=[lambda facts: label])[-1] == label

  @pytest.mark.parametrize(
      "overrides, match",
      [
          (dict(session_id="sess-2"), "for session 'sess-2'"),
          (dict(span_id="span-999"), "no row of session"),
          (dict(trace_id="trace-2"), "no row of session"),
      ],
  )
  def test_check_label_must_anchor_in_the_session(self, overrides, match):
    session = _Session().start().answer("1")
    with pytest.raises(ValueError, match=match):
      _rules(session, checks=[lambda facts: _label(**overrides)])

  def test_check_returning_another_type_fails(self):
    session = _Session().start().answer("1")
    with pytest.raises(TypeError, match="RuleFailureLabel"):
      _rules(session, checks=[lambda facts: ["wrong source"]])

  def test_anchor_without_span_id_fails_closed(self):
    session = _Session().start().answer("1")
    session.rows[-1]["span_id"] = None
    with pytest.raises(ValueError, match="synthetic"):
      _rules(session)

  def test_a_spanless_anchor_drops_only_its_own_label(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    for i in range(6):
      session.tool("run_code", {"code": f"{i}"}, "exit code 1\nKeyError")
    session.tool("run_code", {"code": "y"}, "backend down", error=True)
    session.answer("790.1")
    assert _ids(_rules(session, reference_answer=812.45)) == [
        "TB-UNRECOVERED",
        "FIN-SEEN-NOT-REPORTED",
        "TW-THRASH",
    ]
    last = _steps(session)[-1]
    session.rows[last.row]["span_id"] = None
    session.rows[last.end_row]["span_id"] = None
    assert _ids(_rules(session, reference_answer=812.45)) == [
        "FIN-SEEN-NOT-REPORTED",
        "TW-THRASH",
    ]

  def test_a_spanless_abort_drops_only_its_own_label(self):
    session = _Session().start()
    session.tool("run_code", {"code": "x"}, "exit code 0\nmean = 812.45")
    session.add("LLM_ERROR", status="ERROR", error_message="429")
    session.rows[-1]["span_id"] = None
    labels = _rules(session, reference_answer=812.45)
    assert _ids(labels) == ["FIN-SEEN-NOT-REPORTED"]

    def gap(facts):
      return facts.label("wrong source", "GAP", "x", 0.5)

    # With no label left, the first error is raised.
    with pytest.raises(ValueError, match="LLM_ERROR row .* synthetic"):
      _rules(session, checks=[gap])

  def test_a_spanless_check_drops_only_its_own_labels(self):
    session = _Session().start().tool("preview", {"path": "a"}, "x")
    session.answer("1").rows[-1]["span_id"] = None

    def gap(facts):  # the last row has no span_id
      yield facts.label("wrong source", "GAP", "x", 0.5)

    def step(facts):
      return facts.label("wrong source", "STEP", "x", 0.5, step=facts.steps[0])

    labels = _rules(session, checks=[gap, step])
    assert _ids(labels) == ["IE-PREVIEW-ONLY", "STEP"]
    with pytest.raises(ValueError, match="synthetic"):
      _rules(session, profile=ToolProfile(), checks=[gap])

  def test_an_error_in_a_check_is_not_taken_for_a_missing_anchor(self):
    session = _Session().start().tool("preview", {"path": "a"}, "x").answer("1")

    def check(facts):
      raise ValueError("bad manifest")

    with pytest.raises(ValueError, match="bad manifest"):
      _rules(session, checks=[check])
