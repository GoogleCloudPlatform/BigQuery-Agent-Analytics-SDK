# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Negative regression tests for the Grafana query sync checks.

The main-dashboard tests run check_main_dashboard() on a temporary copy of the
interactive dashboard and its queries, pinning the `:json` allValue sentinel
guard. The rest cover the public-demo SQL policy lint.

Review of the Grafana public demo raised three adversarial queries the lint
accepted. They are now rejected and stay rejected here:

1. the required 72-hour predicate present only inside a `/* ... */` block
   comment, with a wider bound the one that actually runs;
2. a correctly-placeholdered table UNIONed with a real project path such as
   `customer-prod.private.agent_events` — quoted, bare, or quoted identifier by
   identifier, since BigQuery reads all of those as the same table;
3. an `OR` disjunction at the same or enclosing parenthesis level as a required
   72-hour time bound in a `WHERE`, `JOIN ... ON`, `HAVING`, or `QUALIFY`
   clause, such as `WHERE (<bound>) OR TRUE` or
   `JOIN ... ON ... (<bound>) OR TRUE`.
"""

import importlib.util
import json
import os
from pathlib import Path
from pathlib import PureWindowsPath
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = ROOT / "scripts" / "check_grafana_queries_sync.py"
PUBLIC_DEMO_QUERIES = (
    ROOT / "dashboards" / "grafana" / "queries" / "public-demo"
)


def _load_check():
  spec = importlib.util.spec_from_file_location(
      "check_grafana_queries_sync", CHECK_SCRIPT
  )
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


check = _load_check()


@pytest.fixture
def main_dashboard_copy(tmp_path, monkeypatch):
  """Copy the interactive dashboard and queries under a temporary root."""

  source_directory = ROOT / "dashboards" / "grafana"
  source_dashboard = source_directory / "bqaa-dashboard.json"
  source_queries = source_directory / "queries"
  assert source_dashboard.is_file(), f"missing fixture {source_dashboard}"
  assert source_queries.is_dir(), f"missing fixture {source_queries}"
  assert list(
      source_queries.glob("*.sql")
  ), f"no .sql fixture files found in {source_queries}"

  repository_root = tmp_path / "repository"
  dashboard_directory = repository_root / "dashboards" / "grafana"
  dashboard_directory.mkdir(parents=True)
  dashboard_path = dashboard_directory / source_dashboard.name
  queries_directory = dashboard_directory / "queries"
  shutil.copy2(source_dashboard, dashboard_path)
  shutil.copytree(source_queries, queries_directory)

  monkeypatch.setattr(check, "REPOSITORY_ROOT", repository_root)
  monkeypatch.setattr(check, "DASHBOARD_PATH", dashboard_path)
  monkeypatch.setattr(check, "QUERIES_DIRECTORY", queries_directory)
  return dashboard_path, queries_directory


def _read_dashboard(path):
  return json.loads(path.read_text(encoding="utf-8"))


def _write_dashboard(path, dashboard):
  path.write_text(json.dumps(dashboard), encoding="utf-8")


def _edit_panel_query(main_dashboard_copy, filename, edit):
  """Apply the same query edit to its canonical file and dashboard panel."""

  dashboard_path, queries_directory = main_dashboard_copy
  query_path = queries_directory / filename
  query = query_path.read_text(encoding="utf-8")
  mutated_query = edit(query)
  assert mutated_query != query
  query_path.write_text(mutated_query, encoding="utf-8")

  panel_id = next(
      panel_id
      for panel_id, panel_filename in check.PANEL_QUERIES.items()
      if panel_filename == filename
  )
  dashboard = _read_dashboard(dashboard_path)
  panel = next(
      panel
      for panel in check.flatten_panels(dashboard["panels"])
      if panel["id"] == panel_id
  )
  assert panel["targets"][0]["rawSql"] == query
  panel["targets"][0]["rawSql"] = mutated_query
  _write_dashboard(dashboard_path, dashboard)


def _json_branch(variable_name, column=None):
  column = column or variable_name
  interpolation = "${" + variable_name + ":json}"
  return (
      f"('___ALL___' IN UNNEST(ARRAY<STRING>{interpolation}) OR "
      f"{column} IN UNNEST(ARRAY<STRING>{interpolation}))"
  )


def _sqlstring_branch(variable_name):
  interpolation = "${" + variable_name + ":sqlstring}"
  return (
      f"('___ALL___' IN UNNEST(ARRAY<STRING>[{interpolation}]) OR "
      f"{variable_name} IN UNNEST(ARRAY<STRING>[{interpolation}]))"
  )


def test_shipped_main_dashboard_copy_passes(main_dashboard_copy):
  assert check.check_main_dashboard() == 0


def test_query_diff_uses_plain_path_outside_repository(
    main_dashboard_copy, tmp_path, monkeypatch, capsys
):
  _, queries_directory = main_dashboard_copy
  # Give the checker a sibling root even when --basetemp is in the checkout.
  monkeypatch.setattr(check, "REPOSITORY_ROOT", tmp_path / "other_repository")
  query_path = queries_directory / "overview_totals.sql"
  query_path.write_text("SELECT 1\n", encoding="utf-8")

  assert check.check_main_dashboard() == 1
  diff_label = next(
      line[4:]
      for line in capsys.readouterr().err.splitlines()
      if line.startswith("--- ")
  )
  assert diff_label == str(query_path)


@pytest.fixture(params=[False, True], ids=["in_repo", "outside_repo"])
def query_directory_label(request, main_dashboard_copy, tmp_path, monkeypatch):
  _, directory = main_dashboard_copy
  if request.param:
    monkeypatch.setattr(check, "REPOSITORY_ROOT", tmp_path / "other_repository")
    directory = directory / ("long_directory_" * 5)
    directory.mkdir()
    return directory, str(directory), os.sep
  return directory, "dashboards/grafana/queries", "/"


def test_unmapped_query_banner(query_directory_label, capsys):
  directory, label, separator = query_directory_label
  mapped_files = {path.name for path in directory.glob("*.sql")}
  filename = "unmapped.sql"
  (directory / filename).write_text("SELECT 1\n", encoding="utf-8")

  assert (
      check.check_unmapped_queries(directory, mapped_files, "PANEL_QUERIES")
      == 1
  )
  lines = capsys.readouterr().err.splitlines()
  border = "  " + "*" * 64
  assert lines[1] == lines[-1] == border
  header_end = lines.index(border, 2)
  header = lines[2:header_end]
  assert all(
      len(line) == len(border)
      and line.startswith("  * ")
      and line.endswith("*")
      for line in header
  )
  title = "ERROR: unmapped SQL files in"
  if label == "dashboards/grafana/queries":
    assert header == [f"  * {title} {label}/     *"]
  else:
    assert header[0][4:-1].rstrip() == title
    path_lines = [line[4:-1].rstrip() for line in header[1:]]
    assert "".join(path_lines) == label + separator
  assert f"    - {filename}" in lines


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_wrap_path_breaks_after_separators(separator):
  long_name = "n" * 25
  names = ["", "home", "someone", "checkout", long_name, "queries"]
  label = separator.join(names) + separator

  lines = check.wrap_path(label, separator, 20)

  assert lines == [
      separator.join(["", "home", "someone", ""]),
      "checkout" + separator,
      "n" * 20,
      separator.join(["n" * 5, "queries", ""]),
  ]
  assert "".join(lines) == label


def test_wrap_path_at_the_line_width():
  assert check.wrap_path("n" * 19 + "/q/", "/", 20) == ["n" * 19 + "/", "q/"]
  assert check.wrap_path("n" * 20 + "/q/", "/", 20) == ["n" * 20, "/q/"]


def test_unmapped_query_banner_breaks_after_separators(
    tmp_path, monkeypatch, capsys
):
  monkeypatch.setattr(check, "REPOSITORY_ROOT", tmp_path)
  label = "".join(f"directory_{i}/" for i in range(12))
  directory = tmp_path / label
  directory.mkdir(parents=True)
  (directory / "unmapped.sql").write_text("SELECT 1\n", encoding="utf-8")

  assert check.check_unmapped_queries(directory, set(), "PANEL_QUERIES") == 1

  lines = capsys.readouterr().err.splitlines()
  header = lines[2 : lines.index("  " + "*" * 64, 2)]
  path_lines = [line[4:-1].rstrip() for line in header[1:]]
  assert len(path_lines) > 2
  assert all(line.endswith("/") for line in path_lines)
  assert "".join(path_lines) == label


def test_path_label_for_windows_paths():
  root = PureWindowsPath("C:/work/sdk")

  assert (
      check.path_label(root / "dashboards" / "top_errors.sql", root)
      == "dashboards/top_errors.sql"
  )
  assert (
      check.path_label(PureWindowsPath("D:/other/top_errors.sql"), root)
      == "D:\\other\\top_errors.sql"
  )


def test_missing_canonical_query_label(query_directory_label, capsys):
  directory, label, separator = query_directory_label
  filename = "missing.sql"

  assert check.read_canonical_queries(directory, {filename}) == ({}, 1)
  assert capsys.readouterr().err.startswith(
      f"ERROR: cannot read canonical query {label}{separator}{filename}: "
  )


def test_public_demo_query_label(query_directory_label, monkeypatch, capsys):
  directory, label, separator = query_directory_label
  monkeypatch.setattr(check, "PUBLIC_DEMO_QUERIES_DIRECTORY", directory)
  filename = "mutant.sql"

  assert check.check_public_demo_queries({filename: "SELECT 1"}) == 1
  assert capsys.readouterr().err.startswith(
      f"ERROR: public demo query {label}{separator}{filename} "
      "must name every table"
  )


@pytest.mark.parametrize("variable_name", ["agent", "user_id", "session_id"])
def test_each_variable_needs_its_own_all_branch(
    main_dashboard_copy, variable_name, capsys
):
  filename = "errors_over_time.sql"
  branch = _json_branch(variable_name)
  interpolation = "${" + variable_name + ":json}"
  bare_filter = f"{variable_name} IN UNNEST(ARRAY<STRING>{interpolation})"
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, bare_filter, 1),
  )

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert interpolation in message
  assert "sentinel" in message
  for other_name in {"agent", "user_id", "session_id"} - {variable_name}:
    assert "${" + other_name + ":json}" not in message


@pytest.mark.parametrize(
    "comment",
    ["-- {branch}\n  AND {bare}", "/* {branch} */ {bare}"],
    ids=["line", "block"],
)
def test_commented_all_branch_does_not_count(
    main_dashboard_copy, comment, capsys
):
  filename = "errors_over_time.sql"
  branch = _json_branch("agent")
  bare = "agent IN UNNEST(ARRAY<STRING>${agent:json})"
  replacement = "TRUE " + comment.format(branch=branch, bare=bare)
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, replacement, 1),
  )

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${agent:json}" in message
  assert "sentinel" in message


@pytest.mark.parametrize(
    "prefix",
    [
        "agent != '#' AND ",
        "agent NOT LIKE '--%' AND ",
        "TRUE -- see queries/*.sql\n  AND ",
    ],
    ids=["hash_literal", "dash_literal", "block_opener_in_line_comment"],
)
def test_comment_markers_do_not_hide_a_bare_filter(
    main_dashboard_copy, prefix, capsys
):
  filename = "errors_over_time.sql"
  branch = _json_branch("agent")
  bare = "agent IN UNNEST(ARRAY<STRING>${agent:json}) /* note */"
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, prefix + bare, 1),
  )

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${agent:json}" in message


def test_interpolation_only_in_a_comment_is_not_a_use(main_dashboard_copy):
  _edit_panel_query(
      main_dashboard_copy,
      "errors_over_time.sql",
      lambda query: query + "-- ${event_type:json}\n",
  )

  assert check.check_main_dashboard() == 0


@pytest.mark.parametrize(
    ("formatter", "omit_all_value", "panel_count"),
    [
        ("json", True, 2),
        ("sqlstring", True, 2),
        ("json", False, 2),
        ("sqlstring", False, 2),
        pytest.param("json", True, 1, id="single-panel"),
    ],
)
def test_referenced_include_all_variable_requires_all_value(
    main_dashboard_copy, formatter, omit_all_value, panel_count, capsys
):
  dashboard_path, _ = main_dashboard_copy
  first_filename = "errors_over_time.sql"
  branch = (
      _json_branch("error_message")
      if formatter == "json"
      else _sqlstring_branch("error_message")
  )
  for filename in (first_filename, "tool_errors.sql")[:panel_count]:
    _edit_panel_query(
        main_dashboard_copy,
        filename,
        lambda query: query.replace(_json_branch("agent"), branch),
    )
  dashboard = _read_dashboard(dashboard_path)
  variable = {"name": "error_message", "type": "custom", "includeAll": True}
  if not omit_all_value:
    variable["allValue"] = None
  dashboard["templating"]["list"].append(variable)
  _write_dashboard(dashboard_path, dashboard)

  errors = check.check_main_dashboard()
  assert capsys.readouterr().err.splitlines() == [
      "ERROR: template variable error_message with includeAll enabled "
      f"must set allValue for canonical query {first_filename}"
  ]
  assert errors == 1


def test_shipped_agent_filter_requires_all_value(main_dashboard_copy, capsys):
  dashboard_path, _ = main_dashboard_copy
  dashboard = _read_dashboard(dashboard_path)
  agent = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "agent"
  )
  del agent["allValue"]
  _write_dashboard(dashboard_path, dashboard)

  errors = check.check_main_dashboard()
  assert errors == 1
  assert capsys.readouterr().err == (
      "ERROR: template variable agent with includeAll enabled "
      "must set allValue for canonical query overview_totals.sql\n"
  )


def test_all_value_is_optional_for_plain_column_name(main_dashboard_copy):
  dashboard_path, _ = main_dashboard_copy
  dashboard = _read_dashboard(dashboard_path)
  # The shipped panel SQL uses status only as a column name.
  dashboard["templating"]["list"].append(
      {"name": "status", "type": "custom", "includeAll": True}
  )
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() == 0


def test_all_value_is_optional_without_include_all(main_dashboard_copy):
  dashboard_path, _ = main_dashboard_copy
  dashboard = _read_dashboard(dashboard_path)
  agent = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "agent"
  )
  agent["includeAll"] = False
  del agent["allValue"]
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() == 0


def test_all_value_is_optional_for_comment_only_use(main_dashboard_copy):
  dashboard_path, _ = main_dashboard_copy
  _edit_panel_query(
      main_dashboard_copy,
      "errors_over_time.sql",
      lambda query: query + "\n-- ${extra_filter:json}\n",
  )
  dashboard = _read_dashboard(dashboard_path)
  dashboard["templating"]["list"].append(
      {"name": "extra_filter", "type": "custom", "includeAll": True}
  )
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() == 0


def test_each_use_needs_an_all_branch(main_dashboard_copy, capsys):
  filename = "tool_errors.sql"
  branch = _json_branch("agent")
  bare = "agent IN UNNEST(ARRAY<STRING>${agent:json})"
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, bare, 1),
  )

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${agent:json}" in message
  assert "sentinel" in message


@pytest.mark.parametrize(
    "wrapper",
    ["{pair}", "(TRUE AND {pair})", "({pair} OR TRUE)"],
    ids=["none", "extra_and", "extra_or"],
)
def test_all_branch_needs_its_own_parentheses(
    main_dashboard_copy, wrapper, capsys
):
  filename = "errors_over_time.sql"
  branch = _json_branch("agent")
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, wrapper.format(pair=branch[1:-1]), 1),
  )

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${agent:json}" in message


def test_sentinel_half_must_use_the_same_variable(main_dashboard_copy, capsys):
  dashboard_path, _ = main_dashboard_copy
  filename = "errors_over_time.sql"
  branch = _json_branch("agent")
  mismatched = branch.replace("${agent:json}", "${user_id:json}", 1)
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(branch, mismatched, 1),
  )
  dashboard = _read_dashboard(dashboard_path)
  user_id = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "user_id"
  )
  user_id["allValue"] = None
  user_id["includeAll"] = False
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${agent:json}" in message
  assert "sentinel" in message


def test_sqlstring_all_branch_passes_and_is_required(
    main_dashboard_copy, capsys
):
  dashboard_path, queries_directory = main_dashboard_copy
  json_branch = _json_branch("event_type")
  sqlstring_branch = _sqlstring_branch("event_type")
  filenames = [
      filename
      for filename in check.PANEL_QUERIES.values()
      if json_branch
      in (queries_directory / filename).read_text(encoding="utf-8")
  ]
  assert filenames
  for filename in filenames:
    _edit_panel_query(
        main_dashboard_copy,
        filename,
        lambda query: query.replace(json_branch, sqlstring_branch),
    )
  dashboard = _read_dashboard(dashboard_path)
  event_type = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "event_type"
  )
  event_type["allValue"] = "'___ALL___'"
  _write_dashboard(dashboard_path, dashboard)
  assert check.check_main_dashboard() == 0

  filename = "events_over_time.sql"
  bare = "event_type IN UNNEST(ARRAY<STRING>[${event_type:sqlstring}])"
  _edit_panel_query(
      main_dashboard_copy,
      filename,
      lambda query: query.replace(sqlstring_branch, bare, 1),
  )
  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert filename in message
  assert "${event_type:sqlstring}" in message
  assert "sentinel" in message


@pytest.mark.parametrize("all_value", [" ", ["___ALL___"]])
def test_all_value_must_be_a_non_blank_string(
    main_dashboard_copy, all_value, capsys
):
  dashboard_path, _ = main_dashboard_copy
  dashboard = _read_dashboard(dashboard_path)
  agent = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "agent"
  )
  agent["allValue"] = all_value
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() == 1
  message = capsys.readouterr().err
  assert "template variable agent" in message
  assert "non-blank string when set" in message


@pytest.mark.parametrize(
    "all_value",
    [
        "___ALL___",
        '["___ALL___", "another"]',
        "[1]",
        '[""]',
        '[" "]',
    ],
    ids=[
        "not_json",
        "two_elements",
        "non_string",
        "empty_string",
        "blank_string",
    ],
)
def test_main_dashboard_malformed_json_all_value_fails(
    main_dashboard_copy, all_value, capsys
):
  dashboard_path, _ = main_dashboard_copy
  dashboard = _read_dashboard(dashboard_path)
  variable = next(
      variable
      for variable in dashboard["templating"]["list"]
      if variable["name"] == "agent"
  )
  variable["allValue"] = all_value
  _write_dashboard(dashboard_path, dashboard)

  assert check.check_main_dashboard() > 0
  message = capsys.readouterr().err
  assert "overview_totals.sql" in message
  assert "template variable agent" in message
  assert "must be a one-element JSON array" in message
  assert "holding a non-blank string" in message


# A query that satisfies every public-demo convention: one backticked
# placeholder table path, both halves of the half-open 72-hour window, no
# Grafana interpolation. Each mutant below is this query with one edit, so a
# failing assertion points at that edit and nothing else.
BASELINE_QUERY = """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
HAVING COUNT(*) > 0
"""

# Mutant 1: the required window sits in a block comment while a wider 70-hour
# bound is what BigQuery would run. A substring search over the raw text sees
# the required predicate and passes; `active_sql()` must strip the block first.
BLOCK_COMMENT_MUTANT = """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
/* WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
     AND timestamp < CURRENT_TIMESTAMP() */
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 70 HOUR)
"""

# Mutant 2: a real project/dataset/table alongside the placeholders. The
# placeholder-count check passes — every occurrence of the placeholder is still
# backticked — so only the foreign-path scan can catch this one.
FOREIGN_PATH_MUTANT = """SELECT session_id
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()

UNION ALL

SELECT session_id
FROM `customer-prod.private.agent_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()
"""

# Backticks are optional in BigQuery when the identifiers need no escaping, so
# the bare form names the same real table and must be rejected the same way.
FOREIGN_PATH_MUTANT_UNQUOTED = FOREIGN_PATH_MUTANT.replace(
    "`customer-prod.private.agent_events`", "customer-prod.private.agent_events"
)

# Quoting each identifier separately puts the dots outside the backticks, which
# is the same table again in a form neither scan used to read. Searching between
# two backticks finds the bare `.` separators, not a path, so the lint used to
# reject this file while reporting `['.']` and never naming the real project.
FOREIGN_PATH_MUTANT_SEGMENT_QUOTED = FOREIGN_PATH_MUTANT.replace(
    "`customer-prod.private.agent_events`",
    "`customer-prod`.`private`.`agent_events`",
)

# Mixed quoting: one identifier quoted, the dots bare. Nothing used to see this
# path at all — the file failed only because its extra UNION arm unbalanced the
# predicate count, which says nothing about the table it names.
FOREIGN_PATH_MUTANT_MIXED_QUOTED = FOREIGN_PATH_MUTANT.replace(
    "`customer-prod.private.agent_events`",
    "customer-prod.`private`.agent_events",
)

# Mutant 3: both halves of the window are present and uncommented, so the lint
# used to count them and pass, even though `OR TRUE` makes the scan unbounded.
OR_TRUE_MUTANT = """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE (timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP())
  OR TRUE
"""


def _lint(query: str, filename: str = "mutant.sql") -> int:
  """Run the public-demo SQL policy over one in-memory query.

  `check_public_demo_queries()` reads the text it is handed, so a mutant never
  has to be written to disk.
  """

  return check.check_public_demo_queries({filename: query})


def test_baseline_query_passes():
  """Guards the mutants: each one differs from this by a single edit."""

  assert _lint(BASELINE_QUERY) == 0


def test_shipped_public_demo_queries_pass():
  """The 18 queries that actually ship must satisfy their own policy."""

  shipped = {
      path.name: path.read_text(encoding="utf-8")
      for path in sorted(PUBLIC_DEMO_QUERIES.glob("*.sql"))
  }
  assert shipped, f"no .sql files found in {PUBLIC_DEMO_QUERIES}"
  assert check.check_public_demo_queries(shipped) == 0


def test_block_comment_mutant_is_rejected(capsys):
  """A 72-hour bound parked in `/* ... */` must not satisfy the window check."""

  errors = _lint(BLOCK_COMMENT_MUTANT, "mutant_block_comment.sql")
  assert errors > 0

  message = capsys.readouterr().err
  assert "mutant_block_comment.sql" in message
  assert "uncommented" in message
  assert "INTERVAL 72 HOUR" in message


def test_active_sql_strips_block_comments():
  """Unit-level companion to the mutant above, for a clearer failure."""

  stripped = check.active_sql(BLOCK_COMMENT_MUTANT)
  assert "INTERVAL 72 HOUR" not in stripped
  assert "INTERVAL 70 HOUR" in stripped


@pytest.mark.parametrize(
    ("filename", "query"),
    [
        ("mutant_foreign_path_backticked.sql", FOREIGN_PATH_MUTANT),
        ("mutant_foreign_path_bare.sql", FOREIGN_PATH_MUTANT_UNQUOTED),
        (
            "mutant_foreign_path_segment_quoted.sql",
            FOREIGN_PATH_MUTANT_SEGMENT_QUOTED,
        ),
        (
            "mutant_foreign_path_mixed_quoted.sql",
            FOREIGN_PATH_MUTANT_MIXED_QUOTED,
        ),
    ],
)
def test_foreign_table_path_mutant_is_rejected(filename, query, capsys):
  """A real project path beside the placeholders must fail and be named.

  Quoted, bare, or quoted identifier by identifier: every spelling of the same
  table has to reach the author as the path they wrote, not as a fragment of it.
  """

  assert _lint(query, filename) > 0

  message = capsys.readouterr().err
  assert filename in message
  assert "customer-prod.private.agent_events" in message


def test_unquoted_table_path_needs_backticks_stripped():
  """Unit-level companion: the regex only reads a mixed path once quotes go.

  The capture begins at an identifier character, so a backtick immediately
  after `FROM ` ends the search. Stripping backticks is what the call site does
  about that, and this pins both halves of it.
  """

  mixed = "FROM customer-prod.`private`.agent_events"
  assert check.UNQUOTED_TABLE_PATH.findall(mixed) == []
  assert check.UNQUOTED_TABLE_PATH.findall(mixed.replace("`", "")) == [
      "customer-prod.private.agent_events"
  ]


@pytest.mark.parametrize(
    "suffix",
    [
        "OR TRUE",
        "or true",
        "OR (TRUE)",
        "OR /* note */ TRUE",
        "OR(TRUE)",
        "OR ( (TRUE) )",
        "OR TRUE AND status = 'OK'",
        "OR TRUE = TRUE",
        "OR TRUE IS TRUE",
        "OR 1 = 1",
    ],
)
def test_or_true_mutant_is_rejected(suffix, capsys):
  query = OR_TRUE_MUTANT.replace("OR TRUE", suffix)
  assert _lint(query, "mutant_or_true.sql") > 0
  assert "mutant_or_true.sql" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "query"),
    [
        (
            "compact_paren_before_or",
            OR_TRUE_MUTANT.replace(")\n  OR TRUE", ")OR TRUE"),
        ),
        (
            "intervening_condition",
            OR_TRUE_MUTANT.replace(
                "AND timestamp < CURRENT_TIMESTAMP())",
                "AND timestamp < CURRENT_TIMESTAMP()\n  AND status = 'OK')",
            ),
        ),
        (
            "reversed_bounds",
            """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE (timestamp < CURRENT_TIMESTAMP()
  AND timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR))
  OR TRUE
""",
        ),
        (
            "leading_true_or",
            """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE TRUE OR (timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP())
""",
        ),
        (
            "nested_or_true_with_outer_and",
            """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE ((timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP()) OR TRUE)
  AND status = 'OK'
""",
        ),
        (
            "upper_bound_only_or_true",
            """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND (timestamp < CURRENT_TIMESTAMP() OR TRUE)
""",
        ),
        (
            "comment_quote_smuggling",
            OR_TRUE_MUTANT.replace(")\n  OR TRUE", ") -- '\n  OR TRUE -- '"),
        ),
        (
            "where_left_function_before_or_true",
            OR_TRUE_MUTANT.replace(
                "AND timestamp < CURRENT_TIMESTAMP())",
                "AND timestamp < CURRENT_TIMESTAMP()\n"
                "  AND LEFT(session_id, 3) = 'abc')",
            ),
        ),
        (
            "join_on_or_true",
            """SELECT a.session_id
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events` a
JOIN `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_tool_errors` b
  ON a.session_id = b.session_id
  AND (b.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
    AND b.timestamp < CURRENT_TIMESTAMP())
  OR TRUE
WHERE a.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND a.timestamp < CURRENT_TIMESTAMP()
""",
        ),
        (
            "multi_join_second_on_or_true",
            """SELECT a.session_id
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events` a
JOIN `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_tool_errors` b
  ON a.session_id = b.session_id
  AND b.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND b.timestamp < CURRENT_TIMESTAMP()
LEFT OUTER JOIN `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_llm_responses` c
  ON a.session_id = c.session_id
  AND (c.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
    AND c.timestamp < CURRENT_TIMESTAMP()) -- '
  OR /* note */ (TRUE) -- '
WHERE a.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND a.timestamp < CURRENT_TIMESTAMP()
""",
        ),
        (
            "or_true_after_case_expression",
            BASELINE_QUERY.replace(
                "HAVING COUNT(*) > 0",
                "AND CASE WHEN status = 'OK' THEN TRUE END OR TRUE\n"
                "HAVING COUNT(*) > 0",
            ),
        ),
        (
            "bound_inside_case_with_or_true",
            """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE CASE
  WHEN timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
    AND timestamp < CURRENT_TIMESTAMP() OR TRUE THEN TRUE
  ELSE FALSE
END
""",
        ),
        (
            "dotted_case_field_or_true",
            BASELINE_QUERY.replace(
                "HAVING COUNT(*) > 0",
                "AND adk_events.case = 1 OR TRUE\nHAVING COUNT(*) > 0",
            ),
        ),
    ],
)
def test_additional_or_bypasses_are_rejected(name, query, capsys):
  filename = f"mutant_{name}.sql"
  assert _lint(query, filename) > 0
  assert filename in capsys.readouterr().err


@pytest.mark.parametrize(
    "condition",
    [
        "status = 'OR TRUE'",
        'status = "OR TRUE"',
        "status = '''OR TRUE'''",
        'status = """OR TRUE"""',
        "`OR` IS NULL",
        r"`field\` OR name` IS NULL",
        "TRUE -- OR TRUE",
        "TRUE # OR TRUE",
        "TRUE /* OR TRUE */",
    ],
)
def test_quoted_or_and_comments_next_to_bounds_pass(condition):
  query = BASELINE_QUERY.replace("HAVING", f"AND {condition}\nHAVING")
  assert _lint(query) == 0


def test_bounded_nested_disjunction_does_not_fail():
  query = BASELINE_QUERY.replace(
      "HAVING COUNT(*) > 0",
      "AND (session_id IS NOT NULL OR TRUE)\nHAVING COUNT(*) > 0",
  )
  assert _lint(query) == 0


def test_parenthesized_bounds_with_sibling_or_group_does_not_fail():
  query = """SELECT COUNT(DISTINCT session_id) AS sessions
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`
WHERE (timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND timestamp < CURRENT_TIMESTAMP())
  AND (event_type = 'ERROR' OR error_message IS NOT NULL)
HAVING COUNT(*) > 0
"""
  assert _lint(query) == 0


@pytest.mark.parametrize(
    "case_filter",
    [
        "AND CASE WHEN event_type = 'ERROR' OR status = 'FAILED' THEN TRUE"
        " ELSE FALSE END",
        "AND CASE event_type WHEN 'ERROR' THEN status = 'FAILED' OR TRUE"
        " ELSE FALSE END",
        "AND CASE WHEN status IS NULL OR status = '' THEN FALSE"
        " ELSE CASE WHEN latency_ms > 0 OR error_message IS NULL THEN TRUE END"
        " END",
    ],
    ids=["searched_case", "simple_case", "nested_case"],
)
def test_case_expression_with_or_does_not_fail(case_filter):
  """`CASE ... END` holds its own `OR`, like a parenthesized group."""

  query = BASELINE_QUERY.replace(
      "HAVING COUNT(*) > 0", f"{case_filter}\nHAVING COUNT(*) > 0"
  )
  assert _lint(query) == 0


def test_valid_join_on_with_nested_or_and_multi_join_does_not_fail():
  query = """SELECT a.session_id
FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events` a
JOIN `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_tool_errors` b
  ON a.session_id = b.session_id
  AND b.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND b.timestamp < CURRENT_TIMESTAMP()
  AND (b.error_message IS NOT NULL OR b.status = 'ERROR')
LEFT JOIN `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_llm_responses` c
  ON a.session_id = c.session_id OR a.trace_id = c.trace_id
WHERE a.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND a.timestamp < CURRENT_TIMESTAMP()
  AND c.timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 72 HOUR)
  AND c.timestamp < CURRENT_TIMESTAMP()
"""
  assert _lint(query) == 0


LOWER, UPPER = check.PUBLIC_DEMO_TIME_PREDICATES
BOUNDS = f"{LOWER}\nAND {UPPER}"


@pytest.mark.parametrize(
    ("condition", "has_or"),
    [
        ("fields.group IS NULL OR ready", True),
        ("fields.where.on.having.qualify.or", False),
        ("items[OFFSET(0)].or", False),
        ("(STRUCT(TRUE AS `or`)).or", False),
        ("fields.`flag` OR ready", True),
        ("amount>1. OR ready", True),
        ("amount > 1. HAVING COUNT(*) > 1 OR COUNT(*) = 0", False),
        ("tags = ['a', 'b'] OR ready", True),
        ("flags = [ready OR pending]", False),
        ("status IS DISTINCT FROM 'ok' OR ready", True),
    ],
)
def test_field_and_expression_boundaries(condition, has_or):
  assert (
      check.has_or_bypassing_time_bound(f"WHERE {BOUNDS} AND {condition}")
      == has_or
  )


@pytest.mark.parametrize(
    ("expression", "has_or"),
    [
        (
            f"WHERE {BOUNDS} AND (ok OR id IN (SELECT id FROM items WHERE {BOUNDS}))",
            False,
        ),
        (
            f"WHERE {BOUNDS} AND EXISTS (SELECT 1 FROM items WHERE {BOUNDS} HAVING x OR y)",
            False,
        ),
        (f"WHERE EXISTS (SELECT 1 FROM items WHERE {BOUNDS} OR ok)", True),
        (f"WHERE (SELECT {BOUNDS} FROM UNNEST([1])) OR ok", True),
        (f"WHERE (SELECT {BOUNDS}) OR ok", True),
        (
            f"WHERE (SELECT FALSE WHERE FALSE UNION ALL SELECT {BOUNDS} OR ok)",
            True,
        ),
        (
            f"WHERE EXISTS (SELECT 1 FROM UNNEST([1]) WHERE {BOUNDS}) OR ok",
            True,
        ),
        # A qualified inner bound may refer to the outer row, so it counts.
        (
            "SELECT COUNT(*) FROM items o WHERE EXISTS (SELECT 1 FROM items i"
            f" WHERE i.{LOWER} AND i.{UPPER}) OR TRUE",
            True,
        ),
        (f"SELECT * FROM a JOIN b JOIN c ON {BOUNDS} ON x OR y", False),
        (f"SELECT * FROM a JOIN b JOIN c ON x OR y ON {BOUNDS}", False),
        (
            f"SELECT * FROM a JOIN b ON {BOUNDS} AND s = STRUCT<x INT64, y INT64>(1, 2) OR ok",
            True,
        ),
        (
            f"SELECT timestamp, COUNT(*) FROM items GROUP BY timestamp HAVING ({BOUNDS}) OR ok",
            True,
        ),
        (
            f"SELECT timestamp, ROW_NUMBER() OVER () AS n FROM items QUALIFY ({BOUNDS}) OR n = 1",
            True,
        ),
    ],
)
def test_filter_scopes(expression, has_or):
  assert check.has_or_bypassing_time_bound(expression) == has_or


@pytest.mark.parametrize(
    ("name", "query"),
    [
        (
            "dash_comment_lone_cr",
            f"WHERE {LOWER} AND {UPPER} -- note\rOR TRUE\n",
        ),
        (
            "hash_comment_lone_cr",
            f"WHERE {LOWER} AND {UPPER} # note\rOR TRUE\n",
        ),
        (
            "cr_only_query",
            "\r".join(
                [
                    "-- header",
                    "SELECT COUNT(DISTINCT session_id) AS sessions",
                    "FROM `YOUR_PROJECT_ID.YOUR_DATASET_ID.adk_events`",
                    f"WHERE {LOWER} AND {UPPER}",
                    "  OR TRUE",
                    "",
                ]
            ),
        ),
    ],
)
def test_lone_cr_ends_line_comment(name, query):
  """BigQuery ends `--` and `#` comments at `\\r` as well as `\\n`."""

  assert check.has_or_bypassing_time_bound(query), name
  stripped = check.active_sql(query)
  assert "OR TRUE" in stripped
  assert LOWER in stripped and UPPER in stripped
  assert "note" not in stripped and "header" not in stripped


@pytest.mark.parametrize(
    ("query", "has_or"),
    [
        (
            "WHERE (SELECT AS STRUCT * EXCEPT (a),\n"
            f"  {LOWER}\n"
            f"  AND {UPPER} OR TRUE AS ok\n"
            "FROM UNNEST([STRUCT(1 AS a, 2 AS b)])).ok",
            True,
        ),
        (
            "WHERE (SELECT AS STRUCT t.* EXCEPT (a),\n"
            f"  {LOWER}\n"
            f"  AND {UPPER} OR TRUE AS ok\n"
            "FROM UNNEST([STRUCT(1 AS a, 2 AS b)]) AS t).ok",
            True,
        ),
        (
            f"WHERE {BOUNDS} AND EXISTS ("
            f"SELECT * FROM a WHERE {BOUNDS} "
            "EXCEPT DISTINCT "
            "SELECT * FROM b WHERE x OR y)",
            False,
        ),
        (f"WHERE (SELECT {BOUNDS} EXCEPT DISTINCT SELECT x OR y)", False),
    ],
    ids=[
        "star_except",
        "qualified_star_except",
        "set_op_except_distinct",
        "set_op_except_distinct_projection",
    ],
)
def test_star_except_in_nested_projection(query, has_or):
  assert check.has_or_bypassing_time_bound(query) == has_or


@pytest.mark.parametrize(
    ("query", "has_or"),
    [
        (f"WHERE {BOUNDS} AND status = '''it's OR TRUE'''", False),
        (f'WHERE {BOUNDS} AND status = """a"b OR TRUE"""', False),
        (
            f"WHERE {BOUNDS} AND a = '''it's''' OR TRUE AND b = '''don't'''",
            True,
        ),
        (
            f'WHERE {BOUNDS} AND a = """x"y""" OR TRUE AND b = """p"q"""',
            True,
        ),
    ],
    ids=[
        "single_triple_quoted_safe",
        "double_triple_quoted_safe",
        "single_triple_quoted_bypass",
        "double_triple_quoted_bypass",
    ],
)
def test_triple_quoted_literals_with_embedded_quotes(query, has_or):
  assert check.has_or_bypassing_time_bound(query) == has_or


def test_nested_is_distinct_from_keeps_projection_open():
  query = (
      f"WHERE (SELECT status IS DISTINCT FROM 'ok' AND {BOUNDS} OR TRUE"
      " FROM UNNEST([1]))"
  )
  assert check.has_or_bypassing_time_bound(query) is True


def test_readme_documents_or_true():
  """Keep the check and its limitations visible to editors of the SQL."""

  readme = (PUBLIC_DEMO_QUERIES / "README.md").read_text(encoding="utf-8")
  assert "rejects an `OR`" in readme
  assert "`HAVING`, or `QUALIFY`" in readme
  assert "nested `FROM` expression" in readme
  assert "Bypasses that pass lint must still fail review." in readme
