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

"""Offline stand-ins for what this demo would keep in BigQuery.

- ``OfflineBigQueryClient`` answers the statement ``Client.list_traces`` sends,
  from rows in memory, and raises ``NotImplementedError`` for anything else. It
  is the class of ``examples/agent_memory``, reused unchanged. That example
  pinned the statement for an older SDK; SDK 0.8.0 still sends the same text,
  and a test compares the two.
- ``PayloadStore`` keeps what each published snapshot served, written once.
"""

from __future__ import annotations

from typing import NamedTuple

from semantic_ontology_loop import _compat
from semantic_ontology_loop import schema

_offline = _compat.load_sibling("agent_memory", "offline_bigquery")

# _LIST_TRACES_QUERY of SDK 0.8.0, and the predicates served with it:
# user_id, start_time and limit.
LIST_TRACES_STATEMENT = _offline._LIST_TRACES_STATEMENT
OfflineBigQueryClient = _offline.OfflineBigQueryClient
load_fixture = _offline.load_fixture


class Payload(NamedTuple):
  """One composite context, as served. Nothing in it can be changed."""

  files: tuple[tuple[str, bytes], ...]  # pages and snippets, in rank order
  bindings: tuple[tuple[str, str], ...]  # concept path, table it is drawn from
  type_order: tuple[str, ...]  # what decided the rank
  max_items: int


class PayloadStore:
  """Payloads by ``snapshot_id``. What is written is never replaced."""

  def __init__(self):
    self._payloads: dict[str, Payload] = {}

  def write(self, snapshot_id: str, payload: Payload) -> None:
    """Keep ``payload``, or raise if the snapshot already holds another one."""
    if self._payloads.setdefault(snapshot_id, payload) != payload:
      raise schema.ContractError("the snapshot already holds another payload")

  def read(self, snapshot_id: str) -> Payload:
    if snapshot_id not in self._payloads:
      raise schema.ContractError("the snapshot has no payload")
    return self._payloads[snapshot_id]
