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

"""Regression coverage for the SDK's shared AI.GENERATE default."""

import ast
import inspect
from pathlib import Path

import pytest

from bigquery_agent_analytics import _defaults
from bigquery_agent_analytics import bigframes_evaluator
from bigquery_agent_analytics import categorical_evaluator
from bigquery_agent_analytics import evaluators
from bigquery_agent_analytics._defaults import DEFAULT_ENDPOINT
from bigquery_agent_analytics.bigframes_evaluator import BigFramesEvaluator
from bigquery_agent_analytics.cli import materialize_window as cli_materialize
from bigquery_agent_analytics.cli import ontology_build
from bigquery_agent_analytics.context_graph import ContextGraphConfig
from bigquery_agent_analytics.materialize_window import _build_manager
from bigquery_agent_analytics.materialize_window import run_materialize_window
from bigquery_agent_analytics.ontology_graph import OntologyGraphManager
from bigquery_agent_analytics.ontology_orchestrator import build_ontology_graph


def _parameter_default(callable_object, parameter):
  return inspect.signature(callable_object).parameters[parameter].default


def _typer_option_default(callable_object, parameter):
  return _parameter_default(callable_object, parameter).default


@pytest.mark.parametrize(
    "default_getter",
    (
        pytest.param(
            lambda: BigFramesEvaluator(project_id="p", dataset_id="d").endpoint,
            id="BigFramesEvaluator",
        ),
        pytest.param(
            lambda: ContextGraphConfig.model_fields["endpoint"].default,
            id="ContextGraphConfig",
        ),
        pytest.param(
            lambda: _parameter_default(OntologyGraphManager, "endpoint"),
            id="OntologyGraphManager",
        ),
        pytest.param(
            lambda: _parameter_default(
                OntologyGraphManager.from_ontology_binding, "endpoint"
            ),
            id="OntologyGraphManager.from_ontology_binding",
        ),
        pytest.param(
            lambda: _parameter_default(
                OntologyGraphManager.from_bundles_root, "endpoint"
            ),
            id="OntologyGraphManager.from_bundles_root",
        ),
        pytest.param(
            lambda: _parameter_default(build_ontology_graph, "endpoint"),
            id="build_ontology_graph",
        ),
        pytest.param(
            lambda: _parameter_default(run_materialize_window, "endpoint"),
            id="run_materialize_window",
        ),
        pytest.param(
            lambda: _parameter_default(_build_manager, "endpoint"),
            id="_build_manager",
        ),
        pytest.param(
            lambda: _typer_option_default(ontology_build, "endpoint"),
            id="cli.ontology_build",
        ),
        pytest.param(
            lambda: _typer_option_default(cli_materialize, "endpoint"),
            id="cli.materialize_window",
        ),
    ),
)
def test_retired_runtime_default_uses_shared_endpoint(
    default_getter,
) -> None:
  """Each item 1 SDK entry point uses the one shared default."""
  assert DEFAULT_ENDPOINT == "gemini-3.8-flash"
  assert default_getter() == DEFAULT_ENDPOINT


@pytest.mark.parametrize(
    "exported_default",
    (
        pytest.param(evaluators.DEFAULT_ENDPOINT, id="evaluators"),
        pytest.param(
            categorical_evaluator.DEFAULT_ENDPOINT,
            id="categorical_evaluator",
        ),
    ),
)
def test_compatibility_export_uses_shared_endpoint(exported_default) -> None:
  assert exported_default == DEFAULT_ENDPOINT


def test_endpoint_resolver_compatibility_export() -> None:
  assert (
      _defaults.resolve_ai_generate_endpoint
      is categorical_evaluator.resolve_ai_generate_endpoint
  )


def test_bigframes_evaluator_does_not_import_categorical_evaluator() -> None:
  source_path = Path(bigframes_evaluator.__file__)
  source = source_path.read_text(encoding="utf-8")
  tree = ast.parse(source, filename=str(source_path))

  imports = []
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      imports.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module:
      imports.append(node.module)

  assert not any(
      name == "categorical_evaluator" or name.endswith(".categorical_evaluator")
      for name in imports
  )


def test_explicit_retired_endpoint_is_not_rewritten() -> None:
  """The default migration does not reject explicit 2.5 values."""
  endpoint = "gemini-2.5-flash"
  evaluator = BigFramesEvaluator(
      project_id="p", dataset_id="d", endpoint=endpoint
  )
  assert evaluator.endpoint == endpoint
  assert ContextGraphConfig(endpoint=endpoint).endpoint == endpoint
