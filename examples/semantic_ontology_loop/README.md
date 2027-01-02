# Semantic ontology loop: trace, context, trace

**SYNTHETIC data · example only · runs offline · parts 1 and 2 of 4 (M1, M2)**

Issue #938 plans a demo of an agent whose business context is pinned, whose
actions are approved, and whose past runs can be replayed. The story is made
up: a finance team tracks net revenue retention (NRR) for EMEA, and a steward
approves a retention credit for a group of Benelux customers.

Part 1 builds the concept files, the approved action and the telemetry gate.
Part 2 publishes the files to a local store, serves them to callers who may read
them, and turns a session in `agent_events` into a derived draft. Nothing here
computes NRR or replays a run yet.

## Run

```bash
python examples/semantic_ontology_loop/run.py --stage m1
python examples/semantic_ontology_loop/run.py --stage m2

python examples/semantic_ontology_loop/ablation.py \
    --fixture examples/semantic_ontology_loop/fixtures/ablation_cases.json

pytest tests/examples/test_semantic_ontology_loop_m1.py \
       tests/examples/test_semantic_ontology_loop_m2.py -q
```

You need Python 3.10 or later and PyYAML, and for stage `m2` also the SDK
(`pip install -e .`). The two scripts call no model, use no network or
credentials, and write no files. They exit with status 1 if a check fails.

## What is here

| File | What it does |
|------|--------------|
| `schema.py` | Reads and writes OKF v0.2 concept files, computes their identities, and holds the contract and ledger of the one action |
| `telemetry_linter.py` | Checks a telemetry event before it is written |
| `ablation.py` | Answers the same cases without and with the context and compares both with pinned results |
| `offline_store.py` | Answers the SDK's list-traces query from rows in memory, and keeps the bytes of each published snapshot |
| `compiler.py` | Turns one session in `agent_events` into a derived concept file |
| `dual_store.py` | Publishes a bundle, pins what is served, and checks the caller's rights |
| `steward_queue.py` | Holds drafts for a steward, and has the three functions an agent can call |
| `_compat.py` | Loads modules of `okf_bqaa_adapter`, `okf_attested_computation` and `agent_memory`, which are reused unchanged |
| `run.py` | Runs the pieces together, one stage per part |
| `fixtures/` | The `emea_nrr_v1` and `emea_nrr_v2` bundles and their pinned identities, the Week 0 `agent_events` rows, the resolver manifest, and the ablation cases |

### Concept files

Reading a file of the bundle and writing it again gives the same bytes. A file
that would come out different is refused, for example one with CRLF line ends, a
comment or a duplicate key. OKF allows more forms than this; the restriction is
this example's own. Every file is marked `origin: derived` and `status: draft`.

The identities come from `compute_identities` in `okf_bqaa_adapter`. Three of its
compile manifests are used as they are, and the resolver manifest is this
example's own. Editing it changes `snapshot_id` and `publication_id`.

### The action

`actions/apply-emea-retention-credit.md` declares the four properties of the
Apache Ossie actions draft. That draft can still change, and the field names
below are this example's own (`action_schema: semantic-ontology-loop/action-v1`).

| Property | What is checked |
|----------|-----------------|
| `grounded_inputs` | The segment must be the path of a Customer Segment concept in the bundle. A customer ID or a table name is refused |
| `declared_impact` | The requested operation must be declared. An undeclared `DELETE` is refused |
| `deterministic_rules` | The amount must be above 0 and at most `max_amount_eur` |
| `reversibility` | The action must declare a human confirmation, an undo action and an undo window. The draft accepts an undo window or a confirmation |

An approval holds the digest of the exact request, the approver, an expiry time
and a nonce. The ledger writes a credit only if all four are valid, and each
nonce and each `action_ref` works for one credit. A credit can be undone once,
before its window ends. The undo adds a reversing entry and needs no second
approval.

### The telemetry gate

An event must have exactly the fields of its kind. A rank is a whole number from
1 to 100, a status or action is one of a few fixed words, and `context_ref` and
`action_ref` must equal the refs of the current run. Anything else is refused
and not written, including lists, JSON or base64 text, and the keys in
`NEVER_EMIT`.

### The ablation

A fixed text lookup stands in for the agent. It gets the prompt but not the
expected answers, and answers are scored by exact match, so there is no judge
model. Three cases need the bundle and two don't. The check fails if the bundle
doesn't raise the score on the first three, if it changes an answer on the other
two, or if any answer, score or word count differs from the pinned one.

This tests the harness. It does not show that context helps a real model.

### From a session to a derived file

`compiler.py` reads the Week 0 session with the SDK's own `Client.list_traces`.
Only BigQuery is replaced: the stand-in of `examples/agent_memory` answers the
query of SDK 0.8.0 with a user, a start time and a limit, and raises
`NotImplementedError` for any other filter or statement.

Every row must hold an event the telemetry gate accepts, or nothing is compiled.
The result is one file under `derived/` with the number of events per status and
a hash of the rows. It has its own `bundle_key`. An edit to a row changes its
`snapshot_id`, in any column the SDK returns except `user_id`, which is left out
for privacy. The canonical bundle is not read or written.

### Publishing and serving

A publication is one context: pages, snippets, and the tables they are drawn
from. `emea_nrr_v2` is `emea_nrr_v1` with Benelux left out after Q2 2026, and a
snippet that says how to filter it.

| Store | What it holds | What changes it |
|-------|---------------|-----------------|
| `okf` aspect | `snapshot_id` and file hashes of the bundle | Publishing, or a push by the catalog CLI (`simulate_kcmd_push`) |
| `okf-context-runtime` aspect | The `publication_id` and `snapshot_id` that are served | Publishing only |
| Payload store | The bytes of the files in rank order, their tables, and what decided the rank | Publishing, once per `snapshot_id` |

A caller needs the right to discover the entry and the right to read every table
of the publication. Both are checked on every call, so an old `context_ref`
stops working when a right is revoked. If one right is missing or the policy
can't be reached, the whole context is refused with `ACCESS_DENIED` and the
missing right (`discovery`, `data`, `publish` or `policy`). An unknown ref and a
draft get the same answer.

### Drafts

`ontology_create_page` and `draft_from_checkout` keep a change as a `DRAFT`.
Searches don't return it until a steward publishes it. This state belongs to the
queue; the `status: draft` in the files stays as it is. Publishing is refused if

- a snippet asserts something its page doesn't say,
- the draft names a source that the resolver manifest doesn't list, or would
  change which tables the context is drawn from, or
- a file changed after the draft was made.

A draft holds a copy of the served file it changes. So a steward needs the same
rights as any reader to list the drafts, see the citations or publish.

`ontology_submit_feedback` adds one to the citations of an item. The counts
change neither the order nor a draft. Comparing them with outcomes is left to
part 4.

## Limits

- Approvals are not signed. The caller is trusted to pass only real ones.
- The ledger lives in memory and no money moves.
- The gate covers only events sent through it. It is not connected to the
  BigQuery Agent Analytics plugin.
- Prompt sizes are counted in words, not in a model's tokens.
- The catalog, the access rights and the catalog push are local models. Callers
  are plain strings that nobody authenticates, and the three functions are
  Python methods, not an MCP server.
- Conflicts and sources are found from the frontmatter only. A draft whose text
  contradicts a page, or hides where it comes from, has to be caught by the
  steward.
- The tables of a context can't change after it is first published.
- A row must hold the event itself. The plugin wraps a tool result in more
  fields, and the compiler refuses such rows. It doesn't check the other
  columns, and copies nothing from them but the session ID.
- The project, tables, sessions and customers in the fixtures do not exist.
