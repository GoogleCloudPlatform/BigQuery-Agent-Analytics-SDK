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

"""BigQuery AI/ML Integration for Agent Analytics.

This module provides integration with BigQuery's AI Operator and ML
capabilities:

- AI.GENERATE: Text generation with Gemini for trace analysis
- AI.EMBED: Generate embeddings for semantic search (scalar, no model
  creation needed).  Falls back to legacy ``ML.GENERATE_EMBEDDING``
  when the caller supplies a pre-created BQ ML model reference.
- AI.DETECT_ANOMALIES: Time-series anomaly detection using the
  built-in TimesFM model (no model training needed).  Falls back to
  legacy ``ML.DETECT_ANOMALIES`` with ARIMA_PLUS when
  ``use_legacy_anomaly_model`` is True.
- AI.FORECAST: Time-series forecasting using the built-in TimesFM
    model (no model training needed).  Falls back to legacy
    ``ML.FORECAST`` with ARIMA_PLUS when ``use_legacy_anomaly_model``
    is True.
- ML.DETECT_ANOMALIES: Behavioral anomaly detection via AUTOENCODER
  (requires model training — no AI Operator equivalent).
- ML.DISTANCE: Vector distance computation for pre-computed embeddings.
    AI.SIMILARITY exists for text-to-text comparison but re-embeds per call,
    making it O(N×M) in cross joins vs O(N+M) with AI.EMBED + ML.DISTANCE.
- Batch evaluation using BigQuery's high-throughput ML inference

Example usage:
    ai_client = BigQueryAIClient(
        project_id="my-project",
        dataset_id="agent_analytics",
    )

    # Generate embeddings for traces
    embeddings = await ai_client.generate_embeddings(
        texts=["User asked about weather", "Agent provided forecast"],
    )

    # Detect anomalies in latency
    anomalies = await ai_client.detect_latency_anomalies(
        since_hours=24,
    )
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Set
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timezone
from enum import Enum
import json
import logging
import math
import numbers
import re
from typing import Any, Optional

from google.api_core.exceptions import BadRequest
from google.cloud import bigquery
from pydantic import BaseModel
from pydantic import Field

from ._ci_log import escape_log_text
from ._defaults import resolve_ai_generate_endpoint
from ._telemetry import LabeledBigQueryClient
from ._telemetry import make_bq_client
from ._telemetry import with_sdk_labels
from .client import _CheckedProjectAndDataset
from .client import _CheckedTableId
from .evaluators import _escape_sql_quoted
from .evaluators import _finite_float
from .evaluators import _judge_cut_sql
from .evaluators import _JUDGE_EVENT_TEXT_NO_ATTRIBUTES_SQL
from .evaluators import _JUDGE_EVENT_TEXT_SQL
from .evaluators import _JUDGE_MAX_TRACE_CHARS
from .evaluators import _whole_int
from .feedback import _validate_source_table
from .feedback import _validate_table_name

logger = logging.getLogger("bigquery_agent_analytics." + __name__)


async def _resolved_ai_generate_endpoint(
    project: str,
    dataset: str,
    endpoint: str,
    client: bigquery.Client,
    location: Optional[str],
    *,
    dataset_locations: Optional[dict[str, str]] = None,
) -> str:
  """Resolves an endpoint for the location of the client running the job.

  With *dataset_locations*, a client and caller that name no location fall
  back to the dataset location. Successful lookups are kept in that dict.
  """
  for known in (getattr(client, "location", None), location):
    if isinstance(known, str) and known.strip():
      return resolve_ai_generate_endpoint(project, endpoint, known.strip())
  if (
      dataset_locations is None
      or resolve_ai_generate_endpoint(project, endpoint, "asia-south1")
      == endpoint
  ):
    return endpoint
  dataset_path = f"{project}.{dataset}"
  if dataset_path not in dataset_locations:
    loop = asyncio.get_running_loop()
    try:
      dataset_ref = await loop.run_in_executor(
          None, lambda: client.get_dataset(dataset_path)
      )
    except Exception as e:
      logger.warning(
          "Could not read the location of dataset %s, so endpoint %s is used "
          "as given: %s. Grant bigquery.datasets.get or pass location.",
          escape_log_text(dataset_path),
          escape_log_text(endpoint),
          escape_log_text(str(e)),
      )
      return endpoint
    dataset_location = getattr(dataset_ref, "location", None)
    if not isinstance(dataset_location, str) or not dataset_location.strip():
      return endpoint
    dataset_locations[dataset_path] = dataset_location.strip()
  return resolve_ai_generate_endpoint(
      project, endpoint, dataset_locations[dataset_path]
  )


class AnomalyType(Enum):
  """Types of anomalies that can be detected."""

  LATENCY_SPIKE = "latency_spike"
  ERROR_RATE_SPIKE = "error_rate_spike"
  TOOL_FAILURE_PATTERN = "tool_failure_pattern"
  UNUSUAL_BEHAVIOR = "unusual_behavior"


@dataclass
class Anomaly:
  """Represents a detected anomaly in agent behavior."""

  anomaly_type: AnomalyType
  timestamp: datetime
  severity: float  # 0.0 to 1.0
  description: str
  affected_sessions: list[str] = field(default_factory=list)
  details: dict[str, Any] = field(default_factory=dict)


@dataclass
class LatencyForecast:
  """A single forecasted latency data point.

  The ``status`` field carries the per-row ``ai_forecast_status``
  returned by ``AI.FORECAST``.  An empty string means success;
  any other value describes why the forecast failed for that row
  (e.g. insufficient history).  ``ML.FORECAST`` rows always have
  an empty status.

  Callers that only need successful points can filter::

      ok = [f for f in forecasts if not f.status]
  """

  timestamp: datetime
  forecast_value: float
  lower_bound: float
  upper_bound: float
  status: str = ""


@dataclass
class EmbeddingResult:
  """Result of embedding generation."""

  text: str
  embedding: list[float]
  metadata: dict[str, Any] = field(default_factory=dict)


class BatchEvaluationResult(BaseModel):
  """Result of batch evaluation of sessions."""

  session_id: str = Field(description="The evaluated session ID.")
  task_completion: float = Field(description="Task completion score (0-1).")
  efficiency: float = Field(description="Efficiency score (0-1).")
  tool_usage: float = Field(description="Tool usage quality score (0-1).")
  evaluation_text: Optional[str] = Field(
      default=None,
      description="Raw evaluation text from AI.",
  )
  error: Optional[str] = Field(
      default=None,
      description="Error message if evaluation failed.",
  )


class BigQueryAIClient:
  """Client for BigQuery AI functions.

  Provides wrappers around BigQuery's AI.GENERATE, AI.EMBED, and
  ML functions for agent analytics use cases.
  """

  _DEFAULT_ENDPOINT = "gemini-3.8-flash"

  # SQL for AI.GENERATE text analysis
  _AI_GENERATE_QUERY = """
  SELECT
    gen.*
  FROM (
    SELECT
      AI.GENERATE(
        prompt => @prompt,
        endpoint => '{endpoint}'{connection_arg},
        model_params => JSON '{{"generationConfig": {{"temperature": {temperature}, "maxOutputTokens": {max_tokens}}}}}'
      ) AS gen
  )
  """

  # SQL for embedding generation using AI.EMBED (primary, no model needed)
  _AI_EMBED_QUERY = """
  SELECT
    content,
    AI.EMBED(
      content,
      endpoint => '{endpoint}'{connection_arg}
    ).result AS embedding
  FROM UNNEST(@texts) AS content
  """

  # Legacy SQL for embedding generation using ML.GENERATE_EMBEDDING
  # (requires a pre-created BQ ML model)
  _LEGACY_GENERATE_EMBEDDING_QUERY = """
  SELECT
    content,
    ml_generate_embedding_result as embedding,
    ml_generate_embedding_status as status
  FROM ML.GENERATE_EMBEDDING(
    MODEL `{model}`,
    (SELECT content FROM UNNEST(@texts) as content)
  )
  """

  _DEFAULT_EMBEDDING_ENDPOINT = "text-embedding-005"

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      client: Optional[bigquery.Client] = None,
      text_model: Optional[str] = None,
      embedding_model: Optional[str] = None,
      location: str = "US",
      endpoint: Optional[str] = None,
      connection_id: Optional[str] = None,
      embedding_endpoint: Optional[str] = None,
  ) -> None:
    """Initializes BigQueryAIClient.

    Args:
        project_id: Google Cloud project ID.
        dataset_id: BigQuery dataset ID.
        client: Optional BigQuery client.
        text_model: Deprecated alias for *endpoint*. Kept for
            backward compatibility.
        embedding_model: Legacy BQ ML model reference for
            ``ML.GENERATE_EMBEDDING``.  When set to a fully-qualified
            model reference (``project.dataset.model``), the legacy
            path is used.  Otherwise ``AI.EMBED`` with
            *embedding_endpoint* is preferred.
        location: BigQuery location.
        endpoint: AI.GENERATE endpoint (default
            ``gemini-3.8-flash``).
        connection_id: Optional BigQuery connection resource ID used by
            ``AI.GENERATE`` and ``AI.EMBED``.
        embedding_endpoint: Vertex AI endpoint for ``AI.EMBED``
            (default ``text-embedding-005``).
    """
    self.project_id = project_id
    self.dataset_id = dataset_id
    self._client = client
    self._warned_unlabeled_client = False
    self.location = location
    if connection_id is not None and not isinstance(connection_id, str):
      raise ValueError("connection_id must be a string")
    self.connection_id = (connection_id or "").strip() or None

    # Resolve endpoint: explicit > text_model alias > default
    self.endpoint = endpoint or text_model or self._DEFAULT_ENDPOINT
    # Keep text_model for backward compatibility
    self.text_model = text_model or self.endpoint
    self.embedding_endpoint = (
        embedding_endpoint or self._DEFAULT_EMBEDDING_ENDPOINT
    )
    self.embedding_model = embedding_model

  @property
  def client(self) -> bigquery.Client:
    """Lazily initializes and returns the BigQuery client."""
    if self._client is None:
      self._client = make_bq_client(self.project_id, location=self.location)
    elif isinstance(self._client, bigquery.Client) and not isinstance(
        self._client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    return self._client

  async def generate_text(
      self,
      prompt: str,
      temperature: float = 0.3,
      max_tokens: int = 1024,
      endpoint: Optional[str] = None,
      connection_id: Optional[str] = None,
  ) -> str:
    """Generates text using BigQuery AI.GENERATE.

    Args:
        prompt: The prompt for text generation.
        temperature: Sampling temperature.
        max_tokens: Maximum output tokens.
        endpoint: Override the default endpoint for this call.
        connection_id: Override the default BigQuery connection used by
            ``AI.GENERATE`` for this call.

    Returns:
        Generated text.

    Raises:
        ValueError: If *temperature* is not a finite number,
            *max_tokens* is not a whole number, or *connection_id* is
            not a string. Checked before any query.
    """
    # Both are formatted into the model_params JSON literal, so only a
    # plain float and int may reach it: a string or a subclass's
    # format() text could close the literal.
    temperature = _finite_float(temperature, "temperature")
    max_tokens = _whole_int(max_tokens, "max_tokens")
    ep = endpoint or self.endpoint
    if connection_id is not None and not isinstance(connection_id, str):
      raise ValueError("connection_id must be a string")
    # Like *endpoint*, a missing or blank override uses the client's.
    connection = (connection_id or "").strip() or self.connection_id
    connection_arg = ""
    if connection:
      connection_arg = (
          f",\n        connection_id => '{_escape_sql_quoted(connection)}'"
      )
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("prompt", "STRING", prompt),
        ]
    )
    job_config = with_sdk_labels(
        job_config, feature="ai-ml", ai_function="ai-generate"
    )

    loop = asyncio.get_event_loop()
    try:
      client = await loop.run_in_executor(None, lambda: self.client)
      ep = await _resolved_ai_generate_endpoint(
          self.project_id,
          self.dataset_id,
          ep,
          client,
          self.location,
      )
      query = self._AI_GENERATE_QUERY.format(
          endpoint=_escape_sql_quoted(ep),
          connection_arg=connection_arg,
          temperature=temperature,
          max_tokens=max_tokens,
      )
      query_job = await loop.run_in_executor(
          None,
          lambda: client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      if results:
        row = results[0]
        if row.get("status"):
          logger.warning("AI.GENERATE status: %s", row.get("status"))
        return row.get("result") or ""
      return ""

    except Exception as e:
      logger.warning("Text generation failed: %s", e)
      return ""

  async def generate_embeddings(
      self,
      texts: list[str],
  ) -> list[EmbeddingResult]:
    """Generates embeddings for texts.

    Uses ``AI.EMBED`` (scalar, no model creation needed) with the
    client's BigQuery connection by default.
    Falls back to ``ML.GENERATE_EMBEDDING`` when ``embedding_model``
    is set to a pre-created BQ ML model reference (two or more dots).

    Args:
        texts: List of texts to embed.

    Returns:
        List of EmbeddingResult objects. Legacy results carry
        ``metadata["status"]``: an empty string on success, or the
        ``ML.GENERATE_EMBEDDING`` status on failure. ``AI.EMBED`` results
        have empty metadata.
    """
    if not texts:
      return []

    # Route: legacy ML.GENERATE_EMBEDDING when a BQ ML model ref is set
    is_legacy = bool(
        self.embedding_model and self.embedding_model.count(".") >= 2
    )
    if is_legacy:
      query = self._LEGACY_GENERATE_EMBEDDING_QUERY.format(
          model=_escape_sql_quoted(self.embedding_model, quote="`"),
      )
      ai_function = "ml-generate-embedding"
    else:
      connection_arg = ""
      if self.connection_id:
        connection_arg = (
            ",\n      connection_id => "
            f"'{_escape_sql_quoted(self.connection_id)}'"
        )
      query = self._AI_EMBED_QUERY.format(
          endpoint=_escape_sql_quoted(self.embedding_endpoint),
          connection_arg=connection_arg,
      )
      ai_function = "ai-embed"

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("texts", "STRING", texts),
        ]
    )
    job_config = with_sdk_labels(
        job_config, feature="ai-ml", ai_function=ai_function
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      embeddings = []
      failed_count = 0
      first_failed_status = ""
      for row in results:
        embedding_data = row.get("embedding")
        status = (row.get("status") or "").strip() if is_legacy else ""
        if status:
          failed_count += 1
          if not first_failed_status:
            first_failed_status = status
        embedding_values = []
        if embedding_data:
          if isinstance(embedding_data, (list, tuple)):
            embedding_values = list(embedding_data)
          elif hasattr(embedding_data, "values"):
            embedding_values = list(embedding_data.values)

        embeddings.append(
            EmbeddingResult(
                text=row.get("content", ""),
                embedding=embedding_values,
                metadata={"status": status} if is_legacy else {},
            )
        )

      if failed_count:
        logger.warning(
            "ML.GENERATE_EMBEDDING failed for %d of %d row(s); first "
            "status: %s",
            failed_count,
            len(results),
            escape_log_text(first_failed_status),
        )

      return embeddings

    except Exception as e:
      logger.warning("Embedding generation failed: %s", e)
      return []

  async def analyze_trace(
      self,
      trace_text: str,
      analysis_prompt: str,
  ) -> dict[str, Any]:
    """Analyzes a trace using AI.GENERATE.

    Args:
        trace_text: The trace text to analyze.
        analysis_prompt: Specific analysis instructions.

    Returns:
        Analysis results as dict.
    """
    full_prompt = f"""
{analysis_prompt}

Trace:
{trace_text}

Provide your analysis as JSON.
"""

    result = await self.generate_text(full_prompt)

    try:
      if "{" in result:
        start = result.index("{")
        end = result.rindex("}") + 1
        return json.loads(result[start:end])
    except (json.JSONDecodeError, ValueError):
      pass

    return {"raw_analysis": result}


class EmbeddingSearchClient(_CheckedProjectAndDataset):
  """Client for semantic search using BigQuery embeddings.

  Provides vector similarity search over pre-computed embeddings
  stored in BigQuery.
  """

  _VECTOR_SEARCH_QUERY = """
  SELECT
    session_id,
    content,
    timestamp,
    distance
  FROM (
    SELECT
      session_id,
      content,
      timestamp,
      IF(
        (SELECT SUM(x * x) FROM UNNEST(embedding) AS x) > 0,
        ML.DISTANCE(embedding, @query_embedding, 'COSINE'),
        NULL
      ) AS distance
    FROM `{project}.{dataset}.{table}`
    WHERE ARRAY_LENGTH(embedding) > 0
      AND ARRAY_LENGTH(embedding) = ARRAY_LENGTH(@query_embedding)
      {filters}
  )
  WHERE distance IS NOT NULL
    AND NOT IS_NAN(distance)
    AND NOT IS_INF(distance)
  ORDER BY distance ASC
  LIMIT @top_k
  """

  # Primary: AI.EMBED (scalar, no model creation needed)
  _AI_EMBED_INDEX_QUERY = """
  CREATE OR REPLACE TABLE `{project}.{dataset}.{table}`
  PARTITION BY DATE(timestamp)
  CLUSTER BY user_id, event_type
  AS
  SELECT
    e.session_id,
    e.invocation_id,
    e.event_type,
    COALESCE(
      IF(
        TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
        NULL,
        JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
      ),
      JSON_EXTRACT_SCALAR(e.content, '$.response')
    ) as content,
    e.timestamp,
    e.user_id,
    AI.EMBED(
      COALESCE(
        IF(
          TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
          NULL,
          JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
        ),
        JSON_EXTRACT_SCALAR(e.content, '$.response')
      ),
      endpoint => '{endpoint}'{connection_arg}
    ).result as embedding
  FROM `{project}.{dataset}.{source_table}` e
  WHERE e.event_type IN (
    'USER_MESSAGE_RECEIVED', 'LLM_RESPONSE', 'AGENT_COMPLETED'
  )
    AND COALESCE(
      IF(
        TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
        NULL,
        JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
      ),
      JSON_EXTRACT_SCALAR(e.content, '$.response')
    ) IS NOT NULL
    AND TRIM(COALESCE(
      IF(
        TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
        NULL,
        JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
      ),
      JSON_EXTRACT_SCALAR(e.content, '$.response')
    )) != ''
    AND e.timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
  """

  # Legacy: ML.GENERATE_EMBEDDING (requires pre-created BQ ML model)
  _LEGACY_INDEX_EMBEDDINGS_QUERY = """
  CREATE OR REPLACE TEMP TABLE generated_embeddings AS
  SELECT
    session_id,
    invocation_id,
    event_type,
    content,
    timestamp,
    user_id,
    ml_generate_embedding_result as embedding,
    ml_generate_embedding_status as status
  FROM ML.GENERATE_EMBEDDING(
    MODEL `{model}`,
    (
      SELECT
        e.session_id,
        e.invocation_id,
        e.event_type,
        COALESCE(
          IF(
            TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
            NULL,
            JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
          ),
          JSON_EXTRACT_SCALAR(e.content, '$.response')
        ) as content,
        e.timestamp,
        e.user_id
      FROM `{project}.{dataset}.{source_table}` e
      WHERE e.event_type IN (
        'USER_MESSAGE_RECEIVED', 'LLM_RESPONSE', 'AGENT_COMPLETED'
      )
        AND COALESCE(
          IF(
            TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
            NULL,
            JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
          ),
          JSON_EXTRACT_SCALAR(e.content, '$.response')
        ) IS NOT NULL
        AND TRIM(COALESCE(
          IF(
            TRIM(JSON_EXTRACT_SCALAR(e.content, '$.text_summary')) = '',
            NULL,
            JSON_EXTRACT_SCALAR(e.content, '$.text_summary')
          ),
          JSON_EXTRACT_SCALAR(e.content, '$.response')
        )) != ''
        AND e.timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
    )
  )
  ;

  ASSERT (
    SELECT
      COUNT(*) = 0
      OR COUNTIF(COALESCE(TRIM(status), '') = '') > 0
    FROM generated_embeddings
  ) AS 'ML.GENERATE_EMBEDDING failed for all non-empty rows';

  CREATE OR REPLACE TABLE `{project}.{dataset}.{table}`
  PARTITION BY DATE(timestamp)
  CLUSTER BY user_id, event_type
  AS
  SELECT
    session_id,
    invocation_id,
    event_type,
    content,
    timestamp,
    user_id,
    embedding
  FROM generated_embeddings
  WHERE COALESCE(TRIM(status), '') = ''
  ;

  SELECT
    COUNTIF(COALESCE(TRIM(status), '') != '') AS failed_rows,
    COUNT(*) AS total_rows
  FROM generated_embeddings
  """

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      embeddings_table: str = "trace_embeddings",
      source_table: str = "agent_events",
      client: Optional[bigquery.Client] = None,
      embedding_model: Optional[str] = None,
      embedding_endpoint: str = "text-embedding-005",
      connection_id: Optional[str] = None,
  ) -> None:
    """Initializes EmbeddingSearchClient.

    Args:
        project_id: Google Cloud project ID.
        dataset_id: BigQuery dataset ID.
        embeddings_table: Table for embeddings.
        source_table: Source events table.
        client: Optional BigQuery client.
        embedding_model: Legacy BQ ML model reference for
            ``ML.GENERATE_EMBEDDING``.  When set, the legacy path
            is used.  Pass ``None`` (default) to use ``AI.EMBED``.
        embedding_endpoint: Vertex AI endpoint for ``AI.EMBED``
            (default ``text-embedding-005``).
        connection_id: Optional BigQuery connection resource ID used by
            ``AI.EMBED``.

    Raises:
        ValueError: If *project_id* or *dataset_id* fails the project or
            dataset ID check that ``Client`` runs, or *embeddings_table*
            or *source_table* is neither one table name nor one wildcard
            read, or *connection_id* is not a string.
    """
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.embeddings_table = embeddings_table
    self.source_table = source_table
    self._client = client
    self._warned_unlabeled_client = False
    self.embedding_model = embedding_model
    self.embedding_endpoint = embedding_endpoint
    if connection_id is not None and not isinstance(connection_id, str):
      raise ValueError("connection_id must be a string")
    self.connection_id = (connection_id or "").strip() or None

  @property
  def embeddings_table(self) -> str:
    """Table that ``search`` reads.

    Every assignment, the constructor's included, checks that it is one
    table name or one wildcard read, so any other value raises
    ``ValueError`` and the client keeps its current table.
    ``build_embeddings_index`` writes this same table, so it refuses a
    wildcard.
    """
    return self._embeddings_table

  @embeddings_table.setter
  def embeddings_table(self, embeddings_table: str) -> None:
    _validate_source_table(embeddings_table, "embeddings_table")
    self._embeddings_table = embeddings_table

  @property
  def source_table(self) -> str:
    """Events table ``build_embeddings_index`` reads, checked the same way."""
    return self._source_table

  @source_table.setter
  def source_table(self, source_table: str) -> None:
    _validate_source_table(source_table, "source_table")
    self._source_table = source_table

  @property
  def client(self) -> bigquery.Client:
    """Lazily initializes and returns the BigQuery client."""
    if self._client is None:
      self._client = make_bq_client(self.project_id)
    elif isinstance(self._client, bigquery.Client) and not isinstance(
        self._client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    return self._client

  async def search(
      self,
      query_embedding: list[float],
      top_k: int = 10,
      user_id: Optional[str] = None,
      since_days: Optional[int] = None,
  ) -> list[dict[str, Any]]:
    """Searches for similar traces using vector similarity.

    Args:
        query_embedding: The query embedding vector.
        top_k: Number of results to return.
        user_id: Optional filter by user.
        since_days: Optional filter by recency.

    Returns:
        List of matching results with similarity scores.

    Raises:
        ValueError: If ``query_embedding`` is not a non-empty iterable of
            finite numbers, ``top_k`` is not a positive integer, or
            ``since_days`` is neither ``None`` nor a positive integer.
    """
    invalid_types = (str, bytes, bytearray, Mapping, Set)
    if isinstance(query_embedding, invalid_types):
      raise ValueError("query_embedding must be a sequence of numbers")
    try:
      raw_values = list(query_embedding)
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError("query_embedding must be a sequence of numbers") from exc
    if not raw_values:
      raise ValueError("query_embedding must not be empty")
    if not all(
        isinstance(value, numbers.Real) and not isinstance(value, bool)
        for value in raw_values
    ):
      raise ValueError("query_embedding must be a sequence of numbers")
    try:
      values = [float(value) for value in raw_values]
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError("query_embedding must be a sequence of numbers") from exc
    if not all(math.isfinite(value) for value in values):
      raise ValueError("query_embedding must hold finite numbers")
    if math.fsum(value * value for value in values) == 0.0:
      raise ValueError("query_embedding must not be all zeros")
    if (
        not isinstance(top_k, numbers.Integral)
        or isinstance(top_k, bool)
        or top_k <= 0
    ):
      raise ValueError("top_k must be a positive integer")
    if since_days is not None and (
        not isinstance(since_days, numbers.Integral)
        or isinstance(since_days, bool)
        or since_days < 1
    ):
      raise ValueError("since_days must be a positive integer")

    filters = []
    params = [
        bigquery.ArrayQueryParameter(
            "query_embedding",
            "FLOAT64",
            values,
        ),
        bigquery.ScalarQueryParameter("top_k", "INT64", int(top_k)),
    ]

    if user_id:
      filters.append("AND user_id = @user_id")
      params.append(bigquery.ScalarQueryParameter("user_id", "STRING", user_id))

    if since_days is not None:
      filters.append(
          "AND timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), "
          "INTERVAL @since_days DAY)"
      )
      params.append(
          bigquery.ScalarQueryParameter("since_days", "INT64", int(since_days))
      )

    query = self._VECTOR_SEARCH_QUERY.format(
        project=self.project_id,
        dataset=self.dataset_id,
        table=self.embeddings_table,
        filters=" ".join(filters),
    )

    # ML.DISTANCE is pure vector math over pre-computed embeddings, not
    # an LLM/AI invocation, so no sdk_ai_function dimension is set here.
    job_config = with_sdk_labels(
        bigquery.QueryJobConfig(query_parameters=params), feature="ai-ml"
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      matches = []
      for row in results:
        distance = row.get("distance")
        if distance is None or not math.isfinite(distance):
          continue
        matches.append(
            {
                "session_id": row.get("session_id"),
                "content": row.get("content"),
                "timestamp": row.get("timestamp"),
                "similarity": 1.0 - distance,
            }
        )
      return matches

    except Exception as e:
      logger.warning("Vector search failed: %s", e)
      return []

  async def build_embeddings_index(
      self,
      since_days: int = 30,
  ) -> bool:
    """Builds or refreshes the embeddings index.

    Replaces the entire ``embeddings_table`` with rows from the last
    ``since_days`` days. Uses ``AI.EMBED`` by default. Falls back to
    ``ML.GENERATE_EMBEDDING`` when ``embedding_model`` is a legacy
    BQ ML model reference (fully-qualified ``project.dataset.model``). The
    legacy path replaces the index with successfully embedded rows when a
    batch partially succeeds and fails only when every non-empty row fails.

    Args:
        since_days: Positive number of days of data to index.

    Returns:
        True if successful, False otherwise.

    Raises:
        ValueError: If ``since_days`` is not a positive integer, or
            ``embeddings_table`` is a wildcard (the index is written to
            ``embeddings_table``, which must be one table name), equals
            ``source_table``, or matches a trailing-``*`` wildcard
            ``source_table`` (case-insensitive). Checked before any query.
    """
    if (
        not isinstance(since_days, numbers.Integral)
        or isinstance(since_days, bool)
        or since_days < 1
    ):
      raise ValueError("since_days must be a positive integer")

    _validate_table_name(self.embeddings_table, "embeddings_table")
    emb_lower = self.embeddings_table.lower()
    src_lower = self.source_table.lower()
    if emb_lower == src_lower or (
        src_lower.endswith("*") and emb_lower.startswith(src_lower[:-1])
    ):
      raise ValueError(
          "embeddings_table must differ from source_table and must not match"
          " a source_table wildcard, to avoid overwriting a source events"
          " table."
      )
    is_legacy = bool(
        self.embedding_model and self.embedding_model.count(".") >= 2
    )
    if is_legacy:
      query = self._LEGACY_INDEX_EMBEDDINGS_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.embeddings_table,
          source_table=self.source_table,
          model=_escape_sql_quoted(self.embedding_model, quote="`"),
      )
      ai_function = "ml-generate-embedding"
    else:
      connection_arg = ""
      if self.connection_id:
        connection_arg = (
            ",\n      connection_id => "
            f"'{_escape_sql_quoted(self.connection_id)}'"
        )
      query = self._AI_EMBED_INDEX_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.embeddings_table,
          source_table=self.source_table,
          endpoint=_escape_sql_quoted(self.embedding_endpoint),
          connection_arg=connection_arg,
      )
      ai_function = "ai-embed"

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("days", "INT64", int(since_days)),
        ]
    )
    job_config = with_sdk_labels(
        job_config, feature="ai-ml", ai_function=ai_function
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      result = await loop.run_in_executor(None, lambda: query_job.result())
      if is_legacy:
        try:
          rows = await loop.run_in_executor(None, lambda: list(result or ()))
          if rows:
            failed_rows = rows[0].get("failed_rows") or 0
            total_rows = rows[0].get("total_rows") or 0
            if failed_rows:
              logger.warning(
                  "ML.GENERATE_EMBEDDING failed for %d of %d row(s); "
                  "successfully embedded rows were indexed.",
                  failed_rows,
                  total_rows,
              )
        except Exception as e:
          logger.warning(
              "Embeddings index was built, but its failure counts could not "
              "be fetched: %s",
              escape_log_text(str(e)),
          )
      logger.info("Embeddings index built successfully")
      return True

    except Exception as e:
      logger.error("Failed to build embeddings index: %s", e)
      return False


def _hourly_latency_sql(since: str, until: str = "TRUE") -> str:
  """Returns SQL for the average latency of the model calls of each hour.

  A streamed call logs one ``LLM_RESPONSE`` per chunk, all on the call's
  span, each with the latency so far. It counts once, with its highest
  latency, in the hour of its last chunk. Rows without ``total_ms`` are
  skipped.

  *since* filters the rows to read. *until* filters the calls by their last
  chunk, so a call still streaming at that time is not counted half done.
  """
  return f"""
      WITH replies AS (
        SELECT
          session_id,
          timestamp,
          NULLIF(trace_id, '') AS trace_id,
          NULLIF(span_id, '') AS span_id,
          CAST(JSON_EXTRACT_SCALAR(latency_ms, '$.total_ms') AS FLOAT64) AS total_ms
        FROM `{{project}}.{{dataset}}.{{table}}`
        WHERE event_type = 'LLM_RESPONSE'
          AND JSON_EXTRACT_SCALAR(latency_ms, '$.total_ms') IS NOT NULL
          AND {since}
      ), calls AS (
        SELECT MAX(timestamp) AS timestamp, MAX(total_ms) AS total_ms
        FROM replies
        WHERE trace_id IS NOT NULL AND span_id IS NOT NULL
        GROUP BY session_id, trace_id, span_id
        UNION ALL
        -- Without both IDs, even identical rows may be separate calls.
        SELECT timestamp, total_ms
        FROM replies
        WHERE trace_id IS NULL OR span_id IS NULL
      )
      SELECT
        TIMESTAMP_TRUNC(timestamp, HOUR) AS hour,
        AVG(total_ms) AS avg_latency
      FROM calls
      WHERE {until}
      GROUP BY hour
      HAVING avg_latency IS NOT NULL"""


class AnomalyDetector(_CheckedProjectAndDataset, _CheckedTableId):
  """Detects anomalies in agent behavior using BigQuery AI/ML.

  Supports two detection modes:

  - **Time-series latency anomaly detection** — uses
    ``AI.DETECT_ANOMALIES`` (built-in TimesFM, no model training
    needed) by default.  Set ``use_legacy_anomaly_model=True`` to
    use the legacy ``ML.DETECT_ANOMALIES`` path with a pre-trained
    ARIMA_PLUS model.
  - **Behavioral anomaly detection** — uses
    ``ML.DETECT_ANOMALIES`` with a pre-trained AUTOENCODER model
    (no AI Operator equivalent for non-time-series anomaly
    detection).
  """

  # ---- AI.DETECT_ANOMALIES (primary, no model training needed) ---- #

  _AI_DETECT_LATENCY_ANOMALIES_QUERY = (
      """
  SELECT *
  FROM AI.DETECT_ANOMALIES(
    ("""
      + _hourly_latency_sql(
          "timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @training_days DAY)",
          "timestamp < TIMESTAMP_TRUNC(TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @hours HOUR), HOUR)",
      )
      + """
    ),
    ("""
      + _hourly_latency_sql(
          "timestamp >= TIMESTAMP_TRUNC(TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @hours HOUR), HOUR)"
      )
      + """
    ),
    anomaly_prob_threshold => 0.95,
    timestamp_col => 'hour',
    data_col => 'avg_latency'
  )
  WHERE is_anomaly = TRUE OR COALESCE(ai_detect_anomalies_status, '') != ''
  """
  )

  # ---- AI.FORECAST (primary, no model training needed) ---- #

  _AI_FORECAST_LATENCY_QUERY = (
      """
  SELECT *
  FROM AI.FORECAST(
    ("""
      + _hourly_latency_sql(
          "timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @training_days DAY)"
      )
      + """
    ),
    horizon => {horizon},
    confidence_level => {confidence_level},
    timestamp_col => 'hour',
    data_col => 'avg_latency'
  )
  """
  )

  # ---- Legacy ML.DETECT_ANOMALIES (requires model training) ---- #

  _CREATE_LATENCY_MODEL_QUERY = """
  CREATE OR REPLACE MODEL `{project}.{dataset}.latency_anomaly_model`
  OPTIONS(
    model_type = 'ARIMA_PLUS',
    time_series_timestamp_col = 'hour',
    time_series_data_col = 'avg_latency',
    auto_arima = TRUE,
    data_frequency = 'HOURLY'
  ) AS""" + _hourly_latency_sql(
      "timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @training_days DAY)"
  )

  _LEGACY_DETECT_LATENCY_ANOMALIES_QUERY = (
      """
  SELECT *
  FROM ML.DETECT_ANOMALIES(
    MODEL `{project}.{dataset}.latency_anomaly_model`,
    STRUCT(0.95 AS anomaly_prob_threshold),
    ("""
      + _hourly_latency_sql(
          "timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @hours HOUR)"
      )
      + """
    )
  )
  WHERE is_anomaly = TRUE
  """
  )

  # ---- Legacy ML.FORECAST (requires model training) ---- #

  _LEGACY_FORECAST_LATENCY_QUERY = """
  SELECT *
  FROM ML.FORECAST(
    MODEL `{project}.{dataset}.latency_anomaly_model`,
    STRUCT({horizon} AS horizon, {confidence_level} AS confidence_level)
  )
  """

  # ---- Autoencoder for behavioral anomaly detection ---- #
  # No AI Operator equivalent for non-time-series anomaly detection.
  # This path requires model training via ML.DETECT_ANOMALIES.

  _CREATE_BEHAVIOR_MODEL_QUERY = """
  CREATE OR REPLACE MODEL `{project}.{dataset}.behavior_anomaly_model`
  OPTIONS(
    model_type = 'AUTOENCODER',
    activation_fn = 'RELU',
    hidden_units = [16, 8, 16],
    l2_reg = 0.0001,
    learn_rate = 0.001
  ) AS
  SELECT
    total_events,
    tool_calls,
    tool_errors,
    llm_calls,
    avg_latency,
    session_duration
  FROM `{project}.{dataset}.session_features`
  WHERE total_events > 0
  """

  _DETECT_BEHAVIOR_ANOMALIES_QUERY = """
  SELECT *
  FROM ML.DETECT_ANOMALIES(
    MODEL `{project}.{dataset}.behavior_anomaly_model`,
    STRUCT(0.01 AS contamination),
    (
      SELECT
        session_id,
        COUNT(*) AS total_events,
        COUNTIF(event_type = 'TOOL_STARTING') AS tool_calls,
        COUNTIF(event_type = 'TOOL_ERROR') AS tool_errors,
        COUNTIF(event_type = 'LLM_REQUEST') AS llm_calls,
        AVG(CAST(JSON_EXTRACT_SCALAR(latency_ms, '$.total_ms') AS FLOAT64)) AS avg_latency,
        TIMESTAMP_DIFF(MAX(timestamp), MIN(timestamp), SECOND) AS session_duration
      FROM `{project}.{dataset}.{table}`
      WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @hours HOUR)
        AND session_id IS NOT NULL
      GROUP BY session_id
      HAVING total_events > 0
    )
  )
  WHERE is_anomaly = TRUE
  """

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      table_id: str = "agent_events",
      client: Optional[bigquery.Client] = None,
      use_legacy_anomaly_model: bool = False,
  ) -> None:
    """Initializes AnomalyDetector.

    Args:
        project_id: Google Cloud project ID.
        dataset_id: BigQuery dataset ID.
        table_id: BigQuery table ID.
        client: Optional BigQuery client.
        use_legacy_anomaly_model: If True, uses the legacy
            ``ML.DETECT_ANOMALIES`` path with a pre-trained ARIMA_PLUS
            model for latency detection.  Defaults to False (uses
            ``AI.DETECT_ANOMALIES`` with built-in TimesFM).

    Raises:
        ValueError: If *project_id* or *dataset_id* fails the project or
            dataset ID check that ``Client`` runs, or *table_id* is neither
            one table name nor one wildcard read.
    """
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.table_id = table_id
    self._client = client
    self._warned_unlabeled_client = False
    self.use_legacy_anomaly_model = use_legacy_anomaly_model

  @property
  def client(self) -> bigquery.Client:
    """Lazily initializes and returns the BigQuery client."""
    if self._client is None:
      self._client = make_bq_client(self.project_id)
    elif isinstance(self._client, bigquery.Client) and not isinstance(
        self._client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    return self._client

  async def train_latency_model(
      self,
      training_days: int = 30,
  ) -> bool:
    """Trains the ARIMA model for latency anomaly detection.

    Only needed when using the legacy ``ML.DETECT_ANOMALIES`` path
    (``use_legacy_anomaly_model=True``).  The ``AI.DETECT_ANOMALIES``
    primary path uses the built-in TimesFM model and requires no
    training.

    Args:
        training_days: Days of historical data to train on.

    Returns:
        True if training successful or not needed.
    """
    training_days = _whole_int(training_days, "training_days")
    if training_days < 1:
      raise ValueError(f"training_days must be >= 1; got {training_days!r}")

    if not self.use_legacy_anomaly_model:
      logger.info(
          "AI.DETECT_ANOMALIES uses built-in TimesFM — "
          "no model training needed."
      )
      return True

    query = self._CREATE_LATENCY_MODEL_QUERY.format(
        project=self.project_id,
        dataset=self.dataset_id,
        table=self.table_id,
    )

    # CREATE MODEL DDL — no AI function is invoked at query time; the
    # ARIMA_PLUS model is consumed later by ML.DETECT_ANOMALIES.
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter(
                "training_days", "INT64", training_days
            ),
        ]
    )
    job_config = with_sdk_labels(job_config, feature="ai-ml")

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      await loop.run_in_executor(None, lambda: query_job.result())
      logger.info("Latency anomaly model trained successfully")
      return True

    except Exception as e:
      logger.error("Failed to train latency model: %s", e)
      return False

  async def detect_latency_anomalies(
      self,
      since_hours: int = 24,
      training_days: int = 30,
  ) -> list[Anomaly]:
    """Detects latency anomalies in recent data.

    Uses ``AI.DETECT_ANOMALIES`` (built-in TimesFM) by default.
    Falls back to ``ML.DETECT_ANOMALIES`` with pre-trained ARIMA_PLUS
    when ``use_legacy_anomaly_model`` is True.

    Args:
        since_hours: Hours of recent data to evaluate for anomalies.
        training_days: Days of historical data for baseline (used
            by ``AI.DETECT_ANOMALIES`` as the historical window).

    Returns:
        List of detected anomalies.
    """
    since_hours = _whole_int(since_hours, "since_hours")
    if since_hours < 1:
      raise ValueError(f"since_hours must be >= 1; got {since_hours!r}")
    training_days = _whole_int(training_days, "training_days")
    if training_days < 1:
      raise ValueError(f"training_days must be >= 1; got {training_days!r}")
    if not self.use_legacy_anomaly_model and training_days * 24 <= since_hours:
      raise ValueError(
          "training_days * 24 must be greater than since_hours "
          f"(got training_days={training_days}, since_hours={since_hours})"
      )

    if self.use_legacy_anomaly_model:
      query = self._LEGACY_DETECT_LATENCY_ANOMALIES_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.table_id,
      )
      ai_function = "ml-detect-anomalies"
    else:
      query = self._AI_DETECT_LATENCY_ANOMALIES_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.table_id,
      )
      ai_function = "ai-detect-anomalies"

    params = [
        bigquery.ScalarQueryParameter("hours", "INT64", since_hours),
    ]

    if not self.use_legacy_anomaly_model:
      params.append(
          bigquery.ScalarQueryParameter(
              "training_days", "INT64", training_days
          ),
      )

    job_config = with_sdk_labels(
        bigquery.QueryJobConfig(query_parameters=params),
        feature="ai-ml",
        ai_function=ai_function,
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      anomalies = []
      for row in results:
        # AI.DETECT_ANOMALIES returns per-row ai_detect_anomalies_status
        # (empty on success); log and skip failed rows instead of emitting
        # false-positive anomalies.
        status = row.get("ai_detect_anomalies_status") or ""
        if status:
          logger.warning(
              "AI.DETECT_ANOMALIES row error (status: %s)",
              escape_log_text(str(status)),
          )
          continue

        # AI.DETECT_ANOMALIES returns time_series_timestamp/time_series_data;
        # legacy ML.DETECT_ANOMALIES returns hour/avg_latency.
        hour = row.get("time_series_timestamp")
        if hour is None:
          hour = row.get("hour")
        if isinstance(hour, datetime):
          timestamp = hour
        else:
          timestamp = datetime.now(timezone.utc)

        raw_prob = row.get("anomaly_probability")
        anomaly_prob = 0.5 if raw_prob is None else float(raw_prob)
        raw_latency = row.get("time_series_data")
        if raw_latency is None:
          raw_latency = row.get("avg_latency")
        avg_latency = 0.0 if raw_latency is None else float(raw_latency)

        anomalies.append(
            Anomaly(
                anomaly_type=AnomalyType.LATENCY_SPIKE,
                timestamp=timestamp,
                severity=float(anomaly_prob),
                description=(
                    f"Unusual latency detected: {avg_latency:.0f}ms average"
                ),
                details={
                    "avg_latency_ms": avg_latency,
                    "anomaly_probability": anomaly_prob,
                    "lower_bound": row.get("lower_bound"),
                    "upper_bound": row.get("upper_bound"),
                },
            )
        )

      return anomalies

    except Exception as e:
      logger.warning("Latency anomaly detection failed: %s", e)
      return []

  async def forecast_latency(
      self,
      horizon_hours: int = 24,
      training_days: int = 30,
      confidence_level: float = 0.95,
  ) -> list[LatencyForecast]:
    """Forecasts future latency using time-series prediction.

    Uses AI.FORECAST with built-in TimesFM by default.
    Falls back to ML.FORECAST with ARIMA_PLUS when
    ``use_legacy_anomaly_model`` is True (requires prior
    ``train_latency_model()`` call).

    Args:
        horizon_hours: Number of hours to forecast.
        training_days: Historical training window.
        confidence_level: Prediction interval confidence.

    Returns:
        List of LatencyForecast points.
    """
    horizon_hours = _whole_int(horizon_hours, "horizon_hours")
    if horizon_hours < 1:
      raise ValueError(f"horizon_hours must be >= 1; got {horizon_hours!r}")
    confidence_level = _finite_float(confidence_level, "confidence_level")
    if not (0.0 <= confidence_level < 1.0):
      raise ValueError(
          f"confidence_level must be in [0.0, 1.0); got {confidence_level!r}"
      )
    training_days = _whole_int(training_days, "training_days")
    if training_days < 1:
      raise ValueError(f"training_days must be >= 1; got {training_days!r}")

    if self.use_legacy_anomaly_model:
      # ML.FORECAST requires compile-time literal constants inside STRUCT(...).
      query = self._LEGACY_FORECAST_LATENCY_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          horizon=horizon_hours,
          confidence_level=confidence_level,
      )
      params = []
      ai_function = "ml-forecast"
    else:
      # AI.FORECAST requires literal values for named arguments
      # (horizon, confidence_level), so they are inlined via .format().
      # Only training_days stays as a query parameter (inner SELECT).
      query = self._AI_FORECAST_LATENCY_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.table_id,
          horizon=horizon_hours,
          confidence_level=confidence_level,
      )
      params = [
          bigquery.ScalarQueryParameter(
              "training_days", "INT64", training_days
          ),
      ]
      ai_function = "ai-forecast"

    job_config = with_sdk_labels(
        bigquery.QueryJobConfig(query_parameters=params),
        feature="ai-ml",
        ai_function=ai_function,
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      forecasts: list[LatencyForecast] = []
      for row in results:
        # AI.FORECAST returns per-row ai_forecast_status (empty on success).
        status = row.get("ai_forecast_status") or ""
        if status:
          logger.warning(
              "AI.FORECAST row error (status: %s)",
              escape_log_text(str(status)),
          )

        ts = row.get("forecast_timestamp")
        if ts is None:
          ts = row.get("time_series_timestamp")
        if not isinstance(ts, datetime):
          ts = datetime.now(timezone.utc)

        raw_val = row.get("forecast_value")
        if raw_val is None:
          raw_val = row.get("time_series_data")
        val = 0.0 if raw_val is None else float(raw_val)
        raw_lower = row.get("prediction_interval_lower_bound")
        lower = 0.0 if raw_lower is None else float(raw_lower)
        raw_upper = row.get("prediction_interval_upper_bound")
        upper = 0.0 if raw_upper is None else float(raw_upper)

        forecasts.append(
            LatencyForecast(
                timestamp=ts,
                forecast_value=float(val),
                lower_bound=float(lower),
                upper_bound=float(upper),
                status=status,
            )
        )

      return forecasts

    except Exception as e:
      logger.warning("Latency forecasting failed: %s", e)
      return []

  async def train_behavior_model(self) -> bool:
    """Trains the autoencoder model for behavioral anomaly detection.

    Returns:
        True if training successful.
    """
    # First, create the session features table
    features_query = f"""
    CREATE OR REPLACE TABLE `{self.project_id}.{self.dataset_id}.session_features` AS
    SELECT
      session_id,
      COUNT(*) AS total_events,
      COUNTIF(event_type = 'TOOL_STARTING') AS tool_calls,
      COUNTIF(event_type = 'TOOL_ERROR') AS tool_errors,
      COUNTIF(event_type = 'LLM_REQUEST') AS llm_calls,
      AVG(CAST(JSON_EXTRACT_SCALAR(latency_ms, '$.total_ms') AS FLOAT64)) AS avg_latency,
      TIMESTAMP_DIFF(MAX(timestamp), MIN(timestamp), SECOND) AS session_duration
    FROM `{self.project_id}.{self.dataset_id}.{self.table_id}`
    WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
    GROUP BY session_id
    HAVING total_events > 0 AND avg_latency IS NOT NULL
    """

    # Neither the features-table build nor the autoencoder CREATE MODEL
    # invokes an AI function at query time, so only feature="ai-ml" is
    # set — no sdk_ai_function dimension here.
    features_job_config = with_sdk_labels(
        bigquery.QueryJobConfig(), feature="ai-ml"
    )
    model_job_config = with_sdk_labels(
        bigquery.QueryJobConfig(), feature="ai-ml"
    )

    loop = asyncio.get_event_loop()
    try:
      # Create features table
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(
              features_query, job_config=features_job_config
          ),
      )
      await loop.run_in_executor(None, lambda: query_job.result())

      # Train model
      model_query = self._CREATE_BEHAVIOR_MODEL_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
      )

      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(model_query, job_config=model_job_config),
      )
      await loop.run_in_executor(None, lambda: query_job.result())

      logger.info("Behavior anomaly model trained successfully")
      return True

    except Exception as e:
      logger.error("Failed to train behavior model: %s", e)
      return False

  async def detect_behavior_anomalies(
      self,
      since_hours: int = 24,
  ) -> list[Anomaly]:
    """Detects behavioral anomalies in sessions.

    Args:
        since_hours: Hours of data to analyze.

    Returns:
        List of detected anomalies.
    """
    since_hours = _whole_int(since_hours, "since_hours")
    if since_hours < 1:
      raise ValueError(f"since_hours must be >= 1; got {since_hours!r}")

    query = self._DETECT_BEHAVIOR_ANOMALIES_QUERY.format(
        project=self.project_id,
        dataset=self.dataset_id,
        table=self.table_id,
    )

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("hours", "INT64", since_hours),
        ]
    )
    job_config = with_sdk_labels(
        job_config, feature="ai-ml", ai_function="ml-detect-anomalies"
    )

    loop = asyncio.get_event_loop()
    try:
      query_job = await loop.run_in_executor(
          None,
          lambda: self.client.query(query, job_config=job_config),
      )
      results = await loop.run_in_executor(
          None, lambda: list(query_job.result())
      )

      anomalies = []
      for row in results:
        session_id = row.get("session_id") or "unknown"
        raw_tool_errors = row.get("tool_errors")
        tool_errors = 0 if raw_tool_errors is None else raw_tool_errors
        raw_tool_calls = row.get("tool_calls")
        tool_calls = 0 if raw_tool_calls is None else raw_tool_calls

        if tool_errors > 0 and tool_calls > 0:
          anomaly_type = AnomalyType.TOOL_FAILURE_PATTERN
          description = (
              f"Session {session_id}: {tool_errors}/{tool_calls} tool failures"
          )
        else:
          anomaly_type = AnomalyType.UNUSUAL_BEHAVIOR
          description = f"Session {session_id}: Unusual behavioral pattern"

        anomalies.append(
            Anomaly(
                anomaly_type=anomaly_type,
                timestamp=datetime.now(timezone.utc),
                severity=0.7,  # Default severity for behavioral anomalies
                description=description,
                affected_sessions=[session_id],
                details={
                    "total_events": row.get("total_events"),
                    "tool_calls": tool_calls,
                    "tool_errors": tool_errors,
                    "llm_calls": row.get("llm_calls"),
                    "avg_latency_ms": row.get("avg_latency"),
                    "session_duration_seconds": row.get("session_duration"),
                },
            )
        )

      return anomalies

    except Exception as e:
      logger.warning("Behavior anomaly detection failed: %s", e)
      return []


class BatchEvaluator(_CheckedProjectAndDataset, _CheckedTableId):
  """Batch evaluation of sessions using BigQuery AI.GENERATE.

  Leverages BigQuery's high-throughput AI.GENERATE for
  evaluating large numbers of sessions efficiently. Uses
  ``output_schema`` for typed structured results.
  """

  _DEFAULT_ENDPOINT = "gemini-3.8-flash"

  # The transcript follows the same rule as the ``LLMAsJudge`` queries, so the
  # scores for tool usage and task completion can rest on what the tools were
  # given and returned and on the agent's replies.
  _BATCH_EVALUATION_QUERY = (
      """
  WITH full_traces AS (
    SELECT
      session_id,
      STRING_AGG(
        CONCAT(event_type, ': ',
          """
      + _JUDGE_EVENT_TEXT_SQL
      + """
        ),
        '\\n' ORDER BY timestamp
      ) AS trace_text
    FROM `{project}.{dataset}.{table}`
    WHERE timestamp > TIMESTAMP_SUB(
      CURRENT_TIMESTAMP(), INTERVAL @days DAY
    )
      AND session_id IS NOT NULL
      AND event_type IN (
        'USER_MESSAGE_RECEIVED',
        'LLM_RESPONSE',
        'TOOL_STARTING',
        'TOOL_COMPLETED',
        'TOOL_ERROR',
        'A2A_INTERACTION',
        'AGENT_RESPONSE',
        'AGENT_COMPLETED'
      )
    GROUP BY session_id
    HAVING LENGTH(trace_text) > 10
    ORDER BY MAX(timestamp) DESC, session_id
    LIMIT @limit
  ),
  session_traces AS (
    SELECT
      session_id,
      """
      + _judge_cut_sql("trace_text", _JUDGE_MAX_TRACE_CHARS)
      + """ AS trace_text
    FROM full_traces
  )
  SELECT
    session_id,
    trace_text,
    gen.*
  FROM (
    SELECT
      session_id,
      trace_text,
      AI.GENERATE(
        prompt => CONCAT(
          'Evaluate this agent trace on a scale of 1-10 for:\\n',
          '1. Task completion\\n',
          '2. Efficiency\\n',
          '3. Tool usage\\n',
          'Trace:\\n', trace_text
        ),
        endpoint => '{endpoint}',
        model_params => JSON '{{"generationConfig": {{"temperature": 0.1, "maxOutputTokens": 2048}}}}',
        output_schema => 'task_completion INT64, efficiency INT64, tool_usage INT64'
      ) AS gen
    FROM session_traces
  )
  """
  )

  def __init__(
      self,
      project_id: str,
      dataset_id: str,
      table_id: str = "agent_events",
      client: Optional[bigquery.Client] = None,
      eval_model: Optional[str] = None,
      endpoint: Optional[str] = None,
      location: Optional[str] = None,
  ) -> None:
    """Initializes BatchEvaluator.

    Args:
        project_id: Google Cloud project ID.
        dataset_id: BigQuery dataset ID.
        table_id: BigQuery table ID.
        client: Optional BigQuery client.
        eval_model: Deprecated alias for *endpoint*. Kept for
            backward compatibility.
        endpoint: AI.GENERATE endpoint (default
            ``gemini-3.8-flash``).
        location: BigQuery location for a lazily created client.

    Raises:
        ValueError: If *project_id* or *dataset_id* fails the project or
            dataset ID check that ``Client`` runs, or *table_id* is neither
            one table name nor one wildcard read.
    """
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.table_id = table_id
    self._client = client
    self._warned_unlabeled_client = False
    self.location = location
    self._dataset_locations: dict[str, str] = {}
    self.endpoint = endpoint or eval_model or self._DEFAULT_ENDPOINT
    # Keep eval_model for backward compatibility
    self.eval_model = eval_model or self.endpoint

  @property
  def client(self) -> bigquery.Client:
    """Lazily initializes and returns the BigQuery client."""
    if self._client is None:
      self._client = make_bq_client(self.project_id, location=self.location)
    elif isinstance(self._client, bigquery.Client) and not isinstance(
        self._client, LabeledBigQueryClient
    ):
      if not self._warned_unlabeled_client:
        logger.warning(
            "User-provided bigquery.Client is not a "
            "LabeledBigQueryClient; SDK telemetry labels will not be "
            "applied to jobs from this client. To opt in, construct "
            "the client via bigquery_agent_analytics.make_bq_client() "
            "or pass a LabeledBigQueryClient directly."
        )
        self._warned_unlabeled_client = True
    return self._client

  def _has_attributes(
      self, client: bigquery.Client, job_config: bigquery.QueryJobConfig
  ) -> bool:
    """Whether the events table has the ``attributes`` column.

    The ADK plugin leaves it out of a table that it creates with
    ``payload_column_denylist=["attributes"]``. A dry run checks that without
    reading data, also for a wildcard ``table_id``. It selects no other column,
    because the caller may not be allowed to read all of them. The filter is
    for tables that only accept queries with one on the partition column.

    If the dry run fails for another reason, the column counts as present, so
    that the caller reports the error it already has.

    Args:
        client: BigQuery client to run the query with.
        job_config: Labeled dry-run config, built in the caller's thread.
    """
    try:
      client.query(
          "SELECT attributes FROM"
          f" `{self.project_id}.{self.dataset_id}.{self.table_id}`"
          " WHERE timestamp > CURRENT_TIMESTAMP()",
          job_config=job_config,
      )
    except BadRequest as e:
      return not re.search(
          r"Unrecognized name:\s*(?:`attributes`|attributes\b)",
          str(e),
          re.IGNORECASE,
      )
    except Exception:
      return True
    return True

  async def evaluate_recent_sessions(
      self,
      days: int = 1,
      limit: int = 100,
  ) -> list[BatchEvaluationResult]:
    """Evaluates recent sessions in batch.

    Args:
        days: Days of sessions to evaluate.
        limit: Maximum sessions to evaluate.

    Returns:
        List of BatchEvaluationResult objects.
    """

    def make_job_config() -> bigquery.QueryJobConfig:
      # LabeledBigQueryClient writes its labels to the config it is given and
      # warns if they are already there, so each query needs its own.
      return with_sdk_labels(
          bigquery.QueryJobConfig(
              query_parameters=[
                  bigquery.ScalarQueryParameter("days", "INT64", days),
                  bigquery.ScalarQueryParameter("limit", "INT64", limit),
              ]
          ),
          feature="ai-ml",
          ai_function="ai-generate",
      )

    loop = asyncio.get_event_loop()
    try:
      client = await loop.run_in_executor(None, lambda: self.client)
      endpoint = await _resolved_ai_generate_endpoint(
          self.project_id,
          self.dataset_id,
          self.endpoint,
          client,
          self.location,
          dataset_locations=self._dataset_locations,
      )
      query = self._BATCH_EVALUATION_QUERY.format(
          project=self.project_id,
          dataset=self.dataset_id,
          table=self.table_id,
          endpoint=_escape_sql_quoted(endpoint),
      )

      def run(sql: str, job_config: bigquery.QueryJobConfig) -> list[Any]:
        return list(client.query(sql, job_config=job_config).result())

      try:
        results = await loop.run_in_executor(
            None, run, query, make_job_config()
        )
      except BadRequest:
        dry_run_config = with_sdk_labels(
            bigquery.QueryJobConfig(dry_run=True), feature="ai-ml"
        )
        if await loop.run_in_executor(
            None, self._has_attributes, client, dry_run_config
        ):
          raise
        query = query.replace(
            _JUDGE_EVENT_TEXT_SQL, _JUDGE_EVENT_TEXT_NO_ATTRIBUTES_SQL
        )
        results = await loop.run_in_executor(
            None, run, query, make_job_config()
        )

      evaluations = []
      for row in results:
        session_id = row.get("session_id", "unknown")
        # A whitespace-only status carries no error message: treat it as
        # success.
        status = (row.get("status") or "").strip()
        if status:
          logger.warning(
              "AI.GENERATE evaluation failed for session %s: %s",
              escape_log_text(str(session_id)),
              escape_log_text(status),
          )
          evaluations.append(
              BatchEvaluationResult(
                  session_id=session_id,
                  task_completion=0.0,
                  efficiency=0.0,
                  tool_usage=0.0,
                  evaluation_text=None,
                  error=f"AI.GENERATE error: {status}",
              )
          )
          continue

        error = None

        # Read typed columns from AI.GENERATE output_schema
        try:
          tc = float(row.get("task_completion", 0))
          eff = float(row.get("efficiency", 0))
          tu = float(row.get("tool_usage", 0))
          task_completion = tc / 10.0
          efficiency = eff / 10.0
          tool_usage = tu / 10.0
        except (TypeError, ValueError) as e:
          task_completion = 0.0
          efficiency = 0.0
          tool_usage = 0.0
          error = f"Failed to parse evaluation: {e}"

        evaluations.append(
            BatchEvaluationResult(
                session_id=session_id,
                task_completion=task_completion,
                efficiency=efficiency,
                tool_usage=tool_usage,
                evaluation_text=None,
                error=error,
            )
        )

      return evaluations

    except Exception as e:
      logger.error("Batch evaluation failed: %s", e)
      return []

  async def store_evaluation_results(
      self,
      results: list[BatchEvaluationResult],
      table_name: str = "session_evaluations",
  ) -> bool:
    """Stores evaluation results to BigQuery.

    Args:
        results: List of evaluation results.
        table_name: Target table name.

    Returns:
        True if successful.
    """
    if not results:
      return True

    table_id = f"{self.project_id}.{self.dataset_id}.{table_name}"

    rows = [
        {
            "session_id": r.session_id,
            "task_completion": r.task_completion,
            "efficiency": r.efficiency,
            "tool_usage": r.tool_usage,
            "evaluation_text": r.evaluation_text,
            "error": r.error,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }
        for r in results
    ]

    loop = asyncio.get_event_loop()
    try:
      errors = await loop.run_in_executor(
          None,
          lambda: self.client.insert_rows_json(table_id, rows),
      )

      if errors:
        logger.error("Failed to insert evaluation results: %s", errors)
        return False

      logger.info("Stored %d evaluation results", len(results))
      return True

    except Exception as e:
      logger.error("Failed to store evaluation results: %s", e)
      return False
