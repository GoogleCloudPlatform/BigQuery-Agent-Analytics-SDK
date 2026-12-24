# Continuous Queries Deployment

Run real-time evaluation and alerting as agent events arrive in BigQuery using
continuous queries.

## What It Does

Continuous queries run perpetually against a BigQuery table, processing new rows
as they are inserted. The templates in this directory apply SDK evaluation logic,
error detection, and alerting in real time.

## Prerequisites

- A BigQuery Enterprise or Enterprise Plus reservation with continuous query
  slots — see [setup_reservation.md](setup_reservation.md) for setup
- A BigQuery dataset containing `agent_events`

> **Cost note:** Enterprise reservations are billed per slot-hour (100 slots
> ≈ $6/hour). For a lower-cost alternative, see
> [streaming_evaluation/](../streaming_evaluation/).

## Templates

| Template | Description |
|----------|-------------|
| [session_scoring.sql](session_scoring.sql) | Live session quality scoring |
| [realtime_error_analysis.sql](realtime_error_analysis.sql) | Real-time error detection and classification |
| [pubsub_alerting.sql](pubsub_alerting.sql) | Pub/Sub event alerting |
| [bigtable_dashboard.sql](bigtable_dashboard.sql) | Per-event Bigtable metrics for dashboards |

## Activate a Template

1. Set up the reservation ([setup_reservation.md](setup_reservation.md))
2. Replace `PROJECT`, `DATASET`, and `REGION` placeholders in the chosen SQL file
   (`realtime_error_analysis.sql` also has `CONNECTION_ID` and `REMOTE_MODEL`).
   `bigtable_dashboard.sql` also needs `BT_PROJECT`, `BT_INSTANCE`, `BT_TABLE`,
   and `BT_APP_PROFILE`. The app profile must use single-cluster routing and low
   request priority, and target a cluster in the dataset's region.
   `realtime_error_analysis.sql` also needs `REMOTE_MODEL`, a remote model in
   that dataset, created over `CONNECTION_ID`, a Cloud resource connection in
   the same location as the dataset and model. In regions such as
   `asia-south1`, the model endpoint must be the fully qualified global
   endpoint, for example
   `https://aiplatform.googleapis.com/v1/projects/PROJECT/locations/global/publishers/google/models/gemini-3.8-flash`
   (the SQL header shows the full `CREATE MODEL` statement). The global
   endpoint may process the error text outside the dataset's region, so check
   your data-residency requirements first. Events whose classification call
   fails or returns a NULL, blank, invalid/non-JSON, non-object, or incomplete
   result (for example a quota error or blocked reply) are not written to
   `error_analysis`; they stay in `agent_events`, which remains the system of
   record, so an empty `error_analysis` window can also mean the classifier was
   failing.
3. Run with the continuous flag:

```bash
bq query --use_legacy_sql=false --continuous=true < session_scoring.sql
```

All four templates pass `CURRENT_TIMESTAMP() - INTERVAL 1 SECOND` as the second
(start-timestamp) argument to `APPENDS`. The small positive-width interval lets
dry runs and normal analysis validate the query while limiting the first run to
rows appended as the continuous query starts. To resume a stopped query, replace
only that `APPENDS(..., CURRENT_TIMESTAMP() - INTERVAL 1 SECOND)` argument with
a timestamp at or before the last successfully processed append, for example
`APPENDS(..., TIMESTAMP '2026-12-21 20:00:00+00')`. Do not replace output
timestamps such as `CURRENT_TIMESTAMP() AS analyzed_at` or
`CURRENT_TIMESTAMP() AS ingested_at`.

Automated retry scripts should strip SQL comments before replacing the start
timestamp (both `realtime_error_analysis.sql` and `session_scoring.sql` mention
the expression in comments), and verify that exactly one executable occurrence
was replaced. Google's published auto-retry sample looks for
`- INTERVAL 10 MINUTE`; these templates use `- INTERVAL 1 SECOND`, so update
that match before applying the sample to them. An adapted script must also
replace the sample's restart start-timestamp calculation with the failed job's
`continuous_query_info.output_watermark`, queried below, rather than derive it
from the failed job's end time. Match and replace the start argument in either
its default `CURRENT_TIMESTAMP() - INTERVAL 1 SECOND` form or an earlier manual
resume `TIMESTAMP '...'` form. The end time can skip unprocessed appends or
replay rows.

Use the
`INFORMATION_SCHEMA.JOBS.continuous_query_info.output_watermark` field as the
accurate checkpoint for all four templates. Do not infer the checkpoint from
`MAX(analyzed_at)` or similar sink timestamps. The restart timestamp must be
inside the source table's time travel window. Starting earlier avoids gaps but
can reprocess rows; use an idempotent sink or deduplicate the sink when
replaying an overlapping interval.

```sql
SELECT continuous_query_info.output_watermark
FROM `PROJECT.region-REGION.INFORMATION_SCHEMA.JOBS`
WHERE job_id = 'JOB_ID';
```

For `pubsub_alerting.sql`, operators who want downstream deduplication by stable
event ID must add their schema's per-event key to the exported `STRUCT`.
Subscribers should use that key to deduplicate replayed alerts; deduplicating
only on `(session_id, timestamp, event_type)` can collapse distinct events that
share a timestamp.

## Files

| File | Description |
|------|-------------|
| `setup_reservation.md` | Enterprise reservation setup guide |
| `session_scoring.sql` | Session quality scoring template |
| `realtime_error_analysis.sql` | Error detection template |
| `pubsub_alerting.sql` | Pub/Sub alerting template |
| `bigtable_dashboard.sql` | Bigtable per-event metrics template |
