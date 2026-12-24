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

"""Exercise the published query recipes on a small, offline event table."""

import contextlib
import json
from pathlib import Path
import sqlite3

import pytest

from bigquery_agent_analytics.event_semantics import ERROR_SQL_PREDICATE

_QUERIES = Path(__file__).resolve().parents[1] / "skills/bqaa-query/queries"


def _safe_int(value):
  try:
    return int(value)
  except (TypeError, ValueError):
    return None


@pytest.fixture
def events():
  with contextlib.closing(sqlite3.connect(":memory:")) as db:
    db.execute(
        """
        CREATE TABLE agent_events (
          timestamp, event_type, agent, status, error_message, trace_id,
          span_id, session_id, user_id, attributes, content
        )
    """
    )
    db.create_function("ENDS_WITH", 2, str.endswith)
    db.create_function("SAFE_INT64", 1, _safe_int)

    def add(
        kind,
        *,
        at=10,
        user="u",
        session="s",
        trace="t",
        span="a",
        status="OK",
        error=None,
        attributes=None,
        content=None,
    ):
      db.execute(
          "INSERT INTO agent_events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
          (
              at,
              kind,
              "agent",
              status,
              error,
              trace,
              span,
              session,
              user,
              json.dumps(attributes or {}),
              json.dumps(content or {}),
          ),
      )

    def run(name, **params):
      # Adapt only the GoogleSQL primitives used by these scalar fixtures.
      sql = (_QUERIES / f"{name}.sql").read_text(encoding="utf-8")
      sql = (
          sql.replace("`my-project.analytics.agent_events`", "agent_events")
          .replace("JSON_VALUE(", "json_extract(")
          .replace("SAFE_CAST(", "SAFE_INT64(")
          .replace(" AS INT64)", ")")
          .replace("IS NOT DISTINCT FROM", "IS")
      )
      return db.execute(
          sql, {"start_time": 10, "end_time": 20, **params}
      ).fetchall()

    yield add, run


@pytest.mark.parametrize(
    "path", sorted(_QUERIES.glob("*.sql")), ids=lambda p: p.name
)
def test_query_does_not_start_with_a_cli_flag(path):
  # bq query "$(cat ...)" can interpret a leading SQL comment as a flag.
  assert not path.read_text(encoding="utf-8").lstrip().startswith("--")


def test_tool_errors(events):
  add, run = events
  sql = (_QUERIES / "tool_errors.sql").read_text(encoding="utf-8")
  assert ERROR_SQL_PREDICATE in " ".join(sql.split())
  tool = {"tool": "lookup"}
  add("TOOL_ERROR", content=tool)
  add("TOOL_COMPLETED", content=tool, status="ERROR")
  add("TOOL_COMPLETED", content={"tool": "fetch"}, error="timeout")
  add("TOOL_COMPLETED", content=tool, error=" NaN ")
  add("LLM_ERROR", content=tool)
  add("TOOL_ERROR", at=9)
  add("TOOL_ERROR", at=20)
  assert run("tool_errors") == [("lookup", 2), ("fetch", 1)]


def test_streaming_usage_and_missing_counts(events):
  add, run = events
  model = {"model_version": "alpha"}
  for count in (4, 12, 12):
    add(
        "LLM_RESPONSE",
        attributes={
            **model,
            "usage_metadata": {"total_token_count": count},
        },
        content={"usage": {"total": 3}},
    )
  add("LLM_RESPONSE", trace="other", attributes=model)
  add(
      "LLM_RESPONSE",
      span="b",
      attributes=model,
      content={"usage": {"total": 0}},
  )
  add("LLM_REQUEST", span="c", attributes=model)
  add("LLM_RESPONSE", span=None, attributes=model)
  add("LLM_RESPONSE", at=9, span="early")
  add("LLM_RESPONSE", at=20, span="late")
  add("LLM_RESPONSE", attributes={"model": "beta", "input_tokens": 4}, span="d")
  assert run("tokens_by_model") == [("alpha", 3, 1, 12), ("beta", 1, 1, None)]


def test_model_fallback_uses_only_matching_requests_in_the_window(events):
  add, run = events
  add(
      "LLM_REQUEST",
      attributes={
          "model": "alpha",
          "usage_metadata": {"total_token_count": 99},
      },
      content={"usage": {"total": 99}},
  )
  for total in (3, 7):
    add("LLM_RESPONSE", content={"usage": {"total": total}})
  add("LLM_REQUEST", trace="other", attributes={"model": "beta"})
  add("LLM_RESPONSE", trace="other")
  add("LLM_REQUEST", span="early", at=9, attributes={"model": "alpha"})
  add("LLM_RESPONSE", span="early", content={"usage": {"total": 2}})
  add("LLM_REQUEST", span="unfinished", attributes={"model": "beta"})
  assert run("tokens_by_model") == [
      ("(unknown)", 1, 0, 2),
      ("alpha", 1, 0, 7),
      ("beta", 1, 1, None),
  ]


@pytest.mark.parametrize(
    "version,model,requested,expected",
    [
        ("", "actual", "requested", "actual"),
        ("", "", "requested", "requested"),
        ("", "", "", "(unknown)"),
        (" ", "  ", " requested ", "requested"),
    ],
)
def test_blank_model_fields_fall_through(
    events, version, model, requested, expected
):
  add, run = events
  add("LLM_REQUEST", attributes={"model": requested})
  add(
      "LLM_RESPONSE",
      attributes={"model_version": version, "model": model},
      content={"usage": {"total": 7}},
  )
  assert run("tokens_by_model") == [(expected, 1, 0, 7)]


def test_response_model_takes_precedence_over_request(events):
  add, run = events
  add("LLM_REQUEST", attributes={"model": "requested"})
  add("LLM_RESPONSE", attributes={"model": "actual"})
  add("LLM_REQUEST", span="b", attributes={"model": "requested"})
  add(
      "LLM_RESPONSE",
      span="b",
      attributes={"model_version": "v1", "model": "actual"},
  )
  assert run("tokens_by_model") == [("actual", 1, 1, None), ("v1", 1, 1, None)]


@pytest.mark.parametrize(
    "attributes,content",
    [
        ({"usage_metadata": {"total_tokens": 7}}, {}),
        ({}, {"usage": {"total": 7}}),
        (
            {
                "usage_metadata": {
                    "prompt_token_count": 4,
                    "candidates_token_count": 3,
                }
            },
            {},
        ),
        ({"usage_metadata": {"prompt_tokens": 4, "completion_tokens": 3}}, {}),
        ({}, {"usage": {"prompt": 4, "completion": 3}}),
        ({"input_tokens": 4, "output_tokens": 3}, {}),
    ],
)
def test_alternate_token_fields(events, attributes, content):
  add, run = events
  add("LLM_RESPONSE", attributes=attributes, content=content)
  assert run("tokens_by_model") == [("(unknown)", 1, 0, 7)]


def test_timeline_pins_the_session_identity(events):
  add, run = events
  root = {"root_agent_name": "planner"}
  add("LLM_RESPONSE", at=15, attributes=root, content={"response": "private"})
  add("LLM_REQUEST", attributes=root)
  add("LLM_ERROR", user="other", attributes=root)
  add("LLM_ERROR", session="other", attributes=root)
  add("LLM_ERROR", attributes={"root_agent_name": "other"})
  add("LLM_ERROR", attributes={**root, "experiment_id": "trial"})
  add("LLM_ERROR", at=9, attributes=root)
  add("LLM_ERROR", at=20, attributes=root)
  assert run(
      "session_timeline",
      session_id="s",
      user_id="u",
      root_agent_name="planner",
      experiment_id=None,
  ) == [(10, "LLM_REQUEST", "agent", "OK"), (15, "LLM_RESPONSE", "agent", "OK")]
