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

"""Context ON/OFF check of the ablation harness, with no model involved.

One deterministic responder answers the same SYNTHETIC cases twice, without
and with the ``emea_nrr_v1`` bundle in its prompt. The responder gets the
prompt text only; the expected answers stay out here with the scoring, which
is an exact string match.

  python examples/semantic_ontology_loop/ablation.py --fixture \\
      examples/semantic_ontology_loop/fixtures/ablation_cases.json

The run fails if the bundle doesn't raise the score on the cases that need it,
if it changes an answer on the cases that don't, or if any answer, score or
token count differs from the ones pinned in the fixture. This tests the
harness. It says nothing about how much context helps a real model.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

if not __package__:  # run as a script
  sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from semantic_ontology_loop import schema  # noqa: E402

DEFAULT_FIXTURE = schema.FIXTURES / "ablation_cases.json"
KINDS = ("context_sensitive", "invariant")
UNKNOWN = "UNKNOWN"


class AblationError(Exception):
  """The ON/OFF comparison did not come out as pinned."""


def respond(prompt: str) -> str:
  """Return the value of the fact named on the last line, or ``UNKNOWN``."""
  text, _, fact = prompt.rpartition("\nFACT: ")
  found = re.search(rf"^ *{re.escape(fact)}: (.+)$", text, re.MULTILINE)
  return found.group(1).strip("'") if found else UNKNOWN


def count_tokens(prompt: str) -> int:
  """Whitespace-separated words, not a model's tokens."""
  return len(prompt.split())


def run_arm(fixture: dict, *, context_enabled: bool) -> dict:
  """Answer every case once and score the answers against the goldens."""
  context = ""
  if context_enabled:
    files = schema.read_bundle()
    schema.decode_bundle(files)
    context = "\n".join(raw.decode("utf-8") for raw in files.values())
  answers = {}
  correct = dict.fromkeys(KINDS, 0)
  tokens = 0
  for case in fixture["cases"]:
    prompt = "\n".join(
        [context, case["evidence"], case["question"], f"FACT: {case['fact']}"]
    )
    tokens += count_tokens(prompt)
    answers[case["id"]] = respond(prompt)
    if answers[case["id"]] == fixture["goldens"].get(case["id"]):
      correct[case["kind"]] += 1
  return {"answers": answers, "correct": correct, "prompt_tokens": tokens}


def run_ablation(fixture: dict) -> dict:
  """Run both arms and raise ``AblationError`` unless they match the pins."""
  off = run_arm(fixture, context_enabled=False)
  on = run_arm(fixture, context_enabled=True)
  if on["correct"]["context_sensitive"] <= off["correct"]["context_sensitive"]:
    raise AblationError("context did not raise the context-sensitive score")
  controls = [c["id"] for c in fixture["cases"] if c["kind"] == "invariant"]
  if not controls:
    raise AblationError("the fixture has no invariant case")
  changed = [i for i in controls if on["answers"][i] != off["answers"][i]]
  if changed:
    raise AblationError(f"context changed the invariant answers {changed}")
  result = {"context_off": off, "context_on": on}
  if result != fixture["expected"]:
    raise AblationError(
        f"drift from the pinned result; got {json.dumps(result)}"
    )
  return result


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
  args = parser.parse_args(argv)
  try:
    result = run_ablation(json.loads(args.fixture.read_text("utf-8")))
  except AblationError as exc:
    print(f"FAILED {exc}", file=sys.stderr)
    return 1
  print(json.dumps(result, indent=2))
  return 0


if __name__ == "__main__":
  sys.exit(main())
