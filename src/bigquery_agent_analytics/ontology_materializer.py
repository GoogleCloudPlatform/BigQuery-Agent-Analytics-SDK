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

"""Physical table materialization + routing for ontology-driven graphs.

Provides ``OntologyMaterializer`` — takes an ``ExtractedGraph`` produced
by ``OntologyGraphManager`` and persists nodes and edges into BigQuery
tables according to the ontology binding configuration.

Each entity maps to one physical table (``binding.source``), and each
relationship maps to one physical table.  Persistence follows the
same delete-then-insert idempotency pattern as V3's
``ContextGraphManager``.

Example usage::

    from bigquery_agent_analytics.resolved_spec import load_resolved_graph
    from bigquery_agent_analytics.ontology_graph import OntologyGraphManager
    from bigquery_agent_analytics.ontology_materializer import (
        OntologyMaterializer,
    )

    spec = load_resolved_graph("examples/ymgo_graph_spec.yaml", env="p.d")
    mgr = OntologyGraphManager(
        project_id="my-project", dataset_id="analytics", spec=spec,
    )
    graph = mgr.extract_graph(session_ids=["sess-1"])

    mat = OntologyMaterializer(
        project_id="my-project", dataset_id="analytics", spec=spec,
    )
    mat.create_tables()
    result = mat.materialize(graph, session_ids=["sess-1"])
    print(result)  # {"mako_DecisionPoint": 3, "CandidateEdge": 5, ...}
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import contextlib
import dataclasses
import datetime
import logging
import re
from typing import Any, Optional
import uuid

from google.api_core.exceptions import Forbidden
from google.api_core.exceptions import NotFound
from google.api_core.exceptions import Unauthorized
from google.cloud import bigquery

from ._ontology_routing import build_name_to_column
from ._ontology_routing import normalize_property_value
from ._ontology_routing import parse_key_segment
from ._telemetry import LabeledBigQueryClient
from ._telemetry import make_bq_client
from ._telemetry import with_sdk_labels
from .extracted_models import ExtractedEdge
from .extracted_models import ExtractedGraph
from .extracted_models import ExtractedNode
from .resolved_spec import resolve_from_graph_spec
from .resolved_spec import ResolvedEntity
from .resolved_spec import ResolvedGraph


def _ensure_resolved(spec):
  """Accept either ResolvedGraph or legacy GraphSpec, return ResolvedGraph."""
  if isinstance(spec, ResolvedGraph):
    return spec
  return resolve_from_graph_spec(spec)


from .resolved_spec import ResolvedRelationship

logger = logging.getLogger("bigquery_agent_analytics." + __name__)

# Tables written at once. The BigQuery client keeps up to 10 connections.
_TABLE_WORKERS = 8


# ------------------------------------------------------------------ #
# Materialization status dataclasses                                   #
# ------------------------------------------------------------------ #


@dataclasses.dataclass
class TableStatus:
  """Status of a single table materialization operation.

  Attributes:
      table_ref: Fully qualified BigQuery table reference.
      rows_attempted: Number of rows attempted for insert.
      rows_inserted: Number of rows successfully inserted.
      cleanup_status: One of 'deleted', 'delete_failed', or 'skipped'.
      insert_status: One of 'inserted' or 'insert_failed'.
      idempotent: True only if cleanup succeeded before insert.
      insert_error: Short reason for an insert failure, or None on success.
          BigQuery error messages can quote rejected cell values, which may
          also appear in the propagated ``error_detail`` and ``report_json``
          and in the job logs.
  """

  table_ref: str
  rows_attempted: int
  rows_inserted: int
  cleanup_status: str  # 'deleted' | 'delete_failed' | 'skipped'
  insert_status: str  # 'inserted' | 'insert_failed'
  idempotent: bool  # True only if cleanup succeeded before insert
  insert_error: Optional[str] = None


@dataclasses.dataclass
class MaterializationResult:
  """Result of a materialization operation.

  Attributes:
      row_counts: Name to count mapping (backward compatible).
      table_statuses: Table ref to TableStatus mapping.
  """

  row_counts: dict[str, int]  # name -> count (backward compat)
  table_statuses: dict[str, TableStatus]  # table_ref -> status


def _single_line(detail: str) -> str:
  return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", detail).split())


def _error_message(entry: object) -> str:
  message = entry.get("message") if isinstance(entry, dict) else None
  return _single_line(message) if isinstance(message, str) else ""


def _is_job_error_summary(message: str) -> bool:
  # Match whole wrapper sentences: a specific error can quote the same words
  # from a rejected value.
  return bool(
      re.match(
          r"(?:Error while reading data, error message: )?"
          r"(?:[\w ]+ encountered too many errors\b"
          r"|Too many errors encountered\.?(?: Limit is: \d+\.?)?\Z)",
          message,
      )
      or re.search(
          r"(?:^|[.;] )Please look into the errors\[\] collection for more"
          r" details\.(?: File: [^\s\"']+)?$",
          message,
      )
  )


def _format_error_entry(entry: dict, message: str) -> str:
  reason = _single_line(str(entry.get("reason") or ""))
  location = _single_line(str(entry.get("location") or ""))
  if reason and (
      message == reason
      or message.startswith(f"{reason}:")
      or (not location and message.startswith(f"{reason} "))
  ):
    message = message[len(reason) :].removeprefix(":").lstrip()
  return " ".join(
      part for part in (reason[:64], location[:128], message) if part
  )


def _is_table_missing(error: NotFound, table_ref: str) -> bool:
  """Whether *error* names *table_ref* as the missing resource.

  A missing job or project is a ``NotFound`` too, and so is a dataset in
  another location, where the table can still exist.
  """
  project, dataset, table = map(re.escape, table_ref.rsplit(".", 2))
  name = rf"{project}[:.]{dataset}\.{table}"
  return bool(re.search(rf"\bTable {name} was not found\b", str(error)))


def _format_insert_error(
    error: Exception | list[dict],
    job: bigquery.LoadJob | bigquery.QueryJob | None = None,
) -> str:
  """Return a bounded, single-line insert failure reason."""
  if isinstance(error, Exception):
    detail = ""
    error_result = getattr(job, "error_result", None)
    errors = getattr(job, "errors", None)
    top_message = _error_message(error_result)
    if top_message and not _is_job_error_summary(top_message):
      detail = _format_error_entry(error_result, top_message)
    elif isinstance(error_result, dict) and isinstance(errors, list):
      # Look past job summaries for the detail that explains the failure.
      for entry in errors:
        message = _error_message(entry)
        if message and not _is_job_error_summary(message):
          detail = _format_error_entry(entry, message)
          break
    detail = detail or str(error)
  else:
    # One invalid row stops the rest of the request, and BigQuery reports
    # those rows as "stopped". Prefer the row that caused it.
    row_errors = []
    for row in error:
      entries = row.get("errors") if isinstance(row, dict) else None
      if not isinstance(entries, (list, tuple)):
        continue
      for entry in entries:
        if isinstance(entry, dict):
          description = _format_error_entry(entry, _error_message(entry))
          row_errors.append((entry.get("reason"), description))
    reason = next(
        (
            description
            for code, description in row_errors
            if code != "stopped" and description
        ),
        next((description for _, description in row_errors if description), ""),
    )
    detail = f"{len(error)} row(s) rejected"
    if reason:
      detail = f"{detail}: {reason}"
  detail = _single_line(detail) or type(error).__name__
  return detail if len(detail) <= 500 else detail[:497] + "..."


# ------------------------------------------------------------------ #
# Type mapping: YAML property types -> BQ DDL types                    #
# ------------------------------------------------------------------ #

_DDL_TYPE_MAP: dict[str, str] = {
    "string": "STRING",
    "int64": "INT64",
    "double": "FLOAT64",
    "float64": "FLOAT64",
    "bool": "BOOL",
    "boolean": "BOOL",
    "timestamp": "TIMESTAMP",
    "date": "DATE",
    "bytes": "BYTES",
}


def _ddl_type(yaml_type: str) -> str:
  """Map a YAML property type to a BQ DDL column type."""
  normalized = yaml_type.strip().lower()
  if normalized not in _DDL_TYPE_MAP:
    raise ValueError(
        f"Unsupported property type {yaml_type!r}. "
        f"Supported: {sorted(_DDL_TYPE_MAP.keys())}."
    )
  return _DDL_TYPE_MAP[normalized]


# ------------------------------------------------------------------ #
# DDL Generation                                                       #
# ------------------------------------------------------------------ #


def _entity_columns(entity: ResolvedEntity) -> dict[str, str]:
  """Return ordered ``{col_name: DDL_TYPE}`` for an entity spec."""
  cols: dict[str, str] = {}
  for prop in entity.properties:
    cols[prop.column] = _ddl_type(prop.sdk_type)
  cols.setdefault("session_id", "STRING")
  cols.setdefault("extracted_at", "TIMESTAMP")
  return cols


def _relationship_columns(
    rel: ResolvedRelationship,
    spec: ResolvedGraph,
) -> dict[str, str]:
  """Return ordered ``{col_name: DDL_TYPE}`` for a relationship spec.

  Edge FK columns are typed off the **endpoint property** they
  reference, not the edge-column name itself. For self-edges and
  any other binding whose edge-column name differs from the
  endpoint's PK column name (e.g.
  ``[{src_decision_execution_id: id}]``), the canonical
  ``from_column_mapping`` / ``to_column_mapping`` from #179
  pairs each edge column with its target PK property; we look up
  the SDK type by the target property and key the result dict by
  the edge column. The legacy list-only path still works for the
  common case where edge_col == prop_name.
  """
  entity_map = {e.name: e for e in spec.entities}
  src = entity_map[rel.from_entity]
  tgt = entity_map[rel.to_entity]
  # Two indexes per endpoint: one keyed by physical column name
  # (legacy ``rel.from_columns`` is a tuple of those), one keyed by
  # logical/ontology property name (canonical
  # ``rel.from_column_mapping`` pairs ``(edge_column,
  # target_property)`` where ``target_property`` is the property's
  # ``logical_name``). Property renames in the binding mean
  # ``logical_name != column`` is legitimate, so the two indexes
  # are not interchangeable.
  src_prop_by_column = {p.column: p for p in src.properties}
  src_prop_by_logical = {p.logical_name: p for p in src.properties}
  tgt_prop_by_column = {p.column: p for p in tgt.properties}
  tgt_prop_by_logical = {p.logical_name: p for p in tgt.properties}

  cols: dict[str, str] = {}
  if rel.from_column_mapping is not None:
    for edge_col, target_prop in rel.from_column_mapping:
      cols[edge_col] = _ddl_type(src_prop_by_logical[target_prop].sdk_type)
  else:
    from_cols = rel.from_columns or src.key_columns
    for col in from_cols:
      cols[col] = _ddl_type(src_prop_by_column[col].sdk_type)
  if rel.to_column_mapping is not None:
    for edge_col, target_prop in rel.to_column_mapping:
      if edge_col not in cols:
        cols[edge_col] = _ddl_type(tgt_prop_by_logical[target_prop].sdk_type)
  else:
    to_cols = rel.to_columns or tgt.key_columns
    for col in to_cols:
      if col not in cols:
        cols[col] = _ddl_type(tgt_prop_by_column[col].sdk_type)
  for prop in rel.properties:
    if prop.column not in cols:
      cols[prop.column] = _ddl_type(prop.sdk_type)
  cols.setdefault("session_id", "STRING")
  cols.setdefault("extracted_at", "TIMESTAMP")
  return cols


def _merge_columns(
    existing: dict[str, str],
    incoming: dict[str, str],
    table_ref: str,
) -> None:
  """Merge *incoming* columns into *existing*, raising on type conflicts."""
  for name, dtype in incoming.items():
    if name in existing and existing[name] != dtype:
      raise ValueError(
          f"Column type conflict for {name!r} in shared table "
          f"{table_ref!r}: existing {existing[name]} vs incoming {dtype}."
      )
    existing[name] = dtype


def _columns_to_ddl(table_ref: str, columns: dict[str, str]) -> str:
  """Build ``CREATE TABLE IF NOT EXISTS`` DDL from a column dict."""
  col_defs = [f"  {name} {dtype}" for name, dtype in columns.items()]
  return (
      f"CREATE TABLE IF NOT EXISTS `{table_ref}` (\n"
      + ",\n".join(col_defs)
      + "\n)"
  )


def compile_entity_ddl(
    entity: ResolvedEntity,
    project_id: str,
    dataset_id: str,
) -> str:
  """Generate ``CREATE TABLE IF NOT EXISTS`` DDL for an entity.

  Columns: all spec properties + metadata columns
  (``session_id``, ``extracted_at``).
  """
  table_ref = entity.source
  # If binding.source is already fully qualified (3-part), use as-is.
  # Otherwise, prefix with project.dataset.
  if table_ref.count(".") < 2:
    table_ref = f"{project_id}.{dataset_id}.{table_ref}"

  return _columns_to_ddl(table_ref, _entity_columns(entity))


def compile_relationship_ddl(
    rel: ResolvedRelationship,
    spec: ResolvedGraph,
    project_id: str,
    dataset_id: str,
) -> str:
  """Generate ``CREATE TABLE IF NOT EXISTS`` DDL for a relationship.

  Columns: from-entity key columns + to-entity key columns +
  relationship properties + metadata.
  """
  table_ref = rel.source
  if table_ref.count(".") < 2:
    table_ref = f"{project_id}.{dataset_id}.{table_ref}"

  return _columns_to_ddl(table_ref, _relationship_columns(rel, spec))


# ------------------------------------------------------------------ #
# Routing: ExtractedGraph -> row dicts                                 #
# ------------------------------------------------------------------ #


def _route_node(
    node: ExtractedNode,
    entity_spec: ResolvedEntity,
    session_id: str,
) -> dict:
  """Convert an ``ExtractedNode`` to a row dict for ``insert_rows_json``.

  Only properties declared in the entity spec are included. Extra
  properties emitted by AI.GENERATE (e.g. hallucinated fields or
  fields belonging to a different entity type) are silently dropped
  to prevent ``insert_rows_json`` failures on non-schema columns.

  Property-name resolution accepts both ``ResolvedProperty.logical_name``
  (the ontology-level name an LLM extractor naturally produces) and
  ``ResolvedProperty.column`` (the physical column name from the
  binding). This matches the contract of
  ``graph_validation.validate_extracted_graph(...)`` (issue #76):
  the validator says "logical-name extraction is OK," and the
  materializer must honor the same contract — otherwise a
  validator-clean extraction silently drops renamed-binding
  properties at INSERT time.
  """
  # Build {accepted_name: physical_column} so we route renamed
  # logical names to the actual BQ column. Uses the shared two-pass
  # helper so collision precedence (logical name wins) matches the
  # validator's _build_property_lookup exactly.
  name_to_col = build_name_to_column(entity_spec.properties)
  # Look up sdk_type per physical column for normalization. The
  # validator legitimately accepts Python bytes / date / datetime
  # for the corresponding SDK types, but insert_rows_json /
  # load_table_from_json need JSON-compatible values; normalize
  # before writing.
  sdk_type_by_col = {p.column: p.sdk_type for p in entity_spec.properties}

  row: dict = {}
  for prop in node.properties:
    physical = name_to_col.get(prop.name)
    if physical is not None:
      row[physical] = normalize_property_value(
          prop.value, sdk_type_by_col.get(physical, "string")
      )
  row["session_id"] = session_id
  row["extracted_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
  return row


# Backward-compat re-export. Older callers (and tests) import
# ``_parse_key_segment`` from this module directly; the canonical
# implementation now lives in ``_ontology_routing`` so the validator
# and materializer share one source of truth.
_parse_key_segment = parse_key_segment


def _route_edge(
    edge: ExtractedEdge,
    rel: ResolvedRelationship,
    spec: ResolvedGraph,
    session_id: str,
) -> dict:
  """Convert an ``ExtractedEdge`` to a row dict for ``insert_rows_json``.

  Foreign key columns are populated from the edge's ``from_node_id``
  and ``to_node_id`` key segments, mapped through the relationship's
  canonical ``from_column_mapping``/``to_column_mapping`` from #179.
  Each mapping pair is ``(edge_column, target_property)``: the
  parsed segment is keyed by the endpoint's PK *physical column*
  (``_build_node_id`` writes that), and the canonical mapping
  names target properties by their *logical* (ontology) name —
  identical to the column for unrenamed bindings, but distinct
  when the binding renames (e.g. ``id`` → ``decision_execution_id``).
  We bridge by walking the endpoint's ``ResolvedProperty`` list and
  building a ``logical_name → column`` map per side. Without this
  indirection, every FK column for a renamed PK would resolve to
  the empty string at INSERT time, and self-edges (where the
  edge-column intentionally differs from the PK column to
  disambiguate src/dst) would never populate.

  When the mapping is unavailable (older callers that bypass
  ``resolve()`` and construct ``ResolvedRelationship`` directly),
  fall back to the legacy positional shape where edge_col ==
  prop_name == column.
  """
  entity_map = {e.name: e for e in spec.entities}
  src_logical_to_col = {
      p.logical_name: p.column for p in entity_map[rel.from_entity].properties
  }
  tgt_logical_to_col = {
      p.logical_name: p.column for p in entity_map[rel.to_entity].properties
  }

  row: dict = {}

  from_keys = parse_key_segment(edge.from_node_id)
  if rel.from_column_mapping is not None:
    for edge_col, target_prop in rel.from_column_mapping:
      physical = src_logical_to_col.get(target_prop, target_prop)
      row[edge_col] = from_keys.get(physical, "")
  elif rel.from_columns:
    for col in rel.from_columns:
      row[col] = from_keys.get(col, "")
  else:
    row.update(from_keys)

  to_keys = parse_key_segment(edge.to_node_id)
  if rel.to_column_mapping is not None:
    for edge_col, target_prop in rel.to_column_mapping:
      physical = tgt_logical_to_col.get(target_prop, target_prop)
      row[edge_col] = to_keys.get(physical, "")
  elif rel.to_columns:
    for col in rel.to_columns:
      row[col] = to_keys.get(col, "")
  else:
    row.update(to_keys)

  # Edge properties — only include properties declared in the spec.
  # Same shared helper as ``_route_node`` so collision precedence
  # (logical name wins) matches the validator exactly. Same
  # normalization step too so bytes / date / datetime values land
  # as JSON-serializable forms.
  edge_name_to_col = build_name_to_column(rel.properties)
  edge_sdk_type_by_col = {p.column: p.sdk_type for p in rel.properties}
  for prop in edge.properties:
    physical = edge_name_to_col.get(prop.name)
    if physical is not None:
      row[physical] = normalize_property_value(
          prop.value, edge_sdk_type_by_col.get(physical, "string")
      )

  # Determine session_id for delete-scoped ownership.
  # For lineage edges with to_session_column, session_id = to_session value
  # so that the edge is owned by the destination session.
  # For normal edges, session_id = the session being processed (V4 behavior).
  if rel.to_session_column and rel.to_session_column in row:
    row["session_id"] = row[rel.to_session_column]
  else:
    row["session_id"] = session_id
  row["extracted_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
  return row


# ------------------------------------------------------------------ #
# Delete queries (session-scoped cleanup for idempotency)              #
# ------------------------------------------------------------------ #

_DELETE_FOR_SESSIONS = """\
DELETE FROM `{table_ref}`
WHERE session_id IN UNNEST(@session_ids)
"""


# ------------------------------------------------------------------ #
# OntologyMaterializer                                                 #
# ------------------------------------------------------------------ #


class OntologyMaterializer:
  """Persists extracted ontology graphs into BigQuery tables.

  Each entity and relationship in the spec maps to a physical table
  via ``binding.source``.  Persistence uses delete-then-insert
  (same pattern as V3) for session-scoped idempotency.

  Args:
      project_id: GCP project ID.
      dataset_id: BigQuery dataset ID.
      spec: A validated ``ResolvedGraph``.
      bq_client: Optional pre-configured BigQuery client.
      location: BigQuery location.
      write_mode: Write strategy — ``'streaming'`` (default) uses
          ``insert_rows_json``; ``'batch_load'`` uses
          ``load_table_from_json`` with a staging table.
  """

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      spec: ResolvedGraph,
      bq_client: Optional[bigquery.Client] = None,
      location: Optional[str] = None,
      write_mode: str = "streaming",
  ) -> None:
    if write_mode not in ("streaming", "batch_load"):
      raise ValueError(
          f"write_mode must be 'streaming' or 'batch_load', "
          f"got {write_mode!r}."
      )
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.spec = _ensure_resolved(spec)
    self.location = location
    self.write_mode = write_mode
    self._bq_client = bq_client
    self._warned_unlabeled_client = False

  @classmethod
  def from_ontology_binding(
      cls,
      ontology: "Ontology",
      binding: "Binding",
      lineage_config: Optional[dict] = None,
      bq_client: Optional[bigquery.Client] = None,
      location: Optional[str] = None,
      write_mode: str = "streaming",
  ) -> "OntologyMaterializer":
    """Create from upstream Ontology + Binding.

    Converts the separated ontology/binding pair into a ``ResolvedGraph``
    via the resolver, then constructs the materializer.

    ``project_id`` and ``dataset_id`` are taken from
    ``binding.target`` so that the materializer's table resolution
    is always consistent with the binding's source references.
    """
    from .resolved_spec import resolve

    spec = resolve(ontology, binding, lineage_config=lineage_config)
    return cls(
        project_id=binding.target.project,
        dataset_id=binding.target.dataset,
        spec=spec,
        bq_client=bq_client,
        location=location,
        write_mode=write_mode,
    )

  @property
  def bq_client(self) -> bigquery.Client:
    """Lazily initializes the BigQuery client and its HTTP session."""
    if self._bq_client is None:
      self._bq_client = make_bq_client(self.project_id, location=self.location)
    elif isinstance(self._bq_client, bigquery.Client) and not isinstance(
        self._bq_client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    client = self._bq_client
    if isinstance(client, bigquery.Client):
      try:
        client._http
      except Exception:
        # The client keeps a session whose certificate setup failed, and would
        # send the next request without the certificate.
        session = getattr(client, "_http_internal", None)
        if session is not None:
          with contextlib.suppress(Exception):
            client._http_internal = None
          with contextlib.suppress(Exception):
            session.close()
        raise
    return client

  def _table_ref(self, binding_source: str) -> str:
    """Resolve a binding source to a fully qualified table reference."""
    if binding_source.count(".") >= 2:
      return binding_source
    return f"{self.project_id}.{self.dataset_id}.{binding_source}"

  # ---- DDL --------------------------------------------------------

  def _merged_table_ddl(
      self,
  ) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Merge columns per physical table across all spec entries.

    Returns:
        A tuple of ``(table_ddl, table_names)`` where
        ``table_ddl`` maps ``table_ref → CREATE TABLE DDL`` and
        ``table_names`` maps ``table_ref → [spec entry names]``.

    Raises:
        ValueError: If two entries define the same column name with
            different types on a shared table.
    """
    table_columns: dict[str, dict[str, str]] = {}
    table_names: dict[str, list[str]] = {}

    for entity in self.spec.entities:
      table_ref = self._table_ref(entity.source)
      merged = table_columns.setdefault(table_ref, {})
      _merge_columns(merged, _entity_columns(entity), table_ref)
      table_names.setdefault(table_ref, []).append(entity.name)

    for rel in self.spec.relationships:
      table_ref = self._table_ref(rel.source)
      merged = table_columns.setdefault(table_ref, {})
      _merge_columns(merged, _relationship_columns(rel, self.spec), table_ref)
      table_names.setdefault(table_ref, []).append(rel.name)

    table_ddl = {
        ref: _columns_to_ddl(ref, cols) for ref, cols in table_columns.items()
    }
    return table_ddl, table_names

  # ---- DDL (public) ------------------------------------------------

  def get_entity_ddl(self, entity_name: str) -> str:
    """Return the merged CREATE TABLE DDL for the entity's physical table."""
    entity_map = {e.name: e for e in self.spec.entities}
    if entity_name not in entity_map:
      raise ValueError(
          f"Entity {entity_name!r} not found in spec. "
          f"Available: {sorted(entity_map.keys())}."
      )
    table_ref = self._table_ref(entity_map[entity_name].source)
    table_ddl, _ = self._merged_table_ddl()
    return table_ddl[table_ref]

  def get_relationship_ddl(self, rel_name: str) -> str:
    """Return the merged CREATE TABLE DDL for the relationship's physical table."""
    rel_map = {r.name: r for r in self.spec.relationships}
    if rel_name not in rel_map:
      raise ValueError(
          f"Relationship {rel_name!r} not found in spec. "
          f"Available: {sorted(rel_map.keys())}."
      )
    table_ref = self._table_ref(rel_map[rel_name].source)
    table_ddl, _ = self._merged_table_ddl()
    return table_ddl[table_ref]

  def get_all_ddl(self) -> dict[str, str]:
    """Return merged DDL for all physical tables.

    When multiple spec entries share the same ``binding.source``,
    the DDL contains the union of all columns.  Each entry name
    maps to the merged DDL for its physical table.

    Returns:
        Dict mapping ``{entity_or_rel_name}`` → DDL string.
    """
    table_ddl, table_names = self._merged_table_ddl()
    result = {}
    for table_ref, names in table_names.items():
      for name in names:
        result[name] = table_ddl[table_ref]
    return result

  def create_tables(self) -> dict[str, str]:
    """Execute DDL to create all entity and relationship tables.

    When multiple spec entries share the same ``binding.source``,
    their columns are merged into a single ``CREATE TABLE`` DDL so
    that the physical table contains the union of all required
    columns.  A ``ValueError`` is raised if two entries define the
    same column name with different types.

    Returns:
        Dict mapping ``{name}`` → table reference for created tables.
    """
    table_ddl, table_names = self._merged_table_ddl()

    def create(table_ref: str, ddl: str) -> bool:
      try:
        job_config = with_sdk_labels(
            bigquery.QueryJobConfig(), feature="ontology-build"
        )
        job = self.bq_client.query(ddl, job_config=job_config)
        job.result()
        return True
      except Exception as e:
        logger.warning(
            "Failed to create table %s for %s: %s",
            table_ref,
            table_names[table_ref],
            e,
        )
        return False

    created = {}
    for table_ref, ok in self._per_table(create, table_ddl).items():
      if ok:
        for name in table_names[table_ref]:
          created[name] = table_ref
    return created

  def _per_table(
      self, fn: Callable[[str, Any], Any], tables: dict[str, Any]
  ) -> dict[str, Any]:
    """Runs ``fn(table_ref, value)`` on every table, several at a time.

    Results are in the order of *tables*. Each physical table must appear
    once, so that no two threads write the same one.
    """
    if not tables:
      return {}
    try:
      # Create the client and its HTTP session before the threads share them.
      self.bq_client
    except Exception:
      if self._bq_client is not None:
        raise  # Its HTTP session can't be set up: write no table at all.
    else:
      with ThreadPoolExecutor(min(_TABLE_WORKERS, len(tables))) as pool:
        return dict(zip(tables, pool.map(fn, tables, tables.values())))

    # Nothing to share: each table in turn tries again and reports the failure.
    results = {}
    for table_ref, value in tables.items():
      results[table_ref] = fn(table_ref, value)
      if self._bq_client is not None:
        self.bq_client  # Raises if *fn* got a client but no HTTP session.
    return results

  # ---- Materialization --------------------------------------------

  def _delete_for_sessions(self, table_ref: str, session_ids: list[str]) -> str:
    """Delete rows for given sessions from a table.

    Returns:
        ``'deleted'`` on success, ``'skipped'`` if the table does not
        exist, or ``'delete_failed'`` on other errors.

    Raises:
        Exception: If there is no usable client or BigQuery denies the DELETE.
            The caller must not go on to insert, or it duplicates the rows.
    """
    client = self.bq_client
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("session_ids", "STRING", session_ids),
        ]
    )
    job_config = with_sdk_labels(job_config, feature="ontology-build")
    try:
      job = client.query(
          _DELETE_FOR_SESSIONS.format(table_ref=table_ref),
          job_config=job_config,
      )
      job.result()
      return "deleted"
    except (Forbidden, Unauthorized):
      raise
    except Exception as e:
      if isinstance(e, NotFound) and _is_table_missing(e, table_ref):
        logger.debug("Table %s does not exist yet: %s", table_ref, e)
        return "skipped"
      logger.warning("Delete for sessions failed on %s: %s", table_ref, e)
      return "delete_failed"

  def _batch_load_table(
      self,
      table_ref: str,
      rows: list[dict],
      session_ids: list[str],
  ) -> TableStatus:
    """Load rows via ``load_table_from_json`` with a staging table.

    Steps:
      1. Load rows into a staging table (``table_ref + '_staging_<hex>'``).
         Any rejected or missing row fails the table before step 2.
      2. DELETE existing rows for *session_ids* from the target table.
      3. INSERT INTO target FROM staging.
      4. DROP staging table.

    Args:
        table_ref: Fully qualified target table reference.
        rows: Row dicts to insert.
        session_ids: Sessions to delete before insert.

    Returns:
        A ``TableStatus`` describing the outcome.
    """
    staging_suffix = uuid.uuid4().hex[:8]
    staging_ref = f"{table_ref}_staging_{staging_suffix}"
    cleanup_status = "delete_failed"
    insert_status = "insert_failed"
    insert_error = None
    rows_inserted = 0
    load_job = None

    try:
      # Retrieve the target table schema for the load job.
      target_table = self.bq_client.get_table(table_ref)
      schema = target_table.schema

      # Step 1: Load rows into the staging table.
      job_config = bigquery.LoadJobConfig(
          write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
          autodetect=False,
          schema=schema,
          # Set these explicitly: an unset option is filled in from the
          # client's ``default_load_job_config``, and a tolerant default
          # would drop rows or values without failing the job.
          max_bad_records=0,
          ignore_unknown_values=False,
      )
      job_config = with_sdk_labels(job_config, feature="ontology-build")
      load_job = self.bq_client.load_table_from_json(
          rows,
          staging_ref,
          job_config=job_config,
      )
      load_job.result()

      # Keep the existing rows unless every new row was staged.
      staged_rows = load_job.output_rows
      if staged_rows != len(rows):
        raise RuntimeError(
            f"staged {staged_rows} of {len(rows)} rows; target left unchanged"
        )

      # Step 2: Delete existing rows for session_ids from target.
      cleanup_status = self._delete_for_sessions(table_ref, session_ids)

      # Step 3: Insert from staging into target.
      insert_sql = f"INSERT INTO `{table_ref}` SELECT * FROM `{staging_ref}`"
      insert_job = None
      try:
        insert_config = with_sdk_labels(
            bigquery.QueryJobConfig(), feature="ontology-build"
        )
        insert_job = self.bq_client.query(insert_sql, job_config=insert_config)
        insert_job.result()
        insert_status = "inserted"
        rows_inserted = len(rows)
      except Exception as e:
        logger.warning(
            "Batch insert from staging failed for %s: %s",
            table_ref,
            e,
        )
        insert_status = "insert_failed"
        insert_error = _format_insert_error(e, insert_job)

    except Exception as e:
      logger.warning(
          "Batch load failed for %s: %s",
          table_ref,
          e,
      )
      insert_error = _format_insert_error(e, load_job)

    # Step 4: Always try to drop the staging table.
    try:
      self.bq_client.delete_table(staging_ref, not_found_ok=True)
    except Exception as e:
      logger.debug("Failed to drop staging table %s: %s", staging_ref, e)

    return TableStatus(
        table_ref=table_ref,
        rows_attempted=len(rows),
        rows_inserted=rows_inserted,
        cleanup_status=cleanup_status,
        insert_status=insert_status,
        idempotent=cleanup_status in ("deleted", "skipped"),
        insert_error=insert_error,
    )

  def _write_table(
      self,
      table_ref: str,
      rows: list[dict],
      session_ids: list[str],
  ) -> TableStatus:
    """Replaces the rows of *session_ids* in one table."""
    if self.write_mode == "batch_load":
      return self._batch_load_table(table_ref, rows, session_ids)

    # Streaming insert path.
    cleanup_status = "delete_failed"
    insert_status = "insert_failed"
    insert_error = None
    rows_inserted = 0
    try:
      cleanup_status = self._delete_for_sessions(table_ref, session_ids)
      errors = self.bq_client.insert_rows_json(table_ref, rows)
      if errors:
        logger.error("Insert errors for %s: %s", table_ref, errors)
        insert_error = _format_insert_error(errors)
      else:
        insert_status = "inserted"
        rows_inserted = len(rows)
    except Exception as e:
      logger.warning("Failed to insert rows for %s: %s", table_ref, e)
      insert_error = _format_insert_error(e)
    return TableStatus(
        table_ref=table_ref,
        rows_attempted=len(rows),
        rows_inserted=rows_inserted,
        cleanup_status=cleanup_status,
        insert_status=insert_status,
        idempotent=cleanup_status in ("deleted", "skipped"),
        insert_error=insert_error,
    )

  def _materialize_impl(
      self,
      graph: ExtractedGraph,
      session_ids: list[str],
  ) -> MaterializationResult:
    """Internal implementation shared by ``materialize`` and ``materialize_with_status``."""
    entity_map = {e.name: e for e in self.spec.entities}
    rel_map = {r.name: r for r in self.spec.relationships}

    # Derive session_id for rows from the session_ids parameter.
    # For single-session extractions this is straightforward; for
    # multi-session, nodes already carry session_id in their node_id.
    default_session_id = session_ids[0] if len(session_ids) == 1 else ""

    # Collect all rows per physical table.  Multiple spec entries
    # may share the same binding.source, so we group by resolved
    # table ref to avoid delete-then-insert races on shared tables.
    table_rows: dict[str, list[dict]] = {}
    # Track per-name counts for the return value.
    name_counts: dict[str, int] = {}

    # Route nodes.
    for node in graph.nodes:
      entity = entity_map.get(node.entity_name)
      if entity is None:
        logger.debug("Skipping node with unknown entity %r", node.entity_name)
        continue
      table_ref = self._table_ref(entity.source)
      parts = node.node_id.split(":")
      sid = parts[0] if parts else default_session_id
      row = _route_node(node, entity, sid)
      table_rows.setdefault(table_ref, []).append(row)
      name_counts[node.entity_name] = name_counts.get(node.entity_name, 0) + 1

    # Route edges.
    for edge in graph.edges:
      rel = rel_map.get(edge.relationship_name)
      if rel is None:
        logger.debug(
            "Skipping edge with unknown relationship %r",
            edge.relationship_name,
        )
        continue
      table_ref = self._table_ref(rel.source)
      parts = edge.from_node_id.split(":")
      sid = parts[0] if parts else default_session_id
      row = _route_edge(edge, rel, self.spec, sid)
      table_rows.setdefault(table_ref, []).append(row)
      name_counts[edge.relationship_name] = (
          name_counts.get(edge.relationship_name, 0) + 1
      )

    # One delete + one insert per physical table.
    table_statuses: dict[str, TableStatus] = self._per_table(
        lambda ref, rows: self._write_table(ref, rows, session_ids), table_rows
    )
    inserted_tables = {
        ref
        for ref, status in table_statuses.items()
        if status.insert_status == "inserted"
    }

    # Build row_counts: only include names whose table insert succeeded.
    row_counts: dict[str, int] = {}
    for name, count in name_counts.items():
      entity = entity_map.get(name)
      rel = rel_map.get(name)
      if entity:
        ref = self._table_ref(entity.source)
      elif rel:
        ref = self._table_ref(rel.source)
      else:
        continue
      if ref in inserted_tables:
        row_counts[name] = count

    return MaterializationResult(
        row_counts=row_counts,
        table_statuses=table_statuses,
    )

  def materialize(
      self,
      graph: ExtractedGraph,
      session_ids: list[str],
  ) -> dict[str, int]:
    """Materialize an ``ExtractedGraph`` into BigQuery tables.

    Uses delete-then-insert for session-scoped idempotency:
    existing rows for the given sessions are deleted before
    inserting the new graph data.

    Args:
        graph: The extracted graph to persist.
        session_ids: Sessions being materialized (scopes the
            delete for idempotency).

    Returns:
        Dict mapping entity/relationship name to row count inserted.
    """
    return self._materialize_impl(graph, session_ids).row_counts

  def materialize_with_status(
      self,
      graph: ExtractedGraph,
      session_ids: list[str],
  ) -> MaterializationResult:
    """Materialize an ``ExtractedGraph`` with full status reporting.

    Same behavior as ``materialize()`` but returns a
    ``MaterializationResult`` with per-table ``TableStatus``
    information in addition to the backward-compatible row counts.

    Args:
        graph: The extracted graph to persist.
        session_ids: Sessions being materialized (scopes the
            delete for idempotency).

    Returns:
        A ``MaterializationResult`` containing row counts and
        per-table status details.
    """
    return self._materialize_impl(graph, session_ids)
