---
description: Renewed revenue of the EMEA cohort as a percentage of its starting revenue.
origin: derived
resource: https://console.cloud.google.com/bigquery?p=synthetic-emea-finance&d=revenue&t=renewal_cohort
sources:
- id: week-0
  resource: bqaa://synthetic-emea-finance.agent_analytics.agent_events?session_id=synthetic-week-0
  title: SYNTHETIC Week 0 session; the table does not exist
status: draft
tags:
- synthetic
- bqaa-derived
- metric
title: EMEA net revenue retention
type: Metric
unit: PCT
---
# EMEA net revenue retention

**SYNTHETIC demo data.** Divide the renewed revenue of the cohort by its
starting revenue. [EMEA region membership](/policies/emea-region-membership.md)
says which customers are in the cohort.
