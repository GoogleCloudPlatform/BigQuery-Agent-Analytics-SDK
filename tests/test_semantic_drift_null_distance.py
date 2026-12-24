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

"""Semantic drift with a failed embedding (NULL cosine distance)."""

import asyncio
import logging
import re
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics import feedback
from bigquery_agent_analytics.feedback import _semantic_drift
from bigquery_agent_analytics.feedback import compute_drift

_TEMPLATES = [
    feedback._AI_EMBED_SEMANTIC_DRIFT_QUERY,
    feedback._LEGACY_SEMANTIC_DRIFT_QUERY,
]
_MODELS = ["gemini-embedding-001", "p.d.embedding_model"]


def _job(rows):
  job = MagicMock()
  job.result.return_value = rows
  return job


def _drift_rows():
  # With NULLS LAST, g2 only keeps a NULL distance when no production
  # question had a usable distance to it, e.g. g2's own embedding failed.
  return [
      {"golden_question": "g1", "closest_production": "p1", "distance": 0.1},
      {"golden_question": "g2", "closest_production": "p2", "distance": None},
  ]


def _run_semantic(rows, embedding_model, golden=("g1", "g2")):
  bq = MagicMock()
  bq.query.return_value = _job(rows)
  return asyncio.run(
      _semantic_drift(
          bq_client=bq,
          project_id="p",
          dataset_id="d",
          table_id="agent_events",
          golden_table="golden",
          where_clause="1=1",
          query_params=[],
          embedding_model=embedding_model,
          golden_questions=list(golden),
          prod_questions=["p1", "p2"],
          similarity_threshold=0.3,
      )
  )


def _run_compute_drift(
    drift_rows, embedding_model, golden_rows=None, prod_rows=None
):
  if golden_rows is None:
    golden_rows = [{"question": "g1"}, {"question": "g2"}]
  if prod_rows is None:
    prod_rows = [{"question": "p1"}, {"question": "p2"}]
  bq = MagicMock()
  bq.query.side_effect = [
      _job(golden_rows),
      _job(prod_rows),
      _job(drift_rows),
  ]
  return asyncio.run(
      compute_drift(
          bq_client=bq,
          project_id="p",
          dataset_id="d",
          table_id="agent_events",
          golden_table="golden",
          where_clause="1=1",
          query_params=[],
          embedding_model=embedding_model,
      )
  )


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_null_distance_counts_as_uncovered(embedding_model, caplog):
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_semantic(_drift_rows(), embedding_model)

  assert report.covered_questions == ["g1"]
  assert report.uncovered_questions == ["g2"]
  assert report.coverage_percentage == 50.0
  assert report.details["method"] == "semantic_embedding"
  assert report.details["null_distance_count"] == 1
  assert "NULL cosine distance" in caplog.text
  g2_match = report.details["semantic_matches"][1]
  assert g2_match["closest_production"] is None
  assert g2_match["cosine_distance"] is None


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_exact_match_distance_zero_is_covered(embedding_model, caplog):
  rows = [
      {"golden_question": "g1", "closest_production": "g1", "distance": 0.0},
      {"golden_question": "g2", "closest_production": "p2", "distance": 0.9},
  ]
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_semantic(rows, embedding_model)

  assert report.covered_questions == ["g1"]
  assert report.uncovered_questions == ["g2"]
  assert report.details["null_distance_count"] == 0
  assert "NULL cosine distance" not in caplog.text


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_all_null_distances_raise(embedding_model):
  rows = [
      {"golden_question": "g1", "closest_production": "p1", "distance": None},
      {"golden_question": "g2", "closest_production": "p2", "distance": None},
  ]
  with pytest.raises(RuntimeError, match="NULL"):
    _run_semantic(rows, embedding_model)


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_compute_drift_keeps_semantic_method_with_a_null_distance(
    embedding_model,
):
  report = _run_compute_drift(_drift_rows(), embedding_model)

  # Before, the NULL distance raised TypeError and the whole report
  # fell back to keyword overlap, dropping g1's semantic match.
  assert report.details["method"] == "semantic_embedding"
  assert report.covered_questions == ["g1"]


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_compute_drift_falls_back_when_every_embedding_failed(
    embedding_model, caplog
):
  rows = [
      {"golden_question": "g1", "closest_production": "p1", "distance": None},
      {"golden_question": "g2", "closest_production": "p2", "distance": None},
  ]
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_compute_drift(rows, embedding_model)

  # A total embedding failure says nothing about coverage, so it must
  # not report 0% semantic coverage; it falls back with a warning.
  assert report.details["method"] == "keyword_overlap"
  assert "falling back to keyword matching" in caplog.text
  assert "distances are NULL" in caplog.text


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_all_null_distances_raise_with_duplicate_golden_questions(
    embedding_model,
):
  # The drift query returns one row per distinct golden question, so the
  # all-NULL check must compare against the rows, not the raw golden list.
  rows = [
      {"golden_question": "g1", "closest_production": "p1", "distance": None},
      {"golden_question": "g2", "closest_production": "p2", "distance": None},
  ]
  with pytest.raises(RuntimeError, match="distances are NULL"):
    _run_semantic(rows, embedding_model, golden=("g1", "g1", "g2"))


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_empty_drift_result_does_not_raise(embedding_model, caplog):
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_semantic([], embedding_model)

  assert report.details["method"] == "semantic_embedding"
  assert report.uncovered_questions == ["g1", "g2"]
  assert report.details["null_distance_count"] == 0
  assert report.details["failed_production_embedding_count"] == 0
  assert caplog.text == ""


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_failed_production_embeddings_are_reported(embedding_model, caplog):
  # p1 survived and is far from every golden question; the other
  # production embeddings failed. That must not pass as plain drift.
  rows = [
      {
          "golden_question": "g1",
          "closest_production": "p1",
          "distance": 0.95,
          "failed_production_embeddings": 3,
      },
      {
          "golden_question": "g2",
          "closest_production": "p1",
          "distance": 0.95,
          "failed_production_embeddings": 3,
      },
  ]
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_semantic(rows, embedding_model)

  assert report.details["method"] == "semantic_embedding"
  assert report.coverage_percentage == 0.0
  assert report.details["null_distance_count"] == 0
  assert report.details["failed_production_embedding_count"] == 3
  assert "Skipped 3 production row(s)" in caplog.text


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_no_failed_production_embeddings_no_warning(embedding_model, caplog):
  rows = [
      {
          "golden_question": "g1",
          "closest_production": "p1",
          "distance": 0.1,
          "failed_production_embeddings": 0,
      },
  ]
  with caplog.at_level(logging.WARNING, logger=feedback.logger.name):
    report = _run_semantic(rows, embedding_model, golden=("g1",))

  assert report.details["failed_production_embedding_count"] == 0
  assert "production row(s)" not in caplog.text


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_compute_drift_skips_whitespace_only_golden_rows(embedding_model):
  # The drift SQL skips blank golden questions; the Python loader must
  # too, or "   " lands in uncovered_questions and lowers coverage.
  rows = [
      {"golden_question": "g1", "closest_production": "p1", "distance": 0.1},
  ]
  report = _run_compute_drift(
      rows,
      embedding_model,
      golden_rows=[{"question": "g1"}, {"question": "   "}],
  )

  assert report.details["method"] == "semantic_embedding"
  assert report.uncovered_questions == []
  assert report.coverage_percentage == 100.0


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_compute_drift_skips_whitespace_only_production_rows(embedding_model):
  # The production query skips blank text; the Python loader does too,
  # so "   " never counts as a production question or a new question.
  rows = [
      {"golden_question": "g1", "closest_production": "p1", "distance": 0.1},
      {"golden_question": "g2", "closest_production": "p2", "distance": 0.2},
  ]
  report = _run_compute_drift(
      rows,
      embedding_model,
      golden_rows=[{"question": "g1"}, {"question": "g2"}],
      prod_rows=[
          {"question": "p1"},
          {"question": "   "},
          {"question": "p2"},
          {"question": ""},
      ],
  )

  assert report.details["method"] == "semantic_embedding"
  assert report.total_production == 2
  assert report.details["raw_production_count"] == 2
  assert all(q.strip() for q in report.new_questions)


def _squash(sql):
  return re.sub(r"\s+", " ", sql)


@pytest.mark.parametrize("template", _TEMPLATES)
def test_closest_match_prefers_a_real_distance_over_null(template):
  # BigQuery sorts NULL first in ASC order, so without NULLS LAST one
  # failed production embedding becomes every golden question's
  # "closest" match, and the final ordering puts NULL rows first.
  sql = _squash(template)
  window = re.search(r"QUALIFY ROW_NUMBER\(\) OVER \((.*?)\) = 1", sql)
  assert window is not None
  assert re.search(
      r"ORDER BY distance (ASC )?NULLS LAST", window.group(1), re.I
  )
  tail = sql[window.end() :]
  assert re.search(r"ORDER BY distance (ASC )?NULLS LAST", tail, re.I)


@pytest.mark.parametrize("template", _TEMPLATES)
def test_golden_cte_skips_blank_and_duplicate_questions(template):
  # Matches the Python golden loader, which drops blank questions, so a
  # blank row can't fail AI.EMBED or show up as an uncovered "". DISTINCT
  # keeps a duplicated golden row from doubling its partition below.
  golden_cte = _squash(template).split("production AS")[0]
  assert "WHERE question IS NOT NULL AND TRIM(question) != ''" in golden_cte
  assert "SELECT DISTINCT question" in golden_cte


@pytest.mark.parametrize("template", _TEMPLATES)
def test_production_cte_skips_blank_text(template):
  sql = _squash(template)
  production_cte = sql.split("production AS")[1].split("SELECT g.question")[0]
  assert re.search(
      r"TRIM\(JSON_EXTRACT_SCALAR\(content, '\$\.text_summary'\)\) != ''",
      production_cte,
  )


@pytest.mark.parametrize("template", _TEMPLATES)
def test_failed_production_embeddings_counted_before_qualify(template):
  # The count has to be a window over the whole golden partition, taken
  # before QUALIFY keeps only the closest row.
  sql = _squash(template)
  count = re.search(
      r"COUNTIF\( ?p\.embedding IS NULL OR ARRAY_LENGTH\(p\.embedding\) = 0"
      r" ?\) OVER \(PARTITION BY g\.question\)"
      r" AS failed_production_embeddings",
      sql,
  )
  assert count is not None
  assert count.end() < sql.index("QUALIFY")


@pytest.mark.parametrize("template", _TEMPLATES)
def test_distance_skips_empty_embeddings(template):
  # An empty or mismatched embedding makes ML.DISTANCE fail, so both
  # queries give that pair a NULL distance instead.
  sql = _squash(template)
  assert re.search(
      r"IF\( ?ARRAY_LENGTH\(g\.embedding\) > 0"
      r" AND ARRAY_LENGTH\(g\.embedding\) = ARRAY_LENGTH\(p\.embedding\),"
      r" ML\.DISTANCE\(g\.embedding, p\.embedding, 'COSINE'\), NULL ?\)"
      r" AS distance",
      sql,
  )


def test_production_questions_query_skips_blank_text():
  sql = _squash(feedback._PRODUCTION_QUESTIONS_QUERY)
  assert "TRIM(JSON_EXTRACT_SCALAR(content, '$.text_summary')) != ''" in sql


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_case_variants_with_a_null_distance_count_once(embedding_model, caplog):
  # SELECT DISTINCT keeps "Revenue?" and "revenue? " as two rows. One
  # spelling matched and the other failed to embed; the question must
  # count once, as covered, and never as both covered and uncovered.
  rows = [
      {
          "golden_question": "Revenue?",
          "closest_production": "p1",
          "distance": 0.1,
      },
      {
          "golden_question": "revenue? ",
          "closest_production": "p2",
          "distance": None,
      },
      {
          "golden_question": "Users?",
          "closest_production": "p2",
          "distance": None,
      },
  ]
  with caplog.at_level(logging.WARNING):
    report = _run_semantic(
        rows, embedding_model, golden=("Revenue?", "revenue? ", "Users?")
    )
  assert report.total_golden == 2
  assert report.covered_questions == ["Revenue?"]
  assert report.uncovered_questions == ["Users?"]
  assert report.coverage_percentage == pytest.approx(50.0)
  assert report.details["null_distance_count"] == 1
  assert len(report.details["semantic_matches"]) == 2


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_case_variants_keep_the_closest_distance(embedding_model):
  rows = [
      {
          "golden_question": "Revenue?",
          "closest_production": "p1",
          "distance": 0.8,
      },
      {
          "golden_question": "REVENUE?",
          "closest_production": "p2",
          "distance": 0.2,
      },
  ]
  report = _run_semantic(rows, embedding_model, golden=("Revenue?", "REVENUE?"))
  assert report.total_golden == 1
  assert report.covered_questions == ["Revenue?"]
  assert report.uncovered_questions == []
  assert report.coverage_percentage == pytest.approx(100.0)
  (match,) = report.details["semantic_matches"]
  assert match["closest_production"] == "p2"
  assert match["cosine_distance"] == 0.2


@pytest.mark.parametrize("embedding_model", _MODELS)
def test_case_variants_that_all_failed_still_fall_back(embedding_model):
  rows = [
      {
          "golden_question": "Revenue?",
          "closest_production": "p1",
          "distance": None,
      },
      {
          "golden_question": "revenue?",
          "closest_production": "p1",
          "distance": None,
      },
  ]
  with pytest.raises(RuntimeError, match="distances are NULL"):
    _run_semantic(rows, embedding_model, golden=("Revenue?", "revenue?"))
