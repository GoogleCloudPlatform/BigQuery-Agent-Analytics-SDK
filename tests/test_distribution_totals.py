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
"""Question totals and percentages count every question, not only the top_k.

``Client.deep_analysis`` runs here against SQLite, with the BigQuery
functions that the two frequency queries call registered as Python
functions.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from bigquery_agent_analytics.client import Client
from bigquery_agent_analytics.feedback import AnalysisConfig


def _json_extract_scalar(document, path):
  value = json.loads(document).get(path.removeprefix("$."))
  return value if isinstance(value, str) else None


class _SQLiteBigQuery:
  """Runs the client's queries over one ``p.d.agent_events`` table."""

  location = "US"

  def __init__(self, questions):
    self._db = sqlite3.connect(":memory:", check_same_thread=False)
    self._db.row_factory = sqlite3.Row
    self._db.create_function("JSON_EXTRACT_SCALAR", 2, _json_extract_scalar)
    self._db.create_function("ENDS_WITH", 2, lambda s, end: s.endswith(end))
    self._db.execute(
        "CREATE TABLE `p.d.agent_events`"
        " (session_id, event_type, content, status, error_message)"
    )
    for n, question in enumerate(questions):
      self._db.executemany(
          "INSERT INTO `p.d.agent_events` VALUES (?, ?, ?, ?, ?)",
          [
              (
                  f"s{n}",
                  "USER_MESSAGE_RECEIVED",
                  json.dumps({"text_summary": question}),
                  "OK",
                  None,
              ),
              (f"s{n}", "TOOL_ERROR", "{}", "ERROR", "timed out"),
          ],
      )

  def query(self, sql, job_config=None):
    parameters = {p.name: p.value for p in job_config.query_parameters}
    rows = [dict(row) for row in self._db.execute(sql, parameters)]
    job = MagicMock()
    job.result.return_value = rows
    return job


def _distribution(questions, mode, top_k):
  client = Client(
      project_id="p",
      dataset_id="d",
      verify_schema=False,
      bq_client=_SQLiteBigQuery(questions),
  )
  return client.deep_analysis(
      configuration=AnalysisConfig(mode=mode, top_k=top_k)
  )


@pytest.mark.parametrize("mode", ["frequently_asked", "frequently_unanswered"])
def test_totals_and_percentages_cover_questions_outside_the_top_k(mode):
  # 10 questions: two frequent ones, and five asked once.
  questions = (
      ["Where is my order?"] * 3
      + ["How do I get a refund?"] * 2
      + [f"One-off question {n}" for n in range(5)]
  )

  report = _distribution(questions, mode, top_k=2)

  assert [(c.name, c.count, c.percentage) for c in report.categories] == [
      ("Where is my order?", 3, 30.0),
      ("How do I get a refund?", 2, 20.0),
  ]
  assert report.total_questions == 10


@pytest.mark.parametrize("mode", ["frequently_asked", "frequently_unanswered"])
def test_no_questions(mode):
  report = _distribution([], mode, top_k=2)

  assert report.total_questions == 0
  assert report.categories == []
