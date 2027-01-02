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

"""Tests for BigFrames evaluator."""

import itertools
import sys
from types import MappingProxyType
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics.bigframes_evaluator import BigFramesEvaluator
from bigquery_agent_analytics.evaluators import DEFAULT_ENDPOINT


class TestBigFramesEvaluatorInit:
  """Tests for BigFramesEvaluator initialization."""

  def test_default_endpoint(self):
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
    )
    assert ev.endpoint == DEFAULT_ENDPOINT
    assert ev.connection_id is None
    assert ev.table_id == "agent_events"

  def test_custom_endpoint(self):
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        endpoint="gemini-2.5-pro",
    )
    assert ev.endpoint == "gemini-2.5-pro"

  @pytest.mark.parametrize(
      ("raw_conn", "expected"),
      [
          ("us.my-conn", "us.my-conn"),
          ("  us.my-conn  ", "us.my-conn"),
          ("", None),
          ("   ", None),
          ("\t\n", None),
      ],
  )
  def test_connection_normalization(self, raw_conn, expected):
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        connection_id=raw_conn,
    )
    assert ev.connection_id == expected

  def test_custom_table(self):
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        table_id="custom_events",
    )
    assert ev.table_id == "custom_events"

  def test_generation_options(self):
    model_params = {"generationConfig": {"temperature": 0}}
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        model_params=model_params,
        location=" asia-south1 ",
    )
    model_params["generationConfig"]["temperature"] = 1

    assert ev.model_params == {"generationConfig": {"temperature": 0}}
    assert ev.model_params is not model_params
    assert (
        ev.model_params["generationConfig"]
        is not model_params["generationConfig"]
    )
    assert ev.location == "asia-south1"

  def test_accepts_non_dict_model_params_mapping(self):
    model_params = MappingProxyType({"generationConfig": {"temperature": 0}})

    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        model_params=model_params,
    )

    assert ev.model_params == dict(model_params)
    assert isinstance(ev.model_params, dict)

  def test_normalizes_nested_model_params_mapping(self):
    model_params = {
        "generationConfig": MappingProxyType({"temperature": 0}),
        "safetySettings": [
            MappingProxyType({"category": "HARM_CATEGORY_HATE_SPEECH"})
        ],
        "tools": (MappingProxyType({"googleSearch": True}),),
    }

    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        model_params=model_params,
    )

    assert ev.model_params == {
        "generationConfig": {"temperature": 0},
        "safetySettings": [{"category": "HARM_CATEGORY_HATE_SPEECH"}],
        "tools": ({"googleSearch": True},),
    }
    assert type(ev.model_params["generationConfig"]) is dict
    assert (
        ev.model_params["generationConfig"]
        is not model_params["generationConfig"]
    )

    safety_settings = ev.model_params["safetySettings"]
    assert type(safety_settings) is list
    assert type(safety_settings[0]) is dict
    assert safety_settings is not model_params["safetySettings"]
    assert safety_settings[0] is not model_params["safetySettings"][0]

    tools = ev.model_params["tools"]
    assert type(tools) is tuple
    assert type(tools[0]) is dict
    assert tools is not model_params["tools"]
    assert tools[0] is not model_params["tools"][0]

  @pytest.mark.parametrize(
      ("argument", "value"),
      [
          ("model_params", []),
          ("model_params", "temperature=0"),
          ("location", 123),
          ("location", ["US"]),
      ],
  )
  def test_rejects_invalid_generation_options(self, argument, value):
    kwargs = {"project_id": "proj", "dataset_id": "ds", argument: value}
    with pytest.raises(TypeError, match=argument):
      BigFramesEvaluator(**kwargs)

  @pytest.mark.parametrize(
      ("argument", "value"),
      [
          ("project_id", "proj`x"),
          ("dataset_id", "ds.name"),
          ("table_id", "events` WHERE TRUE"),
      ],
  )
  def test_rejects_unsafe_identifiers(self, argument, value):
    kwargs = {"project_id": "proj", "dataset_id": "ds"}
    kwargs[argument] = value
    with pytest.raises(ValueError, match=argument):
      BigFramesEvaluator(**kwargs)


def _install_mock_bigframes():
  """Creates mock bigframes modules in sys.modules.

  The parent ``bigframes`` mock must have ``pandas`` and ``bigquery``
  attributes wired to the child mocks, because ``import a.b as c``
  resolves ``c`` via ``getattr(a, 'b')``.
  """
  mock_bpd = MagicMock()
  mock_bbq = MagicMock()
  mock_ai = MagicMock()
  mock_bbq.ai = mock_ai

  mock_bf = MagicMock()
  mock_bf.pandas = mock_bpd
  mock_bf.bigquery = mock_bbq

  modules = {
      "bigframes": mock_bf,
      "bigframes.pandas": mock_bpd,
      "bigframes.bigquery": mock_bbq,
      "bigframes.bigquery.ai": mock_ai,
  }
  return modules, mock_bpd, mock_bbq


def _generated_fields():
  """Returns fields accepted by both evaluator result projections."""
  return {
      "score": [8],
      "justification": ["good"],
      "goal_categories": [["test"]],
      "outcome": ["success"],
      "satisfaction": ["high"],
      "friction_types": [[]],
      "session_type": ["qa"],
      "agent_effectiveness": [8],
      "primary_success": [True],
      "key_topics": [["test"]],
      "summary": ["done"],
      "status": [""],
  }


def _generated_endpoint(
    method_name,
    *,
    endpoint=DEFAULT_ENDPOINT,
    dataframe_location=None,
    fallback_location=None,
    explicit_location=None,
):
  """Runs one evaluator method and returns its generated endpoint."""
  modules, mock_bpd, mock_bbq = _install_mock_bigframes()
  input_column = (
      "trace_text" if method_name == "evaluate_sessions" else "transcript"
  )
  mock_df = _FakeDataFrame(
      {
          "session_id": ["s1"],
          input_column: _FakeTextSeries(["transcript"]),
      }
  )
  if dataframe_location is not None:
    mock_df.bqclient = MagicMock(location=dataframe_location)
  mock_bpd.options.bigquery.location = fallback_location
  mock_bpd.read_gbq = MagicMock(return_value=mock_df)
  modules["bigframes"].Session.return_value.read_gbq.return_value = mock_df
  mock_bbq.ai.generate = MagicMock(
      return_value=_FakeStructSeries(_generated_fields())
  )

  with patch.dict(sys.modules, modules):
    evaluator = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        endpoint=endpoint,
        location=explicit_location,
    )
    getattr(evaluator, method_name)()

  return mock_bbq.ai.generate.call_args.kwargs["endpoint"], evaluator


class _FakeTextSeries:
  """Minimal string Series stub supporting ``str + series``."""

  def __init__(self, values: list[str]):
    self.values = list(values)

  def __radd__(self, prefix: str) -> "_FakeTextSeries":
    return _FakeTextSeries([prefix + v for v in self.values])


class _FakeDataFrame:
  """Minimal frame stub supporting assignment, selection, and caching."""

  def __init__(
      self,
      columns: dict,
      *,
      cached: bool = False,
      cache_events: list["_FakeDataFrame"] | None = None,
  ):
    self._columns = dict(columns)
    self.cached = cached
    self.cache_called = False
    self.cache_events: list["_FakeDataFrame"] = (
        cache_events if cache_events is not None else []
    )
    self.single_column_reads: list[str] = []

  @property
  def columns(self):
    return list(self._columns.keys())

  def cache(self) -> "_FakeDataFrame":
    self.cache_called = True
    cached_cols = {}
    for k, v in self._columns.items():
      if isinstance(v, _FakeStructSeries):
        v.mark_cached()
        cached_cols[k] = v
      elif isinstance(v, list):
        cached_cols[k] = list(v)
      else:
        cached_cols[k] = v
    cached_df = _FakeDataFrame(
        cached_cols,
        cached=True,
        cache_events=self.cache_events,
    )
    self.cache_events.append(cached_df)
    return cached_df

  def __getitem__(self, key):
    if isinstance(key, list):
      missing = [k for k in key if k not in self._columns]
      if missing:
        raise KeyError(missing)
      return _FakeDataFrame(
          {k: self._columns[k] for k in key},
          cached=self.cached,
          cache_events=self.cache_events,
      )
    self.single_column_reads.append(key)
    return self._columns[key]

  def __setitem__(self, key, value):
    self._columns[key] = value


class _FakeStructAccessor:
  """Minimal BigFrames Series.struct accessor stub."""

  def __init__(self, fields: dict, call_order: list[str]):
    self._fields = fields
    self._call_order = call_order
    self.explode_called = False

  def explode(self) -> _FakeDataFrame:
    self.explode_called = True
    self._call_order.append("explode")
    return _FakeDataFrame(self._fields)


class _FakeStructSeries:
  """Minimal BigFrames struct Series stub returned by bbq.ai.generate().

  Rejects direct DataFrame-style column assignment/selection so tests catch
  regressions that treat the struct Series as a DataFrame.
  """

  def __init__(self, fields: dict):
    self.call_order: list[str] = []
    self.cache_called = False
    self.struct = _FakeStructAccessor(fields, self.call_order)

  def mark_cached(self) -> None:
    self.cache_called = True
    self.call_order.append("cache")

  def cache(self) -> "_FakeStructSeries":
    self.mark_cached()
    return self

  def __getitem__(self, key):
    raise TypeError(
        "Struct Series must be unpacked via .struct.explode() before column"
        " selection"
    )

  def __setitem__(self, key, value):
    raise TypeError(
        "Struct Series does not support column assignment; call"
        " .struct.explode() first"
    )


class TestBigFramesEvaluatorEvaluate:
  """Tests for BigFramesEvaluator.evaluate_sessions()."""

  @pytest.mark.parametrize(
      ("method_name", "location"),
      [
          ("evaluate_sessions", "asia-south1"),
          ("evaluate_sessions", "AsIa-SoUtH1"),
          ("extract_facets", "asia-south1"),
          ("extract_facets", "AsIa-SoUtH1"),
      ],
  )
  def test_default_endpoint_expands_in_asia_south1(self, method_name, location):
    endpoint, evaluator = _generated_endpoint(
        method_name, dataframe_location=location
    )

    assert endpoint == (
        "https://aiplatform.googleapis.com/v1/projects/proj/"
        "locations/global/publishers/google/models/gemini-3.8-flash"
    )
    assert evaluator.endpoint == DEFAULT_ENDPOINT

  @pytest.mark.parametrize("location", ["US", "EU", "unknown-location"])
  def test_default_endpoint_stays_short_outside_asia_south1(self, location):
    endpoint, _ = _generated_endpoint(
        "evaluate_sessions", dataframe_location=location
    )

    assert endpoint == DEFAULT_ENDPOINT

  @pytest.mark.parametrize(
      "endpoint",
      [
          "https://example.test/v1/projects/p/locations/global/models/m",
          "gemini-2.5-flash",
      ],
  )
  def test_explicit_endpoint_is_unchanged_in_asia_south1(self, endpoint):
    generated_endpoint, _ = _generated_endpoint(
        "evaluate_sessions",
        endpoint=endpoint,
        dataframe_location="asia-south1",
    )

    assert generated_endpoint == endpoint

  @pytest.mark.parametrize(
      "dataframe_location",
      [None, "", MagicMock()],
      ids=["missing", "blank", "non-string"],
  )
  def test_location_falls_back_to_bigframes_option(self, dataframe_location):
    endpoint, _ = _generated_endpoint(
        "evaluate_sessions",
        dataframe_location=dataframe_location,
        fallback_location="asia-south1",
    )

    assert endpoint.endswith("/models/gemini-3.8-flash")

  @pytest.mark.parametrize(
      ("dataframe_location", "fallback_location", "expanded"),
      [
          (None, None, False),
          (" asia-south1 ", None, True),
          ("   ", "asia-south1", True),
          ("   ", "   ", False),
      ],
  )
  @pytest.mark.parametrize(
      "method_name", ["evaluate_sessions", "extract_facets"]
  )
  def test_location_whitespace_and_missing_values(
      self, method_name, dataframe_location, fallback_location, expanded
  ):
    endpoint, _ = _generated_endpoint(
        method_name,
        dataframe_location=dataframe_location,
        fallback_location=fallback_location,
    )

    if expanded:
      assert endpoint.endswith("/models/gemini-3.8-flash")
    else:
      assert endpoint == DEFAULT_ENDPOINT

  def test_dataframe_location_precedes_bigframes_option(self):
    endpoint, _ = _generated_endpoint(
        "evaluate_sessions",
        dataframe_location="US",
        fallback_location="asia-south1",
    )

    assert endpoint == DEFAULT_ENDPOINT

  def test_explicit_location_precedes_dataframe_location(self):
    endpoint, _ = _generated_endpoint(
        "evaluate_sessions",
        explicit_location="asia-south1",
        dataframe_location="US",
    )

    assert endpoint.endswith("/models/gemini-3.8-flash")

  def test_evaluate_sessions(self):
    """It unpacks the struct Series and forwards connection_id."""
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()

    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1", "s2"],
            "trace_text": _FakeTextSeries(["trace 1", "trace 2"]),
        }
    )
    mock_result = _FakeStructSeries(
        {
            "score": [8, 9],
            "justification": ["good", "great"],
            "full_response": ["{}", "{}"],
            "status": ["", "INVALID_ARGUMENT: malformed response"],
        }
    )

    mock_bpd.read_gbq = MagicMock(return_value=mock_df)
    mock_bbq.ai.generate = MagicMock(return_value=mock_result)

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
          endpoint="gemini-2.5-pro",
          connection_id="us.my-conn",
      )
      out = ev.evaluate_sessions(max_sessions=10)

      mock_bpd.read_gbq.assert_called_once()
      mock_bbq.ai.generate.assert_called_once()
      gen_args = mock_bbq.ai.generate.call_args.args
      gen_kwargs = mock_bbq.ai.generate.call_args.kwargs
      assert gen_args[0] is mock_df["prompt"]
      assert gen_kwargs["endpoint"] == "gemini-2.5-pro"
      assert gen_kwargs["connection_id"] == "us.my-conn"
      assert gen_kwargs["model_params"] is None
      assert "output_schema" in gen_kwargs
      schema = gen_kwargs["output_schema"]
      assert "score" in schema
      assert "justification" in schema
      assert len(mock_df.cache_events) == 1
      cached_df = mock_df.cache_events[0]
      assert cached_df.columns == ["session_id", "_gen"]
      assert "session_id" not in mock_df.single_column_reads
      assert "session_id" in cached_df.single_column_reads
      assert out["session_id"] is cached_df["session_id"]
      assert mock_result.cache_called
      assert mock_result.struct.explode_called
      assert mock_result.call_order == ["cache", "explode"]
      assert out.columns == [
          "session_id",
          "score",
          "justification",
          "status",
      ]
      assert out["session_id"] == ["s1", "s2"]
      assert out["score"] == [8, 9]
      assert out["status"] == [
          "",
          "INVALID_ARGUMENT: malformed response",
      ]

  def test_evaluate_query_filters_days_and_uses_content_fallbacks(self):
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            "trace_text": _FakeTextSeries(["trace"]),
        }
    )
    mock_bpd.read_gbq.return_value = mock_df
    mock_bbq.ai.generate.return_value = _FakeStructSeries(
        {
            "score": [8],
            "justification": ["good"],
            "status": [""],
        }
    )

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      ev.evaluate_sessions(max_sessions=12, days=3)

    query = mock_bpd.read_gbq.call_args.args[0]
    assert "INTERVAL 3 DAY" in query
    assert query.endswith("ORDER BY last_timestamp DESC, session_id LIMIT 12")
    assert "$.text_summary" in query
    assert "$.response" in query
    assert "$.tool" in query

  @pytest.mark.parametrize(
      ("argument", "value"),
      [
          ("max_sessions", True),
          ("max_sessions", 1.5),
          ("max_sessions", 0),
          ("days", False),
          ("days", 2.5),
          ("days", -1),
      ],
  )
  def test_evaluate_rejects_invalid_limits(self, argument, value):
    modules, _, _ = _install_mock_bigframes()
    kwargs = {argument: value}
    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      with pytest.raises(ValueError, match=argument):
        ev.evaluate_sessions(**kwargs)

  @pytest.mark.parametrize(
      ("method_name", "input_column"),
      [
          ("evaluate_sessions", "trace_text"),
          ("extract_facets", "transcript"),
      ],
  )
  def test_forwards_model_params_and_read_location(
      self, method_name, input_column
  ):
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            input_column: _FakeTextSeries(["trace"]),
        }
    )
    mock_session = modules["bigframes"].Session.return_value
    mock_session.read_gbq.return_value = mock_df
    mock_bbq.ai.generate.return_value = _FakeStructSeries(_generated_fields())
    model_params = {"generationConfig": {"temperature": 0}}
    credentials = object()
    mock_bpd.options.bigquery.project = "billing-project"
    mock_bpd.options.bigquery.credentials = credentials
    mock_bpd.options.bigquery.kms_key_name = "projects/p/locations/us/keys/k"
    mock_bpd.options.bigquery.use_regional_endpoints = True
    original_options = {
        name: getattr(mock_bpd.options.bigquery, name)
        for name in (
            "project",
            "credentials",
            "location",
            "kms_key_name",
            "use_regional_endpoints",
        )
    }

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
          model_params=model_params,
          location="US",
      )
      model_params["generationConfig"]["temperature"] = 1
      getattr(ev, method_name)()

    modules["bigframes"].BigQueryOptions.assert_called_once()
    forwarded = modules["bigframes"].BigQueryOptions.call_args.kwargs
    assert forwarded["location"] == "US"
    assert forwarded["project"] == "billing-project"
    assert forwarded["credentials"] is credentials
    assert forwarded["kms_key_name"] == "projects/p/locations/us/keys/k"
    assert forwarded["use_regional_endpoints"] is True
    modules["bigframes"].Session.assert_called_once_with(
        context=modules["bigframes"].BigQueryOptions.return_value
    )
    mock_session.read_gbq.assert_called_once()
    mock_bpd.read_gbq.assert_not_called()
    assert ev._session is mock_session
    expected_model_params = {"generationConfig": {"temperature": 0}}
    assert ev.model_params == expected_model_params
    assert (
        mock_bbq.ai.generate.call_args.kwargs["model_params"]
        == expected_model_params
    )
    for name, value in original_options.items():
      assert getattr(mock_bpd.options.bigquery, name) is value

  @pytest.mark.parametrize(
      ("method_name", "input_column"),
      [
          ("evaluate_sessions", "trace_text"),
          ("extract_facets", "transcript"),
      ],
  )
  def test_model_params_are_isolated_from_generate_mutation(
      self, method_name, input_column
  ):
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            input_column: _FakeTextSeries(["trace"]),
        }
    )
    mock_bpd.read_gbq.return_value = mock_df
    received_params = []
    received_temperatures = []

    def mutate_model_params(*args, **kwargs):
      model_params = kwargs["model_params"]
      received_params.append(model_params)
      received_temperatures.append(
          model_params["generationConfig"]["temperature"]
      )
      model_params["generationConfig"]["temperature"] = 1
      return _FakeStructSeries(_generated_fields())

    mock_bbq.ai.generate.side_effect = mutate_model_params

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
          model_params={"generationConfig": {"temperature": 0}},
      )
      getattr(ev, method_name)()
      getattr(ev, method_name)()

    expected = {"generationConfig": {"temperature": 0}}
    assert ev.model_params == expected
    assert received_params[0] is not ev.model_params
    assert received_params[1] is not ev.model_params
    assert received_params[0] is not received_params[1]
    assert received_temperatures == [0, 0]
    assert received_params == [
        {"generationConfig": {"temperature": 1}},
        {"generationConfig": {"temperature": 1}},
    ]

  def test_reuses_session_for_same_location(self):
    modules, mock_bpd, _ = _install_mock_bigframes()
    mock_session = modules["bigframes"].Session.return_value

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)
      ev._read_gbq("SELECT 2", modules["bigframes"], mock_bpd)

    modules["bigframes"].BigQueryOptions.assert_called_once()
    modules["bigframes"].Session.assert_called_once()
    assert mock_session.read_gbq.call_args_list == [
        (("SELECT 1",), {}),
        (("SELECT 2",), {}),
    ]

  def test_forwards_every_caller_bigquery_option(self):
    modules, mock_bpd, _ = _install_mock_bigframes()
    option_names = (
        "credentials",
        "project",
        "bq_connection",
        "use_regional_endpoints",
        "application_name",
        "kms_key_name",
        "skip_bq_connection_check",
        "allow_large_results",
        "ordering_mode",
        "client_endpoints_override",
        "requests_transport_adapters",
        "enable_polars_execution",
    )
    sentinels = {name: object() for name in option_names}
    caller_options = mock_bpd.options.bigquery
    for name, value in sentinels.items():
      setattr(caller_options, name, value)
    caller_options.location = "caller-location"

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)

    modules["bigframes"].BigQueryOptions.assert_called_once_with(
        **sentinels, location="US"
    )
    assert caller_options.location == "caller-location"

  def test_rebuilds_session_when_location_changes(self):
    modules, mock_bpd, _ = _install_mock_bigframes()

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)
      ev.location = " EU "
      ev._read_gbq("SELECT 2", modules["bigframes"], mock_bpd)

    assert ev.location == "EU"
    assert modules["bigframes"].BigQueryOptions.call_count == 2
    assert (
        modules["bigframes"].BigQueryOptions.call_args.kwargs["location"]
        == "EU"
    )
    assert modules["bigframes"].Session.call_count == 2

  def test_rebuilds_session_when_client_endpoints_override_mutates(self):
    modules, mock_bpd, _ = _install_mock_bigframes()
    caller_override = {"bqclient": "https://one.example"}
    mock_bpd.options.bigquery.client_endpoints_override = caller_override

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)
      caller_override["bqclient"] = "https://two.example"
      ev._read_gbq("SELECT 2", modules["bigframes"], mock_bpd)

    assert modules["bigframes"].BigQueryOptions.call_count == 2
    first_override = (
        modules["bigframes"]
        .BigQueryOptions.call_args_list[0]
        .kwargs["client_endpoints_override"]
    )
    second_override = (
        modules["bigframes"]
        .BigQueryOptions.call_args_list[1]
        .kwargs["client_endpoints_override"]
    )
    assert first_override == {"bqclient": "https://one.example"}
    assert second_override == {"bqclient": "https://two.example"}
    assert first_override is not caller_override
    assert second_override is not caller_override
    assert modules["bigframes"].Session.call_count == 2

  def test_rebuilds_session_when_requests_transport_adapters_mutates(self):
    modules, mock_bpd, _ = _install_mock_bigframes()
    caller_adapters = ["adapter-one"]
    mock_bpd.options.bigquery.requests_transport_adapters = caller_adapters

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)
      caller_adapters[0] = "adapter-two"
      ev._read_gbq("SELECT 2", modules["bigframes"], mock_bpd)

    assert modules["bigframes"].BigQueryOptions.call_count == 2
    calls = modules["bigframes"].BigQueryOptions.call_args_list
    assert calls[0].kwargs["requests_transport_adapters"] == ("adapter-one",)
    assert calls[1].kwargs["requests_transport_adapters"] == ("adapter-two",)
    assert modules["bigframes"].Session.call_count == 2

  def test_explicit_location_does_not_mutate_locked_default_options(self):
    """An active default session must not block an explicit location."""

    class _LockedBigQueryOptions:

      credentials = None
      project = "billing-project"
      bq_connection = None
      use_regional_endpoints = False
      application_name = None
      kms_key_name = None
      skip_bq_connection_check = False
      allow_large_results = False
      ordering_mode = "strict"
      client_endpoints_override = None
      requests_transport_adapters = ()
      enable_polars_execution = False

      @property
      def location(self):
        return None

      @location.setter
      def location(self, value):
        raise ValueError("Cannot change 'location' once a session has started.")

    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_bpd.options.bigquery = _LockedBigQueryOptions()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            "trace_text": _FakeTextSeries(["trace"]),
        }
    )
    mock_session = modules["bigframes"].Session.return_value
    mock_session.read_gbq.return_value = mock_df
    mock_bbq.ai.generate.return_value = _FakeStructSeries(_generated_fields())

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds", location="US")
      ev.evaluate_sessions()

    assert mock_bpd.options.bigquery.location is None
    mock_session.read_gbq.assert_called_once()

  def test_evaluate_sessions_default_connection_id_none(self):
    """Test evaluate_sessions passes connection_id=None when unset."""
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()

    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            "trace_text": _FakeTextSeries(["trace 1"]),
        }
    )
    mock_result = _FakeStructSeries(
        {
            "score": [7],
            "justification": ["ok"],
            "full_response": ["{}"],
            "status": [""],
        }
    )

    mock_bpd.read_gbq = MagicMock(return_value=mock_df)
    mock_bbq.ai.generate = MagicMock(return_value=mock_result)

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      ev.evaluate_sessions(max_sessions=5)

      gen_kwargs = mock_bbq.ai.generate.call_args.kwargs
      assert "connection_id" in gen_kwargs
      assert gen_kwargs["connection_id"] is None


class TestBigFramesEvaluatorFacets:
  """Tests for BigFramesEvaluator.extract_facets()."""

  def test_extract_facets(self):
    """Test extract_facets unpacks struct Series and forwards connection_id."""
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()

    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1", "s2"],
            "transcript": _FakeTextSeries(["t1", "t2"]),
        }
    )
    facet_fields = {
        "goal_categories": [["g1"], ["g2"]],
        "outcome": ["success", "partial"],
        "satisfaction": ["high", "medium"],
        "friction_types": [[], ["retry"]],
        "session_type": ["qa", "debug"],
        "agent_effectiveness": [9, 7],
        "primary_success": [True, False],
        "key_topics": [["sql"], ["python"]],
        "summary": ["done", "partial"],
        "full_response": ["{}", "{}"],
        "status": ["", "INVALID_ARGUMENT: malformed response"],
    }
    mock_result = _FakeStructSeries(facet_fields)

    mock_bpd.read_gbq = MagicMock(return_value=mock_df)
    mock_bbq.ai.generate = MagicMock(return_value=mock_result)

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
          endpoint="gemini-2.5-pro",
          connection_id="us.facet-conn",
      )
      out = ev.extract_facets(session_ids=["s1", "s2"])

      mock_bpd.read_gbq.assert_called_once()
      mock_bbq.ai.generate.assert_called_once()
      gen_args = mock_bbq.ai.generate.call_args.args
      gen_kwargs = mock_bbq.ai.generate.call_args.kwargs
      assert gen_args[0] is mock_df["prompt"]
      assert gen_kwargs["endpoint"] == "gemini-2.5-pro"
      assert gen_kwargs["connection_id"] == "us.facet-conn"
      assert gen_kwargs["model_params"] is None
      assert "output_schema" in gen_kwargs
      schema = gen_kwargs["output_schema"]
      assert "goal_categories" in schema
      assert "outcome" in schema
      assert "satisfaction" in schema
      assert len(mock_df.cache_events) == 1
      cached_df = mock_df.cache_events[0]
      assert cached_df.columns == ["session_id", "_gen"]
      assert "session_id" not in mock_df.single_column_reads
      assert "session_id" in cached_df.single_column_reads
      assert out["session_id"] is cached_df["session_id"]
      assert mock_result.cache_called
      assert mock_result.struct.explode_called
      assert mock_result.call_order == ["cache", "explode"]
      assert out.columns == [
          "session_id",
          "goal_categories",
          "outcome",
          "satisfaction",
          "friction_types",
          "session_type",
          "agent_effectiveness",
          "primary_success",
          "key_topics",
          "summary",
          "status",
      ]
      assert "full_response" not in out.columns
      assert out["status"] == [
          "",
          "INVALID_ARGUMENT: malformed response",
      ]
      assert out["session_id"] == ["s1", "s2"]

  def test_extract_facets_no_session_ids(self):
    """Test extract_facets without specific session IDs."""
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()

    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            "transcript": _FakeTextSeries(["t1"]),
        }
    )
    mock_result = _FakeStructSeries(
        {
            "goal_categories": [["g1"]],
            "outcome": ["success"],
            "satisfaction": ["high"],
            "friction_types": [[]],
            "session_type": ["qa"],
            "agent_effectiveness": [9],
            "primary_success": [True],
            "key_topics": [["sql"]],
            "summary": ["done"],
            "full_response": ["{}"],
            "status": [""],
        }
    )

    mock_bpd.read_gbq = MagicMock(return_value=mock_df)
    mock_bbq.ai.generate = MagicMock(return_value=mock_result)

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
      )
      out = ev.extract_facets(max_sessions=25)

      # Verify read_gbq was called with WHERE TRUE
      call_args = mock_bpd.read_gbq.call_args[0][0]
      assert "TRUE" in call_args
      assert call_args.endswith(
          "ORDER BY last_timestamp DESC, session_id LIMIT 25"
      )
      gen_kwargs = mock_bbq.ai.generate.call_args.kwargs
      assert "connection_id" in gen_kwargs
      assert gen_kwargs["connection_id"] is None
      assert len(mock_df.cache_events) == 1
      cached_df = mock_df.cache_events[0]
      assert cached_df.columns == ["session_id", "_gen"]
      assert "session_id" not in mock_df.single_column_reads
      assert "session_id" in cached_df.single_column_reads
      assert mock_result.cache_called
      assert mock_result.struct.explode_called
      assert mock_result.call_order == ["cache", "explode"]
      assert out["session_id"] == ["s1"]

  def test_extract_facets_orders_and_does_not_limit_explicit_ids(self):
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["customer/order 1's"],
            "transcript": _FakeTextSeries(["trace"]),
        }
    )
    mock_bpd.read_gbq.return_value = mock_df
    mock_bbq.ai.generate.return_value = _FakeStructSeries(
        {
            "goal_categories": [[]],
            "outcome": ["success"],
            "satisfaction": ["high"],
            "friction_types": [[]],
            "session_type": ["qa"],
            "agent_effectiveness": [9],
            "primary_success": [True],
            "key_topics": [[]],
            "summary": ["done"],
            "status": [""],
        }
    )

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      ev.extract_facets(
          session_ids=["customer/order 1's"],
          max_sessions=1,
          days=7,
      )

    query = mock_bpd.read_gbq.call_args.args[0]
    assert "customer/order 1\\'s" in query
    assert "INTERVAL 7 DAY" in query
    assert query.rstrip().endswith("ORDER BY last_timestamp DESC, session_id")
    assert "LIMIT" not in query

  @pytest.mark.parametrize(
      ("argument", "value"),
      [
          ("max_sessions", "10"),
          ("max_sessions", -1),
          ("days", True),
          ("days", 0),
      ],
  )
  def test_extract_facets_rejects_invalid_limits(self, argument, value):
    modules, _, _ = _install_mock_bigframes()
    kwargs = {argument: value}
    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      with pytest.raises(ValueError, match=argument):
        ev.extract_facets(**kwargs)

  def test_extract_facets_rejects_non_string_session_id(self):
    modules, _, _ = _install_mock_bigframes()
    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      with pytest.raises(ValueError, match="session_ids"):
        ev.extract_facets(session_ids=[123])

  def test_extract_facets_accepts_generator_session_ids(self):
    modules, mock_bpd, _ = _install_mock_bigframes()

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      ev.extract_facets(session_ids=(sid for sid in ["s1", "s2"]))

    query = mock_bpd.read_gbq.call_args.args[0]
    assert "session_id IN ('s1', 's2')" in query
    assert "LIMIT" not in query

  @pytest.mark.parametrize(
      "session_ids",
      ["session-1", b"session-1", bytearray(b"session-1"), bytearray()],
  )
  def test_extract_facets_rejects_bare_string_session_ids(self, session_ids):
    modules, _, _ = _install_mock_bigframes()
    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      with pytest.raises(
          ValueError,
          match="^session_ids must be a non-string iterable of strings$",
      ):
        ev.extract_facets(session_ids=session_ids)

  @pytest.mark.parametrize("session_ids", [[], ()])
  def test_extract_facets_empty_session_ids_selects_nothing(self, session_ids):
    """An empty ID list must not fall back to the unfiltered query."""
    modules, mock_bpd, _ = _install_mock_bigframes()

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(project_id="proj", dataset_id="ds")
      ev.extract_facets(session_ids=session_ids, max_sessions=0)

      query = mock_bpd.read_gbq.call_args.args[0]
      assert "WHERE FALSE " in query
      assert "WHERE TRUE" not in query


class TestBigFramesEvaluatorSqlPlan:
  """SQL-level regression tests using BigFrames' real query planner."""

  @staticmethod
  def _make_mock_session(table_schema, location="US"):
    import datetime

    bigframes_mocks = pytest.importorskip("bigframes.testing.mocks")
    bigquery = pytest.importorskip("google.cloud.bigquery")

    session = bigframes_mocks.create_bigquery_session(
        table_schema=table_schema,
        location=location,
        ordering_mode="partial",
    )
    bqclient = session.bqclient
    default_table = bqclient.get_table.return_value
    cached_ref = bigquery.TableReference(
        bigquery.DatasetReference("test_project", "_anonymous_ds"),
        "cached_eval_table",
    )
    executed_sqls: list[str] = []

    def _get_table(table_ref, **kwargs):
      if str(table_ref) == str(cached_ref):
        t = bigquery.Table(cached_ref)
        t.created = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        t.modified = t.created
        return t
      return default_table

    job_ids = itertools.count(1)

    def _query(sql, job_config=None, **kwargs):
      if getattr(job_config, "dry_run", False) is not True:
        executed_sqls.append(sql)
      job = MagicMock(spec=bigquery.QueryJob)
      job.job_id = f"mock-job-{next(job_ids)}"
      job.destination = (
          job_config.destination
          if job_config and job_config.destination
          else cached_ref
      )
      iterator = MagicMock()
      iterator._is_almost_completely_cached.return_value = False
      iterator.location = location
      iterator.total_rows = 2
      job.result.return_value = iterator
      job.error_result = None
      job.errors = None
      return job

    bqclient.get_table.side_effect = _get_table
    bqclient.query.side_effect = _query
    return session, executed_sqls

  @pytest.mark.parametrize(
      ("method_name", "input_col"),
      [
          ("evaluate_sessions", "trace_text"),
          ("extract_facets", "transcript"),
      ],
  )
  def test_returned_dataframe_reads_cached_table_without_ai_generate(
      self, method_name, input_col
  ):
    """Compiled SQL for the returned DataFrame reuses the cached temp table."""
    bpd = pytest.importorskip("bigframes.pandas")
    bigquery = pytest.importorskip("google.cloud.bigquery")

    schema = [
        bigquery.SchemaField("session_id", "STRING"),
        bigquery.SchemaField(input_col, "STRING"),
    ]
    session, executed_sqls = self._make_mock_session(schema)
    df = session.read_gbq("test_project.test_dataset.test_table")
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        connection_id="us.my-conn",
    )

    with patch.object(bpd, "read_gbq", return_value=df):
      out = getattr(ev, method_name)()

    assert sum(sql.count("AI.GENERATE(") for sql in executed_sqls) == 1
    compiled_sql = out.sql
    assert "cached_eval_table" in compiled_sql
    assert compiled_sql.count("AI.GENERATE(") == 0

  @pytest.mark.parametrize(
      ("method_name", "input_col"),
      [
          ("evaluate_sessions", "trace_text"),
          ("extract_facets", "transcript"),
      ],
  )
  def test_asia_south1_plan_uses_global_endpoint(self, method_name, input_col):
    """The real planner receives the global URL for asia-south1."""
    bpd = pytest.importorskip("bigframes.pandas")
    bigquery = pytest.importorskip("google.cloud.bigquery")

    schema = [
        bigquery.SchemaField("session_id", "STRING"),
        bigquery.SchemaField(input_col, "STRING"),
    ]
    session, executed_sqls = self._make_mock_session(
        schema, location="asia-south1"
    )
    df = session.read_gbq("test_project.test_dataset.test_table")
    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        endpoint="gemini-3.8-flash",
    )

    with patch.object(bpd, "read_gbq", return_value=df):
      getattr(ev, method_name)()

    endpoint = (
        "https://aiplatform.googleapis.com/v1/projects/proj/"
        "locations/global/publishers/google/models/gemini-3.8-flash"
    )
    assert any(endpoint in sql for sql in executed_sqls)

  def test_dedicated_session_rebuilds_when_caller_options_change(self):
    """Changing forwarded BigQuery options at the same location rebuilds session."""
    modules, mock_bpd, _ = _install_mock_bigframes()
    mock_bpd.options.bigquery.project = "billing-proj-a"

    ev = BigFramesEvaluator(
        project_id="proj",
        dataset_id="ds",
        location="asia-south1",
    )
    sessions = [MagicMock(), MagicMock()]
    modules["bigframes"].Session.side_effect = sessions

    with patch.dict(sys.modules, modules):
      ev._read_gbq("SELECT 1", modules["bigframes"], mock_bpd)
      mock_bpd.options.bigquery.project = "billing-proj-b"
      ev._read_gbq("SELECT 2", modules["bigframes"], mock_bpd)
      ev._read_gbq("SELECT 3", modules["bigframes"], mock_bpd)

    assert [
        call.kwargs["project"]
        for call in modules["bigframes"].BigQueryOptions.call_args_list
    ] == [
        "billing-proj-a",
        "billing-proj-b",
    ]
    assert all(
        call.kwargs["location"] == "asia-south1"
        for call in modules["bigframes"].BigQueryOptions.call_args_list
    )
    assert sessions[0].read_gbq.call_args_list == [(("SELECT 1",), {})]
    assert sessions[1].read_gbq.call_args_list == [
        (("SELECT 2",), {}),
        (("SELECT 3",), {}),
    ]

  def test_extract_facets_explicit_session_ids_allows_none_max_sessions(self):
    """Explicit session_ids does not validate max_sessions."""
    modules, mock_bpd, mock_bbq = _install_mock_bigframes()
    mock_df = _FakeDataFrame(
        {
            "session_id": ["s1"],
            "transcript": _FakeTextSeries(["trace"]),
        }
    )
    mock_bpd.read_gbq.return_value = mock_df
    mock_bbq.ai.generate.return_value = _FakeStructSeries(_generated_fields())

    with patch.dict(sys.modules, modules):
      ev = BigFramesEvaluator(
          project_id="proj",
          dataset_id="ds",
          connection_id="us.my-conn",
      )
      out = ev.extract_facets(session_ids=["s1"], max_sessions=None)

    assert "session_id" in out.columns
