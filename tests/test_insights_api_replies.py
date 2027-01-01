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

"""Empty, cut-off and early-stopped replies on the insights API fallbacks.

``extract_facets_via_api``, ``run_analysis_prompt`` and
``generate_executive_summary`` call the Gemini API directly. A reply with
no text (``response.text`` is ``None``, for example when thinking used up
the output cap) must be reported as such, not as a ``None.strip()``
failure.
"""

import logging
import string
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from google.genai import types
import pytest

from bigquery_agent_analytics import _genai_reply
from bigquery_agent_analytics import insights
from bigquery_agent_analytics.insights import ANALYSIS_PROMPTS
from bigquery_agent_analytics.insights import AnalysisSection
from bigquery_agent_analytics.insights import extract_facets_via_api
from bigquery_agent_analytics.insights import generate_executive_summary
from bigquery_agent_analytics.insights import InsightsReport
from bigquery_agent_analytics.insights import run_analysis_prompt
from bigquery_agent_analytics.insights import SessionFacet

_LOGGER = insights.logger.name


def _genai(text, finish_reason=types.FinishReason.STOP):
  response = MagicMock(text=text)
  response.candidates = [MagicMock(finish_reason=finish_reason)]
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(return_value=response)
  return client


_PROMPT = next(iter(ANALYSIS_PROMPTS))
_TITLE = ANALYSIS_PROMPTS[_PROMPT]["title"]


def _context():
  """A value for every placeholder of the analysis prompt under test."""
  template = ANALYSIS_PROMPTS[_PROMPT]["prompt"]
  return {
      name: "x" for _, name, _, _ in string.Formatter().parse(template) if name
  }


async def _facets(client, model="m"):
  with patch("google.genai.Client", return_value=client):
    return await extract_facets_via_api({"s1": "user: hi"}, model=model)


async def _analysis(client, model="m"):
  with patch("google.genai.Client", return_value=client):
    return await run_analysis_prompt(_PROMPT, _context(), model=model)


async def _summary(client, model="m"):
  with patch("google.genai.Client", return_value=client):
    return await generate_executive_summary(InsightsReport(), model=model)


class TestConfig:

  @pytest.mark.parametrize("call", [_facets, _analysis, _summary])
  async def test_every_fallback_leaves_room_for_the_answer(self, call):
    client = _genai("{}")
    await call(client)
    config = client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.max_output_tokens == 2048
    # Gemini 3.x ignores temperature; a low thinking level keeps room
    # under the cap for the answer.
    assert config.temperature is None
    if hasattr(types, "ThinkingLevel"):
      assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW

  @pytest.mark.parametrize("call", [_facets, _analysis, _summary])
  @pytest.mark.parametrize(
      "model",
      [
          "gemini-2.5-flash",
          "gemini-2.5-pro",
          "gemini-2.0-flash-001",
          "models/gemini-2.5-flash-lite",
          "GEMINI-1.5-PRO",
          "https://aiplatform.googleapis.com/v1/projects/p/locations/"
          "us-central1/publishers/google/models/gemini-2.5-pro",
      ],
  )
  async def test_pre_gemini_3_models_get_no_thinking_config(self, call, model):
    # These models reject thinking_level (or don't think at all), so the
    # caller's model must not get one.
    client = _genai("{}")
    await call(client, model)
    config = client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.max_output_tokens == 2048
    assert config.thinking_config is None

  @pytest.mark.skipif(
      not hasattr(types, "ThinkingLevel"),
      reason="google-genai < 1.51.0 has no ThinkingLevel",
  )
  @pytest.mark.parametrize("call", [_facets, _analysis, _summary])
  @pytest.mark.parametrize(
      "model",
      [
          "gemini-3.8-flash",
          "models/gemini-3-pro",
          "https://aiplatform.googleapis.com/v1/projects/p/locations/"
          "global/publishers/google/models/gemini-3.8-flash",
          # Names that only contain "gemini-2" elsewhere are not pre-3.
          "my-gemini-2-tuned",
      ],
  )
  async def test_gemini_3_models_keep_a_low_thinking_level(self, call, model):
    client = _genai("{}")
    await call(client, model)
    config = client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW


class TestEmptyReply:

  @pytest.mark.parametrize("text", [None, "", "  \n"])
  async def test_facets_keep_an_empty_facet(self, text, caplog):
    client = _genai(text, types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      facets = await _facets(client)
    assert facets == [SessionFacet(session_id="s1")]
    assert "Facet extraction for s1: the model returned no text" in (
        caplog.text
    )
    assert "MAX_TOKENS" in caplog.text
    assert "NoneType" not in caplog.text

  @pytest.mark.parametrize("text", [None, "", "  \n"])
  async def test_analysis_says_the_model_returned_no_text(self, text, caplog):
    client = _genai(text, types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      section = await _analysis(client)
    assert section == AnalysisSection(
        title=_TITLE,
        content="Analysis unavailable (the model returned no text).",
    )
    assert f"Analysis prompt {_TITLE}: the model returned no text" in (
        caplog.text
    )

  @pytest.mark.parametrize("text", [None, "", "  \n"])
  async def test_summary_says_the_model_returned_no_text(self, text, caplog):
    client = _genai(text, types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      summary = await _summary(client)
    assert summary == (
        "Executive summary unavailable (the model returned no text)."
    )
    assert "Executive summary: the model returned no text" in caplog.text

  async def test_a_blocked_prompt_names_the_block_reason(self, caplog):
    client = _genai(None)
    response = client.aio.models.generate_content.return_value
    response.candidates = []
    response.prompt_feedback.block_reason = types.BlockedReason.SAFETY
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      summary = await _summary(client)
    assert summary.startswith("Executive summary unavailable")
    assert "Executive summary: the prompt was blocked" in caplog.text
    assert "SAFETY" in caplog.text


class TestIncompleteReply:

  async def test_a_cut_off_reply_is_kept_with_a_warning(self, caplog):
    client = _genai("  partial summary  ", types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      summary = await _summary(client)
    assert summary == "partial summary"
    assert "Executive summary: the reply hit max_output_tokens=2048" in (
        caplog.text
    )

  @pytest.mark.parametrize(
      "reason",
      [types.FinishReason.SAFETY, types.FinishReason.RECITATION],
  )
  async def test_an_early_stop_is_kept_with_a_warning(self, reason, caplog):
    client = _genai("some analysis", reason)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      section = await _analysis(client)
    assert section.content == "some analysis"
    assert "stopped early" in caplog.text
    assert reason.name in caplog.text

  async def test_warnings_use_the_insights_logger(self, caplog):
    client = _genai("partial", types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING):
      await _summary(client)
    assert [r.name for r in caplog.records] == [_LOGGER]

  async def test_a_normal_stop_logs_nothing(self, caplog):
    client = _genai("some analysis")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
      section = await _analysis(client)
    assert section.content == "some analysis"
    assert caplog.text == ""


class TestReplyText:

  @staticmethod
  def _response(text, finish_reason):
    response = MagicMock(text=text)
    response.candidates = [MagicMock(finish_reason=finish_reason)]
    return response

  @pytest.mark.parametrize(
      "reason", [None, types.FinishReason.FINISH_REASON_UNSPECIFIED]
  )
  def test_a_reply_without_a_known_stop_reason_logs_nothing(
      self, reason, caplog
  ):
    with caplog.at_level(logging.WARNING):
      text = _genai_reply.reply_text(self._response(" ok ", reason), "T", 2048)
    assert text == "ok"
    assert caplog.text == ""

  def test_an_unspecified_block_reason_is_not_reported_as_blocked(self, caplog):
    response = MagicMock(text=None, candidates=[])
    response.prompt_feedback.block_reason = (
        types.BlockedReason.BLOCKED_REASON_UNSPECIFIED
    )
    with caplog.at_level(logging.WARNING):
      assert _genai_reply.reply_text(response, "T", 2048) is None
    assert "the prompt was blocked" not in caplog.text
    assert "T: the model returned no text" in caplog.text

  def test_a_non_string_block_reason_is_not_reported_as_blocked(self, caplog):
    # A MagicMock stands in for a response object with no real block
    # reason set.
    response = MagicMock(text=None, candidates=[])
    with caplog.at_level(logging.WARNING):
      assert _genai_reply.reply_text(response, "T", 2048) is None
    assert "the prompt was blocked" not in caplog.text
    assert "T: the model returned no text" in caplog.text

  def test_warnings_go_to_the_given_logger(self, caplog):
    log = logging.getLogger("bigquery_agent_analytics.tests.reply_text")
    response = self._response(None, types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING):
      _genai_reply.reply_text(response, "T", 2048, log)
    assert [r.name for r in caplog.records] == [log.name]
