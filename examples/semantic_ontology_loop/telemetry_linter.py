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

"""Gate that checks a telemetry event before anything is written.

``TelemetryGate.emit`` passes an event to its sink only if the event has
exactly the fields listed for its kind and every value is allowed. A value is
a bounded rank, one of a fixed set of words, or a ref equal to the one this
run is bound to. No field takes free text, so a list, a JSON string or a
base64 string has nowhere to go.

The ``NEVER_EMIT`` scan of ``okf_bqaa_adapter/lookup.py`` runs first, at any
depth. The field check would refuse those events too; the scan makes the error
say which key leaked. Errors never repeat other keys or values, because an
error message can end up in a log as well.
"""

from __future__ import annotations

from functools import partial
from operator import contains
from typing import Any, Callable

from semantic_ontology_loop import _compat

_adapter = _compat.load_sibling("okf_bqaa_adapter", "adapter")
_lookup = _compat.load_sibling("okf_bqaa_adapter", "lookup")

KIND_RETRIEVE = _adapter.KIND_RETRIEVE
KIND_ACTION = "okf-context:semantic-action"
MAX_RANK = 100
ACTIONS = ("apply_emea_retention_credit", "undo_emea_retention_credit")


class TelemetryRejected(ValueError):
  """The event was not written."""


def _rank(value: Any) -> bool:
  return type(value) is int and 1 <= value <= MAX_RANK


class TelemetryGate:
  """Checks events for one run, bound to its context and action refs."""

  def __init__(
      self,
      sink: Callable[[dict], None],
      context_ref: str,
      action_ref: str | None = None,
  ):
    self._sink = sink
    context = partial(_adapter.refs_bound, context_ref)
    self._fields = {
        KIND_RETRIEVE: {
            "context_ref": context,
            "rank": _rank,
            "status": partial(contains, ("OK", "ERROR")),
        },
        KIND_ACTION: {
            "action": partial(contains, ACTIONS),
            "action_ref": partial(_adapter.refs_bound, action_ref),
            "context_ref": context,
            "status": partial(contains, ("APPLIED", "REJECTED", "UNDONE")),
        },
    }

  def emit(self, event: dict) -> None:
    """Write a copy of ``event``, or raise and write nothing."""
    leaked = _lookup.never_emit_violations(event)
    if leaked:
      raise TelemetryRejected(f"event carries never-emit keys {leaked}")
    if not isinstance(event, dict):
      raise TelemetryRejected("event is not a mapping")
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in self._fields:
      raise TelemetryRejected("event kind is not on the allowlist")
    fields = self._fields[kind]
    expected = {"kind", *fields}
    if set(event) != expected:
      raise TelemetryRejected(f"event keys must be {sorted(expected)}")
    for name, allowed in fields.items():
      if not allowed(event[name]):
        raise TelemetryRejected(f"value of {name} is not allowed")
    self._sink(dict(event))
