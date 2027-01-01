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

"""Offline coverage for the customer notebook's judge score tables."""

import ast
import json
from pathlib import Path

import pytest

from bigquery_agent_analytics import evaluators

_NOTEBOOK = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "bqca_prompt_response_logging_customer_notebook.ipynb"
)


@pytest.fixture(scope="module")
def score_frame():
  # Only load the display helpers. The rest of their cell runs BigQuery.
  notebook = json.loads(_NOTEBOOK.read_text(encoding="utf-8"))
  cells = (
      "".join(c["source"])
      for c in notebook["cells"]
      if c["cell_type"] == "code"
  )
  tree = ast.parse(next(cell for cell in cells if "def score_frame(" in cell))
  names = {
      "score_frame",
      "_judge_error_keys",
      "_mark_warehouse_numeric_scores_validated",
      "_ValidatedJudgeScore",
  }
  tree.body = [
      node for node in tree.body if getattr(node, "name", None) in names
  ]
  ns = {
      "pd": pytest.importorskip("pandas"),
      "PERSONA_BY_SESSION": {"bad": "support"},
  }
  exec(compile(tree, str(_NOTEBOOK), "exec"), ns)
  return ns["score_frame"]


@pytest.mark.parametrize("mixed", [True, False], ids=["mixed", "all_errors"])
def test_score_frame_keeps_unevaluated_sessions_for_triage(score_frame, mixed):
  scored = (
      [evaluators.SessionScore(session_id="ok", scores={"sentiment": 0.9})]
      if mixed
      else []
  )
  report = evaluators.EvaluationReport(
      dataset="test",
      evaluator_name="sentiment",
      session_scores=scored,
      total_sessions=len(scored),
      passed_sessions=len(scored),
      details={
          "execution_mode": "ai_generate",
          "unevaluated_sessions": {"bad": ["sentiment"]},
          "inference_errors": 1,
      },
  )

  frame = score_frame(report).set_index("session_id")

  assert frame.passed.dtype == bool
  assert frame[~frame.passed].index.tolist() == ["bad"]
  assert frame.loc["bad", "persona"] == "support"
  assert frame.loc["bad", "feedback"].strip()
  if mixed:
    assert frame.loc["ok", "sentiment"] == 0.9
  # The notebook fills a missing metric column when every judge call fails.
  sentiment = frame.reindex(columns=["sentiment"])["sentiment"]
  assert sentiment[sentiment.isna()].index.tolist() == ["bad"]
  assert report.session_scores == scored
