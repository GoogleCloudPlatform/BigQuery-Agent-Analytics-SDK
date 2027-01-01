# BigQuery Agent Analytics

A community dashboard for the agent events that the open-source
[BigQuery Agent Analytics SDK](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK)
(Apache-2.0) writes to BigQuery. This is not an officially supported Google
product.

It shows:

- **Overview:** sessions, events, event error rate and average LLM latency;
  events and errors over time, events by agent, and the top error messages.
- **LLM and FinOps:** token usage over time, LLM latency (p50, p95 and time to
  first token), tokens by model, LLM calls, total tokens, and an estimated
  cost from the token prices you set.
- **Tools and execution:** tool invocations, tool latency and tool errors.
- **Sessions and traces:** recent sessions and each session's event timeline.
  Click a session ID to open its timeline in a new tab.

Filters: BigQuery data source, Agent, User ID, Event Type and Session.

## Requirements

- Grafana 11.6.11+, 12.0.10+, 12.1.7+ or 12.2.5+, the versions the
  [Google BigQuery data source](https://grafana.com/grafana/plugins/grafana-bigquery-datasource/)
  plugin supports. Tested with Grafana 12.3.4 and grafana-bigquery-datasource
  3.3.1.
- A BigQuery dataset with the BigQuery Agent Analytics SDK's `agent_events`
  table and the typed views over it (`adk_*` by default). The table should
  be partitioned on `timestamp`, so the dashboard's time range limits what
  each query reads.
- A Google Cloud identity for the data source, either a service account or
  Application Default Credentials, with the BigQuery API and Cloud Resource
  Manager API enabled, `roles/bigquery.jobUser` on the project that runs the
  queries and `roles/bigquery.dataViewer` on the dataset.

## Try it with sample data

No agent data yet? The SDK can write synthetic agent events to your dataset
and create the typed views over them. `pip install bigquery-agent-analytics`
installs both commands:

```bash
pip install bigquery-agent-analytics
bqaa seed-events --scenario retail-returns \
  --project-id YOUR_PROJECT --dataset-id YOUR_DATASET --sessions 100
bq-agent-sdk views create-all --project-id YOUR_PROJECT \
  --dataset-id YOUR_DATASET --table-id agent_events
```

## Import

1. In Grafana, open **Dashboards**, then **New**, then **Import**, enter
   `26278`, and click **Load**.
2. Pick your BigQuery data source.
3. Fill in the six constants. You can change them later under **Dashboard
   settings**, then **Variables**.

   | Constant | Default | What it is |
   | --- | --- | --- |
   | `project` | `my-project` | Project that holds the dataset |
   | `dataset` | `agent_analytics` | Dataset with the events table and views |
   | `table` | `agent_events` | Events table |
   | `view_prefix` | `adk_` | Prefix of the typed views |
   | `price_per_1m_input_tokens` | `1.25` | USD per 1,000,000 input tokens (placeholder) |
   | `price_per_1m_output_tokens` | `5.00` | USD per 1,000,000 output tokens (placeholder) |

4. Pick a time range that contains your data.

Keep all six as **Constant**. Don't change them to Textbox: the first four go
into table paths and the two prices go into the SQL, so a Textbox would let
anyone viewing the dashboard change the SQL that runs.

## BigQuery cost

The dashboard has 14 panel queries and 4 dropdown queries, and a load or
refresh can run all of them. Set **Max bytes billed** (`MaxBytesBilled` when
you provision the data source) to cap what a single query can scan, and keep
the time range no wider than you need.

The estimated cost panel multiplies your token counts by your two prices. It
is not your bill.

## More

- Setup, panel notes and troubleshooting:
  [dashboards/grafana/README.md](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/blob/main/dashboards/grafana/README.md)
- License: Apache-2.0, see
  [LICENSE](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/blob/main/LICENSE).
