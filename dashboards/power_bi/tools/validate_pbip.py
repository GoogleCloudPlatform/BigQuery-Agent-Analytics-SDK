# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline validator for the generated Power BI project.

Validates the PBIP output against pinned JSON schemas, runs a TMDL lint,
and checks chart/visual/measure/oracle parity.

Usage:
  python validate_pbip.py --schemas-dir DIR
  python validate_pbip.py --fetch-schemas DIR
  python validate_pbip.py --no-schemas

Schemas are fetched from the commit recorded in spec/pbir_schemas.lock.json
and verified against the committed sha256 hashes.
"""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import urllib.request

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

POWER_BI_ROOT = Path(__file__).resolve().parents[1]
SPEC_DIR = POWER_BI_ROOT / "spec"
LOCK_FILE = SPEC_DIR / "pbir_schemas.lock.json"
REPO_ROOT = POWER_BI_ROOT.parents[1]
LOOKER_ROOT = REPO_ROOT / "dashboards" / "looker_studio"
MODEL_DIR = POWER_BI_ROOT / "BQAA_Agent_Analytics.SemanticModel"
REPORT_DIR = POWER_BI_ROOT / "BQAA_Agent_Analytics.Report"
BQCA_MODEL_DIR = POWER_BI_ROOT / "BQAA_BQCA_Analytics.SemanticModel"
BQCA_REPORT_DIR = POWER_BI_ROOT / "BQAA_BQCA_Analytics.Report"
BQCA_PBIP_BUNDLE_FILE_COUNT = 114

BQCA_EVENTS_COLUMN_TYPES = {
    "timestamp": "dateTime",
    "event_date": "dateTime",
    "event_hour": "dateTime",
    "event_type": "string",
    "agent": "string",
    "session_id": "string",
    "invocation_id": "string",
    "user_id": "string",
    "trace_id": "string",
    "span_id": "string",
    "parent_span_id": "string",
    "data_agent_id": "string",
    "conversation_id": "string",
    "persona": "string",
    "fast_path": "boolean",
    "status": "string",
    "error_message": "string",
    "is_error": "boolean",
    "is_truncated": "boolean",
    "is_turn_start": "boolean",
    "is_turn_complete": "boolean",
    "completed_turn_id": "string",
    "total_latency_ms": "double",
    "ttft_ms": "double",
    "turn_latency_ms": "double",
    "llm_latency_ms": "double",
    "model_name": "string",
    "model_version": "string",
    "input_tokens": "int64",
    "output_tokens": "int64",
    "thoughts_tokens": "int64",
    "cached_tokens": "int64",
    "total_tokens": "int64",
    "user_prompt_text": "string",
    "agent_response_text": "string",
    "similar_queries_count": "int64",
    "embedding_suggestion_reason": "string",
    "fast_path_label": "string",
    "is_embedding_hit": "boolean",
    "extracted_sql": "string",
    "summary_text": "string",
}
BQCA_EVENTS_COLUMNS = list(BQCA_EVENTS_COLUMN_TYPES)

BQCA_PAGES = [
    ("token-consumption", "p_539b9240"),
    ("data-agents-and-turns", "p_a89cfece"),
    ("llm-interactions", "p_97efe693"),
    ("user-and-persona-analytics", "p_edf06c14"),
    ("latency-and-fast-path", "p_08774fec"),
    ("errors", "p_88bcf5f8"),
    ("prompt-response-sql-inspector", "p_b87a335e"),
]
BQCA_DRILLTHROUGH_PAGE = "prompt-details"
BQCA_DRILLTHROUGH_DISPLAY_NAME = "Prompt Details"
BQCA_DRILLTHROUGH_FIELDS = [
    ("bqca_events_v1", "data_agent_id"),
    ("bqca_events_v1", "persona"),
    ("bqca_events_v1", "fast_path_label"),
    ("Date", "Date"),
]
BQCA_SYNC_GROUPS = [
    "bqca-date",
    "bqca-data-agent",
    "bqca-persona",
    "bqca-fast-path",
    "bqca-event-type",
]
BQCA_SEARCHABLE_SLICERS = frozenset(
    {
        "slicer-data-agent",
        "slicer-persona",
        "slicer-fast-path",
        "slicer-event-type",
    }
)
BQCA_REPORT_FILTER_TARGETS = {
    "bqaa-report-window": ("Date", "Window"),
    "bqaa-report-conversation-id": ("bqca_events_v1", "conversation_id"),
    "bqaa-report-user-id": ("bqca_events_v1", "user_id"),
}
BQCA_VISIBLE_PAGE_FILTER_TARGETS = [
    ("bqca_events_v1", "model_version"),
]
BQCA_DRILLTHROUGH_NO_FILTER = (
    "slicer-event-type",
    "prompt-inspector-table",
)
BQCA_INSPECTOR_COLUMNS = [
    "timestamp",
    "event_date",
    "session_id",
    "data_agent_id",
    "persona",
    "event_type",
    "fast_path_label",
    "user_prompt_text",
    "extracted_sql",
    "summary_text",
    "error_message",
    "total_latency_ms",
    "total_tokens",
]
BQCA_KPI_SCORECARDS = {
    "kpi_total_tokens": "KPI Total Tokens",
    "kpi_total_sessions": "KPI Total Turns",
    "kpi_llm_calls": "KPI LLM Responses",
    "kpi_distinct_personas": "KPI Distinct Personas",
    "kpi_turn_latency_avg": "KPI Avg Turn Latency (ms)",
    "kpi_total_errors": "KPI Error Events",
}
BQCA_CARD_MEASURES = {
    "kpi_total_tokens": ["KPI Total Tokens", "KPI Total Tokens Change %"],
    "kpi_input_tokens": ["Input Tokens"],
    "kpi_output_tokens": ["Output Tokens"],
    "kpi_thoughts_tokens": ["Thinking Tokens"],
    "kpi_cached_tokens": ["Cached Tokens"],
    "kpi_distinct_agents": ["Active Data Agents"],
    "kpi_total_sessions": ["KPI Total Turns", "KPI Total Turns Change %"],
    "kpi_turn_completes": ["Completed Turns"],
    "kpi_extracted_sql_count": ["Generated SQL Queries"],
    "kpi_llm_calls": ["KPI LLM Responses", "KPI LLM Responses Change %"],
    "kpi_llm_latency_avg": ["Avg LLM Latency (ms)"],
    "kpi_ttft_avg": ["Avg Time to First Token (ms)"],
    "kpi_similar_queries": ["Suggested Columns Proposed"],
    "kpi_distinct_personas": [
        "KPI Distinct Personas",
        "KPI Distinct Personas Change %",
    ],
    "kpi_distinct_users": ["Distinct User IDs"],
    "kpi_distinct_conversations": ["Distinct Conversations"],
    "kpi_turn_latency_avg": [
        "KPI Avg Turn Latency (ms)",
        "KPI Avg Turn Latency (ms) Change %",
    ],
    "kpi_llm_latency_p5": ["Avg LLM Latency (ms)"],
    "kpi_total_latency_avg": ["Avg Event Latency (ms)"],
    "kpi_total_errors": ["KPI Error Events", "KPI Error Events Change %"],
    "kpi_distinct_errors": ["Distinct Error Signatures"],
}
BQCA_CHART_MEASURES = {
    "chart_tokens_by_agent": ["Top 15 Data Agents by Tokens"],
    "chart_tokens_over_time": [
        "Input Tokens",
        "Output Tokens",
        "Thinking Tokens",
    ],
    "chart_turns_by_agent": ["Top 15 Data Agents by Turns"],
    "chart_events_by_agent": [
        "Total Turns",
        "Avg Turn Latency (ms)",
        "Total Tokens",
        "Error Events (3-Condition)",
    ],
    "chart_tokens_by_model": ["Top 15 Models by Tokens"],
    "chart_embedding_reasons": ["Top 15 Suggestion Reasons"],
    "chart_turns_by_persona": ["Top 15 Personas by Turns"],
    "chart_persona_breakdown": [
        "Total Turns",
        "Total Tokens",
        "Avg Turn Latency (ms)",
    ],
    "chart_fast_path_pie": ["Total Turns"],
    "chart_latency_by_fast_path": ["Avg Turn Latency (ms)"],
    "chart_errors_by_event_type": ["Error Events by Event Type"],
    "chart_errors_by_agent": ["Top 15 Data Agents by Errors"],
}
BQCA_CHART_CATEGORIES = {
    "chart_tokens_by_agent": [("bqca_events_v1", "data_agent_id")],
    "chart_tokens_over_time": [("Date", "Date")],
    "chart_turns_by_agent": [("bqca_events_v1", "data_agent_id")],
    "chart_events_by_agent": [("bqca_events_v1", "data_agent_id")],
    "chart_tokens_by_model": [("bqca_events_v1", "model_version")],
    "chart_embedding_reasons": [
        ("bqca_events_v1", "embedding_suggestion_reason")
    ],
    "chart_turns_by_persona": [("bqca_events_v1", "persona")],
    "chart_persona_breakdown": [
        ("bqca_events_v1", "persona"),
        ("bqca_events_v1", "data_agent_id"),
    ],
    "chart_fast_path_pie": [("bqca_events_v1", "fast_path_label")],
    "chart_latency_by_fast_path": [("bqca_events_v1", "fast_path_label")],
    "chart_errors_by_event_type": [("bqca_events_v1", "event_type")],
    "chart_errors_by_agent": [("bqca_events_v1", "data_agent_id")],
}
BQCA_COUNT_CARD_MEASURES = {
    "Active Data Agents": (
        "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[data_agent_id]), 0)"
    ),
    "Completed Turns": (
        "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[completed_turn_id]), 0)"
    ),
    "Generated SQL Queries": (
        "COALESCE(COUNTA('bqca_events_v1'[extracted_sql]), 0)"
    ),
    "Distinct User IDs": (
        "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[user_id]), 0)"
    ),
    "Distinct Conversations": (
        "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[conversation_id]), 0)"
    ),
    "Distinct Error Signatures": (
        "COALESCE(DISTINCTCOUNTNOBLANK('bqca_events_v1'[error_message]), 0)"
    ),
}
BQCA_BASE_MEASURES = {
    "Total Tokens": "SUM('bqca_events_v1'[total_tokens])",
    "Input Tokens": "SUM('bqca_events_v1'[input_tokens])",
    "Output Tokens": "SUM('bqca_events_v1'[output_tokens])",
    "Thinking Tokens": "SUM('bqca_events_v1'[thoughts_tokens])",
    "Cached Tokens": "SUM('bqca_events_v1'[cached_tokens])",
    **BQCA_COUNT_CARD_MEASURES,
    "Total Turns": "DISTINCTCOUNTNOBLANK('bqca_events_v1'[invocation_id])",
    "LLM Responses": "COUNT('bqca_events_v1'[llm_latency_ms])",
    "Avg LLM Latency (ms)": "AVERAGE('bqca_events_v1'[llm_latency_ms])",
    "Avg Time to First Token (ms)": "AVERAGE('bqca_events_v1'[ttft_ms])",
    "Suggested Columns Proposed": (
        "SUM('bqca_events_v1'[similar_queries_count])"
    ),
    "Distinct Personas": "DISTINCTCOUNTNOBLANK('bqca_events_v1'[persona])",
    "Avg Turn Latency (ms)": "AVERAGE('bqca_events_v1'[turn_latency_ms])",
    "Avg Event Latency (ms)": "AVERAGE('bqca_events_v1'[total_latency_ms])",
    "Error Events (3-Condition)": "COUNTA('bqca_events_v1'[error_message])",
}
BQCA_KPI_WRAPPER_MEASURES = {
    "KPI Total Tokens": "[Total Tokens]",
    "KPI Total Turns": "COALESCE([Total Turns], 0)",
    "KPI LLM Responses": "COALESCE([LLM Responses], 0)",
    "KPI Distinct Personas": "COALESCE([Distinct Personas], 0)",
    "KPI Avg Turn Latency (ms)": "[Avg Turn Latency (ms)]",
    "KPI Error Events": "COALESCE([Error Events (3-Condition)], 0)",
}
_BQCA_CONTRACT_AGG_TO_DAX = {
    "SUM": frozenset({"SUM"}),
    "AVG": frozenset({"AVERAGE"}),
    "COUNT_DISTINCT": frozenset({"DISTINCTCOUNTNOBLANK"}),
    "COUNT": frozenset({"COUNT", "COUNTA"}),
}
_BQCA_BASE_AGG_RE = re.compile(
    r"^(?:COALESCE\()?"
    r"(SUM|AVERAGE|COUNT|COUNTA|DISTINCTCOUNTNOBLANK)"
    r"\('bqca_events_v1'\[([^\]]+)\]\)(?:,\s*0\))?$"
)
_BQCA_WRAPPER_REF_RE = re.compile(
    r"^(?:COALESCE\()?\[([^\[\]]+)\](?:,\s*0\))?$"
)
_PROFILE_STEMS = {
    "adk": "BQAA_Agent_Analytics",
    "bqca": "BQAA_BQCA_Analytics",
}
BQCA_MEASURE_NAMES = [
    "Total Tokens",
    "Input Tokens",
    "Output Tokens",
    "Thinking Tokens",
    "Cached Tokens",
    "Active Data Agents",
    "Total Turns",
    "Completed Turns",
    "Generated SQL Queries",
    "LLM Responses",
    "Avg LLM Latency (ms)",
    "Avg Time to First Token (ms)",
    "Suggested Columns Proposed",
    "Distinct Personas",
    "Distinct User IDs",
    "Distinct Conversations",
    "Avg Turn Latency (ms)",
    "Avg Event Latency (ms)",
    "Error Events (3-Condition)",
    "Distinct Error Signatures",
    "KPI Total Tokens",
    "KPI Total Tokens Prior",
    "KPI Total Tokens Change %",
    "KPI Total Turns",
    "KPI Total Turns Prior",
    "KPI Total Turns Change %",
    "KPI LLM Responses",
    "KPI LLM Responses Prior",
    "KPI LLM Responses Change %",
    "KPI Distinct Personas",
    "KPI Distinct Personas Prior",
    "KPI Distinct Personas Change %",
    "KPI Avg Turn Latency (ms)",
    "KPI Avg Turn Latency (ms) Prior",
    "KPI Avg Turn Latency (ms) Change %",
    "KPI Error Events",
    "KPI Error Events Prior",
    "KPI Error Events Change %",
    "Top 15 Data Agents by Tokens",
    "Top 15 Data Agents by Turns",
    "Top 15 Models by Tokens",
    "Top 15 Suggestion Reasons",
    "Top 15 Personas by Turns",
    "Error Events by Event Type",
    "Top 15 Data Agents by Errors",
]
BQCA_FLOAT_MEASURES = frozenset(
    {
        "Avg LLM Latency (ms)",
        "Avg Time to First Token (ms)",
        "Avg Turn Latency (ms)",
        "Avg Event Latency (ms)",
        "KPI Avg Turn Latency (ms)",
        "KPI Avg Turn Latency (ms) Prior",
        "KPI Total Tokens Change %",
        "KPI Total Turns Change %",
        "KPI LLM Responses Change %",
        "KPI Distinct Personas Change %",
        "KPI Avg Turn Latency (ms) Change %",
        "KPI Error Events Change %",
    }
)
BQCA_KPI_PRIOR_SPAN_EXPR = (
    "VAR _start = MIN('Date'[Date]) VAR _end = MAX('Date'[Date])"
    " VAR _days = INT(_end - _start) + 1"
)
BQCA_KPI_PRIOR_SPAN_RE = re.compile(
    r"\bVAR\s+_start\s*=\s*MIN\('Date'\[Date\]\)\s+"
    r"VAR\s+_end\s*=\s*MAX\('Date'\[Date\]\)\s+"
    r"VAR\s+_days\s*=\s*INT\(_end\s*-\s*_start\)\s*\+\s*1"
    r"(?=\s+(?:VAR|RETURN)\b)"
)
BQCA_KPI_PRIOR_WINDOW_PREDICATE = (
    "'Date'[Date] >= _start - _days && 'Date'[Date] <= _start - 1"
)
BQCA_KPI_PRIOR_WINDOW_RE = re.compile(
    r"'Date'\[Date\] >= _start - _days && 'Date'\[Date\] <= _start - 1"
    r"(?=\s*[),]|$)"
)
BQCA_KPI_PRIOR_DAX = {
    "KPI Total Tokens Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE([Total Tokens],"
        f" REMOVEFILTERS('Date'), {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
    "KPI Total Turns Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE(COALESCE([Total Turns],"
        f" 0), REMOVEFILTERS('Date'), {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
    "KPI LLM Responses Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE(COALESCE([LLM Responses],"
        f" 0), REMOVEFILTERS('Date'), {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
    "KPI Distinct Personas Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE(COALESCE([Distinct"
        " Personas], 0), REMOVEFILTERS('Date'),"
        f" {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
    "KPI Avg Turn Latency (ms) Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE([Avg Turn Latency (ms)],"
        f" REMOVEFILTERS('Date'), {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
    "KPI Error Events Prior": (
        f"{BQCA_KPI_PRIOR_SPAN_EXPR} RETURN CALCULATE(COALESCE([Error Events"
        " (3-Condition)], 0), REMOVEFILTERS('Date'),"
        f" {BQCA_KPI_PRIOR_WINDOW_PREDICATE})"
    ),
}
BQCA_KPI_PRIOR_MEASURES = frozenset(BQCA_KPI_PRIOR_DAX)
BQCA_KPI_CHANGE_DAX = {
    "KPI Total Tokens Change %": (
        "VAR _cur = [Total Tokens] VAR _prev = [KPI Total Tokens Prior]"
        " RETURN IF(ISBLANK(_cur) || ISBLANK(_prev), BLANK(),"
        " DIVIDE(_cur - _prev, _prev))"
    ),
    "KPI Total Turns Change %": (
        "VAR _cur = [KPI Total Turns] VAR _prev = [KPI Total Turns Prior]"
        " RETURN DIVIDE(_cur - _prev, _prev)"
    ),
    "KPI LLM Responses Change %": (
        "VAR _cur = [KPI LLM Responses] VAR _prev = [KPI LLM Responses Prior]"
        " RETURN DIVIDE(_cur - _prev, _prev)"
    ),
    "KPI Distinct Personas Change %": (
        "VAR _cur = [KPI Distinct Personas] VAR _prev = [KPI Distinct Personas"
        " Prior] RETURN DIVIDE(_cur - _prev, _prev)"
    ),
    "KPI Avg Turn Latency (ms) Change %": (
        "VAR _cur = [Avg Turn Latency (ms)] VAR _prev = [KPI Avg Turn Latency"
        " (ms) Prior] RETURN IF(ISBLANK(_cur) || ISBLANK(_prev), BLANK(),"
        " DIVIDE(_cur - _prev, _prev))"
    ),
    "KPI Error Events Change %": (
        "VAR _cur = [KPI Error Events] VAR _prev = [KPI Error Events Prior]"
        " RETURN DIVIDE(_cur - _prev, _prev)"
    ),
}
BQCA_TOP_N_CHART_MEASURES = {
    "Top 15 Data Agents by Tokens": 15,
    "Top 15 Data Agents by Turns": 15,
    "Top 15 Models by Tokens": 15,
    "Top 15 Suggestion Reasons": 15,
    "Top 15 Personas by Turns": 15,
    "Error Events by Event Type": 15,
    "Top 15 Data Agents by Errors": 15,
}

# Schema URL prefix used inside generated JSON files.
SCHEMA_URL_PREFIX = "https://developer.microsoft.com/json-schemas/"

# The 29 event columns and their TMDL data types (spec.md §4.3, F1).  This is
# deliberately an independent copy of the generator spec: the lint compares the
# generated `column` declarations against it, so a corrupted declaration is
# reported instead of being echoed back.
EVENTS_COLUMN_TYPES = {
    "timestamp": "dateTime",
    "event_type": "string",
    "agent": "string",
    "session_id": "string",
    "invocation_id": "string",
    "user_id": "string",
    "trace_id": "string",
    "span_id": "string",
    "parent_span_id": "string",
    "status": "string",
    "error_message": "string",
    "is_truncated": "boolean",
    "usage_prompt_tokens": "int64",
    "usage_completion_tokens": "int64",
    "usage_total_tokens": "int64",
    "llm_total_ms": "int64",
    "ttft_ms": "int64",
    "model_version": "string",
    "tool_completed_name": "string",
    "tool_completed_origin": "string",
    "tool_completed_total_ms": "int64",
    "tool_error_name": "string",
    "tool_error_origin": "string",
    "tool_error_total_ms": "int64",
    "event_date": "dateTime",
    "event_pk": "string",
    "llm_response_pk": "string",
    "tool_completed_pk": "string",
    "tool_error_pk": "string",
}
EVENTS_COLUMNS = list(EVENTS_COLUMN_TYPES)

# Valid TMDL data types.
VALID_DATA_TYPES = {
    "string",
    "int64",
    "double",
    "decimal",
    "dateTime",
    "boolean",
}

# The 8 pages and their Looker page ids (spec.md §5.1).
PAGES = [
    ("token-consumption", "p_70hoa89q5d"),
    ("agent-and-sessions", "JjD"),
    ("tool-usage", "KjD"),
    ("llm-interactions", "MjD"),
    ("user-analytics", "00IH"),
    ("latency", "p_9om48zps5d"),
    ("errors", "v0IH"),
    ("trace-inspector", "BKJH"),
]

# The 50 measure names (spec.md §4.5, plan.md §2).
MEASURE_NAMES = [
    "Total Tokens",
    "Total Traces",
    "Total Sessions",
    "Total Users",
    "Total Events",
    "LLM Calls",
    "Tool Completion Events",
    "Distinct Tool Invocations",
    "Tool Errors",
    "Avg Tool Latency (ms)",
    "Avg LLM Latency (ms)",
    "P50 Tool Latency (ms)",
    "P75 Tool Latency (ms)",
    "P90 Tool Latency (ms)",
    "P99 Tool Latency (ms)",
    "P50 LLM Latency (ms)",
    "P75 LLM Latency (ms)",
    "P90 LLM Latency (ms)",
    "P99 LLM Latency (ms)",
    "Traces for Agents With Tokens",
    "KPI Total Tokens",
    "KPI Total Tokens Prior",
    "KPI Total Tokens Change %",
    "KPI Total Traces",
    "KPI Total Traces Prior",
    "KPI Total Traces Change %",
    "KPI Total Sessions",
    "KPI Total Sessions Prior",
    "KPI Total Sessions Change %",
    "KPI Total LLM Calls",
    "KPI Total LLM Calls Prior",
    "KPI Total LLM Calls Change %",
    "KPI Total Users",
    "KPI Total Users Prior",
    "KPI Total Users Change %",
    "KPI Tool Errors",
    "KPI Tool Errors Prior",
    "KPI Tool Errors Change %",
    "Token Usage by Agent",
    "Top 5 Users by Token Consumption",
    "Top 5 Users by Traces",
    "Traces by Agent",
    "Top 5 Agents by Sessions",
    "Tool Invocations",
    "Tool Completions by Agent",
    "Top 5 Users by Sessions",
    "Top 5 Users by Events",
    "Top 5 Agents by Tool Errors",
    "Top 5 Tools by Errors",
    "Top 5 Agents by LLM Calls",
]

# The 16 measures the live check compares with a float tolerance: averages,
# percentiles and period-over-period ratios.  Every other measure is an exact
# count or token sum, so it must declare `comparison_type: int` and format as
# `#,0`.  The list is pinned here, independently of the generator, so a
# display-format edit cannot quietly loosen the live comparison.
FLOAT_COMPARISON_MEASURES = frozenset(
    {
        "Avg Tool Latency (ms)",
        "Avg LLM Latency (ms)",
        "P50 Tool Latency (ms)",
        "P75 Tool Latency (ms)",
        "P90 Tool Latency (ms)",
        "P99 Tool Latency (ms)",
        "P50 LLM Latency (ms)",
        "P75 LLM Latency (ms)",
        "P90 LLM Latency (ms)",
        "P99 LLM Latency (ms)",
        "KPI Total Tokens Change %",
        "KPI Total Traces Change %",
        "KPI Total Sessions Change %",
        "KPI Total LLM Calls Change %",
        "KPI Total Users Change %",
        "KPI Tool Errors Change %",
    }
)
INT_MEASURE_FORMAT = "#,0"
FLOAT_MEASURE_FORMATS = frozenset({"#,0.0", "#,0.00", "+0.0%;-0.0%;0.0%"})

# Top-N visuals that intentionally draw fewer bars than the source query
# returns (README "Known differences", D14): chart id -> (top_n, oracle LIMIT).
# Every other Top-N visual draws exactly the source LIMIT.
TOP_N_BELOW_SOURCE_LIMIT = {
    "usage-top-5-agents-by-llm-calls": (5, 500),
}

# F4 listener exceptions: the 4 charts that do NOT listen to User ID.
NON_UID_LISTENERS = frozenset(
    {
        "usage-top-5-users-with-most-tokens-consumption",
        "usage-token-usage-split-by-agent",
        "usage-top-5-users-with-most-traces",
        "usage-traces-split-by-agent",
    }
)

# The six KPI scorecards (chart id -> current-value measure).  Each also binds
# "<measure> Change %", the comparison against the previous period.
KPI_SCORECARDS = {
    "usage-total-tokens": "KPI Total Tokens",
    "usage-total-traces": "KPI Total Traces",
    "usage-total-sessions": "KPI Total Sessions",
    "usage-total-calls": "KPI Total LLM Calls",
    "usage-total-users": "KPI Total Users",
    "performance-total-errors": "KPI Tool Errors",
}

# Slicer names for visualInteractions check.
SLICER_NAMES = [
    "slicer-date",
    "slicer-agent",
    "slicer-user-id",
    "slicer-trace-id",
    "slicer-span-id",
]
# Slicers with a search box (README D17): all but the date range.
SEARCHABLE_SLICERS = frozenset(SLICER_NAMES) - {"slicer-date"}

# Sync group names (spec.md §5.4).
SYNC_GROUPS = [
    "bqaa-date",
    "bqaa-agent",
    "bqaa-user-id",
    "bqaa-trace-id",
    "bqaa-span-id",
]

# Report-level filter names (spec.md §5.4).
REPORT_FILTERS = [
    "bqaa-report-window",
    "bqaa-session-id",
    "bqaa-model-version",
]

# Non-data element ids (spec.md §5.6).
NON_DATA_IDS = [
    "usage-nondata-1",
    "usage-nondata-2",
    "usage-nondata-3",
    "usage-nondata-4",
    "performance-nondata-1",
    "performance-nondata-2",
    "performance-nondata-3",
    "performance-nondata-4",
    "performance-nondata-5",
]

# Trace Inspector columns (F10): the 7 Looker Studio parity columns plus the
# debugging columns (README D12).  A tool-error row has its latency in
# tool_error_total_ms, a completed tool call in tool_completed_total_ms.
TRACE_INSPECTOR_COLUMNS = [
    "timestamp",
    "event_type",
    "agent",
    "user_id",
    "session_id",
    "trace_id",
    "span_id",
    "status",
    "model_version",
    "tool_completed_name",
    "tool_error_name",
    "usage_total_tokens",
    "llm_total_ms",
    "tool_completed_total_ms",
    "tool_error_total_ms",
    "error_message",
]

# Header buttons outside the parity layout: Reset filters on every report page
# (README D17) and, in its place, Back on the drill-through page (README D12).
RESET_FILTERS_ID = "reset-filters"
DRILLTHROUGH_BACK_ID = "drillthrough-back"
HEADER_BUTTON_IDS = [RESET_FILTERS_ID, DRILLTHROUGH_BACK_ID]
# Their labels, as USER_MANUAL.md names them.
HEADER_BUTTON_LABELS = {
    RESET_FILTERS_ID: "Reset filters",
    DRILLTHROUGH_BACK_ID: "Back",
}

# The drill-through page and its fields, in order (README D12).  It follows
# the 8 PAGES but is not a Looker Studio page: it is hidden in view mode and
# opened only by drill-through, because Clear all slicers does not clear
# drill-through filters and they would otherwise stay on a page that users
# open from the tabs.  Its display name is the Drill through menu entry that
# USER_MANUAL.md tells users to pick.
DRILLTHROUGH_PAGE = "trace-details"
DRILLTHROUGH_DISPLAY_NAME = "Trace Details"
DRILLTHROUGH_FIELDS = [
    ("Date", "Date"),
    ("events_v1", "agent"),
    ("events_v1", "user_id"),
    ("events_v1", "tool_completed_name"),
    ("events_v1", "tool_error_name"),
]
# Pages that draw the Trace Inspector table.
TRACE_TABLE_PAGES = ["trace-inspector", DRILLTHROUGH_PAGE]

# actionButton render contract, from Microsoft's Power BI report authoring
# references (microsoft/skills-for-fabric, powerbi-authoring,
# references/authoring/button.md and button-part-02.md): objects written as
# a `show` entry plus `{"id": <state>}` styling entries, and the height range
# in px (a shorter button clips its label).
BUTTON_DUAL_ENTRY_OBJECTS = ("text", "icon", "fill", "outline")
BUTTON_MIN_HEIGHT = 40
BUTTON_MAX_HEIGHT = 56

# Formatting on top of the Looker Studio parity layout (README D5, D16), as
# PBIR literal values, pinned independently of the generator: chart titles in
# the theme foreground, 12pt bold; the number format that a card's
# `value_format` in report_visuals.yaml names; and the vertical layout that
# stacks a card's change callout under its value.
TITLE_FONT_COLOR = "'#202124'"
TITLE_FONT_SIZE = "12D"
CARD_VALUE_FORMATS = {
    "exact": {"labelDisplayUnits": "1D", "labelPrecision": "0L"},
}
CARD_ORIENTATION_VERTICAL = "1D"

# PBIP files in the web configurator bundle (docs/pbip-bundle.js); each must
# equal the committed file it packages.
PBIP_BUNDLE_FILE_COUNT = 135


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_lock():
  """Load the schema lock file."""
  with open(LOCK_FILE, "r", encoding="utf-8") as f:
    return json.load(f)


def _load_looker_contracts(looker_root=None):
  """Load chart_manifest.yaml and product_contract.yaml."""
  import yaml

  root = Path(looker_root) if looker_root is not None else LOOKER_ROOT
  manifest_path = root / "spec" / "chart_manifest.yaml"
  product_path = root / "spec" / "product_contract.yaml"
  with open(manifest_path, "r", encoding="utf-8") as f:
    manifest = yaml.safe_load(f)
  with open(product_path, "r", encoding="utf-8") as f:
    product = yaml.safe_load(f)
  return manifest, product


def _load_tool_module(name):
  """Dynamically load a sibling tool module."""
  module_path = POWER_BI_ROOT / "tools" / f"{name}.py"
  if not module_path.exists():
    return None
  spec = importlib.util.spec_from_file_location(f"power_bi_{name}", module_path)
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


_PBIP_COMMON = None


def _pbip_common():
  """Return the shared generator helpers (loaded once)."""
  global _PBIP_COMMON
  if _PBIP_COMMON is None:
    _PBIP_COMMON = _load_tool_module("pbip_common")
  return _PBIP_COMMON


def _read_text(path):
  with open(path, "r", encoding="utf-8") as f:
    return f.read()


def _read_json(path):
  with open(path, "r", encoding="utf-8") as f:
    return json.load(f)


def _iter_json_paths(directory):
  """Yield (relative_path, full_path) for JSON/PBIR/PBISM/.platform files."""
  for root, dirs, files in os.walk(directory):
    dirs[:] = [d for d in dirs if d != "__MACOSX"]
    for fn in files:
      if fn.endswith((".json", ".pbir", ".pbism")) or fn == ".platform":
        full = Path(root) / fn
        yield full.relative_to(directory), full


def _read_json_dict(path, label, errors):
  """Read a JSON object from *path*, appending an error on failure."""
  try:
    obj = _read_json(path)
  except (OSError, ValueError) as exc:
    errors.append(f"{label}: invalid JSON ({exc})")
    return None
  if not isinstance(obj, dict):
    errors.append(f"{label}: expected JSON object, got {type(obj).__name__}")
    return None
  return obj


def _iter_json_files(directory):
  """Yield (relative_path, parsed_json) for all JSON files under directory.

  Includes .platform files (JSON without .json extension) and
  definition.pbir / definition.pbism (also JSON without .json extension).
  """
  for rel, full in _iter_json_paths(directory):
    yield rel, _read_json(full)


def _iter_tmdl_files(directory):
  """Yield (relative_path, text) for all .tmdl files under directory."""
  for root, _dirs, files in os.walk(directory):
    for fn in files:
      if fn.endswith(".tmdl"):
        full = Path(root) / fn
        rel = full.relative_to(directory)
        yield rel, _read_text(full)


# ---------------------------------------------------------------------------
# Schema validation (§7.1-7.2)
# ---------------------------------------------------------------------------


def fetch_schemas(dest_dir):
  """Download the 13 pinned schema files and verify their hashes."""
  lock = _load_lock()
  base_url = lock["base_url"]
  dest = Path(dest_dir)
  dest.mkdir(parents=True, exist_ok=True)
  for entry in lock["files"]:
    url = base_url + entry["path"]
    dest_file = dest / entry["path"]
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    print(f"  Fetching {entry['path']} ...")
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=60) as resp:
      data = resp.read()
    actual_hash = hashlib.sha256(data).hexdigest()
    actual_bytes = len(data)
    if actual_hash != entry["sha256"]:
      return (
          f"Hash mismatch for {entry['path']}: "
          f"expected {entry['sha256']}, got {actual_hash}"
      )
    if actual_bytes != entry["bytes"]:
      return (
          f"Size mismatch for {entry['path']}: "
          f"expected {entry['bytes']}, got {actual_bytes}"
      )
    with open(dest_file, "wb") as f:
      f.write(data)
  print(f"  Fetched {len(lock['files'])} schema files to {dest}")
  return None


def _build_registry(schemas_dir):
  """Build a referencing.Registry mapping canonical URLs to local files.

  Each schema is registered under multiple URL forms because
  Microsoft's schema-embedded files declare $id with a dot
  (schema.embedded.json) while $ref from other schemas use a hyphen
  (schema-embedded.json). We register both the $id and the path-based
  URL so relative $ref resolution works.
  """
  import referencing

  lock = _load_lock()
  schemas_path = Path(schemas_dir)
  registry_data = {}
  for entry in lock["files"]:
    local_file = schemas_path / entry["path"]
    if not local_file.is_file():
      continue
    schema = _read_json(local_file)
    # Register under the schema's own $id.
    schema_id = schema.get("$id", "")
    if schema_id:
      registry_data[schema_id] = schema
    # Register under the path-based URL (with extension).
    path_url = SCHEMA_URL_PREFIX + entry["path"]
    registry_data[path_url] = schema
    # Register under the canonical URL (without schema.json suffix).
    canonical = SCHEMA_URL_PREFIX + entry["path"].replace(
        "/schema.json", ""
    ).replace("/schema-embedded.json", "")
    registry_data[canonical] = schema
  resources = {
      uri: referencing.Resource.from_contents(schema)
      for uri, schema in registry_data.items()
  }
  return referencing.Registry().with_resources(resources.items())


def _validate_file_against_schema(instance, schema, registry):
  """Validate a JSON instance against a schema using referencing."""
  import jsonschema

  validator_cls = jsonschema.Draft7Validator
  if registry is not None:
    validator = validator_cls(schema, registry=registry)
  else:
    validator = validator_cls(schema)
  errors = sorted(validator.iter_errors(instance), key=lambda e: e.path)
  return errors


def _resolve_profiles(profile):
  """Return a tuple of canonical profile names, or None if invalid."""
  if not isinstance(profile, str):
    return None
  if profile == "all":
    return ("adk", "bqca")
  if profile in _PROFILE_STEMS:
    return (profile,)
  return None


def _stem_markers_present(base_dir, stem):
  """Return True if any PBIP item for *stem* exists directly under base_dir."""
  return any(
      (base_dir / name).exists()
      for name in (
          f"{stem}.pbip",
          f"{stem}.SemanticModel",
          f"{stem}.Report",
      )
  )


def _resolve_project_root(pbi_root, stem):
  """Locate *stem* directly under pbi_root or one level down (ZIP extract)."""
  if _stem_markers_present(pbi_root, stem):
    return pbi_root
  nested = pbi_root / stem
  if nested.is_dir() and _stem_markers_present(nested, stem):
    return nested
  return pbi_root


def _detect_profiles_under_root(pbi_root):
  """Detect 'adk', 'bqca', or 'all' under pbi_root (including ZIP extracts)."""
  found = [
      prof
      for prof, stem in _PROFILE_STEMS.items()
      if _stem_markers_present(_resolve_project_root(pbi_root, stem), stem)
  ]
  if len(found) == len(_PROFILE_STEMS):
    return "all"
  if len(found) == 1:
    return found[0]
  return None


_SUBTREE_DIR_NAMES = frozenset(
    {
        "definition",
        "pages",
        "visuals",
        "StaticResources",
        "RegisteredResources",
    }
)
_SUBTREE_DIR_NAMES_LOWER = frozenset(n.lower() for n in _SUBTREE_DIR_NAMES)
_SUBTREE_MARKER_FILES = (
    "definition.pbir",
    "definition.pbism",
    ".platform",
    "report.json",
    "pages.json",
    "page.json",
    "visual.json",
    "version.json",
    "BQAA.json",
)


def _safe_resolve(path):
  """Resolve *path*, returning None on OS/value errors or symlink loops."""
  try:
    return path.resolve()
  except (OSError, ValueError, RuntimeError):
    return None


def _safe_is_file(path, label_prefix=None, rel_name=None, errors=None):
  """Return whether *path* is a file, recording an error on OSError."""
  try:
    return path.is_file()
  except OSError as exc:
    if errors is not None:
      errors.append(f"{label_prefix}: invalid marker path {rel_name} ({exc})")
    return False


def _registered_resources_root(path):
  """Return the lexical RegisteredResources ancestor for *path*, if any."""
  for parent in path.parents:
    if (
        parent.name == "RegisteredResources"
        and parent.parent.name == "StaticResources"
    ):
      return parent
  return None


def _resource_path_is_contained(path):
  """Return whether a registered resource resolves inside its resource root."""
  resource_root = _registered_resources_root(path)
  if resource_root is None:
    return True
  report_root = resource_root.parent.parent
  resolved_report_root = _safe_resolve(report_root)
  resolved_path = _safe_resolve(path)
  return (
      resolved_report_root is not None
      and resolved_path is not None
      and resolved_path.is_relative_to(
          resolved_report_root / "StaticResources" / "RegisteredResources"
      )
  )


def _path_names_lower(abs_path):
  """Return lowercased basenames of *abs_path* and its resolved target."""
  names = [abs_path.name.lower()]
  resolved = _safe_resolve(abs_path)
  if resolved is not None and resolved != abs_path:
    names.append(resolved.name.lower())
  return names


def _profile_from_ancestors(start):
  """Return 'adk' or 'bqca' from the nearest .Report/.SemanticModel ancestor."""
  for candidate in (start, *start.parents):
    low = candidate.name.lower()
    if low.endswith((".report", ".semanticmodel")):
      for prof, stem in _PROFILE_STEMS.items():
        if low in (f"{stem}.report".lower(), f"{stem}.semanticmodel".lower()):
          return prof
      return None
  return None


def _detect_item_profiles(path):
  """Return set of profiles ('adk'/'bqca') from lexical and resolved paths."""
  abs_path = Path(os.path.abspath(path))
  starts = [abs_path]
  resolved = _safe_resolve(abs_path)
  if resolved is not None and resolved != abs_path:
    starts.append(resolved)
  found = set()
  for start in starts:
    prof = _profile_from_ancestors(start)
    if prof is not None:
      found.add(prof)
  return found


def _is_item_or_subtree_dir(path):
  """Return True when *path* is a PBIP item folder or subtree inside one."""
  abs_path = Path(os.path.abspath(path))
  if not abs_path.is_dir():
    return False
  names = _path_names_lower(abs_path)
  if any(n.endswith((".report", ".semanticmodel")) for n in names):
    return True
  if any(n in _SUBTREE_DIR_NAMES_LOWER for n in names):
    return True
  if any(_safe_is_file(abs_path / fn) for fn in _SUBTREE_MARKER_FILES):
    return True
  if _safe_is_file(abs_path / "definition" / "report.json"):
    return True
  return _safe_is_file(
      abs_path / "StaticResources" / "RegisteredResources" / "BQAA.json"
  )


def _safe_rel_segments(rel_path):
  """Return tuple of safe relative path segments, or None if invalid."""
  if not isinstance(rel_path, str) or not rel_path:
    return None
  if (
      "\x00" in rel_path
      or "\\" in rel_path
      or ":" in rel_path
      or rel_path.startswith("/")
  ):
    return None
  parts = rel_path.split("/")
  if any(p in ("", ".", "..") for p in parts):
    return None
  return tuple(parts)


def _resolve_schema_target(pbi_root, profile):
  """Classify *pbi_root* as ('project', stems), ('subtree', None), or error."""
  abs_root = Path(os.path.abspath(pbi_root))
  detected = _detect_profiles_under_root(abs_root)
  if profile is not None:
    profiles = _resolve_profiles(profile)
    if profiles is None:
      return ("error", f"Unsupported profile: {profile!r}")
    if detected is None and _is_item_or_subtree_dir(abs_root):
      if profile == "all":
        msg = (
            f"{pbi_root}: profile 'all' requires a project root containing"
            " both ADK and BQCA profiles, not a single item or subtree"
        )
        return ("error", msg)
      item_profiles = _detect_item_profiles(abs_root)
      if len(item_profiles) > 1:
        msg = f"{pbi_root}: conflicting item profiles {sorted(item_profiles)}"
        return ("error", msg)
      if len(item_profiles) == 1:
        item_profile = next(iter(item_profiles))
        if item_profile != profile:
          msg = (
              f"{pbi_root}: item/subtree belongs to profile {item_profile!r},"
              f" expected {profile!r}"
          )
          return ("error", msg)
      return ("subtree", None)
    return ("project", tuple(_PROFILE_STEMS[p] for p in profiles))

  if detected is not None:
    profiles = _resolve_profiles(detected)
    return ("project", tuple(_PROFILE_STEMS[p] for p in profiles))
  if _is_item_or_subtree_dir(abs_root):
    item_profiles = _detect_item_profiles(abs_root)
    if len(item_profiles) > 1:
      msg = f"{pbi_root}: conflicting item profiles {sorted(item_profiles)}"
      return ("error", msg)
    return ("subtree", None)
  msg = (
      f"{pbi_root}: no Power BI project or report subtree found"
      " (SemanticModel and Report directories missing)"
  )
  return ("error", msg)


def _validate_report_entrypoints(report_dir, label_prefix, errors):
  """Verify PBIR report entry points, resources, and listed pages.

  Returns a dict mapping resolved file paths of validated declared CustomTheme
  resources to their relative paths under *report_dir*.
  """
  declared_theme_files = {}
  if not _safe_is_file(
      report_dir / "definition.pbir",
      label_prefix,
      "definition.pbir",
      errors,
  ):
    errors.append(f"{label_prefix}: missing definition.pbir")
  if not _safe_is_file(
      report_dir / "definition" / "version.json",
      label_prefix,
      "definition/version.json",
      errors,
  ):
    errors.append(f"{label_prefix}: missing definition/version.json")
  report_json = report_dir / "definition" / "report.json"
  if not _safe_is_file(
      report_json, label_prefix, "definition/report.json", errors
  ):
    errors.append(f"{label_prefix}: missing definition/report.json")
  else:
    try:
      report_obj = _read_json(report_json)
    except (OSError, ValueError):
      report_obj = None
    if isinstance(report_obj, dict):
      declared_res = []
      registered_themes = {}
      registered_theme_paths = []
      raw_pkgs = report_obj.get("resourcePackages")
      if isinstance(raw_pkgs, list):
        for pkg in raw_pkgs:
          if (
              isinstance(pkg, dict)
              and pkg.get("type") == "RegisteredResources"
              and isinstance(pkg.get("items"), list)
          ):
            for item in pkg["items"]:
              if not isinstance(item, dict):
                continue
              if "path" in item:
                declared_res.append(item.get("path"))
              if item.get("type") == "CustomTheme":
                if "path" not in item:
                  errors.append(
                      f"{label_prefix}: definition/report.json CustomTheme"
                      f" {item.get('name')!r} is missing path"
                  )
                else:
                  registered_theme_paths.append(item.get("path"))
              if (
                  item.get("type") == "CustomTheme"
                  and isinstance(item.get("name"), str)
                  and item.get("name")
              ):
                tname = item["name"]
                if tname in registered_themes:
                  errors.append(
                      f"{label_prefix}: definition/report.json has duplicate"
                      f" CustomTheme name {tname!r}"
                  )
                else:
                  registered_themes[tname] = []
                if "path" in item:
                  registered_themes[tname].append(item.get("path"))
      report_resolved = _safe_resolve(report_dir)
      reg_root = (
          report_resolved / "StaticResources" / "RegisteredResources"
          if report_resolved is not None
          else None
      )
      valid_res_by_parts = {}
      seen_res = set()
      for rel_res in declared_res:
        parts = _safe_rel_segments(rel_res)
        if parts is None:
          errors.append(
              f"{label_prefix}: definition/report.json has invalid resource"
              f" path {rel_res!r}"
          )
          continue
        if parts in seen_res:
          continue
        seen_res.add(parts)
        res_file = report_dir.joinpath(
            "StaticResources", "RegisteredResources", *parts
        )
        try:
          res_exists = res_file.is_file()
          res_resolved = res_file.resolve() if res_exists else None
          in_bounds = (
              res_resolved is not None
              and reg_root is not None
              and res_resolved.is_relative_to(reg_root)
          )
        except (OSError, ValueError, RuntimeError) as exc:
          errors.append(
              f"{label_prefix}: invalid resource path"
              f" StaticResources/RegisteredResources/{rel_res} ({exc})"
          )
          continue
        if not res_exists:
          errors.append(
              f"{label_prefix}: missing declared resource"
              f" StaticResources/RegisteredResources/{rel_res}"
          )
        elif not in_bounds:
          errors.append(
              f"{label_prefix}: declared resource escapes"
              f" StaticResources/RegisteredResources: {rel_res!r}"
          )
        else:
          valid_res_by_parts[parts] = (
              res_resolved,
              f"StaticResources/RegisteredResources/{rel_res}",
          )
      for theme_rel in registered_theme_paths:
        theme_parts = _safe_rel_segments(theme_rel)
        if theme_parts is not None and theme_parts in valid_res_by_parts:
          resolved_path, rel_label = valid_res_by_parts[theme_parts]
          declared_theme_files[resolved_path] = rel_label

      theme_coll = report_obj.get("themeCollection")
      custom_theme = (
          theme_coll.get("customTheme")
          if isinstance(theme_coll, dict)
          else None
      )
      if (
          isinstance(custom_theme, dict)
          and custom_theme.get("type") == "RegisteredResources"
      ):
        theme_name = custom_theme.get("name")
        if (
            not isinstance(theme_name, str)
            or not theme_name
            or theme_name not in registered_themes
        ):
          errors.append(
              f"{label_prefix}: definition/report.json customTheme name"
              f" {theme_name!r} is not a registered CustomTheme resource"
          )

  pages_json = report_dir / "definition" / "pages" / "pages.json"
  if not _safe_is_file(
      pages_json,
      label_prefix,
      "definition/pages/pages.json",
      errors,
  ):
    errors.append(f"{label_prefix}: missing definition/pages/pages.json")
    return declared_theme_files
  try:
    pages_obj = _read_json(pages_json)
  except (OSError, ValueError):
    return declared_theme_files
  if not isinstance(pages_obj, dict):
    return declared_theme_files
  page_order = pages_obj.get("pageOrder")
  if not isinstance(page_order, list) or not page_order:
    errors.append(
        f"{label_prefix}: definition/pages/pages.json missing non-empty"
        " pageOrder"
    )
    return declared_theme_files
  for pid in page_order:
    if (
        not isinstance(pid, str)
        or not pid
        or "\x00" in pid
        or "/" in pid
        or "\\" in pid
        or ":" in pid
        or pid in (".", "..")
    ):
      errors.append(
          f"{label_prefix}: definition/pages/pages.json has invalid page id"
          f" {pid!r}"
      )
      continue
    page_file = report_dir / "definition" / "pages" / pid / "page.json"
    try:
      page_exists = page_file.is_file()
    except OSError as exc:
      errors.append(
          f"{label_prefix}: invalid page path"
          f" definition/pages/{pid}/page.json ({exc})"
      )
      continue
    if not page_exists:
      errors.append(
          f"{label_prefix}: missing listed page"
          f" definition/pages/{pid}/page.json"
      )
  return declared_theme_files


def _validate_theme_file(
    theme_path, label, hex_re, required_theme_keys, errors
):
  """Validate a custom theme JSON file structurally."""
  theme = _read_json_dict(theme_path, label, errors)
  if theme is None:
    return
  for key in required_theme_keys:
    if key not in theme:
      errors.append(f"{label}: Theme missing key: {key}")
  if "dataColors" in theme:
    colors = theme["dataColors"]
    if not isinstance(colors, list):
      errors.append(f"{label}: Theme dataColors must be a list")
    else:
      for c in colors:
        if not isinstance(c, str) or not hex_re.match(c):
          errors.append(f"{label}: Theme dataColors: invalid hex {c!r}")


def _validate_schema_obj(obj, label, rel_name, schema_by_url, registry, errors):
  """Validate a parsed JSON object against its pinned $schema."""
  schema_url = obj.get("$schema", "")
  if not isinstance(schema_url, str):
    errors.append(
        f"{label}: $schema must be a string, got {type(schema_url).__name__}"
    )
    return
  if not schema_url and rel_name == "version.json":
    schema_url = SCHEMA_URL_PREFIX + (
        "fabric/item/report/definition/versionMetadata/1.0.0"
    )
  if schema_url not in schema_by_url:
    errors.append(f"{label}: $schema '{schema_url}' not in pinned lock")
    return
  _lock_path, schema = schema_by_url[schema_url]
  file_errors = _validate_file_against_schema(obj, schema, registry)
  for e in file_errors:
    errors.append(f"{label}: {e.message}")


def _validate_schemas_resolved(schemas_dir, pbi_root, mode, target):
  """Run schema validation for a resolved ('project' | 'subtree') target."""
  if mode == "error":
    return [target]

  abs_root = Path(os.path.abspath(pbi_root))
  lock = _load_lock()
  schemas_path = Path(schemas_dir)
  errors = []

  # Build a mapping from $schema URL to local schema file.
  # Register each schema under multiple URL forms to handle the
  # $id vs $ref naming mismatch (schema.embedded.json vs
  # schema-embedded.json) in Microsoft's schema files.
  schema_by_url = {}
  for entry in lock["files"]:
    local_file = schemas_path / entry["path"]
    if not local_file.is_file():
      errors.append(f"Schema file missing: {entry['path']}")
      continue
    schema = _read_json(local_file)
    # Register under the schema's own $id.
    schema_id = schema.get("$id", "")
    if schema_id:
      schema_by_url[schema_id] = (entry["path"], schema)
    # Register under the path-based URL (with extension).
    path_url = SCHEMA_URL_PREFIX + entry["path"]
    schema_by_url[path_url] = (entry["path"], schema)
    # Register under the canonical URL (without suffix).
    canonical = SCHEMA_URL_PREFIX + entry["path"].replace(
        "/schema.json", ""
    ).replace("/schema-embedded.json", "")
    schema_by_url[canonical] = (entry["path"], schema)

  if errors:
    return errors
  registry = _build_registry(schemas_dir)
  hex_re = re.compile(r"^#[0-9A-Fa-f]{6}$")
  required_theme_keys = [
      "name",
      "dataColors",
      "foreground",
      "background",
      "tableAccent",
  ]

  if mode == "subtree":
    if not abs_root.is_dir():
      errors.append(f"{pbi_root}: directory missing")
      return errors
    names_low = _path_names_lower(abs_root)
    has_report_suffix = any(n.endswith(".report") for n in names_low)
    has_model_suffix = any(n.endswith(".semanticmodel") for n in names_low)
    has_pbir = _safe_is_file(
        abs_root / "definition.pbir", abs_root.name, "definition.pbir", errors
    )
    has_pbism = _safe_is_file(
        abs_root / "definition.pbism", abs_root.name, "definition.pbism", errors
    )
    is_report_item = has_report_suffix or has_pbir
    is_model_item = has_model_suffix or has_pbism
    declared_themes = {}
    if is_report_item and is_model_item:
      errors.append(
          f"{abs_root.name}: conflicting PBIP item markers"
          " (.Report/definition.pbir and .SemanticModel/definition.pbism)"
      )
    elif is_report_item:
      declared_themes = _validate_report_entrypoints(
          abs_root, abs_root.name, errors
      )
    elif is_model_item:
      if not has_pbism:
        errors.append(f"{abs_root.name}: missing definition.pbism")
    checked = 0
    validated_themes = set()
    for rel, full in _iter_json_paths(abs_root):
      if rel.name == "pbir_schemas.lock.json":
        continue
      full_resolved = _safe_resolve(full)
      if not _resource_path_is_contained(full):
        errors.append(
            f"{rel}: resource escapes StaticResources/RegisteredResources"
        )
        continue
      is_resource = _registered_resources_root(full) is not None
      if (rel.name == "BQAA.json" and is_resource) or (
          is_resource
          and full_resolved is not None
          and full_resolved in declared_themes
      ):
        checked += 1
        if full_resolved is not None:
          validated_themes.add(full_resolved)
        _validate_theme_file(
            full, f"{abs_root.name}/{rel}", hex_re, required_theme_keys, errors
        )
        continue
      checked += 1
      obj = _read_json_dict(full, str(rel), errors)
      if obj is None:
        continue
      _validate_schema_obj(
          obj, str(rel), rel.name, schema_by_url, registry, errors
      )
    for theme_path, theme_rel in sorted(declared_themes.items()):
      if theme_path not in validated_themes:
        checked += 1
        _validate_theme_file(
            theme_path,
            f"{abs_root.name}/{theme_rel}",
            hex_re,
            required_theme_keys,
            errors,
        )
    if checked == 0:
      errors.append(
          f"{pbi_root}: no Power BI JSON or theme files found to validate"
      )
    return errors

  for stem in target:
    stem_root = _resolve_project_root(abs_root, stem)
    model_dir = stem_root / f"{stem}.SemanticModel"
    report_dir = stem_root / f"{stem}.Report"

    # Validate .pbip file at the project root.
    pbip_name = f"{stem}.pbip"
    pbip_path = stem_root / pbip_name
    if not _safe_is_file(pbip_path, pbip_name, pbip_name, errors):
      errors.append(f"{pbip_name}: file missing under {stem_root}")
    else:
      obj = _read_json_dict(pbip_path, pbip_name, errors)
      if obj is not None:
        schema_url = obj.get("$schema", "")
        if not isinstance(schema_url, str):
          errors.append(
              f"{pbip_name}: $schema must be a string, got"
              f" {type(schema_url).__name__}"
          )
        elif not schema_url:
          errors.append(f"{pbip_name}: missing $schema")
        else:
          _validate_schema_obj(
              obj, pbip_name, pbip_name, schema_by_url, registry, errors
          )

    # Validate all JSON files under both item folders (includes
    # .platform, definition.pbir, definition.pbism, report.json,
    # version.json, pages.json, page.json, visual.json).
    declared_themes = {}
    expected_profile = next(
        profile
        for profile, profile_stem in _PROFILE_STEMS.items()
        if profile_stem == stem
    )
    for folder, is_report in ((model_dir, False), (report_dir, True)):
      if not folder.is_dir():
        errors.append(f"{folder.name}: directory missing under {stem_root}")
        continue
      item_profiles = _detect_item_profiles(folder)
      if len(item_profiles) > 1:
        errors.append(
            f"{folder.name}: conflicting item profiles"
            f" {sorted(item_profiles)}"
        )
      elif item_profiles and expected_profile not in item_profiles:
        errors.append(
            f"{folder.name}: item belongs to profile"
            f" {next(iter(item_profiles))!r}, expected {expected_profile!r}"
        )
      if is_report:
        if _safe_is_file(
            folder / "definition.pbism", folder.name, "definition.pbism", errors
        ):
          errors.append(
              f"{folder.name}: conflicting PBIP item markers"
              " (.Report/definition.pbir and .SemanticModel/definition.pbism)"
          )
        declared_themes = _validate_report_entrypoints(
            folder, folder.name, errors
        )
      else:
        if _safe_is_file(
            folder / "definition.pbir", folder.name, "definition.pbir", errors
        ):
          errors.append(
              f"{folder.name}: conflicting PBIP item markers"
              " (.Report/definition.pbir and .SemanticModel/definition.pbism)"
          )
        if not _safe_is_file(
            folder / "definition.pbism", folder.name, "definition.pbism", errors
        ):
          errors.append(f"{folder.name}: missing definition.pbism")
      folder_checked = 0
      for rel, full in _iter_json_paths(folder):
        full_resolved = _safe_resolve(full)
        if not _resource_path_is_contained(full):
          errors.append(
              f"{folder.name}/{rel}: resource escapes"
              " StaticResources/RegisteredResources"
          )
          continue
        is_resource = _registered_resources_root(full) is not None
        if (
            rel.name == "pbir_schemas.lock.json"
            or (rel.name == "BQAA.json" and is_resource)
            or (
                is_resource
                and full_resolved is not None
                and full_resolved in declared_themes
            )
        ):
          continue
        folder_checked += 1
        label = f"{folder.name}/{rel}"
        obj = _read_json_dict(full, label, errors)
        if obj is None:
          continue
        _validate_schema_obj(
            obj, label, rel.name, schema_by_url, registry, errors
        )
      if folder_checked == 0:
        errors.append(f"{folder.name}: no JSON files found under {folder}")

    # Theme JSON gets structural checks only.
    theme_entries = sorted(declared_themes.items())
    default_theme = (
        report_dir / "StaticResources" / "RegisteredResources" / "BQAA.json"
    )
    default_rel = "StaticResources/RegisteredResources/BQAA.json"
    try:
      default_exists = default_theme.is_file()
    except OSError as exc:
      errors.append(
          f"{report_dir.name}: invalid theme path {default_rel} ({exc})"
      )
      default_exists = False
    if default_exists:
      default_resolved = _safe_resolve(default_theme)
      if not _resource_path_is_contained(default_theme):
        errors.append(
            f"{report_dir.name}/{default_rel}: resource escapes"
            " StaticResources/RegisteredResources"
        )
      elif default_resolved is None or default_resolved not in declared_themes:
        theme_entries.append((default_theme, default_rel))
    for theme_path, theme_rel in theme_entries:
      _validate_theme_file(
          theme_path,
          f"{report_dir.name}/{theme_rel}",
          hex_re,
          required_theme_keys,
          errors,
      )

  return errors


def validate_schemas(schemas_dir, power_bi_root=None, *, profile="adk"):
  """Validate every generated JSON file against its declared $schema."""
  if profile is None:
    return ["Unsupported profile: None"]
  pbi_root = Path(power_bi_root) if power_bi_root is not None else POWER_BI_ROOT
  mode, target = _resolve_schema_target(pbi_root, profile)
  return _validate_schemas_resolved(schemas_dir, pbi_root, mode, target)


def validate_json_schemas(
    power_bi_root_or_schemas_dir, schemas_dir=None, *, profile=None
):
  """Validate JSON schemas under a root directory (or with schemas_dir only)."""
  if schemas_dir is None:
    return validate_schemas(
        power_bi_root_or_schemas_dir,
        profile="adk" if profile is None else profile,
    )
  root = Path(power_bi_root_or_schemas_dir)
  mode, target = _resolve_schema_target(root, profile)
  return _validate_schemas_resolved(schemas_dir, root, mode, target)


# ---------------------------------------------------------------------------
# TMDL lint (§7.3)
# ---------------------------------------------------------------------------


_TMDL_COLUMN_DECL_RE = re.compile(r"^\tcolumn\s+(.+?)\s*$")
_TMDL_COLUMN_PROP_RE = re.compile(r"^\t\t(dataType|sourceColumn):\s*(.+?)\s*$")
_TMDL_MEASURE_DECL_RE = re.compile(
    r"^\tmeasure\s+('(?:[^']|'')+'|[^\s=']+)\s*=\s*(.*?)\s*$"
)
_TMDL_ANNOTATION_RE = re.compile(r"^\t\tannotation\s+(\S+)\s*=\s*(.*?)\s*$")
_TMDL_FORMAT_STRING_RE = re.compile(r"^\t\tformatString:\s*(.*?)\s*$")
_TMDL_REL_DECL_RE = re.compile(r"^relationship\s+(\S+)\s*$")
_TMDL_REL_PROP_RE = re.compile(r"^\t([^\s:]+)\s*:\s*(.*?)\s*$")
# A line indented by exactly one tab starts the next table-level object.
_TMDL_OBJECT_LINE_RE = re.compile(r"^\t\S")
# An M text literal: double quotes, with "" as the escaped quote.
_M_STRING_LITERAL_RE = re.compile(r'"((?:[^"]|"")*)"')
_M_LIST_TOKEN_RE = re.compile(r'\s*(?:(,)|(\})|"((?:[^"]|"")*)")')
_DISTINCT_COUNT_COL_RE = re.compile(
    r"DISTINCTCOUNTNOBLANK\(\s*'events_v1'\[(trace_id|session_id|user_id|invocation_id)\]\s*\)"
)


def _strip_sql_comments(sql):
  """Strip /* ... */ and -- ... SQL comments."""
  without_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
  return re.sub(r"--[^\r\n]*", " ", without_block)


def _oracle_final_limit(sql):
  """Return the integer value of the final LIMIT clause in *sql*, or None."""
  limits = re.findall(
      r"\bLIMIT\s+(\d+)\b", _strip_sql_comments(sql), flags=re.IGNORECASE
  )
  return int(limits[-1]) if limits else None


def _resolve_tmdl_measure_distinct_columns(declared):
  """Map each measure name to its distinct-count column (direct or transitive)."""
  resolved = {}
  for name, info in declared.items():
    dax = info.get("dax", "")
    match = _DISTINCT_COUNT_COL_RE.search(dax)
    if match:
      resolved[name] = match.group(1)
  changed = True
  while changed:
    changed = False
    for name, info in declared.items():
      if name in resolved:
        continue
      dax = info.get("dax", "")
      ref_cols = {
          resolved[ref]
          for ref in re.findall(r"\[([^\[\]]+)\]", dax)
          if ref in resolved
      }
      if len(ref_cols) == 1:
        resolved[name] = next(iter(ref_cols))
        changed = True
  return resolved


def _tmdl_unquote(name):
  """Strip the optional single quotes around a TMDL object name."""
  if len(name) >= 2 and name[0] == "'" and name[-1] == "'":
    return name[1:-1].replace("''", "'")
  return name


def _is_tmdl_doc_line(raw):
  """Whether *raw* is a `///` documentation line (never a declaration)."""
  return raw.lstrip("\t").startswith("///")


def _parse_tmdl_columns(text, label):
  """Parse the real `column` blocks of a TMDL table file.

  `///` documentation lines are skipped, so a comment that merely describes a
  column can neither satisfy nor mask the actual declaration.  Returns
  `(columns, errors)`; each column is a dict with `name`, `line` and the
  `dataType` / `sourceColumn` properties found in its block.
  """
  columns = []
  errors = []
  current = None
  for lineno, raw in enumerate(text.splitlines(), 1):
    if _is_tmdl_doc_line(raw):
      continue
    decl = _TMDL_COLUMN_DECL_RE.match(raw)
    if decl:
      current = {"name": _tmdl_unquote(decl.group(1)), "line": lineno}
      columns.append(current)
    elif _TMDL_OBJECT_LINE_RE.match(raw):
      current = None
    elif current is not None:
      prop = _TMDL_COLUMN_PROP_RE.match(raw)
      if prop:
        key, value = prop.group(1), _tmdl_unquote(prop.group(2))
        if key in current:
          errors.append(
              f"{label}:{lineno}: duplicate {key} on column {current['name']!r}"
          )
        else:
          current[key] = value
  return columns, errors


def _parse_tmdl_measures(text):
  """Parse the real `measure` declarations of a TMDL table file.

  Returns a list of `{"name", "line", "dax", "format_strings", "annotations"}`
  dicts; `format_strings` lists every `formatString` value in the measure block
  and `annotations` maps an annotation name to the list of values declared in
  the measure block.
  """
  measures = []
  current = None
  for lineno, raw in enumerate(text.splitlines(), 1):
    if _is_tmdl_doc_line(raw):
      continue
    decl = _TMDL_MEASURE_DECL_RE.match(raw)
    if decl:
      current = {
          "name": _tmdl_unquote(decl.group(1)),
          "line": lineno,
          "dax": decl.group(2),
          "format_strings": [],
          "annotations": {},
      }
      measures.append(current)
    elif _TMDL_OBJECT_LINE_RE.match(raw):
      current = None
    elif current is not None:
      ann = _TMDL_ANNOTATION_RE.match(raw)
      fmt = _TMDL_FORMAT_STRING_RE.match(raw)
      if ann:
        current["annotations"].setdefault(ann.group(1), []).append(ann.group(2))
      elif fmt:
        current["format_strings"].append(fmt.group(1))
  return measures


def _m_string_list(text, start):
  """Parse the string literals of an M list, just after its opening brace.

  Returns `(literals, error)`; the literals are unescaped (`""` -> `"`) and
  `error` is None only when the list holds nothing but string literals.
  """
  literals = []
  pos = start
  while True:
    token = _M_LIST_TOKEN_RE.match(text, pos)
    if token is None:
      return literals, f"unexpected token near {text[pos:pos + 30]!r}"
    pos = token.end()
    if token.group(2):
      return literals, None
    if token.group(3) is not None:
      literals.append(token.group(3).replace('""', '"'))


def _check_events_columns(events_text):
  """Check the real column declarations of events_v1.tmdl (29 columns)."""
  columns, errors = _parse_tmdl_columns(events_text, "events_v1.tmdl")
  seen = set()
  for col in columns:
    if col["name"] in seen:
      errors.append(
          f"events_v1.tmdl:{col['line']}: duplicate column {col['name']!r}"
      )
    seen.add(col["name"])
  for name in EVENTS_COLUMNS:
    if name not in seen:
      errors.append(f"events_v1.tmdl: missing column '{name}'")
  for col in columns:
    name, line = col["name"], col["line"]
    expected_type = EVENTS_COLUMN_TYPES.get(name)
    if expected_type is None:
      errors.append(f"events_v1.tmdl:{line}: unexpected column '{name}'")
      continue
    source = col.get("sourceColumn")
    if source != name:
      errors.append(
          f"events_v1.tmdl:{line}: column '{name}' has sourceColumn "
          f"{source!r}, expected '{name}'"
      )
    dtype = col.get("dataType")
    if dtype not in VALID_DATA_TYPES:
      errors.append(
          f"events_v1.tmdl:{line}: column '{name}' has invalid "
          f"dataType {dtype!r}"
      )
    elif dtype != expected_type:
      errors.append(
          f"events_v1.tmdl:{line}: column '{name}' has dataType "
          f"'{dtype}', expected '{expected_type}'"
      )
  return errors


def _check_events_measures(events_text):
  """Check the real measure declarations of events_v1.tmdl (50 measures)."""
  errors = []
  parsed = _parse_tmdl_measures(events_text)
  declared = [m["name"] for m in parsed]
  counts = {}
  for name in declared:
    counts[name] = counts.get(name, 0) + 1
  for measure in MEASURE_NAMES:
    if measure not in counts:
      errors.append(f"events_v1.tmdl: missing measure '{measure}'")
  for name, count in counts.items():
    if name not in MEASURE_NAMES:
      errors.append(f"events_v1.tmdl: unexpected measure '{name}'")
    elif count > 1:
      errors.append(f"events_v1.tmdl: duplicate measure '{name}'")
  if len(declared) != len(MEASURE_NAMES):
    errors.append(
        f"events_v1.tmdl: expected {len(MEASURE_NAMES)} measures, "
        f"found {len(declared)}"
    )
  errors.extend(_check_measure_format_strings(parsed))
  return errors


def _check_measure_format_strings(parsed_measures):
  """Pin each measure's TMDL formatString to its live comparison type.

  Exact counts and token sums must format as `#,0`; only the pinned
  FLOAT_COMPARISON_MEASURES may use a fractional or percentage format.
  """
  errors = []
  for measure in parsed_measures:
    name = measure["name"]
    if name not in MEASURE_NAMES:
      continue
    formats = measure.get("format_strings", [])
    where = f"events_v1.tmdl:{measure['line']}: measure '{name}'"
    if len(formats) != 1:
      errors.append(
          f"{where} must declare exactly one formatString, found {formats}"
      )
    elif name in FLOAT_COMPARISON_MEASURES:
      if formats[0] not in FLOAT_MEASURE_FORMATS:
        errors.append(
            f"{where} is compared as a float and must use one of "
            f"{sorted(FLOAT_MEASURE_FORMATS)}, found {formats[0]!r}"
        )
    elif formats[0] != INT_MEASURE_FORMAT:
      errors.append(
          f"{where} is an exact count or sum and must use formatString "
          f"{INT_MEASURE_FORMAT!r}, found {formats[0]!r}"
      )
  return errors


def _check_oracle_refs(events_text, looker_root):
  """Every oracle query cited by a measure description must exist."""
  errors = []
  for raw in events_text.splitlines():
    if not _is_tmdl_doc_line(raw):
      continue
    for ref in re.findall(r"oracle/queries/(\S+\.sql)", raw):
      if not (looker_root / "oracle" / "queries" / ref).exists():
        errors.append(
            f"events_v1.tmdl: references non-existent oracle file '{ref}'"
        )
  return errors


def _check_events_sql(expr_text):
  """I8: no ';', '\"' or unescaped '#(' in the SQL built by expressions.tmdl.

  The SQL is assembled from the string literals of `EventsSelectLines` and
  `EventsSql`; every one of those literals is scanned (after undoing the M
  `""` escape), not just a single quoted assignment.
  """
  errors = []
  sources = []
  select = re.search(r"\bEventsSelectLines\s*=\s*\{", expr_text)
  if select is None:
    errors.append("expressions.tmdl: EventsSelectLines list not found")
  else:
    literals, problem = _m_string_list(expr_text, select.end())
    if problem:
      errors.append(
          "expressions.tmdl: EventsSelectLines is not a plain list of "
          f"string literals ({problem})"
      )
    for index, literal in enumerate(literals, 1):
      sources.append((f"EventsSelectLines literal {index}", literal))
  for expr_name in ("EventsSql", "AnchorSql", "FallbackAnchor"):
    sql_expr = re.search(
        rf"(?m)^[ \t]*{re.escape(expr_name)}\s*=\s*(.*)$", expr_text
    )
    if sql_expr is None:
      errors.append(f"expressions.tmdl: {expr_name} expression not found")
    else:
      for index, match in enumerate(
          _M_STRING_LITERAL_RE.finditer(sql_expr.group(1)), 1
      ):
        literal = match.group(1).replace('""', '"')
        # "#(lf)" is the line separator handed to Text.Combine, not SQL text.
        if literal != "#(lf)":
          sources.append((f"{expr_name} literal {index}", literal))
  for label, literal in sources:
    if ";" in literal:
      errors.append(f"expressions.tmdl: {label} contains ';'")
    if '"' in literal:
      errors.append(f"expressions.tmdl: {label} contains a double quote")
    # "#(#)(" spells a literal "#(" in M; any other "#(" starts an escape.
    if "#(" in literal.replace("#(#)(", ""):
      errors.append(f"expressions.tmdl: {label} contains unescaped '#('")
  return errors


def validate_tmdl(power_bi_root=None, looker_root=None):
  """Run custom TMDL lint checks."""
  errors = []
  looker = Path(looker_root) if looker_root is not None else LOOKER_ROOT
  if power_bi_root is None:
    model_dir = MODEL_DIR / "definition"
  else:
    p = Path(power_bi_root)
    if (p / "BQAA_Agent_Analytics.SemanticModel" / "definition").exists():
      model_dir = p / "BQAA_Agent_Analytics.SemanticModel" / "definition"
    elif (p / "definition").exists():
      model_dir = p / "definition"
    else:
      model_dir = p
  if not model_dir.exists():
    return [f"Model definition directory missing: {model_dir}"]

  # Collect all TMDL files.
  tmdl_files = {}
  for rel, text in _iter_tmdl_files(model_dir):
    tmdl_files[str(rel)] = text

  # Check database.tmdl, model.tmdl and expressions.tmdl exist.
  for required in ("database.tmdl", "model.tmdl", "expressions.tmdl"):
    if required not in tmdl_files:
      errors.append(f"Missing {required}")

  # Tabs-only indentation, no mixed tabs/spaces, no pure-space indentation.
  for rel, text in tmdl_files.items():
    lines = text.splitlines()
    for i, line in enumerate(lines, 1):
      if line.startswith(" "):
        errors.append(f"{rel}:{i}: space indentation (tabs only)")
      if "\t" in line:
        stripped = line.lstrip("\t")
        leading = line[: len(line) - len(stripped)]
        if " " in leading:
          errors.append(f"{rel}:{i}: mixed tabs and spaces in indentation")

  # Check ref table ↔ tables/*.tmdl 1:1.
  model_text = tmdl_files.get("model.tmdl", "")
  ref_tables = set(re.findall(r"ref table (\S+)", model_text))
  table_files = set()
  tables_dir = model_dir / "tables"
  if tables_dir.exists():
    for f in tables_dir.glob("*.tmdl"):
      table_files.add(f.stem)
  if ref_tables != table_files:
    if ref_tables - table_files:
      errors.append(f"ref tables without files: {ref_tables - table_files}")
    if table_files - ref_tables:
      errors.append(f"table files without ref: {table_files - ref_tables}")

  # Validate events_v1.tmdl columns and measures from the real declarations.
  events_path = tables_dir / "events_v1.tmdl"
  expr_text = tmdl_files.get("expressions.tmdl", "")
  if not events_path.exists():
    errors.append("Missing tables/events_v1.tmdl")
  else:
    events_text = _read_text(events_path)
    errors.extend(_check_events_columns(events_text))
    # No DISTINCTCOUNT( (only DISTINCTCOUNTNOBLANK).
    if "DISTINCTCOUNT(" in events_text:
      errors.append(
          "events_v1.tmdl: found DISTINCTCOUNT( — use DISTINCTCOUNTNOBLANK"
      )
    errors.extend(_check_events_measures(events_text))
    errors.extend(_check_oracle_refs(events_text, looker))
  # I8: the SQL that expressions.tmdl assembles must stay free of ; " and #(.
  if expr_text:
    errors.extend(_check_events_sql(expr_text))

  # I3: raw parameter names only in validator lines.
  raw_params = [
      "BQAA_ProjectId",
      "BQAA_DatasetId",
      "BQAA_TableId",
      "BQAA_BillingProjectId",
      "BQAA_WindowEndDate",
      "BQAA_LookbackDays",
      "BQAA_UseStorageApi",
  ]
  for param in raw_params:
    # Find all occurrences of the raw param name.
    for m in re.finditer(re.escape(param), expr_text):
      line_start = expr_text.rfind("\n", 0, m.start()) + 1
      line_end = expr_text.find("\n", m.end())
      if line_end == -1:
        line_end = len(expr_text)
      line = expr_text[line_start:line_end]
      # Raw param should only appear in Is*/Reject/validation lines.
      if not re.search(r"(Is[A-Z]|Reject|IsParameterQuery|meta\s*\[)", line):
        errors.append(
            f"expressions.tmdl: raw parameter '{param}' used "
            f"outside validator line: {line.strip()}"
        )

  # Lineage tags are UUID-shaped and unique.
  uuid_re = re.compile(
      r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
      re.IGNORECASE,
  )
  uuids = set()
  for rel, text in tmdl_files.items():
    for m in uuid_re.finditer(text):
      uid = m.group(0).lower()
      if uid in uuids:
        errors.append(f"{rel}: duplicate lineage tag {uid}")
      uuids.add(uid)

  return errors


# ---------------------------------------------------------------------------
# Parity (§7.4)
# ---------------------------------------------------------------------------


def _projection_measure(projection):
  """Return the measure a visual projection is bound to ('' if none)."""
  if not isinstance(projection, dict):
    return ""
  return (
      projection.get("field", {}).get("Measure", {}).get("Property")
      or projection.get("nativeQueryRef", "")
      or ""
  )


def _check_measure_oracle_binding(
    events_text, measure_queries, measure_columns, looker_root
):
  """Check each measure against the live oracle SQL it cites.

  `measure_queries` / `measure_columns` come from semantic_model.yaml.  Every
  generated measure must (a) name its `oracle_column` as an `AS <column>`
  output alias of a cited query, and (b) carry the `bqaa_oracle_sha256`
  annotation that matches the SQL on disk, so an oracle edited after the
  model was generated is reported until the model is regenerated.
  """
  errors = []
  common = _pbip_common()
  declared = {m["name"]: m for m in _parse_tmdl_measures(events_text)}
  measure_distinct_cols = _resolve_tmdl_measure_distinct_columns(declared)
  for name, queries in measure_queries.items():
    block = declared.get(name)
    if block is None:
      continue  # reported by validate_tmdl as a missing measure
    texts = {}
    for query in queries:
      query_path = looker_root / query
      if not query_path.is_file():
        errors.append(f"Measure '{name}' cites missing oracle query '{query}'")
      else:
        texts[query] = _read_text(query_path)
    if len(texts) != len(queries):
      continue
    ocol = measure_columns.get(name, "")
    if ocol and not any(
        common.has_output_alias(sql, ocol) for sql in texts.values()
    ):
      errors.append(
          f"Measure '{name}' oracle_column '{ocol}' is not an output alias of "
          f"any cited oracle query"
      )
    distinct_col = measure_distinct_cols.get(name)
    if distinct_col is not None:
      col_pat = re.compile(
          rf"COUNT\s*\(\s*DISTINCT\b[^)]*\b{re.escape(distinct_col)}\b",
          re.IGNORECASE,
      )
      for query, sql in texts.items():
        if not col_pat.search(_strip_sql_comments(sql)):
          errors.append(
              f"Measure '{name}' counts distinct '{distinct_col}', but cited "
              f"oracle query '{query}' does not contain "
              f"COUNT(DISTINCT ... {distinct_col})"
          )
    digests = block["annotations"].get("bqaa_oracle_sha256", [])
    expected = common.oracle_digest(texts, queries)
    if len(digests) != 1:
      errors.append(
          f"events_v1.tmdl: measure '{name}' must carry exactly one "
          f"bqaa_oracle_sha256 annotation, found {len(digests)}"
      )
    elif digests[0] != expected:
      errors.append(
          f"events_v1.tmdl: measure '{name}' oracle digest {digests[0]} != "
          f"{expected} for the cited oracle SQL (regenerate with "
          "generate_pbip.py --write)"
      )
  return errors


def _check_oracle_lock(pbi_root, looker_root):
  """Compare the cited oracle SQL with the reviewed lock (spec/oracle_lock.json).

  Unlike the per-measure digest annotation, which every regeneration refreshes,
  the lock only moves when a person runs `generate_pbip.py --write
  --accept-oracle-changes`, so an edited oracle query is reported here until
  the DAX measures that cite it have been reconciled.
  """
  common = _pbip_common()
  try:
    contracts = common.load_contracts(looker_root=looker_root)
    model_spec = common.load_spec("semantic_model.yaml", power_bi_root=pbi_root)
    return common.oracle_lock_problems(pbi_root, contracts, model_spec)
  except (OSError, ValueError, KeyError) as exc:
    return [f"oracle lock could not be evaluated: {exc}"]


def _literal_value(prop):
  """Return the Literal Value of a formatting property, or None."""
  if not isinstance(prop, dict):
    return None
  return prop.get("expr", {}).get("Literal", {}).get("Value")


def _visual_link_properties(vobj):
  """Return the properties of a visual's first visualLink, or {}."""
  links = (
      vobj.get("visual", {})
      .get("visualContainerObjects", {})
      .get("visualLink", [])
  )
  if links and isinstance(links[0], dict):
    return links[0].get("properties", {})
  return {}


def _button_label(vobj):
  """Return the label literal of an actionButton's default state, or None."""
  for entry in vobj.get("visual", {}).get("objects", {}).get("text", []):
    if isinstance(entry, dict) and entry.get("selector") == {"id": "default"}:
      return _literal_value(entry.get("properties", {}).get("text"))
  return None


def _missing_report_file(report_dir, path, unchecked):
  """Report a missing report file instead of skipping the check it feeds."""
  rel = path.relative_to(report_dir).as_posix()
  return f"Missing {rel}: cannot check {unchecked}"


def _check_ux_controls(report_dir):
  """Check the pages, header buttons, drill-through page and theme reference.

  The report has the 8 PAGES in tab order, then the drill-through page, which
  is hidden in view mode and is the only drill-through target, on exactly
  DRILLTHROUGH_FIELDS (README D12): Clear all slicers does not clear
  drill-through filters, so they must not land on a page that users open from
  the tabs.  Each of its page filters is bound to a drill-through parameter,
  the parameter names are unique, and its display name is the Drill through
  entry that the user manual names.  Every report page carries a Reset filters
  button that clears all slicers (README D17); the drill-through page carries
  Back instead; each button shows its label.  The custom theme must name a
  registered CustomTheme resource, otherwise Power BI cannot resolve it and
  draws the default palette.  A missing pages.json, page.json or report.json
  is an error: these checks cannot pass on a file they did not read.
  """
  errors = []
  pages_dir = report_dir / "definition" / "pages"
  expected_pages = [name for name, _ in PAGES] + [DRILLTHROUGH_PAGE]
  page_names = sorted(p.name for p in pages_dir.iterdir() if p.is_dir())
  if page_names != sorted(expected_pages):
    errors.append(f"Report pages {page_names} != {sorted(expected_pages)}")
  pages_json_path = pages_dir / "pages.json"
  if pages_json_path.exists():
    page_order = _read_json(pages_json_path).get("pageOrder")
    if page_order != expected_pages:
      errors.append(f"pages.json: pageOrder {page_order} != {expected_pages}")
  else:
    errors.append(
        _missing_report_file(report_dir, pages_json_path, "the page order")
    )
  for page_dir in sorted(p for p in pages_dir.iterdir() if p.is_dir()):
    page = page_dir.name
    if page == DRILLTHROUGH_PAGE:
      expected_actions = {DRILLTHROUGH_BACK_ID: "'Back'"}
    else:
      expected_actions = {RESET_FILTERS_ID: "'ClearAllSlicers'"}
    for button_id in HEADER_BUTTON_IDS:
      path = page_dir / "visuals" / button_id / "visual.json"
      if button_id not in expected_actions:
        if path.exists():
          errors.append(
              f"Page '{page}': unexpected header button '{button_id}'"
          )
        continue
      if not path.exists():
        errors.append(f"Page '{page}': missing header button '{button_id}'")
        continue
      vobj = _read_json(path)
      action = _literal_value(_visual_link_properties(vobj).get("type"))
      visual_type = vobj.get("visual", {}).get("visualType")
      if visual_type != "actionButton" or action != expected_actions[button_id]:
        errors.append(
            f"Page '{page}': header button '{button_id}' must be an "
            f"actionButton with action {expected_actions[button_id]}, got "
            f"{visual_type!r} with {action!r}"
        )
      label = HEADER_BUTTON_LABELS[button_id]
      actual_label = _button_label(vobj)
      if actual_label != "'" + label.replace("'", "''") + "'":
        errors.append(
            f"Page '{page}': header button '{button_id}' must be labelled "
            f"{label!r}, got {actual_label!r}"
        )

    page_json_path = page_dir / "page.json"
    if not page_json_path.exists():
      errors.append(
          _missing_report_file(
              report_dir,
              page_json_path,
              "the page visibility and drill-through binding",
          )
      )
      continue
    page_obj = _read_json(page_json_path)
    binding = page_obj.get("pageBinding")
    hidden = page_obj.get("visibility") == "HiddenInViewMode"
    if page != DRILLTHROUGH_PAGE:
      if binding is not None:
        errors.append(
            f"Page '{page}': only '{DRILLTHROUGH_PAGE}' is a drill-through "
            "target"
        )
      if hidden:
        errors.append(f"Page '{page}': a report page must not be hidden")
      continue
    if not hidden:
      errors.append(
          f"Page '{page}': the drill-through page must have visibility "
          "'HiddenInViewMode'"
      )
    display_name = page_obj.get("displayName")
    if display_name != DRILLTHROUGH_DISPLAY_NAME:
      errors.append(
          f"Page '{page}': displayName {display_name!r} != "
          f"{DRILLTHROUGH_DISPLAY_NAME!r}"
      )
    if not isinstance(binding, dict) or binding.get("type") != "Drillthrough":
      errors.append(f"Page '{page}': pageBinding must have type 'Drillthrough'")
      continue
    filter_list = [
        f
        for f in page_obj.get("filterConfig", {}).get("filters", [])
        if isinstance(f, dict)
    ]
    filters = {f.get("name"): f for f in filter_list}
    parameters = binding.get("parameters", [])
    names = [param.get("name") for param in parameters]
    duplicated = sorted({str(n) for n in names if names.count(n) > 1})
    if duplicated:
      errors.append(
          f"Page '{page}': duplicate drill-through parameter names {duplicated}"
      )
    # Each parameter binds one filter.  Any filter left over has no parameter,
    # including a second filter under the name of a bound one.
    unbound = [f.get("name") for f in filter_list]
    for param in parameters:
      if param.get("boundFilter") in unbound:
        unbound.remove(param.get("boundFilter"))
    for filter_name in unbound:
      errors.append(
          f"Page '{page}': filter '{filter_name}' is bound to no "
          "drill-through parameter"
      )
    fields = []
    for param in parameters:
      flt = filters.get(param.get("boundFilter"))
      if flt is None:
        errors.append(
            f"Page '{page}': drill-through parameter '{param.get('name')}' "
            f"is bound to a missing filter '{param.get('boundFilter')}'"
        )
        continue
      if flt.get("howCreated") != "Drillthrough":
        errors.append(
            f"Page '{page}': filter '{flt.get('name')}' must have "
            "howCreated 'Drillthrough'"
        )
      if flt.get("field") != param.get("fieldExpr"):
        errors.append(
            f"Page '{page}': filter '{flt.get('name')}' and its drill-through "
            "parameter target different fields"
        )
      column = (flt.get("field") or {}).get("Column", {})
      fields.append(
          (
              column.get("Expression", {}).get("SourceRef", {}).get("Entity"),
              column.get("Property"),
          )
      )
    if fields != DRILLTHROUGH_FIELDS:
      errors.append(
          f"Page '{page}': drill-through fields {fields} != "
          f"{DRILLTHROUGH_FIELDS}"
      )

  report_json_path = report_dir / "definition" / "report.json"
  if report_json_path.exists():
    report_obj = _read_json(report_json_path)
    theme_name = (
        report_obj.get("themeCollection", {}).get("customTheme", {}).get("name")
    )
    registered = {
        item.get("name")
        for pkg in report_obj.get("resourcePackages", [])
        if isinstance(pkg, dict) and pkg.get("type") == "RegisteredResources"
        for item in pkg.get("items", [])
        if isinstance(item, dict) and item.get("type") == "CustomTheme"
    }
    if theme_name not in registered:
      errors.append(
          f"report.json: customTheme name {theme_name!r} is not a registered "
          f"CustomTheme resource {sorted(map(str, registered))}"
      )
  else:
    errors.append(
        _missing_report_file(
            report_dir, report_json_path, "the custom theme reference"
        )
    )
  return errors


def _visual_files(report_dir):
  """Yield (page name, visual name, visual.json object) for every visual."""
  pages_dir = report_dir / "definition" / "pages"
  for path in sorted(pages_dir.glob("*/visuals/*/visual.json")):
    vobj = _read_json(path)
    yield path.parents[2].name, vobj.get("name", path.parent.name), vobj


def _state_entries_problem(entries):
  """Return how a button object breaks the dual-entry layout, or None.

  Entry 1 has no selector and holds only `show`; every further entry holds
  styling (no `show`) under an `{"id": <state>}` selector, one of them
  `{"id": "default"}`.
  """
  if not isinstance(entries, list) or not entries:
    return "is missing"
  first, styling = entries[0], entries[1:]
  if (
      not isinstance(first, dict)
      or "selector" in first
      or set(first.get("properties", {})) != {"show"}
  ):
    return "entry 1 must hold only show, without a selector"
  states = []
  for entry in styling:
    selector = entry.get("selector") if isinstance(entry, dict) else None
    if not isinstance(selector, dict) or set(selector) != {"id"}:
      return f"styling entry has selector {selector!r}, not {{'id': <state>}}"
    properties = entry.get("properties", {})
    if not properties or "show" in properties:
      return "a styling entry must hold styling and no show"
    states.append(selector["id"])
  if states.count("default") != 1:
    return "needs one styling entry with the {'id': 'default'} selector"
  return None


def _check_action_buttons(report_dir):
  """Check every actionButton against the button render contract.

  Power BI reads a button formatting object as an entry without a selector
  that holds only `show`, then styling entries under `{"id": <state>}`
  selectors.  An entry that mixes `show` and styling, with or without a
  selector, is ignored and the button renders with its defaults (for example
  a transparent fill under white text).  A hidden outline is one `show`
  entry.  The shape names a rounded rectangle in an entry without a selector
  (with its geometry) and in the `{"id": "default"}` entry; the icon slot is
  placed beside the label; the container background and border are off; and
  the button is BUTTON_MIN_HEIGHT to BUTTON_MAX_HEIGHT px tall.  See
  BUTTON_DUAL_ENTRY_OBJECTS for the reference.
  """
  errors = []
  rounded = "'rectangleRounded'"
  hidden_outline = [
      {"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}
  ]
  for page, name, vobj in _visual_files(report_dir):
    visual = vobj.get("visual", {})
    if visual.get("visualType") != "actionButton":
      continue
    where = f"Button '{page}/{name}'"
    objects = visual.get("objects", {})
    for obj in BUTTON_DUAL_ENTRY_OBJECTS:
      if obj == "outline" and objects.get(obj) == hidden_outline:
        continue
      problem = _state_entries_problem(objects.get(obj))
      if problem:
        errors.append(f"{where}: {obj} {problem}")
    shape = objects.get("shape")
    if (
        not isinstance(shape, list)
        or len(shape) != 2
        or not all(isinstance(e, dict) for e in shape)
        or "selector" in shape[0]
        or _literal_value(shape[0].get("properties", {}).get("tileShape"))
        != rounded
        or shape[1].get("selector") != {"id": "default"}
        or list(shape[1].get("properties", {})) != ["tileShape"]
        or _literal_value(shape[1]["properties"]["tileShape"]) != rounded
    ):
      errors.append(
          f"{where}: shape must name {rounded} in an entry without a "
          "selector and in the {'id': 'default'} entry"
      )
    icon = objects.get("icon")
    icon_styles = [
        e.get("properties", {})
        for e in (icon[1:] if isinstance(icon, list) else [])
        if isinstance(e, dict) and e.get("selector") == {"id": "default"}
    ]
    if not icon_styles or _literal_value(
        icon_styles[0].get("placement")
    ) not in ("'left'", "'right'"):
      errors.append(f"{where}: icon placement must be 'left' or 'right'")
    containers = visual.get("visualContainerObjects", {})
    for obj in ("background", "border"):
      entries = containers.get(obj)
      first = entries[0] if isinstance(entries, list) and entries else {}
      show = (
          _literal_value(first.get("properties", {}).get("show"))
          if isinstance(first, dict)
          else None
      )
      if show != "false":
        errors.append(f"{where}: visualContainerObjects.{obj} must be hidden")
    height = vobj.get("position", {}).get("height")
    if not (
        isinstance(height, (int, float))
        and BUTTON_MIN_HEIGHT <= height <= BUTTON_MAX_HEIGHT
    ):
      errors.append(
          f"{where}: height {height!r} is outside {BUTTON_MIN_HEIGHT}-"
          f"{BUTTON_MAX_HEIGHT} px"
      )
  return errors


def _check_card_selectors(report_dir):
  """Check that cardVisual formatting objects use only `{"id": ...}` selectors.

  cardVisual objects take an `{"id": "default"}` selector (or none); Power BI
  silently drops an entry with any other selector, such as `{"metadata":
  ...}`.  The `id` entry formats every callout of the card alike, so such an
  entry must not set `showBlankAs`: it would relabel a blank headline value
  as well as a blank change (README D5).
  """
  errors = []
  for page, name, vobj in _visual_files(report_dir):
    visual = vobj.get("visual", {})
    if visual.get("visualType") != "cardVisual":
      continue
    for obj, entries in visual.get("objects", {}).items():
      if not isinstance(entries, list):
        errors.append(f"Card '{page}/{name}': {obj} must be a list of entries")
        continue
      for entry in entries:
        selector = entry.get("selector") if isinstance(entry, dict) else None
        if selector is not None and (
            not isinstance(selector, dict) or set(selector) != {"id"}
        ):
          errors.append(
              f"Card '{page}/{name}': {obj} selector {selector!r} is not an "
              "{'id': ...} selector"
          )
          continue
        properties = (
            entry.get("properties") if isinstance(entry, dict) else None
        )
        if isinstance(properties, dict) and "showBlankAs" in properties:
          errors.append(
              f"Card '{page}/{name}': {obj} sets showBlankAs for every "
              "callout, so a blank headline would be relabelled too (README D5)"
          )
  return errors


def _first_literal(entries, prop):
  """Return the Literal Value of `prop` in the first entry that sets it."""
  for entry in entries if isinstance(entries, list) else []:
    properties = entry.get("properties") if isinstance(entry, dict) else None
    if isinstance(properties, dict) and prop in properties:
      return _literal_value(properties[prop])
  return None


def _title_styling(visual):
  """Return the show/fontColor/fontSize/bold literals of a title, or None."""
  titles = visual.get("visualContainerObjects", {}).get("title")
  if not isinstance(titles, list) or not titles:
    return None  # The parity title check reports a missing title.
  first = titles[0]
  props = first.get("properties") if isinstance(first, dict) else None
  props = props if isinstance(props, dict) else {}
  color = props.get("fontColor")
  return {
      "show": _literal_value(props.get("show")),
      "fontColor": (
          _literal_value(color.get("solid", {}).get("color"))
          if isinstance(color, dict)
          else None
      ),
      "fontSize": _literal_value(props.get("fontSize")),
      "bold": _literal_value(props.get("bold")),
  }


def _check_readability(report_dir, parity_ids, spec_visuals):
  """Check the formatting and search settings added to the parity layout.

  Each parity visual has the visualType of its report_visuals.yaml entry: the
  live validator reads the chart types from that spec (README D15), while
  Power BI draws the committed visual.json.  Chart titles are shown in the
  theme foreground, 12pt bold; every bar chart shows data labels; an area
  chart's value axis starts at zero; a card whose spec entry sets
  `value_format` carries that number format, and a card with a change
  callout stacks its callouts (README D5, D16).  The Agent, User ID, Trace ID
  and Span ID slicers have a search box (README D17).  Only settings that the
  generator writes are checked.
  """
  errors = []
  expected_title = {
      "show": "true",
      "fontColor": TITLE_FONT_COLOR,
      "fontSize": TITLE_FONT_SIZE,
      "bold": "true",
  }
  for page, name, vobj in _visual_files(report_dir):
    visual = vobj.get("visual", {})
    visual_type = visual.get("visualType")
    objects = visual.get("objects", {})
    if name in SEARCHABLE_SLICERS:
      search = _first_literal(objects.get("general"), "selfFilterEnabled")
      if search != "true":
        errors.append(
            f"Slicer '{page}/{name}': general selfFilterEnabled {search!r} != "
            "'true' (search box, README D17)"
        )
      continue
    if name not in parity_ids:
      continue
    where = f"Visual '{page}/{name}'"
    spec = spec_visuals.get(name)
    if spec is None:
      errors.append(f"{where}: no report_visuals.yaml entry")
      continue
    if visual_type != spec.get("visual_type"):
      errors.append(
          f"{where}: visualType {visual_type!r} != report_visuals.yaml "
          f"visual_type {spec.get('visual_type')!r}"
      )
    if visual_type == "cardVisual":
      value_format = spec.get("value_format")
      if value_format is not None and value_format not in CARD_VALUE_FORMATS:
        errors.append(f"{where}: unknown value_format {value_format!r}")
      elif value_format is not None:
        for prop, value in CARD_VALUE_FORMATS[value_format].items():
          actual = _first_literal(objects.get("value"), prop)
          if actual != value:
            errors.append(
                f"{where}: value {prop} {actual!r} != {value!r} "
                f"(value_format {value_format!r}, README D16)"
            )
      callouts = (
          visual.get("query", {})
          .get("queryState", {})
          .get("Data", {})
          .get("projections", [])
      )
      orientation = _first_literal(objects.get("layout"), "orientation")
      if len(callouts) > 1 and orientation != CARD_ORIENTATION_VERTICAL:
        errors.append(
            f"{where}: layout orientation {orientation!r} != "
            f"{CARD_ORIENTATION_VERTICAL!r} (stacked callouts, README D5)"
        )
      continue
    styling = _title_styling(visual)
    if styling is not None:
      for prop, value in expected_title.items():
        if styling[prop] != value:
          errors.append(
              f"{where}: title {prop} {styling[prop]!r} != {value!r} "
              "(README D16)"
          )
    if visual_type == "clusteredBarChart":
      show = _first_literal(objects.get("labels"), "show")
      if show != "true":
        errors.append(f"{where}: labels show {show!r} != 'true' (README D16)")
    elif visual_type == "areaChart":
      start = _first_literal(objects.get("valueAxis"), "start")
      if start != "0D":
        errors.append(
            f"{where}: valueAxis start {start!r} != '0D' (README D16)"
        )
  return errors


def _bundle_source_path(key, pbi_root, report_dir, model_dir):
  """Return the committed file that a docs/pbip-bundle.js entry packages."""
  folder, _, rest = key.partition("/")
  if rest and folder == REPORT_DIR.name:
    return report_dir / rest
  if rest and folder == MODEL_DIR.name:
    return model_dir / rest
  return pbi_root / key


def _bundle_content_problems(bundle_map, pbi_root, report_dir, model_dir):
  """Compare every bundled file with the committed file it packages.

  The web configurator zips these strings, so a bundled file that differs from
  the committed PBIP file would ship content that the other checks never read.
  """

  def _lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")

  errors = []
  for key, content in sorted(bundle_map.items()):
    path = _bundle_source_path(key, pbi_root, report_dir, model_dir)
    if not path.is_file():
      errors.append(
          f"docs/pbip-bundle.js: bundled '{key}' has no committed file"
      )
    elif not isinstance(content, str) or _lf(content) != _lf(_read_text(path)):
      errors.append(
          f"docs/pbip-bundle.js: bundled '{key}' differs from the committed "
          "file"
      )
  return errors


def validate_parity(power_bi_root=None, looker_root=None):
  """Check chart_manifest ↔ visuals ↔ measures ↔ oracle parity."""
  errors = []
  looker = Path(looker_root) if looker_root is not None else LOOKER_ROOT
  manifest, product = _load_looker_contracts(looker)
  pbi_root = Path(power_bi_root) if power_bi_root is not None else POWER_BI_ROOT
  if (
      pbi_root / "BQAA_Agent_Analytics.Report" / "definition" / "pages"
  ).exists():
    report_dir = pbi_root / "BQAA_Agent_Analytics.Report"
  elif (pbi_root / "definition" / "pages").exists():
    report_dir = pbi_root
  else:
    report_dir = REPORT_DIR
  if (pbi_root / "BQAA_Agent_Analytics.SemanticModel" / "definition").exists():
    model_dir = pbi_root / "BQAA_Agent_Analytics.SemanticModel"
  else:
    model_dir = MODEL_DIR

  # Extract manifest chart ids.
  manifest_charts = []
  for chart in manifest.get("charts", []):
    manifest_charts.append(chart["id"])
  if len(manifest_charts) != 37:
    errors.append(f"Expected 37 manifest charts, got {len(manifest_charts)}")

  # Check report visuals exist.
  report_pages_dir = report_dir / "definition" / "pages"
  if not report_pages_dir.exists():
    return [f"Report pages directory missing: {report_pages_dir}"]

  # Collect all visual names from all pages.
  visual_names = set()
  visual_by_page = {}
  for page_dir in sorted(report_pages_dir.iterdir()):
    if not page_dir.is_dir() or page_dir.name == "pages.json":
      continue
    page_visuals = set()
    visuals_dir = page_dir / "visuals"
    if visuals_dir.exists():
      for vdir in sorted(visuals_dir.iterdir()):
        if vdir.is_dir():
          visual_json_path = vdir / "visual.json"
          if visual_json_path.exists():
            vobj = _read_json(visual_json_path)
            vname = vobj.get("name", vdir.name)
            visual_names.add(vname)
            page_visuals.add(vname)
    visual_by_page[page_dir.name] = page_visuals

  # 37 manifest ids == 37 parity visual names.
  # Standard non-parity visuals (headers, slicers, header buttons, trace
  # inspector).
  standard_visuals = (
      set(NON_DATA_IDS)
      | set(HEADER_BUTTON_IDS)
      | {
          "page-heading",
          "slicer-date",
          "slicer-agent",
          "slicer-user-id",
          "slicer-trace-id",
          "slicer-span-id",
          "trace-inspector-table",
      }
  )
  manifest_set = set(manifest_charts)
  parity_visuals = manifest_set
  if parity_visuals != visual_names - standard_visuals:
    missing = parity_visuals - visual_names
    extra = (visual_names - standard_visuals) - parity_visuals
    if missing:
      errors.append(f"Missing parity visuals: {missing}")
    if extra:
      errors.append(f"Extra non-data visuals: {extra}")

  # Check non-data elements present.
  for nid in NON_DATA_IDS:
    if nid not in visual_names:
      errors.append(f"Missing non-data visual: {nid}")

  # Check visual names ≤ 50 chars.
  for vname in visual_names:
    if len(vname) > 50:
      errors.append(f"Visual name > 50 chars: '{vname}'")

  # Check visualInteractions NoFilter set = F4 pairs.
  # Each page should only have NoFilter pairs for visuals on that page.
  for page_dir in sorted(report_pages_dir.iterdir()):
    if not page_dir.is_dir():
      continue
    page_json_path = page_dir / "page.json"
    if not page_json_path.exists():
      continue
    page_obj = _read_json(page_json_path)
    interactions = page_obj.get("visualInteractions", [])
    page_name = page_dir.name
    page_visuals = visual_by_page.get(page_name, set())
    # Only count NoFilter pairs where the target is on this page.
    no_filter = {
        (i.get("source"), i.get("target"))
        for i in interactions
        if i.get("type") == "NoFilter" and i.get("target") in page_visuals
    }
    # Expected NoFilter pairs: slicer-user-id → the F4 exception
    # charts that are on this page.
    expected_nf = set()
    for chart_id in NON_UID_LISTENERS:
      if chart_id in page_visuals:
        expected_nf.add(("slicer-user-id", chart_id))
    if expected_nf != no_filter:
      errors.append(
          f"Page '{page_name}': NoFilter set mismatch. "
          f"Expected {expected_nf}, got {no_filter}"
      )

  # Check report-level filters.
  report_json_path = report_dir / "definition" / "report.json"
  if report_json_path.exists():
    report_obj = _read_json(report_json_path)
    filter_config = report_obj.get("filterConfig", {})
    filters = filter_config.get("filters", [])
    filter_names = [f.get("name", "") for f in filters]
    for rf in REPORT_FILTERS:
      if rf not in filter_names:
        errors.append(f"Missing report filter: {rf}")
    # Check window filter is hidden and locked.
    for f in filters:
      if f.get("name") == "bqaa-report-window":
        if f.get("isHiddenInViewMode") is not True:
          errors.append("Report window filter not hidden")
        if f.get("isLockedInViewMode") is not True:
          errors.append("Report window filter not locked")
  else:
    errors.append(
        _missing_report_file(report_dir, report_json_path, "the report filters")
    )

  # Check slicer sync groups.
  for page_dir in sorted(report_pages_dir.iterdir()):
    if not page_dir.is_dir():
      continue
    visuals_dir = page_dir / "visuals"
    if not visuals_dir.exists():
      continue
    found_sync = set()
    for vdir in visuals_dir.iterdir():
      if not vdir.is_dir():
        continue
      visual_json_path = vdir / "visual.json"
      if not visual_json_path.exists():
        continue
      vobj = _read_json(visual_json_path)
      sync = vobj.get("visual", {}).get("syncGroup", {})
      group_name = sync.get("groupName", "")
      if group_name:
        found_sync.add(group_name)
    for sg in SYNC_GROUPS:
      if sg not in found_sync:
        errors.append(f"Page '{page_dir.name}': missing sync group '{sg}'")

  # Check the Trace Inspector table on every page that draws it.
  for page_name in TRACE_TABLE_PAGES:
    table_path = (
        report_pages_dir
        / page_name
        / "visuals"
        / "trace-inspector-table"
        / "visual.json"
    )
    if not table_path.exists():
      errors.append(f"Page '{page_name}': missing trace-inspector-table")
      continue
    vobj = _read_json(table_path)
    visual_type = vobj.get("visual", {}).get("visualType", "")
    if visual_type != "tableEx":
      errors.append(
          f"Page '{page_name}': trace-inspector-table: expected visualType "
          "'tableEx'"
      )
    # Check the TRACE_INSPECTOR_COLUMNS via projections.
    projections = (
        vobj.get("visual", {})
        .get("query", {})
        .get("queryState", {})
        .get("Values", {})
        .get("projections", [])
    )
    col_names = [
        p.get("nativeQueryRef", "") for p in projections if isinstance(p, dict)
    ]
    if col_names != TRACE_INSPECTOR_COLUMNS:
      errors.append(
          f"Page '{page_name}': trace-inspector-table: columns {col_names} "
          f"!= {TRACE_INSPECTOR_COLUMNS}"
      )

  # Pages, header buttons, the drill-through page and the theme reference.
  errors.extend(_check_ux_controls(report_dir))
  # Button render contract and cardVisual selectors.
  errors.extend(_check_action_buttons(report_dir))
  errors.extend(_check_card_selectors(report_dir))

  # Check oracle files exist for all 37 chart ids.
  for chart_id in manifest_charts:
    oracle_path = looker / "oracle" / "queries" / f"{chart_id}.sql"
    if not oracle_path.exists():
      errors.append(f"Oracle file missing for chart '{chart_id}'")

  # Check Top-N limit parity across chart_manifest.yaml, report_visuals.yaml,
  # and oracle SQL final LIMIT for all 12 looker_bar / Top-N charts.
  rv_path = (
      pbi_root / "spec" / "report_visuals.yaml"
      if (pbi_root / "spec" / "report_visuals.yaml").exists()
      else POWER_BI_ROOT / "spec" / "report_visuals.yaml"
  )
  visual_top_n_by_id = {}
  spec_visuals = {}
  if rv_path.exists():
    import yaml

    rv_data = yaml.safe_load(_read_text(rv_path)) or {}
    for v_entry in (
        rv_data.get("parity_visuals") or rv_data.get("visuals") or []
    ):
      if isinstance(v_entry, dict) and v_entry.get("id"):
        spec_visuals[v_entry["id"]] = v_entry
      if isinstance(v_entry, dict) and v_entry.get("top_n") is not None:
        visual_top_n_by_id[v_entry.get("id", "")] = v_entry.get("top_n")
  # Visual types against the spec, formatting and slicer search (D5, D15-D17).
  errors.extend(_check_readability(report_dir, manifest_set, spec_visuals))
  manifest_by_id = {
      c["id"]: c
      for c in manifest.get("charts", [])
      if isinstance(c, dict) and c.get("id")
  }
  top_n_chart_ids = sorted(
      {
          cid
          for cid, c in manifest_by_id.items()
          if c.get("looker_type") == "looker_bar"
      }
      | set(visual_top_n_by_id)
  )
  for cid in top_n_chart_ids:
    m_limit = manifest_by_id.get(cid, {}).get("limit")
    v_top_n = visual_top_n_by_id.get(cid)
    oracle_path = looker / "oracle" / "queries" / f"{cid}.sql"
    o_limit = (
        _oracle_final_limit(_read_text(oracle_path))
        if oracle_path.exists()
        else None
    )
    if m_limit is None or v_top_n is None or o_limit is None:
      errors.append(
          f"Top-N limit is missing for '{cid}': "
          f"manifest limit={m_limit}, report_visuals top_n={v_top_n}, "
          f"oracle LIMIT={o_limit}"
      )
    elif m_limit != o_limit:
      errors.append(
          f"Top-N limit mismatch for '{cid}': "
          f"source manifest limit={m_limit} and oracle LIMIT={o_limit} "
          f"disagree"
      )
    elif v_top_n > o_limit:
      errors.append(
          f"Top-N limit mismatch for '{cid}': "
          f"report_visuals top_n={v_top_n} exceeds the available "
          f"source rows (oracle LIMIT={o_limit})"
      )
    elif cid in TOP_N_BELOW_SOURCE_LIMIT:
      if (v_top_n, o_limit) != TOP_N_BELOW_SOURCE_LIMIT[cid]:
        pinned_top_n, pinned_limit = TOP_N_BELOW_SOURCE_LIMIT[cid]
        errors.append(
            f"Top-N limit mismatch for '{cid}': report_visuals "
            f"top_n={v_top_n} and oracle LIMIT={o_limit} must stay "
            f"top_n={pinned_top_n} over a source LIMIT={pinned_limit} "
            f"(README known difference D14)"
        )
    elif v_top_n != o_limit:
      errors.append(
          f"Top-N limit mismatch for '{cid}': report_visuals "
          f"top_n={v_top_n} must equal the source LIMIT={o_limit}"
      )

  # Every other chart whose oracle query ends in a LIMIT must keep the source
  # manifest limit equal to it, so neither side of the source contract can
  # drift on its own (for example the 5,000-row Tool Calls Over Time query).
  for cid in sorted(set(manifest_by_id) - set(top_n_chart_ids)):
    oracle_path = looker / "oracle" / "queries" / f"{cid}.sql"
    if not oracle_path.exists():
      continue
    o_limit = _oracle_final_limit(_read_text(oracle_path))
    if o_limit is None:
      continue
    m_limit = manifest_by_id[cid].get("limit")
    if m_limit != o_limit:
      errors.append(
          f"Source limit mismatch for '{cid}': manifest limit={m_limit}, "
          f"oracle LIMIT={o_limit}"
      )

  # Check parity visual titles in visualContainerObjects.title, cardVisual
  # projection displayName, measure oracle_column in oracle SQL, and overlaps.
  product_titles = {}
  charts_entry = product.get("charts", [])
  if isinstance(charts_entry, list):
    for c in charts_entry:
      if isinstance(c, dict) and c.get("id"):
        product_titles[c["id"]] = c.get("title", "")
  elif isinstance(charts_entry, dict):
    for cid, cinfo in charts_entry.items():
      product_titles[cid] = cinfo.get("title", "")

  sm_path = (
      pbi_root / "spec" / "semantic_model.yaml"
      if (pbi_root / "spec" / "semantic_model.yaml").exists()
      else POWER_BI_ROOT / "spec" / "semantic_model.yaml"
  )
  measure_oracle_col = {}
  measure_oracle_queries = {}
  if not sm_path.exists():
    errors.append(f"Missing spec: {sm_path}")
  else:
    import yaml

    sm_data = yaml.safe_load(_read_text(sm_path))
    for m_entry in sm_data.get("measures", []):
      if isinstance(m_entry, dict) and m_entry.get("name"):
        measure_oracle_col[m_entry["name"]] = m_entry.get("oracle_column", "")
        measure_oracle_queries[m_entry["name"]] = list(
            m_entry.get("oracle_queries") or []
        )
        expected_type = (
            "float" if m_entry["name"] in FLOAT_COMPARISON_MEASURES else "int"
        )
        if m_entry.get("comparison_type") != expected_type:
          errors.append(
              f"semantic_model.yaml: measure '{m_entry['name']}' has "
              f"comparison_type {m_entry.get('comparison_type')!r}, "
              f"expected {expected_type!r}"
          )
    errors.extend(_check_oracle_lock(pbi_root, looker))

  for page_dir in sorted(report_pages_dir.iterdir()):
    if not page_dir.is_dir():
      continue
    visuals_dir = page_dir / "visuals"
    if not visuals_dir.exists():
      continue
    rects = []
    for vdir in sorted(visuals_dir.iterdir()):
      if not vdir.is_dir():
        continue
      vjson_path = vdir / "visual.json"
      if not vjson_path.exists():
        continue
      vobj = _read_json(vjson_path)
      vname = vobj.get("name", vdir.name)
      pos = vobj.get("position", vobj.get("visual", {}).get("position", {}))
      x, y, w, h = (
          pos.get("x"),
          pos.get("y"),
          pos.get("width"),
          pos.get("height"),
      )
      if all(v is not None for v in (x, y, w, h)):
        rects.append((x, y, w, h, vname))
      if vname in manifest_set:
        raw_title = product_titles.get(vname, "")
        title_objs = (
            vobj.get("visual", {})
            .get("visualContainerObjects", {})
            .get("title", [])
        )
        if not title_objs:
          errors.append(
              f"Visual '{vname}' missing visualContainerObjects.title"
          )
        else:
          expected_title = raw_title.replace("'", "''")
          actual_lit = (
              title_objs[0]
              .get("properties", {})
              .get("text", {})
              .get("expr", {})
              .get("Literal", {})
              .get("Value", "")
          )
          if expected_title and actual_lit != f"'{expected_title}'":
            errors.append(
                f"Visual '{vname}' title '{actual_lit}' != '{expected_title}'"
            )

        vtype = vobj.get("visual", {}).get("visualType", "")
        qstate = vobj.get("visual", {}).get("query", {}).get("queryState", {})
        if vtype == "cardVisual":
          projs = qstate.get("Data", {}).get("projections", [])
          if not projs or projs[0].get("displayName") != raw_title:
            errors.append(
                f"Card visual '{vname}' displayName "
                f"{projs[0].get('displayName') if projs else None!r} != {raw_title!r}"
            )
          # The six KPI scorecards show their current value and the
          # "Change %" comparison against the previous period.
          kpi_measure = KPI_SCORECARDS.get(vname)
          if kpi_measure is not None:
            bound = [_projection_measure(p) for p in projs]
            expected_bound = [kpi_measure, f"{kpi_measure} Change %"]
            if bound != expected_bound:
              errors.append(
                  f"KPI scorecard '{vname}' binds {bound}, expected "
                  f"{expected_bound}"
              )
        else:
          projs = qstate.get("Y", {}).get("projections", [])

        oracle_sql_path = looker / "oracle" / "queries" / f"{vname}.sql"
        oracle_sql_text = (
            _read_text(oracle_sql_path) if oracle_sql_path.exists() else ""
        )
        for p in projs:
          m_prop = _projection_measure(p)
          ocol = measure_oracle_col.get(m_prop, "")
          if (
              ocol
              and oracle_sql_text
              and not _pbip_common().has_output_alias(oracle_sql_text, ocol)
          ):
            errors.append(
                f"Visual '{vname}' measure '{m_prop}' oracle_column '{ocol}' "
                f"is not an output alias of {oracle_sql_path.name}"
            )

    for i in range(len(rects)):
      for j in range(i + 1, len(rects)):
        x1, y1, w1, h1, n1 = rects[i]
        x2, y2, w2, h2, n2 = rects[j]
        if x1 < x2 + w2 and x1 + w1 > x2 and y1 < y2 + h2 and y1 + h1 > y2:
          errors.append(f"Overlap on page '{page_dir.name}': {n1} and {n2}")

  # Check F2/F9 COALESCE, F3/F4/F5 KEEPFILTERS, F11 PERCENTILE.INC in events_v1.tmdl.
  events_tmdl_path = model_dir / "definition" / "tables" / "events_v1.tmdl"
  if events_tmdl_path.exists():
    events_tmdl = _read_text(events_tmdl_path)
    if not re.search(
        r"measure\s+'KPI Total Tokens'\s*=\s*\[Total Tokens\]", events_tmdl
    ):
      errors.append(
          "events_v1.tmdl: 'KPI Total Tokens' must equal [Total Tokens]"
      )
    for kpi_name in (
        "KPI Total Traces",
        "KPI Total Sessions",
        "KPI Total Users",
        "KPI Total LLM Calls",
        "KPI Tool Errors",
    ):
      if not re.search(
          rf"measure\s+'{re.escape(kpi_name)}'\s*=\s*COALESCE\(", events_tmdl
      ):
        errors.append(f"events_v1.tmdl: '{kpi_name}' must use COALESCE(..., 0)")
    for kpi_prior_name in (
        "KPI Total Traces Prior",
        "KPI Total Sessions Prior",
        "KPI Total Users Prior",
        "KPI Total LLM Calls Prior",
        "KPI Tool Errors Prior",
    ):
      if not re.search(
          rf"measure\s+'{re.escape(kpi_prior_name)}'\s*=[^\n]*CALCULATE\(COALESCE\(",
          events_tmdl,
      ):
        errors.append(
            f"events_v1.tmdl: '{kpi_prior_name}' must use "
            "CALCULATE(COALESCE(..., 0), ...)"
        )
    for m_name in (
        "Total Traces",
        "Total Sessions",
        "Total Users",
        "LLM Calls",
    ):
      if not re.search(
          rf"measure\s+'{re.escape(m_name)}'\s*=\s*DISTINCTCOUNTNOBLANK\(",
          events_tmdl,
      ):
        errors.append(
            f"events_v1.tmdl: '{m_name}' must use pure DISTINCTCOUNTNOBLANK(...)"
        )
    if "KEEPFILTERS(_top)" not in events_tmdl:
      errors.append("events_v1.tmdl: Top-N measures must use KEEPFILTERS(_top)")
    errors.extend(
        _check_measure_oracle_binding(
            events_tmdl, measure_oracle_queries, measure_oracle_col, looker
        )
    )
    if "PERCENTILE.INC(" not in events_tmdl:
      errors.append(
          "events_v1.tmdl: latency percentile measures missing PERCENTILE.INC"
      )

  # Check web configurator bundle (docs/pbip-bundle.js) when docs/ is present.
  bundle_path = pbi_root / "docs" / "pbip-bundle.js"
  if bundle_path.exists():
    bundle_text = _read_text(bundle_path)
    prefix = "window.BQAA_PBIP_BUNDLE = Object.freeze("
    suffix = ");\n"
    if "Apache License, Version 2.0" not in bundle_text:
      errors.append("docs/pbip-bundle.js: missing Apache-2.0 header")
    if prefix not in bundle_text or not bundle_text.endswith(suffix):
      errors.append("docs/pbip-bundle.js: malformed BQAA_PBIP_BUNDLE wrapper")
    else:
      json_body = bundle_text.split(prefix, 1)[1][: -len(suffix)]
      try:
        bundle_map = json.loads(json_body)
      except ValueError as exc:
        errors.append(f"docs/pbip-bundle.js: invalid JSON payload: {exc}")
      else:
        if (
            not isinstance(bundle_map, dict)
            or len(bundle_map) != PBIP_BUNDLE_FILE_COUNT
        ):
          errors.append(
              "docs/pbip-bundle.js: expected "
              f"{PBIP_BUNDLE_FILE_COUNT} PBIP files in bundle"
          )
        elif (
            "BQAA_Agent_Analytics.SemanticModel/definition/expressions.tmdl"
            not in bundle_map
        ):
          errors.append(
              "docs/pbip-bundle.js: missing expressions.tmdl in bundle"
          )
        if isinstance(bundle_map, dict):
          errors.extend(
              _bundle_content_problems(
                  bundle_map, pbi_root, report_dir, model_dir
              )
          )

  return errors


# ---------------------------------------------------------------------------
# Drift check (delegate to generate_pbip --check)
# ---------------------------------------------------------------------------


def validate_drift(profile="adk"):
  """Run generate_pbip.py --check to detect drift."""
  if _resolve_profiles(profile) is None:
    return [f"Unsupported profile: {profile!r}"]
  gen_path = POWER_BI_ROOT / "tools" / "generate_pbip.py"
  if not gen_path.exists():
    return ["generate_pbip.py not found — cannot check drift"]
  import subprocess

  cmd = [sys.executable, str(gen_path), "--check"]
  if profile != "adk":
    cmd.extend(["--profile", profile])
  result = subprocess.run(
      cmd,
      cwd=str(REPO_ROOT),
      capture_output=True,
      text=True,
  )
  if result.returncode != 0:
    # Extract a concise summary from combined output.
    output = (result.stdout + "\n" + result.stderr).strip()
    summary_lines = output.splitlines()[:20]
    return ["Drift detected:\n" + "\n".join(summary_lines)]
  return []


# ---------------------------------------------------------------------------
# BQCA profile validation
# ---------------------------------------------------------------------------


def _check_bqca_events_sql(expr_text):
  """Verify BQCA SQL lists and M expressions contain no ';' or unescaped '#('."""
  errors = []
  sources = []
  for list_name in ("EventsPrefixLines", "EventsSuffixLines"):
    match = re.search(rf"\b{list_name}\s*=\s*\{{", expr_text)
    if match is None:
      errors.append(f"BQCA expressions.tmdl: {list_name} list not found")
      continue
    literals, problem = _m_string_list(expr_text, match.end())
    if problem:
      errors.append(
          f"BQCA expressions.tmdl: {list_name} is not a plain list of"
          f" string literals ({problem})"
      )
    for index, literal in enumerate(literals, 1):
      sources.append((f"{list_name} literal {index}", literal))
  for expr_name in ("EventsSql", "AnchorSql", "FallbackAnchor"):
    sql_expr = re.search(
        rf"(?m)^[ \t]*{re.escape(expr_name)}\s*=\s*(.*)$", expr_text
    )
    if sql_expr is None:
      errors.append(f"BQCA expressions.tmdl: {expr_name} expression not found")
    else:
      for index, match in enumerate(
          _M_STRING_LITERAL_RE.finditer(sql_expr.group(1)), 1
      ):
        literal = match.group(1).replace('""', '"')
        if literal != "#(lf)":
          sources.append((f"{expr_name} literal {index}", literal))
  for label, literal in sources:
    if ";" in literal:
      errors.append(f"BQCA expressions.tmdl: {label} contains ';'")
    if "#(" in literal.replace("#(#)(", ""):
      errors.append(f"BQCA expressions.tmdl: {label} contains unescaped '#('")
  return errors


def _parse_tmdl_relationships(text):
  """Parse TMDL relationship blocks into a list of dicts."""
  rels = []
  current = None
  stray_errors = []
  for line in text.splitlines():
    if not line.strip() or line.lstrip().startswith("//"):
      continue
    m = _TMDL_REL_DECL_RE.match(line)
    if m:
      current = {
          "name": m.group(1),
          "isActive": True,
          "seen_keys": set(),
          "errors": stray_errors,
      }
      stray_errors = []
      rels.append(current)
      continue
    if current is None:
      stray_errors.append(f"unexpected relationship line {line.strip()!r}")
      continue
    if line.startswith("\t"):
      pm = _TMDL_REL_PROP_RE.match(line)
      if not pm:
        current["errors"].append(
            f"malformed relationship property {line.strip()!r}"
        )
        continue
      raw_key, val = pm.group(1), pm.group(2).strip()
      key_low = raw_key.lower()
      if key_low in current["seen_keys"]:
        current["errors"].append(f"duplicate property {raw_key!r}")
        continue
      current["seen_keys"].add(key_low)
      if key_low == "fromcolumn":
        current["fromColumn"] = val
      elif key_low == "tocolumn":
        current["toColumn"] = val
      elif key_low == "isactive":
        if val == "true":
          current["isActive"] = True
        elif val == "false":
          current["isActive"] = False
        else:
          current["isActive"] = None
          current["errors"].append(f"invalid isActive value {val!r}")
      else:
        current["errors"].append(f"unexpected property {raw_key!r}")
    else:
      current["errors"].append(f"unexpected relationship line {line.strip()!r}")
  if stray_errors:
    stray_entry = {
        "name": None,
        "isActive": None,
        "seen_keys": set(),
        "errors": stray_errors,
    }
    rels.append(stray_entry)
  return rels


def validate_bqca_tmdl(power_bi_root=None):
  """Run TMDL lint checks on the 7-page BQCA semantic model."""
  errors = []
  if power_bi_root is None:
    model_dir = BQCA_MODEL_DIR / "definition"
  else:
    p = Path(power_bi_root)
    if (p / "BQAA_BQCA_Analytics.SemanticModel" / "definition").exists():
      model_dir = p / "BQAA_BQCA_Analytics.SemanticModel" / "definition"
    elif (p / "definition").exists():
      model_dir = p / "definition"
    else:
      model_dir = p
  if not model_dir.exists():
    return [f"BQCA model definition directory missing: {model_dir}"]

  tmdl_files = {str(rel): text for rel, text in _iter_tmdl_files(model_dir)}
  for required in (
      "database.tmdl",
      "model.tmdl",
      "expressions.tmdl",
      "relationships.tmdl",
  ):
    if required not in tmdl_files:
      errors.append(f"BQCA model missing {required}")

  rel_text = tmdl_files.get("relationships.tmdl")
  if rel_text is not None:
    parsed_rels = _parse_tmdl_relationships(rel_text)
    for rel in parsed_rels:
      for rel_err in rel.get("errors", []):
        errors.append(f"BQCA relationships.tmdl: {rel_err}")
    expected_rel = ("bqca_events_v1.event_date", "Date.Date", True)
    actual_rels = [
        (r.get("fromColumn"), r.get("toColumn"), r.get("isActive"))
        for r in parsed_rels
        if r.get("name") is not None
    ]
    if actual_rels != [expected_rel]:
      errors.append(
          "BQCA relationships.tmdl: expected active relationship"
          f" bqca_events_v1.event_date -> Date.Date, found {actual_rels}"
      )

  for rel, text in tmdl_files.items():
    for i, line in enumerate(text.splitlines(), 1):
      if line.startswith(" "):
        errors.append(f"BQCA {rel}:{i}: space indentation (tabs only)")
      if "\t" in line:
        stripped = line.lstrip("\t")
        leading = line[: len(line) - len(stripped)]
        if " " in leading:
          errors.append(f"BQCA {rel}:{i}: mixed tabs and spaces in indentation")

  model_text = tmdl_files.get("model.tmdl", "")
  ref_tables = set(re.findall(r"ref table (\S+)", model_text))
  tables_dir = model_dir / "tables"
  table_files = (
      {f.stem for f in tables_dir.glob("*.tmdl")}
      if tables_dir.exists()
      else set()
  )
  if ref_tables != table_files or ref_tables != {"bqca_events_v1", "Date"}:
    errors.append(
        f"BQCA model tables mismatch: refs={sorted(ref_tables)},"
        f" files={sorted(table_files)}"
    )

  events_path = tables_dir / "bqca_events_v1.tmdl"
  if not events_path.exists():
    errors.append("BQCA model missing tables/bqca_events_v1.tmdl")
  else:
    events_text = _read_text(events_path)
    columns, col_errors = _parse_tmdl_columns(
        events_text, "bqca_events_v1.tmdl"
    )
    errors.extend(col_errors)
    seen_cols = set()
    for col in columns:
      cname = col["name"]
      if cname in seen_cols:
        errors.append(
            f"bqca_events_v1.tmdl:{col['line']}: duplicate column {cname!r}"
        )
      seen_cols.add(cname)
      expected_type = BQCA_EVENTS_COLUMN_TYPES.get(cname)
      if expected_type is None:
        errors.append(
            f"bqca_events_v1.tmdl:{col['line']}: unexpected column '{cname}'"
        )
      else:
        if col.get("sourceColumn") != cname:
          errors.append(
              f"bqca_events_v1.tmdl:{col['line']}: column '{cname}' has"
              f" sourceColumn {col.get('sourceColumn')!r}"
          )
        if col.get("dataType") != expected_type:
          errors.append(
              f"bqca_events_v1.tmdl:{col['line']}: column '{cname}' has"
              f" dataType {col.get('dataType')!r}, expected '{expected_type}'"
          )
    for cname in BQCA_EVENTS_COLUMNS:
      if cname not in seen_cols:
        errors.append(f"bqca_events_v1.tmdl: missing column '{cname}'")

    if "DISTINCTCOUNT(" in events_text:
      errors.append(
          "bqca_events_v1.tmdl: found DISTINCTCOUNT( — use DISTINCTCOUNTNOBLANK"
      )

    parsed_measures = _parse_tmdl_measures(events_text)
    declared_names = [m["name"] for m in parsed_measures]
    if sorted(declared_names) != sorted(BQCA_MEASURE_NAMES) or len(
        declared_names
    ) != len(BQCA_MEASURE_NAMES):
      missing = sorted(set(BQCA_MEASURE_NAMES) - set(declared_names))
      extra = sorted(set(declared_names) - set(BQCA_MEASURE_NAMES))
      errors.append(
          f"bqca_events_v1.tmdl: measure mismatch (missing={missing},"
          f" extra={extra})"
      )
    for measure in parsed_measures:
      mname = measure["name"]
      if "tool" in mname.lower():
        errors.append(
            f"bqca_events_v1.tmdl: tool measure '{mname}' forbidden in BQCA"
        )
      formats = measure.get("format_strings", [])
      if len(formats) != 1:
        errors.append(
            f"bqca_events_v1.tmdl: measure '{mname}' must declare one"
            f" formatString, found {formats}"
        )
      elif mname in BQCA_FLOAT_MEASURES:
        if formats[0] not in FLOAT_MEASURE_FORMATS:
          errors.append(
              f"bqca_events_v1.tmdl: float measure '{mname}' has invalid"
              f" formatString {formats[0]!r}"
          )
      elif formats[0] != INT_MEASURE_FORMAT:
        errors.append(
            f"bqca_events_v1.tmdl: int measure '{mname}' must use"
            f" {INT_MEASURE_FORMAT!r}, found {formats[0]!r}"
        )
      dax = measure.get("dax", "")
      if mname in BQCA_KPI_PRIOR_MEASURES:
        if (
            "REMOVEFILTERS('Date')" not in dax
            or not BQCA_KPI_PRIOR_SPAN_RE.search(dax)
            or not BQCA_KPI_PRIOR_WINDOW_RE.search(dax)
        ):
          errors.append(
              f"bqca_events_v1.tmdl: prior measure '{mname}' must compute"
              f" {BQCA_KPI_PRIOR_SPAN_EXPR} and filter"
              f" {BQCA_KPI_PRIOR_WINDOW_PREDICATE}"
          )
        expected_prior = BQCA_KPI_PRIOR_DAX[mname]
        if dax != expected_prior:
          errors.append(
              f"bqca_events_v1.tmdl: prior measure '{mname}' DAX"
              f" {dax!r} != {expected_prior!r}"
          )
      if mname in BQCA_KPI_CHANGE_DAX:
        expected_chg = BQCA_KPI_CHANGE_DAX[mname]
        if dax != expected_chg:
          errors.append(
              f"bqca_events_v1.tmdl: KPI change measure '{mname}' DAX"
              f" {dax!r} != {expected_chg!r}"
          )
      if mname in BQCA_TOP_N_CHART_MEASURES:
        top_n = BQCA_TOP_N_CHART_MEASURES[mname]
        if f"TOPN({top_n}," not in dax or "KEEPFILTERS(_top)" not in dax:
          errors.append(
              f"bqca_events_v1.tmdl: Top-N measure '{mname}' must use"
              f" TOPN({top_n}, ...) with KEEPFILTERS(_top)"
          )
      if mname in BQCA_COUNT_CARD_MEASURES:
        expected_dax = BQCA_COUNT_CARD_MEASURES[mname]
        if dax != expected_dax:
          errors.append(
              f"bqca_events_v1.tmdl: count card measure '{mname}' DAX"
              f" {dax!r} != {expected_dax!r}"
          )
      elif mname in BQCA_BASE_MEASURES:
        expected_dax = BQCA_BASE_MEASURES[mname]
        if dax != expected_dax:
          errors.append(
              f"bqca_events_v1.tmdl: base measure '{mname}' DAX"
              f" {dax!r} != {expected_dax!r}"
          )
      elif mname in BQCA_KPI_WRAPPER_MEASURES:
        expected_dax = BQCA_KPI_WRAPPER_MEASURES[mname]
        if dax != expected_dax:
          errors.append(
              f"bqca_events_v1.tmdl: KPI wrapper measure '{mname}' DAX"
              f" {dax!r} != {expected_dax!r}"
          )

  expr_text = tmdl_files.get("expressions.tmdl", "")
  if expr_text:
    errors.extend(_check_bqca_events_sql(expr_text))
    raw_params = [
        "BQAA_ProjectId",
        "BQAA_DatasetId",
        "BQAA_TableId",
        "BQAA_BillingProjectId",
        "BQAA_WindowEndDate",
        "BQAA_LookbackDays",
        "BQAA_UseStorageApi",
    ]
    for param in raw_params:
      for m in re.finditer(re.escape(param), expr_text):
        line_start = expr_text.rfind("\n", 0, m.start()) + 1
        line_end = expr_text.find("\n", m.end())
        if line_end == -1:
          line_end = len(expr_text)
        line = expr_text[line_start:line_end]
        if not re.search(r"(Is[A-Z]|Reject|IsParameterQuery|meta\s*\[)", line):
          errors.append(
              f"BQCA expressions.tmdl: raw parameter '{param}' used"
              f" outside validator line: {line.strip()}"
          )

  uuid_re = re.compile(
      r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
      re.IGNORECASE,
  )
  uuids = set()
  for rel, text in tmdl_files.items():
    for m in uuid_re.finditer(text):
      uid = m.group(0).lower()
      if uid in uuids:
        errors.append(f"BQCA {rel}: duplicate lineage tag {uid}")
      uuids.add(uid)

  return errors


def _field_entity_prop(field_obj, kind):
  """Return (entity, property) for a PBIR Measure or Column field dict."""
  if not isinstance(field_obj, dict):
    return None, None
  node = field_obj.get(kind)
  if not isinstance(node, dict):
    return None, None
  expr = node.get("Expression")
  if not isinstance(expr, dict):
    return None, node.get("Property")
  src_ref = expr.get("SourceRef")
  if not isinstance(src_ref, dict):
    return None, node.get("Property")
  return src_ref.get("Entity"), node.get("Property")


def _record_filter_names(filters, location, seen_names, errors):
  """Track filter container names across the whole report for uniqueness."""
  for flt in filters:
    if not isinstance(flt, dict):
      continue
    fname = flt.get("name")
    if not isinstance(fname, str) or not fname.strip():
      errors.append(f"BQCA {location}: filter missing non-empty name")
      continue
    if fname in seen_names:
      errors.append(
          f"BQCA duplicate filter container name '{fname}' in"
          f" {seen_names[fname]} and {location}"
      )
    else:
      seen_names[fname] = location


def validate_bqca_parity(power_bi_root=None, looker_root=None):
  """Validate the 7-page BQCA PBIP report against the BQCA contract."""
  errors = []
  pbi_root = Path(power_bi_root) if power_bi_root is not None else POWER_BI_ROOT
  lkr_root = Path(looker_root) if looker_root is not None else LOOKER_ROOT
  common = _pbip_common()
  contracts = common.load_bqca_contracts(looker_root=lkr_root)

  if power_bi_root is None:
    report_dir = BQCA_REPORT_DIR
    model_dir = BQCA_MODEL_DIR
  elif (pbi_root / "definition" / "pages").exists():
    report_dir = pbi_root
    model_dir = pbi_root.parent / BQCA_MODEL_DIR.name
  else:
    report_dir = pbi_root / BQCA_REPORT_DIR.name
    model_dir = pbi_root / BQCA_MODEL_DIR.name
  pages_dir = report_dir / "definition" / "pages"
  if not pages_dir.exists():
    return [f"BQCA report pages directory missing: {pages_dir}"]

  expected_pages = [name for name, _ in BQCA_PAGES] + [BQCA_DRILLTHROUGH_PAGE]
  actual_pages = sorted(p.name for p in pages_dir.iterdir() if p.is_dir())
  if actual_pages != sorted(expected_pages):
    errors.append(f"BQCA pages {actual_pages} != {sorted(expected_pages)}")
  if "tool-usage" in actual_pages:
    errors.append("BQCA report must not include a tool-usage page")

  pages_json_path = pages_dir / "pages.json"
  if not pages_json_path.exists():
    errors.append("BQCA report missing definition/pages/pages.json")
  else:
    page_order = _read_json(pages_json_path).get("pageOrder")
    if page_order != expected_pages:
      errors.append(
          f"BQCA pages.json: pageOrder {page_order} != {expected_pages}"
      )

  manifest_comps = {
      c["id"]: c for c in contracts.manifest.get("components", [])
  }
  rv_path = (
      pbi_root / "spec" / "bqca_report_visuals.yaml"
      if (pbi_root / "spec" / "bqca_report_visuals.yaml").exists()
      else POWER_BI_ROOT / "spec" / "bqca_report_visuals.yaml"
  )
  spec_visuals = {}
  if rv_path.exists():
    import yaml

    rv_data = yaml.safe_load(_read_text(rv_path)) or {}
    for v_entry in rv_data.get("parity_visuals") or []:
      if isinstance(v_entry, dict) and v_entry.get("id"):
        spec_visuals[v_entry["id"]] = v_entry

  standard_visuals = set(HEADER_BUTTON_IDS) | {
      "page-heading",
      "slicer-date",
      "slicer-data-agent",
      "slicer-persona",
      "slicer-fast-path",
      "slicer-event-type",
      "prompt-inspector-table",
  }
  visual_names = set()
  seen_filter_names = {}
  for page_dir in sorted(p for p in pages_dir.iterdir() if p.is_dir()):
    page = page_dir.name
    page_obj = _read_json(page_dir / "page.json")
    hidden = page_obj.get("visibility") == "HiddenInViewMode"
    binding = page_obj.get("pageBinding")
    page_filter_cfg = page_obj.get("filterConfig")
    raw_page_filters = (
        page_filter_cfg.get("filters")
        if isinstance(page_filter_cfg, dict)
        else None
    )
    page_filters = [
        f
        for f in (
            raw_page_filters if isinstance(raw_page_filters, list) else []
        )
        if isinstance(f, dict)
    ]
    _record_filter_names(
        page_filters, f"pages/{page}/page.json", seen_filter_names, errors
    )
    if page == BQCA_DRILLTHROUGH_PAGE:
      if not hidden:
        errors.append(
            f"BQCA page '{page}' must have visibility 'HiddenInViewMode'"
        )
      if page_obj.get("displayName") != BQCA_DRILLTHROUGH_DISPLAY_NAME:
        errors.append(
            f"BQCA page '{page}' displayName {page_obj.get('displayName')!r}"
            f" != {BQCA_DRILLTHROUGH_DISPLAY_NAME!r}"
        )
      if not isinstance(binding, dict) or binding.get("type") != "Drillthrough":
        errors.append(f"BQCA page '{page}' missing Drillthrough pageBinding")
      else:
        filters_by_name = {f.get("name"): f for f in page_filters}
        params = [
            p for p in binding.get("parameters", []) if isinstance(p, dict)
        ]
        param_names = [p.get("name") for p in params]
        dup_params = sorted(
            {str(n) for n in param_names if param_names.count(n) > 1}
        )
        if dup_params:
          errors.append(
              f"BQCA page '{page}' duplicate drillthrough parameters"
              f" {dup_params}"
          )
        unbound = [f.get("name") for f in page_filters]
        for p in params:
          bf = p.get("boundFilter")
          if bf in unbound:
            unbound.remove(bf)
        for fname in unbound:
          errors.append(
              f"BQCA page '{page}' filter '{fname}' is bound to no"
              " drillthrough parameter"
          )
        dt_fields = []
        for p in params:
          bf = p.get("boundFilter")
          flt = filters_by_name.get(bf)
          if flt is None:
            errors.append(
                f"BQCA page '{page}' drillthrough parameter '{p.get('name')}'"
                f" boundFilter '{bf}' missing from filterConfig"
            )
            continue
          if flt.get("howCreated") != "Drillthrough":
            errors.append(
                f"BQCA page '{page}' filter '{bf}' must have"
                " howCreated='Drillthrough'"
            )
          if flt.get("field") != p.get("fieldExpr"):
            errors.append(
                f"BQCA page '{page}' filter '{bf}' field disagrees with"
                f" parameter '{p.get('name')}' fieldExpr"
            )
          dt_fields.append(_field_entity_prop(flt.get("field"), "Column"))
        if dt_fields != BQCA_DRILLTHROUGH_FIELDS:
          errors.append(
              f"BQCA drillthrough fields {dt_fields} !="
              f" {BQCA_DRILLTHROUGH_FIELDS}"
          )
        if binding.get("acceptsFilterContext") != "None":
          errors.append(
              f"BQCA page '{page}' pageBinding.acceptsFilterContext must be"
              f" 'None', got {binding.get('acceptsFilterContext')!r}"
          )
      interactions = [
          (i.get("source"), i.get("target"), i.get("type"))
          for i in page_obj.get("visualInteractions", [])
          if isinstance(i, dict)
      ]
      expected_nf = (
          BQCA_DRILLTHROUGH_NO_FILTER[0],
          BQCA_DRILLTHROUGH_NO_FILTER[1],
          "NoFilter",
      )
      if expected_nf not in interactions:
        errors.append(
            f"BQCA page '{page}' missing NoFilter interaction {expected_nf}"
        )
      page_filter_props = [
          _field_entity_prop(f.get("field"), "Column")[1] for f in page_filters
      ]
      if "model_version" in page_filter_props:
        errors.append(
            f"BQCA page '{page}' must not include a model_version filter"
        )
    else:
      if hidden or binding is not None:
        errors.append(
            f"BQCA report page '{page}' must be visible and non-drillthrough"
        )
      page_targets = [
          _field_entity_prop(f.get("field"), "Column") for f in page_filters
      ]
      for target in BQCA_VISIBLE_PAGE_FILTER_TARGETS:
        count = page_targets.count(target)
        if count != 1:
          errors.append(
              f"BQCA visible page '{page}' must have exactly 1 page filter"
              f" targeting {target!r}, found {count}"
          )

    found_sync = set()
    rects = []
    visuals_dir = page_dir / "visuals"
    for vdir in sorted(visuals_dir.iterdir()) if visuals_dir.exists() else []:
      if not vdir.is_dir():
        continue
      vobj = _read_json(vdir / "visual.json")
      vname = vobj.get("name", vdir.name)
      visual_names.add(vname)
      v_filter_cfg = vobj.get("filterConfig")
      raw_v_filters = (
          v_filter_cfg.get("filters")
          if isinstance(v_filter_cfg, dict)
          else None
      )
      v_filters = raw_v_filters if isinstance(raw_v_filters, list) else []
      if v_filters:
        _record_filter_names(
            v_filters,
            f"pages/{page}/visuals/{vname}/visual.json",
            seen_filter_names,
            errors,
        )
      if len(vname) > 50:
        errors.append(f"BQCA visual name > 50 chars: '{vname}'")
      pos = vobj.get("position", {})
      x, y, w, h = (
          pos.get("x"),
          pos.get("y"),
          pos.get("width"),
          pos.get("height"),
      )
      if all(v is not None for v in (x, y, w, h)):
        rects.append((x, y, w, h, vname))
      visual = vobj.get("visual", {})
      sync = visual.get("syncGroup", {})
      if sync.get("groupName"):
        found_sync.add(sync["groupName"])
      if vname in BQCA_SEARCHABLE_SLICERS:
        search = _first_literal(
            visual.get("objects", {}).get("general"), "selfFilterEnabled"
        )
        if search != "true":
          errors.append(
              f"BQCA slicer '{page}/{vname}' missing selfFilterEnabled='true'"
          )
      if vname in manifest_comps:
        spec = spec_visuals.get(vname)
        if spec is None:
          errors.append(f"BQCA visual '{vname}' missing from spec")
        elif visual.get("visualType") != spec.get("visual_type"):
          errors.append(
              f"BQCA visual '{vname}' visualType {visual.get('visualType')!r}"
              f" != {spec.get('visual_type')!r}"
          )
        expected_title = manifest_comps[vname].get("title", "")
        titles = visual.get("visualContainerObjects", {}).get("title", [])
        if not titles:
          errors.append(f"BQCA visual '{vname}' missing title")
        else:
          actual_lit = _literal_value(
              titles[0].get("properties", {}).get("text")
          )
          escaped = expected_title.replace("'", "''")
          if expected_title and actual_lit != f"'{escaped}'":
            errors.append(
                f"BQCA visual '{vname}' title {actual_lit!r} != '{escaped}'"
            )
        if visual.get("visualType") == "cardVisual":
          projs = (
              visual.get("query", {})
              .get("queryState", {})
              .get("Data", {})
              .get("projections", [])
          )
          if not projs or projs[0].get("displayName") != expected_title:
            errors.append(
                f"BQCA card '{vname}' displayName mismatch:"
                f" {projs[0].get('displayName') if projs else None!r} !="
                f" {expected_title!r}"
            )
          bound_refs = [
              _field_entity_prop(p.get("field"), "Measure")
              for p in projs
              if isinstance(p, dict)
          ]
          expected_bound = BQCA_CARD_MEASURES.get(vname)
          if expected_bound is None:
            errors.append(
                f"BQCA card '{vname}' missing from BQCA_CARD_MEASURES"
            )
          else:
            expected_refs = [("bqca_events_v1", m) for m in expected_bound]
            if bound_refs != expected_refs:
              errors.append(
                  f"BQCA card '{vname}' binds {bound_refs}, expected"
                  f" {expected_refs}"
              )
          if spec is not None and spec.get("measures") != expected_bound:
            errors.append(
                f"BQCA card '{vname}' spec measures {spec.get('measures')!r}"
                f" != {expected_bound!r}"
            )
        elif vname != "tbl_prompt_response_sql":
          expected_bound = BQCA_CHART_MEASURES.get(vname)
          expected_cats = BQCA_CHART_CATEGORIES.get(vname)
          if expected_bound is None or expected_cats is None:
            errors.append(
                f"BQCA chart '{vname}' missing from"
                " BQCA_CHART_MEASURES/BQCA_CHART_CATEGORIES"
            )
          else:
            qstate = visual.get("query", {}).get("queryState", {})
            if visual.get("visualType") == "tableEx":
              projs = qstate.get("Values", {}).get("projections", [])
              bound_refs = [
                  _field_entity_prop(p.get("field"), "Measure")
                  for p in projs
                  if isinstance(p, dict)
                  and isinstance((p.get("field") or {}).get("Measure"), dict)
              ]
              cat_projs = [
                  p
                  for p in projs
                  if isinstance(p, dict)
                  and isinstance((p.get("field") or {}).get("Column"), dict)
              ]
            else:
              projs = qstate.get("Y", {}).get("projections", [])
              bound_refs = [
                  _field_entity_prop(p.get("field"), "Measure")
                  for p in projs
                  if isinstance(p, dict)
              ]
              cat_projs = qstate.get("Category", {}).get("projections", [])
            bound_cats = [
                _field_entity_prop(p.get("field"), "Column")
                for p in cat_projs
                if isinstance(p, dict)
            ]
            expected_refs = [("bqca_events_v1", m) for m in expected_bound]
            if bound_refs != expected_refs:
              errors.append(
                  f"BQCA chart '{vname}' binds {bound_refs}, expected"
                  f" {expected_refs}"
              )
            if bound_cats != expected_cats:
              errors.append(
                  f"BQCA chart '{vname}' categories {bound_cats}, expected"
                  f" {expected_cats}"
              )
            if spec is not None and spec.get("measures") != expected_bound:
              errors.append(
                  f"BQCA chart '{vname}' spec measures"
                  f" {spec.get('measures')!r} != {expected_bound!r}"
              )

    for sg in BQCA_SYNC_GROUPS:
      if sg not in found_sync:
        errors.append(f"BQCA page '{page}': missing sync group '{sg}'")
    for i in range(len(rects)):
      for j in range(i + 1, len(rects)):
        x1, y1, w1, h1, n1 = rects[i]
        x2, y2, w2, h2, n2 = rects[j]
        if x1 < x2 + w2 and x1 + w1 > x2 and y1 < y2 + h2 and y1 + h1 > y2:
          errors.append(f"BQCA overlap on page '{page}': {n1} and {n2}")

  expected_comp_ids = set(manifest_comps)
  actual_comp_ids = visual_names - standard_visuals
  if actual_comp_ids != expected_comp_ids:
    missing = sorted(expected_comp_ids - actual_comp_ids)
    extra = sorted(actual_comp_ids - expected_comp_ids)
    errors.append(
        f"BQCA parity visuals mismatch (missing={missing}, extra={extra})"
    )

  for page_name, tbl_name in (
      ("prompt-response-sql-inspector", "tbl_prompt_response_sql"),
      (BQCA_DRILLTHROUGH_PAGE, "prompt-inspector-table"),
  ):
    tpath = pages_dir / page_name / "visuals" / tbl_name / "visual.json"
    if not tpath.exists():
      errors.append(f"BQCA page '{page_name}' missing '{tbl_name}'")
    else:
      vobj = _read_json(tpath)
      projs = (
          vobj.get("visual", {})
          .get("query", {})
          .get("queryState", {})
          .get("Values", {})
          .get("projections", [])
      )
      col_refs = [
          _field_entity_prop(p.get("field"), "Column")
          for p in projs
          if isinstance(p, dict)
      ]
      expected_col_refs = [
          ("bqca_events_v1", col) for col in BQCA_INSPECTOR_COLUMNS
      ]
      if col_refs != expected_col_refs:
        errors.append(
            f"BQCA '{page_name}/{tbl_name}' columns {col_refs} !="
            f" {expected_col_refs}"
        )

  report_json_path = report_dir / "definition" / "report.json"
  if not report_json_path.exists():
    errors.append("BQCA report missing definition/report.json")
  else:
    report_obj = _read_json(report_json_path)
    report_filter_cfg = report_obj.get("filterConfig")
    raw_report_filters = (
        report_filter_cfg.get("filters")
        if isinstance(report_filter_cfg, dict)
        else None
    )
    filters = [
        f
        for f in (
            raw_report_filters if isinstance(raw_report_filters, list) else []
        )
        if isinstance(f, dict)
    ]
    _record_filter_names(filters, "report.json", seen_filter_names, errors)
    filters_by_name = {f.get("name", ""): f for f in filters}
    for rf, expected_target in BQCA_REPORT_FILTER_TARGETS.items():
      if rf not in filters_by_name:
        errors.append(f"BQCA missing report filter: {rf}")
      else:
        actual_target = _field_entity_prop(
            filters_by_name[rf].get("field"), "Column"
        )
        if actual_target != expected_target:
          errors.append(
              f"BQCA report filter '{rf}' targets {actual_target!r}, expected"
              f" {expected_target!r}"
          )
    for f in filters:
      f_entity, f_prop = _field_entity_prop(f.get("field"), "Column")
      if f_prop == "model_version":
        errors.append(
            "BQCA report.json must not include report-level model_version"
            " filter (scope to visible pages so Prompt Details stays intact)"
        )
      if f.get("name") == "bqaa-report-window":
        if (
            f.get("isHiddenInViewMode") is not True
            or f.get("isLockedInViewMode") is not True
        ):
          errors.append("BQCA report window filter must be hidden and locked")
        flt_def = f.get("filter")
        alias_map = {}
        pred_targets = []
        vals = []
        expr_ok = False
        vals_ok = False
        from_ok = True
        if isinstance(flt_def, dict) and set(flt_def).issubset(
            {"Version", "From", "Where"}
        ):
          raw_from = flt_def.get("From")
          if isinstance(raw_from, list) and raw_from:
            for src in raw_from:
              if (
                  isinstance(src, dict)
                  and isinstance(src.get("Name"), str)
                  and isinstance(src.get("Entity"), str)
                  and src["Name"] not in alias_map
              ):
                alias_map[src["Name"]] = src["Entity"]
              else:
                from_ok = False
          else:
            from_ok = False
          raw_where = flt_def.get("Where")
          if isinstance(raw_where, list) and len(raw_where) == 1:
            clause = raw_where[0]
            cond = (
                clause.get("Condition")
                if isinstance(clause, dict) and set(clause) == {"Condition"}
                else None
            )
            in_cond = (
                cond.get("In")
                if isinstance(cond, dict) and set(cond) == {"In"}
                else None
            )
            if isinstance(in_cond, dict) and set(in_cond) == {
                "Expressions",
                "Values",
            }:
              raw_exprs = in_cond.get("Expressions")
              if isinstance(raw_exprs, list) and len(raw_exprs) == 1:
                expr = raw_exprs[0]
                col = (
                    expr.get("Column")
                    if isinstance(expr, dict) and set(expr) == {"Column"}
                    else None
                )
                col_expr = (
                    col.get("Expression")
                    if isinstance(col, dict)
                    and set(col) == {"Expression", "Property"}
                    else None
                )
                src_ref = (
                    col_expr.get("SourceRef")
                    if isinstance(col_expr, dict)
                    and set(col_expr) == {"SourceRef"}
                    else None
                )
                src_alias = (
                    src_ref.get("Source")
                    if isinstance(src_ref, dict) and set(src_ref) == {"Source"}
                    else None
                )
                if isinstance(src_alias, str):
                  pred_targets.append(
                      (alias_map.get(src_alias), col.get("Property"))
                  )
                  expr_ok = True
              raw_vals = in_cond.get("Values")
              if (
                  isinstance(raw_vals, list)
                  and len(raw_vals) == 1
                  and isinstance(raw_vals[0], list)
                  and len(raw_vals[0]) == 1
              ):
                item = raw_vals[0][0]
                lit = (
                    item.get("Literal")
                    if isinstance(item, dict) and set(item) == {"Literal"}
                    else None
                )
                if isinstance(lit, dict) and set(lit) == {"Value"}:
                  vals.append(lit.get("Value"))
                  vals_ok = True
        if not from_ok:
          errors.append(
              "BQCA report window filter has invalid or duplicate From entries"
          )
        if not expr_ok or pred_targets != [("Date", "Window")]:
          errors.append(
              f"BQCA report window predicate targets {pred_targets!r},"
              " expected [('Date', 'Window')]"
          )
        if not vals_ok or vals != ["'Current'"]:
          errors.append(
              f"BQCA report window filter values {vals!r} != [\"'Current'\"]"
          )

  events_tmdl_path = model_dir / "definition" / "tables" / "bqca_events_v1.tmdl"
  if not events_tmdl_path.exists():
    errors.append(
        "BQCA model missing tables/bqca_events_v1.tmdl — cannot verify"
        " scorecard parity"
    )
  else:
    parsed_measures = {
        m["name"]: m.get("dax", "")
        for m in _parse_tmdl_measures(_read_text(events_tmdl_path))
    }
    raw_pages = (
        contracts.product.get("pages")
        if isinstance(contracts.product, dict)
        else None
    )
    if not isinstance(raw_pages, list):
      errors.append("BQCA product contract missing list 'pages'")
      raw_pages = []
    seen_sc_ids = set()
    for page_entry in raw_pages:
      if not isinstance(page_entry, dict):
        errors.append("BQCA product contract page entry must be a dict")
        continue
      raw_scs = page_entry.get("scorecards", [])
      if not isinstance(raw_scs, list):
        errors.append("BQCA product contract page scorecards must be a list")
        continue
      for sc in raw_scs:
        if not isinstance(sc, dict):
          errors.append("BQCA product contract scorecard entry must be a dict")
          continue
        sc_id = sc.get("id")
        expected_field = sc.get("field")
        expected_agg = sc.get("aggregation")
        if (
            not isinstance(sc_id, str)
            or not isinstance(expected_field, str)
            or not isinstance(expected_agg, str)
        ):
          errors.append(
              f"BQCA product contract scorecard has invalid fields: {sc!r}"
          )
          continue
        if sc_id in seen_sc_ids:
          errors.append(f"BQCA product contract duplicate scorecard '{sc_id}'")
          continue
        seen_sc_ids.add(sc_id)
        allowed_funcs = _BQCA_CONTRACT_AGG_TO_DAX.get(expected_agg)
        bound = BQCA_CARD_MEASURES.get(sc_id)
        if not bound or allowed_funcs is None:
          errors.append(
              f"BQCA contract scorecard '{sc_id}' unmapped"
              f" (agg={expected_agg!r})"
          )
          continue
        primary_name = bound[0]
        dax = parsed_measures.get(primary_name, "")
        wrap_match = _BQCA_WRAPPER_REF_RE.match(dax)
        if wrap_match:
          dax = parsed_measures.get(wrap_match.group(1), "")
        agg_match = _BQCA_BASE_AGG_RE.match(dax)
        if not agg_match:
          errors.append(
              f"BQCA scorecard '{sc_id}' measure '{primary_name}' DAX {dax!r}"
              " does not match expected bqca_events_v1 aggregation"
          )
          continue
        actual_func, actual_field = agg_match.group(1), agg_match.group(2)
        if actual_func not in allowed_funcs or actual_field != expected_field:
          errors.append(
              f"BQCA scorecard '{sc_id}' measure '{primary_name}' aggregates"
              f" {actual_func}({actual_field}), contract requires"
              f" {expected_agg}({expected_field})"
          )
    expected_sc_ids = set(BQCA_CARD_MEASURES)
    if seen_sc_ids != expected_sc_ids:
      missing_scs = sorted(expected_sc_ids - seen_sc_ids)
      extra_scs = sorted(seen_sc_ids - expected_sc_ids)
      errors.append(
          f"BQCA contract scorecards mismatch (missing={missing_scs},"
          f" extra={extra_scs})"
      )

  errors.extend(_check_action_buttons(report_dir))
  errors.extend(_check_card_selectors(report_dir))

  bundle_path = pbi_root / "docs" / "bqca-pbip-bundle.js"
  if bundle_path.exists():
    bundle_text = _read_text(bundle_path)
    prefix = "window.BQAA_BQCA_PBIP_BUNDLE = Object.freeze("
    suffix = ");\n"
    if "Apache License, Version 2.0" not in bundle_text:
      errors.append("docs/bqca-pbip-bundle.js: missing Apache-2.0 header")
    if prefix not in bundle_text or not bundle_text.endswith(suffix):
      errors.append(
          "docs/bqca-pbip-bundle.js: malformed BQAA_BQCA_PBIP_BUNDLE wrapper"
      )
    else:
      json_body = bundle_text.split(prefix, 1)[1][: -len(suffix)]
      try:
        bundle_map = json.loads(json_body)
      except ValueError as exc:
        errors.append(f"docs/bqca-pbip-bundle.js: invalid JSON payload: {exc}")
      else:
        if (
            not isinstance(bundle_map, dict)
            or len(bundle_map) != BQCA_PBIP_BUNDLE_FILE_COUNT
        ):
          errors.append(
              "docs/bqca-pbip-bundle.js: expected "
              f"{BQCA_PBIP_BUNDLE_FILE_COUNT} PBIP files in bundle"
          )
        else:
          for key, content in sorted(bundle_map.items()):
            folder, _, rest = key.partition("/")
            if rest and folder == BQCA_REPORT_DIR.name:
              path = report_dir / rest
            elif rest and folder == BQCA_MODEL_DIR.name:
              path = model_dir / rest
            else:
              path = pbi_root / key
            if not path.is_file():
              errors.append(
                  f"docs/bqca-pbip-bundle.js: bundled '{key}' missing on disk"
              )
              continue
            disk_text = _read_text(path).replace("\r\n", "\n")
            if not isinstance(content, str) or (
                content.replace("\r\n", "\n") != disk_text
            ):
              errors.append(
                  f"docs/bqca-pbip-bundle.js: bundled '{key}' differs from disk"
              )

  return errors


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def run_validation(schemas_dir=None, skip_schemas=False, profile="adk"):
  """Run all validation checks and return a list of errors."""
  profiles = _resolve_profiles(profile)
  if profiles is None:
    return [f"Unsupported profile: {profile!r}"]

  all_errors = []
  if not skip_schemas and not schemas_dir:
    all_errors.append("Schema validation skipped (no --schemas-dir provided)")

  for prof in profiles:
    if not skip_schemas and schemas_dir:
      all_errors.extend(validate_schemas(schemas_dir, profile=prof))

    if prof == "adk":
      all_errors.extend(validate_tmdl())
      all_errors.extend(validate_parity())
      all_errors.extend(validate_drift(profile="adk"))
    elif prof == "bqca":
      all_errors.extend(validate_bqca_tmdl())
      all_errors.extend(validate_bqca_parity())
      all_errors.extend(validate_drift(profile="bqca"))

  return all_errors


def main(argv=None):
  parser = argparse.ArgumentParser(
      description="Validate the generated Power BI project."
  )
  group = parser.add_mutually_exclusive_group()
  group.add_argument(
      "--schemas-dir",
      metavar="DIR",
      help="Directory containing pre-fetched schema files.",
  )
  group.add_argument(
      "--fetch-schemas",
      metavar="DIR",
      help="Fetch schema files from the pinned commit into DIR.",
  )
  group.add_argument(
      "--no-schemas",
      action="store_true",
      help="Skip JSON schema validation.",
  )
  parser.add_argument(
      "--profile",
      choices=("adk", "bqca", "all"),
      default="adk",
      help="Which Power BI template profile to validate (default: adk).",
  )
  args = parser.parse_args(argv)

  if args.fetch_schemas:
    err = fetch_schemas(args.fetch_schemas)
    if err:
      print(f"ERROR: {err}", file=sys.stderr)
      return 1
    # After fetching, run validation with the fetched directory.
    args.schemas_dir = args.fetch_schemas

  # Allow env var override for schema directory.
  if not args.schemas_dir and not args.no_schemas:
    env_dir = os.environ.get("BQAA_POWER_BI_SCHEMAS_DIR")
    if env_dir:
      args.schemas_dir = env_dir

  errors = run_validation(
      schemas_dir=args.schemas_dir,
      skip_schemas=args.no_schemas,
      profile=args.profile,
  )

  if errors:
    print("\n".join(f"FAIL: {e}" for e in errors), file=sys.stderr)
    return 1

  print("All validation checks passed.")
  return 0


if __name__ == "__main__":
  sys.exit(main())
