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

"""Offline tests for the AI.GENERATE live-test helpers."""

from types import SimpleNamespace

import pytest

from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT
from tests.test_ai_generate_judge_live import _check_judge_rows
from tests.test_ai_generate_judge_live import _judge_endpoint


class _FakeResult:

  def __init__(self, rows):
    self._rows = rows

  def __iter__(self):
    return iter(self._rows)


def _row(session_id="session-1", gen_status=None, score=8):
  return SimpleNamespace(
      session_id=session_id,
      gen_status=gen_status,
      score=score,
  )


def test_check_judge_rows_skips_when_window_is_empty():
  with pytest.raises(pytest.skip.Exception, match="24-hour window"):
    _check_judge_rows(_FakeResult([]))


def test_check_judge_rows_rejects_generate_error():
  with pytest.raises(
      AssertionError,
      match=r"session_id='bad-session'.*gen_status='quota exceeded'",
  ):
    _check_judge_rows(
        _FakeResult([_row("bad-session", gen_status="quota exceeded")])
    )


def test_check_judge_rows_rejects_null_score():
  with pytest.raises(
      AssertionError,
      match=r"NULL score.*session_id='null-score'.*gen_status=None",
  ):
    _check_judge_rows(_FakeResult([_row("null-score", score=None)]))


def test_check_judge_rows_accepts_successful_rows():
  _check_judge_rows(
      _FakeResult(
          [
              _row("none-status", gen_status=None),
              _row("empty-status", gen_status=""),
          ]
      )
  )


@pytest.mark.parametrize("value", [None, ""])
def test_judge_endpoint_uses_sdk_default(monkeypatch, value):
  if value is None:
    monkeypatch.delenv("BQAA_JUDGE_ENDPOINT", raising=False)
  else:
    monkeypatch.setenv("BQAA_JUDGE_ENDPOINT", value)

  assert _judge_endpoint() == DEFAULT_ENDPOINT


def test_judge_endpoint_uses_override(monkeypatch):
  monkeypatch.setenv("BQAA_JUDGE_ENDPOINT", "custom-endpoint")

  assert _judge_endpoint() == "custom-endpoint"
