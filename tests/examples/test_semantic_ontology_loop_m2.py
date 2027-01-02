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

"""Hermetic tests for milestone M2 of examples/semantic_ontology_loop (#938).

No network, credentials or model. Every fixture is SYNTHETIC.
"""

from __future__ import annotations

import copy
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from bigquery_agent_analytics import Client
from bigquery_agent_analytics import client as sdk_client
from bigquery_agent_analytics import TraceFilter

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
DEMO = EXAMPLES / "semantic_ontology_loop"

# The demo is a package, so none of its modules takes a bare name such as
# ``run`` that the sibling examples use. Nothing stays on sys.path.
sys.path.insert(0, str(EXAMPLES))
from semantic_ontology_loop import compiler  # noqa: E402
from semantic_ontology_loop import dual_store  # noqa: E402
from semantic_ontology_loop import offline_store  # noqa: E402
from semantic_ontology_loop import schema  # noqa: E402
from semantic_ontology_loop import steward_queue  # noqa: E402
from semantic_ontology_loop import telemetry_linter  # noqa: E402

sys.path.remove(str(EXAMPLES))

V1_REF = "okf:env-semantic-loop#9f5a3a49ba8b"
V2_REF = "okf:env-semantic-loop#d95092ed35b5"
V1_FILES = schema.read_bundle()
V2_FILES = schema.read_bundle(schema.V2_BUNDLE)
V1_IDS = json.loads(schema.V1_IDENTITIES.read_text("utf-8"))
V2_IDS = json.loads(schema.V2_IDENTITIES.read_text("utf-8"))
METRIC = "metrics/emea-net-revenue-retention.md"
POLICY = "policies/emea-region-membership.md"
SNIPPET = "snippets/benelux-filter.md"
DERIVED = "derived/synthetic-week-0.md"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def test_v2_changes_the_benelux_rule_only():
  concepts = schema.decode_bundle(V2_FILES)  # refuses what won't round-trip
  changed = {p for p in V2_FILES if V2_FILES[p] != V1_FILES.get(p)}
  assert changed == {POLICY, SNIPPET}
  assert set(V1_FILES) < set(V2_FILES)
  assert concepts[POLICY]["benelux_treatment"] == "excluded_after_q2"
  assert concepts[POLICY]["benelux_excluded_after"] == "2026-06-30"
  assert all(b"SYNTHETIC" in raw for raw in V2_FILES.values())

  ids = schema.compute_identities(V2_FILES)
  assert {k: V2_IDS[k] for k in ids} == ids
  assert V2_IDS["inputs"] == schema.CONSTANTS
  assert ids["snapshot_id"] != V1_IDS["snapshot_id"]


# --------------------------------------------------------------------------
# Offline BigQuery stand-in
# --------------------------------------------------------------------------

WEEK_0 = datetime(2026, 9, 21, tzinfo=timezone.utc)
USER = "synthetic-user-1"


@pytest.fixture
def rows() -> list[dict]:
  return offline_store.load_fixture(compiler.WEEK_0_EVENTS).rows


def _list(rows, **criteria) -> list[tuple]:
  client = compiler.offline_client(rows)
  return [
      (t.session_id, t.user_id, len(t.spans))
      for t in client.list_traces(TraceFilter(**criteria))
  ]


def test_stand_in_serves_the_statement_of_this_sdk():
  # If this fails, the SDK changed its query. Check that the rows of the
  # stand-in are still the ones BigQuery would return before pinning it again.
  assert offline_store.LIST_TRACES_STATEMENT == sdk_client._LIST_TRACES_QUERY


def test_stand_in_applies_user_start_time_and_limit(rows):
  week_0 = ("synthetic-week-0", USER, 5)
  earlier = ("synthetic-earlier-week", USER, 1)
  other = ("synthetic-week-0", "synthetic-user-2", 1)
  assert _list(rows) == [other, week_0, earlier]
  assert _list(rows, user_id=USER) == [week_0, earlier]
  assert _list(rows, start_time=WEEK_0) == [other, week_0]
  assert _list(rows, user_id=USER, start_time=WEEK_0) == [week_0]
  assert _list(rows, limit=1) == [other]


@pytest.mark.parametrize(
    "criteria",
    [
        {"end_time": WEEK_0},
        {"agent_id": "emea_finance_agent"},
        {"root_agent_name": "emea_finance_agent"},
        {"session_ids": ["synthetic-week-0"]},
        {"has_error": False},
        {"event_types": ["TOOL_COMPLETED"]},
        {"experiment_id": "e-1"},
        {"custom_labels": {"team": "finance"}},
    ],
)
def test_stand_in_refuses_other_predicates(rows, criteria):
  with pytest.raises(NotImplementedError):
    _list(rows, user_id=USER, **criteria)


def test_stand_in_refuses_other_statements(rows):
  client = compiler.offline_client(rows)
  with pytest.raises(NotImplementedError):
    client.get_trace("synthetic-week-0-trace")
  with pytest.raises(NotImplementedError):
    offline_store.OfflineBigQueryClient(rows).query("SELECT 1")


# --------------------------------------------------------------------------
# Compiler
# --------------------------------------------------------------------------


def _compile(rows, session_id="synthetic-week-0", **criteria):
  return compiler.compile_session(
      compiler.offline_client(rows),
      TraceFilter(**{"user_id": USER, "start_time": WEEK_0, **criteria}),
      session_id,
      V1_REF,
      "act:synthetic-week-0",
  )


def _sha256_of_bundles() -> dict[str, str]:
  return {
      str(p): hashlib.sha256(p.read_bytes()).hexdigest()
      for p in sorted(schema.FIXTURES.rglob("*"))
      if p.is_file()
  }


def test_week_0_compiles_through_the_real_list_traces(rows, monkeypatch):
  real, calls = Client.list_traces, []

  def recording(self, criteria):
    calls.append(criteria)
    return real(self, criteria)

  monkeypatch.setattr(Client, "list_traces", recording)
  files, ids = _compile(rows)
  assert len(calls) == 1
  assert {path: raw.decode("utf-8") for path, raw in files.items()} == {
      DERIVED: (
          "---\n"
          "context_ref: okf:env-semantic-loop#9f5a3a49ba8b\n"
          "description: What one agent session read and did, by event status.\n"
          "event_counts:\n"
          "  APPLIED: 1\n"
          "  OK: 4\n"
          "origin: derived\n"
          "rows_sha256:"
          " 171dec717716cbc570905be6cef7f7a8b6bb53047277ae4997bade8905e5165c\n"
          "sources:\n"
          "- id: synthetic-week-0\n"
          f"  resource: {schema.CONSTANTS['source_uri']}\n"
          "status: draft\n"
          "tags:\n"
          "- synthetic\n"
          "- bqaa-derived\n"
          "- trace-summary\n"
          "title: Session synthetic-week-0\n"
          "type: Trace Summary\n"
          "---\n"
          "# Session synthetic-week-0\n"
          "\n"
          "**SYNTHETIC demo data.** Counted from telemetry, not authored.\n"
      )
  }
  schema.decode_bundle(files)
  assert ids["snapshot_id"] == (
      "sha256:1f040f818da391341d02a7c77e9b179324b638bfa0b86ce264837d470b05cfa8"
  )


def test_compiling_neither_reads_nor_changes_the_canonical_bundle(
    rows, monkeypatch
):
  before = _sha256_of_bundles()
  rows_before = copy.deepcopy(rows)
  monkeypatch.setattr(schema, "read_bundle", None)
  files, ids = _compile(rows)
  assert _sha256_of_bundles() == before
  assert rows == rows_before
  assert not set(files) & (set(V1_FILES) | set(V2_FILES))
  # The same files under the canonical bundle_key would be another snapshot.
  canonical = schema.compute_identities(files)
  for name in ("observation_id", "snapshot_id", "publication_id"):
    assert ids[name] != canonical[name]


@pytest.mark.parametrize(
    "column, value",
    [
        ("timestamp", WEEK_0 + timedelta(hours=20)),
        ("event_type", "TOOL_ERROR"),
        ("agent", "another_agent"),
        ("session_id", "synthetic-week-9"),
        ("invocation_id", "synthetic-week-0-inv-2"),
        # Not in the digest. The filter drops the row, and that changes it.
        ("user_id", "synthetic-user-3"),
        ("trace_id", "synthetic-week-0-other-trace"),
        ("span_id", "synthetic-week-0-span-0"),
        ("parent_span_id", None),
        ("content", {"kind": telemetry_linter.KIND_RETRIEVE, "rank": 9}),
        ("content_parts", [{"mime_type": "text/plain", "text": "x"}]),
        ("attributes", {"root_agent_name": "emea_finance_agent", "n": 1}),
        ("latency_ms", {"total_ms": 999}),
        ("status", "ERROR"),
        ("error_message", "x"),
        ("is_truncated", True),
    ],
)
def test_any_edit_to_a_row_changes_the_snapshot(rows, column, value):
  _, before = _compile(rows)
  row = rows[2]
  assert row["session_id"] == "synthetic-week-0" and row[column] != value
  row[column] = {**row["content"], **value} if column == "content" else value
  _, after = _compile(rows)
  assert after["snapshot_id"] != before["snapshot_id"]
  assert after["publication_id"] != before["publication_id"]


def test_identities_name_the_session_that_was_read(rows):
  _, before = _compile(rows)
  for row in rows[1:]:
    row["session_id"] = "synthetic-week-9"
  files, after = _compile(rows, session_id="synthetic-week-9")
  assert after["observation_id"] != before["observation_id"]
  assert b"?session_id=synthetic-week-9" in files["derived/synthetic-week-9.md"]


def test_rows_outside_the_session_do_not_change_the_snapshot(rows):
  _, before = _compile(rows)
  for row in (rows[0], rows[-1]):
    row["content"] = {"text": "never read"}
  assert _compile(rows[::-1])[1] == before
  del rows[2]
  assert _compile(rows)[1]["snapshot_id"] != before["snapshot_id"]


@pytest.mark.parametrize(
    "content",
    [
        {"text_summary": "private text"},
        {"sql": "private text"},
        {"rank": "private text"},
        {"context_ref": V2_REF},
        {"action_ref": "act:other"},
        {"rank": [1]},
        None,
        "private text",
    ],
)
def test_a_row_the_gate_refuses_stops_the_compiler(rows, content):
  if isinstance(content, dict):
    content = {**rows[1]["content"], **content}
  rows[1]["content"] = content
  with pytest.raises(telemetry_linter.TelemetryRejected) as caught:
    _compile(rows)
  assert "private text" not in str(caught.value)


def test_rows_the_adk_plugin_writes_are_refused(rows):
  # The plugin puts the result of a tool in a field next to the tool's name.
  event = rows[1]["content"]
  rows[1]["content"] = {"tool": "ontology_search", "result": event}
  with pytest.raises(telemetry_linter.TelemetryRejected):
    _compile(rows)


def test_text_outside_the_events_is_not_copied(rows):
  rows[1]["error_message"] = "private text"
  rows[2]["attributes"]["note"] = "private text"
  ((_, raw),) = _compile(rows)[0].items()
  assert b"private" not in raw
  assert USER.encode() not in raw


def test_compiler_needs_exactly_one_trace(rows):
  with pytest.raises(schema.ContractError, match="2 traces"):
    _compile(rows, user_id=None)
  with pytest.raises(schema.ContractError, match="0 traces"):
    _compile(rows, session_id="synthetic-week-9")
  for bad in ("../policies/week-0", "week-0/../../x", "week-0\n", "", None, 5):
    with pytest.raises(schema.ContractError, match="session_id"):
      _compile(rows, session_id=bad)


# --------------------------------------------------------------------------
# Payload store, aspects and the catalog push
# --------------------------------------------------------------------------

ANALYST = "analyst@example.test"
COLLEAGUE = "colleague@example.test"
STEWARD = "steward@example.test"
PRINCIPALS = (ANALYST, COLLEAGUE, STEWARD)
TABLE = "bq://synthetic-emea-finance.revenue.renewal_cohort"
DISCOVER = ("discover", dual_store.ENTRY_GROUP)
PUBLISH = ("publish", dual_store.ENTRY_GROUP)
READ = ("read", TABLE)


class World:
  """A store with v1 published, its queue, and the telemetry written."""

  def __init__(self, files=V1_FILES, manifests=None):
    grants = {(who, *what) for who in PRINCIPALS for what in (DISCOVER, READ)}
    self.policy = dual_store.LocalPolicy(grants | {(STEWARD, *PUBLISH)})
    self.store = dual_store.DualStore(self.policy, manifests)
    self.events: list[dict] = []
    self.queue = steward_queue.StewardQueue(self.store, self.events.append)
    self.first = self.store.publish(STEWARD, files)

  def state(self) -> tuple:
    """Everything a refused call must leave as it was."""
    return (
        self.store.aspects,
        dict(self.store._payloads._payloads),
        dict(self.store._publications),
        dict(self.store._refs),
        dict(self.queue._drafts),
        dict(self.queue._citations),
        list(self.events),
    )


@pytest.fixture
def world() -> World:
  return World()


def _edited(files, path, **changes) -> dict[str, bytes]:
  """``files`` with one file's frontmatter changed; None removes a key."""
  meta, body = schema.decode_concept(files[path])
  meta = {k: v for k, v in {**meta, **changes}.items() if v is not None}
  return {**files, path: schema.encode_concept(meta, body)}


def test_publish_writes_the_payload_and_the_pins(world):
  published = world.store.publish(STEWARD, V2_FILES)
  payload = world.store.current(ANALYST).payload
  assert payload.files == tuple(
      (path, (schema.V2_BUNDLE / path).read_bytes())
      for path in (
          METRIC,
          POLICY,
          "segments/benelux-renewals.md",
          "actions/apply-emea-retention-credit.md",
          SNIPPET,
      )
  )
  assert payload.bindings == ((METRIC, TABLE), (SNIPPET, TABLE))
  assert payload.type_order == dual_store.TYPE_ORDER
  assert payload.max_items == telemetry_linter.MAX_RANK

  assert published == (
      V2_REF,
      V2_IDS["publication_id"],
      V2_IDS["snapshot_id"],
      frozenset({TABLE}),
  )
  assert world.store.aspects == {
      "okf": {
          "snapshot_id": V2_IDS["snapshot_id"],
          "file_sha256": V2_IDS["file_sha256"],
      },
      "okf-context-runtime": {
          "publication_id": V2_IDS["publication_id"],
          "published_snapshot_id": V2_IDS["snapshot_id"],
          "managed_by_profile": "semantic-ontology-loop",
          "managed_by_version": "okf-context/1",
      },
  }


def test_payload_is_written_once(world, monkeypatch):
  payload = world.store.current(ANALYST).payload
  world.store.publish(STEWARD, V2_FILES)
  assert world.store.fetch(ANALYST, V1_REF).payload is payload
  # The same content again is fine, and it is not written a second time.
  assert world.store.publish(STEWARD, V1_FILES) == world.first
  assert world.store.current(ANALYST).payload is payload

  # If the ranking changes, the same snapshot would get another payload.
  world.store.publish(STEWARD, V2_FILES)
  before = world.state()
  monkeypatch.setattr(dual_store, "TYPE_ORDER", dual_store.TYPE_ORDER[::-1])
  with pytest.raises(schema.ContractError, match="already holds"):
    world.store.publish(STEWARD, V1_FILES)
  assert world.state() == before
  assert world.store.current(ANALYST).context_ref == V2_REF


def test_payload_store_refuses_a_second_payload_and_an_unknown_key():
  store = offline_store.PayloadStore()
  payload = offline_store.Payload((("a.md", b"a"),), (), (), 1)
  store.write("sha256:1", payload)
  store.write("sha256:1", payload)
  with pytest.raises(schema.ContractError, match="already holds"):
    store.write("sha256:1", payload._replace(files=(("a.md", b"b"),)))
  assert store.read("sha256:1") == payload
  with pytest.raises(schema.ContractError, match="no payload"):
    store.read("sha256:2")


def test_later_edits_by_the_caller_change_nothing():
  files = {path: bytearray(raw) for path, raw in V1_FILES.items()}
  manifests = {n: bytearray(raw) for n, raw in schema.load_manifests().items()}
  world = World(files, manifests)
  before = world.state()
  files[POLICY][:] = b"changed"
  del files[METRIC]
  manifests["resolver-manifest"][:] = b"{}"
  manifests["semantic-config"][:] = b"{}"
  aspects = world.store.aspects
  aspects["okf-context-runtime"]["publication_id"] = "sha256:0"
  assert world.state() == before
  assert dict(world.store.current(ANALYST).payload.files) == V1_FILES
  assert world.store.publish(STEWARD, V1_FILES) == world.first


def test_catalog_push_moves_okf_only(world):
  before = world.store.aspects
  served = world.store.current(ANALYST)
  world.store.simulate_kcmd_push(V2_FILES)
  after = world.store.aspects
  assert before["okf"]["snapshot_id"] == V1_IDS["snapshot_id"]
  assert after["okf"]["snapshot_id"] == V2_IDS["snapshot_id"]
  assert after["okf"]["file_sha256"] == V2_IDS["file_sha256"]
  assert after["okf-context-runtime"] == before["okf-context-runtime"]
  assert world.store.current(ANALYST) == served
  assert dict(served.payload.files) == V1_FILES
  # Nor does a push make v2 readable under the ref it would get.
  _denied("discovery", lambda: world.store.fetch(ANALYST, V2_REF))


# What no store or queue takes, whoever brings it.
BAD_FILES = [
    ({POLICY: b"no frontmatter"}, "frontmatter"),
    ({POLICY: V2_FILES[POLICY].decode("utf-8")}, "as bytes"),
    ({POLICY: 5}, "as bytes"),
    ({"policy.md": V2_FILES[POLICY]}, "concept path"),
    ({"index.md": V2_FILES[POLICY]}, "concept path"),
    ({"../policies/x.md": V2_FILES[POLICY]}, "concept path"),
    ({"policies/x.md\n": V2_FILES[POLICY]}, "concept path"),
    ({"policies/x.txt": V2_FILES[POLICY]}, "concept path"),
    ({"policies/UPPER.md": V2_FILES[POLICY]}, "concept path"),
    ({5: V2_FILES[POLICY]}, "concept path"),
]


@pytest.mark.parametrize("files, reason", BAD_FILES)
def test_malformed_bundle_is_refused_by_publish_and_push(world, files, reason):
  before = world.state()
  for call in (
      lambda: world.store.publish(STEWARD, {**V1_FILES, **files}),
      lambda: world.store.simulate_kcmd_push({**V1_FILES, **files}),
  ):
    with pytest.raises(schema.ContractError, match=reason):
      call()
  assert world.state() == before


def test_empty_manifests_do_not_fall_back_to_the_files(world):
  with pytest.raises(KeyError, match="resolver-manifest"):
    dual_store.DualStore(world.policy, {})


def test_catalog_push_alone_serves_nothing(world):
  store = dual_store.DualStore(world.policy)
  store.simulate_kcmd_push(V1_FILES)
  assert store.aspects["okf-context-runtime"] == {}
  _denied("discovery", lambda: store.current(ANALYST))


LINK = "https://console.cloud.google.com/bigquery?p=synthetic-emea-finance"
CRM = LINK + "&d=crm&t=contracts"


@pytest.mark.parametrize(
    "files, reason",
    [
        ({}, "needs a metric"),
        ({p: r for p, r in V1_FILES.items() if p != METRIC}, "needs a metric"),
        (_edited(V1_FILES, METRIC, resource=None), "bound to a table"),
        (_edited(V1_FILES, METRIC, resource=CRM), "unresolved"),
        (_edited(V1_FILES, METRIC, resource=[CRM]), "not a link"),
        (_edited(V1_FILES, POLICY, sources=None), "no sources"),
        (_edited(V1_FILES, POLICY, sources=[]), "no sources"),
        (_edited(V1_FILES, POLICY, sources=["week-0"]), "without a resource"),
        (_edited(V1_FILES, POLICY, sources=[{"id": "x"}]), "without a res"),
        (_edited(V1_FILES, POLICY, sources=[{"resource": CRM}]), "unresolved"),
        (
            _edited(V1_FILES, POLICY, sources=[{"resource": "bqaa://crm.x"}]),
            "unresolved",
        ),
        (_edited(V1_FILES, POLICY, type="snippet"), "a type"),
        (
            {
                **V1_FILES,
                **{f"policies/p{n}.md": V1_FILES[POLICY] for n in range(97)},
            },
            "that many",
        ),
    ],
)
def test_refused_publication_changes_nothing(world, files, reason):
  world.store.simulate_kcmd_push(V2_FILES)
  before = world.state()
  with pytest.raises(schema.ContractError, match=reason):
    world.store.publish(STEWARD, files)
  assert world.state() == before


# --------------------------------------------------------------------------
# The eight access cases
# --------------------------------------------------------------------------


def _denied(scope, call) -> None:
  """``call`` is refused, and the error holds nothing but the scope."""
  with pytest.raises(dual_store.AccessDenied) as caught:
    call()
  assert caught.value.args == (f"ACCESS_DENIED ({scope})",)
  assert vars(caught.value) == {"scope": scope}
  assert caught.value.__cause__ is None and caught.value.__context__ is None


def _every_read(world, who, scope) -> None:
  """All ways to read are refused, and none of them leaves a trace."""
  before = world.state()
  _denied(scope, lambda: world.store.current(who))
  _denied(scope, lambda: world.store.fetch(who, V1_REF))
  _denied(scope, lambda: world.queue.ontology_search(who, "EMEA"))
  _denied(scope, lambda: world.queue.ontology_submit_feedback(who, V1_REF, 1))
  _denied(scope, lambda: world.queue.submit(who, {SNIPPET: b""}))
  _denied(scope, lambda: world.queue.draft_from_checkout(who, schema.V2_BUNDLE))
  assert world.state() == before


def test_access_1_data_without_discovery(world):
  world.policy.revoke(ANALYST, *DISCOVER)
  _every_read(world, ANALYST, "discovery")


def test_access_2_discovery_without_data(world):
  world.policy.revoke(ANALYST, *READ)
  _every_read(world, ANALYST, "data")


def test_access_3_both(world):
  found = world.queue.ontology_search(ANALYST, "EMEA")
  assert found["context_ref"] == V1_REF
  assert [item["rank"] for item in found["items"]] == [1, 2, 3, 4]
  texts = [item["text"].encode("utf-8") for item in found["items"]]
  assert texts == [raw for _, raw in world.store.current(ANALYST).payload.files]
  assert sorted(texts) == sorted(V1_FILES.values())


def test_access_4_an_old_ref_gives_a_second_caller_no_access(world):
  world.store.publish(STEWARD, V2_FILES)
  ref = world.store.fetch(ANALYST, V1_REF).context_ref
  assert world.store.fetch(COLLEAGUE, ref).context_ref == V1_REF
  world.policy.revoke(COLLEAGUE, *READ)
  _denied("data", lambda: world.store.fetch(COLLEAGUE, ref))
  _denied("discovery", lambda: world.store.fetch("outsider", ref))
  assert dict(world.store.fetch(ANALYST, ref).payload.files) == V1_FILES


@pytest.mark.parametrize(
    "right, scope", [(READ, "data"), (DISCOVER, "discovery")]
)
def test_access_5_revocation_works_at_once(world, right, scope):
  world.store.publish(STEWARD, V2_FILES)
  for ref in (V1_REF, V2_REF):
    world.store.fetch(ANALYST, ref)
  world.policy.revoke(ANALYST, *right)
  _every_read(world, ANALYST, scope)
  _denied(scope, lambda: world.store.fetch(ANALYST, V2_REF))
  world.store.current(COLLEAGUE)


def test_access_6_no_policy_no_access(world, monkeypatch):
  before = world.state()
  draft = world.queue.submit(ANALYST, {SNIPPET: V2_FILES[SNIPPET]})

  def unavailable(principal, permission, resource):
    raise TimeoutError(f"no answer for {principal}")

  with monkeypatch.context() as patch:
    patch.setattr(world.policy, "allows", unavailable)
    for call in (
        lambda: world.store.current(ANALYST),
        lambda: world.store.fetch(ANALYST, V1_REF),
        lambda: world.store.fetch(ANALYST, "okf:x#0"),
        lambda: world.store.fetch(ANALYST, ""),
        lambda: dual_store.DualStore(world.policy).current(ANALYST),
        lambda: world.queue.ontology_search(ANALYST, "EMEA"),
        lambda: world.queue.ontology_submit_feedback(ANALYST, V1_REF, 1),
        lambda: world.queue.submit(ANALYST, {SNIPPET: V2_FILES[SNIPPET]}),
        lambda: world.queue.drafts(STEWARD),
        lambda: world.queue.citations(STEWARD),
        lambda: world.queue.publish(STEWARD, draft),
        lambda: world.store.publish(STEWARD, V2_FILES),
    ):
      _denied("policy", call)
    # An answer that is not a plain yes is a no.
    for answer in (None, "yes", 1, [True]):
      patch.setattr(world.policy, "allows", lambda *grant: answer)
      with pytest.raises(dual_store.AccessDenied):
        world.store.current(ANALYST)
  assert world.state()[:4] == before[:4]
  assert world.events == []


def test_access_7_only_a_steward_publishes(world):
  draft = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  before = world.state()
  for who in (ANALYST, "outsider", "", None):
    _denied("publish", lambda: world.queue.publish(who, draft))
    _denied("publish", lambda: world.queue.publish(who, "draft-99"))
    _denied("publish", lambda: world.store.publish(who, V2_FILES))
    _denied("publish", lambda: world.queue.drafts(who))
    _denied("publish", lambda: world.queue.citations(who))
  assert world.state() == before


def test_access_8_a_draft_is_invisible(world):
  draft = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  # Asking for it looks the same as asking for something that isn't there.
  for ref in (draft, V2_REF, V2_IDS["publication_id"], "okf:x#0", None, [], ""):
    _denied("discovery", lambda: world.store.fetch(ANALYST, ref))
  found = world.queue.ontology_search(ANALYST, "Benelux excluded after Q2")
  assert found["context_ref"] == V1_REF
  assert "excluded" not in json.dumps(found)

  world.queue.publish(STEWARD, draft)
  found = world.queue.ontology_search(ANALYST, "Benelux excluded after Q2")
  assert found["context_ref"] == V2_REF
  assert "excluded_after_q2" in json.dumps(found)


# --------------------------------------------------------------------------
# Steward queue
# --------------------------------------------------------------------------


def _states(world) -> list[str]:
  return [draft.state for draft in world.queue.drafts(STEWARD)]


def _propose(world, path, raw) -> str:
  """Propose one file the way an agent does, and return the draft ID."""
  created = world.queue.ontology_create_page(ANALYST, path, raw.decode("utf-8"))
  assert created["state"] == "DRAFT"
  return created["draft_id"]


def test_benelux_draft_is_held_until_it_is_published(world):
  before = _sha256_of_bundles()
  served = world.store.current(ANALYST)
  draft_id = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  (draft,) = world.queue.drafts(STEWARD)
  assert draft == (
      draft_id,
      "DRAFT",
      ((POLICY, V2_FILES[POLICY]), (SNIPPET, V2_FILES[SNIPPET])),
      ((POLICY, V1_FILES[POLICY]), (SNIPPET, None)),
  )
  assert world.store.current(ANALYST) == served

  published = world.queue.publish(STEWARD, draft_id)
  assert published.publication_id == V2_IDS["publication_id"]
  assert _states(world) == ["PUBLISHED"]
  assert dict(world.store.current(ANALYST).payload.files) == V2_FILES
  assert world.store.fetch(ANALYST, V1_REF) == served
  assert _sha256_of_bundles() == before
  with pytest.raises(schema.ContractError, match="no open draft"):
    world.queue.publish(STEWARD, draft_id)
  with pytest.raises(schema.ContractError, match="no open draft"):
    world.queue.publish(STEWARD, "draft-99")


def test_derived_draft_leaves_the_canonical_files_as_they_are(world, rows):
  files, _ = _compile(rows)
  draft = world.queue.submit(ANALYST, files)
  assert world.store.current(ANALYST).context_ref == V1_REF
  world.queue.publish(STEWARD, draft)
  hashes = world.store.aspects["okf"]["file_sha256"]
  assert hashes.pop(DERIVED) == hashlib.sha256(files[DERIVED]).hexdigest()
  assert hashes == V1_IDS["file_sha256"]


def test_conflicting_snippet_is_blocked_until_the_page_agrees(world):
  snippet = _propose(world, SNIPPET, V2_FILES[SNIPPET])
  before = world.state()
  with pytest.raises(schema.ContractError, match="conflicts") as caught:
    world.queue.publish(STEWARD, snippet)
  assert "excluded_after_q2" not in str(caught.value)
  assert world.state() == before
  assert _states(world) == ["DRAFT"]

  page = _propose(world, POLICY, V2_FILES[POLICY])
  world.queue.publish(STEWARD, page)
  world.queue.publish(STEWARD, snippet)
  assert _states(world) == ["PUBLISHED", "PUBLISHED"]
  assert world.store.current(ANALYST).context_ref == V2_REF

  # The other way round, a page can't change under a published snippet.
  page = _propose(world, POLICY, V1_FILES[POLICY])
  with pytest.raises(schema.ContractError, match="conflicts"):
    world.queue.publish(STEWARD, page)
  assert world.store.current(ANALYST).context_ref == V2_REF


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"asserts": {"benelux_treatment": "included"}}, "conflicts"),
        ({"asserts": {"nordics_treatment": "excluded"}}, "conflicts"),
        ({"asserts": {}}, "no fact"),
        ({"asserts": None}, "no fact"),
        ({"asserts": "benelux_treatment"}, "no fact"),
        ({"about": None}, "not about a page"),
        ({"about": "policies/other.md"}, "not about a page"),
        ({"about": SNIPPET}, "not about a page"),
        ({"about": [POLICY]}, "not about a page"),
    ],
)
def test_snippet_must_restate_a_fact_of_its_page(changes, reason):
  world = World(V2_FILES)
  before = world.state()
  with pytest.raises(schema.ContractError, match=reason):
    world.store.publish(STEWARD, _edited(V2_FILES, SNIPPET, **changes))
  assert world.state() == before


@pytest.mark.parametrize(
    "fact, claim", [(True, 1), (0, False), (1, 1.0), ([True], [1])]
)
def test_snippet_must_restate_a_fact_with_its_type(world, fact, claim):
  page = _edited(V2_FILES, POLICY, fact=fact)
  before = world.state()
  with pytest.raises(schema.ContractError, match="conflicts"):
    world.store.publish(
        STEWARD, _edited(page, SNIPPET, asserts={"fact": claim})
    )
  assert world.state() == before
  world.store.publish(STEWARD, _edited(page, SNIPPET, asserts={"fact": fact}))


def _manifests_with(*links) -> dict[str, bytes]:
  manifests = schema.load_manifests()
  resolver = json.loads(manifests["resolver-manifest"])
  for link, table, status in links:
    resolver["resolved"].append(
        {"authored": link, "canonical": table, "status": status}
    )
  return {**manifests, "resolver-manifest": json.dumps(resolver).encode()}


RESTRICTED = "bq://synthetic-emea-finance.crm.contracts"


@pytest.mark.parametrize(
    "table, status, reason",
    [
        (RESTRICTED, "resolved", "source tables"),
        # Without a resolved link, it doesn't matter what the manifest guesses.
        (TABLE, "unresolved", "unresolved source"),
    ],
)
@pytest.mark.parametrize("field", ["resource", "sources"])
def test_draft_from_a_restricted_table_is_blocked(table, status, reason, field):
  world = World(manifests=_manifests_with((CRM, table, status)))
  value = CRM if field == "resource" else [{"resource": CRM}]
  raw = _edited(V1_FILES, POLICY, **{field: value})[POLICY]
  draft = _propose(world, POLICY, raw)
  before = world.state()
  with pytest.raises(schema.ContractError, match=reason) as caught:
    world.queue.publish(STEWARD, draft)
  assert "crm" not in str(caught.value)
  assert world.state() == before


@pytest.mark.parametrize(
    "grants",
    [
        {(ANALYST, *PUBLISH): False},
        [(ANALYST, *PUBLISH)],
        {(ANALYST, "publish")},
        {(ANALYST, "publish", 5)},
        {("", *PUBLISH)},
        {"abc"},
    ],
)
def test_policy_takes_only_a_set_of_grants(grants):
  with pytest.raises(schema.ContractError, match="grants"):
    dual_store.LocalPolicy(grants)


def test_every_table_of_the_publication_is_checked():
  files = _edited(V1_FILES, POLICY, resource=CRM)
  world = World(files, _manifests_with((CRM, RESTRICTED, "resolved")))
  for tables in ((TABLE,), (RESTRICTED,), ()):
    grants = {(ANALYST, *DISCOVER), *((ANALYST, "read", t) for t in tables)}
    world.store._policy = dual_store.LocalPolicy(grants)
    _denied("data", lambda: world.store.current(ANALYST))
  grants |= {(ANALYST, "read", TABLE), (ANALYST, "read", RESTRICTED)}
  world.store._policy = dual_store.LocalPolicy(grants)
  assert dict(world.store.current(ANALYST).payload.files) == files


def test_dropping_a_restricted_table_is_blocked():
  # Without the table, callers who can't read it would get the rest of the page.
  both = _edited(V1_FILES, POLICY, resource=CRM)
  manifests = _manifests_with((CRM, RESTRICTED, "resolved"))
  world = World(both, manifests)
  _denied("data", lambda: world.store.current(ANALYST))
  before = world.state()
  with pytest.raises(schema.ContractError, match="source tables"):
    world.store.publish(STEWARD, V1_FILES)
  assert world.state() == before


@pytest.mark.parametrize(
    "right, scope", [(READ, "data"), (DISCOVER, "discovery")]
)
def test_steward_must_be_able_to_read_what_is_published(world, right, scope):
  draft = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  world.queue.ontology_submit_feedback(ANALYST, V1_REF, 1)
  assert dict(world.queue.drafts(STEWARD)[0].base)[POLICY] == V1_FILES[POLICY]
  world.policy.revoke(STEWARD, *right)
  before = world.state()
  _denied(scope, lambda: world.queue.drafts(STEWARD))
  _denied(scope, lambda: world.queue.citations(STEWARD))
  _denied(scope, lambda: world.queue.publish(STEWARD, draft))
  _denied(scope, lambda: world.queue.publish(STEWARD, "draft-99"))
  assert world.state() == before


def test_draft_of_an_outdated_file_is_blocked(world):
  raw = _edited(V1_FILES, POLICY, description="Another edit.")[POLICY]
  outdated = _propose(world, POLICY, raw)
  new = world.queue.draft_from_checkout(COLLEAGUE, schema.V2_BUNDLE)
  world.queue.publish(STEWARD, new)
  with pytest.raises(schema.ContractError, match="changed after"):
    world.queue.publish(STEWARD, outdated)
  assert world.store.current(ANALYST).context_ref == V2_REF
  assert _states(world) == ["DRAFT", "PUBLISHED"]


@pytest.mark.parametrize(
    "files, reason",
    [
        ({}, "changes nothing"),
        *BAD_FILES,
        ({POLICY: _edited(V2_FILES, POLICY, origin=None)[POLICY]}, "derived"),
        ({POLICY: _edited(V2_FILES, POLICY, origin="a")[POLICY]}, "derived"),
        ({POLICY: _edited(V2_FILES, POLICY, status="stable")[POLICY]}, "draft"),
    ],
)
def test_refused_draft_is_not_kept(world, files, reason):
  with pytest.raises(schema.ContractError, match=reason):
    world.queue.submit(ANALYST, files)
  assert world.queue.drafts(STEWARD) == ()


def test_draft_can_not_be_edited_after_it_was_submitted(world):
  raw = bytearray(V2_FILES[POLICY])
  draft = world.queue.submit(ANALYST, {POLICY: raw})
  raw[:] = V1_FILES[POLICY].replace(b"included", b"whatever")
  world.queue.publish(STEWARD, draft)
  served = dict(world.store.current(ANALYST).payload.files)
  assert served[POLICY] == V2_FILES[POLICY]


@pytest.mark.parametrize("text", [None, 5, b"---", "\ud800"])
def test_agent_input_that_is_no_text_is_refused(world, text):
  before = world.state()
  with pytest.raises(schema.ContractError, match="as bytes"):
    world.queue.ontology_create_page(ANALYST, POLICY, text)
  with pytest.raises(schema.ContractError, match="concept path"):
    world.queue.ontology_create_page(ANALYST, 5, "text")
  with pytest.raises(schema.ContractError, match="must be text"):
    world.queue.ontology_search(ANALYST, text and [text])
  assert world.state() == before


def test_checkout_with_links_out_of_it_is_refused(world, tmp_path):
  outside, checkout = tmp_path / "outside", tmp_path / "checkout"
  for folder in (outside, checkout / "policies"):
    folder.mkdir(parents=True)
  (outside / "secret.md").write_bytes(V2_FILES[POLICY])
  (checkout / POLICY).write_bytes(V2_FILES[POLICY])
  (checkout / "linked").symlink_to(outside)  # a linked folder is not read
  assert schema.read_bundle(checkout) == {POLICY: V2_FILES[POLICY]}

  before = world.state()
  link = checkout / "policies" / "secret.md"
  link.symlink_to(outside / "secret.md")
  with pytest.raises(schema.ContractError, match="regular"):
    world.queue.draft_from_checkout(ANALYST, checkout)
  link.unlink()
  link.mkdir()
  with pytest.raises(schema.ContractError, match="regular"):
    world.queue.draft_from_checkout(ANALYST, checkout)
  assert world.state() == before


def test_checkout_without_changes_gives_no_draft(world):
  with pytest.raises(schema.ContractError, match="changes nothing"):
    world.queue.draft_from_checkout(ANALYST, schema.V1_BUNDLE)
  assert world.queue.drafts(STEWARD) == ()


def test_feedback_only_counts_citations(world):
  draft = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  before = world.queue.ontology_search(ANALYST, "EMEA")
  events = list(world.events)
  for who in (ANALYST, ANALYST, COLLEAGUE):
    world.queue.ontology_submit_feedback(who, V1_REF, 4)
  world.queue.ontology_submit_feedback(ANALYST, V1_REF, 2)
  for rank in (0, 5, -1, True, "1", 1.0, None):
    with pytest.raises(schema.ContractError, match="of that rank"):
      world.queue.ontology_submit_feedback(ANALYST, V1_REF, rank)
  counts = {(V1_REF, schema.ACTION_PATH): 3, (V1_REF, POLICY): 1}
  assert world.queue.citations(STEWARD) == counts
  assert world.events == events
  assert _states(world) == ["DRAFT"]
  assert world.queue.ontology_search(ANALYST, "EMEA") == before

  # A run on the old context can still be counted after a new one is out.
  world.queue.publish(STEWARD, draft)
  world.queue.ontology_submit_feedback(ANALYST, V1_REF, 2)
  world.queue.ontology_submit_feedback(ANALYST, V2_REF, 5)
  with pytest.raises(schema.ContractError, match="of that rank"):
    world.queue.ontology_submit_feedback(ANALYST, V1_REF, 5)
  counts[V1_REF, POLICY] += 1
  counts[V2_REF, SNIPPET] = 1
  assert world.queue.citations(STEWARD) == counts
  world.queue.citations(STEWARD).clear()
  assert world.queue.citations(STEWARD) == counts


def test_telemetry_names_no_caller_query_or_path(world, rows):
  query = "What was net revenue retention for analyst@example.test?"
  world.queue.ontology_search(ANALYST, query)
  world.queue.ontology_submit_feedback(ANALYST, V1_REF, 1)
  draft = world.queue.draft_from_checkout(ANALYST, schema.V2_BUNDLE)
  world.queue.publish(STEWARD, draft)
  assert world.events == [
      {
          "kind": "okf-context:retrieve",
          "context_ref": V1_REF,
          "rank": rank,
          "status": "OK",
      }
      for rank in (1, 2, 3, 4)
  ]
  # The same events are what the Week 0 rows hold.
  assert [row["content"] for row in rows[1:5]] == world.events
  for text in (json.dumps(rows, default=str), *map(str, _compile(rows))):
    assert not [who for who in PRINCIPALS if who in text]


def test_search_goes_through_the_gate(world, monkeypatch):
  def refuse(self, event):
    raise telemetry_linter.TelemetryRejected("refused")

  monkeypatch.setattr(telemetry_linter.TelemetryGate, "emit", refuse)
  with pytest.raises(telemetry_linter.TelemetryRejected):
    world.queue.ontology_search(ANALYST, "EMEA")
  assert world.events == []


def test_search_without_a_match_returns_no_item(world):
  for query in ("headcount", "", "a b"):
    found = world.queue.ontology_search(ANALYST, query)
    assert found == {"context_ref": V1_REF, "items": []}
  assert world.events == []


# --------------------------------------------------------------------------
# Command line and sibling isolation, in a fresh process
# --------------------------------------------------------------------------

# Runs the script as ``python script args`` would, with connections refused.
_RUN_SCRIPT = """
import os, runpy, socket, sys
def refuse(*args, **kwargs):
  sys.exit("the demo opened a connection")
socket.socket.connect = socket.getaddrinfo = refuse
sys.argv = sys.argv[1:]
if sys.path[0] == "":  # not there with PYTHONSAFEPATH
  del sys.path[0]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
try:
  runpy.run_path(sys.argv[0], run_name="__main__")
finally:
  print(sys.modules["bigquery_agent_analytics"].__file__, file=sys.stderr)
"""


@pytest.mark.parametrize("safe_path", ["", "1"])
def test_cli_stage_m2(tmp_path, safe_path):
  env = {k: v for k, v in os.environ.items() if not k.startswith("GOOGLE_")}
  env |= {"PYTHONPATH": str(ROOT / "src"), "PYTHONSAFEPATH": safe_path}
  done = subprocess.run(
      [
          sys.executable,
          "-c",
          _RUN_SCRIPT,
          str(DEMO / "run.py"),
          "--stage",
          "m2",
      ],
      cwd=tmp_path,
      capture_output=True,
      text=True,
      env=env,
      timeout=120,
  )
  assert done.returncode == 0, done.stdout + done.stderr
  assert "SYNTHETIC" in done.stdout
  assert "FAIL" not in done.stdout
  assert done.stdout.count("ok  ") == 9
  assert str(ROOT / "src" / "bigquery_agent_analytics") in done.stderr
  assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("demo_first", [True, False])
def test_suites_pass_together_in_both_orders(demo_first):
  siblings = [
      "tests/examples/test_agent_memory_demo.py",
      "tests/examples/test_okf_bqaa_adapter.py",
      "tests/examples/test_okf_attested_computation.py",
  ]
  this = ["tests/examples/test_semantic_ontology_loop_m2.py"]
  files = this + siblings if demo_first else siblings + this
  done = subprocess.run(
      [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
      + ["-k", "not both_orders and not test_cli_", *files],
      cwd=ROOT,
      capture_output=True,
      text=True,
      timeout=300,
  )
  assert done.returncode == 0, done.stdout + done.stderr
