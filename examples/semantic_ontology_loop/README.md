# Semantic ontology loop: trace, context, trace

**SYNTHETIC data · example only · runs offline · part 1 of 4 (M1)**

Issue #938 plans a demo of an agent whose business context is pinned, whose
actions are approved, and whose past runs can be replayed. The story is made
up: a finance team tracks net revenue retention (NRR) for EMEA, and a steward
approves a retention credit for a group of Benelux customers.

This first part builds the pieces the later parts need. It does not compute NRR,
publish or replay anything, or read `agent_events`.

## Run

```bash
python examples/semantic_ontology_loop/run.py --stage m1

python examples/semantic_ontology_loop/ablation.py \
    --fixture examples/semantic_ontology_loop/fixtures/ablation_cases.json

pytest tests/examples/test_semantic_ontology_loop_m1.py -q
```

You need Python 3.10 or later and PyYAML. The two scripts call no model, use no
network or credentials, and write no files. They exit with status 1 if a check
fails.

## What is here

| File | What it does |
|------|--------------|
| `schema.py` | Reads and writes OKF v0.2 concept files, computes their identities, and holds the contract and ledger of the one action |
| `telemetry_linter.py` | Checks a telemetry event before it is written |
| `ablation.py` | Answers the same cases without and with the context and compares both with pinned results |
| `_compat.py` | Loads modules of `okf_bqaa_adapter` and `okf_attested_computation`, which are reused unchanged |
| `run.py` | Runs the pieces together |
| `fixtures/` | The `emea_nrr_v1` bundle and its pinned identities, the resolver manifest, and the ablation cases |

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

## Limits

- Approvals are not signed. The caller is trusted to pass only real ones.
- The ledger lives in memory and no money moves.
- The gate covers only events sent through it. It is not connected to the
  BigQuery Agent Analytics plugin.
- Prompt sizes are counted in words, not in a model's tokens.
- The project, tables, sessions and customers in the fixtures do not exist.
