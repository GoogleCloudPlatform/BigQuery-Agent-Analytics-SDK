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

import ast
import contextlib
import io
import pathlib
import re
import shlex

from google.cloud import bigquery
import pytest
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
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Any `--flag` token (with optional `=value`, including quoted or empty `=`),
# including malformed typos like `--dry--run`, `--dry-`, `--dry-run=true`,
# `--dry-run="true"`, or `--dry-run=`. Lookbehind/lookahead skip Markdown rules
# (`---`), table alignment (`:---`), bare `--`, and backtracking before `=`.
_FLAG_EQ_TAIL = r"""(?:=(?:"[^"\n]*"|'[^'\n]*'|[^\s`'"(),;:]*))?"""
_ANY_DOC_FLAG_RE = re.compile(
    rf"(?<![\w-])--[A-Za-z][A-Za-z0-9_.-]*{_FLAG_EQ_TAIL}(?![\w=-])"
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_APPROVAL_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|don'?t|do\s+not|without|skip|bypass|optional|"
    r"unnecessary|no\s+need\s+for)\b"
    r"[^.!?]{0,40}\bapproval\b"
    r"|\bapproval\b[^.!?]{0,30}\b(?:not\s+required|not\s+needed|"
    r"not\s+necessary|unnecessary|optional)\b"
    r"|\bapproval\b[^.!?]{0,25}\bafter\b"
)
_APPROVAL_PRE_WRITE_RE = re.compile(
    r"\b(?:obtain|get|require|wait\s+for|ask\s+for|for)\b"
    r"[^.!?]{0,50}\bexplicit\s+(?:user\s+)?approval\b"
    r"[^.!?]{0,50}\bbefore\s+(?:running|executing|applying|writing|seeding|"
    r"creating)\b"
    r"|\bonly\s+after\b[^.!?]{0,30}\bexplicit\s+(?:user\s+)?approval\b"
)
_ABBREV_DOT_RE = re.compile(r"\b(e\.g|i\.e)\.", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_HRULE_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")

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
    rf"`?(?:--[A-Za-z][A-Za-z0-9_.-]*){_FLAG_EQ_TAIL}`?"
    r"""(?:\s+"?<[^>\n]+>"?)?"""
)
_FLAG_LIST_PAT = (
    rf"((?:{_FLAG_TOKEN_OPT_VAL}"
    r"(?:\s*(?:,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+))?)+)"
)
_TOP_LEVEL_CMD_FLAG_RE = re.compile(
    r"(?<![\w-])(bq-agent-sdk|bqaa)`?\s+(`)?"
    rf"(--[A-Za-z][A-Za-z0-9_.-]*{_FLAG_EQ_TAIL})(`)?(?![\w=-])"
)
_BARE_SUBCMD_FLAG_RE = re.compile(
    rf"\b({_SUBCMD_ALT})`?\s+(`)?"
    rf"(--[A-Za-z][A-Za-z0-9_.-]*{_FLAG_EQ_TAIL})(`)?(?![\w=-])"
)
_FORWARD_ATTR_RE = re.compile(
    rf"{_FLAG_LIST_PAT}\s+(?:to|for|on)\b(.*?)"
    r"(?=(?:\s+(?:pass|add|give|use|override)\b|\s*,?\s*(?:and\s+)?`?--[A-Za-z]|$))"
)
_REVERSE_ATTR_RE = re.compile(
    rf"\b({_SUBCMD_ALT})\b`?([^;|]{{0,45}}?)"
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

_LINEAGE_PROJECT = "lineage-project"
_LINEAGE_DATASET = "analytics"
_LINEAGE_TABLE = "agent-events"
_LINEAGE_SOURCE = f"{_LINEAGE_PROJECT}.{_LINEAGE_DATASET}.{_LINEAGE_TABLE}"
_LINEAGE_EVENT_TYPES = {
    "llm_responses": "LLM_RESPONSE",
    "tool_starts": "TOOL_STARTING",
    "tool_completions": "TOOL_COMPLETED",
    "tool_errors": "TOOL_ERROR",
}


def _normalize_prose_flag(raw: str, *, in_code: bool = False) -> str:
  """Strip trailing sentence punctuation only from bare prose tokens."""
  return raw if in_code else raw.rstrip(".")


def _has_pre_write_approval_gate(text: str) -> bool:
  """Return True iff visible prose requires explicit approval before running."""
  no_fences = _FENCED_BLOCK_RE.sub(" ", text)
  visible = _HTML_COMMENT_RE.sub(" ", no_fences)
  cleaned = re.sub(r"[*_`]+", "", visible)
  cleaned = re.sub(r"[\u2018\u2019\u02bc]", "'", cleaned)
  cleaned = _ABBREV_DOT_RE.sub(lambda m: m.group(1).replace(".", ""), cleaned)
  sentences = [
      re.sub(r"\s+", " ", part).strip().lower()
      for part in re.split(r"[.!?]+", cleaned)
      if part.strip()
  ]
  if any(_APPROVAL_NEGATION_RE.search(s) for s in sentences):
    return False
  return any(_APPROVAL_PRE_WRITE_RE.search(s) for s in sentences)


def _prose_clauses(no_fences: str) -> list[str]:
  """Join soft-wrapped Markdown blocks, then split into sentence/cell clauses."""
  blocks: list[str] = []
  current: list[str] = []
  in_quote = False

  def flush() -> None:
    if current:
      blocks.append(" ".join(current))
      current.clear()

  for raw_line in no_fences.splitlines():
    stripped = raw_line.strip()
    if not stripped or _HRULE_RE.match(stripped):
      flush()
      in_quote = False
      continue
    line_is_quote = stripped.startswith(">")
    if line_is_quote != in_quote:
      flush()
      in_quote = line_is_quote
    content = re.sub(r"^>+\s*", "", stripped) if line_is_quote else stripped
    if not content or _HRULE_RE.match(content):
      flush()
      continue
    if _HEADING_RE.match(content) or content.startswith("|"):
      flush()
      blocks.append(content)
      continue
    if _LIST_ITEM_RE.match(content):
      flush()
      current.append(content)
      continue
    current.append(content)
  flush()

  clauses: list[str] = []
  for block in blocks:
    for clause in re.split(r"(?:\.(?=\s|[)'\"\]]|$)|[;|])", block):
      if clause.strip():
        clauses.append(clause)
  return clauses


def _extract_span_flags(span: str) -> list[str]:
  """Extract flags from a prose span, keeping code-span tokens verbatim."""
  flags: list[str] = []
  for inline in _INLINE_CODE_RE.findall(span):
    for fm in _ANY_DOC_FLAG_RE.finditer(inline):
      tok = fm.group(0)
      if tok != "--help":
        flags.append(tok)
  bare = _INLINE_CODE_RE.sub(" ", span)
  for fm in _ANY_DOC_FLAG_RE.finditer(bare):
    tok = _normalize_prose_flag(fm.group(0), in_code=False)
    if tok != "--help":
      flags.append(tok)
  return flags


def _extract_adk_views_from_python_fences(text: str) -> list[set[str]]:
  """Parse shell-quoted `python -c '...'` fences and AST-eval `adk_views`."""
  results: list[set[str]] = []
  for block in _FENCED_BLOCK_RE.finditer(text):
    body = block.group(2)
    if "adk_views" not in body:
      continue
    sq_match = re.fullmatch(r".*?python -c '\n(.*)\n'\n?", body, re.DOTALL)
    assert (
        sq_match
    ), "Expected single-quoted `python -c '...'` block for `adk_views`"
    assert "'" not in sq_match.group(
        1
    ), "Unescaped single quote inside single-quoted `python -c '...'` block"
    tokens = shlex.split(body, comments=True)
    tokens = _strip_env_prefix(tokens)
    c_idx: int | None = None
    for idx, tok in enumerate(tokens):
      if (
          tok == "-c"
          and idx > 0
          and "python" in pathlib.Path(tokens[idx - 1]).name
      ):
        c_idx = idx
        break
    assert c_idx is not None and c_idx + 1 < len(
        tokens
    ), "Expected `python -c '...'` invocation in `adk_views` fenced block"
    assert len(tokens) == c_idx + 2, (
        "Shell-quoted `python -c` block split into unexpected extra tokens"
        f" (broken inner quoting?): {tokens[c_idx + 2:]!r}"
    )
    program = tokens[c_idx + 1]
    tree = ast.parse(program, filename="streamlit.md python -c")
    found_lists: list[list[str]] = []
    for node in ast.walk(tree):
      if not isinstance(node, ast.Assign):
        continue
      if any(
          isinstance(t, ast.Name) and t.id == "adk_views" for t in node.targets
      ):
        val = ast.literal_eval(node.value)
        assert isinstance(val, list) and all(
            isinstance(x, str) for x in val
        ), f"Expected list[str] literal for adk_views, got {val!r}"
        found_lists.append(val)
    assert (
        len(found_lists) == 1
    ), f"Expected exactly one adk_views assignment per fence, found {len(found_lists)}"
    results.append(set(found_lists[0]))
  return results


def _split_shell_line(
    line: str,
) -> tuple[list[list[str]], list[str]] | None:
  """Split one shell line on all `;&|` control operators via shlex."""
  lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
  lexer.whitespace_split = True
  try:
    tokens = list(lexer)
  except ValueError:
    return None
  commands: list[list[str]] = [[]]
  operators: list[str] = []
  idx = 0
  while idx < len(tokens):
    tok = tokens[idx]
    if (
        tok == "&"
        and commands[-1]
        and re.fullmatch(r"\d*[<>]", commands[-1][-1])
        and idx + 1 < len(tokens)
        and re.fullmatch(r"(?:\d+|-)", tokens[idx + 1])
    ):
      commands[-1][-1] = f"{commands[-1][-1]}&{tokens[idx + 1]}"
      idx += 2
      continue
    if tok and set(tok) <= set(";&|"):
      operators.append(tok)
      commands.append([])
    else:
      commands[-1].append(tok)
    idx += 1
  return commands, operators


def _split_shell_commands_lenient(line: str) -> list[list[str]]:
  """Split a shell line into command token lists, falling back on bad quotes."""
  parsed = _split_shell_line(line)
  if parsed is not None:
    return [cmd for cmd in parsed[0] if cmd]
  return [
      seg.split()
      for seg in re.split(r"\s*(?:&&|\|\||\|&|;&|;;|[;&|])\s*", line)
      if seg.strip()
  ]


def _is_dry_run_help_gate_fence(body: str) -> bool:
  """Return True iff the fence pipes `views create-all --help` into a grep for `--dry-run` without `||` fallback."""
  joined = body.replace("\\\n", " ")
  saw_gate = False
  for raw_line in joined.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    parsed = _split_shell_line(line)
    if parsed is None:
      return False
    commands, operators = parsed
    help_indices = [
        idx
        for idx, cmd in enumerate(commands)
        if (stripped := _strip_env_prefix(cmd))
        and len(stripped) >= 4
        and pathlib.Path(stripped[0]).name == "bq-agent-sdk"
        and tuple(stripped[1:3]) == ("views", "create-all")
        and "--help" in stripped[3:]
    ]
    if not help_indices:
      return False
    if any(op not in ("|", "&&") for op in operators):
      return False
    for idx in help_indices:
      if idx >= len(operators) or operators[idx] != "|":
        return False
      checker = _strip_env_prefix(commands[idx + 1])
      if not checker or pathlib.Path(checker[0]).name not in (
          "grep",
          "egrep",
          "fgrep",
          "rg",
      ):
        return False
      args = checker[1:]
      dd = args.index("--") if "--" in args else len(args)
      inverted = any(
          tok in ("-v", "--invert-match")
          or (
              tok.startswith("-")
              and not tok.startswith("--")
              and "v" in tok[1:]
          )
          for tok in args[:dd]
      )
      if inverted or "--dry-run" not in args:
        return False
      saw_gate = True
  return saw_gate


def _find_fenced_command_blocks(
    text: str, cmd: str, subcmd: tuple[str, ...]
) -> list[tuple[re.Match[str], list[list[str]]]]:
  """Return fenced blocks invoking `cmd *subcmd` with exact raw `--*` tokens."""
  found: list[tuple[re.Match[str], list[list[str]]]] = []
  n_sub = len(subcmd)
  for block in _FENCED_BLOCK_RE.finditer(text):
    joined = block.group(2).replace("\\\n", " ")
    invocations: list[list[str]] = []
    for line in joined.splitlines():
      line = line.strip()
      if not line or line.startswith("#"):
        continue
      for raw_tokens in _split_shell_commands_lenient(line):
        tokens = _strip_env_prefix(raw_tokens)
        if (
            len(tokens) >= 1 + n_sub
            and pathlib.Path(tokens[0]).name == cmd
            and tuple(tokens[1 : 1 + n_sub]) == subcmd
        ):
          invocations.append(
              [
                  tok
                  for tok in tokens[1 + n_sub :]
                  if tok.startswith("--") and tok != "--"
              ]
          )
    if invocations:
      found.append((block, invocations))
  return found


def _has_guarded_skill_symlink_install(text: str) -> bool:
  """Return True iff every skill `ln` install line is guarded by `test -f ... &&`."""
  saw_ln = False
  for block in _FENCED_BLOCK_RE.finditer(text):
    joined = block.group(2).replace("\\\n", " ")
    for raw_line in joined.splitlines():
      line = raw_line.strip()
      if not line or line.startswith("#"):
        continue
      parsed = _split_shell_line(line)
      if parsed is None:
        return False
      commands, operators = parsed
      ln_indices = [
          idx
          for idx, cmd in enumerate(commands)
          if cmd
          and pathlib.Path(cmd[0]).name == "ln"
          and any("bqaa-dashboard-setup" in arg for arg in cmd[1:])
      ]
      if not ln_indices:
        continue
      saw_ln = True
      if any(op != "&&" for op in operators):
        return False
      guard_indices = [
          idx
          for idx, cmd in enumerate(commands)
          if (
              len(cmd) == 3
              and cmd[0] == "test"
              and cmd[1] == "-f"
              and cmd[2].endswith("skills/bqaa-dashboard-setup/SKILL.md")
          )
          or (
              len(cmd) == 4
              and cmd[0] == "["
              and cmd[1] == "-f"
              and cmd[3] == "]"
              and cmd[2].endswith("skills/bqaa-dashboard-setup/SKILL.md")
          )
      ]
      if not guard_indices or min(guard_indices) >= min(ln_indices):
        return False
  return saw_ln


def _extract_step_2a_python(path: pathlib.Path = STREAMLIT_REF) -> str:
  """Extract the real shell-quoted Step 2a Python program from Markdown."""
  matches = []
  for block in _FENCED_BLOCK_RE.finditer(path.read_text(encoding="utf-8")):
    body = block.group(2)
    if "EXISTING_VIEWS_OK" not in body:
      continue
    match = re.fullmatch(r".*?python -c '\n(.*)\n'\n?", body, re.DOTALL)
    assert match, f"Step 2a Python fence has an unexpected shape in {path}"
    assert "'" not in match.group(1)
    matches.append(match.group(1))
  assert len(matches) == 1, (
      f"Expected exactly one Step 2a Python fence in {path}, found"
      f" {len(matches)}"
  )
  return matches[0]


def _run_step_2a(
    queries: str | dict[str, str],
    *,
    snippet: str | None = None,
    project: str = _LINEAGE_PROJECT,
    table: str = _LINEAGE_TABLE,
) -> str:
  """Run the extracted snippet against four fake BigQuery view objects."""
  if isinstance(queries, str):
    queries = {view: queries for view in _LINEAGE_EVENT_TYPES}

  class FakeClient:

    def __init__(self, project: str):
      assert project == expected_project

    def get_table(self, ref: str):
      view = ref.removeprefix(f"{expected_project}.{_LINEAGE_DATASET}.adk_")
      assert view in queries, f"Unexpected view reference: {ref}"
      return type(
          "FakeTable",
          (),
          {"table_type": "VIEW", "view_query": queries[view]},
      )()

  expected_project = project
  program = snippet or _extract_step_2a_python()
  program = (
      program.replace("<PROJECT_ID>", project)
      .replace("<DATASET_ID>", _LINEAGE_DATASET)
      .replace("<TABLE_ID>", table)
      .replace("<VIEW_PREFIX>", "adk_")
  )
  original_client = bigquery.Client
  output = io.StringIO()
  try:
    bigquery.Client = FakeClient
    with contextlib.redirect_stdout(output):
      exec(compile(program, "streamlit.md Step 2a", "exec"), {})
  finally:
    bigquery.Client = original_client
  return output.getvalue().strip()


def _stored_view_query(create_sql: str) -> str:
  """Return the SELECT body BigQuery stores as a view_query."""
  match = re.fullmatch(
      r"\s*CREATE\s+OR\s+REPLACE\s+VIEW\s+`[^`]+`\s+AS\s+(.*)",
      create_sql,
      re.IGNORECASE | re.DOTALL,
  )
  assert match, "ViewManager SQL has an unexpected CREATE VIEW header"
  return match.group(1)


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
      for raw_tokens in _split_shell_commands_lenient(line):
        tokens = _strip_env_prefix(raw_tokens)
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
            tok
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
      flag = _normalize_prose_flag(
          m.group(3), in_code=bool(m.group(2) or m.group(4))
      )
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
          attributed.setdefault(key, set()).add(tok)

    # 3. Bare subcommand followed directly by a flag in prose.
    for m in _BARE_SUBCMD_FLAG_RE.finditer(no_fences):
      flag = _normalize_prose_flag(
          m.group(3), in_code=bool(m.group(2) or m.group(4))
      )
      if flag != "--help":
        attributed.setdefault(_resolve_subcmd_alias(m.group(1)), set()).add(
            flag
        )

    # 4. Clause-level forward (`--flag... to <subcmds>`) and reverse
    #    (`<subcmd> ... (add|pass|with) --flag...`) attributions across
    #    soft-wrapped Markdown blocks.
    for clause in _prose_clauses(no_fences):
      for fwd in _FORWARD_ATTR_RE.finditer(clause):
        flags = _extract_span_flags(fwd.group(1))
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
        flags = _extract_span_flags(rev.group(3))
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
  seed_blocks = _find_fenced_command_blocks(text, "bqaa", ("seed-events",))

  assert len(seed_blocks) == 2, (
      "Expected two separate `bqaa seed-events` fenced blocks in"
      f" references/streamlit.md (preview then apply), found {len(seed_blocks)}"
  )
  (preview_match, preview_calls), (apply_match, apply_calls) = seed_blocks
  assert len(preview_calls) == 1 and "--dry-run" in preview_calls[0], (
      "First `bqaa seed-events` fenced block must contain a single exact"
      " `--dry-run` preview"
  )
  assert len(apply_calls) == 1 and not any(
      tok == "--dry-run" or tok.startswith("--dry-run=")
      for tok in apply_calls[0]
  ), (
      "Second `bqaa seed-events` fenced block must contain a single live write"
      " (no `--dry-run`)"
  )
  between = text[preview_match.end() : apply_match.start()]
  assert _has_pre_write_approval_gate(between), (
      "Expected affirmative pre-write approval gate between seed preview and"
      " apply blocks"
  )


def test_views_create_all_split_into_preview_and_apply_fences():
  text = STREAMLIT_REF.read_text(encoding="utf-8")
  all_blocks = _find_fenced_command_blocks(
      text, "bq-agent-sdk", ("views", "create-all")
  )
  help_blocks = [
      (m, calls) for m, calls in all_blocks if all("--help" in c for c in calls)
  ]
  exec_blocks = [
      (m, calls)
      for m, calls in all_blocks
      if not all("--help" in c for c in calls)
  ]

  assert len(help_blocks) == 1, (
      "Expected Step 1b `--help` hard-gate fence for `views create-all` in"
      f" references/streamlit.md, found {len(help_blocks)}"
  )
  assert _is_dry_run_help_gate_fence(help_blocks[0][0].group(2)), (
      "Step 1b hard-gate fence must pipe `views create-all --help` into grep"
      " for `--dry-run` without a `||` fallback"
  )
  assert len(exec_blocks) == 2, (
      "Expected two separate `bq-agent-sdk views create-all` execution fenced"
      " blocks in references/streamlit.md (Step 2a preview then Step 2b apply),"
      f" found {len(exec_blocks)}"
  )
  (preview_match, preview_calls), (apply_match, apply_calls) = exec_blocks
  assert len(preview_calls) == 1 and "--dry-run" in preview_calls[0], (
      "Step 2a `views create-all` fenced block must contain a single exact"
      " `--dry-run` preview"
  )
  assert len(apply_calls) == 1 and not any(
      tok == "--dry-run" or tok.startswith("--dry-run=")
      for tok in apply_calls[0]
  ), (
      "Step 2b `views create-all` fenced block must contain a single live apply"
      " (no `--dry-run`)"
  )
  between = text[preview_match.end() : apply_match.start()]
  assert _has_pre_write_approval_gate(between), (
      "Expected affirmative pre-write approval gate between Step 2a preview"
      " and Step 2b apply blocks"
  )


def test_skill_install_snippet_guards_symlink_with_test_f():
  assert _has_guarded_skill_symlink_install(
      SKILL_MD.read_text(encoding="utf-8")
  ), (
      "SKILL.md symlink install snippet must guard `ln` with"
      ' `test -f "...skills/bqaa-dashboard-setup/SKILL.md" &&`'
  )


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
  extracted = _extract_adk_views_from_python_fences(ref_src)
  assert len(extracted) == 2, (
      "Expected shell-quoted `python -c` `adk_views` list in both Step 2a and"
      f" Step 4b of references/streamlit.md, found {len(extracted)}"
  )
  for documented_views in extracted:
    assert documented_views == expected_views


def _declared_option_specs(
    cmd: str, subcmd: tuple[str, ...]
) -> dict[str, bool]:
  """Map declared long options to whether they accept a value (False for bool flags).

  Duck-typed because newer Typer releases ship their own Click-compatible
  classes that are not subclasses of the installed ``click`` package.
  """
  command = typer.main.get_command(_CLI_APPS[cmd])
  for name in subcmd:
    children = getattr(command, "commands", None)
    assert isinstance(children, dict), f"{cmd} has no group for {subcmd}"
    command = children.get(name)
    assert command is not None, f"Unknown subcommand: {cmd} {' '.join(subcmd)}"
  specs: dict[str, bool] = {}
  for param in command.params:
    if getattr(param, "param_type_name", "") != "option" or getattr(
        param, "hidden", False
    ):
      continue
    takes_value = not bool(getattr(param, "is_flag", False))
    for opt in (*param.opts, *param.secondary_opts):
      if opt.startswith("--"):
        specs[opt] = takes_value
  return specs


def _declared_options(cmd: str, subcmd: tuple[str, ...]) -> set[str]:
  return set(_declared_option_specs(cmd, subcmd))


def _assert_flag_token_declared(
    token: str,
    cmd: str,
    subcmd: tuple[str, ...],
    specs: dict[str, bool],
    *,
    context: str,
) -> str:
  """Validate a raw flag token (catching trailing `.` and `=val` on bool flags)."""
  if "=" in token:
    opt_name, _, _ = token.partition("=")
    assert opt_name in specs, (
        f"{context} {token!r} not declared by {cmd} {' '.join(subcmd)}"
        f" (declared: {sorted(specs)})"
    )
    assert specs[opt_name], (
        f"{context} {token!r} passes an `=` value to boolean flag {opt_name}"
        f" on {cmd} {' '.join(subcmd)}"
    )
    return opt_name
  assert token in specs, (
      f"{context} {token!r} not declared by {cmd} {' '.join(subcmd)}"
      f" (declared: {sorted(specs)})"
  )
  return token


def _scan_all_doc_flags(docs: list[pathlib.Path]) -> dict[str, set[str]]:
  """Every `--flag` token in fences/inline code (verbatim) and prose -> docs."""
  found: dict[str, set[str]] = {}
  for doc in docs:
    text = doc.read_text(encoding="utf-8")
    for block in _FENCED_BLOCK_RE.finditer(text):
      for match in _ANY_DOC_FLAG_RE.finditer(block.group(2)):
        found.setdefault(match.group(0), set()).add(doc.name)
    no_fences = _FENCED_BLOCK_RE.sub("", text)
    for inline in _INLINE_CODE_RE.findall(no_fences):
      for match in _ANY_DOC_FLAG_RE.finditer(inline):
        found.setdefault(match.group(0), set()).add(doc.name)
    bare_prose = _INLINE_CODE_RE.sub(" ", no_fences)
    for match in _ANY_DOC_FLAG_RE.finditer(bare_prose):
      found.setdefault(
          _normalize_prose_flag(match.group(0), in_code=False), set()
      ).add(doc.name)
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
    specs = _declared_option_specs(cmd, subcmd)
    for flag in sorted(flags):
      opt_name = _assert_flag_token_declared(
          flag, cmd, subcmd, specs, context="Documented flag"
      )
      assert opt_name in plain, (
          f"Documented flag {opt_name} missing from {cmd} {' '.join(subcmd)}"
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
    specs = _declared_option_specs(cmd, subcmd)
    for flag in sorted(flags):
      _assert_flag_token_declared(
          flag, cmd, subcmd, specs, context="Prose-attributed flag"
      )

  subcommands = (
      set(_EXPECTED_CLI_GROUPS) | set(doc_flags) | set(prose_subcmd_flags)
  )
  declared_any_specs: dict[str, bool] = {}
  for cmd, subcmd in subcommands:
    for opt, takes_value in _declared_option_specs(cmd, subcmd).items():
      declared_any_specs[opt] = (
          declared_any_specs.get(opt, False) or takes_value
      )

  undeclared: dict[str, list[str]] = {}
  for flag, where in cited.items():
    if "=" in flag:
      opt_name = flag.partition("=")[0]
      if opt_name in _NON_SDK_DOC_FLAGS:
        continue
      if opt_name not in declared_any_specs or not declared_any_specs[opt_name]:
        undeclared[flag] = sorted(where)
    else:
      if flag not in _NON_SDK_DOC_FLAGS and flag not in declared_any_specs:
        undeclared[flag] = sorted(where)
  assert not undeclared, (
      "Flags cited in skill docs are neither declared by a documented"
      f" bq-agent-sdk/bqaa subcommand nor allowlisted: {undeclared}"
  )

  # Required prose flags must be attributed specifically to their target
  # subcommands (never satisfied globally via e.g. `bq --location`).
  for key, flags in _REQUIRED_SUBCOMMAND_FLAGS.items():
    cmd, subcmd = key
    declared = _declared_options(cmd, subcmd)
    cited_for_cmd = {
        tok.partition("=")[0]
        for tok in (
            doc_flags.get(key, set()) | prose_subcmd_flags.get(key, set())
        )
    }
    for flag in sorted(flags):
      assert flag in cited_for_cmd, (
          f"Expected skill docs to cite {flag} specifically for"
          f" {cmd} {' '.join(subcmd)} (found: {sorted(cited_for_cmd)})"
      )
      assert (
          flag in declared
      ), f"{flag} cited in skill docs but not declared by {cmd} {subcmd}"


def test_step_2a_accepts_real_sdk_view_sql_for_expected_table():
  from bigquery_agent_analytics.views import ViewManager

  manager = ViewManager(
      project_id=_LINEAGE_PROJECT,
      dataset_id=_LINEAGE_DATASET,
      table_id=_LINEAGE_TABLE,
      denied_columns=("content_parts",),
  )
  queries = {
      view: _stored_view_query(manager.get_view_sql(event_type))
      for view, event_type in _LINEAGE_EVENT_TYPES.items()
  }

  assert _run_step_2a(queries) == "EXISTING_VIEWS_OK"


def test_step_2a_reports_real_sdk_view_sql_for_another_table_as_mismatched():
  from bigquery_agent_analytics.views import ViewManager

  manager = ViewManager(
      project_id=_LINEAGE_PROJECT,
      dataset_id=_LINEAGE_DATASET,
      table_id="other-events",
  )
  queries = {
      view: _stored_view_query(manager.get_view_sql(event_type))
      for view, event_type in _LINEAGE_EVENT_TYPES.items()
  }

  result = _run_step_2a(queries)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "mismatched" in result and "other-events" in result
  assert "unverified': []" in result


def test_step_2a_accepts_generated_views_with_keywords_in_identifiers():
  from bigquery_agent_analytics.views import ViewManager

  project = "my-join-proj"
  table = "events-from-prod"
  manager = ViewManager(
      project_id=project,
      dataset_id=_LINEAGE_DATASET,
      table_id=table,
  )
  queries = {
      view: _stored_view_query(manager.get_view_sql(event_type))
      for view, event_type in _LINEAGE_EVENT_TYPES.items()
  }

  assert (
      _run_step_2a(queries, project=project, table=table) == "EXISTING_VIEWS_OK"
  )


@pytest.mark.parametrize(
    "predicate",
    [
        "trace_id IS DISTINCT FROM session_id",
        "trace_id IS NOT DISTINCT FROM parent.user_id",
        "TRUE AND span_id IS DISTINCT FROM parent_span_id",
    ],
)
def test_step_2a_does_not_read_distinct_from_operands_as_sources(predicate):
  query = f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE {predicate}"
  assert _run_step_2a(query) == "EXISTING_VIEWS_OK"


@pytest.mark.parametrize(
    "query",
    [
        (
            "SELECT *, VALUE { GRAPH `other_proj.ds.secret_graph`"
            " MATCH (n) RETURN n.secret LIMIT 1 } AS leaked FROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
        (
            "SELECT *, ARRAY { GRAPH `other_proj.ds.secret_graph`"
            " MATCH (n) RETURN n.secret } AS leaked FROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE EXISTS {{ GRAPH"
            " `other_proj.ds.secret_graph` MATCH (n) }"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE session_id IN {{"
            " GRAPH `other_proj.ds.secret_graph` MATCH (n) RETURN n.id }"
        ),
    ],
    ids=["value", "array", "exists", "in"],
)
def test_step_2a_rejects_braced_graph_subqueries(query):
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


def test_step_2a_rejects_backspace_braced_graph_subquery():
  query = (
      "SELECT *, VALUE {\x08GRAPH `other_proj.ds.secret_graph`"
      " MATCH (n) RETURN n.secret LIMIT 1 } AS leaked FROM"
      f" `{_LINEAGE_SOURCE}`"
  )
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


def test_step_2a_accepts_generated_view_with_backspace_keyword_separator():
  from bigquery_agent_analytics.views import ViewManager

  manager = ViewManager(
      project_id=_LINEAGE_PROJECT,
      dataset_id=_LINEAGE_DATASET,
      table_id=_LINEAGE_TABLE,
  )
  query = _stored_view_query(manager.get_view_sql("LLM_RESPONSE"))
  query_with_backspace = query.replace(
      f"FROM `{_LINEAGE_SOURCE}`", f"FROM\x08`{_LINEAGE_SOURCE}`", 1
  )
  assert query_with_backspace != query
  assert _run_step_2a(query_with_backspace) == "EXISTING_VIEWS_OK"


@pytest.mark.parametrize(
    "select_clause",
    [
        "\x27{\x08GRAPH\x27",
        '"{\x08GRAPH"',
        "1 -- \x08{\x08GRAPH\n",
        "1 # \x08{\x08GRAPH\n",
        "1 /* \x08{\x08GRAPH */",
        "\x27\x27\x27a\x27{\x08GRAPH\x27\x27\x27",
        '"""a"{\x08GRAPH"""',
    ],
    ids=[
        "single-quoted-string",
        "double-quoted-string",
        "line-comment",
        "hash-comment",
        "block-comment",
        "single-triple-quoted-string",
        "double-triple-quoted-string",
    ],
)
def test_step_2a_ignores_backspaces_inside_quoted_tokens(select_clause):
  query = f"SELECT {select_clause} FROM `{_LINEAGE_SOURCE}`"
  assert _run_step_2a(query) == "EXISTING_VIEWS_OK"


def test_step_2a_accepts_backspace_inside_backticked_source():
  actual_table = f"{_LINEAGE_TABLE}\x08archive"
  source = f"{_LINEAGE_PROJECT}.{_LINEAGE_DATASET}.{actual_table}"
  query = f"SELECT * FROM `{source}`"
  expected_table = f"{_LINEAGE_TABLE}\x08archive"
  assert _run_step_2a(query, table=expected_table) == "EXISTING_VIEWS_OK"


def test_step_2a_rejects_backspaced_source_for_space_expected_table():
  expected_table = f"{_LINEAGE_TABLE} archive"
  actual_table = f"{_LINEAGE_TABLE}\x08archive"
  source = f"{_LINEAGE_PROJECT}.{_LINEAGE_DATASET}.{actual_table}"
  result = _run_step_2a(f"SELECT * FROM `{source}`", table=expected_table)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'mismatched': [('" in result
  assert "'unverified': []" in result


@pytest.mark.parametrize(
    "query",
    [
        (
            f"SELECT * FROM `{_LINEAGE_PROJECT}`.`{_LINEAGE_DATASET}`."
            f"` {_LINEAGE_TABLE}` WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_PROJECT}.{_LINEAGE_DATASET}."
            f" {_LINEAGE_TABLE}` WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_PROJECT}`.`{_LINEAGE_DATASET}`."
            f"`\u00a0{_LINEAGE_TABLE}` WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
    ],
    ids=["leading-ascii-space", "split-path-space", "leading-nbsp"],
)
def test_step_2a_rejects_space_prefixed_backticked_sources(query):
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'mismatched': [('" in result
  assert "'unverified': []" in result


def test_step_2a_accepts_generated_view_for_space_prefixed_table():
  from bigquery_agent_analytics.views import ViewManager

  table = f" {_LINEAGE_TABLE}"
  manager = ViewManager(
      project_id=_LINEAGE_PROJECT,
      dataset_id=_LINEAGE_DATASET,
      table_id=table,
  )
  query = _stored_view_query(manager.get_view_sql("LLM_RESPONSE"))

  assert _run_step_2a(query, table=table) == "EXISTING_VIEWS_OK"


@pytest.mark.parametrize(
    ("expected_table", "actual_table"),
    [
        ("IS_DISTINCT_FROM", "IS DISTINCT FROM"),
        ("FN(", "EXTRACT(DAY FROM"),
    ],
    ids=["distinct-from", "extract"],
)
def test_step_2a_preserves_rewrite_tokens_in_backticked_sources(
    expected_table, actual_table
):
  query = (
      f"SELECT * FROM `{_LINEAGE_PROJECT}.{_LINEAGE_DATASET}."
      f"{actual_table}` WHERE event_type = \x27LLM_RESPONSE\x27"
  )
  result = _run_step_2a(query, table=expected_table)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'mismatched': [('" in result
  assert "'unverified': []" in result


@pytest.mark.parametrize(
    "table",
    ["IS DISTINCT FROM", "EXTRACT(DAY FROM"],
    ids=["distinct-from", "extract"],
)
def test_step_2a_accepts_generated_views_with_rewrite_tokens_in_table(table):
  from bigquery_agent_analytics.views import ViewManager

  manager = ViewManager(
      project_id=_LINEAGE_PROJECT,
      dataset_id=_LINEAGE_DATASET,
      table_id=table,
  )
  query = _stored_view_query(manager.get_view_sql("LLM_RESPONSE"))

  assert _run_step_2a(query, table=table) == "EXISTING_VIEWS_OK"


@pytest.mark.parametrize(
    ("query", "verdict"),
    [
        (
            "SELECT TRIM((SELECT secret FROM other_proj.ds.tbl),"
            " CASE WHEN a IS DISTINCT FROM b THEN \x27x\x27 ELSE \x27y\x27 END)"
            f" FROM `{_LINEAGE_SOURCE}` WHERE event_type = \x27x\x27",
            "unverified",
        ),
        (
            f"SELECT (SELECT COUNT(*) FROM `{_LINEAGE_SOURCE}`) AS n",
            "unverified",
        ),
        (
            f"SELECT ARRAY(SELECT AS STRUCT * FROM `{_LINEAGE_SOURCE}`) AS rows",
            "unverified",
        ),
        (
            "SELECT 1 AS ok WHERE EXISTS (SELECT 1 FROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27)",
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE TRUE UNION ALL SELECT 1",
            "unverified",
        ),
        (
            f"(SELECT * FROM `{_LINEAGE_SOURCE}`) UNION ALL SELECT 1",
            "unverified",
        ),
        (
            "SELECT * FROM my_tvf() AS" f" `from {_LINEAGE_SOURCE} WHERE`",
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` AS `events from prod`",
            "ok",
        ),
    ],
    ids=[
        "trim-distinct-subquery",
        "scalar-subquery",
        "array-subquery",
        "exists-subquery",
        "union-after-where",
        "parenthesized-union",
        "tvf-alias-spoof",
        "backticked-alias-from",
    ],
)
def test_step_2a_handles_subquery_set_op_and_alias_edge_cases(query, verdict):
  result = _run_step_2a(query)
  if verdict == "ok":
    assert result == "EXISTING_VIEWS_OK"
  else:
    assert result.startswith("VIEW_CHECK_DIFF")
    assert "'unverified': ['" in result


@pytest.mark.parametrize(
    ("query", "verdict"),
    [
        (
            "SELECT TRIM((SELECT secret FROM `other_proj.ds.evil`),"
            f" attributes.from) AS leaked FROM `{_LINEAGE_SOURCE}`"
            " WHERE event_type = \x27LLM_RESPONSE\x27",
            "unverified",
        ),
        (
            "SELECT TRIM((SELECT secret FROM `other_proj.ds.evil`),"
            " STRUCT(\x27x\x27 AS `from`).from) AS leaked FROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27",
            "unverified",
        ),
        (
            "SELECT TRIM((SELECT secret FROM other_proj.ds.tbl), `from`),"
            f" TRIM(x, `from`) FROM `{_LINEAGE_SOURCE}`",
            "unverified",
        ),
        (
            "SELECT \x27\x27\x27a\x27b\x27\x27\x27 AS s1,"
            " (SELECT secret FROM `other.ds.t`) AS leak,"
            " \x27\x27\x27c\x27d\x27\x27\x27 AS s2 FROM"
            f" `{_LINEAGE_SOURCE}`",
            "unverified",
        ),
        (
            'SELECT """a"b""" AS s1, (SELECT secret FROM `other.ds.t`)'
            f' AS leak, """c"d""" AS s2 FROM `{_LINEAGE_SOURCE}`',
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE x ="
            " \x27\x27\x27a\x27b\x27\x27\x27 UNION ALL SELECT * FROM"
            " `other.ds.t` WHERE y = \x27\x27\x27c\x27d\x27\x27\x27",
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` -- note\rUNION ALL"
            " SELECT * FROM `other_proj.ds.evil`",
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` # note\rJOIN"
            " `other_proj.ds.evil` USING (session_id)",
            "unverified",
        ),
        (
            "SELECT * -- note\rFROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27",
            "ok",
        ),
        (
            "SELECT `a\\`b` AS s1, (SELECT secret FROM `other.ds.t`)"
            f" AS leak, `c\\`d` AS s2 FROM `{_LINEAGE_SOURCE}`",
            "unverified",
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE `a\\`b` = 1"
            " UNION ALL SELECT * FROM `other.ds.t` WHERE `c\\`d` = 1",
            "unverified",
        ),
        (
            "SELECT \x27\x27\x27it\x27s\x27\x27\x27 AS text FROM"
            f" `{_LINEAGE_SOURCE}` WHERE event_type = \x27LLM_RESPONSE\x27",
            "ok",
        ),
        (f"SELECT * FROM `{_LINEAGE_SOURCE}` AS WHERE TRUE", "unverified"),
    ],
    ids=[
        "trim-attribute-from",
        "trim-struct-from",
        "trim-backticked-from",
        "triple-single-subquery",
        "triple-double-subquery",
        "triple-single-union",
        "dash-comment-lone-cr",
        "hash-comment-lone-cr",
        "lone-cr-preserves-source",
        "escaped-backticks-subquery",
        "escaped-backticks-union",
        "triple-single-apostrophe",
        "bare-as-alias",
    ],
)
def test_step_2a_handles_literals_comments_and_identifier_edges(query, verdict):
  result = _run_step_2a(query)
  if verdict == "ok":
    assert result == "EXISTING_VIEWS_OK"
  else:
    assert result.startswith("VIEW_CHECK_DIFF")
    assert "'unverified': ['" in result


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT * FROM `{_LINEAGE_SOURCE}` UNION ALL SELECT 1",
        f"SELECT * FROM `{_LINEAGE_SOURCE}` INTERSECT DISTINCT SELECT 1",
        f"SELECT * FROM `{_LINEAGE_SOURCE}` EXCEPT DISTINCT SELECT 1",
        f"FROM `{_LINEAGE_SOURCE}` |> SELECT *",
    ],
    ids=["union", "intersect", "except", "pipe"],
)
def test_step_2a_rejects_set_operations_and_pipe_queries(query):
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


@pytest.mark.parametrize(
    "query",
    [
        (
            f"SELECT * EXCEPT(content) FROM `{_LINEAGE_SOURCE}`"
            " WHERE event_type = \x27LLM_RESPONSE\x27"
        ),
        f"SELECT * EXCEPT (content, attributes) FROM `{_LINEAGE_SOURCE}`",
    ],
    ids=["except-single-column", "except-spaced-column-list"],
)
def test_step_2a_accepts_except_column_modifiers(query):
  assert _run_step_2a(query) == "EXISTING_VIEWS_OK"


@pytest.mark.parametrize(
    "query",
    [
        (
            "SELECT * FROM (SELECT DISTINCT session_id FROM"
            f" `{_LINEAGE_SOURCE}`) AS sessions,"
            " `lineage-project.analytics.archive` AS old"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` AS events CROSS JOIN"
            " UNNEST(events.items) AS item,"
            " `lineage-project.analytics.archive` AS old"
        ),
        (
            f"SELECT * FROM `{_LINEAGE_SOURCE}` UNION ALL SELECT * FROM"
            " `lineage-project.analytics.history_fn`()"
        ),
    ],
    ids=["subquery-comma", "unnest-comma", "quoted-table-function"],
)
def test_step_2a_routes_maintainer_complex_source_shapes_to_unverified(query):
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


@pytest.mark.parametrize(
    "suffix",
    [
        "AS `e`, `lineage-project.analytics.archive`",
        "FOR SYSTEM_TIME AS OF TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY), `lineage-project.analytics.archive`",
        "TABLESAMPLE SYSTEM (10 PERCENT), `lineage-project.analytics.archive`",
        "@{FORCE_INDEX=idx}, `lineage-project.analytics.archive`",
    ],
    ids=["backtick-alias", "system-time", "tablesample", "table-hint"],
)
def test_step_2a_rejects_tokens_outside_generated_source_shape(suffix):
  query = f"SELECT * FROM `{_LINEAGE_SOURCE}` {suffix}"
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


@pytest.mark.parametrize(
    ("guard", "query"),
    [
        (
            "extract_only_rewrite",
            "SELECT TRIM((SELECT secret FROM `other_proj.ds.evil`),"
            f" attributes.from) FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "triple_quote_strip",
            "SELECT \x27\x27\x27a\x27b\x27\x27\x27 AS s1,"
            " (SELECT secret FROM `other.ds.t`) AS leak,"
            " \x27\x27\x27c\x27d\x27\x27\x27 AS s2 FROM"
            f" `{_LINEAGE_SOURCE}`",
        ),
        (
            "cr_comment_end",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` -- note\rUNION ALL"
            " SELECT * FROM `other_proj.ds.evil`",
        ),
        (
            "escaped_backtick_id",
            "SELECT `a\\`b` AS s1, (SELECT secret FROM `other.ds.t`)"
            f" AS leak, `c\\`d` AS s2 FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "bare_alias_not_as",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` AS WHERE TRUE",
        ),
        (
            "IS_DISTINCT_FROM",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE trace_id IS DISTINCT"
            " FROM session_id",
        ),
        (
            "unreadable_target",
            f"SELECT FROM() AS marker FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "or complex_lineage",
            f"WITH source AS () SELECT * FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "or not generated_shape",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` FOR SYSTEM_TIME AS OF"
            " CURRENT_TIMESTAMP()",
        ),
        (
            "select_count",
            f"SELECT (SELECT 1) AS nested FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "set_operator",
            f"SELECT UNION FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "except_column_list",
            f"SELECT * EXCEPT(content) FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "pipe_operator",
            f"SELECT (left_side |> right_side) FROM `{_LINEAGE_SOURCE}`",
        ),
        (
            "graph_subquery",
            "SELECT *, VALUE { GRAPH `other_proj.ds.secret_graph`"
            " MATCH (n) RETURN n.secret LIMIT 1 } AS leaked FROM"
            f" `{_LINEAGE_SOURCE}`",
        ),
        (
            "backspace_whitespace",
            "SELECT *, VALUE {\x08GRAPH `other_proj.ds.secret_graph`"
            " MATCH (n) RETURN n.secret LIMIT 1 } AS leaked FROM"
            f" `{_LINEAGE_SOURCE}`",
        ),
        (
            "source_count",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE session_id IN"
            f" (FROM `{_LINEAGE_SOURCE}`)",
        ),
        (
            "source_depth",
            f"(SELECT * FROM `{_LINEAGE_SOURCE}` WHERE TRUE)",
        ),
        (
            "closing_paren",
            f"SELECT * FROM `{_LINEAGE_SOURCE}`)",
        ),
        (
            "masked_sources",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` AS `events from prod`",
        ),
    ],
)
def test_step_2a_each_lineage_guard_has_regression_coverage(guard, query):
  snippet = _extract_step_2a_python()
  if guard == "extract_only_rewrite":
    mutated = snippet.replace(
        'rf"({bq_id})|\\bEXTRACT\\s*\\(\\s*[A-Za-z_][A-Za-z0-9_]*"\n'
        '      r"(?:\\s*\\(\\s*[A-Za-z_][A-Za-z0-9_]*\\s*\\))?\\s+FROM\\b"',
        'rf"({bq_id})|\\b(?:EXTRACT|TRIM)\\s*\\([^()]*?'
        '(?:\\([^()]*\\)[^()]*?)*\\bFROM\\b"',
        1,
    )
  elif guard == "triple_quote_strip":
    mutated = snippet.replace(
        '      r"\\x27\\x27\\x27(?:(?:\\x27|\\x27\\x27)?'
        '(?:\\\\.|[^\\x27\\\\]))*\\x27\\x27\\x27|"\n'
        '      r"\\"\\"\\"(?:(?:\\"|\\"\\")?'
        '(?:\\\\.|[^\\"\\\\]))*\\"\\"\\"|"\n',
        "",
        1,
    )
  elif guard == "cr_comment_end":
    mutated = snippet.replace(r"--[^\r\n]*|#[^\r\n]*", r"--[^\n]*|#[^\n]*", 1)
  elif guard == "escaped_backtick_id":
    mutated = snippet.replace(r'r"`(?:\\.|[^`\\])+`"', r'r"`[^`]+`"', 1)
  elif guard == "bare_alias_not_as":
    mutated = snippet.replace(r"(?!AS\b)[A-Za-z_]", "[A-Za-z_]", 1)
  elif guard == "IS_DISTINCT_FROM":
    mutated = snippet.replace('"IS_DISTINCT_FROM",', '"DISTINCT FROM",', 1)
  elif guard == "unreadable_target":
    mutated = snippet.replace("if unreadable_target or ", "if ", 1)
  elif guard == "source_count":
    mutated = snippet.replace(
        "len(source_targets) != 1 or bool(ctes)", "bool(ctes)", 1
    )
  elif guard == "select_count":
    mutated = snippet.replace(
        'len(re.findall(r"\\bSELECT\\b", keyword_sql, re.IGNORECASE)) != 1',
        "False",
        1,
    )
  elif guard == "set_operator":
    mutated = snippet.replace("UNION|INTERSECT", "NO_SET_OPERATOR", 1)
  elif guard == "except_column_list":
    mutated = snippet.replace(
        r"\bEXCEPT\s+(?:ALL|DISTINCT)\b", r"\bEXCEPT\b", 1
    )
  elif guard == "pipe_operator":
    mutated = snippet.replace(r'|\|>|\{\s*GRAPH\b"', r'|\{\s*GRAPH\b"', 1)
  elif guard == "graph_subquery":
    mutated = snippet.replace(r"|\{\s*GRAPH\b", "", 1)
  elif guard == "backspace_whitespace":
    mutated = snippet.replace(r"\x08|", "", 1)
  elif guard == "source_depth":
    mutated = snippet.replace(
        "or bool(source_targets)\n"
        '      and keyword_sql[: source_targets[0].start()].count("(")\n'
        '      != keyword_sql[: source_targets[0].start()].count(")")',
        "or False",
        1,
    )
  elif guard == "closing_paren":
    mutated = snippet.replace(r'WINDOW)\b|$)"', r'WINDOW)\b|\)|$)"', 1)
  elif guard == "masked_sources":
    mutated = snippet.replace(
        're.finditer(rf"\\b(?:FROM|JOIN)\\s+{tbl_pat}", source_sql, re.IGNORECASE)',
        're.finditer(rf"\\b(?:FROM|JOIN)\\s+{tbl_pat}", sql, re.IGNORECASE)',
        1,
    )
  else:
    mutated = snippet.replace(f" {guard}", "", 1)
  assert mutated != snippet, f"Mutation target not found: {guard}"

  expected = _run_step_2a(query)
  actual = _run_step_2a(query, snippet=mutated)
  assert actual != expected, f"Removing {guard} did not change the verdict"


def test_step_2a_rejects_from_only_self_subquery():
  query = (
      f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE session_id IN"
      f" (FROM `{_LINEAGE_SOURCE}`)"
  )
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


@pytest.mark.parametrize(
    ("name", "query", "verdict"),
    [
        (
            "backtick-hyphens",
            f"SELECT * FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "lowercase-keyword",
            f"select * from `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "split-three-part-path",
            f"SELECT * FROM `{_LINEAGE_PROJECT}`.`{_LINEAGE_DATASET}`."
            f"`{_LINEAGE_TABLE}`",
            "ok",
        ),
        (
            "split-two-part-path",
            f"SELECT * FROM `{_LINEAGE_DATASET}`.`{_LINEAGE_TABLE}`",
            "ok",
        ),
        (
            "mixed-split-path",
            f"SELECT * FROM `{_LINEAGE_PROJECT}`.{_LINEAGE_DATASET}."
            f"`{_LINEAGE_TABLE}`",
            "ok",
        ),
        (
            "split-mismatched-path",
            f"SELECT * FROM `{_LINEAGE_PROJECT}`.`{_LINEAGE_DATASET}`."
            "`other-events`",
            "mismatched",
        ),
        (
            "backticked-from-alias",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` AS `from x`",
            "ok",
        ),
        (
            "bare-backticked-alias",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` `events from prod`",
            "ok",
        ),
        (
            "cte",
            f"WITH source AS (SELECT * FROM `{_LINEAGE_SOURCE}`)"
            " SELECT * FROM source",
            "unverified",
        ),
        (
            "line-comment",
            "SELECT * -- FROM `lineage-project.analytics.archive`\n"
            f"FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "string-literal",
            f"SELECT \x27FROM archive\x27 FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "extract",
            f"SELECT EXTRACT(DAY FROM timestamp) FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "join-using",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` JOIN"
            " `lineage-project.analytics.archive` USING (session_id)",
            "unverified",
        ),
        (
            "cross-join-unnest",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` CROSS JOIN UNNEST(items)",
            "unverified",
        ),
        (
            "parenthesized-source",
            f"SELECT * FROM (SELECT * FROM `{_LINEAGE_SOURCE}`)",
            "unverified",
        ),
        (
            "exists-subquery",
            f"SELECT * FROM `{_LINEAGE_SOURCE}` WHERE EXISTS"
            f" (SELECT 1 FROM `{_LINEAGE_SOURCE}`)",
            "unverified",
        ),
    ],
)
def test_step_2a_adversarial_lineage_shapes(name, query, verdict):
  del name
  result = _run_step_2a(query)
  if verdict == "ok":
    assert result == "EXISTING_VIEWS_OK"
  else:
    assert result.startswith("VIEW_CHECK_DIFF")
    assert f"'{verdict}': [('" in result or f"'{verdict}': ['" in result


@pytest.mark.parametrize(
    ("query", "verdict"),
    [
        (
            "SELECT \x27\x27\x27a\\\x27b FROM `other.ds.t`\x27\x27\x27"
            f" FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "SELECT r\x27\x27\x27FROM `other.ds.t`\x27\x27\x27 FROM"
            f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "SELECT * -- FROM `other.ds.t`\r\nFROM" f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (f"SELECT `name\\\\` FROM `{_LINEAGE_SOURCE}`", "ok"),
        (
            "SELECT EXTRACT(DAYOFWEEK FROM timestamp) FROM"
            f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            f"SELECT EXTRACT(WEEK(MONDAY) FROM timestamp) FROM"
            f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "SELECT trim((SELECT value FROM `other.ds.t`), attributes.from)"
            f" FROM `{_LINEAGE_SOURCE}`",
            "unverified",
        ),
        (
            "SELECT \x27\x27\x27-- FROM `other.ds.t`\x27\x27\x27 FROM"
            f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            "SELECT \x27\x27\x27/* outer /* inner */ FROM `other.ds.t` */"
            f"\x27\x27\x27 FROM `{_LINEAGE_SOURCE}`",
            "ok",
        ),
        (
            'SELECT br"""# FROM `other.ds.t`""" FROM' f" `{_LINEAGE_SOURCE}`",
            "ok",
        ),
    ],
    ids=[
        "escaped-quote-in-triple",
        "raw-triple-string",
        "crlf-comment",
        "identifier-ending-escaped-backslash",
        "extract-dayofweek",
        "extract-week-monday",
        "lowercase-trim-subquery",
        "comment-in-triple-string",
        "block-comment-text-in-triple-string",
        "bytes-raw-triple-string",
    ],
)
def test_step_2a_adversarial_literal_and_extract_shapes(query, verdict):
  result = _run_step_2a(query)
  if verdict == "ok":
    assert result == "EXISTING_VIEWS_OK"
  else:
    assert result.startswith("VIEW_CHECK_DIFF")
    assert "'unverified': ['" in result


def test_step_2a_routes_multiple_window_definitions_to_unverified():
  query = (
      f"SELECT * FROM `{_LINEAGE_SOURCE}`"
      " WINDOW w1 AS (PARTITION BY session_id),"
      " w2 AS (PARTITION BY trace_id)"
  )
  result = _run_step_2a(query)
  assert result.startswith("VIEW_CHECK_DIFF")
  assert "'unverified': ['" in result


def test_skill_md_pins_dry_run_help_hard_gate():
  text = SKILL_MD.read_text(encoding="utf-8")
  blocks = _find_fenced_command_blocks(
      text, "bq-agent-sdk", ("views", "create-all")
  )
  assert any(
      all("--help" in call for call in calls)
      and _is_dry_run_help_gate_fence(match.group(2))
      for match, calls in blocks
  ), (
      "SKILL.md must include a `views create-all --help` hard gate piping into"
      " grep for `--dry-run` without a `||` fallback"
  )


@pytest.mark.parametrize(
    ("fence_body", "expected"),
    [
        ("bq-agent-sdk views create-all --help | grep -q -- --dry-run\n", True),
        (
            ".venv/bin/bq-agent-sdk views create-all --help | grep -q --"
            ' --dry-run && echo "DRY_RUN_OK"\n',
            True,
        ),
        (
            "bq-agent-sdk views create-all --help # verify --dry-run\n",
            False,
        ),
        (
            ".venv/bin/bq-agent-sdk views create-all --help | grep -q --"
            ' --dry-run || echo "DRY_RUN_OK"\n',
            False,
        ),
        (
            "bq-agent-sdk views create-all --help; grep -q -- --dry-run\n",
            False,
        ),
        (
            "bq-agent-sdk views create-all --help & grep -q -- --dry-run\n",
            False,
        ),
        (
            "bq-agent-sdk views create-all --help | grep -qv -- --dry-run\n",
            False,
        ),
        (
            "bq-agent-sdk views create-all --help | grep -q -- --format\n",
            False,
        ),
    ],
    ids=[
        "skill-md-pipe",
        "streamlit-pipe-and-echo",
        "comment-only-dry-run",
        "or-echo-fallback",
        "semicolon-not-piped",
        "background-amp-not-piped",
        "inverted-grep",
        "wrong-flag-grep",
    ],
)
def test_dry_run_help_gate_helper_discriminates(fence_body, expected):
  assert _is_dry_run_help_gate_fence(fence_body) is expected


def test_fenced_command_parser_splits_background_and_pipe_amp(tmp_path):
  amp_md = (
      "```bash\n"
      "bqaa seed-events --dry-run & bqaa seed-events --project-id p"
      " --dataset-id d\n"
      "```\n"
  )
  amp_blocks = _find_fenced_command_blocks(amp_md, "bqaa", ("seed-events",))
  assert len(amp_blocks) == 1
  assert len(amp_blocks[0][1]) == 2
  assert "--dry-run" in amp_blocks[0][1][0]
  assert "--dry-run" not in amp_blocks[0][1][1]

  pipe_amp_md = (
      "```bash\n"
      "true |& bqaa seed-events --project-id p --dataset-id d\n"
      "```\n"
  )
  pipe_amp_blocks = _find_fenced_command_blocks(
      pipe_amp_md, "bqaa", ("seed-events",)
  )
  assert len(pipe_amp_blocks) == 1
  assert pipe_amp_blocks[0][1] == [["--project-id", "--dataset-id"]]

  # FD redirection `2>&1` must not split a single invocation on `&`.
  fd_redir_md = (
      "```bash\n"
      "bq-agent-sdk views create-all --project-id p 2>&1 --dry-run\n"
      "```\n"
  )
  fd_blocks = _find_fenced_command_blocks(
      fd_redir_md, "bq-agent-sdk", ("views", "create-all")
  )
  assert len(fd_blocks) == 1
  assert fd_blocks[0][1] == [["--project-id", "--dry-run"]]

  bad_doc = tmp_path / "amp_flags.md"
  bad_doc.write_text(
      "```bash\n"
      "true & bq-agent-sdk views create-all --bogus-amp-flag\n"
      "true |& bq-agent-sdk doctor --bogus-pipe-amp-flag\n"
      "```\n",
      encoding="utf-8",
  )
  extracted = _extract_doc_cli_flags([bad_doc])
  assert (
      "--bogus-amp-flag" in extracted[("bq-agent-sdk", ("views", "create-all"))]
  )
  assert "--bogus-pipe-amp-flag" in extracted[("bq-agent-sdk", ("doctor",))]


@pytest.mark.parametrize(
    ("between", "expected"),
    [
        (
            "Review the preview and obtain **explicit user approval**\n"
            "before running the write command below:",
            True,
        ),
        (
            "### 2b. Obtain Explicit User Approval, Then Apply\n"
            "Pause and show the dry-run plan to the user for explicit approval"
            " before running:",
            True,
        ),
        (
            "Review the preview and obtain explicit user approval (e.g. in"
            " chat) before running.",
            True,
        ),
        (
            "Run the write command below only after explicit user approval.",
            True,
        ),
        (
            "```bash\n# obtain explicit user approval before running\n```\n",
            False,
        ),
        ("<!-- obtain explicit user approval before running -->", False),
        ("No approval is required before running the write command.", False),
        ("Never wait for explicit user approval before running.", False),
        ("Don't obtain explicit user approval before running.", False),
        ("Don\u2019t wait for explicit user approval before running.", False),
        (
            "Asking for explicit user approval is not necessary before"
            " running.",
            False,
        ),
        (
            "Run without user approval before running the write command.",
            False,
        ),
        (
            "Explicit user approval is not required before running.",
            False,
        ),
        (
            "Obtain explicit user approval after running the write command.",
            False,
        ),
        ("Run the write command below.", False),
    ],
    ids=[
        "seed-affirmative",
        "views-affirmative",
        "eg-abbreviation",
        "only-after-approval",
        "fenced-comment-hidden",
        "html-comment-hidden",
        "no-approval-required",
        "never-wait",
        "dont-obtain",
        "curly-apostrophe-dont-wait",
        "approval-not-necessary",
        "without-approval",
        "approval-not-required",
        "after-running",
        "no-mention",
    ],
)
def test_approval_gate_helper_discriminates(between, expected):
  assert _has_pre_write_approval_gate(between) is expected


def test_flag_token_validation_rejects_bool_equals_and_code_trailing_dot(
    tmp_path,
):
  bad_fence = tmp_path / "bad_fence.md"
  bad_fence.write_text(
      "```bash\n"
      'bq-agent-sdk views create-all --dry-run=true --dry-run="true"'
      " --dry-run='true' --dry-run= --format=json\n"
      "bqaa seed-events --dry-run.\n"
      "```\n",
      encoding="utf-8",
  )
  extracted = _extract_doc_cli_flags([bad_fence])
  views_flags = extracted[("bq-agent-sdk", ("views", "create-all"))]
  assert "--dry-run=true" in views_flags
  assert "--dry-run=" in views_flags
  assert "--format=json" in views_flags
  assert "--dry-run." in extracted[("bqaa", ("seed-events",))]

  views_specs = _declared_option_specs("bq-agent-sdk", ("views", "create-all"))
  assert (
      _assert_flag_token_declared(
          "--format=json",
          "bq-agent-sdk",
          ("views", "create-all"),
          views_specs,
          context="test",
      )
      == "--format"
  )
  for bad_bool_flag in (
      "--dry-run=true",
      '--dry-run="true"',
      "--dry-run='true'",
      "--dry-run=",
  ):
    with pytest.raises(AssertionError, match="boolean flag"):
      _assert_flag_token_declared(
          bad_bool_flag,
          "bq-agent-sdk",
          ("views", "create-all"),
          views_specs,
          context="test",
      )

  seed_specs = _declared_option_specs("bqaa", ("seed-events",))
  with pytest.raises(AssertionError, match="not declared"):
    _assert_flag_token_declared(
        "--dry-run.",
        "bqaa",
        ("seed-events",),
        seed_specs,
        context="test",
    )

  bad_inline = tmp_path / "bad_inline.md"
  bad_inline.write_text(
      "Use `--dry-run.`, `--dry-run=\"true\"`, `--dry-run='true'`,"
      " `--dry-run=`, or pass --dry-run=true. Plain prose --dry-run.\n",
      encoding="utf-8",
  )
  scanned = _scan_all_doc_flags([bad_inline])
  assert "--dry-run." in scanned
  assert '--dry-run="true"' in scanned
  assert "--dry-run='true'" in scanned
  assert "--dry-run=" in scanned
  assert "--dry-run=true" in scanned
  assert "--dry-run" in scanned

  # Regression: single-span inline code (`bq-agent-sdk --version.` and
  # `views create-all --dry-run.`) has only a closing backtick in group 4 and
  # must still preserve trailing dots verbatim; quoted/empty `=` tails must not
  # backtrack to bare `--dry-run`.
  inline_cmd_doc = tmp_path / "inline_cmd.md"
  inline_cmd_doc.write_text(
      "Run `bq-agent-sdk --version.` and `views create-all --dry-run.`.\n"
      'Also avoid `seed-events --dry-run="true"` and `views create-all'
      " --dry-run='true'` and `seed-events --dry-run=`.\n",
      encoding="utf-8",
  )
  prose_flags = _extract_prose_subcommand_flags([inline_cmd_doc])
  assert "--version." in prose_flags[("bq-agent-sdk", ())]
  assert "--version" not in prose_flags[("bq-agent-sdk", ())]
  assert "--dry-run." in prose_flags[("bq-agent-sdk", ("views", "create-all"))]
  assert (
      "--dry-run" not in prose_flags[("bq-agent-sdk", ("views", "create-all"))]
  )
  assert "--dry-run" not in prose_flags[("bqaa", ("seed-events",))]
  assert any(
      tok.startswith("--dry-run=")
      for tok in prose_flags[("bqaa", ("seed-events",))]
  )


def test_prose_flag_attribution_handles_soft_wrapped_lines(tmp_path):
  doc = tmp_path / "wrapped.md"
  doc.write_text(
      "Pass `--events-table` to\n"
      "`doctor`.\n\n"
      "Pass `--location` to\n"
      "`views create-all`.\n\n"
      "Run `doctor`\n"
      "with `--prefix`.\n\n"
      "Pass `--server.port` to\n"
      "`get-trace`.\n\n"
      "- Pass `--events-table` for custom tables\n"
      "- Run `list-traces` to verify\n",
      encoding="utf-8",
  )
  attributed = _extract_prose_subcommand_flags([doc])
  assert "--events-table" in attributed[("bq-agent-sdk", ("doctor",))]
  assert "--prefix" in attributed[("bq-agent-sdk", ("doctor",))]
  assert "--location" in attributed[("bq-agent-sdk", ("views", "create-all"))]
  assert "--server.port" in attributed[("bq-agent-sdk", ("get-trace",))]
  assert "--events-table" not in attributed.get(
      ("bq-agent-sdk", ("list-traces",)), set()
  )


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        (
            '```bash\ntest -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md"'
            " && mkdir -p ~/.claude/skills && ln -sfn"
            ' "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            True,
        ),
        (
            "```bash\nmkdir -p ~/.claude/skills && ln -sfn"
            ' "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\ntest -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md";'
            ' ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\ntest -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md" ||'
            ' ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\nln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup && test -f"
            ' "$PWD/skills/bqaa-dashboard-setup/SKILL.md"\n```\n',
            False,
        ),
        (
            '```bash\n! test -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md"'
            ' && ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\ntrue & ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\ntrue |& ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\ntest -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md"'
            ' && ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup & echo bg\n```\n",
            False,
        ),
        (
            '```bash\ntest -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md"'
            ' && ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n"
            'true & ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
        (
            '```bash\n# test -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md"'
            ' && ln -sfn "$PWD/skills/bqaa-dashboard-setup"'
            " ~/.claude/skills/bqaa-dashboard-setup\n```\n",
            False,
        ),
    ],
    ids=[
        "guarded-and",
        "unguarded",
        "semicolon",
        "or-chain",
        "guard-after-ln",
        "negated-test",
        "background-amp",
        "pipe-amp",
        "trailing-background-amp",
        "mixed-guarded-and-amp",
        "commented-out",
    ],
)
def test_skill_install_guard_helper_discriminates(snippet, expected):
  assert _has_guarded_skill_symlink_install(snippet) is expected


def test_doc_accuracy_claims_match_source_contracts():
  from bigquery_agent_analytics.views import ViewManager

  adk_event_types = set(_LINEAGE_EVENT_TYPES.values())

  # 1. Default ADK views all reference `attributes` (via OTel columns); denying
  #    payload columns skips the exact view counts documented in the skill.
  default_vm = ViewManager(
      project_id="p", dataset_id="d", table_id="agent_events"
  )
  for et in adk_event_types:
    assert re.search(
        r"\battributes\b", default_vm.get_view_sql(et)
    ), f"Expected default view {et} to read `attributes`"

  expected_skipped = {
      "content": adk_event_types,
      "latency_ms": {"LLM_RESPONSE", "TOOL_COMPLETED", "TOOL_ERROR"},
      "attributes": {"LLM_RESPONSE", "TOOL_COMPLETED"},
      "content_parts": set(),
  }
  skipped_by_col: dict[str, set[str]] = {}
  for col, want_skipped in expected_skipped.items():
    vm = ViewManager(
        project_id="p",
        dataset_id="d",
        table_id="agent_events",
        denied_columns=(col,),
    )
    skipped = {
        entry["key"]
        for entry in vm.plan_all_views()
        if entry["key"] in adk_event_types and entry["denied_columns"]
    }
    assert (
        skipped == want_skipped
    ), f"Unexpected skipped ADK views for denied_columns=({col!r},): {skipped}"
    skipped_by_col[col] = skipped
    if col == "attributes":
      for et in adk_event_types - skipped:
        sql = vm.get_view_sql(et)
        assert not re.search(
            r"\battributes\b", sql
        ), f"Expected {et} SQL to omit `attributes` when denied"

  total_adk = len(adk_event_types)
  content_n = len(skipped_by_col["content"])
  latency_n = len(skipped_by_col["latency_ms"])
  attr_n = len(skipped_by_col["attributes"])
  assert len(skipped_by_col["content_parts"]) == 0

  skill_text = SKILL_MD.read_text(encoding="utf-8")
  ref_text = STREAMLIT_REF.read_text(encoding="utf-8")
  for name, doc_text, expected_select_star_count in (
      ("SKILL.md", skill_text, 1),
      ("references/streamlit.md", ref_text, 2),
  ):
    collapsed = re.sub(r"\s+", " ", doc_text)
    assert (
        f"all {content_n} default views read `content` and `attributes`"
        in collapsed
    ), f"{name} must state all {content_n} default ADK views read content & attributes"
    assert (
        f"{attr_n}/{total_adk} — `llm_responses` and `tool_completions`"
        in collapsed
    ), f"{name} must state {attr_n}/{total_adk} views read event-specific attributes"
    assert (
        f"{latency_n}/{total_adk} read `latency_ms`" in collapsed
    ), f"{name} must state {latency_n}/{total_adk} views read latency_ms"
    assert "`--denied-column attributes`" in collapsed
    prose_only = re.sub(r"\s+", " ", _FENCED_BLOCK_RE.sub(" ", doc_text))
    select_stars = list(
        re.finditer(r"Web dashboard uses `SELECT \*`", prose_only)
    )
    assert len(select_stars) == expected_select_star_count, (
        f"Expected {expected_select_star_count} Web `SELECT *` prose"
        f" discussions in {name}, found {len(select_stars)}"
    )
    for m in select_stars:
      window = prose_only[m.start() : m.start() + 360]
      assert (
          "physically absent from the table schema" in window
      ), f"{name} `SELECT *` note must qualify fallback to physically absent columns"
      assert (
          "policy tags" in window.lower()
          and "`SELECT *` fails with `Access Denied`" in window
      ), f"{name} `SELECT *` note must warn policy tags fail with Access Denied"
    assert "timestamp`-partitioned" in doc_text
    assert "_PARTITIONTIME" in doc_text
    assert (
        "defaulting `<LOCATION>` to `US`" not in doc_text
    ), f"{name} must not blindly default bq mk --dataset location to US"

  # 2. MCP App mock fallback triggers on any non-production NODE_ENV and fails
  #    fast in production when BQAA_PROJECT is unset and BQAA_MOCK is not
  #    explicitly enabled ("1" or "true" via boolEnv).
  mcp_server = (ROOT / "dashboards" / "mcp_app" / "server.ts").read_text(
      encoding="utf-8"
  )
  assert re.search(
      r"function boolEnv\(name: string\): boolean\s*\{[^}]*"
      r'raw === "1" \|\| raw === "true"',
      mcp_server,
  ), "Missing boolEnv('1'|'true') helper in dashboards/mcp_app/server.ts"
  assert re.search(
      r'^\s*const MOCK_EXPLICIT = boolEnv\("BQAA_MOCK"\);$',
      mcp_server,
      re.M,
  ), "Missing MOCK_EXPLICIT = boolEnv('BQAA_MOCK') in dashboards/mcp_app/server.ts"
  mock_line = re.search(r"^\s*mock:\s*(.+?),\s*$", mcp_server, re.M)
  assert mock_line and re.fullmatch(
      r"MOCK_EXPLICIT \|\| \(!process\.env\.BQAA_PROJECT"
      r' && process\.env\.NODE_ENV !== "production"\)',
      mock_line.group(1),
  ), f"Unexpected CONFIG.mock rule in dashboards/mcp_app/server.ts: {mock_line}"
  assert re.search(
      r'if\s*\(\s*process\.env\.NODE_ENV === "production"'
      r" && !process\.env\.BQAA_PROJECT"
      r" && !MOCK_EXPLICIT\s*\)\s*\{[^}]*process\.exit\(1\)",
      mcp_server,
  ), "Missing production fail-fast process.exit(1) guard in server.ts"
  assert "development mode only" not in skill_text
  assert "non-`production`" in skill_text


@pytest.mark.parametrize(
    "broken_md",
    [
        (
            "```bash\n"
            ".venv/bin/python -c '\n"
            "adk_views = ['llm_responses', 'tool_starts']\n"
            "'\n"
            "```\n"
        ),
        (
            "```bash\n"
            ".venv/bin/python -c '\n"
            "adk_views = ['llm_responses','tool_starts']\n"
            "'\n"
            "```\n"
        ),
        (
            "```bash\n"
            ".venv/bin/python -c '\n"
            'adk_views = ["llm_responses", "tool_starts"]\n'
            "print('hello')\n"
            "'\n"
            "```\n"
        ),
    ],
    ids=[
        "single-quoted-with-spaces",
        "single-quoted-no-spaces",
        "stray-single-quote-elsewhere",
    ],
)
def test_python_fence_view_extractor_rejects_broken_shell_quoting(broken_md):
  with pytest.raises((AssertionError, SyntaxError, ValueError)):
    _extract_adk_views_from_python_fences(broken_md)
