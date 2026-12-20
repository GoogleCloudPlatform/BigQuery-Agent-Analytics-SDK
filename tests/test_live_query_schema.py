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

"""Always-run schema guards for documented and live ``agent_events`` SQL."""

import importlib
from pathlib import Path
import re

import pytest

from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT
from bigquery_agent_analytics.seed_events import _EVENT_SCHEMA_FIELDS

ROOT = Path(__file__).resolve().parents[1]
REVALIDATE_DOC = ROOT / "docs" / "extractor_compilation_revalidate_cli.md"
BKA_MEASUREMENT_DOC = ROOT / "docs" / "extractor_compilation_bka_measurement.md"
LIVE_TEST = importlib.import_module(
    "tests.test_extractor_compilation_bka_compile_live"
)

AGENT_EVENTS_COLUMNS = {field[0] for field in _EVENT_SCHEMA_FIELDS}
IGNORED_SQL = re.compile(
    r"(?s)'''(?:\\.|(?!''')[^\\])*'''|"
    r'"""(?:\\.|(?!""")[^\\])*"""|'
    r"'(?:\\.|''|[^'\\])*'|\"(?:\\.|\"\"|[^\"\\])*\"|"
    r"`(?P<quoted>[A-Za-z_]\w*)`|`(?:\\.|``|[^`\\])*`|"
    r"--[^\r\n]*|#[^\r\n]*|/\*.*?\*/|"
    r"@[A-Za-z_]\w*"
)
IDENTIFIER = re.compile(r"(?<![0-9A-Za-z_])[A-Za-z_]\w*")
SQL_KEYWORDS = {
    "AND",
    "AS",
    "ASC",
    "BETWEEN",
    "BY",
    "DESC",
    "FROM",
    "IS",
    "LIMIT",
    "NOT",
    "NULL",
    "OR",
    "ORDER",
    "SELECT",
    "WHERE",
}
SQL_BLOCK = re.compile(r"(?ms)^```sql\s*\n(.*?)^```\s*$")
DOC_DEFAULT_MODEL = re.compile(
    r"(?m)^- `BQAA_LLM_COMPILE_MODEL` — defaults to `([^`]+)`$"
)


def _assert_query_columns_exist(query: str) -> None:
  """Fail on any identifier that is not a column, keyword, function or alias."""

  scrubbed = IGNORED_SQL.sub(
      lambda match: match[0] if match["quoted"] else " ",
      query,
  )
  identifiers = list(IDENTIFIER.finditer(scrubbed))
  columns = []
  for index, match in enumerate(identifiers):
    identifier = match.group()
    quoted = scrubbed[match.start() - 1 : match.start()] == "`"
    if not quoted and identifier.upper() in SQL_KEYWORDS:
      continue
    if re.match(r"\s*\(", scrubbed[match.end() :]):
      continue
    if (
        index
        and identifiers[index - 1].group().upper() == "AS"
        and scrubbed[
            identifiers[index - 1].start() - 1 : identifiers[index - 1].start()
        ]
        != "`"
        and re.fullmatch(
            r"\s+`?", scrubbed[identifiers[index - 1].end() : match.start()]
        )
    ):
      continue
    columns.append(identifier)

  assert columns, "no agent_events columns found"
  unknown = sorted(set(columns) - AGENT_EVENTS_COLUMNS)
  assert not unknown, f"unknown agent_events column(s): {', '.join(unknown)}"


def test_live_bka_query_uses_agent_events_columns():
  _assert_query_columns_exist(LIVE_TEST._LIVE_BKA_QUERY)


def test_revalidate_doc_query_uses_agent_events_columns():
  markdown = REVALIDATE_DOC.read_text(encoding="utf-8")
  queries = [
      block for block in SQL_BLOCK.findall(markdown) if "agent_events" in block
  ]
  assert queries, "agent_events SQL block not found in revalidation CLI doc"
  for query in queries:
    _assert_query_columns_exist(query)


# Each query opens its WHERE line with a real column, so a check that reads only
# line-leading identifiers accepts all of them.
@pytest.mark.parametrize(
    ("query", "unknown"),
    [
        (
            "SELECT bad_projection FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x'",
            "bad_projection",
        ),
        (
            "SELECT TO_JSON_STRING(STRUCT(event_type, bad_nested)) AS payload\n"
            "FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x'",
            "bad_nested",
        ),
        (
            "SELECT event_type FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x' AND bad_inline IS NOT NULL",
            "bad_inline",
        ),
        (
            "SELECT event_type FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x' OR bad_after_or IS NULL",
            "bad_after_or",
        ),
        (
            "SELECT event_type FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x'\n"
            "ORDER BY timestamp DESC, bad_order ASC",
            "bad_order",
        ),
        (
            "SELECT event_type AS kind FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x' AND kind IS NOT NULL",
            "kind",
        ),
        (
            "SELECT `event_timestamp` FROM `p.d.agent_events`\n"
            "WHERE event_type = 'x'",
            "event_timestamp",
        ),
        (
            "SELECT `order` FROM `p.d.agent_events`\n" "WHERE event_type = 'x'",
            "order",
        ),
        (
            "SELECT event_type FROM `p.d.agent_events`\n"
            "ORDER BY `event_timestamp` DESC",
            "event_timestamp",
        ),
        (
            "SELECT event_type AS `kind`, bad_column\n"
            "FROM `p.d.agent_events` WHERE event_type = 'x'",
            "bad_column",
        ),
        (
            "SELECT event_type AS, bad_column\n"
            "FROM `p.d.agent_events` WHERE event_type = 'x'",
            "bad_column",
        ),
    ],
    ids=[
        "projection",
        "nested_projection",
        "inline_and",
        "inline_or",
        "second_order_key",
        "alias_used_as_column",
        "backticked_projection",
        "backticked_keyword",
        "backticked_order_key",
        "backticked_alias_before_bad_column",
        "punctuation_after_as",
    ],
)
def test_query_column_guard_rejects_unknown_columns(query, unknown):
  with pytest.raises(AssertionError, match=unknown):
    _assert_query_columns_exist(query)


def test_query_column_guard_ignores_literals_and_comments():
  _assert_query_columns_exist(
      "SELECT event_type FROM `p.d.agent_events`\n"
      "WHERE event_type = 'fake_literal_column'\n"
      '  AND event_type != "fake_double_quoted_column"\n'
      "  AND event_type != '''fake_triple_single_column'''\n"
      '  AND event_type != """fake_triple_double_column"""\n'
      "  AND timestamp > 1e5 -- fake_dash_comment_column\n"
      "  # fake_hash_comment_column\n"
      "  /* fake_block_comment_column */"
  )


def test_query_column_guard_accepts_backticked_alias():
  _assert_query_columns_exist(
      "SELECT event_type AS `kind` FROM `p.d.agent_events`"
  )


def test_query_column_guard_rejects_query_without_columns():
  with pytest.raises(AssertionError, match="no agent_events columns found"):
    _assert_query_columns_exist("SELECT 1 FROM `p.d.agent_events`")


def test_live_bka_default_model_matches_sdk_default():
  assert LIVE_TEST._DEFAULT_MODEL == DEFAULT_ENDPOINT


def test_bka_measurement_doc_default_model_matches_live_test():
  markdown = BKA_MEASUREMENT_DOC.read_text(encoding="utf-8")
  assert DOC_DEFAULT_MODEL.findall(markdown) == [LIVE_TEST._DEFAULT_MODEL]
