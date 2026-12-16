"""Regression tests for failed AI.GENERATE row accounting (issue #848)."""

import asyncio
import logging
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.ai_ml_integration import BatchEvaluator
from bigquery_agent_analytics.feedback import _AI_GENERATE_SEMANTIC_GROUPING_QUERY
from bigquery_agent_analytics.feedback import _run_grouping_query
from bigquery_agent_analytics.feedback import QuestionDistribution
from bigquery_agent_analytics.insights import aggregate_facets
from bigquery_agent_analytics.insights import ANALYSIS_PROMPTS
from bigquery_agent_analytics.insights import build_analysis_context
from bigquery_agent_analytics.insights import InsightsReport
from bigquery_agent_analytics.insights import parse_facet_from_ai_generate_row
from bigquery_agent_analytics.insights import SessionFacet
from bigquery_agent_analytics.insights import SessionMetadata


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


def _mixed_population_insights(facet_errors):
  facets = [
      SessionFacet(session_id=f"s{i}", extraction_error=err)
      for i, err in enumerate(facet_errors)
  ]
  metadata = [
      SessionMetadata(
          session_id=f"s{i}", tools_used=["search"], has_error=i == 0
      )
      for i in range(len(facet_errors))
  ]
  agg = aggregate_facets(facets, metadata)
  return facets, metadata, agg


@pytest.mark.parametrize(
    "facet_errors,scored",
    [([None, None, "Quota exceeded"], 2), (["Quota exceeded"] * 3, 0)],
)
def test_metadata_prompts_count_all_sessions(facet_errors, scored):
  facets, metadata, agg = _mixed_population_insights(facet_errors)
  ctx = build_analysis_context(agg, facets, metadata)
  assert agg.top_tools == [("search", 3)]
  for section in ("tool_usage", "interaction_patterns"):
    prompt = ANALYSIS_PROMPTS[section]["prompt"].format(**ctx)
    assert "essions: 3\n" in prompt, section
  task_prompt = ANALYSIS_PROMPTS["task_areas"]["prompt"].format(**ctx)
  assert f"from {scored} agent conversation" in task_prompt
  trends_prompt = ANALYSIS_PROMPTS["trends"]["prompt"].format(**ctx)
  excluded = len(facet_errors) - scored
  assert (
      f"Total sessions: {scored} (plus {excluded} excluded: facet extraction"
      " failed; error rate and latency include them)\n" in trends_prompt
  )


def test_insights_summary_shows_failed_sessions():
  _, _, agg = _mixed_population_insights([None, None, "Quota exceeded"])
  summary = InsightsReport(aggregated=agg).summary()
  assert "Sessions analyzed: 2\n" in summary
  assert "Sessions excluded (facet extraction failed): 1\n" in summary

  _, _, clean = _mixed_population_insights([None, None, None])
  assert "excluded" not in InsightsReport(aggregated=clean).summary()


def test_question_summary_shows_failed_questions():
  dist = QuestionDistribution(total_questions=2, failed_questions=1)
  assert "Questions excluded (AI.GENERATE failed): 1\n" in dist.summary()
  assert "excluded" not in QuestionDistribution(total_questions=2).summary()


@pytest.mark.asyncio
async def test_batch_evaluator_warning_escapes_newlines(caplog):
  mock_job = MagicMock()
  mock_job.result.return_value = [
      {"session_id": "s-1\nforged", "status": "Quota exceeded\nretry later"}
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
    await evaluator.evaluate_recent_sessions(days=1, limit=10)

  messages = [
      r.getMessage()
      for r in caplog.records
      if "AI.GENERATE evaluation failed" in r.getMessage()
  ]
  assert len(messages) == 1
  assert "\n" not in messages[0]
  assert "forged" in messages[0] and "retry later" in messages[0]
