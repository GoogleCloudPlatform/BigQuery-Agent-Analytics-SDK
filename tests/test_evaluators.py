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

"""Tests for legacy LLMAsJudge adapter and backward-compatibility re-exports, shims, and deprecation warnings in evaluators.py."""

import logging
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics.evaluators import _JudgeCriterion
from bigquery_agent_analytics.evaluators import LLMAsJudge
from bigquery_agent_analytics.evaluators import render_ai_generate_judge_query
from bigquery_agent_analytics.evaluators import split_judge_prompt_template
from bigquery_agent_analytics.system_evaluator import SessionScore


@pytest.mark.asyncio
async def test_llm_as_judge_correctness():
  """Test LLMAsJudge.correctness factory."""
  judge = LLMAsJudge.correctness(threshold=0.7)
  assert judge.name == "correctness_judge"
  assert len(judge._criteria) == 1
  assert judge._criteria[0].name == "correctness"
  assert judge._criteria[0].threshold == 0.7


@pytest.mark.asyncio
async def test_llm_as_judge_add_criterion():
  """Test adding custom criterion."""
  judge = LLMAsJudge(name="custom_judge")
  judge.add_criterion(
      name="my_metric",
      prompt_template="Rate {trace_text}",
      score_key="score",
      threshold=0.6,
  )

  assert len(judge._criteria) == 1
  assert judge._criteria[0].name == "my_metric"


def test_llm_as_judge_rejects_duplicate_criterion_names():
  """Scores are reported by name, so two criteria can't share one."""
  criteria = [
      _JudgeCriterion("correctness", "p1", "score"),
      _JudgeCriterion("helpfulness", "p2", "score"),
      _JudgeCriterion("correctness", "p3", "score"),
  ]
  with pytest.raises(
      ValueError, match="Duplicate criterion name 'correctness'"
  ):
    LLMAsJudge(criteria=criteria)


@pytest.mark.parametrize(
    "judge_factory",
    [
        LLMAsJudge.correctness,
        lambda: LLMAsJudge().add_criterion("correctness", "p", "score"),
        lambda: LLMAsJudge(
            criteria=[_JudgeCriterion("correctness", "p", "score")]
        ),
    ],
)
def test_llm_as_judge_add_criterion_rejects_a_name_already_added(
    judge_factory,
):
  judge = judge_factory()
  with pytest.raises(
      ValueError, match="Duplicate criterion name 'correctness'"
  ):
    judge.add_criterion("correctness", "other prompt", "score", 0.9)
  # The judge is left as it was.
  assert [c.name for c in judge._criteria] == ["correctness"]


def test_llm_as_judge_add_criterion_checks_every_criterion():
  judge = LLMAsJudge(
      criteria=[
          _JudgeCriterion("correctness", "p1", "score"),
          _JudgeCriterion("helpfulness", "p2", "score"),
          _JudgeCriterion("faithfulness", "p3", "score"),
      ]
  )
  with pytest.raises(
      ValueError, match="Duplicate criterion name 'faithfulness'"
  ):
    judge.add_criterion("faithfulness", "other prompt", "score")
  assert [c.name for c in judge._criteria] == [
      "correctness",
      "helpfulness",
      "faithfulness",
  ]


def test_llm_as_judge_rejects_duplicates_from_a_generator():
  criteria = (
      _JudgeCriterion(name, "p", "score")
      for name in ("correctness", "correctness")
  )
  with pytest.raises(
      ValueError, match="Duplicate criterion name 'correctness'"
  ):
    LLMAsJudge(criteria=criteria)


@pytest.mark.asyncio
async def test_llm_as_judge_keeps_criteria_from_a_generator():
  """A generator is read once; the judge still has every criterion."""
  judge = LLMAsJudge(
      criteria=(
          _JudgeCriterion(name, "{trace_text} {final_response}", name)
          for name in ("correctness", "helpfulness")
      )
  )
  assert [c.name for c in judge._criteria] == ["correctness", "helpfulness"]

  mock_response = MagicMock()
  mock_response.text = '{"correctness": 2, "helpfulness": 2}'
  mock_client_instance = MagicMock()
  mock_client_instance.aio.models.generate_content = AsyncMock(
      return_value=mock_response
  )
  with patch("google.genai.Client", return_value=mock_client_instance):
    # Every session is judged, not only the first.
    for _ in range(2):
      score = await judge.evaluate_session(
          trace_text="User: hi\nAgent: hello",
          final_response="hello",
      )
      assert score.scores == {"correctness": 0.2, "helpfulness": 0.2}
      assert score.passed is False

  assert mock_client_instance.aio.models.generate_content.await_count == 4


def test_llm_as_judge_accepts_a_tuple_of_criteria():
  judge = LLMAsJudge(
      criteria=(_JudgeCriterion("correctness", "p1", "score"),)
  ).add_criterion("helpfulness", "p2", "score")
  assert [c.name for c in judge._criteria] == ["correctness", "helpfulness"]


def test_llm_as_judge_does_not_share_the_callers_list():
  criteria = [_JudgeCriterion("correctness", "p1", "score")]
  judge = LLMAsJudge(criteria=criteria)

  judge.add_criterion("helpfulness", "p2", "score")
  assert [c.name for c in criteria] == ["correctness"]

  criteria.append(_JudgeCriterion("correctness", "p3", "score"))
  assert [c.name for c in judge._criteria] == ["correctness", "helpfulness"]


def test_llm_as_judge_keeps_distinct_criterion_names():
  criteria = [
      _JudgeCriterion("correctness", "p1", "score"),
      _JudgeCriterion("helpfulness", "p2", "score"),
  ]
  judge = LLMAsJudge(criteria=criteria).add_criterion(
      "faithfulness", "p3", "score"
  )
  assert [c.name for c in judge._criteria] == [
      "correctness",
      "helpfulness",
      "faithfulness",
  ]
  # Names that differ only in case are different criteria.
  LLMAsJudge.correctness().add_criterion("Correctness", "p", "score")
  judge = LLMAsJudge(
      criteria=[
          _JudgeCriterion("correctness", "p1", "score"),
          _JudgeCriterion("Correctness", "p2", "score"),
      ]
  )
  assert [c.name for c in judge._criteria] == ["correctness", "Correctness"]


_JUDGE_FACTORIES = [
    LLMAsJudge.correctness,
    LLMAsJudge.hallucination,
    LLMAsJudge.sentiment,
    lambda threshold: LLMAsJudge().add_criterion("m", "p", "s", threshold),
]


@pytest.mark.parametrize("factory", _JUDGE_FACTORIES)
@pytest.mark.parametrize(
    "threshold",
    [-1, 1.1, 5, float("nan"), float("inf"), float("-inf"), True, "0.5"],
)
def test_llm_as_judge_rejects_invalid_threshold(factory, threshold):
  with pytest.raises(ValueError, match="threshold must be .*finite"):
    factory(threshold=threshold)


@pytest.mark.parametrize("factory", _JUDGE_FACTORIES)
@pytest.mark.parametrize("threshold", [0, 0.7, 1])
def test_llm_as_judge_accepts_thresholds_in_range(factory, threshold):
  assert factory(threshold=threshold)._criteria[0].threshold == threshold


@pytest.mark.asyncio
async def test_llm_as_judge_evaluate_session():
  """Test evaluate_session with mocked genai."""
  judge = LLMAsJudge.correctness(threshold=0.5)

  mock_response = MagicMock()
  mock_response.text = '{"correctness": 8, "justification": "Good job"}'

  mock_client_instance = MagicMock()
  mock_client_instance.aio.models.generate_content = AsyncMock(
      return_value=mock_response
  )

  with patch("google.genai.Client", return_value=mock_client_instance):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

    assert isinstance(score, SessionScore)
    assert score.scores["correctness"] == 0.8
    assert score.passed is True
    assert "correctness: Good job" in score.llm_feedback


@pytest.mark.asyncio
async def test_llm_as_judge_evaluate_session_fail():
  """Test evaluate_session when score is below threshold."""
  judge = LLMAsJudge.correctness(threshold=0.9)

  mock_response = MagicMock()
  mock_response.text = '{"correctness": 5, "justification": "Okay job"}'

  mock_client_instance = MagicMock()
  mock_client_instance.aio.models.generate_content = AsyncMock(
      return_value=mock_response
  )

  with patch("google.genai.Client", return_value=mock_client_instance):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

    assert score.scores["correctness"] == 0.5
    assert score.passed is False


def _judge_genai(text, finish_reason=None, candidates=True):
  response = MagicMock(text=text)
  response.candidates = (
      [MagicMock(finish_reason=finish_reason)] if candidates else []
  )
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(return_value=response)
  return client


@pytest.mark.asyncio
async def test_llm_as_judge_keeps_score_when_justification_quotes_code():
  judge = LLMAsJudge.correctness(threshold=0.5)
  client = _judge_genai(
      '```json\n{"correctness": 9, "justification": "Ends with ```x```."}\n```'
  )
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores["correctness"] == 0.9
  assert score.llm_feedback == "correctness: Ends with ```x```."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        '["correctness"]',
        'Required ["correctness"]',
        "I cannot score this session, see step [2].",
        "1",
        "true",
        '"correctness"',
    ],
)
async def test_llm_as_judge_treats_a_non_object_reply_as_unscored(text):
  judge = LLMAsJudge.correctness(threshold=0.5)
  with patch("google.genai.Client", return_value=_judge_genai(text)):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert "correctness" not in score.scores
  assert score.passed is False
  # The reply itself is the feedback, not a TypeError message.
  assert score.llm_feedback == f"correctness: {text}"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, "", "  \n"])
async def test_llm_as_judge_reports_an_empty_reply(text, caplog):
  """A reply with no text (e.g. thinking used up the output cap) is
  reported with its finish reason, not as a None.strip() error."""
  from google.genai import types

  judge = LLMAsJudge.correctness(threshold=0.5)
  client = _judge_genai(text, types.FinishReason.MAX_TOKENS)
  with caplog.at_level(logging.WARNING):
    with patch("google.genai.Client", return_value=client):
      score = await judge.evaluate_session(
          trace_text="User: hi\nAgent: hello",
          final_response="hello",
      )

  assert "correctness" not in score.scores
  assert score.passed is False
  assert "correctness: The judge model returned no text" in (score.llm_feedback)
  assert "MAX_TOKENS" in score.llm_feedback
  assert "LLM judge: the model returned no text" in caplog.text
  assert "MAX_TOKENS" in caplog.text
  assert "NoneType" not in caplog.text
  assert "NoneType" not in score.llm_feedback


@pytest.mark.asyncio
async def test_llm_as_judge_reports_a_blocked_prompt(caplog):
  from google.genai import types

  judge = LLMAsJudge.correctness(threshold=0.5)
  client = _judge_genai(None, candidates=False)
  response = client.aio.models.generate_content.return_value
  response.prompt_feedback.block_reason = types.BlockedReason.SAFETY
  with caplog.at_level(logging.WARNING):
    with patch("google.genai.Client", return_value=client):
      score = await judge.evaluate_session(
          trace_text="User: hi\nAgent: hello",
          final_response="hello",
      )

  assert "correctness" not in score.scores
  assert "block_reason=" in score.llm_feedback
  assert "SAFETY" in score.llm_feedback
  assert "LLM judge: the model returned no text (block_reason=" in (caplog.text)
  assert "SAFETY" in caplog.text


@pytest.mark.asyncio
async def test_llm_as_judge_escapes_the_reason_in_its_warning(caplog):
  """A finish reason with a line break or a control character stays on
  one warning line, escaped like the judge's other log lines."""
  judge = LLMAsJudge.correctness(threshold=0.5)
  client = _judge_genai(None, "STOP\n##[error]forged\x1b[31m")
  with caplog.at_level(logging.WARNING):
    with patch("google.genai.Client", return_value=client):
      score = await judge.evaluate_session(
          trace_text="User: hi\nAgent: hello",
          final_response="hello",
      )

  assert "correctness" not in score.scores
  [record] = [
      r
      for r in caplog.records
      if "LLM judge: the model returned no text" in r.getMessage()
  ]
  message = record.getMessage()
  assert "\n" not in message
  assert "\x1b" not in message
  assert "##[" not in message
  assert "finish_reason=STOP\\n##\\x5berror]forged\\x1b[31m" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "I cannot score this session.",
        "{}",
        '{"helpfulness": 9}',
        '{"correctness": 11}',
        '{"correctness": -1}',
        '{"correctness": true}',
        '{"correctness": NaN}',
        '{"correctness": "n/a"}',
        '{"correctness": null}',
        # An integer too large for a float: float() raises OverflowError.
        '{"correctness": 1' + "0" * 400 + "}",
        "",
    ],
)
async def test_llm_as_judge_fails_an_unscored_criterion_at_threshold_zero(
    text,
):
  """With a threshold of 0 a missing or unusable score still fails, as it
  does on the BigQuery judge paths, and no 0.0 is recorded for it."""
  judge = LLMAsJudge.correctness(threshold=0.0)
  with patch("google.genai.Client", return_value=_judge_genai(text)):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores == {}
  assert score.passed is False
  assert score.llm_feedback


@pytest.mark.asyncio
async def test_llm_as_judge_fails_when_the_judge_call_raises():
  judge = LLMAsJudge.correctness(threshold=0.0)
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(
      side_effect=RuntimeError("quota exceeded")
  )
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  # A failed call is still a recorded 0.0, but it fails at any threshold.
  assert score.scores == {"correctness": 0.0}
  assert score.passed is False
  assert score.llm_feedback == "correctness: quota exceeded"


@pytest.mark.asyncio
async def test_llm_as_judge_names_an_exception_without_a_message():
  judge = LLMAsJudge.correctness(threshold=0.0)
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(side_effect=TimeoutError())
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores == {"correctness": 0.0}
  assert score.passed is False
  assert score.llm_feedback == "correctness: TimeoutError"


@pytest.mark.asyncio
async def test_llm_as_judge_fails_without_google_genai():
  judge = LLMAsJudge.correctness(threshold=0.0)
  # A None entry in sys.modules makes the import raise ImportError.
  with patch.dict("sys.modules", {"google.genai": None}):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores == {"correctness": 0.0}
  assert score.passed is False
  assert score.llm_feedback == "correctness: google-genai not installed"


@pytest.mark.asyncio
async def test_llm_as_judge_keeps_a_real_zero_score_at_threshold_zero():
  judge = LLMAsJudge.correctness(threshold=0.0)
  client = _judge_genai('{"correctness": 0, "justification": "Wrong."}')
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores == {"correctness": 0.0}
  assert score.passed is True


@pytest.mark.asyncio
async def test_llm_as_judge_leaves_only_the_unscored_criterion_out():
  judge = LLMAsJudge(
      criteria=[
          _JudgeCriterion(
              "correctness", "C {trace_text} {final_response}", "correctness"
          ),
          _JudgeCriterion(
              "helpfulness",
              "H {trace_text} {final_response}",
              "helpfulness",
              threshold=0.0,
          ),
      ]
  )
  replies = {"C": '{"correctness": 9}', "H": "No score, sorry."}

  async def generate(model, contents, config):
    return MagicMock(text=replies[contents[0]], candidates=[])

  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(side_effect=generate)
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert score.scores == {"correctness": 0.9}
  assert score.passed is False
  assert "helpfulness: No score, sorry." in score.llm_feedback


@pytest.mark.asyncio
async def test_llm_as_judge_escapes_a_failed_call_in_its_warning(caplog):
  """The warning for a judge call that raises stays on one line."""
  judge = LLMAsJudge.correctness(threshold=0.5)
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(
      side_effect=RuntimeError("503\n##[error]forged\x1b[31m")
  )
  with caplog.at_level(logging.WARNING):
    with patch("google.genai.Client", return_value=client):
      score = await judge.evaluate_session(
          trace_text="User: hi\nAgent: hello",
          final_response="hello",
      )

  assert score.scores == {"correctness": 0.0}
  [record] = [r for r in caplog.records if "LLM judge failed" in r.getMessage()]
  message = record.getMessage()
  assert "\n" not in message
  assert "\x1b" not in message
  assert "##[" not in message
  assert "503\\n##\\x5berror]forged\\x1b[31m" in message


class _NotebookValidatedScore(float):
  """Stands in for the customer notebook's tagged score floats."""


class _NotebookErroredScore(float):
  """Stands in for the customer notebook's tagged error score."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,threshold,scores,passed",
    [
        ((_NotebookValidatedScore(0.9), "ok"), 0.5, {"correctness": 0.9}, True),
        (
            (_NotebookValidatedScore(0.2), "weak"),
            0.5,
            {"correctness": 0.2},
            False,
        ),
        (
            (_NotebookErroredScore(0.0), "JUDGE_ERROR: Empty response"),
            0.5,
            {"correctness": 0.0},
            False,
        ),
    ],
)
async def test_llm_as_judge_accepts_a_two_value_judge_criterion_wrapper(
    monkeypatch, result, threshold, scores, passed
):
  """The BQCA customer notebook replaces _judge_criterion with a wrapper
  that returns (score, feedback). Copies of it are already in use."""

  async def notebook_judge_criterion(
      self, criterion, trace_text, final_response
  ):
    return result

  monkeypatch.setattr(LLMAsJudge, "_judge_criterion", notebook_judge_criterion)
  judge = LLMAsJudge.correctness(threshold=threshold)
  score = await judge.evaluate_session(
      trace_text="User: hi\nAgent: hello",
      final_response="hello",
  )

  assert score.scores == scores
  assert score.passed is passed
  assert score.llm_feedback == f"correctness: {result[1]}"


@pytest.mark.asyncio
async def test_llm_as_judge_wrapper_can_unpack_the_original_result(
    monkeypatch,
):
  """A wrapper that calls the original method gets two values back."""
  original = LLMAsJudge._judge_criterion
  seen = []

  async def wrapper(self, criterion, trace_text, final_response):
    score, feedback = await original(
        self, criterion, trace_text, final_response
    )
    seen.append((score, feedback))
    return score, feedback

  monkeypatch.setattr(LLMAsJudge, "_judge_criterion", wrapper)
  judge = LLMAsJudge.correctness(threshold=0.0)
  client = MagicMock()
  client.aio.models.generate_content = AsyncMock(
      side_effect=RuntimeError("quota exceeded")
  )
  with patch("google.genai.Client", return_value=client):
    score = await judge.evaluate_session(
        trace_text="User: hi\nAgent: hello",
        final_response="hello",
    )

  assert seen == [(0.0, "quota exceeded")]
  assert score.scores == {"correctness": 0.0}
  assert score.passed is False


@pytest.mark.asyncio
async def test_llm_as_judge_correctness_model_override():
  """Test LLMAsJudge.correctness with model override."""
  judge = LLMAsJudge.correctness(model="gemini-custom")
  assert judge.llm_judge_model == "gemini-custom"


def test_split_judge_prompt_template():
  """Test split_judge_prompt_template helper."""
  prompt = "Score this.\nTrace:\n{trace_text}\nResponse:\n{final_response}\nJSON only."

  with pytest.deprecated_call():
    prefix, middle, suffix = split_judge_prompt_template(prompt)

  assert prefix == "Score this.\nTrace:\n"
  assert middle == "\nResponse:\n"
  assert suffix == "\nJSON only."


def test_render_ai_generate_judge_query():
  """Test render_ai_generate_judge_query helper."""
  with pytest.deprecated_call():
    query = render_ai_generate_judge_query(
        project="my-project",
        dataset="my_dataset",
        table="my_table",
        where="session_id = '123'",
        endpoint="gemini-1.5-flash",
    )

  assert "FROM `my-project.my_dataset.my_table`" in query
  assert "WHERE session_id = '123'" in query
  assert "endpoint => 'gemini-1.5-flash'" in query
  assert "connection_id" not in query


def test_render_ai_generate_judge_query_with_connection():
  """Test render_ai_generate_judge_query helper with connection_id."""
  with pytest.deprecated_call():
    query = render_ai_generate_judge_query(
        project="my-project",
        dataset="my_dataset",
        table="my_table",
        where="session_id = '123'",
        endpoint="gemini-1.5-flash",
        connection_id="us.my-connection",
    )

  assert "connection_id => 'us.my-connection'" in query


def test_deprecated_constants():
  """Assert that importing/accessing legacy constants raises a DeprecationWarning."""
  import bigquery_agent_analytics.evaluators as ev

  with pytest.deprecated_call():
    q1 = ev.AI_GENERATE_JUDGE_BATCH_QUERY
  assert "AI.GENERATE(" in q1

  with pytest.deprecated_call():
    q2 = ev.LLM_JUDGE_BATCH_QUERY
  assert "ML.GENERATE_TEXT(" in q2


def test_evaluators_module_getattr_fallback():
  """Assert that module __getattr__ correctly raises AttributeError for non-existent attributes."""
  import bigquery_agent_analytics.evaluators as ev

  with pytest.raises(AttributeError, match="has no attribute 'NON_EXISTENT'"):
    _ = ev.NON_EXISTENT
