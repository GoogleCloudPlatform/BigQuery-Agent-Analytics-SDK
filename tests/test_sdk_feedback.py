# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the SDK feedback module."""

import asyncio
import contextlib
import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.feedback import _AI_EMBED_SEMANTIC_DRIFT_QUERY
from bigquery_agent_analytics.feedback import _AI_GENERATE_SEMANTIC_GROUPING_QUERY
from bigquery_agent_analytics.feedback import _FREQUENTLY_ASKED_QUERY
from bigquery_agent_analytics.feedback import _FREQUENTLY_UNANSWERED_QUERY
from bigquery_agent_analytics.feedback import _LEGACY_SEMANTIC_DRIFT_QUERY
from bigquery_agent_analytics.feedback import _LEGACY_SEMANTIC_GROUPING_QUERY
from bigquery_agent_analytics.feedback import _PRODUCTION_QUESTIONS_QUERY
from bigquery_agent_analytics.feedback import AnalysisConfig
from bigquery_agent_analytics.feedback import compute_drift
from bigquery_agent_analytics.feedback import DriftReport
from bigquery_agent_analytics.feedback import QuestionCategory
from bigquery_agent_analytics.feedback import QuestionDistribution


class TestDriftReport:
  """Tests for DriftReport class."""

  def test_basic_report(self):
    report = DriftReport(
        coverage_percentage=75.0,
        total_golden=20,
        total_production=100,
        covered_questions=["q1", "q2", "q3"],
        uncovered_questions=["q4"],
        new_questions=["new1", "new2"],
    )

    assert report.coverage_percentage == 75.0
    assert report.total_golden == 20
    assert len(report.covered_questions) == 3
    assert len(report.uncovered_questions) == 1
    assert len(report.new_questions) == 2

  def test_summary(self):
    report = DriftReport(
        coverage_percentage=80.0,
        total_golden=10,
        total_production=50,
        covered_questions=["a"] * 8,
        uncovered_questions=["b"] * 2,
        new_questions=["c"] * 5,
    )
    text = report.summary()
    assert "80.0%" in text
    assert "10" in text
    assert "50" in text

  def test_zero_coverage(self):
    report = DriftReport(
        coverage_percentage=0.0,
        total_golden=5,
        total_production=0,
    )
    assert report.coverage_percentage == 0.0


class TestQuestionDistribution:
  """Tests for QuestionDistribution class."""

  def test_basic_distribution(self):
    dist = QuestionDistribution(
        total_questions=100,
        categories=[
            QuestionCategory(
                name="Technical",
                count=60,
                percentage=60.0,
                examples=["How to deploy?"],
            ),
            QuestionCategory(
                name="Billing",
                count=40,
                percentage=40.0,
                examples=["What is the cost?"],
            ),
        ],
    )
    assert dist.total_questions == 100
    assert len(dist.categories) == 2

  def test_summary(self):
    dist = QuestionDistribution(
        total_questions=50,
        categories=[
            QuestionCategory(
                name="FAQ",
                count=30,
                percentage=60.0,
            ),
            QuestionCategory(
                name="Bug",
                count=20,
                percentage=40.0,
            ),
        ],
    )
    text = dist.summary()
    assert "50" in text
    assert "FAQ" in text
    assert "Bug" in text

  def test_empty_distribution(self):
    dist = QuestionDistribution()
    assert dist.total_questions == 0
    assert dist.categories == []


class TestAnalysisConfig:
  """Tests for AnalysisConfig class."""

  def test_defaults(self):
    config = AnalysisConfig()
    assert config.mode == "auto_group_using_semantics"
    assert config.custom_categories is None
    assert config.top_k == 20

  def test_custom_mode(self):
    config = AnalysisConfig(
        mode="custom",
        custom_categories=[
            "Onboarding",
            "PTO",
            "Salary",
        ],
        top_k=10,
    )
    assert config.mode == "custom"
    assert len(config.custom_categories) == 3
    assert config.top_k == 10

  def test_frequently_asked_mode(self):
    config = AnalysisConfig(mode="frequently_asked")
    assert config.mode == "frequently_asked"

  def test_frequently_unanswered_mode(self):
    config = AnalysisConfig(mode="frequently_unanswered")
    assert config.mode == "frequently_unanswered"


class TestAIGenerateSemanticGroupingQuery:
  """Tests for the AI.GENERATE semantic grouping template."""

  def test_contains_ai_generate(self):
    assert "AI.GENERATE" in _AI_GENERATE_SEMANTIC_GROUPING_QUERY

  def test_contains_output_schema(self):
    assert "output_schema" in _AI_GENERATE_SEMANTIC_GROUPING_QUERY

  def test_contains_endpoint_placeholder(self):
    assert "{endpoint}" in _AI_GENERATE_SEMANTIC_GROUPING_QUERY

  def test_contains_category_string(self):
    assert "category STRING" in _AI_GENERATE_SEMANTIC_GROUPING_QUERY

  def test_does_not_contain_ml_generate_text(self):
    assert "ML.GENERATE_TEXT" not in _AI_GENERATE_SEMANTIC_GROUPING_QUERY


class TestLimitKeepsTheLatestQuestions:
  """``limit`` keeps the most recent questions, the same ones on every run."""

  @pytest.mark.parametrize(
      "query",
      [
          _PRODUCTION_QUESTIONS_QUERY,
          _AI_EMBED_SEMANTIC_DRIFT_QUERY,
          _LEGACY_SEMANTIC_DRIFT_QUERY,
          _AI_GENERATE_SEMANTIC_GROUPING_QUERY,
          _LEGACY_SEMANTIC_GROUPING_QUERY,
      ],
      ids=[
          "production_questions",
          "ai_embed_drift",
          "ml_generate_embedding_drift",
          "ai_generate_grouping",
          "ml_generate_text_grouping",
      ],
  )
  def test_latest_first_with_fixed_tiebreakers(self, query):
    before_limit, _ = query.split("LIMIT @trace_limit")
    assert before_limit.rstrip().endswith(
        "ORDER BY timestamp DESC, session_id, question"
    )

  def test_ai_embed_runs_on_the_limited_rows(self):
    # The sort needs every matching row; the embedding call must not.
    production = _AI_EMBED_SEMANTIC_DRIFT_QUERY.split("production AS (")[1]
    assert "FROM (" in production
    embed, limited = production.split("FROM (", 1)
    assert "AI.EMBED(" in embed
    assert "AI.EMBED(" not in limited
    assert "LIMIT @trace_limit" in limited

  def test_drift_compares_the_latest_questions(self):
    with contextlib.closing(
        sqlite3.connect(":memory:", check_same_thread=False)
    ) as db:
      db.row_factory = sqlite3.Row
      db.create_function(
          "JSON_EXTRACT_SCALAR",
          2,
          lambda doc, path: json.loads(doc).get(path.removeprefix("$.")),
      )
      db.execute(
          "CREATE TABLE `p.d.agent_events`"
          " (session_id, event_type, content, timestamp)"
      )
      db.execute("CREATE TABLE `p.d.golden` (question)")
      db.execute("INSERT INTO `p.d.golden` VALUES ('newest')")
      db.executemany(
          "INSERT INTO `p.d.agent_events`"
          " VALUES (?, 'USER_MESSAGE_RECEIVED', ?, ?)",
          [
              ("s1", json.dumps({"text_summary": "oldest"}), 1),
              # Same timestamp: session_id, then the text, decides which one
              # is kept.
              ("s4", json.dumps({"text_summary": "tie, dropped"}), 2),
              ("s3", json.dumps({"text_summary": "tie, same session"}), 2),
              ("s3", json.dumps({"text_summary": "tie, kept"}), 2),
              ("s2", json.dumps({"text_summary": "newest"}), 3),
          ],
      )

      def query(sql, job_config=None):
        job = MagicMock()
        params = {"trace_limit": 2} if "@trace_limit" in sql else {}
        job.result.return_value = [dict(r) for r in db.execute(sql, params)]
        return job

      report = asyncio.run(
          compute_drift(
              bq_client=MagicMock(query=query),
              project_id="p",
              dataset_id="d",
              table_id="agent_events",
              golden_table="golden",
              where_clause="1=1",
              query_params=[],
          )
      )

    assert report.covered_questions == ["newest"]
    assert report.new_questions == ["tie, kept"]


class TestTopKKeepsTheSameQuestions:
  """Questions with the same count make the ``top_k`` cut in a fixed order."""

  @pytest.mark.parametrize(
      "query, order_by",
      [
          (_FREQUENTLY_ASKED_QUERY, "ORDER BY frequency DESC, question"),
          (
              _FREQUENTLY_UNANSWERED_QUERY,
              "ORDER BY frequency DESC, u.question",
          ),
      ],
      ids=["frequently_asked", "frequently_unanswered"],
  )
  def test_question_text_breaks_ties(self, query, order_by):
    before_limit, _ = query.split("LIMIT @top_k")
    assert before_limit.rstrip().endswith(order_by)
