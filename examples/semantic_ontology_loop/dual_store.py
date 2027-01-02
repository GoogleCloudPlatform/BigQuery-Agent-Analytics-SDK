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

"""Local model of the two places a publication lives, and of who may read it.

A publication is one composite context: pages, snippets and the tables they are
drawn from. ``DualStore`` keeps it in

- a catalog entry with two aspects. ``okf`` describes the files of the bundle
  and ``okf-context-runtime`` pins the publication that is served. A push by
  the catalog CLI changes only the first one.
- the payload store, which holds the bytes that are served.

Reading needs two rights: to discover the entry, and to read every table the
publication is drawn from. Both are checked on each call, so an old
``context_ref`` gives no access by itself. SYNTHETIC, in memory, no Google
Cloud.
"""

from __future__ import annotations

import copy
import json
from typing import Any, NamedTuple

from semantic_ontology_loop import _compat
from semantic_ontology_loop import offline_store
from semantic_ontology_loop import schema
from semantic_ontology_loop import telemetry_linter

_lookup = _compat.load_sibling("okf_bqaa_adapter", "lookup")
ContractError = schema.ContractError

ENTRY_GROUP = schema.CONSTANTS["deployment_key"]
# Rank order of the types a publication may hold.
TYPE_ORDER = (
    "Metric",
    "Policy",
    "Customer Segment",
    "Semantic Action",
    "Snippet",
    "Trace Summary",
)
MAX_ITEMS = telemetry_linter.MAX_RANK
# Traces are provenance, not a table with an access list: what the gate lets
# into them holds no content.
_TRACES = schema.CONSTANTS["source_uri"].partition("?")[0] + "?"


class AccessDenied(Exception):
  """A refused call. It names the right that is missing and nothing else."""

  def __init__(self, scope: str):
    super().__init__(f"ACCESS_DENIED ({scope})")
    self.scope = scope


class LocalPolicy:
  """Grants as ``(principal, permission, resource)``."""

  def __init__(self, grants: set[tuple[str, str, str]]):
    # The keys of a dict like {grant: False} would all count as granted.
    if not isinstance(grants, (set, frozenset)) or not all(
        isinstance(grant, tuple)
        and len(grant) == 3
        and all(isinstance(part, str) and part for part in grant)
        for grant in grants
    ):
      raise ContractError("grants must be a set of tuples of 3 strings")
    self._grants = set(grants)

  def allows(self, principal: str, permission: str, resource: str) -> bool:
    return (principal, permission, resource) in self._grants

  def revoke(self, principal: str, permission: str, resource: str) -> None:
    self._grants.remove((principal, permission, resource))


class Publication(NamedTuple):
  context_ref: str
  publication_id: str
  snapshot_id: str
  tables: frozenset[str]


class Served(NamedTuple):
  context_ref: str
  payload: offline_store.Payload


def _links(path: str, meta: dict) -> list[Any]:
  """Everything the frontmatter says the concept is drawn from."""
  sources = meta.get("sources")
  if not isinstance(sources, list) or not sources:
    raise ContractError(f"{path} names no sources")
  if not all(isinstance(s, dict) and "resource" in s for s in sources):
    raise ContractError(f"{path} has a source without a resource")
  links = [s["resource"] for s in sources]
  return links + [meta["resource"]] if "resource" in meta else links


def _same(x: Any, y: Any) -> bool:
  """Equal as YAML. In Python, True == 1 == 1.0."""
  return schema.encode_concept({"": x}, "") == schema.encode_concept(
      {"": y}, ""
  )


def _check_snippets(concepts: dict[str, dict]) -> None:
  """A snippet may restate facts of the page it is about, never change them."""
  for path, meta in concepts.items():
    if meta["type"] != "Snippet":
      continue
    about, facts = meta.get("about"), meta.get("asserts")
    page = concepts.get(about) if isinstance(about, str) else None
    if page is None or page["type"] == "Snippet":
      raise ContractError(f"{path} is not about a page of the publication")
    if not isinstance(facts, dict) or not facts:
      raise ContractError(f"{path} asserts no fact")
    for key, value in facts.items():
      if key not in page or not _same(page[key], value):
        raise ContractError(f"{path} conflicts with {about} on {key}")


class DualStore:
  """Publishes contexts and serves them to callers who may read them."""

  def __init__(
      self, policy: LocalPolicy, manifests: dict[str, bytes] | None = None
  ):
    self._policy = policy
    given = schema.load_manifests() if manifests is None else manifests
    self._manifests = {name: bytes(raw) for name, raw in given.items()}
    resolver = json.loads(self._manifests["resolver-manifest"])
    self._tables = {
        link["authored"]: link["canonical"]
        for link in resolver["resolved"]
        if link["status"] == "resolved"
    }
    self._payloads = offline_store.PayloadStore()
    self._publications: dict[str, Publication] = {}
    self._refs: dict[str, str] = {}  # context_ref -> publication_id
    self._aspects: dict[str, dict] = {"okf": {}, "okf-context-runtime": {}}

  @property
  def aspects(self) -> dict[str, dict]:
    """A copy of the catalog entry: identities and hashes, no content."""
    return copy.deepcopy(self._aspects)

  # ------------------------------------------------------------------------
  # Access
  # ------------------------------------------------------------------------

  def _require(
      self, scope: str, principal: str, permission: str, resource: str
  ) -> None:
    try:
      allowed = self._policy.allows(principal, permission, resource)
    except Exception:  # an unreachable policy must deny, whatever it raises
      allowed = None
    # Raised out here so that the policy's own error, which may name the
    # caller, is not attached to this one.
    if allowed is None:
      raise AccessDenied("policy")
    if allowed is not True:
      raise AccessDenied(scope)

  def require_steward(self, principal: str) -> None:
    self._require("publish", principal, "publish", ENTRY_GROUP)

  def _serve(self, principal: str, publication_id: str | None) -> Served:
    self._require("discovery", principal, "discover", ENTRY_GROUP)
    if publication_id is None:  # an unknown ref looks like a hidden one
      raise AccessDenied("discovery")
    publication = self._publications[publication_id]
    for table in sorted(publication.tables):
      self._require("data", principal, "read", table)
    payload = self._payloads.read(publication.snapshot_id)
    return Served(publication.context_ref, payload)

  def current(self, principal: str) -> Served:
    """The pinned publication."""
    pins = self._aspects["okf-context-runtime"]
    return self._serve(principal, pins.get("publication_id"))

  def fetch(self, principal: str, context_ref: str) -> Served:
    """The publication of a ref, also an old one, under today's rights."""
    try:
      known = _lookup.lookup(context_ref, self._refs)["publication_id"]
    except _lookup.UnknownContextRefError:
      known = None
    return self._serve(principal, known)

  # ------------------------------------------------------------------------
  # Publishing
  # ------------------------------------------------------------------------

  def _bindings(self, concepts: dict[str, dict]) -> tuple[tuple[str, str], ...]:
    """Concept path and table, for every link the resolver manifest lists."""
    bindings = set()
    for path, meta in concepts.items():
      for link in _links(path, meta):
        if not isinstance(link, str):
          raise ContractError(f"{path} has a source that is not a link")
        if link in self._tables:
          bindings.add((path, self._tables[link]))
        elif not link.startswith(_TRACES):
          raise ContractError(f"{path} is drawn from an unresolved source")
    bound = {path for path, _ in bindings}
    metrics = {p for p, meta in concepts.items() if meta["type"] == "Metric"}
    if not metrics or not metrics <= bound:
      raise ContractError("every publication needs a metric, bound to a table")
    return tuple(sorted(bindings))

  def publish(self, principal: str, files: dict[str, bytes]) -> Publication:
    """Write the payload, then move both aspects to it.

    Every check comes before the first write, so a refused call changes
    nothing.
    """
    self.require_steward(principal)
    concepts = schema.decode_bundle(files)
    files = {path: bytes(raw) for path, raw in files.items()}
    if not {meta["type"] for meta in concepts.values()} <= set(TYPE_ORDER):
      raise ContractError("a concept has a type this demo does not serve")
    if len(files) > MAX_ITEMS:
      raise ContractError("a publication can't hold that many concepts")
    _check_snippets(concepts)
    bindings = self._bindings(concepts)
    tables = frozenset(table for _, table in bindings)
    pinned = self._aspects["okf-context-runtime"].get("publication_id")
    if pinned and self._publications[pinned].tables != tables:
      # A new table may be one that today's readers may not see, and without
      # one of the old tables more people could read the rest.
      raise ContractError("a publication can't change its source tables")

    ids = schema.compute_identities(files, self._manifests)
    ranked = sorted(
        files, key=lambda p: (TYPE_ORDER.index(concepts[p]["type"]), p)
    )
    publication = Publication(
        context_ref="okf:env-semantic-loop#" + ids["publication_id"][7:19],
        publication_id=ids["publication_id"],
        snapshot_id=ids["snapshot_id"],
        tables=tables,
    )
    self._payloads.write(
        publication.snapshot_id,
        offline_store.Payload(
            files=tuple((path, files[path]) for path in ranked),
            bindings=bindings,
            type_order=TYPE_ORDER,
            max_items=MAX_ITEMS,
        ),
    )
    self._publications[publication.publication_id] = publication
    self._refs[publication.context_ref] = publication.publication_id
    self._aspects = {
        "okf": _okf_aspect(ids),
        "okf-context-runtime": {
            "publication_id": publication.publication_id,
            "published_snapshot_id": publication.snapshot_id,
            "managed_by_profile": "semantic-ontology-loop",
            "managed_by_version": schema.CONSTANTS["profile_contract_version"],
        },
    }
    return publication

  def simulate_kcmd_push(self, files: dict[str, bytes]) -> None:
    """What a push by the catalog CLI does: update ``okf`` and nothing else."""
    schema.decode_bundle(files)
    ids = schema.compute_identities(files, self._manifests)
    self._aspects["okf"] = _okf_aspect(ids)


def _okf_aspect(ids: dict) -> dict:
  return {k: ids[k] for k in ("snapshot_id", "file_sha256")}
