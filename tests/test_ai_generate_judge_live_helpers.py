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

import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT
from tests import test_ai_generate_judge_live
from tests.test_ai_generate_judge_live import _check_judge_rows
from tests.test_ai_generate_judge_live import _judge_endpoint


class _FakeResult:

  def __init__(self, rows, schema=()):
    self._rows = rows
    self._iterated = False
    self.schema = [SimpleNamespace(name=name) for name in schema]

  def __iter__(self):
    if self._iterated:
      raise RuntimeError("_FakeResult may only be iterated once")
    self._iterated = True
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
      pytest.fail.Exception,
      match=(
          r"^AI\.GENERATE failed for session_id='bad-session': "
          r"gen_status='quota exceeded'$"
      ),
  ) as excinfo:
    _check_judge_rows(
        _FakeResult([_row("bad-session", gen_status="quota exceeded")])
    )
  assert excinfo.value.pytrace is False


def test_check_judge_rows_rejects_null_score():
  with pytest.raises(
      pytest.fail.Exception,
      match=(
          r"^AI\.GENERATE returned a NULL score for "
          r"session_id='null-score': gen_status=None$"
      ),
  ) as excinfo:
    _check_judge_rows(_FakeResult([_row("null-score", score=None)]))
  assert excinfo.value.pytrace is False


def test_check_judge_rows_accepts_successful_rows():
  _check_judge_rows(
      _FakeResult(
          [
              _row("none-status", gen_status=None),
              _row("empty-status", gen_status=""),
          ]
      )
  )


def test_check_judge_rows_accepts_zero_score():
  _check_judge_rows(_FakeResult([_row("zero-score", score=0)]))


@pytest.mark.parametrize(
    "rows",
    [
        [_row("good-first"), _row("bad-last", gen_status="failed")],
        [_row("bad-first", gen_status="failed"), _row("good-last")],
    ],
    ids=("bad-last", "bad-first"),
)
def test_check_judge_rows_rejects_error_in_any_row(rows):
  with pytest.raises(pytest.fail.Exception) as excinfo:
    _check_judge_rows(_FakeResult(rows))
  assert excinfo.value.pytrace is False


def test_live_method_rejects_row_without_dumping_payload():
  pytest.importorskip("google.cloud.bigquery")
  live_config = {
      "project": "test-project",
      "dataset": "test_dataset",
      "table": "agent_events",
      "endpoint": "test-endpoint",
      "connection_id": None,
  }
  row = _row("bad-session", gen_status="quota exceeded")
  row.trace_text = "SECRET-TRACE-TEXT"
  row.final_response = "SECRET-FINAL-RESPONSE"
  result = _FakeResult(
      [row],
      schema=("session_id", "score", "justification", "gen_status"),
  )
  job = SimpleNamespace(result=lambda: result)
  bq_client = SimpleNamespace(query=lambda sql, job_config=None: job)

  with pytest.raises(pytest.fail.Exception) as excinfo:
    test = test_ai_generate_judge_live.TestAIGenerateJudgeLiveBigQuery()
    test.test_returned_columns_match_unit_test_assumption(
        live_config, bq_client
    )

  message = str(excinfo.value)
  assert message == (
      "AI.GENERATE failed for session_id='bad-session': "
      "gen_status='quota exceeded'"
  )
  assert "SECRET-TRACE-TEXT" not in message
  assert "SECRET-FINAL-RESPONSE" not in message
  assert excinfo.value.pytrace is False


def _run_child_pytest(tmp_path, test_file):
  repo_root = Path(__file__).parents[1]
  pytest_ini = tmp_path / "pytest.ini"
  pytest_ini.write_text("[pytest]\n", encoding="utf-8")
  env = os.environ.copy()
  env.pop("PYTEST_ADDOPTS", None)
  env.pop("PYTEST_PLUGINS", None)
  env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
  pythonpath = [str(repo_root), str(repo_root / "src")]
  if env.get("PYTHONPATH"):
    pythonpath.append(env["PYTHONPATH"])
  env["PYTHONPATH"] = os.pathsep.join(pythonpath)
  try:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-l",
            "--full-trace",
            "-p",
            "no:cacheprovider",
            "-c",
            str(pytest_ini),
            str(test_file),
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
  except subprocess.TimeoutExpired as exc:
    stdout = exc.stdout
    stderr = exc.stderr
    if isinstance(stdout, bytes):
      stdout = stdout.decode("utf-8", errors="replace")
    if isinstance(stderr, bytes):
      stderr = stderr.decode("utf-8", errors="replace")
    pytest.fail(
        "Child pytest timed out after 120 seconds.\n"
        f"stdout:\n{stdout or ''}\n"
        f"stderr:\n{stderr or ''}",
        pytrace=False,
    )
  return completed.stdout + completed.stderr, completed.returncode


@pytest.mark.parametrize(
    "stdout,stderr,expected_stdout,expected_stderr",
    [
        (
            b"partial stdout",
            b"partial stderr",
            "stdout:\npartial stdout\n",
            "stderr:\npartial stderr",
        ),
        (
            "partial stdout",
            "partial stderr",
            "stdout:\npartial stdout\n",
            "stderr:\npartial stderr",
        ),
        (None, None, "stdout:\n\n", "stderr:\n"),
    ],
    ids=("bytes", "str", "no-output"),
)
def test_run_child_pytest_reports_timeout_output(
    tmp_path,
    monkeypatch,
    stdout,
    stderr,
    expected_stdout,
    expected_stderr,
):
  def raise_timeout(*args, **kwargs):
    del args, kwargs
    raise subprocess.TimeoutExpired(
        cmd="pytest",
        timeout=120,
        output=stdout,
        stderr=stderr,
    )

  monkeypatch.setattr(subprocess, "run", raise_timeout)

  with pytest.raises(pytest.fail.Exception) as excinfo:
    _run_child_pytest(tmp_path, tmp_path / "test_child.py")

  message = str(excinfo.value)
  assert "Child pytest timed out after 120 seconds" in message
  assert expected_stdout in message
  assert expected_stderr in message
  assert "b'" not in message
  assert "None" not in message
  assert excinfo.value.pytrace is False


@pytest.mark.parametrize(
    "gen_status,expected_failure_message",
    [
        (
            None,
            "AI.GENERATE returned a NULL score for session_id='bad-session'",
        ),
        (
            "quota exceeded",
            "AI.GENERATE failed for session_id='bad-session'",
        ),
    ],
    ids=("null-score", "generate-error"),
)
def test_full_trace_with_locals_does_not_dump_row_payload(
    tmp_path, gen_status, expected_failure_message
):
  test_file = tmp_path / "test_judge_row_failure.py"
  test_file.write_text(
      f"""\
from types import SimpleNamespace

from tests.test_ai_generate_judge_live import _check_judge_rows


def test_judge_row_failure():
  locals_marker = "LOCALS-" + "MARKER"
  _check_judge_rows(
      [
          SimpleNamespace(
              session_id="bad-session",
              gen_status={gen_status!r},
              score=None,
              trace_text="SENTINEL-" + "TRACE-TEXT",
              final_response="SENTINEL-" + "FINAL-RESPONSE",
          )
      ]
  )
""",
      encoding="utf-8",
  )
  output, returncode = _run_child_pytest(tmp_path, test_file)

  assert returncode == 1, output
  assert expected_failure_message in output
  assert re.search(
      r"^locals_marker = ['\"]LOCALS-MARKER",
      output,
      re.MULTILINE,
  ), output
  assert re.search(
      r"^failure_message = [\'\"]" + re.escape(expected_failure_message),
      output,
      re.MULTILINE,
  ), output
  assert "SENTINEL-TRACE-TEXT" not in output
  assert "SENTINEL-FINAL-RESPONSE" not in output


@pytest.mark.parametrize(
    "gen_status,expected_failure_message",
    [
        (
            None,
            "AI.GENERATE returned a NULL score for session_id='bad-session'",
        ),
        (
            "quota exceeded",
            "AI.GENERATE failed for session_id='bad-session'",
        ),
    ],
    ids=("null-score", "generate-error"),
)
def test_full_trace_live_method_does_not_dump_row_payload(
    tmp_path, gen_status, expected_failure_message
):
  test_file = tmp_path / "test_judge_live_method_failure.py"
  child_source = """\
from types import SimpleNamespace

from tests import test_ai_generate_judge_live as live


class FakeResult:

  def __init__(self, rows):
    self._rows = rows
    self.schema = [
        SimpleNamespace(name=name)
        for name in (
            "session_id",
            "score",
            "justification",
            "gen_status",
        )
    ]

  def __iter__(self):
    rows, self._rows = self._rows, []
    return iter(rows)

  def __repr__(self):
    return f"FakeResult({self._rows!r})"


def make_result():
  row = SimpleNamespace(
      session_id="bad-session",
      gen_status=GEN_STATUS,
      score=None,
      trace_text="SENTINEL-" + "TRACE-TEXT",
      final_response="SENTINEL-" + "FINAL-RESPONSE",
  )
  return FakeResult([row])


def test_judge_live_method_failure(monkeypatch):
  locals_marker = "LOCALS-" + "MARKER"
  job = SimpleNamespace(result=make_result)
  client = SimpleNamespace(
      query=lambda sql, job_config=None: job,
  )
  config = {
      "project": "test-project",
      "dataset": "test_dataset",
      "table": "agent_events",
      "endpoint": "test-endpoint",
      "connection_id": None,
  }
  monkeypatch.setattr(live, "_build_judge_params", lambda: [])
  monkeypatch.setattr(live, "_query_config", lambda params: None)

  test = live.TestAIGenerateJudgeLiveBigQuery()
  test.test_returned_columns_match_unit_test_assumption(config, client)
"""
  test_file.write_text(
      child_source.replace("GEN_STATUS", repr(gen_status)),
      encoding="utf-8",
  )
  output, returncode = _run_child_pytest(tmp_path, test_file)

  assert returncode == 1, output
  assert expected_failure_message in output
  assert re.search(
      r"^locals_marker = ['\"]LOCALS-MARKER",
      output,
      re.MULTILINE,
  ), output
  assert re.search(
      r"^failure_message = [\'\"]" + re.escape(expected_failure_message),
      output,
      re.MULTILINE,
  ), output
  assert "SENTINEL-TRACE-TEXT" not in output
  assert "SENTINEL-FINAL-RESPONSE" not in output


def test_live_method_checks_schema_before_iteration(monkeypatch):
  result = _FakeResult(
      [_row()],
      schema=("session_id", "score", "justification"),
  )
  job = SimpleNamespace(result=lambda: result)
  bq_client = SimpleNamespace(query=lambda sql, job_config=None: job)
  live_config = {
      "project": "test-project",
      "dataset": "test_dataset",
      "table": "agent_events",
      "endpoint": "test-endpoint",
      "connection_id": None,
  }
  monkeypatch.setattr(
      test_ai_generate_judge_live,
      "_build_judge_params",
      lambda: [],
  )
  monkeypatch.setattr(
      test_ai_generate_judge_live,
      "_query_config",
      lambda params: None,
  )

  test = test_ai_generate_judge_live.TestAIGenerateJudgeLiveBigQuery()
  with pytest.raises(AssertionError, match="gen_status"):
    test.test_returned_columns_match_unit_test_assumption(
        live_config, bq_client
    )

  assert result._iterated is False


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
