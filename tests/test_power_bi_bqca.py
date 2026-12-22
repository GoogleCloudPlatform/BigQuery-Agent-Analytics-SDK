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

"""Tests for the 7-page tool-free BQCA Power BI PBIP template."""

from __future__ import annotations

import datetime
import glob
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import typing
from unittest import mock
import urllib.parse
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
POWER_BI = ROOT / "dashboards" / "power_bi"
LOOKER = ROOT / "dashboards" / "looker_studio"
TOOLS = POWER_BI / "tools"
BQCA_EXPR_KEY = "BQAA_BQCA_Analytics.SemanticModel/definition/expressions.tmdl"


def _load_tool_module(name: str):
  mod_name = f"test_pbi_bqca_{name}"
  if mod_name in sys.modules:
    return sys.modules[mod_name]
  path = TOOLS / f"{name}.py"
  spec = importlib.util.spec_from_file_location(mod_name, path)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  sys.modules[mod_name] = mod
  spec.loader.exec_module(mod)
  return mod


def _node_binary() -> str:
  node_bin = shutil.which("node")
  if not node_bin:
    nvm_nodes = sorted(
        glob.glob(str(Path.home() / ".nvm/versions/node/*/bin/node"))
        + glob.glob("/usr/local/nvm/versions/node/*/bin/node")
    )
    if nvm_nodes:
      node_bin = nvm_nodes[-1]
  assert node_bin is not None, "node binary required for configurator.mjs tests"
  return node_bin


def _run_node_bqca(body: str, *, data=None):
  docs_dir = POWER_BI / "docs"
  prelude = f"""
import crypto from "node:crypto";
import fs from "node:fs";
import vm from "node:vm";

const cfg = await import({json.dumps((docs_dir / "configurator.mjs").as_uri())});

function loadBundle(path) {{
  const ctx = {{ window: {{}} }};
  vm.runInNewContext(fs.readFileSync(path, "utf8"), ctx);
  return ctx.window;
}}

const adkBundle = loadBundle({json.dumps(str(docs_dir / "pbip-bundle.js"))}).BQAA_PBIP_BUNDLE;
const bqcaBundle = loadBundle({json.dumps(str(docs_dir / "bqca-pbip-bundle.js"))}).BQAA_BQCA_PBIP_BUNDLE;
const data = {json.dumps(data)};
const sha256 = (bytes) => crypto.createHash("sha256").update(bytes).digest("hex");
const emit = (value) => process.stdout.write(JSON.stringify(value));

function makeEl(id, defaults = {{}}) {{
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const el = {{
    id,
    value: "",
    checked: false,
    disabled: false,
    hidden: false,
    placeholder: "",
    textContent: "",
    dataset: {{}},
    children,
    setAttribute(k, v) {{ attrs.set(k, String(v)); }},
    getAttribute(k) {{ return attrs.get(k) ?? null; }},
    removeAttribute(k) {{ attrs.delete(k); }},
    addEventListener(type, fn) {{
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    }},
    async fire(type) {{
      for (const fn of listeners.get(type) ?? []) await fn({{ target: el }});
    }},
    appendChild(child) {{ children.push(child); return child; }},
    querySelectorAll() {{ return children; }},
    click() {{}},
    remove() {{}},
    ...defaults,
  }};
  return el;
}}

function mountBqcaPage(href) {{
  const els = {{
    "configurator": makeEl("configurator"),
    "table-id": makeEl("table-id"),
    "billing-project": makeEl("billing-project"),
    "window-end-date": makeEl("window-end-date", {{ value: "auto" }}),
    "lookback-days": makeEl("lookback-days", {{ value: "90" }}),
    "use-storage-api": makeEl("use-storage-api", {{ checked: true }}),
    "bqca-table-hint": makeEl("bqca-table-hint", {{ hidden: true }}),
    "profile-adk": makeEl("profile-adk"),
    "profile-bqca": makeEl("profile-bqca"),
    "hero-eyebrow": makeEl("hero-eyebrow"),
    "facts-adk": makeEl("facts-adk"),
    "facts-bqca": makeEl("facts-bqca", {{ hidden: true }}),
    "card-intro-adk": makeEl("card-intro-adk"),
    "card-intro-bqca": makeEl("card-intro-bqca", {{ hidden: true }}),
    "preview-adk": makeEl("preview-adk"),
    "preview-bqca": makeEl("preview-bqca", {{ hidden: true }}),
    "bqca-page-tabs": makeEl("bqca-page-tabs"),
    "bqca-preview-caption": makeEl("bqca-preview-caption"),
    "bqca-page-grid": makeEl("bqca-page-grid"),
    "download-pbip": makeEl("download-pbip", {{ disabled: true }}),
    "copy-link": makeEl("copy-link"),
    "form-status": makeEl("form-status"),
    "cli-zip-cmd": makeEl("cli-zip-cmd"),
    "fabric-deploy-cmd": makeEl("fabric-deploy-cmd"),
    "step-pbip-file": makeEl("step-pbip-file", {{ textContent: "BQAA_Agent_Analytics.pbip" }}),
    "step-model-dir": makeEl("step-model-dir", {{ textContent: "BQAA_Agent_Analytics.SemanticModel/" }}),
    "step-report-dir": makeEl("step-report-dir", {{ textContent: "BQAA_Agent_Analytics.Report/" }}),
    "step-open-pbip-file": makeEl("step-open-pbip-file", {{ textContent: "BQAA_Agent_Analytics.pbip" }}),
    "table-id-error": makeEl("table-id-error"),
    "billing-project-error": makeEl("billing-project-error"),
    "window-end-date-error": makeEl("window-end-date-error"),
    "lookback-days-error": makeEl("lookback-days-error"),
  }};
  const page = {{ els, blobs: [], anchors: [], copied: [] }};
  const doc = {{
    getElementById: (id) => els[id] ?? null,
    createElement: (tag) => {{
      const node = makeEl(tag);
      if (tag === "a") {{
        node.click = () => page.anchors.push({{ href: node.href, download: node.download }});
      }}
      return node;
    }},
    body: {{ appendChild() {{}} }},
  }};
  const url = new URL(href);
  globalThis.window = {{
    BQAA_PBIP_BUNDLE: adkBundle,
    BQAA_BQCA_PBIP_BUNDLE: bqcaBundle,
  }};
  globalThis.location = {{ href: url.href, hash: url.hash, search: url.search }};
  URL.createObjectURL = (blob) => {{
    page.blobs.push(blob);
    return `blob:test/${{page.blobs.length}}`;
  }};
  URL.revokeObjectURL = () => {{}};
  Object.defineProperty(globalThis, "navigator", {{
    configurable: true,
    writable: true,
    value: {{ clipboard: {{ writeText: async (text) => page.copied.push(text) }} }},
  }});
  cfg.initPowerBIConfigurator(doc);
  return page;
}}
"""
  proc = subprocess.run(
      [_node_binary(), "--input-type=module", "-e", prelude + "\n" + body],
      capture_output=True,
      text=True,
      check=False,
      timeout=120,
  )
  assert proc.returncode == 0, f"Node script failed:\n{proc.stderr}"
  return json.loads(proc.stdout)


class TestBqcaContractAndDrift:
  """Verify BQCA contracts, generated files, and drift detection."""

  def test_bqca_contracts_load_and_exclude_tools(self):
    common = _load_tool_module("pbip_common")
    contracts = common.load_bqca_contracts(looker_root=LOOKER)
    assert contracts.product["profile"] == "bqca"
    assert len(contracts.product["pages"]) == 7
    assert len(contracts.manifest["components"]) == 34
    assert tuple(contracts.product["allowed_event_types"]) == (
        common.BQCA_ALLOWED_EVENT_TYPES
    )

  def test_generate_check_bqca_and_all_pass(self):
    for profile in ("bqca", "all"):
      proc = subprocess.run(
          [
              sys.executable,
              str(TOOLS / "generate_pbip.py"),
              "--check",
              "--profile",
              profile,
          ],
          cwd=str(ROOT),
          capture_output=True,
          text=True,
          check=False,
      )
      msg = f"--check --profile {profile} failed:\n{proc.stdout}\n{proc.stderr}"
      assert proc.returncode == 0, msg

  def test_bqca_drift_detected_on_modified_copy(self, tmp_path):
    gen_mod = _load_tool_module("generate_pbip")
    tmp_pbi = tmp_path / "power_bi"
    shutil.copytree(
        POWER_BI,
        tmp_pbi,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    assert gen_mod.check_generated_files(tmp_pbi, LOOKER, profile="bqca") == []
    target = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.SemanticModel"
        / "definition"
        / "model.tmdl"
    )
    target.write_text(
        target.read_text(encoding="utf-8") + "\n// drift\n",
        encoding="utf-8",
    )
    diffs = gen_mod.check_generated_files(tmp_pbi, LOOKER, profile="bqca")
    assert diffs and any("model.tmdl" in d for d in diffs)

  @pytest.mark.parametrize(
      "missing",
      ["bqca_semantic_model.yaml", "bqca_report_visuals.yaml"],
  )
  def test_missing_bqca_spec_fails_closed(self, tmp_path, missing):
    gen_mod = _load_tool_module("generate_pbip")
    tmp_pbi = tmp_path / "power_bi"
    shutil.copytree(POWER_BI / "spec", tmp_pbi / "spec")
    (tmp_pbi / "spec" / missing).unlink()
    assert gen_mod.check_generated_files(
        power_bi_root=tmp_pbi, profile="bqca"
    ) == [f"MISSING: spec/{missing}"]
    with pytest.raises(FileNotFoundError, match="Missing required spec"):
      gen_mod.generate_all(power_bi_root=tmp_pbi, profile="bqca")

  @pytest.mark.parametrize(
      "rel",
      [
          "dashboards/power_bi/spec/bqca_semantic_model.yaml",
          "dashboards/power_bi/spec/bqca_report_visuals.yaml",
      ],
  )
  def test_bqca_specs_pass_whitespace_hygiene(self, rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert text.endswith("\n") and not text.endswith("\n\n")
    bad = [
        num
        for num, line in enumerate(text.splitlines(), 1)
        if line != line.rstrip()
    ]
    assert not bad, f"{rel}: trailing whitespace on lines {bad}"


class TestBqcaSemanticModel:
  """Verify BQCA TMDL model, 41 columns, 45 measures, and SQL rendering."""

  def test_validate_bqca_tmdl_passes_and_catches_regressions(self, tmp_path):
    val_mod = _load_tool_module("validate_pbip")
    assert val_mod.validate_bqca_tmdl(power_bi_root=POWER_BI) == []

    tmp_model = tmp_path / "BQAA_BQCA_Analytics.SemanticModel"
    shutil.copytree(POWER_BI / "BQAA_BQCA_Analytics.SemanticModel", tmp_model)
    tmdl = tmp_model / "definition" / "tables" / "bqca_events_v1.tmdl"
    original = tmdl.read_text(encoding="utf-8")

    tmdl.write_text(
        original.replace("DISTINCTCOUNTNOBLANK(", "DISTINCTCOUNT(", 1),
        encoding="utf-8",
    )
    errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any("DISTINCTCOUNT(" in e for e in errors), errors

    tmdl.write_text(
        original.replace("<= _start - 1", "<= _start", 1),
        encoding="utf-8",
    )
    prior_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any("prior measure" in e for e in prior_errors), prior_errors

    tmdl.write_text(
        original.replace("<= _start - 1", "<= _start - 10", 1),
        encoding="utf-8",
    )
    prior_typo_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "prior measure" in e for e in prior_typo_errors
    ), prior_typo_errors

    tmdl.write_text(
        original.replace("TOPN(15,", "TOPN(10,", 1),
        encoding="utf-8",
    )
    top_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any("Top-N measure" in e for e in top_errors), top_errors

    bare_sig = "DISTINCTCOUNTNOBLANK('bqca_events_v1'[error_message])"
    tmdl.write_text(
        original.replace(f"COALESCE({bare_sig}, 0)", bare_sig, 1),
        encoding="utf-8",
    )
    count_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any("count card measure" in e for e in count_errors), count_errors

    tmdl.write_text(
        original.replace(
            "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[data_agent_id]),"
            " 0)",
            "COALESCE(COUNTA('bqca_events_v1'[data_agent_id]), 0)",
            1,
        ),
        encoding="utf-8",
    )
    swap_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "count card measure 'Active Data Agents'" in e for e in swap_errors
    ), swap_errors

    tmdl.write_text(
        original.replace(
            "DISTINCTCOUNTNOBLANK('bqca_events_v1'[invocation_id])",
            "COUNTA('bqca_events_v1'[invocation_id])",
            1,
        ),
        encoding="utf-8",
    )
    turns_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "base measure 'Total Turns'" in e for e in turns_errors
    ), turns_errors

    tmdl.write_text(
        original.replace(
            "SUM('bqca_events_v1'[input_tokens])",
            "SUM('bqca_events_v1'[output_tokens])",
            1,
        ),
        encoding="utf-8",
    )
    tok_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "base measure 'Input Tokens'" in e for e in tok_errors
    ), tok_errors

    tmdl.write_text(
        original.replace(
            "COALESCE([Total Turns], 0)",
            "COALESCE([Active Data Agents], 0)",
            1,
        ),
        encoding="utf-8",
    )
    wrap_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "KPI wrapper measure 'KPI Total Turns'" in e for e in wrap_errors
    ), wrap_errors

    tmdl.write_text(
        original.replace(
            "VAR _days = INT(_end - _start) + 1",
            "VAR _days = INT(_end - _start)",
            1,
        ),
        encoding="utf-8",
    )
    span_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any("prior measure" in e for e in span_errors), span_errors

    for bad_span in (
        "VAR _days = INT(_end - _start) + 1 + 1",
        "VAR _days = INT(_end - _start) + 1.5",
    ):
      tmdl.write_text(
          original.replace("VAR _days = INT(_end - _start) + 1", bad_span, 1),
          encoding="utf-8",
      )
      extra_span_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
      assert any("prior measure" in e for e in extra_span_errs), extra_span_errs

    for bad_bound in ("<= _start - 1 - 1", "<= _start - 1.5"):
      tmdl.write_text(
          original.replace("<= _start - 1", bad_bound, 1),
          encoding="utf-8",
      )
      extra_bound_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
      assert any(
          "prior measure" in e for e in extra_bound_errs
      ), extra_bound_errs

    tmdl.write_text(
        original.replace(
            "CALCULATE(COALESCE([Total Turns], 0),",
            "CALCULATE(COALESCE([LLM Responses], 0),",
            1,
        ),
        encoding="utf-8",
    )
    prior_base_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "prior measure 'KPI Total Turns Prior'" in e for e in prior_base_errs
    ), prior_base_errs

    tmdl.write_text(
        original.replace(
            "VAR _prev = [KPI Total Turns Prior]",
            "VAR _prev = [KPI LLM Responses Prior]",
            1,
        ),
        encoding="utf-8",
    )
    chg_base_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "KPI change measure 'KPI Total Turns Change %'" in e
        for e in chg_base_errs
    ), chg_base_errs

    tmdl.write_text(original, encoding="utf-8")
    rel_path = tmp_model / "definition" / "relationships.tmdl"
    rel_orig = rel_path.read_text(encoding="utf-8")

    rel_path.write_text(rel_orig + "\tisActive: true\n", encoding="utf-8")
    assert val_mod.validate_bqca_tmdl(power_bi_root=tmp_path) == []

    rel_path.write_text("", encoding="utf-8")
    empty_rel_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "BQCA relationships.tmdl" in e for e in empty_rel_errors
    ), empty_rel_errors

    rel_path.write_text(
        rel_orig.replace(
            "fromColumn: bqca_events_v1.event_date",
            "fromColumn: bqca_events_v1.timestamp",
        ),
        encoding="utf-8",
    )
    wrong_rel_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "BQCA relationships.tmdl" in e for e in wrong_rel_errors
    ), wrong_rel_errors

    for bad_active in (
        "false",
        "flase",
        "invalid",
        "yes",
        "0",
        "True",
        "false  # comment",
        "",
    ):
      rel_path.write_text(
          rel_orig + f"\tisActive: {bad_active}\n",
          encoding="utf-8",
      )
      bad_active_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
      assert any("BQCA relationships.tmdl" in e for e in bad_active_errs), (
          bad_active,
          bad_active_errs,
      )
      if bad_active != "false":
        assert any("invalid isActive value" in e for e in bad_active_errs), (
            bad_active,
            bad_active_errs,
        )

    # Case-variant isActive keys, duplicate keys, missing colons, and extra
    # tab-indented relationship properties all fail closed.
    for variant_key in ("IsActive", "ISACTIVE", "isactive"):
      rel_path.write_text(
          rel_orig + f"\t{variant_key}: false\n", encoding="utf-8"
      )
      var_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
      assert any("expected active relationship" in e for e in var_errs), (
          variant_key,
          var_errs,
      )

    rel_path.write_text(
        rel_orig + "\tisActive: false\n\tisActive: true\n",
        encoding="utf-8",
    )
    dup_active_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "duplicate property 'isActive'" in e for e in dup_active_errs
    ), dup_active_errs

    rel_path.write_text(rel_orig + "\tisActive false\n", encoding="utf-8")
    malformed_prop_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "malformed relationship property" in e for e in malformed_prop_errs
    ), malformed_prop_errs

    rel_path.write_text(
        rel_orig + "\t// comment inside relationship\n", encoding="utf-8"
    )
    assert val_mod.validate_bqca_tmdl(power_bi_root=tmp_path) == []

    rel_path.write_text(rel_orig + "\t/ stray single slash\n", encoding="utf-8")
    slash_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "malformed relationship property" in e for e in slash_errs
    ), slash_errs

    # Unindented properties/stray lines (column 1 or before any relationship)
    # must fail instead of silently ending the block.
    rel_path.write_text(rel_orig + "isActive: false\n", encoding="utf-8")
    unindented_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "unexpected relationship line 'isActive: false'" in e
        for e in unindented_errs
    ), unindented_errs

    rel_path.write_text(
        rel_orig + "/ unindented slash\n\tbad_prop_no_colon\n",
        encoding="utf-8",
    )
    unindented_slash_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "unexpected relationship line '/ unindented slash'" in e
        for e in unindented_slash_errs
    ), unindented_slash_errs
    assert any(
        "malformed relationship property 'bad_prop_no_colon'" in e
        for e in unindented_slash_errs
    ), unindented_slash_errs

    rel_path.write_text("strayHeader\n" + rel_orig, encoding="utf-8")
    top_stray_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "unexpected relationship line 'strayHeader'" in e
        for e in top_stray_errs
    ), top_stray_errs

    rel_path.write_text("orphanLine\n", encoding="utf-8")
    stray_only_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "unexpected relationship line 'orphanLine'" in e
        for e in stray_only_errs
    ), stray_only_errs
    assert any("found []" in e for e in stray_only_errs), stray_only_errs

    rel_path.write_text(
        rel_orig + "\tcrossFilteringBehavior: bothDirections\n",
        encoding="utf-8",
    )
    extra_prop_errs = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "unexpected property 'crossFilteringBehavior'" in e
        for e in extra_prop_errs
    ), extra_prop_errs

    rel_path.unlink()
    missing_rel_errors = val_mod.validate_bqca_tmdl(power_bi_root=tmp_path)
    assert any(
        "BQCA model missing relationships.tmdl" in e for e in missing_rel_errors
    ), missing_rel_errors

  def test_bqca_model_spec_rejects_missing_or_wrong_relationships(self):
    pbip_model = _load_tool_module("pbip_model")
    common = _load_tool_module("pbip_common")

    contracts = common.load_bqca_contracts(looker_root=LOOKER)
    spec_path = POWER_BI / "spec" / "bqca_semantic_model.yaml"
    base_spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))

    # Explicit boolean is_active: true is accepted cleanly.
    explicit_active_rel = {
        "from_table": "bqca_events_v1",
        "from_column": "event_date",
        "to_table": "Date",
        "to_column": "Date",
        "is_active": True,
    }
    explicit_spec = {**base_spec, "relationships": [explicit_active_rel]}
    assert "definition/relationships.tmdl" in pbip_model.build_bqca_model(
        contracts, explicit_spec
    )

    empty_spec = {**base_spec, "relationships": []}
    with pytest.raises(ValueError, match="BQCA relationships mismatch"):
      pbip_model.build_bqca_model(contracts, empty_spec)

    bad_rel_item = {
        "from_table": "bqca_events_v1",
        "from_column": "timestamp",
        "to_table": "Date",
        "to_column": "Date",
    }
    bad_spec = {**base_spec, "relationships": [bad_rel_item]}
    with pytest.raises(ValueError, match="BQCA relationships mismatch"):
      pbip_model.build_bqca_model(contracts, bad_spec)

    for bad_val in (False, 1, "true", None):
      bad_active_rel = {**explicit_active_rel, "is_active": bad_val}
      bad_active_spec = {**base_spec, "relationships": [bad_active_rel]}
      with pytest.raises(ValueError, match="BQCA relationships mismatch"):
        pbip_model.build_bqca_model(contracts, bad_active_spec)

    extra_key_rel = {**explicit_active_rel, "extra": True}
    extra_key_spec = {**base_spec, "relationships": [extra_key_rel]}
    with pytest.raises(ValueError, match="BQCA relationships mismatch"):
      pbip_model.build_bqca_model(contracts, extra_key_spec)

  def test_bqca_sql_parts_fails_closed_on_extra_where_predicate(self):
    pbip_model = _load_tool_module("pbip_model")
    common = _load_tool_module("pbip_common")
    contracts = common.load_bqca_contracts(looker_root=LOOKER)
    mutated_sql = contracts.events_template.replace(
        "    AND event_type IN (",
        "    AND status != 'IGNORED'\n    AND event_type IN (",
        1,
    )
    bad_contracts = mock.MagicMock(events_template=mutated_sql)
    with pytest.raises(ValueError, match="Unexpected SQL between FROM"):
      pbip_model.bqca_events_sql_parts(bad_contracts)

  def test_bqca_config_preamble_matches_adk_verbatim(self):
    adk_path = (
        POWER_BI
        / "BQAA_Agent_Analytics.SemanticModel"
        / "definition"
        / "expressions.tmdl"
    )
    adk_lines = adk_path.read_text(encoding="utf-8").splitlines()
    bqca_path = POWER_BI / BQCA_EXPR_KEY
    bqca_lines = bqca_path.read_text(encoding="utf-8").splitlines()

    def _preamble(lines: list[str]) -> list[str]:
      start = lines.index("\t\tlet")
      end = next(
          idx
          for idx, line in enumerate(lines)
          if line.startswith("\t\t\tDateLit =")
      )
      return lines[start : end + 1]

    assert _preamble(bqca_lines) == _preamble(adk_lines)

  def test_bqca_sql_rendering_matches_expressions_tmdl_and_cli(self):
    pbip_model = _load_tool_module("pbip_model")
    val_mod = _load_tool_module("validate_pbip")
    load_start = datetime.date(2026, 4, 12)
    anchor = datetime.date(2026, 10, 8)
    sql = pbip_model.render_bqca_events_sql(
        "my-proj-123",
        "my_bqca_ds",
        "bqca_prompt_response_logs",
        load_start=load_start,
        anchor=anchor,
    )
    assert "WITH trace_resolved AS (" in sql
    assert "FROM `my-proj-123.my_bqca_ds.bqca_prompt_response_logs`" in sql
    assert "DATE '2026-04-12'" in sql
    assert "DATE '2026-10-08'" in sql
    assert "@DS_START_DATE" not in sql
    assert "@DS_END_DATE" not in sql
    assert ";" not in sql and "#" not in sql
    in_match = re.search(r"\bAND\s+event_type\s+IN\s*\(([^)]+)\)", sql)
    assert in_match is not None, "event_type IN (...) tuple missing from SQL"
    actual_evts = tuple(re.findall(r"'([^']+)'", in_match.group(1)))
    assert actual_evts == (
        "INVOCATION_STARTING",
        "USER_MESSAGE_RECEIVED",
        "AGENT_RESPONSE",
        "INVOCATION_COMPLETED",
        "LLM_RESPONSE",
        "EMBEDDING_SUGGESTION",
        "INVOCATION_ERROR",
        "AGENT_ERROR",
        "LLM_ERROR",
    )

    expr_text = (POWER_BI / BQCA_EXPR_KEY).read_text(encoding="utf-8")
    assert 'expression BQAA_TableId = "sentinelbqaaevents" meta' in expr_text
    expected_events_sql_line = (
        '\t\t\tEventsSql = Text.Combine(EventsPrefixLines & {"  FROM " &'
        " TableRef, "
        '"  WHERE timestamp >= TIMESTAMP(" & DateLit(LoadStart) & ", \'UTC\')",'
        ' "    AND timestamp < TIMESTAMP(DATE_ADD(" & DateLit(Anchor) &'
        ' ", INTERVAL 1 DAY), \'UTC\')"} & EventsSuffixLines, "#(lf)")'
    )
    assert expected_events_sql_line in expr_text.splitlines()

    prefix_match = re.search(r"\bEventsPrefixLines\s*=\s*\{", expr_text)
    suffix_match = re.search(r"\bEventsSuffixLines\s*=\s*\{", expr_text)
    events_sql_match = re.search(
        r"EventsSql = Text\.Combine\(EventsPrefixLines & \{(.*?)\} &"
        r' EventsSuffixLines, "#\(lf\)"\)',
        expr_text,
    )
    assert prefix_match and suffix_match and events_sql_match
    prefix_lits, p_err = val_mod._m_string_list(expr_text, prefix_match.end())
    suffix_lits, s_err = val_mod._m_string_list(expr_text, suffix_match.end())
    assert p_err is None and s_err is None

    table_ref = "`my-proj-123.my_bqca_ds.bqca_prompt_response_logs`"
    m_env = {
        "TableRef": table_ref,
        "DateLit(LoadStart)": "DATE '2026-04-12'",
        "DateLit(Anchor)": "DATE '2026-10-08'",
    }
    raw_items: list[str] = []
    buf: list[str] = []
    in_str = False
    for ch in events_sql_match.group(1):
      if ch == '"':
        in_str = not in_str
      if ch == "," and not in_str:
        raw_items.append("".join(buf).strip())
        buf = []
      else:
        buf.append(ch)
    if buf:
      raw_items.append("".join(buf).strip())

    middle_lines = []
    for raw_item in raw_items:
      parts = [p.strip() for p in raw_item.split("&")]
      evaluated = []
      for part in parts:
        if part in m_env:
          evaluated.append(m_env[part])
        else:
          assert part.startswith('"') and part.endswith('"'), part
          evaluated.append(part[1:-1].replace('""', '"'))
      middle_lines.append("".join(evaluated))

    reconstructed = "\n".join(prefix_lits + middle_lines + suffix_lits)
    assert reconstructed == sql

    proc = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "generate_pbip.py"),
            "--print-sql",
            "--profile",
            "bqca",
            "--project",
            "my-proj-123",
            "--dataset",
            "my_bqca_ds",
            "--window-end",
            "2026-10-08",
            "--lookback-days",
            "90",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == sql.strip()

  def test_bqca_events_partition_normalizes_timestamp_and_event_hour_utc(self):
    tmdl = (
        POWER_BI
        / "BQAA_BQCA_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "bqca_events_v1.tmdl"
    ).read_text(encoding="utf-8")
    for col in ("timestamp", "event_hour"):
      expected = (
          f'{{"{col}", each if _ is datetimezone then '
          "DateTimeZone.RemoveZone(DateTimeZone.ToUtc(_)) else _, "
          "type datetime}"
      )
      assert expected in tmdl

  def test_bqca_dax_prior_bounds_and_top_n_pins(self):
    val_mod = _load_tool_module("validate_pbip")
    tmdl = (
        POWER_BI
        / "BQAA_BQCA_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "bqca_events_v1.tmdl"
    ).read_text(encoding="utf-8")
    by_name = {m["name"]: m["dax"] for m in val_mod._parse_tmdl_measures(tmdl)}

    def _eval_prior_window_from_dax(
        dax_expr: str, start: datetime.date, end: datetime.date
    ) -> tuple[int, datetime.date, datetime.date]:
      span_m = re.search(
          r"VAR\s+_days\s*=\s*INT\(_end\s*-\s*_start\)(.*?)\bRETURN\b",
          dax_expr,
      )
      assert span_m is not None, dax_expr
      offset_tokens = re.findall(r"[+-]\s*[0-9]+(?:\.[0-9]+)?", span_m.group(1))
      span_remainder = re.sub(
          r"[+-]\s*[0-9]+(?:\.[0-9]+)?", "", span_m.group(1)
      ).strip()
      assert span_remainder == "", span_m.group(1)
      span_offset = sum(float(tok.replace(" ", "")) for tok in offset_tokens)
      bound_m = re.search(
          r"'Date'\[Date\]\s*>=\s*_start\s*-\s*_days\s*&&\s*"
          r"'Date'\[Date\]\s*<=\s*_start(.*?)(?:\)|$)",
          dax_expr,
      )
      assert bound_m is not None, dax_expr
      bound_tokens = re.findall(r"[+-]\s*[0-9]+(?:\.[0-9]+)?", bound_m.group(1))
      bound_offset = sum(float(tok.replace(" ", "")) for tok in bound_tokens)
      days = (end - start).days + span_offset
      prev_start = start - datetime.timedelta(days=days)
      prev_end = start + datetime.timedelta(days=bound_offset)
      return int(days), prev_start, prev_end

    interval_cases = [
        (
            datetime.date(2026, 10, 8),
            datetime.date(2026, 10, 8),
            1,
            datetime.date(2026, 10, 7),
            datetime.date(2026, 10, 7),
        ),
        (
            datetime.date(2026, 7, 11),
            datetime.date(2026, 10, 8),
            90,
            datetime.date(2026, 4, 12),
            datetime.date(2026, 7, 10),
        ),
    ]
    expected_kpi_names = set(val_mod.BQCA_KPI_SCORECARDS.values())
    assert len(expected_kpi_names) == 6
    expected_prior_names = {f"{name} Prior" for name in expected_kpi_names}
    expected_change_names = {f"{name} Change %" for name in expected_kpi_names}
    assert set(val_mod.BQCA_KPI_PRIOR_MEASURES) == expected_prior_names
    assert set(val_mod.BQCA_KPI_PRIOR_DAX) == expected_prior_names
    assert set(val_mod.BQCA_KPI_CHANGE_DAX) == expected_change_names
    assert set(val_mod.BQCA_KPI_WRAPPER_MEASURES) == expected_kpi_names

    for prior_name in sorted(expected_prior_names):
      dax = by_name[prior_name]
      assert "REMOVEFILTERS('Date')" in dax, prior_name
      assert val_mod.BQCA_KPI_PRIOR_SPAN_RE.search(dax), prior_name
      assert val_mod.BQCA_KPI_PRIOR_WINDOW_RE.search(dax), prior_name
      assert dax == val_mod.BQCA_KPI_PRIOR_DAX[prior_name], prior_name
      for (
          start,
          end,
          expected_days,
          exp_prev_start,
          exp_prev_end,
      ) in interval_cases:
        days, prev_start, prev_end = _eval_prior_window_from_dax(
            dax, start, end
        )
        assert days == expected_days, prior_name
        assert prev_start == exp_prev_start, prior_name
        assert prev_end == exp_prev_end, prior_name
        assert (prev_end - prev_start).days + 1 == days, prior_name
        assert prev_end < start, prior_name

    # Directly pin span and window regex end-anchors against trailing terms.
    base_prior = by_name["KPI Total Turns Prior"]
    for bad_span_dax in (
        base_prior.replace(
            "INT(_end - _start) + 1", "INT(_end - _start) + 1 + 1"
        ),
        base_prior.replace(
            "INT(_end - _start) + 1", "INT(_end - _start) + 1.5"
        ),
    ):
      assert val_mod.BQCA_KPI_PRIOR_SPAN_RE.search(bad_span_dax) is None
    for bad_win_dax in (
        base_prior.replace("<= _start - 1", "<= _start - 1 - 1"),
        base_prior.replace("<= _start - 1", "<= _start - 1.5"),
    ):
      assert val_mod.BQCA_KPI_PRIOR_WINDOW_RE.search(bad_win_dax) is None

    # Prove the parsed-DAX evaluator detects a mutated + 1 + 1 prior span.
    mutated_prior = base_prior.replace(
        "INT(_end - _start) + 1", "INT(_end - _start) + 1 + 1", 1
    )
    mut_days, _, _ = _eval_prior_window_from_dax(
        mutated_prior,
        datetime.date(2026, 10, 8),
        datetime.date(2026, 10, 8),
    )
    assert mut_days == 2

    for chg_name in sorted(expected_change_names):
      assert (
          by_name[chg_name] == val_mod.BQCA_KPI_CHANGE_DAX[chg_name]
      ), chg_name

    for top_name, top_n in val_mod.BQCA_TOP_N_CHART_MEASURES.items():
      dax = by_name[top_name]
      assert f"TOPN({top_n}," in dax, top_name
      assert "KEEPFILTERS(_top)" in dax, top_name
    for count_name, expected_dax in val_mod.BQCA_COUNT_CARD_MEASURES.items():
      assert by_name[count_name] == expected_dax, count_name
    for base_name, expected_dax in val_mod.BQCA_BASE_MEASURES.items():
      assert by_name[base_name] == expected_dax, base_name
    for wrap_name in sorted(expected_kpi_names):
      assert (
          by_name[wrap_name] == val_mod.BQCA_KPI_WRAPPER_MEASURES[wrap_name]
      ), wrap_name
    models_dax = by_name["Top 15 Models by Tokens"]
    reasons_dax = by_name["Top 15 Suggestion Reasons"]
    assert "NOT ISBLANK('bqca_events_v1'[model_version])" not in models_dax
    assert (
        "NOT ISBLANK('bqca_events_v1'[embedding_suggestion_reason])"
        not in reasons_dax
    )
    assert 'then "unknown" else [model_version]' in tmdl
    assert 'then "unknown" else [embedding_suggestion_reason]' in tmdl


class TestBqcaReportParity:
  """Verify 7-page tool-free BQCA report structure, visuals, and schemas."""

  def test_validate_bqca_parity_passes_and_catches_overlap(self, tmp_path):
    val_mod = _load_tool_module("validate_pbip")
    assert val_mod.validate_bqca_parity(power_bi_root=POWER_BI) == []

    tmp_pbi = tmp_path / "power_bi"
    shutil.copytree(
        POWER_BI,
        tmp_pbi,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    vpath = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "errors"
        / "visuals"
        / "kpi_distinct_errors"
        / "visual.json"
    )
    vobj = json.loads(vpath.read_text(encoding="utf-8"))
    vobj["position"]["x"] = 16
    vpath.write_text(json.dumps(vobj, indent=2) + "\n", encoding="utf-8")
    errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any("BQCA overlap on page 'errors'" in e for e in errors), errors

    card_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "token-consumption"
        / "visuals"
        / "kpi_input_tokens"
        / "visual.json"
    )
    card_text = card_path.read_text(encoding="utf-8")
    card_path.write_text(
        card_text.replace("Input Tokens", "Output Tokens"),
        encoding="utf-8",
    )
    card_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA card 'kpi_input_tokens' binds" in e for e in card_errors
    ), card_errors

    dt_page_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "prompt-details"
        / "page.json"
    )
    dt_obj = json.loads(dt_page_path.read_text(encoding="utf-8"))
    dt_obj["pageBinding"].pop("acceptsFilterContext", None)
    dt_obj.pop("visualInteractions", None)
    dt_page_path.write_text(
        json.dumps(dt_obj, indent=2) + "\n", encoding="utf-8"
    )
    dt_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any("acceptsFilterContext" in e for e in dt_errors), dt_errors
    assert any("NoFilter interaction" in e for e in dt_errors), dt_errors

    chart_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "token-consumption"
        / "visuals"
        / "chart_tokens_by_agent"
        / "visual.json"
    )
    chart_text = chart_path.read_text(encoding="utf-8")
    chart_path.write_text(
        chart_text.replace(
            "Top 15 Data Agents by Tokens", "Top 15 Data Agents by Turns"
        ),
        encoding="utf-8",
    )
    chart_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA chart 'chart_tokens_by_agent' binds" in e for e in chart_errors
    ), chart_errors

    chart_path.write_text(
        chart_text.replace('"data_agent_id"', '"persona"'),
        encoding="utf-8",
    )
    cat_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA chart 'chart_tokens_by_agent' categories" in e for e in cat_errors
    ), cat_errors

    chart_path.write_text(
        chart_text.replace(
            '"Entity": "bqca_events_v1"', '"Entity": "events_v1"'
        ),
        encoding="utf-8",
    )
    chart_ent_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA chart 'chart_tokens_by_agent' binds" in e
        for e in chart_ent_errors
    ), chart_ent_errors

    card_path.write_text(
        card_text.replace(
            '"Entity": "bqca_events_v1"', '"Entity": "events_v1"'
        ),
        encoding="utf-8",
    )
    card_ent_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA card 'kpi_input_tokens' binds" in e for e in card_ent_errors
    ), card_ent_errors

    insp_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "prompt-response-sql-inspector"
        / "visuals"
        / "tbl_prompt_response_sql"
        / "visual.json"
    )
    insp_text = insp_path.read_text(encoding="utf-8")
    insp_path.write_text(
        insp_text.replace(
            '"Entity": "bqca_events_v1"', '"Entity": "events_v1"', 1
        ),
        encoding="utf-8",
    )
    insp_ent_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "tbl_prompt_response_sql' columns" in e for e in insp_ent_errors
    ), insp_ent_errors

    errors_page_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "errors"
        / "page.json"
    )
    errors_page = json.loads(errors_page_path.read_text(encoding="utf-8"))
    errors_page["filterConfig"]["filters"][0]["field"]["Column"][
        "Property"
    ] = "persona"
    errors_page_path.write_text(
        json.dumps(errors_page, indent=2) + "\n", encoding="utf-8"
    )
    vis_target_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "must have exactly 1 page filter targeting" in e
        for e in vis_target_errors
    ), vis_target_errors

    tok_page_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "token-consumption"
        / "page.json"
    )
    tok_page_obj = json.loads(tok_page_path.read_text(encoding="utf-8"))
    errors_page["filterConfig"]["filters"][0]["field"]["Column"][
        "Property"
    ] = "model_version"
    errors_page["filterConfig"]["filters"][0]["name"] = tok_page_obj[
        "filterConfig"
    ]["filters"][0]["name"]
    errors_page_path.write_text(
        json.dumps(errors_page, indent=2) + "\n", encoding="utf-8"
    )
    dup_name_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "duplicate filter container name" in e for e in dup_name_errors
    ), dup_name_errors

    bad_model_filter = {
        "name": "bqaa-bad-model",
        "field": {
            "Column": {
                "Expression": {"SourceRef": {"Entity": "bqca_events_v1"}},
                "Property": "model_version",
            }
        },
        "type": "Categorical",
        "howCreated": "User",
    }
    dt_obj["filterConfig"]["filters"].append(bad_model_filter)
    dt_obj["pageBinding"]["parameters"][0]["boundFilter"] = "missing-filter"
    dt_page_path.write_text(
        json.dumps(dt_obj, indent=2) + "\n", encoding="utf-8"
    )
    dt_model_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "must not include a model_version filter" in e for e in dt_model_errors
    ), dt_model_errors
    assert any(
        "boundFilter 'missing-filter' missing" in e for e in dt_model_errors
    ), dt_model_errors

    report_path = (
        tmp_pbi / "BQAA_BQCA_Analytics.Report" / "definition" / "report.json"
    )
    report_text = report_path.read_text(encoding="utf-8")
    report_path.write_text(
        report_text.replace("'Current'", "'Prior'"),
        encoding="utf-8",
    )
    win_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA report window filter values" in e for e in win_errors
    ), win_errors

    report_obj = json.loads(report_text)
    report_obj["filterConfig"]["filters"][0]["field"]["Column"][
        "Property"
    ] = "Date"
    win_where = report_obj["filterConfig"]["filters"][0]["filter"]["Where"][0]
    win_where["Condition"]["In"]["Expressions"][0]["Column"][
        "Property"
    ] = "Date"
    report_obj["filterConfig"]["filters"].append(bad_model_filter)
    report_path.write_text(
        json.dumps(report_obj, indent=2) + "\n", encoding="utf-8"
    )
    rep_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA report filter 'bqaa-report-window' targets" in e
        for e in rep_errors
    ), rep_errors
    assert any(
        "BQCA report window predicate targets" in e for e in rep_errors
    ), rep_errors
    assert any(
        "must not include report-level model_version filter" in e
        for e in rep_errors
    ), rep_errors

  def test_validate_bqca_parity_empty_root_and_dedup_schema_skip(
      self, tmp_path
  ):
    val_mod = _load_tool_module("validate_pbip")
    empty_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_path)
    assert empty_errors and any(
        "BQCA report pages directory missing" in e for e in empty_errors
    ), empty_errors

    run_errors = val_mod.run_validation(
        schemas_dir=None, skip_schemas=False, profile="all"
    )
    skip_msg = "Schema validation skipped (no --schemas-dir provided)"
    assert run_errors.count(skip_msg) == 1, run_errors

  def test_validate_bqca_parity_catches_contract_nulls_and_unlisted_chart(
      self, tmp_path
  ):
    val_mod = _load_tool_module("validate_pbip")
    assert val_mod._field_entity_prop(
        {"Column": {"Expression": None, "Property": "x"}}, "Column"
    ) == (None, "x")
    assert val_mod._field_entity_prop(
        {"Column": {"Expression": {"SourceRef": None}, "Property": "x"}},
        "Column",
    ) == (None, "x")

    tmp_pbi = tmp_path / "power_bi"
    shutil.copytree(
        POWER_BI,
        tmp_pbi,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    # Contract scorecard field & aggregation cross-check catches wrong column
    # or wrong aggregation in bqca_events_v1.tmdl.
    tmdl_path = (
        tmp_pbi
        / "BQAA_BQCA_Analytics.SemanticModel"
        / "definition"
        / "tables"
        / "bqca_events_v1.tmdl"
    )
    tmdl_orig = tmdl_path.read_text(encoding="utf-8")
    tmdl_path.write_text(
        tmdl_orig.replace(
            "SUM('bqca_events_v1'[input_tokens])",
            "SUM('bqca_events_v1'[output_tokens])",
            1,
        ).replace(
            "DISTINCTCOUNTNOBLANK('bqca_events_v1'[invocation_id])",
            "COUNTA('bqca_events_v1'[invocation_id])",
            1,
        ),
        encoding="utf-8",
    )
    contract_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA scorecard 'kpi_input_tokens'" in e for e in contract_errors
    ), contract_errors
    assert any(
        "BQCA scorecard 'kpi_total_sessions'" in e for e in contract_errors
    ), contract_errors
    tmdl_path.write_text(tmdl_orig, encoding="utf-8")

    # Explicit JSON nulls inside bqaa-report-window produce clean validation
    # errors rather than AttributeError/TypeError.
    report_path = (
        tmp_pbi / "BQAA_BQCA_Analytics.Report" / "definition" / "report.json"
    )
    report_orig = report_path.read_text(encoding="utf-8")
    report_obj = json.loads(report_orig)
    win_filter = next(
        f
        for f in report_obj["filterConfig"]["filters"]
        if f.get("name") == "bqaa-report-window"
    )
    win_filter["filter"] = {
        "From": [None, {"Name": "d", "Entity": "Date"}],
        "Where": [
            None,
            {"Condition": None},
            {
                "Condition": {
                    "In": {
                        "Expressions": [
                            None,
                            {"Column": {"Expression": None, "Property": "x"}},
                        ],
                        "Values": [None, [None, {"Literal": None}]],
                    }
                }
            },
        ],
    }
    report_path.write_text(
        json.dumps(report_obj, indent=2) + "\n", encoding="utf-8"
    )
    null_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA report window predicate targets" in e for e in null_errors
    ), null_errors
    assert any(
        "BQCA report window filter values" in e for e in null_errors
    ), null_errors

    # Mixed / extra non-literal In.Values entries alongside 'Current' fail.
    mixed_values_cases = [
        [[{"Literal": {"Value": "'Current'"}}], [{"Literal": None}]],
        [
            [{"Literal": {"Value": "'Current'"}}],
            [{"Column": {"Property": "Window"}}],
        ],
        [[{"Literal": {"Value": "'Current'"}}, {"Literal": None}]],
    ]
    for bad_values in mixed_values_cases:
      mixed_obj = json.loads(report_orig)
      mixed_win = next(
          f
          for f in mixed_obj["filterConfig"]["filters"]
          if f.get("name") == "bqaa-report-window"
      )
      mixed_win["filter"]["Where"][0]["Condition"]["In"]["Values"] = bad_values
      report_path.write_text(
          json.dumps(mixed_obj, indent=2) + "\n", encoding="utf-8"
      )
      mixed_errs = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
      assert any("BQCA report window filter values" in e for e in mixed_errs), (
          bad_values,
          mixed_errs,
      )
      # Valid Expressions must not emit a contradictory predicate-target error.
      assert not any(
          "BQCA report window predicate targets" in e for e in mixed_errs
      ), (bad_values, mixed_errs)

    # Extra Where clauses, extra Expressions, duplicate From aliases, and extra
    # keys on Condition/Where/In/Literal all fail cleanly.
    def _mutate_win_filter(mutator):
      m_obj = json.loads(report_orig)
      m_win = next(
          f
          for f in m_obj["filterConfig"]["filters"]
          if f.get("name") == "bqaa-report-window"
      )
      mutator(m_win["filter"])
      report_path.write_text(
          json.dumps(m_obj, indent=2) + "\n", encoding="utf-8"
      )
      return val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)

    extra_where_errs = _mutate_win_filter(
        lambda flt: flt["Where"].append(flt["Where"][0])
    )
    assert any(
        "BQCA report window predicate targets" in e for e in extra_where_errs
    ), extra_where_errs

    extra_expr_errs = _mutate_win_filter(
        lambda flt: flt["Where"][0]["Condition"]["In"]["Expressions"].append(
            flt["Where"][0]["Condition"]["In"]["Expressions"][0]
        )
    )
    assert any(
        "BQCA report window predicate targets" in e for e in extra_expr_errs
    ), extra_expr_errs
    assert not any(
        "BQCA report window filter values" in e for e in extra_expr_errs
    ), extra_expr_errs

    extra_cond_key_errs = _mutate_win_filter(
        lambda flt: flt["Where"][0]["Condition"].__setitem__("Extra", {})
    )
    assert any(
        "BQCA report window predicate targets" in e for e in extra_cond_key_errs
    ), extra_cond_key_errs

    extra_in_key_errs = _mutate_win_filter(
        lambda flt: flt["Where"][0]["Condition"]["In"].__setitem__("Table", "x")
    )
    assert any(
        "BQCA report window predicate targets" in e for e in extra_in_key_errs
    ), extra_in_key_errs

    extra_lit_key_errs = _mutate_win_filter(
        lambda flt: flt["Where"][0]["Condition"]["In"]["Values"][0][0][
            "Literal"
        ].__setitem__("Extra", 1)
    )
    assert any(
        "BQCA report window filter values" in e for e in extra_lit_key_errs
    ), extra_lit_key_errs

    for label, extra_mutator in (
        ("filter", lambda flt: flt.__setitem__("Extra", 1)),
        ("where", lambda flt: flt["Where"][0].__setitem__("Extra", 1)),
        (
            "expr",
            lambda flt: flt["Where"][0]["Condition"]["In"]["Expressions"][
                0
            ].__setitem__("Extra", 1),
        ),
        (
            "column",
            lambda flt: flt["Where"][0]["Condition"]["In"]["Expressions"][0][
                "Column"
            ].__setitem__("Extra", 1),
        ),
        (
            "col_expr",
            lambda flt: flt["Where"][0]["Condition"]["In"]["Expressions"][0][
                "Column"
            ]["Expression"].__setitem__("Extra", 1),
        ),
        (
            "src_ref",
            lambda flt: flt["Where"][0]["Condition"]["In"]["Expressions"][0][
                "Column"
            ]["Expression"]["SourceRef"].__setitem__("Extra", 1),
        ),
    ):
      ek_errs = _mutate_win_filter(extra_mutator)
      assert any(
          "BQCA report window predicate targets" in e for e in ek_errs
      ), (label, ek_errs)

    extra_val_item_errs = _mutate_win_filter(
        lambda flt: flt["Where"][0]["Condition"]["In"]["Values"][0][
            0
        ].__setitem__("Extra", 1)
    )
    assert any(
        "BQCA report window filter values" in e for e in extra_val_item_errs
    ), extra_val_item_errs

    dup_from_after_errs = _mutate_win_filter(
        lambda flt: flt["From"].append(
            {"Name": "a", "Entity": "bqca_events_v1"}
        )
    )
    assert any(
        "invalid or duplicate From entries" in e for e in dup_from_after_errs
    ), dup_from_after_errs
    assert not any(
        "BQCA report window predicate targets" in e for e in dup_from_after_errs
    ), dup_from_after_errs

    dup_from_before_errs = _mutate_win_filter(
        lambda flt: flt["From"].insert(
            0, {"Name": "a", "Entity": "bqca_events_v1"}
        )
    )
    assert any(
        "invalid or duplicate From entries" in e for e in dup_from_before_errs
    ), dup_from_before_errs

    # Truthy non-bool visibility/lock flags on bqaa-report-window are rejected.
    for flag_key, bad_val in (
        ("isHiddenInViewMode", 1),
        ("isLockedInViewMode", "true"),
    ):
      m_obj = json.loads(report_orig)
      m_win = next(
          flt
          for flt in m_obj["filterConfig"]["filters"]
          if flt.get("name") == "bqaa-report-window"
      )
      m_win[flag_key] = bad_val
      report_path.write_text(
          json.dumps(m_obj, indent=2) + "\n", encoding="utf-8"
      )
      flag_errs = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
      assert any(
          "BQCA report window filter must be hidden and locked" in e
          for e in flag_errs
      ), (flag_key, flag_errs)
    report_path.write_text(report_orig, encoding="utf-8")

    # ADK validate_parity also rejects truthy non-bool visibility/lock flags.
    adk_report_path = (
        tmp_pbi / "BQAA_Agent_Analytics.Report" / "definition" / "report.json"
    )
    adk_report_orig = adk_report_path.read_text(encoding="utf-8")
    for flag_key, bad_val, expected_err in (
        ("isHiddenInViewMode", 1, "Report window filter not hidden"),
        ("isLockedInViewMode", "true", "Report window filter not locked"),
    ):
      a_obj = json.loads(adk_report_orig)
      a_win = next(
          flt
          for flt in a_obj["filterConfig"]["filters"]
          if flt.get("name") == "bqaa-report-window"
      )
      a_win[flag_key] = bad_val
      adk_report_path.write_text(
          json.dumps(a_obj, indent=2) + "\n", encoding="utf-8"
      )
      adk_flag_errs = val_mod.validate_parity(power_bi_root=tmp_pbi)
      assert expected_err in adk_flag_errs, (flag_key, adk_flag_errs)
    adk_report_path.write_text(adk_report_orig, encoding="utf-8")

    # Missing bqca_events_v1.tmdl reports an explicit error instead of skipping
    # the scorecard parity cross-check.
    tmdl_path.unlink()
    missing_tmdl_errs = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    assert any(
        "BQCA model missing tables/bqca_events_v1.tmdl" in e
        for e in missing_tmdl_errs
    ), missing_tmdl_errs
    tmdl_path.write_text(tmdl_orig, encoding="utf-8")

    # Incomplete, duplicated, or malformed contract scorecards fail parity.
    tmp_looker = tmp_path / "looker_studio"
    shutil.copytree(LOOKER, tmp_looker)
    contract_path = tmp_looker / "spec" / "bqca_product_contract.yaml"
    contract_orig = contract_path.read_text(encoding="utf-8")
    contract_data = yaml.safe_load(contract_orig)

    dropped = json.loads(json.dumps(contract_data))
    dropped["pages"][0]["scorecards"] = [
        sc
        for sc in dropped["pages"][0]["scorecards"]
        if sc["id"] != "kpi_output_tokens"
    ]
    contract_path.write_text(yaml.safe_dump(dropped), encoding="utf-8")
    drop_errs = val_mod.validate_bqca_parity(
        power_bi_root=tmp_pbi, looker_root=tmp_looker
    )
    assert any(
        "BQCA contract scorecards mismatch" in e and "kpi_output_tokens" in e
        for e in drop_errs
    ), drop_errs

    duped = json.loads(json.dumps(contract_data))
    duped["pages"][0]["scorecards"].append(duped["pages"][0]["scorecards"][0])
    contract_path.write_text(yaml.safe_dump(duped), encoding="utf-8")
    dup_errs = val_mod.validate_bqca_parity(
        power_bi_root=tmp_pbi, looker_root=tmp_looker
    )
    assert any(
        "duplicate scorecard 'kpi_total_tokens'" in e for e in dup_errs
    ), dup_errs

    malformed = json.loads(json.dumps(contract_data))
    malformed["pages"][0]["scorecards"].append(None)
    malformed["pages"][0]["scorecards"].append(
        {"id": ["unhashable"], "field": "x", "aggregation": "SUM"}
    )
    contract_path.write_text(yaml.safe_dump(malformed), encoding="utf-8")
    mal_errs = val_mod.validate_bqca_parity(
        power_bi_root=tmp_pbi, looker_root=tmp_looker
    )
    assert any(
        "scorecard entry must be a dict" in e for e in mal_errs
    ), mal_errs
    assert any("scorecard has invalid fields" in e for e in mal_errs), mal_errs

    non_list_scs = json.loads(json.dumps(contract_data))
    non_list_scs["pages"][0]["scorecards"] = "not-a-list"
    contract_path.write_text(yaml.safe_dump(non_list_scs), encoding="utf-8")
    nl_errs = val_mod.validate_bqca_parity(
        power_bi_root=tmp_pbi, looker_root=tmp_looker
    )
    assert any("scorecards must be a list" in e for e in nl_errs), nl_errs

    # Explicit null scorecards on Page 7 (0 scorecards expected) must fail.
    null_scs = json.loads(json.dumps(contract_data))
    null_scs["pages"][6]["scorecards"] = None
    contract_path.write_text(yaml.safe_dump(null_scs), encoding="utf-8")
    null_sc_errs = val_mod.validate_bqca_parity(
        power_bi_root=tmp_pbi, looker_root=tmp_looker
    )
    assert any(
        "scorecards must be a list" in e for e in null_sc_errs
    ), null_sc_errs
    contract_path.write_text(contract_orig, encoding="utf-8")

    # Unlisted chart visual (not present in BQCA_CHART_MEASURES) is rejected.
    shrunk_charts = {
        k: v
        for k, v in val_mod.BQCA_CHART_MEASURES.items()
        if k != "chart_tokens_by_agent"
    }
    with mock.patch.object(val_mod, "BQCA_CHART_MEASURES", shrunk_charts):
      unlisted_errors = val_mod.validate_bqca_parity(power_bi_root=tmp_pbi)
    missing_chart_msg = (
        "BQCA chart 'chart_tokens_by_agent' missing from"
        " BQCA_CHART_MEASURES/BQCA_CHART_CATEGORIES"
    )
    assert any(missing_chart_msg in e for e in unlisted_errors), unlisted_errors

  def test_validate_schemas_profile_validation_and_all_expansion(
      self, tmp_path
  ):
    val_mod = _load_tool_module("validate_pbip")
    for bad_prof in ("typo", ["bqca"], {"bqca"}, None, 123):
      expected_err = [f"Unsupported profile: {bad_prof!r}"]
      assert val_mod.validate_schemas(tmp_path, profile=bad_prof) == (
          expected_err
      )
      assert val_mod.validate_drift(profile=bad_prof) == expected_err
      with mock.patch.object(val_mod, "validate_schemas") as mock_vs:
        run_errs = val_mod.run_validation(
            schemas_dir=str(tmp_path), skip_schemas=False, profile=bad_prof
        )
      assert run_errs == expected_err
      mock_vs.assert_not_called()

    # Offline verification of profile="all" expansion with mocked schema lock.
    schemas_dir = tmp_path / "schemas"
    lock_entries = []
    seen_urls: set[str] = set()
    for base_dir in (
        POWER_BI / "BQAA_Agent_Analytics.SemanticModel",
        POWER_BI / "BQAA_Agent_Analytics.Report",
        POWER_BI / "BQAA_BQCA_Analytics.SemanticModel",
        POWER_BI / "BQAA_BQCA_Analytics.Report",
    ):
      for _rel, obj in val_mod._iter_json_files(base_dir):
        url = obj.get("$schema", "")
        if url.startswith(val_mod.SCHEMA_URL_PREFIX):
          seen_urls.add(url)
    for stem in ("BQAA_Agent_Analytics", "BQAA_BQCA_Analytics"):
      url = json.loads((POWER_BI / f"{stem}.pbip").read_text(encoding="utf-8"))[
          "$schema"
      ]
      if url.startswith(val_mod.SCHEMA_URL_PREFIX):
        seen_urls.add(url)
    seen_urls.add(
        val_mod.SCHEMA_URL_PREFIX
        + "fabric/item/report/definition/versionMetadata/1.0.0"
    )
    for url in sorted(seen_urls):
      rel_path = url[len(val_mod.SCHEMA_URL_PREFIX) :]
      if not rel_path.endswith(".json"):
        rel_path = f"{rel_path}/schema.json"
      dest = schemas_dir / rel_path
      dest.parent.mkdir(parents=True, exist_ok=True)
      dest.write_text(json.dumps({"$id": url}), encoding="utf-8")
      lock_entries.append({"path": rel_path})

    tmp_pbi = tmp_path / "power_bi"
    tmp_pbi.mkdir(parents=True, exist_ok=True)
    for item in (
        "BQAA_Agent_Analytics.pbip",
        "BQAA_BQCA_Analytics.pbip",
    ):
      shutil.copy2(POWER_BI / item, tmp_pbi / item)
    for folder in (
        "BQAA_Agent_Analytics.SemanticModel",
        "BQAA_Agent_Analytics.Report",
        "BQAA_BQCA_Analytics.SemanticModel",
        "BQAA_BQCA_Analytics.Report",
    ):
      shutil.copytree(POWER_BI / folder, tmp_pbi / folder)

    fake_lock = {"files": lock_entries}
    with (
        mock.patch.object(val_mod, "_load_lock", return_value=fake_lock),
        mock.patch.object(val_mod, "_build_registry", return_value=None),
        mock.patch.object(
            val_mod, "_validate_file_against_schema", return_value=[]
        ),
    ):
      assert (
          val_mod.validate_schemas(
              schemas_dir, power_bi_root=tmp_pbi, profile="all"
          )
          == []
      )

      # Dual-profile root, standalone BQCA root, extracted ZIP layout (with
      # __MACOSX noise), single .Report theme check, and empty/unrelated dir.
      assert val_mod.validate_json_schemas(tmp_pbi, schemas_dir) == []

      adk_def = tmp_pbi / "BQAA_Agent_Analytics.Report" / "definition"
      assert val_mod.validate_json_schemas(adk_def, schemas_dir) == []

      solo_bqca = tmp_path / "solo_bqca"
      solo_bqca.mkdir()
      shutil.copy2(
          POWER_BI / "BQAA_BQCA_Analytics.pbip",
          solo_bqca / "BQAA_BQCA_Analytics.pbip",
      )
      shutil.copytree(
          POWER_BI / "BQAA_BQCA_Analytics.SemanticModel",
          solo_bqca / "BQAA_BQCA_Analytics.SemanticModel",
      )
      shutil.copytree(
          POWER_BI / "BQAA_BQCA_Analytics.Report",
          solo_bqca / "BQAA_BQCA_Analytics.Report",
      )
      assert val_mod.validate_json_schemas(solo_bqca, schemas_dir) == []

      # Extracted ZIP puts the project one directory down (+ __MACOSX noise).
      extracted_bqca = tmp_path / "extracted_bqca"
      shutil.copytree(solo_bqca, extracted_bqca / "BQAA_BQCA_Analytics")
      macos_noise = extracted_bqca / "__MACOSX"
      macos_noise.mkdir()
      (macos_noise / "junk.json").write_text("{}", encoding="utf-8")
      assert val_mod.validate_json_schemas(extracted_bqca, schemas_dir) == []
      assert (
          val_mod.validate_schemas(
              schemas_dir, power_bi_root=extracted_bqca, profile="bqca"
          )
          == []
      )

      # Single .Report root validates theme JSON (BQAA.json) as well, and
      # RegisteredResources subtree with malformed BQAA.json fails closed.
      solo_rep = solo_bqca / "BQAA_BQCA_Analytics.Report"
      theme_file = (
          solo_rep / "StaticResources" / "RegisteredResources" / "BQAA.json"
      )
      theme_orig = theme_file.read_text(encoding="utf-8")
      theme_file.write_text(json.dumps({"name": "Bad"}), encoding="utf-8")
      rep_theme_errs = val_mod.validate_json_schemas(solo_rep, schemas_dir)
      assert any(
          "Theme missing key" in e for e in rep_theme_errs
      ), rep_theme_errs
      reg_dir = solo_rep / "StaticResources" / "RegisteredResources"
      reg_theme_errs = val_mod.validate_json_schemas(reg_dir, schemas_dir)
      assert any(
          "Theme missing key" in e for e in reg_theme_errs
      ), reg_theme_errs
      bad_theme = {
          "name": "Bad",
          "dataColors": [None],
          "foreground": "#000000",
          "background": "#FFFFFF",
          "tableAccent": "#000000",
      }
      theme_file.write_text(json.dumps(bad_theme), encoding="utf-8")
      null_color_errs = val_mod.validate_json_schemas(solo_rep, schemas_dir)
      assert any("invalid hex" in e for e in null_color_errs), null_color_errs
      bad_theme["dataColors"] = "#112233"
      theme_file.write_text(json.dumps(bad_theme), encoding="utf-8")
      non_list_color_errs = val_mod.validate_json_schemas(solo_rep, schemas_dir)
      assert any(
          "Theme dataColors must be a list" in e for e in non_list_color_errs
      ), non_list_color_errs
      theme_file.write_text(theme_orig, encoding="utf-8")

      # __MACOSX inside a valid .Report folder is skipped even with broken JSON.
      rep_macos = solo_rep / "__MACOSX"
      rep_macos.mkdir()
      (rep_macos / "broken.json").write_text("{not-json", encoding="utf-8")
      assert val_mod.validate_json_schemas(solo_rep, schemas_dir) == []
      shutil.rmtree(rep_macos)

      # Direct .Report / .SemanticModel item dirs and deeper subtrees work in
      # BOTH validate_schemas and validate_json_schemas, and enforce profile.
      adk_rep_dir = tmp_pbi / "BQAA_Agent_Analytics.Report"
      adk_model_dir = tmp_pbi / "BQAA_Agent_Analytics.SemanticModel"
      bqca_rep_dir = tmp_pbi / "BQAA_BQCA_Analytics.Report"
      bqca_model_dir = tmp_pbi / "BQAA_BQCA_Analytics.SemanticModel"
      for item_dir, prof, other_prof in (
          (adk_rep_dir, "adk", "bqca"),
          (adk_model_dir, "adk", "bqca"),
          (bqca_rep_dir, "bqca", "adk"),
          (bqca_model_dir, "bqca", "adk"),
          (adk_def, "adk", "bqca"),
          (bqca_rep_dir / "definition" / "pages", "bqca", "adk"),
      ):
        assert (
            val_mod.validate_schemas(
                schemas_dir, power_bi_root=item_dir, profile=prof
            )
            == []
        ), (item_dir, prof)
        assert (
            val_mod.validate_json_schemas(item_dir, schemas_dir, profile=prof)
            == []
        ), (item_dir, prof)
        for fn in (
            lambda d=item_dir, p=other_prof: val_mod.validate_schemas(
                schemas_dir, power_bi_root=d, profile=p
            ),
            lambda d=item_dir, p=other_prof: val_mod.validate_json_schemas(
                d, schemas_dir, profile=p
            ),
        ):
          mismatch_errs = fn()
          assert any(
              f"belongs to profile {prof!r}, expected {other_prof!r}" in e
              for e in mismatch_errs
          ), (item_dir, mismatch_errs)
        for fn in (
            lambda d=item_dir: val_mod.validate_schemas(
                schemas_dir, power_bi_root=d, profile="all"
            ),
            lambda d=item_dir: val_mod.validate_json_schemas(
                d, schemas_dir, profile="all"
            ),
        ):
          all_sub_errs = fn()
          assert any(
              "profile 'all' requires a project root" in e for e in all_sub_errs
          ), (item_dir, all_sub_errs)

      # Relative "." inside visuals/ and inside a .Report dir both resolve.
      visuals_dir = (
          adk_rep_dir / "definition" / "pages" / "token-consumption" / "visuals"
      )
      orig_cwd = os.getcwd()
      try:
        os.chdir(visuals_dir)
        assert val_mod.validate_json_schemas(Path("."), schemas_dir) == []
        assert (
            val_mod.validate_json_schemas(Path("."), schemas_dir, profile="adk")
            == []
        )
        rel_mismatch = val_mod.validate_json_schemas(
            Path("."), schemas_dir, profile="bqca"
        )
        assert any(
            "belongs to profile 'adk', expected 'bqca'" in e
            for e in rel_mismatch
        ), rel_mismatch
        os.chdir(bqca_rep_dir)
        assert val_mod.validate_json_schemas(Path("."), schemas_dir) == []
        assert (
            val_mod.validate_schemas(
                schemas_dir, power_bi_root=Path("."), profile="bqca"
            )
            == []
        )
        rep_rel_mismatch = val_mod.validate_json_schemas(
            Path("."), schemas_dir, profile="adk"
        )
        assert any(
            "belongs to profile 'bqca', expected 'adk'" in e
            for e in rep_rel_mismatch
        ), rep_rel_mismatch
      finally:
        os.chdir(orig_cwd)

      # Case-insensitive item paths (macOS/Windows) enforce profile matching
      # and report/model entry-point checks just like canonical-cased paths.
      lower_rep = tmp_path / "case_check" / "bqaa_bqca_analytics.report"
      shutil.copytree(bqca_rep_dir, lower_rep)
      assert (
          val_mod.validate_json_schemas(lower_rep, schemas_dir, profile="bqca")
          == []
      )
      for lower_target in (lower_rep, lower_rep / "definition"):
        lower_mismatch = val_mod.validate_json_schemas(
            lower_target, schemas_dir, profile="adk"
        )
        assert any(
            "belongs to profile 'bqca', expected 'adk'" in e
            for e in lower_mismatch
        ), (lower_target, lower_mismatch)
      (lower_rep / "definition" / "version.json").unlink()
      lower_no_ver = val_mod.validate_json_schemas(lower_rep, schemas_dir)
      assert any(
          "missing definition/version.json" in e for e in lower_no_ver
      ), lower_no_ver
      lower_model = (
          tmp_path / "case_check" / "bqaa_bqca_analytics.semanticmodel"
      )
      shutil.copytree(bqca_model_dir, lower_model)
      (lower_model / "definition.pbism").unlink()
      lower_no_pbism = val_mod.validate_json_schemas(lower_model, schemas_dir)
      assert any(
          "missing definition.pbism" in e for e in lower_no_pbism
      ), lower_no_pbism

      # Symlinks (neutral, item-shaped, nested, and cross-profile) resolve
      # target profiles & entry points, while a real nested custom item stops.
      neutral_link = tmp_path / "neutral_report_link"
      try:
        neutral_link.symlink_to(bqca_rep_dir, target_is_directory=True)
        symlinks_ok = True
      except OSError:
        symlinks_ok = False
      if symlinks_ok:
        link_mismatch = val_mod.validate_json_schemas(
            neutral_link, schemas_dir, profile="adk"
        )
        assert any(
            "belongs to profile 'bqca', expected 'adk'" in e
            for e in link_mismatch
        ), link_mismatch

        item_shaped_link = tmp_path / "Current.Report"
        item_shaped_link.symlink_to(bqca_rep_dir, target_is_directory=True)
        item_link_mismatch = val_mod.validate_json_schemas(
            item_shaped_link, schemas_dir, profile="adk"
        )
        assert any(
            "belongs to profile 'bqca', expected 'adk'" in e
            for e in item_link_mismatch
        ), item_link_mismatch

        wrapper_dir = tmp_path / "wrapper.Report"
        wrapper_dir.mkdir()
        wrapped_link = wrapper_dir / "neutral"
        wrapped_link.symlink_to(bqca_rep_dir, target_is_directory=True)
        wrapped_mismatch = val_mod.validate_json_schemas(
            wrapped_link, schemas_dir, profile="adk"
        )
        assert any(
            "belongs to profile 'bqca', expected 'adk'" in e
            for e in wrapped_mismatch
        ), wrapped_mismatch

        cross_prof_link = (
            tmp_path / "cross_prof" / "BQAA_Agent_Analytics.Report"
        )
        cross_prof_link.parent.mkdir()
        cross_prof_link.symlink_to(bqca_rep_dir, target_is_directory=True)
        for prof_arg in (None, "adk", "bqca"):
          cross_errs = val_mod.validate_json_schemas(
              cross_prof_link, schemas_dir, profile=prof_arg
          )
          assert any("conflicting item profiles" in e for e in cross_errs), (
              prof_arg,
              cross_errs,
          )

        conflict_type_link = (
            tmp_path / "conflict_link" / "BQAA_BQCA_Analytics.SemanticModel"
        )
        conflict_type_link.parent.mkdir()
        conflict_type_link.symlink_to(bqca_rep_dir, target_is_directory=True)
        conflict_link_errs = val_mod.validate_json_schemas(
            conflict_type_link, schemas_dir, profile="bqca"
        )
        assert any(
            "conflicting PBIP item markers" in e for e in conflict_link_errs
        ), conflict_link_errs

        # Symlink pointing to broken report enforces entry points through link.
        broken_rep_target = (
            tmp_path / "broken_target" / "BQAA_BQCA_Analytics.Report"
        )
        shutil.copytree(bqca_rep_dir, broken_rep_target)
        (broken_rep_target / "definition" / "version.json").unlink()
        broken_link = tmp_path / "broken_neutral_link"
        broken_link.symlink_to(broken_rep_target, target_is_directory=True)
        broken_link_errs = val_mod.validate_json_schemas(
            broken_link, schemas_dir
        )
        assert any(
            "missing definition/version.json" in e for e in broken_link_errs
        ), broken_link_errs

      nested_custom = tmp_path / "BQAA_Agent_Analytics.Report" / "Custom.Report"
      shutil.copytree(bqca_rep_dir, nested_custom)
      assert (
          val_mod.validate_json_schemas(
              nested_custom, schemas_dir, profile="bqca"
          )
          == []
      )

      # Explicit .SemanticModel folder containing report files (definition.pbir)
      # fails with a conflicting-marker error instead of passing as a report.
      model_with_report = (
          tmp_path / "conflict_dir" / "BQAA_BQCA_Analytics.SemanticModel"
      )
      shutil.copytree(bqca_rep_dir, model_with_report)
      conflict_errs = val_mod.validate_json_schemas(
          model_with_report, schemas_dir, profile="bqca"
      )
      assert any(
          "conflicting PBIP item markers" in e for e in conflict_errs
      ), conflict_errs

      # Project-mode conflicting PBIP item markers fail in both item folders.
      proj_conflict = tmp_path / "proj_conflict"
      shutil.copytree(solo_bqca, proj_conflict)
      rep_pbism = (
          proj_conflict / "BQAA_BQCA_Analytics.Report" / "definition.pbism"
      )
      rep_pbism.write_text("{}", encoding="utf-8")
      proj_rep_conf = val_mod.validate_json_schemas(proj_conflict, schemas_dir)
      assert any(
          "conflicting PBIP item markers" in e for e in proj_rep_conf
      ), proj_rep_conf
      rep_pbism.unlink()
      mod_pbir = (
          proj_conflict
          / "BQAA_BQCA_Analytics.SemanticModel"
          / "definition.pbir"
      )
      mod_pbir.write_text("{}", encoding="utf-8")
      proj_mod_conf = val_mod.validate_json_schemas(proj_conflict, schemas_dir)
      assert any(
          "conflicting PBIP item markers" in e for e in proj_mod_conf
      ), proj_mod_conf
      mod_pbir.unlink()

      # Custom theme logical name vs file path: distinct name & path pass,
      # missing mapped path fails, unregistered name fails, and invalid/escaped
      # resource paths are rejected without crashing.
      theme_map_rep = tmp_path / "theme_map.Report"
      shutil.copytree(bqca_rep_dir, theme_map_rep)
      tm_rj = theme_map_rep / "definition" / "report.json"
      tm_obj = json.loads(tm_rj.read_text(encoding="utf-8"))
      tm_obj["resourcePackages"][0]["items"][0]["name"] = "CorporateTheme"
      tm_obj["themeCollection"]["customTheme"]["name"] = "CorporateTheme"
      tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
      assert val_mod.validate_json_schemas(theme_map_rep, schemas_dir) == []

      # Distinct theme filename (not BQAA.json) validates structurally in both
      # direct .Report and full-project modes, including uppercase extensions.
      reg_dir_tm = theme_map_rep / "StaticResources" / "RegisteredResources"
      valid_theme_text = (reg_dir_tm / "BQAA.json").read_text(encoding="utf-8")
      (reg_dir_tm / "BQAA.json").unlink()

      theme_map_proj = tmp_path / "theme_map_proj"
      shutil.copytree(solo_bqca, theme_map_proj)
      proj_rep = theme_map_proj / "BQAA_BQCA_Analytics.Report"
      proj_reg = proj_rep / "StaticResources" / "RegisteredResources"
      proj_rj = proj_rep / "definition" / "report.json"
      (proj_reg / "BQAA.json").unlink()

      malformed_theme = {
          "name": "BadCustom",
          "dataColors": [None],
          "background": "#FFFFFF",
          "tableAccent": "#000000",
      }
      for theme_filename in ("corporate.json", "Corporate.JSON"):
        tm_obj["resourcePackages"][0]["items"][0]["path"] = theme_filename
        tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
        proj_rj.write_text(json.dumps(tm_obj), encoding="utf-8")

        (reg_dir_tm / theme_filename).write_text(
            json.dumps(malformed_theme), encoding="utf-8"
        )
        (proj_reg / theme_filename).write_text(
            json.dumps(malformed_theme), encoding="utf-8"
        )
        expected_rel = f"StaticResources/RegisteredResources/{theme_filename}"
        for label_mode, root_target in (
            ("direct", theme_map_rep),
            ("project", theme_map_proj),
        ):
          bad_tm_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
          err_ctx = (label_mode, theme_filename, bad_tm_errs)
          assert any(
              expected_rel in e and "Theme missing key" in e
              for e in bad_tm_errs
          ), err_ctx
          assert any(
              expected_rel in e and "invalid hex" in e for e in bad_tm_errs
          ), err_ctx

        (reg_dir_tm / theme_filename).write_text(
            valid_theme_text, encoding="utf-8"
        )
        (proj_reg / theme_filename).write_text(
            valid_theme_text, encoding="utf-8"
        )
        assert val_mod.validate_json_schemas(theme_map_rep, schemas_dir) == []
        assert val_mod.validate_json_schemas(theme_map_proj, schemas_dir) == []
        (reg_dir_tm / theme_filename).unlink()
        (proj_reg / theme_filename).unlink()

      tm_obj["resourcePackages"][0]["items"][0]["path"] = "corporate.json"
      tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
      proj_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
      (reg_dir_tm / "corporate.json").write_text(
          valid_theme_text, encoding="utf-8"
      )
      (proj_reg / "corporate.json").write_text(
          valid_theme_text, encoding="utf-8"
      )

      # Over-long CustomTheme path fails cleanly without uncaught OSError in
      # both direct .Report and full-project modes (Python 3.10-3.13).
      long_theme = "t" * 300
      tm_long = json.loads(json.dumps(tm_obj))
      tm_long["resourcePackages"][0]["items"][0]["path"] = long_theme
      tm_rj.write_text(json.dumps(tm_long), encoding="utf-8")
      proj_rj.write_text(json.dumps(tm_long), encoding="utf-8")
      for root_target in (theme_map_rep, theme_map_proj):
        long_tm_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
        assert any(
            ("invalid resource path" in e or "missing declared resource" in e)
            and long_theme in e
            for e in long_tm_errs
        ), long_tm_errs
      tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
      proj_rj.write_text(json.dumps(tm_obj), encoding="utf-8")

      # CustomTheme omitting "path" fails closed even under stub schemas.
      tm_no_path = json.loads(json.dumps(tm_obj))
      tm_no_path["resourcePackages"][0]["items"] = [
          {"name": "CorporateTheme", "type": "CustomTheme"}
      ]
      tm_rj.write_text(json.dumps(tm_no_path), encoding="utf-8")
      no_path_errs = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
      no_path_msg = "CustomTheme 'CorporateTheme' is missing path"
      assert any(no_path_msg in e for e in no_path_errs), no_path_errs

      # Duplicate CustomTheme names report an error and validate every mapped
      # path regardless of array order.
      (reg_dir_tm / "bad_dup.json").write_text(
          json.dumps(malformed_theme), encoding="utf-8"
      )
      dup_bad = {
          "name": "CorporateTheme",
          "path": "bad_dup.json",
          "type": "CustomTheme",
      }
      dup_good = {
          "name": "CorporateTheme",
          "path": "corporate.json",
          "type": "CustomTheme",
      }
      for ordered_items in ([dup_bad, dup_good], [dup_good, dup_bad]):
        tm_dup = json.loads(json.dumps(tm_obj))
        tm_dup["resourcePackages"][0]["items"] = ordered_items
        tm_rj.write_text(json.dumps(tm_dup), encoding="utf-8")
        dup_errs = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
        dup_msg = "duplicate CustomTheme name 'CorporateTheme'"
        assert any(dup_msg in e for e in dup_errs), dup_errs
        assert any("Theme missing key" in e for e in dup_errs), dup_errs
      (reg_dir_tm / "bad_dup.json").unlink()
      tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")

      # Missing mapped path fails.
      (reg_dir_tm / "corporate.json").unlink()
      missing_mapped = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
      missing_corp_msg = (
          "missing declared resource"
          " StaticResources/RegisteredResources/corporate.json"
      )
      assert any(missing_corp_msg in e for e in missing_mapped), missing_mapped
      (reg_dir_tm / "corporate.json").write_text(
          valid_theme_text, encoding="utf-8"
      )

      # Unregistered customTheme.name fails even with a same-named stray file.
      (reg_dir_tm / "UnregisteredTheme").write_text("{}", encoding="utf-8")
      tm_unreg = json.loads(json.dumps(tm_obj))
      tm_unreg["themeCollection"]["customTheme"]["name"] = "UnregisteredTheme"
      tm_rj.write_text(json.dumps(tm_unreg), encoding="utf-8")
      unreg_errs = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
      unreg_msg = (
          "customTheme name 'UnregisteredTheme' is not a registered"
          " CustomTheme resource"
      )
      assert any(unreg_msg in e for e in unreg_errs), unreg_errs
      (reg_dir_tm / "UnregisteredTheme").unlink()

      # Invalid resource paths (traversal, NUL, drive, 300-char OSError) &
      # missing-resource deduplication fail closed without duplicate errors.
      tm_bad_res = json.loads(json.dumps(tm_obj))
      extra_res_items = [
          {"name": "Dup1", "path": "missing_dup.json", "type": "Image"},
          {"name": "Dup2", "path": "missing_dup.json", "type": "Image"},
          {"name": "Trav", "path": "../escape.json", "type": "Image"},
          {"name": "Nul", "path": "bad\x00.json", "type": "Image"},
          {"name": "Drive", "path": "C:drive.json", "type": "Image"},
          {"name": "Long", "path": "r" * 300, "type": "Image"},
      ]
      tm_bad_res["resourcePackages"][0]["items"].extend(extra_res_items)
      tm_rj.write_text(json.dumps(tm_bad_res), encoding="utf-8")
      bad_res_errs = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
      dup_missing_msg = (
          "missing declared resource"
          " StaticResources/RegisteredResources/missing_dup.json"
      )
      assert sum(dup_missing_msg in e for e in bad_res_errs) == 1, bad_res_errs
      assert any(
          "invalid resource path '../escape.json'" in e for e in bad_res_errs
      ), bad_res_errs
      assert any(
          "invalid resource path 'bad\\x00.json'" in e for e in bad_res_errs
      ), bad_res_errs
      assert any(
          "invalid resource path 'C:drive.json'" in e for e in bad_res_errs
      ), bad_res_errs
      assert any(
          ("invalid resource path" in e or "missing declared resource" in e)
          and ("r" * 300) in e
          for e in bad_res_errs
      ), bad_res_errs

      if symlinks_ok:
        outside_file = tmp_path / "outside_secret.json"
        outside_file.write_text(
            (
                bqca_rep_dir
                / "StaticResources"
                / "RegisteredResources"
                / "BQAA.json"
            ).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (reg_dir_tm / "escape_link.json").symlink_to(outside_file)
        tm_esc = json.loads(json.dumps(tm_obj))
        tm_esc["resourcePackages"][0]["items"].append(
            {"name": "Esc", "path": "escape_link.json", "type": "Image"}
        )
        tm_rj.write_text(json.dumps(tm_esc), encoding="utf-8")
        esc_errs = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
        assert any(
            "escapes StaticResources/RegisteredResources" in e for e in esc_errs
        ), esc_errs
        (reg_dir_tm / "escape_link.json").unlink()

        # Symlink loops (JSON file, declared theme, and RegisteredResources
        # directory) fail with validation errors instead of raising RuntimeError
        # on Python 3.10-3.12.
        loop_proj = tmp_path / "loop_proj"
        shutil.copytree(solo_bqca, loop_proj)
        loop_rep = loop_proj / "BQAA_BQCA_Analytics.Report"
        loop_reg = loop_rep / "StaticResources" / "RegisteredResources"
        loop_json = loop_rep / "loop.json"
        loop_json.symlink_to(loop_json)
        for root_target in (loop_rep, loop_proj):
          loop_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
          assert any(
              "loop.json" in e and "invalid JSON" in e for e in loop_errs
          ), loop_errs
        loop_json.unlink()

        loop_theme = loop_reg / "loop_theme.json"
        loop_theme.symlink_to(loop_theme)
        loop_rj = loop_rep / "definition" / "report.json"
        loop_obj = json.loads(loop_rj.read_text(encoding="utf-8"))
        loop_theme_item = {
            "name": "LoopTheme",
            "path": "loop_theme.json",
            "type": "CustomTheme",
        }
        loop_obj["resourcePackages"][0]["items"] = [loop_theme_item]
        loop_obj["themeCollection"]["customTheme"]["name"] = "LoopTheme"
        loop_rj.write_text(json.dumps(loop_obj), encoding="utf-8")
        for root_target in (loop_rep, loop_proj):
          lt_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
          assert any(
              "loop_theme.json" in e
              and ("missing declared resource" in e or "invalid JSON" in e)
              for e in lt_errs
          ), lt_errs

        shutil.rmtree(loop_reg)
        loop_reg.symlink_to(loop_reg)
        for root_target in (loop_rep, loop_proj):
          lreg_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
          assert any(
              "missing declared resource" in e or "invalid" in e
              for e in lreg_errs
          ), lreg_errs

      # Guard against Python 3.10-3.12 Path.resolve() RuntimeError on ELOOP
      # even when tests run on Python 3.13+.
      tm_rj.write_text(json.dumps(tm_obj), encoding="utf-8")
      orig_resolve = Path.resolve

      def _resolve_with_eloop(self, strict=False):
        if "RegisteredResources" in self.parts or self.name in (
            "report.json",
            theme_map_rep.name,
        ):
          raise RuntimeError(f"Symlink loop from {self}")
        return orig_resolve(self, strict=strict)

      with mock.patch.object(Path, "resolve", _resolve_with_eloop):
        eloop_direct = val_mod.validate_json_schemas(theme_map_rep, schemas_dir)
        eloop_proj = val_mod.validate_json_schemas(theme_map_proj, schemas_dir)
        assert any(
            "invalid resource path" in e for e in eloop_direct
        ), eloop_direct
        assert any("invalid resource path" in e for e in eloop_proj), eloop_proj

      # Unstatable default theme (BQAA.json) and unstatable item markers
      # (definition.pbism inside .Report) report validation errors instead of
      # raising OSError.
      orig_is_file = Path.is_file

      def _is_file_theme_eacces(self):
        if self.name == "BQAA.json":
          raise PermissionError("EACCES")
        return orig_is_file(self)

      with mock.patch.object(Path, "is_file", _is_file_theme_eacces):
        theme_stat_errs = val_mod.validate_json_schemas(
            theme_map_proj, schemas_dir
        )
        theme_stat_msg = (
            "invalid theme path StaticResources/RegisteredResources/BQAA.json"
        )
        has_theme_stat = any(theme_stat_msg in e for e in theme_stat_errs)
        assert has_theme_stat, theme_stat_errs

      def _is_file_marker_eacces(self):
        in_report = self.parent.name.endswith(".Report")
        if self.name == "definition.pbism" and in_report:
          raise PermissionError("EACCES")
        return orig_is_file(self)

      with mock.patch.object(Path, "is_file", _is_file_marker_eacces):
        for root_target in (theme_map_rep, theme_map_proj):
          marker_errs = val_mod.validate_json_schemas(root_target, schemas_dir)
          marker_msg = "invalid marker path definition.pbism"
          assert any(marker_msg in e for e in marker_errs), marker_errs

      # Unnamed parent directory holding only definition/ is recognized as a
      # report subtree (passes when clean, fails when a JSON $schema is bogus).
      staged_def_parent = tmp_path / "staged_def_only"
      shutil.copytree(
          bqca_rep_dir / "definition", staged_def_parent / "definition"
      )
      assert val_mod.validate_json_schemas(staged_def_parent, schemas_dir) == []
      staged_rj = staged_def_parent / "definition" / "report.json"
      staged_obj = json.loads(staged_rj.read_text(encoding="utf-8"))
      staged_obj["$schema"] = "https://bogus.example.test/staged"
      staged_rj.write_text(json.dumps(staged_obj), encoding="utf-8")
      staged_errs = val_mod.validate_json_schemas(
          staged_def_parent, schemas_dir
      )
      assert any("not in pinned lock" in e for e in staged_errs), staged_errs

      # Renamed folder with definition.pbir still enforces report entry points.
      renamed_rep = tmp_path / "renamed_report_dir"
      shutil.copytree(bqca_rep_dir, renamed_rep)
      (renamed_rep / "definition" / "version.json").unlink()
      renamed_errs = val_mod.validate_json_schemas(renamed_rep, schemas_dir)
      assert any(
          "missing definition/version.json" in e for e in renamed_errs
      ), renamed_errs

      # Malformed pages.json pageOrder (empty, traversal, Windows drive, and
      # 300-char OSError IDs) return error strings instead of raising.
      bad_pages_rep = tmp_path / "bad_pages.Report"
      shutil.copytree(bqca_rep_dir, bad_pages_rep)
      bp_pages = bad_pages_rep / "definition" / "pages" / "pages.json"
      bp_orig = json.loads(bp_pages.read_text(encoding="utf-8"))
      bp_empty = {**bp_orig, "pageOrder": []}
      bp_pages.write_text(json.dumps(bp_empty), encoding="utf-8")
      bp_empty_errs = val_mod.validate_json_schemas(bad_pages_rep, schemas_dir)
      assert any(
          "missing non-empty pageOrder" in e for e in bp_empty_errs
      ), bp_empty_errs
      bp_bad_ids = {
          **bp_orig,
          "pageOrder": ["../escape", "C:drive", "bad\x00id", "p" * 300],
      }
      bp_pages.write_text(json.dumps(bp_bad_ids), encoding="utf-8")
      bp_id_errs = val_mod.validate_json_schemas(bad_pages_rep, schemas_dir)
      assert any(
          "has invalid page id '../escape'" in e for e in bp_id_errs
      ), bp_id_errs
      assert any(
          "has invalid page id 'C:drive'" in e for e in bp_id_errs
      ), bp_id_errs
      assert any(
          "has invalid page id 'bad\\x00id'" in e for e in bp_id_errs
      ), bp_id_errs
      assert any(
          ("invalid page path" in e or "missing listed page" in e)
          and ("p" * 300) in e
          for e in bp_id_errs
      ), bp_id_errs

      # Custom-named directory containing a marker file (page.json) is detected.
      custom_page_dir = tmp_path / "custom_page_dir"
      custom_page_dir.mkdir()
      shutil.copy2(
          adk_rep_dir
          / "definition"
          / "pages"
          / "token-consumption"
          / "page.json",
          custom_page_dir / "page.json",
      )
      assert val_mod.validate_json_schemas(custom_page_dir, schemas_dir) == []

      # Direct .Report root missing definition.pbir and direct .SemanticModel
      # root missing definition.pbism fail closed.
      rep_no_pbir = tmp_path / "BQAA_BQCA_Analytics.Report"
      shutil.copytree(bqca_rep_dir, rep_no_pbir)
      (rep_no_pbir / "definition.pbir").unlink()
      no_pbir_errs = val_mod.validate_json_schemas(rep_no_pbir, schemas_dir)
      assert any(
          "missing definition.pbir" in e for e in no_pbir_errs
      ), no_pbir_errs
      model_no_pbism = tmp_path / "BQAA_BQCA_Analytics.SemanticModel"
      shutil.copytree(bqca_model_dir, model_no_pbism)
      (model_no_pbism / "definition.pbism").unlink()
      no_pbism_errs = val_mod.validate_json_schemas(model_no_pbism, schemas_dir)
      assert any(
          "missing definition.pbism" in e for e in no_pbism_errs
      ), no_pbism_errs

      # Explicit mismatched profile on an extracted ZIP fails closed instead of
      # silently validating the other profile as an anonymous subtree.
      extracted_adk = tmp_path / "extracted_adk"
      adk_inner = extracted_adk / "BQAA_Agent_Analytics"
      adk_inner.mkdir(parents=True)
      shutil.copy2(
          POWER_BI / "BQAA_Agent_Analytics.pbip",
          adk_inner / "BQAA_Agent_Analytics.pbip",
      )
      shutil.copytree(
          POWER_BI / "BQAA_Agent_Analytics.SemanticModel",
          adk_inner / "BQAA_Agent_Analytics.SemanticModel",
      )
      shutil.copytree(
          POWER_BI / "BQAA_Agent_Analytics.Report",
          adk_inner / "BQAA_Agent_Analytics.Report",
      )
      for wanted in ("bqca", "all"):
        wrong_errs = val_mod.validate_json_schemas(
            extracted_adk, schemas_dir, profile=wanted
        )
        assert any(
            "BQAA_BQCA_Analytics.pbip: file missing" in e for e in wrong_errs
        ), (wanted, wrong_errs)
      for wanted in ("adk", "all"):
        wrong_bqca = val_mod.validate_json_schemas(
            extracted_bqca, schemas_dir, profile=wanted
        )
        assert any(
            "BQAA_Agent_Analytics.pbip: file missing" in e for e in wrong_bqca
        ), (wanted, wrong_bqca)

      # Partial extracted BQCA project (missing .Report, .SemanticModel, or
      # .pbip) fails closed under validate_json_schemas auto-detection.
      for omit in (
          "BQAA_BQCA_Analytics.Report",
          "BQAA_BQCA_Analytics.SemanticModel",
          "BQAA_BQCA_Analytics.pbip",
      ):
        partial_root = tmp_path / f"partial_{omit.replace('.', '_')}"
        shutil.copytree(solo_bqca, partial_root / "BQAA_BQCA_Analytics")
        target = partial_root / "BQAA_BQCA_Analytics" / omit
        if target.is_dir():
          shutil.rmtree(target)
        else:
          target.unlink()
        partial_errs = val_mod.validate_json_schemas(partial_root, schemas_dir)
        assert any(omit in e for e in partial_errs), (omit, partial_errs)

      # Extracted ZIP keeping definition.pbir while missing report entry points,
      # version.json, declared BQAA.json theme, or a listed page.json fails.
      missing_res_msg = (
          "missing declared resource"
          " StaticResources/RegisteredResources/BQAA.json"
      )
      for rel_drop, expected_msg in (
          ("definition/report.json", "missing definition/report.json"),
          ("definition/version.json", "missing definition/version.json"),
          ("StaticResources/RegisteredResources/BQAA.json", missing_res_msg),
          (
              "definition/pages/pages.json",
              "missing definition/pages/pages.json",
          ),
          (
              "definition/pages/errors/page.json",
              "missing listed page definition/pages/errors/page.json",
          ),
      ):
        drop_root = tmp_path / f"drop_{rel_drop.replace('/', '_')}"
        shutil.copytree(solo_bqca, drop_root / "BQAA_BQCA_Analytics")
        (
            drop_root
            / "BQAA_BQCA_Analytics"
            / "BQAA_BQCA_Analytics.Report"
            / rel_drop
        ).unlink()
        drop_errs = val_mod.validate_json_schemas(drop_root, schemas_dir)
        assert any(expected_msg in e for e in drop_errs), (rel_drop, drop_errs)

      # Two-level nested project fails closed under auto-detect and explicit
      # profile instead of scanning blindly as a subtree.
      nested_two = (
          tmp_path
          / "nested_two"
          / "BQAA_BQCA_Analytics (1)"
          / "BQAA_BQCA_Analytics"
      )
      shutil.copytree(solo_bqca, nested_two)
      assert val_mod.validate_json_schemas(tmp_path / "nested_two", schemas_dir)
      assert val_mod.validate_json_schemas(
          tmp_path / "nested_two", schemas_dir, profile="bqca"
      )

      # Parent with empty BQAA_BQCA_Analytics.Report/ or zero-byte file named
      # BQAA_BQCA_Analytics.SemanticModel fails closed.
      empty_item_parent = tmp_path / "empty_item_parent"
      (empty_item_parent / "BQAA_BQCA_Analytics.Report").mkdir(parents=True)
      notes_file = (
          empty_item_parent / "BQAA_BQCA_Analytics.Report" / "notes.txt"
      )
      notes_file.write_text("x", encoding="utf-8")
      (empty_item_parent / "BQAA_BQCA_Analytics.SemanticModel").write_text(
          "", encoding="utf-8"
      )
      empty_item_errs = val_mod.validate_json_schemas(
          empty_item_parent, schemas_dir
      )
      assert any(
          "BQAA_BQCA_Analytics.SemanticModel: directory missing" in e
          for e in empty_item_errs
      ), empty_item_errs
      assert any(
          "BQAA_BQCA_Analytics.Report: missing definition.pbir" in e
          for e in empty_item_errs
      ), empty_item_errs

      # Subtree with only skipped files or malformed JSON returns error strings.
      lock_only = tmp_path / "definition"
      lock_only.mkdir()
      (lock_only / "pbir_schemas.lock.json").write_text("{}", encoding="utf-8")
      lock_only_errs = val_mod.validate_json_schemas(lock_only, schemas_dir)
      assert any(
          "no Power BI JSON or theme files found" in e for e in lock_only_errs
      ), lock_only_errs

      malformed_sub = tmp_path / "malformed_sub" / "definition"
      malformed_sub.mkdir(parents=True)
      (malformed_sub / "arr.json").write_text("[]", encoding="utf-8")
      (malformed_sub / "list_schema.json").write_text(
          json.dumps({"$schema": ["bad"]}), encoding="utf-8"
      )
      (malformed_sub / "broken.json").write_text("{not-json", encoding="utf-8")
      mal_sub_errs = val_mod.validate_json_schemas(malformed_sub, schemas_dir)
      assert any(
          "expected JSON object" in e for e in mal_sub_errs
      ), mal_sub_errs
      assert any(
          "$schema must be a string" in e for e in mal_sub_errs
      ), mal_sub_errs
      assert any("invalid JSON" in e for e in mal_sub_errs), mal_sub_errs

      # Empty or unrelated directory fails closed.
      empty_dir = tmp_path / "empty_dir"
      empty_dir.mkdir()
      (empty_dir / "__MACOSX").mkdir()
      (empty_dir / "__MACOSX" / "ignore.json").write_text(
          "{}", encoding="utf-8"
      )
      empty_errs = val_mod.validate_json_schemas(empty_dir, schemas_dir)
      assert any("directories missing" in e for e in empty_errs), empty_errs

      # Dual-profile auto-detection through validate_json_schemas (no profile)
      # catches corrupted BQCA report, .pbip, and theme with item prefixes.
      bqca_rep = (
          tmp_pbi / "BQAA_BQCA_Analytics.Report" / "definition" / "report.json"
      )
      bqca_orig = bqca_rep.read_text(encoding="utf-8")
      bqca_obj = json.loads(bqca_orig)
      bqca_obj["$schema"] = "https://bogus.example.test/bqca-schema"
      bqca_rep.write_text(
          json.dumps(bqca_obj, indent=2) + "\n", encoding="utf-8"
      )
      auto_bqca_errs = val_mod.validate_json_schemas(tmp_pbi, schemas_dir)
      assert any(
          "BQAA_BQCA_Analytics.Report/" in e and "not in pinned lock" in e
          for e in auto_bqca_errs
      ), auto_bqca_errs
      all_bqca_errs = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="all"
      )
      assert any(
          "BQAA_BQCA_Analytics.Report/" in e and "not in pinned lock" in e
          for e in all_bqca_errs
      ), all_bqca_errs
      bqca_rep.write_text(bqca_orig, encoding="utf-8")

      bqca_dual_pbip = tmp_pbi / "BQAA_BQCA_Analytics.pbip"
      bqca_dual_pbip_orig = bqca_dual_pbip.read_text(encoding="utf-8")
      bqca_dual_pbip.write_text(
          json.dumps({"version": "1.0"}), encoding="utf-8"
      )
      auto_pbip_errs = val_mod.validate_json_schemas(tmp_pbi, schemas_dir)
      assert any(
          "BQAA_BQCA_Analytics.pbip: missing $schema" in e
          for e in auto_pbip_errs
      ), auto_pbip_errs
      bqca_dual_pbip.write_text(bqca_dual_pbip_orig, encoding="utf-8")

      bqca_dual_theme = (
          tmp_pbi
          / "BQAA_BQCA_Analytics.Report"
          / "StaticResources"
          / "RegisteredResources"
          / "BQAA.json"
      )
      bqca_dual_theme_orig = bqca_dual_theme.read_text(encoding="utf-8")
      bqca_dual_theme.write_text(json.dumps({"name": "Bad"}), encoding="utf-8")
      auto_theme_errs = val_mod.validate_json_schemas(tmp_pbi, schemas_dir)
      bqca_theme_missing = (
          "BQAA_BQCA_Analytics.Report/"
          "StaticResources/RegisteredResources/BQAA.json: Theme missing key"
      )
      assert any(
          bqca_theme_missing in e for e in auto_theme_errs
      ), auto_theme_errs
      bqca_dual_theme.write_text(bqca_dual_theme_orig, encoding="utf-8")

      adk_rep = (
          tmp_pbi / "BQAA_Agent_Analytics.Report" / "definition" / "report.json"
      )
      adk_orig = adk_rep.read_text(encoding="utf-8")
      adk_obj = json.loads(adk_orig)
      adk_obj["$schema"] = "https://bogus.example.test/adk-schema"
      adk_rep.write_text(json.dumps(adk_obj, indent=2) + "\n", encoding="utf-8")
      auto_adk_errs = val_mod.validate_json_schemas(tmp_pbi, schemas_dir)
      assert any(
          "BQAA_Agent_Analytics.Report/" in e and "not in pinned lock" in e
          for e in auto_adk_errs
      ), auto_adk_errs
      all_adk_errs = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="all"
      )
      assert any(
          "BQAA_Agent_Analytics.Report/" in e and "not in pinned lock" in e
          for e in all_adk_errs
      ), all_adk_errs
      subtree_errs = val_mod.validate_json_schemas(adk_def, schemas_dir)
      assert any("not in pinned lock" in e for e in subtree_errs), subtree_errs
      adk_rep.write_text(adk_orig, encoding="utf-8")

      # Removing a single item dir or .pbip file is caught individually.
      bqca_pbip = tmp_pbi / "BQAA_BQCA_Analytics.pbip"
      bqca_pbip_orig = bqca_pbip.read_text(encoding="utf-8")
      bqca_pbip.write_text(json.dumps({"version": "1.0"}), encoding="utf-8")
      no_schema_pbip_errs = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="bqca"
      )
      assert any(
          "BQAA_BQCA_Analytics.pbip: missing $schema" in e
          for e in no_schema_pbip_errs
      ), no_schema_pbip_errs
      bqca_pbip.unlink()
      missing_pbip_errs = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="all"
      )
      assert any(
          "BQAA_BQCA_Analytics.pbip: file missing" in e
          for e in missing_pbip_errs
      ), missing_pbip_errs
      bqca_pbip.write_text(bqca_pbip_orig, encoding="utf-8")

      shutil.rmtree(tmp_pbi / "BQAA_BQCA_Analytics.Report")
      only_rep_missing = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="all"
      )
      assert any(
          "BQAA_BQCA_Analytics.Report: directory missing" in e
          for e in only_rep_missing
      ), only_rep_missing

      shutil.copytree(
          POWER_BI / "BQAA_BQCA_Analytics.Report",
          tmp_pbi / "BQAA_BQCA_Analytics.Report",
      )
      shutil.rmtree(tmp_pbi / "BQAA_BQCA_Analytics.SemanticModel")
      only_model_missing = val_mod.validate_schemas(
          schemas_dir, power_bi_root=tmp_pbi, profile="bqca"
      )
      assert any(
          "BQAA_BQCA_Analytics.SemanticModel: directory missing" in e
          for e in only_model_missing
      ), only_model_missing

    # Missing locked schema file returns collected error list instead of
    # raising FileNotFoundError inside _build_registry.
    broken_schemas = tmp_path / "broken_schemas"
    shutil.copytree(schemas_dir, broken_schemas)
    dropped_schema = lock_entries[0]["path"]
    (broken_schemas / dropped_schema).unlink()
    with mock.patch.object(val_mod, "_load_lock", return_value=fake_lock):
      missing_schema_errs = val_mod.validate_schemas(
          broken_schemas, power_bi_root=solo_bqca, profile="bqca"
      )
    assert missing_schema_errs == [f"Schema file missing: {dropped_schema}"]

  @pytest.mark.parametrize(
      "case",
      [
          "escaped_resource",
          "additional_themes",
          "project_profile",
          "marker_stat",
          "theme_target_alias",
      ],
  )
  def test_custom_theme_validation_hardening(self, tmp_path, case):
    validator_path = Path(
        os.environ.get("BQAA_VALIDATOR_UNDER_TEST", TOOLS / "validate_pbip.py")
    )
    spec = importlib.util.spec_from_file_location(
        f"test_custom_theme_validation_{case}", validator_path
    )
    assert spec is not None and spec.loader is not None
    val_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(val_mod)

    report = tmp_path / "Test.Report"
    shutil.copytree(val_mod.BQCA_REPORT_DIR, report)
    schemas_dir = tmp_path / "schemas"

    with (
        mock.patch.object(val_mod, "_load_lock", return_value={"files": []}),
        mock.patch.object(val_mod, "_build_registry", return_value=None),
    ):
      if case == "escaped_resource":
        sentinel = "https://outside.invalid/SECRET_SENTINEL"
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"$schema": sentinel}), encoding="utf-8")
        escape = (
            report / "StaticResources" / "RegisteredResources" / "escape.json"
        )
        try:
          escape.symlink_to(outside)
        except OSError:
          pytest.skip("symlinks are unavailable")
        report_json = report / "definition" / "report.json"
        report_obj = json.loads(report_json.read_text(encoding="utf-8"))
        report_obj["resourcePackages"][0]["items"].append(
            {"name": "Escape", "path": "escape.json", "type": "Image"}
        )
        report_json.write_text(json.dumps(report_obj), encoding="utf-8")
        errors = val_mod.validate_json_schemas(report, schemas_dir)
        assert any("declared resource escapes" in e for e in errors), errors
        assert not any("SECRET_SENTINEL" in e for e in errors), errors

      elif case == "additional_themes":
        report_json = report / "definition" / "report.json"
        report_obj = json.loads(report_json.read_text(encoding="utf-8"))
        resources = report / "StaticResources" / "RegisteredResources"
        malformed = {"name": "Extra", "dataColors": [None]}
        for name, filename in (
            ("ExtraLower", "extra.json"),
            ("ExtraUpper", "Extra.JSON"),
            (None, "Unnamed.JSON"),
        ):
          item = {"path": filename, "type": "CustomTheme"}
          if name is not None:
            item["name"] = name
          report_obj["resourcePackages"][0]["items"].append(item)
          (resources / filename).write_text(
              json.dumps(malformed), encoding="utf-8"
          )
        report_json.write_text(json.dumps(report_obj), encoding="utf-8")
        errors = val_mod.validate_json_schemas(report, schemas_dir)
        for filename in ("extra.json", "Extra.JSON", "Unnamed.JSON"):
          matching = [e for e in errors if filename in e]
          assert any("Theme missing key" in e for e in matching), matching
          assert any("invalid hex" in e for e in matching), matching
          assert not any("$schema" in e for e in matching), matching

      elif case == "project_profile":
        project = tmp_path / "project"
        project.mkdir()
        stem = "BQAA_Agent_Analytics"
        shutil.copy2(
            val_mod.POWER_BI_ROOT / f"{stem}.pbip",
            project / f"{stem}.pbip",
        )
        shutil.copytree(
            val_mod.POWER_BI_ROOT / f"{stem}.SemanticModel",
            project / f"{stem}.SemanticModel",
        )
        shutil.rmtree(report)
        try:
          (project / f"{stem}.Report").symlink_to(
              val_mod.BQCA_REPORT_DIR, target_is_directory=True
          )
        except OSError:
          pytest.skip("symlinks are unavailable")
        errors = val_mod.validate_json_schemas(
            project, schemas_dir, profile="adk"
        )
        assert any("conflicting item profiles" in e for e in errors), errors

      elif case == "marker_stat":
        orig_is_file = Path.is_file

        def _is_file_definition_pbir_eacces(path):
          if path.name == "definition.pbir":
            raise PermissionError("EACCES")
          return orig_is_file(path)

        with mock.patch.object(
            Path, "is_file", _is_file_definition_pbir_eacces
        ):
          errors = val_mod.validate_json_schemas(report, schemas_dir)
        assert any(
            "invalid marker path definition.pbir" in e for e in errors
        ), errors

      else:
        page = report / "definition" / "pages" / "prompt-details" / "page.json"
        page.unlink()
        try:
          page.symlink_to(
              report / "StaticResources" / "RegisteredResources" / "BQAA.json"
          )
        except OSError:
          pytest.skip("symlinks are unavailable")
        errors = val_mod.validate_json_schemas(report, schemas_dir)
        assert any(
            "definition/pages/prompt-details/page.json" in e and "$schema" in e
            for e in errors
        ), errors

  def test_bqca_drillthrough_excludes_model_version_and_event_type(self):
    page_path = (
        POWER_BI
        / "BQAA_BQCA_Analytics.Report"
        / "definition"
        / "pages"
        / "prompt-details"
        / "page.json"
    )
    page_obj = json.loads(page_path.read_text(encoding="utf-8"))
    assert page_obj["pageBinding"].get("acceptsFilterContext") == "None"
    dt_props = [
        p["fieldExpr"]["Column"]["Property"]
        for p in page_obj["pageBinding"]["parameters"]
    ]
    assert dt_props == [
        "data_agent_id",
        "persona",
        "fast_path_label",
        "Date",
    ]
    filter_props = [
        f["field"]["Column"]["Property"]
        for f in page_obj["filterConfig"]["filters"]
    ]
    assert "model_version" not in filter_props
    assert "event_type" not in filter_props
    cfg_text = (POWER_BI / "docs" / "configurator.mjs").read_text(
        encoding="utf-8"
    )
    drill_line = next(
        line
        for line in cfg_text.splitlines()
        if "Prompt Details (Hidden)" in line
    )
    assert "model version" not in drill_line.lower()
    assert "event type" not in drill_line.lower()

  def test_bqca_prompt_details_preserves_prompts_under_active_filters(self):
    report_def = POWER_BI / "BQAA_BQCA_Analytics.Report" / "definition"
    report_obj = json.loads(
        (report_def / "report.json").read_text(encoding="utf-8")
    )
    dt_dir = report_def / "pages" / "prompt-details"
    dt_page = json.loads((dt_dir / "page.json").read_text(encoding="utf-8"))

    # Discover each slicer on Prompt Details -> its syncGroup + column property.
    slicer_fields: dict[str, tuple[str, str]] = {}
    for vdir in sorted((dt_dir / "visuals").iterdir()):
      if not vdir.is_dir() or not vdir.name.startswith("slicer-"):
        continue
      vobj = json.loads((vdir / "visual.json").read_text(encoding="utf-8"))
      vis = vobj["visual"]
      group = vis["syncGroup"]["groupName"]
      proj = vis["query"]["queryState"]["Values"]["projections"][0]
      prop = proj["field"]["Column"]["Property"]
      slicer_fields[vdir.name] = (group, prop)

    # Multi-event BQCA turns: prompt on USER_MESSAGE_RECEIVED, model/tokens on
    # LLM_RESPONSE, SQL on AGENT_RESPONSE, error on LLM_ERROR.
    rows = [
        {
            "data_agent_id": "sales-agent",
            "event_type": "USER_MESSAGE_RECEIVED",
            "model_version": None,
            "user_prompt_text": "Top 5 products by revenue",
            "extracted_sql": None,
            "error_message": None,
        },
        {
            "data_agent_id": "sales-agent",
            "event_type": "LLM_RESPONSE",
            "model_version": "model-alpha",
            "user_prompt_text": None,
            "extracted_sql": None,
            "error_message": None,
        },
        {
            "data_agent_id": "sales-agent",
            "event_type": "AGENT_RESPONSE",
            "model_version": None,
            "user_prompt_text": None,
            "extracted_sql": "SELECT product FROM sales LIMIT 5",
            "error_message": None,
        },
        {
            "data_agent_id": "sales-agent",
            "event_type": "LLM_ERROR",
            "model_version": None,
            "user_prompt_text": None,
            "extracted_sql": None,
            "error_message": "DEADLINE_EXCEEDED",
        },
        {
            "data_agent_id": "ops-agent",
            "event_type": "USER_MESSAGE_RECEIVED",
            "model_version": None,
            "user_prompt_text": "Open incidents",
            "extracted_sql": None,
            "error_message": None,
        },
    ]

    def _eval_inspector(
        rep_json,
        page_json,
        *,
        active_slicer_by_group,
        active_page_filters,
        drill_prop,
        drill_val,
    ):
      no_filter_slicers = {
          i["source"]
          for i in page_json.get("visualInteractions", [])
          if i.get("target") == "prompt-inspector-table"
          and i.get("type") == "NoFilter"
      }
      report_props = {
          f["field"]["Column"]["Property"]
          for f in rep_json.get("filterConfig", {}).get("filters", [])
      }
      dt_bound_props = {
          p["fieldExpr"]["Column"]["Property"]
          for p in page_json.get("pageBinding", {}).get("parameters", [])
      }
      accepts_ctx = (
          page_json.get("pageBinding", {}).get("acceptsFilterContext") != "None"
      )
      out = []
      for row in rows:
        if drill_prop in dt_bound_props and row.get(drill_prop) != drill_val:
          continue
        skip = False
        for sname, (group, prop) in slicer_fields.items():
          if sname in no_filter_slicers:
            continue
          if group in active_slicer_by_group:
            if row.get(prop) != active_slicer_by_group[group]:
              skip = True
              break
        if skip:
          continue
        for prop, val in active_page_filters.items():
          if (prop in report_props or accepts_ctx) and row.get(prop) != val:
            skip = True
            break
        if not skip:
          out.append(row)
      return out

    def _chart_category_prop(page_slug: str, chart_id: str) -> str:
      vpath = (
          report_def
          / "pages"
          / page_slug
          / "visuals"
          / chart_id
          / "visual.json"
      )
      vobj = json.loads(vpath.read_text(encoding="utf-8"))
      proj = vobj["visual"]["query"]["queryState"]["Category"]["projections"][0]
      return proj["field"]["Column"]["Property"]

    dt_bound_set = {
        p["fieldExpr"]["Column"]["Property"]
        for p in dt_page["pageBinding"]["parameters"]
    }
    err_chart_cat = _chart_category_prop("errors", "chart_errors_by_agent")
    tok_chart_cat = _chart_category_prop(
        "token-consumption", "chart_tokens_by_agent"
    )
    assert err_chart_cat in dt_bound_set
    assert tok_chart_cat in dt_bound_set

    # Scenario 1: Active Event Type = LLM_ERROR on Errors page, drill on chart.
    err_rows = _eval_inspector(
        report_obj,
        dt_page,
        active_slicer_by_group={"bqca-event-type": "LLM_ERROR"},
        active_page_filters={},
        drill_prop=err_chart_cat,
        drill_val="sales-agent",
    )
    assert any(r["user_prompt_text"] for r in err_rows)
    assert any(r["extracted_sql"] for r in err_rows)
    assert any(r["error_message"] == "DEADLINE_EXCEEDED" for r in err_rows)
    assert all(r["data_agent_id"] == "sales-agent" for r in err_rows)

    # Scenario 2: Active page-scoped model_version filter, drill on chart.
    tok_page = json.loads(
        (report_def / "pages" / "token-consumption" / "page.json").read_text(
            encoding="utf-8"
        )
    )
    tok_props = [
        f["field"]["Column"]["Property"]
        for f in tok_page.get("filterConfig", {}).get("filters", [])
    ]
    assert "model_version" in tok_props
    model_rows = _eval_inspector(
        report_obj,
        dt_page,
        active_slicer_by_group={},
        active_page_filters={"model_version": "model-alpha"},
        drill_prop=tok_chart_cat,
        drill_val="sales-agent",
    )
    assert any(r["user_prompt_text"] for r in model_rows)
    assert any(r["extracted_sql"] for r in model_rows)

    # Prove the simulation catches regressions if either protection is removed.
    broken_no_nf = {**dt_page, "visualInteractions": []}
    broken_err_rows = _eval_inspector(
        report_obj,
        broken_no_nf,
        active_slicer_by_group={"bqca-event-type": "LLM_ERROR"},
        active_page_filters={},
        drill_prop=err_chart_cat,
        drill_val="sales-agent",
    )
    assert not any(r["user_prompt_text"] for r in broken_err_rows)
    assert not any(r["extracted_sql"] for r in broken_err_rows)

    extra_model_filter = {"field": {"Column": {"Property": "model_version"}}}
    broken_filters = report_obj["filterConfig"]["filters"] + [
        extra_model_filter
    ]
    broken_report_model = {
        **report_obj,
        "filterConfig": {"filters": broken_filters},
    }
    broken_model_rows = _eval_inspector(
        broken_report_model,
        dt_page,
        active_slicer_by_group={},
        active_page_filters={"model_version": "model-alpha"},
        drill_prop="data_agent_id",
        drill_val="sales-agent",
    )
    assert not any(r["user_prompt_text"] for r in broken_model_rows)
    assert not any(r["extracted_sql"] for r in broken_model_rows)

  def test_validate_bqca_schemas_when_schemas_dir_available(self):
    schemas_dir = os.environ.get("BQAA_POWER_BI_SCHEMAS_DIR")
    if not schemas_dir:
      pytest.skip("BQAA_POWER_BI_SCHEMAS_DIR not set")
    val_mod = _load_tool_module("validate_pbip")
    assert (
        val_mod.validate_schemas(
            schemas_dir, power_bi_root=POWER_BI, profile="bqca"
        )
        == []
    )
    assert (
        val_mod.validate_schemas(
            schemas_dir, power_bi_root=POWER_BI, profile="all"
        )
        == []
    )

  def test_validate_pbip_cli_no_schemas_bqca_and_all(self):
    for profile in ("bqca", "all"):
      proc = subprocess.run(
          [
              sys.executable,
              str(TOOLS / "validate_pbip.py"),
              "--no-schemas",
              "--profile",
              profile,
          ],
          cwd=str(ROOT),
          capture_output=True,
          text=True,
          check=False,
      )
      assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

  def test_bqca_report_visual_types_and_zero_tool_pages(self):
    pages_dir = POWER_BI / "BQAA_BQCA_Analytics.Report" / "definition" / "pages"
    page_dirs = sorted(p.name for p in pages_dir.iterdir() if p.is_dir())
    assert "tool-usage" not in page_dirs
    assert len(page_dirs) == 8  # 7 visible pages + hidden prompt-details

    daily_tokens = json.loads(
        (
            pages_dir
            / "token-consumption"
            / "visuals"
            / "chart_tokens_over_time"
            / "visual.json"
        ).read_text(encoding="utf-8")
    )
    assert daily_tokens["visual"]["visualType"] == "clusteredColumnChart"
    y_measures = [
        p["nativeQueryRef"]
        for p in daily_tokens["visual"]["query"]["queryState"]["Y"][
            "projections"
        ]
    ]
    assert y_measures == ["Input Tokens", "Output Tokens", "Thinking Tokens"]

    fast_path = json.loads(
        (
            pages_dir
            / "latency-and-fast-path"
            / "visuals"
            / "chart_fast_path_pie"
            / "visual.json"
        ).read_text(encoding="utf-8")
    )
    assert fast_path["visual"]["visualType"] == "donutChart"

    agent_table = json.loads(
        (
            pages_dir
            / "data-agents-and-turns"
            / "visuals"
            / "chart_events_by_agent"
            / "visual.json"
        ).read_text(encoding="utf-8")
    )
    assert agent_table["visual"]["visualType"] == "tableEx"
    assert [
        p["nativeQueryRef"]
        for p in agent_table["visual"]["query"]["queryState"]["Values"][
            "projections"
        ]
    ] == [
        "data_agent_id",
        "Total Turns",
        "Avg Turn Latency (ms)",
        "Total Tokens",
        "Error Events (3-Condition)",
    ]


class TestBqcaCliAndDeploy:
  """Verify CLI zip packaging, flag guards, and Fabric dry-run deploy."""

  def test_cli_output_zip_bqca_defaults_and_rewrites(self, tmp_path):
    out_zip = tmp_path / "bqca.zip"
    proc = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "generate_pbip.py"),
            "--output-zip",
            str(out_zip),
            "--profile",
            "bqca",
            "--project",
            "my-org-proj-99",
            "--dataset",
            "prod_bqca",
            "--billing-project",
            "my-billing-proj-99",
            "--window-end",
            "2026-10-08",
            "--lookback-days",
            "30",
            "--use-storage-api",
            "false",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    with zipfile.ZipFile(out_zip) as zf:
      names = zf.namelist()
      assert len(names) == 114
      assert all(n.startswith("BQAA_BQCA_Analytics/") for n in names)
      expr = zf.read(f"BQAA_BQCA_Analytics/{BQCA_EXPR_KEY}").decode("utf-8")
      assert 'expression BQAA_ProjectId = "my-org-proj-99" meta' in expr
      assert 'expression BQAA_DatasetId = "prod_bqca" meta' in expr
      assert (
          'expression BQAA_TableId = "bqca_prompt_response_logs" meta' in expr
      )
      assert (
          'expression BQAA_BillingProjectId = "my-billing-proj-99" meta' in expr
      )
      assert 'expression BQAA_WindowEndDate = "2026-10-08" meta' in expr
      assert "expression BQAA_LookbackDays = 30 meta" in expr
      assert "expression BQAA_UseStorageApi = false meta" in expr

  @pytest.mark.parametrize("profile", ["adk", "bqca"])
  def test_write_pbip_zip_rejects_explicit_none_table(self, tmp_path, profile):
    gen_mod = _load_tool_module("generate_pbip")
    hints = typing.get_type_hints(gen_mod.write_pbip_zip)
    assert "table" in hints
    with pytest.raises(ValueError, match="table ID"):
      gen_mod.write_pbip_zip(
          tmp_path / f"{profile}.zip",
          table=None,
          profile=profile,
      )

  @pytest.mark.parametrize(
      "args, expected",
      [
          (
              ["--print-sql", "--profile", "all", "--window-end", "2026-10-08"],
              "--profile all is only valid with --write or --check",
          ),
          (
              ["--output-zip", "out.zip", "--profile", "all"],
              "--profile all is only valid with --write or --check",
          ),
          (
              ["--write", "--profile", "bqca", "--accept-oracle-changes"],
              "--accept-oracle-changes is only valid with --profile adk/all",
          ),
      ],
  )
  def test_cli_flag_combinations_rejected(self, args, expected):
    proc = subprocess.run(
        [sys.executable, str(TOOLS / "generate_pbip.py"), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert expected in proc.stderr

  def test_deploy_fabric_bqca_explicit_and_autodetect(self, tmp_path):
    proc = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "deploy_fabric.py"),
            "--workspace-id",
            "11111111-1111-1111-1111-111111111111",
            "--project-dir",
            str(POWER_BI),
            "--profile",
            "bqca",
            "--dry-run",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Semantic Model parts (7):" in proc.stdout
    assert "Report parts (104):" in proc.stdout

    # Auto-detect BQCA when a standalone extracted BQCA folder is passed.
    solo = tmp_path / "BQAA_BQCA_Analytics"
    shutil.copytree(
        POWER_BI / "BQAA_BQCA_Analytics.SemanticModel",
        solo / "BQAA_BQCA_Analytics.SemanticModel",
    )
    shutil.copytree(
        POWER_BI / "BQAA_BQCA_Analytics.Report",
        solo / "BQAA_BQCA_Analytics.Report",
    )
    auto = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "deploy_fabric.py"),
            "--workspace-id",
            "11111111-1111-1111-1111-111111111111",
            "--project-dir",
            str(solo),
            "--dry-run",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert auto.returncode == 0, auto.stderr
    assert "Semantic Model parts (7):" in auto.stdout
    assert "Report parts (104):" in auto.stdout

  def test_deploy_fabric_preserves_explicit_empty_display_name(self):
    deploy_mod = _load_tool_module("deploy_fabric")
    seen_names: list[str] = []

    def _fake_deploy_item(
        token, workspace_id, item_type, parts, display_name, update
    ):
      del token, workspace_id, parts, update
      seen_names.append(display_name)
      return (
          "22222222-2222-2222-2222-222222222222"
          if item_type == "semanticModels"
          else "33333333-3333-3333-3333-333333333333"
      )

    argv = [
        "--workspace-id",
        "11111111-1111-1111-1111-111111111111",
        "--project-dir",
        str(POWER_BI),
        "--profile",
        "bqca",
        "--display-name",
        "",
    ]
    with (
        mock.patch.object(deploy_mod, "get_token", return_value="tok"),
        mock.patch.object(
            deploy_mod, "deploy_item", side_effect=_fake_deploy_item
        ),
    ):
      rc = deploy_mod.main(argv)
    assert rc == 0
    assert seen_names == ["", ""]


class TestBqcaWebConfigurator:
  """Verify the browser ADK/BQCA toggle, setup link, and ZIP packager."""

  def test_bqca_browser_rewrite_matches_python_generator(self):
    gen_mod = _load_tool_module("generate_pbip")
    out = _run_node_bqca(
        r"""
const exprKey = cfg.PROFILE_META.bqca.expressionsKey;
const base = bqcaBundle[exprKey];
const custom = cfg.buildCustomPbipBundle(bqcaBundle, data.config, "bqca");
emit({
  base,
  rewritten: custom[exprKey],
  fileCount: Object.keys(custom).length,
  cliZip: cfg.buildCliZipCommand(data.config),
  fabricDeploy: cfg.buildFabricDeployCommand(data.config),
});
""",
        data={
            "config": {
                "profile": "bqca",
                "tableId": "my-org-proj-99.prod_bqca.bqca_prompt_response_logs",
                "billingProject": "my-billing-proj-99",
                "windowEndDate": "2026-10-08",
                "lookbackDays": 30,
                "useStorageApi": False,
            }
        },
    )
    expected = gen_mod.rewrite_expressions_parameters(
        out["base"],
        project="my-org-proj-99",
        dataset="prod_bqca",
        table="bqca_prompt_response_logs",
        billing_project="my-billing-proj-99",
        window_end="2026-10-08",
        lookback_days=30,
        use_storage_api=False,
    )
    assert out["rewritten"] == expected
    assert out["fileCount"] == 114
    assert "--profile bqca" in out["cliZip"]
    expected_zip = (
        "BQAA_BQCA_Analytics_my-org-proj-99_prod_bqca_"
        "bqca_prompt_response_logs.zip"
    )
    assert expected_zip in out["cliZip"]
    assert "--profile bqca" in out["fabricDeploy"]
    assert '--display-name "BQAA BQCA Analytics"' in out["fabricDeploy"]

  def test_bqca_toggle_and_fragment_link_round_trip(self):
    out = _run_node_bqca(
        r"""
const page1 = mountBqcaPage("https://example.test/power-bi/");
await page1.els["profile-bqca"].fire("click");
page1.els["table-id"].value = "my-org-proj-99.prod_bqca.bqca_prompt_response_logs";
await page1.els["table-id"].fire("input");
await page1.els["copy-link"].fire("click");
const copiedUrl = page1.copied[0];

const page2 = mountBqcaPage(copiedUrl);
const stepPbipBqca = page2.els["step-pbip-file"].textContent;
const stepModelBqca = page2.els["step-model-dir"].textContent;
const stepReportBqca = page2.els["step-report-dir"].textContent;
const stepOpenPbipBqca = page2.els["step-open-pbip-file"].textContent;
await page2.els["download-pbip"].fire("click");
const pageZip = new Uint8Array(await page2.blobs[0].arrayBuffer());
const direct = cfg.buildPkZip(
  cfg.buildCustomPbipBundle(
    bqcaBundle,
    { tableId: "my-org-proj-99.prod_bqca.bqca_prompt_response_logs" },
    "bqca",
  ),
  "BQAA_BQCA_Analytics",
);

await page2.els["profile-adk"].fire("click");

emit({
  copiedUrl,
  bqcaPressed1: page1.els["profile-bqca"].getAttribute("aria-pressed"),
  adkHidden1: page1.els["preview-adk"].hidden,
  bqcaHidden1: page1.els["preview-bqca"].hidden,
  bqcaTabCount: page1.els["bqca-page-tabs"].children.length,
  downloadName: page2.anchors[0].download,
  stepPbipBqca,
  stepModelBqca,
  stepReportBqca,
  stepOpenPbipBqca,
  pageZipSha: sha256(pageZip),
  directZipSha: sha256(direct),
  afterSwitchBackAdkPressed: page2.els["profile-adk"].getAttribute("aria-pressed"),
  afterSwitchBackPreviewAdkHidden: page2.els["preview-adk"].hidden,
  stepPbipAdk: page2.els["step-pbip-file"].textContent,
});
"""
    )
    parsed = urllib.parse.urlsplit(out["copiedUrl"])
    assert parsed.query == ""
    assert urllib.parse.parse_qs(parsed.fragment, strict_parsing=True) == {
        "profile": ["bqca"],
        "project": ["my-org-proj-99"],
        "dataset": ["prod_bqca"],
        "table": ["bqca_prompt_response_logs"],
    }
    assert out["bqcaPressed1"] == "true"
    assert out["adkHidden1"] is True
    assert out["bqcaHidden1"] is False
    assert out["bqcaTabCount"] == 7
    assert out["downloadName"] == (
        "BQAA_BQCA_Analytics_my-org-proj-99_prod_bqca_"
        "bqca_prompt_response_logs.zip"
    )
    assert out["stepPbipBqca"] == "BQAA_BQCA_Analytics.pbip"
    assert out["stepModelBqca"] == "BQAA_BQCA_Analytics.SemanticModel/"
    assert out["stepReportBqca"] == "BQAA_BQCA_Analytics.Report/"
    assert out["stepOpenPbipBqca"] == "BQAA_BQCA_Analytics.pbip"
    assert out["pageZipSha"] == out["directZipSha"]
    assert out["afterSwitchBackAdkPressed"] == "true"
    assert out["afterSwitchBackPreviewAdkHidden"] is False
    assert out["stepPbipAdk"] == "BQAA_Agent_Analytics.pbip"

  def test_placeholder_commands_omit_internal_test_project_and_switch_for_bqca(
      self,
  ):
    script = r"""
const page = mountBqcaPage("https://example.test/power-bi/");
const adkCliZip = page.els["cli-zip-cmd"].textContent;
const adkFabricDeploy = page.els["fabric-deploy-cmd"].textContent;
await page.els["profile-bqca"].fire("click");
emit({
  adkCliZip,
  adkFabricDeploy,
  bqcaTableVal: page.els["table-id"].value,
  bqcaDownloadDisabled: page.els["download-pbip"].disabled,
  bqcaCliZip: page.els["cli-zip-cmd"].textContent,
  bqcaFabricDeploy: page.els["fabric-deploy-cmd"].textContent,
});
"""
    out = _run_node_bqca(script)
    assert "--project my-project" in out["adkCliZip"]
    assert "--dataset my_dataset" in out["adkCliZip"]
    assert "--table agent_events" in out["adkCliZip"]
    assert "test-project-0728-467323" not in out["adkCliZip"]
    assert "bqaa_fixture_adk_1_27_0" not in out["adkCliZip"]
    assert out["bqcaTableVal"] == ""
    assert out["bqcaDownloadDisabled"] is True
    assert "--project my-project" in out["bqcaCliZip"]
    assert "--dataset my_dataset" in out["bqcaCliZip"]
    assert "--table bqca_prompt_response_logs" in out["bqcaCliZip"]
    assert "test-project-0728-467323" not in out["bqcaCliZip"]
    assert "bqaa_fixture_adk_1_27_0" not in out["bqcaCliZip"]
    assert "--profile bqca" in out["bqcaFabricDeploy"]

  def test_bqca_switch_after_invalid_input_updates_commands(self):
    out = _run_node_bqca(
        r"""
const page = mountBqcaPage("https://example.test/power-bi/");
page.els["table-id"].value = "not-a-three-part-table";
await page.els["table-id"].fire("input");
await page.els["profile-bqca"].fire("click");
emit({
  downloadDisabled: page.els["download-pbip"].disabled,
  cliZip: page.els["cli-zip-cmd"].textContent,
  fabricDeploy: page.els["fabric-deploy-cmd"].textContent,
});
"""
    )
    assert out["downloadDisabled"] is True
    assert "--profile bqca" in out["cliZip"]
    assert "--table bqca_prompt_response_logs" in out["cliZip"]
    assert "agent_events" not in out["cliZip"]
    assert "--profile bqca" in out["fabricDeploy"]
    assert "BQAA BQCA Analytics" in out["fabricDeploy"]

  def test_validate_power_bi_config_preserves_normalized_profile_for_builders(
      self,
  ):
    out = _run_node_bqca(
        r"""
const pageUrl = "https://example.test/power-bi/";
const combined = { ...adkBundle, ...bqcaBundle };
const adkExprKey = cfg.PROFILE_META.adk.expressionsKey;
const bqcaExprKey = cfg.PROFILE_META.bqca.expressionsKey;

const rawBqca = {
  profile: "  BQCA ",
  tableId: "my-org-proj-99.prod_bqca.bqca_prompt_response_logs",
  billingProject: "my-billing-proj-99",
  windowEndDate: "2026-10-08",
  lookbackDays: 30,
  useStorageApi: false,
};
const validBqca = cfg.validatePowerBIConfig(rawBqca);

const rawAdk = {
  profile: "ADK",
  tableId: "my-org-proj-99.prod_adk.agent_events",
};
const validAdk = cfg.validatePowerBIConfig(rawAdk);

const rawOmitted = {
  tableId: "my-org-proj-99.prod_bqca.bqca_prompt_response_logs",
};
const validOmitted = cfg.validatePowerBIConfig(rawOmitted);

const bqcaBundleRaw = cfg.buildCustomPbipBundle(combined, rawBqca);
const bqcaBundleValid = cfg.buildCustomPbipBundle(combined, validBqca);
const adkBundleRaw = cfg.buildCustomPbipBundle(combined, rawAdk);
const adkBundleValid = cfg.buildCustomPbipBundle(combined, validAdk);
const autoBundleRaw = cfg.buildCustomPbipBundle(bqcaBundle, rawOmitted);
const autoBundleValid = cfg.buildCustomPbipBundle(bqcaBundle, validOmitted);

emit({
  bqcaProfile: validBqca.profile,
  adkProfile: validAdk.profile,
  omittedHasProfile: "profile" in validOmitted,
  bqcaUrlRaw: cfg.buildSetupUrl(rawBqca, pageUrl),
  bqcaUrlValid: cfg.buildSetupUrl(validBqca, pageUrl),
  bqcaCliRaw: cfg.buildCliZipCommand(rawBqca),
  bqcaCliValid: cfg.buildCliZipCommand(validBqca),
  bqcaFabricRaw: cfg.buildFabricDeployCommand(rawBqca),
  bqcaFabricValid: cfg.buildFabricDeployCommand(validBqca),
  bqcaBundleMatch: bqcaBundleValid[bqcaExprKey] === bqcaBundleRaw[bqcaExprKey],
  bqcaLeftAdkUntouched: bqcaBundleValid[adkExprKey] === combined[adkExprKey],
  adkUrlMatch:
    cfg.buildSetupUrl(validAdk, pageUrl) === cfg.buildSetupUrl(rawAdk, pageUrl),
  adkCliMatch:
    cfg.buildCliZipCommand(validAdk) === cfg.buildCliZipCommand(rawAdk),
  adkFabricMatch:
    cfg.buildFabricDeployCommand(validAdk) ===
    cfg.buildFabricDeployCommand(rawAdk),
  adkBundleMatch: adkBundleValid[adkExprKey] === adkBundleRaw[adkExprKey],
  autoBundleMatch: autoBundleValid[bqcaExprKey] === autoBundleRaw[bqcaExprKey],
});
"""
    )
    assert out["bqcaProfile"] == "bqca"
    assert out["adkProfile"] == "adk"
    assert out["omittedHasProfile"] is False
    assert out["bqcaUrlValid"] == out["bqcaUrlRaw"]
    assert "profile=bqca" in out["bqcaUrlValid"]
    assert out["bqcaCliValid"] == out["bqcaCliRaw"]
    assert "--profile bqca" in out["bqcaCliValid"]
    assert "BQAA_BQCA_Analytics_" in out["bqcaCliValid"]
    assert out["bqcaFabricValid"] == out["bqcaFabricRaw"]
    assert "--profile bqca" in out["bqcaFabricValid"]
    assert "./BQAA_BQCA_Analytics" in out["bqcaFabricValid"]
    assert out["bqcaBundleMatch"] is True
    assert out["bqcaLeftAdkUntouched"] is True
    assert out["adkUrlMatch"] is True
    assert out["adkCliMatch"] is True
    assert out["adkFabricMatch"] is True
    assert out["adkBundleMatch"] is True
    assert out["autoBundleMatch"] is True

  def test_docs_document_bqca_power_bi_profile(self):
    for rel in (
        "dashboards/power_bi/README.md",
        "dashboards/power_bi/USER_MANUAL.md",
        "dashboards/README.md",
        "README.md",
    ):
      text = (ROOT / rel).read_text(encoding="utf-8")
      assert "--profile bqca" in text, rel
    readme = (POWER_BI / "README.md").read_text(encoding="utf-8")
    readme_norm = " ".join(readme.split())
    assert "`chart_tokens_over_time` at 90 rows" in readme_norm
    hundred_rows_phrase = (
        "`chart_events_by_agent`, `chart_persona_breakdown`, and"
        " `tbl_prompt_response_sql` at 100 rows"
    )
    assert hundred_rows_phrase in readme_norm
    assert "`chart_fast_path_pie` at 10 categories" in readme_norm
    assert "`chart_latency_by_fast_path` at 15 categories" in readme_norm
    assert "all 41 `bqca_events_v1` columns" in readme_norm
    assert "`user_id`" in readme and "`agent_response_text`" in readme
    assert "Row-Level Security" in readme
    manual = (POWER_BI / "USER_MANUAL.md").read_text(encoding="utf-8")
    manual_norm = " ".join(manual.split())
    assert "Row-Level Security" in manual
    assert "all 41 `bqca_events_v1` columns" in manual_norm
    assert "user_prompt_text" in manual
    assert "`user_id`" in manual and "`agent_response_text`" in manual
    index_html = (POWER_BI / "docs" / "index.html").read_text(encoding="utf-8")
    assert "./bqca-pbip-bundle.js" in index_html
    assert 'id="profile-bqca"' in index_html
    assert 'id="preview-bqca"' in index_html
    assert "Row-Level Security" in index_html
    assert "my-gcp-project" not in index_html
    configurator_mjs = (POWER_BI / "docs" / "configurator.mjs").read_text(
        encoding="utf-8"
    )
    assert "my-gcp-project" not in configurator_mjs
    styles_css = (POWER_BI / "docs" / "styles.css").read_text(encoding="utf-8")
    assert ".preset-row" not in styles_css
    assert ".chip-button" not in styles_css
    assert 'aria-current="page"' not in styles_css
    assert ".privacy a" in styles_css
    dark_section = styles_css.split("@media (prefers-color-scheme: dark)", 1)[1]
    assert ".card {" in dark_section
    assert "border-color: var(--line);" in dark_section
    assert "border-color: var(--focus);" in dark_section
