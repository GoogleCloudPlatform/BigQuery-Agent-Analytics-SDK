---
about: policies/emea-region-membership.md
asserts:
  benelux_treatment: excluded_after_q2
description: How the region rule is applied to the renewal cohort.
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
- snippet
title: Benelux filter after Q2
type: Snippet
---
# Benelux filter after Q2

**SYNTHETIC demo data.** Leave out Benelux rows of the cohort with a renewal
date after 2026-06-30. Rows of other regions are not affected.
