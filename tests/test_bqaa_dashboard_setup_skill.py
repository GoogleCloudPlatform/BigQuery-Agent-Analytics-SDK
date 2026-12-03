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
import shlex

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
LEGACY_DEMO_README = ROOT / "dashboards" / "legacy_demo" / "README.md"
STREAMLIT_QUERIES = ROOT / "dashboards" / "streamlit" / "queries.py"

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_FENCED_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_VIEW_CALL_RE = re.compile(r"""refs\.view\(\s*(['"])([a-z0-9_]+)\1\s*\)""")
_ADK_VIEWS_LIST_RE = re.compile(r"adk_views\s*=\s*\[([^\]]+)\]")
_STRING_LITERAL_RE = re.compile(r'"([a-z0-9_]+)"')
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_EXPECTED_CLI_GROUPS = (
    ("bq-agent-sdk", ("doctor",)),
    ("bq-agent-sdk", ("views", "create-all")),
    ("bq-agent-sdk", ("list-traces",)),
    ("bq-agent-sdk", ("get-trace",)),
    ("bqaa", ("seed-events",)),
)


def _parse_frontmatter(path: pathlib.Path) -> dict:
  text = path.read_text(encoding="utf-8")
  match = _FRONTMATTER_RE.match(text)
  assert match, f"Missing YAML frontmatter in {path}"
  data = yaml.safe_load(match.group(1))
  assert isinstance(data, dict), f"Frontmatter must be a mapping in {path}"
  return data


def _github_heading_slugs(path: pathlib.Path) -> set[str]:
  slugs: set[str] = set()
  counts: dict[str, int] = {}
  in_fence = False
  for line in path.read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if stripped.startswith("```"):
      in_fence = not in_fence
      continue
    if in_fence:
      continue
    match = _HEADING_RE.match(line)
    if not match:
      continue
    heading = re.sub(r"\s+#+\s*$", "", match.group(2))
    heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
    heading = heading.replace("`", "").strip().lower()
    slug = re.sub(r"[^a-z0-9_\s-]", "", heading).replace(" ", "-")
    idx = counts.get(slug, 0)
    counts[slug] = idx + 1
    slugs.add(slug if idx == 0 else f"{slug}-{idx}")
  return slugs


def _extract_doc_cli_flags(
    docs: list[pathlib.Path],
) -> dict[tuple[str, tuple[str, ...]], set[str]]:
  snippets: list[str] = []
  for doc in docs:
    text = doc.read_text(encoding="utf-8")
    for block in _FENCED_BLOCK_RE.findall(text):
      snippets.append(block)
    no_fences = _FENCED_BLOCK_RE.sub("", text)
    for inline in _INLINE_CODE_RE.findall(no_fences):
      snippets.append(inline)

  extracted: dict[tuple[str, tuple[str, ...]], set[str]] = {}
  for raw in snippets:
    joined = raw.replace("\\\n", " ")
    for line in joined.splitlines():
      line = line.strip()
      if not line or line.startswith("#"):
        continue
      for seg in re.split(r"\s*(?:&&|\|\||;|\|)\s*", line):
        seg = seg.strip()
        if not seg:
          continue
        try:
          tokens = shlex.split(seg)
        except ValueError:
          tokens = seg.split()
        if not tokens:
          continue
        cmd = pathlib.Path(tokens[0]).name
        if cmd not in ("bq-agent-sdk", "bqaa"):
          continue
        args = [
            tok for tok in tokens[1:] if not re.match(r"^(?:\d*>>?|2>&1)", tok)
        ]
        if not args or args[0].startswith("-"):
          continue
        if (
            cmd == "bq-agent-sdk"
            and args[0] == "views"
            and len(args) > 1
            and not args[1].startswith("-")
        ):
          subcmd: tuple[str, ...] = ("views", args[1])
          rest = args[2:]
        else:
          subcmd = (args[0],)
          rest = args[1:]
        flags = extracted.setdefault((cmd, subcmd), set())
        for tok in rest:
          if tok.startswith("--") and tok != "--help":
            flags.add(tok.split("=", 1)[0])
  return extracted


def test_skill_frontmatter_contract():
  fm = _parse_frontmatter(SKILL_MD)
  name = fm.get("name")
  desc = fm.get("description")
  assert name == SKILL_DIR.name
  assert re.fullmatch(r"[a-z0-9-]{1,64}", name)
  assert isinstance(desc, str) and 50 <= len(desc) <= 1024


def test_relative_markdown_links_and_anchors_resolve():
  files = [
      SKILL_MD,
      STREAMLIT_REF,
      DASHBOARDS_README,
      ROOT_README,
      LEGACY_DEMO_README,
  ]
  broken = []
  slug_cache: dict[pathlib.Path, set[str]] = {}
  for doc in files:
    content = doc.read_text(encoding="utf-8")
    for match in _MD_LINK_RE.finditer(content):
      target = match.group(1).strip()
      if target.startswith(("http://", "https://", "mailto:")):
        continue
      rel, has_frag, fragment = target.partition("#")
      resolved = doc if not rel else (doc.parent / rel).resolve()
      if not resolved.exists():
        broken.append((str(doc.relative_to(ROOT)), target))
        continue
      if has_frag and fragment and resolved.suffix.lower() == ".md":
        if resolved not in slug_cache:
          slug_cache[resolved] = _github_heading_slugs(resolved)
        if fragment not in slug_cache[resolved]:
          broken.append((str(doc.relative_to(ROOT)), target))
  assert not broken, f"Broken relative links/anchors: {broken}"


def test_dashboard_selector_covers_all_six_shipped_dashboards():
  text = SKILL_MD.read_text(encoding="utf-8")
  expected_views_col = {
      "**Streamlit**": lambda c: "ADK" in c
      and "Yes" in c
      and "BQCA" in c
      and "No" in c,
      "**Grafana**": lambda c: "**Yes**" in c,
      "**Looker Studio**": lambda c: "**No**" in c,
      "**Power BI**": lambda c: "**No**" in c,
      "**Web (React/Vite)**": lambda c: "**No**" in c,
      "**MCP App (TypeScript)**": lambda c: "**No**" in c,
  }
  rows: dict[str, list[str]] = {}
  for line in text.splitlines():
    if not line.startswith("| **"):
      continue
    cells = [cell.strip() for cell in line.strip("|").split("|")]
    if cells:
      rows[cells[0]] = cells

  for marker, check_views in expected_views_col.items():
    assert marker in rows, f"Missing dashboard row in SKILL.md: {marker}"
    cells = rows[marker]
    assert len(cells) >= 6, f"Unexpected selector columns for {marker}: {cells}"
    assert check_views(
        cells[3]
    ), f"Unexpected Needs views create-all cell for {marker}: {cells[3]}"


def test_streamlit_verification_views_match_queries_py():
  queries_src = STREAMLIT_QUERIES.read_text(encoding="utf-8")
  expected_views = {m.group(2) for m in _VIEW_CALL_RE.finditer(queries_src)}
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


def test_cited_cli_flags_exist_in_help():
  doc_flags = _extract_doc_cli_flags([SKILL_MD, STREAMLIT_REF])
  runner = CliRunner()
  env = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
  cli_map = {"bq-agent-sdk": sdk_app, "bqaa": bqaa_app}

  for key in _EXPECTED_CLI_GROUPS:
    assert (
        key in doc_flags and doc_flags[key]
    ), f"Expected documented CLI flags for {key} in skill docs"

  for (cmd, subcmd), flags in sorted(doc_flags.items()):
    cli_app = cli_map[cmd]
    res = runner.invoke(cli_app, [*subcmd, "--help"], env=env)
    assert res.exit_code == 0, f"{cmd} {subcmd} failed: {res.output}"
    plain = _ANSI_RE.sub("", res.output)
    for flag in sorted(flags):
      pat = re.compile(
          rf"^\s*[│|]?\s*(?:\*\s*)?(?:-[a-zA-Z],\s*)?"
          rf"{re.escape(flag)}(?=$|[\s,\[=│|])",
          re.MULTILINE,
      )
      assert pat.search(plain), (
          f"Documented flag {flag} not declared in {cmd} {' '.join(subcmd)}"
          " --help"
      )
