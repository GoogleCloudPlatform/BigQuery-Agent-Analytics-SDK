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
_UDF_DECLARATION_RE = re.compile(
    r"(?:^|;)\s*CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:TEMP|TEMPORARY)\s+)?(?:(?:TABLE|AGGREGATE)\s+)?FUNCTION\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?P<name>(?:`[^`\r\n]+`|[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*\.\s*(?:`[^`\r\n]+`|[A-Za-z_][A-Za-z0-9_]*))*)\s*\(",
    re.IGNORECASE | re.MULTILINE,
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
  for family in families:
    assert set(family) <= {"familyId", "encoding", "columns"}

  # Each column family is a STRUCT column; raw TIMESTAMP cells are rejected.
  for family in families:
    struct = re.search(
        rf"(?ms)^  STRUCT\($(.*?)^  \) AS {family['familyId']}$", code
    )
    assert struct, f"No STRUCT column for family {family['familyId']}"
    assert not re.search(r"(?m)^\s*timestamp,?$", struct[1])
    assert re.search(
        r"(?i)\bCAST\(\s*timestamp\s+AS\s+STRING\s*\)\s+AS\s+event_timestamp\b",
        struct[1],
    ), "event_timestamp must be the event time cast to STRING"


def _extract_where_clause(sql):
  """Returns the condition of the file's only WHERE clause."""
  code = _without_full_line_comments(sql)
  parts = re.split(r"\bWHERE\b", code, flags=re.IGNORECASE)
  assert len(parts) == 2, "Expected exactly one WHERE clause outside comments"
  condition, semicolon, _ = parts[1].partition(";")
  assert semicolon, "Could not find the semicolon ending the WHERE clause"
  return condition.strip()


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
  code = re.sub(r'(?is)\bAS\s*r?""".*?""";', ";", sql)
  code = re.sub(r"(?s)/\*.*?\*/", "", code)
  code = re.sub(r"(?m)--[^\n]*$", "", code)
  matches = list(_UDF_DECLARATION_RE.finditer(code))
  assert matches, "No UDF declarations found in deploy/python_udf/register.sql"
  return Counter(
      match.group("name").replace("`", "").split(".")[-1].lower()
      for match in matches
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
