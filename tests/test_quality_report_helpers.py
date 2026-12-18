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

"""Unit tests for pure helpers in scripts/quality_report.py.

Imports the real functions from quality_report.py. The module-scope side
effects (logging.basicConfig, dotenv) have been moved into _configure_logging()
and _load_dotenv() so the module is safe to import without triggering them.
"""

from collections import deque
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from fractions import Fraction
import importlib.util
import json
import os
import sys
import tempfile
from types import MappingProxyType
from types import ModuleType
from types import SimpleNamespace

import pytest

import bigquery_agent_analytics
from bigquery_agent_analytics.categorical_evaluator import CategoricalContextSource
from bigquery_agent_analytics.categorical_evaluator import CategoricalEvaluationReport
from bigquery_agent_analytics.categorical_evaluator import CategoricalMetricResult
from bigquery_agent_analytics.categorical_evaluator import CategoricalSessionResult
from bigquery_agent_analytics.trace import ContentPart
from bigquery_agent_analytics.trace import ResolvedTraceSelector
from bigquery_agent_analytics.trace import Span
from bigquery_agent_analytics.trace import Trace
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope

# Make scripts/ importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from quality_report import _build_agent_stats
from quality_report import _build_scope_context
from quality_report import _classify_failures
from quality_report import _compute_dimension_averages
from quality_report import _compute_multiturn_stats
from quality_report import _count_trace_metrics
from quality_report import _EVAL_SPEC_CACHE  # noqa: E402
from quality_report import _extract_a2a_text
from quality_report import _extract_conversation
from quality_report import _failure_class
from quality_report import _group_by_category
from quality_report import _has_dimension_data
from quality_report import _has_failure_attribution_data
from quality_report import _inject_golden_summary
from quality_report import _is_empty_text_value
from quality_report import _is_single_word_routing
from quality_report import _load_eval_spec
from quality_report import _response_text
from quality_report import _user_text
from quality_report import generate_quality_report
from quality_report import get_a2a_response
from quality_report import get_responding_agent
from quality_report import get_user_input
from quality_report import print_quality_report
from quality_report import resolve_trace_responses
import quality_report as quality_report_module


def test_missing_sdk_mapping_helper_uses_equivalent_fallback(monkeypatch):
  from bigquery_agent_analytics.trace import _as_get_mapping as sdk_helper

  trace_stub = ModuleType("bigquery_agent_analytics.trace")
  values = [
      {"key": "value"},
      MappingProxyType({"key": "value"}),
      [0, 1],
      "not-a-mapping",
      None,
  ]
  module_name = f"_quality_report_fallback_{id(trace_stub)}"
  script_path = os.path.join(
      os.path.dirname(__file__), "..", "scripts", "quality_report.py"
  )
  spec = importlib.util.spec_from_file_location(module_name, script_path)
  assert spec is not None
  assert spec.loader is not None
  fresh = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, "bigquery_agent_analytics.trace", trace_stub)
  monkeypatch.setitem(sys.modules, module_name, fresh)
  spec.loader.exec_module(fresh)

  assert fresh._as_get_mapping is not sdk_helper
  assert fresh._as_get_mapping(values[0]) is values[0]
  for value in values:
    assert fresh._as_get_mapping(value) == sdk_helper(value)
  assert fresh._user_text({"text": "How many?"}) == "How many?"
  assert (
      fresh._user_text(_RegisteredMapping({"text": "How many?"})) == "How many?"
  )
  assert fresh._model_turn_has_call("text: 'Let me check.' | call: lookup")
  assert not fresh._model_turn_has_call("A plain response with no tool call.")


# ---------------------------------------------------------------------------
# Lightweight stubs for report objects
# ---------------------------------------------------------------------------


class _FakeSpan:

  def __init__(self, event_type, content, agent=None):
    self.event_type = event_type
    self.content = content
    self.agent = agent


class _FakeTrace:

  def __init__(self, spans):
    self.spans = spans


class _RegisteredMapping:

  def __init__(self, values):
    self._values = values

  def __getitem__(self, key):
    return self._values[key]

  def __iter__(self):
    return iter(self._values)

  def __len__(self):
    return len(self._values)


Mapping.register(_RegisteredMapping)


class _FailingRegisteredMapping:

  def __getitem__(self, key):
    raise RuntimeError(key)

  def __iter__(self):
    return iter(("broken",))

  def __len__(self):
    return 1


Mapping.register(_FailingRegisteredMapping)


class _FailingIterationMapping(Mapping):

  def __getitem__(self, key):
    raise KeyError(key)

  def __iter__(self):
    raise RuntimeError("iteration failed")

  def __len__(self):
    return 1


class _FakeMetric:

  def __init__(self, metric_name, category, parse_error=False):
    self.metric_name = metric_name
    self.category = category
    self.parse_error = parse_error


class _FakeSession:

  def __init__(self, session_id, metrics, details=None):
    self.session_id = session_id
    self.metrics = metrics
    self.details = details or {}


class _FakeReport:

  def __init__(self, session_results):
    self.session_results = session_results


class TestIdentityAwareReportMaps:

  @staticmethod
  def _trace(user_id, run):
    now = datetime.now(tz=timezone.utc)
    identity = TraceIdentity(
        session_id="shared", user_id=user_id, root_agent_name="root"
    )
    scope = TraceScope(custom_labels={"run": run})
    return Trace(
        trace_id=f"trace-{run}",
        session_id="shared",
        user_id=user_id,
        identity=identity,
        scope=scope,
        spans=[
            Span(
                event_type="USER_MESSAGE_RECEIVED",
                agent="root",
                timestamp=now,
                content={"text": f"question-{run}"},
                span_id=f"user-{run}",
            ),
            Span(
                event_type="LLM_RESPONSE",
                agent="root",
                timestamp=now,
                content={"response": f"answer-{run}"},
                span_id=f"answer-{run}",
            ),
        ],
        start_time=now,
        end_time=now,
    )

  def test_colliding_resolved_traces_survive_and_match_score_details(self):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    resolved = quality_report_module.resolve_trace_responses(traces)
    indexed = quality_report_module._index_resolved_entries(resolved)

    assert len(indexed) == 2
    assert {entry["user_id"] for entry in indexed.values()} == {
        "alice",
        "bob",
    }

    for trace in traces:
      score = _FakeSession(
          "shared",
          [],
          details={
              "user_id": trace.identity.user_id,
              "root_agent_name": trace.identity.root_agent_name,
              "scope_signature": trace.scope.scope_signature,
          },
      )
      context = quality_report_module._resolved_context_for_score(
          indexed, score
      )
      assert context["user_id"] == trace.identity.user_id
      assert context["scope_signature"] == trace.scope.scope_signature

  def test_session_only_score_does_not_pick_one_collision(self, caplog):
    resolved = quality_report_module.resolve_trace_responses(
        [self._trace("alice", "v0"), self._trace("bob", "v1")]
    )
    indexed = quality_report_module._index_resolved_entries(resolved)

    context = quality_report_module._resolved_context_for_score(
        indexed, _FakeSession("shared", [])
    )

    assert context == {}
    assert "ambiguous" in caplog.text.lower()

  def test_trajectory_selection_skips_unattributed_collision(self, caplog):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses(traces)
    )
    report = _FakeReport(
        [
            _FakeSession(
                "shared",
                [_FakeMetric("response_usefulness", "unhelpful")],
            )
        ]
    )

    session_ids, selected = quality_report_module._select_trajectory_population(
        report,
        resolved,
        1,
    )

    assert session_ids == []
    assert selected == {}
    assert "ambiguous" in caplog.text.lower()

  def test_trajectory_selection_keeps_only_the_attributed_score_context(self):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses(traces)
    )
    selected_trace = traces[1]
    report = _FakeReport(
        [
            _FakeSession(
                "shared",
                [_FakeMetric("response_usefulness", "unhelpful")],
                details={
                    "user_id": selected_trace.identity.user_id,
                    "root_agent_name": selected_trace.identity.root_agent_name,
                    "scope_signature": selected_trace.scope.scope_signature,
                },
            )
        ]
    )

    session_ids, selected = quality_report_module._select_trajectory_population(
        report,
        resolved,
        1,
    )

    assert session_ids == ["shared"]
    assert list(selected.values()) == [
        resolved[
            (
                "shared",
                "bob",
                "root",
                selected_trace.scope.scope_signature,
            )
        ]
    ]

  def test_built_report_index_reuses_attribution_lookup(self):
    trace = self._trace("alice", "v0")
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses([trace])
    )
    score = _FakeSession(
        "shared",
        [],
        details={
            "user_id": "alice",
            "root_agent_name": "root",
            "scope_signature": trace.scope.scope_signature,
        },
    )

    def _unexpected_full_scan():
      raise AssertionError("correlation rescanned the full report index")

    resolved.items = _unexpected_full_scan

    assert (
        quality_report_module._resolved_context_for_score(resolved, score)[
            "user_id"
        ]
        == "alice"
    )

  def test_collision_safe_trace_index_retains_both_candidates(self):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]

    indexed = quality_report_module._index_traces(traces)

    assert len(indexed) == 2
    assert {trace.identity.user_id for trace in indexed.values()} == {
        "alice",
        "bob",
    }

  def test_golden_matching_preserves_exact_selector_keys(self, monkeypatch):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    selectors = [
        ResolvedTraceSelector(
            identity=trace.identity,
            scope=trace.scope,
        )
        for trace in traces
    ]
    questions = {
        selectors[0]: "alice question",
        selectors[1]: "bob question",
    }
    golden = [
        {"question": "alice golden", "expected_answer": "alice answer"},
        {"question": "bob golden", "expected_answer": "bob answer"},
    ]

    def fake_embeddings(texts, **kwargs):
      return [[1.0, 0.0] if "alice" in text else [0.0, 1.0] for text in texts]

    from bigquery_agent_analytics import golden_matching

    monkeypatch.setattr(golden_matching, "embed_texts", fake_embeddings)

    contexts, metadata = quality_report_module.match_golden_qa(
        questions, golden
    )

    assert set(contexts) == set(selectors)
    assert set(metadata) == set(selectors)
    assert "alice answer" in contexts[selectors[0]]
    assert "bob answer" in contexts[selectors[1]]

  def test_bigquery_run_passes_selector_keyed_golden_context(self, monkeypatch):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    captured = {}

    class FakeClient:

      def list_traces(self, filter_criteria):
        return traces

      def evaluate_categorical(self, **kwargs):
        captured.update(kwargs)
        results = []
        for trace in traces:
          results.append(
              CategoricalSessionResult(
                  session_id=trace.session_id,
                  identity=trace.identity,
                  scope=trace.scope,
                  metrics=[
                      CategoricalMetricResult(
                          metric_name="response_usefulness",
                          category="meaningful",
                      )
                  ],
                  details={
                      "user_id": trace.identity.user_id,
                      "root_agent_name": trace.identity.root_agent_name,
                      "scope_signature": trace.scope.scope_signature,
                  },
              )
          )
        return CategoricalEvaluationReport(
            dataset="test",
            total_sessions=2,
            session_results=results,
        )

    def fake_match(questions, golden_qa, threshold):
      captured["question_keys"] = set(questions)
      return (
          {
              selector: f"context:{selector.identity.user_id}"
              for selector in questions
          },
          {selector: {"matched": True} for selector in questions},
      )

    monkeypatch.setattr(quality_report_module, "get_client", FakeClient)
    monkeypatch.setattr(quality_report_module, "match_golden_qa", fake_match)

    quality_report_module.run_evaluation(
        model="gemini-test",
        limit=2,
        eval_spec={
            "golden_qa": [
                {"question": "q", "expected_answer": "a"},
            ]
        },
    )

    expected = {
        ResolvedTraceSelector(identity=trace.identity, scope=trace.scope)
        for trace in traces
    }
    assert captured["question_keys"] == expected
    assert set(captured["per_session_context"]) == expected
    assert (
        captured["context_source"]
        is CategoricalContextSource.GOLDEN_EXPECTED_ANSWER
    )

  def test_trace_fetch_limit_counts_resolved_identity_scope_candidates(self):
    resolved = quality_report_module._index_resolved_entries(
        [
            {
                "session_id": "shared",
                "user_id": "alice",
                "root_agent_name": "root",
                "scope_signature": "scope-a",
            },
            {
                "session_id": "shared",
                "user_id": "bob",
                "root_agent_name": "root",
                "scope_signature": "scope-b",
            },
            {
                "session_id": "other",
                "user_id": "carol",
                "root_agent_name": "root",
                "scope_signature": "scope-c",
            },
        ]
    )

    assert quality_report_module._trace_fetch_limit(resolved, ["shared"]) == 2
    assert (
        quality_report_module._trace_fetch_limit(resolved, ["shared", "other"])
        == 3
    )

  def test_explicit_report_limit_reserves_u2_candidates_per_session(self):
    assert quality_report_module._explicit_report_trace_limit(["shared"]) == 64
    assert (
        quality_report_module._explicit_report_trace_limit(
            ["shared", "other", "shared"]
        )
        == 128
    )

  def test_fetch_session_traces_uses_resolved_trace_limit(self, monkeypatch):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    requested_limits = []

    class _FakeClient:

      def __init__(self, **_kwargs):
        pass

      def list_traces(self, filter_criteria):
        requested_limits.append(filter_criteria.limit)
        return traces

    monkeypatch.setattr(bigquery_agent_analytics, "Client", _FakeClient)
    monkeypatch.setattr(
        quality_report_module, "_import_render_timing_tree", lambda: True
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "project")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "dataset")

    fetched = quality_report_module._fetch_session_traces(
        ["shared"], max_sessions=1, max_traces=2
    )

    assert requested_limits == [2, 4]
    assert len(fetched) == 2

  def test_fetch_session_traces_preserves_base_filter_bounds(self, monkeypatch):
    alice = self._trace("alice", "v0")
    captured = {}

    class _FakeClient:

      def __init__(self, **_kwargs):
        pass

      def list_traces(self, filter_criteria):
        captured.setdefault("filters", []).append(filter_criteria)
        return [alice]

    monkeypatch.setattr(bigquery_agent_analytics, "Client", _FakeClient)
    monkeypatch.setattr(
        quality_report_module, "_import_render_timing_tree", lambda: True
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "project")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "dataset")

    base = quality_report_module._cli_base_trace_filter(
        app_name="skill-evolution-lab",
        custom_labels={"run": "lab_1", "slice": "v0_test"},
        time_period="24h",
    )
    base.limit = 500

    quality_report_module._fetch_session_traces(
        ["shared"], max_sessions=1, max_traces=2, base_filter=base
    )

    fetch_filter = captured["filters"][0]
    # App/label/time bounds survive the delegation to the fetch filter...
    assert fetch_filter.root_agent_name == "skill-evolution-lab"
    assert fetch_filter.custom_labels == {"run": "lab_1", "slice": "v0_test"}
    assert fetch_filter.start_time is not None
    # ...while ONLY the session ids and display limit are replaced...
    assert fetch_filter.session_ids == ["shared"]
    assert fetch_filter.limit == 2
    # ...and the caller's base filter is never mutated.
    assert base.session_ids is None
    assert base.limit == 500

  def test_cli_base_trace_filter_bounds_and_unbounded_none(self):
    base = quality_report_module._cli_base_trace_filter(
        app_name="skill-evolution-lab",
        custom_labels={"run": "lab_1"},
        time_period="24h",
    )
    assert base.root_agent_name == "skill-evolution-lab"
    assert base.custom_labels == {"run": "lab_1"}
    assert base.start_time is not None

    assert (
        quality_report_module._cli_base_trace_filter(
            app_name=None, custom_labels=None, time_period="all"
        )
        is None
    )

  def test_fetch_session_traces_retains_only_report_attribution(
      self, monkeypatch
  ):
    alice = self._trace("alice", "v0")
    bob = self._trace("bob", "v1")
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses([alice])
    )
    captured = {}

    class _FakeClient:

      def __init__(self, **_kwargs):
        pass

      def list_traces(self, filter_criteria):
        captured["filter"] = filter_criteria
        # The foreign trace is deliberately first, matching the failure mode
        # where a newer same-session scope would otherwise fill the limit.
        return [bob, alice]

    monkeypatch.setattr(bigquery_agent_analytics, "Client", _FakeClient)
    monkeypatch.setattr(
        quality_report_module, "_import_render_timing_tree", lambda: True
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "project")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "dataset")

    fetched = quality_report_module._fetch_session_traces(
        ["shared"],
        max_sessions=1,
        max_traces=1,
        resolved_map=resolved,
    )

    assert captured["filter"].limit == 64
    assert list(fetched.values()) == [alice]

  def test_fetch_session_traces_expands_past_64_scope_candidates(
      self, monkeypatch
  ):
    traces = [self._trace("alice", f"v{i:02d}") for i in range(65)]
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses(traces)
    )
    requested_limits = []

    class _FakeClient:

      def __init__(self, **_kwargs):
        pass

      def list_traces(self, filter_criteria):
        requested_limits.append(filter_criteria.limit)
        return traces[: filter_criteria.limit]

    monkeypatch.setattr(bigquery_agent_analytics, "Client", _FakeClient)
    monkeypatch.setattr(
        quality_report_module, "_import_render_timing_tree", lambda: True
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "project")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "dataset")

    fetched = quality_report_module._fetch_session_traces(
        ["shared"],
        max_sessions=1,
        max_traces=1,
        resolved_map=resolved,
    )

    assert requested_limits == [64, 128]
    assert len(fetched) == 65

  def test_complete_report_listing_fails_instead_of_returning_capped_page(
      self, monkeypatch
  ):
    import pytest

    traces = [self._trace("alice", f"v{i:02d}") for i in range(64)]

    class _FakeClient:

      def list_traces(self, filter_criteria):
        return traces[: filter_criteria.limit]

    monkeypatch.setattr(
        quality_report_module, "_REPORT_TRACE_LIMIT_CEILING", 64
    )

    with pytest.raises(
        quality_report_module._ReportTracePopulationTruncatedError,
        match="no partial report",
    ):
      quality_report_module._list_complete_report_traces(
          _FakeClient(),
          bigquery_agent_analytics.TraceFilter(
              session_ids=["shared"],
              limit=64,
          ),
      )

  def test_fetch_session_traces_fails_closed_for_legacy_collision(
      self, monkeypatch, caplog
  ):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    resolved = quality_report_module._index_resolved_entries(
        [{"session_id": "shared", "question": "legacy"}]
    )

    class _FakeClient:

      def __init__(self, **_kwargs):
        pass

      def list_traces(self, filter_criteria):
        del filter_criteria
        return traces

    monkeypatch.setattr(bigquery_agent_analytics, "Client", _FakeClient)
    monkeypatch.setattr(
        quality_report_module, "_import_render_timing_tree", lambda: True
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "project")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "dataset")

    fetched = quality_report_module._fetch_session_traces(
        ["shared"],
        max_sessions=1,
        max_traces=1,
        resolved_map=resolved,
    )

    assert fetched == {}
    assert "legacy report context" in caplog.text

  def test_markdown_trajectory_skips_trace_outside_report_attribution(
      self, monkeypatch, caplog
  ):
    alice = self._trace("alice", "v0")
    bob = self._trace("bob", "v1")
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses([alice])
    )
    written = []
    monkeypatch.setattr(
        quality_report_module,
        "_render_trace",
        lambda _trace: "FOREIGN TRACE",
    )

    quality_report_module._md_write_trajectory_section(
        written.append,
        quality_report_module._index_traces([bob]),
        resolved,
    )

    rendered = "\n".join(written)
    assert "FOREIGN TRACE" not in rendered
    assert "trace outside the resolved report population" in caplog.text

  def test_unique_legacy_context_matches_scoped_trace_both_directions(self):
    trace = self._trace("alice", "v0")
    legacy_context = {
        "session_id": "shared",
        "question": "legacy question",
    }
    resolved = {"shared": legacy_context}
    trajectories = quality_report_module._index_traces([trace])

    assert (
        quality_report_module._trace_for_context(trajectories, legacy_context)
        is trace
    )
    assert (
        quality_report_module._resolved_context_for_trace(resolved, trace)
        is legacy_context
    )

  def test_json_output_correlates_colliding_scores_by_attribution(self):
    traces = [self._trace("alice", "v0"), self._trace("bob", "v1")]
    resolved = quality_report_module._index_resolved_entries(
        quality_report_module.resolve_trace_responses(traces)
    )
    scores = [
        CategoricalSessionResult(
            session_id="shared",
            identity=trace.identity,
            scope=trace.scope,
            context_applied=True,
            context_source=(CategoricalContextSource.GOLDEN_EXPECTED_ANSWER),
            execution_mode="ai_generate",
            details={
                "user_id": trace.identity.user_id,
                "root_agent_name": trace.identity.root_agent_name,
                "scope_signature": trace.scope.scope_signature,
            },
        )
        for trace in traces
    ]
    report = CategoricalEvaluationReport(
        dataset="test",
        total_sessions=2,
        session_results=scores,
    )

    output = quality_report_module._build_json_output(report, resolved)

    assert [row["user_id"] for row in output["sessions"]] == [
        "alice",
        "bob",
    ]
    assert [row["question"] for row in output["sessions"]] == [
        "question-v0",
        "question-v1",
    ]
    assert all(row["context_applied"] is True for row in output["sessions"])
    assert {row["context_source"] for row in output["sessions"]} == {
        "golden_expected_answer"
    }
    assert {row["execution_mode"] for row in output["sessions"]} == {
        "ai_generate"
    }
    suffix = quality_report_module._report_identity_suffix(
        resolved[next(iter(resolved))]
    )
    assert "user=" in suffix
    assert "scope=" in suffix
    coverage_suffix = quality_report_module._report_identity_suffix(
        {
            "scope_signature": None,
            "scope_coverage": tuple(
                trace.scope.scope_signature for trace in traces
            ),
        }
    )
    assert "scope_coverage=" in coverage_suffix
    assert traces[0].scope.scope_signature in coverage_suffix
    assert traces[1].scope.scope_signature in coverage_suffix

  def test_json_to_markdown_retains_colliding_identity_attribution(
      self, tmp_path, monkeypatch
  ):
    scopes = [
        TraceScope(custom_labels={"run": "v0"}),
        TraceScope(custom_labels={"run": "v1"}),
    ]
    sessions = [
        {
            "session_id": "shared",
            "user_id": user_id,
            "root_agent_name": "root",
            "scope_signature": scope.scope_signature,
            "question": f"question-{run}",
            "response": f"answer-{run}",
            "is_a2a": is_a2a,
            "metrics": {
                "response_usefulness": {
                    "category": "unhelpful",
                    "justification": f"reason-{run}",
                },
                "failure_attribution": {
                    "category": failure_class,
                    "justification": f"failure-{run}",
                },
            },
        }
        for user_id, run, scope, is_a2a, failure_class in zip(
            ("alice", "bob"),
            ("v0", "v1"),
            scopes,
            (True, False),
            ("knowledge_gap", "tool_gap"),
        )
    ]
    json_path = tmp_path / "collision.json"
    json_path.write_text(
        json.dumps({"sessions": sessions, "details": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "")
    monkeypatch.setattr(quality_report_module, "DATASET_ID", "local")

    quality_report_module._render_md_from_json(
        str(json_path), SimpleNamespace(model=None, samples=None)
    )
    markdown = json_path.with_suffix(".md").read_text(encoding="utf-8")

    assert "user=alice" in markdown
    assert "user=bob" in markdown
    assert scopes[0].scope_signature in markdown
    assert scopes[1].scope_signature in markdown
    assert "question-v0" in markdown
    assert "question-v1" in markdown
    assert markdown.count("[A2A]") == 1

    knowledge_gap = markdown.split(
        "### Knowledge Gaps (add a fact to existing data)", 1
    )[1].split("### Tool Gaps (build a new tool / data source)", 1)[0]
    tool_gap = markdown.split(
        "### Tool Gaps (build a new tool / data source)", 1
    )[1].split("## Category Distributions", 1)[0]
    assert "question-v0" in knowledge_gap
    assert "question-v1" not in knowledge_gap
    assert "question-v1" in tool_gap
    assert "question-v0" not in tool_gap


# ================================================================== #
# _is_single_word_routing                                             #
# ================================================================== #


class TestIsSingleWordRouting:

  def test_empty_string(self):
    assert _is_single_word_routing("") is True

  def test_none(self):
    assert _is_single_word_routing(None) is True

  def test_single_short_word(self):
    assert _is_single_word_routing("hello") is True

  def test_single_long_word(self):
    # >= 20 chars, single word
    assert _is_single_word_routing("a" * 20) is False

  def test_multi_word(self):
    assert _is_single_word_routing("hello world") is False

  def test_whitespace_only(self):
    assert _is_single_word_routing("   ") is True

  def test_short_word_with_whitespace(self):
    assert _is_single_word_routing("  hi  ") is True


# ================================================================== #
# _extract_a2a_text                                                    #
# ================================================================== #


class TestExtractA2AText:

  def test_artifacts(self):
    payload = {
        "artifacts": [{"parts": [{"kind": "text", "text": "Hello from A2A"}]}]
    }
    text, agent = _extract_a2a_text(payload)
    assert text == "Hello from A2A"
    assert agent is None

  def test_history_fallback(self):
    payload = {
        "history": [
            {
                "role": "agent",
                "parts": [{"kind": "text", "text": "History response"}],
            }
        ]
    }
    text, agent = _extract_a2a_text(payload)
    assert text == "History response"

  def test_metadata_agent_name(self):
    payload = {
        "artifacts": [{"parts": [{"kind": "text", "text": "resp"}]}],
        "metadata": {"adk_app_name": "my_agent"},
    }
    text, agent = _extract_a2a_text(payload)
    assert agent == "my_agent"

  def test_metadata_author_fallback(self):
    payload = {
        "artifacts": [{"parts": [{"kind": "text", "text": "resp"}]}],
        "metadata": {"adk_author": "author_agent"},
    }
    text, agent = _extract_a2a_text(payload)
    assert agent == "author_agent"

  def test_missing_fields(self):
    payload = {}
    text, agent = _extract_a2a_text(payload)
    assert text is None
    assert agent is None

  def test_non_dict_input(self):
    text, agent = _extract_a2a_text("raw string")
    assert text == "raw string"
    assert agent is None

  def test_none_input(self):
    text, agent = _extract_a2a_text(None)
    assert text is None
    assert agent is None

  def test_non_text_parts_skipped(self):
    payload = {"artifacts": [{"parts": [{"kind": "image", "data": "binary"}]}]}
    text, agent = _extract_a2a_text(payload)
    assert text is None

  def test_empty_text_parts_skipped(self):
    payload = {"artifacts": [{"parts": [{"kind": "text", "text": ""}]}]}
    text, agent = _extract_a2a_text(payload)
    assert text is None

  def test_multiple_artifacts_concatenated(self):
    payload = {
        "artifacts": [
            {"parts": [{"kind": "text", "text": "part1"}]},
            {"parts": [{"kind": "text", "text": "part2"}]},
        ]
    }
    text, agent = _extract_a2a_text(payload)
    assert text == "part1 part2"

  def test_user_history_skipped(self):
    payload = {
        "history": [
            {
                "role": "user",
                "parts": [{"kind": "text", "text": "user msg"}],
            },
            {
                "role": "agent",
                "parts": [{"kind": "text", "text": "agent msg"}],
            },
        ]
    }
    text, agent = _extract_a2a_text(payload)
    assert text == "agent msg"


# ================================================================== #
# _build_agent_stats                                                   #
# ================================================================== #


class TestBuildAgentStats:

  def test_mixed_categories(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", "meaningful")]),
        _FakeSession("s2", [_FakeMetric("response_usefulness", "unhelpful")]),
        _FakeSession("s3", [_FakeMetric("response_usefulness", "partial")]),
    ]
    report = _FakeReport(sessions)
    resolved = {
        "s1": {"answered_by": "agent_a"},
        "s2": {"answered_by": "agent_a"},
        "s3": {"answered_by": "agent_b"},
    }
    stats = _build_agent_stats(report, resolved)
    assert stats["agent_a"]["total"] == 2
    assert stats["agent_a"]["meaningful"] == 1
    assert stats["agent_a"]["unhelpful"] == 1
    assert stats["agent_b"]["partial"] == 1

  def test_unclassified(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", "weird_cat")]),
    ]
    report = _FakeReport(sessions)
    resolved = {"s1": {"answered_by": "agent_a"}}
    stats = _build_agent_stats(report, resolved)
    assert stats["agent_a"]["unclassified"] == 1

  def test_missing_usefulness_metric(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("task_grounding", "grounded")]),
    ]
    report = _FakeReport(sessions)
    resolved = {"s1": {"answered_by": "agent_a"}}
    stats = _build_agent_stats(report, resolved)
    assert stats["agent_a"]["unclassified"] == 1

  def test_a2a_count(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", "meaningful")]),
        _FakeSession("s2", [_FakeMetric("response_usefulness", "meaningful")]),
        _FakeSession("s3", [_FakeMetric("response_usefulness", "meaningful")]),
    ]
    report = _FakeReport(sessions)
    resolved = {
        "s1": {"answered_by": "agent_a", "is_a2a": True},
        "s2": {"answered_by": "agent_a", "is_a2a": False},
        "s3": {"answered_by": "agent_a", "is_a2a": True},
    }
    stats = _build_agent_stats(report, resolved)
    assert stats["agent_a"]["a2a_count"] == 2
    assert stats["agent_a"]["total"] == 3

  def test_empty_input(self):
    report = _FakeReport([])
    stats = _build_agent_stats(report, {})
    assert stats == {}

  def test_unknown_agent_fallback(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", "meaningful")]),
    ]
    report = _FakeReport(sessions)
    resolved = {}
    stats = _build_agent_stats(report, resolved)
    assert "unknown" in stats
    assert stats["unknown"]["total"] == 1


# ================================================================== #
# _group_by_category                                                   #
# ================================================================== #


class TestGroupByCategory:

  def test_basic_grouping(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", "meaningful")]),
        _FakeSession("s2", [_FakeMetric("response_usefulness", "unhelpful")]),
        _FakeSession("s3", [_FakeMetric("response_usefulness", "partial")]),
    ]
    report = _FakeReport(sessions)
    groups = _group_by_category(report)
    assert len(groups["meaningful"]) == 1
    assert len(groups["unhelpful"]) == 1
    assert len(groups["partial"]) == 1

  def test_unknown_category(self):
    sessions = [
        _FakeSession("s1", [_FakeMetric("response_usefulness", None)]),
    ]
    report = _FakeReport(sessions)
    groups = _group_by_category(report)
    assert len(groups.get("unknown", [])) == 1

  def test_empty_report(self):
    report = _FakeReport([])
    groups = _group_by_category(report)
    assert groups == {
        "unhelpful": [],
        "partial": [],
        "meaningful": [],
        "declined": [],
    }


# ================================================================== #
# get_user_input                                                       #
# ================================================================== #


class TestGetUserInput:

  def test_single_message(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "Hello"}),
        ]
    )
    assert get_user_input(trace) == "Hello"

  def test_multi_turn_returns_last(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "First question"}),
            _FakeSpan("LLM_RESPONSE", {"response": "Answer 1"}),
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "Follow-up question"}),
        ]
    )
    assert get_user_input(trace) == "Follow-up question"

  def test_text_summary_preferred(self):
    trace = _FakeTrace(
        [
            _FakeSpan(
                "USER_MESSAGE_RECEIVED",
                {"text_summary": "Summary", "text": "Full text"},
            ),
        ]
    )
    assert get_user_input(trace) == "Summary"

  def test_string_content(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "plain string"),
        ]
    )
    assert get_user_input(trace) == "plain string"

  def test_no_user_messages(self):
    trace = _FakeTrace(
        [
            _FakeSpan("LLM_RESPONSE", {"response": "something"}),
        ]
    )
    assert get_user_input(trace) == ""

  def test_empty_spans(self):
    trace = _FakeTrace([])
    assert get_user_input(trace) == ""

  def test_none_content_skipped(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", None),
        ]
    )
    assert get_user_input(trace) == ""

  @pytest.mark.parametrize(
      "content,expected",
      [
          pytest.param(None, "", id="none"),
          pytest.param(float("nan"), "", id="float-nan"),
          pytest.param(10**400, str(10**400), id="huge-int"),
          pytest.param("plain question", "plain question", id="plain-str"),
          pytest.param(
              MappingProxyType({"text": "mapped question"}),
              "mapped question",
              id="mapping-proxy",
          ),
          pytest.param(
              {"text_summary": {}, "text": "fallback question"},
              "fallback question",
              id="empty-dict-summary",
          ),
          pytest.param(
              {"text_summary": 0, "text": "fallback question"},
              "fallback question",
              id="zero-summary",
          ),
          pytest.param(
              {"text_summary": False, "text": "fallback question"},
              "fallback question",
              id="false-summary",
          ),
          pytest.param(
              {"text_summary": "", "text": "fallback question"},
              "fallback question",
              id="empty-str-summary",
          ),
          pytest.param(
              {"text_summary": frozenset(), "text": "fallback question"},
              "fallback question",
              id="empty-frozenset-summary",
          ),
          pytest.param(
              {"text_summary": bytearray(), "text": "fallback question"},
              "fallback question",
              id="empty-bytearray-summary",
          ),
          pytest.param(
              {"text_summary": deque(), "text": "fallback question"},
              "fallback question",
              id="empty-deque-summary",
          ),
          pytest.param(
              {"text_summary": range(0), "text": "fallback question"},
              "fallback question",
              id="empty-range-summary",
          ),
          pytest.param(
              {
                  "text_summary": MappingProxyType({}),
                  "text": "fallback question",
              },
              "fallback question",
              id="empty-mapping-proxy-summary",
          ),
          pytest.param(
              {"text_summary": Decimal(0), "text": "fallback question"},
              "fallback question",
              id="decimal-zero-summary",
          ),
          pytest.param(
              {"text_summary": 0j, "text": "fallback question"},
              "fallback question",
              id="complex-zero-summary",
          ),
          pytest.param(
              {"text_summary": Fraction(0), "text": "fallback question"},
              "fallback question",
              id="fraction-zero-summary",
          ),
      ],
  )
  def test_all_user_readers_share_pure_python_rules(self, content, expected):
    trace = _FakeTrace([_FakeSpan("USER_MESSAGE_RECEIVED", content)])

    assert _user_text(content) == expected
    assert get_user_input(trace) == expected
    assert _extract_conversation(trace) == (
        [{"role": "user", "text": expected}] if expected else []
    )

  @pytest.mark.parametrize(
      "values,is_empty",
      [
          pytest.param([], True, id="zero-size"),
          pytest.param(
              ["array question", "second value"],
              False,
              id="non-empty",
          ),
      ],
  )
  def test_all_user_readers_handle_numpy_arrays(self, values, is_empty):
    np = pytest.importorskip("numpy")
    content = np.array(values)
    expected = "" if is_empty else str(content)
    trace = _FakeTrace([_FakeSpan("USER_MESSAGE_RECEIVED", content)])

    assert _user_text(content) == expected
    assert get_user_input(trace) == expected
    assert _extract_conversation(trace) == (
        [] if is_empty else [{"role": "user", "text": expected}]
    )

  @pytest.mark.parametrize(
      "factory,expected",
      [
          pytest.param(lambda np: np.int64(0), "", id="int-zero"),
          pytest.param(lambda np: np.bool_(False), "", id="bool-false"),
          pytest.param(lambda np: np.float32("nan"), "", id="float-nan"),
          pytest.param(
              lambda np: np.datetime64("NaT", "ns"),
              "",
              id="datetime-nat",
          ),
          pytest.param(lambda np: np.str_(""), "", id="empty-str"),
      ],
  )
  def test_all_user_readers_normalize_numpy_scalars(self, factory, expected):
    np = pytest.importorskip("numpy")
    content = factory(np)
    trace = _FakeTrace([_FakeSpan("USER_MESSAGE_RECEIVED", content)])

    assert _user_text(content) == expected
    assert get_user_input(trace) == expected
    assert _extract_conversation(trace) == []

  @pytest.mark.parametrize("missing_name", ["NA", "NaT"], ids=str.lower)
  def test_all_user_readers_skip_pandas_missing_values(self, missing_name):
    pd = pytest.importorskip("pandas")
    content = getattr(pd, missing_name)
    trace = _FakeTrace([_FakeSpan("USER_MESSAGE_RECEIVED", content)])

    assert _user_text(content) == ""
    assert get_user_input(trace) == ""
    assert _extract_conversation(trace) == []

  def test_registered_mapping_without_get_resolves_opener(self):
    content = _RegisteredMapping({"text": "real opening question"})
    trace = SimpleNamespace(
        spans=[_FakeSpan("USER_MESSAGE_RECEIVED", content)],
        final_response="answer with words",
        total_latency_ms=None,
        session_id="registered-mapping",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    assert _user_text(content) == "real opening question"
    assert (
        quality_report_module.resolve_trace_responses([trace])[0][
            "first_question"
        ]
        == "real opening question"
    )

  def test_mapping_without_get_conversion_failure_is_empty(self):
    content = _FailingRegisteredMapping()

    assert _user_text(content) == ""
    assert _response_text(content) == ""

  @pytest.mark.parametrize(
      "factory",
      [
          pytest.param(lambda np: np.longdouble(0), id="longdouble-zero"),
          pytest.param(lambda np: np.clongdouble(0), id="clongdouble-zero"),
          pytest.param(lambda np: np.longdouble("nan"), id="longdouble-nan"),
      ],
  )
  def test_numpy_scalars_surviving_item_are_empty(self, factory):
    np = pytest.importorskip("numpy")
    value = factory(np)
    content = {"text_summary": value, "text": "fallback question"}

    assert _is_empty_text_value(value)
    assert _user_text(content) == "fallback question"

  def test_zero_numpy_timedelta_is_empty(self):
    np = pytest.importorskip("numpy")
    value = np.timedelta64(0, "D")

    assert value.item() == timedelta(0)
    assert _is_empty_text_value(value)

  def test_external_empty_ndarray_subclass_uses_size(self):
    np = pytest.importorskip("numpy")

    class ExternalArray(np.ndarray):
      pass

    value = np.empty((1, 0)).view(ExternalArray)

    assert _is_empty_text_value(value)

  @pytest.mark.parametrize(
      "factory",
      [
          pytest.param(lambda np: np.array(""), id="empty-string"),
          pytest.param(
              lambda np: np.array(None, dtype=object), id="none-object"
          ),
          pytest.param(lambda np: np.array(0), id="zero"),
          pytest.param(lambda np: np.array(float("nan")), id="nan"),
          pytest.param(lambda np: np.ma.masked, id="masked"),
      ],
  )
  def test_zero_dimensional_numpy_values_are_empty(self, factory):
    np = pytest.importorskip("numpy")

    assert _is_empty_text_value(factory(np))

  @pytest.mark.parametrize("value", [5, "masked text"])
  def test_zero_dimensional_masked_array_falls_through_to_text(self, value):
    np = pytest.importorskip("numpy")
    content = {
        "text_summary": np.ma.array(value, mask=True),
        "text": "fallback question",
    }

    assert _user_text(content) == "fallback question"

  def test_structured_masked_scalar_falls_through_without_raising(self):
    np = pytest.importorskip("numpy")
    value = np.ma.array(
        (1, 2),
        mask=(True, False),
        dtype=[("left", "i4"), ("right", "i4")],
    )

    assert not _is_empty_text_value(value)

  @pytest.mark.parametrize(
      "factory",
      [
          pytest.param(lambda np: complex("nan"), id="python-complex"),
          pytest.param(
              lambda np: np.complex128(complex("nan")), id="numpy-complex"
          ),
      ],
  )
  def test_complex_nan_is_empty(self, factory):
    np = pytest.importorskip("numpy")
    value = factory(np)
    content = {"text_summary": value, "text": "fallback question"}

    assert _is_empty_text_value(value)
    assert _user_text(content) == "fallback question"

  def test_decimal_nan_is_empty(self):
    assert _is_empty_text_value(Decimal("NaN"))


class TestResponseTextReaders:

  @pytest.mark.parametrize(
      "content,expected,agent",
      [
          pytest.param({"response": None}, "", "no_response", id="none"),
          pytest.param(
              {"response": float("nan")}, "", "no_response", id="float-nan"
          ),
          pytest.param(
              {"response": "plain response with words"},
              "plain response with words",
              "agent",
              id="plain-str",
          ),
          pytest.param(
              MappingProxyType({"response": "mapped response with words"}),
              "mapped response with words",
              "agent",
              id="mapping-proxy",
          ),
          pytest.param({"response": {}}, "", "no_response", id="empty-dict"),
          pytest.param({"response": 0}, "", "no_response", id="zero"),
          pytest.param({"response": False}, "", "no_response", id="false"),
          pytest.param({"response": ""}, "", "no_response", id="empty-str"),
      ],
  )
  def test_response_readers_share_pure_python_rules(
      self, content, expected, agent
  ):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == expected
    assert get_responding_agent(trace) == agent
    assert _extract_conversation(trace) == [
        {"role": "user", "text": "question with words"},
        *([{"role": "agent", "text": expected}] if expected else []),
    ]

  def test_non_string_mapping_response_is_stringified(self):
    content = {"response": ["answer", "with", "words"]}
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == str(content["response"])
    assert get_responding_agent(trace) == "agent"
    assert _extract_conversation(trace)[-1] == {
        "role": "agent",
        "text": str(content["response"]),
    }

  def test_structured_mapping_response_uses_compact_json(self):
    content = {"response": {"airport": "SFO", "terminals": 4}}
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    expected = '{"airport":"SFO","terminals":4}'
    assert _response_text(content) == expected
    assert _extract_conversation(trace)[-1] == {
        "role": "agent",
        "text": expected,
    }

  def test_structured_mapping_response_rejects_non_string_keys(self):
    content = {"response": {1: "one"}}

    assert _response_text(content) == ""

  def test_plain_string_content_keeps_per_reader_behavior(self):
    content = "plain response with words"
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == content
    assert get_responding_agent(trace) == "no_response"
    assert _extract_conversation(trace)[-1] == {
        "role": "agent",
        "text": content,
    }

  def test_registered_mapping_without_get_reads_response(self):
    content = _RegisteredMapping(
        {"response": "registered mapping response with words"}
    )
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == "registered mapping response with words"
    assert get_responding_agent(trace) == "agent"

  def test_protobuf_struct_mapping_without_get(self):
    struct_pb2 = pytest.importorskip("google.protobuf.struct_pb2")
    user_content = struct_pb2.Struct()
    user_content["text"] = "real opening question"
    response_content = struct_pb2.Struct()
    response_content["response"] = "protobuf response with words"
    trace = SimpleNamespace(
        spans=[
            _FakeSpan("USER_MESSAGE_RECEIVED", user_content),
            _FakeSpan("LLM_RESPONSE", response_content, agent="agent"),
        ],
        final_response="protobuf response with words",
        total_latency_ms=None,
        session_id="protobuf-struct",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])

    assert resolved[0]["first_question"] == "real opening question"
    assert _response_text(response_content) == "protobuf response with words"
    assert get_responding_agent(trace) == "agent"

  def test_agent_response_registered_mapping_prefers_text_summary(self):
    content = _RegisteredMapping(
        {
            "text_summary": "registered summary with words",
            "response": "fallback response with words",
        }
    )
    span = _FakeSpan("AGENT_RESPONSE", content, agent="agent")
    trace = _FakeTrace([span])

    assert quality_report_module._span_answer_text(span) == (
        "registered summary with words"
    )
    assert get_responding_agent(trace) == "agent"

  def test_agent_response_protobuf_struct_prefers_text_summary(self):
    struct_pb2 = pytest.importorskip("google.protobuf.struct_pb2")
    content = struct_pb2.Struct()
    content["text_summary"] = "protobuf summary with words"
    content["response"] = "fallback response with words"
    span = _FakeSpan("AGENT_RESPONSE", content, agent="agent")
    trace = _FakeTrace([span])

    assert quality_report_module._span_answer_text(span) == (
        "protobuf summary with words"
    )
    assert get_responding_agent(trace) == "agent"

  def test_empty_agent_response_summary_stays_empty(self):
    span = _FakeSpan("AGENT_RESPONSE", {"text_summary": ""}, agent="agent")
    span.attributes = _RegisteredMapping({"source_event_author": "agent"})

    assert quality_report_module._span_answer_text(span) == ""
    assert quality_report_module._span_response_agent(span) == "agent"

  @pytest.mark.parametrize(
      "content",
      [
          pytest.param({("tuple", "key"): "value"}, id="non-string-key"),
          pytest.param({1: "value"}, id="json-compatible-non-string-key"),
          pytest.param(_FailingIterationMapping(), id="custom-mapping"),
      ],
  )
  def test_structured_agent_answer_rejects_unsafe_mappings(self, content):
    span = _FakeSpan("AGENT_RESPONSE", content, agent="agent")

    assert quality_report_module._span_answer_text(span) == ""

  @pytest.mark.parametrize("source_author", ["   ", RuntimeError("broken")])
  def test_response_agent_ignores_unusable_source_author(self, source_author):
    class _SourceAuthorMapping(dict):

      def get(self, key, default=None):
        if isinstance(source_author, Exception):
          raise source_author
        return super().get(key, default)

    span = _FakeSpan("AGENT_RESPONSE", {}, agent="coordinator")
    span.attributes = _SourceAuthorMapping(
        {"source_event_author": source_author}
    )

    assert quality_report_module._span_response_agent(span) == "coordinator"

  def test_span_helpers_adapt_registered_attribute_mappings(self):
    attributes = _RegisteredMapping(
        {
            "adk": _RegisteredMapping(
                {
                    "parent_invocation_id": "root-inv",
                    "function_call_id": "call-1",
                }
            )
        }
    )
    child = _FakeConvSpan(
        "LLM_RESPONSE",
        {"response": "child response with words"},
        invocation_id="child-inv",
        attributes=attributes,
    )
    completed = _FakeConvSpan(
        "TOOL_COMPLETED",
        invocation_id="child-inv",
        attributes=attributes,
    )

    assert quality_report_module._span_parent_invocation(child) == "root-inv"
    assert quality_report_module._long_running_tool_id(completed) == "call-1"

  def test_response_readers_stringify_numpy_array_without_truth_test(self):
    np = pytest.importorskip("numpy")
    value = np.array(["array response", "second value"])
    content = {"response": value}
    expected = str(value)
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == expected
    assert get_responding_agent(trace) == "agent"
    assert _extract_conversation(trace)[-1]["text"] == expected

  @pytest.mark.parametrize("missing_name", ["NA", "NaT"], ids=str.lower)
  def test_response_readers_skip_pandas_missing_values(self, missing_name):
    pd = pytest.importorskip("pandas")
    content = {"response": getattr(pd, missing_name)}
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", "question with words"),
            _FakeSpan("LLM_RESPONSE", content, agent="agent"),
        ]
    )

    assert _response_text(content) == ""
    assert get_responding_agent(trace) == "no_response"
    assert _extract_conversation(trace) == [
        {"role": "user", "text": "question with words"}
    ]


def test_user_reader_consistency_including_judge_first_question():
  pd = pytest.importorskip("pandas")
  content = {"text_summary": pd.NA, "text": "fallback opening question"}
  trace = SimpleNamespace(
      spans=[
          _FakeSpan("USER_MESSAGE_RECEIVED", content),
          _FakeSpan("LLM_RESPONSE", {"response": "opening answer with words"}),
          _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "distinct follow-up"}),
          _FakeSpan(
              "LLM_RESPONSE", {"response": "follow-up answer with words"}
          ),
      ],
      final_response="follow-up answer with words",
      total_latency_ms=None,
      session_id="same-session",
      identity=None,
      scope=None,
      scope_coverage=None,
      start_time=None,
      tool_calls=[],
  )
  turns = _extract_conversation(trace)
  resolved = quality_report_module.resolve_trace_responses([trace])

  assert len(resolved) == 1
  assert resolved[0]["first_question"] == "fallback opening question"
  assert resolved[0]["question"] == "distinct follow-up"
  assert resolved[0]["conversation"] == turns
  assert turns == [
      {"role": "user", "text": "fallback opening question"},
      {"role": "agent", "text": "opening answer with words"},
      {"role": "user", "text": "distinct follow-up"},
      {"role": "agent", "text": "follow-up answer with words"},
  ]


def test_judge_first_question_skips_child_instruction_after_empty_opener():
  root_attributes = {"adk": {}}
  child_attributes = {"adk": {"parent_invocation_id": "root-inv"}}
  trace = SimpleNamespace(
      spans=[
          _FakeConvSpan(
              "USER_MESSAGE_RECEIVED",
              {},
              invocation_id="root-inv",
              attributes=root_attributes,
          ),
          _FakeConvSpan(
              "USER_MESSAGE_RECEIVED",
              {"text": "helper request: summarize"},
              invocation_id="child-inv",
              attributes=child_attributes,
          ),
          _FakeConvSpan(
              "USER_MESSAGE_RECEIVED",
              {"text": "What changed this week?"},
              invocation_id="root-inv",
              attributes=root_attributes,
          ),
          _FakeConvSpan(
              "LLM_RESPONSE",
              {"response": "Three incidents were resolved."},
              invocation_id="root-inv",
              attributes=root_attributes,
          ),
      ],
      final_response="Three incidents were resolved.",
      total_latency_ms=None,
      session_id="child-before-question",
      identity=None,
      scope=None,
      scope_coverage=None,
      start_time=None,
      tool_calls=[],
  )

  resolved = quality_report_module.resolve_trace_responses([trace])[0]

  assert get_user_input(trace) == "What changed this week?"
  assert resolved["first_question"] == "What changed this week?"


# ================================================================== #
# get_a2a_response                                                     #
# ================================================================== #


class TestGetA2AResponse:

  def test_dict_content(self):
    payload = {
        "artifacts": [{"parts": [{"kind": "text", "text": "A2A answer"}]}],
        "metadata": {"adk_app_name": "remote"},
    }
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", payload, agent="fallback_agent"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "A2A answer"
    assert agent == "remote"

  def test_null_content_returns_no_response(self):
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", None, agent="remote_agent"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "(no response)"
    assert agent == "remote_agent"

  def test_empty_dict_returns_no_response(self):
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", {}, agent="remote_agent"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "(no response)"
    assert agent == "remote_agent"

  def test_returns_last_a2a_interaction(self):
    payload1 = {
        "artifacts": [{"parts": [{"kind": "text", "text": "First"}]}],
    }
    payload2 = {
        "artifacts": [{"parts": [{"kind": "text", "text": "Second"}]}],
    }
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", payload1, agent="agent1"),
            _FakeSpan("A2A_INTERACTION", payload2, agent="agent2"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "Second"

  def test_late_older_invocation_does_not_replace_latest_turn(self):
    current = {"artifacts": [{"parts": [{"kind": "text", "text": "Current"}]}]}
    stale = {"artifacts": [{"parts": [{"kind": "text", "text": "Stale"}]}]}
    trace = _FakeTrace(
        [
            _FakeConvSpan(
                "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
            ),
            _FakeConvSpan(
                "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
            ),
            _FakeConvSpan("A2A_INTERACTION", current, invocation_id="b"),
            _FakeConvSpan("A2A_INTERACTION", stale, invocation_id="a"),
        ]
    )

    assert get_a2a_response(trace) == ("Current", "remote_agent")

  def test_no_a2a_interactions(self):
    trace = _FakeTrace(
        [
            _FakeSpan("LLM_RESPONSE", {"response": "hi"}),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text is None
    assert agent is None

  def test_string_content_json(self):
    import json

    payload = {
        "artifacts": [{"parts": [{"kind": "text", "text": "parsed"}]}],
        "metadata": {"adk_app_name": "json_agent"},
    }
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", json.dumps(payload), agent="fallback"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "parsed"
    assert agent == "json_agent"

  def test_invalid_json_string(self):
    trace = _FakeTrace(
        [
            _FakeSpan("A2A_INTERACTION", "not json", agent="agent"),
        ]
    )
    text, agent = get_a2a_response(trace)
    assert text == "(no response)"
    assert agent == "agent"


# ================================================================== #
# _build_scope_context                                                #
# ================================================================== #


class TestBuildScopeContext:

  def test_none_spec(self):
    assert _build_scope_context(None) == ""

  def test_empty_spec(self):
    assert _build_scope_context({}) == ""

  def test_scope_free_text(self):
    result = _build_scope_context({"scope": "Handles PTO and benefits only."})
    assert "Handles PTO and benefits only." in result
    assert "OUT OF SCOPE" in result
    assert "declined" in result

  def test_ground_truth_only(self):
    result = _build_scope_context({"ground_truth": "PTO is 20 days/year."})
    assert "GROUND TRUTH" in result
    assert "20 days/year" in result

  def test_scope_and_ground_truth(self):
    result = _build_scope_context(
        {
            "scope": "HR policy questions.",
            "ground_truth": "PTO is 20 days.",
        }
    )
    assert "HR policy questions." in result
    assert "PTO is 20 days." in result

  def test_no_relevant_fields(self):
    # A spec with only golden_qa contributes no scope/ground-truth context.
    assert _build_scope_context({"golden_qa": [{"question": "q"}]}) == ""


# ================================================================== #
# _inject_golden_summary                                              #
# ================================================================== #


class TestInjectGoldenSummary:

  def _report(self, sessions):
    return {"summary": {}, "sessions": sessions}

  def test_no_metadata_is_noop(self):
    report = self._report([{"session_id": "s1"}])
    _inject_golden_summary(report, None)
    assert "golden_eval_summary" not in report["summary"]

  def test_matched_meaningful_and_mismatch(self):
    sessions = [
        {
            "session_id": "s1",
            "question": "q1",
            "response": "good",
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
        {
            "session_id": "s2",
            "question": "q2",
            "response": "bad",
            "metrics": {"response_usefulness": {"category": "unhelpful"}},
        },
        {
            "session_id": "s3",
            "question": "q3",
            "response": "x",
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
    ]
    meta = {
        "s1": {
            "matched": True,
            "expected_answer": "a1",
            "topic": "pto",
            "similarity": 0.99,
        },
        "s2": {
            "matched": True,
            "expected_answer": "a2",
            "topic": "benefits",
            "similarity": 0.98,
        },
        "s3": {"matched": False, "similarity": 0.4},
    }
    report = self._report(sessions)
    _inject_golden_summary(report, meta)
    gs = report["summary"]["golden_eval_summary"]
    assert gs["matched"] == 2
    assert gs["matched_meaningful"] == 1
    assert gs["matched_unhelpful"] == 1
    assert gs["unmatched"] == 1
    assert len(gs["mismatches"]) == 1
    assert gs["mismatches"][0]["question"] == "q2"
    # Per-session golden_eval is attached.
    assert sessions[0]["golden_eval"]["matched"] is True
    assert sessions[2]["golden_eval"]["matched"] is False

  def test_declined_counts_as_meaningful(self):
    sessions = [
        {
            "session_id": "s1",
            "question": "q",
            "response": "decline",
            "metrics": {"response_usefulness": {"category": "declined"}},
        },
    ]
    meta = {
        "s1": {
            "matched": True,
            "expected_answer": "",
            "topic": "out_of_scope",
            "similarity": 0.99,
        }
    }
    report = self._report(sessions)
    _inject_golden_summary(report, meta)
    gs = report["summary"]["golden_eval_summary"]
    assert gs["matched_meaningful"] == 1
    assert gs["matched_unhelpful"] == 0

  def test_unattributed_collision_does_not_use_legacy_golden_metadata(self):
    sessions = [
        {
            "session_id": "shared",
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
        {
            "session_id": "shared",
            "metrics": {"response_usefulness": {"category": "unhelpful"}},
        },
    ]
    report = self._report(sessions)

    _inject_golden_summary(
        report,
        {
            "shared": {
                "matched": True,
                "expected_answer": "must not attach",
                "similarity": 1.0,
            }
        },
    )

    assert [session["golden_eval"] for session in sessions] == [None, None]
    assert report["summary"]["golden_eval_summary"]["total_sessions"] == 0

  def test_attributed_row_does_not_use_legacy_golden_metadata(self):
    scope = TraceScope(custom_labels={"run": "v0"})
    sessions = [
        {
            "session_id": "shared",
            "user_id": "alice",
            "root_agent_name": "root",
            "experiment_id": None,
            "custom_labels": {"run": "v0"},
            "scope_signature": scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        }
    ]
    report = self._report(sessions)

    _inject_golden_summary(
        report,
        {
            "shared": {
                "matched": True,
                "expected_answer": "must not attach",
                "similarity": 1.0,
            }
        },
    )

    assert sessions[0]["golden_eval"] is None
    assert report["summary"]["golden_eval_summary"]["total_sessions"] == 0

  def test_colliding_session_ids_receive_their_exact_golden_match(self):
    alice_scope = TraceScope(custom_labels={"run": "v0"})
    bob_scope = TraceScope(custom_labels={"run": "v1"})
    alice = ResolvedTraceSelector(
        identity=TraceIdentity("shared", "alice", "root"),
        scope=alice_scope,
    )
    bob = ResolvedTraceSelector(
        identity=TraceIdentity("shared", "bob", "root"),
        scope=bob_scope,
    )
    sessions = [
        {
            "session_id": "shared",
            "user_id": "alice",
            "root_agent_name": "root",
            "experiment_id": None,
            "custom_labels": {"run": "v0"},
            "scope_signature": alice_scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
        {
            "session_id": "shared",
            "user_id": "bob",
            "root_agent_name": "root",
            "experiment_id": None,
            "custom_labels": {"run": "v1"},
            "scope_signature": bob_scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "unhelpful"}},
        },
    ]
    report = self._report(sessions)

    _inject_golden_summary(
        report,
        {
            alice: {
                "matched": True,
                "expected_answer": "alice answer",
                "topic": "alice",
                "similarity": 1.0,
            },
            bob: {
                "matched": True,
                "expected_answer": "bob answer",
                "topic": "bob",
                "similarity": 1.0,
            },
        },
    )

    assert sessions[0]["golden_eval"]["expected_answer"] == "alice answer"
    assert sessions[1]["golden_eval"]["expected_answer"] == "bob answer"
    assert report["summary"]["golden_eval_summary"]["matched"] == 2

  def test_nullable_identity_dimensions_receive_exact_golden_match(self):
    anonymous_scope = TraceScope(custom_labels={"run": "anonymous"})
    named_scope = TraceScope(custom_labels={"run": "named"})
    anonymous = ResolvedTraceSelector(
        identity=TraceIdentity("shared", None, None),
        scope=anonymous_scope,
    )
    named = ResolvedTraceSelector(
        identity=TraceIdentity("shared", "alice", "root"),
        scope=named_scope,
    )
    sessions = [
        {
            "session_id": "shared",
            "user_id": None,
            "root_agent_name": None,
            "experiment_id": None,
            "custom_labels": {"run": "anonymous"},
            "scope_signature": anonymous_scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
        {
            "session_id": "shared",
            "user_id": "alice",
            "root_agent_name": "root",
            "experiment_id": None,
            "custom_labels": {"run": "named"},
            "scope_signature": named_scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        },
    ]
    report = self._report(sessions)

    _inject_golden_summary(
        report,
        {
            anonymous: {
                "matched": True,
                "expected_answer": "anonymous answer",
                "similarity": 1.0,
            },
            named: {
                "matched": True,
                "expected_answer": "named answer",
                "similarity": 1.0,
            },
        },
    )

    assert sessions[0]["golden_eval"]["expected_answer"] == "anonymous answer"
    assert sessions[1]["golden_eval"]["expected_answer"] == "named answer"
    assert report["summary"]["golden_eval_summary"]["matched"] == 2

  @pytest.mark.parametrize("invalid_labels", [False, 0])
  def test_invalid_falsy_labels_do_not_rebuild_exact_selector(
      self, invalid_labels
  ):
    scope = TraceScope()
    selector = ResolvedTraceSelector(
        identity=TraceIdentity("shared", None, None),
        scope=scope,
    )
    sessions = [
        {
            "session_id": "shared",
            "user_id": None,
            "root_agent_name": None,
            "experiment_id": None,
            "custom_labels": invalid_labels,
            "scope_signature": scope.scope_signature,
            "metrics": {"response_usefulness": {"category": "meaningful"}},
        }
    ]
    report = self._report(sessions)

    _inject_golden_summary(
        report,
        {
            selector: {
                "matched": True,
                "expected_answer": "must not attach",
                "similarity": 1.0,
            }
        },
    )

    assert sessions[0]["golden_eval"] is None
    assert report["summary"]["golden_eval_summary"]["total_sessions"] == 0


# ================================================================== #
# _failure_class / _classify_failures                                 #
# ================================================================== #


class TestFailureClass:

  def test_not_a_failure(self):
    assert _failure_class("meaningful", "proper", "correct") is None
    assert _failure_class("declined", "no_tool_needed", "correct") is None

  def test_knowledge_gap(self):
    # Looked it up, didn't fabricate, still couldn't answer -> missing fact.
    assert _failure_class("unhelpful", "proper", "correct") == "knowledge_gap"
    assert (
        _failure_class("unhelpful", "proper", "mostly_correct")
        == "knowledge_gap"
    )

  def test_skill_gap_no_tool(self):
    # Didn't even look up -> skill-fixable.
    assert _failure_class("unhelpful", "none", "correct") == "skill_gap"

  def test_skill_gap_hallucinated(self):
    # Used tool but fabricated -> skill-fixable (should have declined).
    assert _failure_class("unhelpful", "proper", "incorrect") == "skill_gap"

  def test_judge_attribution_wins(self):
    # The judge's failure_attribution overrides the deterministic heuristic.
    assert (
        _failure_class("unhelpful", "proper", "correct", "tool_gap")
        == "tool_gap"
    )
    assert (
        _failure_class("unhelpful", "none", "correct", "knowledge_gap")
        == "knowledge_gap"
    )

  def test_judge_not_a_failure_falls_back(self):
    # An unexpected attribution falls back to the deterministic split.
    assert (
        _failure_class("unhelpful", "proper", "correct", "not_a_failure")
        == "knowledge_gap"
    )


class TestClassifyFailures:

  def _session(self, sid, use, tool, corr, question="q"):
    return {
        "session_id": sid,
        "question": question,
        "metrics": {
            "response_usefulness": {"category": use},
            "tool_usage": {"category": tool},
            "correctness": {"category": corr},
        },
    }

  def test_split_and_addressable_rate(self):
    report = {
        "summary": {"total_sessions": 4, "meaningful": 2, "declined": 0},
        "sessions": [
            self._session("s1", "meaningful", "proper", "correct"),
            self._session("s2", "meaningful", "proper", "correct"),
            self._session(
                "s3", "unhelpful", "proper", "correct", "orthodontia?"
            ),
            self._session("s4", "unhelpful", "none", "correct"),
        ],
    }
    _classify_failures(report)
    s = report["summary"]
    assert s["knowledge_gap"] == 1
    assert s["skill_gap"] == 1
    # 2 meaningful / (4 - 1 knowledge gap) = 66.7%
    assert s["addressable_meaningful_rate"] == 66.7
    assert s["knowledge_gap_questions"] == ["orthodontia?"]
    # Per-session tags applied.
    by_id = {
        x["session_id"]: x.get("failure_class") for x in report["sessions"]
    }
    assert by_id["s3"] == "knowledge_gap"
    assert by_id["s4"] == "skill_gap"
    assert by_id["s1"] is None

  def test_no_failures(self):
    report = {
        "summary": {"total_sessions": 1, "meaningful": 1, "declined": 0},
        "sessions": [self._session("s1", "meaningful", "proper", "correct")],
    }
    _classify_failures(report)
    assert report["summary"]["knowledge_gap"] == 0
    assert report["summary"]["skill_gap"] == 0
    assert report["summary"]["tool_gap"] == 0
    assert report["summary"]["addressable_meaningful_rate"] == 100.0

  def test_tool_gap_via_judge(self):
    # With failure_attribution present, tool gaps are excluded from addressable.
    sess = self._session("s1", "unhelpful", "none", "correct", "tuition?")
    sess["metrics"]["failure_attribution"] = {"category": "tool_gap"}
    report = {
        "summary": {"total_sessions": 2, "meaningful": 1, "declined": 0},
        "sessions": [
            self._session("s0", "meaningful", "proper", "correct"),
            sess,
        ],
    }
    _classify_failures(report)
    s = report["summary"]
    assert s["tool_gap"] == 1
    assert s["skill_gap"] == 0
    assert s["tool_gap_questions"] == ["tuition?"]
    # 1 meaningful / (2 - 1 tool gap) = 100%
    assert s["addressable_meaningful_rate"] == 100.0


# ================================================================== #
# _load_eval_spec                                                     #
# ================================================================== #


class TestLoadEvalSpec:

  def setup_method(self):
    _EVAL_SPEC_CACHE.clear()

  def teardown_method(self):
    _EVAL_SPEC_CACHE.clear()

  def test_explicit_path(self):
    import json as _json

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False
    ) as f:
      _json.dump({"scope": "HR only"}, f)
      path = f.name
    try:
      result = _load_eval_spec(path)
      assert result == {"scope": "HR only"}
    finally:
      os.unlink(path)

  def test_none_string_disables(self):
    assert _load_eval_spec("none") is None

  def test_missing_explicit_path_raises(self):
    import pytest

    with pytest.raises(FileNotFoundError):
      _load_eval_spec("/nonexistent/eval_spec.json")

  def test_cache_hit(self):
    import json as _json

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False
    ) as f:
      _json.dump({"cached": True}, f)
      path = f.name
    try:
      first = _load_eval_spec(path)
      second = _load_eval_spec(path)
      assert first is second
    finally:
      os.unlink(path)

  def test_cache_isolates_paths(self):
    import json as _json

    paths = []
    for content in [{"a": 1}, {"b": 2}]:
      with tempfile.NamedTemporaryFile(
          mode="w", suffix=".json", delete=False
      ) as f:
        _json.dump(content, f)
        paths.append(f.name)
    try:
      c1 = _load_eval_spec(paths[0])
      c2 = _load_eval_spec(paths[1])
      assert c1 != c2
      assert c1 == {"a": 1}
      assert c2 == {"b": 2}
    finally:
      for p in paths:
        os.unlink(p)

  def test_auto_discover_returns_none_or_dict(self):
    # With no eval_spec.json in known locations, returns None; otherwise dict.
    result = _load_eval_spec(None)
    assert result is None or isinstance(result, dict)


# ================================================================== #
# _count_trace_metrics                                                #
# ================================================================== #


class TestCountTraceMetrics:

  def test_counts_user_messages_and_tools(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "Q1"}),
            _FakeSpan("LLM_RESPONSE", {"response": "A1"}),
            _FakeSpan("TOOL_COMPLETED", {"tool": "search"}),
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "Q2"}),
            _FakeSpan("TOOL_COMPLETED", {"tool": "lookup"}),
        ]
    )
    user_turns, tool_calls = _count_trace_metrics(trace)
    assert user_turns == 2
    assert tool_calls == 2

  def test_empty_trace(self):
    trace = _FakeTrace([])
    user_turns, tool_calls = _count_trace_metrics(trace)
    assert user_turns == 0
    assert tool_calls == 0

  def test_single_turn_no_tools(self):
    trace = _FakeTrace(
        [
            _FakeSpan("USER_MESSAGE_RECEIVED", {"text": "Q"}),
            _FakeSpan("LLM_RESPONSE", {"response": "A"}),
        ]
    )
    user_turns, tool_calls = _count_trace_metrics(trace)
    assert user_turns == 1
    assert tool_calls == 0

  def test_tool_starting_not_counted(self):
    trace = _FakeTrace(
        [
            _FakeSpan("TOOL_STARTING", {"tool": "search"}),
            _FakeSpan("TOOL_COMPLETED", {"tool": "search"}),
        ]
    )
    _, tool_calls = _count_trace_metrics(trace)
    assert tool_calls == 1

  def test_tool_error_counted(self):
    trace = _FakeTrace(
        [
            _FakeSpan("TOOL_STARTING", {"tool": "search"}),
            _FakeSpan("TOOL_ERROR", {"error": "timeout"}),
            _FakeSpan("TOOL_STARTING", {"tool": "lookup"}),
            _FakeSpan("TOOL_COMPLETED", {"tool": "lookup"}),
        ]
    )
    _, tool_calls = _count_trace_metrics(trace)
    assert tool_calls == 2


# ================================================================== #
# _compute_dimension_averages                                         #
# ================================================================== #


class TestComputeDimensionAverages:

  def test_basic_averages(self):
    sessions = [
        _FakeSession(
            "s1",
            [
                _FakeMetric("correctness", "correct"),
                _FakeMetric("tool_usage", "proper"),
                _FakeMetric("specificity", "specific"),
                _FakeMetric("scope_compliance", "compliant"),
                _FakeMetric("first_time_right", "correct"),
            ],
        ),
        _FakeSession(
            "s2",
            [
                _FakeMetric("correctness", "incorrect"),
                _FakeMetric("tool_usage", "none"),
                _FakeMetric("specificity", "vague"),
                _FakeMetric("scope_compliance", "non_compliant"),
                _FakeMetric("first_time_right", "correction_needed"),
            ],
        ),
    ]
    report = _FakeReport(sessions)
    avgs = _compute_dimension_averages(report)
    assert avgs["correctness"] == 1.0  # (2+0)/2
    assert avgs["tool_usage"] == 1.0
    assert avgs["specificity"] == 1.0
    assert avgs["scope_compliance"] == 1.0
    assert avgs["first_time_right"] == 1.0

  def test_all_perfect(self):
    sessions = [
        _FakeSession(
            "s1",
            [
                _FakeMetric("correctness", "correct"),
                _FakeMetric("specificity", "specific"),
            ],
        ),
    ]
    report = _FakeReport(sessions)
    avgs = _compute_dimension_averages(report)
    assert avgs["correctness"] == 2.0
    assert avgs["specificity"] == 2.0

  def test_empty_report(self):
    report = _FakeReport([])
    avgs = _compute_dimension_averages(report)
    assert all(v == 0 for v in avgs.values())

  def test_missing_dimensions(self):
    sessions = [
        _FakeSession(
            "s1",
            [_FakeMetric("response_usefulness", "meaningful")],
        ),
    ]
    report = _FakeReport(sessions)
    avgs = _compute_dimension_averages(report)
    # Non-dimension metrics should not contribute
    assert avgs["correctness"] == 0

  def test_parse_error_skipped(self):
    sessions = [
        _FakeSession(
            "s1",
            [
                _FakeMetric("correctness", "correct"),
                _FakeMetric("correctness", "incorrect", parse_error=True),
            ],
        ),
    ]
    report = _FakeReport(sessions)
    avgs = _compute_dimension_averages(report)
    assert avgs["correctness"] == 2.0

  def test_unknown_category_skipped(self):
    sessions = [
        _FakeSession(
            "s1",
            [
                _FakeMetric("correctness", "correct"),
                _FakeMetric("correctness", "bogus_value"),
            ],
        ),
    ]
    report = _FakeReport(sessions)
    avgs = _compute_dimension_averages(report)
    assert avgs["correctness"] == 2.0

  def test_tool_usage_no_tool_needed_scores_full(self):
    # A correct decline / direct answer where no tool was needed must score 2
    # on tool_usage, not be penalised as a Tool Usage failure (PR #174 P1).
    sessions = [
        _FakeSession("s1", [_FakeMetric("tool_usage", "no_tool_needed")]),
    ]
    avgs = _compute_dimension_averages(_FakeReport(sessions))
    assert avgs["tool_usage"] == 2.0

  def test_tool_usage_no_tool_needed_does_not_drag_average(self):
    # Mixed batch: one proper tool use, one no-tool-needed decline. Both are
    # correct outcomes, so the Tool Usage average must stay at 2.0.
    sessions = [
        _FakeSession("s1", [_FakeMetric("tool_usage", "proper")]),
        _FakeSession("s2", [_FakeMetric("tool_usage", "no_tool_needed")]),
    ]
    avgs = _compute_dimension_averages(_FakeReport(sessions))
    assert avgs["tool_usage"] == 2.0


# ================================================================== #
# _has_dimension_data                                                 #
# ================================================================== #


class TestHasDimensionData:

  def test_unscored_dimensions_are_not_data(self):
    # --dimensions primary scores no dimension metrics → all-zero averages.
    # These must not be treated as real "everything failed" data.
    avgs = _compute_dimension_averages(
        _FakeReport(
            [
                _FakeSession(
                    "s1", [_FakeMetric("response_usefulness", "meaningful")]
                )
            ]
        )
    )
    assert avgs == {d: 0 for d in avgs}
    assert _has_dimension_data(avgs) is False

  def test_scored_dimensions_are_data(self):
    avgs = _compute_dimension_averages(
        _FakeReport([_FakeSession("s1", [_FakeMetric("tool_usage", "proper")])])
    )
    assert _has_dimension_data(avgs) is True

  def test_empty_dict(self):
    assert _has_dimension_data({}) is False


# ================================================================== #
# _compute_multiturn_stats                                            #
# ================================================================== #


class TestComputeMultiturnStats:

  def test_basic_stats(self):
    resolved = {
        "s1": {"user_turns": 3, "tool_calls": 2},
        "s2": {"user_turns": 1, "tool_calls": 4},
    }
    stats = _compute_multiturn_stats(resolved)
    assert stats["avg_user_turns"] == 2.0
    assert stats["avg_tool_calls"] == 3.0
    assert stats["multi_turn_sessions"] == 1

  def test_empty_map(self):
    result = _compute_multiturn_stats({})
    assert result == {
        "avg_user_turns": 0,
        "avg_tool_calls": 0,
        "multi_turn_sessions": 0,
    }

  def test_all_single_turn(self):
    resolved = {
        "s1": {"user_turns": 1, "tool_calls": 0},
        "s2": {"user_turns": 1, "tool_calls": 1},
    }
    stats = _compute_multiturn_stats(resolved)
    assert stats["avg_user_turns"] == 1.0
    assert stats["multi_turn_sessions"] == 0

  def test_missing_keys_default_zero(self):
    resolved = {"s1": {}, "s2": {"user_turns": 2}}
    stats = _compute_multiturn_stats(resolved)
    assert stats["avg_user_turns"] == 1.0  # (0+2)/2

  def test_corrections_stats_present_for_multiturn(self):
    resolved = {
        "s1": {
            "user_turns": 3,
            "tool_calls": 2,
            "corrections": 1,
            "verifications": 0,
        },
        "s2": {
            "user_turns": 1,
            "tool_calls": 1,
            "corrections": 0,
            "verifications": 0,
        },
    }
    stats = _compute_multiturn_stats(resolved)
    assert stats["multi_turn_sessions"] == 1
    assert "correction_rate" in stats
    assert "verification_rate" in stats
    assert stats["correction_rate"] == 50.0  # 1 of 2 sessions
    assert stats["avg_corrections"] == 0.5  # 1 total / 2 sessions

  def test_corrections_stats_absent_when_all_single_turn(self):
    resolved = {
        "s1": {
            "user_turns": 1,
            "tool_calls": 0,
            "corrections": 0,
            "verifications": 0,
        },
    }
    stats = _compute_multiturn_stats(resolved)
    assert stats["multi_turn_sessions"] == 0
    assert "correction_rate" not in stats


# ---------------------------------------------------------------------------
# _extract_conversation
# ---------------------------------------------------------------------------


class _FakeConvSpan:
  """Minimal span stub for conversation extraction tests."""

  def __init__(
      self,
      event_type,
      content=None,
      agent=None,
      content_parts=None,
      invocation_id=None,
      attributes=None,
      span_id=None,
  ):
    self.event_type = event_type
    self.content = content
    self.agent = agent
    self.content_parts = content_parts or []
    self.invocation_id = invocation_id
    self.attributes = attributes or {}
    self.span_id = span_id


class TestExtractConversation:

  @staticmethod
  def _sdk_trace(session_id, now, spans):
    return Trace(
        trace_id=f"trace-{session_id}",
        session_id=session_id,
        user_id="user",
        identity=TraceIdentity(
            session_id=session_id,
            user_id="user",
            root_agent_name="root",
        ),
        scope=TraceScope(),
        spans=spans,
        start_time=now,
        end_time=now,
    )

  @staticmethod
  def _resolved_trace(session_id, spans, final_response):
    trace = SimpleNamespace(
        spans=spans,
        final_response=final_response,
        total_latency_ms=None,
        session_id=session_id,
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )
    return quality_report_module.resolve_trace_responses([trace])[0]

  def test_single_turn(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Hello"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "call:transfer_to_agent"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Hi there! How can I help?"}
        ),
    ]
    trace = type("T", (), {"spans": spans})()
    conv = _extract_conversation(trace)
    assert len(conv) == 2
    assert conv[0] == {"role": "user", "text": "Hello"}
    assert conv[1]["role"] == "agent"
    assert "Hi there" in conv[1]["text"]

  def test_late_older_invocation_cannot_answer_latest_prompt(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Old late answer."}, invocation_id="a"
        ),
        _FakeConvSpan("LLM_ERROR", {}, invocation_id="b"),
    ]

    resolved = self._resolved_trace("overlap-no-answer", spans, None)

    assert resolved["question"] == "Q2"
    assert resolved["response"] == ""
    assert resolved["answered_by"] == "no_response"

  def test_latest_prompt_answer_survives_late_older_invocation(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Five returns."}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Old late answer."}, invocation_id="a"
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="b"),
    ]

    resolved = self._resolved_trace("overlap-answer", spans, "Five returns.")

    assert resolved["question"] == "Q2"
    assert resolved["response"] == "Five returns."

  def test_completion_call_after_answer_is_skipped(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Finish"}),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {"response": "Root answer."},
            attributes={"adk": {}},
        ),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {"response": "call: exit_loop"},
            attributes={"adk": {}},
        ),
    ]

    resolved = self._resolved_trace("completion-call", spans, "Root answer.")

    assert resolved["response"] == "Root answer."

  def test_unique_per_row_invocation_ids_do_not_filter_turn_answer(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Question"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Full answer."}, invocation_id="b"
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Question"},
        {"role": "agent", "text": "Full answer."},
    ]

  def test_unknown_invocation_id_does_not_filter_turn_answer(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Question"}, invocation_id="a"
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Full answer."}),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a"),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans))[-1] == {
        "role": "agent",
        "text": "Full answer.",
    }

  def test_late_recovery_uses_last_answer_and_scans_past_calls(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer two."}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Early answer one."}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "call: lookup"}, invocation_id="a"
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a"),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Final answer one."}, invocation_id="a"
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Final answer one."},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer two."},
    ]

  def test_late_scan_does_not_replace_answer_with_idless_later_turn(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer 1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Answer 2"}),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer 1"},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer 2"},
    ]

  def test_late_scan_keeps_untagged_first_answer_with_partial_ids(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="u1"
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Answer 1"}),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="u2"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer 2"}, invocation_id="u2"
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer 1"},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer 2"},
    ]

  def test_late_scan_does_not_borrow_answer_from_prompted_invocation(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="inv1"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="inv2"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer 2"}, invocation_id="inv2"
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer 2"},
    ]

  def test_adk_late_idless_answer_does_not_replace_first_answer(self):
    adk = {"adk": {}}
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q1"},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Answer 1"},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2"},
            invocation_id="b",
            attributes=adk,
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Answer 2"}, attributes=adk),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer 1"},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer 2"},
    ]

  def test_late_model_answer_matches_main_window_after_completion(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer 1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer 2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {"response": "Late completion 1"},
            invocation_id="a",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unconfirmed trailing text."},
            invocation_id="a",
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Unconfirmed trailing text."},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer 2"},
    ]

  def test_late_completion_supplies_answer_without_model_response(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {"response": "Answer 1"},
            invocation_id="a",
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer 1"},
        {"role": "user", "text": "Q2"},
    ]

  def test_non_adk_older_prompt_id_cannot_answer_latest_prompt(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "How many Monday orders?"},
            invocation_id="monday",
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "How many Tuesday orders?"},
            invocation_id="tuesday",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Twelve Monday orders shipped."},
            invocation_id="monday",
        ),
    ]

    resolved = self._resolved_trace("non-adk-overlap", spans, None)

    assert resolved["question"] == "How many Tuesday orders?"
    assert resolved["response"] == ""
    assert resolved["conversation"] == [
        {"role": "user", "text": "How many Monday orders?"},
        {"role": "agent", "text": "Twelve Monday orders shipped."},
        {"role": "user", "text": "How many Tuesday orders?"},
    ]

  def test_non_adk_older_prompt_id_cannot_supply_latest_a2a_answer(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Monday?"}, invocation_id="m"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Tuesday?"}, invocation_id="t"
        ),
        _FakeConvSpan(
            "A2A_INTERACTION", "Remote Monday answer.", invocation_id="m"
        ),
    ]

    assert get_a2a_response(SimpleNamespace(spans=spans)) == (None, None)

  def test_closed_pause_does_not_dedupe_later_hitl_request(self):
    pause = _FakeConvSpan(
        "TOOL_PAUSED",
        {"tool": "delete_report"},
        attributes={
            "adk": {
                "function_call_id": "c1",
                "source_event_id": "e1",
                "pause_kind": "hitl_confirmation",
            }
        },
    )
    completion = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST_COMPLETED",
        {"tool": "delete_report"},
        attributes={"adk": {"function_call_id": "c1", "source_event_id": "e2"}},
    )
    request = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST",
        {"tool": "delete_report"},
        attributes={"adk": {"function_call_id": "c2"}},
    )
    spans = [pause, completion, request]

    assert not quality_report_module._has_matching_tool_pause(
        spans,
        0,
        len(spans),
        frozenset(range(len(spans))),
        request,
        request_index=2,
    )

  @pytest.mark.parametrize("adk", [False, True])
  @pytest.mark.parametrize(
      "initial_text",
      [
          "Partial: about ten orders so far.",
          "Checking the forecast now.",
          "Let me look that up. | call: search",
      ],
  )
  def test_base_13_late_model_answer_replaces_initial_text(
      self, adk, initial_text
  ):
    attributes = {"adk": {}} if adk else None
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q1 count orders"},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": initial_text},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2 weather"},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Sunny today in Paris."},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Final: twelve orders total."},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {},
            invocation_id="a",
            attributes=attributes,
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1 count orders"},
        {"role": "agent", "text": "Final: twelve orders total."},
        {"role": "user", "text": "Q2 weather"},
        {"role": "agent", "text": "Sunny today in Paris."},
    ]

  def test_base_14_late_scan_stops_at_same_invocation_user_boundary(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Delete A"},
            invocation_id="a",
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2 here"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "B answer text."}, invocation_id="b"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="a"),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Resumed text here."},
            invocation_id="a",
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Delete A"},
        {"role": "user", "text": "Q2 here"},
        {"role": "agent", "text": "B answer text."},
    ]

  def test_base_15_completion_before_pause_does_not_close_pause(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete the report please"}
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST",
            {"tool": "delete_report"},
            attributes={
                "adk": {"function_call_id": "confirm", "source_event_id": "e1"}
            },
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "delete_report"},
            attributes={"adk": {"function_call_id": "orig"}},
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={
                "adk": {
                    "function_call_id": "orig",
                    "source_event_id": "e1",
                    "pause_kind": "hitl_confirmation",
                }
            },
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "delete_report"},
            attributes={"adk": {"function_call_id": "orig"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "The report was deleted now."}
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Some trailing stray text here."}
        ),
    ]

    resolved = self._resolved_trace("base-15", spans, None)

    assert resolved["response"] == "The report was deleted now."
    assert resolved["conversation"][-1] == {
        "role": "agent",
        "text": "The report was deleted now.",
    }

  @pytest.mark.parametrize(
      ("pause_id", "early_completion_id"),
      [(None, "other"), ("c1", None)],
  )
  def test_base_16_pause_close_requires_compatible_ids(
      self, pause_id, early_completion_id
  ):
    pause_metadata = {"pause_kind": "hitl_confirmation"}
    if pause_id is not None:
      pause_metadata["function_call_id"] = pause_id
    completion_metadata = {}
    if early_completion_id is not None:
      completion_metadata["function_call_id"] = early_completion_id
    request_metadata = {}
    if pause_id is not None:
      request_metadata["function_call_id"] = "confirm"
    final_completion_metadata = {}
    if pause_id is not None:
      final_completion_metadata["function_call_id"] = pause_id
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete the report please"}
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={"adk": pause_metadata},
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "delete_report"},
            attributes={"adk": completion_metadata},
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST",
            {"tool": "delete_report"},
            attributes={"adk": request_metadata},
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "delete_report"},
            attributes={"adk": final_completion_metadata},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "The report was deleted now."}
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Some trailing stray text here."}
        ),
    ]

    resolved = self._resolved_trace("base-16", spans, None)

    assert resolved["response"] == "The report was deleted now."
    assert resolved["conversation"][-1] == {
        "role": "agent",
        "text": "The report was deleted now.",
    }

  @pytest.mark.parametrize("with_completion", [False, True])
  def test_base_17_idless_prompt_accepts_tagged_answer(self, with_completion):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1 first"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer one here."}, invocation_id="a"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q2 second"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer two here."}, invocation_id="a"
        ),
    ]
    if with_completion:
      spans.append(_FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a"))

    resolved = self._resolved_trace("base-17", spans, None)

    assert resolved["question"] == "Q2 second"
    assert resolved["response"] == "Answer two here."
    assert resolved["conversation"][-1] == {
        "role": "agent",
        "text": "Answer two here.",
    }

  @pytest.mark.parametrize("adk", [False, True])
  @pytest.mark.parametrize("complete_second_turn", [False, True])
  def test_base_18_empty_resume_invocation_owns_its_late_answer(
      self, adk, complete_second_turn
  ):
    attributes = {"adk": {}} if adk else None
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Delete A"},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {},
            invocation_id="r",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2 here"},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "B answer text."},
            invocation_id="b",
            attributes=attributes,
        ),
    ]
    if complete_second_turn:
      spans.append(
          _FakeConvSpan(
              "AGENT_COMPLETED",
              {},
              invocation_id="b",
              attributes=attributes,
          )
      )
    spans.extend(
        [
            _FakeConvSpan(
                "LLM_RESPONSE",
                {"response": "Report A deleted now."},
                invocation_id="r",
                attributes=attributes,
            ),
            _FakeConvSpan(
                "AGENT_COMPLETED",
                {},
                invocation_id="r",
                attributes=attributes,
            ),
        ]
    )

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Delete A"},
        {"role": "agent", "text": "Report A deleted now."},
        {"role": "user", "text": "Q2 here"},
        {"role": "agent", "text": "B answer text."},
    ]
    resolved = self._resolved_trace("base-18", spans, None)
    assert resolved["response"] == "B answer text."
    assert resolved["conversation"][-1] == {
        "role": "agent",
        "text": "B answer text.",
    }

  def test_base_18_resume_answer_does_not_answer_unanswered_later_prompt(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete A"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="a",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="r"),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2 here"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Report A deleted now."},
            invocation_id="r",
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="r"),
    ]

    resolved = self._resolved_trace("base-18-unanswered", spans, None)

    assert resolved["response"] == ""
    assert resolved["conversation"] == [
        {"role": "user", "text": "Delete A"},
        {"role": "agent", "text": "Report A deleted now."},
        {"role": "user", "text": "Q2 here"},
    ]

  @pytest.mark.parametrize(
      "completion_type",
      [
          "TOOL_COMPLETED",
          "TOOL_ERROR",
          "HITL_CREDENTIAL_REQUEST_COMPLETED",
      ],
  )
  def test_base_19_pause_close_replays_main_loop_rules(self, completion_type):
    pause = _FakeConvSpan(
        "TOOL_PAUSED",
        {"tool": "delete_report"},
        attributes={"adk": {"pause_kind": "hitl_confirmation"}},
    )
    completion = _FakeConvSpan(
        completion_type,
        {"tool": "delete_report"},
    )
    request = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST", {"tool": "delete_report"}
    )
    spans = [pause, completion, request]
    indices = frozenset(range(len(spans)))

    assert quality_report_module._has_matching_tool_pause(
        spans,
        0,
        len(spans),
        indices,
        request,
        request_index=2,
        kept_indices=indices,
    )

  @pytest.mark.parametrize("adk", [False, True])
  def test_base_20_latest_wrapped_response_is_unwrapped(self, adk):
    attributes = {"adk": {}} if adk else None
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q1 first"},
            invocation_id="a" if adk else None,
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Answer one here.'"},
            invocation_id="a" if adk else None,
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2 second"},
            invocation_id="b" if adk else None,
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Answer two here.'"},
            invocation_id="b" if adk else None,
            attributes=attributes,
        ),
    ]

    resolved = self._resolved_trace("base-20", spans, None)

    assert resolved["response"] == "Answer two here."

  def test_base_21_latest_call_only_turn_has_no_response(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q1 first"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Answer one here."}),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q2 second"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Let me look that up.' | call: search"},
        ),
    ]

    resolved = self._resolved_trace("base-21", spans, None)

    assert resolved["response"] == ""
    assert resolved["answered_by"] == "no_response"

  @pytest.mark.parametrize("adk", [False, True])
  def test_base_22_older_resume_cannot_answer_latest_prompt(self, adk):
    attributes = {"adk": {}} if adk else None
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Ask remote please"},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {},
            invocation_id="r",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2 here please"},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "A2A_INTERACTION",
            "Remote A result.",
            invocation_id="r",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "call: lookup"},
            invocation_id="b",
            attributes=attributes,
        ),
    ]

    resolved = self._resolved_trace("base-22", spans, None)

    assert resolved["response"] == ""
    assert resolved["answered_by"] == "no_response"

  def test_base_23_pause_replay_keeps_second_identical_pause_open(self):
    pauses = [
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": "hitl_confirmation"}},
        )
        for _ in range(2)
    ]
    completion = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST_COMPLETED", {"tool": "delete_report"}
    )
    request = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST", {"tool": "delete_report"}
    )
    spans = [*pauses, completion, request]
    indices = frozenset(range(len(spans)))

    assert quality_report_module._has_matching_tool_pause(
        spans,
        0,
        len(spans),
        indices,
        request,
        request_index=3,
        kept_indices=indices,
    )

  @pytest.mark.parametrize("adk", [False, True])
  def test_base_24_late_call_allows_completed_answer(self, adk):
    attributes = {"adk": {}} if adk else None
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q1 first one"},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Partial a answer here."},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2 second one"},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Answer for b here."},
            invocation_id="b",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "call: tool"},
            invocation_id="a",
            attributes=attributes,
        ),
        _FakeConvSpan(
            "AGENT_COMPLETED",
            {"response": "Final a done."},
            invocation_id="a",
            attributes=attributes,
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1 first one"},
        {"role": "agent", "text": "Final a done."},
        {"role": "user", "text": "Q2 second one"},
        {"role": "agent", "text": "Answer for b here."},
    ]

  @pytest.mark.parametrize("first_completed", [False, True])
  @pytest.mark.parametrize("second_completed", [False, True])
  def test_fix_f_completed_first_turn_stops_at_next_visible_prompt(
      self, first_completed, second_completed
  ):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1 first"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer one here."}, invocation_id="a"
        ),
    ]
    if first_completed:
      spans.append(_FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a"))
    spans.extend(
        [
            _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q2 second"}),
            _FakeConvSpan(
                "LLM_RESPONSE",
                {"response": "Answer two here."},
                invocation_id="a",
            ),
        ]
    )
    if second_completed:
      spans.append(_FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a"))

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1 first"},
        {"role": "agent", "text": "Answer one here."},
        {"role": "user", "text": "Q2 second"},
        {"role": "agent", "text": "Answer two here."},
    ]

  def test_older_same_id_resume_updates_only_its_pending_turn(self):
    adk = {"adk": {}}
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Delete report A"},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            invocation_id="a",
            attributes={
                "adk": {
                    "function_call_id": "f1",
                    "pause_kind": "hitl_confirmation",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "How many Tuesday orders?"},
            invocation_id="b",
            attributes=adk,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Five Tuesday orders."},
            invocation_id="b",
            attributes=adk,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {}, invocation_id="a", attributes=adk
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "delete_report"},
            invocation_id="a",
            attributes={"adk": {"function_call_id": "f1"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="a", attributes=adk),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Delete report A"},
        {"role": "agent", "text": "The report was deleted."},
        {"role": "user", "text": "How many Tuesday orders?"},
        {"role": "agent", "text": "Five Tuesday orders."},
    ]

  def test_older_same_id_incomplete_resume_is_dropped(self):
    adk = {"adk": {}}
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Delete A"},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Deleted A already."},
            invocation_id="a",
            attributes=adk,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Q2"},
            invocation_id="b",
            attributes=adk,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "B answer."},
            invocation_id="b",
            attributes=adk,
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {}, invocation_id="a", attributes=adk
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Resumed text."},
            invocation_id="a",
            attributes=adk,
        ),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Delete A"},
        {"role": "agent", "text": "Deleted A already."},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "B answer."},
    ]

  def test_idless_empty_resume_does_not_revive_progress(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Delete"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Still waiting for approval."}
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan("AGENT_COMPLETED", {}),
    ]

    resolved = self._resolved_trace("idless-empty-resume", spans, None)

    assert resolved["response"] == ""
    assert resolved["answered_by"] == "no_response"

  def test_empty_resume_model_answer_replaces_progress(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete"}, invocation_id="first"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="first",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="resume"),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            invocation_id="resume",
        ),
    ]

    resolved = self._resolved_trace("empty-resume-answer", spans, None)

    assert resolved["response"] == "The report was deleted."

  def test_no_prompt_resume_answer_is_included(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete"}, invocation_id="first"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="first",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            invocation_id="resume",
        ),
    ]

    resolved = self._resolved_trace("no-prompt-resume", spans, None)

    assert resolved["response"] == "The report was deleted."

  def test_no_prompt_multirow_resume_answer_is_included(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Delete"}, invocation_id="first"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            invocation_id="first",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            invocation_id="resume",
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="resume"),
    ]

    resolved = self._resolved_trace("no-prompt-multirow-resume", spans, None)

    assert resolved["response"] == "The report was deleted."

  def test_no_prompt_resume_only_continues_latest_preceding_turn(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q1"}, invocation_id="a"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer one."}, invocation_id="a"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "Q2"}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer two."}, invocation_id="b"
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Answer two resumed."},
            invocation_id="resume",
        ),
        _FakeConvSpan("AGENT_COMPLETED", {}, invocation_id="resume"),
    ]

    assert _extract_conversation(SimpleNamespace(spans=spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer one."},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "Answer two resumed."},
    ]

  @pytest.mark.parametrize("request_first", [True, False])
  def test_hitl_pause_deduplication_is_symmetric(self, request_first):
    request = _FakeConvSpan(
        "HITL_CONFIRMATION_REQUEST", {"tool": "delete_report"}
    )
    pause = _FakeConvSpan(
        "TOOL_PAUSED",
        {"tool": "delete_report"},
        attributes={"adk": {"pause_kind": "hitl_confirmation"}},
    )
    request.source_event_id = pause.source_event_id = "event-1"
    request.timestamp = pause.timestamp = datetime.now(tz=timezone.utc)
    spans = [request, pause] if request_first else [pause, request]

    assert quality_report_module._has_matching_tool_pause(
        spans, 0, len(spans), frozenset(range(len(spans))), request
    )

  def test_parent_completion_id_does_not_close_nameless_child_pause(self):
    paused = [(None, "reports_agent", None, True, "tool")]

    quality_report_module._pop_compatible_pause(
        paused,
        "parent-call",
        "reports_agent",
        "tool",
        parent_origin=True,
    )

    assert paused == [(None, "reports_agent", None, True, "tool")]

  def test_model_turn_parser_none_uses_visible_text(self, monkeypatch):
    monkeypatch.setattr(
        quality_report_module, "_parse_model_turn", lambda text: None
    )

    assert quality_report_module._model_turn_kind("None") == "answer"
    assert quality_report_module._model_turn_kind("  ") == "empty"

  def test_multi_turn(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "What is PTO?"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "call:policy_agent"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "20 days per year."}),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Are you sure?"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Yes, verified."}),
    ]
    trace = type("T", (), {"spans": spans})()
    conv = _extract_conversation(trace)
    assert len(conv) == 4
    assert conv[0]["text"] == "What is PTO?"
    assert conv[1]["text"] == "20 days per year."
    assert conv[2]["text"] == "Are you sure?"
    assert conv[3]["text"] == "Yes, verified."

  def test_usage_only_llm_row_does_not_replace_agent_answer(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "What changed?"}),
        _FakeConvSpan(
            "AGENT_RESPONSE",
            {"text_summary": "The report was updated."},
            agent="reports",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"usage": {"prompt": 12, "completion": 0}},
            agent="root",
        ),
    ]

    assert _extract_conversation(_FakeTrace(spans)) == [
        {"role": "user", "text": "What changed?"},
        {"role": "agent", "text": "The report was updated."},
    ]

  def test_empty_agent_row_does_not_replace_prior_answer(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "What changed?"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was updated."},
            agent="reports",
        ),
        _FakeConvSpan("AGENT_RESPONSE", {}, agent="root"),
    ]

    assert _extract_conversation(_FakeTrace(spans)) == [
        {"role": "user", "text": "What changed?"},
        {"role": "agent", "text": "The report was updated."},
    ]

  def test_empty_middle_prompt_keeps_first_turn_answer(self):
    pd = pytest.importorskip("pandas")
    rows = pd.DataFrame(
        [
            {
                "event_type": "USER_MESSAGE_RECEIVED",
                "content": {"text": "First question"},
            },
            {
                "event_type": "LLM_RESPONSE",
                "content": {"response": "First answer"},
            },
            {"event_type": "USER_MESSAGE_RECEIVED", "content": {}},
            {
                "event_type": "LLM_RESPONSE",
                "content": {"response": "Middle answer"},
            },
            {
                "event_type": "USER_MESSAGE_RECEIVED",
                "content": {"text": "Last question"},
            },
            {
                "event_type": "LLM_RESPONSE",
                "content": {"response": "Last answer"},
            },
        ]
    ).to_dict("records")
    trace = _FakeTrace([Span.from_bigquery_row(row) for row in rows])

    conversation = _extract_conversation(trace)

    assert conversation == [
        {"role": "user", "text": "First question"},
        {"role": "agent", "text": "First answer"},
        {"role": "user", "text": "Last question"},
        {"role": "agent", "text": "Last answer"},
    ]

  def test_empty_retry_boundary_attaches_answer_to_unanswered_user(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q1"}),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "Answer one"}),
    ]

    assert _extract_conversation(_FakeTrace(spans)) == [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer one"},
    ]

  def test_empty_final_prompt_attaches_only_to_unanswered_user(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q1"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Answer one"}, agent="agent"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Q2"}),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "final answer"}, agent="agent"
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="final answer",
        total_latency_ms=None,
        session_id="empty-final-prompt",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    conversation = [
        {"role": "user", "text": "Q1"},
        {"role": "agent", "text": "Answer one"},
        {"role": "user", "text": "Q2"},
        {"role": "agent", "text": "final answer"},
    ]
    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert _extract_conversation(trace) == conversation
    assert resolved["conversation"] == conversation
    assert resolved["question"] == "Q2"
    assert resolved["response"] == "final answer"

  def test_empty_final_prompt_drops_reply_from_summary_too(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Days left?"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Ten days left."},
            agent="policy_agent",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Please upload the file."},
            agent="upload_agent",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Please upload the file.",
        total_latency_ms=None,
        session_id="dropped-final-turn",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert resolved["conversation"] == [
        {"role": "user", "text": "Days left?"},
        {"role": "agent", "text": "Ten days left."},
    ]
    assert resolved["response"] == "Ten days left."
    assert resolved["answered_by"] == "policy_agent"

  def test_attachment_only_user_turn_keeps_final_summary(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Summarize the attached report"},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Please upload the report first."},
            agent="agent_a",
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text_summary": ""},
            content_parts=[
                ContentPart(
                    mime_type="application/pdf",
                    uri="gs://bucket/report.pdf",
                )
            ],
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report shows revenue grew 8%."},
            agent="agent_b",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="The report shows revenue grew 8%.",
        total_latency_ms=None,
        session_id="attachment-only-turn",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]
    extraction = _extract_conversation(trace, with_details=True)

    assert not extraction.dropped_trailing
    assert resolved["response"] == "The report shows revenue grew 8%."
    assert resolved["answered_by"] == "agent_b"
    assert resolved["conversation"] == [
        {"role": "user", "text": "Summarize the attached report"},
        {"role": "agent", "text": "Please upload the report first."},
        {
            "role": "user",
            "text": "[application/pdf] gs://bucket/report.pdf",
        },
        {
            "role": "agent",
            "text": "The report shows revenue grew 8%.",
        },
    ]

  @pytest.mark.parametrize("uri_field", ["uri", "object_ref"])
  @pytest.mark.parametrize(
      "uri",
      [
          "https://example.invalid/a.pdf?X-Goog-Signature=MARKER",
          "https://example.invalid/MARKER.pdf",
          "custom://private/a.pdf?X-Goog-Signature=MARKER",
          "custom://private/MARKER.pdf",
          "gs://private/a.pdf?X-Goog-Signature=MARKER",
          "gs://private/a.pdf#X-Goog-Signature=MARKER",
      ],
  )
  def test_external_attachment_uri_never_reaches_report_sinks(
      self, uri_field, uri, monkeypatch
  ):
    marker = "MARKER"
    part_args = {
        "mime_type": "application/pdf",
        "uri": None,
        "object_ref": None,
    }
    if uri_field == "uri":
      part_args["uri"] = uri
    else:
      part_args["object_ref"] = SimpleNamespace(uri=uri)
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Summarize it"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Please attach it."}, agent="root"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {},
            content_parts=[SimpleNamespace(text=None, **part_args)],
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Summary ready."}, agent="reports"
        ),
    ]
    resolved = self._resolved_trace(
        f"external-attachment-{uri_field}-{uri[:4]}",
        spans,
        "Summary ready.",
    )
    conversation = resolved["conversation"]

    markdown = []
    quality_report_module._md_write_conversation(markdown.append, conversation)

    metric = SimpleNamespace(
        metric_name="response_usefulness",
        category="meaningful",
        justification="",
        parse_error=False,
    )
    score = _FakeSession(resolved["session_id"], [metric])
    report = SimpleNamespace(
        session_results=[score],
        total_sessions=1,
        category_distributions={},
        details={},
    )
    output = quality_report_module._build_json_output(
        report, {resolved["session_id"]: resolved}
    )

    from google import genai

    captured = {}

    class _Models:

      def generate_content(self, **kwargs):
        captured["prompt"] = kwargs["contents"]
        return SimpleNamespace(text='{"corrections": 0, "verifications": 0}')

    monkeypatch.setattr(
        genai, "Client", lambda: SimpleNamespace(models=_Models())
    )
    quality_report_module._infer_corrections(conversation, "model")

    assert conversation[2]["text"] == "[application/pdf attachment]"
    assert marker not in "\n".join(markdown)
    assert marker not in json.dumps(output)
    assert marker not in captured["prompt"]

  def test_source_event_author_gets_answer_attribution(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "What is covered?"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Dental and vision."},
            agent="benefits",
        ),
        _FakeConvSpan(
            "AGENT_RESPONSE",
            {"text_summary": "Dental and vision."},
            agent="root",
            attributes=_RegisteredMapping({"source_event_author": "benefits"}),
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "forwarded-specialist-answer", spans, "Unrelated reply."
    )

    assert get_responding_agent(SimpleNamespace(spans=spans[:3])) == "benefits"
    assert resolved["response"] == "Dental and vision."
    assert resolved["answered_by"] == "benefits"

  def test_empty_retry_completes_pending_tool_call(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "How many tickets are open?"}
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Let me check.' | call: lookup"},
            agent="root",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Twelve tickets are open."},
            agent="support",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Twelve tickets are open.",
        total_latency_ms=None,
        session_id="pending-tool-retry",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]
    extraction = _extract_conversation(trace, with_details=True)

    assert not extraction.dropped_trailing
    assert resolved["response"] == "Twelve tickets are open."
    assert resolved["answered_by"] == "support"
    assert resolved["conversation"] == [
        {"role": "user", "text": "How many tickets are open?"},
        {"role": "agent", "text": "Twelve tickets are open."},
    ]

  def test_empty_retry_ignores_child_reply_for_parent_pending_state(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    child_attributes = {"adk": {"parent_invocation_id": "root-inv"}}
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "call: counter"},
            span_id="call",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="counter",
            timestamp=now,
            content={"response": "Raw count is 15."},
            span_id="child",
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
    ]
    trace = self._sdk_trace("delegated-pending", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert trace.final_response == "Twelve tickets are open."
    assert resolved["response"] == trace.final_response
    assert resolved["answered_by"] == "support"

  def test_empty_retry_keeps_paused_tool_pending_until_completion(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    tool_attributes = {
        "adk": {"function_call_id": "ticket-count", "pause_kind": "tool"}
    }
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "Let me check."},
            span_id="progress",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_PAUSED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "args": {}},
            span_id="pause",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "result": 12},
            span_id="complete",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
    ]
    trace = self._sdk_trace("paused-pending", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert trace.final_response == "Twelve tickets are open."
    assert resolved["response"] == trace.final_response
    assert resolved["answered_by"] == "support"

  def test_empty_retries_keep_paused_tool_pending_across_intervals(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    tool_attributes = {
        "adk": {"function_call_id": "ticket-count", "pause_kind": "tool"}
    }
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "call: ticket_count"},
            span_id="call",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_PAUSED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "args": {}},
            span_id="pause",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="first-retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "Still working."},
            span_id="still-working",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="second-retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "result": 12},
            span_id="complete",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
    ]
    trace = self._sdk_trace("paused-across-retries", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert trace.final_response == "Twelve tickets are open."
    assert resolved["response"] == trace.final_response
    assert resolved["answered_by"] == "support"

  def test_progress_before_completion_stays_pending(self):
    tool_attributes = {
        "adk": {"function_call_id": "ticket-count", "pause_kind": "tool"}
    }
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "How many tickets are open?"},
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            attributes=tool_attributes,
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still working."},
            agent="root",
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            attributes=tool_attributes,
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Twelve tickets are open."},
            agent="support",
        ),
    ]

    resolved = self._resolved_trace(
        "progress-before-completion", spans, "Twelve tickets are open."
    )

    assert resolved["response"] == "Twelve tickets are open."
    assert resolved["answered_by"] == "support"

  @pytest.mark.parametrize(
      "case,spans,final_response,expected_response,expected_agent",
      [
          pytest.param(
              "hitl",
              [
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED", {"text": "Delete the file"}
                  ),
                  _FakeConvSpan(
                      "TOOL_PAUSED",
                      attributes={
                          "adk": {
                              "function_call_id": "confirm-1",
                              "pause_kind": "hitl_confirmation",
                          }
                      },
                  ),
                  _FakeConvSpan("HITL_CONFIRMATION_REQUEST_COMPLETED"),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Deleted report.pdf."},
                      agent="files_agent",
                  ),
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED",
                      {"text": "How many files are left?"},
                  ),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Three files are left."},
                      agent="files_agent",
                  ),
                  _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Anything else?"},
                      agent="greeter",
                  ),
              ],
              "Anything else?",
              "Three files are left.",
              "files_agent",
              id="hitl-pause",
          ),
          pytest.param(
              "abandoned",
              [
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED", {"text": "Upload this file"}
                  ),
                  _FakeConvSpan(
                      "TOOL_PAUSED",
                      attributes={"adk": {"function_call_id": "fc-1"}},
                  ),
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED",
                      {"text": "Never mind, how many tickets?"},
                  ),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Twelve tickets are open."},
                      agent="support",
                  ),
                  _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Please upload a file."},
                      agent="upload",
                  ),
              ],
              "Please upload a file.",
              "Twelve tickets are open.",
              "support",
              id="abandoned-pause",
          ),
          pytest.param(
              "idless-completion",
              [
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED", {"text": "Check ticket 42"}
                  ),
                  _FakeConvSpan(
                      "TOOL_PAUSED",
                      attributes={"adk": {"function_call_id": "fc-1"}},
                  ),
                  _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
                  _FakeConvSpan(
                      "TOOL_COMPLETED",
                      attributes={"adk": {"pause_kind": "tool"}},
                  ),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Ticket 42 is open."},
                      agent="support",
                  ),
                  _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Anything else?"},
                      agent="greeter",
                  ),
              ],
              "Anything else?",
              "Ticket 42 is open.",
              "support",
              id="idless-completion",
          ),
          pytest.param(
              "tool-error",
              [
                  _FakeConvSpan(
                      "USER_MESSAGE_RECEIVED", {"text": "Run the job"}
                  ),
                  _FakeConvSpan(
                      "TOOL_PAUSED",
                      attributes={"adk": {"function_call_id": "fc-2"}},
                  ),
                  _FakeConvSpan(
                      "TOOL_ERROR",
                      attributes={"adk": {"function_call_id": "fc-2"}},
                  ),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "The job failed."},
                      agent="runner",
                  ),
                  _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
                  _FakeConvSpan(
                      "LLM_RESPONSE",
                      {"response": "Spurious trailing reply."},
                      agent="greeter",
                  ),
              ],
              "Spurious trailing reply.",
              "The job failed.",
              "runner",
              id="tool-error",
          ),
      ],
  )
  def test_unfinished_pause_does_not_poison_later_answers(
      self,
      case,
      spans,
      final_response,
      expected_response,
      expected_agent,
  ):
    resolved = self._resolved_trace(case, spans, final_response)

    assert resolved["response"] == expected_response
    assert resolved["answered_by"] == expected_agent

  @pytest.mark.parametrize("ordinary_event", ["TOOL_COMPLETED", "TOOL_ERROR"])
  def test_ordinary_tool_result_does_not_complete_parent_pause(
      self, ordinary_event
  ):
    pause_attributes = {
        "adk": {"function_call_id": "export-1", "pause_kind": "tool"}
    }
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Export the report"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            attributes=pause_attributes,
        ),
        _FakeConvSpan("TOOL_STARTING", {"tool": "export_report"}),
        _FakeConvSpan(
            ordinary_event,
            {"tool": "export_report"},
            attributes={"adk": {}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The export is still running."},
            agent="root",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            attributes=pause_attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Your export is ready."},
            agent="reports",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
        ),
    ]

    resolved = self._resolved_trace(
        f"ordinary-{ordinary_event}", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "Your export is ready."
    assert resolved["answered_by"] == "reports"

  def test_hitl_control_resume_replaces_waiting_reply(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Reserve the table"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "reserve_table"},
            attributes={
                "adk": {
                    "function_call_id": "confirm-1",
                    "pause_kind": "hitl_confirmation",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Waiting for your approval."},
            agent="root",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "reserve_table", "result": {"confirmed": True}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Your reservation is confirmed."},
            agent="reservations",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
        ),
    ]

    resolved = self._resolved_trace(
        "hitl-control-resume", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "Your reservation is confirmed."
    assert resolved["answered_by"] == "reservations"

  def test_hitl_completion_honors_explicit_ids(self):
    def pause(call_id):
      return _FakeConvSpan(
          "TOOL_PAUSED",
          {"tool": "approve"},
          attributes={
              "adk": {
                  "function_call_id": call_id,
                  "pause_kind": "hitl_confirmation",
              }
          },
      )

    def complete(call_id):
      return _FakeConvSpan(
          "HITL_CONFIRMATION_REQUEST_COMPLETED",
          {"tool": "approve"},
          attributes={"adk": {"function_call_id": call_id}},
      )

    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Approve both"}),
        pause("approval-a"),
        pause("approval-b"),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        complete("approval-b"),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "B approved."}, agent="approvals"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        complete("approval-a"),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Both approved."}, agent="approvals"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "explicit-hitl-ids", spans, "Unrelated reply."
    )

    assert resolved["response"] == "Both approved."

  def test_nullable_hitl_tool_name_does_not_raise_without_pause(self):
    pd = pytest.importorskip("pandas")
    now = datetime.now(tz=timezone.utc)
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent=None,
            timestamp=now,
            content={"text": "Status?"},
            span_id="user",
        ),
        Span(
            event_type="HITL_CONFIRMATION_REQUEST_COMPLETED",
            agent=None,
            timestamp=now,
            content={"tool": pd.NA},
            span_id="approval",
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent=None,
            timestamp=now,
            content={},
            span_id="resume",
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "Request approved."},
            span_id="answer",
        ),
    ]
    resolved = self._resolved_trace(
        "nullable-hitl-tool", spans, "Request approved."
    )

    assert resolved["response"] == "Request approved."

  def test_hitl_completion_does_not_clear_tool_pause(self):
    tool_attributes = {
        "adk": {"function_call_id": "export-1", "pause_kind": "tool"}
    }
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Export the report"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            attributes=tool_attributes,
        ),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "export_report", "result": {"confirmed": True}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The export is still running."},
            agent="root",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            attributes=tool_attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Your export is ready."},
            agent="reports",
        ),
    ]

    resolved = self._resolved_trace(
        "unrelated-hitl-completion", spans, "Your export is ready."
    )

    assert resolved["response"] == "Your export is ready."

  def test_concurrent_idless_pauses_resume_one_at_a_time(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run both jobs"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "build_index"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The export is ready."},
            agent="reports",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "build_index"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Both jobs are ready."},
            agent="jobs",
        ),
    ]

    resolved = self._resolved_trace(
        "concurrent-idless", spans, "Both jobs are ready."
    )

    assert resolved["response"] == "Both jobs are ready."
    assert resolved["answered_by"] == "jobs"

  def test_same_named_idless_pauses_resume_first_match(self):
    def pause():
      return _FakeConvSpan(
          "TOOL_PAUSED",
          {"tool": "run_job"},
          attributes={"adk": {"pause_kind": "tool"}},
      )

    def complete():
      return _FakeConvSpan(
          "TOOL_COMPLETED",
          {"tool": "run_job"},
          attributes={"adk": {"pause_kind": "tool"}},
      )

    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run both jobs"}),
        pause(),
        pause(),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        complete(),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "One job finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        complete(),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Both jobs finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "same-name-idless-pauses", spans, "Unrelated reply."
    )

    assert resolved["response"] == "Both jobs finished."
    paused = [
        (None, "run_job", "first", False, "tool"),
        (None, "run_job", "second", False, "tool"),
    ]
    quality_report_module._pop_compatible_pause(paused, None, "run_job", "tool")
    assert paused == [(None, "run_job", "second", False, "tool")]

  def test_exact_ids_disambiguate_same_named_pauses(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run both jobs"}),
        *[
            _FakeConvSpan(
                "TOOL_PAUSED",
                {"tool": "run_job"},
                attributes={
                    "adk": {
                        "function_call_id": call_id,
                        "pause_kind": "tool",
                    }
                },
            )
            for call_id in ("job-a", "job-b")
        ],
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-b",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Job B finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-a",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Both jobs finished."},
            agent="jobs",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
        ),
    ]

    resolved = self._resolved_trace(
        "same-name-exact-ids", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "Both jobs finished."

  @pytest.mark.parametrize(
      "pause_order", [("job-a", "job-b"), ("job-b", "job-a")]
  )
  def test_idless_resume_does_not_guess_between_same_named_pauses(
      self, pause_order
  ):
    def pause(call_id):
      return _FakeConvSpan(
          "TOOL_PAUSED",
          {"tool": "run_job"},
          attributes={
              "adk": {"function_call_id": call_id, "pause_kind": "tool"}
          },
      )

    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run both jobs"}),
        *(pause(call_id) for call_id in pause_order),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-b",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Job B finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Job A is still running."},
            agent="jobs",
        ),
    ]

    resolved = self._resolved_trace(
        "ambiguous-idless-resume", spans, "Job A is still running."
    )

    assert resolved["response"] == "Job A is still running."
    paused = [
        (call_id, "run_job", None, False, "tool") for call_id in pause_order
    ]
    assert not quality_report_module._pop_compatible_pause(
        paused, None, "run_job", "tool"
    )
    assert [entry[0] for entry in paused] == list(pause_order)

  def test_nonmatching_explicit_id_does_not_clear_pause(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run the job"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-a",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-x",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Job A is still running."},
            agent="jobs",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={
                "adk": {
                    "function_call_id": "job-a",
                    "pause_kind": "tool",
                }
            },
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Job A finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "nonmatching-explicit-id", spans, "Unrelated reply."
    )

    assert resolved["response"] == "Job A finished."
    paused = [("job-a", "run_job", None, False, "tool")]
    assert not quality_report_module._pop_compatible_pause(
        paused, "job-x", "run_job", "tool"
    )
    assert paused[0][0] == "job-a"

  def test_tool_resume_does_not_clear_hitl_pause(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Delete the report"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": "hitl_confirmation"}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Still waiting for approval."},
            agent="root",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "delete_report"},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            agent="files",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "tool-resume-hitl-pause", spans, "Unrelated reply."
    )

    assert resolved["response"] == "The report was deleted."
    paused = [(None, "delete_report", None, False, "hitl_confirmation")]
    assert not quality_report_module._pop_compatible_pause(
        paused, None, "delete_report", "tool"
    )
    assert paused

  @pytest.mark.parametrize("pause_id,completion_id", [("job-1", None)])
  def test_pause_id_mismatch_falls_back_when_unambiguous(
      self, pause_id, completion_id
  ):
    pause_adk = {"pause_kind": "tool"}
    completion_adk = {"pause_kind": "tool"}
    if pause_id is not None:
      pause_adk["function_call_id"] = pause_id
    if completion_id is not None:
      completion_adk["function_call_id"] = completion_id
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run the job"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "run_job"},
            attributes={"adk": pause_adk},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "run_job"},
            attributes={"adk": completion_adk},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "The job finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
        ),
    ]

    resolved = self._resolved_trace(
        "pause-id-mismatch", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "The job finished."
    assert resolved["answered_by"] == "jobs"

  def test_cross_slice_child_user_and_reply_are_filtered_trace_wide(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    child_attributes = {"adk": {"parent_invocation_id": "root-inv"}}
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "call: counter"},
            span_id="call",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="counter",
            timestamp=now,
            content={},
            span_id="child-user",
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="counter",
            timestamp=now,
            content={"response": "Raw count is 15."},
            span_id="child-answer",
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
    ]
    trace = self._sdk_trace("cross-slice-child", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert get_user_input(trace) == "How many tickets are open?"
    assert resolved["response"] == "Twelve tickets are open."
    assert resolved["answered_by"] == "support"
    assert resolved["user_turns"] == 2

  def test_delegated_pause_and_completion_are_tracked_across_slices(self):
    child_attributes = {
        "adk": {
            "parent_invocation_id": "root-inv",
            "function_call_id": "delegated-call",
            "pause_kind": "tool",
        }
    }
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Export this report"},
            invocation_id="root-inv",
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Create the delegated export"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "quick_lookup"},
            invocation_id="root-inv",
            attributes={"adk": {}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The export is running."},
            agent="root",
            invocation_id="root-inv",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Your export is ready."},
            agent="reports",
            invocation_id="root-inv",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
            invocation_id="root-inv",
        ),
    ]

    resolved = self._resolved_trace(
        "delegated-pause", spans, "Unrelated trailing reply."
    )

    assert get_user_input(SimpleNamespace(spans=spans)) == "Export this report"
    assert resolved["response"] == "Your export is ready."
    assert resolved["answered_by"] == "reports"
    assert resolved["conversation"] == [
        {"role": "user", "text": "Export this report"},
        {"role": "agent", "text": "Your export is ready."},
    ]

  def test_parent_agent_tool_completion_clears_child_pause(self):
    child_attributes = {
        "adk": {
            "parent_invocation_id": "root-inv",
            "pause_kind": "tool",
        }
    }
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Ask the reports agent"},
            invocation_id="root-inv",
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            agent="reports_agent",
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "reports_agent"},
            invocation_id="root-inv",
            attributes={"adk": {}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The reports agent finished."},
            agent="root",
            invocation_id="root-inv",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
            invocation_id="root-inv",
        ),
    ]

    resolved = self._resolved_trace(
        "agent-tool-completion", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "The reports agent finished."
    assert resolved["answered_by"] == "root"

  def test_parent_completion_uses_matching_start_name_for_child_pause(self):
    child_attributes = {
        "adk": {"parent_invocation_id": "root-inv", "pause_kind": "tool"}
    }
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Ask the reports agent"},
            invocation_id="root-inv",
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            agent="reports_agent",
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "TOOL_STARTING",
            {"tool": "reports_agent"},
            invocation_id="root-inv",
            span_id="delegate",
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {},
            invocation_id="root-inv",
            span_id="delegate",
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The reports agent finished."},
            agent="root",
            invocation_id="root-inv",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Unrelated trailing reply."},
            agent="greeter",
            invocation_id="root-inv",
        ),
    ]

    resolved = self._resolved_trace(
        "started-agent-tool-completion", spans, "Unrelated trailing reply."
    )

    assert resolved["response"] == "The reports agent finished."
    assert resolved["answered_by"] == "root"

  @pytest.mark.parametrize(
      "open_tool",
      [
          pytest.param(None, id="missing-inner-tool"),
          pytest.param("agent_a", id="inner-tool-matches-other-agent"),
      ],
  )
  def test_child_only_completion_matches_recorded_agent(self, open_tool):
    paused = [(None, open_tool, "agent_b", True, "tool")]

    quality_report_module._pop_compatible_pause(
        paused,
        None,
        "agent_a",
        None,
        child_only=True,
    )

    assert paused == [(None, open_tool, "agent_b", True, "tool")]

  def test_parent_completion_matches_nameless_child_by_tool(self):
    paused = [(None, "reports_agent", None, True, "tool")]

    quality_report_module._pop_compatible_pause(
        paused,
        None,
        "reports_agent",
        None,
        parent_origin=True,
    )

    assert paused == []

  def test_duplicate_pause_id_needs_only_one_resume(self):
    pause_attributes = {
        "adk": {"function_call_id": "job-1", "pause_kind": "tool"}
    }
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run the job"}),
        _FakeConvSpan(
            "TOOL_PAUSED", {"tool": "run_job"}, attributes=pause_attributes
        ),
        _FakeConvSpan(
            "TOOL_PAUSED", {"tool": "run_job"}, attributes=pause_attributes
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_COMPLETED", {"tool": "run_job"}, attributes=pause_attributes
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "The job finished."}, agent="jobs"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "duplicate-pause-id", spans, "Unrelated reply."
    )

    assert resolved["response"] == "The job finished."

  @pytest.mark.parametrize("pause_kind", ["human_approval", "confirmation"])
  def test_confirmation_alias_pause_is_resumed(self, pause_kind):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Delete the report"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": pause_kind}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            {"tool": "delete_report"},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The report was deleted."},
            agent="files",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        f"confirmation-alias-{pause_kind}", spans, "Unrelated reply."
    )

    assert resolved["response"] == "The report was deleted."

  @pytest.mark.parametrize(
      "open_kind,completed_kind",
      [
          ("human_approval", "human_approval"),
          ("confirmation", "confirmation"),
          ("hitl_confirmation", "human_approval"),
          ("hitl_confirmation", "confirmation"),
      ],
  )
  def test_confirmation_pause_kind_aliases_match(
      self, open_kind, completed_kind
  ):
    assert quality_report_module._pause_kind_matches(open_kind, completed_kind)

  @pytest.mark.parametrize(
      "event_type,pause_kind,answer",
      [
          ("TOOL_COMPLETED", "human_approval", "The report was deleted."),
          ("TOOL_ERROR", "confirmation", "The deletion was declined."),
      ],
  )
  def test_tool_completion_alias_resumes_confirmation_pause(
      self, event_type, pause_kind, answer
  ):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Delete report"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": "hitl_confirmation"}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            event_type,
            {"tool": "delete_report"},
            attributes={"adk": {"pause_kind": pause_kind}},
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": answer}, agent="files"),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="root"
        ),
    ]

    resolved = self._resolved_trace(
        f"confirmation-alias-{event_type}", spans, "Unrelated reply."
    )

    assert resolved["response"] == answer

  def test_tool_error_with_pause_kind_resumes_idless_pause(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Run the export"}),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "TOOL_ERROR",
            {"tool": "export_report"},
            attributes={"adk": {"pause_kind": "tool"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "The export failed."}, agent="reports"
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Unrelated reply."}, agent="greeter"
        ),
    ]

    resolved = self._resolved_trace(
        "idless-tool-error", spans, "Unrelated reply."
    )

    assert resolved["response"] == "The export failed."

  def test_child_ordinary_completion_does_not_clear_its_pause(self):
    child_attributes = {
        "adk": {
            "parent_invocation_id": "root-inv",
            "function_call_id": "export-1",
            "pause_kind": "tool",
        }
    }
    ordinary_child_attributes = {"adk": {"parent_invocation_id": "root-inv"}}
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Export the report"},
            invocation_id="root-inv",
        ),
        _FakeConvSpan(
            "TOOL_PAUSED",
            {"tool": "export_report"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            invocation_id="child-inv",
            attributes=ordinary_child_attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "The export is running."},
            agent="root",
            invocation_id="root-inv",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, invocation_id="root-inv"),
        _FakeConvSpan(
            "TOOL_COMPLETED",
            {"tool": "export_report"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Your export is ready."},
            agent="reports",
            invocation_id="root-inv",
        ),
    ]

    resolved = self._resolved_trace(
        "child-ordinary-completion", spans, "Your export is ready."
    )

    assert resolved["response"] == "Your export is ready."
    assert resolved["answered_by"] == "reports"

  def test_correction_segments_skip_nonempty_child_prompt(self, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    child_attributes = {"adk": {"parent_invocation_id": "root-inv"}}

    def span(
        event_type,
        seconds,
        span_id,
        content,
        invocation_id="root-inv",
        attributes=root_attributes,
    ):
      return Span(
          event_type=event_type,
          agent="root",
          timestamp=now + timedelta(seconds=seconds),
          content=content,
          span_id=span_id,
          invocation_id=invocation_id,
          attributes=attributes,
      )

    spans = [
        span(
            "USER_MESSAGE_RECEIVED",
            0,
            "question",
            {"text": "What is the ticket count?"},
        ),
        span(
            "USER_MESSAGE_RECEIVED",
            1,
            "child-prompt",
            {"text": "Look up the raw ticket count"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        span(
            "LLM_RESPONSE",
            2,
            "child-answer",
            {"response": "Raw count: 15"},
            invocation_id="child-inv",
            attributes=child_attributes,
        ),
        span(
            "LLM_RESPONSE",
            3,
            "wrong-answer",
            {"response": "There are 15 open tickets."},
        ),
        span(
            "USER_MESSAGE_RECEIVED",
            3.5,
            "empty-resume",
            {},
        ),
        span(
            "USER_MESSAGE_RECEIVED",
            4,
            "correction",
            {"text": "Exclude closed tickets."},
        ),
        span(
            "LLM_RESPONSE",
            5,
            "corrected-answer",
            {"response": "There are 12 open tickets."},
        ),
    ]
    trace = Trace(
        trace_id="trace-correction-segments",
        session_id="correction-segments",
        spans=spans,
        start_time=now,
        end_time=now + timedelta(seconds=6),
    )
    conversation = _extract_conversation(trace)
    monkeypatch.setattr(
        quality_report_module,
        "_render_trace",
        lambda segment, header=False: ",".join(
            item.span_id for item in segment.spans
        ),
    )

    segments = quality_report_module._segment_trace_by_turns(
        trace,
        conversation,
        [
            {"start_turn": 0, "end_turn": 1, "outcome": "wrong"},
            {"start_turn": 2, "end_turn": 3, "outcome": "recovered"},
        ],
    )

    assert conversation == [
        {"role": "user", "text": "What is the ticket count?"},
        {"role": "agent", "text": "There are 15 open tickets."},
        {"role": "user", "text": "Exclude closed tickets."},
        {"role": "agent", "text": "There are 12 open tickets."},
    ]
    assert segments[1]["trace"] == "correction,corrected-answer"
    empty_resume = next(
        span for span in spans if span.span_id == "empty-resume"
    )
    assert quality_report_module._span_user_text(empty_resume) == ""

  def test_missing_parent_invocation_keeps_row(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {"text": "Orphaned imported question"},
            invocation_id="child-inv",
            attributes={"adk": {"parent_invocation_id": "missing-parent"}},
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Imported answer"},
            agent="specialist",
            invocation_id="child-inv",
            attributes={
                "adk": {"parent_invocation_id": "missing-parent"},
                "source_event_author": "specialist",
            },
        ),
    ]
    trace = SimpleNamespace(spans=spans)

    assert quality_report_module._span_user_text(spans[0]) == (
        "Orphaned imported question"
    )
    assert get_user_input(trace) == "Orphaned imported question"
    assert get_responding_agent(trace) == "specialist"
    assert _extract_conversation(trace) == [
        {"role": "user", "text": "Orphaned imported question"},
        {"role": "agent", "text": "Imported answer"},
    ]

  def test_paused_tool_completion_confirms_intermediate_reply(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    tool_attributes = {
        "adk": {"function_call_id": "ticket-count", "pause_kind": "tool"}
    }
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "call: ticket_count"},
            span_id="call",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_PAUSED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "args": {}},
            span_id="pause",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="first-retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="TOOL_COMPLETED",
            agent="root",
            timestamp=now,
            content={"tool": "ticket_count", "result": 12},
            span_id="complete",
            invocation_id="root-inv",
            attributes=tool_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="root",
            timestamp=now,
            content={"response": "Still working."},
            span_id="still-working",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={},
            span_id="second-retry",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
    ]
    trace = self._sdk_trace("completed-before-reply", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert trace.final_response == "Twelve tickets are open."
    assert resolved["response"] == "Still working."
    assert resolved["answered_by"] == "root"
    assert resolved["conversation"] == [
        {"role": "user", "text": "How many tickets are open?"},
        {"role": "agent", "text": "Still working."},
    ]

  def test_child_reply_does_not_replace_parent_answer(self):
    now = datetime.now(tz=timezone.utc)
    root_attributes = {"adk": {}}
    spans = [
        Span(
            event_type="USER_MESSAGE_RECEIVED",
            agent="root",
            timestamp=now,
            content={"text": "How many tickets are open?"},
            span_id="user",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="support",
            timestamp=now,
            content={"response": "Twelve tickets are open."},
            span_id="answer",
            invocation_id="root-inv",
            attributes=root_attributes,
        ),
        Span(
            event_type="LLM_RESPONSE",
            agent="counter",
            timestamp=now,
            content={"response": "Raw count is 15."},
            span_id="child",
            invocation_id="child-inv",
            attributes={"adk": {"parent_invocation_id": "root-inv"}},
        ),
    ]
    trace = self._sdk_trace("delegated-answer", now, spans)

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert trace.final_response == "Twelve tickets are open."
    assert resolved["response"] == trace.final_response
    assert resolved["answered_by"] == "support"

  @pytest.mark.parametrize(
      "pending_row",
      [
          "call: lookup",
          "resp: lookup",
          "text: ''",
          "Executable code (PY): x",
      ],
  )
  def test_empty_retry_completes_separate_pending_row(self, pending_row):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED", {"text": "How many tickets are open?"}
        ),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Let me check.'"},
            agent="root",
        ),
        _FakeConvSpan("LLM_RESPONSE", {"response": pending_row}, agent="root"),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Twelve tickets are open."},
            agent="support",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Twelve tickets are open.",
        total_latency_ms=None,
        session_id="separate-pending-row",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert resolved["response"] == "Twelve tickets are open."
    assert resolved["answered_by"] == "support"
    assert resolved["conversation"] == [
        {"role": "user", "text": "How many tickets are open?"},
        {"role": "agent", "text": "Twelve tickets are open."},
    ]

  def test_empty_retry_completes_scalar_raw_call_row(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Tickets left?"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Let me check."}, agent="root"
        ),
        _FakeConvSpan("LLM_RESPONSE", {"raw": "call: lookup"}, agent="root"),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Five tickets left."}, agent="support"
        ),
    ]

    resolved = self._resolved_trace(
        "scalar-call-row", spans, "Five tickets left."
    )

    assert resolved["response"] == "Five tickets left."
    assert resolved["answered_by"] == "support"

  def test_structured_agent_response_uses_compact_json(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Which airport?"}),
        _FakeConvSpan(
            "AGENT_RESPONSE",
            {"response": {"airport": "SFO"}},
            agent="travel",
        ),
    ]

    resolved = self._resolved_trace(
        "structured-agent-response", spans, '{"airport":"SFO"}'
    )

    assert resolved["response"] == '{"airport":"SFO"}'
    assert _extract_conversation(SimpleNamespace(spans=spans))[-1] == {
        "role": "agent",
        "text": '{"airport":"SFO"}',
    }

  def test_part_only_questions_use_one_reader_everywhere(self):
    spans = [
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {},
            content_parts=[ContentPart(text="First question")],
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "First answer"}, agent="root"
        ),
        _FakeConvSpan(
            "USER_MESSAGE_RECEIVED",
            {},
            content_parts=[ContentPart(text="Follow-up question")],
        ),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "Second answer"}, agent="root"
        ),
    ]

    resolved = self._resolved_trace(
        "part-only-questions", spans, "Second answer"
    )

    assert resolved["question"] == "Follow-up question"
    assert resolved["first_question"] == "First question"
    assert [
        turn["text"]
        for turn in resolved["conversation"]
        if turn["role"] == "user"
    ] == ["First question", "Follow-up question"]

  def test_nullable_agents_do_not_break_multi_turn_resolution(self):
    pd = pytest.importorskip("pandas")
    agents = pd.Series(["root", "support"], dtype="string")
    agents.iloc[0] = pd.NA
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "First question"}),
        _FakeConvSpan(
            "LLM_RESPONSE", {"response": "First answer"}, agent=agents.iloc[0]
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Second question"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "Second answer"},
            agent=agents.iloc[1],
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Second answer",
        total_latency_ms=None,
        session_id="nullable-agent",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert resolved["response"] == "Second answer"
    assert resolved["answered_by"] == "support"
    assert resolved["conversation"] == [
        {"role": "user", "text": "First question"},
        {"role": "agent", "text": "First answer"},
        {"role": "user", "text": "Second question"},
        {"role": "agent", "text": "Second answer"},
    ]
    missing_agent_trace = SimpleNamespace(
        spans=[
            _FakeConvSpan(
                "LLM_RESPONSE", {"response": "Answer"}, agent=agents.iloc[0]
            )
        ]
    )
    assert get_responding_agent(missing_agent_trace) == "unknown"

  def test_pending_tool_call_without_retry_keeps_conversation(self):
    trace = _FakeTrace(
        [
            _FakeConvSpan(
                "USER_MESSAGE_RECEIVED",
                {"text": "How many tickets are open?"},
            ),
            _FakeConvSpan(
                "LLM_RESPONSE",
                {"response": "text: 'Let me check.' | call: lookup"},
                agent="root",
            ),
        ]
    )

    assert _extract_conversation(trace) == [
        {"role": "user", "text": "How many tickets are open?"},
        {
            "role": "agent",
            "text": "Let me check.",
        },
    ]

  @pytest.mark.parametrize(
      "parts, expected",
      [
          ([ContentPart(text="")], ""),
          ([ContentPart(mime_type="text/plain")], ""),
          ([ContentPart(mime_type="image/png")], "[attachment]"),
          ([object(), ContentPart(text="hello")], "hello"),
      ],
  )
  def test_content_parts_placeholder_only_for_attachments(
      self, parts, expected
  ):
    span = _FakeConvSpan("USER_MESSAGE_RECEIVED", {}, content_parts=parts)
    assert quality_report_module._content_parts_user_text(span) == expected

  def test_content_parts_later_caption_wins_over_leading_file(self):
    span = _FakeConvSpan(
        "USER_MESSAGE_RECEIVED",
        {},
        content_parts=[
            ContentPart(
                uri="gs://bucket/report.pdf", mime_type="application/pdf"
            ),
            ContentPart(text="Summarize the quarterly report"),
        ],
    )

    assert quality_report_module._content_parts_user_text(span) == (
        "Summarize the quarterly report"
    )

  def test_content_parts_redacts_gs_uri_with_user_info(self):
    span = _FakeConvSpan(
        "USER_MESSAGE_RECEIVED",
        {},
        content_parts=[
            ContentPart(
                uri="gs://user@bucket/report.pdf",
                mime_type="application/pdf",
            )
        ],
    )

    assert quality_report_module._content_parts_user_text(span) == (
        "[application/pdf attachment]"
    )

  def test_dropped_trailing_response_is_unwrapped_like_final_response(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Days left?"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Ten days left.'"},
            agent="policy_agent",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "text: 'Please upload the file.'"},
            agent="upload_agent",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Please upload the file.",
        total_latency_ms=None,
        session_id="dropped-wrapped",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert resolved["response"] == "Ten days left."
    assert resolved["answered_by"] == "policy_agent"

  def test_normal_multi_turn_selects_text_and_responding_agent_together(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "First question"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            {"response": "First conversation answer"},
            agent="summary_agent",
        ),
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Second question"}),
        _FakeConvSpan(
            "LLM_RESPONSE",
            "Last conversation answer",
            agent="span_agent",
        ),
    ]
    trace = SimpleNamespace(
        spans=spans,
        final_response="Trace summary response",
        total_latency_ms=None,
        session_id="normal-multi-turn",
        identity=None,
        scope=None,
        scope_coverage=None,
        start_time=None,
        tool_calls=[],
    )

    resolved = quality_report_module.resolve_trace_responses([trace])[0]

    assert resolved["conversation"][-1] == {
        "role": "agent",
        "text": "Last conversation answer",
    }
    assert resolved["response"] == "Last conversation answer"
    assert resolved["answered_by"] == "span_agent"

  def test_empty_trace(self):
    trace = type("T", (), {"spans": []})()
    assert _extract_conversation(trace) == []

  def test_routing_response_skipped(self):
    spans = [
        _FakeConvSpan("USER_MESSAGE_RECEIVED", {"text": "Hello"}),
        _FakeConvSpan("LLM_RESPONSE", {"response": "call:agent_x"}),
    ]
    trace = type("T", (), {"spans": spans})()
    conv = _extract_conversation(trace)
    # Only user turn, no agent response (routing was skipped)
    assert len(conv) == 1
    assert conv[0]["role"] == "user"

  def test_no_user_messages(self):
    spans = [
        _FakeConvSpan("LLM_RESPONSE", {"response": "orphaned response"}),
    ]
    trace = type("T", (), {"spans": spans})()
    assert _extract_conversation(trace) == []


# ---------------------------------------------------------------------------
# Public API (generate_quality_report / print_quality_report)
# ---------------------------------------------------------------------------


class TestPublicAPI:

  def test_generate_quality_report_is_callable(self):
    assert callable(generate_quality_report)
    import inspect

    sig = inspect.signature(generate_quality_report)
    assert "session_ids" in sig.parameters
    assert "model" in sig.parameters

  def test_print_quality_report_minimal(self, capsys):
    report = {
        "summary": {
            "total_sessions": 5,
            "meaningful": 3,
            "declined": 1,
            "partial": 1,
            "unhelpful": 0,
            "meaningful_rate": 80.0,
            "dimension_averages": {"correctness": 1.8},
        },
        "sessions": [],
    }
    print_quality_report(report)
    out = capsys.readouterr().out
    assert "80.0%" in out
    assert "correctness" in out


# ---------------------------------------------------------------------------
# TraceFilter custom_tags JSON path
# Regression guard for the $.labels -> $.custom_tags fix in trace.py: a wrong
# JSON path makes --label filtering silently return nothing, with no error.
# ---------------------------------------------------------------------------


class TestCustomTagsJsonPath:

  def test_custom_labels_uses_custom_tags_json_path(self):
    from bigquery_agent_analytics import TraceFilter

    where, _params = TraceFilter(
        custom_labels={"version": "v1"}
    ).to_sql_conditions()
    assert "$.custom_tags." in where
    assert "$.labels." not in where


# ---------------------------------------------------------------------------
# Failure-attribution gating (_has_failure_attribution_data)
# The failure-cause taxonomy must only render when the metrics that drive it
# were actually scored; otherwise it would default every failure to skill_gap.
# ---------------------------------------------------------------------------


class TestHasFailureAttributionData:

  @staticmethod
  def _report(metric_names):
    """Build a minimal report stub with one session scored on metric_names."""

    metrics = [_FakeMetric(m, "n/a") for m in metric_names]
    return _FakeReport([_FakeSession("s1", metrics)])

  def test_true_with_failure_attribution(self):
    report = self._report(["response_usefulness", "failure_attribution"])
    assert _has_failure_attribution_data(report) is True

  def test_true_with_tool_usage_and_correctness(self):
    report = self._report(["response_usefulness", "tool_usage", "correctness"])
    assert _has_failure_attribution_data(report) is True

  def test_false_with_primary_only(self):
    # --dimensions primary: only the 2 primary metrics scored.
    report = self._report(["response_usefulness", "task_grounding"])
    assert _has_failure_attribution_data(report) is False

  def test_false_with_tool_usage_alone(self):
    # tool_usage without correctness is not enough for the 2-way fallback.
    report = self._report(["response_usefulness", "tool_usage"])
    assert _has_failure_attribution_data(report) is False


class TestEnrichmentBaseFilter:
  """Enrichment bounds mirror the evaluator's effective selector (#385 P2)."""

  def _args(self, **kw):
    import argparse

    defaults = dict(
        app_name="skill-evolution-lab",
        time_period="24h",
        session=None,
        session_ids_file=None,
    )
    defaults.update(kw)
    return argparse.Namespace(**defaults)

  def test_window_mode_keeps_time_bound(self):
    base = quality_report_module._enrichment_base_filter(
        self._args(), {"run": "lab_1"}
    )
    assert base.start_time is not None
    assert base.root_agent_name == "skill-evolution-lab"
    assert base.custom_labels == {"run": "lab_1"}

  def test_explicit_sessions_drop_time_bound_keep_scope(self):
    for kw in (
        {"session": "sess-1"},
        {"session_ids_file": "ids.json"},
    ):
      base = quality_report_module._enrichment_base_filter(
          self._args(**kw), {"run": "lab_1"}
      )
      assert base.start_time is None
      assert base.root_agent_name == "skill-evolution-lab"
      assert base.custom_labels == {"run": "lab_1"}


class TestDefaultEvalModel:
  """The judge must not default to a model retired on Vertex AI.

  gemini-2.5-flash was retired on Vertex AI on 2026-10-20 and on the Gemini
  API on 2026-12-01, so a stock run must not fall back to it.
  """

  _RETIRED = "gemini-2.5-flash"

  @pytest.fixture(autouse=True)
  def _isolate_config(self, monkeypatch):
    """_load_config mutates module globals and os.environ; restore both."""
    for name in (
        "PROJECT_ID",
        "DATASET_ID",
        "TABLE_ID",
        "DATASET_LOCATION",
        "EVAL_MODEL_ID",
    ):
      monkeypatch.setattr(quality_report_module, name, None)
    for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_LOCATION"):
      # setenv first so monkeypatch records a teardown even if the key was
      # unset; _load_config()'s os.environ.setdefault() is then undone.
      monkeypatch.setenv(name, "x")
      monkeypatch.delenv(name)

  def test_default_constant_is_not_retired(self):
    assert quality_report_module.DEFAULT_EVAL_MODEL == "gemini-3.8-flash"

  def test_load_config_default_is_not_retired(self, monkeypatch):
    for name in ("PROJECT_ID", "DATASET_ID", "TABLE_ID", "DATASET_LOCATION"):
      monkeypatch.setenv(name, "x")
    monkeypatch.delenv("EVAL_MODEL_ID", raising=False)
    monkeypatch.setattr(quality_report_module, "EVAL_MODEL_ID", None)
    quality_report_module._load_config()
    assert quality_report_module.EVAL_MODEL_ID != self._RETIRED
    assert quality_report_module.EVAL_MODEL_ID == "gemini-3.8-flash"

  def test_load_config_env_override_still_wins(self, monkeypatch):
    for name in ("PROJECT_ID", "DATASET_ID", "TABLE_ID", "DATASET_LOCATION"):
      monkeypatch.setenv(name, "x")
    monkeypatch.setenv("EVAL_MODEL_ID", "my-model")
    monkeypatch.setattr(quality_report_module, "EVAL_MODEL_ID", None)
    quality_report_module._load_config()
    assert quality_report_module.EVAL_MODEL_ID == "my-model"

  def test_no_retired_default_left_in_source(self):
    path = os.path.join(
        os.path.dirname(__file__), "..", "scripts", "quality_report.py"
    )
    with open(path, encoding="utf-8") as f:
      assert self._RETIRED not in f.read()

  def test_generate_quality_report_fallback_uses_default(self, monkeypatch):
    seen = {}

    def fake_run_evaluation(**kwargs):
      seen.update(kwargs)
      raise RuntimeError("stop")

    monkeypatch.setattr(quality_report_module, "PROJECT_ID", "x")
    monkeypatch.delenv("EVAL_MODEL_ID", raising=False)
    monkeypatch.setattr(
        quality_report_module, "run_evaluation", fake_run_evaluation
    )
    with pytest.raises(RuntimeError):
      quality_report_module.generate_quality_report(["s1"])
    assert seen["model"] == quality_report_module.DEFAULT_EVAL_MODEL


# Exact Round 9 reviewer repros.
def row(kind, content, agent="root", inv="p", **extra):
  return Span.from_bigquery_row(
      dict(
          event_type=kind,
          content=content,
          agent=agent,
          invocation_id=inv,
          **extra,
      )
  )


def user(text, inv="p"):
  return row("USER_MESSAGE_RECEIVED", {"text": text}, inv=inv)


def reply(text, agent, inv="p"):
  return row("LLM_RESPONSE", {"response": text}, agent, inv)


def check(spans, text, agent):
  trace = Trace("t", "s", spans)
  assert trace.final_response == text
  result = resolve_trace_responses([trace])[0]
  actual = (
      result["response"],
      result["answered_by"],
      result["conversation"][-1]["text"],
  )
  assert actual == (text, agent, text)


@pytest.mark.parametrize("event", ["TOOL_ERROR", "TOOL_COMPLETED"])
def test_unrelated_parent(event):

  def child(kind, parent):
    adk = dict(
        parent_invocation_id=parent,
        function_call_id="f",
        pause_kind="tool",
    )
    return row(
        kind,
        {"tool": "export"},
        "reports",
        "c-" + parent,
        attributes={"adk": adk},
    )

  check(
      [
          user("Export report"),
          child("TOOL_PAUSED", "p"),
          row(
              "TOOL_STARTING",
              {"tool": "audit", "tool_origin": "LOCAL"},
              span_id="a",
          ),
          row(
              event,
              {},
              span_id="a",
              error_message="Timeout" if event == "TOOL_ERROR" else None,
          ),
          reply("Export pending.", "root"),
          user("", "resume"),
          child("TOOL_COMPLETED", "resume"),
          reply("Export is ready.", "delivery", "resume"),
      ],
      "Export is ready.",
      "delivery",
  )


@pytest.mark.parametrize(
    "kind,content",
    [
        ("LLM_RESPONSE", "resp: lookup"),
        ("LLM_RESPONSE", "None"),
        ("AGENT_RESPONSE", {"response": "text: ' '"}),
        ("AGENT_RESPONSE", {"response": "   "}),
    ],
)
def test_empty_turn(kind, content):
  check(
      [
          user("Check sales", "first"),
          reply("For which day?", "root", "first"),
          user("Tuesday"),
          reply("Twelve orders.", "sales"),
          row(kind, content),
      ],
      "Twelve orders.",
      "sales",
  )


# Exact Round 10 reviewer repros.
@pytest.mark.parametrize("event", ["TOOL_COMPLETED", "TOOL_ERROR"])
def test_parent_resume_metadata_cannot_close_nameless_child_pause(event):

  def child(kind, parent):
    adk = dict(
        parent_invocation_id=parent,
        function_call_id="child-export",
        pause_kind="tool",
    )
    return row(
        kind,
        {"tool": "export"},
        "reports",
        "c-" + parent,
        attributes={"adk": adk},
    )

  check(
      [
          user("Export report"),
          child("TOOL_PAUSED", "p"),
          row(
              event,
              {},
              attributes={"adk": {"pause_kind": "tool"}},
              error_message="Timeout" if event == "TOOL_ERROR" else None,
          ),
          reply("Export pending.", "root"),
          user("", "resume"),
          child("TOOL_COMPLETED", "resume"),
          reply("Export is ready.", "delivery", "resume"),
      ],
      "Export is ready.",
      "delivery",
  )


def test_empty_retry_keeps_pending_display_text():
  spans = [
      user("Check sales", "first"),
      reply("text: 'Let me check.' | call: lookup", "root", "first"),
      user("", "retry"),
      reply("text: ''", "root", "retry"),
  ]

  assert _extract_conversation(Trace("t", "s", spans)) == [
      {"role": "user", "text": "Check sales"},
      {
          "role": "agent",
          "text": "Let me check.",
      },
  ]


def test_unanswered_followup_is_not_credited_to_previous_agent():
  spans = [
      user("Check sales", "first"),
      reply("Twelve orders.", "sales", "first"),
      user("What about Wednesday?", "followup"),
  ]
  trace = Trace("t", "s", spans)

  assert trace.final_response == "Twelve orders."
  assert get_responding_agent(trace) == "no_response"
  resolved = resolve_trace_responses([trace])[0]
  assert resolved["question"] == "What about Wednesday?"
  assert resolved["response"] == ""
  assert resolved["answered_by"] == "no_response"
  assert resolved["conversation"][-1] == {
      "role": "user",
      "text": "What about Wednesday?",
  }


# Exact Round 11 reviewer repros.
def test_evalbench_agent_completed_response_is_selected():
  trace = Trace(
      "t",
      "evalbench-completed",
      [
          user("How many orders?"),
          row(
              "AGENT_COMPLETED",
              {"response": "Twelve orders."},
              agent="sales",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response == "Twelve orders."
  assert result["response"] == "Twelve orders."
  assert result["answered_by"] == "sales"


def test_agent_completed_uses_nonblank_summary_fallback():
  trace = Trace(
      "t",
      "completed-summary",
      [
          user("How many orders?"),
          row(
              "AGENT_COMPLETED",
              {"text_summary": "Twelve orders.", "usage_metadata": {}},
              agent="sales",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response == "Twelve orders."
  assert result["response"] == "Twelve orders."
  assert result["answered_by"] == "sales"


@pytest.mark.parametrize(
    "empty_content",
    [
        pytest.param(
            {"text_summary": "  ", "usage_metadata": {"total_tokens": 12}},
            id="blank-summary-with-usage",
        ),
        pytest.param({}, id="empty-mapping"),
    ],
)
def test_empty_agent_completed_does_not_answer_latest_followup(empty_content):
  trace = Trace(
      "t",
      "empty-completed",
      [
          user("How many orders?"),
          reply("Twelve orders.", "sales"),
          user("What about Wednesday?"),
          row("AGENT_COMPLETED", empty_content, agent="root"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["question"] == "What about Wednesday?"
  assert result["response"] == ""
  assert result["answered_by"] == "no_response"


def test_structured_row_cannot_take_credit_for_earlier_progress():
  trace = Trace(
      "t",
      "structured-credit",
      [
          user("Which airport?"),
          reply("I am checking the itinerary.", "root"),
          row("AGENT_RESPONSE", {"airport": "SFO"}, agent="travel"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response == "I am checking the itinerary."
  assert result["response"] == "I am checking the itinerary."
  assert result["answered_by"] == "root"


@pytest.mark.parametrize(
    "completion_type,pause_kind",
    [
        ("HITL_CONFIRMATION_REQUEST_COMPLETED", "hitl_confirmation"),
        ("HITL_CREDENTIAL_REQUEST_COMPLETED", "hitl_credential"),
        ("HITL_INPUT_REQUEST_COMPLETED", "hitl_input"),
    ],
)
def test_idless_parent_hitl_completion_cannot_close_child_pause(
    completion_type, pause_kind, monkeypatch
):
  pause_states = []
  pop_compatible_pause = quality_report_module._pop_compatible_pause

  def record_pause_state(paused_tools, *args, **kwargs):
    pop_compatible_pause(paused_tools, *args, **kwargs)
    pause_states.append(list(paused_tools))

  monkeypatch.setattr(
      quality_report_module, "_pop_compatible_pause", record_pause_state
  )
  child_attributes = {
      "adk": {
          "parent_invocation_id": "p",
          "function_call_id": "child-hitl",
          "pause_kind": pause_kind,
      }
  }
  trace = Trace(
      "t",
      f"parent-{pause_kind}",
      [
          user("Complete the protected action"),
          row(
              "TOOL_PAUSED",
              {"tool": "protected_action"},
              agent="specialist",
              inv="child-p",
              attributes=child_attributes,
          ),
          row(completion_type, {}, agent="root"),
          reply("Still waiting for the specialist.", "root"),
          user("", "resume"),
          row(
              completion_type,
              {"tool": "protected_action"},
              agent="specialist",
              inv="child-resume",
              attributes={
                  "adk": {
                      "parent_invocation_id": "resume",
                      "function_call_id": "child-hitl",
                  }
              },
          ),
          reply("The protected action is complete.", "specialist", "resume"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert pause_states == [
      [
          (
              "child-hitl",
              "protected_action",
              "specialist",
              True,
              pause_kind,
          )
      ],
      [],
  ]
  assert result["response"] == "The protected action is complete."
  assert result["answered_by"] == "specialist"


# Exact Round 12 reviewer repros.
def test_short_agent_completed_reply_has_no_answer_author():
  trace = Trace(
      "t",
      "short-completed",
      [
          user("Did the job finish?"),
          row("AGENT_COMPLETED", {"response": "OK"}, agent="runner"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == ""
  assert result["answered_by"] == "no_response"


@pytest.mark.parametrize("response", [None, "", "   "])
def test_blank_response_uses_nonblank_text_summary(response):
  trace = Trace(
      "t",
      "blank-response-summary",
      [
          user("How many orders shipped?"),
          row(
              "AGENT_COMPLETED",
              {
                  "response": response,
                  "text_summary": "Twelve orders shipped.",
              },
              agent="sales",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Twelve orders shipped."
  assert result["answered_by"] == "sales"


@pytest.mark.parametrize("response", [[], {}])
def test_empty_structured_response_uses_nonblank_text_summary(response):
  trace = Trace(
      "t",
      "empty-structured-response-summary",
      [
          user("How many orders shipped?"),
          row(
              "AGENT_COMPLETED",
              {
                  "response": response,
                  "text_summary": "Twelve orders shipped.",
              },
              agent="sales",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Twelve orders shipped."
  assert result["answered_by"] == "sales"


def test_completed_precedence_is_scoped_to_latest_invocation():
  trace = Trace(
      "t",
      "resumed-completed",
      [
          user("How many orders?", "first"),
          reply("I am checking the orders.", "root", "first"),
          user("How many orders?", "resume"),
          row(
              "AGENT_COMPLETED",
              {"response": "Twelve orders shipped."},
              agent="sales",
              inv="resume",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response == "Twelve orders shipped."
  assert result["response"] == "Twelve orders shipped."
  assert result["answered_by"] == "sales"
  assert result["conversation"] == [
      {"role": "user", "text": "How many orders?"},
      {"role": "agent", "text": "I am checking the orders."},
      {"role": "user", "text": "How many orders?"},
      {"role": "agent", "text": "Twelve orders shipped."},
  ]


def test_error_invocation_does_not_reuse_earlier_progress():
  trace = Trace(
      "t",
      "resumed-error",
      [
          user("How many orders?", "first"),
          reply("I am checking the orders.", "root", "first"),
          user("How many orders?", "resume"),
          row("LLM_ERROR", {"error": "quota"}, inv="resume"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response is None
  assert result["response"] == ""
  assert result["answered_by"] == "no_response"
  assert result["conversation"] == [
      {"role": "user", "text": "How many orders?"},
      {"role": "agent", "text": "I am checking the orders."},
      {"role": "user", "text": "How many orders?"},
  ]


def test_empty_resume_does_not_reuse_earlier_progress():
  trace = Trace(
      "t",
      "empty-resume-error",
      [
          user("Delete the report", "first"),
          reply("Waiting for approval.", "root", "first"),
          user("", "resume"),
          row("AGENT_COMPLETED", {}, inv="resume"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response is None
  assert result["question"] == "Delete the report"
  assert result["response"] == ""
  assert result["answered_by"] == "no_response"


def test_multiturn_conversation_keeps_each_invocations_answer():
  trace = Trace(
      "t",
      "two-turn-correction",
      [
          user("How many orders shipped?", "first"),
          reply("Twelve orders shipped.", "sales", "first"),
          user("That is wrong; check Wednesday.", "correction"),
          reply("Five shipped Wednesday.", "sales", "correction"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["question"] == "That is wrong; check Wednesday."
  assert result["response"] == "Five shipped Wednesday."
  assert result["user_turns"] == 2
  assert result["conversation"] == [
      {"role": "user", "text": "How many orders shipped?"},
      {"role": "agent", "text": "Twelve orders shipped."},
      {"role": "user", "text": "That is wrong; check Wednesday."},
      {"role": "agent", "text": "Five shipped Wednesday."},
  ]


def test_remote_fallback_is_scoped_to_selected_invocation():
  trace = Trace(
      "t",
      "remote-error",
      [
          user("Ask the remote agent", "first"),
          row(
              "A2A_INTERACTION",
              {
                  "artifacts": [
                      {"parts": [{"kind": "text", "text": "Earlier result."}]}
                  ],
                  "metadata": {"adk_author": "remote-sales"},
              },
              inv="first",
          ),
          user("Now check the failed request", "failed"),
          row("LLM_ERROR", {"error": "quota"}, inv="failed"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["question"] == "Now check the failed request"
  assert result["response"] == ""
  assert result["answered_by"] == "no_response"


def test_overlapping_late_answer_does_not_replace_latest_question():
  adk = {"adk": {}}
  trace = Trace(
      "t",
      "overlapping-invocations",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "How many Monday orders?"},
              inv="monday",
              attributes=adk,
          ),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "How many Tuesday orders?"},
              inv="tuesday",
              attributes=adk,
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Twelve Monday orders shipped."},
              agent="sales",
              inv="monday",
              attributes=adk,
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert trace.final_response == "Twelve Monday orders shipped."
  assert result["question"] == "How many Tuesday orders?"
  assert result["response"] == ""
  assert result["conversation"] == [
      {"role": "user", "text": "How many Monday orders?"},
      {"role": "agent", "text": "Twelve Monday orders shipped."},
      {"role": "user", "text": "How many Tuesday orders?"},
  ]


@pytest.mark.parametrize(
    "request_type,completion_type",
    [
        (
            "HITL_CONFIRMATION_REQUEST",
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
        ),
        ("HITL_CREDENTIAL_REQUEST", "HITL_CREDENTIAL_REQUEST_COMPLETED"),
        ("HITL_INPUT_REQUEST", "HITL_INPUT_REQUEST_COMPLETED"),
    ],
)
def test_standalone_hitl_request_marks_waiting_reply_pending(
    request_type, completion_type
):
  attributes = {"adk": {"function_call_id": "hitl-1"}}
  spans = [
      user("Reserve the table"),
      row(
          request_type,
          {"tool": "reserve_table"},
          attributes=attributes,
      ),
      reply("Waiting for approval.", "root"),
      user(""),
      row(
          completion_type,
          {"tool": "reserve_table"},
          attributes=attributes,
      ),
      reply("Your reservation is confirmed.", "reservations"),
      user(""),
      reply("Unrelated trailing reply.", "greeter"),
  ]
  trace = Trace("t", f"standalone-{request_type}", spans)

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Your reservation is confirmed."
  assert result["answered_by"] == "reservations"


def test_sequential_adk_invocations_keep_full_conversation():
  adk = {"adk": {}}
  questions = ["First question", "Second question", "Third question"]
  spans = []
  for number, question in enumerate(questions, 1):
    invocation = f"turn-{number}"
    spans.extend(
        [
            row(
                "USER_MESSAGE_RECEIVED",
                {"text": question},
                inv=invocation,
                attributes=adk,
            ),
            row(
                "LLM_RESPONSE",
                {"response": f"Answer {number}."},
                agent="assistant",
                inv=invocation,
                attributes=adk,
            ),
        ]
    )

  result = resolve_trace_responses([Trace("t", "sequential-adk", spans)])[0]

  assert result["user_turns"] == 3
  assert result["conversation"] == [
      {"role": "user", "text": "First question"},
      {"role": "agent", "text": "Answer 1."},
      {"role": "user", "text": "Second question"},
      {"role": "agent", "text": "Answer 2."},
      {"role": "user", "text": "Third question"},
      {"role": "agent", "text": "Answer 3."},
  ]


def test_last_turn_call_blocks_answers_and_earlier_completed_fallback():
  trace = Trace(
      "t",
      "call-barrier",
      [
          user("Run the report"),
          reply("An obsolete model answer.", "root"),
          row(
              "AGENT_COMPLETED",
              {"response": "An obsolete completed answer."},
              agent="root",
          ),
          reply("call: run_report", "root"),
      ],
  )

  assert quality_report_module._last_turn_answer(trace) is None


def test_agent_completed_call_skips_to_earlier_completed_answer(monkeypatch):
  completed_answer = row(
      "AGENT_COMPLETED",
      {"response": "An obsolete completed answer."},
      agent="root",
  )
  completed_call = row(
      "AGENT_COMPLETED",
      {"response": "call: run_report"},
      agent="root",
  )
  trace = Trace(
      "t",
      "completed-call-barrier",
      [
          user("Run the report"),
          completed_answer,
          completed_call,
      ],
  )
  span_turn_answer = quality_report_module._span_turn_answer

  def classify_completed_call(span):
    if span is completed_call:
      return "call", None
    return span_turn_answer(span)

  monkeypatch.setattr(
      quality_report_module, "_span_turn_answer", classify_completed_call
  )

  selected = quality_report_module._last_turn_answer(trace)
  assert selected is not None
  assert selected.text == "An obsolete completed answer."


def test_last_turn_answer_honors_explicit_current_scope():
  trace = Trace(
      "t",
      "forced-current-answer",
      [
          user("First question", "first"),
          reply("First answer.", "first-agent", "first"),
          user("Second question", "second"),
          reply("Second answer.", "second-agent", "second"),
      ],
  )
  scope = quality_report_module._AnswerInvocationScope(
      frozenset(range(4)),
      frozenset(range(4)),
      frozenset({0, 1}),
      frozenset({0, 1}),
      True,
  )

  assert quality_report_module._last_turn_answer(trace, scope=scope) == (
      "First answer.",
      "first-agent",
  )


def test_a2a_response_honors_explicit_current_scope():
  def a2a(text, invocation):
    return row(
        "A2A_INTERACTION",
        {
            "artifacts": [{"parts": [{"kind": "text", "text": text}]}],
            "metadata": {"adk_author": f"{invocation}-agent"},
        },
        inv=invocation,
    )

  trace = Trace(
      "t",
      "forced-current-a2a",
      [
          user("First question", "first"),
          a2a("First remote answer.", "first"),
          user("Second question", "second"),
          a2a("Second remote answer.", "second"),
      ],
  )
  scope = quality_report_module._AnswerInvocationScope(
      frozenset(range(4)),
      frozenset(range(4)),
      frozenset({0, 1}),
      frozenset({0, 1}),
      True,
  )

  assert get_a2a_response(trace, scope=scope) == (
      "First remote answer.",
      "first-agent",
  )


def test_agent_completed_replaces_pending_answer_after_empty_resume():
  trace = Trace(
      "t",
      "completed-replacement",
      [
          user("Prepare the report", ""),
          reply("Waiting for approval.", "root", ""),
          user("", ""),
          row(
              "AGENT_COMPLETED",
              {"response": "The approved report is ready."},
              agent="reports",
              inv="",
          ),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Prepare the report"},
      {"role": "agent", "text": "The approved report is ready."},
  ]


@pytest.mark.parametrize(
    "request_type,completion_type,pause_kind",
    [
        (
            "HITL_CONFIRMATION_REQUEST",
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            "hitl_confirmation",
        ),
        (
            "HITL_CREDENTIAL_REQUEST",
            "HITL_CREDENTIAL_REQUEST_COMPLETED",
            "hitl_credential",
        ),
        (
            "HITL_INPUT_REQUEST",
            "HITL_INPUT_REQUEST_COMPLETED",
            "hitl_input",
        ),
    ],
)
@pytest.mark.parametrize("matching", ["source_event_id", "tool_and_kind"])
def test_standard_hitl_triple_opens_one_pause(
    request_type, completion_type, pause_kind, matching
):
  source_event_id = "evt-hitl" if matching == "source_event_id" else None
  shared_event = {"adk": {"source_event_id": source_event_id}}
  pause_attributes = {
      "adk": {"source_event_id": source_event_id, "pause_kind": pause_kind}
  }
  trace = Trace(
      "t",
      f"standard-{pause_kind}",
      [
          user("Perform the protected action"),
          row(
              request_type,
              {"tool": "protected_action"},
              attributes=shared_event,
          ),
          row(
              "TOOL_PAUSED",
              {"tool": "protected_action"},
              attributes=pause_attributes,
          ),
          reply("Waiting for approval.", "root"),
          user(""),
          row(
              completion_type,
              {"tool": "protected_action"},
          ),
          reply("The protected action was approved.", "actions"),
          user(""),
          reply("Unrelated trailing reply.", "greeter"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "The protected action was approved."
  assert result["answered_by"] == "actions"


@pytest.mark.parametrize(
    "request_type", list(quality_report_module._HITL_REQUEST_KINDS)
)
def test_hitl_request_function_call_id_is_read(request_type):
  request = row(
      request_type,
      {"tool": "protected_action"},
      attributes={"adk": {"function_call_id": "hitl-call"}},
  )

  assert quality_report_module._long_running_tool_id(request) == "hitl-call"


# Exact Round 12 maintainer repros and guard mutations.
def _remote_reply(text, invocation, parent, agent="remote-sales"):
  return row(
      "A2A_INTERACTION",
      {
          "artifacts": [{"parts": [{"kind": "text", "text": text}]}],
          "metadata": {"adk_author": agent},
      },
      agent=agent,
      inv=invocation,
      attributes={"adk": {"parent_invocation_id": parent}},
  )


def test_agent_tool_child_a2a_uses_root_invocation_scope():
  trace = Trace(
      "t",
      "child-a2a",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Ask the remote sales agent"},
              inv="root-run",
              attributes={"adk": {}},
          ),
          _remote_reply(
              "Remote sales found twelve orders.",
              "sales-tool-run",
              "root-run",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Remote sales found twelve orders."
  assert result["answered_by"] == "remote-sales"
  assert result["is_a2a"] is True

  earlier_trace = Trace(
      "t",
      "old-child-a2a",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Ask about Monday orders"},
              inv="monday",
              attributes={"adk": {}},
          ),
          _remote_reply("Monday had twelve orders.", "child-m", "monday"),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Ask about Tuesday orders"},
              inv="tuesday",
              attributes={"adk": {}},
          ),
      ],
  )

  earlier_result = resolve_trace_responses([earlier_trace])[0]
  parents = quality_report_module._invocation_parents(earlier_trace.spans)
  grouping_ids = quality_report_module._grouping_invocation_ids(
      earlier_trace.spans
  )

  assert earlier_result["question"] == "Ask about Tuesday orders"
  assert earlier_result["response"] == ""
  assert earlier_result["answered_by"] == "no_response"
  assert earlier_result["is_a2a"] is False
  assert not quality_report_module._matches_prompt_invocation(
      earlier_trace.spans[1],
      "tuesday",
      grouping_ids,
      parents,
  )
  assert grouping_ids == {"monday", "tuesday"}


def test_wrapped_routing_token_cannot_replace_specialist_answer():
  trace = Trace(
      "t",
      "wrapped-routing",
      [
          user("Help with my invoice", "billing-run"),
          reply("text: 'billing'", "coordinator", "billing-run"),
          user("", "billing-run"),
          reply(
              "Your invoice has already been paid.",
              "billing-specialist",
              "billing-run",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Your invoice has already been paid."
  assert result["answered_by"] == "billing-specialist"
  assert result["conversation"][-1] == {
      "role": "agent",
      "text": "Your invoice has already been paid.",
  }


def test_late_call_clears_completed_fallback_before_resume():
  trace = Trace(
      "t",
      "late-call-resume",
      [
          user("Run analysis A", "a"),
          user("Quick question B", "b"),
          reply("Answer B.", "root", "b"),
          row(
              "AGENT_COMPLETED",
              {"response": "Sub-agent intermediate summary."},
              agent="sub-agent",
              inv="a",
          ),
          reply("call: fetch_data", "root", "a"),
          user("", "a"),
          reply("Real final analysis A.", "analyst", "a"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["conversation"] == [
      {"role": "user", "text": "Run analysis A"},
      {"role": "agent", "text": "Real final analysis A."},
      {"role": "user", "text": "Quick question B"},
      {"role": "agent", "text": "Answer B."},
  ]


def test_late_call_does_not_restore_completion_over_newer_model_answer():
  trace = Trace(
      "t",
      "late-call-intermediate",
      [
          user("Run analysis A", "a"),
          user("Quick question B", "b"),
          reply("Answer B.", "root", "b"),
          row(
              "AGENT_COMPLETED",
              {"response": "Sub-agent intermediate summary."},
              agent="sub-agent",
              inv="a",
          ),
          reply("Fresh intermediate analysis.", "analyst", "a"),
          reply("call: fetch_data", "root", "a"),
      ],
  )

  conversation = _extract_conversation(trace)

  assert conversation == [
      {"role": "user", "text": "Run analysis A"},
      {"role": "agent", "text": "Fresh intermediate analysis."},
      {"role": "user", "text": "Quick question B"},
      {"role": "agent", "text": "Answer B."},
  ]


@pytest.mark.parametrize("adk", [False, True])
def test_idless_prompt_stops_unanswered_turn_late_scan(adk):
  attributes = {"adk": {}} if adk else None
  trace = Trace(
      "t",
      f"idless-boundary-{adk}",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q1 first"},
              inv="a",
              attributes=attributes,
          ),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q2 second"},
              inv="",
              attributes=attributes,
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Answer two here."},
              inv="a",
              attributes=attributes,
          ),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Q1 first"},
      {"role": "user", "text": "Q2 second"},
      {"role": "agent", "text": "Answer two here."},
  ]


@pytest.mark.parametrize(
    "completion_type",
    [
        "TOOL_COMPLETED",
        "TOOL_ERROR",
        "HITL_CONFIRMATION_REQUEST_COMPLETED",
    ],
)
def test_late_pause_completion_prevents_stray_resume_overwrite(
    completion_type,
):
  pause = {
      "adk": {
          "function_call_id": "f1",
          "pause_kind": "hitl_confirmation",
      }
  }
  trace = Trace(
      "t",
      "late-pause-completion",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report"},
              inv="a",
              attributes=pause,
          ),
          user("How many Tuesday orders?", "b"),
          reply("Five Tuesday orders.", "sales", "b"),
          row(
              completion_type,
              {"tool": "delete_report"},
              inv="a",
              attributes=pause,
          ),
          reply("The report was deleted.", "reports", "a"),
          row("AGENT_COMPLETED", {}, inv="a"),
          user("", "a"),
          reply("Resumed text.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "The report was deleted."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]


@pytest.mark.parametrize(
    "pause_type",
    ["TOOL_PAUSED", "HITL_CONFIRMATION_REQUEST"],
)
def test_late_pause_request_keeps_following_resume_pending(pause_type):
  pause = {
      "adk": {
          "function_call_id": "f1",
          "pause_kind": "hitl_confirmation",
      }
  }
  trace = Trace(
      "t",
      f"late-pause-{pause_type}",
      [
          user("Delete report A", "a"),
          user("How many Tuesday orders?", "b"),
          reply("Five Tuesday orders.", "sales", "b"),
          row(
              pause_type,
              {"tool": "delete_report"},
              inv="a",
              attributes=pause,
          ),
          reply("Waiting for approval.", "reports", "a"),
          user("", "a"),
          reply("The report was deleted.", "reports", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "The report was deleted."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]


def test_pause_without_visible_text_accepts_later_resume_answer():
  trace = Trace(
      "t",
      "pause-before-text",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report"},
              inv="a",
              attributes={"adk": {"function_call_id": "f1"}},
          ),
          user("How many Tuesday orders?", "b"),
          reply("Five Tuesday orders.", "sales", "b"),
          user("", "a"),
          reply(
              "Report A is now queued for deletion.",
              "reports",
              "a",
          ),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {
          "role": "agent",
          "text": "Report A is now queued for deletion.",
      },
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]


def test_earlier_empty_resume_keeps_session_history_and_opener():
  pause = {"adk": {"function_call_id": "f1"}}
  trace = Trace(
      "t",
      "overlapping-empty-resume",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report"},
              inv="a",
              attributes=pause,
          ),
          reply("Waiting for approval.", "reports", "a"),
          user("How many Tuesday orders?", "b"),
          reply("call: count_orders", "sales", "b"),
          user("", "a"),
          row(
              "HITL_CONFIRMATION_REQUEST_COMPLETED",
              {"tool": "delete_report"},
              inv="a",
              attributes=pause,
          ),
          reply("The report was deleted.", "reports", "a"),
          reply("call: count_orders", "sales", "b"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["first_question"] == "Delete report A"
  assert result["user_turns"] == 3
  assert result["conversation"] == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "The report was deleted."},
      {"role": "user", "text": "How many Tuesday orders?"},
  ]


def test_empty_completion_boundary_preserves_finished_answer_and_summary():
  completed_trace = Trace(
      "t",
      "empty-completion-boundary",
      [
          user("How many orders shipped?", "a"),
          reply("Twelve orders shipped.", "sales", "a"),
          user("", "a"),
          reply("Unrelated trailing text.", "root", "a"),
          row("AGENT_COMPLETED", {}, inv="a"),
      ],
  )
  summary_trace = Trace(
      "t",
      "scalar-summary",
      [
          user("How many orders shipped?"),
          row(
              "AGENT_COMPLETED",
              {"response": False, "text_summary": "Twelve orders shipped."},
              agent="sales",
          ),
      ],
  )

  completed = resolve_trace_responses([completed_trace])[0]
  summarized = resolve_trace_responses([summary_trace])[0]

  assert completed["response"] == "Twelve orders shipped."
  assert completed["conversation"][-1]["text"] == "Twelve orders shipped."
  assert summarized["response"] == "Twelve orders shipped."


def test_dropped_trailing_restore_rejects_wrapped_routing(
    monkeypatch,
):
  trace = Trace(
      "t",
      "routing-restore",
      [
          user("Help with my invoice"),
          reply("call: route_request", "coordinator"),
          user(""),
      ],
  )
  extraction = quality_report_module._ConversationExtraction(
      [{"role": "user", "text": "Help with my invoice"}],
      "text: 'billing'",
      "coordinator",
      True,
  )
  monkeypatch.setattr(
      quality_report_module,
      "_extract_conversation",
      lambda *args, **kwargs: extraction,
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == ""
  assert result["answered_by"] == "no_response"


@pytest.mark.parametrize("response", [float("nan"), 0])
def test_nontext_empty_response_uses_text_summary(response):
  trace = Trace(
      "t",
      "nontext-summary",
      [
          user("How many orders shipped?"),
          row(
              "AGENT_COMPLETED",
              {
                  "response": response,
                  "text_summary": "Twelve orders shipped.",
              },
              agent="sales",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Twelve orders shipped."
  assert result["answered_by"] == "sales"


def test_duplicate_pause_id_is_not_reopened_during_late_recovery():
  pause = {"adk": {"function_call_id": "f1", "pause_kind": "tool"}}
  spans = [
      user("Delete report A", "a"),
      user("How many Tuesday orders?", "b"),
      reply("Five Tuesday orders.", "sales", "b"),
      row(
          "TOOL_PAUSED",
          {"tool": "delete_report"},
          inv="a",
          attributes=pause,
      ),
      row(
          "TOOL_PAUSED",
          {"tool": "delete_report"},
          inv="a",
          attributes=pause,
      ),
      row(
          "TOOL_COMPLETED",
          {"tool": "delete_report"},
          inv="a",
          attributes=pause,
      ),
      reply("The report was deleted.", "reports", "a"),
      row("AGENT_COMPLETED", {}, inv="a"),
      user("", "a"),
      reply("Stray resumed text.", "root", "a"),
  ]

  assert _extract_conversation(Trace("t", "duplicate-pause", spans)) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "The report was deleted."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]

  request = row(
      "HITL_CONFIRMATION_REQUEST",
      {"tool": "delete_report"},
      attributes={"adk": {"function_call_id": "confirmation"}},
  )
  replay = [
      row(
          "TOOL_PAUSED",
          {"tool": "delete_report"},
          attributes={
              "adk": {
                  "function_call_id": "f1",
                  "pause_kind": "hitl_confirmation",
              }
          },
      ),
      row(
          "TOOL_PAUSED",
          {"tool": "delete_report"},
          attributes={
              "adk": {
                  "function_call_id": "f1",
                  "pause_kind": "hitl_confirmation",
              }
          },
      ),
      row(
          "TOOL_COMPLETED",
          {"tool": "delete_report"},
          attributes={
              "adk": {
                  "function_call_id": "f1",
                  "pause_kind": "hitl_confirmation",
              }
          },
      ),
      request,
  ]

  assert not quality_report_module._has_matching_tool_pause(
      replay,
      0,
      len(replay),
      frozenset(range(len(replay))),
      request,
      request_index=3,
  )


def test_parent_completion_guard_and_idless_boundary_regression():
  paused = [(None, "export", "reports-agent", True, "tool")]
  completion = row(
      "TOOL_COMPLETED",
      {"tool": "export"},
      attributes={"adk": {"pause_kind": "tool"}},
  )

  quality_report_module._apply_pause_completion_row(
      paused,
      completion,
      0,
      frozenset({0}),
      {},
  )

  assert paused == [(None, "export", "reports-agent", True, "tool")]

  spans = [
      user("Q1 first", "a"),
      user("Q2 second", ""),
      reply("Answer two here.", "root", "a"),
  ]
  assert _extract_conversation(Trace("t", "parent-guard", spans)) == [
      {"role": "user", "text": "Q1 first"},
      {"role": "user", "text": "Q2 second"},
      {"role": "agent", "text": "Answer two here."},
  ]
  cycle = {"cycle-a": "cycle-b", "cycle-b": "cycle-a"}
  assert quality_report_module._root_invocation("cycle-a", cycle) == "cycle-a"
  assert quality_report_module._root_invocation("cycle-b", cycle) == "cycle-a"


# Round 12b review regressions.
@pytest.mark.parametrize(
    ("answer_type", "is_a2a"),
    [("LLM_RESPONSE", False), ("A2A_INTERACTION", True)],
)
def test_orphan_child_prompt_matches_on_resolved_root(answer_type, is_a2a):
  child = {"adk": {"parent_invocation_id": "missing-root"}}
  answer = (
      _remote_reply(
          "Answer two from child.",
          "child-run",
          "missing-root",
      )
      if is_a2a
      else row(
          answer_type,
          {"response": "Answer two from child."},
          inv="child-run",
          attributes=child,
      )
  )
  trace = Trace(
      "t",
      f"orphan-child-{answer_type}",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q1 first question"},
              inv="first-run",
              attributes={"adk": {}},
          ),
          reply("Answer one here.", "root", "first-run"),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q2 second question"},
              inv="child-run",
              attributes=child,
          ),
          answer,
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Answer two from child."
  assert result["is_a2a"] is is_a2a
  if is_a2a:
    assert get_a2a_response(trace) == (
        "Answer two from child.",
        "remote-sales",
    )


def test_empty_completion_confirms_resume_window_model_answer():
  attributes = {"adk": {}}
  trace = Trace(
      "t",
      "empty-completion-confirms-resume",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Generate the report"},
              inv="report-run",
              attributes=attributes,
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Let me gather the data first."},
              inv="report-run",
              attributes=attributes,
          ),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": ""},
              inv="report-run",
              attributes=attributes,
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Here is the full report on sales."},
              inv="report-run",
              attributes=attributes,
          ),
          row(
              "AGENT_COMPLETED",
              {},
              inv="report-run",
              attributes=attributes,
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Here is the full report on sales."
  assert result["conversation"][-1] == {
      "role": "agent",
      "text": "Here is the full report on sales.",
  }


def test_late_hitl_dedupe_is_scoped_to_the_turn_invocation():
  trace = Trace(
      "t",
      "cross-invocation-hitl-dedupe",
      [
          user("Delete report A", "a"),
          user("Delete report B", "b"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report"},
              inv="b",
              attributes={
                  "adk": {
                      "function_call_id": "fb",
                      "pause_kind": "hitl_confirmation",
                  }
              },
          ),
          reply("Waiting for approval on B.", "reports", "b"),
          row(
              "HITL_CONFIRMATION_REQUEST",
              {"tool": "delete_report"},
              inv="a",
              attributes={"adk": {"function_call_id": "fa"}},
          ),
          reply("Waiting for approval on A.", "reports", "a"),
          user("", "a"),
          reply("Report A was deleted.", "reports", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "Report A was deleted."},
      {"role": "user", "text": "Delete report B"},
      {"role": "agent", "text": "Waiting for approval on B."},
  ]


def test_late_child_completion_closes_root_turn_pause():
  root = {"adk": {}}
  child = {
      "adk": {
          "parent_invocation_id": "a",
          "function_call_id": "f1",
          "pause_kind": "hitl_confirmation",
      }
  }
  trace = Trace(
      "t",
      "late-child-completion",
      [
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Run the child job"},
              inv="a",
              attributes=root,
          ),
          row(
              "TOOL_PAUSED",
              {"tool": "child"},
              agent="child",
              inv="c",
              attributes=child,
          ),
          reply("Waiting on child approval.", "root", "a"),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "How many Tuesday orders?"},
              inv="b",
              attributes=root,
          ),
          reply("Five Tuesday orders.", "sales", "b"),
          row(
              "TOOL_COMPLETED",
              {"tool": "child"},
              agent="child",
              inv="c",
              attributes=child,
          ),
          reply("Child run is complete now.", "root", "a"),
          row(
              "LLM_RESPONSE",
              {"response": "Child-only internal output."},
              agent="child",
              inv="c",
              attributes=child,
          ),
          row("AGENT_COMPLETED", {}, inv="a", attributes=root),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": ""},
              inv="a",
              attributes=root,
          ),
          reply("Stray resumed text here.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Run the child job"},
      {"role": "agent", "text": "Child run is complete now."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]


def test_pending_call_progress_is_stored_unwrapped():
  trace = Trace(
      "t",
      "wrapped-progress",
      [
          user("Look up the latest order total", "orders"),
          reply(
              "text: 'Let me look that up.' | call: search",
              "orders",
              "orders",
          ),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Look up the latest order total"},
      {"role": "agent", "text": "Let me look that up."},
  ]
  for encoded in (
      "text: 'billing' | call: transfer_to_agent",
      "other | call: run_python",
  ):
    encoded_trace = Trace(
        "t",
        "non-text-progress",
        [user("Route this request", "route"), reply(encoded, "root", "route")],
    )
    assert _extract_conversation(encoded_trace) == [
        {"role": "user", "text": "Route this request"}
    ]


def test_model_turn_answer_unwraps_text_without_sdk_parser(monkeypatch):
  monkeypatch.setattr(quality_report_module, "_parse_model_turn", None)

  assert (
      quality_report_module._model_turn_answer("text: 'billing'") == "billing"
  )


def test_sdk_empty_turn_does_not_fall_through_to_local_parser(monkeypatch):
  span = row(
      "AGENT_COMPLETED",
      {"response": "Visible text rejected by the SDK parser."},
  )
  monkeypatch.setattr(
      quality_report_module,
      "_turn_answer",
      lambda unused: ("empty", None),
  )

  assert quality_report_module._span_turn_answer(span) == ("empty", None)


# Exact Round 13 maintainer repros and hardening checks.
def test_main_call_clears_completed_fallback_before_resume():
  trace = Trace(
      "t",
      "main-call-resume",
      [
          user("Run analysis A", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Sub-agent intermediate summary."},
              agent="sub-agent",
              inv="a",
          ),
          reply("call: fetch_data", "root", "a"),
          user("", "a"),
          reply("Real final analysis A.", "analyst", "a"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Real final analysis A."
  assert result["answered_by"] == "analyst"
  assert result["conversation"] == [
      {"role": "user", "text": "Run analysis A"},
      {"role": "agent", "text": "Real final analysis A."},
  ]


def test_main_transfer_replaces_coordinator_preamble_with_completion():
  trace = Trace(
      "t",
      "main-transfer-completion",
      [
          user("Prepare the sales report", "a"),
          reply("I will ask the sales specialist.", "coordinator", "a"),
          reply("call: transfer_to_agent", "coordinator", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "The full sales report is ready."},
              agent="sales-specialist",
              inv="a",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]
  conversation = _extract_conversation(trace)

  assert result["response"] == "The full sales report is ready."
  assert result["answered_by"] == "sales-specialist"
  assert conversation == [
      {"role": "user", "text": "Prepare the sales report"},
      {"role": "agent", "text": "The full sales report is ready."},
  ]


def test_late_empty_completion_confirms_only_adk_model_answer():
  def report_trace(name, attributes):
    return Trace(
        "t",
        name,
        [
            row(
                "USER_MESSAGE_RECEIVED",
                {"text": "Generate the report"},
                inv="a",
                attributes=attributes,
            ),
            row(
                "LLM_RESPONSE",
                {"response": "Let me gather the data first."},
                inv="a",
                attributes=attributes,
            ),
            row(
                "USER_MESSAGE_RECEIVED",
                {"text": ""},
                inv="a",
                attributes=attributes,
            ),
            row(
                "USER_MESSAGE_RECEIVED",
                {"text": "How many Tuesday orders?"},
                inv="b",
                attributes=attributes,
            ),
            row(
                "LLM_RESPONSE",
                {"response": "Five Tuesday orders."},
                inv="b",
                attributes=attributes,
            ),
            row(
                "LLM_RESPONSE",
                {"response": "Here is the full report on sales."},
                inv="a",
                attributes=attributes,
            ),
            row(
                "AGENT_COMPLETED",
                {},
                inv="a",
                attributes=attributes,
            ),
        ],
    )

  adk_result = resolve_trace_responses(
      [report_trace("late-adk-completion", {"adk": {}})]
  )[0]
  plain_result = resolve_trace_responses(
      [report_trace("late-plain-completion", None)]
  )[0]

  assert adk_result["conversation"] == [
      {"role": "user", "text": "Generate the report"},
      {"role": "agent", "text": "Here is the full report on sales."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]
  assert plain_result["conversation"] == [
      {"role": "user", "text": "Generate the report"},
      {"role": "agent", "text": "Let me gather the data first."},
      {"role": "user", "text": "How many Tuesday orders?"},
      {"role": "agent", "text": "Five Tuesday orders."},
  ]


def test_late_pause_from_another_turn_does_not_reopen_completed_turn():
  pause_a = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  pause_b = {"adk": {"function_call_id": "fb", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "late-cross-turn-pause",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report"},
              inv="a",
              attributes=pause_a,
          ),
          reply("Still waiting for approval on A.", "reports", "a"),
          user("Q3 how many orders?", "c"),
          reply("Twelve orders.", "sales", "c"),
          user("Prepare report B", "b"),
          reply("Still waiting for approval on B.", "reports", "b"),
          user("", "a"),
          row(
              "TOOL_COMPLETED",
              {"tool": "delete_report"},
              inv="a",
              attributes=pause_a,
          ),
          reply("Report A was deleted.", "reports", "a"),
          row("AGENT_COMPLETED", {}, inv="a"),
          row(
              "TOOL_PAUSED",
              {"tool": "prepare_report"},
              inv="b",
              attributes=pause_b,
          ),
          user("", "a"),
          reply("Stray resumed text.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "Report A was deleted."},
      {"role": "user", "text": "Q3 how many orders?"},
      {"role": "agent", "text": "Twelve orders."},
      {"role": "user", "text": "Prepare report B"},
      {"role": "agent", "text": "Still waiting for approval on B."},
  ]


def test_late_pause_replay_persists_into_later_resume():
  pause = {"adk": {"function_call_id": "fb", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "turn-local-late-pause",
      [
          user("Prepare report B", "b"),
          user("Q2 how many orders?", "a"),
          reply("Twelve orders.", "sales", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "prepare_report"},
              inv="b",
              attributes=pause,
          ),
          user("", "b"),
          reply("Report B is ready.", "reports", "b"),
          user("", "b"),
          reply("Stray resumed text.", "root", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Prepare report B"},
      {"role": "agent", "text": "Stray resumed text."},
      {"role": "user", "text": "Q2 how many orders?"},
      {"role": "agent", "text": "Twelve orders."},
  ]


def test_concurrent_approval_turns_each_keep_their_final_answer():
  pause_a = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  pause_b = {"adk": {"function_call_id": "fb", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "concurrent-approval-turns",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_a"},
              inv="a",
              attributes=pause_a,
          ),
          reply("Still waiting for approval on A.", "reports", "a"),
          user("Delete report B", "b"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_b"},
              inv="b",
              attributes=pause_b,
          ),
          reply("Still waiting for approval on B.", "reports", "b"),
          user("", "a"),
          reply("Still waiting for approval on A.", "reports", "a"),
          user("", "b"),
          row(
              "TOOL_COMPLETED",
              {"tool": "delete_report_b"},
              inv="b",
              attributes=pause_b,
          ),
          reply("Report B was deleted.", "reports", "b"),
          row("AGENT_COMPLETED", {}, inv="b"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_a"},
              inv="a",
              attributes=pause_a,
          ),
          user("", "b"),
          reply("Still waiting for approval on B.", "reports", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "Still waiting for approval on A."},
      {"role": "user", "text": "Delete report B"},
      {"role": "agent", "text": "Report B was deleted."},
  ]


def test_child_prompt_stops_parent_late_recovery():
  child = {"adk": {"parent_invocation_id": "root"}}
  trace = Trace(
      "t",
      "child-prompt-boundary",
      [
          user("Q1 from root", "root"),
          row("INVOCATION_STARTING", {}, inv="child", attributes=child),
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q2 from child"},
              inv="child",
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Answer to Q2 only."},
              inv="child",
          ),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Q1 from root"},
      {"role": "user", "text": "Q2 from child"},
      {"role": "agent", "text": "Answer to Q2 only."},
  ]


@pytest.mark.parametrize("event_type", ["LLM_RESPONSE", "AGENT_COMPLETED"])
def test_promptless_current_run_must_follow_latest_prompt(event_type):
  def unprompted_response(text):
    return row(event_type, {"response": text}, agent="root", inv="resume")

  trace = Trace(
      "t",
      "promptless-ordering",
      [
          user("Q1 from the earlier run", "a"),
          unprompted_response("Earlier run started."),
          user("Q2 is the latest prompt", "b"),
          unprompted_response("Earlier run finished late."),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["question"] == "Q2 is the latest prompt"
  assert result["response"] == ""
  assert result["answered_by"] == "no_response"
  assert result["conversation"] == [
      {"role": "user", "text": "Q1 from the earlier run"},
      {"role": "agent", "text": "Earlier run started."},
      {"role": "user", "text": "Q2 is the latest prompt"},
  ]


def test_idless_prompts_keep_shared_invocation_answers():
  trace = Trace(
      "t",
      "idless-prompts-shared-invocation",
      [
          user("Q1", None),
          reply("Answer one.", "root", "shared"),
          user("Q2", None),
          reply("Answer two.", "root", "shared"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Answer two."
  assert result["answered_by"] == "root"
  assert result["conversation"] == [
      {"role": "user", "text": "Q1"},
      {"role": "agent", "text": "Answer one."},
      {"role": "user", "text": "Q2"},
      {"role": "agent", "text": "Answer two."},
  ]


def test_idless_prompt_keeps_answer_after_invocation_start():
  trace = Trace(
      "t",
      "start-before-idless-prompt",
      [
          row("INVOCATION_STARTING", {}, inv="x"),
          user("Q1", None),
          reply("Answer one.", "root", "x"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Answer one."
  assert result["answered_by"] == "root"
  assert result["conversation"] == []
  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Q1"},
      {"role": "agent", "text": "Answer one."},
  ]


def test_pre_prompt_other_root_is_excluded_from_headline_and_conversation():
  trace = Trace(
      "t",
      "other-root-start-before-prompt",
      [
          row("INVOCATION_STARTING", {}, inv="x"),
          user("Q1", "user-turn"),
          reply("Answer one.", "root", "x"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == ""
  assert result["answered_by"] == "no_response"
  assert result["conversation"] == []
  assert _extract_conversation(trace) == [{"role": "user", "text": "Q1"}]


def test_promptless_answer_after_latest_prompt_survives_empty_resume():
  trace = Trace(
      "t",
      "promptless-answer-after-empty-resume",
      [
          user("Q0", "z"),
          reply("Zero answer.", "root", "z"),
          user("Q", "b"),
          reply("Started work.", "root", "resume"),
          user("", "b"),
          reply("Finished work.", "root", "resume"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Finished work."
  assert result["answered_by"] == "root"
  assert result["conversation"] == [
      {"role": "user", "text": "Q0"},
      {"role": "agent", "text": "Zero answer."},
      {"role": "user", "text": "Q"},
      {"role": "agent", "text": "Finished work."},
  ]


def test_pre_prompt_other_root_pause_does_not_leak_into_later_turn():
  trace = Trace(
      "t",
      "pre-prompt-other-root-pause",
      [
          user("Q1", "a"),
          reply("Earlier run started.", "root", "resume"),
          user("Q2", "b"),
          row(
              "TOOL_PAUSED",
              {"tool": "approve"},
              inv="resume",
              attributes={"adk": {"pause_kind": "hitl_confirmation"}},
          ),
          reply("Answer B.", "other", "b"),
          user("", "b"),
          reply("Later B text.", "other", "b"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Answer B."
  assert result["answered_by"] == "other"
  assert result["conversation"] == [
      {"role": "user", "text": "Q1"},
      {"role": "agent", "text": "Earlier run started."},
      {"role": "user", "text": "Q2"},
      {"role": "agent", "text": "Answer B."},
  ]


@pytest.mark.parametrize(
    "event_type,attributes,summary,expected_response,expected_agent",
    [
        (
            "AGENT_RESPONSE",
            {},
            "text: 'Hi there friend'",
            "text: 'Hi there friend'",
            "support",
        ),
        ("AGENT_RESPONSE", {}, "call: support", "", "no_response"),
        (
            "LLM_RESPONSE",
            {"writer": {"name": "sdk"}},
            "text: 'Hi there friend'",
            "text: 'Hi there friend'",
            "support",
        ),
        (
            "LLM_RESPONSE",
            {"writer": {"name": "sdk"}},
            "call: support",
            "",
            "no_response",
        ),
    ],
)
def test_sdk_literal_summary_rows_stay_verbatim(
    event_type,
    attributes,
    summary,
    expected_response,
    expected_agent,
):
  response = row(
      event_type,
      {"response": None, "text_summary": summary},
      agent="support",
      inv="a",
      attributes=attributes,
  )
  sequential = Trace("t", "literal-summary-main", [user("Q", "a"), response])
  interleaved = Trace(
      "t",
      "literal-summary-late",
      [
          user("Q", "a"),
          user("Other question", "b"),
          reply("Other answer.", "other", "b"),
          response,
      ],
  )

  result = resolve_trace_responses([sequential])[0]

  assert quality_report_module._span_turn_answer(response) == (
      "answer",
      summary,
  )
  assert result["response"] == expected_response
  assert result["answered_by"] == expected_agent
  assert get_responding_agent(sequential) == "support"
  assert _extract_conversation(sequential) == [
      {"role": "user", "text": "Q"},
      {"role": "agent", "text": summary},
  ]
  assert _extract_conversation(interleaved) == [
      {"role": "user", "text": "Q"},
      {"role": "agent", "text": summary},
      {"role": "user", "text": "Other question"},
      {"role": "agent", "text": "Other answer."},
  ]


@pytest.mark.parametrize(
    "request_type,completion_type,pause_kind",
    [
        (
            "HITL_CONFIRMATION_REQUEST",
            "HITL_CONFIRMATION_REQUEST_COMPLETED",
            "hitl_confirmation",
        ),
        (
            "HITL_CREDENTIAL_REQUEST",
            "HITL_CREDENTIAL_REQUEST_COMPLETED",
            "hitl_credential",
        ),
        (
            "HITL_INPUT_REQUEST",
            "HITL_INPUT_REQUEST_COMPLETED",
            "hitl_input",
        ),
    ],
)
@pytest.mark.parametrize("request_first", [False, True])
def test_main_hitl_dedupe_is_scoped_to_turn_root(
    request_type, completion_type, pause_kind, request_first
):
  pause_a = row(
      "TOOL_PAUSED",
      {"tool": "approve"},
      inv="a",
      attributes={"adk": {"pause_kind": pause_kind}},
  )
  request_b = row(request_type, {"tool": "approve"}, inv="b")
  pause_rows = [request_b, pause_a] if request_first else [pause_a, request_b]
  trace = Trace(
      "t",
      f"main-root-hitl-{pause_kind}-{request_first}",
      [
          user("Delete report A", "a"),
          user("Delete report B", "b"),
          *pause_rows,
          reply("Waiting for approval on B.", "reports", "b"),
          user("", "b"),
          row(completion_type, {"tool": "approve"}, inv="b"),
          reply("Report B deleted.", "reports", "b"),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Report B deleted."
  assert result["answered_by"] == "reports"
  assert result["conversation"] == [
      {"role": "user", "text": "Delete report A"},
      {"role": "user", "text": "Delete report B"},
      {"role": "agent", "text": "Report B deleted."},
  ]


@pytest.mark.parametrize(
    "summary,expected",
    [
        ("text: 'Checking.' | call: fetch_data", ""),
        ("text: 'Final answer here.'", "Final answer here."),
    ],
)
def test_llm_null_response_summary_uses_local_turn_parser(summary, expected):
  response = row(
      "LLM_RESPONSE",
      {"response": None, "text_summary": summary},
      agent="analyst",
      inv="a",
  )
  sequential = Trace("t", "null-summary-main", [user("Q", "a"), response])
  interleaved = Trace(
      "t",
      "null-summary-late",
      [
          user("Q", "a"),
          user("Other question", "b"),
          reply("Other answer.", "other", "b"),
          response,
      ],
  )

  result = resolve_trace_responses([sequential])[0]
  conversation = _extract_conversation(sequential)
  late_conversation = _extract_conversation(interleaved)

  assert result["response"] == expected
  assert get_responding_agent(sequential) == (
      "analyst" if expected else "no_response"
  )
  expected_main = [{"role": "user", "text": "Q"}]
  expected_late = [{"role": "user", "text": "Q"}]
  if expected:
    expected_main.append({"role": "agent", "text": expected})
    expected_late.append({"role": "agent", "text": expected})
  expected_late.extend(
      [
          {"role": "user", "text": "Other question"},
          {"role": "agent", "text": "Other answer."},
      ]
  )
  assert conversation == expected_main
  assert late_conversation == expected_late


def test_late_call_clears_main_completed_fallback():
  trace = Trace(
      "t",
      "late-call-clears-main-completion",
      [
          user("Run A", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Intermediate summary."},
              agent="analyst",
              inv="a",
          ),
          user("Question B", "b"),
          reply("Answer B.", "other", "b"),
          reply("call: fetch_data", "analyst", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Run A"},
      {"role": "user", "text": "Question B"},
      {"role": "agent", "text": "Answer B."},
  ]


@pytest.mark.parametrize(
    "completion_type,pause_kind",
    [
        ("TOOL_COMPLETED", "tool"),
        ("HITL_CONFIRMATION_REQUEST_COMPLETED", "hitl_confirmation"),
        ("HITL_CREDENTIAL_REQUEST_COMPLETED", "hitl_credential"),
        ("HITL_INPUT_REQUEST_COMPLETED", "hitl_input"),
    ],
)
def test_other_root_idless_completion_does_not_close_turn_pause(
    completion_type, pause_kind
):
  pause = {"adk": {"pause_kind": pause_kind}}
  trace = Trace(
      "t",
      f"other-root-idless-{completion_type}",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "approve"},
              inv="a",
              attributes=pause,
          ),
          reply("Waiting for approval on A.", "reports", "a"),
          user("Question B", "b"),
          row(completion_type, {"tool": "approve"}, inv="b"),
          reply("Answer B.", "other", "b"),
          user("", "a"),
          reply("First resumed answer A.", "reports", "a"),
          user("", "a"),
          reply("Final resumed answer A.", "reports", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "Final resumed answer A."},
      {"role": "user", "text": "Question B"},
      {"role": "agent", "text": "Answer B."},
  ]


def test_main_call_allows_completed_answer_after_empty_resume():
  trace = Trace(
      "t",
      "main-call-empty-resume-completion",
      [
          user("Run analysis A", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Intermediate summary."},
              agent="sub-agent",
              inv="a",
          ),
          reply("call: fetch_data", "root", "a"),
          user("", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Real final analysis A."},
              agent="analyst",
              inv="a",
          ),
      ],
  )

  result = resolve_trace_responses([trace])[0]

  assert result["response"] == "Real final analysis A."
  assert result["answered_by"] == "analyst"
  assert result["conversation"] == [
      {"role": "user", "text": "Run analysis A"},
      {"role": "agent", "text": "Real final analysis A."},
  ]


def test_null_response_keeps_call_shaped_summary_literal():
  completion = row(
      "AGENT_COMPLETED",
      {"response": None, "text_summary": "call: support"},
      agent="support",
  )

  assert quality_report_module._span_turn_answer(completion) == (
      "answer",
      "call: support",
  )


def test_sdk_answer_survives_summary_postcheck_failure(monkeypatch):
  sdk_called = False

  def flaky_mapping(content):
    if sdk_called:
      raise RuntimeError("summary post-check failed")
    return content

  def sdk_answer(unused):
    nonlocal sdk_called
    sdk_called = True
    return "answer", "SDK-classified answer."

  span = row("AGENT_COMPLETED", {"response": "Local fallback."})
  monkeypatch.setattr(quality_report_module, "_as_get_mapping", flaky_mapping)
  monkeypatch.setattr(quality_report_module, "_turn_answer", sdk_answer)

  assert quality_report_module._span_turn_answer(span) == (
      "answer",
      "SDK-classified answer.",
  )


def test_conversation_builds_invocation_parents_once(monkeypatch):
  calls = 0
  invocation_parents = quality_report_module._invocation_parents

  def counted(spans):
    nonlocal calls
    calls += 1
    return invocation_parents(spans)

  monkeypatch.setattr(quality_report_module, "_invocation_parents", counted)
  trace = Trace(
      "t",
      "single-parent-map",
      [
          user("First question", "a"),
          reply("First answer.", "root", "a"),
          user("Second question", "b"),
          reply("Second answer.", "root", "b"),
      ],
  )

  _extract_conversation(trace)

  assert calls == 1


# Exact Round 13 first-fix-pass repros.
def test_late_resume_uses_last_model_answer():
  trace = Trace(
      "t",
      "late-resume-last-answer",
      [
          user("Start A", "a"),
          reply("Ok then.", "root", "a"),
          user("", "r1"),
          user("Q2 now", "c"),
          reply("Partial work.", "root", "r1"),
          reply("Final r1 answer.", "root", "r1"),
          reply("Twelve orders.", "sales", "c"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Start A"},
      {"role": "agent", "text": "Final r1 answer."},
      {"role": "user", "text": "Q2 now"},
      {"role": "agent", "text": "Twelve orders."},
  ]


def test_late_root_answer_replaces_completed_fallback():
  trace = Trace(
      "t",
      "late-root-after-completed-fallback",
      [
          user("Run A", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Sub summary text."},
              agent="sub",
              inv="a",
          ),
          user("Q B", "b"),
          reply("Real final A.", "root", "a"),
          reply("B answer here.", "root", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": "Real final A."},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B answer here."},
  ]


def test_late_tool_completion_persists_for_same_root():
  pause = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "late-completion-persists",
      [
          user("Delete A", "a"),
          row("TOOL_PAUSED", {"tool": "d"}, inv="a", attributes=pause),
          reply("Waiting for A.", "root", "a"),
          user("Q2", "c"),
          row("TOOL_COMPLETED", {"tool": "d"}, inv="a", attributes=pause),
          reply("Twelve orders.", "sales", "c"),
          user("", "a"),
          reply("Report A deleted.", "root", "a"),
          user("", "a"),
          reply("Stray resumed text.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete A"},
      {"role": "agent", "text": "Report A deleted."},
      {"role": "user", "text": "Q2"},
      {"role": "agent", "text": "Twelve orders."},
  ]


def test_child_pause_from_other_root_does_not_leak():
  child = {
      "adk": {
          "parent_invocation_id": "a",
          "function_call_id": "fc",
          "pause_kind": "tool",
      }
  }
  trace = Trace(
      "t",
      "other-root-child-pause",
      [
          user("Do A", "a"),
          reply("A done now.", "root", "a"),
          user("Do B", "b"),
          reply("B answer here.", "root", "b"),
          row("TOOL_PAUSED", {"tool": "x"}, inv="a-child", attributes=child),
          user("", "b"),
          reply("Stray B text.", "root", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Do A"},
      {"role": "agent", "text": "A done now."},
      {"role": "user", "text": "Do B"},
      {"role": "agent", "text": "B answer here."},
  ]


@pytest.mark.parametrize("response", [float("nan"), False, 0])
def test_empty_scalar_response_keeps_call_summary_literal(response):
  completion = row(
      "AGENT_COMPLETED",
      {"response": response, "text_summary": "call: support"},
      agent="support",
  )

  assert quality_report_module._span_turn_answer(completion) == (
      "answer",
      "call: support",
  )


# Exact Round 13 second-fix-pass repros.
def test_main_resume_answer_is_not_treated_as_completion_confirmation():
  trace = Trace(
      "t",
      "main-resume-answer-not-confirmed",
      [
          user("Start A", "a"),
          reply("Ok then.", "root", "a"),
          user("", "r1"),
          reply("Partial work.", "root", "r1"),
          user("Q2 now", "c"),
          reply("Final r1 answer.", "root", "r1"),
          reply("Twelve orders.", "sales", "c"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Start A"},
      {"role": "agent", "text": "Final r1 answer."},
      {"role": "user", "text": "Q2 now"},
      {"role": "agent", "text": "Twelve orders."},
  ]


def test_late_call_resets_main_model_answer_confirmation():
  adk = {"adk": {}}
  trace = Trace(
      "t",
      "late-call-resets-confirmation",
      [
          user("Run A", "a"),
          row(
              "LLM_RESPONSE",
              {"response": "First A."},
              inv="a",
              attributes=adk,
          ),
          row("AGENT_COMPLETED", {}, inv="a", attributes=adk),
          user("Q B", "b"),
          row(
              "LLM_RESPONSE",
              {"response": "call: more"},
              inv="a",
              attributes=adk,
          ),
          row(
              "LLM_RESPONSE",
              {"response": "Second A."},
              inv="a",
              attributes=adk,
          ),
          reply("B ans.", "root", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": "Second A."},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B ans."},
  ]


def test_subagent_completion_does_not_confirm_root_model_answer():
  trace = Trace(
      "t",
      "subagent-completion-not-root-confirmation",
      [
          user("Run A", "a"),
          reply("Partial A.", "root", "a"),
          row(
              "AGENT_COMPLETED",
              {"response": "Sub summary."},
              agent="sub",
              inv="a",
          ),
          user("Q B", "b"),
          reply("Real final A.", "root", "a"),
          reply("B answer.", "root", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": "Real final A."},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B answer."},
  ]


def test_unprompted_resume_invocation_can_complete_turn_pause():
  pause = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "unprompted-resume-completion",
      [
          user("Delete A", "a"),
          row("TOOL_PAUSED", {"tool": "d"}, inv="a", attributes=pause),
          reply("Waiting for approval.", "root", "a"),
          row("TOOL_COMPLETED", {"tool": "d"}, inv="r1", attributes=pause),
          reply("Deleted A.", "root", "r1"),
          user("", "a"),
          reply("Stray resumed text.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete A"},
      {"role": "agent", "text": "Deleted A."},
  ]


def test_same_root_late_pause_persists_until_late_completion():
  pause = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "same-root-late-pause-persists",
      [
          user("Do A", "a"),
          user("Q B", "b"),
          reply("B ans.", "sales", "b"),
          row("TOOL_PAUSED", {"tool": "d"}, inv="a", attributes=pause),
          reply("Waiting for A.", "root", "a"),
          user("", "a"),
          reply("Still waiting.", "root", "a"),
          user("", "a"),
          row("TOOL_COMPLETED", {"tool": "d"}, inv="a", attributes=pause),
          reply("Final A.", "root", "a"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Do A"},
      {"role": "agent", "text": "Final A."},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B ans."},
  ]


def test_interleaved_turn_clears_resolved_prompt_pending_state():
  pause_a = {"adk": {"function_call_id": "fa", "pause_kind": "tool"}}
  pause_b = {"adk": {"function_call_id": "fb", "pause_kind": "tool"}}
  trace = Trace(
      "t",
      "interleaved-resolved-prompt-state",
      [
          user("Delete report A", "a"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_a"},
              inv="a",
              attributes=pause_a,
          ),
          reply("Still waiting for approval on A.", "reports", "a"),
          user("Delete report B", "b"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_b"},
              inv="b",
              attributes=pause_b,
          ),
          reply("Still waiting for approval on B.", "reports", "b"),
          user("", "a"),
          reply("Still waiting for approval on A.", "reports", "a"),
          user("", "b"),
          user("Control question", "control"),
          reply("Control answer.", "control", "control"),
          row(
              "TOOL_COMPLETED",
              {"tool": "delete_report_b"},
              inv="b",
              attributes=pause_b,
          ),
          reply("Report B was deleted.", "reports", "b"),
          row("AGENT_COMPLETED", {}, inv="b"),
          row(
              "TOOL_PAUSED",
              {"tool": "delete_report_a"},
              inv="a",
              attributes=pause_a,
          ),
          user("", "b"),
          user("", "b"),
          reply("Still waiting for approval on B.", "reports", "b"),
      ],
  )

  assert _extract_conversation(trace) == [
      {"role": "user", "text": "Delete report A"},
      {"role": "agent", "text": "Still waiting for approval on A."},
      {"role": "user", "text": "Delete report B"},
      {"role": "agent", "text": "Report B was deleted."},
      {"role": "user", "text": "Control question"},
      {"role": "agent", "text": "Control answer."},
  ]


@pytest.mark.parametrize("parser_mode", ["missing", "raising"])
def test_local_parser_keeps_empty_response_call_summary_literal(
    monkeypatch, parser_mode
):
  if parser_mode == "missing":
    monkeypatch.setattr(quality_report_module, "_turn_answer", None)
  else:

    def raise_from_sdk(unused):
      raise ValueError("unsupported completion")

    monkeypatch.setattr(quality_report_module, "_turn_answer", raise_from_sdk)
  completion = row(
      "AGENT_COMPLETED",
      {"response": None, "text_summary": "call: support"},
      agent="support",
  )

  assert quality_report_module._span_turn_answer(completion) == (
      "answer",
      "call: support",
  )


# Exact Round 13 third-fix-pass repros.
def test_late_empty_adk_completions_match_sequential_pipeline_twin():
  adk = {"adk": {}}
  a_rows = [
      row(
          "LLM_RESPONSE",
          {"response": "Step one output here."},
          agent="writer",
          inv="a",
          attributes=adk,
      ),
      row(
          "AGENT_COMPLETED",
          {},
          agent="writer",
          inv="a",
          attributes=adk,
      ),
      row(
          "LLM_RESPONSE",
          {"response": "Step two final output."},
          agent="reviewer",
          inv="a",
          attributes=adk,
      ),
      row(
          "AGENT_COMPLETED",
          {},
          agent="reviewer",
          inv="a",
          attributes=adk,
      ),
      row(
          "AGENT_COMPLETED",
          {},
          agent="root",
          inv="a",
          attributes=adk,
      ),
  ]
  interleaved = Trace(
      "t",
      "late-empty-adk-pipeline",
      [
          user("Run pipeline", "a"),
          *a_rows[:2],
          row(
              "USER_MESSAGE_RECEIVED",
              {"text": "Q B"},
              inv="b",
              attributes=adk,
          ),
          *a_rows[2:],
          row(
              "LLM_RESPONSE",
              {"response": "B answer here."},
              inv="b",
              attributes=adk,
          ),
      ],
  )
  twin = Trace(
      "t",
      "sequential-empty-adk-pipeline",
      [user("Run pipeline", "a"), *a_rows],
  )

  expected = "Step two final output."
  assert resolve_trace_responses([interleaved])[0]["conversation"] == [
      {"role": "user", "text": "Run pipeline"},
      {"role": "agent", "text": expected},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B answer here."},
  ]
  assert _extract_conversation(twin) == [
      {"role": "user", "text": "Run pipeline"},
      {"role": "agent", "text": expected},
  ]


def test_late_trailing_text_matches_sequential_completed_answer_twin():
  a_rows = [
      reply("First answer here.", "r", "a"),
      row(
          "AGENT_COMPLETED",
          {"response": "First answer here."},
          agent="r",
          inv="a",
      ),
      reply("Trailing text here.", "r", "a"),
  ]
  interleaved = Trace(
      "t",
      "late-trailing-after-completion",
      [
          user("Run A", "a"),
          *a_rows[:2],
          user("Q B", "b"),
          a_rows[2],
          reply("B ans here.", "s", "b"),
      ],
  )
  twin = Trace(
      "t",
      "sequential-trailing-after-completion",
      [user("Run A", "a"), *a_rows],
  )

  expected = "Trailing text here."
  assert _extract_conversation(interleaved) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": expected},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B ans here."},
  ]
  assert resolve_trace_responses([twin])[0]["response"] == expected


def test_each_late_model_answer_can_replace_the_previous_answer():
  prefix = [
      user("Run A", "a"),
      reply("Draft answer one.", "r", "a"),
      row(
          "AGENT_COMPLETED",
          {"response": "Draft answer one."},
          agent="r",
          inv="a",
      ),
      reply("Revised answer two.", "r", "a"),
  ]
  interleaved = Trace(
      "t",
      "multiple-late-model-answers",
      prefix
      + [
          user("Q B", "b"),
          reply("Final answer three.", "r", "a"),
          reply("B answer here.", "s", "b"),
      ],
  )
  twin = Trace(
      "t",
      "sequential-multiple-model-answers",
      prefix + [reply("Final answer three.", "r", "a")],
  )

  expected = "Final answer three."
  assert _extract_conversation(interleaved) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": expected},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B answer here."},
  ]
  assert _extract_conversation(twin) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": expected},
  ]


def test_late_llm_null_response_does_not_use_literal_call_summary():
  call_summary = row(
      "LLM_RESPONSE",
      {"response": None, "text_summary": "call: fetch_data"},
      inv="a",
  )
  interleaved = Trace(
      "t",
      "late-llm-call-summary",
      [
          user("Run A", "a"),
          reply("Here is the draft answer.", "r", "a"),
          user("Q B", "b"),
          call_summary,
          reply("B answer here.", "s", "b"),
      ],
  )
  twin = Trace(
      "t",
      "sequential-llm-call-summary",
      [
          user("Run A", "a"),
          reply("Here is the draft answer.", "r", "a"),
          call_summary,
      ],
  )

  expected = "Here is the draft answer."
  assert _extract_conversation(interleaved) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": expected},
      {"role": "user", "text": "Q B"},
      {"role": "agent", "text": "B answer here."},
  ]
  assert _extract_conversation(twin) == [
      {"role": "user", "text": "Run A"},
      {"role": "agent", "text": expected},
  ]
