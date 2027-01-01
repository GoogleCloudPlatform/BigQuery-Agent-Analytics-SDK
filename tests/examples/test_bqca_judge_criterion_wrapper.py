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

"""The customer notebook's LLMAsJudge._judge_criterion wrapper, offline.

Customers keep their own copies of the notebook, so the SDK has to keep
accepting the two values the wrapper returns.
"""

import ast
import contextvars
import inspect
import json
import math
from pathlib import Path
import re
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics.evaluators import LLMAsJudge

_NOTEBOOK = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "bqca_prompt_response_logging_customer_notebook.ipynb"
)


def _code_cell(marker):
  notebook = json.loads(_NOTEBOOK.read_text(encoding="utf-8"))
  return next(
      "".join(c["source"])
      for c in notebook["cells"]
      if c["cell_type"] == "code" and marker in "".join(c["source"])
  )


def _assigned_name(node):
  if isinstance(node, ast.Assign) and len(node.targets) == 1:
    return getattr(node.targets[0], "id", None)
  return None


@pytest.fixture
def notebook_wrapper(monkeypatch):
  """Installs the notebook's wrapper; monkeypatch restores the SDK method."""
  monkeypatch.setattr(
      LLMAsJudge, "_judge_criterion", LLMAsJudge._judge_criterion
  )
  # Only load the score tags and the wrapper. The rest of these cells
  # need BigQuery.
  tags = ast.parse(_code_cell("class _ErroredJudgeScore"))
  tags.body = [
      node
      for node in tags.body
      if getattr(node, "name", None)
      in ("_ValidatedJudgeScore", "_ErroredJudgeScore")
      or _assigned_name(node) == "_BQCA_JUDGE_STATE"
  ]
  wrapper = ast.parse(_code_cell("async def _bqca_judge_criterion("))
  wrapper.body = [
      node
      for node in wrapper.body
      if getattr(node, "name", None) == "_judge_error_result"
      or _assigned_name(node) == "_JUDGE_CRITERION_PARAMS"
      or (
          isinstance(node, ast.If)
          and "_bqca_judge_criterion" in ast.unparse(node)
          and "evaluate_session" not in ast.unparse(node.test)
      )
  ]
  ns = {
      "contextvars": contextvars,
      "inspect": inspect,
      "math": math,
      "re": re,
      "LLMAsJudge": LLMAsJudge,
      "_sdk_evaluators_mod": evaluators,
  }
  exec(compile(tags, str(_NOTEBOOK), "exec"), ns)
  exec(compile(wrapper, str(_NOTEBOOK), "exec"), ns)
  assert getattr(LLMAsJudge._judge_criterion, "_bqca_wrapped", False)
  return ns


def _client(text=None, error=None):
  client = MagicMock()
  if error is not None:
    client.aio.models.generate_content = AsyncMock(side_effect=error)
  else:
    client.aio.models.generate_content = AsyncMock(
        return_value=MagicMock(text=text, candidates=[])
    )
  return client


async def _evaluate(client, threshold=0.5):
  judge = LLMAsJudge.correctness(threshold=threshold)
  with patch("google.genai.Client", return_value=client):
    return await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )


@pytest.mark.asyncio
async def test_notebook_wrapper_scores_a_valid_reply(notebook_wrapper):
  score = await _evaluate(
      _client('{"correctness": 9, "justification": "Right."}')
  )

  assert score.scores == {"correctness": 0.9}
  assert score.passed is True
  assert score.llm_feedback == "correctness: Right."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client",
    [
        _client("No score here."),
        _client('{"correctness": 11}'),
        _client(error=RuntimeError("503 Service Unavailable")),
    ],
    ids=["malformed", "out-of-range", "call-raises"],
)
async def test_notebook_wrapper_reports_judge_errors(notebook_wrapper, client):
  score = await _evaluate(client)

  # The wrapper records its errors as a tagged 0.0 with JUDGE_ERROR
  # feedback; the notebook's own evaluate_session wrapper reads those.
  assert score.scores == {"correctness": 0.0}
  assert score.passed is False
  assert score.llm_feedback.startswith("correctness: JUDGE_ERROR: ")
