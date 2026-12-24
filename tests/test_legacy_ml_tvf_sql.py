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

"""ML.GENERATE_TEXT / ML.GENERATE_EMBEDDING are table-valued functions."""

import pathlib
import re

import pytest

import bigquery_agent_analytics
from bigquery_agent_analytics import ai_ml_integration
from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics import failure_judge
from bigquery_agent_analytics import feedback
from bigquery_agent_analytics import insights

_CALL = re.compile(r"(\S+)\s+ML\.GENERATE_(?:TEXT|EMBEDDING)\(\s*MODEL\b")


def test_ml_generate_functions_only_appear_in_from():
  package = pathlib.Path(bigquery_agent_analytics.__file__).parent
  calls = [
      (path.name, match.group(1))
      for path in package.rglob("*.py")
      for match in _CALL.finditer(path.read_text(encoding="utf-8"))
  ]

  assert calls
  assert [c for c in calls if c[1] != "FROM"] == []


@pytest.mark.parametrize(
    "query",
    [
        evaluators._LEGACY_LLM_JUDGE_BATCH_QUERY,
        feedback._LEGACY_SEMANTIC_GROUPING_QUERY,
        insights._LEGACY_FACET_EXTRACTION_QUERY,
        insights._LEGACY_ANALYSIS_QUERY,
        failure_judge._ML_GENERATE_TEXT_QUERY,
    ],
)
def test_legacy_text_queries_read_flattened_result(query):
  assert "TRUE AS flatten_json_output" in query
  assert "ml_generate_text_llm_result" in query
  assert "ml_generate_text_result" not in query


@pytest.mark.parametrize(
    "query",
    [
        feedback._LEGACY_SEMANTIC_DRIFT_QUERY,
        ai_ml_integration.BigQueryAIClient._LEGACY_GENERATE_EMBEDDING_QUERY,
        ai_ml_integration.EmbeddingSearchClient._LEGACY_INDEX_EMBEDDINGS_QUERY,
    ],
)
def test_legacy_embedding_queries_use_table_function(query):
  assert "FROM ML.GENERATE_EMBEDDING(" in query
  assert ").ml_generate_embedding_result" not in query


def test_legacy_index_checks_status_before_replacing_table():
  query = ai_ml_integration.EmbeddingSearchClient._LEGACY_INDEX_EMBEDDINGS_QUERY

  assert "ml_generate_embedding_status as status" in query
  assert re.search(
      r"CREATE\s+(?:OR\s+REPLACE\s+)?TEMP\s+TABLE\s+generated_embeddings\s+AS",
      query,
  )
  assert "COUNT(*) = 0" in query
  assert "COUNTIF(COALESCE(TRIM(status), '') = '') > 0" in query
  assert "WHERE COALESCE(TRIM(status), '') = ''" in query
  assert "COALESCE(TRIM(status), '') != ''" in query
  assert "AS failed_rows" in query
  assert "COUNT(*) AS total_rows" in query
  assert query.index("ASSERT (") < query.index("CREATE OR REPLACE TABLE")


def test_legacy_semantic_grouping_retains_status():
  assert re.search(
      r"\bml_generate_text_status\s+AS\s+status\b",
      feedback._LEGACY_SEMANTIC_GROUPING_QUERY,
      re.IGNORECASE,
  )
