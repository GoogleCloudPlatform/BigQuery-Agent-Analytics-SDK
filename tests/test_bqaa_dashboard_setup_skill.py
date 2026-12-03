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

import typer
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

_CLI_APPS = {"bq-agent-sdk": sdk_app, "bqaa": bqaa_app}

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_FENCED_BLOCK_RE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[a-zA-Z0-9_-]*\n(.*?)^[ \t]*\1", re.DOTALL | re.M
)
_FENCE_MARKER_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_VIEW_CALL_RE = re.compile(r"""refs\.view\(\s*(['"])([a-z0-9_]+)\1\s*\)""")
_ADK_VIEWS_LIST_RE = re.compile(r"adk_views\s*=\s*\[([^\]]+)\]")
_STRING_LITERAL_RE = re.compile(r'"([a-z0-9_]+)"')
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Any `--flag` token anywhere in the docs (prose, inline code, or fences).
# The lookbehind/lookahead skip Markdown rules (`---`), table alignment
# (`:---`), and the bare `--` end-of-options marker; a trailing sentence
# period is not part of the flag.
_ANY_DOC_FLAG_RE = re.compile(
    r"(?<![\w-])--[A-Za-z][A-Za-z0-9_]*(?:[._-][A-Za-z0-9_]+)*(?![\w-])"
)

_EXPECTED_CLI_GROUPS = (
    ("bq-agent-sdk", ("doctor",)),
    ("bq-agent-sdk", ("views", "create-all")),
    ("bq-agent-sdk", ("list-traces",)),
    ("bq-agent-sdk", ("get-trace",)),
    ("bqaa", ("seed-events",)),
)

# Flags the skill docs cite in prose that must exist on these exact commands.
_REQUIRED_SUBCOMMAND_FLAGS = {
    ("bq-agent-sdk", ("doctor",)): {"--location"},
    ("bq-agent-sdk", ("list-traces",)): {"--location"},
    ("bq-agent-sdk", ("get-trace",)): {"--location"},
    ("bq-agent-sdk", ("views", "create-all")): {"--denied-column", "--dry-run"},
}

# Non-SDK flags the skill docs may cite: `bq-agent-sdk` has no `--version`,
# `bq mk --dataset`, Grafana `run_local.py --sa-key/--skip-views`, and
# Streamlit server/browser options.
_NON_SDK_DOC_FLAGS = frozenset(
    {
        "--help",
        "--version",
        "--dataset",
        "--sa-key",
        "--skip-views",
        "--server.port",
        "--server.address",
        "--server.headless",
        "--browser.gatherUsageStats",
    }
)


def _parse_frontmatter(path: pathlib.Path) -> dict:
  text = path.read_text(encoding="utf-8")
  match = _FRONTMATTER_RE.match(text)
  assert match, f"Missing YAML frontmatter in {path}"
  data = yaml.safe_load(match.group(1))
  assert isinstance(data, dict), f"Frontmatter must be a mapping in {path}"
  return data


def _github_heading_slugs(path: pathlib.Path) -> set[str]:
  # Mirrors github-slugger: strip punctuation, whitespace -> "-", and on
  # collision append the next free "-N" suffix (so "## Foo-1" + 2x "## Foo"
  # yields foo-1, foo, foo-2).
  occurrences: dict[str, int] = {}
  fence = ""
  for line in path.read_text(encoding="utf-8").splitlines():
    marker = _FENCE_MARKER_RE.match(line)
    if marker:
      if not fence:
        fence = marker.group(1)
      elif marker.group(1).startswith(fence):
        fence = ""
      continue
    if fence:
      continue
    match = _HEADING_RE.match(line)
    if not match:
      continue
    heading = re.sub(r"\s+#+\s*$", "", match.group(2))
    heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
    heading = heading.replace("`", "").strip().lower()
    original = re.sub(r"\s", "-", re.sub(r"[^a-z0-9_\s-]", "", heading))
    slug = original
    while slug in occurrences:
      occurrences[original] += 1
      slug = f"{original}-{occurrences[original]}"
    occurrences[slug] = 0
  return set(occurrences)


def _extract_doc_cli_flags(
    docs: list[pathlib.Path],
) -> dict[tuple[str, tuple[str, ...]], set[str]]:
  snippets: list[str] = []
  for doc in docs:
    text = doc.read_text(encoding="utf-8")
    for block in _FENCED_BLOCK_RE.finditer(text):
      snippets.append(block.group(2))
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
        while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
          tokens.pop(0)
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
          if tok.startswith("--") and tok not in ("--help", "--"):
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
      "**Streamlit**": lambda c: "**ADK surface: Yes**" in c
      and "**BQCA surface: No**" in c,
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


def _declared_options(cmd: str, subcmd: tuple[str, ...]) -> set[str]:
  """Long options Click actually declares (source of truth, not help text).

  Duck-typed because newer Typer releases ship their own Click-compatible
  classes that are not subclasses of the installed ``click`` package.
  """
  command = typer.main.get_command(_CLI_APPS[cmd])
  for name in subcmd:
    children = getattr(command, "commands", None)
    assert isinstance(children, dict), f"{cmd} has no group for {subcmd}"
    command = children.get(name)
    assert command is not None, f"Unknown subcommand: {cmd} {' '.join(subcmd)}"
  return {
      opt
      for param in command.params
      if getattr(param, "param_type_name", "") == "option"
      and not getattr(param, "hidden", False)
      for opt in (*param.opts, *param.secondary_opts)
      if opt.startswith("--")
  }


def _scan_all_doc_flags(docs: list[pathlib.Path]) -> dict[str, set[str]]:
  """Every `--flag` token in prose, inline code, and fences -> citing docs."""
  found: dict[str, set[str]] = {}
  for doc in docs:
    for match in _ANY_DOC_FLAG_RE.finditer(doc.read_text(encoding="utf-8")):
      found.setdefault(match.group(0), set()).add(doc.name)
  return found


def test_cited_cli_flags_exist_in_help():
  doc_flags = _extract_doc_cli_flags([SKILL_MD, STREAMLIT_REF])
  runner = CliRunner()
  env = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}

  for key in _EXPECTED_CLI_GROUPS:
    assert (
        key in doc_flags and doc_flags[key]
    ), f"Expected documented CLI flags for {key} in skill docs"

  for (cmd, subcmd), flags in sorted(doc_flags.items()):
    res = runner.invoke(_CLI_APPS[cmd], [*subcmd, "--help"], env=env)
    assert res.exit_code == 0, f"{cmd} {subcmd} failed: {res.output}"
    plain = _ANSI_RE.sub("", res.output)
    declared = _declared_options(cmd, subcmd)
    for flag in sorted(flags):
      assert flag in declared, (
          f"Documented flag {flag} not declared by {cmd} {' '.join(subcmd)}"
          f" (declared: {sorted(declared)})"
      )
      assert flag in plain, (
          f"Documented flag {flag} missing from {cmd} {' '.join(subcmd)}"
          " --help output"
      )


def test_prose_cli_flags_declared_by_documented_subcommands():
  docs = [SKILL_MD, STREAMLIT_REF]
  cited = _scan_all_doc_flags(docs)
  subcommands = set(_EXPECTED_CLI_GROUPS) | set(_extract_doc_cli_flags(docs))
  declared_any: set[str] = set()
  for cmd, subcmd in subcommands:
    declared_any |= _declared_options(cmd, subcmd)

  undeclared = {
      flag: sorted(where)
      for flag, where in cited.items()
      if flag not in _NON_SDK_DOC_FLAGS and flag not in declared_any
  }
  assert not undeclared, (
      "Flags cited in skill docs are neither declared by a documented"
      f" bq-agent-sdk/bqaa subcommand nor allowlisted: {undeclared}"
  )

  for (cmd, subcmd), flags in _REQUIRED_SUBCOMMAND_FLAGS.items():
    declared = _declared_options(cmd, subcmd)
    for flag in sorted(flags):
      assert flag in cited, f"Expected skill docs to cite {flag}"
      assert (
          flag in declared
      ), f"{flag} cited in skill docs but not declared by {cmd} {subcmd}"
