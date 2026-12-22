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
   the same location (the file header shows the `CREATE MODEL`, and the global
   endpoint to use in regions such as `asia-south1`; the global endpoint may
   process the error text outside the dataset's region, so check your
   data-residency requirements first). Events whose classification call
   fails (for example quota errors or a blocked reply) are not written to
   `error_analysis`; they stay in `agent_events`, which remains the system of
   record, so an empty `error_analysis` window can also mean the classifier
   was failing.
3. Run with the continuous flag:

```bash
bq query --use_legacy_sql=false --continuous=true < session_scoring.sql
```

## Files

| File | Description |
|------|-------------|
| `setup_reservation.md` | Enterprise reservation setup guide |
| `session_scoring.sql` | Session quality scoring template |
| `realtime_error_analysis.sql` | Error detection template |
| `pubsub_alerting.sql` | Pub/Sub alerting template |
| `bigtable_dashboard.sql` | Bigtable per-event metrics template |
