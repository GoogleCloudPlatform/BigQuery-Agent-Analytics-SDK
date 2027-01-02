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

"""Draft queue for a steward, and the three functions an agent gets.

``ontology_search``, ``ontology_submit_feedback`` and ``ontology_create_page``
are plain Python methods shaped like the MCP tools of that name; there is no
MCP server. A change reaches the served context only when a steward publishes
its draft.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
from typing import Callable, NamedTuple

from semantic_ontology_loop import schema
from semantic_ontology_loop import telemetry_linter
from semantic_ontology_loop.dual_store import DualStore
from semantic_ontology_loop.dual_store import Publication

ContractError = schema.ContractError


class Draft(NamedTuple):
  draft_id: str
  state: str  # DRAFT or PUBLISHED
  files: tuple[tuple[str, bytes], ...]
  base: tuple[tuple[str, bytes | None], ...]  # what was served at the time


class StewardQueue:
  """Holds drafts until a steward publishes them.

  ``sink`` receives the telemetry of searches, which is checked by the M1 gate.
  """

  def __init__(self, store: DualStore, sink: Callable[[dict], None]):
    self._store = store
    self._sink = sink
    self._drafts: dict[str, Draft] = {}
    self._citations: Counter[tuple[str, str]] = Counter()

  # ------------------------------------------------------------------------
  # What the agent can call
  # ------------------------------------------------------------------------

  def ontology_search(self, principal: str, query: str) -> dict:
    """Return the pinned context if a word of ``query`` occurs in it.

    The context comes whole and in its pinned order, so ``context_ref`` says
    exactly what the caller saw.
    """
    context_ref, payload = self._store.current(principal)
    if not isinstance(query, str):
      raise ContractError("the query must be text")
    texts = [raw.decode("utf-8") for _, raw in payload.files]
    words = set(re.findall(r"\w{3,}", query.lower()))
    if not words & set(re.findall(r"\w{3,}", " ".join(texts).lower())):
      return {"context_ref": context_ref, "items": []}
    gate = telemetry_linter.TelemetryGate(self._sink, context_ref)
    items = [{"rank": n, "text": text} for n, text in enumerate(texts, 1)]
    for item in items:
      gate.emit(
          {
              "kind": telemetry_linter.KIND_RETRIEVE,
              "context_ref": context_ref,
              "rank": item["rank"],
              "status": "OK",
          }
      )
    return {"context_ref": context_ref, "items": items}

  def ontology_submit_feedback(
      self, principal: str, context_ref: str, rank: int
  ) -> None:
    """Count one citation of the item at ``rank``. That is all it does."""
    files = self._store.fetch(principal, context_ref).payload.files
    if type(rank) is not int or not 1 <= rank <= len(files):
      raise ContractError("the context has no item of that rank")
    self._citations[context_ref, files[rank - 1][0]] += 1

  def ontology_create_page(self, principal: str, path: str, text: str) -> dict:
    """Propose one new or changed file. It is kept as a draft."""
    try:
      raw = text.encode("utf-8")
    except (AttributeError, UnicodeEncodeError):  # not text, or half a pair
      raw = None
    draft_id = self.submit(principal, {path: raw})
    return {"draft_id": draft_id, "state": "DRAFT"}

  # ------------------------------------------------------------------------
  # Drafts
  # ------------------------------------------------------------------------

  def submit(self, principal: str, files: dict[str, bytes]) -> str:
    """Keep ``files`` as one draft and return its ID. Only stewards see it."""
    served = dict(self._store.current(principal).payload.files)
    if not files:
      raise ContractError("the draft changes nothing")
    for meta in schema.decode_bundle(files).values():
      if (meta.get("origin"), meta.get("status")) != ("derived", "draft"):
        raise ContractError("a draft must be marked derived and draft")
    draft = Draft(
        draft_id=f"draft-{len(self._drafts) + 1}",
        state="DRAFT",
        files=tuple((path, bytes(raw)) for path, raw in files.items()),
        base=tuple((path, served.get(path)) for path in files),
    )
    self._drafts[draft.draft_id] = draft
    return draft.draft_id

  def draft_from_checkout(self, principal: str, directory: Path) -> str:
    """Submit what differs between a checked-out bundle and the served one.

    ``directory`` can be a Git checkout; no git command is run. A file that is
    missing there stays published.
    """
    served = dict(self._store.current(principal).payload.files)
    files = schema.read_bundle(directory)
    return self.submit(
        principal, {p: raw for p, raw in files.items() if served.get(p) != raw}
    )

  # ------------------------------------------------------------------------
  # What the steward can call
  # ------------------------------------------------------------------------

  def _served(self, principal: str) -> dict[str, bytes]:
    """The served files, for a steward who may also read them."""
    self._store.require_steward(principal)
    return dict(self._store.current(principal).payload.files)

  def drafts(self, principal: str) -> tuple[Draft, ...]:
    """All drafts. They hold served files, so the caller must see those too."""
    self._served(principal)
    return tuple(self._drafts.values())

  def citations(self, principal: str) -> dict[tuple[str, str], int]:
    """Citations per ``(context_ref, path)``. Many don't mean it was right."""
    self._served(principal)
    return dict(self._citations)

  def publish(self, principal: str, draft_id: str) -> Publication:
    """Publish the served files with the draft on top of them.

    If that is refused, the draft stays a ``DRAFT``.
    """
    served = self._served(principal)
    draft = self._drafts.get(draft_id)
    if draft is None or draft.state != "DRAFT":
      raise ContractError("there is no open draft with this ID")
    if any(served.get(path) != raw for path, raw in draft.base):
      raise ContractError("a file changed after the draft was made")
    publication = self._store.publish(
        principal, {**served, **dict(draft.files)}
    )
    self._drafts[draft_id] = draft._replace(state="PUBLISHED")
    return publication
