# Streamlit Dashboard Walkthrough

End-to-end setup and verification for `dashboards/streamlit/` (requires a local
checkout of this repository). For deep dashboard architecture, panel semantics,
and troubleshooting, see [dashboards/streamlit/README.md](../../../dashboards/streamlit/README.md).

Streamlit exposes two surfaces — confirm which one the user wants before running
`views create-all`:
- **ADK Agents (default):** Queries 4 typed analytical views
  (`{prefix}llm_responses`, `{prefix}tool_starts`, `{prefix}tool_completions`,
  `{prefix}tool_errors`) plus the base `agent_events` table. **Requires Step 2 (`views create-all`, unless the 4 views already exist and point at `<TABLE_ID>`).**
- **BQCA Prompt & Response Logging (`BQAA_PROFILE=bqca` or `?profile=bqca`):**
  Reads the raw logging table directly. **Skip Step 2** — no typed views needed.
  *(Note: the BQCA manual logs to `agent_events`, `.env.sample` sets
  `BQ_TABLE_ID=agent_events` which wins when `BQCA_TABLE_ID` is unset, and the
  app fallback when both are unset is `bqca_prompt_response_logs` — always
  confirm the user's actual table name.)*

> **Shell persistence note:** Coding-agent harnesses typically start a fresh
> shell per command, so `source .venv/bin/activate` and `export VAR=...` do not
> persist across calls. Prefer invoking `.venv/bin/python`, `.venv/bin/bq-agent-sdk`,
> `.venv/bin/bqaa`, and `.venv/bin/streamlit` directly, and pass
> `GOOGLE_APPLICATION_CREDENTIALS=...` inline per command (or via `.env`).

---

## Step 0: Collect Target Parameters (Read-Only)

Confirm with the user:
1. `PROJECT_ID` (GCP project ID)
2. `DATASET_ID` (BigQuery dataset ID)
3. `TABLE_ID` (confirm actual table name; typically `agent_events` for ADK, and either `agent_events` or `bqca_prompt_response_logs` for BQCA)
4. `LOCATION` (optional; set if dataset is outside `US`, e.g. `EU` or `us-central1`)
5. Surface: `adk` (default) or `bqca`
6. `VIEW_PREFIX` (ADK surface only; default `adk_`)
7. Auth mode: **ADC** (default for local dev; works with `gcloud` ADC or GCE/Cloud Run metadata) or **Service Account / WIF JSON key** (`GOOGLE_APPLICATION_CREDENTIALS`)

---

## Step 1: Preflight Checks (Read-Only)

Run these read-only checks from the repository root before mutating anything:

### 1a. Check Credentials First (Read-Only, Fails Fast Before Installing Packages)
`bq-agent-sdk doctor` does **not** check general ADC/IAM setup on its own.
Verify credentials before asking to create a virtualenv or install packages:
- **ADC (default):** If `gcloud` is installed, verify an ADC token can be minted
  (on GCE/Cloud Run without `gcloud`, Step 1c verifies metadata-server ADC directly):
  ```bash
  gcloud auth application-default print-access-token >/dev/null && echo "ADC_OK"
  ```
- **Service Account / WIF JSON key (no `gcloud` required):** Verify the file
  exists without printing its contents (pass
  `GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>"` inline on each CLI command below):
  ```bash
  test -f "<KEY_PATH>" && echo "SA_KEY_OK"
  ```

### 1b. Verify Python, Virtualenv, Dependencies, & `--dry-run` Hard Gate
Check Python ≥ 3.10 and whether `.venv` already exists:
```bash
python3 --version
test -x .venv/bin/python && echo "VENV_PRESENT" || echo "NO_VENV"
```
- **If `VENV_PRESENT`:** Run the dependency import check first (including
  `db_dtypes`, required by BigQuery `.to_dataframe()`):
  ```bash
  .venv/bin/python -c "import streamlit, plotly, pandas, dotenv, db_dtypes; print('STREAMLIT_DEPS_OK')"
  ```
  If imports fail, ask for **explicit user approval** before running
  `.venv/bin/pip install -e '.[streamlit]'`.
- **If `NO_VENV`:** Ask for **explicit user approval** before creating `.venv`
  and installing from the repo checkout (avoids Debian 12+ / Ubuntu 24.04
  PEP 668 `externally-managed-environment` errors):
  ```bash
  python3 -m venv .venv
  .venv/bin/pip install -e '.[streamlit]'
  ```
  *(If `python3 -m venv` fails with `ensurepip is not available` on Debian/Ubuntu,
  hand `sudo apt-get install -y python3-venv` to the user.)*
  Then run the import check above.

Finally, enforce the `--dry-run` **hard gate**:
```bash
.venv/bin/bq-agent-sdk views create-all --help | grep -q -- --dry-run && echo "DRY_RUN_OK"
```
**If `DRY_RUN_OK` does not print, STOP** — the installed SDK predates
`--dry-run` (unreleased after `0.7.0`). Ask the user to update the checkout to
`main` and reinstall with `.venv/bin/pip install -e '.[streamlit]'`; never run
`views create-all` unpreviewed.

### 1c. Read-Only BigQuery Probe & `bq-agent-sdk doctor`
First run a 0-byte probe to confirm `<DATASET_ID>` exists and the active
identity can read dataset metadata and submit BigQuery jobs
(`bigquery.jobs.create` — `roles/bigquery.jobUser`). Table read access
(`roles/bigquery.dataViewer`) and view write access (`roles/bigquery.dataEditor`)
are confirmed when `doctor` and `views create-all` run:
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/python -c '
from google.cloud import bigquery
c = bigquery.Client(project="<PROJECT_ID>")
ds = c.get_dataset("<PROJECT_ID>.<DATASET_ID>")
c.query("SELECT 1", job_config=bigquery.QueryJobConfig(dry_run=True), location=ds.location)
print("BQ_PREFLIGHT_OK", ds.location)
'
```
If this raises `404 Not found: Dataset`, note that neither `bqaa seed-events`
nor `views create-all` creates datasets. Hand dataset creation to the user
(human boundary), or preview `bq --location=<LOCATION> mk --dataset <PROJECT_ID>:<DATASET_ID>`
and obtain **explicit user approval** before running it.

Next run `bq-agent-sdk doctor`:
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/bq-agent-sdk doctor \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  --format json
```
*(Add `--location "<LOCATION>"` if the dataset is outside `US`.)*

- **Important:** `bq-agent-sdk doctor` exits `0` even when checks report
  warnings or errors. Inspect the JSON output explicitly:
  - `schema.status` should be `"ok"`, or `"warning"` with only
    `missing: ["content_parts"]` on **either** a `bqaa seed-events` ADK table
    **or** a documented 15-column BQCA table (neither Streamlit ADK views nor
    BQCA read `content_parts`).
  - For **Streamlit ADK**, `content` is required by all 4 views, `latency_ms`
    by 3/4, and `attributes` by 2/4 — only `content_parts` is safely missing.
    If `content`, `attributes`, or `latency_ms` are absent, Streamlit's 4 ADK
    views cannot all be created; recommend a base-table dashboard (Looker
    Studio, Power BI, Web, MCP App, or BQCA) instead.
  - `event_coverage` should show non-zero counts (if the table does not exist,
    `schema.status` is `"warning"` with all columns missing and
    `event_coverage` contains `"error": "...Not found: Table..."`).
  - **BQCA surface note:** `doctor` checks 9 ADK-oriented expected event types;
    5 of them (`AGENT_STARTING`, `AGENT_COMPLETED`, `LLM_REQUEST`,
    `TOOL_STARTING`, `TOOL_COMPLETED`) do not appear in BQCA logs. Missing-event
    warnings for those 5 ADK-only types are **expected and non-blocking** on a
    healthy BQCA table — confirm `schema.status` is `"ok"` (or `"warning"` with
    only `missing: ["content_parts"]`) and presence of BQCA event types
    (`USER_MESSAGE_RECEIVED`, `AGENT_RESPONSE`, `LLM_RESPONSE`,
    `INVOCATION_COMPLETED`).
- **Seeding sample data (ADK surface only):** If the ADK table is missing or
  empty and the user wants sample data, run `--dry-run` first (read-only; do
  **not** use `seed-events` for BQCA tables):
  ```bash
  .venv/bin/bqaa seed-events \
    --project-id "<PROJECT_ID>" \
    --dataset-id "<DATASET_ID>" \
    --events-table "<TABLE_ID>" \
    --scenario retail-returns \
    --sessions 20 \
    --dry-run
  ```
  Review the preview counts with the user and obtain **explicit user approval**
  before running the write command below (re-runs append sessions without
  deduplicating):
  ```bash
  # Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
  .venv/bin/bqaa seed-events \
    --project-id "<PROJECT_ID>" \
    --dataset-id "<DATASET_ID>" \
    --events-table "<TABLE_ID>" \
    --scenario retail-returns \
    --sessions 20
  ```
  *(Note: on a brand-new table, the first `insert_rows_json` right after
  `create_table` can occasionally exit `2` with a transient `404` while BigQuery
  propagates metadata; retrying once is safe because `create_table` uses
  `exists_ok=True` and zero rows were inserted.)*

---

## Step 2: Check Existing Views, Preview & Create Typed Views (ADK Surface Only)

> **Skip Step 2** if using the **BQCA** surface (`BQAA_PROFILE=bqca`).

### 2a. Check Whether the 4 Required Views Already Exist & Point at `<TABLE_ID>` (Metadata-Only, \$0)
Before proposing `CREATE OR REPLACE VIEW`, check that all 4 Streamlit ADK views
exist under `<VIEW_PREFIX>` **and** that each view's `view_query` actually reads
`<PROJECT_ID>.<DATASET_ID>.<TABLE_ID>` (`get_table` is metadata-only and free):
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/python -c '
import re
from google.cloud import bigquery
from google.api_core.exceptions import NotFound
c = bigquery.Client(project="<PROJECT_ID>")
expected_src = "<PROJECT_ID>.<DATASET_ID>.<TABLE_ID>"
adk_views = ["llm_responses", "tool_starts", "tool_completions", "tool_errors"]
missing, mismatched = [], []
for v in adk_views:
  ref = f"<PROJECT_ID>.<DATASET_ID>.<VIEW_PREFIX>{v}"
  try:
    tbl = c.get_table(ref)
    m = re.search(r"FROM\s+`?([^`\s;]+)`?", tbl.view_query or "", re.IGNORECASE)
    src = m.group(1) if m else "<unknown>"
    if src != expected_src:
      mismatched.append((ref, src))
  except NotFound:
    missing.append(ref)
if not missing and not mismatched:
  print("EXISTING_VIEWS_OK")
else:
  print("VIEW_CHECK_DIFF", {"missing": missing, "mismatched": mismatched})
'
```
- **If `EXISTING_VIEWS_OK`:** Tell the user all 4 `<VIEW_PREFIX>*` views
  already exist and read `<TABLE_ID>`, and ask whether to **skip straight to
  Step 3** (preserving existing views) or run `--dry-run` → `views create-all`
  to refresh/replace them.
- **If `mismatched` is non-empty:** Existing views under `<VIEW_PREFIX>` point
  to a different source table (for example, `agent_events` instead of
  `<TABLE_ID>`). Do **not** reuse them blindly — ask the user whether to
  replace them via `--dry-run` → `views create-all` or choose a fresh
  `<VIEW_PREFIX>`.
- **If any view is missing (or the user asks to refresh):** Run the read-only
  `--dry-run` preview directly (no approval needed to preview; zero BigQuery
  calls):
  ```bash
  .venv/bin/bq-agent-sdk views create-all \
    --project-id "<PROJECT_ID>" \
    --dataset-id "<DATASET_ID>" \
    --table-id "<TABLE_ID>" \
    --prefix "<VIEW_PREFIX>" \
    --dry-run \
    --format table
  ```
  *(Pass repeatable `--denied-column "<COL>"` if hiding restricted columns.)*

  Inspect the output table (`key`, `name`, `target`, `action`, `denied_columns`,
  `error`) and verify:
  1. No unexpected `error` rows exist.
  2. Every one of the 4 required Streamlit ADK views
     (`<VIEW_PREFIX>llm_responses`, `<VIEW_PREFIX>tool_starts`,
     `<VIEW_PREFIX>tool_completions`, `<VIEW_PREFIX>tool_errors`) appears with
     `action == "CREATE OR REPLACE VIEW"`. If any of the 4 is `skip` or
     `error` (for instance because `--denied-column` excluded `content`,
     `latency_ms`, or `attributes`), **STOP** and recommend a base-table
     dashboard (Looker Studio, Power BI, Web, MCP App, or BQCA) instead of
     applying an incomplete set.

  Note that `--dry-run` performs zero BigQuery calls and applying runs
  `CREATE OR REPLACE VIEW` (replacing any existing views with the same names in
  `<DATASET_ID>`).

### 2b. Obtain Explicit User Approval, Then Apply
Pause and show the dry-run plan to the user for explicit approval before running
(capturing `stderr` cleanly):
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/bq-agent-sdk views create-all \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  --prefix "<VIEW_PREFIX>" \
  --format json 2>/tmp/bqaa-views-create.stderr
```
*(Include the same `--denied-column` flags if used in Step 2a.)*

- **Important:** `views create-all` catches per-view errors, logs tracebacks to
  `stderr`, omits failed views from stdout JSON (returning `{}` if every view
  fails), and still exits `0`. Compare the returned JSON keys against the
  `--dry-run` plan (`action == "CREATE OR REPLACE VIEW"`) and inspect
  `/tmp/bqaa-views-create.stderr` if any planned key is missing.

---

## Step 3: Configure `.env` & Launch Streamlit

### 3a. Write `dashboards/streamlit/.env`
If `dashboards/streamlit/.env` already exists, do **not** overwrite it silently
and do **not** print its existing values into chat — list only the key names
that would be added or changed (redacting values) and obtain **explicit user
approval** before updating it.

When creating or updating `dashboards/streamlit/.env`, use this exact layout
(gitignored — never commit `.env`, and never echo SA key contents into chat):
```dotenv
# Leave commented out when using ADC; uncomment and set an external path for a SA/WIF key
# GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa-key.json

BQ_PROJECT_ID=<PROJECT_ID>
BQ_DATASET_ID=<DATASET_ID>
BQ_TABLE_ID=<TABLE_ID>
BQ_VIEW_PREFIX=<VIEW_PREFIX>  # ADK surface only; omit or leave adk_ for BQCA
STREAMLIT_LAZY_TABS=true
```
- For the **BQCA** surface, also add `BQAA_PROFILE=bqca` (and optional `BQCA_TABLE_ID=<BQCA_TABLE_ID>` if keeping a separate table from `BQ_TABLE_ID`).
- **ADC trap:** If copying from `.env.sample` instead of writing directly,
  remember `.env.sample` ships with an active
  `GOOGLE_APPLICATION_CREDENTIALS=dashboards/streamlit/sa-key.json` line —
  comment it out or remove it when using ADC.

### 3b. Launch on Loopback (`127.0.0.1:8501`) in the Background
First verify TCP port `8501` is free (if any listener accepts a TCP connection,
ask before stopping the existing process or pick another port so Step 4 does not
probe the wrong server):
```bash
.venv/bin/python -c '
import socket, sys
with socket.socket() as s:
  in_use = s.connect_ex(("127.0.0.1", 8501)) == 0
print("PORT_8501_IN_USE — ask before stopping existing listener or pick another port" if in_use else "PORT_8501_FREE")
sys.exit(1 if in_use else 0)
'
```
Then launch Streamlit from `dashboards/streamlit/` (so `.streamlit/config.toml`
applies loopback `127.0.0.1`, headless mode, and disabled telemetry) pinning
`--server.port 8501`:
- **Preferred (agent hosts with a daemon runner):** Use your host's built-in
  background/daemon task runner (regular non-background shell commands often
  reap `nohup ... &` child process groups on exit):
  ```bash
  cd dashboards/streamlit && ../../.venv/bin/streamlit run app.py --server.port 8501
  ```
- **Fallback (persistent interactive shell only):**
  ```bash
  (cd dashboards/streamlit && nohup ../../.venv/bin/streamlit run app.py --server.port 8501 >/tmp/bqaa-streamlit.log 2>&1 & echo $! > /tmp/bqaa-streamlit.pid)
  ```
- **If your host has neither a daemon runner nor a persistent shell:** Hand the
  launch command (`cd dashboards/streamlit && ../../.venv/bin/streamlit run app.py --server.port 8501`)
  to the user to run in their terminal before continuing to Step 4.
*(If launching from the repo root instead, pass `--server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false`.)*

---

## Step 4: End-to-End Verification (Proof of Work)

Do **not** stop at "command exited 0" or `/_stcore/health` alone (`/_stcore/health`
does not execute `app.py` or load `.env`). Complete all three checks:

### 4a. Table Health (`doctor`)
Confirm `bq-agent-sdk doctor --format json` reports `schema.status == "ok"`
(or `"warning"` with only `missing: ["content_parts"]` on either a seeded ADK
table or a BQCA 15-column table) with expected `event_coverage` (on BQCA,
missing-event warnings for the 5 ADK-only types are expected/non-blocking).

### 4b. Streamlit `.env` Auth & 0-Byte Queryability Check
Matches the default `.env` + shell precedence (`app.py` also honors
`?profile=` URL overrides, `BQAA_DASHBOARD_SKIP_DOTENV`, and a second
`load_dotenv()`). Resolves relative `GOOGLE_APPLICATION_CREDENTIALS` paths the
same way as `app.py`, then dry-runs every BigQuery view/table Streamlit
queries with a bounded `timestamp` predicate (0 bytes billed; supports tables
with `require_partition_filter=True` and non-`US` dataset locations):
```bash
.venv/bin/python -c '
import os
from pathlib import Path
from dotenv import load_dotenv
from google.cloud import bigquery

dash_dir = Path("dashboards/streamlit").resolve()
load_dotenv(dash_dir / ".env")
sa = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
if sa and not os.path.isabs(sa):
  for base in (dash_dir, dash_dir.parent.parent):
    if (base / sa).exists():
      os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(base / sa)
      break

proj = os.environ["BQ_PROJECT_ID"]
ds = os.environ["BQ_DATASET_ID"]
profile = (os.environ.get("BQAA_PROFILE") or "adk").lower()
if profile == "bqca":
  tbl = os.environ.get("BQCA_TABLE_ID") or os.environ.get("BQ_TABLE_ID") or "bqca_prompt_response_logs"
  targets = [f"{proj}.{ds}.{tbl}"]
else:
  tbl = os.environ.get("BQ_TABLE_ID") or "agent_events"
  prefix = os.environ.get("BQ_VIEW_PREFIX", "adk_")
  adk_views = ["llm_responses", "tool_starts", "tool_completions", "tool_errors"]
  targets = [f"{proj}.{ds}.{tbl}"] + [f"{proj}.{ds}.{prefix}{v}" for v in adk_views]

client = bigquery.Client(project=proj)
ds_loc = client.get_dataset(f"{proj}.{ds}").location
cfg = bigquery.QueryJobConfig(dry_run=True)
for t in targets:
  client.query(
      f"SELECT 1 FROM `{t}` WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY) LIMIT 1",
      job_config=cfg,
      location=ds_loc,
  )
  print("QUERYABLE_OK", t)
'
```

### 4c. Dashboard Server Health (Retry Loop + Process & Log Check)
```bash
healthy=0
for i in $(seq 1 15); do
  if curl -fsS http://127.0.0.1:8501/_stcore/health; then
    echo ""
    healthy=1
    break
  fi
  sleep 1
done
test "$healthy" -eq 1
```
Confirm the background task is still running (or `kill -0 "$(cat /tmp/bqaa-streamlit.pid)"`
if using the `nohup` fallback) and its output contains
`URL: http://127.0.0.1:8501` with no `Error`, `Traceback`, or `already in use`
lines (Streamlit prints `URL:` rather than `Local URL:` when `server.address`
is pinned to `127.0.0.1`). Share the local URL (`http://127.0.0.1:8501`, or
`http://127.0.0.1:8501/?profile=bqca` for BQCA) along with the exact stop
command (stop the host background task, run `kill "$(cat /tmp/bqaa-streamlit.pid)"`
for `nohup`, or press `Ctrl-C` if user-launched).
