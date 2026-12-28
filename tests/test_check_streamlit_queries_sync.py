"""Unit and regression tests for scripts/check_streamlit_queries_sync.py."""

import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPOSITORY_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
  sys.path.insert(0, str(SCRIPTS_DIR))

import check_streamlit_queries_sync

_DISPLAY_ERROR_MESSAGE = (
    f'IF({check_streamlit_queries_sync.queries.HAS_ERROR_MESSAGE.format(p="")},'
    " error_message, NULL) AS error_message"
)


def run_check_with_patch(query_filename: str, patched_sql: str):
  original_get_query = check_streamlit_queries_sync.get_streamlit_query

  def mock_get_query(filename, window=None):
    if filename == query_filename:
      return patched_sql
    return original_get_query(filename, window)

  with patch(
      "check_streamlit_queries_sync.get_streamlit_query",
      side_effect=mock_get_query,
  ):
    stderr_capture = io.StringIO()
    with patch("sys.stderr", stderr_capture):
      with pytest.raises(SystemExit) as exc_info:
        check_streamlit_queries_sync.main()
      return exc_info.value.code, stderr_capture.getvalue()


def test_baseline_check():
  """All shipped Streamlit SQL builders match canonical Grafana SQL."""
  stderr_capture = io.StringIO()
  stdout_capture = io.StringIO()
  with patch("sys.stderr", stderr_capture), patch("sys.stdout", stdout_capture):
    with pytest.raises(SystemExit) as exc_info:
      check_streamlit_queries_sync.main()
    assert exc_info.value.code == 0
  expected_msg = (
      f"All {len(check_streamlit_queries_sync.CANONICAL_QUERIES)} Streamlit"
      " dashboard queries match canonical Grafana SQL."
  )
  assert expected_msg in stdout_capture.getvalue()

  # Direct CLI entrypoint (__main__)
  cli_res = subprocess.run(
      [sys.executable, str(SCRIPTS_DIR / "check_streamlit_queries_sync.py")],
      capture_output=True,
      text=True,
      check=False,
  )
  assert cli_res.returncode == 0
  assert expected_msg in cli_res.stdout


def test_package_import_does_not_add_scripts_dir_to_sys_path():
  env = os.environ.copy()
  env.pop("PYTHONPATH", None)
  env.pop("PYTHONSAFEPATH", None)
  result = subprocess.run(
      [
          sys.executable,
          "-c",
          """
import sys

import scripts.check_streamlit_queries_sync

if sys.argv[1] in sys.path:
  raise SystemExit(f"scripts/ added to sys.path: {sys.path}")
""",
          str(SCRIPTS_DIR),
      ],
      cwd=REPOSITORY_ROOT,
      env=env,
      capture_output=True,
      text=True,
      check=False,
  )
  assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    sys.version_info < (3, 11), reason="PYTHONSAFEPATH requires Python 3.11+"
)
def test_streamlit_cli_with_safe_path(monkeypatch):
  monkeypatch.delenv("PYTHONPATH", raising=False)
  monkeypatch.setenv("PYTHONSAFEPATH", "1")
  result = subprocess.run(
      [sys.executable, "scripts/check_streamlit_queries_sync.py"],
      cwd=REPOSITORY_ROOT,
      capture_output=True,
      text=True,
      check=False,
  )
  assert result.returncode == 0, result.stderr


def test_optional_dependency_stubs_do_not_leak():
  result = subprocess.run(
      [
          sys.executable,
          "-c",
          """
import sys

missing = {"streamlit", "plotly"}

class BlockOptionalDependencies:
  def find_spec(self, fullname, path=None, target=None):
    if fullname in missing:
      raise ModuleNotFoundError(fullname, name=fullname)

sys.meta_path.insert(0, BlockOptionalDependencies())
import check_streamlit_queries_sync

assert missing.isdisjoint(sys.modules), missing.intersection(sys.modules)
""",
      ],
      cwd=SCRIPTS_DIR,
      capture_output=True,
      text=True,
      check=False,
  )
  assert result.returncode == 0, result.stderr


@pytest.fixture
def grafana_llm_sql():
  path = check_streamlit_queries_sync.QUERIES_DIRECTORY / "llm_calls_total.sql"
  assert path.is_file()
  sql = path.read_text(encoding="utf-8")
  assert sql.strip(), f"No SQL read from {path}"
  return sql


@pytest.mark.parametrize(
    ("pattern", "replacement"),
    [
        (r"/\s*1e6(?=\s*\*\s*\$\{price_per_1m_input_tokens\})", ""),
        (r"\$\{price_per_1m_input_tokens\}", "${price_per_1m_output_tokens}"),
        (r"/\s*1e6(?=\s*\*\s*\$\{price_per_1m_output_tokens\})", ""),
        (r"\$\{price_per_1m_output_tokens\}", "${price_per_1m_input_tokens}"),
    ],
    ids=[
        "missing-input-divisor",
        "output-price-for-input",
        "missing-output-divisor",
        "input-price-for-output",
    ],
)
def test_grafana_cost_formula_drift(grafana_llm_sql, pattern, replacement):
  filename = "llm_calls_total.sql"
  normalize = check_streamlit_queries_sync.normalize_query
  streamlit_sql = check_streamlit_queries_sync.get_streamlit_query(filename)
  expected = normalize(streamlit_sql, filename)
  assert normalize(grafana_llm_sql, filename) == expected
  mutated_sql, replacements = re.subn(pattern, replacement, grafana_llm_sql)
  assert replacements == 1
  assert normalize(mutated_sql, filename) != expected


@pytest.fixture
def grafana_queries_dir(tmp_path):
  queries_dir = tmp_path / "queries"
  shutil.copytree(check_streamlit_queries_sync.QUERIES_DIRECTORY, queries_dir)
  return queries_dir


@pytest.mark.parametrize("outside", [True, False], ids=["outside", "root"])
def test_grafana_query_drift_diff_path(
    grafana_llm_sql, grafana_queries_dir, monkeypatch, capsys, outside
):
  filename = "llm_calls_total.sql"
  original = "COUNTIF(trace_id IS NULL OR span_id IS NULL)"
  replacement = "COUNTIF(trace_id IS NULL AND span_id IS NULL)"
  assert original in grafana_llm_sql
  query_path = grafana_queries_dir / filename
  query_path.write_text(
      grafana_llm_sql.replace(original, replacement, 1), encoding="utf-8"
  )
  monkeypatch.setattr(
      check_streamlit_queries_sync, "QUERIES_DIRECTORY", grafana_queries_dir
  )
  monkeypatch.setattr(
      check_streamlit_queries_sync,
      "REPOSITORY_ROOT",
      (
          grafana_queries_dir.parent / "other_repository"
          if outside
          else grafana_queries_dir
      ),
  )

  with pytest.raises(SystemExit) as exc_info:
    check_streamlit_queries_sync.main()

  assert exc_info.value.code == 1
  stderr_lines = capsys.readouterr().err.splitlines()
  error = f"ERROR: Streamlit query {filename} has drifted from Grafana"
  assert error in stderr_lines
  assert f"--- {query_path if outside else filename}" in stderr_lines
  assert any(
      line.startswith("-") and replacement in line for line in stderr_lines
  )
  assert any(line.startswith("+") and original in line for line in stderr_lines)


@pytest.mark.parametrize(
    "python_flags", [[], ["-O"]], ids=["normal", "optimized"]
)
@pytest.mark.parametrize("count", [0, 2], ids=["missing", "duplicate"])
def test_grafana_cost_projection_count(
    grafana_llm_sql, grafana_queries_dir, count, python_flags
):
  filename = "llm_calls_total.sql"
  mutated_sql, replacements = re.subn(
      r",\s*IFNULL\(SUM\(COALESCE\(usage_prompt_tokens\b"
      r".*?\bAS\s+estimated_cost_usd\b(?=\s*,)",
      lambda match: match[0] * count,
      grafana_llm_sql,
      flags=re.DOTALL,
  )
  assert replacements == 1
  (grafana_queries_dir / filename).write_text(mutated_sql, encoding="utf-8")
  result = subprocess.run(
      [
          sys.executable,
          *python_flags,
          "-c",
          """
from pathlib import Path
import sys

import check_streamlit_queries_sync as checker

checker.QUERIES_DIRECTORY = Path(sys.argv[1])
checker.main()
""",
          str(grafana_queries_dir),
      ],
      cwd=SCRIPTS_DIR,
      capture_output=True,
      text=True,
      check=False,
  )

  assert result.returncode == 1, result.stderr
  assert (
      f"Grafana query {filename} expected exactly one matching "
      f"estimated_cost_usd projection, found {count}"
  ) in result.stderr


def test_grafana_cost_projection_with_line_comments(
    grafana_llm_sql, grafana_queries_dir, monkeypatch, capsys
):
  filename = "llm_calls_total.sql"
  before = "  IFNULL(SUM(COALESCE(usage_prompt_tokens,"
  after = "    AS estimated_cost_usd,\n"
  assert before in grafana_llm_sql and after in grafana_llm_sql
  commented_sql = grafana_llm_sql.replace(before, "-- /*\n" + before, 1)
  commented_sql = commented_sql.replace(after, after + "-- */\n", 1)
  (grafana_queries_dir / filename).write_text(commented_sql, encoding="utf-8")
  monkeypatch.setattr(
      check_streamlit_queries_sync, "QUERIES_DIRECTORY", grafana_queries_dir
  )

  with pytest.raises(SystemExit) as exc_info:
    check_streamlit_queries_sync.main()

  assert exc_info.value.code == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    ("original", "replacement", "expected_code", "expected_error"),
    [
        (
            "  COUNT(DISTINCT CONCAT(trace_id, '|', span_id))\n"
            "    + COUNTIF(trace_id IS NULL OR span_id IS NULL) AS llm_calls,",
            "-- /*\n"
            "  COUNT(DISTINCT CONCAT(trace_id, '|', span_id))\n"
            "    + COUNTIF(trace_id IS NULL OR span_id IS NULL) AS llm_calls,\n"
            "-- */",
            0,
            "",
        ),
        (
            "    AS estimated_cost_usd,\n",
            "    AS estimated_cost_usd,\n-- /*\n"
            "  0 AS estimated_cost_usd,\n-- */\n",
            1,
            "has drifted from Grafana",
        ),
    ],
    ids=["retained-column", "noncanonical-duplicate"],
)
def test_grafana_line_comments_with_block_markers(
    grafana_llm_sql,
    grafana_queries_dir,
    monkeypatch,
    capsys,
    original,
    replacement,
    expected_code,
    expected_error,
):
  filename = "llm_calls_total.sql"
  assert original in grafana_llm_sql
  mutated_sql = grafana_llm_sql.replace(original, replacement, 1)
  (grafana_queries_dir / filename).write_text(mutated_sql, encoding="utf-8")
  monkeypatch.setattr(
      check_streamlit_queries_sync, "QUERIES_DIRECTORY", grafana_queries_dir
  )

  with pytest.raises(SystemExit) as exc_info:
    check_streamlit_queries_sync.main()

  stderr = capsys.readouterr().err
  assert exc_info.value.code == expected_code, stderr
  assert expected_error in stderr


def test_grafana_duplicate_cost_projection_first_in_select(
    grafana_llm_sql, grafana_queries_dir, monkeypatch, capsys
):
  filename = "llm_calls_total.sql"
  cost_column = re.search(
      check_streamlit_queries_sync.ESTIMATED_COST_COLUMN,
      check_streamlit_queries_sync.strip_sql_comments(grafana_llm_sql),
  )
  assert cost_column is not None
  assert "\nSELECT\n" in grafana_llm_sql
  mutated_sql = grafana_llm_sql.replace(
      "\nSELECT\n", f"\nSELECT\n  {cost_column[0]},\n", 1
  )
  (grafana_queries_dir / filename).write_text(mutated_sql, encoding="utf-8")
  monkeypatch.setattr(
      check_streamlit_queries_sync, "QUERIES_DIRECTORY", grafana_queries_dir
  )

  with pytest.raises(SystemExit) as exc_info:
    check_streamlit_queries_sync.main()

  assert exc_info.value.code == 1
  assert (
      f"Grafana query {filename} expected exactly one matching "
      "estimated_cost_usd projection, found 2"
  ) in capsys.readouterr().err


TOKEN_SUMS = {
    kind: (
        f"IFNULL(SUM(COALESCE(usage_{kind}_tokens,\n"
        f"    SAFE_CAST(JSON_VALUE(usage_metadata, '$.{logger_key}') AS INT64),\n"
        f"    SAFE_CAST(JSON_VALUE(usage_metadata, '$.{gemini_key}') AS INT64)))"
        f", 0) AS {kind}_tokens"
    )
    for kind, logger_key, gemini_key in (
        ("prompt", "prompt_tokens", "prompt_token_count"),
        ("completion", "completion_tokens", "candidates_token_count"),
        ("total", "total_tokens", "total_token_count"),
    )
}


@pytest.mark.parametrize(
    ("filename", "old", "new", "expected_token"),
    [
        ("overview_totals.sql", "'_ERROR'", "'_WARNING'", "WARNING"),
        (
            "events_over_time.sql",
            (
                "AND ('___ALL___' IN UNNEST(@session_ids) OR session_id IN"
                " UNNEST(@session_ids))"
            ),
            "",
            "session_ids",
        ),
        (
            "errors_over_time.sql",
            "WHERE ",
            (
                "WHERE AND ('___ALL___' IN UNNEST(@event_types) OR event_type"
                " IN UNNEST(@event_types))\n"
            ),
            "event_types",
        ),
        (
            "llm_latency_percentiles.sql",
            "OFFSET(50)",
            "OFFSET(90)",
            "OFFSET(90)",
        ),
        (
            "tool_usage.sql",
            "`project.dataset.adk_tool_starts`",
            "`project.dataset.adk_tool_completions`",
            "tool_completions",
        ),
        (
            "tool_usage.sql",
            "AS invocations",
            "AS call_count",
            "call_count",
        ),
        (
            "llm_calls_total.sql",
            TOKEN_SUMS["prompt"] + ",",
            "",
            "missing required token column usage_prompt_tokens",
        ),
        (
            "llm_calls_total.sql",
            "'$.total_token_count'",
            "'$.total_tokens'",
            "missing required token column usage_total_tokens",
        ),
        (
            "llm_tokens_over_time.sql",
            "'$.prompt_token_count'",
            "'$.prompt_tokens'",
            "prompt_token_count",
        ),
        (
            "tokens_by_model.sql",
            "'$.candidates_token_count'",
            "'$.completion_tokens'",
            "candidates_token_count",
        ),
        (
            "recent_sessions.sql",
            "'$.usage_metadata.prompt_token_count'",
            "'$.usage_metadata.prompt_tokens'",
            "prompt_token_count",
        ),
        (
            "tool_errors.sql",
            f"  tool_name,\n  {_DISPLAY_ERROR_MESSAGE},\n  agent,\n  session_id\n"
            "FROM `project.dataset.adk_tool_errors`",
            f"  agent,\n  session_id,\n  tool_name,\n  {_DISPLAY_ERROR_MESSAGE}\n"
            "FROM `project.dataset.adk_tool_errors`",
            "tool_name",
        ),
        (
            "trace_detail.sql",
            "  invocation_id,\n",
            "",
            "invocation_id",
        ),
    ],
)
def test_query_drift_detected(filename, old, new, expected_token):
  """Structural or predicate mutations in Streamlit queries fail sync check."""
  original_sql = check_streamlit_queries_sync.get_streamlit_query(filename)
  assert old in original_sql
  altered_sql = original_sql.replace(old, new)
  code, stderr = run_check_with_patch(filename, altered_sql)
  assert code == 1
  assert expected_token in stderr
  if "missing required token column" not in expected_token:
    assert "has drifted from Grafana" in stderr
    queries_label = check_streamlit_queries_sync.QUERIES_DIRECTORY.relative_to(
        REPOSITORY_ROOT
    ).as_posix()
    assert f"--- {queries_label}/{filename}" in stderr.splitlines()


@pytest.mark.parametrize("outside", [True, False], ids=["outside", "in_repo"])
def test_unmapped_query_banner(tmp_path, monkeypatch, capsys, outside):
  directory = tmp_path / "checkout_of_the_sdk" / "grafana" / "queries"
  directory.mkdir(parents=True)
  (directory / "unmapped.sql").write_text("SELECT 1", encoding="utf-8")
  monkeypatch.setattr(
      check_streamlit_queries_sync,
      "REPOSITORY_ROOT",
      tmp_path / "other_repository" if outside else directory.parents[1],
  )

  assert (
      check_streamlit_queries_sync.check_unmapped_canonical_queries(
          directory, set()
      )
      == 1
  )
  lines = capsys.readouterr().err.splitlines()
  border = "  " + "*" * 64
  header = lines[2 : lines.index(border, 2)]
  assert all(len(line) == len(border) and line[-1] == "*" for line in header)
  text = [line[4:-1].rstrip() for line in header]
  title = "ERROR: unmapped SQL files in"
  if outside:
    assert text[0] == title
    assert "".join(text[1:]) == str(directory) + os.sep
  else:
    assert text == [f"{title} grafana/queries/"]


def test_unmapped_and_missing_query_guards(tmp_path):
  """Guards reject unmapped files, unmapped builders, and missing files."""
  # 1. Canonical query directory coverage (non-existent, clean, and unmapped)
  assert (
      check_streamlit_queries_sync.check_unmapped_canonical_queries(
          tmp_path / "does_not_exist", set()
      )
      == 1
  )
  (tmp_path / "overview_totals.sql").write_text("SELECT 1")
  (tmp_path / "var_agent.sql").write_text("SELECT 1")
  assert (
      check_streamlit_queries_sync.check_unmapped_canonical_queries(
          tmp_path, {"overview_totals.sql"}
      )
      == 0
  )

  (tmp_path / "extra_unknown.sql").write_text("SELECT 1")
  (tmp_path / "extra_unknown_2.sql").write_text("SELECT 1")
  assert (
      check_streamlit_queries_sync.check_unmapped_canonical_queries(
          tmp_path, {"overview_totals.sql"}
      )
      == 2
  )

  # 2. Streamlit SQL builder coverage + get_streamlit_query error path
  assert check_streamlit_queries_sync.check_unmapped_streamlit_builders() == 0
  with (
      patch.object(
          check_streamlit_queries_sync.queries,
          "build_brand_new_feature_sql",
          create=True,
          new=lambda refs, window: "SELECT 1",
      ),
      patch.object(
          check_streamlit_queries_sync.queries,
          "build_second_unmapped_sql",
          create=True,
          new=lambda refs, window: "SELECT 1",
      ),
  ):
    assert check_streamlit_queries_sync.check_unmapped_streamlit_builders() == 2

  with pytest.raises(ValueError, match="Unknown query: nonexistent.sql"):
    check_streamlit_queries_sync.get_streamlit_query("nonexistent.sql")

  # 3. Missing canonical query file in main()
  stderr_capture = io.StringIO()
  with (
      patch.dict(
          check_streamlit_queries_sync.CANONICAL_QUERIES,
          {"missing_query.sql": lambda refs, window: "SELECT 1"},
      ),
      patch("sys.stderr", stderr_capture),
  ):
    with pytest.raises(SystemExit) as exc_info:
      check_streamlit_queries_sync.main()
    assert exc_info.value.code != 0
    assert (
        "Missing canonical query missing_query.sql" in stderr_capture.getvalue()
    )


def test_normalize_query_clause_ordering_and_literals():
  """WHERE is order-invariant, SELECT is ordered, and literals keep parens."""
  sql_where_a = """
  SELECT
    tool_name,
    COUNT(*) AS invocations
  FROM `project.dataset.adk_tool_starts`
  WHERE timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"
    AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"
    AND ('___ALL___' IN UNNEST(@agents) OR agent IN UNNEST(@agents))
    AND ('___ALL___' IN UNNEST(@user_ids) OR user_id IN UNNEST(@user_ids))
  GROUP BY tool_name
  HAVING COUNT(*) > 0 AND SUM(1) > 0
  ORDER BY invocations DESC
  """
  sql_where_b = """
  /* Multi-line
     comment */
  SELECT
    tool_name, -- inline comment
    COUNT(*) AS invocations # hash comment
  FROM `project.dataset.adk_tool_starts`
  WHERE ('___ALL___' IN UNNEST(@user_ids) OR user_id IN UNNEST(@user_ids))
    AND timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"
    AND ('___ALL___' IN UNNEST(@agents) OR agent IN UNNEST(@agents))
    AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"
  GROUP BY tool_name
  HAVING SUM(1) > 0 AND COUNT(*) > 0
  ORDER BY invocations DESC
  """
  assert check_streamlit_queries_sync.normalize_query(
      sql_where_a, "tool_usage.sql"
  ) == check_streamlit_queries_sync.normalize_query(
      sql_where_b, "tool_usage.sql"
  )

  # SELECT column order, comma splitting, and column count are preserved
  sql_select_ab = """
  SELECT col_a, col_b
  FROM `project.dataset.events`
  WHERE timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"
    AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"
  """
  sql_select_ab_tight = sql_select_ab.replace("col_a, col_b", "col_a,col_b")
  sql_select_ba = """
  SELECT col_b, col_a
  FROM `project.dataset.events`
  WHERE timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"
    AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"
  """
  sql_select_only_a = """
  SELECT col_a
  FROM `project.dataset.events`
  WHERE timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"
    AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"
  """
  norm_ab = check_streamlit_queries_sync.normalize_query(
      sql_select_ab, "dummy.sql"
  )
  assert "SELECT\n  col_a,\n  col_b" in norm_ab
  assert norm_ab == check_streamlit_queries_sync.normalize_query(
      sql_select_ab_tight, "dummy.sql"
  )
  assert norm_ab != check_streamlit_queries_sync.normalize_query(
      sql_select_ba, "dummy.sql"
  )
  assert norm_ab != check_streamlit_queries_sync.normalize_query(
      sql_select_only_a, "dummy.sql"
  )

  # String literals with escaped quotes, nested parens, and case-insensitive AND
  where_body = (
      "col2 = 'val with '' and \\' and (unbalanced AND kw'"
      " and COALESCE(IF(a AND b, 1, 2) AND d, 3) = 1"
      " AND col3 = 1"
  )
  conjuncts = check_streamlit_queries_sync.split_top_level(
      where_body, r"\s+AND\s+"
  )
  assert conjuncts == [
      "col2 = 'val with '' and \\' and (unbalanced AND kw'",
      "COALESCE(IF(a AND b, 1, 2) AND d, 3) = 1",
      "col3 = 1",
  ]


def test_timestamp_bounds_validation_and_quote_tolerance():
  """Single/double quoted bounds normalize identically; bad bounds fail."""
  window = check_streamlit_queries_sync.DEFAULT_WINDOW
  sql_single = """
  SELECT tool_name, COUNT(*) AS invocations
  FROM `project.dataset.adk_tool_starts`
  WHERE timestamp >= TIMESTAMP '2024-12-31 12:00:00+00:00'
    AND timestamp < TIMESTAMP '2025-01-01 12:00:00+00:00'
  GROUP BY tool_name
  """
  sql_double = sql_single.replace("'", '"')

  # Non-UTC window converts to UTC before bound verification
  plus_two = check_streamlit_queries_sync.dt.timezone(
      check_streamlit_queries_sync.dt.timedelta(hours=2)
  )
  win_non_utc = check_streamlit_queries_sync.models.Window(
      start=window.start.astimezone(plus_two),
      end=window.end.astimezone(plus_two),
  )
  check_streamlit_queries_sync.assert_timestamp_bounds(sql_single, win_non_utc)
  check_streamlit_queries_sync.assert_timestamp_bounds(sql_double, window)
  assert check_streamlit_queries_sync.normalize_time_filters(
      sql_single
  ) == check_streamlit_queries_sync.normalize_time_filters(sql_double)

  # Swapped double-quoted bounds or wrong single-quoted start date fail
  for bad_sql in [
      """
      SELECT tool_name
      FROM `project.dataset.adk_tool_starts`
      WHERE timestamp >= TIMESTAMP "2025-01-01 12:00:00+00:00"
        AND timestamp < TIMESTAMP "2024-12-31 12:00:00+00:00"
      """,
      sql_single.replace(
          "2024-12-31 12:00:00+00:00", "2020-01-01 00:00:00+00:00"
      ),
  ]:
    with pytest.raises(
        AssertionError, match="Expected start timestamp literal"
    ):
      check_streamlit_queries_sync.normalize_query(bad_sql, "tool_usage.sql")

  # Wrong end timestamp, disallowed operator, missing bound, or mismatched cols
  with pytest.raises(AssertionError, match="missing timestamp bounds"):
    check_streamlit_queries_sync.assert_streamlit_query(
        "tool_usage.sql", "SELECT 1", window
    )
  for bad_bound_sql, match_msg in [
      (
          sql_single.replace(
              "2025-01-01 12:00:00+00:00", "2025-01-02 00:00:00+00:00"
          ),
          "Expected end timestamp literal",
      ),
      (
          sql_single.replace("timestamp < TIMESTAMP", "timestamp <= TIMESTAMP"),
          "Disallowed operator '<='",
      ),
      (
          "SELECT 1 FROM t WHERE timestamp < TIMESTAMP"
          " '2025-01-01 12:00:00+00:00'",
          "No start timestamp bound",
      ),
      (
          "SELECT 1 FROM t WHERE timestamp >= TIMESTAMP"
          " '2024-12-31 12:00:00+00:00'",
          "No end timestamp bound",
      ),
      (
          sql_single.replace("AND timestamp <", "AND other_ts <"),
          "Mismatched start bounds",
      ),
  ]:
    with pytest.raises(AssertionError, match=match_msg):
      check_streamlit_queries_sync.assert_timestamp_bounds(
          bad_bound_sql, window
      )


def test_framework_adaptations_and_required_columns(grafana_llm_sql):
  """Verifies file-scoped IFNULL stripping and required token columns."""
  window = check_streamlit_queries_sync.DEFAULT_WINDOW

  # 1. IFNULL(tool_name, 'unknown') stripped only for tool_usage / tool_latency
  sql_with_ifnull = "SELECT IFNULL(tool_name, 'unknown') AS tool_name FROM foo"
  assert (
      "IFNULL(tool_name, 'unknown')"
      in check_streamlit_queries_sync.normalize_query(
          sql_with_ifnull, "overview_totals.sql"
      )
  )
  for tool_file in ("tool_usage.sql", "tool_latency.sql"):
    norm_tool = check_streamlit_queries_sync.normalize_query(
        sql_with_ifnull, tool_file
    )
    assert "IFNULL(tool_name, 'unknown')" not in norm_tool
    assert "tool_name" in norm_tool
    with pytest.raises(
        AssertionError, match="IFNULL\\(tool_name, 'unknown'\\)"
    ):
      check_streamlit_queries_sync.assert_streamlit_query(
          tool_file,
          """
          SELECT tool_name
          FROM `project.dataset.adk_tool_starts`
          WHERE timestamp >= TIMESTAMP '2024-12-31 12:00:00+00:00'
            AND timestamp < TIMESTAMP '2025-01-01 12:00:00+00:00'
          """,
          window,
      )

  # Whitespace and quote tolerance in assert_streamlit_query
  check_streamlit_queries_sync.assert_streamlit_query(
      "tool_usage.sql",
      """
      SELECT IFNULL(  tool_name  ,  "unknown"  ) AS tool_name,
        COUNT(*) AS invocations
      FROM `project.dataset.adk_tool_starts`
      WHERE timestamp >= TIMESTAMP '2024-12-31 12:00:00+00:00'
        AND timestamp < TIMESTAMP '2025-01-01 12:00:00+00:00'
      GROUP BY tool_name
      """,
      window,
  )

  # 2. llm_calls_total.sql requires all 3 token columns and normalizes spacing
  original_llm = check_streamlit_queries_sync.get_streamlit_query(
      "llm_calls_total.sql"
  )
  for col, alias, snippet in [
      ("usage_prompt_tokens", "prompt_tokens", TOKEN_SUMS["prompt"] + ","),
      (
          "usage_completion_tokens",
          "completion_tokens",
          TOKEN_SUMS["completion"] + ",",
      ),
      ("usage_total_tokens", "total_tokens", TOKEN_SUMS["total"]),
  ]:
    bad_sql = original_llm.replace(snippet, "")
    with pytest.raises(
        AssertionError, match=f"missing required token column {col} as {alias}"
    ):
      check_streamlit_queries_sync.assert_streamlit_query(
          "llm_calls_total.sql", bad_sql, window
      )

  whitespace_variant_sql = (
      "SELECT\n"
      "  COUNT(DISTINCT CONCAT(trace_id, '|', span_id))\n"
      "    + COUNTIF(trace_id IS NULL OR span_id IS NULL) AS llm_calls ,\n"
      "  IFNULL (  SUM (  COALESCE ( usage_prompt_tokens ,\n"
      "    SAFE_CAST( JSON_VALUE( usage_metadata , '$.prompt_tokens' ) AS INT64 ) ,\n"
      "    SAFE_CAST(JSON_VALUE(usage_metadata,'$.prompt_token_count') AS  INT64)\n"
      "  ) ) , 0 )   AS   prompt_tokens  ,\n"
      "  IFNULL( SUM( COALESCE( usage_completion_tokens,\n"
      "    SAFE_CAST(JSON_VALUE(usage_metadata, '$.completion_tokens') AS INT64),\n"
      "    SAFE_CAST(JSON_VALUE(usage_metadata, '$.candidates_token_count') AS INT64)"
      " ) ) , 0 ) AS completion_tokens ,\n"
      # The total is compared, not stripped, so only spacing that the
      # normalizer folds away may differ: after "(" and before ")", and runs.
      "  IFNULL(  SUM(  COALESCE(  usage_total_tokens,\n"
      "      SAFE_CAST(  JSON_VALUE(  usage_metadata,   '$.total_tokens'  )"
      "   AS   INT64  ),\n"
      "   SAFE_CAST(JSON_VALUE(usage_metadata, '$.total_token_count') AS INT64)"
      "  )  ), 0  )\n"
      "    AS    total_tokens\n"
      "FROM `project.dataset.adk_llm_responses`\n"
      'WHERE timestamp >= TIMESTAMP "2024-12-31 12:00:00+00:00"\n'
      '  AND timestamp < TIMESTAMP "2025-01-01 12:00:00+00:00"\n'
      "  AND ('___ALL___' IN UNNEST(@agents) OR agent IN UNNEST(@agents))\n"
      "  AND ('___ALL___' IN UNNEST(@user_ids) OR user_id IN"
      " UNNEST(@user_ids))\n"
      "  AND ('___ALL___' IN UNNEST(@session_ids) OR session_id IN"
      " UNNEST(@session_ids))\n"
      "HAVING COUNT(*) > 0\n"
  )
  check_streamlit_queries_sync.assert_streamlit_query(
      "llm_calls_total.sql", whitespace_variant_sql, window
  )
  assert check_streamlit_queries_sync.normalize_query(
      whitespace_variant_sql, "llm_calls_total.sql", window
  ) == check_streamlit_queries_sync.normalize_query(
      grafana_llm_sql, "llm_calls_total.sql", window
  )
