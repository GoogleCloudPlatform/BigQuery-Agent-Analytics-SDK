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

"""Tests for Python UDF SQL generation."""

import pytest

from bigquery_agent_analytics.udf_sql_templates import ALL_UDFS
from bigquery_agent_analytics.udf_sql_templates import generate_all_udfs
from bigquery_agent_analytics.udf_sql_templates import generate_udf
from bigquery_agent_analytics.udf_sql_templates import list_udfs
from bigquery_agent_analytics.udf_sql_templates import UDF_NAMES

PROJECT = "test-project"
DATASET = "analytics"

TOTAL_UDFS = 11  # 4 Tier 1 + 6 Tier 2 + 1 Tier 4


# ------------------------------------------------------------------ #
# Registry                                                             #
# ------------------------------------------------------------------ #


class TestRegistry:

  def test_all_udfs_count(self):
    assert len(ALL_UDFS) == TOTAL_UDFS

  def test_udf_names_count(self):
    assert len(UDF_NAMES) == TOTAL_UDFS

  def test_names_unique(self):
    assert len(set(UDF_NAMES)) == len(UDF_NAMES)

  def test_all_names_prefixed(self):
    for name in UDF_NAMES:
      assert name.startswith("bqaa_"), f"{name} missing bqaa_ prefix"

  def test_tier1_event_semantics(self):
    tier1 = [
        "bqaa_is_error_event",
        "bqaa_tool_outcome",
        "bqaa_extract_response_text",
        "bqaa_normalize_event_label",
    ]
    for name in tier1:
      assert name in UDF_NAMES, f"Missing Tier 1 UDF: {name}"

  def test_tier4_string_envelope(self):
    assert "bqaa_eval_summary_json" in UDF_NAMES

  def test_tier2_score_kernels(self):
    tier2 = [
        "bqaa_score_latency",
        "bqaa_score_error_rate",
        "bqaa_score_turn_count",
        "bqaa_score_token_efficiency",
        "bqaa_score_ttft",
        "bqaa_score_cost",
    ]
    for name in tier2:
      assert name in UDF_NAMES, f"Missing Tier 2 UDF: {name}"


# ------------------------------------------------------------------ #
# generate_udf                                                        #
# ------------------------------------------------------------------ #


class TestGenerateUdf:

  def test_unknown_name_raises(self):
    with pytest.raises(ValueError, match="bogus"):
      generate_udf("bogus", PROJECT, DATASET)

  @pytest.mark.parametrize("name", UDF_NAMES)
  def test_generates_valid_ddl(self, name):
    sql = generate_udf(name, PROJECT, DATASET)
    assert "CREATE OR REPLACE FUNCTION" in sql
    assert f"`{PROJECT}.{DATASET}.{name}`" in sql
    assert "LANGUAGE python" in sql
    assert "RETURNS" in sql

  @pytest.mark.parametrize("name", UDF_NAMES)
  def test_has_entry_point(self, name):
    sql = generate_udf(name, PROJECT, DATASET)
    assert f"entry_point = '{name}'" in sql

  @pytest.mark.parametrize("name", UDF_NAMES)
  def test_has_runtime_version(self, name):
    sql = generate_udf(name, PROJECT, DATASET)
    assert "runtime_version = 'python-3.11'" in sql

  @pytest.mark.parametrize("name", UDF_NAMES)
  def test_has_description(self, name):
    sql = generate_udf(name, PROJECT, DATASET)
    assert "description =" in sql

  @pytest.mark.parametrize("name", UDF_NAMES)
  def test_body_contains_def(self, name):
    sql = generate_udf(name, PROJECT, DATASET)
    assert f"def {name}(" in sql

  def test_latency_return_type(self):
    sql = generate_udf("bqaa_score_latency", PROJECT, DATASET)
    assert "RETURNS FLOAT64" in sql

  def test_is_error_return_type(self):
    sql = generate_udf("bqaa_is_error_event", PROJECT, DATASET)
    assert "RETURNS BOOL" in sql

  def test_tool_outcome_return_type(self):
    sql = generate_udf("bqaa_tool_outcome", PROJECT, DATASET)
    assert "RETURNS STRING" in sql

  def test_extract_response_return_type(self):
    sql = generate_udf("bqaa_extract_response_text", PROJECT, DATASET)
    assert "RETURNS STRING" in sql

  def test_cost_has_five_params(self):
    sql = generate_udf("bqaa_score_cost", PROJECT, DATASET)
    assert "input_tokens INT64" in sql
    assert "output_tokens INT64" in sql
    assert "max_cost_usd FLOAT64" in sql
    assert "input_cost_per_1k FLOAT64" in sql
    assert "output_cost_per_1k FLOAT64" in sql

  def test_normalize_event_label_return_type(self):
    sql = generate_udf("bqaa_normalize_event_label", PROJECT, DATASET)
    assert "RETURNS STRING" in sql

  def test_eval_summary_json_return_type(self):
    sql = generate_udf("bqaa_eval_summary_json", PROJECT, DATASET)
    assert "RETURNS STRING" in sql

  def test_eval_summary_json_has_threshold_params(self):
    sql = generate_udf("bqaa_eval_summary_json", PROJECT, DATASET)
    assert "threshold_ms FLOAT64" in sql
    assert "max_error_rate FLOAT64" in sql
    assert "max_turns INT64" in sql
    assert "max_tokens INT64" in sql
    assert "ttft_threshold_ms FLOAT64" in sql
    assert "max_cost_usd FLOAT64" in sql

  def test_eval_summary_json_uses_json(self):
    sql = generate_udf("bqaa_eval_summary_json", PROJECT, DATASET)
    assert "import json" in sql


# ------------------------------------------------------------------ #
# generate_all_udfs                                                    #
# ------------------------------------------------------------------ #


class TestGenerateAllUdfs:

  def test_contains_all_names(self):
    sql = generate_all_udfs(PROJECT, DATASET)
    for name in UDF_NAMES:
      assert f".{name}`" in sql, f"Missing UDF: {name}"

  def test_total_create_statements(self):
    sql = generate_all_udfs(PROJECT, DATASET)
    assert sql.count("CREATE OR REPLACE FUNCTION") == TOTAL_UDFS

  def test_custom_separator(self):
    sql = generate_all_udfs(PROJECT, DATASET, separator="\n---\n")
    assert "---" in sql

  def test_different_project_dataset(self):
    sql = generate_all_udfs("my-proj", "my_ds")
    assert "`my-proj.my_ds." in sql
    assert PROJECT not in sql


# ------------------------------------------------------------------ #
# list_udfs                                                            #
# ------------------------------------------------------------------ #


class TestListUdfs:

  def test_returns_list(self):
    result = list_udfs()
    assert isinstance(result, list)
    assert len(result) == TOTAL_UDFS

  def test_dict_keys(self):
    for entry in list_udfs():
      assert "name" in entry
      assert "params" in entry
      assert "return_type" in entry
      assert "description" in entry

  def test_names_match_registry(self):
    names = [e["name"] for e in list_udfs()]
    assert names == UDF_NAMES


# ------------------------------------------------------------------ #
# Body parity: inline bodies must match udf_kernels logic              #
# ------------------------------------------------------------------ #


class TestBodyParity:
  """Verify that the inlined UDF bodies produce the same results
  as the shared udf_kernels functions by exec'ing the body and
  calling the function."""

  def _exec_udf(self, name):
    """Extract and exec the UDF body, return the callable."""
    import textwrap

    sql = generate_udf(name, PROJECT, DATASET)
    # Extract body between AS r""" and """;
    start = sql.index('AS r"""') + len('AS r"""')
    end = sql.index('""";')
    body = textwrap.dedent(sql[start:end])
    ns = {}
    exec(body, ns)  # noqa: S102
    return ns[name]

  def test_is_error_event_parity(self):
    from bigquery_agent_analytics.udf_kernels import is_error_event

    fn = self._exec_udf("bqaa_is_error_event")
    cases = [
        ("TOOL_ERROR", None, "OK"),
        ("LLM_REQUEST", None, "OK"),
        ("LLM_REQUEST", "oops", "OK"),
        ("LLM_REQUEST", None, "ERROR"),
    ]
    for et, em, st in cases:
      assert fn(et, em, st) == is_error_event(et, em, st)

  def test_is_error_event_parity_pandas_values(self):
    from bigquery_agent_analytics.udf_kernels import is_error_event

    pd = pytest.importorskip("pandas")
    fn = self._exec_udf("bqaa_is_error_event")
    cases = [
        ("LLM_REQUEST", pd.NA, pd.NA),
        ("LLM_REQUEST", "", pd.NA),
    ]
    for et, em, st in cases:
      assert fn(et, em, st) == is_error_event(et, em, st)

  def test_is_error_event_parity_numpy_status(self):
    from bigquery_agent_analytics.udf_kernels import is_error_event

    np = pytest.importorskip("numpy")
    fn = self._exec_udf("bqaa_is_error_event")
    row = ("LLM_REQUEST", None, np.str_("ERROR"))
    assert fn(*row) == is_error_event(*row)

  def test_tool_outcome_parity(self):
    from bigquery_agent_analytics.udf_kernels import tool_outcome

    fn = self._exec_udf("bqaa_tool_outcome")
    cases = [
        ("TOOL_COMPLETED", "OK"),
        ("TOOL_ERROR", "OK"),
        ("TOOL_STARTING", "OK"),
        ("TOOL_COMPLETED", "ERROR"),
    ]
    for et, st in cases:
      assert fn(et, st) == tool_outcome(et, st)

  def test_tool_outcome_parity_pandas_values(self):
    from bigquery_agent_analytics.udf_kernels import tool_outcome

    pd = pytest.importorskip("pandas")
    fn = self._exec_udf("bqaa_tool_outcome")
    assert fn("TOOL_COMPLETED", pd.NA) == tool_outcome("TOOL_COMPLETED", pd.NA)

  def test_extract_response_text_parity(self):
    from bigquery_agent_analytics.udf_kernels import extract_response_text

    fn = self._exec_udf("bqaa_extract_response_text")
    cases = [
        '{"response": "hello"}',
        '{"text_summary": "s"}',
        '{"text": "t"}',
        '{"raw": "r"}',
        "{}",
        None,
        "",
        "not json",
        '{"response": NaN, "text": "fallback"}',
        '{"response": null, "text_summary": NaN, "text": null, "raw": NaN}',
        '{"response": 0, "text": "fallback"}',
        '{"response": "", "text": "fallback"}',
        '{"response": false, "text": "fallback"}',
        "NaN",
        "Infinity",
        "-Infinity",
    ]
    for c in cases:
      assert fn(c) == extract_response_text(c), f"Mismatch: {c}"

  def test_score_latency_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_latency

    fn = self._exec_udf("bqaa_score_latency")
    for avg, thresh in [(0, 5000), (2500, 5000), (5000, 5000), (10000, 5000)]:
      assert fn(avg, thresh) == pytest.approx(score_latency(avg, thresh))

  def test_score_error_rate_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_error_rate

    fn = self._exec_udf("bqaa_score_error_rate")
    for c, e, m in [(0, 0, 0.1), (10, 0, 0.1), (10, 1, 0.1), (100, 5, 0.1)]:
      assert fn(c, e, m) == pytest.approx(score_error_rate(c, e, m))

  def test_score_turn_count_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_turn_count

    fn = self._exec_udf("bqaa_score_turn_count")
    for t, m in [(0, 10), (5, 10), (10, 10), (20, 10)]:
      assert fn(t, m) == pytest.approx(score_turn_count(t, m))

  def test_score_token_efficiency_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_token_efficiency

    fn = self._exec_udf("bqaa_score_token_efficiency")
    for t, m in [(0, 50000), (25000, 50000), (50000, 50000)]:
      assert fn(t, m) == pytest.approx(score_token_efficiency(t, m))

  def test_score_ttft_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_ttft

    fn = self._exec_udf("bqaa_score_ttft")
    for a, t in [(0, 1000), (500, 1000), (1000, 1000)]:
      assert fn(a, t) == pytest.approx(score_ttft(a, t))

  def test_score_cost_parity(self):
    from bigquery_agent_analytics.udf_kernels import score_cost

    fn = self._exec_udf("bqaa_score_cost")
    cases = [
        (0, 0, 1.0, 0.00025, 0.00125),
        (10000, 10000, 1.0, 0.00025, 0.00125),
        (1000, 1000, 0.01, 0.001, 0.002),
    ]
    for args in cases:
      assert fn(*args) == pytest.approx(score_cost(*args))

  def test_normalize_event_label_parity(self):
    from bigquery_agent_analytics.event_semantics import ALL_KNOWN_EVENT_TYPES
    from bigquery_agent_analytics.udf_kernels import _EVENT_LABEL_MAP
    from bigquery_agent_analytics.udf_kernels import normalize_event_label

    fn = self._exec_udf("bqaa_normalize_event_label")
    for ev, expected in _EVENT_LABEL_MAP.items():
      assert fn(ev) == expected, f"Mismatch for {ev}"
      assert fn(ev) == normalize_event_label(ev), f"Mismatch for {ev}"
    for ev in (*ALL_KNOWN_EVENT_TYPES, "UNKNOWN", "", None):
      assert fn(ev) == normalize_event_label(ev), f"Mismatch for {ev}"

  def test_eval_summary_json_parity(self):
    import json

    from bigquery_agent_analytics.udf_kernels import eval_summary_json

    fn = self._exec_udf("bqaa_eval_summary_json")
    args = (
        2500.0,  # avg_latency_ms
        10,  # tool_calls
        1,  # tool_errors
        5,  # turn_count
        25000,  # total_tokens
        500.0,  # avg_ttft_ms
        10000,  # input_tokens
        10000,  # output_tokens
        5000.0,  # threshold_ms
        0.1,  # max_error_rate
        10,  # max_turns
        50000,  # max_tokens
        1000.0,  # ttft_threshold_ms
        2.0,  # max_cost_usd
        0.00025,  # input_cost_per_1k
        0.00125,  # output_cost_per_1k
    )
    udf_result = json.loads(fn(*args))
    kernel_result = json.loads(eval_summary_json(*args))
    for key in [
        "latency",
        "error_rate",
        "turn_count",
        "token_efficiency",
        "ttft",
        "cost",
    ]:
      assert udf_result[key] == pytest.approx(
          kernel_result[key]
      ), f"Mismatch for {key}"
    assert udf_result["passed"] == kernel_result["passed"]

  def test_eval_summary_json_all_perfect(self):
    import json

    fn = self._exec_udf("bqaa_eval_summary_json")
    result = json.loads(
        fn(
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            2.0,
            0.00025,
            0.00125,
        )
    )
    for key in [
        "latency",
        "error_rate",
        "turn_count",
        "token_efficiency",
        "ttft",
        "cost",
    ]:
      assert result[key] == 1.0
    assert result["passed"] is True

  def test_eval_summary_json_all_worst(self):
    import json

    fn = self._exec_udf("bqaa_eval_summary_json")
    result = json.loads(
        fn(
            99999.0,
            10,
            10,
            999,
            999999,
            99999.0,
            999999,
            999999,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            0.01,
            0.001,
            0.002,
        )
    )
    for key in [
        "latency",
        "error_rate",
        "turn_count",
        "token_efficiency",
        "ttft",
        "cost",
    ]:
      assert result[key] == 0.0
    assert result["passed"] is False

  def test_udf_null_zero_budget_and_non_finite_parity(self):
    import json

    is_err = self._exec_udf("bqaa_is_error_event")
    assert is_err(None, None, None) is False

    err_rate = self._exec_udf("bqaa_score_error_rate")
    assert err_rate(5, 0, 0.0) == 1.0
    assert err_rate(5, -1, 0.1) == 1.0
    assert err_rate(5, -1, 0.0) == 1.0
    assert err_rate(None, None, 0.1) == 1.0

    latency = self._exec_udf("bqaa_score_latency")
    assert latency(None, 5000.0) == 1.0
    assert latency(float("nan"), 5000.0) == 0.0
    assert latency(float("-inf"), 5000.0) == 0.0

    error_rate = self._exec_udf("bqaa_score_error_rate")
    assert error_rate(float("inf"), 5, 0.1) == 0.0
    assert error_rate(float("-inf"), 5, 0.1) == 0.0
    assert error_rate(10, float("-inf"), 0.1) == 0.0

    turn_count = self._exec_udf("bqaa_score_turn_count")
    assert turn_count(None, 10) == 1.0
    assert turn_count(float("-inf"), 10) == 0.0

    token_eff = self._exec_udf("bqaa_score_token_efficiency")
    assert token_eff(None, 50000) == 1.0
    assert token_eff(float("-inf"), 50000) == 0.0

    ttft = self._exec_udf("bqaa_score_ttft")
    assert ttft(None, 1000.0) == 1.0
    assert ttft(float("-inf"), 1000.0) == 0.0

    cost = self._exec_udf("bqaa_score_cost")
    assert cost(None, None, 2.0, 0.00025, 0.00125) == 1.0
    assert cost(float("inf"), 0, 1.0, 0.0, 0.0) == 0.0
    assert cost(10**18, 0, 1.0, -1e300, 0.0) == 0.0
    assert cost(10_000_000, 10_000_000, 0.01, None, None) == 0.0
    assert cost(1000, 0, 1.0, None, 0.00125) == 0.0
    assert cost(0, 1000, 1.0, 0.00025, None) == 0.0
    assert cost(0, 0, 0.01, None, None) == 1.0
    assert cost(0, 1000, 0.01, None, 0.001) == pytest.approx(0.9)

    # +inf thresholds/budgets fail closed (0.0) across all standalone SQL UDFs
    assert latency(1e9, float("inf")) == 0.0
    assert error_rate(10, 9, float("inf")) == 0.0
    assert turn_count(5, float("inf")) == 0.0
    assert token_eff(1000, float("inf")) == 0.0
    assert ttft(500.0, float("inf")) == 0.0
    assert cost(10**15, 10**15, float("inf"), 0.00025, 0.00125) == 0.0

    summary = self._exec_udf("bqaa_eval_summary_json")
    raw = summary(
        float("nan"),
        5,
        0,
        None,
        None,
        None,
        None,
        None,
        5000.0,
        0.0,
        10,
        50000,
        1000.0,
        2.0,
        0.00015,
        0.0006,
    )
    assert "NaN" not in raw
    parsed = json.loads(raw)
    assert parsed["latency"] == 0.0
    assert parsed["error_rate"] == 1.0
    assert parsed["cost"] == 1.0
    assert parsed["passed"] is False

    # Embedded helpers in bqaa_eval_summary_json fail closed on -inf and NULL prices
    parsed_neg_inf = json.loads(
        summary(
            float("-inf"),
            float("inf"),
            5,
            float("-inf"),
            float("-inf"),
            float("-inf"),
            10_000_000,
            10_000_000,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            0.01,
            None,
            None,
        )
    )
    for key in (
        "latency",
        "error_rate",
        "turn_count",
        "token_efficiency",
        "ttft",
        "cost",
    ):
      assert parsed_neg_inf[key] == 0.0
    assert parsed_neg_inf["passed"] is False

    # Embedded _score_cost in bqaa_eval_summary_json: one-sided NULL prices,
    # zero-token NULL price, and -inf cost overflow
    parsed_null_ic = json.loads(
        summary(
            0,
            0,
            0,
            0,
            0,
            0,
            1000,
            0,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            1.0,
            None,
            0.00125,
        )
    )
    assert parsed_null_ic["cost"] == 0.0
    assert parsed_null_ic["passed"] is False

    parsed_null_oc = json.loads(
        summary(
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            1000,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            1.0,
            0.00025,
            None,
        )
    )
    assert parsed_null_oc["cost"] == 0.0
    assert parsed_null_oc["passed"] is False

    parsed_zero_tok_null = json.loads(
        summary(
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            1000,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            0.01,
            None,
            0.001,
        )
    )
    assert parsed_zero_tok_null["cost"] == pytest.approx(0.9)
    assert parsed_zero_tok_null["passed"] is True

    parsed_cost_neg_inf = json.loads(
        summary(
            0,
            0,
            0,
            0,
            0,
            0,
            10**18,
            0,
            5000.0,
            0.1,
            10,
            50000,
            1000.0,
            1.0,
            -1e300,
            0.0,
        )
    )
    assert parsed_cost_neg_inf["cost"] == 0.0
    assert parsed_cost_neg_inf["passed"] is False

    # Embedded helpers in bqaa_eval_summary_json fail closed on +inf budgets
    parsed_inf_budget = json.loads(
        summary(
            1e9,
            10,
            9,
            5,
            1000,
            500.0,
            10**15,
            10**15,
            float("inf"),
            float("inf"),
            float("inf"),
            float("inf"),
            float("inf"),
            float("inf"),
            0.00025,
            0.00125,
        )
    )
    for key in (
        "latency",
        "error_rate",
        "turn_count",
        "token_efficiency",
        "ttft",
        "cost",
    ):
      assert parsed_inf_budget[key] == 0.0
    assert parsed_inf_budget["passed"] is False

  def test_generate_udf_validates_project_and_dataset(self):
    from pathlib import Path
    import re

    from bigquery_agent_analytics.udf_sql_templates import generate_all_udfs
    from bigquery_agent_analytics.udf_sql_templates import generate_udf

    # Valid GCP project IDs, domain-scoped projects, and template placeholders
    assert "`my-project.analytics.bqaa_is_error_event`" in generate_udf(
        "bqaa_is_error_event", "my-project", "analytics"
    )
    assert "`example.com:my-project.analytics_1.bqaa_is_error_event`" in (
        generate_udf(
            "bqaa_is_error_event", "example.com:my-project", "analytics_1"
        )
    )
    assert "`PROJECT.UDF_DATASET.bqaa_is_error_event`" in generate_udf(
        "bqaa_is_error_event", "PROJECT", "UDF_DATASET"
    )

    # Invalid / injectable identifiers are rejected
    for bad_project in (
        "p`; DROP TABLE x; --",
        "bad project",
        "",
        "bad.proj",
        "my-project\n",
    ):
      with pytest.raises(ValueError, match="project"):
        generate_udf("bqaa_is_error_event", bad_project, "analytics")
      with pytest.raises(ValueError, match="project"):
        generate_all_udfs(bad_project, "analytics")

    for bad_dataset in (
        "d.e",
        "d`; DROP TABLE x; --",
        "bad-dataset",
        "",
        "analytics\n",
    ):
      with pytest.raises(ValueError, match="dataset"):
        generate_udf("bqaa_is_error_event", "my-project", bad_dataset)
      with pytest.raises(ValueError, match="dataset"):
        generate_all_udfs("my-project", bad_dataset)

    # Example SQL guards input_tokens and output_tokens with COALESCE(..., 0)
    example_sql = (
        Path(__file__).resolve().parent.parent
        / "examples"
        / "python_udf_eval_summary.sql"
    ).read_text(encoding="utf-8")
    for col in ("input_tokens", "output_tokens"):
      matches = re.findall(
          rf"SUM\(COALESCE\((?:(?!AS {col}).)*?,\s*0\s*\)\)\s+AS\s+{col}",
          example_sql,
          flags=re.DOTALL,
      )
      assert (
          len(matches) == 2
      ), f"Expected 2 zero-coalesced {col} in example SQL"
