---
action: apply_emea_retention_credit
action_schema: semantic-ontology-loop/action-v1
declared_impact:
- metric: metrics/emea-net-revenue-retention.md
  operation: INSERT
  target: retention_credits.amount_eur
description: One-time credit for a customer segment that is up for renewal.
deterministic_rules:
  max_amount_eur: '50'
grounded_inputs:
  segment: Customer Segment
origin: derived
reversibility:
  confirmation: required
  undo_action: undo_emea_retention_credit
  undo_window_seconds: 604800
sources:
- id: week-0
  resource: bqaa://synthetic-emea-finance.agent_analytics.agent_events?session_id=synthetic-week-0
  title: SYNTHETIC Week 0 session; the table does not exist
status: draft
tags:
- synthetic
- bqaa-derived
- semantic-action
title: Apply EMEA retention credit
type: Semantic Action
---
# Apply EMEA retention credit

**SYNTHETIC demo data.** The credit is written to an in-memory ledger.
No money moves.
