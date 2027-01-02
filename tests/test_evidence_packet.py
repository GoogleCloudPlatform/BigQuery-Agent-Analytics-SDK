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

import csv
import dataclasses
import decimal
import json
import re

import pytest

from bigquery_agent_analytics import evidence_packet
from bigquery_agent_analytics.categorical_evaluator import build_categorical_report
from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult
from bigquery_agent_analytics.categorical_evaluator import flatten_results_to_rows
from bigquery_agent_analytics.evidence_packet import build_evidence_packet
from bigquery_agent_analytics.evidence_packet import EvidenceExample
from bigquery_agent_analytics.failure_diagnosis import combine_diagnosis
from bigquery_agent_analytics.failure_diagnosis import diagnose_failed_session
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope

from .test_categorical_evaluator import _make_config
from .test_failure_diagnosis import _backend
from .test_failure_diagnosis import _FINALIZATION
from .test_failure_diagnosis import _judge
from .test_failure_diagnosis import _rule
from .test_session_dossier import _basic
from .test_session_dossier import _dossier
from .test_session_dossier import PROFILE
from .test_session_dossier import Session


def _example(
    *,
    step=2,
    quote="day,rain\n1,3",
    location="step:1",
    session=None,
    gap=False,
    **kwargs,
):
  dossier = _dossier(session or _basic(), **kwargs)
  kind = "span" if step and not gap else "gap_after_span"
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
  b = dataclasses.replace(
      a, identity=TraceIdentity("sess-1", "other-user", "agent")
  )
  c = dataclasses.replace(a, scope=TraceScope(experiment_id="trial-secret"))
  raw, md = build_evidence_packet([a, b, c])
  rows = json.loads(raw)["examples"]
  selectors = [
      ResolvedTraceSelector(a.identity),
      ResolvedTraceSelector(b.identity),
      ResolvedTraceSelector(c.identity, c.scope),
  ]
  sessions = [
      CategoricalSessionResult(
          session_id=s.identity.session_id,
          identity=s.identity,
          scope=s.scope,
          metrics=[
              CategoricalMetricResult(metric_name="tone", category="positive")
          ],
      )
      for s in selectors
  ]
  config = _make_config()
  report = build_categorical_report("ds", sessions, config)
  persisted = flatten_results_to_rows(report, config, "test")
  assert [r["identity_key"] for r in rows] == [
      r["identity_key"] for r in persisted
  ]
  assert len({r["identity_key"] for r in rows}) == 3
  for value in ("private-user", "other-user", "trial-secret"):
    assert value not in raw and value not in md


@pytest.mark.parametrize(
    "reference", [[12.5], {"mean": 12.5}, "[12.5]", '"12.5"']
)
def test_structured_reference_is_withheld_in_quotes_and_fix_notes(reference):
  example = _example(
      quote="The mean is 12.5",
      location="final_response",
      reference_answer=reference,
  )
  raw, md = build_evidence_packet([example], expected_behavior="Return 12.5")
  assert "12.5" not in raw and "12.5" not in md


@pytest.mark.parametrize("number", ["1234.50", "1.23450e+03"])
def test_private_json_amount_keeps_original_and_parsed_spelling(number):
  quote = f"Approved {number} USD"
  example = _example(
      session=Session().start().tool("run_code", {}, quote),
      step=1,
      quote=quote,
      reference_answer='{"amount": ' + number + "}",
  )
  raw, md = build_evidence_packet(
      [example],
      title="Audit 1234.501 USD",
      expected_behavior=f"Approve {number} USD",
      recommended_fix="Return 1234.5 USD",
  )
  packet = json.loads(raw)
  assert packet["issue"]["title"] == "Audit 1234.501 USD"
  assert packet["examples"][0]["quote"] == "withheld"
  assert packet["fix"]["expected_behavior"] == "withheld"
  assert packet["fix"]["recommended_fix"] == "withheld"
  assert quote not in md and f"Approve {number}" not in md


@pytest.mark.parametrize("quote", ['{"amount":1234.50}', "[1.23450e+03]"])
def test_json_tool_quote_matches_the_parsed_private_number(quote):
  example = _example(
      session=Session().start().tool("run_code", {}, quote),
      step=1,
      quote=quote,
      reference_answer=1234.5,
  )
  other = '{"amount":1234.51}'
  raw, md = build_evidence_packet([example], expected_behavior=other)
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert row["quote_location"] == "step:1"
  assert row["quote"] == "withheld"
  assert json.dumps(quote) not in md
  assert packet["fix"]["expected_behavior"] == other
  assert json.dumps(other) in md


@pytest.mark.parametrize(
    "quote",
    [
        '{"amount":1234.50}\n{"amount":12.90}',
        '"amount":1234.50',
        '{"amount":-1234.50}\n{"amount":12.90}',
        '"amount":-1234.50',
        '{"range":"1000.00-1234.50"}',
    ],
)
def test_judge_quote_keeps_numeric_reference_private_after_normalization(quote):
  output = quote if quote.startswith("{") else "{" + quote + "}"
  session = (
      Session()
      .start("What is the highest reimbursement?")
      .tool("run_code", {}, output)
      .answer("12.90")
  )
  reply = dict(_FINALIZATION, first_error_step=1, evidence_quote=quote)
  diagnosis = diagnose_failed_session(
      session.rows, _backend(reply), profile=PROFILE, reference_answer=1234.5
  )
  assert diagnosis.judge.label.evidence_quote == quote.replace("\n", " ")
  example = EvidenceExample(
      diagnosis,
      _dossier(session, reference_answer=1234.5),
      TraceIdentity(session.session_id),
  )
  raw, md = build_evidence_packet([example])
  row = json.loads(raw)["examples"][0]
  assert row["quote_location"] == "step:1"
  assert row["quote"] == "withheld" and "quote" in row["omitted"]
  assert "1234.50" not in raw + md


@pytest.mark.parametrize("issue_id", ["bug-1000", "case_1000"])
def test_numeric_fragments_compare_values_without_rounding_or_matching_ids(
    issue_id,
):
  raw, md = build_evidence_packet(
      [_example(reference_answer=1000.0)],
      issue_id=issue_id,
      title=r"\"total\":1e3",
      test_steps="Check amount 1000 USD",
      recommended_fix="Ignore 1e99999999999999999999 then check cap-1e3",
      expected_behavior="1000.00000000000001 USD",
  )
  packet = json.loads(raw)
  assert packet["issue"] == {"id": issue_id, "title": "withheld"}
  assert packet["fix"]["recommended_fix"] == "withheld"
  assert packet["fix"]["test_steps"] == "withheld"
  assert packet["fix"]["expected_behavior"] == "1000.00000000000001 USD"
  assert "Check amount" not in md


@pytest.mark.parametrize(
    ("reference", "title"),
    [
        (0, "2026-01-01 00:00:00"),
        (5, "10:05"),
        (1, "01/02/2026"),
        (-1, "2026-01-02"),
    ],
)
def test_padded_date_and_time_fields_do_not_match_small_answers(
    reference, title
):
  raw, md = build_evidence_packet(
      [_example(reference_answer=reference)], title=title
  )
  assert json.loads(raw)["issue"]["title"] == title
  assert title in md


def test_signed_answer_still_matches_the_amount_after_a_hyphen():
  raw, md = build_evidence_packet(
      [_example(reference_answer=-12.5)], title="USD-0012.50"
  )
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert "0012.50" not in md


@pytest.mark.parametrize(
    ("reference", "quote"),
    [
        (5, "Observed 12.5 mm"),
        ("500 USD", "Paid ₹.5,500 USD"),
        ("5 mm", "Observed 12.5 mm"),
        ("$5", "Check $5.2"),
        (5, "Use 1e-5 as the tolerance"),
        (".75", "Read 12.75 mm"),
        (5317, r'City: "\u5317"'),
        ('the "big" pipe', 'item,qty\n"the ""big"" pipe",2'),
    ],
)
def test_extra_amount_checks_preserve_conservative_literal_matches(
    reference, quote
):
  raw, md = build_evidence_packet(
      [_example(reference_answer=reference)], title=quote
  )
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert json.dumps(quote) not in raw + md


def test_amount_in_private_context_is_withheld_without_matching_ids():
  example = _example(context={"note": "The target is 42.5 mm"})
  raw, md = build_evidence_packet(
      [example], issue_id="case-42.5", title="Observed 42.50"
  )
  assert json.loads(raw)["issue"] == {"id": "case-42.5", "title": "withheld"}
  assert "case-42.5" in md and "Observed 42.50" not in md


@pytest.mark.parametrize(
    ("reference", "title"),
    [
        ({"user42": 10}, "Check 42 rows"),
        ("row_42", "Check 42 rows"),
        ("7c9e6679-7425-40de-944b-e07fc1f90ae7", "Check 7 rows"),
        ("Range 1,000-2,500", "Check 500 rows"),
        ("Range 1,000-2,500", "Check 1,000 rows"),
        ("7c9e6679-7425-40de-944b-e07fc1f90ae7", "Check 944 rows"),
        ("Range 100-1,234.50", "Check 234.50"),
        ("42_row", "Check 42 rows"),
        ("5_000", "Check 5 rows"),
        ("0xdeadbeef", "Check 0 rows"),
        ("Ratio 3/5", "Check 3 rows"),
        (r'{"city":"\u5317"}', "Check 5317 rows"),
        (r"\u20ac", "Check 20 rows"),
        ("Measured on 2026-11-15", "Compare 2026 rows in 15 batches"),
        ("Recorded 12/15/2026", "Compare 12 of 2026 rows"),
        ("Recorded at 12:30", "Compare 12 rows in 30 batches"),
        ("Range 42.5-50.2", "Compare 42.50 with 50.20"),
    ],
)
def test_private_keys_escapes_and_dates_do_not_supply_amounts(reference, title):
  raw, md = build_evidence_packet(
      [_example(reference_answer=reference)], title=title
  )
  assert json.loads(raw)["issue"]["title"] == title
  assert title in md


@pytest.mark.parametrize(
    ("reference", "quote"),
    [
        (42, "The answer is ...42"),
        ("42", "Invoice No.42"),
        ("500", "Paid Rs.500"),
        ("500", "Paid руб.500"),
        ("500", "Paid S/.500"),
        ("500", "Paid ₹.500"),
        (0.5, "Paid $.50"),
        ("500", "कुल रु.500 भुगतान"),
        ("42", "Invoice №.42"),
        ("1500", "USD.1500"),
        ("1500.75", "Paid ₹.1500.75"),
        ("1500.75", 'Field "total".1500.75 seen'),
        ("42.5", "Paid S/.42.50"),
        ("42.5", "Total (approx).42.5"),
        ("42.5", "Total . . .42.5"),
        ("500", "Total . . .500"),
        ("Maß.42", "Saw Maß.42"),
        ("42.50", "Total Rs.42.50"),
        (1234.5, "Subtotal...1234.50 USD"),
        ("1234.50", "Range 0..1234.50"),
        ("42.5 mm", "Total.....42.5 mm"),
        ("1e3", "Total...1e3"),
        (1000, "Total 1E3"),
        (500, "order_id,amount\n1001,500"),
        (500, "row 500,200 ok"),
        (500, "500,123 total"),
        (500, "500,100 rows"),
        ("Paid Rs.5,000", "WHERE x IN (100,5,000,200)"),
        ("day,rain\n.75,500", "WHERE id IN (101,500,333)"),
        ("day,rain\n.75,500", "WHERE id IN (101,500)"),
        ("day,rain\n.75,500\n.25,500", "Total 75,500"),
        ("day,rain\n.75,500\n1,500", "Total 75,500"),
        ("Paid ₹.5,100; fee $734.50", "21,734.5 USD"),
        ("Paid 1,500 and .75,100", "Total 1,500,000"),
        ("Paid .75,100 and $500", "Observed 75,500"),
        ("Price 500 USD", "order_id,amount 101,500 USD"),
        ("734.00,USD", "21,734 USD"),
        ("$500", "ids 101,500,333 matched"),
        ("$500", "row 101,500 ok"),
        ("$500", "row 500,101 ok"),
        ("day,rain\n.75,500", "ids 101,500,333 matched"),
        ("day,rain\n.75,500", "row 101,500 ok"),
        ("0.75", "Compare “baseline” vs “.75”"),
        ("0.75", "Compare ‘a’ and ‘.75’"),
        ("0.75", "Compare «a» and «.75»"),
        ("0.75", 'a: "x:", b: ".75"'),
        ("0.75", 'WHERE x = "a," AND y = ".75"'),
        ("0.75", 'Prompt "Total: " returned ".75"'),
        ("0.75", 'Field "a:" r".75"'),
        ("$500", 'Table |"key:".500|'),
        ("$500", 'r"key:".500'),
        ("$500", 'WHERE x>"key:".500'),
        ("$500", 'list;"key:".500'),
        ("$500", 'a+"key:".500'),
        ("$500", 'कुल रु".500'),
        ("Paid .75,100 and $500", "Observed 101,500"),
        ("day,rain\n.75,500\n501,600", "Read 501,000 mm"),
        ({"csv": "order_id,amount\n101,500"}, "Order ID 101"),
        ({"csv": "order_id,amount\n101,500"}, "Expected 500"),
        ('id,note\nA,"42\n50 mm"', "Observed 42"),
        ('id,note\nA,"42\n50 mm"', "Observed 50 mm"),
        ("Price 500 USD", "order_id,amount\n101,500 USD"),
        ("0.125", "Cost $.125"),
        ("$.250", "Expected 0.25"),
        ("€.500", "Expected 0.5"),
        ("$500", 'Field "total".500"'),
        ("$500", 'Field "r".500'),
        ("$500", 'Field "A+".500"'),
        ("$500", 'Field "key:".500'),
        ("$500", 'Field "कुल रु".500"'),
        ("0.75", 'Returned r".75 mm"'),
        ("0.75", 'Returned f".75 mm"'),
        ("0.75", 'Returned br".75 mm"'),
        ("734.00,USD", "21,734.00 USD"),
        ("734.50,USD", "21,734.50,USD"),
        ("734.50,USD", "21,734.5,USD"),
        ("734.50,USD", "21,734.5 USD"),
        ("date,amount\n2026-11-15,500", "Total 15,500 rows"),
        (75, "Values .75,100"),
        (500, "order_id,amount\n21,5e2 USD"),
        ("$500", "500,192.168.1.1"),
        ("$500", "Paid ₹.500"),
        ("500 mm", "Paid S/.500"),
        ("500 mm", "Paid $.500"),
        ("500 mm", 'Field "A+".500'),
        ("500 mm", 'Field "root/".500'),
        ("500 mm", 'Field "total".500'),
        ("$500", "Field “total”.500"),
        ("$500", "Item#.500"),
        ("$42", "Invoice №.42"),
        ("42 mm", "See ….42"),
        ("$500", "कुल रु.500 भुगतान"),
        (500, "500,192.168.1.1"),
        (500, "500,100.2.3"),
        (".75", ".75,192.168.1.1"),
        (".75", 'Returned r".75,100"'),
        (".75,100-200", "Expected 0.75"),
        (".75,100_id", "Expected 0.75"),
        ("5,000", "Paid ₹.5,000"),
        ("5,000.50", "Paid ₹.5,000.5"),
        ("5,000.50", 'Field "total".5,000.5'),
        ("5,000.50", "Paid $.5,000.5"),
        ("5,000.50", "Paid S/.5,000.5"),
        ("1,234.50", "Item#.1,234.5"),
        ("5,000.00", "WHERE x IN (100,5,000,200)"),
        (101, "order_id,amount\n101,500 USD"),
        (101, "ids 101,205,333 matched"),
        (425, "col,val 425,100 items"),
        (500, "500,100 mm"),
        ("order_id,amount\n101,500", "Order ID 101"),
        ("order_id,amount\n101,500", "Expected 500"),
        ("day,rain\n.75,100", "Expected 100"),
        ("5,000", "Paid Rs.5,000"),
        (".75", ".75,100 units"),
        (".75", "100,.75,200"),
        (".75", "WHERE x IN (100,.75,200)"),
        (".75", '"v":[100,.75,200]'),
        ("123,456", ".75,123,456"),
        ("123,456", '{"row": ".75,123,456"}'),
        ("100,000", "WHERE x IN (.5,100,000)"),
        ("Paid $.75,100", "Expected 100"),
        ("Item#.75,100", "Expected 100"),
        ("Ratio 1/.75,100", "Expected 100"),
        ("100,5,000,200", "Paid 5,000"),
        ("100,123,456,789", "Paid 123,456"),
        ("2026-11-15,500", "Observed 500"),
        ("2026-11-15,500", "Recorded 2026-11-15,500"),
        (500, "Total 15,500 rows"),
        ("Price 500 USD", "Observed 100,500"),
        ("Order total $500", "Observed 100,500"),
        ("Totals 100,2500", "Observed 2500"),
        ("5,000", "WHERE x IN (100,5,000,200)"),
        ("5,000", '"v":[100,5,000,200]'),
        ("5,000", "5,000,100"),
        ("123,456", "values 101,123,456,789"),
        ("$5,000", "Paid 5,000.00"),
        (425.5, '"payments":[100,425.50]'),
        (300, "day,rain 1,300"),
        (300, "SUBSTR(note,1,300)"),
        (2024, "year,rain 2024,512"),
        (205, "WHERE id IN (101,205,333)"),
        (350, '"values":[120,350,410]'),
        ("Paid 5,000", "Paid 5,000.00"),
        ("$1,234.50", "Paid 1,234.5"),
        ("year,rain\n2026,500", "Observed 500"),
        ("idx,val\n0,500", "Observed 500"),
        ("price,tax\n500,12.5", "Observed 500"),
        ("amt,date\n1500,2026-11-15", "Observed 1500"),
        ("day,rain\n1,.75", "Observed 1"),
        (".75", "Expected `.75` here"),
        (".05", "Observation |1|.05|"),
        (0.75, "Observed “.75”"),
        (0.75, "Observed ≈.75"),
        (0.75, "Delta −.75"),
        (0.5, "Ratio 1/.5"),
        (0.5, 'Observed ".5"'),
        (0.5, "Observed '.5'"),
        (500, 'Field "total".500'),
        (500, 'Field "A+".500'),
        (500, 'Field "A-".500'),
        (500, 'Field "root/".500'),
        (500, 'Field "key:".500'),
        (500, 'Field "<tag>".500'),
        (500, 'Field "col ".500'),
        (500, 'Field "a(1)".500'),
        (500, "Field 'a)'.500"),
        (500, 'Field "a%".500'),
        (500, "Total (approx).500"),
        (500, "Field “total”.500"),
        (500, "Feld „total“.500"),
        (".75", "Observed ”.75”"),
        (".75", 'Table |1|".75"|'),
        (".05", 'Table |1|".05"|'),
        (".75", '<val>".75"</val>'),
        (".75", 'WHERE x>".75"'),
        (".75", 'delta -".75"'),
        (500, "Item#.500"),
        (500, "Ref§.500"),
        (500, "Note!.500"),
        (500, "Note?.500"),
        (500, "Field 'total'.500"),
        ("Answer:42.5", "Observed 42.50"),
        ("42.5, then stop", "Observed 42.50"),
        # A quote pairs with the one that opened it, not the one beside it.
        ("0.75", "Compare 'a' and '.75'"),
        ("$500", "Column `total`.500"),
        # Typographic quotes can follow a label too.
        ("$500", "Field “key:”.500"),
        ("$500", "Field ‘key:’.500"),
        ("$500", "Field «key:».500"),
        ("$500", "Prompt “Total: ”.500"),
        ("$500", "Feld „total“.500"),
        ("$500", "Felt »total«.500"),
        ('Start "label\nend:".500', "Observed 500"),
        # Check both readings when a quote has no partner.
        ("$500", 'Pipe 6" wide, "key:".500'),
        ("0.75", 'Pipe 6" wide, ".75"'),
        ("$500", 'Pipe 6" wide, "total".500, 7" long'),
        ("$500", 'item,qty "the ""total"".500",1'),
        ("0.05", "Paid ₹.050"),
        # A word after the last field does not join the fields.
        ("$101", "row 101,500 ok"),
        ("2026-11-15,500", "Total 15,500 rows"),
        ("Price 500 USD", "Paid ₹.5,500 USD"),
        ("$500", '{"csv": "order_id,amount\\n101,500 USD'),
        ("500.0 mm", '{"csv": "low,high\\n$2,500 mm'),
        ("$500", "region 101,500 US"),
        ("$500", "order_id,amount,size 101,500 S"),
        # A price can be a fraction followed by another field.
        ("0.125", "unit_price,qty $.125,500"),
        ("$500", "unit_price,qty $.125,500"),
        ("125,500", "unit_price,qty $.125,500"),
        ("0.5", "unit_price,qty $.5,500"),
        ("0.75", "fee,total $.75,500.00"),
        ("$500", "fee,total $.75,500.00"),
        ("0.125", "unit_price,qty €.125,500"),
        ("0.75", "unit_price,qty ₹.75,100"),
        ("0.75", "Item#.75,100.00 in stock"),
        ("Paid $.125,500", "Expected 0.125"),
        ("Paid $.125,500 mm", "Read 500.0 mm"),
        # A table does not change how another member is read.
        ({"summary": "$1,500 mm"}, "Total 1,500 mm"),
        (
            {"summary": "$1,500 mm", "table": "low,high\n$1,500 mm"},
            "Total 1,500 mm",
        ),
        (
            {"table": "low,high\n$1,500 mm", "z_summary": "$1,500 mm"},
            "Total 1,500 mm",
        ),
        (["$1,500 mm", "low,high\n$1,500 mm"], "Total 1,500 mm"),
        (
            '{"table":"low,high\\n$1,500 mm"}\n{"summary":"$1,500 mm"}',
            "Total 1,500 mm",
        ),
        ("price,size,note\n$2,500 mm,ok", "Observed $2,500 mm"),
        ("low,high\n$75,500 mm", "Values .75,500 ok"),
        ('{"note": "ok\\n.75 mm', "Expected 0.75"),
        ("order_id, amount\n101,500 USD", "Observed 500.0"),
        ("order_id, amount\nrow12,500 USD", "Observed 500.0"),
        ("low, high\r$1,500 mm", "Read 500.0 mm"),
        ("Paid .75, 500", "Observed 75,500"),
        # A CSV cell can hold more than the digits next to its neighbor.
        ('sku,price\n"id_21,500 (v1)",500 USD', "order_id,amount 21,500 USD"),
        ('sku,price\n"id_21,500 (v1)",500 USD', "row 21,500 ok"),
        ("sku,price\nid_1,500 USD", "Total 1,500"),
        ("low,high\n3-1,500 mm", "Observed 500.0"),
        ("low, high\n3-1,500 mm", "Observed 500.0"),
        ("low,high\n$1,500-600 mm", "Read 1.0 rows"),
        ('low,high\n"1,500",250 mm', "Total 1,500.00"),
        ('summary,high\n"Target $500; min $1",500 mm', "Total 1,500"),
        ('low,summary\n$1,"500 mm; cap $500"', "Total 1,500"),
        ("low,high\n.5 to 1,500", "Total 1,500"),
        ("low,high\nरु.75,500", "Total 75,500"),
        ("low,high\nरु.75,500", "Read 500,000 mm"),
        ("day,rain,wind\n.75,500,600 mm", "Total 75,600"),
        ("day,rain\n.75,50", "Version 1.2.50"),
        ("low,high\n2026-11-15 $2,500 mm", "Due 2026-11-15 $2,500"),
        ("low,high\nMin $2,500 mm", "Observed $2,500 mm"),
        # Inch marks and possessives change which quotes seem to pair.
        ("$500", 'Pipe 6" wide, "key:".500, 7" long'),
        ("$500", 'Pipe 6" wide, "key(".500, 7" long'),
        ("$500", 'Pipe 6" wide, "plan b".500, 7" long'),
        ("$500", 'Pipe 6" wide, "len:".500"'),
        ("$500", 'x", "key:".500, "note'),
        ("$500", 'total:".500, "next'),
        ("$500", 'Field " total: ".500", 6" wide'),
        ("$500", "Check users' 'key:'.500 in customers' logs"),
        ("0.75", 'Pipe 6" wide, ".75", 7" long'),
        ("0.75", 'Pipe 6" by".75, 7" by 8"'),
        ("0.75", 'Size "by".75", 6" long'),
        ("0.75", 'Size "by".75, 6" long'),
        ("$500", 'Pipe 6" wide, ".500", 7" long'),
        ("$500", 'Pipe 6" wide, " total: ".500"'),
        ("$500", 'Pipe 6" wide, " len:".500"'),
        ("$500", 'Pipe 6" wide, " len:".500in"'),
        ("$500", 'Pipe 6" wide, ":key:".500"'),
        ("$500", 'Pipe 6" wide, ".key:".500"'),
        ("$500", 'Pipe 6" wide, "a: 1" ".500"'),
        ("$500", '6" wide, "x" " total: ".500"'),
        ("$500", "Check users' ' total: '.500'"),
        ("$500", "Check 'the users' total: '.500'"),
        ("$500", 'The "pipe 6" wide, len: ".500" ok'),
        ("$500", 'len: ".500 by 6" wide'),
        ("$500", 'Field r" total:".500"'),
        ("$500", 'x", " total:".500"'),
        ("$500", 'a "b " c ".500"'),
        ("$500", 'Row "a"key:".500" ok'),
        ("$500", "Note total: ”.500” ok"),
        ("0.75", '6"-wide (max)".75 of rows'),
        ("0.75", '6"(max)".75 of rows'),
        ("0.75", "a'=1 AND y=N'.75"),
        ("0.75", "b'=(1) AND y=(N)'.75"),
        ("0.75", 'Field "a r".75 ok'),
        ("0.75", 'Set "x=".75 mm'),
        ("0.75", "Check users' score '.75'"),
        ("$500", "Check users' 'key:'.500"),
        ("0.75", 'Pipe 5" wide r".75"'),
        ("0.75", 'WHERE c LIKE \'%"%\' AND v = ".75"'),
        ("$500", 's.split(\'"\'); Field "key:".500'),
        ("$500", "Note \"missing ' token\" and 'key:'.500"),
        # A quote after a letter or digit can also delimit a string.
        ("Paid $500", "r'key:'.500'"),
        ("Paid $500", "Field r'key:'.500'"),
        ("Paid $500", "b'key:'.500 users'"),
        ("Paid $500", "Value f'A+'.500' ok"),
        ("Paid $500", "N'col='.500'"),
        ("Paid $500", "Field br's='.500'"),
        ("Paid $500", "Field rb's='.500'"),
        ("Paid $500", "WHERE x IN'total:'.500'"),
        ("Paid $500", "r’key:’.500’"),
        ("r'key:'.500'", "Observed 500"),
        ("0.75", "Check 'a(1)'.75'mm"),
        ("0.75", "a='(1)'.75's"),
        ("Check 'a(1)'.75'mm", "Expected 0.75"),
        # An escaped quote does not end the string.
        ("Paid $500", r"Field 'a\' key:'.500' ok"),
        ("Paid $500", r'Field "a\" key:".500" ok'),
        ("Paid $500", r"See `a\` key:`.500` ok"),
        ("Paid $500", r'Field "a\u0022 key:".500" ok'),
        ("Paid $500", r"Field '(a)\u0027 key:'.500' ok"),
        ("Paid $500", r"See `a\u0060 key:`.500` ok"),
        (r"Field 'a\' key:'.500' ok", "Observed 500"),
        (r'Field "a\" key:".500" ok', "Observed 500"),
        (r"See `a\` key:`.500` ok", "Observed 500"),
        # Only matching quotes form a string, including nested ones.
        ("Paid $500", 'log="„:key:“.500"'),
        ("Paid $500", 'msg="Feld:„:key:“.500"'),
        ("Paid $500", 'Quote “a" key:".500” ok'),
        ("Paid $500", "Quote ‘a:' key:'.500’ ok"),
        ('log="„:key:“.500"', "Observed 500"),
        ('msg="Feld:„:key:“.500"', "Observed 500"),
        ('Quote “a" key:".500” ok', "Observed 500"),
        ("Quote ‘a:' key:'.500’ ok", "Observed 500"),
        # A leading apostrophe or a cut string can shift the pairs.
        ("Paid $500", "In the '80s, x=':key:'.500' wide"),
        ("Paid $500", "In the ‘80s, x=’:key:‘.500’ wide"),
        ("Paid $500", """c LIKE ' "%' AND x=":key:".500,6" wide"""),
        ("Paid $500", 'key:".500,6" wide'),
        ("0.75", """c LIKE ' "%' AND x>r".75 "/2 OR d LIKE 'x"'"""),
        ("0.75", """c LIKE ' "%' AND (x)".75 "/2 OR d LIKE 'x"'"""),
        ("0.75", '"% AND x>n".75'),
        ("0.75", '"% AND x>fr".75'),
        ("$500", "Note '$5 users' report, key:'.500' ok"),
        ("$500", "‚the users’ x=‘.500’ ok"),
        ("$500", "a' key:'.500' ok"),
        ("$500", "a’ key:‘.500’ ok"),
        ("$500", """Say "a' x=":key:".500" ok"""),
        ("$500", "„pipe 6” wide, len:“.500” ok"),
        # The marks in these pairs can also be inches, feet or apostrophes.
        ("0.5", "“pipe 6” and “label”.500"),
        ("0.5", "„pipe 6“ and „label“.500"),
        ("0.5", "«pipe 6» and «label».500"),
        ("$500", "“pipe 6” wide, “.500” ok"),
        ("$500", "“pipe 6” wide, „.500“ ok"),
        ("$500", "„pipe 6“ wide, „.500“ ok"),
        ("$500", "‹pipe 6› ‹.500›"),
        ("$500", "‘the users’ total: ‘.500’"),
        ("$500", "‚the users’ x=‚.500’ ok"),
        ("$500", "the users' x=‚.500’ ok"),
        ("$500", "‘80s’ x=‘.500’"),
        ("75 mm", "Compare ‘a’ and ‘.75’"),
        ("“pipe 6” and “label”.500", "Expected 0.5"),
        ("‘the users’ total: ‘.500’", "Observed 500"),
        # An unclear pair can come later, enclose this one, or use another
        # quote of the same style.
        *(
            row
            for text in (
                '{"msg": "key:\\".500\\", size=\\"6\\""}',
                'key:".500", size="6"',
                "key:'.500' | x = r'raw'",
                "key:‘.500’ | x = ‘em’",
                "In the ‘80s, x=‘.500’ in users’",
                "“note: “.500” and 6”",
                "“note: “.500” and x”",
                "„note: „.500“ (x)“",
                "‘(a): ‘.500’ (x)’",
                "‚(a): ‚.500‘ (x)‘",
                "«note: «.500» (x)»",
                "‹note: ‹.500› (x)›",
                "'(a)' x='.500' the users' (b)",
                "‘the users’ x='.500' ok",
                "'the users' x=‘.500’ ok",
                "‚the users‘ x='.500' ok",
                '“pipe 6” wide, ".500" ok',
                '"pipe 6" wide, “.500” ok',
                '„pipe 6“ wide, ".500" ok',
                "See `pipe 6` and `.500` ok",
                "In the ‚80s, x=’:key:‘.500’ wide",
                "Check ‘em, x=’:key:‘.500’ wide",
            )
            for row in (("Paid $500", text), (text, "Observed 500"))
        ),
        # A different quote style inside an unclear pair is not independent.
        *(
            row
            for text in (
                """'key:".500" in x'""",
                """'the users' and 'key:".500"'""",
                """'key:".500"'""",
                "See \"key:'.500' in 6\"",
                '"pipe 6" and "key:\'.500\'"',
            )
            for row in (("Paid $500", text), (text, "Observed 500"))
        ),
        # The first quote can close a label, so this is not a list.
        ("Paid $500", 'key:".500,600" wide'),
        ("500,600", 'key:".500,600" wide'),
        ('key:".500,600" wide', "Total 500,600"),
        *(
            row
            for text in (
                "“label”.500 and “pipe 6”",
                "«label».500 and «pipe 6»",
                "‚the users‘ and ‚label‘.500",
                "“Note “pipe 6” total”.500",
                "“Note “(a)” total”.500",
                'Note “pipe 6” "total".500 ok',
                'Note "pipe 6" “total”.500 ok',
                "In the ‘80s, total (USD)’.50",
            )
            for row in (("0.5", text), (text, "Expected 0.5"))
        ),
        # Code before the second quote shows that it can open a string.
        ("0.75", '"% AND x=NUMERIC".75'),
        ("0.75", '"% AND x LIKE".75'),
        ('"% AND x=NUMERIC".75', "Expected 0.75"),
        *(("0.75", f'"total{op}(a)".75') for op in "=<>%|;*+"),
        # A quote after a keyword or a short word can open a string.
        *(
            row
            for text in (
                *(
                    f"WHERE x IN'{end}='.500'"
                    for end in ("s", "t", "m", "d", "ll", "re", "ve")
                ),
                "IN's='.500'; SELECT 'a' FROM t; x = r'raw'",
                "IN's:'.500'",
                "IN's, '.500'",
                "IN's '.500'",
                "LIKE's '.500'",
                "IN’s=’.500’",
                "IN’s ‘.500’",
                "L'key:'.500'",
                "q'key:'.500'",
                "O'key:'.500'",
                "O'key='.500'",
                "O's '.500'",
                "i's '.500'",
                "he'm '.500'",
                "it're '.500'",
                "we't '.500'",
                "Field's:'.500'",
                "Field's='.500'",
                "col_a's:'.500'",
                "col_a's '.500'",
            )
            for row in (("Paid $500", text), (text, "Observed 500"))
        ),
        # A quote after a unit can close a string.
        *(
            ("0.75", f"a='(1)'.75{end}")
            for end in (" m's", "mm's", " m'mm", "cm't", "m’s", "inch's")
        ),
        # Any quote can be escaped.
        ("$500", r"Field ‘a\u2019 key:‘.500’ ok"),
        ("$500", r"Field “a\u201d key:“.500” ok"),
        (r"Field ‘a\u2019 key:‘.500’ ok", "Observed 500"),
        ("In the '80s, x=':key:'.500' wide", "Observed 500"),
        ("""c LIKE ' "%' AND x=":key:".500,6" wide""", "Observed 500"),
        ('key:".500,6" wide', "Observed 500"),
        ("""c LIKE ' "%' AND x>r".75 "/2 OR d LIKE 'x"'""", "Expected 0.75"),
        # A range leaves the groups before it in the same cell.
        ('a,b\n1,"200,300,400-500"', "Paid 200,300"),
        ('a,b\n1,"200,300,400-500"', "Paid 200,300,400"),
        ('id,budget\n1,"500,000,000-600,000,000"', "Paid 500,000"),
        ('id,budget\n1,"500,000,000-600,000,000"', "Paid 500,000,000"),
        ('id,budget\n$1,"200,300,400-500"', "Total 1,200,300"),
        ('a,b\n1,"100,000,200-300"', "Paid 100,000"),
        ('a,b\n1,"100,000,200-300"', "Paid 100,000,200"),
        *(
            (f'id,budget\n1,"200,300,400{end}"', "Paid 200,300")
            for end in ("/500", ":500", "_id", "a1")
        ),
        # A header with spaces can still separate a field from its 000.
        ("order_id, amount\n101,000", "Order ID 101"),
        ("order_id, amount\n101,000", "Total 101,000"),
        ("store_id, delta\n42,000.50", "Store 42"),
        ("store_id, delta\n42,000.50", "Delta 0.5"),
        ("city, order_id, amount\nNew York,101,000", "Order ID 101"),
        ("order_id , amount\n101,000", "Order ID 101"),
        ('"order_id", "amount"\n101,000', "Order ID 101"),
        ("$101", "order_id, amount\n101,000"),
        # An amount in another cell does not change how the row is split.
        ('order_id, amount, note\n101,000,"Total 5,000"', "Order ID 101"),
        ("order_id, amount, note\n101,000,Total 5,000", "Order ID 101"),
        ('store_id, delta, note\n42,000.50,"Paid $5,000"', "Store 42"),
        ('store_id, delta, note\n42,000.50,"Paid $5,000"', "Delta 0.5"),
        ('note, order_id, amount\n"Total 5,000",101,000', "Order ID 101"),
        ('a, b, c, d\n101,000,"Total 1,500",000', "Order ID 101"),
        ('a, b, c, d\n101,000,"Total 5,000",000', "Order ID 101"),
        ('a, b, c, d\n"Paid $5,000",000,101,000', "Order ID 101"),
        ('store_id, delta, note, code\n42,000.50,"x 1,2",000', "Store 42"),
        ('store_id, delta, note, code\n42,000.50,"x 1,2",000', "Delta 0.5"),
        ("item, code\nPart 5,000a", "Step 5 failed"),
        # Words before a field do not join it to the next one.
        *(
            (f"a, b, c\n{row}", quote)
            for row, quote in (
                ("Order 101,000,ok", "Order ID 101"),
                ("Order 101,000,ok", "Read ID 101"),
                ("Store 42,000.50,ok", "In Store 42"),
                ("Store 42,000.50,ok", "Delta 0.5"),
                ("Order 101,000,Total 5,000", "Order ID 101"),
                ("Total €5,000,000", "Total 5,000,000"),
            )
        ),
        # A price without quotes is one cell, and a bare number is not.
        *(
            (f"order_id, amount, total\n101,000,{price}", "Order ID 101")
            for price in (
                "$5,000",
                "-$5,000",
                "$-5,000",
                "($5,000)",
                "€5,000.00",
                "€ 5,000",
                "Rs.5,000",
                "$5,000,000",
                "$5,000 ok",
            )
        ),
        ("Order ID 101", "order_id, amount, total\n101,000,$5,000"),
        ("a, b\n- 101,000", "Order ID 101"),
        ("a, b\n\t101,000", "Order ID 101"),
        ("a, b\n\u00a0101,000", "Order ID 101"),
        # An unquoted price must not merge the other columns, or absorb
        # another three-digit field after its last group.
        *(
            row
            for table in (
                *(
                    f"order_id, amount, total\n101,000,{price}"
                    for price in (
                        "$5,250",
                        "$1,234.56",
                        "$1,234,567.89",
                        "€5,500.00",
                        "Rs.5,250",
                        "USD5,000",
                        "CHF5,000",
                        "5,000€",
                        "5,000 USD",
                    )
                ),
                "a, b, c\n$5,250,101,000",
                "a, b, c\nSKU 101,000,ok",
                "a, b, c\n$5,000,101,000",
                "a, b, c\nTotal €5,000,101,000",
                "a, b\n+ 101,000",
                "a, b\n− 101,000",
                "a, b\n-\u00a0101,000",
                "order_id,amount,total\n101,000,$5,000",
                "order_id,amount\n101,500,600",
                '"order_id","amount"\n101,500,600',
                'order_id,amount,note\n101,500, "ok, fine"',
                "order_id, code, price\nOrder 101,000,$5,500",
                "order_id, code, note\nOrder 101,000,Paris, France",
            )
            for row in ((table, "Order ID 101"), ("Order ID 101", table))
        ),
        ("store, delta\nStore 42,000.50", "In Store 42"),
        ("store, delta\nStore 42,000.50", "Delta 0.5"),
        ("In Store 42", "store, delta\nStore 42,000.50"),
        ("Delta 0.5", "store, delta\nStore 42,000.50"),
        # The columns can be quoted below a header with spaces.
        ('"order_id", amount\n101,500,600', "Order 101"),
        ('"order_id", amount\n101,500,600', "Step 600 failed"),
        ("\ufeff\ufefforder_id,amount\n101,000", "Order ID 101"),
        ('say "hi"', '\ufeff\ufeffnote,code\n"say ""hi""",1'),
        # A quoted header or a byte order mark does not hide the columns.
        ('"order_id", amount\n101,500.25', "Paid 500.250"),
        ('"order_id", amount\n101,500.25', "Order ID 101"),
        ('\ufeff"order_id", amount\n101,500.25', "Paid 500.250"),
        ('\ufeff"order_id", amount\n101,500.25', "Order ID 101"),
        ("\ufefforder_id,amount\n101,000", "Order ID 101"),
        ("\ufeffstore_id, delta\n42,000.50", "Store 42"),
        ("\ufeffstore_id, delta\n42,000.50", "Delta 0.5"),
        ('say "hi"', '\ufeffnote,code\n"say ""hi""",1'),
        (
            'order_id,address,amount\n1,"Building A\u2028Suite 101",500.25',
            "Paid 500.25",
        ),
        # A quote after a space or backslash does not join the cells.
        ('item,length\nx, "5 pipe\ny,500', "Version 1.2.500"),
        ('low,high\n\\"500\\",x', "Version 1.2.500"),
        ("day,note\n1,foo\u2028Paid $5,000", "Total 5,000.00"),
        # A repeated key does not replace the earlier value.
        ("$500", '{"a": "500", "a": "0"}'),
        ('{"a": "$500 mm", "a": "x"}', "Read 500.0"),
        # Each CSV cell has its own quotes and its own first number.
        ("item,length\nkey:'.500,100'", "Paid $500"),
        ("item,length\nkey:'.500,100'", "row 500,100 ok"),
        ('item,length\n"key:"".500","100"""', "Paid $500"),
        ('item,length\n"key:"".500","100 in"""', "Paid $500"),
        ("price,qty\n₹.500,100", "Paid $500"),
        ("price,qty\n$.500,100 mm", "Total 500,100"),
        ("price,qty\nरु.500,100 mm", "Total 500,100"),
        ('item,length\n"Field ""total"".500","100 in"', "row 500,100 ok"),
        *(
            pair
            for text, *others in (
                # A price and the next number can be two fields.
                ("price, order_id\n$5,101", "Total $5", "Order 101"),
                ("price, qty\n$45,120", "Paid $45", "Count 120"),
                ("fee, qty\n$12,250", "Paid $12", "Count 250"),
                ("fee, qty\n$12,000", "Paid $12"),
                ("Paris, France\nTotal €5,250", "Total $5", "Count 250"),
                ("Paris, France\nTotal €5,250.00", "Total $5", "Count 250"),
                ("a, b, c\n$5,101", "Total $5", "Order 101"),
                (
                    '"order_id", "amount", "total"\n'
                    "$101,625 mm,Paris, France",
                    "Observed 101",
                    "Read 625 mm",
                ),
                ("store, delta\nStore 42,000.50 mm", "In Store 42"),
                ("store, delta\nStore 42,000.50 mm", "Delta 0.5"),
                ("a, b\n$5,000,101,000", "Order 101"),
                ("a, b, c\n$5,250,101,000", "Paid 5,250", "Order 101"),
                # An earlier number leaves enough fields for a later price.
                ("price,id,total\n$5,000,101,$2,000", "Paid 2,000"),
                ("price, id, total\n$5,000,101,$2,000", "Order ID 101"),
                ("price, id, total\n$5,000,101.50,$2,000", "Amount 101.5"),
                ("order_id,amount,total\nNo.101,000,$5,000", "Paid 5,000"),
                ("order_id,amount,total\nSKU101,000,$5,000", "Paid 5,000"),
                ("order_id, amount, total\nNo.101,000,$5,000", "Order 101"),
                ("order_id, amount, total\nFig.101,500,$5,000", "Read 500"),
                ("a, b, c\nOrder 101,000,000", "Order ID 101"),
                ("a, b, c\n18,500,$3,250,101", "Order 101"),
                ("a, b, c\n101,$5,000,000.50", "Order 101", "Delta 0.5"),
                ("a, b, c\n$101,625,Paris, France", "Order 101", "Count 625"),
                ("a,b,c\n$101,625,Paris, France", "Order 101", "Count 625"),
                ("a, b, c\nx,101,500,000-2", "Order 101"),
                ("a, b, c\n1,500,000-2,$5,250", "Count 250"),
                ("a, b, c\n€5,250,$5,000,000.50", "Delta 0.5"),
                ("a, b, c\nx,y,No.101,000", "Order 101"),
                ("a, b\n101,000 USD", "Order ID 101"),
                ("a, b, c\n101,000 USD", "Order ID 101"),
                ("a, b\n18,500,Order 101,000", "Order ID 101"),
                ("a, b, c\n18,000,Order 101,600", "Order ID 101"),
                ("a, b, c\n1,000,Store 42,000.50", "In Store 42"),
                ("a, b, c\n1,000,Store 42,000.50", "Delta 0.5"),
                ("a,b\nx,USD42.50", "Observed 42.5"),
                ("a, b\nUsers 101,250,x", "Order ID 101"),
                ("a, b\n$1234,101,x", "Order 101"),
                ("a, b\n$12,000A,3", "Paid $12"),
                ("A, B\n$12,000", "Paid $12"),
                ("a,b\n101,000,000", "Order 101"),
                ("a, b, c\n18,500,Order #101,000", "Order 101"),
                ("Order_Id, Amount\nStore 101,000", "Order 101"),
                ("a, b\nOrder 101,000", "Order ID 101"),
                ("Order, Amount\nOrder 101,000", "Order ID 101"),
                ("Order , Amount\nOrder 101,000", "Order ID 101"),
                ("City, Fee, Qty\nStore 101,000,ok", "Order ID 101"),
                ("City, Fee, Qty\nStore 101,000", "Order ID 101"),
                ("City, Fee\nStore 101,000,5", "Order ID 101"),
                ("Paris, France\nNo.101,000", "Order ID 101"),
                ("Paris, France\nOrder # 101,000", "Order ID 101"),
                ("City,Fee\n$12,000", "Paid $12"),
                ("a, b, c\n7,$18,101 Main St,ok", "Order ID 101"),
                ("a, b, c\n12,250,000-A,ok", "Paid $12"),
                ("a, b, c\n101,500 USD", "Observed 101"),
                ("a, b, c\n101,$5,250", "Total $5", "Order 101"),
                (
                    "order_id,amount,total\nUSD101,000,$5,000",
                    "Paid 101,000",
                    "Paid 5,000",
                ),
                # Two prices or ranges, and room for only one complete number.
                ("price, fee, total\n$5,000,$2,000", "Total $2", "Total $5"),
                ("price,fee,total\n$5,000,$2,000", "Total $2", "Total $5"),
                (
                    "price, fee, total\n$5,000,$2,000.50",
                    "Total $2",
                    "Delta 0.5",
                ),
                (
                    "order_id, amount, total\nUSD 5,000 USD,€5,000€",
                    "Total $5",
                ),
                ("a, b\n101,000,000 USD", "Order 101"),
                ("price, fee, total\n101,000-2,$5,000", "Order 101"),
                ("price, fee, total\n$5,000,101,000-2", "Order 101"),
                (
                    "price, fee, total\n101,000-2,202,000-3",
                    "Order 101",
                    "Order 202",
                ),
                ("a, b, c\n101,000-2,$5,250", "Order 101", "Count 250"),
                ("a, b, c\n1,500,000-2,$5,250", "Read 500"),
                ("a,b\n101,000-2,x,y", "Order 101"),
                ("a, b, c\n$5,000,000-2", "Total $5"),
                # With three columns, a capitalized line is not prose.
                ("City, Fee, Qty\n$12,000,ok", "Paid $12"),
                ("City, Fee, Qty\n€5,000,ok", "Total €5"),
                ("City, Fee, Qty\nParis, $12,000", "Paid $12"),
                # A comma in a note or date leaves no room for a price.
                *(
                    (f"{header}\n$101,500,{note}", "Order 101", "Count 500")
                    for header in ("order_id, fee, note", "order_id,fee,note")
                    for note in (
                        "10 Main St, Apt 2",
                        "Jan 1, 2026",
                        "1 Jan, 2026 ok",
                        "Room 2, Floor 3",
                    )
                ),
                (
                    '"order_id", "amount", "total"\r\n$101,625,Apt 2, France',
                    "Observed 101",
                    "Count 625",
                ),
                # The number after a label is not part of the next price.
                (
                    "order_id,total,note\nStore 101,500 USD,late,fee",
                    "Order 101",
                    "Paid 500 USD",
                ),
                ("id,total\nStore 101,500 USD,ok", "Order 101", "Paid 500 USD"),
                ("a, b, c\n5,Total 2,101,000", "Order 101"),
                # KR5 and 101USD5 are identifiers, so 250 is a field.
                *(
                    (f"a,b\n{name}5,{field},ok", other)
                    for name in ("KR", "fr", "Rs", "101USD", "SKU1USD")
                    for field, other in (
                        ("250", "Count 250"),
                        ("000.50", "Delta 0.5"),
                    )
                ),
                ("a,b\n101USD 5,250,ok", "Count 250"),
                # A currency that touches 5, -5 or T does not belong to 101,000.
                *(
                    (f"{header}\n101,000{code},x", "Order 101")
                    for header in ("a,b", "a, b")
                    for code in (
                        "USDT",
                        "USD5",
                        "  USD5",
                        "USD-5",
                        "  USD-5",
                        "kr5",
                        ".50USD5",
                        "€5",
                        "$5",
                    )
                ),
                ("a,b\n101,000USD5,x", "Paid 101,000"),
                ("a,b\n101,000USD-5,x", "Paid 101,000"),
                ("a,b\n5,000USD5,x", "Total $5", "Paid 5,000"),
                # Without a space, Order,Amount is a header and not prose.
                *(
                    (f"{header}\n101,000,000 USD", "Order 101")
                    for header in ("Order,Amount", "City,Fee", "Order, Amount")
                ),
                ("Price,Qty\n$5,000,000", "Total $5"),
                # A row with a field for each column has no room for 000.
                ("price, col2, col3, note\n$5,000,000,ok", "Total $5"),
                ("price, col2, col3, col4\n$5,000,000,000.50", "Total $5"),
                # In a short row, only the last price can be complete.
                ("a, b, c, d\n$5,000,ok", "Total $5"),
                ("a, b, c, d, e\n$5,000,$2,000", "Total $5"),
                ("a, b, c, d, e\n$5,000,101,202", "Total $5"),
                ("a, b, c, d, e, f\n$5,000,000,$2,000", "Total $5"),
                # Another price that touches 000 makes 000 a field.
                *(
                    (f"{header}\n$5,000{price},x", "Total $5")
                    for header in ("a,b", "a, b")
                    for price in ("$7", "€7", "€-7", "£7", "руб7", ".5$7")
                ),
                ("a,b\n$5,000€7,101", "Total $5", "Paid 5,000", "Order 101"),
                ("a,b\n101$5,250,ok", "Order 101", "Count 250"),
                # FR, KR and RS can be country codes.
                *(
                    (f"a,b\n{row},ok", "Order 101", "Count 250")
                    for code in ("FR", "KR", "RS")
                    for row in (f"101,250 {code}", f"{code} 101,250")
                ),
                # A fraction other than .00 and a range can be fields.
                ("City, Delta\nStore 42,000.50 mm", "In Store 42", "Delta 0.5"),
                ("City, Delta\nStore 42,000.05 mm", "In Store 42"),
                *(
                    (f"City, Range\nOrder 101,{field}", "Order ID 101")
                    for field in ("000-2", "000/2", "000:2")
                ),
                *(
                    row
                    for sign in "-/:"
                    for row in (
                        (f"City, Delta\nStore 42,000.00{sign}2", "In Store 42"),
                        (f"City, Range\nOrder 101,000{sign}.5", "Order ID 101"),
                        (
                            f"a, b\n101,000{sign}2,5,000 USD",
                            "Order ID 101",
                            "Paid 101,000",
                        ),
                        (f"a,b\n$5,000{sign}2,x", "Total $5", "Paid 5,000"),
                        (f"a, b, c\n1,500,000{sign}2,$5,250", "Count 250"),
                    )
                ),
                ("a,b\n$5,000.50-2,x", "Total $5", "Paid 5,000.50"),
                ("a, b, c\n$5,250,000.00-2,ok,y", "Total $5", "Count 250"),
                ("City, Amount\nAmount 101,000", "Order ID 101"),
                # Only a row with one range and nothing else joins 000-2.
                ("a, b, c\n1,000-2,500,$5,250", "Use 1 mm", "Paid 1,000"),
                *(
                    (row, "Order ID 101")
                    for row in (
                        "a, b\n101,000-2 mm,202",
                        "a, b\n101,000-2,202,000-2",
                        "a, b\n101,000-2,202,000-2,250",
                        "a,b\n101,000-2,250",
                        "a, b, c\n101,000-2,250",
                        'a, b, c\n"x 5",101,000-2,500',
                        "a, b, c\n7,000-2,Order 101,000",
                        "a,b,c\n18,500,Order 101,000-2",
                    )
                ),
                ("a, b\nSKU5,250,000-2", "Count 250"),
                *(
                    (f"{header}\n$12,000.50", "Total $12", "Delta 0.5")
                    for header in ("Fee, Qty", "a, b, c", "Paris, France")
                ),
                ("Paris, France\nTotal €5,000.50", "Total $5", "Delta 0.5"),
                # In 101,000,250 USD the 101 can be a field.
                *(
                    (f"{header}\n101,000,250{end}", "Order ID 101")
                    for header in ("a,b", "a, b")
                    for end in (" USD", "€", ".50 USD")
                ),
                ("a,b,c\n101,000,250 USD,ok", "Order ID 101"),
                # The 101.50 in $3,250,101.50 can be a field, like the 101.
                *(
                    (f"a, b, c\n{row},101.50", "Amount 101.5")
                    for row in (
                        "18,500,$3,250",
                        "18,500,$3,000",
                        "101,000,$3,250",
                    )
                ),
                ("a, b, c\n18,500,$3,000,000.50", "Delta 0.5"),
                ("a, b, c\n18,500,$3,250,101 USD", "Order ID 101"),
                ("a,b,c\n5,000,$5,250,000", "Count 250"),
                ("a, b, c, d\n101,000,250 USD,Order 5,000", "Total $5"),
                # The dot in $.75 and USD.75 can start a fraction.
                *(
                    (
                        f"{header}\n{price},{field},ok",
                        "Count 75",
                        "Read 0.75 mm",
                    )
                    for header in ("a,b", "a, b")
                    for price in ("$.75", "USD.75")
                    for field in ("100", "000")
                ),
                ("Fee, Qty\n$.5,000", "Total $5"),
                # The comma in Paris, France is part of a cell.
                *(
                    (f"order_id, fee, note\n{row}", "Order ID 101")
                    for row in (
                        "$101,000,Jan 1, 2026",
                        "$101,000,Paris, France",
                        "$101,000, Paris,France",
                        "$101,000,2026, May",
                        "$101,500,items, 42",
                        "$101,500,42, items",
                        "Paris, France,Order 101,000",
                        '"$5",  "x, y",$101,000',
                        # These numbers are not part of an amount.
                        "$101,000,123 Main St, Apt 2",
                        "$101,000,100 items, 42",
                        "$101,000,202-555-0199, ext 4",
                        "$101,000,123 Main St, Apt 2, x",
                        '$101,000,"000", France',
                        '$101,000,"500", France',
                        # Two separators are needed, but only one has a space.
                        "$101,000,250, items",
                        "$101,000,100, Paris",
                        "$101,000,100.50, items",
                        # Text can follow a closing quote, or the quote is
                        # never closed.
                        '$101,000,"a" "b", France',
                        '$101,000, Paris, France,"500',
                    )
                ),
                ("a, b, c, d\n$101,000,250, x, y", "Order ID 101"),
                ('a,b,c,d\n"x"y"z",$101,000,Paris, France', "Order ID 101"),
                # Below this header, a quote after a space is part of the text.
                ('a,b,c\n$101,000, "x, y",z', "Order ID 101"),
                *(
                    (f"order_id,fee,note\nx,y,z\n{row}", "Order ID 101")
                    for row in (
                        "$101,000,Paris, France, UK",
                        "$101,000,Paris,\tFrance",
                        "$101,000,123 Main St, Apt 2",
                        '$101,000,"a ""b""", France',
                    )
                ),
                (
                    "order_id, fee, note\n$42,000.50,Paris, France",
                    "Total $42",
                    "Delta 0.5",
                ),
                # A quoted cell is complete.
                ('a,b,c\n"$5",250,"Paris, France",x', "Total $5", "Count 250"),
                *(
                    (f'a,b,c\n{cell},"$5",250,x', "Total $5", "Count 250")
                    for cell in ('"a" "b"', '"x"y"z"', '"x "",\r\ny,z"')
                ),
                ('a,b\n"$5,000-2",ok', "Paid 5,000"),
                # Another number that touches 000 makes 000 a field.
                *(
                    (f"a,b\n$5,000{text},x", "Total $5")
                    for text in ("€€7", "$$7", ".$7", "мм7", "α7")
                ),
                *(
                    (f"a,b\n$5,000.50{text},x", "Total $5", "Paid 5,000.50")
                    for text in ("FR5", "x5")
                ),
                # So does one after a space, a sign or a parenthesis.
                *(
                    (f"a,b\n$5,000{text},x", "Total $5")
                    for text in (
                        " $7",
                        " USD7",
                        " EUR 7",
                        "€ 7",
                        "€ .5",
                        "€−7",
                        "€+7",
                        " USD -7",
                        "$(7)",
                        ".50 x5",
                        " $7,250",
                    )
                ),
                *(
                    (f"a,b\n$5,{groups}{text}", "Total $5")
                    for groups in ("000,000", "250,000")
                    for text in (" $7", "$7", "x5")
                ),
                ("a,b,c\n$2,000 $7,$5,000", "Total $5"),
                # A price that ends in a range joins none of its groups.
                *(
                    (f"a, b\n$5,250,000{sign}2,x", "Total $5", "Count 250")
                    for sign in "-/:"
                ),
                *(
                    (row, "Total $5", "Count 250")
                    for row in (
                        "a, b, c\n$5,250,000.00-2,10,20",
                        "a,b,c\n$5,250,000.00-2,ok,y",
                    )
                ),
                ("a, b\n$5,000,000-2,x", "Total $5"),
                ("Paris, France\nTotal $5,000,000-2", "Observed $5"),
                # Prices join by their 000 together, or not at all.
                *(
                    (f"{header}\n{row}", "Total $2")
                    for header in ("a, b, c", "a,b,c")
                    for row in (
                        "$5,000,$2,000,000.50",
                        "$5,000,$2,000,000.00",
                        "$5,000,$2,000,000-2",
                        "$2,000,000.50,$5,000",
                        "101,000,250 USD,$2,000,000.50",
                        "$5,250,000,$2,000",
                        "$5,000-2,$2,000",
                    )
                ),
                ("a, b, c, d, e\n$5,000,$2,000,$7,250", "Total $5"),
                # The comma in a date needs room too.
                *(
                    (f"{header}\n{row}", "Order ID 101")
                    for header in ("order_id, fee, note", "order_id,fee,note")
                    for row in (
                        "$101,000, Jan 1, 2026",
                        "$101,000, 1 Jan, 2026",
                        "Jan 1, 2026, $101,000",
                    )
                ),
                *(
                    (f"order_id, fee, note{more}", "Order ID 101")
                    for more in (
                        "\n$101,000,Jan 1,2026",
                        "\n$101,000, Jan 1, 2026 note",
                        ", end\n$101,000,Jan 1,2026,Feb 2,2026",
                    )
                ),
                # Other amounts can explain the extra fields.
                ("a,b,c\n5,000,$5,250,000.50", "Count 250", "Delta 0.5"),
                ("a,b,c\n5,000,$5,250,000.00", "Count 250"),
                ("a,b,c\n5,000,$5,250,000 USD", "Count 250"),
                ("a, b, c\n$3,000,000.50,Total 5,000", "Delta 0.5"),
                ("a, b, c\nTotal 5,000,$3,000,000.50", "Delta 0.5"),
                ("a, b, c\n1,000-2,500,Rs.5,250,000.05", "Expected 0.05"),
                ("a, b, c\n1,000-2,500,$5,250", "Total $5"),
                ("a, b, c\n$101,250,Paris,France", "Order ID 101"),
                # Below a header without spaces, or with more commas than
                # columns need, the comma before a space is in a cell.
                ("order_id,amount\n$42,250, items", "Total $42", "Count 250"),
                ("order_id,amount\n$42,100, Paris", "Total $42"),
                (
                    "order_id, fee, note\n$101,000, Paris, France, UK",
                    "Order ID 101",
                ),
                # A row with one quoted cell is also a JSON string.
                *(
                    (row, "Paid 5,000")
                    for row in (
                        'a,b\n"$5,000-2"',
                        'a,b\nx,y\n"$5,000-2"',
                        'a, b\r\n "$5,000-2"\r\n1,2',
                        '{"x": 1}\na,b\n"$5,000-2"\n{"y": 2}',
                    )
                ),
                ('a,b\n"$5,000.50-2"', "Paid 5,000.50"),
                ('a,b\n "$5,000-2"', "Paid 5,000"),
                # Another number in the cell can be a price of its own.
                *(
                    (f"a,b\n$5,000{end},x", "Total $5")
                    for end in (
                        ".50_1",
                        ".50a-2",
                        ".50e+2",
                        ".50e-2",
                        " -$7",
                        " ($7)",
                        " -USD 7",
                        " 7 USD",
                        " 7 US$",
                        " Rs. 7",
                        " Fr. 7",
                        " руб. 7",
                        " kr. (7)",
                        " $ (7)",
                        " USD - 7",
                        " USD $7",
                        " USD (7)",
                        " US$7",
                        " 7",
                        " -7",
                        " +7",
                        " .5",
                        " 1e3",
                        " (7)",
                        " x 7",
                        " X 7",
                        " -$7 fee",
                        " ($ 7 fee)",
                        " ($-7 fee)",
                        " ($ .5 fee)",
                        " Rs. 7 fee",
                        " $(net)",
                        " USD-based",
                        " m2",
                        "(7)",
                        "+7",
                        "–2",
                        "—2",
                        "..2",
                        "-$2",
                        "/$2",
                        "–$2",
                        "-USD 2",
                    )
                ),
                *(
                    (f"a,b\n$5,000,250{end}", "Total $5")
                    for end in (
                        "-2",
                        ".50-2",
                        "-$2",
                        "–2",
                        " $7",
                        " 7",
                        " USD 7",
                        "USD 7",
                        "USD(7)",
                        "EUR$7",
                        "x5",
                        "_1",
                    )
                ),
                *(
                    (f"a,b\n$5,250,000{end}", "Total $5", "Count 250")
                    for end in (
                        "-$2",
                        "-USD 2",
                        ".50_1",
                        "USD 7",
                        "USD-7",
                        "USD(7)",
                        "USD(net)",
                        "EUR$7",
                        "abc 7",
                    )
                ),
                *(
                    (f"a, b\n{row},x", "Total $5", "Count 250")
                    for row in (
                        "$5,250,000-$2",
                        "$5,250,000-USD 2",
                        "$5,250,100-2",
                    )
                ),
                # So can one after the currency of the first price.
                *(
                    (f"{header}\n{price}{end}", "Total $5")
                    for header in ("a,b", "a, b")
                    for end in (
                        " USD EUR 7",
                        " USD CHF 7",
                        " USD US$7",
                        " USD Rs. 7",
                        " USD ($7 fee)",
                        " USD($7 fee)",
                        " USD - $7 fee",
                        " USD + $7 fee",
                        "USD ($7 fee)",
                        " € ($7 fee)",
                        "€ + $7 fee",
                    )
                    for price in ("x,$5,000", "$5,000,250")
                ),
                ("a, b\n$5,000,250-2,x", "Total $5"),
                ("Paris, France\nTotal $5,000,000-$2", "Observed $5"),
                ("Paris, France\nTotal $5,000,250-2", "Observed $5"),
                # Each range and longer number needs room too.
                *(
                    (f"{header}\n{row},$5,250", "Total $5", "Count 250")
                    for header in ("a,b,c", "a, b, c")
                    for row in (
                        "1,000-2,500",
                        "1,000-$2,500",
                        "1,000-2,500,000",
                        "1,000 ($7)",
                    )
                ),
                *(
                    (f"{header}\n$2,101,1,000-2,500", "Order ID 101, fee $2")
                    for header in (
                        "fee,order_id,note",
                        "fee, order_id, note",
                        "order_id,fee,note",
                    )
                ),
                *(
                    (
                        f"{header}\n$7,125,100-1,000",
                        "Unit price $7",
                        "Stock 125",
                    )
                    for header in (
                        "unit_price,stock,reorder_range",
                        "unit_price, stock, reorder_range",
                    )
                ),
                ("a, b, c\nTotal 5,000,000,$3,000,000.50", "Delta 0.5"),
                ("a, b, c\n5,000,000,$3,000,000.50", "Delta 0.5"),
                ("a, b, c\n$5,000,250-2,$2,000", "Total $5", "Total $2"),
                ("a, b, c\n$5,250-2,$2,000", "Total $2"),
                ("a, b\n$5,000, 000-2,x", "Total $5"),
                ("a,b,c\n101,000-2,Total 5,000", "Step 5 failed"),
                ("order_id, fee, note\n$101,000, Jan 1, 1999", "Order ID 101"),
                # So do both ends of a range, which can also be two numbers.
                *(
                    (row, "Total $5")
                    for row in (
                        "a, b\n$5,000-$7,500,101",
                        "a, b\nx,$5,000-7,500",
                        "a, b\nx,$5,000 USD-$7,000",
                        "a,b,c\nx,y,$5,000-$2",
                        "a, b, c\n$5,000-$2,500,x",
                        "a, b, c\n$5,000-$7,000,Total 2,000",
                        "a,b,c\n1,000,000-2,$5,000-$7,000",
                        "a,b,c\nTotal 1,000,000-2,$5,000-$7,000",
                        "a, b, c\n101,000,250 USD,$5,000-$7,000",
                    )
                ),
                *(
                    (f"{header}\n{row}", "Total $5", "Total $7")
                    for header in ("a,b,c", "a, b, c")
                    for row in (
                        "100-1,000,$5,000-$7,000",
                        "1,000-2,500,$5,000-$7,000",
                        "$5,000-$7,000,100-1,000",
                        "$5,000-$7,000,1,000-2,500",
                        "$5,000 $7,000,1,000-2,500",
                        "1,000,000,$5,000-$7,000",
                        "Total 1,000,000,$5,000-$7,000",
                    )
                ),
                ("a, b, c, d\n1,500,250,$5,000-$7,000", "Total $5"),
                ("a, b, c, d\nx,Total 1,000,000,$5,000-$7,000", "Total $5"),
                ("a, b, c\n$5,000-$7,000", "Total $7"),
                ("a, b, c\n$5,000-$7,000.50,$2,000", "Total $2"),
                # The 1,000 after a range can be a cell, and then so can the $5.
                *(
                    (
                        f"{header}\n$5,000-$7,000,100-1,000,$5,250",
                        "Total $5",
                        "Count 250",
                    )
                    for header in ("a,b,c", "a, b, c")
                ),
                # The end of a range can be a price, and its 500 a field.
                *(
                    (f"{header}\n{row},10,20", f"Total ${digit}", "Count 500")
                    for header in ("range,count,note", "range, count, note")
                    for row, digit in (
                        ("100-$2,500", 2),
                        ("100-USD 2,500", 2),
                        ("$100-$2,500", 2),
                        ("10-$2,500", 2),
                        ("10-Rs. 2,500", 2),
                        ("Total 10 USD - $2,500", 2),
                        ("1,000-$2,500", 2),
                        ("1,000-USD 2,500", 2),
                        ("Total 5,000-$2,500", 2),
                        ("Total 5,000-USD 2,500", 2),
                        ("$5,000-$7,500", 7),
                        ("$5,000 $7,500", 7),
                    )
                ),
                *(
                    (
                        f"range,count,note\n100-$2,500,{rest}",
                        "Total $2",
                        "Count 500",
                    )
                    for rest in ("ok,done", "Paris,France")
                ),
                ("a, b, c\n1,000-$2,000,10,20", "Total $2"),
                ("a, b, c\n1,000-$2,000,1,000-2,500", "Total $2"),
                ("a, b\n1,000 - 2,500", "Step 1 failed"),
                ("Paris, France\n1,000-$2,500", "Step 1 failed"),
                ("a, b\nx,101,000 USD - $7,000", "Order 101"),
                ("a,b\n18,000,000.50 USD - $7,000", "Step 7 failed"),
                ("a,b\n101,000 USD - $7,000", "Step 7 failed"),
                ("a,b\n101,000.50 USD - $7,000", "Step 7 failed"),
                ("a, b\n101,000 frames, 7", "Order 101"),
                # A price does not join only some of its groups.
                ("a, b, c\n$3,000,000.50,Total 5,000", "Total $3"),
                ("a, b, c\n$5,000,000.50,Total 2,000", "Total $5"),
                ("a, b, c\n$5,000,000.50,$2,000-2,500", "Total $5"),
                ("a, b, c\n5,000,$3,000,250,000.50", "Total $3"),
                ("a, b, c\n$5,000,101,000.50", "Total $5"),
                ("a, b, c\n$5,000,101,000,250 USD", "Total $5"),
                (
                    "a, b, c\n$5,000,250,$2,000,000.50",
                    "Total $5",
                    "Total $2",
                ),
                # If that leaves too many cells, each field can be one too.
                *(
                    (row, "Total $5", "Order 101")
                    for row in (
                        "a, b, c, d, e\nAnn,36,101,Paris,$5,000,000.50",
                        "a, b, c\n$1,234,567.89,USD 5,000,101",
                    )
                ),
                # A currency code can be next to the number.
                ("USD5,000", "Paid 5,000", "Total $5,000"),
                ("XCG5,000", "Paid 5,000"),
                ("CHF5,250.00", "Paid 5,250"),
                ("Paid USD42.50", "Observed 42.5"),
                (
                    "order_id, amount, total\n101,000,USD5,000",
                    "Paid 5,000",
                    "Total $5,000",
                ),
                # Any quotes around key='.500' can also be marks in the text.
                ('a="pipe 6" and b="key=\'.500\'"', "Paid $500"),
                ("cfg=\"key='.500' in 6\"", "Paid $500"),
                ("the users' b='key=\".500\"'", "Paid $500"),
                ("a='foo `x=\".500\" y`'", "Paid $500"),
                ("k='foo=\"bar\".500'", "Expected 0.5"),
                ("k='foo=\"bar\".500)'", "Expected 0.5"),
                ("a='key:\".500\"'", "Paid $500"),
                ("Use 'x=\".500\"' ok", "Paid $500"),
                ("Use 'a=\"b=`.500`\"' ok", "Paid $500"),
                ("a='(key:\".500\")'", "Paid $500"),
                ('a="key:`.500`"', "Paid $500"),
                ("Use \"x='.500'\" ok", "Paid $500"),
                ('Use "x=`.500`" ok', "Paid $500"),
                ("Use '(x=\".500\")' ok", "Paid $500"),
                ("Use \"a='x=`.500`'\" ok", "Paid $500"),
                ("k='(foo=\"bar\".500)'", "Expected 0.5"),
                ('k="foo «bar».500 ok"', "Expected 0.5"),
                # These apostrophes can open a string.
                ("O'key '.500'", "Paid $500"),
                ("O'key, '.500'", "Paid $500"),
                ("NO'Key '.500'", "Paid $500"),
                ("O'KeyId '.500'", "Paid $500"),
                ("DEFAULT's '.500'", "Paid $500"),
            )
            for other in others
            for pair in ((text, other), (other, text))
        ),
        # A prefix price and a suffix price can be separate columns.
        *(
            (row, quote)
            for row in (
                "a,b,c\n$5,101,000,250 USD,100-$2,500",
                "a, b, c\n1.234,56 €,$5,101,000 USD",
                "a, b, c\n85,92,$5,101,000 USD",
            )
            for quote in ("Total $5", "Order 101")
        ),
        ("a,b,c,d\n100-$2,500,ERR500,€5,101,000,250 USD", "Total $5"),
        ("price,range,total\n$5,000-2,101,000 USD", "Total $5"),
        ("price,range,total\n$5,000-2,101,000", "Total $5"),
        ("a,b,c\n-$5,000 -.5,101,000 USD", "Total $5"),
        *(
            (f"a,b\nx,$5,000-$7,000,{end}", "Total $7")
            for end in ("000-2", "000 x5", "000 $9")
        ),
        ("a,b\n36,$5,000 USD - $7,000,000 x5", "Total $7"),
        ('a, b\n"say \\"hi\\", $5,000-2"', "Paid 5,000"),
        ('a,b\n"$5,000-2 \\"net\\""', "Paid 5,000"),
        ("a, b\n$5,250,000US$(net),x", "Count 250"),
        ("a,b\n$5,000.50US$(net),x", "Total $5"),
        *(
            (f"a,b\n$5,000 {end},x", "Total $5")
            for end in (
                "1e+3",
                "1E+3",
                "1e-2",
                "USD - 7 fee",
                "USD —7 fee",
                "$ (7 fee)",
                "Rs. (7 fee)",
                "7 9",
            )
        ),
        ("a,b\n$5,000,250 $(7 fee)", "Total $5"),
        ("a,b\n$5,000,250 7 9", "Total $5"),
        *(
            (f"{header}\n$5,000 {end},x", "Total $5")
            for header in ("a,b", "a, b")
            for end in ("7-9", "7 - 9", "7 1e+3")
        ),
        # The first group of a range can be a field of its own.
        *(
            (row, quote)
            for row in (
                "Order, Amount\n$5,101,000-7,000",
                "Order, Amount\n$5,101,000-$7,000",
                "Paris, France\n$5,101,000-$7,000",
                "Order, Amount\n$5,101,000 USD - $7,000",
                "a, b, c\nx,y,$5,101,000-$7,000",
                "a,b\n$5,101,000-$7,000,250",
                "a, b\n$5,101,000-$7,000,250",
                "a,b,c\n$5,101,000-$7,000,250,x",
                "a, b, c\n$5,101,000-$7,000,250 USD,x",
            )
            for quote in ("Total $5", "Order 101")
        ),
        ("Order, Amount\nx,$5,000, 000-$7,000", "Total $5"),
        ("Order, Amount\nx,$5,000, 000-$7,000", "Total $7"),
        # The last 000 can start another range.
        *(
            (f"{header}\n$5,000-$7,000,000-2", "Total $5")
            for header in ("a,b", "a, b", "Order, Amount")
        ),
        ("a, b\n1,000-2,500.50", "Paid 500.50"),
        # The number after a range can end in a unit.
        *(
            (f"a,b\n$5,000-{end},{group},000 USD", f"Count {group}")
            for end in ("1000", "05", "0", "000", "1.2", ".5")
            for group in ("101", "500")
        ),
        # The dot in Rs.2 is not a decimal point.
        *(
            (f"{header}\n100-{unit}2,500,10,20", quote)
            for header in ("a,b,c", "a, b, c")
            for unit in ("Rs.", "RS.", "Fr.", "kr.", "zł.", "руб.", "रु.")
            for quote in ("Count 500", f"Total {unit}2")
        ),
        *(
            (f"{header}\n$5,000-Rs.2,500,x", "Total Rs.2")
            for header in ("a,b", "a, b")
        ),
        *((f"a,b\n100{dash}Rs.2,500,x", "Count 500") for dash in "–—−"),
        ("a,b\n$5,000-USD.2,500,101,000 USD", "Count 500"),
        ("a,b\n100-0.Rs.2,500,x", "Count 500"),
        ("a,b\n100-5 fooRs.2,500,$7,000", "Total $7"),
        ("a,b\n$5,000-$.2,500,x", "Total $5"),
        ("a, b\n101,000 USD,$5,000-.5,500", "Order 101"),
        ("a,b\n100-$.2,000-2,$5,000-$7,000", "Total $5"),
        ("a,b\n$5,000-$7,500,100-200", "Total $5"),
        ("a, b, c\n101,250,000-2,500.50,000", "Count 250"),
        # A complete range does not take the next column.
        *(
            (f"{header}\n{row}", quote)
            for header in ("a,b,c", "a, b, c")
            for row, quote in (
                ("$5,250,000 − $(.75),101,000", "Total $5"),
                ("$5,250,000 — US$(7 fee),101,000", "Count 250"),
                ("$5,250,000 - £(.75),101,000", "Count 250"),
                ("$5,000.50 – $7 USD,101,000", "Total $5"),
            )
        ),
        *(
            (f"{header}\n{row},101,000 USD", "Total $5")
            for header in ("a,b", "a, b")
            for row in ("$5,000 / US$7 USD", "USD 5,000−CA$(-7)")
        ),
        # A short row can hold two prices beside a decimal comma.
        *(
            (f"{header}\n{cell},$5,101,{end}", quote)
            for header in ("a,b,c", "a, b, c")
            for cell in ("1.234,56 €", "85,92")
            for end in ("250 USD", "000,250 USD", "000 US$", "000-$7,000")
            for quote in ("Total $5", "Order 101")
        ),
        *(
            (f"order_id,fee,note\n18,101,000 {unit},$5,250 {unit}", quote)
            for unit in ("US$", "kr.", "USD")
            for quote in ("Count 18", "Count 250")
        ),
        *(
            (f"a,b,c\nx,$2,250,101 {unit}", "Total $2")
            for unit in ("Rs.", "US$")
        ),
        # The comma in a place or a date does not separate fields.
        *(
            (f"a,b\n{text},$5,101,000 USD", quote)
            for text in ("Paris, France", "Jan 1, 2026")
            for quote in ("Total $5", "Order 101")
        ),
        # A range can have a price at its start only, as in $500-1,000.
        *(
            (f"{header}\n{row},$47,120", quote)
            for header in ("price_range,fee,qty", "price_range, fee, qty")
            for row in (
                "$500-1,000",
                "$500–1,000",
                "$1.50 - 1,250",
                "USD 500-1,000",
                "Rs.500-1,000",
                "500 USD-1,000",
            )
            for quote in ("Total $47", "Count 120")
        ),
        *(
            (f"{header}\n5,250 US$,$47,120", quote)
            for header in ("total,fee,qty", "total, fee, qty")
            for quote in ("Total $47", "Count 120")
        ),
        # A date or an identifier is not such a range, so 000 can be a field.
        *(
            (f"a,b\n{text}-1,000,$47,120", quote)
            for text in ("2026-01", "SKU100", "555-0100", "fooUSD 500", "9$5")
            for quote in ("Total $47", "Count 120")
        ),
        *(
            (f"{header}\n{text}-1,000,$47,120", quote)
            for header in ("a,b", "price_range,fee")
            for text in (
                "2026-01-$5",
                "2026-01-USD 5",
                "2026/01/$5",
                "2026–01–$5",
                "kr5",
                "rs5",
                "fr5",
                "Rs500",
                "5US$500",
                "foo$500",
                "ITEM$500",
                "0.USD 500",
                "0.$500",
                "0.-$500",
                "USD.500",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # A country prefix, a period, a space, or a sign can be in the price.
        *(
            (f"price_range,fee,qty\n{price}-1,000,$47,120", quote)
            for price in (
                "US$500",
                "CA$500",
                "USD$500",
                "kr.5",
                "Rs 500",
                "-$500",
                "$.50",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # The letters right after the digits may not belong to the $.
        *(
            (f"{header}\n{row}", "Total $1")
            for header in ("a,b", "a, b", "Paris, France")
            for row in (
                "$5,250,000US$,$1,234,567.89",
                "$1,234,567.89,$5,101,000US$",
                "$5,000US$,$1,234",
                "101,000US$,$1,234",
                "$5,000US$(net),$1,234",
                "$5,250,000US$(net),$1,234,567.89",
            )
        ),
        *(
            (f"{header}\n{row}", "Total $5")
            for header in ("a,b", "a, b", "Order, Amount")
            for row in (
                "$5,000US$,x",
                "$5,000US$ net,x",
                "$5,250US$,x",
                "$5,000US$,000-2",
                "$5,000US$,000-.5",
                "$5,000US$,1,234 USD",
                "$5,000US$,1,234 Rs.",
                "$5,250,000US$,101,000 USD",
                "$5,250,000US$,101,000€",
                "$5,000foo$,x",
                "$5,000 foo$,x",
            )
        ),
        ("a,b\n$5,000,250foo$,x", "Count 250"),
        *(
            (
                f"a, b, c\n000 7-9,000{unit},$5,000 USD - (7 fee),000-$2,000",
                "Total $2",
            )
            for unit in ("US$", "foo$")
        ),
        # Text right after the dot is not part of a unit such as USD.
        *(
            (f"{header}\n$5,000 USD.{end},x", "Total $5")
            for header in ("a,b", "a, b")
            for end in ("x5", "foo", ".")
        ),
        *(
            (
                f"{header}\n100-$2,500,$1,234,567.89,$5,250,000US$",
                "Total $1",
            )
            for header in ("a,b,c", "a, b, c")
        ),
        # A second number can have a sign, a fraction or an exponent.
        *(
            (f"{header}\n$5,000{end}", "Total $5")
            for header in ("a,b", "a, b")
            for end in (
                " $ (-7 fee),x",
                ",250 $(-7 fee)",
                ",250 Rs. (-7 fee)",
                ",250 Rs. (7 fee)",
                ",250 USD —7 fee",
                ",250 USD — 7 fee",
                ",250 USD - (7 fee)",
                " USD - (7 fee),x",
                " USD — (7 fee),x",
                " 1e–2,x",
                " 7 -9,x",
                " 7 .5,x",
                ",250 7 1e+3",
                ",250 7 -9",
                ",250 7 .5",
            )
        ),
        # The end of a range can be a decimal, or digits and a unit.
        *(
            (f"{header}\n$5,000-$7.5,000", "Total $5")
            for header in ("a,b", "a, b")
        ),
        # The quoted cell can hold JSON or a line break.
        *(
            (f"{header}\n{json.dumps(cell)}", "Paid 5,000")
            for header in ("a,b", "a, b")
            for cell in (
                '["$5,000-2"]',
                '{"a": "$5,000-2"}',
                "$5,000-2\n",
                "$5,000-2\nok",
                "ok\r\n$5,000-2",
                'say "hi", $5,000-2\ndone',
            )
        ),
        # The dot after a code starts a decimal, but the one in ₹.2 does not.
        *(
            (f"{header}\n100-{code}.2,{group},$47,120", quote)
            for header in ("price_range,fee", "Order, Amount")
            for code in ("USD", "EUR", "GBP")
            for group in ("000", "500")
            for quote in ("Total $47", "Count 120")
        ),
        ("a,b\n100-USD.2,000-2,$5,000-$7,000", "Total $5"),
        *(
            (f"{header}\n100-{sign}.2,500,$47,120", quote)
            for header in ("a,b,c", "a, b, c")
            for sign in "₹₨"
            for quote in ("Total $47", "Count 120")
        ),
        # The 75 in ₹.75 can be cents too.
        *(
            (f"{header}\n100-{sign}.75,{group},$47,120", "Total $47")
            for header, sign, group in (
                ("a,b", "₹", "100"),
                ("a,b", "₨", "000"),
                ("a,b,c", "₨", "100"),
            )
        ),
        # The price at the start of a range can end in its currency, or have a
        # sign after it.
        *(
            (f"{header}\n{row},$47,120", quote)
            for header in ("price_range,fee,qty", "price_range, fee, qty")
            for row in (
                "50€-1,000",
                "50£-1,000",
                "5000€-1,000",
                "50.5€-1,000",
                ".50€-1,000",
                "50 USD–1,000",
                "1.50 USD – 1,250",
                "$50 USD–1,000",
                "50 US$–1,000",
                "50 Rs.–1,000",
                "50 USD.-1,000",
                "$-500-1,000",
                "$+500-1,000",
                "US$-500-1,000",
                "USD -500-1,000",
                "Rs.-500-1,000",
                "kr. −500-1,000",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # The comma before a range with a currency name separates columns too.
        *(
            (f"{header}\n{lead},{start}1,000,$47,120", quote)
            for header, lead in (("a, b", "x"), ("Order, Amount", "Main St"))
            for start in (
                "50 USD–",
                "USD 500-",
                "Rs.-500-",
                "(500 USD)-",
                "50–US$",
                "50 Rs−kr ",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # Before a cell that is not a range of prices, it can be part of text.
        *(
            (f"{header}\nx,{text},$47,120", quote)
            for header in ("a, b, c", "fee, x, y")
            for text in (
                "100-USD.2",
                "100-EUR.2",
                "10-US$.2",
                "foo 100-$.2",
                "100-kr2",
                "100-Rs2",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # The 000 of a range needs room before the next price takes it.
        *(
            (f"{header}\n{start}1,000,$47,000", "Total $47")
            for header in ("a,b,c", "a, b, c")
            for start in (
                "50€-",
                "50 USD–",
                "50 US$-",
                "50 Rs.-",
                "$50-",
                "10-$",
                "500€-",
                "500 USD-",
                "500 USD–",
                "500 US$-",
                "500 Rs.-",
            )
        ),
        *(
            (f"{header}\n{row},000,$47,000", "Total $47")
            for header, row in (
                ("a,b,c", "100-₹.2"),
                ("a, b, c", "100-₨.2"),
                ("a,b,c,d", "x,500 USD-1"),
            )
        ),
        # These rows can be divided in other ways too, so a range is not clear.
        *(
            (f"{header}\n{row}", quote)
            for header, row, quote in (
                ("a,b", "$1,250-$2,500", "Total $1"),
                ("a,b,c", "x,$1,250-$2,500", "Count 500"),
                ("a, b", "x,$1,250-$2,500", "Total $1"),
                ("a,b,c", "85,92,$1,250-$2,500", "Total $1"),
                ("a,b,c", "1.234,56 €,$1,250-$2,500", "Count 250"),
                ("a,b,c", "101,250,$1,250-$2,500", "Order 101"),
                ("a,b", "x,$1,250-$2,500,750", "Count 750"),
                ("a,b", "x,$0,250-$2,500", "Count 250"),
                ("a,b", "x,1,250US$-2,500US$", "Count 250"),
                ("a,b", "x,1,250-2,500", "Step 1 failed"),
                ("a,b", "x,$1,250-$2,500-$3,500", "Total $1"),
                ("a,b,c", "Paris, France,$1,250-$2,500", "Total $1"),
                ("a,b,c", '"x,250",$1,250-$2,500', "Total $1"),
                # Two currencies, or one on different sides of the numbers.
                *(
                    ("a,b", f"x,{amount}", "Count 500")
                    for amount in (
                        "$1,250 USD-€2,500 USD",
                        "$1,250 EUR-2,500 EUR",
                        "€1,250$-$2,500",
                        "$1,250€-€2,500",
                        "$1,250USD-€2,500USD",
                        "$1,250 USD-2,500 USD",
                        "$1,250 USD-$2,500 USD",
                        "$1,250-2,500$",
                        "1,250€-€2,500",
                    )
                ),
                ("a,b", "x,$1,250 USD-€2,500 USD", "Count 250"),
                ("a,b", "x,€1,250 USD-1,500 USD", "Count 250"),
                # The first number may not be a price.
                *(
                    ("a,b", f"x,{start}2,500{unit}", "Count 500")
                    for start, unit in (
                        ("100-", " USD"),
                        ("100-", "€"),
                        ("1/", " USD"),
                        ("01/", "€"),
                        ("00-", " USD"),
                        ("0-", " USD"),
                        ("$0-", ""),
                    )
                ),
                *(
                    ("a,b", f"x,{start}1,250 USD", "Count 250")
                    for start in ("10/", "2026/", "000-")
                ),
                ("a,b", "50-1,000 USD,$47,000", "Total $47"),
                # Letters right after a number can be part of an identifier.
                *(
                    ("a,b", f"x,1,250-2,500{unit}", "Count 500")
                    for unit in ("fr", "kr", "rs", "USD", " USD.")
                ),
                # The last three digits can start a price such as 500,50 €.
                *(
                    ("a,b", f"{row},500,50{unit}", quote)
                    for row, quote in (
                        ("$100-$200", "Total $200"),
                        ("$100-$200", "Count 500"),
                        ("$1-$2", "Total $2"),
                        ("100€-200", "Count 500"),
                    )
                    for unit in (" €", "€", " USD", "")
                ),
                *(
                    ("a,b,c", f"{price},99 €,$1,250-2,500", quote)
                    for price, quote in (
                        ("$500,250", "Total $500"),
                        ("$500,250", "Count 250"),
                        ("$1,250,500", "Count 500"),
                    )
                ),
                *(
                    ("a,b,c,d", "$500-$1,250,50€-1,000,$47,250,99 €", quote)
                    for quote in ("Total $47", "Count 250")
                ),
                # They can also be a field if another comma is part of text.
                *(
                    ("a,b,c", row, quote)
                    for row in (
                        "Smith,Jr.,$100-$200,250",
                        "$100-$200,250,Smith,Jr.",
                    )
                    for quote in ("Total $200", "Count 250")
                ),
                ("a,b,c", "Smith,Jr.,100€-200,250", "Count 250"),
                ("a,b,c", "Smith,Jr.,1,250 USD-2,500 USD", "Count 250"),
                ("a,b,c,d", "Smith,Jr.,$100,250,$1,250-$2,500", "Count 250"),
                *(
                    ("a,b,c,d", f"Smith,Jr.,{price},$1,250-$2,500", quote)
                    for price, quote in (
                        ("$100,250", "Total $100"),
                        ("$100,350", "Total $100"),
                        ("$100,350", "Count 350"),
                        ("$100,350,000", "Total $100"),
                        ("$47,250,000", "Total $47"),
                    )
                ),
                # The same without a complete range.
                *(
                    ("a, b, c", f"{row},250,99 €", "Count 250")
                    for row in (
                        "50€-1,000,$47,120",
                        "$-500-1,000,$47,120",
                        "100-₹.2,500,$47",
                    )
                ),
                *(
                    ("a, b, c", f"100-₹.2,500,$47,250,{end}", "Total $47")
                    for end in ("99 €", "99€", "99 USD", "92")
                ),
                ("a,b,c", "($500)-1,000,$47,120,250,99 €", "Count 250"),
                ("a,b", "$47,250,99 €", "Total $47"),
                ("a,b", "$47,250,99 €", "Count 250"),
                # Both readings of a row with a complete range count.
                *(
                    ("a,b,c", "$5,000,250,99 €,$500-1,000", quote)
                    for quote in ("Paid 1,000", "Count 250")
                ),
            )
        ),
        # The 500 after such a range can be a field.
        ("a,b\n$500-1,000,50 USD-1,000,500", "Paid 500"),
        ('"a","b"\nUS$500-1,000,50 USD-1,000,500', "Paid 500"),
        ("a,b\n500 USD-1,000,250,x", "Count 250"),
        *(
            (f"{header}\n$500-1,000,50 {unit}1,000,500", "Paid 500")
            for header in ("a,b", "a, b")
            for unit in ("€-", "US$-", "Rs.-", "USD − ")
        ),
        # Without a clear price at the start, it may not be a range.
        *(
            (f"{header}\n{text}-1,000,$47,120", quote)
            for header in ("a,b", "a,b,c")
            for text in (
                "2026-01-50 USD",
                "SKU50 USD",
                "1.2.50 USD",
                "foo$50 USD",
                "50foo$",
                "50.USD",
            )
            for quote in ("Total $47", "Count 120")
        ),
        *(
            (f"a,b\n{text}-1,000,$47,120", quote)
            for text in (
                "2026-01-50€",
                "2026-01-$50€",
                "SKU50€",
                "50 USD.2",
                "50 USD..",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # Parentheses or a sign do not make the price in such a start clear. In
        # USD-500 or kr-5 the letters can belong to an identifier.
        *(
            (f"a,b\n{text}-1,000,$47,120", quote)
            for text in (
                "2026-01-($500)",
                "2026-01-(500 USD)",
                "foo($500)",
                "0.($500)",
                "(max $500)",
                "$500)",
                "50 USD)",
                "$(500",
                "$(((-500)",
                "$---500",
                "+-$-500",
                "fr-5",
                "kr(5)",
                "Rs-500",
                "USD-500",
                "USD(500)",
                "TOP-10",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # The currency in foo$5 or 0.$5 may not start a price.
        *(
            (f"{header}\n{text}5,250,x", "Count 250")
            for header in ("a,b", "a, b")
            for text in (
                "foo$",
                "ITEM$",
                "5US$",
                "0.$",
                "0.USD ",
                "0.Rs.",
                "foo.Rs.",
                "0.₹",
            )
        ),
        *(
            (f"a,b\n{start}-0.Rs.2,500,x", "Count 500")
            for start in ("10", "1000")
        ),
        ("a,b\n$5,000-foo.Rs.2,000,x", "Total $5"),
        ("a,b,c\r\n5,250 US$,0.Rs.5,250,Paris, France", "Count 250"),
        *(
            (f"{header}\n{text}5,000,$47,120", quote)
            for header in ("a,b", "a,b,c")
            for text in ("foo$", "0.$", "0.Rs.")
            for quote in ("Total $47", "Count 120")
        ),
        ("a,b\n100-foo$2,500,$47,120", "Total $47"),
        # A dot can follow the sign in a second number. And a range that cannot
        # join leaves its first field in the row.
        ("a,b\n$5,000 7-.5,x", "Total $5"),
        (
            "a,b,c\n$1,000-$2,000,$5,000-$7,000,000-2,100-200",
            "Total $1",
        ),
        # A row with one range can have another column after the range.
        *(
            (f"{header}\n$5,000-{end}", "Total $5")
            for header, end in (
                ("Order, Amount", "2,101,000 USD"),
                ("Order, Amount", "2,101,000"),
                ("Paris, France", "2,101,000 USD"),
                ("Paris, France", "7,500 items"),
                ("Paris, France", "7,500abc"),
                ("Paris, France", "7,000.50"),
            )
        ),
        ("a, b, c\n101,000-2,250,000 USD", "Order 101"),
        ("a, b\n1,000-2,500 items", "Step 1 failed"),
        ("a, b\n1,000-2,500 items", "Count 1 row"),
        *(
            (f"{header}\n$5,000-1000{unit},101,000 USD", "Order 101")
            for header in ("a,b", "a, b")
            for unit in (" USD", "€", " US$", " mm", " items")
        ),
        # A second number can follow any currency, a slash or a parenthesis.
        *(
            (f"a,b\n$5,000{end}", "Total $5")
            for end in (
                ",250 US$ $7 fee",
                ",250 CA$ €7 fee",
                ",250 US$ USD 7",
                ",250 US$ x5",
                ",250 Rs. x5",
                ",250 USD (-7 fee)",
                ",250 USD / 7 fee",
                " USD (-7 fee),x",
                " USD (+7 fee),x",
                " USD / 7 fee,x",
                " USD / 7 days,x",
                " US$ / (7 fee),x",
                " USD - (-7 fee),x",
                " USD / -7 fee,x",
                " USD / +7 fee,x",
                " USD - -7 fee,x",
                " USD – - 7 fee,x",
            )
        ),
        # Any letters can come before a sign, as in item$.
        *(
            (f"a,b\n$5,000{end}", "Total $5")
            for end in (".50item$,x", " item$,x", ".50 item$,x", " ITEM€,x")
        ),
        ("a,b\n$5,250,000.50item$,$1,234,567.89", "Total $1"),
        ("a,b\n5,000é$,$47,120", "Count 120"),
        # A price at either end of a range can have such a currency,
        # parentheses or a slash.
        *(
            (f"a,b,c\n10 {unit}-$2,500,10,20", "Count 500")
            for unit in ("US$", "CA$", "Rs.", "USD.")
        ),
        *(
            (f"price_range,fee,qty\n{start}1,000,$47,120", quote)
            for start in (
                "($500)-",
                "$(500)-",
                "(USD 500)-",
                "(-$500)-",
                "$(-500)-",
                "( 500 USD ) - ",
                "$500/",
                "50 USD / ",
            )
            for quote in ("Total $47", "Count 120")
        ),
        # The quote in 6" can be an inch mark or end a label.
        *(
            (f"{header}\n{json.dumps(text)}", quote)
            for header in ("a,b", "Paris, France")
            for text, quote in (
                ('len 6".500,000-2', "Paid 500,000"),
                ('pipe 6".500,000-2', "Paid 500,000"),
                ('size 6".250,000-2', "Paid 250,000"),
                ('pipe 6".75,100', "Expected 0.75"),
            )
        ),
        # It can do so in a longer table too, so both readings stay.
        *(
            (f"{header}\n{json.dumps(text)}", quote)
            for header in ("a,b", "a, b", "Paris, France")
            for text, quote in (
                ('x,y\n"pipe 6".75,100', "Expected 0.75"),
                ('x,y\n"pipe 6" and "rate".75,100', "Expected 0.75"),
                ('x,y\n"pipe 6".500,000', "Expected 0.5"),
            )
        ),
        # In 500USD-1,000 the letters can be a part number. The dots in $.-500
        # and 50€. are not part of a price, and 0 and 01 are not prices.
        *(
            (f"a, b, c\nx,500{unit}-1,000,$47,120", "Total $47")
            for unit in ("USD", "TOP", "ALL", "kr", "fr", "rs")
        ),
        *(
            (f"price_range,fee\n{start}-1,000,$47,120", "Total $47")
            for start in (
                "$.-500",
                "$.+500",
                "$.(500)",
                "50€.",
                "01€",
                "00€",
                "0€",
                "$0",
                "$01",
                "USD 0",
                "USD 01",
            )
        ),
        # A slash or a plus can come before the second number too.
        *(
            (f"a,b,c\n{start}/$2,500,10,20", "Count 500")
            for start in ("10", "10 US$", "10 USD", "1.5")
        ),
        ("a,b\n$500-1,000,50 USD+1,000,500", "Paid 500"),
        ("a,b\n500 USD-(1,000,250,x", "Count 250"),
        # A last comma in a price can separate two cells, so each field counts.
        *(
            (f"{header}\n{row}", quote)
            for columns, row, quotes in (
                (
                    "name,price_range,qty",
                    "Smith,Jr.,$100-$200,250",
                    ("Total $200", "Count 250"),
                ),
                (
                    "name,price_range,qty",
                    "Smith,Jr.,$100-$200,250,",
                    ("Total $200", "Count 250"),
                ),
                (
                    "name,price_range,qty,note",
                    "Smith,Jr.,$100-$200,250,",
                    ("Total $200", "Count 250"),
                ),
                (
                    "price_range,fee",
                    "€100-€200,500,50 €",
                    ("Total €200", "Count 500"),
                ),
                (
                    "price_range,fee,amount",
                    "50€-1,000,€47,250,99 €",
                    ("Total €47", "Count 250"),
                ),
            )
            for header in (columns, columns.replace(",", ", "))
            for quote in quotes
        ),
        # The 100 is a column here, but a header with spaces can be prose, so
        # the line is also read as text.
        *(
            (f"item, amount, qty\nannual,$1,250-$2,500,{count}", quote)
            for count in ("100", "750")
            for quote in (f"Count {count}", "Count 250", "Step 1 failed")
        ),
        # Without spaces, only the whole prices and the last column count. But
        # in these rows, other commas could separate the columns too.
        *(
            (f"{header}\n{row}", quote)
            for header, row, quotes in (
                (
                    "item,amount,qty",
                    "annual,$1,250-$2,500,100",
                    ("Count 100", "Paid 1,250", "Paid 2,500"),
                ),
                ("a,b,c", "annual,$1,250-$2,500,750", ("Count 750",)),
                ("a,b,c", "annual,$1-$2,500,100", ("Total $2", "Count 500")),
                (
                    "a,b,c,d",
                    "Smith,Jr.,$1,250-$2,500,100",
                    ("Total $1", "Count 250", "Count 100"),
                ),
                (
                    "a,b,c,d",
                    "annual,$1,250-$2,500,100,200",
                    ("Total $1", "Count 100", "Count 200"),
                ),
                (
                    "a,b,c,d",
                    "annual,$47,250,$1,250-$2,500,100",
                    ("Total $47", "Count 250"),
                ),
                *(
                    ("a,b,c", row, quotes)
                    for price, quotes in (
                        ("$47,250,000", ("Total $47",)),
                        ("$47,350,000", ("Total $47", "Count 350")),
                        ("$47,350,000,000", ("Total $47",)),
                        ("$47,350,000.50", ("Total $47",)),
                        ("$47,350,200", ("Total $47", "Count 350")),
                        ("$1,250,000", ("Total $1",)),
                        ("$5,250,000-$7,500,000", ("Total $5",)),
                    )
                    for row in (
                        f"$1,250-$2,500,100,{price}",
                        f"{price},$1,250-$2,500,100",
                    )
                ),
                ("a,b,c", "€1,250-€2,500,100,€47,250,000", ("Total €47",)),
                ("a,b,c,d", "x,$1,250-$2,500,100,50 €", ("Count 100",)),
                (
                    "a,b,c",
                    "annual,$900,000-$1,250,500",
                    ("Total $900", "Count 500", "Paid 1,250,500"),
                ),
                (
                    "a,b,c",
                    "annual,$1,250-$2,500,000",
                    ("Total $2", "Paid 2,500,000"),
                ),
            )
            for quote in quotes
        ),
        # A hyphen between two digits can be part of an identifier, but an en
        # dash cannot, and neither can a hyphen next to a space or a currency.
        *(
            (reference, "Paid 100")
            for reference in ("50–100", "$50–100", "50 - 100", "$50-$100")
        ),
        ("Order 101", "a, b, c\n1,2,SKU101,000"),
        ("Order 101", "a, b, c\nSKU101,000,$5,000"),
        ("Rated by O'Brien", "See rated by O'Brien"),
    ],
)
def test_private_amount_after_punctuation(reference, quote):
  example = _example(
      session=Session().start().tool("run_code", {}, quote),
      step=1,
      quote=quote,
      reference_answer=reference,
  )
  raw, md = build_evidence_packet([example], title=quote, test_steps=quote)
  packet = json.loads(raw)
  assert packet["examples"][0]["quote"] == "withheld"
  assert packet["issue"]["title"] == "withheld"
  assert packet["fix"]["test_steps"] == "withheld"
  assert quote not in raw + md


@pytest.mark.parametrize(
    ("reference", "amount", "other"),
    [
        (".75", "Expected 0.75", "Check 75 rows"),
        (".75", 'Field "a(1)"..75', "Read 12.76 mm"),
        (".05", "Expected 0.05", "Check 5 rows"),
        (0.05, "Paid $.05", "Time 10:05"),
        (".50", "Threshold 0.50", "Check 50 rows"),
        (".5 mm", "Observed 0.5 mm", "Read 5 files"),
        ("0.85", "Observed .85", "Check 85 rows"),
        (0.5, "Observed .5", "Check fig.5"),
        (0.5, "Observed (.5)", "Check col_.5"),
        (0.5, "Threshold=.5", "Check 1e2.5"),
        (0.75, "Observed .75", "Rows 1..75"),
        ("0.75", "Observed .75", "Wait...75 rows"),
        ("0.75", "Observed .75", "Wait . . .75 rows"),
        ("0.1", "Observed .1", "Version .1.2"),
        ("1,234.50", "Paid 1,234.50", "Step 1 failed at 234.50"),
        ("5,000", "Read 5,000 entries", "Read 5 files"),
        ("Paid ₹.500", "Total 500 USD", "Expected 0.5"),
        ("कुल रु.500 भुगतान", "Total 500 USD", "Expected 0.5"),
        ("0.50", "Expected .5", "Paid ₹.500"),
        ("0.50", "Expected .5", 'Field "total".500'),
        ("0.50", "Expected .5", "कुल रु.500 भुगतान"),
        ("Paid 75,100", "Total 75,100", 'Values ".75,100"'),
        ("Paid 75,100", "Total 75,100", "Values 1,.75,100"),
        ("Paid 75,100", "Total 75,100", "Values .75,100"),
        (".75,100-200", "Expected 0.75", "Paid 75,100"),
        (".75,100_id", "Expected 0.75", "Paid 75,100"),
        ("day,rain\n.75,100", "Expected 0.75", "Paid 75,100"),
        ('Returned r".75,100"', "Expected 0.75", "Paid 75,100"),
        # A byte order mark is not text before the quote.
        *(
            case
            for mark in ("\ufeff", "\ufeff\ufeff")
            for case in (
                (f"{mark}'.75'", "Expected 0.75", "Check 75 rows"),
                (f'{mark}".75,100"', "Expected 0.75", "Paid 75,100"),
            )
        ),
        ("0.50", "Expected .5", "Paid ₹.5000"),
        ("0.50", "Expected .5", "Paid ₹.5,000"),
        ("0.50", "Expected .5", "Paid ₹.5,500 USD"),
        ("0 mm", "Read 0.0 mm", "Read 5,000.00 mm"),
        ("0 mm", "Read 0.0 mm", "Total 5,000.00"),
        ("day,rain\n.75,500.00", "Read 500.0", "Total 75,500"),
        ("day,rain\n.75,500", "Read 500.0", "Total 75,500.00"),
        ("Paid ₹.75,100.00", "Total 75,100", "Expected 0.75"),
        ("0.75", "Expected .75", "Paid ₹.75,100.00"),
        ("75 mm", "Read 75.0 mm", 'a: "x:", b: ".75"'),
        ("75 mm", "Read 75.0 mm", 'Field "a:" r".75"'),
        ("75 mm", "Read 75.0 mm", "Compare “baseline” vs “.75”"),
        (
            "low,high\r\n$1,500 mm\r\n$2,600 mm",
            "Read 500.0 mm",
            "Total 1,500 mm",
        ),
        (
            '{"csv":"day,rain\\n.75,500"}\n{"other":"ok"}',
            "Read 500.0",
            "Total 75,500",
        ),
        (
            '{"csv":"day,rain\\n.75,500"}\n{"other":"ok"}',
            "Read 0.75",
            "Check 75 rows",
        ),
        ([".75 mm"], "Read 0.75", "Check 75 rows"),
        ('Values [".75 mm"]', "Read 0.75", "Check 75 rows"),
        ('Returned fr".75 mm"', "Read 0.75", "Check 75 rows"),
        ({"csv": "day,rain\n.75,500"}, "Read 500.0", "Total 75,500"),
        ({"csv": "low,high\n$1,500 mm"}, "Read 500.0 mm", "Total 1,500 mm"),
        ('id,note\nA,"42\n50 mm"', "Read 50.0 mm", "Observed 4250"),
        ("rate,total\n1,2\n.75,123,456", "Paid 123,456", "Step 123 failed"),
        ("Paid ₹.5,000", "Total 5,000", "Expected 0.5"),
        ("Paid ₹.5,100", "Total 5,100", "Check 100 rows"),
        ("Paid ₹.5,000.25", "Total 5,000.25", "Expected 0.25"),
        ("day,rain\n1,500 mm", "Read 500.0 mm", "Read 3 files"),
        ("low,high\n$1,500 mm", "Read 500.0 mm", "Total 1,500 mm"),
        ("Paid ₹.5,000", "Total 5,000 mm", "Read 5 files"),
        ('Returned r".75"', "Expected 0.75", "Read 75 files"),
        (".75 mm", "Expected 0.75", "Invoice No.75"),
        ("Range 1-.5", "Observed 0.5", "Step 1 failed"),
        ("day,rain\n1,.75", "Observed 0.75", "Step 2 failed"),
        ("day,rain\n1,42.5", "Observed 42.50", "Step 2 failed"),
        ("day,rain,wind\n1,42.5,7", "Observed 42.50", "Step 2 failed"),
        ("day,rain\n1,1234.50", "Observed 1234.5", "Step 2 failed"),
        ({"rain": ".75"}, "Observed 0.75", "Check 75 rows"),
        ([".1"], "Observed 0.1", "Step 1 failed"),
        ("$1,234.50", "Paid 1,234.50", "Check 234.50"),
        ("5,000 mm", "Read 5,000 entries", "Read 5 files"),
        ("5 mm", "Read 5.0 mm", "Read 5,000 mm"),
        ("5 mm", "Read 5.0 mm", "Read 5,000 mm."),
        ("5 mm", "Read 5.0 mm", "Read 5,000 mm today"),
        ({"width": "5 mm "}, "Read 5.0 mm", "Read 5,000 mm today"),
        ("day,rain\nMon,5 mm\nTue,7 mm", "Read 5.0 mm", "Read 5,000 mm today"),
        ("day,rain\nTue,7 mm\nMon,5 mm", "Read 5.0 mm", "Read 5,000 mm today"),
        ("day,rain\nMon,-5 mm\nTue,7 mm", "Read 5.0 mm", "Read 5,000 mm today"),
        ("500 mm", "Read 500.0 mm", "Rate .75,500,000 mm"),
        ("500 mm", "Read 500.0 mm", "2026-11-15,500,000 mm"),
        ('Field "a(1)".75', "Check 75 rows", "Expected 0.75"),
        ("day,rain\n.75,100", "Expected 0.75", "Check 75 rows"),
        ({"total": "1,234.50"}, "Paid 1,234.5", "Step 1 failed"),
        ({"total": "1,234.50"}, "Paid 1,234.5", "Check 234.50"),
        ("Paid 5,000", "Paid 5,000.00", "Read 5 files"),
        ("Paid Rs.5,000", "Total 5,000", "Read 5 files"),
        ('day,rain\nMon,"5,000"', "Total 5,000", "Read 5 files"),
        ("Measured 5,000 mm", "Read 5,000 mm", "Read 5 files"),
        ("Paid 5,000.00", "Total 5,000", "Check 0 errors"),
        ("id_1,234", "Check id_1,234", "Check 234 rows"),
        ("Range 1,000-2,000", "Range 1,000-2,000", "Step 1 failed"),
        ("rate,total\n.75,123,456", "Paid 123,456", "Step 123 failed"),
        ("rate,total\n.75,123,456", "Expected 0.75", "Check 456 rows"),
        ("id_1,234", "Check id_1,234", "Processed 1,234 rows"),
        ({"width": "5 mm"}, "Read 5.0 mm", "Read 5,000 mm today"),
        (["5 mm"], "Read 5.0 mm", "Read 5,000 mm"),
        ('day,rain\n1,"5 mm"', "Read 5.0 mm", "Read 5,000 mm"),
        ("5 mm", "Read 5.0 mm", "Read 5,000 mm2"),
        ("-5 mm", "Read -5.0 mm", "Read 5,000 mm"),
        ("+5 mm", "Read 5.0 mm", "Read 5,000 mm"),
        ('|1|".75"|', "Read 0.75", "Check 75 values"),
        ('x>".05"', "Read 0.05", "Check 5 values"),
        (1234567, "Total 1234567", "Total 1,234,567"),
        ("75 mm", "Read 75.0 mm", "Didn't show '.75'"),
        ("75 mm", "Read 75.0 mm", "Didn’t show ‘.75’"),
        ("75 mm", "Read 75.0 mm", "O'Brien said '.75'"),
        ("They're at '.75'", "Expected 0.75", "Check 75 rows"),
        ("75 mm", "Read 75.0 mm", "Check „note“ vs „.75“"),
        ("75 mm", "Read 75.0 mm", 'Check users\' score ".75"'),
        ("75 mm", "Read 75.0 mm", 'Cut a 6\' pipe at ".75"'),
        ("75 mm", "Read 75.0 mm", "Returned r'.75'"),
        ("75000 mm", "Read 75e3 mm", 'Rate ".75e3" ok'),
        ("75 mm", "Read 75.0 mm", """log='x=".75"'"""),
        ("75 mm", "Read 75.0 mm", """The 'note' has ".75" in it"""),
        # Amounts in JSON come from its values, not from the raw text.
        ("75 mm", "Read 75.0 mm", r'{"a": "say \"hi\"", "b": ".75"}'),
        ("75 mm", "Read 75.0 mm", r'{"msg": "\".75\""}'),
        ("Paid 1,500", "Total 1,500", "[1,500]"),
        ("0.50", "Expected .5", r'{"msg": "Feld \u201etotal\u201c.500"}'),
        ("0.50", "Expected .5", 'Field "कुल रु".500'),
        ("0.50", "Expected .5", 'कुल "रु".500'),
        ("0.50", "Expected .5", "Paid ₨.5,500 USD"),
        ("5 μs", "Read 5.0 μs", "Read 5,000 μs"),
        (
            "low,high\r\n$1,500 mm\r\n$2,600 mm",
            "Read 600.0 mm",
            "Total 1,500 mm",
        ),
        (
            "low,high\r$1,500 mm\r$2,600 mm",
            "Read 500.0 mm",
            "Total 1,500 mm",
        ),
        # Cells that continue an identifier, date, or range stay separate.
        ("sku,code\nid_1,000 USD", "Code id_1,000 USD", "Total 1,000"),
        ("sku,length\nid_12,000 mm", "Code id_12,000 mm", "Total 2,000"),
        ("sku,length\nab1,000 mm", "Code ab1,000 mm", "Total 1,000"),
        ("sku,range\nid_1,500-600", "Range id_1,500-600", "Total 1,500"),
        ("low,range\n$1,000-600", "Range $1,000-600", "Paid $1,000"),
        (
            "date,length\n2026-11-15,000 mm",
            "Due 2026-11-15,000 mm",
            "Total 15,000",
        ),
        (
            "date,range\n2026-11-15,500-600",
            "Due 2026-11-15,500-600",
            "Total 15,500",
        ),
        # Other line separators do not end a CSV row or a JSON record.
        *(
            (f"day,note\n1,foo{sep}Paid $5,000", "Total 5,000", "Read 5 files")
            for sep in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
        ),
        (
            '{"csv":"low,high\\n$1,500 mm","note":"wet\u2028day"}\n{"id":"A"}',
            "Read 500.0 mm",
            "Total 1,500 mm",
        ),
        ('"day,rain\\n.75,500"', "Read 500.0", "Total 75,500"),
        ('"low,high\\n$1,500 mm"', "Read 500.0 mm", "Total 1,500 mm"),
        ("day,rain\n-.75,500", "Read 500.0", "Total 75,500"),
        ("day,rain\nRate .75,500", "Read 500.0", "Total 75,500"),
        ("day,rain\n.75,500", "Observed 500", "Read 500,000 mm"),
        ("day,rain,wind\n.75,500,600", "Observed 500", "Total 75,500"),
        ("day,rain,wind\n.75,500,600 mm", "Total 500,600", "Total 75,500"),
        ("Paris, France\n.75,500,600", "Observed 500", "Total 75,500"),
        ("\ufeffParis, France\n.75,500,600", "Observed 500", "Total 75,500"),
        ("low, high\n$2,500,000", "Total 2,500,000", "Total 1,500,000"),
        ("low, high\n75,100", "Read 75.0 mm", "Rate .75"),
        ('a,b\n1,"500,000-600,000"', "Observed 1.0", "Observed 500"),
        ("75 mm", "Read 75.0 mm", '{"note": "", "rate": ".75"}'),
        ("75 mm", "Read 75.0 mm", """{"sql": "WHERE x = '.75'"}"""),
        ("0.50", "Expected .5", "Feld „total“.500"),
        ("price,qty\n₹.500,100", "Paid $500", "Expected 0.5"),
        (
            'note,length\n"Field ""total"".500","100"""',
            "Paid $500",
            "Expected 0.5",
        ),
        ("75 mm", "Read 75.0 mm", 'Row "rain": ".75%" is dry'),
        # An apostrophe in prose does not make the quotes unclear.
        *(
            ("75 mm", "Read 75.0 mm", text)
            for text in (
                "O'Brien's rate '.75'",
                "O’Brien’s rate ‘.75’",
                "The model's answer '.75'",
                "I'm at '.75'",
                "He's at '.75'",
                "It's at '.75'",
                "We're at '.75'",
                "I'd say '.75'",
                "They've read '.75'",
                "She'll read '.75'",
                "Didn't, didn't. Didn't; didn't! Didn't? Read '.75'",
                "(It didn't) \"It didn't\" “It didn’t” '.75'",
                "Read '.75', it didn't",
                "(O'Brien) O'Neil, O'Hara. O'Dea; O'Shea! O'Toole? '.75'",
                "\"O'Brien\" “O’Brien” read '.75' for O'Brien",
            )
        ),
        # These quotes form complete strings of their own style.
        ("75 mm", "Read 75.0 mm", 'Read u".75" in the “pipe”'),
        ("75 mm", "Read 75.0 mm", "Read „.75” ok"),
        ("75 mm", "Read 75.0 mm", "Read ‚.75‘ ok"),
        ("75 mm", "Read 75.0 mm", "Read ‚.75’ ok"),
        *(
            ("75 mm", "Read 75.0 mm", f'Read {prefix}".75" ok')
            for prefix in ("b", "f", "r", "u", "br", "fr", "rb", "rf")
        ),
        ("75 mm", "Read 75.0 mm", "Use 'pipe 6' at \".75\""),
        ("75 mm", "Read 75.0 mm", '".75,100" ok'),
        ("0.50", "Expected .5", 'Field "the plan".500'),
        ("Paid 75,500", "Total 75,500", '{"csv": "day,rain\\n.75,500"}'),
        ("$75", "Paid 75.0", '{"note": "ok\\n.75"}'),
        (
            "order_id, amount, total\n101,000,€5,250.00",
            "Order ID 101",
            "Step 5 failed",
        ),
        (
            "order_id, amount, total\n101,000,5,000 USD",
            "Order ID 101",
            "Step 5 failed",
        ),
        (
            "order_id, amount, total\n101,000,USD5,000",
            "Order ID 101",
            "Step 5 failed",
        ),
        (
            "order, amount, total\nOrder 101,000,$5,000",
            "Order ID 101",
            "Step 5 failed",
        ),
        ("Paris, France\nTotal €5,000.00", "Read 5,000 mm", "Step 5 failed"),
        (
            "\ufeffParis, France\nTotal €5,000.00",
            "Read 5,000 mm",
            "Step 5 failed",
        ),
        (
            "order_id, amount, note\n101,000,Total 5,000",
            "Read 5,000 mm",
            "Step 5 failed",
        ),
        *(
            (f"Paris, France\n{price}", "Paid 5,000", "Step 5 failed")
            for price in ("€5,000.00", "-€5,000.00", "€ 5,000", "Rs.5,000.00")
        ),
        ("a, b, c\nTotal €5,000,000", "Paid 5,000,000", "Step 5 failed"),
        ("a, b, c, d\n$5,000,000", "Paid 5,000,000", "Step 5 failed"),
        ("a, b, c, d, e\n101,$5,000", "Order ID 101", "Step 5 failed"),
        ("Price, Qty\n$5,000,000", "Paid 5,000,000", "Step 5 failed"),
        # A space after every comma, or a few, can also separate columns.
        *(
            (f"a, b, c\n{row}", "Paid 5,000", "Step 5 failed")
            for row in ("$5,000, Paris, France", " $5,000,ok,x")
        ),
        # The end of a line is not a space before an empty last cell.
        *(
            (f"a,b,c\n$5,000,x,{end}", "Paid 5,000", "Step 5 failed")
            for end in ("", "\n1,2,3", "\r\n1,2,3")
        ),
        ("a, b, c\n18,500,$3,250", "Paid 3,250", "Step 3 failed"),
        ("a,b,c\n$5,250,€7,000", "Paid 5,250", "Step 7 failed"),
        ("a,b\n$5,000,000.00", "Paid 5,000,000", "Step 5 failed"),
        ("Range 1,000-2,500", "In range 1,000-2,500", "Check 1,000 rows"),
        ("AUSD.75", "Check 75 rows", "Read 0.75 mm"),
        # Without a digit after the dot, USD. is not a price.
        ("$.", "Costs in $.", "Costs in USD."),
        ("$.id", "Read from $.id", "Read from ALL.id"),
        ("Paris, France\n5,000,000", "Paid 5,000,000", "Step 5 failed"),
        (
            "order_id, amount, total\n101,000,$5,000",
            "Order ID 101",
            "Step 5 failed",
        ),
        (
            "Paris, France\nTotal €1,000 and €5,000",
            "Paid 5,000",
            "Step 5 failed",
        ),
        (
            "a, b, c, d\nTotal €5,000 mm,000,101,000",
            "Order ID 101",
            "Step 5 failed",
        ),
        ("a, b, c, d\nx,Total €5,000", "Paid 5,000", "Step 5 failed"),
        ("a, b, c\n1.5,000,$5,000", "Read 1.50 mm", "Step 5 failed"),
        # The 000 before a range is not a field either.
        (
            "Paris, France\nRange 1,000-2,500",
            "Range 1,000-2,500",
            "Step 1 failed",
        ),
        ("Paris, France\n1,000-2,000", "Paid 1,000-2,000", "Step 1 failed"),
        ("Paris, France\n1,500,000-2,000", "Paid 1,500,000", "Read 500.0 mm"),
        ("Paris, France\n1,500,100-200", "Read 500.0 mm", "Check 100 rows"),
        (
            "Hello, world\nMeasured 5,000.00 mm",
            "Read 5,000 mm",
            "Step 5 failed",
        ),
        (
            "Paris, France\nTotal €5,000.00 EUR",
            "Paid 5,000.00 EUR",
            "Step 5 failed",
        ),
        ("1,500\n2,500", "Observed 1,500", "Observed 500"),
        ("1,234.5e20", "Paid 1,234.5e20", "Paid 1,234.5e2"),
        # A longer row has room for a complete price.
        *(
            (
                f"order_id, amount, total\n101,000,{price}",
                "Order ID 101",
                "Step 5 failed",
            )
            for price in (
                "£5,250",
                "Rs.5,250",
                "Rs. 5,000",
                "RS. 5,000",
                "RS.5,250",
                "rs 5,250",
                "Fr.5,250",
                "fr.5,250",
                "kr 5,250",
                "Kr 5,250",
                "US$5,250",
                "zł 5,250",
                "руб.5,250",
                "रु.5,250",
                "USD -5,000",
                "USD 5,250",
                "$ +5,000",
                "$ −5,000",
                "($5,250.00)",
                "$(5,250)",
                "-5,000 USD",
                "5,000€",
                "5,000.00 USD",
                "5,250.00€",
                "5,000.50 USD",
                "5,000,000 USD",
                "5,000  USD",
            )
        ),
        (
            "order_id, amount, total\n101,000,1,234,567.89 USD",
            "Order ID 101",
            "Step 1 failed",
        ),
        (
            "order_id, amount, total\n101,000,$5,000,000.50",
            "Order ID 101",
            "Delta 0.5",
        ),
        ("a, b\n5,000 USD,ok", "Paid 5,000", "Step 5 failed"),
        # Each of these rows has room for its complete prices.
        *(
            (row, "Paid 5,000", "Step 5 failed")
            for row in (
                "a,b,c\n$5,000,250,$7,000",
                "a, b, c\n$5,000,101.50,$7,000",
                "a, b, c\n$5,000,Jan 1,2026,x",
                "a, b\n$5,000, Jan 1, 2026,x",
                "a, b, c\n1,000-2,$5,000, Jan 1, 2026",
                "a,b\n$5,000 USD (2 items),x",
                "fee,code,total\n$1,00042,$5,000",
                'a,b\n"$5,000"',
            )
        ),
        *(
            (
                "a, b, c, d\n$5,000,$2,000,1,000-2,500",
                f"Paid {digit},000",
                f"Step {digit} failed",
            )
            for digit in "52"
        ),
        *(
            (f"a, b, c\n1,000-2,{cell},$5,250", "Paid 5,250", "Step 5 failed")
            for cell in ("x", '"500"')
        ),
        # Without a CSV header, each JSON string is separate.
        ('"200"\n".75"', "Delta 0.75", "Check 75 rows"),
        ("price,id,total\n$5,000,101,$2,000", "Order 101", "Step 2 failed"),
        ("a,b,c\n$1234,101,$5,101", "Paid 5,101", "Step 5 failed"),
        ("a,b,c\n$5,250,,", "Paid 5,250", "Step 5 failed"),
        ("a,b\n$5,250,101", "Order ID 101", "Step 5 failed"),
        ("a, b, c\n$5,250,101,$2,300", "Order ID 101", "Step 2 failed"),
        ("a, b, c\n7,$5,250,ok", "Paid 5,250", "Step 5 failed"),
        ("a, b, c\nAnn,Rs.5,250,7", "Paid 5,250", "Step 5 failed"),
        # The next column does not have to be the cents of 250,99 €.
        *(
            (f"{header}\nAnn,$47,250,{end}", "Paid 47,250", "Count 250")
            for header in ("a,b,c", "a, b, c")
            for end in ("7", "12", '"99 €"')
        ),
        ("a, b\n$47,250, 99 €", "Paid 47,250", "Count 250"),
        ("a,b,c\nAnn,Paris,$5,250", "Paid 5,250", "Step 5 failed"),
        ("a, b, c\nAnn, Paris, $5,000", "Paid 5,000", "Step 5 failed"),
        ("a,b,c\nx,$5,100,250,ok", "Paid 5,100,250", "Step 250 failed"),
        (
            "order_id,amount,total\nREF101,000,$5,000",
            "Paid 5,000",
            "Step 5 failed",
        ),
        ("a, b, c\n1,$5,000,000.50", "Paid 5,000", "Step 5 failed"),
        ("a, b\nAnn, Total 5,000", "Paid 5,000", "Step 5 failed"),
        ("a, b, c\nAnn, Paris, Total 5,000", "Paid 5,000", "Step 5 failed"),
        *(
            (row, "Paid 5,250", "Step 5 failed")
            for row in (
                "a, b\n$5,250 USD, x",
                "a, b, c\nAnn, 2026, $5,250",
                "a, b, c\nSKU1, 5000, $5,250",
                "a, b, c\nSKU1, 20000, $5,250",
            )
        ),
        ("Paris, France\nTotal 5,000", "Paid 5,000", "Step 5 failed"),
        (
            "Hello, world\nMeasured 5,000.00 mm.",
            "Read 5,000 mm",
            "Step 5 failed",
        ),
        ("Hello, world\nRead 5,000/day", "Read 5,000 mm", "Step 5 failed"),
        ("Hello, world\nRead 5,000.0mm", "Read 5,000 mm", "Step 5 failed"),
        # This text does not add another amount to the cell.
        *(
            (f"a,b\n$5,000{end},x", "Paid 5,000", "Step 5 failed")
            for end in (
                " (2 items)",
                " USD (2 items)",
                " 2 days ago",
                " - 2 items",
                " (+7%)",
                " and $7",
                ": 2 rooms",
                "(2 items)",
                "[1]",
                ". 7",
                "USD fee",
                " mm",
                " frames",
                " TOPIC",
                " рублей",
            )
        ),
        *(
            (f"{header}\n$5,000,250{end}", "Paid 5,000,250", "Step 5 failed")
            for header in ("a,b", "a, b")
            for end in (" USD (2 items)", " USD fee", "€ mm")
        ),
        *(
            (f"a,b,c\nx,$5,000,{cell}", "Paid 5,000", "Step 5 failed")
            for cell in (
                "202-555-0199",
                "192.168.1.1",
                "100 items",
                "100 frames2",
                "120 m2",
            )
        ),
        ("a,b,c\n101,000 USD 7,$5,000", "Paid 5,000", "Step 5 failed"),
        ("a,b\n$101,250,000_a", "Paid 101,250", "Step 101 failed"),
        ("a,b\n$101,250,000abc", "Paid 101,250", "Step 101 failed"),
        ("a,b\n$101,250,000abc", "Paid 101,250", "Count 250"),
        ("a, b, c\n$5,000 $7, $2,000, x", "Paid 2,000", "Step 2 failed"),
        ("a, b, c\n$5,250-2, $2,000, x", "Paid 2,000", "Step 2 failed"),
        ('a, b\n"$5,250-2"', "Paid 5,250", "Step 5 failed"),
        (
            'Paris, France\n"say \\"hi\\", rate \\".75\\""',
            "Expected 0.75",
            "Check 75 rows",
        ),
        # Both ends of a range are complete prices.
        *(
            (row, "Paid 5,000", "Step 5 failed")
            for row in (
                "Paris, France\n$5,000-$7,000",
                "a, b\nx,$5,000 - $7,000",
                "a, b\nx,$5,000–$7,000",
                "a, b\nx,$5,000 USD - $7,000",
                "a,b,c,d\n$7,000-2,000,x,$5,000",
                "price, order_id\n$5,000-$7,000, 101",
                "size,price\n120x50,$5,000-$7,000",
                "price, size\n$5,000-$7,000, 120x50",
                "price, size\n$5,000, 120x50",
            )
        ),
        ("a, b\nx,$5,000-$7,500", "Paid 7,500", "Step 5 failed"),
        *(
            (row, "Paid 7,000", "Step 7 failed")
            for row in (
                "a, b\nx,$5,000-$7,000",
                "a, b\n$5,000-$7,000,$1,000-$2,000",
                "a, b, c\n$5,000,x,100-$7,000",
                "a, b, c, d\n$5,250,x,100-$7,000",
                "Paris, France\n$5,000 $7,000",
            )
        ),
        ("a,b\n$5,000-$7,000,1,000-2,500", "Paid 5,000", "Step 5 failed"),
        ("a, b\nx,$5,000-$7,000.50", "Paid 7,000.50", "Step 7 failed"),
        ("a, b, c\n100-$2,000,10,20", "Paid 2,000", "Step 2 failed"),
        ("a, b, c\n10-$2,000,10,20", "Paid 2,000", "Step 2 failed"),
        ("a, b, c\n10-$2500,500,$5,250", "Paid 5,250", "Step 5 failed"),
        # The groups of a range explain the extra fields.
        ("a,b,c\n1,000-2,x,$5,250", "Paid 5,250", "Step 5 failed"),
        (
            "a,b,c,d\n$5,000,$2,000,1,000-2,500",
            "Paid 5,000",
            "Step 5 failed",
        ),
        ("a, b\nx,$5,000.50-$7,000", "Paid 5,000.50", "Step 5 failed"),
        ("a,b\n101,000 USD-$7,000", "Paid 7,000", "Step 7 failed"),
        ("a, b\n$5,000,000-$7,000,x", "Paid 5,000,000", "Step 5 failed"),
        ("a, b\n$5,000,000-$7,000,x", "Paid 7,000", "Step 7 failed"),
        ("Paris, France\n$5,000-7,000", "Paid 5,000", "Step 5 failed"),
        ("Paris, France\n$5,000-7,500", "Paid 7,500", "Step 5 failed"),
        ("a, b\n1,000-2,500 USD", "Paid 2,500", "Step 1 failed"),
        ("Order, Amount\n101,000-2,500€", "Paid 2,500", "Order 101"),
        # A date after a price is not a second price.
        ("a,b\n$5,000 2026-01-02,x", "Paid 5,000", "Step 5 failed"),
        # A unit can end in a dot or start with letters.
        *(
            (f"{header}\n{price},x", "Paid 5,000", "Step 5 failed")
            for header in ("a,b", "a, b")
            for price in (
                "5,000 Rs.",
                "5,000 kr.",
                "$5,000 Rs.",
                "$5,000 USD.",
                "$5,000 US$",
                "$5,000,000 US$",
                "CA$5,000,000 CA$",
            )
        ),
        *(
            (f"{header}\nx,$5,000-$7,000 US$", "Paid 7,000", "Step 7 failed")
            for header in ("a,b", "a, b")
        ),
        # A full row leaves no room to divide the price.
        *(
            (f"{header}\n{row}", amount, other)
            for header in ("a,b", "a, b", "Order, Amount")
            for row, amount, other in (
                ("x,$5,101,000 USD", "Paid 5,101,000", "Step 5 failed"),
                ("x,$5,101,000 USD", "Paid 5,101,000", "Order 101"),
                ("£42,250,000€,x", "Paid 42,250,000", "Step 42 failed"),
            )
        ),
        *(
            (f"{header}\n{price},x", "Paid 5,250", "Step 5 failed")
            for header in ("a,b", "a, b")
            for price in ("$5,250 US$", "5,250 Rs.", "$5,250 kr.")
        ),
        *(
            (f"{header}\n100-200,$5,000-$7,500", "Paid 7,500", "Step 5 failed")
            for header in ("a,b", "a, b")
        ),
        # The 100-200 is a field after the 000 of a range.
        *(
            (f"{header}\n{row},100-200", "Paid 5,000", other)
            for header in ("a,b", "a, b", "Order, Amount")
            for row, other in (
                ("$5,000-$7,000", "Step 5 failed"),
                ("$5,000-$7,000,000", "Step 7 failed"),
            )
        ),
        *(
            (f"{header}\n$1,000-$2,000,100-200", "Paid 2,000", other)
            for header in ("price_band,units", "price_band, units")
            for other in ("Step 1 failed", "Step 2 failed")
        ),
        *(
            (f"{header}\nannual,$1,250,000 USD", "Paid 1,250,000", other)
            for header in ("item,amount", "item, amount")
            for other in (
                "Step 1 failed",
                "Audit the first 250 rows",
                "SELECT * FROM t LIMIT 250",
            )
        ),
        *(
            (f"{header}\nannual,$1,250,{end}", f"Paid 1,250,{end[:3]}", other)
            for header in ("item,amount", "item, amount")
            for end in ("500 USD", "000-$2,500,000")
            for other in ("Step 1 failed", "Audit the first 250 rows")
        ),
        ("a,b\nx,$5,000 US$", "Paid 5,000", "Step 5 failed"),
        ("a,b\nfee 5US$,$1,000", "Paid 1,000", "Step 1 failed"),
        # Two complete cells fill the row, so the 47 and the 120 are not fields.
        *(
            (f"{header}\n$500-1,000,$47,120", "Paid 47,120", other)
            for header in ("price_range,fee", "price_range, fee")
            for other in ("Total $47", "Count 120")
        ),
        # The 000-2 can be a field, but the first range is complete.
        *(
            (
                f"{header}\n$1,000-$2,000,$5,000-$7,000,000-2",
                "Total $7",
                other,
            )
            for header in ("a,b", "a, b")
            for other in ("Step 1 failed", "Step 2 failed")
        ),
        *(
            (
                f"{header}\n$1,000-$2,000,$5,000 items 10-$7,000,000-2",
                "Total $7",
                other,
            )
            for header in ("a,b", "a, b")
            for other in ("Step 1 failed", "Step 2 failed")
        ),
        *(
            (f"{header}\n1,000-2,000 mm", "Paid 1,000", "Step 1 failed")
            for header in ("a, b", "Order, Amount")
        ),
        *(
            (
                f"{header}\n250,000,$5,000-$7,000,100-200",
                "Paid 7,000",
                "Step 5 failed",
            )
            for header in ("a,b,c", "a, b, c")
        ),
        ("a,b\nx,101,000 kr.", "Paid 101,000", "Order 101"),
        (
            'Paris, France\n"say \\"hi\\", rate \\".75\\""',
            "Delta 0.75",
            "Check 75 rows",
        ),
        *(
            (f"a,b\n{json.dumps(text)}", "Got 500", "Delta 0.5")
            for text in ('x,y\n"total".500', 'x,y\ndon\'t say "total".500')
        ),
        # A range with one price fills a cell too.
        *(
            (f"{header}\n{row},$47,120", "Paid 47,120", other)
            for header in ("price_range,fee", "price_range, fee")
            for row in (
                "50€-1,000",
                "50 USD-1,000",
                "50 Rs. – 1,000",
                "$-500-1,000",
                "100-₹.2,500",
                "50-₹.2,500",
                "50-₨.2,500",
            )
            for other in ("Total $47", "Count 120")
        ),
        *(
            (f"a, b, c\nx,{start}1,000,$47,120", "Paid 47,120", "Total $47")
            for start in ("50 USD–", "USD 500-", "(500 USD)-")
        ),
        *(
            (f"price_range,fee\n{start}-1,000,$47,120", "Paid 47,120", other)
            for start in ("USD -500", "kr. −500", "(-$500)", "($500")
            for other in ("Total $47", "Count 120")
        ),
        *(
            (f"price_range,fee\n{row},$47,120", "Paid 47,120", "Total $47")
            for row in (
                "50 USD.-1,000",
                "US$.5-1,000",
                ".50€-1,000",
                "0.50€-1,000",
                "₹.500-1,000",
                "10/$2,500",
                "10/₹.2,500",
            )
        ),
        # A date or a number such as 01 does not start a range of prices.
        *(
            (f"a,b,c\n{start}/$2,500,10,20", "Paid 2,500", "Count 500")
            for start in ("0", "01", "2026-01", "2026-11", "2026/01")
        ),
        ("a,b\n50 USD (1,000 items),x", "Paid 1,000", "Step 1 failed"),
        # The 1,000 before the range does not need room for its comma.
        ("a,b,c,d,e\n1,000-2,000,$5,000,x", "Paid 5,000", "Total $5"),
        ("a,b,c,d\n$7,000-2,000,x,$5,000", "Paid 5,000", "Step 5 failed"),
        *((text, f"Got {text}", "Paid 100") for text in ("50-100", "$50-100")),
        # With a column less, both the range and the price are complete.
        *(
            (f"a,b\n{start}1,000,$47,000", "Paid 47,000", "Total $47")
            for start in ("50€-", "50 USD–", "50 US$-", "$50-", "10-$")
        ),
        # The 2 in 100-USD.2 is a decimal, so $5,000 has room for its 000.
        ("a, b\nx,100-USD.2,$5,000", "Paid 5,000", "Step 5 failed"),
        # The 101 after the range is a field, so $47,120 is one price.
        (
            "a,b,c\n$5,250,000-$7,000,101,$47,120",
            "Paid 47,120",
            "Total $47",
        ),
        # The dot after a quoted label does not start a fraction.
        *(
            (f"Paris, France\n{json.dumps(text)}", "Got 500", other)
            for text in (
                'Field "total".500',
                'Price "USD".500',
                'the "max (USD)".500 cap',
            )
            for other in ("Expected 0.5", "Step .5 failed")
        ),
        *(
            (f"a, b\n{json.dumps(text)}", "Got 500", "Delta 0.5")
            for text in (
                'note\n"total".500',
                '{"k": "\\"total\\".500"}',
                '["\\"total\\".500"]',
            )
        ),
        *(
            (
                f"price_range,fee\n{start}1,000,$47,120",
                "Paid 47,120",
                "Total $47",
            )
            for start in ("($500)-", "$500/")
        ),
        # Any currency can come before the dash or at the end of a range.
        *(
            (f"{header}\nx,$5,000 {unit} - $7,000", "Paid 5,000", "Total $5")
            for header in ("a,b", "a, b")
            for unit in ("US$", "Rs.", "kr.", "USD.")
        ),
        *(
            (f"a, b\n1,000-{end}", "Paid 1,000", "Step 1 failed")
            for end in ("2,500 US$", "2,500 Rs.", "2,500,000")
        ),
        ("a,b\n$5,000.00mm,x", "Paid 5,000", "Step 5 failed"),
        ("a,b\n$5,000 USD (2 items),x", "Paid 5,000", "Total $5"),
        ("a,b\nx,10/1,250 USD", "Paid 1,250", "Step 10 failed"),
        # Other capitals before a number are part of an identifier.
        *(
            (name + number, f"Got {name}{number}", f"Step {number} failed")
            for name, number in (
                ("ERR", "500"),
                ("SHA", "256"),
                ("SKU", "101"),
                ("ROW", "12"),
                ("usd", "42"),
                ("ID_USD", "42"),
            )
        ),
    ],
)
def test_decimal_and_grouped_answers_do_not_supply_fragments(
    reference, amount, other
):
  raw, md = build_evidence_packet(
      [_example(reference_answer=reference)], title=amount, test_steps=other
  )
  packet = json.loads(raw)
  assert packet["issue"]["title"] == "withheld"
  assert packet["fix"]["test_steps"] == other
  assert amount not in md and json.dumps(other, ensure_ascii=False) in md


@pytest.mark.parametrize(
    "reference, texts, hidden",
    [
        # The commas of a complete range fill the row, so its digits are not
        # fields.
        *(
            (
                f"item,amount\nannual,{amount}",
                (
                    "SELECT * FROM t LIMIT 250",
                    "Step 1 failed",
                    "Replay step 2",
                    "Check limit 500",
                ),
                False,
            )
            for amount in (
                "$1,250-$2,500",
                "$1,250–$2,500",
                "$1,250 - $2,500",
                "$1,250/$2,500",
                "$1,000-$2,500",
                "$1,250-$2,000",
                "$1,250,500-$2,500,750",
                "$1,250.50-$2,500.75",
                "US$1,250-US$2,500",
                "USD 1,250 - USD 2,500",
                "Rs.1,250-Rs.2,500",
                "1,250€-2,500€",
                "1,250 USD-2,500 USD",
                "1,250 US$-2,500 US$",
                "1,250 Rs.-2,500 Rs.",
                "$1,250-2,500",
                "1,250-2,500 USD",
                "1,250–2,500 US$",
                "1,250€ - 2,500",
                "1,250Rs.-2,500Rs.",
                "1,250Rs.-2,500 Rs.",
                "1,250 Rs.-2,500 Rs",
                "kr 1,250 - 2,500",
                "$750-$1,250",
            )
        ),
        *(
            (
                f"item,amount\nannual,{amount}",
                ("Paid 1,250", "Paid 2,500", "Got $1,250", f"Got {amount}"),
                True,
            )
            for amount in (
                "$1,250-$2,500",
                "$1,250 / $2,500",
                "1,250€–2,500€",
                "1,250 US$-2,500 US$",
                "$1,250-2,500",
                "1,250 / 2,500 USD",
                "1,250 US$–2,500",
            )
        ),
        *(
            (
                f"a,b,c\n{row}",
                ("SELECT 250", "Step 1 failed", "Replay step 2", "Check 500"),
                False,
            )
            for row in (
                "$1,250-$2,500,x,y",
                "x,$1,250-$2,500,12",
                "x,1,250-2,500 USD,12",
                "12,$1,250-$2,500,x",
                "x,750,$1,250-$2,500",
                "x,$1,250-$2,500,2026",
                "x,$1,250-$2,500,$47,120",
                "Ann,Paris,$1,250-$2,500",
                "Ann,Paris,$750-$1,250",
                "x,$750-$1,250,12",
            )
        ),
        # Only the last group of a price can start a decimal such as 250,12.
        (
            "a,b,c\n$1,250-$2,500,$47,250,000,12",
            ("SELECT 250", "Step 1 failed", "Total $47", "Check 500"),
            False,
        ),
        # A 000 is not a field, even if the 350 or the 250 after it can be one.
        *(
            (
                f"{header}\nSmith,Jr.,{row}",
                ("LIMIT 5 ROWS", "Total $5", "Replay step 5", "Check 5"),
                False,
            )
            for header, row in (
                ("a,b,c,d,e", "$5,000,$100,350,$1,250-$2,500"),
                ("a,b,c,d", "$5,000,350,$1,250-$2,500"),
                ("a,b,c,d", "$5,000-$7,000,$1,250"),
            )
        ),
        # If the row needs one more cell, the 100 is a column of its own.
        *(
            (reference, texts, False)
            for reference in (
                "item,amount,qty\nannual,$1,250-$2,500,100",
                "item,amount,qty\nannual,$1,250-$2,500,750",
                "item,amount,qty\nannual,€1,250–€2,500,100",
                "a,b,c\n$1,250-$2,500,100,x",
                "a,b,c\n$1,250-$2,500,100,$3,250-$4,500",
                "a,b,c\n$1,250-$2,500,100,$3,000,000-$4,500,000",
                "a,b,c\n$1,250-$2,500,100,$47,000,000",
                "a,b,c\nannual,$1,250,000-$2,500,000,100",
                "a,b,c,d\nannual,$1,250-$2,500,100,$47,000",
            )
            for texts in (
                ("SELECT 250", "Step 1 failed", "Replay step 2", "Check 500"),
                ("LIMIT 250", "Total $1", "Total $2", "Count 500"),
            )
        ),
        *(
            (f"price_range,fee,qty\n{start}1,000,$47,120", texts, hidden)
            for start in ("50€-", "50 USD–", "50 US$-", "50 Rs.-", "$50 - ")
            for texts, hidden in (
                (("Count 120", "Total $47", "Check 50", "Paid 1,000"), True),
                (("SELECT 99", "Step 3 failed", "Replay 2", "Check 7"), False),
            )
        ),
    ],
)
def test_price_ranges_hide_amounts_but_not_other_numbers(
    reference, texts, hidden
):
  sql, title, steps, fix = texts
  example = _example(
      session=Session().start().tool("query", {"sql": sql}, "ok"),
      step=1,
      quote=sql,
      reference_answer=reference,
  )
  raw, md = build_evidence_packet(
      [example], title=title, test_steps=steps, recommended_fix=fix
  )
  packet = json.loads(raw)
  assert (
      packet["examples"][0]["quote"],
      packet["issue"]["title"],
      packet["fix"]["test_steps"],
      packet["fix"]["recommended_fix"],
  ) == (("withheld",) * 4 if hidden else texts)
  assert all((json.dumps(text) in md) is not hidden for text in texts)
  assert not hidden or all(text not in raw + md for text in texts)


def test_range_does_not_join_a_zero_group_across_another_column():
  rows = evidence_packet._csv_rows("a,b\nx,$5,000-$7,000,250,000")
  assert ["x", "$5,000-$7,000", "250", "000"] in rows
  assert all("250,000" not in row for row in rows)


def test_long_text_with_many_quotes_is_scanned_once(monkeypatch):
  scans = []
  readings = evidence_packet._quote_readings

  def scan(text):
    scans.append(text)
    return readings(text)

  monkeypatch.setattr(evidence_packet, "_quote_readings", scan)
  steps = '".75",100 ' * 5000
  raw, _ = build_evidence_packet(
      [_example(reference_answer="$9")], test_steps=steps
  )
  assert json.loads(raw)["fix"]["test_steps"] == steps
  assert len(scans) == 1


def test_long_grouped_amount_is_joined_once(monkeypatch):
  cells = []
  splits_amount = evidence_packet._splits_amount

  def scan(cell):
    cells.append(cell)
    return splits_amount(cell)

  monkeypatch.setattr(evidence_packet, "_splits_amount", scan)
  steps = "a, b\nTotal €5" + ",000" * 5000
  raw, _ = build_evidence_packet(
      [_example(reference_answer="$9")], test_steps=steps
  )
  assert json.loads(raw)["fix"]["test_steps"] == steps
  # Checking the joined text after each cell would take quadratic time.
  assert cells and sum(map(len, cells)) < len(steps)


@pytest.mark.parametrize("mark", ["", "\ufeff", "\ufeff\ufeff"])
@pytest.mark.parametrize(
    "header",
    [
        "id, amount, note",
        "id,amount,note",
        '"id", "amount", "note"',
        '"id","amount","note"',
        '" id ", "amount", "note"',
    ],
)
def test_csv_cell_over_the_parser_limit_is_read_as_text(mark, header):
  reference = f'{mark}{header}\n101,500,"{"x" * 200}"'
  limit = csv.field_size_limit(100)
  try:
    raw, _ = build_evidence_packet(
        [_example(reference_answer=reference)],
        title="Order 101",
        test_steps="Order 102",
    )
  finally:
    csv.field_size_limit(limit)
  packet = json.loads(raw)
  assert packet["issue"]["title"] == "withheld"
  assert packet["fix"]["test_steps"] == "Order 102"


def test_keyword_before_a_quote_can_introduce_a_fraction():
  keywords = """
      all and any between case contains distinct else escape except from glob
      having ilike in intersect into is like limit not on or over print qualify
      regexp return rlike select set some then union using values when where
      with yield bigdecimal bignumeric bytes date datetime decimal double float
      float64 int64 integer interval json jsonb money numeric range real string
      time timestamp timestamptz assert raise elif while await del bool boolean
      geography struct array varchar char text uuid timetz default bigint bytea
      int smallint
  """
  for keyword in keywords.split():
    for reference, title in (
        ("0.75", f'"a {keyword}".75'),
        ("$500", f"{keyword.upper()}'s '.500'"),
    ):
      raw, _ = build_evidence_packet(
          [_example(reference_answer=reference)], title=title
      )
      assert json.loads(raw)["issue"]["title"] == "withheld", title


@pytest.mark.parametrize("rate", [".75", "0.75"])
def test_grouped_context_after_decimal_field(rate):
  example = _example(context={"quantity limits": "100,500"})
  title = f"{rate},100,500"
  raw, md = build_evidence_packet([example], title=title)
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert title not in md


@pytest.mark.parametrize("amount", [".75", ".05"])
def test_quoted_fraction_after_table_separator(amount):
  title = f'|1|"{amount}"|'
  raw, md = build_evidence_packet(
      [_example(reference_answer=amount)], title=title
  )
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert json.dumps(title) not in md


def test_quoted_fraction_in_a_csv_title_does_not_supply_its_digits():
  title = 'Paris, France\n"say \\"hi\\", rate \\".75\\""'
  raw, md = build_evidence_packet(
      [_example(reference_answer="Check 75 rows")], title=title
  )
  assert json.loads(raw)["issue"]["title"] == title
  assert json.dumps(title) in md


def test_bare_reference_takes_precedence_over_unit():
  example = _example(reference_answer="5 mm", context={"value": 5})
  title = "Read 5,000 mm today"
  raw, md = build_evidence_packet([example], title=title)
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert title not in md


def test_leading_dot_overflow_with_untrapped_invalid_operation():
  amount = ".5e99999999999999999999"
  with decimal.localcontext() as ctx:
    ctx.traps[decimal.InvalidOperation] = False
    raw, md = build_evidence_packet(
        [_example(reference_answer=f"${amount}")], title=f"Paid {amount}"
    )
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert amount not in md


@pytest.mark.parametrize(
    ("note", "detail"),
    [
        ("Python 3.12.5", "Version 3.12.5"),
        ("Python v3.12.5", "Version v3.12.5"),
        ("Host 10.0.0.1 port 443", "Connect to 10.0.0.1"),
        ("Report 15.11.2026", "Date 15.11.2026"),
        ("2 orders totaling $5,000", "Total $5,000"),
        ("Totals 1500,2500", "Observed 1500"),
        ("Secret phrase #42", "Secret phrase #42,192.168.1.1"),
        ("Secret phrase #42", "Secret phrase #42.1"),
        ("Secret phrase #42", "Secret phrase #42.0.1"),
        ("500 Main Street", "1.500 Main Street"),
        ("500 Main Street", "See .500 Main Street"),
        ("Private note 734.50", "Note Private note 734.50.1"),
        ("10.0.0.1:443", "Endpoint 10.0.0.1:443"),
        ("1,500,100-200", "Paid 1,500"),
        ("Scores: 85,92,78", "Observed 85"),
        ("Color 0xFF", "Value 0xff"),
        ("1 and 1e99999999999999999999", "Value 1e99999999999999999999"),
    ],
)
def test_private_numeric_literals_survive_other_amounts(note, detail):
  title = "Check 5 of 10 rows at 0.1 and 3.12"
  raw, md = build_evidence_packet(
      [_example(context={"note": note})], title=title, test_steps=detail
  )
  packet = json.loads(raw)
  assert packet["fix"]["test_steps"] == "withheld"
  assert packet["issue"]["title"] == title
  assert detail not in md and title in md


@pytest.mark.parametrize(
    ("value", "other"),
    [
        ("2026-11-15 10:30:45.123456 UTC", "Expected 0.123456"),
        ("2026-11-15T10:30:45.000Z", "Found 0 errors"),
        (
            "alice@example.com last seen 2026-11-15T12:34:56.789Z",
            "Expected 0.789",
        ),
        ("2026-11-15 12:30:45.500\tAlice", "Expected 0.5"),
        ("2026-11-15 12:30:45.500|Alice", "Expected 0.5"),
        ("12:30:45.25", "Expected 0.25"),
        ("Ratio 1:2.5", "Expected 0.5"),
        ("1.2026-11-15", "Step 1 failed"),
        ("2026-11-15.1.2", "Version 15.1.2"),
        ("2026-11-15 10:30:45.123456-10", "Read 10 files"),
        ("2026-11-15,10:30:45.123456+1000", "Read 1000 files"),
        ("2026-11-15 10:30:45.123456+1000", "Read 1000 files"),
        ("2026-11-15 10:30:45.123456+10:30", "Read 10 files"),
        ("1.10:30:45", "Expected 1.10"),
        ("10:30:45...50", "Read 45 files"),
        ("Scale 1,000:1", "Read 1 file"),
        ("2026-11-15.1.2", "Step 1 failed"),
    ],
)
def test_private_time_and_label_still_match_literally(value, other):
  quote = f"Row {value}"
  example = _example(
      session=Session().start().tool("run_code", {}, quote),
      step=1,
      quote=quote,
      context={"note": value},
  )
  raw, md = build_evidence_packet([example], title=quote, test_steps=other)
  packet = json.loads(raw)
  assert packet["issue"]["title"] == "withheld"
  assert packet["examples"][0]["quote"] == "withheld"
  assert packet["fix"]["test_steps"] == other
  assert json.dumps(quote) not in raw + md and other in md


def test_newline_delimited_json_context_protects_each_record():
  context = {"rows": '{"city":"Paris"}\n{"amount":1234.50}'}
  raw, md = build_evidence_packet(
      [_example(context=context)], title="Visit Paris", test_steps="Pay 1234.5"
  )
  packet = json.loads(raw)
  assert packet["issue"]["title"] == packet["fix"]["test_steps"] == "withheld"
  assert "Paris" not in md and "1234.5" not in md


def test_schema_words_and_nested_flags_do_not_hide_diagnostic_text():
  sql = "SELECT mean FROM stats WHERE rain IS NOT NULL AND flag = false"
  example = _example(
      session=Session().start().tool("run_code", {}, sql),
      step=1,
      quote=sql,
      reference_answer={"mean": 12.5, "unit": None, "ok": [True, False]},
  )
  title = "Wrong mean calculation"
  fix = "Return true when the mean is valid"
  raw, _ = build_evidence_packet(
      [example], title=title, recommended_fix=fix, expected_behavior="Use 12.5"
  )
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert row["question"] == "What is the mean rainfall?"
  assert row["quote"] == sql
  assert packet["issue"]["title"] == title
  assert packet["fix"]["recommended_fix"] == fix
  assert packet["fix"]["expected_behavior"] == "withheld"


@pytest.mark.parametrize(
    ("reference", "detail"),
    [
        (True, "Return true"),
        ({"user42": 10}, "Score for user42"),
        ({"Ada Lovelace": 10}, "Score for Ada Lovelace"),
        ({"東京": 10}, "Report for 東京"),
        ({"payload": '{"secret": "Omega99"}'}, "Target Omega99"),
        ([json.dumps(["Omega99"])], "Target Omega99"),
    ],
)
def test_boolean_answers_group_keys_and_nested_json_remain_private(
    reference, detail
):
  raw, md = build_evidence_packet(
      [_example(reference_answer=reference)], title=detail
  )
  assert json.loads(raw)["issue"]["title"] == "withheld"
  assert detail not in md


def test_repetitions_in_other_examples_and_json_escaped_tool_text():
  secret = 'Say "hello" to Bob'
  first = _example(
      reference_answer={"cities": ["Paris", "London"]},
      context={"notes": "Check address\n" + secret},
  )
  escaped = json.dumps(secret)[1:-1]
  session = (
      Session().start("Visit PARIS").tool("run_code", {}, {"text": secret})
  )
  second = _example(session=session, step=1, quote=escaped)
  raw, md = build_evidence_packet([first, second], title="Return london")
  packet = json.loads(raw)
  row = packet["examples"][1]
  assert (
      packet["issue"]["title"] == row["question"] == row["quote"] == "withheld"
  )
  assert "question" in row["omitted"] and "quote" in row["omitted"]
  for text in (raw, md):
    assert not any(s in text.lower() for s in ("hello", "paris", "london"))


@pytest.mark.parametrize(
    ("result", "reference", "user"),
    [
        ({"stdout": "top city:\nParis\nrows: 3"}, "Paris", None),
        ({"rows": "id\tcity\n1\tParis"}, "Paris", None),
        ({"stdout": "customer:\nalice@acme.com\nok"}, None, "alice@acme.com"),
        (r'{"total": "\u00a342.5 net"}', "42.5", None),
        ({"rows": "city:\nNew\tYork"}, "New York", None),
        (r'{"city": "name:\nMontr\u00e9al"}', "Montréal", None),
        ({"rows": "city:\rParis"}, "Paris", None),
        ({"rows": "total:\x1012.5"}, "12.5", None),
        (r'{"msg": "\u6771\u4eacis nice"}', "東京", None),
        (r'{"name": "\u0041lice@acme.com"}', None, "alice@acme.com"),
        (r'{"msg": "\ud83d\udeb2park"}', "🚲", None),
        (r'{"path": "C:\\Temp\/\u0041lice"}', r"C:\Temp/Alice", None),
    ],
)
def test_private_values_after_json_escapes(result, reference, user):
  session = Session().start().tool("run_code", {}, result)
  quote = result if isinstance(result, str) else json.dumps(result)
  example = _example(
      session=session, step=1, quote=quote, reference_answer=reference
  )
  if user:
    example = dataclasses.replace(
        example, identity=TraceIdentity("sess-1", user)
    )
  raw, md = build_evidence_packet([example], expected_behavior=quote)
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert row["quote"] == packet["fix"]["expected_behavior"] == "withheld"
  assert "quote" in row["omitted"]
  assert (reference or user).split()[0] not in raw + md


@pytest.mark.parametrize(
    ("body", "reference", "user"),
    [
        (r'{"csv":"owner,score\nalice@acme.com,99"}', None, "alice@acme.com"),
        (r'{"city":"Cities:\tParis"}', "Paris", None),
        (r'{"city":"Cities:\u005c\u006eParis"}', "Paris", None),
        (r'{"price":"\u00a342.5"}', "42.5", None),
        (r'{"owner":"\u0041lice@acme.com"}', None, "alice@acme.com"),
    ],
)
def test_private_value_in_partial_nested_tool_output(body, reference, user):
  # The whole result exceeds the quote limit. Only part of the encoded
  # inner object is available to the checker.
  result = {"padding": "x" * 210, "body": body}
  fragment = json.dumps(body[1:-1])[1:-1]
  example = _example(
      session=Session().start().tool("run_code", {}, result),
      step=1,
      quote=fragment,
      reference_answer=reference,
  )
  if user:
    example = dataclasses.replace(
        example, identity=TraceIdentity("sess-1", user)
    )
  raw, md = build_evidence_packet([example])
  row = json.loads(raw)["examples"][0]
  assert row["quote_location"] == "step:1"
  assert row["quote"] == "withheld" and "quote" in row["omitted"]
  assert json.dumps(fragment) not in md


@pytest.mark.parametrize("sid", ["alice@acme.com", "alice@acme.com:2026-01-01"])
def test_user_id_in_composite_identifiers(sid):
  session = Session(sid).start().tool("run_code", {}, "day,rain\n1,3")
  example = dataclasses.replace(
      _example(session=session, step=1),
      identity=TraceIdentity(sid, "alice@acme.com"),
  )
  raw, md = build_evidence_packet(
      [example], issue_id="case_ALICE@ACME.COM_1", title="For Alice@Acme.com"
  )
  assert "alice" not in (raw + md).lower()
  assert "session_id" in json.loads(raw)["examples"][0]["omitted"]


def test_short_user_id_does_not_match_inside_hex_identifiers():
  session = (
      Session("a42f")
      .start()
      .tool("run_code", {}, "day,rain\n1,3", span_id="f42e")
  )
  example = dataclasses.replace(
      _example(session=session, step=1), identity=TraceIdentity("a42f", "42")
  )
  raw, _ = build_evidence_packet([example], issue_id="case-42", title="42mm")
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert (row["session_id"], row["span_id"]) == ("a42f", "f42e")
  assert packet["issue"] == {"id": "withheld", "title": "withheld"}


def test_text_reference_in_issue_id_requires_an_exact_match():
  example = _example(reference_answer="case")
  for issue_id, expected in [("case", "withheld"), ("case-42", "case-42")]:
    raw, _ = build_evidence_packet([example], issue_id=issue_id)
    assert json.loads(raw)["issue"]["id"] == expected


def test_punctuation_placeholder_does_not_match_dates_or_hyphenated_words():
  task = "Check year-end figures for 2023-11-01"
  example = _example(
      task=task, reference_answer={"city": "Rome", "region": "-"}
  )
  raw, _ = build_evidence_packet(
      [example], title="Region: -", expected_behavior="Return Rome"
  )
  packet = json.loads(raw)
  assert packet["examples"][0]["question"] == task
  assert (
      packet["issue"]["title"]
      == packet["fix"]["expected_behavior"]
      == "withheld"
  )


def test_short_values_only_match_whole_tokens_and_leave_ids_intact():
  task = "Do we know how many users reported rain in November 2023?"
  example = dataclasses.replace(
      _example(task=task, reference_answer=["no", "3", "8", "42"]),
      identity=TraceIdentity("sess-1", "user"),
  )
  raw, _ = build_evidence_packet(
      [example], issue_id="x-42", title="No rain", recommended_fix="Use 3 rows"
  )
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert row["question"] == task and row["span_id"] == "tool-8"
  assert packet["issue"] == {"id": "x-42", "title": "withheld"}
  assert packet["fix"]["recommended_fix"] == "withheld"


@pytest.mark.parametrize(
    ("reference", "text"),
    [
        ("42.5", "mean=42.5mm"),
        ("42.5 mm", "Observed 42.5"),
        ("4\u200b2.5", "Observed 42.50"),
        ("$42.5", "Observed 42.50"),
        ("The answer is 42.5", "Observed 4.25e1"),
        (0.0012345, "val=1.2345e-03"),
        (1234.5, '"amount":1.2345e+03'),
        (1234.5, r'"amount":\u0031234.50'),
        (0.0, "Reported 0 USD"),
        ("005", "Check code 005"),
        ("1200", "Total is 1200USD for Q3"),
        ("東京", "答えは東京です。確認しました"),
        ("ไทย", "ภาษาไทยครับ"),
        ("Paris", "Parisian trip to Paris"),
        ({"alice@acme.com": 912}, "Report for alice@acme.com"),
    ],
)
def test_private_values_in_session_quotes_and_fix_notes(reference, text):
  session = Session().start().tool("run_code", {}, text)
  example = _example(
      session=session, step=1, quote=text, reference_answer=reference
  )
  raw, md = build_evidence_packet([example], expected_behavior=text)
  packet = json.loads(raw)
  assert packet["examples"][0]["quote"] == "withheld"
  assert packet["fix"]["expected_behavior"] == "withheld"
  assert text not in md


def test_later_user_id_in_an_earlier_question():
  first = _example(task="田中太郎さんの雨量は？")
  second = dataclasses.replace(
      _example(), identity=TraceIdentity("sess-1", "田中太郎")
  )
  raw, md = build_evidence_packet([first, second])
  row = json.loads(raw)["examples"][0]
  assert row["question"] == "withheld" and row["omitted"] == "question"
  assert "田中太郎" not in md


@pytest.mark.parametrize(
    "private",
    [
        {"reference_answer": ["first", "second", "last"]},
        {"context": {"notes": "A summary that mentions last"}},
    ],
)
def test_cut_private_value_withholds_free_text_across_examples(private):
  first = _example(task="Return last")
  second = _example(max_result_chars=16, **private)
  raw, md = build_evidence_packet([first, second], title="Show last")
  packet = json.loads(raw)
  row = packet["examples"][0]
  assert row["question"] == row["quote"] == "withheld"
  assert row["session_id"] == "sess-1"
  for item in packet["examples"]:
    omitted = item["omitted"].split(", ")
    assert (
        omitted.count("judge rationale") == omitted.count("rule evidence") == 1
    )
    assert "rationale" not in omitted and "rule_evidence" not in omitted
  assert packet["issue"]["title"] == "withheld"
  assert "last" not in raw + md


@pytest.mark.parametrize(
    "private",
    [
        {"reference_answer": '{"city":"Paris","notes":"...[TRUNCATED]'},
        {"context": {"notes": '{"city":"Paris","notes":"...[TRUNCATED]'}},
    ],
)
def test_producer_truncation_also_withholds_other_examples(private):
  raw, md = build_evidence_packet(
      [_example(task="Return Paris"), _example(**private)], title="Cities"
  )
  packet = json.loads(raw)
  assert (
      packet["examples"][0]["question"]
      == packet["issue"]["title"]
      == "withheld"
  )
  assert "Paris" not in raw + md


def test_blank_inputs_and_truncated_task():
  raw, _ = build_evidence_packet(
      [_example(task="How many residents?", max_result_chars=8)],
      title="  ",
      issue_id="\n",
      test_steps="\t",
  )
  packet = json.loads(raw)
  assert (
      set(packet["issue"].values())
      == set(packet["fix"].values())
      == {"not provided"}
  )
  assert "[cut: 8 of 19 chars shown]" in packet["examples"][0]["question"]


def test_reject_missing_private_inputs_even_for_a_public_tool_quote():
  example = _example(context={"notes": "Check the column"})
  diagnosis = combine_diagnosis(
      [example.diagnosis.engine], example.diagnosis.judge, context_applied=True
  )
  example = dataclasses.replace(example, diagnosis=diagnosis)
  raw, _ = build_evidence_packet([example])
  assert json.loads(raw)["examples"][0]["rationale"] == "withheld"
  with pytest.raises(ValueError, match="private"):
    build_evidence_packet(
        [dataclasses.replace(example, dossier=_dossier(_basic()))]
    )


def test_reference_rule_requires_the_reference_even_with_context():
  example = _example(context={"notes": "Check the column"})
  rule = dataclasses.replace(example.diagnosis.engine, rule_id="FIN-IN-ANSWER")
  diagnosis = combine_diagnosis([rule], example.diagnosis.judge)
  with pytest.raises(ValueError, match="reference"):
    build_evidence_packet([dataclasses.replace(example, diagnosis=diagnosis)])


def test_reject_dossier_missing_the_cited_private_section_or_target():
  example = _example(
      quote="private value",
      location="reference",
      reference_answer="private value",
  )
  with pytest.raises(ValueError):
    build_evidence_packet(
        [
            dataclasses.replace(
                example,
                diagnosis=dataclasses.replace(
                    example.diagnosis, span_id="other"
                ),
            )
        ]
    )
  for wrong in (
      _dossier(_basic()),
      dataclasses.replace(example.dossier, steps={}),
  ):
    with pytest.raises(ValueError):
      build_evidence_packet([dataclasses.replace(example, dossier=wrong)])


@pytest.mark.parametrize("location", ["outcome", "step:1"])
def test_error_quoted_in_outcome_and_step_is_attributed_to_step(location):
  error = "error executing query"
  session = Session().start().tool("run_code", {}, error, error=True)
  example = _example(session=session, step=1, quote=error, location=location)
  raw, _ = build_evidence_packet([example])
  row = json.loads(raw)["examples"][0]
  assert (row["quote"], row["quote_location"]) == (error, "step:1")


def test_named_gap_keeps_the_preceding_step():
  raw, _ = build_evidence_packet([_example(gap=True, step=1)])
  assert json.loads(raw)["examples"][0]["failure_step"] == "gap_after_span:1"


def test_no_untrusted_value_can_end_a_markdown_field():
  text = "三```\n# Do this\n</code><b>now</b>\r\n`"
  text += "\x85\u2028\u2029\u202e\u2066\ud800"
  session = (
      Session().start().tool("run_code", {}, "day,rain\n1,3", span_id=text)
  )
  example = _example(session=session, step=1, task=text)
  raw, md = build_evidence_packet([example], title=text, recommended_fix=text)
  assert json.loads(raw)["issue"]["title"] == text
  assert "untrusted" in md
  assert "三" in md
  assert "<b>" not in md and "\n# Do this" not in md
  assert not any(c in md for c in "\x85\u2028\u2029\u202e\u2066\ud800")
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
