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

"""Tests for ontology_materializer — table DDL + routing + persistence."""

from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch
from unittest.mock import PropertyMock

from google.api_core.exceptions import BadRequest
from google.api_core.exceptions import Forbidden
from google.api_core.exceptions import NotFound
from google.api_core.exceptions import Unauthorized
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import MutualTLSChannelError
from google.auth.transport.requests import AuthorizedSession
from google.cloud import bigquery
import pytest

from bigquery_agent_analytics.extracted_models import ExtractedEdge
from bigquery_agent_analytics.extracted_models import ExtractedGraph
from bigquery_agent_analytics.extracted_models import ExtractedNode
from bigquery_agent_analytics.extracted_models import ExtractedProperty
from bigquery_agent_analytics.ontology_materializer import _ddl_type
from bigquery_agent_analytics.ontology_materializer import _format_insert_error
from bigquery_agent_analytics.ontology_materializer import _is_table_missing
from bigquery_agent_analytics.ontology_materializer import _parse_key_segment
from bigquery_agent_analytics.ontology_materializer import _route_edge
from bigquery_agent_analytics.ontology_materializer import _route_node
from bigquery_agent_analytics.ontology_materializer import compile_entity_ddl
from bigquery_agent_analytics.ontology_materializer import compile_relationship_ddl
from bigquery_agent_analytics.ontology_materializer import OntologyMaterializer
from bigquery_agent_analytics.resolved_spec import load_resolved_graph
from bigquery_agent_analytics.resolved_spec import ResolvedEntity
from bigquery_agent_analytics.resolved_spec import ResolvedGraph
from bigquery_agent_analytics.resolved_spec import ResolvedProperty
from bigquery_agent_analytics.resolved_spec import ResolvedRelationship

# ------------------------------------------------------------------ #
# Helpers                                                              #
# ------------------------------------------------------------------ #


def _make_entity(name, props=None, keys=None, source="p.d.t"):
  props = props or (
      ResolvedProperty(column="eid", logical_name="eid", sdk_type="string"),
  )
  keys = keys or ("eid",)
  return ResolvedEntity(
      name=name,
      source=source,
      key_columns=keys,
      properties=props,
      labels=(name,),
  )


def _simple_spec():
  """Two entities, one relationship."""
  a = _make_entity(
      "Alpha",
      props=(
          ResolvedProperty(
              column="alpha_id", logical_name="alpha_id", sdk_type="string"
          ),
          ResolvedProperty(
              column="score", logical_name="score", sdk_type="double"
          ),
      ),
      keys=("alpha_id",),
      source="p.d.alpha_table",
  )
  b = _make_entity(
      "Beta",
      props=(
          ResolvedProperty(
              column="beta_id", logical_name="beta_id", sdk_type="string"
          ),
          ResolvedProperty(
              column="active", logical_name="active", sdk_type="bool"
          ),
      ),
      keys=("beta_id",),
      source="p.d.beta_table",
  )
  rel = ResolvedRelationship(
      name="AlphaToBeta",
      source="p.d.alpha_beta_edges",
      from_entity="Alpha",
      to_entity="Beta",
      from_columns=("alpha_id",),
      to_columns=("beta_id",),
      properties=(
          ResolvedProperty(
              column="weight", logical_name="weight", sdk_type="double"
          ),
      ),
  )
  return ResolvedGraph(
      name="test_graph",
      entities=(a, b),
      relationships=(rel,),
  )


def _mock_bq_client():
  return MagicMock()


# ------------------------------------------------------------------ #
# Type Mapping                                                         #
# ------------------------------------------------------------------ #


class TestDdlTypeMapping:

  def test_string(self):
    assert _ddl_type("string") == "STRING"

  def test_int64(self):
    assert _ddl_type("int64") == "INT64"

  def test_double(self):
    assert _ddl_type("double") == "FLOAT64"

  def test_bool(self):
    assert _ddl_type("bool") == "BOOL"

  def test_timestamp(self):
    assert _ddl_type("timestamp") == "TIMESTAMP"

  def test_date(self):
    assert _ddl_type("date") == "DATE"

  def test_case_insensitive(self):
    assert _ddl_type("String") == "STRING"
    assert _ddl_type("INT64") == "INT64"

  def test_unknown_type_raises(self):
    with pytest.raises(ValueError, match="Unsupported property type"):
      _ddl_type("array<string>")


# ------------------------------------------------------------------ #
# DDL Generation                                                       #
# ------------------------------------------------------------------ #


class TestCompileEntityDdl:

  def test_creates_table(self):
    entity = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="alpha_id", logical_name="alpha_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="score", logical_name="score", sdk_type="double"
            ),
        ),
        source="p.d.alpha_table",
    )
    ddl = compile_entity_ddl(entity, "proj", "ds")
    assert "CREATE TABLE IF NOT EXISTS" in ddl
    assert "`p.d.alpha_table`" in ddl

  def test_column_types(self):
    entity = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="alpha_id", logical_name="alpha_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="score", logical_name="score", sdk_type="double"
            ),
            ResolvedProperty(
                column="count", logical_name="count", sdk_type="int64"
            ),
            ResolvedProperty(
                column="active", logical_name="active", sdk_type="bool"
            ),
        ),
        source="p.d.t",
    )
    ddl = compile_entity_ddl(entity, "proj", "ds")
    assert "alpha_id STRING" in ddl
    assert "score FLOAT64" in ddl
    assert "count INT64" in ddl
    assert "active BOOL" in ddl

  def test_metadata_columns(self):
    entity = _make_entity("A", source="p.d.t")
    ddl = compile_entity_ddl(entity, "proj", "ds")
    assert "session_id STRING" in ddl
    assert "extracted_at TIMESTAMP" in ddl

  def test_short_source_prefixed(self):
    """If source has <2 dots, prefix with project.dataset."""
    entity = _make_entity("A", source="my_table")
    ddl = compile_entity_ddl(entity, "proj", "ds")
    assert "`proj.ds.my_table`" in ddl

  def test_fully_qualified_source_used_as_is(self):
    entity = _make_entity("A", source="other_proj.other_ds.t")
    ddl = compile_entity_ddl(entity, "proj", "ds")
    assert "`other_proj.other_ds.t`" in ddl


class TestCompileRelationshipDdl:

  def test_creates_table(self):
    ddl = compile_relationship_ddl(
        _simple_spec().relationships[0], _simple_spec(), "proj", "ds"
    )
    assert "CREATE TABLE IF NOT EXISTS" in ddl
    assert "`p.d.alpha_beta_edges`" in ddl

  def test_foreign_key_columns(self):
    ddl = compile_relationship_ddl(
        _simple_spec().relationships[0], _simple_spec(), "proj", "ds"
    )
    assert "alpha_id STRING" in ddl
    assert "beta_id STRING" in ddl

  def test_relationship_properties(self):
    ddl = compile_relationship_ddl(
        _simple_spec().relationships[0], _simple_spec(), "proj", "ds"
    )
    assert "weight FLOAT64" in ddl

  def test_metadata_columns(self):
    ddl = compile_relationship_ddl(
        _simple_spec().relationships[0], _simple_spec(), "proj", "ds"
    )
    assert "session_id STRING" in ddl
    assert "extracted_at TIMESTAMP" in ddl

  def test_composite_keys(self):
    entity = _make_entity(
        "Multi",
        props=(
            ResolvedProperty(column="k1", logical_name="k1", sdk_type="string"),
            ResolvedProperty(column="k2", logical_name="k2", sdk_type="int64"),
        ),
        keys=("k1", "k2"),
        source="p.d.multi",
    )
    other = _make_entity("Other", source="p.d.other")
    rel = ResolvedRelationship(
        name="R",
        source="p.d.edges",
        from_entity="Multi",
        to_entity="Other",
        from_columns=("k1", "k2"),
        to_columns=("eid",),
        properties=(),
    )
    spec = ResolvedGraph(
        name="g", entities=(entity, other), relationships=(rel,)
    )
    ddl = compile_relationship_ddl(rel, spec, "proj", "ds")
    assert "k1 STRING" in ddl
    assert "k2 INT64" in ddl
    assert "eid STRING" in ddl

  def test_demo_yaml_ddl(self):
    """The real YMGO spec produces valid DDL."""
    demo_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "examples",
        "ymgo_graph_spec.yaml",
    )
    spec = load_resolved_graph(demo_path, env="p.d")
    for entity in spec.entities:
      ddl = compile_entity_ddl(entity, "proj", "ds")
      assert "CREATE TABLE IF NOT EXISTS" in ddl
    for rel in spec.relationships:
      ddl = compile_relationship_ddl(rel, spec, "proj", "ds")
      assert "CREATE TABLE IF NOT EXISTS" in ddl


# ------------------------------------------------------------------ #
# _parse_key_segment                                                   #
# ------------------------------------------------------------------ #


class TestParseKeySegment:

  def test_single_key(self):
    result = _parse_key_segment("sess1:Alpha:alpha_id=a1")
    assert result == {"alpha_id": "a1"}

  def test_composite_keys(self):
    result = _parse_key_segment("sess1:Multi:k1=abc,k2=42")
    assert result == {"k1": "abc", "k2": "42"}

  def test_index_fallback_returns_empty(self):
    result = _parse_key_segment("sess1:Alpha:0")
    assert result == {}

  def test_unknown_fallback_returns_empty(self):
    result = _parse_key_segment("sess1:Alpha:unknown")
    assert result == {}

  def test_short_id_returns_empty(self):
    result = _parse_key_segment("sess1")
    assert result == {}

  def test_value_with_equals(self):
    result = _parse_key_segment("sess1:E:key=a=b")
    assert result == {"key": "a=b"}


# ------------------------------------------------------------------ #
# _route_node                                                          #
# ------------------------------------------------------------------ #


class TestRouteNode:

  def test_basic_routing(self):
    entity = _simple_spec().entities[0]  # Alpha
    node = ExtractedNode(
        node_id="sess1:Alpha:alpha_id=a1",
        entity_name="Alpha",
        labels=["Alpha"],
        properties=[
            ExtractedProperty(name="alpha_id", value="a1"),
            ExtractedProperty(name="score", value=0.9),
        ],
    )
    row = _route_node(node, entity, "sess1")
    assert row["alpha_id"] == "a1"
    assert row["score"] == 0.9
    assert row["session_id"] == "sess1"
    assert "extracted_at" in row
    assert row["extracted_at"]  # non-empty ISO string


# ------------------------------------------------------------------ #
# _route_edge                                                          #
# ------------------------------------------------------------------ #


class TestRouteEdge:

  def test_basic_routing(self):
    spec = _simple_spec()
    rel = spec.relationships[0]  # AlphaToBeta
    edge = ExtractedEdge(
        edge_id="sess1:AlphaToBeta:0",
        relationship_name="AlphaToBeta",
        from_node_id="sess1:Alpha:alpha_id=a1",
        to_node_id="sess1:Beta:beta_id=b1",
        properties=[
            ExtractedProperty(name="weight", value=0.75),
        ],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    assert row["alpha_id"] == "a1"
    assert row["beta_id"] == "b1"
    assert row["weight"] == 0.75
    assert row["session_id"] == "sess1"
    assert "extracted_at" in row

  def test_composite_key_routing(self):
    entity = _make_entity(
        "Multi",
        props=(
            ResolvedProperty(column="k1", logical_name="k1", sdk_type="string"),
            ResolvedProperty(column="k2", logical_name="k2", sdk_type="int64"),
        ),
        keys=("k1", "k2"),
        source="p.d.multi",
    )
    other = _make_entity("Other", source="p.d.other")
    rel = ResolvedRelationship(
        name="R",
        source="p.d.edges",
        from_entity="Multi",
        to_entity="Other",
        from_columns=("k1", "k2"),
        to_columns=("eid",),
        properties=(),
    )
    spec = ResolvedGraph(
        name="g", entities=(entity, other), relationships=(rel,)
    )
    edge = ExtractedEdge(
        edge_id="sess1:R:0",
        relationship_name="R",
        from_node_id="sess1:Multi:k1=abc,k2=42",
        to_node_id="sess1:Other:eid=o1",
        properties=[],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    assert row["k1"] == "abc"
    assert row["k2"] == "42"
    assert row["eid"] == "o1"

  def test_subset_binding_columns(self):
    """from_columns can be a subset of the source entity's primary keys."""
    entity = _make_entity(
        "Multi",
        props=(
            ResolvedProperty(column="k1", logical_name="k1", sdk_type="string"),
            ResolvedProperty(column="k2", logical_name="k2", sdk_type="int64"),
        ),
        keys=("k1", "k2"),
        source="p.d.multi",
    )
    other = _make_entity("Other", source="p.d.other")
    # Relationship only binds on k2, not the full composite key.
    rel = ResolvedRelationship(
        name="R",
        source="p.d.edges",
        from_entity="Multi",
        to_entity="Other",
        from_columns=("k2",),
        to_columns=("eid",),
        properties=(),
    )
    spec = ResolvedGraph(
        name="g", entities=(entity, other), relationships=(rel,)
    )
    edge = ExtractedEdge(
        edge_id="sess1:R:0",
        relationship_name="R",
        from_node_id="sess1:Multi:k1=abc,k2=42",
        to_node_id="sess1:Other:eid=o1",
        properties=[],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    # Only k2 should be in the row from from_columns, not k1.
    assert row["k2"] == "42"
    assert "k1" not in row
    assert row["eid"] == "o1"

  def test_subset_binding_ddl_only_emits_bound_columns(self):
    """DDL should only include the binding columns, not all entity PKs."""
    entity = _make_entity(
        "Multi",
        props=(
            ResolvedProperty(column="k1", logical_name="k1", sdk_type="string"),
            ResolvedProperty(column="k2", logical_name="k2", sdk_type="int64"),
        ),
        keys=("k1", "k2"),
        source="p.d.multi",
    )
    other = _make_entity("Other", source="p.d.other")
    rel = ResolvedRelationship(
        name="R",
        source="p.d.edges",
        from_entity="Multi",
        to_entity="Other",
        from_columns=("k2",),
        to_columns=("eid",),
        properties=(),
    )
    spec = ResolvedGraph(
        name="g", entities=(entity, other), relationships=(rel,)
    )
    ddl = compile_relationship_ddl(rel, spec, "proj", "ds")
    # Only k2 from from_columns, not k1.
    assert "k2 INT64" in ddl
    assert "k1" not in ddl
    assert "eid STRING" in ddl


# ------------------------------------------------------------------ #
# Canonical FK→PK mapping (C2 / #179)                                  #
# ------------------------------------------------------------------ #


class TestCanonicalMappingSelfEdge:
  """Self-edges materialize correctly when the binding declares
  the dict-shape ``from_columns: [{src_<col>: <pk_prop>}]``. The
  materializer's ``_route_edge`` uses
  ``ResolvedRelationship.from_column_mapping`` to translate the
  parsed segment (keyed by endpoint *physical column*) into the
  edge-table FK column (which differs from the PK column —
  ``src_decision_execution_id`` vs ``decision_execution_id``)."""

  def _self_edge_spec(self):
    decision = _make_entity(
        "DecisionExecution",
        props=(
            ResolvedProperty(
                column="decision_execution_id",
                logical_name="id",
                sdk_type="string",
            ),
            ResolvedProperty(
                column="latency_ms", logical_name="latencyMs", sdk_type="int64"
            ),
        ),
        keys=("decision_execution_id",),
        source="p.d.decision_execution",
    )
    rel = ResolvedRelationship(
        name="evolvedFrom",
        source="p.d.evolved_from",
        from_entity="DecisionExecution",
        to_entity="DecisionExecution",
        # List-view edge column names — disambiguated.
        from_columns=("src_decision_execution_id",),
        to_columns=("dst_decision_execution_id",),
        # Canonical mapping pairs the edge column to the endpoint's
        # PK property (logical name ``id``).
        from_column_mapping=(("src_decision_execution_id", "id"),),
        to_column_mapping=(("dst_decision_execution_id", "id"),),
        properties=(),
    )
    spec = ResolvedGraph(name="g", entities=(decision,), relationships=(rel,))
    return spec, rel

  def test_route_edge_self_edge_populates_distinct_src_and_dst(self):
    """Both edge FK columns must end up with the right values
    from the parsed segment. Before C2, ``_route_edge`` would have
    looked up ``from_keys.get("src_decision_execution_id", "")``
    against a segment keyed by ``decision_execution_id`` and
    written ``""`` for every row."""
    spec, rel = self._self_edge_spec()
    edge = ExtractedEdge(
        edge_id="sess1:evolvedFrom:0",
        relationship_name="evolvedFrom",
        from_node_id=("sess1:DecisionExecution:decision_execution_id=de-newer"),
        to_node_id=("sess1:DecisionExecution:decision_execution_id=de-older"),
        properties=[],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    assert row["src_decision_execution_id"] == "de-newer"
    assert row["dst_decision_execution_id"] == "de-older"
    # The original PK-column key MUST NOT appear in the row —
    # otherwise the materializer would write a column the edge
    # table doesn't have.
    assert "decision_execution_id" not in row

  def test_relationship_columns_self_edge_types_off_endpoint_property(self):
    """The DDL columns for the self-edge use the SDK type of the
    endpoint's PK *property* (``id`` → STRING), keyed by the
    edge-table FK column name."""
    spec, rel = self._self_edge_spec()
    from bigquery_agent_analytics.ontology_materializer import _relationship_columns

    cols = _relationship_columns(rel, spec)
    assert cols["src_decision_execution_id"] == "STRING"
    assert cols["dst_decision_execution_id"] == "STRING"
    # The original PK column is not on the edge table.
    assert "decision_execution_id" not in cols


class TestCanonicalMappingRenamedPK:
  """When the binding renames the PK property column (e.g.
  property ``customer_id`` bound to physical column ``cust_id``),
  the canonical mapping's ``target_property`` is the *logical*
  name (``customer_id``) but the parsed segment is keyed by the
  *physical column* (``cust_id``). The materializer must bridge
  via ``ResolvedProperty.logical_name`` → ``column``."""

  def test_route_edge_translates_logical_target_to_physical_column(self):
    customer = _make_entity(
        "Customer",
        props=(
            ResolvedProperty(
                column="cust_id",
                logical_name="customer_id",
                sdk_type="string",
            ),
        ),
        keys=("cust_id",),
        source="p.d.customers",
    )
    order = _make_entity(
        "Order",
        props=(
            ResolvedProperty(
                column="order_id",
                logical_name="order_id",
                sdk_type="string",
            ),
        ),
        keys=("order_id",),
        source="p.d.orders",
    )
    rel = ResolvedRelationship(
        name="HasOrder",
        source="p.d.has_order",
        from_entity="Customer",
        to_entity="Order",
        from_columns=("cust_id",),
        to_columns=("order_id",),
        # Legacy ``[cust_id]`` binding resolves to target_property
        # ``customer_id`` (the endpoint's logical PK name).
        from_column_mapping=(("cust_id", "customer_id"),),
        to_column_mapping=(("order_id", "order_id"),),
        properties=(),
    )
    spec = ResolvedGraph(
        name="g", entities=(customer, order), relationships=(rel,)
    )
    edge = ExtractedEdge(
        edge_id="sess1:HasOrder:0",
        relationship_name="HasOrder",
        # ``_build_node_id`` writes the segment keyed by physical
        # column (``cust_id``), not logical name.
        from_node_id="sess1:Customer:cust_id=c-42",
        to_node_id="sess1:Order:order_id=o-9",
        properties=[],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    assert row["cust_id"] == "c-42"
    assert row["order_id"] == "o-9"


class TestLegacyListBindingStillWorks:
  """The legacy ``from_columns=(<col>,)`` / ``to_columns=(<col>,)``
  shape with ``from_column_mapping=None`` (older callers that
  bypass ``resolve()``) keeps the same behavior as before C2."""

  def test_legacy_list_route_edge_matches_pre_c2_behavior(self):
    spec = _simple_spec()
    rel = spec.relationships[0]
    # The canonical mapping is intentionally None for this case —
    # pinning the fallback path's behavior.
    assert rel.from_column_mapping is None
    assert rel.to_column_mapping is None
    edge = ExtractedEdge(
        edge_id="sess1:AlphaToBeta:0",
        relationship_name="AlphaToBeta",
        from_node_id="sess1:Alpha:alpha_id=a1",
        to_node_id="sess1:Beta:beta_id=b1",
        properties=[],
    )
    row = _route_edge(edge, rel, spec, "sess1")
    assert row["alpha_id"] == "a1"
    assert row["beta_id"] == "b1"


# ------------------------------------------------------------------ #
# OntologyMaterializer                                                 #
# ------------------------------------------------------------------ #


class TestOntologyMaterializerInit:

  def test_basic_init(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    assert mat.project_id == "proj"
    assert mat.dataset_id == "ds"

  @patch("bigquery_agent_analytics.ontology_materializer.make_bq_client")
  def test_lazy_client(self, mock_factory):
    mock_factory.return_value = MagicMock()
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
    )
    _ = mat.bq_client
    mock_factory.assert_called_once_with("proj", location=None)


class TestGetDdl:

  def test_get_entity_ddl(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    ddl = mat.get_entity_ddl("Alpha")
    assert "CREATE TABLE IF NOT EXISTS" in ddl
    assert "alpha_id STRING" in ddl

  def test_get_entity_ddl_unknown_raises(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    with pytest.raises(ValueError, match="Entity.*NotHere.*not found"):
      mat.get_entity_ddl("NotHere")

  def test_get_relationship_ddl(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    ddl = mat.get_relationship_ddl("AlphaToBeta")
    assert "CREATE TABLE IF NOT EXISTS" in ddl
    assert "weight FLOAT64" in ddl

  def test_get_relationship_ddl_unknown_raises(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    with pytest.raises(ValueError, match="Relationship.*NotHere.*not found"):
      mat.get_relationship_ddl("NotHere")

  def test_get_all_ddl(self):
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=_mock_bq_client(),
    )
    all_ddl = mat.get_all_ddl()
    assert "Alpha" in all_ddl
    assert "Beta" in all_ddl
    assert "AlphaToBeta" in all_ddl
    assert len(all_ddl) == 3

  def test_get_ddl_shared_source_returns_merged(self):
    """get_all_ddl / get_entity_ddl return merged schema for shared tables."""
    shared_table = "p.d.shared_table"
    alpha = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="alpha_id", logical_name="alpha_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="kind", logical_name="kind", sdk_type="string"
            ),
        ),
        keys=("alpha_id",),
        source=shared_table,
    )
    beta = _make_entity(
        "Beta",
        props=(
            ResolvedProperty(
                column="beta_id", logical_name="beta_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="status", logical_name="status", sdk_type="int64"
            ),
        ),
        keys=("beta_id",),
        source=shared_table,
    )
    spec = ResolvedGraph(
        name="shared", entities=(alpha, beta), relationships=()
    )
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=spec,
        bq_client=_mock_bq_client(),
    )

    # get_all_ddl: both names return the same merged DDL.
    all_ddl = mat.get_all_ddl()
    assert all_ddl["Alpha"] == all_ddl["Beta"]
    merged = all_ddl["Alpha"]
    assert "alpha_id STRING" in merged
    assert "beta_id STRING" in merged
    assert "kind STRING" in merged
    assert "status INT64" in merged

    # get_entity_ddl: each name also returns the merged DDL.
    assert mat.get_entity_ddl("Alpha") == merged
    assert mat.get_entity_ddl("Beta") == merged


class TestCreateTables:

  def test_creates_all_tables(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.create_tables()
    assert "Alpha" in result
    assert "Beta" in result
    assert "AlphaToBeta" in result
    # 3 DDL queries: 2 entities + 1 relationship.
    assert mock_client.query.call_count == 3

  def test_partial_failure_continues(self):
    mock_client = _mock_bq_client()

    def side_effect(sql, **_kwargs):
      if "alpha_table" in sql:
        raise Exception("Table creation failed")
      mock_job = MagicMock()
      mock_job.result.return_value = None
      return mock_job

    mock_client.query.side_effect = side_effect

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.create_tables()
    # One physical table fails; the other 2 succeed, covering
    # their respective spec entries.
    assert list(result) == ["Beta", "AlphaToBeta"]

  def test_shared_source_merges_columns(self):
    """Two entities sharing source get one merged CREATE TABLE."""
    shared_table = "p.d.shared_table"
    alpha = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="alpha_id", logical_name="alpha_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="kind", logical_name="kind", sdk_type="string"
            ),
        ),
        keys=("alpha_id",),
        source=shared_table,
    )
    beta = _make_entity(
        "Beta",
        props=(
            ResolvedProperty(
                column="beta_id", logical_name="beta_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="status", logical_name="status", sdk_type="int64"
            ),
        ),
        keys=("beta_id",),
        source=shared_table,
    )
    spec = ResolvedGraph(
        name="shared", entities=(alpha, beta), relationships=()
    )

    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=spec,
        bq_client=mock_client,
    )
    result = mat.create_tables()

    # Both entries point to the same table — only one DDL issued.
    assert mock_client.query.call_count == 1
    ddl = mock_client.query.call_args_list[0][0][0]
    # DDL contains the union of both entities' columns.
    assert "alpha_id STRING" in ddl
    assert "kind STRING" in ddl
    assert "beta_id STRING" in ddl
    assert "status INT64" in ddl
    assert "session_id STRING" in ddl
    # Both names map to the shared table.
    assert result["Alpha"] == shared_table
    assert result["Beta"] == shared_table

  def test_shared_source_type_conflict_raises(self):
    """Same column name with different types across shared table raises."""
    shared_table = "p.d.conflict"
    alpha = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="eid", logical_name="eid", sdk_type="string"
            ),
            ResolvedProperty(
                column="score", logical_name="score", sdk_type="double"
            ),
        ),
        keys=("eid",),
        source=shared_table,
    )
    beta = _make_entity(
        "Beta",
        props=(
            ResolvedProperty(
                column="eid", logical_name="eid", sdk_type="int64"
            ),  # conflict: STRING vs INT64
        ),
        keys=("eid",),
        source=shared_table,
    )
    spec = ResolvedGraph(
        name="conflict", entities=(alpha, beta), relationships=()
    )

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=spec,
        bq_client=_mock_bq_client(),
    )
    with pytest.raises(ValueError, match="Column type conflict.*eid"):
      mat.create_tables()


class TestMaterialize:

  def _make_graph(self):
    return ExtractedGraph(
        name="test_graph",
        nodes=[
            ExtractedNode(
                node_id="sess1:Alpha:alpha_id=a1",
                entity_name="Alpha",
                labels=["Alpha"],
                properties=[
                    ExtractedProperty(name="alpha_id", value="a1"),
                    ExtractedProperty(name="score", value=0.9),
                ],
            ),
            ExtractedNode(
                node_id="sess1:Beta:beta_id=b1",
                entity_name="Beta",
                labels=["Beta"],
                properties=[
                    ExtractedProperty(name="beta_id", value="b1"),
                    ExtractedProperty(name="active", value=True),
                ],
            ),
        ],
        edges=[
            ExtractedEdge(
                edge_id="sess1:AlphaToBeta:0",
                relationship_name="AlphaToBeta",
                from_node_id="sess1:Alpha:alpha_id=a1",
                to_node_id="sess1:Beta:beta_id=b1",
                properties=[
                    ExtractedProperty(name="weight", value=0.75),
                ],
            ),
        ],
    )

  def test_materialize_calls_delete_then_insert(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.return_value = []

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.materialize(self._make_graph(), session_ids=["sess1"])

    assert result["Alpha"] == 1
    assert result["Beta"] == 1
    assert result["AlphaToBeta"] == 1

    # Delete queries: 1 per entity + 1 per relationship = 3.
    assert mock_client.query.call_count == 3
    # Insert calls: 1 per entity + 1 per relationship = 3.
    assert mock_client.insert_rows_json.call_count == 3

  def test_inserted_node_rows_have_correct_shape(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.return_value = []

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    mat.materialize(self._make_graph(), session_ids=["sess1"])

    # Find the Alpha insert call.
    alpha_call = None
    for call in mock_client.insert_rows_json.call_args_list:
      table_ref = call[0][0]
      if "alpha_table" in table_ref:
        alpha_call = call
        break

    assert alpha_call is not None
    rows = alpha_call[0][1]
    assert len(rows) == 1
    assert rows[0]["alpha_id"] == "a1"
    assert rows[0]["score"] == 0.9
    assert rows[0]["session_id"] == "sess1"

  def test_inserted_edge_rows_have_foreign_keys(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.return_value = []

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    mat.materialize(self._make_graph(), session_ids=["sess1"])

    # Find the edge insert call.
    edge_call = None
    for call in mock_client.insert_rows_json.call_args_list:
      table_ref = call[0][0]
      if "alpha_beta_edges" in table_ref:
        edge_call = call
        break

    assert edge_call is not None
    rows = edge_call[0][1]
    assert len(rows) == 1
    assert rows[0]["alpha_id"] == "a1"
    assert rows[0]["beta_id"] == "b1"
    assert rows[0]["weight"] == 0.75
    assert rows[0]["session_id"] == "sess1"

  def test_unknown_entity_nodes_skipped(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.return_value = []

    graph = ExtractedGraph(
        name="test",
        nodes=[
            ExtractedNode(
                node_id="sess1:Unknown:0",
                entity_name="Unknown",
                labels=["Unknown"],
                properties=[ExtractedProperty(name="x", value=1)],
            ),
        ],
    )
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.materialize(graph, session_ids=["sess1"])
    assert result == {}

  def test_empty_graph(self):
    mock_client = _mock_bq_client()
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.materialize(
        ExtractedGraph(name="empty"), session_ids=["sess1"]
    )
    assert result == {}

  def test_shared_binding_source_no_data_loss(self):
    """Two entities sharing the same source must not lose rows.

    When multiple spec entries map to the same physical table, the
    materializer must group all rows before doing one delete + one
    insert per table.  Previously, each entity triggered its own
    delete-then-insert, causing the second delete to wipe rows
    inserted for the first entity.
    """
    # Two entities both bind to the SAME physical table.
    shared_table = "p.d.shared_table"
    alpha = _make_entity(
        "Alpha",
        props=(
            ResolvedProperty(
                column="alpha_id", logical_name="alpha_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="kind", logical_name="kind", sdk_type="string"
            ),
        ),
        keys=("alpha_id",),
        source=shared_table,
    )
    beta = _make_entity(
        "Beta",
        props=(
            ResolvedProperty(
                column="beta_id", logical_name="beta_id", sdk_type="string"
            ),
            ResolvedProperty(
                column="kind", logical_name="kind", sdk_type="string"
            ),
        ),
        keys=("beta_id",),
        source=shared_table,
    )
    spec = ResolvedGraph(
        name="shared_test", entities=(alpha, beta), relationships=()
    )

    graph = ExtractedGraph(
        name="shared_test",
        nodes=[
            ExtractedNode(
                node_id="sess1:Alpha:alpha_id=a1",
                entity_name="Alpha",
                labels=["Alpha"],
                properties=[
                    ExtractedProperty(name="alpha_id", value="a1"),
                    ExtractedProperty(name="kind", value="alpha"),
                ],
            ),
            ExtractedNode(
                node_id="sess1:Beta:beta_id=b1",
                entity_name="Beta",
                labels=["Beta"],
                properties=[
                    ExtractedProperty(name="beta_id", value="b1"),
                    ExtractedProperty(name="kind", value="beta"),
                ],
            ),
        ],
    )

    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.return_value = []

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=spec,
        bq_client=mock_client,
    )
    result = mat.materialize(graph, session_ids=["sess1"])

    # Both entities should appear in the result.
    assert result["Alpha"] == 1
    assert result["Beta"] == 1

    # Only ONE delete call — both entities share the same table.
    assert mock_client.query.call_count == 1
    delete_sql = mock_client.query.call_args_list[0][0][0]
    assert shared_table in delete_sql

    # Only ONE insert call — both rows batched together.
    assert mock_client.insert_rows_json.call_count == 1
    insert_call = mock_client.insert_rows_json.call_args_list[0]
    assert insert_call[0][0] == shared_table
    rows = insert_call[0][1]
    assert len(rows) == 2

  def test_insert_error_does_not_crash(self):
    mock_client = _mock_bq_client()
    mock_job = MagicMock()
    mock_job.result.return_value = None
    mock_client.query.return_value = mock_job
    mock_client.insert_rows_json.side_effect = Exception("Insert failed")

    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=mock_client,
    )
    result = mat.materialize(self._make_graph(), session_ids=["sess1"])
    # No entries in result because inserts failed.
    assert result == {}

  @pytest.mark.parametrize(
      "failure, expected",
      [
          pytest.param(
              [
                  {
                      "index": 0,
                      "errors": [
                          {"reason": "invalid", "message": "wrong\n type"}
                      ],
                  },
                  {"index": 1, "errors": [{"message": "second row detail"}]},
              ],
              "2 row(s) rejected: invalid wrong type",
              id="row_errors",
          ),
          pytest.param(
              [
                  {
                      "index": 0,
                      "errors": [{"reason": "stopped", "message": ""}],
                  },
                  {
                      "index": 1,
                      "errors": [{"reason": "invalid", "message": "bad row"}],
                  },
              ],
              "2 row(s) rejected: invalid bad row",
              id="stopped_rows",
          ),
          pytest.param(
              [
                  None,
                  {"index": 0, "errors": [None, {}, {"message": "  "}]},
                  {
                      "index": 1,
                      "errors": [
                          {
                              "reason": "invalid",
                              "location": "score",
                              "message": " Invalid value ",
                          }
                      ],
                  },
              ],
              "3 row(s) rejected: invalid score Invalid value",
              id="skip_empty_and_malformed_errors",
          ),
          pytest.param(
              [
                  {"errors": [{"reason": "stopped", "message": "first row"}]},
                  {"errors": [{"reason": "stopped", "message": "second row"}]},
              ],
              "2 row(s) rejected: stopped first row",
              id="all_stopped",
          ),
          pytest.param(
              [
                  {"errors": [{}, {"message": "  "}]},
                  {"errors": [{"reason": "stopped", "message": "second row"}]},
              ],
              "2 row(s) rejected: stopped second row",
              id="all_stopped_after_empty_errors",
          ),
          pytest.param(
              [
                  {"errors": 42},
                  {"errors": ({"reason": "stopped", "message": "second row"},)},
              ],
              "2 row(s) rejected: stopped second row",
              id="all_stopped_after_malformed_errors_value",
          ),
          pytest.param(
              [
                  {"errors": [{"reason": "stopped", "message": "first row"}]},
                  {"errors": [{"reason": "invalid", "location": "score"}]},
              ],
              "2 row(s) rejected: invalid score",
              id="reason_and_location_without_message",
          ),
          pytest.param(
              [{"index": 0, "errors": []}],
              "1 row(s) rejected",
              id="no_error_details",
          ),
          pytest.param(RuntimeError(""), "RuntimeError", id="empty_exception"),
          pytest.param(
              RuntimeError("invalid\x1bvalue\x00in\x07score"),
              "invalid value in score",
              id="control_characters",
          ),
          pytest.param(RuntimeError("x" * 500), "x" * 500, id="at_limit"),
          pytest.param(
              RuntimeError("x" * 501), "x" * 497 + "...", id="over_limit"
          ),
          pytest.param(
              RuntimeError("streaming failed\n" + "x" * 600),
              "streaming failed " + "x" * 480 + "...",
              id="exception",
          ),
          pytest.param([], None, id="success"),
      ],
  )
  def test_streaming_insert_error(self, failure, expected):
    client = _mock_bq_client()
    if isinstance(failure, Exception):
      client.insert_rows_json.side_effect = failure
    else:
      client.insert_rows_json.return_value = failure
    mat = OntologyMaterializer(
        project_id="proj",
        dataset_id="ds",
        spec=_simple_spec(),
        bq_client=client,
    )

    graph = ExtractedGraph(
        name="test_graph",
        nodes=[
            ExtractedNode(
                node_id=f"sess1:Alpha:alpha_id={a}", entity_name="Alpha"
            )
            for a in ("a1", "a2")
        ],
    )
    result = mat.materialize_with_status(graph, ["sess1"])

    status = result.table_statuses["p.d.alpha_table"]
    assert status.insert_error == expected
    assert status.insert_status == ("insert_failed" if failure else "inserted")


@pytest.mark.parametrize(
    "message, other_message, expected",
    [
        pytest.param(
            "Query column score has type STRING instead of INT64",
            "Processing aborted",
            "Query column score has type STRING instead of INT64",
            id="specific_top_level_error",
        ),
        pytest.param(
            "Invalid integer value: errors[]",
            "Processing aborted",
            "Invalid integer value: errors[]",
            id="rejected_value_contains_errors_collection_name",
        ),
        pytest.param(
            "Invalid integer value: encountered too many errors",
            "Processing aborted",
            "Invalid integer value: encountered too many errors",
            id="rejected_value_repeats_summary_words",
        ),
        pytest.param(
            'Invalid integer value: "JSON table encountered too many errors"',
            "Processing aborted",
            'Invalid integer value: "JSON table encountered too many errors"',
            id="rejected_value_repeats_full_summary",
        ),
        pytest.param(
            'Invalid integer value: "Too many errors encountered."',
            "Processing aborted",
            'Invalid integer value: "Too many errors encountered."',
            id="rejected_value_repeats_legacy_summary",
        ),
        pytest.param(
            'Invalid value: "a. Please look into the errors[] collection for'
            ' more details. File: gs://b/f.json"',
            "Processing aborted",
            'Invalid value: "a. Please look into the errors[] collection for'
            ' more details. File: gs://b/f.json"',
            id="rejected_value_repeats_load_hint",
        ),
        pytest.param(
            "Error while reading data, error message: JSON processing"
            " encountered too many errors, giving up. Rows: 1; errors: 1.",
            "No such field: score",
            "No such field: score",
            id="processing_summary",
        ),
        pytest.param(
            "Too many errors encountered.",
            "No such field: score",
            "No such field: score",
            id="legacy_summary",
        ),
        pytest.param(
            "Too many errors encountered",
            "No such field: score",
            "No such field: score",
            id="legacy_summary_without_period",
        ),
        pytest.param(
            "Too many errors encountered. Limit is: 0.",
            "No such field: score",
            "No such field: score",
            id="legacy_summary_with_limit",
        ),
        pytest.param(
            "Too many errors encountered. Limit is: 0. Field: score",
            "No such field: score",
            "Too many errors encountered. Limit is: 0. Field: score",
            id="specific_error_starts_with_legacy_summary_with_limit",
        ),
        pytest.param(
            "Too many errors encountered. Limit is: 100",
            "No such field: score",
            "No such field: score",
            id="legacy_summary_with_multi_digit_limit_without_period",
        ),
        pytest.param(
            "Too many errors encountered. Field: score has type STRING",
            "No such field: score",
            "Too many errors encountered. Field: score has type STRING",
            id="specific_error_starts_with_legacy_summary",
        ),
        pytest.param(
            "Error while reading table: p.d.ext, error message: JSON table"
            " encountered too many errors, giving up. Rows: 1; errors: 1."
            " Please look into the errors[] collection for more details.",
            "No such field: score",
            "No such field: score",
            id="summary_hint",
        ),
        pytest.param(
            "Error while reading table: p.d.ext, error message: JSON table"
            " encountered too many errors, giving up. Rows: 1; errors: 1."
            " Please look into the errors[] collection for more details."
            " File: gs://b/f.json",
            "No such field: score",
            "No such field: score",
            id="summary_hint_with_file",
        ),
        pytest.param(
            5,
            "No such field: score",
            "No such field: score",
            id="non_string_top_message",
        ),
        pytest.param(
            "JSON table encountered too many errors",
            "\x00\x1b",
            "400 JSON table encountered too many errors",
            id="control_only_detail",
        ),
    ],
)
def test_format_job_insert_error(message, other_message, expected):
  job = MagicMock(
      error_result={"message": message},
      errors=[{"message": other_message}],
  )
  assert _format_insert_error(BadRequest(str(message)), job) == expected


def test_format_job_insert_error_reads_details_for_empty_result():
  job = MagicMock(error_result={}, errors=[{"message": "No such field: score"}])
  assert (
      _format_insert_error(BadRequest("job failed"), job)
      == "No such field: score"
  )


def test_format_job_insert_error_ignores_non_list_errors():
  job = MagicMock(
      error_result={"message": "JSON table encountered too many errors"},
      errors=({"message": "No such field: score"},),
  )
  assert _format_insert_error(BadRequest("job failed"), job) == "400 job failed"


@pytest.mark.parametrize(
    "reason, location, message, expected",
    [
        (
            "accessDenied",
            "target",
            "No access to target",
            "accessDenied target No access to target",
        ),
        (
            "accessDenied",
            "target",
            "accessDenied: No access to target",
            "accessDenied target No access to target",
        ),
        ("accessDenied", "target", "accessDenied", "accessDenied target"),
        (
            "invalid",
            "score",
            "invalid value for field",
            "invalid score invalid value for field",
        ),
        ("invalid", "", "invalid value for field", "invalid value for field"),
        (
            "invalid",
            "",
            "invalidated value",
            "invalid invalidated value",
        ),
        ("r" * 600, "", "r" * 600 + " value", "r" * 64 + " value"),
        ("invalid", "", "invalid ::1", "invalid ::1"),
        ("invalid", "score", "invalid: ::1", "invalid score ::1"),
        ("invalid", "score", "invalid:::1", "invalid score ::1"),
        ("invalid", "  ", "invalid value for field", "invalid value for field"),
        (
            "r" * 600,
            "score",
            "Invalid value",
            "r" * 64 + " score Invalid value",
        ),
        (
            "invalid",
            "l" * 600,
            "Invalid value",
            "invalid " + "l" * 128 + " Invalid value",
        ),
    ],
    ids=[
        "plain",
        "reason_prefix",
        "reason_only",
        "leading_word",
        "leading_word_without_location",
        "partial_word_without_location",
        "long_leading_word_without_location",
        "leading_colons_after_space",
        "leading_colons_after_separator_colon",
        "leading_colons_after_separator_colon_without_space",
        "leading_word_with_blank_location",
        "long_reason",
        "long_location",
    ],
)
def test_format_specific_job_error_with_metadata(
    reason, location, message, expected
):
  job = MagicMock(
      error_result={
          "reason": reason,
          "location": location,
          "message": message,
      },
      errors=[{"reason": "stopped", "message": "Processing aborted"}],
  )
  assert _format_insert_error(BadRequest(message), job) == expected


class TestBatchLoadStaging:
  """The staging load must hold every row before the target is touched."""

  _TABLE = "p.d.alpha_table"

  def _load(self, client, rows):
    mat = OntologyMaterializer(
        project_id="p",
        dataset_id="d",
        spec=_simple_spec(),
        bq_client=client,
        write_mode="batch_load",
    )
    return mat._batch_load_table(self._TABLE, rows, ["sess1"])

  @pytest.mark.parametrize(
      "bad_row",
      [
          {"alpha_id": "a2", "score": "not a number"},
          {"alpha_id": "a2", "score": 0.5, "unknown_column": 1},
      ],
      ids=["bad_value", "unknown_column"],
  )
  def test_tolerant_client_defaults_do_not_reach_the_staging_load(
      self, bad_row
  ):
    client = bigquery.Client(
        project="p",
        credentials=AnonymousCredentials(),
        default_load_job_config=bigquery.LoadJobConfig(
            max_bad_records=1, ignore_unknown_values=True
        ),
    )
    configs = []

    def run_load(data_file, destination, *, job_config, **kwargs):
      # Reject rows the way BigQuery does for the merged job config.
      configs.append(job_config)
      job = MagicMock(output_rows=2)
      rejected = "unknown_column" not in bad_row or (
          not job_config.ignore_unknown_values
      )
      if rejected:
        job.output_rows = 1
        if not job_config.max_bad_records:
          job.result.side_effect = BadRequest("row 2 rejected")
      return job

    with (
        patch.object(
            client, "load_table_from_file", side_effect=run_load
        ) as load,
        patch.object(client, "get_table", return_value=MagicMock(schema=[])),
        patch.object(client, "query") as query,
        patch.object(client, "delete_table") as delete_table,
    ):
      status = self._load(client, [{"alpha_id": "a1", "score": 0.9}, bad_row])

    (config,) = configs
    assert config.max_bad_records == 0
    assert config.ignore_unknown_values is False
    query.assert_not_called()
    staging_ref = str(load.call_args.args[1])
    assert staging_ref.startswith(f"{self._TABLE}_staging_")
    delete_table.assert_called_once_with(staging_ref, not_found_ok=True)
    assert status.insert_status == "insert_failed"
    assert (status.rows_attempted, status.rows_inserted) == (2, 0)
    assert "row 2 rejected" in status.insert_error

  @pytest.mark.parametrize("staged", [0, 1, 3, None])
  def test_staged_row_count_mismatch_keeps_the_target(self, staged, caplog):
    client = _mock_bq_client()
    client.get_table.return_value.schema = []
    client.load_table_from_json.return_value.output_rows = staged

    status = self._load(client, [{"alpha_id": "a1"}, {"alpha_id": "a2"}])

    client.query.assert_not_called()
    staging_ref = client.load_table_from_json.call_args.args[1]
    assert staging_ref.startswith(f"{self._TABLE}_staging_")
    client.delete_table.assert_called_once_with(staging_ref, not_found_ok=True)
    assert status.insert_status == "insert_failed"
    assert (status.rows_attempted, status.rows_inserted) == (2, 0)
    assert f"staged {staged} of 2 rows" in caplog.text
    assert status.insert_error == (
        f"staged {staged} of 2 rows; target left unchanged"
    )

  def test_insert_from_staging_failure_reports_reason(self):
    client = _mock_bq_client()
    client.get_table.return_value.schema = []
    client.load_table_from_json.return_value.output_rows = 1
    client.query.side_effect = [
        MagicMock(),
        MagicMock(result=MagicMock(side_effect=RuntimeError("insert denied"))),
    ]

    status = self._load(client, [{"alpha_id": "a1"}])

    assert status.cleanup_status == "deleted"
    assert status.insert_status == "insert_failed"
    assert status.insert_error == "insert denied"

  def test_complete_staging_load_replaces_the_target_rows(self):
    client = _mock_bq_client()
    client.get_table.return_value.schema = []
    client.load_table_from_json.return_value.output_rows = 2

    status = self._load(client, [{"alpha_id": "a1"}, {"alpha_id": "a2"}])

    delete_sql, insert_sql = [c.args[0] for c in client.query.call_args_list]
    assert "DELETE" in delete_sql
    assert insert_sql.startswith(f"INSERT INTO `{self._TABLE}`")
    assert status.insert_status == "inserted"
    assert status.rows_inserted == 2
    assert status.insert_error is None


class TestTablesTogether:
  """Separate tables are written at the same time, each in its own order."""

  _TABLES = ["p.d.alpha_table", "p.d.beta_table", "p.d.alpha_beta_edges"]

  def _client(self, fail="nothing"):
    """Waits until all three tables have started; the first ends last."""
    client = _mock_bq_client()
    client.steps = {table: [] for table in self._TABLES}
    everyone = threading.Barrier(len(self._TABLES), timeout=5)

    def step(name, text):
      (table,) = [t for t in self._TABLES if t in text]
      if not client.steps[table]:
        everyone.wait()
        time.sleep(0.05 * (2 - self._TABLES.index(table)))
      client.steps[table].append(name)
      if fail == f"{name} {table}":
        raise RuntimeError("denied")

    def query(sql, job_config=None):
      step(sql.split()[0], sql)
      return MagicMock()

    def load(rows, staging_ref, job_config=None):
      step("LOAD", staging_ref)
      return MagicMock(output_rows=len(rows))

    client.query.side_effect = query
    client.load_table_from_json.side_effect = load
    client.insert_rows_json.side_effect = lambda ref, rows: step("STREAM", ref)
    client.get_table.return_value.schema = []
    return client

  def _materializer(self, **kwargs):
    return OntologyMaterializer(
        project_id="p", dataset_id="d", spec=_simple_spec(), **kwargs
    )

  @pytest.mark.parametrize(
      "write_mode, steps",
      [
          ("batch_load", ["LOAD", "DELETE", "INSERT"]),
          ("streaming", ["DELETE", "STREAM"]),
      ],
  )
  def test_one_failed_table_leaves_the_others_alone(self, write_mode, steps):
    failed = "p.d.beta_table"
    client = self._client(fail=f"{steps[-1]} {failed}")
    mat = self._materializer(bq_client=client, write_mode=write_mode)

    result = mat.materialize_with_status(
        TestMaterialize()._make_graph(), ["sess1"]
    )

    assert client.steps == {table: steps for table in self._TABLES}
    assert list(result.table_statuses) == self._TABLES
    assert [
        (status.table_ref, status.insert_status, status.insert_error)
        for status in result.table_statuses.values()
    ] == [
        ("p.d.alpha_table", "inserted", None),
        ("p.d.beta_table", "insert_failed", "denied"),
        ("p.d.alpha_beta_edges", "inserted", None),
    ]
    assert result.row_counts == {"Alpha": 1, "AlphaToBeta": 1}

  def test_create_tables_makes_one_client_and_keeps_the_order(self):
    client = self._client(fail="CREATE p.d.beta_table")
    with patch(
        "bigquery_agent_analytics.ontology_materializer.make_bq_client",
        side_effect=lambda *_, **__: time.sleep(0.05) or client,
    ) as make_client:
      created = self._materializer().create_tables()

    make_client.assert_called_once()
    assert list(created.items()) == [
        ("Alpha", "p.d.alpha_table"),
        ("AlphaToBeta", "p.d.alpha_beta_edges"),
    ]

  def test_no_request_before_the_http_session_is_ready(self):
    ready = []
    ready_at_request = []

    def configure(session, *_):
      time.sleep(0.05)
      ready.append(session)

    def request(session, *_, **__):
      ready_at_request.append(session in ready)
      raise RuntimeError("offline")

    client = bigquery.Client(project="p", credentials=AnonymousCredentials())
    with (
        patch.object(AuthorizedSession, "configure_mtls_channel", configure),
        patch.object(AuthorizedSession, "request", request),
    ):
      assert self._materializer(bq_client=client).create_tables() == {}

    assert len(ready) == 1
    assert ready_at_request == [True] * 3

  @pytest.mark.parametrize("tables", [1, 3])
  @pytest.mark.parametrize(
      "operation, tries_per_table",
      [("create", 1), ("batch_load", 2), ("streaming", 1)],
  )
  def test_failed_certificate_setup_sends_nothing(
      self, monkeypatch, operation, tries_per_table, tables
  ):
    monkeypatch.setenv("GOOGLE_API_USE_CLIENT_CERTIFICATE", "true")
    spec = _simple_spec()
    if tables == 1:
      spec = ResolvedGraph(
          name="g", entities=spec.entities[:1], relationships=()
      )

    def write(mat):
      if operation == "create":
        mat.create_tables()
      else:
        mat.materialize_with_status(TestMaterialize()._make_graph(), ["sess1"])

    # The client is made on the first try, or on any later one up to the last.
    for failed_tries in range(1 + tables * tries_per_table):
      client = bigquery.Client(
          project="p",
          credentials=AnonymousCredentials(),
          client_options={
              "client_cert_source": MagicMock(side_effect=OSError("no cert"))
          },
      )
      mat = OntologyMaterializer(
          project_id="p",
          dataset_id="d",
          spec=spec,
          write_mode="streaming" if operation == "create" else operation,
      )
      tries = [RuntimeError("no credentials")] * failed_tries + [client]
      with (
          patch(
              "bigquery_agent_analytics.ontology_materializer.make_bq_client",
              side_effect=tries,
          ) as make,
          patch.object(AuthorizedSession, "request") as request,
          patch.object(
              AuthorizedSession, "close", side_effect=OSError("close failed")
          ) as close,
      ):
        for _ in range(2):  # The second call must not reuse the session.
          # google-auth versions differ in which of the two they raise.
          with pytest.raises((MutualTLSChannelError, OSError)) as error:
            write(mat)
          assert "close failed" not in str(error.value)
          assert client._http_internal is None
      assert make.call_count == failed_tries + 1
      request.assert_not_called()
      if failed_tries == 0:  # Each call stops at once, before any table.
        assert close.call_count == 2

  def test_strict_mock_client_keeps_the_setup_error(self):
    client = MagicMock(spec_set=bigquery.Client)
    type(client)._http = PropertyMock(side_effect=OSError("no cert"))
    with pytest.raises(OSError, match="no cert"):
      self._materializer(bq_client=client).create_tables()

    session = MagicMock()
    type(client)._http_internal = property(lambda self: session)  # Read-only.
    with pytest.raises(OSError, match="no cert"):
      self._materializer(bq_client=client).create_tables()
    session.close.assert_called()

  def test_client_needs_no_http_session(self):
    all_running = threading.Barrier(3, timeout=5)

    def query(sql, job_config):
      all_running.wait()
      return MagicMock()

    client = SimpleNamespace(query=query)
    created = self._materializer(bq_client=client).create_tables()
    assert list(created) == ["Alpha", "Beta", "AlphaToBeta"]

  @pytest.mark.parametrize("write_mode", ["batch_load", "streaming"])
  def test_client_that_cannot_be_made_fails_each_table(self, write_mode):
    with patch(
        "bigquery_agent_analytics.ontology_materializer.make_bq_client",
        side_effect=RuntimeError("no credentials"),
    ) as make:
      assert self._materializer().create_tables() == {}
      assert make.call_count == 1 + len(self._TABLES)
      result = self._materializer(
          write_mode=write_mode
      ).materialize_with_status(TestMaterialize()._make_graph(), ["sess1"])

    assert result.row_counts == {}
    assert [
        (status.table_ref, status.insert_status, status.insert_error)
        for status in result.table_statuses.values()
    ] == [(table, "insert_failed", "no credentials") for table in self._TABLES]

  def test_client_made_on_the_second_try_is_shared(self):
    clients = iter([RuntimeError("try again"), _mock_bq_client()])

    def make_client(*_, **__):
      client = next(clients)
      time.sleep(0.05)
      if isinstance(client, Exception):
        raise client
      return client

    with patch(
        "bigquery_agent_analytics.ontology_materializer.make_bq_client",
        side_effect=make_client,
    ) as make:
      created = self._materializer().create_tables()

    assert make.call_count == 2
    assert list(created) == ["Alpha", "Beta", "AlphaToBeta"]

  def test_no_insert_when_the_delete_had_no_client(self):
    client = _mock_bq_client()
    client.insert_rows_json.return_value = []
    no_credentials = RuntimeError("Your default credentials were not found.")
    with patch(
        "bigquery_agent_analytics.ontology_materializer.make_bq_client",
        side_effect=[no_credentials, no_credentials, client],
    ):
      result = self._materializer().materialize_with_status(
          TestMaterialize()._make_graph(), ["sess1"]
      )

    assert [
        (status.cleanup_status, status.insert_status, status.idempotent)
        for status in result.table_statuses.values()
    ] == [("delete_failed", "insert_failed", False)] + [
        ("deleted", "inserted", True)
    ] * 2
    inserted = [c.args[0] for c in client.insert_rows_json.call_args_list]
    assert inserted == self._TABLES[1:]

  def test_no_insert_when_the_delete_had_no_http_session(self):
    """The certificate is missing for the first DELETE and there after it."""
    requests = []

    def request(session, method, url, data=None, **_):
      requests.append(f"{url} {data}")
      raise RuntimeError("offline")

    client = bigquery.Client(project="p", credentials=AnonymousCredentials())
    with (
        patch(
            "bigquery_agent_analytics.ontology_materializer.make_bq_client",
            side_effect=[RuntimeError("no credentials"), client],
        ),
        patch.object(
            AuthorizedSession,
            "configure_mtls_channel",
            side_effect=[OSError("no cert"), None],
        ),
        patch.object(AuthorizedSession, "request", request),
    ):
      result = self._materializer().materialize_with_status(
          TestMaterialize()._make_graph(), ["sess1"]
      )

    first, *others = result.table_statuses.values()
    assert (first.cleanup_status, first.insert_status) == (
        "delete_failed",
        "insert_failed",
    )
    assert first.insert_error == "no cert"
    assert not any("alpha_table" in request for request in requests)
    assert [status.insert_error for status in others] == ["offline"] * 2

  def _write_with_delete_error(self, write_mode, error):
    """Every DELETE fails; *error* gets the table as ``p:d.name``."""
    client = _mock_bq_client()
    client.get_table.return_value.schema = []
    client.load_table_from_json.return_value.output_rows = 1
    client.insert_rows_json.return_value = []
    inserts = []

    def query(sql, job_config=None):
      if sql.startswith("INSERT"):
        inserts.append(sql)
        return MagicMock()
      (table,) = [t for t in self._TABLES if t in sql]
      failure = error(table.replace(".", ":", 1))
      return MagicMock(result=MagicMock(side_effect=failure))

    client.query.side_effect = query
    result = self._materializer(
        bq_client=client, write_mode=write_mode
    ).materialize_with_status(TestMaterialize()._make_graph(), ["sess1"])
    inserts += client.insert_rows_json.call_args_list
    assert len(result.table_statuses) == 3
    return list(result.table_statuses.values()), len(inserts)

  @pytest.mark.parametrize("write_mode", ["batch_load", "streaming"])
  @pytest.mark.parametrize(
      "error, skipped",
      [
          (lambda t: NotFound(f"Not found: Table {t} was not found"), True),
          (lambda t: NotFound(f"Not found: Table {t}2 was not found"), False),
          (lambda t: NotFound(f"Not found: Table x{t} was not found"), False),
          (lambda t: NotFound("Not found: Table p:d.t was not found"), False),
          (lambda t: NotFound("Not found: Dataset p:d was not found"), False),
          (lambda t: NotFound("Not found: Project p"), False),
          (lambda t: NotFound(f"Not found: Job p:US.{t}"), False),
          (lambda t: BadRequest(f"Table {t} was not found"), False),
          (lambda t: BadRequest("rows in the streaming buffer"), False),
      ],
  )
  def test_only_a_missing_table_needs_no_delete(
      self, write_mode, error, skipped, caplog
  ):
    statuses, inserts = self._write_with_delete_error(write_mode, error)
    assert inserts == 3
    for status in statuses:
      assert status.insert_status == "inserted"
      assert status.cleanup_status == (
          "skipped" if skipped else "delete_failed"
      )
      assert status.idempotent == skipped
      warning = f"Delete for sessions failed on {status.table_ref}"
      assert (warning in caplog.text) == (not skipped)

  @pytest.mark.parametrize("write_mode", ["batch_load", "streaming"])
  @pytest.mark.parametrize("error_type", [Forbidden, Unauthorized])
  def test_denied_delete_inserts_nothing(self, write_mode, error_type):
    statuses, inserts = self._write_with_delete_error(
        write_mode,
        lambda t: error_type(
            f"Access Denied: Table {t}: User does not have permission to query"
            f" table {t}, or perhaps it does not exist."
        ),
    )
    assert inserts == 0
    for status in statuses:
      assert (status.cleanup_status, status.insert_status) == (
          "delete_failed",
          "insert_failed",
      )
      assert not status.idempotent
      assert "Access Denied" in status.insert_error

  def test_missing_table_in_a_domain_project(self):
    message = "Not found: Table example.com:p:d.t was not found in location US"
    assert _is_table_missing(NotFound(message), "example.com:p.d.t")

  def test_at_most_eight_tables_at_once(self):
    client = _mock_bq_client()
    lock = threading.Lock()
    running = []
    most = 0

    def query(sql, job_config=None):
      nonlocal most
      with lock:
        running.append(sql)
        most = max(most, len(running))
      time.sleep(0.02)
      with lock:
        running.remove(sql)
      return MagicMock()

    client.query.side_effect = query
    entities = tuple(
        _make_entity(f"E{i}", source=f"p.d.t{i}") for i in range(20)
    )
    mat = OntologyMaterializer(
        project_id="p",
        dataset_id="d",
        spec=ResolvedGraph(name="g", entities=entities, relationships=()),
        bq_client=client,
    )

    assert len(mat.create_tables()) == 20
    assert 1 < most <= 8

  def test_empty_graph_makes_no_client(self):
    with patch(
        "bigquery_agent_analytics.ontology_materializer.make_bq_client"
    ) as make_client:
      result = self._materializer().materialize(
          ExtractedGraph(name="empty"), session_ids=["sess1"]
      )

    assert result == {}
    make_client.assert_not_called()
