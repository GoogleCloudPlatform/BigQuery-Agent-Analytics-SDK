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

"""``handoff.json``: which sessions failed for a reason no skill edit fixes.

Offline: the real classifier code runs against a fake model client that
answers from the session it is shown, so thread order cannot matter.
"""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_JOB_DIR = str(_REPO_ROOT / "deploy" / "skill_evolution_job")
if _JOB_DIR not in sys.path:
  sys.path.insert(0, _JOB_DIR)

from skill_evolution_job import coevolve
from skill_evolution_job import config
from skill_evolution_job import engine
from skill_evolution_job import evolve
from skill_evolution_job import hooks
from skill_evolution_job import main as job_main
from skill_evolution_job import registry
from skill_evolution_job import tools

_COUNT_KEYS = {
    "recommendation",
    "confidence",
    "total_failures",
    "routing_failures",
    "skill_failures",
    "tool_failures",
    "architecture_failures",
    "summary",
}


class _FakeModel:
  """Answers from the ``reply-<n>`` marker in the prompt it receives."""

  def __init__(self):
    self.replies = {}
    self.calls = 0
    self._lock = threading.Lock()
    self.models = self

  def generate_content(self, *, model, contents, config):
    with self._lock:
      self.calls += 1
    marker = next(m for m in self.replies if f"<{m}>" in contents)
    reply = self.replies[marker]
    if isinstance(reply, Exception):
      raise reply
    return SimpleNamespace(text=reply)


@pytest.fixture
def job(tmp_path, monkeypatch):
  for name in (
      "EVOLUTION_TARGET_AGENTS",
      "EVOLUTION_WORKDIR",
      "EVOLUTION_CANDIDATES",
      "EVOLUTION_PUBLISH",
      "GITHUB_REPO",
      "GH_TOKEN",
      "GITHUB_TOKEN",
      "QUALITY_THRESHOLD",
  ):
    monkeypatch.delenv(name, raising=False)
  # run_evolution_agent sets this one itself; have it restored afterwards.
  monkeypatch.setenv("EVOLUTION_MAX_ROUNDS", "2")
  monkeypatch.setenv("SDK_SCRIPTS_DIR", str(_REPO_ROOT / "scripts"))
  config.reset_workdir_cache()
  registry.reset_cache()
  engine.reset_cache()
  monkeypatch.setattr(tools, "_rounds_run", {})
  monkeypatch.setattr(tools, "_bottleneck_cache", {})
  monkeypatch.setattr(hooks, "get_hook", lambda name: (None, "test"))
  agents = {}
  for name in ("router", "support"):
    skill_dir = tmp_path / name
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("original\n")
    agents[name] = {"skill_dir": str(skill_dir)}
  agent_registry = tmp_path / "registry.json"
  agent_registry.write_text(
      json.dumps({"repo_root": str(tmp_path), "agents": agents})
  )
  monkeypatch.setenv("AGENT_REGISTRY", str(agent_registry))
  model = _FakeModel()
  monkeypatch.setattr("google.genai.Client", lambda **kwargs: model)
  monkeypatch.setattr(evolve, "_vertex_client", lambda: model)
  generated = lambda *args, **kwargs: "evolved\n"
  monkeypatch.setattr(evolve, "evolve", generated)
  monkeypatch.setattr(coevolve, "evolve", generated)
  monkeypatch.setattr(coevolve, "validate_evolved_skill", lambda *_: [])
  yield model
  config.reset_workdir_cache()
  registry.reset_cache()
  engine.reset_cache()


def _reply(label, evidence="because", confidence=0.9):
  return json.dumps(
      {
          "classification": label,
          "evidence": evidence,
          "confidence": confidence,
          "agent_responsible": "support",
      }
  )


def _session(number, **identity):
  return {
      **identity,
      "question": f"<reply-{number}> what about my order?",
      "metrics": {"response_usefulness": {"category": "unhelpful"}},
  }


def _write_report(path, sessions, rate=10):
  path.write_text(
      json.dumps({"summary": {"meaningful_rate": rate}, "sessions": sessions})
  )
  return str(path)


def _ten_failures(model, tmp_path):
  """6 skill, 1 routing, 2 tool and 1 architecture failure."""
  labels = [
      "SKILL_FAILURE",
      "TOOL_FAILURE",
      "SKILL_FAILURE",
      "SKILL_FAILURE",
      "ARCHITECTURE_FAILURE",
      "ROUTING_FAILURE",
      "SKILL_FAILURE",
      "SKILL_FAILURE",
      "TOOL_FAILURE",
      "SKILL_FAILURE",
  ]
  sessions = []
  for i, label in enumerate(labels):
    model.replies[f"reply-{i}"] = _reply(label, f"evidence {i}", 0.5 + i / 100)
    sessions.append(
        _session(
            i,
            session_id=f"s{i}",
            user_id=f"u{i}",
            root_agent_name="router",
            experiment_id=None,
            custom_labels={"env": "prod"},
            scope_signature="sig",
        )
    )
  return _write_report(tmp_path / "v0_quality_report.json", sessions)


def _row(i, failure_type, confidence):
  return {
      "session_id": f"s{i}",
      "user_id": f"u{i}",
      "root_agent_name": "router",
      "experiment_id": None,
      "custom_labels": {"env": "prod"},
      "scope_signature": "sig",
      "failure_type": failure_type,
      "evidence": f"evidence {i}",
      "confidence": confidence,
  }


def _read(run_dir):
  return json.loads((Path(run_dir) / "handoff.json").read_text())


def _classify(tool, report, run_dir):
  """Classify through either tool that can do it first."""
  if tool == "detect":
    return tools.detect_bottleneck_tool(report, run_dir=str(run_dir))
  return tools.run_coevolution(report, output_dir=str(run_dir))


# ---------------------------------------------------------------------------
# Every tool and architecture failure appears
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["detect", "coevolve"])
def test_names_every_tool_and_architecture_failure(job, tmp_path, tool):
  report = _ten_failures(job, tmp_path)

  _classify(tool, report, tmp_path / "run")

  assert _read(tmp_path / "run") == {
      "status": "found",
      "reason": None,
      "report": "v0_quality_report.json",
      "report_sha256": hashlib.sha256(Path(report).read_bytes()).hexdigest(),
      "total_failures": 10,
      "classified_failures": 10,
      "failures": [
          _row(1, "TOOL_FAILURE", 0.51),
          _row(4, "ARCHITECTURE_FAILURE", 0.54),
          _row(8, "TOOL_FAILURE", 0.58),
      ],
      "unreadable_replies": [],
  }


def test_the_advice_is_unchanged(job, tmp_path):
  report = _ten_failures(job, tmp_path)
  answer = tools.detect_bottleneck_tool(report)
  assert set(answer) == _COUNT_KEYS
  assert answer["recommendation"] == "both"
  assert answer["confidence"] == 0.7
  assert (answer["tool_failures"], answer["architecture_failures"]) == (2, 1)


@pytest.mark.parametrize("failures", [0, 2])
def test_none_found_when_nothing_needs_handing_off(job, tmp_path, failures):
  job.replies = {
      "reply-0": _reply("SKILL_FAILURE"),
      "reply-1": _reply("ROUTING_FAILURE"),
  }
  report = _write_report(
      tmp_path / "report.json",
      [_session(i, session_id=f"s{i}") for i in range(failures)],
  )

  tools.detect_bottleneck_tool(report, run_dir=str(tmp_path))

  content = _read(tmp_path)
  assert content["status"] == "none_found"
  assert content["failures"] == []
  assert content["classified_failures"] == failures


def test_older_report_keeps_the_fields_it_has(job, tmp_path):
  job.replies = {
      "reply-0": '{"classification": "TOOL_FAILURE"}',
      "reply-1": _reply("TOOL_FAILURE"),
  }
  report = _write_report(
      tmp_path / "report.json",
      [
          _session(0, session_id="s0"),
          _session(1, session_id="s1", user_id=None),
      ],
  )

  tools.detect_bottleneck_tool(report, run_dir=str(tmp_path))

  first, second = _read(tmp_path)["failures"]
  assert first == {
      "session_id": "s0",
      "failure_type": "TOOL_FAILURE",
      "evidence": None,
      "confidence": None,
  }
  # An unknown user in the report stays null; it is not the same as absent.
  assert second["user_id"] is None


# ---------------------------------------------------------------------------
# Same file whichever path wrote it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["detect", "coevolve"])
def test_new_cached_and_coevolved_files_are_identical(job, tmp_path, first):
  report = _ten_failures(job, tmp_path)
  runs = [
      (first, "new"),
      ("detect", "cached_detect"),
      ("coevolve", "cached_coevolve"),
  ]

  answers = [_classify(tool, report, tmp_path / name) for tool, name in runs]

  assert job.calls == 10  # Classified once; the rest came from the cache.
  files = [(tmp_path / n / "handoff.json").read_bytes() for _, n in runs]
  assert files[0] == files[1] == files[2]
  assert len(json.loads(files[0])["failures"]) == 3
  # Neither tool's answer grew.
  assert set(answers[1]) == _COUNT_KEYS | {"note"}
  assert set(answers[2]) == {
      "status",
      "bottleneck_recommendation",
      "bottleneck_summary",
      "evolved_agents",
      "deployed",
      "elapsed_seconds",
      "summary",
  }


def test_coevolve_without_the_shared_cache_still_writes_it(
    job, tmp_path, monkeypatch
):
  report = _ten_failures(job, tmp_path)

  def unavailable(*_):
    raise RuntimeError("no cache")

  monkeypatch.setattr(tools, "_report_cache_key", unavailable)
  coevolve.coevolve(report, output_dir=str(tmp_path / "run"))
  content = _read(tmp_path / "run")
  assert content["status"] == "found"
  assert len(content["failures"]) == 3


# ---------------------------------------------------------------------------
# Skipped
# ---------------------------------------------------------------------------


def _fake_agent(monkeypatch, actions=lambda: None):
  """Replace the ADK agent with one that only performs ``actions``."""

  class FakeRunner:

    def __init__(self, **_):
      pass

    async def run_async(self, **_):
      actions()
      yield SimpleNamespace(
          author="assistant",
          partial=False,
          content=SimpleNamespace(parts=[SimpleNamespace(text="done")]),
      )

  monkeypatch.setitem(
      sys.modules, "google.adk.runners", SimpleNamespace(Runner=FakeRunner)
  )
  monkeypatch.setitem(
      sys.modules,
      "google.adk.sessions.in_memory_session_service",
      SimpleNamespace(InMemorySessionService=lambda: object()),
  )
  monkeypatch.setitem(
      sys.modules, "skill_evolution_job.agent", SimpleNamespace(app=object())
  )


@pytest.mark.parametrize("with_run_dir", [True, False])
def test_mode_agent_writes_skipped(job, tmp_path, monkeypatch, with_run_dir):
  # The prompt for this mode asks for run_evolution only, so no classifier
  # tool is ever called.
  report = _ten_failures(job, tmp_path)
  run_dir = tmp_path / "run"
  monkeypatch.setattr(job_main, "_default_run_dir", lambda _: str(run_dir))
  # main() exports --mode through os.environ; have it restored afterwards.
  monkeypatch.setenv("EVOLUTION_TARGET_AGENTS", "")
  argv = ["job", "--report", report, "--mode", "support"]
  if with_run_dir:
    argv += ["--run-dir", str(run_dir)]
  monkeypatch.setattr(sys, "argv", argv)

  def evolve_support():
    result = tools.run_evolution(report, "support", candidates=1)
    assert result["status"] == "success"

  _fake_agent(monkeypatch, evolve_support)
  job_main.main()

  content = _read(run_dir)
  assert content["status"] == "skipped"
  assert "target agent was set" in content["reason"]
  assert content["report"] == "v0_quality_report.json"
  assert content["failures"] == []
  # Unknown, not zero.
  assert content["total_failures"] is None
  assert content["classified_failures"] is None
  assert job.calls == 0


@pytest.mark.parametrize("tool", ["detect", "coevolve"])
def test_bound_target_writes_skipped_from_the_tools(
    job, tmp_path, monkeypatch, tool
):
  report = _ten_failures(job, tmp_path)
  monkeypatch.setenv("EVOLUTION_TARGET_AGENTS", "support")
  answer = _classify(tool, report, tmp_path)
  if tool == "detect":
    assert set(answer) == {"recommendation", "note"}
  content = _read(tmp_path)
  assert content["status"] == "skipped"
  assert content["failures"] == []
  assert job.calls == 0


def test_a_run_that_never_classifies_says_skipped(job, tmp_path, monkeypatch):
  report = _ten_failures(job, tmp_path)
  _fake_agent(monkeypatch)
  asyncio.run(
      job_main.run_evolution_agent(
          report_path=report, run_dir=str(tmp_path / "run")
      )
  )
  content = _read(tmp_path / "run")
  assert content["status"] == "skipped"
  assert content["reason"] == "the classifier did not run"


def test_quality_gate_stop_says_skipped(job, tmp_path, monkeypatch):
  report = _write_report(tmp_path / "v0_quality_report.json", [], rate=99)
  monkeypatch.setenv("QUALITY_SOURCE", "bigquery")
  monkeypatch.setattr(
      job_main, "_bigquery_quality_report", lambda run_dir: (report, 50)
  )
  result = asyncio.run(
      job_main.run_evolution_agent(run_dir=str(tmp_path / "run"))
  )
  assert "QUALITY GATE" in result
  content = _read(tmp_path / "run")
  assert content["status"] == "skipped"
  assert "quality gate" in content["reason"]


def test_the_jobs_run_folder_wins_over_the_agents(job, tmp_path, monkeypatch):
  report = _ten_failures(job, tmp_path)
  _fake_agent(
      monkeypatch,
      lambda: tools.detect_bottleneck_tool(
          report, run_dir=str(tmp_path / "made_up")
      ),
  )
  asyncio.run(
      job_main.run_evolution_agent(
          report_path=report, run_dir=str(tmp_path / "run")
      )
  )
  assert _read(tmp_path / "run")["status"] == "found"
  assert not (tmp_path / "made_up").exists()
  # The folder belongs to that run only.
  tools.detect_bottleneck_tool(report, run_dir=str(tmp_path / "later"))
  assert _read(tmp_path / "later")["status"] == "found"


# ---------------------------------------------------------------------------
# A failed or unreadable reply is not "none found"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unreadable", ["not json", "[]", '{"classification": "?"}']
)
def test_unreadable_reply_is_named(job, tmp_path, unreadable):
  job.replies = {
      "reply-0": _reply("SKILL_FAILURE"),
      "reply-1": unreadable,
      "reply-2": _reply("SKILL_FAILURE"),
  }
  report = _write_report(
      tmp_path / "report.json",
      [_session(i, session_id=f"s{i}", user_id="u") for i in range(3)],
  )

  answer = tools.detect_bottleneck_tool(report, run_dir=str(tmp_path))

  assert answer["skill_failures"] == 3  # Unchanged.
  content = _read(tmp_path)
  assert content["status"] == "none_found"
  assert content["reason"] == "1 of 3 classifier replies could not be read"
  assert content["unreadable_replies"] == [{"session_id": "s1", "user_id": "u"}]


def test_no_readable_reply_is_not_none_found(job, tmp_path):
  job.replies = {"reply-0": "oops", "reply-1": ""}
  report = _write_report(
      tmp_path / "report.json",
      [_session(i, session_id=f"s{i}") for i in range(2)],
  )
  tools.detect_bottleneck_tool(report, run_dir=str(tmp_path))
  content = _read(tmp_path)
  assert content["status"] == "skipped"
  assert content["reason"] == "2 of 2 classifier replies could not be read"
  assert len(content["unreadable_replies"]) == 2


@pytest.mark.parametrize("tool", ["detect", "coevolve"])
def test_failed_classification_is_not_none_found(job, tmp_path, tool):
  job.replies = {
      "reply-0": _reply("SKILL_FAILURE"),
      "reply-1": RuntimeError("secret detail"),
  }
  report = _write_report(
      tmp_path / "report.json",
      [_session(i, session_id=f"s{i}") for i in range(2)],
  )
  answer = _classify(tool, report, tmp_path)
  assert "secret detail" in answer["error"]
  content = _read(tmp_path)
  assert content["status"] == "skipped"
  assert content["reason"] == "the classification failed (RuntimeError)"


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["detect", "coevolve"])
def test_same_session_id_for_two_users_stays_two_rows(job, tmp_path, tool):
  job.replies = {
      "reply-0": _reply("TOOL_FAILURE", "wrong order"),
      "reply-1": _reply("ARCHITECTURE_FAILURE", "timed out"),
  }
  report = _write_report(
      tmp_path / "report.json",
      [
          _session(0, session_id="same", user_id="alice"),
          _session(1, session_id="same", user_id="bob"),
      ],
  )

  _classify(tool, report, tmp_path)

  rows = _read(tmp_path)["failures"]
  assert [(r["session_id"], r["user_id"], r["evidence"]) for r in rows] == [
      ("same", "alice", "wrong order"),
      ("same", "bob", "timed out"),
  ]


# ---------------------------------------------------------------------------
# Several reports in one run folder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("readable", [True, False])
def test_second_report_keeps_the_first_reports_file(job, tmp_path, readable):
  first = _ten_failures(job, tmp_path)
  if not readable:
    job.replies = dict.fromkeys(job.replies, "oops")
  tools.detect_bottleneck_tool(first, run_dir=str(tmp_path))
  before = _read(tmp_path)
  assert before["status"] == ("found" if readable else "skipped")
  job.replies["reply-0"] = _reply("SKILL_FAILURE")
  second = _write_report(
      tmp_path / "v1_quality_report.json", [_session(0, session_id="new")]
  )

  tools.detect_bottleneck_tool(second, run_dir=str(tmp_path))

  assert _read(tmp_path)["report"] == "v1_quality_report.json"
  assert _read(tmp_path)["status"] == "none_found"
  kept = tmp_path / f"handoff_{before['report_sha256'][:12]}.json"
  assert json.loads(kept.read_text()) == before


# ---------------------------------------------------------------------------
# Nothing new in logs or on GitHub
# ---------------------------------------------------------------------------


def test_evidence_stays_out_of_logs_answers_and_github(
    job, tmp_path, monkeypatch, caplog
):
  secret = "the user said their card was stolen"
  job.replies = {
      "reply-0": _reply("TOOL_FAILURE", secret),
      "reply-1": _reply("SKILL_FAILURE"),
  }
  run_dir = tmp_path / "run"
  run_dir.mkdir()
  report = _write_report(
      run_dir / "v0_quality_report.json",
      [_session(i, session_id=f"s{i}", user_id="user-77") for i in range(2)],
  )
  with caplog.at_level(logging.DEBUG):
    answer = tools.detect_bottleneck_tool(report, run_dir=str(run_dir))
  assert _read(run_dir)["failures"][0]["evidence"] == secret
  assert secret not in caplog.text
  assert "user-77" not in caplog.text
  assert secret not in json.dumps(answer)

  (run_dir / "v1_support_skill.md").write_text("evolved\n")
  preview = tools.create_evolution_pr(
      str(run_dir), version="v1", agent="support", dry_run=True
  )
  assert preview["status"] == "dry_run"
  sent = []

  def fake_run(cmd, *args, **kwargs):
    sent.append(cmd)
    return subprocess.CompletedProcess(
        cmd, 0, stdout="https://github.com/o/r/issues/7\n", stderr=""
    )

  monkeypatch.setattr(subprocess, "run", fake_run)
  monkeypatch.setenv("EVOLUTION_PUBLISH", "true")
  tools.create_evolution_issue(str(run_dir), version="v1", agent="support")
  assert any("create" in cmd for cmd in sent)
  posted = json.dumps([preview["body_preview"], sent])
  for private in (secret, "user-77", "handoff"):
    assert private not in posted


def test_no_run_folder_is_logged(job, tmp_path, caplog):
  report = _ten_failures(job, tmp_path)
  answer = tools.detect_bottleneck_tool(report)
  assert answer["tool_failures"] == 2
  assert "handoff.json was not written" in caplog.text
  assert not list(tmp_path.rglob("handoff*"))
