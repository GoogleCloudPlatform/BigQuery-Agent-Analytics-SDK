---
benelux_excluded_after: '2026-06-30'
benelux_treatment: excluded_after_q2
description: Which regions count towards EMEA metrics.
origin: derived
sources:
- id: week-0
  resource: bqaa://synthetic-emea-finance.agent_analytics.agent_events?session_id=synthetic-week-0
  title: SYNTHETIC Week 0 session; the table does not exist
status: draft
tags:
- synthetic
- bqaa-derived
- policy
title: EMEA region membership
type: Policy
---
# EMEA region membership

**SYNTHETIC demo data.** Benelux customers count towards
[EMEA net revenue retention](/metrics/emea-net-revenue-retention.md)
up to 2026-06-30. Renewals after that day are left out.
