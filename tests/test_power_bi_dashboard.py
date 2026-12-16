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

"""Tests for the Power BI dashboard: drift, parity, schema, docs, CI guard.

Mirrors tests/test_looker_studio_dashboard.py for the Power BI (PBIP) port.
Schema-dependent tests run only when BQAA_POWER_BI_SCHEMAS_DIR is set; a guard
test verifies the CI workflow cannot silently skip them.
"""

import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import urllib.parse
import urllib.request

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
POWER_BI = ROOT / "dashboards" / "power_bi"
LOOKER = ROOT / "dashboards" / "looker_studio"


# ---------------------------------------------------------------------------
# Module loading helpers
# ---------------------------------------------------------------------------


def _load_tool_module(name):
  module_path = POWER_BI / "tools" / f"{name}.py"
  if not module_path.exists():
    pytest.skip(f"tool module not found: {module_path}")
  spec = importlib.util.spec_from_file_location(f"power_bi_{name}", module_path)
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _power_bi_generated():
  """Return True if the generated Power BI project exists."""
  return (POWER_BI / "BQAA_Agent_Analytics.SemanticModel").exists()


def _skip_if_not_generated():
  if not _power_bi_generated():
    pytest.skip(
        "Power BI generated files not present yet " "(S1/S2 not merged)"
    )


# ---------------------------------------------------------------------------
# Drift tests (§7.5 S3)
# ---------------------------------------------------------------------------


class TestDrift:
  """Generator --check must pass on the committed generated files."""

  def test_check_passes_on_clean_tree(self):
    _skip_if_not_generated()
    gen_path = POWER_BI / "tools" / "generate_pbip.py"
    if not gen_path.exists():
      pytest.skip("generate_pbip.py not found")
    result = subprocess.run(
        [sys.executable, str(gen_path), "--check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert (
        result.returncode == 0
    ), f"--check failed:\n{result.stdout}\n{result.stderr}"

  def test_check_detects_drift_on_modified_copy(self, tmp_path):
    """A deliberately broken copy in tmp_path must make check_generated_files return drift."""
    _skip_if_not_generated()
    import shutil

    gen_mod = _load_tool_module("generate_pbip")
    assert gen_mod.check_generated_files(power_bi_root=POWER_BI) == []

    tmp_copy_dir = tmp_path / "power_bi"
    shutil.copytree(POWER_BI, tmp_copy_dir)
    report_path = (
        tmp_copy_dir
        / "BQAA_Agent_Analytics.Report"
        / "definition"
        / "report.json"
    )
    broken_obj = json.loads(report_path.read_text())
    broken_obj["pages"] = []
    report_path.write_text(json.dumps(broken_obj, indent=2) + "\n")

    diffs = gen_mod.check_generated_files(power_bi_root=tmp_copy_dir)
    assert (
        diffs
    ), "check_generated_files should return drift errors on a modified copy"
    assert any("report.json" in d for d in diffs)


# ---------------------------------------------------------------------------
# Parity tests (§7.4)
# ---------------------------------------------------------------------------


class TestParity:
  """Chart manifest ↔ visuals ↔ measures ↔ oracle parity."""

  def test_manifest_has_37_charts(self):
    manifest = _load_manifest()
    charts = manifest.get("charts", [])
    assert (
        len(charts) == 37
    ), f"Expected 37 charts in manifest, got {len(charts)}"

  def test_37_unique_product_titles(self):
    manifest = _load_manifest()
    product = _load_product_contract()
    titles = set()
    for chart in manifest.get("charts", []):
      title = _get_product_title(product, chart["id"])
      if title:
        titles.add(title)
    assert (
        len(titles) == 37
    ), f"Expected 37 unique product titles, got {len(titles)}"

  def test_all_chart_ids_under_50_chars(self):
    manifest = _load_manifest()
    for chart in manifest.get("charts", []):
      assert (
          len(chart["id"]) <= 50
      ), f"Chart id '{chart['id']}' exceeds 50 characters"

  def test_oracle_files_exist(self):
    manifest = _load_manifest()
    oracle_dir = LOOKER / "oracle" / "queries"
    for chart in manifest.get("charts", []):
      oracle_path = oracle_dir / f"{chart['id']}.sql"
      assert (
          oracle_path.exists()
      ), f"Oracle file missing for chart '{chart['id']}'"

  def test_visual_names_match_manifest_ids(self):
    _skip_if_not_generated()
    manifest = _load_manifest()
    manifest_ids = {c["id"] for c in manifest.get("charts", [])}
    # Collect all visual names from report pages.
    visual_names = _collect_visual_names()
    # Non-data visual ids from spec.
    non_data_ids = {
        "usage-nondata-1",
        "usage-nondata-2",
        "usage-nondata-3",
        "usage-nondata-4",
        "performance-nondata-1",
        "performance-nondata-2",
        "performance-nondata-3",
        "performance-nondata-4",
        "performance-nondata-5",
    }
    # Also slicer/heading/header-button/table visual names.
    non_parity = non_data_ids | {
        "page-heading",
        "slicer-date",
        "slicer-agent",
        "slicer-user-id",
        "slicer-trace-id",
        "slicer-span-id",
        "reset-filters",
        "drillthrough-back",
        "trace-inspector-table",
    }
    parity_visuals = visual_names - non_parity
    assert parity_visuals == manifest_ids, (
        f"Parity visual mismatch.\n"
        f"Missing: {manifest_ids - parity_visuals}\n"
        f"Extra: {parity_visuals - manifest_ids}"
    )

  def test_visual_names_unique_per_page(self):
    _skip_if_not_generated()
    pages_dir = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    )
    if not pages_dir.exists():
      pytest.skip("Report pages not generated")
    for page_dir in sorted(pages_dir.iterdir()):
      if not page_dir.is_dir():
        continue
      visuals_dir = page_dir / "visuals"
      if not visuals_dir.exists():
        continue
      names = set()
      for vdir in visuals_dir.iterdir():
        if not vdir.is_dir():
          continue
        visual_json = vdir / "visual.json"
        if visual_json.exists():
          vobj = json.loads(visual_json.read_text())
          vname = vobj.get("name", vdir.name)
          assert vname not in names, (
              f"Duplicate visual name '{vname}' on page " f"'{page_dir.name}'"
          )
          names.add(vname)

  def test_visual_names_under_50_chars(self):
    _skip_if_not_generated()
    visual_names = _collect_visual_names()
    for vname in visual_names:
      assert len(vname) <= 50, f"Visual name '{vname}' exceeds 50 characters"

  def test_no_distinctcount_only_no_blank(self):
    """TMDL must use DISTINCTCOUNTNOBLANK, never DISTINCTCOUNT."""
    _skip_if_not_generated()
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    events_path = model_dir / "tables" / "events_v1.tmdl"
    if not events_path.exists():
      pytest.skip("events_v1.tmdl not found")
    text = events_path.read_text()
    assert (
        "DISTINCTCOUNT(" not in text
    ), "Found DISTINCTCOUNT( — must use DISTINCTCOUNTNOBLANK"

  def test_distinctcountnoblank_present(self):
    """At least one DISTINCTCOUNTNOBLANK must appear."""
    _skip_if_not_generated()
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    events_path = model_dir / "tables" / "events_v1.tmdl"
    if not events_path.exists():
      pytest.skip("events_v1.tmdl not found")
    text = events_path.read_text()
    assert "DISTINCTCOUNTNOBLANK" in text

  def test_29_event_columns_present(self):
    """All 29 events_v1 columns are really declared, bound and typed.

    Reads the actual `column` blocks (`///` description lines are skipped), so
    a comment can never stand in for a declaration.
    """
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    events_path = model_dir / "tables" / "events_v1.tmdl"
    if not events_path.exists():
      pytest.skip("events_v1.tmdl not found")
    text = events_path.read_text()
    expected_columns = [
        "timestamp",
        "event_type",
        "agent",
        "session_id",
        "invocation_id",
        "user_id",
        "trace_id",
        "span_id",
        "parent_span_id",
        "status",
        "error_message",
        "is_truncated",
        "usage_prompt_tokens",
        "usage_completion_tokens",
        "usage_total_tokens",
        "llm_total_ms",
        "ttft_ms",
        "model_version",
        "tool_completed_name",
        "tool_completed_origin",
        "tool_completed_total_ms",
        "tool_error_name",
        "tool_error_origin",
        "tool_error_total_ms",
        "event_date",
        "event_pk",
        "llm_response_pk",
        "tool_completed_pk",
        "tool_error_pk",
    ]
    columns, parse_errors = val_mod._parse_tmdl_columns(text, "events_v1.tmdl")
    assert not parse_errors, parse_errors
    declared = [col["name"] for col in columns]
    assert len(declared) == len(expected_columns) == 29
    assert sorted(declared) == sorted(expected_columns)
    for col in columns:
      assert col.get("sourceColumn") == col["name"], col
      assert col.get("dataType") in val_mod.VALID_DATA_TYPES, col
    assert val_mod._check_events_columns(text) == []

  def test_50_measures_present(self):
    """All 50 measures are really declared in events_v1.tmdl.

    Reads the actual `measure` declarations (`///` description lines are
    skipped), so a description naming a measure cannot satisfy the check.
    """
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    events_path = model_dir / "tables" / "events_v1.tmdl"
    if not events_path.exists():
      pytest.skip("events_v1.tmdl not found")
    text = events_path.read_text()
    expected_measures = [
        "Total Tokens",
        "Total Traces",
        "Total Sessions",
        "Total Users",
        "Total Events",
        "LLM Calls",
        "Tool Completion Events",
        "Distinct Tool Invocations",
        "Tool Errors",
        "Avg Tool Latency (ms)",
        "Avg LLM Latency (ms)",
        "P50 Tool Latency (ms)",
        "P75 Tool Latency (ms)",
        "P90 Tool Latency (ms)",
        "P99 Tool Latency (ms)",
        "P50 LLM Latency (ms)",
        "P75 LLM Latency (ms)",
        "P90 LLM Latency (ms)",
        "P99 LLM Latency (ms)",
        "Traces for Agents With Tokens",
        "KPI Total Tokens",
        "KPI Total Tokens Prior",
        "KPI Total Tokens Change %",
        "KPI Total Traces",
        "KPI Total Traces Prior",
        "KPI Total Traces Change %",
        "KPI Total Sessions",
        "KPI Total Sessions Prior",
        "KPI Total Sessions Change %",
        "KPI Total LLM Calls",
        "KPI Total LLM Calls Prior",
        "KPI Total LLM Calls Change %",
        "KPI Total Users",
        "KPI Total Users Prior",
        "KPI Total Users Change %",
        "KPI Tool Errors",
        "KPI Tool Errors Prior",
        "KPI Tool Errors Change %",
        "Token Usage by Agent",
        "Top 5 Users by Token Consumption",
        "Top 5 Users by Traces",
        "Traces by Agent",
        "Top 5 Agents by Sessions",
        "Tool Invocations",
        "Tool Completions by Agent",
        "Top 5 Users by Sessions",
        "Top 5 Users by Events",
        "Top 5 Agents by Tool Errors",
        "Top 5 Tools by Errors",
        "Top 5 Agents by LLM Calls",
    ]
    declared = [m["name"] for m in val_mod._parse_tmdl_measures(text)]
    assert len(declared) == len(set(declared)) == len(expected_measures) == 50
    assert sorted(declared) == sorted(expected_measures)

  def test_measure_count_is_50(self):
    """Count of measure declarations must be exactly 50."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    events_path = model_dir / "tables" / "events_v1.tmdl"
    if not events_path.exists():
      pytest.skip("events_v1.tmdl not found")
    text = events_path.read_text()
    measure_re = re.compile(r"^\s*measure\s+", re.MULTILINE)
    count = len(measure_re.findall(text))
    assert count == 50, f"Expected 50 measures, found {count}"
    assert len(val_mod._parse_tmdl_measures(text)) == count

  def test_no_uuid4_calls(self):
    """uuid.uuid4 must never be called in any tool."""
    tools_dir = POWER_BI / "tools"
    if not tools_dir.exists():
      pytest.skip("tools directory not found")
    for py_file in tools_dir.glob("*.py"):
      text = py_file.read_text()
      assert "uuid4" not in text, f"uuid4 found in {py_file.name}"

  def test_tmdl_no_semicolon_in_sql(self):
    """I8: no ; (or other M-escape hazard) in the SQL expressions.tmdl builds.

    Scans the literals of the real `EventsSelectLines` list and `EventsSql`
    expression.  The test first proves it found the 128 SELECT lines, so it
    cannot pass by matching nothing.
    """
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    model_dir = POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    expr_path = model_dir / "expressions.tmdl"
    if not expr_path.exists():
      pytest.skip("expressions.tmdl not found")
    text = expr_path.read_text()
    select = re.search(r"\bEventsSelectLines\s*=\s*\{", text)
    assert select is not None, "EventsSelectLines not found"
    literals, problem = val_mod._m_string_list(text, select.end())
    assert problem is None, problem
    assert len(literals) == 128
    assert literals[0] == "SELECT"
    assert not [lit for lit in literals if ";" in lit]
    assert val_mod._check_events_sql(text) == []

  def test_listener_matrix_nofilter(self):
    """visualInteractions NoFilter set must match F4 exactly.

    Each page's NoFilter pairs should only reference visuals on that
    page. The 4 F4 exception charts that do NOT listen to User ID are:
    usage-top-5-users-with-most-tokens-consumption and
    usage-token-usage-split-by-agent (on token-consumption page), and
    usage-top-5-users-with-most-traces and usage-traces-split-by-agent
    (on agent-and-sessions page).
    """
    _skip_if_not_generated()
    pages_dir = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    )
    if not pages_dir.exists():
      pytest.skip("Report pages not generated")
    # F4 exceptions: these 4 charts do NOT listen to User ID.
    non_uid = {
        "usage-top-5-users-with-most-tokens-consumption",
        "usage-token-usage-split-by-agent",
        "usage-top-5-users-with-most-traces",
        "usage-traces-split-by-agent",
    }
    # Expected NoFilter pairs, keyed by (page, source, target).
    # token-consumption has the 2 token exception charts.
    # agent-and-sessions has the 2 trace exception charts.
    expected_nf = {
        (
            "token-consumption",
            "slicer-user-id",
            "usage-top-5-users-with-most-tokens-consumption",
        ),
        (
            "token-consumption",
            "slicer-user-id",
            "usage-token-usage-split-by-agent",
        ),
        (
            "agent-and-sessions",
            "slicer-user-id",
            "usage-top-5-users-with-most-traces",
        ),
        (
            "agent-and-sessions",
            "slicer-user-id",
            "usage-traces-split-by-agent",
        ),
    }
    actual_nf = set()
    for page_dir in sorted(pages_dir.iterdir()):
      if not page_dir.is_dir():
        continue
      page_json = page_dir / "page.json"
      if not page_json.exists():
        continue
      page_obj = json.loads(page_json.read_text())
      # Collect visual names on this page.
      visuals_dir = page_dir / "visuals"
      page_visuals = set()
      if visuals_dir.exists():
        for vd in visuals_dir.iterdir():
          if vd.is_dir():
            page_visuals.add(vd.name)
      interactions = page_obj.get("visualInteractions", [])
      for i in interactions:
        if i.get("type") == "NoFilter":
          target = i.get("target", "")
          # Only count pairs where the target visual exists
          # on this page (per-page NoFilter set).
          if target in page_visuals:
            actual_nf.add((page_dir.name, i.get("source"), target))
    assert actual_nf == expected_nf, (
        f"NoFilter mismatch.\n"
        f"Expected: {expected_nf}\n"
        f"Actual: {actual_nf}"
    )

  def test_report_window_filter_hidden_and_locked(self):
    """Report window filter must be hidden and locked."""
    _skip_if_not_generated()
    report_json = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "report.json"
    )
    if not report_json.exists():
      pytest.skip("report.json not found")
    obj = json.loads(report_json.read_text())
    filters = obj.get("filterConfig", {}).get("filters", [])
    window_filter = None
    for f in filters:
      if f.get("name") == "bqaa-report-window":
        window_filter = f
        break
    assert (
        window_filter is not None
    ), "Report window filter 'bqaa-report-window' not found"
    assert (
        window_filter.get("isHiddenInViewMode") is True
    ), "Window filter must be hidden"
    assert (
        window_filter.get("isLockedInViewMode") is True
    ), "Window filter must be locked"

  def test_slicer_sync_groups(self):
    """Each page must have all 5 slicer sync groups."""
    _skip_if_not_generated()
    pages_dir = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    )
    if not pages_dir.exists():
      pytest.skip("Report pages not generated")
    expected_groups = {
        "bqaa-date",
        "bqaa-agent",
        "bqaa-user-id",
        "bqaa-trace-id",
        "bqaa-span-id",
    }
    for page_dir in sorted(pages_dir.iterdir()):
      if not page_dir.is_dir():
        continue
      visuals_dir = page_dir / "visuals"
      if not visuals_dir.exists():
        continue
      found_groups = set()
      for vdir in visuals_dir.iterdir():
        if not vdir.is_dir():
          continue
        vjson = vdir / "visual.json"
        if not vjson.exists():
          continue
        vobj = json.loads(vjson.read_text())
        sync = vobj.get("visual", {}).get("syncGroup", {})
        group = sync.get("groupName", "")
        if group:
          found_groups.add(group)
      assert found_groups == expected_groups, (
          f"Page '{page_dir.name}': sync groups "
          f"{found_groups} != {expected_groups}"
      )

  def test_report_pages_present(self):
    """The 8 report pages and the hidden drill-through page are present."""
    _skip_if_not_generated()
    pages_dir = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    )
    if not pages_dir.exists():
      pytest.skip("Report pages not generated")
    page_dirs = [d for d in pages_dir.iterdir() if d.is_dir()]
    assert len(page_dirs) == 9, f"Expected 9 pages, found {len(page_dirs)}"
    expected_names = {
        "token-consumption",
        "agent-and-sessions",
        "tool-usage",
        "llm-interactions",
        "user-analytics",
        "latency",
        "errors",
        "trace-inspector",
        "trace-details",
    }
    actual_names = {d.name for d in page_dirs}
    assert actual_names == expected_names
    hidden = {
        d.name
        for d in page_dirs
        if json.loads((d / "page.json").read_text()).get("visibility")
        == "HiddenInViewMode"
    }
    assert hidden == {"trace-details"}

  @pytest.mark.parametrize("page", ["trace-inspector", "trace-details"])
  def test_trace_inspector_columns(self, page):
    """The Trace Inspector table is a tableEx with the 16 validator columns."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    table_json = (
        POWER_BI
        / "BQAA_Agent_Analytics.Report"
        / "definition"
        / "pages"
        / page
        / "visuals"
        / "trace-inspector-table"
        / "visual.json"
    )
    if not table_json.exists():
      pytest.skip("Trace Inspector table not generated")
    vobj = json.loads(table_json.read_text())
    assert (
        vobj.get("visual", {}).get("visualType") == "tableEx"
    ), "Trace Inspector should be tableEx"
    projections = vobj["visual"]["query"]["queryState"]["Values"]["projections"]
    assert [p["nativeQueryRef"] for p in projections] == (
        val_mod.TRACE_INSPECTOR_COLUMNS
    )
    assert len(val_mod.TRACE_INSPECTOR_COLUMNS) == 16

  def test_no_overlaps_per_page(self):
    """No two visual rects should overlap on any page."""
    _skip_if_not_generated()
    pages_dir = (
        POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    )
    if not pages_dir.exists():
      pytest.skip("Report pages not generated")
    for page_dir in sorted(pages_dir.iterdir()):
      if not page_dir.is_dir():
        continue
      visuals_dir = page_dir / "visuals"
      if not visuals_dir.exists():
        continue
      rects = []
      for vdir in visuals_dir.iterdir():
        if not vdir.is_dir():
          continue
        vjson = vdir / "visual.json"
        if not vjson.exists():
          continue
        vobj = json.loads(vjson.read_text())
        pos = vobj.get("position", vobj.get("visual", {}).get("position", {}))
        x = pos.get("x")
        y = pos.get("y")
        w = pos.get("width")
        h = pos.get("height")
        if all(v is not None for v in [x, y, w, h]):
          rects.append((x, y, w, h, vobj.get("name")))
      # Check pairwise non-overlap.
      for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
          x1, y1, w1, h1, n1 = rects[i]
          x2, y2, w2, h2, n2 = rects[j]
          if x1 < x2 + w2 and x1 + w1 > x2 and y1 < y2 + h2 and y1 + h1 > y2:
            pytest.fail(
                f"Overlap on page '{page_dir.name}': "
                f"{n1}({x1},{y1},{w1}x{h1}) and "
                f"{n2}({x2},{y2},{w2}x{h2})"
            )


# ---------------------------------------------------------------------------
# Check-can-fail tests (#check-can-fail)
# ---------------------------------------------------------------------------


class TestCheckCanFail:
  """Each validator check must fail on a deliberately broken copy."""

  def test_distinctcount_detected(self, tmp_path):
    """Replacing DISTINCTCOUNTNOBLANK with DISTINCTCOUNT must fail validate_tmdl."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_model = tmp_path / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    shutil.copytree(
        POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition",
        tmp_model,
    )
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    events_path.write_text(
        events_path.read_text().replace("DISTINCTCOUNTNOBLANK", "DISTINCTCOUNT")
    )
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any("DISTINCTCOUNT(" in e for e in errors), errors

  def test_dropped_visual_detected(self, tmp_path):
    """Dropping a visual from a page must break validate_parity."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_report = tmp_path / "BQAA_Agent_Analytics.Report"
    shutil.copytree(POWER_BI / "BQAA_Agent_Analytics.Report", tmp_report)
    dropped = (
        tmp_report
        / "definition"
        / "pages"
        / "token-consumption"
        / "visuals"
        / "usage-total-tokens"
    )
    shutil.rmtree(dropped)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any("Missing parity visuals" in e for e in errors), errors

  def test_renamed_measure_detected(self, tmp_path):
    """Renaming a measure must break validate_tmdl."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_model = tmp_path / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    shutil.copytree(
        POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition",
        tmp_model,
    )
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    events_path.write_text(
        events_path.read_text().replace(
            "measure 'Total Tokens'", "measure 'Renamed Tokens'"
        )
    )
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any("missing measure 'Total Tokens'" in e for e in errors), errors

  def test_overlapping_rect_detected(self, tmp_path):
    """An overlapping visual rect in tmp_path must be caught by validate_parity."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_report = tmp_path / "BQAA_Agent_Analytics.Report"
    shutil.copytree(POWER_BI / "BQAA_Agent_Analytics.Report", tmp_report)
    vjson_path = (
        tmp_report
        / "definition"
        / "pages"
        / "token-consumption"
        / "visuals"
        / "usage-total-tokens"
        / "visual.json"
    )
    vobj = json.loads(vjson_path.read_text())
    vobj["position"]["x"] = 0
    vobj["position"]["y"] = 0
    vobj["position"]["width"] = 1280
    vobj["position"]["height"] = 720
    vjson_path.write_text(json.dumps(vobj, indent=2) + "\n")
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any("Overlap on page" in e for e in errors), errors

  # -- Header buttons, drill-through and theme reference (D12, D17) ----------

  @staticmethod
  def _copy_report(tmp_path):
    import shutil

    tmp_report = tmp_path / "BQAA_Agent_Analytics.Report"
    shutil.copytree(POWER_BI / "BQAA_Agent_Analytics.Report", tmp_report)
    return tmp_report

  @staticmethod
  def _rewrite_json(path, mutate):
    obj = json.loads(path.read_text())
    mutate(obj)
    path.write_text(json.dumps(obj, indent=2) + "\n")

  def test_ux_controls_pass_on_the_generated_report(self):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    report = POWER_BI / "BQAA_Agent_Analytics.Report"
    assert val_mod._check_ux_controls(report) == []
    assert val_mod._check_action_buttons(report) == []
    assert val_mod._check_card_selectors(report) == []

  def test_dropped_reset_filters_button_detected(self, tmp_path):
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    shutil.rmtree(pages / "errors" / "visuals" / "reset-filters")
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert "Page 'errors': missing header button 'reset-filters'" in errors

  def test_reset_filters_button_must_clear_all_slicers(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    path = pages / "latency" / "visuals" / "reset-filters" / "visual.json"
    path.write_text(
        path.read_text().replace("'ClearAllSlicers'", "'ApplyAllSlicers'")
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(
        "header button 'reset-filters' must be an actionButton with action"
        " 'ClearAllSlicers'" in e
        for e in errors
    ), errors

  def test_back_button_outside_the_drillthrough_page_detected(self, tmp_path):
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    shutil.copytree(
        pages / "trace-details" / "visuals" / "drillthrough-back",
        pages / "errors" / "visuals" / "drillthrough-back",
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'errors': unexpected header button 'drillthrough-back'" in errors
    )

  def test_reset_filters_on_the_drillthrough_page_detected(self, tmp_path):
    """Clear all slicers cannot clear the drill-through filter there."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    shutil.copytree(
        pages / "errors" / "visuals" / "reset-filters",
        pages / "trace-details" / "visuals" / "reset-filters",
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-details': unexpected header button 'reset-filters'"
        in errors
    )

  def test_missing_drillthrough_binding_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages / "trace-details" / "page.json",
        lambda page: page.pop("pageBinding"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-details': pageBinding must have type 'Drillthrough'"
        in errors
    )

  def test_visible_drillthrough_page_detected(self, tmp_path):
    """A visible drill-through page would keep its filters from the tabs."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages / "trace-details" / "page.json",
        lambda page: page.pop("visibility"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-details': the drill-through page must have visibility"
        " 'HiddenInViewMode'" in errors
    )

  def test_drillthrough_binding_on_a_report_page_detected(self, tmp_path):
    """Review finding 3: the visible Trace Inspector took drill-through."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    drill = json.loads((pages / "trace-details" / "page.json").read_text())

    def _add_binding(page):
      page["pageBinding"] = drill["pageBinding"]
      page["filterConfig"] = drill["filterConfig"]

    self._rewrite_json(pages / "trace-inspector" / "page.json", _add_binding)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-inspector': only 'trace-details' is a drill-through target"
        in errors
    )

  def test_hidden_report_page_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _hide(page):
      page["visibility"] = "HiddenInViewMode"

    self._rewrite_json(pages / "errors" / "page.json", _hide)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert "Page 'errors': a report page must not be hidden" in errors

  def test_dropped_drillthrough_page_detected(self, tmp_path):
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    shutil.rmtree(pages / "trace-details")
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(e.startswith("Report pages [") for e in errors), errors
    assert "Page 'trace-details': missing trace-inspector-table" in errors

  def test_drillthrough_filter_must_be_created_by_drillthrough(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _user_filter(page):
      page["filterConfig"]["filters"][1]["howCreated"] = "User"

    self._rewrite_json(pages / "trace-details" / "page.json", _user_filter)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(
        "must have howCreated 'Drillthrough'" in e for e in errors
    ), errors

  def test_dropped_drillthrough_field_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages / "trace-details" / "page.json",
        lambda page: page["pageBinding"]["parameters"].pop(),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any("drill-through fields" in e for e in errors), errors

  def test_dropped_tool_error_latency_column_detected(self, tmp_path):
    """Review finding 4: a tool-error row needs tool_error_total_ms."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _drop_column(vobj):
      values = vobj["visual"]["query"]["queryState"]["Values"]
      values["projections"] = [
          p
          for p in values["projections"]
          if p["nativeQueryRef"] != "tool_error_total_ms"
      ]

    self._rewrite_json(
        pages
        / "trace-details"
        / "visuals"
        / "trace-inspector-table"
        / "visual.json",
        _drop_column,
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(
        e.startswith("Page 'trace-details': trace-inspector-table: columns")
        for e in errors
    ), errors

  # -- Button render contract and card selectors (review finding 1, 2) -------

  @staticmethod
  def _merge_entries(vobj, name):
    """Fold a button object's show entry into its default styling entry."""
    objects = vobj["visual"]["objects"]
    show, style = objects[name]
    objects[name] = [
        {
            "properties": {**show["properties"], **style["properties"]},
            "selector": {"id": "default"},
        }
    ]

  def test_merged_button_fill_entry_detected(self, tmp_path):
    """The P1 shape: show, fillColor and transparency in one entry."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages
        / "user-analytics"
        / "visuals"
        / "usage-nondata-3"
        / "visual.json",
        lambda vobj: self._merge_entries(vobj, "fill"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Button 'user-analytics/usage-nondata-3': fill entry 1 must hold only"
        " show, without a selector" in errors
    )

  def test_merged_button_outline_entry_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages / "errors" / "visuals" / "reset-filters" / "visual.json",
        lambda vobj: self._merge_entries(vobj, "outline"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Button 'errors/reset-filters': outline entry 1 must hold only show,"
        " without a selector" in errors
    )

  def test_single_entry_button_shape_detected(self, tmp_path):
    """One selector-less shape entry renders a flat rectangle."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _drop_default_shape(vobj):
      vobj["visual"]["objects"]["shape"].pop()

    self._rewrite_json(
        pages / "latency" / "visuals" / "performance-nondata-3" / "visual.json",
        _drop_default_shape,
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(
        e.startswith("Button 'latency/performance-nondata-3': shape must name")
        for e in errors
    ), errors

  def test_short_button_detected(self, tmp_path):
    """A button below 40 px clips its label."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _shrink(vobj):
      vobj["position"]["height"] = 36

    self._rewrite_json(
        pages / "latency" / "visuals" / "reset-filters" / "visual.json",
        _shrink,
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Button 'latency/reset-filters': height 36 is outside 40-56 px"
        in errors
    )

  def test_button_container_background_detected(self, tmp_path):
    """The default container background draws a white box around the fill."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages
        / "trace-details"
        / "visuals"
        / "drillthrough-back"
        / "visual.json",
        lambda vobj: vobj["visual"]["visualContainerObjects"].pop("background"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Button 'trace-details/drillthrough-back': "
        "visualContainerObjects.background must be hidden" in errors
    )

  def test_card_metadata_selector_detected(self, tmp_path):
    """The finding 2 shape: Power BI drops a metadata-scoped card entry."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    selector = {"metadata": "events_v1.KPI Total Tokens Change %"}

    def _scope_to_change(vobj):
      vobj["visual"]["objects"].setdefault("value", []).append(
          {
              "properties": {
                  "showBlankAs": {"expr": {"Literal": {"Value": "'n/a'"}}}
              },
              "selector": selector,
          }
      )

    self._rewrite_json(
        pages
        / "token-consumption"
        / "visuals"
        / "usage-total-tokens"
        / "visual.json",
        _scope_to_change,
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Card 'token-consumption/usage-total-tokens': value selector "
        f"{selector!r} is not an {{'id': ...}} selector" in errors
    )

  def test_unresolvable_custom_theme_detected(self, tmp_path):
    """The display name "BQAA" does not resolve the registered theme."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    report = self._copy_report(tmp_path)

    def _display_name(rj):
      rj["themeCollection"]["customTheme"]["name"] = "BQAA"

    self._rewrite_json(report / "definition" / "report.json", _display_name)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert any(
        "customTheme name 'BQAA' is not a registered CustomTheme resource" in e
        for e in errors
    ), errors

  # -- A missing report file is an error, not a skipped check ----------------

  def test_missing_pages_json_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    (pages / "pages.json").unlink()
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Missing definition/pages/pages.json: cannot check the page order"
        in errors
    ), errors

  @pytest.mark.parametrize("page", ["errors", "trace-details"])
  def test_missing_page_json_detected(self, tmp_path, page):
    """A report page or the drill-through page without its page.json fails."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    (pages / page / "page.json").unlink()
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Missing definition/pages/{page}/page.json: cannot check the page"
        " visibility and drill-through binding" in errors
    ), errors

  def test_missing_report_json_detected(self, tmp_path):
    """Both checks that read report.json report it missing."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    report = self._copy_report(tmp_path)
    (report / "definition" / "report.json").unlink()
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Missing definition/report.json: cannot check the custom theme"
        " reference" in errors
    ), errors
    assert (
        "Missing definition/report.json: cannot check the report filters"
        in errors
    ), errors

  # -- Card blanks (README D5) -----------------------------------------------

  @pytest.mark.parametrize("selector", [{"id": "default"}, None])
  def test_card_blank_label_for_every_callout_detected(
      self, tmp_path, selector
  ):
    """A showBlankAs entry for every callout also relabels a blank headline."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    entry = {
        "properties": {"showBlankAs": {"expr": {"Literal": {"Value": "'n/a'"}}}}
    }
    if selector is not None:
      entry["selector"] = selector

    self._rewrite_json(
        pages
        / "token-consumption"
        / "visuals"
        / "usage-total-tokens"
        / "visual.json",
        lambda vobj: vobj["visual"]["objects"]
        .setdefault("value", [])
        .append(entry),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Card 'token-consumption/usage-total-tokens': value sets showBlankAs"
        " for every callout, so a blank headline would be relabelled too"
        " (README D5)" in errors
    ), errors

  # -- Web configurator bundle contents --------------------------------------

  _BUNDLE_PREFIX = "window.BQAA_PBIP_BUNDLE = Object.freeze("
  _BUNDLE_SUFFIX = ");\n"

  @classmethod
  def _rewrite_bundle(cls, power_bi_root, mutate):
    """Rewrites the docs/pbip-bundle.js payload, keeping its wrapper.

    Returns the bundle keys before the mutation and the mutated bundle.
    """
    path = power_bi_root / "docs" / "pbip-bundle.js"
    head, body = path.read_text(encoding="utf-8").split(cls._BUNDLE_PREFIX, 1)
    assert body.endswith(cls._BUNDLE_SUFFIX)
    bundle = json.loads(body[: -len(cls._BUNDLE_SUFFIX)])
    keys = sorted(bundle)
    mutate(bundle)
    path.write_text(
        head
        + cls._BUNDLE_PREFIX
        + json.dumps(bundle, indent=2, ensure_ascii=False)
        + cls._BUNDLE_SUFFIX,
        encoding="utf-8",
    )
    return keys, bundle

  @pytest.mark.parametrize(
      "corrupt",
      [
          lambda text: text.replace('"BQAA.json"', '"OTHER.json"'),
          lambda text: 7,
      ],
      ids=["edited", "not-a-string"],
  )
  def test_bundle_content_drift_detected(self, tmp_path, corrupt):
    """The bundle keeps its 135 files and keys, but one file's content differs."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    key = "BQAA_Agent_Analytics.Report/definition/report.json"

    def _corrupt(bundle):
      original = bundle[key]
      bundle[key] = corrupt(original)
      assert bundle[key] != original

    keys, bundle = self._rewrite_bundle(pbi, _corrupt)
    assert len(keys) == 135 and sorted(bundle) == keys
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert (
        f"docs/pbip-bundle.js: bundled '{key}' differs from the committed file"
        in errors
    ), errors

  def test_bundle_entry_without_a_committed_file_detected(self, tmp_path):
    """A renamed bundle entry keeps the count but names no committed file."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    old = "BQAA_Agent_Analytics.Report/definition/version.json"
    new = "BQAA_Agent_Analytics.Report/definition/versions.json"

    def _rename(bundle):
      bundle[new] = bundle.pop(old)

    _, bundle = self._rewrite_bundle(pbi, _rename)
    assert len(bundle) == 135
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert (
        f"docs/pbip-bundle.js: bundled '{new}' has no committed file" in errors
    ), errors

  # -- Formatting and search settings (README D5, D15-D17) -------------------

  @pytest.mark.parametrize(
      "page,name,old,new",
      [
          (
              "tool-usage",
              "usage-tool-calls-over-time",
              "lineChart",
              "areaChart",
          ),
          (
              "token-consumption",
              "usage-total-tokens-consumption-over-the-time",
              "areaChart",
              "lineChart",
          ),
      ],
  )
  def test_visual_type_must_match_the_spec(
      self, tmp_path, page, name, old, new
  ):
    """The live validator reads chart types from report_visuals.yaml (D15).

    Power BI draws the committed visual.json, so the two must agree.
    """
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _retype(vobj):
      assert vobj["visual"]["visualType"] == old
      vobj["visual"]["visualType"] = new

    self._rewrite_json(pages / page / "visuals" / name / "visual.json", _retype)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Visual '{page}/{name}': visualType {new!r} != report_visuals.yaml"
        f" visual_type {old!r}" in errors
    ), errors

  @pytest.mark.parametrize("mode", [None, "'Between'"])
  def test_slicer_without_a_search_box_detected(self, tmp_path, mode):
    """Trace ID lists thousands of values, whatever its mode says (D17)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _drop_search(vobj):
      objects = vobj["visual"]["objects"]
      objects.pop("general")
      if mode is not None:
        objects["data"][0]["properties"]["mode"] = {
            "expr": {"Literal": {"Value": mode}}
        }

    self._rewrite_json(
        pages / "errors" / "visuals" / "slicer-trace-id" / "visual.json",
        _drop_search,
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Slicer 'errors/slicer-trace-id': general selfFilterEnabled None !="
        " 'true' (search box, README D17)" in errors
    ), errors

  @pytest.mark.parametrize(
      "prop,expected",
      [
          ("show", "true"),
          ("fontColor", "'#202124'"),
          ("fontSize", "12D"),
          ("bold", "true"),
      ],
  )
  def test_unstyled_chart_title_detected(self, tmp_path, prop, expected):
    """Chart titles are shown dark, 12pt and bold (D16)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    name = "usage-tool-invocations"

    def _drop(vobj):
      title = vobj["visual"]["visualContainerObjects"]["title"][0]
      title["properties"].pop(prop)

    self._rewrite_json(
        pages / "tool-usage" / "visuals" / name / "visual.json", _drop
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Visual 'tool-usage/{name}': title {prop} None != {expected!r}"
        " (README D16)" in errors
    ), errors

  def test_bar_chart_without_data_labels_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    name = "usage-tool-invocations"

    def _hide_labels(vobj):
      labels = vobj["visual"]["objects"]["labels"][0]["properties"]
      labels["show"] = {"expr": {"Literal": {"Value": "false"}}}

    self._rewrite_json(
        pages / "tool-usage" / "visuals" / name / "visual.json", _hide_labels
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Visual 'tool-usage/{name}': labels show 'false' != 'true'"
        " (README D16)" in errors
    ), errors

  def test_area_chart_value_axis_must_start_at_zero(self, tmp_path):
    """An area's fill encodes magnitude (D16)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    name = "usage-total-tokens-consumption-over-the-time"
    self._rewrite_json(
        pages / "token-consumption" / "visuals" / name / "visual.json",
        lambda vobj: vobj["visual"]["objects"].pop("valueAxis"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Visual 'token-consumption/{name}': valueAxis start None != '0D'"
        " (README D16)" in errors
    ), errors

  @pytest.mark.parametrize(
      "prop,expected",
      [("labelDisplayUnits", "1D"), ("labelPrecision", "0L")],
  )
  def test_latency_card_without_exact_values_detected(
      self, tmp_path, prop, expected
  ):
    """value_format: exact shows 4,512 ms rather than 4.5K (D16)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    name = "performance-p50-tool-latency"
    self._rewrite_json(
        pages / "latency" / "visuals" / name / "visual.json",
        lambda vobj: vobj["visual"]["objects"]["value"][0]["properties"].pop(
            prop
        ),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Visual 'latency/{name}': value {prop} None != {expected!r}"
        " (value_format 'exact', README D16)" in errors
    ), errors

  def test_unknown_card_value_format_detected(self, tmp_path):
    """A format the validator does not know cannot pass as checked."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    name = "performance-p50-tool-latency"
    self._set_entry_field(
        pbi / "spec" / "report_visuals.yaml",
        "parity_visuals",
        name,
        "value_format",
        "scientific",
    )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert (
        f"Visual 'latency/{name}': unknown value_format 'scientific'" in errors
    ), errors

  def test_parity_visual_without_a_spec_entry_detected(self, tmp_path):
    """A visual the spec does not list has no chart type to compare with."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    name = "usage-tool-calls-over-time"
    path = pbi / "spec" / "report_visuals.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["parity_visuals"] = [
        v for v in data["parity_visuals"] if v["id"] != name
    ]
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert (
        f"Visual 'tool-usage/{name}': no report_visuals.yaml entry" in errors
    ), errors

  def test_kpi_card_without_stacked_callouts_detected(self, tmp_path):
    """The change callout stacks under the headline value (D5)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"
    self._rewrite_json(
        pages
        / "token-consumption"
        / "visuals"
        / "usage-total-tokens"
        / "visual.json",
        lambda vobj: vobj["visual"]["objects"].pop("layout"),
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Visual 'token-consumption/usage-total-tokens': layout orientation"
        " None != '1D' (stacked callouts, README D5)" in errors
    ), errors

  # -- Drill-through page and header button details (README D12, D17) --------

  @pytest.mark.parametrize(
      "extra", ["bqaa-drillthrough-extra", "bqaa-drillthrough-agent"]
  )
  def test_drillthrough_filter_bound_to_no_parameter_detected(
      self, tmp_path, extra
  ):
    """An added filter fails, also under the name of a bound filter."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _extra_filter(page):
      filters = page["filterConfig"]["filters"]
      filters.append(dict(filters[1], name=extra))

    self._rewrite_json(pages / "trace-details" / "page.json", _extra_filter)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Page 'trace-details': filter '{extra}' is bound to no drill-through"
        " parameter" in errors
    ), errors

  def test_duplicate_drillthrough_parameter_name_detected(self, tmp_path):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _duplicate(page):
      parameters = page["pageBinding"]["parameters"]
      parameters[1]["name"] = parameters[0]["name"]

    self._rewrite_json(pages / "trace-details" / "page.json", _duplicate)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-details': duplicate drill-through parameter names"
        " ['bqaa-drillthrough-date-parameter']" in errors
    ), errors

  def test_drillthrough_display_name_detected(self, tmp_path):
    """The user manual tells users to pick Drill through -> Trace Details."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _rename(page):
      page["displayName"] = "Trace details"

    self._rewrite_json(pages / "trace-details" / "page.json", _rename)
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        "Page 'trace-details': displayName 'Trace details' != 'Trace Details'"
        in errors
    ), errors

  @pytest.mark.parametrize(
      "page,button,label",
      [
          ("latency", "reset-filters", "Reset filters"),
          ("trace-details", "drillthrough-back", "Back"),
      ],
  )
  def test_header_button_label_detected(self, tmp_path, page, button, label):
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    pages = self._copy_report(tmp_path) / "definition" / "pages"

    def _relabel(vobj):
      style = vobj["visual"]["objects"]["text"][1]
      assert style["selector"] == {"id": "default"}
      assert style["properties"]["text"] == {
          "expr": {"Literal": {"Value": f"'{label}'"}}
      }
      style["properties"]["text"] = {"expr": {"Literal": {"Value": "'Clear'"}}}

    self._rewrite_json(
        pages / page / "visuals" / button / "visual.json", _relabel
    )
    errors = val_mod.validate_parity(power_bi_root=tmp_path)
    assert (
        f"Page '{page}': header button '{button}' must be labelled {label!r},"
        " got \"'Clear'\"" in errors
    ), errors

  # -- Real declarations, not description lines (F8) -------------------------

  @staticmethod
  def _copy_model_definition(tmp_path):
    import shutil

    tmp_model = tmp_path / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    shutil.copytree(
        POWER_BI / "BQAA_Agent_Analytics.SemanticModel" / "definition",
        tmp_model,
    )
    return tmp_model

  @staticmethod
  def _edit_once(path, old, new):
    text = path.read_text()
    assert text.count(old) == 1, f"{old!r} occurs {text.count(old)}x"
    path.write_text(text.replace(old, new))

  def test_wrong_source_column_detected(self, tmp_path):
    """Editing only `sourceColumn:` fails although the `///` line still agrees."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    self._edit_once(
        events_path,
        "\t\tsourceColumn: agent\n",
        "\t\tsourceColumn: agent_renamed\n",
    )
    # A substring check would still be satisfied by the description line.
    assert "sourceColumn=agent dataType=string" in events_path.read_text()
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any(
        "column 'agent' has sourceColumn 'agent_renamed'" in e for e in errors
    ), errors

  @pytest.mark.parametrize(
      "new_type, expected",
      [
          ("notatype", "column 'event_type' has invalid dataType 'notatype'"),
          (
              "int64",
              "column 'event_type' has dataType 'int64', expected 'string'",
          ),
      ],
  )
  def test_wrong_data_type_detected(self, tmp_path, new_type, expected):
    """Editing only `dataType:` fails (invalid and valid-but-wrong types)."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    self._edit_once(
        events_path,
        "\tcolumn event_type\n\t\tdataType: string\n",
        f"\tcolumn event_type\n\t\tdataType: {new_type}\n",
    )
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any(expected in e for e in errors), errors

  def test_description_line_cannot_stand_in_for_a_column(self, tmp_path):
    """A `///` line naming a column is not a declaration of that column."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    self._edit_once(events_path, "\tcolumn agent\n", "\tcolumn agent_renamed\n")
    assert "/// Column agent " in events_path.read_text()
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any("missing column 'agent'" in e for e in errors), errors
    assert any("unexpected column 'agent_renamed'" in e for e in errors), errors

  def test_description_line_cannot_stand_in_for_a_measure(self, tmp_path):
    """A `///` line naming a measure is not a declaration of that measure."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    events_path = tmp_model / "tables" / "events_v1.tmdl"
    self._edit_once(
        events_path,
        "\tmeasure 'Total Events' = COUNTROWS('events_v1')\n",
        "\tmeasure 'Total Events Renamed' = COUNTROWS('events_v1')\n",
    )
    assert "/// measure Total Events " in events_path.read_text()
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any("missing measure 'Total Events'" in e for e in errors), errors
    assert any(
        "unexpected measure 'Total Events Renamed'" in e for e in errors
    ), errors

  @pytest.mark.parametrize(
      "literal, expected",
      [
          ('"SELECT;",', "contains ';'"),
          ('"SELECT ""x""",', "contains a double quote"),
          ('"SELECT #(lf)",', "unescaped '#('"),
      ],
      ids=["semicolon", "double-quote", "m-escape-sequence"],
  )
  def test_events_sql_hazards_detected(self, tmp_path, literal, expected):
    """I8: the real EventsSelectLines literals are scanned, not a lookalike."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    self._edit_once(
        tmp_model / "expressions.tmdl",
        '\t\t\t\t"SELECT",\n',
        f"\t\t\t\t{literal}\n",
    )
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any(expected in e for e in errors), errors

  @pytest.mark.parametrize(
      "old_frag, new_frag, expected",
      [
          (
              'AnchorSql = "SELECT MAX(',
              'AnchorSql = "SELECT; MAX(',
              "AnchorSql literal 1 contains ';'",
          ),
          (
              'AnchorSql = "SELECT MAX(',
              'AnchorSql = "SELECT ""x"" MAX(',
              "AnchorSql literal 1 contains a double quote",
          ),
          (
              'AnchorSql = "SELECT MAX(',
              'AnchorSql = "SELECT #(lf) MAX(',
              "AnchorSql literal 1 contains unescaped '#('",
          ),
          (
              "\"SELECT DATE(MAX(timestamp), 'UTC') AS newest_date FROM \"",
              "\"SELECT; DATE(MAX(timestamp), 'UTC') AS newest_date FROM \"",
              "FallbackAnchor literal 1 contains ';'",
          ),
      ],
  )
  def test_anchor_and_fallback_sql_hazards_detected(
      self, tmp_path, old_frag, new_frag, expected
  ):
    """I8: AnchorSql and FallbackAnchor literals are scanned for SQL hazards."""
    _skip_if_not_generated()
    val_mod = _load_tool_module("validate_pbip")
    tmp_model = self._copy_model_definition(tmp_path)
    self._edit_once(tmp_model / "expressions.tmdl", old_frag, new_frag)
    errors = val_mod.validate_tmdl(power_bi_root=tmp_path)
    assert any(expected in e for e in errors), errors

  # -- Oracle contract drift and missing specs (F4, F5, F13) -----------------

  def test_oracle_edit_without_regeneration_detected(self, tmp_path):
    """An edited cited oracle query is reported until the model is regenerated."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    gen_mod = _load_tool_module("generate_pbip")
    assert val_mod.validate_parity(power_bi_root=POWER_BI) == []
    assert gen_mod.check_generated_files(power_bi_root=POWER_BI) == []

    tmp_looker = tmp_path / "looker_studio"
    shutil.copytree(LOOKER, tmp_looker)
    query_path = tmp_looker / "oracle" / "queries" / "usage-total-traces.sql"
    sql = query_path.read_text()
    assert sql.count("INTERVAL 1 DAY") == 2
    query_path.write_text(sql.replace("INTERVAL 1 DAY", "INTERVAL 2 DAY"))

    errors = val_mod.validate_parity(
        power_bi_root=POWER_BI, looker_root=tmp_looker
    )
    assert any(
        "measure 'KPI Total Traces' oracle digest" in e for e in errors
    ), errors
    diffs = gen_mod.check_generated_files(
        power_bi_root=POWER_BI, looker_root=tmp_looker
    )
    assert any("events_v1.tmdl" in d for d in diffs), diffs

  def test_removed_oracle_alias_detected(self, tmp_path):
    """A measure whose oracle_column is not an output alias is reported."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_looker = tmp_path / "looker_studio"
    shutil.copytree(LOOKER, tmp_looker)
    query_path = tmp_looker / "oracle" / "queries" / "usage-total-tokens.sql"
    sql = query_path.read_text()
    alias_line = "  prev.value AS pop_total_tokens_prior,\n"
    assert sql.count(alias_line) == 1
    query_path.write_text(sql.replace(alias_line, ""))
    errors = val_mod.validate_parity(
        power_bi_root=POWER_BI, looker_root=tmp_looker
    )
    assert any(
        "oracle_column 'pop_total_tokens_prior' is not an output alias" in e
        for e in errors
    ), errors

  def test_oracle_distinct_count_column_mismatch_detected(self, tmp_path):
    """Mutating COUNT(DISTINCT session_id) to trace_id in oracle SQL fails parity."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_looker = tmp_path / "looker_studio"
    shutil.copytree(LOOKER, tmp_looker)
    query_path = tmp_looker / "oracle" / "queries" / "usage-total-sessions.sql"
    sql = query_path.read_text(encoding="utf-8")
    assert sql.count("COUNT(DISTINCT session_id)") == 2
    query_path.write_text(
        sql.replace("COUNT(DISTINCT session_id)", "COUNT(DISTINCT trace_id)"),
        encoding="utf-8",
    )
    errors = val_mod.validate_parity(
        power_bi_root=POWER_BI, looker_root=tmp_looker
    )
    assert any(
        "counts distinct 'session_id', but cited oracle query"
        " 'oracle/queries/usage-total-sessions.sql' does not contain"
        " COUNT(DISTINCT ... session_id)" in e
        for e in errors
    ), errors

  def test_top_n_limit_mismatch_detected(self, tmp_path):
    """A source manifest limit that disagrees with the oracle LIMIT fails.

    The visual-side cases (top_n above the source rows, top_n different from
    the source LIMIT, the pinned D14 exception) are covered below.
    """
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_looker = tmp_path / "looker_studio"
    shutil.copytree(LOOKER, tmp_looker)
    manifest_path = tmp_looker / "spec" / "chart_manifest.yaml"
    manifest_data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    target = next(
        c
        for c in manifest_data["charts"]
        if c["id"] == "usage-top-5-agents-by-llm-calls"
    )
    assert target["limit"] == 500
    # Mutate manifest limit to disagree with oracle LIMIT (500).
    target["limit"] = 5
    manifest_path.write_text(
        yaml.safe_dump(manifest_data, sort_keys=False), encoding="utf-8"
    )
    errors = val_mod.validate_parity(
        power_bi_root=POWER_BI, looker_root=tmp_looker
    )
    assert any(
        "Top-N limit mismatch for 'usage-top-5-agents-by-llm-calls':"
        " source manifest limit=5 and oracle LIMIT=500" in e
        for e in errors
    ), errors

  # -- Row caps, bar counts and comparison types (README D13 and D14) -------

  @staticmethod
  def _set_entry_field(path, list_key, entry_id, field, value):
    """Sets (or, for None, deletes) one field of one entry of a YAML list."""
    key = "name" if list_key == "measures" else "id"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    entry = next(e for e in data[list_key] if e[key] == entry_id)
    assert field in entry, (entry_id, field)
    if value is None:
      del entry[field]
    else:
      entry[field] = value
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

  @staticmethod
  def _set_final_limit(sql_path, old, new):
    sql = sql_path.read_text(encoding="utf-8")
    assert sql.rstrip().endswith(f"LIMIT {old}"), sql[-60:]
    head, _, tail = sql.rpartition(f"LIMIT {old}")
    sql_path.write_text(f"{head}LIMIT {new}{tail}", encoding="utf-8")

  def test_unmodified_copy_passes_parity_and_tmdl_checks(self, tmp_path):
    """Control for the mutations below: the untouched copy is clean."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    assert val_mod.validate_parity(power_bi_root=pbi, looker_root=looker) == []
    assert val_mod.validate_tmdl(power_bi_root=pbi, looker_root=looker) == []

  @pytest.mark.parametrize(
      "chart_id,top_n,message",
      [
          # The pinned D14 chart draws five bars over its 500-row source ...
          (
              "usage-top-5-agents-by-llm-calls",
              501,
              "report_visuals top_n=501 exceeds the available source rows"
              " (oracle LIMIT=500)",
          ),
          (
              "usage-top-5-agents-by-llm-calls",
              500,
              "report_visuals top_n=500 and oracle LIMIT=500 must stay"
              " top_n=5 over a source LIMIT=500 (README known difference D14)",
          ),
          (
              "usage-top-5-agents-by-llm-calls",
              4,
              "report_visuals top_n=4 and oracle LIMIT=500 must stay top_n=5"
              " over a source LIMIT=500 (README known difference D14)",
          ),
          # ... and every other Top-N visual draws exactly its source LIMIT.
          (
              "usage-top-5-users-by-session",
              3,
              "report_visuals top_n=3 must equal the source LIMIT=5",
          ),
          (
              "usage-top-5-users-by-session",
              6,
              "report_visuals top_n=6 exceeds the available source rows"
              " (oracle LIMIT=5)",
          ),
          (
              "usage-tool-invocations",
              5,
              "report_visuals top_n=5 must equal the source LIMIT=10",
          ),
      ],
  )
  def test_visual_top_n_drift_detected(
      self, tmp_path, chart_id, top_n, message
  ):
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    self._set_entry_field(
        pbi / "spec" / "report_visuals.yaml",
        "parity_visuals",
        chart_id,
        "top_n",
        top_n,
    )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    expected = f"Top-N limit mismatch for '{chart_id}': {message}"
    assert any(expected in e for e in errors), errors

  def test_source_cut_to_the_bar_count_detected(self, tmp_path):
    """Rewriting the 500-row source to five rows fails even when consistent."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    cid = "usage-top-5-agents-by-llm-calls"
    self._set_entry_field(
        looker / "spec" / "chart_manifest.yaml", "charts", cid, "limit", 5
    )
    self._set_final_limit(looker / "oracle" / "queries" / f"{cid}.sql", 500, 5)
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert any(
        f"Top-N limit mismatch for '{cid}': report_visuals top_n=5 and oracle"
        " LIMIT=5 must stay top_n=5 over a source LIMIT=500 (README known"
        " difference D14)" in e
        for e in errors
    ), errors

  @pytest.mark.parametrize(
      "chart_id,side,message",
      [
          (
              "usage-tool-calls-over-time",
              "manifest",
              "manifest limit=4000, oracle LIMIT=5000",
          ),
          (
              "usage-tool-calls-over-time",
              "oracle",
              "manifest limit=5000, oracle LIMIT=4000",
          ),
          (
              "usage-llm-call-trends",
              "manifest",
              "manifest limit=4000, oracle LIMIT=5000",
          ),
      ],
  )
  def test_source_limit_drift_detected_for_a_chart_without_top_n(
      self, tmp_path, chart_id, side, message
  ):
    """Either half of a non-Top-N source row cap cannot drift on its own."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    if side == "manifest":
      self._set_entry_field(
          looker / "spec" / "chart_manifest.yaml",
          "charts",
          chart_id,
          "limit",
          4000,
      )
    else:
      self._set_final_limit(
          looker / "oracle" / "queries" / f"{chart_id}.sql", 5000, 4000
      )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    expected = f"Source limit mismatch for '{chart_id}': {message}"
    assert any(expected in e for e in errors), errors

  @pytest.mark.parametrize(
      "measure,value,message",
      [
          ("KPI Total Tokens", "float", "'float', expected 'int'"),
          ("Top 5 Agents by LLM Calls", "float", "'float', expected 'int'"),
          ("Avg LLM Latency (ms)", "int", "'int', expected 'float'"),
          ("KPI Total Users Change %", "int", "'int', expected 'float'"),
          ("Total Events", None, "None, expected 'int'"),
      ],
  )
  def test_comparison_type_drift_in_the_spec_detected(
      self, tmp_path, measure, value, message
  ):
    """The repository validator pins which measures compare as floats."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    self._set_entry_field(
        pbi / "spec" / "semantic_model.yaml",
        "measures",
        measure,
        "comparison_type",
        value,
    )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    expected = f"semantic_model.yaml: measure '{measure}' has comparison_type {message}"
    assert expected in errors, errors

  _KPI_TOKENS = (
      "\tmeasure 'KPI Total Tokens' = [Total Tokens]\n\t\tformatString: #,0\n"
  )
  _AVG_LLM = (
      "\tmeasure 'Avg LLM Latency (ms)' = AVERAGE('events_v1'[llm_total_ms])\n"
      "\t\tformatString: #,0.0\n"
  )

  @pytest.mark.parametrize(
      "old,new,measure,message",
      [
          (
              _KPI_TOKENS,
              _KPI_TOKENS.replace("#,0\n", "#,0.0\n"),
              "KPI Total Tokens",
              "is an exact count or sum and must use formatString '#,0',"
              " found '#,0.0'",
          ),
          (
              _KPI_TOKENS,
              _KPI_TOKENS.replace("#,0\n", "+0.0%;-0.0%;0.0%\n"),
              "KPI Total Tokens",
              "is an exact count or sum and must use formatString '#,0',"
              " found '+0.0%;-0.0%;0.0%'",
          ),
          (
              _AVG_LLM,
              _AVG_LLM.replace("#,0.0\n", "#,0\n"),
              "Avg LLM Latency (ms)",
              "is compared as a float and must use one of ['#,0.0', '#,0.00',"
              " '+0.0%;-0.0%;0.0%'], found '#,0'",
          ),
          (
              _KPI_TOKENS,
              _KPI_TOKENS + "\t\tformatString: #,0.0\n",
              "KPI Total Tokens",
              "must declare exactly one formatString, found ['#,0', '#,0.0']",
          ),
          (
              _KPI_TOKENS,
              _KPI_TOKENS.replace("\t\tformatString: #,0\n", ""),
              "KPI Total Tokens",
              "must declare exactly one formatString, found []",
          ),
      ],
  )
  def test_measure_format_string_drift_detected(
      self, tmp_path, old, new, measure, message
  ):
    """A display-format edit in the TMDL cannot loosen an exact count."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    events_path = (
        pbi
        / "BQAA_Agent_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "events_v1.tmdl"
    )
    text = events_path.read_text(encoding="utf-8")
    assert text.count(old) == 1
    text = text.replace(old, new)
    events_path.write_text(text, encoding="utf-8")
    line = next(
        i
        for i, raw in enumerate(text.splitlines(), 1)
        if raw.startswith(f"\tmeasure '{measure}' = ")
    )
    errors = val_mod.validate_tmdl(power_bi_root=pbi, looker_root=looker)
    assert (
        f"events_v1.tmdl:{line}: measure '{measure}' {message}" in errors
    ), errors

  def test_kpi_prior_missing_coalesce_detected(self, tmp_path):
    """Dropping COALESCE from a count-based KPI * Prior measure fails validate_parity."""
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    val_mod = _load_tool_module("validate_pbip")
    events_path = (
        pbi
        / "BQAA_Agent_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "events_v1.tmdl"
    )
    self._edit_once(
        events_path,
        "CALCULATE(COALESCE([Total Traces], 0), REMOVEFILTERS('Date')",
        "CALCULATE([Total Traces], REMOVEFILTERS('Date')",
    )
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert any(
        "'KPI Total Traces Prior' must use CALCULATE(COALESCE(..., 0), ...)"
        in e
        for e in errors
    ), errors

  @pytest.mark.parametrize(
      "missing", ["semantic_model.yaml", "report_visuals.yaml"]
  )
  def test_missing_spec_is_not_silently_skipped(self, tmp_path, missing):
    """Deleting an input spec fails the sync check instead of skipping its half."""
    import shutil

    gen_mod = _load_tool_module("generate_pbip")
    tmp_pbi = tmp_path / "power_bi"
    shutil.copytree(POWER_BI / "spec", tmp_pbi / "spec")
    (tmp_pbi / "spec" / missing).unlink()

    assert gen_mod.check_generated_files(power_bi_root=tmp_pbi) == [
        f"MISSING: spec/{missing}"
    ]
    with pytest.raises(FileNotFoundError, match="Missing required spec"):
      gen_mod.generate_all(power_bi_root=tmp_pbi)
    with pytest.raises(FileNotFoundError, match="Missing required spec"):
      gen_mod.write_generated_files(power_bi_root=tmp_pbi)
    # Nothing was written or deleted.
    assert sorted(p.name for p in tmp_pbi.iterdir()) == ["spec"]


# ---------------------------------------------------------------------------
# Source contract: the Looker Studio snapshot is the baseline the port is
# compared with, so a Power BI change must not rewrite it to agree with the
# port (README known difference D14).
# ---------------------------------------------------------------------------

_LLM_AGENTS_ID = "usage-top-5-agents-by-llm-calls"
_MANIFEST_REL = "dashboards/looker_studio/spec/chart_manifest.yaml"
_LLM_AGENTS_ORACLE_REL = (
    f"dashboards/looker_studio/oracle/queries/{_LLM_AGENTS_ID}.sql"
)


def _manifest_chart(text, chart_id):
  return next(c for c in yaml.safe_load(text)["charts"] if c["id"] == chart_id)


def _final_sql_limit(text):
  limits = re.findall(r"(?m)^LIMIT (\d+)\s*$", text)
  assert limits, "the oracle query has no final LIMIT"
  return int(limits[-1])


def _git(*args):
  return subprocess.run(
      ["git", "-C", str(ROOT), *args],
      capture_output=True,
      text=True,
      check=False,
  )


def _main_merge_base():
  """Returns the merge base of HEAD and the main branch, or skips the test."""
  try:
    shallow = _git("rev-parse", "--is-shallow-repository")
  except FileNotFoundError:
    pytest.skip("git is not installed")
  if shallow.returncode != 0:
    pytest.skip("not a git checkout")
  if shallow.stdout.strip() != "false":
    pytest.skip("shallow clone: the main branch history is not available")
  for ref in ("upstream/main", "origin/main", "main"):
    base = _git("merge-base", "HEAD", ref)
    if base.returncode == 0 and base.stdout.strip():
      return base.stdout.strip()
  pytest.skip("no main branch to compare with")


class TestSourceContract:
  """The port is compared with the Looker Studio source; it never edits it."""

  def test_llm_agents_draws_five_bars_over_its_500_row_source(self):
    manifest = _manifest_chart(
        (ROOT / _MANIFEST_REL).read_text(encoding="utf-8"), _LLM_AGENTS_ID
    )
    oracle = (ROOT / _LLM_AGENTS_ORACLE_REL).read_text(encoding="utf-8")
    visuals = yaml.safe_load(
        (POWER_BI / "spec" / "report_visuals.yaml").read_text(encoding="utf-8")
    )["parity_visuals"]
    visual = next(v for v in visuals if v["id"] == _LLM_AGENTS_ID)
    # The source tile keeps its 500-row cap.  Its column_limit caps pivot
    # columns, and the tile has neither a pivot nor a displayed-row limit.
    assert (manifest["limit"], _final_sql_limit(oracle)) == (500, 500)
    assert manifest["pivots"] == []
    assert manifest["style"]["limit_displayed_rows"] is False
    # The port draws five bars over it, as one pinned, documented exception.
    assert visual["top_n"] == 5
    val_mod = _load_tool_module("validate_pbip")
    assert val_mod.TOP_N_BELOW_SOURCE_LIMIT == {_LLM_AGENTS_ID: (5, 500)}
    readme = " ".join(
        (POWER_BI / "README.md").read_text(encoding="utf-8").split()
    )
    assert (
        "| D14 | Top 5 Agents by LLM Calls | Bar tile titled Top 5 over up to"
        " 500 agents (`limit: 500`) |" in readme
    )

  def test_d14_states_the_tie_break_rather_than_kept_ties(self):
    """TOPN(5) breaks a fifth-place tie on the agent; it never keeps both."""
    measures = yaml.safe_load(
        (POWER_BI / "spec" / "semantic_model.yaml").read_text(encoding="utf-8")
    )["measures"]
    measure = next(m for m in measures if m.get("chart_id") == _LLM_AGENTS_ID)
    assert measure["top_n"] == 5
    assert measure["dax"].startswith("VAR _top = TOPN(5, ")
    assert "[LLM Calls], DESC, 'events_v1'[agent], ASC)" in measure["dax"]
    readme = " ".join(
        (POWER_BI / "README.md").read_text(encoding="utf-8").split()
    )
    assert "ties at fifth place kept" not in readme
    assert (
        "Top five agents (`TOPN(5)`, with agent ascending as the secondary"
        " tie-break); source and oracle keep `LIMIT 500`" in readme
    )
    # The live check tolerates a different member only at a tied cutoff.
    assert (
        "accepts a different member at the tied cutoff when the value"
        " sequence is identical" in readme
    )

  def test_llm_agents_source_matches_the_main_branch(self):
    """The source row cap is main's, not a rewrite that agrees with the port."""
    base = _main_merge_base()

    def at_base(rel):
      shown = _git("show", f"{base}:{rel}")
      if shown.returncode != 0:
        pytest.skip(f"{rel} does not exist at the merge base {base}")
      return shown.stdout

    base_manifest = _manifest_chart(at_base(_MANIFEST_REL), _LLM_AGENTS_ID)
    base_oracle = at_base(_LLM_AGENTS_ORACLE_REL)
    manifest = _manifest_chart(
        (ROOT / _MANIFEST_REL).read_text(encoding="utf-8"), _LLM_AGENTS_ID
    )
    oracle = (ROOT / _LLM_AGENTS_ORACLE_REL).read_text(encoding="utf-8")
    assert (manifest["limit"], _final_sql_limit(oracle)) == (
        base_manifest["limit"],
        _final_sql_limit(base_oracle),
    )
    assert manifest == base_manifest
    assert oracle == base_oracle


# ---------------------------------------------------------------------------
# Reviewed oracle lock (spec/oracle_lock.json): the committed record of the
# oracle SQL the DAX measures were last reconciled with.  Regenerating the
# model must never move it; only --accept-oracle-changes does.
# ---------------------------------------------------------------------------

_LOCK_REL = "spec/oracle_lock.json"
_TRACES_QUERY = "oracle/queries/usage-total-traces.sql"


def _copy_dashboards(tmp_path):
  """Copies both dashboard trees into a throwaway repo layout.

  The tools find their inputs relative to their own location, so the CLI can
  be run from the copy without touching the checkout.
  """
  import shutil

  ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
  dashboards = tmp_path / "dashboards"
  shutil.copytree(POWER_BI, dashboards / "power_bi", ignore=ignore)
  shutil.copytree(LOOKER, dashboards / "looker_studio", ignore=ignore)
  return dashboards / "power_bi", dashboards / "looker_studio"


def _edit_traces_query(looker_root):
  """Changes the traces oracle date window, as a reviewer would object to."""
  query_path = looker_root / _TRACES_QUERY
  sql = query_path.read_text(encoding="utf-8")
  assert sql.count("INTERVAL 1 DAY") == 2
  query_path.write_text(
      sql.replace("INTERVAL 1 DAY", "INTERVAL 2 DAY"),
      encoding="utf-8",
  )


def _tree_digest(root):
  digest = hashlib.sha256()
  for path in sorted(root.rglob("*")):
    if path.is_file() and "__pycache__" not in path.parts:
      digest.update(path.relative_to(root).as_posix().encode("utf-8"))
      digest.update(b"\0")
      digest.update(path.read_bytes())
      digest.update(b"\0")
  return digest.hexdigest()


def _run_generator(power_bi_root, *args):
  return subprocess.run(
      [
          sys.executable,
          str(power_bi_root / "tools" / "generate_pbip.py"),
          *args,
      ],
      cwd=str(power_bi_root.parent.parent),
      capture_output=True,
      text=True,
      env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
      check=False,
  )


class TestOracleLock:
  """An edited oracle query fails every gate until a person accepts it."""

  def test_clean_tree_matches_the_lock(self):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    val_mod = _load_tool_module("validate_pbip")
    assert gen_mod.oracle_lock_problems(POWER_BI, LOOKER) == []
    assert val_mod.validate_parity(power_bi_root=POWER_BI) == []

  def test_edited_oracle_query_is_reported_by_the_check_and_the_validator(
      self, tmp_path
  ):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    val_mod = _load_tool_module("validate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    # Control: the copy is clean until the query is edited.
    assert gen_mod.check_generated_files(pbi, looker) == []
    assert val_mod.validate_parity(power_bi_root=pbi, looker_root=looker) == []

    _edit_traces_query(looker)
    expected = f"ORACLE LOCK: {_TRACES_QUERY} changed since it was reviewed"
    diffs = gen_mod.check_generated_files(pbi, looker)
    assert diffs[0].startswith(expected), diffs
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert any(e.startswith(expected) for e in errors), errors

  def test_regenerating_the_model_does_not_clear_the_lock(self, tmp_path):
    """Regenerating every file from the edited SQL must still be reported.

    The per-measure digest follows the SQL on every regeneration, so on its
    own it only proves the model was regenerated.  The lock is what records
    that a person looked at the new SQL.
    """
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    val_mod = _load_tool_module("validate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    _edit_traces_query(looker)

    regenerated = gen_mod.generate_all(pbi, looker, enforce_oracle_lock=False)
    for rel_path, text in regenerated.items():
      target = pbi / rel_path
      target.parent.mkdir(parents=True, exist_ok=True)
      with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

    diffs = gen_mod.check_generated_files(pbi, looker)
    assert diffs, "regenerated files must not be enough to pass the check"
    # Every generated file is now in sync; only the lock disagrees.
    assert all(d.startswith("ORACLE LOCK:") for d in diffs), diffs
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert any(e.startswith("ORACLE LOCK:") for e in errors), errors

  def test_generation_refuses_an_edited_query_and_writes_nothing(
      self, tmp_path
  ):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    _edit_traces_query(looker)
    before = _tree_digest(pbi)
    oracle_lock_error = gen_mod.pbip_common.OracleLockError

    with pytest.raises(oracle_lock_error, match="--accept-oracle-changes"):
      gen_mod.generate_all(pbi, looker)
    with pytest.raises(oracle_lock_error, match="ORACLE LOCK"):
      gen_mod.write_generated_files(pbi, looker)
    out_zip = tmp_path / "out" / "custom.zip"
    with pytest.raises(oracle_lock_error, match="ORACLE LOCK"):
      gen_mod.write_pbip_zip(
          out_zip, project="abcde-1", power_bi_root=pbi, looker_root=looker
      )
    assert _tree_digest(pbi) == before
    assert not out_zip.parent.exists()

  def test_accepting_the_change_rewrites_the_lock_and_the_annotations(
      self, tmp_path
  ):
    _skip_if_not_generated()
    common = _load_tool_module("pbip_common")
    gen_mod = _load_tool_module("generate_pbip")
    val_mod = _load_tool_module("validate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    locked_before = common.read_oracle_lock(POWER_BI / _LOCK_REL)
    events_path = (
        pbi
        / "BQAA_Agent_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "events_v1.tmdl"
    )
    events_before = events_path.read_text(encoding="utf-8")

    _edit_traces_query(looker)
    gen_mod.write_generated_files(pbi, looker, accept_oracle=True)

    assert gen_mod.check_generated_files(pbi, looker) == []
    assert val_mod.validate_parity(power_bi_root=pbi, looker_root=looker) == []
    locked_after = common.read_oracle_lock(pbi / _LOCK_REL)
    assert sorted(locked_after) == sorted(locked_before)
    assert {q for q in locked_after if locked_after[q] != locked_before[q]} == {
        _TRACES_QUERY
    }
    # The derived per-measure annotations followed the accepted SQL.
    assert events_path.read_text(encoding="utf-8") != events_before

  def test_missing_lock_is_reported_and_recreated_only_on_request(
      self, tmp_path
  ):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    val_mod = _load_tool_module("validate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    committed = (pbi / _LOCK_REL).read_bytes()
    (pbi / _LOCK_REL).unlink()

    assert gen_mod.check_generated_files(pbi, looker) == [
        f"MISSING: {_LOCK_REL}"
    ]
    errors = val_mod.validate_parity(power_bi_root=pbi, looker_root=looker)
    assert f"MISSING: {_LOCK_REL}" in errors, errors
    with pytest.raises(ValueError, match=f"MISSING: {_LOCK_REL}"):
      gen_mod.write_generated_files(pbi, looker)
    assert not (pbi / _LOCK_REL).exists()

    gen_mod.write_generated_files(pbi, looker, accept_oracle=True)
    assert (pbi / _LOCK_REL).read_bytes() == committed
    assert gen_mod.check_generated_files(pbi, looker) == []

  @pytest.mark.parametrize(
      "text",
      [
          "{",
          "[]",
          '{"version": 2, "algorithm": "sha256", "oracle_queries": {}}',
          '{"version": 1, "algorithm": "sha256", "oracle_queries": {}}',
          '{"version": 1, "algorithm": "sha256",'
          ' "oracle_queries": {"oracle/queries/a.sql": "not-a-digest"}}',
      ],
  )
  def test_unusable_lock_is_reported(self, tmp_path, text):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    (pbi / _LOCK_REL).write_text(text, encoding="utf-8")
    diffs = gen_mod.check_generated_files(pbi, looker)
    assert len(diffs) == 1, diffs
    assert diffs[0].startswith(f"ORACLE LOCK: {_LOCK_REL} is unusable: ")

  def test_lock_entries_must_match_the_cited_queries_exactly(self, tmp_path):
    _skip_if_not_generated()
    gen_mod = _load_tool_module("generate_pbip")
    pbi, looker = _copy_dashboards(tmp_path)
    lock = json.loads((pbi / _LOCK_REL).read_text(encoding="utf-8"))
    del lock["oracle_queries"][_TRACES_QUERY]
    lock["oracle_queries"]["oracle/queries/retired.sql"] = "0" * 64
    (pbi / _LOCK_REL).write_text(json.dumps(lock), encoding="utf-8")

    diffs = gen_mod.check_generated_files(pbi, looker)
    assert diffs == [
        f"ORACLE LOCK: {_TRACES_QUERY} is not recorded in {_LOCK_REL}",
        f"ORACLE LOCK: {_LOCK_REL} records oracle/queries/retired.sql,"
        " which no chart or measure cites",
    ]

  def test_cli_check_write_and_accept_flow(self, tmp_path):
    _skip_if_not_generated()
    pbi, looker = _copy_dashboards(tmp_path)
    clean = _run_generator(pbi, "--check")
    assert clean.returncode == 0, clean.stderr
    _edit_traces_query(looker)

    check = _run_generator(pbi, "--check")
    assert check.returncode == 1
    assert "PBIP drift detected" in check.stderr
    assert (
        f"ORACLE LOCK: {_TRACES_QUERY} changed since it was reviewed"
        in check.stderr
    )
    assert "generate_pbip.py --write --accept-oracle-changes" in check.stderr

    before = _tree_digest(pbi)
    write = _run_generator(pbi, "--write")
    assert write.returncode == 1
    assert "ORACLE LOCK" in write.stderr
    assert "--accept-oracle-changes" in write.stderr
    assert _tree_digest(pbi) == before

    accept = _run_generator(pbi, "--write", "--accept-oracle-changes")
    assert accept.returncode == 0, accept.stderr
    assert f"Re-recorded {_LOCK_REL} (1 change(s))." in accept.stdout
    assert _TRACES_QUERY in accept.stdout
    after = _run_generator(pbi, "--check")
    assert after.returncode == 0, after.stderr

  @pytest.mark.parametrize(
      "mode", [["--check"], ["--print-sql", "--window-end", "2026-07-16"]]
  )
  def test_accept_flag_is_only_valid_with_write(self, mode):
    proc = subprocess.run(
        [
            sys.executable,
            str(POWER_BI / "tools" / "generate_pbip.py"),
            *mode,
            "--accept-oracle-changes",
        ],
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert "--accept-oracle-changes is only valid with --write" in proc.stderr

  def test_readme_describes_the_reviewed_lock(self):
    readme = (POWER_BI / "README.md").read_text(encoding="utf-8")
    paragraphs = [
        " ".join(paragraph.split()) for paragraph in readme.split("\n\n")
    ]
    (lock_doc,) = [p for p in paragraphs if "spec/oracle_lock.json" in p]
    for gate in (
        "--check",
        "--write",
        "--output-zip",
        "validate_pbip.py",
        "--accept-oracle-changes",
    ):
      assert gate in lock_doc, gate
    assert "Regeneration alone never moves the lock" in lock_doc


# ---------------------------------------------------------------------------
# Schema lock integrity tests
# ---------------------------------------------------------------------------


class TestSchemaLock:
  """Verify the schema lock file is well-formed."""

  def test_lock_file_exists(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    assert lock_path.exists(), "pbir_schemas.lock.json not found"

  def test_lock_has_13_files(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    lock = json.loads(lock_path.read_text())
    assert len(lock["files"]) == 13

  def test_lock_total_bytes(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    lock = json.loads(lock_path.read_text())
    total = sum(f["bytes"] for f in lock["files"])
    assert total == 208520

  def test_lock_commit(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    lock = json.loads(lock_path.read_text())
    assert lock["commit"] == ("eecc60d35b9ab18b884d35c50abe7d09d2753cdf")

  def test_each_file_has_sha256_and_bytes(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    lock = json.loads(lock_path.read_text())
    for f in lock["files"]:
      assert "sha256" in f, f"Missing sha256 for {f['path']}"
      assert "bytes" in f, f"Missing bytes for {f['path']}"
      assert len(f["sha256"]) == 64, f"Invalid sha256 length for {f['path']}"

  def test_lock_base_url_contains_commit(self):
    lock_path = POWER_BI / "spec" / "pbir_schemas.lock.json"
    lock = json.loads(lock_path.read_text())
    assert lock["commit"] in lock["base_url"]


# ---------------------------------------------------------------------------
# Schema validation tests (only when BQAA_POWER_BI_SCHEMAS_DIR is set)
# ---------------------------------------------------------------------------

SCHEMAS_DIR = os.environ.get("BQAA_POWER_BI_SCHEMAS_DIR")


class TestSchemaValidation:
  """JSON schema validation against pinned schemas."""

  def test_schema_tests_cannot_silently_skip_in_ci(self):
    """Guard: the CI workflow must fetch schemas and run these tests.

    Mirrors test_browser_gate_cannot_silently_skip_in_ci: parses the
    workflow YAML and asserts it fetches schemas, exports the env var,
    and runs the Power BI test files.
    """
    workflow_path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    assert workflow_path.exists(), "power-bi-sync-check.yml not found"
    text = workflow_path.read_text()
    # Must fetch schemas.
    assert "--fetch-schemas" in text, "Workflow must fetch schemas"
    # Must validate against schemas.
    assert "--schemas-dir" in text, "Workflow must validate against schemas"
    # Must export BQAA_POWER_BI_SCHEMAS_DIR.
    assert (
        "BQAA_POWER_BI_SCHEMAS_DIR" in text
    ), "Workflow must set BQAA_POWER_BI_SCHEMAS_DIR"
    # Must run the test files.
    assert "test_power_bi" in text, "Workflow must run Power BI tests"

  @pytest.mark.skipif(
      SCHEMAS_DIR is None,
      reason="BQAA_POWER_BI_SCHEMAS_DIR not set",
  )
  def test_all_json_files_valid_against_schemas(self):
    _skip_if_not_generated()
    val_path = POWER_BI / "tools" / "validate_pbip.py"
    if not val_path.exists():
      pytest.skip("validate_pbip.py not found")
    result = subprocess.run(
        [sys.executable, str(val_path), "--schemas-dir", SCHEMAS_DIR],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Schema validation failed:\n{result.stderr}"

  @pytest.mark.skipif(
      SCHEMAS_DIR is None,
      reason="BQAA_POWER_BI_SCHEMAS_DIR not set",
  )
  def test_validator_detects_wrong_schema_url(self, tmp_path):
    """A JSON file with an unknown $schema must be rejected by validate_json_schemas."""
    _skip_if_not_generated()
    import shutil

    val_mod = _load_tool_module("validate_pbip")
    tmp_report = tmp_path / "BQAA_Agent_Analytics.Report"
    shutil.copytree(POWER_BI / "BQAA_Agent_Analytics.Report", tmp_report)
    report_json = tmp_report / "definition" / "report.json"
    obj = json.loads(report_json.read_text())
    obj["$schema"] = "https://bogus.example.com/schema"
    report_json.write_text(json.dumps(obj, indent=2) + "\n")
    errors = val_mod.validate_json_schemas(tmp_path, SCHEMAS_DIR)
    assert any("not in pinned lock" in e for e in errors), errors


# ---------------------------------------------------------------------------
# Documentation tests
# ---------------------------------------------------------------------------


class TestDocumentation:
  """Verify README and USER_MANUAL cover required topics."""

  def test_readme_exists(self):
    assert (
        POWER_BI / "README.md"
    ).exists(), "dashboards/power_bi/README.md not found"

  def test_user_manual_exists(self):
    assert (
        POWER_BI / "USER_MANUAL.md"
    ).exists(), "dashboards/power_bi/USER_MANUAL.md not found"

  def test_readme_documents_sql_substitution_contract(self):
    """README must document the SQL substitution contract."""
    text = (POWER_BI / "README.md").read_text().lower()
    required_topics = [
        "sql substitution",
        "placeholder",
        "escaping",
        '""',
        "trust model",
    ]
    for topic in required_topics:
      assert (
          topic.lower() in text
      ), f"README missing SQL substitution topic: '{topic}'"

  def test_readme_documents_parameter_validation(self):
    """README must document parameter validation and trust model."""
    text = (POWER_BI / "README.md").read_text().lower()
    assert "parameter" in text
    assert "validation" in text or "validate" in text
    assert "trust" in text

  def test_readme_documents_divergences(self):
    """README must document intentional divergences D1-D12."""
    text = (POWER_BI / "README.md").read_text()
    # Check for divergence references.
    for d in ["D1", "D2", "D3", "D4"]:
      assert d in text, f"README missing divergence {d}"

  def test_readme_documents_schema_credit(self):
    """README must credit the MIT-licensed Microsoft schemas."""
    text = (POWER_BI / "README.md").read_text()
    assert "microsoft" in text.lower()
    assert "MIT" in text or "mit" in text

  def test_readme_documents_date_window(self):
    """README must document the date window design."""
    text = (POWER_BI / "README.md").read_text().lower()
    assert "window" in text
    assert "partition" in text or "anchor" in text

  def test_readme_documents_deploy(self):
    """README must document deployment options."""
    text = (POWER_BI / "README.md").read_text().lower()
    assert "deploy" in text
    assert "fabric" in text or "rest" in text

  def test_readme_no_vendor_names(self):
    """README must not contain agent/model/vendor names."""
    text = (POWER_BI / "README.md").read_text()
    for name in _FORBIDDEN_VENDOR_NAMES():
      assert (
          name.lower() not in text.lower()
      ), f"README contains forbidden name: '{name}'"

  def test_user_manual_no_vendor_names(self):
    """USER_MANUAL must not contain agent/model/vendor names."""
    text = (POWER_BI / "USER_MANUAL.md").read_text()
    for name in _FORBIDDEN_VENDOR_NAMES():
      assert (
          name.lower() not in text.lower()
      ), f"USER_MANUAL contains forbidden name: '{name}'"

  def test_docs_state_the_real_measure_count(self):
    """README and the web configurator quote the generated measure count."""
    pbip_model = _load_tool_module("pbip_model")
    count = len(pbip_model.MEASURE_NAMES)
    assert count == 50
    readme = (POWER_BI / "README.md").read_text()
    index_html = (POWER_BI / "docs" / "index.html").read_text()
    assert f"{count} DAX measures" in readme
    assert f"{count} prebuilt metrics" in index_html
    for jargon in ("DAX measures", "parity charts", "test-project-0728-467323"):
      assert jargon not in index_html
    for stale in ("49 DAX measures", "49 measures", "49 prebuilt metrics"):
      assert stale not in readme
      assert stale not in index_html

  def test_readme_states_the_real_synced_slicer_count(self):
    """README quotes the synced slicer count of the committed report.

    The hidden drill-through page repeats the five synced slicers of the 8
    report pages, so the report has 45 of them.
    """
    pages = POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
    count = 0
    for path in sorted(pages.glob("*/visuals/*/visual.json")):
      visual = json.loads(path.read_text(encoding="utf-8"))["visual"]
      if visual.get("visualType") == "slicer" and visual.get(
          "syncGroup", {}
      ).get("groupName"):
        count += 1
    assert count == 45  # 5 synced slicers on each of the 9 pages
    readme = " ".join(
        (POWER_BI / "README.md").read_text(encoding="utf-8").split()
    )
    assert re.findall(r"(\d+) synced slicers", readme) == [str(count)]

  def test_docs_describe_kpi_change_callout_and_live_gate(self):
    """The docs describe what the six KPI cards and the live validator do."""
    readme = (POWER_BI / "README.md").read_text()
    manual = (POWER_BI / "USER_MANUAL.md").read_text()
    assert "vs previous period" in readme
    assert "vs previous period" in manual
    assert "--allow-empty" in readme
    assert "fails closed" in readme

  def test_dashboards_readme_has_power_bi_row(self):
    """dashboards/README.md must have a Power BI row."""
    text = (ROOT / "dashboards" / "README.md").read_text()
    assert "Power BI" in text, "dashboards/README.md missing Power BI row"
    assert (
        "power_bi/README.md" in text
    ), "dashboards/README.md must link to power_bi/README.md"

  def test_pages_links_point_to_live_hosted_page_and_local_http(self):
    """Hosted configurator links are live on main and keep local HTTP steps."""
    workflow = (
        ROOT / ".github" / "workflows" / "looker-studio-pages.yml"
    ).read_text(encoding="utf-8")
    assert "branches: [main]" in workflow
    assert "if: github.ref == 'refs/heads/main'" in workflow
    url = (
        "https://googlecloudplatform.github.io/BigQuery-Agent-Analytics-SDK"
        "/power-bi/"
    )
    for path in (
        POWER_BI / "README.md",
        POWER_BI / "USER_MANUAL.md",
        ROOT / "dashboards" / "README.md",
    ):
      text = " ".join(path.read_text(encoding="utf-8").split())
      assert text.count(url) == 1, path
      assert "after merge to `main`" not in text, path
      assert "feat/power-bi-dashboard" not in text, path
      # The local HTTP fallback follows the hosted link itself.
      after = text.split(url, 1)[1][:400]
      assert "over HTTP" in after or "over local HTTP" in after, path

  def test_root_readme_links_power_bi_dashboard_and_manual(self):
    """Root README lists Power BI alongside Looker Studio and Streamlit."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    url = (
        "https://googlecloudplatform.github.io/BigQuery-Agent-Analytics-SDK"
        "/power-bi/"
    )
    assert "dashboards/power_bi/README.md" in text
    assert "dashboards/power_bi/USER_MANUAL.md" in text
    assert url in text
    norm_text = " ".join(text.split())
    assert "This is not an officially supported Google product." in norm_text

  @staticmethod
  def _extract_markdown_section_span(
      text: str, heading: str
  ) -> tuple[int, int]:
    """Return (start, end) character offsets of *heading*'s body in *text*.

    Stops at the earliest horizontal rule or heading of the same or higher
    level outside fenced code blocks, without being tripped by Markdown table
    dividers (``| --- |``), four-space/tab-indented code, or fenced examples.
    """
    atx_heading_re = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
    closing_hashes_re = re.compile(r"(?:^|(?<=[ \t]))#+[ \t]*$")

    def _parse_atx(raw_line: str) -> tuple[int, str] | None:
      m = atx_heading_re.match(raw_line)
      if not m:
        return None
      title = closing_hashes_re.sub("", (m.group(2) or "").strip()).strip()
      return len(m.group(1)), title

    parsed_target = _parse_atx(heading.rstrip("\r\n"))
    assert parsed_target is not None, f"Expected Markdown heading: {heading!r}"
    level, target_title = parsed_target

    fence_re = re.compile(r"^ {0,3}(`{3,}|~{3,})")
    hr_re = re.compile(
        r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$"
    )

    in_fence_char = ""
    in_fence_len = 0
    body_start: int | None = None
    offset = 0

    for raw_line in text.splitlines(keepends=True):
      line = raw_line.rstrip("\r\n")
      line_start = offset
      offset += len(raw_line)

      fm = fence_re.match(line)
      if fm:
        marker = fm.group(1)
        rest = line[fm.end() :]
        if not in_fence_char:
          if marker[0] != "`" or "`" not in rest:
            in_fence_char = marker[0]
            in_fence_len = len(marker)
            continue
        elif (
            marker[0] == in_fence_char
            and len(marker) >= in_fence_len
            and not rest.strip()
        ):
          in_fence_char = ""
          in_fence_len = 0
          continue

      if in_fence_char:
        continue

      if body_start is None:
        parsed = _parse_atx(line)
        if parsed == (level, target_title):
          body_start = offset
        continue

      parsed = _parse_atx(line)
      if parsed is not None and parsed[0] <= level:
        return body_start, line_start
      if hr_re.match(line):
        return body_start, line_start

    assert body_start is not None, f"Heading {heading!r} not found"
    return body_start, len(text)

  @classmethod
  def _extract_markdown_section(cls, text: str, heading: str) -> str:
    """Return the body under *heading* up to the next section boundary."""
    start, end = cls._extract_markdown_section_span(text, heading)
    return text[start:end].rstrip("\r\n")

  _SEED_CMD_RE = re.compile(
      r"(?:^|[;&|]\s*)bqaa[ \t]+seed-events(?=[ \t;&|]|$)"
  )

  @staticmethod
  def _clean_shell_lines(lines: list[str]) -> str:
    """Strip shell comments and join escaped physical newlines."""
    in_single = False
    in_double = False
    word_start = True
    cleaned: list[str] = []
    for line in lines:
      line_start = len(cleaned)
      i = 0
      comment = False
      while i < len(line):
        ch = line[i]
        if in_single:
          cleaned.append(ch)
          if ch == "'":
            in_single = False
          i += 1
          continue
        if ch == "\\" and i + 1 < len(line):
          cleaned.extend(line[i : i + 2])
          word_start = False
          i += 2
          continue
        if in_double:
          cleaned.append(ch)
          if ch == '"':
            in_double = False
          i += 1
          continue
        if ch == "#" and word_start:
          comment = True
          break
        cleaned.append(ch)
        if ch == "'":
          in_single = True
          word_start = False
        elif ch == '"':
          in_double = True
          word_start = False
        else:
          word_start = ch in " \t;&|()"
        i += 1

      slash_count = 0
      for ch in reversed(cleaned[line_start:]):
        if ch != "\\":
          break
        slash_count += 1
      continued = not comment and not in_single and slash_count % 2 == 1
      if continued:
        cleaned.pop()
      else:
        cleaned.append("\n")
        if not in_single and not in_double:
          word_start = True
    return "".join(cleaned)

  @staticmethod
  def _update_html_comment_state(
      line: str, in_comment: bool, code_ticks: int, soft_wrap_tail: str
  ) -> tuple[bool, int]:
    """Advance HTML comment and inline-code state across a non-fence line."""
    if not line.strip():
      code_ticks = 0
    i = 0
    n = len(line)
    while i < n:
      if in_comment:
        end = line.find("-->", i)
        if end == -1:
          return True, 0
        in_comment = False
        i = end + 3
        continue
      if line[i] == "`":
        j = i
        while j < n and line[j] == "`":
          j += 1
        run_len = j - i
        if code_ticks:
          if run_len == code_ticks:
            code_ticks = 0
        else:
          remaining = line[j:]
          if soft_wrap_tail:
            remaining += "\n" + soft_wrap_tail
          closing_run = "`" * run_len
          if re.search(rf"(?<!`){re.escape(closing_run)}(?!`)", remaining):
            code_ticks = run_len
        i = j
        continue
      if not code_ticks and line.startswith("<!--", i):
        in_comment = True
        i += 4
        continue
      i += 1
    return in_comment, code_ticks

  @classmethod
  def _has_fenced_shell_command(
      cls, text: str, cmd_re: re.Pattern[str]
  ) -> bool:
    """Return True if a fenced shell block has a command matching *cmd_re*.

    Ignores HTML ``<!-- ... -->`` comments outside fences/code spans, strips
    shell comments while carrying quote and word state across bash backslash
    continuations, and strips an optional leading ``$ `` prompt only inside
    ``console`` fences.
    """
    fence_re = re.compile(r"^ {0,3}(`{3,}|~{3,})")
    shell_langs = frozenset({"bash", "sh", "shell", "zsh", "console"})
    in_fence_char = ""
    in_fence_len = 0
    fence_lang = ""
    is_shell_fence = False
    in_html_comment = False
    inline_code_ticks = 0
    block_lines: list[str] = []

    def _check_block(lines: list[str], is_console: bool) -> bool:
      logical = cls._clean_shell_lines(lines)
      for cmd_line in logical.splitlines():
        stripped = cmd_line.strip()
        if is_console:
          stripped = re.sub(r"^\$[ \t]+", "", stripped)
        if not stripped:
          continue
        if cmd_re.search(stripped):
          return True
      return False

    raw_lines = text.splitlines()
    for line_index, raw_line in enumerate(raw_lines):
      if not in_fence_char:
        if in_html_comment:
          in_html_comment, inline_code_ticks = cls._update_html_comment_state(
              raw_line, True, inline_code_ticks, ""
          )
          continue
        indent = 0
        for ch in raw_line:
          if ch == " ":
            indent += 1
          elif ch == "\t":
            indent += 4 - (indent % 4)
          else:
            break
        if indent >= 4:
          continue
        fm = fence_re.match(raw_line)
        if fm:
          marker = fm.group(1)
          rest = raw_line[fm.end() :]
          if marker[0] != "`" or "`" not in rest:
            in_fence_char = marker[0]
            in_fence_len = len(marker)
            info = rest.strip().split(None, 1)
            fence_lang = info[0].lower() if info else ""
            is_shell_fence = fence_lang in shell_langs
            block_lines = []
            continue
        soft_wrap_lines = []
        for following_line in raw_lines[line_index + 1 :]:
          if not following_line.strip() or fence_re.match(following_line):
            break
          soft_wrap_lines.append(following_line)
        in_html_comment, inline_code_ticks = cls._update_html_comment_state(
            raw_line,
            False,
            inline_code_ticks,
            "\n".join(soft_wrap_lines),
        )
        continue
      fm = fence_re.match(raw_line)
      if fm:
        marker = fm.group(1)
        rest = raw_line[fm.end() :]
        if (
            marker[0] == in_fence_char
            and len(marker) >= in_fence_len
            and not rest.strip()
        ):
          if is_shell_fence and _check_block(
              block_lines, fence_lang == "console"
          ):
            return True
          in_fence_char = ""
          in_fence_len = 0
          fence_lang = ""
          is_shell_fence = False
          block_lines = []
          continue
      if is_shell_fence:
        block_lines.append(raw_line)
    return (
        bool(in_fence_char)
        and is_shell_fence
        and _check_block(block_lines, fence_lang == "console")
    )

  @classmethod
  def _check_public_template_guardrails(
      cls, readme: str, manual: str, html: str
  ) -> None:
    """Validate IAM/cost guardrails, metadata-query counts, .pbit, and hints."""
    guardrail_sections = (
        ("README.md", readme, "### BigQuery IAM and cost guardrails"),
        (
            "USER_MANUAL.md",
            manual,
            "### BigQuery permissions and cost guardrails",
        ),
    )
    for label, text, heading in guardrail_sections:
      norm_text = " ".join(text.split())
      assert cls._has_fenced_shell_command(text, cls._SEED_CMD_RE), label
      assert ".pbit" in text, label
      assert (
          "This is not an officially supported Google product." in norm_text
      ), label
      section = cls._extract_markdown_section(text, heading)
      norm_section_exact = " ".join(section.split())
      norm_section = norm_section_exact.lower()
      assert "roles/bigquery.dataViewer" in section, label
      assert "roles/bigquery.jobUser" in section, label
      assert "roles/bigquery.readSessionUser" in section, label
      assert "day-partition" in norm_section, label
      assert "metadata query" not in norm_section, label
      assert "two metadata queries" in norm_section, label
      assert "INFORMATION_SCHEMA.PARTITIONS" in section, label
      assert "MAX(timestamp)" in section, label
      assert "2 × BQAA_LookbackDays" in norm_section_exact, label
      assert "unpartitioned" in norm_section, label

    metadata_sections = (
        (
            "README.md",
            readme,
            "### Default behavior (`BQAA_WindowEndDate = auto`)",
            "two metadata queries",
        ),
        (
            "README.md",
            readme,
            "### Explicit window",
            "skip the metadata queries",
        ),
        (
            "USER_MANUAL.md",
            manual,
            "### Step 4 — Refresh",
            "two anchor metadata queries",
        ),
        (
            "USER_MANUAL.md",
            manual,
            "### Performance is slow",
            "skip the metadata queries",
        ),
    )
    for label, text, heading, expected_phrase in metadata_sections:
      sec = cls._extract_markdown_section(text, heading)
      norm = " ".join(sec.lower().split())
      assert "metadata query" not in norm, (label, heading)
      assert expected_phrase in norm, (label, heading, expected_phrase)

    perm_section = cls._extract_markdown_section(
        manual, "### Refresh fails with a BigQuery permission error"
    )
    assert "roles/bigquery.readSessionUser" in perm_section

    opt_c = cls._extract_markdown_section(
        manual,
        "### Option C — Single-File `.pbit` Template (Power BI Desktop)",
    )
    opt_c_norm = " ".join(opt_c.split())
    assert "BQAA_ProjectId" in opt_c
    assert "BQAA_DatasetId" in opt_c
    assert "BQAA_TableId" in opt_c
    assert "BQAA_BillingProjectId" in opt_c
    assert "no fallback to `BQAA_ProjectId`" in opt_c_norm
    assert "`BQAA_WindowEndDate` (`auto`)" in opt_c_norm
    assert "`BQAA_LookbackDays` (`90`)" in opt_c_norm
    assert "`BQAA_UseStorageApi` (`true`)" in opt_c_norm
    assert "optional" not in opt_c.lower()
    assert opt_c.index("**Load**") < opt_c.index("OAuth2")

    pbit_section = cls._extract_markdown_section(
        readme,
        "### Option 4 — Export a single-file `.pbit` template"
        " (Power BI Desktop)",
    )
    pbit_norm = " ".join(pbit_section.split())
    assert "Ctrl+click" in pbit_section
    assert "Filters" in pbit_section
    assert 'Date[Window] = "Current"' in pbit_norm
    assert "no active filter values" not in pbit_norm.lower()

    hint_matches = list(
        re.finditer(
            r'<span\b[^>]*\sid="billing-project-hint"[^>]*>(.*?)</span>',
            html,
            re.DOTALL,
        )
    )
    hint_err = (
        f"expected unique billing-project-hint span, found {len(hint_matches)}"
    )
    assert len(hint_matches) == 1, hint_err
    billing_hint = " ".join(hint_matches[0].group(1).lower().split())
    assert "defaults to the source project" in billing_hint
    assert "when packaging" in billing_hint
    assert "optional" not in billing_hint

    input_matches = list(
        re.finditer(
            r'<input\b[^>]*\sid="billing-project"[^>]*>', html, re.DOTALL
        )
    )
    input_err = (
        f"expected unique billing-project input, found {len(input_matches)}"
    )
    assert len(input_matches) == 1, input_err
    placeholder_match = re.search(
        r'\splaceholder="([^"]*)"', input_matches[0].group(0)
    )
    assert placeholder_match is not None, "billing-project placeholder missing"
    placeholder_norm = " ".join(placeholder_match.group(1).lower().split())
    assert "defaults to the source project" in placeholder_norm
    assert "when packaging" in placeholder_norm
    assert "optional" not in placeholder_norm

  def test_public_template_guardrails_and_pbit_docs(self):
    """Power BI docs cover sample data, IAM/cost, .pbit, and disclaimer."""
    readme = (POWER_BI / "README.md").read_text(encoding="utf-8")
    manual = (POWER_BI / "USER_MANUAL.md").read_text(encoding="utf-8")
    html = (POWER_BI / "docs" / "index.html").read_text(encoding="utf-8")
    self._check_public_template_guardrails(readme, manual, html)

  def test_public_template_guardrail_checks_reject_mutations(self):
    """Doc guardrails stop at sibling headings and check billing/metadata."""
    readme = (POWER_BI / "README.md").read_text(encoding="utf-8")
    manual = (POWER_BI / "USER_MANUAL.md").read_text(encoding="utf-8")
    html = (POWER_BI / "docs" / "index.html").read_text(encoding="utf-8")

    def _replace_in_section(
        text: str, heading: str, pattern: str, repl: str
    ) -> str:
      start, end = self._extract_markdown_section_span(text, heading)
      new_body, count = re.subn(
          pattern, repl, text[start:end], flags=re.IGNORECASE
      )
      assert count == 1, (heading, pattern, count)
      return text[:start] + new_body + text[end:]

    def _append_to_section(text: str, heading: str, addition: str) -> str:
      _, end = self._extract_markdown_section_span(text, heading)
      return text[:end] + addition + text[end:]

    def _replace_billing_input_attr(doc: str, pat: str, repl: str) -> str:
      matches = list(
          re.finditer(
              r'<input\b[^>]*\sid="billing-project"[^>]*>', doc, re.DOTALL
          )
      )
      assert len(matches) == 1, len(matches)
      tag_m = matches[0]
      new_tag, tag_count = re.subn(pat, repl, tag_m.group(0))
      assert tag_count == 1, (pat, tag_count)
      return doc[: tag_m.start()] + new_tag + doc[tag_m.end() :]

    # Fence-, indent-, and table-aware section extraction ignores table
    # dividers, fenced headings/rules, 4-space/tab-indented code, missing-space
    # hashes, and prefix-only heading matches, strips CommonMark closing hashes,
    # and stops at 0-3 space indented sibling/higher headings, empty ATX
    # headings, and horizontal rules.
    sample = (
        "### Guardrails extra\n"
        "wrong section\n"
        "  ### Guardrails ###  \n"
        "| Col | Val |\n"
        "| --- | --- |\n"
        "```markdown\n"
        "### Fenced heading\n"
        "---\n"
        "```\n"
        "    ### Four-space code heading\n"
        "\t### Tab-indented code heading\n"
        "###NoSpace\n"
        "    ---\n"
        "\t---\n"
        "kept line\n"
        "   ### Indented sibling\n"
        "excluded sibling\n"
    )
    extracted = self._extract_markdown_section(sample, "### Guardrails")
    assert "wrong section" not in extracted
    assert "kept line" in extracted
    assert "excluded sibling" not in extracted

    # Tab-indented fences and backtick info strings with backticks do not open
    # a fence (tested independently so neither can mask the other).
    for non_fence in ("\t```markdown", "```not-a-fence`inline"):
      nf_doc = f"### Guardrails\ninside\n{non_fence}\n### Sibling\noutside\n"
      nf_sec = self._extract_markdown_section(nf_doc, "### Guardrails")
      assert "inside" in nf_sec, non_fence
      assert "outside" not in nf_sec, non_fence

    # Asymmetric C# check (catches over-stripping trailing #) and cross-level
    # same-title heading check (## C# must not satisfy ### C#).
    c_sharp = self._extract_markdown_section(
        "### C\nwrong c\n## C#\nwrong level\n### C#\nright c-sharp\n",
        "### C#",
    )
    assert "wrong c" not in c_sharp
    assert "wrong level" not in c_sharp
    assert "right c-sharp" in c_sharp

    deep_sec = self._extract_markdown_section(
        "###### Deep\n####### Seven hashes\nkept deep\n###### Next\nout\n",
        "###### Deep",
    )
    assert "kept deep" in deep_sec
    assert "out" not in deep_sec

    with pytest.raises(AssertionError):
      self._extract_markdown_section(
          "### Guardrails extra\nbody\n", "### Guardrails"
      )
    with pytest.raises(AssertionError):
      self._extract_markdown_section("####### Seven\nbody\n", "####### Seven")

    for boundary in ("---", "   ---", "## Higher heading", "###", "  ###\t"):
      bounded = f"### Guardrails\ninside line\n{boundary}\nafter boundary\n"
      sec = self._extract_markdown_section(bounded, "### Guardrails")
      assert "inside line" in sec, boundary
      assert "after boundary" not in sec, boundary

    # 1. Inserting an unindented or 1-3 space indented sibling ### heading
    # before the cost bullet fails in both USER_MANUAL.md and README.md, even
    # when the bullet line itself has leading indentation.
    for prefix in ("", " ", "  ", "   "):
      manual_split = _replace_in_section(
          manual,
          "### BigQuery permissions and cost guardrails",
          r"(?m)^[ \t]*-\s+Keep\s+`agent_events`\s+day-partitioned",
          f"{prefix}### Performance tips\n\n\\g<0>",
      )
      with pytest.raises(AssertionError):
        self._check_public_template_guardrails(readme, manual_split, html)

      readme_split = _replace_in_section(
          readme,
          "### BigQuery IAM and cost guardrails",
          r"(?m)^[ \t]*-\s+\*\*Predictable\s+scan\s+volume:\*\*",
          f"{prefix}### Performance tips\n\n\\g<0>",
      )
      with pytest.raises(AssertionError):
        self._check_public_template_guardrails(readme_split, manual, html)

    # 2. Billing hint/input/placeholder checks reject missing default copy and
    # reject data-* attribute spoofing (data-id / data-placeholder), regardless
    # of attribute ordering on <input id="billing-project">.
    bad_hint_html, n = re.subn(
        r'(<span\b[^>]*\sid="billing-project-hint"[^>]*>).*?(</span>)',
        r"\1Enter your billing project when packaging the ZIP.\2",
        html,
        flags=re.DOTALL,
    )
    assert n == 1, n
    with pytest.raises(AssertionError):
      self._check_public_template_guardrails(readme, manual, bad_hint_html)

    for attr_pat, attr_repl in (
        (r'\sid="billing-project-hint"', ' data-id="billing-project-hint"'),
        (r'\sid="billing-project"', ' data-id="billing-project"'),
    ):
      mut_html, count = re.subn(attr_pat, attr_repl, html)
      assert count == 1, (attr_pat, count)
      with pytest.raises(AssertionError):
        self._check_public_template_guardrails(readme, manual, mut_html)

    # Negative controls for duplicate IDs: adding a second valid element with
    # the same id must be rejected by the len == 1 uniqueness checks.
    dup_hint_html = (
        html
        + '<span id="billing-project-hint">'
        + "Defaults to the source project when packaging</span>"
    )
    with pytest.raises(AssertionError):
      self._check_public_template_guardrails(readme, manual, dup_hint_html)
    dup_input_html = (
        html
        + '<input id="billing-project"'
        + ' placeholder="Defaults to the source project when packaging">'
    )
    with pytest.raises(AssertionError):
      self._check_public_template_guardrails(readme, manual, dup_input_html)

    def _swap_billing_input_id_and_placeholder(doc: str) -> str:
      matches = list(
          re.finditer(
              r'<input\b[^>]*\sid="billing-project"[^>]*>', doc, re.DOTALL
          )
      )
      assert len(matches) == 1, len(matches)
      tag_m = matches[0]
      tag = tag_m.group(0)
      id_matches = list(re.finditer(r'\sid="billing-project"', tag))
      ph_matches = list(re.finditer(r'\splaceholder="[^"]*"', tag))
      assert len(id_matches) == 1, len(id_matches)
      assert len(ph_matches) == 1, len(ph_matches)
      first, second = sorted(
          (id_matches[0], ph_matches[0]), key=lambda m: m.start()
      )
      swapped_tag = (
          tag[: first.start()]
          + second.group(0)
          + tag[first.end() : second.start()]
          + first.group(0)
          + tag[second.end() :]
      )
      return doc[: tag_m.start()] + swapped_tag + doc[tag_m.end() :]

    # Exercise both the shipped attribute order and the swapped order, starting
    # from either order independently.
    reordered_html = _swap_billing_input_id_and_placeholder(html)
    assert reordered_html != html
    assert _swap_billing_input_id_and_placeholder(reordered_html) == html
    self._check_public_template_guardrails(readme, manual, reordered_html)

    for base_html in (html, reordered_html):
      for inp_pat, inp_repl in (
          (r'\splaceholder="', ' data-placeholder="'),
          (
              r'\splaceholder="[^"]*"',
              ' placeholder="Enter billing project when packaging"',
          ),
      ):
        mut_html = _replace_billing_input_attr(base_html, inp_pat, inp_repl)
        with pytest.raises(AssertionError):
          self._check_public_template_guardrails(readme, manual, mut_html)

    # Shell command parser cases run on controlled synthetic markdown so doc
    # layout edits (e.g. sh opener, split blocks, or wrapped commands) do not
    # break the test while the guard accepts them.
    valid_shell_samples = (
        "```bash\nbqaa seed-events --sessions 1\n```\n",
        "```sh\nbqaa \\\n  seed-events --sessions 1\n```\n",
        "```console\n$ bqaa seed-events --sessions 1\n```\n",
        "```console\n$ bqaa \\\n  seed-events --sessions 1\n```\n",
        "```bash\n# comment \\\nbqaa seed-events --sessions 1\n```\n",
        '```bash\necho "a#b"; bqaa seed-events --tag v1#2\n```\n',
        '```bash\necho "a # b"; bqaa seed-events\n```\n',
        "```bash\necho v1#2; bqaa seed-events\n```\n",
        ('```bash\necho "hello \\\n' '#world"; bqaa seed-events\n```\n'),
        "Use `<!--` to comment.\n\n```bash\nbqaa seed-events\n```\n",
        "`literal marker\n<!--`\n\n```bash\nbqaa seed-events\n```\n",
        "```html\n<!-- example\n```\n\n```bash\nbqaa seed-events\n```\n",
        "    <!-- indented code\n\n```bash\nbqaa seed-events\n```\n",
        " \t<!-- indented code\n\n```bash\nbqaa seed-events\n```\n",
        "<!-- note -->\n```bash\nbqaa seed-events\n```\n",
        "```bash\nbqaa seed-events",
    )
    for sample_md in valid_shell_samples:
      matched = self._has_fenced_shell_command(sample_md, self._SEED_CMD_RE)
      assert matched, sample_md

    invalid_shell_samples = (
        "```bash\nbqaa\nseed-events\n```\n",
        "```bash\nbqaa\\\nseed-events\n```\n",
        "```bash\nbqaa \\\\\n  seed-events\n```\n",
        "```bash\nbqaa seed-events\\\n#old\n```\n",
        "```bash\n# bqaa seed-events\n```\n",
        (
            "```bash\n"
            "pip install bigquery-agent-analytics"
            "  # optional; bqaa seed-events --help\n"
            "```\n"
        ),
        "```bash\n$ bqaa seed-events\n```\n",
        "```console\n$VAR=1 bqaa seed-events\n```\n",
        "```console\n$(bqaa seed-events)\n```\n",
        "```console\n$bqaa seed-events\n```\n",
        "```console\n# bqaa seed-events\n```\n",
        "```console\n$ # bqaa seed-events\n```\n",
        "```text\nbqaa seed-events\n```\n",
        "<!--\n```bash\nbqaa seed-events\n```\n-->\n",
        "<!-- unclosed\n```bash\nbqaa seed-events\n```\n",
        "` unmatched\n<!--\n```bash\nbqaa seed-events\n```\n",
    )
    for sample_md in invalid_shell_samples:
      matched = self._has_fenced_shell_command(sample_md, self._SEED_CMD_RE)
      assert not matched, sample_md

    # Verify _check_public_template_guardrails wires _has_fenced_shell_command
    # for both README.md and USER_MANUAL.md independently of sample layout.
    for is_readme, doc in ((True, readme), (False, manual)):
      stripped_doc, sub_n = re.subn(r"seed-events", "other-cmd", doc)
      assert sub_n >= 1, sub_n
      with pytest.raises(AssertionError):
        if is_readme:
          self._check_public_template_guardrails(stripped_doc, manual, html)
        else:
          self._check_public_template_guardrails(readme, stripped_doc, html)

      console_doc = (
          "```console\n$ bqaa seed-events --sessions 1\n```\n\n" + stripped_doc
      )
      if is_readme:
        self._check_public_template_guardrails(console_doc, manual, html)
      else:
        self._check_public_template_guardrails(readme, console_doc, html)

      html_commented_doc = (
          "<!--\n```bash\nbqaa seed-events --sessions 1\n```\n-->\n\n"
          + stripped_doc
      )
      with pytest.raises(AssertionError):
        if is_readme:
          self._check_public_template_guardrails(
              html_commented_doc, manual, html
          )
        else:
          self._check_public_template_guardrails(
              readme, html_commented_doc, html
          )

    # Soft-wrapped, mixed-case banned Option 4 wording must also be rejected.
    wrapped_ban = _append_to_section(
        readme,
        "### Option 4 — Export a single-file `.pbit` template"
        " (Power BI Desktop)",
        "\nAvoid exporting with No Active\nFilter Values.\n",
    )
    with pytest.raises(AssertionError):
      self._check_public_template_guardrails(wrapped_ban, manual, html)

    # 3. Positive phrase checks accept both joined and line-wrapped reflows and
    # catch regressions across all four metadata sections in either form.
    for sep in (" ", "\n"):
      reflowed_manual = _replace_in_section(
          manual,
          "### Step 4 — Refresh",
          r"\btwo\s+anchor\s+metadata\s+queries\b",
          f"two anchor{sep}metadata queries",
      )
      reflowed_manual = _replace_in_section(
          reflowed_manual,
          "### Performance is slow",
          r"\bskip\s+the\s+metadata\s+queries\b",
          f"skip the{sep}metadata queries",
      )
      reflowed_readme = _replace_in_section(
          readme,
          "### Default behavior (`BQAA_WindowEndDate = auto`)",
          r"\btwo\s+metadata\s+queries\b",
          f"two{sep}metadata queries",
      )
      reflowed_readme = _replace_in_section(
          reflowed_readme,
          "### Explicit window",
          r"\bskip\s+the\s+metadata\s+queries\b",
          f"skip the{sep}metadata queries",
      )
      self._check_public_template_guardrails(
          reflowed_readme, reflowed_manual, html
      )

      for is_readme, heading, pat, repl in (
          (
              False,
              "### Step 4 — Refresh",
              r"\btwo\s+anchor\s+metadata\s+queries\b",
              "three anchor metadata queries",
          ),
          (
              True,
              "### Default behavior (`BQAA_WindowEndDate = auto`)",
              r"\btwo\s+metadata\s+queries\b",
              "three metadata queries",
          ),
          (
              True,
              "### Explicit window",
              r"\bskip\s+the\s+metadata\s+queries\b",
              "run extra metadata queries",
          ),
          (
              False,
              "### Performance is slow",
              r"\bskip\s+the\s+metadata\s+queries\b",
              "run extra metadata queries",
          ),
      ):
        if is_readme:
          bad_r = _replace_in_section(reflowed_readme, heading, pat, repl)
          with pytest.raises(AssertionError):
            self._check_public_template_guardrails(bad_r, reflowed_manual, html)
        else:
          bad_m = _replace_in_section(reflowed_manual, heading, pat, repl)
          with pytest.raises(AssertionError):
            self._check_public_template_guardrails(reflowed_readme, bad_m, html)

    # 4. Adding a separate singular "metadata query" sentence while keeping the
    # valid plural phrase intact fails independently in every scoped section.
    singular_addition = "\n\nEach refresh runs one metadata query.\n\n"
    for is_readme, heading in (
        (True, "### BigQuery IAM and cost guardrails"),
        (False, "### BigQuery permissions and cost guardrails"),
        (True, "### Default behavior (`BQAA_WindowEndDate = auto`)"),
        (True, "### Explicit window"),
        (False, "### Step 4 — Refresh"),
        (False, "### Performance is slow"),
    ):
      if is_readme:
        bad_r = _append_to_section(readme, heading, singular_addition)
        with pytest.raises(AssertionError):
          self._check_public_template_guardrails(bad_r, manual, html)
      else:
        bad_m = _append_to_section(manual, heading, singular_addition)
        with pytest.raises(AssertionError):
          self._check_public_template_guardrails(readme, bad_m, html)

    # Positive control: an accurate singular mention inside an unscoped section
    # (## License and disclaimer, matched via the shared ATX parser so it
    # accepts CommonMark closing hashes without relying on a preceding rule)
    # passes.
    accurate_note = _append_to_section(
        manual,
        "## License and disclaimer",
        "\n\nEach table can make one metadata query.\n",
    )
    license_sec = self._extract_markdown_section(
        accurate_note, "## License and disclaimer"
    )
    assert "one metadata query" in license_sec
    self._check_public_template_guardrails(readme, accurate_note, html)

  def test_tool_series_are_not_described_as_stacked(self):
    """Tool Calls Over Time draws one line per tool, so no doc says stacked."""
    visual = json.loads(
        (
            POWER_BI
            / "BQAA_Agent_Analytics.Report"
            / "definition"
            / "pages"
            / "tool-usage"
            / "visuals"
            / "usage-tool-calls-over-time"
            / "visual.json"
        ).read_text(encoding="utf-8")
    )
    assert visual["visual"]["visualType"] == "lineChart"
    for rel in (
        "README.md",
        "USER_MANUAL.md",
        "docs/index.html",
        "docs/configurator.mjs",
        "docs/pbip-bundle.js",
    ):
      text = (POWER_BI / rel).read_text(encoding="utf-8")
      assert "stacked by tool name" not in text, rel
    for rel in ("USER_MANUAL.md", "docs/configurator.mjs"):
      text = (POWER_BI / rel).read_text(encoding="utf-8")
      assert "broken down by tool name" in text, rel

  def test_readme_says_a_card_is_never_empty(self):
    """Only a grouped visual can be EMPTY; a card must return one row."""
    readme = " ".join(
        (POWER_BI / "README.md").read_text(encoding="utf-8").split()
    )
    assert (
        "A grouped visual (area, line, or bar chart) that is empty on both"
        " sides is `EMPTY`, because nothing was compared." in readme
    )
    assert (
        "A `cardVisual` is never `EMPTY`: its DAX query must return exactly"
        " one row, and a missing oracle row fails it" in readme
    )
    assert "A chart that is empty on both sides is `EMPTY`" not in readme

  def test_preview_heading_names_its_capture_revision(self):
    """The static preview tracks its capture metadata without noisy UI text."""
    html = (POWER_BI / "docs" / "index.html").read_text(encoding="utf-8")
    pattern = (
        r'<h2 id="preview-heading"'
        r' data-capture-revision="([0-9a-f]{7,40})"'
        r' data-capture-date="(\d{4}-\d{2}-\d{2})">(.*?)</h2>'
    )
    match = re.search(pattern, html, re.DOTALL)
    assert match, "the preview heading must carry capture revision/date attrs"
    revision = match.group(1)
    captured_date = match.group(2)
    heading = " ".join(match.group(3).split())
    assert "sample data preview" in heading.lower(), heading
    assert revision not in heading, heading
    assert "not a live check" not in heading.lower(), heading
    # The configurator never rewrites the heading.
    configurator = (POWER_BI / "docs" / "configurator.mjs").read_text(
        encoding="utf-8"
    )
    assert "preview-heading" not in configurator
    # Where the capture revision is in this clone's history, the data attribute
    # carries its commit date and the screenshots are unchanged since it, so a
    # recapture must update the attributes.
    try:
      known = _git("cat-file", "-e", f"{revision}^{{commit}}").returncode == 0
    except FileNotFoundError:
      known = False
    if known and (
        _git("merge-base", "--is-ancestor", revision, "HEAD").returncode == 0
    ):
      shown = _git("show", "-s", "--format=%cs", revision)
      assert shown.stdout.strip() == captured_date
      changed = _git(
          "diff",
          "--name-only",
          revision,
          "--",
          "dashboards/power_bi/screenshots",
      )
      assert changed.returncode == 0, changed.stderr
      assert changed.stdout == ""

  def test_web_configurator_files_and_js_pkzip(self, tmp_path):
    """Verify dashboards/power_bi/docs/ configurator files and pure-JS PKZIP builder."""
    import zipfile

    docs_dir = POWER_BI / "docs"
    for fname in (
        "index.html",
        "styles.css",
        "configurator.mjs",
        "pbip-bundle.js",
        "favicon.svg",
    ):
      fpath = docs_dir / fname
      assert fpath.is_file(), f"Missing {fpath}"
      text = fpath.read_text(encoding="utf-8")
      assert (
          "Apache License, Version 2.0" in text
      ), f"{fname} missing Apache header"
      if fname != "pbip-bundle.js":
        for vname in _FORBIDDEN_VENDOR_NAMES():
          assert (
              vname.lower() not in text.lower()
          ), f"{fname} contains forbidden name '{vname}'"

    # Security guard: no open iframe / ?embed= parameter framing.
    index_text = (docs_dir / "index.html").read_text(encoding="utf-8")
    mjs_text = (docs_dir / "configurator.mjs").read_text(encoding="utf-8")
    assert "<iframe" not in index_text.lower()
    assert "pbi-live-iframe" not in index_text
    assert "pbi-live-iframe" not in mjs_text
    assert "validatePublishToWebUrl" not in mjs_text
    assert 'params.get("embed")' not in mjs_text

    node_bin = _node_binary()

    out_zip = tmp_path / "browser_out.zip"
    script = f"""
import fs from "node:fs";
import vm from "node:vm";
import {{
  buildCustomPbipBundle,
  buildPkZip,
}} from {(docs_dir / "configurator.mjs").as_uri()!r};

const sandbox = {{ window: {{}}, Object }};
vm.runInNewContext(fs.readFileSync({str(docs_dir / "pbip-bundle.js")!r}, "utf8"), sandbox);
const bundle = sandbox.window.BQAA_PBIP_BUNDLE;
const custom = buildCustomPbipBundle(bundle, {{
  tableId: "`my-org-proj-99:prod_telemetry.agent_events`;",
  billingProject: "my-billing-proj-99",
  windowEndDate: "2026-07-16",
  lookbackDays: 14,
  useStorageApi: false,
}});
const zipBytes = buildPkZip(custom, "BQAA_Agent_Analytics");
fs.writeFileSync({str(out_zip)!r}, zipBytes);
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}"
    with zipfile.ZipFile(out_zip, "r") as zf:
      assert zf.testzip() is None
      names = zf.namelist()
      assert len(names) == 135
      expr_text = zf.read(
          "BQAA_Agent_Analytics/BQAA_Agent_Analytics.SemanticModel/definition/expressions.tmdl"
      ).decode("utf-8")
      assert 'expression BQAA_ProjectId = "my-org-proj-99" meta' in expr_text
      assert 'expression BQAA_DatasetId = "prod_telemetry" meta' in expr_text
      assert 'expression BQAA_TableId = "agent_events" meta' in expr_text
      assert (
          'expression BQAA_BillingProjectId = "my-billing-proj-99" meta'
          in expr_text
      )
      assert 'expression BQAA_WindowEndDate = "2026-07-16" meta' in expr_text
      assert "expression BQAA_LookbackDays = 14 meta" in expr_text
      assert "expression BQAA_UseStorageApi = false meta" in expr_text


# ---------------------------------------------------------------------------
# Web configurator: the shipped configurator.mjs and pbip-bundle.js run under
# Node, so these tests exercise what the browser runs (no re-implementation).
# ---------------------------------------------------------------------------

_EXPRESSIONS_KEY = (
    "BQAA_Agent_Analytics.SemanticModel/definition/expressions.tmdl"
)
_BQAA_PARAMETERS = (
    "BQAA_ProjectId",
    "BQAA_DatasetId",
    "BQAA_TableId",
    "BQAA_BillingProjectId",
    "BQAA_WindowEndDate",
    "BQAA_LookbackDays",
    "BQAA_UseStorageApi",
)
_CUSTOM_CONFIG = {
    "tableId": "my-org-proj-99.prod_telemetry.agent_events",
    "billingProject": "my-billing-proj-99",
    "windowEndDate": "2026-07-16",
    "lookbackDays": 14,
    "useStorageApi": False,
}
_CUSTOM_IDENTIFIERS = (
    "my-org-proj-99",
    "prod_telemetry",
    "agent_events",
    "my-billing-proj-99",
)

# Loads the real module and the real bundle.  The module is imported before
# globalThis.window exists, so its browser-only auto-start stays inactive.
_NODE_PRELUDE = r"""
import crypto from "node:crypto";
import fs from "node:fs";
import vm from "node:vm";
import * as cfg from "__CONFIGURATOR_URI__";

const sandbox = { window: {}, Object };
vm.runInNewContext(fs.readFileSync("__BUNDLE_PATH__", "utf8"), sandbox);
const bundle = sandbox.window.BQAA_PBIP_BUNDLE;
const EXPR_KEY =
  "BQAA_Agent_Analytics.SemanticModel/definition/expressions.tmdl";
const emit = (value) => process.stdout.write(JSON.stringify(value));
const attempt = (fn) => {
  try {
    return { ok: true, value: fn() };
  } catch (err) {
    return { ok: false, message: String(err && err.message) };
  }
};
const sha256 = (bytes) =>
  crypto.createHash("sha256").update(bytes).digest("hex");
"""

# A minimal DOM: just enough surface for initPowerBIConfigurator to run its
# real event handlers, with the clipboard and Blob downloads captured.
_NODE_PAGE = r"""
function makeElement(id) {
  const listeners = {};
  const attributes = {};
  const el = {
    id,
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    dataset: {},
    children: [],
    clicks: 0,
    removed: false,
    addEventListener(type, fn) {
      (listeners[type] ??= []).push(fn);
    },
    setAttribute(name, value) {
      attributes[name] = String(value);
    },
    removeAttribute(name) {
      delete attributes[name];
    },
    getAttribute(name) {
      return attributes[name] ?? null;
    },
    appendChild(child) {
      el.children.push(child);
      return child;
    },
    querySelectorAll() {
      return [];
    },
    remove() {
      el.removed = true;
    },
    click() {
      el.clicks += 1;
    },
    async fire(type) {
      for (const fn of listeners[type] ?? []) {
        await fn({ type, target: el });
      }
    },
  };
  return el;
}

const PAGE_IDS = [
  "configurator", "table-id", "billing-project", "window-end-date",
  "lookback-days", "use-storage-api", "download-pbip",
  "copy-link", "form-status", "cli-zip-cmd", "fabric-deploy-cmd",
  "table-id-error", "billing-project-error", "window-end-date-error",
  "lookback-days-error",
];

function mountPage(href, pageBundle = bundle) {
  const els = Object.fromEntries(PAGE_IDS.map((id) => [id, makeElement(id)]));
  els["window-end-date"].value = "auto";
  els["lookback-days"].value = "90";
  els["use-storage-api"].checked = true;
  const page = { els, blobs: [], copied: [], anchors: [] };
  const doc = {
    getElementById: (id) => els[id] ?? null,
    createElement: () => {
      const created = makeElement("created");
      page.anchors.push(created);
      return created;
    },
    body: makeElement("body"),
  };
  globalThis.location = new URL(href);
  globalThis.window = { BQAA_PBIP_BUNDLE: pageBundle };
  for (const [name, value] of [
    ["createObjectURL", (blob) => `blob:test/${page.blobs.push(blob)}`],
    ["revokeObjectURL", () => {}],
  ]) {
    Object.defineProperty(URL, name, { configurable: true, writable: true, value });
  }
  globalThis.setTimeout = () => ({ unref() {} });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    writable: true,
    value: { clipboard: { writeText: async (text) => page.copied.push(text) } },
  });
  cfg.initPowerBIConfigurator(doc);
  return page;
}

async function fillForm(page, form) {
  const { els } = page;
  els["table-id"].value = form.table;
  els["billing-project"].value = form.billing ?? "";
  els["window-end-date"].value = form.windowEnd ?? "auto";
  els["lookback-days"].value = String(form.lookback ?? 90);
  els["use-storage-api"].checked = form.storageApi ?? true;
  await els["table-id"].fire("input");
}

const fields = (page) => ({
  table: page.els["table-id"].value,
  billing: page.els["billing-project"].value,
  windowEnd: page.els["window-end-date"].value,
  lookback: page.els["lookback-days"].value,
  storageApi: page.els["use-storage-api"].checked,
  downloadDisabled: page.els["download-pbip"].disabled,
  status: page.els["form-status"].textContent,
  statusKind: page.els["form-status"].dataset.kind,
});
"""


def _node_binary():
  import glob
  import shutil

  node_bin = shutil.which("node")
  if not node_bin:
    nvm_nodes = sorted(
        glob.glob(str(Path.home() / ".nvm/versions/node/*/bin/node"))
        + glob.glob("/usr/local/nvm/versions/node/*/bin/node")
    )
    if nvm_nodes:
      node_bin = nvm_nodes[-1]
  assert (
      node_bin is not None
  ), "node binary required for the configurator.mjs tests"
  return node_bin


def _run_node(body, *, data=None, page=False):
  """Runs `body` after the prelude and returns the JSON it emitted."""
  docs_dir = POWER_BI / "docs"
  prelude = _NODE_PRELUDE.replace(
      "__CONFIGURATOR_URI__", (docs_dir / "configurator.mjs").as_uri()
  ).replace('"__BUNDLE_PATH__"', json.dumps(str(docs_dir / "pbip-bundle.js")))
  script = "\n".join(
      [
          prelude,
          f"const data = {json.dumps(data)};",
          _NODE_PAGE if page else "",
          body,
      ]
  )
  proc = subprocess.run(
      [_node_binary(), "--input-type=module", "-e", script],
      capture_output=True,
      text=True,
      check=False,
      timeout=120,
  )
  assert proc.returncode == 0, f"Node script failed:\n{proc.stderr}"
  return json.loads(proc.stdout)


def _without_declaration(text, name):
  lines = text.split("\n")
  idx = next(
      i
      for i, line in enumerate(lines)
      if line.startswith(f"expression {name} = ")
  )
  return "\n".join(lines[:idx] + lines[idx + 1 :])


def _with_duplicate_declaration(text, name):
  lines = text.split("\n")
  idx = next(
      i
      for i, line in enumerate(lines)
      if line.startswith(f"expression {name} = ")
  )
  return "\n".join(lines[: idx + 1] + [lines[idx]] + lines[idx + 1 :])


class TestWebConfigurator:
  """The browser packager and the setup link, as a visitor would use them."""

  # -- Duplicate or missing declarations in the bundled expressions.tmdl -----

  def test_rewrite_rejects_a_missing_or_duplicated_declaration(self):
    """Each BQAA_* parameter must be declared exactly once, as in Python."""
    gen_mod = _load_tool_module("generate_pbip")
    out = _run_node(
        r"""
const base = bundle[EXPR_KEY];
const lines = base.split("\n");
const cases = {};
for (const name of data.names) {
  const idx = lines.findIndex((l) => l.startsWith(`expression ${name} = `));
  const dropped = [...lines.slice(0, idx), ...lines.slice(idx + 1)].join("\n");
  const doubled = [
    ...lines.slice(0, idx + 1), lines[idx], ...lines.slice(idx + 1),
  ].join("\n");
  const packaged = (text) =>
    Object.keys(
      cfg.buildCustomPbipBundle({ ...bundle, [EXPR_KEY]: text }, data.config),
    ).length;
  cases[name] = {
    declared: idx >= 0,
    dropped: attempt(() => cfg.rewriteExpressionsTmdl(dropped, data.config)),
    doubled: attempt(() => cfg.rewriteExpressionsTmdl(doubled, data.config)),
    droppedBundle: attempt(() => packaged(dropped)),
    doubledBundle: attempt(() => packaged(doubled)),
  };
}
emit({ base, cases, intact: attempt(() => cfg.buildCustomPbipBundle(bundle, data.config)[EXPR_KEY].length) });
""",
        data={"names": list(_BQAA_PARAMETERS), "config": _CUSTOM_CONFIG},
    )

    assert out["intact"]["ok"] is True
    python_kwargs = {
        "project": "my-org-proj-99",
        "dataset": "prod_telemetry",
        "table": "agent_events",
        "billing_project": "my-billing-proj-99",
        "window_end": "2026-07-16",
        "lookback_days": 14,
        "use_storage_api": False,
    }
    for name in _BQAA_PARAMETERS:
      case = out["cases"][name]
      assert case["declared"], f"{name} is not declared in the bundle"
      for key, count, text in (
          ("dropped", 0, _without_declaration(out["base"], name)),
          ("doubled", 2, _with_duplicate_declaration(out["base"], name)),
      ):
        message = (
            f"Expected exactly 1 declaration for {name} in expressions.tmdl,"
            f" found {count}"
        )
        # Rewriting and the full packaging path both refuse the bundle ...
        assert case[key] == {"ok": False, "message": message}, (name, key)
        assert case[f"{key}Bundle"] == {"ok": False, "message": message}, (
            name,
            key,
        )
        # ... with the same words the Python generator uses.
        with pytest.raises(ValueError) as python_error:
          gen_mod.rewrite_expressions_parameters(text, **python_kwargs)
        assert str(python_error.value) == message

  # Duplicate declarations a hand edit could leave behind.  None carries the
  # `meta [IsParameterQuery=true, ...]` annotation the rewrite itself matches.
  # Object names are case-insensitive, so `{lower}` and `{upper}` spell the
  # same parameter.
  _DUPLICATE_FORMS = {
      "metadata_free": 'expression {name} = "stale"',
      "quoted_name": "expression '{name}' = \"stale\"",
      "multiline": 'expression {name} =\n\t\t"stale"',
      "indented_no_spaces": '  expression {name}="stale"',
      "tab_separated": 'expression\t{name}\t= "stale"',
      "lower_case_name": 'expression {lower} = "stale"',
      "quoted_upper_case_name": "expression '{upper}' = \"stale\"",
  }
  # Lines that only look like a declaration.
  _NOT_DECLARATIONS = (
      '/// expression BQAA_ProjectId = "stale"\n'
      '// expression BQAA_ProjectId = "stale"\n'
      "\t/// expression 'BQAA_DatasetId' = \"stale\"\n"
      'expression BQAA_ProjectIdBackup = "stale"\n'
      'expression XBQAA_TableId = "stale"\n'
      'expression BQAA_TableIds = "stale"'
  )
  _PYTHON_KWARGS = {
      "project": "my-org-proj-99",
      "dataset": "prod_telemetry",
      "table": "agent_events",
      "billing_project": "my-billing-proj-99",
      "window_end": "2026-07-16",
      "lookback_days": 14,
      "use_storage_api": False,
  }

  def test_rewrite_rejects_a_duplicate_declaration_without_metadata(self):
    """Every duplicate form fails in the browser and in Python, for all seven."""
    gen_mod = _load_tool_module("generate_pbip")
    out = _run_node(
        r"""
const base = bundle[EXPR_KEY];
const results = {};
for (const name of data.names) {
  for (const [form, template] of Object.entries(data.forms)) {
    const duplicate = template
      .replaceAll("{name}", name)
      .replaceAll("{lower}", name.toLowerCase())
      .replaceAll("{upper}", name.toUpperCase());
    for (const [where, text] of [
      ["appended", `${base}\n${duplicate}\n`],
      ["prepended", `${duplicate}\n\n${base}`],
    ]) {
      results[`${name}|${form}|${where}`] = {
        rewrite: attempt(() => cfg.rewriteExpressionsTmdl(text, data.config)),
        bundle: attempt(() =>
          Object.keys(
            cfg.buildCustomPbipBundle({ ...bundle, [EXPR_KEY]: text }, data.config),
          ).length,
        ),
      };
    }
  }
}
const noisy = `${base}\n${data.noise}\n`;
emit({
  base,
  results,
  noisy: attempt(() => cfg.rewriteExpressionsTmdl(noisy, data.config)),
});
""",
        data={
            "names": list(_BQAA_PARAMETERS),
            "forms": self._DUPLICATE_FORMS,
            "noise": self._NOT_DECLARATIONS,
            "config": _CUSTOM_CONFIG,
        },
    )
    base = out["base"]
    assert len(out["results"]) == len(_BQAA_PARAMETERS) * 7 * 2
    for key, result in out["results"].items():
      name, form, where = key.split("|")
      message = (
          f"Expected exactly 1 declaration for {name} in expressions.tmdl,"
          " found 2"
      )
      # The rewrite and the full packaging path both refuse the bundle ...
      assert result["rewrite"] == {"ok": False, "message": message}, key
      assert result["bundle"] == {"ok": False, "message": message}, key
      # ... and so does the Python generator, with the same words.
      duplicate = self._DUPLICATE_FORMS[form].format(
          name=name, lower=name.lower(), upper=name.upper()
      )
      text = (
          f"{base}\n{duplicate}\n"
          if where == "appended"
          else f"{duplicate}\n\n{base}"
      )
      with pytest.raises(ValueError) as python_error:
        gen_mod.rewrite_expressions_parameters(text, **self._PYTHON_KWARGS)
      assert str(python_error.value) == message, key
    # Control: comments and similar names are not declarations, and both
    # packagers rewrite around them identically.
    noisy = f"{base}\n{self._NOT_DECLARATIONS}\n"
    assert out["noisy"]["ok"] is True, out["noisy"]
    assert out["noisy"]["value"] == gen_mod.rewrite_expressions_parameters(
        noisy, **self._PYTHON_KWARGS
    )
    assert out["noisy"]["value"].endswith(f"{self._NOT_DECLARATIONS}\n")
    assert (
        out["noisy"]["value"].count(
            'expression BQAA_ProjectId = "my-org-proj-99" meta'
        )
        == 1
    )

  # Every separator Python's str.splitlines() breaks on.  buildPkZip turns a
  # lone CR into a line break, so a declaration after one is a real line.
  _LINE_SEPARATORS = (
      "\r",
      "\v",
      "\f",
      "\x1c",
      "\x1d",
      "\x1e",
      "\x85",
      "\u2028",
      "\u2029",
  )

  @staticmethod
  def _fullwidth(text):
    return "".join(
        chr(ord(char) + 0xFEE0) if "!" <= char <= "~" else char for char in text
    )

  def _normalization_cases(self, base):
    """Duplicates and controls that only a normalizing guard reads alike.

    Each case is a (prefix, body, suffix) spec, where `body` names the
    template the prefix and suffix wrap: the bundled one ("base"), or that
    template without its `///` doc comments ("bare").  Specs keep the Node
    command line short; both languages compose the same text from them.
    """
    bom = "\ufeff"
    rejected = {}
    for name in _BQAA_PARAMETERS:
      canonical = next(
          line
          for line in base.split("\n")
          if line.startswith(f"expression {name} = ")
      )
      # A file-start byte-order mark in front of a first-line duplicate.
      rejected[f"{name}|bom|metadata_free"] = (
          f'{bom}expression {name} = "stale"\n',
          "base",
          "",
      )
      rejected[f"{name}|bom|quoted_upper_case"] = (
          f"{bom}expression '{name.upper()}' = \"stale\"\n",
          "base",
          "",
      )
      rejected[f"{name}|bom|annotated"] = (f"{bom}{canonical}\n", "base", "")
      # A duplicate after a separator that follows a comment.
      for index, separator in enumerate(self._LINE_SEPARATORS):
        rejected[f"{name}|after_comment|{index}"] = (
            "",
            "base",
            f'\n// note{separator}expression {name} = "stale"\n',
        )
      # Width and other compatibility forms of the name and the spaces.
      rejected[f"{name}|compat|fullwidth"] = (
          "",
          "base",
          f'\nexpression {self._fullwidth(name)} = "stale"\n',
      )
      rejected[f"{name}|compat|quoted_fullwidth_lower"] = (
          "",
          "base",
          f"\nexpression '{self._fullwidth(name.lower())}' = \"stale\"\n",
      )
      rejected[f"{name}|compat|unicode_spaces"] = (
          "",
          "base",
          f'\nexpression\u00a0{name}\u3000= "stale"\n',
      )
    # Letters that Unicode relates to ASCII ones: KELVIN SIGN and LONG S.
    for label, name, variant in (
        ("kelvin_sign", "BQAA_LookbackDays", "BQAA_Loo\u212abackDays"),
        ("long_s", "BQAA_UseStorageApi", "BQAA_U\u017feStorageApi"),
        ("long_s", "BQAA_DatasetId", "BQAA_Data\u017fetId"),
    ):
      rejected[f"{name}|compat|{label}"] = (
          "",
          "base",
          f'\nexpression {variant} = "stale"\n',
      )
    comment = '// expression BQAA_ProjectId = "stale"'
    similar = '\n// note\rexpression BQAA_ProjectIdBackup = "x"\n'
    # Accepted spec, and the spec whose rewrite it must equal.
    accepted = {
        "bom_only": ((bom, "base", ""), ("", "base", "")),
        "bom_before_first_declaration": ((bom, "bare", ""), ("", "bare", "")),
        "bom_before_comment": (
            (f"{bom}{comment}\n", "base", ""),
            (f"{comment}\n", "base", ""),
        ),
        "similar_name_after_cr": (("", "base", similar), ("", "base", similar)),
    }
    return rejected, accepted

  def test_rewrite_normalizes_bom_separators_and_name_forms_like_python(self):
    """Both packagers read a declaration the same way, so both refuse it."""
    gen_mod = _load_tool_module("generate_pbip")
    base = (POWER_BI / _EXPRESSIONS_KEY).read_text(encoding="utf-8")
    assert base.isascii() and "\r" not in base
    bodies = {
        "base": base,
        "bare": "\n".join(
            line for line in base.split("\n") if not line.startswith("///")
        ),
    }
    assert bodies["bare"].startswith("expression BQAA_ProjectId = ")

    def compose(spec):
      prefix, body, suffix = spec
      return f"{prefix}{bodies[body]}{suffix}"

    rejected, accepted = self._normalization_cases(base)
    assert len(rejected) == len(_BQAA_PARAMETERS) * (3 + 9 + 3) + 3
    specs = dict(rejected)
    specs.update({key: spec for key, (spec, _) in accepted.items()})
    out = _run_node(
        r"""
const base = bundle[EXPR_KEY];
const bodies = {
  base,
  bare: base.split("\n").filter((l) => !l.startsWith("///")).join("\n"),
};
const results = {};
for (const [key, [prefix, body, suffix]] of Object.entries(data.specs)) {
  const text = prefix + bodies[body] + suffix;
  results[key] = {
    rewrite: attempt(() => cfg.rewriteExpressionsTmdl(text, data.config)),
    bundle: attempt(() =>
      cfg.buildCustomPbipBundle({ ...bundle, [EXPR_KEY]: text }, data.config)[
        EXPR_KEY
      ],
    ),
  };
}
emit({ bodies, results });
""",
        data={"specs": specs, "config": _CUSTOM_CONFIG},
    )
    # Both languages composed their texts from the same template.
    assert out["bodies"] == bodies
    assert set(out["results"]) == set(specs)
    for key, spec in rejected.items():
      name = key.split("|")[0]
      message = (
          f"Expected exactly 1 declaration for {name} in expressions.tmdl,"
          " found 2"
      )
      result = out["results"][key]
      assert result["rewrite"] == {"ok": False, "message": message}, key
      assert result["bundle"] == {"ok": False, "message": message}, key
      with pytest.raises(ValueError) as python_error:
        gen_mod.rewrite_expressions_parameters(
            compose(spec), **self._PYTHON_KWARGS
        )
      assert str(python_error.value) == message, key
    for key, (spec, clean_spec) in accepted.items():
      expected = gen_mod.rewrite_expressions_parameters(
          compose(clean_spec), **self._PYTHON_KWARGS
      )
      assert (
          gen_mod.rewrite_expressions_parameters(
              compose(spec), **self._PYTHON_KWARGS
          )
          == expected
      ), key
      result = out["results"][key]
      assert result["rewrite"] == {"ok": True, "value": expected}, key
      assert result["bundle"] == {"ok": True, "value": expected}, key
      assert not expected.startswith("\ufeff"), key

  @pytest.mark.parametrize(
      "config,python_kwargs",
      [
          (
              _CUSTOM_CONFIG,
              {
                  "project": "my-org-proj-99",
                  "dataset": "prod_telemetry",
                  "table": "agent_events",
                  "billing_project": "my-billing-proj-99",
                  "window_end": "2026-07-16",
                  "lookback_days": 14,
                  "use_storage_api": False,
              },
          ),
          (
              {"tableId": "my-org-proj-99.prod_telemetry.agent_events"},
              {
                  "project": "my-org-proj-99",
                  "dataset": "prod_telemetry",
                  "table": "agent_events",
              },
          ),
          (
              {"tableId": "`my-org-proj-99:prod_telemetry.agent_events`;"},
              {
                  "project": "my-org-proj-99",
                  "dataset": "prod_telemetry",
                  "table": "agent_events",
              },
          ),
          (
              {
                  "tableId": "abcde-1.ds_1.tbl-1",
                  "billingProject": "other-billing-1",
                  "windowEndDate": "auto",
                  "lookbackDays": 366,
                  "useStorageApi": True,
              },
              {
                  "project": "abcde-1",
                  "dataset": "ds_1",
                  "table": "tbl-1",
                  "billing_project": "other-billing-1",
                  "window_end": "auto",
                  "lookback_days": 366,
                  "use_storage_api": True,
              },
          ),
          (
              {
                  "tableId": "abcde-1.ds_1.tbl-1",
                  "windowEndDate": "2028-02-29",
                  "lookbackDays": 1,
              },
              {
                  "project": "abcde-1",
                  "dataset": "ds_1",
                  "table": "tbl-1",
                  "window_end": "2028-02-29",
                  "lookback_days": 1,
              },
          ),
      ],
  )
  def test_browser_rewrite_matches_the_python_generator(
      self, config, python_kwargs
  ):
    gen_mod = _load_tool_module("generate_pbip")
    out = _run_node(
        r"""
const base = bundle[EXPR_KEY];
emit({
  base,
  rewritten: cfg.rewriteExpressionsTmdl(base, data.config),
  viaBundle: cfg.buildCustomPbipBundle(bundle, data.config)[EXPR_KEY],
});
""",
        data={"config": config},
    )
    expected = gen_mod.rewrite_expressions_parameters(
        out["base"], **python_kwargs
    )
    assert out["rewritten"] == expected
    assert out["viaBundle"] == expected
    assert out["rewritten"] != out["base"] or config["tableId"] == (
        "my-org-proj-99.prod_telemetry.agent_events"
    )

  def test_download_refuses_a_bundle_with_a_duplicated_declaration(self):
    """The Download button reports the malformed bundle and ships no ZIP."""
    gen_mod = _load_tool_module("generate_pbip")
    del gen_mod  # Only used to fail fast if the generator cannot be loaded.
    out = _run_node(
        r"""
const lines = bundle[EXPR_KEY].split("\n");
const idx = lines.findIndex((l) => l.startsWith("expression BQAA_LookbackDays = "));
const doubled = [
  ...lines.slice(0, idx + 1), lines[idx], ...lines.slice(idx + 1),
].join("\n");

const good = mountPage(data.href);
await fillForm(good, data.form);
await good.els["download-pbip"].fire("click");

const bad = mountPage(data.href, { ...bundle, [EXPR_KEY]: doubled });
await fillForm(bad, data.form);
const before = fields(bad);
await bad.els["download-pbip"].fire("click");
emit({
  good: { blobs: good.blobs.length, anchors: good.anchors.length, ...fields(good) },
  badBefore: before,
  bad: { blobs: bad.blobs.length, anchors: bad.anchors.length, ...fields(bad) },
});
""",
        data={
            "href": "http://127.0.0.1/power-bi/",
            "form": {"table": "my-org-proj-99.prod_telemetry.agent_events"},
        },
        page=True,
    )
    assert out["good"]["blobs"] == 1
    assert out["good"]["statusKind"] == "ready"
    assert out["good"]["status"].startswith("Downloaded BQAA_Agent_Analytics_")
    # Control: the page is ready to download before the click.
    assert out["badBefore"]["statusKind"] == "ready"
    assert out["badBefore"]["downloadDisabled"] is False
    assert out["bad"]["blobs"] == 0
    assert out["bad"]["anchors"] == 0
    assert out["bad"]["statusKind"] == "error"
    assert out["bad"]["status"] == (
        "Expected exactly 1 declaration for BQAA_LookbackDays in"
        " expressions.tmdl, found 2"
    )

  @pytest.mark.parametrize(
      "prefix,suffix",
      [
          pytest.param(
              "", "\nexpression bqaa_lookbackdays = 7\n", id="lower_case"
          ),
          pytest.param(
              "",
              "\nexpression 'BQAA_LOOKBACKDAYS' = 7\n",
              id="quoted_upper_case",
          ),
          pytest.param(
              "\ufeffexpression BQAA_LookbackDays = 7\n",
              "",
              id="bom_first_line",
          ),
      ],
  )
  def test_download_refuses_case_variant_and_bom_duplicates(
      self, prefix, suffix
  ):
    """The whole download path refuses them; a lone leading BOM is fine."""
    out = _run_node(
        r"""
const template = bundle[EXPR_KEY];
const good = mountPage(data.href, { ...bundle, [EXPR_KEY]: "\uFEFF" + template });
await fillForm(good, data.form);
await good.els["download-pbip"].fire("click");

const bad = mountPage(data.href, {
  ...bundle,
  [EXPR_KEY]: data.prefix + template + data.suffix,
});
await fillForm(bad, data.form);
const before = fields(bad);
await bad.els["download-pbip"].fire("click");
emit({
  good: { blobs: good.blobs.length, ...fields(good) },
  badBefore: before,
  bad: { blobs: bad.blobs.length, anchors: bad.anchors.length, ...fields(bad) },
});
""",
        data={
            "href": "http://127.0.0.1/power-bi/",
            "form": {"table": "my-org-proj-99.prod_telemetry.agent_events"},
            "prefix": prefix,
            "suffix": suffix,
        },
        page=True,
    )
    # Control: a template that only gains a byte-order mark still downloads.
    assert out["good"]["blobs"] == 1
    assert out["good"]["statusKind"] == "ready"
    assert out["good"]["status"].startswith("Downloaded BQAA_Agent_Analytics_")
    assert out["badBefore"]["statusKind"] == "ready"
    assert out["badBefore"]["downloadDisabled"] is False
    assert out["bad"]["blobs"] == 0
    assert out["bad"]["anchors"] == 0
    assert out["bad"]["statusKind"] == "error"
    assert out["bad"]["status"] == (
        "Expected exactly 1 declaration for BQAA_LookbackDays in"
        " expressions.tmdl, found 2"
    )

  # -- Setup links keep the configuration out of anything sent to a server ---

  def test_setup_link_puts_the_configuration_in_the_fragment_only(self):
    out = _run_node(
        r"""
emit({
  full: cfg.buildSetupUrl(
    data.config,
    "http://127.0.0.1:8123/power-bi/?stale=1&project=old-project-1#old-fragment",
  ),
  minimal: cfg.buildSetupUrl(
    { tableId: "abcde-1.ds_1.tbl-1" },
    "https://example.test/power-bi/?x=1#y",
  ),
});
""",
        data={"config": _CUSTOM_CONFIG},
    )
    full = urllib.parse.urlsplit(out["full"])
    assert (full.scheme, full.netloc, full.path) == (
        "http",
        "127.0.0.1:8123",
        "/power-bi/",
    )
    assert full.query == ""
    assert urllib.parse.parse_qs(full.fragment, strict_parsing=True) == {
        "project": ["my-org-proj-99"],
        "dataset": ["prod_telemetry"],
        "table": ["agent_events"],
        "billingProject": ["my-billing-proj-99"],
        "windowEndDate": ["2026-07-16"],
        "lookbackDays": ["14"],
        "useStorageApi": ["false"],
    }
    request_part = out["full"].split("#", 1)[0]
    for identifier in _CUSTOM_IDENTIFIERS:
      assert identifier not in request_part
      assert identifier in full.fragment
    assert "old-project-1" not in out["full"]

    minimal = urllib.parse.urlsplit(out["minimal"])
    assert minimal.query == ""
    assert urllib.parse.parse_qs(minimal.fragment, strict_parsing=True) == {
        "project": ["abcde-1"],
        "dataset": ["ds_1"],
        "table": ["tbl-1"],
    }

  def test_copied_setup_link_never_sends_the_configuration_to_the_server(self):
    """A loopback server records the request target a browser would send."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):

      def do_GET(self):  # pylint: disable=invalid-name
        seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

      def log_message(self, *args):
        del args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      page_url = f"http://127.0.0.1:{server.server_address[1]}/power-bi/"
      out = _run_node(
          r"""
const page = mountPage(data.href);
await fillForm(page, data.form);
await page.els["copy-link"].fire("click");
emit({ copied: page.copied, status: page.els["form-status"].textContent });
""",
          data={
              "href": page_url,
              "form": {
                  "table": "my-org-proj-99.prod_telemetry.agent_events",
                  "billing": "my-billing-proj-99",
                  "windowEnd": "2026-07-16",
                  "lookback": 14,
                  "storageApi": False,
              },
          },
          page=True,
      )
      assert len(out["copied"]) == 1
      copied = out["copied"][0]
      assert copied.startswith(page_url + "#")
      assert urllib.request.Request(copied).selector == "/power-bi/"

      # Bypass any proxy settings: the request must reach the loopback server.
      opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
      with opener.open(copied, timeout=10) as response:
        assert response.status == 200
        response.read()
    finally:
      server.shutdown()
      server.server_close()
      thread.join(timeout=10)

    assert seen == ["/power-bi/"]
    for identifier in _CUSTOM_IDENTIFIERS:
      assert identifier not in seen[0]
    assert "never send" in out["status"]

  def test_setup_link_round_trips_through_the_page_to_an_identical_zip(self):
    out = _run_node(
        r"""
const first = mountPage(data.href);
await fillForm(first, data.form);
await first.els["copy-link"].fire("click");
const copiedUrl = first.copied[0];

const second = mountPage(copiedUrl);
const hydrated = fields(second);
await second.els["download-pbip"].fire("click");
const pageZip = new Uint8Array(await second.blobs[0].arrayBuffer());
const direct = cfg.buildPkZip(
  cfg.buildCustomPbipBundle(bundle, data.config),
  "BQAA_Agent_Analytics",
);
emit({
  copiedUrl,
  hydrated,
  blobs: second.blobs.length,
  blobType: second.blobs[0].type,
  downloadName: second.anchors[0].download,
  pageZipSha: sha256(pageZip),
  directZipSha: sha256(direct),
  zipBytes: pageZip.length,
});
""",
        data={
            "href": "http://127.0.0.1:8123/power-bi/?stale=1#old",
            "config": _CUSTOM_CONFIG,
            "form": {
                "table": "my-org-proj-99.prod_telemetry.agent_events",
                "billing": "my-billing-proj-99",
                "windowEnd": "2026-07-16",
                "lookback": 14,
                "storageApi": False,
            },
        },
        page=True,
    )
    assert urllib.parse.urlsplit(out["copiedUrl"]).query == ""
    hydrated = out["hydrated"]
    assert hydrated["table"] == "my-org-proj-99.prod_telemetry.agent_events"
    assert hydrated["billing"] == "my-billing-proj-99"
    assert hydrated["windowEnd"] == "2026-07-16"
    assert hydrated["lookback"] == "14"
    assert hydrated["storageApi"] is False
    assert hydrated["downloadDisabled"] is False
    assert hydrated["statusKind"] == "ready"
    assert out["blobs"] == 1
    assert out["blobType"] == "application/zip"
    assert out["downloadName"] == (
        "BQAA_Agent_Analytics_my-org-proj-99_prod_telemetry_agent_events.zip"
    )
    assert out["zipBytes"] > 0
    assert out["pageZipSha"] == out["directZipSha"]

  def test_query_string_setup_links_are_not_read(self):
    """Old-style ?project=...&dataset=... links no longer configure the page."""
    out = _run_node(
        r"""
emit({
  legacy: fields(mountPage(data.legacy)),
  fragment: fields(mountPage(data.fragment)),
  tableId: fields(mountPage(data.tableId)),
  invalid: fields(mountPage(data.invalid)),
});
""",
        data={
            "legacy": (
                "http://127.0.0.1/power-bi/?project=my-org-proj-99"
                "&dataset=prod_telemetry&table=agent_events"
                "&billingProject=other-billing-1&windowEndDate=2026-07-16"
                "&lookbackDays=14&useStorageApi=false"
            ),
            "fragment": (
                "http://127.0.0.1/power-bi/#project=my-org-proj-99"
                "&dataset=prod_telemetry&table=agent_events"
                "&billingProject=other-billing-1&windowEndDate=2026-07-16"
                "&lookbackDays=14&useStorageApi=false"
            ),
            "tableId": (
                "http://127.0.0.1/power-bi/"
                "#tableId=my-org-proj-99.prod_telemetry.agent_events"
            ),
            "invalid": (
                "http://127.0.0.1/power-bi/#project=BAD_PROJECT"
                "&dataset=prod_telemetry&table=agent_events"
            ),
        },
        page=True,
    )
    legacy = out["legacy"]
    assert legacy["table"] == ""
    assert legacy["billing"] == ""
    assert legacy["windowEnd"] == "auto"
    assert legacy["lookback"] == "90"
    assert legacy["storageApi"] is True
    assert legacy["downloadDisabled"] is True

    # Control: the same settings in the fragment do configure the page.
    fragment = out["fragment"]
    assert fragment["table"] == "my-org-proj-99.prod_telemetry.agent_events"
    assert fragment["billing"] == "other-billing-1"
    assert fragment["windowEnd"] == "2026-07-16"
    assert fragment["lookback"] == "14"
    assert fragment["storageApi"] is False
    assert fragment["downloadDisabled"] is False

    assert out["tableId"]["table"] == (
        "my-org-proj-99.prod_telemetry.agent_events"
    )
    assert out["tableId"]["downloadDisabled"] is False
    # A hydrated link still goes through validation.
    assert out["invalid"]["statusKind"] == "error"
    assert out["invalid"]["downloadDisabled"] is True

  def test_docs_say_where_the_setup_link_keeps_its_settings(self):
    docs_dir = POWER_BI / "docs"
    index_text = " ".join(
        (docs_dir / "index.html").read_text(encoding="utf-8").split()
    )
    assert "after <code>#</code>" in index_text
    assert "browsers never send in HTTP requests to the host" in index_text
    assert "share copied links deliberately" in index_text
    assert "never leave your browser" not in index_text
    manual = " ".join(
        (POWER_BI / "USER_MANUAL.md").read_text(encoding="utf-8").split()
    )
    assert "Copy setup link" in manual
    assert "browsers never send to the server in HTTP requests" in manual
    assert "share copied links deliberately" in manual
    assert "http.server 8799" in manual
    readme = " ".join(
        (POWER_BI / "README.md").read_text(encoding="utf-8").split()
    )
    assert "Copy setup link" in readme
    assert "fragment" in readme
    assert "share copied links deliberately" in readme
    assert "http.server 8799" in readme


# ---------------------------------------------------------------------------
# CI workflow tests
# ---------------------------------------------------------------------------


class TestCIWorkflow:
  """Verify the CI workflow file."""

  def test_workflow_exists(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    assert path.exists()

  def test_workflow_has_apache_header(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    text = path.read_text()
    assert "Apache License" in text
    assert "Copyright 2026 Google LLC" in text

  def test_workflow_actions_pinned_by_sha(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    text = path.read_text()
    # Check that checkout and setup-python are pinned by SHA.
    assert "actions/checkout@" in text
    assert "actions/setup-python@" in text
    # Verify SHA pins (not version tags like @v4).
    checkout_match = re.search(r"actions/checkout@([0-9a-f]{40})", text)
    assert checkout_match, "checkout not pinned by SHA"
    python_match = re.search(r"actions/setup-python@([0-9a-f]{40})", text)
    assert python_match, "setup-python not pinned by SHA"

  def test_workflow_permissions_read_only(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    text = path.read_text()
    assert "permissions:" in text
    assert "contents: read" in text

  def test_workflow_triggers_on_correct_paths(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    text = path.read_text()
    assert "dashboards/power_bi/**" in text
    assert "dashboards/looker_studio/spec/**" in text
    assert "tests/test_power_bi_*.py" in text

  @staticmethod
  def _workflow_doc():
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    return yaml.safe_load(path.read_text())

  def test_workflow_runs_in_the_merge_queue(self):
    """`merge_group` is a trigger, so a merge queue runs this check."""
    doc = self._workflow_doc()
    # PyYAML (YAML 1.1) reads the bare key `on` as the boolean True.
    triggers = doc.get("on", doc.get(True))
    assert isinstance(triggers, dict), triggers
    assert "merge_group" in triggers, sorted(map(str, triggers))
    assert triggers["merge_group"] == {"types": ["checks_requested"]}
    assert "push" in triggers and "pull_request" in triggers

  @staticmethod
  def _install_requirements(run_text):
    """Quoted requirement specifiers of a `pip install` command."""
    assert "pip install" in run_text, run_text
    return re.findall(r'"([^"]+)"', run_text)

  @staticmethod
  def _is_exact_pin(requirement):
    return re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9]+(\.[0-9]+)*", requirement)

  def test_workflow_pins_python_dependencies_exactly(self):
    """Validation dependencies change only through a repository diff."""
    steps = self._workflow_doc()["jobs"]["power-bi-sync"]["steps"]
    installs = [s["run"] for s in steps if "pip install" in s.get("run", "")]
    assert len(installs) == 1, installs
    requirements = self._install_requirements(installs[0])
    assert [r.split("==")[0] for r in requirements] == [
        "pyyaml",
        "jsonschema",
        "pytest",
    ]
    assert all(self._is_exact_pin(r) for r in requirements), requirements

  @pytest.mark.parametrize(
      "requirement",
      [
          "pyyaml>=6.0",
          "jsonschema~=4.18",
          "pytest",
          "pytest==8.*",
          "pyyaml==6.0.2; python_version>'3'",
          "pytest===8.3.4",
      ],
  )
  def test_exact_pin_check_rejects_ranges(self, requirement):
    """The exact-pin check can fail: ranges, wildcards and markers are rejected."""
    assert not self._is_exact_pin(requirement)

  def test_workflow_install_line_rejects_open_ended_ranges(self):
    """The requirement parser sees the three specifiers of an unpinned line."""
    old = 'pip install "pyyaml>=6.0" "jsonschema>=4.18" "pytest>=7.0"'
    requirements = self._install_requirements(old)
    assert requirements == ["pyyaml>=6.0", "jsonschema>=4.18", "pytest>=7.0"]
    assert not any(self._is_exact_pin(r) for r in requirements)

  @pytest.mark.parametrize(
      "rel",
      [
          "dashboards/power_bi/spec/semantic_model.yaml",
          "dashboards/power_bi/spec/report_visuals.yaml",
          "dashboards/power_bi/spec/pbir_schemas.lock.json",
          ".github/workflows/power-bi-sync-check.yml",
      ],
  )
  def test_hand_written_inputs_pass_whitespace_hygiene(self, rel):
    """No trailing whitespace and exactly one newline at EOF (git diff --check)."""
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert text.endswith("\n"), f"{rel} must end with a newline"
    assert not text.endswith("\n\n"), f"{rel} has a blank line at EOF"
    bad = [
        number
        for number, line in enumerate(text.splitlines(), 1)
        if line != line.rstrip()
    ]
    assert not bad, f"{rel}: trailing whitespace on lines {bad}"

  @pytest.mark.parametrize(
      "text, ok",
      [
          ("a: 1\n", True),
          ("a: 1", False),
          ("a: 1\n\n", False),
          ("a: 1 \n", False),
      ],
  )
  def test_whitespace_hygiene_rules_can_fail(self, text, ok):
    """The EOF/whitespace rules reject a missing newline, a blank EOF line, or padding."""
    passes = (
        text.endswith("\n")
        and not text.endswith("\n\n")
        and all(line == line.rstrip() for line in text.splitlines())
    )
    assert passes is ok

  def test_workflow_no_vendor_names(self):
    path = ROOT / ".github" / "workflows" / "power-bi-sync-check.yml"
    text = path.read_text()
    for name in _FORBIDDEN_VENDOR_NAMES():
      assert name.lower() not in text.lower()

  def test_no_internal_review_or_vault_shorthand_tags(self):
    """Tracked Power BI files and tests must not contain internal shorthand IDs."""
    patterns = (
        re.compile(r"#6\d\d\b"),
        re.compile(r"#ugc-" + r"host-embed\b"),
        re.compile(r"\bR\d+-(?:F|P|NIT)\d*\b"),
    )
    candidates = list(POWER_BI.rglob("*")) + list(
        (ROOT / "tests").glob("test_power_bi_*.py")
    )
    for path in candidates:
      if not path.is_file() or path.suffix.lower() in (".png", ".ico", ".zip"):
        continue
      try:
        text = path.read_text(encoding="utf-8")
      except UnicodeDecodeError:
        continue
      for pat in patterns:
        match = pat.search(text)
        assert match is None, (
            f"{path.relative_to(ROOT)} contains internal shorthand tag "
            f"{match.group(0)!r}"
        )

  # -- GitHub Pages staging (looker-studio-pages.yml) -------------------------

  _PAGES_STAGE_STEP = (
      "Stage Power BI configurator and screenshots under /power-bi"
  )

  @classmethod
  def _pages_stage_script(cls):
    path = ROOT / ".github" / "workflows" / "looker-studio-pages.yml"
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    steps = jobs["deploy"]["steps"]
    stage = [s for s in steps if s.get("name") == cls._PAGES_STAGE_STEP]
    assert len(stage) == 1, [s.get("name") for s in steps]
    return stage[0]["run"]

  @pytest.mark.parametrize("site_has_screenshots", [True, False])
  def test_pages_staging_keeps_site_files_it_does_not_own(
      self, tmp_path, site_has_screenshots
  ):
    """Staging adds the Power BI page and images; the site's files survive."""
    import shutil

    site = tmp_path / "dashboards" / "looker_studio" / "docs"
    site.mkdir(parents=True)
    (site / "index.html").write_text("<p>site</p>\n", encoding="utf-8")
    keep = site / "screenshots" / "keep.txt"
    if site_has_screenshots:
      keep.parent.mkdir()
      keep.write_text("site asset\n", encoding="utf-8")
    stale = site / "power-bi" / "stale.txt"
    stale.parent.mkdir()
    stale.write_text("previous build\n", encoding="utf-8")
    pbi = tmp_path / "dashboards" / "power_bi"
    shutil.copytree(POWER_BI / "docs", pbi / "docs")
    shutil.copytree(POWER_BI / "screenshots", pbi / "screenshots")

    script = self._pages_stage_script()
    for _ in range(2):  # A re-run stages the same tree.
      proc = subprocess.run(
          ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
          cwd=tmp_path,
          capture_output=True,
          text=True,
          check=False,
      )
      assert proc.returncode == 0, proc.stderr

    assert (site / "index.html").read_text(encoding="utf-8") == "<p>site</p>\n"
    if site_has_screenshots:
      assert keep.read_text(encoding="utf-8") == "site asset\n"
    # The step owns /power-bi only, so a stale file there is replaced.
    assert not stale.exists()
    page = site / "power-bi"
    assert (page / "index.html").read_bytes() == (
        POWER_BI / "docs" / "index.html"
    ).read_bytes()
    # Every preview image the page references resolves on the staged site to
    # the same bytes it resolves to when dashboards/power_bi is served locally.
    refs = set()
    for name in ("index.html", "configurator.mjs"):
      refs.update(
          re.findall(
              r"[\"'](\.\./screenshots/[^\"']+)[\"']",
              (page / name).read_text(encoding="utf-8"),
          )
      )
    assert len(refs) == 8, sorted(refs)
    for ref in sorted(refs):
      staged = (page / ref).resolve()
      assert staged.is_relative_to(site.resolve()), ref
      local = (POWER_BI / "docs" / ref).resolve()
      assert staged.read_bytes() == local.read_bytes(), ref


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _FORBIDDEN_VENDOR_NAMES():
  """Names that must never appear in docs, code, or commits.

  Decoded at call time to avoid embedding literal vendor names in source.
  """
  encoded = bytes.fromhex(
      "636c6175646520616e7468726f706963206f707573"
      "206661626c6520736f6e6e65742067656d696e69"
      "2062617269756d20636172626f6e206172676f6e"
      "20687964726f67656e20676c6d207a756d616b69"
      "20666c617368206a6574736b69"
  )
  return encoded.decode("ascii").split()


def _load_manifest():
  path = LOOKER / "spec" / "chart_manifest.yaml"
  with open(path, "r", encoding="utf-8") as f:
    return yaml.safe_load(f)


def _load_product_contract():
  path = LOOKER / "spec" / "product_contract.yaml"
  with open(path, "r", encoding="utf-8") as f:
    return yaml.safe_load(f)


def _get_product_title(product, chart_id):
  charts = product.get("charts", {})
  if isinstance(charts, list):
    for c in charts:
      if c.get("id") == chart_id:
        return c.get("title")
  elif isinstance(charts, dict):
    info = charts.get(chart_id, {})
    return info.get("title")
  return None


def _collect_visual_names():
  """Collect all visual names from the generated report."""
  pages_dir = POWER_BI / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
  names = set()
  if not pages_dir.exists():
    return names
  for page_dir in pages_dir.iterdir():
    if not page_dir.is_dir():
      continue
    visuals_dir = page_dir / "visuals"
    if not visuals_dir.exists():
      continue
    for vdir in visuals_dir.iterdir():
      if not vdir.is_dir():
        continue
      vjson = vdir / "visual.json"
      if vjson.exists():
        vobj = json.loads(vjson.read_text())
        names.add(vobj.get("name", vdir.name))
  return names
