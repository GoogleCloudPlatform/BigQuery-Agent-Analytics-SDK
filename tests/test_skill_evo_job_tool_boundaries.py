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

"""Tool boundary regressions for scope, limits, and failed candidate writes."""

import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

_JOB_DIR = str(
    Path(__file__).resolve().parents[1] / "deploy" / "skill_evolution_job"
)
if _JOB_DIR not in sys.path:
  sys.path.insert(0, _JOB_DIR)

from skill_evolution_job import bottleneck
from skill_evolution_job import coevolve
from skill_evolution_job import config
from skill_evolution_job import evolve
from skill_evolution_job import hooks
from skill_evolution_job import registry
from skill_evolution_job import tools


@pytest.fixture
def job(tmp_path, monkeypatch):
  for name in (
      "EVOLUTION_MAX_ROUNDS",
      "EVOLUTION_CANDIDATES",
      "EVOLUTION_WORKDIR",
      "GITHUB_REPO",
  ):
    monkeypatch.delenv(name, raising=False)
  config.reset_workdir_cache()
  registry.reset_cache()
  monkeypatch.setattr(tools, "_rounds_run", {})
  monkeypatch.setattr(tools, "_bottleneck_cache", {})
  monkeypatch.setattr(hooks, "get_hook", lambda name: (None, "test"))
  skills = {}
  for name in ("allowed", "other"):
    directory = tmp_path / name
    directory.mkdir()
    (directory / "SKILL.md").write_bytes(b"original\r\n")
    skills[name] = directory
  reg = tmp_path / "registry.json"
  reg.write_text(
      json.dumps(
          {
              "repo_root": str(tmp_path),
              "agents": {
                  name: {"skill_dir": str(directory)}
                  for name, directory in skills.items()
              },
          }
      )
  )
  monkeypatch.setenv("AGENT_REGISTRY", str(reg))
  monkeypatch.setenv("EVOLUTION_TARGET_AGENTS", "allowed")
  report = tmp_path / "report.json"
  report.write_text(json.dumps({"summary": {"meaningful_rate": 20}}))
  yield skills, report
  config.reset_workdir_cache()
  registry.reset_cache()


@pytest.mark.parametrize(
    "routing,skill,tool,architecture,expected",
    [
        (3, 3, 14, 0, "none"),
        (0, 3, 0, 7, "none"),
        (2, 2, 0, 6, "both"),
        (3, 3, 4, 0, "both"),
    ],
)
def test_evolution_respects_bottleneck(
    job, monkeypatch, routing, skill, tool, architecture, expected
):
  skills, report = job
  monkeypatch.delenv("EVOLUTION_TARGET_AGENTS")
  monkeypatch.setenv("BOTTLENECK_WORKERS", "1")
  monkeypatch.setattr(bottleneck.genai, "Client", Mock())
  monkeypatch.setattr(evolve, "_vertex_client", Mock())
  labels = (
      ["ROUTING_FAILURE"] * routing
      + ["SKILL_FAILURE"] * skill
      + ["TOOL_FAILURE"] * tool
      + ["ARCHITECTURE_FAILURE"] * architecture
  )
  monkeypatch.setattr(
      evolve, "partition_trajectories", lambda _: ([], [{} for _ in labels])
  )
  classifier = Mock(side_effect=[{"classification": c} for c in labels])
  monkeypatch.setattr(bottleneck, "classify_failure", classifier)

  result = tools.detect_bottleneck_tool(str(report))
  assert result["recommendation"] == expected
  generation = Mock(return_value="changed")
  monkeypatch.setattr(evolve, "evolve", generation)
  monkeypatch.setattr(coevolve, "evolve", generation)
  if expected == "none":
    single = tools.run_evolution(str(report), "allowed", candidates=1)
    assert single["status"] == "refused"
    assert "40%" in single["reason"]
    assert not tools._rounds_run
    multi = tools.run_coevolution(str(report))
    assert multi["bottleneck_recommendation"] == "none"
    assert "40%" in multi["bottleneck_summary"]
    assert not multi["deployed"]
    assert tools._rounds_run.get("run_coevolution", 0) == 0
    generation.assert_not_called()
    for directory in skills.values():
      assert (directory / "SKILL.md").read_bytes() == b"original\r\n"

    # A bound target skips classification, even with a cached recommendation.
    monkeypatch.setenv("EVOLUTION_TARGET_AGENTS", "allowed")
    assert (
        tools.detect_bottleneck_tool(str(report))["recommendation"] == "allowed"
    )

  # At and above the threshold an unbound write must also succeed.
  single = tools.run_evolution(str(report), "allowed", candidates=1)
  assert single["status"] == "success"
  assert (skills["allowed"] / "SKILL.md").read_text() == "changed"
  assert classifier.call_count == len(labels)


@pytest.fixture
def unbound_coevolution(job, monkeypatch):
  monkeypatch.delenv("EVOLUTION_TARGET_AGENTS")
  monkeypatch.setattr(evolve, "_vertex_client", Mock())
  monkeypatch.setattr(bottleneck.genai, "Client", Mock())
  monkeypatch.setattr(evolve, "partition_trajectories", lambda _: ([], [{}]))
  classifier = Mock()
  monkeypatch.setattr(bottleneck, "classify_failure", classifier)
  generation = Mock(return_value="changed")
  monkeypatch.setattr(evolve, "evolve", generation)
  monkeypatch.setattr(coevolve, "evolve", generation)
  monkeypatch.setattr(coevolve, "validate_evolved_skill", lambda *_: [])
  return classifier, generation


def test_direct_coevolution_skip_protects_later_writes(
    job, unbound_coevolution, monkeypatch
):
  skills, report = job
  classifier, generation = unbound_coevolution
  classifier.return_value = {"classification": "TOOL_FAILURE"}
  monkeypatch.setenv("EVOLUTION_MAX_ROUNDS", "1")

  skipped = tools.run_coevolution(str(report))
  assert skipped["bottleneck_recommendation"] == "none"
  single = tools.run_evolution(str(report), "allowed", candidates=1)
  assert single["status"] == "refused"
  generation.assert_not_called()
  assert (skills["allowed"] / "SKILL.md").read_bytes() == b"original\r\n"

  # The skipped call leaves the only round available and the counts cached.
  assert (
      tools.run_coevolution(str(report))["bottleneck_recommendation"] == "none"
  )
  assert tools.detect_bottleneck_tool(str(report))["tool_failures"] == 1
  classifier.assert_called_once()


def test_successful_coevolution_consumes_the_only_round(
    job, unbound_coevolution, monkeypatch
):
  skills, report = job
  classifier, generation = unbound_coevolution
  classifier.return_value = {
      "classification": "SKILL_FAILURE",
      "agent_responsible": "allowed",
  }
  monkeypatch.setenv("EVOLUTION_MAX_ROUNDS", "1")

  result = tools.run_coevolution(str(report))
  assert result["bottleneck_recommendation"] == "allowed"
  assert (skills["allowed"] / "SKILL.md").read_text() == "changed"
  assert tools._rounds_run["run_coevolution"] == 1
  assert tools.run_coevolution(str(report))["status"] == "refused"
  generation.assert_called_once()


@pytest.mark.parametrize("first", ["SKILL_FAILURE", "TOOL_FAILURE"])
def test_coevolution_reclassifies_a_replaced_report(
    job, unbound_coevolution, first
):
  _, report = job
  classifier, _ = unbound_coevolution
  second = "TOOL_FAILURE" if first == "SKILL_FAILURE" else "SKILL_FAILURE"
  for label in (first, second):
    report.write_text(json.dumps({"sessions": [{"question": label}]}))
    classifier.return_value = {
        "classification": label,
        "agent_responsible": "allowed",
    }
    expected = "allowed" if label == "SKILL_FAILURE" else "none"
    result = tools.run_coevolution(str(report))
    assert result["bottleneck_recommendation"] == expected
    assert (
        tools.detect_bottleneck_tool(str(report))["recommendation"] == expected
    )
    single = tools.run_evolution(str(report), "allowed", candidates=1)
    assert single["status"] == ("refused" if expected == "none" else "success")
  assert classifier.call_count == 2


def test_coevolution_caches_only_the_report_it_classified(
    job, unbound_coevolution
):
  _, report = job
  classifier, generation = unbound_coevolution

  def replace_report(*args, **kwargs):
    report.write_text(json.dumps({"summary": {"meaningful_rate": 50}}))
    return {"classification": "TOOL_FAILURE"}

  classifier.side_effect = replace_report
  assert (
      tools.run_coevolution(str(report))["bottleneck_recommendation"] == "none"
  )
  generation.assert_not_called()

  classifier.side_effect = None
  classifier.return_value = {
      "classification": "SKILL_FAILURE",
      "agent_responsible": "allowed",
  }
  assert (
      tools.detect_bottleneck_tool(str(report))["recommendation"] == "allowed"
  )
  assert classifier.call_count == 2


def test_missing_coevolution_report_does_not_consume_a_round(job):
  _, report = job
  result = tools.run_coevolution(str(report.with_name("missing.json")))
  assert "Quality report not found" in result["error"]
  assert not tools._rounds_run


def test_unknown_label_counts_as_skill_failure(monkeypatch, caplog):
  monkeypatch.setattr(
      evolve, "partition_trajectories", lambda _: ([], [{}] * 10)
  )
  monkeypatch.setattr(
      bottleneck,
      "classify_failure",
      Mock(side_effect=[{}, {"classification": "UNKNOWN"}]),
  )
  result = bottleneck.detect_bottleneck(
      {}, client=Mock(), agents={"support": {}}, max_failures=2
  )
  assert len(result.skill_failures) == 2
  assert not result.architecture_failures
  assert result.recommendation == "support"
  assert "Unexpected" in caplog.text


@pytest.mark.parametrize("form", ["name", "path", "symlink"])
def test_bound_agent_rejects_other_skill_before_side_effects(
    job, tmp_path, monkeypatch, form
):
  skills, report = job
  forbidden = Mock(side_effect=AssertionError("evolution must not run"))
  monkeypatch.setattr(evolve, "evolve", forbidden)
  target = "other" if form == "name" else str(skills["other"])
  if form == "symlink":
    alias = tmp_path / "alias"
    alias.symlink_to(skills["other"], target_is_directory=True)
    target = str(alias)
  run_dir = tmp_path / "run"
  result = tools.run_evolution(
      str(report), target, run_dir=str(run_dir), candidates=1
  )
  assert result["status"] == "refused"
  assert not tools._rounds_run
  assert not run_dir.exists()
  assert (skills["other"] / "SKILL.md").read_bytes() == b"original\r\n"
  forbidden.assert_not_called()


@pytest.mark.parametrize("form", ["name", "path", "symlink"])
def test_bound_agent_accepts_its_name_and_resolved_paths(
    job, tmp_path, monkeypatch, form
):
  skills, report = job
  generation = Mock(return_value="accepted")
  monkeypatch.setattr(evolve, "evolve", generation)
  target = "allowed" if form == "name" else str(skills["allowed"])
  if form == "symlink":
    alias = tmp_path / "alias"
    alias.symlink_to(skills["allowed"], target_is_directory=True)
    target = str(alias)
  result = tools.run_evolution(str(report), target, candidates=1)
  assert result["status"] == "success"
  assert (skills["allowed"] / "SKILL.md").read_text() == "accepted"
  assert (skills["other"] / "SKILL.md").read_bytes() == b"original\r\n"


def test_failed_evolution_restores_exact_original_and_round(job, monkeypatch):
  skills, report = job
  skill = skills["allowed"] / "SKILL.md"

  def fails(**kwargs):
    skill.write_text("unaccepted candidate")
    raise RuntimeError("scorer failed after installing candidate")

  monkeypatch.setattr(evolve, "evolve", fails)
  result = tools.run_evolution(str(report), "allowed", candidates=1)
  assert result["status"] == "error"
  assert skill.read_bytes() == b"original\r\n"
  assert (
      tools._rounds_run[f"run_evolution[{os.path.realpath(skills['allowed'])}]"]
      == 0
  )


@pytest.mark.parametrize("value", ["bad", "-1", "3", "1.5", ""])
def test_invalid_round_limit_returns_error_before_evolution(
    job, monkeypatch, value
):
  _, report = job
  monkeypatch.setenv("EVOLUTION_MAX_ROUNDS", value)
  generation = Mock()
  monkeypatch.setattr(evolve, "evolve", generation)
  result = tools.run_evolution(str(report), "allowed", candidates=1)
  assert result["status"] == "error"
  assert "0 to 2" in result["error"]
  assert not tools._rounds_run
  generation.assert_not_called()


def test_single_candidate_provides_score_artifact_directory(
    job, tmp_path, monkeypatch
):
  _, report = job
  generation = Mock(return_value="selected")
  monkeypatch.setattr(evolve, "evolve", generation)
  run_dir = tmp_path / "run"
  result = tools.run_evolution(
      str(report), "allowed", run_dir=str(run_dir), candidates=1
  )
  assert result["status"] == "success"
  assert generation.call_args.kwargs["candidates_dir"] == str(
      run_dir / "candidates"
  )
  assert generation.call_args.kwargs["incumbent_score"] is None
