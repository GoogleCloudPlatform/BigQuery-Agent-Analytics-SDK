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

"""CLI for the semantic ontology loop demo. Stages ``m1`` and ``m2`` exist.

  python examples/semantic_ontology_loop/run.py --stage m1
  python examples/semantic_ontology_loop/run.py --stage m2

Everything is SYNTHETIC and in memory: no network, no credentials, no model
and no files written. The exit status is 0 only if each step below does what
it should, including those that must be refused.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from datetime import timezone
import json
from pathlib import Path
import sys
from typing import Callable

if not __package__:  # run as a script
  sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from semantic_ontology_loop import ablation  # noqa: E402
from semantic_ontology_loop import dual_store  # noqa: E402
from semantic_ontology_loop import offline_store  # noqa: E402
from semantic_ontology_loop import schema  # noqa: E402
from semantic_ontology_loop import steward_queue  # noqa: E402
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


def run_m2() -> None:
  # Imported here because only this stage needs the SDK.
  from semantic_ontology_loop import compiler

  from bigquery_agent_analytics import TraceFilter

  def denied(scope: str, call: Callable[[], object]) -> bool:
    try:
      call()
    except dual_store.AccessDenied as exc:
      return exc.scope == scope
    return False

  analyst = "analyst@example.test"
  table = "bq://synthetic-emea-finance.revenue.renewal_cohort"
  policy = dual_store.LocalPolicy(
      {
          (person, permission, resource)
          for person in (analyst, STEWARD)
          for permission, resource in (
              ("discover", dual_store.ENTRY_GROUP),
              ("read", table),
          )
      }
      | {(STEWARD, "publish", dual_store.ENTRY_GROUP)}
  )
  store = dual_store.DualStore(policy)
  events: list[dict] = []
  queue = steward_queue.StewardQueue(store, events.append)
  v1_files = schema.read_bundle()
  v2_files = schema.read_bundle(schema.V2_BUNDLE)

  v1 = store.publish(STEWARD, v1_files)
  found = queue.ontology_search(analyst, "What was EMEA net revenue retention?")
  _check(
      f"{v1.context_ref} is published, and a search finds it",
      found["context_ref"] == v1.context_ref
      and len(found["items"]) == len(events) == len(v1_files),
  )

  rows = offline_store.load_fixture(compiler.WEEK_0_EVENTS).rows
  derived, derived_ids = compiler.compile_session(
      compiler.offline_client(rows),
      TraceFilter(
          user_id="synthetic-user-1",
          start_time=datetime(2026, 9, 21, tzinfo=timezone.utc),
          limit=10,
      ),
      "synthetic-week-0",
      v1.context_ref,
      "act:synthetic-week-0",
  )
  (path,) = derived
  print(f"     derived snapshot_id {derived_ids['snapshot_id']}")
  _check(
      f"the Week 0 session compiles to {path}, the bundle stays as it was",
      path not in v1_files and schema.read_bundle() == v1_files,
  )

  queue.submit(analyst, derived)
  benelux = queue.draft_from_checkout(analyst, schema.V2_BUNDLE)
  _check(
      "two drafts wait for the steward, and a search still returns the same",
      [d.state for d in queue.drafts(STEWARD)] == ["DRAFT", "DRAFT"]
      and queue.ontology_search(analyst, "Benelux") == found,
  )
  _check(
      "the analyst can't publish a draft",
      denied("publish", lambda: queue.publish(analyst, benelux)),
  )
  snippet = "snippets/benelux-filter.md"
  alone = queue.ontology_create_page(
      analyst, snippet, v2_files[snippet].decode("utf-8")
  )
  _check(
      "a snippet that conflicts with the published policy is refused",
      _refuses(lambda: queue.publish(STEWARD, alone["draft_id"])),
  )

  pins = store.aspects["okf-context-runtime"]
  store.simulate_kcmd_push(v2_files)
  _check(
      "a catalog push changes okf, but neither the pins nor what is served",
      store.aspects["okf"]["snapshot_id"] != v1.snapshot_id
      and store.aspects["okf-context-runtime"] == pins
      and queue.ontology_search(analyst, "Benelux") == found,
  )

  v2 = queue.publish(STEWARD, benelux)
  pinned = json.loads(schema.V2_IDENTITIES.read_text("utf-8"))
  _check(
      f"{v2.context_ref} is published from the draft and matches its pin",
      v2.publication_id == pinned["publication_id"]
      and store.current(analyst).context_ref == v2.context_ref,
  )
  _check(
      f"{v1.context_ref} still gives the bytes of Week 0",
      dict(store.fetch(analyst, v1.context_ref).payload.files) == v1_files,
  )

  policy.revoke(analyst, "read", table)
  _check(
      "without access to the table, the analyst gets neither of them",
      denied("data", lambda: store.fetch(analyst, v1.context_ref))
      and denied("data", lambda: queue.ontology_search(analyst, "Benelux")),
  )


STAGES = {"m1": run_m1, "m2": run_m2}


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  parser.add_argument("--stage", choices=STAGES, required=True)
  args = parser.parse_args(argv)
  print("SYNTHETIC demo data, nothing leaves this process")
  try:
    STAGES[args.stage]()
  except (schema.ContractError, ablation.AblationError) as exc:
    print(f"FAIL {exc}")
    return 1
  return 0


if __name__ == "__main__":
  sys.exit(main())
