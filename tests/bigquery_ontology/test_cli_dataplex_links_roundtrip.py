# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Round-trip linked Dataplex glossary YAML through the ontology CLI."""

from types import SimpleNamespace

from typer.testing import CliRunner

from bigquery_ontology import dataplex_glossary_importer
from bigquery_ontology._fingerprint import fingerprint_model
from bigquery_ontology.cli import app
from bigquery_ontology.ontology_loader import load_ontology

_LOCATION = "projects/demo-project/locations/us-central1"
_GLOSSARY = f"{_LOCATION}/glossaries/retail"
_OTHER_TERM = f"{_LOCATION}/glossaries/finance/terms/attrition"
_LINK_TYPES = "projects/dataplex-types/locations/global/entryLinkTypes"
_INDEX_TABLE = "demo-project.glossary.retail_concept_index"
_CUSTOMERS = (
    f"{_LOCATION}/entryGroups/@bigquery/entries/"
    "bigquery.googleapis.com/projects/demo-project/datasets/sales/"
    "tables/customers"
)


def _term_entry(term_name):
  return f"{_LOCATION}/entryGroups/@dataplex/entries/{term_name}"


def _entry_link(link_id, kind, first, second):
  return SimpleNamespace(
      name=f"{_LOCATION}/entryGroups/links/entryLinks/{link_id}",
      entry_link_type=f"{_LINK_TYPES}/{kind}",
      entry_references=[first, second],
  )


def _term_reference(term_name):
  return SimpleNamespace(name=_term_entry(term_name), path="")


class _FakeDataplexClient:
  """The glossary and catalog reads used by the linked import."""

  def __init__(self):
    self.terms = [
        SimpleNamespace(
            name=f"{_GLOSSARY}/terms/{term_id}",
            parent=_GLOSSARY,
            display_name=label,
        )
        for term_id, label in (
            ("clv", "Customer Lifetime Value"),
            ("ltv", "Lifetime Value"),
            ("retention", "Retention"),
        )
    ]
    clv, ltv, retention = [_term_reference(term.name) for term in self.terms]
    self.links = [
        _entry_link("clv-ltv", "synonym", clv, ltv),
        _entry_link("clv-retention", "related", clv, retention),
        _entry_link(
            "retention-attrition",
            "related",
            retention,
            _term_reference(_OTHER_TERM),
        ),
        _entry_link(
            "customers-clv",
            "definition",
            SimpleNamespace(name=_CUSTOMERS, path="lifetime_value"),
            clv,
        ),
        _entry_link(
            "hidden-retention",
            "definition",
            SimpleNamespace(name="*", path="*"),
            retention,
        ),
    ]

  def get_glossary(self, *, request):
    assert request["name"] == _GLOSSARY
    return SimpleNamespace(name=_GLOSSARY)

  def list_glossary_categories(self, *, request):
    assert request["parent"] == _GLOSSARY
    return iter(())

  def list_glossary_terms(self, *, request):
    assert request["parent"] == _GLOSSARY
    return iter(self.terms)

  def lookup_entry_links(self, *, request):
    assert request["name"] == _LOCATION
    links = [
        link
        for link in self.links
        if link.entry_link_type in request["entry_link_types"]
        and any(ref.name == request["entry"] for ref in link.entry_references)
    ]
    assert len(links) <= request["page_size"]
    return SimpleNamespace(entry_links=links, next_page_token="")


def test_linked_dataplex_import_validates_and_compiles(tmp_path, monkeypatch):
  client = _FakeDataplexClient()
  monkeypatch.setattr(
      dataplex_glossary_importer,
      "_create_default_glossary_client",
      lambda: client,
  )
  monkeypatch.setattr(
      dataplex_glossary_importer,
      "_create_default_catalog_client",
      lambda: client,
  )

  runner = CliRunner()
  ontology_path = tmp_path / "retail.ontology.yaml"
  imported = runner.invoke(
      app,
      [
          "import-dataplex-glossary",
          _GLOSSARY,
          "--include-links",
          "--include-definitions",
          "-o",
          str(ontology_path),
      ],
  )
  assert imported.exit_code == 0, imported.output
  assert ontology_path.is_file(), f"Import did not write {ontology_path}"

  validated = runner.invoke(app, ["validate", str(ontology_path)])
  assert validated.exit_code == 0, validated.output
  assert validated.output == ""

  # Validate is silent. Inspect the same file with its ontology loader.
  ontology = load_ontology(ontology_path)
  annotations = {
      entity.name: entity.annotations for entity in ontology.entities
  }
  assert annotations["term_clv"].get("skos:altLabel") == "Lifetime Value"
  assert (
      annotations["term_ltv"].get("skos:altLabel") == "Customer Lifetime Value"
  )
  assert (
      annotations["term_clv"].get("dataplex:defined_assets")
      == f"{_CUSTOMERS}#lifetime_value"
  )
  assert annotations["term_retention"].get("skos:relatedMatch") == _OTHER_TERM
  assert (
      annotations["term_retention"].get("dataplex:redacted_entry_links")
      == f"{_LOCATION}/entryGroups/links/entryLinks/hidden-retention"
  )
  assert {
      (rel.name, rel.from_, rel.to, rel.abstract)
      for rel in ontology.relationships
  } == {
      ("skos_exactMatch", "term_clv", "term_ltv", True),
      ("skos_related", "term_clv", "term_retention", True),
  }

  binding_path = tmp_path / "retail-bq.binding.yaml"
  binding_path.write_text(
      """\
binding: retail-bq
ontology: retail
target:
  backend: bigquery
  project: demo-project
  dataset: glossary
""",
      encoding="utf-8",
  )
  compiled = runner.invoke(
      app,
      [
          "compile",
          str(binding_path),
          "--ontology",
          str(ontology_path),
          "--emit-concept-index",
          "--concept-index-table",
          _INDEX_TABLE,
      ],
  )
  assert compiled.exit_code == 0, compiled.output
  assert compiled.stdout.startswith("CREATE PROPERTY GRAPH retail;\n")
  assert "('term_clv', 'Lifetime Value', 'alt'," in compiled.stdout
  assert "('term_ltv', 'Customer Lifetime Value', 'alt'," in compiled.stdout
  # The meta table fingerprints the full ontology, including link metadata.
  _, _, meta_sql = compiled.stdout.partition(
      f"CREATE OR REPLACE TABLE `{_INDEX_TABLE}__meta`"
  )
  assert f"'{fingerprint_model(ontology)}'" in meta_sql
