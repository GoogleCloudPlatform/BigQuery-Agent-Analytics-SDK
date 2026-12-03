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

"""Structural and CLI-drift tests for skills/bqaa-dashboard-setup/."""

import pathlib
import re

from typer.testing import CliRunner
import yaml

from bigquery_agent_analytics.cli import app as sdk_app
from bigquery_agent_analytics.cli import bqaa_app

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "bqaa-dashboard-setup"
SKILL_MD = SKILL_DIR / "SKILL.md"
STREAMLIT_REF = SKILL_DIR / "references" / "streamlit.md"
DASHBOARDS_README = ROOT / "dashboards" / "README.md"
ROOT_README = ROOT / "README.md"
STREAMLIT_QUERIES = ROOT / "dashboards" / "streamlit" / "queries.py"

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_VIEW_CALL_RE = re.compile(r'refs\.view\("([a-z0-9_]+)"\)')
_ADK_VIEWS_LIST_RE = re.compile(r"adk_views\s*=\s*\[([^\]]+)\]")
_STRING_LITERAL_RE = re.compile(r'"([a-z0-9_]+)"')


def _parse_frontmatter(path: pathlib.Path) -> dict:
  text = path.read_text(encoding="utf-8")
  match = _FRONTMATTER_RE.match(text)
  assert match, f"Missing YAML frontmatter in {path}"
  data = yaml.safe_load(match.group(1))
  assert isinstance(data, dict), f"Frontmatter must be a mapping in {path}"
  return data


def test_skill_frontmatter_contract():
  fm = _parse_frontmatter(SKILL_MD)
  name = fm.get("name")
  desc = fm.get("description")
  assert name == SKILL_DIR.name
  assert re.fullmatch(r"[a-z0-9-]{1,64}", name)
  assert isinstance(desc, str) and 50 <= len(desc) <= 1024


def test_relative_markdown_links_resolve():
  files = [SKILL_MD, STREAMLIT_REF, DASHBOARDS_README, ROOT_README]
  broken = []
  for doc in files:
    content = doc.read_text(encoding="utf-8")
    for match in _MD_LINK_RE.finditer(content):
      target = match.group(1).strip()
      if target.startswith(("http://", "https://", "#", "mailto:")):
        continue
      rel = target.split("#", 1)[0]
      if not rel:
        continue
      if not (doc.parent / rel).resolve().exists():
        broken.append((str(doc.relative_to(ROOT)), target))
  assert not broken, f"Broken relative Markdown links: {broken}"


def test_dashboard_selector_covers_all_six_shipped_dashboards():
  text = SKILL_MD.read_text(encoding="utf-8")
  expected = [
      "| **Streamlit** |",
      "| **Grafana** |",
      "| **Looker Studio** |",
      "| **Power BI** |",
      "| **Web (React/Vite)** |",
      "| **MCP App (TypeScript)** |",
  ]
  for marker in expected:
    assert marker in text, f"Missing dashboard row in SKILL.md: {marker}"


def test_streamlit_verification_views_match_queries_py():
  queries_src = STREAMLIT_QUERIES.read_text(encoding="utf-8")
  expected_views = set(_VIEW_CALL_RE.findall(queries_src))
  assert expected_views, "Expected refs.view(...) calls in queries.py"

  ref_src = STREAMLIT_REF.read_text(encoding="utf-8")
  matches = _ADK_VIEWS_LIST_RE.findall(ref_src)
  assert len(matches) == 2, (
      "Expected adk_views list in both Step 2a and Step 4 of"
      " references/streamlit.md"
  )
  for raw_list in matches:
    documented_views = set(_STRING_LITERAL_RE.findall(raw_list))
    assert documented_views == expected_views


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def test_cited_cli_flags_exist_in_help():
  runner = CliRunner()
  env = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
  checks = [
      (
          sdk_app,
          ["doctor", "--help"],
          [
              "--project-id",
              "--dataset-id",
              "--table-id",
              "--location",
              "--format",
          ],
      ),
      (
          sdk_app,
          ["views", "create-all", "--help"],
          [
              "--project-id",
              "--dataset-id",
              "--table-id",
              "--prefix",
              "--denied-column",
              "--dry-run",
              "--format",
          ],
      ),
      (
          sdk_app,
          ["list-traces", "--help"],
          [
              "--project-id",
              "--dataset-id",
              "--location",
              "--last",
              "--limit",
              "--format",
          ],
      ),
      (
          sdk_app,
          ["get-trace", "--help"],
          [
              "--project-id",
              "--dataset-id",
              "--trace-id",
              "--location",
              "--format",
          ],
      ),
      (
          bqaa_app,
          ["seed-events", "--help"],
          [
              "--project-id",
              "--dataset-id",
              "--events-table",
              "--scenario",
              "--sessions",
              "--dry-run",
          ],
      ),
  ]
  for cli_app, args, flags in checks:
    res = runner.invoke(cli_app, args, env=env)
    assert res.exit_code == 0, f"{args} failed: {res.output}"
    plain = _ANSI_RE.sub("", res.output)
    for flag in flags:
      assert flag in plain, f"Flag {flag} missing from {args}"
