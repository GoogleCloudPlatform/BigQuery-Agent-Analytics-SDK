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


# Tests that assert limits on measured CPU time. CI runs these in one process
# after all parallel tests, because other workers make the measurements noisy.
SLICE1_FILE = "test_trajectory_extractor_and_agent.py"
SLICE1_SERIAL_TESTS = (
    "PromptsScenariosAndRunnerTest::test_multiline_unterminated_quotes_unified_kv_parity_and_bomb_perf",
    "PromptsScenariosAndRunnerTest::test_preceding_word_perf_and_repr_escaped_dotted_numbered_keys",
    "PromptsScenariosAndRunnerTest::test_token_aware_kv_scanner_perf_int_guard_and_cookie_headers",
    "PromptsScenariosAndRunnerTest::test_dotted_path_perf_json_escapes_quoted_inner_kv_cookies_and_multiline",
    "PromptsScenariosAndRunnerTest::test_dotted_keys_even_backslash_cookie_scanner_and_post_budget_json",
    "PromptsScenariosAndRunnerTest::test_json_escape_boundaries_cookie_routing_dotted_keys_and_stray_quotes",
    "PromptsScenariosAndRunnerTest::test_quote_hijack_guards_quoted_is_are_3bs_cookies_and_hot_path_perf",
    "PromptsScenariosAndRunnerTest::test_stray_quote_kv_values_depth2_escapes_cookie_kv_boundaries_and_3bs_routing",
    "PromptsScenariosAndRunnerTest::test_post_budget_nl_json_scalars_mismatched_quotes_path_headers_and_linear_unescape",
    "PromptsScenariosAndRunnerTest::test_p1_json_bounds_error_parity_colon_eq_chains_and_url_amp",
    "PromptsScenariosAndRunnerTest::test_scrub_linear_scaling_prose_and_unclosed_quotes",
    "PromptsScenariosAndRunnerTest::test_scrub_linear_scaling_nested_json_candidates",
    "PromptsScenariosAndRunnerTest::test_scrub_linear_scaling_escaped_quotes_and_continuations",
    "PromptsScenariosAndRunnerTest::test_scrub_linear_scaling_long_mismatched_and_pretty_bombs",
    "PromptsScenariosAndRunnerTest::test_scrubber_b64_chains_urls_semicolon_mime_cookies_json_depth_counts_and_tails",
    "PromptsScenariosAndRunnerTest::test_scrubber_json_keys_dups_deep_arrays_and_colon_leaves",
    "PromptsScenariosAndRunnerTest::test_scrubber_key_collisions_data_keys_unknown_colon_and_depth1_arrays",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_pem_fallback_dup_json_and_count_policy",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_iterative_chains_status_urls_and_stoppers",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_markov_prose_nested_diag_and_unclosed_guards",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_bool_attrs_prose_json_quoted_cards_and_diag_loops",
    "PromptsScenariosAndRunnerTest::test_scrubber_set_cookie_lead_flags_repr_containers_and_diag_kv",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_apostrophes_quote_repr_and_comma_failures",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_line_map_cap_parity_trailing_tokens_and_linear_repr",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_bounded_depth_quote_sync_and_container_allowlist",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_escaped_quote_outer_paren_diag_words_and_apostrophes",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_outer_parens_diag_codes_prose_and_64k_scaling",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_local_edq_query_urls_errno_and_standalone_allowlist",
    "PromptsScenariosAndRunnerTest::test_scrubber_cookie_linear_edq_memo_and_mid_chain_scaling",
    "PromptsScenariosAndRunnerTest::test_cookie_header_fail_closed_mid_whitespace_eq_containers_and_edq_memo",
    "PromptsScenariosAndRunnerTest::test_cookie_header_spaced_diag_quoted_lead_perf_and_compound_codes",
    "PromptsScenariosAndRunnerTest::test_pem_fragments_large_dup_keys_unicode_spaces_bare_jwt_and_bool_parity",
    "PromptsScenariosAndRunnerTest::test_pem_control_segment_scaling",
    "PromptsScenariosAndRunnerTest::test_pem_numeric_status_tail_restoration_scales_and_handles_depth",
    "PromptsScenariosAndRunnerTest::test_uppercase_letter_after_backslash_does_not_raise",
    "PromptsScenariosAndRunnerTest::test_lowercase_key_after_windows_path_segment_is_redacted",
    "PromptsScenariosAndRunnerTest::test_quoted_value_after_windows_path_key_is_redacted",
)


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


def _slice1_partition() -> tuple[list[str], list[str]]:
  """Returns the parallel and serial test IDs of the slice 1 suite."""
  test_path = DEMO_TESTS_DIR / SLICE1_FILE
  if not test_path.exists():
    pytest.skip(f"{SLICE1_FILE} not present yet")
  collected = _demo_pytest("--collect-only", str(test_path))
  prefix = f"{test_path.relative_to(REPO_ROOT).as_posix()}::"
  test_ids = [
      line for line in collected.splitlines() if line.startswith(prefix)
  ]
  # No test may be lost between pytest's list and the groups, and no group may
  # be empty: pytest without arguments runs this repository's whole suite.
  assert f"\n{len(test_ids)} tests collected" in collected, collected
  assert len(set(test_ids)) == len(test_ids)
  assert SLICE1_SERIAL_TESTS
  assert len(set(SLICE1_SERIAL_TESTS)) == len(SLICE1_SERIAL_TESTS)
  names = {test_id[len(prefix) :] for test_id in test_ids}
  missing = set(SLICE1_SERIAL_TESTS) - names
  assert not missing, f"{SLICE1_FILE} has no {sorted(missing)}"
  serial_names = set(SLICE1_SERIAL_TESTS)
  parallel = [t for t in test_ids if t[len(prefix) :] not in serial_names]
  serial = [t for t in test_ids if t[len(prefix) :] in serial_names]
  assert len(parallel) + len(serial) == len(test_ids)
  return parallel, serial


def _run_demo_pytest_module(test_filename: str) -> None:
  """Runs every test of a demo test file."""
  test_path = DEMO_TESTS_DIR / test_filename
  if not test_path.exists():
    pytest.skip(f"{test_filename} not present yet")
  _demo_pytest(str(test_path))


@pytest.mark.parametrize("shard", range(SLICE1_SHARDS))
def test_slice1_trajectory_extractor_and_agent(shard: int) -> None:
  parallel, _ = _slice1_partition()
  assert len(parallel) >= SLICE1_SHARDS
  _demo_pytest(*parallel[shard::SLICE1_SHARDS])


@pytest.mark.serial
def test_slice1_timing() -> None:
  _, serial = _slice1_partition()
  assert serial
  _demo_pytest("-p", "no:xdist", *serial)


def test_slice2_router_sql_and_patterns() -> None:
  _run_demo_pytest_module("test_router_sql_and_patterns.py")


def test_slice3_showcase_html_and_hygiene() -> None:
  assert (DEMO_TESTS_DIR / "test_showcase_html_and_hygiene.py").exists()
  _run_demo_pytest_module("test_showcase_html_and_hygiene.py")
