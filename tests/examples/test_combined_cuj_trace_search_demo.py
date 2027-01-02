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

"""Root CI pytest entry point for examples/combined_cuj_trace_search_demo."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_DIR = REPO_ROOT / "examples" / "combined_cuj_trace_search_demo"
DEMO_TESTS_DIR = DEMO_DIR / "tests"


# In one process the slice 1 suite takes 10 to 23 minutes on a CI runner. Its
# tests are dealt out to this many pytest processes, which pytest-xdist can run
# at the same time. More of them would not finish sooner: the longest test
# alone is about a quarter of the suite.
SLICE1_SHARDS = 8


def _demo_pytest(*args: str) -> str:
  """Runs pytest in an isolated subprocess with clean PYTHONPATH."""
  env = os.environ.copy()
  # The caller's options and colors would change the output that is read below.
  for name in ("PYTEST_ADDOPTS", "FORCE_COLOR", "PY_COLORS"):
    env.pop(name, None)
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  env["PYTHONSAFEPATH"] = "1"
  src_dir = REPO_ROOT / "src"
  existing_pp = env.get("PYTHONPATH", "")
  pp_parts = [str(DEMO_DIR), str(src_dir)]
  if existing_pp:
    pp_parts.append(existing_pp)
  env["PYTHONPATH"] = os.pathsep.join(pp_parts)

  options = ["--tb=short", "-q", "--color=no", "-o", "addopts="]
  options += ["-p", "no:cacheprovider"]
  proc = subprocess.run(
      [sys.executable, "-m", "pytest", *options, *args],
      cwd=str(REPO_ROOT),
      env=env,
      capture_output=True,
      text=True,
      check=False,
  )
  assert (
      proc.returncode == 0
  ), f"{args} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
  return proc.stdout


def _run_demo_pytest_module(
    test_filename: str, shard: int = 0, shards: int = 1
) -> None:
  """Runs every `shards`-th test of a demo test file, from number `shard`."""
  test_path = DEMO_TESTS_DIR / test_filename
  if not test_path.exists():
    pytest.skip(f"{test_filename} not present yet")
  if shards == 1:
    _demo_pytest(str(test_path))
    return
  collected = _demo_pytest("--collect-only", str(test_path))
  prefix = f"{test_path.relative_to(REPO_ROOT).as_posix()}::"
  test_ids = [
      line for line in collected.splitlines() if line.startswith(prefix)
  ]
  # No test may be lost between pytest's list and the shards, and no shard may
  # be empty: pytest without arguments runs this repository's whole suite.
  assert f"\n{len(test_ids)} tests collected" in collected, collected
  assert len(test_ids) >= shards
  _demo_pytest(*test_ids[shard::shards])


@pytest.mark.parametrize("shard", range(SLICE1_SHARDS))
def test_slice1_trajectory_extractor_and_agent(shard: int) -> None:
  _run_demo_pytest_module(
      "test_trajectory_extractor_and_agent.py", shard, SLICE1_SHARDS
  )


def test_slice2_router_sql_and_patterns() -> None:
  _run_demo_pytest_module("test_router_sql_and_patterns.py")


def test_slice3_showcase_html_and_hygiene() -> None:
  assert (DEMO_TESTS_DIR / "test_showcase_html_and_hygiene.py").exists()
  _run_demo_pytest_module("test_showcase_html_and_hygiene.py")
