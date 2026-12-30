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

"""Tests for ``bigquery_ontology.dataplex_glossary_importer``.

Everything runs offline: :func:`map_dataplex_glossary` is pure, and
:func:`import_dataplex_glossary` is driven by an in-memory fake that
implements the client protocol with the same ``request={...}`` call shape
the real GAPIC client accepts, so neither GCP credentials nor
``google-cloud-dataplex`` are needed. Coverage:

* Mapping: glossary root, categories and terms as abstract SKOS
  entities, hierarchy (top concepts, ``skos_broader``, orphan parents),
  project matching (exact, unless a project ID / project number pair is
  verified, by ``GetGlossary`` or as ``project_alias``).
* Naming: kind-prefixed names, sanitization, category/term pairs that
  normalize alike, same-kind hash-suffixed collisions.
* Records: repeated pages, conflicting records, malformed records.
* API orchestration: request shape, canonical names and the verified
  project pair, nameless responses, error wrapping, pages with
  unreachable locations or without items, item-iterable clients,
  missing dependency, lazy client construction.
* YAML: quoting, multiline / Unicode round-trips, byte-identical output
  and ``compile_fingerprint`` across shuffled and repeated pages.
* Entry links: ``synonym`` (mutual ``skos:altLabel`` plus
  ``skos_exactMatch``), ``related`` (``skos_related``), ``definition``
  (``dataplex:defined_assets``), links to other glossaries or entries
  (``skos:exactMatch`` / ``skos:relatedMatch``), masked ends, skipped and
  conflicting links, list-valued annotations, order independence, the
  flags, bounded ``LookupEntryLinks`` paging (at most 10 per page, a term
  over ``max_links_per_term`` fails, a repeated page token fails before it
  is requested again, on a pager and on raw responses), the lookup
  locations (``link_locations`` / ``--link-location``, against a fake that
  serves each link only from its own location), no lookup without a
  flag, the 2.17.0 dependency check, and the CLI flags.
* Downstream parity: ``concept_index.build_rows``,
  ``compile_concept_index``, ``OntologyRuntime`` and
  ``LabelSynonymResolver``, with and without entry links.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import itertools
import json
import pathlib
import random
import sys
import types
from typing import Any
from unittest import mock

import pytest
from typer.testing import CliRunner

from bigquery_ontology import dataplex_glossary_importer as importer
from bigquery_ontology import load_binding_from_string
from bigquery_ontology import load_ontology_from_string
from bigquery_ontology._fingerprint import compile_fingerprint
from bigquery_ontology._fingerprint import fingerprint_model
from bigquery_ontology.cli import app
from bigquery_ontology.concept_index import build_rows
from bigquery_ontology.dataplex_glossary_importer import DataplexImportError
from bigquery_ontology.dataplex_glossary_importer import import_dataplex_glossary
from bigquery_ontology.dataplex_glossary_importer import map_dataplex_glossary
from bigquery_ontology.dataplex_glossary_importer import MissingDataplexDependencyError
from bigquery_ontology.dataplex_glossary_importer import validate_import_arguments
from bigquery_ontology.graph_ddl_compiler import compile_concept_index

# --------------------------------------------------------------------- #
# Resource names                                                         #
# --------------------------------------------------------------------- #

_PROJECT = "demo-project"
_PROJECT_NUMBER = "123456789012"
_LOCATION = "us-central1"
_GLOSSARY_ID = "retail-glossary"
_GLOSSARY = (
    f"projects/{_PROJECT}/locations/{_LOCATION}/glossaries/{_GLOSSARY_ID}"
)
_GLOSSARY_BY_NUMBER = (
    f"projects/{_PROJECT_NUMBER}/locations/{_LOCATION}/glossaries/"
    f"{_GLOSSARY_ID}"
)
_OTHER_GLOSSARY = (
    f"projects/{_PROJECT}/locations/{_LOCATION}/glossaries/finance"
)

_COMPILER_VERSION = "test-compiler 0.0.1"
_CONCEPT_INDEX_TABLE = "demo-project.glossary.retail_concept_index"


def _category_name(category_id: str, glossary: str = _GLOSSARY) -> str:
  return f"{glossary}/categories/{category_id}"


def _term_name(term_id: str, glossary: str = _GLOSSARY) -> str:
  return f"{glossary}/terms/{term_id}"


def _hash8(raw_id: str) -> str:
  return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]


# --------------------------------------------------------------------- #
# Records and fake client                                                #
# --------------------------------------------------------------------- #


@dataclasses.dataclass
class FakeGlossary:
  name: str = _GLOSSARY
  uid: str = ""
  display_name: str = ""
  description: str = ""


@dataclasses.dataclass
class FakeConcept:
  """Stands in for ``GlossaryCategory`` / ``GlossaryTerm``."""

  name: str
  parent: str = _GLOSSARY
  display_name: str = ""
  description: str = ""
  uid: str = ""


def _category(category_id: str, **kwargs: Any) -> FakeConcept:
  return FakeConcept(name=_category_name(category_id), **kwargs)


def _term(term_id: str, **kwargs: Any) -> FakeConcept:
  return FakeConcept(name=_term_name(term_id), **kwargs)


@dataclasses.dataclass
class FakePage:
  """A ``List...Response`` page, as a GAPIC pager's ``pages`` yields it."""

  categories: list = dataclasses.field(default_factory=list)
  terms: list = dataclasses.field(default_factory=list)
  unreachable_locations: list = dataclasses.field(default_factory=list)


class FakePager:
  """A GAPIC-style pager: ``pages`` yields the responses lazily, while
  iterating the pager yields only items (and so hides
  ``unreachable_locations``)."""

  def __init__(self, pages: list[FakePage], items_attr: str) -> None:
    self._pages = pages
    self._items_attr = items_attr

  @property
  def pages(self):
    yield from self._pages

  def __iter__(self):
    for page in self.pages:
      yield from getattr(page, self._items_attr)


class FakeGlossaryClient:
  """In-memory ``BusinessGlossaryServiceClient``.

  List calls return a lazy generator over pre-built pages, like a GAPIC
  pager, so a test can shuffle, repeat, or break pages. Pages given as
  :class:`FakePage` objects come back as a :class:`FakePager` instead.
  """

  def __init__(
      self,
      *,
      glossary: FakeGlossary | None = None,
      categories: list | tuple = (),
      terms: list | tuple = (),
      category_pages: list[Any] | None = None,
      term_pages: list[Any] | None = None,
      errors: dict[str, Exception] | None = None,
  ) -> None:
    self.glossary = glossary or FakeGlossary()
    self.category_pages = (
        category_pages if category_pages is not None else [list(categories)]
    )
    self.term_pages = term_pages if term_pages is not None else [list(terms)]
    self.errors = errors or {}
    self.calls: list[tuple[str, Any]] = []

  def _record(self, method: str, request: Any) -> None:
    self.calls.append((method, request))
    if method in self.errors:
      raise self.errors[method]

  @staticmethod
  def _pager(pages, items_attr):
    if any(isinstance(page, FakePage) for page in pages):
      return FakePager(pages, items_attr)
    return (item for page in pages for item in page)

  def get_glossary(self, request=None, **kwargs):
    self._record("get_glossary", request)
    return self.glossary

  def list_glossary_categories(self, request=None, **kwargs):
    self._record("list_glossary_categories", request)
    return self._pager(self.category_pages, "categories")

  def list_glossary_terms(self, request=None, **kwargs):
    self._record("list_glossary_terms", request)
    return self._pager(self.term_pages, "terms")


class PermissionDenied(Exception):
  """Name-compatible with ``google.api_core.exceptions.PermissionDenied``."""

  code = 403


class Unauthenticated(Exception):
  code = 401


def _map(categories=(), terms=(), *, glossary=None, **kwargs):
  return map_dataplex_glossary(
      glossary or FakeGlossary(), categories, terms, **kwargs
  )


def _entity(ontology, name: str):
  matches = [e for e in ontology.entities if e.name == name]
  assert len(matches) == 1, [e.name for e in ontology.entities]
  return matches[0]


def _relationships(ontology) -> list[tuple[str, str, str]]:
  return [(r.name, r.from_, r.to) for r in ontology.relationships]


def _notations(ontology) -> dict[str, str]:
  return {e.name: e.annotations["skos:notation"] for e in ontology.entities}


def _binding_for(ontology):
  """A binding with no entity bindings; abstract entities need none."""
  return load_binding_from_string(
      f"""\
binding: {ontology.ontology}_bq
ontology: {ontology.ontology}
target:
  backend: bigquery
  project: demo-project
  dataset: glossary
""",
      ontology=ontology,
  )


# --------------------------------------------------------------------- #
# A small nested retail glossary                                         #
# --------------------------------------------------------------------- #


def _retail_glossary() -> FakeGlossary:
  return FakeGlossary(
      name=_GLOSSARY,
      uid="7f3c2a10-uid",
      display_name="Retail Glossary",
      description="  Shared retail vocabulary.  ",
  )


def _retail_categories() -> list[FakeConcept]:
  return [
      _category("customer", display_name="Customer"),
      _category(
          "metrics",
          parent=_category_name("customer"),
          display_name="Metrics",
          description="Business KPIs.",
      ),
  ]


def _retail_terms() -> list[FakeConcept]:
  return [
      _term(
          "clv-2024",
          parent=_category_name("metrics"),
          display_name="Customer Lifetime Value",
          description="Projected revenue from one customer.",
      ),
      _term("churn", parent=_category_name("customer"), display_name="Churn"),
      _term("retention", parent=_GLOSSARY, display_name="Retention"),
  ]


def _map_retail():
  return map_dataplex_glossary(
      _retail_glossary(), _retail_categories(), _retail_terms()
  )


_RETAIL_EXPECTED_YAML = """\
ontology: retail_glossary
description: Shared retail vocabulary.
annotations:
  dataplex:glossary: projects/demo-project/locations/us-central1/glossaries/retail-glossary
  dataplex:uid: "7f3c2a10-uid"

entities:
  - name: category_customer
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/categories/customer
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: customer
      skos:prefLabel: Customer
      skos:topConceptOf: projects/demo-project/locations/us-central1/glossaries/retail-glossary
  - name: category_metrics
    abstract: true
    description: Business KPIs.
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/categories/metrics
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: metrics
      skos:prefLabel: Metrics
  - name: term_churn
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/churn
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: churn
      skos:prefLabel: Churn
  - name: term_clv_2024
    abstract: true
    description: Projected revenue from one customer.
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/clv-2024
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: clv-2024
      skos:prefLabel: Customer Lifetime Value
  - name: term_retention
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/retention
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: retention
      skos:prefLabel: Retention
      skos:topConceptOf: projects/demo-project/locations/us-central1/glossaries/retail-glossary

relationships:
  - name: skos_broader
    abstract: true
    from: category_metrics
    to: category_customer
  - name: skos_broader
    abstract: true
    from: term_churn
    to: category_customer
  - name: skos_broader
    abstract: true
    from: term_clv_2024
    to: category_metrics
"""

_RETAIL_EXPECTED_SUMMARY = """\
Imported Dataplex glossary: projects/demo-project/locations/us-central1/glossaries/retail-glossary
Ontology name sanitized: 'retail-glossary' -> 'retail_glossary'
Categories imported as abstract entities: 2
Terms imported as abstract entities: 3
SKOS relationships imported as abstract: 3 skos_broader
Resource IDs with characters outside [A-Za-z0-9_] replaced by '_' (raw IDs kept in skos:notation): 1
Note: all entities are abstract (SKOS-only), so nothing is bound to tables. \
`gm compile` and OntologyRuntime still need a companion binding; one with no \
entities is enough for `gm compile --emit-concept-index --concept-index-table \
...`."""


# --------------------------------------------------------------------- #
# map_dataplex_glossary: golden output and root                          #
# --------------------------------------------------------------------- #


def test_retail_glossary_golden_yaml_and_summary():
  yaml_text, summary = _map_retail()

  assert yaml_text == _RETAIL_EXPECTED_YAML
  assert summary == _RETAIL_EXPECTED_SUMMARY
  load_ontology_from_string(yaml_text)


def test_root_metadata_maps_to_ontology_fields():
  ontology = load_ontology_from_string(_map_retail()[0])

  assert ontology.ontology == "retail_glossary"
  assert ontology.description == "Shared retail vocabulary."
  assert ontology.annotations == {
      "dataplex:glossary": _GLOSSARY,
      "dataplex:uid": "7f3c2a10-uid",
  }
  assert ontology.version is None


def test_blank_glossary_metadata_is_omitted():
  glossary = FakeGlossary(uid="  ", display_name="", description="\n\t ")
  ontology = load_ontology_from_string(
      _map(terms=[_term("customer")], glossary=glossary)[0]
  )

  assert ontology.description is None
  assert ontology.annotations == {"dataplex:glossary": _GLOSSARY}


def test_records_may_be_mappings_and_generators():
  glossary = {"name": _GLOSSARY, "uid": "u-1", "description": "Retail."}
  terms = (
      {"name": _term(t).name, "parent": _GLOSSARY, "display_name": t.title()}
      for t in ("churn", "retention")
  )
  ontology = load_ontology_from_string(
      map_dataplex_glossary(glossary, [], terms)[0]
  )

  assert [e.name for e in ontology.entities] == ["term_churn", "term_retention"]
  assert _entity(ontology, "term_churn").annotations["skos:prefLabel"] == (
      "Churn"
  )


# --------------------------------------------------------------------- #
# Entities and hierarchy                                                 #
# --------------------------------------------------------------------- #


def test_categories_and_terms_become_abstract_skos_entities():
  ontology = load_ontology_from_string(
      _map(
          categories=[_category("party", display_name=" Party ")],
          terms=[
              _term(
                  "customer",
                  display_name="Customer",
                  description="  A person who buys.\n",
              ),
              _term("anonymous", display_name="   ", description="   "),
          ],
      )[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_party",
      "term_anonymous",
      "term_customer",
  ]
  assert all(e.abstract for e in ontology.entities)
  assert all(not e.properties and e.keys is None for e in ontology.entities)
  customer = _entity(ontology, "term_customer")
  assert customer.description == "A person who buys."
  assert customer.annotations == {
      "dataplex:resource": _term_name("customer"),
      "skos:inScheme": _GLOSSARY,
      "skos:notation": "customer",
      "skos:prefLabel": "Customer",
      "skos:topConceptOf": _GLOSSARY,
  }
  assert _entity(ontology, "category_party").annotations["skos:prefLabel"] == (
      "Party"
  )
  anonymous = _entity(ontology, "term_anonymous")
  assert anonymous.description is None
  assert "skos:prefLabel" not in anonymous.annotations


def test_top_level_and_nested_concepts():
  ontology = load_ontology_from_string(_map_retail()[0])

  for name in ("category_customer", "term_retention"):
    annotations = _entity(ontology, name).annotations
    assert annotations["skos:topConceptOf"] == _GLOSSARY
    assert annotations["skos:inScheme"] == _GLOSSARY
  for name in ("category_metrics", "term_clv_2024", "term_churn"):
    annotations = _entity(ontology, name).annotations
    assert annotations["skos:inScheme"] == _GLOSSARY
    assert "skos:topConceptOf" not in annotations
  assert _relationships(ontology) == [
      ("skos_broader", "category_metrics", "category_customer"),
      ("skos_broader", "term_churn", "category_customer"),
      ("skos_broader", "term_clv_2024", "category_metrics"),
  ]
  assert all(r.abstract for r in ontology.relationships)


def test_relationships_are_sorted_by_child_whatever_the_input_order():
  # Twelve edges whose parents cycle through three categories, fed in reverse
  # order. The expected order (by child, so not grouped by parent) is neither
  # the input order nor the hash order of the edge set: an unsorted emission
  # would match it only with probability 1/12!.
  parents = ["c", "a", "b"]
  terms = [
      _term(f"t{i:02d}", parent=_category_name(parents[i % 3]))
      for i in reversed(range(12))
  ]

  ontology = load_ontology_from_string(
      _map(categories=[_category(p) for p in parents], terms=terms)[0]
  )

  assert _relationships(ontology) == [
      ("skos_broader", f"term_t{i:02d}", f"category_{parents[i % 3]}")
      for i in range(12)
  ]


def test_project_alias_admits_the_other_form_of_the_glossary_project():
  """With a verified pair, records and parents may name the glossary's
  project by ID or by number."""
  glossary = FakeGlossary(name=_GLOSSARY_BY_NUMBER)
  ontology = load_ontology_from_string(
      _map(
          categories=[
              FakeConcept(
                  name=_category_name("customer", _GLOSSARY_BY_NUMBER),
                  parent=_GLOSSARY,
              )
          ],
          terms=[
              FakeConcept(
                  name=_term_name("buyer", _GLOSSARY_BY_NUMBER),
                  parent=_category_name("customer", _GLOSSARY),
              ),
              FakeConcept(
                  name=_term_name("visit", _GLOSSARY),
                  parent=_GLOSSARY_BY_NUMBER,
              ),
          ],
          glossary=glossary,
          project_alias=_PROJECT,
      )[0]
  )

  assert ontology.annotations["dataplex:glossary"] == _GLOSSARY_BY_NUMBER
  for name in ("category_customer", "term_visit"):
    annotations = _entity(ontology, name).annotations
    assert annotations["skos:topConceptOf"] == _GLOSSARY_BY_NUMBER
    assert annotations["skos:inScheme"] == _GLOSSARY_BY_NUMBER
  assert _relationships(ontology) == [
      ("skos_broader", "term_buyer", "category_customer")
  ]
  # The resource name is kept exactly as returned.
  assert _entity(ontology, "term_visit").annotations["dataplex:resource"] == (
      _term_name("visit", _GLOSSARY)
  )


def test_without_project_alias_the_other_form_is_another_project():
  """An ID and a number can't be compared offline, so without a verified
  pair they never match; the error and the summary say how to pair them."""
  with pytest.raises(ValueError, match="does not belong to glossary") as info:
    _map(
        terms=[FakeConcept(name=_term_name("visit", _GLOSSARY))],
        glossary=FakeGlossary(name=_GLOSSARY_BY_NUMBER),
    )
  assert f"import {_GLOSSARY} instead" in str(info.value)

  yaml_text, summary = _map(
      categories=[
          FakeConcept(
              name=_category_name("customer", _GLOSSARY_BY_NUMBER),
              parent=_GLOSSARY,
          )
      ],
      terms=[
          FakeConcept(
              name=_term_name("buyer", _GLOSSARY_BY_NUMBER),
              parent=_category_name("customer", _GLOSSARY),
          ),
          FakeConcept(
              name=_term_name("ghost", _GLOSSARY_BY_NUMBER),
              parent=_category_name("missing", _GLOSSARY),
          ),
      ],
      glossary=FakeGlossary(name=_GLOSSARY_BY_NUMBER),
  )
  ontology = load_ontology_from_string(yaml_text)

  assert ontology.relationships == []
  expected_orphans = {
      "category_customer": _GLOSSARY,
      "term_buyer": _category_name("customer", _GLOSSARY),
      "term_ghost": _category_name("missing", _GLOSSARY),
  }
  for name, parent in expected_orphans.items():
    annotations = _entity(ontology, name).annotations
    assert annotations["dataplex:orphan_parent"] == parent
    assert "skos:topConceptOf" not in annotations
  lines = summary.splitlines()
  assert (
      "Orphan parents (entity kept in the scheme without a broader edge; "
      "parent kept as dataplex:orphan_parent): 3" in lines
  )
  # ``missing`` is no category of this glossary, so pairing wouldn't help.
  assert (
      "Orphan parents naming this glossary under an unverified project ID "
      "or number (if it is the same project, import the glossary by that "
      "form to pair them): 2" in lines
  )


def test_orphan_parents_are_preserved_and_reported():
  unknown_category = _category_name("ghost")
  other_glossary_parent = _category_name("party", _OTHER_GLOSSARY)
  yaml_text, summary = _map(
      categories=[
          _category("party"),
          _category("loop", parent=_category_name("loop")),
      ],
      terms=[
          _term("a", parent=unknown_category),
          _term("b", parent=other_glossary_parent),
          _term("c", parent=""),
          _term("d", parent=_term_name("a")),
      ],
  )
  ontology = load_ontology_from_string(yaml_text)

  expected_orphans = {
      "term_a": unknown_category,
      "term_b": other_glossary_parent,
      "term_d": _term_name("a"),
      "category_loop": _category_name("loop"),
  }
  for name, parent in expected_orphans.items():
    annotations = _entity(ontology, name).annotations
    assert annotations["dataplex:orphan_parent"] == parent
    assert annotations["skos:inScheme"] == _GLOSSARY
    assert "skos:topConceptOf" not in annotations
  blank = _entity(ontology, "term_c").annotations
  assert "dataplex:orphan_parent" not in blank
  assert blank["skos:inScheme"] == _GLOSSARY
  assert ontology.relationships == []
  assert (
      "Orphan parents (entity kept in the scheme without a broader edge; "
      "parent kept as dataplex:orphan_parent): 5" in summary.splitlines()
  )


# Two different project IDs, or two different project numbers, are always
# two projects (an ID and a number match only through ``project_alias``).
_OTHER_PROJECT_PAIRS = pytest.mark.parametrize(
    "glossary_project, other_project",
    [("proj-a", "proj-b"), ("111111", "222222")],
    ids=["project_ids", "project_numbers"],
)


def _glossary_in(project: str) -> str:
  return f"projects/{project}/locations/{_LOCATION}/glossaries/{_GLOSSARY_ID}"


@_OTHER_PROJECT_PAIRS
def test_parents_in_another_project_are_orphans(
    glossary_project, other_project
):
  glossary = _glossary_in(glossary_project)
  other_glossary = _glossary_in(other_project)
  # Same location, glossary ID and category ID as this glossary's own
  # ``customer`` category; only the project differs.
  other_customer = _category_name("customer", other_glossary)
  yaml_text, summary = _map(
      categories=[
          FakeConcept(
              name=_category_name("customer", glossary), parent=glossary
          ),
          FakeConcept(
              name=_category_name("metrics", glossary), parent=other_customer
          ),
      ],
      terms=[
          FakeConcept(name=_term_name("t1", glossary), parent=other_glossary),
          FakeConcept(name=_term_name("t2", glossary), parent=other_customer),
      ],
      glossary=FakeGlossary(name=glossary),
  )
  ontology = load_ontology_from_string(yaml_text)

  customer = _entity(ontology, "category_customer").annotations
  assert customer["skos:topConceptOf"] == glossary
  expected_orphans = {
      "category_metrics": other_customer,
      "term_t1": other_glossary,
      "term_t2": other_customer,
  }
  for name, parent in expected_orphans.items():
    annotations = _entity(ontology, name).annotations
    assert annotations["dataplex:orphan_parent"] == parent
    assert annotations["skos:inScheme"] == glossary
    assert "skos:topConceptOf" not in annotations
  assert ontology.relationships == []
  assert (
      "Orphan parents (entity kept in the scheme without a broader edge; "
      "parent kept as dataplex:orphan_parent): 3" in summary.splitlines()
  )


@_OTHER_PROJECT_PAIRS
def test_records_from_another_project_are_rejected(
    glossary_project, other_project
):
  record = FakeConcept(
      name=_term_name("t1", _glossary_in(other_project)),
      parent=_glossary_in(other_project),
  )

  with pytest.raises(ValueError, match="does not belong to glossary"):
    _map(
        terms=[record],
        glossary=FakeGlossary(name=_glossary_in(glossary_project)),
    )


def _glossary_in_location(location: str) -> str:
  return f"projects/{_PROJECT}/locations/{location}/glossaries/{_GLOSSARY_ID}"


def test_parents_in_another_location_are_orphans():
  other_glossary = _glossary_in_location("europe-west1")
  # Same project, glossary ID and category ID as this glossary's own
  # ``customer`` category; only the location differs.
  other_customer = _category_name("customer", other_glossary)
  yaml_text, summary = _map(
      categories=[
          _category("customer"),
          _category("metrics", parent=other_customer),
      ],
      terms=[
          _term("t1", parent=other_glossary),
          _term("t2", parent=other_customer),
      ],
  )
  ontology = load_ontology_from_string(yaml_text)

  customer = _entity(ontology, "category_customer").annotations
  assert customer["skos:topConceptOf"] == _GLOSSARY
  expected_orphans = {
      "category_metrics": other_customer,
      "term_t1": other_glossary,
      "term_t2": other_customer,
  }
  for name, parent in expected_orphans.items():
    annotations = _entity(ontology, name).annotations
    assert annotations["dataplex:orphan_parent"] == parent
    assert annotations["skos:inScheme"] == _GLOSSARY
    assert "skos:topConceptOf" not in annotations
  assert ontology.relationships == []
  assert (
      "Orphan parents (entity kept in the scheme without a broader edge; "
      "parent kept as dataplex:orphan_parent): 3" in summary.splitlines()
  )


@pytest.mark.parametrize(
    "kind, collection", [("category", "categories"), ("term", "terms")]
)
def test_records_from_another_location_are_rejected(kind, collection):
  other_glossary = _glossary_in_location("europe-west1")
  record = FakeConcept(
      name=f"{other_glossary}/{collection}/x", parent=other_glossary
  )

  with pytest.raises(ValueError, match="does not belong to glossary"):
    _map(**{collection: [record]})


@pytest.mark.parametrize(
    "glossary_project, project_alias, expected",
    [
        ("demo-project", None, {"demo-project"}),
        ("123456789012", None, {"123456789012"}),
        ("demo-project", "demo-project", {"demo-project"}),
        ("demo-project", "123456789012", {"demo-project", "123456789012"}),
        ("123456789012", "demo-project", {"demo-project", "123456789012"}),
        (
            "example.com:demo",
            "123456789012",
            {"example.com:demo", "123456789012"},
        ),
    ],
)
def test_projects_match_exactly_unless_a_verified_alias_is_given(
    glossary_project, project_alias, expected
):
  glossary = importer._parse_glossary_name(_glossary_in(glossary_project))

  assert importer._allowed_projects(glossary, project_alias) == expected


@pytest.mark.parametrize(
    "glossary_name, project_alias",
    [
        (_GLOSSARY, "project-b"),  # Two different project IDs.
        (_GLOSSARY_BY_NUMBER, "999999999999"),  # Two different numbers.
        (_GLOSSARY, ""),
        (_GLOSSARY, "bad!project"),
        (_GLOSSARY, " 123456789012"),
        (_GLOSSARY, 123456789012),
    ],
)
def test_invalid_project_alias_is_rejected(glossary_name, project_alias):
  with pytest.raises(ValueError, match="project_alias"):
    _map(
        terms=[FakeConcept(name=_term_name("t1", glossary_name))],
        glossary=FakeGlossary(name=glossary_name),
        project_alias=project_alias,
    )


@pytest.mark.parametrize("third_project", ["project-b", "999999999999"])
def test_project_alias_still_rejects_records_from_a_third_project(
    third_project,
):
  record = FakeConcept(name=_term_name("t1", _glossary_in(third_project)))

  with pytest.raises(ValueError, match="does not belong to glossary") as info:
    _map(
        terms=[record],
        glossary=FakeGlossary(name=_GLOSSARY_BY_NUMBER),
        project_alias=_PROJECT,
    )
  # Both forms of the glossary's project are known, so no pairing hint.
  assert "instead" not in str(info.value)


@pytest.mark.parametrize("third_project", ["project-b", "999999999999"])
def test_project_alias_still_orphans_parents_in_a_third_project(
    third_project,
):
  other_glossary = _glossary_in(third_project)
  other_customer = _category_name("customer", other_glossary)
  yaml_text, summary = _map(
      categories=[
          FakeConcept(
              name=_category_name("customer", _GLOSSARY_BY_NUMBER),
              parent=_GLOSSARY,
          )
      ],
      terms=[
          FakeConcept(
              name=_term_name("t1", _GLOSSARY_BY_NUMBER), parent=other_glossary
          ),
          FakeConcept(
              name=_term_name("t2", _GLOSSARY_BY_NUMBER), parent=other_customer
          ),
      ],
      glossary=FakeGlossary(name=_GLOSSARY_BY_NUMBER),
      project_alias=_PROJECT,
  )
  ontology = load_ontology_from_string(yaml_text)

  customer = _entity(ontology, "category_customer").annotations
  assert customer["skos:topConceptOf"] == _GLOSSARY_BY_NUMBER
  assert ontology.relationships == []
  for name, parent in {
      "term_t1": other_glossary,
      "term_t2": other_customer,
  }.items():
    assert _entity(ontology, name).annotations["dataplex:orphan_parent"] == (
        parent
    )
  lines = summary.splitlines()
  assert (
      "Orphan parents (entity kept in the scheme without a broader edge; "
      "parent kept as dataplex:orphan_parent): 2" in lines
  )
  assert not any("unverified project" in line for line in lines)


# A glossary named by project ID must not absorb records that name an
# unrelated project number, whatever the ID is.
@pytest.mark.parametrize("glossary_project", ["project-a", "project-b"])
def test_record_in_an_unrelated_project_number_is_rejected(glossary_project):
  foreign_glossary = _glossary_in(_PROJECT_NUMBER)
  record = FakeConcept(
      name=_term_name("foreign", foreign_glossary), parent=foreign_glossary
  )

  with pytest.raises(ValueError, match="does not belong to glossary"):
    _map(
        terms=[record],
        glossary=FakeGlossary(name=_glossary_in(glossary_project)),
    )


@pytest.mark.parametrize("glossary_project", ["project-a", "project-b"])
def test_parent_in_an_unrelated_project_number_stays_an_orphan(
    glossary_project,
):
  glossary = _glossary_in(glossary_project)
  foreign_customer = _category_name("customer", _glossary_in(_PROJECT_NUMBER))
  yaml_text, summary = _map(
      categories=[
          FakeConcept(
              name=_category_name("customer", glossary), parent=glossary
          )
      ],
      terms=[
          FakeConcept(
              name=_term_name("churn", glossary), parent=foreign_customer
          )
      ],
      glossary=FakeGlossary(name=glossary),
  )
  ontology = load_ontology_from_string(yaml_text)

  assert ontology.relationships == []
  annotations = _entity(ontology, "term_churn").annotations
  assert annotations["dataplex:orphan_parent"] == foreign_customer
  assert any(
      line.startswith("Orphan parents naming this glossary under an unverified")
      for line in summary.splitlines()
  )


def test_term_under_a_category_with_the_same_id():
  ontology = load_ontology_from_string(
      _map(
          categories=[_category("customer")],
          terms=[_term("customer", parent=_category_name("customer"))],
      )[0]
  )

  assert _relationships(ontology) == [
      ("skos_broader", "term_customer", "category_customer")
  ]


# --------------------------------------------------------------------- #
# Entity naming                                                          #
# --------------------------------------------------------------------- #


def test_names_are_kind_prefixed_and_sanitized():
  yaml_text, summary = _map(
      categories=[_category("kpis.v2")],
      terms=[
          _term("2026-q1"),
          _term("caf\u00e9"),
          _term("plain_id"),
          _term("skos_broader"),
      ],
  )
  ontology = load_ontology_from_string(yaml_text)

  assert _notations(ontology) == {
      "category_kpis_v2": "kpis.v2",
      "term_2026_q1": "2026-q1",
      "term_caf_": "caf\u00e9",
      "term_plain_id": "plain_id",
      "term_skos_broader": "skos_broader",
  }
  assert (
      "Resource IDs with characters outside [A-Za-z0-9_] replaced by '_' "
      "(raw IDs kept in skos:notation): 3" in summary.splitlines()
  )
  assert "hash suffix" not in summary


def test_category_and_term_normalizing_alike_never_collide():
  yaml_text, summary = _map(
      categories=[_category("net-revenue", display_name="Net Revenue")],
      terms=[
          _term(
              "net_revenue",
              parent=_category_name("net-revenue"),
              display_name="Net revenue",
          )
      ],
  )
  ontology = load_ontology_from_string(yaml_text)

  assert _notations(ontology) == {
      "category_net_revenue": "net-revenue",
      "term_net_revenue": "net_revenue",
  }
  assert _relationships(ontology) == [
      ("skos_broader", "term_net_revenue", "category_net_revenue")
  ]
  assert "hash suffix" not in summary


def test_same_kind_collisions_get_order_independent_hash_suffixes():
  records = [_term("net-revenue"), _term("net_revenue"), _term("net.revenue")]
  yaml_text, summary = _map(terms=records)
  ontology = load_ontology_from_string(yaml_text)

  assert _notations(ontology) == {
      f"term_net_revenue_{_hash8('net-revenue')}": "net-revenue",
      f"term_net_revenue_{_hash8('net_revenue')}": "net_revenue",
      f"term_net_revenue_{_hash8('net.revenue')}": "net.revenue",
  }
  assert (
      "Entity names given a hash suffix after a same-kind name collision "
      "(raw IDs kept in skos:notation): 3" in summary.splitlines()
  )
  for order in (records[::-1], [records[1], records[2], records[0]]):
    assert _map(terms=order)[0] == yaml_text


def test_hash_suffixes_never_steal_a_natural_name():
  natural = f"a_b_{_hash8('a-b')}"
  ontology = load_ontology_from_string(
      _map(terms=[_term("a-b"), _term("a.b"), _term(natural)])[0]
  )

  digest_ab = hashlib.sha256(b"a-b").hexdigest()
  digest_adb = hashlib.sha256(b"a.b").hexdigest()
  assert _notations(ontology) == {
      f"term_{natural}": natural,
      f"term_a_b_{digest_ab[:9]}": "a-b",
      f"term_a_b_{digest_adb[:9]}": "a.b",
  }


def test_hash_suffix_falls_back_to_a_counter_when_every_length_is_taken():
  """Natural IDs can hold every suffix length from 8 to 64 hex digits; the
  colliding pair then gets the full digest plus ``_2``, in any order."""
  digest_ab = hashlib.sha256(b"a-b").hexdigest()
  digest_a_b = hashlib.sha256(b"a_b").hexdigest()
  squatters = [_term(f"a_b_{digest_ab[:n]}") for n in range(8, 65)]
  assert len(squatters) == 57

  outputs = set()
  for seed in range(4):
    terms = squatters + [_term("a-b"), _term("a_b")]
    random.Random(seed).shuffle(terms)
    outputs.add(_map(terms=terms)[0])

  assert len(outputs) == 1
  notations = _notations(load_ontology_from_string(outputs.pop()))
  names = {raw_id: name for name, raw_id in notations.items()}
  assert names["a-b"] == f"term_a_b_{digest_ab}_2"
  assert names["a_b"] == f"term_a_b_{digest_a_b}_2"
  for n in range(8, 65):
    assert names[f"a_b_{digest_ab[:n]}"] == f"term_a_b_{digest_ab[:n]}"


def test_counter_skips_names_that_are_already_taken():
  digest_ab = hashlib.sha256(b"a-b").hexdigest()
  squatters = [_term(f"a_b_{digest_ab[:n]}") for n in range(8, 65)]
  squatters.append(_term(f"a_b_{digest_ab}_2"))

  notations = _notations(
      load_ontology_from_string(
          _map(terms=squatters + [_term("a-b"), _term("a_b")])[0]
      )
  )

  assert notations[f"term_a_b_{digest_ab}_3"] == "a-b"
  assert notations[f"term_a_b_{digest_ab}_2"] == f"a_b_{digest_ab}_2"


def test_custom_ontology_name_is_stripped_and_sanitized():
  terms = [_term("customer")]
  yaml_text, summary = _map(terms=terms, ontology_name="  retail-terms v2 ")
  assert load_ontology_from_string(yaml_text).ontology == "retail_terms_v2"
  assert (
      "Ontology name sanitized: 'retail-terms v2' -> 'retail_terms_v2'"
      in summary.splitlines()
  )

  yaml_text, summary = _map(terms=terms, ontology_name="finance")
  assert load_ontology_from_string(yaml_text).ontology == "finance"
  assert "Ontology name sanitized" not in summary

  yaml_text, _ = _map(terms=terms, ontology_name="2026 glossary")
  assert load_ontology_from_string(yaml_text).ontology == "_2026_glossary"


def test_glossary_id_with_a_leading_digit_gets_an_underscore_prefix():
  glossary_name = f"projects/{_PROJECT}/locations/{_LOCATION}/glossaries/2026"
  ontology = load_ontology_from_string(
      _map(
          terms=[FakeConcept(name=f"{glossary_name}/terms/a", parent="")],
          glossary=FakeGlossary(name=glossary_name),
      )[0]
  )

  assert ontology.ontology == "_2026"


def test_yaml_keyword_ontology_name_is_quoted():
  yaml_text, _ = _map(terms=[_term("customer")], ontology_name="yes")

  assert yaml_text.startswith('ontology: "yes"\n')
  assert load_ontology_from_string(yaml_text).ontology == "yes"


@pytest.mark.parametrize("bad_name", ["", "   ", "---", "!!!"])
def test_blank_or_unsanitizable_ontology_name_is_rejected(bad_name):
  with pytest.raises(ValueError, match="ontology_name"):
    _map(terms=[_term("customer")], ontology_name=bad_name)
  with pytest.raises(ValueError, match="ontology_name"):
    validate_import_arguments(_GLOSSARY, ontology_name=bad_name)


# --------------------------------------------------------------------- #
# Records: repeats, conflicts, malformed input                           #
# --------------------------------------------------------------------- #


def test_identical_repeated_records_are_deduplicated():
  baseline_yaml, _ = _map_retail()
  categories = _retail_categories()
  terms = _retail_terms()
  yaml_text, summary = map_dataplex_glossary(
      _retail_glossary(),
      categories + [dataclasses.replace(categories[0])],
      terms + [dataclasses.replace(t) for t in terms],
  )

  assert yaml_text == baseline_yaml
  assert (
      "Identical repeated category/term records deduplicated: 4"
      in summary.splitlines()
  )


def test_whitespace_only_differences_are_not_conflicts():
  yaml_text, _ = _map(
      terms=[
          _term("customer", display_name="Customer"),
          _term("customer", display_name=" Customer \n"),
      ]
  )

  ontology = load_ontology_from_string(yaml_text)
  assert [e.name for e in ontology.entities] == ["term_customer"]


@pytest.mark.parametrize(
    "conflict",
    [
        {"display_name": "Client"},
        {"description": "Someone else."},
        {"parent": _category_name("other")},
        {"name": _term_name("customer", _GLOSSARY_BY_NUMBER)},
    ],
)
def test_conflicting_records_with_the_same_id_are_rejected(conflict):
  first = _term("customer", display_name="Customer", description="A buyer.")
  second = dataclasses.replace(first, **conflict)

  with pytest.raises(ValueError, match="Conflicting records for glossary term"):
    # The alias keeps the number-form name in scope, so it is a conflict.
    _map(terms=[first, second], project_alias=_PROJECT_NUMBER)


def test_same_id_in_different_kinds_is_not_a_conflict():
  ontology = load_ontology_from_string(
      _map(
          categories=[_category("customer", display_name="Customers")],
          terms=[_term("customer", display_name="Customer")],
      )[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "term_customer",
  ]


@pytest.mark.parametrize(
    "kind, record",
    [
        ("category", FakeConcept(name="categories/broken")),
        ("category", FakeConcept(name=_term_name("not-a-category"))),
        ("term", FakeConcept(name="")),
        ("term", FakeConcept(name=f"{_GLOSSARY}/terms/a/b")),
    ],
)
def test_unparseable_records_are_rejected(kind, record):
  categories = [record] if kind == "category" else []
  terms = [record] if kind == "term" else [_term("ok")]

  with pytest.raises(ValueError, match="unparseable resource name"):
    _map(categories=categories, terms=terms)


def test_records_from_another_glossary_are_rejected():
  with pytest.raises(ValueError, match="does not belong to glossary"):
    _map(terms=[FakeConcept(name=_term_name("client", _OTHER_GLOSSARY))])


def test_empty_glossary_is_a_validation_error():
  with pytest.raises(ValueError, match="no categories or terms"):
    _map()


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "retail-glossary",
        "projects/demo-project",
        "projects/demo-project/locations/us-central1/glossaries/",
        "projects//locations/us-central1/glossaries/retail",
        f"{_GLOSSARY}/terms/customer",
        f"{_GLOSSARY}\n",
        f" {_GLOSSARY}",
        "projects/demo project/locations/us-central1/glossaries/retail",
        "locations/us-central1/glossaries/retail",
        # Project and location segments are checked before any API call.
        "projects/demo!/locations/us-central1/glossaries/retail",
        "projects/demo@corp/locations/us-central1/glossaries/retail",
        "projects/-demo/locations/us-central1/glossaries/retail",
        "projects/demo-project/locations/us-central1!/glossaries/retail",
        "projects/demo-project/locations/us@central1/glossaries/retail",
        "projects/demo-project/locations/US-CENTRAL1/glossaries/retail",
        "projects/demo-project/locations/1us/glossaries/retail",
        # A project ID is lowercase, starts with a letter and doesn't end
        # with a hyphen; a domain prefix needs a dotted domain.
        "projects/123abc/locations/us-central1/glossaries/retail",
        "projects/UPPER-project/locations/us-central1/glossaries/retail",
        "projects/Demo-Project/locations/us-central1/glossaries/retail",
        "projects/demo-project-/locations/us-central1/glossaries/retail",
        "projects/a::b/locations/us-central1/glossaries/retail",
        "projects/example:demo/locations/us-central1/glossaries/retail",
        "projects/example.com:/locations/us-central1/glossaries/retail",
        "projects/example.com:Demo/locations/us-central1/glossaries/retail",
        "projects/demo-project/locations/us-central1-/glossaries/retail",
    ],
)
def test_invalid_glossary_resource_name_is_rejected(bad_name):
  with pytest.raises(ValueError, match="Invalid glossary resource name"):
    validate_import_arguments(bad_name)

  client = FakeGlossaryClient(terms=[_term("customer")])
  with pytest.raises(ValueError, match="Invalid glossary resource name"):
    import_dataplex_glossary(bad_name, glossary_client=client)
  assert client.calls == []


def test_glossary_record_with_an_invalid_name_is_rejected():
  with pytest.raises(ValueError, match="Invalid glossary resource name"):
    _map(terms=[_term("customer")], glossary=FakeGlossary(name="glossary"))


def test_validate_import_arguments_accepts_valid_input():
  validate_import_arguments(_GLOSSARY)
  validate_import_arguments(_GLOSSARY_BY_NUMBER, ontology_name="retail")


@pytest.mark.parametrize(
    "glossary_name",
    [
        "projects/example.com:my-proj/locations/us/glossaries/retail",
        "projects/example.co.uk:my-proj/locations/us/glossaries/retail",
        "projects/123456789012/locations/us-central1/glossaries/retail",
        "projects/demo-project/locations/global/glossaries/retail_2026",
        "projects/p/locations/us/glossaries/retail",
        "projects/proj-a/locations/us-central1/glossaries/retail",
        "projects/demo-project/locations/europe-west1/glossaries/\u8ca9\u58f2",
    ],
)
def test_domain_scoped_projects_and_standard_locations_are_accepted(
    glossary_name,
):
  validate_import_arguments(glossary_name)
  ontology = load_ontology_from_string(
      _map(
          terms=[FakeConcept(name=_term_name("t1", glossary_name))],
          glossary=FakeGlossary(name=glossary_name),
      )[0]
  )

  assert ontology.annotations["dataplex:glossary"] == glossary_name


# --------------------------------------------------------------------- #
# YAML emission                                                          #
# --------------------------------------------------------------------- #

_TRICKY_STRINGS = [
    "line one\nline two",
    "windows\r\nline",
    "tab\tseparated",
    'double " quote and back\\slash',
    "single ' quote",
    "colon: value # not a comment",
    "true",
    "Yes",
    "null",
    "~",
    "123",
    "1e3",
    "0x1F",
    ".inf",
    "- dash first",
    "? question first",
    "@at first",
    "`backtick first",
    "!tag first",
    "&anchor first",
    "*alias first",
    "%percent first",
    "{flow: map}",
    "[flow, seq]",
    "internal  double  spaces",
    "unicode \uace0\uac1d \uc0dd\uc560 \uac00\uce58 \u2014 R\u00e9gion \u2713 \U0001f680",
    "line\u2028separator",
    "paragraph\u2029separator",
    "next\u0085line",
    "delete\x7fchar",
    "bell\x07char",
    "nul\x00char",
    "bom\ufeffinside",
]


@pytest.mark.parametrize("value", _TRICKY_STRINGS)
def test_tricky_strings_round_trip_exactly(value):
  ontology = load_ontology_from_string(
      _map(
          terms=[_term("customer", display_name=value, description=value)],
          glossary=FakeGlossary(description=value, uid=value),
      )[0]
  )

  assert ontology.description == value
  assert ontology.annotations["dataplex:uid"] == value
  customer = _entity(ontology, "term_customer")
  assert customer.description == value
  assert customer.annotations["skos:prefLabel"] == value


def test_simple_strings_stay_plain_and_special_strings_are_quoted():
  assert importer._yaml_scalar("Customer Lifetime Value") == (
      "Customer Lifetime Value"
  )
  assert importer._yaml_scalar(_GLOSSARY) == _GLOSSARY
  assert importer._yaml_scalar("true") == '"true"'
  assert importer._yaml_scalar("nan") == '"nan"'
  assert importer._yaml_scalar("2026-q1") == '"2026-q1"'
  assert importer._yaml_scalar("a: b") == '"a: b"'
  assert importer._yaml_scalar("line\nbreak") == '"line\\nbreak"'
  assert importer._yaml_scalar("x\u2028y") == '"x\\u2028y"'
  assert importer._yaml_scalar("R\u00e9gion") == '"R\u00e9gion"'


# --------------------------------------------------------------------- #
# import_dataplex_glossary: API orchestration                            #
# --------------------------------------------------------------------- #


def _retail_client(**kwargs) -> FakeGlossaryClient:
  return FakeGlossaryClient(
      glossary=_retail_glossary(),
      categories=_retail_categories(),
      terms=_retail_terms(),
      **kwargs,
  )


def test_import_fetches_then_delegates_to_the_pure_mapping():
  client = _retail_client()

  assert import_dataplex_glossary(_GLOSSARY, glossary_client=client) == (
      _RETAIL_EXPECTED_YAML,
      _RETAIL_EXPECTED_SUMMARY,
  )
  assert client.calls == [
      ("get_glossary", {"name": _GLOSSARY}),
      ("list_glossary_categories", {"parent": _GLOSSARY}),
      ("list_glossary_terms", {"parent": _GLOSSARY}),
  ]


def test_canonical_glossary_name_drives_lists_and_scheme():
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=_GLOSSARY_BY_NUMBER),
      terms=[
          FakeConcept(
              name=_term_name("visit", _GLOSSARY_BY_NUMBER), parent=_GLOSSARY
          )
      ],
  )
  yaml_text, summary = import_dataplex_glossary(
      _GLOSSARY, glossary_client=client
  )
  ontology = load_ontology_from_string(yaml_text)

  assert client.calls[1:] == [
      ("list_glossary_categories", {"parent": _GLOSSARY_BY_NUMBER}),
      ("list_glossary_terms", {"parent": _GLOSSARY_BY_NUMBER}),
  ]
  assert ontology.annotations["dataplex:glossary"] == _GLOSSARY_BY_NUMBER
  assert _entity(ontology, "term_visit").annotations["skos:topConceptOf"] == (
      _GLOSSARY_BY_NUMBER
  )
  assert summary.startswith(
      f"Imported Dataplex glossary: {_GLOSSARY_BY_NUMBER}"
  )


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"name": None},
        {"name": ""},
        {"name": "   "},
        {"name": 123},
        FakeGlossary(name=""),
    ],
    ids=[
        "none",
        "empty_mapping",
        "null_name",
        "empty_name",
        "blank_name",
        "non_string_name",
        "record_with_empty_name",
    ],
)
def test_nameless_get_glossary_response_is_rejected_before_listing(response):
  client = FakeGlossaryClient(terms=[_term("customer")])
  client.glossary = response

  with pytest.raises(ValueError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      f"GetGlossary for {_GLOSSARY!r} returned no glossary resource name; "
      "nothing was listed."
  )
  assert [method for method, _ in client.calls] == ["get_glossary"]


def test_import_pairs_the_requested_id_with_the_returned_number():
  """A request by project ID answered by project number verifies the
  pair: either form is in scope, and nothing else is."""
  requested = _glossary_in("project-a")
  returned = _glossary_in("123456789012")
  stray_parent = _category_name("customer", _glossary_in("project-b"))
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=returned),
      categories=[
          FakeConcept(
              name=_category_name("customer", returned), parent=requested
          )
      ],
      terms=[
          FakeConcept(
              name=_term_name("churn", requested),
              parent=_category_name("customer", requested),
          ),
          FakeConcept(name=_term_name("visit", returned), parent=returned),
          FakeConcept(name=_term_name("stray", returned), parent=stray_parent),
      ],
  )

  yaml_text, summary = import_dataplex_glossary(
      requested, glossary_client=client
  )
  ontology = load_ontology_from_string(yaml_text)

  assert client.calls[1:] == [
      ("list_glossary_categories", {"parent": returned}),
      ("list_glossary_terms", {"parent": returned}),
  ]
  for name in ("category_customer", "term_visit"):
    assert _entity(ontology, name).annotations["skos:topConceptOf"] == returned
  assert _relationships(ontology) == [
      ("skos_broader", "term_churn", "category_customer")
  ]
  stray = _entity(ontology, "term_stray").annotations
  assert stray["dataplex:orphan_parent"] == stray_parent
  assert "unverified project" not in summary


@pytest.mark.parametrize("foreign_project", ["project-b", "999999999999"])
def test_import_rejects_records_from_a_third_project(foreign_project):
  returned = _glossary_in("123456789012")
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=returned),
      categories=[FakeConcept(name=_category_name("customer", returned))],
      terms=[
          FakeConcept(
              name=_term_name("foreign", _glossary_in(foreign_project)),
              parent=returned,
          )
      ],
  )

  with pytest.raises(ValueError, match="does not belong to glossary"):
    import_dataplex_glossary(_glossary_in("project-a"), glossary_client=client)


@pytest.mark.parametrize(
    "requested, returned",
    [
        (
            _glossary_in("project-a"),
            "projects/project-a/locations/europe-west1/glossaries/"
            f"{_GLOSSARY_ID}",
        ),
        (
            _glossary_in("project-a"),
            "projects/project-a/locations/us-central1/glossaries/finance",
        ),
        (_glossary_in("project-a"), _glossary_in("project-b")),
        (_glossary_in("111111111111"), _glossary_in("222222222222")),
        (_glossary_in("project-a"), "glossaries/retail-glossary"),
    ],
    ids=["location", "glossary_id", "project_ids", "project_numbers", "bad"],
)
def test_mismatched_get_glossary_response_is_rejected_before_listing(
    requested, returned
):
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=returned), terms=[_term("customer")]
  )

  with pytest.raises(ValueError, match="GetGlossary for") as info:
    import_dataplex_glossary(requested, glossary_client=client)
  assert "nothing was listed" in str(info.value)
  assert [method for method, _ in client.calls] == ["get_glossary"]


def _shuffled_repeated_pages(records, rng, page_size=2):
  """Shuffle records into pages, then replay a few pages the way a flaky
  pager might."""
  shuffled = list(records)
  rng.shuffle(shuffled)
  pages = [
      shuffled[i : i + page_size] for i in range(0, len(shuffled), page_size)
  ]
  for _ in range(2):
    replay = [dataclasses.replace(r) for r in rng.choice(pages)]
    pages.insert(rng.randrange(len(pages) + 1), replay)
  return pages


def test_shuffled_and_repeated_pages_give_byte_identical_output():
  outputs = set()
  fingerprints = set()
  concept_sql = set()
  for seed in range(10):
    rng = random.Random(seed)
    client = FakeGlossaryClient(
        glossary=_retail_glossary(),
        category_pages=_shuffled_repeated_pages(_retail_categories(), rng),
        term_pages=_shuffled_repeated_pages(_retail_terms(), rng),
    )
    yaml_text, _ = import_dataplex_glossary(_GLOSSARY, glossary_client=client)
    ontology = load_ontology_from_string(yaml_text)
    binding = _binding_for(ontology)
    outputs.add(yaml_text)
    fingerprints.add(
        compile_fingerprint(
            fingerprint_model(ontology),
            fingerprint_model(binding),
            _COMPILER_VERSION,
        )
    )
    concept_sql.add(
        compile_concept_index(
            ontology,
            binding,
            output_table=_CONCEPT_INDEX_TABLE,
            compiler_version=_COMPILER_VERSION,
        )
    )

  assert outputs == {_RETAIL_EXPECTED_YAML}
  assert len(fingerprints) == 1
  assert len(concept_sql) == 1


def test_permission_denied_is_wrapped_with_a_read_only_iam_hint():
  denied = PermissionDenied("403 Permission 'dataplex.glossaries.get' denied")
  client = FakeGlossaryClient(errors={"get_glossary": denied})

  with pytest.raises(DataplexImportError) as excinfo:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  message = str(excinfo.value)
  assert message.startswith("Dataplex GetGlossary failed: PermissionDenied:")
  assert "roles/dataplex.catalogViewer" in message
  assert excinfo.value.__cause__ is denied


def test_unauthenticated_is_wrapped_with_a_credentials_hint():
  client = FakeGlossaryClient(
      terms=[_term("customer")],
      errors={"list_glossary_terms": Unauthenticated("401 no credentials")},
  )

  with pytest.raises(DataplexImportError, match="ListGlossaryTerms") as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert "gcloud auth application-default login" in str(info.value)


def test_errors_raised_while_paging_are_wrapped():
  def broken_pages():
    yield _category("first")
    raise ConnectionError("stream reset")

  client = FakeGlossaryClient(terms=[_term("customer")])
  client.list_glossary_categories = lambda request=None, **kw: broken_pages()

  with pytest.raises(
      DataplexImportError,
      match="ListGlossaryCategories failed: ConnectionError: stream reset",
  ):
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)


@pytest.mark.parametrize("bad_page", [0, 1])
def test_unreachable_locations_on_any_page_fail_the_import(bad_page):
  pages = [
      FakePage(categories=[_category("customer")]),
      FakePage(categories=[_category("party")]),
  ]
  pages[bad_page].unreachable_locations = ["us-east1", "", "eu", "us-east1"]
  client = FakeGlossaryClient(category_pages=pages, terms=[_term("churn")])

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value).startswith(
      "Dataplex ListGlossaryCategories could not reach location(s) "
      "'', eu, us-east1, so its result is incomplete; refusing to emit a "
      "partial ontology."
  )
  # The import stopped at the incomplete list.
  assert [method for method, _ in client.calls] == [
      "get_glossary",
      "list_glossary_categories",
  ]


def test_unreachable_locations_in_term_pages_fail_the_import():
  client = FakeGlossaryClient(
      categories=[_category("customer")],
      term_pages=[
          FakePage(terms=[_term("churn")]),
          FakePage(terms=[_term("visit")], unreachable_locations=["asia1"]),
      ],
  )

  with pytest.raises(
      DataplexImportError,
      match=r"^Dataplex ListGlossaryTerms could not reach location\(s\) asia1",
  ):
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)


def test_pages_without_unreachable_locations_are_all_read():
  client = FakeGlossaryClient(
      category_pages=[
          FakePage(categories=[_category("customer")]),
          FakePage(),
          types.SimpleNamespace(categories=()),
          FakePage(categories=[_category("party")], unreachable_locations=[]),
      ],
      term_pages=[
          FakePage(terms=[_term("churn", parent=_category_name("customer"))]),
          FakePage(terms=[_term("visit")]),
      ],
  )

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "category_party",
      "term_churn",
      "term_visit",
  ]
  assert _relationships(ontology) == [
      ("skos_broader", "term_churn", "category_customer")
  ]


@pytest.mark.parametrize(
    "marker, shown", [([" "], "' '"), ([""], "''")], ids=["blank", "empty"]
)
def test_blank_unreachable_location_markers_still_fail_the_import(
    marker, shown
):
  client = FakeGlossaryClient(
      category_pages=[
          FakePage(
              categories=[_category("customer")], unreachable_locations=marker
          )
      ],
      terms=[_term("churn")],
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value).startswith(
      f"Dataplex ListGlossaryCategories could not reach location(s) {shown}, "
      "so its result is incomplete"
  )


class _ItemIterablePager:
  """An iterable-of-items list result that also keeps ``pages``, as plain
  lists of items rather than ``List...Response`` messages."""

  def __init__(self, items, pages):
    self._items = items
    self.pages = pages

  def __iter__(self):
    return iter(self._items)


@pytest.mark.parametrize(
    "pages",
    [[[_category("customer")], [_category("party")]], [], None],
    ids=["plain_list_pages", "no_pages", "non_iterable_pages"],
)
def test_item_iterable_results_with_plain_pages_are_read_item_by_item(pages):
  categories = [_category("customer"), _category("party")]
  client = FakeGlossaryClient(
      terms=[_term("churn", parent=_category_name("customer"))]
  )
  client.list_glossary_categories = lambda request=None, **kw: (
      _ItemIterablePager(categories, pages)
  )

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "category_party",
      "term_churn",
  ]
  assert _relationships(ontology) == [
      ("skos_broader", "term_churn", "category_customer")
  ]


class _SharedPagesPager:
  """An item-iterable list result whose ``pages`` is the very iterator its
  own item iteration draws from."""

  def __init__(self, pages):
    self.pages = iter(pages)

  def __iter__(self):
    for page in self.pages:
      yield from page


class _OnePassPagesWrapperPager:
  """An item-iterable list result whose ``pages`` returns a new iterator on
  each ``iter()`` call but draws every one from a single stored stream, so
  it can be walked only once (#617)."""

  class _Pages:

    def __init__(self, pages):
      self._stream = iter(pages)

    def __iter__(self):
      yield from self._stream

  def __init__(self, pages):
    self.pages = self._Pages(pages)

  def __iter__(self):
    return itertools.chain.from_iterable(self.pages)


class _ReusablePagesPager:
  """An item-iterable list result whose ``pages`` is a plain list of pages,
  so both can be read again."""

  def __init__(self, pages):
    self.pages = list(pages)

  def __iter__(self):
    return itertools.chain.from_iterable(self.pages)


class _SingleUsePager:
  """An item-iterable list result that can be started only once, as
  ``google.api_core`` page iterators are: reading ``pages`` and iterating
  the result both start it."""

  def __init__(self, pages):
    self._pages = pages
    self._started = False

  def _start(self):
    if self._started:
      raise ValueError("Iterator has already started")
    self._started = True

  @property
  def pages(self):
    self._start()
    return iter(self._pages)

  def __iter__(self):
    self._start()
    return (item for page in self._pages for item in page)


@pytest.mark.parametrize(
    "pager_class",
    [
        _SharedPagesPager,
        _OnePassPagesWrapperPager,
        _ReusablePagesPager,
        _SingleUsePager,
    ],
    ids=[
        "shared_pages_iterator",
        "one_pass_pages_wrapper",
        "reusable_pages",
        "single_use_iterator",
    ],
)
@pytest.mark.parametrize(
    "pages, expected",
    [
        (
            [[_category("customer"), _category("party")]],
            ["category_customer", "category_party"],
        ),
        (
            [[_category("customer")], [_category("party")]],
            ["category_customer", "category_party"],
        ),
        (
            [[_category("customer")], [], [_category("party")]],
            ["category_customer", "category_party"],
        ),
        ([[]], []),
        ([], []),
    ],
    ids=[
        "one_page",
        "two_pages",
        "empty_page_between",
        "empty_page",
        "no_pages",
    ],
)
def test_item_pages_are_read_once_without_losing_items(
    pager_class, pages, expected
):
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: pager_class(
      pages
  )

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == expected + ["term_churn"]


@pytest.mark.parametrize(
    "items_field, operation, token",
    [
        ("categories", "ListGlossaryCategories", "unfollowed"),
        ("terms", "ListGlossaryTerms", "   "),
    ],
    ids=["categories", "terms_whitespace"],
)
def test_glossary_list_pager_rejects_a_set_final_token(
    items_field, operation, token
):
  client = FakeGlossaryClient(
      categories=[_category("customer")], terms=[_term("churn")]
  )
  page = types.SimpleNamespace(next_page_token=token, **{items_field: []})
  pager = FakePager([page], items_field)
  setattr(client, f"list_glossary_{items_field}", lambda **kw: pager)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      f"Dataplex {operation} pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )


@pytest.mark.parametrize(
    "raw_page",
    [
        types.SimpleNamespace(next_page_token="more"),
        {"nextPageToken": "more"},
        {"next_page_token": "more"},
        {"nextPageToken": "", "next_page_token": "more"},
    ],
    ids=["object", "mapping_camel", "mapping_snake", "mapping_empty_camel"],
)
def test_glossary_list_pager_rejects_a_set_raw_page_token(raw_page):
  page = types.SimpleNamespace(
      categories=[_category("customer")], raw_page=raw_page
  )
  pager = FakePager([page], "categories")
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      "Dataplex ListGlossaryCategories pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )


def test_glossary_list_pager_rejects_a_token_on_the_pager():
  page = FakePage(categories=[_category("customer")])
  pager = FakePager([page], "categories")
  pager.next_page_token = "p2"
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      "Dataplex ListGlossaryCategories pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )


def test_glossary_list_pager_rejects_an_empty_single_use_pager_token():
  class Pager:
    categories = ()
    next_page_token = "p2"

    def __init__(self):
      self.pages = iter(())

    def __iter__(self):
      return iter(())

  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: Pager()

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      "Dataplex ListGlossaryCategories pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )


@pytest.mark.parametrize("token", ["", "p2"], ids=["no_token", "token"])
def test_glossary_list_pager_with_empty_restartable_pages(token):
  pager = _ItemIterablePager([_category("customer")], [])
  pager.next_page_token = token
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  if token:
    with pytest.raises(DataplexImportError) as info:
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)
    assert str(info.value) == (
        "Dataplex ListGlossaryCategories pager ended with a non-empty next "
        "page token; refusing to emit a partial ontology."
    )
  else:
    ontology = load_ontology_from_string(
        import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
    )
    assert [e.name for e in ontology.entities] == [
        "category_customer",
        "term_churn",
    ]


def test_glossary_list_pager_rejects_a_delegated_final_token():
  class Page:

    def __init__(self, response):
      self.response = response

    def __getattr__(self, name):
      return getattr(self.response, name)

  page = Page(
      types.SimpleNamespace(
          categories=[_category("customer")], next_page_token="p2"
      )
  )
  pager = FakePager([page], "categories")
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      "Dataplex ListGlossaryCategories pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )


def test_glossary_list_pager_accepts_an_unset_raw_page_slot():
  class Page:
    __slots__ = ("categories", "raw_page")

  page = Page()
  page.categories = [_category("customer")]
  pager = FakePager([page], "categories")
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "term_churn",
  ]


@pytest.mark.parametrize(
    "final_fields",
    [
        {"next_page_token": ""},
        {"next_page_token": None},
        {},
        {"next_page_token": 7},
        {"raw_page": {"nextPageToken": "", "next_page_token": None}},
        {"raw_page": types.SimpleNamespace(next_page_token="")},
    ],
    ids=[
        "empty",
        "none",
        "missing",
        "non_string_ignored",
        "raw_mapping_unset",
        "raw_object_empty",
    ],
)
def test_glossary_list_pager_accepts_an_unset_final_token(final_fields):
  pages = [
      types.SimpleNamespace(
          categories=[_category("customer")], next_page_token="more"
      ),
      types.SimpleNamespace(categories=[_category("party")], **final_fields),
  ]
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: FakePager(pages, "categories")

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "category_party",
      "term_churn",
  ]


@pytest.mark.parametrize(
    "pages",
    [
        [[_category("customer")], _category("party")],
        [[_category("customer")], "party"],
        [[_category("customer")], {"categories": []}],
        [[_category("customer")], None],
        [_category("customer")],
    ],
    ids=[
        "item_page",
        "str_page",
        "mapping_page",
        "none_page",
        "items_as_pages",
    ],
)
def test_single_use_pages_that_are_not_item_collections_fail(pages):
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: (
      _SharedPagesPager(pages)
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      "Dataplex ListGlossaryCategories returned a page that is not a "
      "collection of items; refusing to emit a partial ontology."
  )


def test_api_core_page_iterators_are_read_once():
  page_iterator = pytest.importorskip("google.api_core.page_iterator")
  responses = iter(
      [
          types.SimpleNamespace(
              categories=[_category("customer")], next_page_token="more"
          ),
          types.SimpleNamespace(
              categories=[_category("party")], next_page_token=""
          ),
      ]
  )
  pager = page_iterator.GRPCIterator(
      client=None,
      method=lambda request, **kwargs: next(responses),
      request=types.SimpleNamespace(page_token=""),
      items_field="categories",
  )
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: pager

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "category_party",
      "term_churn",
  ]


def test_glossary_list_pager_rejects_a_set_grpc_iterator_token():
  page_iterator = pytest.importorskip("google.api_core.page_iterator")
  response = types.SimpleNamespace(
      categories=[_category("customer")], next_page_token="more"
  )
  method = mock.Mock(return_value=response)
  request = types.SimpleNamespace(page_token="")
  pager = page_iterator.GRPCIterator(
      client=None,
      method=method,
      request=request,
      items_field="categories",
      max_results=1,
  )
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda **kw: pager

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      "Dataplex ListGlossaryCategories pager ended with a non-empty next "
      "page token; refusing to emit a partial ontology."
  )
  method.assert_called_once_with(request)


@pytest.mark.parametrize(
    "list_method, items_field, item_factory, operation, entity_prefix",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "ListGlossaryCategories",
            "category",
        ),
        (
            "list_glossary_terms",
            "terms",
            _term,
            "ListGlossaryTerms",
            "term",
        ),
    ],
    ids=["categories", "terms"],
)
@pytest.mark.parametrize(
    "unreachable_page", [0, 1, None], ids=["first", "second", "empty"]
)
def test_api_core_page_raw_page_unreachable_locations(
    list_method,
    items_field,
    item_factory,
    operation,
    entity_prefix,
    unreachable_page,
):
  page_iterator = pytest.importorskip("google.api_core.page_iterator")
  responses = iter(
      [
          types.SimpleNamespace(
              **{
                  items_field: [item_factory("first")],
                  "next_page_token": "more",
                  "unreachable_locations": (
                      ["us-east1"] if unreachable_page == 0 else []
                  ),
              }
          ),
          types.SimpleNamespace(
              **{
                  items_field: [item_factory("second")],
                  "next_page_token": "",
                  "unreachable_locations": (
                      ["us-east1"] if unreachable_page == 1 else []
                  ),
              }
          ),
      ]
  )
  pager = page_iterator.GRPCIterator(
      client=None,
      method=lambda request, **kwargs: next(responses),
      request=types.SimpleNamespace(page_token=""),
      items_field=items_field,
  )
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  if unreachable_page is None:
    ontology = load_ontology_from_string(
        import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
    )
    assert f"{entity_prefix}_first" in {
        entity.name for entity in ontology.entities
    }
    assert f"{entity_prefix}_second" in {
        entity.name for entity in ontology.entities
    }
  else:
    with pytest.raises(DataplexImportError) as info:
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)
    assert str(info.value) == (
        f"Dataplex {operation} could not reach location(s) us-east1, so its "
        "result is incomplete; refusing to emit a partial ontology. Retry "
        "the import later."
    )


@pytest.mark.parametrize(
    "list_method, items_field, item_factory, expected_entity",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "category_first",
        ),
        ("list_glossary_terms", "terms", _term, "term_first"),
    ],
    ids=["categories", "terms"],
)
def test_plain_mock_pages_ignore_undeclared_raw_page(
    list_method, items_field, item_factory, expected_entity
):
  page = mock.Mock(
      **{items_field: [item_factory("first")], "unreachable_locations": []}
  )
  pager = FakePager([page], items_field)
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [entity.name for entity in ontology.entities] == [expected_entity]


@pytest.mark.parametrize(
    "list_method, items_field, item_factory, operation",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "ListGlossaryCategories",
        ),
        (
            "list_glossary_terms",
            "terms",
            _term,
            "ListGlossaryTerms",
        ),
    ],
    ids=["categories", "terms"],
)
def test_raw_page_unreachable_locations_property_type_error_propagates(
    list_method, items_field, item_factory, operation
):
  class RawPage:

    @property
    def unreachable_locations(self):
      raise TypeError("raw unreachable property failed")

  page = types.SimpleNamespace(
      **{
          items_field: [item_factory("first")],
          "unreachable_locations": [],
          "raw_page": RawPage(),
      }
  )
  pager = FakePager([page], items_field)
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      f"Dataplex {operation} failed: TypeError: "
      "raw unreachable property failed"
  )
  assert isinstance(info.value.__cause__, TypeError)
  assert str(info.value.__cause__) == "raw unreachable property failed"


@pytest.mark.parametrize(
    "list_method, items_field, item_factory, operation",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "ListGlossaryCategories",
        ),
        (
            "list_glossary_terms",
            "terms",
            _term,
            "ListGlossaryTerms",
        ),
    ],
    ids=["categories", "terms"],
)
def test_raw_page_unreachable_locations_bool_type_error_propagates(
    list_method, items_field, item_factory, operation
):
  class BoolRaisingLocations:

    def __bool__(self):
      raise TypeError("raw unreachable truth test failed")

    def __iter__(self):
      return iter(["us-east1"])

  page = types.SimpleNamespace(
      **{
          items_field: [item_factory("first")],
          "unreachable_locations": [],
          "raw_page": types.SimpleNamespace(
              unreachable_locations=BoolRaisingLocations()
          ),
      }
  )
  pager = FakePager([page], items_field)
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      f"Dataplex {operation} failed: TypeError: "
      "raw unreachable truth test failed"
  )
  assert isinstance(info.value.__cause__, TypeError)
  assert str(info.value.__cause__) == "raw unreachable truth test failed"


@pytest.mark.parametrize(
    "list_method, items_field, item_factory, operation",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "ListGlossaryCategories",
        ),
        (
            "list_glossary_terms",
            "terms",
            _term,
            "ListGlossaryTerms",
        ),
    ],
    ids=["categories", "terms"],
)
@pytest.mark.parametrize(
    "source",
    ["page", "mapping_camel", "mapping_snake", "attribute_raw_page"],
    ids=["page", "mapping-camel", "mapping-snake", "attribute-raw-page"],
)
@pytest.mark.parametrize(
    "value",
    ["us-east1", b"us-east1", bytearray(b"us-east1")],
    ids=["str", "bytes", "bytearray"],
)
def test_unreachable_location_scalar_is_one_decoded_location(
    list_method, items_field, item_factory, operation, source, value
):
  page_values = {
      items_field: [item_factory("first")],
      "unreachable_locations": value if source == "page" else [],
  }
  if source == "mapping_camel":
    page_values["raw_page"] = {"unreachableLocations": value}
  elif source == "mapping_snake":
    page_values["raw_page"] = {"unreachable_locations": value}
  elif source == "attribute_raw_page":
    page_values["raw_page"] = types.SimpleNamespace(unreachable_locations=value)
  page = types.SimpleNamespace(**page_values)
  pager = FakePager([page], items_field)
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)

  assert str(info.value) == (
      f"Dataplex {operation} could not reach location(s) us-east1, so its "
      "result is incomplete; refusing to emit a partial ontology. Retry "
      "the import later."
  )


@pytest.mark.parametrize(
    "list_method, items_key, item_factory, operation",
    [
        (
            "list_glossary_categories",
            "categories",
            _category,
            "ListGlossaryCategories",
        ),
        ("list_glossary_terms", "terms", _term, "ListGlossaryTerms"),
    ],
    ids=["categories", "terms"],
)
@pytest.mark.parametrize(
    "unreachable_locations_key",
    ["unreachableLocations", "unreachable_locations"],
    ids=["camel", "snake"],
)
def test_api_core_http_page_raw_page_unreachable_locations(
    list_method,
    items_key,
    item_factory,
    operation,
    unreachable_locations_key,
):
  page_iterator = pytest.importorskip("google.api_core.page_iterator")
  responses = iter(
      [
          {
              items_key: [item_factory("first")],
              "nextPageToken": "more",
          },
          {
              items_key: [item_factory("second")],
              unreachable_locations_key: ["us-east1"],
          },
      ]
  )
  pager = page_iterator.HTTPIterator(
      client=None,
      api_request=lambda **kwargs: next(responses),
      path="/x",
      item_to_value=lambda iterator, item: item,
      items_key=items_key,
      page_token="",
  )
  client = FakeGlossaryClient()
  setattr(client, list_method, lambda request=None, **kw: pager)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      f"Dataplex {operation} could not reach location(s) us-east1, so its "
      "result is incomplete; refusing to emit a partial ontology. Retry "
      "the import later."
  )


def test_mock_list_results_are_read_item_by_item():
  pager = mock.MagicMock()
  pager.__iter__.return_value = iter(
      [_category("customer"), _category("party")]
  )
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: pager

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert [e.name for e in ontology.entities] == [
      "category_customer",
      "category_party",
      "term_churn",
  ]


class _PagesOnlyPager:
  """A list result read only through ``pages``; iterating it directly
  yields nothing."""

  def __init__(self, pages):
    self.pages = pages

  def __iter__(self):
    return iter(())


@pytest.mark.parametrize("reusable", [True, False], ids=["list", "iterator"])
@pytest.mark.parametrize(
    "unreachable, problem",
    [
        (
            ["us-west1"],
            "could not reach location(s) us-west1, so its result is "
            "incomplete",
        ),
        ([], "returned an unexpected page object without 'categories'"),
    ],
    ids=["unreachable", "no_items"],
)
def test_pages_with_unreachable_locations_are_never_read_as_plain(
    reusable, unreachable, problem
):
  pages = [types.SimpleNamespace(unreachable_locations=unreachable)]
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: (
      _PagesOnlyPager(pages if reusable else iter(pages))
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value).startswith(
      f"Dataplex ListGlossaryCategories {problem}"
  )


class _UnreachableItems(list):
  """A plain page of items that still reports an unreachable location."""

  unreachable_locations = ("eu",)


@pytest.mark.parametrize(
    "pager_class",
    [_SharedPagesPager, _OnePassPagesWrapperPager, _ReusablePagesPager],
    ids=["shared_pages_iterator", "one_pass_pages_wrapper", "reusable_pages"],
)
def test_a_later_plain_page_with_unreachable_locations_fails(pager_class):
  pages = [[_category("customer")], _UnreachableItems([_category("party")])]
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: pager_class(
      pages
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value).startswith(
      "Dataplex ListGlossaryCategories could not reach location(s) eu, so "
      "its result is incomplete"
  )


class _ResponseFieldsPager:
  """Exposes a response field itself, as a GAPIC pager does, so its pages
  have to be responses too."""

  categories = ()

  def __init__(self, pages):
    self.pages = pages

  def __iter__(self):
    return iter(())


class _ReportsUnreachableLocationsPager:
  """Exposes ``unreachable_locations`` itself, as a GAPIC pager does for its
  current response, so its pages have to be responses too."""

  unreachable_locations = ("eu",)

  def __init__(self, pages):
    self.pages = pages

  def __iter__(self):
    return iter(())


_FALSY_NON_COLLECTIONS = [None, 0, False, "", b"", {}]
_MALFORMED_CATEGORY_FIELDS = [
    *_FALSY_NON_COLLECTIONS,
    "cats",
    b"cats",
    {"a": 1},
    7,
]


@pytest.mark.parametrize(
    "pager, problem",
    [
        (
            FakePager(
                [
                    FakePage(categories=[_category("customer")]),
                    [_category("party")],
                ],
                "categories",
            ),
            "an unexpected page object without 'categories'",
        ),
        (
            _ResponseFieldsPager([[_category("customer")]]),
            "an unexpected page object without 'categories'",
        ),
        (_ResponseFieldsPager(None), "pages that cannot be iterated"),
        (
            _ReportsUnreachableLocationsPager([[_category("customer")]]),
            "an unexpected page object without 'categories'",
        ),
        *[
            (
                _ResponseFieldsPager([types.SimpleNamespace(categories=value)]),
                "a page whose 'categories' is not a collection of items",
            )
            for value in _MALFORMED_CATEGORY_FIELDS
        ],
    ],
    ids=[
        "later_page_is_not_a_response",
        "first_page_is_not_a_response",
        "pages_are_not_iterable",
        "result_reports_unreachable_locations",
        *(repr(value) for value in _MALFORMED_CATEGORY_FIELDS),
    ],
)
def test_unreadable_pages_fail_instead_of_reading_as_empty(pager, problem):
  client = FakeGlossaryClient(terms=[_term("churn")])
  client.list_glossary_categories = lambda request=None, **kw: pager

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      f"Dataplex ListGlossaryCategories returned {problem}; refusing to emit "
      "a partial ontology."
  )


def test_unreadable_terms_page_fails():
  client = FakeGlossaryClient(term_pages=[FakePage(terms="terms")])

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      "Dataplex ListGlossaryTerms returned a page whose 'terms' is not "
      "a collection of items; refusing to emit a partial ontology."
  )


class MalformedError(ValueError):
  """Name-compatible with ``google.auth.exceptions.MalformedError``."""


class JSONDecodeError(ValueError):
  """Name-compatible with ``requests.exceptions.JSONDecodeError``."""


@pytest.mark.parametrize(
    "method, operation, error",
    [
        ("get_glossary", "GetGlossary", ValueError("bad request")),
        (
            "get_glossary",
            "GetGlossary",
            MalformedError("malformed service account info"),
        ),
        (
            "list_glossary_terms",
            "ListGlossaryTerms",
            JSONDecodeError("Expecting value: line 1 column 1 (char 0)"),
        ),
    ],
    ids=["value_error", "malformed_credentials", "json_decode"],
)
def test_value_errors_from_the_client_are_api_errors(method, operation, error):
  client = FakeGlossaryClient(terms=[_term("customer")], errors={method: error})

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert str(info.value) == (
      f"Dataplex {operation} failed: {type(error).__name__}: {error}"
  )
  assert info.value.__cause__ is error


def test_mapping_errors_from_the_import_stay_validation_errors():
  client = FakeGlossaryClient(
      terms=[_term("customer"), _term("customer", display_name="Other")]
  )

  with pytest.raises(ValueError, match="Conflicting records") as info:
    import_dataplex_glossary(_GLOSSARY, glossary_client=client)
  assert not isinstance(info.value, DataplexImportError)


def test_missing_dependency_raises_an_import_error(monkeypatch):
  monkeypatch.setitem(sys.modules, "google.cloud.dataplex_v1", None)

  with pytest.raises(MissingDataplexDependencyError) as excinfo:
    import_dataplex_glossary(_GLOSSARY)
  assert isinstance(excinfo.value, ImportError)
  assert "pip install 'bigquery-agent-analytics[dataplex]'" in str(
      excinfo.value
  )


def test_invalid_arguments_fail_before_any_client_is_built(monkeypatch):
  def _unexpected():
    raise AssertionError("client must not be built for invalid arguments")

  monkeypatch.setattr(importer, "_create_default_glossary_client", _unexpected)

  with pytest.raises(ValueError, match="Invalid glossary resource name"):
    import_dataplex_glossary("glossaries/retail")
  with pytest.raises(ValueError, match="ontology_name"):
    import_dataplex_glossary(_GLOSSARY, ontology_name=" ")


def _fake_dataplex_module(client_cls=None) -> types.ModuleType:
  module = types.ModuleType("google.cloud.dataplex_v1")
  if client_cls is not None:
    module.BusinessGlossaryServiceClient = client_cls
  return module


def test_default_client_is_built_lazily_from_the_sdk(monkeypatch):
  built = []

  class BusinessGlossaryServiceClient(FakeGlossaryClient):

    def __init__(self):
      super().__init__(terms=[_term("customer", display_name="Customer")])
      built.append(self)

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_dataplex_module(BusinessGlossaryServiceClient),
  )

  ontology = load_ontology_from_string(import_dataplex_glossary(_GLOSSARY)[0])
  assert len(built) == 1
  assert [e.name for e in ontology.entities] == ["term_customer"]


def test_old_sdk_without_the_glossary_client_needs_an_upgrade(monkeypatch):
  monkeypatch.setitem(
      sys.modules, "google.cloud.dataplex_v1", _fake_dataplex_module()
  )

  with pytest.raises(MissingDataplexDependencyError, match="2.12.0"):
    import_dataplex_glossary(_GLOSSARY)


def test_client_construction_failures_are_api_errors(monkeypatch):
  class DefaultCredentialsError(Exception):
    pass

  def _no_credentials():
    raise DefaultCredentialsError("Your default credentials were not found")

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_dataplex_module(_no_credentials),
  )

  with pytest.raises(DataplexImportError, match="client construction") as info:
    import_dataplex_glossary(_GLOSSARY)
  assert "gcloud auth application-default login" in str(info.value)


def _dataplex_imports(source: str) -> list[str]:
  """Every imported module path in ``source`` that mentions dataplex,
  including ``from google.cloud import dataplex_v1``."""
  found = []
  for node in ast.walk(ast.parse(source)):
    if isinstance(node, ast.Import):
      found += [alias.name for alias in node.names if "dataplex" in alias.name]
    elif isinstance(node, ast.ImportFrom):
      module = node.module or ""
      for alias in node.names:
        qualified = f"{module}.{alias.name}" if module else alias.name
        if "dataplex" in module or "dataplex" in qualified:
          found.append(qualified)
  return found


def test_dataplex_import_check_catches_every_import_form():
  assert _dataplex_imports("from google.cloud import dataplex_v1") == [
      "google.cloud.dataplex_v1"
  ]
  assert _dataplex_imports("import google.cloud.dataplex_v1 as dp") == [
      "google.cloud.dataplex_v1"
  ]
  assert _dataplex_imports("from google.cloud.dataplex_v1 import Glossary") == [
      "google.cloud.dataplex_v1.Glossary"
  ]
  assert _dataplex_imports("from google.cloud import storage") == []


def _calls_to(node: ast.AST, function_name: str) -> bool:
  return any(
      isinstance(n, ast.Call)
      and isinstance(n.func, ast.Name)
      and n.func.id == function_name
      for n in ast.walk(node)
  )


def test_module_never_imports_google_cloud_dataplex_eagerly():
  """Static guard: the only reference to ``google.cloud.dataplex_v1`` is
  the lazy ``importlib`` call inside ``_import_dataplex_v1``, and only the
  two client factories call that, never module-level code."""
  source = pathlib.Path(importer.__file__).read_text(encoding="utf-8")
  assert _dataplex_imports(source) == []
  tree = ast.parse(source)
  references = [
      node
      for node in ast.walk(tree)
      if isinstance(node, ast.Constant)
      and node.value == "google.cloud.dataplex_v1"
  ]
  functions = {
      node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
  }
  assert len(references) == 1
  assert references[0] in list(ast.walk(functions["_import_dataplex_v1"]))
  callers = sorted(
      name
      for name, node in functions.items()
      if _calls_to(node, "_import_dataplex_v1")
  )
  assert callers == [
      "_create_default_catalog_client",
      "_create_default_glossary_client",
  ]
  module_level = [
      node
      for node in tree.body
      if not isinstance(node, (ast.FunctionDef, ast.ClassDef))
  ]
  assert not any(
      _calls_to(node, "_import_dataplex_v1") for node in module_level
  )


def test_real_dataplex_messages_are_supported():
  """Parity with the proto-plus types when the extra is installed."""
  dataplex_v1 = pytest.importorskip("google.cloud.dataplex_v1")
  client = FakeGlossaryClient(
      glossary=dataplex_v1.Glossary(
          name=_GLOSSARY, uid="u-1", description="Retail."
      ),
      categories=[
          dataplex_v1.GlossaryCategory(
              name=_category_name("customer"),
              parent=_GLOSSARY,
              display_name="Customer",
          )
      ],
      terms=[
          dataplex_v1.GlossaryTerm(
              name=_term_name("churn"),
              parent=_category_name("customer"),
              display_name="Churn",
          )
      ],
  )
  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client)[0]
  )

  assert ontology.annotations == {
      "dataplex:glossary": _GLOSSARY,
      "dataplex:uid": "u-1",
  }
  assert _relationships(ontology) == [
      ("skos_broader", "term_churn", "category_customer")
  ]


def test_real_gapic_pagers_are_read_page_by_page():
  """Parity with the real pagers: every page is read, and an unreachable
  location on a later page still fails the import."""
  dataplex_v1 = pytest.importorskip("google.cloud.dataplex_v1")
  pagers = pytest.importorskip(
      "google.cloud.dataplex_v1.services.business_glossary_service.pagers"
  )

  def real_pager(pager_cls, request_cls, response_cls, field, pages):
    responses = [
        response_cls(
            **{field: items},
            unreachable_locations=unreachable,
            next_page_token=f"page-{i + 1}" if i + 1 < len(pages) else "",
        )
        for i, (items, unreachable) in enumerate(pages)
    ]
    later = iter(responses[1:])
    return pager_cls(
        method=lambda request, **kwargs: next(later),
        request=request_cls(parent=_GLOSSARY),
        response=responses[0],
    )

  def client(term_unreachable):
    fake = FakeGlossaryClient(glossary=dataplex_v1.Glossary(name=_GLOSSARY))
    fake.list_glossary_categories = lambda request=None, **kwargs: real_pager(
        pagers.ListGlossaryCategoriesPager,
        dataplex_v1.ListGlossaryCategoriesRequest,
        dataplex_v1.ListGlossaryCategoriesResponse,
        "categories",
        [
            ([dataplex_v1.GlossaryCategory(name=_category_name("a"))], []),
            ([], []),
            ([dataplex_v1.GlossaryCategory(name=_category_name("b"))], []),
        ],
    )
    fake.list_glossary_terms = lambda request=None, **kwargs: real_pager(
        pagers.ListGlossaryTermsPager,
        dataplex_v1.ListGlossaryTermsRequest,
        dataplex_v1.ListGlossaryTermsResponse,
        "terms",
        [
            (
                [
                    dataplex_v1.GlossaryTerm(
                        name=_term_name("churn"), parent=_category_name("a")
                    )
                ],
                [],
            ),
            (
                [dataplex_v1.GlossaryTerm(name=_term_name("visit"))],
                term_unreachable,
            ),
        ],
    )
    return fake

  ontology = load_ontology_from_string(
      import_dataplex_glossary(_GLOSSARY, glossary_client=client([]))[0]
  )
  assert [e.name for e in ontology.entities] == [
      "category_a",
      "category_b",
      "term_churn",
      "term_visit",
  ]
  assert _relationships(ontology) == [
      ("skos_broader", "term_churn", "category_a")
  ]

  with pytest.raises(
      DataplexImportError,
      match=r"ListGlossaryTerms could not reach location\(s\) us-east1",
  ):
    import_dataplex_glossary(_GLOSSARY, glossary_client=client(["us-east1"]))


# --------------------------------------------------------------------- #
# Downstream parity: concept index, runtime, resolver                    #
# --------------------------------------------------------------------- #


@pytest.fixture
def retail_models():
  ontology = load_ontology_from_string(_map_retail()[0])
  return ontology, _binding_for(ontology)


def test_concept_index_rows_carry_pref_and_notation_labels(retail_models):
  ontology, binding = retail_models
  rows = build_rows(ontology, binding, compiler_version=_COMPILER_VERSION)

  assert {r.scheme for r in rows} == {_GLOSSARY}
  assert all(r.is_abstract for r in rows)
  assert {r.entity_name for r in rows} == {e.name for e in ontology.entities}
  assert [
      (r.label, r.label_kind, r.notation)
      for r in rows
      if r.entity_name == "term_clv_2024"
  ] == [
      ("term_clv_2024", "name", "clv-2024"),
      ("clv-2024", "notation", "clv-2024"),
      ("Customer Lifetime Value", "pref", "clv-2024"),
  ]


def test_compile_concept_index_emits_the_glossary_rows(retail_models):
  ontology, binding = retail_models
  sql = compile_concept_index(
      ontology,
      binding,
      output_table=_CONCEPT_INDEX_TABLE,
      compiler_version=_COMPILER_VERSION,
  )

  assert sql.count("CREATE OR REPLACE TABLE") == 2
  assert "'Customer Lifetime Value'" in sql
  assert "'clv-2024'" in sql
  assert f"'{_GLOSSARY}'" in sql


def test_ontology_runtime_traversal(retail_models):
  from bigquery_agent_analytics import OntologyRuntime

  ontology, binding = retail_models
  runtime = OntologyRuntime.from_models(
      ontology=ontology,
      binding=binding,
      compiler_version=_COMPILER_VERSION,
  )

  assert runtime.schemes_for("term_clv_2024") == (_GLOSSARY,)
  assert runtime.schemes_for("category_customer") == (_GLOSSARY,)
  assert runtime.in_scheme(_GLOSSARY) == (
      "category_customer",
      "category_metrics",
      "term_churn",
      "term_clv_2024",
      "term_retention",
  )
  assert runtime.broader("term_clv_2024") == ("category_metrics",)
  assert runtime.broader("category_metrics") == ("category_customer",)
  assert runtime.broader("term_retention") == ()
  assert runtime.narrower("category_customer") == (
      "category_metrics",
      "term_churn",
  )
  assert runtime.narrower("category_metrics") == ("term_clv_2024",)
  assert runtime.notation_for("term_clv_2024") == "clv-2024"
  assert set(runtime.labels_for("term_clv_2024")) == {
      ("term_clv_2024", "name"),
      ("Customer Lifetime Value", "pref"),
      ("clv-2024", "notation"),
  }


class _Job:

  def __init__(self, rows):
    self._rows = rows

  def result(self):
    return iter(self._rows)


class _ConceptIndexBQ:
  """Fake BigQuery client answering concept-index queries from the rows
  ``build_rows`` materializes, honoring the bound query parameters."""

  def __init__(self, ontology, binding):
    self.rows = [
        dataclasses.asdict(row)
        for row in build_rows(
            ontology, binding, compiler_version=_COMPILER_VERSION
        )
    ]

  def query(self, sql, job_config=None):
    if "__meta" in sql:
      return _Job(
          [{"compile_fingerprint": self.rows[0]["compile_fingerprint"]}]
      )
    params = {}
    for param in job_config.query_parameters:
      params[param.name] = getattr(param, "values", None) or param.value
    case_insensitive = "LOWER(label) = LOWER(@label)" in sql
    matches = []
    for row in self.rows:
      if row["compile_fingerprint"] != params["expected_fp"]:
        continue
      label, wanted = row["label"], params["label"]
      if case_insensitive:
        label, wanted = label.lower(), wanted.lower()
      if label == wanted:
        matches.append(row)
    return _Job(matches[: params["row_limit"]])


def test_label_synonym_resolver_ranks_pref_before_notation(retail_models):
  from bigquery_agent_analytics import LabelSynonymResolver
  from bigquery_agent_analytics import OntologyRuntime

  ontology, binding = retail_models
  runtime = OntologyRuntime.from_models(
      ontology=ontology,
      binding=binding,
      compiler_version=_COMPILER_VERSION,
      concept_index_table=_CONCEPT_INDEX_TABLE,
      bq_client=_ConceptIndexBQ(ontology, binding),
  )
  resolver = LabelSynonymResolver(runtime)

  def resolved(query):
    return [
        (c.entity_name, c.matched_label_kind, c.scheme, c.notation)
        for c in resolver.resolve(query)
    ]

  assert resolved("customer lifetime value") == [
      ("term_clv_2024", "pref", _GLOSSARY, "clv-2024")
  ]
  assert resolved("clv-2024") == [
      ("term_clv_2024", "notation", _GLOSSARY, "clv-2024")
  ]
  # "Churn" is both the display name and (case-folded) the resource ID.
  assert resolved("churn") == [
      ("term_churn", "pref", _GLOSSARY, "churn"),
      ("term_churn", "notation", _GLOSSARY, "churn"),
  ]


# --------------------------------------------------------------------- #
# Entry links: records and fake catalog client                           #
# --------------------------------------------------------------------- #

_LINK_TYPES = "projects/dataplex-types/locations/global/entryLinkTypes"
_SYNONYM = f"{_LINK_TYPES}/synonym"
_RELATED = f"{_LINK_TYPES}/related"
_DEFINITION = f"{_LINK_TYPES}/definition"
_ALL_LINK_TYPES = [_SYNONYM, _RELATED, _DEFINITION]
# The same system types, with their project named by its number.
_NUMBER_LINK_TYPES = "projects/655216118709/locations/global/entryLinkTypes"
_LOCATION_NAME = f"projects/{_PROJECT}/locations/{_LOCATION}"
_BQ_TABLES = (
    f"{_LOCATION_NAME}/entryGroups/@bigquery/entries/"
    f"bigquery.googleapis.com/projects/{_PROJECT}/datasets/sales/tables"
)


def _link_name(link_id: str, location: str = _LOCATION) -> str:
  return (
      f"projects/{_PROJECT}/locations/{location}/entryGroups/links/"
      f"entryLinks/{link_id}"
  )


def _stored_location(name: str) -> str:
  """The location ID in a resource name, ``projects/<p>/locations/<id>``
  or a resource under it: where an entry link is stored, or where a
  lookup searches."""
  parts = name.split("/")
  assert len(parts) >= 4 and parts[0] == "projects", name
  assert parts[2] == "locations", name
  return parts[3]


def _term_entry(term_id: str, glossary: str = _GLOSSARY) -> str:
  """The catalog entry of a glossary term, as entry links name it."""
  location = glossary.split("/glossaries/")[0]
  return (
      f"{location}/entryGroups/@dataplex/entries/"
      f"{_term_name(term_id, glossary)}"
  )


@dataclasses.dataclass
class FakeEntryReference:
  """Stands in for ``EntryLink.EntryReference``."""

  name: str
  path: str = ""


@dataclasses.dataclass
class FakeEntryLink:
  """Stands in for ``EntryLink``."""

  name: str
  entry_link_type: str
  entry_references: Any


def _ref(term_id: str, glossary: str = _GLOSSARY) -> FakeEntryReference:
  return FakeEntryReference(_term_entry(term_id, glossary))


def _asset(table: str, path: str = "") -> FakeEntryReference:
  return FakeEntryReference(f"{_BQ_TABLES}/{table}", path)


def _link(link_id: str, link_type: str, *refs: Any) -> FakeEntryLink:
  return FakeEntryLink(_link_name(link_id), link_type, list(refs))


def _alias_form(link_type: str) -> str:
  """``link_type`` with the system types project named by its ID."""
  return link_type.replace(_NUMBER_LINK_TYPES, _LINK_TYPES, 1)


def _in_number_form(links: list) -> list:
  """``links`` as the service may return them: the system types project
  is named by its number."""
  return [
      dataclasses.replace(
          link,
          entry_link_type=link.entry_link_type.replace(
              _LINK_TYPES, _NUMBER_LINK_TYPES, 1
          ),
      )
      for link in links
  ]


@dataclasses.dataclass
class FakeLinksResponse:
  """A ``LookupEntryLinksResponse``."""

  entry_links: list = dataclasses.field(default_factory=list)
  next_page_token: str = ""


class FakeLinksPager:
  """A GAPIC-style ``LookupEntryLinksPager``: ``pages`` requests each
  next page only when advanced, repeating the request with the token."""

  def __init__(self, client, request, response) -> None:
    self._client = client
    self._request = request
    self._response = response

  @property
  def pages(self):
    response = self._response
    yield response
    while response.next_page_token:
      response = self._client.fetch(
          {**self._request, "page_token": response.next_page_token}
      )
      yield response

  def __iter__(self):
    for page in self.pages:
      yield from page.entry_links


class FakeCatalogClient:
  """In-memory ``CatalogServiceClient``.

  ``lookup_entry_links`` serves the links that name the requested entry,
  have a requested type and are stored in the requested location (the
  ``locations/<id>`` of the request's ``name``), ``page_size`` (at most
  10) at a time: as a GAPIC-style pager, or with ``raw_responses`` as one
  ``LookupEntryLinksResponse`` per call. A link is stored in the location
  its resource name gives, as in the service, where a lookup finds only
  the links of its own location. Every page served is recorded in
  ``calls``, so tests can count requests.
  """

  def __init__(
      self,
      links: list | tuple = (),
      *,
      raw_responses: bool = False,
      errors: dict[str, Exception] | None = None,
  ) -> None:
    self.links = list(links)
    self.raw_responses = raw_responses
    self.errors = errors or {}
    self.calls: list[dict] = []
    # Fail on a link that names no location, rather than never serve it.
    for link in self.links:
      _stored_location(link.name)

  def fetch(self, request):
    self.calls.append(copy.deepcopy(dict(request)))
    entry = request["entry"]
    if entry in self.errors:
      raise self.errors[entry]
    location = _stored_location(request["name"])
    # Compare system types under one form of their project, so a link
    # stored in number form still matches the ID-form filter.
    types = [_alias_form(t) for t in request.get("entry_link_types") or []]
    matching = [
        link
        for link in self.links
        if _stored_location(link.name) == location
        and (not types or _alias_form(link.entry_link_type) in types)
        and any(ref.name == entry for ref in link.entry_references)
    ]
    start = int(request.get("page_token") or 0)
    end = start + min(request["page_size"], 10)
    return FakeLinksResponse(
        matching[start:end], str(end) if end < len(matching) else ""
    )

  def lookup_entry_links(self, request=None, **kwargs):
    response = self.fetch(request)
    if self.raw_responses:
      return response
    return FakeLinksPager(self, request, response)


def _lookup_failure(term_id: str, location: str = _LOCATION) -> str:
  """How a failed lookup names its term and location."""
  return (
      f"Dataplex LookupEntryLinks for term '{_GLOSSARY}/terms/{term_id}' "
      f"in location '{location}'"
  )


def _lookup(term_id: str, link_types=None, page_size=10, page_token=None):
  """The request ``import_dataplex_glossary`` sends for one term, in the
  glossary's location (the default)."""
  request = {
      "name": _LOCATION_NAME,
      "entry": _term_entry(term_id),
      "entry_link_types": list(link_types or _ALL_LINK_TYPES),
      "page_size": page_size,
  }
  if page_token is not None:
    request["page_token"] = page_token
  return request


# The retail glossary plus a synonym of Customer Lifetime Value.
def _links_terms() -> list[FakeConcept]:
  return _retail_terms() + [
      _term(
          "ltv", parent=_category_name("metrics"), display_name="Lifetime Value"
      )
  ]


def _retail_links() -> list[FakeEntryLink]:
  return [
      _link("syn-clv-ltv", _SYNONYM, _ref("clv-2024"), _ref("ltv")),
      _link("rel-churn-retention", _RELATED, _ref("retention"), _ref("churn")),
      _link(
          "def-orders-clv",
          _DEFINITION,
          _asset("orders", "lifetime_value"),
          _ref("clv-2024"),
      ),
      _link(
          "def-customers-clv",
          _DEFINITION,
          _asset("customers"),
          _ref("clv-2024"),
      ),
      _link(
          "syn-churn-attrition",
          _SYNONYM,
          _ref("churn"),
          _ref("attrition", _OTHER_GLOSSARY),
      ),
      _link(
          "rel-retention-loyalty",
          _RELATED,
          _ref("loyalty", _OTHER_GLOSSARY),
          _ref("retention"),
      ),
      _link(
          "def-hidden-retention",
          _DEFINITION,
          FakeEntryReference("*", "*"),
          _ref("retention"),
      ),
  ]


def _map_links(links=None, *, terms=None, **kwargs):
  kwargs.setdefault("include_links", True)
  kwargs.setdefault("include_definitions", True)
  return map_dataplex_glossary(
      _retail_glossary(),
      _retail_categories(),
      _links_terms() if terms is None else terms,
      entry_links=_retail_links() if links is None else links,
      **kwargs,
  )


def _links_glossary_client(**kwargs) -> FakeGlossaryClient:
  kwargs.setdefault("glossary", _retail_glossary())
  kwargs.setdefault("categories", _retail_categories())
  kwargs.setdefault("terms", _links_terms())
  return FakeGlossaryClient(**kwargs)


_LINKS_EXPECTED_YAML = """\
ontology: retail_glossary
description: Shared retail vocabulary.
annotations:
  dataplex:glossary: projects/demo-project/locations/us-central1/glossaries/retail-glossary
  dataplex:uid: "7f3c2a10-uid"

entities:
  - name: category_customer
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/categories/customer
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: customer
      skos:prefLabel: Customer
      skos:topConceptOf: projects/demo-project/locations/us-central1/glossaries/retail-glossary
  - name: category_metrics
    abstract: true
    description: Business KPIs.
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/categories/metrics
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: metrics
      skos:prefLabel: Metrics
  - name: term_churn
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/churn
      skos:exactMatch: projects/demo-project/locations/us-central1/glossaries/finance/terms/attrition
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: churn
      skos:prefLabel: Churn
  - name: term_clv_2024
    abstract: true
    description: Projected revenue from one customer.
    annotations:
      dataplex:defined_assets:
        - projects/demo-project/locations/us-central1/entryGroups/@bigquery/entries/bigquery.googleapis.com/projects/demo-project/datasets/sales/tables/customers
        - "projects/demo-project/locations/us-central1/entryGroups/@bigquery/entries/bigquery.googleapis.com/projects/demo-project/datasets/sales/tables/orders#lifetime_value"
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/clv-2024
      skos:altLabel: Lifetime Value
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: clv-2024
      skos:prefLabel: Customer Lifetime Value
  - name: term_ltv
    abstract: true
    annotations:
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/ltv
      skos:altLabel: Customer Lifetime Value
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: ltv
      skos:prefLabel: Lifetime Value
  - name: term_retention
    abstract: true
    annotations:
      dataplex:redacted_entry_links: projects/demo-project/locations/us-central1/entryGroups/links/entryLinks/def-hidden-retention
      dataplex:resource: projects/demo-project/locations/us-central1/glossaries/retail-glossary/terms/retention
      skos:inScheme: projects/demo-project/locations/us-central1/glossaries/retail-glossary
      skos:notation: retention
      skos:prefLabel: Retention
      skos:relatedMatch: projects/demo-project/locations/us-central1/glossaries/finance/terms/loyalty
      skos:topConceptOf: projects/demo-project/locations/us-central1/glossaries/retail-glossary

relationships:
  - name: skos_broader
    abstract: true
    from: category_metrics
    to: category_customer
  - name: skos_broader
    abstract: true
    from: term_churn
    to: category_customer
  - name: skos_broader
    abstract: true
    from: term_clv_2024
    to: category_metrics
  - name: skos_broader
    abstract: true
    from: term_ltv
    to: category_metrics
  - name: skos_exactMatch
    abstract: true
    from: term_clv_2024
    to: term_ltv
  - name: skos_related
    abstract: true
    from: term_churn
    to: term_retention
"""

_LINKS_EXPECTED_SUMMARY = """\
Imported Dataplex glossary: projects/demo-project/locations/us-central1/glossaries/retail-glossary
Ontology name sanitized: 'retail-glossary' -> 'retail_glossary'
Categories imported as abstract entities: 2
Terms imported as abstract entities: 4
SKOS relationships imported as abstract: 4 skos_broader, 1 skos_exactMatch, 1 skos_related
Entry links imported: 2 synonym, 2 related, 2 definition
Synonym and related links to entries outside this import, kept as \
skos:exactMatch / skos:relatedMatch: 2
Resource IDs with characters outside [A-Za-z0-9_] replaced by '_' (raw IDs kept in skos:notation): 1
Entry links not imported because the caller may not read their other end \
(masked as '*'; link names kept in dataplex:redacted_entry_links): 1
Note: all entities are abstract (SKOS-only), so nothing is bound to tables. \
`gm compile` and OntologyRuntime still need a companion binding; one with no \
entities is enough for `gm compile --emit-concept-index --concept-index-table \
...`."""


def _summary_line(summary: str, prefix: str) -> str:
  matches = [line for line in summary.splitlines() if line.startswith(prefix)]
  assert len(matches) == 1, summary
  return matches[0]


def _with_link_locations(summary: str, *locations: str) -> str:
  """``summary`` plus the line listing the entry link locations searched,
  which follows the counts of imported links."""
  lines = summary.split("\n")
  counts = lines.index(_summary_line(summary, "Entry links imported: "))
  lines.insert(
      counts + 1, "Entry link locations searched: " + ", ".join(locations)
  )
  return "\n".join(lines)


# What import_dataplex_glossary reports for the same links: it searched
# the glossary's location, the default.
_LINKS_IMPORT_SUMMARY = _with_link_locations(_LINKS_EXPECTED_SUMMARY, _LOCATION)


# --------------------------------------------------------------------- #
# map_dataplex_glossary: entry links                                     #
# --------------------------------------------------------------------- #


def test_entry_links_golden_yaml_and_summary():
  yaml_text, summary = _map_links()

  assert yaml_text == _LINKS_EXPECTED_YAML
  assert summary == _LINKS_EXPECTED_SUMMARY
  load_ontology_from_string(yaml_text)


def test_synonym_link_adds_mutual_alt_labels_and_one_exact_match():
  ontology = load_ontology_from_string(
      _map_links([_link("s", _SYNONYM, _ref("ltv"), _ref("clv-2024"))])[0]
  )

  assert _entity(ontology, "term_clv_2024").annotations["skos:altLabel"] == (
      "Lifetime Value"
  )
  assert _entity(ontology, "term_ltv").annotations["skos:altLabel"] == (
      "Customer Lifetime Value"
  )
  assert [r for r in _relationships(ontology) if r[0] != "skos_broader"] == [
      ("skos_exactMatch", "term_clv_2024", "term_ltv")
  ]


def test_related_link_adds_one_sorted_skos_related_edge():
  links = [
      _link("r1", _RELATED, _ref("retention"), _ref("churn")),
      # The same pair again, from the other end and under another name.
      _link("r2", _RELATED, _ref("churn"), _ref("retention")),
  ]
  yaml_text, summary = _map_links(links)
  ontology = load_ontology_from_string(yaml_text)

  assert [r for r in _relationships(ontology) if r[0] != "skos_broader"] == [
      ("skos_related", "term_churn", "term_retention")
  ]
  for name in ("term_churn", "term_retention"):
    assert "skos:altLabel" not in _entity(ontology, name).annotations
  assert _summary_line(summary, "SKOS relationships") == (
      "SKOS relationships imported as abstract: 4 skos_broader, "
      "1 skos_related"
  )
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 0 synonym, 2 related, 0 definition"
  )


def test_definition_links_keep_their_assets_sorted_with_paths():
  links = [
      _link("d1", _DEFINITION, _asset("orders", "lifetime_value"), _ref("ltv")),
      _link("d2", _DEFINITION, _ref("ltv"), _asset("customers")),
      _link("d3", _DEFINITION, _asset("visits", "Schema.ltv"), _ref("churn")),
  ]
  ontology = load_ontology_from_string(_map_links(links)[0])

  assert _entity(ontology, "term_ltv").annotations[
      "dataplex:defined_assets"
  ] == [f"{_BQ_TABLES}/customers", f"{_BQ_TABLES}/orders#lifetime_value"]
  # One asset is written as a string, as gm import-owl writes one value.
  assert _entity(ontology, "term_churn").annotations[
      "dataplex:defined_assets"
  ] == (f"{_BQ_TABLES}/visits#Schema.ltv")
  assert [r for r in _relationships(ontology) if r[0] != "skos_broader"] == []


def test_links_to_other_entries_become_match_annotations():
  other_entry = f"{_LOCATION_NAME}/entryGroups/custom/entries/glossary-x"
  links = [
      _link("s1", _SYNONYM, _ref("churn"), _ref("attrition", _OTHER_GLOSSARY)),
      _link("s2", _SYNONYM, _ref("churn"), FakeEntryReference(other_entry)),
      # A term of this glossary that the import did not return.
      _link("r1", _RELATED, _ref("retention"), _ref("deleted-term")),
  ]
  yaml_text, summary = _map_links(links)
  ontology = load_ontology_from_string(yaml_text)

  assert _entity(ontology, "term_churn").annotations["skos:exactMatch"] == [
      other_entry,
      _term_name("attrition", _OTHER_GLOSSARY),
  ]
  assert _entity(ontology, "term_retention").annotations[
      "skos:relatedMatch"
  ] == _term_name("deleted-term")
  assert [r for r in _relationships(ontology) if r[0] != "skos_broader"] == []
  assert _summary_line(summary, "Synonym and related links") == (
      "Synonym and related links to entries outside this import, kept as "
      "skos:exactMatch / skos:relatedMatch: 3"
  )


def test_bare_term_resource_names_are_link_ends_too():
  link = FakeEntryLink(
      _link_name("s"),
      _SYNONYM,
      [
          FakeEntryReference(_term_name("ltv")),
          FakeEntryReference(_term_name("clv-2024")),
      ],
  )
  ontology = load_ontology_from_string(_map_links([link])[0])

  assert ("skos_exactMatch", "term_clv_2024", "term_ltv") in _relationships(
      ontology
  )


@pytest.mark.parametrize(
    ("kind", "annotation"),
    [
        (_SYNONYM, "skos:exactMatch"),
        (_DEFINITION, "dataplex:defined_assets"),
    ],
)
def test_a_term_entry_outside_the_dataplex_group_is_another_entry(
    kind, annotation
):
  entry = (
      f"{_LOCATION_NAME}/entryGroups/custom/entries/{_term_name('clv-2024')}"
  )
  link = _link("custom", kind, _ref("ltv"), FakeEntryReference(entry))
  yaml_text, summary = _map_links([link])
  ontology = load_ontology_from_string(yaml_text)

  assert _entity(ontology, "term_ltv").annotations[annotation] == entry
  assert "skos:altLabel" not in _entity(ontology, "term_ltv").annotations
  assert "Entry links skipped" not in summary


@pytest.mark.parametrize(
    "masked",
    [
        FakeEntryReference("*"),
        FakeEntryReference("*", "*"),
        FakeEntryReference(f"{_BQ_TABLES}/orders", "*"),
    ],
    ids=["name", "name_and_path", "path"],
)
def test_masked_link_ends_are_reported_not_imported(masked):
  links = [
      _link("d-hidden", _DEFINITION, masked, _ref("churn")),
      _link("s-hidden", _SYNONYM, _ref("churn"), masked),
  ]
  yaml_text, summary = _map_links(links)
  churn = _entity(load_ontology_from_string(yaml_text), "term_churn")

  assert churn.annotations["dataplex:redacted_entry_links"] == [
      _link_name("d-hidden"),
      _link_name("s-hidden"),
  ]
  for key in ("dataplex:defined_assets", "skos:exactMatch", "skos:altLabel"):
    assert key not in churn.annotations
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 0 synonym, 0 related, 0 definition"
  )
  assert _summary_line(summary, "Entry links not imported") == (
      "Entry links not imported because the caller may not read their other "
      "end (masked as '*'; link names kept in dataplex:redacted_entry_links): "
      "2"
  )


@pytest.mark.parametrize(
    "link",
    [
        _link("one-end", _SYNONYM, _ref("churn")),
        _link(
            "blank-first", _DEFINITION, FakeEntryReference(""), _ref("churn")
        ),
        _link("blank-second", _SYNONYM, _ref("churn"), FakeEntryReference("")),
        _link(
            "blank-name-masked-path",
            _DEFINITION,
            _ref("churn"),
            FakeEntryReference("", "*"),
        ),
        _link(
            "blank-whitespace",
            _RELATED,
            _ref("churn"),
            FakeEntryReference(" \t "),
        ),
        _link(
            "three-ends",
            _SYNONYM,
            _ref("churn"),
            _ref("ltv"),
            _ref("retention"),
        ),
        _link("self", _SYNONYM, _ref("churn"), _ref("churn")),
        _link(
            "self-path",
            _RELATED,
            _ref("churn"),
            FakeEntryReference(_term_entry("churn"), "x"),
        ),
        _link(
            "custom-type", f"{_LINK_TYPES}/custom", _ref("churn"), _ref("ltv")
        ),
        _link("untyped", "", _ref("churn"), _ref("ltv")),
        _link("no-term", _SYNONYM, _asset("orders"), _asset("visits")),
        _link(
            "term-to-term-definition", _DEFINITION, _ref("churn"), _ref("ltv")
        ),
        _link(
            "cross-glossary-definition",
            _DEFINITION,
            _ref("churn"),
            _ref("ltv", _OTHER_GLOSSARY),
        ),
        _link(
            "external-term-with-path",
            _DEFINITION,
            FakeEntryReference(_term_name("ltv", _OTHER_GLOSSARY), "field"),
            _ref("churn"),
        ),
        _link(
            "missing-term-definition",
            _DEFINITION,
            _ref("deleted-term"),
            _ref("churn"),
        ),
        _link(
            "hidden-ends",
            _RELATED,
            FakeEntryReference("*"),
            FakeEntryReference("*"),
        ),
        FakeEntryLink("", _SYNONYM, [_ref("churn"), _ref("ltv")]),
        FakeEntryLink(_link_name("no-refs"), _SYNONYM, None),
        FakeEntryLink(_link_name("str-refs"), _SYNONYM, "churn,ltv"),
        FakeEntryLink(_link_name("mapping-refs"), _SYNONYM, {"name": "churn"}),
        FakeEntryLink(_link_name("int-refs"), _SYNONYM, 7),
    ],
    ids=lambda link: link.name.rsplit("/", 1)[-1] or "nameless",
)
def test_unusable_links_are_skipped_and_counted(link):
  yaml_text, summary = _map_links([link])

  assert yaml_text == _map_links([])[0]
  assert "Entry links not imported because" not in summary
  assert _summary_line(summary, "Entry links skipped") == (
      "Entry links skipped (missing name, type not requested or not supported, "
      "no imported term at either end, not two distinct named entries, or "
      "definition between two glossary terms): 1"
  )
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 0 synonym, 0 related, 0 definition"
  )


def test_link_types_are_read_under_the_project_number_of_the_types_project():
  yaml_text, summary = _map_links(_in_number_form(_retail_links()))

  assert yaml_text == _LINKS_EXPECTED_YAML
  assert summary == _LINKS_EXPECTED_SUMMARY


def test_a_link_returned_under_both_project_forms_is_one_link():
  by_id = _link("s", _SYNONYM, _ref("ltv"), _ref("clv-2024"))
  by_number = _in_number_form([by_id])[0]
  assert by_number.entry_link_type == f"{_NUMBER_LINK_TYPES}/synonym"

  assert _map_links([by_id, by_number]) == _map_links([by_id])
  assert _map_links([by_number, by_id]) == _map_links([by_id])


def test_one_link_name_with_two_different_types_is_still_a_conflict():
  links = [
      _link("x", _SYNONYM, _ref("ltv"), _ref("clv-2024")),
      _link(
          "x", f"{_NUMBER_LINK_TYPES}/related", _ref("ltv"), _ref("clv-2024")
      ),
  ]
  with pytest.raises(ValueError, match="Conflicting records"):
    _map_links(links)


@pytest.mark.parametrize(
    "link_type",
    [
        # A custom type that reuses a system type's ID.
        "projects/my-project/locations/global/entryLinkTypes/synonym",
        # Not in the global location.
        "projects/655216118709/locations/us-central1/entryLinkTypes/synonym",
        "projects/dataplex-types/locations/us-central1/entryLinkTypes/synonym",
        # A system type that is not imported.
        f"{_NUMBER_LINK_TYPES}/schema-join",
        # Another project whose number only starts with the same digits.
        "projects/6552161187091/locations/global/entryLinkTypes/synonym",
        # Not a project resource name.
        "655216118709/locations/global/entryLinkTypes/synonym",
    ],
)
def test_only_the_system_link_types_are_imported(link_type):
  yaml_text, summary = _map_links(
      [_link("s", link_type, _ref("churn"), _ref("ltv"))]
  )

  assert yaml_text == _map_links([])[0]
  assert _summary_line(summary, "Entry links skipped").endswith(": 1")
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 0 synonym, 0 related, 0 definition"
  )


def test_link_records_may_be_mappings():
  link = {
      "name": _link_name("s"),
      "entry_link_type": _SYNONYM,
      "entry_references": [
          {"name": _term_entry("ltv")},
          {"name": _term_entry("clv-2024"), "path": ""},
      ],
  }
  assert (
      _map_links([link])[0]
      == _map_links([_link("s", _SYNONYM, _ref("ltv"), _ref("clv-2024"))])[0]
  )


def test_alt_labels_skip_blank_and_equal_display_names():
  terms = [
      _term("a", display_name="Revenue"),
      _term("b", display_name="Revenue"),
      _term("c"),
      _term("d", display_name="Turnover"),
  ]
  links = [
      _link("ab", _SYNONYM, _ref("a"), _ref("b")),
      _link("cd", _SYNONYM, _ref("c"), _ref("d")),
  ]
  ontology = load_ontology_from_string(_map_links(links, terms=terms)[0])

  for name in ("term_a", "term_b", "term_d"):
    assert "skos:altLabel" not in _entity(ontology, name).annotations
  assert _entity(ontology, "term_c").annotations["skos:altLabel"] == "Turnover"
  assert [r for r in _relationships(ontology) if r[0] != "skos_broader"] == [
      ("skos_exactMatch", "term_a", "term_b"),
      ("skos_exactMatch", "term_c", "term_d"),
  ]


def test_several_synonyms_give_a_sorted_alt_label_list():
  terms = [
      _term("customer", display_name="Customer"),
      _term("client", display_name="Client"),
      _term("buyer", display_name="Buyer"),
  ]
  links = [
      _link("s1", _SYNONYM, _ref("customer"), _ref("client")),
      _link("s2", _SYNONYM, _ref("buyer"), _ref("customer")),
  ]
  yaml_text, _ = _map_links(links, terms=terms)

  assert (
      "      skos:altLabel:\n"
      "        - Buyer\n"
      "        - Client\n"
      "      skos:inScheme:"
  ) in yaml_text
  customer = _entity(load_ontology_from_string(yaml_text), "term_customer")
  assert customer.annotations["skos:altLabel"] == ["Buyer", "Client"]


@pytest.mark.parametrize("value", _TRICKY_STRINGS)
def test_tricky_link_values_round_trip_in_lists(value):
  terms = [
      _term("customer", display_name="Customer"),
      _term("client", display_name=value),
      _term("buyer", display_name="Buyer"),
  ]
  links = [
      _link("s1", _SYNONYM, _ref("customer"), _ref("client")),
      _link("s2", _SYNONYM, _ref("customer"), _ref("buyer")),
      _link("d1", _DEFINITION, _asset("orders", value), _ref("customer")),
      _link("d2", _DEFINITION, _asset("visits"), _ref("customer")),
  ]
  customer = _entity(
      load_ontology_from_string(_map_links(links, terms=terms)[0]),
      "term_customer",
  )

  assert customer.annotations["skos:altLabel"] == sorted(["Buyer", value])
  assert customer.annotations["dataplex:defined_assets"] == sorted(
      [f"{_BQ_TABLES}/orders#{value}", f"{_BQ_TABLES}/visits"]
  )


@pytest.mark.parametrize(
    "include_links, include_definitions, kinds, skipped",
    [
        (True, False, "2 synonym, 2 related", 3),
        (False, True, "2 definition", 4),
    ],
)
def test_each_flag_imports_only_its_link_types(
    include_links, include_definitions, kinds, skipped
):
  yaml_text, summary = _map_links(
      include_links=include_links, include_definitions=include_definitions
  )
  ontology = load_ontology_from_string(yaml_text)
  link_keys = {
      key
      for entity in ontology.entities
      for key in entity.annotations
      if key
      in (
          "skos:altLabel",
          "skos:exactMatch",
          "skos:relatedMatch",
          "dataplex:defined_assets",
          "dataplex:redacted_entry_links",
      )
  }
  link_relationships = {
      name for name, _, _ in _relationships(ontology) if name != "skos_broader"
  }

  assert _summary_line(summary, "Entry links imported") == (
      f"Entry links imported: {kinds}"
  )
  assert _summary_line(summary, "Entry links skipped").endswith(f": {skipped}")
  if include_links:
    assert link_keys == {
        "skos:altLabel",
        "skos:exactMatch",
        "skos:relatedMatch",
    }
    assert link_relationships == {"skos_exactMatch", "skos_related"}
  else:
    assert link_keys == {
        "dataplex:defined_assets",
        "dataplex:redacted_entry_links",
    }
    assert link_relationships == set()


def test_links_without_a_flag_are_all_skipped():
  yaml_text, summary = _map_links(
      include_links=False, include_definitions=False
  )

  assert yaml_text == _map_links([])[0]
  assert "Entry links imported" not in summary
  assert _summary_line(summary, "Entry links skipped").endswith(": 7")


def test_link_flags_without_links_change_only_the_summary():
  yaml_text, summary = map_dataplex_glossary(
      _retail_glossary(),
      _retail_categories(),
      _retail_terms(),
      include_links=True,
      include_definitions=True,
  )

  assert yaml_text == _RETAIL_EXPECTED_YAML
  assert summary == _RETAIL_EXPECTED_SUMMARY.replace(
      "skos_broader\n",
      "skos_broader\nEntry links imported: 0 synonym, 0 related, 0 definition\n",
  )


def test_link_locations_are_listed_after_the_link_counts():
  yaml_text, summary = _map_links(link_locations=["us", "global", "us"])

  assert yaml_text == _LINKS_EXPECTED_YAML
  # Sorted, each once, right after the imported link counts.
  assert summary.splitlines()[5:7] == [
      "Entry links imported: 2 synonym, 2 related, 2 definition",
      "Entry link locations searched: global, us",
  ]
  assert summary == _with_link_locations(
      _LINKS_EXPECTED_SUMMARY, "global", "us"
  )


@pytest.mark.parametrize("link_locations", [None, [], ()])
def test_without_link_locations_the_summary_lists_none(link_locations):
  assert _map_links(link_locations=link_locations) == (
      _LINKS_EXPECTED_YAML,
      _LINKS_EXPECTED_SUMMARY,
  )


def test_link_locations_without_a_link_flag_change_nothing():
  plain = _map_links([], include_links=False, include_definitions=False)

  assert plain == _map_links(
      [], include_links=False, include_definitions=False, link_locations=["us"]
  )
  assert "Entry link" not in plain[1]


def test_repeated_link_records_are_imported_once():
  link = _link("s", _SYNONYM, _ref("clv-2024"), _ref("ltv"))
  reversed_link = _link("s", _SYNONYM, _ref("ltv"), _ref("clv-2024"))
  yaml_text, summary = _map_links([link, reversed_link, link])

  assert yaml_text == _map_links([link])[0]
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 1 synonym, 0 related, 0 definition"
  )
  assert "skipped" not in summary


@pytest.mark.parametrize(
    "conflict",
    [
        _link("s", _SYNONYM, _ref("clv-2024"), _ref("churn")),
        _link("s", _RELATED, _ref("clv-2024"), _ref("ltv")),
        _link("s", _SYNONYM, _ref("clv-2024"), _ref("ltv"), _ref("churn")),
        _link("s", _SYNONYM, _ref("clv-2024"), FakeEntryReference("")),
    ],
    ids=["references", "type", "reference_count", "blank_reference_name"],
)
@pytest.mark.parametrize(
    "conflict_first", [False, True], ids=["link_first", "conflict_first"]
)
def test_conflicting_link_records_are_rejected(conflict, conflict_first):
  link = _link("s", _SYNONYM, _ref("clv-2024"), _ref("ltv"))
  records = [conflict, link] if conflict_first else [link, conflict]

  with pytest.raises(ValueError, match="Conflicting records for entry link"):
    _map_links(records)


def test_link_ends_pair_with_the_verified_project_alias():
  by_number = _GLOSSARY_BY_NUMBER
  link = _link("s", _SYNONYM, _ref("clv-2024"), _ref("ltv", by_number))

  paired_yaml, paired_summary = _map_links(
      [link], project_alias=_PROJECT_NUMBER
  )
  unpaired_yaml, unpaired_summary = _map_links([link])
  paired = load_ontology_from_string(paired_yaml)
  unpaired = load_ontology_from_string(unpaired_yaml)

  assert ("skos_exactMatch", "term_clv_2024", "term_ltv") in _relationships(
      paired
  )
  assert "unverified project" not in paired_summary
  assert _entity(unpaired, "term_clv_2024").annotations["skos:exactMatch"] == (
      _term_name("ltv", by_number)
  )
  assert _summary_line(unpaired_summary, "Entry link ends naming") == (
      "Entry link ends naming this glossary under an unverified project ID "
      "or number (if it is the same project, import the glossary by that "
      "form to pair them): 1"
  )


def test_link_mapping_is_order_independent():
  outputs = set()
  for seed in range(10):
    rng = random.Random(seed)
    links = []
    for link in _retail_links():
      references = list(link.entry_references)
      rng.shuffle(references)
      links.append(dataclasses.replace(link, entry_references=references))
    links += [dataclasses.replace(rng.choice(links)) for _ in range(3)]
    rng.shuffle(links)
    terms = _links_terms()
    rng.shuffle(terms)
    outputs.add(
        map_dataplex_glossary(
            _retail_glossary(),
            _retail_categories(),
            terms,
            entry_links=links,
            include_links=True,
            include_definitions=True,
        )
    )

  assert outputs == {(_LINKS_EXPECTED_YAML, _LINKS_EXPECTED_SUMMARY)}


# --------------------------------------------------------------------- #
# import_dataplex_glossary: entry-link lookups                           #
# --------------------------------------------------------------------- #


def test_import_looks_up_every_term_once_in_name_order():
  catalog = FakeCatalogClient(_retail_links())
  client = _links_glossary_client()

  result = import_dataplex_glossary(
      _GLOSSARY,
      include_links=True,
      include_definitions=True,
      glossary_client=client,
      catalog_client=catalog,
  )

  assert result == (_LINKS_EXPECTED_YAML, _LINKS_IMPORT_SUMMARY)
  assert catalog.calls == [
      _lookup("churn"),
      _lookup("clv-2024"),
      _lookup("ltv"),
      _lookup("retention"),
  ]
  assert [method for method, _ in client.calls] == [
      "get_glossary",
      "list_glossary_categories",
      "list_glossary_terms",
  ]


def test_import_summary_lists_the_glossary_location_by_default():
  _, summary = import_dataplex_glossary(
      _GLOSSARY,
      include_links=True,
      include_definitions=True,
      glossary_client=_links_glossary_client(),
      catalog_client=FakeCatalogClient(_retail_links()),
  )

  assert summary.splitlines()[5:7] == [
      "Entry links imported: 2 synonym, 2 related, 2 definition",
      "Entry link locations searched: us-central1",
  ]


def test_import_reads_links_that_the_service_names_by_project_number():
  catalog = FakeCatalogClient(_in_number_form(_retail_links()))

  result = import_dataplex_glossary(
      _GLOSSARY,
      include_links=True,
      include_definitions=True,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
  )

  assert result == (_LINKS_EXPECTED_YAML, _LINKS_IMPORT_SUMMARY)
  # The lookups still filter on the documented project ID form.
  assert catalog.calls == [
      _lookup("churn"),
      _lookup("clv-2024"),
      _lookup("ltv"),
      _lookup("retention"),
  ]


@pytest.mark.parametrize(
    "flags, link_types",
    [
        ({"include_links": True}, [_SYNONYM, _RELATED]),
        ({"include_definitions": True}, [_DEFINITION]),
        ({"include_links": True, "include_definitions": True}, _ALL_LINK_TYPES),
    ],
    ids=["links", "definitions", "both"],
)
def test_import_requests_only_the_selected_link_types(flags, link_types):
  catalog = FakeCatalogClient(_retail_links())

  yaml_text, summary = import_dataplex_glossary(
      _GLOSSARY,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
      **flags,
  )

  assert [call["entry_link_types"] for call in catalog.calls] == [
      link_types
  ] * 4
  assert (yaml_text, summary) == _map_links(
      include_links=flags.get("include_links", False),
      include_definitions=flags.get("include_definitions", False),
      links=[l for l in _retail_links() if l.entry_link_type in link_types],
      link_locations=[_LOCATION],
  )
  assert "Entry links skipped" not in summary


def test_import_without_link_flags_makes_no_lookup(monkeypatch):
  def _unexpected():
    raise AssertionError("no catalog client may be built without link flags")

  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)
  catalog = FakeCatalogClient(_retail_links())

  result = import_dataplex_glossary(
      _GLOSSARY,
      max_links_per_term=1,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
  )

  assert catalog.calls == []
  assert result == map_dataplex_glossary(
      _retail_glossary(), _retail_categories(), _links_terms()
  )
  assert "Entry links" not in result[1]


def _definitions(term_id: str, count: int) -> list[FakeEntryLink]:
  return [
      _link(
          f"def-{term_id}-{i:03d}",
          _DEFINITION,
          _asset(f"t{i:03d}"),
          _ref(term_id),
      )
      for i in range(count)
  ]


@pytest.mark.parametrize(
    "count, limit, page_size, pages",
    [
        (0, 100, 10, 1),
        (3, 3, 4, 1),
        (10, 10, 10, 1),
        (25, 25, 10, 3),
        (25, 100, 10, 3),
        (1, 1, 2, 1),
    ],
)
def test_lookups_page_at_most_10_links_at_a_time(
    count, limit, page_size, pages
):
  catalog = FakeCatalogClient(_definitions("ltv", count))

  yaml_text, summary = import_dataplex_glossary(
      _GLOSSARY,
      include_definitions=True,
      max_links_per_term=limit,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
  )

  ltv_calls = [c for c in catalog.calls if c["entry"] == _term_entry("ltv")]
  assert [c["page_size"] for c in catalog.calls] == [page_size] * len(
      catalog.calls
  )
  assert len(ltv_calls) == pages
  # The API requires every other field of a paged request to match.
  assert [c.get("page_token") for c in ltv_calls] == [None] + [
      str(page_size * i) for i in range(1, pages)
  ]
  assets = _entity(load_ontology_from_string(yaml_text), "term_ltv").annotations
  expected = sorted(f"{_BQ_TABLES}/t{i:03d}" for i in range(count))
  if count:
    assert assets["dataplex:defined_assets"] == (
        expected if count > 1 else expected[0]
    )
  assert _summary_line(summary, "Entry links imported") == (
      f"Entry links imported: {count} definition"
  )


@pytest.mark.parametrize(
    "count, limit, page_size, pages",
    [
        (4, 3, 4, 1),
        (11, 10, 10, 2),
        (40, 25, 10, 3),
        (500, 1, 2, 1),
    ],
)
def test_more_links_than_the_limit_fail_the_import(
    count, limit, page_size, pages
):
  catalog = FakeCatalogClient(_definitions("ltv", count))

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        max_links_per_term=limit,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  assert str(info.value) == (
      f"Dataplex LookupEntryLinks found more than {limit} entry links for "
      f"term {_term_name('ltv')!r} in location {_LOCATION!r}, the limit per "
      "term and location (max_links_per_term, --max-links-per-term), so its "
      "links would be incomplete; refusing to emit a partial ontology. Raise "
      "the limit to import them all."
  )
  # Terms are looked up in name order, and reading stops at the first page
  # holding the link past the limit.
  assert [c["entry"] for c in catalog.calls] == [
      _term_entry("churn"),
      _term_entry("clv-2024"),
  ] + [_term_entry("ltv")] * pages
  assert {c["page_size"] for c in catalog.calls} == {page_size}


def test_raw_lookup_responses_are_followed_by_their_page_token():
  links = _retail_links() + _definitions("ltv", 23)
  pager = FakeCatalogClient(links)
  raw = FakeCatalogClient(links, raw_responses=True)
  outputs = [
      import_dataplex_glossary(
          _GLOSSARY,
          include_links=True,
          include_definitions=True,
          glossary_client=_links_glossary_client(),
          catalog_client=catalog,
      )
      for catalog in (pager, raw)
  ]

  assert outputs[0] == outputs[1]
  assert raw.calls == pager.calls
  assert [c.get("page_token") for c in raw.calls if "ltv" in c["entry"]] == [
      None,
      "10",
      "20",
  ]


class _ListCatalogClient:
  """Returns the links of a lookup as a plain list (or anything given)."""

  def __init__(self, result) -> None:
    self.result = result
    self.calls: list[dict] = []

  def lookup_entry_links(self, request=None, **kwargs):
    self.calls.append(request)
    return self.result(request) if callable(self.result) else self.result


def test_plain_link_lists_are_read_as_one_page():
  links = _retail_links()
  catalog = _ListCatalogClient(
      lambda request: [
          link
          for link in links
          if any(ref.name == request["entry"] for ref in link.entry_references)
      ]
  )

  result = import_dataplex_glossary(
      _GLOSSARY,
      include_links=True,
      include_definitions=True,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
  )

  assert result == (_LINKS_EXPECTED_YAML, _LINKS_IMPORT_SUMMARY)
  assert len(catalog.calls) == 4


def test_a_plain_link_list_is_read_only_up_to_the_limit():
  read = []

  def links(request):
    for link in _definitions("ltv", 50):
      read.append(link)
      yield link

  catalog = _ListCatalogClient(
      lambda request: links(request)
      if request["entry"] == _term_entry("ltv")
      else []
  )

  with pytest.raises(DataplexImportError, match="more than 5 entry links"):
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        max_links_per_term=5,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )
  assert len(read) == 6


class _PagesPager:
  """A pager-shaped result whose ``pages`` is whatever it is given."""

  def __init__(self, pages) -> None:
    self.pages = pages


class _RepeatingPageClient:
  """Serves one page, always with the same ``next_page_token``: as a
  GAPIC-style pager, whose ``pages`` requests the next page only when
  advanced, or with ``raw_responses`` as one response per call. A third
  request would follow the repeated token again, which never ends, so it
  fails instead."""

  def __init__(self, links=(), *, raw_responses: bool = False) -> None:
    self.links = list(links)
    self.raw_responses = raw_responses
    self.calls: list[dict] = []

  def fetch(self, request):
    self.calls.append(copy.deepcopy(dict(request)))
    if len(self.calls) > 2:
      raise AssertionError("the repeated page token was requested again")
    return FakeLinksResponse(list(self.links), "same-token")

  def lookup_entry_links(self, request=None, **kwargs):
    response = self.fetch(request)
    if self.raw_responses:
      return response
    return FakeLinksPager(self, request, response)


@pytest.mark.parametrize(
    "catalog, problem",
    [
        (_ListCatalogClient(_PagesPager(17)), "pages that cannot be iterated"),
        (
            _ListCatalogClient(_PagesPager([FakeLinksResponse(), object()])),
            "page object without 'entry_links'",
        ),
        (
            _ListCatalogClient(_PagesPager([FakeLinksResponse(entry_links=7)])),
            "not a collection of items",
        ),
        (_RepeatingPageClient(), "the same page token twice"),
        (
            _RepeatingPageClient(raw_responses=True),
            "the same page token twice",
        ),
        (_ListCatalogClient(None), "not a collection of items"),
        (_ListCatalogClient({"entry_links": []}), "not a collection of items"),
        (_ListCatalogClient("links"), "not a collection of items"),
    ],
    ids=[
        "pages_not_iterable",
        "page_without_entry_links",
        "entry_links_not_a_collection",
        "repeated_token_pager",
        "repeated_token_raw",
        "none",
        "mapping",
        "string",
    ],
)
def test_unreadable_lookup_results_fail_the_import(catalog, problem):
  with pytest.raises(DataplexImportError, match=problem) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )
  assert str(info.value).startswith(_lookup_failure("churn"))


def _pager_of(page):
  return _ListCatalogClient(_PagesPager([page]))


def _raw(page):
  return _ListCatalogClient(page)


_MALFORMED_PAGE_TOKENS = [b"more", 7, ["more"], 0, False, b""]


@pytest.mark.parametrize("wrap", [_pager_of, _raw], ids=["pager", "raw"])
@pytest.mark.parametrize(
    "entry_links", _FALSY_NON_COLLECTIONS, ids=lambda v: repr(v)
)
def test_falsy_non_collection_entry_links_fail_the_import(wrap, entry_links):
  """A page's ``entry_links`` that is present but not a collection fails
  the lookup, even when it is falsy: it is not read as an empty page."""
  catalog = wrap(FakeLinksResponse(entry_links=entry_links))

  with pytest.raises(DataplexImportError, match="not a collection of items"):
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )


@pytest.mark.parametrize("wrap", [_pager_of, _raw], ids=["pager", "raw"])
@pytest.mark.parametrize("token", _MALFORMED_PAGE_TOKENS, ids=repr)
def test_non_string_page_tokens_fail_the_import(wrap, token):
  """A ``next_page_token`` that is set but not a string fails the lookup
  instead of being read as the last page."""
  catalog = wrap(FakeLinksResponse(entry_links=[], next_page_token=token))

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )
  assert str(info.value) == (
      f"{_lookup_failure('churn')} returned a page token that is not a "
      f"string ({type(token).__name__}); refusing to emit a partial "
      "ontology."
  )


@pytest.mark.parametrize(
    "first_page_size, token",
    [
        (0, "unfollowed-token"),
        (5, "unfollowed-token"),
        (10, "unfollowed-token"),
        (5, "   "),
    ],
    ids=["one_page", "two_pages", "empty_final_page", "whitespace_token"],
)
def test_pager_ending_with_a_next_page_token_fails_the_import(
    first_page_size, token
):
  links = _definitions("churn", 10)
  pages = [FakeLinksResponse(links[first_page_size:], token)]
  if first_page_size:
    pages.insert(0, FakeLinksResponse(links[:first_page_size], "page-2"))
  catalog = _ListCatalogClient(
      lambda request: _PagesPager(pages)
      if request["entry"] == _term_entry("churn")
      else _PagesPager([FakeLinksResponse()])
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        max_links_per_term=10,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  assert str(info.value) == (
      f"{_lookup_failure('churn')} pager ended with a non-empty next page "
      "token; refusing to emit a partial ontology."
  )


@pytest.mark.parametrize(
    "token",
    ["", None, mock.sentinel.absent, "p2", *_MALFORMED_PAGE_TOKENS],
    ids=repr,
)
def test_entry_link_pager_without_pages_checks_its_token(token):
  pager = _PagesPager([])
  if token is not mock.sentinel.absent:
    pager.next_page_token = token
  catalog = _ListCatalogClient(
      lambda request: pager
      if request["entry"] == _term_entry("churn")
      else _PagesPager([FakeLinksResponse()])
  )

  def run():
    return import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  if token in ("", None, mock.sentinel.absent):
    run()
    return
  with pytest.raises(DataplexImportError) as info:
    run()
  if isinstance(token, str):
    problem = "pager ended with a non-empty next page token"
  else:
    problem = (
        "returned a page token that is not a string "
        f"({type(token).__name__})"
    )
  assert str(info.value) == (
      f"{_lookup_failure('churn')} {problem}; refusing to emit a partial "
      "ontology."
  )


def test_entry_link_read_limit_stops_before_pager_exhaustion():
  links = _definitions("churn", 11)
  pulls = []

  def pages():
    pulls.append(1)
    yield FakeLinksResponse(links[:10], "page-2")
    pulls.append(2)
    yield FakeLinksResponse(links[10:])

  catalog = _ListCatalogClient(_PagesPager(pages()))
  request = _lookup("churn", [_DEFINITION])

  assert importer._read_entry_links(catalog, request, limit=9) == links[:9]
  assert pulls == [1]


@pytest.mark.parametrize(
    "response",
    [
        FakeLinksResponse(),
        FakeLinksResponse(entry_links=[], next_page_token=None),  # type: ignore[arg-type]
        types.SimpleNamespace(entry_links=[]),
    ],
    ids=["empty", "none", "absent"],
)
@pytest.mark.parametrize("wrap", [_pager_of, _raw], ids=["pager", "raw"])
def test_a_page_without_a_token_or_with_none_is_the_last_page(wrap, response):
  """An unset token (``None``, as a plain mapping reads a missing key) or a
  response with no ``next_page_token`` attribute at all is the last page,
  like an empty one."""
  catalog = wrap(response)

  import_dataplex_glossary(
      _GLOSSARY,
      include_links=True,
      glossary_client=_links_glossary_client(),
      catalog_client=catalog,
  )
  assert catalog.calls
  assert not any("page_token" in call for call in catalog.calls)


@pytest.mark.parametrize("raw_responses", [False, True], ids=["pager", "raw"])
def test_an_empty_page_with_a_token_is_followed_to_the_next_page(
    raw_responses,
):
  """An empty page that still has a ``next_page_token`` is not the last
  page: the links on the page after it are read."""
  links = _definitions("churn", 2)
  first_page = FakeLinksResponse(entry_links=[], next_page_token="page-2")
  second_page = FakeLinksResponse(links)

  def lookup(request):
    if request["entry"] != _term_entry("churn"):
      return FakeLinksResponse() if raw_responses else _PagesPager([])
    if not raw_responses:
      return _PagesPager([first_page, second_page])
    return second_page if "page_token" in request else first_page

  result = import_dataplex_glossary(
      _GLOSSARY,
      include_definitions=True,
      glossary_client=_links_glossary_client(),
      catalog_client=_ListCatalogClient(lookup),
  )

  assert result == _map_links(
      include_links=False,
      include_definitions=True,
      links=links,
      link_locations=[_LOCATION],
  )


_MALFORMED_SECOND_PAGES = [
    (
        FakeLinksResponse(entry_links=None),  # type: ignore[arg-type]
        "not a collection of items",
    ),
    (
        FakeLinksResponse(entry_links=[], next_page_token=7),  # type: ignore[arg-type]
        "page token that is not a string",
    ),
]


@pytest.mark.parametrize("raw_responses", [False, True], ids=["pager", "raw"])
@pytest.mark.parametrize(
    "second_page, problem",
    _MALFORMED_SECOND_PAGES,
    ids=["entry_links_none", "token_not_a_string"],
)
def test_a_malformed_page_after_a_valid_one_fails_the_import(
    raw_responses, second_page, problem
):
  """A malformed page fails the import even after a valid page of links
  has been read: the links of the first page are not emitted as a
  partial ontology."""
  first_page = FakeLinksResponse(_definitions("churn", 2), "page-2")
  served: list[dict] = []

  def lookup(request):
    served.append(dict(request))
    if request["entry"] != _term_entry("churn"):
      return FakeLinksResponse() if raw_responses else _PagesPager([])
    if not raw_responses:
      return _PagesPager([first_page, second_page])
    return second_page if "page_token" in request else first_page

  with pytest.raises(DataplexImportError, match=problem):
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        glossary_client=_links_glossary_client(),
        catalog_client=_ListCatalogClient(lookup),
    )
  churn = [r for r in served if r["entry"] == _term_entry("churn")]
  if raw_responses:
    assert [r.get("page_token") for r in churn] == [None, "page-2"]


@pytest.mark.parametrize("raw_responses", [False, True], ids=["pager", "raw"])
@pytest.mark.parametrize(
    "count", [0, 1, 10], ids=["empty_pages", "one_link", "full_pages"]
)
def test_a_repeated_page_token_fails_before_it_is_requested_again(
    raw_responses, count
):
  """A GAPIC pager follows ``next_page_token`` for as long as it is set,
  so a repeated token is caught as its page arrives: an empty page never
  reaches the limit, and a full one is not taken for more links than the
  limit."""
  catalog = _RepeatingPageClient(
      _definitions("churn", count), raw_responses=raw_responses
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        max_links_per_term=10,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  assert str(info.value) == (
      f"{_lookup_failure('churn')} returned the same page token twice; "
      "refusing to emit a partial ontology."
  )
  # The first term's lookup fails on its second page, the one that
  # repeats the token, and the token is not requested a third time.
  assert catalog.calls == [
      _lookup("churn", [_DEFINITION]),
      _lookup("churn", [_DEFINITION], page_token="same-token"),
  ]


def test_lookup_errors_are_wrapped_with_the_iam_hint():
  denied = PermissionDenied(
      "403 Permission 'dataplex.entryLinks.lookup' denied"
  )
  catalog = FakeCatalogClient(
      _retail_links(), errors={_term_entry("clv-2024"): denied}
  )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  assert str(info.value).startswith(
      f"{_lookup_failure('clv-2024')} failed: PermissionDenied: 403"
  )
  assert "roles/dataplex.catalogViewer" in str(info.value)
  assert info.value.__cause__ is denied


def test_errors_raised_while_paging_lookups_are_wrapped():
  class FlakyCatalogClient(FakeCatalogClient):

    def fetch(self, request):
      if request.get("page_token"):
        raise ConnectionError("connection reset")
      return super().fetch(request)

  catalog = FlakyCatalogClient(_definitions("ltv", 12))

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )
  assert str(info.value) == (
      f"{_lookup_failure('ltv')} failed: ConnectionError: connection reset"
  )
  # The page token is not part of the message.
  assert "page_token" not in str(info.value)


def test_lookup_failures_name_the_term_and_the_location_searched():
  """A client failure in the second location searched names that
  location and the term, and keeps the client's exception as the cause."""
  reset = ConnectionError("connection reset")

  def result(request):
    if request["name"].endswith(f"/locations/{_LOCATION}"):
      raise reset
    return []

  catalog = _ListCatalogClient(result)

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        link_locations=["us", _LOCATION],
        glossary_client=_links_glossary_client(),
        catalog_client=catalog,
    )

  assert str(info.value) == (
      f"{_lookup_failure('churn', _LOCATION)} failed: "
      "ConnectionError: connection reset"
  )
  assert info.value.__cause__ is reset
  assert [call["name"].rsplit("/", 1)[-1] for call in catalog.calls] == [
      "us",
      _LOCATION,
  ]


def test_unreadable_lookup_pages_name_the_term_and_the_location_searched():
  def result(request):
    if request["name"].endswith("/locations/us"):
      return FakeLinksResponse(entry_links=7)
    return []

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        link_locations=["us", _LOCATION],
        glossary_client=_links_glossary_client(),
        catalog_client=_ListCatalogClient(result),
    )

  assert str(info.value) == (
      f"{_lookup_failure('churn', 'us')} returned a page whose "
      "'entry_links' is not a collection of items; refusing to emit a "
      "partial ontology."
  )
  assert isinstance(info.value.__cause__, DataplexImportError)


@pytest.mark.parametrize(
    "kind, collection",
    [("category", "categories"), ("term", "terms")],
)
def test_invalid_records_fail_before_any_lookup(kind, collection):
  catalog = FakeCatalogClient(_retail_links())
  stray = FakeConcept(name=f"{_OTHER_GLOSSARY}/{collection}/stray")
  records = {
      "categories": _retail_categories(),
      "terms": _links_terms(),
  }
  records[collection] = records[collection] + [stray]
  client = FakeGlossaryClient(glossary=_retail_glossary(), **records)

  with pytest.raises(
      ValueError, match=f"Glossary {kind} .* does not belong to glossary"
  ):
    import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        glossary_client=client,
        catalog_client=catalog,
    )
  assert catalog.calls == []


def test_lookups_use_the_canonical_glossary_name():
  """A request by project ID answered by project number looks every term
  up under the number, and link ends in either form pair."""
  requested = _glossary_in("project-a")
  returned = _glossary_in(_PROJECT_NUMBER)
  link = _link("s", _SYNONYM, _ref("a", returned), _ref("b", requested))
  catalog = FakeCatalogClient([link])
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=returned),
      terms=[
          FakeConcept(name=_term_name("a", returned), parent=returned),
          FakeConcept(name=_term_name("b", requested), parent=returned),
      ],
  )

  yaml_text, _ = import_dataplex_glossary(
      requested,
      include_links=True,
      glossary_client=client,
      catalog_client=catalog,
  )

  location = f"projects/{_PROJECT_NUMBER}/locations/{_LOCATION}"
  assert [(c["name"], c["entry"]) for c in catalog.calls] == [
      (location, _term_entry("a", returned)),
      (location, _term_entry("b", returned)),
  ]
  assert _relationships(load_ontology_from_string(yaml_text)) == [
      ("skos_exactMatch", "term_a", "term_b")
  ]


def test_shuffled_link_responses_give_byte_identical_output():
  outputs = set()
  fingerprints = set()
  for seed in range(10):
    rng = random.Random(seed)
    links = _retail_links()
    rng.shuffle(links)
    catalog = FakeCatalogClient(links, raw_responses=bool(seed % 2))
    client = FakeGlossaryClient(
        glossary=_retail_glossary(),
        category_pages=_shuffled_repeated_pages(_retail_categories(), rng),
        term_pages=_shuffled_repeated_pages(_links_terms(), rng),
    )
    yaml_text, _ = import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        include_definitions=True,
        max_links_per_term=rng.randint(4, 30),
        glossary_client=client,
        catalog_client=catalog,
    )
    ontology = load_ontology_from_string(yaml_text)
    outputs.add(yaml_text)
    fingerprints.add(
        compile_fingerprint(
            fingerprint_model(ontology),
            fingerprint_model(_binding_for(ontology)),
            _COMPILER_VERSION,
        )
    )

  assert outputs == {_LINKS_EXPECTED_YAML}
  assert len(fingerprints) == 1


@pytest.mark.parametrize(
    "max_links_per_term", [0, -1, True, False, 1.5, "10", None]
)
def test_max_links_per_term_must_be_a_positive_integer(
    monkeypatch, max_links_per_term
):
  def _unexpected():
    raise AssertionError("no client may be built for invalid arguments")

  monkeypatch.setattr(importer, "_create_default_glossary_client", _unexpected)
  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)

  with pytest.raises(ValueError, match="max_links_per_term must be a positive"):
    validate_import_arguments(_GLOSSARY, max_links_per_term=max_links_per_term)
  with pytest.raises(ValueError, match="max_links_per_term must be a positive"):
    import_dataplex_glossary(
        _GLOSSARY, include_links=True, max_links_per_term=max_links_per_term
    )


def test_max_links_per_term_accepts_any_positive_integer():
  validate_import_arguments(_GLOSSARY, max_links_per_term=1)
  validate_import_arguments(_GLOSSARY, max_links_per_term=10**6)


# --------------------------------------------------------------------- #
# import_dataplex_glossary: lookup locations                             #
# --------------------------------------------------------------------- #

# A global glossary whose links are stored in three locations: a synonym
# between two of its terms in global, a definition from a BigQuery table
# in the us multi-region, and a related link created from a term of a
# glossary in europe-west1.
_GLOBAL_GLOSSARY = (
    f"projects/{_PROJECT}/locations/global/glossaries/{_GLOSSARY_ID}"
)
_EU_GLOSSARY = f"projects/{_PROJECT}/locations/europe-west1/glossaries/finance"
_US_TABLES = (
    f"projects/{_PROJECT}/locations/us/entryGroups/@bigquery/entries/"
    f"bigquery.googleapis.com/projects/{_PROJECT}/datasets/sales/tables"
)
_GLOBAL_TERM_IDS = ("churn", "clv", "ltv")


def _global_terms() -> list[FakeConcept]:
  return [
      FakeConcept(
          name=_term_name(term_id, _GLOBAL_GLOSSARY),
          parent=_GLOBAL_GLOSSARY,
          display_name=display_name,
      )
      for term_id, display_name in zip(
          _GLOBAL_TERM_IDS,
          ("Churn", "Customer Lifetime Value", "Lifetime Value"),
      )
  ]


def _global_glossary_client() -> FakeGlossaryClient:
  return FakeGlossaryClient(
      glossary=FakeGlossary(name=_GLOBAL_GLOSSARY), terms=_global_terms()
  )


def _global_links() -> list[FakeEntryLink]:
  return [
      FakeEntryLink(
          _link_name("syn-clv-ltv", "global"),
          _SYNONYM,
          [_ref("clv", _GLOBAL_GLOSSARY), _ref("ltv", _GLOBAL_GLOSSARY)],
      ),
      FakeEntryLink(
          _link_name("def-orders-clv", "us"),
          _DEFINITION,
          [
              FakeEntryReference(f"{_US_TABLES}/orders", "Schema.clv"),
              _ref("clv", _GLOBAL_GLOSSARY),
          ],
      ),
      FakeEntryLink(
          _link_name("rel-attrition-churn", "europe-west1"),
          _RELATED,
          [_ref("attrition", _EU_GLOSSARY), _ref("churn", _GLOBAL_GLOSSARY)],
      ),
  ]


def _global_lookups(
    *locations: str, link_types=None, page_size: int = 10
) -> list[dict]:
  """The requests for every term of the global glossary, in each of
  ``locations``; a term's own entry is always in global."""
  return [
      {
          "name": f"projects/{_PROJECT}/locations/{location}",
          "entry": _term_entry(term_id, _GLOBAL_GLOSSARY),
          "entry_link_types": list(link_types or _ALL_LINK_TYPES),
          "page_size": page_size,
      }
      for term_id in _GLOBAL_TERM_IDS
      for location in locations
  ]


def _import_global(**kwargs):
  """Import the global glossary with both link flags; returns the result
  and the lookups made."""
  catalog = FakeCatalogClient(_global_links())
  result = import_dataplex_glossary(
      _GLOBAL_GLOSSARY,
      include_links=True,
      include_definitions=True,
      glossary_client=_global_glossary_client(),
      catalog_client=catalog,
      **kwargs,
  )
  return result, catalog.calls


def _map_global(**kwargs):
  return map_dataplex_glossary(
      FakeGlossary(name=_GLOBAL_GLOSSARY),
      [],
      _global_terms(),
      entry_links=_global_links(),
      include_links=True,
      include_definitions=True,
      **kwargs,
  )


def test_lookups_search_only_the_glossary_location_by_default():
  (yaml_text, summary), calls = _import_global()

  assert calls == _global_lookups("global")
  ontology = load_ontology_from_string(yaml_text)
  # Only the synonym is stored in global; nothing shows the other two.
  assert _relationships(ontology) == [
      ("skos_exactMatch", "term_clv", "term_ltv")
  ]
  assert "dataplex:defined_assets" not in (
      _entity(ontology, "term_clv").annotations
  )
  assert "skos:relatedMatch" not in _entity(ontology, "term_churn").annotations
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 1 synonym, 0 related, 0 definition"
  )
  assert _summary_line(summary, "Entry link locations") == (
      "Entry link locations searched: global"
  )


def test_each_link_location_is_searched_once_for_every_term():
  (yaml_text, summary), calls = _import_global(
      link_locations=["us", "global", "europe-west1", "us"]
  )

  # Locations sorted and each once, after the term order.
  assert calls == _global_lookups("europe-west1", "global", "us")
  assert (yaml_text, summary) == _map_global(
      link_locations=["europe-west1", "global", "us"]
  )
  annotations = {
      e.name: e.annotations
      for e in load_ontology_from_string(yaml_text).entities
  }
  assert annotations["term_clv"]["dataplex:defined_assets"] == (
      f"{_US_TABLES}/orders#Schema.clv"
  )
  assert annotations["term_churn"]["skos:relatedMatch"] == _term_name(
      "attrition", _EU_GLOSSARY
  )
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 1 synonym, 1 related, 1 definition"
  )
  assert _summary_line(summary, "Entry link locations") == (
      "Entry link locations searched: europe-west1, global, us"
  )


def test_listed_link_locations_replace_the_glossary_location():
  (_, summary), calls = _import_global(link_locations=("us",))

  assert calls == _global_lookups("us")
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 0 synonym, 0 related, 1 definition"
  )
  assert _summary_line(summary, "Entry link locations") == (
      "Entry link locations searched: us"
  )


@pytest.mark.parametrize("link_locations", [[], ()])
def test_empty_link_locations_mean_the_glossary_location(link_locations):
  assert _import_global(link_locations=link_locations) == _import_global()


def test_link_locations_may_be_any_collection_and_are_read_once():
  expected = _import_global(link_locations=["global", "us"])

  assert _import_global(link_locations=iter(["us", "global"])) == expected
  assert _import_global(link_locations={"us", "global"}) == expected
  assert _import_global(link_locations=("global", "us", "global")) == expected


def test_a_link_returned_in_several_locations_is_imported_once():
  """Were a lookup to return the links stored in other locations too, each
  would come back once per location searched; they are deduplicated by
  name."""
  links = _global_links()
  catalog = _ListCatalogClient(
      lambda request: [
          link
          for link in links
          if any(ref.name == request["entry"] for ref in link.entry_references)
      ]
  )

  result = import_dataplex_glossary(
      _GLOBAL_GLOSSARY,
      include_links=True,
      include_definitions=True,
      link_locations=["global", "us"],
      glossary_client=_global_glossary_client(),
      catalog_client=catalog,
  )

  assert len(catalog.calls) == 6
  assert result == _map_global(link_locations=["global", "us"])
  assert "Entry links skipped" not in result[1]


def test_link_locations_are_searched_in_the_canonical_project():
  requested = _glossary_in("project-a")
  returned = _glossary_in(_PROJECT_NUMBER)
  catalog = FakeCatalogClient()
  client = FakeGlossaryClient(
      glossary=FakeGlossary(name=returned),
      terms=[FakeConcept(name=_term_name("a", returned), parent=returned)],
  )

  import_dataplex_glossary(
      requested,
      include_links=True,
      link_locations=["us", "global"],
      glossary_client=client,
      catalog_client=catalog,
  )

  number_form = f"projects/{_PROJECT_NUMBER}/locations"
  assert [(c["name"], c["entry"]) for c in catalog.calls] == [
      (f"{number_form}/global", _term_entry("a", returned)),
      (f"{number_form}/us", _term_entry("a", returned)),
  ]


def _clv_definitions(location: str, count: int) -> list[FakeEntryLink]:
  return [
      FakeEntryLink(
          _link_name(f"def-{location}-{i}", location),
          _DEFINITION,
          [
              FakeEntryReference(f"{_US_TABLES}/t{i}"),
              _ref("clv", _GLOBAL_GLOSSARY),
          ],
      )
      for i in range(count)
  ]


def test_max_links_per_term_applies_to_each_location_on_its_own():
  links = _clv_definitions("global", 3) + _clv_definitions("us", 3)

  # Six links for clv, but no more than three in either location.
  _, summary = import_dataplex_glossary(
      _GLOBAL_GLOSSARY,
      include_definitions=True,
      max_links_per_term=3,
      link_locations=["global", "us"],
      glossary_client=_global_glossary_client(),
      catalog_client=FakeCatalogClient(links),
  )
  assert _summary_line(summary, "Entry links imported") == (
      "Entry links imported: 6 definition"
  )

  catalog = FakeCatalogClient(links + _clv_definitions("us", 4)[3:])
  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOBAL_GLOSSARY,
        include_definitions=True,
        max_links_per_term=3,
        link_locations=["global", "us"],
        glossary_client=_global_glossary_client(),
        catalog_client=catalog,
    )
  assert str(info.value) == (
      "Dataplex LookupEntryLinks found more than 3 entry links for term "
      f"{_term_name('clv', _GLOBAL_GLOSSARY)!r} in location 'us', the limit "
      "per term and location (max_links_per_term, --max-links-per-term), so "
      "its links would be incomplete; refusing to emit a partial ontology. "
      "Raise the limit to import them all."
  )
  # Reading stops at the lookup over the limit: ltv is never looked up.
  # The page size is the limit plus one.
  expected = _global_lookups(
      "global", "us", link_types=[_DEFINITION], page_size=4
  )
  assert catalog.calls == expected[:4]


def test_link_locations_without_a_link_flag_make_no_lookup(monkeypatch):
  def _unexpected():
    raise AssertionError("no catalog client may be built without link flags")

  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)
  catalog = FakeCatalogClient(_global_links())
  expected = map_dataplex_glossary(
      FakeGlossary(name=_GLOBAL_GLOSSARY), [], _global_terms()
  )

  for kwargs in ({"catalog_client": catalog}, {}):
    result = import_dataplex_glossary(
        _GLOBAL_GLOSSARY,
        link_locations=["us", "europe-west1"],
        glossary_client=_global_glossary_client(),
        **kwargs,
    )
    assert result == expected
  assert catalog.calls == []
  assert "Entry link" not in expected[1]


def test_validate_import_arguments_accepts_link_locations():
  for link_locations in (
      None,
      [],
      ["global"],
      ("global", "us", "us-central1", "europe-west1", "us"),
      iter(["asia-northeast3"]),
  ):
    validate_import_arguments(_GLOSSARY, link_locations=link_locations)


@pytest.mark.parametrize(
    "link_locations",
    [
        "us",
        b"us",
        7,
        ["US"],
        [""],
        [" us"],
        ["us\n"],
        ["us-"],
        ["1us"],
        ["us_central1"],
        ["us/central1"],
        ["projects/demo-project/locations/us"],
        ["global", None],
        ["global", 7],
        [b"us"],
    ],
)
def test_invalid_link_locations_are_rejected_before_any_client(
    monkeypatch, link_locations
):
  def _unexpected():
    raise AssertionError("no client may be built for invalid arguments")

  monkeypatch.setattr(importer, "_create_default_glossary_client", _unexpected)
  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)

  with pytest.raises(ValueError, match="^link_locations must"):
    validate_import_arguments(_GLOSSARY, link_locations=link_locations)
  with pytest.raises(ValueError, match="^link_locations must"):
    import_dataplex_glossary(
        _GLOSSARY, include_links=True, link_locations=link_locations
    )
  with pytest.raises(ValueError, match="^link_locations must"):
    _map_links(link_locations=link_locations)


def test_invalid_link_location_messages_name_the_value():
  with pytest.raises(ValueError) as info:
    validate_import_arguments(_GLOSSARY, link_locations="us")
  assert str(info.value) == (
      "link_locations must be a collection of location IDs, such as "
      "['global', 'us'], got 'us'."
  )
  with pytest.raises(ValueError) as info:
    validate_import_arguments(_GLOSSARY, link_locations=["global", "US"])
  assert str(info.value) == (
      "link_locations must hold location IDs (lowercase letters, digits and "
      "hyphens, starting with a letter and not ending with a hyphen, such "
      "as 'global', 'us' or 'us-central1'), got 'US'."
  )


def _fake_links_dataplex_module(
    glossary_client_cls, catalog_client_cls=None
) -> types.ModuleType:
  module = _fake_dataplex_module(glossary_client_cls)
  if catalog_client_cls is not None:
    module.CatalogServiceClient = catalog_client_cls
  return module


def test_default_catalog_client_is_built_only_for_links(monkeypatch):
  built = []

  class BusinessGlossaryServiceClient(FakeGlossaryClient):

    def __init__(self):
      super().__init__(
          glossary=_retail_glossary(),
          categories=_retail_categories(),
          terms=_links_terms(),
      )

  class CatalogServiceClient(FakeCatalogClient):

    def __init__(self):
      super().__init__(_retail_links())
      built.append(self)

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(
          BusinessGlossaryServiceClient, CatalogServiceClient
      ),
  )

  import_dataplex_glossary(_GLOSSARY)
  assert built == []
  result = import_dataplex_glossary(
      _GLOSSARY, include_links=True, include_definitions=True
  )
  assert result == (_LINKS_EXPECTED_YAML, _LINKS_IMPORT_SUMMARY)
  assert len(built) == 1
  assert len(built[0].calls) == 4


class _CatalogClientWithoutLookups:
  """``CatalogServiceClient`` as google-cloud-dataplex<2.17.0 ships it."""

  def lookup_entry(self, request=None, **kwargs):
    raise AssertionError("not used")


@pytest.mark.parametrize(
    "catalog_client_cls",
    [None, _CatalogClientWithoutLookups],
    ids=["no_catalog_client", "no_lookup_entry_links"],
)
def test_old_sdk_without_lookup_entry_links_needs_2_17(
    monkeypatch, catalog_client_cls
):
  glossary_clients = []

  class BusinessGlossaryServiceClient(FakeGlossaryClient):

    def __init__(self):
      super().__init__(terms=[_term("customer")])
      glossary_clients.append(self)

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(
          BusinessGlossaryServiceClient, catalog_client_cls
      ),
  )

  with pytest.raises(MissingDataplexDependencyError) as info:
    import_dataplex_glossary(_GLOSSARY, include_definitions=True)
  assert str(info.value) == (
      "google-cloud-dataplex>=2.17.0 is required for entry links "
      "(--include-links / --include-definitions): the installed version has "
      "no CatalogServiceClient.lookup_entry_links. Upgrade with: pip install "
      "-U 'bigquery-agent-analytics[dataplex]'"
  )
  # The dependency check came first: no client was built, nothing was read.
  assert glossary_clients == []
  # The glossary reads alone still work with that SDK.
  assert import_dataplex_glossary(_GLOSSARY)[0].startswith(
      "ontology: retail_glossary"
  )


def test_old_sdk_is_reported_even_where_no_client_can_be_built(monkeypatch):
  class DefaultCredentialsError(Exception):
    pass

  def _no_credentials():
    raise DefaultCredentialsError("Your default credentials were not found")

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(
          _no_credentials, _CatalogClientWithoutLookups
      ),
  )

  # The 2.17.0 requirement does not depend on the credentials...
  with pytest.raises(MissingDataplexDependencyError, match="2.17.0"):
    import_dataplex_glossary(_GLOSSARY, include_links=True)
  # ...and without a link option the credentials are what is reported.
  with pytest.raises(DataplexImportError, match="client construction") as info:
    import_dataplex_glossary(_GLOSSARY)
  assert "gcloud auth application-default login" in str(info.value)


def test_catalog_client_construction_failures_are_api_errors(monkeypatch):
  class CatalogServiceClient:

    def __init__(self):
      raise PermissionDenied("403 caller lacks permission")

    def lookup_entry_links(self, request=None, **kwargs):
      raise AssertionError("not used")

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(FakeGlossaryClient, CatalogServiceClient),
  )

  with pytest.raises(DataplexImportError, match="client construction") as info:
    import_dataplex_glossary(_GLOSSARY, include_links=True)
  assert "roles/dataplex.catalogViewer" in str(info.value)


def test_installed_sdk_matches_the_lookup_entry_links_check():
  """With google-cloud-dataplex installed, the 2.17.0 check agrees with
  the installed version (run against 2.16 and 2.17+ to cover both)."""
  dataplex_v1 = pytest.importorskip("google.cloud.dataplex_v1")
  has_lookups = hasattr(dataplex_v1, "LookupEntryLinksRequest")

  assert (
      callable(
          getattr(dataplex_v1.CatalogServiceClient, "lookup_entry_links", None)
      )
      == has_lookups
  )
  if not has_lookups:
    with pytest.raises(MissingDataplexDependencyError, match="2.17.0"):
      importer._create_default_catalog_client()


def test_real_entry_link_messages_and_pagers_are_supported():
  """Parity with the proto-plus ``EntryLink`` messages and the real
  ``LookupEntryLinksPager`` (google-cloud-dataplex>=2.17.0): every page
  is read, and no page past the limit is requested."""
  dataplex_v1 = pytest.importorskip("google.cloud.dataplex_v1")
  if not hasattr(dataplex_v1, "LookupEntryLinksRequest"):
    pytest.skip("google-cloud-dataplex<2.17.0 has no LookupEntryLinks")
  pagers = pytest.importorskip(
      "google.cloud.dataplex_v1.services.catalog_service.pagers"
  )
  reference = dataplex_v1.EntryLink.EntryReference
  source, target = reference.Type.SOURCE, reference.Type.TARGET

  def real_link(fake):
    types_ = {
        _DEFINITION: (source, target),
    }.get(fake.entry_link_type, (reference.Type.UNSPECIFIED,) * 2)
    return dataplex_v1.EntryLink(
        name=fake.name,
        entry_link_type=fake.entry_link_type,
        entry_references=[
            reference(name=ref.name, path=ref.path, type_=type_)
            for ref, type_ in zip(fake.entry_references, types_)
        ],
    )

  served = []

  class RealCatalogClient:

    def __init__(self, links):
      self.links = [real_link(link) for link in links]

    def page(self, request):
      served.append((request.entry, request.page_token, request.page_size))
      matching = [
          link
          for link in self.links
          if link.entry_link_type in request.entry_link_types
          and any(ref.name == request.entry for ref in link.entry_references)
      ]
      start = int(request.page_token or 0)
      end = start + min(request.page_size, 10)
      return dataplex_v1.LookupEntryLinksResponse(
          entry_links=matching[start:end],
          next_page_token=str(end) if end < len(matching) else "",
      )

    def lookup_entry_links(self, request=None, **kwargs):
      request = dataplex_v1.LookupEntryLinksRequest(request)
      return pagers.LookupEntryLinksPager(
          method=lambda next_request, **kwargs: self.page(next_request),
          request=request,
          response=self.page(request),
      )

  def run(links, **kwargs):
    return import_dataplex_glossary(
        _GLOSSARY,
        include_links=True,
        include_definitions=True,
        glossary_client=_links_glossary_client(
            glossary=dataplex_v1.Glossary(
                name=_GLOSSARY,
                uid="7f3c2a10-uid",
                description="Shared retail vocabulary.",
            )
        ),
        catalog_client=RealCatalogClient(links),
        **kwargs,
    )

  assert run(_retail_links() + _definitions("churn", 23)) == _map_links(
      _retail_links() + _definitions("churn", 23), link_locations=[_LOCATION]
  )
  assert [token for entry, token, _ in served if "churn" in entry] == [
      "",
      "10",
      "20",
  ]

  served.clear()
  with pytest.raises(DataplexImportError, match="more than 12 entry links"):
    run(_definitions("churn", 30), max_links_per_term=12)
  assert served == [
      (_term_entry("churn"), "", 10),
      (_term_entry("churn"), "10", 10),
  ]


def _real_dataplex_v1():
  """``google.cloud.dataplex_v1`` and its catalog pagers, 2.17.0 or later."""
  dataplex_v1 = pytest.importorskip("google.cloud.dataplex_v1")
  if not hasattr(dataplex_v1, "LookupEntryLinksRequest"):
    pytest.skip("google-cloud-dataplex<2.17.0 has no LookupEntryLinks")
  pagers = pytest.importorskip(
      "google.cloud.dataplex_v1.services.catalog_service.pagers"
  )
  return dataplex_v1, pagers


def _real_links(dataplex_v1, links) -> list:
  reference = dataplex_v1.EntryLink.EntryReference
  return [
      dataplex_v1.EntryLink(
          name=link.name,
          entry_link_type=link.entry_link_type,
          entry_references=[
              reference(name=ref.name, path=ref.path)
              for ref in link.entry_references
          ],
      )
      for link in links
  ]


@pytest.mark.parametrize("count", [0, 10], ids=["empty_pages", "full_pages"])
def test_real_pager_repeated_page_token_fails_before_it_is_requested_again(
    count,
):
  """The real ``LookupEntryLinksPager.pages`` requests pages for as long as
  ``next_page_token`` is set, without checking it for repeats."""
  dataplex_v1, pagers = _real_dataplex_v1()
  links = _real_links(dataplex_v1, _definitions("churn", count))
  served = []

  def page(request):
    served.append(request.page_token)
    if len(served) > 2:
      raise AssertionError("the repeated page token was requested again")
    return dataplex_v1.LookupEntryLinksResponse(
        entry_links=links, next_page_token="same-token"
    )

  class RealCatalogClient:

    def lookup_entry_links(self, request=None, **kwargs):
      request = dataplex_v1.LookupEntryLinksRequest(request)
      return pagers.LookupEntryLinksPager(
          method=lambda next_request, **kwargs: page(next_request),
          request=request,
          response=page(request),
      )

  with pytest.raises(DataplexImportError) as info:
    import_dataplex_glossary(
        _GLOSSARY,
        include_definitions=True,
        max_links_per_term=10,
        glossary_client=_links_glossary_client(),
        catalog_client=RealCatalogClient(),
    )

  assert str(info.value) == (
      f"{_lookup_failure('churn')} returned the same page token twice; "
      "refusing to emit a partial ontology."
  )
  assert served == ["", "same-token"]


def test_real_lookups_search_each_link_location():
  """Parity with the real request, message and pager types: one lookup
  per term and location, each served the links stored in its location."""
  dataplex_v1, pagers = _real_dataplex_v1()
  stored = _real_links(dataplex_v1, _global_links())
  served = []

  def page(request):
    location = _stored_location(request.name)
    served.append((location, request.entry))
    return dataplex_v1.LookupEntryLinksResponse(
        entry_links=[
            link
            for link in stored
            if _stored_location(link.name) == location
            and any(ref.name == request.entry for ref in link.entry_references)
        ]
    )

  class RealCatalogClient:

    def lookup_entry_links(self, request=None, **kwargs):
      request = dataplex_v1.LookupEntryLinksRequest(request)
      return pagers.LookupEntryLinksPager(
          method=lambda next_request, **kwargs: page(next_request),
          request=request,
          response=page(request),
      )

  locations = ["us", "global", "europe-west1"]
  result = import_dataplex_glossary(
      _GLOBAL_GLOSSARY,
      include_links=True,
      include_definitions=True,
      link_locations=locations,
      glossary_client=_global_glossary_client(),
      catalog_client=RealCatalogClient(),
  )

  assert result == _map_global(link_locations=locations)
  assert served == [
      (location, _term_entry(term_id, _GLOBAL_GLOSSARY))
      for term_id in _GLOBAL_TERM_IDS
      for location in ("europe-west1", "global", "us")
  ]


# --------------------------------------------------------------------- #
# Downstream parity with entry links                                     #
# --------------------------------------------------------------------- #


@pytest.fixture
def linked_models():
  ontology = load_ontology_from_string(_map_links()[0])
  return ontology, _binding_for(ontology)


def test_linked_terms_runtime_traversal_and_labels(linked_models):
  from bigquery_agent_analytics import OntologyRuntime

  ontology, binding = linked_models
  runtime = OntologyRuntime.from_models(
      ontology=ontology,
      binding=binding,
      compiler_version=_COMPILER_VERSION,
  )

  # A skos_related edge is read from either end, whatever the name order.
  assert runtime.related("term_churn") == ("term_retention",)
  assert runtime.related("term_retention") == ("term_churn",)
  assert runtime.related("term_clv_2024") == ()
  assert runtime.broader("term_ltv") == ("category_metrics",)
  assert set(runtime.labels_for("term_ltv")) == {
      ("term_ltv", "name"),
      ("Lifetime Value", "pref"),
      ("Customer Lifetime Value", "alt"),
      ("ltv", "notation"),
  }


def test_linked_terms_concept_index_rows(linked_models):
  ontology, binding = linked_models
  rows = build_rows(ontology, binding, compiler_version=_COMPILER_VERSION)

  assert sorted(
      (r.entity_name, r.label) for r in rows if r.label_kind == "alt"
  ) == [
      ("term_clv_2024", "Lifetime Value"),
      ("term_ltv", "Customer Lifetime Value"),
  ]
  sql = compile_concept_index(
      ontology,
      binding,
      output_table=_CONCEPT_INDEX_TABLE,
      compiler_version=_COMPILER_VERSION,
  )
  assert sql.count("CREATE OR REPLACE TABLE") == 2
  assert "'Lifetime Value'" in sql


def test_label_synonym_resolver_finds_both_synonyms(linked_models):
  from bigquery_agent_analytics import LabelSynonymResolver
  from bigquery_agent_analytics import OntologyRuntime

  ontology, binding = linked_models
  runtime = OntologyRuntime.from_models(
      ontology=ontology,
      binding=binding,
      compiler_version=_COMPILER_VERSION,
      concept_index_table=_CONCEPT_INDEX_TABLE,
      bq_client=_ConceptIndexBQ(ontology, binding),
  )
  resolver = LabelSynonymResolver(runtime)

  assert [
      (c.entity_name, c.matched_label_kind)
      for c in resolver.resolve("lifetime value")
  ] == [("term_ltv", "pref"), ("term_clv_2024", "alt")]


# --------------------------------------------------------------------- #
# gm import-dataplex-glossary: entry-link flags                          #
# --------------------------------------------------------------------- #

_CLI = CliRunner()
_TERM_IDS = ("churn", "clv-2024", "ltv", "retention")


def _use_fake_clients(monkeypatch, glossary_client, catalog_client=None):
  def _catalog():
    if catalog_client is None:
      raise AssertionError("no catalog client may be built")
    return catalog_client

  monkeypatch.setattr(
      importer, "_create_default_glossary_client", lambda: glossary_client
  )
  monkeypatch.setattr(importer, "_create_default_catalog_client", _catalog)


def test_cli_link_flags_reach_the_lookups(monkeypatch):
  catalog = FakeCatalogClient(_retail_links())
  _use_fake_clients(monkeypatch, _links_glossary_client(), catalog)

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          "--include-links",
          "--include-definitions",
          "--max-links-per-term",
          "5",
      ],
  )

  assert result.exit_code == 0, result.stderr
  assert result.stdout == _LINKS_EXPECTED_YAML
  assert result.stderr == _LINKS_IMPORT_SUMMARY + "\n"
  assert catalog.calls == [_lookup(t, page_size=6) for t in _TERM_IDS]


@pytest.mark.parametrize(
    "flag, link_types",
    [
        ("--include-links", [_SYNONYM, _RELATED]),
        ("--include-definitions", [_DEFINITION]),
    ],
)
def test_cli_each_link_flag_requests_its_link_types(
    monkeypatch, flag, link_types
):
  catalog = FakeCatalogClient(_retail_links())
  _use_fake_clients(monkeypatch, _links_glossary_client(), catalog)

  result = _CLI.invoke(app, ["import-dataplex-glossary", _GLOSSARY, flag])

  assert result.exit_code == 0, result.stderr
  assert catalog.calls == [_lookup(t, link_types) for t in _TERM_IDS]


def test_cli_without_link_flags_builds_no_catalog_client(monkeypatch):
  _use_fake_clients(monkeypatch, _links_glossary_client())

  result = _CLI.invoke(
      app,
      ["import-dataplex-glossary", _GLOSSARY, "--max-links-per-term", "1"],
  )

  yaml_text, summary = map_dataplex_glossary(
      _retail_glossary(), _retail_categories(), _links_terms()
  )
  assert result.exit_code == 0, result.stderr
  assert result.stdout == yaml_text
  assert result.stderr == summary + "\n"


@pytest.mark.parametrize(
    "flags", [["--include-links"], []], ids=["with_links", "without_links"]
)
@pytest.mark.parametrize("value", ["0", "-3"])
def test_cli_rejects_a_non_positive_max_links_per_term(
    monkeypatch, flags, value
):
  def _unexpected():
    raise AssertionError("no client may be built for invalid arguments")

  monkeypatch.setattr(importer, "_create_default_glossary_client", _unexpected)
  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          *flags,
          f"--max-links-per-term={value}",
          "--json",
      ],
  )

  assert result.exit_code == 2
  assert result.stdout == ""
  errors = json.loads(result.stderr)
  assert [e["rule"] for e in errors] == ["cli-usage"]
  assert errors[0]["message"] == (
      f"max_links_per_term must be a positive integer, got {value}."
  )


def test_cli_term_over_the_limit_is_an_api_error(monkeypatch):
  _use_fake_clients(
      monkeypatch,
      _links_glossary_client(),
      FakeCatalogClient(_definitions("ltv", 3)),
  )

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          "--include-definitions",
          "--max-links-per-term",
          "2",
          "--json",
      ],
  )

  assert result.exit_code == 1
  assert result.stdout == ""
  errors = json.loads(result.stderr)
  assert [e["rule"] for e in errors] == ["import-api-error"]
  assert errors[0]["file"] == _GLOSSARY
  assert "more than 2 entry links" in errors[0]["message"]


def test_cli_link_locations_reach_the_lookups(monkeypatch):
  catalog = FakeCatalogClient(_global_links())
  _use_fake_clients(monkeypatch, _global_glossary_client(), catalog)

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOBAL_GLOSSARY,
          "--include-links",
          "--include-definitions",
          "--link-location",
          "us",
          "--link-location",
          "global",
          "--link-location",
          "us",
      ],
  )

  # The links stored in global and us, as the Python API imports them.
  expected, lookups = _import_global(link_locations=["global", "us"])
  assert result.exit_code == 0, result.stderr
  assert result.stdout == expected[0]
  assert result.stderr == expected[1] + "\n"
  assert (
      "\nEntry links imported: 1 synonym, 0 related, 1 definition\n"
      "Entry link locations searched: global, us\n"
  ) in result.stderr
  assert catalog.calls == lookups == _global_lookups("global", "us")


def test_cli_default_link_location_is_the_glossary_location(monkeypatch):
  catalog = FakeCatalogClient(_global_links())
  _use_fake_clients(monkeypatch, _global_glossary_client(), catalog)

  result = _CLI.invoke(
      app,
      ["import-dataplex-glossary", _GLOBAL_GLOSSARY, "--include-definitions"],
  )

  assert result.exit_code == 0, result.stderr
  assert "\nEntry link locations searched: global\n" in result.stderr
  assert catalog.calls == _global_lookups("global", link_types=[_DEFINITION])


@pytest.mark.parametrize(
    "flags", [["--include-links"], []], ids=["with_links", "without_links"]
)
@pytest.mark.parametrize("value", ["US", "", "us_central1", "-us", "us 1"])
def test_cli_rejects_an_invalid_link_location(monkeypatch, flags, value):
  def _unexpected():
    raise AssertionError("no client may be built for invalid arguments")

  monkeypatch.setattr(importer, "_create_default_glossary_client", _unexpected)
  monkeypatch.setattr(importer, "_create_default_catalog_client", _unexpected)

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          *flags,
          "--link-location",
          "global",
          f"--link-location={value}",
          "--json",
      ],
  )

  assert result.exit_code == 2
  assert result.stdout == ""
  errors = json.loads(result.stderr)
  assert [e["rule"] for e in errors] == ["cli-usage"]
  assert errors[0]["message"] == (
      "link_locations must hold location IDs (lowercase letters, digits and "
      "hyphens, starting with a letter and not ending with a hyphen, such "
      f"as 'global', 'us' or 'us-central1'), got {value!r}."
  )


def test_cli_link_location_without_link_flags_builds_no_catalog_client(
    monkeypatch,
):
  _use_fake_clients(monkeypatch, _global_glossary_client())

  result = _CLI.invoke(
      app,
      ["import-dataplex-glossary", _GLOBAL_GLOSSARY, "--link-location", "us"],
  )

  yaml_text, summary = map_dataplex_glossary(
      FakeGlossary(name=_GLOBAL_GLOSSARY), [], _global_terms()
  )
  assert result.exit_code == 0, result.stderr
  assert result.stdout == yaml_text
  assert result.stderr == summary + "\n"


def test_cli_old_sdk_without_lookup_entry_links_exits_2(monkeypatch):
  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(
          FakeGlossaryClient, _CatalogClientWithoutLookups
      ),
  )

  result = _CLI.invoke(
      app, ["import-dataplex-glossary", _GLOSSARY, "--include-links", "--json"]
  )

  assert result.exit_code == 2
  assert result.stdout == ""
  errors = json.loads(result.stderr)
  assert [e["rule"] for e in errors] == ["cli-missing-dependency"]
  assert "google-cloud-dataplex>=2.17.0" in errors[0]["message"]


def test_cli_old_sdk_exits_2_even_where_no_client_can_be_built(monkeypatch):
  class DefaultCredentialsError(Exception):
    pass

  def _no_credentials():
    raise DefaultCredentialsError("Your default credentials were not found")

  monkeypatch.setitem(
      sys.modules,
      "google.cloud.dataplex_v1",
      _fake_links_dataplex_module(
          _no_credentials, _CatalogClientWithoutLookups
      ),
  )

  result = _CLI.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          "--include-definitions",
          "--json",
      ],
  )

  assert result.exit_code == 2
  assert result.stdout == ""
  errors = json.loads(result.stderr)
  assert [e["rule"] for e in errors] == ["cli-missing-dependency"]
  assert "google-cloud-dataplex>=2.17.0" in errors[0]["message"]
