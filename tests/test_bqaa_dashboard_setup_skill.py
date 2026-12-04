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
    r"^[ \t]*(`{3,}|~{3,})[^\n]*\n(.*?)^[ \t]*\1", re.DOTALL | re.M
)
_FENCE_MARKER_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_VIEW_CALL_RE = re.compile(r"""refs\.view\(\s*(['"])([a-z0-9_]+)\1\s*\)""")
_ADK_VIEWS_LIST_RE = re.compile(r"adk_views\s*=\s*\[([^\]]+)\]")
_STRING_LITERAL_RE = re.compile(r"""(['"])([a-z0-9_]+)\1""")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Any `--flag` token anywhere in the docs (prose, inline code, or fences),
# including malformed typos like `--dry--run` or `--dry-`. Lookbehind/lookahead
# skip Markdown rules (`---`), table alignment (`:---`), and bare `--`; a
# trailing sentence period is stripped by callers rather than treated as a flag.
_ANY_DOC_FLAG_RE = re.compile(r"(?<![\w-])--[A-Za-z][A-Za-z0-9_.-]*(?![\w-])")

_EXPECTED_CLI_GROUPS = (
    ("bq-agent-sdk", ("doctor",)),
    ("bq-agent-sdk", ("views", "create-all")),
    ("bq-agent-sdk", ("list-traces",)),
    ("bq-agent-sdk", ("get-trace",)),
    ("bqaa", ("seed-events",)),
)

_SUBCMD_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "views create-all": ("bq-agent-sdk", ("views", "create-all")),
    "doctor": ("bq-agent-sdk", ("doctor",)),
    "list-traces": ("bq-agent-sdk", ("list-traces",)),
    "get-trace": ("bq-agent-sdk", ("get-trace",)),
    "seed-events": ("bqaa", ("seed-events",)),
}
_SUBCMD_ALT = "|".join(
    re.escape(k).replace(r"\ ", r"\s+") for k in _SUBCMD_ALIASES
)
_FLAG_TOKEN_OPT_VAL = (
    r"`?(?:--[A-Za-z][A-Za-z0-9_.-]*)(?:=[^\s`]+)?`?"
    r"""(?:\s+"?<[^>\n]+>"?)?"""
)
_FLAG_LIST_PAT = (
    rf"((?:{_FLAG_TOKEN_OPT_VAL}"
    r"(?:\s*(?:,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+))?)+)"
)
_TOP_LEVEL_CMD_FLAG_RE = re.compile(
    r"(?<![\w-])(bq-agent-sdk|bqaa)`?\s+`?(--[A-Za-z][A-Za-z0-9_.-]*)`?(?![\w-])"
)
_BARE_SUBCMD_FLAG_RE = re.compile(
    rf"\b({_SUBCMD_ALT})`?\s+`?(--[A-Za-z][A-Za-z0-9_.-]*)`?(?![\w-])"
)
_FORWARD_ATTR_RE = re.compile(
    rf"{_FLAG_LIST_PAT}\s+(?:to|for|on)\b(.*?)"
    r"(?=(?:\s+(?:pass|add|give|use|override)\b|\s*,?\s*(?:and\s+)?`?--[A-Za-z]|$))"
)
_REVERSE_ATTR_RE = re.compile(
    rf"\b({_SUBCMD_ALT})\b`?([^;|\n]{{0,45}}?)"
    rf"\b(?:add|pass|passing|with)\s+(?:repeatable\s+)?{_FLAG_LIST_PAT}"
)
_SUBCMD_NAME_RE = re.compile(rf"\b({_SUBCMD_ALT})\b")

# Flags the skill docs cite in prose that must be attributed to these exact
# commands and declared by them.
_REQUIRED_SUBCOMMAND_FLAGS = {
    ("bq-agent-sdk", ("doctor",)): {"--location"},
    ("bq-agent-sdk", ("list-traces",)): {"--location"},
    ("bq-agent-sdk", ("get-trace",)): {"--location"},
    ("bq-agent-sdk", ("views", "create-all")): {"--denied-column", "--dry-run"},
}

# Non-SDK flags allowed outside SDK command/subcommand contexts: `python3` /
# "no `--version`" note, `bq mk --dataset`, Grafana `run_local.py
# --sa-key/--skip-views`, and Streamlit server/browser options.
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


def _normalize_flag(raw: str) -> str:
  return raw.rstrip(".")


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


def _strip_env_prefix(tokens: list[str]) -> list[str]:
  i = 0
  while i < len(tokens):
    tok = tokens[i]
    if tok == "env":
      i += 1
      while i < len(tokens) and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 1
        if opt in ("-u", "--unset", "-C", "--chdir") and i < len(tokens):
          i += 1
    elif _ENV_ASSIGN_RE.match(tok):
      i += 1
    else:
      break
  return tokens[i:]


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
          tokens = shlex.split(seg, comments=True)
        except ValueError:
          tokens = seg.split()
        tokens = _strip_env_prefix(tokens)
        if not tokens:
          continue
        cmd = pathlib.Path(tokens[0]).name
        if cmd not in ("bq-agent-sdk", "bqaa"):
          continue
        args = [
            tok for tok in tokens[1:] if not re.match(r"^(?:\d*>>?|2>&1)", tok)
        ]
        if not args:
          continue
        if args[0].startswith("-"):
          subcmd: tuple[str, ...] = ()
          rest = args
        elif (
            cmd == "bq-agent-sdk"
            and args[0] in ("views", "export")
            and len(args) > 1
            and not args[1].startswith("-")
        ):
          subcmd = (args[0], args[1])
          rest = args[2:]
        else:
          subcmd = (args[0],)
          rest = args[1:]
        flags = [
            _normalize_flag(tok.split("=", 1)[0])
            for tok in rest
            if tok.startswith("--") and tok not in ("--help", "--")
        ]
        if subcmd or flags:
          extracted.setdefault((cmd, subcmd), set()).update(flags)
  return extracted


def _resolve_subcmd_alias(raw: str) -> tuple[str, tuple[str, ...]]:
  return _SUBCMD_ALIASES[re.sub(r"\s+", " ", raw.strip())]


def _extract_prose_subcommand_flags(
    docs: list[pathlib.Path],
) -> dict[tuple[str, tuple[str, ...]], set[str]]:
  """Extract flags attributed to specific SDK commands/subcommands in prose."""
  attributed: dict[tuple[str, tuple[str, ...]], set[str]] = {}
  for doc in docs:
    no_fences = _FENCED_BLOCK_RE.sub("", doc.read_text(encoding="utf-8"))

    # 1. Direct top-level SDK flag invocations (e.g. `bq-agent-sdk --version`).
    for m in _TOP_LEVEL_CMD_FLAG_RE.finditer(no_fences):
      flag = _normalize_flag(m.group(2))
      if flag != "--help":
        attributed.setdefault((m.group(1), ()), set()).add(flag)

    # 2. Bare subcommand invocations in inline code (e.g. `views create-all --dry-run`).
    for inline in _INLINE_CODE_RE.findall(no_fences):
      try:
        tokens = shlex.split(inline, comments=True)
      except ValueError:
        tokens = inline.split()
      tokens = _strip_env_prefix(tokens)
      if not tokens:
        continue
      if len(tokens) >= 2 and f"{tokens[0]} {tokens[1]}" in _SUBCMD_ALIASES:
        key = _SUBCMD_ALIASES[f"{tokens[0]} {tokens[1]}"]
        rest = tokens[2:]
      elif tokens[0] in _SUBCMD_ALIASES:
        key = _SUBCMD_ALIASES[tokens[0]]
        rest = tokens[1:]
      else:
        continue
      for tok in rest:
        if tok.startswith("--") and tok not in ("--help", "--"):
          attributed.setdefault(key, set()).add(
              _normalize_flag(tok.split("=", 1)[0])
          )

    # 3. Bare subcommand followed directly by a flag in prose.
    for m in _BARE_SUBCMD_FLAG_RE.finditer(no_fences):
      flag = _normalize_flag(m.group(2))
      if flag != "--help":
        attributed.setdefault(_resolve_subcmd_alias(m.group(1)), set()).add(
            flag
        )

    # 4. Clause-level forward (`--flag... to <subcmds>`) and reverse
    #    (`<subcmd> ... (add|pass|with) --flag...`) attributions.
    for clause in re.split(r"[.;|\n]", no_fences):
      for fwd in _FORWARD_ATTR_RE.finditer(clause):
        flags = [
            _normalize_flag(fm.group(0))
            for fm in _ANY_DOC_FLAG_RE.finditer(fwd.group(1))
            if _normalize_flag(fm.group(0)) != "--help"
        ]
        for sm in _SUBCMD_NAME_RE.finditer(fwd.group(2)):
          attributed.setdefault(
              _resolve_subcmd_alias(sm.group(1)), set()
          ).update(flags)
      for rev in _REVERSE_ATTR_RE.finditer(clause):
        between = rev.group(2)
        if _SUBCMD_NAME_RE.search(between):
          continue
        tail = clause[rev.end() :]
        if re.match(r"\s+(?:to|for|on)\b", tail):
          continue
        flags = [
            _normalize_flag(fm.group(0))
            for fm in _ANY_DOC_FLAG_RE.finditer(rev.group(3))
            if _normalize_flag(fm.group(0)) != "--help"
        ]
        if flags:
          attributed.setdefault(
              _resolve_subcmd_alias(rev.group(1)), set()
          ).update(flags)
  return attributed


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
    content = _FENCED_BLOCK_RE.sub("", doc.read_text(encoding="utf-8"))
    for match in _MD_LINK_RE.finditer(content):
      target = match.group(1).strip()
      if target.startswith(("http://", "https://", "mailto:")):
        continue
      rel, has_frag, fragment = target.partition("#")
      resolved = doc if not rel else (doc.parent / rel).resolve()
      if not resolved.exists():
        broken.append((str(doc.relative_to(ROOT)), target))
        continue
      if has_frag and fragment:
        anchor_doc = (
            resolved / "README.md"
            if resolved.is_dir()
            else resolved
            if resolved.suffix.lower() == ".md"
            else None
        )
        if anchor_doc is not None:
          if not anchor_doc.exists():
            broken.append((str(doc.relative_to(ROOT)), target))
            continue
          if anchor_doc not in slug_cache:
            slug_cache[anchor_doc] = _github_heading_slugs(anchor_doc)
          if fragment not in slug_cache[anchor_doc]:
            broken.append((str(doc.relative_to(ROOT)), target))
  assert not broken, f"Broken relative links/anchors: {broken}"


def test_seed_events_split_into_preview_and_apply_fences():
  text = STREAMLIT_REF.read_text(encoding="utf-8")
  seed_blocks: list[tuple[re.Match[str], list[set[str]]]] = []
  for block in _FENCED_BLOCK_RE.finditer(text):
    joined = block.group(2).replace("\\\n", " ")
    invocations: list[set[str]] = []
    for line in joined.splitlines():
      line = line.strip()
      if not line or line.startswith("#"):
        continue
      for seg in re.split(r"\s*(?:&&|\|\||;|\|)\s*", line):
        try:
          tokens = shlex.split(seg.strip(), comments=True)
        except ValueError:
          tokens = seg.split()
        tokens = _strip_env_prefix(tokens)
        if (
            len(tokens) >= 2
            and pathlib.Path(tokens[0]).name == "bqaa"
            and tokens[1] == "seed-events"
        ):
          invocations.append(
              {
                  _normalize_flag(tok.split("=", 1)[0])
                  for tok in tokens[2:]
                  if tok.startswith("--") and tok not in ("--help", "--")
              }
          )
    if invocations:
      seed_blocks.append((block, invocations))

  assert len(seed_blocks) == 2, (
      "Expected two separate `bqaa seed-events` fenced blocks in"
      f" references/streamlit.md (preview then apply), found {len(seed_blocks)}"
  )
  (preview_match, preview_calls), (apply_match, apply_calls) = seed_blocks
  assert len(preview_calls) == 1 and "--dry-run" in preview_calls[0], (
      "First `bqaa seed-events` fenced block must contain a single `--dry-run`"
      " preview"
  )
  assert len(apply_calls) == 1 and "--dry-run" not in apply_calls[0], (
      "Second `bqaa seed-events` fenced block must contain a single live write"
      " (no `--dry-run`)"
  )
  between = text[preview_match.end() : apply_match.start()].lower()
  assert (
      "approval" in between
  ), "Expected explicit approval gate text between seed preview and apply blocks"


def test_dashboard_selector_covers_all_six_shipped_dashboards():
  lines = SKILL_MD.read_text(encoding="utf-8").splitlines()
  views_col_idx: int | None = None
  rows: dict[str, list[str]] = {}
  in_selector = False
  for line in lines:
    stripped = line.strip()
    if not in_selector:
      if stripped.startswith("|") and "views create-all" in stripped.lower():
        headers = [cell.strip() for cell in stripped.strip("|").split("|")]
        for idx, hdr in enumerate(headers):
          if "views create-all" in hdr.lower():
            views_col_idx = idx
            break
        in_selector = views_col_idx is not None
      continue
    if not stripped.startswith("|"):
      break
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    if cells and all(set(c) <= set("-: ") for c in cells):
      continue
    if cells:
      name = cells[0].replace("*", "").strip()
      rows[name] = cells

  assert (
      views_col_idx is not None
  ), "Missing dashboard selector header with 'Needs views create-all?' column"

  expected_views_col = {
      "Streamlit": lambda c: "ADK surface: Yes" in c
      and "BQCA surface: No" in c,
      "Grafana": lambda c: "Yes" in c,
      "Looker Studio": lambda c: "No" in c,
      "Power BI": lambda c: "No" in c,
      "Web (React/Vite)": lambda c: "No" in c,
      "MCP App (TypeScript)": lambda c: "No" in c,
  }

  for name, check_views in expected_views_col.items():
    assert name in rows, f"Missing dashboard row in SKILL.md: {name}"
    cells = rows[name]
    assert views_col_idx < len(
        cells
    ), f"Missing views column for {name}: {cells}"
    normalized_cell = cells[views_col_idx].replace("*", "")
    assert check_views(
        normalized_cell
    ), f"Unexpected Needs views create-all cell for {name}: {cells[views_col_idx]}"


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
    documented_views = {
        m.group(2) for m in _STRING_LITERAL_RE.finditer(raw_list)
    }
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
      found.setdefault(_normalize_flag(match.group(0)), set()).add(doc.name)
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
  doc_flags = _extract_doc_cli_flags(docs)
  prose_subcmd_flags = _extract_prose_subcommand_flags(docs)

  # Every flag attributed to a specific SDK command/subcommand in prose must be
  # declared by that exact command (not excused by `_NON_SDK_DOC_FLAGS`).
  for (cmd, subcmd), flags in sorted(prose_subcmd_flags.items()):
    declared = _declared_options(cmd, subcmd)
    for flag in sorted(flags):
      assert flag in declared, (
          f"Prose attributes {flag} to {cmd} {' '.join(subcmd)}, which does"
          f" not declare it (declared: {sorted(declared)})"
      )

  subcommands = (
      set(_EXPECTED_CLI_GROUPS) | set(doc_flags) | set(prose_subcmd_flags)
  )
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

  # Required prose flags must be attributed specifically to their target
  # subcommands (never satisfied globally via e.g. `bq --location`).
  for key, flags in _REQUIRED_SUBCOMMAND_FLAGS.items():
    cmd, subcmd = key
    declared = _declared_options(cmd, subcmd)
    cited_for_cmd = doc_flags.get(key, set()) | prose_subcmd_flags.get(
        key, set()
    )
    for flag in sorted(flags):
      assert flag in cited_for_cmd, (
          f"Expected skill docs to cite {flag} specifically for"
          f" {cmd} {' '.join(subcmd)} (found: {sorted(cited_for_cmd)})"
      )
      assert (
          flag in declared
      ), f"{flag} cited in skill docs but not declared by {cmd} {subcmd}"
