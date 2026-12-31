# Ontology User Manual

## Table of Contents

### Part 1: Guide
- [What Is an Ontology?](#what-is-an-ontology)
- [Why Use an Ontology?](#why-use-an-ontology)
- [How This Project Uses Ontologies](#how-this-project-uses-ontologies)
- [Writing an Ontology](#writing-an-ontology)
  - [Naming and versioning](#naming-and-versioning)
  - [Defining entities](#defining-entities)
  - [Defining relationships](#defining-relationships)
  - [Property types](#property-types)
  - [Derived properties](#derived-properties)
  - [Relationship keys](#relationship-keys)
  - [Metadata](#metadata)
- [Writing a Binding](#writing-a-binding)
  - [Structure](#structure)
  - [Mapping entities](#mapping-entities)
  - [Mapping relationships](#mapping-relationships)
- [Installing the CLI](#installing-the-cli)
- [Validating and Compiling](#validating-and-compiling)
  - [Validate](#validate)
  - [Compile](#compile)
- [Importing from OWL](#importing-from-owl)
  - [Prerequisites](#prerequisites)
  - [Basic usage](#basic-usage)
  - [What maps to what](#what-maps-to-what)
  - [Namespace filtering](#namespace-filtering)
  - [FILL_IN placeholders](#fill_in-placeholders)
  - [Drop annotations](#drop-annotations)
- [Importing from a Dataplex Business Glossary](#importing-from-a-dataplex-business-glossary)
  - [Dataplex prerequisites](#dataplex-prerequisites)
  - [Importing a glossary](#importing-a-glossary)
  - [Glossary mapping](#glossary-mapping)
  - [Entity names and collisions](#entity-names-and-collisions)
  - [Entry links](#entry-links)
  - [From glossary to concept index](#from-glossary-to-concept-index)
- [Scaffolding a New Project](#scaffolding-a-new-project)
- [End-to-End Walkthrough](#end-to-end-walkthrough)

### Part 2: Reference
- [Ontology YAML Schema](#ontology-yaml-schema)
- [Binding YAML Schema](#binding-yaml-schema)
- [CLI Reference](#cli-reference)
- [Ontology Validation Rules](#ontology-validation-rules)
- [Binding Validation Rules](#binding-validation-rules)
- [Compilation Details](#compilation-details)

---

## Part 1: Guide

### What Is an Ontology?

An **ontology** is a formal, explicit specification of a shared conceptualization of a domain. In practical terms, it defines:

- **Entity types** (classes) — the kinds of things that exist in the domain (Customer, Order, Product)
- **Properties** (attributes) — typed data each entity carries (name: string, amount: decimal)
- **Relationships** — how entity types connect to each other (Customer *places* Order, Order *contains* Product)
- **Constraints** — rules about uniqueness, cardinality, valid values, and type hierarchies

The key distinction from a database schema is that an ontology captures **meaning**, not just structure. It answers "what does this data represent in the real world?" rather than "what columns does this table have?" This makes ontologies portable across different storage backends — the same ontology can be realized on BigQuery, Spanner, or any other data warehouse.

### Why Use an Ontology?

- **Shared vocabulary** — teams agree on what "Account", "Transaction", or "Security" means, preventing ambiguity across systems.
- **Backend independence** — the logical model is defined once and can be mapped to different physical storage systems without changing the model itself.
- **Semantic grounding for AI** — ontologies constrain LLM outputs to well-typed entities and relationships, reducing hallucination and enabling structured multi-hop reasoning over knowledge graphs.
- **Evolvable schemas** — annotations and metadata let you enrich a domain model without breaking existing definitions.

### How This Project Uses Ontologies

In this project, an ontology is authored as a YAML file that describes a domain as a **property graph**: entity types become nodes, relationship types become edges, and both carry typed properties. The ontology is deliberately **backend-neutral** — it defines *what* exists, never *where* the data lives.

A separate **binding** document handles the physical mapping: it attaches ontology entities and properties to concrete BigQuery tables and columns.

Together, the two produce executable DDL:

```
ontology  +  binding  →  CREATE PROPERTY GRAPH DDL
```

This separation means the same ontology can have multiple bindings — one per environment, backend, or data source — without duplicating the logical model.

| Artifact | File convention | Purpose |
|----------|----------------|---------|
| Ontology | `*.ontology.yaml` | Logical graph schema (what exists) |
| Binding | `*.binding.yaml` | Physical table mapping (where it lives) |
| DDL | `*.sql` | BigQuery `CREATE PROPERTY GRAPH` statement |

The `gm` CLI validates and compiles these files.

---

### Writing an Ontology

An ontology YAML file has four main parts: a name, entities, relationships, and optional metadata.

#### Naming and versioning

Every ontology starts with a name. Bindings reference this name to find their companion ontology:

```yaml
ontology: finance
version: 0.1
```

#### Defining entities

Entities are the node types in your graph. Each entity needs a name, a primary key, and its properties:

```yaml
entities:
  - name: Account
    keys:
      primary: [account_id]
    properties:
      - name: account_id
        type: string
      - name: opened_at
        type: timestamp
```

The `primary` key tells the system how to uniquely identify each Account. Every key column must be a declared property.

#### Defining relationships

Relationships connect entities. They have a `from` (source) and `to` (destination) entity, and optionally their own properties:

```yaml
relationships:
  - name: HOLDS
    from: Account
    to: Security
    cardinality: many_to_many
    properties:
      - name: as_of
        type: timestamp
      - name: quantity
        type: double
```

#### Property types

Properties have a `name` and a `type`. The eleven supported types are: `string`, `bytes`, `integer`, `double`, `numeric`, `boolean`, `date`, `time`, `datetime`, `timestamp`, and `json`. These are logical types — backend-specific mapping happens at binding time.

#### Derived properties

A property can compute its value from other properties on the same entity using a BigQuery SQL expression. Mark it with `expr:`:

```yaml
properties:
  - name: first_name
    type: string
  - name: last_name
    type: string
  - name: full_name
    type: string
    expr: "first_name || ' ' || last_name"
```

Derived properties do not appear in the binding — the compiler substitutes the expression with bound column names automatically.

#### Relationship keys

Relationships have three options for keys:

- **`primary`** — the edge has its own standalone identity (e.g. a `TRANSFER` keyed by `transaction_id`). The DDL KEY uses the bound primary columns only.
- **`additional`** — the edge is unique within an endpoint pair (e.g. `HOLDS` keyed by `as_of`, meaning for a given account-security pair, no two holdings share the same `as_of` date). The DDL KEY becomes `(from_columns, to_columns, additional_columns)`.
- **No keys** — the DDL defaults to using the endpoint pair `(from_columns, to_columns)` as the KEY. This means each pair of endpoints can have at most one edge. If you actually need multiple edges between the same pair of nodes, declare `keys.additional` with a discriminator property.

`primary` and `additional` are mutually exclusive.

```yaml
# Standalone identity — KEY is (transaction_id)
- name: TRANSFER
  keys:
    primary: [transaction_id]
  from: Account
  to: Account

# Endpoint-extended — KEY is (from, to, as_of)
- name: HOLDS
  keys:
    additional: [as_of]
  from: Account
  to: Security

# No keys — KEY defaults to (from, to), one edge per endpoint pair
- name: RELATED_TO
  from: Party
  to: Party
```

#### Inheritance (under development)

The ontology YAML schema includes an `extends` field on entities and relationships for modeling "is-a" type hierarchies (e.g. `Person extends Party`). This feature is partially implemented: the loader validates inheritance rules, but the compiler does not yet support it. Using `extends` will pass `gm validate` but fail on `gm compile`. For now, define each entity and relationship independently without `extends`.

#### Metadata

You can attach descriptions, synonyms, and free-form annotations to any element:

```yaml
ontology: finance
description: Party, account, and security model for finance domain.
synonyms:
  - finance-core
annotations:
  doc_id: "FIBO-001"
  audit_tags:
    - "HIPAA"
    - "GDPR"
```

Annotations are consumed by downstream tools (catalogs, lineage, search) without the ontology needing to understand them. Values are strings or lists of strings.

---

### Writing a Binding

A binding attaches your ontology to physical BigQuery tables and columns. It answers the question the ontology deliberately leaves open: "where does this data actually live?"

#### Structure

A binding names itself, references an ontology, declares a target, and maps entities and relationships:

```yaml
binding: finance-bq-prod
ontology: finance
target:
  backend: bigquery
  project: my-project
  dataset: finance
```

The `ontology` field is the ontology's name (not a file path).

#### Mapping entities

For each entity you want to realize, specify the BigQuery table and map every non-derived property to a physical column:

```yaml
entities:
  - name: Account
    source: raw.accounts
    properties:
      - name: account_id
        column: acct_id
      - name: opened_at
        column: created_ts
```

You must bind **every** non-derived property — no cherry-picking. Derived properties (those with `expr:`) must **not** appear in the binding. You may omit entire entities from the binding; they simply won't be part of this target.

#### Mapping relationships

Relationships additionally need `from_columns` and `to_columns` to specify which columns in the edge table carry the endpoint keys:

```yaml
relationships:
  - name: HOLDS
    source: raw.holdings
    from_columns: [account_id]
    to_columns: [security_id]
    properties:
      - name: as_of
        column: snapshot_date
      - name: quantity
        column: qty
```

The arity (number of columns) of `from_columns` must match the source entity's primary key length, and likewise for `to_columns`.

---

### Installing the CLI

Install the package to get the `gm` command:

```bash
pip install bigquery-agent-analytics
```

To verify the installation:

```bash
gm --help
```

For local development, install in editable mode from the repo root:

```bash
pip install -e .
```

If you plan to use `gm import-owl`, install with the OWL extra:

```bash
pip install bigquery-agent-analytics[owl]

# or, in editable mode:
pip install -e '.[owl]'
```

If you plan to use `gm import-dataplex-glossary`, install with the Dataplex extra (it adds `google-cloud-dataplex>=2.17.0`; 2.12.0 or later is enough to import a glossary without its entry links):

```bash
pip install 'bigquery-agent-analytics[dataplex]'

# or, in editable mode:
pip install -e '.[dataplex]'
```

---

### Validating and Compiling

The `gm` CLI validates and compiles your files.

#### Validate

Run `gm validate` on any ontology or binding file. The file kind is auto-detected:

```bash
gm validate finance.ontology.yaml
gm validate finance.binding.yaml
```

Success produces no output (exit code 0). Errors print to stderr with file, location, and rule:

```
finance.ontology.yaml:0:0: ontology-validation — Duplicate entity name: 'Account'
```

When validating a binding, the companion ontology is auto-discovered (`finance.ontology.yaml` next to the binding). Override with `--ontology PATH`.

#### Compile

Run `gm compile` on a binding file to produce `CREATE PROPERTY GRAPH` DDL:

```bash
# Print to stdout
gm compile finance.binding.yaml

# Write to file
gm compile finance.binding.yaml -o graph_ddl.sql

# Pipe directly to BigQuery
gm compile finance.binding.yaml | bq query --use_legacy_sql=false -
```

Compilation validates both files first — any error prevents DDL output.

---

### Importing from OWL

If your domain is already modeled as an OWL ontology, you can import it into `ontology.yaml` format instead of writing it by hand.

#### Prerequisites

The OWL importer requires `rdflib`, which is an optional dependency. Install it with:

```bash
pip install 'bigquery-agent-analytics[owl]'
```

#### Basic usage

```bash
gm import-owl finance.ttl \
  --include-namespace "https://example.com/finance#" \
  -o finance.ontology.yaml
```

This reads the Turtle file, keeps only classes and properties in the given namespace, and writes the resulting ontology YAML. A drop summary of excluded or unsupported OWL features is printed to stderr.

Multiple source files and namespace prefixes are supported:

```bash
gm import-owl core.ttl extensions.ttl \
  --include-namespace "https://example.com/core#" \
  --include-namespace "https://example.com/ext#" \
  -o combined.ontology.yaml
```

Use `--format ttl` or `--format rdfxml` to override parser auto-detection from the file extension.

#### What maps to what

| OWL construct | Ontology equivalent |
|---|---|
| `owl:Class` | Entity |
| `owl:DatatypeProperty` with domain and range | Property on the domain entity |
| `owl:ObjectProperty` with domain and range | Relationship (from domain, to range) |
| `rdfs:subClassOf` (single parent) | `extends` on entity |
| `rdfs:subPropertyOf` (single parent) | `extends` on relationship |
| `owl:hasKey` | `keys.primary` |
| `owl:FunctionalProperty` | `cardinality: many_to_one` (object properties only) |
| `rdfs:label` | `description` |
| `rdfs:comment` | Appended to `description` |
| `skos:Concept`, `skos:broader`, `skos:definition`, etc. | See **Importing SKOS** below |
| Dublin Core / other literal predicates | `annotations` (keyed `prefix:local`, or full IRI when the namespace has no bound prefix) |

XSD datatypes are mapped to ontology types: `xsd:string` to `string`, `xsd:integer` to `integer`, `xsd:decimal` to `numeric`, `xsd:boolean` to `boolean`, `xsd:date` to `date`, `xsd:dateTime` to `timestamp`, and so on.

#### Namespace filtering

The `--include-namespace` flag is required and acts as an allow-list. Only OWL classes and properties whose IRIs start with one of the given namespace prefixes are included in the output. Everything else is excluded.

This is important because most OWL files import many external vocabularies (upper ontologies, SKOS, Dublin Core) that you typically don't want in your property graph. The namespace filter lets you select just the classes you care about.

For example, a FIBO (Financial Industry Business Ontology) module might import hundreds of classes from foundational vocabularies, but with `--include-namespace "https://spec.edmcouncil.org/fibo/ontology/FBC/"` you get only the financial business classes.

Excluded items are not silently lost:

- The drop summary on stderr counts excluded classes and properties per namespace.
- Cross-boundary references from kept entities are recorded as annotations (e.g., `owl:subClassOf_excluded: https://example.com/upper#Agent`).

#### FILL_IN placeholders

When the OWL source is ambiguous or incomplete, the importer emits `FILL_IN` as a placeholder value with a YAML comment explaining what to do. Three situations produce placeholders:

1. **Missing primary key.** The class has no `owl:hasKey` declaration. The importer lists candidate data properties in a comment:

   ```yaml
   - name: Account
     # no owl:hasKey in OWL source
     # candidate data properties: account_id, external_ref
     keys:
       primary: [FILL_IN]
   ```

2. **Multiple parent classes.** The class has more than one `rdfs:subClassOf` parent. Since the ontology model supports single inheritance, you must pick one:

   ```yaml
   - name: JointAccount
     # multi-parent: rdfs:subClassOf [Account, Organization]
     extends: FILL_IN
   ```

3. **Multiple domain or range.** A property has multiple `rdfs:domain` or `rdfs:range` values:

   ```yaml
   - name: ownedBy
     # multi-range: rdfs:range [Person, Organization]
     from: Asset
     to: FILL_IN
   ```

The output file will fail `gm validate` until all `FILL_IN` markers are replaced with valid values. This is intentional — the importer never silently guesses.

#### Drop annotations

OWL features that don't have a direct ontology equivalent are preserved rather than silently discarded:

- **Structured annotations** (machine-readable): equivalence (`owl:equivalentClass`), disjointness (`owl:disjointWith`), inverse relationships (`owl:inverseOf`), and property characteristics (`owl:characteristics: [Transitive, Symmetric]`) are stored in the entity or relationship's `annotations` map.

  ```yaml
  - name: Person
    extends: Party
    annotations:
      owl:disjointWith: Organization
  ```

- **YAML comments**: restrictions (`someValuesFrom`, `allValuesFrom`, cardinality constraints) and class expressions (`unionOf`, `intersectionOf`) are written as comments above the affected element.

The drop summary printed to stderr provides counts per category so you can quickly see what was preserved as annotations versus what was dropped entirely.

#### Importing SKOS

Many real-world ontologies mix OWL (formal classes and properties) with SKOS (human-readable labels, taxonomies, cross-vocabulary mappings). `gm import-owl` recognizes both; no extra flag is required to enable SKOS handling.

**Informational by default.** OWL constructs flow into structural fields (`extends`, `keys`, `properties`, `from`/`to`). SKOS predicates never do — they produce abstract entities, abstract relationships, and annotations. `skos:broader` is *not* subsumption, so it never maps to `extends`.

**Abstract elements.** A standalone `skos:Concept` (no `owl:Class` typing) becomes an abstract entity with a `skos_` name prefix. A class typed as both `owl:Class` and `skos:Concept` stays concrete and unprefixed — OWL provides the structure, SKOS contributes annotations and synonyms.

Abstract elements are declared but not bound to BigQuery tables:

- Primary keys are optional on abstract entities.
- `gm scaffold` skips them when generating DDL and binding.
- `gm compile` rejects any binding that targets them.

**SKOS mapping (summary):**

| SKOS construct | Result |
|---|---|
| `skos:Concept` (standalone) | Abstract entity `skos_<name>` |
| `owl:Class` + `skos:Concept` | Concrete entity, unprefixed |
| `skos:prefLabel`, `skos:altLabel`, `skos:hiddenLabel` (selected language) | `synonyms` |
| `skos:prefLabel` etc. (other languages) | Annotation `skos:prefLabel@<lang>` |
| `skos:definition`, `notation`, `scopeNote`, `example`, `historyNote`, `editorialNote`, `changeNote` | Annotation `skos:<pred>` |
| `skos:inScheme`, `skos:topConceptOf` | Annotation `skos:<pred>` (IRI target stored verbatim) |
| `skos:broader` / `skos:narrower` | Abstract relationship `skos_broader` (narrower normalized) |
| `skos:related` | Abstract relationship `skos_related` |
| `skos:exactMatch` / `closeMatch` / `broadMatch` / `narrowMatch` / `relatedMatch` | Abstract relationship if target is imported; annotation with full IRI otherwise |

See `docs/ontology/owl-import.md` §19 for the full table and worked examples.

**Multilingual labels.** The `--language` flag (default `en`) selects labels by BCP-47 tag. Labels in the selected language populate description/synonyms; labels in other languages become language-suffixed annotations:

```bash
gm import-owl concepts.ttl \
  --include-namespace "https://example.com/concepts#" \
  --language fr \
  -o concepts.ontology.yaml
```

**Duplicate `skos_broader` edges.** Abstract relationships use relaxed uniqueness: `(name, from, to)` must be unique rather than `(name,)` alone. Multiple `skos_broader` edges with different endpoints are legal in the same ontology without synthetic naming.

**Worked example — pure SKOS taxonomy:**

```turtle
:Banking a skos:Concept ;
    skos:prefLabel "Banking"@en ;
    skos:definition "Activities of financial institutions."@en .

:RetailBanking a skos:Concept ;
    skos:prefLabel "Retail Banking"@en ;
    skos:altLabel "Consumer Banking"@en ;
    skos:broader :Banking ;
    skos:notation "RB" .
```

becomes:

```yaml
entities:
  - name: skos_Banking
    abstract: true
    synonyms: [Banking]
    annotations:
      skos:definition: Activities of financial institutions.
  - name: skos_RetailBanking
    abstract: true
    synonyms: [Consumer Banking, Retail Banking]
    annotations:
      skos:notation: RB
relationships:
  - name: skos_broader
    abstract: true
    from: skos_RetailBanking
    to: skos_Banking
```

If every entity ends up abstract, the drop summary emits a hint: *"all entities are abstract (SKOS-only). No concrete entities are available for binding. Consider representing the taxonomy as dimension columns instead of entity types."*

**Generic literal annotations.** Literal-valued predicates outside the RDF/RDFS/OWL/SKOS namespaces — Dublin Core (`dc:title`, `dcterms:creator`), Schema.org, custom vocabularies — are preserved as `annotations: { <key>: <value> }`, where `<key>` is `prefix:local` when the predicate's namespace has a bound prefix and the full IRI otherwise. Retaining the prefix keeps `dc:title` and `dcterms:title` distinguishable. Multiple values for the same predicate merge into a sorted list.

---

### Importing from a Dataplex Business Glossary

If your business vocabulary already lives in a Knowledge Catalog (formerly Dataplex Universal Catalog) **Business Glossary**, `gm import-dataplex-glossary` reads it through the read-only `dataplex.googleapis.com` v1 API and writes an `ontology.yaml`: the glossary becomes a SKOS concept scheme, every category and term becomes an abstract entity, and category nesting becomes `skos_broader` relationships. On request, it also imports the terms' entry links: synonyms, related terms, and the data assets a term defines (see [Entry links](#entry-links)).

#### Dataplex prerequisites

- Install the optional extra: `pip install 'bigquery-agent-analytics[dataplex]'` (`google-cloud-dataplex>=2.17.0`). Without it the command exits with code 2 (`cli-missing-dependency`). Importing a glossary without its entry links works with 2.12.0 or later, but `--include-links` and `--include-definitions` need `CatalogServiceClient.lookup_entry_links`, which first shipped in 2.17.0; with an older version they exit with code 2 (`cli-missing-dependency`) before any API call.
- Credentials come from Application Default Credentials (for example `gcloud auth application-default login`).
- The import is read-only: `roles/dataplex.catalogViewer` on the glossary's project is enough. Nothing is written back to the catalog.

#### Importing a glossary

```bash
gm import-dataplex-glossary \
  projects/my-project/locations/us-central1/glossaries/retail \
  -o retail.ontology.yaml
```

The command calls `GetGlossary`, checks that the response names the glossary you asked for (a response without a resource name is rejected; the name must have the same location and glossary ID, and the same project or its other form, project ID or number), and only then lists every category and term (all pages) under the glossary's canonical name. If any list page reports unreachable locations (even a blank entry), a response page arrives whose `categories` or `terms` field is missing or is not a collection of items (a string, bytes or a mapping does not count as one), or a category or term response pager's pages end with a non-empty string page token, the import fails with `import-api-error` (exit 1) instead of writing a partial ontology. The YAML goes to stdout (or `-o`), and the import summary goes to stderr once the YAML has been written. With `-o`, a regular file, new or existing, is written to a temporary file in its real directory and then moved into place, so a failed write leaves an existing file untouched; that directory must be writable, and a read-only file is refused. Directories are resolved strictly, as opening the path would: `missing/../retail.ontology.yaml` fails instead of replacing `retail.ontology.yaml`, a path ending in `/` or `/.` names a directory (so `retail.ontology.yaml/` fails too), and a symlink, dangling or not, is followed to the file it names. Descriptor paths such as `/dev/stdout` or `/dev/fd/3`, and other destinations that are not regular files, such as `/dev/null` or a named pipe, are written directly; a directory is an error. `--ontology-name` overrides the ontology name, which defaults to the glossary ID; characters outside `[A-Za-z0-9_]` become `_`, and a leading digit gets a `_` prefix.

From Python, `import_dataplex_glossary(glossary_name, glossary_client=...)` does the same; `include_links=`, `include_definitions=`, `max_links_per_term=` and `link_locations=` work like the command's flags, and `catalog_client=` takes the `CatalogServiceClient` for the entry-link lookups (when it is omitted, one is created from Application Default Credentials, and only if links are requested). `map_dataplex_glossary(glossary, categories, terms)` maps records you have already fetched (the `google-cloud-dataplex` messages, or any objects or dicts with the same fields) without any network call; pass the `EntryLink` records that `LookupEntryLinks` returned as `entry_links=`, with `include_links=True`, `include_definitions=True` or both for the link types to import (and, for the summary, the locations you looked them up in as `link_locations=`), and pass `project_alias=` when you have verified the glossary's project under its other form (see below):

```python
from bigquery_ontology.dataplex_glossary_importer import map_dataplex_glossary

yaml_text, summary = map_dataplex_glossary(glossary, categories, terms)
```

#### Glossary mapping

| Dataplex resource or field | `ontology.yaml` |
|---|---|
| `Glossary` | Root `ontology` (glossary ID), `description`, and `annotations` `dataplex:glossary` (canonical resource name) and `dataplex:uid` |
| `GlossaryCategory`, `GlossaryTerm` | Abstract entity (`abstract: true`) with `description` |
| `display_name` | `skos:prefLabel` |
| Resource ID (`category_id` / `term_id`) | `skos:notation`, verbatim |
| Resource `name` | `dataplex:resource` |
| `parent` is the glossary | `skos:topConceptOf` and `skos:inScheme` (the glossary name) |
| `parent` is a category of the glossary | `skos:inScheme` plus an abstract `skos_broader` relationship from the child to the parent category |
| Any other `parent` (an unknown category, another glossary or project, the category itself) | `skos:inScheme` plus `dataplex:orphan_parent`, counted in the summary |
| Entry links (`synonym`, `related`, `definition`) | Imported only with `--include-links` or `--include-definitions`; see [Entry links](#entry-links) |

Blank display names and descriptions are omitted. A parent is matched on its project, location, glossary ID and category ID, and the project must match exactly. A project ID and a project number count as the same project only when that pair has been verified: `gm import-dataplex-glossary` verifies it when you request the glossary by one form and `GetGlossary` answers with the other (for example, you request `projects/my-project/...` and the response names `projects/123456789012/...`), and from Python you pass the other form as `map_dataplex_glossary(..., project_alias=...)`. Without a verified pair, a parent written with the other form is an orphan, and the summary counts it on a separate line that suggests importing the glossary by that form. A different project ID, or a different project number, never matches.

The output is canonical: entities are sorted by name, relationships by `(name, from, to)` and annotations by key, so re-importing an unchanged glossary produces byte-identical YAML and the same `compile_fingerprint`, whatever order the API returns pages in. Identical repeated records are deduplicated. Two different records with the same resource ID fail the import (exit 1, `import-validation`), as do a category or term whose resource name is in another project, location or glossary (projects are compared as above; when the project could be the glossary's own under its other form, the error names the resource to import instead) and a glossary with no categories or terms.

#### Entity names and collisions

Entity names come from the full resource identity, so the separate category and term ID spaces never collide:

| Resource | Entity name |
|---|---|
| `…/categories/net-revenue` | `category_net_revenue` |
| `…/terms/net_revenue` | `term_net_revenue` |
| `…/terms/2026-q1` | `term_2026_q1` |

Every character outside `[A-Za-z0-9_]` becomes `_`. If two resources of the **same** kind still end up with the same name (for example `terms/net-revenue` and `terms/net_revenue`), each of them gets a suffix made of the first 8 hex digits of `sha256(raw ID)`. If another entity already has that name, the suffix grows one digit at a time up to the full 64-digit digest, and then a `_2`, `_3`, … counter is appended. None of this depends on the order the API returns resources in. The raw ID is always kept in `skos:notation`, and the resource name in `dataplex:resource`.

These rules are specific to this importer. `gm import-owl` does not replace characters in local names, fails on a name collision instead of adding a suffix, and leaves out SKOS hierarchy edges whose other end it did not import; `gm import-dataplex-glossary` sanitizes and disambiguates names, and keeps and reports orphan parents in its summary.

#### Entry links

A glossary term can have entry links: `synonym` and `related` links to other terms, and `definition` links to the data assets it describes, such as a table or one of its columns. They are imported only on request: `--include-links` imports `synonym` and `related` links, and `--include-definitions` imports `definition` links. The two flags can be combined:

```bash
gm import-dataplex-glossary \
  projects/my-project/locations/us-central1/glossaries/retail \
  --include-links --include-definitions \
  -o retail.ontology.yaml
```

Without either flag, no lookup is made and the output is the same as without entry-link support. With one, once the categories and terms have been listed and checked, each term is looked up with `LookupEntryLinks` as its catalog entry (`projects/<project>/locations/<location>/entryGroups/@dataplex/entries/<term resource name>`, in the glossary's location), once in each location searched, in resource-name order and then location order, filtered to the requested link types. Pages hold at most 10 links (the API maximum), and at most `--max-links-per-term` links (default 100) are read for one term in one location: the page size is that limit plus one, at most 10, so a term with more links in a location is noticed without reading them all. Such a term fails the import (exit 1, `import-api-error`) instead of being imported with only some of its links, because which links a cut-short lookup returns depends on the service's order; raise the limit to import it. A failed lookup fails the import too, as does one that returns the same page token twice.

[See the import error rules](#error-rule-codes) for pagination failures.

`LookupEntryLinks` finds only the links stored in the location it is asked about. A `definition` link is stored in its data asset's location, and a `synonym` or `related` link in the location of the term it was created from, which may be a term of another glossary. By default only the glossary's location is searched. `--link-location` (repeatable) lists the locations to search instead: each is searched once, in sorted order and in the glossary's project, and the glossary's own location only if it is listed. For example, a `global` glossary whose terms define BigQuery tables in the `us` multi-region needs both locations:

```bash
gm import-dataplex-glossary \
  projects/my-project/locations/global/glossaries/retail \
  --include-links --include-definitions \
  --link-location global --link-location us \
  -o retail.ontology.yaml
```

A link stored in a location that is not searched is not found, and nothing in the output can show that it is missing, so the summary always lists the locations searched (`Entry link locations searched: global, us`).

| Entry link | `ontology.yaml` |
|---|---|
| `synonym` between two terms of the import | An abstract `skos_exactMatch` relationship, plus each term's display name in the other's `skos:altLabel` (a blank display name, or one equal to the other term's, is not added) |
| `related` between two terms of the import | An abstract `skos_related` relationship |
| `synonym` or `related` to anything else, such as a term of another glossary | A `skos:exactMatch` or `skos:relatedMatch` annotation on the term, naming the other end: its term resource name for a glossary term, else its catalog entry name |
| `definition` linking a data asset to the term | A `dataplex:defined_assets` annotation on the term: the asset's catalog entry name, plus `#<path>` when the link names a column or other path inside it |
| Any link whose other end you may not read | Not imported. The service masks that end as `*`; the link's resource name is kept in the term's `dataplex:redacted_entry_links` and counted in the summary |

A link end is a term of this import when it names one, as the term's catalog entry or as its term resource name, under the same project rules as parents. The link types are the system types `synonym`, `related` and `definition` of the Google-managed `dataplex-types` project: the lookups filter on that name, and a returned link is read the same when the service names the project by its number, `655216118709`. `skos_exactMatch` and `skos_related` are symmetric, so each linked pair gets one relationship, from the term whose entity name sorts first, and a link returned by more than one lookup (for both of its terms, or in more than one location) is imported once. `OntologyRuntime.related()` reads a `skos_related` relationship from either end, and the concept index gives every `skos:altLabel` an `alt` row (see the next section). A link of a type that was not requested or is not one of those system types, a link without a resource name, without exactly two entry references with nonblank names or without a term of this import at either end, a term linked to itself, and a `definition` link between two terms are skipped and counted in the summary. Two records of one link with different fields fail the import (exit 1, `import-validation`). An annotation that comes from entry links is a string when it holds one value and a sorted list when it holds more, as in `gm import-owl`, so the output stays canonical whatever order the lookups return links in.

For example, take the glossary of the next section with one more term under `metrics`, `ltv` ("Lifetime Value"), a `synonym` link between `clv` and `ltv`, and a `definition` link from the `clv` column of a BigQuery table to `clv`. With both flags, `term_clv` becomes:

```yaml
- name: term_clv
  abstract: true
  annotations:
    dataplex:defined_assets: "projects/my-project/locations/us-central1/entryGroups/@bigquery/entries/bigquery.googleapis.com/projects/my-project/datasets/sales/tables/customers#Schema.clv"
    dataplex:resource: projects/my-project/locations/us-central1/glossaries/retail/terms/clv
    skos:altLabel: Lifetime Value
    skos:inScheme: projects/my-project/locations/us-central1/glossaries/retail
    skos:notation: clv
    skos:prefLabel: Customer Lifetime Value
```

`term_ltv` gets `skos:altLabel: Customer Lifetime Value`, one abstract `skos_exactMatch` relationship joins the two terms, from `term_clv` to `term_ltv`, and the summary reports `Entry links imported: 1 synonym, 0 related, 1 definition` and `Entry link locations searched: us-central1`.

#### From glossary to concept index

Every imported entity is abstract, so nothing is bound to tables, but `gm compile` and `OntologyRuntime` still take a binding. A binding with no entities is enough. Take this small nested glossary:

```
retail                      (glossary)
├── customer                (category, "Customer")
│   └── metrics             (category, "Customer Metrics")
│       └── clv             (term, "Customer Lifetime Value")
└── churn-rate              (term, "Churn Rate")
```

1. Import and validate the ontology:

   ```bash
   gm import-dataplex-glossary \
     projects/my-project/locations/us-central1/glossaries/retail \
     -o retail.ontology.yaml
   gm validate retail.ontology.yaml
   ```

   The term `clv` becomes the entity below, plus a `skos_broader` relationship from `term_clv` to `category_metrics`:

   ```yaml
   - name: term_clv
     abstract: true
     annotations:
       dataplex:resource: projects/my-project/locations/us-central1/glossaries/retail/terms/clv
       skos:inScheme: projects/my-project/locations/us-central1/glossaries/retail
       skos:notation: clv
       skos:prefLabel: Customer Lifetime Value
   ```

2. Write a companion binding with no entities, `retail-bq.binding.yaml`:

   ```yaml
   binding: retail-bq
   ontology: retail
   target:
     backend: bigquery
     project: my-project
     dataset: glossary
   ```

3. Emit the concept index (`--emit-concept-index` requires `--concept-index-table`):

   ```bash
   gm validate retail-bq.binding.yaml
   gm compile retail-bq.binding.yaml \
     --emit-concept-index \
     --concept-index-table my-project.glossary.retail_concept_index \
     -o retail_concept_index.sql
   ```

   Because nothing is bound, the output starts with a bare `CREATE PROPERTY GRAPH retail;` header that has no node tables. Drop that statement and run the two `CREATE OR REPLACE TABLE` statements (the index and its `__meta` table). Each entity contributes a `name` row, a `pref` row (its display name, when set) and a `notation` row (its resource ID), all scoped to the glossary's scheme; with `--include-links`, each `skos:altLabel` adds an `alt` row too. From Python, `compile_concept_index(ontology, binding, output_table=..., compiler_version=...)` emits only those two statements, and `bigquery_ontology.concept_index.build_rows(...)` returns the rows themselves.

4. Load the pair with `OntologyRuntime.from_files(ontology_path=..., binding_path=..., compiler_version=...)` for in-memory traversal (`schemes_for`, `in_scheme`, `broader`, `narrower`, `related`, `notation_for`, `labels_for`). To resolve labels against the emitted index with `LabelSynonymResolver`, also pass `concept_index_table=` and a BigQuery client, with the `compiler_version` the index was compiled with (`gm compile` defaults to `bigquery_ontology <installed version>`; pin it with `--compiler-version`). A display name then resolves as a `pref` match and a resource ID as a `notation` match; with `--include-links`, a synonym's display name also returns the term it is linked to, as an `alt` match ranked after the `pref` match.

---

### Scaffolding a New Project

If you are starting a greenfield project with no existing BigQuery tables, `gm scaffold` can generate starter `CREATE TABLE` DDL and a matching binding from your ontology:

```bash
gm scaffold \
  --ontology finance.ontology.yaml \
  --project my-project \
  --dataset my_dataset \
  --out ./graph/
```

All four flags are required. Table names in both files are project-qualified (`my-project.my_dataset.person`).

This writes two files into the `--out` directory:

- **`table_ddl.sql`** -- `CREATE TABLE` statements for every entity and relationship. Entity tables get a `PRIMARY KEY ... NOT ENFORCED` clause; relationship tables get `FOREIGN KEY` references to their endpoint entity tables.
- **`binding.yaml`** -- a binding stub that maps every non-derived ontology property to the generated column name. This file is immediately valid as input to `gm compile`.

Scaffold is a **one-shot generator**. Its outputs are user-owned: commit them to version control and edit freely. Scaffold will not re-run against an existing output directory (it refuses to write into a non-empty `--out`).

#### Naming

By default (`--naming snake`), scaffold converts PascalCase and camelCase identifiers to snake_case:

| Ontology name | Table/column name |
|---------------|-------------------|
| `Person` | `person` |
| `firstName` | `first_name` |
| `HTTPRequest` | `http_request` |

Use `--naming preserve` to keep identifiers verbatim.

#### Typical greenfield workflow

```bash
# 1. Generate tables and binding from the ontology
gm scaffold --ontology finance.ontology.yaml --project my-project --dataset my_dataset --out ./graph/

# 2. Create the tables in BigQuery
bq query --use_legacy_sql=false < ./graph/table_ddl.sql

# 3. Edit the binding or DDL as needed (add partitioning, clustering, etc.)

# 4. Compile the property graph DDL (--ontology: the ontology is not next to the binding)
gm compile ./graph/binding.yaml --ontology finance.ontology.yaml -o ./graph/graph_ddl.sql

# 5. Create the property graph
bq query --use_legacy_sql=false < ./graph/graph_ddl.sql
```

---

### End-to-End Walkthrough

Here is a complete example from YAML to DDL using a finance domain.

#### 1. Define the ontology (`finance.ontology.yaml`)

```yaml
ontology: finance
version: 0.1

entities:
  - name: Person
    keys:
      primary: [party_id]
    properties:
      - name: party_id
        type: string
      - name: name
        type: string
      - name: first_name
        type: string
      - name: last_name
        type: string
      - name: full_name
        type: string
        expr: "first_name || ' ' || last_name"

  - name: Account
    keys:
      primary: [account_id]
    properties:
      - name: account_id
        type: string
      - name: opened_at
        type: timestamp

  - name: Security
    keys:
      primary: [security_id]
    properties:
      - name: security_id
        type: string

relationships:
  - name: HOLDS
    keys:
      additional: [as_of]
    from: Account
    to: Security
    cardinality: many_to_many
    properties:
      - name: as_of
        type: timestamp
      - name: quantity
        type: double

description: Party, account, and security model for finance domain.
```

#### 2. Create the binding (`finance.binding.yaml`)

```yaml
binding: finance-bq-prod
ontology: finance
target:
  backend: bigquery
  project: my-project
  dataset: finance

entities:
  - name: Person
    source: raw.persons
    properties:
      - name: party_id
        column: pid
      - name: name
        column: display_name
      - name: first_name
        column: given_name
      - name: last_name
        column: family_name
      # full_name is derived — do NOT include it here

  - name: Account
    source: raw.accounts
    properties:
      - name: account_id
        column: acct_id
      - name: opened_at
        column: created_ts

  - name: Security
    source: ref.securities
    properties:
      - name: security_id
        column: cusip

relationships:
  - name: HOLDS
    source: raw.holdings
    from_columns: [account_id]
    to_columns: [security_id]
    properties:
      - name: as_of
        column: snapshot_date
      - name: quantity
        column: qty
```

#### 3. Validate and compile

```bash
gm validate finance.ontology.yaml
gm validate finance.binding.yaml
gm compile finance.binding.yaml -o graph_ddl.sql
```

#### 4. Generated DDL

```sql
CREATE PROPERTY GRAPH finance
  NODE TABLES (
    raw.accounts AS Account
      KEY (acct_id)
      LABEL Account PROPERTIES (acct_id AS account_id, created_ts AS opened_at),
    raw.persons AS Person
      KEY (pid)
      LABEL Person PROPERTIES (
        pid AS party_id,
        display_name AS name,
        given_name AS first_name,
        family_name AS last_name,
        (given_name || ' ' || family_name) AS full_name
      ),
    ref.securities AS Security
      KEY (cusip)
      LABEL Security PROPERTIES (cusip AS security_id)
  )
  EDGE TABLES (
    raw.holdings AS HOLDS
      KEY (account_id, security_id, snapshot_date)
      SOURCE KEY (account_id) REFERENCES Account (acct_id)
      DESTINATION KEY (security_id) REFERENCES Security (cusip)
      LABEL HOLDS PROPERTIES (snapshot_date AS as_of, qty AS quantity)
  );
```

Notice how:
- Node tables are sorted alphabetically (Account, Person, Security).
- The `full_name` derived property becomes `(given_name || ' ' || family_name) AS full_name` — the compiler substituted bound column names into the expression.
- The HOLDS edge KEY includes the endpoint columns plus the `additional` key column: `(account_id, security_id, snapshot_date)`.
- Properties where the column matches the logical name (like `person_id` in the golden test) render as bare names; renames render as `column AS name`.

---

## Part 2: Reference

### Ontology YAML Schema

#### Top-level fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `ontology` | string | yes | — | Ontology identifier. Bindings reference this name. |
| `version` | string | no | — | Version string. Unquoted numbers (e.g. `0.1`) are coerced to strings. |
| `entities` | list\<Entity\> | yes | — | At least one entity required. |
| `relationships` | list\<Relationship\> | no | `[]` | Edge type definitions. |
| `description` | string | no | — | Human-readable description. |
| `synonyms` | list\<string\> | no | — | Alternative names. |
| `annotations` | map\<string, string \| list\<string\>\> | no | — | Free-form metadata. |

Unknown keys at any level are rejected.

#### Entity fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `name` | string | yes | — | Unique within the ontology (disjoint from relationship names). |
| `extends` | string | no | — | Parent entity name. Under development — not yet supported by the compiler. |
| `keys` | Keys | yes | — | Primary key declaration. |
| `properties` | list\<Property\> | no | `[]` | Typed attributes. |
| `description` | string | no | — | Human-readable description. |
| `synonyms` | list\<string\> | no | — | Alternative names. |
| `annotations` | map | no | — | Free-form metadata. |

#### Relationship fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `name` | string | yes | — | Unique within the ontology (disjoint from entity names). |
| `extends` | string | no | — | Parent relationship name. Under development — not yet supported by the compiler. |
| `keys` | Keys | no | — | See key modes below. |
| `from` | string | yes | — | Source entity name. |
| `to` | string | yes | — | Target entity name. |
| `cardinality` | enum | no | unconstrained | `one_to_one`, `one_to_many`, `many_to_one`, `many_to_many` |
| `properties` | list\<Property\> | no | `[]` | Typed attributes. |
| `description` | string | no | — | Human-readable description. |
| `synonyms` | list\<string\> | no | — | Alternative names. |
| `annotations` | map | no | — | Free-form metadata. |

#### Property fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `name` | string | yes | — | Unique within the parent entity or relationship. |
| `type` | PropertyType | yes | — | See property types table. |
| `expr` | string | no | — | BigQuery SQL expression. Marks the property as derived. |
| `description` | string | no | — | Human-readable description. |
| `synonyms` | list\<string\> | no | — | Alternative names. |
| `annotations` | map | no | — | Free-form metadata. |

#### Property types

| Type | Description |
|------|-------------|
| `string` | Variable-length text |
| `bytes` | Binary data |
| `integer` | 64-bit integer |
| `double` | 64-bit floating point |
| `numeric` | Arbitrary-precision decimal |
| `boolean` | True/false |
| `date` | Calendar date |
| `time` | Time of day |
| `datetime` | Date and time without timezone |
| `timestamp` | Date and time with timezone |
| `json` | JSON document |

#### Keys fields

| Field | Type | Context | Description |
|-------|------|---------|-------------|
| `primary` | list\<string\> | entities (required), relationships (optional) | Row identity. Each entry must name a declared property. |
| `alternate` | list\<list\<string\>\> | both (requires `primary`) | Additional unique tuples. No duplicates with primary or each other. |
| `additional` | list\<string\> | relationships only | Uniqueness within endpoint pair. Mutually exclusive with `primary`. Cannot combine with `alternate`. |

All lists must be non-empty when present. Empty lists (e.g. `primary: []`) are rejected at parse time.

When no keys are declared on a relationship, the compiled DDL defaults to using the endpoint columns (`from_columns + to_columns`) as the KEY, limiting each endpoint pair to one edge.

---

### Binding YAML Schema

#### Top-level fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `binding` | string | yes | — | Binding identifier. |
| `ontology` | string | yes | — | Name of the ontology to realize (not a file path). |
| `target` | Target | yes | — | Deployment target. |
| `entities` | list\<EntityBinding\> | no | `[]` | Entity-to-table mappings. |
| `relationships` | list\<RelationshipBinding\> | no | `[]` | Relationship-to-table mappings. |

#### Target fields

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `backend` | enum | yes | Only `bigquery` today. |
| `project` | string | yes | GCP project ID. |
| `dataset` | string | yes | BigQuery dataset. |

#### EntityBinding fields

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | yes | Must match a declared entity in the ontology. |
| `source` | string | yes | BigQuery table or view reference. |
| `properties` | list\<PropertyBinding\> | yes | Column mappings. |

#### RelationshipBinding fields

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `name` | string | yes | — | Must match a declared relationship in the ontology. |
| `source` | string | yes | — | BigQuery edge table reference. |
| `from_columns` | list\<string\> | yes | — | Columns carrying source entity key. Arity must match source entity PK. |
| `to_columns` | list\<string\> | yes | — | Columns carrying target entity key. Arity must match target entity PK. |
| `properties` | list\<PropertyBinding\> | no | `[]` | Column mappings. |

#### PropertyBinding fields

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | yes | Ontology property name. Must not be a derived property. |
| `column` | string | yes | Physical column name in the source table. |

---

### CLI Reference

#### `gm validate`

```
gm validate <file> [--json] [--ontology PATH]
```

| Argument/Option | Required | Default | Description |
|-----------------|----------|---------|-------------|
| `file` | yes | — | Path to an ontology or binding YAML file. Kind is auto-detected. |
| `--json` | no | false | Emit structured JSON errors on stderr. |
| `--ontology PATH` | no | auto | Companion ontology path. Default: `<ontology_name>.ontology.yaml` next to the binding. |

Success: no output, exit 0. See [exit codes](#exit-codes) for failure codes.

#### `gm compile`

```
gm compile <file> [--ontology PATH] [-o PATH] [--json]
```

| Argument/Option | Required | Default | Description |
|-----------------|----------|---------|-------------|
| `file` | yes | — | Path to a binding YAML file. Ontology files are rejected. |
| `--ontology PATH` | no | auto | Companion ontology path. |
| `-o` / `--output PATH` | no | stdout | Write DDL to file (overwritten if exists). |
| `--json` | no | false | Emit structured JSON errors on stderr. |

Validates both files before compiling. Any validation error prevents DDL output.

#### `gm import-owl`

```
gm import-owl <source>... --include-namespace <iri>... [-o <out>]
              [--format ttl|rdfxml] [--language <tag>] [--json]
```

| Argument/Option | Required | Default | Description |
|-----------------|----------|---------|-------------|
| `source` | yes | — | One or more OWL source files (Turtle `.ttl` or RDF/XML `.owl`/`.rdf`). |
| `--include-namespace <iri>` | yes | — | IRI namespace prefix to include. Repeatable. |
| `-o` / `--out <file>` | no | stdout | Write ontology YAML to file. |
| `--format` | no | auto | Parser override: `ttl` or `rdfxml`. Default is inferred from file extension. |
| `--language <tag>` | no | `en` | BCP-47 language tag for label selection. Labels in the selected language populate names and synonyms; labels in other languages become language-suffixed annotations (e.g., `skos:prefLabel@fr`). |
| `--json` | no | false | Emit structured JSON errors on stderr. |

Output YAML may contain `FILL_IN` placeholders that must be resolved before `gm validate` will pass. A drop summary of excluded and unsupported OWL/SKOS features is always printed to stderr (not affected by `--json`).

The importer recognizes both OWL and SKOS constructs. See the **Importing SKOS** subsection above for the mapping table, abstract-element semantics, and worked examples.

Requires `rdflib`. Install with `pip install 'bigquery-agent-analytics[owl]'`.

#### `gm import-dataplex-glossary`

```
gm import-dataplex-glossary <glossary> [--ontology-name <name>]
                            [--include-links] [--include-definitions]
                            [--max-links-per-term <n>]
                            [--link-location <location> ...]
                            [-o <out>] [--json]
```

| Argument/Option | Required | Default | Description |
|-----------------|----------|---------|-------------|
| `glossary` | yes | — | Glossary resource name: `projects/<project>/locations/<location>/glossaries/<glossary_id>`. The project is a project number or a project ID: lowercase letters, digits and hyphens, starting with a letter and not ending with a hyphen (legacy domain-scoped IDs such as `example.com:my-project` are accepted). The location is lowercase in the same way, such as `us-central1` or `global`. |
| `--ontology-name <name>` | no | glossary ID | Name for the emitted ontology. Characters outside `[A-Za-z0-9_]` become `_`; a leading digit gets a `_` prefix. |
| `--include-links` | no | false | Also import `synonym` and `related` entry links, with one `LookupEntryLinks` lookup per term in each location searched. Needs `google-cloud-dataplex>=2.17.0`. |
| `--include-definitions` | no | false | Also import `definition` entry links as `dataplex:defined_assets`. Needs `google-cloud-dataplex>=2.17.0`. |
| `--max-links-per-term <n>` | no | 100 | Most entry links read per term in each location searched, in pages of at most 10. A term with more in one location fails the import (`import-api-error`) instead of being cut short. Must be a positive integer, else exit 2 (`cli-usage`). Affects only lookups made with `--include-links` or `--include-definitions`. The value is checked on every run, even without either flag. |
| `--link-location <location>` | no | the glossary's location | Location to look entry links up in, such as `global`, `us` or `us-central1`; repeatable. A lookup finds only the links stored in its location: a `definition` link is stored in its data asset's location. When given, the glossary's location is searched only if it is listed. Anything but a lowercase location ID exits 2 (`cli-usage`) before any API call. Affects only lookups made with `--include-links` or `--include-definitions`. The value is checked on every run, even without either flag. |
| `-o` / `--out <file>` | no | stdout | Write ontology YAML to file. A regular file is replaced atomically (its real directory must be writable and the file itself not read-only), so a failed write leaves an existing file untouched; directories are resolved strictly (a path ending in `/` names a directory) and symlinks are followed. Descriptor paths (`/dev/stdout`, `/dev/fd/<n>`), `/dev/null` and named pipes are written directly. |
| `--json` | no | false | Emit structured JSON errors on stderr; on failure, stderr holds exactly one JSON document. Argument-parsing errors (a missing `glossary`, or a missing or malformed option value such as a non-integer `--max-links-per-term`) are reported by the CLI framework in plain text, as for every `gm` command. |

Read-only: needs `roles/dataplex.catalogViewer` and Application Default Credentials. An import summary (category, term, `skos_broader`, `skos_exactMatch` and `skos_related` counts, plus sanitized or hash-suffixed names, orphan parents and deduplicated records, and, with a link flag, the entry links imported of each requested type, the locations searched, and those kept as `skos:exactMatch` / `skos:relatedMatch`, masked, or skipped) is printed to stderr regardless of `--json`, once the YAML has been written to stdout or the `-o` file. An invalid resource name, `--ontology-name` or `--link-location`, or a `--max-links-per-term` below 1, exits 2 (`cli-usage`), as does a missing `google-cloud-dataplex`, or one older than 2.17.0 with `--include-links` or `--include-definitions` (`cli-missing-dependency`). An empty or inconsistent glossary, conflicting records for one entry link, or a `GetGlossary` response without a resource name or naming another glossary (`import-validation`), a Dataplex API, transport, credential or response-decoding failure, a list page with unreachable locations, without its items or with a value there that is not a collection of items, a category or term response pager whose pages end with a non-empty string page token, an entry-link lookup that can't be read, or a term with more than `--max-links-per-term` entry links in one location (`import-api-error`), and an unwritable `-o` path or stdout (`cli-output-error`) exit 1. An unexpected error, including one raised while writing the output, exits 3; with `--json` it is reported as `cli-internal-error`.

See **Importing from a Dataplex Business Glossary** above for the mapping, the naming rules, entry links, and the path to a concept index.

Requires `google-cloud-dataplex>=2.17.0` (2.12.0 or later without `--include-links` and `--include-definitions`). Install with `pip install 'bigquery-agent-analytics[dataplex]'`.

#### `gm scaffold`

```
gm scaffold --ontology PATH --project ID --dataset NAME --out DIR [--naming {snake|preserve}] [--json]
```

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--ontology PATH` | yes | — | Path to the ontology YAML file. |
| `--project ID` | yes | — | BigQuery project ID. Table names are always project-qualified (`project.dataset.table`). |
| `--dataset NAME` | yes | — | BigQuery dataset name for generated tables. |
| `--out DIR` | yes | — | Output directory. Must not exist or must be empty. |
| `--naming` | no | `snake` | `snake` converts to snake_case; `preserve` keeps ontology names verbatim. |
| `--json` | no | false | Emit structured JSON errors on stderr. |

Writes `table_ddl.sql` and `binding.yaml` to the output directory. Refuses to overwrite a non-empty directory.

#### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Validation or compilation error (user-fixable) |
| 2 | Usage error (missing file, wrong file kind, missing companion ontology, missing dependency) |
| 3 | Internal error |

#### Error format

**Human-readable (default):**

```
<file>:<line>:<col>: <rule> — <message>
```

**JSON (`--json`):**

```json
[
  {
    "file": "<path>",
    "line": 0,
    "col": 0,
    "rule": "<rule-code>",
    "severity": "error",
    "message": "<message>"
  }
]
```

#### Error rule codes

| Rule | Source |
|------|--------|
| `ontology-shape:<type>` | Pydantic shape validation on ontology |
| `ontology-validation` | Semantic validation on ontology |
| `binding-shape:<type>` | Pydantic shape validation on binding |
| `binding-validation` | Semantic validation on binding |
| `compile-validation` | Compile-time validation (e.g. `extends` not supported in v0) |
| `yaml-parse` | YAML syntax error |
| `cli-missing-file` | File not found or not readable |
| `cli-missing-ontology` | Companion ontology not found or not readable |
| `cli-unknown-kind` | File is neither ontology nor binding |
| `cli-wrong-kind` | Compile invoked on a non-binding file |
| `cli-output-error` | Cannot write the output file (or, for `gm import-dataplex-glossary`, stdout) |
| `cli-missing-dependency` | Required optional dependency not installed (e.g. rdflib for OWL import, google-cloud-dataplex for glossary import, or google-cloud-dataplex older than 2.17.0 for its entry links) |
| `cli-usage` | Invalid flag or argument value (e.g. bad `--naming`, bad `--format`, malformed glossary resource name, `--max-links-per-term` below 1, a `--link-location` that is not a location ID) |
| `cli-non-empty-dir` | Scaffold output directory is not empty |
| `import-validation` | Semantic error during OWL or Dataplex glossary import (e.g. name collision, empty glossary, a record from another glossary or project, a `GetGlossary` response without a resource name, conflicting records for one entry link) |
| `import-api-error` | Dataplex API or response error (see below) |
| `cli-internal-error` | Unexpected error (exit 3), reported in this form by `gm import-dataplex-glossary --json` |
| `scaffold-validation` | Scaffold-time validation (e.g. `extends`, endpoint-column collision) |

Dataplex glossary import reports `import-api-error` in these cases.

- An API, transport, credential or response-decoding failure.
- A list response reports unreachable locations, a page lacks its items, or
  its item field is not a collection.
  A list pager also fails when it ends with a non-empty string token.
- An entry-link lookup cannot be read or finds more links for a term in one
  location than `--max-links-per-term`. A response-page token fails the lookup
  if set to a non-string value or if it repeats.
- When an entry-link pager runs out of pages, a non-empty string token on the
  final page fails the lookup. If the pager yields no pages, its own token
  fails the lookup if it is a non-empty string or a non-string value other
  than `None`.

---

### Ontology Validation Rules

The ontology loader enforces 14 cross-element semantic rules beyond per-field shape validation:

1. Entity names are unique within the ontology.
2. Relationship names are unique within the ontology.
3. Entity and relationship names are disjoint — no name can be used by both.
4. Property names are unique within their parent entity or relationship.
5. `extends` must reference a declared same-kind element.
6. No cycles in `extends` chains.
7. Redeclaring an inherited property (by name) is an error.
8. Redeclaring inherited keys is an error.
9. Every key column must reference a declared property (including inherited ones).
10. Alternate keys must be non-empty, have no duplicate columns, and not duplicate another key.
11. On entities: `primary` is required (directly or inherited), `additional` is forbidden.
12. On relationships: `primary` and `additional` are mutually exclusive.
13. Relationship endpoints must reference declared entities, and child relationships must covariantly narrow parent endpoints.
14. A child relationship may not redefine the parent's cardinality.

### Binding Validation Rules

The binding loader enforces these semantic rules against the paired ontology:

1. The binding's `ontology` field must match the ontology's `ontology` field.
2. Entity and relationship binding names are unique within the binding and across kinds.
3. Every bound name must reference a declared element in the ontology.
4. Total property coverage within each bound element: all non-derived properties bound, no derived properties bound, no duplicates.
5. Relationship `from_columns` arity matches the source entity's primary key arity.
6. Relationship `to_columns` arity matches the target entity's primary key arity.
7. Both endpoints of a bound relationship must have at least one bound descendant entity in the binding (no dangling edges).

---

### Compilation Details

#### Pipeline

The compiler (`compile_graph`) runs in two stages:

**Stage 1 — Resolve.** Cross-references the ontology and binding to produce a `ResolvedGraph`:
- Rejects `extends` (v0 does not lower inheritance).
- Indexes ontology elements and bindings by name.
- Resolves node tables: entity name becomes the alias, binding supplies source and column mappings.
- Resolves edge tables: wires endpoints to node-table aliases and key columns.
- Substitutes derived expressions with physical column names (recursive, with cycle detection).
- Sorts node and edge tables alphabetically by alias for deterministic output.

**Stage 2 — Emit.** Walks the `ResolvedGraph` and renders DDL text:
- Properties are emitted in ontology declaration order (not sorted).
- Property lists that fit within 80 columns render inline; longer lists wrap to one property per line.
- Output is deterministic: same inputs always produce byte-identical DDL.

#### Derived expression substitution

The compiler replaces property names in `expr` with their bound column names. If a derived property references another derived property, the substitution is recursive, and cycles are detected:

```
expr: "first_name || ' ' || last_name"
        ↓ first_name bound to given_name
        ↓ last_name bound to family_name
sql:  "given_name || ' ' || family_name"
```

Nested derived references are parenthesized: if property `A` has `expr: "B + 1"` and `B` has `expr: "C * 2"`, the result for A is `((bound_C * 2) + 1)`.

#### Edge key resolution

Every edge table gets a `KEY (...)` clause. Three mutually exclusive cases:

| Ontology keys | DDL KEY columns | Effect |
|--------------|-----------------|--------|
| `primary: [cols]` | Bound primary columns | Edge has standalone identity |
| `additional: [cols]` | `from_columns` + `to_columns` + bound additional columns | Multiple edges per endpoint pair, discriminated by additional columns |
| No keys | `from_columns` + `to_columns` | One edge per endpoint pair (endpoint pair is the identity) |

#### Property rendering in DDL

| Case | Rendered as |
|------|-------------|
| Column matches logical name | `column_name` |
| Column differs from logical name | `column_name AS logical_name` |
| Derived property | `(expression) AS logical_name` |

#### Output structure

```sql
CREATE PROPERTY GRAPH <name>
  NODE TABLES (
    <source> AS <entity_name>
      KEY (<key_columns>)
      LABEL <entity_name> PROPERTIES (<property_list>),
    ...
  )
  EDGE TABLES (
    <source> AS <relationship_name>
      KEY (<key_columns>)
      SOURCE KEY (<from_columns>) REFERENCES <from_entity> (<from_key_columns>)
      DESTINATION KEY (<to_columns>) REFERENCES <to_entity> (<to_key_columns>)
      LABEL <relationship_name> PROPERTIES (<property_list>),
    ...
  );
```

A BigQuery property graph is a logical overlay on existing tables — it does not copy or move data. Once created, the graph can be queried with GQL using `GRAPH_TABLE` or `MATCH` syntax.
