# Streamlit Dashboard Walkthrough

End-to-end setup and verification for `dashboards/streamlit/` (requires a local
checkout of this repository). For deep dashboard architecture, panel semantics,
and troubleshooting, see [dashboards/streamlit/README.md](../../../dashboards/streamlit/README.md)
(if this skill is loaded through a symlink and your host resolves that link
textually, open `<REPO_ROOT>/dashboards/streamlit/README.md` instead — see Step 0).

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

First resolve `<REPO_ROOT>`, the absolute path of the checkout that contains
this skill. If the current directory is not that checkout (for example, the
skill was loaded via a `~/.claude/skills/` symlink), resolve it from the real
path of the loaded skill directory `<SKILL_DIR>` (the folder containing
`SKILL.md`, e.g. `$HOME/.claude/skills/bqaa-dashboard-setup`):
```bash
cd "$(dirname "$(readlink -f "<SKILL_DIR>/SKILL.md")")/../.." && test -f dashboards/streamlit/app.py && pwd
```
Substitute the printed absolute path literally for `<REPO_ROOT>` (shell
variables do not persist across agent commands). **Every command in Steps 1–4
uses repo-relative paths (`.venv/`, `dashboards/`) and must run from
`<REPO_ROOT>`** — prefix each with `cd "<REPO_ROOT>" &&` when your host starts
commands in another directory.

Then confirm with the user:
1. `PROJECT_ID` (GCP project ID)
2. `DATASET_ID` (BigQuery dataset ID)
3. `TABLE_ID` (confirm actual table name; typically `agent_events` for ADK, and either `agent_events` or `bqca_prompt_response_logs` for BQCA)
4. `LOCATION` (optional; set if dataset is outside `US`, e.g. `EU` or `us-central1`)
5. Surface: `adk` (default) or `bqca`
6. `VIEW_PREFIX` (ADK surface only; default `adk_`)
7. Auth mode: **ADC** (default for local dev; works with `gcloud` ADC or GCE/Cloud Run metadata) or **Service Account / WIF JSON key** (`GOOGLE_APPLICATION_CREDENTIALS`)

---

## Step 1: Preflight Checks (Read-Only)

Run these read-only checks from `<REPO_ROOT>` before mutating anything:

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
`--dry-run` (which requires SDK `>= 0.8.0`; absent in `0.7.0` and earlier). Ask
the user to update the checkout to a revision containing both SDK `>= 0.8.0`
and `skills/bqaa-dashboard-setup/SKILL.md` (for example, current `main`, since
the skill landed after the `v0.8.0` tag) and reinstall with
`.venv/bin/pip install -e '.[streamlit]'`; never run `views create-all`
unpreviewed.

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
nor `views create-all` creates datasets. Confirm the target region, then hand
dataset creation to the user (human boundary), or preview
`bq --location=<LOCATION> mk --dataset <PROJECT_ID>:<DATASET_ID>` when an
explicit region is specified (or omit `--location` to use the user's configured
`bq` default region after confirming it) and obtain **explicit user approval**
before running it.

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
  - For **Streamlit ADK**, all 4 default views read `content` and `attributes`
    (via the optional OTel columns; 2/4 — `llm_responses` and
    `tool_completions` — also read `attributes` for event-specific fields, so
    `--denied-column attributes` drops OTel columns from
    `tool_starts`/`tool_errors` but still skips those 2 views) and 3/4 read
    `latency_ms` — only `content_parts` is safely missing. If `content`,
    `attributes`, or `latency_ms` are absent, Streamlit's 4 ADK views cannot
    all be created (and missing `attributes` without `--denied-column` fails
    all 4). Grafana, Looker Studio, Power BI, MCP App, and BQCA also reference
    those payload columns directly in SQL. The Web dashboard uses `SELECT *`
    and degrades gracefully to reduced/zeroed payload metrics **only when
    those payload columns are physically absent from the table schema** (if
    they remain in the schema behind BigQuery column-level policy tags /
    access control, `SELECT *` fails with `Access Denied`). Recommend
    restoring physically absent columns (or using the Web dashboard if reduced
    metrics suffice), or — when restricted by column-level access control —
    granting read access or querying only the permitted columns of
    `agent_events` with custom SQL instead.
  - `event_coverage` should show non-zero counts (if the table does not exist,
    `schema.status` is `"warning"` with all columns missing and
    `event_coverage` contains `"error": "...Not found: Table..."`).
  - **Partition-filtered tables:** `doctor` has no time-window flag and queries
    `event_coverage` unbounded (`WHERE TRUE`), so on a `timestamp`-partitioned
    table (`PARTITION BY DATE(timestamp)`) with
    `require_partition_filter=True`, `schema.status` succeeds while
    `event_coverage` contains a `400` `"error"` like `Cannot query over table
    ... without a filter over column(s) 'timestamp'`. This is **expected and
    non-blocking** for `timestamp`-partitioned tables when `schema.status` is
    `"ok"` (or only `content_parts` is missing) — confirm queryability with
    Step 4b's bounded-`timestamp` dry-run (0 bytes), and use the optional
    bounded `GROUP BY event_type` query in Step 4a if the user wants actual
    event-type counts. *(Ingestion-time-partitioned tables with
    `require_partition_filter=True` instead require filtering `_PARTITIONTIME`
    / `_PARTITIONDATE`; because Step 4b and Streamlit filter on `timestamp`,
    use a `timestamp`-partitioned table/copy, relax `require_partition_filter`,
    or query with custom SQL filtering `_PARTITIONTIME` / `_PARTITIONDATE`.)*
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
from google.api_core.exceptions import GoogleAPIError, NotFound
c = bigquery.Client(project="<PROJECT_ID>")
expected_src = "<PROJECT_ID>.<DATASET_ID>.<TABLE_ID>"
adk_views = ["llm_responses", "tool_starts", "tool_completions", "tool_errors"]
missing, mismatched, unverified, not_views, errors = [], [], [], [], []
for v in adk_views:
  ref = f"<PROJECT_ID>.<DATASET_ID>.<VIEW_PREFIX>{v}"
  try:
    tbl = c.get_table(ref)
  except NotFound:
    missing.append(ref)
    continue
  except GoogleAPIError as e:
    errors.append((ref, type(e).__name__, str(getattr(e, "message", e))))
    continue
  if tbl.table_type != "VIEW":
    not_views.append((ref, tbl.table_type))
    continue
  bq_id = r"`(?:\\.|[^`\\])+`"
  sql = re.sub(
      r"/\*.*?\*/|--[^\r\n]*|#[^\r\n]*|\x08|"
      r"\x27\x27\x27(?:(?:\x27|\x27\x27)?(?:\\.|[^\x27\\]))*\x27\x27\x27|"
      r"\"\"\"(?:(?:\"|\"\")?(?:\\.|[^\"\\]))*\"\"\"|"
      r"\x27(?:\\.|[^\x27\\])*\x27|\"(?:\\.|[^\"\\])*\"|("
      + bq_id
      + r")",
      lambda m: m.group(1) or " ",
      tbl.view_query or "",
      flags=re.S,
  )
  sql = re.sub(
      rf"({bq_id})|\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b",
      lambda m: m.group(1) or "IS_DISTINCT_FROM",
      sql,
      flags=re.IGNORECASE,
  )
  sql = re.sub(
      rf"({bq_id})|\bEXTRACT\s*\(\s*[A-Za-z_][A-Za-z0-9_]*"
      r"(?:\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\s*\))?\s+FROM\b",
      lambda m: m.group(1) or "FN(",
      sql,
      flags=re.IGNORECASE,
  )
  ctes = {
      m.group(1).lower()
      for m in re.finditer(
          r"(?:\bWITH(?:\s+RECURSIVE)?|,)\s*`?([A-Za-z0-9_-]+)`?\s+AS\s*\(",
          sql,
          re.IGNORECASE,
      )
  }
  tbl_pat = (
      rf"((?:{bq_id}|[A-Za-z0-9_-]+)"
      rf"(?:\s*\.\s*(?:{bq_id}|[A-Za-z0-9_-]+)){{0,2}})"
      rf"(?![A-Za-z0-9_-]|\s*\()"
  )
  source_sql = re.sub(
      rf"\b(?:FROM|JOIN)\s+{tbl_pat}|{bq_id}",
      lambda m: m.group(0) if m.group(1) else " " * len(m.group(0)),
      sql,
      flags=re.IGNORECASE,
  )
  srcs = set()
  source_targets = list(
      re.finditer(rf"\b(?:FROM|JOIN)\s+{tbl_pat}", source_sql, re.IGNORECASE)
  )
  for m in source_targets:
    s = ".".join(
        p[1:-1] if p.startswith("`") else p
        for p in re.findall(rf"{bq_id}|[A-Za-z0-9_-]+", m.group(1))
    )
    if s.lower() not in ctes:
      srcs.add(f"<PROJECT_ID>.{s}" if s.count(".") == 1 else s)
  keyword_sql = re.sub(bq_id, lambda m: " " * len(m.group(0)), sql)
  unreadable_target = len(source_targets) != len(
      re.findall(r"\b(?:FROM|JOIN)\b", keyword_sql, re.IGNORECASE)
  )
  complex_lineage = len(source_targets) != 1 or bool(ctes)
  complex_query = (
      len(re.findall(r"\bSELECT\b", keyword_sql, re.IGNORECASE)) != 1
      or bool(
          re.search(
              r"\b(?:UNION|INTERSECT)\b|"
              r"\bEXCEPT\s+(?:ALL|DISTINCT)\b|\|>|\{\s*GRAPH\b",
              keyword_sql,
              re.IGNORECASE,
          )
      )
      or bool(source_targets)
      and keyword_sql[: source_targets[0].start()].count("(")
      != keyword_sql[: source_targets[0].start()].count(")")
  )
  generated_shape = bool(source_targets) and bool(
      re.match(
          rf"\s*(?:(?:AS\s+)?(?:{bq_id}|(?!AS\b)[A-Za-z_][A-Za-z0-9_]*)\s*)?"
          r"(?:(?:WHERE|GROUP|QUALIFY|ORDER|LIMIT|WINDOW)\b|$)",
          sql[source_targets[0].end() :],
          re.IGNORECASE,
      )
  )
  if unreadable_target or complex_lineage or complex_query or not generated_shape:
    unverified.append(ref)
  elif srcs != {expected_src}:
    mismatched.append((ref, sorted(srcs)))
diff = {"missing": missing, "mismatched": mismatched, "unverified": unverified, "not_views": not_views, "errors": errors}
if any(diff.values()):
  print("VIEW_CHECK_DIFF", diff)
else:
  print("EXISTING_VIEWS_OK")
'
```
- **If `EXISTING_VIEWS_OK`:** Tell the user all 4 `<VIEW_PREFIX>*` views
  already exist and read `<TABLE_ID>`, and ask whether to **skip straight to
  Step 3** (preserving existing views) or run `--dry-run` → `views create-all`
  to refresh/replace them.
- **If `errors` is non-empty** (e.g. `Forbidden`): do not guess — map the
  error through the SKILL.md remediation map (usually missing dataset metadata
  or `roles/bigquery.dataViewer` access on `<DATASET_ID>`), resolve it, and
  re-run this check before proposing any write.
- **If `not_views` is non-empty:** A plain table or materialized view already
  occupies a `<VIEW_PREFIX>*` name. `CREATE OR REPLACE VIEW` cannot replace it
  (`views create-all` would log the failure to `stderr` and still exit `0`), so
  do **not** propose replacing it — recommend a fresh `<VIEW_PREFIX>` (e.g.
  `adk_v2_`), re-run this check with it, and carry it into `--prefix` and
  `BQ_VIEW_PREFIX`.
- **If `mismatched` is non-empty:** Existing views under `<VIEW_PREFIX>` point
  to a different source table (for example, `agent_events` instead of
  `<TABLE_ID>`). Do **not** reuse them blindly — ask the user whether to
  replace them via `--dry-run` → `views create-all` or choose a fresh
  `<VIEW_PREFIX>`.
- **If `unverified` is non-empty:** One or more views' `view_query` is not the
  generated single-source shape (for example, it uses a subquery, CTE, table
  function, `UNNEST`, join, or comma-separated source).
  Inspect the view definition with the user before deciding whether to reuse
  or replace it.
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
     `latency_ms`, or `attributes` — note `--denied-column attributes` drops
     optional OTel columns from `tool_starts`/`tool_errors` but still skips
     `llm_responses` and `tool_completions`, while missing `attributes` without
     `--denied-column` fails all 4 views), **STOP** instead of applying an
     incomplete set — Grafana, Looker Studio, Power BI, MCP App, and BQCA also
     reference those payload columns directly in SQL. The Web dashboard uses
     `SELECT *`, so it degrades gracefully to reduced/zeroed payload metrics
     **only when those payload columns are physically absent from the table
     schema** (if they remain in the schema behind BigQuery column-level
     policy tags / access control, `SELECT *` fails with `Access Denied`).
     Recommend restoring physically absent columns (or using the Web dashboard
     if reduced metrics suffice), or — when restricted by column-level access
     control — granting access or querying only the permitted columns of
     `agent_events` with custom SQL.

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

### 3b. Launch on Loopback (`127.0.0.1:<PORT>`) in the Background
Pick `<PORT>` (default `8501`) and use the **same** value in the launch
command, Step 4c, and the handoff/stop instructions. First verify TCP port
`<PORT>` is free (if any listener accepts a TCP connection, ask before stopping
the existing process or pick another `<PORT>` and re-check, so Step 4 does not
probe the wrong server):
```bash
.venv/bin/python -c '
import errno, socket, sys
port = int("<PORT>")
with socket.socket() as s:
  s.settimeout(1.0)
  err = s.connect_ex(("127.0.0.1", port))
if err == 0:
  print(f"PORT_{port}_IN_USE — ask before stopping existing listener or pick another port")
  sys.exit(1)
if err == errno.ECONNREFUSED:
  print(f"PORT_{port}_FREE")
  sys.exit(0)
print(f"PORT_{port}_PROBE_ERROR ({errno.errorcode.get(err, err)}) — cannot confirm port is free")
sys.exit(1)
'
```
Then launch Streamlit from `dashboards/streamlit/` (so `.streamlit/config.toml`
applies loopback `127.0.0.1`, headless mode, and disabled telemetry) pinning
`--server.port "<PORT>"`:
- **Preferred (agent hosts with a daemon runner):** Use your host's built-in
  background/daemon task runner (regular non-background shell commands often
  reap `nohup ... &` child process groups on exit):
  ```bash
  cd dashboards/streamlit && ../../.venv/bin/streamlit run app.py --server.port "<PORT>"
  ```
- **Fallback (persistent interactive shell only):**
  ```bash
  (cd dashboards/streamlit && nohup ../../.venv/bin/streamlit run app.py --server.port "<PORT>" >/tmp/bqaa-streamlit.log 2>&1 & echo $! > /tmp/bqaa-streamlit.pid)
  ```
- **If your host has neither a daemon runner nor a persistent shell:** Hand the
  launch command (`cd "<REPO_ROOT>/dashboards/streamlit" && ../../.venv/bin/streamlit run app.py --server.port "<PORT>"`)
  to the user to run in their terminal before continuing to Step 4.
*(If launching from the repo root instead, pass `--server.address 127.0.0.1 --server.port "<PORT>" --server.headless true --browser.gatherUsageStats false`.)*

---

## Step 4: End-to-End Verification (Proof of Work)

Do **not** stop at "command exited 0" or `/_stcore/health` alone (`/_stcore/health`
does not execute `app.py` or load `.env`). Complete all three checks:

### 4a. Table Health (`doctor`)
Re-run `doctor` exactly as in Step 1c (add `--location "<LOCATION>"` if the
dataset is outside `US`):
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/bq-agent-sdk doctor \
  --project-id "<PROJECT_ID>" \
  --dataset-id "<DATASET_ID>" \
  --table-id "<TABLE_ID>" \
  --format json
```
Confirm it reports `schema.status == "ok"` (or `"warning"` with only
`missing: ["content_parts"]` on either a seeded ADK table or a BQCA 15-column
table) with expected `event_coverage` (on BQCA, missing-event warnings for the
5 ADK-only types are expected/non-blocking). On a `timestamp`-partitioned table
(`PARTITION BY DATE(timestamp)`) with `require_partition_filter=True`, an
`event_coverage` `400` error about a missing `timestamp` filter is **expected
and non-blocking** when `schema.status` is OK (`doctor` queries coverage with
`WHERE TRUE`); Step 4b's bounded dry-run confirms queryability.
*(Ingestion-time-partitioned tables with `require_partition_filter=True`
instead require filtering `_PARTITIONTIME` / `_PARTITIONDATE`; because Step 4b
and Streamlit filter on `timestamp`, use a `timestamp`-partitioned table/copy,
relax `require_partition_filter`, or query with custom SQL.)* If the user
wants actual event-type counts on such a `timestamp`-partitioned table, preview
this bounded query (prints estimated bytes while `dry = True`) and set
`dry = False` only after **explicit user approval** (it is billed):
```bash
# Prefix with GOOGLE_APPLICATION_CREDENTIALS="<KEY_PATH>" if using a SA/WIF key
.venv/bin/python -c '
from google.cloud import bigquery
dry = True  # set to False only after explicit user approval (billed query)
c = bigquery.Client(project="<PROJECT_ID>")
ds = c.get_dataset("<PROJECT_ID>.<DATASET_ID>")
sql = (
    "SELECT event_type, COUNT(*) AS n FROM `<PROJECT_ID>.<DATASET_ID>.<TABLE_ID>`"
    " WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)"
    " GROUP BY event_type ORDER BY n DESC"
)
cfg = bigquery.QueryJobConfig(dry_run=dry)
job = c.query(sql, job_config=cfg, location=ds.location)
if dry:
  print("ESTIMATED_BYTES", job.total_bytes_processed)
else:
  for row in job.result():
    print(row.event_type, row.n)
'
```

### 4b. Streamlit `.env` Auth & 0-Byte Queryability Check
Matches the default `.env` + shell precedence (`app.py` also honors
`?profile=` URL overrides, `BQAA_DASHBOARD_SKIP_DOTENV`, and a second
`load_dotenv()`). Resolves relative `GOOGLE_APPLICATION_CREDENTIALS` paths the
same way as `app.py`, then dry-runs every BigQuery view/table Streamlit
queries with a bounded `timestamp` predicate (0 bytes billed; supports
`timestamp`-partitioned tables with `require_partition_filter=True` and
non-`US` dataset locations — ingestion-time-partitioned tables instead require
filtering `_PARTITIONTIME` / `_PARTITIONDATE`, which Step 4b and Streamlit do
not emit, so use a `timestamp`-partitioned table/copy, relax the filter
requirement, or query with custom SQL). If the
user will open `?profile=bqca` while `.env` defaults to the ADK surface, prefix
this command with `BQAA_PROFILE=bqca` so it checks the BQCA table
(`load_dotenv` does not override variables already set in the shell):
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
profile = (os.environ.get("BQAA_PROFILE") or "adk").strip().lower()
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
Use the same `<PORT>` chosen in Step 3b:
```bash
healthy=0
for i in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:<PORT>/_stcore/health"; then
    echo ""
    healthy=1
    break
  fi
  sleep 1
done
test "$healthy" -eq 1
```
Confirm the background task is still running (or `kill -0 "$(cat /tmp/bqaa-streamlit.pid)"`
if using the `nohup` fallback) and its output (or `tail -n 50 /tmp/bqaa-streamlit.log`
for `nohup`) contains
`URL: http://127.0.0.1:<PORT>` with no `Error`, `Traceback`, or `already in use`
lines (Streamlit prints `URL:` rather than `Local URL:` when `server.address`
is pinned to `127.0.0.1`). Share the local URL (`http://127.0.0.1:<PORT>`, or
`http://127.0.0.1:<PORT>/?profile=bqca` for BQCA) along with the exact stop
command (stop the host background task, run `kill "$(cat /tmp/bqaa-streamlit.pid)"`
for `nohup`, or press `Ctrl-C` if user-launched).
