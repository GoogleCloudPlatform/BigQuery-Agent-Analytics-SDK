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

"""CLI for the semantic ontology loop demo. Only stage ``m1`` exists so far.

  python examples/semantic_ontology_loop/run.py --stage m1

Everything is SYNTHETIC and in memory: no network, no credentials, no model
and no files written. The exit status is 0 only if each step below does what
it should, including the two that must be refused.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Callable

if not __package__:  # run as a script
  sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from semantic_ontology_loop import ablation  # noqa: E402
from semantic_ontology_loop import schema  # noqa: E402
from semantic_ontology_loop import telemetry_linter  # noqa: E402

NOW = 1_790_000_000  # fixed, so every run prints the same
STEWARD = "steward@example.test"


def _check(label: str, ok: bool) -> None:
  print(f"{'ok  ' if ok else 'FAIL'} {label}")
  if not ok:
    raise SystemExit(1)


def _refuses(call: Callable[[], object]) -> bool:
  try:
    call()
  except (schema.ContractError, telemetry_linter.TelemetryRejected):
    return True
  return False


def run_m1() -> None:
  files = schema.read_bundle()
  concepts = schema.decode_bundle(files)
  _check(f"{len(files)} concept files round-trip byte for byte", bool(files))
  ids = schema.compute_identities(files)
  pinned = json.loads(schema.V1_IDENTITIES.read_text("utf-8"))
  _check(
      f"snapshot_id {ids['snapshot_id']} matches the pinned one",
      all(pinned[k] == v for k, v in ids.items()),
  )

  request = {
      "action": "apply_emea_retention_credit",
      "action_ref": "act:synthetic-week-0",
      "amount_eur": "20",
      "operation": "INSERT",
      "segment": "segments/benelux-renewals.md",
  }
  approval = schema.Approval(
      approval_request_digest=schema.request_digest(request),
      approver_id=STEWARD,
      expires_at=NOW + 300,
      single_use_nonce="synthetic-nonce-1",
  )
  ledger = schema.CreditLedger(
      concepts[schema.ACTION_PATH], concepts, frozenset({STEWARD})
  )
  context_ref = "okf:env-semantic-loop#" + ids["publication_id"][7:19]
  events: list[dict] = []
  gate = telemetry_linter.TelemetryGate(
      events.append, context_ref, request["action_ref"]
  )

  ledger.apply(request, approval, NOW)
  event = {
      "kind": telemetry_linter.KIND_ACTION,
      "action": request["action"],
      "action_ref": request["action_ref"],
      "context_ref": context_ref,
      "status": "APPLIED",
  }
  gate.emit(event)
  _check(
      "the approved credit is written once, and so is its event",
      ledger.live_action_executions == 1 and events == [event],
  )
  _check(
      "the same approval is refused a second time",
      _refuses(lambda: ledger.apply(request, approval, NOW))
      and ledger.live_action_executions == 1,
  )
  _check(
      "an event with an sql key is refused and not written",
      _refuses(lambda: gate.emit({**event, "sql": "SELECT 1"}))
      and events == [event],
  )

  result = ablation.run_ablation(
      json.loads(ablation.DEFAULT_FIXTURE.read_text("utf-8"))
  )
  for arm, scores in result.items():
    print(f"     {arm}: {scores['correct']}, {scores['prompt_tokens']} words")
  print("ok   the ablation matches its pinned result")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  parser.add_argument("--stage", choices=("m1",), required=True)
  parser.parse_args(argv)
  print("SYNTHETIC demo data, nothing leaves this process")
  try:
    run_m1()
  except (schema.ContractError, ablation.AblationError) as exc:
    print(f"FAIL {exc}")
    return 1
  return 0


if __name__ == "__main__":
  sys.exit(main())
