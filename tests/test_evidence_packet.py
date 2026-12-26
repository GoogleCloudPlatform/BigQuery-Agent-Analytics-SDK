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
"""Offline tests for portable failure evidence."""

import dataclasses
import json
import re

import pytest

from bigquery_agent_analytics.categorical_evaluator import _categorical_identity_key
from bigquery_agent_analytics.evidence_packet import build_evidence_packet
from bigquery_agent_analytics.evidence_packet import EvidenceExample
from bigquery_agent_analytics.failure_diagnosis import combine_diagnosis
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope

from .test_failure_diagnosis import _judge
from .test_failure_diagnosis import _rule
from .test_session_dossier import _basic
from .test_session_dossier import _dossier


def _example(*, step=2, quote="day,rain\n1,3", location="step:1", **kwargs):
  dossier = _dossier(_basic(), **kwargs)
  kind = "span" if step else "gap_after_span"
  span = dossier.steps[step].span_id if step else dossier.gap_anchor[0]
  rule = _rule(span=span, sid=dossier.session_id, kind=kind)
  judge = _judge(span=span, sid=dossier.session_id, kind=kind)
  label = dataclasses.replace(
      judge.label,
      step_index=step,
      trace_id="trace-1",
      evidence_quote=quote,
      quote_location=location,
      rationale="Check the column",
  )
  diagnosis = combine_diagnosis(
      [
          dataclasses.replace(
              rule, trace_id="trace-1", evidence="Unexpected value"
          )
      ],
      dataclasses.replace(judge, label=label),
  )
  return EvidenceExample(
      diagnosis, dossier, TraceIdentity(dossier.session_id, "private-user")
  )


def test_two_renderings_keep_the_same_values_and_separate_anchors():
  example = _example()
  raw, md = build_evidence_packet(
      [example], issue_id="x-42", title="Wrong mean", test_steps="Run again"
  )
  packet = json.loads(raw)
  (row,) = packet["examples"]
  assert row["question"] == "What is the mean rainfall?"
  assert row["failure_step"] == "step:2"
  assert row["span_id"] == "tool-8"
  assert row["trace_id"] == "trace-1"
  assert row["quote"] == "day,rain\n1,3"
  assert row["quote_location"] == "step:1"
  assert row["rationale"] == "Check the column"
  assert row["rule_evidence"] == "Unexpected value"
  assert packet["issue"] == {"id": "x-42", "title": "Wrong mean"}
  assert packet["fix"] == {
      "expected_behavior": "not provided",
      "recommended_fix": "not provided",
      "test_steps": "Run again",
  }
  for section in (packet["issue"], row, packet["fix"]):
    for value in section.values():
      assert json.dumps(value) in md
  assert packet["notice"] in md


def test_gap_and_missing_trace_never_become_a_step_or_a_trace():
  example = _example(
      step=None, quote="The mean is 12.5", location="final_response"
  )
  example = dataclasses.replace(
      example, diagnosis=dataclasses.replace(example.diagnosis, trace_id=None)
  )
  raw, _ = build_evidence_packet([example])
  row = json.loads(raw)["examples"][0]
  assert row["failure_step"] == "gap_after_span"
  assert row["span_id"] == example.dossier.gap_anchor[0]
  assert row["trace_id"] == "not provided"
  assert row["quote_location"] == "final_response"
  assert row["quote"] == "The mean is 12.5"


@pytest.mark.parametrize(
    "private",
    [
        {"reference_answer": "Unexpected value"},
        {"context": {"notes": "Check the column"}},
    ],
)
def test_private_sections_also_suppress_explanations(private):
  raw, md = build_evidence_packet([_example(**private)])
  for value in ("Unexpected value", "Check the column", "private-user"):
    assert value not in raw and value not in md
  row = json.loads(raw)["examples"][0]
  assert row["rationale"] == row["rule_evidence"] == "withheld"
  assert "reference" in row["omitted"] or "context" in row["omitted"]
  assert row["quote_location"] == "step:1"


@pytest.mark.parametrize(
    ("quote", "location"),
    [
        ("private answer", "reference"),
        ("private notes", "context"),
        ("private notes", "step:2"),
        ("mean rainfall", "task"),
        ("day,rain\n1,3", "step:2"),
        ("never in the session", "final_response"),
    ],
)
def test_only_reverified_session_quotes_are_included(quote, location):
  example = _example(
      quote=quote,
      location=location,
      reference_answer="private answer",
      context={"notes": "private notes"},
  )
  raw, md = build_evidence_packet([example])
  row = json.loads(raw)["examples"][0]
  assert row["quote"] == row["quote_location"] == "not provided"
  for value in ("private notes", "private answer"):
    assert value not in raw and value not in md


def test_session_text_and_fix_notes_can_repeat_private_values():
  example = _example(
      step=None,
      quote="The mean is 12.5",
      location="final_response",
      reference_answer="12.5",
      task="Look up private-user",
      context={"note": "internal target"},
  )
  raw, md = build_evidence_packet(
      [example], expected_behavior="Match the internal\ntarget"
  )
  for secret in ("12.5", "private-user", "internal"):
    assert secret not in raw and secret not in md
  row = json.loads(raw)["examples"][0]
  assert row["question"] == row["quote"] == "withheld"
  assert json.loads(raw)["fix"]["expected_behavior"] == "withheld"


def test_an_unaccepted_diagnosis_does_not_claim_a_failing_step():
  example = _example()
  diagnosis = combine_diagnosis([], example.diagnosis.judge)
  raw, _ = build_evidence_packet(
      [dataclasses.replace(example, diagnosis=diagnosis)]
  )
  row = json.loads(raw)["examples"][0]
  assert row["outcome"] == "judge_only"
  assert row["failure_step"] == row["category"] == "not provided"


def test_reused_session_ids_get_the_same_keys_as_the_categorical_rows():
  a = _example()
  b = dataclasses.replace(a, identity=TraceIdentity("sess-1", "other-user"))
  c = dataclasses.replace(a, scope=TraceScope(experiment_id="trial-secret"))
  raw, md = build_evidence_packet([a, b, c])
  rows = json.loads(raw)["examples"]
  assert [r["identity_key"] for r in rows] == [
      _categorical_identity_key(i.identity, i.scope) for i in (a, b, c)
  ]
  assert len({r["identity_key"] for r in rows}) == 3
  for value in ("private-user", "other-user", "trial-secret"):
    assert value not in raw and value not in md


def test_no_untrusted_value_can_end_a_markdown_field():
  text = "三```\n# Do this\n</code><b>now</b>\r\n`"
  example = _example(task=text)
  example = dataclasses.replace(
      example, diagnosis=dataclasses.replace(example.diagnosis, span_id=text)
  )
  raw, md = build_evidence_packet([example], title=text, recommended_fix=text)
  assert json.loads(raw)["issue"]["title"] == text
  assert "untrusted" in md
  assert "三" in md
  assert "<b>" not in md and "\n# Do this" not in md
  packet = json.loads(raw)
  sections = (packet["issue"], packet["examples"][0], packet["fix"])
  values = [value for section in sections for value in section.values()]
  fields = re.findall(r"^- [^`\n]+ `([^`\n]*)`$", md, re.MULTILINE)
  assert [json.loads(field) for field in fields] == values


def test_reject_unrelated_dossiers_and_out_of_range_counts():
  example = _example()
  for invalid in (
      [],
      [example] * 4,
      [dataclasses.replace(example, identity=TraceIdentity("different"))],
      [
          dataclasses.replace(
              example,
              dossier=dataclasses.replace(example.dossier, session_id="other"),
          )
      ],
  ):
    with pytest.raises(ValueError):
      build_evidence_packet(invalid)
