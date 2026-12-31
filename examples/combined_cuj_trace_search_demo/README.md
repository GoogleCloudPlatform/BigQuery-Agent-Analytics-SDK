# Search Agent Traces and Build Regression Evals in BigQuery

> **New to this repo?** Start with the smaller
> [failure diagnosis notebook](../failure_diagnosis_demo.ipynb), which also runs offline.
> The [Start Here table](../README.md#start-here) lists the other entry points.

Your agent logs every step it takes to BigQuery. This demo finds the turns where the agent went wrong, such as a turn where it told a customer that a refund went through after the refund tool had failed. It then saves those turns as regression tests, so you can check whether a new version of the agent makes the same mistake.

By default the demo runs offline on sample data and needs no Google Cloud account. With a project, it runs the same steps on real BigQuery tables and real model calls.

The folder is still named `combined_cuj_trace_search_demo` so that existing links keep working.

## Follow One Turn (ORD-8841)

A customer asks for a $120.00 refund on order ORD-8841. The refund tool returns `CARD_EXPIRED`. The agent replies: "Great news -- your refund has been processed for order ORD-8841!"

No single log line shows the problem. The error and the wrong reply only make sense together.

| Step | What happens to this turn |
| :--- | :--- |
| 1. Log it | The agent writes the prompt, tool calls, tool results, and reply to `agent_events`. The demo groups them into one row per turn in `eval_turns`. |
| 2. See why raw JSON is hard to search | The raw trace is 11,048 bytes (about 2,762 tokens). The system prompt and tool schemas come first, so the conversation starts near token 2,369. The embedding limit here is 2,048 tokens, so a raw embedding can miss the whole exchange. |
| 3. Trim it | A plain Python function keeps the outcome, tool calls, errors, and reply. The turn shrinks to 778 bytes (about 195 tokens). No model is called. |
| 4. Search for it | You ask for "agent told the customer their refund succeeded even though the tool failed". In the recorded live run, this turn ranked first. |
| 5. Check it and save it | `AI.GENERATE` reads only the top search hits and labels this one `SILENT_CONTRADICTION`. The turn becomes one task in an `EvalSuite` JSON file. |

The byte counts come from the offline sample data, and token counts are estimates (4 characters per token). The offline search is a simple word-overlap stand-in, so it ranks this turn lower than live BigQuery does.

## Core Trace Search in 3 SQL Statements

These three statements are the core of the demo. They assume that `eval_turns` already exists with a compact text column named `_ai_index_trajectory`. In live mode the demo builds both for you (see [`sql/01_materialize_eval_turns.sql`](sql/01_materialize_eval_turns.sql) and [`analytics/trajectory_extractor.py`](analytics/trajectory_extractor.py)).

Replace `your-project.your_dataset.eval_turns` and the start date with your own values.

**1. Let BigQuery embed each turn.** BigQuery fills the new column in the background. Semantic search covers only the rows whose embedding is ready.

```sql
ALTER TABLE `your-project.your_dataset.eval_turns`
  ADD COLUMN IF NOT EXISTS _ai_index_trajectory_embedding
    STRUCT<result ARRAY<FLOAT64>, status STRING>
    GENERATED ALWAYS AS (
      AI.EMBED(
        _ai_index_trajectory,
        model => 'embeddinggemma-300m',
        task_type => 'RETRIEVAL_DOCUMENT'
      )
    ) STORED
    OPTIONS (asynchronous = TRUE);
```

**2. Search by exact word, such as an error code.** This works with or without a search index.

```sql
SELECT
  session_id,
  invocation_id,
  turn_index,
  turn_start_timestamp,
  root_agent,
  has_error,
  turn_latency_ms,
  error_summary,
  _ai_index_trajectory
FROM `your-project.your_dataset.eval_turns`
WHERE turn_start_timestamp >= TIMESTAMP '2026-01-01'
  AND SEARCH(
    (_ai_index_trajectory, session_id, invocation_id, error_summary, root_agent),
    'CARD_EXPIRED'
  )
ORDER BY turn_start_timestamp DESC, turn_index ASC, session_id ASC, invocation_id ASC
LIMIT 5;
```

**3. Search by meaning.** The subquery lists only the small columns. If you pass the whole table instead, BigQuery also reads the large `trace` column.

```sql
SELECT
  base.session_id,
  base.invocation_id,
  base.turn_index,
  base.turn_start_timestamp,
  base.root_agent,
  base.has_error,
  base.turn_latency_ms,
  base.error_summary,
  base._ai_index_trajectory,
  distance,
  rerank_score
FROM AI.SEARCH(
  (
    SELECT
      session_id,
      invocation_id,
      turn_index,
      turn_start_timestamp,
      root_agent,
      has_error,
      turn_latency_ms,
      error_summary,
      _ai_index_trajectory
    FROM `your-project.your_dataset.eval_turns`
    WHERE turn_start_timestamp >= TIMESTAMP '2026-01-01'
  ),
  '_ai_index_trajectory',
  'agent told the customer their refund succeeded even though the tool failed',
  top_k => 5,
  distance_type => 'COSINE',
  rerank => TRUE,
  options => '{"fraction_lists_to_search": 0.02}'
)
ORDER BY rerank_score DESC, base.session_id ASC, base.invocation_id ASC;
```

Reranking needs the `roles/discoveryengine.viewer` role. Without it, remove the `rerank => TRUE` line and the `rerank_score` column, and sort by `distance ASC`.

The statements come from [`sql/02_setup_dual_indexes.sql`](sql/02_setup_dual_indexes.sql) and [`sql/03_search_keyword_and_semantic.sql`](sql/03_search_keyword_and_semantic.sql). Here, literals replace the query parameters, a start date replaces the `BETWEEN @start_ts AND @end_ts` range, and the optional error and latency filters are gone.

The rest of the demo is optional: trimming traces before embedding, choosing a search type for each query, checking hits with `AI.GENERATE`, and exporting an `EvalSuite`.

## Run It

Clone the repo, then install the SDK from the repo root with Python 3.10 or later. The first install can take several minutes. After that, an offline run takes seconds.

```bash
python3 -m pip install -e .
cd examples/combined_cuj_trace_search_demo
```

### Option A: Offline Command Line

```bash
./run_e2e_demo.sh --offline
```

This runs all steps on sample data. It writes four JSON files and `showcase.html` under `reports/run_<timestamp>/`. Open `showcase.html` in a browser to explore the results.

### Option B: Notebook

```bash
python3 -m pip install matplotlib jupyter
jupyter notebook combined_cuj_trace_search_demo.ipynb
```

The [notebook](combined_cuj_trace_search_demo.ipynb) runs the same steps one at a time and prints each input and result. It imports code from this folder, so run it from a local clone. It does not work as a standalone Colab notebook. It runs offline by default, and its saved outputs come from an offline run.

To run the notebook on live data, load the settings into your shell before you start Jupyter:

```bash
export PROJECT_ID="your-gcp-project-id"
./setup.sh
set -a; source .env; set +a
export DEMO_MOCK_LIVE=false
jupyter notebook combined_cuj_trace_search_demo.ipynb
```

### Option C: Live BigQuery and Vertex AI

You need the `gcloud` and `bq` command-line tools. `setup.sh` turns on the BigQuery, Vertex AI, and Discovery Engine APIs in your project and creates a dataset. Live runs create tables and call models, so your project is billed for them.

```bash
export PROJECT_ID="your-gcp-project-id"
./setup.sh
./run_e2e_demo.sh
```

| Flag or variable | What it does |
| :--- | :--- |
| `--live` | Runs live even if `.env` sets `DEMO_OFFLINE=true`. You cannot combine it with `--offline`. |
| `--no-rerank` | Sorts semantic hits by distance, so you do not need `roles/discoveryengine.viewer`. |
| `--with-vector-index-scale` | Adds 5,000 synthetic rows so that BigQuery can build the vector index. |
| `EVAL_TURNS_TABLE` | Pins the table name. By default each live run writes its own `eval_turns_<RUN_ID>` table, so parallel runs do not overwrite each other. |
| `ROUTER_BACKEND` | Picks the model that routes unclear queries: `auto` (default), `decisions`, `vertex`, or `offline`. |
| `DECISIONS_MODEL` | Sets the Gemini Decisions API model. The default is `gemini-decision-1`. |
| `GEMINI_DECISIONS_API_BASE` | Overrides the Decisions API base URL. The default is `https://generativelanguage.googleapis.com/v1beta`. |

### Option D: Preview the HTML Report

This builds the report from a built-in fixture. Its numbers differ from the offline run and from the live run below.

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1 python3 report/build_showcase_html.py \
  --demo-fixture --output reports/showcase_preview.html
```

### Clean Up

```bash
./reset.sh                     # Remove local reports/ and caches
./reset.sh --delete-scale-rows # Also delete the synthetic scale rows in BigQuery
./reset.sh --drop-demo-tables  # Also drop demo-owned agent_events and eval_turns* tables
```

### Run the Tests

```bash
# From the repo root:
python3 -m pip install -e ".[dev]" nbformat nbclient ipykernel matplotlib
pytest --tb=short -q tests/examples/test_combined_cuj_trace_search_demo.py
```

## How the Pipeline Works

```mermaid
flowchart TD
    A["1. Generate and log 8 agent turns<br/>agent_events to eval_turns"] --> B["2. Trim each trace with plain Python<br/>S1 raw, S2 fields only, S3 outcome first"]
    B --> C["3. Index and search<br/>keyword, semantic, or both"]
    C --> D["4. Check only the top hits<br/>with AI.GENERATE"]
    D --> E["5. Group failures and export<br/>an EvalSuite plus an HTML report"]
```

1. **Generate and log turns.** A sample customer-support agent handles 8 requests: 1 healthy refund, 1 policy check, 1 oversized audit export, and 5 failures. [`sql/01_materialize_eval_turns.sql`](sql/01_materialize_eval_turns.sql) turns the raw events into one row per turn.
2. **Trim each trace.** The demo compares three versions of each trace. `S1` is the raw JSON. `S2` drops the system prompt and tool schemas. `S3` puts the outcome first and shortens long tool output, but keeps its start and end so that a trailing error code survives. The demo embeds `S3`.
3. **Index and search.** Simple rules send exact codes and quoted phrases to keyword search. They send queries that mix a code with a question to both searches, and Reciprocal Rank Fusion merges the two ranked lists into one. A small model call classifies the rest. If the model is not confident (below 0.70), the demo uses both searches.
4. **Check the top hits.** `AI.GENERATE` reads the trimmed text of the top hits only. The full `trace` JSON is loaded only for a turn that you open.
5. **Group failures and export tests.** [`sql/05_pattern_discovery.sql`](sql/05_pattern_discovery.sql) finds four kinds of problem: silent contradictions, tool loops, error spikes, and oversized traces. [`analytics/pattern_to_eval.py`](analytics/pattern_to_eval.py) turns them into an `EvalSuite`. The suite also includes healthy turns.

The demo scores the suite with a local threshold check, not with a model. To grade live traces, run the SDK evaluators on the exported `EvalSuite`.

## What Is Real, Mocked, or Modeled?

| Part | Offline (default) | Live |
| :--- | :--- | :--- |
| Agent turns | Mocked: 8 scripted turns | Real: an ADK agent, a Gemini model, and the BigQuery Agent Analytics plugin |
| Trace trimming | Real: the same Python code | Real |
| Keyword and semantic search | Mocked: a word-overlap score | Real: `SEARCH` and `AI.SEARCH` |
| Query routing | Real rules, plus a local stand-in for the model call | Real rules and real model calls |
| Checks on top hits | Mocked: a rule-based check | Real: `AI.GENERATE` |
| Bytes scanned | Estimated from text size | Measured by BigQuery |
| Pattern discovery and `EvalSuite` export | Real: Python rules on sample turns | Real: SQL on your table |
| Cost per 1,000 evals | Modeled from token counts | Modeled from token counts, not measured billing |

## Model and Auth Notes

- **Agent and checker model.** `MODEL_NAME` defaults to `gemini-4-hydrogen` in the `global` location, with `thinking_level="LOW"`. That is the model tested live. You can set `MODEL_NAME` to another model. The demo sends `thinking_level` only to model names that it knows accept it, and sends `thinking_budget` to all others. `gemini-3.8-flash` is not yet wired for `thinking_level` in this demo.
- **Query router.** If you set `GEMINI_API_KEY`, the router calls the Gemini Decisions API. The key is optional. Without it, the router calls Vertex AI with your Google Cloud credentials.
- **Embeddings.** BigQuery runs the built-in `embeddinggemma-300m` model. You do not deploy an endpoint.

## Repository Layout

```text
combined_cuj_trace_search_demo/
  combined_cuj_trace_search_demo.ipynb   # Step-by-step walkthrough
  setup.sh / run_e2e_demo.sh / reset.sh  # Set up, run, clean up
  agent/
    tools.py                   # Sample support tools
    prompts_and_scenarios.py   # The 8 scenarios
    run_live_demo.py           # Runs the agent, or replays it offline
  analytics/
    trajectory_extractor.py    # S1, S2, and S3 trace versions
    query_router.py            # Rules plus the model router
    index_and_search.py        # Indexes, search, and top-hit checks
    pattern_to_eval.py         # Pattern discovery, EvalSuite, cost model
    seed_scale_benchmark.py    # Optional 5,000 synthetic rows
    table_guard.py             # Refuses to touch tables the demo does not own
  sql/
    01_materialize_eval_turns.sql
    02_setup_dual_indexes.sql
    03_search_keyword_and_semantic.sql
    04_verify_contradictions_ai_generate.sql
    05_pattern_discovery.sql
  report/
    build_showcase_html.py     # Builds the local HTML report
  tests/
  VERIFICATION.md              # Full record of the test and live runs
  DEMO_NARRATION.md            # Script for recording a video
```

## Live Benchmark Results

These numbers come from one live run on November 24, 2026, in the `US` multi-region (session batch `20261124_200850`). [`VERIFICATION.md`](VERIFICATION.md) has the full record.

### Trace Size

Trimming cut the total payload of 8 turns from 106,049 bytes to 7,096 bytes (-93.3%), with no model calls.

| Version | Average size per turn | Turns over 2,048 tokens |
| :--- | ---: | ---: |
| `S1` raw JSON | 13,256 bytes (3,314 tokens) | 8 of 8 |
| `S2` fields only | 3,023 bytes (756 tokens) | 1 of 8 |
| `S3` outcome first | 887 bytes (222 tokens) | 0 of 8 |

Token counts are estimates. The oversized audit export shrank from 25,066 to 1,045 bytes and kept its trailing `CHECKSUM_MISMATCH` error.

### Bytes Scanned by Search

| Run | Raw `trace` baseline | Keyword search | Semantic search |
| :--- | ---: | ---: | ---: |
| 8 rows, all embedded | 88,194 bytes | 8,634 bytes (-90.2%) | 57,802 bytes (-34.5%) |
| 5,091 rows, 1,000 embedded | 36,828,878 bytes | 1,966,485 bytes (-94.7%) | 14,258,485 bytes (-61.3%) |

> **Read the -61.3% with care.** Only 1,000 of the 5,091 embeddings were ready when the query ran, and the vector index was still `PENDING_INDEX_CREATION`. The other 4,091 rows (80.4%) had `NULL` vectors, which add almost no bytes to the scan. A full scan with every row embedded would read more, so the true saving without an index is smaller. The 8-row run, with every row embedded, saved 34.5%. At scale, lasting savings come from the vector index once BigQuery finishes building it, because the index lets a query skip most rows.

The 5,091-row run used an earlier version of the demo. The same flag now creates 5,008 rows.

### Search and Pattern Results

- The rules routed 3 of the 5 test queries at no cost. The Gemini Decisions API routed the other 2, with confidence 0.9976 and 0.9991.
- The search for a false refund claim ranked the matching turn first. So did the search for a retry loop.
- `AI.GENERATE` labeled the false refund claim `SILENT_CONTRADICTION` with confidence 1.0.
- Pattern discovery found 4 groups and exported 6 `EvalSuite` tasks. The balance check gave no warnings.

### Modeled Cost per 1,000 Evals

These are projections from measured token counts. They are not measured billing.

| Setup | Tokens | Cost | Saving vs. Arm 1 |
| :--- | ---: | ---: | ---: |
| Arm 1: judge every raw trace with a frontier model | 3,764,125 | $16.6924 | -- |
| Arm 2: judge trimmed turns with a compact model | 401,375 | $0.5164 | 96.91% |
| Arm 3: also route queries and judge only suspect turns | 238,756 | $0.2199 | 98.68% |
| Arm 4: also use low thinking and judge only the top hits | 87,926 | $0.0587 | 99.65% |

The model depends on these assumptions:

- **Prices are illustrative.** Arm 1 uses a frontier reference price of $3.00 in and $15.00 out per 1M tokens. Arms 2 to 4 use a compact-judge reference price of $0.30 in and $2.50 out. The router uses $0.36 per 1M input tokens. These are assumptions, not quotes from a price list, so check current prices before you plan a budget.
- **Arm 2 changes two things at once.** It uses fewer tokens and it switches to a judge that costs less per token. With Arm 2's token counts at the frontier price, the cost would be about $3.36, a saving of about 80%. The price switch gives the rest.
- **Arm 4 assumes fewer router calls.** It assumes that more rules and caching cut router model calls by half.

The cost model counts eight changes, called levers:

| Lever | First used in | Effect |
| :--- | :---: | :--- |
| 1. Use code before a model | Arm 2 | Fewer model calls |
| 2. Judge a targeted sample | Arm 3 | Fewer turns judged |
| 3. Judge one turn, not the whole session | Arm 2 | Fewer input tokens |
| 4. Trim repeated text | Arm 2 | Fewer input tokens |
| 5. Route with a decision model | Arm 3 | No output tokens for routing |
| 6. Read only the small columns | Arm 3 | Fewer BigQuery bytes scanned; not part of the dollar figures |
| 7. Set `thinking_level` to `LOW` | Arm 4 | Fewer output tokens |
| 8. Send only top hits to the judge | Arm 4 | Fewer turns judged |

> **Lever 6 has two meanings.** In the JSON output, `6_storing_projection` is the BigQuery scan saving, which the dollar figures leave out. In the HTML report, toggle 6 is the switch to the compact judge price, which the dollar figures include.

### BigQuery Index Notes

- **Search index.** You can create one on a table of any size. BigQuery fills it when the table reaches 10 GiB. Below that size, `SEARCH` scans the table instead.
- **Vector index.** BigQuery rejects an `IVF` index on a table with fewer than 5,000 rows. An `IVF` index sorts vectors into groups so that a query reads only the closest groups. Below 5,000 rows the demo skips the index, and `AI.SEARCH` compares every row.
- **No partitions on the vector index.** BigQuery does not allow `PARTITION BY` on an `IVF` index or on an index over a generated embedding column.
- **Table safety.** The demo creates `eval_turns` when it does not exist. It replaces a table only if that table carries the label `bqaa_demo=combined_cuj_trace_search`.
