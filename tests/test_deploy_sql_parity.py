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

"""Parity tests for shipped deployment SQL."""

from collections import Counter
import json
from pathlib import Path
import re
import sqlite3
import textwrap

import pytest

from bigquery_agent_analytics import udf_kernels
from bigquery_agent_analytics.udf_sql_templates import generate_udf
from bigquery_agent_analytics.udf_sql_templates import UDF_NAMES

_ROOT = Path(__file__).parents[1]
_REGISTER_SQL = _ROOT / "deploy" / "python_udf" / "register.sql"
_CONTINUOUS_QUERY_FILES = (
    Path("deploy/continuous_queries/bigtable_dashboard.sql"),
    Path("deploy/continuous_queries/pubsub_alerting.sql"),
    Path("deploy/continuous_queries/realtime_error_analysis.sql"),
    Path("deploy/continuous_queries/session_scoring.sql"),
    Path("examples/continuous_query_alerting.sql"),
)
_COLUMN_STYLE_FILES = (
    "bigtable_dashboard.sql",
    "session_scoring.sql",
)
_WHERE_CLAUSE_FILES = (
    Path("deploy/continuous_queries/pubsub_alerting.sql"),
    Path("deploy/continuous_queries/realtime_error_analysis.sql"),
    Path("examples/continuous_query_alerting.sql"),
)
_UDF_BLOCK_RE = re.compile(
    r"(?ms)^(?P<block>-- [^\n]+\n"
    r"CREATE OR REPLACE FUNCTION "
    r"`PROJECT\.UDF_DATASET\.(?P<name>bqaa_[a-z0-9_]+)`\(.*?^\"\"\";)$"
)
# Comments, string literals and backticked names, read in one pass so that a
# marker inside one of them does not start another.
_SQL_OPAQUE_RE = re.compile(
    r"(?:--|#)[^\r\n]*|/\*.*?\*/"
    r"""|(?:rb|br|r|b)?(?P<quote>'{3}|"{3}|'|")"""
    r"(?:\\.|(?!\\|(?P=quote)).)*(?P=quote)"
    r"|(?P<identifier>`(?:\\.|[^`\\])*`)",
    re.IGNORECASE | re.DOTALL,
)
_UDF_NAME_PART = r"(?:`(?:\\.|[^`\\])*`|[A-Za-z_][A-Za-z0-9_-]*)"
# The first alternative skips backticked names that are not being declared.
_UDF_DECLARATION_RE = re.compile(
    r"`(?:\\.|[^`\\])*`"
    r"|\bCREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:TEMP|TEMPORARY)\s+)?(?:(?:TABLE|AGGREGATE)\s+)?FUNCTION\b\s*"
    r"(?:\bIF\s+NOT\s+EXISTS\s*)?"
    rf"(?P<name>{_UDF_NAME_PART}(?:\s*\.\s*{_UDF_NAME_PART})*)\s*\(",
    re.IGNORECASE | re.DOTALL,
)
_OLD_ERROR_PREDICATE_RE = re.compile(
    r"error_message\s+IS\s+NOT\s+NULL", re.IGNORECASE
)
_NORMALIZED_ERROR_PREDICATE_RE = re.compile(
    r"LOWER\s*\(\s*TRIM\s*\(\s*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?error_message\s*\)\s*\)"
    r"\s+NOT\s+IN\s*\((?P<values>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_IS_ERROR_RE = re.compile(
    r"(?ms)^\s*(?P<expression>\(COALESCE\(ENDS_WITH\(event_type, "
    r"'_ERROR'\), FALSE\).*?\)) AS is_error,"
)
_SEVERITY_CASE_RE = re.compile(
    r"(?ms)^\s*(?P<expression>CASE\b.*?^\s*END)\s+AS\s+severity\b"
)
_EXPORT_OPTIONS_RE = re.compile(
    r"\bEXPORT\s+DATA\s+OPTIONS\s*\((?P<options>.*?)\)\s+AS\b",
    re.IGNORECASE | re.DOTALL,
)
_CLOUD_PUBSUB_FORMAT_RE = re.compile(
    r"\bformat\s*=\s*(['\"])CLOUD_PUBSUB\1", re.IGNORECASE
)
_URI_OPTION_RE = re.compile(
    r"\buri\s*=\s*(['\"])(?P<uri>[^'\"]+)\1", re.IGNORECASE
)
_TOPIC_URI_RE = re.compile(
    r"https://pubsub\.googleapis\.com/projects/"
    r"(?:[^/?#\s<>]+|<[\w-]+>)/topics/"
    r"(?:[^/?#\s<>]+|<[\w-]+>)"
)
_TOPIC_PLACEHOLDER_BLOCK_RE = re.compile(r"(?ms)\bTOPIC\b(?:(?!\n\n).)*")
_DOCUMENTED_URL_RE = re.compile(
    r"(?<!<)<(?P<autolink>https?://(?:[^\s'\"`()<>]|(?<=/)<[\w-]+>)+)>"
    r"(?=['\"`),.;:*!_~\]?]*(?:$|[\s\u2013\u2014\u2026]))"
    r"|(?<!<)(?P<raw><*https?://[^\s'\"`()]+)",
    re.IGNORECASE,
)
_BARE_TOPIC_PATH_DOCUMENTATION_RE = re.compile(
    r"(?ms)\bTOPIC\b(?:(?!\n\n).)*?(?<![/\w])projects/"
)

_PLAIN_ROWS = (
    ("LLM_REQUEST", "", "OK"),
    ("LLM_REQUEST", "  ", "OK"),
    ("LLM_REQUEST", "null", "OK"),
    ("LLM_REQUEST", "NaN", "OK"),
    ("LLM_REQUEST", "<NA>", "OK"),
    ("LLM_REQUEST", "boom", "OK"),
    ("LLM_REQUEST", None, "ERROR"),
    ("LLM_ERROR", "", "OK"),
    ("LLM_ERROR", None, "OK"),
    ("TOOL_ERROR", None, "OK"),
    ("AGENT_ERROR", None, "OK"),
    ("INVOCATION_ERROR", "", "OK"),
    ("LLM_REQUEST", None, None),
)


def _sqlite_connection():
  connection = sqlite3.connect(":memory:")
  connection.create_function(
      "ENDS_WITH",
      2,
      lambda value, suffix: (
          None if value is None or suffix is None else value.endswith(suffix)
      ),
  )
  return connection


def _read_required(path):
  assert path.is_file(), f"Required deployment SQL is missing: {path}"
  return path.read_text()


def _is_full_topic_uri(uri):
  return _TOPIC_URI_RE.fullmatch(uri) is not None


def _without_full_line_comments(sql):
  return "\n".join(
      line for line in sql.splitlines() if not line.lstrip().startswith("--")
  )


def _sql_comment_text(sql):
  """Returns full-line comment text; other lines become paragraph breaks."""
  return "\n".join(
      line.lstrip()[2:].strip() if line.lstrip().startswith("--") else ""
      for line in sql.splitlines()
  )


def _documented_topic_uris(comments):
  return [
      (url_match.group("autolink") or url_match.group("raw")).rstrip(".,;:")
      for block_match in _TOPIC_PLACEHOLDER_BLOCK_RE.finditer(comments)
      for url_match in _DOCUMENTED_URL_RE.finditer(block_match.group())
  ]


def _assert_topic_placeholder_documented(sql, relative_path):
  comments = _sql_comment_text(sql)
  documented_uris = _documented_topic_uris(comments)
  assert (
      documented_uris
  ), f"TOPIC must be documented as a full Pub/Sub URI in {relative_path}"
  invalid_uris = [uri for uri in documented_uris if not _is_full_topic_uri(uri)]
  assert not invalid_uris, (
      "TOPIC documentation contains an invalid Pub/Sub URI in "
      f"{relative_path}: {invalid_uris}"
  )
  assert not _BARE_TOPIC_PATH_DOCUMENTATION_RE.search(comments), (
      "TOPIC must not be documented as a bare projects/ path in "
      f"{relative_path}"
  )


def _cloud_pubsub_export_uris(sql):
  code = _without_full_line_comments(sql)
  uris = []
  for export_match in _EXPORT_OPTIONS_RE.finditer(code):
    options = export_match.group("options")
    if not _CLOUD_PUBSUB_FORMAT_RE.search(options):
      continue
    uri_match = _URI_OPTION_RE.search(options)
    uris.append(uri_match.group("uri") if uri_match else None)
  return uris


def test_cloud_bigtable_export_is_well_formed():
  sql = _read_required(
      _ROOT / "deploy" / "continuous_queries" / "bigtable_dashboard.sql"
  )
  code = _without_full_line_comments(sql)
  options = _EXPORT_OPTIONS_RE.search(code).group("options")

  assert re.search(r"\bformat\s*=\s*'CLOUD_BIGTABLE'", options)
  assert re.search(r"(?m)^  \S.* AS rowkey,$", code), "No rowkey column"

  uri = _URI_OPTION_RE.search(options)
  assert uri, "CLOUD_BIGTABLE export has no uri"
  assert re.fullmatch(
      r"https://bigtable\.googleapis\.com/projects/[\w-]+/instances/[\w-]+/"
      r"appProfiles/[\w-]+/tables/[\w-]+",
      uri.group("uri"),
  )

  config = json.loads(
      re.search(r'bigtable_options\s*=\s*"""(.*?)"""', options, re.DOTALL)[1]
  )
  assert set(config) == {"columnFamilies"}
  families = config["columnFamilies"]
  assert [family.get("familyId") for family in families] == ["metrics"]
  for family in families:
    assert set(family) <= {"familyId", "encoding", "columns"}

  # Every other top-level column is read as a column family, so the outer
  # projection is exactly the rowkey and the mapped STRUCT.
  projection = re.search(r"(?ms)^SELECT$(.*?)^FROM$", code)[1]
  assert re.fullmatch(
      r"(?s)\s*CONCAT\([^\n]*\) AS rowkey,\n"
      r"  STRUCT\(\n.*?\n  \) AS metrics\s*",
      projection,
  ), "Outer SELECT must project only rowkey and the metrics STRUCT"

  # Each column family is a STRUCT column; raw TIMESTAMP cells are rejected.
  for family in families:
    struct = re.search(
        rf"(?ms)^  STRUCT\($(.*?)^  \) AS {family['familyId']}$", code
    )
    assert struct, f"No STRUCT column for family {family['familyId']}"
    # Drop string literals (e.g. '$.timestamp') and the allowed casts; any
    # remaining reference to timestamp, aliased or not, is a raw TIMESTAMP.
    uncast = re.sub(r"'[^'\n]*'", "''", struct[1])
    uncast = re.sub(
        r"(?i)\bCAST\(\s*timestamp\s+AS\s+STRING\s*\)(\s+AS\s+\w+)?",
        "",
        uncast,
    )
    # A field may be named timestamp; CAST(x AS TIMESTAMP) is still caught.
    uncast = re.sub(r"(?i)\bAS\s+timestamp\b(?!\s*\))", "", uncast)
    assert not re.search(r"(?i)\btimestamp\b", uncast), "Uncast timestamp"
    assert re.search(
        r"(?i)\bCAST\(\s*timestamp\s+AS\s+STRING\s*\)\s+AS\s+event_timestamp\b",
        struct[1],
    ), "event_timestamp must be the event time cast to STRING"


@pytest.mark.parametrize(
    "path",
    _CONTINUOUS_QUERY_FILES,
)
def test_continuous_query_appends_starts_one_second_before_current_timestamp(
    path,
):
  # Keep every shipped query aligned with the README's first-run behavior.
  sql = _read_required(_ROOT / path)
  code = _without_full_line_comments(sql)
  assert re.search(
      r"\bAPPENDS\(\s*TABLE\s+`[^`]+`\s*,\s*CURRENT_TIMESTAMP\(\)\s*"
      r"-\s*INTERVAL\s+1\s+SECOND\s*\)",
      code,
      re.IGNORECASE,
  )


def _extract_where_clause(sql):
  """Returns the condition of the WHERE clause on the APPENDS rows."""
  code = _without_full_line_comments(sql)
  appends = list(re.finditer(r"\bAPPENDS\s*\(", code, re.IGNORECASE))
  assert len(appends) == 1, "Expected exactly one APPENDS source"
  close = _matching_paren(code, appends[0].end() - 1)
  # Only an alias may sit between the source and its WHERE, so a later
  # WHERE (such as one on the generated output) is not picked up instead.
  match = re.match(
      r"\s*(?:AS\s+\w+\s*)?WHERE\b", code[close + 1 :], re.IGNORECASE
  )
  assert match, "Expected a WHERE clause right after the APPENDS source"
  rest = code[close + 1 + match.end() :]
  assert ";" in rest, "Could not find the semicolon ending the WHERE clause"
  # A WHERE inside the GENERATE_TEXT input ends at the subquery's ")",
  # not at the statement semicolon.
  return _where_condition(rest).strip()


def _where_condition(rest):
  depth = 0
  in_quote = False
  out = []
  for ch in rest:
    if ch == "'":
      in_quote = not in_quote
      out.append(ch)
      continue
    if in_quote:
      out.append(ch)
      continue
    if ch == "(":
      depth += 1
    elif ch == ")":
      if depth == 0:
        break
      depth -= 1
    elif ch == ";" and depth == 0:
      break
    out.append(ch)
  return "".join(out)


def _matching_paren(text, open_index):
  depth = 0
  in_quote = False
  for index in range(open_index, len(text)):
    ch = text[index]
    if ch == "'":
      in_quote = not in_quote
      continue
    if in_quote:
      continue
    if ch == "(":
      depth += 1
    elif ch == ")":
      depth -= 1
      if depth == 0:
        return index
  raise AssertionError("unbalanced '('")


def _matching_open(text, close_index):
  depth = 0
  in_quote = False
  for index in range(close_index, -1, -1):
    ch = text[index]
    if ch == "'":
      in_quote = not in_quote
      continue
    if in_quote:
      continue
    if ch == ")":
      depth += 1
    elif ch == "(":
      depth -= 1
      if depth == 0:
        return index
  raise AssertionError("unbalanced ')'")


def _split_top_level_args(body):
  args = []
  depth = 0
  in_quote = False
  start = 0
  for index, ch in enumerate(body):
    if ch == "'":
      in_quote = not in_quote
      continue
    if in_quote:
      continue
    if ch == "(":
      depth += 1
    elif ch == ")":
      depth -= 1
    elif ch == "," and depth == 0:
      args.append(body[start:index])
      start = index + 1
  args.append(body[start:])
  return args


def _bq_concat(*parts):
  # BigQuery CONCAT returns NULL when any argument is NULL.
  if any(part is None for part in parts):
    return None
  return "".join(parts)


def _prompt_expression(query):
  matches = list(re.finditer(r"\bAS\s+prompt\b", query, re.IGNORECASE))
  assert len(matches) == 1, "the input query must project one prompt column"
  end = matches[0].start()
  index = end
  while index > 0 and query[index - 1].isspace():
    index -= 1
  assert query[index - 1] == ")", "prompt must be built by a function call"
  open_index = _matching_open(query, index - 1)
  name = open_index
  while name > 0 and (query[name - 1].isalnum() or query[name - 1] == "_"):
    name -= 1
  return query[name:index].strip()


def _output_columns(query):
  """Returns the column names the input query's SELECT list produces."""
  body = query.strip()[1:-1].strip()
  assert body.upper().startswith("SELECT"), "expected a SELECT subquery"
  names = []
  for item in _split_top_level_args(body[len("SELECT") :]):
    # The last projected item is followed by the FROM and WHERE clauses.
    projection, *rest = re.split(r"(?m)^\s*FROM\b", item)
    names.append(re.search(r"\w+$", projection.strip()).group(0))
    if rest:
      break
  return names


def _assert_prompt_uses_event_type(expression):
  connection = _sqlite_connection()
  connection.create_function("CONCAT", -1, _bq_concat)
  statement = (
      f"SELECT {expression} FROM "
      "(SELECT ? AS event_type, ? AS error_message, ? AS status) AS e"
  )
  # A hardcoded fallback such as COALESCE(error_message, 'LLM_ERROR')
  # still fails the other type-only rows.
  cases = (
      (("LLM_ERROR", None, "OK"), "LLM_ERROR"),
      (("AGENT_ERROR", None, "OK"), "AGENT_ERROR"),
      (("INVOCATION_ERROR", None, "ERROR"), "INVOCATION_ERROR"),
      (("TOOL_ERROR", "boom", "OK"), "boom"),
      # Without a usable event_type the status still names the failure.
      ((None, None, "ERROR"), "ERROR"),
      (("  ", "null", "ERROR"), "ERROR"),
  ) + tuple(
      (("LLM_ERROR", placeholder, "OK"), "LLM_ERROR")
      for missing in sorted(udf_kernels._MISSING_ERROR_TEXT)
      for placeholder in (missing, f" {missing.upper()} ")
  )
  for row, expected in cases:
    text = connection.execute(statement, row).fetchone()[0]
    assert text is not None, f"NULL prompt for {row}"
    assert expected in text, f"{row} prompt {text!r} lacks {expected!r}"
  message = connection.execute(
      statement, ("TOOL_ERROR", "boom", "OK")
  ).fetchone()[0]
  assert (
      "TOOL_ERROR" not in message
  ), "a present error_message must win over event_type"


def _assert_realtime_error_analysis(sql):
  code = _without_full_line_comments(sql)
  calls = list(re.finditer(r"\bAI\.GENERATE_TEXT\s*\(", code))
  assert len(calls) == 1, "expected one AI.GENERATE_TEXT call"
  call = calls[0]
  assert re.search(
      r"\bFROM\s*$", code[: call.start()]
  ), "AI.GENERATE_TEXT must be called in FROM, not as a scalar"
  close = _matching_paren(code, call.end() - 1)
  assert (
      not code[close + 1 :].lstrip().startswith(".")
  ), "do not read AI.GENERATE_TEXT(...).field; it is a table function"
  args = _split_top_level_args(code[call.end() : close])
  assert len(args) >= 2, "AI.GENERATE_TEXT needs a model and a prompt query"
  _assert_generate_text_options(args[2:])
  # A failed call leaves result empty and the error in status; a truncated
  # response can be non-empty, invalid JSON, or omit required fields.
  assert re.match(
      r"\s*AS\s+classified\s+WHERE\s+classified\.status\s*=\s*''"
      r"\s+AND\s+TRIM\s*\(\s*classified\.result\s*\)\s*(<>|!=)\s*''"
      r"\s+AND\s+JSON_TYPE\s*\(\s*SAFE\.PARSE_JSON\s*\(\s*"
      r"classified\.result\s*\)\s*\)\s*=\s*'object'"
      r"\s+AND\s+JSON_VALUE\s*\(\s*classified\.result\s*,\s*"
      r"'\$\.category'\s*\)\s+IS\s+NOT\s+NULL"
      r"\s+AND\s+JSON_VALUE\s*\(\s*classified\.result\s*,\s*"
      r"'\$\.severity'\s*\)\s+IS\s+NOT\s+NULL"
      r"\s+AND\s+JSON_VALUE\s*\(\s*classified\.result\s*,\s*"
      r"'\$\.action'\s*\)\s+IS\s+NOT\s+NULL\s*;",
      code[close + 1 :],
      re.IGNORECASE,
  ), "skip failed, malformed, non-object, or incomplete generated results"
  model = re.search(r"\bMODEL\s+`([^`]+)`", args[0])
  assert model, "pass a remote model, not a connection id"
  parts = model.group(1).split(".")
  assert (
      len(parts) == 3 and parts[1].upper() == "DATASET"
  ), f"MODEL must be project.dataset.model, got {model.group(1)}"
  assert parts[2].upper() not in {
      "CONNECTION",
      "CONN",
  }, "MODEL must be a remote model, not a connection id"
  query = args[1]
  assert re.search(
      r"\(\s*SELECT\b", query, re.IGNORECASE
  ), "the second argument must be a query with a prompt column"
  columns = _output_columns(query)
  assert columns == ["session_id", "timestamp", "error_message", "prompt"], (
      "AI.GENERATE_TEXT input query has unexpected output columns: "
      f"{columns}"
  )
  _assert_prompt_uses_event_type(_prompt_expression(query))
  assert re.search(
      r"JSON_VALUE\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\.result\s*,",
      code,
      re.IGNORECASE,
  ), "read the generated text from the result column"
  assert "ml_generate_text_llm_result" not in code.lower()
  for key in ("$.category", "$.severity", "$.action"):
    assert key in code


def _realtime_output_where(sql):
  code = _without_full_line_comments(sql)
  call = re.search(r"\bAI\.GENERATE_TEXT\s*\(", code)
  assert call, "expected an AI.GENERATE_TEXT call"
  close = _matching_paren(code, call.end() - 1)
  match = re.fullmatch(
      r"\s*AS\s+classified\s+WHERE\s+(?P<where>.*?)\s*;\s*",
      code[close + 1 :],
      re.IGNORECASE | re.DOTALL,
  )
  assert match, "expected an outer WHERE on the classified rows"
  return match.group("where")


def _safe_parse_json(value):
  try:
    json.loads(value)
  except (TypeError, ValueError):
    return None
  return value


def _json_type(value):
  if value is None:
    return None
  parsed = json.loads(value)
  if parsed is None:
    return "null"
  if isinstance(parsed, dict):
    return "object"
  if isinstance(parsed, list):
    return "array"
  if isinstance(parsed, bool):
    return "boolean"
  if isinstance(parsed, str):
    return "string"
  return "number"


def _json_value(value, path):
  try:
    parsed = json.loads(value)
  except (TypeError, ValueError):
    return None
  result = (
      parsed.get(path.removeprefix("$.")) if isinstance(parsed, dict) else None
  )
  if result is None or isinstance(result, (dict, list)):
    return None
  if isinstance(result, bool):
    return str(result).lower()
  return str(result)


def _assert_generate_text_options(extra_args):
  assert len(extra_args) == 1, "pass the model options as one STRUCT"
  match = re.fullmatch(
      r"STRUCT\(\s*'{3}(?P<params>.*?)'{3}\s+AS\s+model_params\s*\)",
      extra_args[0].strip(),
      re.IGNORECASE | re.DOTALL,
  )
  # model_params can't be combined with top-level fields such as
  # max_output_tokens, so it must be the only field.
  assert match, "the options STRUCT must hold only a model_params string"
  config = json.loads(match.group("params"))["generation_config"]
  assert config["response_mime_type"] == "application/json"
  schema = config["response_schema"]
  assert set(schema["required"]) == {"category", "severity", "action"}
  properties = schema["properties"]
  assert set(properties["category"]["enum"]) == {
      "configuration",
      "authentication",
      "rate_limit",
      "data_quality",
      "timeout",
      "internal",
      "unknown",
  }
  assert set(properties["severity"]["enum"]) == {
      "critical",
      "high",
      "medium",
      "low",
  }
  assert properties["action"]["type"] == "STRING"
  assert config["max_output_tokens"] == 8192
  assert config["thinking_config"] == {"thinking_level": "LOW"}


def test_realtime_error_analysis_documents_connection_placeholders():
  path = _ROOT / "deploy" / "continuous_queries" / "realtime_error_analysis.sql"
  header = _sql_comment_text(_read_required(path))
  for placeholder in ("REGION", "CONNECTION_ID"):
    assert re.search(
        rf"(?m)^{placeholder}\s+—", header
    ), f"{placeholder} is not listed with the placeholders"
  assert "CONNECTION `PROJECT.REGION.CONNECTION_ID`" in header
  readme = _read_required(path.parent / "README.md")
  assert "CONNECTION_ID" in readme
  for documentation in (header, readme):
    assert re.search(r"same\s+location", documentation, re.IGNORECASE)
    assert "asia-south1" in documentation
    assert "aiplatform.googleapis.com/v1/projects/PROJECT/locations/global" in (
        documentation
    )


def test_realtime_error_analysis_documents_start_and_resume_timestamps():
  path = _ROOT / "deploy" / "continuous_queries" / "realtime_error_analysis.sql"
  sql = _read_required(path)
  code = _without_full_line_comments(sql)
  assert re.search(
      r"APPENDS\(\s*TABLE\s+`PROJECT\.DATASET\.agent_events`\s*,\s*"
      r"CURRENT_TIMESTAMP\(\)\s*-\s*INTERVAL\s+1\s+SECOND\s*\)",
      code,
      re.IGNORECASE,
  )
  for documentation in (
      _sql_comment_text(sql),
      _read_required(path.parent / "README.md"),
  ):
    assert "resume" in documentation.lower()
    assert re.search(r"TIMESTAMP\s+'[^']+'", documentation, re.IGNORECASE)
    assert "time travel window" in documentation.lower()


def test_resume_docs_target_only_appends_start_timestamp():
  directory = _ROOT / "deploy" / "continuous_queries"
  readme = _read_required(directory / "README.md")
  realtime_header = _sql_comment_text(
      _read_required(directory / "realtime_error_analysis.sql")
  )
  session_header = _sql_comment_text(
      _read_required(directory / "session_scoring.sql")
  )
  realtime_code = _without_full_line_comments(
      _read_required(directory / "realtime_error_analysis.sql")
  )
  session_code = _without_full_line_comments(
      _read_required(directory / "session_scoring.sql")
  )

  for documentation in (readme, realtime_header, session_header):
    assert (
        "APPENDS(..., CURRENT_TIMESTAMP() - INTERVAL 1 SECOND)" in documentation
    )
    assert re.search(r"replace\s+only", documentation, re.IGNORECASE)
    assert (
        "INFORMATION_SCHEMA.JOBS.continuous_query_info.output_watermark"
        in documentation
    )
  assert re.search(
      r"Do not replace\s+output\s+timestamps", readme, re.IGNORECASE
  )
  assert "CURRENT_TIMESTAMP() AS analyzed_at" in readme
  assert "CURRENT_TIMESTAMP() AS ingested_at" in readme
  assert "CURRENT_TIMESTAMP() AS analyzed_at" in realtime_header
  assert "CURRENT_TIMESTAMP() AS ingested_at" in session_header
  assert "CURRENT_TIMESTAMP() AS analyzed_at" in realtime_code
  assert "CURRENT_TIMESTAMP() AS ingested_at" in session_code
  assert "MAX(analyzed_at)" in readme
  assert "strip SQL comments" in readme
  assert "exactly one executable occurrence" in readme
  assert "`- INTERVAL 10 MINUTE`" in readme
  assert "use `- INTERVAL 1 SECOND`" in readme


def test_retry_docs_use_watermark_for_default_or_manual_resume_start():
  path = _ROOT / "deploy" / "continuous_queries" / "README.md"
  paragraphs = _read_required(path).split("\n\n")
  retry_paragraphs = [
      paragraph
      for paragraph in paragraphs
      if "Automated retry scripts" in paragraph
  ]
  assert len(retry_paragraphs) == 1
  paragraph = " ".join(retry_paragraphs[0].split())
  assert "continuous_query_info.output_watermark" in paragraph
  assert "CURRENT_TIMESTAMP() - INTERVAL 1 SECOND" in paragraph
  assert "manual resume `TIMESTAMP '...'`" in paragraph
  assert "failed job's end time" in paragraph
  assert "skip unprocessed appends or replay rows" in paragraph


@pytest.mark.parametrize(
    "guard",
    (
        (
            r"JSON_TYPE\(SAFE\.PARSE_JSON\(classified\.result\)\)\s*"
            r"=\s*'object'"
        ),
        r"JSON_VALUE\(classified\.result,\s*'\$\.category'\)\s+"
        r"IS\s+NOT\s+NULL",
        r"JSON_VALUE\(classified\.result,\s*'\$\.severity'\)\s+"
        r"IS\s+NOT\s+NULL",
        r"JSON_VALUE\(classified\.result,\s*'\$\.action'\)\s+"
        r"IS\s+NOT\s+NULL",
    ),
    ids=("object", "category", "severity", "action"),
)
def test_realtime_error_analysis_requires_object_with_schema_fields(guard):
  path = _ROOT / "deploy" / "continuous_queries" / "realtime_error_analysis.sql"
  code = _without_full_line_comments(_read_required(path))
  assert re.search(guard, code, re.IGNORECASE)


def test_realtime_error_analysis_result_guard_executes_as_documented():
  path = _ROOT / "deploy" / "continuous_queries" / "realtime_error_analysis.sql"
  where = _realtime_output_where(_read_required(path)).replace(
      "SAFE.PARSE_JSON", "SAFE_PARSE_JSON"
  )
  connection = _sqlite_connection()
  connection.create_function("SAFE_PARSE_JSON", 1, _safe_parse_json)
  connection.create_function("JSON_TYPE", 1, _json_type)
  connection.create_function("JSON_VALUE", 2, _json_value)
  statement = (
      "WITH classified(status, result) AS (VALUES (?, ?)) "
      f"SELECT COUNT(*) FROM classified WHERE {where}"
  )
  accepted = '{"category":"timeout","severity":"high","action":"retry"}'
  rejected = (
      None,
      "",
      "not json",
      "null",
      "[]",
      '"scalar"',
      "{}",
      '{"severity":"high","action":"retry"}',
      '{"category":"timeout","action":"retry"}',
      '{"category":"timeout","severity":"high"}',
      '{"category":null,"severity":"high","action":"retry"}',
  )
  assert connection.execute(statement, ("", accepted)).fetchone()[0] == 1
  for result in rejected:
    assert connection.execute(statement, ("", result)).fetchone()[0] == 0
  assert connection.execute(statement, ("error", accepted)).fetchone()[0] == 0


def _extract_udf_blocks(sql):
  matches = list(_UDF_BLOCK_RE.finditer(sql))
  assert matches, "No UDF DDL blocks found in deploy/python_udf/register.sql"
  blocks = {}
  for match in matches:
    name = match.group("name")
    assert name not in blocks, f"Duplicate shipped UDF block: {name}"
    blocks[name] = match.group("block")
  return blocks


def _extract_udf_declarations(sql):
  code = _SQL_OPAQUE_RE.sub(lambda match: match["identifier"] or " ", sql)
  return Counter(
      match["name"].replace("`", "").split(".")[-1].strip()
      for match in _UDF_DECLARATION_RE.finditer(code)
      if match["name"]
  )


def _split_udf(ddl):
  marker = 'AS r"""'
  assert ddl.count(marker) == 1
  header, body = ddl.split(marker)
  return header, body


def _exec_udf(ddl, name):
  start_marker = 'AS r"""'
  start = ddl.index(start_marker) + len(start_marker)
  end = ddl.index('""";', start)
  namespace = {}
  exec(textwrap.dedent(ddl[start:end]), namespace)  # noqa: S102
  return namespace[name]


def _udf_sources(name):
  shipped = _extract_udf_blocks(_read_required(_REGISTER_SQL))[name]
  generated = generate_udf(name, "PROJECT", "UDF_DATASET")
  return shipped, generated


def test_shipped_udfs_match_generated_spec():
  blocks = _extract_udf_blocks(_read_required(_REGISTER_SQL))
  assert set(blocks) == set(UDF_NAMES), (
      "Shipped UDF names differ from UDF_NAMES: "
      f"shipped={sorted(blocks)}, expected={sorted(UDF_NAMES)}"
  )
  assert len(blocks) == len(UDF_NAMES)

  for name in UDF_NAMES:
    shipped_header, shipped_body = _split_udf(blocks[name])
    generated_header, generated_body = _split_udf(
        generate_udf(name, "PROJECT", "UDF_DATASET")
    )
    # The shipped file wraps long parameter lists over several lines, so
    # the DDL header is compared modulo whitespace; the Python body must
    # match exactly.
    assert shipped_header.split() == generated_header.split(), name
    assert shipped_body == generated_body, name


def test_register_sql_declares_each_udf_once():
  declarations = _extract_udf_declarations(_read_required(_REGISTER_SQL))
  assert declarations == Counter({name: 1 for name in UDF_NAMES})


_ERROR_UDF_DDL = "CREATE FUNCTION bqaa_is_error_event() AS (TRUE);"


@pytest.mark.parametrize(
    ("sql", "expected"),
    (
        pytest.param(
            "SELECT '; CREATE FUNCTION bqaa_is_error_event(...)';",
            {},
            id="declaration-in-string",
        ),
        pytest.param(
            _ERROR_UDF_DDL + "SELECT '--'; " + _ERROR_UDF_DDL,
            {"bqaa_is_error_event": 2},
            id="dash-marker-in-string",
        ),
        pytest.param(
            _ERROR_UDF_DDL + "SELECT '/*'; " + _ERROR_UDF_DDL + "/* tail */",
            {"bqaa_is_error_event": 2},
            id="block-marker-in-string",
        ),
        pytest.param(
            _ERROR_UDF_DDL + "SELECT '#'; " + _ERROR_UDF_DDL,
            {"bqaa_is_error_event": 2},
            id="control-hash-marker-in-string",
        ),
        pytest.param(
            "-- comment with a quote '\r" + _ERROR_UDF_DDL,
            {"bqaa_is_error_event": 1},
            id="dash-comment-with-quote-ends-at-cr",
        ),
        pytest.param(
            "# comment with a quote '; CREATE FUNCTION decoy()\r"
            + _ERROR_UDF_DDL,
            {"bqaa_is_error_event": 1},
            id="hash-comment-with-quote-ends-at-cr",
        ),
        pytest.param(
            'CREATE FUNCTION body() AS Br"""'
            'print("x"); CREATE FUNCTION bqaa_is_error_event()'
            "\nprint('y')"
            '""";' + _ERROR_UDF_DDL,
            {"body": 1, "bqaa_is_error_event": 1},
            id="triple-quoted-body",
        ),
        pytest.param(
            _ERROR_UDF_DDL
            + r"""SELECT r"escaped \"; CREATE FUNCTION fake()";""",
            {"bqaa_is_error_event": 1},
            id="raw-string-escaped-quote",
        ),
        pytest.param(
            _ERROR_UDF_DDL + r"SELECT b'it\'; CREATE FUNCTION fake()';",
            {"bqaa_is_error_event": 1},
            id="bytes-literal-escaped-quote",
        ),
        pytest.param(
            _ERROR_UDF_DDL + "SELECT `x; CREATE FUNCTION fake()`;",
            {"bqaa_is_error_event": 1},
            id="semicolon-in-backticks",
        ),
        pytest.param(
            r"CREATE FUNCTION `P\`Q` . `D` . `Name`() AS (1);",
            {"Name": 1},
            id="escaped-backtick",
        ),
        pytest.param(
            "CREATE FUNCTION `P.D.Name`() AS (1);"
            "CREATE FUNCTION `P` . `D` . `Name`() AS (2);"
            "CREATE FUNCTION P . D . name() AS (3);",
            {"Name": 2, "name": 1},
            id="mixed-case-and-spaced-dots",
        ),
        pytest.param(
            _ERROR_UDF_DDL + "BEGIN " + _ERROR_UDF_DDL + " END;",
            {"bqaa_is_error_event": 2},
            id="declaration-in-begin-block",
        ),
        pytest.param(
            "CREATE FUNCTION/* note */`Name`() AS (1);"
            "CREATE FUNCTION my-project.d.other() AS (2);",
            {"Name": 1, "other": 1},
            id="comment-before-name-and-dashed-project",
        ),
        pytest.param(
            "/* outer /* ' */" + _ERROR_UDF_DDL,
            {"bqaa_is_error_event": 1},
            id="control-block-comments-do-not-nest",
        ),
    ),
)
def test_extract_udf_declarations(sql, expected):
  assert _extract_udf_declarations(sql) == Counter(expected)


@pytest.mark.parametrize("source_index", (0, 1), ids=("shipped", "generated"))
def test_error_udf_plain_behaviour_matches_kernels(source_index):
  is_error_ddl = _udf_sources("bqaa_is_error_event")[source_index]
  outcome_ddl = _udf_sources("bqaa_tool_outcome")[source_index]
  is_error = _exec_udf(is_error_ddl, "bqaa_is_error_event")
  outcome = _exec_udf(outcome_ddl, "bqaa_tool_outcome")

  for event_type, error_message, status in _PLAIN_ROWS:
    assert is_error(event_type, error_message, status) == (
        udf_kernels.is_error_event(event_type, error_message, status)
    )
    assert outcome(event_type, status) == udf_kernels.tool_outcome(
        event_type, status
    )


@pytest.mark.parametrize("source_index", (0, 1), ids=("shipped", "generated"))
def test_error_udf_pd_na_status_matches_kernels(source_index):
  pd = pytest.importorskip("pandas")
  is_error_ddl = _udf_sources("bqaa_is_error_event")[source_index]
  outcome_ddl = _udf_sources("bqaa_tool_outcome")[source_index]
  is_error = _exec_udf(is_error_ddl, "bqaa_is_error_event")
  outcome = _exec_udf(outcome_ddl, "bqaa_tool_outcome")

  assert is_error("LLM_REQUEST", None, pd.NA) == (
      udf_kernels.is_error_event("LLM_REQUEST", None, pd.NA)
  )
  assert outcome("TOOL_COMPLETED", pd.NA) == udf_kernels.tool_outcome(
      "TOOL_COMPLETED", pd.NA
  )


@pytest.mark.parametrize("relative_path", _CONTINUOUS_QUERY_FILES, ids=str)
def test_continuous_query_error_message_normalization(relative_path):
  path = _ROOT / relative_path
  sql = _read_required(path)
  assert not _OLD_ERROR_PREDICATE_RE.search(sql)

  literal_lists = [
      frozenset(re.findall(r"'([^']*)'", match.group("values")))
      for match in _NORMALIZED_ERROR_PREDICATE_RE.finditer(sql)
  ]
  assert (
      udf_kernels._MISSING_ERROR_TEXT in literal_lists
  ), f"{relative_path} does not contain the normalized error-message predicate"


# realtime_error_analysis.sql adds one outer WHERE on the classified rows;
# every other template filters the APPENDS rows with a single WHERE, so an
# extra wrapper filter can't slip past the kernel-parity check below.
_EXPECTED_WHERE_COUNTS = {
    Path("deploy/continuous_queries/pubsub_alerting.sql"): 1,
    Path("deploy/continuous_queries/realtime_error_analysis.sql"): 2,
    Path("examples/continuous_query_alerting.sql"): 1,
}


@pytest.mark.parametrize("relative_path", _WHERE_CLAUSE_FILES, ids=str)
def test_where_clause_count(relative_path):
  code = _without_full_line_comments(_read_required(_ROOT / relative_path))
  count = len(re.findall(r"\bWHERE\b", code, re.IGNORECASE))
  assert (
      count == _EXPECTED_WHERE_COUNTS[relative_path]
  ), f"{relative_path} has {count} WHERE clauses outside comments"


@pytest.mark.parametrize("relative_path", _WHERE_CLAUSE_FILES, ids=str)
def test_where_clause_error_semantics_match_kernel(relative_path):
  sql = _read_required(_ROOT / relative_path)
  where_clause = _extract_where_clause(sql)
  assert where_clause, f"Extracted an empty WHERE clause from {relative_path}"

  connection = _sqlite_connection()
  query = (
      f"SELECT CASE WHEN ({where_clause}) THEN 1 ELSE 0 END FROM "
      "(SELECT ? AS event_type, ? AS error_message, ? AS status) AS e"
  )
  for row in _PLAIN_ROWS:
    result = connection.execute(query, row).fetchone()[0]
    assert bool(result) == udf_kernels.is_error_event(*row)

  # SQL-only rows: the Python kernel and UDF need an event type, so these
  # pin the WHERE clause's own NULL handling.
  for row, expected in (
      ((None, "boom", "OK"), True),
      ((None, None, None), False),
  ):
    result = connection.execute(query, row).fetchone()[0]
    assert bool(result) is expected


def test_realtime_error_analysis_uses_generate_text_table_function():
  path = _ROOT / "deploy" / "continuous_queries" / "realtime_error_analysis.sql"
  _assert_realtime_error_analysis(_read_required(path))


def test_continuous_query_alerting_severity_case():
  path = _ROOT / "examples" / "continuous_query_alerting.sql"
  sql = _read_required(path)
  match = _SEVERITY_CASE_RE.search(sql)
  assert match, "Could not extract severity CASE expression"
  expression = match.group("expression")

  connection = _sqlite_connection()
  query = (
      f"SELECT {expression} FROM "
      "(SELECT ? AS event_type, ? AS error_message, ? AS status)"
  )
  rows = (
      (("LLM_RESPONSE", "boom", "OK"), "medium"),
      (("LLM_RESPONSE", "null", "OK"), "low"),
      (("LLM_ERROR", "", "OK"), "medium"),
      (("AGENT_ERROR", None, "OK"), "medium"),
      (("INVOCATION_ERROR", "", "OK"), "medium"),
      (("TOOL_ERROR", "x", "ERROR"), "high"),
      (("LLM_REQUEST", "", "ERROR"), "critical"),
      (("LLM_ERROR", "x", "ERROR"), "critical"),
  )
  for row, expected in rows:
    result = connection.execute(query, row).fetchone()[0]
    assert result == expected


def test_cloud_pubsub_exports_use_full_topic_uris():
  known_paths = {
      Path("deploy/continuous_queries/pubsub_alerting.sql"),
      Path("examples/continuous_query_alerting.sql"),
  }
  export_paths = set()

  for path in _ROOT.rglob("*.sql"):
    sql = _read_required(path)
    for uri in _cloud_pubsub_export_uris(sql):
      relative_path = path.relative_to(_ROOT)
      export_paths.add(relative_path)
      assert uri is not None, f"CLOUD_PUBSUB export has no uri: {relative_path}"
      if uri == "TOPIC":
        _assert_topic_placeholder_documented(sql, relative_path)
      else:
        assert _is_full_topic_uri(
            uri
        ), f"CLOUD_PUBSUB export has an invalid uri in {relative_path}: {uri}"

  assert known_paths <= export_paths, (
      "Expected CLOUD_PUBSUB exports were not found: "
      f"{sorted(known_paths - export_paths)}"
  )


def test_cloud_pubsub_export_scan_ignores_full_line_comments():
  invalid_uri = "https://example.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""
EXPORT DATA
OPTIONS (
  format = 'CLOUD_PUBSUB',
  -- uri = 'https://pubsub.googleapis.com/projects/PROJECT/topics/valid',
  uri = '{invalid_uri}'
)
AS SELECT 1;
"""
  assert _cloud_pubsub_export_uris(sql) == [invalid_uri]


@pytest.mark.parametrize(
    "uri",
    (
        "https://pubsub.googleapis.com/projects//topics/agent-alerts",
        "https://pubsub.googleapis.com/projects/PROJECT/topics/",
        "https://pubsub.googleapis.com/projects/PROJECT/agent-alerts",
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent/alerts"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts/"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts?foo=bar"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts#frag"
        ),
        (
            "http://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts"
        ),
        "https://example.com/projects/PROJECT/topics/agent-alerts",
    ),
)
def test_documented_topic_uris_reject_malformed_urls(uri):
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


@pytest.mark.parametrize(
    "uri",
    (
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts>"
        ),
        (
            "<https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts<br>"
        ),
        "https://pubsub.googleapis.com/projects/PROJECT/topics/my-<topic>",
        (
            "<https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts>>"
        ),
    ),
)
def test_documented_topic_uris_rejects_stray_angle_brackets(uri):
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


@pytest.mark.parametrize("extra_closing_bracket", ("", ">"))
def test_documented_topic_uris_rejects_doubled_opening_brackets(
    extra_closing_bracket,
):
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  documented_uri = f"<<{uri}>{extra_closing_bracket}"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {documented_uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [documented_uri]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_requires_url_in_topic_block():
  sql = """-- Placeholders:
--   TOPIC - full Pub/Sub topic URI
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == []
  with pytest.raises(AssertionError, match="must be documented"):
    _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_rejects_bare_path_beside_full_uri():
  full_uri = (
      "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  )
  valid_sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {full_uri}
"""
  _assert_topic_placeholder_documented(valid_sql, "example.sql")

  mixed_sql = valid_sql + "--   projects/PROJECT/topics/agent-alerts\n"
  with pytest.raises(AssertionError, match="bare projects/ path"):
    _assert_topic_placeholder_documented(mixed_sql, "example.sql")


def test_documented_topic_uris_preserves_angle_bracket_placeholders():
  uri = "https://pubsub.googleapis.com/projects/<project>/topics/<topic>"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_extracts_outer_autolink():
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   <{uri}>
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_extracts_placeholder_autolink():
  uri = "https://pubsub.googleapis.com/projects/<project>/topics/<topic>"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   <{uri}>
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  _assert_topic_placeholder_documented(sql, "example.sql")


@pytest.mark.parametrize("suffix", ("**", "!", ","))
def test_documented_topic_uris_extracts_autolink_before_suffix(suffix):
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   <{uri}>{suffix}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    (
        ("_", "_"),
        ("__", "__"),
        ("~", "~"),
        ("~~", "~~"),
        ("[", "]"),
        ("_[", "]_"),
        ("(", ")"),
        ("[label](", ")"),
        ("", "?"),
        ("", "\u2013"),
        ("", "\u2014"),
        ("", "\u2014replace PROJECT"),
        ("", "\u2026"),
        ("", " more text"),
    ),
)
def test_documented_topic_uris_accepts_autolink_wrappers(prefix, suffix):
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {prefix}<{uri}>{suffix}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  _assert_topic_placeholder_documented(sql, "example.sql")


@pytest.mark.parametrize(
    ("follower", "trailing_text", "extracted_follower"),
    (
        ("?query", "", "?query"),
        ("#frag", "", "#frag"),
        ("/extra", "", "/extra"),
        ("<", "", "<"),
        (">", "", ">"),
        ("x", "", "x"),
        ("-", "", "-"),
        (".x", "", ".x"),
        ("?]x", "", "?]x"),
        ("_x", "", "_x"),
        ("(x", "", ""),
        ("*x", "", "*x"),
        ("(", "", ""),
        ("()", "", ""),
        ("(", " more text", ""),
        ("()", " more text", ""),
        ("?a=b(c)", "", "?a=b"),
        ("?a=b)c", "", "?a=b"),
        ("?a=b'c", "", "?a=b"),
    ),
)
def test_documented_topic_uris_rejects_autolink_followers(
    follower, trailing_text, extracted_follower
):
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  documented_uri = f"<{uri}>{follower}"
  extracted_uri = f"<{uri}>{extracted_follower}"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {documented_uri}{trailing_text}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [extracted_uri]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_strips_period_inside_autolink():
  uri = "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   <{uri}.>
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]


def test_documented_topic_uris_extracts_uppercase_scheme():
  # Documented URIs must use lowercase https.
  valid_uri = (
      "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  )
  uppercase_uri = (
      "HTTP://pubsub.googleapis.com/projects/PROJECT/topics/agent-errors"
  )
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {valid_uri}
--   {uppercase_uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [
      valid_uri,
      uppercase_uri,
  ]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_rejects_uppercase_https_scheme():
  uri = "HTTPS://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {uri}
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [uri]
  with pytest.raises(AssertionError, match="invalid Pub/Sub URI"):
    _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_excludes_license_url():
  sql = """-- License:
-- http://www.apache.org/licenses/LICENSE-2.0
--
-- Placeholders:
--   TOPIC - full Pub/Sub topic URI
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == []


def test_documented_topic_uris_stop_at_sql_code():
  expected_uri = (
      "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  )
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {expected_uri}
EXPORT DATA OPTIONS (format = 'CLOUD_PUBSUB', uri = 'TOPIC') AS
SELECT 1;
-- See https://cloud.google.com/bigquery/docs/continuous-queries
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [expected_uri]
  _assert_topic_placeholder_documented(sql, "example.sql")


def test_documented_topic_uris_strips_trailing_punctuation():
  expected_uri = (
      "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  )
  sql = f"""-- Placeholders:
--   TOPIC - full Pub/Sub topic URI, e.g.
--   {expected_uri}.,;:
"""
  assert _documented_topic_uris(_sql_comment_text(sql)) == [expected_uri]


def test_pubsub_alerting_documents_expected_topic_uri():
  path = _ROOT / "deploy" / "continuous_queries" / "pubsub_alerting.sql"
  comments = _sql_comment_text(_read_required(path))
  expected_uri = (
      "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts"
  )
  assert _documented_topic_uris(comments) == [expected_uri]


@pytest.mark.parametrize(
    "uri",
    (
        "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-errors",
        "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts",
        "https://pubsub.googleapis.com/projects/<project>/topics/<topic>",
    ),
)
def test_full_topic_uri_accepts_valid_shape(uri):
  assert _is_full_topic_uri(uri)


@pytest.mark.parametrize(
    "uri",
    (
        "https://pubsub.googleapis.com/projects//topics/agent-alerts",
        "https://pubsub.googleapis.com/projects/PROJECT/topics/",
        "https://pubsub.googleapis.com/projects/PROJECT/agent-alerts",
        "https://pubsub.googleapis.com/projects/PROJECT/topics/agent/alerts",
        "https://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts/",
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts?foo=bar"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts#frag"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent alerts"
        ),
        (
            "https://pubsubXgoogleapisXcom/projects/PROJECT/topics/"
            "agent-alerts"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts>"
        ),
        (
            "https://pubsub.googleapis.com/projects/PROJECT/topics/"
            "agent-alerts<br>"
        ),
        "https://pubsub.googleapis.com/projects/PROJECT/topics/<topic",
        (
            "https://pubsub.googleapis.com/projects/PROJECT>/topics/"
            "agent-alerts"
        ),
        "https://pubsub.googleapis.com/projects/<>/topics/<topic>",
        "projects/PROJECT/topics/agent-alerts",
        "http://pubsub.googleapis.com/projects/PROJECT/topics/agent-alerts",
        "https://example.com/projects/PROJECT/topics/agent-alerts",
    ),
)
def test_full_topic_uri_rejects_invalid_shape(uri):
  assert not _is_full_topic_uri(uri)


@pytest.mark.parametrize("filename", _COLUMN_STYLE_FILES)
def test_column_style_is_error_sql_matches_kernel(filename):
  path = _ROOT / "deploy" / "continuous_queries" / filename
  sql = _read_required(path)
  match = _IS_ERROR_RE.search(sql)
  assert match, f"Could not extract is_error expression from {filename}"
  expression = match.group("expression")

  connection = _sqlite_connection()
  query = (
      f"SELECT {expression} FROM "
      "(SELECT ? AS event_type, ? AS error_message, ? AS status)"
  )
  for row in _PLAIN_ROWS:
    result = connection.execute(query, row).fetchone()[0]
    assert bool(result) == udf_kernels.is_error_event(*row)

  result = connection.execute(query, (None, None, None)).fetchone()[0]
  assert result == 0
