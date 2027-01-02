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

"""``Client.insights`` overlaps its Gemini API calls, five at a time."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

from bigquery_agent_analytics import Client
from bigquery_agent_analytics.insights import ANALYSIS_PROMPTS

_SESSIONS = [f"s{i}" for i in range(12)]


def _bq_client():
  """Finds 12 sessions; both BigQuery facet queries fail."""

  def query(sql, job_config=None):
    if "AI.GENERATE(" in sql or "ML.GENERATE_TEXT(" in sql:
      raise RuntimeError("unavailable")
    return SimpleNamespace(
        result=lambda: [
            {"session_id": s, "transcript": f"<{s}>"} for s in _SESSIONS
        ]
    )

  return SimpleNamespace(query=query)


class _Gemini:
  """Answers later calls first, and counts the calls in flight."""

  def __init__(self):
    self.in_flight = 0
    self.calls = []  # (step, calls in flight when it started)

  async def generate_content(self, *, model, contents, config):
    self.in_flight += 1
    if "\n\nTranscript:\n" in contents:
      step, text = "facets", json.dumps({"summary": contents[-5:]})
    elif contents.startswith("You are writing an executive summary"):
      step, text = "summary", contents
    else:
      step, text = "analysis", contents
      if contents.startswith("Analyze how users interact"):
        text = None
    self.calls.append((step, self.in_flight))
    for _ in range(100 - len(self.calls)):
      await asyncio.sleep(0)
    self.in_flight -= 1
    if "<s3>" in contents:
      raise RuntimeError("quota")
    return SimpleNamespace(text=text, candidates=[])


def test_calls_overlap_and_results_keep_their_order():
  gemini = _Gemini()
  client = Client(
      project_id="p",
      dataset_id="d",
      verify_schema=False,
      bq_client=_bq_client(),
  )
  genai_client = MagicMock()
  genai_client.aio.models = gemini
  with patch("google.genai.Client", return_value=genai_client):
    report = client.insights()

  most = {}
  for step, in_flight in gemini.calls:
    most[step] = max(most.get(step, 0), in_flight)
  assert most == {"facets": 5, "analysis": 5, "summary": 1}
  # The steps themselves still run one after the other.
  steps = [step for step, _ in gemini.calls]
  assert steps == ["facets"] * 12 + ["analysis"] * 7 + ["summary"]

  # Each reply lands on its own session or section, and one failed or
  # empty reply leaves the others alone.
  assert [f.session_id for f in report.session_facets] == _SESSIONS
  assert [f.summary.strip("\n<>") for f in report.session_facets] == [
      "" if s == "s3" else s for s in _SESSIONS
  ]
  prompts = list(ANALYSIS_PROMPTS.values())
  assert [s.title for s in report.analysis_sections] == [
      p["title"] for p in prompts
  ]
  for section, prompt in zip(report.analysis_sections, prompts):
    if section.title == "Interaction Patterns":
      assert section.content.startswith("Analysis unavailable")
    else:
      assert section.content.startswith(prompt["prompt"].split("{")[0])
    # The summary reads every finished section.
    assert section.content in report.executive_summary
