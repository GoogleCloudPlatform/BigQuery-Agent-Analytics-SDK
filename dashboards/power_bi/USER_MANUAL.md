# BigQuery Agent Analytics Dashboard — Power BI User Manual

This guide is for people who **use** the dashboard: you run agents that
log to BigQuery through the
[ADK BigQuery Agent Analytics plugin](https://adk.dev/observability/
bigquery-agent-analytics/), and you want charts in Power BI. You do not
need to write SQL or read the rest of this repository. If you want to
change or validate the dashboard itself, see the
[contributor README](README.md) instead.

**What you get:** your own copy of either the 8-page **ADK Agent Events**
Power BI dashboard (`BQAA_Agent_Analytics.pbip` over `agent_events`) or
the 7-page tool-free **BQCA Prompt & Response Logging** Power BI dashboard
(`BQAA_BQCA_Analytics.pbip` over `bqca_prompt_response_logs`). Your copy
refreshes from BigQuery with your configured OAuth2 credentials and bills your
project; because the semantic model uses Import mode with no Row-Level Security
roles, anyone granted access to a published Power BI or Fabric workspace can
view all imported rows without needing BigQuery IAM permissions.

---

## Before you start

You need four things:

1. **A BQAA table with data in it.** If your agents run with the ADK
   BigQuery Agent Analytics plugin, this table already exists — it is
   the table the plugin writes to, normally named `agent_events`.
2. **A Google account that can read that table _and_ run BigQuery jobs**
   in the project that will pay for queries.
3. **A Power BI license.** A per-user Premium (PPU) license or a Fabric
   capacity is required to deploy and refresh the semantic model.
4. **The dashboard package.** Download a pre-configured `.zip` directly from
   the Web Configurator below (no clone required), open a single-file `.pbit`
   template from GitHub Releases in Power BI Desktop when available, or clone
   this repository to generate and deploy from the CLI.

### Try it with sample data

No agent data yet? You can click **Use public demo fixture** in the Web Configurator (`test-project-0728-467323.bqaa_fixture_adk_1_27_0.agent_events`), or seed synthetic events into your own BigQuery dataset:

```bash
pip install bigquery-agent-analytics
bqaa seed-events --scenario retail-returns \
  --project-id YOUR_PROJECT --dataset-id YOUR_DATASET --sessions 100
```

### BigQuery permissions and cost guardrails

- Grant `roles/bigquery.dataViewer` on the BQAA dataset only (not the entire project), plus `roles/bigquery.jobUser` and `roles/bigquery.readSessionUser` on the project that pays for queries (`BQAA_BillingProjectId`).
- Keep `agent_events` day-partitioned on `timestamp` for a bounded scan. In `auto` mode, each refresh runs at most two metadata queries (`INFORMATION_SCHEMA.PARTITIONS`, since both `events_v1` and `Date` evaluate `BQAA_Config`), plus up to two `MAX(timestamp)` fallbacks if the table isn't day-partitioned, followed by one Import scan over `2 × BQAA_LookbackDays` days (partition-pruned only when partitioned on `timestamp`; unpartitioned tables can scan the full table). Reduce `BQAA_LookbackDays` or pin `BQAA_WindowEndDate` on high-volume tables to control refresh time and scan cost.

---

## Deploy your dashboard

### Option A — 1-Click Web Configurator & `.zip` Template Download (Fastest, No Clone Required)

1. Open the [**Power BI Web Configurator**](https://googlecloudplatform.github.io/BigQuery-Agent-Analytics-SDK/power-bi/) (or, for local use, serve over HTTP via `python3 -m http.server 8799 --directory dashboards/power_bi` and open `http://localhost:8799/docs/index.html`, because browsers block ES module imports such as `./configurator.mjs` over `file://`) — you can also explore all 8 dashboard pages immediately in the interactive **8-Page Dashboard Tour** on that page.
2. Paste your `project.dataset.table` (or click **Use public demo fixture** to try `test-project-0728-467323.bqaa_fixture_adk_1_27_0.agent_events`).
3. Click **Download pre-configured PBIP (.zip)** to download `BQAA_Agent_Analytics_<project>_<dataset>_<table>.zip` with your BigQuery parameters already baked into `expressions.tmdl`.
4. Extract the `.zip` and open `BQAA_Agent_Analytics.pbip` in Power BI Desktop (Developer Mode enabled), or deploy to a Power BI / Fabric workspace.

To share your settings with a teammate, click **Copy setup link**. The link keeps them in the URL fragment (the part of the address after `#`), which browsers never send to the server in HTTP requests, so share copied links deliberately.

You can also generate the same pre-configured `.zip` bundle from the CLI
(add `--profile bqca` and `--table bqca_prompt_response_logs` for BigQuery
Conversational Analytics prompt & response logs):

```bash
python dashboards/power_bi/tools/generate_pbip.py \
  --output-zip BQAA_Agent_Analytics.zip \
  --project your-gcp-project \
  --dataset bq_agent_analytics \
  --table agent_events
```

### Option B — Generate and Deploy from a Repository Clone

#### Step 1 — Generate the project

```bash
python dashboards/power_bi/tools/generate_pbip.py --write
```

This writes the TMDL semantic model and PBIR report under
`dashboards/power_bi/`.

#### Step 2 — Deploy to a workspace

Use the deploy helper with a Fabric bearer token:

```bash
python dashboards/power_bi/tools/deploy_fabric.py \
  --workspace-id <workspace-guid> \
  --token-file /path/to/fabric.token \
  --project-dir dashboards/power_bi \
  --display-name "BQAA Agent Analytics"
```

Or, if your tenant supports Git integration, connect the workspace to
this repository and sync.

### Option C — Single-File `.pbit` Template (Power BI Desktop)

When a `BQAA_Agent_Analytics.pbit` release asset is attached to a GitHub Release, download it and double-click to open it directly in Power BI Desktop (no Git clone or PBIP Developer Mode required):

1. When prompted for parameters, enter your required `BQAA_ProjectId`, `BQAA_DatasetId`, `BQAA_TableId`, and `BQAA_BillingProjectId` (typically the same project if you have `roles/bigquery.jobUser` and `roles/bigquery.readSessionUser` there — `BQAA_BillingProjectId` has no fallback to `BQAA_ProjectId`). Keep or adjust the general-purpose defaults for `BQAA_WindowEndDate` (`auto`), `BQAA_LookbackDays` (`90`), and `BQAA_UseStorageApi` (`true`), then click **Load**.
2. When prompted for Google BigQuery credentials after clicking **Load**, sign in with `OAuth2` (Privacy level `Organizational`) to populate all 8 pages.
3. Save locally as `.pbix` or publish to your Power BI / Fabric workspace.

### Step 3 — Set BigQuery credentials

In Power BI Service, open the semantic model, go to **Settings → Data
source credentials → Edit credentials**, choose **Google BigQuery →
OAuth2**, sign in with a Google account that can read your BQAA table,
and set the privacy level to **Organizational**.

### Step 4 — Refresh

Click **Refresh now** on the semantic model. The first refresh runs up
to two anchor metadata queries (in `auto` mode) and the Import-mode
BigQuery scan, then loads the data into the VertiPaq engine.

> **Workspace access & raw log visibility (Import mode):** Unlike Looker
> Studio's viewer-credential mode, this Power BI model imports events into
> VertiPaq under the semantic model owner's BigQuery OAuth2 credentials and
> defines no Row-Level Security roles. In particular, the BQCA template
> imports all 41 `bqca_events_v1` columns into the semantic model — including
> raw `user_prompt_text`, `extracted_sql`, `summary_text`, and `error_message`
> (displayed on Page 7, **Prompt, Response & SQL Inspector**, and **Prompt
> Details**), `user_id` (available in the report-level filter), and
> `agent_response_text`. Limit published workspace and report access to people
> authorized to read the underlying raw BigQuery logs.

---

## Parameters

You can change the BigQuery connection and date window without editing
any code. In Power BI Service, open the semantic model and go to
**Settings → Parameters**.

| Parameter | What it does |
| :-- | :-- |
| `BQAA_ProjectId` | The GCP project containing your BQAA table |
| `BQAA_DatasetId` | The BigQuery dataset |
| `BQAA_TableId` | The BigQuery table (normally `agent_events`) |
| `BQAA_BillingProjectId` | The project that pays for queries |
| `BQAA_WindowEndDate` | `auto` (newest partition) or a `YYYY-MM-DD` date |
| `BQAA_LookbackDays` | How many days of data to load (default 90) |
| `BQAA_UseStorageApi` | Use the BigQuery Storage Read API (default `true`) |

After changing a parameter, click **Apply** and then refresh the model.

---

## Page guide

### 1. Token Consumption

Total tokens consumed over time, top users by token consumption, and
token usage split by agent. A scorecard shows the current total tokens.

### 2. Agent & Sessions

Total traces, trace volume over time, top users by traces, traces by
agent, total sessions, session volume over time, and top agents by
sessions. Scorecards show total traces and total sessions.

### 3. Tool Usage

Tool calls over time (broken down by tool name, one line per tool), tool
invocations, and tool completions by agent.

### 4. LLM Interactions

Total LLM calls, LLM call volume over time, and top agents by LLM
calls. A scorecard shows total LLM calls.

### 5. User Analytics

Total users, user growth over time, top users by sessions, and top
users by events. A navigation button links to the Latency page.

### 6. Latency

Average tool latency, tool latency over time, percentile cards
(P50–P99) for tool and LLM latency, average LLM latency, and LLM
latency over time. Latency cards show exact milliseconds (for example
`4,512`), and the two trends are line charts. A navigation button links
to the Token Consumption page.

### 7. Errors

Total tool errors, tool errors over time, top agents by tool errors,
and top tools by errors. A scorecard shows total tool errors.

### 8. Trace Inspector

A table showing all events, newest first: timestamp, event type, agent,
user, session, trace, span, status, model version, tool name (completed
or errored), total tokens, LLM latency, tool latency (for a completed
call and for a failed call), and error message. Filter by date, agent,
user, trace ID, or span ID using the slicers at the top. To see only the
events behind a chart, drill through from it instead (see
[Drill-through](#drill-through)).

### BQCA Prompt & Response Logging (7 pages, `--profile bqca`)

If you select **BQCA Prompt & Response (7 pages)** in the Web Configurator
or pass `--profile bqca` to `generate_pbip.py`, you receive a dedicated
tool-free `BQAA_BQCA_Analytics.pbip` project with 7 visible pages — **1.
Token Consumption** (input/output/thinking/cached tokens), **2. Data Agents
& Turns** (active agents, turns, generated SQL queries), **3. LLM
Interactions & Embedding Suggestions**, **4. User & Persona Analytics**,
**5. Latency & Fast-Path ROI** (`fast_path` vs `standard_nl2sql`), **6.
Errors (BQCA 3-Condition)**, and **7. Prompt, Response & SQL Inspector** —
plus a hidden **Prompt Details** drill-through page and 5 report-wide
slicers (Date, Data Agent, Persona, Fast Path, Event Type). Because the
BQCA model uses Import mode without Row-Level Security roles and displays
raw prompts, extracted SQL, and response summaries on Page 7 and **Prompt
Details**, publish it only to workspaces restricted to users allowed to
read those raw logs.

---

## Using the dashboard

### Slicers

Each page has five slicers at the top: Date, Agent, User ID, Trace ID,
and Span ID. The slicers sync across pages — selecting an agent on one
page applies the same filter on all pages. The Agent, User ID, Trace ID,
and Span ID dropdowns have a search box: type part of an ID instead of
scrolling.

### Reset filters

The **Reset filters** button at the top right of every report page clears
all slicers (back to the full date window and every agent, user, trace,
and span). Filters set in the Filters pane are kept.

### Period-over-period

Each KPI card (Total Tokens, Total Traces, Total Sessions, LLM Calls,
Total Users, or Tool Errors) shows the current value and, as a second
callout labelled "vs previous period", the percentage change from the
prior window (the `KPI * Change %` measure). The prior window is the same
number of days immediately before the current selection. When the change
cannot be computed, the callout shows `--`: the prior window's total is
0 (for example, no tool errors before a first failure), or, for Total
Tokens, either window has no tokens. Narrow the Date slicer to compare
other windows. The `KPI * Prior` measures stay in the semantic model if
you want the prior value itself.

### Date range

The Date slicer is limited to the current window (set by
`BQAA_LookbackDays` and `BQAA_WindowEndDate`). You can narrow the range
within the window but cannot go beyond it. This ensures the
period-over-period calculation always has data.

### Cross-filtering

Clicking a bar in a bar chart filters the other charts on the page
(except the four charts that do not listen to the User ID slicer: Top
5 Users by Token Consumption, Token Usage by Agent, Top 5 Users by
Traces, and Traces by Agent).

### Drill-through

Right-click a bar (an agent, user, or tool) or a day on a trend chart,
then choose **Drill through → Trace Details** to see the events behind
it in the Trace Inspector table. The current slicers carry over. Trace
Details is hidden from the page tabs and opens only this way, so a
drill-through never leaves a filter behind on the Trace Inspector page;
use **Back** to return to the page you came from.

In the 7-page **BQCA Prompt & Response** template (`--profile bqca`),
right-click a data agent, persona, execution path, or date bar and choose
**Drill through → Prompt Details** to open the hidden 13-column prompt,
response, and extracted SQL inspector table; use **Back** to return. The
synced **Event Type** slicer (which stays visible in the header bar) and the
visible-page **model_version** filter intentionally do not filter the
**Prompt Details** table so user prompts (`USER_MESSAGE_RECEIVED`) and
extracted SQL (`AGENT_RESPONSE`) stay visible when drilling from an error or
model chart.

---

## Troubleshooting

### Refresh fails with `BQAA.InvalidParameter`

One of the M parameters failed validation. Check that the project,
dataset, and table IDs match the allowed character sets (see the
[README](README.md#parameters)).

### Refresh fails with a BigQuery permission error

The account used for BigQuery credentials needs `roles/bigquery.dataViewer`
on the dataset (or table), plus `roles/bigquery.jobUser` and
`roles/bigquery.readSessionUser` in the billing project (unless
`BQAA_UseStorageApi = false`).

### Refresh fails with a Storage API error

Set `BQAA_UseStorageApi = false` in the model parameters and refresh
again.

### Charts show no data

Verify that the date window overlaps with your data. The default
`auto` mode finds the newest partition; if the table is empty or all
partitions are in the streaming buffer, it falls back to today. Try
setting `BQAA_WindowEndDate` to an explicit date that has data.

### Performance is slow

The Import-mode model scans BigQuery once per refresh, loading 2× the
lookback days of data. For large tables, reduce `BQAA_LookbackDays`
or set an explicit `BQAA_WindowEndDate` to skip the metadata queries.

---

## License and disclaimer

This dashboard template is released under the repository's [Apache-2.0 license](../../LICENSE). This is not an officially supported Google product.
