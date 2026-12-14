"""Regression tests for failed AI.GENERATE row accounting (issue #848)."""

import asyncio
import logging
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.ai_ml_integration import BatchEvaluator
from bigquery_agent_analytics.feedback import _AI_GENERATE_SEMANTIC_GROUPING_QUERY
from bigquery_agent_analytics.feedback import _run_grouping_query
from bigquery_agent_analytics.insights import aggregate_facets
from bigquery_agent_analytics.insights import parse_facet_from_ai_generate_row
from bigquery_agent_analytics.insights import SessionFacet


def test_semantic_grouping_query_selects_status():
  assert "gen.status" in _AI_GENERATE_SEMANTIC_GROUPING_QUERY


@pytest.mark.asyncio
async def test_run_grouping_query_excludes_failed_rows(caplog):
  mock_job = MagicMock()
  mock_job.result.return_value = [
      {"question": "How do I deploy?", "category": "Deployment", "status": ""},
      {
          "question": "Why did it fail?",
          "category": None,
          "status": "Quota exceeded",
      },
  ]
  mock_client = MagicMock()
  mock_client.query.return_value = mock_job

  loop = asyncio.get_running_loop()
  with caplog.at_level(logging.WARNING):
    dist = await _run_grouping_query(
        mock_client, "SELECT 1", None, MagicMock(top_k=5), loop
    )

  assert dist.total_questions == 1
  assert dist.failed_questions == 1
  assert len(dist.categories) == 1
  assert dist.categories[0].name == "Deployment"
  assert dist.categories[0].percentage == pytest.approx(100.0)
  assert any("failed" in rec.message.lower() for rec in caplog.records)


@pytest.mark.asyncio
async def test_run_grouping_query_all_failed_rows():
  mock_job = MagicMock()
  mock_job.result.return_value = [
      {"question": "Q1", "category": None, "status": "RESOURCE_EXHAUSTED"},
      {"question": "Q2", "category": None, "status": "INTERNAL"},
  ]
  mock_client = MagicMock()
  mock_client.query.return_value = mock_job

  loop = asyncio.get_running_loop()
  dist = await _run_grouping_query(
      mock_client, "SELECT 1", None, MagicMock(top_k=5), loop
  )

  assert dist.total_questions == 0
  assert dist.failed_questions == 2
  assert dist.categories == []


def test_parse_facet_from_ai_generate_row_tracks_status():
  failed_row = {
      "status": "RESOURCE_EXHAUSTED: quota exceeded",
      "goal_categories": [],
      "outcome": None,
      "satisfaction": None,
      "friction_types": [],
      "session_type": None,
      "agent_effectiveness": None,
      "primary_success": None,
      "key_topics": [],
      "summary": None,
  }
  facet = parse_facet_from_ai_generate_row("sess-fail", failed_row)
  assert facet.session_id == "sess-fail"
  assert facet.extraction_error == "RESOURCE_EXHAUSTED: quota exceeded"


def test_aggregate_facets_excludes_failed_facets(caplog):
  good = SessionFacet(
      session_id="s1",
      goal_categories=["debugging"],
      outcome="fully_achieved",
      satisfaction="satisfied",
      session_type="troubleshooting",
      agent_effectiveness=9.0,
      primary_success=True,
      key_topics=["sql"],
  )
  failed = parse_facet_from_ai_generate_row(
      "s2",
      {
          "status": "Quota exceeded",
          "goal_categories": [],
          "outcome": None,
          "satisfaction": None,
          "friction_types": [],
          "session_type": None,
          "agent_effectiveness": None,
          "primary_success": None,
          "key_topics": [],
          "summary": None,
      },
  )

  with caplog.at_level(logging.WARNING):
    agg = aggregate_facets([good, failed], [])

  assert agg.total_sessions == 1
  assert agg.failed_sessions == 1
  assert agg.avg_effectiveness == pytest.approx(9.0)
  assert agg.success_rate == pytest.approx(1.0)
  assert agg.outcome_distribution == {"fully_achieved": 1}
  assert any("failed" in rec.message.lower() for rec in caplog.records)


def test_aggregate_facets_all_failed_facets():
  failed = parse_facet_from_ai_generate_row(
      "s-fail", {"status": "Quota exceeded"}
  )
  agg = aggregate_facets([failed], [])
  assert agg.total_sessions == 0
  assert agg.failed_sessions == 1
  assert agg.avg_effectiveness == 0.0
  assert agg.success_rate == 0.0
  assert agg.outcome_distribution == {}


@pytest.mark.asyncio
async def test_batch_evaluator_surfaces_ai_generate_status(caplog):
  mock_job = MagicMock()
  mock_job.result.return_value = [
      {
          "session_id": "s-ok",
          "task_completion": 8,
          "efficiency": 7,
          "tool_usage": 9,
          "status": "",
      },
      {
          "session_id": "s-fail",
          "task_completion": None,
          "efficiency": None,
          "tool_usage": None,
          "status": "Quota exceeded",
      },
  ]
  mock_client = MagicMock()
  mock_client.query.return_value = mock_job

  evaluator = BatchEvaluator(
      client=mock_client,
      project_id="proj",
      dataset_id="ds",
      table_id="tbl",
  )

  with caplog.at_level(logging.WARNING):
    results = await evaluator.evaluate_recent_sessions(days=1, limit=10)

  assert len(results) == 2
  assert results[0].session_id == "s-ok"
  assert results[0].error is None
  assert results[0].task_completion == pytest.approx(0.8)

  assert results[1].session_id == "s-fail"
  assert results[1].error is not None
  assert "Quota exceeded" in results[1].error
  assert "Failed to parse evaluation" not in results[1].error
  assert any("s-fail" in rec.message for rec in caplog.records)
