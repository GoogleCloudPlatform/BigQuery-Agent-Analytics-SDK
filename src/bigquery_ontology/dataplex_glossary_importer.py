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

"""Import Knowledge Catalog (Dataplex) Business Glossaries into ontology YAML.

``gm import-dataplex-glossary`` reads one Business Glossary through the
read-only ``dataplex.googleapis.com`` v1 API and emits a validated,
deterministic, SKOS-aligned ``ontology.yaml``. The module has two layers:

* :func:`map_dataplex_glossary` — a pure function (no network, no SDK, no
  I/O) that maps a glossary plus its categories, terms and (optionally)
  entry links to ontology YAML and a human-readable summary.
* :func:`import_dataplex_glossary` — a thin wrapper that fetches those
  records with ``GetGlossary``, ``ListGlossaryCategories`` and
  ``ListGlossaryTerms`` (plus, when entry links are requested, one
  ``LookupEntryLinks`` lookup per term in each location searched) and
  hands them to :func:`map_dataplex_glossary`. It checks that
  ``GetGlossary`` returned the requested glossary (a response without a
  resource name is rejected) before listing anything, and fails instead
  of emitting a partial ontology when a list page reports unreachable
  locations or can't be read, a category or term response pager's pages
  end with a non-empty page token, or a lookup fails, reports invalid
  or incomplete pagination, or finds more links than allowed.

Mapping:

* The glossary becomes the ontology root (a SKOS concept scheme): its
  description, plus ``dataplex:glossary`` (the canonical resource name)
  and ``dataplex:uid`` annotations.
* Every category and term becomes an abstract entity with
  ``skos:prefLabel`` (display name), ``skos:notation`` (raw resource ID),
  ``dataplex:resource`` (resource name) and ``skos:inScheme`` annotations.
  Children of the glossary are also ``skos:topConceptOf`` it; children of
  a category get an abstract ``skos_broader`` relationship to it; any
  other parent is kept as ``dataplex:orphan_parent`` and reported.

Scope: every category and term must name the glossary's own project,
location and glossary ID, or the import fails; a parent anywhere else is
an orphan. Projects must match exactly. A project ID and a project number
count as one project only when the pair is verified:
:func:`import_dataplex_glossary` learns it when ``GetGlossary`` answers a
request by one form with a name in the other, and
:func:`map_dataplex_glossary` takes it as ``project_alias``.

Entity names come from the full resource identity: ``category_<id>`` for
``.../categories/<id>`` and ``term_<id>`` for ``.../terms/<id>``, with
every character outside ``[A-Za-z0-9_]`` replaced by ``_``. The kind
prefix keeps the two ID spaces apart; resources of the same kind whose
IDs normalize to the same name each get a ``_<sha256(id)[:8]>`` suffix,
lengthened (up to the full digest, then with a ``_<n>`` counter) only
when that name is already taken.

Entry links are opt-in: ``include_links`` imports ``synonym`` and
``related`` links between terms, and ``include_definitions`` imports
``definition`` links between terms and data assets. A link end is a term
of this import when it names one, either as the term's catalog entry
(``.../entryGroups/@dataplex/entries/<term resource name>``) or as the
term resource name itself, under the same project rules as records. The
link types are the system types of the Google-managed ``dataplex-types``
project; a returned link type naming that project by its number,
``655216118709``, is read the same.

* A ``synonym`` link between two terms adds each term's display name to
  the other's ``skos:altLabel`` and an abstract ``skos_exactMatch``
  relationship; a ``related`` link adds an abstract ``skos_related``
  relationship. Both are symmetric, so the endpoints are sorted by name
  and each pair is emitted once.
* A ``synonym`` or ``related`` link to anything else is kept on the term
  as a ``skos:exactMatch`` or ``skos:relatedMatch`` annotation naming the
  other end: its term resource name for a glossary term, else its
  catalog entry name.
* A ``definition`` link keeps the data asset at its other end (the
  catalog entry name, plus ``#<path>`` for a column or other path) in the
  term's ``dataplex:defined_assets``. A definition between two glossary
  terms is skipped even if only one term is part of this import.
* The service masks an end the caller may not read as ``*``. Such a link
  is not imported: its resource name goes to the term's
  ``dataplex:redacted_entry_links`` and it is counted in the summary.
* A link of a type that was not requested or is not one of those system
  types, without a term of this import at either end, or without two
  distinct named entry references is skipped and counted in the summary.

A link-derived annotation is written as a string when it holds one value
and as a sorted list otherwise, as ``gm import-owl`` writes its SKOS
annotations. Lookups read at most ``max_links_per_term`` links per term
in each location searched, at most 10 per page (the API maximum). A term
with more fails the import instead of being cut short, since which links
a truncated lookup returns depends on the service's order and would make
the output unstable.

``LookupEntryLinks`` finds only the links stored in the location it is
asked about: a ``definition`` link is stored in its data asset's
location, and a ``synonym`` or ``related`` link in the location of the
term it was created from. Lookups search the glossary's own location, or
instead the locations ``link_locations`` lists (for example ``global``
and ``us`` for a ``global`` glossary whose terms define BigQuery tables
in the ``us`` multi-region), and the summary lists the locations
searched; a link stored anywhere else is not found.

``google-cloud-dataplex`` is an optional dependency (install
``bigquery-agent-analytics[dataplex]``). It is imported lazily, and only
when :func:`import_dataplex_glossary` has to build its own client: the
glossary reads need version 2.12.0 or later, and entry links need
``CatalogServiceClient.lookup_entry_links`` from version 2.17.0.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import importlib
import json
import re
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol

import yaml

from .ontology_loader import load_ontology_from_string

__all__ = [
    "BusinessGlossaryClientProtocol",
    "CatalogServiceClientProtocol",
    "DataplexImportError",
    "EntryLinkProtocol",
    "EntryReferenceProtocol",
    "GlossaryCategoryProtocol",
    "GlossaryProtocol",
    "GlossaryTermProtocol",
    "MissingDataplexDependencyError",
    "import_dataplex_glossary",
    "map_dataplex_glossary",
    "validate_import_arguments",
]


# --------------------------------------------------------------------- #
# Errors and protocols                                                   #
# --------------------------------------------------------------------- #


class MissingDataplexDependencyError(ImportError):
  """``google-cloud-dataplex`` is not installed (or is too old)."""


class DataplexImportError(RuntimeError):
  """A Dataplex API, transport, or authentication call failed."""


class GlossaryProtocol(Protocol):
  """Fields read from a ``dataplex_v1.Glossary``."""

  name: str
  uid: str
  description: str


class GlossaryCategoryProtocol(Protocol):
  """Fields read from a ``dataplex_v1.GlossaryCategory``."""

  name: str
  parent: str
  display_name: str
  description: str


class GlossaryTermProtocol(Protocol):
  """Fields read from a ``dataplex_v1.GlossaryTerm``."""

  name: str
  parent: str
  display_name: str
  description: str


class BusinessGlossaryClientProtocol(Protocol):
  """The subset of ``dataplex_v1.BusinessGlossaryServiceClient`` used here.

  Each method is called with a single ``request`` mapping, which the real
  GAPIC client accepts in place of a request message. The list methods
  return an iterable (the real client returns an auto-paginating pager).
  """

  def get_glossary(self, request: Any = None, **kwargs: Any) -> Any:
    ...

  def list_glossary_categories(
      self, request: Any = None, **kwargs: Any
  ) -> Iterable[Any]:
    ...

  def list_glossary_terms(
      self, request: Any = None, **kwargs: Any
  ) -> Iterable[Any]:
    ...


class EntryReferenceProtocol(Protocol):
  """Fields read from a ``dataplex_v1.EntryLink.EntryReference``.

  The reference type (``type_``) is not read: which end of a link is a
  term of the glossary is decided by its name.
  """

  name: str
  path: str


class EntryLinkProtocol(Protocol):
  """Fields read from a ``dataplex_v1.EntryLink``."""

  name: str
  entry_link_type: str
  entry_references: Iterable[EntryReferenceProtocol]


class CatalogServiceClientProtocol(Protocol):
  """The subset of ``dataplex_v1.CatalogServiceClient`` used here.

  ``lookup_entry_links`` (google-cloud-dataplex 2.17.0 or later) is
  called with a single ``request`` mapping. It may return a GAPIC pager,
  a ``LookupEntryLinksResponse`` (whose ``next_page_token`` is then
  followed), or a plain collection of entry links. A response's
  ``entry_links`` must be a collection of links (a list, tuple or
  repeated field; not a string, bytes or mapping), empty for a page with
  no links; ``None`` fails the import as an unreadable page.
  A response-page token fails the lookup if set to a non-string value
  or if it repeats. At pager exhaustion, a non-empty string token on
  the final page fails the lookup. If the pager yielded no pages, the
  check instead rejects only a non-empty string token on the pager
  itself.
  """

  def lookup_entry_links(self, request: Any = None, **kwargs: Any) -> Any:
    ...


# --------------------------------------------------------------------- #
# Resource names and identifiers                                         #
# --------------------------------------------------------------------- #

_INSTALL_HINT = "pip install 'bigquery-agent-analytics[dataplex]'"
_UPGRADE_HINT = "pip install -U 'bigquery-agent-analytics[dataplex]'"
# The glossary reads need BusinessGlossaryServiceClient (2.12.0); entry
# links need CatalogServiceClient.lookup_entry_links (2.17.0).
_MIN_DATAPLEX_VERSION = "2.12.0"
_MIN_DATAPLEX_LINKS_VERSION = "2.17.0"

# Resource-name segments. A project is a project number, or a project ID:
# lowercase letters, digits and hyphens, starting with a letter and not
# ending with a hyphen, optionally after a legacy domain prefix such as
# ``example.com:``. A location is lowercase letters, digits and hyphens,
# starting with a letter and not ending with a hyphen, such as ``global``
# or ``us-central1``. Glossary, category and term IDs only exclude ``/``
# and whitespace, so unusual IDs still reach sanitization.
_PROJECT_ID_PART = r"[a-z](?:[a-z0-9-]*[a-z0-9])?"
_DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_PROJECT_SEGMENT = (
    rf"(?:[0-9]+|(?:{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})+:)?"
    rf"{_PROJECT_ID_PART})"
)
_LOCATION_SEGMENT = r"[a-z](?:[a-z0-9-]*[a-z0-9])?"
_ID_SEGMENT = r"[^/\s]+"
_GLOSSARY_PREFIX = (
    rf"projects/(?P<project>{_PROJECT_SEGMENT})"
    rf"/locations/(?P<location>{_LOCATION_SEGMENT})"
    rf"/glossaries/(?P<glossary_id>{_ID_SEGMENT})"
)
# All patterns are applied with ``fullmatch`` so a trailing newline can't
# slip through the way it does with ``re.match`` and ``$``.
_PROJECT_RE = re.compile(_PROJECT_SEGMENT)
_LOCATION_RE = re.compile(_LOCATION_SEGMENT)
_GLOSSARY_NAME_RE = re.compile(_GLOSSARY_PREFIX)
_CATEGORY_NAME_RE = re.compile(
    rf"{_GLOSSARY_PREFIX}/categories/(?P<leaf_id>{_ID_SEGMENT})"
)
_TERM_NAME_RE = re.compile(
    rf"{_GLOSSARY_PREFIX}/terms/(?P<leaf_id>{_ID_SEGMENT})"
)

_CATEGORY = "category"
_TERM = "term"
_NAME_PATTERNS = {_CATEGORY: _CATEGORY_NAME_RE, _TERM: _TERM_NAME_RE}

_SKOS_BROADER = "skos_broader"
_SKOS_EXACT_MATCH = "skos_exactMatch"
_SKOS_RELATED = "skos_related"
_NON_IDENTIFIER_CHARS_RE = re.compile(r"[^A-Za-z0-9_]")
_HASH_SUFFIX_LENGTH = 8

# Entry links. A glossary term is the catalog entry
# ``projects/<p>/locations/<l>/entryGroups/@dataplex/entries/<term name>``;
# an entry ID may itself contain ``/``.
_ENTRY_NAME_RE = re.compile(
    rf"projects/{_PROJECT_SEGMENT}/locations/{_LOCATION_SEGMENT}"
    rf"/entryGroups/(?P<entry_group>{_ID_SEGMENT})/entries/(?P<entry_id>\S+)"
)
_GLOSSARY_ENTRY_GROUP = "@dataplex"
_ENTRY_LINK_TYPE_PREFIX = (
    "projects/dataplex-types/locations/global/entryLinkTypes/"
)
# ``dataplex-types``, the Google-managed project of the system link types,
# has project number 655216118709. Lookups filter on the documented ID
# form above, but a response may name the project by its number, so a
# returned link type is read under both forms.
_ENTRY_LINK_TYPE_NUMBER_PREFIX = (
    "projects/655216118709/locations/global/entryLinkTypes/"
)
_SYNONYM = "synonym"
_RELATED = "related"
_DEFINITION = "definition"
_LINK_KINDS = {
    _ENTRY_LINK_TYPE_PREFIX + kind: kind
    for kind in (_SYNONYM, _RELATED, _DEFINITION)
}
# Link kinds that join two terms of the glossary with a relationship, and
# the annotation that keeps a link's other end when it is not such a term.
_LINK_RELATIONSHIPS = {_SYNONYM: _SKOS_EXACT_MATCH, _RELATED: _SKOS_RELATED}
_LINK_ANNOTATIONS = {
    _SYNONYM: "skos:exactMatch",
    _RELATED: "skos:relatedMatch",
    _DEFINITION: "dataplex:defined_assets",
}
_ALT_LABEL = "skos:altLabel"
_REDACTED_LINKS = "dataplex:redacted_entry_links"
# What the service writes in place of an entry name or path the caller may
# not read.
_MASKED = "*"
# LookupEntryLinks returns at most 10 links per page.
_LOOKUP_PAGE_SIZE_LIMIT = 10
_DEFAULT_MAX_LINKS_PER_TERM = 100

_PERMISSION_HINT = (
    "Hint: importing a glossary is read-only and needs "
    "roles/dataplex.catalogViewer (or equivalent read permissions) on the "
    "glossary's project."
)
_CREDENTIALS_HINT = (
    "Hint: configure Application Default Credentials, for example with "
    "'gcloud auth application-default login'."
)


@dataclasses.dataclass(frozen=True)
class _GlossaryRef:
  name: str
  project: str
  location: str
  glossary_id: str


def _parse_glossary_name(glossary_name: Any) -> _GlossaryRef:
  match = (
      _GLOSSARY_NAME_RE.fullmatch(glossary_name)
      if isinstance(glossary_name, str)
      else None
  )
  if match is None:
    raise ValueError(
        f"Invalid glossary resource name {glossary_name!r}; expected "
        "projects/<project>/locations/<location>/glossaries/<glossary_id>."
    )
  return _GlossaryRef(
      name=glossary_name,
      project=match["project"],
      location=match["location"],
      glossary_id=match["glossary_id"],
  )


def _is_project_number(project: str) -> bool:
  """Whether a resource-name project segment is a project number."""
  return bool(project) and project.isascii() and project.isdigit()


def _allowed_projects(
    glossary: _GlossaryRef, project_alias: Any
) -> frozenset[str]:
  """The project segments accepted as the glossary's own project.

  Exactly the glossary's project, plus ``project_alias`` when the caller
  has verified that it is the same project under its other form: its
  project ID for a glossary named by project number, or the other way
  round. A project ID always starts with a letter and a project number is
  all digits, so two different IDs, or two different numbers, are never
  one project.

  Raises:
      ValueError: ``project_alias`` is not a project ID or number, or it
          is a different project of the glossary project's own form.
  """
  if project_alias is None:
    return frozenset({glossary.project})
  if not isinstance(project_alias, str) or not _PROJECT_RE.fullmatch(
      project_alias
  ):
    raise ValueError(
        f"project_alias {project_alias!r} is not a project ID or project "
        "number."
    )
  same_form = _is_project_number(project_alias) == _is_project_number(
      glossary.project
  )
  if project_alias != glossary.project and same_form:
    forms = (
        "project numbers"
        if _is_project_number(project_alias)
        else "project IDs"
    )
    raise ValueError(
        f"project_alias {project_alias!r} cannot name the same project as "
        f"{glossary.project!r}: two different {forms} are two projects. "
        "Pass the other form of the glossary's project instead (its number "
        "for a glossary named by ID, or the other way round)."
    )
  return frozenset({glossary.project, project_alias})


def _in_glossary(
    match: re.Match[str], glossary: _GlossaryRef, projects: frozenset[str]
) -> bool:
  """Whether a parsed glossary, category or term name lies in ``glossary``.

  The project must be one of ``projects`` (see :func:`_allowed_projects`),
  and the location and glossary ID must be equal.
  """
  return (
      match["project"] in projects
      and match["location"] == glossary.location
      and match["glossary_id"] == glossary.glossary_id
  )


def _unpaired_other_form(
    match: re.Match[str], glossary: _GlossaryRef, projects: frozenset[str]
) -> bool:
  """Whether ``match`` names the glossary but for an unverifiable project.

  True when the location and glossary ID are equal, no alias is known, and
  one project segment is an ID while the other is a number. The two may be
  the same project, but that can't be checked offline.
  """
  return (
      len(projects) == 1
      and match["location"] == glossary.location
      and match["glossary_id"] == glossary.glossary_id
      and _is_project_number(match["project"])
      != _is_project_number(glossary.project)
  )


def _sanitize(raw: str) -> str:
  """Replace every character outside ``[A-Za-z0-9_]`` with ``_``."""
  return _NON_IDENTIFIER_CHARS_RE.sub("_", raw)


def _ontology_identifier(raw: str) -> str:
  """``_sanitize`` plus a ``_`` prefix when the result starts with a digit."""
  name = _sanitize(raw)
  return "_" + name if name[:1].isdigit() else name


def _normalize_ontology_name(ontology_name: Any) -> str:
  if not isinstance(ontology_name, str) or not ontology_name.strip():
    raise ValueError("ontology_name must be a non-blank string.")
  stripped = ontology_name.strip()
  if not re.search(r"[A-Za-z0-9]", stripped):
    raise ValueError(
        f"ontology_name {ontology_name!r} has no ASCII letters or digits, so "
        "it cannot be sanitized into an identifier."
    )
  return _ontology_identifier(stripped)


def validate_import_arguments(
    glossary_name: str,
    *,
    ontology_name: str | None = None,
    max_links_per_term: int = _DEFAULT_MAX_LINKS_PER_TERM,
    link_locations: Iterable[str] | None = None,
) -> None:
  """Validate caller-supplied arguments without calling any API.

  :func:`import_dataplex_glossary` runs the same checks; the CLI calls
  this first so argument mistakes surface as usage errors.

  Raises:
      ValueError: ``glossary_name`` is not
          ``projects/<project>/locations/<location>/glossaries/<id>`` (a
          project number or a lowercase project ID, optionally
          domain-scoped; a lowercase location such as ``us-central1``;
          and a glossary ID without ``/`` or whitespace),
          ``ontology_name`` is blank or has no ASCII letter or digit,
          ``max_links_per_term`` is not a positive integer, or
          ``link_locations`` is a string or not a collection, or holds
          anything but lowercase location IDs such as ``us``.
  """
  _checked_arguments(
      glossary_name, ontology_name, max_links_per_term, link_locations
  )


def _checked_arguments(
    glossary_name: Any,
    ontology_name: Any,
    max_links_per_term: Any,
    link_locations: Any,
) -> tuple[_GlossaryRef, tuple[str, ...]]:
  """Run the checks of :func:`validate_import_arguments`.

  Returns the parsed glossary name and the locations to look entry links
  up in (see :func:`_link_locations`), by default the glossary's own.
  ``link_locations`` is read once, so it may be an iterator.
  """
  glossary = _parse_glossary_name(glossary_name)
  if ontology_name is not None:
    _normalize_ontology_name(ontology_name)
  if (
      isinstance(max_links_per_term, bool)
      or not isinstance(max_links_per_term, int)
      or max_links_per_term < 1
  ):
    raise ValueError(
        "max_links_per_term must be a positive integer, got "
        f"{max_links_per_term!r}."
    )
  return glossary, _link_locations(link_locations, (glossary.location,))


def _link_locations(
    link_locations: Any, default: tuple[str, ...]
) -> tuple[str, ...]:
  """``link_locations`` sorted and without duplicates, or ``default``.

  ``default`` stands in for ``None`` and for an empty collection. Every
  location must be a location ID, as in a glossary resource name.

  Raises:
      ValueError: ``link_locations`` is a string or not a collection, or
          holds anything but location IDs.
  """
  if link_locations is None:
    return default
  values = None
  if not isinstance(link_locations, (str, bytes, bytearray)):
    try:
      values = list(link_locations)
    except TypeError:
      pass
  if values is None:
    raise ValueError(
        "link_locations must be a collection of location IDs, such as "
        f"['global', 'us'], got {link_locations!r}."
    )
  for value in values:
    if not isinstance(value, str) or not _LOCATION_RE.fullmatch(value):
      raise ValueError(
          "link_locations must hold location IDs (lowercase letters, "
          "digits and hyphens, starting with a letter and not ending with "
          "a hyphen, such as 'global', 'us' or 'us-central1'), got "
          f"{value!r}."
      )
  return tuple(sorted(set(values))) or default


def _link_kinds(
    include_links: bool, include_definitions: bool
) -> tuple[str, ...]:
  """The entry link kinds selected by the two flags, in request order."""
  kinds: tuple[str, ...] = ()
  if include_links:
    kinds += (_SYNONYM, _RELATED)
  if include_definitions:
    kinds += (_DEFINITION,)
  return kinds


# --------------------------------------------------------------------- #
# Pure mapping                                                           #
# --------------------------------------------------------------------- #


def _raw_field(record: Any, name: str) -> Any:
  if isinstance(record, Mapping):
    return record.get(name)
  return getattr(record, name, None)


def _field(record: Any, name: str) -> str:
  value = _raw_field(record, name)
  return value if isinstance(value, str) else ""


@dataclasses.dataclass
class _Concept:
  """One glossary category or term on its way to becoming an entity."""

  kind: str
  leaf_id: str
  resource_name: str
  parent: str
  display_name: str
  description: str
  entity_name: str = ""
  annotations: dict[str, str] = dataclasses.field(default_factory=dict)
  # Values gathered from entry links, emitted as one string or a sorted
  # list per key.
  link_annotations: dict[str, set[str]] = dataclasses.field(
      default_factory=dict
  )

  def output_fields(self) -> tuple[str, ...]:
    """Every record field that reaches the output; used to spot conflicts."""
    return (
        self.resource_name,
        self.parent,
        self.display_name,
        self.description,
    )

  def add_link_annotation(self, key: str, value: str) -> None:
    self.link_annotations.setdefault(key, set()).add(value)


@dataclasses.dataclass
class _Summary:
  glossary: str = ""
  ontology_name: str = ""
  ontology_name_source: str = ""
  categories: int = 0
  terms: int = 0
  broader_relationships: int = 0
  exact_match_relationships: int = 0
  related_relationships: int = 0
  sanitized_identifiers: int = 0
  disambiguated_identifiers: int = 0
  orphan_parents: int = 0
  unpaired_project_parents: int = 0
  repeated_records: int = 0
  link_kinds: tuple[str, ...] = ()
  link_locations: tuple[str, ...] = ()
  imported_links: dict[str, int] = dataclasses.field(default_factory=dict)
  external_link_ends: int = 0
  redacted_links: int = 0
  unpaired_project_link_ends: int = 0
  skipped_links: int = 0


def _collect_concepts(
    records: Iterable[Any],
    kind: str,
    glossary: _GlossaryRef,
    projects: frozenset[str],
    summary: _Summary,
) -> dict[str, _Concept]:
  """Parse category or term records into concepts keyed by leaf ID.

  Every record must lie in ``glossary`` (see :func:`_in_glossary`).
  Records repeated across pages are deduplicated by ``(kind, leaf_id)``;
  two records with the same identity but different fields are an error.
  """
  concepts: dict[str, _Concept] = {}
  name_re = _NAME_PATTERNS[kind]
  for record in records:
    resource_name = _field(record, "name").strip()
    match = name_re.fullmatch(resource_name)
    if match is None:
      raise ValueError(
          f"Glossary {kind} record has an unparseable resource name "
          f"{resource_name!r}; expected <glossary>/"
          f"{'categories' if kind == _CATEGORY else 'terms'}/<id>."
      )
    if not _in_glossary(match, glossary, projects):
      message = (
          f"Glossary {kind} {resource_name!r} does not belong to glossary "
          f"{glossary.name!r}."
      )
      if _unpaired_other_form(match, glossary, projects):
        message += (
            f" If {match['project']!r} is the same project as "
            f"{glossary.project!r}, import "
            f"projects/{match['project']}/locations/{glossary.location}"
            f"/glossaries/{glossary.glossary_id} instead so the importer "
            "can pair the two (or pass project_alias to "
            "map_dataplex_glossary)."
        )
      raise ValueError(message)
    concept = _Concept(
        kind=kind,
        leaf_id=match["leaf_id"],
        resource_name=resource_name,
        parent=_field(record, "parent").strip(),
        display_name=_field(record, "display_name").strip(),
        description=_field(record, "description").strip(),
    )
    existing = concepts.get(concept.leaf_id)
    if existing is None:
      concepts[concept.leaf_id] = concept
    elif existing.output_fields() == concept.output_fields():
      summary.repeated_records += 1
    else:
      raise ValueError(
          f"Conflicting records for glossary {kind} {concept.leaf_id!r}: "
          "the same resource ID was returned twice with different fields."
      )
  return concepts


def _assign_entity_names(concepts: list[_Concept], summary: _Summary) -> None:
  """Name every concept ``category_<id>`` / ``term_<id>``.

  The kind prefix keeps the category and term ID spaces apart (and every
  name clear of the ``skos_broader`` relationship name). Resources of the
  same kind whose sanitized IDs coincide all get a
  ``_<sha256(raw id)[:8]>`` suffix. When another entity already has such a
  name, the suffix grows one hex digit at a time up to the full digest,
  and then a ``_<n>`` counter (from 2) is appended. Every step depends
  only on the set of resources, never on their order.
  """
  groups: dict[tuple[str, str], list[_Concept]] = {}
  for concept in concepts:
    groups.setdefault((concept.kind, _sanitize(concept.leaf_id)), []).append(
        concept
    )
  taken: set[str] = set()
  for (kind, base), members in groups.items():
    if len(members) == 1:
      members[0].entity_name = f"{kind}_{base}"
      taken.add(members[0].entity_name)
  for key in sorted(k for k, members in groups.items() if len(members) > 1):
    kind, base = key
    members = groups[key]
    digests = {
        c.leaf_id: hashlib.sha256(c.leaf_id.encode("utf-8")).hexdigest()
        for c in members
    }
    for length in range(_HASH_SUFFIX_LENGTH, 65):
      names = {
          c.leaf_id: f"{kind}_{base}_{digests[c.leaf_id][:length]}"
          for c in members
      }
      unique = set(names.values())
      if len(unique) == len(members) and not unique & taken:
        break
    else:
      # Other names hold every prefix length: append a counter to the full
      # digest, member by member in ID order. Each member skips a finite
      # set of names, so this always ends.
      names = {}
      for concept in sorted(members, key=lambda c: c.leaf_id):
        counter = 2
        candidate = f"{kind}_{base}_{digests[concept.leaf_id]}_{counter}"
        while candidate in taken or candidate in names.values():
          counter += 1
          candidate = f"{kind}_{base}_{digests[concept.leaf_id]}_{counter}"
        names[concept.leaf_id] = candidate
      unique = set(names.values())
    for concept in members:
      concept.entity_name = names[concept.leaf_id]
    taken |= unique
  for (_, base), members in groups.items():
    for concept in members:
      if base != concept.leaf_id:
        summary.sanitized_identifiers += 1
      if len(members) > 1:
        summary.disambiguated_identifiers += 1


def _map_hierarchy(
    concepts: list[_Concept],
    categories: dict[str, _Concept],
    glossary: _GlossaryRef,
    projects: frozenset[str],
    summary: _Summary,
) -> set[tuple[str, str, str]]:
  """Annotate scheme membership and collect ``skos_broader`` edges.

  A parent matches when it lies in ``glossary`` (see :func:`_in_glossary`)
  and, for a category parent, names another category of this import. Any
  other parent, including one in another project, location or glossary,
  is an orphan.
  """
  scheme = glossary.name
  relationships: set[tuple[str, str, str]] = set()
  for concept in concepts:
    concept.annotations["skos:inScheme"] = scheme
    parent = concept.parent
    top = _GLOSSARY_NAME_RE.fullmatch(parent)
    nested = _CATEGORY_NAME_RE.fullmatch(parent)
    parent_category = categories.get(nested["leaf_id"]) if nested else None
    if parent_category is concept:
      parent_category = None
    # The parent this concept would hang from if the parent is in scope.
    target = top or (nested if parent_category is not None else None)
    if target and _in_glossary(target, glossary, projects):
      if top:
        concept.annotations["skos:topConceptOf"] = scheme
      else:
        relationships.add(
            (_SKOS_BROADER, concept.entity_name, parent_category.entity_name)
        )
      continue
    summary.orphan_parents += 1
    if target and _unpaired_other_form(target, glossary, projects):
      summary.unpaired_project_parents += 1
    if parent:
      concept.annotations["dataplex:orphan_parent"] = parent
  return relationships


@dataclasses.dataclass(frozen=True)
class _LinkEnd:
  """One entry reference of a link, resolved against the import."""

  # The imported term it names, if any.
  term: _Concept | None = None
  # How the end is written in an annotation when it is not such a term.
  label: str = ""
  # The service masked the end because the caller may not read it.
  masked: bool = False
  # The end names a glossary term that was not imported.
  unimported_term: bool = False


def _entry_references(link: Any) -> tuple[tuple[str, str], ...] | None:
  """The stripped ``(name, path)`` of each of a link's entry references.

  ``None`` when ``entry_references`` is missing or not a collection.
  """
  references = _raw_field(link, "entry_references")
  if references is None or isinstance(
      references, (str, bytes, bytearray, Mapping)
  ):
    return None
  try:
    return tuple(
        (_field(ref, "name").strip(), _field(ref, "path").strip())
        for ref in references
    )
  except TypeError:
    return None


def _glossary_term_name(entry_name: str) -> str | None:
  """The glossary term resource name an entry reference names, if any.

  That is the entry ID of a ``@dataplex`` catalog entry when the ID is a
  term resource name, or ``entry_name`` itself when it is one.
  """
  entry = _ENTRY_NAME_RE.fullmatch(entry_name)
  if entry is not None and entry["entry_group"] == _GLOSSARY_ENTRY_GROUP:
    entry_name = entry["entry_id"]
  return entry_name if _TERM_NAME_RE.fullmatch(entry_name) else None


def _resolve_link_end(
    reference: tuple[str, str],
    terms: dict[str, _Concept],
    glossary: _GlossaryRef,
    projects: frozenset[str],
    summary: _Summary,
) -> _LinkEnd:
  """Resolve one entry reference to an imported term or an annotation label.

  A term matches under the same rules as a record (see
  :func:`_in_glossary`) and must be one of ``terms``. Any other end keeps
  its term resource name for a glossary term, else its entry name, plus
  ``#<path>`` when it references a path inside the entry.
  """
  name, path = reference
  if name == _MASKED or path == _MASKED:
    return _LinkEnd(masked=True)
  term_name = _glossary_term_name(name)
  if term_name is not None:
    match = _TERM_NAME_RE.fullmatch(term_name)
    if _in_glossary(match, glossary, projects):
      term = terms.get(match["leaf_id"])
      if term is not None:
        return _LinkEnd(term=term)
    elif _unpaired_other_form(match, glossary, projects):
      summary.unpaired_project_link_ends += 1
  label = term_name or name
  return _LinkEnd(
      label=f"{label}#{path}" if path else label,
      unimported_term=term_name is not None,
  )


def _canonical_link_type(link_type: str) -> str:
  """``link_type`` with the system link types project named by its ID.

  Only the exact ``projects/655216118709/locations/global/entryLinkTypes/``
  prefix is rewritten; any other project or location is left as is, so it
  never matches a system type.
  """
  if link_type.startswith(_ENTRY_LINK_TYPE_NUMBER_PREFIX):
    return (
        _ENTRY_LINK_TYPE_PREFIX
        + link_type[len(_ENTRY_LINK_TYPE_NUMBER_PREFIX) :]
    )
  return link_type


def _map_entry_links(
    entry_links: Iterable[Any],
    kinds: tuple[str, ...],
    terms: dict[str, _Concept],
    glossary: _GlossaryRef,
    projects: frozenset[str],
    summary: _Summary,
) -> set[tuple[str, str, str]]:
  """Apply ``synonym``, ``related`` and ``definition`` links to terms.

  Links are deduplicated by resource name (two lookups return a link
  between two terms); a name returned twice with a different type or
  different entry references is an error. A system link type counts as
  the same type whether its project is named by ID (``dataplex-types``)
  or by number (see :func:`_canonical_link_type`). A link of a kind outside
  ``kinds``, a nameless link, or one without exactly two distinct named
  entry references or without an imported term at either end is skipped
  and counted. A ``definition`` between two glossary terms is also
  skipped, even if only one term was imported. Returns the
  ``skos_exactMatch`` and ``skos_related`` edges.
  """
  links: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {}
  for record in entry_links:
    name = _field(record, "name").strip()
    references = _entry_references(record)
    if not name or references is None:
      summary.skipped_links += 1
      continue
    fields = (
        _canonical_link_type(_field(record, "entry_link_type").strip()),
        tuple(sorted(references)),
    )
    if links.setdefault(name, fields) != fields:
      raise ValueError(
          f"Conflicting records for entry link {name!r}: the same resource "
          "name was returned twice with different fields."
      )
  relationships: set[tuple[str, str, str]] = set()
  for name in sorted(links):
    link_type, references = links[name]
    kind = _LINK_KINDS.get(link_type)
    if (
        kind not in kinds
        or len(references) != 2
        or any(not entry_name for entry_name, _ in references)
    ):
      summary.skipped_links += 1
      continue
    first, second = (
        _resolve_link_end(ref, terms, glossary, projects, summary)
        for ref in references
    )
    if first.term is not None and second.term is not None:
      if first.term is second.term or kind == _DEFINITION:
        # A term linked to itself, or a definition without a data asset.
        summary.skipped_links += 1
        continue
      low, high = sorted((first.term, second.term), key=lambda t: t.entity_name)
      relationships.add(
          (_LINK_RELATIONSHIPS[kind], low.entity_name, high.entity_name)
      )
      if kind == _SYNONYM:
        for term, synonym in ((low, high), (high, low)):
          if synonym.display_name and synonym.display_name != term.display_name:
            term.add_link_annotation(_ALT_LABEL, synonym.display_name)
    else:
      if first.term is not None:
        term, other = first.term, second
      elif second.term is not None:
        term, other = second.term, first
      else:
        summary.skipped_links += 1
        continue
      if other.masked:
        term.add_link_annotation(_REDACTED_LINKS, name)
        summary.redacted_links += 1
        continue
      if kind == _DEFINITION and other.unimported_term:
        summary.skipped_links += 1
        continue
      term.add_link_annotation(_LINK_ANNOTATIONS[kind], other.label)
      if kind != _DEFINITION:
        summary.external_link_ends += 1
    summary.imported_links[kind] = summary.imported_links.get(kind, 0) + 1
  return relationships


# Plain (unquoted) scalars are limited to a conservative ASCII shape that
# YAML can only read back as the same string; everything else is quoted.
_PLAIN_SCALAR_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_./@-]*(?: [A-Za-z0-9_./@-]+)*"
)
_PLAIN_KEY_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z_][A-Za-z0-9_]*)?"
)
# Words YAML 1.1 / 1.2 parsers resolve to booleans or null.
_YAML_SPECIAL_WORDS = frozenset(
    {"y", "n", "yes", "no", "true", "false", "on", "off", "null"}
)
# Code points ``json.dumps(..., ensure_ascii=False)`` leaves raw that YAML
# either rejects (DEL, C1 controls, non-characters, lone surrogates) or
# reads as line breaks inside quoted scalars (NEL, LS, PS); a BOM is
# escaped too. They are rewritten as ``\uXXXX`` escapes.
_YAML_UNSAFE_CHARS_RE = re.compile(
    "[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff\ud800-\udfff]"
)


def _quote(value: str) -> str:
  encoded = json.dumps(value, ensure_ascii=False)
  return _YAML_UNSAFE_CHARS_RE.sub(
      lambda m: f"\\u{ord(m.group()):04x}", encoded
  )


def _is_plain_safe(value: str) -> bool:
  if value.lower() in _YAML_SPECIAL_WORDS:
    return False
  try:
    float(value)
  except ValueError:
    return True
  return False


def _yaml_scalar(value: str) -> str:
  if _PLAIN_SCALAR_RE.fullmatch(value) and _is_plain_safe(value):
    return value
  return _quote(value)


def _yaml_key(key: str) -> str:
  if _PLAIN_KEY_RE.fullmatch(key) and _is_plain_safe(key):
    return key
  return _quote(key)


def _emit_annotations(
    lines: list[str], annotations: dict[str, Any], indent: int
) -> None:
  """Append ``annotations``: a string value inline, a list as a block."""
  pad = " " * indent
  for key, value in annotations.items():
    if isinstance(value, list):
      lines.append(f"{pad}{_yaml_key(key)}:")
      lines.extend(f"{pad}  - {_yaml_scalar(item)}" for item in value)
    else:
      lines.append(f"{pad}{_yaml_key(key)}: {_yaml_scalar(value)}")


def _emit_yaml(document: dict[str, Any]) -> str:
  lines = [f"ontology: {_yaml_scalar(document['ontology'])}"]
  if "description" in document:
    lines.append(f"description: {_yaml_scalar(document['description'])}")
  lines.append("annotations:")
  _emit_annotations(lines, document["annotations"], 2)
  lines.append("")
  lines.append("entities:")
  for entity in document["entities"]:
    lines.append(f"  - name: {_yaml_scalar(entity['name'])}")
    lines.append("    abstract: true")
    if "description" in entity:
      lines.append(f"    description: {_yaml_scalar(entity['description'])}")
    lines.append("    annotations:")
    _emit_annotations(lines, entity["annotations"], 6)
  if "relationships" in document:
    lines.append("")
    lines.append("relationships:")
    for rel in document["relationships"]:
      lines.append(f"  - name: {_yaml_scalar(rel['name'])}")
      lines.append("    abstract: true")
      lines.append(f"    from: {_yaml_scalar(rel['from'])}")
      lines.append(f"    to: {_yaml_scalar(rel['to'])}")
  return "\n".join(lines) + "\n"


def _build_document(
    ontology_name: str,
    glossary: Any,
    glossary_ref: _GlossaryRef,
    concepts: list[_Concept],
    relationships: set[tuple[str, str, str]],
) -> dict[str, Any]:
  document: dict[str, Any] = {"ontology": ontology_name}
  description = _field(glossary, "description").strip()
  if description:
    document["description"] = description
  root_annotations = {"dataplex:glossary": glossary_ref.name}
  uid = _field(glossary, "uid").strip()
  if uid:
    root_annotations["dataplex:uid"] = uid
  document["annotations"] = dict(sorted(root_annotations.items()))

  entities = []
  for concept in sorted(concepts, key=lambda c: c.entity_name):
    annotations: dict[str, Any] = dict(concept.annotations)
    annotations["skos:notation"] = concept.leaf_id
    annotations["dataplex:resource"] = concept.resource_name
    if concept.display_name:
      annotations["skos:prefLabel"] = concept.display_name
    for key, values in concept.link_annotations.items():
      ordered = sorted(values)
      annotations[key] = ordered[0] if len(ordered) == 1 else ordered
    entity: dict[str, Any] = {"name": concept.entity_name, "abstract": True}
    if concept.description:
      entity["description"] = concept.description
    entity["annotations"] = dict(sorted(annotations.items()))
    entities.append(entity)
  document["entities"] = entities
  if relationships:
    document["relationships"] = [
        {"name": name, "abstract": True, "from": src, "to": dst}
        for name, src, dst in sorted(relationships)
    ]
  return document


def _format_summary(summary: _Summary) -> str:
  lines = [f"Imported Dataplex glossary: {summary.glossary}"]
  if summary.ontology_name != summary.ontology_name_source:
    lines.append(
        f"Ontology name sanitized: {summary.ontology_name_source!r} -> "
        f"{summary.ontology_name!r}"
    )
  lines.append(
      f"Categories imported as abstract entities: {summary.categories}"
  )
  lines.append(f"Terms imported as abstract entities: {summary.terms}")
  relationship_counts = [
      f"{count} {name}"
      for count, name in (
          (summary.broader_relationships, _SKOS_BROADER),
          (summary.exact_match_relationships, _SKOS_EXACT_MATCH),
          (summary.related_relationships, _SKOS_RELATED),
      )
      if count
  ]
  if relationship_counts:
    lines.append(
        "SKOS relationships imported as abstract: "
        + ", ".join(relationship_counts)
    )
  if summary.link_kinds:
    lines.append(
        "Entry links imported: "
        + ", ".join(
            f"{summary.imported_links.get(kind, 0)} {kind}"
            for kind in summary.link_kinds
        )
    )
    if summary.link_locations:
      lines.append(
          "Entry link locations searched: " + ", ".join(summary.link_locations)
      )
  if summary.external_link_ends:
    lines.append(
        "Synonym and related links to entries outside this import, kept as "
        f"skos:exactMatch / skos:relatedMatch: {summary.external_link_ends}"
    )
  if summary.sanitized_identifiers:
    lines.append(
        "Resource IDs with characters outside [A-Za-z0-9_] replaced by '_' "
        f"(raw IDs kept in skos:notation): {summary.sanitized_identifiers}"
    )
  if summary.disambiguated_identifiers:
    lines.append(
        "Entity names given a hash suffix after a same-kind name collision "
        f"(raw IDs kept in skos:notation): {summary.disambiguated_identifiers}"
    )
  if summary.orphan_parents:
    lines.append(
        "Orphan parents (entity kept in the scheme without a broader edge; "
        f"parent kept as dataplex:orphan_parent): {summary.orphan_parents}"
    )
  if summary.unpaired_project_parents:
    lines.append(
        "Orphan parents naming this glossary under an unverified project ID "
        "or number (if it is the same project, import the glossary by that "
        f"form to pair them): {summary.unpaired_project_parents}"
    )
  if summary.repeated_records:
    lines.append(
        "Identical repeated category/term records deduplicated: "
        f"{summary.repeated_records}"
    )
  if summary.redacted_links:
    lines.append(
        "Entry links not imported because the caller may not read their "
        "other end (masked as '*'; link names kept in "
        f"dataplex:redacted_entry_links): {summary.redacted_links}"
    )
  if summary.unpaired_project_link_ends:
    lines.append(
        "Entry link ends naming this glossary under an unverified project "
        "ID or number (if it is the same project, import the glossary by "
        f"that form to pair them): {summary.unpaired_project_link_ends}"
    )
  if summary.skipped_links:
    lines.append(
        "Entry links skipped (missing name, type not requested or not "
        "supported, no imported term at either end, not two distinct "
        "named entries, or definition between two glossary terms): "
        f"{summary.skipped_links}"
    )
  lines.append(
      "Note: all entities are abstract (SKOS-only), so nothing is bound to "
      "tables. `gm compile` and OntologyRuntime still need a companion "
      "binding; one with no entities is enough for "
      "`gm compile --emit-concept-index --concept-index-table ...`."
  )
  return "\n".join(lines)


def map_dataplex_glossary(
    glossary: GlossaryProtocol,
    categories: Iterable[GlossaryCategoryProtocol],
    terms: Iterable[GlossaryTermProtocol],
    *,
    ontology_name: str | None = None,
    project_alias: str | None = None,
    entry_links: Iterable[EntryLinkProtocol] = (),
    include_links: bool = False,
    include_definitions: bool = False,
    link_locations: Iterable[str] | None = None,
) -> tuple[str, str]:
  """Map a Business Glossary and its categories and terms to ontology YAML.

  Pure: no network calls, no ``google-cloud-dataplex`` import, no I/O.
  Records may be the proto-plus messages returned by
  ``google-cloud-dataplex`` or any objects (or mappings) exposing the same
  fields. Output is canonical: the same glossary content produces
  byte-identical YAML regardless of record order or repeated records.

  Args:
      glossary: The ``Glossary``; ``name`` must be its canonical resource
          name, ``projects/<project>/locations/<location>/glossaries/<id>``.
      categories: The glossary's ``GlossaryCategory`` records.
      terms: The glossary's ``GlossaryTerm`` records.
      ontology_name: Name for the emitted ontology. Stripped, then every
          character outside ``[A-Za-z0-9_]`` is replaced by ``_`` (and a
          leading digit gets a ``_`` prefix). Defaults to the glossary ID,
          sanitized the same way.
      project_alias: The glossary's project under its other form, when the
          caller has verified that both name one project: its project ID
          for a glossary named by project number, or the other way round.
          Records, parents and entry link ends may then use either form.
          By default the project must equal the glossary's exactly, so a
          record from any other project is rejected and a parent in any
          other project is an orphan.
      entry_links: ``EntryLink`` records referencing the glossary's terms,
          as ``LookupEntryLinks`` returns them; a link returned for both
          of its terms, or by lookups in more than one location, may
          appear more than once. See the module docstring for the
          mapping.
      include_links: Import ``synonym`` and ``related`` links.
      include_definitions: Import ``definition`` links.
      link_locations: The locations ``entry_links`` were looked up in,
          as location IDs such as ``global`` or ``us``. With
          ``include_links`` or ``include_definitions`` the summary lists
          them, sorted and without duplicates. Mapping is unchanged; by
          default no location is listed.

  Returns:
      A ``(yaml_text, summary)`` tuple. ``yaml_text`` is an ontology that
      has passed ``load_ontology_from_string``; ``summary`` reports what
      was imported, renamed, deduplicated, skipped, masked, or left as an
      orphan.

  Raises:
      ValueError: Invalid ``ontology_name``, ``project_alias``,
          ``link_locations`` or glossary name, a category or term record
          that is unparseable, outside the glossary, or in conflict with
          another record of the same ID, an entry link record in conflict
          with another of the same name, or a glossary with no categories
          and no terms.
  """
  glossary_ref = _parse_glossary_name(_field(glossary, "name").strip())
  projects = _allowed_projects(glossary_ref, project_alias)
  locations = _link_locations(link_locations, ())
  if ontology_name is not None:
    name = _normalize_ontology_name(ontology_name)
    name_source = ontology_name.strip()
  else:
    name = _ontology_identifier(glossary_ref.glossary_id)
    name_source = glossary_ref.glossary_id

  summary = _Summary(
      glossary=glossary_ref.name,
      ontology_name=name,
      ontology_name_source=name_source,
      link_kinds=_link_kinds(include_links, include_definitions),
      link_locations=locations,
  )
  category_map = _collect_concepts(
      categories, _CATEGORY, glossary_ref, projects, summary
  )
  term_map = _collect_concepts(terms, _TERM, glossary_ref, projects, summary)
  if not category_map and not term_map:
    raise ValueError(
        f"Glossary {glossary_ref.name!r} has no categories or terms to "
        "import; an ontology needs at least one entity."
    )
  summary.categories = len(category_map)
  summary.terms = len(term_map)

  concepts = list(category_map.values()) + list(term_map.values())
  _assign_entity_names(concepts, summary)
  relationships = _map_hierarchy(
      concepts, category_map, glossary_ref, projects, summary
  )
  relationships |= _map_entry_links(
      entry_links,
      summary.link_kinds,
      term_map,
      glossary_ref,
      projects,
      summary,
  )
  relationship_names = [rel_name for rel_name, _, _ in relationships]
  summary.broader_relationships = relationship_names.count(_SKOS_BROADER)
  summary.exact_match_relationships = relationship_names.count(
      _SKOS_EXACT_MATCH
  )
  summary.related_relationships = relationship_names.count(_SKOS_RELATED)

  document = _build_document(
      name, glossary, glossary_ref, concepts, relationships
  )
  yaml_text = _emit_yaml(document)
  # The emitter is hand-written for canonical output; refuse to return
  # text that doesn't read back as exactly the intended document.
  if yaml.safe_load(yaml_text) != document:
    raise RuntimeError(
        "internal error: emitted ontology YAML does not round-trip."
    )
  load_ontology_from_string(yaml_text)
  return yaml_text, _format_summary(summary)


# --------------------------------------------------------------------- #
# API orchestration                                                      #
# --------------------------------------------------------------------- #


def _import_dataplex_v1() -> Any:
  """Import ``google.cloud.dataplex_v1``; only the client factories call it."""
  try:
    return importlib.import_module("google.cloud.dataplex_v1")
  except ImportError as exc:
    raise MissingDataplexDependencyError(
        "google-cloud-dataplex is required for gm import-dataplex-glossary "
        f"({exc}). Install it with: {_INSTALL_HINT}"
    ) from exc


def _construct_client(client_cls: Any) -> Any:
  try:
    return client_cls()
  except Exception as exc:  # noqa: BLE001 - surfaced with context
    raise _api_error("client construction", exc) from exc


def _create_default_glossary_client() -> Any:
  """Build a ``BusinessGlossaryServiceClient``, importing the SDK lazily."""
  dataplex_v1 = _import_dataplex_v1()
  client_cls = getattr(dataplex_v1, "BusinessGlossaryServiceClient", None)
  if client_cls is None:
    raise MissingDataplexDependencyError(
        f"google-cloud-dataplex>={_MIN_DATAPLEX_VERSION} is required: the "
        "installed version has no BusinessGlossaryServiceClient. Upgrade "
        f"with: {_UPGRADE_HINT}"
    )
  return _construct_client(client_cls)


def _create_default_catalog_client() -> Any:
  """Build a ``CatalogServiceClient`` for ``LookupEntryLinks``, lazily.

  ``CatalogServiceClient`` predates ``lookup_entry_links``, so the method
  itself is checked.
  """
  dataplex_v1 = _import_dataplex_v1()
  client_cls = getattr(dataplex_v1, "CatalogServiceClient", None)
  if client_cls is None or not callable(
      getattr(client_cls, "lookup_entry_links", None)
  ):
    raise MissingDataplexDependencyError(
        f"google-cloud-dataplex>={_MIN_DATAPLEX_LINKS_VERSION} is required "
        "for entry links (--include-links / --include-definitions): the "
        "installed version has no CatalogServiceClient.lookup_entry_links. "
        f"Upgrade with: {_UPGRADE_HINT}"
    )
  return _construct_client(client_cls)


def _error_hint(exc: BaseException) -> str:
  names = {cls.__name__ for cls in type(exc).__mro__}
  code = getattr(exc, "code", None)
  http_code = (
      code if isinstance(code, int) and not isinstance(code, bool) else None
  )
  text = str(exc)
  if (
      names & {"PermissionDenied", "Forbidden"}
      or http_code == 403
      or "PERMISSION_DENIED" in text
  ):
    return _PERMISSION_HINT
  if (
      names
      & {
          "Unauthenticated",
          "Unauthorized",
          "DefaultCredentialsError",
          "RefreshError",
      }
      or http_code == 401
      or "UNAUTHENTICATED" in text
  ):
    return _CREDENTIALS_HINT
  return ""


def _api_error(operation: str, exc: BaseException) -> DataplexImportError:
  message = f"Dataplex {operation} failed: {type(exc).__name__}: {exc}"
  hint = _error_hint(exc)
  if hint:
    message = f"{message} {hint}"
  return DataplexImportError(message)


def _call_api(operation: str, fn: Callable[[], Any]) -> Any:
  """Run ``fn``, wrapping every client failure in DataplexImportError.

  Anything the client raises is an API, transport, or credential failure,
  including ``ValueError`` subclasses such as JSON decode errors and
  malformed-credential errors. Only ``DataplexImportError`` (for example
  an incomplete list) and ``MissingDataplexDependencyError`` keep their
  type.
  """
  try:
    return fn()
  except (MissingDataplexDependencyError, DataplexImportError):
    raise
  except Exception as exc:  # noqa: BLE001 - re-raised with context
    raise _api_error(operation, exc) from exc


# Sentinels: an exhausted page iterator (a page itself could be anything,
# even ``None``) and a list result that has no ``pages`` at all.
_NO_PAGE = object()
_NO_PAGES = object()


def _location_values(value: Any) -> Any:
  """Normalize falsy values and a scalar str/bytes/bytearray into a tuple.

  A falsy value gives ``()``. A ``str`` gives a one-item tuple, and
  ``bytes`` or ``bytearray`` give a one-item tuple of the value decoded
  as UTF-8 (invalid bytes replaced). Anything else is returned
  unchanged, even a non-iterable such as ``17``, and the caller decides
  how to treat it.
  """
  if not value:
    return ()
  if isinstance(value, (bytes, bytearray)):
    return (bytes(value).decode("utf-8", "replace"),)
  if isinstance(value, str):
    return (value,)
  return value


def _check_reachable(operation: str, page: Any) -> None:
  """Raise when a list page or its raw service response is incomplete.

  Any entry counts, even a blank one: an empty or whitespace-only marker
  still says the result is partial, so it is shown by its ``repr``.
  """
  unreachable = list(
      _location_values(getattr(page, "unreachable_locations", None))
  )
  raw_page = getattr(page, "raw_page", None)
  if isinstance(raw_page, Mapping):
    unreachable.extend(_location_values(raw_page.get("unreachableLocations")))
    unreachable.extend(_location_values(raw_page.get("unreachable_locations")))
  else:
    raw_unreachable = _location_values(
        getattr(raw_page, "unreachable_locations", None)
    )
    try:
      raw_unreachable = iter(raw_unreachable)
    except TypeError:
      pass
    else:
      unreachable.extend(raw_unreachable)
  if unreachable:
    shown = sorted({str(loc).strip() or repr(loc) for loc in unreachable})
    raise DataplexImportError(
        f"Dataplex {operation} could not reach location(s) "
        f"{', '.join(shown)}, so its result is incomplete; refusing to emit "
        "a partial ontology. Retry the import later."
    )


def _plain_page_items(operation: str, page: Any) -> Iterable[Any]:
  """Return the items of a page that is a plain collection of items."""
  if not isinstance(page, (str, bytes, bytearray, Mapping)):
    try:
      return iter(page)
    except TypeError:
      pass
  raise DataplexImportError(
      f"Dataplex {operation} returned a page that is not a collection of "
      "items; refusing to emit a partial ontology."
  )


def _has_list_page_token(page: Any) -> bool:
  """Check a list page and its raw response for a non-empty string token."""
  token = _raw_field(page, "next_page_token")
  if isinstance(token, str) and token:
    return True
  raw_page = getattr(page, "raw_page", None)
  if isinstance(raw_page, Mapping):
    return any(
        isinstance(token, str) and token
        for token in (
            raw_page.get("nextPageToken"),
            raw_page.get("next_page_token"),
        )
    )
  token = _raw_field(raw_page, "next_page_token")
  return isinstance(token, str) and bool(token)


def _raise_unfinished_pager(operation: str) -> None:
  raise DataplexImportError(
      f"Dataplex {operation} pager ended with a non-empty next page "
      "token; refusing to emit a partial ontology."
  )


def _check_pager_token(operation: str, pager: Any) -> None:
  """Fail if the pager itself still holds a non-empty string token."""
  token = getattr(pager, "next_page_token", None)
  if isinstance(token, str) and token:
    _raise_unfinished_pager(operation)


def _collect_pager_items(operation: str, pager: Any, items_attr: str) -> list:
  """Read every item of a list call, refusing partial results.

  A GAPIC pager's ``pages`` yields the raw ``List...Response`` messages,
  each holding its items in ``items_attr`` and, in
  ``unreachable_locations``, the locations the service could not read.
  Any such location, on any page, means the result is incomplete, so this
  raises instead of returning it. A page's ``raw_page`` service response,
  kept by google.api_core as an object or decoded JSON mapping, is checked
  too. The pages are read as such responses when the result exposes
  response fields itself, as a GAPIC pager does, or its first page has
  ``items_attr`` or ``unreachable_locations``: then
  a page without ``items_attr`` is an error, never an empty page. A
  result without ``pages`` is read item by item, and one whose pages are
  plain collections of items is read page by page.

  ``pages`` is iterated once. The first page, read to tell the two shapes
  apart, is kept and read with the rest of the same iterator, so no page
  is lost or read twice even when ``pages`` can be walked only once. When
  page iteration ends, a remaining non-empty string token fails the
  import. List pagers ignore non-string tokens. An empty restartable
  ``pages`` iterable falls back to item iteration and checks the pager's
  token after reading the items. Other item-iteration fallbacks skip the
  check.

  Raises:
      DataplexImportError: A page reports unreachable locations, a
          response page lacks ``items_attr``, a plain page is not a
          collection of items, or a non-empty string token remains on the
          final page, its raw response, or the pager after iteration.
  """
  pages_attr = getattr(pager, "pages", _NO_PAGES)
  if pages_attr is _NO_PAGES:
    return list(pager)
  # A GAPIC pager also exposes the current response's fields.
  response_like = hasattr(pager, items_attr) or hasattr(
      pager, "unreachable_locations"
  )
  try:
    pages = iter(pages_attr)
  except TypeError:
    if not response_like:
      return list(pager)
    raise DataplexImportError(
        f"Dataplex {operation} returned pages that cannot be iterated; "
        "refusing to emit a partial ontology."
    ) from None
  # An iterator is its own iterator, and can be consumed only once.
  single_use = pages is pages_attr
  page = next(pages, _NO_PAGE)
  if page is _NO_PAGE:
    fallback_items = [] if single_use else list(pager)
    _check_pager_token(operation, pager)
    return fallback_items
  plain = (
      not response_like
      and not hasattr(page, items_attr)
      and not hasattr(page, "unreachable_locations")
  )
  items: list[Any] = []
  while True:
    # First, so a page that reports unreachable locations always fails as
    # incomplete, whatever else it holds.
    _check_reachable(operation, page)
    if plain:
      items.extend(_plain_page_items(operation, page))
    elif not hasattr(page, items_attr):
      raise DataplexImportError(
          f"Dataplex {operation} returned an unexpected page object "
          f"without {items_attr!r}; refusing to emit a partial ontology."
      )
    else:
      items.extend(getattr(page, items_attr) or ())
    next_page = next(pages, _NO_PAGE)
    if next_page is _NO_PAGE:
      break
    page = next_page
  if _has_list_page_token(page):
    _raise_unfinished_pager(operation)
  _check_pager_token(operation, pager)
  return items


def _page_entry_links(page: Any) -> Iterable[Any]:
  """The ``entry_links`` of one ``LookupEntryLinksResponse`` page."""
  if not hasattr(page, "entry_links"):
    raise DataplexImportError(
        "Dataplex LookupEntryLinks returned an unexpected page object "
        "without 'entry_links'; refusing to emit a partial ontology."
    )
  # Passed as it is: a falsy value that isn't a collection (``None``,
  # ``0``, ``""``) is an unreadable page, not an empty one. An empty
  # repeated field is still an iterable, so real pages read as before.
  try:
    return _plain_page_items("LookupEntryLinks", page.entry_links)
  except DataplexImportError:
    raise DataplexImportError(
        "Dataplex LookupEntryLinks returned a page whose 'entry_links' is "
        "not a collection of items; refusing to emit a partial ontology."
    ) from None


def _next_page_token(page: Any, tokens: set[str]) -> str:
  """A lookup page's ``next_page_token``, checked against ``tokens``.

  A token is added to ``tokens`` the first time it is seen. A token seen
  before would request a page already read, again and again, so it
  raises instead.

  An unset token (missing, ``None`` or empty) ends the lookup. A token
  that is set but isn't a string can't be followed, so it raises instead
  of being read as the last page.

  Raises:
      DataplexImportError: The token is not a string, or is in ``tokens``
          already.
  """
  token = _raw_field(page, "next_page_token")
  if token is None:
    return ""
  if not isinstance(token, str):
    raise DataplexImportError(
        "Dataplex LookupEntryLinks returned a page token that is not a "
        f"string ({type(token).__name__}); refusing to emit a partial "
        "ontology."
    )
  if token:
    if token in tokens:
      raise DataplexImportError(
          "Dataplex LookupEntryLinks returned the same page token twice; "
          "refusing to emit a partial ontology."
      )
    tokens.add(token)
  return token


def _entry_link_pages(
    client: Any, request: Mapping[str, Any]
) -> Iterator[Iterable[Any]]:
  """Yield the pages of one ``LookupEntryLinks`` lookup, lazily.

  A GAPIC pager's ``pages`` requests each next page only when advanced.
  A ``LookupEntryLinksResponse`` is followed by its ``next_page_token``,
  repeating the request otherwise unchanged, as the API requires. Any
  other result must be a plain collection of links, read as one page.

  Each page's ``next_page_token`` is checked as the page arrives, before
  its links are read: a token that repeats fails the lookup before it is
  requested again (a pager would follow it forever), and before the
  repeated links could be mistaken for more links than the limit.

  Raises:
      DataplexImportError: The pages can't be iterated, a page has no
          ``entry_links`` or its ``entry_links`` is not a collection of
          links, a page token repeats or is set but isn't a string, a
          non-empty string token remains on the final page (or on the
          pager itself if it yields no pages), or the result is not a
          collection of links.
  """
  result = client.lookup_entry_links(request=dict(request))
  tokens: set[str] = set()
  pages = getattr(result, "pages", _NO_PAGES)
  if pages is not _NO_PAGES:
    try:
      pages = iter(pages)
    except TypeError:
      raise DataplexImportError(
          "Dataplex LookupEntryLinks returned pages that cannot be "
          "iterated; refusing to emit a partial ontology."
      ) from None
    token = ""
    saw_page = False
    for page in pages:
      saw_page = True
      token = _next_page_token(page, tokens)
      yield _page_entry_links(page)
    if not saw_page:
      # No page to read a token from: check the pager's own token, as
      # list pagers do.
      _check_pager_token("LookupEntryLinks", result)
    if token:
      raise DataplexImportError(
          "Dataplex LookupEntryLinks pager ended with a non-empty next "
          "page token; refusing to emit a partial ontology."
      )
    return
  if not hasattr(result, "entry_links"):
    yield _plain_page_items("LookupEntryLinks", result)
    return
  while True:
    token = _next_page_token(result, tokens)
    yield _page_entry_links(result)
    if not token:
      return
    result = client.lookup_entry_links(request={**request, "page_token": token})


def _read_entry_links(
    client: Any, request: Mapping[str, Any], limit: int
) -> list[Any]:
  """Read the links of one lookup, stopping once ``limit`` are in hand.

  Pages are requested one at a time, so no page past the ``limit``-th
  link is ever requested.
  """
  links: list[Any] = []
  for page in _entry_link_pages(client, request):
    for link in page:
      links.append(link)
      if len(links) >= limit:
        return links
  return links


_LOOKUP_ERROR_PREFIX = "Dataplex LookupEntryLinks "


def _lookup_with_context(
    term_name: str, location: str, read: Callable[[], list[Any]]
) -> list[Any]:
  """Run one term's lookup in one location, naming both in any failure.

  On a glossary with many terms, an error that names only the operation
  can't be traced to a lookup, so the term's resource name and the
  location searched follow the operation name (never the page token). A
  client failure keeps its exception as the cause and its permission or
  credentials hint. A page that can't be read, raised here as
  ``DataplexImportError``, is raised again with the same context.
  """
  context = f"for term {term_name!r} in location {location!r}"
  try:
    return _call_api(f"LookupEntryLinks {context}", read)
  except DataplexImportError as exc:
    message = str(exc)
    if not message.startswith(_LOOKUP_ERROR_PREFIX) or message.startswith(
        _LOOKUP_ERROR_PREFIX + context
    ):
      raise
    raise DataplexImportError(
        f"{_LOOKUP_ERROR_PREFIX}{context} "
        f"{message[len(_LOOKUP_ERROR_PREFIX):]}"
    ) from exc


def _lookup_term_links(
    catalog_client: Any,
    glossary: _GlossaryRef,
    term_ids: Iterable[str],
    kinds: tuple[str, ...],
    max_links_per_term: int,
    link_locations: tuple[str, ...],
) -> list[Any]:
  """Look up the entry links of every term, in term ID order.

  ``LookupEntryLinks`` finds only the links stored in the location it is
  asked about, so each term is looked up once in each of
  ``link_locations``, in that order, always as its own catalog entry,
  which is in the glossary's location, and filtered to the link types of
  ``kinds``. One link past ``max_links_per_term`` is requested, so a page
  tells a complete lookup from a truncated one: the page size is
  ``max_links_per_term + 1``, at most 10 (the API maximum).

  Raises:
      DataplexImportError: A lookup failed or could not be read, or a term
          has more than ``max_links_per_term`` links in one location.
  """
  entry_location = f"projects/{glossary.project}/locations/{glossary.location}"
  link_types = [_ENTRY_LINK_TYPE_PREFIX + kind for kind in kinds]
  page_size = min(_LOOKUP_PAGE_SIZE_LIMIT, max_links_per_term + 1)
  links: list[Any] = []
  for term_id in sorted(term_ids):
    term_name = f"{glossary.name}/terms/{term_id}"
    entry = (
        f"{entry_location}/entryGroups/{_GLOSSARY_ENTRY_GROUP}/entries/"
        f"{term_name}"
    )
    for location in link_locations:
      request = {
          "name": f"projects/{glossary.project}/locations/{location}",
          "entry": entry,
          "entry_link_types": list(link_types),
          "page_size": page_size,
      }
      found = _lookup_with_context(
          term_name,
          location,
          functools.partial(
              _read_entry_links, catalog_client, request, max_links_per_term + 1
          ),
      )
      if len(found) > max_links_per_term:
        raise DataplexImportError(
            f"Dataplex LookupEntryLinks found more than {max_links_per_term} "
            f"entry links for term {term_name!r} in location {location!r}, "
            "the limit per term and location (max_links_per_term, "
            "--max-links-per-term), so its links would be incomplete; "
            "refusing to emit a partial ontology. Raise the limit to import "
            "them all."
        )
      links.extend(found)
  return links


def _verified_project_alias(
    requested: _GlossaryRef, returned: _GlossaryRef
) -> str | None:
  """Check that ``GetGlossary`` returned the requested glossary.

  The location and glossary ID must be equal. The project must be equal
  too, or be the same project under its other form: a request by project
  ID answered with a name by project number (or the other way round),
  which the service itself resolved, so the pair is verified.

  Returns:
      The requested project when the two forms differ (the verified alias
      of the returned project), else ``None``.

  Raises:
      ValueError: The response names another location, glossary ID, or
          project.
  """
  same_project = returned.project == requested.project or (
      _is_project_number(returned.project)
      != _is_project_number(requested.project)
  )
  if not same_project or (returned.location, returned.glossary_id) != (
      requested.location,
      requested.glossary_id,
  ):
    raise ValueError(
        f"GetGlossary for {requested.name!r} returned {returned.name!r}, "
        "which names a different glossary; nothing was listed."
    )
  return requested.project if returned.project != requested.project else None


@dataclasses.dataclass(frozen=True)
class _GlossaryRecord:
  name: str
  uid: str
  description: str


def import_dataplex_glossary(
    glossary_name: str,
    *,
    ontology_name: str | None = None,
    include_links: bool = False,
    include_definitions: bool = False,
    max_links_per_term: int = _DEFAULT_MAX_LINKS_PER_TERM,
    link_locations: Iterable[str] | None = None,
    glossary_client: BusinessGlossaryClientProtocol | None = None,
    catalog_client: CatalogServiceClientProtocol | None = None,
) -> tuple[str, str]:
  """Fetch a Business Glossary from Dataplex and map it to ontology YAML.

  Calls ``GetGlossary`` and checks that the response names the requested
  glossary (the same location and glossary ID, and the same project or
  the same project under its other form) before listing the glossary's
  categories and terms under its canonical name, all pages; a response
  without a resource name is rejected before anything is listed. A
  request by project ID answered by project number (or the other way
  round) verifies that pair, so records and parents may use either form.

  With ``include_links`` or ``include_definitions``, the category and term
  records are checked first, and then each term's entry links are looked
  up with ``LookupEntryLinks``: one lookup per term in each location of
  ``link_locations`` (by default only the glossary's location), in term
  resource-name order and then location order, filtered to the requested
  link types, reading at most ``max_links_per_term`` links per lookup in
  pages of at most 10. A term with more links in one location fails the
  import. A link stored in a location that is not searched is not found,
  so the summary lists the locations searched. Without either flag no
  lookup is made and no catalog client is built.

  Mapping, YAML emission, and validation are delegated to
  :func:`map_dataplex_glossary`. Read-only:
  ``roles/dataplex.catalogViewer`` is sufficient.

  Args:
      glossary_name: Glossary resource name,
          ``projects/<project>/locations/<location>/glossaries/<id>``.
      ontology_name: See :func:`map_dataplex_glossary`.
      include_links: Import ``synonym`` and ``related`` entry links.
      include_definitions: Import ``definition`` entry links.
      max_links_per_term: Most entry links read per term in each location;
          a term with more fails the import instead of being cut short.
      link_locations: The locations to look entry links up in, as
          location IDs such as ``global``, ``us`` or ``us-central1``;
          each is searched once, in sorted order, in the glossary's
          project. ``LookupEntryLinks`` finds only the links stored in
          the location it is asked about: a ``definition`` link is stored
          in its data asset's location, and a ``synonym`` or ``related``
          link in the location of the term it was created from, which may
          belong to another glossary. Defaults to the glossary's location
          when ``None`` or empty; when given, the glossary's location is
          searched only if it is listed. Affects only lookups made with
          ``include_links`` or ``include_definitions`` and is validated on
          every call.
      glossary_client: Optional ``BusinessGlossaryServiceClient`` or a
          compatible fake. When omitted, one is created from Application
          Default Credentials (requires ``google-cloud-dataplex``).
      catalog_client: Optional ``CatalogServiceClient`` or a compatible
          fake, used only for entry links. When omitted and links are
          requested, one is created from Application Default Credentials
          (requires ``google-cloud-dataplex>=2.17.0``).

  Returns:
      ``(yaml_text, summary)``, as returned by
      :func:`map_dataplex_glossary`.

  Raises:
      ValueError: Invalid arguments, a ``GetGlossary`` response without a
          glossary resource name or naming another glossary, or invalid
          glossary content (see :func:`map_dataplex_glossary`).
      MissingDataplexDependencyError: A client was not injected and
          ``google-cloud-dataplex`` is missing or too old: 2.12.0 for the
          glossary reads, 2.17.0 for entry links.
      DataplexImportError: A Dataplex API, transport, or authentication
          call failed, a list page reported unreachable locations or
          could not be read, a list pager ended with a non-empty string
          token, a lookup could not be read or had invalid or incomplete
          pagination (see ``CatalogServiceClientProtocol``), or a term
          has more than ``max_links_per_term`` entry links in one location.
  """
  requested, locations = _checked_arguments(
      glossary_name, ontology_name, max_links_per_term, link_locations
  )
  kinds = _link_kinds(include_links, include_definitions)
  # The catalog client comes first: an SDK without lookup_entry_links is
  # reported there, whether or not credentials are available to build the
  # glossary client.
  if kinds and catalog_client is None:
    catalog_client = _create_default_catalog_client()
  if glossary_client is None:
    glossary_client = _create_default_glossary_client()

  glossary = _call_api(
      "GetGlossary",
      lambda: glossary_client.get_glossary(request={"name": glossary_name}),
  )
  canonical_name = _field(glossary, "name").strip()
  if not canonical_name:
    raise ValueError(
        f"GetGlossary for {glossary_name!r} returned no glossary resource "
        "name; nothing was listed."
    )
  try:
    returned = _parse_glossary_name(canonical_name)
  except ValueError:
    raise ValueError(
        f"GetGlossary for {glossary_name!r} returned the unexpected resource "
        f"name {canonical_name!r}; nothing was listed."
    ) from None
  project_alias = _verified_project_alias(requested, returned)

  categories = _call_api(
      "ListGlossaryCategories",
      lambda: _collect_pager_items(
          "ListGlossaryCategories",
          glossary_client.list_glossary_categories(
              request={"parent": canonical_name}
          ),
          "categories",
      ),
  )
  terms = _call_api(
      "ListGlossaryTerms",
      lambda: _collect_pager_items(
          "ListGlossaryTerms",
          glossary_client.list_glossary_terms(
              request={"parent": canonical_name}
          ),
          "terms",
      ),
  )
  record = _GlossaryRecord(
      name=canonical_name,
      uid=_field(glossary, "uid"),
      description=_field(glossary, "description"),
  )
  entry_links: list[Any] = []
  if kinds:
    # Check the records the way the mapping will, so no lookup is spent on
    # a glossary that can't be imported.
    projects = _allowed_projects(returned, project_alias)
    _collect_concepts(categories, _CATEGORY, returned, projects, _Summary())
    term_map = _collect_concepts(terms, _TERM, returned, projects, _Summary())
    entry_links = _lookup_term_links(
        catalog_client,
        returned,
        term_map,
        kinds,
        max_links_per_term,
        locations,
    )
  return map_dataplex_glossary(
      record,
      categories,
      terms,
      ontology_name=ontology_name,
      project_alias=project_alias,
      entry_links=entry_links,
      include_links=include_links,
      include_definitions=include_definitions,
      link_locations=locations,
  )
