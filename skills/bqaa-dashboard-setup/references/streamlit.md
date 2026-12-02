# Streamlit Dashboard Walkthrough

End-to-end setup and verification for `dashboards/streamlit/` (requires a local
checkout of this repository). For deep dashboard architecture, panel semantics,
and troubleshooting, see [dashboards/streamlit/README.md](../../../dashboards/streamlit/README.md).

Streamlit exposes two surfaces — confirm which one the user wants before running
`views create-all`:
- **ADK Agents (default):** Queries 4 typed analytical views
  (`{prefix}llm_responses`, `{prefix}tool_starts`, `{prefix}tool_completions`,
  `{prefix}tool_errors`) plus the base `agent_events` table. **Requires Step 2 (`views create-all`).**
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
7. Auth mode: **ADC** (recommended for local use) or **Service Account JSON key**

---

## Step 1: Preflight Checks (Read-Only)

Run these read-only checks from the repository root before mutating anything:

### 1a. Verify Python, Virtualenv, Dependencies, & `--dry-run` Hard Gate
Check Python ≥ 3.10 and whether `.venv` already exists:
```bash
python3 --version
test -x .venv/bin/python && echo "VENV_PRESENT" || echo "NO_VENV"
```
If `.venv` is missing or dependencies are not installed, ask for **explicit user
approval** before creating `.venv` and installing from the repo checkout (avoids
PEP 668 `externally-managed-environment` errors on Debian 12+ / Ubuntu 24.04):
```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[streamlit]'
```
Then verify imports and enforce the `--dry-run` **hard gate**:
```bash
.venv/bin/python -c "import streamlit, plotly, pandas, dotenv, db_dtypes; print('STREAMLIT_DEPS_OK')"
.venv/bin/bq-agent-sdk views create-all --help | grep -q -- --dry-run && echo "DRY_RUN_OK"
```
**If `DRY_RUN_OK` does not print, STOP** — the installed SDK predates
`--dry-run` (unreleased after `0.7.0`). Ask the user to update the checkout to
`main` and reinstall with `.venv/bin/pip install -e '.[streamlit]'`; never run
`views create-all` unpreviewed.

### 1b. Check Credentials, IAM, & Dataset Existence (Separately from `doctor`)
`bq-agent-sdk doctor` does **not** check general ADC/IAM setup on its own.
Verify credentials and dataset reachability first:
- **ADC:**
  ```bash
  gcloud auth application-default print-access-token >/dev/null && echo "ADC_OK"
  ```
- **Service Account JSON key:** Verify the file exists without printing its
  contents (pass `GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>"` inline on each
  CLI command below):
  ```bash
  test -f "<KEY_PATH>" && echo "SA_KEY_OK"
  ```
- **Read-only BigQuery dataset & job probe:** Confirm `roles/bigquery.jobUser`
  on `<PROJECT_ID>`, `roles/bigquery.dataViewer` on `<DATASET_ID>` (plus
  `roles/bigquery.dataEditor` on `<DATASET_ID>` if Step 2 will create views),
  and that `<DATASET_ID>` exists:
  ```bash
  # Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA key
  .venv/bin/python -c '
  from google.cloud import bigquery
  c = bigquery.Client(project="<PROJECT_ID>")
  ds = c.get_dataset("<PROJECT_ID>.<DATASET_ID>")
  c.query("SELECT 1", job_config=bigquery.QueryJobConfig(dry_run=True))
  print("BQ_PREFLIGHT_OK", ds.location)
  '
  ```
  If this raises `404 Not found: Dataset`, note that neither `bqaa seed-events`
  nor `views create-all` creates datasets. Hand dataset creation to the user
  (human boundary), or preview `bq --location=<LOCATION> mk --dataset <PROJECT_ID>:<DATASET_ID>`
  and obtain **explicit user approval** before running it.

### 1c. Run `bq-agent-sdk doctor` (Read-Only)
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA key
.venv/bin/bq-agent-sdk doctor \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  [--location "<LOCATION>"] \
  --format json
```
- **Important:** `bq-agent-sdk doctor` exits `0` even when checks report
  warnings or errors. Inspect the JSON output explicitly:
  - `schema.status` should be `"ok"` (or `"warning"` with only
    `missing: ["content_parts"]` on a `bqaa seed-events` table — no view or
    Streamlit query reads `content_parts`). If other `--denied-column`-eligible
    columns (`content`, `attributes`, `latency_ms`) are missing, note them for
    `--denied-column` in Step 2 rather than treating them as a dead end.
  - `event_coverage` should show non-zero counts (if the table does not exist,
    `schema.status` is `"warning"` with all columns missing and
    `event_coverage` contains `"error": "...Not found: Table..."`).
  - **BQCA surface note:** `doctor` checks 9 ADK-oriented expected event types;
    5 of them (`AGENT_STARTING`, `AGENT_COMPLETED`, `LLM_REQUEST`,
    `TOOL_STARTING`, `TOOL_COMPLETED`) do not appear in BQCA logs. Missing-event
    warnings for those 5 ADK-only types are **expected and non-blocking** on a
    healthy BQCA table — confirm `schema.status == "ok"` and presence of BQCA
    event types (`USER_MESSAGE_RECEIVED`, `AGENT_RESPONSE`, `LLM_RESPONSE`,
    `INVOCATION_COMPLETED`).
- **Seeding sample data (ADK surface only):** If the ADK table is missing or
  empty and the user wants sample data, run `--dry-run` first and obtain
  **explicit user approval** before seeding (do **not** use `seed-events` for
  BQCA tables; note to the user that re-runs append sessions without
  deduplicating):
  ```bash
  # 1. Read-only preview:
  .venv/bin/bqaa seed-events \
    --project-id "<PROJECT_ID>" \
    --dataset-id "<DATASET_ID>" \
    --events-table "<TABLE_ID>" \
    --scenario retail-returns \
    --sessions 20 \
    --dry-run

  # 2. After explicit user approval:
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

## Step 2: Preview & Create Typed Views (ADK Surface Only)

> **Skip Step 2** if using the **BQCA** surface (`BQAA_PROFILE=bqca`).

### 2a. Dry-Run Preview (Read-Only, Zero BigQuery Calls)
```bash
.venv/bin/bq-agent-sdk views create-all \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  --prefix "<VIEW_PREFIX>" \
  --dry-run \
  --format table
```
- Inspect the output table (`key`, `name`, `target`, `action`,
  `denied_columns`, `error`) and confirm no unexpected `error` rows exist.
- Note that `--dry-run` performs zero BigQuery calls (it does not verify auth,
  dataset, or table) and applying runs `CREATE OR REPLACE VIEW` (replacing any
  existing views with the same names in `<DATASET_ID>`).

### 2b. Obtain Explicit User Approval, Then Apply
Pause and ask the user to confirm before running (capturing `stderr` cleanly):
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA key
.venv/bin/bq-agent-sdk views create-all \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  --prefix "<VIEW_PREFIX>" \
  --format json 2>/tmp/bqaa-views-create.stderr
```
- **Important:** `views create-all` catches per-view errors, logs tracebacks to
  `stderr`, omits failed views from stdout JSON (returning `{}` if every view
  fails), and still exits `0`. Compare the returned JSON keys against the
  `--dry-run` plan (`action == "CREATE OR REPLACE VIEW"`) and inspect
  `/tmp/bqaa-views-create.stderr` if any planned key is missing.

---

## Step 3: Configure `.env` & Launch Streamlit

### 3a. Create `dashboards/streamlit/.env`
Copy the sample file (do not commit `.env` — it is gitignored):
```bash
cp dashboards/streamlit/.env.sample dashboards/streamlit/.env
```
Update `dashboards/streamlit/.env`:
- Set `BQ_PROJECT_ID=<PROJECT_ID>`
- Set `BQ_DATASET_ID=<DATASET_ID>`
- Set `BQ_TABLE_ID=<TABLE_ID>`
- Set `BQ_VIEW_PREFIX=<VIEW_PREFIX>` (ADK surface; default `adk_`)
- Keep `STREAMLIT_LAZY_TABS=true` (reduces BigQuery scan cost)
- If using the **BQCA** surface, add `BQAA_PROFILE=bqca` (and `BQCA_TABLE_ID`
  if different from `BQ_TABLE_ID`).
- **ADC trap:** `dashboards/streamlit/.env.sample` ships with an active
  `GOOGLE_APPLICATION_CREDENTIALS=dashboards/streamlit/sa-key.json` line.
  **Remove or comment out that line when using ADC** (an unset or empty value
  falls back to ADC; an invalid path breaks BigQuery auth).
- If using a service account JSON key, point `GOOGLE_APPLICATION_CREDENTIALS`
  to the key path outside the repo (never echo its contents into chat).

### 3b. Launch on Loopback (`127.0.0.1:8501`) in the Background
First verify port `8501` is free (if `curl -fsS http://127.0.0.1:8501/_stcore/health`
already succeeds, pick another port or stop the existing process first so Step 4
does not probe the wrong server). Then run from `dashboards/streamlit/` so
`.streamlit/config.toml` applies loopback binding (`127.0.0.1`), headless mode,
and disabled telemetry, pinning `--server.port 8501`:
```bash
if curl -fsS http://127.0.0.1:8501/_stcore/health >/dev/null 2>&1; then
  echo "PORT_8501_IN_USE — stop existing server or pick another port"
else
  (cd dashboards/streamlit && nohup ../../.venv/bin/streamlit run app.py --server.port 8501 >/tmp/bqaa-streamlit.log 2>&1 & echo $! > /tmp/bqaa-streamlit.pid)
fi
```
*(If launching from the repo root instead, pass `--server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false`.)*

---

## Step 4: End-to-End Verification (Proof of Work)

Do **not** stop at "command exited 0" or `/_stcore/health` alone (`/_stcore/health`
does not execute `app.py` or load `.env`). Complete all three checks:

1. **Table health (`doctor`):** `bq-agent-sdk doctor --format json` reports
   `schema.status == "ok"` (or `"warning"` with only `missing: ["content_parts"]`
   on a seeded ADK table) with expected `event_coverage` (on BQCA, missing-event
   warnings for the 5 ADK-only types are expected/non-blocking).
2. **Streamlit `.env` auth & 0-byte queryability check across all required views/tables (mirrors `app.py` env precedence):**
   Loads `dashboards/streamlit/.env` with `override=False` and the same
   relative `GOOGLE_APPLICATION_CREDENTIALS` path resolution as `app.py`, then
   dry-runs every BigQuery view/table Streamlit queries (0 bytes billed; proves
   existence, SQL validity, and permissions under the active credentials):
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
     prefix = os.environ.get("BQ_VIEW_PREFIX") or "adk_"
     adk_views = ["llm_responses", "tool_starts", "tool_completions", "tool_errors"]
     targets = [f"{proj}.{ds}.{tbl}"] + [f"{proj}.{ds}.{prefix}{v}" for v in adk_views]

   client = bigquery.Client(project=proj)
   cfg = bigquery.QueryJobConfig(dry_run=True)
   for t in targets:
     client.query(f"SELECT 1 FROM `{t}` LIMIT 1", job_config=cfg)
     print("QUERYABLE_OK", t)
   '
   ```
3. **Dashboard server healthy (PID alive + retry loop + log check):**
   ```bash
   for i in $(seq 1 15); do
     if curl -fsS http://127.0.0.1:8501/_stcore/health; then
       echo ""
       break
     fi
     sleep 1
   done
   kill -0 "$(cat /tmp/bqaa-streamlit.pid)" && echo "STREAMLIT_PID_ALIVE"
   grep -E "URL: http|Error|Traceback|already in use" /tmp/bqaa-streamlit.log | tail -n 10
   ```
   Expect `ok`, `STREAMLIT_PID_ALIVE`, and `URL: http://127.0.0.1:8501` with no
   tracebacks (Streamlit prints `URL:` rather than `Local URL:` when
   `server.address` is pinned to `127.0.0.1`). Share the local URL
   (`http://127.0.0.1:8501`, or `http://127.0.0.1:8501/?profile=bqca` for BQCA)
   along with the PID (`/tmp/bqaa-streamlit.pid`) and log path
   (`/tmp/bqaa-streamlit.log`) so the user can stop it cleanly later.
