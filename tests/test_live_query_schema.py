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

from bigquery_agent_analytics.seed_events import _EVENT_SCHEMA_FIELDS

ROOT = Path(__file__).resolve().parents[1]
REVALIDATE_DOC = ROOT / "docs" / "extractor_compilation_revalidate_cli.md"
LIVE_TEST = importlib.import_module(
    "tests.test_extractor_compilation_bka_compile_live"
)

AGENT_EVENTS_COLUMNS = {field[0] for field in _EVENT_SCHEMA_FIELDS}
QUERY_COLUMN = re.compile(
    r"(?im)^\s*(?:WHERE|AND|ORDER\s+BY)\s+([A-Za-z_]\w*)\b"
)
SQL_BLOCK = re.compile(r"(?ms)^```sql\s*\n(.*?)^```\s*$")
RETIRED_MODELS = {"gemini-2.5-flash"}


def _assert_query_columns_exist(query: str) -> None:
  columns = QUERY_COLUMN.findall(query)
  assert columns, "no WHERE, AND, or ORDER BY columns found"
  assert set(columns) <= AGENT_EVENTS_COLUMNS
  assert "event_timestamp" not in query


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


def test_live_bka_default_model_is_not_retired():
  assert LIVE_TEST._DEFAULT_MODEL not in RETIRED_MODELS
