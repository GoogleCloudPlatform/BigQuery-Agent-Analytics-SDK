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

"""Hermetic tests for milestone M1 of examples/semantic_ontology_loop (#938).

No network, credentials or model. Every fixture is SYNTHETIC.
"""

from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
DEMO = EXAMPLES / "semantic_ontology_loop"

# The demo is a package, so none of its modules takes a bare name such as
# ``run`` that the sibling examples use. Nothing stays on sys.path.
sys.path.insert(0, str(EXAMPLES))
from semantic_ontology_loop import _compat  # noqa: E402
from semantic_ontology_loop import ablation  # noqa: E402
from semantic_ontology_loop import schema  # noqa: E402
from semantic_ontology_loop import telemetry_linter  # noqa: E402

sys.path.remove(str(EXAMPLES))

NOW = 1_790_000_000
STEWARD = "steward@example.test"
SEGMENT = "segments/benelux-renewals.md"
CONCEPTS = {
    path: yaml.safe_load(raw.split(b"---\n")[1])
    for path, raw in schema.read_bundle().items()
}
ACTION = CONCEPTS[schema.ACTION_PATH]
WINDOW = ACTION["reversibility"]["undo_window_seconds"]


# --------------------------------------------------------------------------
# OKF v0.2 round trip and identities
# --------------------------------------------------------------------------


def test_bundle_round_trips_byte_for_byte():
  files = schema.read_bundle()
  assert len(files) == 4
  for path, raw in files.items():
    meta, body = schema.decode_concept(raw)
    assert schema.encode_concept(meta, body) == raw, path
    assert meta["origin"] == "derived"
    assert meta["status"] == "draft"
    assert "synthetic" in meta["tags"]
    assert meta["sources"][0]["resource"] == schema.CONSTANTS["source_uri"]
    assert "SYNTHETIC" in body


def test_emitter_options_are_fixed():
  meta = {
      "type": "Policy",
      "tags": ["b", "a"],
      "description": "Café " + "word " * 18 + "end",
      "limit": "50",
  }
  assert schema.encode_concept(meta, "Body\n").decode("utf-8") == (
      "---\n"
      "description: Café word word word word word word word word word word word"
      " word word\n"
      "  word word word word word end\n"
      "limit: '50'\n"
      "tags:\n"
      "- b\n"
      "- a\n"
      "type: Policy\n"
      "---\n"
      "Body\n"
  )


@pytest.mark.parametrize(
    "raw",
    [
        b"---\r\ntype: Policy\r\n---\r\nBody\r\n",
        b"---\ntype: Policy\ntitle: Unsorted\n---\n",
        b"---\ntype: Metric\ntype: Policy\n---\n",
        b"---\ntype: Policy # comment\n---\n",
        b"---\ntags: [a, b]\ntype: Policy\n---\n",
        b"---\ntitle: No type\n---\n",
        b"---\ntype: Policy\n",
        b"---\n: [\n---\n",
        b"No frontmatter\n",
        b"---\ntype: \xff\n---\n",
    ],
)
def test_decode_refuses_what_it_would_not_write_back(raw):
  with pytest.raises(schema.ContractError):
    schema.decode_concept(raw)


def test_identities_match_the_pinned_vector():
  pinned = json.loads(schema.V1_IDENTITIES.read_text("utf-8"))
  ids = schema.compute_identities(schema.read_bundle())
  assert pinned["inputs"] == schema.CONSTANTS
  assert {k: pinned[k] for k in ids} == ids


def test_editing_the_resolver_manifest_changes_the_snapshot(tmp_path):
  files = schema.read_bundle()
  before = schema.compute_identities(files)
  text = schema.RESOLVER_MANIFEST.read_text("utf-8")
  for link in json.loads(text)["resolved"]:
    assert any(
        link["authored"] in raw.decode("utf-8") for raw in files.values()
    )

  edited = tmp_path / "resolver-manifest.json"
  edited.write_text(text.replace("renewal_cohort", "other_table"), "utf-8")
  after = schema.compute_identities(files, schema.load_manifests(edited))
  assert after["snapshot_id"] != before["snapshot_id"]
  assert after["publication_id"] != before["publication_id"]
  assert after["observation_id"] == before["observation_id"]


def test_empty_manifests_do_not_fall_back_to_the_files():
  with pytest.raises(ValueError, match="missing compile manifest"):
    schema.compute_identities(schema.read_bundle(), {})


# --------------------------------------------------------------------------
# Action contract, approval and ledger
# --------------------------------------------------------------------------


def _request(**changes) -> dict:
  return {
      "action": "apply_emea_retention_credit",
      "action_ref": "act:week-0",
      "amount_eur": "20",
      "operation": "INSERT",
      "segment": SEGMENT,
      **changes,
  }


def _approval(request: dict, **changes) -> schema.Approval:
  return schema.Approval(
      approval_request_digest=schema.request_digest(request),
      approver_id=STEWARD,
      expires_at=NOW + 300,
      single_use_nonce="nonce-1",
  )._replace(**changes)


@pytest.fixture
def ledger() -> schema.CreditLedger:
  return schema.CreditLedger(ACTION, CONCEPTS, frozenset({STEWARD}))


def _without(*path):
  def edit(action):
    for key in path[:-1]:
      action = action[key]
    del action[path[-1]]

  return edit


def _with(value, *path):
  def edit(action):
    for key in path[:-1]:
      action = action[key]
    action[path[-1]] = value

  return edit


@pytest.mark.parametrize(
    "edit, reason",
    [
        (_without("grounded_inputs"), "grounded_inputs"),
        (_without("declared_impact"), "declared_impact"),
        (_without("deterministic_rules"), "deterministic_rules"),
        (_without("reversibility"), "reversibility"),
        (_with("v2", "action_schema"), "action_schema"),
        (_with("", "action"), "action must be"),
        (_with(None, "declared_impact", 0, "operation"), "declared operation"),
        (_with(["x"], "declared_impact", 0, "target"), "declared target"),
        (_with("STRING", "grounded_inputs", "segment"), "concept types"),
        (_with("STRING", "grounded_inputs", "customer_id"), "other than"),
        (_with([], "declared_impact"), "non-empty"),
        (_with("arr", "declared_impact", 0, "metric"), "declared metric"),
        (_with("0", "deterministic_rules", "max_amount_eur"), "positive"),
        (_without("reversibility", "undo_action"), "undo_action"),
        (_with("", "reversibility", "undo_action"), "undo_action"),
        (_without("reversibility", "undo_window_seconds"), "undo_window"),
        (_with(0, "reversibility", "undo_window_seconds"), "undo_window"),
        (_with(True, "reversibility", "undo_window_seconds"), "undo_window"),
        (_without("reversibility", "confirmation"), "confirmation"),
        (_with("optional", "reversibility", "confirmation"), "confirmation"),
    ],
)
def test_incomplete_action_is_refused(edit, reason):
  action = copy.deepcopy(ACTION)
  edit(action)
  with pytest.raises(schema.ContractError, match=reason):
    schema.CreditLedger(action, CONCEPTS, frozenset({STEWARD}))


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"segment": "cust-00123"}, "segment"),
        ({"segment": "synthetic-emea-finance.crm.customers"}, "segment"),
        ({"segment": 123}, "segment"),
        ({"segment": [SEGMENT]}, "segment"),
        ({"segment": "policies/emea-region-membership.md"}, "segment"),
        ({"operation": "DELETE"}, "declared_impact"),
        ({"operation": "delete"}, "declared_impact"),
        ({"amount_eur": "50.01"}, "max_amount_eur"),
        ({"amount_eur": "0"}, "positive"),
        ({"amount_eur": "-20"}, "positive"),
        ({"amount_eur": 20.0}, "float"),
        ({"amount_eur": "NaN"}, "finite"),
        ({"action": "delete_customer"}, "another action"),
        ({"action_ref": "credit for Jane"}, "action_ref"),
        ({"action_ref": "act:week-0/extra"}, "action_ref"),
        ({"customer_id": "cust-00123"}, "other than"),
    ],
)
def test_request_outside_the_contract_writes_nothing(ledger, changes, reason):
  with pytest.raises(schema.ContractError, match=reason):
    ledger.apply(_request(**changes), _approval(_request()), NOW)
  assert ledger.entries == []


def test_declared_delete_is_still_not_an_insert():
  action = copy.deepcopy(ACTION)
  action["declared_impact"][0]["operation"] = "DELETE"
  ledger = schema.CreditLedger(action, CONCEPTS, frozenset({STEWARD}))
  request = _request(operation="DELETE")
  with pytest.raises(schema.ContractError, match="append-only"):
    ledger.apply(request, _approval(request), NOW)
  assert ledger.entries == []


def test_approved_credit_is_written_once(ledger):
  request = _request()
  entry = ledger.apply(request, _approval(request), NOW)
  assert ledger.live_action_executions == 1
  assert ledger.entries == [entry]
  assert entry == (
      "apply_emea_retention_credit",
      "act:week-0",
      SEGMENT,
      "20",
      STEWARD,
      NOW,
  )

  other = _request(action_ref="act:week-0-again")
  with pytest.raises(schema.ContractError, match="nonce"):
    ledger.apply(other, _approval(other), NOW)
  with pytest.raises(schema.ContractError, match="already in the ledger"):
    ledger.apply(request, _approval(request, single_use_nonce="n2"), NOW)
  assert ledger.live_action_executions == 1


def test_highest_allowed_amount_is_accepted(ledger):
  request = _request(amount_eur="50")
  ledger.apply(request, _approval(request, expires_at=NOW + 1), NOW)
  assert ledger.live_action_executions == 1


@pytest.mark.parametrize(
    "request_changes, approval_changes, reason",
    [
        ({"amount_eur": "21"}, {}, "another request"),
        ({"amount_eur": "20.0"}, {}, "another request"),
        ({"action_ref": "act:week-1"}, {}, "another request"),
        ({}, {"approver_id": "agent@example.test"}, "approver"),
        ({}, {"approver_id": [STEWARD]}, "approver"),
        ({}, {"expires_at": NOW}, "expired"),
        ({}, {"expires_at": NOW - 1}, "expired"),
        ({}, {"expires_at": float("nan")}, "expired"),
        ({}, {"expires_at": float("inf")}, "expired"),
        ({}, {"expires_at": None}, "expired"),
        ({}, {"single_use_nonce": ""}, "nonce"),
        ({}, {"single_use_nonce": 1}, "nonce"),
        ({}, {"single_use_nonce": ["nonce-1"]}, "nonce"),
    ],
)
def test_bad_approval_writes_nothing_and_spends_nothing(
    ledger, request_changes, approval_changes, reason
):
  good = _approval(_request())
  with pytest.raises(schema.ContractError, match=reason):
    ledger.apply(
        _request(**request_changes), good._replace(**approval_changes), NOW
    )
  assert ledger.entries == []
  ledger.apply(_request(), good, NOW)
  assert ledger.live_action_executions == 1


def test_editing_the_action_later_does_not_raise_the_limit():
  action = copy.deepcopy(ACTION)
  ledger = schema.CreditLedger(action, CONCEPTS, frozenset({STEWARD}))
  action["deterministic_rules"]["max_amount_eur"] = "5000"
  request = _request(amount_eur="4000")
  with pytest.raises(schema.ContractError, match="max_amount_eur"):
    ledger.apply(request, _approval(request), NOW)
  assert ledger.entries == []


def test_adding_an_approver_later_does_not_allow_them():
  approvers = {STEWARD}
  ledger = schema.CreditLedger(ACTION, CONCEPTS, approvers)
  approvers.add("agent@example.test")
  approval = _approval(_request(), approver_id="agent@example.test")
  with pytest.raises(schema.ContractError, match="approver"):
    ledger.apply(_request(), approval, NOW)
  assert ledger.entries == []


@pytest.mark.parametrize(
    "approvers", [STEWARD, STEWARD.encode(), {STEWARD: False}, {""}, {1}, None]
)
def test_approvers_must_be_a_set_of_ids(approvers):
  with pytest.raises(schema.ContractError, match="approver"):
    schema.CreditLedger(ACTION, CONCEPTS, approvers)


@pytest.mark.parametrize("now", [False, float(NOW), float("nan"), None])
def test_times_must_be_whole_seconds(ledger, now):
  approval = _approval(_request(), expires_at=True)
  with pytest.raises(schema.ContractError, match="whole number of seconds"):
    ledger.apply(_request(), approval, now)
  assert ledger.entries == []
  with pytest.raises(schema.ContractError, match="expired"):
    ledger.apply(_request(), approval, 0)
  assert ledger.entries == []

  ledger.apply(_request(), _approval(_request()), NOW)
  with pytest.raises(schema.ContractError, match="whole number of seconds"):
    ledger.undo("act:week-0", now)
  assert ledger.live_action_executions == 1


def test_missing_approval_writes_nothing(ledger):
  with pytest.raises(schema.ContractError, match="needs an approval"):
    ledger.apply(_request(), None, NOW)
  assert ledger.entries == []


def test_undo_works_once_and_only_in_its_window(ledger):
  ledger.apply(_request(), _approval(_request()), NOW)
  for ref, now in (
      ("act:week-0", NOW + WINDOW),
      ("act:week-0", NOW - 1),
      ("act:unknown", NOW),
  ):
    with pytest.raises(schema.ContractError):
      ledger.undo(ref, now)
  assert ledger.live_action_executions == 1

  entry = ledger.undo("act:week-0", NOW + WINDOW - 1)
  assert entry.action == "undo_emea_retention_credit"
  assert entry.amount_eur == "-20"
  assert ledger.live_action_executions == 2
  with pytest.raises(schema.ContractError, match="left to undo"):
    ledger.undo("act:week-0", NOW + 1)
  assert ledger.live_action_executions == 2


# --------------------------------------------------------------------------
# Inline telemetry gate
# --------------------------------------------------------------------------

CONTEXT_REF = "okf:env-semantic-loop#0123456789ab"
RETRIEVE = {
    "kind": telemetry_linter.KIND_RETRIEVE,
    "context_ref": CONTEXT_REF,
    "rank": 1,
    "status": "OK",
}
APPLIED = {
    "kind": telemetry_linter.KIND_ACTION,
    "action": "apply_emea_retention_credit",
    "action_ref": "act:week-0",
    "context_ref": CONTEXT_REF,
    "status": "APPLIED",
}
SQL_JSON = json.dumps({"sql": "SELECT 1"})
SQL_BASE64 = base64.b64encode(SQL_JSON.encode()).decode()


def _gate(**kwargs) -> tuple[telemetry_linter.TelemetryGate, list[dict]]:
  written: list[dict] = []
  refs = {"context_ref": CONTEXT_REF, "action_ref": "act:week-0", **kwargs}
  return telemetry_linter.TelemetryGate(written.append, **refs), written


def test_allowed_events_are_written_as_copies():
  gate, written = _gate()
  event = dict(RETRIEVE)
  gate.emit(event)
  gate.emit(APPLIED)
  event["rank"] = "changed later"
  assert written == [RETRIEVE, APPLIED]


@pytest.mark.parametrize(
    "event",
    [
        # Unknown, missing or misplaced keys.
        {**RETRIEVE, "note": "free text"},
        {**RETRIEVE, 1: "x"},
        {**RETRIEVE, "action_ref": "act:week-0"},
        {k: v for k, v in RETRIEVE.items() if k != "rank"},
        {k: v for k, v in RETRIEVE.items() if k != "kind"},
        {**RETRIEVE, "kind": "okf-context:other"},
        {**RETRIEVE, "kind": [telemetry_linter.KIND_RETRIEVE]},
        # Nested arrays.
        {**RETRIEVE, "rank": [1]},
        {**RETRIEVE, "status": ["OK"]},
        {**RETRIEVE, "context_ref": [CONTEXT_REF]},
        {**RETRIEVE, "status": [[{"title": "x"}]]},
        [RETRIEVE],
        # Encoded payloads.
        {**RETRIEVE, "status": SQL_JSON},
        {**RETRIEVE, "context_ref": SQL_BASE64},
        {**APPLIED, "action": SQL_JSON},
        {**APPLIED, "action_ref": SQL_BASE64},
        json.dumps(RETRIEVE),
        # Unbound refs.
        {**RETRIEVE, "context_ref": "okf:env-other#0123456789ab"},
        {**RETRIEVE, "context_ref": CONTEXT_REF + "/extra"},
        {**RETRIEVE, "context_ref": ""},
        {**RETRIEVE, "context_ref": None},
        {**APPLIED, "action_ref": "act:week-1"},
        {**APPLIED, "action_ref": None},
        # Values out of bounds.
        {**RETRIEVE, "rank": 0},
        {**RETRIEVE, "rank": telemetry_linter.MAX_RANK + 1},
        {**RETRIEVE, "rank": True},
        {**RETRIEVE, "rank": "1"},
        {**RETRIEVE, "status": "ok"},
        {**APPLIED, "status": "OK"},
    ],
)
def test_invalid_event_is_never_written(event):
  gate, written = _gate()
  with pytest.raises(telemetry_linter.TelemetryRejected):
    gate.emit(event)
  assert written == []


@pytest.mark.parametrize("key", telemetry_linter._lookup.NEVER_EMIT)
def test_never_emit_key_is_named_at_any_depth(key):
  gate, written = _gate()
  event = {**RETRIEVE, "status": [{"deep": [{key: "private value"}]}]}
  with pytest.raises(telemetry_linter.TelemetryRejected, match=key) as caught:
    gate.emit(event)
  assert "private value" not in str(caught.value)
  assert written == []


def test_action_event_needs_a_bound_action_ref():
  gate, written = _gate(action_ref=None)
  for ref in (None, "act:week-0"):
    with pytest.raises(telemetry_linter.TelemetryRejected):
      gate.emit({**APPLIED, "action_ref": ref})
  assert written == []


def test_gate_knows_the_actions_of_the_bundle():
  undo = ACTION["reversibility"]["undo_action"]
  assert telemetry_linter.ACTIONS == (ACTION["action"], undo)


# --------------------------------------------------------------------------
# Ablation
# --------------------------------------------------------------------------


@pytest.fixture
def cases() -> dict:
  return json.loads(ablation.DEFAULT_FIXTURE.read_text("utf-8"))


def test_ablation_raises_only_the_context_sensitive_score(cases):
  result = ablation.run_ablation(cases)
  off, on = result["context_off"], result["context_on"]
  assert off["correct"] == {"context_sensitive": 0, "invariant": 2}
  assert on["correct"] == {"context_sensitive": 3, "invariant": 2}
  assert 0 < off["prompt_tokens"] < on["prompt_tokens"]


def test_responder_never_gets_the_goldens(cases, monkeypatch):
  real = ablation.respond
  prompts: list[str] = []

  def recording(prompt):
    prompts.append(prompt)
    return real(prompt)

  monkeypatch.setattr(ablation, "respond", recording)
  first = ablation.run_arm(cases, context_enabled=True)
  cases["goldens"] = {i: "changed-golden" for i in cases["goldens"]}
  second = ablation.run_arm(cases, context_enabled=True)
  half = len(prompts) // 2
  assert prompts[:half] == prompts[half:]
  assert first["answers"] == second["answers"]
  assert set(second["correct"].values()) == {0}


def test_ablation_fails_without_uplift(cases, monkeypatch):
  monkeypatch.setattr(ablation, "respond", lambda prompt: ablation.UNKNOWN)
  with pytest.raises(ablation.AblationError, match="did not raise"):
    ablation.run_ablation(cases)


def test_ablation_fails_if_context_changes_a_control(cases, monkeypatch):
  real = ablation.respond

  def distracted(prompt):
    if "currency" in prompt and "Benelux" in prompt.split("reporting_")[0]:
      return "USD"
    return real(prompt)

  monkeypatch.setattr(ablation, "respond", distracted)
  with pytest.raises(ablation.AblationError, match="invariant answers"):
    ablation.run_ablation(cases)


def test_ablation_fails_without_a_control(cases):
  cases["cases"] = [c for c in cases["cases"] if c["kind"] != "invariant"]
  with pytest.raises(ablation.AblationError, match="no invariant case"):
    ablation.run_ablation(cases)


def test_ablation_reports_drift(cases, monkeypatch):
  for edit in (
      _with("excluded", "goldens", "benelux-in-emea"),
      _with(1, "expected", "context_off", "prompt_tokens"),
      _with("UNKNOWN", "expected", "context_on", "answers", "undo-window"),
  ):
    changed = copy.deepcopy(cases)
    edit(changed)
    with pytest.raises(ablation.AblationError, match="drift"):
      ablation.run_ablation(changed)

  files = schema.read_bundle()
  files[SEGMENT] += b"One more sentence.\n"
  monkeypatch.setattr(schema, "read_bundle", lambda: files)
  with pytest.raises(ablation.AblationError, match="drift"):
    ablation.run_ablation(cases)


# --------------------------------------------------------------------------
# Command line, in a fresh process
# --------------------------------------------------------------------------

# Runs a script as ``python script args`` would and then fails if it loaded
# the SDK or a Google client.
_RUN_SCRIPT = """
import os, runpy, sys
sys.argv = sys.argv[1:]
if sys.path[0] == "":  # not there with PYTHONSAFEPATH
  del sys.path[0]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
try:
  runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
  code = exc.code
banned = ("bigquery_agent_analytics", "google.")
loaded = [m for m in sys.modules if m.startswith(banned)]
sys.exit(f"loaded {loaded}" if loaded else code)
"""


def _run_script(name: str, *args: str) -> subprocess.CompletedProcess:
  env = {k: v for k, v in os.environ.items() if not k.startswith("GOOGLE_")}
  return subprocess.run(
      [sys.executable, "-c", _RUN_SCRIPT, str(DEMO / name), *args],
      capture_output=True,
      text=True,
      env=env,
      timeout=120,
  )


def test_cli_stage_m1():
  done = _run_script("run.py", "--stage", "m1")
  assert done.returncode == 0, done.stdout + done.stderr
  assert "SYNTHETIC" in done.stdout
  assert "FAIL" not in done.stdout


def test_cli_ablation(cases, tmp_path):
  done = _run_script("ablation.py", "--fixture", str(ablation.DEFAULT_FIXTURE))
  assert done.returncode == 0, done.stderr
  assert json.loads(done.stdout) == cases["expected"]

  cases["goldens"]["credit-limit"] = "500"
  changed = tmp_path / "cases.json"
  changed.write_text(json.dumps(cases), "utf-8")
  done = _run_script("ablation.py", "--fixture", str(changed))
  assert done.returncode == 1
  assert "drift" in done.stderr


# --------------------------------------------------------------------------
# Sibling isolation
# --------------------------------------------------------------------------


def test_sibling_load_ignores_and_restores_conflicting_modules(monkeypatch):
  monkeypatch.setattr(_compat, "_LOADED", {})
  fakes = {n: ModuleType(n) for n in ("contracts", "publication", "adapter")}
  for name, fake in fakes.items():
    monkeypatch.setitem(sys.modules, name, fake)
  attested = "okf_attested_computation"
  names = {p.stem for p in (EXAMPLES / attested).glob("*.py")} | {"adapter"}
  path = list(sys.path)
  modules = {n: sys.modules.get(n) for n in names}

  publication = _compat.load_sibling(attested, "publication")
  contracts = _compat.load_sibling(attested, "contracts")
  execute = _compat.load_sibling(attested, "execute")
  adapter = _compat.load_sibling("okf_bqaa_adapter", "adapter")

  assert publication.contracts is contracts
  assert execute.contracts is contracts
  assert Path(contracts.__file__).parent == EXAMPLES / attested
  assert adapter.LABEL.startswith("derived/demo")
  assert sys.path == path
  assert {n: sys.modules.get(n) for n in names} == modules


def test_failed_sibling_load_restores_everything(monkeypatch, tmp_path):
  example = tmp_path / "broken_example"
  example.mkdir()
  (example / "helper.py").write_text("")
  (example / "broken.py").write_text(
      "import sys\nimport helper\nsys.path.append('left behind')\n1 / 0\n"
  )
  monkeypatch.setattr(_compat, "EXAMPLES_DIR", tmp_path)
  monkeypatch.setattr(_compat, "_LOADED", {})
  path, modules = list(sys.path), dict(sys.modules)
  with pytest.raises(ZeroDivisionError):
    _compat.load_sibling("broken_example", "broken")
  assert sys.path == path
  assert dict(sys.modules) == modules


def test_sibling_run_is_not_loadable():
  with pytest.raises(ImportError, match="'run'"):
    _compat.load_sibling("okf_bqaa_adapter", "run")


@pytest.mark.parametrize("demo_first", [True, False])
def test_suites_pass_together_in_both_orders(demo_first):
  siblings = [
      "tests/examples/test_okf_bqaa_adapter.py",
      "tests/examples/test_okf_attested_computation.py",
  ]
  this = ["tests/examples/test_semantic_ontology_loop_m1.py"]
  files = this + siblings if demo_first else siblings + this
  done = subprocess.run(
      [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
      + ["-k", "not both_orders and not test_cli_", *files],
      cwd=ROOT,
      capture_output=True,
      text=True,
      timeout=300,
  )
  assert done.returncode == 0, done.stdout + done.stderr
