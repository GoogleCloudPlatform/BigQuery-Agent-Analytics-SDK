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

"""Keep recurring failures in BigQuery under stable issue IDs (#1002).

``record_diagnoses`` appends one row per ``SessionDiagnosis`` to
``agent_issue_evidence``. ``create_issue`` stores one issue, under an ID
derived from its matching fields, in ``agent_issues``. The view
``agent_issues_summary`` joins the two and gives each issue's first seen,
last seen and number of sessions. Evidence rows hold no issue ID and are
never rewritten, so an issue also picks up evidence written before it.

The matching fields are the root agent, failure category, rule ID and tool.
Only a diagnosis that is ``accepted`` with ``anchors_agree`` true can match.
The others are stored as ``waiting``, with a reason, or as ``excluded``.
Sharing these fields means sharing a symptom. It does not prove a shared
cause. See ``docs/failure_diagnosis.md``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import dataclasses
from datetime import datetime
from datetime import timezone
import hashlib
import json
import logging
from typing import Any, Optional

from google.cloud import bigquery

from ._telemetry import with_sdk_labels
from .categorical_evaluator import _categorical_identity_key
from .client import _NO_ATTESTATION
from .client import _parse_tag_payload
from .client import _validated_attributes_object
from .client import _validated_identity_attr
from .client import Client
from .evalbench import _parse_timestamp
from .evalbench import _usable_text
from .failure_diagnosis import OUTCOME_EXCLUDED
from .failure_diagnosis import PRIVATE_SECTIONS
from .failure_diagnosis import REFERENCE_RULES
from .failure_diagnosis import SessionDiagnosis
from .feedback import _validate_dataset_id
from .feedback import _validate_project_id
from .rule_taxonomy import collect_session_facts
from .rule_taxonomy import RULE_CATEGORY_NAMES
from .rule_taxonomy import SessionFacts
from .span_taxonomy import TARGET_GAP_AFTER_SPAN
from .trace import TraceIdentity
from .trace import TraceScope

logger = logging.getLogger("bigquery_agent_analytics." + __name__)

EVIDENCE_TABLE = "agent_issue_evidence"
ISSUES_TABLE = "agent_issues"
SUMMARY_VIEW = "agent_issues_summary"

MATCH_MATCHABLE = "matchable"
MATCH_WAITING = "waiting"
MATCH_EXCLUDED = "excluded"

# ``tool_status`` keeps "no tool call" and "step not found" apart from each
# other and from any tool name. ``tool`` is set only for TOOL_NAMED.
TOOL_NAMED = "tool"
TOOL_NONE = "none"
TOOL_UNKNOWN = "unknown"

# Why a row waits. A diagnosis that was not accepted waits with its outcome
# (``disagreed``, ``engine_only``, ``judge_only`` or ``none``) instead.
WAITING_ANCHORS_DISAGREE = "anchors_disagree"
WAITING_ROOT_AGENT_UNKNOWN = "root_agent_unknown"
WAITING_RULE_UNKNOWN = "rule_unknown"
WAITING_TOOL_UNKNOWN = "tool_unknown"

_SDK_FEATURE = "issue-store"
# BigQuery recommends at most 500 rows per streaming insert request.
_INSERT_BATCH_ROWS = 500
# It refuses a request over 10 MB. The rest is room for the request itself.
_INSERT_BATCH_BYTES = 9_000_000

_EVIDENCE_DDL = """\
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.agent_issue_evidence` (
  evidence_id STRING,
  identity_key STRING,
  session_id STRING,
  user_id STRING,
  root_agent_name STRING,
  app_name STRING,
  experiment_id STRING,
  scope_key STRING,
  failure_time TIMESTAMP,
  diagnosed_at TIMESTAMP,
  outcome STRING,
  accepted BOOL,
  anchors_agree BOOL,
  match_status STRING,
  match_reason STRING,
  failure_category STRING,
  rule_id STRING,
  tool_status STRING,
  tool STRING,
  span_id STRING,
  trace_id STRING,
  context_applied BOOL,
  rule_evidence STRING,
  rationale STRING,
  quote STRING,
  judge_id STRING,
  taxonomy_version STRING,
  created_at TIMESTAMP
)
"""

_ISSUES_DDL = """\
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.agent_issues` (
  issue_id STRING,
  root_agent_name STRING,
  failure_category STRING,
  rule_id STRING,
  tool_status STRING,
  tool STRING,
  title STRING,
  definition STRING,
  created_at TIMESTAMP
)
"""

# A session's newest diagnosis is picked over all its rows, before the
# matchable ones are kept: a session diagnosed again as waiting or excluded
# leaves the issue. Two writers can both insert a new issue, so the view
# also keeps one row per issue ID.
_SUMMARY_VIEW_SQL = """\
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.agent_issues_summary` AS
WITH ranked_evidence AS (
  SELECT
    identity_key,
    match_status,
    root_agent_name,
    failure_category,
    rule_id,
    tool_status,
    tool,
    failure_time,
    ROW_NUMBER() OVER (
      PARTITION BY identity_key
      ORDER BY diagnosed_at DESC, created_at DESC, evidence_id DESC
    ) AS evidence_rank
  FROM `{project}.{dataset}.agent_issue_evidence`
),
ranked_issues AS (
  SELECT
    issue_id,
    root_agent_name,
    failure_category,
    rule_id,
    tool_status,
    tool,
    title,
    definition,
    created_at,
    ROW_NUMBER() OVER (
      PARTITION BY issue_id
      ORDER BY created_at, title, definition
    ) AS issue_rank
  FROM `{project}.{dataset}.agent_issues`
)
SELECT
  issues.issue_id,
  issues.title,
  issues.definition,
  issues.root_agent_name,
  issues.failure_category,
  issues.rule_id,
  issues.tool_status,
  issues.tool,
  issues.created_at,
  MIN(evidence.failure_time) AS first_seen,
  MAX(evidence.failure_time) AS last_seen,
  COUNT(evidence.identity_key) AS session_count
FROM ranked_issues AS issues
LEFT JOIN ranked_evidence AS evidence
  ON evidence.evidence_rank = 1
  AND evidence.match_status = 'matchable'
  AND evidence.root_agent_name = issues.root_agent_name
  AND evidence.failure_category = issues.failure_category
  AND evidence.rule_id = issues.rule_id
  AND evidence.tool_status = issues.tool_status
  AND COALESCE(evidence.tool, '') = COALESCE(issues.tool, '')
WHERE issues.issue_rank = 1
GROUP BY
  issues.issue_id,
  issues.title,
  issues.definition,
  issues.root_agent_name,
  issues.failure_category,
  issues.rule_id,
  issues.tool_status,
  issues.tool,
  issues.created_at
"""

_INSERT_ISSUE_SQL = """\
INSERT INTO `{project}.{dataset}.agent_issues` (
  issue_id, root_agent_name, failure_category, rule_id, tool_status, tool,
  title, definition, created_at
)
SELECT
  @issue_id, @root_agent_name, @failure_category, @rule_id, @tool_status,
  @tool, @title, @definition, @created_at
FROM (SELECT 1 AS one_row)
WHERE NOT EXISTS (
  SELECT 1 FROM `{project}.{dataset}.agent_issues`
  WHERE issue_id = @issue_id
)
"""


@dataclasses.dataclass(frozen=True)
class MatchingFields:
  """The four fields that tie a diagnosis to an issue.

  ``tool`` is None when the failure is not on a tool call. A failure whose
  step was not found has no ``MatchingFields``.

  Raises:
    ValueError: a field is blank, or ``failure_category`` is not one of the
      frozen names a diagnosis can have.
  """

  root_agent_name: str
  failure_category: str
  rule_id: str
  tool: Optional[str]

  def __post_init__(self) -> None:
    for name in ("root_agent_name", "rule_id", "tool"):
      value = getattr(self, name)
      if name == "tool" and value is None:
        continue
      # The rules read a tool logged as "none" as no name. An agent or a
      # rule may be called that.
      usable = _usable_text(value) if name == "tool" else _is_name(value)
      if not isinstance(value, str) or not usable:
        hint = "; pass None for no tool" if name == "tool" else ""
        raise ValueError(f"{name} must be a non-blank name{hint}")
    if self.failure_category not in RULE_CATEGORY_NAMES:
      raise ValueError(
          f"failure_category {self.failure_category!r} is not one of"
          f" {RULE_CATEGORY_NAMES!r}"
      )

  @property
  def tool_status(self) -> str:
    """How ``tool`` is stored: ``tool`` with a name, else ``none``."""
    return TOOL_NONE if self.tool is None else TOOL_NAMED


@dataclasses.dataclass(frozen=True)
class DiagnosedSession:
  """One diagnosis, with what the store needs that it does not hold.

  Attributes:
    diagnosis: from ``diagnose_failed_session`` or ``combine_diagnosis``.
    session_events: the ``agent_events`` rows that were diagnosed.
    identity: ``Trace.identity`` of the resolved trace.
    scope: ``Trace.scope`` of the resolved trace. ``TraceScope()`` is only
      right for a run with no experiment and no labels.
    context_applied: whether the rules or the judge were given a reference
      answer or any private context. If so, no evidence text is stored.
      False does not override a diagnosis that says it was.
    diagnosed_at: when the diagnosis was made, with a time zone. Defaults to
      the time ``record_diagnoses`` is called. Set it when recording older
      diagnoses, because a session's newest one counts.
  """

  diagnosis: SessionDiagnosis
  session_events: Sequence[Mapping[str, Any]]
  identity: TraceIdentity
  scope: TraceScope
  context_applied: bool
  diagnosed_at: Optional[datetime] = None


@dataclasses.dataclass(frozen=True)
class RecordedDiagnosis:
  """How one diagnosis was stored.

  ``match_status`` is ``matchable``, ``waiting`` or ``excluded``, and
  ``match_reason`` says why it is not matchable. ``fields`` is set only when
  it is, and can be passed to ``create_issue``.
  """

  identity_key: str
  match_status: str
  match_reason: Optional[str]
  fields: Optional[MatchingFields]


def record_diagnoses(
    client: Client, sessions: Sequence[DiagnosedSession]
) -> tuple[RecordedDiagnosis, ...]:
  """Append one ``agent_issue_evidence`` row per diagnosis.

  Every input is checked before anything is sent. Recording a diagnosis
  again adds a row but no session: the view counts each identity once, by
  its newest diagnosis. A failed call can therefore be repeated.

  Returns:
    How each diagnosis was stored, in the order given.

  Raises:
    TypeError: an identity, scope, ``context_applied`` or ``diagnosed_at``
      has the wrong type.
    ValueError: the diagnosis, rows, identity and scope do not describe one
      session, no row has a timestamp, ``diagnosed_at`` has no time zone, or
      two diagnoses of one session have the same time.
    RuntimeError: BigQuery refused rows.
  """
  now = datetime.now(timezone.utc)
  rows, recorded = [], []
  seen: set[tuple[str, str]] = set()
  for session in sessions:
    row, result = _evidence_row(session, now)
    key = (row["identity_key"], row["diagnosed_at"])
    if key in seen:
      raise ValueError(
          "two diagnoses of one session have the same time; set diagnosed_at"
          " so that the newest one is known"
      )
    seen.add(key)
    rows.append(row)
    recorded.append(result)
  if not rows:
    return ()

  _create_objects(client)
  table = f"{client.project_id}.{client.dataset_id}.{EVIDENCE_TABLE}"
  for start, batch in _insert_batches(rows):
    errors = client.bq_client.insert_rows_json(
        table, batch, row_ids=[row["evidence_id"] for row in batch]
    )
    if errors:
      raise RuntimeError(
          f"insert into {table} failed after {start} of {len(rows)} rows:"
          f" {errors!r}"
      )
  return tuple(recorded)


def create_issue(
    client: Client,
    fields: MatchingFields,
    *,
    title: Optional[str] = None,
    definition: Optional[str] = None,
) -> str:
  """Create an issue and return its ID.

  The ID is a hash of ``fields``, stored with the issue. Creating an issue
  that exists writes nothing: it keeps its title and definition, and the
  same ID is returned. By default both are built from ``fields``
  alone, never from evidence text. Text passed in is stored as given.

  Two calls at the same moment can each store a row for one new issue. The
  view shows the first of them.
  """
  if type(fields) is not MatchingFields:
    raise TypeError("fields must be MatchingFields")
  for name, value in (("title", title), ("definition", definition)):
    if value is not None and (not isinstance(value, str) or not value.strip()):
      raise ValueError(f"{name} must be non-blank text or None")
  issue_id = _issue_id(fields)
  where = f"on tool {fields.tool}" if fields.tool else "not on a tool call"
  if title is None:
    title = (
        f"{fields.root_agent_name}: {fields.failure_category}"
        f" ({fields.rule_id}), {where}"
    )
  if definition is None:
    definition = (
        f"Failed sessions of root agent {fields.root_agent_name} that the"
        f" rules and the judge both label {fields.failure_category}, by rule"
        f" {fields.rule_id}, {where}. A shared symptom, not a proven cause."
    )
  _create_objects(client)
  values = {
      "issue_id": issue_id,
      "root_agent_name": fields.root_agent_name,
      "failure_category": fields.failure_category,
      "rule_id": fields.rule_id,
      "tool_status": fields.tool_status,
      "tool": fields.tool,
      "title": title,
      "definition": definition,
  }
  parameters = [
      bigquery.ScalarQueryParameter(name, "STRING", value)
      for name, value in values.items()
  ]
  parameters.append(
      bigquery.ScalarQueryParameter(
          "created_at", "TIMESTAMP", datetime.now(timezone.utc)
      )
  )
  job = _run(client, _INSERT_ISSUE_SQL, parameters)
  if job.num_dml_affected_rows == 0:
    logger.info("Issue %s already exists; it was not changed.", issue_id)
  return issue_id


def _insert_batches(
    rows: Sequence[Mapping[str, Any]],
) -> Iterator[tuple[int, Sequence[Mapping[str, Any]]]]:
  """Split rows by number and size; yield each batch and its first index.

  A row over the size limit is sent alone, so that BigQuery decides on it.
  """
  start = size = 0
  for index, row in enumerate(rows):
    # What the client sends for one row, and the separator after it.
    sent = {"json": row, "insertId": row["evidence_id"]}
    row_size = len(json.dumps(sent)) + len(", ")
    if index > start and (
        index - start == _INSERT_BATCH_ROWS
        or size + row_size > _INSERT_BATCH_BYTES
    ):
      yield start, rows[start:index]
      start, size = index, 0
    size += row_size
  if rows:
    yield start, rows[start:]


def _create_objects(client: Client) -> None:
  """Create the tables and the view that do not exist yet."""
  for sql in (_EVIDENCE_DDL, _ISSUES_DDL, _SUMMARY_VIEW_SQL):
    _run(client, sql)


def _run(
    client: Client,
    template: str,
    parameters: Sequence[bigquery.ScalarQueryParameter] = (),
) -> Any:
  """Run one statement, after checking both names it formats in."""
  _validate_project_id(client.project_id)
  _validate_dataset_id(client.dataset_id)
  job = client.bq_client.query(
      template.format(project=client.project_id, dataset=client.dataset_id),
      job_config=with_sdk_labels(
          bigquery.QueryJobConfig(query_parameters=list(parameters)),
          feature=_SDK_FEATURE,
      ),
  )
  job.result()
  return job


def _hash(value: Any) -> str:
  """A versioned hash, in the form ``identity_key`` has."""
  canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
  return "v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_name(value: Any) -> bool:
  return isinstance(value, str) and bool(value.strip())


def _issue_id(fields: MatchingFields) -> str:
  return _hash(list(dataclasses.astuple(fields)))


def _evidence_row(
    session: DiagnosedSession, now: datetime
) -> tuple[dict[str, Any], RecordedDiagnosis]:
  diagnosis = session.diagnosis
  identity, scope = session.identity, session.scope
  if type(identity) is not TraceIdentity or type(scope) is not TraceScope:
    raise TypeError(
        "identity and scope must be the resolved trace's TraceIdentity and"
        " TraceScope"
    )
  if not isinstance(session.context_applied, bool):
    raise TypeError("context_applied must be True or False")
  diagnosed_at = now if session.diagnosed_at is None else session.diagnosed_at
  if not isinstance(diagnosed_at, datetime):
    raise TypeError("diagnosed_at must be a datetime or None")
  if diagnosed_at.utcoffset() is None:
    raise ValueError("diagnosed_at must have a time zone")
  if diagnosis.session_id != identity.session_id:
    raise ValueError("diagnosis and identity must name one session")
  # Checked on the rows as given: collect_session_facts drops repeated event
  # IDs, and with them a row of someone else.
  _check_rows(session.session_events, identity, scope)
  facts = collect_session_facts(session.session_events)

  tool_status, tool, anchor = None, None, None
  if diagnosis.accepted and diagnosis.anchors_agree is True:
    tool_status, tool, anchor = _find_tool(diagnosis, facts)
  status, reason = _match_status(diagnosis, identity, tool_status)
  engine = diagnosis.engine
  judge = diagnosis.judge
  label = judge.label if judge is not None else None
  fields = None
  if status == MATCH_MATCHABLE:
    fields = MatchingFields(
        identity.root_agent_name,
        diagnosis.failure_category,
        engine.rule_id,
        tool,
    )

  # The caller's word can only add to what the diagnosis itself shows.
  context_applied = (
      session.context_applied
      or bool(diagnosis.context_applied)
      or (engine is not None and engine.rule_id in REFERENCE_RULES)
      or (label is not None and label.quote_location in PRIVATE_SECTIONS)
  )
  show_rule = engine is not None and not context_applied
  show_judge = label is not None and not context_applied
  app_names = [
      name
      for span in facts.spans
      if isinstance(adk := span.attributes.get("adk"), Mapping)
      and (name := _usable_text(adk.get("app_name")))
  ]
  row = {
      "identity_key": _categorical_identity_key(identity, scope),
      "session_id": identity.session_id,
      "user_id": identity.user_id,
      "root_agent_name": identity.root_agent_name,
      "app_name": app_names[-1] if app_names else None,
      "experiment_id": scope.experiment_id,
      "scope_key": scope.scope_signature,
      "failure_time": _utc(_failure_time(facts, anchor)),
      "diagnosed_at": _utc(diagnosed_at),
      "outcome": diagnosis.outcome,
      "accepted": diagnosis.accepted,
      "anchors_agree": diagnosis.anchors_agree,
      "match_status": status,
      "match_reason": reason,
      "failure_category": diagnosis.failure_category,
      "rule_id": engine.rule_id if engine is not None else None,
      "tool_status": tool_status,
      "tool": tool,
      "span_id": diagnosis.span_id,
      "trace_id": diagnosis.trace_id,
      "context_applied": context_applied,
      "rule_evidence": engine.evidence if show_rule else None,
      "rationale": label.rationale if show_judge else None,
      "quote": label.evidence_quote if show_judge else None,
      "judge_id": judge.judge_id if judge is not None else None,
      "taxonomy_version": diagnosis.taxonomy_version,
  }
  # The same diagnosis always gets the same ID, so BigQuery can drop a
  # retried insert, and equal rows are interchangeable in the view.
  row["evidence_id"] = _hash(row)
  row["created_at"] = _utc(now)
  return row, RecordedDiagnosis(row["identity_key"], status, reason, fields)


def _check_rows(
    rows: Sequence[Mapping[str, Any]],
    identity: TraceIdentity,
    scope: TraceScope,
) -> None:
  """Refuse rows that the trace resolver would give to another trace.

  A session ID can be reused, so the user, root agent, experiment and labels
  are compared too, with the resolver's own parsing. A null or empty value is
  a value, and so is a key that ``attributes`` does not have. Only a column
  that was not selected, ``user_id`` or ``attributes``, says nothing.
  """
  for row in rows:
    # `in` on a BigQuery Row looks at its values, not at its columns.
    row = dict(row)
    attributes = _validated_attributes_object(
        row.get("attributes"),
        sql_type=row.get("attributes_type", _NO_ATTESTATION),
    )
    compared = [("session_id", row, identity.session_id)]
    if "user_id" in row:
      compared.append(("user_id", row, identity.user_id))
    if "attributes" in row or "attributes_type" in row:
      compared.append(("root_agent_name", attributes, identity.root_agent_name))
    found = {
        name: (_validated_identity_attr(name, source.get(name)), expected)
        for name, source, expected in compared
    }
    experiment = _validated_identity_attr(
        "experiment_id", attributes.get("experiment_id")
    )
    tags = _parse_tag_payload(
        attributes.get("custom_tags"), source="attributes"
    )
    # Rows with no experiment and no tags are shared by every scope of the
    # identity, and untagged rows by every scope of their experiment.
    if experiment is not None or tags is not None:
      found["experiment_id"] = (experiment, scope.experiment_id)
    if tags is not None:
      found["custom_tags"] = (tags, scope.labels_dict)
    for name, (logged, expected) in found.items():
      if logged != expected:
        raise ValueError(
            f"a session_events row has another {name} than the identity and"
            " scope given (values redacted); pass the resolved trace's rows"
        )


def _find_tool(
    diagnosis: SessionDiagnosis, facts: SessionFacts
) -> tuple[str, Optional[str], Optional[int]]:
  """The tool status, tool and row of the step the diagnosis blames.

  Only for a diagnosis whose rule and judge agree on the step.
  """
  rows = {
      i
      for i, span in enumerate(facts.spans)
      if _usable_text(span.span_id) == diagnosis.span_id
      and (
          diagnosis.trace_id is None
          or _usable_text(span.trace_id) in (None, diagnosis.trace_id)
      )
  }
  if not rows:
    return TOOL_UNKNOWN, None, None
  # The rule says whether the step itself is to blame. The judge's answer can
  # vary between sessions that fail in the same way. It is used
  # only when a diagnosis built by hand has no rule, and that one waits.
  source = diagnosis if diagnosis.engine is None else diagnosis.engine
  if source.target_kind == TARGET_GAP_AFTER_SPAN:
    # A gap blames no step, whichever step it is anchored on.
    return TOOL_NONE, None, None
  steps = [s for s in facts.steps if s.row in rows or s.end_row in rows]
  if not steps:
    return TOOL_NONE, None, max(rows)
  # Some writers reuse one span ID for several calls. The rule names only the
  # span, so calls of different tools leave its tool unknown.
  tools = {step.tool for step in steps}
  if len(tools) != 1 or None in tools:
    return TOOL_UNKNOWN, None, None
  label = diagnosis.judge.label if diagnosis.judge is not None else None
  named = label.step_index if label is not None else None
  if named is not None:
    steps = [step for step in steps if step.index == named]
    if not steps:
      return TOOL_UNKNOWN, None, None
  step = steps[-1]
  row = step.row if step.end_row is None else step.end_row
  return TOOL_NAMED, step.tool, row


def _match_status(
    diagnosis: SessionDiagnosis,
    identity: TraceIdentity,
    tool_status: Optional[str],
) -> tuple[str, Optional[str]]:
  if diagnosis.outcome == OUTCOME_EXCLUDED:
    judge = diagnosis.judge
    return MATCH_EXCLUDED, judge.excluded_reason if judge is not None else None
  if not diagnosis.accepted:
    return MATCH_WAITING, diagnosis.outcome
  if diagnosis.anchors_agree is not True:
    return MATCH_WAITING, WAITING_ANCHORS_DISAGREE
  if not _is_name(identity.root_agent_name):
    return MATCH_WAITING, WAITING_ROOT_AGENT_UNKNOWN
  if diagnosis.engine is None or not _is_name(diagnosis.engine.rule_id):
    return MATCH_WAITING, WAITING_RULE_UNKNOWN
  if tool_status == TOOL_UNKNOWN:
    return MATCH_WAITING, WAITING_TOOL_UNKNOWN
  return MATCH_MATCHABLE, None


def _failure_time(facts: SessionFacts, anchor: Optional[int]) -> datetime:
  """When the blamed step ended, else the time of the run's last row."""
  times = [_parse_timestamp(row.get("timestamp")) for row in facts.rows]
  if anchor is not None and times[anchor] is not None:
    return times[anchor]
  run = [
      time
      for time, span in zip(times, facts.spans)
      if time is not None and facts.in_run(_usable_text(span.invocation_id))
  ]
  if not run:
    raise ValueError("no session_events row of the run has a timestamp")
  return max(run)


def _utc(value: datetime) -> str:
  return value.astimezone(timezone.utc).isoformat()
