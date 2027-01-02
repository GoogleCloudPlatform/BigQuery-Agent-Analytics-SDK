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

"""OKF concept codec, identities, and the contract for one governed action.

Three parts, all on SYNTHETIC data:

- ``encode_concept`` / ``decode_concept`` write and read OKF v0.2 concept files
  in one fixed form, so reading a file and writing it again gives the same bytes.
- ``compute_identities`` runs the ``okf_bqaa_adapter`` identity chain with this
  example's own resolver manifest and keys.
- ``CreditLedger`` applies ``apply_emea_retention_credit`` to an in-memory
  ledger. The action declares the four properties of the Apache Ossie actions
  draft. The draft is still changing, so ``ACTION_SCHEMA`` names the version of
  the fields used here. This is not an implementation of that draft.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path
import re
from typing import Any, NamedTuple

from semantic_ontology_loop import _compat
import yaml

_adapter = _compat.load_sibling("okf_bqaa_adapter", "adapter")
_contracts = _compat.load_sibling("okf_attested_computation", "contracts")
ContractError = _contracts.ContractError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
V1_BUNDLE = FIXTURES / "emea_nrr_v1" / "bundle"
V1_IDENTITIES = FIXTURES / "emea_nrr_v1" / "identities.json"
V2_BUNDLE = FIXTURES / "emea_nrr_v2" / "bundle"
V2_IDENTITIES = FIXTURES / "emea_nrr_v2" / "identities.json"
RESOLVER_MANIFEST = FIXTURES / "manifests" / "resolver-manifest.json"

CONSTANTS = {
    "bundle_key": "semantic-ontology-loop-emea-nrr-synthetic",
    "source_uri": (
        "bqaa://synthetic-emea-finance.agent_analytics.agent_events"
        "?session_id=synthetic-week-0"
    ),
    "revision": "synthetic-week-0",
    "deployment_key": "synthetic-emea-finance/eu/semantic-ontology-loop",
    "compiler_semantics_version": _adapter.COMPILER_SEMANTICS_VERSION,
    "profile_contract_version": _adapter.PROFILE_CONTRACT_VERSION,
}


# --------------------------------------------------------------------------
# OKF concept codec
# --------------------------------------------------------------------------

_PATH_RE = re.compile(r"[a-z0-9-]+/[a-z0-9-]+\.md")


def encode_concept(meta: dict, body: str) -> bytes:
  """Write one concept file. Every emitter option is fixed here."""
  frontmatter = yaml.safe_dump(
      meta,
      sort_keys=True,
      default_flow_style=False,
      default_style=None,
      allow_unicode=True,
      indent=2,
      width=80,
      line_break="\n",
  )
  return f"---\n{frontmatter}---\n{body}".encode("utf-8")


def decode_concept(raw: bytes) -> tuple[dict, str]:
  """Read one concept file, refusing any that would not be written back as is.

  That covers what YAML loading hides: CRLF, comments, unsorted or duplicate
  keys, other quoting. OKF allows those forms; this example's fixtures don't
  use them.
  """
  if not isinstance(raw, (bytes, bytearray)):
    raise ContractError("a concept file must be given as bytes")
  try:
    frontmatter, body = _adapter.split_frontmatter(raw.decode("utf-8"))
    meta = yaml.safe_load(frontmatter)
  except (ValueError, yaml.YAMLError) as exc:
    raise ContractError("concept has no readable frontmatter") from exc
  if not isinstance(meta, dict) or not isinstance(meta.get("type"), str):
    raise ContractError("concept frontmatter needs a type")
  if encode_concept(meta, body) != raw:
    raise ContractError("concept is not in the form encode_concept writes")
  return meta, body


def read_bundle(directory: Path = V1_BUNDLE) -> dict[str, bytes]:
  """Bundle-relative path -> file bytes.

  A link could point out of ``directory``, so it is refused. ``rglob`` doesn't
  go into linked folders.
  """
  paths = sorted(directory.rglob("*.md"))
  if any(p.is_symlink() or not p.is_file() for p in paths):
    raise ContractError("a bundle may hold only regular .md files")
  return {p.relative_to(directory).as_posix(): p.read_bytes() for p in paths}


def decode_bundle(files: dict[str, bytes]) -> dict[str, dict]:
  """Bundle-relative path -> frontmatter, for files that round-trip.

  Names such as ``index.md`` are refused, because the adapter gives those files
  no ID of their own.
  """
  for path in files:
    if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
      raise ContractError("a concept path must look like <folder>/<name>.md")
  return {path: decode_concept(raw)[0] for path, raw in files.items()}


def load_manifests(resolver: Path = RESOLVER_MANIFEST) -> dict[str, bytes]:
  """The adapter's generic manifests with this example's resolver manifest."""
  return {
      **_adapter.load_manifests(),
      "resolver-manifest": resolver.read_bytes(),
  }


def compute_identities(
    files: dict[str, bytes], manifests: dict[str, bytes] | None = None
) -> dict:
  return _adapter.compute_identities(
      files, CONSTANTS, load_manifests() if manifests is None else manifests
  )


# --------------------------------------------------------------------------
# Action contract
# --------------------------------------------------------------------------

ACTION_SCHEMA = "semantic-ontology-loop/action-v1"
ACTION_PATH = "actions/apply-emea-retention-credit.md"
_ACTION_REF_RE = re.compile(r"act:[a-z0-9-]{1,64}")


def _exact_keys(obj: Any, keys: tuple[str, ...], what: str) -> dict:
  _contracts.require_keys(obj, keys, what)
  if len(obj) != len(keys):
    raise ContractError(f"{what} has keys other than {sorted(keys)}")
  return obj


def _positive(value: Any, what: str) -> Decimal:
  amount = Decimal(_contracts.decimal_string(value))
  if amount <= 0:
    raise ContractError(f"{what} must be positive")
  return amount


def _require_seconds(now: Any) -> None:
  if type(now) is not int:
    raise ContractError("now must be a whole number of seconds")


def _require_type(concepts: dict, path: Any, type_: str, what: str) -> None:
  """A grounded value is the path of a concept in the bundle, never an ID."""
  if not isinstance(path, str) or concepts.get(path, {}).get("type") != type_:
    raise ContractError(f"{what} is not a {type_} concept in the bundle")


def _require_text(value: object, name: str) -> None:
  if not isinstance(value, str) or not value:
    raise ContractError(f"{name} must be a non-empty string")


def validate_action(action: dict, concepts: dict[str, dict]) -> None:
  """Check the four declared properties of the action's frontmatter."""
  _contracts.require_keys(
      action,
      (
          "action",
          "action_schema",
          "grounded_inputs",
          "declared_impact",
          "deterministic_rules",
          "reversibility",
      ),
      "action",
  )
  if action["action_schema"] != ACTION_SCHEMA:
    raise ContractError("unsupported action_schema")
  _require_text(action["action"], "action")

  inputs = _exact_keys(
      action["grounded_inputs"], ("segment",), "grounded_inputs"
  )
  if inputs["segment"] not in [c["type"] for c in concepts.values()]:
    raise ContractError("grounded_inputs must name concept types of the bundle")

  impacts = action["declared_impact"]
  if not isinstance(impacts, list) or not impacts:
    raise ContractError("declared_impact must be a non-empty list")
  for impact in impacts:
    _exact_keys(impact, ("metric", "operation", "target"), "declared_impact")
    _require_type(concepts, impact["metric"], "Metric", "declared metric")
    _require_text(impact["operation"], "declared operation")
    _require_text(impact["target"], "declared target")

  rules = _exact_keys(
      action["deterministic_rules"], ("max_amount_eur",), "deterministic_rules"
  )
  _positive(rules["max_amount_eur"], "max_amount_eur")

  # The Ossie draft accepts an undo window or a confirmation. This action
  # must declare both.
  undo = _exact_keys(
      action["reversibility"],
      ("confirmation", "undo_action", "undo_window_seconds"),
      "reversibility",
  )
  if undo["confirmation"] != "required":
    raise ContractError("the action must require a human confirmation")
  _require_text(undo["undo_action"], "undo_action")
  window = undo["undo_window_seconds"]
  if type(window) is not int or window <= 0:
    raise ContractError("undo_window_seconds must be a positive integer")


def validate_request(
    action: dict, request: dict, concepts: dict[str, dict]
) -> str:
  """Check one request against the action; return its amount as a string."""
  _exact_keys(
      request,
      ("action", "action_ref", "amount_eur", "operation", "segment"),
      "request",
  )
  if request["action"] != action["action"]:
    raise ContractError("request names another action")
  ref = request["action_ref"]
  if not isinstance(ref, str) or not _ACTION_REF_RE.fullmatch(ref):
    raise ContractError("action_ref must look like act:<id>")
  if request["operation"] not in [
      i["operation"] for i in action["declared_impact"]
  ]:
    raise ContractError("the operation is not in declared_impact")
  _require_type(
      concepts,
      request["segment"],
      action["grounded_inputs"]["segment"],
      "segment",
  )
  amount = _positive(request["amount_eur"], "amount_eur")
  if amount > Decimal(action["deterministic_rules"]["max_amount_eur"]):
    raise ContractError("amount_eur is over max_amount_eur")
  return _contracts.decimal_string(amount)


# --------------------------------------------------------------------------
# Approval and the SYNTHETIC ledger
# --------------------------------------------------------------------------


class Approval(NamedTuple):
  """A steward's approval of one exact request.

  It is a plain record, not signed. Whoever calls the ledger is trusted to
  pass only approvals a steward gave.
  """

  approval_request_digest: str
  approver_id: str
  expires_at: int
  single_use_nonce: str


class LedgerEntry(NamedTuple):
  """One credit, or its undo. ``approver_id`` is who approved the credit."""

  action: str
  action_ref: str
  segment: str
  amount_eur: str
  approver_id: str
  at: int


def request_digest(request: dict) -> str:
  """Digest of the whole request, so any edit after approval changes it."""
  return _contracts.digest("semantic-ontology-loop:approval-request", request)


class CreditLedger:
  """Append-only, in-memory and SYNTHETIC. No money moves.

  Each call checks everything before it writes, so a refused call leaves
  ``entries`` as it was. Times are whole seconds and come from the caller.
  """

  def __init__(self, action: dict, concepts: dict, approvers: frozenset[str]):
    validate_action(action, concepts)
    # A plain string would count each of its letters as an approver.
    if not isinstance(approvers, (set, frozenset)):
      raise ContractError("approvers must be a set of ids")
    for approver in approvers:
      _require_text(approver, "approver")
    # Copies, so a later edit by the caller can't raise the declared limit or
    # add an approver.
    self._action, self._concepts = copy.deepcopy((action, concepts))
    self._approvers = frozenset(approvers)
    self._used_nonces: set[str] = set()
    self.entries: list[LedgerEntry] = []

  @property
  def live_action_executions(self) -> int:
    """Credits and undos written so far."""
    return len(self.entries)

  def apply(
      self, request: dict, approval: Approval | None, now: int
  ) -> LedgerEntry:
    """Write one approved credit, or raise and write nothing."""
    _require_seconds(now)
    amount = validate_request(self._action, request, self._concepts)
    if request["operation"] != "INSERT":
      raise ContractError("the ledger is append-only")
    if not isinstance(approval, Approval):
      raise ContractError("the request needs an approval")
    if approval.approval_request_digest != request_digest(request):
      raise ContractError("the approval is for another request")
    approver = approval.approver_id
    if not isinstance(approver, str) or approver not in self._approvers:
      raise ContractError("the approver is not allowed to approve this action")
    # An expiry that is not whole seconds, such as inf or NaN, is no expiry.
    if type(approval.expires_at) is not int or now >= approval.expires_at:
      raise ContractError("the approval has expired")
    nonce = approval.single_use_nonce
    if not isinstance(nonce, str) or not nonce or nonce in self._used_nonces:
      raise ContractError("the approval has no unused nonce")
    if any(e.action_ref == request["action_ref"] for e in self.entries):
      raise ContractError("action_ref is already in the ledger")
    entry = LedgerEntry(
        action=self._action["action"],
        action_ref=request["action_ref"],
        segment=request["segment"],
        amount_eur=amount,
        approver_id=approver,
        at=now,
    )
    self._used_nonces.add(nonce)
    self.entries.append(entry)
    return entry

  def undo(self, action_ref: str, now: int) -> LedgerEntry:
    """Write the reversing entry of one credit, once and inside its window."""
    _require_seconds(now)
    found = [e for e in self.entries if e.action_ref == action_ref]
    if len(found) != 1:
      raise ContractError("action_ref has no credit left to undo")
    credit = found[0]
    undo = self._action["reversibility"]
    if not 0 <= now - credit.at < undo["undo_window_seconds"]:
      raise ContractError("the undo window is closed")
    entry = credit._replace(
        action=undo["undo_action"], amount_eur=f"-{credit.amount_eur}", at=now
    )
    self.entries.append(entry)
    return entry
