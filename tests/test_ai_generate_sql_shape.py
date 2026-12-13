"""Shape checks for the AI.GENERATE SQL templates.

``AI.GENERATE`` is a scalar function: BigQuery rejects it in ``FROM``,
takes model options under ``generationConfig``, and needs a literal
``output_schema``. Query tests mock the client, so check the SQL text.
"""

import pathlib
import re

import pytest

import bigquery_agent_analytics

_SOURCES = sorted(
    pathlib.Path(bigquery_agent_analytics.__file__).parent.rglob("*.py")
)


@pytest.mark.parametrize(
    "pattern",
    [
        r"FROM\s+(\w+\s*,\s*)?AI\.GENERATE\(",
        r"model_params\s*=>\s*JSON\s*'\{+\"(temperature|max_output_tokens)\"",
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
