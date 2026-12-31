# Command Line Interface — Core Design (v0)

Status: draft
Scope: the v0 CLI for the `gm` tool. Three commands (`validate`,
`compile`, `import-owl`) plus global conventions for output, errors, and
exit codes, and the later `import-dataplex-glossary` importer (§7).
Out-of-scope items enumerated in §9.

## 1. Goals

- **Minimal surface.** Three commands cover both user workflows end to
  end. `import-dataplex-glossary` (§7) is a second, optional importer:
  it only produces an ontology and adds no new workflow.
- **Composable.** Output is just text, stdout is where results go, exit
  codes are honest. `gm compile … | bq query` works; CI parses errors
  with `--json`.
- **Predictable.** Same inputs → same output. Validation is strict and
  runs implicitly before compilation.

## 2. Workflows

Two starting conditions cover the common cases.

### Condition A: No existing tables (greenfield)

| Step | Action | Command |
|---|---|---|
| 1 | Get an ontology: hand-author `finance.ontology.yaml`, or import from OWL | `gm import-owl fibo.ttl --include-namespace <…> -o finance.ontology.yaml` |
| 2 | Resolve `FILL_IN` placeholders if any | — (text editor) |
| 3 | Check the ontology is valid | `gm validate finance.ontology.yaml` |
| 4 | Design and create warehouse tables | — (external) |
| 5 | Author `finance-bq-prod.binding.yaml` | — (text editor) |
| 6 | Check the binding | `gm validate finance-bq-prod.binding.yaml` |
| 7 | Compile to DDL | `gm compile finance-bq-prod.binding.yaml` |
| 8 | Apply DDL | — (external) |

### Condition B: Existing tables (brownfield)

| Step | Action | Command |
|---|---|---|
| 1 | Inspect existing table schemas | — (external) |
| 2 | Author `finance.ontology.yaml` to describe the tables | — (text editor) |
| 3 | Check the ontology is valid | `gm validate finance.ontology.yaml` |
| 4 | Author `finance-bq-prod.binding.yaml` | — (text editor) |
| 5 | Check the binding | `gm validate finance-bq-prod.binding.yaml` |
| 6 | Compile to DDL | `gm compile finance-bq-prod.binding.yaml` |
| 7 | Apply DDL (property graph only; tables already exist) | — (external) |

## 3. Global conventions

### Invocation

Installed binary `gm`. Subcommand style is flat verb-noun hyphenated
(`gm import-owl`, not `gm import owl`).

### Output destinations

- **stdout** — the primary result: DDL text (`gm compile`), imported
  YAML (`gm import-owl` and `gm import-dataplex-glossary` without
  `-o`), nothing on success (`gm validate`).
- **stderr** — diagnostics, warnings, human-readable errors.
- `-o <file>` — redirect stdout to a file. Where applicable: the long
  form is `--output <file>` on `gm compile` and `--out <file>` on
  `gm import-owl` and `gm import-dataplex-glossary`.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success. No errors; warnings may have been printed. |
| 1 | Validation or compilation error (user-fixable). |
| 2 | Usage error (bad flag, missing file). |
| 3 | Internal error (unexpected exception). |

### Error format

Default is human-readable, one line per error in the form:

```
<file>:<line>:<col>: <rule> — <message>
```

Example:

```
finance.ontology.yaml:47:5: ontology-r11 — Entity "Account" has no primary key
```

`--json` emits a JSON array of structured error objects with fields
`file`, `line`, `col`, `rule`, `severity` (`error` | `warning`),
`message`. Warnings do not affect the exit code.

### File conventions

- **Suggested suffixes.** `*.ontology.yaml`, `*.binding.yaml`. The
  loader detects file kind by the top-level key (`ontology:` or
  `binding:`), so any extension is accepted.
- **OWL source.** File extension selects the parser: `.ttl` (Turtle),
  `.owl` / `.rdf` (RDF/XML).

## 4. `gm validate`

Check that a single YAML file conforms to its spec and cross-references
resolve.

### Usage

```
gm validate <file>
```

- Loader detects ontology vs binding from the top-level key.
- **Ontology** → checked against `ontology.md` §10.
- **Binding** → checked against `binding.md` §9. The CLI locates
  the companion ontology (named by `ontology:` in the binding,
  looked up as `<name>.ontology.yaml` in the same directory) for
  cross-validation. If the companion is not found, validation fails
  with exit 2 (`cli-missing-ontology`). Use `--ontology PATH` to
  point at a specific ontology file and skip auto-discovery.

### Flags

| Flag | Purpose |
|---|---|
| `--json` | Structured error output (see §3). |
| `--ontology <path>` | For binding files: path to the companion ontology. Overrides auto-discovery of `<name>.ontology.yaml` next to the binding. |

On success, nothing is written to stdout.

## 5. `gm compile`

Emit DDL from a binding. The companion ontology is located by the same
rule as `gm validate` (§4).

### Usage

```
gm compile <binding> [--ontology <path>] [-o <out>]
```

- Input must be a binding YAML file. Passing an ontology file (or any
  other non-binding YAML) exits 2 with `cli-wrong-kind`.
- Runs validation implicitly on both files before emission. Any error
  fails the compile; no partial DDL is emitted.
- Writes DDL to stdout unless `-o` is given.

### Flags

| Flag | Purpose |
|---|---|
| `-o <file>`, `--output <file>` | Write DDL to file instead of stdout. |
| `--ontology <path>` | Path to the companion ontology. Overrides auto-discovery (same as `gm validate`). |
| `--json` | Structured errors for the implicit validation step. |
| `--emit-concept-index` | Append `CREATE OR REPLACE TABLE` SQL for the concept index + `__meta` sibling. Requires `--concept-index-table`. See [`concept-index.md`](concept-index.md). |
| `--concept-index-table <project.dataset.table>` | Fully-qualified destination for the concept index. Required when `--emit-concept-index` is set; no silent global default. The `__meta` sibling is suffixed automatically. |
| `--compiler-version <str>` | Override the version string flowed into `compile_fingerprint`. Defaults to the installed package version. Only honored with `--emit-concept-index`. |

On any validation or compilation error, no DDL is emitted — even partially.

### Concept-index extension

When `--emit-concept-index` is set, the output combines the property-graph
DDL with two `CREATE OR REPLACE TABLE` statements emitted by the
sibling `compile_concept_index` emitter (the main concept index and its
`__meta` provenance table). The combined output is still a single text
stream; pipe it into `bq query` or write it to a file with `-o`. Without
the flag, output is byte-identical to plain `gm compile`.

The required `--concept-index-table` value must be a fully-qualified
`project.dataset.table` triple. Each segment must match
`^[A-Za-z0-9_-]+$`; backticks are added by the emitter (do not
pre-quote). See [`concept-index.md`](concept-index.md) for the full
schema, provenance contract, and SQL patterns.

Example:

```bash
gm compile finance-bq-prod.binding.yaml \
  --emit-concept-index \
  --concept-index-table my-proj.my_ds.ontology_concept_index \
  -o graph_ddl.sql
```

### Filename convention

When writing to a file, the conventional name is **`graph_ddl.sql`**.
This contrasts with `table_ddl.sql`, the output of `gm scaffold`, so a
directory containing both artifacts is self-describing. The convention
is advisory — `-o` accepts any path.

## 6. `gm import-owl`

Read OWL sources and emit a `*.ontology.yaml` (see `owl-import.md`).

### Usage

```
gm import-owl <source>... --include-namespace <iri>... [-o <out>]
              [--format ttl|rdfxml] [--language <tag>] [--json]
```

- One or more OWL source files (Turtle, RDF/XML).
- At least one `--include-namespace` required; multiple allowed.
- Recognizes both OWL and SKOS constructs; SKOS concepts become
  abstract entities, SKOS graph predicates become abstract
  relationships, and SKOS literals become annotations. See
  `owl-import.md` §19 for the full mapping.
- Output uses `FILL_IN` for ambiguities and annotations for dropped OWL
  features (see `owl-import.md` §11, §13). `FILL_IN` causes
  `gm validate` to fail until resolved.

### Flags

| Flag | Purpose |
|---|---|
| `--include-namespace <iri>` | Required, repeatable. |
| `-o <file>`, `--out <file>` | Write YAML to file instead of stdout. |
| `--format ttl\|rdfxml` | Override parser selection from file extension. |
| `--language <tag>` | BCP-47 language tag for label selection (default `en`). Other-language labels become language-suffixed annotations. |
| `--json` | Structured drop-and-placeholder summary. |

Drop summary is printed to stderr regardless of `--json`. It includes
SKOS counts (concepts imported as abstract, relationships imported as
abstract, annotations preserved, labels discarded by language
selection, external match targets, generic literal annotations) and a
hint when every imported entity is abstract.

## 7. `gm import-dataplex-glossary`

Read a Knowledge Catalog (Dataplex) Business Glossary through the
read-only `dataplex.googleapis.com` v1 API and emit a `*.ontology.yaml`.
The user manual has the full mapping table and a worked example.

### Usage

```
gm import-dataplex-glossary <glossary> [--ontology-name <name>]
                            [--include-links] [--include-definitions]
                            [--max-links-per-term <n>]
                            [--link-location <location> ...]
                            [-o <out>] [--json]
```

- `<glossary>` is a glossary resource name,
  `projects/<project>/locations/<location>/glossaries/<glossary_id>`,
  where the project is a project number or a project ID (lowercase
  letters, digits and hyphens, starting with a letter and not ending
  with a hyphen; legacy domain-scoped IDs such as
  `example.com:my-project` included), and the location is a lowercase
  region or zone such as `us-central1` or `global`. Anything else exits
  2 (`cli-usage`) before any API call.
- Requires the `[dataplex]` extra (`google-cloud-dataplex>=2.17.0`);
  without it the command exits 2 (`cli-missing-dependency`). The
  glossary reads alone work with 2.12.0 or later, but
  `--include-links` and `--include-definitions` need
  `CatalogServiceClient.lookup_entry_links`, which first shipped in
  2.17.0; with an older version they exit 2 (`cli-missing-dependency`)
  before any API call.
  Credentials come from Application Default Credentials. The import is
  read-only: `roles/dataplex.catalogViewer` is enough, and nothing is
  written to the catalog.
- Calls `GetGlossary` and checks that the response names the requested
  glossary: a response without a resource name is rejected, and the
  name must have the same location and glossary ID, and the same
  project or that project under its other form (ID or number). Only
  then does it list every category and term (all pages) under the
  glossary's canonical resource name. A list page that reports any
  unreachable location (even a blank entry), a response page whose
  `categories` or `terms` field is missing or is not a collection of
  items (a string, bytes or a mapping does not count as one), or a
  category or term response pager whose pages end with a non-empty string
  page token fails the import (`import-api-error`) instead of producing a
  partial ontology.
- The glossary becomes the concept scheme: the root `ontology`, named
  after the glossary ID unless `--ontology-name` is given, with
  `dataplex:glossary` and `dataplex:uid` annotations. Every category
  and term becomes an abstract entity named `category_<id>` or
  `term_<id>`, with each character outside `[A-Za-z0-9_]` replaced by
  `_`. Names of the same kind that still collide each get a
  `_<sha256(raw id)[:8]>` suffix; if that name is taken, the suffix
  grows up to the full digest and then gains a `_2`, `_3`, … counter,
  so names never depend on API order. The raw ID is kept in
  `skos:notation`, the display name in `skos:prefLabel`, and the
  resource name in `dataplex:resource`.
- A resource whose parent is the glossary gets `skos:topConceptOf` and
  `skos:inScheme`; one whose parent is a category of the glossary gets
  `skos:inScheme` and a `skos_broader` relationship to that category.
  Parents are matched on project, location, glossary ID and category
  ID, and the project must match exactly. A project ID and a project
  number count as one project only when `GetGlossary` answered a
  request by one form with a name in the other (from Python,
  `map_dataplex_glossary(..., project_alias=...)`). Any other parent is
  kept as `dataplex:orphan_parent` and counted in the summary; one that
  might be the same project under its unverified other form is counted
  on its own summary line.
- Output is canonical (entities, relationships and annotations sorted;
  identical repeated records deduplicated), so re-importing an
  unchanged glossary gives byte-identical YAML whatever order the API
  returns pages in. The YAML is validated before it is written. With
  `-o`, a regular file, new or existing, is written to a temporary file
  in its real directory and then moved into place, so a failed write
  leaves an existing file untouched; that directory must be writable,
  and a read-only file is refused. Directories are resolved strictly,
  as opening the path would: `missing/../out.yaml` fails instead of
  replacing `out.yaml`, a path ending in `/` or `/.` names a directory
  (so `out.yaml/` fails too), and a symlink, dangling or not, is
  followed to the file it names. A new file gets `0o666` minus the
  umask. Descriptor paths (`/dev/stdout`, `/dev/fd/<n>`,
  `/proc/self/fd/<n>`) and other non-regular destinations (`/dev/null`,
  a named pipe) are written directly; a directory is an error.
- Every entity is abstract, so nothing is bound to tables, but
  `gm compile` and `OntologyRuntime` still take a binding; a companion
  binding with no entities validates. `gm compile --emit-concept-index
  --concept-index-table <project.dataset.table>` then emits the concept
  index and its `__meta` table after a bare
  `CREATE PROPERTY GRAPH <ontology>;` header that has no node tables
  (nothing is bound); drop that statement before running the rest.

#### Entry links

Entry links are opt-in. `--include-links` imports `synonym` and
`related` links, and `--include-definitions` imports `definition`
links. Without either flag no lookup is made, so the output is the same
as before.

- Each term is looked up with `LookupEntryLinks` on its catalog entry
  (`projects/<project>/locations/<location>/entryGroups/@dataplex/entries/<term resource name>`,
  in the glossary's location), once in each location searched, in
  resource-name order and then location order, filtered to the
  requested link types. Pages hold at most 10 links (the API maximum),
  and at most `--max-links-per-term` links (default 100) are read per
  term in each location: the page size is that limit plus one, at most
  10, so a term with more links in one location is detected without
  reading them all. Such a term fails the import (`import-api-error`)
  instead of being cut short, because which links a truncated lookup
  returns depends on the service's order; raise the limit to import it.
  A failed lookup fails the import too. A response-page token fails
  the lookup if set to a non-string value or if it repeats. When the
  pager runs out of pages, a non-empty string token on the final page
  fails the lookup. If the pager yields no pages, its own token fails
  the lookup if it is a non-empty string or a non-string value other
  than `None`.
- `LookupEntryLinks` finds only the links stored in the location it is
  asked about. A `definition` link is stored in its data asset's
  location, and a `synonym` or `related` link in the location of the
  term it was created from, which may be a term of another glossary.
  Lookups search only the glossary's location unless `--link-location`
  is given; then each listed location is searched once (duplicates are
  ignored), in sorted order and in the glossary's project, and the
  glossary's own location only if it is listed. For example, a `global`
  glossary whose terms define BigQuery tables in the `us` multi-region
  needs `--link-location global --link-location us`. A link stored in a
  location that is not searched is not found, and nothing in the output
  can show it is missing, so the summary lists the locations searched.
- A link end is a term of this import when it names one, as the term's
  catalog entry or as the term resource name, under the same project
  rules as parents. A link returned by more than one lookup (for both
  of its terms, or in more than one location) is imported once.
- The link types are the system types `synonym`, `related` and
  `definition` of the Google-managed `dataplex-types` project. The
  lookups filter on that name, and a returned link is read the same when
  the service names the project by its number, `655216118709`.
- A `synonym` link between two terms adds each term's display name to
  the other's `skos:altLabel` (blank or equal names are not added) and
  one abstract `skos_exactMatch` relationship; a `related` link adds one
  abstract `skos_related` relationship. Both relationships are
  symmetric, so their endpoints are sorted by name.
  `OntologyRuntime.related()` reads a `skos_related` edge from either
  end, and the concept index gives every `skos:altLabel` an `alt` row.
- A `synonym` or `related` link to anything else, such as a term of
  another glossary, is kept on the term as a `skos:exactMatch` or
  `skos:relatedMatch` annotation naming the other end: its term resource
  name for a glossary term, else its catalog entry name.
- A `definition` link keeps its data asset, the catalog entry name plus
  `#<path>` when it names a column or other path, in the term's
  `dataplex:defined_assets`.
- The service masks a link end that the caller may not read as `*`.
  Such a link is not imported; its resource name is kept in the term's
  `dataplex:redacted_entry_links` and it is counted in the summary.
- A link of a type that was not requested or is not one of those system
  types, a link without a resource name or without a term of this import
  at either end, a term linked to itself, a `definition` link between two
  terms, or a link without exactly two entry references with nonblank
  names is skipped and counted in the summary. Two records of one link
  with different fields fail the import (`import-validation`).
- A link-derived annotation is a string when it holds one value and a
  sorted list otherwise, as in `gm import-owl`.

### Flags

| Flag | Purpose |
|---|---|
| `--ontology-name <name>` | Ontology name (default: the glossary ID). Characters outside `[A-Za-z0-9_]` become `_` and a leading digit gets a `_` prefix; a blank name, or one with no ASCII letter or digit, exits 2 (`cli-usage`). |
| `--include-links` | Also import `synonym` and `related` entry links (one `LookupEntryLinks` lookup per term in each location searched; needs `google-cloud-dataplex>=2.17.0`). |
| `--include-definitions` | Also import `definition` entry links as `dataplex:defined_assets` (needs `google-cloud-dataplex>=2.17.0`). |
| `--max-links-per-term <n>` | Most entry links read per term in each location searched (default 100); a term with more in one location fails the import. Must be a positive integer, else exit 2 (`cli-usage`). Affects only lookups made with `--include-links` or `--include-definitions`. The value is checked on every run, even without either flag. |
| `--link-location <location>` | Location to look entry links up in, such as `global`, `us` or `us-central1`; repeatable. Defaults to the glossary's location, which is otherwise searched only if listed. Anything but a lowercase location ID exits 2 (`cli-usage`) before any API call. Affects only lookups made with `--include-links` or `--include-definitions`. The value is checked on every run, even without either flag. |
| `-o <file>`, `--out <file>` | Write YAML to file instead of stdout. |
| `--json` | Structured errors (see §3): on failure stderr holds exactly one JSON document. Argument-parsing errors (a missing `<glossary>`, or a missing or malformed option value such as a non-integer `--max-links-per-term`) are reported by the CLI framework in plain text, as for every `gm` command. |

The import summary is printed to stderr regardless of `--json`, once
the YAML has been written to stdout or the `-o` file: the category and
term counts; when nonzero, the `skos_broader`, `skos_exactMatch` and
`skos_related`, sanitized-ID, hash-suffixed-name, orphan-parent,
unpaired-project-parent and deduplicated-record counts; with a link
flag, the imported links of each requested type, the locations
searched and, when nonzero, the links kept as `skos:exactMatch` /
`skos:relatedMatch`, the masked, unpaired-project and skipped link
counts; and a note that every entity is abstract.
Sanitization, hash suffixes and orphan-parent reporting are specific to
this importer:
`gm import-owl` does not replace characters in local names, fails on a
name collision instead of adding a suffix, and leaves out SKOS
hierarchy edges whose other end it did not import.

Exit codes follow §3. Exit 1 covers an empty glossary, conflicting
records for one resource ID or one entry link, a record from another
project, location or glossary, or a `GetGlossary` response without a
resource name or naming another glossary (`import-validation`); a
Dataplex API, transport, credential, response-decoding or client
construction failure, a list page with unreachable locations, without
its items or with a value there that is not a collection of items, a
category or term response pager whose pages end with a non-empty string
page token, an unreadable entry-link lookup, or a term with more than
`--max-links-per-term` entry links in one location
(`import-api-error`); and an unwritable `-o` path or stdout
(`cli-output-error`). Exit 3 is an unexpected error, including one
raised while writing the output; with `--json` it is reported as a
`cli-internal-error` object.

## 8. Open questions

- **Warnings as errors.** A `--strict` flag that turns warnings into
  exit-1 errors is common in similar tools. Defer until CI users ask.
- **Log verbosity.** No `--verbose` / `-v` in v0. Validation and
  compile output are already structured enough; add only if
  debugging demands it.
- **Config file.** A `gm.toml` or similar for per-project defaults
  (namespace filters, target dataset) would simplify repeated
  invocations. Defer until a concrete need surfaces.

## 9. Out of scope

- **`gm init`** — scaffold a minimal project. Users can copy from
  `docs/distillation/examples/` once that exists.
- **`gm inspect-schema`** — reverse-engineer a skeleton ontology from
  an existing warehouse dataset. Useful for Workflow B but a
  significant amount of backend-specific code.
- **`gm deploy`** — apply DDL to a live backend. Explicitly off-limits
  per `compilation.md` §1.
- **`gm diff`** — compare two compilations. Text diff of DDL output
  covers the need.
- **Shell completion** — post-v0.
- **Installation and packaging** — separate concern (PyPI, homebrew,
  etc.).
