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

"""Tests for BigQuery AI/ML integration."""

import contextlib
from datetime import datetime
from datetime import timezone
from decimal import Decimal
import json
import logging
import re
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from bigquery_agent_analytics.ai_ml_integration import Anomaly
from bigquery_agent_analytics.ai_ml_integration import AnomalyDetector
from bigquery_agent_analytics.ai_ml_integration import AnomalyType
from bigquery_agent_analytics.ai_ml_integration import BatchEvaluationResult
from bigquery_agent_analytics.ai_ml_integration import BatchEvaluator
from bigquery_agent_analytics.ai_ml_integration import BigQueryAIClient
from bigquery_agent_analytics.ai_ml_integration import EmbeddingResult
from bigquery_agent_analytics.ai_ml_integration import EmbeddingSearchClient
from bigquery_agent_analytics.ai_ml_integration import LatencyForecast


class TestEmbeddingResult:
  """Tests for EmbeddingResult class."""

  def test_embedding_result_creation(self):
    """Test creating an EmbeddingResult."""
    result = EmbeddingResult(
        text="Hello world",
        embedding=[0.1, 0.2, 0.3, 0.4],
        metadata={"source": "test"},
    )

    assert result.text == "Hello world"
    assert len(result.embedding) == 4
    assert result.metadata["source"] == "test"


class TestAnomaly:
  """Tests for Anomaly class."""

  def test_anomaly_creation(self):
    """Test creating an Anomaly."""
    now = datetime.now(timezone.utc)
    anomaly = Anomaly(
        anomaly_type=AnomalyType.LATENCY_SPIKE,
        timestamp=now,
        severity=0.8,
        description="High latency detected",
        affected_sessions=["sess-1", "sess-2"],
        details={"avg_latency_ms": 5000},
    )

    assert anomaly.anomaly_type == AnomalyType.LATENCY_SPIKE
    assert anomaly.severity == 0.8
    assert len(anomaly.affected_sessions) == 2
    assert anomaly.details["avg_latency_ms"] == 5000


class TestBatchEvaluationResult:
  """Tests for BatchEvaluationResult class."""

  def test_batch_evaluation_result_creation(self):
    """Test creating a BatchEvaluationResult."""
    result = BatchEvaluationResult(
        session_id="sess-123",
        task_completion=0.9,
        efficiency=0.85,
        tool_usage=0.95,
        evaluation_text='{"task_completion": 9}',
        error=None,
    )

    assert result.session_id == "sess-123"
    assert result.task_completion == 0.9
    assert result.efficiency == 0.85
    assert result.tool_usage == 0.95
    assert result.error is None

  def test_batch_evaluation_result_with_error(self):
    """Test BatchEvaluationResult with error."""
    result = BatchEvaluationResult(
        session_id="sess-123",
        task_completion=0.0,
        efficiency=0.0,
        tool_usage=0.0,
        evaluation_text=None,
        error="Evaluation failed",
    )

    assert result.error == "Evaluation failed"


class TestBigQueryAIClient:
  """Tests for BigQueryAIClient class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def ai_client(self, mock_client):
    """Create AI client with mock."""
    return BigQueryAIClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
    )

  def test_default_endpoint(self, mock_client):
    """Test default endpoint value."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
    )
    assert client.endpoint == "gemini-3.8-flash"

  def test_custom_endpoint(self, mock_client):
    """Test custom endpoint."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        endpoint="gemini-2.5-pro",
    )
    assert client.endpoint == "gemini-2.5-pro"

  def test_text_model_as_endpoint_alias(self, mock_client):
    """Test text_model backward compatibility."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        text_model="p.d.my_model",
    )
    assert client.endpoint == "p.d.my_model"
    assert client.text_model == "p.d.my_model"

  def test_endpoint_overrides_text_model(self, mock_client):
    """Test explicit endpoint takes priority."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        text_model="old_model",
        endpoint="gemini-2.5-pro",
    )
    assert client.endpoint == "gemini-2.5-pro"

  def test_connection_id(self, mock_client):
    """The connection ID is normalized at construction."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="  us.conn  ",
    )
    assert client.connection_id == "us.conn"

  def test_non_string_connection_id_rejected(self, mock_client):
    """A non-string connection is rejected before any query."""
    with pytest.raises(ValueError, match="connection_id must be a string"):
      BigQueryAIClient(
          project_id="p",
          dataset_id="d",
          client=mock_client,
          connection_id=123,
      )

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_generate_text(self, ai_client, mock_client):
    """Test text generation uses AI.GENERATE."""
    mock_results = [{"result": "Generated text response"}]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    result = await ai_client.generate_text("Test prompt")

    assert result == "Generated text response"
    # Verify AI.GENERATE SQL was used
    call_args = mock_client.query.call_args
    query_str = call_args[0][0]
    assert "AI.GENERATE" in query_str
    assert "endpoint" in query_str

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      ("location", "expected"),
      [
          ("US", "gemini-3.8-flash"),
          ("EU", "gemini-3.8-flash"),
          (
              "asia-south1",
              "https://aiplatform.googleapis.com/v1/projects/p/"
              "locations/global/publishers/google/models/"
              "gemini-3.8-flash",
          ),
      ],
  )
  async def test_generate_text_resolves_endpoint_by_location(
      self, mock_client, location, expected
  ):
    """The emitted endpoint follows the query client's location."""
    mock_client.location = location
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient("p", "d", client=mock_client)

    await client.generate_text("prompt")

    query = mock_client.query.call_args.args[0]
    assert f"endpoint => '{expected}'" in query

  @pytest.mark.asyncio
  async def test_generate_text_client_location_precedes_configured(
      self, mock_client
  ):
    """The submitting client's location wins over configured location."""
    mock_client.location = "US"
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        "p", "d", client=mock_client, location="asia-south1"
    )

    await client.generate_text("prompt")

    query = mock_client.query.call_args.args[0]
    assert "endpoint => 'gemini-3.8-flash'" in query

  @pytest.mark.asyncio
  async def test_generate_text_ignores_non_string_client_location(
      self, mock_client
  ):
    """An odd client location is unset, so configured location applies."""
    mock_client.location = object()
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        "p", "d", client=mock_client, location="asia-south1"
    )

    await client.generate_text("prompt")

    query = mock_client.query.call_args.args[0]
    assert (
        "endpoint => 'https://aiplatform.googleapis.com/v1/projects/p/"
        "locations/global/publishers/google/models/gemini-3.8-flash'"
    ) in query

  @pytest.mark.asyncio
  async def test_generate_text_resolves_per_call_endpoint(self, mock_client):
    """A location-sensitive per-call override is also resolved."""
    mock_client.location = "asia-south1"
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        "p", "d", client=mock_client, endpoint="custom-model"
    )

    await client.generate_text("prompt", endpoint="gemini-3.8-pro")

    query = mock_client.query.call_args.args[0]
    assert (
        "endpoint => 'https://aiplatform.googleapis.com/v1/projects/p/"
        "locations/global/publishers/google/models/gemini-3.8-pro'"
    ) in query
    mock_client.get_dataset.assert_not_called()

  @pytest.mark.asyncio
  async def test_generate_text_catches_lazy_client_failure(self):
    """Lazy-client construction failures retain the empty fallback."""
    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client",
        side_effect=RuntimeError("no credentials"),
    ):
      client = BigQueryAIClient("p", "d")

      assert await client.generate_text("prompt") == ""

  @pytest.mark.asyncio
  async def test_generate_text_builds_lazy_client_off_event_loop(self):
    """Lazy-client construction does not block the event-loop thread."""
    event_loop_thread = threading.get_ident()
    client_thread = None
    mock_client = MagicMock(location="US")
    mock_client.query.return_value.result.return_value = []

    def make_client(*args, **kwargs):
      nonlocal client_thread
      client_thread = threading.get_ident()
      return mock_client

    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client",
        side_effect=make_client,
    ):
      client = BigQueryAIClient("p", "d")
      assert await client.generate_text("prompt") == ""

    assert client_thread != event_loop_thread
    assert client_thread is not None

  @pytest.mark.asyncio
  async def test_generate_text_uses_default_connection(self, mock_client):
    """The client's connection is passed to AI.GENERATE."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="us.default_connection",
    )

    await client.generate_text("Test prompt")

    query = mock_client.query.call_args.args[0]
    assert "connection_id => 'us.default_connection'" in query
    assert re.search(r"endpoint => '[^']*',\s*connection_id => '", query)

  @pytest.mark.asyncio
  async def test_generate_text_connection_override_wins(self, mock_client):
    """A per-call connection replaces the client's default."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="us.default_connection",
    )

    await client.generate_text(
        "Test prompt", connection_id="us.override_connection"
    )

    query = mock_client.query.call_args.args[0]
    assert "connection_id => 'us.override_connection'" in query
    assert re.search(r"endpoint => '[^']*',\s*connection_id => '", query)
    assert "us.default_connection" not in query

  @pytest.mark.asyncio
  async def test_generate_text_without_connection_keeps_sql(self, mock_client):
    """Omitting a connection preserves the previous SQL byte for byte."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
    )

    await client.generate_text("Test prompt")

    query = mock_client.query.call_args.args[0]
    assert "connection_id" not in query
    old_query = (
        "\n"
        "  SELECT\n"
        "    gen.*\n"
        "  FROM (\n"
        "    SELECT\n"
        "      AI.GENERATE(\n"
        "        prompt => @prompt,\n"
        "        endpoint => 'gemini-3.8-flash',\n"
        "        model_params => JSON "
        '\'{"generationConfig": {"temperature": 0.3, '
        '"maxOutputTokens": 1024}}\'\n'
        "      ) AS gen\n"
        "  )\n"
        "  "
    )
    assert query == old_query

  @pytest.mark.asyncio
  async def test_generate_text_blank_connection_uses_default(self, mock_client):
    """A blank per-call connection falls back to the client's."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="us.default_connection",
    )

    await client.generate_text("Test prompt", connection_id="  ")

    query = mock_client.query.call_args.args[0]
    assert "connection_id => 'us.default_connection'" in query
    assert re.search(r"endpoint => '[^']*',\s*connection_id => '", query)

  @pytest.mark.asyncio
  async def test_generate_text_rejects_non_string_connection(
      self, ai_client, mock_client
  ):
    """A bad per-call connection is rejected before querying."""
    with pytest.raises(ValueError, match="connection_id must be a string"):
      await ai_client.generate_text("Test prompt", connection_id=123)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_generate_text_validates_before_lazy_client_access(self):
    """Argument validation precedes lazy-client construction."""
    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client"
    ) as make_client:
      client = BigQueryAIClient("p", "d")

      with pytest.raises(ValueError, match="connection_id must be a string"):
        await client.generate_text("prompt", connection_id=123)

    make_client.assert_not_called()

  @pytest.mark.asyncio
  async def test_null_result_with_status(self, ai_client, mock_client, caplog):
    """A row with a NULL result and a status must not surface as None."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {"result": None, "status": "quota exceeded"}
    ]
    mock_client.query.return_value = mock_query_job

    assert await ai_client.generate_text("Test prompt") == ""
    assert "quota exceeded" in caplog.text
    assert await ai_client.analyze_trace("trace", "analyze") == {
        "raw_analysis": ""
    }

  @pytest.mark.asyncio
  async def test_generate_text_empty_result(self, ai_client, mock_client):
    """Test text generation with empty result."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = []
    mock_client.query.return_value = mock_query_job

    result = await ai_client.generate_text("Test prompt")

    assert result == ""

  @pytest.mark.asyncio
  async def test_generate_embeddings(self, ai_client, mock_client):
    """Test embedding generation."""
    mock_results = [
        {"content": "Text 1", "embedding": [0.1, 0.2, 0.3]},
        {"content": "Text 2", "embedding": [0.4, 0.5, 0.6]},
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    results = await ai_client.generate_embeddings(["Text 1", "Text 2"])

    assert len(results) == 2
    assert results[0].text == "Text 1"
    assert results[0].embedding == [0.1, 0.2, 0.3]

  @pytest.mark.asyncio
  async def test_legacy_embedding_failures_are_summarized(
      self, mock_client, caplog
  ):
    """Legacy per-row failures are retained and summarized once."""
    mock_client.query.return_value.result.return_value = [
        {
            "content": "Success",
            "embedding": [0.1, 0.2],
            "status": "  ",
        },
        {
            "content": "First failure",
            "embedding": None,
            "status": " quota exceeded\n##[warning] ",
        },
        {
            "content": "Second failure",
            "embedding": None,
            "status": "internal error",
        },
    ]
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        embedding_model="p.d.embedding_model",
    )

    with caplog.at_level(logging.WARNING):
      results = await client.generate_embeddings(
          ["Success", "First failure", "Second failure"]
      )

    query = mock_client.query.call_args.args[0]
    assert "ml_generate_embedding_status as status" in query.lower()
    assert results[0].embedding == [0.1, 0.2]
    assert results[0].metadata == {"status": ""}
    assert results[1].embedding == []
    assert results[1].metadata == {"status": "quota exceeded\n##[warning]"}
    assert results[2].embedding == []
    assert results[2].metadata == {"status": "internal error"}
    warnings = [
        record for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "2 of 3 row(s)" in warnings[0].message
    assert "quota exceeded\\n##\\x5bwarning]" in warnings[0].message
    assert "quota exceeded\n##[warning]" not in caplog.text

  @pytest.mark.asyncio
  async def test_legacy_embedding_successes_do_not_warn(
      self, mock_client, caplog
  ):
    """Successful and whitespace-status legacy rows emit no warning."""
    mock_client.query.return_value.result.return_value = [
        {"content": "One", "embedding": [0.1], "status": ""},
        {"content": "Two", "embedding": [0.2], "status": "  \n"},
    ]
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        embedding_model="p.d.embedding_model",
    )

    with caplog.at_level(logging.WARNING):
      results = await client.generate_embeddings(["One", "Two"])

    assert [result.metadata for result in results] == [
        {"status": ""},
        {"status": ""},
    ]
    assert not caplog.records

  @pytest.mark.asyncio
  async def test_generate_embeddings_uses_connection(self, mock_client):
    """The client's connection is passed to AI.EMBED."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="us.embedding_connection",
    )

    await client.generate_embeddings(["Text"])

    query = mock_client.query.call_args.args[0]
    assert (
        "endpoint => 'text-embedding-005',\n"
        "      connection_id => 'us.embedding_connection'"
    ) in query

  @pytest.mark.asyncio
  async def test_legacy_embeddings_do_not_add_connection(self, mock_client):
    """The model-backed legacy path does not render a connection."""
    mock_client.query.return_value.result.return_value = []
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        connection_id="us.embedding_connection",
        embedding_model="p.d.embedding_model",
    )

    await client.generate_embeddings(["Text"])

    query = mock_client.query.call_args.args[0]
    assert "ML.GENERATE_EMBEDDING" in query
    assert "connection_id" not in query

  @pytest.mark.asyncio
  async def test_generate_embeddings_empty(self, ai_client):
    """Test embedding generation with empty input."""
    results = await ai_client.generate_embeddings([])

    assert results == []

  @pytest.mark.asyncio
  async def test_analyze_trace(self, ai_client, mock_client):
    """Test trace analysis."""
    mock_results = [{"result": '{"score": 8, "feedback": "Good"}'}]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    result = await ai_client.analyze_trace(
        trace_text="TOOL_STARTING: search\nTOOL_COMPLETED: search",
        analysis_prompt="Analyze this trace",
    )

    assert result.get("score") == 8
    assert result.get("feedback") == "Good"


class TestEmbeddingSearchClient:
  """Tests for EmbeddingSearchClient class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def search_client(self, mock_client):
    """Create search client with mock."""
    return EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_search(self, search_client, mock_client):
    """Test vector similarity search."""
    mock_results = [
        {
            "session_id": "sess-1",
            "content": "Weather forecast",
            "timestamp": datetime.now(timezone.utc),
            "distance": 0.1,
        },
        {
            "session_id": "sess-2",
            "content": "News headlines",
            "timestamp": datetime.now(timezone.utc),
            "distance": 0.3,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    results = await search_client.search(
        query_embedding=[0.1, 0.2, 0.3],
        top_k=10,
    )

    assert len(results) == 2
    assert results[0]["session_id"] == "sess-1"
    assert results[0]["similarity"] == 0.9  # 1.0 - 0.1

  def test_search_sql_guards_zero_vectors_and_filters_invalid_distances(self):
    """Search must guard cosine distance and filter invalid results."""
    query = EmbeddingSearchClient._VECTOR_SEARCH_QUERY

    assert "ARRAY_LENGTH(embedding) > 0" in query
    assert "ARRAY_LENGTH(embedding) = ARRAY_LENGTH(@query_embedding)" in query
    assert "SELECT SUM(x * x) FROM UNNEST(embedding) AS x" in query
    assert "ML.DISTANCE(embedding, @query_embedding, 'COSINE')" in query
    finite_filter = (
        "WHERE distance IS NOT NULL\n"
        "    AND NOT IS_NAN(distance)\n"
        "    AND NOT IS_INF(distance)"
    )
    assert finite_filter in query
    assert query.index(finite_filter) < query.index("ORDER BY distance ASC")
    assert query.index(finite_filter) < query.index("LIMIT @top_k")

  @pytest.mark.asyncio
  async def test_search_skips_non_finite_distance_rows(
      self, search_client, mock_client
  ):
    """Invalid distances must not discard otherwise valid results."""
    mock_client.query.return_value.result.return_value = [
        {
            "session_id": "null-distance",
            "content": "Generic missing distance",
            "timestamp": datetime.now(timezone.utc),
            "distance": None,
        },
        {
            "session_id": "nan-distance",
            "content": "Non-finite cosine distance",
            "timestamp": datetime.now(timezone.utc),
            "distance": float("nan"),
        },
        {
            "session_id": "positive-infinity",
            "content": "Positive infinite distance",
            "timestamp": datetime.now(timezone.utc),
            "distance": float("inf"),
        },
        {
            "session_id": "negative-infinity",
            "content": "Negative infinite distance",
            "timestamp": datetime.now(timezone.utc),
            "distance": -float("inf"),
        },
        {
            "session_id": "exact-match",
            "content": "An exact match",
            "timestamp": datetime.now(timezone.utc),
            "distance": 0.0,
        },
        {
            "session_id": "valid",
            "content": "A valid match",
            "timestamp": datetime.now(timezone.utc),
            "distance": 0.25,
        },
    ]

    results = await search_client.search([0.1, 0.2])

    assert [result["session_id"] for result in results] == [
        "exact-match",
        "valid",
    ]
    assert results[0]["similarity"] == 1.0
    assert results[1]["similarity"] == 0.75

  @pytest.mark.asyncio
  async def test_search_with_filters(self, search_client, mock_client):
    """Test search with user and time filters."""
    mock_results = [
        {
            "session_id": "sess-1",
            "content": "Test content",
            "timestamp": datetime.now(timezone.utc),
            "distance": 0.2,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    results = await search_client.search(
        query_embedding=[0.1, 0.2],
        top_k=5,
        user_id="user-123",
        since_days=7,
    )

    assert len(results) == 1
    # Verify query was called with filters
    mock_client.query.assert_called_once()

  @pytest.mark.asyncio
  async def test_search_rejects_empty_embedding(
      self, search_client, mock_client
  ):
    with pytest.raises(ValueError, match="query_embedding must not be empty"):
      await search_client.search([])

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_search_accepts_numpy_embedding(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")
    mock_client.query.return_value.result.return_value = []

    await search_client.search(np.array([0.1, 0.2]))

    job_config = mock_client.query.call_args.kwargs["job_config"]
    embedding_param = next(
        param
        for param in job_config.query_parameters
        if param.name == "query_embedding"
    )
    assert embedding_param.values == [0.1, 0.2]
    assert all(type(value) is float for value in embedding_param.values)

  @pytest.mark.asyncio
  async def test_search_rejects_empty_numpy_embedding(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="query_embedding must not be empty"):
      await search_client.search(np.array([]))

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  @pytest.mark.parametrize("query_embedding", [None, [0.1, None]])
  async def test_search_rejects_non_numeric_embedding(
      self, search_client, mock_client, query_embedding
  ):
    with pytest.raises(
        ValueError, match="query_embedding must be a sequence of numbers"
    ):
      await search_client.search(query_embedding)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "query_embedding",
      [
          b"12",
          bytearray(b"12"),
          "123",
          ["1.0", "2.0"],
          [Decimal("1.0")],
          {1: "a"},
          {1.0},
          [True, False],
          [10**400],
      ],
  )
  async def test_search_rejects_non_real_embedding_values(
      self, search_client, mock_client, query_embedding
  ):
    with pytest.raises(
        ValueError, match="query_embedding must be a sequence of numbers"
    ):
      await search_client.search(query_embedding)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_search_rejects_numpy_boolean_embedding(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")

    with pytest.raises(
        ValueError, match="query_embedding must be a sequence of numbers"
    ):
      await search_client.search(np.array([True, False]))

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  @pytest.mark.parametrize("query_embedding", [[0.0, -0.0], [1e-300, 0.0]])
  async def test_search_rejects_all_zero_embedding(
      self, search_client, mock_client, query_embedding
  ):
    with pytest.raises(
        ValueError, match="query_embedding must not be all zeros"
    ):
      await search_client.search(query_embedding)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_search_rejects_non_finite_embedding(
      self, search_client, mock_client
  ):
    with pytest.raises(
        ValueError, match="query_embedding must hold finite numbers"
    ):
      await search_client.search([0.1, float("nan")])

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_search_accepts_generator_embedding(
      self, search_client, mock_client
  ):
    mock_client.query.return_value.result.return_value = []

    await search_client.search(value for value in [0.1, 0.2])

    job_config = mock_client.query.call_args.kwargs["job_config"]
    embedding_param = next(
        param
        for param in job_config.query_parameters
        if param.name == "query_embedding"
    )
    assert embedding_param.values == [0.1, 0.2]

  @pytest.mark.asyncio
  async def test_search_rejects_two_dimensional_numpy_embedding(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")

    with pytest.raises(
        ValueError, match="query_embedding must be a sequence of numbers"
    ):
      await search_client.search(np.array([[0.1, 0.2]]))

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_search_accepts_numpy_integer_parameters(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")
    mock_client.query.return_value.result.return_value = []

    await search_client.search([0.1], top_k=np.int64(3), since_days=np.int64(1))

    job_config = mock_client.query.call_args.kwargs["job_config"]
    params = {param.name: param for param in job_config.query_parameters}
    assert params["top_k"].value == 3
    assert type(params["top_k"].value) is int
    assert params["since_days"].value == 1
    assert type(params["since_days"].value) is int
    json.dumps(job_config.to_api_repr())

  @pytest.mark.asyncio
  @pytest.mark.parametrize("top_k", [0, -1, True, "3", 2.5])
  async def test_search_rejects_invalid_top_k(
      self, search_client, mock_client, top_k
  ):
    with pytest.raises(ValueError, match="top_k must be a positive integer"):
      await search_client.search([0.1], top_k=top_k)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  @pytest.mark.parametrize("since_days", [0, -1, True, "3", 2.5])
  async def test_search_rejects_invalid_since_days(
      self, search_client, mock_client, since_days
  ):
    with pytest.raises(
        ValueError, match="since_days must be a positive integer"
    ):
      await search_client.search([0.1], since_days=since_days)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_build_embeddings_index(self, search_client, mock_client):
    """Test building embeddings index."""

    class UnexpectedSummaryRows:

      def __init__(self):
        self.iteration_attempts = 0

      def __iter__(self):
        self.iteration_attempts += 1
        return iter(())

    summary_rows = UnexpectedSummaryRows()
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = summary_rows
    mock_client.query.return_value = mock_query_job

    success = await search_client.build_embeddings_index(since_days=30)

    assert success is True
    assert summary_rows.iteration_attempts == 0
    mock_client.query.assert_called_once()

  @pytest.mark.asyncio
  async def test_build_embeddings_index_uses_escaped_connection(
      self, mock_client
  ):
    """The AI.EMBED index query uses one escaped connection literal."""
    mock_client.query.return_value.result.return_value = None
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        connection_id="  us.connection'--  ",
    )

    assert await client.build_embeddings_index() is True

    query = mock_client.query.call_args.args[0]
    assert "connection_id => 'us.connection\\'--'" in query
    assert re.search(r"endpoint => '[^']*',\s*connection_id => '", query)

  @pytest.mark.asyncio
  async def test_legacy_index_does_not_add_connection(self, mock_client):
    """The model-backed legacy path does not render a connection."""
    mock_client.query.return_value.result.return_value = None
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        embedding_model="project.dataset.model",
        connection_id="us.connection",
    )

    assert await client.build_embeddings_index() is True

    query = mock_client.query.call_args.args[0]
    assert "connection_id" not in query

  @pytest.mark.asyncio
  async def test_legacy_index_all_failed_uses_error_path(
      self, mock_client, caplog
  ):
    """All failed non-empty rows prevent the staged index replacement."""
    mock_client.query.return_value.result.side_effect = RuntimeError(
        "ML.GENERATE_EMBEDDING failed for all non-empty rows"
    )
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        embedding_model="project.dataset.model",
    )

    with caplog.at_level(logging.ERROR):
      assert await client.build_embeddings_index() is False

    assert "Failed to build embeddings index" in caplog.text
    assert "ML.GENERATE_EMBEDDING failed" in caplog.text

  @pytest.mark.asyncio
  async def test_legacy_index_partial_failure_warns(self, mock_client, caplog):
    """Successful staged rows are indexed while failures are reported."""
    mock_client.query.return_value.result.return_value = [
        {"failed_rows": 2, "total_rows": 5}
    ]
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        embedding_model="project.dataset.model",
    )

    with caplog.at_level(logging.WARNING):
      assert await client.build_embeddings_index() is True

    assert "failed for 2 of 5 row(s)" in caplog.text

  @pytest.mark.asyncio
  async def test_legacy_index_consumes_summary_off_event_loop(
      self, mock_client
  ):
    """Lazy summary rows are consumed by an executor worker."""
    event_loop_thread = threading.get_ident()
    consumed_threads = []

    class LazyRows:

      def __iter__(self):
        consumed_threads.append(threading.get_ident())
        return iter([{"failed_rows": 0, "total_rows": 1}])

    mock_client.query.return_value.result.return_value = LazyRows()
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        embedding_model="project.dataset.model",
    )

    assert await client.build_embeddings_index() is True
    assert consumed_threads
    assert all(thread_id != event_loop_thread for thread_id in consumed_threads)

  @pytest.mark.asyncio
  async def test_legacy_index_summary_fetch_failure_warns(
      self, mock_client, caplog
  ):
    """A failed summary fetch does not undo a replaced index."""

    class BrokenRows:

      def __iter__(self):
        raise RuntimeError("summary unavailable")

    mock_client.query.return_value.result.return_value = BrokenRows()
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        embedding_model="project.dataset.model",
    )

    with caplog.at_level(logging.WARNING):
      assert await client.build_embeddings_index() is True

    assert "failure counts could not be fetched" in caplog.text

  def test_non_string_connection_rejected(self, mock_client):
    """A bad index connection is rejected before any query."""
    with pytest.raises(ValueError, match="connection_id must be a string"):
      EmbeddingSearchClient(
          project_id="test-project",
          dataset_id="test-dataset",
          client=mock_client,
          connection_id=123,
      )

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_build_embeddings_index_accepts_numpy_integer(
      self, search_client, mock_client
  ):
    np = pytest.importorskip("numpy")
    mock_client.query.return_value.result.return_value = None

    assert await search_client.build_embeddings_index(np.int64(1)) is True

    job_config = mock_client.query.call_args.kwargs["job_config"]
    days_param = job_config.query_parameters[0]
    assert days_param.value == 1
    assert type(days_param.value) is int
    json.dumps(job_config.to_api_repr())

  @pytest.mark.asyncio
  @pytest.mark.parametrize("since_days", [None, False, True, 0, -1, "3", 2.5])
  async def test_build_embeddings_index_rejects_invalid_since_days(
      self, search_client, mock_client, since_days
  ):
    with pytest.raises(
        ValueError, match="since_days must be a positive integer"
    ):
      await search_client.build_embeddings_index(since_days=since_days)

    mock_client.query.assert_not_called()

  @pytest.mark.asyncio
  @pytest.mark.parametrize("embedding_model", [None, "proj.ds.embedding_model"])
  async def test_search_reads_the_table_the_index_writes(
      self, mock_client, embedding_model
  ):
    """build_embeddings_index then search() must use the same table."""
    kwargs = {"embedding_model": embedding_model} if embedding_model else {}
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        embeddings_table="my_embeddings",
        client=mock_client,
        **kwargs,
    )
    mock_client.query.return_value.result.return_value = []

    assert await client.build_embeddings_index() is True
    await client.search([0.1, 0.2])

    build_sql = mock_client.query.call_args_list[0].args[0]
    search_sql = mock_client.query.call_args_list[1].args[0]
    assert (
        "CREATE OR REPLACE TABLE `test-project.test-dataset.my_embeddings`\n"
        in build_sql
    )
    assert "FROM `test-project.test-dataset.my_embeddings`" in search_sql
    assert "_indexed" not in build_sql
    assert "PARTITION BY DATE(timestamp)" in build_sql
    assert "CLUSTER BY user_id, event_type" in build_sql

  @pytest.mark.asyncio
  @pytest.mark.parametrize("embedding_model", [None, "proj.ds.embedding_model"])
  async def test_build_embeddings_index_falls_back_to_response_text(
      self, mock_client, embedding_model
  ):
    """Shipped fallback expressions preserve and select the right text."""
    kwargs = {"embedding_model": embedding_model} if embedding_model else {}
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
        **kwargs,
    )
    mock_client.query.return_value.result.return_value = None

    assert await client.build_embeddings_index() is True

    shipped_sql = mock_client.query.call_args.args[0]
    expressions = []
    offset = 0
    while True:
      start = shipped_sql.find("COALESCE(", offset)
      if start < 0:
        break
      depth = 0
      for end in range(start, len(shipped_sql)):
        if shipped_sql[end] == "(":
          depth += 1
        elif shipped_sql[end] == ")":
          depth -= 1
          if depth == 0:
            expression = shipped_sql[start : end + 1]
            if "$.text_summary" in expression and "$.response" in expression:
              expressions.append(expression)
            offset = end + 1
            break
      else:
        pytest.fail("Unbalanced COALESCE expression in shipped SQL")

    expected_count = 3 if embedding_model else 4
    assert len(expressions) == expected_count
    assert (
        len({" ".join(expression.split()) for expression in expressions}) == 1
    )
    sql = " ".join(shipped_sql.split())
    fb = " ".join(expressions[0].split())
    summary = "JSON_EXTRACT_SCALAR(e.content, '$.text_summary')"
    assert f"{fb} as content" in sql
    assert f"{fb} IS NOT NULL" in sql
    assert f"TRIM({fb}) != ''" in sql
    assert sql.count(summary) == 2 * len(expressions)
    if embedding_model is None:
      assert f"AI.EMBED( {fb}," in sql

    sqlite_expression = expressions[0]
    sqlite_expression, summary_replacements = re.subn(
        r"JSON_EXTRACT_SCALAR\(e\.content, '\$\.text_summary'\)",
        "json_extract(content, '$.text_summary')",
        sqlite_expression,
    )
    sqlite_expression, response_replacements = re.subn(
        r"JSON_EXTRACT_SCALAR\(e\.content, '\$\.response'\)",
        "json_extract(content, '$.response')",
        sqlite_expression,
    )
    sqlite_expression, if_replacements = re.subn(
        r"\bIF\(", "IIF(", sqlite_expression
    )
    assert (summary_replacements, response_replacements, if_replacements) == (
        2,
        1,
        1,
    )

    rows = [
        ('{"text_summary": "   ", "response": "response text"}',),
        ('{"text_summary": "  summary text  ", "response": "ignored"}',),
        ('{"response": "response only"}',),
        ('{"text_summary": " ", "response": "  "}',),
    ]
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
      connection.execute("CREATE TABLE events (content TEXT)")
      connection.executemany("INSERT INTO events VALUES (?)", rows)
      selected = connection.execute(
          f"SELECT {sqlite_expression} FROM events "
          f"WHERE {sqlite_expression} IS NOT NULL "
          f"AND TRIM({sqlite_expression}) != ''"
      ).fetchall()

    assert selected == [
        ("response text",),
        ("  summary text  ",),
        ("response only",),
    ]

  @pytest.mark.asyncio
  @pytest.mark.parametrize("embedding_model", [None, "proj.ds.embedding_model"])
  @pytest.mark.parametrize(
      "source_table,embeddings_table",
      [
          ("agent_events", "agent_events"),
          ("agent_events", "Agent_Events"),
          ("agent_events_*", "agent_events_20260101"),
          ("agent_events_*", "agent_events_embeddings"),
          ("AGENT_EVENTS*", "agent_events"),
      ],
  )
  async def test_build_embeddings_index_rejects_same_source_table(
      self, mock_client, embedding_model, source_table, embeddings_table
  ):
    """build_embeddings_index must not overwrite source_table or its wildcard matches."""
    kwargs = {"embedding_model": embedding_model} if embedding_model else {}
    client = EmbeddingSearchClient(
        project_id="test-project",
        dataset_id="test-dataset",
        source_table=source_table,
        embeddings_table=embeddings_table,
        client=mock_client,
        **kwargs,
    )

    with pytest.raises(ValueError, match="embeddings_table must differ"):
      await client.build_embeddings_index()

    mock_client.query.assert_not_called()


class TestAnomalyDetector:
  """Tests for AnomalyDetector class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def detector(self, mock_client):
    """Create anomaly detector with mock."""
    return AnomalyDetector(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_train_latency_model(self, detector, mock_client):
    """Test training latency anomaly model."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = None
    mock_client.query.return_value = mock_query_job

    success = await detector.train_latency_model(training_days=30)

    assert success is True

  @pytest.mark.asyncio
  async def test_detect_latency_anomalies(self, detector, mock_client):
    """Test detecting latency anomalies."""
    now = datetime.now(timezone.utc)
    mock_results = [
        {
            "hour": now,
            "avg_latency": 5000,
            "anomaly_probability": 0.98,
            "lower_bound": 100,
            "upper_bound": 500,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    anomalies = await detector.detect_latency_anomalies(since_hours=24)

    assert len(anomalies) == 1
    assert anomalies[0].anomaly_type == AnomalyType.LATENCY_SPIKE
    assert anomalies[0].severity == 0.98
    assert "5000ms" in anomalies[0].description

  @pytest.mark.asyncio
  async def test_detect_latency_anomalies_empty(self, detector, mock_client):
    """Test detecting anomalies with no results."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = []
    mock_client.query.return_value = mock_query_job

    anomalies = await detector.detect_latency_anomalies(since_hours=24)

    assert anomalies == []

  @pytest.mark.asyncio
  async def test_train_behavior_model(self, detector, mock_client):
    """Test training behavior anomaly model."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = None
    mock_client.query.return_value = mock_query_job

    success = await detector.train_behavior_model()

    assert success is True
    # Should have called query twice (features table + model)
    assert mock_client.query.call_count == 2

  @pytest.mark.asyncio
  async def test_detect_behavior_anomalies(self, detector, mock_client):
    """Test detecting behavioral anomalies."""
    mock_results = [
        {
            "session_id": "sess-123",
            "total_events": 50,
            "tool_calls": 20,
            "tool_errors": 10,
            "llm_calls": 15,
            "avg_latency": 1000,
            "session_duration": 300,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    anomalies = await detector.detect_behavior_anomalies(since_hours=24)

    assert len(anomalies) == 1
    # High error rate should be detected as tool failure pattern
    assert anomalies[0].anomaly_type == AnomalyType.TOOL_FAILURE_PATTERN
    assert "sess-123" in anomalies[0].affected_sessions


class TestBatchEvaluator:
  """Tests for BatchEvaluator class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def evaluator(self, mock_client):
    """Create batch evaluator with mock."""
    return BatchEvaluator(
        project_id="test-project",
        dataset_id="test-dataset",
        client=mock_client,
    )

  def test_default_endpoint(self, mock_client):
    """Test default endpoint value."""
    ev = BatchEvaluator(
        project_id="p",
        dataset_id="d",
        client=mock_client,
    )
    assert ev.endpoint == "gemini-3.8-flash"

  def test_limit_keeps_the_latest_sessions(self):
    """The newest sessions are kept, the same ones on every run."""
    before_limit, _ = BatchEvaluator._BATCH_EVALUATION_QUERY.split(
        "LIMIT @limit"
    )
    assert before_limit.rstrip().endswith(
        "ORDER BY MAX(timestamp) DESC, session_id"
    )

  def test_custom_endpoint(self, mock_client):
    """Test custom endpoint."""
    ev = BatchEvaluator(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        endpoint="gemini-2.5-pro",
    )
    assert ev.endpoint == "gemini-2.5-pro"

  def test_eval_model_as_endpoint_alias(self, mock_client):
    """Test eval_model backward compatibility."""
    ev = BatchEvaluator(
        project_id="p",
        dataset_id="d",
        client=mock_client,
        eval_model="p.d.eval_model",
    )
    assert ev.endpoint == "p.d.eval_model"
    assert ev.eval_model == "p.d.eval_model"

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      ("location", "expected"),
      [
          ("US", "gemini-3.8-flash"),
          ("EU", "gemini-3.8-flash"),
          (
              "asia-south1",
              "https://aiplatform.googleapis.com/v1/projects/p/"
              "locations/global/publishers/google/models/"
              "gemini-3.8-flash",
          ),
      ],
  )
  async def test_evaluate_resolves_endpoint_by_location(
      self, mock_client, location, expected
  ):
    """The emitted endpoint follows the query client's location."""
    mock_client.location = location
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()

    query = mock_client.query.call_args.args[0]
    assert f"endpoint => '{expected}'" in query
    assert evaluator.endpoint == "gemini-3.8-flash"

  @pytest.mark.asyncio
  async def test_evaluate_client_location_precedes_configured(
      self, mock_client
  ):
    """The submitting client's location wins over configured location."""
    mock_client.location = "US"
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator(
        "p", "d", client=mock_client, location="asia-south1"
    )

    await evaluator.evaluate_recent_sessions()

    query = mock_client.query.call_args.args[0]
    assert "endpoint => 'gemini-3.8-flash'" in query

  @pytest.mark.asyncio
  async def test_evaluate_passes_location_to_lazy_client(self):
    """A configured location reaches the client that submits the job."""
    mock_client = MagicMock(location="asia-south1")
    mock_client.query.return_value.result.return_value = []
    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client",
        return_value=mock_client,
    ) as make_client:
      evaluator = BatchEvaluator("p", "d", location="asia-south1")
      await evaluator.evaluate_recent_sessions()

    make_client.assert_called_once_with("p", location="asia-south1")

  @pytest.mark.asyncio
  async def test_evaluate_catches_lazy_client_failure(self):
    """Lazy-client construction failures retain the empty fallback."""
    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client",
        side_effect=RuntimeError("no credentials"),
    ):
      evaluator = BatchEvaluator("p", "d")

      assert await evaluator.evaluate_recent_sessions() == []

  @pytest.mark.asyncio
  async def test_evaluate_builds_lazy_client_off_event_loop(self):
    """Lazy-client construction does not block the event-loop thread."""
    event_loop_thread = threading.get_ident()
    client_thread = None
    mock_client = MagicMock(location="US")
    mock_client.query.return_value.result.return_value = []

    def make_client(*args, **kwargs):
      nonlocal client_thread
      client_thread = threading.get_ident()
      return mock_client

    with patch(
        "bigquery_agent_analytics.ai_ml_integration.make_bq_client",
        side_effect=make_client,
    ):
      evaluator = BatchEvaluator("p", "d")
      assert await evaluator.evaluate_recent_sessions() == []

    assert client_thread != event_loop_thread
    assert client_thread is not None

  @pytest.mark.asyncio
  async def test_evaluate_uses_dataset_location_fallback(self, mock_client):
    """A dataset lookup supplies the location only when otherwise unset."""
    mock_client.location = None
    mock_client.get_dataset.return_value = SimpleNamespace(
        location="asia-south1"
    )
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_called_once_with("p.d")
    query = mock_client.query.call_args.args[0]
    assert (
        "endpoint => 'https://aiplatform.googleapis.com/v1/projects/p/"
        "locations/global/publishers/google/models/gemini-3.8-flash'"
    ) in query

  @pytest.mark.asyncio
  async def test_evaluate_caches_successful_dataset_location(self, mock_client):
    """A successful dataset location lookup is reused on later calls."""
    mock_client.location = None
    mock_client.get_dataset.return_value = SimpleNamespace(
        location="asia-south1"
    )
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_called_once_with("p.d")
    for call in mock_client.query.call_args_list:
      assert "locations/global/publishers/google/models" in call.args[0]

  @pytest.mark.asyncio
  async def test_evaluate_retries_failed_dataset_location(self, mock_client):
    """A failed dataset lookup is retried and a later success is cached."""
    mock_client.location = None
    mock_client.get_dataset.side_effect = [
        RuntimeError("no metadata"),
        SimpleNamespace(location="asia-south1"),
    ]
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()

    assert mock_client.get_dataset.call_count == 2
    queries = [call.args[0] for call in mock_client.query.call_args_list]
    assert "endpoint => 'gemini-3.8-flash'" in queries[0]
    assert all(
        "locations/global/publishers/google/models" in query
        for query in queries[1:]
    )

  @pytest.mark.asyncio
  async def test_evaluate_does_not_cache_blank_dataset_location(
      self, mock_client
  ):
    """A blank dataset location is retried rather than cached."""
    mock_client.location = None
    mock_client.get_dataset.side_effect = [
        SimpleNamespace(location="  "),
        SimpleNamespace(location="asia-south1"),
    ]
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()

    assert mock_client.get_dataset.call_count == 2
    assert "endpoint => 'gemini-3.8-flash'" in (
        mock_client.query.call_args_list[0].args[0]
    )
    assert "locations/global/publishers/google/models" in (
        mock_client.query.call_args_list[1].args[0]
    )

  @pytest.mark.asyncio
  async def test_evaluate_location_change_wins_over_cache(self, mock_client):
    """A location configured later takes precedence over the cache."""
    mock_client.location = None
    mock_client.get_dataset.return_value = SimpleNamespace(
        location="asia-south1"
    )
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()
    evaluator.location = "US"
    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_called_once_with("p.d")
    first, cached, explicit = [
        call.args[0] for call in mock_client.query.call_args_list
    ]
    assert "locations/global/publishers/google/models" in first
    assert "locations/global/publishers/google/models" in cached
    assert "endpoint => 'gemini-3.8-flash'" in explicit

  @pytest.mark.asyncio
  async def test_evaluate_client_location_change_wins_over_cache(
      self, mock_client
  ):
    """A client location set later takes precedence over the cache."""
    mock_client.location = None
    mock_client.get_dataset.return_value = SimpleNamespace(location="US")
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    mock_client.location = "asia-south1"
    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_called_once_with("p.d")
    cached, client_location = [
        call.args[0] for call in mock_client.query.call_args_list
    ]
    assert "endpoint => 'gemini-3.8-flash'" in cached
    assert (
        "endpoint => 'https://aiplatform.googleapis.com/v1/projects/p/"
        "locations/global/publishers/google/models/gemini-3.8-flash'"
    ) in client_location

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      ("field", "value", "dataset_ref"),
      [
          ("project_id", "new-project", "new-project.d"),
          ("dataset_id", "new_dataset", "p.new_dataset"),
      ],
  )
  async def test_evaluate_cache_is_scoped_to_dataset(
      self, mock_client, field, value, dataset_ref
  ):
    """Changing either dataset identity cannot reuse its old location."""
    mock_client.location = None
    mock_client.get_dataset.side_effect = [
        SimpleNamespace(location="asia-south1"),
        SimpleNamespace(location="US"),
    ]
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    await evaluator.evaluate_recent_sessions()
    setattr(evaluator, field, value)
    await evaluator.evaluate_recent_sessions()

    first, cached, changed = [
        call.args[0] for call in mock_client.query.call_args_list
    ]
    expected = (
        "endpoint => 'https://aiplatform.googleapis.com/v1/projects/p/"
        "locations/global/publishers/google/models/gemini-3.8-flash'"
    )
    assert expected in first
    assert expected in cached
    assert "endpoint => 'gemini-3.8-flash'" in changed
    assert [
        call.args[0] for call in mock_client.get_dataset.call_args_list
    ] == ["p.d", dataset_ref]

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      ("endpoint", "expected"),
      [
          (
              "gemini-3.9-pro",
              "https://aiplatform.googleapis.com/v1/projects/p/"
              "locations/global/publishers/google/models/gemini-3.9-pro",
          ),
          (
              "https://aiplatform.googleapis.com/v1/projects/p/locations/"
              "global/publishers/google/models/gemini-3.9-pro",
              "https://aiplatform.googleapis.com/v1/projects/p/locations/"
              "global/publishers/google/models/gemini-3.9-pro",
          ),
      ],
  )
  async def test_evaluate_cached_location_resolves_changed_endpoint(
      self, mock_client, endpoint, expected
  ):
    """A cached location resolves each later endpoint independently."""
    mock_client.location = None
    mock_client.get_dataset.return_value = SimpleNamespace(
        location="asia-south1"
    )
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    await evaluator.evaluate_recent_sessions()
    evaluator.endpoint = endpoint
    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_called_once_with("p.d")
    query = mock_client.query.call_args.args[0]
    assert f"endpoint => '{expected}'" in query

  @pytest.mark.asyncio
  async def test_evaluate_failed_dataset_lookup_keeps_endpoint(
      self, mock_client, caplog
  ):
    """A failed location hint lookup warns with safe, useful context."""
    mock_client.location = None
    mock_client.get_dataset.side_effect = RuntimeError(
        "no metadata\n##[warning]"
    )
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client)

    with caplog.at_level("WARNING"):
      await evaluator.evaluate_recent_sessions()

    query = mock_client.query.call_args.args[0]
    assert "endpoint => 'gemini-3.8-flash'" in query
    assert caplog.records[-1].levelname == "WARNING"
    assert "dataset p.d" in caplog.text
    assert "endpoint gemini-3.8-flash" in caplog.text
    assert "no metadata\\n##\\x5bwarning]" in caplog.text
    assert "no metadata\n##[warning]" not in caplog.text
    assert "##[" not in caplog.text
    assert "Grant bigquery.datasets.get or pass location" in caplog.text

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "endpoint",
      [
          "gemini-2.5-pro",
          "https://aiplatform.googleapis.com/v1/projects/p/locations/"
          "global/publishers/google/models/gemini-3.8-flash",
      ],
  )
  async def test_evaluate_skips_unneeded_dataset_lookup(
      self, mock_client, endpoint
  ):
    """Location-independent endpoint forms need no metadata lookup."""
    mock_client.location = None
    mock_client.query.return_value.result.return_value = []
    evaluator = BatchEvaluator("p", "d", client=mock_client, endpoint=endpoint)

    await evaluator.evaluate_recent_sessions()

    mock_client.get_dataset.assert_not_called()
    query = mock_client.query.call_args.args[0]
    assert f"endpoint => '{endpoint}'" in query

  @pytest.mark.asyncio
  async def test_evaluate_recent_sessions(self, evaluator, mock_client):
    """Test batch evaluation with typed AI.GENERATE output."""
    mock_results = [
        {
            "session_id": "sess-1",
            "trace_text": "USER: Hello\nAGENT: Hi there",
            "task_completion": 9,
            "efficiency": 8,
            "tool_usage": 7,
        },
        {
            "session_id": "sess-2",
            "trace_text": "USER: Help\nAGENT: Sure",
            "task_completion": 7,
            "efficiency": 6,
            "tool_usage": 8,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    results = await evaluator.evaluate_recent_sessions(days=1, limit=100)

    assert len(results) == 2
    assert results[0].session_id == "sess-1"
    assert results[0].task_completion == 0.9  # 9/10
    assert results[0].efficiency == 0.8  # 8/10
    assert results[0].tool_usage == 0.7  # 7/10
    assert results[0].error is None

  @pytest.mark.asyncio
  async def test_evaluate_recent_sessions_parse_error(
      self, evaluator, mock_client
  ):
    """Test handling of parse errors in typed output."""
    mock_results = [
        {
            "session_id": "sess-1",
            "trace_text": "USER: Hello",
            "task_completion": "invalid",
            "efficiency": None,
            "tool_usage": None,
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    results = await evaluator.evaluate_recent_sessions(days=1, limit=100)

    assert len(results) == 1
    assert results[0].error is not None
    assert "Failed to parse" in results[0].error

  @pytest.mark.asyncio
  async def test_store_evaluation_results(self, evaluator, mock_client):
    """Test storing evaluation results."""
    mock_client.insert_rows_json.return_value = []

    results = [
        BatchEvaluationResult(
            session_id="sess-1",
            task_completion=0.9,
            efficiency=0.8,
            tool_usage=0.7,
        ),
    ]

    success = await evaluator.store_evaluation_results(results)

    assert success is True
    mock_client.insert_rows_json.assert_called_once()

  @pytest.mark.asyncio
  async def test_store_evaluation_results_empty(self, evaluator, mock_client):
    """Test storing empty results."""
    success = await evaluator.store_evaluation_results([])

    assert success is True
    mock_client.insert_rows_json.assert_not_called()

  @pytest.mark.asyncio
  async def test_store_evaluation_results_error(self, evaluator, mock_client):
    """Test handling storage errors."""
    mock_client.insert_rows_json.return_value = [{"error": "Insert failed"}]

    results = [
        BatchEvaluationResult(
            session_id="sess-1",
            task_completion=0.9,
            efficiency=0.8,
            tool_usage=0.7,
        ),
    ]

    success = await evaluator.store_evaluation_results(results)

    assert success is False


# ================================================================== #
# AI Operator Migration Tests                                          #
# ================================================================== #


class TestAIEmbedMigration:
  """Tests for AI.EMBED migration from ML.GENERATE_EMBEDDING."""

  def test_ai_embed_query_template_exists(self):
    """AI.EMBED query template is defined on BigQueryAIClient."""
    assert hasattr(BigQueryAIClient, "_AI_EMBED_QUERY")
    assert "AI.EMBED" in BigQueryAIClient._AI_EMBED_QUERY
    assert "endpoint" in BigQueryAIClient._AI_EMBED_QUERY

  def test_legacy_embedding_query_preserved(self):
    """Legacy ML.GENERATE_EMBEDDING template is preserved."""
    assert hasattr(BigQueryAIClient, "_LEGACY_GENERATE_EMBEDDING_QUERY")
    assert (
        "ML.GENERATE_EMBEDDING"
        in BigQueryAIClient._LEGACY_GENERATE_EMBEDDING_QUERY
    )

  def test_default_embedding_endpoint(self):
    """Default embedding endpoint is text-embedding-005."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
    )
    assert client.embedding_endpoint == "text-embedding-005"
    assert client.embedding_model is None

  def test_custom_embedding_endpoint(self):
    """Custom embedding endpoint is respected."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
        embedding_endpoint="text-multilingual-embedding-002",
    )
    assert client.embedding_endpoint == "text-multilingual-embedding-002"

  def test_legacy_model_routes_to_ml_generate_embedding(self):
    """When embedding_model is a BQ ML ref, uses legacy path."""
    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
        embedding_model="p.d.text_embedding_model",
    )
    assert client.embedding_model == "p.d.text_embedding_model"

  @pytest.mark.asyncio
  async def test_generate_embeddings_uses_ai_embed_by_default(self):
    """Default path uses AI.EMBED."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {"content": "hello", "embedding": [0.1, 0.2]},
    ]
    mock_bq.query.return_value = mock_job

    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
    )
    results = await client.generate_embeddings(["hello"])

    assert len(results) == 1
    query_str = mock_bq.query.call_args[0][0]
    assert "AI.EMBED" in query_str
    assert "ML.GENERATE_EMBEDDING" not in query_str

  @pytest.mark.asyncio
  async def test_generate_embeddings_uses_legacy_when_model_set(self):
    """Legacy path is used when embedding_model is a BQ ML ref."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {"content": "hello", "embedding": [0.1, 0.2]},
    ]
    mock_bq.query.return_value = mock_job

    client = BigQueryAIClient(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
        embedding_model="p.d.text_embedding_model",
    )
    results = await client.generate_embeddings(["hello"])

    assert len(results) == 1
    query_str = mock_bq.query.call_args[0][0]
    assert "ML.GENERATE_EMBEDDING" in query_str
    assert "AI.EMBED" not in query_str


class TestEmbeddingSearchAIEmbedMigration:
  """Tests for EmbeddingSearchClient AI.EMBED migration."""

  def test_ai_embed_index_query_exists(self):
    """AI.EMBED index query template is defined."""
    assert hasattr(EmbeddingSearchClient, "_AI_EMBED_INDEX_QUERY")
    assert "AI.EMBED" in EmbeddingSearchClient._AI_EMBED_INDEX_QUERY

  def test_legacy_index_query_preserved(self):
    """Legacy ML.GENERATE_EMBEDDING index template is preserved."""
    assert hasattr(EmbeddingSearchClient, "_LEGACY_INDEX_EMBEDDINGS_QUERY")
    assert "ML.GENERATE_EMBEDDING" in (
        EmbeddingSearchClient._LEGACY_INDEX_EMBEDDINGS_QUERY
    )

  def test_default_uses_ai_embed(self):
    """Default (no embedding_model) uses AI.EMBED endpoint."""
    client = EmbeddingSearchClient(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
    )
    assert client.embedding_model is None
    assert client.embedding_endpoint == "text-embedding-005"

  def test_legacy_model_set(self):
    """When embedding_model is set, legacy path is used."""
    client = EmbeddingSearchClient(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
        embedding_model="p.d.text_embedding_model",
    )
    assert client.embedding_model == "p.d.text_embedding_model"

  @pytest.mark.asyncio
  async def test_plain_endpoint_as_model_uses_ai_embed(self):
    """A plain endpoint string (no dots) must NOT trigger the legacy path.

    Regression test: build_embeddings_index() previously used a bare
    ``if self.embedding_model:`` check, which incorrectly routed
    plain endpoint names like ``text-embedding-005`` to the legacy
    ``ML.GENERATE_EMBEDDING`` template.  The fix applies the same
    ``count('.') >= 2`` rule used by ``generate_embeddings()``.
    """
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_bq.query.return_value = mock_job
    mock_job.result.return_value = []

    client = EmbeddingSearchClient(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
        embedding_model="text-embedding-005",
    )
    await client.build_embeddings_index(since_days=7)

    executed_sql = mock_bq.query.call_args[0][0]
    assert "AI.EMBED" in executed_sql
    assert "ML.GENERATE_EMBEDDING" not in executed_sql


class TestAIDetectAnomaliesMigration:
  """Tests for AI.DETECT_ANOMALIES migration from ML.DETECT_ANOMALIES."""

  def test_ai_detect_anomalies_query_exists(self):
    """AI.DETECT_ANOMALIES query template is defined."""
    assert hasattr(AnomalyDetector, "_AI_DETECT_LATENCY_ANOMALIES_QUERY")
    assert "AI.DETECT_ANOMALIES" in (
        AnomalyDetector._AI_DETECT_LATENCY_ANOMALIES_QUERY
    )
    assert "anomaly_prob_threshold" in (
        AnomalyDetector._AI_DETECT_LATENCY_ANOMALIES_QUERY
    )
    assert "timestamp_col" in (
        AnomalyDetector._AI_DETECT_LATENCY_ANOMALIES_QUERY
    )
    assert "data_col" in (AnomalyDetector._AI_DETECT_LATENCY_ANOMALIES_QUERY)

  def test_legacy_detect_anomalies_preserved(self):
    """Legacy ML.DETECT_ANOMALIES template is preserved."""
    assert hasattr(AnomalyDetector, "_LEGACY_DETECT_LATENCY_ANOMALIES_QUERY")
    assert "ML.DETECT_ANOMALIES" in (
        AnomalyDetector._LEGACY_DETECT_LATENCY_ANOMALIES_QUERY
    )

  def test_default_uses_ai_detect_anomalies(self):
    """Default (use_legacy_anomaly_model=False) uses AI path."""
    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
    )
    assert detector.use_legacy_anomaly_model is False

  def test_legacy_flag(self):
    """use_legacy_anomaly_model=True selects ML path."""
    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
        use_legacy_anomaly_model=True,
    )
    assert detector.use_legacy_anomaly_model is True

  @pytest.mark.asyncio
  async def test_train_skipped_for_ai_path(self):
    """train_latency_model returns True immediately for AI path."""
    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=MagicMock(),
    )
    result = await detector.train_latency_model()
    assert result is True
    # Should NOT have called BigQuery
    detector.client.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_detect_uses_ai_by_default(self):
    """detect_latency_anomalies uses AI.DETECT_ANOMALIES by default."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "time_series_timestamp": datetime(
                2026, 3, 31, 12, tzinfo=timezone.utc
            ),
            "time_series_data": 5000.0,
            "is_anomaly": True,
            "anomaly_probability": 0.98,
            "lower_bound": 1000.0,
            "upper_bound": 3000.0,
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
    )
    anomalies = await detector.detect_latency_anomalies(since_hours=24)

    assert len(anomalies) == 1
    assert anomalies[0].anomaly_type == AnomalyType.LATENCY_SPIKE
    assert anomalies[0].severity == 0.98

    query_str = mock_bq.query.call_args[0][0]
    assert "AI.DETECT_ANOMALIES" in query_str
    assert "ML.DETECT_ANOMALIES" not in query_str

  @pytest.mark.asyncio
  async def test_detect_uses_legacy_when_flag_set(self):
    """detect_latency_anomalies uses ML.DETECT_ANOMALIES with flag."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "hour": datetime(2026, 3, 31, 12, tzinfo=timezone.utc),
            "avg_latency": 5000.0,
            "is_anomaly": True,
            "anomaly_probability": 0.97,
            "lower_bound": 1000.0,
            "upper_bound": 3000.0,
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
        use_legacy_anomaly_model=True,
    )
    anomalies = await detector.detect_latency_anomalies(since_hours=24)

    assert len(anomalies) == 1
    query_str = mock_bq.query.call_args[0][0]
    assert "ML.DETECT_ANOMALIES" in query_str

  def test_behavior_anomaly_still_uses_ml(self):
    """Behavioral anomaly detection still uses ML.DETECT_ANOMALIES."""
    assert "ML.DETECT_ANOMALIES" in (
        AnomalyDetector._DETECT_BEHAVIOR_ANOMALIES_QUERY
    )
    assert "AUTOENCODER" in AnomalyDetector._CREATE_BEHAVIOR_MODEL_QUERY


class TestAIForecastMigration:
  """Tests for AI.FORECAST integration."""

  def test_ai_forecast_query_exists(self):
    """AI.FORECAST query template is defined."""
    assert hasattr(AnomalyDetector, "_AI_FORECAST_LATENCY_QUERY")
    assert "AI.FORECAST" in AnomalyDetector._AI_FORECAST_LATENCY_QUERY

  def test_ai_forecast_query_uses_named_params(self):
    """AI.FORECAST template uses named parameter syntax."""
    q = AnomalyDetector._AI_FORECAST_LATENCY_QUERY
    assert "horizon =>" in q
    assert "timestamp_col =>" in q
    assert "data_col =>" in q

  def test_legacy_forecast_query_preserved(self):
    """Legacy ML.FORECAST template is preserved."""
    assert hasattr(AnomalyDetector, "_LEGACY_FORECAST_LATENCY_QUERY")
    q = AnomalyDetector._LEGACY_FORECAST_LATENCY_QUERY
    assert "ML.FORECAST" in q
    assert "MODEL" in q

  @pytest.mark.asyncio
  async def test_default_uses_ai_forecast(self):
    """forecast_latency() uses AI.FORECAST by default."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "forecast_timestamp": datetime(2026, 4, 1, 12, tzinfo=timezone.utc),
            "forecast_value": 250.0,
            "prediction_interval_lower_bound": 200.0,
            "prediction_interval_upper_bound": 300.0,
            "ai_forecast_status": "",
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
    )
    forecasts = await detector.forecast_latency(horizon_hours=24)

    assert len(forecasts) == 1
    query_str = mock_bq.query.call_args[0][0]
    assert "AI.FORECAST" in query_str
    assert "ML.FORECAST" not in query_str
    # AI.FORECAST requires literal values — verify inlined, not parameterised.
    assert "horizon => 24" in query_str
    assert "confidence_level => 0.95" in query_str
    assert "@horizon" not in query_str
    assert "@confidence_level" not in query_str

  @pytest.mark.asyncio
  async def test_legacy_flag_uses_ml_forecast(self):
    """forecast_latency() uses ML.FORECAST with legacy flag."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "forecast_timestamp": datetime(2026, 4, 1, 12, tzinfo=timezone.utc),
            "forecast_value": 250.0,
            "prediction_interval_lower_bound": 200.0,
            "prediction_interval_upper_bound": 300.0,
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
        use_legacy_anomaly_model=True,
    )
    forecasts = await detector.forecast_latency(horizon_hours=24)

    assert len(forecasts) == 1
    query_str = mock_bq.query.call_args[0][0]
    assert "ML.FORECAST" in query_str

  @pytest.mark.asyncio
  async def test_forecast_result_parsing(self):
    """Mock rows are parsed into LatencyForecast dataclasses."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    ts = datetime(2026, 4, 1, 13, tzinfo=timezone.utc)
    mock_job.result.return_value = [
        {
            "forecast_timestamp": ts,
            "forecast_value": 320.5,
            "prediction_interval_lower_bound": 280.0,
            "prediction_interval_upper_bound": 360.0,
            "ai_forecast_status": "",
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
    )
    forecasts = await detector.forecast_latency()

    assert len(forecasts) == 1
    f = forecasts[0]
    assert isinstance(f, LatencyForecast)
    assert f.timestamp == ts
    assert f.forecast_value == 320.5
    assert f.lower_bound == 280.0
    assert f.upper_bound == 360.0
    assert f.status == ""

  @pytest.mark.asyncio
  async def test_forecast_surfaces_failed_status(self):
    """Rows with non-empty ai_forecast_status are included with status."""
    mock_bq = MagicMock()
    mock_job = MagicMock()
    mock_job.result.return_value = [
        {
            "forecast_timestamp": datetime(2026, 4, 1, 12, tzinfo=timezone.utc),
            "forecast_value": 250.0,
            "prediction_interval_lower_bound": 200.0,
            "prediction_interval_upper_bound": 300.0,
            "ai_forecast_status": "",
        },
        {
            "forecast_timestamp": datetime(2026, 4, 1, 13, tzinfo=timezone.utc),
            "forecast_value": 0.0,
            "prediction_interval_lower_bound": 0.0,
            "prediction_interval_upper_bound": 0.0,
            "ai_forecast_status": "Insufficient history for forecasting",
        },
    ]
    mock_bq.query.return_value = mock_job

    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
    )
    forecasts = await detector.forecast_latency()

    assert len(forecasts) == 2
    assert forecasts[0].status == ""
    assert forecasts[0].forecast_value == 250.0
    assert forecasts[1].status == "Insufficient history for forecasting"
    # Callers filter with: [f for f in forecasts if not f.status]
    ok = [f for f in forecasts if not f.status]
    assert len(ok) == 1


class TestAnomalyDetectorFixes:
  """Regression tests for issue #901 AnomalyDetector SQL and parsing fixes."""

  @pytest.mark.asyncio
  async def test_ai_detect_anomalies_disjoint_hour_truncated_windows(self):
    """History and target windows are disjoint on an hour-truncated cutoff."""
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = []
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    await detector.detect_latency_anomalies(since_hours=24, training_days=30)

    sql = mock_bq.query.call_args[0][0]
    cutoff = (
        "TIMESTAMP_TRUNC("
        "TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @hours HOUR), HOUR)"
    )
    assert f"timestamp < {cutoff}" in sql
    assert f"timestamp >= {cutoff}" in sql
    assert "COALESCE(ai_detect_anomalies_status, '') != ''" in sql

  @pytest.mark.asyncio
  async def test_ai_detect_anomalies_rejects_non_disjoint_window(self):
    """training_days * 24 <= since_hours raises ValueError before querying."""
    mock_bq = MagicMock()
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    with pytest.raises(ValueError, match="training_days"):
      await detector.detect_latency_anomalies(since_hours=24, training_days=1)
    mock_bq.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_ai_detect_anomalies_logs_and_skips_status_rows(self, caplog):
    """Non-empty ai_detect_anomalies_status rows are warned and skipped."""
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = [
        {
            "time_series_timestamp": datetime(
                2026, 4, 1, 12, tzinfo=timezone.utc
            ),
            "time_series_data": 5000.0,
            "is_anomaly": True,
            "anomaly_probability": 0.99,
            "ai_detect_anomalies_status": "",
        },
        {
            "time_series_timestamp": datetime(
                2026, 4, 1, 13, tzinfo=timezone.utc
            ),
            "time_series_data": None,
            "is_anomaly": None,
            "anomaly_probability": None,
            "ai_detect_anomalies_status": "The time series data is too short.",
        },
    ]
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    with caplog.at_level("WARNING"):
      anomalies = await detector.detect_latency_anomalies()

    assert len(anomalies) == 1
    assert anomalies[0].severity == 0.99
    assert "The time series data is too short." in caplog.text

  @pytest.mark.asyncio
  async def test_detect_latency_anomalies_handles_null_fields(self):
    """NULL anomaly_probability or time_series_data does not drop the batch."""
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = [
        {
            "time_series_timestamp": datetime(
                2026, 4, 1, 12, tzinfo=timezone.utc
            ),
            "time_series_data": 0.0,
            "is_anomaly": True,
            "anomaly_probability": None,
        },
    ]
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    anomalies = await detector.detect_latency_anomalies()

    assert len(anomalies) == 1
    assert anomalies[0].severity == 0.5
    assert anomalies[0].details["avg_latency_ms"] == 0.0

  @pytest.mark.asyncio
  async def test_legacy_ml_forecast_inlines_literal_struct(self):
    """Legacy ML.FORECAST inlines literal horizon and confidence_level."""
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = []
    detector = AnomalyDetector(
        project_id="p",
        dataset_id="d",
        client=mock_bq,
        use_legacy_anomaly_model=True,
    )

    await detector.forecast_latency(horizon_hours=12, confidence_level=0.9)

    sql = mock_bq.query.call_args[0][0]
    job_config = mock_bq.query.call_args.kwargs["job_config"]
    assert "STRUCT(12 AS horizon, 0.9 AS confidence_level)" in sql
    assert "@horizon" not in sql
    assert "@confidence_level" not in sql
    assert job_config.query_parameters == []

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "kwargs",
      [
          {"horizon_hours": True},
          {"horizon_hours": 0},
          {"confidence_level": float("nan")},
          {"confidence_level": float("inf")},
          {"confidence_level": 1.0},
          {"confidence_level": -0.1},
          {"confidence_level": False},
          {"training_days": 0},
          {"training_days": True},
      ],
  )
  async def test_forecast_latency_validates_numeric_parameters(self, kwargs):
    """Invalid horizon_hours, confidence_level, or training_days raise ValueError."""
    mock_bq = MagicMock()
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    with pytest.raises(ValueError):
      await detector.forecast_latency(**kwargs)
    mock_bq.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_window_parameter_validation_on_sibling_methods(self):
    """train_latency_model, detect_latency_anomalies, detect_behavior_anomalies validate ints."""
    mock_bq = MagicMock()
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    with pytest.raises(ValueError):
      await detector.train_latency_model(training_days=0)
    with pytest.raises(ValueError):
      await detector.train_latency_model(training_days=True)
    with pytest.raises(ValueError):
      await detector.detect_latency_anomalies(since_hours=0)
    with pytest.raises(ValueError):
      await detector.detect_behavior_anomalies(since_hours=False)
    mock_bq.query.assert_not_called()

  @pytest.mark.asyncio
  async def test_detect_behavior_anomalies_sql_and_null_handling(self):
    """Behavior query avoids duplicate session_id, filters NULL, handles NULL counts."""
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = [
        {"session_id": "s1", "tool_errors": 2, "tool_calls": 3},
        {"session_id": None, "tool_errors": None, "tool_calls": None},
    ]
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    anomalies = await detector.detect_behavior_anomalies(since_hours=12)

    sql = mock_bq.query.call_args[0][0]
    assert "SELECT session_id," not in sql
    assert "session_id IS NOT NULL" in sql
    assert len(anomalies) == 2
    assert anomalies[0].anomaly_type == AnomalyType.TOOL_FAILURE_PATTERN
    assert anomalies[1].anomaly_type == AnomalyType.UNUSUAL_BEHAVIOR
    assert anomalies[1].affected_sessions == ["unknown"]

  @pytest.mark.asyncio
  async def test_forecast_latency_fallback_columns_and_preserves_zero(self):
    """forecast_latency preserves 0.0 values and falls back to time_series_* columns."""
    ts_primary = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
    ts_fallback = datetime(2026, 3, 1, 11, 0, tzinfo=timezone.utc)
    mock_bq = MagicMock()
    mock_bq.query.return_value.result.return_value = [
        {
            "forecast_timestamp": ts_primary,
            "forecast_value": 0.0,
            "time_series_data": 999.0,
            "prediction_interval_lower_bound": 0.0,
            "prediction_interval_upper_bound": 0.0,
        },
        {
            "time_series_timestamp": ts_fallback,
            "time_series_data": 42.5,
            "prediction_interval_lower_bound": None,
            "prediction_interval_upper_bound": 50.0,
        },
    ]
    detector = AnomalyDetector(project_id="p", dataset_id="d", client=mock_bq)

    forecasts = await detector.forecast_latency(horizon_hours=2)

    assert len(forecasts) == 2
    assert forecasts[0].timestamp == ts_primary
    assert forecasts[0].forecast_value == 0.0
    assert forecasts[0].lower_bound == 0.0
    assert forecasts[0].upper_bound == 0.0
    assert forecasts[1].timestamp == ts_fallback
    assert forecasts[1].forecast_value == 42.5
    assert forecasts[1].lower_bound == 0.0
    assert forecasts[1].upper_bound == 50.0

  def test_ai_forecast_side_by_side_example_uses_default_columns(self):
    """examples/ai_forecast_side_by_side.sql selects forecast_timestamp/forecast_value."""
    from pathlib import Path

    sql_path = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "ai_forecast_side_by_side.sql"
    )
    sql = sql_path.read_text(encoding="utf-8")
    assert "time_series_timestamp AS ts" not in sql
    assert "time_series_data AS forecast_value" not in sql
    assert "forecast_timestamp AS ts" in sql
    assert "forecast_value," in sql


class TestModuleDocstring:
  """Guard tests for module-level docstring accuracy."""

  def test_docstring_mentions_pre_computed_embeddings(self):
    """ML.DISTANCE rationale should reference pre-computed embeddings."""
    import bigquery_agent_analytics.ai_ml_integration as mod

    assert "pre-computed embeddings" in mod.__doc__

  def test_docstring_mentions_ai_similarity(self):
    """Docstring should acknowledge AI.SIMILARITY existence."""
    import bigquery_agent_analytics.ai_ml_integration as mod

    assert "AI.SIMILARITY" in mod.__doc__

  def test_docstring_mentions_ai_forecast(self):
    """Docstring should mention AI.FORECAST."""
    import bigquery_agent_analytics.ai_ml_integration as mod

    assert "AI.FORECAST" in mod.__doc__
