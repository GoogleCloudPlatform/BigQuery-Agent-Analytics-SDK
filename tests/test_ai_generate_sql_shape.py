"""Shape checks for the AI.GENERATE SQL templates.

``AI.GENERATE`` is a scalar function: BigQuery rejects it in ``FROM``,
takes model options under ``generationConfig``, and needs a literal
``output_schema``. Query tests mock the client, so check the SQL text.
"""

import json
import pathlib
import re

import pytest

import bigquery_agent_analytics
from bigquery_agent_analytics import ai_ml_integration
from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics import feedback
from bigquery_agent_analytics import insights

_SOURCES = sorted(
    pathlib.Path(bigquery_agent_analytics.__file__).parent.rglob("*.py")
)


def _rendered_templates():
  common = {
      "project": "p",
      "dataset": "d",
      "table": "t",
      "where": "TRUE",
      "endpoint": "gemini",
  }
  return {
      "BigQueryAIClient._AI_GENERATE_QUERY": (
          ai_ml_integration.BigQueryAIClient._AI_GENERATE_QUERY.format(
              endpoint="gemini",
              connection_arg="",
              temperature=0.1,
              max_tokens=1024,
          )
      ),
      "BatchEvaluator._BATCH_EVALUATION_QUERY": (
          ai_ml_integration.BatchEvaluator._BATCH_EVALUATION_QUERY.format(
              **common
          )
      ),
      "evaluators._AI_GENERATE_JUDGE_BATCH_QUERY_TEMPLATE": (
          evaluators._render_ai_generate_judge_query(
              **common, connection_id=None
          )
      ),
      "feedback._AI_GENERATE_SEMANTIC_GROUPING_QUERY": (
          feedback._AI_GENERATE_SEMANTIC_GROUPING_QUERY.format(
              **common, categories="one, two"
          )
      ),
      "insights._AI_GENERATE_FACET_EXTRACTION_QUERY": (
          insights._AI_GENERATE_FACET_EXTRACTION_QUERY.format(**common)
      ),
      "insights._AI_GENERATE_ANALYSIS_QUERY": (
          insights._AI_GENERATE_ANALYSIS_QUERY.format(**common)
      ),
  }


def _owned_templates():
  templates = {}
  owners = [
      ("BigQueryAIClient", vars(ai_ml_integration.BigQueryAIClient)),
      ("BatchEvaluator", vars(ai_ml_integration.BatchEvaluator)),
      ("evaluators", vars(evaluators)),
      ("feedback", vars(feedback)),
      ("insights", vars(insights)),
  ]
  for owner, namespace in owners:
    for name, value in namespace.items():
      if (
          isinstance(value, str)
          and "AI.GENERATE(" in value
          and "model_params" in value
      ):
        templates[f"{owner}.{name}"] = value
  return templates


@pytest.mark.parametrize(
    "pattern",
    [
        r"FROM\s+(\w+\s*,\s*)?AI\.GENERATE\(",
        (
            r"model_params\s*=>\s*JSON\s*'\{+\s*\""
            r"(temperature|max_output_tokens|maxOutputTokens)\""
        ),
        r"output_schema\s*=>\s*CONCAT\(",
    ],
    ids=["table-function", "flat-model-params", "computed-output-schema"],
)
def test_ai_generate_templates(pattern):
  offenders = [
      path.name
      for path in _SOURCES
      if re.search(pattern, path.read_text(encoding="utf-8"))
  ]
  assert offenders == []


def test_all_owned_model_params_templates_are_checked():
  assert set(_owned_templates()) == set(_rendered_templates())


@pytest.mark.parametrize(
    "sql",
    _rendered_templates().values(),
    ids=_rendered_templates().keys(),
)
def test_ai_generate_model_params_shape(sql):
  match = re.search(r"model_params\s*=>\s*JSON\s*'([^']+)'", sql)
  assert match is not None
  model_params = json.loads(match.group(1))
  assert set(model_params) == {"generationConfig"}
  assert set(model_params["generationConfig"]) == {
      "temperature",
      "maxOutputTokens",
  }
  temperature = model_params["generationConfig"]["temperature"]
  max_output_tokens = model_params["generationConfig"]["maxOutputTokens"]
  assert isinstance(temperature, (int, float))
  assert not isinstance(temperature, bool)
  assert isinstance(max_output_tokens, int)
  assert not isinstance(max_output_tokens, bool)
