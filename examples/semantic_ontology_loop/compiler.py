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

"""One-way compiler from a session in ``agent_events`` to a derived OKF file.

``compile_session`` reads the session with the SDK's ``Client.list_traces``,
passes the content of every row through the M1 telemetry gate, and counts what
the gate let through. The result has its own ``bundle_key`` and a path under
``derived/``. The canonical bundle is neither read nor written.
"""

from __future__ import annotations

from collections import Counter
import dataclasses
from datetime import datetime
import hashlib
import json
import re

from semantic_ontology_loop import _compat
from semantic_ontology_loop import offline_store
from semantic_ontology_loop import schema
from semantic_ontology_loop import telemetry_linter

from bigquery_agent_analytics import Client
from bigquery_agent_analytics import Trace
from bigquery_agent_analytics import TraceFilter

_adapter = _compat.load_sibling("okf_bqaa_adapter", "adapter")

WEEK_0_EVENTS = schema.FIXTURES / "emea_nrr_v2" / "agent_events.json"
DERIVED_BUNDLE_KEY = "semantic-ontology-loop-derived-synthetic"
_SESSION_ID_RE = re.compile(r"[a-z0-9-]{1,64}")
# Every column of a row that the SDK returns, except user_id.
_COLUMNS = (
    "timestamp",
    "event_type",
    "agent",
    "session_id",
    "invocation_id",
    "trace_id",
    "span_id",
    "parent_span_id",
    "content",
    "content_parts",
    "attributes",
    "latency_ms",
    "status",
    "error_message",
    "is_truncated",
)


def offline_client(rows: list[dict]) -> Client:
  """The real SDK client, reading ``rows`` instead of BigQuery."""
  return Client(
      project_id="synthetic-emea-finance",
      dataset_id="agent_analytics",
      table_id="agent_events",
      verify_schema=False,
      bq_client=offline_store.OfflineBigQueryClient(rows),
  )


def _rows_sha256(trace: Trace) -> str:
  """Digest of the rows, so that any edit to one gives another snapshot."""
  spans = [dataclasses.asdict(span) for span in trace.spans]
  rows = [[span[column] for column in _COLUMNS] for span in spans]
  text = json.dumps(rows, sort_keys=True, default=datetime.isoformat)
  return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_session(
    client: Client,
    criteria: TraceFilter,
    session_id: str,
    context_ref: str,
    action_ref: str,
) -> tuple[dict[str, bytes], dict]:
  """Return the derived file of one session, by path, and its identities.

  Raises ``TelemetryRejected`` if the content of any row is not an event the
  gate would have written for this run.
  """
  if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(
      session_id
  ):
    raise schema.ContractError("session_id must be lower case, like week-0")
  traces = [
      t for t in client.list_traces(criteria) if t.session_id == session_id
  ]
  if len(traces) != 1:
    raise schema.ContractError(f"{len(traces)} traces match the session, not 1")
  trace = traces[0]

  events: list[dict] = []
  gate = telemetry_linter.TelemetryGate(events.append, context_ref, action_ref)
  for span in trace.spans:
    gate.emit(span.content)

  table = f"{client.project_id}.{client.dataset_id}.{client.table_id}"
  source_uri = f"bqaa://{table}?session_id={session_id}"
  meta = {
      "type": "Trace Summary",
      "title": f"Session {session_id}",
      "description": "What one agent session read and did, by event status.",
      "origin": "derived",
      "status": "draft",
      "tags": ["synthetic", "bqaa-derived", "trace-summary"],
      "sources": [{"id": session_id, "resource": source_uri}],
      "context_ref": context_ref,
      "event_counts": dict(Counter(e["status"] for e in events)),
      "rows_sha256": _rows_sha256(trace),
  }
  body = (
      f"# Session {session_id}\n\n**SYNTHETIC demo data.** Counted from"
      " telemetry, not authored.\n"
  )
  files = {f"derived/{session_id}.md": schema.encode_concept(meta, body)}
  constants = {
      **schema.CONSTANTS,
      "bundle_key": DERIVED_BUNDLE_KEY,
      "source_uri": source_uri,
      "revision": trace.trace_id,
  }
  manifests = schema.load_manifests()
  return files, _adapter.compute_identities(files, constants, manifests)
