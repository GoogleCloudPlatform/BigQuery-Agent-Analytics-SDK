---
name: bqaa-dashboard-setup
description: >-
  Guides BQAA dashboard setup with the bq-agent-sdk CLI: choosing among all 6
  shipped dashboards (Streamlit, Grafana, Looker Studio, Power BI, Web, MCP
  App), checking agent_events health with doctor, previewing and creating
  adk_* views with views create-all --dry-run, and completing the full
  Streamlit walkthrough. Use when a user wants to set up or troubleshoot a BQAA
  dashboard or run onboarding CLI checks (doctor, views create-all,
  list-traces, seed-events). Not for enterprise OTLP receiver rollouts
  (bqaa-otel CLI) or local Claude Code hook checks (/bqaa-setup).
---

# BQAA Dashboard Setup

Central entry point for choosing among the 6 BQAA observability dashboards,
running onboarding CLI checks (`bq-agent-sdk` / `bqaa`), and walking through
setup without crawling nested READMEs.

## Prerequisites & Hard Version Gate

- **SDK `>= 0.8.0` & repo checkout with this skill required:**
  - `views create-all --dry-run` requires SDK `>= 0.8.0` (shipped in `0.8.0`;
    absent in `0.7.0` and earlier).
  - `skills/bqaa-dashboard-setup/SKILL.md` landed **after** the `v0.8.0` tag,
    and the PyPI wheel does not bundle `dashboards/`. Check out a revision that
    includes `skills/bqaa-dashboard-setup/SKILL.md` (for example, current
    `main` or a release after `v0.8.0`) and install editable (`pip install -e .`,
    or `pip install -e '.[streamlit]'` for Streamlit).
- **Hard gate (run before any mutating command):**
  ```bash
  bq-agent-sdk views create-all --help | grep -q -- --dry-run
  ```
  `bq-agent-sdk` has no `--version` flag to distinguish `<= 0.7.0` from
  `>= 0.8.0` directly (and older editable checkouts may predate `0.8.0`). **If
  `--dry-run` is absent, STOP** and ask the user to update their checkout to a
  revision containing both SDK `>= 0.8.0` and `skills/bqaa-dashboard-setup/`
  (e.g. current `main`) and reinstall — never run `views create-all`
  unpreviewed.

## Local Agent Discovery (Install)

Top-level `skills/` is not auto-discovered by every agent host. **Symlink** (do
not copy) `skills/bqaa-dashboard-setup` from a local checkout into your host's
skills directory — copying the folder out of the repository breaks the relative
`../../dashboards/` links and the repo-relative `.venv/` / `dashboards/` paths:

```bash
# Run from the root of your local checkout. Example for Claude Code
# (or use ~/.agents/skills/ or ~/.gemini/antigravity-cli/skills/).
test -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md" && mkdir -p ~/.claude/skills && ln -sfn "$PWD/skills/bqaa-dashboard-setup" ~/.claude/skills/bqaa-dashboard-setup
```

If an older **copied** (non-symlink) `~/.claude/skills/bqaa-dashboard-setup`
directory exists, move or delete it first — otherwise `ln` creates a nested
link inside it instead of replacing it.

**Loaded via symlink, outside a checkout?** Resolve `<REPO_ROOT>` from the
skill's real path (`readlink -f`) and run every repo-relative command from
there — see [Step 0 of references/streamlit.md](references/streamlit.md#step-0-collect-target-parameters-read-only).
If your host resolves relative links textually against the symlink location,
resolve `../../dashboards/...` links against `<REPO_ROOT>/skills/bqaa-dashboard-setup/` instead.

---

## Core Rules & Safety Rails

1. **Skill orchestrates, CLI executes.**
   Run `bq-agent-sdk` (and each dashboard's own runner/scripts) for all checks
   and setup steps. Never author ad-hoc BigQuery `CREATE VIEW` DDL or bespoke
   deployment scripts in bash.
2. **Read-only by default.**
   Run discovery, credential/IAM checks, `bq-agent-sdk doctor`, and `--dry-run`
   previews first. Any command that creates or mutates BigQuery resources
   (`bq-agent-sdk views create-all`, `bqaa seed-events`, dataset creation) or
   grants IAM roles **must** show a plan/dry-run preview and obtain **explicit
   user approval** before executing.
3. **Never echo secrets into chat.**
   Never print service-account JSON key contents, private keys, or bearer tokens
   in terminal output or chat responses.
4. **Respect human-in-UI boundaries.**
   For steps requiring a cloud/SaaS console (Grafana Cloud JWT upload/import,
   Looker Studio link hydration, Power BI service publish, Vercel env vars),
   stop at the boundary and hand the user exact click/upload instructions.
5. **Verify by proof of work, not exit codes.**
   - `bq-agent-sdk doctor` exits `0` even when checks report warnings or errors
     — always parse its JSON output (`schema.status`, `event_coverage`,
     `warnings`).
   - `bq-agent-sdk views create-all` builds its BigQuery client lazily per view,
     catches per-view errors (logging tracebacks to `stderr`), omits failed
     views from stdout JSON (returning `{}` if all fail), and still exits `0`.
     Always capture `stderr`, compare returned keys against the `--dry-run`
     plan, and verify the created views are queryable with BigQuery dry-run
     checks.

---

## Step 1: Discover User Goal & Present Dashboard Options

If the user has **not** already chosen a dashboard, present the 6 shipped
dashboards below and ask which one fits their environment before installing any
dependencies or creating views.

| Dashboard | Best For | Runtime Dependencies | Needs `views create-all`? | Auth Model | Setup Reference |
| :--- | :--- | :--- | :---: | :--- | :--- |
| **Streamlit** | Python-native telemetry inspection; supports **ADK Agents** and **BQCA Prompt & Response Logging** (`?profile=bqca`) | Python 3.10+ (repo clone: `pip install -e '.[streamlit]'`) | **ADK surface: Yes** (`adk_*` views)<br>**BQCA surface: No** (base table) | ADC (local) or SA JSON key (`.env`) | [references/streamlit.md](references/streamlit.md) *(full walkthrough)* |
| **Grafana** | Time-series panels, customizable SQL, public demos, one-command local runner | Local: Python (`run_local.py` downloads pinned Grafana + BQ plugin); Cloud: Grafana + `grafana-bigquery-datasource` | **Yes** (`adk_*` views). **Guardrail:** `run_local.py` auto-creates views unless `--skip-views` is passed — run `views create-all --dry-run` → approve → `create-all`, then pass `--skip-views` to `run_local.py` | Local: ADC (or `--sa-key`); Cloud: SA JSON key | [dashboards/grafana/README.md](../../dashboards/grafana/README.md) |
| **Looker Studio** | Zero-install team reporting (37-chart ADK template + 7-page BQCA template) | None (web configurator) or Python (`tools/hydrate_dashboard.py`) | **No** (single `CUSTOM_QUERY` over base table) | Viewer's Google account | [dashboards/looker_studio/USER_MANUAL.md](../../dashboards/looker_studio/USER_MANUAL.md) |
| **Power BI** | Power BI / Fabric teams (PBIP project with 37 parity charts & DAX measures) | Power BI PPU/Fabric + Web Configurator (or Python 3.10–3.14 for `tools/generate_pbip.py`) | **No** (single `events_v1` query over base table) | Google account in Power BI | [dashboards/power_bi/USER_MANUAL.md](../../dashboards/power_bi/USER_MANUAL.md) |
| **Web (React/Vite)** | Self-hosted React + TypeScript web app / Vercel deployment | Node.js ≥ 22.22 + npm/pnpm | **No** (queries base table via API) | Local dev: SA key or ADC fallback; Hosted: Vercel env vars | [dashboards/web/README.md](../../dashboards/web/README.md) |
| **MCP App (TypeScript)** | Interactive Langfuse/Arize-style dashboard rendered inside MCP hosts (Streamable HTTP + standalone web UI) | Node.js 22 + npm | **No** (queries `agent_events` directly) | ADC (local) or Cloud Run runtime SA. **Note:** falls back to mock data when `BQAA_PROJECT` is unset whenever `NODE_ENV` is unset or any non-`production` value (with `NODE_ENV=production`, unset `BQAA_PROJECT` exits fast; `BQAA_MOCK=1` or `true` forces mock) — verify `BQAA_PROJECT` is set before trusting live checks | [dashboards/mcp_app/README.md](../../dashboards/mcp_app/README.md) |

> **Do not create `adk_*` views** unless the user chooses **Streamlit (ADK surface)** or **Grafana** (or explicitly asks for typed SQL views).

---

## Onboarding CLI Quick-Map

| Command | Mutates BQ? | Purpose |
| :--- | :---: | :--- |
| `bq-agent-sdk doctor --project-id P --dataset-id D --table-id agent_events --format json` | No | Inspects table schema (required columns), event-type coverage, and configured AI endpoint/connection. Always inspect JSON fields (`schema.status`, `warnings`); exit code is `0` even on warnings. |
| `bq-agent-sdk views create-all --project-id P --dataset-id D --table-id agent_events --prefix adk_ --dry-run --format table` | No | Previews the ordered `CREATE OR REPLACE VIEW` plan without instantiating a BigQuery client (does not verify auth, dataset, or table). Shows `action` (`CREATE OR REPLACE VIEW` / `skip` / `error`), `denied_columns`, and `error`. |
| `bq-agent-sdk views create-all --project-id P --dataset-id D --table-id agent_events --prefix adk_ --format json` | **Yes** | Creates/replaces all per-event and cross-event views (`CREATE OR REPLACE VIEW`). **Requires `--dry-run` preview + explicit user approval first.** Capture `stderr` and verify returned keys match the plan. |
| `bq-agent-sdk list-traces --project-id P --dataset-id D --table-id agent_events --last 24h --limit 5 --format table` | No | Lists recent traces from `agent_events`. Exits `2` on BigQuery/auth errors, making it a crisp read-only smoke check. *(Reads `content_parts`, so it fails on `bqaa seed-events` or 15-column BQCA tables that omit `content_parts`.)* |
| `bq-agent-sdk get-trace --project-id P --dataset-id D --table-id agent_events --trace-id T --format json` | No | Reconstructs a single trace for debugging (exits `2` on errors; also reads `content_parts`). |
| `bqaa seed-events --project-id P --dataset-id D --events-table agent_events --scenario retail-returns --sessions 20 --dry-run` | No | Previews synthetic ADK `agent_events` rows to be seeded (ADK surface only; does not seed BQCA logs). |
| `bqaa seed-events --project-id P --dataset-id D --events-table agent_events --scenario retail-returns --sessions 20` | **Yes** | Seeds synthetic ADK `agent_events` rows (creates table if absent, **not** dataset; re-runs append sessions without deduplicating). **Requires `--dry-run` preview + explicit user approval first.** |

*Optional flags:* pass `--location` to `doctor`, `list-traces`, or `get-trace` for non-`US` datasets; pass repeatable `--denied-column` to `views create-all` to skip views reading restricted columns; override `--table-id`, `--prefix`, or `--events-table` when not using the defaults above.

---

## Shared Failure → Remediation Map

When preflight or setup hits an error, emit the concrete remediation rather than dumping raw tracebacks:

| Symptom | Likely Cause | Remediation |
| :--- | :--- | :--- |
| `gcloud auth application-default print-access-token` fails or `DefaultCredentialsError` | ADC is missing or expired | Ask the user to run `gcloud auth application-default login` (and `gcloud auth application-default set-quota-project <PROJECT_ID>` if needed). |
| Error contains `bigquery.jobs.create permission` | Missing project-level job role | Ask the user or project admin to grant `roles/bigquery.jobUser` on `<PROJECT_ID>`. If asked to grant it, preview the exact `gcloud projects add-iam-policy-binding` command and wait for explicit approval. |
| `Access Denied` on dataset/table read or view creation | Missing dataset-level data role | Ask the user or dataset admin to grant `roles/bigquery.dataViewer` on `<DATASET_ID>` (read-only dashboards) or `roles/bigquery.dataEditor` on `<DATASET_ID>` (creating views). Preview any IAM command and wait for explicit approval before running. |
| `404 Not found: Dataset ...` (check `schema.error` when `doctor` returns `schema.status == "error"`, which also covers auth/IAM errors) | Target dataset does not exist (`bqaa seed-events` and `views create-all` do not create datasets) | Confirm `<PROJECT_ID>`, `<DATASET_ID>`, and target `<LOCATION>`. Hand dataset creation to the user (human boundary), or preview `bq --location=<LOCATION> mk --dataset <PROJECT_ID>:<DATASET_ID>` when an explicit region is specified (or omit `--location` to use the user's configured `bq` default region after confirming it) and wait for explicit approval. |
| `doctor` returns `schema.status == "warning"` with all columns missing and `event_coverage` has `"error"` (`Not found: Table`) | Events table does not exist yet | Confirm `--project-id`, `--dataset-id`, and `--table-id`. For ADK testing without live traffic, run `bqaa seed-events --dry-run` and obtain explicit approval before seeding. |
| `doctor` returns `schema.status == "ok"` (or only `content_parts` missing) but `event_coverage` has a `400` `"error"` (`Cannot query over table ... without a filter over column(s) 'timestamp'`) | Table is `timestamp`-partitioned with `require_partition_filter=True`; `doctor` has no time-window flag and queries event coverage unbounded (`WHERE TRUE`) | Expected and **non-blocking** for `timestamp`-partitioned tables (`PARTITION BY DATE(timestamp)`) when `schema.status` is OK. Confirm queryability with the bounded-`timestamp` dry-run in [Step 4b](references/streamlit.md#4b-streamlit-env-auth--0-byte-queryability-check), or (with explicit approval, since it is billed) the bounded `GROUP BY event_type` query in [Step 4a](references/streamlit.md#4a-table-health-doctor) run in the dataset's location. *(Ingestion-time-partitioned tables with `require_partition_filter=True` instead require filtering `_PARTITIONTIME` / `_PARTITIONDATE`; because Step 4b and Streamlit filter on `timestamp`, use a `timestamp`-partitioned table/copy, relax `require_partition_filter`, or run custom SQL with `_PARTITIONTIME` / `_PARTITIONDATE`.)* |
| `doctor` returns `schema.status == "warning"` with `missing: ["content_parts"]` on a seeded ADK or BQCA table | Both `bqaa seed-events` tables and the documented 15-column BQCA schema omit `content_parts`, which neither Streamlit ADK views nor BQCA read | Expected and non-blocking on seeded ADK and BQCA tables. For **Streamlit ADK**, all 4 default views read `content` and `attributes` (via the optional OTel columns; 2/4 — `llm_responses` and `tool_completions` — also read `attributes` for event-specific fields, so `--denied-column attributes` drops OTel columns from `tool_starts`/`tool_errors` but still skips those 2 views) and 3/4 read `latency_ms`. Passing `--denied-column` for any of those skips required ADK views, and omitting `attributes` without `--denied-column` fails all 4 views. Grafana, Looker Studio, Power BI, MCP App, and BQCA also reference those payload columns directly in SQL. The Web dashboard uses `SELECT *`, so it degrades gracefully to reduced/zeroed payload metrics **only when those payload columns are physically absent from the table schema** (if they remain in the schema behind BigQuery column-level policy tags / access control, `SELECT *` fails with `Access Denied`). If `content`, `attributes`, or `latency_ms` are physically absent, recommend restoring them, using the Web dashboard if reduced metrics suffice, or querying permitted columns with custom SQL; if restricted by column-level access control, recommend granting access to them or querying only permitted columns of `agent_events` with custom SQL. |
| `views create-all` returns `{}` or fewer keys than `--dry-run` with exit code `0` | Lazy per-view BigQuery error (auth, dataset, table, or IAM) caught and logged to `stderr` | Inspect `stderr`, fix the root cause from this map, and re-run after confirmation. |
| Streamlit / Grafana fails with `Not found: Table ...adk_*` | Typed views not created, or prefix mismatch | Run `bq-agent-sdk views create-all --dry-run` → approve → `create-all`, and verify `BQ_VIEW_PREFIX` (`.env`) matches `--prefix` (default `adk_`). |
| `GOOGLE_APPLICATION_CREDENTIALS` file-not-found error when using ADC | Default `GOOGLE_APPLICATION_CREDENTIALS=dashboards/streamlit/sa-key.json` left uncommented in `.env` | Remove or comment out `GOOGLE_APPLICATION_CREDENTIALS` in `dashboards/streamlit/.env` so BigQuery uses ADC. |

---

## Walkthroughs

- **Streamlit (MVP end-to-end walkthrough):** Follow [references/streamlit.md](references/streamlit.md).
- **Other dashboards:** Use the selector table above to route the user to the relevant dashboard guide, keeping the same safety rails (read-only preflight first, `--dry-run` + explicit approval before mutations, no secrets in chat, concrete end-to-end verification).
