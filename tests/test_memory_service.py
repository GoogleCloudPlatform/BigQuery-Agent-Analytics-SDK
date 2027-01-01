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

"""Tests for BigQuery memory service."""

import copy
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import logging
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from google.genai import types
import pytest

from bigquery_agent_analytics import memory_service
from bigquery_agent_analytics.memory_service import BigQueryEpisodicMemory
from bigquery_agent_analytics.memory_service import BigQueryMemoryService
from bigquery_agent_analytics.memory_service import BigQuerySessionMemory
from bigquery_agent_analytics.memory_service import ContextManager
from bigquery_agent_analytics.memory_service import Episode
from bigquery_agent_analytics.memory_service import UserProfile
from bigquery_agent_analytics.memory_service import UserProfileBuilder


class TestEpisode:
  """Tests for Episode class."""

  def test_to_memory_entry(self):
    """Test converting Episode to MemoryEntry."""
    episode = Episode(
        session_id="sess-123",
        timestamp=datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        user_message="What is the weather?",
        agent_response="It is sunny today.",
        tool_calls=["search", "format"],
        similarity_score=0.85,
        metadata={"source": "test"},
    )

    memory_entry = episode.to_memory_entry()

    assert memory_entry.content is not None
    assert len(memory_entry.content.parts) == 2
    assert "User: What is the weather?" in memory_entry.content.parts[0].text
    assert "Agent: It is sunny today." in memory_entry.content.parts[1].text
    assert memory_entry.custom_metadata["session_id"] == "sess-123"
    assert memory_entry.custom_metadata["similarity_score"] == 0.85

  def test_to_memory_entry_no_response(self):
    """Test converting Episode without agent response."""
    episode = Episode(
        session_id="sess-123",
        timestamp=datetime.now(timezone.utc),
        user_message="Hello",
        agent_response=None,
    )

    memory_entry = episode.to_memory_entry()

    assert len(memory_entry.content.parts) == 1
    assert "User: Hello" in memory_entry.content.parts[0].text


class TestUserProfile:
  """Tests for UserProfile class."""

  def test_user_profile_defaults(self):
    """Test UserProfile default values."""
    profile = UserProfile(user_id="user-123")

    assert profile.user_id == "user-123"
    assert profile.topics_of_interest == []
    assert profile.communication_style is None
    assert profile.common_requests == []
    assert profile.preferred_tools == []
    assert profile.session_count == 0
    assert profile.last_interaction is None

  def test_user_profile_full(self):
    """Test UserProfile with all fields."""
    now = datetime.now(timezone.utc)
    profile = UserProfile(
        user_id="user-123",
        topics_of_interest=["weather", "news"],
        communication_style="casual",
        common_requests=["forecasts", "summaries"],
        preferred_tools=["search", "summarize"],
        session_count=50,
        last_interaction=now,
        custom_metadata={"vip": True},
    )

    assert profile.topics_of_interest == ["weather", "news"]
    assert profile.communication_style == "casual"
    assert profile.session_count == 50
    assert profile.custom_metadata == {"vip": True}


class TestBigQuerySessionMemory:
  """Tests for BigQuerySessionMemory class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def session_memory(self, mock_client):
    """Create session memory with mock client."""
    return BigQuerySessionMemory(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_get_recent_context(self, session_memory, mock_client):
    """Test getting recent context from past sessions."""
    mock_results = [
        {
            "session_id": "sess-old-1",
            "event_type": "USER_MESSAGE_RECEIVED",
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=2),
            "content_summary": "Previous question",
            "response": None,
            "agent": "agent",
        },
        {
            "session_id": "sess-old-1",
            "event_type": "AGENT_COMPLETED",
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=2),
            "content_summary": None,
            "response": "Previous answer",
            "agent": "agent",
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    episodes = await session_memory.get_recent_context(
        user_id="user-123",
        current_session_id="sess-current",
        lookback_sessions=5,
        max_events=50,
    )

    assert len(episodes) == 1
    assert episodes[0].session_id == "sess-old-1"
    assert episodes[0].user_message == "Previous question"
    assert episodes[0].agent_response == "Previous answer"

  @staticmethod
  async def _episodes(session_memory, mock_client, turns):
    """Runs get_recent_context over (session, event, text, minute) rows."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        {
            "session_id": session_id,
            "event_type": event_type,
            "timestamp": start + timedelta(minutes=minute),
            "content_summary": (
                text if event_type == "USER_MESSAGE_RECEIVED" else None
            ),
            "response": (
                None if event_type == "USER_MESSAGE_RECEIVED" else text
            ),
            "agent": "agent",
        }
        for session_id, event_type, text, minute in turns
    ]
    # The query returns the newest rows first.
    rows.sort(key=lambda row: row["timestamp"], reverse=True)
    return await TestBigQuerySessionMemory._read(
        session_memory, mock_client, rows
    )

  @staticmethod
  async def _read(session_memory, mock_client, rows):
    """Runs get_recent_context over rows in the given order."""
    mock_client.query.return_value.result.return_value = rows
    episodes = await session_memory.get_recent_context(
        user_id="user-123", current_session_id="sess-current"
    )
    return {
        episode.session_id: (episode.user_message, episode.agent_response)
        for episode in episodes
    }

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "response_event", ["LLM_RESPONSE", "AGENT_COMPLETED"]
  )
  async def test_unanswered_message_does_not_take_an_earlier_response(
      self, session_memory, mock_client, response_event
  ):
    """An unanswered last message has no response, per session."""
    episodes = await self._episodes(
        session_memory,
        mock_client,
        [
            # Read after the skipped response, and older than its message.
            ("older", "USER_MESSAGE_RECEIVED", "Price of 3000?", 0),
            ("older", response_event, "45 USD", 1),
            ("unanswered", "USER_MESSAGE_RECEIVED", "Price of 1042?", 2),
            ("unanswered", response_event, "78 USD", 3),
            ("answered", "USER_MESSAGE_RECEIVED", "Price of 2000?", 4),
            ("answered", response_event, "12 USD", 5),
            ("unanswered", "USER_MESSAGE_RECEIVED", "Cancel order 1042", 6),
            ("answered", "USER_MESSAGE_RECEIVED", "Cancel order 2000", 7),
            ("answered", response_event, "Order 2000 cancelled", 8),
        ],
    )

    assert episodes == {
        "older": ("Price of 3000?", "45 USD"),
        "unanswered": ("Cancel order 1042", None),
        "answered": ("Cancel order 2000", "Order 2000 cancelled"),
    }

  @pytest.mark.asyncio
  async def test_response_after_a_message_without_text_is_kept(
      self, session_memory, mock_client
  ):
    """ADK 1.x logs a resumed run as a message without text."""
    episodes = await self._episodes(
        session_memory,
        mock_client,
        [
            ("resumed", "USER_MESSAGE_RECEIVED", "Refund order 1042", 0),
            ("resumed", "LLM_RESPONSE", "call: request_confirmation", 1),
            ("resumed", "USER_MESSAGE_RECEIVED", "", 2),
            ("resumed", "LLM_RESPONSE", "Refund issued", 3),
            # Nothing after the message without text.
            ("trailing", "USER_MESSAGE_RECEIVED", "Price of 1042?", 4),
            ("trailing", "LLM_RESPONSE", "78 USD", 5),
            ("trailing", "USER_MESSAGE_RECEIVED", "", 6),
        ],
    )

    assert episodes == {
        "resumed": ("Refund order 1042", "Refund issued"),
        "trailing": ("Price of 1042?", "78 USD"),
    }

  @pytest.mark.asyncio
  async def test_response_with_the_same_timestamp_is_kept(
      self, session_memory, mock_client
  ):
    """Rows with equal timestamps come in any order."""
    episodes = await self._episodes(
        session_memory,
        mock_client,
        [
            ("tied", "USER_MESSAGE_RECEIVED", "Price of 1042?", 0),
            ("tied", "AGENT_COMPLETED", "78 USD", 0),
        ],
    )

    assert episodes == {"tied": ("Price of 1042?", "78 USD")}

  @pytest.mark.asyncio
  async def test_earlier_message_does_not_replace_the_message_time(
      self, session_memory, mock_client
  ):
    """Responses are compared with the chosen message, not an earlier one."""
    episodes = await self._episodes(
        session_memory,
        mock_client,
        [
            # Equal timestamps, so the message is read before its response.
            ("s", "USER_MESSAGE_RECEIVED", "Price of 1042?", 0),
            ("s", "AGENT_COMPLETED", "78 USD", 0),
            ("s", "USER_MESSAGE_RECEIVED", "Cancel order 1042", 4),
        ],
    )

    assert episodes == {"s": ("Cancel order 1042", None)}

  @staticmethod
  def _row(session_id, event_type, text, **timestamp):
    """A row with the text in content_summary, and no timestamp by default."""
    return {
        "session_id": session_id,
        "event_type": event_type,
        "content_summary": text,
        **timestamp,
    }

  @staticmethod
  def _undated(missing):
    """The timestamp column of a row without a usable timestamp."""
    if missing == "omitted":
      return {}
    if missing == "NaT":
      return {"timestamp": pytest.importorskip("pandas").NaT}
    return {"timestamp": {"None": None, "NaN": float("nan")}[missing]}

  @pytest.mark.asyncio
  @pytest.mark.parametrize("missing", ["None", "omitted", "NaN", "NaT"])
  async def test_response_without_a_timestamp_is_skipped(
      self, session_memory, mock_client, missing
  ):
    """It cannot be placed after the message, and other sessions are kept."""
    undated = self._undated(missing)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later = start + timedelta(minutes=1)
    user, agent = "USER_MESSAGE_RECEIVED", "LLM_RESPONSE"

    episodes = await self._read(
        session_memory,
        mock_client,
        [
            self._row("dated", agent, "12 USD", timestamp=later),
            self._row("dated", user, "Price of 2000?", timestamp=start),
            self._row("undated", user, "Cancel order 1042", timestamp=start),
            # ORDER BY timestamp DESC puts NULL last.
            self._row("undated", agent, "78 USD", **undated),
        ],
    )

    assert episodes == {
        "dated": ("Price of 2000?", "12 USD"),
        "undated": ("Cancel order 1042", None),
    }

  @pytest.mark.asyncio
  @pytest.mark.parametrize("missing", ["None", "omitted", "NaN", "NaT"])
  async def test_message_without_a_timestamp_keeps_the_response(
      self, session_memory, mock_client, missing
  ):
    """Without the time of the message, no response is known to be older."""
    undated = self._undated(missing)

    episodes = await self._read(
        session_memory,
        mock_client,
        [
            self._row("s", "USER_MESSAGE_RECEIVED", "Price?", **undated),
            self._row("s", "LLM_RESPONSE", "78 USD", **undated),
        ],
    )

    assert episodes == {"s": ("Price?", "78 USD")}

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "message_tz, response_tz", [(timezone.utc, None), (None, timezone.utc)]
  )
  async def test_naive_and_aware_timestamps_are_compared_as_utc(
      self, session_memory, mock_client, message_tz, response_tz
  ):
    """A naive timestamp is UTC, whichever of the two rows has it."""
    message_time = datetime(2026, 1, 1, 12, 0, tzinfo=message_tz)
    response_time = datetime(2026, 1, 1, 12, 0, tzinfo=response_tz)
    minute = timedelta(minutes=1)
    user, agent = "USER_MESSAGE_RECEIVED", "LLM_RESPONSE"

    episodes = await self._read(
        session_memory,
        mock_client,
        [
            self._row("same", user, "Price of 2000?", timestamp=message_time),
            self._row("same", agent, "12 USD", timestamp=response_time),
            self._row("old", user, "Cancel 1042", timestamp=message_time),
            self._row("old", agent, "78 USD", timestamp=response_time - minute),
        ],
    )

    assert episodes == {
        "same": ("Price of 2000?", "12 USD"),
        "old": ("Cancel 1042", None),
    }


@pytest.mark.parametrize(
    "memory_class",
    [BigQuerySessionMemory, BigQueryEpisodicMemory, UserProfileBuilder],
)
def test_memory_components_reject_invalid_query_identifiers(memory_class):
  """Query identifiers are validated during construction and assignment."""
  with pytest.raises(ValueError, match="project_id"):
    memory_class("project`; SELECT 1; --", "dataset", client=MagicMock())

  memory = memory_class("project", "dataset", client=MagicMock())
  with pytest.raises(ValueError, match="dataset_id"):
    memory.dataset_id = "other.dataset"
  with pytest.raises(ValueError, match="table_id"):
    memory.table_id = "events` WHERE TRUE --"


class TestBigQueryEpisodicMemory:
  """Tests for BigQueryEpisodicMemory class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def episodic_memory(self, mock_client):
    """Create episodic memory with mock client."""
    return BigQueryEpisodicMemory(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_keyword_search(self, episodic_memory, mock_client):
    """Test keyword-based search fallback."""
    mock_results = [
        {
            "session_id": "sess-1",
            "content": '{"text_summary": "weather forecast sunny"}',
            "timestamp": datetime.now(timezone.utc),
            "user_id": "user-123",
            "event_type": "USER_MESSAGE_RECEIVED",
        },
        {
            "session_id": "sess-2",
            "content": '{"text_summary": "news headlines today"}',
            "timestamp": datetime.now(timezone.utc),
            "user_id": "user-123",
            "event_type": "USER_MESSAGE_RECEIVED",
        },
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    episodes = await episodic_memory.retrieve_similar_episodes(
        query="weather forecast",
        user_id="user-123",
        top_k=5,
    )

    # Should find the weather-related episode
    assert len(episodes) >= 1
    weather_episode = next(
        (e for e in episodes if "weather" in e.user_message.lower()), None
    )
    assert weather_episode is not None
    assert weather_episode.similarity_score > 0

  @pytest.mark.asyncio
  async def test_vector_search_filters_time_and_invalid_vectors(
      self, episodic_memory, mock_client
  ):
    """Vector search filters old, empty, and wrong-sized embeddings."""
    since_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {
            "session_id": "sess-1",
            "content": '{"text_summary": "semantic result"}',
            "timestamp": since_timestamp,
            "distance": None,
        }
    ]
    mock_client.query.return_value = mock_query_job

    with patch.object(
        episodic_memory,
        "_generate_embedding",
        new=AsyncMock(return_value=[0.1, 0.2]),
    ):
      episodes = await episodic_memory._vector_similarity_search(
          "query", "user-123", 5, since_timestamp
      )

    sql = mock_client.query.call_args.args[0]
    assert "base.timestamp > @since_timestamp" in sql
    assert "ARRAY_LENGTH(base.embedding) > 0" in sql
    assert (
        "ARRAY_LENGTH(base.embedding) = ARRAY_LENGTH(@query_embedding)" in sql
    )
    assert "ORDER BY distance ASC NULLS LAST" in sql
    parameters = {
        parameter.name: parameter
        for parameter in mock_client.query.call_args.kwargs[
            "job_config"
        ].query_parameters
    }
    assert parameters["since_timestamp"].value == since_timestamp
    assert episodes[0].similarity_score is None

  @pytest.mark.asyncio
  async def test_vector_search_maps_nan_distance_to_no_similarity(
      self, episodic_memory, mock_client
  ):
    """Non-finite BigQuery distances do not become perfect matches."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {
            "session_id": "sess-1",
            "content": '{"text_summary": "semantic result"}',
            "timestamp": datetime.now(timezone.utc),
            "distance": float("nan"),
        }
    ]
    mock_client.query.return_value = mock_query_job

    with patch.object(
        episodic_memory,
        "_generate_embedding",
        new=AsyncMock(return_value=[0.1, 0.2]),
    ):
      episodes = await episodic_memory._vector_similarity_search(
          "query", "user-123", 5, datetime.now(timezone.utc) - timedelta(days=7)
      )

    assert episodes[0].similarity_score is None

  def test_rejects_invalid_embeddings_table_identifier(self, mock_client):
    """The embeddings table cannot escape its quoted SQL path."""
    for invalid_table in ("", "embeddings`; DROP TABLE x; --"):
      with pytest.raises(ValueError, match="embeddings_table_id"):
        BigQueryEpisodicMemory(
            "project",
            "dataset",
            embeddings_table_id=invalid_table,
            client=mock_client,
        )

    memory = BigQueryEpisodicMemory("project", "dataset", client=mock_client)
    with pytest.raises(ValueError, match="embeddings_table_id"):
      memory.embeddings_table_id = "other.dataset.table"

  @pytest.mark.asyncio
  async def test_empty_vector_results_fall_back_to_keyword_search(
      self, episodic_memory
  ):
    """No usable vector hits still allows exact-text retrieval."""
    keyword_episode = Episode(
        session_id="keyword-session",
        timestamp=datetime.now(timezone.utc),
        user_message="exact recent text",
        agent_response=None,
        similarity_score=1.0,
    )

    with (
        patch.object(
            episodic_memory,
            "_vector_similarity_search",
            new=AsyncMock(return_value=[]),
        ) as vector_search,
        patch.object(
            episodic_memory,
            "_keyword_search",
            new=AsyncMock(return_value=[keyword_episode]),
        ) as keyword_search,
    ):
      episodes = await episodic_memory.retrieve_similar_episodes(
          "exact recent text", "user-123", top_k=3, since_days=7
      )

    assert episodes == [keyword_episode]
    vector_args = vector_search.await_args.args
    keyword_args = keyword_search.await_args.args
    assert (
        vector_args[:3]
        == keyword_args[:3]
        == (
            "exact recent text",
            "user-123",
            3,
        )
    )
    assert vector_args[3] == keyword_args[3]

  @pytest.mark.asyncio
  async def test_empty_generated_embedding_falls_back_without_distance_query(
      self, episodic_memory, mock_client
  ):
    """An empty generated embedding skips ML.DISTANCE and uses keywords."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {
            "session_id": "keyword-session",
            "content": '{"text_summary": "exact recent text"}',
            "timestamp": datetime.now(timezone.utc),
        }
    ]
    mock_client.query.return_value = mock_query_job

    with patch.object(
        episodic_memory,
        "_generate_embedding",
        new=AsyncMock(return_value=[]),
    ):
      episodes = await episodic_memory.retrieve_similar_episodes(
          "exact recent text", "user-123"
      )

    assert [episode.session_id for episode in episodes] == ["keyword-session"]
    queries = [call.args[0] for call in mock_client.query.call_args_list]
    assert len(queries) == 1
    assert all("ML.DISTANCE" not in query for query in queries)

  @pytest.mark.asyncio
  async def test_wildcard_source_skips_vector_search_without_explicit_table(
      self, mock_client
  ):
    """Sharded event reads use keyword search unless an index is named."""
    memory = BigQueryEpisodicMemory(
        "project", "dataset", "agent_events_*", client=mock_client
    )
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {
            "session_id": "sharded-session",
            "content": '{"text_summary": "sharded result"}',
            "timestamp": datetime.now(timezone.utc),
        }
    ]
    mock_client.query.return_value = mock_query_job

    with patch.object(
        memory, "_vector_similarity_search", new=AsyncMock()
    ) as vector_search:
      episodes = await memory.retrieve_similar_episodes(
          "sharded result", "user-123"
      )

    assert memory.embeddings_table_id is None
    assert [episode.session_id for episode in episodes] == ["sharded-session"]
    vector_search.assert_not_awaited()
    assert (
        "FROM `project.dataset.agent_events_*`"
        in mock_client.query.call_args.args[0]
    )


class TestContextManager:
  """Tests for ContextManager class."""

  @pytest.fixture
  def context_manager(self):
    """Create context manager."""
    return ContextManager(
        max_context_tokens=1000,
        relevance_weight=0.7,
        recency_weight=0.3,
    )

  def test_select_relevant_context_empty(self, context_manager):
    """Test selecting context with empty memories."""
    result = context_manager.select_relevant_context(
        current_task="test task",
        available_memories=[],
    )
    assert result == []

  def test_select_relevant_context_by_relevance(self, context_manager):
    """Test selecting context based on relevance."""
    now = datetime.now(timezone.utc)
    memories = [
        Episode(
            session_id="1",
            timestamp=now - timedelta(hours=1),
            user_message="weather forecast tomorrow",
            agent_response="It will be sunny",
        ),
        Episode(
            session_id="2",
            timestamp=now - timedelta(hours=2),
            user_message="stock market news",
            agent_response="Markets are up",
        ),
        Episode(
            session_id="3",
            timestamp=now - timedelta(hours=3),
            user_message="weather today sunny",
            agent_response="Yes it is sunny",
        ),
    ]

    result = context_manager.select_relevant_context(
        current_task="weather forecast",
        available_memories=memories,
    )

    # Weather-related memories should be prioritized
    assert len(result) > 0
    # First result should be weather-related
    assert "weather" in result[0].user_message.lower()

  def test_compute_relevance(self, context_manager):
    """Test relevance computation."""
    memory = Episode(
        session_id="1",
        timestamp=datetime.now(timezone.utc),
        user_message="weather forecast sunny day",
        agent_response=None,
    )

    score = context_manager._compute_relevance(memory, "weather forecast")

    # "weather" and "forecast" are in memory, so score should be 1.0
    assert score == 1.0

  @pytest.mark.parametrize(
      ("similarity_score", "expected"),
      [(-0.5, 0.0), (0.85, 0.85), (1.5, 1.0), (float("nan"), 0.0)],
  )
  def test_compute_relevance_uses_clamped_similarity_score(
      self, context_manager, similarity_score, expected
  ):
    """Semantic scores take precedence over lexical overlap."""
    memory = Episode(
        session_id="semantic",
        timestamp=datetime.now(timezone.utc),
        user_message="billing error",
        agent_response=None,
        similarity_score=similarity_score,
    )

    assert (
        context_manager._compute_relevance(memory, "billing error") == expected
    )

  def test_select_relevant_context_preserves_semantic_ranking(
      self, context_manager
  ):
    """A strong semantic match outranks a weak, newer vector result."""
    now = datetime.now(timezone.utc)
    semantic_hit = Episode(
        session_id="semantic",
        timestamp=now - timedelta(hours=12),
        user_message="invoice charge failed",
        agent_response=None,
        similarity_score=0.95,
    )
    recent_miss = Episode(
        session_id="recent",
        timestamp=now - timedelta(minutes=5),
        user_message="hello there",
        agent_response=None,
        similarity_score=0.05,
    )

    ranked = context_manager.select_relevant_context(
        "billing error", [semantic_hit, recent_miss]
    )

    assert [episode.session_id for episode in ranked] == ["semantic", "recent"]

  def test_compute_recency_weight(self, context_manager):
    """Test recency weight computation."""
    now = datetime.now(timezone.utc)

    # Recent timestamp should have high weight
    recent = now - timedelta(hours=1)
    recent_weight = context_manager._compute_recency_weight(recent, now)
    assert recent_weight > 0.9

    # Old timestamp should have low weight
    old = now - timedelta(days=7)
    old_weight = context_manager._compute_recency_weight(old, now)
    assert old_weight < 0.01

  def test_estimate_tokens(self, context_manager):
    """Test token estimation."""
    short_episode = Episode(
        session_id="1",
        timestamp=datetime.now(timezone.utc),
        user_message="Hi",
        agent_response="Hello",
    )

    long_episode = Episode(
        session_id="2",
        timestamp=datetime.now(timezone.utc),
        user_message="What is the weather forecast for tomorrow?",
        agent_response="Tomorrow will be sunny with a high of 75 degrees.",
    )

    short_tokens = context_manager._estimate_tokens(short_episode)
    long_tokens = context_manager._estimate_tokens(long_episode)

    assert short_tokens < long_tokens


class TestUserProfileBuilder:
  """Tests for UserProfileBuilder class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def profile_builder(self, mock_client):
    """Create profile builder with mock client."""
    return UserProfileBuilder(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_build_profile_basic(self, profile_builder, mock_client):
    """Test building basic user profile."""
    # Mock stats query
    stats_results = [
        {
            "session_count": 25,
            "last_interaction": datetime.now(timezone.utc),
            "tools_used": ["search", "format", "send"],
        }
    ]

    # Mock messages query
    messages_results = [
        {"message": "What is the weather?", "timestamp": datetime.now()},
        {"message": "Show me the news", "timestamp": datetime.now()},
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.side_effect = [stats_results, messages_results]
    mock_client.query.return_value = mock_query_job

    # Patch LLM call for pattern extraction
    with patch.object(
        profile_builder,
        "_extract_patterns_with_llm",
        new_callable=AsyncMock,
    ):
      profile = await profile_builder.build_profile("user-123")

    assert profile.user_id == "user-123"
    assert profile.session_count == 25
    assert profile.preferred_tools == ["search", "format", "send"]

  def test_stats_query_counts_all_sessions_and_ignores_null_tools(self):
    """Profile stats cover all events without aggregating null tools."""
    query = UserProfileBuilder._USER_STATS_QUERY
    normalized_query = " ".join(query.split())
    outer_predicate = normalized_query.rsplit(" WHERE ", maxsplit=1)[1]

    assert "IGNORE NULLS" in query
    assert "event_type = 'TOOL_COMPLETED'" in query
    assert outer_predicate == "user_id = @user_id"

  @pytest.mark.asyncio
  async def test_build_profile_handles_null_aggregate_values(
      self, profile_builder, mock_client, caplog
  ):
    """Null BigQuery aggregate values retain the profile defaults."""
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [
        {
            "session_count": None,
            "last_interaction": None,
            "tools_used": None,
        }
    ]
    mock_client.query.return_value = mock_query_job

    with patch.object(
        profile_builder, "_analyze_user_messages", new=AsyncMock()
    ):
      profile = await profile_builder.build_profile("user-123")

    assert profile.session_count == 0
    assert profile.last_interaction is None
    assert profile.preferred_tools == []
    assert "Failed to get user stats" not in caplog.text


class TestBigQueryMemoryService:
  """Tests for BigQueryMemoryService class."""

  @pytest.fixture
  def mock_client(self):
    """Create mock BigQuery client."""
    return MagicMock()

  @pytest.fixture
  def memory_service(self, mock_client):
    """Create memory service with mock client."""
    return BigQueryMemoryService(
        project_id="test-project",
        dataset_id="test-dataset",
        table_id="test-table",
        client=mock_client,
    )

  @pytest.mark.asyncio
  async def test_search_memory(self, memory_service, mock_client):
    """Test searching memory."""
    # Mock episodic memory results
    mock_results = [
        {
            "session_id": "sess-1",
            "content": '{"text_summary": "weather forecast"}',
            "timestamp": datetime.now(timezone.utc),
            "user_id": "user-123",
            "event_type": "USER_MESSAGE_RECEIVED",
        }
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    response = await memory_service.search_memory(
        app_name="test_app",
        user_id="user-123",
        query="weather",
    )

    assert response.memories is not None

  @pytest.mark.asyncio
  async def test_add_session_to_memory(self, memory_service):
    """Test adding session to memory (no-op with analytics plugin)."""
    from google.adk.sessions.session import Session

    session = Session(
        id="sess-123",
        app_name="test_app",
        user_id="user-123",
        state={},
        events=[],
        last_update_time=0.0,
    )

    # Should not raise
    await memory_service.add_session_to_memory(session)

  @pytest.mark.asyncio
  async def test_get_session_context(self, memory_service, mock_client):
    """Test getting session context."""
    mock_results = [
        {
            "session_id": "sess-old",
            "event_type": "USER_MESSAGE_RECEIVED",
            "timestamp": datetime.now(timezone.utc),
            "content_summary": "Previous message",
            "response": None,
            "agent": "agent",
        }
    ]

    mock_query_job = MagicMock()
    mock_query_job.result.return_value = mock_results
    mock_client.query.return_value = mock_query_job

    episodes = await memory_service.get_session_context(
        user_id="user-123",
        current_session_id="sess-current",
        lookback_sessions=5,
    )

    assert len(episodes) == 1
    assert episodes[0].session_id == "sess-old"

  def test_forwards_embeddings_table_id(self, mock_client):
    """The service can target an existing embeddings table."""
    service = BigQueryMemoryService(
        "project",
        "dataset",
        client=mock_client,
        embeddings_table_id="trace_embeddings",
    )

    assert service.episodic_memory.embeddings_table_id == "trace_embeddings"

  def test_constructs_all_readers_for_wildcard_event_table(self, mock_client):
    """Sharded event tables remain valid for non-vector memory APIs."""
    service = BigQueryMemoryService(
        "project", "dataset", "agent_events_*", client=mock_client
    )

    assert service.session_memory.table_id == "agent_events_*"
    assert service.episodic_memory.table_id == "agent_events_*"
    assert service.episodic_memory.embeddings_table_id is None
    assert service.profile_builder.table_id == "agent_events_*"

  def test_rejects_invalid_query_identifiers(self, mock_client):
    """The service validates identifiers before constructing children."""
    with pytest.raises(ValueError, match="project_id"):
      BigQueryMemoryService(
          "project`; SELECT 1; --", "dataset", client=mock_client
      )
    with pytest.raises(ValueError, match="embeddings_table_id"):
      BigQueryMemoryService(
          "project",
          "dataset",
          client=mock_client,
          embeddings_table_id="other.dataset.table",
      )

    service = BigQueryMemoryService("project", "dataset", client=mock_client)
    with pytest.raises(ValueError, match="table_id"):
      service.table_id = "events` WHERE TRUE --"


class TestLLMModel:
  """The LLM helpers must call a model that is still served."""

  @staticmethod
  def _fake_genai(text, finish_reason=types.FinishReason.STOP):
    response = MagicMock(text=text)
    response.candidates = [MagicMock(finish_reason=finish_reason)]
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)
    return client

  @staticmethod
  def _episodes():
    return [
        Episode(
            session_id="1",
            timestamp=datetime.now(timezone.utc),
            user_message="hello",
            agent_response="hi",
        )
        for _ in range(3)
    ]

  @staticmethod
  def _assert_config(kwargs):
    config = kwargs["config"]
    assert config.max_output_tokens == 2048
    # Gemini 3.x ignores temperature; a low thinking level keeps room
    # under the cap for the answer.
    assert config.temperature is None
    # google-genai < 1.51.0 has no ThinkingLevel, so no thinking config.
    if hasattr(types, "ThinkingLevel"):
      assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    else:
      assert config.thinking_config is None

  @pytest.mark.asyncio
  async def test_summarize_uses_current_model(self):
    client = self._fake_genai("summary")
    episodes = [
        Episode(
            session_id="1",
            timestamp=datetime.now(timezone.utc),
            user_message="hello",
            agent_response="hi",
        )
        for _ in range(3)
    ]
    with patch("google.genai.Client", return_value=client):
      summary, _ = await ContextManager().summarize_old_context(
          episodes, preserve_recent=1
      )
    assert summary == "summary"
    kwargs = client.aio.models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-3.8-flash"
    self._assert_config(kwargs)

  @pytest.mark.asyncio
  async def test_summarize_with_no_recent_memories_summarizes_all(self):
    client = self._fake_genai("summary")
    episodes = [
        Episode(
            session_id="1",
            timestamp=datetime.now(timezone.utc),
            user_message=f"message {i}",
            agent_response=None,
        )
        for i in range(3)
    ]
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(
          episodes, preserve_recent=0
      )
    assert summary == "summary"
    assert recent == []
    prompt = client.aio.models.generate_content.call_args.kwargs["contents"]
    assert all(f"User: message {i}" in prompt for i in range(3))

  @staticmethod
  def _numbered_episodes(n):
    return [
        Episode(
            session_id="1",
            timestamp=datetime.now(timezone.utc),
            user_message=f"message {i}",
            agent_response=None,
        )
        for i in range(n)
    ]

  @pytest.mark.asyncio
  async def test_summarize_leaves_the_kept_recent_memory_out_of_the_prompt(
      self,
  ):
    client = self._fake_genai("summary")
    episodes = self._numbered_episodes(3)
    expected_recent = list(episodes[2:])
    # A deep copy, so an in-place edit of the caller's list or of any field
    # of the episodes in it is caught below.
    original = copy.deepcopy(episodes)
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(
          episodes, preserve_recent=1
      )
    assert summary == "summary"
    assert recent == expected_recent
    # The caller's list and its episodes are left as they were.
    assert episodes == original
    prompt = client.aio.models.generate_content.call_args.kwargs["contents"]
    assert "User: message 0" in prompt
    assert "User: message 1" in prompt
    assert "message 2" not in prompt

  @pytest.mark.asyncio
  async def test_summarize_with_no_memories_does_not_call_the_model(self):
    client = self._fake_genai("summary")
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(
          [], preserve_recent=0
      )
    assert summary is None
    assert recent == []
    client.aio.models.generate_content.assert_not_called()

  @pytest.mark.asyncio
  async def test_summarize_with_fewer_memories_than_preserve_recent(self):
    client = self._fake_genai("summary")
    episodes = self._numbered_episodes(3)
    expected = list(episodes)
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(episodes)
    assert summary is None
    assert recent == expected
    client.aio.models.generate_content.assert_not_called()

  @pytest.mark.asyncio
  async def test_summarize_with_negative_preserve_recent_summarizes_all(self):
    client = self._fake_genai("summary")
    episodes = self._numbered_episodes(3)
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(
          episodes, preserve_recent=-2
      )
    assert summary == "summary"
    assert recent == []
    prompt = client.aio.models.generate_content.call_args.kwargs["contents"]
    assert all(f"User: message {i}" in prompt for i in range(3))

  @pytest.mark.asyncio
  async def test_profile_patterns_use_current_model(self):
    client = self._fake_genai(
        '{"topics": ["a"], "style": "casual", "patterns": ["p"]}'
    )
    builder = UserProfileBuilder(
        project_id="p", dataset_id="d", table_id="t", client=MagicMock()
    )
    profile = UserProfile(user_id="u")
    with patch("google.genai.Client", return_value=client):
      await builder._extract_patterns_with_llm(["hi"], profile)
    kwargs = client.aio.models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-3.8-flash"
    self._assert_config(kwargs)
    assert profile.topics_of_interest == ["a"]

  @pytest.mark.asyncio
  @pytest.mark.parametrize("text", [None, "", "   "])
  async def test_summarize_reports_an_empty_reply(self, text, caplog):
    client = self._fake_genai(text, types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=memory_service.logger.name):
      with patch("google.genai.Client", return_value=client):
        summary, recent = await ContextManager().summarize_old_context(
            self._episodes(), preserve_recent=1
        )
    assert summary is None
    assert len(recent) == 1
    assert "Context summary: the model returned no text" in caplog.text
    assert "MAX_TOKENS" in caplog.text

  @pytest.mark.asyncio
  async def test_summarize_warns_on_a_truncated_reply(self, caplog):
    client = self._fake_genai("partial summ", types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING, logger=memory_service.logger.name):
      with patch("google.genai.Client", return_value=client):
        summary, _ = await ContextManager().summarize_old_context(
            self._episodes(), preserve_recent=1
        )
    assert summary == "partial summ"
    assert "Context summary: the reply hit max_output_tokens" in caplog.text

  @pytest.mark.asyncio
  async def test_profile_patterns_report_an_empty_reply(self, caplog):
    client = self._fake_genai(None, types.FinishReason.MAX_TOKENS)
    builder = UserProfileBuilder(
        project_id="p", dataset_id="d", table_id="t", client=MagicMock()
    )
    profile = UserProfile(user_id="u")
    with caplog.at_level(logging.WARNING, logger=memory_service.logger.name):
      with patch("google.genai.Client", return_value=client):
        await builder._extract_patterns_with_llm(["hi"], profile)
    assert profile.topics_of_interest == []
    assert (
        "Profile pattern extraction: the model returned no text" in caplog.text
    )
    # The empty reply is reported once, not again as a parsing error.
    assert "Failed to extract patterns" not in caplog.text

  @pytest.mark.asyncio
  async def test_config_without_thinking_level_on_older_genai(
      self, monkeypatch
  ):
    # google-genai < 1.51.0 has no ThinkingLevel; the helpers must still
    # call the model, just without a thinking config.
    old_types = SimpleNamespace(
        GenerateContentConfig=types.GenerateContentConfig,
    )
    config = memory_service._llm_config(old_types)
    assert config.max_output_tokens == 2048
    assert config.thinking_config is None

    client = self._fake_genai("summary")
    monkeypatch.delattr(types, "ThinkingLevel", raising=False)
    with patch("google.genai.Client", return_value=client):
      summary, _ = await ContextManager().summarize_old_context(
          self._episodes(), preserve_recent=1
      )
    assert summary == "summary"
    kwargs = client.aio.models.generate_content.call_args.kwargs
    assert kwargs["config"].thinking_config is None
    assert kwargs["config"].max_output_tokens == 2048

  @pytest.mark.asyncio
  async def test_summarize_reports_a_blocked_prompt(self, caplog):
    response = MagicMock(text=None, candidates=[])
    response.prompt_feedback.block_reason = types.BlockedReason.SAFETY
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)
    with caplog.at_level(logging.WARNING, logger=memory_service.logger.name):
      with patch("google.genai.Client", return_value=client):
        summary, _ = await ContextManager().summarize_old_context(
            self._episodes(), preserve_recent=1
        )
    assert summary is None
    assert "Context summary: the prompt was blocked" in caplog.text
    assert "SAFETY" in caplog.text

  @pytest.mark.asyncio
  async def test_reply_warnings_stay_on_the_memory_service_logger(self, caplog):
    client = self._fake_genai("partial summ", types.FinishReason.MAX_TOKENS)
    with caplog.at_level(logging.WARNING):
      with patch("google.genai.Client", return_value=client):
        await ContextManager().summarize_old_context(
            self._episodes(), preserve_recent=1
        )
    assert [r.name for r in caplog.records] == [memory_service.logger.name]
    assert "the reply hit max_output_tokens=2048" in caplog.text


class TestSummarizeOldContextOrder:
  """summarize_old_context picks the recent memories by timestamp."""

  _NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

  @classmethod
  def _episode(cls, name, timestamp):
    return Episode(
        session_id=name,
        timestamp=timestamp,
        user_message=f"<{name}>",
        agent_response=None,
    )

  @classmethod
  def _days_ago(cls, *days):
    return [cls._episode(f"day{d}", cls._NOW - timedelta(days=d)) for d in days]

  @staticmethod
  async def _summarize(memories, preserve_recent):
    """Returns the names in the prompt and the names kept, both in order."""
    original = [copy.copy(m) for m in memories]
    client = TestLLMModel._fake_genai("summary")
    with patch("google.genai.Client", return_value=client):
      summary, recent = await ContextManager().summarize_old_context(
          memories, preserve_recent=preserve_recent
      )
    assert summary == "summary"
    # The caller's list and its episodes are left as they were.
    # Comparing the fields as dicts also accepts an unchanged NaN or NaT.
    assert [vars(m) for m in memories] == [vars(m) for m in original]
    prompt = client.aio.models.generate_content.call_args.kwargs["contents"]
    return re.findall(r"User: <(\w+)>", prompt), [m.session_id for m in recent]

  @pytest.mark.asyncio
  async def test_session_context_keeps_the_newest_episodes(self):
    # The query returns the newest events first.
    rows = [
        {
            "session_id": f"day{d}",
            "event_type": "USER_MESSAGE_RECEIVED",
            "timestamp": self._NOW - timedelta(days=d),
            "content_summary": f"<day{d}>",
        }
        for d in (1, 2, 3, 4, 5)
    ]
    mock_client = MagicMock()
    mock_client.query.return_value.result.return_value = rows
    service = BigQueryMemoryService("project", "dataset", client=mock_client)
    episodes = await service.get_session_context(
        user_id="user", current_session_id="current"
    )

    old, recent = await self._summarize(episodes, preserve_recent=2)

    assert old == ["day5", "day4", "day3"]
    assert recent == ["day1", "day2"]

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
      "days, expected_recent",
      [
          ((5, 4, 3, 2, 1), ["day2", "day1"]),
          ((3, 1, 5, 2, 4), ["day1", "day2"]),
          ((3, 2, 5, 1, 4), ["day2", "day1"]),
      ],
  )
  async def test_any_input_order(self, days, expected_recent):
    old, recent = await self._summarize(self._days_ago(*days), 2)
    assert old == ["day5", "day4", "day3"]
    # The kept memories stay in the order of the input.
    assert recent == expected_recent

  @pytest.mark.asyncio
  @pytest.mark.parametrize("preserve_recent", [0, -2])
  async def test_preserve_none_summarizes_from_oldest_to_newest(
      self, preserve_recent
  ):
    old, recent = await self._summarize(
        self._days_ago(1, 2, 3), preserve_recent
    )
    assert old == ["day3", "day2", "day1"]
    assert recent == []

  @pytest.mark.asyncio
  @pytest.mark.parametrize("preserve_recent", [3, 5])
  async def test_short_list_is_returned_in_input_order(self, preserve_recent):
    episodes = self._days_ago(1, 3, 2)
    summary, recent = await ContextManager().summarize_old_context(
        episodes, preserve_recent=preserve_recent
    )
    assert summary is None
    assert [m.session_id for m in recent] == ["day1", "day3", "day2"]

  @pytest.mark.asyncio
  async def test_missing_timestamps_count_as_oldest(self):
    day1, day2 = self._days_ago(1, 2)
    missing_a = self._episode("missing_a", None)
    missing_b = self._episode("missing_b", None)
    memories = [day1, missing_a, day2, missing_b]

    old, recent = await self._summarize(memories, preserve_recent=2)
    assert old == ["missing_a", "missing_b"]
    assert recent == ["day1", "day2"]

    # Among themselves, the later one in the list is the more recent.
    old, recent = await self._summarize(memories, preserve_recent=3)
    assert old == ["missing_a"]
    assert recent == ["day1", "day2", "missing_b"]

    # Even a date before 1970 is more recent than a missing one.
    ancient = self._episode("ancient", datetime(1, 1, 1, tzinfo=timezone.utc))
    old, recent = await self._summarize([ancient, missing_a, missing_b], 1)
    assert old == ["missing_a", "missing_b"]
    assert recent == ["ancient"]

  @pytest.mark.asyncio
  @pytest.mark.parametrize("missing", ["NaN", "NaT"])
  async def test_nan_and_nat_count_as_missing_timestamps(self, missing):
    if missing == "NaT":
      value = pytest.importorskip("pandas").NaT
    else:
      value = float("nan")
    day1, day2 = self._days_ago(1, 2)
    undated = self._episode("undated", value)
    old, recent = await self._summarize(
        [day1, undated, day2], preserve_recent=2
    )
    assert old == ["undated"]
    assert recent == ["day1", "day2"]

  @pytest.mark.asyncio
  async def test_naive_timestamps_are_compared_as_utc(self, monkeypatch):
    plus_two = timezone(timedelta(hours=2))
    memories = [
        self._episode("utc_12h", self._NOW),
        self._episode("naive_11h", datetime(2026, 12, 20, 11, 0)),
        # 10:30 UTC, although its wall time is the latest.
        self._episode(
            "utc_10h30", datetime(2026, 12, 20, 12, 30, tzinfo=plus_two)
        ),
        self._episode("naive_10h", datetime(2026, 12, 20, 10, 0)),
    ]
    # On a UTC machine, a naive timestamp read as local time would go unnoticed.
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    if hasattr(time, "tzset"):
      time.tzset()
    try:
      old, recent = await self._summarize(memories, preserve_recent=2)
    finally:
      monkeypatch.undo()
      if hasattr(time, "tzset"):
        time.tzset()
    assert old == ["naive_10h", "utc_10h30"]
    assert recent == ["utc_12h", "naive_11h"]

  @pytest.mark.asyncio
  async def test_equal_timestamps_keep_the_order_of_the_list(self):
    day2 = self._NOW - timedelta(days=2)
    tied = [self._episode(name, day2) for name in ("a", "b", "c")]
    (day1,) = self._days_ago(1)
    (day3,) = self._days_ago(3)

    old, recent = await self._summarize([day1, *tied, day3], 2)
    assert old == ["day3", "a", "b"]
    assert recent == ["day1", "c"]

    old, recent = await self._summarize([day3, *tied, day1], 2)
    assert old == ["day3", "a", "b"]
    assert recent == ["c", "day1"]
